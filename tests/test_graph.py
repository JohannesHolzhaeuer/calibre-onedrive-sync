"""Microsoft Graph client tests using an injected transport."""

from __future__ import annotations

import json
import os

import pytest

from onedrive_sync.common import graph
from onedrive_sync.common.errors import GraphError
from onedrive_sync.common.graph import (
    GraphClient,
    drive_from_json,
    remote_from_json,
)
from onedrive_sync.common.http import HttpError, HttpResponse


class FakeAuth:
    def __init__(self) -> None:
        self.invalidated = 0
        self.forced = 0

    def get_access_token(self, *, force=False):
        if force:
            self.forced += 1
        return "token"

    def invalidate(self):
        self.invalidated += 1


class Transport:
    def __init__(self, handler) -> None:
        self.handler = handler
        self.calls: list[dict] = []

    def __call__(self, method, url, **kwargs):
        self.calls.append({"method": method, "url": url, **kwargs})
        result = self.handler(method, url, kwargs)
        if isinstance(result, Exception):
            raise result
        if isinstance(result, HttpResponse):
            return result
        return HttpResponse(200, json.dumps(result).encode())


def client(handler, **kwargs):
    auth = FakeAuth()
    return GraphClient(auth, transport=Transport(handler), **kwargs), auth


def test_drive_and_item_parsing():
    drive = drive_from_json(
        {
            "id": "d",
            "name": "OneDrive",
            "driveType": "personal",
            "owner": {"user": {"displayName": "A"}},
        }
    )
    assert drive.id == "d" and drive.owner == "A"
    shortcut = remote_from_json(
        {
            "id": "shortcut",
            "name": "Shared folder",
            "remoteItem": {
                "id": "remote",
                "name": "Remote name",
                "folder": {},
                "parentReference": {"driveId": "other", "id": "parent", "path": "/drive/root:"},
            },
        },
        "drive",
    )
    assert shortcut.id == "remote"
    assert shortcut.drive_id == "other"
    assert shortcut.is_folder
    assert shortcut.name == "Shared folder"

    deleted = remote_from_json({"id": "x", "name": "x.epub", "deleted": {}}, "d")
    assert deleted.deleted
    assert deleted.extension == "epub"
    folder = remote_from_json({"id": "f", "name": "folder", "folder": {}}, "d")
    assert folder.extension == ""

    linked = remote_from_json(
        {"id": "y", "name": "y.epub", "file": {}, "webUrl": "https://onedrive.test/y"},
        "d",
    )
    assert linked.web_url == "https://onedrive.test/y"
    shortcut_web = remote_from_json(
        {
            "id": "s",
            "name": "shortcut",
            "remoteItem": {
                "id": "z",
                "name": "z.epub",
                "file": {},
                "webUrl": "https://onedrive.test/z",
            },
        },
        "d",
    )
    assert shortcut_web.web_url == "https://onedrive.test/z"


def test_item_parsing_falls_back_between_the_wrapper_and_the_shortcut():
    """Each field prefers the shortcut's own value and falls back to the wrapper."""
    plain = remote_from_json({"id": "x", "name": "x.epub", "parentReference": {"id": "p"}}, "d")
    assert plain.id == "x"
    assert plain.drive_id == "d"

    # A shortcut's fields win; missing ones come from the wrapper.
    wrapped = remote_from_json(
        {
            "id": "wrap",
            "name": "Wrapped name",
            "size": 7,
            "eTag": "wrap-etag",
            "cTag": "wrap-ctag",
            "webUrl": "https://onedrive.test/wrap",
            "remoteItem": {"id": "inner", "name": "Inner name", "file": {}},
        },
        "d",
    )
    assert wrapped.id == "inner"
    assert wrapped.name == "Wrapped name"
    assert wrapped.size == 7
    assert wrapped.e_tag == "wrap-etag"
    assert wrapped.c_tag == "wrap-ctag"
    assert wrapped.web_url == "https://onedrive.test/wrap"

    shortcut = remote_from_json(
        {
            "remoteItem": {
                "id": "inner",
                "name": "Inner name",
                "file": {},
                "size": 5,
                "eTag": "inner-etag",
                "cTag": "inner-ctag",
                "webUrl": "https://onedrive.test/inner",
            }
        },
        "d",
    )
    assert shortcut.id == "inner"
    assert shortcut.name == "Inner name"
    assert shortcut.size == 5
    assert shortcut.e_tag == "inner-etag"
    assert shortcut.c_tag == "inner-ctag"
    assert shortcut.web_url == "https://onedrive.test/inner"

    # A payload with no ids or names at all stays usable with empty strings.
    empty = remote_from_json({"remoteItem": {"file": {}}}, "d")
    assert empty.id == ""
    assert empty.name == ""
    assert empty.size == 0
    assert empty.e_tag == ""
    assert empty.c_tag == ""
    assert empty.web_url == ""

    # A real Graph file payload carries its MIME type inside the file object.
    typed = remote_from_json(
        {"id": "x", "name": "x.epub", "file": {"mimeType": "application/epub+zip"}}, "d"
    )
    assert typed.mime_type == "application/epub+zip"


def test_shortcut_parent_falls_back_to_the_wrapper():
    shortcut = remote_from_json(
        {"id": "wrap", "remoteItem": {"id": "z", "name": "z.epub", "file": {}}},
        "d",
    )
    # No parentReference anywhere: the selected drive is the fallback.
    assert shortcut.drive_id == "d"
    assert shortcut.parent_id == ""

    wrapper_parent = remote_from_json(
        {
            "parentReference": {"driveId": "wrap-drive", "id": "wrap-parent"},
            "remoteItem": {"id": "z", "name": "z.epub", "file": {}},
        },
        "d",
    )
    assert wrapper_parent.drive_id == "wrap-drive"
    assert wrapper_parent.parent_id == "wrap-parent"


def test_a_missing_drive_id_resolves_to_the_selected_drive():
    plain = remote_from_json({"id": "x", "parentReference": {"id": "p"}}, "d")
    assert plain.drive_id == "d"

    # An empty selected drive stays empty: the fallback is the same "".
    unresolved = remote_from_json({"id": "x"}, "")
    assert unresolved.drive_id == ""


