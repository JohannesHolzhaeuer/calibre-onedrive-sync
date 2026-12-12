"""Tests for the progressive review dialog (headless Qt shims)."""

from __future__ import annotations

import types
from dataclasses import replace

from qt.core import QMessageBox, Qt, QTreeWidgetItem

from onedrive_sync.common.index import BookIndex, IndexEntry
from onedrive_sync.common.models import RemoteItem
from onedrive_sync.common.reconcile import (
    LocalBook,
    ReconcileEntry,
    ReconcilePlan,
    build_pending_plan,
    build_reconcile_plan,
)
from onedrive_sync.gui import review_dialog
from onedrive_sync.gui.review_dialog import ReviewDialog, _stable_key, _status_label


def remote(item_id, name, *, drive="drive", web_url=""):
    return RemoteItem(id=item_id, name=name, drive_id=drive, web_url=web_url)


def plan():
    locals_ = [
        LocalBook(book_id=1, title="Matched", authors="Author", formats=("epub",)),
        LocalBook(book_id=2, title="Upload", authors="Author", formats=("epub",)),
    ]
    remotes = [
        remote("m", "Author - Matched.epub", web_url="https://onedrive.test/m"),
        remote("extra", "Author - Matched copy.epub"),
        remote("d", "Unknown - Download.epub"),
    ]
    return build_reconcile_plan(locals_, remotes)


def test_dialog_lists_entries_and_defaults():
    dialog = ReviewDialog(plan())
    assert dialog.tree.topLevelItemCount() == len(dialog.plan.entries)
    selected = dialog.selected_entries()
    assert {entry.status for entry in selected} == {"upload", "download"}
    assert all(entry.default_selected for entry in selected)
    # A finished plan is immediately actionable.
    assert dialog.apply_button.isEnabled()


def test_dialog_select_all_includes_duplicates():
    dialog = ReviewDialog(plan())
    dialog._set_all(True)
    selected = dialog.selected_entries()
    assert {entry.status for entry in selected} == {"upload", "download", "duplicate"}
    dialog._set_all(False)
    assert dialog.selected_entries() == []
    assert dialog.apply_button.isEnabled()


def test_dialog_details_name_the_kept_file_and_the_rename_preview():
    dialog = ReviewDialog(plan())
    duplicate = next(entry for entry in dialog.plan.entries if entry.status == "duplicate")
    # The duplicate row names the file that stays, so it is clear which of the
    # two files is the copy that would be deleted.
    assert dialog._items[duplicate.key].text(4) == "Duplicate of Author - Matched.epub (kept)"

    # The engine attaches a rename preview to each download row; the window
    # shows what the row carries.
    download = next(entry for entry in dialog.plan.entries if entry.status == "download")
    previewed = replace(
        download,
        note="Will be renamed in OneDrive to Author - Download (ID).epub after import",
    )
    dialog.set_plan(
        replace(
            dialog.plan,
            entries=[
                previewed if entry.key == download.key else entry for entry in dialog.plan.entries
            ],
        )
    )
    assert dialog._items[previewed.key].text(4) == previewed.note


def test_dialog_does_not_check_matched_rows():
    dialog = ReviewDialog(plan())
    matched = next(entry for entry in dialog.plan.entries if entry.status == "matched")
    item = dialog._items[matched.key]
    assert not matched.selectable
    assert item.checkState(0) == Qt.CheckState.Unchecked


def test_empty_dialog_starts_in_scanning_state():
    dialog = ReviewDialog()
    assert dialog.tree.topLevelItemCount() == 0
    assert not dialog.apply_button.isEnabled()
    dialog.start_scanning()
    assert dialog.progress.isVisible()
    assert dialog.progress.range() == (0, 100)
    assert dialog.progress.value() == 0
    assert "Scanning OneDrive" in dialog.status.text()
    assert not dialog.apply_button.isEnabled()
    assert not dialog.select_all_button.isEnabled()


