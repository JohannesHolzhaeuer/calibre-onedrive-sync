"""Microsoft Graph client for OneDrive (standard library only).

Supports the pieces the sync needs:

* fetch the signed-in user's drive and list folder children,
* streamed downloads,
* simple uploads and chunked upload sessions for large books.

Authentication is delegated to :class:`common.auth.AuthManager`; this module
never touches tokens except to put them in the ``Authorization`` header.
"""

from __future__ import annotations

import email.utils
import os
import random
import time
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from urllib.parse import quote

from .auth import AuthManager
from .errors import GraphError
from .http import Downloader, HttpError, Transport, download_file, request_json
from .models import DriveInfo, RemoteItem

GRAPH_BASE = "https://graph.microsoft.com/v1.0"
SIMPLE_UPLOAD_LIMIT = 4 * 1024 * 1024
UPLOAD_CHUNK_SIZE = 10 * 1024 * 1024
#: Graph is slow on the first request after a token refresh and on large folders,
#: so reads get more time than the generic transport default.
GRAPH_TIMEOUT = 60
#: How many times one request (or one upload chunk) may be attempted in total.
TRANSPORT_RETRIES = 3
CHUNK_RETRIES = 3
#: HTTP statuses that say "try again later" rather than "this request is wrong".
RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
#: Methods that are safe to repeat when the transport itself fails or Graph asks
#: for a retry. ``POST`` is excluded (a retried create-upload-session or a second
#: import would duplicate work) and so is an unguarded ``PUT``: a new-file upload
#: with ``conflict="rename"`` must never be retried blindly, because the first
#: attempt may already have created the file.
RETRIABLE_METHODS = frozenset({"GET", "HEAD", "OPTIONS", "DELETE", "PATCH"})
#: Exponential backoff, capped so one dead endpoint cannot stall a pass forever.
BACKOFF_BASE = 1.0
BACKOFF_MAX = 30.0
#: A Retry-After header is honoured, but not for longer than this.
RETRY_AFTER_MAX = 120.0


def backoff_delay(
    attempt: int,
    *,
    base: float = BACKOFF_BASE,
    cap: float = BACKOFF_MAX,
    jitter: float = 1.0,
) -> float:
    """Delay before retry number ``attempt`` (1-based), with jitter.

    ``jitter`` is a value in ``0..1``: ``1`` is the full exponential delay and
    ``0`` halves it. Tests inject a fixed value (or the client's jitter callable)
    so waits are deterministic instead of random.
    """
    step = max(1, int(attempt))
    delay = min(float(cap), float(base) * (2 ** (step - 1)))
    factor = 0.5 + 0.5 * min(1.0, max(0.0, float(jitter)))
    return delay * factor


def _header(headers: dict | None, name: str) -> object | None:
    wanted = name.casefold()
    if not headers:
        return None
    for key, value in headers.items():
        if str(key).casefold() == wanted:
            return value
    return None


def _retry_after(exc: HttpError) -> float | None:
    """Seconds Graph asked us to wait, from a numeric or HTTP-date header."""
    raw = _header(exc.headers, "Retry-After")
    if raw is None:
        return None
    text = str(raw).strip()
    if not text:
        return None
    try:
        seconds = float(text)
    except ValueError:
        try:
            when = email.utils.parsedate_to_datetime(text)
        except (TypeError, ValueError):
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        seconds = (when - datetime.now(UTC)).total_seconds()
    return max(0.0, seconds)


def _is_transient(exc: HttpError) -> bool:
    return exc.status == 0 or exc.status in RETRY_STATUSES


def _is_retriable(exc: HttpError, method: str, *, idempotent: bool = False) -> bool:
    """True when retrying ``method`` after ``exc`` cannot duplicate a change."""
    if method.upper() not in RETRIABLE_METHODS and not idempotent:
        return False
    return _is_transient(exc)


def _next_range_start(payload: dict) -> int | None:
    """Start offset of the first ``nextExpectedRanges`` entry, if any."""
    ranges = payload.get("nextExpectedRanges")
    if not ranges:
        return None
    try:
        return max(0, int(str(ranges[0]).split("-", 1)[0]))
    except (TypeError, ValueError):
        return None


def _is_chunk_retriable(exc: HttpError) -> bool:
    """A chunk may be retried after a transport hiccup or a range mismatch."""
    return _is_transient(exc) or exc.status == 416


def _quote(value: str) -> str:
    return quote(str(value), safe="")


