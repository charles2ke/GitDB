# GitDb

[![Sponsor](https://img.shields.io/badge/Sponsor-charles2ke-ea4aaa?logo=githubsponsors)](https://github.com/sponsors/charles2ke)

[![CI](https://github.com/charles2ke/GitDb/actions/workflows/ci.yml/badge.svg)](https://github.com/charles2ke/GitDb/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/python-3.11%2B-blue.svg)](https://www.python.org/downloads/)
[![License](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)

Use a GitHub repository as a lightweight document database.

GitDb stores JSON documents as files in a Git repository and talks to the GitHub
REST API (Contents API for single documents, Git Data API for batched commits).
Every write is a commit, so you get a full audit trail, diffs, pull-request
review and rollbacks for free — with no server to run.

It is a good fit for configuration, seed data, small catalogues, feature flags,
CMS-like content and demos. It is **not** a replacement for a real database; see
[Limitations](#limitations).

Try it without installing anything at **<https://charles2ke.github.io/GitDB/>**:
the page opens GitDb Server on a demo server with sample tables — see
[GitDb Server](#gitdb-server).

## Is it a fit?

| Works well | Look elsewhere |
| --- | --- |
| Configuration, feature flags, seed data | High write throughput: a branch ref serializes writes |
| Small catalogues, CMS-like content, demos | Large datasets: keep a repository below ~1 GB |
| Data that benefits from review and history | Joins or server-side query execution |
| Read-mostly workloads behind a cache | Low-latency or multi-document transactional work |

## Why GitDb

- **No infrastructure.** The GitHub repository you already have *is* the
  database; there is nothing to deploy, back up or pay for.
- **History for free.** Every write is a commit, so you get diffs, blame,
  `history()`, `restore()` and `revert()` without extra bookkeeping, plus
  `diff()`, `merge()` and `as_of()` on the data itself.
- **Familiar document API.** `insert`/`get`/`update`/`upsert`/`delete`, paging,
  batches, optional secondary indexes, and a mirrored `async` client.
- **Reads without a token.** `read_only=True` serves public data straight from
  `raw.githubusercontent.com`, pinned to an immutable commit.
- **Built for the rate limit.** ETag caching, bulk blob reads, optional GraphQL
  fetches, batching and proactive pacing keep request counts low.

## Contents

- [Is it a fit?](#is-it-a-fit)
- [Why GitDb](#why-gitdb)
- [Install](#install)
- [Quickstart](#quickstart)
- [GitDb Server](#gitdb-server)
- [Storage layout](#storage-layout)
- [API reference](#api-reference)
- [Concurrency semantics](#concurrency-semantics)
- [Snapshots and pinned reads](#snapshots-and-pinned-reads)
- [Indexes and manifests](#indexes-and-manifests)
- [Schemas](#schemas)
- [Queries and search](#queries-and-search)
- [Diff, merge and time travel](#diff-merge-and-time-travel)
- [Change feed](#change-feed)
- [Caching](#caching)
- [Rate limits](#rate-limits)
- [Export and import](#export-and-import)
- [Maintenance operations](#maintenance-operations)
- [Limitations](#limitations)
- [Development](#development)
- [Releasing](#releasing)
- [Project links](#project-links)
- [License](#license)

## Install

```bash
pip install gitdb-py
pip install "gitdb-py[async]"  # with the asyncio client
```

These work once the first release is on
[PyPI](https://pypi.org/project/gitdb-py/). Until then, or to get unreleased
changes, install from this repository:

```bash
pip install "gitdb-py[async] @ git+https://github.com/charles2ke/GitDb.git"
```

From a local clone (editable, with the development extras):

```bash
pip install -e ".[dev]"
```

Requires Python 3.11+ and `requests`; the async client additionally needs `httpx`.

Writes need a token with **Contents: Read and write** on the data repository
(classic tokens: the `repo` scope); reads of a private repository need
**Contents: Read**. Public repositories can be read with no token at all — see
[`read_only`](#gitdbrepo-tokennone-options).

## Quickstart

```python
import os
from gitdb import GitDb

db = GitDb(repo="owner/name", token=os.environ["GITHUB_TOKEN"], branch="main", root="data")
users = db.collection("users")

user_id = users.insert({"name": "Ada", "email": "ada@example.com"})  # -> generated id
users.get(user_id)  # -> dict | None
users.update(user_id, {"email": "new@example.com"})  # partial merge
users.upsert("grace", {"name": "Grace Hopper"})
users.list(limit=100)  # -> list of ids
list(users.all())  # -> documents
users.find(lambda d: d["name"].startswith("A"))  # client-side filter
users.count()
users.delete(user_id)
```

Write many documents in a single commit:

```python
with db.batch(message="seed users") as b:
    b.put("users", "1", {"name": "Ada"})
    b.put("users", "2", {"name": "Grace"})
    b.delete("users", "3")
```

Or asynchronously:

```python
from gitdb import AsyncGitDb

async with AsyncGitDb(repo="owner/name", token=token, concurrency=8) as db:
    users = db.collection("users")
    await users.upsert("ada", {"name": "Ada"})
    async for user in users:
        print(user["name"])
```

A runnable script lives in [`examples/quickstart.py`](examples/quickstart.py).
For complete client applications (CLI, bulk import, indexed queries, snapshots,
async, and a small web service), see the [examples guide](examples/README.md).

## GitDb Server

**GitDb Server** puts a browser UI in front of a GitDb repository: sign in with
a repository and token, browse the collections ("tables") it contains, query
them, and create, edit and delete documents. It is published to GitHub Pages at
**<https://charles2ke.github.io/GitDB/>** and there is nothing to install: the
page is static and talks to the GitHub REST API from your browser. The token is
kept in memory for the tab only — it is never stored and never sent anywhere but
`api.github.com` — and a token is only needed for private repositories and for
editing.

The published page opens as a demo: the UI is connected to a demo server that
runs inside the page and serves a sample repository (users, products, feature
flags and blog posts, with secondary indexes), so you can browse, query and edit
without a repository or token; edits last until the page is reloaded. **Exit demo** — or
<https://charles2ke.github.io/GitDB/#sign-in> — opens the sign-in form for your
own repository. The source lives in [`site/`](site/); see
[`site/README.md`](site/README.md) for how it is deployed.

[`examples/server/`](examples/server/) ships the same UI as a small FastAPI
application, for running it locally against a repository:

```bash
pip install -r examples/server/requirements.txt
uvicorn examples.server.main:app --reload
```

Then open <http://127.0.0.1:8000> and sign in with the repository (`owner/name`),
a GitHub token with **Contents: Read** permission (**Read and write** to edit),
the branch to use (`main` by default) and the data root holding the collections (`data` by default).

![GitDb Server sign-in form](https://raw.githubusercontent.com/charles2ke/GitDb/main/docs/images/server-sign-in.png)

The sidebar lists every collection under the data root; the derived `_index` and
`_manifest` directories are hidden. Selecting one runs a query and renders the
documents as a table, with `_id`, `_rev` and `_updated_at` first. Long values are
clipped to keep the table readable and shown in full on hover.

![GitDb Server listing the documents of a collection](https://raw.githubusercontent.com/charles2ke/GitDb/main/docs/images/server-browse.png)

The query form filters by field value and caps how many documents come back
(500 at most). Indexed fields are served from the index, any other field falls
back to a client-side scan. While a query runs the button is disabled so a slow
scan cannot be started twice, and an empty result says so instead of leaving a
blank table.

![GitDb Server filtering a collection by field value](https://raw.githubusercontent.com/charles2ke/GitDb/main/docs/images/server-query.png)

**New document**, **Edit** and **Delete** open a dialog with the document as JSON
and a commit message. Each save is one commit that also updates the index and
manifest files. If somebody else changed the document since you opened it, the
save is refused instead of overwriting their version.

The repository, branch and data root are remembered in the browser's
`localStorage` and prefilled on the next visit; **the token never is**. After
signing in, focus moves to the query form, and status messages are announced to
screen readers.

The UI is responsive. On a phone the sidebar becomes a row of table chips above
the query form, the form fields stack full width with touch-sized controls, and
the results table scrolls sideways instead of squeezing the page.

<p>
  <img width="240" alt="Sign-in form on a phone" src="https://raw.githubusercontent.com/charles2ke/GitDb/main/docs/images/mobile-sign-in.png" />
  <img width="240" alt="Browsing a collection on a phone" src="https://raw.githubusercontent.com/charles2ke/GitDb/main/docs/images/mobile-browse.png" />
  <img width="240" alt="Filtering a collection on a phone" src="https://raw.githubusercontent.com/charles2ke/GitDb/main/docs/images/mobile-query.png" />
</p>

The token is exchanged for an opaque, `HttpOnly` session cookie and only ever
lives in the server process memory: sessions are per process and are dropped on
sign-out or restart. Run it locally next to the browser that uses it rather than
exposing it to a network. Besides the UI it exposes `POST /api/login`,
`GET /api/collections`, `POST /api/query`, `POST /api/logout` and endpoints for
editing; see the [server README](examples/server/README.md) for the payloads. The
hosted build has no backend and therefore no HTTP API: it works directly against
the GitHub REST API.

## Storage layout

Documents are JSON files:

```
{root}/{collection}/{id}.json        # data/users/01HZY6C1MRK1P2Q0F4X8ZC5V9T.json
```

With sharding enabled (`shard_depth=2, shard_width=2`) the leading characters of
the id become directories, which keeps individual directories small:

```
data/users/01/HZ/01HZY6C1MRK1P2Q0F4X8ZC5V9T.json
```

Optional [indexes and manifests](#indexes-and-manifests) live alongside the
collections and are written in the same commit as the documents they describe:

```
{root}/_index/{collection}/{field}.json    # {"values": {"ada@example.com": ["ada"]}, ...}
{root}/_manifest/{collection}.json         # {"count": N, "ids": [...], "documents": {...}}
```

Every document carries metadata written by GitDb:

| Field | Meaning |
| --- | --- |
| `_id` | Document id (also encoded in the file name) |
| `_created_at` | RFC 3339 UTC timestamp of the first write |
| `_updated_at` | RFC 3339 UTC timestamp of the latest write |
| `_rev` | Monotonic revision counter, starting at `1` |

Ids are generated as 26-character, ULID-style values: 10 characters of
millisecond timestamp plus 16 characters of randomness, so ids sort by creation
time. User-supplied ids are validated against `[A-Za-z0-9._-]` (must start
alphanumeric, max 128 characters) and path traversal (`..`, `/`, `\`) is
rejected.

## API reference

### `GitDb(repo, token=None, **options)`

| Option | Default | Description |
| --- | --- | --- |
| `repo` | – | `"owner/name"` of the backing repository |
| `token` | `None` | Personal access token with `contents:write` (optional in read-only mode) |
| `branch` | `"main"` | Branch used for reads and writes |
| `root` | `"data"` | Directory holding the collections (`""` for repository root) |
| `api_url` | `https://api.github.com` | Set to `https://ghe.example.com/api/v3` for GitHub Enterprise |
| `raw_url` | `https://raw.githubusercontent.com` | Base url used in read-only mode |
| `session` | `None` | Injectable `requests.Session` (custom transport, proxies, auth) |
| `auth` | `None` | Any `requests` auth object, e.g. for GitHub App flows |
| `max_retries` | `3` | Retries for rate limits and 5xx responses |
| `backoff_factor` | `0.5` | Base seconds for exponential backoff with jitter |
| `timeout` | `30.0` | Per-request timeout in seconds |
| `shard_depth` | `0` | Number of id-prefix directory levels (`0` disables sharding) |
| `shard_width` | `2` | Characters per shard level |
| `conflict_retries` | `2` | Automatic retries after a sha conflict |
| `batch_retries` | `2` | Retries after a batch ref update loses a race |
| `cache` | `True` | `True`/`False`, or any [`Cache`](#caching) implementation |
| `concurrency` | `1` | Bounded thread pool used by `all()`, `find()` and `count()` |
| `indexes` | `None` | `{"users": ["email"]}` — [secondary indexes](#indexes-and-manifests) |
| `manifests` | `None` | `["users"]` or `{"users": ["name"]}` — per-collection manifests |
| `schemas` | `None` | `{"users": {...}}` — [schemas](#schemas) checked before every write |
| `use_graphql` | `False` | Fetch documents in bulk through the GraphQL API |
| `graphql_batch_size` | `50` | Aliased lookups per GraphQL request |
| `contents_max_bytes` | `900_000` | Above this, writes/reads route through the Git Data blob API |
| `pace_requests` | `True` | Self-throttle from `X-RateLimit-Remaining`/`Reset` |
| `read_only` | `False` | Fetch documents from `raw.githubusercontent.com` without a token |
| `ref` | `None` | Read a fixed commit sha or tag (implies `read_only=True`) |
| `pin_ref` | `True` | Resolve the branch to a commit sha for immutable raw reads |
| `committer` / `author` | `None` | `{"name": ..., "email": ...}` used for the commits |

Methods:

- `db.collection(name)` → `Collection`
- `db.collections()` → sorted collection names stored under `root`
- `db.batch(message=...)` → `Batch` (context manager)
- `db.writer(max_operations=100, max_seconds=5.0)` → `Writer` coalescing writes
- `db.transaction(message=..., merge=False)` → `Transaction` over a temporary work branch
- `db.at(commit_sha)` / `db.snapshot()` → read-only view pinned to a commit
- `db.as_of(when)` → read-only view at a time or a revision such as `main~3`
- `db.on_branch(branch)` → view of another branch
- `db.diff(base, head="HEAD", collections=None)` → `Diff` between two revisions
- `db.merge(source, message=None, resolve=None, dry_run=False)` → merge a branch into this one
- `db.watch(since=None, collections=None, interval=10, timeout=None)` → iterator of `Diff`
- `db.resolve_ref(refresh=False)` → commit sha the client currently reads from
- `db.history(collection, id, limit=30)` → commit history for one document
- `db.revert(commit_sha, message=None)` → forward commit undoing another commit
- `db.reindex(collection)` → rebuild index and manifest files
- `db.export_excel(destination, collections=None)` → `.xlsx` workbook, one sheet per collection
- `db.compact(confirm=True)` → squash history into a single commit (**destructive**)
- `db.rate_limit(resource="core")` → current `RateLimit` without spending quota
- `db.invalidate(path=None)` → drop cached shas/ETags (all, or a single path)
- `db.close()` / `with GitDb(...) as db:` → close the underlying session

### `Collection`

| Method | Description |
| --- | --- |
| `insert(document, id=None, message=None)` | Create a document, return its id. Raises `ConflictError` if the id exists |
| `get(id)` | Return the document or `None` |
| `exists(id)` | `True` when the document exists |
| `update(id, patch, message=None)` | Shallow-merge `patch`, return the new document |
| `replace(id, document, message=None)` | Overwrite the document wholesale |
| `upsert(id, document, message=None)` | Update when present, otherwise insert |
| `delete(id, message=None)` | Delete, raising `NotFoundError` when missing |
| `list(limit=None, after=None)` | Sorted ids in the collection |
| `all(limit=None, after=None)` | Documents, fetched in bulk and in parallel |
| `find(predicate, limit=None)` | Client-side filter over `all()` |
| `find_by(field, value, limit=None)` | Index-backed lookup (1–2 requests when indexed) |
| `find_range(field, gt=None, gte=None, lt=None, lte=None, limit=None)` | Documents whose value lies in a range, ordered by value (index-backed when indexed) |
| `find_prefix(field, prefix, limit=None)` | Documents whose string value starts with `prefix`, ordered by value (index-backed when indexed) |
| `query()` | Build a [query](#queries-and-search) with sorting, projection and aggregation |
| `search(text, fields=None, limit=None)` | Documents containing every word of `text`, best match first |
| `diff(base, head="HEAD")` | What changed in this collection between two revisions |
| `watch(since=None, interval=10, timeout=None)` | [Change feed](#change-feed) for this collection |
| `page(limit=100, after=None)` | One `Page(documents, cursor)`; `cursor is None` at the end |
| `pages(size=100)` | Iterator over pages |
| `count()` / `len(collection)` | Number of documents |
| `history(id, limit=30)` | Commit history for one document |
| `restore(id, commit_sha)` | Restore an earlier version as a new commit |
| `reindex()` | Rebuild this collection's index/manifest files |
| `export_excel(destination, columns=None, limit=None, sheet_name=None)` | Write the collection to an `.xlsx` workbook |
| `export_csv(destination, columns=None, limit=None)` | Write the collection to a CSV file (sync client only) |
| `export_json(destination, limit=None)` | Write the collection to a JSON array (sync client only) |
| `import_records(records, id_field="_id", chunk_size=100, dry_run=False)` | Import mappings from another database, one commit per chunk |

`insert`, `get`, `update`, `replace`, `upsert` and `delete` accept extra
keyword arguments: `expected_rev=` for explicit compare-and-set on
`update`/`replace`/`delete`, and `fresh=True` on `get` to bypass caches.

### `Batch`

| Method | Description |
| --- | --- |
| `put(collection, id, document, base=None)` | Queue a create-or-replace; `base` [merges](#diff-merge-and-time-travel) concurrent edits |
| `insert(collection, document)` | Queue a document with a generated id, returns the id |
| `delete(collection, id)` | Queue a deletion |
| `expect(collection, id, rev=..., sha=...)` | Require a document version before committing |
| `commit()` | Flush as one commit, returns the commit sha (`None` when empty) |
| `operations` / `expectations` | Queued operation and precondition counts |

The context manager commits on a clean exit and discards the queue if the block
raises. Preconditions are checked against the base tree *before* any blob is
uploaded, and a lost ref-update race is retried up to `batch_retries` times
against the new head.

### `Writer` and `Transaction`

```python
with db.writer(max_operations=50, max_seconds=5.0) as w:  # coalesce into commits
    for record in records:
        w.put("users", record["id"], record)

with db.transaction(message="migrate") as tx:  # work branch + fast-forward
    tx.collection("users").upsert("ada", {"name": "Ada"})
    with tx.batch() as b:
        b.put("users", "grace", {"name": "Grace"})
```

`Writer` flushes every `max_operations` writes or `max_seconds` seconds (and
on exit).
`Transaction` applies several commits to a temporary branch and then advances
the target branch in a single ref update, rolling back by deleting the work
branch if the block raises.

### `AsyncGitDb`

```bash
pip install "gitdb-py[async]"
```

`AsyncGitDb`, `AsyncCollection`, `AsyncBatch`, `AsyncWriter` and
`AsyncTransaction` mirror the synchronous surface on top of
`httpx.AsyncClient` — same options, same method names, same errors, with
`await` in front and `async with` for the context managers:

```python
from gitdb import AsyncGitDb

async with AsyncGitDb(repo="owner/name", token=token, concurrency=8) as db:
    users = db.collection("users")
    await users.insert({"name": "Ada"})
    documents = await users.all()
    async for page in users.pages(size=100):
        ...
    async with db.batch(message="seed") as b:
        b.put("users", "grace", {"name": "Grace"})
    async with db.writer(max_operations=50) as w:
        await w.put("users", "alan", {"name": "Alan"})
    async with db.transaction(message="migrate") as tx:
        await tx.collection("users").upsert("ada", {"name": "Ada"})
```

`all()`, `find()` and `count()` fan out with `asyncio.gather`, bounded by
`concurrency`. An `AsyncWriter` can be shared between tasks: a write queued
while a flush is in flight waits for it and lands in the next commit.

### Errors

```
GitDbError
├── NotFoundError    document/path missing (404)
├── ConflictError    blob sha mismatch or duplicate insert (409/422)
│   └── MergeConflictError  same field changed on both sides; see .conflicts
├── RateLimitError   rate limit exhausted after retries (403/429)
├── AuthError        bad credentials, missing scope, or write in read-only mode (401/403)
└── ValidationError  invalid id, collection name, repo, request body (422) or schema violation
```

## Concurrency semantics

Single-document writes use optimistic concurrency: GitDb reads the blob `sha`
and sends it back on `PUT`/`DELETE`. If someone else committed in the meantime
GitHub rejects the write and GitDb raises `ConflictError`. `update`, `replace`,
`upsert` and `delete` automatically refetch the sha and retry up to
`conflict_retries` times (default `2`); set `conflict_retries=0` to surface
conflicts immediately.

`update`, `replace` and `delete` also take `expected_rev=`, which fails with
`ConflictError` unless the stored document is at that `_rev` — use it when a
blind overwrite would be wrong.

Batches are a single commit created through the Git Data API (blobs → tree →
commit → ref update), so all documents in a batch land atomically in one commit.
The ref update is not forced, so a concurrent push to the same branch cannot
silently overwrite history: GitDb rebuilds the tree on the new head and retries
up to `batch_retries` times, then raises `ConflictError`.

The precise guarantees are: **read-committed at branch head, atomic per commit,
no isolation levels.** Reads see whatever the branch (or pinned commit) contains
at the time of the request. Anything wider than one commit is not a transaction
— `db.transaction()` gets close by staging commits on a work branch and
fast-forwarding once, but the fast-forward itself is the only atomic step.

Undo is always a forward commit: `collection.restore(id, commit_sha)` brings an
old version back and `db.revert(commit_sha)` undoes a whole commit. Neither
rewrites history.

## Snapshots and pinned reads

```python
snap = db.snapshot()  # pin to the current branch head
old = db.at("abc123...")  # pin to a specific commit
```

Views are read-only, share the HTTP session, and keep their own cache. In
read-only mode GitDb resolves the branch to a commit sha once (`pin_ref=True`)
and reads `raw.githubusercontent.com/{repo}/{sha}/{path}`, which is immutable
and therefore safe to cache; pass `pin_ref=False` for the older
branch-name behaviour. Explicitly pinned views also use raw URLs for anonymous
public GitHub clients; clients configured with credentials, custom sessions or
clients, or an Enterprise API use the configured Contents API instead. A custom
raw URL also keeps explicitly pinned reads on the Contents API.
Use `get(id, fresh=True)` to read through the Contents API even on a pinned view.

## Indexes and manifests

```python
db = GitDb(
    repo="owner/name",
    token=token,
    indexes={"users": ["email", "age"]},
    manifests={"users": ["name"]},
)
users = db.collection("users")
users.find_by("email", "ada@example.com")
users.find_prefix("email", "ada@")  # strings starting with "ada@"
users.find_range("age", gte=18, lt=65, limit=10)  # the 10 youngest with 18 <= age < 65
```

Index files (`{root}/_index/{collection}/{field}.json`) map field values to ids
and are written **in the same commit** as the document, so they never disagree
with the data. Manifests (`{root}/_manifest/{collection}.json`) hold the id list
plus projected fields, making `list()` and `count()` a single request.

`find_range()` and `find_prefix()` use the same index files: they read the
index, keep the keys in range and fetch only the documents filed under them,
stopping early once a `limit` is met. Comparisons are typed — number bounds
match numbers (not booleans), string bounds and prefixes match strings,
compared by code point — and a list field matches when any element does.
Results are ordered by value, then id. On an unindexed field they read every
document, even with a `limit`.

Both are opt-in per collection because they cause write amplification: every
write to an indexed collection also rewrites the index. Use `reindex()` to
rebuild them after direct pushes or configuration changes.

## Schemas

```python
from gitdb import GitDb, ValidationError

db = GitDb(
    repo="owner/name",
    token=token,
    schemas={
        "users": {
            "type": "object",
            "required": ["name", "email"],
            "properties": {
                "name": {"type": "string", "minLength": 1},
                "email": {"type": "string", "pattern": "@"},
                "age": {"type": "integer", "minimum": 0},
            },
            "additionalProperties": False,
        }
    },
)
db.collection("users").insert({"name": "Ada"})  # ValidationError: email is required
```

A document that violates its schema raises `ValidationError` before anything is
uploaded, so one bad document in a batch leaves the whole batch unwritten. The
error lists every violation.

Schemas use a subset of JSON Schema: `type`, `required`, `properties`,
`additionalProperties`, `enum`, `const`, `minimum`, `maximum`,
`exclusiveMinimum`, `exclusiveMaximum`, `minLength`, `maxLength`, `pattern`,
`items`, `minItems`, `maxItems` and `uniqueItems`. Any other constraint is
rejected when the client is created rather than silently ignored. `_id`, `_rev`
and the timestamps are managed by GitDb and are not validated.

Schemas are settings of the client, not of the repository: a client created
without them, a direct push or the hosted GitDb Server page is not held to them.

## Queries and search

```python
users = db.collection("users")

rows = (
    users.query()
    .where("team", "==", "flight")
    .where("age", ">=", 18)
    .order_by("age", descending=True)
    .select("name", "age")
    .limit(10)
    .all()
)

users.query().group_by("team").order_by("n", descending=True).aggregate(
    n="count", oldest=("max", "age")
)  # -> [{"team": "flight", "n": 3, "oldest": 61}, ...]

users.search("grace hopper", fields=["name", "bio"], limit=5)
```

| Method | Description |
| --- | --- |
| `where(field, op, value)` / `where(predicate)` | Keep matching documents; repeated calls are combined with "and". Operators: `==`, `!=`, `<`, `<=`, `>`, `>=`, `in`, `prefix`, `contains` |
| `order_by(field, descending=False)` | Sort; later calls break ties, then the id. Missing values come last |
| `limit(n)` / `offset(n)` | Page through the rows |
| `select(*fields)` | Return only these fields, plus `_id` |
| `all()` / `first()` / `count()` | Run the query |
| `group_by(*fields)` / `aggregate(name=("sum", field))` | One row per group with `count`, `sum`, `avg`, `min` or `max` |

Queries address top-level fields and run in the client. An index narrows down
which documents are fetched, and a manifest that projects every field a query
uses answers it without reading any document; otherwise the collection is
scanned. The result is the same either way.

`search()` returns the documents containing every word of the text, ignoring
case, with the most frequent matches first. There is no text index: it reads the
whole collection unless a manifest projects every one of `fields`.

## Diff, merge and time travel

```python
diff = db.diff("main~5", "main", collections=["users"])
for change in diff.changes:
    print(change.kind, change.collection, change.id)  # "added", "removed" or "changed"
    for field in change.fields:
        print(field.path, field.before, field.after)

db.as_of("2026-12-01").collection("users").get("ada")  # the branch as it was then
db.as_of("main~3")  # or a branch, tag, sha, or "HEAD~N"
```

A string starting with `YYYY-MM-DD` is a time (UTC unless it carries an offset);
anything else is a revision. A time selects the last commit up to it on the
branch's first-parent history, so commits a later merge brought in do not count.
The view `as_of()` returns is read-only.

`merge()` brings another branch into this one, for the review-then-merge
workflow:

```python
from gitdb import MergeConflictError

try:
    result = db.merge("proposal", message="Merge the proposal")
except MergeConflictError as error:
    for clash in error.conflicts:
        print(clash.collection, clash.id, clash.field, clash.base, clash.ours, clash.theirs)
```

Edits to different fields of the same document are combined, nested objects
included; lists count as one value. If both sides changed the same field to
different values, `MergeConflictError` reports the base, ours and theirs values
and **nothing is written**. Pass `resolve="ours"`, `resolve="theirs"` or a
function that returns the value to keep to settle clashes, and `dry_run=True` to
only see what would happen. Index and manifest files are recomputed for the
merged data, for the indexes and manifests found in the repository.

For non-document file conflicts, a resolver function receives blob SHAs. If both
sides have the same SHA but different modes, returning that SHA selects ours;
use `resolve="theirs"` to select the incoming file and its mode.

The same merge is available for concurrent writes:

```python
original = users.get("ada")
with db.batch() as b:  # keeps edits others made to other fields meanwhile
    b.put("users", "ada", {**original, "team": "ground"}, base=original)

with db.transaction(merge=True) as tx:  # merges if the branch moved meanwhile
    tx.collection("users").update("ada", {"team": "ground"})
```

If a merging transaction hits a conflict, its work branch is kept so the staged
commits are not lost.

## Change feed

```python
for diff in db.watch(collections=["users"], since=last_seen, interval=30):
    for change in diff.changes:
        cache.pop((change.collection, change.id), None)
    last_seen = diff.head  # store it to resume after a restart
```

`watch()` polls the branch head and yields a `Diff` when it has moved. Commits
made between two polls arrive as one diff, and no change is delivered twice
within a feed. Polls are conditional requests, which GitHub does not charge when
nothing changed, and they follow the same pacing as every other request.
`timeout=` ends the feed after that many seconds, and `timeout=0` polls once,
which suits a cron job or a webhook handler. GitDb does not receive webhooks
itself.

## Caching

GitDb caches the decoded body of every path it reads, together with whatever
validators that read produced: Contents API reads store both the blob sha and
the HTTP ETag, while public `read_only` reads from `raw.githubusercontent.com`
store the ETag only (no blob sha is returned), and bulk blob or GraphQL reads
store the sha without an ETag. When a cached ETag is available the next read is
sent with `If-None-Match`, so unchanged documents come back as `304 Not
Modified` — which GitHub does not charge against the rate limit — and the cached
body is reused. Writes update the cache with the sha returned by GitHub, and
`db.invalidate(path=None)` drops it again.

`cache=True` (the default) uses the in-process `MemoryCache`; `cache=False`
disables caching (`NullCache`). Pass an instance of a subclass of the abstract
`Cache` class (implementing `get`, `set`, `delete` and `clear`) to keep
validators in a disk or Redis store and share them across processes — duck-typed
objects that are not `Cache` subclasses are rejected with `ValidationError`:

```python
from gitdb import GitDb, MemoryCache

db = GitDb(repo="owner/name", token=token, cache=MemoryCache())
db.invalidate("data/users/ada.json")  # or db.invalidate() for everything
```

Snapshots and pinned views keep their own cache; reads pinned to a commit sha
are immutable and therefore always safe to cache.

## Rate limits

Authenticated requests get 5,000 requests/hour on github.com. GitDb inspects
`X-RateLimit-Remaining`, `X-RateLimit-Reset` and `Retry-After`, sleeps for the
indicated duration (or exponential backoff with full jitter), and retries up to
`max_retries` times before raising `RateLimitError`. Transient 5xx responses are
retried with the same policy.

With `pace_requests=True` (the default) the client also throttles *before*
sending, spreading the remaining quota over the time left until reset, and
`db.rate_limit()` reports the current budget without spending any of it.
`RateLimitError` carries `.remaining`, `.reset` and `.reset_at`.

To keep request counts low:

- Prefer `db.batch(...)` over many single writes — one commit instead of one per
  document — or `db.writer(...)` to coalesce a stream of writes automatically.
- Keep the cache enabled: GitDb stores ETags next to blob shas and revalidates
  with `If-None-Match`; GitHub does not charge 304 responses against the quota.
  Pass any `Cache` implementation (disk, Redis, …) to share it across processes.
- `list()` asks for the collection subtree only, and `all()` reads the document
  bodies straight from the Git blob shas returned by that listing. Raise
  `concurrency` to fan those reads out, or set `use_graphql=True` to collapse
  them into a handful of GraphQL requests.
- Index a collection and use `find_by()`, `find_range()` or `find_prefix()`
  instead of scanning with `find()`.
- For higher quotas, authenticate as a GitHub App installation:

  ```python
  from gitdb import GitDb, InstallationTokenAuth

  db = GitDb(repo="owner/name", auth=InstallationTokenAuth(fetch_token))
  ```

  `fetch_token` returns a token or a `(token, expires_at)` pair and is called
  again shortly before expiry. Minting is left to you, so GitDb needs no JWT
  dependency.

## Export and import

Both directions are built on the standard library, so nothing extra is
installed. `export_excel` writes a real `.xlsx` workbook (one worksheet per
collection when called on the database); values that are not scalars are stored
as JSON text because a cell holds a single value.

```python
db.collection("users").export_excel("users.xlsx")
db.export_excel("all.xlsx", collections=["users", "notes"])
```

`gitdb.sources` reads records out of other databases and normalises the values
JSON cannot represent (dates, decimals, `UUID`, binary columns, MongoDB
`ObjectId`). Nothing imports a driver: you pass an already connected object, so
any PEP 249 driver or MongoDB-style client works.

```python
import sqlite3
from gitdb import from_sql, from_mongo

users = db.collection("users")

# Relational: sqlite3, psycopg, MySQL connectors, ...
users.import_records(from_sql(sqlite3.connect("app.db"), "SELECT * FROM users"))

# Non-relational: any collection exposing find()
users.import_records(from_mongo(mongo_client.app.users), id_field="_id")
```

A record's `id_field` (default `_id`) becomes the document id; records without
one get a generated id. Documents are written `chunk_size` at a time, so an
import costs one commit per chunk rather than one per document, and
`dry_run=True` validates the input without writing. See
[`examples/excel_sql.py`](examples/excel_sql.py).

| Function | Description |
| --- | --- |
| `from_sql(connection, query, parameters=None)` | Run a query on a PEP 249 connection, yield documents |
| `from_dbapi(cursor, fetch_size=500)` | Walk an executed cursor in chunks |
| `from_mongo(collection, filter=None, projection=None, limit=None)` | Read a MongoDB-style collection |
| `from_records(records)` | Normalise any iterable of mappings |
| `write_xlsx(destination, documents, columns=None)` | Write documents to a one-sheet workbook |

CSV and JSON work in both directions. CSV has no types, so give `convert`
functions for the columns that are not text:

```python
import json
from gitdb import from_csv, from_json

users.export_csv("users.csv")
users.export_json("users.json")

users.import_records(from_csv("users.csv", convert={"age": int, "tags": json.loads}))
users.import_records(from_json("users.json"))  # a JSON array or JSON Lines
```

In a CSV file, values that are not strings are written as JSON text, and empty
cells are left out on import. Rows with a different number of cells than the
header are rejected. Text is exported unchanged, so a value starting with `=`
can run as a formula when the file is opened in a spreadsheet: check exports of
data you do not trust.

## Maintenance operations

- `db.reindex(collection)` rebuilds index and manifest files after direct pushes.
- `db.compact(confirm=True)` replaces the branch with a single commit carrying
  the current tree. It **discards history** and force-updates the ref; use it
  only when history growth, rather than content size, is the problem.

## Limitations

These are properties of Git and GitHub, not of the client, so they can be
mitigated but not removed:

- **No true multi-commit ACID.** One commit is atomic and reads are
  read-committed at the branch head, but there are no isolation levels.
  `db.transaction()` stages work on a branch and fast-forwards once, which is
  the closest achievable analogue; `restore()`/`revert()` undo by committing
  forward rather than rewriting history.
- **API rate limits.** 5,000 requests/hour for a personal token caps throughput.
  ETag revalidation, caching, bulk blob reads, batching and proactive pacing all
  push against it, and GitHub App installation tokens raise the ceiling, but the
  ceiling exists.
- **Repository size.** Every write adds a commit, so a write-heavy repository
  grows steadily; GitHub recommends staying below 1 GB. Keep data on a dedicated
  branch or repository separate from code, enable `shard_depth` for large
  collections, split very large datasets across repositories, and use
  `db.compact()` when history is the problem.
- **Single-branch write serialization.** A branch ref is inherently serialized,
  so concurrent writers to the same branch contend. `db.writer()` coalescing and
  `batch_retries` absorb bursts; genuine write scaling means sharding across
  branches or repositories and merging.
- **Queries run client-side.** GitDb is not a query engine: `find()` evaluates a
  Python predicate over the documents, and `query()` sorts and aggregates in
  memory. Secondary indexes make equality, range and prefix lookups cheap and
  manifests can answer whole queries, but anything they do not cover reads the
  whole collection, `search()` has no text index, and there are no joins.

## Development

```bash
pip install -e ".[dev]"
ruff check . && ruff format --check .
mypy
pytest -q
```

Tests mock every HTTP call with `responses` (and `respx` for the async client);
the suite never touches the network.

## Releasing

Publishing a GitHub release runs
[`publish.yml`](.github/workflows/publish.yml), which tests and builds the
package and uploads it to PyPI. It uses
[trusted publishing](https://docs.pypi.org/trusted-publishers/), which needs
setting up once: on PyPI, add a (pending) publisher for project `gitdb-py` with
owner `charles2ke`, repository `GitDB`, workflow `publish.yml` and environment
`pypi`.

For each release, update `version` in `pyproject.toml` and `CHANGELOG.md`, then
publish a release tagged `v<version>`. The workflow stops if the two differ.

## Project links

- [Examples guide](examples/README.md) — runnable CLI, import, index, snapshot,
  async and web-service samples
- [GitDb Server](site/README.md) — the hosted browser UI and its demo
  (<https://charles2ke.github.io/GitDB/>)
- [Changelog](CHANGELOG.md)
- [Security policy](SECURITY.md)

## License

Apache-2.0. See [LICENSE](LICENSE).
