"""Review dialog: show how local books and OneDrive files were matched.

The dialog opens as soon as the toolbar button is clicked and fills in while the
scan runs: local books appear first, then their OneDrive counterpart, and rows
move from "download" to "matched" as remote ebook metadata is read. Nothing is
uploaded, downloaded or deleted until Apply is pressed.
"""

from __future__ import annotations

from dataclasses import replace

from qt.core import (
    QComboBox,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QProgressBar,
    QPushButton,
    Qt,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    pyqtSignal,
)

from ..common.errors import write_error_report
from ..common.i18n import _
from ..common.reconcile import ReconcileEntry, ReconcilePlan


def _status_label(status: str) -> str:
    if status == "matched":
        return _("Already linked")
    if status == "upload":
        return _("Upload to OneDrive")
    if status == "upload_update":
        return _("Upload calibre changes")
    if status == "remote_changed":
        return _("Replace with OneDrive version")
    if status == "conflict":
        return _("Conflict – choose a version")
    if status == "download":
        return _("Download to calibre")
    if status == "duplicate":
        return _("Delete OneDrive duplicate")
    if status == "deleted":
        return _("Deleted from OneDrive")
    if status == "local_only":
        return _("No supported format")
    if status == "checking":
        return _("Checking…")
    return status


def _entry_details(entry: ReconcileEntry) -> str:
    if entry.status == "matched":
        # A matched row always carries the file it was matched with.
        return entry.remote.web_url or entry.note
    return entry.note


def _stable_key(entry: ReconcileEntry) -> str:
    """Key that survives a rebuild (entry keys change when a row is matched)."""
    if entry.status in {"download", "duplicate"}:
        # Both statuses always name the remote file they came from.
        return f"remote:{entry.remote.drive_id}:{entry.remote.id}"
    if entry.local is not None:
        return f"book:{entry.local.book_id}"
    return entry.key