def _item_url(drive_id: str, item_id: str) -> str:
    return f"{GRAPH_BASE}/drives/{_quote(drive_id)}/items/{_quote(item_id)}"


def _children_url(drive_id: str, item_id: str | None) -> str:
    if item_id:
        return f"{_item_url(drive_id, item_id)}/children"
    return f"{GRAPH_BASE}/drives/{_quote(drive_id)}/root/children"


def _root_url(drive_id: str, path: str) -> str:
    """Address an item by its plain path, e.g. ``/Books/index.json``.

    Book file names contain spaces and brackets, so the path is percent-encoded
    while the separators stay readable.
    """
    clean = (str(path) if path else "").strip()
    if not clean.startswith("/"):
        clean = f"/{clean}"
    return f"{GRAPH_BASE}/drives/{_quote(drive_id)}/root:{quote(clean, safe='/')}:"


def drive_from_json(data: dict) -> DriveInfo:
    """Build a :class:`DriveInfo` from a Graph drive payload."""
    owner = ""
    owner_data = data.get("owner")
    user = owner_data.get("user") if owner_data else None
    if user:
        display = user.get("displayName") or user.get("email")
        owner = str(display) if display else ""
    return DriveInfo(
        id=str(data.get("id", "")),
        name=str(data.get("name", "")),
        drive_type=str(data.get("driveType", "")),
        owner=owner,
    )


def _first(*values: object) -> object:
    """The first value that is not empty, else the last one (its default)."""
    for value in values:
        if value:
            return value
    return values[-1]


def remote_from_json(data: dict, drive_id: str) -> RemoteItem:
    """Build a :class:`RemoteItem`, resolving shortcuts (``remoteItem``)."""
    remote = data.get("remoteItem")
    source = remote if remote else data
    parent_data = source.get("parentReference")
    if not parent_data and source is not data:
        # A shortcut carries its real location in its own parentReference;
        # the wrapper's is a fallback for payloads that omit it.
        parent_data = data.get("parentReference")
    parent = parent_data if parent_data else {}
    resolved_drive = str(parent.get("driveId") or drive_id)
    is_folder = "folder" in source
    file_data = source.get("file")
    if not file_data:
        file_data = {}
    return RemoteItem(
        id=str(_first(source.get("id"), data.get("id"), "")),
        name=str(_first(data.get("name"), source.get("name"), "")),
        drive_id=resolved_drive,
        parent_id=str(parent.get("id", "")),
        path=str(parent.get("path", "")),
        size=int(_first(source.get("size"), data.get("size"), 0)),
        e_tag=str(_first(source.get("eTag"), data.get("eTag"), "")),
        c_tag=str(_first(source.get("cTag"), data.get("cTag"), "")),
        last_modified=str(source.get("lastModifiedDateTime", "")),
        is_folder=is_folder,
        deleted=data.get("deleted") is not None,
        mime_type=str(file_data.get("mimeType", "")),
        web_url=str(_first(source.get("webUrl"), data.get("webUrl"), "")),
    )


