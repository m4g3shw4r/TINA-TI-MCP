"""Bounded batch planning and comparison for TINA analysis exports."""

from dataclasses import replace
import hashlib
from itertools import product
import math
from pathlib import Path
import secrets
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StrictBool, StrictFloat, StrictInt, StrictStr, ValidationError

from dc_table import parse_dc_table
from desktop import Analysis
import files
import schematic
from parameters import Parameters, validate
from results import summarize

# Per-call budgets: at most 16 x 8 MiB of exports and 16 x 32 result metrics per page.
MAX_RUNS = 16
MAX_METRICS = 32
# DC readings have arbitrary labels. Bound the number retained per file for exact matching.
MAX_DC_ROWS = 4096
Name = Annotated[str, Field(min_length=1, max_length=64, pattern=r"^\S(?:[^\x00-\x1f]*\S)?$")]
Scalar = StrictBool | StrictInt | StrictFloat | Annotated[StrictStr, Field(max_length=128)]
Values = Annotated[list[Scalar], Field(min_length=1, max_length=MAX_RUNS)]
Files = Annotated[list[Annotated[str, Field(min_length=1, max_length=180)]],
                  Field(min_length=2, max_length=MAX_RUNS)]
_OPTIONS = ConfigDict(extra="forbid", allow_inf_nan=False)


class Case(BaseModel):
    """One named run. Omitted settings use the current state of the TINA editor."""

    model_config = _OPTIONS
    name: Name
    analysis: Analysis
    parameters: Parameters | None = None


class Batch(BaseModel):
    """Explicit run order. The first case of each analysis is its baseline."""

    model_config = _OPTIONS
    runs: list[Case] = Field(min_length=2, max_length=MAX_RUNS)


class Sweep(BaseModel):
    """Cartesian product of parameter axes and fixed settings for one analysis."""

    model_config = _OPTIONS
    analysis: Analysis
    base: dict[Name, Scalar] = Field(default_factory=dict, max_length=5)
    axes: dict[Name, Values] = Field(min_length=1, max_length=5)


class ComponentAxis(BaseModel):
    """Explicit values in the unit listed for the passive, source or model parameter."""

    model_config = _OPTIONS
    unit: schematic.Unit
    values: list[schematic.Value] = Field(min_length=1, max_length=MAX_RUNS)


class ModelTarget(BaseModel):
    """Explicit external-key to embedded-key bindings for a trusted workspace schematic."""

    model_config = _OPTIONS
    filename: Annotated[str, Field(min_length=1, max_length=180)]
    bindings: dict[schematic.Reference, schematic.Reference] = Field(min_length=1, max_length=8)


class ComponentSweep(BaseModel):
    """Sweep a schematic or standalone SPICE input. Bind SPICE axes to a .tsc for simulation."""

    model_config = _OPTIONS
    source: Annotated[str, Field(min_length=1, max_length=180)]
    analysis: Analysis
    parameters: Parameters | None = None
    component_axes: dict[schematic.Reference, ComponentAxis] = Field(min_length=1, max_length=8)
    target: ModelTarget | None = None


class Variant(Case):
    """One planned copy and its optional embedded parameter changes."""

    components: schematic.Changes
    target_changes: schematic.Changes | None = None


Plan = Batch | Sweep | ComponentSweep


def _bind(root: Path, source: schematic.Snapshot, target: ModelTarget, keys: list[str]) -> schematic.Snapshot:
    """Require distinct matching destinations driven by the sweep axes, directly or via formulas."""
    if not source.external or Path(target.filename).suffix.lower() not in files.SCHEMATICS:
        raise ValueError("A model target requires an external SPICE source and a .tsc target.")
    if len(set(target.bindings.values())) != len(target.bindings):
        raise ValueError("Each binding needs a distinct schematic field.")
    destination = schematic.Snapshot.load(root, target.filename)
    covered = set()
    for key, name in target.bindings.items():
        src, dst = source.parts.get(key), destination.parts.get(name)
        if (not src or not dst or not src.model or not dst.model or not src.kind
                or (src.kind, src.model.upper(), src.unit) != (dst.kind, dst.model.upper(), dst.unit)
                or key.partition("@")[2] != name.partition("@")[2]
                or (src.kind == "PARAM" and not name.endswith("/" + key))):
            raise ValueError(f"Binding {key} to {name} requires matching model, parameter and unit.")
        # Sweeping a formula replaces it, so its original inputs no longer drive the binding.
        pending = [key]
        seen = set()
        while pending:
            current = pending.pop()
            if current in seen:
                continue
            seen.add(current)
            if current not in keys:
                pending.extend(source.parts[current].dependencies)
        if seen.isdisjoint(keys):
            raise ValueError(f"Binding {key} is independent of all sweep axes.")
        covered.update(seen.intersection(keys))
    if covered != set(keys):
        raise ValueError("Every sweep axis must drive at least one bound schematic field.")
    return replace(source, target=destination)


