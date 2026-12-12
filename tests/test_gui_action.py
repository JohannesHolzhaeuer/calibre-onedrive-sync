"""Tests for the toolbar interface action."""

from __future__ import annotations

import threading
import types

import pytest
from qt.core import QDialog, QMessageBox

from onedrive_sync.common.config import Settings
from onedrive_sync.common.errors import CancelledError, GraphError
from onedrive_sync.common.models import BookLink, FolderRef, RemoteItem, SyncResult
from onedrive_sync.common.reconcile import (
    LocalBook,
    ReconcileEntry,
    ReconcilePlan,
    build_pending_plan,
    build_reconcile_plan,
)
from onedrive_sync.gui import action as action_mod
from onedrive_sync.gui.action import OneDriveSyncInterfaceAction
from onedrive_sync.gui.review_dialog import ReviewDialog


class FakeState:
    def __init__(self) -> None:
        self.closed = 0
        self.links = []
        self.meta = {}

    def close(self):
        self.closed += 1

    def get_meta(self, key, default=""):
        return self.meta.get(key, default)

    def set_meta(self, key, value):
        self.meta[key] = value

    def link_book(self, link):
        self.links.append(link)


class FakeLibrary:
    def __init__(self) -> None:
        self.identifiers = []
        self.cleared = 0

    def set_identifier(self, book_id, key, value):
        self.identifiers.append((book_id, key, value))

    def clear_identifier(self, key):
        self.cleared += 1
        self.identifiers = [item for item in self.identifiers if item[1] != key]
        return 1


def killed_job(result=None):
    """A job calibre killed: failed without an exception, callback not called."""
    return types.SimpleNamespace(
        killed=True,
        abort=threading.Event(),
        failed=True,
        exception=None,
        result=result,
        duration=None,
        worker_active=False,
    )


class FakeStatusBar:
    def __init__(self) -> None:
        self.messages = []
        self.fail = False

    def show_message(self, message, _timeout):
        if self.fail:
            raise RuntimeError("no status")
        self.messages.append(message)


class FakeJobManager:
    def __init__(self) -> None:
        self.jobs = []

    def run_threaded_job(self, job):
        self.jobs.append(job)


class FakeGui:
    def __init__(self) -> None:
        self.job_manager = FakeJobManager()
        self.status_bar = FakeStatusBar()
        self.current_db = types.SimpleNamespace(
            new_api=types.SimpleNamespace(), library_path="C:/Books"
        )


def sample_plan():
    locals_ = [
        LocalBook(book_id=1, title="Matched", authors="Author", formats=("epub",)),
        LocalBook(book_id=2, title="Upload", authors="Author", formats=("epub",)),
    ]
    remotes = [
        RemoteItem(
            id="m",
            name="Author - Matched.epub",
            drive_id="drive",
            web_url="https://onedrive.test/m",
        ),
        RemoteItem(id="extra", name="Author - Matched copy.epub", drive_id="drive"),
        RemoteItem(id="d", name="Unknown - Download.epub", drive_id="drive"),
    ]
    return build_reconcile_plan(locals_, remotes)


def make_action(monkeypatch):
    monkeypatch.setattr(action_mod, "get_icons", lambda *_args: "icon", raising=False)
    action = OneDriveSyncInterfaceAction(FakeGui())
    action.genesis()
    return action


def test_genesis_builds_icon_without_menu(monkeypatch):
    action = make_action(monkeypatch)
    assert action.qaction.icon == "icon"
    assert action.qaction.menu() is None
    assert action.sync_now in action.qaction.triggered._slots


def test_toolbar_click_triggers_sync(monkeypatch):
    called = []
    monkeypatch.setattr(
        OneDriveSyncInterfaceAction,
        "sync_now",
        lambda _self, *args: called.append(args),
    )
    action = make_action(monkeypatch)
    action.qaction.triggered.emit(False)
    assert called == [(False,)]


def test_shutting_down_closes_state(monkeypatch):
    action = make_action(monkeypatch)
    action._state = FakeState()
    action.shutting_down()
    assert action._state is None


def test_sync_now_ignores_while_job_runs(monkeypatch):
    action = make_action(monkeypatch)
    action._job = object()
    called = []
    monkeypatch.setattr(action, "open_config", lambda: called.append(1) or True)
    action.sync_now()
    assert called == []


def test_manual_sync_not_configured_opens_config(monkeypatch):
    action = make_action(monkeypatch)
    monkeypatch.setattr(action_mod, "load_settings", lambda: Settings())
    monkeypatch.setattr(action_mod, "is_configured", lambda _settings: False)
    monkeypatch.setattr(action, "open_config", lambda: False)
    action.sync_now()
    assert action._job is None


def test_sync_now_start_failure_warns(monkeypatch):
    action = make_action(monkeypatch)
    settings = Settings(client_id="c", drive_id="d", folder_id="f")
    monkeypatch.setattr(action_mod, "load_settings", lambda: settings)
    monkeypatch.setattr(action_mod, "is_configured", lambda _settings: True)
    monkeypatch.setattr(action_mod, "get_refresh_token", lambda: "refresh")

    def fail(_gui):
        raise RuntimeError("db closed")

    monkeypatch.setattr(action_mod, "CalibreLibrary", fail)
    warnings = []
    monkeypatch.setattr(action_mod.QMessageBox, "warning", lambda *args: warnings.append(args))
    action.sync_now("scheduled")
    assert action._job is None
    assert warnings
    assert "db closed" in warnings[0][2]


def test_on_job_done_failed(monkeypatch):
    action = make_action(monkeypatch)
    job = types.SimpleNamespace(failed=True, exception=RuntimeError("network"))
    warnings = []
    monkeypatch.setattr(action_mod.QMessageBox, "warning", lambda *args: warnings.append(args))
    action._on_job_done(job)
    assert "network" in warnings[0][2]


def test_on_job_done_success_and_errors(monkeypatch):
    action = make_action(monkeypatch)
    infos = []
    warnings = []
    monkeypatch.setattr(action_mod.QMessageBox, "information", lambda *args: infos.append(args))
    monkeypatch.setattr(action_mod.QMessageBox, "warning", lambda *args: warnings.append(args))

    result = SyncResult(imported=1)
    action._on_job_done(types.SimpleNamespace(failed=False, result=result))
    assert infos
    assert action.gui.status_bar.messages[-1] == result.summary()

    result = SyncResult(failed=12, errors=[f"error {index}" for index in range(12)])
    action._on_job_done(types.SimpleNamespace(failed=False, result=result))
    assert warnings
    assert "…" in warnings[-1][2]

    action._on_job_done(types.SimpleNamespace(failed=False, result=None))
    action._on_job_done(None)


def test_on_job_done_cancelled(monkeypatch):
    action = make_action(monkeypatch)
    infos = []
    warnings = []
    monkeypatch.setattr(action_mod.QMessageBox, "information", lambda *args: infos.append(args))
    monkeypatch.setattr(action_mod.QMessageBox, "warning", lambda *args: warnings.append(args))
    result = SyncResult(imported=1, cancelled=True)
    action._on_job_done(types.SimpleNamespace(failed=False, result=result))
    assert infos
    assert warnings == []
    assert "Cancelled." in action.gui.status_bar.messages[-1]


def test_on_scan_done_cancelled(monkeypatch):
    action = review_action(monkeypatch)
    warnings = []
    monkeypatch.setattr(action_mod.QMessageBox, "warning", lambda *args: warnings.append(args))
    action._on_scan_done(types.SimpleNamespace(failed=True, exception=CancelledError("Cancelled.")))
    assert warnings == []
    assert action._state is None
    assert action.gui.status_bar.messages[-1] == "OneDrive matching cancelled."


def test_open_config_returns_the_dialog_result(monkeypatch):
    action = make_action(monkeypatch)
    monkeypatch.setattr(action_mod, "open_config_dialog", lambda _parent: True)
    assert action.open_config()
    monkeypatch.setattr(action_mod, "open_config_dialog", lambda _parent: False)
    assert not action.open_config()


def test_close_state_and_status_errors(monkeypatch):
    action = make_action(monkeypatch)

    class BrokenState:
        def close(self):
            raise RuntimeError("closed")

    action._state = BrokenState()
    action._close_state()
    assert action._state is None

    action.gui.status_bar.fail = True
    action._show_status("hello")


# -- review flow -------------------------------------------------------------


def test_toolbar_click_opens_review(monkeypatch):
    action = make_action(monkeypatch)
    called = []
    monkeypatch.setattr(action, "review_now", lambda: called.append(1))
    action.sync_now()
    assert called == [1]


class FakeScanEngine:
    """Stands in for ``SyncEngine.scan`` and emits live plan snapshots."""

    def __init__(self, plan=None, *, error=None, has_index=True) -> None:
        self.plan = plan
        self.error = error
        self.has_index = has_index
        self.graph = None
        self.settings = types.SimpleNamespace(folder_path="", folder_id="f", folder_name="")
        self.on_progress = None
        self.on_plan = None
        self.should_abort = None
        self.phases = []

    def index_available(self):
        return self.has_index

    def scan(self):
        if self.should_abort is not None and self.should_abort():
            raise CancelledError("Cancelled.")
        if self.error is not None:
            raise self.error
        if self.on_plan is not None and self.plan is not None:
            self.on_plan(build_pending_plan(self.plan.local_books), "library")
            self.phases.append("library")
            self.on_plan(self.plan, "onedrive")
            self.phases.append("onedrive")
            if self.should_abort is not None and self.should_abort():
                raise CancelledError("Cancelled.")
        return self.plan


def review_action(monkeypatch, engine=None):
    """Action with a fake engine; the review dialog stays the real one."""
    action = make_action(monkeypatch)
    action._state = FakeState()
    action._library = FakeLibrary()
    action._engine = engine or FakeScanEngine(sample_plan())
    action._adder = "adder"
    action._linker = "linker"
    settings = Settings(client_id="c", drive_id="d", folder_id="f")
    monkeypatch.setattr(action, "_settings_for", lambda: settings)
    monkeypatch.setattr(action, "_prepare_engine", lambda _settings: True)
    monkeypatch.setattr(action, "_pick_folder", lambda _settings: FolderRef("d", "f", "Folder"))
    monkeypatch.setattr(action_mod, "save_settings", lambda _settings: None)
    return action


def run_scan(action) -> None:
    """Run the enqueued scan job, as calibre's job server would."""
    action.gui.job_manager.jobs[-1].start_work()


def run_index_check(action) -> None:
    """Run the enqueued index check, as calibre's job server would."""
    action.gui.job_manager.jobs[-1].start_work()


def click_through(action, monkeypatch, *, accept=False, while_open=None, choice="apply"):
    """Simulate the review window: run ``while_open(dialog)``, then close it.

    The window is non-modal, so ``show`` is where the event loop would deliver
    the index-check callback; closing it goes through ``accept``/``reject``.
    ``choice`` mirrors the button the user clicked; ``"apply"`` is also what
    pressing Enter does.
    """
    captured = {}

    def fake_show(self):
        captured["dialog"] = self
        run_index_check(action)
        if while_open is not None:
            while_open(self)
        if accept:
            self._request(choice)
            self.accept()
        else:
            self.reject()

    monkeypatch.setattr(action_mod.ReviewDialog, "show", fake_show)
    action.review_now()
    return captured["dialog"]


def test_review_window_opens_empty_and_fills_in(monkeypatch):
    action = review_action(monkeypatch)
    engine = action._engine
    seen = {}

    def while_open(dialog):
        seen["rows_at_open"] = dialog.tree.topLevelItemCount()
        seen["scanning"] = dialog._scanning
        seen["job_running"] = action._job is not None
        run_scan(action)
        seen["rows_after"] = dialog.tree.topLevelItemCount()
        seen["apply_after"] = dialog.apply_button.isEnabled()

    dialog = click_through(action, monkeypatch, while_open=while_open)
    assert seen == {
        "rows_at_open": 0,
        "scanning": True,
        "job_running": True,
        "rows_after": len(sample_plan().entries),
        "apply_after": True,
    }
    assert engine.phases == ["library", "onedrive"]
    assert dialog.plan is action._scan_plan
    assert action._state is None


