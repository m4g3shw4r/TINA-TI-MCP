"""Parse one numeric TINA diagram export without loading all rows into memory."""

import csv
import io
import math
import re

MAX_COLUMNS = 32
MAX_LINE = 4096


def _fields(line: str, delimiter: str | None) -> list[str]:
    """Split a record while preserving empty delimited cells for validation."""
    if delimiter is None:
        return line.split()
    try:
        return [cell.strip() for cell in next(csv.reader([line], delimiter=delimiter, strict=True))]
    except csv.Error as exc:
        raise ValueError("Malformed quoted field. Export one table with one row per line.") from exc


def _numbers(cells: list[str], decimal_comma: bool, number: int) -> list[float]:
    """Convert a single row or report the source line of the first invalid value."""
    try:
        values = [float(v.replace(",", ".") if decimal_comma else v) for v in cells]
    except ValueError as exc:
        raise ValueError(f"Expected numeric data on line {number}. Check units and delimiter.") from exc
    if not all(math.isfinite(v) for v in values):
        raise ValueError(f"Non-finite value on line {number}.")
    return values


def summarize(data: bytes, offset: int, limit: int) -> dict:
    """Return a page of samples and full-table extrema. Raise ValueError on invalid data."""
    stream = io.TextIOWrapper(io.BytesIO(data), encoding="utf-8-sig")
    count = 0
    rows = []
    headers = None
    label_source = "header"
    delimiter = None
    with stream:
        for number, line in enumerate(iter(lambda: stream.readline(MAX_LINE + 1), ""), 1):
            if len(line) > MAX_LINE:
                raise ValueError(f"Line {number} exceeds {MAX_LINE} characters.")
            line = line.strip(" \r\n")
            if not line or line.startswith(("#", "*")):
                continue
            first = headers is None
            if first:
                delimiter = next((d for d in ("\t", ";", ",") if d in line), None)
            cells = _fields(line, delimiter)
            if first:
                if not 2 <= len(cells) <= MAX_COLUMNS:
                    raise ValueError("Expected 2 to 32 columns with the independent variable first.")
                if not re.match(r"(?i)^[+-]?(?:\d|[.,]\d|nan$|inf(?:inity)?$)", cells[0]):
                    if any(not cell or len(cell) > 128 for cell in cells):
                        raise ValueError("Use nonempty column names of at most 128 characters.")
                    headers = cells
                    continue
                headers = ["x"] + [f"trace_{i}" for i in range(1, len(cells))]
                label_source = "position"
            if len(cells) != len(headers):
                raise ValueError(f"Unexpected column count at line {number}. Export one table.")
            values = _numbers(cells, delimiter in ("\t", ";"), number)
            if count == 0:
                minima = values.copy()
                maxima = values.copy()
                min_at = [values[0]] * len(values)
                max_at = min_at.copy()
            for index, value in enumerate(values):
                if value < minima[index]:
                    minima[index], min_at[index] = value, values[0]
                if value > maxima[index]:
                    maxima[index], max_at[index] = value, values[0]
            if offset <= count < offset + limit:
                rows.append(values)
            count += 1
    if not count:
        raise ValueError("No samples found. Export a numeric trace table.")
    return {
        "columns": headers, "label_source": label_source, "row_count": count, "offset": offset, "rows": rows,
        "extrema": [
            {"column": name, "min": minima[i], "min_at_x": min_at[i],
             "max": maxima[i], "max_at_x": max_at[i]}
            for i, name in enumerate(headers)
        ],
    }
