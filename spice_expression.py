"""Bounded arithmetic for numeric SPICE defaults. Never run host code or a simulator."""

from collections.abc import Callable
from dataclasses import replace
import math
import operator
import re

from model_fields import Component, number

MAX_CHARS = 240
_MAX_TOKENS = 96
_MAX_DEPTH = 16
_TOKEN = re.compile(r"(?:\d+\.?\d*|\.\d+)(?:[Ee][+-]?\d{1,3})?[A-Za-z]*|[A-Za-z_][A-Za-z_0-9]{0,47}|\*\*|[()+\-*/^,]")
# Binding powers implement left-associative arithmetic and right-associative powers.
_BINARY = {"+": (1, 2, operator.add), "-": (1, 2, operator.sub),
           "*": (3, 4, operator.mul), "/": (3, 4, operator.truediv),
           "^": (6, 6, math.pow), "**": (6, 6, math.pow)}
_FUNCTIONS = {"ABS": (1, abs), "SQRT": (1, math.sqrt), "EXP": (1, math.exp),
              "LN": (1, math.log), "LOG10": (1, math.log10), "MIN": (2, min),
              "MAX": (2, max), "POW": (2, math.pow), "PWR": (2, lambda x, y: math.pow(abs(x), y))}


def tokens(text: str) -> list[str]:
    """Tokenize an entire expression, rejecting gaps and control characters."""
    if not 1 <= len(text) <= MAX_CHARS or not text.isascii():
        raise ValueError("Expected a SPICE expression of 1–240 ASCII characters.")
    result = []
    pos = 0
    while pos < len(text):
        if text[pos] in " \t":
            pos += 1
            continue
        match = _TOKEN.match(text, pos)
        if not match or len(result) >= _MAX_TOKENS:
            raise ValueError("Unsupported SPICE expression token or more than 96 tokens.")
        result.append(match[0].upper())
        pos = match.end()
    return result + [""]


class _Parser:
    """Precedence parser with explicit name lookup and a fixed arithmetic allowlist."""

    def __init__(self, text: str, lookup: Callable[[str], float]):
        self.tokens = tokens(text)
        self.pos = 0
        self.lookup = lookup

    def consume(self, expected: str) -> None:
        if self.tokens[self.pos] != expected:
            raise ValueError("Unexpected SPICE expression syntax.")
        self.pos += 1

    def expression(self, minimum: int = 0, depth: int = 0) -> float:
        if depth >= _MAX_DEPTH:
            raise ValueError("SPICE expression nesting exceeds 16 levels.")
        token = self.tokens[self.pos]
        self.pos += 1
        if token in ("+", "-"):
            value = self.expression(5, depth + 1) * (-1 if token == "-" else 1)
        elif token == "(":
            value = self.expression(0, depth + 1)
            self.consume(")")
        elif token and (token[0].isdigit() or token[0] == "."):
            # Preserve F alone as the femto multiplier, while accepting 5V and 10pF.
            unit = next((u for u in ("OHM", "HZ", "V", "A", "S", "F") if token.endswith(u)), "raw")
            value = number(token.encode("ascii"), unit)
        elif token and (token[0].isalpha() or token[0] == "_"):
            if self.tokens[self.pos] != "(":
                value = self.lookup(token)
            else:
                if token not in _FUNCTIONS:
                    raise LookupError(token)
                arity, function = _FUNCTIONS[token]
                self.consume("(")
                args = [self.expression(0, depth + 1)]
                if arity == 2:
                    self.consume(",")
                    args.append(self.expression(0, depth + 1))
                self.consume(")")
                value = function(*args)
        else:
            raise ValueError("Expected a SPICE number, parameter or function.")
        while self.tokens[self.pos] in _BINARY:
            left, right, operation = _BINARY[self.tokens[self.pos]]
            if left < minimum:
                break
            self.pos += 1
            value = operation(value, self.expression(right, depth + 1))
            if not math.isfinite(value):
                raise ValueError("Nonfinite intermediate result.")
        if not math.isfinite(value):
            raise ValueError("Nonfinite SPICE expression.")
        return value


def resolve(fields: dict[str, Component], prefix: str) -> dict[str, Component]:
    """Resolve lexical references, omitting unknown names. Raise ValueError on cycles or invalid arithmetic."""
    resolved: dict[str, Component] = {}
    active: set[str] = set()
    unavailable: set[str] = set()
    heights: dict[str, int] = {}

    def visit(key: str) -> Component:
        if key in resolved:
            return resolved[key]
        if key in unavailable:
            raise LookupError(key)
        if key in active or len(active) >= _MAX_DEPTH:
            raise ValueError(f"Cycle or dependency depth above 16 at {key}.")
        field = fields[key]
        if field.expression is None:
            resolved[key] = field
            heights[key] = 1
            return field
        scope = key[len(prefix):].partition("@")[0].split("/")
        scopes = ["/".join(scope[:i]) for i in range(len(scope), 0, -1) if scope[i-1].startswith("SUB:")]
        dependencies = []

        def lookup(name: str) -> float:
            for parent in (*scopes, "GLOBAL"):
                target = f"{prefix}{parent}@{name}"
                if target in fields:
                    if target not in dependencies:
                        dependencies.append(target)
                    return visit(target).value
            if name == "PI":
                return math.pi
            raise LookupError(name)

        active.add(key)
        try:
            try:
                parser = _Parser(field.expression, lookup)
            except ValueError as exc:
                # Vendor control expressions can use a different language. Keep the name
                # reserved so its dependents cannot accidentally inherit a global value.
                raise LookupError(key) from exc
            value = parser.expression()
            parser.consume("")
        except LookupError:
            unavailable.add(key)
            raise
        except ArithmeticError as exc:
            raise ValueError(f"SPICE arithmetic failed at {key}. Check divisors and ranges.") from exc
        finally:
            active.remove(key)
        heights[key] = 1 + max((heights[dep] for dep in dependencies), default=0)
        if heights[key] > _MAX_DEPTH:
            raise ValueError(f"Dependency depth above 16 at {key}.")
        resolved[key] = replace(field, value=value, dependencies=tuple(dependencies))
        return resolved[key]

    for name in fields:
        try:
            visit(name)
        except LookupError:
            # A missing symbol may be supplied by the simulator. Never guess its value.
            continue
    return {key: resolved[key] for key in fields if key in resolved}