def test_review_window_apply_starts_the_apply_job(monkeypatch):
    action = review_action(monkeypatch)
    started = []

    def fake_apply(
        manager,
        engine,
        plan,
        entries,
        adder,
        linker,
        callback,
        *,
        description=None,
        on_plan=None,
        on_progress=None,
    ):
        started.append((engine, plan, entries, adder, linker, on_progress))
        return "apply"

    monkeypatch.setattr(action_mod, "start_apply_job", fake_apply)
    dialog = click_through(
        action, monkeypatch, accept=True, while_open=lambda _dialog: run_scan(action)
    )

    assert action._job == "apply"
    assert action._state is not None  # kept open for the apply pass
    assert started[0][0] == action._engine
    assert started[0][1] is action._scan_plan
    assert {entry.status for entry in started[0][2]} == {"upload", "download"}
    assert (started[0][3], started[0][4]) == ("adder", "linker")
    # The progress of the job is streamed into the window that started it.
    assert started[0][5] == action._scan_status.emit
    assert dialog._task == "apply"
    assert not dialog.apply_button.isEnabled()


def test_review_window_accept_without_selection_shows_the_summary(monkeypatch):
    action = review_action(
        monkeypatch,
        FakeScanEngine(
            build_reconcile_plan(
                [LocalBook(book_id=9, title="Mobi", formats=("mobi",))],
                [],
            )
        ),
    )
    infos = []
    monkeypatch.setattr(action_mod.QMessageBox, "information", lambda *args: infos.append(args))
    click_through(action, monkeypatch, accept=True, while_open=lambda _dialog: run_scan(action))
    assert infos
    assert action._job is None
    assert action._state is None


def test_closing_the_window_while_scanning_aborts_the_scan(monkeypatch):
    action = review_action(monkeypatch)
    click_through(action, monkeypatch)  # closes immediately, scan still queued
    job = action.gui.job_manager.jobs[-1]
    assert job.abort.is_set()
    assert action._scan_finished is False
    assert action._scan_plan is None

    run_scan(action)  # the worker notices the abort
    assert action._state is None
    assert action.gui.status_bar.messages[-1] == "OneDrive matching cancelled."


def test_closing_the_open_window_releases_the_flow(monkeypatch):
    action = review_action(monkeypatch)
    dialog = ReviewDialog()
    dialog.finished.connect(action._on_review_finished)  # as _open_window does
    action._review_dialog = dialog
    action._scan_finished = True
    action._scan_plan = sample_plan()
    deleted = []
    monkeypatch.setattr(dialog, "deleteLater", lambda: deleted.append(1))

    dialog.finished.emit(QDialog.DialogCode.Accepted)

    assert action._review_dialog is None
    assert deleted == [1]  # the non-modal window is destroyed, not just hidden
    assert action._state is None  # a closed, finished window releases the sync state
    assert sample_plan().summary() in action.gui.status_bar.messages


def test_a_finished_signal_without_a_window_is_ignored(monkeypatch):
    action = review_action(monkeypatch)
    action._review_dialog = None

    action._on_review_finished(QDialog.DialogCode.Rejected)

    assert action._state is not None  # a stray signal must not release the flow


def test_a_second_toolbar_click_focuses_the_open_window(monkeypatch):
    action = review_action(monkeypatch)
    dialog = ReviewDialog()
    action._review_dialog = dialog
    raised = []
    monkeypatch.setattr(dialog, "raise_", lambda: raised.append("raise"))
    monkeypatch.setattr(dialog, "activateWindow", lambda: raised.append("activate"))
    opened = []
    monkeypatch.setattr(action, "_open_window", lambda: opened.append(1))

    action.sync_now()

    assert raised == ["raise", "activate"]
    assert opened == []  # no second flow is started behind the open window
    assert action._review_dialog is dialog


def test_focusing_a_broken_window_is_only_logged(monkeypatch):
    action = make_action(monkeypatch)

    class Broken:
        def raise_(self):
            raise RuntimeError("widget gone")

    action._review_dialog = Broken()

    action._focus_window()  # a dead wrapper must not block the toolbar click


def test_scan_failure_is_reported_inside_the_window(monkeypatch):
    action = review_action(monkeypatch, FakeScanEngine(error=RuntimeError("network down")))
    warnings = []
    monkeypatch.setattr(action_mod.QMessageBox, "warning", lambda *args: warnings.append(args))
    statuses = {}

    def while_open(dialog):
        run_scan(action)
        statuses["text"] = dialog.status.text()
        statuses["apply"] = dialog.apply_button.isEnabled()

    click_through(action, monkeypatch, while_open=while_open)
    assert warnings == []  # no modal box on top of the open window
    assert "network down" in statuses["text"]
    assert statuses["apply"] is False


def test_scan_progress_updates_the_open_window(monkeypatch):
    action = review_action(monkeypatch)
    dialog = ReviewDialog()
    action._review_dialog = dialog
    dialog.start_scanning()

    pending = build_pending_plan(sample_plan().local_books)
    action._on_scan_progress(pending, "library")
    assert dialog.tree.topLevelItemCount() == 2
    assert "Found 2 book(s)" in dialog.status.text()

    action._on_scan_progress(sample_plan(), "onedrive")
    assert "Reading book metadata" in dialog.status.text()

    # Without an open window the updates are ignored.
    action._review_dialog = None
    action._on_scan_progress(sample_plan(), "final")

    # A broken window must not break the running scan.
    class Broken:
        def set_plan(self, *_args):
            raise RuntimeError("paint failed")

    action._review_dialog = Broken()
    action._on_scan_progress(sample_plan(), "final")


def test_scan_status_updates_the_open_window(monkeypatch):
    action = review_action(monkeypatch)
    dialog = ReviewDialog()
    action._review_dialog = dialog
    dialog.start_scanning()

    action._on_scan_status(0.2, "Listing OneDrive… 2 folder(s), 3 file(s) found")
    assert dialog.progress.value() == 20
    assert "2 folder(s)" in dialog.status.text()

    action._on_scan_status(1.0, "1 already matched, 1 to download.")
    assert dialog.progress.value() == 100

    # Without an open window the updates are ignored.
    action._review_dialog = None
    action._on_scan_status(0.5, "ignored")

    # A broken window must not break the running scan.
    class Broken:
        def set_progress(self, *_args):
            raise RuntimeError("paint failed")

    action._review_dialog = Broken()
    action._on_scan_status(0.9, "boom")


def test_the_scan_job_forwards_progress_to_the_window(monkeypatch):
    action = review_action(monkeypatch)
    seen = []

    def while_open(dialog):
        job = action.gui.job_manager.jobs[-1]
        assert callable(job._on_progress)
        job._on_progress(0.25, "Listing OneDrive… 1 folder(s), 4 file(s) found")
        seen.append((dialog.progress.value(), dialog.status.text()))

    click_through(action, monkeypatch, while_open=while_open)
    assert seen == [(25, "Listing OneDrive… 1 folder(s), 4 file(s) found")]


def test_on_scan_done_without_a_window_persists_links(monkeypatch):
    action = review_action(monkeypatch)
    library = action._library
    plan = sample_plan()
    job = types.SimpleNamespace(failed=False, result=plan)
    action._job = job
    action._on_scan_done(job)
    assert action._job is None
    assert action._state is None
    matched = [entry for entry in plan.entries if entry.status == "matched"]
    assert len(library.identifiers) == len(matched)
    assert library.identifiers[0] == (1, "onedrive", "https://onedrive.test/m")


def test_on_scan_done_clears_identifiers_of_stale_links(monkeypatch):
    action = review_action(monkeypatch)
    library = action._library
    plan = sample_plan()
    job = types.SimpleNamespace(failed=False, result=plan)
    action._job = job
    action._engine.stale_links = [
        BookLink(book_id=7, drive_id="drive", item_id="gone", name="Old.epub")
    ]
    statuses = []
    monkeypatch.setattr(action, "_show_status", lambda message: statuses.append(message))

    action._on_scan_done(job)

    assert (7, "onedrive", "") in library.identifiers
    assert "Removed 1 broken OneDrive link(s)." in statuses


def test_on_scan_done_without_result_or_window(monkeypatch):
    action = review_action(monkeypatch)
    infos = []
    warnings = []
    monkeypatch.setattr(action_mod.QMessageBox, "information", lambda *args: infos.append(args))
    monkeypatch.setattr(action_mod.QMessageBox, "warning", lambda *args: warnings.append(args))

    action._on_scan_done(types.SimpleNamespace(failed=False, result=None))
    assert warnings
    assert action._state is None

    action = review_action(monkeypatch)
    action._on_scan_done(None)
    assert action._state is None


def test_on_apply_done_delegates(monkeypatch):
    action = make_action(monkeypatch)
    calls = []
    monkeypatch.setattr(action, "_on_job_done", lambda job: calls.append(job))
    action._on_apply_done("job")
    assert calls == ["job"]


def test_store_link_prefers_url_and_falls_back_to_item_id(monkeypatch):
    action = make_action(monkeypatch)
    library = FakeLibrary()
    action._library = library
    action._store_link(BookLink(1, "drive", "item", web_url="https://onedrive.test/1"))
    action._store_link(BookLink(2, "drive", "item-2"))
    assert library.identifiers == [
        (1, "onedrive", "https://onedrive.test/1"),
        (2, "onedrive", "item-2"),
    ]

    action._library = None

    def broken(_gui):
        raise RuntimeError("no library")

    monkeypatch.setattr(action_mod, "CalibreLibrary", broken)
    action._store_link(BookLink(3, "drive", "item-3"))


def test_on_job_done_killed_job_is_not_a_failure(monkeypatch):
    action = make_action(monkeypatch)
    job = killed_job(result=SyncResult(exported=2, cancelled=True))
    action._job = job
    infos = []
    warnings = []
    monkeypatch.setattr(action_mod.QMessageBox, "information", lambda *args: infos.append(args))
    monkeypatch.setattr(action_mod.QMessageBox, "warning", lambda *args: warnings.append(args))

    action._on_job_done(job)
    assert warnings == []
    assert infos
    assert "Cancelled." in infos[0][2]
    assert "exported 2" in infos[0][2]
    assert action._job is None


def test_on_job_done_killed_before_starting(monkeypatch):
    action = make_action(monkeypatch)
    job = killed_job()
    action._job = job
    infos = []
    warnings = []
    monkeypatch.setattr(action_mod.QMessageBox, "information", lambda *args: infos.append(args))
    monkeypatch.setattr(action_mod.QMessageBox, "warning", lambda *args: warnings.append(args))

    action._on_job_done(job)
    assert warnings == []
    assert infos[0][2] == "Cancelled."


def test_on_scan_done_killed_job_is_not_a_failure(monkeypatch):
    action = review_action(monkeypatch)
    job = killed_job()
    action._job = job
    warnings = []
    monkeypatch.setattr(action_mod.QMessageBox, "warning", lambda *args: warnings.append(args))

    action._on_scan_done(job)
    assert warnings == []
    assert action._state is None
    assert action.gui.status_bar.messages[-1] == "OneDrive matching cancelled."


def test_on_scan_done_cancelled_error_is_not_a_failure(monkeypatch):
    action = review_action(monkeypatch)
    job = types.SimpleNamespace(
        killed=False,
        failed=True,
        exception=CancelledError("Cancelled."),
        result=None,
        duration=0.1,
        abort=threading.Event(),
        worker_active=False,
    )
    action._job = job
    warnings = []
    monkeypatch.setattr(action_mod.QMessageBox, "warning", lambda *args: warnings.append(args))
    action._on_scan_done(job)
    assert warnings == []
    assert action.gui.status_bar.messages[-1] == "OneDrive matching cancelled."


