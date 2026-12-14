"""Copy-on-write support for observed TINA-TI OBSS passive component records."""

from collections import Counter
from dataclasses import dataclass
import hashlib
import math
from pathlib import Path
import re
import struct
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field

import files

Unit = Literal["ohm", "F", "H"]
_REFERENCE = r"^[A-Za-z][A-Za-z0-9_.+ -]{0,31}$"
Reference = Annotated[str, Field(pattern=_REFERENCE)]
Value = Annotated[float, Field(gt=0, strict=True, allow_inf_nan=False)]


class Setting(BaseModel):
    """One positive SI value with an explicit unit to check against the record type."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    unit: Unit
    value: Value


Changes = Annotated[dict[Reference, Setting], Field(min_length=1, max_length=32)]

# Empirical OBSS V1.10 layout from TINA-TI 9 EXAMPLES, not a published format.
_MAGIC = b"OBSS\x1a\x01" + bytes(5)
_DESCRIPTION = b"\x14Circuit Description\0\x06V1.10\0"
_RECORD = struct.Struct("<HHI")
_NUMBER = struct.Struct("<d")
# Record tag -> (unit, bytes from value start to record end before revision 66).
_PASSIVES = {0x20A: ("ohm", 71), 0x20B: ("F", 81), 0x20C: ("H", 80)}
_REVISIONS = {53, 54, 55, 57, 66}
_MAX_RECORDS = 100_000


@dataclass(frozen=True)
class Component:
    """One verified top-level passive, including its byte offset in the source snapshot."""

    reference: str
    unit: str
    value: float
    offset: int


def _passive(data: bytes, start: int, end: int, tag: int, revision: int) -> Component:
    """Decode only records with matching length, pin count, ID and numeric field markers."""
    unit, tail = _PASSIVES[tag]
    if revision not in _REVISIONS:
        raise ValueError(f"Unsupported passive record revision {revision}. Use a compatible TINA copy.")
    # Revision 66 adds one trailing byte for capacitors and inductors.
    offset = end - tail - int(revision == 66 and tag != 0x20A)
    if offset < start + 92:
        raise ValueError("Truncated passive component record.")
    # Four 16-bit coordinates, flags, then a length-prefixed NUL-terminated label.
    label_start = start + 10
    length = data[start + 9]
    terminator = label_start + length - 1
    pins = b"\x02" if revision == 53 else b"\x02\0\0\0"
    identity = terminator + 3 + len(pins)
    if (not 2 <= length <= 33 or data[terminator] != 0
            or data[terminator + 3:identity] != pins):
        raise ValueError("Unsupported passive label or pin layout.")
    size = data[identity]
    if (size not in (23, 25) or identity + size >= offset - 3 or data[identity + size] != 0
            or not re.fullmatch(rb"(?:T_)?[0-9A-Fa-f]{8}[0-9]{14}", data[identity + 1:identity + size])):
        raise ValueError("Unsupported passive identity field.")
    marker = b"\x01\0\x01" if revision == 66 else b"\0\0\x01"
    if data[offset - 3:offset] != marker or data[offset + 12] != 1:
        raise ValueError("Unrecognized component value layout.")
    value = _NUMBER.unpack_from(data, offset)[0]
    if not math.isfinite(value) or value < 0:
        raise ValueError("Invalid passive component value.")
    return Component(data[label_start:terminator].decode("ascii").strip(), unit, value, offset)


def inspect(data: bytes) -> dict[str, Component]:
    """Index supported top-level records by label. Reject malformed or ambiguous schematics."""
    if not data.startswith(_MAGIC) or len(data) > files.SCHEMATIC_BYTES:
        raise ValueError("Expected an OBSS TINA schematic up to 16 MiB.")
    cursor = len(_MAGIC)
    parts = {}
    references = Counter()
    for index in range(_MAX_RECORDS):
        start = cursor + _RECORD.size
        if start > len(data):
            raise ValueError("Missing TINA record header or terminator.")
        tag, revision, length = _RECORD.unpack_from(data, cursor)
        cursor = start + length
        if cursor > len(data):
            raise ValueError("Truncated TINA record.")
        if index == 0 and ((tag, revision) != (2, 0) or not data.startswith(_DESCRIPTION, start, cursor)):
            raise ValueError("Expected a TINA V1.10 circuit description.")
        if (index == 1 and (tag != 0x200 or revision not in (20, 21))) or (index > 1 and tag == 0x200):
            raise ValueError("Expected a single top-level circuit.")
        if tag == 0xff:
            if revision or length or data[cursor:] not in (b"", b"\xff"):
                raise ValueError("Unexpected TINA file trailer.")
            if any(references[name.lower().encode("ascii")] != 1 for name in parts):
                raise ValueError("Ambiguous component reference. Use a schematic with unique labels.")
            return parts
        if 0x200 < tag < 0x300 and length >= 12:
            size = data[start + 9]
            if 2 <= size <= 33 and 10 + size <= length and data[start + 9 + size] == 0:
                label = data[start + 10:start + 9 + size].strip().lower()
                references[label] += 1
        if tag in _PASSIVES:
            part = _passive(data, start, cursor, tag, revision)
            if not re.fullmatch(_REFERENCE, part.reference):
                raise ValueError("Unsupported passive reference.")
            parts[part.reference] = part
    raise ValueError("Schematic exceeds the record limit.")


@dataclass(frozen=True)
class Snapshot:
    """One bounded workspace source used unchanged for all variants of a sweep."""

    source: str
    data: bytes
    parts: dict[str, Component]
    sha256: str

    @classmethod
    def load(cls, root: Path, source: str) -> "Snapshot":
        """Read and validate a private workspace schematic or raise ValueError or OSError."""
        path = files.workspace_file(root, source, files.SCHEMATICS)
        data = files.read_file(path, files.SCHEMATIC_BYTES)
        return cls(source, data, inspect(data), hashlib.sha256(data).hexdigest())

    def check(self, changes: dict[str, Setting]) -> None:
        """Require exact, uniquely identified component labels and matching SI units."""
        for reference, setting in changes.items():
            if reference not in self.parts:
                raise ValueError(f"Unknown or unsupported passive {reference}. Check tina_list_components.")
            if setting.unit != self.parts[reference].unit:
                raise ValueError(f"Expected {self.parts[reference].unit} for {reference}.")

    def write(self, root: Path, filename: str, changes: dict[str, Setting]) -> dict:
        """Create a new verified schematic, preserving the source and every other byte."""
        target = files.workspace_file(root, filename, files.SCHEMATICS)
        self.check(changes)
        output = bytearray(self.data)
        for reference, setting in changes.items():
            _NUMBER.pack_into(output, self.parts[reference].offset, setting.value)
        data = bytes(output)
        checked = inspect(data)
        for name, part in self.parts.items():
            expected = changes[name].value if name in changes else part.value
            if checked[name].value != expected:
                raise ValueError("Schematic verification failed before writing.")
        info = files.create_file(target, data)
        return {**info, "filename": filename, "sha256": hashlib.sha256(data).hexdigest(),
                "source": self.source, "source_sha256": self.sha256, "changes": {
                    name: {"previous": self.parts[name].value, **setting.model_dump()}
                    for name, setting in changes.items()
                }}
