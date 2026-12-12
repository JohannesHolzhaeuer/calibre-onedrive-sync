"""Persistent settings and refresh-token storage for the OneDrive sync.

This module is the single source of truth for stored configuration. It is
GUI-free: it may import ``calibre.utils.config`` (JSONConfig) and calibre's
keyring helper, but must NOT import ``qt`` or ``calibre.gui2``.

The refresh token is a secret. It is stored in the platform keyring when
available and only falls back to calibre's JSON config when the keyring is not
usable. The short-lived access token is never persisted.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, fields

from .auth import TokenStore
from .defaults import DEFAULT_CLIENT_ID

try:
    from calibre.utils.config import JSONConfig
except ImportError:  # pragma: no cover - only hit outside the calibre runtime
    JSONConfig = None  # type: ignore[assignment,misc]

#: JSONConfig root key for this plugin's settings.
_PLUGIN_KEY = "plugins/onedrive_sync"
_REFRESH_TOKEN_KEY = "onedrive_sync.refresh_token"

EXPORT_FORMATS = ("epub_or_pdf", "epub", "pdf", "azw3", "mobi", "fb2", "cbz", "txt")
DEFAULT_EXPORT_FORMAT = "epub_or_pdf"
DEFAULT_SYNC_INTERVAL = 15
MIN_SYNC_INTERVAL = 1
MAX_SYNC_INTERVAL = 1440

#: Graph throttles per account, not per file, so a few uploads at once scale
#: almost linearly. Above ~8 the service starts answering 429/503.
DEFAULT_UPLOAD_WORKERS = 3
MIN_UPLOAD_WORKERS = 1
MAX_UPLOAD_WORKERS = 8


@dataclass
class Settings:
    """User-visible configuration for the OneDrive sync."""

    client_id: str = DEFAULT_CLIENT_ID
    account_name: str = ""
    drive_id: str = ""
    folder_id: str = ""
    folder_path: str = ""
    folder_name: str = ""
    #: Legacy configuration fields, kept so old settings still load. The plugin
    #: now uploads directly into the selected folder and never scans, downloads
    #: or uploads the library by itself; only a freshly added book is uploaded
    #: straight away (see ``auto_upload_new_books``).
    export_subfolder: str = "Calibre Export"
    export_directly: bool = False
    export_format: str = DEFAULT_EXPORT_FORMAT
    #: Concurrent uploads of a bulk action; 1 is the plain sequential pass.
    upload_workers: int = DEFAULT_UPLOAD_WORKERS
    #: Upload a book as soon as calibre adds it (the only automatic path).
    auto_upload_new_books: bool = True
    #: Download unmatched EPUB/PDF files temporarily to improve matching.
    remote_metadata_scan: bool = True
    import_enabled: bool = True
    export_enabled: bool = True
    auto_sync: bool = True
    sync_interval_minutes: int = DEFAULT_SYNC_INTERVAL
    debug: bool = False

    def as_dict(self) -> dict:
        """Return the settings as a plain JSON-serialisable dict."""
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict | None) -> Settings:
        """Build settings from a possibly partial/legacy dict."""
        data = data or {}  # pragma: no mcdc: constant
        values: dict = {}
        for field in fields(cls):
            default = field.default
            value = data.get(field.name, default)
            if isinstance(default, bool):
                values[field.name] = bool(value)
            elif isinstance(default, int):
                try:
                    values[field.name] = int(value)
                except (TypeError, ValueError):
                    values[field.name] = default
            elif isinstance(default, str):
                values[field.name] = default if value is None else str(value)
            else:  # pragma: no cover - every current field is bool/int/str
                values[field.name] = value
        settings = cls(**values)
        settings.sync_interval_minutes = max(
            MIN_SYNC_INTERVAL, min(MAX_SYNC_INTERVAL, settings.sync_interval_minutes)
        )
        settings.upload_workers = min(
            MAX_UPLOAD_WORKERS, max(MIN_UPLOAD_WORKERS, settings.upload_workers)
        )
        if settings.export_format not in EXPORT_FORMATS:
            settings.export_format = DEFAULT_EXPORT_FORMAT
        return settings


DEFAULTS = Settings().as_dict()

#: Preferences that belong to one calibre library/destination combination.
#: Account credentials and the debug flag remain shared between libraries.
_LIBRARY_PROFILE_FIELDS = frozenset(
    {
        "drive_id",
        "folder_id",
        "folder_path",
        "folder_name",
        "export_format",
        "upload_workers",
        "auto_upload_new_books",
        "remote_metadata_scan",
    }
)
_LIBRARY_PROFILES_KEY = "library_profiles"
_ACTIVE_LIBRARY_ID = ""


def _make_prefs():
    """Build the plugin's JSONConfig store, or ``None`` outside calibre.

    Split out of the module body so the import-time branch can be called in
    tests: inside calibre the store is always built, while headless tests run
    without ``calibre.utils.config`` and exercise both outcomes directly.
    """
    if JSONConfig is None:
        return None
    store = JSONConfig(_PLUGIN_KEY)
    for key, value in DEFAULTS.items():
        store.defaults[key] = value
    return store


prefs = _make_prefs()


def activate_library(library_id: str) -> None:
    """Select the library whose persisted profile subsequent calls should use.

    calibre has one active library per GUI. Keeping that context here lets the
    automatic-upload callbacks, configuration dialog and toolbar action all
    load the same profile without duplicating path bookkeeping at every call.
    An empty id keeps the legacy, unscoped behaviour used outside calibre.
    """
    global _ACTIVE_LIBRARY_ID
    _ACTIVE_LIBRARY_ID = str(library_id or "")  # pragma: no mcdc: constant


def active_library_id() -> str:
    """The calibre library selected for configuration/state operations."""
    return _ACTIVE_LIBRARY_ID


def _library_profiles() -> tuple[dict, bool]:
    if prefs is None:
        return {}, False
    try:
        profiles = prefs.get(_LIBRARY_PROFILES_KEY, {}) or {}  # pragma: no mcdc: constant
    except Exception:  # noqa: BLE001 - corrupt optional state falls back safely
        return {}, False
    if not isinstance(profiles, dict):
        return {}, False
    return profiles, bool(profiles)


def load_settings() -> Settings:
    """Load global settings plus the active calibre library's profile.

    An installation upgrading from the old single-profile layout has no
    ``library_profiles`` map yet. Its existing settings are therefore used as
    a migration default once. After any profile is saved, other libraries start
    with no destination instead of silently inheriting another library's books.
    """
    if prefs is None:
        return Settings.from_dict(DEFAULTS)
    data = {key: prefs.get(key, default) for key, default in DEFAULTS.items()}
    profiles, has_profiles = _library_profiles()
    if _ACTIVE_LIBRARY_ID and has_profiles:
        profile = profiles.get(_ACTIVE_LIBRARY_ID) or {}  # pragma: no mcdc: constant
        if isinstance(profile, dict):
            data.update({key: value for key, value in profile.items() if key in data})
        if _ACTIVE_LIBRARY_ID not in profiles:
            for key in _LIBRARY_PROFILE_FIELDS:
                data[key] = DEFAULTS[key]
            data.update(drive_id="", folder_id="", folder_path="", folder_name="")
    if not str(data.get("client_id") or "").strip():
        data["client_id"] = DEFAULT_CLIENT_ID
    return Settings.from_dict(data)


def save_settings(settings: Settings) -> None:
    """Persist global options and the active library's destination profile."""
    if prefs is None:
        return
    values = settings.as_dict()
    for key, value in values.items():
        if not _ACTIVE_LIBRARY_ID or key not in _LIBRARY_PROFILE_FIELDS:
            prefs.set(key, value)
    if not _ACTIVE_LIBRARY_ID:
        return
    profiles, _present = _library_profiles()
    profiles[_ACTIVE_LIBRARY_ID] = {
        key: values[key] for key in _LIBRARY_PROFILE_FIELDS if key in values
    }
    prefs.set(_LIBRARY_PROFILES_KEY, profiles)