def test_sync_now_waits_for_a_running_job(monkeypatch):
    action = make_action(monkeypatch)
    action._job = types.SimpleNamespace(
        killed=False,
        failed=False,
        exception=None,
        result=None,
        duration=None,
        abort=threading.Event(),
        worker_active=False,
    )
    called = []
    monkeypatch.setattr(action, "open_config", lambda: called.append(1) or True)
    action.sync_now()
    assert called == []
    assert action._job is not None


def test_review_now_ignores_a_running_job(monkeypatch):
    action = review_action(monkeypatch)
    state = action._state
    action._job = types.SimpleNamespace(
        killed=False,
        failed=False,
        exception=None,
        result=None,
        duration=None,
        abort=threading.Event(),
        worker_active=False,
    )
    activated = []
    monkeypatch.setattr(action, "_activate_current_library", lambda: activated.append(1))

    action.review_now()

    assert activated == []  # no second flow behind the running job
    assert action._state is state  # the running job still owns the state
    assert state.closed == 0


def test_late_callback_of_a_superseded_job_is_ignored(monkeypatch):
    action = make_action(monkeypatch)
    action._job = "new-job"
    warnings = []
    monkeypatch.setattr(action_mod.QMessageBox, "warning", lambda *args: warnings.append(args))
    old = types.SimpleNamespace(
        killed=True,
        failed=True,
        exception=None,
        result=None,
        duration=0.0,
        abort=threading.Event(),
        worker_active=False,
    )
    action._on_job_done(old)
    action._on_scan_done(old)
    assert action._job == "new-job"
    assert warnings == []


# -- bulk review actions -----------------------------------------------------


def test_review_window_bulk_actions_start_a_task(monkeypatch):
    for choice, operation, status, description in (
        ("upload_all", "upload_all", "Uploading", "Uploading"),
        ("download_all", "download_all", "Downloading", "Downloading"),
        ("clear_backup", "clear_backup", "Deleting", "Clearing"),
    ):
        action = review_action(monkeypatch)
        started = []

        def fake_task(
            manager,
            engine,
            task_operation,
            callback,
            *,
            description=None,
            on_plan=None,
            on_progress=None,
            _started=started,
        ):
            _started.append((engine, task_operation, callback, description, on_progress, on_plan))
            return "task"

        monkeypatch.setattr(action_mod, "start_task_job", fake_task)
        dialog = click_through(
            action,
            monkeypatch,
            accept=True,
            choice=choice,
            while_open=lambda _dialog, _action=action: run_scan(_action),
        )

        assert action._job == "task"
        assert action._task == operation
        assert started[0][0] == action._engine
        assert started[0][1] == operation
        assert description in started[0][3]  # the job description calibre shows
        # The window stays open in its busy state, showing its own progress line.
        assert status in dialog.status.text()
        assert "measuring speed" in dialog.status.text()
        assert started[0][4] == action._scan_status.emit
        # Finished rows arrive in the open window while the pass is running.
        assert started[0][5] == action._scan_progress.emit
        assert dialog._task == choice
        assert not dialog.upload_all_button.isEnabled()
        # Closing the window during a transfer kills the job, like a scan.
        assert action.gui.status_bar.messages[-1] == "OneDrive action cancelled."


def task_action(monkeypatch, task="upload_all"):
    action = review_action(monkeypatch)
    action._task = task
    return action


def run_task(action, *, failed=False, result=None, killed=False, exception=None):
    """Call the completion callback with a job the action recognises as its own."""
    job = types.SimpleNamespace(failed=failed, result=result, killed=killed, exception=exception)
    action._job = job
    action._on_task_done(job)
    return job


def test_on_task_done_reports_the_summary(monkeypatch):
    action = task_action(monkeypatch)
    infos = []
    monkeypatch.setattr(action_mod.QMessageBox, "information", lambda *args: infos.append(args))

    run_task(action, result=SyncResult(exported=3))

    assert action._job is None
    assert action._task == ""
    assert action._state is None
    assert infos and "exported 3" in infos[-1][2]


def test_on_task_done_reports_errors(monkeypatch):
    action = task_action(monkeypatch, "download_all")
    warnings = []
    monkeypatch.setattr(action_mod.QMessageBox, "warning", lambda *args: warnings.append(args))

    result = SyncResult(imported=1, errors=["bad.epub: boom"])
    run_task(action, result=result)

    assert warnings and "boom" in warnings[-1][2]
    assert action._state is None


def test_on_task_done_reports_a_failed_job(monkeypatch):
    action = task_action(monkeypatch)
    warnings = []
    monkeypatch.setattr(action_mod.QMessageBox, "warning", lambda *args: warnings.append(args))

    run_task(action, failed=True, exception=RuntimeError("network down"))

    assert warnings and "network down" in warnings[-1][2]
    assert action._job is None
    assert action._state is None


def test_on_task_done_reports_cancellation(monkeypatch):
    action = task_action(monkeypatch)

    run_task(action, killed=True)

    assert action.gui.status_bar.messages[-1] == "OneDrive action cancelled."
    assert action._state is None


def test_on_task_done_without_a_job_or_result(monkeypatch):
    action = task_action(monkeypatch)
    action._on_task_done(None)
    assert action._state is None

    action = task_action(monkeypatch)
    run_task(action)
    assert action._state is None


def test_on_task_done_ignores_a_stale_job(monkeypatch):
    action = task_action(monkeypatch)
    action._job = object()

    action._on_task_done(types.SimpleNamespace(failed=False, result=SyncResult()))


def open_window(action, monkeypatch, scans=None):
    """Put an open review window on the action, busy with its task."""

    def fake_scan(_manager, _engine, _callback, **kwargs):
        if scans is not None:
            scans.append(kwargs)
        return "scan"

    monkeypatch.setattr(action_mod, "start_scan_job", fake_scan)
    dialog = ReviewDialog(sample_plan(), parent=action.gui)
    dialog.start_task(action._task)
    action._review_dialog = dialog
    return dialog


def test_a_finished_task_reports_in_the_open_window_and_scans_again(monkeypatch):
    action = task_action(monkeypatch)
    scans = []
    dialog = open_window(action, monkeypatch, scans=scans)
    infos = []
    monkeypatch.setattr(action_mod.QMessageBox, "information", lambda *args: infos.append(args))

    run_task(action, result=SyncResult(exported=3))

    # The result box belongs to the window the user was watching, and the rows
    # are refreshed so they describe OneDrive as it is now.
    assert infos and infos[-1][0] is dialog and "exported 3" in infos[-1][2]
    assert dialog._task == ""
    assert dialog._scanning
    assert len(scans) == 1
    assert action._task == ""


def test_a_finished_task_with_errors_warns_in_the_open_window(monkeypatch):
    action = task_action(monkeypatch, "download_all")
    dialog = open_window(action, monkeypatch)
    warnings = []
    monkeypatch.setattr(action_mod.QMessageBox, "warning", lambda *args: warnings.append(args))

    run_task(action, result=SyncResult(imported=1, errors=["bad.epub: boom"]))

    assert warnings and warnings[-1][0] is dialog and "boom" in warnings[-1][2]
    assert (
        "Imported 1, exported 0, deleted 0, skipped 0, failed 0." in action.gui.status_bar.messages
    )


def test_a_failed_task_reports_in_the_open_window(monkeypatch):
    action = task_action(monkeypatch)
    dialog = open_window(action, monkeypatch)
    warnings = []
    monkeypatch.setattr(action_mod.QMessageBox, "warning", lambda *args: warnings.append(args))

    run_task(action, failed=True, exception=RuntimeError("network down"))

    assert warnings and warnings[-1][0] is dialog and "network down" in warnings[-1][2]
    assert dialog._task == ""
    assert action._job == "scan"


def test_a_cancelled_task_reports_in_the_open_window(monkeypatch):
    action = task_action(monkeypatch)
    dialog = open_window(action, monkeypatch)
    infos = []
    monkeypatch.setattr(action_mod.QMessageBox, "information", lambda *args: infos.append(args))

    run_task(action, killed=True)

    assert infos and infos[-1][0] is dialog
    assert infos[-1][2] == "OneDrive action cancelled."
    assert dialog._task == ""


def test_the_window_is_idle_and_checked_again_before_the_rescan(monkeypatch):
    """``finish_task`` runs first: the summary is on screen, the buttons are free."""
    action = task_action(monkeypatch)
    scans = []
    dialog = open_window(action, monkeypatch, scans=scans)
    monkeypatch.setattr(action_mod.QMessageBox, "information", lambda *args: None)
    seen = {}
    original = action._start_scan

    def spy():
        seen["status"] = dialog.status.text()
        seen["task"] = dialog._task
        seen["buttons"] = [
            dialog.apply_button.isEnabled(),
            dialog.upload_all_button.isEnabled(),
            dialog.download_all_button.isEnabled(),
            dialog.clear_backup_button.isEnabled(),
        ]
        original()

    monkeypatch.setattr(action, "_start_scan", spy)

    run_task(action, result=SyncResult(exported=2))

    assert seen == {
        "status": SyncResult(exported=2).summary(),
        "task": "",
        "buttons": [True, True, True, True],
    }
    # ... and only then is the folder scanned again into the open window.
    assert len(scans) == 1
    assert dialog._scanning
    assert action._job == "scan"


def test_apply_selected_runs_the_ticked_rows_in_the_open_window(monkeypatch):
    action = review_action(monkeypatch)
    plan = sample_plan()
    dialog = ReviewDialog(plan)
    dialog._set_all(True)
    action._review_dialog = dialog
    action._scan_plan = plan
    started = []

    def fake_apply(
        manager,
        engine,
        passed_plan,
        entries,
        adder,
        linker,
        callback,
        *,
        description=None,
        on_plan=None,
        on_progress=None,
    ):
        started.append(
            (
                manager,
                engine,
                passed_plan,
                entries,
                adder,
                linker,
                callback,
                description,
                on_progress,
                on_plan,
            )
        )
        return "apply"

    monkeypatch.setattr(action_mod, "start_apply_job", fake_apply)

    action._apply_selected()

    assert action._job == "apply"
    assert action._task == "apply"
    assert started[0][0] is action.gui.job_manager
    assert started[0][1] is action._engine
    assert started[0][2] is plan
    # Every ticked row is applied, duplicates included (they were ticked by hand).
    assert {entry.status for entry in started[0][3]} == {"upload", "download", "duplicate"}
    assert (started[0][4], started[0][5]) == ("adder", "linker")
    assert started[0][6] == action._apply_done.emit
    assert started[0][8] == action._scan_status.emit
    # Finished rows arrive in the window as they finish, not only at the end.
    assert started[0][9] == action._scan_progress.emit
    # The window stays open, busy, and owns the progress of the job it started.
    assert dialog._task == "apply"
    assert not dialog.apply_button.isEnabled()
    assert not dialog.download_all_button.isEnabled()
    assert not dialog.clear_backup_button.isEnabled()
    assert action.gui.status_bar.messages[-1] == "Applying the selected OneDrive changes…"


def test_apply_selected_without_a_window_or_plan_closes_the_state(monkeypatch):
    action = review_action(monkeypatch)
    state = action._state

    action._review_dialog = None
    action._scan_plan = None
    action._apply_selected()

    assert state.closed == 1
    assert action._state is None
    assert action._job is None


def test_apply_selected_without_a_plan_closes_the_state(monkeypatch):
    action = review_action(monkeypatch)
    state = action._state
    action._review_dialog = ReviewDialog()
    action._scan_plan = None
    infos = []
    monkeypatch.setattr(action_mod.QMessageBox, "information", lambda *args: infos.append(args))

    action._apply_selected()

    assert infos == []  # nothing was ticked, there is no plan to report
    assert state.closed == 1
    assert action._state is None
    assert action._job is None


