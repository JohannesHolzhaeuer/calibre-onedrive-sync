"""Tests for the GUI-free sync engine."""

from __future__ import annotations

import json
import os
import tempfile
import threading

import pytest

from onedrive_sync.common.config import Settings
from onedrive_sync.common.errors import CancelledError, GraphError, SyncError
from onedrive_sync.common.index import INDEX_FILENAME, BookIndex, IndexEntry
from onedrive_sync.common.models import BookLink, ExportRecord, RemoteItem, SyncResult
from onedrive_sync.common.reconcile import (
    LocalBook,
    ReconcileEntry,
    ReconcilePlan,
    build_reconcile_plan,
)
from onedrive_sync.common.state import StateStore
from onedrive_sync.common.sync import (
    SyncEngine,
    build_export_name,
    rename_preview,
    sanitize_filename,
)


def remote(
    item_id,
    name,
    *,
    folder=False,
    parent="",
    size=0,
    deleted=False,
    drive="drive",
    web_url="",
    e_tag="",
):
    return RemoteItem(
        id=item_id,
        name=name,
        drive_id=drive,
        parent_id=parent,
        size=size,
        is_folder=folder,
        deleted=deleted,
        web_url=web_url,
        e_tag=e_tag,
    )


class FakeGraph:
    def __init__(self) -> None:
        self.recursive = []
        self.list_calls = []
        self.download_error = None
        self.upload_error = None
        self.upload_errors = []
        self.uploaded = []
        self.uploaded_bytes = {}
        #: Every upload as ``(name, payload)``, in order, so a test can watch a
        #: file that is rewritten several times during one pass.
        self.upload_history = []
        self.files = {}
        self.downloaded = []
        self.deleted = []
        self.delete_error = None
        self.get_item_error = None
        self.get_item_calls = []
        self.renamed = []
        self.rename_error = None
        self.if_matches = []

    def list_children(self, drive_id, folder_id, *, on_page=None):
        self.list_calls.append((drive_id, folder_id))
        children = list(self.recursive)
        if on_page is not None:
            on_page(children)
        return children

    def get_item(self, drive_id, item_id):
        self.get_item_calls.append((drive_id, item_id))
        if self.get_item_error is not None:
            raise self.get_item_error
        return remote(item_id, "Selected", folder=True)

    def download_path(self, drive_id, path, dest):
        """Serve a file addressed by path, like Graph's ``root:`` syntax does."""
        name = str(path).rsplit("/", 1)[-1]
        item = next((entry for entry in self.recursive if entry.name == name), None)
        if item is None:
            raise GraphError(404, "itemNot-found")
        self.download(drive_id, item.id, dest)

    def download(self, drive_id, item_id, dest, *, expected_size=0, on_progress=None):
        if self.download_error is not None:
            raise self.download_error
        self.downloaded.append((drive_id, item_id, dest))
        payload = self.files.get(item_id, b"book")
        with open(dest, "wb") as handle:
            handle.write(payload)
        if on_progress is not None:
            on_progress(len(payload))

    def upload_file(
        self,
        drive_id,
        parent_id,
        name,
        path,
        *,
        item_id="",
        conflict="rename",
        on_progress=None,
        if_match="",
    ):
        self.uploaded.append((drive_id, parent_id, name, path, item_id, conflict))
        self.if_matches.append(if_match)
        with open(path, "rb") as handle:
            self.uploaded_bytes[name] = handle.read()
        self.upload_history.append((name, self.uploaded_bytes[name]))
        if self.upload_errors:
            raise self.upload_errors.pop(0)
        if self.upload_error is not None:
            raise self.upload_error
        size = os.path.getsize(path)
        if on_progress is not None:
            on_progress(size)
        return remote("uploaded", name, parent=parent_id, size=size)

    def delete_item(self, drive_id, item_id):
        if self.delete_error is not None:
            raise self.delete_error
        self.deleted.append((drive_id, item_id))

    def rename_item(self, drive_id, item_id, name):
        self.renamed.append((drive_id, item_id, name))
        if self.rename_error is not None:
            raise self.rename_error
        return remote(item_id, name, size=len(self.files.get(item_id, b"book")))


class FailingIndexGraph(FakeGraph):
    """A folder whose books upload fine but whose index file cannot be written."""

    def upload_file(
        self, drive_id, parent_id, name, path, *, item_id="", conflict="rename", on_progress=None
    ):
        if name == INDEX_FILENAME:
            raise OSError("disk full")
        return super().upload_file(
            drive_id, parent_id, name, path, item_id=item_id, conflict=conflict
        )


class GatingGraph(FakeGraph):
    """Uploads that block until told, so a test can cancel a running pass.

    ``started`` signals that a file is on the wire, ``release`` ends the wait;
    the engine under test is expected to set ``release`` when it aborts.
    """

    def __init__(self, started, release) -> None:
        super().__init__()
        self._started = started
        self._release = release

    def upload_file(self, *args, **kwargs):
        self._started.set()
        self._release.wait(5)
        return super().upload_file(*args, **kwargs)


class CountingFailingIndexGraph(FailingIndexGraph):
    """The same broken index endpoint, with a counter for the attempts."""

    def __init__(self) -> None:
        super().__init__()
        self.index_attempts = 0

    def upload_file(
        self, drive_id, parent_id, name, path, *, item_id="", conflict="rename", on_progress=None
    ):
        if name == INDEX_FILENAME:
            self.index_attempts += 1
        return super().upload_file(
            drive_id, parent_id, name, path, item_id=item_id, conflict=conflict
        )


class ClearingGraph(FakeGraph):
    """A folder that really loses the children it is told to delete."""

    def delete_item(self, drive_id, item_id):
        super().delete_item(drive_id, item_id)
        self.recursive = [item for item in self.recursive if item.id != item_id]


class BarrierProbeGraph(FakeGraph):
    """Downloads that only finish once ``party`` of them run at the same time.

    The barrier is the only way to *prove* the probes overlap without sleeping:
    if the engine ever probes serially, the first ``wait`` times out, the probe
    fails, and the reader is never called for every file.
    """

    def __init__(self, party=3) -> None:
        super().__init__()
        self.barrier = threading.Barrier(party, timeout=5)
        self.threads: set[int] = set()

    def download(self, drive_id, item_id, dest, **kwargs):
        self.threads.add(threading.get_ident())
        self.barrier.wait()
        super().download(drive_id, item_id, dest, **kwargs)


class ConcurrencyGraph(FakeGraph):
    """Uploads that only finish once ``party`` of them run at the same time.

    A barrier is the only way to *prove* parallelism without sleeping: if the
    engine ever uploads fewer files at once, ``wait`` times out and the upload
    raises, so the test sees failures instead of passing for the wrong reason.
    """

    def __init__(self, party=3) -> None:
        super().__init__()
        self.barrier = threading.Barrier(party, timeout=5)
        self.in_flight = 0
        self.max_in_flight = 0
        self.threads: list[int] = []
        self._counted = threading.Lock()

    def upload_file(self, *args, **kwargs):
        name = args[2] if len(args) > 2 else kwargs.get("name", "")
        if name == INDEX_FILENAME:
            return super().upload_file(*args, **kwargs)  # written serially, at the end
        self.threads.append(threading.get_ident())
        with self._counted:
            self.in_flight += 1
            self.max_in_flight = max(self.max_in_flight, self.in_flight)
        self.barrier.wait()
        with self._counted:
            self.in_flight -= 1
        return super().upload_file(*args, **kwargs)


class FakeLibrary:
    def __init__(self) -> None:
        self.books = []
        self.titles_map = {}
        self.authors_map = {}
        self.formats_map = {}
        self.files = {}
        self.identifiers_map = {}

    def all_books(self):
        return list(self.books)

    def title(self, book_id):
        return self.titles_map.get(book_id, "")

    def authors(self, book_id):
        return self.authors_map.get(book_id, "")

    def formats(self, book_id):
        return self.formats_map.get(book_id, [])

    def format_file(self, book_id, fmt):
        return self.files.get((book_id, fmt))

    def identifiers(self, book_id):
        return dict(self.identifiers_map.get(book_id, {}))


def make_engine(tmp_path, graph, library, settings, add_book=None, **kwargs):
    state = StateStore(str(tmp_path / "state.sqlite"))
    engine = SyncEngine(
        graph,
        state,
        library,
        settings,
        add_book=add_book or (lambda path: 1),
        **kwargs,
    )
    return engine, state


def _local_book(library, book_id, title, authors, fmt="epub"):
    """Register a local book with a real format file on disk."""
    library.books.append(book_id)
    library.titles_map[book_id] = title
    library.authors_map[book_id] = authors
    library.formats_map[book_id] = [fmt]
    directory = tempfile.mkdtemp(prefix="onedrive-test-")
    path = os.path.join(directory, f"book-{book_id}.{fmt}")
    with open(path, "wb") as handle:
        handle.write(b"book")
    library.files[(book_id, fmt)] = (path, 10.0, 4)


def write_index(graph, *entries):
    """Make the fake folder serve an index mapping ``(book_id, item_id, name)``."""
    index = BookIndex(
        books=[
            IndexEntry(book_id=book_id, name=name, item_id=item_id, drive_id="drive")
            for book_id, item_id, name in entries
        ]
    )
    graph.files["idx"] = index.to_json().encode()
    if not any(entry.name == INDEX_FILENAME for entry in graph.recursive):
        graph.recursive.append(remote("idx", INDEX_FILENAME))


def test_filename_helpers():
    assert sanitize_filename(' a/b:c*? "d" ') == "a_b_c__ _d_"
    assert sanitize_filename("") == ""
    name = build_export_name("", "", 7, "EPUB")
    assert name == "Unknown author - Book 7 (7).epub"
    assert build_export_name("A", "B", 1, "pdf") == "B - A (1).pdf"
    # The preview mirrors the export name, with a placeholder for the book id
    # calibre has not assigned yet.
    assert rename_preview("The Book", "Jane Doe", "EPUB") == "Jane Doe - The Book (ID).epub"
    assert rename_preview("A", "B", "pdf") == "B - A (ID).pdf"
    assert rename_preview("", "", "mobi") == "Unknown author - Untitled (ID).mobi"


def test_scan_matches_and_reads_remote_metadata(tmp_path):
    graph = FakeGraph()
    graph.recursive = [
        remote("scan", "scan001.epub", size=4),
        remote("named", "Jane Doe - The Book.epub", size=4),
    ]
    library = FakeLibrary()
    _local_book(library, 1, "The Book", "Jane Doe")
    settings = Settings(drive_id="drive", folder_id="folder")
    seen = []

    def reader(path, fmt):
        seen.append((path, fmt))
        return ("The Book", "Jane Doe")

    engine, state = make_engine(
        tmp_path,
        graph,
        library,
        settings,
        metadata_reader=reader,
    )
    plan = engine.scan()
    statuses = [entry.status for entry in plan.entries]
    assert statuses.count("matched") == 1
    assert statuses.count("duplicate") == 1
    assert seen and seen[0][1] == "epub"
    assert state.get_remote_metadata("drive", "scan") == ("The Book", "Jane Doe")
    state.close()


def test_scan_previews_the_rename_of_download_rows(tmp_path):
    graph = FakeGraph()
    graph.recursive = [
        remote("scan", "scan001.epub", size=4),
        remote("plain", "Plain Name.pdf", size=4),
    ]
    library = FakeLibrary()
    _local_book(library, 1, "The Book", "Jane Doe")
    settings = Settings(drive_id="drive", folder_id="folder")
    engine, state = make_engine(
        tmp_path,
        graph,
        library,
        settings,
        metadata_reader=lambda path, fmt: (
            ("Space Odyssey", "Arthur C. Clarke") if "scan001" in path else None
        ),
    )

    plan = engine.scan()

    rows = {entry.remote.id: entry for entry in plan.entries if entry.remote is not None}
    # The probed title and authors make the preview concrete.
    assert rows["scan"].status == "download"
    assert rows["scan"].note == (
        "Will be renamed in OneDrive to Arthur C. Clarke - Space Odyssey (ID).epub after import"
    )
    # Without a probe the file name stands in for the title.
    assert rows["plain"].status == "download"
    assert rows["plain"].note == (
        "Will be renamed in OneDrive to Unknown author - Plain Name (ID).pdf after import"
    )
    state.close()


def test_scan_previews_the_rename_without_a_metadata_probe(tmp_path):
    # No local books means no probe runs at all; the file name still previews.
    graph = FakeGraph()
    graph.recursive = [remote("plain", "Plain Name.pdf", size=4)]
    library = FakeLibrary()
    settings = Settings(drive_id="drive", folder_id="folder")
    engine, state = make_engine(
        tmp_path,
        graph,
        library,
        settings,
        metadata_reader=lambda _path, _fmt: ("The Book", "Jane Doe"),
    )

    plan = engine.scan()

    assert plan.entries[0].status == "download"
    assert plan.entries[0].note == (
        "Will be renamed in OneDrive to Unknown author - Plain Name (ID).pdf after import"
    )
    state.close()


def test_scan_uses_identifiers_and_cached_metadata(tmp_path):
    graph = FakeGraph()
    graph.recursive = [remote("linked", "totally-different.epub")]
    library = FakeLibrary()
    _local_book(library, 1, "The Book", "Jane Doe")
    library.identifiers_map[1] = {"onedrive": "linked"}
    settings = Settings(drive_id="drive", folder_id="folder")
    engine, state = make_engine(tmp_path, graph, library, settings)
    plan = engine.scan()
    assert plan.entries[0].status == "matched"
    assert plan.entries[0].note == "Linked"

    graph.recursive = [remote("scan2", "scan002.epub")]
    library.identifiers_map = {}
    state.set_remote_metadata("drive", "scan2", "The Book", "Jane Doe", e_tag="")
    seen = []
    engine.metadata_reader = lambda path, fmt: seen.append(path) or ("wrong", "wrong")
    plan = engine.scan()
    assert not seen
    assert plan.entries[0].status == "matched"
    state.close()