def is_configured(settings: Settings | None = None) -> bool:
    """True when the app ID and target folder are selected."""
    current = settings if settings is not None else load_settings()
    return bool(current.client_id.strip() and current.drive_id and current.folder_id)


# -- refresh-token storage --------------------------------------------------


def _keyring():
    try:
        from calibre.utils import keyring

        return keyring
    except Exception:  # noqa: BLE001 - keyring is best-effort
        return None


def get_refresh_token() -> str:
    """Return the stored refresh token (keyring first, JSON fallback)."""
    ring = _keyring()
    if ring is not None:
        try:
            token = ring.prefs.get(_REFRESH_TOKEN_KEY, "")
            if token:
                return str(token)
        except Exception:  # noqa: BLE001
            pass
    if prefs is not None:
        try:
            return str(prefs.get("refresh_token", "") or "")  # pragma: no mcdc: constant
        except Exception:  # noqa: BLE001 - a corrupt value means "signed out"
            return ""
    return ""


def set_refresh_token(token: str) -> None:
    """Persist the refresh token, preferring the platform keyring."""
    token = token or ""  # pragma: no mcdc: constant
    stored_in_keyring = False
    ring = _keyring()
    if ring is not None:
        try:
            if token:
                ring.prefs[_REFRESH_TOKEN_KEY] = token
            else:
                ring.prefs.pop(_REFRESH_TOKEN_KEY, None)
            stored_in_keyring = True
        except Exception:  # noqa: BLE001
            stored_in_keyring = False
    if prefs is not None:
        prefs.set("refresh_token", "" if stored_in_keyring else token)


def clear_refresh_token() -> None:
    """Forget the persisted refresh token."""
    set_refresh_token("")


class ConfigTokenStore(TokenStore):
    """TokenStore backed by calibre's keyring/JSON config."""

    def get(self) -> str:
        return get_refresh_token()

    def set(self, token: str) -> None:
        set_refresh_token(token)

    def clear(self) -> None:
        clear_refresh_token()