def test_set_progress_moves_the_bar_and_never_goes_back():
    dialog = ReviewDialog()
    dialog.start_scanning()
    dialog.set_progress(0.05, "Listing files in OneDrive…")
    assert dialog.progress.value() == 5
    assert dialog.status.text() == "Listing files in OneDrive…"

    dialog.set_progress(0.42, "Listing OneDrive… 3 folder(s), 5 file(s) found")
    assert dialog.progress.value() == 42
    assert "3 folder(s)" in dialog.status.text()

    # A later snapshot must not move the bar backwards.
    dialog.set_progress(0.1, "Listing files in OneDrive…")
    assert dialog.progress.value() == 42

    # Out-of-range and junk values are clamped instead of raising.
    dialog.set_progress(2.0)
    assert dialog.progress.value() == 100
    dialog.set_progress("nonsense")
    assert dialog.progress.value() == 100
    dialog.set_progress(-1.0)
    assert dialog.progress.value() == 100

    dialog.finish_scan(build_reconcile_plan([], []))
    assert not dialog.progress.isVisible()
    assert dialog.progress.value() == 100


def test_progress_message_wins_over_the_generic_phase_text():
    locals_ = [LocalBook(book_id=1, title="The Book", authors="Jane Doe", formats=("epub",))]
    dialog = ReviewDialog()
    dialog.start_scanning()
    dialog.set_progress(0.3, "Listing OneDrive… 7 folder(s), 12 file(s) found")
    dialog.set_plan(build_pending_plan(locals_), "listing")
    assert dialog.status.text() == "Listing OneDrive… 7 folder(s), 12 file(s) found"

    # Starting a fresh scan clears the stale message.
    dialog.start_scanning()
    dialog.set_plan(build_pending_plan(locals_), "library")
    assert "Found 1 book(s)" in dialog.status.text()


def test_listing_phase_fallback_text():
    dialog = ReviewDialog()
    dialog.start_scanning()
    dialog.set_plan(build_pending_plan([], [remote("a", "a.epub")]), "listing")
    assert "1 file(s) found so far" in dialog.status.text()


def test_rows_fill_in_while_scanning():
    locals_ = [
        LocalBook(book_id=1, title="The Book", authors="Jane Doe", formats=("epub",)),
        LocalBook(book_id=2, title="Fresh", authors="Jane Doe", formats=("epub",)),
    ]
    dialog = ReviewDialog()
    dialog.start_scanning()

    pending = build_pending_plan(locals_)
    dialog.set_plan(pending, "library")
    assert dialog.tree.topLevelItemCount() == 2
    assert "Found 2 book(s)" in dialog.status.text()
    assert dialog._items[pending.entries[0].key].text(1) == "Checking…"
    assert not dialog.apply_button.isEnabled()

    listed = build_reconcile_plan(locals_, [remote("d", "scan001.epub")])
    dialog.set_plan(listed, "onedrive")
    assert "Reading book metadata" in dialog.status.text()
    assert dialog.selected_entries() == listed.default_selection()
    assert not dialog.apply_button.isEnabled()

    matched = build_reconcile_plan(
        locals_,
        [remote("d", "scan001.epub")],
        metadata={"d": ("The Book", "Jane Doe")},
    )
    dialog.finish_scan(matched)
    assert not dialog.progress.isVisible()
    assert dialog.apply_button.isEnabled()
    assert {entry.status for entry in dialog.plan.entries} == {"matched", "upload"}


def test_finish_scan_without_actions_disables_apply():
    dialog = ReviewDialog()
    dialog.start_scanning()
    dialog.finish_scan(
        build_reconcile_plan(
            [LocalBook(book_id=1, title="Only Mobi", formats=("mobi",))],
            [],
        )
    )
    assert not dialog.apply_button.isEnabled()
    assert dialog.progress.isVisible() is False


def test_live_updates_keep_the_users_ticks():
    dialog = ReviewDialog(plan())
    upload = next(entry for entry in dialog.plan.entries if entry.status == "upload")
    download = next(entry for entry in dialog.plan.entries if entry.status == "download")
    dialog._items[download.key].setCheckState(0, Qt.CheckState.Unchecked)
    dialog._items[upload.key].setCheckState(0, Qt.CheckState.Unchecked)

    dialog.set_plan(plan(), "metadata")
    assert upload.key in dialog._items
    assert dialog._items[upload.key].checkState(0) == Qt.CheckState.Unchecked
    assert dialog._items[download.key].checkState(0) == Qt.CheckState.Unchecked

    # Unticking one row and ticking another survives as well.
    dialog._items[upload.key].setCheckState(0, Qt.CheckState.Checked)
    dialog.set_plan(plan(), "metadata")
    assert dialog._items[upload.key].checkState(0) == Qt.CheckState.Checked


