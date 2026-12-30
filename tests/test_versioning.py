"""Schemas, diffs, merges, time travel, the change feed and queries, on both clients."""

from __future__ import annotations

import inspect
import itertools
import json
import random
import re
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
import responses

from gitdb import (
    MISSING,
    AsyncGitDb,
    ConflictError,
    GitDb,
    MergeConflictError,
    NotFoundError,
    ValidationError,
)
from gitdb.derived import apply_manifest, build_index
from tests.conftest import REPO
from tests.fake_github import FakeGitHub

httpx = pytest.importorskip("httpx")
respx = pytest.importorskip("respx")

ADA = "data/users/ada.json"
BOB = "data/users/bob.json"
SCHEMA = {
    "required": ["name"],
    "properties": {"name": {"type": "string"}, "age": {"type": "integer", "minimum": 0}},
}


async def run(value: Any) -> Any:
    """Finish a client call, whichever client made it."""
    return await value if inspect.isawaitable(value) else value


async def collect(feed: Any) -> list[Any]:
    return [item async for item in feed] if hasattr(feed, "__aiter__") else list(feed)


def insert_many(collection: Any, documents: list[dict[str, Any]]) -> Any:
    batch = collection.db.batch("seed")
    for number, document in enumerate(documents):
        batch.put(collection.name, document.get("_id", f"n{number}"), document)
    return batch.commit()


@pytest.fixture
def github() -> FakeGitHub:
    return FakeGitHub()


@pytest.fixture(params=[GitDb, AsyncGitDb], ids=["sync", "async"])
def connect(
    request: pytest.FixtureRequest, github: FakeGitHub, monkeypatch: pytest.MonkeyPatch
) -> Iterator[Callable[..., Any]]:
    """Return a factory for clients of ``github``."""

    async def no_sleep(_seconds: float) -> None:
        return None

    def make(**options: Any) -> Any:
        return request.param(REPO, token="t0ken", max_retries=0, **options)

    if request.param is GitDb:
        with responses.RequestsMock(assert_all_requests_are_fired=False) as mock:
            for method in ("GET", "PUT", "POST", "PATCH", "DELETE"):
                mock.add_callback(
                    method,
                    re.compile(".*"),
                    lambda call: github.handle(call.method, call.url, call.headers, call.body),
                )
            yield make
    else:
        monkeypatch.setattr("gitdb.aio.asyncio.sleep", no_sleep)

        def reply(call: Any) -> Any:
            status, headers, body = github.handle(
                call.method, str(call.url), call.headers, call.content
            )
            return httpx.Response(status, headers=headers, content=body)

        with respx.mock(assert_all_called=False) as mock:
            mock.route().mock(side_effect=reply)
            yield make


# --------------------------------------------------------------------- schemas
async def test_schema_is_checked_before_anything_is_uploaded(
    github: FakeGitHub, connect: Any
) -> None:
    db = connect(schemas={"users": SCHEMA})
    users = db.collection("users")
    with pytest.raises(ValidationError, match="users/ada violates its schema: name is required"):
        await run(users.insert({"age": 3}, id="ada"))
    with pytest.raises(ValidationError, match="age must be >= 0"):
        await run(users.upsert("ada", {"name": "Ada", "age": -1}))
    with pytest.raises(ValidationError, match="name is required"):
        await run(insert_many(users, [{"name": "Ada"}, {"age": 3}]))
    assert github.writes() == []
    await run(users.insert({"name": "Ada"}, id="ada"))
    with pytest.raises(ValidationError, match="name must be of type string"):
        await run(users.update("ada", {"name": 7}))
    await run(db.collection("notes").insert({"free": "form"}, id="n1"))
    assert github.files()[ADA]["name"] == "Ada"


async def test_batch_rejects_only_the_invalid_document(github: FakeGitHub, connect: Any) -> None:
    batch = connect(schemas={"users": SCHEMA}).batch("two")
    batch.put("users", "ada", {"name": "Ada"})
    with pytest.raises(ValidationError):
        batch.put("users", "bob", {})
    await run(batch.commit())
    assert set(github.files()) == {ADA}


async def test_schema_applies_to_views_and_merges(github: FakeGitHub, connect: Any) -> None:
    db = connect(schemas={"users": SCHEMA})
    github.branch("work")
    github.commit({ADA: {"_id": "ada"}}, branch="work")
    with pytest.raises(ValidationError, match="name is required"):
        await run(db.merge("work"))
    with pytest.raises(ValidationError, match="name is required"):
        await run(db.on_branch("work").collection("users").upsert("bob", {}))
    assert github.writes() == []


