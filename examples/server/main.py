"""GitDb Server: a small web UI that logs in to a repository, queries and edits it.

Install ``pip install -r examples/server/requirements.txt`` and run
``uvicorn examples.server.main:app --reload``, then open http://127.0.0.1:8000.
Sign in with ``owner/name`` plus a GitHub token; the UI then lists the
collections ("tables") of the repository, queries them and edits their documents.

Credentials stay in memory for the lifetime of the session cookie and are never
written to disk, so run this next to the browser that uses it.
"""

from __future__ import annotations

import json
import math
import secrets
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any, NoReturn, TypeVar

from fastapi import Body, Cookie, Depends, FastAPI, Header, HTTPException, Response

from gitdb import ConflictError, GitDb, GitDbError, ValidationError, new_id
from gitdb.derived import manifest_fields
from gitdb.documents import METADATA_FIELDS, Document, decode_document
from gitdb.paths import PathResolver

#: Name of the cookie holding the opaque session identifier.
SESSION_COOKIE = "gitdb_session"

#: Upper bound for the number of documents one query may return.
MAX_LIMIT = 500

INDEX_HTML = Path(__file__).with_name("static") / "index.html"

#: Shown when somebody else wrote the document that is being edited.
CHANGED = "the document changed since you opened it; reopen it to edit the current version"

T = TypeVar("T")


class Sessions:
    """In-memory map of session id to logged-in :class:`GitDb` client."""

    def __init__(self) -> None:
        self._clients: dict[str, GitDb] = {}

    def login(self, db: GitDb) -> str:
        token = secrets.token_urlsafe(32)
        self._clients[token] = db
        return token

    def get(self, token: str | None) -> GitDb:
        client = self._clients.get(token) if token else None
        if client is None:
            raise HTTPException(status_code=401, detail="sign in first")
        return client

    def logout(self, token: str | None) -> None:
        client = self._clients.pop(token, None) if token else None
        if client is not None:
            client.close()


def _text(payload: Mapping[str, Any], field: str, *, required: bool = True) -> str:
    value = payload.get(field)
    if not isinstance(value, str) or not value.strip():
        if required:
            raise HTTPException(status_code=422, detail=f"{field} is required")
        return ""
    return value.strip()


def _limit(payload: Mapping[str, Any]) -> int:
    try:
        limit = int(payload.get("limit", 50))
    except (TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail="limit must be a number") from exc
    return max(1, min(limit, MAX_LIMIT))


def _run(operation: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    """Call a GitDb operation, turning client errors into HTTP responses."""
    try:
        return operation(*args, **kwargs)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except ConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except GitDbError as exc:
        status = exc.status if exc.status and 400 <= exc.status < 500 else 502
        raise HTTPException(status_code=status, detail=str(exc)) from exc


def _columns(documents: Sequence[Mapping[str, Any]]) -> list[str]:
    """Return the union of the document keys, metadata columns first."""
    seen: list[str] = []
    for document in documents:
        for key in document:
            if key not in seen:
                seen.append(key)
    leading = [key for key in ("_id", "_rev", "_updated_at") if key in seen]
    return leading + [key for key in seen if key not in leading]


def _json_only(content_type: str = Header(default="")) -> None:
    """Refuse form posts, the only writes another origin can send without a preflight."""
    if content_type.partition(";")[0].strip().lower() != "application/json":
        raise HTTPException(status_code=415, detail="send application/json")


def _parse_document(text: str) -> Document:
    """Parse an edited document, leaving out the metadata GitDb maintains."""

    def reject(constant: str) -> NoReturn:
        raise ValueError(f"{constant} is not valid JSON")

    def finite_float(number: str) -> float:
        value = float(number)
        if not math.isfinite(value):
            raise ValueError(f"{number} is outside the finite number range")
        return value

    try:
        document = json.loads(text, parse_constant=reject, parse_float=finite_float)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=f"not valid JSON: {exc}") from exc
    if not isinstance(document, dict):
        raise HTTPException(status_code=422, detail="a document must be a JSON object")
    return {key: value for key, value in document.items() if key not in METADATA_FIELDS}


def _blob(db: GitDb, sha: str) -> Document:
    payload = db.client.get_json(f"/repos/{db.repo}/git/blobs/{sha}")
    return decode_document(payload["content"])


def _shards(db: GitDb, paths: Sequence[str]) -> PathResolver:
    """Work out how documents are sharded from where the existing ones are."""
    directories = [path.split("/")[1:-1] for path in paths]
    depth = max(map(len, directories), default=0)
    width = max((len(name) for names in directories for name in names), default=2)
    longest = max((len(path.rsplit("/", 1)[-1]) - len(".json") for path in paths), default=0)
    resolver = PathResolver(db.root, shard_depth=depth, shard_width=width)
    unclear = depth > 0 and longest <= depth * width  # deeper levels would not show
    for path in paths:
        full = f"{db.root}/{path}".lstrip("/")
        if unclear or resolver.locate(full) is None:
            raise HTTPException(
                status_code=409,
                detail=f"cannot tell how this repository shards its documents (see {full})",
            )
    return resolver


