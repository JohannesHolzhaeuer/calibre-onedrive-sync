"""Opt-in live smoke tests against Microsoft Graph.

The normal suite must never contact Microsoft, so this module skips itself
unless ``ONEDRIVE_SYNC_LIVE_TESTS=1`` is set. Even then it needs

* the interpreter can see a real calibre install (the headless shims in
  ``tests/`` are not enough), and
* ``ONEDRIVE_SYNC_LIVE_REFRESH_TOKEN`` — a refresh token for a **disposable**
  test account, obtained out of band with the plugin's own device-code flow, and
* ``ONEDRIVE_SYNC_LIVE_FOLDER`` — an existing, **empty**, dedicated folder in
  that account's own OneDrive, e.g. ``/onedrive-sync-live``.

The test signs in by refreshing that token, then lists, uploads, downloads and
deletes exactly one uniquely named text file inside that folder. It never lists
or deletes anything else, never uses ``clear_backup`` and never touches a
calibre library. An empty folder is mandatory: pointing the test at a folder
that holds files fails instead of writing into it, so a real backup cannot be
mistaken for the test folder. See ``CONTRIBUTING.md`` for setup and cautions.
"""

from __future__ import annotations

import importlib.machinery
import os
import uuid

import pytest

from onedrive_sync.common.auth import AuthManager
from onedrive_sync.common.defaults import DEFAULT_CLIENT_ID
from onedrive_sync.common.errors import GraphError
from onedrive_sync.common.graph import GraphClient
from onedrive_sync.common.models import RemoteItem

GATE_ENV = "ONEDRIVE_SYNC_LIVE_TESTS"
REFRESH_TOKEN_ENV = "ONEDRIVE_SYNC_LIVE_REFRESH_TOKEN"
FOLDER_ENV = "ONEDRIVE_SYNC_LIVE_FOLDER"
CLIENT_ID_ENV = "ONEDRIVE_SYNC_LIVE_CLIENT_ID"

SMOKE_FILE_PREFIX = "onedrive-sync-live-smoke"
PAYLOAD = b"calibre-onedrive-sync live smoke test\n"


def _env(name: str) -> str:
    """Read an environment variable with whitespace stripped."""
    return (os.environ.get(name) or "").strip()


def _calibre_available() -> bool:
    """True when a real calibre package is importable from disk.

    ``tests/conftest.py`` injects headless calibre stand-ins into
    ``sys.modules`` for the unit tests, so ``import calibre`` cannot tell a real
    install from those shims. ``PathFinder`` searches the filesystem only and
    therefore ignores them.
    """
    return importlib.machinery.PathFinder.find_spec("calibre") is not None


def _skip_reason() -> str | None:
    """Explain why the live tests do not run, or ``None`` when they can."""
    if _env(GATE_ENV) != "1":
        return (
            "live Microsoft Graph smoke tests are opt-in; set "
            f"{GATE_ENV}=1 and follow CONTRIBUTING.md to run them"
        )
    if not _calibre_available():
        return (
            "live smoke tests need a real calibre install; calibre is not "
            "importable in this interpreter (the tests/ shims are not enough)"
        )
    missing = [name for name in (REFRESH_TOKEN_ENV, FOLDER_ENV) if not _env(name)]
    if missing:
        return f"live smoke tests need {', '.join(missing)} to be set"
    return None


_SKIP_REASON = _skip_reason()

#: Skipped at collection, so a normal run never constructs a client or opens a
#: socket; ``-ra`` shows the reason at the end of the run.
pytestmark = pytest.mark.skipif(_SKIP_REASON is not None, reason=_SKIP_REASON or "")


class _MemoryTokenStore:
    """Keep the refresh token in memory so a rotated token is not lost.

    Nothing is written to disk or to calibre's configuration; the token comes
    from the environment for the duration of the process only.
    """

    def __init__(self, refresh_token: str) -> None:
        self._token = refresh_token

    def get(self) -> str:
        return self._token

    def set(self, token: str) -> None:
        self._token = token

    def clear(self) -> None:
        self._token = ""


@pytest.fixture(scope="module")
def live_client() -> GraphClient:
    """A Graph client whose first request performs a real token refresh."""
    client_id = _env(CLIENT_ID_ENV) or DEFAULT_CLIENT_ID
    auth = AuthManager(client_id, _MemoryTokenStore(_env(REFRESH_TOKEN_ENV)))
    # Exchange the refresh token before the test starts: a dead or revoked
    # token fails here with the identity platform's own message.
    auth.get_access_token()
    return GraphClient(auth)


@pytest.fixture(scope="module")
def live_folder(live_client: GraphClient) -> tuple[str, RemoteItem]:
    """Resolve the disposable folder and prove it is safe to write into."""
    path = _env(FOLDER_ENV)
    if not path.startswith("/"):
        path = f"/{path}"
    if not path.strip("/"):
        pytest.fail(f"{FOLDER_ENV} must name a dedicated subfolder; the drive root is never used.")

    drives = live_client.list_drives()
    if len(drives) != 1 or not drives[0].id:
        pytest.fail(
            "Could not resolve the signed-in user's own OneDrive drive; check "
            f"{REFRESH_TOKEN_ENV} and that the account has OneDrive."
        )
    drive_id = drives[0].id

    try:
        folder = live_client.get_item_by_path(drive_id, path)
    except GraphError as exc:
        pytest.fail(f"{FOLDER_ENV}={path!r} does not resolve in OneDrive: {exc}")
    if not folder.is_folder:
        pytest.fail(f"{FOLDER_ENV}={path!r} is not a folder.")

    existing = live_client.list_children(drive_id, folder.id)
    if existing:
        names = ", ".join(sorted(child.name for child in existing)[:10])
        pytest.fail(
            f"{FOLDER_ENV}={path!r} must be an empty, dedicated test folder, but it "
            f"contains {len(existing)} item(s): {names}. Refusing to touch it."
        )
    return drive_id, folder


def test_live_graph_sign_in_list_upload_download_delete(
    live_client: GraphClient,
    live_folder: tuple[str, RemoteItem],
    tmp_path,
) -> None:
    """Round-trip one unique small file through the dedicated folder."""
    drive_id, folder = live_folder

    profile = live_client.get_me()
    assert profile.get("displayName") or profile.get("userPrincipalName")

    name = f"{SMOKE_FILE_PREFIX}-{uuid.uuid4().hex}.txt"
    source = tmp_path / name
    source.write_bytes(PAYLOAD)

    uploaded: RemoteItem | None = None
    try:
        uploaded = live_client.upload_file(drive_id, folder.id, name, str(source))
        assert uploaded.id
        assert uploaded.name == name

        listing = live_client.list_children(drive_id, folder.id)
        assert [child.name for child in listing] == [name]

        target = tmp_path / "downloaded.txt"
        live_client.download(drive_id, uploaded.id, str(target))
        assert target.read_bytes() == PAYLOAD
    finally:
        # Delete only the item this test uploaded; never clean up by listing.
        if uploaded is not None:
            live_client.delete_item(drive_id, uploaded.id)

    assert live_client.list_children(drive_id, folder.id) == []
