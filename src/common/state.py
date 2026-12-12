"""Persistent sync state (which remote items were imported / books exported).

The database lives in calibre's configuration directory and is the reason a
second scan does not re-import every remote file or re-upload every book. It
also keeps the legacy per-folder delta links so a cleared drive starts clean.
"""

from __future__ import annotations

import hashlib
import os
import sqlite3
import time
from collections.abc import Iterable, Iterator
from contextlib import contextmanager

from .models import BookLink, ExportRecord

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS imported_items (
    drive_id TEXT NOT NULL,
    item_id TEXT NOT NULL,
    name TEXT,
    e_tag TEXT,
    size INTEGER,
    book_id INTEGER,
    imported_at REAL NOT NULL,
    PRIMARY KEY (drive_id, item_id)
);
CREATE TABLE IF NOT EXISTS exported_books (
    book_id INTEGER NOT NULL,
    fmt TEXT NOT NULL,
    drive_id TEXT NOT NULL,
    item_id TEXT NOT NULL,
    name TEXT NOT NULL,
    e_tag TEXT,
    size INTEGER,
    local_mtime REAL,
    exported_at REAL NOT NULL,
    PRIMARY KEY (book_id, fmt)
);
CREATE TABLE IF NOT EXISTS book_links (
    book_id INTEGER PRIMARY KEY,
    drive_id TEXT NOT NULL,
    item_id TEXT NOT NULL,
    name TEXT,
    web_url TEXT,
    size INTEGER,
    e_tag TEXT,
    linked_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS remote_metadata (
    drive_id TEXT NOT NULL,
    item_id TEXT NOT NULL,
    e_tag TEXT,
    title TEXT,
    authors TEXT,
    probed_at REAL NOT NULL,
    PRIMARY KEY (drive_id, item_id)
);
"""


def default_state_path(library_id: str = "", drive_id: str = "", folder_id: str = "") -> str:
    """Return the SQLite path for one library and OneDrive destination.

    The legacy unscoped path remains available for migrations and headless
    callers. A complete scope gets a separate store: calibre book ids are only
    unique inside a library, and export/import records from two folders must
    never turn one another's files into false matches.
    """
    base = os.environ.get("CALIBRE_CONFIG_DIRECTORY", "")
    if not base:
        try:
            from calibre.utils.config import config_dir

            base = str(config_dir)
        except Exception:  # noqa: BLE001 - headless/tests
            base = os.path.join(os.path.expanduser("~"), ".config", "calibre")
    if library_id and drive_id and folder_id:
        scope = "\0".join((str(library_id), str(drive_id), str(folder_id)))
        digest = hashlib.sha256(scope.encode("utf-8")).hexdigest()[:24]
        filename = f"state-{digest}.sqlite"
    else:
        filename = "state.sqlite"
    return os.path.join(base, "plugins", "onedrive_sync", filename)


class StateStore:
    """SQLite-backed, durable sync state."""

    def __init__(self, path: str | None = None) -> None:
        self.path = path or default_state_path()  # pragma: no mcdc: degenerate
        parent = os.path.dirname(self.path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._conn = sqlite3.connect(self.path, timeout=30, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._transaction_depth = 0
        self._conn.executescript(_SCHEMA)
        self._commit()

    def close(self) -> None:
        self._conn.close()

    def _commit(self) -> None:
        if self._transaction_depth == 0:
            self._conn.commit()

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """Group related records into one durable SQLite transaction."""
        outermost = self._transaction_depth == 0
        self._transaction_depth += 1
        try:
            yield
        except BaseException:
            self._transaction_depth -= 1
            if outermost:
                self._conn.rollback()
            raise
        else:
            self._transaction_depth -= 1
            if outermost:
                self._commit()

    def __enter__(self) -> StateStore:
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    # -- generic metadata ---------------------------------------------------

    def get_meta(self, key: str, default: str = "") -> str:
        row = self._conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return str(row["value"]) if row else default

    def set_meta(self, key: str, value: str) -> None:
        self._conn.execute(
            "INSERT INTO meta(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
        self._commit()

    # -- OneDrive delta -----------------------------------------------------

    @staticmethod
    def _delta_key(drive_id: str, folder_id: str | None) -> str:
        return f"delta::{drive_id}::{folder_id or 'root'}"  # pragma: no mcdc: constant

    def get_delta_link(self, drive_id: str, folder_id: str | None) -> str:
        return self.get_meta(self._delta_key(drive_id, folder_id))

    def set_delta_link(self, drive_id: str, folder_id: str | None, link: str) -> None:
        self.set_meta(self._delta_key(drive_id, folder_id), link)

    def forget_drive(self, drive_id: str) -> None:
        """Drop every sync record and delta link for a drive that was emptied."""
        drive_id = str(drive_id)
        for table in ("imported_items", "book_links", "remote_metadata", "exported_books"):
            self._conn.execute(f"DELETE FROM {table} WHERE drive_id = ?", (drive_id,))
        self._conn.execute("DELETE FROM meta WHERE key LIKE ?", (f"delta::{drive_id}::%",))
        self._commit()

    # -- import bookkeeping -------------------------------------------------

    def is_imported(self, drive_id: str, item_id: str) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM imported_items WHERE drive_id = ? AND item_id = ?",
            (drive_id, item_id),
        ).fetchone()
        return row is not None

    def mark_imported(
        self,
        drive_id: str,
        item_id: str,
        *,
        name: str = "",
        e_tag: str = "",
        size: int = 0,
        book_id: int | None = None,
    ) -> None:
        self._conn.execute(
            "INSERT INTO imported_items(drive_id, item_id, name, e_tag, size, book_id, "
            "imported_at) VALUES(?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(drive_id, item_id) DO UPDATE SET name = excluded.name, "
            "e_tag = excluded.e_tag, size = excluded.size, book_id = excluded.book_id, "
            "imported_at = excluded.imported_at",
            (drive_id, item_id, name, e_tag, int(size), book_id, time.time()),
        )
        self._commit()

    def get_import_by_book(self, book_id: int) -> BookLink | None:
        """Return the last remote item that was imported as ``book_id``."""
        row = self._conn.execute(
            "SELECT * FROM imported_items WHERE book_id = ? ORDER BY imported_at DESC LIMIT 1",
            (int(book_id),),
        ).fetchone()
        if row is None:
            return None
        return BookLink(
            book_id=int(row["book_id"]),
            drive_id=str(row["drive_id"]),
            item_id=str(row["item_id"]),
            name=str(row["name"] or ""),  # pragma: no mcdc: constant
            size=int(row["size"] or 0),  # pragma: no mcdc: constant
            e_tag=str(row["e_tag"] or ""),  # pragma: no mcdc: constant
        )

    # -- book ↔ OneDrive links ---------------------------------------------

    def link_book(self, link: BookLink) -> None:
        self._conn.execute(
            "INSERT INTO book_links(book_id, drive_id, item_id, name, web_url, size, "
            "e_tag, linked_at) VALUES(?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(book_id) DO UPDATE SET drive_id = excluded.drive_id, "
            "item_id = excluded.item_id, name = excluded.name, web_url = excluded.web_url, "
            "size = excluded.size, e_tag = excluded.e_tag, linked_at = excluded.linked_at",
            (
                int(link.book_id),
                link.drive_id,
                link.item_id,
                link.name,
                link.web_url,
                int(link.size),
                link.e_tag,
                time.time(),
            ),
        )
        self._commit()

    def get_link(self, book_id: int) -> BookLink | None:
        row = self._conn.execute(
            "SELECT * FROM book_links WHERE book_id = ?",
            (int(book_id),),
        ).fetchone()
        return self._link_from_row(row)

    def get_link_by_item(self, drive_id: str, item_id: str) -> BookLink | None:
        row = self._conn.execute(
            "SELECT * FROM book_links WHERE drive_id = ? AND item_id = ?",
            (drive_id, item_id),
        ).fetchone()
        return self._link_from_row(row)

    def all_links(self) -> list[BookLink]:
        rows = self._conn.execute("SELECT * FROM book_links ORDER BY book_id").fetchall()
        return [link for row in rows if (link := self._link_from_row(row)) is not None]

    def unlink_book(self, book_id: int) -> None:
        self._conn.execute("DELETE FROM book_links WHERE book_id = ?", (int(book_id),))
        self._commit()

    def prune_links(self, drive_id: str, item_ids: Iterable[str]) -> list[BookLink]:
        """Drop this drive's links whose item is not in ``item_ids``.

        Files deleted in OneDrive outside the plugin leave links behind that point
        at nothing, so the book keeps a link and a calibre identifier for a file
        that no longer exists. A scan knows which items are really there, which
        makes it the right moment to forget the rest. Returns what was dropped.
        """
        keep = set(item_ids)
        stale = [
            link
            for link in self.all_links()
            if link.drive_id == drive_id and link.item_id not in keep
        ]
        for link in stale:
            self.unlink_book(link.book_id)
        return stale

    @staticmethod
    def _link_from_row(row) -> BookLink | None:
        if row is None:
            return None
        return BookLink(
            book_id=int(row["book_id"]),
            drive_id=str(row["drive_id"]),
            item_id=str(row["item_id"]),
            name=str(row["name"] or ""),  # pragma: no mcdc: constant
            web_url=str(row["web_url"] or ""),  # pragma: no mcdc: constant
            size=int(row["size"] or 0),  # pragma: no mcdc: constant
            e_tag=str(row["e_tag"] or ""),  # pragma: no mcdc: constant
        )

    # -- remote ebook metadata ---------------------------------------------

    def get_remote_metadata(
        self,
        drive_id: str,
        item_id: str,
        e_tag: str = "",
    ) -> tuple[str, str] | None:
        """Return cached ``(title, authors)`` for a remote file, if fresh."""
        row = self._conn.execute(
            "SELECT * FROM remote_metadata WHERE drive_id = ? AND item_id = ?",
            (drive_id, item_id),
        ).fetchone()
        if row is None:
            return None
        cached_tag = str(row["e_tag"] or "")  # pragma: no mcdc: constant
        if e_tag and cached_tag and cached_tag != e_tag:
            return None
        return str(row["title"] or ""), str(row["authors"] or "")  # pragma: no mcdc: constant

    def set_remote_metadata(
        self,
        drive_id: str,
        item_id: str,
        title: str,
        authors: str,
        *,
        e_tag: str = "",
    ) -> None:
        self._conn.execute(
            "INSERT INTO remote_metadata(drive_id, item_id, e_tag, title, authors, probed_at) "
            "VALUES(?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(drive_id, item_id) DO UPDATE SET e_tag = excluded.e_tag, "
            "title = excluded.title, authors = excluded.authors, "
            "probed_at = excluded.probed_at",
            (drive_id, item_id, e_tag, title, authors, time.time()),
        )
        self._commit()

    # -- export bookkeeping -------------------------------------------------

    @staticmethod
    def _export_from_row(row) -> ExportRecord:
        return ExportRecord(
            book_id=int(row["book_id"]),
            fmt=str(row["fmt"]),
            drive_id=str(row["drive_id"]),
            item_id=str(row["item_id"]),
            name=str(row["name"]),
            e_tag=str(row["e_tag"] or ""),  # pragma: no mcdc: constant
            size=int(row["size"] or 0),  # pragma: no mcdc: constant
            local_mtime=float(row["local_mtime"] or 0.0),  # pragma: no mcdc: constant
        )

    def get_export(self, book_id: int, fmt: str) -> ExportRecord | None:
        row = self._conn.execute(
            "SELECT * FROM exported_books WHERE book_id = ? AND fmt = ?",
            (book_id, fmt.lower()),
        ).fetchone()
        return self._export_from_row(row) if row is not None else None

    def all_exports(self) -> list[ExportRecord]:
        """Return every export baseline used for change/conflict detection."""
        rows = self._conn.execute("SELECT * FROM exported_books ORDER BY book_id, fmt")
        return [self._export_from_row(row) for row in rows]

    def is_exported(self, book_id: int, fmt: str, local_mtime: float, size: int) -> bool:
        record = self.get_export(book_id, fmt)
        if record is None:
            return False
        return record.size == int(size) and abs(record.local_mtime - local_mtime) < 0.001

    def is_exported_item(self, drive_id: str, item_id: str) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM exported_books WHERE drive_id = ? AND item_id = ?",
            (drive_id, item_id),
        ).fetchone()
        return row is not None

    def mark_exported(self, record: ExportRecord) -> None:
        self._conn.execute(
            "INSERT INTO exported_books(book_id, fmt, drive_id, item_id, name, e_tag, size, "
            "local_mtime, exported_at) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(book_id, fmt) DO UPDATE SET drive_id = excluded.drive_id, "
            "item_id = excluded.item_id, name = excluded.name, e_tag = excluded.e_tag, "
            "size = excluded.size, local_mtime = excluded.local_mtime, "
            "exported_at = excluded.exported_at",
            (
                int(record.book_id),
                record.fmt.lower(),
                record.drive_id,
                record.item_id,
                record.name,
                record.e_tag,
                int(record.size),
                float(record.local_mtime),
                time.time(),
            ),
        )
        self._commit()
