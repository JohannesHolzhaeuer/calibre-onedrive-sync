"""Small standard-library HTTP helper with an injectable test seam.

The plugin must not depend on ``requests`` (calibre-only runtime deps), so all
network access goes through ``urllib``. Tests inject a fake ``transport`` /
``downloader`` instead of touching the network.

OneDrive answers ``/content`` requests with a ``302`` to a Microsoft storage
host. Python 3.12+ drops the ``Authorization`` header when a redirect changes
host, and the storage URL for a personal OneDrive is not usable without it, so
the redirect handler below puts the bearer token back for the Microsoft hosts in
:data:`REDIRECT_TRUSTED_SUFFIXES` and leaves it off everywhere else.
"""

from __future__ import annotations

import inspect
import json
import os
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from urllib.parse import urlsplit

DEFAULT_TIMEOUT = 30

#: Suffix of the temporary file a streamed download writes before it is renamed
#: into place. A failed download then never leaves a half-written book that a
#: later pass would import as if it were complete.
PART_SUFFIX = ".part"

#: Size of one read while streaming a download. Big enough to keep the overhead
#: low, small enough that on_progress moves during a large book.
DOWNLOAD_CHUNK_SIZE = 64 * 1024

#: Hosts (and subdomains) a redirect may carry the bearer token to.
REDIRECT_TRUSTED_SUFFIXES = (
    ".microsoft.com",
    ".microsoftonline.com",
    ".live.com",
    ".live.net",
    ".1drv.com",
    ".sharepoint.com",
    ".sharepoint-df.com",
)

Transport = Callable[..., "HttpResponse"]
Downloader = Callable[..., None]


def is_trusted_redirect(url: str) -> bool:
    """True when ``url`` is a Microsoft host the bearer token may follow."""
    host = (urlsplit(str(url)).hostname or "").casefold()  # pragma: no mcdc: constant
    if not host:
        return False
    trusted = REDIRECT_TRUSTED_SUFFIXES
    return any(host.endswith(suffix) or host == suffix.lstrip(".") for suffix in trusted)


