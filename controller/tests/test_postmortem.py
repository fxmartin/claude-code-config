# ABOUTME: Tests for the run post-mortem spike (Story 16.1-001) over a synthetic ledger.
# ABOUTME: Covers extraction heuristics, scoring, evidence, the read-only ledger, the store and the CLI.

from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

import pytest
from typer.testing import CliRunner

from sdlc.build import Ledger
from sdlc.cli import app
from sdlc.postmortem import (
    Commit,
    PostmortemError,
    RunNotCompleteError,
    collect_git_history,
    default_store_dir,
    extract_learnings,
    load_run_snapshot,
    normalize_message,
    run_postmortem,
    write_report,
)

RUN = "run-aaaa"
_COMMITLINT = (
    "build commit message violates commitlint "
    "(header-max-length: header is {} chars (max 72)) — re-asking"
)
runner = CliRunner()


def _seed(db: Path, *, status: str = "DONE") -> None:
    """A three-story run with recurring review failures, a chronic retry,
    repeated commitlint warnings and two rate-limit stalls."""
    Ledger(db).init()
    conn = sqlite3.connect(db)
    with conn:
        conn.execute(
            "INSERT INTO runs (id, scope, status, total_stories) VALUES (?, ?, ?, 3)",
            (RUN, "epic-99", status),
        )
        for sid in ("99.1-001", "99.1-002", "99.1-003"):
            conn.execute(
                "INSERT INTO stories (run_id, story_id, status) VALUES (?, ?, 'DONE')",
                (RUN, sid),
            )
        stages = [
            # 99.1-001: review fails twice then passes.
            ("99.1-001", "build", 1, "DONE", None),
            ("99.1-001", "review", 1, "FAILED", "review-error"),
            ("99.1-001", "review", 2, "FAILED", "review-error"),
            ("99.1-001", "review", 3, "DONE", None),
            # 99.1-002: review fails once; merge fails once.
            ("99.1-002", "build", 1, "DONE", None),
            ("99.1-002", "review", 1, "FAILED", "review-error"),
            ("99.1-002", "review", 2, "DONE", None),
            ("99.1-002", "merge", 1, "FAILED", "merge-error"),
            ("99.1-002", "merge", 2, "DONE", None),
            # 99.1-003: clean.
            ("99.1-003", "build", 1, "DONE", None),
            ("99.1-003", "review", 1, "DONE", None),
        ]
        conn.executemany(
            "INSERT INTO stages (run_id, story_id, stage_name, attempt, status, "
            "failure_category, output_path) VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                (RUN, s, n, a, st, fc, f"/logs/{s}-{n}-{a}.log")
                for s, n, a, st, fc in stages
            ],
        )
        events = [
            ("99.1-001", "warn", _COMMITLINT.format(77)),
            ("99.1-002", "warn", _COMMITLINT.format(81)),
            ("99.1-003", "warn", _COMMITLINT.format(75)),
            ("99.1-002", "error", "merge failed: pipeline failed on cr=#717"),
            ("99.1-001", "info", "build started"),  # info is not mined
            ("99.1-001", "info", "build started"),
        ]
        conn.executemany(
            "INSERT INTO events (run_id, story_id, level, source, message) "
            "VALUES (?, ?, ?, 'controller', ?)",
            [(RUN, s, lvl, msg) for s, lvl, msg in events],
        )
        conn.executemany(
            "INSERT INTO stalls (run_id, story_id, stage, source, waited_s) "
            "VALUES (?, ?, ?, ?, ?)",
            [
                (RUN, "99.1-001", "review", "rate_limit_event", 600),
                (RUN, "99.1-002", "build", "rate_limit_event", 300),
            ],
        )
    conn.close()


def _commits() -> list[Commit]:
    return [
        Commit("a1", "99.1-001", "feat: build it", ("src/a.py", "tests/test_a.py"), False),
        Commit("a2", "99.1-001", "fix: address review", ("src/shared.py",), True),
        Commit("b1", "99.1-002", "feat: build more", ("src/b.py",), False),
        Commit("b2", "99.1-002", "fix: address review", ("src/shared.py", "src/b.py"), True),
    ]


@pytest.fixture()
def db(tmp_path: Path) -> Path:
    path = tmp_path / ".sdlc-state.db"
    _seed(path)
    return path


# --- normalisation ----------------------------------------------------------


def test_normalize_message_collapses_variable_parts() -> None:
    a = normalize_message("header is 77 chars (max 72) for 'foo bar' sha 1a2b3c4d cr=#717")
    b = normalize_message("header is 81 chars (max 72) for 'other' sha 9f8e7d6c cr=#12")
    assert a == b
    assert "N" in a and "'…'" in a


# --- snapshot (read-only ledger) -------------------------------------------


def test_snapshot_reads_run_stories_stages_events_stalls(db: Path) -> None:
    snap = load_run_snapshot(db, RUN)
    assert snap.run_id == RUN and snap.scope == "epic-99" and snap.status == "DONE"
    assert snap.story_ids == ["99.1-001", "99.1-002", "99.1-003"]
    assert len(snap.stages) == 11
    assert len(snap.events) == 6
    assert len(snap.stalls) == 2


