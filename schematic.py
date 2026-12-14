"""Copy-on-write support for observed TINA-TI OBSS components and embedded models."""

from collections import Counter
from dataclasses import dataclass, replace
import hashlib
import math
from pathlib import Path
import re
import struct
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

import files
import model_fields
import spice_expression
import spice_fields
from model_fields import Component

Unit = Literal["ohm", "F", "H", "V", "A", "Hz", "deg", "s", "1", "V/s", "A/V^2", "raw"]
_LABEL = r"[A-Za-z][A-Za-z0-9_.+:() -]{0,31}"
_REFERENCE = r"^[A-Za-z][A-Za-z0-9_.+:() $/-]*(?:@[A-Za-z_][A-Za-z0-9_]{0,47})?$"
Reference = Annotated[str, Field(pattern=_REFERENCE, max_length=512)]
Value = Annotated[float, Field(strict=True, allow_inf_nan=False)]


class Setting(BaseModel):
    """One finite setting. Snapshot.check enforces the range for its specific field."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    unit: Unit
    value: Value


Changes = Annotated[dict[Reference, Setting], Field(min_length=1, max_length=32)]


class Formula(BaseModel):
    """An arithmetic expression without delimiters, written as a braced SPICE assignment."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    unit: Unit
    expression: Annotated[str, Field(min_length=1, max_length=spice_expression.MAX_CHARS)]


Edits = Annotated[dict[Reference, Setting | Formula], Field(min_length=1, max_length=32)]

# Empirical OBSS V1.10 layout from TINA-TI 9 EXAMPLES, not a published format.
_MAGIC = b"OBSS\x1a\x01" + bytes(5)
_DESCRIPTION = b"\x14Circuit Description\0\x06V1.10\0"
_RECORD = struct.Struct("<HHI")
_NUMBER = struct.Struct("<d")
# Record tag -> (unit, bytes from value start to record end before revision 66).
_PASSIVES = {0x20A: ("ohm", 71), 0x20B: ("F", 81), 0x20C: ("H", 80)}
_DC = {0x244: "V", 0x20F: "V", 0x20E: "A"}
_GENERATORS = {0x211: "V", 0x210: "A"}
# Signal Editor parameters after amplitude. General signals expose only their DC offset.
_WAVES = {
    1: (("width", "s"),),
    2: (("delay", "s"),),
    4: (("frequency", "Hz"), ("phase", "deg")),
    5: (("frequency", "Hz"), ("edge", "s")),
    6: (("frequency", "Hz"),),
    7: (("frequency", "Hz"), ("phase", "deg")),
}
_REVISIONS = {53, 54, 55, 57, 66}
_MAX_RECORDS = 100_000


def _header(data: bytes, start: int, end: int, revision: int, pin_count: int = 2) -> tuple[str, int]:
    """Check the shared component header and return its label and footprint position."""
    if end < start + 92:
        raise ValueError("Truncated component record.")
    # Four 16-bit coordinates, flags, then a length-prefixed NUL-terminated label.
    label_start = start + 10
    length = data[start + 9]
    terminator = label_start + length - 1
    pins = pin_count.to_bytes(1 if revision == 53 else 4, "little")
    identity = terminator + 3 + len(pins)
    if (not 2 <= length <= 33 or data[terminator] != 0
            or data[terminator + 3:identity] != pins):
        raise ValueError("Unsupported component label or pin layout.")
    size = data[identity]
    if (size not in (23, 25) or identity + size >= end - 3 or data[identity + size] != 0
            or not re.fullmatch(rb"(?:T_)?[0-9A-Fa-f]{8}[0-9]{14}", data[identity + 1:identity + size])):
        raise ValueError("Unsupported component identity field.")
    return data[label_start:terminator].decode("ascii").strip(), identity + size + 1


def _passive(data: bytes, start: int, end: int, tag: int, revision: int) -> Component:
    """Decode a passive with a known fixed-length trailer."""
    unit, tail = _PASSIVES[tag]
    if revision not in _REVISIONS:
        raise ValueError(f"Unsupported passive record revision {revision}. Use a compatible TINA copy.")
    # Revision 66 adds one trailing byte for capacitors and inductors.
    offset = end - tail - int(revision == 66 and tag != 0x20A)
    label, _ = _header(data, start, offset, revision)
    marker = b"\x01\0\x01" if revision == 66 else b"\0\0\x01"
    if data[offset - 3:offset] != marker or data[offset + 12] != 1:
        raise ValueError("Unrecognized component value layout.")
    value = _NUMBER.unpack_from(data, offset)[0]
    if not math.isfinite(value) or value < 0:
        raise ValueError("Invalid passive component value.")
    return Component(label, unit, value, offset)


