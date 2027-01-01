"""Document diffs and three-way merges (pure functions, no I/O)."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any, Final, Literal, NamedTuple

from .documents import METADATA_FIELDS, Document, json_equal
from .errors import ValidationError

__all__ = [
    "MISSING",
    "Diff",
    "DocumentChange",
    "FieldChange",
    "MergeConflict",
    "MergeResult",
    "Resolver",
    "diff_documents",
    "merge_documents",
]

ChangeKind = Literal["added", "removed", "changed"]


class _Missing:
    """The type of :data:`MISSING`."""

    def __repr__(self) -> str:
        return "MISSING"

    def __bool__(self) -> bool:
        return False


#: Stands for "no value here", which JSON's ``null`` cannot express.
MISSING: Final = _Missing()


class FieldChange(NamedTuple):
    """One field that differs, addressed by its path into nested objects."""

    path: tuple[str, ...]
    kind: ChangeKind
    before: Any
    after: Any


class DocumentChange(NamedTuple):
    """One document that was added, removed or changed.

    ``fields`` describes a changed document without GitDb's own metadata, so it
    is empty when a write only bumped the revision.
    """

    collection: str
    id: str
    kind: ChangeKind
    before: Document | None
    after: Document | None
    fields: tuple[FieldChange, ...] = ()


class Diff(NamedTuple):
    """Every document that differs between the commits ``base`` and ``head``."""

    base: str
    head: str
    changes: tuple[DocumentChange, ...]

    def _of(self, kind: ChangeKind) -> list[DocumentChange]:
        return [change for change in self.changes if change.kind == kind]

    @property
    def added(self) -> list[DocumentChange]:
        return self._of("added")

    @property
    def removed(self) -> list[DocumentChange]:
        return self._of("removed")

    @property
    def changed(self) -> list[DocumentChange]:
        return self._of("changed")


class MergeConflict(NamedTuple):
    """One clash between two sides of a merge.

    ``field`` is the path of the clashing field, or empty when whole documents
    clash (one side deleted what the other changed). For a file that is not a
    GitDb document ``collection`` and ``id`` are None and the three values are
    blob shas. A side without a value holds :data:`MISSING`.
    """

    collection: str | None
    id: str | None
    path: str
    field: tuple[str, ...]
    base: Any
    ours: Any
    theirs: Any

    def __str__(self) -> str:
        where = self.path if self.collection is None else f"{self.collection}/{self.id}"
        if self.field:
            where += f" field {'.'.join(self.field)!r}"
        return f"{where} (base={self.base!r}, ours={self.ours!r}, theirs={self.theirs!r})"


class MergeResult(NamedTuple):
    """The outcome of a branch merge.

    ``sha`` is the branch head afterwards; ``merged`` is False when there was
    nothing to do or for a dry run. ``documents`` holds the ``(collection, id)``
    pairs the merge changes on the target branch, and ``conflicts`` the clashes
    a dry run found.
    """

    sha: str
    merged: bool
    documents: tuple[tuple[str, str], ...] = ()
    conflicts: tuple[MergeConflict, ...] = ()


#: How to settle conflicts: take one side, or call a function for the value.
Resolver = Literal["ours", "theirs"] | Callable[[MergeConflict], Any]


def resolve_conflict(conflict: MergeConflict, resolver: Resolver) -> Any:
    if resolver == "ours":
        return conflict.ours
    if resolver == "theirs":
        return conflict.theirs
    if not callable(resolver):
        raise ValidationError("resolve must be 'ours', 'theirs' or a callable")
    return resolver(conflict)


def _content(document: Mapping[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in document.items() if key not in METADATA_FIELDS}


def same_content(left: Mapping[str, Any], right: Mapping[str, Any]) -> bool:
    """True when two documents only differ in GitDb's own metadata."""
    return json_equal(_content(left), _content(right))


def diff_documents(before: Mapping[str, Any], after: Mapping[str, Any]) -> tuple[FieldChange, ...]:
    """Return the field-level differences, ignoring GitDb's own metadata.

    Nested objects are compared key by key; a list is one value.
    """
    return tuple(_diff(_content(before), _content(after), ()))


def _diff(
    before: Mapping[str, Any], after: Mapping[str, Any], path: tuple[str, ...]
) -> list[FieldChange]:
    changes: list[FieldChange] = []
    for key in sorted({*before, *after}):
        old, new = before.get(key, MISSING), after.get(key, MISSING)
        where = (*path, key)
        if old is MISSING:
            changes.append(FieldChange(where, "added", old, new))
        elif new is MISSING:
            changes.append(FieldChange(where, "removed", old, new))
        elif isinstance(old, Mapping) and isinstance(new, Mapping):
            changes.extend(_diff(old, new, where))
        elif not json_equal(old, new):
            changes.append(FieldChange(where, "changed", old, new))
    return changes


def merge_documents(
    base: Mapping[str, Any] | None,
    ours: Mapping[str, Any],
    theirs: Mapping[str, Any],
    *,
    resolve: Resolver | None = None,
    collection: str | None = None,
    doc_id: str | None = None,
    path: str = "",
) -> tuple[Document, list[MergeConflict]]:
    """Merge two edits of one document field by field.

    Returns the merged content without GitDb's metadata, plus the conflicts
    ``resolve`` did not settle (for which the merged content keeps ``ours``).
    Edits to different fields combine, also inside nested objects; a list is one
    value. ``base`` is None when both sides created the document.
    """
    conflicts: list[MergeConflict] = []

    def clash(where: tuple[str, ...], base: Any, ours: Any, theirs: Any) -> Any:
        conflict = MergeConflict(collection, doc_id, path, where, base, ours, theirs)
        if resolve is not None:
            return resolve_conflict(conflict, resolve)
        conflicts.append(conflict)
        return ours

    merged = _merge(_content(base or {}), _content(ours), _content(theirs), (), clash)
    return merged, conflicts


def _merge(
    base: Mapping[str, Any],
    ours: Mapping[str, Any],
    theirs: Mapping[str, Any],
    path: tuple[str, ...],
    clash: Callable[[tuple[str, ...], Any, Any, Any], Any],
) -> Document:
    merged: Document = {}
    for key in {**ours, **theirs}:
        old = base.get(key, MISSING)
        mine, other = ours.get(key, MISSING), theirs.get(key, MISSING)
        if json_equal(mine, other) or json_equal(other, old):
            value = mine
        elif json_equal(mine, old):
            value = other
        elif (
            isinstance(mine, Mapping)
            and isinstance(other, Mapping)
            and (old is MISSING or isinstance(old, Mapping))
        ):
            nested = old if isinstance(old, Mapping) else {}
            value = _merge(nested, mine, other, (*path, key), clash)
        else:
            value = clash((*path, key), old, mine, other)
        if value is not MISSING:
            merged[key] = value
    return merged
