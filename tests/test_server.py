"""Tests for the GitDb Server web UI example; GitHub HTTP is mocked."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import responses
from fastapi.testclient import TestClient

from gitdb import GitDb
from gitdb.derived import apply_manifest, build_index
from tests.conftest import API, REPO, blob_url, tree_payload, tree_url
from tests.fake_github import FakeGitHub
from tests.test_examples import load_example

SERVER = load_example("server/main.py")
CREDENTIALS = {"repo": REPO, "token": "t0ken", "branch": "main", "root": "data"}


def register_root(entries: list[dict[str, str]]) -> None:
    responses.add(
        responses.GET,
        f"{API}/repos/{REPO}/contents/data",
        json=entries,
        status=200,
    )


def register_users(documents: dict[str, dict[str, Any]]) -> None:
    responses.add(
        responses.GET,
        tree_url("main:data/users"),
        json=tree_payload([(f"{doc_id}.json", f"blob-{doc_id}") for doc_id in documents]),
        status=200,
    )
    for doc_id, document in documents.items():
        responses.add(responses.GET, blob_url(f"blob-{doc_id}"), json=document, status=200)


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(SERVER.create_app()) as test_client:
        yield test_client


def sign_in(client: TestClient) -> Any:
    return client.post("/api/login", json=CREDENTIALS)


@responses.activate
def test_login_lists_collections_and_hides_derived_directories(client: TestClient) -> None:
    register_root(
        [
            {"name": "users", "type": "dir"},
            {"name": "notes", "type": "dir"},
            {"name": "_index", "type": "dir"},
            {"name": "README.md", "type": "file"},
        ]
    )
    response = sign_in(client)
    assert response.status_code == 200
    assert response.json()["collections"] == ["notes", "users"]
    assert client.cookies.get(SERVER.SESSION_COOKIE)


@responses.activate
def test_endpoints_require_a_session(client: TestClient) -> None:
    assert client.get("/api/collections").status_code == 401
    assert client.post("/api/query", json={"collection": "users"}).status_code == 401


@responses.activate
def test_query_returns_documents_and_columns(client: TestClient) -> None:
    register_root([{"name": "users", "type": "dir"}])
    sign_in(client)
    register_users({"a": {"_id": "a", "name": "Ada"}, "b": {"_id": "b", "name": "Grace"}})
    payload = client.post("/api/query", json={"collection": "users", "limit": 10}).json()
    assert payload["collection"] == "users"
    assert payload["columns"] == ["_id", "name"]
    assert [document["name"] for document in payload["documents"]] == ["Ada", "Grace"]


@responses.activate
def test_query_filters_by_field_value(client: TestClient) -> None:
    register_root([{"name": "users", "type": "dir"}])
    sign_in(client)
    register_users({"a": {"_id": "a", "name": "Ada"}, "b": {"_id": "b", "name": "Grace"}})
    payload = client.post(
        "/api/query", json={"collection": "users", "field": "name", "value": "Grace"}
    ).json()
    assert [document["_id"] for document in payload["documents"]] == ["b"]


@responses.activate
def test_query_rejects_invalid_collection_names(client: TestClient) -> None:
    register_root([{"name": "users", "type": "dir"}])
    sign_in(client)
    response = client.post("/api/query", json={"collection": "../etc"})
    assert response.status_code == 422


@responses.activate
def test_logout_drops_the_session(client: TestClient) -> None:
    register_root([{"name": "users", "type": "dir"}])
    sign_in(client)
    assert client.post("/api/logout").status_code == 204
    assert client.get("/api/collections").status_code == 401


def test_index_page_is_served(client: TestClient) -> None:
    response = client.get("/")
    assert response.status_code == 200
    assert "GitDb Server" in response.text


# --------------------------------------------------------------------- editing
@pytest.fixture
def github() -> Iterator[FakeGitHub]:
    """A stateful repository, so edits can be checked by what they leave behind."""
    fake = FakeGitHub()
    with responses.RequestsMock(assert_all_requests_are_fired=False) as mock:
        for method in ("GET", "POST", "PATCH"):
            mock.add_callback(
                method,
                re.compile(".*"),
                lambda call: fake.handle(call.method, call.url, call.headers, call.body),
            )
        yield fake


def open_document(client: TestClient, doc_id: str) -> Any:
    return client.get("/api/document", params={"collection": "users", "id": doc_id})


def edit(client: TestClient, action: str, **payload: Any) -> Any:
    return client.post(f"/api/{action}", json={"collection": "users", **payload})


@pytest.mark.parametrize("root", ["", "data", "nested/data"])
def test_edit_discovery_walks_pinned_trees(github: FakeGitHub, root: str) -> None:
    path = "/".join(part for part in (root, "users/ada.json") if part)
    old_head = github.commit({path: {"name": "old"}})
    old_sha = github.trees[github.commits[old_head]["tree"]][path]
    original = github._tree_get

    def tree_get(sha: str, query: Any, headers: Any) -> Any:
        assert sha in github.trees  # no commit:path expressions
        return original(sha, query, headers)

    github._tree_get = tree_get  # type: ignore[method-assign]

    def race(method: str, request_path: str) -> None:
        if method == "GET" and "/git/trees/" in request_path:
            github.before = None
            github.commit({path: {"name": "new"}})

    github.before = race
    with GitDb(repo=REPO, token="t0ken", root=root) as db:
        _, files = SERVER._editable(db, "users", old_head)
    assert files[path] == old_sha
    assert github.refs["main"] != old_head


@pytest.mark.parametrize("root", ["data", "nested/missing"])
def test_edit_discovery_allows_missing_root(github: FakeGitHub, root: str) -> None:
    head = github.commit({"nested/other.json": {}})
    with GitDb(repo=REPO, token="t0ken", root=root) as db:
        _, files = SERVER._editable(db, "users", head)
    assert files == {}


@pytest.mark.parametrize("truncated_at", [1, 2, 3])
def test_edit_discovery_rejects_truncated_tree(
    github: FakeGitHub, client: TestClient, truncated_at: int
) -> None:
    github.commit({"nested/data/users/ada.json": {}})
    assert client.post("/api/login", json={**CREDENTIALS, "root": "nested/data"}).status_code == 200
    original = github._tree_get
    calls = 0

    def tree_get(sha: str, query: Any, headers: Any) -> Any:
        nonlocal calls
        calls += 1
        status, response_headers, body = original(sha, query, headers)
        payload = json.loads(body)
        if calls == truncated_at:
            payload["truncated"] = True
        return status, response_headers, json.dumps(payload).encode()

    github._tree_get = tree_get  # type: ignore[method-assign]
    response = edit(client, "insert", id="bob", text="{}")
    assert response.status_code == 409
    assert github.writes() == []


def test_edit_discovery_rejects_root_that_is_a_file(github: FakeGitHub, client: TestClient) -> None:
    sign_in(client)
    github.commit({"data": {}})
    response = edit(client, "insert", id="bob", text="{}")
    assert response.status_code == 409
    assert github.writes() == []


def test_edit_discovery_rejects_missing_tree_object(github: FakeGitHub, client: TestClient) -> None:
    sign_in(client)
    github._tree_get = lambda _sha, _query, _headers: github._missing()  # type: ignore[method-assign]
    response = edit(client, "insert", id="bob", text="{}")
    assert response.status_code == 404
    assert github.writes() == []


def test_edits_round_trip_with_metadata_and_messages(
    github: FakeGitHub, client: TestClient
) -> None:
    github.commit({"data/users/bob.json": {}})
    sign_in(client)
    created = edit(client, "insert", id="ada", text='{"n": 9007199254740993, "_rev": 40}')
    assert created.status_code == 201
    stored = github.files()["data/users/ada.json"]
    assert (stored["_id"], stored["_rev"], stored["n"]) == ("ada", 1, 9007199254740993)

    opened = open_document(client, "ada").json()
    assert opened["text"] == '{\n  "n": 9007199254740993\n}'
    message = "Raise n"
    saved = edit(
        client, "replace", id="ada", sha=opened["sha"], text='{"m": 1}', message=message
    ).json()
    assert github.commits[saved["commit"]]["message"] == message
    replaced = github.files()["data/users/ada.json"]
    assert (replaced["_rev"], replaced["m"], "n" in replaced) == (2, 1, False)
    assert replaced["_created_at"] == stored["_created_at"]

    removed = edit(client, "delete", id="ada", sha=open_document(client, "ada").json()["sha"])
    assert github.commits[removed.json()["commit"]]["message"] == "delete users/ada"
    assert "data/users/ada.json" not in github.files()
    generated = edit(client, "insert", text="{}").json()["id"]
    assert f"data/users/{generated}.json" in github.files()


def test_edits_refuse_to_overwrite(github: FakeGitHub, client: TestClient) -> None:
    sign_in(client)
    github.commit({"data/users/ada.json": {"n": 1}})
    sha = open_document(client, "ada").json()["sha"]
    assert edit(client, "insert", id="ada", text="{}").status_code == 409

    github.commit({"data/users/ada.json": {"n": 2}})
    for action in ("replace", "delete"):
        response = edit(client, action, id="ada", sha=sha, text="{}")
        assert response.status_code == 409
        assert "changed since you opened it" in response.json()["detail"]

    # The same clash, landing after the server looked but before it commits.
    sha = open_document(client, "ada").json()["sha"]

    def interfere(method: str, path: str) -> None:
        if "/git/ref/" in path:
            github.before = None
            github.commit({"data/users/ada.json": {"n": 3}})

    github.before = interfere
    assert edit(client, "replace", id="ada", sha=sha, text="{}").status_code == 409
    assert github.files()["data/users/ada.json"] == {"n": 3}


@pytest.mark.parametrize("action", ["insert", "replace", "delete"])
@pytest.mark.parametrize("phase", ["discovery", "publish", "both"])
def test_edits_restart_discovery_and_preserve_concurrent_derived_files(
    github: FakeGitHub, client: TestClient, action: str, phase: str
) -> None:
    ada = "data/users/ada.json"
    bob = "data/users/bob.json"
    index = "data/_index/users/team.json"
    manifest = "data/_manifest/users.json"
    github.commit({bob: {"_id": "bob", "team": "old"}})
    if action != "insert":
        github.commit({ada: {"_id": "ada", "team": "red"}})
    sign_in(client)
    sha = open_document(client, "ada").json()["sha"] if action != "insert" else ""
    raced: list[str] = []

    def race(method: str, path: str) -> None:
        point = (
            "discovery"
            if method == "GET" and "/git/trees/" in path
            else "publish"
            if method == "PATCH"
            else ""
        )
        if not point or point in raced or phase not in (point, "both"):
            return
        raced.append(point)
        documents = {
            entry.rsplit("/", 1)[-1][:-5]: document
            for entry, document in github.files().items()
            if entry.startswith("data/users/")
        }
        documents["bob"] = {"_id": "bob", "team": point}
        github.commit(
            {
                bob: documents["bob"],
                index: build_index("users", "team", documents),
                manifest: apply_manifest({}, "users", documents, ["team"]),
            }
        )

    github.before = race
    response = edit(client, action, id="ada", sha=sha, text='{"team": "blue"}')
    github.before = None
    assert response.status_code == (201 if action == "insert" else 200), response.text
    assert raced == (["discovery", "publish"] if phase == "both" else [phase])
    files = github.files()
    documents = {
        entry.rsplit("/", 1)[-1][:-5]: document
        for entry, document in files.items()
        if entry.startswith("data/users/")
    }
    expected_index = build_index("users", "team", documents)
    assert files[index]["values"] == expected_index["values"]
    assert files[index]["ids"] == expected_index["ids"]
    assert files[manifest]["documents"] == {
        doc_id: {"team": document["team"]} for doc_id, document in documents.items()
    }
    assert (ada in files) == (action != "delete")


@pytest.mark.parametrize("action", ["insert", "replace", "delete"])
def test_edit_retry_preserves_document_guard(
    github: FakeGitHub, client: TestClient, action: str
) -> None:
    path = "data/users/ada.json"
    github.commit({"data/users/bob.json": {}})
    if action != "insert":
        github.commit({path: {"n": 1}})
    sign_in(client)
    sha = open_document(client, "ada").json()["sha"] if action != "insert" else ""

    def race(method: str, _path: str) -> None:
        if method == "PATCH":
            github.before = None
            github.commit({path: {"n": 2}})

    github.before = race
    response = edit(client, action, id="ada", sha=sha, text='{"n": 9}')
    assert response.status_code == 409
    assert github.files()[path] == {"n": 2}


def test_edits_maintain_stored_indexes_manifests_and_shards(
    github: FakeGitHub, client: TestClient
) -> None:
    options: dict[str, Any] = {
        "indexes": {"users": ["team"]},
        "manifests": {"users": ["nick", "team"]},
        "shard_depth": 2,
        "shard_width": 1,
    }
    db = GitDb(REPO, "t0ken", **options)
    db.collection("users").insert({"team": "red"}, id="grace")
    sign_in(client)
    edit(client, "insert", id="ada", text='{"team": "blue", "nick": "Al"}')
    sha = open_document(client, "grace").json()["sha"]
    edit(client, "replace", id="grace", sha=sha, text='{"team": "blue"}')

    files = github.files()
    assert {"data/users/a/d/ada.json", "data/users/g/r/grace.json"} <= set(files)
    assert files["data/_index/users/team.json"]["values"] == {"blue": ["ada", "grace"]}
    assert files["data/_manifest/users.json"]["documents"] == {
        "ada": {"nick": "Al", "team": "blue"},
        "grace": {"team": "blue"},
    }
    sha = open_document(client, "ada").json()["sha"]
    edit(client, "delete", id="ada", sha=sha)
    assert github.files()["data/_index/users/team.json"]["values"] == {"blue": ["grace"]}


def test_edits_refuse_an_unclear_layout(github: FakeGitHub, client: TestClient) -> None:
    sign_in(client)
    github.commit({"data/users/ab/ab.json": {}})  # ids of 3+ characters may nest deeper
    response = edit(client, "insert", id="abcdef", text="{}")
    assert response.status_code == 409
    assert "shards" in response.json()["detail"]


@pytest.mark.parametrize("emptied", [False, True])
def test_edits_refuse_to_guess_the_layout_without_documents(
    github: FakeGitHub, client: TestClient, emptied: bool
) -> None:
    sign_in(client)
    if emptied:
        github.commit({"data/users/ad/ada.json": {}})
        sha = open_document(client, "ada").json()["sha"]
        assert edit(client, "delete", id="ada", sha=sha).status_code == 200
    writes = github.writes()
    response = edit(client, "insert", id="ada", text="{}")
    assert response.status_code == 409
    assert "shards" in response.json()["detail"]
    assert github.writes() == writes
    assert open_document(client, "ada").status_code == 404


@pytest.mark.parametrize(
    ("payload", "status"),
    [
        ({"id": "ada", "text": "{"}, 422),
        ({"id": "ada", "text": "[]"}, 422),
        ({"id": "ada", "text": '{"n": NaN}'}, 422),
        ({"id": "ada", "text": '{"n": Infinity}'}, 422),
        ({"id": "ada", "text": '{"n": 1e999}'}, 422),
        ({"id": "../x", "text": "{}"}, 422),
        ({"id": "ada", "text": '{"n": "one"}'}, 422),
    ],
)
def test_edits_reject_bad_documents(
    github: FakeGitHub, payload: dict[str, Any], status: int
) -> None:
    schemas = {"users": {"properties": {"n": {"type": "integer"}}}}
    github.commit({"data/users/bob.json": {}})
    with TestClient(SERVER.create_app(schemas=schemas)) as client:
        assert edit(client, "insert", **payload).status_code in (401, status)
        sign_in(client)
        assert edit(client, "insert", **payload).status_code == status
        form = client.post("/api/insert", content=b"{}", headers={"Content-Type": "text/plain"})
        assert form.status_code == 415
        missing = edit(client, "delete", id="nobody", sha="0")
        assert missing.status_code == 404
    assert github.writes() == []


NODE = shutil.which("node")
ROOT = Path(__file__).parents[1]


def _browser_functions(page: str, *ranges: tuple[str, str]) -> list[str]:
    html = (ROOT / page).read_text(encoding="utf-8")
    _, marker, tail = html.partition("<script>")
    script, end_marker, _ = tail.partition("</script>")
    assert marker and end_marker
    result = []
    for start, end in ranges:
        start_at = script.index(start)
        end_at = script.index(end, start_at)
        result.append(script[start_at:end_at])
    return result


def _run_browser_harness(page: str, mode: str, functions: list[str]) -> None:
    if NODE is None:
        pytest.skip("needs Node.js")
    program = r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const input = JSON.parse(fs.readFileSync(0, "utf8"));
const deferred = () => {
  let resolve;
  const promise = new Promise((done) => { resolve = done; });
  return { promise, resolve };
};
const labels = {
  insert: { title: "New document in", idle: "Create", busy: "Creating...", done: "Created" },
  edit: { title: "Edit", idle: "Save", busy: "Saving...", done: "Saved" },
  delete: { title: "Delete", idle: "Delete", busy: "Deleting...", done: "Deleted" },
};
const primary = {
  disabled: false, textContent: "", classList: { toggle() {} },
};
const cancel = { disabled: false };
const form = {
  text: { value: "", readOnly: false, focus() {} },
  document_id: { value: "" },
  message: { value: "", placeholder: "", focus() {} },
  ariaBusy: "false",
  reset() {
    this.text.value = "";
    this.document_id.value = "";
    this.message.value = "";
  },
  querySelector() { return primary; },
  querySelectorAll() { return [primary, cancel]; },
  setAttribute(name, value) { if (name === "aria-busy") this.ariaBusy = value; },
};
const node = () => ({ textContent: "", classList: { toggle() {} } });
const status = node();
const title = node();
const editorId = node();
const closes = [];
const dialog = {
  showModal() {},
  close() {
    closes.push({
      text: form.text.value, ariaBusy: form.ariaBusy, disabled: primary.disabled,
    });
  },
};
const elements = {
  "#editor": form,
  "#editor-dialog": dialog,
  "#editor-title": title,
  "#editor-id": editorId,
  "#editor-status": status,
};
const $ = (selector) => elements[selector];
const say = (element, message) => { element.textContent = message; };
const busy = (target, isBusy, label) => {
  for (const control of target.querySelectorAll("button")) control.disabled = isBusy;
  primary.textContent = isBusy ? label.busy : label.idle;
  target.setAttribute("aria-busy", String(isBusy));
};
const documents = {
  editable: (document_) => document_,
  serialize: (value) => JSON.stringify(value),
  parse: (text) => JSON.parse(text),
  isValidName: () => true,
  newId: () => "generated",
};
const loads = new Map();
const load = (id) => {
  const request = deferred();
  loads.set(id, request);
  return request.promise;
};
const openDocument = (_collection, id) => load(id);
const api = (path) => {
  const query = new URLSearchParams(path.slice(path.indexOf("?") + 1));
  return load(query.get("id"));
};
let saveCount = 0;
let resolveSecondSave;
const commitDocument = () => {
  saveCount++;
  return saveCount === 1
    ? Promise.resolve({})
    : new Promise((resolve) => { resolveSecondSave = resolve; });
};
const post = () => {
  saveCount++;
  return saveCount === 1
    ? Promise.resolve({ id: "saved-1" })
    : new Promise((resolve) => { resolveSecondSave = resolve; });
};
let refreshCount = 0;
const firstRefresh = deferred();
const refresh = () => ++refreshCount === 1 ? firstRefresh.promise : Promise.resolve();
let ui;
if (input.mode !== "layout") {
  const build = new Function(
    "openDocument", "api", "URLSearchParams", "GitDbDocuments", "$", "EDITOR_LABELS",
    "say", "busy", "commitDocument", "post", "refresh",
    `let editing = null;
     ${input.functions[0]}
     ${input.functions[1]}
     return {
       openEditor, submitEditor,
       closeEditor() { editing = null; },
       get editing() { return editing; },
     };`,
  );
  ui = build(
    openDocument, api, URLSearchParams, documents, $, labels, say, busy,
    commitDocument, post, refresh,
  );
}
(async () => {
  if (input.mode === "open-race") {
    const oldLoad = ui.openEditor("edit", "users", "old");
    ui.closeEditor();
    const newLoad = ui.openEditor("edit", "users", "new");
    loads.get("new").resolve({ sha: "new-sha", document: { name: "new" }, text: "new" });
    await newLoad;
    assert.equal(form.text.value, input.example ? "new" : '{"name":"new"}');
    loads.get("old").resolve({ sha: "old-sha", document: { name: "old" }, text: "old" });
    await oldLoad;
    assert.equal(form.text.value, input.example ? "new" : '{"name":"new"}');
    assert.equal(ui.editing.sha, "new-sha");
    assert.equal(primary.disabled, false);
  } else if (input.mode === "submit-race") {
    await ui.openEditor("insert", "users");
    form.document_id.value = "first";
    const firstSave = ui.submitEditor();
    await Promise.resolve();
    await Promise.resolve();
    assert.equal(refreshCount, 1);
    assert.deepEqual(closes[0], { text: "", ariaBusy: "false", disabled: false });

    await ui.openEditor("insert", "users");
    form.document_id.value = "second";
    const secondSave = ui.submitEditor();
    assert.equal(ui.editing.saving, true);
    assert.equal(primary.disabled, true);

    firstRefresh.resolve();
    await firstSave;
    assert.equal(ui.editing.saving, true);
    assert.equal(primary.disabled, true);
    assert.equal(form.ariaBusy, "true");

    resolveSecondSave({ id: "saved-2" });
    await secondSave;
  } else {
    require(input.documentsPath);
    const documents = globalThis.GitDbDocuments;
    const files = new Map([
      ["users/ada.json", "plain-sha"],
      ["users/ad/ada.json", "sharded-sha"],
    ]);
    let writes = 0;
    const readHead = async () => ({ head: "head", files });
    const documentPaths = (contents) => [...contents.keys()];
    const pathOf = (contents, collection, id) => [...contents.keys()].find(
      (path) => path.startsWith(`${collection}/`) && path.endsWith(`/${id}.json`),
    );
    const never = async () => { writes++; throw new Error("unexpected write"); };
    const commit = new Function(
      "GitDbDocuments", "readHead", "documentPaths", "pathOf", "readFile", "joinPath", "github",
      `let session = { root: "data", branch: "main" };
       const DERIVED = ["_index", "_manifest"];
       ${input.functions[0]}
       return commitDocument;`,
    )(
      documents,
      readHead,
      documentPaths,
      pathOf,
      never,
      (...parts) => parts.filter(Boolean).join("/"),
      never,
    );
    for (const body of [{ name: "updated" }, null]) {
      await assert.rejects(
        commit({ collection: "users", id: "ada", body, sha: "plain-sha", message: "write" }),
        /cannot tell how this repository shards its documents/,
      );
    }
    assert.equal(writes, 0);
  }
})().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
"""
    done = subprocess.run(
        [NODE, "-e", program],
        input=json.dumps(
            {
                "mode": mode,
                "example": page.startswith("examples/"),
                "functions": functions,
                "documentsPath": str(ROOT / "site" / "documents.js"),
            }
        ),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert done.returncode == 0, done.stderr


@pytest.mark.parametrize("page", ["site/index.html", "examples/server/static/index.html"])
@pytest.mark.parametrize("mode", ["open-race", "submit-race"])
def test_browser_editor_ignores_stale_work_and_isolates_new_edits(page: str, mode: str) -> None:
    functions = _browser_functions(
        page,
        ("async function openEditor(", "async function submitEditor("),
        ("async function submitEditor(", "/** Show the table that was edited"),
    )
    _run_browser_harness(page, mode, functions)


def test_browser_scan_matches_large_integers() -> None:
    if NODE is None:
        pytest.skip("needs Node.js")
    function = _browser_functions(
        "site/index.html", ("function matches(", "/**\n       * Look documents up")
    )[0]
    program = f"""
require({json.dumps(str(ROOT / "site" / "documents.js"))});
{function}
const found = (stored, value) => matches({{ n: stored }}, "n", value);
console.log(JSON.stringify([
  found(1e16, "10000000000000000"),
  found(1e16, "1e+16"),
  found([1, 1e22], "10000000000000000000000"),
  found(1e16, "10000000000000001"),
  found("1e+16", "10000000000000000"),
]));
"""
    done = subprocess.run(
        [NODE, "-e", program], capture_output=True, text=True, encoding="utf-8", check=False
    )
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout) == [True, True, True, False, False]