def test_scan_forgets_links_to_files_deleted_in_onedrive(tmp_path):
    """An out-of-band clear of the folder must not leave the books linked."""
    graph = FakeGraph()
    graph.recursive = [remote("live", "keep001.epub")]
    library = FakeLibrary()
    _local_book(library, 1, "The Book", "Jane Doe")
    settings = Settings(drive_id="drive", folder_id="folder")
    engine, state = make_engine(tmp_path, graph, library, settings)
    state.link_book(BookLink(book_id=1, drive_id="drive", item_id="gone", name="The Book.epub"))
    state.link_book(BookLink(book_id=2, drive_id="drive", item_id="live", name="Keep.epub"))
    state.link_book(BookLink(book_id=3, drive_id="other", item_id="elsewhere", name="Other.epub"))

    plan = engine.scan()

    assert [link.book_id for link in engine.stale_links] == [1]
    assert state.get_link(1) is None
    assert state.get_link(2) is not None
    assert state.get_link(3) is not None
    # The book whose file vanished is offered for upload again.
    assert plan.entry("upload:1").status == "upload"
    state.close()


def test_scan_reports_stale_links_as_absent_when_the_folder_is_empty(tmp_path):
    graph = FakeGraph()
    graph.recursive = []
    library = FakeLibrary()
    _local_book(library, 1, "The Book", "Jane Doe")
    settings = Settings(drive_id="drive", folder_id="folder")
    engine, state = make_engine(tmp_path, graph, library, settings)
    state.link_book(BookLink(book_id=1, drive_id="drive", item_id="gone", name="The Book.epub"))
    messages = []

    engine.on_progress = lambda fraction, message: messages.append(message)
    engine.scan()

    assert [link.book_id for link in engine.stale_links] == [1]
    assert any("no longer in OneDrive" in message for message in messages)
    state.close()


def test_scan_ignores_metadata_failures(tmp_path):
    graph = FakeGraph()
    graph.recursive = [remote("scan", "scan001.epub")]
    library = FakeLibrary()
    _local_book(library, 1, "The Book", "Jane Doe")
    settings = Settings(drive_id="drive", folder_id="folder")

    def broken(_path, _fmt):
        raise RuntimeError("bad book")

    engine, state = make_engine(tmp_path, graph, library, settings, metadata_reader=broken)
    plan = engine.scan()
    assert plan.entries[0].status == "download"
    state.close()


def test_scan_probes_metadata_in_parallel(tmp_path):
    graph = BarrierProbeGraph(party=3)
    graph.recursive = [remote(f"f{i}", f"file{i:02d}.epub", size=4) for i in range(3)]
    library = FakeLibrary()
    _local_book(library, 1, "The Book", "Jane Doe")
    settings = Settings(drive_id="drive", folder_id="folder")
    seen = []
    engine, state = make_engine(
        tmp_path,
        graph,
        library,
        settings,
        metadata_reader=lambda _path, _fmt: seen.append(1) or ("Other", "Writer"),
    )

    plan = engine.scan()

    # Three probes ran at once, on three different worker threads.
    assert len(graph.threads) == 3
    assert len(seen) == 3
    assert [entry.status for entry in plan.entries if entry.remote is not None] == ["download"] * 3
    state.close()


def test_scan_probe_stops_queuing_after_abort(tmp_path):
    graph = FakeGraph()
    graph.recursive = [remote(f"f{i}", f"file{i:02d}.epub", size=4) for i in range(8)]
    library = FakeLibrary()
    _local_book(library, 1, "The Book", "Jane Doe")
    settings = Settings(drive_id="drive", folder_id="folder")
    engine, state = make_engine(
        tmp_path,
        graph,
        library,
        settings,
        metadata_reader=lambda _path, _fmt: ("The Book", "Jane Doe"),
        # Flips on the first finished download, i.e. mid-probe.
        should_abort=lambda: bool(graph.downloaded),
    )

    with pytest.raises(CancelledError):
        engine.scan()

    # Queueing stopped: at most the workers' in-flight probes plus what they
    # had already picked up ran, so not all eight files were downloaded.
    assert len(graph.downloaded) < 8
    state.close()


def test_scan_caches_empty_metadata_without_matching(tmp_path):
    graph = FakeGraph()
    graph.recursive = [remote("scan", "scan001.epub")]
    library = FakeLibrary()
    _local_book(library, 1, "The Book", "Jane Doe")
    settings = Settings(drive_id="drive", folder_id="folder")
    engine, state = make_engine(
        tmp_path,
        graph,
        library,
        settings,
        metadata_reader=lambda _path, _fmt: ("", ""),
    )

    plan = engine.scan()

    assert plan.entry("remote:drive:scan").status == "download"
    # The empty result is cached, so the next scan does not download again.
    assert state.get_remote_metadata("drive", "scan") == ("", "")
    downloaded = len(graph.downloaded)
    plan = engine.scan()
    assert plan.entry("remote:drive:scan").status == "download"
    assert len(graph.downloaded) == downloaded
    state.close()


def test_scan_aborts_with_cancelled_error(tmp_path):
    graph = FakeGraph()
    graph.recursive = [remote("scan", "scan001.epub")]
    library = FakeLibrary()
    _local_book(library, 1, "The Book", "Jane Doe")
    settings = Settings(drive_id="drive", folder_id="folder")
    engine, state = make_engine(
        tmp_path,
        graph,
        library,
        settings,
        should_abort=lambda: True,
    )
    with pytest.raises(CancelledError):
        engine.scan()
    state.close()


def test_apply_plan_uploads_downloads_and_deletes(tmp_path):
    graph = FakeGraph()
    library = FakeLibrary()
    _local_book(library, 1, "Upload Me", "Author")
    links = []
    settings = Settings(drive_id="drive", folder_id="folder")
    engine, state = make_engine(
        tmp_path,
        graph,
        library,
        settings,
        add_book=lambda _path: 5,
        link_book=links.append,
    )
    locals_ = [
        LocalBook(book_id=1, title="Upload Me", authors="Author", formats=("epub",)),
        LocalBook(book_id=2, title="Matched", authors="Author", formats=("epub",)),
    ]
    remotes = [
        remote("m", "Author - Matched.epub"),
        remote("extra", "Author - Matched copy.epub"),
        remote("d", "Unknown - Download.epub"),
    ]
    plan = build_reconcile_plan(locals_, remotes)
    selected = [
        entry for entry in plan.entries if entry.status in {"upload", "download", "duplicate"}
    ]
    result = engine.apply_plan(plan, selected)
    assert result.exported == 1
    assert result.imported == 1
    assert result.deleted == 1
    assert result.failed == 0
    assert graph.uploaded[0][2] == "Author - Upload Me (1).epub"
    assert graph.deleted == [("drive", "extra")]
    assert state.get_link(1).item_id == "uploaded"
    assert state.get_link(2).item_id == "m"
    assert state.get_link(5).item_id == "d"
    assert {link.book_id for link in links} >= {1, 2, 5}
    # The downloaded file gets the name an upload would have chosen for book 5.
    assert graph.renamed == [("drive", "d", "Unknown author - Book 5 (5).epub")]
    assert state.get_link(5).name == "Unknown author - Book 5 (5).epub"
    state.close()


def test_apply_plan_clears_the_rename_preview_of_imported_rows(tmp_path):
    graph = FakeGraph()
    graph.recursive = [remote("d", "scan001.epub", size=4)]
    library = FakeLibrary()
    settings = Settings(drive_id="drive", folder_id="folder")
    published = []
    engine, state = make_engine(
        tmp_path,
        graph,
        library,
        settings,
        add_book=lambda _path: 7,
        on_plan=lambda plan, _phase: published.append(plan),
    )

    plan = engine.scan()
    entry = plan.entries[0]
    assert entry.status == "download"
    assert entry.note.startswith("Will be renamed in OneDrive to")

    result = engine.apply_plan(plan, [entry])

    assert result.imported == 1
    # The finished row shows the file it ended up as, not the preview.
    final = published[-1].entry("remote:drive:d")
    assert final.status == "matched"
    assert final.note == ""
    state.close()


def test_apply_plan_without_selection_only_persists_matches(tmp_path):
    graph = FakeGraph()
    library = FakeLibrary()
    _local_book(library, 1, "The Book", "Jane Doe")
    settings = Settings(drive_id="drive", folder_id="folder")
    links = []
    engine, state = make_engine(tmp_path, graph, library, settings, link_book=links.append)
    plan = build_reconcile_plan(
        [LocalBook(book_id=1, title="The Book", authors="Jane Doe", formats=("epub",))],
        [remote("r", "Jane Doe - The Book.epub", web_url="https://onedrive.test/r")],
    )
    result = engine.apply_plan(plan, [])
    assert result.imported == result.exported == result.deleted == 0
    assert state.get_link(1).item_id == "r"
    assert links and links[0].web_url == "https://onedrive.test/r"
    state.close()


def test_apply_plan_handles_row_failures_and_folder_failure(tmp_path):
    graph = FakeGraph()
    library = FakeLibrary()
    _local_book(library, 1, "Matched", "Author")
    _local_book(library, 2, "Upload Me", "Author")
    settings = Settings(drive_id="drive", folder_id="folder")
    engine, state = make_engine(
        tmp_path,
        graph,
        library,
        settings,
        add_book=lambda _path: None,
    )
    locals_ = [
        LocalBook(book_id=1, title="Matched", authors="Author", formats=("epub",)),
        LocalBook(book_id=2, title="Upload Me", authors="Author", formats=("epub",)),
    ]
    remotes = [
        remote("m", "Author - Matched.epub"),
        remote("extra", "Author - Matched copy.epub"),
        remote("d", "Unknown - Download.epub"),
    ]
    plan = build_reconcile_plan(locals_, remotes)
    selected = [entry for entry in plan.entries if entry.selectable]
    assert {entry.status for entry in selected} == {"duplicate", "download", "upload"}
    graph.download_error = OSError("network")
    graph.delete_error = OSError("gone")
    graph.upload_error = OSError("disk full")
    result = engine.apply_plan(plan, selected)
    assert result.failed == 3
    assert len(result.errors) == 3
    state.close()

    graph.download_error = None
    graph.delete_error = None
    graph.upload_error = None
    graph.get_item_error = RuntimeError("no folder")
    engine2, state2 = make_engine(tmp_path, graph, library, settings)
    result2 = engine2.apply_plan(plan, selected)
    assert result2.failed == 1
    assert any("OneDrive folder" in error for error in result2.errors)
    state2.close()


def test_apply_plan_abort_and_link_callback_failure(tmp_path):
    graph = FakeGraph()
    library = FakeLibrary()
    _local_book(library, 1, "The Book", "Jane Doe")
    _local_book(library, 2, "Upload Me", "Author")
    settings = Settings(drive_id="drive", folder_id="folder")

    def broken_link(_link):
        raise RuntimeError("db closed")

    engine, state = make_engine(
        tmp_path,
        graph,
        library,
        settings,
        link_book=broken_link,
        should_abort=lambda: True,
    )
    plan = build_reconcile_plan(
        [
            LocalBook(book_id=1, title="The Book", authors="Jane Doe", formats=("epub",)),
            LocalBook(book_id=2, title="Upload Me", authors="Author", formats=("epub",)),
        ],
        [remote("r", "Jane Doe - The Book.epub")],
    )
    selected = plan.default_selection()
    assert any(entry.status == "upload" for entry in selected)
    result = engine.apply_plan(plan, selected)
    assert result.cancelled
    assert "Sync cancelled." in result.errors
    # Even an abort keeps the link that was already discovered.
    assert state.get_link(1).item_id == "r"
    state.close()


# -- cancellation ------------------------------------------------------------


def test_scan_cancels_during_the_metadata_probe(tmp_path):
    graph = FakeGraph()
    graph.recursive = [
        remote("scan1", "scan001.epub"),
        remote("scan2", "scan002.epub"),
    ]
    library = FakeLibrary()
    _local_book(library, 1, "The Book", "Jane Doe")
    settings = Settings(drive_id="drive", folder_id="folder")
    engine, state = make_engine(
        tmp_path,
        graph,
        library,
        settings,
        metadata_reader=lambda _path, _fmt: ("Other", "Writer"),
        should_abort=lambda: len(graph.downloaded) >= 1,
    )
    with pytest.raises(CancelledError):
        engine.scan()
    # Both probes were already on the wire when the abort came, so both finish;
    # a cancel stops queueing, it does not kill in-flight probes.
    assert len(graph.downloaded) == 2
    state.close()


# -- progressive scanning ----------------------------------------------------


def test_scan_reports_local_books_before_touching_the_network(tmp_path):
    graph = FakeGraph()
    graph.recursive = [remote("named", "Jane Doe - The Book.epub")]
    library = FakeLibrary()
    _local_book(library, 1, "The Book", "Jane Doe")
    _local_book(library, 2, "Fresh", "Jane Doe")
    settings = Settings(drive_id="drive", folder_id="folder")
    phases = []

    def on_plan(plan, phase):
        phases.append(
            (
                phase,
                [entry.status for entry in plan.entries],
                list(graph.list_calls),
            )
        )

    engine, state = make_engine(tmp_path, graph, library, settings, on_plan=on_plan)
    plan = engine.scan()

    assert [phase for phase, _statuses, _calls in phases] == [
        "library",
        "listing",
        "onedrive",
        "final",
    ]
    # The window opens with the library contents before OneDrive is touched.
    assert phases[0][2] == []
    assert phases[0][1] == ["checking", "checking"]
    # Every Graph page is reported while the listing is still running.
    assert phases[1][1] == ["checking", "checking", "checking"]
    # One flat listing, then the plan with the matched and uploadable rows.
    assert phases[2][2] == [("drive", "folder")]
    assert phases[2][1] == ["upload", "matched"]
    assert {entry.status for entry in plan.entries} == {"matched", "upload"}
    state.close()


def test_scan_reports_metadata_matches_while_probing(tmp_path, monkeypatch):
    from onedrive_sync.common import sync as sync_mod

    monkeypatch.setattr(sync_mod, "PLAN_UPDATE_INTERVAL", 0.0)
    graph = FakeGraph()
    graph.recursive = [
        remote("n1", "scan001.epub"),
        remote("n2", "scan002.epub"),
    ]
    library = FakeLibrary()
    _local_book(library, 1, "The Book", "Jane Doe")
    settings = Settings(drive_id="drive", folder_id="folder")
    phases = []
    remote_statuses = []

    def on_plan(plan, phase):
        phases.append(phase)
        remote_statuses.append([entry.status for entry in plan.entries if entry.remote is not None])

    engine, state = make_engine(
        tmp_path,
        graph,
        library,
        settings,
        metadata_reader=lambda _path, _fmt: ("The Book", "Jane Doe"),
        on_plan=on_plan,
    )
    plan = engine.scan()

    assert phases == [
        "library",
        "listing",
        "onedrive",
        "metadata",
        "metadata",
        "final",
    ]
    # The library snapshot has no remote rows; the listing snapshot shows the
    # files as soon as they are seen, the flat listing marks them as downloads
    # and the probes turn one into a match while the second becomes a duplicate
    # of the same book.
    assert remote_statuses[0] == []
    assert remote_statuses[1] == ["checking", "checking"]
    assert remote_statuses[2] == ["download", "download"]
    assert set(remote_statuses[3]) == {"download", "matched"}
    assert set(remote_statuses[4]) == {"duplicate", "matched"}
    assert {entry.status for entry in plan.entries} == {"matched", "duplicate"}
    state.close()