def test_owner_parsing_prefers_the_display_name():
    email_only = drive_from_json({"id": "d", "owner": {"user": {"email": "a@b.c"}}})
    assert email_only.owner == "a@b.c"

    neither = drive_from_json({"id": "d", "owner": {"user": {"unknown": 1}}})
    assert neither.owner == ""

    empty_owner = drive_from_json({"id": "d", "owner": {}})
    assert empty_owner.owner == ""


def test_get_me_and_own_drive_only():
    urls = []

    def handler(method, url, _kwargs):
        urls.append(url)
        if url.endswith("/me/drive"):
            return {"id": "d1", "name": "One"}
        if url.endswith("/me"):
            return {"displayName": "Alice"}
        raise HttpError(404, b"missing")

    graph_client, _auth = client(handler)
    assert graph_client.get_me()["displayName"] == "Alice"
    drives = graph_client.list_drives()
    assert [drive.id for drive in drives] == ["d1"]
    assert not any(url.endswith("/me/drives") for url in urls)


def test_list_drives_survives_missing_endpoints():
    graph_client, _auth = client(lambda *_args: HttpError(404, b"missing"))
    assert graph_client.list_drives() == []


def test_list_children_follows_next_link():
    def handler(method, url, _kwargs):
        if "page=2" in url:
            return {"value": [{"id": "b", "name": "b.epub", "file": {}}]}
        return {
            "value": [{"id": "a", "name": "a.epub", "file": {}}],
            "@odata.nextLink": "https://graph.test/page=2",
        }

    graph_client, _auth = client(handler)
    children = graph_client.list_children("drive", "folder")
    assert [child.id for child in children] == ["a", "b"]


def test_list_children_skips_shortcuts_to_other_drives():
    def handler(method, url, _kwargs):
        return {
            "value": [
                {"id": "a", "name": "a.epub", "file": {}},
                {
                    "id": "shortcut",
                    "name": "Shared",
                    "remoteItem": {
                        "id": "remote",
                        "name": "Shared",
                        "folder": {},
                        "parentReference": {"driveId": "other"},
                    },
                },
            ]
        }

    graph_client, _auth = client(handler)
    children = graph_client.list_children("drive", "folder")
    assert [child.id for child in children] == ["a"]


def test_get_item_and_root():
    graph_client, _auth = client(
        lambda method, url, _kwargs: {
            "id": "root" if url.endswith("/root") else "item",
            "name": "Root" if url.endswith("/root") else "Item",
            "folder": {},
        }
    )
    assert graph_client.get_item("d", "i").id == "item"
    assert graph_client.get_root_item("d").id == "root"


def test_download_uses_downloader(tmp_path):
    calls = []

    def downloader(url, path, **kwargs):
        calls.append((url, path, kwargs))
        with open(path, "wb") as handle:
            handle.write(b"book")

    auth = FakeAuth()
    graph_client = GraphClient(
        auth,
        transport=Transport(lambda *_args: {}),
        downloader=downloader,
    )
    graph_client.download("d", "i", str(tmp_path / "book.epub"))
    assert calls[0][0].endswith("/items/i/content")
    assert calls[0][1].endswith(".part")
    assert calls[0][2]["headers"]["Authorization"] == "Bearer token"


def test_download_retries_after_401(tmp_path):
    state = {"calls": 0}
    headers = []

    def downloader(_url, path, **kwargs):
        state["calls"] += 1
        headers.append(kwargs["headers"])
        if state["calls"] == 1:
            raise HttpError(401, b"expired")
        with open(path, "wb") as handle:
            handle.write(b"book")

    auth = FakeAuth()
    graph_client = GraphClient(auth, downloader=downloader)
    graph_client.download("d", "i", str(tmp_path / "book.epub"))
    assert state["calls"] == 2
    assert auth.invalidated == 1
    assert auth.forced == 1
    assert headers[0]["Authorization"] == "Bearer token"


def test_delete_item_uses_item_endpoint():
    transport = Transport(lambda *_args: {})
    graph_client = GraphClient(FakeAuth(), transport=transport)
    graph_client.delete_item("drive", "item")
    assert transport.calls[0]["method"] == "DELETE"
    assert transport.calls[0]["url"].endswith("/drives/drive/items/item")


def test_rename_item_patches_the_name_and_returns_the_item():
    transport = Transport(
        lambda *_args: {"id": "i", "name": "Jane Doe - The Book (7).epub", "file": {}}
    )
    graph_client = GraphClient(FakeAuth(), transport=transport)
    item = graph_client.rename_item("drive", "i", "Jane Doe - The Book (7).epub")

    assert item.id == "i"
    assert item.name == "Jane Doe - The Book (7).epub"
    assert transport.calls[0]["method"] == "PATCH"
    assert transport.calls[0]["url"].endswith("/drives/drive/items/i")
    assert json.loads(transport.calls[0]["data"]) == {"name": "Jane Doe - The Book (7).epub"}


def test_rename_item_reports_a_conflict_when_the_name_is_taken():
    graph_client, _auth = client(
        lambda *_args: HttpError(409, b'{"error":{"code":"itemAlreadyExists"}}')
    )
    with pytest.raises(GraphError) as caught:
        graph_client.rename_item("drive", "i", "taken.epub")

    assert caught.value.status == 409


def test_upload_simple(tmp_path):
    path = tmp_path / "book.epub"
    path.write_bytes(b"data")
    graph_client, _auth = client(
        lambda method, url, _kwargs: {"id": "uploaded", "name": "book.epub", "file": {}}
    )
    item = graph_client.upload_file("d", "parent", "book.epub", str(path))
    assert item.id == "uploaded"


def test_upload_simple_replaces_existing_item(tmp_path):
    path = tmp_path / "book.epub"
    path.write_bytes(b"data")
    transport = Transport(lambda *_args: {"id": "uploaded", "name": "book.epub", "file": {}})
    graph_client = GraphClient(FakeAuth(), transport=transport)
    graph_client.upload_file("d", "parent", "book.epub", str(path), item_id="old")
    assert "/items/old/content" in transport.calls[0]["url"]