# ------------------------------------------------------------------------ diff
async def test_diff_reports_added_removed_and_changed_fields(
    github: FakeGitHub, connect: Any
) -> None:
    base = github.commit(
        {
            ADA: {"_id": "ada", "_rev": 1, "a": {"x": 1, "y": 2}, "gone": True},
            BOB: {"_id": "bob"},
            "data/users/same.json": {"_id": "same"},
            "data/notes/n.json": {"_id": "n"},
        }
    )
    head = github.commit(
        {
            ADA: {"_id": "ada", "_rev": 2, "a": {"x": 1, "y": 3}, "new": None},
            BOB: None,
            "data/users/eve.json": {"_id": "eve"},
            "data/notes/n.json": {"_id": "n", "t": 1},
            "data/_index/users/a.json": {"values": {}},
            "README.json": {},
        }
    )
    db = connect()
    github.calls.clear()
    found = await run(db.collection("users").diff(base))
    assert (found.base, found.head) == (base, head)
    assert [change.id for change in found.added] == ["eve"]
    assert [(change.id, change.before) for change in found.removed] == [("bob", {"_id": "bob"})]
    [ada] = found.changed
    assert [tuple(field) for field in ada.fields] == [
        (("a", "y"), "changed", 2, 3),
        (("gone",), "removed", True, MISSING),
        (("new",), "added", MISSING, None),
    ]
    # Only the blobs that differ are read: two of ada, one each of bob and eve.
    assert len(github.reads("/git/blobs/")) == 4
    assert {change.collection for change in (await run(db.diff(base))).changes} == {
        "users",
        "notes",
    }
    assert (await run(db.diff(base, base))).changes == ()


# ----------------------------------------------------------------- time travel
async def test_as_of_time_and_relative_revisions(github: FakeGitHub, connect: Any) -> None:
    shas = [github.commit({ADA: {"_id": "ada", "n": n}}) for n in range(3)]
    github.branch("feature/x", "main")
    db = connect()

    async def value(when: Any) -> int:
        view = await run(db.as_of(when))
        assert view.read_only
        return int((await run(view.collection("users").get("ada")))["n"])

    assert await value("HEAD~1") == 1
    assert await value("main~2") == 0
    assert await value("feature/x^") == 1
    assert await value(shas[0]) == 0
    # Commit n is dated January n+2nd; the initial commit has the 1st.
    assert await value("2026-01-03T12:00:00Z") == 1
    assert await value("2026-01-03") == 1
    assert await value("2026-01-03T01:00:00+02:00") == 0
    assert await value(datetime(2026, 1, 3, tzinfo=UTC)) == 1
    with pytest.raises(NotFoundError):
        await run(db.as_of("2020-01-01"))
    with pytest.raises(NotFoundError):
        await run(db.as_of("HEAD~99"))
    for bad in ("", "a..b", "../x", "main?x=1", "main~x", "2026-13-01"):
        if bad:
            with pytest.raises(ValidationError):
                await run(db.as_of(bad))


@pytest.mark.parametrize("page_size", [100, 1])
async def test_as_of_time_ignores_commits_merged_later(
    github: FakeGitHub, connect: Any, monkeypatch: pytest.MonkeyPatch, page_size: int
) -> None:
    diverge(
        github,
        {ADA: {"_id": "ada", "n": 0}},
        {ADA: {"_id": "ada", "n": 1}},
        {BOB: {"_id": "bob"}},
    )
    db = connect()
    await run(db.merge("work"))
    original = github._commit_list

    def commit_list(query: Any, headers: Any) -> Any:
        return original({**query, "per_page": str(page_size)}, headers)

    monkeypatch.setattr(github, "_commit_list", commit_list)
    # Dated: initial 1st, base 2nd, main 3rd, work 4th, merge 5th.
    view = await run(db.as_of("2026-01-04T12:00:00Z"))
    users = view.collection("users")
    assert (await run(users.get("ada")))["n"] == 1
    assert not await run(users.exists("bob"))
    with pytest.raises(NotFoundError):
        await run(db.as_of("2020-01-01"))


# ----------------------------------------------------------------------- merge
def diverge(github: FakeGitHub, base: Any, ours: Any, theirs: Any) -> None:
    github.commit(base)
    github.branch("work")
    github.commit(ours)
    github.commit(theirs, branch="work")


async def test_merge_combines_edits_to_different_fields(github: FakeGitHub, connect: Any) -> None:
    diverge(
        github,
        {ADA: {"_id": "ada", "_rev": 1, "name": "Ada", "address": {"city": "A", "zip": 1}}},
        {
            ADA: {"_id": "ada", "_rev": 2, "name": "Ada L", "address": {"city": "A", "zip": 1}},
            "notes.txt": b'"ours"',
        },
        {
            ADA: {"_id": "ada", "_rev": 4, "name": "Ada", "address": {"city": "B", "zip": 1}},
            BOB: {"_id": "bob"},
        },
    )
    parents = [github.refs["main"], github.refs["work"]]
    result = await run(connect().merge("work", message="land it"))
    assert result.merged and result.sha == github.refs["main"]
    assert result.documents == (("users", "ada"), ("users", "bob"))
    assert github.commits[result.sha]["parents"] == parents
    assert github.commits[result.sha]["message"] == "land it"
    files = github.files()
    assert files["notes.txt"] == "ours"
    assert files[BOB] == {"_id": "bob"}
    assert files[ADA]["name"] == "Ada L"
    assert files[ADA]["address"] == {"city": "B", "zip": 1}
    assert files[ADA]["_rev"] == 5


