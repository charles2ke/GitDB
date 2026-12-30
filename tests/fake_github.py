"""An in-memory GitHub, answering the REST calls GitDb makes with real semantics.

Merges, diffs and change feeds depend on how commits, trees and refs relate, which
canned responses cannot express. One instance backs both HTTP mocks, so the sync
and asyncio clients can run the same scenarios.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
from collections.abc import Mapping
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

from tests.conftest import API, RAW, REPO

Reply = tuple[int, dict[str, str], bytes]
Files = dict[str, str]  # path -> blob sha

START = "2026-01-{:02d}T00:00:00Z"


def _digest(value: Any) -> str:
    raw = value if isinstance(value, bytes) else json.dumps(value, sort_keys=True).encode()
    return hashlib.sha1(raw, usedforsecurity=False).hexdigest()


class FakeGitHub:
    def __init__(self) -> None:
        self.blobs: dict[str, bytes] = {}
        self.trees: dict[str, Files] = {}
        self.commits: dict[str, dict[str, Any]] = {}
        self.refs: dict[str, str] = {}
        self.calls: list[tuple[str, str]] = []
        #: Called with (method, path) before each request, to stage a race.
        self.before: Any = None
        self.refs["main"] = self._commit(self._tree({}), [], "init")

    # ------------------------------------------------------------ test helpers
    def commit(
        self, files: Mapping[str, Any], *, branch: str = "main", message: str = "edit"
    ) -> str:
        """Commit ``path -> document`` (None deletes) and return the sha."""
        head = self.refs[branch]
        tree = dict(self.trees[self.commits[head]["tree"]])
        for path, document in files.items():
            if document is None:
                tree.pop(path)
            else:
                body = document if isinstance(document, bytes) else json.dumps(document).encode()
                tree[path] = self._blob(body)
        self.refs[branch] = self._commit(self._tree(tree), [head], message)
        return self.refs[branch]

    def branch(self, name: str, source: str = "main") -> None:
        self.refs[name] = self.refs[source]

    def files(self, branch: str = "main") -> dict[str, Any]:
        tree = self.trees[self.commits[self.refs[branch]]["tree"]]
        return {path: json.loads(self.blobs[sha]) for path, sha in tree.items()}

    def writes(self) -> list[str]:
        return [f"{method} {path}" for method, path in self.calls if method != "GET"]

    def reads(self, part: str) -> list[str]:
        return [path for method, path in self.calls if method == "GET" and part in path]

    # ----------------------------------------------------------------- objects
    def _blob(self, body: bytes) -> str:
        sha = _digest(body)
        self.blobs[sha] = body
        return sha

    def _tree(self, files: Files) -> str:
        sha = _digest({"tree": files})
        self.trees[sha] = files
        return sha

    def _commit(self, tree: str, parents: list[str], message: str) -> str:
        date = START.format(len(self.commits) + 1)
        body = {"tree": tree, "parents": parents, "message": message, "date": date}
        sha = _digest(body)
        self.commits[sha] = body
        return sha

    def _level(self, tree_sha: str) -> dict[str, tuple[str, str]]:
        """Return ``name -> (type, sha)`` for one level of a tree."""
        nested: dict[str, Files] = {}
        level: dict[str, tuple[str, str]] = {}
        for path, sha in self.trees[tree_sha].items():
            name, _, rest = path.partition("/")
            if rest:
                nested.setdefault(name, {})[rest] = sha
            else:
                level[name] = ("blob", sha)
        for name, files in nested.items():
            level[name] = ("tree", self._tree(files))
        return level

    def _resolve(self, ref: str) -> str | None:
        return ref if ref in self.commits else self.refs.get(ref.removeprefix("heads/"))

    def _ancestors(self, sha: str) -> list[str]:
        """Return a commit and everything it descends from, newest first."""
        seen, queue = {sha}, [sha]
        while queue:
            for parent in self.commits[queue.pop()]["parents"]:
                if parent not in seen:
                    seen.add(parent)
                    queue.append(parent)
        order = list(self.commits)
        return sorted(seen, key=order.index, reverse=True)

    def _subtree(self, tree_sha: str, path: str) -> str | None:
        for name in filter(None, path.split("/")):
            kind, sha = self._level(tree_sha).get(name, ("", ""))
            if kind != "tree":
                return None
            tree_sha = sha
        return tree_sha

    # ---------------------------------------------------------------- requests
    def handle(self, method: str, url: str, headers: Mapping[str, str], body: Any) -> Reply:
        parts = urlsplit(url)
        path = unquote(parts.path)
        self.calls.append((method, path))
        if self.before is not None:
            self.before(method, path)
        query = {key: values[0] for key, values in parse_qs(parts.query).items()}
        payload = json.loads(body) if body else {}
        if url.startswith(RAW):
            ref, _, name = path.removeprefix(f"/{REPO}/").partition("/")
            return self._contents_get(name, {"ref": ref}, {"accept": "raw"})
        assert url.startswith(API), url
        route = path.removeprefix(f"/repos/{REPO}/")
        for pattern, name in self._ROUTES:
            match = re.fullmatch(pattern, f"{method} {route}")
            if match:
                lowered = {key.lower(): value for key, value in headers.items()}
                reply: Reply = getattr(self, name)(
                    *match.groups(), *({"GET": (query, lowered)}.get(method, (payload,)))
                )
                return reply
        raise AssertionError(f"unexpected request: {method} {url}")

    _ROUTES = (
        (r"GET contents/?(.*)", "_contents_get"),
        (r"PUT contents/(.+)", "_contents_put"),
        (r"DELETE contents/(.+)", "_contents_delete"),
        (r"GET git/ref/heads/(.+)", "_ref_get"),
        (r"POST git/refs", "_ref_create"),
        (r"PATCH git/refs/heads/(.+)", "_ref_update"),
        (r"DELETE git/refs/heads/(.+)", "_ref_delete"),
        (r"GET git/blobs/(.+)", "_blob_get"),
        (r"POST git/blobs", "_blob_create"),
        (r"GET git/trees/(.+)", "_tree_get"),
        (r"POST git/trees", "_tree_create"),
        (r"GET git/commits/(.+)", "_commit_get"),
        (r"POST git/commits", "_commit_create"),
        (r"GET commits", "_commit_list"),
        (r"GET commits/(.+)", "_commit_resolve"),
        (r"GET compare/(.+)\.\.\.(.+)", "_compare"),
    )

    @staticmethod
    def _json(value: Any, status: int = 200, headers: Any = None) -> Reply:
        return status, dict(headers or {}), json.dumps(value).encode()

    def _missing(self) -> Reply:
        return self._json({"message": "Not Found"}, 404)

    def _contents_get(self, path: str, query: Any, headers: Any) -> Reply:
        commit = self._resolve(query.get("ref", "main"))
        if commit is None:
            return self._missing()
        tree = self.commits[commit]["tree"]
        sha = self.trees[tree].get(path)
        if sha is None:
            found = self._subtree(tree, path)
            if found is None:
                return self._missing()
            kinds = {"tree": "dir", "blob": "file"}
            return self._json(
                [
                    {
                        "name": name,
                        "path": f"{path}/{name}".strip("/"),
                        "type": kinds[kind],
                        "sha": sha,
                    }
                    for name, (kind, sha) in self._level(found).items()
                ]
            )
        etag = {"ETag": f'"{sha}"'}
        if headers.get("if-none-match") == etag["ETag"]:
            return 304, etag, b""
        if "raw" in headers.get("accept", ""):
            return 200, etag, self.blobs[sha]
        content = base64.b64encode(self.blobs[sha]).decode()
        return self._json(
            {"path": path, "sha": sha, "type": "file", "encoding": "base64", "content": content},
            headers=etag,
        )

    def _put(self, path: str, payload: Any, body: bytes | None) -> Reply:
        branch = payload.get("branch", "main")
        tree = dict(self.trees[self.commits[self.refs[branch]]["tree"]])
        if tree.get(path) != payload.get("sha"):
            return self._json({"message": f"{path} does not match"}, 409)
        if body is None:
            del tree[path]
        else:
            tree[path] = self._blob(body)
        commit = self._commit(self._tree(tree), [self.refs[branch]], payload["message"])
        self.refs[branch] = commit
        return self._json({"content": {"sha": tree.get(path)}, "commit": {"sha": commit}})

    def _contents_put(self, path: str, payload: Any) -> Reply:
        return self._put(path, payload, base64.b64decode(payload["content"]))

    def _contents_delete(self, path: str, payload: Any) -> Reply:
        return self._put(path, payload, None)

    def _ref_get(self, branch: str, _query: Any, headers: Any) -> Reply:
        if branch not in self.refs:
            return self._missing()
        etag = {"ETag": f'"{self.refs[branch]}"'}
        if headers.get("if-none-match") == etag["ETag"]:
            return 304, etag, b""
        return self._json({"object": {"sha": self.refs[branch]}}, headers=etag)

    def _ref_create(self, payload: Any) -> Reply:
        self.refs[payload["ref"].removeprefix("refs/heads/")] = payload["sha"]
        return self._json({"object": {"sha": payload["sha"]}}, 201)

    def _ref_update(self, branch: str, payload: Any) -> Reply:
        if not payload.get("force") and self.refs[branch] not in self._ancestors(payload["sha"]):
            return self._json({"message": "Update is not a fast forward"}, 422)
        self.refs[branch] = payload["sha"]
        return self._json({"object": {"sha": payload["sha"]}})

    def _ref_delete(self, branch: str, _payload: Any) -> Reply:
        del self.refs[branch]
        return 204, {}, b""

    def _blob_get(self, sha: str, _query: Any, headers: Any) -> Reply:
        if sha not in self.blobs:
            return self._missing()
        if "raw" in headers.get("accept", ""):
            return 200, {}, self.blobs[sha]
        content = base64.b64encode(self.blobs[sha]).decode()
        return self._json({"sha": sha, "encoding": "base64", "content": content})

    def _blob_create(self, payload: Any) -> Reply:
        content = payload["content"]
        raw = base64.b64decode(content) if payload["encoding"] == "base64" else content.encode()
        return self._json({"sha": self._blob(raw)}, 201)

    def _tree_get(self, expression: str, query: Any, _headers: Any) -> Reply:
        ref, _, path = expression.partition(":")
        commit = self._resolve(ref)
        root = self.commits[commit]["tree"] if commit else ref
        sha = self._subtree(root, path) if root in self.trees else None
        if sha is None:
            return self._missing()
        if "recursive" in query:
            entries = {name: ("blob", blob) for name, blob in self.trees[sha].items()}
        else:
            entries = self._level(sha)
        modes = {"tree": "040000", "blob": "100644"}
        tree = [
            {"path": name, "type": kind, "mode": modes[kind], "sha": entry}
            for name, (kind, entry) in sorted(entries.items())
        ]
        return self._json({"sha": sha, "truncated": False, "tree": tree})

    def _tree_create(self, payload: Any) -> Reply:
        files = dict(self.trees[payload["base_tree"]]) if "base_tree" in payload else {}
        for entry in payload["tree"]:
            if "content" in entry:
                files[entry["path"]] = self._blob(entry["content"].encode())
            elif entry["sha"] is None:
                files.pop(entry["path"], None)
            else:
                assert entry["sha"] in self.blobs, entry
                files[entry["path"]] = entry["sha"]
        return self._json({"sha": self._tree(files)}, 201)

    def _commit_get(self, sha: str, _query: Any, _headers: Any) -> Reply:
        if sha not in self.commits:
            return self._missing()
        commit = self.commits[sha]
        parents = [{"sha": parent} for parent in commit["parents"]]
        return self._json({"sha": sha, "tree": {"sha": commit["tree"]}, "parents": parents})

    def _commit_create(self, payload: Any) -> Reply:
        sha = self._commit(payload["tree"], payload["parents"], payload["message"])
        return self._json({"sha": sha}, 201)

    def _commit_list(self, query: Any, _headers: Any) -> Reply:
        commit = self._resolve(query["sha"])
        if commit is None:
            return self._missing()
        until = query.get("until", "9")
        found = [sha for sha in self._ancestors(commit) if self.commits[sha]["date"] <= until]
        return self._json(
            [
                {
                    "sha": sha,
                    "commit": {"committer": {"date": self.commits[sha]["date"]}},
                    "parents": [{"sha": parent} for parent in self.commits[sha]["parents"]],
                }
                for sha in found[: int(query.get("per_page", 30))]
            ]
        )

    def _commit_resolve(self, ref: str, _query: Any, headers: Any) -> Reply:
        commit = self._resolve(ref)
        if commit is None:
            return self._json({"message": f"No commit found for SHA: {ref}"}, 422)
        assert headers["accept"] == "application/vnd.github.sha"
        return 200, {}, commit.encode()

    def _compare(self, base: str, head: str, _query: Any, _headers: Any) -> Reply:
        ours, theirs = self._ancestors(base), self._ancestors(head)
        merge_base = next(sha for sha in ours if sha in theirs)
        status = {(True, True): "identical", (True, False): "ahead", (False, True): "behind"}.get(
            (merge_base == base, merge_base == head), "diverged"
        )
        return self._json({"status": status, "merge_base_commit": {"sha": merge_base}})