def test_a_row_that_becomes_matched_leaves_the_selection():
    locals_ = [LocalBook(book_id=1, title="The Book", authors="Jane Doe", formats=("epub",))]
    remotes = [remote("scan", "scan001.epub")]
    dialog = ReviewDialog(build_reconcile_plan(locals_, remotes))
    download = next(entry for entry in dialog.plan.entries if entry.status == "download")
    assert download in dialog.selected_entries()

    dialog.set_plan(
        build_reconcile_plan(locals_, remotes, metadata={"scan": ("The Book", "Jane Doe")}),
        "metadata",
    )
    assert dialog.selected_entries() == []
    assert not dialog.apply_button.isEnabled()


def test_metadata_phase_reports_the_running_match_count():
    locals_ = [LocalBook(book_id=1, title="The Book", authors="Jane Doe", formats=("epub",))]
    remotes = [remote("a", "scan001.epub"), remote("b", "scan002.epub")]
    dialog = ReviewDialog()
    dialog.start_scanning()

    dialog.set_plan(build_reconcile_plan(locals_, remotes), "metadata")
    assert "Reading book metadata… 0 matched so far." in dialog.status.text()

    dialog.set_plan(
        build_reconcile_plan(locals_, remotes, metadata={"a": ("The Book", "Jane Doe")}),
        "metadata",
    )
    assert "1 matched so far." in dialog.status.text()


def test_cancelled_and_failed_states():
    dialog = ReviewDialog(plan())
    dialog.set_cancelled("OneDrive matching cancelled.")
    assert dialog.status.text() == "OneDrive matching cancelled."
    assert not dialog.progress.isVisible()

    dialog.set_failed("Could not compare the library with OneDrive: boom")
    assert "boom" in dialog.status.text()


def test_status_labels_and_stable_keys():
    assert _status_label("checking") == "Checking…"
    assert _status_label("matched") == "Already linked"
    assert _status_label("upload_update") == "Upload calibre changes"
    assert _status_label("remote_changed") == "Replace with OneDrive version"
    assert _status_label("conflict") == "Conflict – choose a version"
    assert _status_label("unknown") == "unknown"
    book = LocalBook(book_id=7, title="T")
    assert _stable_key(plan().entries[0]).startswith(("book:", "remote:"))
    assert (
        _stable_key(build_reconcile_plan([], [remote("x", "x.epub")]).entries[0])
        == "remote:drive:x"
    )
    assert _stable_key(build_pending_plan([book]).entries[0]) == "book:7"
    # A row with neither side keeps its generated key.
    assert _stable_key(ReconcileEntry(key="raw", status="matched")) == "raw"


# -- bulk actions and the index banner ---------------------------------------


def indexed_plan():
    locals_ = [LocalBook(book_id=1, title="The Book", authors="Jane Doe", formats=("epub",))]
    remotes = [remote("m", "whatever.epub")]
    index = BookIndex(
        books=[IndexEntry(book_id=1, name="whatever.epub", item_id="m", drive_id="drive")]
    )
    return build_reconcile_plan(locals_, remotes, index=index)


def test_bulk_buttons_request_their_action():
    for attribute, expected in (
        ("upload_all_button", "upload_all"),
        ("download_all_button", "download_all"),
        ("apply_button", "apply"),
    ):
        dialog = ReviewDialog(plan())
        getattr(dialog, attribute).click()
        assert dialog.action() == expected


def test_enter_applies_the_selection():
    dialog = ReviewDialog(plan())
    dialog.accept()
    assert dialog.action() == "apply"


