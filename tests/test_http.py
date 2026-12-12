"""Tests for the injectable HTTP helper."""

from __future__ import annotations

import io
import json
import urllib.error
import urllib.request
from email.message import Message

import pytest

from onedrive_sync.common import http
from onedrive_sync.common.http import (
    HttpError,
    HttpResponse,
    download_file,
    is_trusted_redirect,
    request_json,
)


def _location(location: str) -> Message:
    headers = Message()
    headers["Location"] = location
    return headers


def _redirect(newurl: str, from_url: str = "https://graph.microsoft.com/v1.0/content"):
    request = urllib.request.Request(
        from_url, headers={"Authorization": "token", "Accept": "application/json"}
    )
    handler = http._KeepMicrosoftAuth()
    return handler.redirect_request(request, None, 302, "Found", _location(newurl), newurl)


class FakeTransport:
    def __init__(self, response=None, error=None) -> None:
        self.response = response
        self.error = error
        self.calls: list[dict] = []

    def __call__(self, method, url, **kwargs):
        self.calls.append({"method": method, "url": url, **kwargs})
        if self.error is not None:
            raise self.error
        return self.response


class _Response:
    def __init__(self, body=b"", status=200, headers=None) -> None:
        self._body = io.BytesIO(body)
        self.status = status
        self.headers = headers or {}

    def read(self, size=-1):
        return self._body.read(size)

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


def test_http_error_parses_json_and_plain_text():
    json_error = HttpError(400, '{"error": {"code": "bad"}}')
    assert json_error.status == 400
    assert json_error.json_body["error"]["code"] == "bad"
    assert "HTTP 400" in str(json_error)

    text_error = HttpError(500, "boom")
    assert text_error.json_body == {}
    assert "boom" in str(text_error)
    assert str(HttpError(404)) == "HTTP 404"


def test_request_json_encodes_dict_and_sets_content_type():
    transport = FakeTransport(HttpResponse(200, b'{"ok": true}'))
    result = request_json("POST", "https://example.test", data={"a": 1}, transport=transport)
    assert result == {"ok": True}
    call = transport.calls[0]
    assert call["method"] == "POST"
    assert call["headers"]["Content-Type"] == "application/json"
    assert json.loads(call["data"]) == {"a": 1}


def test_request_json_bytes_and_empty_body():
    transport = FakeTransport(HttpResponse(204, b""))
    assert request_json("PUT", "https://example.test", data=b"raw", transport=transport) == {}
    assert transport.calls[0]["data"] == b"raw"
    assert "Content-Type" not in transport.calls[0]["headers"]


def test_request_json_rejects_non_2xx():
    transport = FakeTransport(HttpResponse(404, b"nope"))
    with pytest.raises(HttpError) as exc:
        request_json("GET", "https://example.test", transport=transport)
    assert exc.value.status == 404


def test_request_json_rejects_invalid_json():
    transport = FakeTransport(HttpResponse(200, b"not-json"))
    with pytest.raises(HttpError):
        request_json("GET", "https://example.test", transport=transport)


def test_download_file_uses_injected_downloader(tmp_path):
    calls = []

    def downloader(url, path, **kwargs):
        calls.append((url, path, kwargs))
        with open(path, "wb") as handle:
            handle.write(b"book")

    dest = tmp_path / "book.epub"
    download_file("https://example.test/file", str(dest), downloader=downloader)
    assert calls[0][0] == "https://example.test/file"
    assert calls[0][1].endswith(".part")
    assert dest.read_bytes() == b"book"


def test_download_file_reports_progress_for_a_streaming_downloader(tmp_path):
    seen = []

    def downloader(_url, path, *, on_progress=None, **_kwargs):
        with open(path, "wb") as handle:
            handle.write(b"0123456789")
        on_progress(4)
        on_progress(10)

    dest = tmp_path / "book.epub"
    download_file(
        "https://example.test/file",
        str(dest),
        downloader=downloader,
        on_progress=seen.append,
        expected_size=10,
    )

    assert seen == [4, 10]
    assert dest.read_bytes() == b"0123456789"


def test_download_file_supports_a_legacy_downloader_without_progress(tmp_path):
    seen = []

    def downloader(_url, path, *, headers=None, timeout=0):
        assert headers is None
        assert timeout == 120
        with open(path, "wb") as handle:
            handle.write(b"book")

    dest = tmp_path / "book.epub"
    download_file(
        "https://example.test/file",
        str(dest),
        downloader=downloader,
        on_progress=seen.append,
    )

    assert seen == [4]
    assert dest.read_bytes() == b"book"


