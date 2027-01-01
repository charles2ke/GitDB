"""A small client-side query builder and text search.

This is a convenience over reading documents, not a query engine: there are no
joins, and whatever an index or manifest cannot answer is a scan of the
collection. The builders are shared by both clients, see :mod:`gitdb.versioning`
for how the generators are driven.
"""

from __future__ import annotations

import copy
import json
import re
from collections import Counter
from collections.abc import AsyncIterator, Callable, Iterable, Iterator, Mapping, Sequence
from typing import Any, NamedTuple, Self

from .derived import _kind, manifest_documents, manifest_ids
from .documents import METADATA_FIELDS, Document, json_equal
from .errors import ValidationError
from .versioning import Steps, adrive, drive

__all__ = ["AsyncQuery", "Query"]

Predicate = Callable[[Document], bool]

#: How many documents a query reads at a time, so a bounded one can stop early.
_CHUNK = 100

_ORDERINGS: dict[str, Callable[[Any, Any], bool]] = {
    "<": lambda left, right: bool(left < right),
    "<=": lambda left, right: bool(left <= right),
    ">": lambda left, right: bool(left > right),
    ">=": lambda left, right: bool(left >= right),
}
_OPERATORS = (*_ORDERINGS, "==", "!=", "in", "prefix", "contains")
_AGGREGATES = ("count", "sum", "avg", "min", "max")


class Condition(NamedTuple):
    """``field op value``; a missing field reads as None."""

    field: str
    op: str
    value: Any

    def matches(self, document: Mapping[str, Any]) -> bool:
        return self.accepts(document.get(self.field))

    def accepts(self, actual: Any) -> bool:
        if self.op == "==":
            return json_equal(actual, self.value)
        if self.op == "!=":
            return not json_equal(actual, self.value)
        if self.op == "in":
            return any(json_equal(actual, option) for option in self.value)
        if self.op == "prefix":
            return isinstance(actual, str) and actual.startswith(self.value)
        if self.op == "contains":
            if isinstance(actual, str):
                return isinstance(self.value, str) and self.value in actual
            return isinstance(actual, (list, tuple)) and any(
                json_equal(item, self.value) for item in actual
            )
        kind = _kind(actual)
        return kind is not None and kind == _kind(self.value) and self._ordered(actual)

    def _ordered(self, actual: Any) -> bool:
        return _ORDERINGS[self.op](actual, self.value)

    @property
    def indexable(self) -> bool:
        """True when every document that matches must appear in the field's index.

        An index has no entry for documents without the field, and files a list
        under its elements, so conditions either of those can satisfy need a scan.
        """
        if self.op == "!=":
            return False
        if self.op == "contains":
            return True
        wanted = self.value if self.op == "in" else (self.value,)
        return not any(value is None or isinstance(value, (list, tuple)) for value in wanted)

    def nominate(self, index: Mapping[str, Any]) -> set[str]:
        """Return the ids filed under every key that may stand for a match.

        A key cannot tell ``7`` from ``"7"``, so both readings count; the
        documents themselves are checked again after reading them.
        """
        found: set[str] = set()
        buckets = index.get("values")
        for key, ids in (buckets if isinstance(buckets, Mapping) else {}).items():
            if self.accepts(key) or self._accepts_parsed(key):
                found.update(map(str, ids))
        return found

    def _accepts_parsed(self, key: str) -> bool:
        try:
            value = json.loads(key)
        except ValueError:
            value = key
        if self.op == "contains":
            return json_equal(value, self.value) or key == self.value
        return self.accepts(value)


def _sort_key(value: Any) -> tuple[int, Any]:
    """Order values of any type: booleans, numbers, strings, then the rest."""
    if isinstance(value, bool):
        return 0, value
    kind = _kind(value)
    if kind is not None:
        return (1 if kind == "number" else 2), value
    return 3, json.dumps(value, sort_keys=True, default=str)


def _sorted(rows: Iterable[Any], order: Sequence[tuple[str, bool]]) -> list[Any]:
    result = list(rows)
    for field, descending in reversed(order):
        present = [row for row in result if row.get(field) is not None]
        absent = [row for row in result if row.get(field) is None]
        present.sort(key=lambda row: _sort_key(row[field]), reverse=descending)
        result = present + absent
    return result