def test_clear_backup_asks_before_deleting(monkeypatch):
    dialog = ReviewDialog(plan())
    monkeypatch.setattr(
        review_dialog.QMessageBox,
        "question",
        lambda *_args, **_kwargs: QMessageBox.StandardButton.No,
    )
    dialog.clear_backup_button.click()
    assert dialog.action() == ""

    monkeypatch.setattr(
        review_dialog.QMessageBox,
        "question",
        lambda *_args, **_kwargs: QMessageBox.StandardButton.Yes,
    )
    dialog.clear_backup_button.click()
    assert dialog.action() == "clear_backup"


def test_bulk_buttons_wait_for_the_scan_to_finish():
    dialog = ReviewDialog(plan())
    assert dialog.upload_all_button.isEnabled()
    assert dialog.clear_backup_button.isEnabled()

    dialog.start_scanning()
    assert not dialog.upload_all_button.isEnabled()
    assert not dialog.download_all_button.isEnabled()
    assert not dialog.clear_backup_button.isEnabled()

    dialog.finish_scan(plan())
    assert dialog.upload_all_button.isEnabled()
    assert dialog.download_all_button.isEnabled()
    assert dialog.clear_backup_button.isEnabled()


def test_index_banner_explains_the_matching():
    indexed = ReviewDialog(indexed_plan())
    assert "maps 1 book(s)" in indexed.index_status.text()

    bare = ReviewDialog(plan())
    assert "No calibre index" in bare.index_status.text()
    assert "Upload all" in bare.index_status.text()

    assert ReviewDialog().index_status.text() == ""


def test_index_banner_waits_for_listing_before_deciding_it_is_missing():
    dialog = ReviewDialog()
    dialog.start_scanning()
    pending = build_pending_plan(
        [LocalBook(book_id=1, title="The Book", authors="Jane Doe", formats=("epub",))],
        [remote("m", "whatever.epub")],
    )

    dialog.set_plan(pending, "listing")
    assert "Checking for a calibre index" in dialog.index_status.text()
    assert "No calibre index" not in dialog.index_status.text()

    dialog.finish_scan(indexed_plan())
    assert "maps 1 book(s)" in dialog.index_status.text()


# -- bulk actions run inside the open window ---------------------------------


def collect_requests(dialog):
    """Record every ``bulk_requested`` emission (the shim signal is real)."""
    requests: list[str] = []
    dialog.bulk_requested.connect(requests.append)
    return requests


def test_bulk_button_requests_without_closing_the_window():
    dialog = ReviewDialog(plan())
    requests = collect_requests(dialog)

    dialog.download_all_button.click()
    assert requests == ["download_all"]
    assert dialog.action() == "download_all"
    # The window must stay open: a bulk job takes minutes and hides nothing.
    assert not getattr(dialog, "_accepted", False)
    assert not dialog._busy()


def test_a_second_click_is_ignored_while_a_task_runs():
    dialog = ReviewDialog(plan())
    requests = collect_requests(dialog)

    dialog.upload_all_button.click()
    assert requests == ["upload_all"]

    dialog.start_task("upload_all")
    dialog.upload_all_button.click()
    dialog.download_all_button.click()
    # Nothing new is requested and the running action is not replaced.
    assert requests == ["upload_all"]
    assert dialog.action() == "upload_all"


def test_clicks_are_ignored_while_the_scan_runs():
    dialog = ReviewDialog(plan())
    requests = collect_requests(dialog)

    dialog.start_scanning()
    dialog.download_all_button.click()
    assert requests == []
    assert dialog.action() == ""


def test_start_task_disables_the_actions_and_shows_the_speed_status():
    dialog = ReviewDialog(plan())
    assert dialog.apply_button.isEnabled()

    dialog.start_task("upload_all")
    assert dialog._task == "upload_all"
    assert dialog.progress.range() == (0, 100)
    assert dialog.progress.value() == 0
    assert dialog.progress.isVisible()

    status = dialog.status.text()
    assert "Uploading every book to OneDrive" in status
    assert "measuring speed" in status

    assert not dialog.apply_button.isEnabled()
    assert not dialog.upload_all_button.isEnabled()
    assert not dialog.download_all_button.isEnabled()
    assert not dialog.clear_backup_button.isEnabled()