class _KeepMicrosoftAuth(urllib.request.HTTPRedirectHandler):
    """Follow redirects without losing the token for Microsoft storage hosts.

    Depending on the Python version, urllib strips, redacts (to ``"***"``) or keeps
    the ``Authorization`` header of a redirected request. Both ends are wrong for
    OneDrive: the storage host answers ``401 Unauthenticated`` without the real
    token, and a token sent to a foreign host is a leak. So the token is restored
    for the Microsoft allow-list and removed for every other host.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102
        redirect = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirect is None:
            return None
        token = req.get_header("Authorization") or req.unredirected_hdrs.get("Authorization")
        if not token:
            return redirect
        if is_trusted_redirect(newurl):
            if redirect.get_header("Authorization") != token:
                redirect.add_header("Authorization", token)
        else:
            redirect.headers.pop("Authorization", None)
            redirect.unredirected_hdrs.pop("Authorization", None)
        return redirect


_OPENER: urllib.request.OpenerDirector | None = None


def _opener() -> urllib.request.OpenerDirector:
    global _OPENER
    if _OPENER is None:
        _OPENER = urllib.request.build_opener(_KeepMicrosoftAuth())
    return _OPENER


def _open(request: urllib.request.Request, timeout: int):
    """Single place that talks to urllib, so tests can replace it."""
    return _opener().open(request, timeout=timeout)


class HttpError(Exception):
    """A non-2xx HTTP response (or a transport failure)."""

    def __init__(self, status: int, body: bytes | str = b"", headers: dict | None = None) -> None:
        self.status = status
        self.body = body if isinstance(body, bytes) else body.encode("utf-8", "replace")
        self.headers = headers or {}  # pragma: no mcdc: constant
        try:
            self.json_body = json.loads(self.body.decode("utf-8", "replace"))
        except Exception:  # noqa: BLE001 - non-JSON error bodies are normal
            self.json_body = {}
        text = self.body.decode("utf-8", "replace")[:500]
        super().__init__(f"HTTP {status}: {text}" if text else f"HTTP {status}")


@dataclass
class HttpResponse:
    status: int
    body: bytes = b""
    headers: dict = field(default_factory=dict)


def urllib_request(
    method: str,
    url: str,
    *,
    headers: dict | None = None,
    data: bytes | None = None,
    timeout: int = DEFAULT_TIMEOUT,
) -> HttpResponse:
    """Perform a request with ``urllib`` and return the buffered response."""
    request = urllib.request.Request(
        url,
        data=data,
        headers=headers or {},  # pragma: no mcdc: constant
        method=method,
    )
    try:
        with _open(request, timeout) as response:
            return HttpResponse(
                status=getattr(response, "status", 200),
                body=response.read(),
                headers=dict(response.headers),
            )
    except urllib.error.HTTPError as exc:
        headers = dict(exc.headers or {})  # pragma: no mcdc: constant
        raise HttpError(exc.code, exc.read(), headers) from exc
    except OSError as exc:  # pragma: no cover - network failure
        # urllib wraps most of these in URLError, but a stalled read surfaces as a
        # bare TimeoutError and a refused connection as ConnectionRefusedError.
        raise HttpError(0, str(exc) or type(exc).__name__) from exc  # pragma: no mcdc: degenerate


def urllib_download(
    url: str,
    dest_path: str,
    *,
    headers: dict | None = None,
    timeout: int = 120,
    on_progress: Callable[[int], None] | None = None,
    expected_size: int | None = None,
    chunk_size: int = DOWNLOAD_CHUNK_SIZE,
) -> None:
    """Stream ``url`` into ``dest_path`` without buffering the whole file.

    ``on_progress`` receives the number of bytes written so far (cumulative), so
    a large download can report while it is still running. ``expected_size``, when
    given, is checked once the stream ends; a truncated stream is reported as a
    transport error so the caller's retry policy can try again.
    """
    request = urllib.request.Request(
        url,
        headers=headers or {},  # pragma: no mcdc: constant
        method="GET",
    )
    step = max(1, int(chunk_size))
    written = 0
    try:
        with _open(request, timeout) as response:
            with open(dest_path, "wb") as handle:
                while True:  # pragma: no mcdc: degenerate
                    chunk = response.read(step)
                    if not chunk:
                        break
                    handle.write(chunk)
                    written += len(chunk)
                    if on_progress is not None:
                        on_progress(written)
    except urllib.error.HTTPError as exc:
        headers = dict(exc.headers or {})  # pragma: no mcdc: constant
        raise HttpError(exc.code, exc.read(), headers) from exc
    except OSError as exc:  # pragma: no cover - network failure
        raise HttpError(0, str(exc) or type(exc).__name__) from exc  # pragma: no mcdc: degenerate
    verify_size(dest_path, expected_size)


def verify_size(path: str, expected_size: int | None) -> None:
    """Raise a retryable :class:`HttpError` when ``path`` is not the known size."""
    if expected_size is None:
        return
    expected = max(0, int(expected_size))
    try:
        actual = os.path.getsize(path)
    except OSError as exc:
        raise HttpError(0, f"download produced no file: {exc}") from exc
    if actual != expected:
        raise HttpError(
            0,
            f"incomplete download: expected {expected} bytes, received {actual}",
        )


def request_json(
    method: str,
    url: str,
    *,
    headers: dict | None = None,
    data: dict | bytes | None = None,
    timeout: int = DEFAULT_TIMEOUT,
    transport: Transport | None = None,
) -> dict:
    """Perform a JSON request and return the decoded response object."""
    request_headers = {"Accept": "application/json", **(headers or {})}  # pragma: no mcdc: constant
    payload: bytes | None
    if isinstance(data, dict):
        payload = json.dumps(data).encode("utf-8")
        request_headers.setdefault("Content-Type", "application/json")
    else:
        payload = data
    response = (transport or urllib_request)(  # pragma: no mcdc: degenerate
        method,
        url,
        headers=request_headers,
        data=payload,
        timeout=timeout,
    )
    if not 200 <= response.status < 300:
        raise HttpError(response.status, response.body, response.headers)
    if not response.body:
        return {}
    try:
        return json.loads(response.body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise HttpError(response.status, response.body, response.headers) from exc


def download_file(
    url: str,
    dest_path: str,
    *,
    headers: dict | None = None,
    timeout: int = 120,
    downloader: Downloader | None = None,
    on_progress: Callable[[int], None] | None = None,
    expected_size: int | None = None,
) -> None:
    """Download ``url`` to ``dest_path`` atomically through a ``.part`` file.

    The payload is streamed into ``dest_path + ".part"`` and only renamed when the
    transfer finished and matches ``expected_size`` (when supplied). A failed
    attempt therefore never leaves a short file at ``dest_path``, and its partial
    file is removed before the error is re-raised.

    ``on_progress`` is forwarded to downloaders that accept it, which is what
    makes :func:`urllib_download` report while the file streams. A legacy
    downloader with a fixed signature still works: it is called without the
    keyword and the callback receives the final size once the file is in place.
    """
    part_path = f"{dest_path}{PART_SUFFIX}"
    target = downloader or urllib_download  # pragma: no mcdc: degenerate
    supports_progress = _accepts_progress(target)
    finished = False
    try:
        kwargs = {"headers": headers, "timeout": timeout}
        if supports_progress:
            kwargs["on_progress"] = on_progress
        target(url, part_path, **kwargs)
        verify_size(part_path, expected_size)
        if on_progress is not None and not supports_progress:
            on_progress(os.path.getsize(part_path))
        try:
            os.replace(part_path, dest_path)
        except OSError as exc:
            raise HttpError(0, f"download could not be finalised: {exc}") from exc
        finished = True
    finally:
        if not finished:
            _remove_partial(part_path)


def _accepts_progress(downloader: Callable[..., None]) -> bool:
    """True when ``downloader`` can take the optional ``on_progress`` keyword."""
    try:
        parameters = inspect.signature(downloader).parameters
    except (TypeError, ValueError):  # pragma: no cover - exotic callables
        return False
    if any(parameter.kind is inspect.Parameter.VAR_KEYWORD for parameter in parameters.values()):
        return True
    parameter = parameters.get("on_progress")
    return parameter is not None and parameter.kind in (
        inspect.Parameter.POSITIONAL_OR_KEYWORD,
        inspect.Parameter.KEYWORD_ONLY,
    )


def _remove_partial(path: str) -> None:
    """Delete a partial download, ignoring a file that never appeared."""
    try:
        os.remove(path)
    except FileNotFoundError:
        pass