class ReviewDialog(QDialog):
    """List the reconciliation plan live and collect the user's selection."""

    #: A bulk action was requested; the window stays open and shows its progress.
    bulk_requested = pyqtSignal(str)

    def __init__(self, plan: ReconcilePlan | None = None, parent=None) -> None:
        super().__init__(parent)
        self.plan = plan if plan is not None else ReconcilePlan(entries=[])
        self._items: dict[str, QTreeWidgetItem] = {}
        self._resolutions: dict[str, QComboBox] = {}
        #: Checkbox state by stable key, so a live update never loses the
        #: user's ticks or unticks.
        self._checked: dict[str, bool] = {}
        self._scanning = False
        #: Name of the bulk action currently running in this window.
        self._task = ""
        #: Latest progress line from the scan; kept across plan snapshots so the
        #: status does not fall back to a generic "checking" message.
        self._progress_message = ""
        self._filter_text = ""
        self._filter_status = ""
        self._failed_keys: set[str] = set()
        self._error_summary = ""
        self._error_details: list[str] = []
        #: Which bulk action the user asked for ("" / "apply" / "upload_all" / …).
        self._action = ""
        self._build_ui()
        self.set_plan(self.plan)

    # -- construction -------------------------------------------------------

    def _build_ui(self) -> None:
        self.setWindowTitle(_("OneDrive Sync – Review matching"))
        # The window is non-modal and can run transfers for hours, so make sure
        # it can be minimized and maximized on every platform.
        self.setWindowFlags(
            self.windowFlags()
            | Qt.WindowType.WindowMinimizeButtonHint
            | Qt.WindowType.WindowMaximizeButtonHint
        )
        self.resize(1100, 620)
        layout = QVBoxLayout(self)

        self.context = QLabel("")
        self.context.setWordWrap(True)
        layout.addWidget(self.context)

        self.status = QLabel("")
        self.status.setWordWrap(True)
        layout.addWidget(self.status)

        self.progress = QProgressBar()
        self.progress.setRange(0, 100)  # 0-100%, fed by set_progress()
        self.progress.setValue(0)
        self.progress.setVisible(False)
        layout.addWidget(self.progress)

        self.index_status = QLabel("")
        self.index_status.setWordWrap(True)
        layout.addWidget(self.index_status)

        self.hint = QLabel(
            _(
                "Matched books are linked in their calibre metadata. Ticked uploads "
                "and downloads run when you click Apply. Deleting a duplicate moves "
                "the OneDrive file to the recycle bin."
            )
        )
        self.hint.setWordWrap(True)
        layout.addWidget(self.hint)

        filters = QHBoxLayout()
        self.search = QLineEdit()
        self.search.setPlaceholderText(_("Search book, filename or details…"))
        self.search.textChanged.connect(self._on_search_changed)
        filters.addWidget(self.search, 1)
        self.status_filter = QComboBox()
        self.status_filter.addItem(_("All actions"), "")
        for status, label in (
            ("conflict", _("Conflicts")),
            ("upload", _("New uploads")),
            ("upload_update", _("calibre updates")),
            ("download", _("New downloads")),
            ("remote_changed", _("OneDrive updates")),
            ("matched", _("Already linked")),
            ("duplicate", _("Duplicates")),
            ("local_only", _("No syncable format")),
            ("checking", _("Still checking")),
            ("deleted", _("Deleted")),
        ):
            self.status_filter.addItem(label, status)
        self.status_filter.currentIndexChanged.connect(self._on_status_filter_changed)
        filters.addWidget(self.status_filter)
        layout.addLayout(filters)

        self.tree = QTreeWidget()
        self.tree.setSortingEnabled(True)
        self.tree.setHeaderLabels(
            [
                "",
                _("Action"),
                _("calibre book"),
                _("OneDrive file"),
                _("Details"),
                _("Transfer"),
                _("Choice"),
            ]
        )
        self.tree.setRootIsDecorated(False)
        layout.addWidget(self.tree)

        buttons = QHBoxLayout()
        self.select_all_button = QPushButton(_("Select all"))
        self.select_all_button.clicked.connect(lambda: self._set_all(True))
        self.select_none_button = QPushButton(_("Select none"))
        self.select_none_button.clicked.connect(lambda: self._set_all(False))
        buttons.addWidget(self.select_all_button)
        buttons.addWidget(self.select_none_button)
        buttons.addSpacing(16)

        self.upload_all_button = QPushButton(_("Upload all"))
        self.upload_all_button.setToolTip(
            _("Upload every book and write the calibre index into the folder.")
        )
        self.upload_all_button.clicked.connect(lambda: self._request("upload_all"))
        buttons.addWidget(self.upload_all_button)

        self.download_all_button = QPushButton(_("Download all"))
        self.download_all_button.setToolTip(
            _(
                "Import every OneDrive book without matching. Duplicates are added "
                "as well; clean them up afterwards with calibre's Find Duplicates plugin."
            )
        )
        self.download_all_button.clicked.connect(lambda: self._request("download_all"))
        buttons.addWidget(self.download_all_button)

        self.rebuild_index_button = QPushButton(_("Rebuild index"))
        self.rebuild_index_button.setToolTip(
            _("Link matched files and rebuild the index without uploading or deleting books.")
        )
        self.rebuild_index_button.clicked.connect(lambda: self._request("rebuild_index"))
        buttons.addWidget(self.rebuild_index_button)

        self.clear_backup_button = QPushButton(_("Clear backup"))
        self.clear_backup_button.setToolTip(
            _("Delete every item directly in the selected OneDrive folder after a confirmation.")
        )
        self.clear_backup_button.clicked.connect(self._request_clear_backup)
        buttons.addWidget(self.clear_backup_button)

        buttons.addStretch(1)

        self.retry_failed_button = QPushButton(_("Retry failed"))
        self.retry_failed_button.setToolTip(_("Select only the failed rows and apply them again."))
        self.retry_failed_button.clicked.connect(self._retry_failed)
        buttons.addWidget(self.retry_failed_button)
        self.save_errors_button = QPushButton(_("Save error report…"))
        self.save_errors_button.clicked.connect(self._save_error_report)
        buttons.addWidget(self.save_errors_button)

        self.cancel_button = QPushButton(_("Cancel"))
        self.cancel_button.clicked.connect(self.reject)
        buttons.addWidget(self.cancel_button)
        self.apply_button = QPushButton(_("Apply"))
        self.apply_button.clicked.connect(lambda: self._request("apply"))
        self.apply_button.setEnabled(False)
        buttons.addWidget(self.apply_button)
        layout.addLayout(buttons)

    def set_context(self, *, library: str, account: str, folder: str) -> None:
        """Keep the sync source, identity and destination visible."""
        if not library:
            library = _("Calibre library")
        if not account:
            account = _("Microsoft account")
        if not folder:
            folder = _("Not selected")
        self.context.setText(
            _("Library: {library}  |  Account: {account}  |  OneDrive: {folder}").format(
                library=library, account=account, folder=folder
            )
        )

    def _on_search_changed(self, text) -> None:
        text = str(text) if text else ""
        self._filter_text = text.strip().casefold()
        self._apply_filter()

    def _on_status_filter_changed(self, _index) -> None:
        data = self.status_filter.currentData()
        self._filter_status = str(data) if data else ""
        self._apply_filter()

    def _apply_filter(self) -> None:
        if not hasattr(self, "tree"):
            return
        for entry in self.plan.entries:
            item = self._items.get(entry.key)
            if item is None:
                continue
            haystack = " ".join(
                (
                    entry.display(),
                    entry.remote.name if entry.remote is not None else "",
                    entry.note,
                    _status_label(entry.status),
                )
            ).casefold()
            hidden = bool(self._filter_status and entry.status != self._filter_status) or (
                bool(self._filter_text) and self._filter_text not in haystack
            )
            item.setHidden(hidden)

    # -- live scan ----------------------------------------------------------

    def start_scanning(self, message: str = "") -> None:
        """Switch the window into its "scanning" state (Apply disabled)."""
        self._scanning = True
        self._progress_message = ""
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.progress.setVisible(True)
        self.select_all_button.setEnabled(False)
        self.select_none_button.setEnabled(False)
        if not message:
            message = _("Scanning OneDrive… the list fills in as books are found.")
        self.status.setText(message)
        self.index_status.setText(_("Checking for a calibre index in OneDrive…"))
        self._refresh_buttons()

    def set_progress(self, fraction: float, message: str = "") -> None:
        """Show how far the scan is; the bar never moves backwards."""
        try:
            value = int(round(max(0.0, min(1.0, float(fraction))) * 100))
        except (TypeError, ValueError):
            value = 0
        self.progress.setValue(max(self.progress.value(), value))
        if message:
            self._progress_message = message
            if self._busy():
                self.status.setText(message)

    def set_plan(self, plan: ReconcilePlan, phase: str = "") -> None:
        """Replace the rows with a newer scan snapshot, keeping the ticks."""
        self._remember_checks()
        self.plan = plan
        current = {entry.key for entry in plan.entries}
        for key, item in list(self._items.items()):
            if key in current:
                continue
            index = self.tree.indexOfTopLevelItem(item)
            if index >= 0:
                self.tree.takeTopLevelItem(index)
            del self._items[key]
            self._resolutions.pop(key, None)
        for position, entry in enumerate(plan.entries):
            item = self._items.get(entry.key)
            if item is None:
                self._add_entry(entry, position=position)
                continue
            self._update_item(item, entry)
            if self.tree.topLevelItem(position) is not item:
                index = self.tree.indexOfTopLevelItem(item)
                if index >= 0:
                    self.tree.takeTopLevelItem(index)
                    self.tree.insertTopLevelItem(position, item)
        self._apply_filter()
        if self._busy():
            # A running scan or transfer owns the status line; the progress
            # message is the live one, so it wins over the phase text.
            message = self._progress_message
            if not message:
                message = self._progress_text(phase)
            self.status.setText(message)
        else:
            self.status.setText(plan.summary())
        if phase not in {"library", "listing"}:
            self.index_status.setText(self._index_text(plan))
        self._refresh_buttons()

    def finish_scan(self, plan: ReconcilePlan) -> None:
        """Show the final plan and enable Apply."""
        self._scanning = False
        self._progress_message = ""
        self.progress.setValue(100)
        self.progress.setVisible(False)
        self.set_plan(plan, phase="final")
        self.select_all_button.setEnabled(True)
        self.select_none_button.setEnabled(True)
        self.status.setText(plan.summary())

    def set_cancelled(self, message: str) -> None:
        """Report a cancelled scan without offering the actions."""
        self._stop_scanning(message)

    def set_failed(self, message: str) -> None:
        """Report a failed scan without offering the actions."""
        self._stop_scanning(message)

    def _stop_scanning(self, message: str) -> None:
        self._scanning = False
        self._progress_message = ""
        self.progress.setVisible(False)
        self.select_all_button.setEnabled(True)
        self.select_none_button.setEnabled(True)
        self.status.setText(message)
        self._refresh_buttons()

    def _progress_text(self, phase: str) -> str:
        counts = self.plan.counts()
        if phase == "listing":
            return _("Listing OneDrive… {files} file(s) found so far.").format(
                files=len(self.plan.remote_items)
            )
        if phase == "transfer":
            return _("Transferring… {done} of {total} row(s) done.").format(
                done=counts.get("matched", 0) + counts.get("deleted", 0),
                total=len(self.plan.entries),
            )
        if phase == "library" or not self.plan.remote_items:
            return _("Found {count} book(s) in your library. Checking OneDrive…").format(
                count=len(self.plan.local_books)
            )
        if phase == "metadata":
            return _("Reading book metadata… {matched} matched so far.").format(
                matched=counts.get("matched", 0)
            )
        return f"{self.plan.summary()} " + _("Reading book metadata…")

    def _index_text(self, plan: ReconcilePlan) -> str:
        if plan.index_present:
            return _(
                "The calibre index in this folder maps {count} book(s), so files "
                "are matched by item id instead of by name."
            ).format(count=plan.index_books)
        if plan.remote_items:
            return _(
                "No calibre index was found in this folder, so files are "
                "matched by saved links and metadata. Review the rows, then use "
                "Rebuild index to keep existing files, or Upload all to add missing books."
            )
        return ""

    # -- actions ------------------------------------------------------------

    def action(self) -> str:
        """The bulk action the user picked before closing the window."""
        return self._action

    def accept(self) -> None:
        """Pressing Enter applies the ticked rows; the buttons set their own action."""
        if not self._action:
            self._action = "apply"
        super().accept()

    def _request(self, action: str) -> None:
        """Ask the action to run a bulk job and show its progress here.

        The window stays open: a full-library upload takes minutes to hours, and
        closing the window would hide exactly the progress the user is waiting
        for. The action answers :attr:`bulk_requested`, calls :meth:`start_task`
        and reports back through :meth:`finish_task`.
        """
        if self._busy():
            return
        self._action = action
        self.bulk_requested.emit(action)

    def start_task(self, action: str) -> None:
        """Switch into the "job running" state with a fresh progress bar."""
        self._task = action
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.progress.setVisible(True)
        self.status.setText(self._task_text(action))
        self._refresh_buttons()

    def finish_task(self, message: str) -> None:
        """Leave the "job running" state and show the result summary."""
        self._task = ""
        self._progress_message = ""
        self.progress.setValue(100)
        self.progress.setVisible(False)
        self.status.setText(message)
        self._refresh_buttons()

    def _task_text(self, action: str) -> str:
        """Initial status line of a running bulk action, with the speed suffix."""
        labels = {
            "upload_all": _("Uploading every book to OneDrive"),
            "download_all": _("Downloading every OneDrive book"),
            "rebuild_index": _("Rebuilding the OneDrive index"),
            "clear_backup": _("Deleting the OneDrive backup"),
            "apply": _("Applying the selected rows"),
        }
        return f"{labels.get(action, _('Working on OneDrive'))} · {_('measuring speed…')}"

    def _busy(self) -> bool:
        """True while a scan or a bulk job owns the window."""
        return self._scanning or bool(self._task)

    def _request_clear_backup(self) -> None:
        answer = QMessageBox.question(
            self,
            _("Clear OneDrive backup"),
            _(
                "Delete every item directly in the selected OneDrive folder? "
                "Files go to the OneDrive recycle bin, folders are removed with "
                "their contents, and the plugin forgets them. Afterwards you can "
                "upload every book again."
            ),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer == QMessageBox.StandardButton.Yes:
            self._request("clear_backup")

    # -- rows ---------------------------------------------------------------

    def set_failures(self, keys, summary: str, errors) -> None:
        """Offer row-level retry and the complete diagnostics after a pass."""
        self._failed_keys = {str(key) for key in keys} if keys else set()
        self._error_summary = str(summary) if summary else ""
        self._error_details = [str(error) for error in errors] if errors else []
        self._refresh_buttons()

    def _retry_failed(self) -> None:
        if self._busy() or not self._failed_keys:
            return
        selected = 0
        for entry in self.plan.entries:
            if not entry.selectable:
                continue
            checked = entry.key in self._failed_keys
            self._items[entry.key].setCheckState(
                0, Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked
            )
            self._checked[_stable_key(entry)] = checked
            selected += int(checked)
        if selected:
            self._failed_keys.clear()
            self._request("apply")

    def _save_error_report(self) -> None:
        if not self._error_details:
            return
        result = QFileDialog.getSaveFileName(
            self, _("Save OneDrive error report"), "onedrive-sync-errors.txt", "Text files (*.txt)"
        )
        path = result[0] if isinstance(result, tuple) else result
        if not path:
            return
        try:
            write_error_report(path, self._error_summary, self._error_details)
        except OSError as exc:
            QMessageBox.warning(
                self,
                _("OneDrive Sync"),
                _("Could not save the error report: {error}").format(error=exc),
            )
            return
        self.status.setText(_("Error report saved to {path}").format(path=path))

    @staticmethod
    def _row_text(entry: ReconcileEntry) -> list[str]:
        local = entry.local.display() if entry.local is not None else ""
        remote = entry.remote.name if entry.remote is not None else ""
        return [
            "",
            _status_label(entry.status),
            local,
            remote,
            _entry_details(entry),
            entry.transfer,
            "",
        ]

    def _update_item(self, item: QTreeWidgetItem, entry: ReconcileEntry) -> None:
        for column, text in enumerate(self._row_text(entry)):
            item.setText(column, text)
        if entry.selectable:
            flags = item.flags()
            flags |= Qt.ItemFlag.ItemIsEnabled
            flags |= Qt.ItemFlag.ItemIsSelectable
            flags |= Qt.ItemFlag.ItemIsUserCheckable
            item.setFlags(flags)
            checked = self._checked.get(_stable_key(entry), entry.default_selected)
            item.setCheckState(0, Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked)
        else:
            item.setFlags(Qt.ItemFlag.ItemIsEnabled)
            item.setCheckState(0, Qt.CheckState.Unchecked)
        if entry.status != "conflict":
            self.tree.setItemWidget(item, 6, None)
            self._resolutions.pop(entry.key, None)

    def _add_entry(self, entry: ReconcileEntry, *, position: int | None = None) -> None:
        item = QTreeWidgetItem(self._row_text(entry))
        self._items[entry.key] = item
        if position is None:
            self.tree.addTopLevelItem(item)
        else:
            self.tree.insertTopLevelItem(position, item)
        self._update_item(item, entry)
        if entry.status == "conflict":
            choice = QComboBox()
            choice.addItem(_("Skip until you choose a version"), "")
            choice.addItem(_("Keep calibre and upload"), "upload_update")
            choice.addItem(_("Keep OneDrive and replace calibre"), "remote_changed")
            self.tree.setItemWidget(item, 6, choice)
            self._resolutions[entry.key] = choice

    def _remember_checks(self) -> None:
        for entry in self.plan.entries:
            item = self._items.get(entry.key)
            if item is not None and entry.selectable:
                self._checked[_stable_key(entry)] = item.checkState(0) == Qt.CheckState.Checked

    def _set_all(self, checked: bool) -> None:
        state = Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked
        for entry in self.plan.entries:
            if entry.selectable:
                self._items[entry.key].setCheckState(0, state)
                self._checked[_stable_key(entry)] = checked
        self._refresh_buttons()

    def _refresh_buttons(self) -> None:
        selectable = any(entry.selectable for entry in self.plan.entries)
        idle = not self._busy()
        self.apply_button.setEnabled(bool(idle and selectable))
        self.upload_all_button.setEnabled(idle)
        self.download_all_button.setEnabled(idle)
        self.rebuild_index_button.setEnabled(idle)
        self.clear_backup_button.setEnabled(idle)
        retryable = any(entry.key in self._failed_keys for entry in self.plan.entries)
        self.retry_failed_button.setEnabled(idle and retryable)
        self.save_errors_button.setEnabled(idle and bool(self._error_details))

    # -- result -------------------------------------------------------------

    def selected_entries(self) -> list[ReconcileEntry]:
        """Return the rows whose checkbox is ticked."""
        selected: list[ReconcileEntry] = []
        for entry in self.plan.entries:
            item = self._items.get(entry.key)
            if item is None or not entry.selectable:
                continue
            if item.checkState(0) == Qt.CheckState.Checked:
                if entry.status == "conflict":
                    resolution = self._resolutions.get(entry.key)
                    choice = resolution.currentData() if resolution is not None else ""
                    if choice not in {"upload_update", "remote_changed"}:
                        continue
                    entry = replace(entry, status=choice)
                selected.append(entry)
        return selected
