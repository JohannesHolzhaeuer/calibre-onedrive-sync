"""Tests for the SQLite sync state."""

from __future__ import annotations

import os
import sys
import types
from pathlib import Path

import pytest

from onedrive_sync.common.models import BookLink, ExportRecord
from onedrive_sync.common.state import StateStore, default_state_path


def test_meta_and_delta_links(tmp_path):
    with StateStore(str(tmp_path / "state.sqlite")) as state:
        assert state.get_meta("missing") == ""
        assert state.get_meta("missing", "fallback") == "fallback"
        state.set_meta("key", "value")
        assert state.get_meta("key") == "value"
        state.set_meta("key", "updated")
        assert state.get_meta("key") == "updated"

        assert state.get_delta_link("drive", "folder") == ""
        state.set_delta_link("drive", "folder", "link")
        assert state.get_delta_link("drive", "folder") == "link"
        assert state.get_delta_link("drive", None) == ""
        state.set_delta_link("drive", None, "root-link")
        assert state.get_delta_link("drive", None) == "root-link"


def test_imported_items(tmp_path):
    with StateStore(str(tmp_path / "state.sqlite")) as state:
        assert not state.is_imported("drive", "item")
        state.mark_imported("drive", "item", name="a.epub", e_tag="etag", size=10, book_id=1)
        assert state.is_imported("drive", "item")
        state.mark_imported("drive", "item", name="b.epub", size=20, book_id=2)
        assert state.is_imported("drive", "item")


def test_export_records(tmp_path):
    with StateStore(str(tmp_path / "state.sqlite")) as state:
        assert state.get_export(1, "epub") is None
        assert not state.is_exported(1, "epub", 1.0, 10)
        record = ExportRecord(
            book_id=1,
            fmt="epub",
            drive_id="drive",
            item_id="item",
            name="book.epub",
            e_tag="etag",
            size=10,
            local_mtime=1.0,
        )
        state.mark_exported(record)
        loaded = state.get_export(1, "epub")
        assert loaded == record
        assert state.is_exported(1, "epub", 1.0, 10)
        assert not state.is_exported(1, "epub", 2.0, 10)
        assert not state.is_exported(1, "epub", 1.0, 11)
        assert state.is_exported_item("drive", "item")
        assert not state.is_exported_item("drive", "other")

        record2 = ExportRecord(
            book_id=1,
            fmt="EPUB",
            drive_id="drive2",
            item_id="item2",
            name="book2.epub",
            size=11,
            local_mtime=2.0,
        )
        state.mark_exported(record2)
        assert state.get_export(1, "epub").item_id == "item2"


def test_default_state_path_uses_env(monkeypatch, tmp_path):
    monkeypatch.setenv("CALIBRE_CONFIG_DIRECTORY", str(tmp_path))
    expected = tmp_path / "plugins" / "onedrive_sync" / "state.sqlite"
    assert default_state_path() == str(expected)


def test_default_state_path_reads_calibre_config_dir(monkeypatch, tmp_path):
    monkeypatch.delenv("CALIBRE_CONFIG_DIRECTORY", raising=False)
    calibre_config = types.ModuleType("calibre.utils.config")
    calibre_config.config_dir = tmp_path / "calibre"
    calibre_utils = types.ModuleType("calibre.utils")
    calibre_utils.config = calibre_config
    monkeypatch.setitem(sys.modules, "calibre.utils", calibre_utils)
    monkeypatch.setitem(sys.modules, "calibre.utils.config", calibre_config)

    expected = tmp_path / "calibre" / "plugins" / "onedrive_sync" / "state.sqlite"
    assert default_state_path() == str(expected)


def test_default_state_path_falls_back_to_the_home_directory(monkeypatch):
    monkeypatch.delenv("CALIBRE_CONFIG_DIRECTORY", raising=False)
    # A config module without config_dir makes the calibre import fail.
    monkeypatch.setitem(sys.modules, "calibre.utils", types.ModuleType("calibre.utils"))
    monkeypatch.setitem(
        sys.modules, "calibre.utils.config", types.ModuleType("calibre.utils.config")
    )

    expected = os.path.join(
        os.path.expanduser("~"), ".config", "calibre", "plugins", "onedrive_sync", "state.sqlite"
    )
    assert default_state_path() == expected


def test_scoped_state_paths_isolate_libraries_and_destinations(monkeypatch, tmp_path):
    monkeypatch.setenv("CALIBRE_CONFIG_DIRECTORY", str(tmp_path))
    first = default_state_path("library-a", "drive", "folder-a")
    second = default_state_path("library-b", "drive", "folder-a")
    other_folder = default_state_path("library-a", "drive", "folder-b")
    assert first == default_state_path("library-a", "drive", "folder-a")
    assert len({first, second, other_folder, default_state_path()}) == 4
    assert first.endswith(".sqlite")
    assert "library-a" not in first  # local paths/UUIDs are not exposed in filenames


def test_export_records_can_be_listed_for_change_detection(tmp_path):
    with StateStore(str(tmp_path / "state.sqlite")) as state:
        record = ExportRecord(1, "epub", "drive", "item", "book.epub", "tag", 4, 10.0)
        state.mark_exported(record)
        assert state.all_exports() == [record]


def test_a_transaction_rolls_back_related_records(tmp_path):
    with StateStore(str(tmp_path / "state.sqlite")) as state:
        with pytest.raises(RuntimeError):
            with state.transaction():
                state.link_book(BookLink(1, "drive", "item"))
                raise RuntimeError("cancel the writes")
        assert state.get_link(1) is None

        with state.transaction():
            state.link_book(BookLink(1, "drive", "item"))
        assert state.get_link(1).item_id == "item"


