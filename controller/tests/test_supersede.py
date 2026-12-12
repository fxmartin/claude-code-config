# ABOUTME: Tests for Story 35.5-012 — a newer run retires the stopped records of its scope.
# ABOUTME: Cover rules, live/partial/unpushed guards, the fleet push and the runs views.

from __future__ import annotations

import json
import os
from dataclasses import replace
from pathlib import Path

import pytest
from typer.testing import CliRunner

from sdlc import build as build_mod
from sdlc import queue_client
from sdlc.build import Ledger, _registry_register
from sdlc.cli import app
from sdlc.queue import QueueStore
from sdlc.registry import Registry, RunRecord, derive_state
from sdlc.supersede import resolve_scope_cover, scope_covers, supersede_stopped_runs

DEAD_PID = 2**31 - 1
NEW_STARTED = "2026-12-12T10:00:00+00:00"

_EPIC_08 = """# Epic 08: Eight

##### Story 08.1-001: One
**Priority**: P1
**Points**: 1
**Dependencies**: None.

##### Story 08.2-004: Four
**Priority**: P1
**Points**: 1
**Dependencies**: None.
"""

_EPIC_01 = """# Epic 01: One

##### Story 01.1-003: Three
**Priority**: P1
**Points**: 1
**Dependencies**: None.

##### Story 01.1-004: Four
**Priority**: P1
**Points**: 1
**Dependencies**: None.
"""


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    stories = root / "docs" / "stories"
    stories.mkdir(parents=True)
    (stories / "epic-08-eight.md").write_text(_EPIC_08, encoding="utf-8")
    (stories / "epic-01-one.md").write_text(_EPIC_01, encoding="utf-8")
    return root


def _record(root: Path, run_id: str, scope: str, **over) -> RunRecord:
    base = dict(
        run_id=run_id,
        repo=str(root.resolve()),
        db=str(root / ".sdlc-state.db"),
        scope=scope,
        pid=DEAD_PID,
        status="FAILED",
        started_at="2026-12-01T10:00:00+00:00",
        finished_at="2026-12-01T11:00:00+00:00",
    )
    base.update(over)
    return RunRecord(**base)  # type: ignore[arg-type]


def _new(root: Path, scope: str = "epic-08", run_id: str = "new-run") -> RunRecord:
    return _record(
        root, run_id, scope, pid=os.getpid(), status="IN_PROGRESS",
        started_at=NEW_STARTED, finished_at=None,
    )


def _no_unpushed(_root: Path, _branch: str) -> tuple[int, str]:
    return 0, ""


def _supersede(reg: Registry, new: RunRecord, root: Path, **kw):
    kw.setdefault("unpushed", _no_unpushed)
    return supersede_stopped_runs(reg, new, root=root, **kw)


def _state(reg: Registry, run_id: str) -> RunRecord:
    return next(r for r in reg.records() if r.run_id == run_id)


# --- scope cover -------------------------------------------------------------------


def test_an_epic_covers_one_of_its_stories(repo: Path) -> None:
    assert scope_covers(resolve_scope_cover("epic-08", repo), resolve_scope_cover("08.2-004", repo))


def test_a_story_list_does_not_cover_all(repo: Path) -> None:
    new = resolve_scope_cover("01.1-003,01.1-004", repo)
    assert not scope_covers(new, resolve_scope_cover("all", repo))


def test_all_covers_an_epic_and_itself(repo: Path) -> None:
    everything = resolve_scope_cover("all", repo)
    assert scope_covers(everything, resolve_scope_cover("epic-08", repo))
    assert scope_covers(everything, everything)


def test_one_story_of_an_epic_does_not_cover_the_epic(repo: Path) -> None:
    assert not scope_covers(resolve_scope_cover("08.2-004", repo), resolve_scope_cover("epic-08", repo))


def test_the_same_scope_in_another_order_covers_even_when_unresolvable(tmp_path: Path) -> None:
    # No epic files at all: only the canonical scope string can say they match.
    assert scope_covers(
        resolve_scope_cover("epic-2,epic-1", tmp_path), resolve_scope_cover("epic-1,epic-2", tmp_path)
    )
    assert not scope_covers(
        resolve_scope_cover("epic-1", tmp_path), resolve_scope_cover("epic-2", tmp_path)
    )