class GraphClient:
    """Thin, testable wrapper around the Microsoft Graph REST API."""

    def __init__(
        self,
        auth: AuthManager,
        *,
        transport: Transport | None = None,
        downloader: Downloader | None = None,
        sleep: Callable[[float], None] | None = None,
        jitter: Callable[[], float] | None = None,
    ) -> None:
        self.auth = auth
        self._transport = transport
        self._downloader = downloader
        self._sleep = sleep
        self._jitter = jitter or random.random  # pragma: no mcdc: degenerate

    # -- low-level requests -------------------------------------------------

    def _headers(self, extra: dict | None = None) -> dict:
        headers = {
            "Authorization": f"Bearer {self.auth.get_access_token()}",
            "Accept": "application/json",
        }
        if extra:
            headers.update(extra)
        return headers

    def _url(self, path_or_url: str) -> str:
        if path_or_url.startswith("http://") or path_or_url.startswith("https://"):
            return path_or_url
        return f"{GRAPH_BASE}{path_or_url}"

    @staticmethod
    def _error(exc: HttpError) -> GraphError:
        payload = exc.json_body
        error = payload.get("error") if payload else None
        if isinstance(error, dict):
            raw = error.get("message") or error.get("code")
            message = str(raw) if raw else ""
        elif error:
            message = str(error)
        else:
            message = ""
        text = message or str(exc)  # pragma: no mcdc: constant
        return GraphError(exc.status, text, exc.body.decode("utf-8", "replace"))

    def _request(
        self,
        method: str,
        path_or_url: str,
        *,
        data: dict | bytes | None = None,
        headers: dict | None = None,
        retry_auth: bool = True,
        attempt: int = 1,
        idempotent: bool = False,
    ) -> dict:
        try:
            return request_json(
                method,
                self._url(path_or_url),
                headers=self._headers(headers),
                data=data,
                timeout=GRAPH_TIMEOUT,
                transport=self._transport,
            )
        except HttpError as exc:
            if exc.status == 401 and retry_auth:
                self.auth.invalidate()
                self.auth.get_access_token(force=True)
                return self._request(
                    method,
                    path_or_url,
                    data=data,
                    headers=headers,
                    retry_auth=False,
                    idempotent=idempotent,
                )
            if _is_retriable(exc, method, idempotent=idempotent) and attempt < TRANSPORT_RETRIES:
                self._pause(attempt, retry_after=_retry_after(exc))
                return self._request(
                    method,
                    path_or_url,
                    data=data,
                    headers=headers,
                    retry_auth=retry_auth,
                    attempt=attempt + 1,
                    idempotent=idempotent,
                )
            raise self._error(exc) from exc

    def _pause(self, attempt: int, *, retry_after: float | None = None) -> None:
        """Wait before a retried request; sleep and jitter are injectable for tests."""
        delay = backoff_delay(attempt, jitter=self._jitter())
        if retry_after is not None:
            delay = max(delay, min(RETRY_AFTER_MAX, max(0.0, float(retry_after))))
        (self._sleep or time.sleep)(delay)  # pragma: no mcdc: degenerate

    def get(self, path_or_url: str) -> dict:
        return self._request("GET", path_or_url)

    def post(
        self, path_or_url: str, data: dict | None = None, *, headers: dict | None = None
    ) -> dict:
        return self._request("POST", path_or_url, data=data if data else {}, headers=headers)

    def put_bytes(
        self,
        path_or_url: str,
        data: bytes,
        *,
        content_type: str | None = None,
        if_match: str = "",
    ) -> dict:
        headers = {"Content-Type": content_type} if content_type else {}
        if if_match:
            headers["If-Match"] = if_match
        return self._request(
            "PUT", path_or_url, data=data, headers=headers, idempotent=bool(if_match)
        )

    def _paged(self, path_or_url: str) -> Iterator[list[dict]]:
        """Yield Graph pages without retaining raw responses for the whole folder."""
        url = path_or_url
        while url:
            data = self.get(url)
            values = data.get("value")
            page = list(values) if values else []
            yield page
            next_link = data.get("@odata.nextLink")
            url = str(next_link) if next_link else ""

    # -- drives / folders ---------------------------------------------------

    def get_me(self) -> dict:
        """Return the signed-in user's Graph profile."""
        return self.get("/me")

    def list_drives(self) -> list[DriveInfo]:
        """Return the signed-in user's own OneDrive only."""
        try:
            drive = drive_from_json(self.get("/me/drive"))
        except GraphError:
            return []
        return [drive] if drive.id else []

    def list_children(
        self,
        drive_id: str,
        item_id: str | None = None,
        *,
        on_page: Callable[[list[RemoteItem]], None] | None = None,
    ) -> list[RemoteItem]:
        """List direct children of a folder (``None`` means the drive root)."""
        return list(self.iter_children(drive_id, item_id, on_page=on_page))

    def iter_children(
        self,
        drive_id: str,
        item_id: str | None,
        *,
        on_page: Callable[[list[RemoteItem]], None] | None = None,
    ) -> Iterator[RemoteItem]:
        """Stream direct children one item at a time, with per-page snapshots.

        Graph's raw page dictionaries are yielded and released page by page.
        Callers that only need one pass therefore never pay for both the raw
        response list and its converted ``RemoteItem`` list.
        """
        for entries in self._paged(_children_url(drive_id, item_id)):
            page = [
                item
                for item in (remote_from_json(entry, drive_id) for entry in entries)
                if item.drive_id == drive_id
            ]
            if on_page is not None:
                on_page(page)
            yield from page

    def get_item(self, drive_id: str, item_id: str) -> RemoteItem:
        """Fetch one drive item by id."""
        return remote_from_json(self.get(_item_url(drive_id, item_id)), drive_id)

    def get_item_by_path(self, drive_id: str, path: str) -> RemoteItem:
        """Fetch one drive item by its plain path, e.g. ``/Books/index.json``."""
        return remote_from_json(self.get(_root_url(drive_id, path)), drive_id)

    def get_root_item(self, drive_id: str) -> RemoteItem:
        """Return the drive's root folder item (it has a real item id)."""
        return remote_from_json(
            self.get(f"{GRAPH_BASE}/drives/{_quote(drive_id)}/root"),
            drive_id,
        )

    # -- download / upload --------------------------------------------------

    def download(
        self,
        drive_id: str,
        item_id: str,
        dest_path: str,
        *,
        on_progress: Callable[[int], None] | None = None,
        expected_size: int | None = None,
    ) -> None:
        """Download an item's content to ``dest_path``.

        ``on_progress`` receives bytes downloaded so far (cumulative) and
        ``expected_size`` verifies the finished stream before the file is placed
        at ``dest_path``.
        """
        self._download_url(
            f"{_item_url(drive_id, item_id)}/content",
            dest_path,
            on_progress=on_progress,
            expected_size=expected_size,
        )

    def download_path(
        self,
        drive_id: str,
        path: str,
        dest_path: str,
        *,
        on_progress: Callable[[int], None] | None = None,
        expected_size: int | None = None,
    ) -> None:
        """Download a file addressed by its plain path, e.g. ``/Books/book.epub``."""
        self._download_url(
            f"{_root_url(drive_id, path)}/content",
            dest_path,
            on_progress=on_progress,
            expected_size=expected_size,
        )

    def _download_url(
        self,
        url: str,
        dest_path: str,
        *,
        on_progress: Callable[[int], None] | None = None,
        expected_size: int | None = None,
    ) -> None:
        """Stream ``url`` into ``dest_path``, refreshing the token and retrying.

        A retry starts a fresh ``.part`` file, so the cumulative callback is
        wrapped in a high-water mark: it never reports fewer bytes than before,
        which is what keeps a caller's byte meter from double counting a
        restarted transfer.
        """
        reported = 0

        def report(count: int) -> None:
            # report is only wired up when a callback exists, so ``on_progress``
            # is never None here; the high-water mark is what a retry needs.
            nonlocal reported
            value = max(0, int(count))
            if value <= reported:
                return
            reported = value
            on_progress(value)

        attempt = 1
        auth_retried = False
        while True:  # pragma: no mcdc: degenerate
            try:
                download_file(
                    url,
                    dest_path,
                    headers=self._headers(),
                    timeout=GRAPH_TIMEOUT,
                    downloader=self._downloader,
                    on_progress=report if on_progress is not None else None,
                    expected_size=expected_size,
                )
                return
            except HttpError as exc:
                if exc.status == 401 and not auth_retried:
                    auth_retried = True
                    self.auth.invalidate()
                    self.auth.get_access_token(force=True)
                    continue
                if _is_retriable(exc, "GET") and attempt < TRANSPORT_RETRIES:
                    self._pause(attempt, retry_after=_retry_after(exc))
                    attempt += 1
                    continue
                raise self._error(exc) from exc

    def delete_item(self, drive_id: str, item_id: str) -> None:
        """Move an item to the OneDrive recycle bin."""
        self._request("DELETE", _item_url(drive_id, item_id))

    def rename_item(self, drive_id: str, item_id: str, name: str) -> RemoteItem:
        """Rename a file within its folder and return the item as it stands now.

        Graph answers a rename with the updated item, which carries the new
        ``eTag`` the plugin stores with the book link. Renaming onto a name that
        another file in the folder already uses is a ``GraphError(409)``.
        """
        data = self._request("PATCH", _item_url(drive_id, item_id), data={"name": name})
        return remote_from_json(data, drive_id)

    def create_upload_session(
        self,
        drive_id: str,
        parent_id: str,
        name: str,
        *,
        item_id: str | None = None,
        conflict: str = "rename",
        if_match: str = "",
    ) -> dict:
        """Create a resumable upload session for a new or existing file.

        ``if_match`` guards an existing item's session with an ``If-Match``
        header, so a local update cannot silently overwrite a remote change.
        """
        if item_id:
            url = f"{_item_url(drive_id, item_id)}/createUploadSession"
            body: dict = {}
            headers = {"If-Match": if_match} if if_match else None
        else:
            url = (
                f"{_children_url(drive_id, parent_id)[: -len('/children')]}"
                f":/{_quote(name)}:/createUploadSession"
            )
            body = {"item": {"@microsoft.graph.conflictBehavior": conflict}}
            # A not-yet-existing file has nothing to guard; a stray If-Match on
            # the createUploadSession call of a new name would only confuse Graph.
            headers = None
        return self.post(url, body, headers=headers)

    def upload_file(
        self,
        drive_id: str,
        parent_id: str,
        name: str,
        path: str,
        *,
        item_id: str | None = None,
        conflict: str = "rename",
        on_progress: Callable[[int], None] | None = None,
        if_match: str = "",
    ) -> RemoteItem:
        """Upload ``path`` as ``name`` (simple PUT or chunked session).

        ``on_progress`` receives how many bytes of this file are uploaded so far
        (cumulative), once per request, so a large file reports while it runs.
        ``if_match`` sends ``If-Match`` when replacing a known ``item_id``; a new
        file with ``conflict="rename"`` is never retried blindly.
        """
        size = os.path.getsize(path)
        guard = if_match if item_id else ""
        if size <= SIMPLE_UPLOAD_LIMIT:
            if item_id:
                url = f"{_item_url(drive_id, item_id)}/content"
            else:
                url = (
                    f"{_children_url(drive_id, parent_id)[: -len('/children')]}"
                    f":/{_quote(name)}:/content?@microsoft.graph.conflictBehavior={conflict}"
                )
            with open(path, "rb") as handle:
                data = handle.read()
            uploaded = remote_from_json(
                self.put_bytes(
                    url,
                    data,
                    content_type="application/octet-stream",
                    if_match=guard,
                ),
                drive_id,
            )
            if on_progress is not None:
                on_progress(len(data))
            return uploaded

        session = self.create_upload_session(
            drive_id,
            parent_id,
            name,
            item_id=item_id,
            conflict=conflict,
            if_match=guard,
        )
        upload_url = str(session.get("uploadUrl", ""))
        if not upload_url:
            raise GraphError(0, "Microsoft Graph did not return an upload URL.")
        return self._upload_chunks(drive_id, parent_id, name, upload_url, path, size, on_progress)

    def _upload_chunks(
        self,
        drive_id: str,
        parent_id: str,
        name: str,
        upload_url: str,
        path: str,
        size: int,
        on_progress: Callable[[int], None] | None = None,
    ) -> RemoteItem:
        """Send the file in chunks, resuming at Graph's ``nextExpectedRanges``.

        A chunk request can fail after the server has already committed it. Blind
        re-sending would then either corrupt the session (range error) or abort a
        large upload, so a failed chunk asks the session for its next expected
        offset and continues there. The attempt count is bounded per position.
        """
        offset = 0
        result: dict = {}
        reported = 0

        def report(done: int) -> None:
            nonlocal reported
            value = max(reported, int(done))
            if value <= reported or on_progress is None:
                return
            reported = value
            on_progress(value)

        with open(path, "rb") as handle:
            while offset < size:
                handle.seek(offset)
                chunk = handle.read(UPLOAD_CHUNK_SIZE)
                end = offset + len(chunk) - 1
                attempt = 1
                while True:  # pragma: no mcdc: degenerate
                    try:
                        result = request_json(
                            "PUT",
                            upload_url,
                            data=chunk,
                            headers={
                                "Content-Type": "application/octet-stream",
                                "Content-Range": f"bytes {offset}-{end}/{size}",
                            },
                            transport=self._transport,
                        )
                    except HttpError as exc:
                        if not _is_chunk_retriable(exc) or attempt >= CHUNK_RETRIES:
                            raise self._error(exc) from exc
                        self._pause(attempt, retry_after=_retry_after(exc))
                        attempt += 1
                        resumed = _next_range_start(exc.json_body)
                        if resumed is None:
                            resumed = self._resume_upload_offset(upload_url, offset)
                        if resumed != offset:
                            offset = min(max(0, resumed), size)
                            break
                        continue
                    offset = end + 1
                    report(offset)
                    resumed = _next_range_start(result)
                    if resumed is not None:
                        offset = resumed
                    break
        if result.get("id"):
            return remote_from_json(result, drive_id)
        for child in self.list_children(drive_id, parent_id):
            if child.name == name:
                return child
        raise GraphError(0, "Upload finished but the resulting file could not be located.")

    def _resume_upload_offset(self, upload_url: str, fallback: int) -> int:
        """Ask an upload session where it expects the next chunk to start."""
        try:
            status = request_json(
                "GET",
                upload_url,
                headers={"Accept": "application/json"},
                transport=self._transport,
            )
        except HttpError:
            return fallback
        resumed = _next_range_start(status)
        return fallback if resumed is None else resumed
