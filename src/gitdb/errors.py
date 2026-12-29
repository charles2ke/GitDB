"""Exception hierarchy for GitDb."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover - typing only
    from .diff import MergeConflict

__all__ = [
    "GitDbError",
    "NotFoundError",
    "ConflictError",
    "MergeConflictError",
    "RateLimitError",
    "AuthError",
    "ValidationError",
]


class GitDbError(Exception):
    """Base class for every error raised by GitDb."""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.status = status


class NotFoundError(GitDbError):
    """A document, collection or repository path does not exist."""


class ConflictError(GitDbError):
    """A write failed because the stored blob sha changed concurrently."""


class MergeConflictError(ConflictError):
    """Both sides of a merge changed the same thing in different ways.

    ``conflicts`` lists every clash with its ``base``, ``ours`` and ``theirs``
    values. Nothing was written.
    """

    def __init__(self, conflicts: Sequence[MergeConflict]) -> None:
        self.conflicts = tuple(conflicts)
        shown = "; ".join(str(conflict) for conflict in self.conflicts[:5])
        if len(self.conflicts) > 5:
            shown += f"; and {len(self.conflicts) - 5} more"
        super().__init__(f"{len(self.conflicts)} merge conflict(s): {shown}")


class RateLimitError(GitDbError):
    """The GitHub API rate limit was exhausted and retries were exhausted too.

    ``remaining`` and ``reset`` mirror the ``X-RateLimit-*`` headers, so callers
    can decide how long to pause before trying again.
    """

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        retry_after: float | None = None,
        remaining: int | None = None,
        reset: float | None = None,
    ) -> None:
        super().__init__(message, status=status)
        self.retry_after = retry_after
        self.remaining = remaining
        self.reset = reset

    @property
    def reset_at(self) -> datetime | None:
        """The moment the rate limit window resets, as an aware UTC datetime."""
        if self.reset is None:
            return None
        return datetime.fromtimestamp(self.reset, tz=UTC)


class AuthError(GitDbError):
    """Authentication or authorization failed (or a write in read-only mode)."""


class ValidationError(GitDbError):
    """User supplied input (id, document, collection name) is invalid."""
