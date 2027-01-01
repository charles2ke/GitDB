"""The JSON Schema subset, without any client."""

from __future__ import annotations

from typing import Any

import pytest

from gitdb import Schema, ValidationError


@pytest.mark.parametrize(
    ("rule", "good", "bad"),
    [
        ({"type": "integer"}, [1, 1.0], [True, 1.5, "1", None]),
        ({"type": ["string", "null"]}, ["", None], [0]),
        ({"enum": [1, "a"]}, [1, "a"], [True, "b"]),
        ({"const": {"a": [1]}}, [{"a": [1]}], [{"a": [2]}]),
        ({"minimum": 1, "maximum": 2}, [1, 2, "text"], [0, 3, float("nan")]),
        ({"exclusiveMinimum": 1, "exclusiveMaximum": 3}, [2], [1, 3]),
        ({"minLength": 2, "maxLength": 3}, ["ab", "abc"], ["a", "abcd"]),
        ({"pattern": "^a"}, ["ab"], ["ba"]),
        ({"minItems": 1, "maxItems": 2, "items": {"type": "string"}}, [["a"]], [[], [1]]),
        ({"uniqueItems": True}, [[1, True, "1"]], [[1, 1.0]]),
        (
            {"properties": {"a": {}}, "additionalProperties": False, "required": ["a"]},
            [{"a": 1}],
            [{}, {"a": 1, "b": 2}],
        ),
    ],
)
def test_keywords(rule: dict[str, Any], good: list[Any], bad: list[Any]) -> None:
    schema = Schema({"properties": {"field": rule}})
    assert [value for value in good if schema.errors({"field": value})] == []
    assert [value for value in bad if not schema.errors({"field": value})] == []


def test_every_violation_is_reported_with_its_path() -> None:
    schema = Schema(
        {
            "required": ["email"],
            "properties": {"tags": {"items": {"properties": {"n": {"type": "number"}}}}},
        }
    )
    with pytest.raises(ValidationError) as caught:
        schema.validate({"_id": "x", "tags": [{"n": 1}, {"n": "x"}]}, "users/x")
    assert str(caught.value) == (
        "users/x violates its schema: email is required; tags[1].n must be of type number"
    )


def test_managed_fields_are_ignored() -> None:
    Schema({"additionalProperties": False}).validate({"_id": "a", "_rev": 1, "_created_at": ""})


@pytest.mark.parametrize(
    "definition",
    [
        {"$ref": "#/x"},
        {"properties": {"a": {"format": "email"}}},
        {"type": "text"},
        {"required": "name"},
        {"required": ["_id"]},
        {"minLength": -1},
        {"pattern": "("},
        {"items": 3},
        [],
    ],
)
def test_unusable_schemas_are_refused(definition: Any) -> None:
    with pytest.raises(ValidationError):
        Schema(definition)
