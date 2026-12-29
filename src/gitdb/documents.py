"""Transport independent document helpers shared by the sync and async clients."""

from __future__ import annotations

import base64
import json
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

from .errors import ValidationError

__all__ = [
    "Document",
    "utcnow",
    "dump_document",
    "encode_document",
    "decode_document",
    "loads_document",
    "with_metadata",
    "json_equal",
    "BLOB_MODE",
    "METADATA_FIELDS",
]

Document = dict[str, Any]

#: Git file mode used for every document blob.
BLOB_MODE = "100644"

#: The fields GitDb stamps onto every document itself.
METADATA_FIELDS = frozenset({"_id", "_rev", "_created_at", "_updated_at"})


def utcnow() -> str:
    """Return the current time as an RFC 3339 UTC timestamp."""
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def dump_document(document: Mapping[str, Any]) -> bytes:
    """Serialise ``document`` to the exact bytes stored in the repository."""
    payload = json.dumps(document, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
    return payload.encode("utf-8")


def encode_document(document: Mapping[str, Any]) -> str:
    """Serialise ``document`` and base64-encode it for the GitHub API."""
    return base64.b64encode(dump_document(document)).decode("ascii")


def loads_document(raw: str | bytes, path: str | None = None) -> Document:
    """Parse stored JSON, rejecting anything that is not an object."""
    text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
    try:
        data = json.loads(text)
    except ValueError as exc:
        where = f" at {path}" if path else ""
        raise ValidationError(f"stored document{where} is not valid JSON: {exc}") from exc
    if not isinstance(data, dict):
        where = f" at {path}" if path else ""
        raise ValidationError(f"stored document{where} is not a JSON object")
    return data


def decode_document(content: str, path: str | None = None) -> Document:
    """Decode a base64 ``content`` field returned by the GitHub API."""
    return loads_document(base64.b64decode(content), path)


def with_metadata(
    doc_id: str,
    document: Mapping[str, Any],
    existing: Mapping[str, Any] | None = None,
) -> Document:
    """Stamp ``_id``, ``_created_at``, ``_updated_at`` and ``_rev`` onto a document."""
    if not isinstance(document, Mapping):
        raise ValidationError("document must be a mapping")
    now = utcnow()
    merged: Document = dict(document)
    merged["_id"] = doc_id
    merged["_created_at"] = (existing or {}).get("_created_at") or merged.get("_created_at") or now
    merged["_updated_at"] = now
    previous_rev = (existing or {}).get("_rev")
    merged["_rev"] = int(previous_rev) + 1 if isinstance(previous_rev, int) else 1
    return merged


def json_equal(left: Any, right: Any) -> bool:
    """Compare two values the way JSON does.

    Unlike ``==``, a boolean never equals a number; ``1`` still equals ``1.0``.
    """
    if isinstance(left, bool) or isinstance(right, bool):
        return left is right
    if isinstance(left, Mapping) and isinstance(right, Mapping):
        return left.keys() == right.keys() and all(
            json_equal(value, right[key]) for key, value in left.items()
        )
    if isinstance(left, (list, tuple)) and isinstance(right, (list, tuple)):
        return len(left) == len(right) and all(map(json_equal, left, right))
    return bool(left == right)