def test_apply_selected_without_a_tick_shows_the_summary_and_runs_nothing(monkeypatch):
    action = review_action(monkeypatch)
    plan = sample_plan()
    dialog = ReviewDialog(plan)
    dialog._set_all(False)  # the user unticked every row
    action._review_dialog = dialog
    action._scan_plan = plan
    infos = []
    monkeypatch.setattr(action_mod.QMessageBox, "information", lambda *args: infos.append(args))
    started = []
    monkeypatch.setattr(action_mod, "start_apply_job", lambda *_args, **_kwargs: started.append(1))

    action._apply_selected()

    assert infos and infos[-1][0] is action.gui
    assert infos[-1][2] == plan.summary()
    assert started == []
    assert action._job is None
    assert action._task == ""
    assert dialog._task == ""
    assert dialog.apply_button.isEnabled()  # still idle, nothing to wait for


def test_a_finished_apply_keeps_the_engine_alive_for_the_rescan(monkeypatch):
    """Regression: the apply callback used to close the state before the
    re-scan it triggers, so the scan ran with a dead engine and crashed."""
    action = review_action(monkeypatch)
    engine = action._engine
    state = action._state
    dialog = ReviewDialog(sample_plan(), parent=action.gui)
    dialog.start_task("apply")
    action._review_dialog = dialog
    scans = []
    monkeypatch.setattr(
        action_mod,
        "start_scan_job",
        lambda _manager, eng, _callback, **_kwargs: scans.append(eng) or "scan",
    )
    infos = []
    monkeypatch.setattr(action_mod.QMessageBox, "information", lambda *args: infos.append(args))
    action._job = types.SimpleNamespace(
        failed=False, result=SyncResult(imported=2), killed=False, exception=None
    )

    action._on_job_done(action._job)

    assert infos and infos[-1][0] is dialog
    assert dialog._scanning
    # The re-scan receives the engine, not the state the callback used to
    # close first; the state stays open with the window.
    assert scans == [engine]
    assert action._engine is engine
    assert action._state is state
    assert action._job == "scan"


def test_clear_backup_clears_the_calibre_identifiers(monkeypatch):
    action = task_action(monkeypatch, "clear_backup")
    library = action._library
    monkeypatch.setattr(action_mod.QMessageBox, "information", lambda *args: None)

    run_task(action, result=SyncResult(deleted=4))

    assert library.cleared == 1


def test_other_bulk_actions_keep_the_identifiers(monkeypatch):
    action = task_action(monkeypatch, "upload_all")
    library = action._library
    monkeypatch.setattr(action_mod.QMessageBox, "information", lambda *args: None)

    run_task(action, result=SyncResult(exported=1))

    assert library.cleared == 0


def test_clear_identifiers_ignores_a_broken_library(monkeypatch):
    action = task_action(monkeypatch)
    monkeypatch.setattr(action_mod.QMessageBox, "information", lambda *args: None)

    class Broken:
        def clear_identifier(self, _key):
            raise RuntimeError("db closed")

    action._library = Broken()
    action._task = "clear_backup"
    run_task(action, result=SyncResult(deleted=1))

    # The remote files are already gone; the failure is only logged.
    assert action._state is None


# -- folder picker and index gate -------------------------------------------


def test_pick_folder_uses_the_configured_folder_as_initial(monkeypatch):
    action = make_action(monkeypatch)
    action._engine = types.SimpleNamespace(graph="graph")
    settings = Settings(
        client_id="c",
        drive_id="d",
        folder_id="f",
        folder_path="/Books",
        folder_name="Books",
    )
    captured = []

    def fake_picker(parent, graph, *, initial=None):
        captured.append((parent, graph, initial))
        return FolderRef("d", "f", "Books", "/Books")

    monkeypatch.setattr(action_mod, "open_folder_picker", fake_picker)
    folder = action._pick_folder(settings)

    assert folder == FolderRef("d", "f", "Books", "/Books")
    assert captured[0][1] == "graph"
    assert captured[0][2] == FolderRef("d", "f", "Books", "/Books")


def test_pick_folder_reports_failures(monkeypatch):
    action = make_action(monkeypatch)
    action._engine = types.SimpleNamespace(graph="graph")
    warnings = []

    def fail(*_args, **_kwargs):
        raise RuntimeError("graph down")

    monkeypatch.setattr(action_mod, "open_folder_picker", fail)
    monkeypatch.setattr(action_mod.QMessageBox, "warning", lambda *args: warnings.append(args))

    assert action._pick_folder(Settings()) is None
    assert warnings and "graph down" in warnings[0][2]


def test_review_now_cancels_when_the_folder_picker_is_cancelled(monkeypatch):
    action = review_action(monkeypatch)
    monkeypatch.setattr(action, "_settings_for", lambda: Settings(client_id="c"))
    monkeypatch.setattr(action, "_pick_folder", lambda _settings: None)
    opened = []
    monkeypatch.setattr(action, "_open_window", lambda: opened.append(1))

    action.review_now()

    assert opened == []
    assert action._state is None


def test_review_now_opens_the_window_before_touching_the_network(monkeypatch):
    action = review_action(monkeypatch)
    seen = {}

    def fake_show(self):
        # The window is on screen while the index check is still queued.
        seen["rows_at_open"] = self.tree.topLevelItemCount()
        seen["status_at_open"] = self.status.text()
        seen["job_queued"] = len(action.gui.job_manager.jobs)
        seen["apply_enabled"] = self.apply_button.isEnabled()

    monkeypatch.setattr(action_mod.ReviewDialog, "show", fake_show)
    monkeypatch.setattr(action, "_pick_folder", lambda _settings: pytest.fail("no picker"))
    saved = []
    monkeypatch.setattr(action_mod, "save_settings", lambda value: saved.append(value))

    action.review_now()

    assert seen == {
        "rows_at_open": 0,
        "status_at_open": "Checking the OneDrive folder for a calibre index…",
        "job_queued": 1,
        "apply_enabled": False,
    }
    assert saved == []  # the stored folder is not written back


def test_review_now_asks_for_a_folder_when_none_is_configured(monkeypatch):
    action = review_action(monkeypatch)
    monkeypatch.setattr(action, "_settings_for", lambda: Settings(client_id="c"))
    picked = []

    def fake_picker(_settings):
        picked.append(1)
        return FolderRef("d2", "f2", "Books", "/Books")

    monkeypatch.setattr(action, "_pick_folder", fake_picker)
    saved = []
    monkeypatch.setattr(action_mod, "save_settings", lambda value: saved.append(value))
    monkeypatch.setattr(action_mod.ReviewDialog, "show", lambda self: None)

    action.review_now()

    assert picked == [1]
    assert saved and saved[0].folder_id == "f2"
    assert action.gui.job_manager.jobs  # the window opened and the check started
    assert action._review_dialog is not None  # non-modal: still open after the click


def test_review_now_stops_when_the_new_destination_cannot_be_rebound(monkeypatch):
    action = review_action(monkeypatch)
    settings = Settings(client_id="c", drive_id="d", folder_id="f")
    monkeypatch.setattr(action, "_settings_for", lambda: settings)

    def choose_another(current):
        current.drive_id, current.folder_id = "d2", "f2"
        return True

    monkeypatch.setattr(action, "_ensure_folder", choose_another)
    rebound = []
    monkeypatch.setattr(
        action, "_rebind_destination", lambda current: rebound.append(current) or False
    )
    opened = []
    monkeypatch.setattr(action, "_open_window", lambda: opened.append(1))

    action.review_now()

    assert rebound == [settings]  # the picker changed the destination
    assert opened == []
    assert action._state is not None


def test_a_missing_folder_asks_for_a_new_one(monkeypatch):
    action = review_action(monkeypatch)
    rescued = []
    monkeypatch.setattr(action, "_reselect_folder", lambda: rescued.append(1))

    action._job = index_job(None, failed=True, error=GraphError(404, "item not found"))
    action._on_index_checked(action._job)

    assert "no longer exists" in action.gui.status_bar.messages[-1]
    assert rescued == [1]
    assert action._state is None


def test_a_cancelled_folder_reselection_closes_the_state(monkeypatch):
    action = review_action(monkeypatch)
    monkeypatch.setattr(action, "_pick_folder", lambda _settings: None)

    action._reselect_folder()

    assert action._state is None


def test_a_scan_without_a_window_releases_the_state(monkeypatch):
    action = review_action(monkeypatch)

    action._review_dialog = None
    action._start_scan()
    action._close_window()

    assert action._state is None
    assert action._job is None


def test_closing_a_window_while_the_flow_is_idle_still_rejects_it(monkeypatch):
    action = review_action(monkeypatch)
    state = action._state
    dialog = ReviewDialog()
    action._review_dialog = dialog
    rejected = []
    monkeypatch.setattr(dialog, "reject", lambda: rejected.append(1))

    action._close_window()

    assert rejected == [1]
    assert action._state is state  # the window's finished signal releases the flow


def test_a_index_check_callback_without_a_job_is_a_dead_end(monkeypatch):
    action = review_action(monkeypatch)
    action._job = "live"

    action._on_index_checked(None)

    assert "without a result" in action.gui.status_bar.messages[-1]
    assert action._state is None


def test_reselecting_a_folder_needs_a_usable_configuration(monkeypatch):
    action = review_action(monkeypatch)
    picked = []
    opened = []
    monkeypatch.setattr(action, "_pick_folder", lambda _settings: picked.append(1))
    monkeypatch.setattr(action, "_open_window", lambda: opened.append(1))

    monkeypatch.setattr(action, "_settings_for", lambda: None)
    action._reselect_folder()

    monkeypatch.setattr(action, "_settings_for", lambda: Settings(client_id="c"))
    monkeypatch.setattr(action, "_prepare_engine", lambda _settings: False)
    action._reselect_folder()

    assert picked == []
    assert opened == []
    assert action.gui.job_manager.jobs == []


def test_reselecting_a_folder_reopens_the_window_with_the_new_folder(monkeypatch):
    action = review_action(monkeypatch)
    settings = Settings(client_id="c", drive_id="d", folder_id="gone")
    monkeypatch.setattr(action, "_settings_for", lambda: settings)
    picked = []

    def fake_picker(_settings):
        picked.append(1)
        return FolderRef("d2", "f2", "Books", "/Books")

    monkeypatch.setattr(action, "_pick_folder", fake_picker)
    saved = []
    monkeypatch.setattr(action_mod, "save_settings", lambda value: saved.append(value))
    opened = []
    monkeypatch.setattr(action, "_open_window", lambda: opened.append(1))

    action._reselect_folder()

    assert picked == [1]
    assert (settings.drive_id, settings.folder_id) == ("d2", "f2")
    assert saved == [settings]
    assert opened == [1]


def test_reselecting_a_folder_stops_when_the_rebind_fails(monkeypatch):
    action = review_action(monkeypatch)
    settings = Settings(client_id="c", drive_id="d", folder_id="gone")
    monkeypatch.setattr(action, "_settings_for", lambda: settings)
    monkeypatch.setattr(
        action, "_pick_folder", lambda _settings: FolderRef("d2", "f2", "Books", "/Books")
    )
    monkeypatch.setattr(action, "_rebind_destination", lambda _settings: False)
    opened = []
    monkeypatch.setattr(action, "_open_window", lambda: opened.append(1))

    action._reselect_folder()

    assert opened == []  # the old destination's state is still in place
    assert action._state is not None


def test_review_now_remembers_the_chosen_folder(monkeypatch):
    action = review_action(monkeypatch)
    settings = Settings(client_id="c", drive_id="old", folder_id="old")
    saved = []
    monkeypatch.setattr(action_mod, "save_settings", lambda value: saved.append(value))
    folder = FolderRef("new-drive", "new-folder", "Backup", "/Backup")

    action._remember_folder(settings, folder)

    assert (settings.drive_id, settings.folder_id) == ("new-drive", "new-folder")
    assert (settings.folder_name, settings.folder_path) == ("Backup", "/Backup")
    assert saved == [settings]