class _BaseQuery:
    """The builder half of a query: every method returns a new query."""

    def __init__(self, collection: Any) -> None:
        self._collection = collection
        self._conditions: tuple[Condition, ...] = ()
        self._predicates: tuple[Predicate, ...] = ()
        self._order: tuple[tuple[str, bool], ...] = ()
        self._limit: int | None = None
        self._offset = 0
        self._fields: tuple[str, ...] | None = None
        self._groups: tuple[str, ...] = ()

    def _with(self, **changes: Any) -> Self:
        clone = copy.copy(self)
        clone.__dict__.update(changes)
        return clone

    # -------------------------------------------------------------- building
    def where(self, field: str | Predicate, op: str = "==", value: Any = None) -> Self:
        """Keep the documents matching ``field op value`` (or a predicate).

        ``op`` is one of ``== != < <= > >= in prefix contains``. Conditions are
        combined with "and". Ordering operators only match values of the same
        type (numbers or strings), and ``contains`` looks for an element of a
        list or a substring of a string.
        """
        if callable(field):
            return self._with(_predicates=(*self._predicates, field))
        if op not in _OPERATORS:
            raise ValidationError(f"unknown operator {op!r}; use one of {' '.join(_OPERATORS)}")
        if op in _ORDERINGS and _kind(value) is None:
            raise ValidationError(f"{op!r} needs a number or a string")
        if op == "prefix" and not isinstance(value, str):
            raise ValidationError("'prefix' needs a string")
        if op == "in":
            if isinstance(value, (str, bytes, Mapping)) or not isinstance(value, Iterable):
                raise ValidationError("'in' needs a list of values")
            value = tuple(value)
        return self._with(_conditions=(*self._conditions, Condition(field, op, value)))

    def order_by(self, field: str, *, descending: bool = False) -> Self:
        """Sort by ``field``, then by later calls, then by id; missing values come last."""
        return self._with(_order=(*self._order, (field, descending)))

    def limit(self, count: int) -> Self:
        """Return at most ``count`` rows."""
        if count < 0:
            raise ValidationError("limit must be >= 0")
        return self._with(_limit=count)

    def offset(self, count: int) -> Self:
        """Skip the first ``count`` rows."""
        if count < 0:
            raise ValidationError("offset must be >= 0")
        return self._with(_offset=count)

    def select(self, *fields: str) -> Self:
        """Return only ``fields`` (plus ``_id``) of each document."""
        return self._with(_fields=fields)

    def group_by(self, *fields: str) -> Self:
        """Group rows for :meth:`aggregate`."""
        return self._with(_groups=fields)

    # -------------------------------------------------------------- planning
    def _slice(self, rows: list[Any]) -> list[Any]:
        end = None if self._limit is None else self._offset + self._limit
        return rows[self._offset : end]

    def _matches(self, document: Document) -> bool:
        return all(condition.matches(document) for condition in self._conditions) and all(
            predicate(document) for predicate in self._predicates
        )

    def _matching(self, needed: Iterable[str] | None, stop: int | None) -> Steps[list[Document]]:
        """Return the matching documents in id order, at most ``stop`` of them.

        ``needed`` names the fields the caller will look at (None for all), which
        lets a manifest that projects them answer without reading any document.
        """
        if stop == 0:
            return []
        config = self._collection.config
        rows = None
        if needed is not None and not self._predicates:
            fields = {*needed, *(condition.field for condition in self._conditions)}
            rows = yield from _projected(self._collection, fields)
        if rows is not None:
            return [row for row in rows if self._matches(row)][:stop]

        ids = yield from self._candidates()
        if ids is None:
            ids = yield self._collection.list()
        found: list[Document] = []
        for start in range(0, len(ids), _CHUNK):
            chunk = ids[start : start + _CHUNK]
            # Ids from an index or manifest come without blob shas, so a cached
            # copy cannot be trusted to be current.
            documents = yield self._collection._documents_by_id(chunk, revalidate=config.derived)
            for doc_id in chunk:
                if doc_id in documents and self._matches(documents[doc_id]):
                    found.append(documents[doc_id])
                    if len(found) == stop:
                        return found
        return found

    def _candidates(self) -> Steps[list[str] | None]:
        """Narrow the ids down with every usable index; None means scan."""
        db, name = self._collection.db, self._collection.name
        candidates: set[str] | None = None
        for condition in self._conditions:
            if condition.field not in self._collection.config.indexes or not condition.indexable:
                continue
            index, _ = yield db._read(db.index_path(name, condition.field))
            if index is None:
                continue
            nominated = condition.nominate(index)
            candidates = nominated if candidates is None else candidates & nominated
        return None if candidates is None else sorted(candidates)

    def _rows(self, limit: int | None = None) -> Steps[list[Document]]:
        if self._groups:
            raise ValidationError("group_by() needs aggregate()")
        query = self if limit is None else self.limit(min(limit, self._limit or limit))
        if self._limit == 0:
            return []
        stop = None
        if not query._order and query._limit is not None:
            stop = query._offset + query._limit
        needed = None
        if self._fields is not None:
            needed = {*self._fields, *(field for field, _ in self._order)}
        documents = yield from query._matching(needed, stop)
        rows = query._slice(_sorted(documents, query._order))
        if self._fields is None:
            return rows
        keep = dict.fromkeys(("_id", *self._fields))
        return [{field: row[field] for field in keep if field in row} for row in rows]

    def _count(self) -> Steps[int]:
        if self._groups:
            raise ValidationError("group_by() needs aggregate()")
        if not self._conditions and not self._predicates:
            total: int = yield self._collection.count()
        else:
            stop = None if self._limit is None else self._offset + self._limit
            total = len((yield from self._matching((), stop)))
        return len(range(total)[self._offset :][: self._limit])

    def _aggregate(self, columns: Mapping[str, Any]) -> Steps[list[Document]]:
        if self._fields is not None:
            raise ValidationError("select() cannot be combined with aggregate()")
        specs = {name: _aggregate_spec(name, spec) for name, spec in columns.items()}
        if not specs:
            raise ValidationError("aggregate() needs at least one column")
        if clash := specs.keys() & set(self._groups):
            raise ValidationError(f"column names clash with group fields: {', '.join(clash)}")
        needed = {*self._groups, *(field for _, field in specs.values() if field is not None)}
        documents = yield from self._matching(needed, None)

        def group_key(value: Any) -> Any:
            if isinstance(value, Mapping):
                return "object", tuple(
                    (name, group_key(item)) for name, item in sorted(value.items())
                )
            if isinstance(value, (list, tuple)):
                return "array", tuple(group_key(item) for item in value)
            return _sort_key(value)

        groups: dict[Any, list[Document]] = {} if self._groups else {(): []}
        for document in documents:
            key = tuple(group_key(document.get(field)) for field in self._groups)
            groups.setdefault(key, []).append(document)
        rows = [
            {
                **{field: members[0].get(field) for field in self._groups},
                **{name: _compute(kind, field, members) for name, (kind, field) in specs.items()},
            }
            for members in groups.values()
        ]
        order = (*self._order, *((field, False) for field in self._groups))
        return self._slice(_sorted(rows, order))