async def test_merge_reports_a_same_field_conflict_and_writes_nothing(
    github: FakeGitHub, connect: Any
) -> None:
    diverge(
        github,
        {ADA: {"_id": "ada", "name": "base", "age": 1}},
        {ADA: {"_id": "ada", "name": "ours", "age": 1}},
        {ADA: {"_id": "ada", "name": "theirs", "age": 2}},
    )
    head = github.refs["main"]
    db = connect()
    with pytest.raises(MergeConflictError, match="users/ada field 'name'") as caught:
        await run(db.merge("work"))
    [conflict] = caught.value.conflicts
    assert (conflict.collection, conflict.id, conflict.field) == ("users", "ada", ("name",))
    assert (conflict.base, conflict.ours, conflict.theirs) == ("base", "ours", "theirs")
    dry = await run(db.merge("work", dry_run=True))
    assert not dry.merged and dry.conflicts == (conflict,)
    assert github.writes() == [] and github.refs["main"] == head


@pytest.mark.parametrize(
    ("resolve", "name"),
    [
        ("ours", "ours"),
        ("theirs", "theirs"),
        (lambda conflict: f"{conflict.ours}+{conflict.theirs}", "ours+theirs"),
    ],
)
async def test_merge_resolves_conflicts(
    github: FakeGitHub, connect: Any, resolve: Any, name: str
) -> None:
    diverge(
        github,
        {ADA: {"_id": "ada", "name": "base", "age": 1}},
        {ADA: {"_id": "ada", "name": "ours", "age": 1}},
        {ADA: {"_id": "ada", "name": "theirs", "age": 2}},
    )
    await run(connect().merge("work", resolve=resolve))
    assert (github.files()[ADA]["name"], github.files()[ADA]["age"]) == (name, 2)


@pytest.mark.parametrize("ours_deletes", [True, False])
async def test_merge_of_a_delete_and_an_edit(
    github: FakeGitHub, connect: Any, ours_deletes: bool
) -> None:
    edited = {"_id": "ada", "n": 2}
    sides = ({ADA: None}, {ADA: edited})
    diverge(
        github, {ADA: {"_id": "ada", "n": 1}, BOB: {}}, *(sides if ours_deletes else sides[::-1])
    )
    db = connect()
    with pytest.raises(MergeConflictError) as caught:
        await run(db.merge("work"))
    [conflict] = caught.value.conflicts
    assert conflict.field == ()
    assert (conflict.ours is MISSING) is ours_deletes
    await run(db.merge("work", resolve="ours" if ours_deletes else "theirs"))
    assert ADA not in github.files()


async def test_merge_delete_wins_over_a_metadata_only_change(
    github: FakeGitHub, connect: Any
) -> None:
    diverge(
        github,
        {ADA: {"_id": "ada", "_rev": 1}, BOB: {}},
        {ADA: {"_id": "ada", "_rev": 2}},
        {ADA: None},
    )
    await run(connect().merge("work"))
    assert ADA not in github.files()


async def test_merge_conflict_outside_the_data_directory(github: FakeGitHub, connect: Any) -> None:
    diverge(github, {"app.cfg": b"1"}, {"app.cfg": b"2"}, {"app.cfg": b"3"})
    db = connect()
    with pytest.raises(MergeConflictError) as caught:
        await run(db.merge("work"))
    assert caught.value.conflicts[0].collection is None
    assert caught.value.conflicts[0].path == "app.cfg"
    await run(db.merge("work", resolve="theirs"))
    assert github.files()["app.cfg"] == 3


@pytest.mark.parametrize(
    ("resolve", "selects_theirs"),
    [("ours", False), ("theirs", True), (lambda conflict: conflict.theirs, False)],
)
@pytest.mark.parametrize("incoming_mode", ["100755", "120000"])
async def test_merge_file_conflict_with_equal_shas_and_different_modes(
    github: FakeGitHub,
    connect: Any,
    monkeypatch: pytest.MonkeyPatch,
    resolve: Any,
    selects_theirs: bool,
    incoming_mode: str,
) -> None:
    diverge(
        github,
        {},
        {"app.cfg": b'"same"', "ours.txt": b"1"},
        {"app.cfg": b'"same"', "theirs.txt": b"2"},
    )
    theirs_tree = github.commits[github.refs["work"]]["tree"]
    original_get = github._tree_get
    original_create = github._tree_create
    written: list[dict[str, Any]] = []

    def tree_get(expression: str, query: Any, headers: Any) -> Any:
        status, response_headers, body = original_get(expression, query, headers)
        if expression == theirs_tree and "recursive" in query:
            payload = json.loads(body)
            for entry in payload["tree"]:
                if entry["path"] == "app.cfg":
                    entry["mode"] = incoming_mode
            body = json.dumps(payload).encode()
        return status, response_headers, body

    def tree_create(payload: Any) -> Any:
        written.extend(payload["tree"])
        return original_create(payload)

    monkeypatch.setattr(github, "_tree_get", tree_get)
    monkeypatch.setattr(github, "_tree_create", tree_create)
    db = connect()
    dry = await run(db.merge("work", dry_run=True))
    [conflict] = dry.conflicts
    assert conflict.path == "app.cfg"
    assert conflict.ours == conflict.theirs
    assert github.writes() == []
    await run(db.merge("work", resolve=resolve))
    changed = [entry for entry in written if entry["path"] == "app.cfg"]
    assert [(entry["sha"], entry["mode"]) for entry in changed] == (
        [(conflict.theirs, incoming_mode)] if selects_theirs else []
    )