def test_upload_simple_reports_progress(tmp_path):
    path = tmp_path / "book.epub"
    payload = b"chapter one"
    path.write_bytes(payload)
    graph_client, _auth = client(
        lambda _method, _url, _kwargs: {"id": "uploaded", "name": "book.epub", "file": {}}
    )
    seen = []
    item = graph_client.upload_file("d", "parent", "book.epub", str(path), on_progress=seen.append)

    assert item.id == "uploaded"
    # A simple PUT is one request, so the whole file is reported exactly once.
    assert seen == [len(payload)]


def test_upload_without_a_progress_callback_still_uploads(tmp_path):
    path = tmp_path / "book.epub"
    path.write_bytes(b"data")
    graph_client, _auth = client(
        lambda _method, _url, _kwargs: {"id": "uploaded", "name": "book.epub", "file": {}}
    )
    item = graph_client.upload_file("d", "parent", "book.epub", str(path), on_progress=None)

    assert item.id == "uploaded"


def test_upload_chunked_reports_cumulative_progress(tmp_path, monkeypatch):
    size = 5 * 1024 * 1024
    path = tmp_path / "big.epub"
    path.write_bytes(b"\0" * size)
    # Above the real 4 MB simple-upload limit, so the chunked path is used.
    monkeypatch.setattr(graph, "UPLOAD_CHUNK_SIZE", 2 * 1024 * 1024)

    def handler(_method, url, _kwargs):
        if url.endswith("/createUploadSession"):
            return {"uploadUrl": "https://upload.test/session"}
        return {"id": "uploaded", "name": "big.epub", "file": {}}

    graph_client, _auth = client(handler)
    seen = []
    item = graph_client.upload_file("d", "parent", "big.epub", str(path), on_progress=seen.append)

    assert item.id == "uploaded"
    # One report per chunk, cumulative: 2 MB, 4 MB and then the whole file.
    assert seen == [2 * 1024 * 1024, 4 * 1024 * 1024, size]


def test_upload_chunked(tmp_path, monkeypatch):
    path = tmp_path / "big.epub"
    path.write_bytes(b"0123456789")
    monkeypatch.setattr(graph, "SIMPLE_UPLOAD_LIMIT", 1)
    monkeypatch.setattr(graph, "UPLOAD_CHUNK_SIZE", 4)

    def handler(method, url, kwargs):
        if url.endswith("/createUploadSession"):
            return {"uploadUrl": "https://upload.test/session"}
        if url == "https://upload.test/session":
            return {"id": "uploaded", "name": "big.epub", "file": {}}
        return {"value": []}

    transport = Transport(handler)
    graph_client = GraphClient(FakeAuth(), transport=transport)
    item = graph_client.upload_file("d", "parent", "big.epub", str(path))
    assert item.id == "uploaded"
    ranges = [
        call["headers"]["Content-Range"]
        for call in transport.calls
        if "Content-Range" in call.get("headers", {})
    ]
    assert ranges == ["bytes 0-3/10", "bytes 4-7/10", "bytes 8-9/10"]


def test_upload_chunked_falls_back_to_lookup(tmp_path, monkeypatch):
    path = tmp_path / "big.epub"
    path.write_bytes(b"0123456789")
    monkeypatch.setattr(graph, "SIMPLE_UPLOAD_LIMIT", 1)
    monkeypatch.setattr(graph, "UPLOAD_CHUNK_SIZE", 10)

    def handler(method, url, _kwargs):
        if url.endswith("/createUploadSession"):
            return {"uploadUrl": "https://upload.test/session"}
        if url == "https://upload.test/session":
            return {"nextExpectedRanges": []}
        return {"value": [{"id": "found", "name": "big.epub", "file": {}}]}

    graph_client, _auth = client(handler)
    item = graph_client.upload_file("d", "parent", "big.epub", str(path))
    assert item.id == "found"


def test_upload_session_without_url_raises(tmp_path, monkeypatch):
    path = tmp_path / "big.epub"
    path.write_bytes(b"x")
    monkeypatch.setattr(graph, "SIMPLE_UPLOAD_LIMIT", 0)
    graph_client, _auth = client(lambda *_args: {})
    with pytest.raises(GraphError):
        graph_client.upload_file("d", "parent", "big.epub", str(path))


def test_401_invalidates_and_retries():
    state = {"calls": 0}

    def handler(method, url, _kwargs):
        state["calls"] += 1
        if state["calls"] == 1:
            return HttpError(401, b"expired")
        return {"displayName": "Alice"}

    graph_client, auth = client(handler)
    assert graph_client.get_me()["displayName"] == "Alice"
    assert auth.invalidated == 1
    assert auth.forced == 1


def test_a_second_401_is_not_retried():
    state = {"calls": 0}

    def handler(_method, _url, _kwargs):
        state["calls"] += 1
        return HttpError(401, b"expired")

    graph_client, auth = client(handler)
    with pytest.raises(GraphError) as caught:
        graph_client.get_me()

    assert caught.value.status == 401
    assert state["calls"] == 2
    assert auth.forced == 1


def test_a_header_without_the_wanted_name_has_no_retry_after():
    sleeps = []
    state = {"calls": 0}

    def handler(_method, _url, _kwargs):
        state["calls"] += 1
        if state["calls"] == 1:
            return HttpError(429, b"slow down", {"Content-Type": "text/plain"})
        return {"id": "i", "name": "ebook", "folder": {}}

    graph_client, _auth = client(handler, sleep=sleeps.append, jitter=lambda: 1.0)
    item = graph_client.get_item("d", "i")

    assert item.name == "ebook"
    assert sleeps == [1.0]


def test_graph_error_message_mapping():
    graph_client, _auth = client(
        lambda *_args: HttpError(400, b'{"error":{"code":"bad","message":"failed"}}')
    )
    with pytest.raises(GraphError, match="failed") as exc:
        graph_client.get_me()
    assert exc.value.status == 400

    graph_client, _auth = client(lambda *_args: HttpError(400, b'{"error":"string"}'))
    with pytest.raises(GraphError, match="string"):
        graph_client.get_me()


