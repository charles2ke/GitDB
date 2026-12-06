"""Checks for the sample repository served by the GitHub Pages demo server."""

from __future__ import annotations

import json
import re
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from gitdb.derived import build_index
from gitdb.paths import INDEX_DIR, PathResolver

SNAPSHOT_PATH = Path(__file__).parents[1] / "site" / "demo" / "repository.json"
SNAPSHOT: dict[str, Any] = json.loads(SNAPSHOT_PATH.read_text(encoding="utf-8"))
PATHS = PathResolver(SNAPSHOT["root"])

# The timestamps GitDb writes: RFC 3339, UTC, whole seconds.
TIMESTAMP = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")


def split_files() -> tuple[dict[str, dict[str, Any]], dict[tuple[str, str], dict[str, Any]]]:
    """Documents by collection and id, and indexes by collection and field."""
    documents: dict[str, dict[str, Any]] = defaultdict(dict)
    indexes: dict[tuple[str, str], dict[str, Any]] = {}
    for path, value in SNAPSHOT["files"].items():
        parts = path.split("/")
        assert parts[0] == PATHS.root, path
        if parts[1] == INDEX_DIR:
            _, _, collection, name = parts
            field = name.removesuffix(".json")
            assert path == PATHS.index_path(collection, field)
            indexes[collection, field] = value
        else:
            _, collection, name = parts
            doc_id = name.removesuffix(".json")
            assert path == PATHS.document_path(collection, doc_id)
            documents[collection][doc_id] = value
    return dict(documents), indexes


DOCUMENTS, INDEXES = split_files()


def test_snapshot_is_stored_canonically() -> None:
    expected = json.dumps(SNAPSHOT, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    assert SNAPSHOT_PATH.read_text(encoding="utf-8") == expected
    assert set(SNAPSHOT) == {"repo", "branch", "root", "files"}
    assert re.fullmatch(r"[^/\s]+/[^/\s]+", SNAPSHOT["repo"])
    assert SNAPSHOT["branch"]


def test_snapshot_has_collections_and_indexes() -> None:
    assert len(DOCUMENTS) >= 2
    assert all(DOCUMENTS.values())
    assert {collection for collection, _ in INDEXES} <= set(DOCUMENTS)


@pytest.mark.parametrize(
    ("collection", "doc_id"),
    [(collection, doc_id) for collection, docs in DOCUMENTS.items() for doc_id in docs],
)
def test_documents_carry_gitdb_metadata(collection: str, doc_id: str) -> None:
    document = DOCUMENTS[collection][doc_id]
    assert document["_id"] == doc_id
    assert isinstance(document["_rev"], int) and not isinstance(document["_rev"], bool)
    assert document["_rev"] >= 1
    for field in ("_created_at", "_updated_at"):
        assert TIMESTAMP.match(document[field]), field
        datetime.fromisoformat(document[field])
    assert document["_created_at"] <= document["_updated_at"]


@pytest.mark.parametrize(("collection", "field"), sorted(INDEXES))
def test_indexes_match_a_rebuild(collection: str, field: str) -> None:
    index = INDEXES[collection, field]
    documents = DOCUMENTS[collection]
    expected = build_index(collection, field, documents)
    assert {**index, "updated_at": None} == {**expected, "updated_at": None}
    assert TIMESTAMP.match(index["updated_at"])
    # Indexes are rewritten in the same commit as the documents they cover.
    assert index["updated_at"] >= max(doc["_updated_at"] for doc in documents.values())
    assert index["values"], "an index with no values cannot demonstrate a lookup"


@pytest.mark.parametrize(("collection", "field"), sorted(INDEXES))
def test_indexed_values_have_the_same_key_in_the_browser(collection: str, field: str) -> None:
    # The page keys values with JSON.stringify, which only agrees with the
    # json.dumps keys GitDb writes for strings, booleans, integers and null.
    for document in DOCUMENTS[collection].values():
        value = document.get(field)
        for item in value if isinstance(value, list) else [value]:
            assert item is None or isinstance(item, (str, bool, int)), (document["_id"], item)
