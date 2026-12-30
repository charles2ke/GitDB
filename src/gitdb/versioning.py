"""Diffs, branch merges, time travel and the change feed.

Everything here is written once for both clients: each operation is a generator
that yields the client call it needs and is sent back the result. The sync client
runs it with :func:`drive`, where a call has already finished by the time it is
yielded; the asyncio client uses :func:`adrive`, which awaits it first.
"""

from __future__ import annotations

import re
import time
from collections.abc import Generator, Iterable, Mapping
from datetime import UTC, datetime
from typing import Any, NamedTuple, TypeVar
from urllib.parse import quote

from .derived import (
    apply_index,
    apply_manifest,
    manifest_fields,
)
from .diff import (
    MISSING,
    Diff,
    DocumentChange,
    MergeConflict,
    MergeResult,
    Resolver,
    diff_documents,
    merge_documents,
    resolve_conflict,
    same_content,
)
from .documents import BLOB_MODE, Document, with_metadata
from .errors import ConflictError, GitDbError, MergeConflictError, NotFoundError, ValidationError
from .ids import validate_name

T = TypeVar("T")

#: A generator yielding client calls and returning ``T``.
Steps = Generator[Any, Any, T]

_COMMIT_SHA = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
_RELATIVE = re.compile(r"(?P<ref>[^~^]*)(?P<steps>(?:~[0-9]*|\^)*)")
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}(?:[T ].*)?")
_BAD_REF = re.compile(r"\.\.|[\x00-\x20\x7f:?*\[\\]|^/|/$|//")


def drive(steps: Steps[T]) -> T:
    """Run ``steps`` for the sync client."""
    try:
        value = next(steps)
        while True:
            value = steps.send(value)
    except StopIteration as stop:
        result: T = stop.value
        return result


async def adrive(steps: Steps[T]) -> T:
    """Run ``steps`` for the asyncio client."""
    try:
        call = next(steps)
        while True:
            try:
                value = await call
            except Exception as exc:
                call = steps.throw(exc)
            else:
                call = steps.send(value)
    except StopIteration as stop:
        result: T = stop.value
        return result
    finally:
        steps.close()


# -------------------------------------------------------------------- revisions
def resolve_revision(db: Any, revision: str) -> Steps[str]:
    """Return the commit sha of a branch, tag, sha, ``HEAD`` or ``<any of those>~N``."""
    match = _RELATIVE.fullmatch(revision) if isinstance(revision, str) else None
    if match is None or _BAD_REF.search(match["ref"]):
        raise ValidationError(f"invalid revision: {revision!r}")
    ref = match["ref"]
    if ref in ("", "HEAD"):
        ref = db.ref
    if ref is None:
        sha = yield db.resolve_ref(refresh=True)
    elif _COMMIT_SHA.fullmatch(ref):
        sha = ref
    else:
        response = yield db.client.request(
            "GET",
            f"/repos/{db.repo}/commits/{quote(ref)}",
            headers={"Accept": "application/vnd.github.sha"},
        )
        sha = response.text.strip()
        if _COMMIT_SHA.fullmatch(sha) is None:
            raise GitDbError(f"GitHub did not resolve {ref!r} to a commit")
    for step in re.findall(r"~[0-9]*|\^", match["steps"]):
        for _ in range(int(step[1:] or 1)):
            commit = yield db.client.get_json(f"/repos/{db.repo}/git/commits/{sha}")
            if not commit.get("parents"):
                raise NotFoundError(f"{revision!r} goes back further than the history")
            sha = str(commit["parents"][0]["sha"])
    return str(sha)


def resolve_time(db: Any, when: datetime | str) -> Steps[str]:
    """Return the last first-parent commit made at or before ``when``.

    ``when`` is UTC unless it says otherwise.
    """
    try:
        moment = when if isinstance(when, datetime) else datetime.fromisoformat(when)
    except ValueError as exc:
        raise ValidationError(f"invalid timestamp: {when!r}") from exc
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    until = moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    # GitHub lists every reachable commit, including those a later merge brought
    # in, so follow first parents to see only what the ref itself pointed at.
    cursor = str(db.read_ref)
    listed: dict[str, Any] = {}
    while True:
        if cursor not in listed:
            page = yield db.client.get_json(
                f"/repos/{db.repo}/commits", params={"sha": cursor, "per_page": 100}
            )
            listed.update((str(commit["sha"]), commit) for commit in page)
            if cursor not in listed:  # a branch or tag name: start at its tip
                cursor = str(page[0]["sha"])
        commit = listed[cursor]
        if commit["commit"]["committer"]["date"] <= until:
            return cursor
        if not commit["parents"]:
            raise NotFoundError(f"{db.read_ref} has no commit at or before {until}")
        cursor = str(commit["parents"][0]["sha"])