def test_review_now_without_index_offers_clear_and_upload(monkeypatch):
    action = review_action(monkeypatch, FakeScanEngine(sample_plan(), has_index=False))
    asked = []
    answers = iter((QMessageBox.StandardButton.No, QMessageBox.StandardButton.Yes))
    monkeypatch.setattr(
        action_mod.QMessageBox,
        "question",
        lambda *args: asked.append(args) or next(answers),
    )
    started = []

    def fake_task(_manager, _engine, task, _callback, *, description=None, on_plan=None, **_kwargs):
        started.append(task)
        return "task"

    monkeypatch.setattr(action_mod, "start_task_job", fake_task)

    dialog = click_through(action, monkeypatch)

    # The offer comes from the open window, not from behind a closed one.
    assert asked[0][0] is dialog
    assert started == ["clear_backup"]
    assert action._task == "clear_backup"
    assert action._next_task == "upload_all"
    assert action._state is not None
    # The chain runs in the window the user is looking at, not after it closed.
    assert "Deleting the OneDrive backup" in dialog.status.text()
    assert not dialog.clear_backup_button.isEnabled()


def test_review_now_without_index_can_adopt_without_clearing(monkeypatch):
    action = review_action(monkeypatch, FakeScanEngine(sample_plan(), has_index=False))
    monkeypatch.setattr(
        action_mod.QMessageBox,
        "question",
        lambda *_args, **_kwargs: QMessageBox.StandardButton.Yes,
    )
    shown = []
    monkeypatch.setattr(action_mod.ReviewDialog, "show", lambda dialog: shown.append(dialog))

    action.review_now()
    run_index_check(action)

    assert action.gui.job_manager.jobs[-1].__class__.__name__ == "ScanJob"
    assert shown
    shown[0].reject()


def test_review_now_without_index_can_be_cancelled(monkeypatch):
    action = review_action(monkeypatch, FakeScanEngine(sample_plan(), has_index=False))
    monkeypatch.setattr(
        action_mod.QMessageBox,
        "question",
        lambda *_args, **_kwargs: QMessageBox.StandardButton.No,
    )
    started = []
    monkeypatch.setattr(action_mod, "start_task_job", lambda *_args, **_kwargs: started.append(1))

    click_through(action, monkeypatch)

    assert started == []
    assert action._state is None
    assert "cancelled" in action.gui.status_bar.messages[-1].lower()


def test_review_now_with_an_index_scans_into_the_open_window(monkeypatch):
    action = review_action(monkeypatch)
    started = []
    monkeypatch.setattr(action, "_start_scan", lambda: started.append(1))

    click_through(action, monkeypatch)

    assert started == [1]


def index_job(result, *, failed=False, killed=False, error=None):
    return types.SimpleNamespace(
        result=result,
        failed=failed,
        killed=killed,
        exception=error,
        abort=threading.Event(),
        duration=0.0,
        worker_active=False,
    )


def test_index_check_failure_is_reported_and_closes_the_state(monkeypatch):
    action = review_action(monkeypatch)

    action._job = index_job(None, failed=True, error="graph down")
    action._on_index_checked(action._job)

    assert "graph down" in action.gui.status_bar.messages[-1]
    assert action._state is None
    assert action._job is None


def test_index_check_without_result_warns_instead_of_clearing(monkeypatch):
    action = review_action(monkeypatch)
    asked = []
    monkeypatch.setattr(action_mod.QMessageBox, "question", lambda *args: asked.append(args))

    action._job = index_job(None)
    action._on_index_checked(action._job)

    assert "calibre index" in action.gui.status_bar.messages[-1]
    assert asked == []
    assert action._state is None


def test_cancelled_index_check_is_not_an_error(monkeypatch):
    action = review_action(monkeypatch)
    warnings = []
    monkeypatch.setattr(action_mod.QMessageBox, "warning", lambda *args: warnings.append(args))

    action._job = index_job(None, killed=True, failed=True)
    action._on_index_checked(action._job)

    assert warnings == []
    assert action._state is None
    assert "cancelled" in action.gui.status_bar.messages[-1].lower()


def test_clear_backup_chains_upload_all(monkeypatch):
    action = review_action(monkeypatch)
    action._next_task = "upload_all"
    started = []
    monkeypatch.setattr(action, "_start_task", lambda task, status=None: started.append(task))

    run_task(action, result=SyncResult(deleted=2))

    assert started == ["upload_all"]
    assert action._state is not None


def test_clear_backup_does_not_chain_after_an_error(monkeypatch):
    action = review_action(monkeypatch)
    action._next_task = "upload_all"
    started = []
    warnings = []
    monkeypatch.setattr(action, "_start_task", lambda task, status=None: started.append(task))
    monkeypatch.setattr(action_mod.QMessageBox, "warning", lambda *args: warnings.append(args))

    run_task(action, result=SyncResult(deleted=1, errors=["could not delete"]))

    assert started == []
    assert action._state is None
    assert warnings


# -- defensive branches ------------------------------------------------------


def test_a_late_index_check_callback_is_ignored(monkeypatch):
    action = review_action(monkeypatch)
    action._job = "live"
    warnings = []
    monkeypatch.setattr(action_mod.QMessageBox, "warning", lambda *args: warnings.append(args))

    action._on_index_checked(index_job(None, failed=True, error=GraphError(404, "gone")))

    assert warnings == []
    assert action._job == "live"
    assert action._state is not None


def test_remember_folder_survives_an_unwritable_settings_file(monkeypatch):
    action = make_action(monkeypatch)
    settings = Settings(client_id="c")

    def fail(_settings):
        raise RuntimeError("disk full")

    monkeypatch.setattr(action_mod, "save_settings", fail)

    action._remember_folder(settings, FolderRef("d", "f", "Folder"))

    # The session keeps the new folder even though it could not be persisted.
    assert (settings.drive_id, settings.folder_id) == ("d", "f")
    assert (settings.folder_name, settings.folder_path) == ("Folder", "")


def test_settings_for_reloads_after_the_config_dialog(monkeypatch):
    action = make_action(monkeypatch)
    configured = Settings(client_id="c", drive_id="d", folder_id="f")
    calls = []

    def load():
        calls.append(1)
        return Settings() if len(calls) == 1 else configured

    monkeypatch.setattr(action_mod, "load_settings", load)
    monkeypatch.setattr(action_mod, "is_configured", lambda settings: bool(settings.folder_id))
    monkeypatch.setattr(action_mod, "get_refresh_token", lambda: "refresh")
    monkeypatch.setattr(action, "open_config", lambda: True)

    assert action._settings_for() is configured
    assert len(calls) == 2


def test_settings_for_stays_unusable_after_the_config_dialog(monkeypatch):
    action = make_action(monkeypatch)
    monkeypatch.setattr(action_mod, "load_settings", lambda: Settings())
    monkeypatch.setattr(action_mod, "is_configured", lambda _settings: False)
    monkeypatch.setattr(action_mod, "get_refresh_token", lambda: "refresh")
    monkeypatch.setattr(action, "open_config", lambda: True)

    assert action._settings_for() is None


def test_prepare_engine_wires_the_sync_engine(monkeypatch, tmp_path):
    action = make_action(monkeypatch)
    logged = []
    state_path = str(tmp_path / "state.sqlite")
    monkeypatch.setattr(action_mod, "configure_logging", lambda debug: logged.append(debug))
    monkeypatch.setattr(action_mod, "default_state_path", lambda **_kwargs: state_path)
    settings = Settings(client_id="client", debug=True)

    assert action._prepare_engine(settings) is True

    assert logged == [True]
    assert action._library is not None
    assert action._state.path == state_path
    assert action._engine.settings is settings
    assert action._engine.state is action._state
    assert action._engine.library is action._library
    assert action._engine.graph.auth.client_id == "client"
    assert callable(action._engine.add_book)
    assert callable(action._engine.link_book)
    assert action._engine.metadata_reader is action_mod.read_metadata
    action._close_state()


def test_rebind_destination_replaces_the_state_for_the_new_folder(monkeypatch, tmp_path):
    action = make_action(monkeypatch)

    class RecordingStateStore:
        def __init__(self, path):
            self.path = path
            self.closed = 0

        def close(self):
            self.closed += 1

    monkeypatch.setattr(action_mod, "StateStore", RecordingStateStore)
    monkeypatch.setattr(
        action_mod,
        "default_state_path",
        lambda **kwargs: str(tmp_path / f"{kwargs['folder_id']}.sqlite"),
    )
    old = RecordingStateStore("old.sqlite")
    action._library_id = "library-a"
    action._state = old
    action._engine = types.SimpleNamespace(state=old)
    settings = Settings(client_id="c", drive_id="d2", folder_id="f2")

    assert action._rebind_destination(settings) is True

    new = action._state
    assert isinstance(new, RecordingStateStore)
    assert new is not old
    assert new.path == str(tmp_path / "f2.sqlite")
    assert action._engine.state is new
    assert old.closed == 1


def test_rebind_destination_keeps_the_old_state_when_the_new_one_cannot_open(monkeypatch):
    action = make_action(monkeypatch)
    warnings = []
    monkeypatch.setattr(action_mod.QMessageBox, "warning", lambda *args: warnings.append(args))

    class ExplodingStateStore:
        def __init__(self, path):
            if path != "old.sqlite":
                raise RuntimeError("disk full")
            self.path = path

    monkeypatch.setattr(action_mod, "StateStore", ExplodingStateStore)
    monkeypatch.setattr(action_mod, "default_state_path", lambda **_kwargs: "new.sqlite")
    old = ExplodingStateStore("old.sqlite")
    action._library_id = "library-a"
    action._state = old
    action._engine = types.SimpleNamespace(state=old)
    settings = Settings(client_id="c", drive_id="d2", folder_id="f2")

    assert action._rebind_destination(settings) is False

    assert warnings and "disk full" in warnings[-1][2]
    assert action._state is old
    assert action._engine.state is old


def test_rebind_destination_survives_a_dead_previous_state(monkeypatch):
    action = make_action(monkeypatch)

    class DeadOldStateStore:
        def __init__(self, path):
            self.path = path
            self.closed = 0

        def close(self):
            self.closed += 1
            raise RuntimeError("already closed")

    monkeypatch.setattr(action_mod, "StateStore", DeadOldStateStore)
    monkeypatch.setattr(action_mod, "default_state_path", lambda **_kwargs: "new.sqlite")
    old = DeadOldStateStore("old.sqlite")
    action._library_id = "library-a"
    action._state = old
    action._engine = types.SimpleNamespace(state=old)
    settings = Settings(client_id="c", drive_id="d2", folder_id="f2")

    assert action._rebind_destination(settings) is True

    assert action._state is not old
    assert action._engine.state is action._state
    assert old.closed == 1  # the dead connection was still asked to close


def test_rebind_destination_is_a_noop_without_a_library_or_scoped_state(monkeypatch):
    action = make_action(monkeypatch)
    opened = []

    class RecordingStateStore:
        def __init__(self, path):
            opened.append(path)

    monkeypatch.setattr(action_mod, "StateStore", RecordingStateStore)
    state = FakeState()  # deliberately not a StateStore
    action._state = state
    settings = Settings(client_id="c", drive_id="d2", folder_id="f2")

    action._library_id = ""
    assert action._rebind_destination(settings) is True
    action._library_id = "library-a"
    assert action._rebind_destination(settings) is True

    assert opened == []
    assert action._state is state


def test_prepare_engine_closes_a_half_built_state(monkeypatch):
    action = make_action(monkeypatch)
    closed = []

    class BrokenState:
        def close(self):
            closed.append(1)
            raise RuntimeError("already closed")

    monkeypatch.setattr(action_mod, "StateStore", lambda _path: BrokenState())
    monkeypatch.setattr(action_mod, "default_state_path", lambda **_kwargs: "state.sqlite")

    def fail(*_args, **_kwargs):
        raise RuntimeError("engine broke")

    monkeypatch.setattr(action_mod, "SyncEngine", fail)
    warnings = []
    monkeypatch.setattr(action_mod.QMessageBox, "warning", lambda *args: warnings.append(args))

    assert action._prepare_engine(Settings(client_id="c")) is False

    assert closed == [1]
    assert warnings and "engine broke" in warnings[0][2]
    assert action._state is None
    assert action._engine is None


