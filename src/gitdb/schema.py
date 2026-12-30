"""Per-collection schema validation using a documented subset of JSON Schema.

The subset is implemented here instead of depending on a JSON Schema library so
the package keeps ``requests`` as its only dependency. A keyword that is not
supported is rejected when the schema is built: silently ignoring it would let a
document through that the schema's author believes is refused.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Mapping
from typing import Any

from .documents import METADATA_FIELDS, json_equal
from .errors import ValidationError

__all__ = ["Schema", "as_schema_map"]

_TYPES: dict[str, Callable[[Any], bool]] = {
    "object": lambda value: isinstance(value, Mapping),
    "array": lambda value: isinstance(value, (list, tuple)),
    "string": lambda value: isinstance(value, str),
    "boolean": lambda value: isinstance(value, bool),
    "null": lambda value: value is None,
    "number": lambda value: _is_number(value) and (
        isinstance(value, int) or math.isfinite(value)
    ),
    "integer": lambda value: (
        _is_number(value) and (isinstance(value, int) or float(value).is_integer())
    ),
}

#: Keywords that describe a schema without constraining anything.
_ANNOTATIONS = frozenset({"$schema", "$id", "$comment", "title", "description", "examples"})
_COUNTS = frozenset({"minLength", "maxLength", "minItems", "maxItems"})
_BOUNDS = frozenset({"minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum"})
_KEYWORDS = (
    _ANNOTATIONS
    | _COUNTS
    | _BOUNDS
    | {
        "type",
        "required",
        "properties",
        "additionalProperties",
        "enum",
        "const",
        "pattern",
        "items",
        "uniqueItems",
    }
)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


class Schema:
    """A compiled schema for the documents of one collection.

    ``definition`` is a JSON Schema object limited to ``type``, ``required``,
    ``properties``, ``additionalProperties``, ``enum``, ``const``, ``minimum``,
    ``maximum``, ``exclusiveMinimum``, ``exclusiveMaximum``, ``minLength``,
    ``maxLength``, ``pattern``, ``items``, ``minItems``, ``maxItems`` and
    ``uniqueItems``. GitDb's own fields (``_id``, ``_rev``, ``_created_at`` and
    ``_updated_at``) are left out before validating, so they need no mention.
    """

    __slots__ = ("definition",)

    def __init__(self, definition: Mapping[str, Any]) -> None:
        _check_definition(definition, "schema")
        named = {*definition.get("properties", {}), *definition.get("required", ())}
        if reserved := sorted(named & METADATA_FIELDS):
            raise ValidationError(f"schema must not mention managed fields: {', '.join(reserved)}")
        self.definition: dict[str, Any] = dict(definition)

    def errors(self, document: Mapping[str, Any]) -> list[str]:
        """Return every violation as a readable message (empty when valid)."""
        data = {key: value for key, value in document.items() if key not in METADATA_FIELDS}
        found: list[str] = []
        _validate(self.definition, data, "", found)
        return found

    def validate(self, document: Mapping[str, Any], label: str = "document") -> None:
        """Raise :class:`~gitdb.errors.ValidationError` listing every violation."""
        if not isinstance(document, Mapping):
            raise ValidationError("document must be a mapping")
        if found := self.errors(document):
            raise ValidationError(f"{label} violates its schema: {'; '.join(found)}")

    def __repr__(self) -> str:  # pragma: no cover - debugging helper
        return f"Schema({self.definition!r})"


def as_schema_map(
    value: Mapping[str, Mapping[str, Any] | Schema] | None,
) -> dict[str, Schema]:
    """Compile the ``schemas`` option of the clients."""
    return {
        str(name): schema if isinstance(schema, Schema) else Schema(schema)
        for name, schema in (value or {}).items()
    }


def _check_definition(definition: Any, where: str) -> None:
    if isinstance(definition, bool):
        return
    if not isinstance(definition, Mapping):
        raise ValidationError(f"{where} must be a mapping")
    if unknown := sorted(set(map(str, definition)) - _KEYWORDS):
        raise ValidationError(f"{where} uses unsupported keywords: {', '.join(unknown)}")

    def fail(keyword: str, expected: str) -> None:
        raise ValidationError(f"{where}: {keyword!r} must be {expected}")

    if "type" in definition:
        names = definition["type"]
        names = [names] if isinstance(names, str) else names
        if not isinstance(names, (list, tuple)) or not names:
            fail("type", "a type name or a list of them")
        for name in names:
            if name not in _TYPES:
                fail("type", f"one of {', '.join(sorted(_TYPES))}")
    for keyword in _COUNTS & definition.keys():
        count = definition[keyword]
        if not isinstance(count, int) or isinstance(count, bool) or count < 0:
            fail(keyword, "a non-negative integer")
    for keyword in _BOUNDS & definition.keys():
        if not _is_number(definition[keyword]) or math.isnan(definition[keyword]):
            fail(keyword, "a number")
    if "required" in definition:
        required = definition["required"]
        if not isinstance(required, (list, tuple)) or not all(
            isinstance(name, str) for name in required
        ):
            fail("required", "a list of field names")
    if "enum" in definition and not isinstance(definition["enum"], (list, tuple)):
        fail("enum", "a list")
    if "uniqueItems" in definition and not isinstance(definition["uniqueItems"], bool):
        fail("uniqueItems", "a boolean")
    if "pattern" in definition:
        try:
            re.compile(definition["pattern"])
        except (re.error, TypeError) as exc:
            raise ValidationError(f"{where}: 'pattern' is not a valid regex: {exc}") from exc
    if "properties" in definition:
        if not isinstance(definition["properties"], Mapping):
            fail("properties", "a mapping")
        for name, nested in definition["properties"].items():
            _check_definition(nested, f"{where}.{name}")
    for keyword in ("additionalProperties", "items"):
        if keyword in definition:
            _check_definition(definition[keyword], f"{where}.{keyword}")


def _validate(schema: Any, value: Any, path: str, found: list[str]) -> None:
    label = path or "document"
    if isinstance(schema, bool):
        if not schema:
            found.append(f"{label} is not allowed")
        return
    if "type" in schema:
        names = schema["type"]
        names = [names] if isinstance(names, str) else list(names)
        if not any(_TYPES[name](value) for name in names):
            found.append(f"{label} must be of type {' or '.join(names)}")
            return
    if "enum" in schema and not any(json_equal(value, option) for option in schema["enum"]):
        found.append(f"{label} must be one of {list(schema['enum'])!r}")
    if "const" in schema and not json_equal(value, schema["const"]):
        found.append(f"{label} must be {schema['const']!r}")

    if isinstance(value, Mapping):
        _validate_object(schema, value, path, found)
    elif isinstance(value, (list, tuple)):
        _validate_array(schema, value, label, found)
    elif isinstance(value, str):
        if len(value) < schema.get("minLength", 0):
            found.append(f"{label} must have at least {schema['minLength']} characters")
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            found.append(f"{label} must have at most {schema['maxLength']} characters")
        if "pattern" in schema and re.search(schema["pattern"], value) is None:
            found.append(f"{label} must match {schema['pattern']!r}")
    elif _is_number(value):
        # Written as negations so NaN, which compares false to everything, is refused.
        if "minimum" in schema and not value >= schema["minimum"]:
            found.append(f"{label} must be >= {schema['minimum']}")
        if "maximum" in schema and not value <= schema["maximum"]:
            found.append(f"{label} must be <= {schema['maximum']}")
        if "exclusiveMinimum" in schema and not value > schema["exclusiveMinimum"]:
            found.append(f"{label} must be > {schema['exclusiveMinimum']}")
        if "exclusiveMaximum" in schema and not value < schema["exclusiveMaximum"]:
            found.append(f"{label} must be < {schema['exclusiveMaximum']}")


def _validate_object(
    schema: Mapping[str, Any], value: Mapping[str, Any], path: str, found: list[str]
) -> None:
    prefix = f"{path}." if path else ""
    for name in schema.get("required", ()):
        if name not in value:
            found.append(f"{prefix}{name} is required")
    properties = schema.get("properties", {})
    additional = schema.get("additionalProperties", True)
    for name, item in value.items():
        _validate(properties.get(name, additional), item, f"{prefix}{name}", found)


def _validate_array(
    schema: Mapping[str, Any], value: list[Any] | tuple[Any, ...], label: str, found: list[str]
) -> None:
    if len(value) < schema.get("minItems", 0):
        found.append(f"{label} must have at least {schema['minItems']} items")
    if "maxItems" in schema and len(value) > schema["maxItems"]:
        found.append(f"{label} must have at most {schema['maxItems']} items")
    if schema.get("uniqueItems") and any(
        json_equal(item, other) for index, item in enumerate(value) for other in value[:index]
    ):
        found.append(f"{label} must not contain duplicates")
    if "items" in schema:
        for index, item in enumerate(value):
            _validate(schema["items"], item, f"{label}[{index}]", found)
