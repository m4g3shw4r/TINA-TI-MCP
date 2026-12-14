"""Read embedded TINA-TI model parameters and patch bounded SPICE literals."""

from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
import math
import re
import struct

# Observed TINA-TI 9 two-terminal diodes, NPN, PNP, level-3 MOSFET and standard op-amp.
PINS = {0x218: 2, 0x241: 2, 0x258: 3, 0x259: 3, 0x25A: 3, 0x256: 5}
_DIODE = {"IS": "A", "N": "1", "RS": "ohm", "BV": "V", "IBV": "A", "VJ": "V",
          "CJ": "F", "CJO": "F", "TT": "s", "IKF": "A", "ISR": "A", "NR": "1"}
_BJT = {"IS": "A", "BF": "1", "BR": "1", "NF": "1", "NR": "1", "VAF": "V", "VAR": "V",
        "IKF": "A", "IKR": "A", "RB": "ohm", "RC": "ohm", "RE": "ohm", "CJE": "F",
        "CJC": "F", "TF": "s", "TR": "s"}
_MOS = {"VTO": "V", "KP": "A/V^2", "RS": "ohm", "RD": "ohm", "IS": "A"}
_UNITS = {"D": _DIODE, "NPN": _BJT, "PNP": _BJT, "NMOS": _MOS, "PMOS": _MOS}
# (record tag, descriptor) -> (SPICE model class, bytes after manufacturer, allowed keys).
_CARDS = {
    (0x218, b"Standard"): (b"D", 36, _DIODE),
    (0x241, b"Standard"): (b"D", 36, _DIODE),
    (0x258, b"SPICE-BJT (3F5)"): (b"NPN", 49, _BJT),
    (0x259, b"SPICE-BJT (3F5)"): (b"PNP", 49, _BJT),
}
# (tag, descriptor, embedded byte count, trailer byte count) -> binary64 indices.
_BINARY = {
    (0x256, b"Standard", 160, 20): {0: ("AOL", "1"), 1: ("RIN", "ohm"), 2: ("ROUT", "ohm"),
                                   3: ("SR", "V/s"), 6: ("VOS", "V")},
    (0x25A, b"Spice Level-3", 280, 152): {0: ("VTO", "V"), 1: ("KP", "A/V^2")},
    (0x258, b"SPICE-BJT", 304, 48): {0: ("IS", "A")},
    (0x259, b"SPICE-BJT", 304, 48): {0: ("IS", "A")},
}
_SIGNED = {"VOS", "VTO"}
_NONNEGATIVE = {"RS", "RD", "RB", "RC", "RE", "ROUT", "CJ", "CJO", "CJE", "CJC", "TT", "TF", "TR",
                "IBV", "ISR"}
_MAX_LINES = 64
_HEADER = re.compile(rb"(?i)\s*\.model\s+([a-z0-9_.+-]+)\s+(d|npn|pnp)(?=[\s(]|$)\s*(\(?)")
_ASSIGN = re.compile(rb"(?i)([a-z][a-z0-9]*)\s*=\s*([^\s()]+)")
_NUMBER = re.compile(rb"([+-]?(?:\d+\.?\d*|\.\d+))([Ee][+-]?\d{1,3})?([a-zA-Z]*)")
_SCALE = {b"": 0, b"f": -15, b"p": -12, b"n": -9, b"u": -6, b"m": -3, b"k": 3,
          b"meg": 6, b"g": 9, b"t": 12}


@dataclass(frozen=True)
class Literal:
    """Location and framing of one numeric token in the unchanged input snapshot."""

    size: int
    line: int | None
    lengths: tuple[int, ...]


@dataclass(frozen=True)
class Component:
    """An editable field with its absolute file position and optional embedded model context."""

    reference: str
    unit: str
    value: float
    offset: int
    model: str | None = None
    literal: Literal | None = None
    kind: str | None = None
    expression: str | None = None
    dependencies: tuple[str, ...] = ()

    def metadata(self) -> dict[str, object]:
        """Return public model identity for listings and change reports, if embedded."""
        info: dict[str, object] = {"model": self.model} if self.model is not None else {}
        if self.kind:
            info["kind"] = self.kind
        if self.expression is not None:
            info.update(expression=self.expression, dependencies=list(self.dependencies))
        return info


def model_unit(kind: str, key: str) -> str | None:
    """Return a known device unit, or raw SPICE scale for untyped macro parameters."""
    return "raw" if kind == "PARAM" else _UNITS.get(kind, {}).get(key)


def validate(key: str, value: float) -> None:
    """Reject nonfinite or out-of-domain values for a recognized model parameter."""
    if not math.isfinite(value):
        raise ValueError(f"Expected a finite model value for {key}.")
    if key in _SIGNED:
        return
    if key in _NONNEGATIVE:
        if value < 0:
            raise ValueError(f"Expected a nonnegative model value for {key}.")
    elif value <= 0:
        raise ValueError(f"Expected a positive model value for {key}.")


def number(raw: bytes, unit: str) -> float:
    """Convert a SPICE literal with an optional scale and matching unit to base units."""
    match = _NUMBER.fullmatch(raw)
    if not match:
        raise ValueError("Expected a literal SPICE number.")
    mantissa, exponent, suffix = match.groups()
    suffix = suffix.lower()
    # F alone means femto in SPICE. PF, for example, means picofarads.
    if unit != "raw" and suffix not in _SCALE and suffix.endswith(unit.lower().encode("ascii")):
        suffix = suffix[:-len(unit)]
    if suffix not in _SCALE:
        raise ValueError("Unsupported SPICE scale or unit.")
    power = int(exponent[1:]) if exponent else 0
    value = float(mantissa + b"e" + str(power + _SCALE[suffix]).encode("ascii"))
    if value == 0 and any(c in b"123456789" for c in mantissa):
        raise ValueError("SPICE number underflow.")
    return value