def test_issue_scopes_cover_by_issue_number(repo: Path) -> None:
    assert scope_covers(resolve_scope_cover("issue-812", repo), resolve_scope_cover("issue-812", repo))
    assert not scope_covers(resolve_scope_cover("issue-812", repo), resolve_scope_cover("issue-813", repo))
    batch = resolve_scope_cover("issues-3,5", repo)
    assert scope_covers(batch, resolve_scope_cover("issue-5", repo))
    assert not scope_covers(resolve_scope_cover("issue-5", repo), batch)
    assert scope_covers(resolve_scope_cover("issues-all", repo), batch)
    assert not scope_covers(batch, resolve_scope_cover("issues-all", repo))


# --- the supersede rule -----------------------------------------------------------


@pytest.mark.parametrize("status", ["FAILED", "ABORTED", "NEEDS_ATTENTION"])
def test_a_stopped_run_of_a_covered_scope_is_superseded(repo: Path, tmp_path: Path, status: str) -> None:
    reg = Registry(tmp_path / "registry.json")
    reg.register(_record(repo, "old", "08.2-004", status=status))
    result = _supersede(reg, _new(repo), repo)
    assert [r.run_id for r in result.superseded] == ["old"]
    old = _state(reg, "old")
    assert old.superseded_by == "new-run"
    assert derive_state(old) == "SUPERSEDED"
    assert old.status == status  # the recorded status is kept; only the display state changes


def test_the_same_scope_supersedes(repo: Path, tmp_path: Path) -> None:
    reg = Registry(tmp_path / "registry.json")
    reg.register(_record(repo, "old", "epic-08"))
    assert [r.run_id for r in _supersede(reg, _new(repo), repo).superseded] == ["old"]


def test_a_partly_covered_scope_is_left_alone(repo: Path, tmp_path: Path) -> None:
    reg = Registry(tmp_path / "registry.json")
    reg.register(_record(repo, "old", "epic-08"))
    result = _supersede(reg, _new(repo, "08.2-004"), repo)
    assert result.superseded == []
    assert _state(reg, "old").superseded_by is None
    assert derive_state(_state(reg, "old")) == "FAILED"


def test_another_repo_is_left_alone(repo: Path, tmp_path: Path) -> None:
    reg = Registry(tmp_path / "registry.json")
    reg.register(_record(repo, "old", "epic-08", repo="/elsewhere"))
    assert _supersede(reg, _new(repo), repo).superseded == []


@pytest.mark.parametrize("status", ["DONE", "IN_PROGRESS"])
def test_a_run_that_is_not_stopped_is_left_alone(repo: Path, tmp_path: Path, status: str) -> None:
    reg = Registry(tmp_path / "registry.json")
    reg.register(_record(repo, "old", "epic-08", status=status))
    assert _supersede(reg, _new(repo), repo).superseded == []


def test_a_live_run_is_never_superseded(repo: Path, tmp_path: Path) -> None:
    reg = Registry(tmp_path / "registry.json")
    # Parked but unfinished with its pid answering: it is still the run's owner.
    reg.register(
        _record(repo, "live", "epic-08", status="NEEDS_ATTENTION", pid=os.getpid(), finished_at=None)
    )
    assert _supersede(reg, _new(repo), repo).superseded == []
    assert _state(reg, "live").superseded_by is None


def test_a_run_never_supersedes_itself_or_a_newer_run(repo: Path, tmp_path: Path) -> None:
    reg = Registry(tmp_path / "registry.json")
    reg.register(_record(repo, "new-run", "epic-08"))  # the same id: a resume re-registering
    reg.register(_record(repo, "later", "epic-08", started_at="2026-12-12T12:00:00+00:00"))
    assert _supersede(reg, _new(repo), repo).superseded == []


def test_an_already_superseded_record_keeps_its_first_successor(repo: Path, tmp_path: Path) -> None:
    reg = Registry(tmp_path / "registry.json")
    reg.register(_record(repo, "old", "epic-08", superseded_by="first"))
    assert _supersede(reg, _new(repo), repo).superseded == []
    assert _state(reg, "old").superseded_by == "first"


def test_a_ledger_is_untouched(repo: Path, tmp_path: Path) -> None:
    ledger = Ledger(repo / ".sdlc-state.db")
    ledger.init()
    old_id = ledger.run_create("08.2-004", "serial")
    ledger.run_update_status(old_id, "FAILED")
    reg = Registry(tmp_path / "registry.json")
    reg.register(_record(repo, old_id, "08.2-004"))
    _supersede(reg, _new(repo), repo)
    assert [r["status"] for r in Ledger(repo / ".sdlc-state.db").list_runs() if r["id"] == old_id] == ["FAILED"]


# --- unpushed commits ------------------------------------------------------------