def test_scan_cancelled_while_the_window_is_open(monkeypatch):
    action = review_action(monkeypatch)
    dialog = ReviewDialog()
    dialog.start_scanning()
    action._review_dialog = dialog
    job = killed_job()
    action._job = job
    warnings = []
    monkeypatch.setattr(action_mod.QMessageBox, "warning", lambda *args: warnings.append(args))

    action._on_scan_done(job)

    assert warnings == []
    assert dialog.status.text() == "OneDrive matching cancelled."
    assert action.gui.status_bar.messages[-1] == "OneDrive matching cancelled."


def test_abort_job_ignores_a_worker_that_already_finished(monkeypatch):
    action = make_action(monkeypatch)

    class Abort:
        def set(self):
            raise RuntimeError("no worker")

    # ``set`` raising is swallowed: the job is already gone.
    action._abort_job(types.SimpleNamespace(abort=Abort()))


def test_rebuild_index_has_its_own_task_labels(monkeypatch):
    action = make_action(monkeypatch)

    assert action._task_description("rebuild_index") == "Rebuilding the OneDrive index"
    assert action._task_status("rebuild_index") == "Rebuilding the OneDrive index…"


def test_unknown_task_names_use_the_generic_labels(monkeypatch):
    action = make_action(monkeypatch)

    assert action._task_description("mystery") == "OneDrive Sync"
    assert action._task_status("mystery") == action_mod._("Working on OneDrive…")


def test_on_task_done_truncates_a_long_error_list(monkeypatch):
    action = task_action(monkeypatch)
    warnings = []
    monkeypatch.setattr(action_mod.QMessageBox, "warning", lambda *args: warnings.append(args))

    run_task(action, result=SyncResult(failed=12, errors=[f"error {index}" for index in range(12)]))

    assert warnings
    assert "…" in warnings[-1][2]
    assert "error 9" in warnings[-1][2]
    assert "error 11" not in warnings[-1][2]


def test_stale_link_sweep_skips_a_book_the_library_cannot_write(monkeypatch):
    action = review_action(monkeypatch)

    class Broken:
        def set_identifier(self, *_args):
            raise RuntimeError("db closed")

    action._library = Broken()
    action._engine.stale_links = [
        BookLink(book_id=7, drive_id="drive", item_id="gone", name="Old.epub"),
        BookLink(book_id=8, drive_id="drive", item_id="gone-2", name="Older.epub"),
    ]
    statuses = []
    monkeypatch.setattr(action, "_show_status", lambda message: statuses.append(message))

    action._forget_stale_links()

    assert action._engine.stale_links == []
    assert statuses == []  # nothing was cleared, so nothing is reported


def test_stale_link_sweep_without_a_library_only_forgets_the_links(monkeypatch):
    action = review_action(monkeypatch)
    action._library = None
    action._engine.stale_links = [
        BookLink(book_id=7, drive_id="drive", item_id="gone", name="Old.epub")
    ]

    action._forget_stale_links()

    # The state already dropped the rows; there is no adapter to clear the ids.
    assert action._engine.stale_links == []


def test_persist_plan_links_ignores_a_library_that_cannot_write(monkeypatch):
    action = review_action(monkeypatch)

    class Broken:
        def set_identifier(self, *_args):
            raise RuntimeError("db closed")

    action._library = Broken()
    plan = sample_plan()

    action._persist_plan_links(plan)

    matched = [entry for entry in plan.entries if entry.status == "matched"]
    assert len(action._state.links) == len(matched)


def test_job_cancelled_handles_an_unreadable_abort_flag(monkeypatch):
    action = make_action(monkeypatch)

    class Abort:
        def is_set(self):
            raise RuntimeError("job object gone")

    assert action._job_cancelled(types.SimpleNamespace(killed=False, abort=Abort())) is False


def test_job_is_running_follows_the_worker_state(monkeypatch):
    action = make_action(monkeypatch)

    assert action._job_is_running(types.SimpleNamespace(worker_active=True)) is True
    assert (
        action._job_is_running(
            types.SimpleNamespace(worker_active=False, killed=True, abort=threading.Event())
        )
        is False
    )
    assert (
        action._job_is_running(
            types.SimpleNamespace(
                worker_active=False, killed=False, duration=1.0, abort=threading.Event()
            )
        )
        is False
    )


def test_the_next_click_releases_a_dead_job_reference(monkeypatch):
    action = make_action(monkeypatch)
    action._state = FakeState()
    action._job = types.SimpleNamespace(
        killed=False,
        failed=False,
        result=None,
        duration=0.5,
        abort=threading.Event(),
        worker_active=False,
    )
    called = []
    monkeypatch.setattr(action, "review_now", lambda: called.append(1))

    action.sync_now()

    assert called == [1]
    assert action._job is None
    assert action._state is None


# -- automatic upload of newly added books ------------------------------------


class FakeEvent:
    """Stand-in for ``calibre.db.listeners.EventType`` (matched by ``name``)."""

    def __init__(self, name):
        self.name = name


class FakeCache:
    """The listener API of calibre's ``gui.current_db.new_api``."""

    def __init__(self):
        self.listeners = []
        self.removed = []

    def add_listener(self, callback):
        self.listeners.append(callback)

    def remove_listener(self, callback):
        self.removed.append(callback)
        self.listeners.remove(callback)

    def create_book(self, book_id):
        for listener in list(self.listeners):
            listener(FakeEvent("book_created"), "library", (book_id,))


def auto_settings(**overrides):
    values = {"client_id": "c", "drive_id": "d", "folder_id": "f", "folder_path": "/Books"}
    values.update(overrides)
    return Settings(**values)


def auto_action(monkeypatch, *, api=None, settings=None, token="refresh"):
    """An action whose ``genesis`` runs with a configured plugin."""
    monkeypatch.setattr(action_mod, "get_icons", lambda *_args: "icon", raising=False)
    monkeypatch.setattr(action_mod, "load_settings", lambda: settings or auto_settings())
    monkeypatch.setattr(
        action_mod, "is_configured", lambda current: bool(current.drive_id and current.folder_id)
    )
    monkeypatch.setattr(action_mod, "get_refresh_token", lambda: token)
    gui = FakeGui()
    gui.current_db = types.SimpleNamespace(
        new_api=api if api is not None else FakeCache(), library_path="C:/Books"
    )
    action = OneDriveSyncInterfaceAction(gui)
    action.genesis()
    return action


def auto_job_recorder(monkeypatch, action):
    """Install a recording stand-in for the automatic upload job."""
    started = []

    def start(manager, engine, book_ids, callback, *, description=None):
        started.append(
            {"manager": manager, "engine": engine, "ids": list(book_ids), "callback": callback}
        )
        return "auto-job"

    monkeypatch.setattr(action_mod, "start_upload_books_job", start)
    monkeypatch.setattr(action, "_prepare_auto_engine", lambda _settings: True)
    action._auto_engine = "auto-engine"
    return started


def auto_job(**overrides):
    """A finished job object shaped like a calibre ``ThreadedJob``."""
    values = {
        "failed": False,
        "exception": None,
        "result": SyncResult(exported=1),
        "killed": False,
        "abort": threading.Event(),
        "duration": 0.5,
        "worker_active": False,
    }
    values.update(overrides)
    return types.SimpleNamespace(**values)


def test_genesis_watches_the_database_when_the_plugin_is_set_up(monkeypatch):
    cache = FakeCache()
    action = auto_action(monkeypatch, api=cache)
    assert action._auto_watcher is not None
    assert len(cache.listeners) == 1
    action.shutting_down()


def test_no_watcher_without_a_configured_folder(monkeypatch):
    monkeypatch.setattr(action_mod, "get_icons", lambda *_args: "icon", raising=False)
    monkeypatch.setattr(action_mod, "load_settings", lambda: Settings())
    monkeypatch.setattr(action_mod, "is_configured", lambda _settings: False)
    monkeypatch.setattr(action_mod, "get_refresh_token", lambda: "refresh")

    action = OneDriveSyncInterfaceAction(FakeGui())
    action.genesis()

    assert action._auto_watcher is None


def test_no_watcher_without_a_signed_in_account(monkeypatch):
    action = auto_action(monkeypatch, token="")

    assert action._auto_watcher is None
    assert action._auto_upload_enabled() is False


def test_a_missing_database_is_survived(monkeypatch):
    monkeypatch.setattr(action_mod, "get_icons", lambda *_args: "icon", raising=False)
    monkeypatch.setattr(action_mod, "load_settings", lambda: auto_settings())
    monkeypatch.setattr(action_mod, "is_configured", lambda _settings: True)
    monkeypatch.setattr(action_mod, "get_refresh_token", lambda: "refresh")
    gui = FakeGui()
    gui.current_db = types.SimpleNamespace()  # no new_api at all

    action = OneDriveSyncInterfaceAction(gui)
    action.genesis()

    assert action._auto_watcher is None


def test_a_calibre_without_listeners_leaves_the_hook_off(monkeypatch):
    action = auto_action(monkeypatch, api=types.SimpleNamespace())

    assert action._auto_watcher is None


def test_accepting_the_settings_installs_the_watcher(monkeypatch):
    monkeypatch.setattr(action_mod, "get_icons", lambda *_args: "icon", raising=False)
    monkeypatch.setattr(action_mod, "load_settings", lambda: Settings())
    monkeypatch.setattr(action_mod, "is_configured", lambda _settings: False)
    monkeypatch.setattr(action_mod, "get_refresh_token", lambda: "refresh")
    action = OneDriveSyncInterfaceAction(FakeGui())
    action.genesis()
    assert action._auto_watcher is None

    cache = FakeCache()
    action.gui.current_db = types.SimpleNamespace(new_api=cache, library_path="C:/Books")
    monkeypatch.setattr(action_mod, "load_settings", lambda: auto_settings())
    monkeypatch.setattr(action_mod, "is_configured", lambda _settings: True)
    monkeypatch.setattr(action_mod, "open_config_dialog", lambda _parent: True)

    assert action.open_config() is True
    assert action._auto_watcher is not None

    action._install_auto_upload()  # a second click must not register a second listener
    assert len(cache.listeners) == 1

    action.shutting_down()


def test_a_book_added_to_calibre_is_uploaded_automatically(monkeypatch):
    cache = FakeCache()
    action = auto_action(monkeypatch, api=cache)
    started = auto_job_recorder(monkeypatch, action)

    cache.create_book(42)
    assert len(action._auto_queue) == 1
    assert action._auto_timer.isActive()

    action._upload_new_books()

    assert started[0]["ids"] == [42]
    assert started[0]["engine"] == "auto-engine"
    assert started[0]["callback"] == action._auto_upload_done.emit
    assert action._auto_job == "auto-job"
    assert not action._auto_queue
    assert "1 new book(s)" in action.gui.status_bar.messages[-1]


def test_a_whole_import_becomes_one_upload_batch(monkeypatch):
    cache = FakeCache()
    action = auto_action(monkeypatch, api=cache)
    started = auto_job_recorder(monkeypatch, action)

    for book_id in (1, 2, 3):
        cache.create_book(book_id)
    cache.create_book(2)  # calibre reports a book once; a repeat must not double it

    assert len(action._auto_queue) == 3
    action._upload_new_books()

    assert started[0]["ids"] == [1, 2, 3]


def test_the_batch_waits_for_a_running_manual_job(monkeypatch):
    cache = FakeCache()
    action = auto_action(monkeypatch, api=cache)
    started = auto_job_recorder(monkeypatch, action)
    cache.create_book(7)

    action._job = object()  # a manual pass owns the state
    action._upload_new_books()

    assert started == []
    assert len(action._auto_queue) == 1
    assert action._auto_timer.isActive()