def test_an_absolute_http_url_is_used_as_is():
    graph_client, _auth = client(lambda *_args: {})
    assert graph_client._url("http://example.test/x") == "http://example.test/x"
    assert graph_client._url("https://example.test/x") == "https://example.test/x"


def test_an_empty_error_object_maps_to_the_status_text():
    graph_client, _auth = client(lambda *_args: HttpError(500, b'{"error": {}}'))
    with pytest.raises(GraphError) as caught:
        graph_client.get_me()

    assert caught.value.status == 500


def test_a_response_without_an_error_object_maps_to_the_status_text():
    graph_client, _auth = client(lambda *_args: HttpError(500, b'{"other": 1}'))
    with pytest.raises(GraphError) as caught:
        graph_client.get_me()

    assert caught.value.status == 500


def test_put_bytes_omits_the_content_type_without_one():
    transport = Transport(lambda *_args: {"id": "x"})
    graph_client = GraphClient(FakeAuth(), transport=transport)

    graph_client.put_bytes("https://x/y", b"data")
    assert "Content-Type" not in transport.calls[0]["headers"]

    graph_client.put_bytes("https://x/z", b"data", content_type="application/pdf")
    assert transport.calls[1]["headers"]["Content-Type"] == "application/pdf"


def test_a_drive_without_an_id_is_not_listed():
    graph_client, _auth = client(lambda *_args: {"name": "OneDrive"})
    assert graph_client.list_drives() == []


def test_create_upload_session_for_new_and_existing():
    transport = Transport(lambda *_args: {"uploadUrl": "https://upload.test"})
    graph_client = GraphClient(FakeAuth(), transport=transport)
    graph_client.create_upload_session("d", "parent", "book.epub")
    assert "/parent:/book.epub:/createUploadSession" in transport.calls[0]["url"]
    graph_client.create_upload_session("d", "parent", "book.epub", item_id="old")
    assert "/items/old/createUploadSession" in transport.calls[1]["url"]


def test_quote_path_is_safe():
    graph_client, _auth = client(lambda *_args: {"id": "x", "name": "x", "file": {}})
    graph_client.get_item("drive/with slash", "item/with slash")
    assert "%2F" in graph_client._transport.calls[0]["url"]


def test_drive_from_json_without_owner():
    drive = drive_from_json({"id": "d", "name": "n"})
    assert drive.owner == ""
    assert os.path.basename("a.epub") == "a.epub"


# -- transient network failures ---------------------------------------------


def test_a_stalled_read_is_retried():
    sleeps = []
    state = {"calls": 0}

    def handler(_method, _url, _kwargs):
        state["calls"] += 1
        if state["calls"] < 3:
            raise HttpError(0, "The read operation timed out")
        return {"id": "i", "name": "ebook", "folder": {}}

    graph_client, _auth = client(handler, sleep=sleeps.append, jitter=lambda: 1.0)
    item = graph_client.get_item("d", "i")

    assert item.name == "ebook"
    assert state["calls"] == 3
    assert sleeps == [1.0, 2.0]


def test_a_stalled_rename_is_retried():
    sleeps = []
    state = {"calls": 0}

    def handler(_method, _url, _kwargs):
        state["calls"] += 1
        if state["calls"] < 3:
            raise HttpError(0, "The read operation timed out")
        return {"id": "i", "name": "new.epub", "file": {}}

    graph_client, _auth = client(handler, sleep=sleeps.append, jitter=lambda: 1.0)
    item = graph_client.rename_item("d", "i", "new.epub")

    assert item.name == "new.epub"
    assert state["calls"] == 3
    assert sleeps == [1.0, 2.0]


def test_retries_are_bounded_and_reported():
    sleeps = []

    def handler(_method, _url, _kwargs):
        raise HttpError(0, "connection reset")

    graph_client, _auth = client(handler, sleep=sleeps.append, jitter=lambda: 1.0)
    with pytest.raises(GraphError) as caught:
        graph_client.get_item("d", "i")

    assert caught.value.status == 0
    assert sleeps == [1.0, 2.0]


def test_uploads_are_not_retried():
    state = {"calls": 0}

    def handler(_method, _url, _kwargs):
        state["calls"] += 1
        raise HttpError(0, "The read operation timed out")

    graph_client, _auth = client(handler, sleep=lambda _seconds: None)
    with pytest.raises(GraphError):
        graph_client.post("/me/drive", {})

    assert state["calls"] == 1


def test_reads_get_the_long_graph_timeout():
    graph_client, _auth = client(lambda *_args: {"value": []})
    graph_client.list_children("d", "i")
    assert graph_client._transport.calls[0]["timeout"] == graph.GRAPH_TIMEOUT


def test_download_retries_a_stalled_stream(tmp_path):
    sleeps = []
    state = {"calls": 0}

    def downloader(_url, path, **_kwargs):
        state["calls"] += 1
        if state["calls"] < 3:
            raise HttpError(0, "The read operation timed out")
        with open(path, "wb") as handle:
            handle.write(b"book")

    graph_client = GraphClient(
        FakeAuth(),
        downloader=downloader,
        sleep=sleeps.append,
        jitter=lambda: 1.0,
    )
    graph_client.download("d", "i", str(tmp_path / "book.epub"))

    assert state["calls"] == 3
    assert sleeps == [1.0, 2.0]


def test_a_download_401_is_retried_only_once(tmp_path):
    """A second 401 is an authorization problem, not a stale token."""
    state = {"calls": 0}

    def downloader(_url, _path, **_kwargs):
        state["calls"] += 1
        raise HttpError(401, b"expired")

    graph_client = GraphClient(FakeAuth(), downloader=downloader)
    with pytest.raises(GraphError) as caught:
        graph_client.download("d", "i", str(tmp_path / "book.epub"))

    assert caught.value.status == 401
    assert state["calls"] == 2