def _ledger_with_branch(repo: Path, scope: str, story: str, branch: str) -> str:
    ledger = Ledger(repo / ".sdlc-state.db")
    ledger.init()
    run_id = ledger.run_create(scope, "serial")
    ledger.story_upsert(run_id, story, "08", "t", "P1", 1, "feature", branch, None, "FAILED")
    ledger.run_update_status(run_id, "FAILED")
    return run_id


def test_unpushed_commits_on_another_branch_keep_the_record_and_warn(
    repo: Path, tmp_path: Path
) -> None:
    old_id = _ledger_with_branch(repo, "08.2-004", "08.2-004", "wip/hand-rolled")
    reg = Registry(tmp_path / "registry.json")
    reg.register(_record(repo, old_id, "08.2-004"))
    result = _supersede(
        reg, _new(repo), repo,
        unpushed=lambda _root, branch: (2, "abc123") if branch == "wip/hand-rolled" else (0, ""),
    )
    assert result.superseded == []
    assert _state(reg, old_id).superseded_by is None
    assert any("wip/hand-rolled" in w for w in result.warnings)


def test_unpushed_commits_on_the_branch_the_new_run_uses_do_not_block(
    repo: Path, tmp_path: Path
) -> None:
    # `feature/<story id>` is the branch the new run will cut for the same story.
    old_id = _ledger_with_branch(repo, "08.2-004", "08.2-004", "feature/08.2-004")
    reg = Registry(tmp_path / "registry.json")
    reg.register(_record(repo, old_id, "08.2-004"))
    result = _supersede(reg, _new(repo), repo, unpushed=lambda _r, _b: (3, "abc"))
    assert [r.run_id for r in result.superseded] == [old_id]
    assert result.warnings == []


def test_pushed_work_on_another_branch_does_not_block(repo: Path, tmp_path: Path) -> None:
    old_id = _ledger_with_branch(repo, "08.2-004", "08.2-004", "wip/hand-rolled")
    reg = Registry(tmp_path / "registry.json")
    reg.register(_record(repo, old_id, "08.2-004"))
    assert [r.run_id for r in _supersede(reg, _new(repo), repo).superseded] == [old_id]


# --- registering a run runs the rule, and pushes the mark ------------------------


@pytest.fixture
def pushed(monkeypatch: pytest.MonkeyPatch) -> list[RunRecord]:
    records: list[RunRecord] = []
    monkeypatch.setattr(queue_client, "push_fleet_run", records.append)
    monkeypatch.setattr(queue_client, "resolve_queue_url", lambda: "http://fleet.test")
    return records


def test_registering_a_run_supersedes_and_pushes_the_mark(
    repo: Path, tmp_path: Path, pushed: list[RunRecord]
) -> None:
    reg = Registry(tmp_path / "registry.json")
    reg.register(_record(repo, "old", "08.2-004"))
    _registry_register(reg, "new-run", "epic-08", repo / ".sdlc-state.db", 2, repo=repo)
    assert _state(reg, "old").superseded_by == "new-run"
    marks = [(r.run_id, r.superseded_by) for r in pushed if r.run_id == "old"]
    assert marks == [("old", "new-run")]
    assert any(r.run_id == "new-run" for r in pushed)