def _aggregate_spec(name: str, spec: Any) -> tuple[str, str | None]:
    kind, field = (spec, None) if isinstance(spec, str) else tuple(spec)
    if kind not in _AGGREGATES or (field is None and kind != "count"):
        raise ValidationError(
            f"column {name!r} must be 'count' or a pair such as ('sum', field) "
            f"using {', '.join(_AGGREGATES)}"
        )
    return kind, field


def _compute(kind: str, field: str | None, documents: Sequence[Document]) -> Any:
    if field is None:
        return len(documents)
    values = [value for document in documents if (value := document.get(field)) is not None]
    if kind == "count":
        return len(values)
    if kind in ("min", "max"):
        scalars = [value for value in values if _kind(value) is not None]
        choose = min if kind == "min" else max
        return choose(scalars, key=_sort_key, default=None)
    numbers = [value for value in values if _kind(value) == "number"]
    if kind == "sum":
        return sum(numbers)
    return sum(numbers) / len(numbers) if numbers else None


def _projected(collection: Any, fields: Iterable[str]) -> Steps[list[Document] | None]:
    """Return manifest rows carrying ``fields``, or None when it cannot provide them."""
    config = collection.config
    wanted = set(fields) - {"_id"}
    if not config.manifest or not wanted <= set(config.manifest_fields):
        return None
    manifest, _ = yield collection.db._read(collection.db.manifest_path(collection.name))
    if manifest is None:
        return None
    fields = manifest.get("fields")
    if not isinstance(fields, list) or not all(isinstance(field, str) for field in fields):
        return None
    if not wanted <= set(fields):
        return None
    ids, documents = manifest_ids(manifest), manifest_documents(manifest)
    if wanted and not all(doc_id in documents for doc_id in ids):
        return None
    return [{**documents.get(doc_id, {}), "_id": doc_id} for doc_id in sorted(ids)]


