"""CSV and JSON export and import."""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any

import pytest
import responses

from gitdb import GitDb, ValidationError, from_csv, from_json, write_csv
from tests.conftest import bodies, register_commit_endpoints, register_documents

DOCUMENTS: dict[str, dict[str, Any]] = {
    "ada": {"_id": "ada", "name": 'Ada, "L"\nove', "age": 36, "tags": ["a", "é"], "on": True},
    "bob": {"_id": "bob", "name": "Bob"},
}


@responses.activate
def test_export_csv_round_trips(db: GitDb, tmp_path: Path) -> None:
    register_documents(DOCUMENTS)
    target = tmp_path / "users.csv"
    assert db.collection("users").export_csv(target) == ["_id", "name", "age", "tags", "on"]
    convert = {"age": int, "tags": json.loads, "on": json.loads}
    assert list(from_csv(target, convert=convert)) == list(DOCUMENTS.values())


@responses.activate
def test_export_json_round_trips_through_a_file_object(db: GitDb) -> None:
    register_documents(DOCUMENTS)
    target = io.BytesIO()
    assert db.collection("users").export_json(target) == 2
    target.seek(0)
    assert list(from_json(target)) == list(DOCUMENTS.values())


@responses.activate
def test_imported_csv_goes_through_import_records(db: GitDb) -> None:
    register_commit_endpoints(["b1", "b2"])
    source = io.BytesIO("\ufeffsku,price\r\nA1,2.5\r\nA2,\r\n".encode())
    records = from_csv(source, convert={"price": float})
    assert db.collection("products").import_records(records, id_field="sku") == 2
    tree = next(body for body in bodies("POST") if "base_tree" in body)["tree"]
    assert [entry["path"] for entry in tree] == ["data/products/A1.json", "data/products/A2.json"]


def test_caller_keeps_its_file_open() -> None:
    target = io.BytesIO()
    write_csv(target, [{"a": 1}])
    assert target.getvalue() == b"a\r\n1\r\n"


def test_json_lines_and_single_objects() -> None:
    assert list(from_json(io.BytesIO('{"a":"\u2028"}\n\n{"a":2}\n'.encode()))) == [
        {"a": "\u2028"},
        {"a": 2},
    ]
    assert list(from_json(io.BytesIO(b'{\n"a": 1\n}'))) == [{"a": 1}]


@pytest.mark.parametrize(
    "raw",
    [
        b'{"n": NaN}',
        b'{"n": Infinity}',
        b'{"n": -Infinity}',
        b'{"n": 1e999}',
        b'[{"n": 1e999}]',
        b'{"n": 1e999}\n',
    ],
)
def test_from_json_rejects_non_finite_numbers(raw: bytes) -> None:
    with pytest.raises(ValidationError):
        list(from_json(io.BytesIO(raw)))


@pytest.mark.parametrize("raw", [b"[1]", b'{"a":1}\n{oops', b"3"])
def test_from_json_rejects_anything_else(raw: bytes) -> None:
    with pytest.raises(ValidationError):
        list(from_json(io.BytesIO(raw)))


@pytest.mark.parametrize("raw", [b"a,a\n1,2\n", b"a\n1,2\n", b"a\nx\n", b'a\n"x\n'])
def test_from_csv_rejects_malformed_rows(raw: bytes) -> None:
    with pytest.raises(ValidationError):
        list(from_csv(io.BytesIO(raw), convert={"a": int}))


def test_from_csv_rejects_missing_cells_but_allows_empty_cells() -> None:
    with pytest.raises(ValidationError, match="too few cells"):
        list(from_csv(io.BytesIO(b"a,b\nx\n")))
    assert list(from_csv(io.BytesIO(b"a,b\nx,\n"))) == [{"a": "x"}]