def as_of(db: Any, when: datetime | str) -> Steps[Any]:
    if isinstance(when, datetime) or (isinstance(when, str) and _DATE.fullmatch(when)):
        sha = yield from resolve_time(db, when)
    else:
        sha = yield from resolve_revision(db, when)
    return db.at(sha)


# ------------------------------------------------------------------------ trees
class _File(NamedTuple):
    sha: str
    mode: str
    type: str

    @property
    def regular(self) -> bool:
        return self.type == "blob" and self.mode != "120000"


def _tree_of(db: Any, commit_sha: str) -> Steps[str]:
    commit = yield db.client.get_json(f"/repos/{db.repo}/git/commits/{commit_sha}")
    return str(commit["tree"]["sha"])


def _entries(db: Any, tree_sha: str) -> Steps[dict[str, _File]]:
    """List one level of a tree. Unlike a collection listing, any error is raised:
    a diff or merge must never mistake a failed read for deleted documents."""
    payload = yield db.client.get_json(f"/repos/{db.repo}/git/trees/{tree_sha}")
    if payload.get("truncated"):
        raise GitDbError(f"tree {tree_sha} is too large for GitHub to list completely")
    return _files(payload, "")


def _files(payload: Mapping[str, Any], prefix: str) -> dict[str, _File]:
    return {
        f"{prefix}{entry['path']}": _File(
            str(entry.get("sha")), str(entry.get("mode", BLOB_MODE)), str(entry.get("type"))
        )
        for entry in payload.get("tree", [])
    }


def _walk(db: Any, tree_sha: str, prefix: str = "") -> Steps[dict[str, _File]]:
    """Return every file below a tree, splitting listings GitHub truncates."""
    payload = yield db.client.get_json(
        f"/repos/{db.repo}/git/trees/{tree_sha}", params={"recursive": "1"}
    )
    if not payload.get("truncated"):
        return {
            path: entry for path, entry in _files(payload, prefix).items() if entry.type != "tree"
        }
    found: dict[str, _File] = {}
    for name, entry in (yield from _entries(db, tree_sha)).items():
        if entry.type == "tree":
            found.update((yield from _walk(db, entry.sha, f"{prefix}{name}/")))
        else:
            found[prefix + name] = entry
    return found


def _root_entries(db: Any, commit_sha: str) -> Steps[dict[str, _File]]:
    """Return the entries of the data directory at a commit (empty when absent)."""
    entries = yield from _entries(db, (yield from _tree_of(db, commit_sha)))
    for part in filter(None, db.root.split("/")):
        entry = entries.get(part)
        if entry is None or entry.type != "tree":
            return {}
        entries = yield from _entries(db, entry.sha)
    return entries


# ------------------------------------------------------------------------- diff
def diff(
    db: Any, base: str, head: str = "HEAD", collections: Iterable[str] | None = None
) -> Steps[Diff]:
    """Compare two commits, reading only the documents whose blobs differ."""
    if isinstance(collections, str):
        raise ValidationError("collections must be a list of names")
    names = None if collections is None else [validate_name(name) for name in collections]
    base_sha = yield from resolve_revision(db, base)
    head_sha = yield from resolve_revision(db, head)
    if base_sha == head_sha:
        return Diff(base_sha, head_sha, ())
    old_root = yield from _root_entries(db, base_sha)
    new_root = yield from _root_entries(db, head_sha)
    if names is None:
        names = [name for name in {*old_root, *new_root} if not name.startswith("_")]
    prefix = f"{db.root}/" if db.root else ""

    old: dict[str, _File] = {}
    new: dict[str, _File] = {}
    for name in names:
        before, after = old_root.get(name), new_root.get(name)
        if before == after:
            continue
        for entry, files in ((before, old), (after, new)):
            if entry is not None and entry.type == "tree":
                files.update((yield from _walk(db, entry.sha, f"{prefix}{name}/")))

    located: list[tuple[tuple[str, str], str]] = []
    for path in {*old, *new}:
        where = db.paths.locate(path)
        if where is not None and _sha_of(old, path) != _sha_of(new, path):
            located.append((where, path))
    located.sort()
    paths = [path for _, path in located]
    was = yield db._read_blobs({path: old[path].sha for path in paths if path in old})
    now = yield db._read_blobs({path: new[path].sha for path in paths if path in new})

    changes = []
    for (collection, doc_id), path in located:
        before_doc, after_doc = was.get(path), now.get(path)
        if before_doc is None:
            change = DocumentChange(collection, doc_id, "added", None, after_doc)
        elif after_doc is None:
            change = DocumentChange(collection, doc_id, "removed", before_doc, None)
        else:
            fields = diff_documents(before_doc, after_doc)
            change = DocumentChange(collection, doc_id, "changed", before_doc, after_doc, fields)
        changes.append(change)
    return Diff(base_sha, head_sha, tuple(changes))


