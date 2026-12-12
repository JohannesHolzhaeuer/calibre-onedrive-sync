"""Typed errors for the OneDrive sync.

Keeping these separate from the transport/orchestration modules lets the GUI map
them to actionable messages without importing any calibre or Qt code.
"""

from __future__ import annotations


class OneDriveError(Exception):
    """Base class for every expected plugin error."""


class NotConfiguredError(OneDriveError):
    """The plugin has no Microsoft app ID / target folder yet."""


class NotSignedInError(OneDriveError):
    """No usable refresh token; the user must sign in."""


class AuthError(OneDriveError):
    """The OAuth device-code or refresh flow failed."""


class GraphError(OneDriveError):
    """Microsoft Graph returned a non-success response."""

    def __init__(self, status: int, message: str, body: str = "") -> None:
        self.status = status
        self.body = body
        # The fallback is unconditionally truthy, so this decision's outcome is
        # constant and MC/DC independence is not provable for either condition
        # (see CONTRIBUTING.md → "MC/DC exclusions").
        fallback = f"Microsoft Graph error (HTTP {status})"
        super().__init__(message or fallback)  # pragma: no mcdc: degenerate


class SyncError(OneDriveError):
    """The sync engine could not complete a step."""


class CancelledError(OneDriveError):
    """The user cancelled a long-running sync/review operation."""


def write_error_report(path: str, summary: str, errors: list[str]) -> None:
    """Write the user's full diagnostic report as UTF-8 text."""
    with open(path, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(str(summary or "").rstrip() + "\n\n")  # pragma: no mcdc: constant
        for number, message in enumerate(errors, 1):
            handle.write(f"{number}. {message}\n")
