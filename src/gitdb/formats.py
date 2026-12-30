"""CSV and JSON export and import with nothing but the standard library."""

from __future__ import annotations

import contextlib
import csv
import io
import json
import math
import os
from collections.abc import Callable, Iterator, Mapping, Sequence
from typing import Any, BinaryIO

from .documents import Document
from .errors import ValidationError
from .excel import Destination, document_rows

__all__ = ["from_csv", "from_json", "write_csv", "write_json"]


@contextlib.contextmanager
def _opened(target: Any, mode: str) -> Iterator[BinaryIO]:
    """Open a path, or pass a binary file object through without closing it."""
    if isinstance(target, (str, os.PathLike)):
        with open(target, mode) as handle:
            yield handle  # type: ignore[misc]
    else:
        yield target


@contextlib.contextmanager
def _text(target: Any, mode: str, encoding: str) -> Iterator[io.TextIOWrapper]:
    with _opened(target, mode) as handle:
        text = io.TextIOWrapper(handle, encoding=encoding, newline="")
        try:
            yield text
        finally:
            # Detaching flushes, and keeps the caller's file object open.
            text.detach()


def _csv_cell(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def write_csv(
    destination: Destination,
    documents: Sequence[Mapping[str, Any]],
    *,
    columns: Sequence[str] | None = None,
) -> list[str]:
    """Write ``documents`` as UTF-8 CSV with a header row and return the columns.

    Anything that is not a string is written as JSON, so nested values survive.
    Text is written as it is: a spreadsheet treats a cell starting with ``=`` as
    a formula, so do not open an export of untrusted data in one.
    """
    header, rows = document_rows(documents, columns)
    with _text(destination, "wb", "utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(header)
        writer.writerows([_csv_cell(value) for value in row] for row in rows)
    return header


def write_json(destination: Destination, documents: Sequence[Mapping[str, Any]]) -> int:
    """Write ``documents`` as one JSON array and return how many there were."""
    payload = json.dumps(list(documents), indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    with _opened(destination, "wb") as handle:
        handle.write(payload.encode("utf-8"))
    return len(documents)


def from_csv(
    source: Any,
    *,
    convert: Mapping[str, Callable[[str], Any]] | None = None,
    delimiter: str = ",",
) -> Iterator[Document]:
    """Yield one record per row of a CSV file with a header row.

    ``source`` is a path or a binary file object holding UTF-8. CSV has no types,
    so every value is text unless ``convert`` maps its column to a function, such
    as ``{"age": int, "tags": json.loads}``. Empty cells are left out. Rows with
    a different number of cells than the header are rejected.
    """
    converters = convert or {}
    with _text(source, "rb", "utf-8-sig") as handle:
        reader = csv.DictReader(handle, delimiter=delimiter, strict=True)
        try:
            names = reader.fieldnames or []
            if len(set(names)) != len(names):
                raise ValidationError("the CSV header repeats a column name")
            for row in reader:
                if None in row:
                    raise ValidationError(f"CSV line {reader.line_num} has too many cells")
                if any(value is None for value in row.values()):
                    raise ValidationError(f"CSV line {reader.line_num} has too few cells")
                yield {
                    name: _convert(converters.get(name), value, name, reader.line_num)
                    for name, value in row.items()
                    if value
                }
        except csv.Error as exc:
            raise ValidationError(f"CSV line {reader.line_num} is malformed: {exc}") from exc


def _convert(converter: Callable[[str], Any] | None, value: str, name: str, line: int) -> Any:
    if converter is None:
        return value
    try:
        return converter(value)
    except (TypeError, ValueError) as exc:
        raise ValidationError(f"CSV line {line}: cannot convert {name!r}: {exc}") from exc


def from_json(source: Any) -> Iterator[Document]:
    """Yield the records of a JSON array, a single object, or JSON Lines.

    ``source`` is a path or a binary file object holding UTF-8.
    """
    with _opened(source, "rb") as handle:
        text = handle.read().decode("utf-8-sig")
    try:
        data = json.loads(text, parse_constant=_reject_constant, parse_float=_finite_float)
    except ValueError:
        data = list(_json_lines(text))
    for number, record in enumerate(data if isinstance(data, list) else [data], start=1):
        if not isinstance(record, dict):
            raise ValidationError(f"JSON record {number} is not an object")
        yield record


def _json_lines(text: str) -> Iterator[Any]:
    # Not splitlines(): JSON strings may contain U+2028 and friends unescaped.
    for number, line in enumerate(text.split("\n"), start=1):
        if line.strip():
            try:
                yield json.loads(line, parse_constant=_reject_constant, parse_float=_finite_float)
            except ValueError as exc:
                raise ValidationError(f"line {number} is not valid JSON: {exc}") from exc


def _reject_constant(constant: str) -> None:
    raise ValueError(f"{constant} is not valid JSON")


def _finite_float(number: str) -> float:
    value = float(number)
    if not math.isfinite(value):
        raise ValueError(f"{number} is outside the finite number range")
    return value