def test_download_file_cleans_up_a_partial_file_on_failure(tmp_path):
    dest = tmp_path / "book.epub"

    def downloader(_url, path, **_kwargs):
        with open(path, "wb") as handle:
            handle.write(b"half")
        raise HttpError(503, b"unavailable")

    with pytest.raises(HttpError) as exc:
        download_file("https://example.test/file", str(dest), downloader=downloader)

    assert exc.value.status == 503
    assert not dest.exists()
    assert not (tmp_path / "book.epub.part").exists()


def test_download_file_rejects_a_size_mismatch_and_cleans_up(tmp_path):
    dest = tmp_path / "book.epub"

    def downloader(_url, path, **_kwargs):
        with open(path, "wb") as handle:
            handle.write(b"abc")

    with pytest.raises(HttpError) as exc:
        download_file(
            "https://example.test/file",
            str(dest),
            downloader=downloader,
            expected_size=5,
        )

    assert exc.value.status == 0
    assert "expected 5 bytes" in str(exc.value)
    assert not dest.exists()
    assert not (tmp_path / "book.epub.part").exists()


def test_urllib_download_reports_cumulative_progress(monkeypatch, tmp_path):
    monkeypatch.setattr(
        http,
        "_open",
        lambda _request, timeout: _Response(b"0123456789"),
    )
    seen = []
    dest = tmp_path / "book.epub"
    http.urllib_download(
        "https://example.test/book",
        str(dest),
        on_progress=seen.append,
        expected_size=10,
        chunk_size=3,
    )

    assert seen == [3, 6, 9, 10]
    assert dest.read_bytes() == b"0123456789"


def test_download_file_streams_atomically_with_the_default_downloader(monkeypatch, tmp_path):
    monkeypatch.setattr(
        http,
        "_open",
        lambda _request, timeout: _Response(b"book-bytes"),
    )
    seen = []
    dest = tmp_path / "book.epub"
    download_file(
        "https://example.test/book",
        str(dest),
        expected_size=10,
        on_progress=seen.append,
    )

    assert seen == [10]
    assert dest.read_bytes() == b"book-bytes"
    assert not (tmp_path / "book.epub.part").exists()


def test_download_file_reports_a_missing_file_as_a_transport_error(tmp_path):
    dest = tmp_path / "book.epub"

    def downloader(_url, _path, **_kwargs):
        return None

    with pytest.raises(HttpError) as exc:
        download_file(
            "https://example.test/file",
            str(dest),
            downloader=downloader,
            expected_size=5,
        )

    assert exc.value.status == 0
    assert "produced no file" in str(exc.value)
    assert not dest.exists()


def test_download_file_maps_a_failed_replace(monkeypatch, tmp_path):
    dest = tmp_path / "book.epub"

    def downloader(_url, path, **_kwargs):
        with open(path, "wb") as handle:
            handle.write(b"book")

    def fail_replace(*_args):
        raise OSError("disk full")

    monkeypatch.setattr(http.os, "replace", fail_replace)
    with pytest.raises(HttpError) as exc:
        download_file("https://example.test/file", str(dest), downloader=downloader)

    assert exc.value.status == 0
    assert "could not be finalised" in str(exc.value)
    assert not dest.exists()
    assert not (tmp_path / "book.epub.part").exists()


def test_urllib_request_reads_response(monkeypatch):
    monkeypatch.setattr(
        http,
        "_open",
        lambda _request, timeout: _Response(b"body", 201, {"X-Test": "1"}),
    )
    response = http.urllib_request("GET", "https://example.test")
    assert response.status == 201
    assert response.body == b"body"
    assert response.headers["X-Test"] == "1"


def test_urllib_request_maps_http_errors(monkeypatch):
    def raise_http_error(*_args, **_kwargs):
        raise urllib.error.HTTPError(
            "https://example.test",
            403,
            "forbidden",
            {"X-Test": "1"},
            io.BytesIO(b"denied"),
        )

    monkeypatch.setattr(http, "_open", raise_http_error)
    with pytest.raises(HttpError) as exc:
        http.urllib_request("GET", "https://example.test")
    assert exc.value.status == 403
    assert exc.value.body == b"denied"


def test_urllib_download_writes_file(monkeypatch, tmp_path):
    monkeypatch.setattr(
        http,
        "_open",
        lambda _request, timeout: _Response(b"book-bytes"),
    )
    dest = tmp_path / "book.epub"
    http.urllib_download("https://example.test/book", str(dest))
    assert dest.read_bytes() == b"book-bytes"


def test_urllib_download_maps_http_errors(monkeypatch, tmp_path):
    def raise_http_error(*_args, **_kwargs):
        raise urllib.error.HTTPError(
            "https://example.test",
            404,
            "missing",
            {},
            io.BytesIO(b"gone"),
        )

    monkeypatch.setattr(http, "_open", raise_http_error)
    with pytest.raises(HttpError) as exc:
        http.urllib_download("https://example.test/book", str(tmp_path / "x"))
    assert exc.value.status == 404


