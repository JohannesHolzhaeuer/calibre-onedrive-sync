"""Large-library regression and opt-in performance measurements."""

from __future__ import annotations

import json
import os
import time

import pytest

from onedrive_sync.common.config import Settings
from onedrive_sync.common.index import INDEX_FILENAME
from onedrive_sync.common.models import RemoteItem
from onedrive_sync.common.reconcile import LocalBook, build_reconcile_plan


def _scale_data(count: int):
    books = [
        LocalBook(book_id=number, title=f"Book {number}", authors="Author", formats=("epub",))
        for number in range(1, count + 1)
    ]
    remotes = [
        RemoteItem(
            id=f"remote-{number}",
            name=f"Author - Book {number} ({number}).epub",
            drive_id="drive",
        )
        for number in range(1, count + 1)
    ]
    return books, remotes


def test_export_filename_matching_does_not_invoke_fuzzy_pair_scoring(monkeypatch):
    books, remotes = _scale_data(1000)

    def unexpected_pair(*_args):
        raise AssertionError("plugin-generated names should use the linear direct-id path")

    import onedrive_sync.common.reconcile as reconcile

    monkeypatch.setattr(reconcile, "match_score", unexpected_pair)
    plan = build_reconcile_plan(books, remotes)
    assert len(plan.entries) == 1000
    assert {entry.status for entry in plan.entries} == {"matched"}


def test_large_upload_batches_full_index_writes_but_forces_the_last_one(tmp_path):
    from test_sync import FakeGraph, FakeLibrary, _local_book, make_engine

    graph = FakeGraph()
    library = FakeLibrary()
    for book_id in range(1, 77):
        _local_book(library, book_id, f"Book {book_id}", "Author")
    settings = Settings(drive_id="drive", folder_id="folder", upload_workers=1)
    engine, state = make_engine(tmp_path, graph, library, settings)

    result = engine.upload_all()

    writes = [payload for name, payload in graph.upload_history if name == INDEX_FILENAME]
    sizes = [len(json.loads(payload)["books"]) for payload in writes]
    assert sizes == [*range(1, 51), 75, 76]
    assert result.exported == 76
    state.close()


@pytest.mark.skipif(
    os.environ.get("ONEDRIVE_SYNC_BENCHMARKS") != "1",
    reason="set ONEDRIVE_SYNC_BENCHMARKS=1 to run slow performance measurements",
)
@pytest.mark.parametrize("count", [1000, 10000, 50000])
def test_print_direct_match_benchmark(count):
    books, remotes = _scale_data(count)
    started = time.monotonic()
    plan = build_reconcile_plan(books, remotes)
    elapsed = time.monotonic() - started
    matched = sum(entry.status == "matched" for entry in plan.entries)
    print(f"\n{count} direct matches: {elapsed:.3f}s")
    assert matched == count