def _sha_of(files: Mapping[str, _File], path: str) -> str | None:
    entry = files.get(path)
    return entry.sha if entry is not None else None


# ------------------------------------------------------------------------ merge
class _Plan(NamedTuple):
    """What a merge changes relative to our side."""

    entries: dict[str, _File | None]
    documents: dict[str, Document]
    changed: tuple[tuple[str, str], ...]
    conflicts: list[MergeConflict]


def merge(
    db: Any,
    source: str,
    *,
    message: str | None = None,
    resolve: Resolver | None = None,
    dry_run: bool = False,
) -> Steps[MergeResult]:
    """Merge ``source`` into the branch of ``db`` with a two-parent commit."""
    if resolve is not None and not callable(resolve) and resolve not in ("ours", "theirs"):
        raise ValidationError("resolve must be 'ours', 'theirs' or a callable")
    if db.ref is not None:
        raise ValidationError("a pinned view has no branch to merge into")
    if not dry_run:
        db._assert_writable()
    theirs = yield from resolve_revision(db, source)
    attempt = 0
    while True:
        ours = yield db.resolve_ref(refresh=True)
        comparison = yield db.client.get_json(
            f"/repos/{db.repo}/compare/{ours}...{theirs}", params={"per_page": 1}
        )
        if comparison["status"] in ("identical", "behind"):
            return MergeResult(ours, False)
        base = str(comparison["merge_base_commit"]["sha"])
        plan = yield from _plan_merge(db, base, ours, theirs, resolve)
        if dry_run:
            return MergeResult(ours, False, plan.changed, tuple(plan.conflicts))
        if plan.conflicts:
            raise MergeConflictError(plan.conflicts)
        sha = yield from _commit_merge(db, plan, ours, theirs, message or f"merge {source}")
        try:
            yield db.client.request(
                "PATCH",
                f"/repos/{db.repo}/git/refs/heads/{db.branch}",
                json={"sha": sha, "force": False},
            )
        except ConflictError:
            # Someone moved the branch: merge again from its new head.
            db._resolved_ref = None
            if attempt >= db.batch_retries:
                raise
            yield db._sleep(db.client._sleep_for(attempt, None))
            attempt += 1
            continue
        db._resolved_ref = sha
        db.invalidate()
        return MergeResult(sha, True, plan.changed)


def _commit_merge(db: Any, plan: _Plan, ours: str, theirs: str, message: str) -> Steps[str]:
    tree_sha = yield from _tree_of(db, ours)
    tree: list[dict[str, Any]] = []
    for path, entry in plan.entries.items():
        if path in plan.documents:
            continue
        mode, kind = (entry.mode, entry.type) if entry else (BLOB_MODE, "blob")
        tree.append({"path": path, "mode": mode, "type": kind, "sha": entry.sha if entry else None})
    for path, document in plan.documents.items():
        blob = yield db._create_blob(document)
        tree.append({"path": path, "mode": BLOB_MODE, "type": "blob", "sha": blob})
    additions = [entry["path"] for entry in tree if entry["sha"] is not None]
    removals = [
        entry
        for entry in tree
        if entry["sha"] is None
        and any(
            entry["path"].startswith(path + "/") or path.startswith(entry["path"] + "/")
            for path in additions
        )
    ]
    if removals:
        response = yield db.client.request(
            "POST", f"/repos/{db.repo}/git/trees", json={"base_tree": tree_sha, "tree": removals}
        )
        tree_sha = str(response.json()["sha"])
        tree = [entry for entry in tree if entry not in removals]
    if tree:
        response = yield db.client.request(
            "POST", f"/repos/{db.repo}/git/trees", json={"base_tree": tree_sha, "tree": tree}
        )
        tree_sha = str(response.json()["sha"])
    body: dict[str, Any] = {"message": message, "tree": tree_sha, "parents": [ours, theirs]}
    if db.author:
        body["author"] = db.author
    if db.committer:
        body["committer"] = db.committer
    response = yield db.client.request("POST", f"/repos/{db.repo}/git/commits", json=body)
    return str(response.json()["sha"])