def prepare_variants(root: Path, plan: ComponentSweep) -> tuple[list[Variant], schematic.Snapshot]:
    """Validate the complete grid and read the source once. No files are created."""
    keys = sorted(plan.component_axes)
    axes = [plan.component_axes[key] for key in keys]
    if not 2 <= math.prod(len(axis.values) for axis in axes) <= MAX_RUNS:
        raise ValueError(f"Component sweep must expand to 2–{MAX_RUNS} runs.")
    if plan.parameters is not None:
        validate(plan.analysis, plan.parameters)
    snapshot = schematic.Snapshot.load(root, plan.source)
    if plan.target:
        snapshot = _bind(root, snapshot, plan.target, keys)
    cases = []
    for index, values in enumerate(product(*(axis.values for axis in axes)), 1):
        changes = {key: schematic.Setting(unit=axis.unit, value=value)
                   for key, axis, value in zip(keys, axes, values, strict=True)}
        target_changes = None
        _, resolved = snapshot.render(changes)
        if snapshot.target and plan.target:
            target_changes = {name: schematic.Setting(unit=resolved[key].unit, value=resolved[key].value)
                              for key, name in plan.target.bindings.items()}
            snapshot.target.render(target_changes)
        cases.append(Variant(name=f"run-{index:02d}", analysis=plan.analysis,
                             parameters=plan.parameters, components=changes, target_changes=target_changes))
    return cases, snapshot


def prepare(root: Path, plan: Plan) -> tuple[list[Case], schematic.Snapshot | None]:
    """Preflight a batch, pinning one source snapshot for the entire component sweep."""
    if isinstance(plan, ComponentSweep):
        variants, snapshot = prepare_variants(root, plan)
        return list(variants), snapshot
    return expand(plan), None


def write_variant(root: Path, snapshot: schematic.Snapshot, case: Variant) -> dict:
    """Write a uniquely named copy so an open document never shares its basename."""
    stem = f"tina-{secrets.token_hex(8)}-{case.name}"
    variant = snapshot.write(root, stem + Path(snapshot.source).suffix.lower(), case.components)
    if snapshot.target and case.target_changes:
        schematic_copy = snapshot.target.write(root, stem + ".tsc", case.target_changes)
        return {**schematic_copy, "external_model": variant}
    return variant


def _expand(sweep: Sweep) -> list[Case]:
    """Bound the product before allocating cases. Sort keys so JSON key order is irrelevant."""
    keys = sorted(sweep.axes)
    if sweep.analysis == Analysis.DC_TABLE or sweep.base.keys() & sweep.axes.keys():
        raise ValueError("Sweep a configurable analysis and keep fixed fields separate from axes.")
    axes = [sweep.axes[key] for key in keys]
    if not 2 <= math.prod(map(len, axes)) <= MAX_RUNS:
        raise ValueError(f"Sweep must expand to 2–{MAX_RUNS} runs.")
    runs = []
    for index, values in enumerate(product(*axes), 1):
        settings = sweep.base | dict(zip(keys, values, strict=True))
        try:
            runs.append(Case(name=f"run-{index:02d}", analysis=sweep.analysis, parameters=settings))
        except ValidationError as exc:
            raise ValueError(f"Invalid settings in sweep run {index}. Check field names, types and ranges.") from exc
    return runs


def expand(plan: Batch | Sweep) -> list[Case]:
    """Return every validated run in order or raise ValueError before any desktop action."""
    cases = plan.runs if isinstance(plan, Batch) else _expand(plan)
    if len({case.name.casefold() for case in cases}) != len(cases):
        raise ValueError("Run names must be unique, ignoring case.")
    for case in cases:
        if case.parameters is not None:
            try:
                validate(case.analysis, case.parameters)
            except ValueError as exc:
                raise ValueError(f"Invalid parameters for {case.name}. {exc}") from exc
    return cases


def preview(cases: list[Case] | list[Variant], snapshot: schematic.Snapshot | None = None) -> dict:
    """Describe a validated batch with explicit baselines and normalized parameters."""
    first = {}
    source = {"source": snapshot.source, "source_sha256": snapshot.sha256,
              **snapshot.provenance()} if snapshot else {}
    if snapshot and snapshot.target:
        source.update(target=snapshot.target.source, target_sha256=snapshot.target.sha256)
    return {**source, "run_count": len(cases), "runs": [
        {**case.model_dump(mode="json", exclude_none=True),
         "baseline": first.setdefault(case.analysis, case.name)} for case in cases
    ]}


