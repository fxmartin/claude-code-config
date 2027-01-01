# ABOUTME: Issue #1006 — an agent-reported pr_number is verified against the forge before adoption.
# ABOUTME: The controller resolves the CR from feature/<story> first; unverifiable reports are rejected.

from __future__ import annotations

import pytest

from sdlc import build_issue
from sdlc.build import Ledger, _adopt_pr
from sdlc.dispatch import AgentResult
from sdlc.issue_host import ChangeRequest


def _result(**data) -> AgentResult:
    return AgentResult(agent_type="review", data=data, raw="")


def _cr(ref: int, branch: str) -> ChangeRequest:
    return ChangeRequest(host="github", ref=str(ref), source_branch=branch, state="open")


@pytest.fixture
def ledger_run(tmp_path):
    ledger = Ledger(tmp_path / "ledger.db")
    ledger.init()
    return ledger, ledger.run_create("issue-995", "fix")


def _warns(ledger, run_id):
    return [e["message"] for e in ledger.recent_events(run_id, limit=50) if e["level"] == "warn"]


def test_branch_lookup_beats_reported_issue_number(ledger_run, monkeypatch) -> None:
    """The 2026-12-31 incident: PR #1005 exists, the reviewer reported issue 995."""
    ledger, run_id = ledger_run
    monkeypatch.setattr(
        build_issue, "change_request_find", lambda *a, **k: _cr(1005, "feature/issue-995")
    )
    got = _adopt_pr(ledger, run_id, "issue-995", _result(pr_number=995), None)
    assert got == 1005
    assert any("#995" in w and "#1005" in w for w in _warns(ledger, run_id))


def test_branch_lookup_adopted_when_agent_reports_nothing(ledger_run, monkeypatch) -> None:
    ledger, run_id = ledger_run
    monkeypatch.setattr(
        build_issue, "change_request_find", lambda *a, **k: _cr(1005, "feature/issue-995")
    )
    assert _adopt_pr(ledger, run_id, "issue-995", _result(pr_number=None), None) == 1005
    assert not _warns(ledger, run_id)


def test_reported_number_adopted_when_forge_confirms_branch(ledger_run, monkeypatch) -> None:
    ledger, run_id = ledger_run
    monkeypatch.setattr(build_issue, "change_request_find", lambda *a, **k: None)
    monkeypatch.setattr(
        build_issue, "change_request_view", lambda *a, **k: _cr(1005, "feature/issue-995")
    )
    assert _adopt_pr(ledger, run_id, "issue-995", _result(pr_number=1005), None) == 1005


def test_reported_number_rejected_for_foreign_branch(ledger_run, monkeypatch) -> None:
    ledger, run_id = ledger_run
    monkeypatch.setattr(build_issue, "change_request_find", lambda *a, **k: None)
    monkeypatch.setattr(
        build_issue, "change_request_view", lambda *a, **k: _cr(995, "feature/other")
    )
    assert _adopt_pr(ledger, run_id, "issue-995", _result(pr_number=995), None) is None
    assert any("#995" in w for w in _warns(ledger, run_id))


def test_unverifiable_reported_number_adopted_with_warning(ledger_run, monkeypatch) -> None:
    ledger, run_id = ledger_run
    monkeypatch.setattr(build_issue, "change_request_find", lambda *a, **k: None)
    monkeypatch.setattr(build_issue, "change_request_view", lambda *a, **k: None)
    assert _adopt_pr(ledger, run_id, "issue-995", _result(pr_number=995), None) == 995
    assert any("unverified" in w for w in _warns(ledger, run_id))


def test_held_number_skips_forge_lookups(ledger_run, monkeypatch) -> None:
    ledger, run_id = ledger_run

    def boom(*a, **k):
        raise AssertionError("no forge call when the controller holds a number")

    monkeypatch.setattr(build_issue, "change_request_find", boom)
    monkeypatch.setattr(build_issue, "change_request_view", boom)
    assert _adopt_pr(ledger, run_id, "issue-995", _result(pr_number=995), 1005) == 1005


def test_change_request_find_never_raises(ledger_run, monkeypatch) -> None:
    ledger, _ = ledger_run

    def boom(*a, **k):
        raise RuntimeError("host down")

    monkeypatch.setattr(build_issue, "_cr_adapter", boom)
    assert build_issue.change_request_find(ledger, "issue-995", "feature/issue-995") is None


def test_nothing_reported_and_no_branch_cr_returns_none(ledger_run, monkeypatch) -> None:
    ledger, run_id = ledger_run
    monkeypatch.setattr(build_issue, "change_request_find", lambda *a, **k: None)
    assert _adopt_pr(ledger, run_id, "issue-995", _result(), None) is None


def test_change_request_find_none_without_adapter(ledger_run, monkeypatch) -> None:
    ledger, _ = ledger_run
    monkeypatch.setattr(build_issue, "_cr_adapter", lambda *a, **k: None)
    assert build_issue.change_request_find(ledger, "issue-995", "feature/issue-995") is None


def test_change_request_find_delegates_to_adapter(ledger_run, monkeypatch) -> None:
    ledger, _ = ledger_run

    class _Adapter:
        def cr_find(self, branch):
            return _cr(7, branch)

    monkeypatch.setattr(build_issue, "_cr_adapter", lambda *a, **k: _Adapter())
    got = build_issue.change_request_find(ledger, "issue-995", "feature/issue-995")
    assert got is not None and got.ref == "7"