def test_snapshot_unknown_run_raises(db: Path) -> None:
    with pytest.raises(PostmortemError, match="no such run"):
        load_run_snapshot(db, "nope")


def test_snapshot_missing_ledger_raises(tmp_path: Path) -> None:
    with pytest.raises(PostmortemError, match="no ledger"):
        load_run_snapshot(tmp_path / "absent.db", RUN)
    assert not (tmp_path / "absent.db").exists()  # never creates one


@pytest.mark.parametrize("status", ["IN_PROGRESS", "AWAITING_APPROVAL", "RATE_LIMITED"])
def test_snapshot_refuses_a_run_that_has_not_completed(tmp_path: Path, status: str) -> None:
    path = tmp_path / ".sdlc-state.db"
    _seed(path, status=status)
    with pytest.raises(RunNotCompleteError, match=status):
        load_run_snapshot(path, RUN)


def test_snapshot_never_writes_the_ledger(db: Path) -> None:
    before = hashlib.sha256(db.read_bytes()).hexdigest()
    load_run_snapshot(db, RUN)
    assert hashlib.sha256(db.read_bytes()).hexdigest() == before


def test_snapshot_tolerates_a_ledger_without_stalls_table(db: Path) -> None:
    conn = sqlite3.connect(db)
    with conn:
        conn.execute("DROP TABLE stalls")
    conn.close()
    assert load_run_snapshot(db, RUN).stalls == []


# --- extraction heuristics --------------------------------------------------


def _by_id(db: Path, commits: list[Commit] | None = None) -> dict:
    snap = load_run_snapshot(db, RUN)
    return {ln.id: ln for ln in extract_learnings(snap, commits or [])}


def test_recurring_failure_grouped_by_stage_and_category(db: Path) -> None:
    ln = _by_id(db)["recurring-failure:review/review-error"]
    assert ln.kind == "recurring-failure"
    assert ln.occurrences == 3
    assert ln.stories == ["99.1-001", "99.1-002"]
    # Evidence is concrete: every failed attempt, with its log path.
    assert {(e["story_id"], e["attempt"]) for e in ln.evidence} == {
        ("99.1-001", 1), ("99.1-001", 2), ("99.1-002", 1),
    }
    assert all(e["output_path"] for e in ln.evidence)
    assert "review" in ln.description and "review-error" in ln.description


def test_single_occurrence_is_not_a_pattern(db: Path) -> None:
    ids = _by_id(db)
    assert "recurring-failure:merge/merge-error" not in ids
    assert not any("merge failed" in i for i in ids)


def test_recurring_error_events_grouped_by_template(db: Path) -> None:
    ln = next(v for k, v in _by_id(db).items() if v.kind == "recurring-error")
    assert ln.occurrences == 3
    assert ln.stories == ["99.1-001", "99.1-002", "99.1-003"]
    assert "commitlint" in ln.description
    assert len(ln.evidence) == 3 and all("message" in e for e in ln.evidence)


def test_info_events_are_not_mined(db: Path) -> None:
    assert not any("build started" in k for k in _by_id(db))


def test_chronic_retry_flags_a_stage_needing_three_attempts(db: Path) -> None:
    ln = _by_id(db)["chronic-retry:review"]
    assert ln.stories == ["99.1-001"]
    assert ln.evidence[0]["attempts"] == 3


def test_chronic_stall_groups_rate_limit_waits(db: Path) -> None:
    ln = _by_id(db)["chronic-stall:rate_limit_event"]
    assert ln.occurrences == 2
    assert sum(e["waited_s"] for e in ln.evidence) == 900
    assert "900" in ln.description


def test_repeated_fix_on_the_same_file_from_git(db: Path) -> None:
    ids = _by_id(db, _commits())
    ln = ids["repeated-fix:src/shared.py"]
    assert ln.stories == ["99.1-001", "99.1-002"]
    assert {e["sha"] for e in ln.evidence} == {"a2", "b2"}
    # A file touched by only one follow-up commit is not repeated.
    assert "repeated-fix:src/b.py" not in ids
    # First (build) commits are never counted as fixes.
    assert "repeated-fix:src/a.py" not in ids


def test_confidence_is_frequency_times_consistency(db: Path) -> None:
    for ln in _by_id(db, _commits()).values():
        assert 0.0 < ln.confidence <= 1.0
        assert ln.confidence == pytest.approx(ln.frequency * ln.consistency, abs=1e-3)
    review = _by_id(db)["recurring-failure:review/review-error"]
    assert review.frequency == pytest.approx(3 / 5)
    assert review.consistency == pytest.approx(2 / 3, abs=1e-3)  # stored to 3 places


def test_learnings_sorted_by_confidence_desc(db: Path) -> None:
    snap = load_run_snapshot(db, RUN)
    scores = [ln.confidence for ln in extract_learnings(snap, _commits())]
    assert scores == sorted(scores, reverse=True)