def _editable(
    db: GitDb, collection: str, head: str, *, inserting: bool = False
) -> tuple[GitDb, dict[str, str]]:
    """Return a client that writes ``collection`` the way it is stored, and its blob shas.

    Shards, indexes and manifests are settings of whoever wrote the data, so they
    are read back from the repository: a write that missed one would leave it stale.
    """
    tree = db.client.get_json(f"/repos/{db.repo}/git/commits/{head}")["tree"]["sha"]

    def listing(sha: str, *, recursive: bool = False) -> Mapping[str, Any]:
        response = db.client.request(
            "GET",
            f"/repos/{db.repo}/git/trees/{sha}",
            params={"recursive": "1"} if recursive else None,
        )
        result: Mapping[str, Any] = response.json()
        if result.get("truncated"):
            raise HTTPException(status_code=409, detail="the repository is too large to edit here")
        return result

    missing = False
    for component in db.root.split("/") if db.root else ():
        entry = next((item for item in listing(tree)["tree"] if item["path"] == component), None)
        if entry is None:
            missing = True
            break
        if entry["type"] != "tree":
            raise HTTPException(status_code=409, detail="the data root is not a directory")
        tree = entry["sha"]
    payload = {"tree": []} if missing else listing(tree, recursive=True)
    blobs = {
        str(entry["path"]): str(entry["sha"])
        for entry in payload["tree"]
        if entry["type"] == "blob" and str(entry["path"]).endswith(".json")
    }
    documents = [path for path in blobs if "/" in path and not path.startswith("_")]
    if inserting and not documents:
        raise HTTPException(
            status_code=409,
            detail="cannot tell how this repository shards its documents; "
            "create a document with your configured GitDb client first",
        )
    view = db.on_branch(db.branch)
    view.batch_retries = 0
    view.paths = _shards(db, documents)
    prefix = f"_index/{collection}/"
    view.indexes = {
        collection: tuple(
            path[len(prefix) : -len(".json")] for path in blobs if path.startswith(prefix)
        )
    }
    manifest = blobs.get(f"_manifest/{collection}.json")
    if manifest is not None:
        view.manifests = {collection: tuple(manifest_fields(_blob(db, manifest)))}
    root = f"{db.root}/" if db.root else ""
    return view, {root + path: sha for path, sha in blobs.items()}


def _open(
    db: GitDb, collection: str, doc_id: str, head: str, *, inserting: bool = False
) -> tuple[GitDb, str | None]:
    """Return a client to edit a document with, and the blob sha it is stored under."""
    db.document_path(collection, doc_id)  # rejects bad names before any request
    view, blobs = _editable(db, collection, head, inserting=inserting)
    return view, blobs.get(view.document_path(collection, doc_id))


def _stored(db: GitDb, collection: str, doc_id: str, head: str) -> tuple[GitDb, str]:
    view, sha = _open(db, collection, doc_id, head)
    if sha is None:
        raise HTTPException(status_code=404, detail=f"{collection}/{doc_id} does not exist")
    return view, sha


def _read_document(db: GitDb, collection: str, doc_id: str) -> Mapping[str, Any]:
    """Return a document as text, because JavaScript would round large numbers."""
    _, sha = _stored(db, collection, doc_id, db.resolve_ref(refresh=True))
    body = {key: value for key, value in _blob(db, sha).items() if key not in METADATA_FIELDS}
    text = json.dumps(body, indent=2, sort_keys=True, ensure_ascii=False)
    return {"collection": collection, "id": doc_id, "sha": sha, "text": text}


def _insert(
    db: GitDb, collection: str, doc_id: str, document: Document, message: str
) -> Mapping[str, Any]:
    doc_id = doc_id or new_id()
    for attempt in range(db.batch_retries + 1):
        head = db.resolve_ref(refresh=True)
        view, _ = _open(db, collection, doc_id, head, inserting=True)
        batch = view.batch(message or f"insert {collection}/{doc_id}")
        batch.put(collection, doc_id, document, absent=True)
        try:
            return {
                "collection": collection,
                "id": doc_id,
                "commit": batch.commit(expected_head=head),
            }
        except ConflictError:
            if attempt >= db.batch_retries:
                raise
    raise AssertionError("unreachable")  # pragma: no cover


def _replace(
    db: GitDb, collection: str, doc_id: str, document: Document, sha: str, message: str
) -> Mapping[str, Any]:
    for attempt in range(db.batch_retries + 1):
        head = db.resolve_ref(refresh=True)
        view, current = _stored(db, collection, doc_id, head)
        if current != sha:
            raise HTTPException(status_code=409, detail=CHANGED)
        metadata = {key: value for key, value in _blob(db, sha).items() if key in METADATA_FIELDS}
        batch = view.batch(message or f"update {collection}/{doc_id}")
        batch.put(collection, doc_id, {**document, **metadata}, expected_sha=sha)
        try:
            return {
                "collection": collection,
                "id": doc_id,
                "commit": batch.commit(expected_head=head),
            }
        except ConflictError:
            if attempt >= db.batch_retries:
                raise
    raise AssertionError("unreachable")  # pragma: no cover


