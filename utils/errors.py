"""Application error types shared across all scripts."""

from __future__ import annotations


class EmpowerError(Exception):
    """Base error for Empower API operations."""


class EmpowerLoginError(EmpowerError):
    """Raised when the automated Empower login flow fails."""


class EmpowerConfirmedFailure(EmpowerError):
    """Raised when Empower explicitly confirms that a requested write failed."""


class BiltError(Exception):
    """Base error for Bilt API operations."""


class UnauthorizedError(BiltError):
    """Raised when a protected Bilt API endpoint returns 401."""


class ProtectedStateError(BiltError, EmpowerLoginError):
    """Raised when protected local authentication state is unsafe or unreadable."""


def redacted_http_failure(action: str, status_code: int) -> str:
    """Describe an HTTP failure without reflecting possibly sensitive response content."""
    return f"{action} failed with HTTP {status_code}; response content was redacted."