async def test_merge_reports_a_file_that_became_a_directory(
    github: FakeGitHub, connect: Any
) -> None:
    diverge(github, {BOB: {}}, {"x": b"1"}, {"x/y": b"2"})
    with pytest.raises(MergeConflictError) as caught:
        await run(connect().merge("work"))
    assert [conflict.path for conflict in caught.value.conflicts] == ["x"]


@pytest.mark.parametrize("file_on_ours", [True, False])
@pytest.mark.parametrize("winner", ["ours", "theirs"])
async def test_merge_resolves_file_directory_conflicts(
    github: FakeGitHub, connect: Any, file_on_ours: bool, winner: str
) -> None:
    file_side = {"x": b'"file"'}
    directory_side = {"x/y": b'"child"', "x/z": b'"sibling"'}
    sides = (file_side, directory_side) if file_on_ours else (directory_side, file_side)
    diverge(github, {BOB: {}}, *sides)
    db = connect()
    dry = await run(db.merge("work", dry_run=True))
    assert [conflict.path for conflict in dry.conflicts] == ["x"]
    assert github.writes() == []
    await run(db.merge("work", resolve=winner))
    files = github.files()
    selected_file = (winner == "ours") == file_on_ours
    assert {path for path in files if path == "x" or path.startswith("x/")} == (
        {"x"} if selected_file else {"x/y", "x/z"}
    )
    assert files[BOB] == {}


async def test_file_directory_conflict_callable_resolution(
    github: FakeGitHub, connect: Any
) -> None:
    diverge(github, {}, {"x": b'"file"'}, {"x/y": b'"child"'})
    db = connect()
    with pytest.raises(ValidationError, match="only be resolved"):
        await run(db.merge("work", resolve=lambda _conflict: "invalid"))
    assert github.writes() == []
    await run(db.merge("work", resolve=lambda conflict: conflict.theirs))
    assert github.files()["x/y"] == "child"
    assert "x" not in github.files()


async def test_file_directory_resolution_reports_changed_documents(
    github: FakeGitHub, connect: Any
) -> None:
    child = f"{ADA}/child"
    diverge(github, {}, {child: b'"child"'}, {ADA: {"_id": "ada", "team": "blue"}})
    result = await run(connect().merge("work", resolve="theirs"))
    assert result.documents == (("users", "ada"),)
    assert github.files()[ADA]["team"] == "blue"
    assert child not in github.files()


async def test_merge_without_anything_new(github: FakeGitHub, connect: Any) -> None:
    github.commit({ADA: {"_id": "ada"}})
    github.branch("work")
    db = connect()
    assert not (await run(db.merge("work"))).merged
    github.commit({BOB: {"_id": "bob"}})
    assert not (await run(db.merge("work"))).merged
    assert github.writes() == []
    with pytest.raises(ValidationError):
        await run(db.at(github.refs["main"]).merge("work"))
    with pytest.raises(ValidationError):
        await run(db.merge("work", resolve="mine"))


async def test_merge_starts_over_when_the_branch_moves(github: FakeGitHub, connect: Any) -> None:
    diverge(
        github,
        {ADA: {"_id": "ada", "a": 0, "b": 0, "c": 0}},
        {ADA: {"_id": "ada", "a": 1, "b": 0, "c": 0}},
        {ADA: {"_id": "ada", "a": 0, "b": 1, "c": 0}},
    )

    def race(method: str, _path: str) -> None:
        if method == "PATCH":
            github.before = None
            github.commit({ADA: {"_id": "ada", "a": 1, "b": 0, "c": 1}})

    github.before = race
    await run(connect().merge("work"))
    ada = github.files()[ADA]
    assert (ada["a"], ada["b"], ada["c"]) == (1, 1, 1)