def test_finish_task_restores_the_idle_window():
    dialog = ReviewDialog(plan())
    dialog.start_task("download_all")
    dialog.set_progress(0.5, "Downloading 3/10: The Book")

    dialog.finish_task("Downloaded 3 book(s).")
    assert dialog.status.text() == "Downloaded 3 book(s)."
    assert not dialog.progress.isVisible()
    assert dialog.progress.value() == 100
    assert dialog._task == ""
    assert dialog._progress_message == ""
    assert not dialog._busy()

    assert dialog.apply_button.isEnabled()
    assert dialog.upload_all_button.isEnabled()
    assert dialog.download_all_button.isEnabled()
    assert dialog.clear_backup_button.isEnabled()


def test_set_progress_updates_the_status_while_a_task_runs():
    dialog = ReviewDialog(plan())
    dialog.start_task("upload_all")

    line = "Uploading 2/8: The Book · 4.5 MB/s · 8 min 12 s left"
    dialog.set_progress(0.25, line)
    assert dialog.status.text() == line
    assert dialog.progress.value() == 25


def test_set_progress_leaves_an_idle_status_alone():
    dialog = ReviewDialog(plan())
    before = dialog.status.text()

    line = "Uploading 2/8: The Book · 4.5 MB/s"
    dialog.set_progress(0.25, line)
    assert dialog.status.text() == before
    # The message is remembered for the next plan snapshot, not shown.
    assert dialog._progress_message == line
    assert dialog.progress.value() == 25


def row_entry(book_id=1, title="The Book", status="matched", transfer="1.2 MB/s · 4.2 s"):
    return ReconcileEntry(
        key=f"book:{book_id}",
        status=status,
        local=LocalBook(book_id=book_id, title=title, authors="Author", formats=("epub",)),
        remote=RemoteItem(id="r", name="Author - The Book.epub", drive_id="drive"),
        transfer=transfer,
    )


def test_the_list_has_a_transfer_column():
    dialog = ReviewDialog()
    assert dialog.tree._headers[-2:] == ["Transfer", "Choice"]


def test_a_row_shows_its_own_speed_and_time():
    """One book's report belongs in the row, the aggregate one in the status line."""
    dialog = ReviewDialog(ReconcilePlan(entries=[row_entry()]))

    item = dialog._items["book:1"]
    assert item.text(5) == "1.2 MB/s · 4.2 s"
    assert item.text(1) == "Already linked"


def test_a_row_that_never_transferred_leaves_the_column_empty():
    dialog = ReviewDialog(ReconcilePlan(entries=[row_entry(status="upload", transfer="")]))

    assert dialog._items["book:1"].text(5) == ""


def test_a_deleted_row_says_deleted():
    dialog = ReviewDialog(ReconcilePlan(entries=[row_entry(status="deleted", transfer="")]))

    item = dialog._items["book:1"]
    assert item.text(1) == "Deleted from OneDrive"
    # The row is history: it is not offered to a pass any more.
    assert item.flags() == Qt.ItemFlag.ItemIsEnabled


def test_a_transfer_snapshot_keeps_the_live_progress_line():
    """A row update during a transfer must not overwrite the speed line."""
    dialog = ReviewDialog(plan())
    dialog.start_task("upload_all")
    line = "Uploading 2/8: The Book · 4.5 MB/s · 8 min 12 s left"
    dialog.set_progress(0.25, line)

    dialog.set_plan(plan(), phase="transfer")

    assert dialog.status.text() == line


def test_a_transfer_snapshot_without_a_line_counts_the_finished_rows():
    dialog = ReviewDialog(plan())
    dialog.start_task("upload_all")
    dialog._progress_message = ""

    dialog.set_plan(plan(), phase="transfer")

    assert dialog.status.text().startswith("Transferring…")


def test_add_entry_without_a_position_appends_the_row():
    entry = row_entry(status="upload")
    dialog = ReviewDialog()

    dialog._add_entry(entry)

    assert dialog.tree.topLevelItemCount() == 1
    assert dialog.tree.topLevelItem(0) is dialog._items[entry.key]


