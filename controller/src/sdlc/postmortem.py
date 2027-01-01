# ABOUTME: Spike post-mortem — mines a completed run's ledger + git history for recurring patterns.
# ABOUTME: Story 16.1-001 — read-only, heuristic, confidence-scored candidate learnings with evidence.

"""Run post-mortem pattern extraction (Story 16.1-001, a spike).

The post-mortem reads one *completed* run — its ``stages`` (outcomes and
``failure_category``), its warn/error ``events``, its rate-limit ``stalls`` and
the git history of each story's ``feature/<story>`` branch — and emits candidate
"learnings": recurring patterns, each carrying the evidence it was derived from
and a confidence score.

Design constraints, all deliberate:

* **Read-only.** The ledger is opened with a SQLite ``mode=ro`` URI and never
  migrated, so a post-mortem cannot alter a run. Git is only ever queried.
* **Post-completion only.** A run whose status is not in
  :data:`COMPLETED_RUN_STATES` is refused; the verb is standalone and nothing in
  the build calls it, so it can neither block nor change a build.
* **Inspectable.** Every heuristic is a plain group-and-count; every candidate
  lists the rows or commits behind it; the scoring formula ships in the report.

Scoring: ``confidence = frequency × consistency`` where ``frequency =
min(1, occurrences / FREQUENCY_SATURATION)`` (how often the pattern occurred)
and ``consistency = stories affected / stories in run`` (how widely it held
across the run). Both factors and the product are stored per candidate.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
import subprocess
from collections import defaultdict
from collections.abc import Callable, Iterable, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

__all__ = [
    "COMPLETED_RUN_STATES",
    "Commit",
    "Learning",
    "PostmortemError",
    "RunNotCompleteError",
    "RunSnapshot",
    "collect_git_history",
    "default_store_dir",
    "extract_learnings",
    "load_run_snapshot",
    "normalize_message",
    "run_postmortem",
    "write_report",
]

REPORT_SCHEMA = "sdlc-learnings/1"

# A run is post-mortem-able only once nothing will touch it again. This is the
# ledger's terminal set minus AWAITING_APPROVAL, which a later resume merges.
COMPLETED_RUN_STATES = frozenset({"DONE", "FAILED", "ABORTED", "NEEDS_ATTENTION"})

# A pattern needs at least this many occurrences; one failure is an incident.
MIN_OCCURRENCES = 2
# Occurrences at which frequency saturates at 1.0.
FREQUENCY_SATURATION = 5
# A (story, stage) that needed this many attempts is a chronic retry.
CHRONIC_ATTEMPTS = 3
# Only these event levels are mined; info/progress rows are narration.
_MINED_LEVELS = ("warn", "error")

GitRunner = Callable[[list[str]], str | None]


class PostmortemError(Exception):
    """The post-mortem cannot run (missing ledger, unknown run)."""


class RunNotCompleteError(PostmortemError):
    """The run has not completed — a post-mortem would race the build."""


@dataclass(frozen=True)
class Commit:
    """One non-merge commit on a story branch, oldest first."""

    sha: str
    story_id: str
    subject: str
    files: tuple[str, ...]
    follow_up: bool  # False for the branch's first (build) commit.


@dataclass
class RunSnapshot:
    """The slice of the ledger one post-mortem reads, as plain dicts."""

    run_id: str
    scope: str
    status: str
    story_ids: list[str]
    stages: list[dict[str, Any]]
    events: list[dict[str, Any]]
    stalls: list[dict[str, Any]]


@dataclass
class Learning:
    """One candidate learning: what recurred, the evidence, and how sure we are."""

    id: str
    kind: str
    description: str
    occurrences: int
    stories: list[str]
    frequency: float
    consistency: float
    confidence: float
    evidence: list[dict[str, Any]] = field(default_factory=list)


# --- ledger (read-only) -----------------------------------------------------


def _connect_ro(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)
    ).fetchone()
    return row is not None


def load_run_snapshot(db_path: Path, run_id: str) -> RunSnapshot:
    """Read one completed run from the ledger without writing to it.

    Raises :class:`PostmortemError` for a missing ledger or unknown run and
    :class:`RunNotCompleteError` for a run that has not completed.
    """
    db_path = Path(db_path)
    if not db_path.is_file():
        raise PostmortemError(f"no ledger at {db_path}")
    conn = _connect_ro(db_path)
    try:
        run = conn.execute(
            "SELECT id, scope, status FROM runs WHERE id = ?", (run_id,)
        ).fetchone()
        if run is None:
            raise PostmortemError(f"no such run '{run_id}' in ledger: {db_path}")
        if run["status"] not in COMPLETED_RUN_STATES:
            raise RunNotCompleteError(
                f"run '{run_id}' is {run['status']}, not complete — a post-mortem "
                f"runs only after {', '.join(sorted(COMPLETED_RUN_STATES))}"
            )
        story_ids = [
            r["story_id"]
            for r in conn.execute(
                "SELECT story_id FROM stories WHERE run_id = ? ORDER BY story_id",
                (run_id,),
            )
        ]
        stages = [
            dict(r)
            for r in conn.execute(
                "SELECT story_id, stage_name, attempt, status, failure_category, "
                "output_path FROM stages WHERE run_id = ? "
                "ORDER BY story_id, stage_name, attempt",
                (run_id,),
            )
        ]
        events = [
            dict(r)
            for r in conn.execute(
                "SELECT id, story_id, ts, level, source, message FROM events "
                "WHERE run_id = ? ORDER BY id",
                (run_id,),
            )
        ]
        stalls: list[dict[str, Any]] = []
        if _has_table(conn, "stalls"):  # absent from ledgers older than 27.3-004
            stalls = [
                dict(r)
                for r in conn.execute(
                    "SELECT story_id, stage, source, waited_s, ts FROM stalls "
                    "WHERE run_id = ? ORDER BY id",
                    (run_id,),
                )
            ]
    finally:
        conn.close()
    return RunSnapshot(
        run_id=run["id"],
        scope=run["scope"] or "",
        status=run["status"],
        story_ids=story_ids,
        stages=stages,
        events=events,
        stalls=stalls,
    )


# --- git history ------------------------------------------------------------


def _default_git(repo: Path) -> GitRunner:
    def run(args: list[str]) -> str | None:
        try:
            proc = subprocess.run(
                ["git", *args],
                cwd=repo,
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None
        return proc.stdout if proc.returncode == 0 else None

    return run


def _parse_log(story_id: str, out: str) -> list[Commit]:
    """Parse ``git log --format=%x1e%H%x1f%s --name-only`` output, oldest first."""
    commits: list[Commit] = []
    for record in out.split("\x1e"):
        if not record.strip():
            continue
        header, _, body = record.partition("\n")
        sha, _, subject = header.partition("\x1f")
        files = tuple(line.strip() for line in body.splitlines() if line.strip())
        commits.append(Commit(sha.strip(), story_id, subject.strip(), files, bool(commits)))
    return commits


def collect_git_history(
    story_ids: Iterable[str],
    *,
    git: GitRunner,
    base: str = "origin/main",
) -> tuple[list[Commit], list[str]]:
    """Each story branch's own non-merge commits, and the stories that had one.

    The controller names every story branch ``feature/<story>``; the remote ref is
    preferred (the worker may never have had the local one). A squash-merged
    story's branch commits are not reachable from ``base``, so ``base..branch``
    still lists them. A branch deleted after merge simply contributes nothing.
    """
    commits: list[Commit] = []
    covered: list[str] = []
    for sid in story_ids:
        branch = f"feature/{sid}"
        ref = next(
            (
                r
                for r in (f"origin/{branch}", branch)
                if git(["rev-parse", "--verify", "--quiet", f"{r}^{{commit}}"]) is not None
            ),
            None,
        )
        if ref is None:
            continue
        out = git(
            [
                "log", "--no-merges", "--reverse",
                "--format=%x1e%H%x1f%s", "--name-only", f"{base}..{ref}",
            ]
        )
        if out is None:
            continue
        story_commits = _parse_log(sid, out)
        if story_commits:
            covered.append(sid)
            commits.extend(story_commits)
    return commits, covered


# --- extraction -------------------------------------------------------------

_QUOTED = re.compile(r"'[^']*'|\"[^\"]*\"")
_HEX = re.compile(r"\b[0-9a-f]{7,40}\b")
_NUMBER = re.compile(r"\d+")


def normalize_message(message: str) -> str:
    """Collapse the variable parts of an event line so repeats group together."""
    text = _QUOTED.sub("'…'", message)
    text = _HEX.sub("SHA", text)
    text = _NUMBER.sub("N", text)
    return " ".join(text.split())


def _score(occurrences: int, stories: set[str], total_stories: int) -> tuple[float, float, float]:
    frequency = min(1.0, occurrences / FREQUENCY_SATURATION)
    consistency = len(stories) / total_stories if total_stories else 1.0
    consistency = min(1.0, consistency)
    return round(frequency, 3), round(consistency, 3), round(frequency * consistency, 3)


def _learning(
    lid: str,
    kind: str,
    description: str,
    evidence: list[dict[str, Any]],
    total_stories: int,
    *,
    occurrences: int | None = None,
) -> Learning:
    stories = {e["story_id"] for e in evidence if e.get("story_id")}
    count = len(evidence) if occurrences is None else occurrences
    frequency, consistency, confidence = _score(count, stories, total_stories)
    return Learning(
        id=lid,
        kind=kind,
        description=description,
        occurrences=count,
        stories=sorted(stories),
        frequency=frequency,
        consistency=consistency,
        confidence=confidence,
        evidence=evidence,
    )


def _recurring_failures(snap: RunSnapshot, total: int) -> list[Learning]:
    groups: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for st in snap.stages:
        if st["status"] == "FAILED":
            key = (st["stage_name"], st["failure_category"] or "uncategorised")
            groups[key].append(
                {k: st[k] for k in ("story_id", "stage_name", "attempt", "failure_category", "output_path")}
            )
    return [
        _learning(
            f"recurring-failure:{stage}/{category}",
            "recurring-failure",
            f"'{stage}' failed with '{category}' {len(ev)} times across "
            f"{len({e['story_id'] for e in ev})} story(ies)",
            ev,
            total,
        )
        for (stage, category), ev in groups.items()
        if len(ev) >= MIN_OCCURRENCES
    ]


def _recurring_errors(snap: RunSnapshot, total: int) -> list[Learning]:
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for ev in snap.events:
        if ev["level"] in _MINED_LEVELS:
            groups[normalize_message(ev["message"])].append(
                {k: ev[k] for k in ("id", "story_id", "ts", "level", "source", "message")}
            )
    return [
        _learning(
            f"recurring-error:{template[:80]}",
            "recurring-error",
            f"{len(ev)} {ev[0]['level']} events share the template: {template}",
            ev,
            total,
        )
        for template, ev in groups.items()
        if len(ev) >= MIN_OCCURRENCES
    ]


def _chronic_retries(snap: RunSnapshot, total: int) -> list[Learning]:
    attempts: dict[tuple[str, str], int] = defaultdict(int)
    for st in snap.stages:
        key = (st["story_id"], st["stage_name"])
        attempts[key] = max(attempts[key], int(st["attempt"] or 1))
    by_stage: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for (sid, stage), n in sorted(attempts.items()):
        if n >= CHRONIC_ATTEMPTS:
            by_stage[stage].append({"story_id": sid, "stage_name": stage, "attempts": n})
    out = []
    for stage, ev in by_stage.items():
        extra = sum(e["attempts"] - 1 for e in ev)
        out.append(
            _learning(
                f"chronic-retry:{stage}",
                "chronic-retry",
                f"'{stage}' needed {CHRONIC_ATTEMPTS}+ attempts in {len(ev)} "
                f"story(ies) ({extra} retries in all)",
                ev,
                total,
                occurrences=extra,
            )
        )
    return out


def _chronic_stalls(snap: RunSnapshot, total: int) -> list[Learning]:
    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for stall in snap.stalls:
        groups[stall["source"] or "unknown"].append(dict(stall))
    out = []
    for source, ev in groups.items():
        if len(ev) < MIN_OCCURRENCES:
            continue
        waited = sum(int(e["waited_s"] or 0) for e in ev)
        out.append(
            _learning(
                f"chronic-stall:{source}",
                "chronic-stall",
                f"{len(ev)} '{source}' stalls held the run for {waited}s in all",
                ev,
                total,
            )
        )
    return out


def _repeated_fixes(commits: Sequence[Commit], total: int) -> list[Learning]:
    by_file: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for c in commits:
        if c.follow_up:
            for path in c.files:
                by_file[path].append({"story_id": c.story_id, "sha": c.sha, "subject": c.subject})
    return [
        _learning(
            f"repeated-fix:{path}",
            "repeated-fix",
            f"'{path}' was changed again by {len(ev)} follow-up commit(s) after the "
            f"build commit",
            ev,
            total,
        )
        for path, ev in by_file.items()
        if len(ev) >= MIN_OCCURRENCES
    ]


def extract_learnings(snap: RunSnapshot, commits: Sequence[Commit]) -> list[Learning]:
    """Every candidate learning in the run, highest confidence first."""
    total = len(snap.story_ids)
    learnings = [
        *_recurring_failures(snap, total),
        *_recurring_errors(snap, total),
        *_chronic_retries(snap, total),
        *_chronic_stalls(snap, total),
        *_repeated_fixes(commits, total),
    ]
    return sorted(learnings, key=lambda ln: (-ln.confidence, -ln.occurrences, ln.id))


# --- report + store ---------------------------------------------------------


def default_store_dir() -> Path:
    """The host-level learnings store, beside the queue/registry state.

    1. ``SDLC_LEARNINGS_DIR`` — an explicit directory.
    2. ``XDG_STATE_HOME/sdlc/learnings`` when ``XDG_STATE_HOME`` is set.
    3. ``~/.sdlc/learnings``.

    Never inside a repo working tree, so learnings are never committed.
    """
    explicit = os.environ.get("SDLC_LEARNINGS_DIR")
    if explicit:
        return Path(explicit)
    xdg = os.environ.get("XDG_STATE_HOME")
    if xdg:
        return Path(xdg) / "sdlc" / "learnings"
    return Path.home() / ".sdlc" / "learnings"


def run_postmortem(
    db_path: Path,
    run_id: str,
    *,
    repo: Path | None = None,
    git: GitRunner | None = None,
    base: str = "origin/main",
) -> dict[str, Any]:
    """Snapshot the run, read its branches' history and build the report dict."""
    db_path = Path(db_path)
    snap = load_run_snapshot(db_path, run_id)
    repo = repo or db_path.resolve().parent
    commits, covered = collect_git_history(
        snap.story_ids, git=git or _default_git(repo), base=base
    )
    learnings = extract_learnings(snap, commits)
    return {
        "schema": REPORT_SCHEMA,
        "run_id": snap.run_id,
        "scope": snap.scope,
        "run_status": snap.status,
        "repo": db_path.resolve().parent.name,
        "ledger": str(db_path),
        "generated_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "inputs": {
            "stories": len(snap.story_ids),
            "stages": len(snap.stages),
            "failed_stages": sum(1 for s in snap.stages if s["status"] == "FAILED"),
            "events": len(snap.events),
            "stalls": len(snap.stalls),
            "commits": len(commits),
            "stories_with_git_history": len(covered),
        },
        "scoring": {
            "confidence": "frequency × consistency",
            "frequency": f"min(1, occurrences / {FREQUENCY_SATURATION})",
            "consistency": "stories affected / stories in run",
            "min_occurrences": MIN_OCCURRENCES,
            "chronic_attempts": CHRONIC_ATTEMPTS,
        },
        "learnings": [asdict(ln) for ln in learnings],
    }


def write_report(report: dict[str, Any], store_dir: Path) -> Path:
    """Write ``<store>/<repo>/<run_id>.json`` (overwriting a previous post-mortem)."""
    path: Path = Path(store_dir) / str(report["repo"]) / f"{report['run_id']}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(report, indent=2, default=str) + "\n", encoding="utf-8")
    tmp.replace(path)
    return path