def test_a_missing_download_is_not_retried(tmp_path):
    calls = []

    def downloader(_url, _path, **_kwargs):
        calls.append(1)
        raise HttpError(404, b"gone")

    graph_client = GraphClient(FakeAuth(), downloader=downloader)
    with pytest.raises(GraphError) as caught:
        graph_client.download("d", "i", str(tmp_path / "book.epub"))

    assert caught.value.status == 404
    assert calls == [1]


def test_get_item_by_path_addresses_the_root(tmp_path):
    graph_client, _auth = client(lambda *_args: {"id": "i", "name": "index.json", "file": {}})
    graph_client.get_item_by_path("d", "/data/ebook/calibre-onedrive-index.json")
    assert graph_client._transport.calls[0]["url"].endswith(
        "/drives/d/root:/data/ebook/calibre-onedrive-index.json:"
    )


def test_a_path_without_a_leading_slash_becomes_absolute():
    graph_client, _auth = client(lambda *_args: {"id": "i", "name": "index.json", "file": {}})
    graph_client.get_item_by_path("d", "Books/index.json")
    assert "/root:/Books/index.json:" in graph_client._transport.calls[0]["url"]


def test_a_path_with_spaces_is_percent_encoded():
    graph_client, _auth = client(lambda *_args: {"id": "i", "name": "book.epub", "file": {}})
    graph_client.get_item_by_path("d", "/data/ebook/A Author - Buch (German Edition).epub")
    url = graph_client._transport.calls[0]["url"]

    assert " " not in url
    assert "%20" in url
    assert "/root:/data/ebook/" in url
    assert url.endswith(".epub:")


def test_an_empty_path_addresses_the_root():
    assert graph._root_url("d", "") == f"{graph.GRAPH_BASE}/drives/d/root:/:"


def test_download_reports_a_server_error(tmp_path):
    calls = []

    def downloader(_url, _path, **_kwargs):
        calls.append(1)
        raise HttpError(500, b"server exploded")

    graph_client = GraphClient(FakeAuth(), downloader=downloader, sleep=lambda _seconds: None)
    with pytest.raises(GraphError) as caught:
        graph_client.download("d", "i", str(tmp_path / "book.epub"))

    assert caught.value.status == 500
    # 500 is transient, so it is attempted the bounded number of times.
    assert len(calls) == graph.TRANSPORT_RETRIES


def test_download_path_streams_the_root_content(tmp_path):
    calls = []

    def downloader(url, path, **kwargs):
        calls.append((url, path, kwargs))
        with open(path, "wb") as handle:
            handle.write(b"index")

    graph_client = GraphClient(
        FakeAuth(),
        transport=Transport(lambda *_args: {}),
        downloader=downloader,
    )
    graph_client.download_path("d", "/Books/index.json", str(tmp_path / "index.json"))

    assert calls[0][0].endswith("/drives/d/root:/Books/index.json:/content")
    assert calls[0][2]["timeout"] == graph.GRAPH_TIMEOUT


def test_list_children_reports_every_page():
    pages = [
        {
            "value": [
                {"id": "1", "name": "a.epub", "file": {}, "parentReference": {"driveId": "d"}}
            ],
            "@odata.nextLink": "https://graph.microsoft.com/v1.0/next",
        },
        {"value": [{"id": "2", "name": "b.epub", "file": {}, "parentReference": {"driveId": "d"}}]},
    ]

    def handler(_method, url, _kwargs):
        return pages[0] if "next" not in url else pages[1]

    seen = []
    graph_client, _auth = client(handler)
    children = graph_client.list_children("d", "i", on_page=seen.append)

    assert [child.name for child in children] == ["a.epub", "b.epub"]
    assert [[child.name for child in page] for page in seen] == [["a.epub"], ["b.epub"]]


# -- HTTP 429 / transient retries -------------------------------------------


def test_a_429_honours_retry_after():
    sleeps = []
    state = {"calls": 0}

    def handler(_method, _url, _kwargs):
        state["calls"] += 1
        if state["calls"] == 1:
            return HttpError(429, b"slow down", {"Retry-After": "5"})
        return {"id": "i", "name": "ebook", "folder": {}}

    graph_client, _auth = client(handler, sleep=sleeps.append, jitter=lambda: 1.0)
    item = graph_client.get_item("d", "i")

    assert item.name == "ebook"
    assert sleeps == [5.0]


def test_a_retry_after_below_the_backoff_still_waits_for_the_backoff():
    sleeps = []
    state = {"calls": 0}

    def handler(_method, _url, _kwargs):
        state["calls"] += 1
        if state["calls"] == 1:
            return HttpError(429, b"slow down", {"Retry-After": "0"})
        return {"id": "i", "name": "ebook", "folder": {}}

    graph_client, _auth = client(handler, sleep=sleeps.append, jitter=lambda: 1.0)
    graph_client.get_item("d", "i")

    assert sleeps == [1.0]


def test_transient_server_errors_are_retried_for_a_safe_method():
    sleeps = []
    statuses = [503, 502]

    def handler(_method, _url, _kwargs):
        if statuses:
            return HttpError(statuses.pop(0), b"try later")
        return {"id": "i", "name": "ebook", "folder": {}}

    graph_client, _auth = client(handler, sleep=sleeps.append, jitter=lambda: 1.0)
    assert graph_client.get_item("d", "i").name == "ebook"
    assert sleeps == [1.0, 2.0]


def test_transient_server_errors_are_bounded():
    sleeps = []

    def handler(_method, _url, _kwargs):
        return HttpError(504, b"gateway timeout")

    graph_client, _auth = client(handler, sleep=sleeps.append, jitter=lambda: 1.0)
    with pytest.raises(GraphError) as caught:
        graph_client.get_item("d", "i")

    assert caught.value.status == 504
    assert sleeps == [1.0, 2.0]


def test_a_transient_post_is_not_retried():
    calls = []

    def handler(_method, _url, _kwargs):
        calls.append(1)
        return HttpError(503, b"unavailable")

    graph_client, _auth = client(handler, sleep=lambda _seconds: None)
    with pytest.raises(GraphError) as caught:
        graph_client.post("/me/drive", {})

    assert caught.value.status == 503
    assert calls == [1]


