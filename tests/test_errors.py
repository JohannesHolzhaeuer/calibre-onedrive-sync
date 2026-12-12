"""Behaviour of the typed plugin errors.

The MC/DC measurement excludes these decisions by analysis (see
CONTRIBUTING.md → "MC/DC"): a constant fallback can never be proven to
independently affect its decision. The behaviour itself is still asserted here.
"""

from __future__ import annotations

from onedrive_sync.common.errors import GraphError, write_error_report


def test_graph_error_uses_the_given_message(tmp_path):
    assert str(GraphError(404, "itemNotFound")) == "itemNotFound"


def test_graph_error_builds_a_message_when_none_is_given(tmp_path):
    assert str(GraphError(404, "")) == "Microsoft Graph error (HTTP 404)"


def test_write_error_report_writes_summary_and_numbered_errors(tmp_path):
    path = tmp_path / "report.txt"
    write_error_report(str(path), "2 uploads failed.", ["one", "two"])
    assert path.read_text(encoding="utf-8") == ("2 uploads failed.\n\n1. one\n2. two\n")


def test_write_error_report_tolerates_empty_summary(tmp_path):
    path = tmp_path / "report.txt"
    write_error_report(str(path), "", [])
    assert path.read_text(encoding="utf-8") == "\n\n"