def _delete(db: GitDb, collection: str, doc_id: str, sha: str, message: str) -> Mapping[str, Any]:
    for attempt in range(db.batch_retries + 1):
        head = db.resolve_ref(refresh=True)
        view, current = _stored(db, collection, doc_id, head)
        if current != sha:
            raise HTTPException(status_code=409, detail=CHANGED)
        batch = view.batch(message or f"delete {collection}/{doc_id}")
        batch.delete(collection, doc_id, expected_sha=sha)
        try:
            return {
                "collection": collection,
                "id": doc_id,
                "commit": batch.commit(expected_head=head),
            }
        except ConflictError:
            if attempt >= db.batch_retries:
                raise
    raise AssertionError("unreachable")  # pragma: no cover


def create_app(
    sessions: Sessions | None = None,
    *,
    schemas: Mapping[str, Mapping[str, Any]] | None = None,
) -> FastAPI:
    """Build the app; ``schemas`` are enforced on every edit made through it."""
    store = sessions if sessions is not None else Sessions()
    app = FastAPI(title="GitDb Server")

    @app.get("/")
    def index() -> Response:
        return Response(content=INDEX_HTML.read_text(encoding="utf-8"), media_type="text/html")

    @app.post("/api/login")
    def login(response: Response, payload: Mapping[str, Any] = Body(...)) -> Mapping[str, Any]:
        repo = _text(payload, "repo")
        token = _text(payload, "token")
        branch = _text(payload, "branch", required=False) or "main"
        root = _text(payload, "root", required=False) or "data"
        try:
            db = GitDb(repo=repo, token=token, branch=branch, root=root, schemas=schemas)
        except GitDbError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        collections = _run(db.collections)
        response.set_cookie(
            SESSION_COOKIE,
            store.login(db),
            httponly=True,
            samesite="strict",
            path="/",
        )
        return {"repo": repo, "branch": branch, "root": root, "collections": collections}

    @app.post("/api/logout", status_code=204)
    def logout(response: Response, gitdb_session: str | None = Cookie(default=None)) -> None:
        store.logout(gitdb_session)
        response.delete_cookie(SESSION_COOKIE, path="/")

    @app.get("/api/collections")
    def collections(gitdb_session: str | None = Cookie(default=None)) -> Mapping[str, Any]:
        db = store.get(gitdb_session)
        return {"repo": db.repo, "branch": db.branch, "collections": _run(db.collections)}

    @app.post("/api/query")
    def query(
        payload: Mapping[str, Any] = Body(...),
        gitdb_session: str | None = Cookie(default=None),
    ) -> Mapping[str, Any]:
        db = store.get(gitdb_session)
        collection = _run(db.collection, _text(payload, "collection"))
        field = _text(payload, "field", required=False)
        limit = _limit(payload)
        if field:
            documents = _run(collection.find_by, field, payload.get("value", ""), limit=limit)
        else:
            documents = list(_run(collection.all, limit))
        return {
            "collection": collection.name,
            "documents": documents,
            "columns": _columns(documents),
        }

    @app.get("/api/document")
    def read_document(
        collection: str, id: str, gitdb_session: str | None = Cookie(default=None)
    ) -> Mapping[str, Any]:
        return _run(_read_document, store.get(gitdb_session), collection, id)

    @app.post("/api/insert", status_code=201, dependencies=[Depends(_json_only)])
    def insert(
        payload: Mapping[str, Any] = Body(...),
        gitdb_session: str | None = Cookie(default=None),
    ) -> Mapping[str, Any]:
        return _run(
            _insert,
            store.get(gitdb_session),
            _text(payload, "collection"),
            _text(payload, "id", required=False),
            _parse_document(_text(payload, "text")),
            _text(payload, "message", required=False),
        )

    @app.post("/api/replace", dependencies=[Depends(_json_only)])
    def replace(
        payload: Mapping[str, Any] = Body(...),
        gitdb_session: str | None = Cookie(default=None),
    ) -> Mapping[str, Any]:
        return _run(
            _replace,
            store.get(gitdb_session),
            _text(payload, "collection"),
            _text(payload, "id"),
            _parse_document(_text(payload, "text")),
            _text(payload, "sha"),
            _text(payload, "message", required=False),
        )

    @app.post("/api/delete", dependencies=[Depends(_json_only)])
    def delete(
        payload: Mapping[str, Any] = Body(...),
        gitdb_session: str | None = Cookie(default=None),
    ) -> Mapping[str, Any]:
        return _run(
            _delete,
            store.get(gitdb_session),
            _text(payload, "collection"),
            _text(payload, "id"),
            _text(payload, "sha"),
            _text(payload, "message", required=False),
        )

    return app


app = create_app()