def test_a_new_file_upload_is_not_retried_after_a_server_error(tmp_path):
    path = tmp_path / "book.epub"
    path.write_bytes(b"data")
    transport = Transport(lambda *_args: HttpError(503, b"unavailable"))
    graph_client = GraphClient(FakeAuth(), transport=transport, sleep=lambda _seconds: None)

    with pytest.raises(GraphError) as caught:
        graph_client.upload_file("d", "parent", "book.epub", str(path))

    assert caught.value.status == 503
    assert [call["method"] for call in transport.calls] == ["PUT"]


def test_a_new_file_upload_is_not_retried_after_a_transport_failure(tmp_path):
    path = tmp_path / "book.epub"
    path.write_bytes(b"data")
    transport = Transport(lambda *_args: HttpError(0, "connection reset"))
    graph_client = GraphClient(FakeAuth(), transport=transport, sleep=lambda _seconds: None)

    with pytest.raises(GraphError):
        graph_client.upload_file("d", "parent", "book.epub", str(path))

    assert len(transport.calls) == 1


def test_a_guarded_item_replacement_is_retried(tmp_path):
    path = tmp_path / "book.epub"
    path.write_bytes(b"data")
    state = {"calls": 0}

    def handler(_method, _url, _kwargs):
        state["calls"] += 1
        if state["calls"] == 1:
            return HttpError(503, b"unavailable")
        return {"id": "uploaded", "name": "book.epub", "file": {}}

    transport = Transport(handler)
    graph_client = GraphClient(
        FakeAuth(), transport=transport, sleep=lambda _seconds: None, jitter=lambda: 1.0
    )
    item = graph_client.upload_file(
        "d", "parent", "book.epub", str(path), item_id="old", if_match='"tag"'
    )

    assert item.id == "uploaded"
    assert [call["method"] for call in transport.calls] == ["PUT", "PUT"]
    assert transport.calls[0]["headers"]["If-Match"] == '"tag"'


# -- upload-session chunk recovery -------------------------------------------


def _chunked_upload(tmp_path, handler, monkeypatch, **kwargs):
    path = tmp_path / "big.epub"
    path.write_bytes(b"0123456789")
    monkeypatch.setattr(graph, "SIMPLE_UPLOAD_LIMIT", 1)
    monkeypatch.setattr(graph, "UPLOAD_CHUNK_SIZE", 4)
    transport = Transport(handler)
    graph_client = GraphClient(
        FakeAuth(),
        transport=transport,
        sleep=kwargs.pop("sleep", (lambda _seconds: None)),
        jitter=kwargs.pop("jitter", (lambda: 1.0)),
    )
    item = graph_client.upload_file("d", "parent", "big.epub", str(path), **kwargs)
    ranges = [
        call["headers"]["Content-Range"]
        for call in transport.calls
        if "Content-Range" in call.get("headers", {})
    ]
    return item, ranges, transport


def test_a_failed_chunk_resends_the_same_range(tmp_path, monkeypatch):
    state = {"puts": 0}

    def handler(method, url, _kwargs):
        if url.endswith("/createUploadSession"):
            return {"uploadUrl": "https://upload.test/session"}
        if url == "https://upload.test/session":
            if method == "GET":
                return {"nextExpectedRanges": ["0-"]}
            state["puts"] += 1
            if state["puts"] == 1:
                raise HttpError(0, "connection reset")
            return {"id": "uploaded", "name": "big.epub", "file": {}}
        return {"value": []}

    item, ranges, _transport = _chunked_upload(tmp_path, handler, monkeypatch)

    assert item.id == "uploaded"
    assert ranges[:2] == ["bytes 0-3/10", "bytes 0-3/10"]
    assert ranges == [
        "bytes 0-3/10",
        "bytes 0-3/10",
        "bytes 4-7/10",
        "bytes 8-9/10",
    ]


def test_a_chunk_committed_with_a_lost_response_resumes_from_the_session(tmp_path, monkeypatch):
    state = {"puts": 0}

    def handler(method, url, _kwargs):
        if url.endswith("/createUploadSession"):
            return {"uploadUrl": "https://upload.test/session"}
        if url == "https://upload.test/session":
            if method == "GET":
                return {"nextExpectedRanges": ["4-"]}
            state["puts"] += 1
            if state["puts"] == 1:
                raise HttpError(0, "response lost")
            return {"id": "uploaded", "name": "big.epub", "file": {}}
        return {"value": []}

    item, ranges, _transport = _chunked_upload(tmp_path, handler, monkeypatch)

    assert item.id == "uploaded"
    # The committed 0-3 chunk is not sent a second time.
    assert ranges == ["bytes 0-3/10", "bytes 4-7/10", "bytes 8-9/10"]


def test_a_range_mismatch_resumes_from_the_error_body(tmp_path, monkeypatch):
    state = {"puts": 0}

    def handler(method, url, _kwargs):
        if url.endswith("/createUploadSession"):
            return {"uploadUrl": "https://upload.test/session"}
        if url == "https://upload.test/session":
            if method == "GET":
                return {"nextExpectedRanges": ["0-"]}
            state["puts"] += 1
            if state["puts"] == 1:
                raise HttpError(416, b'{"nextExpectedRanges": ["4-"]}')
            return {"id": "uploaded", "name": "big.epub", "file": {}}
        return {"value": []}

    item, ranges, _transport = _chunked_upload(tmp_path, handler, monkeypatch)

    assert item.id == "uploaded"
    assert ranges == ["bytes 0-3/10", "bytes 4-7/10", "bytes 8-9/10"]


def test_a_non_retriable_chunk_error_fails_immediately(tmp_path, monkeypatch):
    puts = []

    def handler(method, url, _kwargs):
        if url.endswith("/createUploadSession"):
            return {"uploadUrl": "https://upload.test/session"}
        if url == "https://upload.test/session":
            puts.append(1)
            raise HttpError(400, b"bad request")
        return {"value": []}

    with pytest.raises(GraphError) as caught:
        _chunked_upload(tmp_path, handler, monkeypatch)

    assert caught.value.status == 400
    assert puts == [1]