def _check_value(reference: str, unit: str, value: float) -> None:
    """Validate a source field read from disk or a requested setting in its listed unit."""
    if not math.isfinite(value):
        raise ValueError(f"Non-finite value for {reference}.")
    if unit in ("ohm", "F", "H", "Hz") or reference.endswith("@width"):
        if value <= 0:
            raise ValueError(f"Expected a positive value for {reference}.")
    elif unit == "s" and value < 0:
        raise ValueError(f"Expected a nonnegative time for {reference}.")


def _source(data: bytes, start: int, end: int, tag: int, revision: int) -> list[Component]:
    """Locate source fields from both ends of a known record. Skip unfamiliar signal types."""
    label, footprint = _header(data, start, end, revision)
    if not re.fullmatch(_LABEL, label):
        return []
    # Length includes the footprint's NUL. Revision 66 adds two bytes before the value.
    after = footprint + 1 + data[footprint]
    offset = after + (54 if revision == 66 else 52)
    marker = b"\x01\0" if revision == 66 else b"\0\0"
    if (offset + 21 > end or not data[footprint] or data[after - 1] != 0
            or data[offset - 3:offset - 1] != marker or data[offset - 1] > 1 or data[offset + 8] > 1
            or data[end - 2:end] != b"\0\0" or data[end - 3] > 1 or data[end - 4] > 1):
        raise ValueError(f"Unrecognized source layout for {label}.")
    unit = _DC[tag] if tag in _DC else _GENERATORS[tag]
    # Current sources include one extra byte before the internal resistance.
    trailer = 14 if unit == "A" else 13
    if unit == "A" and (data[end - 14] != 0 or data[end - 5] != 1):
        raise ValueError(f"Unrecognized current source trailer for {label}.")
    fields = [(label, unit, offset)]
    expected = offset + 8 + trailer
    if tag in _GENERATORS:
        wave = data[offset + 9]
        if wave not in _WAVES and wave != 3:
            return []
        fields = [(f"{label}@offset", unit, offset)]
        parameters = () if wave == 3 else (("amplitude", unit), *_WAVES[wave])
        # General signals have nine additional binary64 values with a different layout.
        expected += 2 + (9 if wave == 3 else len(parameters)) * _NUMBER.size
        for index, (name, field_unit) in enumerate(parameters):
            fields.append((f"{label}@{name}", field_unit, offset + 10 + index * _NUMBER.size))
    if expected != end:
        raise ValueError(f"Unexpected source length for {label}.")
    parts = [Component(key, field_unit, _NUMBER.unpack_from(data, pos)[0], pos)
             for key, field_unit, pos in fields]
    for part in parts:
        _check_value(part.reference, part.unit, part.value)
    return parts


def _macro(data: bytes, start: int, end: int, revision: int, depth: int) -> dict[str, Component]:
    """Read a vendor text block or recursively index a length-prefixed OBSS subcircuit."""
    if depth >= 4 or end - start < 92 or not 2 <= data[start + 9] <= 33:
        return {}
    pin_pos = start + 12 + data[start + 9]
    pins = int.from_bytes(data[pin_pos:pin_pos + (1 if revision == 53 else 4)], "little")
    if not 1 <= pins <= 128:
        return {}
    label, footprint = _header(data, start, end, revision, pins)
    if not re.fullmatch(_LABEL, label):
        return {}
    nested = data.find(_MAGIC, footprint + 5, end)
    if nested == -1:
        return spice_fields.macro(data, footprint, end, pins, label + "/", (start - 4,))
    size = struct.unpack_from("<I", data, nested - 4)[0]
    if (data[nested - 5] or nested + size + 3 > end
            or data[nested + size:nested + size + 3] != b"\0\xff\xff"):
        return {}
    children = _index(data, nested + len(_MAGIC), nested + size, depth + 1)
    result = {}
    for key, part in children.items():
        span = part.literal
        if span:
            span = replace(span, lengths=(*span.lengths, nested - 4, start - 4))
        path = f"{label}/{key}"
        if len(path) <= 512:
            deps = tuple(f"{label}/{dep}" for dep in part.dependencies)
            result[path] = replace(part, reference=path, literal=span, dependencies=deps)
    return result


