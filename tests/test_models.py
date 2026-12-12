"""Behaviour of the small shared data objects."""

from __future__ import annotations

from onedrive_sync.common.models import BookLink, FolderRef, RemoteItem


def test_folder_ref_display_falls_back_to_the_item_id():
    ref = FolderRef(drive_id="d", item_id="folder", name="", path="")
    assert ref.display() == "folder"


def test_folder_ref_display_falls_back_to_an_empty_string():
    ref = FolderRef(drive_id="d", item_id="", name="", path="")
    assert ref.display() == ""


def test_book_link_without_item_id_never_matches():
    remote = RemoteItem(id="item", name="book.epub", drive_id="d")
    assert BookLink(book_id=1, drive_id="d", item_id="").matches(remote) is False


def test_book_link_with_item_id_matches_only_that_item():
    remote = RemoteItem(id="item", name="book.epub", drive_id="d")
    link = BookLink(book_id=1, drive_id="d", item_id="item")
    assert link.matches(remote) is True
    assert link.matches(RemoteItem(id="other", name="book.epub", drive_id="d")) is False


def test_folder_ref_display_prefers_the_name_over_the_item_id():
    ref = FolderRef(drive_id="d", item_id="", name="Books", path="")
    assert ref.display() == "Books"