def test_the_setting_switches_the_automatic_upload_off(monkeypatch):
    cache = FakeCache()
    action = auto_action(monkeypatch, api=cache)
    started = auto_job_recorder(monkeypatch, action)
    monkeypatch.setattr(
        action_mod, "load_settings", lambda: auto_settings(auto_upload_new_books=False)
    )

    assert action._auto_upload_enabled() is False
    cache.create_book(8)
    action._upload_new_books()

    assert started == []
    assert not action._auto_queue
    assert action._auto_job is None


def test_a_failing_engine_setup_drops_the_batch(monkeypatch):
    cache = FakeCache()
    action = auto_action(monkeypatch, api=cache)
    monkeypatch.setattr(action_mod, "CalibreLibrary", lambda _gui: 1 / 0)
    cache.create_book(9)

    action._upload_new_books()

    assert action._auto_job is None
    assert not action._auto_queue
    assert action._auto_state is None


def test_a_manual_pass_stops_a_running_automatic_upload(monkeypatch):
    action = auto_action(monkeypatch)
    job = auto_job(duration=None)
    action._auto_job = job

    action._abort_auto_upload()

    assert job.abort.is_set()


def test_draining_without_a_pending_continuation_does_nothing(monkeypatch):
    action = auto_action(monkeypatch)
    job = auto_job(duration=None)
    action._auto_job = job
    action._after_auto = None

    action._drain_after_auto()

    assert action._after_auto is None
    assert action._auto_job is job  # the running job is left alone
    assert action._auto_wait_timer.isActive() is False


def test_draining_while_the_automatic_upload_runs_waits_again(monkeypatch):
    action = auto_action(monkeypatch)
    job = auto_job(duration=None)
    action._auto_job = job
    calls = []
    action._after_auto = lambda: calls.append(1)

    try:
        action._drain_after_auto()

        assert action._after_auto is not None  # the continuation stays pending
        assert action._auto_job is job
        assert action._auto_wait_timer.isActive() is True
        assert calls == []
    finally:
        action._auto_wait_timer.stop()


def test_draining_after_the_automatic_upload_runs_the_continuation(monkeypatch):
    action = auto_action(monkeypatch)
    action._auto_job = None
    calls = []
    action._after_auto = lambda: calls.append(1)
    action._auto_wait_timer.start()

    action._drain_after_auto()

    assert calls == [1]
    assert action._after_auto is None
    assert action._auto_wait_timer.isActive() is False


def test_a_toolbar_click_installs_the_hook_and_stops_the_auto_upload(monkeypatch):
    action = auto_action(monkeypatch)
    job = auto_job(duration=None)
    action._auto_job = job
    calls = []
    monkeypatch.setattr(action, "_install_auto_upload", lambda: calls.append("install"))
    monkeypatch.setattr(action, "_prepare_engine", lambda _settings: False)

    action.review_now()

    assert calls == ["install"]
    assert job.abort.is_set()
    assert action._after_auto == action.review_now


def test_review_rows_stop_the_automatic_upload_first(monkeypatch):
    action = review_action(monkeypatch)

    class FakeDialog:
        def selected_entries(self):
            return [object()]

        def start_task(self, _task):
            pass

    action._review_dialog = FakeDialog()
    action._scan_plan = sample_plan()
    job = auto_job(duration=None)
    action._auto_job = job
    monkeypatch.setattr(action_mod, "start_apply_job", lambda *_args, **_kwargs: "apply-job")

    action._apply_selected()

    assert job.abort.is_set()
    assert action._job is None
    action._on_auto_upload_done(job)
    assert action._job == "apply-job"


def test_a_bulk_action_stops_the_automatic_upload_first(monkeypatch):
    action = make_action(monkeypatch)
    job = auto_job(duration=None)
    action._auto_job = job
    monkeypatch.setattr(action_mod, "start_task_job", lambda *_args, **_kwargs: "task-job")
    monkeypatch.setattr(action, "_show_status", lambda _message: None)

    action._start_task("upload_all")

    assert job.abort.is_set()
    assert action._job is None
    action._on_auto_upload_done(job)
    assert action._job == "task-job"


def test_a_finished_automatic_upload_is_reported_in_the_status_bar(monkeypatch):
    action = auto_action(monkeypatch)
    infos = []
    monkeypatch.setattr(action_mod.QMessageBox, "information", lambda *args: infos.append(args))
    state = FakeState()
    action._auto_state = state
    job = auto_job()
    action._auto_job = job

    action._on_auto_upload_done(job)

    assert infos == []  # a background pass never opens a window or a dialog
    assert state.closed == 1
    assert action._auto_job is None
    assert action._auto_state is None
    assert action.gui.status_bar.messages[-1] == job.result.summary()


def test_a_failed_automatic_upload_is_only_logged(monkeypatch):
    action = auto_action(monkeypatch)
    warnings = []
    monkeypatch.setattr(action_mod.QMessageBox, "warning", lambda *args: warnings.append(args))
    job = auto_job(failed=True, exception=RuntimeError("offline"), result=None)
    action._auto_job = job

    action._on_auto_upload_done(job)

    assert warnings == []
    assert "offline" in action.gui.status_bar.messages[-1]


def test_a_cancelled_automatic_upload_is_not_a_failure(monkeypatch):
    action = auto_action(monkeypatch)
    job = auto_job(failed=True, killed=True, result=None)
    action._auto_job = job

    action._on_auto_upload_done(job)

    assert action.gui.status_bar.messages[-1] == "Automatic OneDrive upload cancelled."


def test_automatic_upload_errors_are_logged_with_the_summary(monkeypatch):
    action = auto_action(monkeypatch)
    result = SyncResult(failed=1, errors=["book: boom"])
    job = auto_job(result=result)
    action._auto_job = job

    action._on_auto_upload_done(job)

    assert action.gui.status_bar.messages[-1] == result.summary()


def test_an_automatic_upload_without_a_result_ends_quietly(monkeypatch):
    action = auto_action(monkeypatch)
    job = auto_job(result=None)
    action._auto_job = job
    before = list(action.gui.status_bar.messages)

    action._on_auto_upload_done(job)

    assert action.gui.status_bar.messages == before
    assert action._auto_job is None


def test_a_late_automatic_callback_is_ignored(monkeypatch):
    action = auto_action(monkeypatch)
    action._auto_job = "current"

    action._on_auto_upload_done(auto_job())
    action._on_auto_upload_done(None)

    assert action._auto_job == "current"


def test_an_empty_batch_does_nothing(monkeypatch):
    action = auto_action(monkeypatch)
    started = auto_job_recorder(monkeypatch, action)

    action._upload_new_books()

    assert started == []
    assert action._auto_job is None
    assert action._auto_timer.isActive() is False


def test_a_callback_without_a_job_ends_quietly(monkeypatch):
    action = auto_action(monkeypatch)

    action._on_auto_upload_done(None)

    assert action._auto_job is None
    assert action._auto_state is None


def test_an_open_review_window_is_scanned_again(monkeypatch):
    action = auto_action(monkeypatch)
    started = []
    monkeypatch.setattr(action, "_start_scan", lambda: started.append(1))
    action._review_dialog = object()
    action._engine = object()

    action._auto_job = job = auto_job()
    action._on_auto_upload_done(job)
    assert started == [1]

    # A manual job is running: the window refreshes with that job's own pass.
    started.clear()
    action._auto_job = job
    action._job = object()
    action._on_auto_upload_done(job)
    assert started == []


def test_a_finished_automatic_job_is_released(monkeypatch):
    action = auto_action(monkeypatch)
    action._auto_state = FakeState()
    running = auto_job(duration=None)

    action._auto_job = running
    action._clear_finished_auto_job()
    assert action._auto_job is running

    action._auto_job = auto_job()
    action._clear_finished_auto_job()
    assert action._auto_job is None
    assert action._auto_state is None


def test_prepare_auto_engine_builds_a_private_engine(monkeypatch, tmp_path):
    action = make_action(monkeypatch)
    logged = []
    state_path = str(tmp_path / "state.sqlite")
    monkeypatch.setattr(action_mod, "configure_logging", lambda debug: logged.append(debug))
    monkeypatch.setattr(action_mod, "default_state_path", lambda **_kwargs: state_path)

    assert action._prepare_auto_engine(Settings(client_id="client", debug=True)) is True

    assert logged == [True]
    assert action._auto_state.path == state_path
    assert action._auto_engine.state is action._auto_state
    assert action._auto_library is not None
    assert action._state is None  # the manual state is never touched

    action._close_auto_state()
    assert action._auto_state is None
    assert action._auto_engine is None
    assert action._auto_library is None


def test_prepare_auto_engine_reports_nothing(monkeypatch):
    action = make_action(monkeypatch)
    warnings = []
    monkeypatch.setattr(action_mod.QMessageBox, "warning", lambda *args: warnings.append(args))
    monkeypatch.setattr(action_mod, "CalibreLibrary", lambda _gui: 1 / 0)

    assert action._prepare_auto_engine(Settings(client_id="c")) is False

    assert warnings == []
    assert action._auto_state is None


def test_closing_the_automatic_state_survives_a_dead_database(monkeypatch):
    action = make_action(monkeypatch)

    class BrokenState:
        def close(self):
            raise RuntimeError("already closed")

    action._auto_state = BrokenState()

    action._close_auto_state()

    assert action._auto_state is None


def test_library_changed_rebinds_the_watcher_and_settings_profile(monkeypatch):
    action = auto_action(monkeypatch)
    old_watcher = action._auto_watcher
    old_identity = action._library_id
    action.gui.current_db.library_path = "D:/Another Library"

    action.library_changed(None)

    assert action._library_id != old_identity
    assert not old_watcher._listening
    assert action._auto_watcher is not old_watcher
    assert action._auto_watcher._api is action.gui.current_db.new_api
    assert action._after_auto is None


def test_library_changed_rejects_an_open_review_window(monkeypatch):
    action = review_action(monkeypatch)
    state = action._state
    dialog = ReviewDialog()
    action._review_dialog = dialog
    rejected = []
    monkeypatch.setattr(dialog, "reject", lambda: rejected.append(1))

    action.library_changed(None)

    assert rejected == [1]
    assert state.closed == 1
    assert action._state is None


def test_shutting_down_stops_watching(monkeypatch):
    cache = FakeCache()
    action = auto_action(monkeypatch, api=cache)
    action._auto_queue.add(1)
    action._auto_timer.start()

    action.shutting_down()

    assert action._auto_watcher is None
    assert cache.removed
    assert not action._auto_queue
    assert action._auto_timer.isActive() is False


# -- shutdown and library switches while a job owns the state -----------------


def test_shutting_down_leaves_a_running_sync_state_alone(monkeypatch):
    action = auto_action(monkeypatch)
    state = FakeState()
    action._state = state
    job = auto_job(duration=None)
    action._job = job

    action.shutting_down()

    # The running job's own completion callback releases the state.
    assert state.closed == 0
    action._job = None
    action.shutting_down()


def test_library_changed_keeps_the_state_while_a_job_runs(monkeypatch):
    cache = FakeCache()
    action = auto_action(monkeypatch, api=cache)
    state = FakeState()
    action._state = state
    job = auto_job(duration=None)
    action._job = job

    action.library_changed(None)

    # The running job is aborted, but its callback releases the old state.
    assert state.closed == 0
    assert job.abort.is_set()
    action._job = None
    action.shutting_down()


def test_a_second_deferral_does_not_restart_the_watchdog(monkeypatch):
    action = auto_action(monkeypatch)
    action._auto_job = auto_job(duration=None)
    action._auto_wait_timer.start()
    calls = []

    assert action._defer_until_auto_finishes(lambda: calls.append(1)) is True
    assert calls == []
    assert action._auto_wait_timer.isActive()
    action._auto_wait_timer.stop()


# -- flow helpers --------------------------------------------------------------


