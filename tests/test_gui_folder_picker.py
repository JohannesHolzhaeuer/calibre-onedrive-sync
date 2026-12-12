"""Tests for the OneDrive folder picker."""

from __future__ import annotations

from qt.core import QDialog, Qt, QTreeWidgetItem

from onedrive_sync.common.models import DriveInfo, FolderRef, RemoteItem
from onedrive_sync.gui import folder_picker
from onedrive_sync.gui.folder_picker import (
    FolderPickerDialog,
    _LoadDrives,
    _LoadFolders,
    open_folder_picker,
)


class FakeGraph:
    def __init__(self) -> None:
        self.drives = [DriveInfo("drive", "OneDrive", owner="Alice")]
        self.fail_drives = False
        self.fail_folders = False
        self.children = {
            ("root", "drive"): [
                RemoteItem("folder", "Books", "drive", is_folder=True),
                RemoteItem("file", "file.epub", "drive"),
            ],
            ("folder", "drive"): [
                RemoteItem("nested", "Nested", "drive", is_folder=True),
            ],
        }

    def list_drives(self):
        if self.fail_drives:
            raise RuntimeError("no drives")
        return list(self.drives)

    def get_root_item(self, drive_id):
        if self.fail_folders:
            raise RuntimeError("no root")
        return RemoteItem("root", "OneDrive", drive_id, is_folder=True)

    def list_children(self, drive_id, folder_id=None):
        if self.fail_folders:
            raise RuntimeError("no folders")
        return list(self.children.get((folder_id, drive_id), []))


def test_load_drives_worker():
    worker = _LoadDrives(FakeGraph())
    loaded = []
    worker.loaded.connect(loaded.append)
    worker.run()
    assert loaded[0][0].id == "drive"

    graph = FakeGraph()
    graph.fail_drives = True
    failed = []
    worker = _LoadDrives(graph)
    worker.failed.connect(failed.append)
    worker.run()
    assert failed == ["no drives"]


def test_load_folders_worker():
    worker = _LoadFolders(FakeGraph(), "drive", None)
    loaded = []
    worker.loaded.connect(loaded.append)
    worker.run()
    assert loaded[0]["root"].id == "root"
    assert loaded[0]["children"][0].name == "Books"

    graph = FakeGraph()
    graph.fail_folders = True
    failed = []
    worker = _LoadFolders(graph, "drive", None)
    worker.failed.connect(failed.append)
    worker.run()
    assert failed == ["no root"]


def test_tree_loads_root_and_expands_folders():
    dialog = FolderPickerDialog(FakeGraph())
    dialog.start()
    dialog._thread.run()
    dialog._thread.run()

    assert dialog.tree.topLevelItemCount() == 1
    root = dialog.tree.topLevelItem(0)
    assert root.text(0) == "OneDrive"
    assert root.childCount() == 1
    assert root.child(0).text(0) == "Books"

    books = root.child(0)
    dialog.tree.expandItem(books)
    dialog._thread.run()
    assert books.childCount() == 1
    assert books.child(0).text(0) == "Nested"


def test_select_existing_folder():
    dialog = FolderPickerDialog(FakeGraph())
    dialog.start()
    dialog._thread.run()
    dialog._thread.run()

    root = dialog.tree.topLevelItem(0)
    books = root.child(0)
    dialog.tree.setCurrentItem(books)
    dialog._select_current()
    assert dialog.selected == FolderRef("drive", "folder", "Books", "/Books")
    assert dialog._result == QDialog.DialogCode.Accepted


def test_select_button_and_initial_folder():
    initial = FolderRef("drive", "folder", "Books", "/Books")
    dialog = FolderPickerDialog(FakeGraph(), initial=initial)
    dialog.start()
    dialog._thread.run()
    dialog._thread.run()
    assert dialog._drive.id == "drive"

    # The configured folder is offered as a one-click entry and preselected.
    current = dialog.tree.topLevelItem(0)
    assert "Current folder: /Books" in current.text(0)
    assert dialog._current_folder() == initial
    assert dialog.select_button.isEnabled() is True

    root = dialog.tree.topLevelItem(1)
    dialog.tree.setCurrentItem(root.child(0))
    assert dialog._current_folder() == FolderRef("drive", "folder", "Books", "/Books")
    assert dialog.select_button.isEnabled() is True


def test_dialog_without_drive():
    graph = FakeGraph()
    graph.drives = []
    dialog = FolderPickerDialog(graph)
    dialog.start()
    dialog._thread.run()
    assert "not available" in dialog.status.text()


def test_a_missing_drives_payload_reports_the_error():
    dialog = FolderPickerDialog(FakeGraph())

    dialog._on_drives_loaded(None)

    assert "not available" in dialog.status.text()


def test_a_drive_without_a_name_or_owner_is_labelled_onedrive():
    graph = FakeGraph()
    graph.drives = [DriveInfo("", "")]
    dialog = FolderPickerDialog(graph)
    dialog.start()
    dialog._thread.run()

    assert dialog.tree.topLevelItem(0).text(0) == "OneDrive"