class Query(_BaseQuery):
    """A query over one collection; create it with ``collection.query()``."""

    def all(self) -> list[Document]:
        """Run the query and return the rows."""
        return drive(self._rows())

    def first(self) -> Document | None:
        """Return the first row, or None."""
        rows = drive(self._rows(1))
        return rows[0] if rows else None

    def count(self) -> int:
        """Return how many rows the query has."""
        return drive(self._count())

    def aggregate(self, **columns: Any) -> list[Document]:
        """Return one row per group (one in total without :meth:`group_by`).

        Each keyword is an output column: ``"count"`` or a pair of ``count``,
        ``sum``, ``avg``, ``min`` or ``max`` with a field. Missing values are
        skipped, and so are non-numbers for ``sum`` and ``avg``. ``order_by``,
        ``limit`` and ``offset`` apply to the resulting rows.
        """
        return drive(self._aggregate(columns))

    def __iter__(self) -> Iterator[Document]:
        return iter(self.all())


class AsyncQuery(_BaseQuery):
    """The asyncio twin of :class:`Query`."""

    async def all(self) -> list[Document]:
        """Run the query and return the rows."""
        return await adrive(self._rows())

    async def first(self) -> Document | None:
        """Return the first row, or None."""
        rows = await adrive(self._rows(1))
        return rows[0] if rows else None

    async def count(self) -> int:
        """Return how many rows the query has."""
        return await adrive(self._count())

    async def aggregate(self, **columns: Any) -> list[Document]:
        """Return one row per group, see :meth:`Query.aggregate`."""
        return await adrive(self._aggregate(columns))

    async def __aiter__(self) -> AsyncIterator[Document]:
        for row in await self.all():
            yield row


# ----------------------------------------------------------------------- search
_WORD = re.compile(r"\w+")


def _words(value: Any) -> Iterator[str]:
    if isinstance(value, Mapping):
        for item in value.values():
            yield from _words(item)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _words(item)
    elif isinstance(value, str) or _kind(value) == "number":
        yield from _WORD.findall(str(value).casefold())


def search(
    collection: Any, text: str, fields: Iterable[str] | None, limit: int | None
) -> Steps[list[Document]]:
    """Find the documents containing every word of ``text``, best match first."""
    terms = set(_WORD.findall(text.casefold())) if isinstance(text, str) else set()
    if not terms:
        raise ValidationError("search text must contain at least one word")
    if isinstance(fields, str):
        raise ValidationError("fields must be a list of field names")
    if limit is not None and limit < 0:
        raise ValidationError("limit must be >= 0")
    wanted = None if fields is None else tuple(fields)

    def score(document: Mapping[str, Any]) -> int:
        names = wanted if wanted is not None else document.keys() - METADATA_FIELDS
        counts = Counter(word for name in names for word in _words(document.get(name)))
        return sum(counts[term] for term in terms) if terms <= counts.keys() else 0

    scan = _BaseQuery(collection)
    rows = None if wanted is None else (yield from _projected(collection, wanted))
    documents = rows if rows is not None else (yield from scan._matching(None, None))
    ranked = [(score(document), document) for document in documents]
    hits = sorted((hit for hit in ranked if hit[0]), key=lambda hit: -hit[0])[:limit]
    if rows is None:
        return [document for _, document in hits]
    ids = [str(document["_id"]) for _, document in hits]
    found = yield collection._documents_by_id(ids, revalidate=True)
    return [found[doc_id] for doc_id in ids if doc_id in found]
