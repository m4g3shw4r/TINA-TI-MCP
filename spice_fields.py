"""Numeric parameters in workspace SPICE files and framed TINA vendor subcircuits."""

from collections.abc import Iterable, Iterator
import math
import re
import struct

from model_fields import Component, Literal, model_unit, number
import spice_expression

# Scope names and the optional schematic instance prefix are separate from file paths.
_NAME = rb"[A-Za-z0-9_][A-Za-z0-9_.$+-]{0,47}"
_SUB = re.compile(rb"(?i)\.subckt\s+(" + _NAME + rb")(?=\s|$)")
_INSTANCE = re.compile(rb"(?i)(X[A-Za-z0-9_.$+-]{1,47})(?=\s)")
_MODEL = re.compile(rb"(?i)\.model\s+(" + _NAME + rb")\s+([a-z][a-z0-9_]{0,23})(?=[\s(]|$)\s*(\(?)")
_PARAM = re.compile(rb"(?i)\.params?\s+")
_DEFAULTS = re.compile(rb"(?i)(?:^|\s)params\s*:\s*")
_ASSIGN = re.compile(rb"(?i)([a-z_][a-z0-9_]{0,47})\s*=\s*(\{[^{}]+\}|'[^']+'|[^\s,(){}']+)(?=[\s,)]|$)")
_BLOCKED = re.compile(rb"(?i)\.(?:inc(?:lude)?|lib|load|control|shell|exec|savebias|loadbias|if|elseif|protect|prot|alter)\b")
# Counted string lists in revision 54–66 macro records. Require a matching pin table afterwards.
_FRAME = re.compile(rb"\x00\x01(..)\x00\x00(?=.[\x20-\x7e\t\x00])", re.S)
_MAX_LINES = 8192
_MAX_FIELDS = 2048
_MAX_DEPTH = 4
_MAX_CANDIDATES = 64
# Original line byte offset and text, excluding length byte and terminator.
Line = tuple[int, bytes]


def _external_lines(data: bytes) -> Iterator[Line]:
    """Yield lines with original byte positions, preserving BOM, comments and line endings on write."""
    offset = 3 if data.startswith(b"\xef\xbb\xbf") else 0
    if re.search(rb"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", data):
        raise ValueError("Expected plain SPICE text.")
    for index, line in enumerate(data[offset:].splitlines(keepends=True)):
        if index >= _MAX_LINES or len(line.rstrip(b"\r\n")) > 4096:
            raise ValueError("SPICE file exceeds 8192 lines or 4096 bytes per line.")
        yield offset, line.rstrip(b"\r\n")
        offset += len(line)


def _framed(data: bytes, start: int, end: int, pins: int) -> list[Line]:
    """Find one unambiguous bounded text list inside an OBSS macro, ignoring stored paths."""
    found = []
    for index, marker in enumerate(_FRAME.finditer(data, start, end)):
        if index >= _MAX_CANDIDATES:
            return []
        count = int.from_bytes(marker[1], "little")
        if not 2 <= count <= _MAX_LINES:
            continue
        pos = marker.end()
        lines = []
        for _ in range(count):
            if pos >= end or not data[pos]:
                break
            stop = pos + data[pos]
            if stop + 5 > end or data[stop:stop + 5] != bytes(5):
                break
            lines.append((pos + 1, data[pos + 1:stop]))
            pos = stop + 5
        else:
            if pos + 2 > end or data[pos] != 0 or not data[pos + 1]:
                continue
            flag = pos + 2 + data[pos + 1]
            if (flag + 5 > end or data[flag - 1] or data[flag] > 1
                    or struct.unpack_from("<I", data, flag + 1)[0] != pins
                    or not any(_SUB.match(raw.strip()) for _, raw in lines)):
                continue
            if found:
                return []
            found = lines
    return found


def _statements(lines: Iterable[Line]) -> Iterator[list[Line]]:
    """Group continuation lines without ever interpreting expressions or opening includes."""
    group = []
    for pos, raw in lines:
        text = raw.split(b";", 1)[0].rstrip()
        if not text or text.lstrip().startswith(b"*"):
            continue
        if _BLOCKED.match(text.lstrip()):
            raise ValueError("Unsupported SPICE directive. Expand workspace includes before parsing.")
        if not text.lstrip().startswith(b"+"):
            if group:
                yield group
            group = []
        group.append((pos, text))
    if group:
        yield group


def _defaults(group: list[Line]) -> tuple[list[Line], int, bytes] | None:
    """Find PARAMS: on the header or a continuation and return the preceding subcircuit token."""
    last = b""
    for index, (_, raw) in enumerate(group):
        marker = _DEFAULTS.search(raw)
        before = raw[:marker.start()] if marker else raw
        tokens = before.strip().removeprefix(b"+").split()
        if tokens:
            last = tokens[-1]
        if marker:
            return group[index:], marker.end(), last
    return None