def _plan_merge(
    db: Any, base_sha: str, ours_sha: str, theirs_sha: str, resolve: Resolver | None
) -> Steps[_Plan]:
    ours = yield from _walk(db, (yield from _tree_of(db, ours_sha)))
    theirs = yield from _walk(db, (yield from _tree_of(db, theirs_sha)))
    fast_forward = base_sha == ours_sha
    base = ours if fast_forward else (yield from _walk(db, (yield from _tree_of(db, base_sha))))

    entries: dict[str, _File | None] = {}
    documents: dict[str, Document] = {}
    conflicts: list[MergeConflict] = []
    clashing: list[str] = []
    for path in sorted({*base, *ours, *theirs}):
        old, mine, other = base.get(path), ours.get(path), theirs.get(path)
        if mine == other or other == old:
            continue
        if db.paths.locate_derived(path) is not None:
            continue  # recomputed below: merging index text would corrupt it
        if mine == old:
            entries[path] = other
        else:
            clashing.append(path)

    # Read every document both sides touched, in one go per side.
    sides = []
    for side in (base, ours, theirs):
        wanted = {
            path: side[path].sha
            for path in clashing
            if path in side and side[path].regular and db.paths.locate(path)
        }
        sides.append((yield db._read_blobs(wanted)))
    for path in clashing:
        where = db.paths.locate(path)
        files = [side.get(path) for side in (base, ours, theirs)]
        if where is None or not all(file is None or file.regular for file in files):
            conflict = MergeConflict(
                None, None, path, (), *(file.sha if file else MISSING for file in files)
            )
            _settle_file(conflict, resolve, files, entries, conflicts)
            continue
        old_doc, our_doc, their_doc = (read.get(path) for read in sides)
        merged = _merge_document(where, path, old_doc, our_doc, their_doc, resolve, conflicts)
        if merged is None:
            if our_doc is not None:
                entries[path] = None
        elif merged is their_doc:
            entries[path] = theirs[path]
        elif merged is not our_doc:
            # Placeholder entry: the blob is only created once the merge is clean.
            entries[path] = _File("", BLOB_MODE, "blob")
            documents[path] = merged

    for conflict in _path_clashes(base, ours, theirs, entries):
        if resolve is None:
            conflicts.append(conflict)
            continue
        value = resolve_conflict(conflict, resolve)
        if value == conflict.ours:
            selected = ours
        elif value == conflict.theirs:
            selected = theirs
        else:
            raise ValidationError(f"{conflict.path} can only be resolved to ours or theirs")
        prefix = conflict.path + "/"
        paths = {
            path
            for path in {*ours, *selected, *entries}
            if path == conflict.path or path.startswith(prefix)
        }
        for path in paths:
            documents.pop(path, None)
            if selected.get(path) == ours.get(path):
                entries.pop(path, None)
            else:
                entries[path] = selected.get(path)
    located = {path: where for path in entries if (where := db.paths.locate(path)) is not None}
    plan = _Plan(entries, documents, tuple(sorted(located.values())), conflicts)
    if conflicts:
        return plan
    yield from _check_schemas(db, plan, located)
    yield from _merge_derived(db, base, ours, theirs, plan)
    return plan


def _merge_document(
    where: tuple[str, str],
    path: str,
    base: Document | None,
    ours: Document | None,
    theirs: Document | None,
    resolve: Resolver | None,
    conflicts: list[MergeConflict],
) -> Document | None:
    """Merge one document changed on both sides; None means it ends up deleted."""
    collection, doc_id = where
    if ours is None or theirs is None:
        survivor = ours if theirs is None else theirs
        if survivor is None or (base is not None and same_content(base, survivor)):
            return None
        conflict = MergeConflict(
            collection,
            doc_id,
            path,
            (),
            *(MISSING if document is None else document for document in (base, ours, theirs)),
        )
        if resolve is None:
            conflicts.append(conflict)
            return ours
        value = resolve_conflict(conflict, resolve)
        if value is MISSING:
            return None
        if value is ours or value is theirs:
            return survivor
        return with_metadata(doc_id, value, survivor)
    merged, found = merge_documents(
        base, ours, theirs, resolve=resolve, collection=collection, doc_id=doc_id, path=path
    )
    conflicts.extend(found)
    # The result supersedes both edits, so its revision follows the higher one.
    latest = max(ours, theirs, key=_revision)
    created = {"_created_at": ours.get("_created_at"), "_rev": latest.get("_rev")}
    return with_metadata(doc_id, merged, created)


