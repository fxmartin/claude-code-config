# ABOUTME: A newer run retires the stopped registry records of the same scope (Story 35.5-012).
# ABOUTME: Cover is judged on resolved story/issue ids; live, partly covered or unpushed runs stay.

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from sdlc.discovery import canonical_scope, discover_queue
from sdlc.registry import Registry, RunRecord, pid_alive

__all__ = [
    "STOPPED_STATUSES",
    "ScopeCover",
    "SupersedeResult",
    "resolve_scope_cover",
    "scope_covers",
    "supersede_stopped_runs",
]

# The recorded statuses of a run that stopped and now waits on FX for a decision.
STOPPED_STATUSES = frozenset({"FAILED", "ABORTED", "NEEDS_ATTENTION"})

_ISSUE_TOKEN = re.compile(r"issue-(\d+)$", re.IGNORECASE)
_SCOPE_SEP = re.compile(r"[,\s]+")


@dataclass(frozen=True)
class ScopeCover:
    """What a run's scope stands for: the ids it works on, compared as sets.

    ``all_issues`` is the batch scope ``issues-all``, whose issue numbers are not
    known until the run lists them; ``label`` (the canonical scope string) is the
    fallback for a scope that resolves to nothing, such as a repo whose epic files
    have moved on since the older run.
    """

    ids: frozenset[str]
    label: str
    all_issues: bool = False


def resolve_scope_cover(scope: str, root: Path) -> ScopeCover:
    """``scope`` resolved to the story or issue ids it covers under ``root``.

    Compared on ids, never on the scope string: ``epic-08`` covers ``08.2-004``.
    """
    text = scope.strip().lower()
    label = canonical_scope(text)
    if text.startswith("issues-"):  # `issues-all`, or `issues-3,5` (numbers after the prefix)
        rest = text[len("issues-"):]
        if rest == "all":
            return ScopeCover(frozenset(), label, all_issues=True)
        numbers = [n for n in _SCOPE_SEP.split(rest) if n.isdigit()]
        return ScopeCover(frozenset(f"issue-{int(n)}" for n in numbers), label)
    ids: set[str] = set()
    for token in (t for t in _SCOPE_SEP.split(text) if t):
        issue = _ISSUE_TOKEN.match(token)
        if issue:
            ids.add(f"issue-{int(issue.group(1))}")
        else:
            ids.update(story.id for story in discover_queue(token, root))
    return ScopeCover(frozenset(ids), label)


def scope_covers(new: ScopeCover, old: ScopeCover) -> bool:
    """True when every id ``old`` works on is one ``new`` works on too.

    The same canonical scope always covers itself, even when it resolves to no ids.
    """
    if new.label == old.label:
        return True
    if old.all_issues:
        return new.all_issues
    if not old.ids:
        return False  # unresolvable and not the same scope: nothing to prove it covered
    if new.all_issues:
        return all(i.startswith("issue-") for i in old.ids)
    return old.ids <= new.ids


@dataclass
class SupersedeResult:
    superseded: list[RunRecord] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def _recorded_branches(db: str, run_id: str) -> list[str]:
    """Branches the older run's ledger recorded for its stories; none when unreadable."""
    path = Path(db)
    if not path.is_file():
        return []
    try:
        with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as conn:
            rows = conn.execute(
                "SELECT DISTINCT branch FROM stories WHERE run_id = ? AND branch != ''",
                (run_id,),
            ).fetchall()
    except sqlite3.Error:
        return []
    return [row[0] for row in rows if row[0]]


def _is_stopped(record: RunRecord) -> bool:
    """A parked/failed/aborted run no process owns — never a live one (its pid answers)."""
    if record.status not in STOPPED_STATUSES:
        return False
    return bool(record.finished_at) or not pid_alive(record.pid)


def supersede_stopped_runs(
    registry: Registry,
    new: RunRecord,
    *,
    root: Path,
    unpushed: Callable[[Path, str], tuple[int, str]] | None = None,
) -> SupersedeResult:
    """Mark every stopped run of ``new``'s repo that ``new`` took over as superseded.

    A record is retired only when it is stopped and not live, not ``new`` itself,
    not newer than ``new``, not already superseded, and ``new``'s scope covers all
    of its scope. A record whose branch holds commits not on the remote, on a
    branch ``new`` will not work on, is left in place with a warning: retiring it
    would hide the only trace of that work. ``unpushed`` is the git probe (the
    build's ``_unpushed_commits`` by default), injectable for tests.
    """
    if unpushed is None:
        from sdlc.build import _unpushed_commits

        unpushed = _unpushed_commits
    probe = unpushed

    result = SupersedeResult()
    new_cover = resolve_scope_cover(new.scope, root)
    new_branches = {f"feature/{i}" for i in new_cover.ids}
    for old in registry.records():
        if (
            old.run_id == new.run_id
            or old.repo != new.repo
            or old.superseded_by
            or not _is_stopped(old)
            or (old.started_at and new.started_at and old.started_at > new.started_at)
            or not scope_covers(new_cover, resolve_scope_cover(old.scope, root))
        ):
            continue
        stranded = next(
            (
                branch for branch in _recorded_branches(old.db, old.run_id)
                if branch not in new_branches and probe(root, branch)[0] > 0
            ),
            None,
        )
        if stranded is not None:
            result.warnings.append(
                f"warning: run {old.run_id[:8]} stays listed — branch {stranded} holds "
                f"commits not on the remote and run {new.run_id[:8]} works on another branch"
            )
            continue
        registry.mark_superseded(old.run_id, new.run_id)
        result.superseded.append(old)
    return result