def test_a_bare_timeout_becomes_a_transport_error(monkeypatch):
    def raise_timeout(*_args, **_kwargs):
        raise TimeoutError("The read operation timed out")

    monkeypatch.setattr(http, "_open", raise_timeout)
    with pytest.raises(HttpError) as exc:
        http.urllib_request("GET", "https://example.test")

    assert exc.value.status == 0
    assert "read operation timed out" in str(exc.value)


def test_a_reset_connection_becomes_a_transport_error(monkeypatch, tmp_path):
    def raise_reset(*_args, **_kwargs):
        raise ConnectionResetError(10054, "Verbindung wurde zurueckgesetzt")

    monkeypatch.setattr(http, "_open", raise_reset)
    with pytest.raises(HttpError) as exc:
        http.urllib_download("https://example.test/book", str(tmp_path / "x"))

    assert exc.value.status == 0
    assert exc.value.body


# -- redirects to Microsoft storage ------------------------------------------


def test_a_redirect_to_microsoft_storage_keeps_the_token():
    redirect = _redirect("https://a1b2.files.1drv.com/y4mX/book.epub")
    assert redirect.get_header("Authorization") == "token"


def test_a_redirect_within_graph_keeps_the_token():
    redirect = _redirect("https://graph.microsoft.com/v1.0/drives/d/items/i/content")
    assert redirect.get_header("Authorization") == "token"


def test_a_redirect_to_a_foreign_host_drops_the_token():
    redirect = _redirect("https://evil.example.test/book.epub")
    assert redirect.get_header("Authorization") is None


def test_a_303_redirect_becomes_a_get():
    request = urllib.request.Request(
        "https://graph.microsoft.com/v1.0/x",
        data=b"payload",
        headers={"Authorization": "token"},
        method="POST",
    )
    redirect = http._KeepMicrosoftAuth().redirect_request(
        request,
        None,
        303,
        "See Other",
        _location("https://a.files.1drv.com/y"),
        "https://a.files.1drv.com/y",
    )
    assert redirect.get_method() == "GET"
    assert redirect.data is None
    assert redirect.get_header("Authorization") == "token"


def test_a_redirect_another_handler_must_handle_is_handed_back(monkeypatch):
    # ``HTTPRedirectHandler`` documents that ``redirect_request`` may return
    # ``None`` when the redirect is left to a different handler; the plugin's
    # handler must pass that through untouched instead of crashing on it.
    monkeypatch.setattr(
        urllib.request.HTTPRedirectHandler,
        "redirect_request",
        lambda _self, *_args, **_kwargs: None,
    )
    assert _redirect("https://a1b2.files.1drv.com/y4mX/book.epub") is None


def test_a_redirect_without_a_token_is_returned_unchanged():
    request = urllib.request.Request("https://graph.microsoft.com/v1.0/x")
    redirect = http._KeepMicrosoftAuth().redirect_request(
        request,
        None,
        302,
        "Found",
        _location("https://a1b2.files.1drv.com/y4mX/book.epub"),
        "https://a1b2.files.1drv.com/y4mX/book.epub",
    )
    assert redirect is not None
    assert redirect.get_header("Authorization") is None


def test_an_unredirected_token_is_restored_on_a_microsoft_redirect():
    # ``Request`` keeps unredirected headers (added by hand or by an opener) in
    # a separate dict that a redirect does not copy, so the token still has to
    # be put back for the storage host.
    request = urllib.request.Request("https://graph.microsoft.com/v1.0/content")
    request.add_unredirected_header("Authorization", "token")
    redirect = http._KeepMicrosoftAuth().redirect_request(
        request,
        None,
        302,
        "Found",
        _location("https://a1b2.files.1drv.com/y4mX/book.epub"),
        "https://a1b2.files.1drv.com/y4mX/book.epub",
    )
    assert redirect.get_header("Authorization") == "token"


def test_the_allow_list_covers_microsoft_hosts():
    assert is_trusted_redirect("https://graph.microsoft.com/v1.0/me")
    assert is_trusted_redirect("https://a1b2.files.1drv.com/x")
    assert is_trusted_redirect("https://tenant-my.sharepoint.com/x")
    assert is_trusted_redirect("https://login.microsoftonline.com/common/oauth2/v2.0/token")
    assert is_trusted_redirect("https://live.com/x")
    assert not is_trusted_redirect("https://notmicrosoft.com/x")
    assert not is_trusted_redirect("https://evil.example.test/x")
    assert not is_trusted_redirect("https://graph.microsoft.com.evil.test/x")
    assert not is_trusted_redirect("not a url")