@pytest.mark.parametrize("page", ["site/index.html", "examples/server/static/index.html"])
def test_browser_query_reruns_after_an_active_query(page: str) -> None:
    if NODE is None:
        pytest.skip("needs Node.js")
    function = _browser_functions(
        page,
        ("let queryQueued = false;", "/** The change being made in the editor dialog. */"),
    )[0]
    program = r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const input = JSON.parse(fs.readFileSync(0, "utf8"));
const deferred = () => {
  let resolve;
  const promise = new Promise((done) => { resolve = done; });
  return { promise, resolve };
};
const queryForm = {
  collection: { value: "users" },
  field: { value: "name" },
  value: { value: "Ada" },
  limit: { value: "10" },
  querySelectorAll: () => [],
};
const classList = { add() {}, remove() {}, contains: () => false };
const elements = {
  "#query": queryForm,
  "#query-status": { classList, textContent: "" },
  "#query-empty": { classList, textContent: "" },
  "#collections": { children: [] },
  "#results": { replaceChildren() {} },
};
const $ = (selector) => elements[selector];
const requests = [];
const request = () => {
  const item = deferred();
  requests.push(item);
  return item.promise;
};
const rendered = [];
let isBusy = false;
const busy = (_form, value) => { isBusy = value; };
const say = (element, text) => { element.textContent = text; };
const run = new Function(
  "$", "boundedLimit", "findBy", "readDocuments", "listEntries", "post",
  "columnsOf", "showResults", "busy", "say",
  `let querying = false; ${input.function}; return runQuery;`,
)(
  $, () => 10, request, async () => [], async () => [], request,
  (documents) => documents.length ? ["name"] : [],
  (...args) => rendered.push(args), busy, say,
);
(async () => {
  const first = run();
  await Promise.resolve();
  assert.equal(requests.length, 1);
  await run();
  assert.equal(requests.length, 1);
  requests[0].resolve(input.server
    ? { columns: ["name"], documents: [{ _id: "ada", name: "Ada" }], collection: "users" }
    : [{ _id: "ada", name: "Ada" }]);
  await new Promise(setImmediate);
  assert.equal(requests.length, 2);
  requests[1].resolve(input.server
    ? { columns: ["name"], documents: [{ _id: "ada", name: "Ada" }], collection: "users" }
    : [{ _id: "ada", name: "Ada" }]);
  await first;
  assert.equal(rendered.length, 2);
  assert.equal(isBusy, false);
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
    done = subprocess.run(
        [str(NODE), "-e", program],
        input=json.dumps(
            {
                "function": function,
                "server": page.startswith("examples/"),
            }
        ),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert done.returncode == 0, done.stderr


def test_hosted_writes_validate_existing_ambiguous_layouts() -> None:
    functions = _browser_functions(
        "site/index.html",
        ("async function commitDocument(", "/** Union of the document keys"),
    )
    _run_browser_harness("site/index.html", "layout", functions)


def test_hosted_discovery_walks_pinned_trees_and_fails_closed() -> None:
    if NODE is None:
        pytest.skip("needs Node.js")
    function = _browser_functions(
        "site/index.html", ("function repoPath(", "async function readFile(")
    )[0]
    program = r"""
const assert = require("node:assert/strict");
const input = JSON.parse(require("node:fs").readFileSync(0, "utf8"));
const session = { repo: "owner/repo", branch: "main", root: "nested/data" };
let head = "old";
let treeCalls = 0;
let truncate = 0;
let failTree = false;
let firstEntry = { path: "nested", type: "tree", sha: "nested-tree" };
const requests = [];
const github = async (path) => {
  requests.push(path);
  if (path.endsWith("/ref/heads/main")) return { object: { sha: head } };
  if (path.endsWith("/commits/old")) return { tree: { sha: "root-tree" } };
  if (!path.includes("/trees/")) throw new Error(`unexpected ${path}`);
  treeCalls++;
  head = "new";
  if (failTree) throw new Error("tree unavailable");
  const name = path.split("/trees/")[1];
  const entries = {
    "root-tree": [firstEntry],
    "nested-tree": [{ path: "data", type: "tree", sha: "data-tree" }],
    "data-tree?recursive=1": [{ path: "users/ada.json", type: "blob", sha: "old-blob" }],
    "root-tree?recursive=1": [{ path: "users/ada.json", type: "blob", sha: "root-blob" }],
  };
  assert.ok(Object.hasOwn(entries, name), `unexpected tree ${name}`);
  return { tree: entries[name].filter(Boolean), truncated: treeCalls === truncate };
};
const readHead = new Function("session", "github", `${input.function}; return readHead;`)(
  session, github,
);
const reset = () => { head = "old"; treeCalls = 0; requests.length = 0; };
(async () => {
  const pinned = await readHead();
  assert.equal(pinned.head, "old");
  assert.equal(pinned.files.get("users/ada.json"), "old-blob");
  assert.deepEqual(requests.map((path) => path.split("/git/")[1]), [
    "ref/heads/main", "commits/old", "trees/root-tree", "trees/nested-tree",
    "trees/data-tree?recursive=1",
  ]);
  for (const point of [1, 2, 3]) {
    reset(); truncate = point;
    await assert.rejects(readHead(), /too large/);
  }
  reset(); truncate = 0; session.root = "";
  assert.equal((await readHead()).files.get("users/ada.json"), "root-blob");
  reset(); session.root = "nested/data"; firstEntry = null;
  assert.equal((await readHead()).files.size, 0);
  reset(); firstEntry = { path: "nested", type: "blob", sha: "blob" };
  await assert.rejects(readHead(), /not a directory/);
  reset(); failTree = true;
  await assert.rejects(readHead(), /tree unavailable/);
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
    done = subprocess.run(
        [str(NODE), "-e", program],
        input=json.dumps({"function": function}),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert done.returncode == 0, done.stderr


def test_hosted_discovery_works_with_demo_tree_api() -> None:
    if NODE is None:
        pytest.skip("needs Node.js")
    function = _browser_functions(
        "site/index.html", ("function repoPath(", "async function readFile(")
    )[0]
    program = r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const input = JSON.parse(fs.readFileSync(0, "utf8"));
global.window = {};
global.document = { currentScript: { src: "https://example.com/demo/server.js" } };
global.crypto = require("node:crypto").webcrypto;
global.fetch = async () => ({ ok: true, json: async () => input.snapshot });
require(input.demo);
(async () => {
  const session = await window.GitDbDemo.open();
  const github = async (path) => {
    const response = await window.GitDbDemo.fetch(`https://api.github.com${path}`);
    assert.equal(response.status, 200, path);
    return response.json();
  };
  const readHead = new Function("session", "github", `${input.function}; return readHead;`)(
    session, github,
  );
  const { files } = await readHead();
  for (const path of Object.keys(input.snapshot.files)) {
    assert.ok(files.has(path.slice(session.root.length + 1)), path);
  }
})().catch((error) => { console.error(error); process.exitCode = 1; });
"""
    done = subprocess.run(
        [str(NODE), "-e", program],
        input=json.dumps(
            {
                "function": function,
                "demo": str(ROOT / "site" / "demo" / "server.js"),
                "snapshot": json.loads((ROOT / "site" / "demo" / "repository.json").read_text()),
            }
        ),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert done.returncode == 0, done.stderr