def test_a_rewound_resume_does_not_double_count_bytes(tmp_path, monkeypatch):
    """A session that rewinds must not report its bytes a second time."""
    state = {"puts": 0}
    seen = []

    def handler(method, url, _kwargs):
        if url.endswith("/createUploadSession"):
            return {"uploadUrl": "https://upload.test/session"}
        if url == "https://upload.test/session":
            state["puts"] += 1
            if state["puts"] == 2:
                raise HttpError(416, b'{"nextExpectedRanges": ["0-"]}')
            return {"id": "uploaded", "name": "big.epub", "file": {}}
        return {"value": []}

    item, ranges, _transport = _chunked_upload(
        tmp_path, handler, monkeypatch, on_progress=seen.append
    )

    assert item.id == "uploaded"
    # The first chunk is sent again after the rewind.
    assert ranges == [
        "bytes 0-3/10",
        "bytes 4-7/10",
        "bytes 0-3/10",
        "bytes 4-7/10",
        "bytes 8-9/10",
    ]
    # The rewound chunk does not report its bytes twice.
    assert seen == [4, 8, 10]


def test_a_session_status_without_ranges_keeps_the_offset(tmp_path, monkeypatch):
    state = {"puts": 0}

    def handler(method, url, _kwargs):
        if url.endswith("/createUploadSession"):
            return {"uploadUrl": "https://upload.test/session"}
        if url == "https://upload.test/session":
            if method == "GET":
                return {}
            state["puts"] += 1
            if state["puts"] == 1:
                raise HttpError(0, "connection reset")
            return {"id": "uploaded", "name": "big.epub", "file": {}}
        return {"value": []}

    item, ranges, _transport = _chunked_upload(tmp_path, handler, monkeypatch)

    assert item.id == "uploaded"
    # Without a session status the failed chunk starts over at its own offset.
    assert ranges[:2] == ["bytes 0-3/10", "bytes 0-3/10"]


def test_a_fallback_lookup_skips_unrelated_files(tmp_path, monkeypatch):
    def handler(method, url, _kwargs):
        if url.endswith("/createUploadSession"):
            return {"uploadUrl": "https://upload.test/session"}
        if url == "https://upload.test/session":
            return {"nextExpectedRanges": []}
        return {
            "value": [
                {"id": "other", "name": "other.epub", "file": {}},
                {"id": "found", "name": "big.epub", "file": {}},
            ]
        }

    item, _ranges, _transport = _chunked_upload(tmp_path, handler, monkeypatch)

    assert item.id == "found"


def test_chunk_retries_are_bounded(tmp_path, monkeypatch):
    puts = []

    def handler(method, url, _kwargs):
        if url.endswith("/createUploadSession"):
            return {"uploadUrl": "https://upload.test/session"}
        if url == "https://upload.test/session":
            if method == "GET":
                raise HttpError(404, b"session gone")
            puts.append(1)
            raise HttpError(0, "connection reset")
        return {"value": []}

    sleeps = []
    with pytest.raises(GraphError) as caught:
        _chunked_upload(tmp_path, handler, monkeypatch, sleep=sleeps.append)

    assert caught.value.status == 0
    assert len(puts) == graph.CHUNK_RETRIES
    assert sleeps == [1.0, 2.0]


# -- If-Match ----------------------------------------------------------------


def test_if_match_is_sent_when_replacing_a_known_item(tmp_path):
    path = tmp_path / "book.epub"
    path.write_bytes(b"data")
    transport = Transport(lambda *_args: {"id": "uploaded", "name": "book.epub", "file": {}})
    graph_client = GraphClient(FakeAuth(), transport=transport)

    graph_client.upload_file("d", "parent", "book.epub", str(path), item_id="old", if_match='"tag"')

    assert transport.calls[0]["headers"]["If-Match"] == '"tag"'


def test_if_match_is_not_sent_for_a_new_file(tmp_path):
    path = tmp_path / "book.epub"
    path.write_bytes(b"data")
    transport = Transport(lambda *_args: {"id": "uploaded", "name": "book.epub", "file": {}})
    graph_client = GraphClient(FakeAuth(), transport=transport)

    graph_client.upload_file("d", "parent", "book.epub", str(path), if_match='"tag"')

    assert "If-Match" not in transport.calls[0]["headers"]


def test_create_upload_session_carries_if_match_for_an_existing_item():
    transport = Transport(lambda *_args: {"uploadUrl": "https://upload.test"})
    graph_client = GraphClient(FakeAuth(), transport=transport)

    graph_client.create_upload_session("d", "parent", "book.epub", item_id="old", if_match='"tag"')
    graph_client.create_upload_session("d", "parent", "book.epub", if_match='"tag"')

    assert transport.calls[0]["headers"]["If-Match"] == '"tag"'
    assert "If-Match" not in transport.calls[1]["headers"]


def test_chunked_existing_upload_guards_the_session(tmp_path, monkeypatch):
    def handler(method, url, _kwargs):
        if url.endswith("/createUploadSession"):
            return {"uploadUrl": "https://upload.test/session"}
        if url == "https://upload.test/session":
            return {"id": "uploaded", "name": "big.epub", "file": {}}
        return {"value": []}

    item, _ranges, transport = _chunked_upload(
        tmp_path,
        handler,
        monkeypatch,
        item_id="old",
        if_match='"tag"',
    )

    assert item.id == "uploaded"
    session_call = transport.calls[0]
    assert session_call["url"].endswith("/items/old/createUploadSession")
    assert session_call["headers"]["If-Match"] == '"tag"'


# -- streamed downloads ------------------------------------------------------


def test_download_writes_the_part_file_and_reports_cumulative_progress(tmp_path):
    dest = tmp_path / "book.epub"
    seen = []

    def downloader(_url, path, *, on_progress=None, **_kwargs):
        assert path.endswith(".part")
        on_progress(4)
        on_progress(9)
        with open(path, "wb") as handle:
            handle.write(b"book-data")

    graph_client = GraphClient(FakeAuth(), downloader=downloader)
    graph_client.download("d", "i", str(dest), on_progress=seen.append, expected_size=9)

    assert seen == [4, 9]
    assert dest.read_bytes() == b"book-data"
    assert not (tmp_path / "book.epub.part").exists()