def _index(data: bytes, cursor: int, end: int, depth: int) -> dict[str, Component]:
    """Index one circuit in absolute byte coordinates. Nested streams omit the description."""
    parts = {}
    references = Counter()
    for index in range(int(depth > 0), _MAX_RECORDS):
        start = cursor + _RECORD.size
        if start > end:
            raise ValueError("Missing TINA record header or terminator.")
        tag, revision, length = _RECORD.unpack_from(data, cursor)
        cursor = start + length
        if cursor > end:
            raise ValueError("Truncated TINA record.")
        if index == 0 and ((tag, revision) != (2, 0) or not data.startswith(_DESCRIPTION, start, cursor)):
            raise ValueError("Expected a TINA V1.10 circuit description.")
        if (index == 1 and (tag != 0x200 or revision not in (20, 21))) or (index > 1 and tag == 0x200):
            raise ValueError("Expected a single top-level circuit.")
        if tag == 0xff:
            if revision or length or data[cursor:end] not in (b"", b"\xff"):
                raise ValueError("Unexpected TINA file trailer.")
            for name in list(parts):
                label = name.partition("/")[0].partition("@")[0].lower().encode("ascii")
                if references[label] != 1:
                    if "/" not in name and "@" not in name and parts[name].unit in ("ohm", "F", "H"):
                        raise ValueError("Ambiguous component reference. Use a schematic with unique labels.")
                    # Omit ambiguous sources and models without blocking unrelated passive edits.
                    del parts[name]
            return parts
        if 0x200 < tag < 0x300 and length >= 12:
            size = data[start + 9]
            if 2 <= size <= 33 and 10 + size <= length and data[start + 9 + size] == 0:
                label = data[start + 10:start + 9 + size].strip().lower()
                references[label] += 1
        if tag == 0x23A and revision in _REVISIONS:
            try:
                children = _macro(data, start, cursor, revision, depth)
            except ValueError:
                # An unsupported child circuit must never invalidate unrelated top-level edits.
                continue
            if len(parts) + len(children) > _MAX_RECORDS:
                raise ValueError("Too many editable fields in nested circuits.")
            parts.update(children)
        elif tag in _PASSIVES:
            part = _passive(data, start, cursor, tag, revision)
            if not re.fullmatch(_LABEL, part.reference):
                raise ValueError("Unsupported passive reference.")
            parts[part.reference] = part
        elif (tag in _DC or tag in _GENERATORS) and revision in _REVISIONS:
            for part in _source(data, start, cursor, tag, revision):
                parts[part.reference] = part
        elif tag in model_fields.PINS and revision in _REVISIONS and length >= 12 and data[start + 9] > 1:
            name, footprint = _header(data, start, cursor, revision, model_fields.PINS[tag])
            if re.fullmatch(_LABEL, name):
                for part in model_fields.read(data, start, cursor, footprint, tag, revision, name):
                    parts[part.reference] = part
    raise ValueError("Schematic exceeds the record limit.")


def inspect(data: bytes) -> dict[str, Component]:
    """Return supported fields by scoped name, rejecting malformed or ambiguous schematics."""
    if not data.startswith(_MAGIC) or len(data) > files.SCHEMATIC_BYTES:
        raise ValueError("Expected an OBSS TINA schematic up to 16 MiB.")
    return _index(data, len(_MAGIC), len(data), 0)


