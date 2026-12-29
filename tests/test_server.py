"""Tests for the GitDb Server web UI example; GitHub HTTP is mocked."""

from __future__ import annotations

import re
from collections.abc import Iterator
from typing import Any

import pytest
import responses
from fastapi.testclient import TestClient

from gitdb import GitDb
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


def test_edits_round_trip_with_metadata_and_messages(
    github: FakeGitHub, client: TestClient
) -> None:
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


@pytest.mark.parametrize(
    ("payload", "status"),
    [
        ({"id": "ada", "text": "{"}, 422),
        ({"id": "ada", "text": "[]"}, 422),
        ({"id": "ada", "text": '{"n": NaN}'}, 422),
        ({"id": "../x", "text": "{}"}, 422),
        ({"id": "ada", "text": '{"n": "one"}'}, 422),
    ],
)
def test_edits_reject_bad_documents(
    github: FakeGitHub, payload: dict[str, Any], status: int
) -> None:
    schemas = {"users": {"properties": {"n": {"type": "integer"}}}}
    with TestClient(SERVER.create_app(schemas=schemas)) as client:
        assert edit(client, "insert", **payload).status_code in (401, status)
        sign_in(client)
        assert edit(client, "insert", **payload).status_code == status
        form = client.post("/api/insert", content=b"{}", headers={"Content-Type": "text/plain"})
        assert form.status_code == 415
        missing = edit(client, "delete", id="nobody", sha="0")
        assert missing.status_code == 404
    assert github.writes() == []