def test_an_unreachable_fleet_does_not_block_and_the_next_push_retries_the_mark(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[str] = []

    def flaky(record: RunRecord) -> None:
        if record.run_id == "old" and not sent:
            sent.append("failed")
            return  # push_fleet_run swallows a down service: the mark is simply not delivered
        sent.append(record.run_id)

    monkeypatch.setattr(queue_client, "push_fleet_run", flaky)
    monkeypatch.setattr(queue_client, "resolve_queue_url", lambda: "http://fleet.test")
    reg = Registry(tmp_path / "registry.json")
    reg.register(_record(repo, "old", "08.2-004"))
    _registry_register(reg, "new-run", "epic-08", repo / ".sdlc-state.db", 2, repo=repo)
    assert _state(reg, "old").superseded_by == "new-run"  # the local mark stands; the run started
    assert _state(reg, "new-run")  # registered
    build_mod._push_finished_run(reg, "new-run")
    assert "old" in sent[1:]  # the new run's next push carries the mark again


def test_with_no_fleet_the_mark_is_local_only(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[RunRecord] = []
    monkeypatch.setattr(queue_client, "push_fleet_run", seen.append)
    monkeypatch.setattr(queue_client, "resolve_queue_url", lambda: None)
    reg = Registry(tmp_path / "registry.json")
    reg.register(_record(repo, "old", "08.2-004"))
    _registry_register(reg, "new-run", "epic-08", repo / ".sdlc-state.db", 2, repo=repo)
    assert _state(reg, "old").superseded_by == "new-run"
    assert all(r.run_id != "old" for r in seen)


def test_a_failing_supersede_never_fails_the_registration(
    repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(queue_client, "resolve_queue_url", lambda: None)

    def boom(*_a, **_k):
        raise RuntimeError("scope resolver exploded")

    monkeypatch.setattr("sdlc.supersede.supersede_stopped_runs", boom)
    reg = Registry(tmp_path / "registry.json")
    _registry_register(reg, "new-run", "epic-08", repo / ".sdlc-state.db", 2, repo=repo)
    assert _state(reg, "new-run").status == "IN_PROGRESS"


def test_a_resumed_superseded_run_is_live_again(repo: Path, tmp_path: Path) -> None:
    reg = Registry(tmp_path / "registry.json")
    reg.register(_record(repo, "old", "08.2-004", superseded_by="new-run"))
    reg.register(_new(repo, "08.2-004", run_id="old"))  # `sdlc resume` re-registers it
    assert _state(reg, "old").superseded_by is None


# --- views ------------------------------------------------------------------------


def test_runs_json_and_active_and_table(repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "registry.json"
    reg = Registry(path)
    reg.register(_record(repo, "old-run-1234567", "08.2-004", superseded_by="new-run"))
    # `--active` skips the calling process's own pid, so the live run is its parent's.
    reg.register(replace(_new(repo), pid=os.getppid()))
    monkeypatch.setenv("SDLC_REGISTRY_PATH", str(path))
    runner = CliRunner()

    rows = {r["run_id"]: r for r in json.loads(runner.invoke(app, ["runs", "--json"]).stdout)}
    assert rows["old-run-1234567"]["state"] == "SUPERSEDED"
    assert rows["old-run-1234567"]["superseded_by"] == "new-run"
    assert rows["new-run"]["superseded_by"] is None

    active = runner.invoke(app, ["runs", "--active"]).stdout
    assert "new-run" in active and "old-run" not in active

    table = runner.invoke(app, ["runs"]).stdout
    assert "SUPERSEDED" in table


def test_a_superseded_record_survives_prune_unless_finished_are_dropped(
    repo: Path, tmp_path: Path
) -> None:
    reg = Registry(tmp_path / "registry.json")
    reg.register(_record(repo, "old", "08.2-004", superseded_by="new-run"))
    assert reg.prune() == 0
    assert reg.prune(include_finished=True) == 1


# --- the fleet service ------------------------------------------------------------


def test_the_fleet_store_carries_superseded_by(tmp_path: Path) -> None:
    store = QueueStore(tmp_path / "queue.db")
    store.init()
    store.put_fleet_run(_record(Path("/r"), "old", "epic-08", worker="m3max"))
    store.put_fleet_run(_record(Path("/r"), "old", "epic-08", worker="m3max", superseded_by="new-run"))
    (row,) = store.list_fleet_runs()
    assert row["superseded_by"] == "new-run"
    assert derive_state(RunRecord.from_dict(row), remote=True, worker_online=True) == "SUPERSEDED"


def test_the_dashboard_lists_a_superseded_run_as_superseded(repo: Path, tmp_path: Path) -> None:
    from sdlc.dashboard import _PAGE, _registry_runs_view

    reg = Registry(tmp_path / "registry.json")
    reg.register(_record(repo, "old", "08.2-004", superseded_by="new-run"))
    remote = {
        **_record(Path("/w"), "remote-old", "epic-08", worker="xps", superseded_by="new-run").to_dict(),
        "worker_online": False,
    }
    rows = {r["id"]: r for r in _registry_runs_view(reg, fleet_rows=[remote])}
    assert (rows["old"]["status"], rows["old"]["superseded_by"]) == ("SUPERSEDED", "new-run")
    # A remote run reads SUPERSEDED even with its worker offline, not DEAD.
    assert (rows["remote-old"]["status"], rows["remote-old"]["superseded_by"]) == ("SUPERSEDED", "new-run")
    assert '"SUPERSEDED"' in _PAGE and ".SUPERSEDED {" in _PAGE


def test_an_unreadable_ledger_yields_no_recorded_branches(tmp_path: Path) -> None:
    from sdlc.supersede import _recorded_branches

    not_a_db = tmp_path / "ledger.db"
    not_a_db.write_text("this is not sqlite")
    assert _recorded_branches(str(not_a_db), "run-x") == []