def test_conflicts_need_an_explicit_direction():
    entry = row_entry(status="conflict")
    dialog = ReviewDialog(ReconcilePlan(entries=[entry]))
    item = dialog._items[entry.key]
    item.setCheckState(0, Qt.CheckState.Checked)

    assert dialog.selected_entries() == []
    choice = dialog._resolutions[entry.key]
    choice.setCurrentIndex(1)
    assert dialog.selected_entries()[0].status == "upload_update"
    choice.setCurrentIndex(2)
    assert dialog.selected_entries()[0].status == "remote_changed"


def test_search_and_status_filter_hide_rows_without_losing_selection():
    first = row_entry(status="upload")
    second = ReconcileEntry(
        key="book:2",
        status="duplicate",
        local=LocalBook(book_id=2, title="Other", formats=("epub",)),
        remote=RemoteItem(id="r2", name="Other.epub", drive_id="drive"),
    )
    dialog = ReviewDialog(ReconcilePlan(entries=[first, second]))
    first_item = dialog._items[first.key]
    first_item.setCheckState(0, Qt.CheckState.Checked)

    dialog.search.setText("other")
    assert first_item.isHidden()
    assert first_item.checkState(0) == Qt.CheckState.Checked
    dialog.search.setText("")
    dialog.status_filter.setCurrentIndex(dialog.status_filter.findData("duplicate"))
    assert first_item.isHidden()
    assert not dialog._items[second.key].isHidden()


def test_retry_failed_selects_only_failed_rows_and_error_report_is_exportable(
    monkeypatch, tmp_path
):
    first = row_entry(status="upload")
    second = ReconcileEntry(
        key="book:2",
        status="upload",
        local=LocalBook(book_id=2, title="Other", formats=("epub",)),
    )
    requests = []
    dialog = ReviewDialog(ReconcilePlan(entries=[first, second]))
    dialog.bulk_requested.connect(requests.append)
    dialog.set_failures([second.key], "One failed", ["boom"])

    dialog.retry_failed_button.click()
    assert requests == ["apply"]
    assert dialog._items[first.key].checkState(0) == Qt.CheckState.Unchecked
    assert dialog._items[second.key].checkState(0) == Qt.CheckState.Checked

    dialog.set_failures([], "One failed", ["full traceback"])
    path = tmp_path / "report.txt"
    monkeypatch.setattr(
        "onedrive_sync.gui.review_dialog.QFileDialog.getSaveFileName",
        lambda *_args: (str(path), "Text files (*.txt)"),
    )
    dialog._save_error_report()
    assert "full traceback" in path.read_text(encoding="utf-8")


def test_a_transfer_snapshot_keeps_the_users_ticks():
    dialog = ReviewDialog(plan())
    dialog._set_all(False)
    updated = [
        replace(entry, status="matched", transfer="1 MB/s") if entry.status == "download" else entry
        for entry in dialog.plan.entries
    ]

    dialog.set_plan(ReconcilePlan(entries=updated), phase="transfer")

    # The uploaded row lost its checkbox, and the rows that remain are still
    # unticked: a live update never silently re-checks the user's list.
    remaining = [entry for entry in dialog.plan.entries if entry.selectable]
    assert remaining
    states = [dialog._items[entry.key].checkState(0) for entry in remaining]
    assert all(state == Qt.CheckState.Unchecked for state in states)


# -- filter and incremental update edge cases ---------------------------------


def test_apply_filter_tolerates_a_missing_tree_and_missing_rows():
    entries = plan().entries
    # The search box can report a change while the tree is still being built.
    stub = types.SimpleNamespace(plan=ReconcilePlan(entries=list(entries)), _items={})
    review_dialog.ReviewDialog._apply_filter(stub)

    # A plan entry whose row has not been created yet is skipped, not raised on.
    dialog = ReviewDialog(plan())
    dialog.search.setText("matched")
    del dialog._items[entries[0].key]
    dialog._apply_filter()
    assert dialog.tree.topLevelItemCount() == len(entries)