async def test_merge_recomputes_index_and_manifest(github: FakeGitHub, connect: Any) -> None:
    db = connect(indexes={"users": ["team"]}, manifests={"users": ["team"]})
    users = db.collection("users")
    await run(
        insert_many(users, [{"_id": n, "team": "red", "n": 0} for n in ("ada", "bob", "eve")])
    )
    github.branch("work")
    await run(users.update("ada", {"team": "blue"}))
    work = db.on_branch("work").collection("users")
    await run(work.update("ada", {"n": 1}))
    await run(work.update("bob", {"team": "green"}))
    await run(work.delete("eve"))
    # Merged by a client that was not told about the index or manifest.
    await run(connect().merge("work"))
    files = github.files()
    assert files["data/_index/users/team.json"]["values"] == {"blue": ["ada"], "green": ["bob"]}
    manifest = files["data/_manifest/users.json"]
    rebuilt = connect(indexes={"users": ["team"]}, manifests={"users": ["team"]})
    await run(rebuilt.reindex("users"))
    expected = github.files()["data/_manifest/users.json"]
    assert {**manifest, "updated_at": 0} == {**expected, "updated_at": 0}


async def test_fast_forward_merge_rebuilds_stale_derived_files(
    github: FakeGitHub, connect: Any
) -> None:
    db = connect(indexes={"users": ["team"]}, manifests={"users": ["team", "n"]})
    await run(db.collection("users").insert({"team": "red", "n": 0}, id="ada"))
    github.branch("work")

    work = connect().on_branch("work").collection("users")
    await run(work.update("ada", {"team": "blue", "n": 1}))

    result = await run(connect().merge("work"))
    assert result.merged
    files = github.files()
    assert files["data/_index/users/team.json"]["values"] == {"blue": ["ada"]}
    assert files["data/_manifest/users.json"]["documents"]["ada"] == {"team": "blue", "n": 1}


async def test_merge_reconciles_ours_derived_files_with_ours_document_changes(
    github: FakeGitHub, connect: Any
) -> None:
    db = connect(indexes={"users": ["team"]}, manifests={"users": ["team"]})
    await run(
        insert_many(
            db.collection("users"),
            [
                {"_id": "ada", "team": "red"},
                {"_id": "bob", "team": "red"},
                {"_id": "eve", "team": "gold"},
            ],
        )
    )
    github.branch("work")
    github.commit(
        {
            ADA: {"_id": "ada", "team": "blue"},
            BOB: None,
            "data/users/new.json": {"_id": "new", "team": "green"},
        }
    )
    github.commit({"other.txt": b'"work"'}, branch="work")

    await run(connect().merge("work"))

    files = github.files()
    assert files["data/_index/users/team.json"]["values"] == {
        "blue": ["ada"],
        "gold": ["eve"],
        "green": ["new"],
    }
    manifest = files["data/_manifest/users.json"]
    assert manifest["documents"] == {
        "ada": {"team": "blue"},
        "eve": {"team": "gold"},
        "new": {"team": "green"},
    }
    assert manifest["ids"] == ["ada", "eve", "new"]
    assert manifest["count"] == 3


async def test_merge_reads_each_changed_document_once(github: FakeGitHub, connect: Any) -> None:
    options: dict[str, Any] = {
        "indexes": {"users": ["team", "role", "city"]},
        "manifests": {"users": ["team"]},
    }
    document = {"team": "red", "role": "dev", "city": "A"}
    seed = connect(**options).collection("users")
    await run(insert_many(seed, [{"_id": "ada", **document}, {"_id": "bob", **document}]))
    github.branch("work")
    work = connect().on_branch("work").collection("users")
    await run(work.update("ada", {"team": "blue"}))
    await run(work.update("bob", {"team": "green"}))
    tree = github.trees[github.commits[github.refs["work"]]["tree"]]
    changed = [tree[ADA], tree[BOB]]
    github.calls.clear()

    await run(connect(**options).merge("work"))

    reads = github.reads("/git/blobs/")
    assert [sum(path.endswith(sha) for path in reads) for sha in changed] == [1, 1]


async def test_merge_reconciles_source_manifest_changed_with_stale_document(
    github: FakeGitHub, connect: Any
) -> None:
    db = connect(manifests={"users": ["team"]})
    await run(db.collection("users").insert({"team": "red"}, id="ada"))
    github.branch("work")
    await run(connect().on_branch("work").collection("users").update("ada", {"team": "blue"}))
    path = "data/_manifest/users.json"
    manifest = github.files("work")[path]
    manifest["fields"].append("extra")
    github.commit({path: manifest}, branch="work")

    await run(db.merge("work"))

    result = github.files()[path]
    assert result["fields"] == ["team", "extra"]
    assert result["documents"]["ada"] == {"team": "blue"}


async def test_merge_preserves_source_only_manifest_projection(
    github: FakeGitHub, connect: Any
) -> None:
    db = connect(manifests={"users": ["team", "n"]})
    await run(db.collection("users").insert({"team": "red", "n": 0}, id="ada"))
    github.branch("work")
    github.commit({BOB: {"_id": "bob", "team": "green", "n": 2}})
    source_manifest = {
        "collection": "users",
        "updated_at": 0,
        "count": 1,
        "fields": ["team", "n", "extra"],
        "ids": ["ada"],
        "documents": {"ada": {"team": "red", "n": 0, "extra": "kept"}},
    }
    github.commit(
        {"data/_manifest/users.json": source_manifest},
        branch="work",
    )

    await run(connect(manifests={"users": ["team", "n"]}).merge("work"))
    manifest = github.files()["data/_manifest/users.json"]
    assert manifest["fields"] == ["team", "n", "extra"]
    assert manifest["documents"]["ada"] == {"team": "red", "n": 0, "extra": "kept"}
    assert manifest["documents"]["bob"] == {"team": "green", "n": 2}