def test_scan_ignores_a_failing_plan_callback(tmp_path):
    graph = FakeGraph()
    graph.recursive = []
    library = FakeLibrary()
    _local_book(library, 1, "The Book", "Jane Doe")
    settings = Settings(drive_id="drive", folder_id="folder")

    def broken(_plan, _phase):
        raise RuntimeError("window closed")

    engine, state = make_engine(tmp_path, graph, library, settings, on_plan=broken)
    plan = engine.scan()
    assert plan.local_books
    state.close()


def test_scan_ignores_a_failing_progress_callback(tmp_path):
    graph = FakeGraph()
    graph.recursive = [remote("a", "a.epub")]
    library = FakeLibrary()
    _local_book(library, 1, "The Book", "Jane Doe")
    settings = Settings(drive_id="drive", folder_id="folder")

    def broken(_fraction, _message):
        raise RuntimeError("widget gone")

    engine, state = make_engine(tmp_path, graph, library, settings, on_progress=broken)
    plan = engine.scan()
    assert plan.entries
    state.close()


def test_scan_cancels_after_reading_the_library(tmp_path):
    flag = []

    class AbortingLibrary(FakeLibrary):
        def all_books(self):
            flag.append(True)
            return []

    library = AbortingLibrary()
    settings = Settings(drive_id="drive", folder_id="folder")
    engine, state = make_engine(
        tmp_path, FakeGraph(), library, settings, should_abort=lambda: bool(flag)
    )
    with pytest.raises(CancelledError):
        engine.scan()
    state.close()


def test_scan_matches_files_with_the_calibre_index(tmp_path):
    graph = FakeGraph()
    graph.recursive = [
        remote("idx", INDEX_FILENAME, size=10),
        remote("file", "zzz-totally-unknown.epub", size=4),
    ]
    write_index(graph, (1, "file", "zzz-totally-unknown.epub"))
    library = FakeLibrary()
    _local_book(library, 1, "The Book", "Jane Doe")
    settings = Settings(drive_id="drive", folder_id="folder")
    engine, state = make_engine(tmp_path, graph, library, settings)

    plan = engine.scan()

    assert plan.index_present is True
    assert plan.index_books == 1
    matched = [entry for entry in plan.entries if entry.status == "matched"]
    assert [entry.local.book_id for entry in matched] == [1]
    assert matched[0].remote.id == "file"
    assert matched[0].note == "Matched from the calibre index"
    assert {entry.status for entry in plan.entries} == {"matched"}
    assert [(drive, item) for drive, item, _path in graph.downloaded] == [("drive", "idx")]
    state.close()


def test_scan_ignores_a_broken_index_and_falls_back_to_names(tmp_path):
    graph = FakeGraph()
    graph.recursive = [
        remote("idx", INDEX_FILENAME, size=4),
        remote("named", "Jane Doe - The Book.epub", size=4),
    ]
    graph.files["idx"] = b"{ this is not json"
    library = FakeLibrary()
    _local_book(library, 1, "The Book", "Jane Doe")
    settings = Settings(drive_id="drive", folder_id="folder")
    engine, state = make_engine(tmp_path, graph, library, settings)

    plan = engine.scan()

    assert plan.index_present is False
    matched = [entry for entry in plan.entries if entry.status == "matched"]
    assert matched[0].note == "Matched automatically"
    state.close()


def test_upload_all_uploads_missing_books_and_writes_the_index(tmp_path):
    graph = FakeGraph()
    graph.recursive = [remote("existing", "Jane Doe - One (1).epub", size=4)]
    library = FakeLibrary()
    _local_book(library, 1, "One", "Jane Doe")
    _local_book(library, 2, "Two", "Jane Doe")
    settings = Settings(drive_id="drive", folder_id="folder", export_enabled=True)
    engine, state = make_engine(tmp_path, graph, library, settings)

    result = engine.upload_all()

    assert result.exported == 1
    assert state.get_link(1).item_id == "existing"
    assert state.get_link(2).name == "Jane Doe - Two (2).epub"
    index_calls = [call for call in graph.uploaded if call[2] == INDEX_FILENAME]
    assert len(index_calls) == 1
    assert index_calls[0][4] is None  # no index existed yet
    assert index_calls[0][5] == "replace"
    payload = json.loads(graph.uploaded_bytes[INDEX_FILENAME])
    assert {book["book_id"] for book in payload["books"]} == {1, 2}
    assert payload["version"] == 1
    state.close()


def test_upload_all_links_indexed_files_without_uploading_them(tmp_path):
    graph = FakeGraph()
    graph.recursive = [
        remote("idx", INDEX_FILENAME, size=10),
        remote("file", "some-weird-name.epub", size=4),
    ]
    write_index(graph, (1, "file", "some-weird-name.epub"))
    library = FakeLibrary()
    _local_book(library, 1, "The Book", "Jane Doe")
    settings = Settings(drive_id="drive", folder_id="folder", export_enabled=True)
    engine, state = make_engine(tmp_path, graph, library, settings)

    result = engine.upload_all()

    assert result.exported == 0
    assert state.get_link(1).item_id == "file"
    index_calls = [call for call in graph.uploaded if call[2] == INDEX_FILENAME]
    assert index_calls[0][4] == "idx"  # updated in place
    payload = json.loads(graph.uploaded_bytes[INDEX_FILENAME])
    assert payload["books"] == [
        {
            "book_id": 1,
            "name": "some-weird-name.epub",
            "item_id": "file",
            "drive_id": "drive",
            "format": "epub",
            "size": 4,
            "e_tag": "",
        }
    ]
    state.close()


def test_download_all_imports_everything_without_matching(tmp_path):
    graph = FakeGraph()
    graph.recursive = [
        remote("a", "Jane Doe - The Book.epub", size=4),
        remote("b", "notes.txt", size=4),
        remote("c", "cover.jpg", size=4),
    ]
    library = FakeLibrary()
    _local_book(library, 1, "The Book", "Jane Doe")
    settings = Settings(drive_id="drive", folder_id="folder")
    ids = iter([10, 11])
    engine, state = make_engine(
        tmp_path,
        graph,
        library,
        settings,
        add_book=lambda _path: next(ids),
    )

    result = engine.download_all()

    assert result.imported == 2  # the duplicate of book 1 is imported as well
    assert result.skipped == 0
    assert [item_id for _drive, item_id, _path in graph.downloaded] == ["a", "b"]
    assert state.is_imported("drive", "a")
    assert state.get_link(10).item_id == "a"
    assert INDEX_FILENAME in graph.uploaded_bytes
    state.close()


def test_download_all_skips_files_it_imported_before(tmp_path):
    graph = FakeGraph()
    graph.recursive = [remote("a", "Jane Doe - The Book.epub", size=4)]
    library = FakeLibrary()
    _local_book(library, 1, "The Book", "Jane Doe")
    settings = Settings(drive_id="drive", folder_id="folder")
    engine, state = make_engine(tmp_path, graph, library, settings, add_book=lambda _path: 10)

    first = engine.download_all()
    second = engine.download_all()

    assert (first.imported, first.skipped) == (1, 0)
    assert (second.imported, second.skipped) == (0, 1)
    state.close()


def imported_book(library):
    """An add_book stand-in that registers the imported book's metadata."""

    def add_book(_path):
        library.books.append(7)
        library.titles_map[7] = "The Book"
        library.authors_map[7] = "Jane Doe"
        return 7

    return add_book


def test_download_all_renames_imported_files_to_the_export_name(tmp_path):
    graph = FakeGraph()
    graph.recursive = [remote("d", "scan001.epub", size=4)]
    library = FakeLibrary()
    settings = Settings(drive_id="drive", folder_id="folder")
    engine, state = make_engine(tmp_path, graph, library, settings, add_book=imported_book(library))

    result = engine.download_all()

    assert result.imported == 1
    assert graph.renamed == [("drive", "d", "Jane Doe - The Book (7).epub")]
    link = state.get_link(7)
    assert link.item_id == "d"
    assert link.name == "Jane Doe - The Book (7).epub"
    # The import record and the folder index describe the renamed file.
    assert state.get_import_by_book(7).name == "Jane Doe - The Book (7).epub"
    index = BookIndex.from_json(graph.uploaded_bytes[INDEX_FILENAME].decode())
    assert [entry.name for entry in index.books] == ["Jane Doe - The Book (7).epub"]
    state.close()


def test_download_all_keeps_a_name_that_already_matches(tmp_path):
    graph = FakeGraph()
    graph.recursive = [remote("d", "jane doe - the book (7).epub", size=4)]
    library = FakeLibrary()
    settings = Settings(drive_id="drive", folder_id="folder")
    engine, state = make_engine(tmp_path, graph, library, settings, add_book=imported_book(library))

    result = engine.download_all()

    assert result.imported == 1
    assert graph.renamed == []  # the file already follows the scheme
    assert state.get_link(7).name == "jane doe - the book (7).epub"
    state.close()


def test_download_all_keeps_the_name_when_the_target_is_taken(tmp_path):
    graph = FakeGraph()
    graph.recursive = [remote("d", "scan001.epub", size=4)]
    graph.rename_error = GraphError(409, "itemAlreadyExists")
    library = FakeLibrary()
    settings = Settings(drive_id="drive", folder_id="folder")
    engine, state = make_engine(tmp_path, graph, library, settings, add_book=imported_book(library))

    result = engine.download_all()

    assert result.imported == 1  # the book is in calibre either way
    assert result.failed == 0
    assert len(result.errors) == 1
    assert "already used" in result.errors[0]
    assert state.get_link(7).name == "scan001.epub"
    state.close()


def test_download_all_reports_a_failing_rename(tmp_path):
    graph = FakeGraph()
    graph.recursive = [remote("d", "scan001.epub", size=4)]
    graph.rename_error = GraphError(403, "accessDenied")
    library = FakeLibrary()
    settings = Settings(drive_id="drive", folder_id="folder")
    engine, state = make_engine(tmp_path, graph, library, settings, add_book=imported_book(library))

    result = engine.download_all()

    assert result.imported == 1
    assert result.failed == 0
    assert any("Could not rename" in error for error in result.errors)
    assert state.get_link(7).name == "scan001.epub"
    state.close()


def test_download_all_keeps_the_name_when_the_book_metadata_is_gone(tmp_path):
    graph = FakeGraph()
    graph.recursive = [remote("d", "scan001.epub", size=4)]
    library = FakeLibrary()

    def broken_title(_book_id):
        raise RuntimeError("book vanished")

    library.title = broken_title
    settings = Settings(drive_id="drive", folder_id="folder")
    engine, state = make_engine(tmp_path, graph, library, settings, add_book=imported_book(library))

    result = engine.download_all()

    assert result.imported == 1
    assert result.errors == []  # the import succeeded; only the log mentions it
    assert graph.renamed == []
    assert state.get_link(7).name == "scan001.epub"
    state.close()


def test_clear_backup_deletes_the_folder_and_forgets_state(tmp_path):
    graph = FakeGraph()
    graph.recursive = [remote("a", "a.epub"), remote("sub", "Sub", folder=True)]
    library = FakeLibrary()
    _local_book(library, 1, "The Book", "Jane Doe")
    settings = Settings(drive_id="drive", folder_id="folder")
    engine, state = make_engine(tmp_path, graph, library, settings)
    state.link_book(BookLink(book_id=1, drive_id="drive", item_id="a", name="a.epub"))
    state.mark_exported(
        ExportRecord(book_id=1, fmt="epub", drive_id="drive", item_id="a", name="a.epub")
    )
    state.mark_imported("drive", "inner", name="inner.epub")
    state.set_remote_metadata("drive", "a", "Title", "Author")
    state.set_delta_link("drive", "folder", "delta")

    result = engine.clear_backup()

    assert result.deleted == 2
    assert graph.deleted == [("drive", "a"), ("drive", "sub")]
    assert state.get_link(1) is None
    assert state.get_export(1, "epub") is None
    # Everything for the emptied drive is forgotten, including older records.
    assert not state.is_imported("drive", "inner")
    assert state.get_remote_metadata("drive", "a") is None
    assert state.get_delta_link("drive", "folder") == ""
    state.close()


def test_clear_backup_keeps_state_when_cancelled(tmp_path):
    graph = FakeGraph()
    graph.recursive = [remote("a", "a.epub"), remote("b", "b.epub")]
    library = FakeLibrary()
    _local_book(library, 1, "The Book", "Jane Doe")
    settings = Settings(drive_id="drive", folder_id="folder")
    engine, state = make_engine(
        tmp_path,
        graph,
        library,
        settings,
        should_abort=lambda: len(graph.deleted) >= 1,
    )
    state.link_book(BookLink(book_id=1, drive_id="drive", item_id="a", name="a.epub"))

    result = engine.clear_backup()

    assert result.cancelled
    assert result.deleted == 1
    assert state.get_link(1) is not None
    state.close()


def test_index_available_only_when_usable(tmp_path):
    graph = FakeGraph()
    library = FakeLibrary()
    settings = Settings(drive_id="drive", folder_id="folder")
    engine, state = make_engine(tmp_path, graph, library, settings)

    assert engine.index_available() is False

    graph.recursive = [remote("idx", INDEX_FILENAME)]
    graph.files["idx"] = b"not json"
    assert engine.index_available() is False

    write_index(graph, (1, "file", "a.epub"))
    assert engine.index_available() is True
    state.close()


def test_index_check_reads_the_file_without_listing_the_folder(tmp_path):
    graph = FakeGraph()
    write_index(graph, (1, "file", "a.epub"))
    library = FakeLibrary()
    settings = Settings(drive_id="drive", folder_id="folder", folder_path="/data/ebook")
    engine, state = make_engine(tmp_path, graph, library, settings)

    assert engine.index_available() is True
    # A folder with thousands of files must not be listed just for one known file.
    assert graph.list_calls == []
    state.close()