def test_set_plan_moves_an_existing_row_instead_of_rebuilding_it():
    conflict = ReconcileEntry(
        key="book:1",
        status="conflict",
        local=LocalBook(book_id=1, title="The Book", authors="Author", formats=("epub",)),
        remote=RemoteItem(id="r", name="The Book.epub", drive_id="drive"),
    )
    other = row_entry(book_id=2, status="upload")
    dialog = ReviewDialog(ReconcilePlan(entries=[conflict, other]))
    item = dialog._items[conflict.key]
    item.setCheckState(0, Qt.CheckState.Checked)
    choice = dialog._resolutions[conflict.key]
    choice.setCurrentIndex(2)

    # The same keys in a new order: the widgets move instead of being recreated.
    dialog.set_plan(
        ReconcilePlan(entries=[other, replace(conflict, transfer="2 MB/s")]),
        "transfer",
    )

    assert dialog.tree.topLevelItem(0) is dialog._items[other.key]
    assert dialog.tree.topLevelItem(1) is item
    assert dialog._items[conflict.key] is item
    assert dialog.tree.itemWidget(item, 6) is choice
    assert choice.currentIndex() == 2
    assert item.checkState(0) == Qt.CheckState.Checked
    assert item.text(5) == "2 MB/s"


def test_retry_failed_is_a_no_op_while_busy_or_without_failures():
    dialog = ReviewDialog(plan())
    requests = collect_requests(dialog)
    upload = next(entry for entry in dialog.plan.entries if entry.status == "upload")
    dialog._items[upload.key].setCheckState(0, Qt.CheckState.Unchecked)
    dialog.set_failures([upload.key], "One failed", ["boom"])

    dialog.start_scanning()
    dialog._retry_failed()
    assert requests == []
    assert dialog._items[upload.key].checkState(0) == Qt.CheckState.Unchecked

    dialog.finish_scan(plan())
    dialog.set_failures([], "", [])
    dialog._retry_failed()
    assert requests == []


def test_retry_failed_skips_rows_that_cannot_be_selected():
    matched = row_entry(book_id=1, status="matched")
    upload = row_entry(book_id=2, status="upload")
    dialog = ReviewDialog(ReconcilePlan(entries=[matched, upload]))
    requests = collect_requests(dialog)
    dialog._items[upload.key].setCheckState(0, Qt.CheckState.Unchecked)

    # The only failed row has no checkbox, so nothing can be retried.
    dialog.set_failures([matched.key], "One failed", ["boom"])
    assert dialog.retry_failed_button.isEnabled()
    dialog.retry_failed_button.click()

    assert requests == []
    assert dialog._failed_keys == {matched.key}
    assert dialog._items[upload.key].checkState(0) == Qt.CheckState.Unchecked


def test_save_error_report_accepts_a_bare_path_result(monkeypatch, tmp_path):
    dialog = ReviewDialog(plan())
    dialog.set_failures([], "One failed", ["detail"])
    path = tmp_path / "report.txt"
    # Some Qt bindings return only the file name instead of a (name, filter) tuple.
    monkeypatch.setattr(
        review_dialog.QFileDialog,
        "getSaveFileName",
        lambda *_args, **_kwargs: str(path),
    )

    dialog._save_error_report()

    assert "detail" in path.read_text(encoding="utf-8")
    assert dialog.status.text() == f"Error report saved to {path}"


def test_save_error_report_warns_when_the_file_cannot_be_written(monkeypatch, tmp_path):
    dialog = ReviewDialog(plan())
    dialog.set_failures([], "One failed", ["detail"])
    warnings = []
    monkeypatch.setattr(
        review_dialog.QFileDialog,
        "getSaveFileName",
        lambda *_args, **_kwargs: (str(tmp_path / "missing" / "report.txt"), ""),
    )

    def fail(*_args, **_kwargs):
        raise OSError("denied")

    monkeypatch.setattr(review_dialog, "write_error_report", fail)
    monkeypatch.setattr(
        review_dialog.QMessageBox,
        "warning",
        lambda *args, **_kwargs: warnings.append(args),
    )

    dialog._save_error_report()

    assert len(warnings) == 1
    assert "denied" in warnings[0][2]
    assert "Error report saved" not in dialog.status.text()