def _revision(document: Mapping[str, Any]) -> int:
    revision = document.get("_rev")
    return revision if isinstance(revision, int) else 0


def _settle_file(
    conflict: MergeConflict,
    resolve: Resolver | None,
    files: list[_File | None],
    entries: dict[str, _File | None],
    conflicts: list[MergeConflict],
) -> None:
    """Settle a clash on something that is not a document: one side wins whole."""
    if resolve is None:
        conflicts.append(conflict)
        return
    if resolve == "theirs":
        entries[conflict.path] = files[2]
        return
    value = resolve_conflict(conflict, resolve)
    if value == conflict.ours:
        return
    if value != conflict.theirs:
        raise ValidationError(f"{conflict.path} can only be resolved to ours or theirs")
    entries[conflict.path] = files[2]


def _path_clashes(
    base: Mapping[str, _File],
    ours: Mapping[str, _File],
    theirs: Mapping[str, _File],
    entries: Mapping[str, _File | None],
) -> list[MergeConflict]:
    """Report paths one side made a file and the other a directory."""
    final = {*ours, *(path for path, entry in entries.items() if entry is not None)}
    final -= {path for path, entry in entries.items() if entry is None}
    clashes: set[str] = set()
    for path in final:
        parts = path.split("/")
        clashes.update(
            parent for end in range(1, len(parts)) if (parent := "/".join(parts[:end])) in final
        )
    return [
        MergeConflict(
            None,
            None,
            path,
            (),
            *(side[path].sha if path in side else MISSING for side in (base, ours, theirs)),
        )
        for path in sorted(clashes)
    ]


def _incoming(db: Any, plan: _Plan, paths: Iterable[str]) -> Steps[dict[str, Document]]:
    """Return the merged state of ``paths``, leaving out the deleted ones."""
    found = {path: plan.documents[path] for path in paths if path in plan.documents}
    wanted = {
        path: entry.sha
        for path in paths
        if path not in found and (entry := plan.entries[path]) is not None
    }
    found.update((yield db._read_blobs(wanted)))
    return found


def _check_schemas(db: Any, plan: _Plan, located: Mapping[str, tuple[str, str]]) -> Steps[None]:
    guarded = [path for path, (collection, _) in located.items() if collection in db.schemas]
    for path, document in (yield from _incoming(db, plan, guarded)).items():
        db._validate(path, document)