@dataclass(frozen=True)
class Snapshot:
    """One pinned workspace input and optional schematic target for an external sweep."""

    source: str
    data: bytes
    parts: dict[str, Component]
    sha256: str
    target: "Snapshot | None" = None
    includes: dict[str, str] | None = None

    def provenance(self) -> dict:
        """Return pinned input checksums for an expanded external model."""
        if not self.includes:
            return {}
        return {"includes": self.includes, "expanded_sha256": hashlib.sha256(self.data).hexdigest()}

    @property
    def external(self) -> bool:
        """Return whether this snapshot is a standalone SPICE file."""
        return Path(self.source).suffix.lower() in files.NETLISTS

    @classmethod
    def load(cls, root: Path, source: str) -> "Snapshot":
        """Read and validate a workspace schematic or SPICE file or raise ValueError or OSError."""
        path = files.workspace_file(root, source, files.SCHEMATICS | files.NETLISTS)
        external = path.suffix.lower() in files.NETLISTS
        data = files.read_file(path, files.NETLIST_BYTES if external else files.SCHEMATIC_BYTES)
        digest = hashlib.sha256(data).hexdigest()
        includes = None
        if external:
            data, includes = files.expand_includes(root, source, data)
        parts = spice_fields.external(data) if external else inspect(data)
        return cls(source, data, parts, digest, includes=includes)

    def check(self, changes: Edits) -> dict[int, tuple[int, bytes]]:
        """Validate all changes and return bounded binary and text patches or raise ValueError."""
        for reference, setting in changes.items():
            if reference not in self.parts:
                raise ValueError(f"Unknown or unsupported field {reference}. Check tina_list_components.")
            if setting.unit != self.parts[reference].unit:
                raise ValueError(f"Expected {self.parts[reference].unit} for {reference}.")
            label, _, parameter = reference.partition("@")
            if isinstance(setting, Formula):
                if not self.parts[reference].literal or not (self.external or "/" in reference):
                    raise ValueError("Expressions require a SPICE text file or vendor macro assignment.")
                spice_expression.tokens(setting.expression)
                continue
            if self.parts[reference].kind == "PARAM":
                continue
            if self.parts[reference].model is not None:
                model_fields.validate(parameter, setting.value)
                continue
            _check_value(reference, setting.unit, setting.value)
            edge, frequency = f"{label}@edge", f"{label}@frequency"
            if parameter in ("frequency", "edge") and edge in self.parts:
                seconds = changes.get(edge, self.parts[edge]).value
                hz = changes.get(frequency, self.parts[frequency]).value
                if seconds * hz > 0.5:
                    raise ValueError(f"{edge} must fit within half a period.")
        edits = ((self.parts[key], change.expression if isinstance(change, Formula) else change.value)
                 for key, change in changes.items())
        return model_fields.patches(self.data, edits, files.NETLIST_BYTES if self.external else files.SCHEMATIC_BYTES)

    def render(self, changes: Edits) -> tuple[bytes, dict[str, Component]]:
        """Return verified bytes and recalculated fields or raise ValueError before writing."""
        patches = self.check(changes)
        output = bytearray()
        cursor = 0
        for pos, (size, replacement) in sorted(patches.items()):
            output.extend(self.data[cursor:pos])
            output.extend(replacement)
            cursor = pos + size
        output.extend(self.data[cursor:])
        data = bytes(output)
        checked = spice_fields.external(data) if self.external else inspect(data)
        if checked.keys() != self.parts.keys():
            raise ValueError("Edited file has unresolved or missing fields. Check expression names and syntax.")
        for name, part in self.parts.items():
            actual = checked[name]
            change = changes.get(name)
            formula = part.expression
            if change is not None:
                formula = change.expression if isinstance(change, Formula) else None
            if (actual.unit, actual.model, actual.kind, actual.expression) != (part.unit, part.model, part.kind, formula):
                raise ValueError(f"Unexpected field layout for {name} before writing.")
            if formula is None and actual.value != (change.value if isinstance(change, Setting) else part.value):
                raise ValueError(f"Verification failed for {name} before writing.")
            if formula is not None and actual.kind != "PARAM" and (change is not None or actual.value != part.value):
                model_fields.validate(name.partition("@")[2], actual.value)
        return data, checked

    def write(self, root: Path, filename: str, changes: Edits) -> dict:
        """Publish a new verified model or schematic without modifying the source."""
        target = files.workspace_file(root, filename, {Path(self.source).suffix.lower()})
        data, checked = self.render(changes)
        info = files.create_file(target, data)
        return {**info, "filename": filename, "sha256": hashlib.sha256(data).hexdigest(),
                "source": self.source, "source_sha256": self.sha256, **self.provenance(), "changes": {
                    name: {"previous": self.parts[name].value, "unit": setting.unit,
                           "value": checked[name].value, **checked[name].metadata()}
                    for name, setting in changes.items()
                }}