def test_dialog_load_failure():
    graph = FakeGraph()
    graph.fail_folders = True
    dialog = FolderPickerDialog(graph)
    dialog.start()
    dialog._thread.run()
    dialog._thread.run()
    assert "no root" in dialog.status.text()


def test_dialog_reject():
    dialog = FolderPickerDialog(FakeGraph())
    dialog.reject()
    assert dialog._result == QDialog.DialogCode.Rejected


def test_the_initial_entry_needs_an_item_id():
    dialog = FolderPickerDialog(FakeGraph(), initial=FolderRef("drive", "", "Books", "/Books"))
    dialog.start()
    dialog._thread.run()

    # Without an item id there is no one-click entry, only the drive root.
    assert dialog.tree.topLevelItemCount() == 1
    assert dialog.tree.topLevelItem(0).text(0) == "OneDrive - Alice"


def test_the_initial_entry_needs_a_drive():
    dialog = FolderPickerDialog(
        FakeGraph(), initial=FolderRef("drive", "folder", "Books", "/Books")
    )
    dialog._drive = None

    assert dialog._initial_node() is None


def test_the_initial_entry_falls_back_to_the_selected_drive():
    dialog = FolderPickerDialog(FakeGraph(), initial=FolderRef("", "folder", "Books", "/Books"))
    dialog.start()
    dialog._thread.run()
    folder = dialog.tree.topLevelItem(0).data(0, Qt.ItemDataRole.UserRole)

    assert folder.drive_id == "drive"


def test_the_initial_entry_keeps_a_drive_that_has_no_id():
    dialog = FolderPickerDialog(FakeGraph(), initial=FolderRef("", "folder", "Books", "/Books"))
    dialog._drive = DriveInfo("", "")

    folder = dialog._initial_node().data(0, Qt.ItemDataRole.UserRole)

    assert folder.drive_id == ""


def test_load_children_without_a_drive_does_nothing():
    dialog = FolderPickerDialog(FakeGraph())
    item = QTreeWidgetItem(["Root"])

    dialog._load_children(item, None)

    assert dialog._thread is None
    assert dialog._loading == set()
    assert item.childCount() == 0


def test_load_children_ignores_duplicate_requests():
    dialog = FolderPickerDialog(FakeGraph())
    dialog.start()
    dialog._thread.run()
    root = dialog.tree.topLevelItem(0)
    loading_worker = dialog._thread
    assert "root" in dialog._loading

    # Already loading: a second expansion must not start another worker.
    dialog._load_children(root, None)
    assert dialog._thread is loading_worker

    dialog._thread.run()
    assert "root" in dialog._loaded
    assert dialog._loading == set()

    # Already loaded: later expansions reuse the children in the tree.
    dialog._load_children(root, None)
    assert dialog._thread is loading_worker
    assert root.child(0).text(0) == "Books"


def test_children_payload_must_be_a_mapping():
    dialog = FolderPickerDialog(FakeGraph())
    dialog.start()
    dialog._thread.run()
    root = dialog.tree.topLevelItem(0)
    before = root.childCount()

    dialog._on_children_loaded(root, ["not", "a", "payload"])

    assert root.childCount() == before
    assert root.child(0).text(0) == "Loading…"


def test_children_payload_requires_a_folder_ref_parent():
    dialog = FolderPickerDialog(FakeGraph())
    item = QTreeWidgetItem(["Bare"])

    dialog._on_children_loaded(item, {"children": []})

    assert item.childCount() == 0


def test_children_from_another_drive_are_skipped():
    dialog = FolderPickerDialog(FakeGraph())
    dialog.start()
    dialog._thread.run()
    root = dialog.tree.topLevelItem(0)

    dialog._on_children_loaded(
        root,
        {
            "root": RemoteItem("root", "OneDrive", "drive", is_folder=True),
            "children": [
                RemoteItem("other", "Elsewhere", "other-drive", is_folder=True),
                RemoteItem("mine", "Mine", "drive", is_folder=True),
            ],
        },
    )

    # Only the child that belongs to the selected drive is listed.
    assert root.childCount() == 1
    assert root.child(0).text(0) == "Mine"


def test_children_without_a_drive_id_are_kept():
    dialog = FolderPickerDialog(FakeGraph())
    dialog.start()
    dialog._thread.run()
    root = dialog.tree.topLevelItem(0)

    dialog._on_children_loaded(
        root,
        {
            "root": RemoteItem("root", "OneDrive", "drive", is_folder=True),
            "children": [RemoteItem("plain", "Plain", "", is_folder=True)],
        },
    )

    assert root.childCount() == 1
    assert root.child(0).text(0) == "Plain"