def _check_parameters(group: list[Line], cursor: int, scope: str, seen: set[tuple[str, bytes]]) -> None:
    """Reject duplicates even when an expression makes one declaration uneditable."""
    for index, (_, raw) in enumerate(group):
        text = raw if index else raw[cursor:]
        for key in re.findall(rb"(?i)(?:^|[+,\s])([a-z_][a-z0-9_]{0,47})\s*=", text):
            ident = (scope, key.upper())
            if ident in seen:
                raise ValueError("Duplicate parameter in SPICE scope.")
            seen.add(ident)


def _assignments(lines: list[Line], cursor: int, opened: bool, scope: str, model: str,
                 kind: str, lengths: tuple[int, ...]) -> list[Component]:
    """Keep complete scalar assignments and exact source spans for later expression resolution."""
    fields = []
    closed = False
    for index, (pos, raw) in enumerate(lines):
        if index:
            cursor = raw.index(b"+") + 1
        while cursor < len(raw):
            if raw[cursor] in b" \t,":
                cursor += 1
                continue
            if closed:
                return []
            if raw[cursor] == ord(")"):
                closed = True
                cursor += 1
                continue
            token = _ASSIGN.match(raw, cursor)
            if not token:
                return []
            cursor = token.end()
            key = token[1].upper().decode("ascii")
            unit = model_unit(kind, key)
            if unit is None:
                continue
            expression = None
            if token[2][:1] in (b"{", b"'"):
                expression = token[2][1:-1].decode("ascii")
                value = 0.0  # Resolved only after forward declarations are known.
            else:
                try:
                    value = number(token[2], unit)
                except ValueError:
                    return []
                if not math.isfinite(value):
                    return []
            span = Literal(len(token[2]), pos - 1 if lengths else None, lengths)
            fields.append(Component(f"{scope}@{key}", unit, value, pos + token.start(2), model, span, kind, expression))
    return fields if opened == closed else []


def _parse(lines: Iterable[Line], prefix: str, lengths: tuple[int, ...]) -> dict[str, Component]:
    """Index unique declarations by lexical subcircuit, model and parameter name."""
    stack = []
    declarations = set()
    parameters = set()
    result = {}
    for group in _statements(lines):
        raw = group[0][1]
        cursor = len(raw) - len(raw.lstrip())
        first = raw[cursor:]
        opened = False
        scope = "/".join(stack)
        if re.match(rb"(?i)\.ends(?:\s|$)", first):
            if not stack:
                raise ValueError("Unexpected .ENDS in SPICE model.")
            stack.pop()
            continue
        if first.lower() == b".end":
            break
        if sub := _SUB.match(first):
            if len(stack) >= _MAX_DEPTH:
                raise ValueError("SPICE nesting exceeds four subcircuits.")
            stack.append("SUB:" + sub[1].upper().decode("ascii"))
            scope = "/".join(stack)
            if scope in declarations:
                raise ValueError("Duplicate SPICE subcircuit.")
            declarations.add(scope)
            defaults = _defaults(group)
            if defaults is None:
                continue
            group, cursor, _ = defaults
            kind, model = "PARAM", stack[-1][4:]
        elif instance := _INSTANCE.match(first):
            defaults = _defaults(group)
            if defaults is None:
                continue
            group, cursor, callee = defaults
            if not re.fullmatch(_NAME, callee):
                continue
            scope = (scope + "/" if scope else "") + "INST:" + instance[1].upper().decode("ascii")
            kind, model = "PARAM", callee.upper().decode("ascii")
        elif card := _MODEL.match(first):
            model = card[1].upper().decode("ascii")
            kind = card[2].upper().decode("ascii")
            scope = (scope + "/" if scope else "") + "MODEL:" + model
            if scope in declarations:
                raise ValueError("Duplicate SPICE model.")
            declarations.add(scope)
            cursor += card.end()
            opened = bool(card[3])
        elif param := _PARAM.match(first):
            scope = scope or "GLOBAL"
            kind, model = "PARAM", stack[-1][4:] if stack else "GLOBAL"
            cursor += param.end()
        elif re.match(rb"(?i)\.(?:subckt|model)\b", first):
            raise ValueError("Unsupported SPICE declaration.")
        else:
            continue
        if kind == "PARAM":
            _check_parameters(group, cursor, scope, parameters)
        for field in _assignments(group, cursor, opened, prefix + scope, model, kind, lengths):
            if field.reference in result:
                raise ValueError(f"Ambiguous SPICE field {field.reference}.")
            if len(result) >= _MAX_FIELDS:
                raise ValueError("SPICE input exceeds 2048 editable fields.")
            result[field.reference] = field
    if stack:
        raise ValueError("Unclosed SPICE subcircuit.")
    return spice_expression.resolve(result, prefix)


def external(data: bytes) -> dict[str, Component]:
    """Return editable numeric fields in a bounded workspace SPICE model or raise ValueError."""
    return _parse(_external_lines(data), "", ())


def macro(data: bytes, start: int, end: int, pins: int, prefix: str,
          lengths: tuple[int, ...]) -> dict[str, Component]:
    """Index a framed vendor macro. Unsupported vendor dialects leave the entire macro opaque."""
    lines = _framed(data, start, end, pins)
    return _parse(lines, prefix, lengths)