def test_the_folder_label_takes_the_first_usable_part():
    assert action_mod._folder_label("/Books", "Name", "id") == "/Books"
    assert action_mod._folder_label("", "Name", "id") == "Name"
    assert action_mod._folder_label("", "", "id") == "id"
    assert action_mod._folder_label("", "", "") == ""


def test_a_folder_without_a_drive_is_not_configured(monkeypatch):
    action = make_action(monkeypatch)

    assert action._configured_folder(Settings(client_id="c", drive_id="drive")) is None
    assert action._configured_folder(Settings(client_id="c", folder_id="folder")) is None
    folder = action._configured_folder(Settings(client_id="c", drive_id="d", folder_id="f"))
    assert folder is not None and folder.drive_id == "d" and folder.item_id == "f"


def test_folder_questions_without_a_window_just_use_calibre(monkeypatch):
    action = review_action(monkeypatch)
    asked = []
    monkeypatch.setattr(action_mod.QMessageBox, "question", lambda *args: asked.append(args))
    action._review_dialog = None

    action._offer_folder_adoption()
    action._offer_fresh_upload(action._engine.settings)

    assert len(asked) == 2
    assert asked[0][0] is action.gui
    assert asked[1][0] is action.gui


def test_folder_questions_belong_on_the_open_window(monkeypatch):
    action = review_action(monkeypatch)
    asked = []
    monkeypatch.setattr(action_mod.QMessageBox, "question", lambda *args: asked.append(args))
    action._review_dialog = dialog = ReviewDialog()

    action._offer_folder_adoption()
    action._offer_fresh_upload(action._engine.settings)

    assert asked[0][0] is dialog
    assert asked[1][0] is dialog


def test_an_index_check_with_another_graph_error_is_not_a_missing_folder(monkeypatch):
    action = review_action(monkeypatch)
    action._job = index_job(None, failed=True, error=GraphError(500, "server hiccup"))

    action._on_index_checked(action._job)

    assert "server hiccup" in action.gui.status_bar.messages[-1]
    assert action._state is None


def test_an_index_check_failure_without_an_error_names_it_unknown(monkeypatch):
    action = review_action(monkeypatch)
    action._job = index_job(None, failed=True)

    action._on_index_checked(action._job)

    assert "Unknown error" in action.gui.status_bar.messages[-1]
    assert action._state is None


def test_a_configured_library_without_a_sign_in_still_asks(monkeypatch):
    action = make_action(monkeypatch)
    configured = Settings(client_id="c", drive_id="d", folder_id="f")
    calls = []

    def load():
        calls.append(1)
        return configured

    monkeypatch.setattr(action_mod, "load_settings", load)
    monkeypatch.setattr(action_mod, "is_configured", lambda settings: bool(settings.folder_id))
    monkeypatch.setattr(action_mod, "get_refresh_token", lambda: "")
    dialogs = []
    monkeypatch.setattr(action, "open_config", lambda: dialogs.append(1) or True)

    assert action._settings_for() is None
    assert dialogs == [1]


def test_rebinding_without_an_engine_leaves_the_new_state_in_place(monkeypatch, tmp_path):
    action = make_action(monkeypatch)

    class RecordingStateStore:
        def __init__(self, path):
            self.path = path
            self.closed = 0

        def close(self):
            self.closed += 1

    monkeypatch.setattr(action_mod, "StateStore", RecordingStateStore)
    monkeypatch.setattr(
        action_mod,
        "default_state_path",
        lambda **kwargs: str(tmp_path / f"{kwargs['folder_id']}.sqlite"),
    )
    old = RecordingStateStore("old.sqlite")
    action._library_id = "library-a"
    action._state = old
    action._engine = None
    settings = Settings(client_id="c", drive_id="d2", folder_id="f2")

    assert action._rebind_destination(settings) is True

    assert action._state.path == str(tmp_path / "f2.sqlite")
    assert action._engine is None  # there is nothing to rebind
    assert old.closed == 1


# -- automatic upload of newly added books ------------------------------------


def test_automatic_upload_stays_off_without_a_folder(monkeypatch):
    action = auto_action(monkeypatch)
    monkeypatch.setattr(action_mod, "load_settings", lambda: Settings(auto_upload_new_books=True))

    assert action._auto_upload_enabled() is False


def test_automatic_upload_stays_off_without_a_sign_in(monkeypatch):
    action = auto_action(monkeypatch, token="")
    monkeypatch.setattr(action_mod, "load_settings", lambda: auto_settings())

    assert action._auto_upload_enabled() is False


def test_a_watcher_from_another_library_is_ignored(monkeypatch):
    action = auto_action(monkeypatch)
    stale = types.SimpleNamespace()  # never the installed watcher

    action._on_watcher_books(stale, [5])

    assert not action._auto_queue


def test_the_batch_waits_while_the_automatic_upload_runs(monkeypatch):
    action = auto_action(monkeypatch)
    started = auto_job_recorder(monkeypatch, action)
    action._auto_queue.add(3)
    action._auto_job = auto_job(duration=None)

    try:
        action._upload_new_books()

        assert started == []
        assert len(action._auto_queue) == 1
        assert action._auto_timer.isActive()
    finally:
        action._auto_timer.stop()


def test_a_pending_continuation_runs_instead_of_a_rescan(monkeypatch):
    action = auto_action(monkeypatch)
    started = []
    monkeypatch.setattr(action, "_start_scan", lambda: started.append(1))
    action._review_dialog = object()
    action._engine = object()
    pending_calls = []
    action._after_auto = lambda: pending_calls.append(1)
    action._auto_job = job = auto_job()

    action._on_auto_upload_done(job)

    assert started == []
    assert pending_calls == [1]
    assert action._after_auto is None


def test_the_window_is_not_refreshed_without_an_engine(monkeypatch):
    action = auto_action(monkeypatch)
    started = []
    monkeypatch.setattr(action, "_start_scan", lambda: started.append(1))
    action._review_dialog = object()
    action._engine = None
    action._auto_job = job = auto_job()

    action._on_auto_upload_done(job)

    assert started == []


def test_an_automatic_failure_without_an_error_is_reported_as_unknown(monkeypatch):
    action = auto_action(monkeypatch)
    job = auto_job(failed=True, exception="", result=None)
    action._auto_job = job

    action._on_auto_upload_done(job)

    assert "Unknown error" in action.gui.status_bar.messages[-1]


# -- callbacks and task flow ---------------------------------------------------


def test_a_failed_scan_without_an_error_names_it_unknown(monkeypatch):
    action = review_action(monkeypatch)
    warnings = []
    monkeypatch.setattr(action_mod.QMessageBox, "warning", lambda *args: warnings.append(args))
    action._on_scan_done(types.SimpleNamespace(failed=True, exception=None))

    assert "Unknown error" in warnings[0][2]
    assert action._state is None


def test_a_failed_task_without_an_error_is_reported_as_unknown(monkeypatch):
    action = task_action(monkeypatch)
    monkeypatch.setattr(action_mod.QMessageBox, "information", lambda *args: None)

    run_task(action, failed=True)

    assert "Unknown error" in action.gui.status_bar.messages[-1]


def test_a_failed_apply_without_an_error_is_reported_as_unknown(monkeypatch):
    action = task_action(monkeypatch)
    monkeypatch.setattr(action_mod.QMessageBox, "information", lambda *args: None)
    job = types.SimpleNamespace(failed=True, exception="", result=None)
    action._job = job

    action._on_job_done(job)

    assert "Unknown error" in action.gui.status_bar.messages[-1]


def test_a_custom_task_status_is_shown(monkeypatch):
    action = make_action(monkeypatch)
    shown = []
    monkeypatch.setattr(action_mod, "start_task_job", lambda *_args, **_kwargs: "job")
    monkeypatch.setattr(action, "_show_status", lambda message: shown.append(message))

    action._start_task("upload_all", "Uploading right now…")

    assert shown == ["Uploading right now…"]


def test_closing_the_window_without_a_plan_shows_no_summary(monkeypatch):
    action = review_action(monkeypatch)
    dialog = ReviewDialog()
    action._review_dialog = dialog
    action._scan_plan = None
    action._scan_finished = True
    before = list(action.gui.status_bar.messages)

    action._finish_review(dialog, True)

    assert action.gui.status_bar.messages == before
    assert action._state is None


def test_an_unknown_bulk_action_starts_nothing(monkeypatch):
    action = review_action(monkeypatch)
    started = []
    monkeypatch.setattr(action, "_start_task", lambda _task: started.append(1))

    action._on_bulk_request("bogus")

    assert started == []


def test_a_cancelled_clear_backup_keeps_the_identifiers(monkeypatch):
    action = task_action(monkeypatch, "clear_backup")
    action._next_task = "upload_all"
    library = action._library
    started = []
    monkeypatch.setattr(action, "_start_task", lambda _task: started.append(1))
    monkeypatch.setattr(action_mod.QMessageBox, "information", lambda *args: None)

    run_task(action, result=SyncResult(cancelled=True))

    assert library.cleared == 0
    assert started == []


def test_the_identifiers_survive_when_the_library_is_gone(monkeypatch):
    action = task_action(monkeypatch, "clear_backup")
    action._library = None
    monkeypatch.setattr(action_mod.QMessageBox, "information", lambda *args: None)

    run_task(action, result=SyncResult(deleted=4))

    # A missing library cannot be swept; the summary is still reported.
    assert action._state is None


def test_plan_links_only_persist_fully_matched_entries(monkeypatch):
    action = review_action(monkeypatch)
    matched = ReconcileEntry(
        key="book:1",
        status="matched",
        local=LocalBook(book_id=1, title="T"),
        remote=RemoteItem(id="r", name="n", drive_id="drive"),
    )
    without_local = ReconcileEntry(key="book:2", status="matched", remote=matched.remote)
    without_remote = ReconcileEntry(
        key="book:3", status="matched", local=LocalBook(book_id=3, title="T3")
    )
    upload = ReconcileEntry(key="book:4", status="upload", local=LocalBook(book_id=4, title="T4"))

    action._persist_plan_links(
        ReconcilePlan(entries=[matched, without_local, without_remote, upload])
    )

    assert [link.book_id for link in action._state.links] == [1]
    assert action._library.identifiers == [(1, "onedrive", "r")]


def test_plan_links_survive_a_missing_state(monkeypatch):
    action = review_action(monkeypatch)
    matched = ReconcileEntry(
        key="book:1",
        status="matched",
        local=LocalBook(book_id=1, title="T"),
        remote=RemoteItem(id="r", name="n", drive_id="drive"),
    )
    action._state = None

    action._persist_plan_links(ReconcilePlan(entries=[matched]))

    assert action._library.identifiers == [(1, "onedrive", "r")]


def test_store_link_falls_back_to_an_empty_value(monkeypatch):
    action = make_action(monkeypatch)
    library = FakeLibrary()
    action._library = library

    action._store_link(BookLink(4, "drive", ""))

    assert library.identifiers == [(4, "onedrive", "")]


def test_the_engine_links_books_through_the_captured_library(monkeypatch, tmp_path):
    action = make_action(monkeypatch)
    state_path = str(tmp_path / "state.sqlite")
    monkeypatch.setattr(action_mod, "configure_logging", lambda _debug: None)
    monkeypatch.setattr(action_mod, "default_state_path", lambda **_kwargs: state_path)
    calls = []

    class RecordingApi:
        def set_identifiers(self, book_id, identifiers):
            calls.append((book_id, dict(identifiers)))

    action.gui.current_db.new_api = RecordingApi()

    _state, _library, linker, _engine = action._build_engine(Settings(client_id="client"))

    linker(BookLink(1, "drive", "item", web_url="https://onedrive.test/1"))
    linker(BookLink(2, "drive", "item-2"))
    linker(BookLink(3, "drive", ""))

    assert calls == [
        (1, {"onedrive": "https://onedrive.test/1"}),
        (2, {"onedrive": "item-2"}),
        (3, {}),  # nothing left to link: the identifier is dropped
    ]