async def test_batch_put_with_base_merges_concurrent_edits(
    github: FakeGitHub, connect: Any
) -> None:
    db = connect()
    github.commit({ADA: {"_id": "ada", "_rev": 1, "a": 0, "b": 0, "c": 0}})
    mine = await run(db.collection("users").get("ada"))
    github.commit({ADA: {"_id": "ada", "_rev": 2, "a": 0, "b": 5, "c": 0}})

    def race(method: str, _path: str) -> None:
        if method == "PATCH":
            github.before = None
            github.commit({ADA: {"_id": "ada", "_rev": 3, "a": 0, "b": 5, "c": 7}})

    github.before = race
    batch = db.batch("edit")
    batch.put("users", "ada", {**mine, "a": 1}, base=mine)
    await run(batch.commit())
    ada = github.files()[ADA]
    assert (ada["a"], ada["b"], ada["c"], ada["_rev"]) == (1, 5, 7, 4)

    batch = db.batch("clash")
    batch.put("users", "ada", {**mine, "b": 9}, base=mine)
    with pytest.raises(MergeConflictError) as caught:
        await run(batch.commit())
    assert caught.value.conflicts[0][-3:] == (0, 9, 5)
    assert github.files()[ADA]["b"] == 5
    with pytest.raises(ValidationError):
        db.batch().put("users", "ada", {}, base=mine, expected_rev=1)


async def test_batch_rebuilds_derived_files_on_its_parent_after_races(
    github: FakeGitHub, connect: Any
) -> None:
    db = connect(indexes={"users": ["team"]}, manifests={"users": ["team"]})
    await run(db.collection("users").insert({"team": "red"}, id="bob"))
    raced: list[str] = []

    def race(method: str, path: str) -> None:
        point = (
            "read"
            if method == "GET" and "/_index/users/team.json" in path
            else "publish"
            if method == "PATCH"
            else ""
        )
        if not point or point in raced:
            return
        raced.append(point)
        documents = {"bob": {"_id": "bob", "team": point}}
        github.commit(
            {
                BOB: documents["bob"],
                "data/_index/users/team.json": build_index("users", "team", documents),
                "data/_manifest/users.json": apply_manifest({}, "users", documents, ["team"]),
            }
        )

    github.before = race
    batch = db.batch("concurrent indexed insert")
    batch.put("users", "ada", {"team": "blue"})
    await run(batch.commit())
    github.before = None
    assert raced == ["read", "publish"]
    files = github.files()
    assert files["data/_index/users/team.json"]["values"] == {
        "blue": ["ada"],
        "publish": ["bob"],
    }
    assert files["data/_manifest/users.json"]["documents"] == {
        "ada": {"team": "blue"},
        "bob": {"team": "publish"},
    }


async def test_guarded_write_is_not_lost_to_a_commit_landing_in_between(
    github: FakeGitHub, connect: Any
) -> None:
    github.commit({ADA: {"_id": "ada", "_rev": 1, "n": 0}})
    db = connect()

    def race(method: str, path: str) -> None:
        # Right after the precondition was checked, before anything is uploaded.
        if method == "POST" and path.endswith("/git/blobs"):
            github.before = None
            github.commit({ADA: {"_id": "ada", "_rev": 2, "n": 1}})

    github.before = race
    batch = db.batch("guarded")
    batch.put("users", "ada", {"n": 9}, expected_rev=1)
    with pytest.raises(ConflictError):
        await run(batch.commit())
    assert github.files()[ADA]["n"] == 1


@pytest.mark.parametrize("clash", [False, True])
async def test_transaction_merges_when_the_target_moved(
    github: FakeGitHub, connect: Any, clash: bool
) -> None:
    github.commit({ADA: {"_id": "ada", "_rev": 1, "a": 0, "b": 0}})
    db = connect()
    transaction = db.transaction("land", merge=True, branch="work")

    async def work(tx: Any) -> None:
        await run(tx.collection("users").update("ada", {"a": 1}))
        github.commit({ADA: {"_id": "ada", "_rev": 2, "a": 2 if clash else 0, "b": 1}})

    async def execute() -> None:
        if isinstance(db, GitDb):
            with transaction as tx:
                await work(tx)
        else:
            async with transaction as tx:
                await work(tx)

    if clash:
        with pytest.raises(MergeConflictError):
            await execute()
        assert "work" in github.refs
        assert github.files()[ADA]["a"] == 2
    else:
        await execute()
        assert "work" not in github.refs
        assert transaction.head_sha == github.refs["main"]
        assert (github.files()[ADA]["a"], github.files()[ADA]["b"]) == (1, 1)


