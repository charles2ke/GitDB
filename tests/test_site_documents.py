"""The hosted editor must store exactly what the Python client would store."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from gitdb import derived
from gitdb.documents import dump_document
from gitdb.paths import PathResolver

NODE = shutil.which("node")
SCRIPT = Path(__file__).parents[1] / "site" / "documents.js"

pytestmark = pytest.mark.skipif(NODE is None, reason="needs Node.js")

NOW = "2026-01-01T00:00:00Z"
VALUES: list[Any] = [
    None, True, 0, 7, -3, 0.5, 1e-7, 1.25e-5, 0.0001, 123456.789, 1e22, 1.5e300, 2**53 - 1,
    "", "7", "z\n\t\"\\/", "é", "\U0001f600", "\uffee", "\x7f\x01",
    [], {}, ["b", "a", "b", 1e-7], {"b": [1, {}], "a": None, "10": 1, "9": 2},
    {"\U0001f600": 1, "\uffee": 2},
]  # fmt: skip


def node(expression: str, *arguments: Any) -> Any:
    """Evaluate ``expression`` with ``D`` (documents.js) and ``A`` (the arguments)."""
    program = (
        f"require({json.dumps(str(SCRIPT))});const D=globalThis.GitDbDocuments;"
        "const A=JSON.parse(require('fs').readFileSync(0,'utf8'));"
        f"process.stdout.write(JSON.stringify({expression}));"
    )
    done = subprocess.run(  # noqa: S603
        [str(NODE), "-e", program],
        input=json.dumps(arguments),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )
    return json.loads(done.stdout)


def test_documents_are_formatted_like_python() -> None:
    documents = [{"v": value, "_id": "x"} for value in VALUES]
    texts = [dump_document(document).decode() for document in documents]
    assert node("A[0].map((text) => D.serialize(D.parse(text)))", texts) == texts


@pytest.mark.parametrize("literal", ["9007199254740993", "-12345678901234567890", "1e999"])
def test_numbers_a_browser_would_change_are_refused(literal: str) -> None:
    attempt = "(() => { try { D.parse(A[0]); return ''; } catch (e) { return e.message; } })()"
    assert literal in node(attempt, f'{{"text": "9007199254740993 \\" 1", "n": [{literal}]}}')
    assert node(attempt, '{"text": "9007199254740993 \\\\", "n": 1.5}') == ""


@pytest.mark.parametrize("literal", ["9007199254740993.0", "1e-999", "0.10000000000000001"])
def test_lossy_decimal_numbers_are_refused(literal: str) -> None:
    attempt = "(() => { try { D.parse(A[0]); return ''; } catch (e) { return e.message; } })()"
    assert literal in node(attempt, f'{{"n": {literal}}}')


@pytest.mark.parametrize("literal", ["0.1", "1.2300", "1e-7"])
def test_decimal_numbers_that_round_trip_are_accepted(literal: str) -> None:
    text = f'{{"n": {literal}}}'
    assert node("D.serialize(D.parse(A[0]))", text) == dump_document(json.loads(text)).decode()


def test_integral_floats_survive_edits_and_derived_files(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(derived, "utcnow", lambda: NOW)
    stored = {
        "v": 1.0,
        "list": [1.0, 1, -0.0, 1e2, 1e22, "1.0", "__gitdb_float__1.0"],
        "nested": {"a": [{"b": 2.0}]},
    }
    # What the user saves: existing values kept, an integer and a float added.
    text = json.dumps({**stored, "int": 3, "added": 4.0})
    body = json.loads(text)
    fields = list(body)
    program = """(() => {
      const body = D.parse(D.serialize(D.editable(D.parse(A[0]))));
      const manifest = D.applyManifest({ fields: A[1] }, "things", "d", body, A[2]);
      return [
        D.serialize(body),
        D.serialize(D.parse(D.serialize(manifest))),
        ...A[1].map((field) =>
          D.serialize(D.applyIndex({}, "things", field, "d", body, A[2]))),
      ];
    })()"""
    expected = [
        body,
        derived.apply_manifest({}, "things", {"d": body}, fields),
        *(derived.build_index("things", field, {"d": body}) for field in fields),
    ]
    assert node(program, text, fields, NOW) == [dump_document(item).decode() for item in expected]


def test_unrelated_edit_preserves_python_float_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(derived, "utcnow", lambda: NOW)
    original = {"_id": "ada", "_rev": 1, "rating": 1.0, "name": "Ada"}
    index = derived.build_index("users", "rating", {"ada": original})
    program = """(() => {
      const current = D.parse(A[0]);
      const form = D.parse(D.serialize(D.editable(current)).replace("Ada", "Grace"));
      const saved = D.withMetadata("ada", form, current, A[2]);
      return [
        D.serialize(saved),
        D.serialize(D.applyIndex(D.parse(A[1]), "users", "rating", "ada", saved, A[2])),
      ];
    })()"""
    document, updated = node(program, json.dumps(original), json.dumps(index), NOW)
    assert json.loads(document)["name"] == "Grace"
    assert '"rating": 1.0' in document
    assert derived.lookup_index(json.loads(updated), 1.0) == ["ada"]


def test_indexes_and_manifests_match_the_python_client(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(derived, "utcnow", lambda: NOW)
    documents = {f"d{number}": {"v": value} for number, value in enumerate(VALUES)}
    documents["missing"] = {}
    documents["constructor"] = {"v": "constructor"}
    index = derived.empty_index("things", "v")
    manifest = derived.apply_manifest({}, "things", {}, ["v", "w"])
    steps: list[tuple[str, Any]] = [*documents.items(), ("d3", {"v": "7"}), ("d2", None)]
    expected = []
    for doc_id, document in steps:
        index = derived.apply_index(index, "things", "v", {doc_id: document})
        manifest = derived.apply_manifest(manifest, "things", {doc_id: document}, ["v", "w"])
        expected.append([dump_document(index).decode(), dump_document(manifest).decode()])
    program = """(() => {
      let [index, manifest] = ["{}", JSON.stringify({ fields: ["v", "w"] })];
      return A[0].map(([id, document_]) => {
        index = D.serialize(D.applyIndex(D.parse(index), "things", "v", id, document_, A[1]));
        manifest = D.serialize(D.applyManifest(D.parse(manifest), "things", id, document_, A[1]));
        return [index, manifest];
      });
    })()"""
    assert node(program, steps, NOW) == expected


def test_legacy_manifest_projection_keeps_only_fields_covered_by_every_row() -> None:
    manifest = {
        "ids": ["ada", "bob"],
        "documents": {"ada": {"name": "Ada", "team": "red"}, "bob": {"name": "Bob"}},
    }
    expected = derived.apply_manifest(
        manifest, "users", {"ada": {"name": "Ada", "team": "blue"}}, ["name", "team"]
    )
    program = """(() => D.serialize(D.applyManifest(
      D.parse(A[0]), "users", "ada", { name: "Ada", team: "blue" }, A[1]
    )))()"""
    actual = json.loads(node(program, json.dumps(manifest), NOW))
    assert actual["fields"] == expected["fields"] == ["name"]
    assert actual["documents"] == expected["documents"]


@pytest.mark.parametrize("document", [{"name": "Ada", "team": "blue"}, None])
def test_legacy_manifest_keeps_projection_when_last_row_changes(document: Any) -> None:
    manifest = {
        "ids": ["ada"],
        "documents": {"ada": {"name": "Ada", "team": "red"}},
    }
    expected = derived.apply_manifest(manifest, "users", {"ada": document}, ["name", "team"])
    program = """(() => D.serialize(D.applyManifest(
      D.parse(A[0]), "users", "ada", A[1], A[2]
    )))()"""
    actual = json.loads(node(program, json.dumps(manifest), document, NOW))
    assert actual["fields"] == expected["fields"] == ["name", "team"]
    assert actual["documents"] == expected["documents"]


def test_legacy_manifest_projection_survives_delete_then_insert() -> None:
    manifest = {"ids": ["ada"], "documents": {"ada": {"name": "Ada"}}}
    program = """(() => {
      const empty = D.applyManifest(A[0], "users", "ada", null, A[1]);
      return D.serialize(D.applyManifest(empty, "users", "bob", { name: "Bob" }, A[1]));
    })()"""
    actual = json.loads(node(program, manifest, NOW))
    assert actual["fields"] == ["name"]
    assert actual["documents"] == {"bob": {"name": "Bob"}}


def test_legacy_manifest_does_not_infer_fields_from_an_incomplete_row_set() -> None:
    manifest = {"ids": ["ada", "bob"], "documents": {"ada": {"name": "Ada"}}}
    program = """(() => D.serialize(D.applyManifest(
      A[0], "users", "ada", { name: "Ada" }, A[1]
    )))()"""
    actual = json.loads(node(program, manifest, NOW))
    assert actual["fields"] == []


@pytest.mark.parametrize(("depth", "width"), [(0, 2), (1, 2), (2, 1), (2, 3)])
def test_new_documents_follow_the_existing_shards(depth: int, width: int) -> None:
    paths = PathResolver("", shard_depth=depth, shard_width=width)
    existing = [paths.document_path("users", doc_id) for doc_id in ("ab", "abcdefgh", "zyxwvuts")]
    for doc_id in ("a", "abc", "0123456789"):
        expected = paths.document_path("notes", doc_id)
        assert node("D.newPath(A[0], 'notes', A[1])", existing, doc_id) == expected


def test_unclear_shards_are_refused() -> None:
    attempt = "(() => { try { return D.newPath(A[0], 'users', 'abcd'); } catch (e) { return e.message; } })()"  # noqa: E501
    for existing in (["users/ab/ab.json"], ["users/zz/abcdef.json"]):
        assert "cannot tell how" in node(attempt, existing)