def _difference(value: float, baseline: float) -> float:
    """Refuse out-of-range deltas rather than emitting non-finite JSON."""
    delta = value - baseline
    if not math.isfinite(delta):
        raise ValueError("Difference exceeds numeric range.")
    return delta


def _metrics(data: dict, dc: bool) -> dict[str, dict]:
    """Index complete DC readings or plot extrema by exact, unique labels."""
    rows = data["rows"] if dc else data["extrema"][1:]
    if dc and data["row_count"] != len(rows):
        raise ValueError("DC comparison exceeds the reading limit. Filter the source table.")
    key = "label" if dc else "column"
    metrics = {row[key]: row for row in rows}
    if len(metrics) != len(rows):
        raise ValueError("Duplicate measurement labels cannot be paired safely.")
    return metrics


def _compare(data: dict, baseline: dict, dc: bool, offset: int, limit: int) -> dict:
    """Compare whole-run extrema or signed SI readings in baseline order, without interpolation."""
    reference = _metrics(baseline, dc)
    current = _metrics(data, dc)
    if current.keys() != reference.keys():
        missing = sorted(reference.keys() - current.keys())
        extra = sorted(current.keys() - reference.keys())
        raise ValueError(f"Measurement labels differ. Missing {len(missing)} {missing[:3]!r}, "
                         f"additional {len(extra)} {extra[:3]!r}.")
    result = {"metric_count": len(reference), "offset": offset, "metrics": []}
    if not dc:
        axis = data["extrema"][0]
        original = baseline["extrema"][0]
        if axis["column"] != original["column"]:
            raise ValueError("Independent variable or unit differs from the baseline.")
        extent = [axis["min"], axis["max"]]
        result.update(axis=axis["column"], x_range=extent, labels=data["label_source"],
                      range_changed=extent != [original["min"], original["max"]])
        if data["label_source"] != baseline["label_source"]:
            raise ValueError("Cannot match generated column positions to a labeled export.")
    for index, (name, base) in enumerate(reference.items()):
        item = current[name]
        if dc and (item["unit"], item["kind"]) != (base["unit"], base["kind"]):
            raise ValueError("DC reading types or units differ from the baseline.")
        fields = ("value",) if dc else ("min", "max")
        deltas = {f"delta_{key}": _difference(item[key], base[key]) for key in fields}
        if offset <= index < offset + limit:
            result["metrics"].append({**item, **deltas})
    return result


class Collection:
    """Collect run summaries and compare each against its first same-analysis export."""

    def __init__(self, offset: int, limit: int):
        self.offset = offset
        self.limit = limit
        self.baselines = {}
        self.runs = []

    def add(self, name: str, analysis: Analysis, data: dict) -> None:
        """Retain export provenance and report incompatibility separately from run failures."""
        first, baseline = self.baselines.setdefault(analysis, (name, data))
        record = {key: data[key] for key in ("filename", "sha256", "row_count", "applied_parameters",
                                             "settings_confirmed", "title", "editor_title") if key in data}
        record.update(name=name, analysis=analysis.value, baseline=first)
        try:
            comparison = _compare(data, baseline, analysis == Analysis.DC_TABLE, self.offset, self.limit)
            record.update(comparison="baseline" if data is baseline else "compared", **comparison)
        except ValueError as exc:
            record.update(comparison="incompatible", reason=str(exc))
        self.runs.append(record)


def compare_files(root: Path, analysis: Analysis, filenames: list[str], offset: int, limit: int) -> dict:
    """Compare bounded workspace files of the declared analysis. The first file is the baseline."""
    if len({name.casefold() for name in filenames}) != len(filenames):
        raise ValueError("Provide distinct result filenames.")
    collection = Collection(offset, limit)
    dc = analysis == Analysis.DC_TABLE
    for name in filenames:
        path = files.workspace_file(root, name, {".txt", ".tsv"} if dc else files.EXPORTS)
        raw = files.read_file(path, files.EXPORT_BYTES)
        try:
            data = parse_dc_table(raw, 0, MAX_DC_ROWS) if dc else summarize(raw, 0, 0)
        except ValueError as exc:
            raise ValueError(f"Cannot compare {name}. {exc}") from exc
        data.update(filename=name, sha256=hashlib.sha256(raw).hexdigest())
        collection.add(name, analysis, data)
    return {"run_count": len(filenames), "runs": collection.runs}