def test_index_check_verifies_the_folder_when_the_file_is_missing(tmp_path):
    graph = FakeGraph()
    library = FakeLibrary()
    settings = Settings(drive_id="drive", folder_id="folder")
    engine, state = make_engine(tmp_path, graph, library, settings)

    assert engine.index_available() is False
    assert graph.get_item_calls == [("drive", "folder")]
    state.close()


def test_index_check_reports_a_folder_that_is_gone(tmp_path):
    graph = FakeGraph()
    graph.get_item_error = GraphError(404, "item not found")
    library = FakeLibrary()
    settings = Settings(drive_id="drive", folder_id="folder")
    engine, state = make_engine(tmp_path, graph, library, settings)

    with pytest.raises(GraphError) as caught:
        engine.index_available()

    assert caught.value.status == 404
    state.close()


def test_index_check_is_skipped_when_cancelled(tmp_path):
    graph = FakeGraph()
    library = FakeLibrary()
    settings = Settings(drive_id="drive", folder_id="folder")
    engine, state = make_engine(tmp_path, graph, library, settings, should_abort=lambda: True)

    assert engine.index_available() is False
    assert graph.list_calls == []
    state.close()


def test_scan_cancels_while_the_folder_is_being_listed(tmp_path):
    graph = FakeGraph()
    graph.recursive = [remote("book", "Jane Doe - The Book.epub")]
    library = FakeLibrary()
    _local_book(library, 1, "The Book", "Jane Doe")
    settings = Settings(drive_id="drive", folder_id="folder")
    calls = {"n": 0}

    def abort_at_the_listing_page():
        calls["n"] += 1
        return calls["n"] >= 3

    engine, state = make_engine(
        tmp_path, graph, library, settings, should_abort=abort_at_the_listing_page
    )

    with pytest.raises(CancelledError):
        engine.scan()

    assert graph.list_calls == [("drive", "folder")]
    state.close()


def test_scan_cancels_right_after_the_listing(tmp_path):
    graph = FakeGraph()
    graph.recursive = [remote("book", "Jane Doe - The Book.epub")]
    library = FakeLibrary()
    _local_book(library, 1, "The Book", "Jane Doe")
    settings = Settings(drive_id="drive", folder_id="folder")
    calls = {"n": 0}

    def abort_after_the_listing():
        calls["n"] += 1
        return calls["n"] >= 4

    engine, state = make_engine(
        tmp_path, graph, library, settings, should_abort=abort_after_the_listing
    )

    with pytest.raises(CancelledError):
        engine.scan()

    assert graph.list_calls == [("drive", "folder")]
    state.close()


def test_listing_never_enters_subfolders(tmp_path):
    graph = FakeGraph()
    graph.recursive = [
        remote("book", "Jane Doe - The Book.epub"),
        remote("sub", "Sub", folder=True),
        remote("gone", "gone.epub", deleted=True),
    ]
    library = FakeLibrary()
    _local_book(library, 1, "The Book", "Jane Doe")
    settings = Settings(drive_id="drive", folder_id="folder")
    engine, state = make_engine(tmp_path, graph, library, settings)

    plan = engine.scan()

    assert [entry.remote.id for entry in plan.entries if entry.remote is not None] == ["book"]
    assert graph.list_calls == [("drive", "folder")]
    state.close()


def test_upload_all_stops_before_listing_when_cancelled(tmp_path):
    graph = FakeGraph()
    library = FakeLibrary()
    _local_book(library, 1, "The Book", "Jane Doe")
    settings = Settings(drive_id="drive", folder_id="folder")
    engine, state = make_engine(tmp_path, graph, library, settings, should_abort=lambda: True)

    result = engine.upload_all()

    assert result.cancelled
    assert graph.list_calls == []
    state.close()


def test_upload_all_stops_after_listing_when_cancelled(tmp_path):
    graph = FakeGraph()
    graph.recursive = [remote("a", "a.epub")]
    library = FakeLibrary()
    settings = Settings(drive_id="drive", folder_id="folder")
    calls = {"count": 0}

    def abort():
        calls["count"] += 1
        return calls["count"] >= 2

    engine, state = make_engine(tmp_path, graph, library, settings, should_abort=abort)

    result = engine.upload_all()

    assert result.cancelled
    assert graph.list_calls == [("drive", "folder")]
    state.close()


def test_upload_all_reports_a_failing_index_write(tmp_path):
    graph = FakeGraph()
    graph.recursive = [
        remote("idx", INDEX_FILENAME, size=10),
        remote("file", "Jane Doe - The Book.epub"),
    ]
    write_index(graph, (1, "file", "Jane Doe - The Book.epub"))
    library = FakeLibrary()
    _local_book(library, 1, "The Book", "Jane Doe")
    settings = Settings(drive_id="drive", folder_id="folder")
    engine, state = make_engine(tmp_path, graph, library, settings)
    graph.upload_error = OSError("disk full")

    result = engine.upload_all()

    assert result.exported == 0
    assert result.failed == 1
    assert any("OneDrive index" in error for error in result.errors)
    state.close()


def test_download_all_stops_when_cancelled(tmp_path):
    graph = FakeGraph()
    graph.recursive = [remote("a", "a.epub")]
    library = FakeLibrary()
    settings = Settings(drive_id="drive", folder_id="folder")
    engine, state = make_engine(tmp_path, graph, library, settings, should_abort=lambda: True)

    result = engine.download_all()

    assert result.cancelled
    assert graph.downloaded == []
    state.close()


def test_download_all_reports_a_failing_download(tmp_path):
    graph = FakeGraph()
    graph.recursive = [remote("a", "a.epub")]
    graph.download_error = OSError("network")
    library = FakeLibrary()
    settings = Settings(drive_id="drive", folder_id="folder")
    engine, state = make_engine(tmp_path, graph, library, settings)

    result = engine.download_all()

    assert result.imported == 0
    assert result.failed == 1
    assert any("a.epub" in error for error in result.errors)
    state.close()


def test_clear_backup_keeps_state_when_a_delete_fails(tmp_path):
    graph = FakeGraph()
    graph.recursive = [remote("a", "a.epub"), remote("b", "b.epub")]
    graph.delete_error = OSError("gone")
    library = FakeLibrary()
    settings = Settings(drive_id="drive", folder_id="folder")
    engine, state = make_engine(tmp_path, graph, library, settings)
    state.link_book(BookLink(book_id=1, drive_id="drive", item_id="a", name="a.epub"))

    result = engine.clear_backup()

    assert result.deleted == 0
    assert result.failed == 2
    assert state.get_link(1) is not None
    state.close()


def test_scan_aborts_before_reading_the_library(tmp_path):
    graph = FakeGraph()
    library = FakeLibrary()
    settings = Settings(drive_id="drive", folder_id="folder")
    engine, state = make_engine(tmp_path, graph, library, settings, should_abort=lambda: True)

    with pytest.raises(CancelledError):
        engine.scan()
    assert graph.list_calls == []
    state.close()


# -- bulk actions: cancellation and per-row guards ---------------------------


def test_upload_all_stops_between_uploads_when_cancelled(tmp_path):
    """A sequential pass (``upload_workers = 1``) never starts the next file."""
    graph = FakeGraph()
    library = FakeLibrary()
    _local_book(library, 1, "One", "Jane Doe")
    _local_book(library, 2, "Two", "Jane Doe")
    settings = Settings(drive_id="drive", folder_id="folder", upload_workers=1)
    engine, state = make_engine(
        tmp_path,
        graph,
        library,
        settings,
        should_abort=lambda: len(graph.uploaded) >= 1,
    )

    result = engine.upload_all()

    assert result.cancelled
    assert result.exported == 1
    assert "Sync cancelled." in result.errors
    assert [call[2] for call in graph.uploaded if call[2] != INDEX_FILENAME] == [
        "Jane Doe - One (1).epub"
    ]
    # A cancelled pass is a pause, so the index is written anyway: the folder
    # already in OneDrive has to describe itself to the next scan.
    index = json.loads(graph.uploaded_bytes[INDEX_FILENAME])
    assert [book["name"] for book in index["books"]] == ["Jane Doe - One (1).epub"]
    state.close()


def test_upload_all_cancels_the_uploads_that_never_started(tmp_path):
    """Concurrent uploads: queueing stops, the file in flight is not cut off."""
    library = FakeLibrary()
    _local_book(library, 1, "One", "Jane Doe")
    _local_book(library, 2, "Two", "Jane Doe")
    started = threading.Event()
    release = threading.Event()
    graph = GatingGraph(started, release)
    settings = Settings(drive_id="drive", folder_id="folder", upload_workers=1)

    def should_abort():
        if not started.is_set():
            return False
        release.set()  # let the running upload finish, then stop the pass
        return True

    engine, state = make_engine(tmp_path, graph, library, settings, should_abort=should_abort)

    result = engine.upload_all()

    assert result.cancelled
    assert result.exported == 0
    assert [call[2] for call in graph.uploaded] == ["Jane Doe - One (1).epub"]
    state.close()


def test_uploads_run_in_parallel_up_to_the_configured_workers(tmp_path):
    """Three workers mean three files on the wire, not three files per second."""
    graph = ConcurrencyGraph(party=3)
    library = FakeLibrary()
    for book_id in range(1, 7):
        _local_book(library, book_id, f"Book {book_id}", "Jane Doe")
    settings = Settings(drive_id="drive", folder_id="folder", upload_workers=3)
    engine, state = make_engine(tmp_path, graph, library, settings)

    result = engine.upload_all()

    assert result.exported == 6
    assert result.failed == 0
    assert graph.max_in_flight == 3
    # The pool, not the caller's thread, performs the network requests.
    assert threading.get_ident() not in graph.threads
    state.close()


def test_a_pass_waits_for_uploads_that_are_still_in_flight(tmp_path):
    """The queue can drain before every upload is done; the loop keeps waiting.

    Four workers cover four books, so the first batch already empties the
    queue: the ``while queue or pending`` loop must then keep waiting for the
    files that are still on the wire instead of ending the pass early.
    """
    library = FakeLibrary()
    for book_id in range(1, 5):
        _local_book(library, book_id, f"Book {book_id}", "Jane Doe")
    started = threading.Event()
    release = threading.Event()
    graph = GatingGraph(started, release)
    settings = Settings(drive_id="drive", folder_id="folder", upload_workers=4)

    def should_abort():
        if started.is_set():
            release.set()  # the files are on the wire; let them finish
        return False

    engine, state = make_engine(tmp_path, graph, library, settings, should_abort=should_abort)

    result = engine.upload_all()

    assert result.exported == 4
    assert result.cancelled is False
    state.close()


def test_one_worker_uploads_exactly_one_file_at_a_time(tmp_path):
    graph = ConcurrencyGraph(party=1)
    library = FakeLibrary()
    for book_id in range(1, 4):
        _local_book(library, book_id, f"Book {book_id}", "Jane Doe")
    settings = Settings(drive_id="drive", folder_id="folder", upload_workers=1)
    engine, state = make_engine(tmp_path, graph, library, settings)

    result = engine.upload_all()

    assert result.exported == 3
    assert graph.max_in_flight == 1
    state.close()


def test_the_sync_state_is_written_on_the_callers_thread(tmp_path):
    """Calibre and SQLite stay serial; only Graph runs in the pool."""
    graph = ConcurrencyGraph(party=2)
    library = FakeLibrary()
    for book_id in (1, 2):
        _local_book(library, book_id, f"Book {book_id}", "Jane Doe")
    settings = Settings(drive_id="drive", folder_id="folder", upload_workers=2)
    engine, state = make_engine(tmp_path, graph, library, settings)
    written = []
    mark_exported = state.mark_exported

    def spy(record):
        written.append(threading.get_ident())
        return mark_exported(record)

    state.mark_exported = spy
    try:
        engine.upload_all()
    finally:
        state.close()

    assert len(written) == 2
    assert written == [threading.get_ident()] * 2
    assert threading.get_ident() not in graph.threads


def test_upload_all_reports_a_failing_upload(tmp_path):
    graph = FakeGraph()
    library = FakeLibrary()
    _local_book(library, 1, "One", "Jane Doe")
    settings = Settings(drive_id="drive", folder_id="folder")
    graph.upload_error = OSError("disk full")
    engine, state = make_engine(tmp_path, graph, library, settings)

    result = engine.upload_all()

    assert result.exported == 0
    assert result.failed == 1
    assert len(result.errors) == 1
    assert "disk full" in result.errors[0]
    # The failed row is named so the user knows which book broke.
    assert "One — Jane Doe (#1)" in result.errors[0]
    state.close()


def test_download_all_stops_between_downloads_when_cancelled(tmp_path):
    graph = FakeGraph()
    graph.recursive = [remote("a", "a.epub"), remote("b", "b.epub")]
    library = FakeLibrary()
    settings = Settings(drive_id="drive", folder_id="folder")
    engine, state = make_engine(
        tmp_path,
        graph,
        library,
        settings,
        add_book=lambda _path: 10,
        should_abort=lambda: len(graph.downloaded) >= 1,
    )

    result = engine.download_all()

    assert result.cancelled
    assert result.imported == 1
    assert "Sync cancelled." in result.errors
    # The imported file is in the index, so a paused import can be finished
    # later without importing it twice.
    index = json.loads(graph.uploaded_bytes[INDEX_FILENAME])
    assert [book["item_id"] for book in index["books"]] == ["a"]
    state.close()


def test_download_all_ignores_a_failing_index_write(tmp_path):
    graph = FailingIndexGraph()
    graph.recursive = [remote("a", "a.epub")]
    library = FakeLibrary()
    settings = Settings(drive_id="drive", folder_id="folder")
    engine, state = make_engine(tmp_path, graph, library, settings, add_book=lambda _path: 10)

    result = engine.download_all()

    # The imported books stay imported; only the index is lost.
    assert result.imported == 1
    assert result.failed == 0
    assert result.errors == []
    assert INDEX_FILENAME not in graph.uploaded_bytes
    state.close()


def test_clear_backup_stops_before_listing_when_cancelled(tmp_path):
    graph = FakeGraph()
    graph.recursive = [remote("a", "a.epub")]
    library = FakeLibrary()
    settings = Settings(drive_id="drive", folder_id="folder")
    engine, state = make_engine(tmp_path, graph, library, settings, should_abort=lambda: True)

    result = engine.clear_backup()

    assert result.cancelled
    assert "Sync cancelled." in result.errors
    assert graph.deleted == []
    assert graph.list_calls == []
    state.close()