def _merge_derived(
    db: Any,
    base: Mapping[str, _File],
    ours: Mapping[str, _File],
    theirs: Mapping[str, _File],
    plan: _Plan,
) -> Steps[None]:
    """Bring index and manifest files in line with the merged documents.

    Each one starts from the side that has it and gets the documents that differ
    from that side applied, exactly as an ordinary write would.
    """
    documents = {
        path: where
        for path in {*base, *ours, *theirs, *plan.entries}
        if (where := db.paths.locate(path)) is not None
    }
    body_cache: dict[str, Document] = {}
    derived_cache: dict[str, Document] = {}
    final = {*ours, *(path for path, entry in plan.entries.items() if entry is not None)}
    final -= {path for path, entry in plan.entries.items() if entry is None}
    for path in sorted({*ours, *theirs}):
        derived = db.paths.locate_derived(path)
        if derived is None:
            continue
        parts = path.split("/")
        if any("/".join(parts[:end]) in final for end in range(1, len(parts))):
            continue
        collection, field = derived
        config = db.config(collection)
        configured = config.manifest if field is None else field in config.indexes
        if path not in ours and path in base and not configured:
            continue  # deleted on our side
        if path not in theirs and path in base and not configured:
            plan.entries[path] = None
            continue
        source_only = (
            path in theirs
            and theirs.get(path) != base.get(path)
            and ours.get(path) == base.get(path)
        )
        selected_side = theirs if source_only or path not in ours else ours
        changed: dict[str, str] = {}  # document path -> id
        current: dict[str, str] = {}  # document path -> blob sha after the merge
        for where_path, (name, doc_id) in documents.items():
            if name != collection:
                continue
            after = plan.entries.get(where_path, ours.get(where_path))
            side_entry = selected_side.get(where_path)
            if after != side_entry or after != base.get(where_path):
                changed[where_path] = doc_id
                if after is not None and where_path not in plan.documents:
                    current[where_path] = after.sha
        if not changed:
            # Prefer a source-only derived-file change even though no document
            # difference was found; it may contain a new projection or rebuild.
            if selected_side is theirs:
                plan.entries[path] = theirs[path]
            elif path in ours:
                plan.entries[path] = ours[path]
            continue
        missing = {p: sha for p, sha in current.items() if p not in body_cache}
        if missing:
            body_cache.update((yield db._read_blobs(missing)))
        bodies = {p: body_cache[p] for p in current if p in body_cache}
        merged_bodies = {p: plan.documents[p] for p in changed if p in plan.documents}
        body_cache.update(merged_bodies)
        bodies.update(merged_bodies)
        existing_path = selected_side
        derived_sha = existing_path[path].sha
        if derived_sha not in derived_cache:
            derived_cache[derived_sha] = (yield db._read_blobs({path: derived_sha}))[path]
        existing = derived_cache[derived_sha]
        changes = {doc_id: bodies.get(where_path) for where_path, doc_id in changed.items()}
        if field is not None:
            updated = apply_index(existing, collection, field, changes)
        else:
            fields = manifest_fields(existing)
            updated = apply_manifest(existing, collection, changes, fields)
        plan.entries[path] = _File("", BLOB_MODE, "blob")
        plan.documents[path] = updated


def rebase_document(
    db: Any, path: str, base: Mapping[str, Any], ours: Mapping[str, Any]
) -> Steps[tuple[Document, str]]:
    """Merge a queued write with what is stored now; return it and the blob it replaces."""
    collection, doc_id = db.paths.locate(path)
    current, sha = yield db._read(path, fresh=True)
    if current is None:
        raise MergeConflictError(
            [MergeConflict(collection, doc_id, path, (), dict(base), dict(ours), MISSING)]
        )
    merged, conflicts = merge_documents(
        base, ours, current, collection=collection, doc_id=doc_id, path=path
    )
    if conflicts:
        raise MergeConflictError(conflicts)
    return with_metadata(doc_id, merged, current), str(sha)


# ------------------------------------------------------------------ change feed
class Watcher:
    """The state of a change feed: poll it, and it returns what changed since."""

    def __init__(
        self,
        db: Any,
        *,
        since: str | None,
        collections: Iterable[str] | None,
        interval: float,
        timeout: float | None,
    ) -> None:
        if db.ref is not None:
            raise ValidationError("a pinned view never changes, so it cannot be watched")
        if interval <= 0:
            raise ValidationError("interval must be > 0")
        if isinstance(collections, str):
            raise ValidationError("collections must be a list of names")
        self.db = db
        self.since = since
        self.collections = None if collections is None else [validate_name(n) for n in collections]
        self.interval = interval
        self.deadline = None if timeout is None else time.monotonic() + timeout
        self.cursor: str | None = None
        self._etag: str | None = None

    def start(self) -> Steps[None]:
        """Fix the commit changes are reported from."""
        if self.cursor is None:
            self.cursor = yield from resolve_revision(self.db, self.since or "HEAD")

    def poll(self) -> Steps[Diff | None]:
        """Return everything since the last poll as one diff, or None."""
        # The ETag makes a poll that finds nothing new free of rate-limit quota.
        response = yield self.db.client.request(
            "GET",
            f"/repos/{self.db.repo}/git/ref/heads/{self.db.branch}",
            headers={"If-None-Match": self._etag} if self._etag else None,
        )
        if response.status_code == 304:
            return None
        head = str(response.json()["object"]["sha"])
        found = None
        if head != self.cursor:
            assert self.cursor is not None  # noqa: S101 - start() ran first
            found = yield from diff(self.db, self.cursor, head, self.collections)
        # Moved only once the diff is complete, and before the caller sees it.
        self.cursor = head
        self._etag = response.headers.get("ETag")
        return found if found and found.changes else None

    def pause(self) -> float | None:
        """Return how long to wait before the next poll, or None when time is up."""
        if self.deadline is None:
            return self.interval
        remaining = self.deadline - time.monotonic()
        return min(self.interval, remaining) if remaining > 0 else None