# ----------------------------------------------------------------- change feed
async def test_watch_coalesces_and_delivers_each_change_once(
    github: FakeGitHub, connect: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    start = github.commit({ADA: {"_id": "ada", "n": 0}})
    db = connect()
    pauses: list[float] = []

    def edit(n: int) -> None:
        github.commit({ADA: {"_id": "ada", "n": n}})

    async def pause(seconds: float) -> None:
        pauses.append(seconds)
        if len(pauses) == 1:  # a burst of three commits
            for n in (1, 2, 3):
                edit(n)
        elif len(pauses) == 3:  # a commit that touches no document
            github.commit({"README.json": {}})
        elif len(pauses) == 4:
            edit(4)

    def pause_sync(seconds: float) -> None:
        # Never suspends, so stepping it once runs it to the end.
        with pytest.raises(StopIteration):
            pause(seconds).send(None)

    monkeypatch.setattr(db, "_sleep", pause_sync if isinstance(db, GitDb) else pause)
    feed = db.watch(interval=5, since=start)
    seen = []
    if isinstance(db, GitDb):
        seen = list(itertools.islice(feed, 2))
    else:
        async for diff in feed:
            seen.append(diff)
            if len(seen) == 2:
                break
    assert [[change.after["n"] for change in diff.changes] for diff in seen] == [[3], [4]]
    assert seen[0].base == start and seen[1].head == github.refs["main"]
    assert set(pauses) == {5} and len(pauses) == 4


async def test_watch_once_from_a_checkpoint(github: FakeGitHub, connect: Any) -> None:
    since = github.commit({ADA: {"_id": "ada"}})
    head = github.commit({BOB: {"_id": "bob"}, "data/notes/n.json": {}})
    db = connect()
    [diff] = await collect(db.collection("users").watch(since=since, timeout=0))
    assert [(change.kind, change.id) for change in diff.changes] == [("added", "bob")]
    assert await collect(db.watch(since=head, timeout=0)) == []
    assert await collect(db.watch(timeout=0)) == []
    with pytest.raises(ValidationError):
        await collect(db.watch(interval=0))
    with pytest.raises(ValidationError):
        await collect(db.at(head).watch())


def test_sync_watch_reports_from_the_call_not_the_first_iteration(github: FakeGitHub) -> None:
    with responses.RequestsMock() as mock:
        mock.add_callback(
            "GET",
            re.compile(".*"),
            lambda call: github.handle(call.method, call.url, call.headers, call.body),
        )
        feed = GitDb(REPO, token="t").watch(timeout=0)
        github.commit({ADA: {"_id": "ada"}})
        assert [change.id for diff in feed for change in diff.changes] == ["ada"]


# --------------------------------------------------------------------- queries
VALUES = [None, True, False, 0, 1, 7, 7.0, 2.5, -3, 1e-7, "7", "true", "", "red", "reddish", "Z"]
LISTS = [["red", "blue"], [7, "x"], [], [True]]
OPS: dict[str, Any] = {
    "==": lambda a, b: a == b and isinstance(a, bool) == isinstance(b, bool),
    "!=": lambda a, b: not OPS["=="](a, b),
    "<": lambda a, b: a < b,
    ">=": lambda a, b: a >= b,
}


def same_kind(a: Any, b: Any) -> bool:
    if isinstance(a, bool) or isinstance(b, bool):
        return False
    return (isinstance(a, str) and isinstance(b, str)) or (
        isinstance(a, (int, float)) and isinstance(b, (int, float))
    )


async def test_query_matches_find_with_and_without_indexes(
    github: FakeGitHub, connect: Any
) -> None:
    rng = random.Random(7)
    documents = []
    for number in range(60):
        document: dict[str, Any] = {"_id": f"d{number:02}", "n": rng.randrange(5)}
        if rng.random() < 0.9:
            document["v"] = rng.choice(VALUES + LISTS)
        documents.append(document)
    indexed = connect(indexes={"users": ["v"]})
    projected = connect(manifests={"users": ["v", "n"]})
    await run(insert_many(indexed.collection("users"), documents))
    await run(projected.reindex("users"))
    clients = [connect(), indexed, projected]

    async def find(predicate: Any) -> list[str]:
        found = connect().collection("users").find(predicate)
        return [document["_id"] for document in await collect(await run(found))]

    checks: list[tuple[str, Any, Any]] = []
    for value in VALUES:
        for op in ("==", "!="):
            checks.append((op, value, lambda d, o=op, x=value: OPS[o](d.get("v"), x)))
        if value is not None and not isinstance(value, bool):
            for op in ("<", ">="):
                checks.append(
                    (
                        op,
                        value,
                        lambda d, o=op, x=value: same_kind(d.get("v"), x) and OPS[o](d["v"], x),
                    )
                )
        checks.append(
            (
                "contains",
                value,
                lambda d, x=value: (
                    any(OPS["=="](item, x) for item in d["v"])
                    if isinstance(d.get("v"), list)
                    else isinstance(d.get("v"), str) and isinstance(x, str) and x in d["v"]
                ),
            )
        )
    checks.append(("in", ["red", 7], lambda d: d.get("v") in ("red", 7)))
    checks.append(
        ("prefix", "red", lambda d: isinstance(d.get("v"), str) and d["v"].startswith("red"))
    )
    for op, value, predicate in checks:
        expected = await find(predicate)
        for client in clients:
            query = client.collection("users").query().where("v", op, value)
            rows = await run(query.select("v").all())
            assert [row["_id"] for row in rows] == expected, (op, value)
            assert await run(query.count()) == len(expected)


async def test_query_reads_only_what_the_index_nominates(github: FakeGitHub, connect: Any) -> None:
    db = connect(indexes={"users": ["team"]})
    users = db.collection("users")
    await run(insert_many(users, [{"_id": f"u{n}", "team": f"t{n % 5}"} for n in range(20)]))
    fresh = connect(indexes={"users": ["team"]}).collection("users")
    github.calls.clear()
    rows = await run(fresh.query().where("team", "==", "t3").all())
    assert [row["_id"] for row in rows] == ["u13", "u18", "u3", "u8"]
    assert len(github.calls) == 5 and not github.reads("/git/trees/")


async def test_query_and_search_answer_from_a_manifest(github: FakeGitHub, connect: Any) -> None:
    options = {"manifests": {"users": ["team", "n"]}}
    users = connect(**options).collection("users")
    await run(
        insert_many(users, [{"_id": f"u{n}", "team": f"t {n % 2}", "n": n} for n in range(6)])
    )
    fresh = connect(**options).collection("users")
    github.calls.clear()
    totals = await run(
        fresh.query().group_by("team").aggregate(rows="count", total=("sum", "n"), top=("max", "n"))
    )
    assert totals == [
        {"team": "t 0", "rows": 3, "total": 6, "top": 4},
        {"team": "t 1", "rows": 3, "total": 9, "top": 5},
    ]
    assert len(github.calls) == 1
    hits = await run(fresh.search("1", fields=["team"], limit=1))
    assert [hit["_id"] for hit in hits] == ["u1"]
    assert len(github.calls) == 3  # the manifest again, then the one hit


async def test_query_sorting_paging_and_projection(github: FakeGitHub, connect: Any) -> None:
    github.commit(
        {
            f"data/users/{name}.json": {"_id": name, "age": age, "team": team}
            for name, age, team in [
                ("ada", 36, "x"),
                ("bob", None, "x"),
                ("cy", 20, "y"),
                ("di", 36, "y"),
            ]
        }
    )
    query = connect().collection("users").query()
    by_age = query.order_by("age", descending=True)
    assert [row["_id"] for row in await run(by_age.all())] == ["ada", "di", "cy", "bob"]
    assert await run(by_age.offset(1).limit(2).select("age").all()) == [
        {"_id": "di", "age": 36},
        {"_id": "cy", "age": 20},
    ]
    assert (await run(by_age.offset(2).first()))["_id"] == "cy"
    assert await run(query.where("age", ">", 99).first()) is None
    assert await run(query.limit(0).all()) == []
    assert await run(query.offset(3).count()) == 1
    assert await run(query.where(lambda d: d["team"] == "x").count()) == 2
    assert [row["_id"] for row in await collect(query.limit(2))] == ["ada", "bob"]
    totals = query.order_by("avg", descending=True).limit(1).group_by("team")
    assert await run(totals.aggregate(avg=("avg", "age"))) == [{"team": "x", "avg": 36.0}]
    assert await run(query.where("team", "==", "z").aggregate(n="count", m=("min", "age"))) == [
        {"n": 0, "m": None}
    ]
    for bad in (
        lambda: query.where("a", "~", 1),
        lambda: query.where("a", "<", None),
        lambda: query.where("a", "in", "abc"),
        lambda: query.limit(-1),
    ):
        with pytest.raises(ValidationError):
            bad()
    with pytest.raises(ValidationError):
        await run(query.aggregate(x=("median", "age")))
    with pytest.raises(ValidationError):
        await run(query.aggregate(x="sum"))
    with pytest.raises(ValidationError):
        await run(query.group_by("team").all())


async def test_search_ranks_and_matches_whole_words(github: FakeGitHub, connect: Any) -> None:
    github.commit(
        {
            "data/users/a.json": {"_id": "a", "t": "Git database"},
            "data/users/b.json": {"_id": "b", "t": "git GIT", "tags": ["Database"], "n": {"x": 42}},
            "data/users/c.json": {"_id": "c", "t": "digit database"},
        }
    )
    users = connect().collection("users")
    assert [hit["_id"] for hit in await run(users.search("DATABASE git"))] == ["b", "a"]
    assert [hit["_id"] for hit in await run(users.search("git", limit=1))] == ["b"]
    assert [hit["_id"] for hit in await run(users.search("database", fields=["t"]))] == ["a", "c"]
    assert [hit["_id"] for hit in await run(users.search("42"))] == ["b"]
    with pytest.raises(ValidationError):
        await run(users.search("  !"))
