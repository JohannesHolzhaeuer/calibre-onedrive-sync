"""The OneDrive sync engine (GUI-free and unit-testable).

Everything is manual and flat: the plugin only ever looks at the direct
children of the selected folder, never at subfolders.

* :meth:`SyncEngine.scan` compares the calibre library with the folder for the
  review window (link, calibre index, then filename heuristics).
* :meth:`SyncEngine.apply_plan` executes the rows the user selected (upload,
  download, delete duplicate).
* :meth:`SyncEngine.upload_all`, :meth:`download_all` and
  :meth:`SyncEngine.clear_backup` back the review window's bulk actions.
* :meth:`SyncEngine.index_available` tells the action whether the folder already
  carries a usable ``calibre-onedrive-index.json``.
* :meth:`SyncEngine.upload_books` uploads the books calibre has just added. It is
  the one path that does not run from the review window, and it only ever sends
  the newly created books it is handed.

Files are always uploaded into the selected folder itself (no export
subfolder), so the index and every stored book live in the same flat folder.

Network and calibre specifics are injected, which keeps this module pure and
easy to test.
"""

from __future__ import annotations

import hashlib
import os
import re
import tempfile
import time
from collections.abc import Callable
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, replace
from time import monotonic
from typing import Protocol

from .config import MAX_UPLOAD_WORKERS, Settings
from .errors import CancelledError, GraphError, SyncError
from .i18n import _
from .index import INDEX_FILENAME, BookIndex, build_index
from .log import get_logger
from .models import ONEDRIVE_IDENTIFIER, BookLink, ExportRecord, RemoteItem, SyncResult
from .progress import TransferMeter, format_transfer
from .reconcile import (
    IMPORT_EXTENSIONS,
    LocalBook,
    ReconcileEntry,
    ReconcilePlan,
    build_pending_plan,
    build_reconcile_plan,
    pick_format,
)
from .state import StateStore

log = get_logger("onedrive_sync.sync")

_INVALID_FILENAME = re.compile(r'[\\/:*?"<>|\x00-\x1f]')

#: Minimum seconds between two live plan updates while reading remote metadata.
#: Rebuilding the plan is quadratic, so updates are throttled on large libraries.
PLAN_UPDATE_INTERVAL = 0.5
#: Small passes retain their book-by-book resumable index. Above this size a
#: few hundred/thousand full-index rewrites would dwarf the book transfers.
INDEX_DEBOUNCE_AFTER = 50
INDEX_BATCH_SIZE = 25

#: Progress fractions used by :meth:`SyncEngine.scan` for the review window.
SCAN_LISTING_START = 0.05
SCAN_LISTING_END = 0.45
SCAN_METADATA_END = 0.90


class Library(Protocol):
    """The calibre library operations the engine needs."""

    def all_books(self) -> list[int]: ...

    def title(self, book_id: int) -> str: ...

    def authors(self, book_id: int) -> str: ...

    def formats(self, book_id: int) -> list[str]: ...

    def format_file(self, book_id: int, fmt: str) -> tuple[str, float, int] | None: ...

    def identifiers(self, book_id: int) -> dict[str, str]: ...


@dataclass
class UploadJob:
    """A prepared file: everything a worker thread needs to upload one book.

    Building it touches calibre and the sync state, so it always happens on the
    caller's thread; the worker only reads these plain values and talks to
    Graph. ``reported`` is the job's own byte counter, written by one thread.
    """

    entry: ReconcileEntry
    book_id: int
    fmt: str
    path: str
    mtime: float
    size: int
    name: str
    parent_id: str
    item_id: str = ""
    if_match: str = ""
    reported: int = 0
    seconds: float = 0.0


def _import_unavailable(_path: str) -> int | None:
    """The adder of a pass that can never import a book (e.g. an upload pass)."""
    raise SyncError("This OneDrive pass does not import books.")


def _update_unavailable(_book_id: int, _path: str, _fmt: str) -> int | None:
    raise SyncError("This OneDrive pass cannot replace calibre formats.")


def sanitize_filename(text: str, *, limit: int = 120) -> str:
    """Make ``text`` safe as a single file/folder name on Windows and OneDrive."""
    cleaned = _INVALID_FILENAME.sub("_", str(text or ""))  # pragma: no mcdc: constant
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")
    return cleaned[:limit]


def build_export_name(title: str, authors: str, book_id: int, fmt: str) -> str:
    """Stable, human-readable export filename including the calibre book id."""
    clean_title = sanitize_filename(title) or f"Book {book_id}"  # pragma: no mcdc: degenerate
    clean_authors = sanitize_filename(authors) or "Unknown author"  # pragma: no mcdc: degenerate
    base = sanitize_filename(f"{clean_authors} - {clean_title} ({book_id})", limit=180)
    return f"{base}.{fmt.lower()}"


#: A rename preview cannot know the book id yet — calibre assigns it while the
#: file is being imported — so it stands in for the number.
RENAME_PREVIEW_ID = "ID"


def rename_preview(title: str, authors: str, fmt: str) -> str:
    """The name an imported file gets in OneDrive, book id as a placeholder.

    Mirrors :func:`build_export_name`, which the import itself runs once
    calibre has assigned the real book id.
    """
    clean_title = sanitize_filename(title) or "Untitled"  # pragma: no mcdc: degenerate
    clean_authors = sanitize_filename(authors) or "Unknown author"  # pragma: no mcdc: degenerate
    base = sanitize_filename(f"{clean_authors} - {clean_title} ({RENAME_PREVIEW_ID})", limit=180)
    return f"{base}.{str(fmt or 'bin').lower()}"  # pragma: no mcdc: degenerate


def _row_key(item: RemoteItem, drive_id: str) -> str:
    """The review-row key of a listed file, scoped to the selected drive."""
    return f"remote:{item.drive_id or drive_id}:{item.id}"  # pragma: no mcdc: degenerate


def _row_size(entry: ReconcileEntry) -> int:
    """Bytes the row's file is expected to move; 0 when the row has no file."""
    remote = entry.remote
    if remote is None:
        return 0
    return int(remote.size) if remote.size else 0