def test_apply_plan_ignores_a_failing_index_write(tmp_path):
    graph = FailingIndexGraph()
    library = FakeLibrary()
    _local_book(library, 1, "Upload Me", "Author")
    settings = Settings(drive_id="drive", folder_id="folder")
    engine, state = make_engine(tmp_path, graph, library, settings)
    plan = build_reconcile_plan(
        [LocalBook(book_id=1, title="Upload Me", authors="Author", formats=("epub",))],
        [],
    )
    selected = [entry for entry in plan.entries if entry.selectable]

    result = engine.apply_plan(plan, selected)

    assert result.exported == 1
    assert result.failed == 0
    assert result.errors == []
    state.close()


# -- local book helpers ------------------------------------------------------


def test_local_book_adds_an_extra_format_on_request(tmp_path):
    graph = FakeGraph()
    library = FakeLibrary()
    _local_book(library, 1, "The Book", "Jane Doe", fmt="epub")
    settings = Settings(drive_id="drive", folder_id="folder")
    engine, state = make_engine(tmp_path, graph, library, settings)

    book = engine._local_book(1, extra_format="PDF")

    assert book.formats == ("epub", "pdf")
    # An already known format is not added twice.
    assert engine._local_book(1, extra_format="epub").formats == ("epub",)
    state.close()


def test_scan_survives_failing_identifier_lookups(tmp_path):
    class BrokenIdentifiers(FakeLibrary):
        def identifiers(self, book_id):
            raise RuntimeError("metadata locked")

    graph = FakeGraph()
    graph.recursive = [remote("named", "Jane Doe - The Book.epub")]
    library = BrokenIdentifiers()
    _local_book(library, 1, "The Book", "Jane Doe")
    settings = Settings(drive_id="drive", folder_id="folder")
    engine, state = make_engine(tmp_path, graph, library, settings)

    plan = engine.scan()

    # Broken book metadata must never stop a scan.
    assert plan.local_books[0].identifiers == {}
    assert plan.entries[0].status == "matched"
    state.close()


def test_local_book_falls_back_to_epub_when_the_preferred_format_is_absent(tmp_path):
    graph = FakeGraph()
    library = FakeLibrary()
    _local_book(library, 1, "The Book", "Jane Doe", fmt="epub")
    settings = Settings(drive_id="drive", folder_id="folder", export_format="pdf")
    engine, state = make_engine(tmp_path, graph, library, settings)

    book = engine._local_book(1)

    # The pdf preference has no file, so the epub one supplies size and mtime.
    assert book.formats == ("epub",)
    assert (book.size, book.mtime) == (4, 10.0)
    state.close()


# -- metadata probing --------------------------------------------------------


def test_scan_skips_the_metadata_probe_when_no_ebook_is_listed(tmp_path):
    graph = FakeGraph()
    graph.recursive = [remote("notes", "notes.txt")]
    library = FakeLibrary()
    _local_book(library, 1, "The Book", "Jane Doe")
    settings = Settings(drive_id="drive", folder_id="folder")
    seen = []
    engine, state = make_engine(
        tmp_path,
        graph,
        library,
        settings,
        metadata_reader=lambda path, fmt: seen.append(path) or ("The Book", "Jane Doe"),
    )

    plan = engine.scan()

    assert plan.local_books
    assert seen == []
    assert graph.downloaded == []
    state.close()


def test_scan_keeps_files_whose_metadata_could_not_be_read(tmp_path):
    graph = FakeGraph()
    graph.recursive = [remote("scan", "scan001.epub")]
    library = FakeLibrary()
    _local_book(library, 1, "The Book", "Jane Doe")
    settings = Settings(drive_id="drive", folder_id="folder")
    engine, state = make_engine(
        tmp_path,
        graph,
        library,
        settings,
        metadata_reader=lambda _path, _fmt: None,
    )

    plan = engine.scan()

    assert plan.entry("remote:drive:scan").status == "download"
    assert state.get_remote_metadata("drive", "scan") is None
    state.close()


# -- row-level guards --------------------------------------------------------


def test_apply_plan_reports_an_upload_row_without_a_local_book(tmp_path):
    graph = FakeGraph()
    library = FakeLibrary()
    settings = Settings(drive_id="drive", folder_id="folder")
    engine, state = make_engine(tmp_path, graph, library, settings)
    entry = ReconcileEntry(key="upload:none", status="upload")

    result = engine.apply_plan(ReconcilePlan(entries=[entry]), [entry])

    assert result.failed == 1
    assert "No local book for this row." in result.errors[0]
    assert graph.uploaded == []
    state.close()


def test_apply_plan_skips_an_upload_row_without_a_syncable_format(tmp_path):
    graph = FakeGraph()
    library = FakeLibrary()
    settings = Settings(drive_id="drive", folder_id="folder")
    engine, state = make_engine(tmp_path, graph, library, settings)
    entry = ReconcileEntry(
        key="upload:1",
        status="upload",
        local=LocalBook(book_id=1, title="Only MOBI", authors="Author", formats=("mobi",)),
    )

    result = engine.apply_plan(ReconcilePlan(entries=[entry]), [entry])

    assert result.skipped == 1
    assert result.exported == 0
    assert result.failed == 0
    assert graph.uploaded == []
    state.close()


def test_apply_plan_skips_an_upload_row_whose_file_is_missing(tmp_path):
    graph = FakeGraph()
    library = FakeLibrary()
    # The book claims an epub but calibre has no file for it.
    library.books.append(1)
    library.titles_map[1] = "The Book"
    library.authors_map[1] = "Jane Doe"
    library.formats_map[1] = ["epub"]
    settings = Settings(drive_id="drive", folder_id="folder")
    engine, state = make_engine(tmp_path, graph, library, settings)
    plan = build_reconcile_plan(
        [LocalBook(book_id=1, title="The Book", authors="Jane Doe", formats=("epub",))],
        [],
    )
    selected = [entry for entry in plan.entries if entry.selectable]

    result = engine.apply_plan(plan, selected)

    assert result.skipped == 1
    assert result.failed == 0
    assert graph.uploaded == []
    state.close()


def test_apply_plan_reuses_the_item_id_of_the_previous_export(tmp_path):
    graph = FakeGraph()
    library = FakeLibrary()
    _local_book(library, 2, "Two", "Jane Doe")
    settings = Settings(drive_id="drive", folder_id="folder")
    engine, state = make_engine(tmp_path, graph, library, settings)
    state.mark_exported(
        ExportRecord(
            book_id=2,
            fmt="epub",
            drive_id="drive",
            item_id="exported",
            name="Jane Doe - Two (2).epub",
        )
    )
    plan = build_reconcile_plan(
        [LocalBook(book_id=2, title="Two", authors="Jane Doe", formats=("epub",))],
        [],
    )
    selected = [entry for entry in plan.entries if entry.selectable]

    result = engine.apply_plan(plan, selected)

    assert result.exported == 1
    # The unchanged name means the existing item is replaced in place.
    assert graph.uploaded[0][4] == "exported"
    state.close()


def test_apply_plan_reuses_the_item_id_of_the_linked_file(tmp_path):
    graph = FakeGraph()
    library = FakeLibrary()
    _local_book(library, 2, "Two", "Jane Doe")
    settings = Settings(drive_id="drive", folder_id="folder")
    engine, state = make_engine(tmp_path, graph, library, settings)
    state.link_book(BookLink(book_id=2, drive_id="drive", item_id="linked", name="Old.epub"))
    plan = build_reconcile_plan(
        [LocalBook(book_id=2, title="Two", authors="Jane Doe", formats=("epub",))],
        [],
    )
    selected = [entry for entry in plan.entries if entry.selectable]

    result = engine.apply_plan(plan, selected)

    assert result.exported == 1
    # Without an export record the stored link still points at the same format.
    assert graph.uploaded[0][4] == "linked"
    state.close()


def test_apply_plan_reports_a_download_row_without_a_remote_file(tmp_path):
    graph = FakeGraph()
    library = FakeLibrary()
    settings = Settings(drive_id="drive", folder_id="folder")
    engine, state = make_engine(tmp_path, graph, library, settings)
    entry = ReconcileEntry(key="remote:drive:none", status="download")

    result = engine.apply_plan(ReconcilePlan(entries=[entry]), [entry])

    assert result.failed == 1
    assert "No OneDrive file for this row." in result.errors[0]
    assert result.imported == 0
    state.close()


def test_apply_plan_reports_a_download_row_without_a_book_id(tmp_path):
    graph = FakeGraph()
    graph.recursive = [remote("d", "Unknown - Download.epub")]
    library = FakeLibrary()
    settings = Settings(drive_id="drive", folder_id="folder")
    engine, state = make_engine(tmp_path, graph, library, settings, add_book=lambda _path: None)
    entry = ReconcileEntry(
        key="remote:drive:d",
        status="download",
        remote=remote("d", "Unknown - Download.epub"),
    )

    result = engine.apply_plan(ReconcilePlan(entries=[entry]), [entry])

    assert result.failed == 1
    assert "calibre did not return a book id." in result.errors[0]
    assert result.imported == 0
    state.close()


def test_apply_plan_reports_a_delete_row_without_a_remote_file(tmp_path):
    graph = FakeGraph()
    library = FakeLibrary()
    settings = Settings(drive_id="drive", folder_id="folder")
    engine, state = make_engine(tmp_path, graph, library, settings)
    entry = ReconcileEntry(key="remote:drive:none", status="duplicate")

    result = engine.apply_plan(ReconcilePlan(entries=[entry]), [entry])

    assert result.failed == 1
    assert "No OneDrive file for this row." in result.errors[0]
    assert graph.deleted == []
    state.close()


def test_apply_plan_removes_the_link_of_a_deleted_duplicate(tmp_path):
    graph = FakeGraph()
    library = FakeLibrary()
    _local_book(library, 1, "The Book", "Jane Doe")
    settings = Settings(drive_id="drive", folder_id="folder")
    engine, state = make_engine(tmp_path, graph, library, settings)
    # An older book of another library points at the copy that gets deleted.
    state.link_book(BookLink(book_id=9, drive_id="drive", item_id="extra", name="Copy.epub"))
    plan = build_reconcile_plan(
        [LocalBook(book_id=1, title="The Book", authors="Jane Doe", formats=("epub",))],
        [
            remote("m", "Jane Doe - The Book.epub"),
            remote("extra", "Jane Doe - The Book copy.epub"),
        ],
    )
    selected = [entry for entry in plan.entries if entry.status == "duplicate"]

    result = engine.apply_plan(plan, selected)

    assert result.deleted == 1
    assert graph.deleted == [("drive", "extra")]
    assert state.get_link(9) is None
    state.close()


# -- calibre index -----------------------------------------------------------


def test_index_check_raises_for_a_failing_index_download(tmp_path):
    graph = FakeGraph()
    write_index(graph, (1, "file", "a.epub"))
    graph.download_error = GraphError(500, "server error")
    library = FakeLibrary()
    settings = Settings(drive_id="drive", folder_id="folder")
    engine, state = make_engine(tmp_path, graph, library, settings)

    with pytest.raises(GraphError) as caught:
        engine.index_available()

    # Only a missing index is normal; a broken drive must surface.
    assert caught.value.status == 500
    state.close()


def test_index_write_skips_links_without_an_item_id_or_name(tmp_path):
    graph = FakeGraph()
    graph.recursive = [remote("a", "a.epub")]
    library = FakeLibrary()
    settings = Settings(drive_id="drive", folder_id="folder")
    engine, state = make_engine(tmp_path, graph, library, settings, add_book=lambda _path: 10)
    state.link_book(BookLink(book_id=1, drive_id="drive", item_id="", name=""))

    result = engine.download_all()

    assert result.imported == 1
    payload = json.loads(graph.uploaded_bytes[INDEX_FILENAME])
    assert [book["book_id"] for book in payload["books"]] == [10]
    state.close()


def test_apply_plan_writes_the_index_when_it_is_cancelled(tmp_path):
    """A cancelled review pass is a pause, so the index is written first."""
    graph = FakeGraph()
    graph.recursive = [
        remote("idx", INDEX_FILENAME, size=10),
        remote("m", "Author - Matched.epub"),
        remote("d", "Unknown - Download.epub"),
    ]
    library = FakeLibrary()
    _local_book(library, 1, "Matched", "Author", fmt="epub")
    settings = Settings(drive_id="drive", folder_id="folder")
    engine, state = make_engine(tmp_path, graph, library, settings, should_abort=lambda: True)
    plan = build_reconcile_plan(
        [LocalBook(book_id=1, title="Matched", authors="Author", formats=("epub",))],
        [item for item in graph.recursive if item.name != INDEX_FILENAME],
        preference="epub",
    )
    selected = [entry for entry in plan.entries if entry.selectable]
    assert selected, "the plan needs a row the pass will not reach"

    result = engine.apply_plan(plan, selected)

    assert result.cancelled
    assert result.imported == 0
    # The matched book was recognised before the pass stopped, and that
    # knowledge is in the folder, not only in the local state.
    index = json.loads(graph.uploaded_bytes[INDEX_FILENAME])
    assert [book["item_id"] for book in index["books"]] == ["m"]
    state.close()


def test_the_index_is_rewritten_after_every_uploaded_book(tmp_path):
    """A pass that is paused halfway leaves an index that knows about book 7."""
    graph = FakeGraph()
    library = FakeLibrary()
    for book_id in (1, 2, 3):
        _local_book(library, book_id, f"Book {book_id}", "Jane Doe")
    settings = Settings(drive_id="drive", folder_id="folder", upload_workers=1)
    engine, state = make_engine(tmp_path, graph, library, settings)

    result = engine.upload_all()

    writes = [payload for name, payload in graph.upload_history if name == INDEX_FILENAME]
    assert [len(json.loads(payload)["books"]) for payload in writes] == [1, 2, 3]
    assert result.exported == 3
    state.close()


def test_the_index_rewrite_replaces_the_same_file(tmp_path):
    """One index file per pass, not one ``(1)``/``(2)`` copy per flush."""
    graph = FakeGraph()
    library = FakeLibrary()
    for book_id in (1, 2, 3):
        _local_book(library, book_id, f"Book {book_id}", "Jane Doe")
    settings = Settings(drive_id="drive", folder_id="folder", upload_workers=1)
    engine, state = make_engine(tmp_path, graph, library, settings)

    engine.upload_all()

    index_calls = [call for call in graph.uploaded if call[2] == INDEX_FILENAME]
    assert len(index_calls) == 3
    # The first write has nothing to replace; every later one reuses the item
    # Graph handed back, which is what keeps the folder free of duplicates.
    assert index_calls[0][4] in (None, "")
    assert [call[4] for call in index_calls[1:]] == ["uploaded", "uploaded"]
    assert {call[5] for call in index_calls} == {"replace"}
    state.close()