def test_clean_run_yields_no_learnings(tmp_path: Path) -> None:
    path = tmp_path / ".sdlc-state.db"
    Ledger(path).init()
    conn = sqlite3.connect(path)
    with conn:
        conn.execute("INSERT INTO runs (id, scope, status) VALUES (?, 's', 'DONE')", (RUN,))
        conn.execute(
            "INSERT INTO stories (run_id, story_id, status) VALUES (?, 'x', 'DONE')", (RUN,)
        )
    conn.close()
    assert extract_learnings(load_run_snapshot(path, RUN), []) == []


# --- git history -------------------------------------------------------------


def test_collect_git_history_marks_follow_ups_and_skips_missing_branches() -> None:
    calls: list[list[str]] = []
    log = (
        "\x1ec1\x1ffeat: first\n\nsrc/x.py\n"
        "\x1ec2\x1ffix: second\n\nsrc/x.py\nsrc/y.py\n"
    )

    def git(args: list[str]) -> str | None:
        calls.append(args)
        if args[0] == "rev-parse":
            return "ok" if args[-1] == "origin/feature/s1^{commit}" else None
        return log

    commits, covered = collect_git_history(["s1", "s2"], git=git)
    assert covered == ["s1"]
    assert [(c.sha, c.follow_up) for c in commits] == [("c1", False), ("c2", True)]
    assert commits[1].files == ("src/x.py", "src/y.py")
    log_call = next(c for c in calls if c[0] == "log")
    assert "--no-merges" in log_call and "origin/main..origin/feature/s1" in log_call


def test_collect_git_history_survives_git_failure() -> None:
    commits, covered = collect_git_history(["s1"], git=lambda args: None)
    assert commits == [] and covered == []


# --- store -------------------------------------------------------------------


def test_default_store_dir_is_outside_the_repo(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("SDLC_LEARNINGS_DIR", raising=False)
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path / "state"))
    assert default_store_dir() == tmp_path / "state" / "sdlc" / "learnings"
    monkeypatch.setenv("SDLC_LEARNINGS_DIR", str(tmp_path / "explicit"))
    assert default_store_dir() == tmp_path / "explicit"
    monkeypatch.delenv("SDLC_LEARNINGS_DIR")
    monkeypatch.delenv("XDG_STATE_HOME")
    assert default_store_dir() == Path.home() / ".sdlc" / "learnings"


def test_run_postmortem_report_and_store_round_trip(db: Path, tmp_path: Path) -> None:
    report = run_postmortem(db, RUN, git=lambda args: None)
    assert report["run_id"] == RUN
    assert report["inputs"]["stories"] == 3
    assert report["inputs"]["stories_with_git_history"] == 0
    assert "frequency" in report["scoring"] and "consistency" in report["scoring"]
    store = tmp_path / "learnings"
    path = write_report(report, store)
    # Keyed by repo (the ledger's directory): the store is host-level, shared by every repo.
    assert report["repo"] == db.parent.name
    assert path == store / db.parent.name / f"{RUN}.json"
    stored = json.loads(path.read_text())
    assert stored["learnings"] == report["learnings"]
    assert all(ln["evidence"] for ln in stored["learnings"])


# --- CLI ---------------------------------------------------------------------


def test_cli_postmortem_prints_evidence_and_stores(db: Path, tmp_path: Path) -> None:
    store = tmp_path / "store"
    result = runner.invoke(
        app, ["postmortem", RUN, "--db", str(db), "--store", str(store), "--repo", str(tmp_path)]
    )
    assert result.exit_code == 0, result.output
    assert "recurring-failure:review/review-error" in result.output
    assert "evidence:" in result.output
    assert (store / db.parent.name / f"{RUN}.json").is_file()


def test_cli_postmortem_json(db: Path, tmp_path: Path) -> None:
    result = runner.invoke(
        app,
        ["postmortem", RUN, "--db", str(db), "--no-store", "--json", "--repo", str(tmp_path)],
    )
    assert result.exit_code == 0, result.output
    data = json.loads(result.stdout)
    assert data["run_id"] == RUN and data["learnings"]
    assert "stored_at" not in data


def test_cli_postmortem_refuses_a_live_run(tmp_path: Path) -> None:
    path = tmp_path / ".sdlc-state.db"
    _seed(path, status="IN_PROGRESS")
    result = runner.invoke(
        app, ["postmortem", RUN, "--db", str(path), "--no-store", "--repo", str(tmp_path)]
    )
    assert result.exit_code == 2
    assert "not complete" in result.output


def test_cli_postmortem_unknown_run(db: Path, tmp_path: Path) -> None:
    result = runner.invoke(
        app, ["postmortem", "nope", "--db", str(db), "--no-store", "--repo", str(tmp_path)]
    )
    assert result.exit_code == 2
    assert "no such run" in result.output


def test_single_stall_is_not_chronic() -> None:
    """One stall is below the recurrence threshold, so it yields no learning."""
    from sdlc.postmortem import RunSnapshot

    snap = RunSnapshot(
        run_id=RUN, scope="s", status="DONE", story_ids=["1.1-001"], stages=[],
        events=[], stalls=[{"story_id": "1.1-001", "stage": "build",
                            "source": "rate_limit", "waited_s": 30, "ts": "t"}],
    )
    assert extract_learnings(snap, []) == []