class SyncEngine:
    """Run one import+export pass over the configured OneDrive folder."""

    def __init__(
        self,
        graph,
        state: StateStore,
        library: Library,
        settings: Settings,
        *,
        add_book: Callable[[str], int | None] | None = None,
        update_book: Callable[[int, str, str], int | None] | None = None,
        link_book: Callable[[BookLink], None] | None = None,
        metadata_reader: Callable[[str, str], tuple[str, str] | None] | None = None,
        on_progress: Callable[[float, str], None] | None = None,
        on_plan: Callable[[ReconcilePlan, str], None] | None = None,
        should_abort: Callable[[], bool] | None = None,
        temp_root: str | None = None,
        clock: Callable[[], float] = monotonic,
        library_id: str = "",
    ) -> None:
        self.graph = graph
        self.state = state
        self.library = library
        self.settings = settings
        self.add_book = add_book or _import_unavailable  # pragma: no mcdc: degenerate
        self.update_book = update_book or _update_unavailable  # pragma: no mcdc: degenerate
        self.link_book = link_book
        self.metadata_reader = metadata_reader
        self.on_progress = on_progress
        self.on_plan = on_plan
        self.should_abort = should_abort
        self.temp_root = temp_root
        self.library_id = str(library_id or "")  # pragma: no mcdc: constant
        self.index_library_id = (
            hashlib.sha256(self.library_id.encode("utf-8")).hexdigest()[:24]
            if self.library_id
            else ""
        )
        #: Injected in tests so the transfer meter never has to wait for time.
        self.clock = clock
        self._export_folder: RemoteItem | None = None
        #: Index file as it is in the folder, so a rewrite replaces it in place.
        self._index_item: RemoteItem | None = None
        #: Set when the folder's index no longer describes what was synced.
        self._index_dirty = False
        #: Books to pass before retrying a failed index write (1, 2, 4, …).
        self._index_skip = 0
        self._index_backoff = 1
        self._index_changes = 0
        self._index_change_total = 0
        #: Links the last scan found to point at deleted files (GUI clears them).
        self.stale_links: list[BookLink] = []

    # -- public API ---------------------------------------------------------

    def index_available(self) -> bool:
        """True when the selected folder holds a usable calibre index."""
        if self._aborted():
            return False
        return self._load_index_by_path() is not None

    def scan(self) -> ReconcilePlan:
        """Compare the calibre library with the selected OneDrive folder.

        The result is reported through :attr:`on_plan` as soon as it is usable:
        once with the local books (before touching the network), then repeatedly
        while the folders are listed, once after the listing, and again while
        remote ebook metadata is read. Progress messages go through
        :attr:`on_progress`. That lets the review window open immediately and
        fill in as the scan advances instead of sitting on one line.
        """
        if self._aborted():
            raise CancelledError("Cancelled.")

        self._report(0.02, _("Reading your calibre library…"))
        local_books = self._local_books()
        if self._aborted():
            raise CancelledError("Cancelled.")
        links = {(link.drive_id, link.item_id): link.book_id for link in self.state.all_links()}
        preference = self.settings.export_format
        self._notify_plan(
            build_pending_plan(local_books, links=links, preference=preference),
            "library",
        )

        self._report(SCAN_LISTING_START, _("Listing files in OneDrive…"))
        listed: list[RemoteItem] = []
        pages = 0

        def on_page(page: list[RemoteItem]) -> None:
            """Report every Graph page so the window fills in while listing runs."""
            nonlocal pages
            pages += 1
            listed.extend(page)
            ramp = 1 - 1 / (1 + pages / 4)
            self._report(
                SCAN_LISTING_START + (SCAN_LISTING_END - SCAN_LISTING_START) * ramp,
                _("Found {count} file(s) in OneDrive…").format(count=len(listed)),
            )
            self._notify_plan(
                build_pending_plan(local_books, listed, links=links, preference=preference),
                "listing",
            )
            if self._aborted():
                raise CancelledError("Cancelled.")

        remote_items = self._list_folder(on_page)
        if self._aborted():
            raise CancelledError("Cancelled.")
        self._report(
            SCAN_LISTING_END,
            _("Found {count} file(s) in OneDrive.").format(count=len(remote_items)),
        )
        _index_item, index = self._load_index(remote_items)
        self._prune_stale_links(remote_items)
        links = {(link.drive_id, link.item_id): link.book_id for link in self.state.all_links()}
        plan = build_reconcile_plan(
            local_books,
            remote_items,
            links=links,
            preference=preference,
            index=index,
            exports=self._export_baselines(),
        )
        self._notify_plan(plan, "onedrive")

        plan = self._probe_remote_metadata(plan, remote_items)
        if self._aborted():
            raise CancelledError("Cancelled.")
        # The probe may return the un-annotated plan early; the rows the user
        # decides on must all carry their rename preview.
        plan = self._annotate_rename_previews(plan)
        self._report(1.0, plan.summary())
        self._notify_plan(plan, "final")
        return plan

    def upload_all(self) -> SyncResult:
        """Upload every book that is not in OneDrive yet and write the index.

        Existing files are linked instead of uploaded again, so this is safe to
        run on a folder that already contains the books (for example after a
        manual ``Save to disk`` export).
        """
        result = SyncResult()
        if self._aborted():
            result.cancelled = True
            result.errors.append("Sync cancelled.")
            return result

        self._report(0.02, _("Listing files in OneDrive…"))
        remote_items = self._list_folder()
        if self._aborted():
            result.cancelled = True
            result.errors.append("Sync cancelled.")
            return result
        _index_item, index = self._load_index(remote_items)
        links = {(link.drive_id, link.item_id): link.book_id for link in self.state.all_links()}
        plan = build_reconcile_plan(
            self._local_books(),
            remote_items,
            links=links,
            preference=self.settings.export_format,
            index=index,
            exports=self._export_baselines(),
        )

        # Matches are remembered right away so the index covers them too.
        self._persist_matches(plan)

        uploads = [entry for entry in plan.entries if entry.status in {"upload", "upload_update"}]
        meter = TransferMeter(self._upload_bytes(uploads), self.clock)
        self._upload_entries(uploads, result, meter, plan=plan)
        self._flush_index(result, force=True)
        self._report(1.0, result.summary())
        return result

    def rebuild_index(self) -> SyncResult:
        """Match and link existing files, then write the index without uploads.

        This is the non-destructive recovery path for a folder that pre-dates the
        plugin or whose JSON index was damaged. No remote book is transferred or
        deleted; only links and ``calibre-onedrive-index.json`` are written.
        """
        result = SyncResult()
        if self._aborted():
            result.cancelled = True
            result.errors.append(_("Sync cancelled."))
            return result
        self._report(0.02, _("Listing files in OneDrive…"))
        remote_items = self._list_folder()
        if self._aborted():
            result.cancelled = True
            result.errors.append(_("Sync cancelled."))
            return result
        _index_item, index = self._load_index(remote_items)
        links = {(link.drive_id, link.item_id): link.book_id for link in self.state.all_links()}
        plan = build_reconcile_plan(
            self._local_books(),
            remote_items,
            links=links,
            preference=self.settings.export_format,
            index=index,
            exports=self._export_baselines(),
        )
        matched = 0
        for entry in plan.entries:
            if entry.local is None or entry.remote is None:
                continue
            if entry.status in {
                "matched",
                "upload_update",
                "remote_changed",
                "conflict",
            }:
                self._persist_link(entry.local.book_id, entry.remote)
                matched += 1
        result.skipped = len(plan.entries) - matched
        result.indexed = matched
        if matched or self.state.all_links():
            self._index_dirty = True
        self._flush_index(result, force=True)
        self._report(1.0, result.summary())
        return result

    def upload_books(self, book_ids: list[int]) -> SyncResult:
        """Upload only these books; the add-books hook calls this.

        A book calibre has just created is known by its id, so nothing is listed:
        the selected folder is addressed directly and the index is rewritten from
        the sync state. Books that already carry a OneDrive link are skipped,
        which is what keeps a book imported *from* OneDrive from being uploaded
        back as a second copy — an import links the book right after adding it.
        """
        result = SyncResult()
        if self._aborted():
            result.cancelled = True
            result.errors.append("Sync cancelled.")
            return result

        entries = [
            entry
            for entry in (self._new_book_entry(book_id) for book_id in book_ids)
            if entry is not None
        ]
        if not entries:
            log.info("No new book needs uploading to OneDrive")
            return result

        meter = TransferMeter(self._upload_bytes(entries), self.clock)
        self._upload_entries(entries, result, meter)
        self._flush_index(result, force=True)
        self._report(1.0, result.summary())
        return result

    def download_all(self) -> SyncResult:
        """Import every ebook file in the folder, matching nothing.

        Deliberately does not de-duplicate: the books are added through
        calibre's normal add-books API with duplicates allowed, so a messy
        folder can be imported completely and cleaned up afterwards with
        calibre's Find Duplicates plugin.
        """
        result = SyncResult()
        drive_id = self.settings.drive_id
        if self._aborted():
            result.cancelled = True
            result.errors.append("Sync cancelled.")
            return result

        self._report(0.02, _("Listing files in OneDrive…"))
        listed = [item for item in self._list_folder() if item.extension in IMPORT_EXTENSIONS]
        pending = [
            item
            for item in listed
            if not self.state.is_imported(
                # The drive id of a listed child and the selected drive are both
                # always set; the fallback exists for hand-built items only.
                item.drive_id or drive_id,  # pragma: no mcdc: degenerate
                item.id,
            )
        ]
        result.skipped += len(listed) - len(pending)
        total = max(1, len(pending))
        meter = TransferMeter(
            sum(int(item.size) if item.size else 0 for item in pending), self.clock
        )
        # The files to import are listed as rows up front, so the window shows an
        # import running through them instead of a bare progress bar.
        plan = ReconcilePlan(
            entries=[
                ReconcileEntry(
                    key=_row_key(item, drive_id),
                    status="download",
                    remote=item,
                )
                for item in pending
            ],
            remote_items=listed,
        )
        changed: list[ReconcileEntry] = []
        with tempfile.TemporaryDirectory(prefix="onedrive-sync-", dir=self.temp_root) as temp_dir:
            for position, entry in enumerate(plan.entries):
                if self._aborted():
                    self._publish_rows(plan, changed)
                    self._flush_index(force=True)
                    result.cancelled = True
                    result.errors.append("Sync cancelled.")
                    break
                self._report(
                    0.05 + 0.9 * self._part(meter, position / total),
                    meter.line(
                        _("Downloading {index}/{total}: {name}").format(
                            index=position + 1, total=total, name=entry.display()
                        )
                    ),
                )
                size = _row_size(entry)
                started = self.clock()
                received = 0

                def report_downloaded(done: int) -> None:
                    nonlocal received
                    meter.add(done - received)
                    received = done

                try:
                    final = self._apply_download(
                        entry, temp_dir, position, result, on_progress=report_downloaded
                    )
                    meter.add(max(0, size - received))
                    changed.append(
                        replace(
                            entry,
                            status="matched",
                            remote=final,
                            transfer=format_transfer(size, self.clock() - started),
                        )
                    )
                except Exception as exc:  # noqa: BLE001 - isolate per file
                    result.failed += 1
                    result.errors.append(f"{entry.display()}: {exc}")
                    result.failed_keys.append(entry.key)
                    log.warning("Could not import %s", entry.display(), exc_info=True)
                self._publish_rows(plan, changed)
                self._flush_index(None, 0.05 + 0.9 * self._part(meter, position / total))

        self._flush_index(force=True)
        self._report(1.0, result.summary())
        return result

    def clear_backup(self) -> SyncResult:
        """Delete every item in the selected folder and forget the sync state."""
        result = SyncResult()
        drive_id = self.settings.drive_id
        #: The folder is being emptied, so its index file is gone with it; the
        #: next pass must create a new one instead of replacing a dead item.
        self._index_item = None
        self._index_dirty = False
        self._index_changes = 0
        self._index_change_total = 0
        if self._aborted():
            result.cancelled = True
            result.errors.append("Sync cancelled.")
            return result

        self._report(0.02, _("Listing the OneDrive folder…"))
        children = self._list_folder()
        total = max(1, len(children))
        for position, child in enumerate(children):
            if self._aborted():
                result.cancelled = True
                result.errors.append("Sync cancelled.")
                break
            self._report(
                0.05 + 0.9 * (position / total),
                _("Deleting {index}/{total}: {name}").format(
                    index=position + 1, total=total, name=child.name
                ),
            )
            try:
                self.graph.delete_item(
                    # The selected drive is always configured; the fallback
                    # covers hand-built items only.
                    child.drive_id or drive_id,  # pragma: no mcdc: degenerate
                    child.id,
                )
                result.deleted += 1
            except Exception as exc:  # noqa: BLE001 - isolate per item
                result.failed += 1
                result.errors.append(f"{child.name}: {exc}")
                result.failed_keys.append(_row_key(child, drive_id))
                log.warning("Could not delete %s", child.name, exc_info=True)

        if not result.cancelled and not result.failed:
            self.state.forget_drive(drive_id)
        self._report(1.0, result.summary())
        return result

    def apply_plan(
        self,
        plan: ReconcilePlan,
        entries: list[ReconcileEntry],
    ) -> SyncResult:
        """Execute the selected review rows and persist all matches."""
        result = SyncResult()
        self._persist_matches(plan)

        selected = [entry for entry in entries if entry.selectable]
        if any(entry.status in {"upload", "upload_update"} for entry in selected):
            try:
                self._ensure_export_folder()
            except Exception as exc:  # noqa: BLE001 - uploads fail individually below
                result.failed += 1
                result.errors.append(f"OneDrive folder: {exc}")
                selected = [
                    entry for entry in selected if entry.status not in {"upload", "upload_update"}
                ]

        total = max(1, len(selected))
        meter = TransferMeter(self._transfer_bytes(selected), self.clock)
        # Uploads first: they run concurrently and share the meter, so the
        # remaining rows know how many bytes the pass already moved.
        uploads = [entry for entry in selected if entry.status in {"upload", "upload_update"}]
        #: Rows this pass is done with, swapped into the plan as they finish.
        changed: list[ReconcileEntry] = []

        def publish() -> None:
            self._publish_rows(plan, changed)

        self._upload_entries(uploads, result, meter, count_index_failure=False, plan=plan)
        rows = [entry for entry in selected if entry.status not in {"upload", "upload_update"}]
        with tempfile.TemporaryDirectory(prefix="onedrive-sync-", dir=self.temp_root) as temp_dir:
            for index, entry in enumerate(rows):
                if self._aborted():
                    publish()
                    self._flush_index(force=True)
                    result.cancelled = True
                    result.errors.append("Sync cancelled.")
                    break
                self._report(
                    0.5 + 0.5 * self._part(meter, (len(uploads) + index) / total),
                    meter.line(
                        _("Applying {index}/{total}: {name}").format(
                            index=len(uploads) + index + 1, total=total, name=entry.display()
                        )
                    ),
                )
                started = self.clock()
                size = _row_size(entry)
                received = 0

                def report_downloaded(done: int) -> None:
                    nonlocal received
                    meter.add(done - received)
                    received = done

                try:
                    if entry.status == "download":
                        final = self._apply_download(
                            entry, temp_dir, index, result, on_progress=report_downloaded
                        )
                        meter.add(max(0, size - received))
                        changed.append(
                            replace(
                                entry,
                                status="matched",
                                remote=final,
                                note="",  # the preview is history; the row now shows the file
                                transfer=format_transfer(size, self.clock() - started),
                            )
                        )
                    elif entry.status == "remote_changed":
                        final = self._apply_remote_update(
                            entry, temp_dir, index, result, on_progress=report_downloaded
                        )
                        meter.add(max(0, size - received))
                        changed.append(
                            replace(
                                entry,
                                status="matched",
                                remote=final,
                                note=_("Updated from OneDrive"),
                                transfer=format_transfer(size, self.clock() - started),
                            )
                        )
                    elif entry.status == "conflict":
                        raise SyncError("Choose the calibre or OneDrive version before applying.")
                    elif entry.status == "duplicate":  # pragma: no mcdc: degenerate
                        self._apply_delete(entry, result)
                        changed.append(replace(entry, status="deleted", transfer=""))
                except Exception as exc:  # noqa: BLE001 - isolate per row
                    result.failed += 1
                    result.errors.append(f"{entry.display()}: {exc}")
                    result.failed_keys.append(entry.key)
                    log.warning("Review action failed for %s", entry.key, exc_info=True)
                # The list is told about this row before the next one starts.
                publish()
                # A review pass is usually short, so the index is kept current
                # row by row; a closed window then leaves a folder that
                # describes itself.
                self._flush_index()
        self._flush_index(force=True)
        self._report(1.0, result.summary())
        return result

    def _download(
        self,
        item: RemoteItem,
        temp_dir: str,
        *,
        prefix: str = "",
        on_progress: Callable[[int], None] | None = None,
    ) -> str:
        name = sanitize_filename(os.path.basename(item.name))
        if not name:
            name = f"book-{item.id}.{item.extension or 'bin'}"  # pragma: no mcdc: degenerate
        dest = os.path.join(temp_dir, f"{prefix}{name}")
        options = {}
        if int(item.size or 0) > 0:
            options["expected_size"] = int(item.size)
        if on_progress is not None:
            options["on_progress"] = on_progress
        self.graph.download(
            item.drive_id or self.settings.drive_id,  # pragma: no mcdc: degenerate
            item.id,
            dest,
            **options,
        )
        if not os.path.isfile(dest):
            raise SyncError(f"Download produced no file for {item.name}.")
        return dest

    # -- newly added books --------------------------------------------------

    def _new_book_entry(self, book_id: int) -> ReconcileEntry | None:
        """The upload row for one freshly added book, or ``None`` when it is done.

        A link already in the sync state means the book is in the folder, and
        that check is what makes the automatic upload safe to repeat: a pass
        deferred behind a manual job sees the links the job just wrote.
        """
        book_id = int(book_id)
        if self.state.get_link(book_id) is not None:
            log.info("Book %s is already in OneDrive; not uploading it again", book_id)
            return None
        try:
            book = self._local_book(book_id)
        except Exception:  # noqa: BLE001 - one broken book must not stop the pass
            log.warning("Could not read book %s for the OneDrive upload", book_id, exc_info=True)
            return None
        if book.identifiers.get(ONEDRIVE_IDENTIFIER):
            # The calibre identifier outlives a wiped sync state; honour it too.
            log.info("Book %s already carries a OneDrive link", book_id)
            return None
        return ReconcileEntry(key=f"local:{book_id}", status="upload", local=book)

    # -- review helpers -----------------------------------------------------

    def _export_baselines(self) -> dict[tuple[int, str], ExportRecord]:
        """Last-upload fingerprints, scoped to the currently selected drive."""
        getter = getattr(self.state, "all_exports", None)
        if not callable(getter):
            return {}
        return {
            (record.book_id, record.fmt): record
            for record in getter()
            if record.drive_id == self.settings.drive_id
        }

    def _local_books(self) -> list[LocalBook]:
        return [self._local_book(int(book_id)) for book_id in self.library.all_books()]

    def _local_book(self, book_id: int, *, extra_format: str = "") -> LocalBook:
        book_id = int(book_id)
        raw_formats = self.library.formats(book_id) or ()  # pragma: no mcdc: constant
        formats = tuple(str(fmt).lower() for fmt in raw_formats if fmt)
        if extra_format and extra_format.lower() not in formats:
            formats = (*formats, extra_format.lower())
        identifiers: dict[str, str] = {}
        getter = getattr(self.library, "identifiers", None)
        if callable(getter):
            try:
                raw_identifiers = getter(book_id) or {}  # pragma: no mcdc: constant
                identifiers = {
                    str(key): str(value) for key, value in raw_identifiers.items() if value
                }
            except Exception:  # noqa: BLE001 - metadata must never stop a scan
                identifiers = {}
        fmt = pick_format(formats, self.settings.export_format)
        if fmt is None:
            fmt = pick_format(formats, "epub_or_pdf")
        size = 0
        mtime = 0.0
        if fmt is not None:
            info = self.library.format_file(book_id, fmt)
            if info is not None:
                _path, mtime, size = info
        return LocalBook(
            book_id=book_id,
            title=self.library.title(book_id),
            authors=self.library.authors(book_id),
            formats=formats,
            identifiers=identifiers,
            size=size,
            mtime=mtime,
            format=fmt or "",  # pragma: no mcdc: constant
        )

    def _probe_remote_metadata(
        self,
        plan: ReconcilePlan,
        remote_items: list[RemoteItem],
    ) -> ReconcilePlan:
        """Download unmatched EPUB/PDF files just far enough to read metadata.

        The download + read of each file runs in a bounded pool (the same worker
        count as the uploads), because the cost is Graph latency, not file size.
        Everything that is *not* the network stays on this thread: the SQLite
        state is not thread-safe, and the plan rebuilds (pushed to
        :attr:`on_plan`) must run where the review window can see them. The plan
        is rebuilt while probing, so rows move from "download" to "matched" as
        metadata becomes available. A cancel stops queueing new probes and lets
        the ones already on the wire finish.
        """
        if (
            self.metadata_reader is None
            or not plan.local_books
            or not getattr(self.settings, "remote_metadata_scan", True)
        ):
            return plan
        candidates = [
            entry.remote
            for entry in plan.entries
            # A download row always carries its file.
            if entry.status == "download" and entry.remote.extension in {"epub", "pdf"}
        ]
        if not candidates:
            return plan

        metadata: dict[str, tuple[str, str]] = {}
        current = plan
        last_update = time.monotonic()
        #: The cache check stays on this thread: the state is not shared with the pool.
        queue: list[tuple[int, RemoteItem]] = []
        for index, remote in enumerate(candidates):
            # The selected drive is always configured; the fallback covers
            # hand-built items only.
            drive_id = remote.drive_id or self.settings.drive_id  # pragma: no mcdc: degenerate
            cached = self.state.get_remote_metadata(drive_id, remote.id, remote.e_tag)
            if cached is None:
                queue.append((index, remote))
            elif cached[0] or cached[1]:
                metadata[remote.id] = cached
        if metadata:
            current = self._maybe_update_plan(current, remote_items, metadata, last_update)
            last_update = time.monotonic()
        if not queue:
            if not metadata:
                return current
            return self._rebuild_plan(current, remote_items, metadata)

        workers = min(MAX_UPLOAD_WORKERS, max(1, int(self.settings.upload_workers)))
        total = max(1, len(candidates))
        done = len(candidates) - len(queue)
        with tempfile.TemporaryDirectory(prefix="onedrive-meta-", dir=self.temp_root) as temp_dir:
            in_flight: dict[Future, tuple[int, RemoteItem]] = {}
            with ThreadPoolExecutor(
                max_workers=workers, thread_name_prefix="onedrive-meta"
            ) as pool:
                while queue or in_flight:
                    if self._aborted():
                        for future in in_flight:
                            future.cancel()
                        break
                    while queue and len(in_flight) < workers:
                        index, remote = queue.pop(0)
                        in_flight[pool.submit(self._probe_download, temp_dir, index, remote)] = (
                            index,
                            remote,
                        )
                    finished, running = wait(in_flight, return_when=FIRST_COMPLETED, timeout=0.5)
                    for future in finished:
                        _index, remote = in_flight.pop(future)
                        done += 1
                        found = self._finish_probe(future, remote)
                        self._report(
                            SCAN_LISTING_END
                            + (SCAN_METADATA_END - SCAN_LISTING_END) * (done / total),
                            _("Reading book metadata {index}/{total}: {name}").format(
                                index=done, total=total, name=remote.name
                            ),
                        )
                        if found is not None:
                            metadata[remote.id] = found
                            current = self._maybe_update_plan(
                                current, remote_items, metadata, last_update
                            )
                            last_update = time.monotonic()
                    in_flight = {
                        future: pair for future, pair in in_flight.items() if future in running
                    }

        if not metadata:
            return current
        return self._rebuild_plan(current, remote_items, metadata)

    def _probe_download(
        self, temp_dir: str, index: int, remote: RemoteItem
    ) -> tuple[str, str] | None:
        """Download one file and read its metadata; runs in the probe pool.

        The temporary file is the only input and the read is a pure parse, so a
        worker never touches the calibre database or the sync state.
        """
        path = self._download(remote, temp_dir, prefix=f"{index:04d}-")
        info = self.metadata_reader(path, remote.extension)
        if not info:
            return None
        return str(info[0] or ""), str(info[1] or "")  # pragma: no mcdc: constant

    def _finish_probe(self, future: Future, remote: RemoteItem) -> tuple[str, str] | None:
        """Store one finished probe in the sync state (the caller's thread).

        Returns the metadata when it should reach the plan. A successful read is
        cached even when it found nothing, so the next scan does not download
        the file again; a failed probe is not cached and is retried next time.
        """
        drive_id = remote.drive_id or self.settings.drive_id  # pragma: no mcdc: degenerate
        try:
            info = future.result()
        except Exception:  # noqa: BLE001 - metadata is best-effort
            log.debug("Could not read metadata for %s", remote.name, exc_info=True)
            return None
        if info is None:
            return None
        self.state.set_remote_metadata(
            drive_id,
            remote.id,
            info[0],
            info[1],
            e_tag=remote.e_tag,
        )
        if not (info[0] or info[1]):
            return None
        return (info[0], info[1])

    def _maybe_update_plan(
        self,
        plan: ReconcilePlan,
        remote_items: list[RemoteItem],
        metadata: dict[str, tuple[str, str]],
        last_update: float,
    ) -> ReconcilePlan:
        """Rebuild the plan at most every :data:`PLAN_UPDATE_INTERVAL` seconds."""
        if time.monotonic() - last_update < PLAN_UPDATE_INTERVAL:
            return plan
        updated = self._rebuild_plan(plan, remote_items, metadata)
        self._notify_plan(updated, "metadata")
        return updated

    def _rebuild_plan(
        self,
        plan: ReconcilePlan,
        remote_items: list[RemoteItem],
        metadata: dict[str, tuple[str, str]],
    ) -> ReconcilePlan:
        links = {(link.drive_id, link.item_id): link.book_id for link in self.state.all_links()}
        rebuilt = build_reconcile_plan(
            plan.local_books,
            remote_items,
            links=links if links else plan.links,
            preference=self.settings.export_format,
            metadata=metadata,
            index=plan.index,
            exports=plan.exports,
        )
        return self._annotate_rename_previews(rebuilt)

    def _annotate_rename_previews(self, plan: ReconcilePlan) -> ReconcilePlan:
        """Tell every download row which name its file gets in OneDrive.

        The import renames the file to the export name, so the review window
        shows the preview now: title and authors come from the metadata probe
        (the file name stands in when the probe found nothing), the extension
        is the file's own, and the book id is a placeholder because calibre
        only assigns it during the import.
        """
        changed = False
        entries: list[ReconcileEntry] = []
        for entry in plan.entries:
            if entry.status != "download":
                # Other rows keep their note; a download row always carries
                # its file.
                entries.append(entry)
                continue
            title, authors = plan.metadata.get(entry.remote.id, ("", ""))
            if not title:
                title = os.path.splitext(entry.remote.name)[0]
            name = rename_preview(
                title,
                authors,
                entry.remote.extension or "bin",  # pragma: no mcdc: degenerate
            )
            entries.append(
                replace(
                    entry,
                    note=_("Will be renamed in OneDrive to {name} after import").format(name=name),
                )
            )
            changed = True
        return plan if not changed else replace(plan, entries=entries)

    def _persist_upload(self, record: ExportRecord, remote: RemoteItem) -> None:
        """Commit export and link baselines together, then update calibre."""
        link = BookLink.from_remote(record.book_id, remote)
        transaction = getattr(self.state, "transaction", None)
        if callable(transaction):
            with transaction():
                self.state.mark_exported(record)
                self.state.link_book(link)
        else:  # Small protocol-compatible stand-ins need no transaction support.
            self.state.mark_exported(record)
            self.state.link_book(link)
        self._notify_link(link)
        self._index_dirty = True
        self._index_changes += 1
        self._index_change_total += 1

    def _persist_matches(self, plan: ReconcilePlan) -> None:
        """Remember the plan's matched pairs right away so the index covers them."""
        for entry in plan.entries:
            if entry.status != "matched":
                continue
            # A matched row always carries both its book and its file.
            self._persist_link(entry.local.book_id, entry.remote)

    def _persist_link(self, book_id: int, remote: RemoteItem) -> None:
        link = BookLink.from_remote(book_id, remote)
        self.state.link_book(link)
        self._notify_link(link)
        #: A new link is new information for the folder's index file.
        self._index_dirty = True
        self._index_changes += 1
        self._index_change_total += 1

    def _notify_link(self, link: BookLink) -> None:
        if self.link_book is None:
            return
        try:
            self.link_book(link)
        except Exception:  # noqa: BLE001 - calibre metadata is best-effort
            log.warning("Could not save the OneDrive link for book %s", link.book_id, exc_info=True)

    def _list_folder(
        self, on_page: Callable[[list[RemoteItem]], None] | None = None
    ) -> list[RemoteItem]:
        """Direct children of the selected folder (subfolders are never entered).

        ``on_page`` is called with every Graph page, which lets a scan report the
        files it found while a large folder is still being listed.
        """
        seen: list[RemoteItem] = []
        stream = getattr(self.graph, "iter_children", None)
        if callable(stream):

            def report_stream(page: list[RemoteItem]) -> None:
                if on_page is not None:
                    on_page([item for item in page if not item.deleted])

            for item in stream(
                self.settings.drive_id,
                self.settings.folder_id,
                on_page=report_stream,
            ):
                if not item.deleted:
                    seen.append(item)
            return seen

        def report(page: list[RemoteItem]) -> None:
            alive = [item for item in page if not item.deleted]
            seen.extend(alive)
            if on_page is not None:
                on_page(alive)

        self.graph.list_children(
            self.settings.drive_id,
            self.settings.folder_id,
            on_page=report,
        )
        return seen

    def _ensure_export_folder(self) -> RemoteItem:
        """The selected folder is the destination; there is no export subfolder."""
        if self._export_folder is None:
            self._export_folder = self.graph.get_item(
                self.settings.drive_id,
                self.settings.folder_id,
            )
        return self._export_folder

    def _upload_bytes(self, entries: list[ReconcileEntry]) -> int:
        """Total size of the files an upload pass will send, for the estimate.

        Books without a syncable format are counted as 0; they are skipped by the
        upload itself, so the estimate only has to cover the real transfers.
        """
        total = 0
        for entry in entries:
            book = entry.local
            if book is None:
                continue
            fmt = pick_format(book.formats, self.settings.export_format)
            info = self.library.format_file(book.book_id, fmt) if fmt else None
            if info is not None:
                total += int(info[2])
        return total

    def _transfer_bytes(self, entries: list[ReconcileEntry]) -> int:
        """Total bytes the selected rows will move, for the estimate."""
        uploads = [entry for entry in entries if entry.status in {"upload", "upload_update"}]
        downloads = sum(
            _row_size(entry)
            for entry in entries
            # A download or update row always carries its file.
            if entry.status in {"download", "remote_changed"}
        )
        return self._upload_bytes(uploads) + downloads

    @staticmethod
    def _part(meter: TransferMeter, fallback: float) -> float:
        """Progress share: transferred bytes, or rows when the size is unknown."""
        return meter.fraction if meter.total_bytes > 0 else fallback

    def _upload_entries(
        self,
        entries: list[ReconcileEntry],
        result: SyncResult,
        meter: TransferMeter,
        *,
        count_index_failure: bool = True,
        plan: ReconcilePlan | None = None,
    ) -> None:
        """Upload the queue with up to ``upload_workers`` files in flight.

        Graph answers a plain PUT in a few seconds, and the time is request
        latency, not the file size, so a few concurrent uploads scale almost
        linearly. Everything that is *not* the network stays on this thread:
        the calibre library is not thread-safe and neither is the SQLite
        connection that records what was uploaded.

        ``plan`` is the plan the rows came from; publishing it after a batch is
        what makes the review window tick through the list book by book.
        """
        workers = min(MAX_UPLOAD_WORKERS, max(1, int(self.settings.upload_workers)))
        #: A failed index write is a failure of the bulk action itself; for a
        #: review pass the rows are the point, so there it is only logged.
        index_target = result if count_index_failure else None
        #: Rows this pass finished, waiting to be shown in the window.
        changed: list[ReconcileEntry] = []

        def publish() -> None:
            if plan is not None:
                self._publish_rows(plan, changed)

        queue = list(entries)
        total = max(1, len(queue))
        queued = 0
        pending: dict[Future, tuple[ReconcileEntry, UploadJob]] = {}
        with ThreadPoolExecutor(max_workers=workers) as pool:
            while queue or pending:
                if self._aborted():
                    publish()
                    self._flush_index(index_target, force=True)
                    result.cancelled = True
                    result.errors.append("Sync cancelled.")
                    for future in pending:
                        future.cancel()
                    break
                while queue and len(pending) < workers:
                    entry = queue.pop(0)
                    try:
                        job = self._prepare_upload(entry)
                    except Exception as exc:  # noqa: BLE001 - isolate per book
                        self._report_upload_failure(result, entry, exc)
                        continue
                    if job is None:
                        result.skipped += 1
                        continue
                    self._report(
                        0.1 + 0.8 * self._part(meter, queued / total),
                        meter.line(
                            _("Uploading {index}/{total}: {name}").format(
                                index=queued + 1, total=total, name=entry.display()
                            )
                        ),
                    )
                    queued += 1
                    pending[pool.submit(self._send_upload, job, meter)] = (entry, job)
                finished, running = wait(pending, return_when=FIRST_COMPLETED, timeout=0.5)
                for future in finished:
                    entry, job = pending.pop(future)
                    changed.append(self._finish_upload(entry, job, future, result))
                if finished:
                    # The rows the window shows are updated first, so a finished
                    # book leaves the list, then the folder's index.
                    publish()
                    # One rewrite per finished batch, not one per book: in a pool
                    # several books land between two flushes anyway.
                    self._flush_index(index_target, 0.1 + 0.8 * self._part(meter, queued / total))
                pending = {future: pair for future, pair in pending.items() if future in running}

    def _publish_rows(self, plan: ReconcilePlan, rows: list[ReconcileEntry]) -> None:
        """Put finished rows into the plan and show that plan.

        A plan entry is frozen, so a pass cannot flip a row in place: the new row
        takes the old one's position and the window repaints from the plan it
        already has. ``rows`` is emptied, so a row is never published twice.
        """
        if not rows:
            return
        positions = {entry.key: index for index, entry in enumerate(plan.entries)}
        for row in rows:
            index = positions.get(row.key)
            if index is not None:
                plan.entries[index] = row
        rows.clear()
        self._notify_plan(plan, "transfer")

    @staticmethod
    def _report_upload_failure(result: SyncResult, entry: ReconcileEntry, exc: Exception) -> None:
        """Count one book as failed without stopping the rest of the pass."""
        result.failed += 1
        result.errors.append(f"{entry.display()}: {exc}")
        result.failed_keys.append(entry.key)
        log.warning("Upload failed for %s", entry.key, exc_info=True)

    def _prepare_upload(self, entry: ReconcileEntry) -> UploadJob | None:
        """Read everything the upload of ``entry`` needs, on the caller's thread."""
        book = entry.local
        if book is None:
            raise SyncError("No local book for this row.")
        fmt = pick_format(book.formats, self.settings.export_format)
        if fmt is None:
            return None
        info = self.library.format_file(book.book_id, fmt)
        if info is None:
            return None
        path, mtime, size = info
        folder = self._ensure_export_folder()
        name = build_export_name(
            self.library.title(book.book_id),
            self.library.authors(book.book_id),
            book.book_id,
            fmt,
        )

        existing = self.state.get_export(book.book_id, fmt)
        link = self.state.get_link(book.book_id)
        item_id = ""
        if existing is not None and existing.name == name:
            item_id = existing.item_id
        elif link is not None and link.extension == fmt:
            item_id = link.item_id
        if_match = ""
        if entry.status == "upload_update" and entry.remote:  # pragma: no mcdc: unreachable
            # An upload_update row is always linked to a listed file; the
            # remote check only narrows the type for the attribute access.
            if_match = entry.remote.e_tag

        return UploadJob(
            entry=entry,
            book_id=book.book_id,
            fmt=fmt,
            path=path,
            mtime=mtime,
            size=size,
            name=name,
            parent_id=folder.id,
            item_id=item_id,
            if_match=if_match,
        )

    def _send_upload(self, job: UploadJob, meter: TransferMeter) -> RemoteItem:
        """Run one Graph upload; only ever called from a worker thread."""

        def report(uploaded: int) -> None:
            meter.add(uploaded - job.reported)
            job.reported = uploaded

        started = self.clock()
        try:
            return self._upload_with_fallback(
                self.settings.drive_id,
                job.parent_id,
                job.name,
                job.path,
                job.item_id,
                report,
                if_match=job.if_match,
            )
        finally:
            #: Wall time of this file alone, including the 404 retry path.
            job.seconds = max(0.0, self.clock() - started)

    def _finish_upload(
        self, entry: ReconcileEntry, job: UploadJob, future: Future, result: SyncResult
    ) -> ReconcileEntry:
        """Record a finished upload in the sync state (the caller's thread).

        Returns the row as it now stands: a plan entry is a frozen value, so the
        caller gets a new one and the review window shows a linked book with its
        own transfer report in place of the pending upload.
        """
        try:
            uploaded = future.result()
        except Exception as exc:  # noqa: BLE001 - isolate per book
            self._report_upload_failure(result, entry, exc)
            return entry
        self._persist_upload(
            ExportRecord(
                book_id=job.book_id,
                fmt=job.fmt,
                drive_id=self.settings.drive_id,
                item_id=uploaded.id,
                name=uploaded.name,
                e_tag=uploaded.e_tag,
                size=job.size,
                local_mtime=job.mtime,
            ),
            uploaded,
        )
        result.exported += 1
        return replace(
            entry,
            status="matched",
            remote=uploaded,
            transfer=format_transfer(job.size, job.seconds),
        )

    def _apply_remote_update(
        self,
        entry: ReconcileEntry,
        temp_dir: str,
        index: int,
        result: SyncResult,
        on_progress: Callable[[int], None] | None = None,
    ) -> RemoteItem:
        """Replace a linked calibre format with its changed OneDrive version."""
        remote = entry.remote
        book = entry.local
        if remote is None or book is None:
            raise SyncError("No linked calibre book for this OneDrive update.")
        path = self._download(remote, temp_dir, prefix=f"{index:04d}-", on_progress=on_progress)
        book_id = self.update_book(book.book_id, path, remote.extension)
        if not book_id:
            raise SyncError("calibre did not accept the updated book file.")
        drive_id = remote.drive_id or self.settings.drive_id  # pragma: no mcdc: degenerate
        # Record the completed calibre operation before any other bookkeeping;
        # a cancellation or crash now cannot import the same remote item again.
        info = self.library.format_file(book.book_id, remote.extension)
        remote_size = int(remote.size) if remote.size else 0
        local_mtime = float(info[1]) if info is not None else 0.0
        local_size = int(info[2]) if info is not None else remote_size
        self.state.mark_imported(
            drive_id,
            remote.id,
            name=remote.name,
            e_tag=remote.e_tag,
            size=remote.size,
            book_id=book.book_id,
        )
        self.state.mark_exported(
            ExportRecord(
                book_id=book.book_id,
                fmt=remote.extension,
                drive_id=drive_id,
                item_id=remote.id,
                name=remote.name,
                e_tag=remote.e_tag,
                size=local_size,
                local_mtime=local_mtime,
            )
        )
        self._persist_link(book.book_id, remote)
        result.updated += 1
        return remote

    def _apply_download(
        self,
        entry: ReconcileEntry,
        temp_dir: str,
        index: int,
        result: SyncResult,
        on_progress: Callable[[int], None] | None = None,
    ) -> RemoteItem:
        """Import one row's file into calibre; returns the file as it stands now.

        The file is renamed before the state is written, so the import record,
        the book link and the folder index all describe the name the file has
        in OneDrive afterwards.
        """
        remote = entry.remote
        if remote is None:
            raise SyncError("No OneDrive file for this row.")
        path = self._download(remote, temp_dir, prefix=f"{index:04d}-", on_progress=on_progress)
        book_id = self.add_book(path)
        if not book_id:
            raise SyncError("calibre did not return a book id.")
        drive_id = remote.drive_id or self.settings.drive_id  # pragma: no mcdc: degenerate
        # The calibre add is irreversible from this engine's point of view.
        # Persist it before a best-effort rename so a crash cannot cause a
        # second imported copy on the next Download all pass.
        self.state.mark_imported(
            drive_id,
            remote.id,
            name=remote.name,
            e_tag=remote.e_tag,
            size=remote.size,
            book_id=book_id,
        )
        remote = self._rename_imported(drive_id, remote, book_id, result)
        self.state.mark_imported(
            drive_id,
            remote.id,
            name=remote.name,
            e_tag=remote.e_tag,
            size=remote.size,
            book_id=book_id,
        )
        self._persist_link(book_id, remote)
        result.imported += 1
        return remote

    def _rename_imported(
        self,
        drive_id: str,
        remote: RemoteItem,
        book_id: int,
        result: SyncResult,
    ) -> RemoteItem:
        """Rename an imported file the way an upload would have named it.

        A download keeps the book in calibre and the file in OneDrive; giving
        the file the ``Author - Title (book id)`` name every uploaded file has
        is what makes the folder read like one collection. A rename that fails
        — the target name is already taken, or Graph refuses it — keeps the old
        name, because the import itself is already done.
        """
        try:
            name = build_export_name(
                self.library.title(book_id),
                self.library.authors(book_id),
                book_id,
                remote.extension or "bin",  # pragma: no mcdc: degenerate
            )
        except Exception:  # noqa: BLE001 - the import is done, the name is cosmetic
            log.warning(
                "Could not read book %s for the OneDrive rename; keeping %s",
                book_id,
                remote.name,
                exc_info=True,
            )
            return remote
        if name.casefold() == remote.name.casefold():
            return remote
        try:
            renamed = self.graph.rename_item(drive_id, remote.id, name)
        except GraphError as exc:
            if exc.status == 409:
                message = _(
                    "Kept the OneDrive name {old}: {new} is already used by another file."
                ).format(old=remote.name, new=name)
            else:
                message = _("Could not rename {old} in OneDrive: {error}").format(
                    old=remote.name, error=exc
                )
            result.errors.append(message)
            log.warning(
                "Could not rename %s to %s in OneDrive",
                remote.name,
                name,
                exc_info=exc.status != 409,
            )
            return remote
        log.info("Renamed %s to %s in OneDrive", remote.name, renamed.name)
        return renamed

    def _apply_delete(self, entry: ReconcileEntry, result: SyncResult) -> None:
        remote = entry.remote
        if remote is None:
            raise SyncError("No OneDrive file for this row.")
        drive_id = remote.drive_id or self.settings.drive_id  # pragma: no mcdc: degenerate
        self.graph.delete_item(drive_id, remote.id)
        link = self.state.get_link_by_item(drive_id, remote.id)
        if link is not None:
            self.state.unlink_book(link.book_id)
        result.deleted += 1
        self._index_dirty = True
        self._index_changes += 1
        self._index_change_total += 1

    def _upload_with_fallback(
        self,
        drive_id: str,
        parent_id: str,
        name: str,
        path: str,
        item_id: str,
        on_progress: Callable[[int], None] | None = None,
        if_match: str = "",
    ) -> RemoteItem:
        options = {"on_progress": on_progress}
        if if_match:
            options["if_match"] = if_match
        if item_id:
            try:
                return self.graph.upload_file(
                    drive_id,
                    parent_id,
                    name,
                    path,
                    item_id=item_id,
                    conflict="rename",
                    **options,
                )
            except GraphError as exc:
                if exc.status != 404:
                    raise
                log.info("Previous OneDrive item is gone; uploading %s again", name)
        return self.graph.upload_file(drive_id, parent_id, name, path, conflict="rename", **options)

    # -- calibre index ------------------------------------------------------

    def _index_path(self) -> str:
        """Path of the index file inside the selected folder."""
        folder = str(self.settings.folder_path or "").rstrip("/")  # pragma: no mcdc: constant
        return f"{folder}/{INDEX_FILENAME}"

    def _load_index_by_path(self) -> BookIndex | None:
        """Read the index file directly by its path.

        Listing a whole folder to find one known file is slow on the big
        libraries people keep in OneDrive, so this addresses the file itself and
        needs a single request.
        """
        try:
            with tempfile.TemporaryDirectory(
                prefix="onedrive-index-", dir=self.temp_root
            ) as temp_dir:
                dest = os.path.join(temp_dir, INDEX_FILENAME)
                self.graph.download_path(self.settings.drive_id, self._index_path(), dest)
                with open(dest, encoding="utf-8") as handle:
                    index = BookIndex.from_json(handle.read())
        except GraphError as exc:
            if exc.status != 404:
                raise
            # A missing index file is the normal first run, a missing folder is a
            # setup problem: confirm which of the two it is, then report the folder.
            self.graph.get_item(self.settings.drive_id, self.settings.folder_id)
            return None
        except Exception:  # noqa: BLE001 - a broken index counts as missing
            log.warning("Could not read the OneDrive index", exc_info=True)
            return None
        if not index.books or not index.belongs_to(self.index_library_id, self.settings.folder_id):
            return None
        return index

    def _prune_stale_links(self, remote_items: list[RemoteItem]) -> None:
        """Forget links whose file has vanished from the selected folder.

        Deleting the files in OneDrive by hand (or with the web UI) is the normal
        way a backup gets cleared, and the plugin is not told about it. Without
        this the review window keeps showing those books as linked to OneDrive
        forever, so the folder looks populated while it is empty.
        """
        stale = self.state.prune_links(self.settings.drive_id, {item.id for item in remote_items})
        self.stale_links = stale
        if not stale:
            return
        log.info("Dropped %d stale OneDrive link(s)", len(stale))
        self._report(
            SCAN_METADATA_END,
            _("Ignored {count} link(s) to files that are no longer in OneDrive.").format(
                count=len(stale)
            ),
        )

    def _load_index(
        self,
        remote_items: list[RemoteItem],
    ) -> tuple[RemoteItem | None, BookIndex | None]:
        """Download and parse the index file, if the folder has one."""
        item = next(
            (
                entry
                for entry in remote_items
                if not entry.is_folder and entry.name == INDEX_FILENAME
            ),
            None,
        )
        #: Later writes during this pass replace this very file.
        self._index_item = item
        if item is None:
            return None, None
        try:
            with tempfile.TemporaryDirectory(
                prefix="onedrive-index-", dir=self.temp_root
            ) as temp_dir:
                path = self._download(item, temp_dir, prefix="index-")
                with open(path, encoding="utf-8") as handle:
                    index = BookIndex.from_json(handle.read())
        except Exception:  # noqa: BLE001 - a broken index must not stop a scan
            log.warning("Could not read the OneDrive index", exc_info=True)
            return item, None
        if not index.books or not index.belongs_to(self.index_library_id, self.settings.folder_id):
            return item, None
        return item, index

    def _flush_index(
        self, result: SyncResult | None = None, fraction: float = 0.95, *, force: bool = False
    ) -> None:
        """Push the index file whenever the last book changed what it says.

        The index is what makes the next scan deterministic, so it has to
        describe the folder *during* a pass, not only after one: closing the
        window halfway through an upload is a pause, and a pause is only a pause
        if the folder can explain itself afterwards.

        A write that fails is retried with growing gaps (next book, then two,
        then four) so a dead endpoint does not cost one request per book, while a
        OneDrive that recovers mid-pass is caught again. The failure is reported
        through ``result`` when the caller wants it counted.
        """
        if not self._index_dirty:
            return
        if (
            not force
            and self._index_change_total > INDEX_DEBOUNCE_AFTER
            and self._index_changes < INDEX_BATCH_SIZE
        ):
            return
        if self._index_skip > 0 and not force:
            self._index_skip -= 1
            return
        if force:
            self._index_skip = 0
        self._index_dirty = False
        self._index_changes = 0
        self._report(fraction, _("Writing the OneDrive index…"))
        try:
            written = self._write_index_from_state(self._index_item)
        except Exception as exc:  # noqa: BLE001 - the books are already uploaded
            self._index_skip = self._index_backoff
            self._index_backoff *= 2
            log.warning("Could not write the OneDrive index", exc_info=True)
            if result is not None:
                result.failed += 1
                result.errors.append(f"OneDrive index: {exc}")
            return
        self._index_skip = 0
        self._index_backoff = 1
        if written is not None:
            self._index_item = written

    def _write_index_from_state(self, existing: RemoteItem | None = None) -> RemoteItem | None:
        """Write the index that maps every linked book to its OneDrive item."""
        book_remotes: dict[int, RemoteItem] = {}
        for link in self.state.all_links():
            if not link.item_id or not link.name:
                continue
            book_remotes[int(link.book_id)] = RemoteItem(
                id=link.item_id,
                name=link.name,
                drive_id=link.drive_id or self.settings.drive_id,  # pragma: no mcdc: degenerate
                size=int(link.size),
                e_tag=link.e_tag,
                web_url=link.web_url,
            )
        if not book_remotes:
            return None
        index = build_index(
            book_remotes,
            generated=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            library=self.index_library_id,
            folder_id=self.settings.folder_id,
        )
        with tempfile.TemporaryDirectory(prefix="onedrive-index-", dir=self.temp_root) as temp_dir:
            path = os.path.join(temp_dir, INDEX_FILENAME)
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(index.to_json())
            uploaded = self.graph.upload_file(
                self.settings.drive_id,
                self.settings.folder_id,
                INDEX_FILENAME,
                path,
                item_id=existing.id if existing is not None else None,
                conflict="replace",
            )
        log.info("Wrote the OneDrive index with %s book(s)", len(index.books))
        return uploaded

    # -- helpers ------------------------------------------------------------

    def _aborted(self) -> bool:
        try:
            return bool(self.should_abort and self.should_abort())
        except Exception:  # noqa: BLE001 - abort hooks must not break a sync
            return False

    def _report(self, fraction: float, message: str) -> None:
        if self.on_progress is None:
            return
        try:
            self.on_progress(max(0.0, min(1.0, float(fraction))), message)
        except Exception:  # noqa: BLE001 - progress is best-effort
            log.debug("Progress callback failed", exc_info=True)

    def _notify_plan(self, plan: ReconcilePlan, phase: str) -> None:
        """Publish a live plan snapshot to the review window (best effort)."""
        if self.on_plan is None:
            return
        try:
            self.on_plan(plan, phase)
        except Exception:  # noqa: BLE001 - the UI updating must not break a scan
            log.debug("Plan callback failed", exc_info=True)