def test_a_failing_index_write_is_retried_with_growing_gaps(tmp_path):
    """Four books and a dead index endpoint cost two requests, not four."""
    graph = CountingFailingIndexGraph()
    library = FakeLibrary()
    for book_id in (1, 2, 3, 4):
        _local_book(library, book_id, f"Book {book_id}", "Jane Doe")
    settings = Settings(drive_id="drive", folder_id="folder", upload_workers=1)
    engine, state = make_engine(tmp_path, graph, library, settings)

    result = engine.upload_all()

    assert result.exported == 4
    assert result.failed == 3
    assert graph.index_attempts == 3
    assert INDEX_FILENAME not in graph.uploaded_bytes
    state.close()


def test_clear_backup_forgets_the_index_file_it_replaced(tmp_path):
    """After an empty folder, the next pass must create the index again."""
    graph = ClearingGraph()
    graph.recursive = [remote("idx", INDEX_FILENAME, size=10), remote("a", "a.epub")]
    library = FakeLibrary()
    _local_book(library, 1, "Book 1", "Jane Doe")
    settings = Settings(drive_id="drive", folder_id="folder", upload_workers=1)
    engine, state = make_engine(tmp_path, graph, library, settings)

    engine.clear_backup()
    result = engine.upload_all()

    assert result.exported == 1
    index_calls = [call for call in graph.uploaded if call[2] == INDEX_FILENAME]
    assert index_calls[0][4] in (None, "")
    state.close()


