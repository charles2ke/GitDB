"""GitDb - use a GitHub repository as a lightweight document database."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from .auth import InstallationTokenAuth
from .batch import Batch, Transaction, Writer
from .cache import Cache, CacheEntry, MemoryCache, NullCache
from .client import Collection, GitDb, Page, TreeEntry
from .derived import CollectionConfig
from .diff import (
    MISSING,
    Diff,
    DocumentChange,
    FieldChange,
    MergeConflict,
    MergeResult,
)
from .errors import (
    AuthError,
    ConflictError,
    GitDbError,
    MergeConflictError,
    NotFoundError,
    RateLimitError,
    ValidationError,
)
from .excel import write_workbook, write_xlsx
from .formats import from_csv, from_json, write_csv, write_json
from .http import DEFAULT_API_URL, DEFAULT_RAW_URL, GitHubClient
from .ids import new_id, new_uuid, validate_id
from .query import AsyncQuery, Query
from .ratelimit import RateLimit
from .schema import Schema
from .sources import (
    from_dbapi,
    from_mongo,
    from_records,
    from_sql,
    normalize_record,
    normalize_value,
)

if TYPE_CHECKING:  # pragma: no cover - import cycle free type hints
    from .aio import AsyncBatch, AsyncCollection, AsyncGitDb, AsyncTransaction, AsyncWriter

__version__ = "0.2.0"

__all__ = [
    "GitDb",
    "Collection",
    "AsyncGitDb",
    "AsyncCollection",
    "AsyncBatch",
    "AsyncWriter",
    "AsyncTransaction",
    "Batch",
    "Writer",
    "Transaction",
    "Page",
    "TreeEntry",
    "CollectionConfig",
    "Schema",
    "Query",
    "AsyncQuery",
    "MISSING",
    "Diff",
    "DocumentChange",
    "FieldChange",
    "MergeConflict",
    "MergeResult",
    "GitHubClient",
    "Cache",
    "CacheEntry",
    "MemoryCache",
    "NullCache",
    "RateLimit",
    "InstallationTokenAuth",
    "GitDbError",
    "NotFoundError",
    "ConflictError",
    "MergeConflictError",
    "RateLimitError",
    "AuthError",
    "ValidationError",
    "write_xlsx",
    "write_workbook",
    "write_csv",
    "write_json",
    "from_csv",
    "from_json",
    "from_dbapi",
    "from_sql",
    "from_mongo",
    "from_records",
    "normalize_record",
    "normalize_value",
    "new_id",
    "new_uuid",
    "validate_id",
    "DEFAULT_API_URL",
    "DEFAULT_RAW_URL",
    "__version__",
]

#: The asyncio client lives behind the optional ``async`` extra, so it is only
#: imported when actually asked for. ``pip install "gitdb-py[async]"``.
_ASYNC_EXPORTS = {"AsyncGitDb", "AsyncCollection", "AsyncBatch", "AsyncWriter", "AsyncTransaction"}


def __getattr__(name: str) -> Any:
    if name in _ASYNC_EXPORTS:
        from . import aio

        return getattr(aio, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