def test_the_opener_is_built_once(monkeypatch):
    built = []
    monkeypatch.setattr(http, "_OPENER", None)
    monkeypatch.setattr(
        http.urllib.request,
        "build_opener",
        lambda handlers: built.append(handlers) or "opener",
    )

    assert http._opener() == "opener"
    assert http._opener() == "opener"

    assert len(built) == 1
    assert isinstance(built[0], http._KeepMicrosoftAuth)


def test_open_delegates_to_the_opener(monkeypatch):
    calls = []

    class Opener:
        def open(self, request, timeout):
            calls.append((request, timeout))
            return "response"

    monkeypatch.setattr(http, "_opener", lambda: Opener())
    assert http._open("request", 30) == "response"
    assert calls == [("request", 30)]


def test_urllib_request_forwards_headers(monkeypatch):
    seen = {}

    def open_request(request, timeout):
        seen["request"] = request
        return _Response(b"body")

    monkeypatch.setattr(http, "_open", open_request)
    response = http.urllib_request("GET", "https://example.test", headers={"Authorization": "t"})
    assert response.status == 200
    assert seen["request"].get_header("Authorization") == "t"


def test_urllib_request_keeps_error_headers_when_none_exist(monkeypatch):
    def raise_http_error(*_args, **_kwargs):
        raise urllib.error.HTTPError(
            "https://example.test", 429, "slow down", None, io.BytesIO(b"retry")
        )

    monkeypatch.setattr(http, "_open", raise_http_error)
    with pytest.raises(HttpError) as exc:
        http.urllib_request("GET", "https://example.test")
    assert exc.value.headers == {}


def test_a_transport_error_without_a_message_uses_the_type_name(monkeypatch):
    class _EmptyMessageError(OSError):
        def __str__(self) -> str:
            return ""

    def raise_bare_oserror(*_args, **_kwargs):
        raise _EmptyMessageError()

    monkeypatch.setattr(http, "_open", raise_bare_oserror)
    with pytest.raises(HttpError) as exc:
        http.urllib_request("GET", "https://example.test")
    assert str(exc.value) == "HTTP 0: _EmptyMessageError"
    assert exc.value.body == b"_EmptyMessageError"


def test_a_bare_download_error_uses_the_type_name(monkeypatch, tmp_path):
    class _EmptyMessageError(OSError):
        def __str__(self) -> str:
            return ""

    def raise_bare_oserror(*_args, **_kwargs):
        raise _EmptyMessageError()

    monkeypatch.setattr(http, "_open", raise_bare_oserror)
    with pytest.raises(HttpError) as exc:
        http.urllib_download("https://example.test/book", str(tmp_path / "x"))
    assert str(exc.value) == "HTTP 0: _EmptyMessageError"


def test_urllib_download_forwards_headers(monkeypatch, tmp_path):
    seen = {}

    def open_request(request, timeout):
        seen["request"] = request
        return _Response(b"book")

    monkeypatch.setattr(http, "_open", open_request)
    dest = tmp_path / "book.epub"
    http.urllib_download("https://example.test/book", str(dest), headers={"Range": "bytes=0-"})
    assert seen["request"].get_header("Range") == "bytes=0-"
    assert dest.read_bytes() == b"book"


def test_urllib_download_maps_error_headers(monkeypatch, tmp_path):
    def raise_http_error(*_args, **_kwargs):
        raise urllib.error.HTTPError(
            "https://example.test", 404, "missing", {"X-Test": "1"}, io.BytesIO(b"gone")
        )

    monkeypatch.setattr(http, "_open", raise_http_error)
    with pytest.raises(HttpError) as exc:
        http.urllib_download("https://example.test/book", str(tmp_path / "x"))
    assert exc.value.headers["X-Test"] == "1"


def test_a_redirect_finds_a_token_in_the_unredirected_headers():
    # A request whose normal Authorization slot is empty still finds the token
    # in the unredirected headers on a redirect.
    request = urllib.request.Request(
        "https://graph.microsoft.com/v1.0/content", headers={"Authorization": ""}
    )
    request.add_unredirected_header("Authorization", "token")
    redirect = http._KeepMicrosoftAuth().redirect_request(
        request,
        None,
        302,
        "Found",
        _location("https://a1b2.files.1drv.com/y4mX/book.epub"),
        "https://a1b2.files.1drv.com/y4mX/book.epub",
    )
    assert redirect.get_header("Authorization") == "token"


def test_a_positional_only_progress_parameter_is_not_a_streaming_downloader(tmp_path):
    dest = tmp_path / "book.epub"
    received = []

    def legacy(url, path, on_progress=None, /, headers=None, timeout=0):
        with open(path, "wb") as handle:
            handle.write(b"payload")

    download_file(
        "https://example.test/book",
        str(dest),
        downloader=legacy,
        on_progress=received.append,
    )
    assert dest.read_bytes() == b"payload"
    assert received == [len(b"payload")]