class SteppingClock:
    """A clock that only moves when the code under test says so."""

    def __init__(self, now=0.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class TimingGraph(FakeGraph):
    """A folder whose transfers take a known amount of time."""

    def __init__(self, clock, seconds=4.0) -> None:
        super().__init__()
        self.clock = clock
        self.seconds = seconds

    def upload_file(self, *args, **kwargs):
        uploaded = super().upload_file(*args, **kwargs)
        self.clock.now += self.seconds
        return uploaded

    def download(self, *args, **kwargs):
        result = super().download(*args, **kwargs)
        self.clock.now += self.seconds
        return result


def row_recorder(snapshots):
    """An ``on_plan`` callback that records the row statuses of every snapshot."""

    def on_plan(plan, phase):
        snapshots.append((phase, [entry.status for entry in plan.entries], list(plan.entries)))

    return on_plan


def test_the_upload_pass_shows_each_book_as_it_lands(tmp_path):
    """The list is the progress bar: one published snapshot per finished book."""
    clock = SteppingClock()
    graph = TimingGraph(clock)
    library = FakeLibrary()
    for book_id in (1, 2, 3):
        _local_book(library, book_id, f"Book {book_id}", "Jane Doe")
    settings = Settings(drive_id="drive", folder_id="folder", upload_workers=1)
    snapshots = []
    engine, state = make_engine(
        tmp_path,
        graph,
        library,
        settings,
        clock=clock,
        on_plan=row_recorder(snapshots),
    )

    result = engine.upload_all()

    assert result.exported == 3
    assert [phase for phase, _, _ in snapshots] == ["transfer"] * 3
    assert [statuses.count("matched") for _, statuses, _ in snapshots] == [1, 2, 3]
    # The rows are replaced in place, so the list never grows or reorders.
    assert all(len(statuses) == 3 for _, statuses, _ in snapshots)
    state.close()


def test_a_finished_upload_row_reports_its_own_speed_and_time(tmp_path):
    """Per-book numbers belong in the row; the status line keeps the aggregate."""
    clock = SteppingClock()
    graph = TimingGraph(clock, seconds=4.0)
    library = FakeLibrary()
    _local_book(library, 1, "The Book", "Jane Doe")
    settings = Settings(drive_id="drive", folder_id="folder", upload_workers=1)
    snapshots = []
    engine, state = make_engine(
        tmp_path,
        graph,
        library,
        settings,
        clock=clock,
        on_plan=row_recorder(snapshots),
    )

    engine.upload_all()

    entry = snapshots[0][2][0]
    # Four bytes in four seconds, spelled out for this one book.
    assert entry.transfer == "1 B/s · 4 s"
    assert entry.status == "matched"
    assert entry.remote is not None and entry.remote.id == "uploaded"
    state.close()


def test_a_cancelled_upload_pass_shows_the_books_it_finished(tmp_path):
    """Closing the window must not hide what is already in OneDrive."""
    clock = SteppingClock()
    graph = TimingGraph(clock)
    library = FakeLibrary()
    for book_id in (1, 2):
        _local_book(library, book_id, f"Book {book_id}", "Jane Doe")
    settings = Settings(drive_id="drive", folder_id="folder", upload_workers=1)
    snapshots = []
    engine, state = make_engine(
        tmp_path,
        graph,
        library,
        settings,
        clock=clock,
        on_plan=row_recorder(snapshots),
        should_abort=lambda: len(graph.uploaded) >= 1,
    )

    result = engine.upload_all()

    assert result.cancelled
    assert result.exported == 1
    assert snapshots[-1][1] == ["matched", "upload"]
    state.close()


def test_apply_plan_shows_the_rows_it_finished(tmp_path):
    """A review pass ticks through its rows: a delete is done, an import linked."""
    clock = SteppingClock()
    graph = TimingGraph(clock)
    graph.recursive = [
        remote("m", "Author - Matched.epub"),
        remote("d", "Author - Matched copy.epub"),
        remote("x", "Unknown - Download.epub", size=4),
    ]
    library = FakeLibrary()
    _local_book(library, 1, "Matched", "Author", fmt="epub")
    settings = Settings(drive_id="drive", folder_id="folder")
    snapshots = []
    engine, state = make_engine(
        tmp_path,
        graph,
        library,
        settings,
        clock=clock,
        add_book=lambda _path: 10,
        on_plan=row_recorder(snapshots),
    )
    plan = build_reconcile_plan(
        [LocalBook(book_id=1, title="Matched", authors="Author", formats=("epub",))],
        graph.recursive,
        preference="epub",
    )
    selected = [entry for entry in plan.entries if entry.selectable]
    assert {entry.status for entry in selected} == {"download", "duplicate"}

    result = engine.apply_plan(plan, selected)

    assert result.imported == 1
    assert result.deleted == 1
    assert [statuses.count("matched") for _, statuses, _ in snapshots] == [2, 2]
    assert [statuses.count("deleted") for _, statuses, _ in snapshots] == [0, 1]
    # A removed file is done, not transferred: its row says so without numbers.
    deleted = next(entry for entry in snapshots[-1][2] if entry.remote.id == "d")
    assert deleted.status == "deleted"
    assert deleted.transfer == ""
    # The imported file reports its own speed and time in the row.
    imported = next(entry for entry in snapshots[-1][2] if entry.remote.id == "x")
    assert imported.status == "matched"
    assert imported.transfer == "1 B/s · 4 s"
    state.close()


def test_download_all_shows_the_files_as_they_are_imported(tmp_path):
    """An import is a transfer too: its rows tick through the list."""
    clock = SteppingClock()
    graph = TimingGraph(clock)
    graph.recursive = [remote("a", "a.epub", size=4), remote("b", "b.epub", size=4)]
    library = FakeLibrary()
    settings = Settings(drive_id="drive", folder_id="folder")
    snapshots = []
    engine, state = make_engine(
        tmp_path,
        graph,
        library,
        settings,
        clock=clock,
        add_book=lambda _path: 10 + len(graph.downloaded),
        on_plan=row_recorder(snapshots),
    )

    result = engine.download_all()

    assert result.imported == 2
    assert [statuses.count("matched") for _, statuses, _ in snapshots] == [1, 2]
    assert [phase for phase, _, _ in snapshots] == ["transfer"] * 2
    assert snapshots[0][2][0].transfer == "1 B/s · 4 s"
    state.close()


def test_a_raising_on_plan_callback_does_not_break_the_upload(tmp_path):
    """Closing the window mid-pass must not turn finished books into failures."""
    clock = SteppingClock()
    graph = TimingGraph(clock)
    library = FakeLibrary()
    for book_id in (1, 2):
        _local_book(library, book_id, f"Book {book_id}", "Jane Doe")
    settings = Settings(drive_id="drive", folder_id="folder", upload_workers=1)

    def broken(_plan, _phase):
        raise RuntimeError("window closed")

    engine, state = make_engine(
        tmp_path,
        graph,
        library,
        settings,
        clock=clock,
        on_plan=broken,
    )

    result = engine.upload_all()

    assert result.exported == 2
    assert result.failed == 0
    assert [call[2] for call in graph.uploaded if call[2] != INDEX_FILENAME] == [
        "Jane Doe - Book 1 (1).epub",
        "Jane Doe - Book 2 (2).epub",
    ]
    state.close()


def test_upload_all_without_an_on_plan_callback_still_uploads(tmp_path):
    """A pass with nobody listening reports to the folder, not to a window."""
    graph = FakeGraph()
    library = FakeLibrary()
    _local_book(library, 1, "The Book", "Jane Doe")
    settings = Settings(drive_id="drive", folder_id="folder", upload_workers=1)
    engine, state = make_engine(tmp_path, graph, library, settings)
    assert engine.on_plan is None

    result = engine.upload_all()

    assert result.exported == 1
    assert result.failed == 0
    assert graph.uploaded[0][2] == "Jane Doe - The Book (1).epub"
    state.close()


def test_publishing_keeps_the_row_position_of_a_matched_book(tmp_path):
    """The window repaints the list it already has, so its order must not move."""
    engine, state = make_engine(
        tmp_path,
        FakeGraph(),
        FakeLibrary(),
        Settings(drive_id="drive", folder_id="folder"),
        on_plan=row_recorder([]),
    )
    plan = ReconcilePlan(
        entries=[
            ReconcileEntry(key="upload:1", status="upload"),
            ReconcileEntry(key="remote:drive:a", status="download", remote=remote("a", "a.epub")),
            ReconcileEntry(key="upload:2", status="upload"),
        ]
    )
    order = [entry.key for entry in plan.entries]
    finished = ReconcileEntry(
        key="remote:drive:a",
        status="matched",
        remote=remote("a", "a.epub"),
        transfer="1 B/s · 4 s",
    )

    engine._publish_rows(plan, [finished])

    assert [entry.key for entry in plan.entries] == order
    assert len(plan.entries) == len(order)
    assert plan.entries[1].status == "matched"
    assert plan.entries[1].transfer == "1 B/s · 4 s"
    state.close()


def test_rows_the_plan_does_not_contain_are_not_published(tmp_path):
    """A pass never invents rows in the window it is reporting to."""
    graph = FakeGraph()
    library = FakeLibrary()
    settings = Settings(drive_id="drive", folder_id="folder")
    engine, state = make_engine(tmp_path, graph, library, settings)
    phases = []
    engine.on_plan = lambda plan, phase: phases.append(phase)
    kept = ReconcileEntry(key="book:1", status="upload")
    plan = ReconcilePlan(entries=[kept])

    engine._publish_rows(plan, [ReconcileEntry(key="gone", status="matched")])
    engine._publish_rows(plan, [])

    assert plan.entries == [kept]
    assert phases == ["transfer"]
    state.close()


# -- automatic upload of newly added books ------------------------------------


def test_upload_books_sends_only_the_books_it_is_handed(tmp_path):
    graph = FakeGraph()
    library = FakeLibrary()
    _local_book(library, 1, "Old", "Jane Doe")
    _local_book(library, 2, "Fresh", "Jane Doe")
    settings = Settings(drive_id="drive", folder_id="folder")
    engine, state = make_engine(tmp_path, graph, library, settings)

    result = engine.upload_books([2])

    assert result.exported == 1
    assert graph.list_calls == []  # a new book is addressed, never searched for
    assert [call[2] for call in graph.uploaded] == [
        "Jane Doe - Fresh (2).epub",
        INDEX_FILENAME,
    ]
    assert state.get_link(2).name == "Jane Doe - Fresh (2).epub"
    assert state.get_link(1) is None
    assert state.get_export(2, "epub") is not None
    assert json.loads(graph.uploaded_bytes[INDEX_FILENAME])["books"][0]["book_id"] == 2
    state.close()


def test_upload_books_skips_a_book_that_is_already_linked(tmp_path):
    """A book imported from OneDrive is linked by the time the upload runs."""
    graph = FakeGraph()
    library = FakeLibrary()
    _local_book(library, 1, "The Book", "Jane Doe")
    settings = Settings(drive_id="drive", folder_id="folder")
    engine, state = make_engine(tmp_path, graph, library, settings)
    state.link_book(BookLink(book_id=1, drive_id="drive", item_id="a", name="a.epub"))

    result = engine.upload_books([1])

    assert result.exported == 0
    assert graph.uploaded == []
    assert state.get_link(1).item_id == "a"
    state.close()


def test_upload_books_honours_the_calibre_identifier(tmp_path):
    graph = FakeGraph()
    library = FakeLibrary()
    _local_book(library, 1, "The Book", "Jane Doe")
    library.identifiers_map[1] = {"onedrive": "https://onedrive.test/item"}
    settings = Settings(drive_id="drive", folder_id="folder")
    engine, state = make_engine(tmp_path, graph, library, settings)

    result = engine.upload_books([1])

    assert result.exported == 0
    assert graph.uploaded == []
    state.close()


def test_upload_books_ignores_a_book_it_cannot_read(tmp_path):
    graph = FakeGraph()
    library = FakeLibrary()

    def broken(_book_id):
        raise KeyError("gone")

    library.title = broken
    settings = Settings(drive_id="drive", folder_id="folder")
    engine, state = make_engine(tmp_path, graph, library, settings)

    result = engine.upload_books([9])

    assert result.exported == 0
    assert graph.uploaded == []
    state.close()


def test_upload_books_skips_a_book_without_a_syncable_format(tmp_path):
    graph = FakeGraph()
    library = FakeLibrary()
    _local_book(library, 1, "Mobi only", "Jane Doe", fmt="mobi")
    settings = Settings(drive_id="drive", folder_id="folder")
    engine, state = make_engine(tmp_path, graph, library, settings)

    result = engine.upload_books([1])

    assert (result.exported, result.skipped) == (0, 1)
    assert graph.uploaded == []
    state.close()


def test_upload_books_stops_before_any_request_when_cancelled(tmp_path):
    graph = FakeGraph()
    library = FakeLibrary()
    _local_book(library, 1, "The Book", "Jane Doe")
    settings = Settings(drive_id="drive", folder_id="folder")
    engine, state = make_engine(tmp_path, graph, library, settings)
    engine.should_abort = lambda: True

    result = engine.upload_books([1])

    assert result.cancelled
    assert graph.uploaded == []
    assert graph.get_item_calls == []
    state.close()


def test_upload_books_counts_a_failing_index_write(tmp_path):
    graph = FailingIndexGraph()
    library = FakeLibrary()
    _local_book(library, 1, "The Book", "Jane Doe")
    settings = Settings(drive_id="drive", folder_id="folder")
    engine, state = make_engine(tmp_path, graph, library, settings)

    result = engine.upload_books([1])

    assert result.exported == 1
    assert result.failed == 1
    assert "OneDrive index" in result.errors[0]
    state.close()


def test_remote_metadata_downloads_can_be_disabled(tmp_path):
    graph = FakeGraph()
    graph.recursive = [remote("new", "arbitrary name.epub")]
    library = FakeLibrary()
    _local_book(library, 1, "The Book", "Jane Doe")
    settings = Settings(drive_id="drive", folder_id="folder", remote_metadata_scan=False)

    def unexpected_read(*_args):
        raise AssertionError("metadata probing was explicitly disabled")

    engine, state = make_engine(tmp_path, graph, library, settings, metadata_reader=unexpected_read)
    plan = engine.scan()

    assert any(entry.status == "download" for entry in plan.entries)
    assert graph.downloaded == []
    state.close()


def test_an_index_from_another_library_is_not_trusted(tmp_path):
    graph = FakeGraph()
    graph.recursive = [remote("r", "Jane Doe - The Book.epub")]
    index = BookIndex(
        library="another-library",
        folder_id="folder",
        books=[IndexEntry(1, graph.recursive[0].name, "r", "drive")],
    )
    graph.files["idx"] = index.to_json().encode()
    graph.recursive.append(remote("idx", INDEX_FILENAME))
    library = FakeLibrary()
    _local_book(library, 1, "The Book", "Jane Doe")
    settings = Settings(drive_id="drive", folder_id="folder")
    engine, state = make_engine(tmp_path, graph, library, settings, library_id="this-library")

    plan = engine.scan()

    assert plan.index is None
    assert plan.index_present is False
    state.close()


def test_scan_uses_the_streaming_graph_iterator_when_available(tmp_path):
    class StreamingGraph(FakeGraph):
        def __init__(self):
            super().__init__()
            self.streamed = False

        def iter_children(self, drive_id, folder_id, *, on_page=None):
            self.streamed = True
            if on_page is not None:
                on_page(list(self.recursive))
            yield from self.recursive

    graph = StreamingGraph()
    graph.recursive = [remote("r", "Jane Doe - The Book.epub")]
    library = FakeLibrary()
    _local_book(library, 1, "The Book", "Jane Doe")
    engine, state = make_engine(
        tmp_path, graph, library, Settings(drive_id="drive", folder_id="folder")
    )

    plan = engine.scan()

    assert graph.streamed
    assert graph.list_calls == []
    assert [item.id for item in plan.remote_items] == ["r"]
    state.close()


def test_scoped_index_never_exposes_the_raw_library_identity(tmp_path):
    graph = FakeGraph()
    library = FakeLibrary()
    engine, state = make_engine(
        tmp_path,
        graph,
        library,
        Settings(drive_id="drive", folder_id="folder"),
        library_id="path:C:/Private Library",
    )
    state.link_book(BookLink(1, "drive", "r", "book.epub"))

    engine._write_index_from_state()

    payload = graph.uploaded_bytes[INDEX_FILENAME].decode()
    assert "Private Library" not in payload
    assert json.loads(payload)["library"] == engine.index_library_id
    state.close()


def test_empty_index_is_unavailable_by_path_without_listing_the_folder(tmp_path):
    graph = FakeGraph()
    graph.recursive = [remote("idx", INDEX_FILENAME)]
    graph.files["idx"] = BookIndex().to_json().encode()
    library = FakeLibrary()
    engine, state = make_engine(
        tmp_path, graph, library, Settings(drive_id="drive", folder_id="folder")
    )

    assert engine.index_available() is False
    assert graph.list_calls == []
    assert graph.get_item_calls == []
    state.close()


def test_local_change_uploads_with_the_remote_etag_precondition(tmp_path):
    graph = FakeGraph()
    item = remote("r", "Jane Doe - The Book.epub", size=4, e_tag="old-tag")
    graph.recursive = [item]
    library = FakeLibrary()
    _local_book(library, 1, "The Book", "Jane Doe")
    settings = Settings(drive_id="drive", folder_id="folder", upload_workers=1)
    engine, state = make_engine(tmp_path, graph, library, settings)
    state.mark_exported(ExportRecord(1, "epub", "drive", "r", item.name, "old-tag", 4, 9.0))

    plan = engine.scan()
    row = next(entry for entry in plan.entries if entry.status == "upload_update")
    result = engine.apply_plan(plan, [row])

    assert result.exported == 1
    assert graph.if_matches[0] == "old-tag"
    assert state.get_export(1, "epub").item_id == "uploaded"
    state.close()


def test_an_unresolved_conflict_never_overwrites_either_side(tmp_path):
    graph = FakeGraph()
    item = remote("r", "Jane Doe - The Book.epub", size=4, e_tag="remote-new")
    graph.recursive = [item]
    library = FakeLibrary()
    _local_book(library, 1, "The Book", "Jane Doe")
    engine, state = make_engine(
        tmp_path,
        graph,
        library,
        Settings(drive_id="drive", folder_id="folder"),
        update_book=lambda *_args: pytest.fail("conflict must not replace calibre"),
    )
    state.mark_exported(ExportRecord(1, "epub", "drive", "r", item.name, "old", 4, 9.0))

    plan = engine.scan()
    row = next(entry for entry in plan.entries if entry.status == "conflict")
    assert not row.default_selected
    result = engine.apply_plan(plan, [row])

    assert result.failed == 1
    assert result.exported == result.updated == result.imported == 0
    assert graph.uploaded == []
    assert graph.downloaded == []
    state.close()


def test_remote_change_replaces_the_existing_format_and_refreshes_the_baseline(tmp_path):
    graph = FakeGraph()
    item = remote("r", "Jane Doe - The Book.epub", size=4, e_tag="remote-new")
    graph.recursive = [item]
    library = FakeLibrary()
    _local_book(library, 1, "The Book", "Jane Doe")
    settings = Settings(drive_id="drive", folder_id="folder")
    updates = []
    engine, state = make_engine(
        tmp_path,
        graph,
        library,
        settings,
        update_book=lambda book_id, path, fmt: updates.append((book_id, path, fmt)) or book_id,
    )
    state.mark_exported(ExportRecord(1, "epub", "drive", "r", item.name, "before", 4, 10.0))

    plan = engine.scan()
    row = next(entry for entry in plan.entries if entry.status == "remote_changed")
    result = engine.apply_plan(plan, [row])

    assert result.updated == 1
    assert result.imported == 0
    assert updates[0][0] == 1
    assert updates[0][2] == "epub"
    assert state.is_imported("drive", "r")
    assert state.get_export(1, "epub").e_tag == "remote-new"
    assert state.get_link(1).item_id == "r"
    state.close()


def test_rebuild_index_links_existing_files_without_transferring_books(tmp_path):
    graph = FakeGraph()
    graph.recursive = [remote("r", "Jane Doe - The Book.epub", size=4)]
    library = FakeLibrary()
    _local_book(library, 1, "The Book", "Jane Doe")
    settings = Settings(drive_id="drive", folder_id="folder")
    engine, state = make_engine(tmp_path, graph, library, settings)

    result = engine.rebuild_index()

    assert result.indexed == 1
    assert result.exported == result.imported == result.deleted == 0
    assert state.get_link(1).item_id == "r"
    assert [name for name, _payload in graph.upload_history] == [INDEX_FILENAME]
    assert graph.downloaded == []
    state.close()


def test_download_records_the_import_before_the_remote_rename(tmp_path):
    graph = FakeGraph()
    graph.recursive = [remote("new", "arbitrary.epub")]
    library = FakeLibrary()
    settings = Settings(drive_id="drive", folder_id="folder")
    engine, state = make_engine(tmp_path, graph, library, settings, add_book=lambda _path: 123)
    seen = []
    original = engine._rename_imported

    def after_import_is_recorded(*args):
        assert state.is_imported("drive", "new")
        seen.append(True)
        return original(*args)

    engine._rename_imported = after_import_is_recorded
    entry = ReconcileEntry(key="remote:drive:new", status="download", remote=graph.recursive[0])
    with tempfile.TemporaryDirectory(dir=tmp_path) as directory:
        engine._apply_download(entry, directory, 0, SyncResult())
    assert seen == [True]
    state.close()


def test_an_engine_without_an_adder_refuses_to_import(tmp_path):
    """The automatic pass only uploads; it can never add a book to calibre."""
    graph = FakeGraph()
    graph.recursive = [remote("a", "Jane Doe - The Book.epub", size=4)]
    library = FakeLibrary()
    _local_book(library, 1, "The Book", "Jane Doe")
    settings = Settings(drive_id="drive", folder_id="folder")
    state = StateStore(str(tmp_path / "state.sqlite"))
    engine = SyncEngine(graph, state, library, settings)

    result = engine.download_all()

    assert result.failed == 1
    assert "does not import books" in result.errors[0]
    assert state.get_link(1) is None
    state.close()


def test_rebuild_index_aborts_before_touching_onedrive(tmp_path):
    graph = FakeGraph()
    library = FakeLibrary()
    _local_book(library, 1, "The Book", "Jane Doe")
    engine, state = make_engine(
        tmp_path,
        graph,
        library,
        Settings(drive_id="drive", folder_id="folder"),
        should_abort=lambda: True,
    )

    result = engine.rebuild_index()

    assert result.cancelled
    assert result.errors == ["Sync cancelled."]
    assert graph.list_calls == []
    assert graph.uploaded == []
    assert graph.downloaded == []
    state.close()


def test_rebuild_index_aborts_after_listing_without_writing_anything(tmp_path):
    graph = FakeGraph()
    graph.recursive = [remote("r", "Jane Doe - The Book.epub", size=4)]
    library = FakeLibrary()
    _local_book(library, 1, "The Book", "Jane Doe")
    checks = []

    def should_abort():
        checks.append(True)
        return len(checks) > 1  # the second check is the one after the listing

    engine, state = make_engine(
        tmp_path,
        graph,
        library,
        Settings(drive_id="drive", folder_id="folder"),
        should_abort=should_abort,
    )

    result = engine.rebuild_index()

    assert result.cancelled
    assert len(checks) == 2
    assert graph.list_calls == [("drive", "folder")]
    assert graph.uploaded == []
    assert graph.downloaded == []
    assert state.get_link(1) is None
    state.close()


def test_rebuild_index_counts_rows_it_cannot_link(tmp_path):
    # One linked book, one removable duplicate, one unknown remote file and one
    # book without a supported format: only the linked row may be counted.
    graph = FakeGraph()
    graph.recursive = [
        remote("kept", "Jane Doe - The Book (1).epub", size=4),
        remote("extra", "Jane Doe - The Book (1).pdf", size=4),
        remote("unrelated", "Zzz Unrelated File.epub", size=4),
    ]
    library = FakeLibrary()
    _local_book(library, 1, "The Book", "Jane Doe", fmt="epub")
    _local_book(library, 2, "No Supported Format", "N. Author", fmt="mobi")
    engine, state = make_engine(
        tmp_path, graph, library, Settings(drive_id="drive", folder_id="folder")
    )

    result = engine.rebuild_index()

    assert result.indexed == 1
    assert result.skipped == 3
    assert state.get_link(1).item_id == "kept"
    assert state.get_link(2) is None
    assert [name for name, _payload in graph.upload_history] == [INDEX_FILENAME]
    assert graph.downloaded == []
    state.close()


def test_rebuild_index_keeps_the_index_dirty_for_surviving_links(tmp_path):
    """A pass that matches nothing must still refresh the folder index.

    The link of a book calibre no longer has survives the rebuild; with no
    match to dirty the index, the surviving link alone has to trigger the
    rewrite so the folder does not lose the file's mapping.
    """
    graph = FakeGraph()
    graph.recursive = [remote("r9", "Jane Doe - The Book.epub", size=4)]
    library = FakeLibrary()
    _local_book(library, 1, "Other Title", "Someone Else")
    engine, state = make_engine(
        tmp_path, graph, library, Settings(drive_id="drive", folder_id="folder")
    )
    state.link_book(
        BookLink(book_id=9, drive_id="drive", item_id="r9", name="Jane Doe - The Book.epub")
    )

    result = engine.rebuild_index()

    assert result.indexed == 0
    # One unmatched remote file plus the unlinked local book.
    assert result.skipped == 2
    assert [name for name, _payload in graph.upload_history] == [INDEX_FILENAME]
    state.close()


def test_export_baselines_stay_empty_for_a_state_without_export_records(tmp_path):
    engine, state = make_engine(
        tmp_path,
        FakeGraph(),
        FakeLibrary(),
        Settings(drive_id="drive", folder_id="folder"),
    )
    # Stand-ins (and any future state) need not expose ``all_exports``.
    engine.state = object()

    assert engine._export_baselines() == {}
    state.close()


def test_persist_upload_writes_state_without_transaction_support(tmp_path):
    class BareState:
        """A stand-in with only the write methods ``_persist_upload`` needs."""

        def __init__(self) -> None:
            self.exports = []
            self.links = []

        def mark_exported(self, record):
            self.exports.append(record)

        def link_book(self, link):
            self.links.append(link)

    notified = []
    engine, state = make_engine(
        tmp_path,
        FakeGraph(),
        FakeLibrary(),
        Settings(drive_id="drive", folder_id="folder"),
        link_book=notified.append,
    )
    engine.state = BareState()
    record = ExportRecord(7, "epub", "drive", "item", "name.epub", "tag", 4, 9.0)

    engine._persist_upload(record, remote("item", "name.epub", size=4, e_tag="tag"))

    assert engine.state.exports == [record]
    assert [(link.book_id, link.item_id) for link in engine.state.links] == [(7, "item")]
    assert [(link.book_id, link.item_id) for link in notified] == [(7, "item")]
    assert engine._index_dirty
    state.close()


def test_a_pass_without_an_updater_refuses_a_remote_update(tmp_path):
    graph = FakeGraph()
    graph.files["r"] = b"book"
    library = FakeLibrary()
    engine, state = make_engine(
        tmp_path, graph, library, Settings(drive_id="drive", folder_id="folder")
    )
    local = LocalBook(book_id=1, title="The Book", authors="Jane Doe", formats=("epub",))
    entry = ReconcileEntry(
        key="remote_changed:1:r",
        status="remote_changed",
        local=local,
        remote=remote("r", "The Book.epub", size=4),
    )

    with tempfile.TemporaryDirectory(dir=tmp_path) as directory:
        with pytest.raises(SyncError, match="cannot replace calibre formats"):
            engine._apply_remote_update(entry, directory, 0, SyncResult())

    assert [item_id for _drive, item_id, _dest in graph.downloaded] == ["r"]
    state.close()


def test_remote_update_rows_need_both_a_local_book_and_a_remote_item(tmp_path):
    graph = FakeGraph()
    library = FakeLibrary()
    engine, state = make_engine(
        tmp_path, graph, library, Settings(drive_id="drive", folder_id="folder")
    )
    local = LocalBook(book_id=1, title="The Book", formats=("epub",))
    remote_file = remote("r", "The Book.epub", size=4)

    with tempfile.TemporaryDirectory(dir=tmp_path) as directory:
        for entry in (
            ReconcileEntry(key="k", status="remote_changed", local=local),
            ReconcileEntry(key="k", status="remote_changed", remote=remote_file),
        ):
            with pytest.raises(SyncError, match="No linked calibre book"):
                engine._apply_remote_update(entry, directory, 0, SyncResult())

    assert graph.downloaded == []
    state.close()


def test_remote_update_is_a_typed_error_when_calibre_rejects_the_file(tmp_path):
    graph = FakeGraph()
    graph.files["r"] = b"book"
    library = FakeLibrary()
    engine, state = make_engine(
        tmp_path,
        graph,
        library,
        Settings(drive_id="drive", folder_id="folder"),
        update_book=lambda *_args: None,
    )
    local = LocalBook(book_id=1, title="The Book", formats=("epub",))
    entry = ReconcileEntry(
        key="remote_changed:1:r",
        status="remote_changed",
        local=local,
        remote=remote("r", "The Book.epub", size=4),
    )

    with tempfile.TemporaryDirectory(dir=tmp_path) as directory:
        with pytest.raises(SyncError, match="did not accept the updated book file"):
            engine._apply_remote_update(entry, directory, 0, SyncResult())

    # The rejected update leaves no import/export baseline behind.
    assert not state.is_imported("drive", "r")
    assert state.get_export(1, "epub") is None
    state.close()


def test_write_index_from_state_without_usable_links_writes_nothing(tmp_path):
    graph = FakeGraph()
    engine, state = make_engine(
        tmp_path,
        graph,
        FakeLibrary(),
        Settings(drive_id="drive", folder_id="folder"),
    )
    # A link without item id and name cannot describe a file in the folder.
    state.link_book(BookLink(1, "drive", "", ""))
    # A link with an item id but no file name is equally unusable for the index.
    state.link_book(BookLink(2, "drive", "r2", ""))

    assert engine._write_index_from_state() is None
    assert graph.uploaded == []
    state.close()


def test_a_flush_without_any_usable_link_keeps_the_index_item(tmp_path):
    graph = FakeGraph()
    engine, state = make_engine(
        tmp_path,
        graph,
        FakeLibrary(),
        Settings(drive_id="drive", folder_id="folder"),
    )
    engine._index_dirty = True

    engine._flush_index(force=True)

    # Nothing was written, so there is no remote item to remember.
    assert engine._index_item is None
    assert graph.uploaded == []
    state.close()


def test_rebuild_index_without_matches_or_links_leaves_the_index_alone(tmp_path):
    graph = FakeGraph()
    graph.recursive = [remote("unrelated", "Zzz Unrelated File.epub", size=4)]
    library = FakeLibrary()
    _local_book(library, 1, "The Book", "Jane Doe")
    engine, state = make_engine(
        tmp_path, graph, library, Settings(drive_id="drive", folder_id="folder")
    )

    result = engine.rebuild_index()

    assert result.indexed == 0
    # Without links and without matches the folder index is not dirtied.
    assert graph.uploaded == []
    state.close()


def test_a_local_book_without_identifiers_or_a_file_is_still_scanned(tmp_path):
    class PlainLibrary(FakeLibrary):
        # A protocol-compatible library that does not offer identifiers at all.
        identifiers = None

    library = PlainLibrary()
    library.books.append(1)
    library.titles_map[1] = "The Book"
    library.authors_map[1] = "Jane Doe"
    library.formats_map[1] = ["epub"]  # the format exists, but no file behind it
    engine, state = make_engine(
        tmp_path, FakeGraph(), library, Settings(drive_id="drive", folder_id="folder")
    )

    local = engine._local_book(1)

    assert local.formats == ("epub",)
    assert local.identifiers == {}
    assert local.size == 0
    assert local.mtime == 0.0
    assert local.format == "epub"
    state.close()


def test_cached_metadata_with_only_authors_still_reaches_the_plan(tmp_path):
    graph = FakeGraph()
    graph.recursive = [remote("scan", "scan001.epub")]
    library = FakeLibrary()
    _local_book(library, 1, "The Book", "Jane Doe")
    settings = Settings(drive_id="drive", folder_id="folder")
    engine, state = make_engine(
        tmp_path,
        graph,
        library,
        settings,
        metadata_reader=lambda _path, _fmt: ("", "Jane Doe"),
    )

    plan = engine.scan()
    assert [entry.status for entry in plan.entries if entry.remote] == ["download"]
    assert state.get_remote_metadata("drive", "scan", "") == ("", "Jane Doe")

    # The second scan reads the cached authors-only result instead of probing.
    plan = engine.scan()
    assert [entry.status for entry in plan.entries if entry.remote] == ["download"]
    state.close()


def test_the_metadata_rebuild_uses_the_current_links(tmp_path):
    graph = FakeGraph()
    graph.recursive = [
        remote("r1", "Jane Doe - The Book.epub"),
        remote("r2", "Scan Other.epub"),
    ]
    library = FakeLibrary()
    _local_book(library, 1, "The Book", "Jane Doe")
    engine, state = make_engine(
        tmp_path,
        graph,
        library,
        Settings(drive_id="drive", folder_id="folder"),
        metadata_reader=lambda _path, _fmt: ("A Different Title", "Somebody"),
    )
    state.link_book(BookLink(book_id=1, drive_id="drive", item_id="r1", name="r1.epub"))

    plan = engine.scan()

    statuses = {entry.remote.id: entry.status for entry in plan.entries if entry.remote}
    assert statuses["r1"] == "matched"
    # The probed metadata matches nothing; the saved links survive the rebuild.
    assert statuses["r2"] == "download"
    state.close()


class _StreamingGraph(FakeGraph):
    def iter_children(self, drive_id, folder_id, *, on_page=None):
        if on_page is not None:
            on_page(list(self.recursive))
        yield from self.recursive


def test_the_streaming_listing_also_serves_callers_without_a_page_hook(tmp_path):
    graph = _StreamingGraph()
    graph.recursive = [
        remote("r", "Jane Doe - The Book.epub", size=4),
        remote("gone", "Deleted Book.epub", deleted=True),
    ]
    library = FakeLibrary()
    _local_book(library, 1, "The Book", "Jane Doe")
    engine, state = make_engine(
        tmp_path, graph, library, Settings(drive_id="drive", folder_id="folder")
    )

    # rebuild_index lists without an on_page hook; deleted files are dropped.
    result = engine.rebuild_index()

    assert result.indexed == 1
    state.close()


def test_a_link_with_a_different_format_is_not_reused_for_the_upload(tmp_path):
    graph = FakeGraph()
    graph.recursive = []
    library = FakeLibrary()
    _local_book(library, 1, "The Book", "Jane Doe", fmt="pdf")
    settings = Settings(drive_id="drive", folder_id="folder")
    engine, state = make_engine(tmp_path, graph, library, settings)
    # The book is linked to an epub file, but this pass exports the pdf.
    state.link_book(BookLink(book_id=1, drive_id="drive", item_id="old", name="Book.epub"))

    plan = engine.upload_all()

    assert plan.exported == 1
    # The upload went out as a fresh file, not as a replacement of "old".
    assert graph.uploaded[0][2] == "Jane Doe - The Book (1).pdf"
    state.close()


def test_a_remote_update_without_a_format_file_uses_the_remote_size(tmp_path):
    graph = FakeGraph()
    item = remote("r", "Jane Doe - The Book.epub", size=7, e_tag="remote-new")
    graph.recursive = [item]
    library = FakeLibrary()
    _local_book(library, 1, "The Book", "Jane Doe")
    settings = Settings(drive_id="drive", folder_id="folder")

    def update_without_file(book_id, path, fmt):
        library.files.pop((book_id, fmt), None)
        return book_id

    engine, state = make_engine(tmp_path, graph, library, settings, update_book=update_without_file)
    state.mark_exported(ExportRecord(1, "epub", "drive", "r", item.name, "before", 4, 10.0))

    plan = engine.scan()
    row = next(entry for entry in plan.entries if entry.status == "remote_changed")
    result = engine.apply_plan(plan, [row])

    assert result.updated == 1
    record = state.get_export(1, "epub")
    # Without a local file the baseline falls back to the remote size and time.
    assert record.size == 7
    assert record.local_mtime == 0.0
    state.close()


def test_a_remote_update_of_a_sizeless_file_records_zero_bytes(tmp_path):
    graph = FakeGraph()
    item = remote("r", "Jane Doe - The Book.epub", size=0, e_tag="remote-new")
    graph.recursive = [item]
    library = FakeLibrary()
    _local_book(library, 1, "The Book", "Jane Doe")
    settings = Settings(drive_id="drive", folder_id="folder")

    def update_without_file(book_id, path, fmt):
        library.files.pop((book_id, fmt), None)
        return book_id

    engine, state = make_engine(tmp_path, graph, library, settings, update_book=update_without_file)
    state.mark_exported(ExportRecord(1, "epub", "drive", "r", item.name, "before", 4, 10.0))

    plan = engine.scan()
    row = next(entry for entry in plan.entries if entry.status == "remote_changed")
    result = engine.apply_plan(plan, [row])

    assert result.updated == 1
    record = state.get_export(1, "epub")
    # A file without a reported size counts as zero bytes in the baseline.
    assert record.size == 0
    assert record.local_mtime == 0.0
    state.close()


def test_an_index_from_another_library_is_not_trusted_by_path(tmp_path):
    graph = FakeGraph()
    index = BookIndex(
        library="another-library",
        folder_id="folder",
        books=[IndexEntry(1, "Jane Doe - The Book.epub", "r", "drive")],
    )
    graph.files["idx"] = index.to_json().encode()
    graph.recursive = [remote("idx", INDEX_FILENAME)]
    library = FakeLibrary()
    settings = Settings(drive_id="drive", folder_id="folder")
    engine, state = make_engine(tmp_path, graph, library, settings, library_id="this-library")

    assert engine.index_available() is False
    state.close()


def test_an_index_without_books_is_not_usable(tmp_path):
    graph = FakeGraph()
    write_index(graph)
    library = FakeLibrary()
    engine, state = make_engine(
        tmp_path, graph, library, Settings(drive_id="drive", folder_id="folder")
    )

    plan = engine.scan()

    # An index without books is present on disk but carries no usable mapping.
    assert plan.index is None
    assert plan.index_present is False
    state.close()


# -- internal transfer helpers ----------------------------------------------


def test_download_falls_back_to_an_item_based_name(tmp_path):
    graph = FakeGraph()
    engine, state = make_engine(
        tmp_path, graph, FakeLibrary(), Settings(drive_id="drive", folder_id="folder")
    )

    with tempfile.TemporaryDirectory(dir=tmp_path) as directory:
        path = engine._download(remote("d", "..."), directory)

    assert os.path.basename(path) == "book-d.bin"
    state.close()


def test_download_reports_a_missing_downloaded_file(tmp_path):
    class NoFileGraph(FakeGraph):
        def download(self, drive_id, item_id, dest, **kwargs):
            self.downloaded.append((drive_id, item_id, dest))

    graph = NoFileGraph()
    engine, state = make_engine(
        tmp_path, graph, FakeLibrary(), Settings(drive_id="drive", folder_id="folder")
    )

    with tempfile.TemporaryDirectory(dir=tmp_path) as directory:
        with pytest.raises(SyncError, match="Download produced no file"):
            engine._download(remote("d", "book.epub"), directory)

    state.close()


def test_upload_falls_back_when_the_previous_item_is_gone(tmp_path):
    graph = FakeGraph()
    engine, state = make_engine(
        tmp_path, graph, FakeLibrary(), Settings(drive_id="drive", folder_id="folder")
    )
    path = tmp_path / "book.epub"
    path.write_bytes(b"book")
    graph.upload_errors = [GraphError(404, "gone")]

    uploaded = engine._upload_with_fallback("drive", "folder", "book.epub", str(path), "old")

    assert [(call[2], call[4]) for call in graph.uploaded] == [
        ("book.epub", "old"),
        ("book.epub", ""),
    ]
    assert uploaded.name == "book.epub"
    state.close()


def test_upload_rethrows_a_non_404_error_of_the_previous_item(tmp_path):
    graph = FakeGraph()
    engine, state = make_engine(
        tmp_path, graph, FakeLibrary(), Settings(drive_id="drive", folder_id="folder")
    )
    path = tmp_path / "book.epub"
    path.write_bytes(b"book")
    graph.upload_errors = [GraphError(500, "boom")]

    with pytest.raises(GraphError, match="boom"):
        engine._upload_with_fallback("drive", "folder", "book.epub", str(path), "old")

    assert len(graph.uploaded) == 1
    state.close()


def test_a_failing_abort_hook_counts_as_not_cancelled(tmp_path):
    def broken_abort():
        raise RuntimeError("abort hook failed")

    graph = FakeGraph()
    engine, state = make_engine(
        tmp_path,
        graph,
        FakeLibrary(),
        Settings(drive_id="drive", folder_id="folder"),
        should_abort=broken_abort,
    )

    assert engine._aborted() is False
    state.close()
