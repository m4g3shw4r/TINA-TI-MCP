"""Bounded file operations for a trusted, private simulation directory."""

import hashlib
import os
import re
import stat
import tempfile
from pathlib import Path

NETLIST_BYTES = 64 * 1024
EXPORT_BYTES = 8 * 1024 * 1024
SCHEMATIC_BYTES = 16 * 1024 * 1024
MAX_ENTRIES = 10_000
NETLISTS = {".cir", ".lib", ".mod", ".inc"}
EXPORTS = {".txt", ".csv", ".tsv"}
SCHEMATICS = {".tsc"}


def _linked(info: os.stat_result) -> bool:
    """Reject symlinks, junctions and other Windows reparse points."""
    return stat.S_ISLNK(info.st_mode) or bool(
        getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def directory(path: Path) -> Path:
    """Return an absolute local directory, raising ValueError for unsafe roots."""
    if not path.is_absolute() or ".." in path.parts:
        raise ValueError("Use an absolute local directory without parent traversal.")
    if os.name == "nt" and path.drive.upper() not in {"C:", "D:"}:
        raise ValueError("Choose a local directory on C: or D:.")
    for part in (*reversed(path.parents), path):
        info = part.lstat()
        if _linked(info) or not stat.S_ISDIR(info.st_mode):
            raise ValueError("Use an existing directory without links or junctions.")
    return path


def workspace_file(root: Path, name: str, extensions: set[str]) -> Path:
    """Return one file under root or raise ValueError for invalid names or types."""
    if (not re.fullmatch(r"[\w() +.,@#%=\[\]-]{1,180}", name)
            or name.startswith((".", " ")) or Path(name).suffix.lower() not in extensions
            or re.fullmatch(r"(?i)con|prn|aux|nul|(?:com|lpt)[0-9¹²³]", name.split(".")[0].rstrip())):
        raise ValueError("Use one plain filename ending in " + ", ".join(sorted(extensions)))
    return directory(root) / name


def catalog(root: Path, examples: bool) -> dict[str, Path]:
    """Map relative names to regular files. Limit traversal to the examples tree."""
    allowed = SCHEMATICS if examples else SCHEMATICS | EXPORTS | NETLISTS
    pending = [directory(root)]
    found = {}
    count = 0
    while pending:
        folder = pending.pop()
        with os.scandir(folder) as entries:
            for entry in entries:
                count += 1
                if count > MAX_ENTRIES:
                    raise ValueError("More than 10,000 entries. Choose a smaller folder.")
                info = entry.stat(follow_symlinks=False)
                if _linked(info):
                    continue
                path = Path(entry.path)
                if examples and stat.S_ISDIR(info.st_mode):
                    pending.append(path)
                elif stat.S_ISREG(info.st_mode) and path.suffix.lower() in allowed:
                    found[path.relative_to(root).as_posix()] = path
    return found


def read_file(path: Path, maximum: int) -> bytes:
    """Read one bounded regular file, rejecting links or a changed file identity."""
    info = path.lstat()
    if _linked(info) or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise ValueError("Select a regular file without links.")
    with path.open("rb") as stream:
        if not os.path.samestat(info, os.fstat(stream.fileno())):
            raise ValueError("File changed while opening. Retry with a stable copy.")
        data = stream.read(maximum + 1)
    if len(data) > maximum:
        raise ValueError(f"File exceeds {maximum} bytes. Use a smaller export or model.")
    return data


_INCLUDE = re.compile(rb"""(?i)\.inc(?:lude)?[ \t]+(?:"([^"]+)"|'([^']+)'|([^ \t;]+))[ \t]*(?:;.*)?""")
_MAX_INCLUDE_DEPTH = 8
_MAX_MODEL_FILES = 16


def expand_includes(root: Path, source: str, data: bytes) -> tuple[bytes, dict[str, str]]:
    """Inline plain workspace .inc/.include operands, returning a bounded deck and pinned child hashes."""
    seen = {source.casefold()}
    hashes = {}
    budget = len(data)

    def expand(content: bytes, depth: int) -> bytes:
        nonlocal budget
        output = bytearray()
        for line in content.splitlines(keepends=True):
            text = line.strip()
            if depth and re.match(rb"(?i)\.end(?:\s|;|$)", text):
                raise ValueError("Included fragments must not terminate the parent deck with .END.")
            if not re.match(rb"(?i)\.inc(?:lude)?\b", text):
                output.extend(line)
                continue
            match = _INCLUDE.fullmatch(text)
            if not match or depth >= _MAX_INCLUDE_DEPTH or len(seen) >= _MAX_MODEL_FILES:
                raise ValueError("Use one workspace include name, up to eight levels and 16 files total.")
            name = next(part for part in match.groups() if part is not None).decode("utf-8")
            path = workspace_file(root, name, NETLISTS)
            if name.casefold() in seen:
                raise ValueError(f"Repeated or cyclic SPICE include at {name}.")
            seen.add(name.casefold())
            child = read_file(path, NETLIST_BYTES - budget)
            budget += len(child)
            hashes[name] = hashlib.sha256(child).hexdigest()
            block = expand(child.removeprefix(b"\xef\xbb\xbf"), depth + 1)
            output.extend(block)
            if not block.endswith((b"\n", b"\r")):
                output.extend(line[len(line.rstrip(b"\r\n")):])
        return bytes(output)

    body = data.removeprefix(b"\xef\xbb\xbf")
    return data[:len(data) - len(body)] + expand(body, 0), hashes


def create_file(path: Path, data: bytes) -> dict[str, str | int]:
    """Publish a complete new file with no replacement, even on a name collision."""
    with tempfile.NamedTemporaryFile(dir=path.parent, delete_on_close=False) as stream:
        stream.write(data)
        stream.close()
        try:
            os.link(stream.name, path)
        except FileExistsError as exc:
            raise ValueError("Name already exists. Supply a new filename.") from exc
    return {"path": str(path), "bytes": len(data)}


def netlist_bytes(text: str) -> bytes:
    """Check the envelope of a standalone ASCII SPICE deck. TINA checks syntax."""
    lines = text.strip().splitlines()
    if (len(lines) < 3 or lines[-1].strip().lower() != ".end"
            or not any(line.strip() and not line.lstrip().startswith("*") for line in lines[1:-1])):
        raise ValueError("Supply a title, a circuit body and a final .END line.")
    if not text.isascii() or any(ord(c) < 32 and c not in "\r\n\t" for c in text):
        raise ValueError("Use plain ASCII netlist text.")
    for number, line in enumerate(lines[:-1], 1):
        if len(line) > 1024 or re.match(
            r"(?i)^\s*\.(?:end|inc(?:lude)?|lib|load|control|shell|exec|savebias|loadbias)\b", line
        ):
            raise ValueError(f"Unsupported directive or long line at line {number}. Inline models.")
    data = ("\r\n".join(lines) + "\r\n").encode("ascii")
    if len(data) > NETLIST_BYTES:
        raise ValueError("Netlist exceeds 64 KiB after CRLF conversion.")
    return data