def test_book_links_round_trip(tmp_path):
    with StateStore(str(tmp_path / "state.sqlite")) as state:
        assert state.get_link(1) is None
        link = BookLink(
            book_id=1,
            drive_id="drive",
            item_id="item",
            name="Book.epub",
            web_url="https://onedrive.test/item",
            size=10,
            e_tag="etag",
        )
        state.link_book(link)
        assert state.get_link(1) == link
        assert state.get_link_by_item("drive", "item") == link
        assert state.get_link_by_item("other", "item") is None
        assert state.all_links() == [link]

        updated = BookLink(book_id=1, drive_id="drive2", item_id="item2", name="Book.pdf")
        state.link_book(updated)
        assert state.get_link(1) == updated
        assert state.all_links() == [updated]

        state.unlink_book(1)
        assert state.get_link(1) is None
        assert state.all_links() == []


def test_prune_links_forgets_links_to_deleted_files(tmp_path):
    with StateStore(str(tmp_path / "state.sqlite")) as state:
        state.link_book(BookLink(book_id=1, drive_id="drive", item_id="live", name="A.epub"))
        state.link_book(BookLink(book_id=2, drive_id="drive", item_id="gone", name="B.epub"))
        state.link_book(BookLink(book_id=3, drive_id="other", item_id="elsewhere", name="C.epub"))

        stale = state.prune_links("drive", {"live"})

        assert [link.book_id for link in stale] == [2]
        assert state.get_link(2) is None
        assert state.get_link(1) is not None
        # Another drive is none of our business.
        assert state.get_link(3) is not None
        assert [link.book_id for link in state.all_links()] == [1, 3]


def test_imported_link_by_book_and_remote_metadata(tmp_path):
    with StateStore(str(tmp_path / "state.sqlite")) as state:
        assert state.get_import_by_book(1) is None
        state.mark_imported("drive", "item", name="Book.epub", e_tag="v1", size=4, book_id=1)
        state.mark_imported("drive", "item2", name="Book.pdf", e_tag="v2", size=8, book_id=1)
        link = state.get_import_by_book(1)
        assert link is not None
        assert link.item_id == "item2"
        assert link.name == "Book.pdf"
        assert link.size == 8

        assert state.get_remote_metadata("drive", "missing", "etag") is None
        state.set_remote_metadata("drive", "item", "Title", "Author", e_tag="v1")
        assert state.get_remote_metadata("drive", "item", "v1") == ("Title", "Author")
        assert state.get_remote_metadata("drive", "item") == ("Title", "Author")
        # A newer eTag invalidates the cached metadata.
        assert state.get_remote_metadata("drive", "item", "v2") is None
        state.set_remote_metadata("drive", "item", "New", "Writer", e_tag="v2")
        assert state.get_remote_metadata("drive", "item", "v2") == ("New", "Writer")


def test_forget_drive_drops_every_record_and_delta_link(tmp_path):
    with StateStore(str(tmp_path / "state.sqlite")) as state:
        state.mark_imported("drive", "item", name="a.epub", book_id=1)
        state.link_book(BookLink(book_id=1, drive_id="drive", item_id="item", name="a.epub"))
        state.mark_exported(
            ExportRecord(book_id=1, fmt="epub", drive_id="drive", item_id="item", name="a.epub")
        )
        state.set_remote_metadata("drive", "item", "Title", "Author")
        state.set_delta_link("drive", "folder", "delta")
        state.mark_imported("other", "keep", name="keep.epub", book_id=2)

        state.forget_drive("drive")

        assert not state.is_imported("drive", "item")
        assert state.get_link(1) is None
        assert state.get_export(1, "epub") is None
        assert state.get_remote_metadata("drive", "item") is None
        assert state.get_delta_link("drive", "folder") == ""
        # Records for another drive are untouched.
        assert state.is_imported("other", "keep")


def test_a_partial_scope_keeps_the_legacy_state_filename(monkeypatch, tmp_path):
    monkeypatch.setenv("CALIBRE_CONFIG_DIRECTORY", str(tmp_path))
    assert Path(default_state_path("lib", "", "folder")).name == "state.sqlite"
    assert Path(default_state_path("lib", "drive", "")).name == "state.sqlite"


def test_a_state_file_without_a_parent_directory(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    with StateStore("plain.sqlite") as state:
        state.set_meta("key", "value")
        assert state.get_meta("key") == "value"
    assert (tmp_path / "plain.sqlite").exists()


def test_an_inner_failure_does_not_roll_back_the_outer_transaction(tmp_path):
    with StateStore(str(tmp_path / "state.sqlite")) as state:
        with pytest.raises(ValueError):
            with state.transaction():
                state.set_meta("outer", "1")
                with state.transaction():
                    state.set_meta("inner", "1")
                    raise ValueError("inner boom")
        # the outermost rollback still undid everything that was pending
        assert state.get_meta("outer") == ""
        assert state.get_meta("inner") == ""


def test_a_nested_transaction_commits_only_with_its_outermost(tmp_path):
    with StateStore(str(tmp_path / "state.sqlite")) as state:
        with pytest.raises(ValueError):
            with state.transaction():
                with state.transaction():
                    state.set_meta("nested", "1")
                raise ValueError("outer boom")
        # the inner exit did not commit: the outer rollback wiped it
        assert state.get_meta("nested") == ""


def test_remote_metadata_survives_an_untagged_file(tmp_path):
    with StateStore(str(tmp_path / "state.sqlite")) as state:
        state.set_remote_metadata("drive", "item", "Title", "Author")
        assert state.get_remote_metadata("drive", "item", e_tag="new-tag") == ("Title", "Author")