def _string(data: bytes, pos: int, end: int) -> tuple[bytes, int]:
    """Decode an OBSS byte-length string whose length includes its trailing NUL."""
    if pos >= end or not data[pos] or pos + data[pos] >= end or data[pos + data[pos]] != 0:
        raise ValueError("Malformed model string.")
    return data[pos + 1:pos + data[pos]], pos + data[pos] + 1


def _card(data: bytes, pos: int, end: int, record_length: int, label: str, name: str,
          kind: bytes, trailer: int, units: dict[str, str]) -> list[Component]:
    """Parse a single simple .MODEL card. Ignore unsupported syntax as a whole."""
    if pos + 4 > end:
        raise ValueError("Missing SPICE line count.")
    count = struct.unpack_from("<I", data, pos)[0]
    pos += 4
    if not 1 <= count <= _MAX_LINES:
        return []
    parts = []
    seen = set()
    opened = closed = False
    for index in range(count):
        line = pos
        raw, pos = _string(data, pos, end)
        if pos + 4 > end or data[pos:pos + 4] != bytes(4):
            raise ValueError("Malformed SPICE line trailer.")
        pos += 4
        if index == 0:
            header = _HEADER.match(raw)
            if not header or header[1].upper() != name.upper().encode("ascii") or header[2].upper() != kind:
                return []
            opened = bool(header[3])
            cursor = header.end()
        else:
            cursor = int(raw.startswith(b"+"))
        while cursor < len(raw):
            if raw[cursor] in b" \t":
                cursor += 1
                continue
            if closed:
                return []
            if raw[cursor] == ord(")"):
                closed = True
                cursor += 1
                continue
            token = _ASSIGN.match(raw, cursor)
            if not token or not _NUMBER.fullmatch(token[2]):
                return []
            cursor = token.end()
            key = token[1].upper().decode("ascii")
            if key in seen:
                return []
            seen.add(key)
            if key in units:
                value = number(token[2], units[key])
                validate(key, value)
                parts.append(Component(f"{label}@{key}", units[key], value, line + 1 + token.start(2),
                                       name, Literal(len(token[2]), line, (record_length,)), kind.decode("ascii")))
    _, pos = _string(data, pos, end)
    if end - pos != trailer:
        raise ValueError("Unexpected embedded model trailer.")
    return parts if opened == closed else []


def read(data: bytes, start: int, end: int, footprint: int, tag: int, revision: int,
         label: str) -> list[Component]:
    """Return editable fields for a bounded record, skipping library links and unknown layouts."""
    _, after = _string(data, footprint, end)
    pos = after + (54 if revision == 66 else 52)
    marker = b"\x01\0" if revision == 66 else b"\0\0"
    if pos >= end or data[pos - 3:pos - 1] != marker or data[pos - 1] > 1:
        return []
    raw_name, pos = _string(data, pos, end)
    descriptor, pos = _string(data, pos, end)
    if pos + 2 > end or not re.fullmatch(rb"[!A-Za-z0-9_.+-]{1,64}", raw_name):
        return []
    name = raw_name.decode("ascii")
    if data[pos] == 1 and (tag, descriptor) in _CARDS:
        # The final four bytes of the record header are its payload length.
        return _card(data, pos + 1, end, start - 4, label, name, *_CARDS[tag, descriptor])
    if data[pos:pos + 2] != b"\0\x01" or pos + 4 > end:
        return []
    size = struct.unpack_from("<H", data, pos + 2)[0]
    pos += 4
    fields = _BINARY.get((tag, descriptor, size, end - pos - size), {})
    parts = []
    for index, (key, unit) in fields.items():
        offset = pos + index * 8
        value = struct.unpack_from("<d", data, offset)[0]
        validate(key, value)
        parts.append(Component(f"{label}@{key}", unit, value, offset, name))
    return parts


def patches(data: bytes, edits: Iterable[tuple[Component, float | str]], limit: int) -> dict[int, tuple[int, bytes]]:
    """Plan replacements in original coordinates. Reject line and file overflow before any write."""
    result = {}
    lines = Counter()
    records = Counter()
    total = len(data)
    for field, value in edits:
        span = field.literal
        if span is None:
            if isinstance(value, str):
                raise ValueError("Only text SPICE assignments accept expressions.")
            result[field.offset] = (8, struct.pack("<d", value))
            continue
        if value == field.value and field.expression is None:
            continue
        text = "{" + value + "}" if isinstance(value, str) else repr(value).removesuffix(".0")
        raw = text.encode("ascii")
        result[field.offset] = (span.size, raw)
        delta = len(raw) - span.size
        total += delta
        if span.line is not None:
            lines[span.line] += delta
        for offset in span.lengths:
            records[offset] += delta
    for line, delta in lines.items():
        size = data[line] + delta
        if size > 255:
            raise ValueError("Edited model line exceeds 254 characters. Use a shorter numeric value.")
        result[line] = (1, bytes([size]))
    if total > limit:
        raise ValueError("Edited file exceeds the size limit.")
    for offset, delta in records.items():
        size = struct.unpack_from("<I", data, offset)[0] + delta
        result[offset] = (4, struct.pack("<I", size))
    return result