def test_save_error_report_is_cancelled_with_or_without_diagnostics(monkeypatch, tmp_path):
    dialog = ReviewDialog(plan())
    before = dialog.status.text()
    dialog.set_failures([], "One failed", ["detail"])
    monkeypatch.setattr(
        review_dialog.QFileDialog,
        "getSaveFileName",
        lambda *_args, **_kwargs: ("", ""),
    )
    written = []
    monkeypatch.setattr(review_dialog, "write_error_report", lambda *args: written.append(args))

    dialog._save_error_report()
    assert written == []
    assert dialog.status.text() == before

    # Without diagnostics the window does not even ask for a file name.
    asked = []
    dialog.set_failures([], "", [])
    monkeypatch.setattr(
        review_dialog.QFileDialog,
        "getSaveFileName",
        lambda *_args, **_kwargs: asked.append(1) or ("", ""),
    )
    dialog._save_error_report()
    assert asked == []


# -- tolerant state handling ---------------------------------------------------


def test_set_plan_tolerates_rows_that_are_not_in_the_tree():
    """A rebuilt window may know a row before the tree does (or after it lost one)."""
    dialog = ReviewDialog(plan())
    upload = next(entry for entry in dialog.plan.entries if entry.status == "upload")
    ghost = QTreeWidgetItem(["Ghost"])
    dialog._items["ghost"] = ghost
    dialog._items[upload.key] = QTreeWidgetItem(["Replaced"])

    dialog.set_plan(plan(), "metadata")

    # The never-attached row is forgotten without touching the tree.
    assert "ghost" not in dialog._items
    # The row whose item is missing from the tree stays where it is.
    assert dialog.tree.topLevelItemCount() == len(dialog.plan.entries)
    assert dialog.tree.indexOfTopLevelItem(ghost) == -1


def test_selected_entries_skip_a_row_that_was_never_created():
    dialog = ReviewDialog(plan())
    upload = next(entry for entry in dialog.plan.entries if entry.status == "upload")
    download = next(entry for entry in dialog.plan.entries if entry.status == "download")
    dialog._items[download.key].setCheckState(0, Qt.CheckState.Unchecked)
    dialog._items[upload.key].setCheckState(0, Qt.CheckState.Checked)
    dialog.plan.entries.append(row_entry(book_id=9, status="checking"))

    selected = dialog.selected_entries()

    assert [entry.key for entry in selected] == [upload.key]


def test_a_conflict_row_without_a_choice_widget_is_skipped():
    entry = row_entry(status="conflict")
    dialog = ReviewDialog(ReconcilePlan(entries=[entry]))
    dialog._items[entry.key].setCheckState(0, Qt.CheckState.Checked)
    dialog._resolutions.pop(entry.key)

    assert dialog.selected_entries() == []


def test_the_context_labels_fall_back_to_neutral_names():
    dialog = ReviewDialog()
    dialog.set_context(library="", account="", folder="")
    text = dialog.context.text()

    assert "Calibre library" in text
    assert "Microsoft account" in text
    assert "Not selected" in text

    dialog.set_context(library="My Books", account="me@example.com", folder="/Books")
    text = dialog.context.text()
    assert "My Books" in text
    assert "me@example.com" in text
    assert "/Books" in text


def test_a_search_change_with_a_falsy_payload_clears_the_filter():
    dialog = ReviewDialog(plan())
    dialog.search.setText("matched")
    assert dialog._filter_text == "matched"

    dialog._on_search_changed(None)
    assert dialog._filter_text == ""


def test_the_status_filter_falls_back_to_all_actions():
    dialog = ReviewDialog(plan())
    dialog.status_filter.setCurrentIndex(dialog.status_filter.findData("duplicate"))
    assert dialog._filter_status == "duplicate"

    # Back to "All actions": its payload is the empty string.
    dialog.status_filter.setCurrentIndex(0)
    assert dialog._filter_status == ""


def test_start_scanning_uses_a_custom_message_when_given():
    dialog = ReviewDialog()
    dialog.start_scanning("Matching 12 books…")
    assert dialog.status.text() == "Matching 12 books…"


def test_a_transfer_snapshot_without_a_saved_line_falls_back_to_the_phase():
    dialog = ReviewDialog(plan())
    dialog.start_task("upload_all")
    dialog._progress_message = ""

    dialog.set_plan(plan(), "transfer")

    assert "Transferring" in dialog.status.text()
