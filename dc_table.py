"""Read a single TINA-TI DC operating point from a named text table."""

import io
import math
import re
from typing import TypedDict

from results import MAX_LINE

# TINA.CHM, Analysis > DC Analysis > Table of DC Results.
_KINDS = {
    "VP_": ("node_voltage", "V"),
    "V_": ("component_voltage", "V"),
    "I_": ("component_current", "A"),
}
# SI prefix exponents. Legacy Windows exports can encode the micro sign as 0xB5.
PREFIX_EXPONENTS = {"f": -15, "p": -12, "n": -9, "u": -6, "µ": -6, "μ": -6, "m": -3,
                    "": 0, "k": 3, "K": 3, "M": 6, "Meg": 6, "G": 9, "T": 12}
_HEADERS = {
    "voltages/currents", "table of dc results", "dc results", "dc operating point",
    "outputs", "nodal voltages", "currents", "other voltages",
    "name value", "name value unit", "parameter value", "parameter value unit",
}
_READING = re.compile(
    r"(?P<label>[^\s=:;()\[\]]{1,160}(?:[ \t]*(?:\[[^()\[\]\t;]{1,96}\]|\([^()\[\]\t;]{1,96}\)))?)"
    r"(?:[ \t]*[=:;][ \t]*|[ \t]+)"
    r"(?P<display>(?P<number>[+-]?(?:[0-9]+(?:[.,][0-9]*)?|[.,][0-9]+)(?:[eE][+-]?[0-9]+)?)"
    r"(?:(?:[ \t]*;)?[ \t]*(?P<unit>[A-Za-zµμ]{1,4}|\[[A-Za-zµμ]{1,4}\]))?)"
)


class Reading(TypedDict):
    """A TINA label, its original display text and the normalized SI reading."""

    label: str
    kind: str
    display: str
    value: float
    unit: str


def _reading(line: str, number: int) -> Reading:
    """Validate one label and convert its displayed value to volts or amperes."""
    match = _READING.fullmatch(line)
    if not match:
        raise ValueError(f"Invalid DC reading on line {number}. Expected a label and one value.")
    label = match["label"]
    kind, expected = "output", ""
    for start, details in _KINDS.items():
        if label.upper().startswith(start):
            if len(label) == len(start):
                raise ValueError(f"Missing DC label on line {number}.")
            kind, expected = details
            break
    suffix = (match["unit"] or "").strip("[]")
    unit = suffix[-1:] or expected
    prefix = suffix[:-1]
    if unit not in {"V", "A"} or prefix not in PREFIX_EXPONENTS or (expected and unit != expected):
        raise ValueError(f"Missing, conflicting or unsupported DC unit on line {number}.")
    mantissa, _, exponent = match["number"].lower().replace(",", ".").partition("e")
    if len(exponent) > 5:
        raise ValueError(f"Invalid DC exponent on line {number}.")
    value = float(f"{mantissa}e{int(exponent or '0') + PREFIX_EXPONENTS[prefix]}")
    if not math.isfinite(value) or (value == 0 and any(c in "123456789" for c in mantissa)):
        raise ValueError(f"DC value out of range on line {number}.")
    return {"label": label, "kind": kind, "display": match["display"], "value": value, "unit": unit}


def parse_dc_table(data: bytes, offset: int, limit: int) -> dict[str, object]:
    """Return paged DC readings and whole-table counts, rejecting malformed rows.

    Input is a bounded text export. Offset is zero-based and limit is the requested
    page size. Values are signed SI quantities. Invalid input raises ValueError.
    """
    counts = {key: 0 for key in ("node_voltage", "component_voltage", "component_current", "output")}
    rows = []
    count = 0
    encoding = "utf-8-sig"
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        encoding = "utf-16"
    elif not data.isascii() and not data.startswith(b"\xef\xbb\xbf"):
        try:
            data.decode("utf-8")
        except UnicodeDecodeError:
            encoding = "cp1252"
    with io.TextIOWrapper(io.BytesIO(data), encoding=encoding) as stream:
        for number, line in enumerate(iter(lambda: stream.readline(MAX_LINE + 1), ""), 1):
            if len(line) > MAX_LINE or "\x00" in line:
                raise ValueError(f"Invalid or oversized DC line {number}.")
            line = line.strip()
            if not line or line.startswith(("#", "*")):
                continue
            if " ".join(line.rstrip(":").replace(";", " ").casefold().split()) in _HEADERS:
                continue
            reading = _reading(line, number)
            counts[reading["kind"]] += 1
            if offset <= count < offset + limit:
                rows.append(reading)
            count += 1
    if not count:
        raise ValueError("No DC readings found. Check the table filters and export format.")
    return {"row_count": count, "counts": counts, "offset": offset, "rows": rows}