def test_children_that_are_not_remote_items_are_skipped():
    dialog = FolderPickerDialog(FakeGraph())
    dialog.start()
    dialog._thread.run()
    root = dialog.tree.topLevelItem(0)

    dialog._on_children_loaded(
        root,
        {
            "root": RemoteItem("root", "OneDrive", "drive", is_folder=True),
            "children": [{"id": "raw"}, RemoteItem("folder", "Books", "drive", is_folder=True)],
        },
    )

    assert root.childCount() == 1
    assert root.child(0).text(0) == "Books"


def test_a_deleted_folder_child_is_skipped():
    dialog = FolderPickerDialog(FakeGraph())
    dialog.start()
    dialog._thread.run()
    root = dialog.tree.topLevelItem(0)

    dialog._on_children_loaded(
        root,
        {
            "root": RemoteItem("root", "OneDrive", "drive", is_folder=True),
            "children": [
                RemoteItem("gone", "Gone", "drive", is_folder=True, deleted=True),
                RemoteItem("keep", "Keep", "drive", is_folder=True),
            ],
        },
    )

    assert root.childCount() == 1
    assert root.child(0).text(0) == "Keep"


def test_a_nameless_root_keeps_the_drive_summary_name():
    dialog = FolderPickerDialog(FakeGraph())
    dialog.start()
    dialog._thread.run()
    root = dialog.tree.topLevelItem(0)

    dialog._on_children_loaded(
        root,
        {
            "root": RemoteItem("root", "", "drive", is_folder=True),
            "children": [],
        },
    )

    assert root.text(0) == "OneDrive - Alice"


def test_children_without_a_list_are_ignored():
    dialog = FolderPickerDialog(FakeGraph())
    dialog.start()
    dialog._thread.run()
    root = dialog.tree.topLevelItem(0)

    dialog._on_children_loaded(root, {"children": None})

    assert root.childCount() == 0


def test_expanding_an_item_without_folder_data_does_nothing():
    dialog = FolderPickerDialog(FakeGraph())
    item = QTreeWidgetItem(["Raw"])

    dialog._on_expanded(item)

    assert dialog._loading == set()


def test_the_select_button_needs_a_real_folder_id():
    dialog = FolderPickerDialog(FakeGraph())
    root_item = QTreeWidgetItem(["Root"])
    root_item.setData(0, Qt.ItemDataRole.UserRole, FolderRef("drive", "", "OneDrive", "/"))
    folder_item = QTreeWidgetItem(["Books"])
    folder_item.setData(
        0, Qt.ItemDataRole.UserRole, FolderRef("drive", "folder", "Books", "/Books")
    )
    dialog.tree.addTopLevelItem(root_item)
    dialog.tree.addTopLevelItem(folder_item)
    dialog.tree.setCurrentItem(root_item)

    assert dialog.select_button.isEnabled() is False

    dialog.tree.setCurrentItem(folder_item)
    assert dialog.select_button.isEnabled() is True


def test_a_current_item_without_payload_is_not_selectable():
    dialog = FolderPickerDialog(FakeGraph())
    item = QTreeWidgetItem(["Raw"])
    dialog.tree.addTopLevelItem(item)
    dialog.tree.setCurrentItem(item)

    assert dialog._current_folder() is None
    assert dialog.select_button.isEnabled() is False


def test_current_folder_without_a_selection():
    dialog = FolderPickerDialog(FakeGraph())

    assert dialog.tree.currentItem() is None
    assert dialog._current_folder() is None


def test_select_current_requires_a_folder_with_an_item_id():
    dialog = FolderPickerDialog(FakeGraph())

    # No current tree item at all.
    dialog._select_current()
    assert dialog.selected is None
    assert dialog._result != QDialog.DialogCode.Accepted

    # A current item whose payload is a folder without an item id.
    root_item = QTreeWidgetItem(["Drive root"])
    root_item.setData(0, Qt.ItemDataRole.UserRole, FolderRef("drive", "", "OneDrive", "/"))
    dialog.tree.addTopLevelItem(root_item)
    dialog.tree.setCurrentItem(root_item)
    dialog._select_current()
    assert dialog.selected is None
    assert dialog._result != QDialog.DialogCode.Accepted


class FakeDialog:
    def __init__(self, graph, parent, *, initial=None) -> None:
        self.selected = initial or FolderRef("drive", "folder", "Books", "/Books")
        self.result = QDialog.DialogCode.Accepted

    def start(self):
        pass

    def exec(self):
        return self.result


def test_open_folder_picker_success(monkeypatch):
    monkeypatch.setattr(folder_picker, "FolderPickerDialog", FakeDialog)
    selected = open_folder_picker(None, FakeGraph())
    assert selected.item_id == "folder"


def test_open_folder_picker_cancelled(monkeypatch):
    class Cancelled(FakeDialog):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.result = QDialog.DialogCode.Rejected

    monkeypatch.setattr(folder_picker, "FolderPickerDialog", Cancelled)
    assert open_folder_picker(None, FakeGraph()) is None