def test_download_progress_never_double_counts_after_a_retry(tmp_path):
    dest = tmp_path / "book.epub"
    seen = []
    state = {"calls": 0}

    def downloader(_url, path, *, on_progress=None, **_kwargs):
        state["calls"] += 1
        if state["calls"] == 1:
            on_progress(5)
            raise HttpError(0, "stream stalled")
        on_progress(3)
        on_progress(10)
        with open(path, "wb") as handle:
            handle.write(b"0123456789")

    graph_client = GraphClient(FakeAuth(), downloader=downloader, sleep=lambda _seconds: None)
    graph_client.download("d", "i", str(dest), on_progress=seen.append, expected_size=10)

    # The restarted attempt reports a lower number first; the caller sees only
    # the high-water mark, so a byte meter cannot count those bytes twice.
    assert seen == [5, 10]
    assert dest.read_bytes() == b"0123456789"


def test_a_size_mismatch_is_retried_and_then_cleans_up(tmp_path):
    dest = tmp_path / "book.epub"
    calls = []

    def downloader(_url, path, **_kwargs):
        calls.append(1)
        with open(path, "wb") as handle:
            handle.write(b"short")

    graph_client = GraphClient(
        FakeAuth(),
        downloader=downloader,
        sleep=lambda _seconds: None,
        jitter=lambda: 1.0,
    )
    with pytest.raises(GraphError) as caught:
        graph_client.download("d", "i", str(dest), expected_size=10)

    assert caught.value.status == 0
    assert len(calls) == graph.TRANSPORT_RETRIES
    assert not dest.exists()
    assert not (tmp_path / "book.epub.part").exists()


def test_download_retries_a_429_with_retry_after(tmp_path):
    sleeps = []
    state = {"calls": 0}

    def downloader(_url, path, **_kwargs):
        state["calls"] += 1
        if state["calls"] == 1:
            raise HttpError(429, b"slow down", {"Retry-After": "4"})
        with open(path, "wb") as handle:
            handle.write(b"book")

    graph_client = GraphClient(
        FakeAuth(),
        downloader=downloader,
        sleep=sleeps.append,
        jitter=lambda: 1.0,
    )
    graph_client.download("d", "i", str(tmp_path / "book.epub"))

    assert state["calls"] == 2
    assert sleeps == [4.0]


# -- helpers and edge branches ----------------------------------------------


def test_retry_after_accepts_an_http_date():
    import email.utils
    from datetime import UTC, datetime, timedelta

    when = datetime.now(UTC) + timedelta(seconds=60)
    exc = HttpError(429, b"", {"Retry-After": email.utils.format_datetime(when)})
    delay = graph._retry_after(exc)
    assert delay is not None
    assert 55 <= delay <= 61

    # A date without a timezone is interpreted as UTC, not dropped.
    naive = email.utils.format_datetime(when.replace(tzinfo=None))
    delay = graph._retry_after(HttpError(429, b"", {"Retry-After": naive}))
    assert delay is not None
    assert 55 <= delay <= 61


def test_retry_after_ignores_empty_or_unparseable_values():
    assert graph._retry_after(HttpError(429, b"", {"Retry-After": "  "})) is None
    assert graph._retry_after(HttpError(429, b"", {"Retry-After": "later"})) is None
    assert graph._retry_after(HttpError(429, b"")) is None


def test_next_range_start_ignores_garbage():
    assert graph._next_range_start({"nextExpectedRanges": []}) is None
    assert graph._next_range_start({"nextExpectedRanges": ["oops"]}) is None


def test_list_children_of_the_drive_root_uses_the_root_endpoint():
    transport = Transport(lambda *_args: {"value": []})
    graph_client = GraphClient(FakeAuth(), transport=transport)

    graph_client.list_children("d", None)

    assert transport.calls[0]["url"].endswith("/drives/d/root/children")


def test_a_successful_chunk_may_advance_the_offset(tmp_path, monkeypatch):
    state = {"puts": 0}

    def handler(method, url, _kwargs):
        if url.endswith("/createUploadSession"):
            return {"uploadUrl": "https://upload.test/session"}
        if url == "https://upload.test/session":
            state["puts"] += 1
            if state["puts"] == 1:
                return {"nextExpectedRanges": ["6-"]}
            return {"id": "uploaded", "name": "big.epub", "file": {}}
        return {"value": []}

    item, ranges, _transport = _chunked_upload(tmp_path, handler, monkeypatch)

    assert item.id == "uploaded"
    assert ranges == ["bytes 0-3/10", "bytes 6-9/10"]


def test_a_finished_upload_that_cannot_be_located_raises(tmp_path, monkeypatch):
    def handler(method, url, _kwargs):
        if url.endswith("/createUploadSession"):
            return {"uploadUrl": "https://upload.test/session"}
        if url == "https://upload.test/session":
            return {"nextExpectedRanges": []}
        return {"value": []}

    with pytest.raises(GraphError, match="could not be located"):
        _chunked_upload(tmp_path, handler, monkeypatch)


def test_child_iteration_fetches_graph_pages_lazily():
    def handler(method, url, _kwargs):
        if url == "https://next.test/page2":
            return {"value": [{"id": "b", "name": "b.epub"}]}
        return {
            "value": [{"id": "a", "name": "a.epub"}],
            "@odata.nextLink": "https://next.test/page2",
        }

    graph_client, _auth = client(handler)
    transport = graph_client._transport
    pages = []
    children = graph_client.iter_children("d", "folder", on_page=pages.append)

    assert transport.calls == []
    assert next(children).id == "a"
    assert len(transport.calls) == 1
    assert next(children).id == "b"
    assert len(transport.calls) == 2
    with pytest.raises(StopIteration):
        next(children)
    assert [[item.id for item in page] for page in pages] == [["a"], ["b"]]
