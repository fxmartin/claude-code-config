# ABOUTME: Deterministic build-stories state machine ported from the skill (7.3-001).
# ABOUTME: Owns preflight, cohorts, agent dispatch, schema validation, ledger writes.

from __future__ import annotations

import concurrent.futures
import functools
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Callable, Iterable, Iterator, Mapping, Protocol, Sequence, TypeVar

from sdlc.capability import (
    ProbeStatus,
    preflight_harness,
    probe_rate_limit,
    resolve_capabilities,
)
from sdlc import __version__
from sdlc import build_issue
from sdlc import change_class
from sdlc import coverage_precheck
from sdlc import install_guard
from sdlc import teardown
from sdlc.degradation import evaluate_degradations
from sdlc.cohort import Story, compute_cohorts, truncate_queue
from sdlc.commitlint import (
    build_commit_header,
    lint_commit_message,
    load_commitlint_config,
)
from sdlc.contracts import (
    AGENT_SCHEMAS,
    RESULT_START_MARKER,
    ContractError,
    _result_wrapper,  # re-exported for build.py prompt rendering (issue #435 move)
)
from sdlc.cost_estimate import (
    PRICE_TABLE_VINTAGE,
    BatchProjection,
    CostEstimateConfig,
    StageEstimate,
    blended_usd_per_million,
    estimate_stage,
    notional_cost,
    project_batch,
    usage_cost,
)
from sdlc.discovery import canonical_scope
from sdlc.doc_currency import doc_currency_enabled
from sdlc.dispatch import (
    AgentDispatchError,
    AgentResult,
    ContextOverflowError,
    RateLimitError,
    SandboxUnavailableError,
    dispatch_agent,
    sandbox_enabled,
)
from sdlc.harness import DEFAULT_HARNESS, resolve_harness
from sdlc.predictor import (
    PredictorHistory,
    StoryFeatures,
    StoryPrediction,
    predict_story,
)
from sdlc.model_routing import (
    EscalationSignal,
    ModelRoutingConfig,
    OVERRIDE_FILENAME as MODEL_ROUTING_OVERRIDE_FILENAME,
    config_from_snapshot,
    EffortChoice,
    escalate_model,
    is_routing_off,
    load_routing_config,
    repo_predict_setting,
    resolve_model_id,
    routing_banner,
    routing_config,
    routing_snapshot,
    select_effort,
    select_model,
    TIER_MODEL_IDS,
)
from sdlc.notify import notify
from sdlc.progress import ProgressCoalescer, UsageAccumulator, map_stream_event
from sdlc.rate_limit import RateLimitSignal, WindowQuota, seconds_until_reset, within_wait_cap
from sdlc.issue_host import (
    CR_FAILED,
    CR_NONE,
    CR_PENDING,
    CR_SUCCESS,
    CR_UNKNOWN,
    GITHUB,
    GITHUB_CR_TERMS,
    GITLAB,
    SUPPORTED_HOSTS,
    ChangeRequestChecks,
    ChangeRequestTerms,
    IssueHostAdapter,
    IssueHostError,
)
from sdlc.risk_gate import RISK_APPROVED_LABEL, RISK_LABEL
from sdlc.registry import WORKER_ENV, Registry, RunRecord
from sdlc.usage import usage_is_tracked

# Maximum bugfix iterations per story before giving up — mirrors the skill's
# "max 2 bugfix iterations" rule (Step 5d2) so behaviour matches the playbook.
MAX_BUGFIX_ATTEMPTS = 2

# Issue #527: a review rejection whose findings spread across several changes
# needs more rounds than a single-line one — the cellar stories that never
# converged all carried multi-file findings. A review that reported at least this
# many requested changes gets `MAX_BUGFIX_ATTEMPTS_SPREAD` rounds instead of the
# flat constant; every other stage (and every narrow rejection) is unchanged.
BUGFIX_SPREAD_THRESHOLD = 3
MAX_BUGFIX_ATTEMPTS_SPREAD = 3

# Story 12.1-002: recursion-guard sentinel. The controller exports this in the
# environment of any test suite it runs during preflight; the `build`/`dashboard`
# verbs short-circuit when they see it, so a project test that invokes the
# controller's own verbs bare cannot recurse into real orchestration
# (pytest-within-pytest) or bind a server — which would hang the parent build.
# The controller's own unit tests never set it, so legitimate CLI coverage runs
# unchanged.
IN_TEST_ENV_VAR = "SDLC_IN_TEST"

# Per-test timeout (seconds) added to the detected pytest command when the
# project ships pytest-timeout, so a single hanging test fails fast instead of
# stalling the whole suite until the (much larger) preflight timeout. Best-effort
# and graceful: applied only when the plugin is present, like `-n auto` for xdist.
PER_TEST_TIMEOUT = 60


def in_test_sentinel() -> bool:
    """True when the in-test sentinel env var is set to a truthy value.

    Truthy values: ``1``/``true``/``yes``/``on`` (case-insensitive). Anything
    else — including unset, empty, ``0``, ``false`` — is False.
    """
    return os.environ.get(IN_TEST_ENV_VAR, "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }

# Maximum commit-message re-asks after a commitlint violation (Story 12.2-002).
# Bounded like the bugfix loop: try to get a compliant header before the work
# reaches a PR, but never spin forever over a cosmetic message issue.
MAX_COMMITLINT_REASK = 2

# How long a contended ledger writer waits out the WAL writer lock before it
# errors with "database is locked" (Story 17.1-002). WAL allows concurrent
# readers plus a single writer, so when several parallel-cohort workers write at
# once SQLite serializes them; the busy_timeout makes the losers *retry
# internally* for this window rather than fail immediately. Set explicitly on the
# write connection so the guarantee never silently depends on Python's implicit
# ``sqlite3.connect`` default. At least as generous as the read side's 2000ms.
LEDGER_BUSY_TIMEOUT_MS = 5000

# Canonical ledger DDL. Kept in sync with state/schema.sql (Epic-04). Embedded
# here so the controller can create a ledger even when installed standalone via
# `uv tool install` with no repo checkout in reach.
_SCHEMA_DDL = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS runs (
    id              TEXT PRIMARY KEY,
    scope           TEXT,
    started_at      TIMESTAMP,
    finished_at     TIMESTAMP,
    mode            TEXT,
    total_stories   INTEGER DEFAULT 0,
    completed       INTEGER DEFAULT 0,
    failed          INTEGER DEFAULT 0,
    status          TEXT NOT NULL,
    actor           TEXT,                           -- host login that drove the run (Story 22.5-001).
    -- Story 28.4-001: the run's fully-resolved routing config (profile + effective
    -- per-stage map + escalation thresholds after every override), frozen as JSON
    -- at run creation and replayed verbatim by every resume.
    model_routing   TEXT,
    -- Issue #543: the run's fully-resolved role->harness map (after --harness, the
    -- repo `.sdlc-harness.yaml`, and the registry `default:`), frozen as JSON at
    -- run creation and replayed verbatim by every resume.
    harness_routing TEXT
);

CREATE TABLE IF NOT EXISTS stories (
    run_id          TEXT NOT NULL,
    story_id        TEXT NOT NULL,
    epic_id         TEXT,
    title           TEXT,
    priority        TEXT,
    points          INTEGER,                        -- descriptive scope label only (Story 28.2-001).
    agent_type      TEXT,
    branch          TEXT,
    pr_number       INTEGER,
    current_stage   TEXT,
    status          TEXT NOT NULL,
    wave            INTEGER,
    dependencies    TEXT,
    worktree_path   TEXT,
    merge_sha       TEXT,
    -- Story 28.2-001 predictor features, extracted at discovery time. NULL means
    -- unknown (the epic did not state enough to compute it), never a real zero.
    ac_count        INTEGER,                        -- acceptance criteria stated.
    dep_depth       INTEGER,                        -- longest dependency chain.
    scope_proxy     INTEGER,                        -- distinct files/areas named.
    -- Story 28.2-002 prediction-vs-actual reconciliation. The predicted columns
    -- are written before dispatch, the actual ones after the story reaches a
    -- terminal status, so the post-run reconciliation is a join on this row and
    -- never a re-computation. NULL means not-predicted / not-yet-reconciled.
    predicted_tokens      INTEGER,                  -- pre-dispatch token forecast.
    predicted_rework_prob REAL,                     -- pre-dispatch P(review retry | bugfix).
    predictor_version     TEXT,                     -- model version that produced them.
    prediction_confidence TEXT,                     -- 'high' | 'low' (thin history/unknown feature).
    actual_tokens         INTEGER,                  -- measured total across the story's stages.
    actual_rework         INTEGER,                  -- 1 when the story entered retry/bugfix.
    PRIMARY KEY (run_id, story_id),
    FOREIGN KEY (run_id) REFERENCES runs(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS stages (
    run_id              TEXT NOT NULL,
    story_id            TEXT NOT NULL,
    stage_name          TEXT NOT NULL,
    attempt             INTEGER NOT NULL DEFAULT 1,
    status              TEXT NOT NULL,
    started_at          TIMESTAMP,
    finished_at         TIMESTAMP,
    failure_category    TEXT,
    output_path         TEXT,
    session_id          TEXT,
    input_tokens        INTEGER,
    output_tokens       INTEGER,
    cache_read_tokens   INTEGER,
    cache_creation_tokens INTEGER,
    cost_usd            REAL,
    usage_source        TEXT,
    estimated_tokens    INTEGER,
    estimated_cost_usd  REAL,
    harness             TEXT,
    model               TEXT,
    effort              TEXT,
    PRIMARY KEY (run_id, story_id, stage_name, attempt),
    FOREIGN KEY (run_id, story_id) REFERENCES stories(run_id, story_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id      TEXT,
    story_id    TEXT,
    ts          TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    level       TEXT NOT NULL,
    source      TEXT,
    message     TEXT NOT NULL,
    stage       TEXT,
    kind        TEXT
);

CREATE TABLE IF NOT EXISTS _migrations (
    version     INTEGER PRIMARY KEY,
    name        TEXT NOT NULL,
    applied_at  TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE INDEX IF NOT EXISTS idx_stories_status  ON stories(status);
CREATE INDEX IF NOT EXISTS idx_stages_status   ON stages(status);
CREATE INDEX IF NOT EXISTS idx_runs_status     ON runs(status);
CREATE INDEX IF NOT EXISTS idx_events_run_ts   ON events(run_id, ts);
"""

# story_inventory: Epic-22 (Story 22.1-001) cross-backlog cache — one row per
# story across *every* epic, keyed by the bare story id (not per-run like the
# `stories` table). The local projection the host issue mirror and the portfolio
# dashboard both render from. `status`/`owner`/`issue_ref` are written by sync and
# the build (not hand-edited); `host`+`issue_ref` together identify the remote
# item (GitHub issue number / GitLab iid, stored host-neutral as text); `harness`
# is the derived per-story harness summary (Epic-20 20.2-002). Kept as a standalone
# constant so it can be both embedded in `_SCHEMA_DDL` (fresh DB) and run by
# Migration 7 (upgrade an existing ledger), guaranteeing both paths are identical.
_STORY_INVENTORY_DDL = """
CREATE TABLE IF NOT EXISTS story_inventory (
    story_id    TEXT PRIMARY KEY,                -- bare story id, e.g. '22.1-001'.
    epic        TEXT,                            -- e.g. '22'.
    feature     TEXT,                            -- e.g. '22.1'.
    title       TEXT,
    points      INTEGER,
    risk        TEXT,                            -- 'Low' | 'Medium' | 'High'.
    status      TEXT,                            -- cached execution status (sync/build owned).
    owner       TEXT,                            -- cached read of the host assignee.
    human_status TEXT,                           -- pulled human signal: 'blocked' | 'wontfix' (Story 22.4-001).
    host        TEXT,                            -- 'github' | 'gitlab'.
    issue_ref   TEXT,                            -- GitHub issue number / GitLab iid (host-neutral text).
    harness     TEXT,                            -- derived per-story harness summary (Epic-20 20.2-002).
    updated_at  TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);
"""

# stalls: Story 27.3-004 rate-limit stall telemetry — one row per in-process
# rate-limit wait, recording the seconds the controller stalled *outside* agent
# runtime so stage durations stop being polluted by quota backoff. ``story_id``
# is NULL for a run-level wait (a resume honouring a persisted window reset);
# ``stage`` is NULL when the stall happened between dispatches (the proactive
# window gate). Kept as a standalone constant so it can be both embedded in
# ``_SCHEMA_DDL`` (fresh DB) and run by Migration 12 (upgrade an existing
# ledger), guaranteeing both paths are identical.
_STALLS_DDL = """
CREATE TABLE IF NOT EXISTS stalls (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id      TEXT NOT NULL,
    story_id    TEXT,                            -- NULL for a run-level wait.
    stage       TEXT,                            -- NULL for a between-dispatch wait.
    source      TEXT,                            -- the throttle signal source.
    waited_s    INTEGER NOT NULL,
    ts          TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);
"""

# The base DDL plus every standalone table constant, run as one script by
# ``Ledger.init()`` on a fresh DB (each statement is ``IF NOT EXISTS``).
_SCHEMA_DDL = _SCHEMA_DDL + _STORY_INVENTORY_DDL + _STALLS_DDL

_TERMINAL_RUN_STATES = {
    "DONE", "FAILED", "ABORTED", "NEEDS_ATTENTION", "AWAITING_APPROVAL",
}

# Story 35.4-005: preflight is a run phase, recorded as ``preflight``-sourced
# events — ``started: <command>``, then ``passed`` or the ``PRE_FLIGHT_*`` failure
# line — so every surface reads one run's gate from the ledger it already reads.
_PREFLIGHT_SOURCE = "preflight"
_PREFLIGHT_STARTED = "started: "
_PREFLIGHT_PASSED = "passed"


def _run_phase(
    run_status: str | None, preflight: dict | None, story_statuses: list
) -> str | None:
    """``preflight`` | ``stories`` | ``closing`` for a run, else None (Story 35.4-005).

    Only an ``IN_PROGRESS`` run has a phase: a finished run is done, and a parked
    one (``RATE_LIMITED``) is waiting, not closing. ``closing`` is a run whose
    stories have all settled but which has not yet stamped its terminal status
    (reconciliation, summary, close-out). Takes reads the caller already holds, so
    :func:`status_snapshot` derives the phase without re-reading the ledger.
    """
    if run_status != "IN_PROGRESS":
        return None
    if preflight is not None and preflight["state"] == "running":
        return "preflight"
    if story_statuses and not any(st in ("TODO", "IN_PROGRESS") for st in story_statuses):
        return "closing"
    return "stories"


def _fold_preflight(
    rows: Iterable, *, now: datetime | None = None, run_status: str | None = None
) -> dict | None:
    """The preflight state one run's ``preflight`` events describe, oldest first.

    See :meth:`Ledger.preflight_state`, which reads the rows for one run;
    :meth:`Ledger.list_runs` reads every live run's in a single query instead.
    A gate with no outcome on a run no longer ``IN_PROGRESS`` (``run_status``) is
    ``interrupted``, not ``running``: whatever closed the run — a fresh run that
    superseded it, a batch closed ``ABORTED`` — did so without the gate's process,
    so it has no elapsed to keep counting.
    """
    state: dict | None = None
    for row in rows:
        message = row["message"] or ""
        if message.startswith(_PREFLIGHT_STARTED):
            state = {
                "state": "running",
                "command": message[len(_PREFLIGHT_STARTED):],
                "reason": None,
                "started_at": row["ts"],
                "finished_at": None,
            }
        elif state is not None and message.startswith(_PREFLIGHT_PASSED):
            state.update(state="passed", finished_at=row["ts"])
        elif state is not None and message.startswith("PRE_FLIGHT_"):
            state.update(state="failed", finished_at=row["ts"], reason=message)
    if state is None:
        return None
    if state["state"] == "running" and run_status not in (None, "IN_PROGRESS"):
        state.update(state="interrupted", duration_seconds=None)
        return state
    state["duration_seconds"] = _duration_seconds(
        state["started_at"], state["finished_at"], now=now
    )
    return state


# Story statuses whose measured usage is a story's *complete* cost, so the row is
# a valid training example for the Story 28.2-002 predictor. Deliberately not
# named ``_TERMINAL_*``: `resume.py` already owns a `_TERMINAL_STORY_STATES` with
# the opposite membership ({DONE, SKIPPED} — "never re-run"), and it imports a
# long list of private names from this module, so the collision was a live
# footgun.
#
# DONE is the only status that qualifies. Every other post-dispatch status is
# *parked*, not finished (`reconcile._PARKED`): `compute_resume_plan` owes a next
# stage to any story whose pipeline is incomplete, and `run_resume` re-enters
# everything outside its own {DONE, SKIPPED}, so a FAILED / NEEDS_ATTENTION /
# AWAITING_APPROVAL story can still accrue usage. Training on one presents a
# partial total as the story's full cost and biases the cohort mean low. BLOCKED
# and SKIPPED are excluded for the opposite reason: no agent ever ran, so they
# carry no cost signal at all. On the factory's own ledger this costs 2 rows out
# of 153 — a rounding error against scoring the model on truncated totals.
_TRAINABLE_STORY_STATES = ("DONE",)

def _stage_token_sum(prefix: str = "") -> str:
    """SQL fragment summing one `stages` row's four token components.

    NULL components are absent measurements, so they contribute 0 rather than
    voiding the whole sum; callers separately check that *some* row recorded usage
    before trusting the total. ``prefix`` qualifies the columns (``"st."``) when
    the fragment sits in a correlated subquery alongside another table.
    """
    return " + ".join(
        f"COALESCE({prefix}{col},0)"
        for col in (
            "input_tokens", "output_tokens",
            "cache_read_tokens", "cache_creation_tokens",
        )
    )


def _stage_rework_predicate(prefix: str = "") -> str:
    """SQL predicate for "this stage row is evidence the story entered rework".

    Story 28.2-002 defines rework as a review retry or a bugfix loop: a ``bugfix``
    dispatch, a retried stage attempt, or a FAILED attempt. ``prefix`` qualifies
    the columns so ``status`` can never bind to ``stories.status`` by accident.

    The retry clauses are scoped to :data:`_STAGES` because ``attempt`` only means
    "retry number" on a pipeline row. The ``bugfix``/``reask``/``commitlint`` rows
    share one *monotonic per-story* sequence (``bugfix_seq``) so their inserts
    cannot collide on the stages primary key — so a second **successful**
    commit-lint amend lands at ``attempt = 2`` with nothing having been retried,
    and reading it as rework would contaminate the predictor's own target
    variable. A failed recovery dispatch is excluded for the same reason: the
    pipeline stage it serves reports the retry on its own row. (``_STAGES`` is
    defined further down the module; this is a function body, so the name is
    resolved at call time.)
    """
    pipeline = ", ".join(f"'{stage}'" for stage in _STAGES)
    return (
        f"{prefix}stage_name = 'bugfix' "
        f"OR ({prefix}stage_name IN ({pipeline}) "
        f"AND ({prefix}attempt > 1 OR {prefix}status = 'FAILED'))"
    )

# Schema migrations applied by Ledger.init() after the base DDL. Each entry is
# ``(version, name, table, columns, create_sql)``. Most entries add missing
# columns to an existing ledger idempotently (guarded by PRAGMA table_info, so a
# fresh DB created with the up-to-date DDL is a no-op); an entry whose
# ``create_sql`` is set instead runs that ``CREATE TABLE IF NOT EXISTS`` to add a
# whole new table to a pre-existing ledger (the column-add path cannot, since the
# table is absent). Each is recorded in the _migrations table so it runs at most
# once per DB. Migration 1 adds the per-stage token/cost columns to a pre-existing
# ledger without touching its rows (old stages keep NULL usage and render as "—").
_MIGRATIONS: list[tuple[int, str, str, list[tuple[str, str]], str | None]] = [
    (
        1,
        "stage usage columns",
        "stages",
        [
            ("session_id", "TEXT"),
            ("input_tokens", "INTEGER"),
            ("output_tokens", "INTEGER"),
            ("cache_read_tokens", "INTEGER"),
            ("cache_creation_tokens", "INTEGER"),
            ("cost_usd", "REAL"),
        ],
        None,
    ),
    # Migration 2 adds the sub-stage progress columns (Story 11.1-002) to a
    # pre-existing ledger. Additive and back-compatible: old event rows keep
    # NULL stage/kind and are unaffected; only the new `progress`-level rows
    # populate them. A fresh DB created from the up-to-date DDL is a no-op.
    (
        2,
        "event progress columns",
        "events",
        [
            ("stage", "TEXT"),
            ("kind", "TEXT"),
        ],
        None,
    ),
    # Migration 3 adds the pre-dispatch estimate columns (Story 14.1-002) to a
    # pre-existing ledger. Additive and back-compatible: old stage rows keep NULL
    # estimates and render as "—"; only stages dispatched after this story
    # populate them. A fresh DB created from the up-to-date DDL is a no-op.
    (
        3,
        "stage estimate columns",
        "stages",
        [
            ("estimated_tokens", "INTEGER"),
            ("estimated_cost_usd", "REAL"),
        ],
        None,
    ),
    # Migration 4 adds the wave (cohort) index + intra-queue dependency list
    # (Story 11.2-007) to a pre-existing ledger's `stories` table. Additive and
    # back-compatible: old story rows keep NULL wave/dependencies and read as
    # "no recorded parallelism structure"; only stories scheduled after this
    # story populate them. A fresh DB created from the up-to-date DDL is a no-op.
    (
        4,
        "story wave + dependency columns",
        "stories",
        [
            ("wave", "INTEGER"),
            ("dependencies", "TEXT"),
        ],
        None,
    ),
    # Migration 5 adds the per-story worktree path (Story 17.2-001) to a
    # pre-existing ledger's `stories` table. Additive and back-compatible: old
    # story rows keep NULL worktree_path (they built in the shared repo root);
    # only stories the controller isolates in a dedicated git worktree populate
    # it. A fresh DB created from the up-to-date DDL is a no-op.
    (
        5,
        "story worktree path column",
        "stories",
        [
            ("worktree_path", "TEXT"),
        ],
        None,
    ),
    # Migration 6 adds the per-stage harness (Story 20.2-002) to a pre-existing
    # ledger's `stages` table. Additive and back-compatible: old stage rows keep
    # NULL harness and the read side renders them as the built-in default
    # ``claude`` (everything before this story ran on Claude); only stages
    # dispatched after this story populate the column. A fresh DB created from
    # the up-to-date DDL is a no-op.
    (
        6,
        "stage harness column",
        "stages",
        [
            ("harness", "TEXT"),
        ],
        None,
    ),
    # Migration 7 adds the Epic-22 (Story 22.1-001) `story_inventory` cross-backlog
    # cache to a pre-existing ledger. Unlike the column-add migrations above, the
    # table is wholly new, so it carries a ``CREATE TABLE IF NOT EXISTS`` rather
    # than an ALTER column list. Additive and back-compatible: existing rows in
    # every other table are untouched; a fresh DB created from the up-to-date DDL
    # already has the table, so this is a no-op there.
    (
        7,
        "story inventory table",
        "story_inventory",
        [],
        _STORY_INVENTORY_DDL,
    ),
    # Migration 8 adds the Epic-22 (Story 22.4-001) `human_status` column to the
    # `story_inventory` table — the pulled human signal (`blocked`/`wontfix`) the
    # reconcile writes back from the host. Additive and back-compatible: older
    # ledgers keep NULL (no signal) until the next sync pulls one; a fresh DB
    # created from the up-to-date DDL already has the column, so this is a no-op.
    (
        8,
        "story inventory human_status column",
        "story_inventory",
        [
            ("human_status", "TEXT"),
        ],
        None,
    ),
    # Migration 9 adds the per-run `actor` (Story 22.5-001) to a pre-existing
    # ledger's `runs` table — the host login (`gh api user` / `glab` equivalent)
    # that drove the run. Additive and back-compatible: old run rows keep NULL
    # actor and read as "unattributed"; only runs stamped after this story
    # populate it (``unknown`` when host auth is absent — it degrades, never
    # crashes). A fresh DB created from the up-to-date DDL is a no-op.
    (
        9,
        "run actor column",
        "runs",
        [
            ("actor", "TEXT"),
        ],
        None,
    ),
    # Migration 10 adds the GitLab/GitHub merge sha (Story 23.2-003) to a
    # pre-existing ledger's `stories` table — the merge commit a story landed at,
    # recorded when the merge stage succeeds so the ledger marks the story DONE
    # *with* the merge sha (AC3). Additive and back-compatible: old story rows
    # keep NULL merge_sha (they predate the capture); only stories merged after
    # this story populate it. A fresh DB created from the up-to-date DDL is a
    # no-op.
    (
        10,
        "story merge sha column",
        "stories",
        [
            ("merge_sha", "TEXT"),
        ],
        None,
    ),
    # Migration 11 adds the per-stage resolved model (Issue #427) to a
    # pre-existing ledger's `stages` table, mirroring Migration 6's harness
    # column. Additive and back-compatible: old stage rows keep NULL model and
    # the harness-aware history ladder treats them as the widest (any) cohort
    # only, never polluting the harness+model bucket; only stages dispatched
    # after this migration populate it. A fresh DB created from the up-to-date
    # DDL is a no-op.
    (
        11,
        "stage model column",
        "stages",
        [
            ("model", "TEXT"),
        ],
        None,
    ),
    # Migration 12 adds the Story 27.3-004 `stalls` rate-limit stall table to a
    # pre-existing ledger. Like Migration 7 the table is wholly new, so it
    # carries a ``CREATE TABLE IF NOT EXISTS`` rather than an ALTER column list.
    # Additive and back-compatible: rows in every other table are untouched;
    # runs that predate the capture simply have no stall rows and read as "no
    # stalls recorded". A fresh DB created from the up-to-date DDL is a no-op.
    (
        12,
        "rate-limit stalls table",
        "stalls",
        [],
        _STALLS_DDL,
    ),
    # Migration 13 adds the Story 28.2-001 predictor features (acceptance-criteria
    # count, dependency depth, scope proxy) to a pre-existing ledger's `stories`
    # table. Additive and back-compatible: rows written before this migration keep
    # NULL features, which the predictor reads as *unknown* (missing) rather than
    # as a real zero, and every existing column — `points` included — is untouched.
    # A fresh DB created from the up-to-date DDL is a no-op.
    (
        13,
        "story predictor feature columns",
        "stories",
        [
            ("ac_count", "INTEGER"),
            ("dep_depth", "INTEGER"),
            ("scope_proxy", "INTEGER"),
        ],
        None,
    ),
    # Migration 14 adds the per-stage `usage_source` provenance flag (Story
    # 28.1-001) to a pre-existing ledger's `stages` table. NULL means the usage
    # was recorded live by dispatch (or not at all); the ledger-vs-logs
    # reconciliation stamps `log-result` / `log-recovered` on the rows it
    # backfills, so a token figure summed from a crashed session's stream (cost
    # unavailable) is never mistaken for an authoritative, costed measurement.
    # Additive and back-compatible; a fresh DB created from the up-to-date DDL is
    # a no-op.
    (
        14,
        "stage usage source column",
        "stages",
        [
            ("usage_source", "TEXT"),
        ],
        None,
    ),
    # Migration 15 adds the per-run frozen routing snapshot (Story 28.4-001) to a
    # pre-existing ledger's `runs` table, and — uniquely among these migrations —
    # carries a *data* backfill (see `_MIGRATION_BACKFILLS`). The column add alone
    # would be unsafe: every run created before this migration persisted
    # `model_profile: ""`, which meant "routing off, CLI default everywhere" under
    # the Story 14.2-001 semantics but resolves to Balanced under the new default.
    # Resuming such a run must not silently upgrade it, so the backfill stamps
    # each existing run with an explicit routing-off snapshot, freezing it at the
    # behaviour it originally ran with. New runs stamp their own snapshot at
    # creation, so this backfill is needed exactly once.
    (
        15,
        "run model routing snapshot column",
        "runs",
        [
            ("model_routing", "TEXT"),
        ],
        None,
    ),
    # Migration 16 adds the Story 28.2-002 prediction-vs-actual columns to a
    # pre-existing ledger's `stories` table. The predicted trio is written before
    # dispatch and the actual pair after the story reaches a terminal status, so
    # the reconciliation is a join on one row. Additive and back-compatible: rows
    # written before this migration keep NULL (never predicted / never
    # reconciled), which the quality report *excludes* from its sample rather than
    # scoring as a zero-error hit. A fresh DB created from the up-to-date DDL is a
    # no-op.
    (
        16,
        "story prediction columns",
        "stories",
        [
            ("predicted_tokens", "INTEGER"),
            ("predicted_rework_prob", "REAL"),
            ("predictor_version", "TEXT"),
            ("prediction_confidence", "TEXT"),
            ("actual_tokens", "INTEGER"),
            ("actual_rework", "INTEGER"),
        ],
        None,
    ),
    # Migration 17 adds the per-run frozen harness map (Issue #543) to a
    # pre-existing ledger's `runs` table, mirroring Migration 15's model-routing
    # snapshot — and, like Migration 15, it carries a *data* backfill (see
    # `_MIGRATION_BACKFILLS`). The column add alone would leave the very runs the
    # issue is about broken: a run created *before* this migration by a
    # Codex-routed repo dispatched on Codex but persisted that nowhere, so a NULL
    # column would read as "unrouted" and resume it onto Claude — exactly the
    # defect. The backfill recovers each such run's map from the evidence the run
    # itself left behind. A fresh DB created from the up-to-date DDL is a no-op.
    (
        17,
        "run harness routing column",
        "runs",
        [
            ("harness_routing", "TEXT"),
        ],
        None,
    ),
    # Migration 18 (Story 34.4-001) records the `--effort` level a stage attempt
    # dispatched with. NULL means no level was passed (routing off, unmapped
    # stage, or the model/harness does not support effort) — old rows stay NULL.
    (
        18,
        "stage effort column",
        "stages",
        [("effort", "TEXT")],
        None,
    ),
]

# The `harness` event line `_log_harness_preflight` writes at run creation for
# every routed run (Issue #426/#454). It states the run's *effective* role->harness
# map — resolved from `--harness`, the repo `.sdlc-harness.yaml`, and the registry
# default — before a single stage dispatches, which makes it a lossless record of
# the map Issue #543's freeze now persists on the run row.
_HARNESS_ROUTING_EVENT_PREFIX = "harness routing: "


def _parse_harness_routing_event(message: str) -> dict[str, str]:
    """Parse a ``harness routing: build=claude review=codex …`` event line.

    Returns the ``{role: harness}`` map it states, or ``{}`` when the line is not
    a routing line or any token is malformed — a partially-parsed map would be
    worse than none, since it would freeze a run onto a *subset* of its routing.
    """
    if not message.startswith(_HARNESS_ROUTING_EVENT_PREFIX):
        return {}
    parsed: dict[str, str] = {}
    for token in message[len(_HARNESS_ROUTING_EVENT_PREFIX):].split():
        role, sep, harness = token.partition("=")
        if not sep or not role or not harness:
            return {}
        parsed[role] = harness
    return parsed


def _backfill_harness_routing(conn: sqlite3.Connection) -> None:
    """Recover the frozen role->harness map for runs created before Migration 17.

    Those runs resolved a map at build time and dispatched on it, but persisted it
    nowhere — so leaving the new column NULL would read as "unrouted" and resume a
    Codex repo's in-flight run onto Claude, which is Issue #543 itself.

    Recovery is **exact or nothing**, from exactly one source: the
    ``harness routing: <role>=<harness> …`` event every routed run logs at run
    creation (Issue #426/#454). That line is written *before* the first dispatch and
    states the whole effective map, so it is lossless and a later resume that
    mis-dispatched on Claude cannot have corrupted it. A run with **no** such event
    had no map (the line is only written when one is set), so it is correctly left
    NULL and keeps the unrouted fast path.

    Recorded stage harnesses are deliberately **not** used as a second source.
    Inferring "every stage ran on codex, so the whole run was codex" cannot
    distinguish a whole-repo default from a mixed map (``build=codex,
    review=claude``) whose Claude roles simply had not run yet — so it would
    silently reroute a role the run deliberately ran on Claude. A wrong guess here
    changes the executing agent and permissions posture, which is the very harm
    this issue is about, so a run the event cannot vouch for keeps today's
    behaviour. Those runs are limited to the two releases between the
    ``.sdlc-harness.yaml`` feature and the event line (v2.16.0–v2.17.1); resume one
    with ``SDLC_AGENT_CMD`` set, or start a fresh run, to put it back on Codex.

    Best-effort by construction: an unparseable line or a missing `events` table
    simply recovers nothing. Idempotent — it only ever writes NULL columns.
    """
    tables = {
        r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
    }
    if "events" not in tables:
        return
    unrouted = {
        r[0] for r in conn.execute(
            "SELECT id FROM runs WHERE harness_routing IS NULL"
        ).fetchall()
    }
    if not unrouted:
        return

    recovered: dict[str, dict[str, str]] = {}
    # Earliest first, so the run-creation line wins over any later duplicate.
    rows = conn.execute(
        "SELECT run_id, message FROM events "
        "WHERE source = 'harness' AND message LIKE ? ORDER BY id",
        (f"{_HARNESS_ROUTING_EVENT_PREFIX}%",),
    ).fetchall()
    for run_id, message in rows:
        if run_id not in unrouted or run_id in recovered:
            continue
        parsed = _parse_harness_routing_event(message or "")
        if parsed:
            recovered[run_id] = parsed

    for run_id, harness_map in recovered.items():
        conn.execute(
            "UPDATE runs SET harness_routing = ? WHERE id = ? "
            "AND harness_routing IS NULL",
            (json.dumps(harness_map), run_id),
        )


# Data backfills keyed by migration version, executed *after* that migration's
# column adds and inside the same transaction, so a migration can correct the
# meaning of existing rows and not just widen them. Keyed rather than inlined in
# `_MIGRATIONS` so the common (schema-only) entries keep their 5-tuple shape. A
# value is either a single SQL statement or a callable taking the open connection
# (Issue #543's recovery needs to parse an event line, which SQL cannot).
_MIGRATION_BACKFILLS: dict[int, str | Callable[[sqlite3.Connection], None]] = {
    # Story 28.4-001: freeze every pre-flip run at routing-off (see Migration 15).
    15: (
        "UPDATE runs SET model_routing = "
        "'{\"profile\": \"off\", \"stage_models\": {}, \"overrides\": {}, "
        "\"agent_cmd\": \"\", \"legacy\": true}' "
        "WHERE model_routing IS NULL"
    ),
    # Issue #543: recover each pre-freeze run's map so a routed run in flight at
    # upgrade time resumes on the harness it started on (see Migration 17).
    17: _backfill_harness_routing,
}


def _apply_migrations(conn: sqlite3.Connection) -> None:
    """Apply pending schema migrations on an open connection (idempotent).

    Adds any missing columns via ``ALTER TABLE`` and records each applied
    version in ``_migrations``. Identifiers come from the internal ``_MIGRATIONS``
    table (never user input), so the f-string interpolation is safe — SQLite
    cannot parametrise column/table names.

    The bookkeeping ``_migrations`` table is created on the fly if missing:
    ``init`` already creates it via the base DDL, but ``ensure_migrated`` runs
    against a pre-existing ledger that may predate the migration framework
    entirely (exactly the ledger Migration 1 targets), so this function cannot
    assume the table exists.

    The idempotency check is name-aware, not version-only (Issue #621): a
    ledger bootstrapped before the migration renumbering can hold a stale
    ``(1, 'init')`` row that predates Migration 1's current identity ("stage
    usage columns"). A version-only check would treat that row as proof
    migration 1 already ran and skip it forever, permanently missing the six
    usage columns while every later migration applies normally. Comparing the
    recorded name catches the mismatch and re-runs (and re-records) that
    migration; the column-add logic below is already idempotent via the
    ``PRAGMA table_info`` guard, so re-running it on a ledger that legitimately
    has the columns is a no-op.
    """
    conn.execute(
        "CREATE TABLE IF NOT EXISTS _migrations ("
        "version INTEGER PRIMARY KEY, name TEXT NOT NULL, "
        "applied_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP)"
    )
    applied = {
        r[0]: r[1] for r in conn.execute("SELECT version, name FROM _migrations").fetchall()
    }
    for version, name, table, columns, create_sql in _MIGRATIONS:
        if applied.get(version) == name:
            continue
        # A table-creation migration brings a wholly new table onto a pre-existing
        # ledger (the column-add path below cannot, since PRAGMA table_info is
        # empty for an absent table). The DDL is ``CREATE TABLE IF NOT EXISTS``, so
        # it is a no-op when ``init`` already created the table from the base DDL.
        if create_sql:
            conn.executescript(create_sql)
        # A pre-framework ledger may be missing the target table entirely (a
        # partial ancient DB). PRAGMA table_info returns empty for an absent
        # table, so guard the ALTERs on table existence and still record the
        # version: if the table is later created it comes from the up-to-date
        # DDL, which already carries the column.
        existing = {row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        if existing:
            for col, col_type in columns:
                if col not in existing:
                    conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {col_type}")
            # A data backfill runs only once its table exists and its columns have
            # been added — it corrects the *meaning* of pre-existing rows (Story
            # 28.4-001's routing-off freeze), so it is scoped to rows the new
            # column left NULL and is a no-op on a fresh DB with no rows.
            backfill = _MIGRATION_BACKFILLS.get(version)
            if callable(backfill):
                backfill(conn)
            elif backfill:
                conn.execute(backfill)
        conn.execute(
            "INSERT OR REPLACE INTO _migrations(version, name) VALUES (?, ?)",
            (version, name),
        )


# Boolean flags the build subcommand accepts. Kept identical to the skill's
# argument-hint so `sdlc build $ARGUMENTS` is a drop-in for `/build-stories`.
_BOOL_FLAGS = {
    "--dry-run": "dry_run",
    "--auto": "auto",
    "--skip-coverage": "skip_coverage",
    "--sequential": "sequential",
    "--skip-preflight": "skip_preflight",
    "--rebuild": "rebuild",
    # Story 13.4-002: run dispatched agents inside the container sandbox.
    "--sandbox": "sandbox",
    # Story 28.2-002: compute + record the per-story cost/rework prediction.
    "--predict": "predict",
    # Issue #590: start anyway on a dirty shared checkout (opt-out of the guard).
    "--allow-dirty": "allow_dirty",
    # Issue #654: start anyway with a host-auth role on an undenied harness.
    "--allow-undenied": "allow_undenied",
}


# ---------------------------------------------------------------------------
# Options + argument parsing
# ---------------------------------------------------------------------------

# Sentinel distinguishing "model-routing config not yet resolved" from a
# resolved value of None (routing off). Stored on BuildOptions._model_config so
# the per-repo override file is read at most once per run, not once per stage.
_UNRESOLVED: object = object()


@dataclass
class BuildOptions:
    """Parsed `sdlc build` arguments — the same surface the skill exposes."""

    scope: str = "all"
    dry_run: bool = False
    auto: bool = False
    skip_coverage: bool = False
    # Issue #608: override host auto-detection for the deterministic CR open —
    # the escape hatch `sdlc issues init --host` already has. Unset (None)
    # leaves the resolution order (this -> the story's own `story_inventory`
    # mapping -> URL auto-detect) untouched.
    host: str | None = None
    limit: int = 0
    sequential: bool = False
    # Story 17.1-001: bounded concurrent cohort execution. ``concurrency`` is the
    # worker cap a ``parallel`` run dispatches a cohort's ready stories through
    # (default 5). ``--sequential`` forces an effective cap of 1 — the byte-for-byte
    # serial path — regardless of this value; see :func:`effective_concurrency`.
    concurrency: int = 5
    coverage_threshold: int = 90
    skip_preflight: bool = False
    rebuild: bool = False
    # 1800, not 600: a ceiling that cannot fit a repo's suite aborts *every*
    # build there, deterministically, before anything is dispatched. Measured
    # on fxmartin/nix-install — `make test` reached test 1080 of 1336 when the
    # old 600s fired, so that suite needs ~730s and grows with every story
    # that adds coverage. Waiting longer on a genuinely hung suite is the
    # cheaper failure: `--preflight-timeout` tunes the outliers and
    # `--skip-preflight` bypasses entirely, but a default nobody can discover
    # without reading the source blocks a whole repo (claude-code-config#688).
    preflight_timeout: int = 1800
    # Issue #590: opt out of the dirty-shared-checkout guard. Default False =
    # refuse to start when the repo root carries uncommitted tracked changes,
    # because an agent that hits the resulting failed `git checkout -b` has been
    # seen stashing them itself — an untracked stash a crash then strands.
    allow_dirty: bool = False
    # Issue #654: opt out of the undenied-host-auth guard. Default False = refuse
    # to start when a host-auth role (merge, and by default review) is routed to a
    # harness that renders no deny baseline, because that agent would hold
    # gh/glab credentials with the Story 13.1-001 secret/egress floor silently
    # dropped. Setting it True proceeds and records a `warn` ledger event naming
    # the role and harness — the explicit-bypass half of the `--allow-dirty`
    # pattern, never a silent downgrade.
    allow_undenied: bool = False
    # Story 14.1-001: per-run token budget gate. ``budget`` is the token ceiling
    # (the governance primitive — 0 means no ceiling, today's behaviour). A
    # ``$``-denominated budget is accepted as a convenience and converted to the
    # notional API-equivalent token ceiling; the original dollars are kept in
    # ``budget_usd`` only for the labelled-notional display. ``budget_policy`` is
    # ``pause`` (NEEDS_ATTENTION-style resumable hold) or ``abort`` (terminal).
    budget: int = 0
    budget_usd: float | None = None
    budget_policy: str = "pause"
    # Story 14.1-003: Max rate-limit / quota awareness with automatic resume.
    # ``rate_limit_max_wait_s`` is the in-process auto-wait cap (~one window): a
    # reset within it is waited out and the same run auto-resumes; a reset beyond
    # it durably parks for `sdlc resume`. ``window_budget`` (tokens; 0 = off, rely
    # only on agent rate-limit signals) is a *configured* per-window token budget
    # tracked from the 11.1-003 accrual; ``window_s`` is its rolling-window length
    # and ``rate_limit_threshold`` (< 1.0) pauses *near* the limit, not only at it.
    rate_limit_max_wait_s: int = 18000  # ~5h, one Max rolling window
    window_budget: int = 0
    window_s: int = 18000
    rate_limit_threshold: float = 1.0
    # Story 14.2-001: per-task model routing. ``model_profile`` selects the
    # per-stage model map. Story 28.4-001 flipped its default: **unset** ("") now
    # resolves to the shipped "balanced" map, and only an explicit "off" / "none"
    # falls back to the CLI default model for every stage. "quality-first" /
    # "quota-max" are the documented alternatives. ``model_overrides`` maps a
    # stage to an explicit model that *wins* over the map (the per-stage escape
    # hatch). ``model_routing_snapshot`` is the run's frozen, fully-resolved
    # routing config (Story 28.4-001): when set it is replayed verbatim and the
    # profile/override file are never re-read, which is how a resume routes
    # identically to the run it resumes. ``_model_config`` memoizes the resolved
    # config so the per-repo override file is read at most once per run.
    model_profile: str = ""
    model_overrides: dict[str, str] = field(default_factory=dict)
    model_routing_snapshot: dict = field(default_factory=dict)
    _model_config: object = field(default=_UNRESOLVED, repr=False, compare=False)
    # Story 14.1-002: pre-dispatch cost-estimate gate. ``cost_estimate_threshold``
    # is a per-stage token ceiling for the *estimate* (0 = off → estimate is still
    # computed and recorded, but never warns or gates). A ``$``-denominated value
    # is accepted as a convenience and converted to the notional API-equivalent
    # token count, mirroring ``--budget``. When an estimate crosses the threshold
    # the controller warns; interactively (no ``--auto``) it gates the stage before
    # any spend, in ``--auto`` it proceeds.
    cost_estimate_threshold: int = 0
    # Story 14.2-002: per-request thinking-token cap surfaced to dispatched agents
    # as ``MAX_THINKING_TOKENS`` (bounds hidden extended-thinking cost on long
    # runs). 0 = no cap → behaviour unchanged (the agent's default thinking
    # budget). It is a per-run constant, bound onto the real dispatch seam in
    # :func:`_resolve_dispatch`; auto-compaction stays at Claude Code's default.
    thinking_cap: int = 0
    # Story 13.4-002: run every dispatched agent inside a no-egress, cap-dropped,
    # non-root container with the worktree bind-mounted — the recommended path for
    # an untrusted repo. False = host path (today's default). Bound onto the real
    # dispatch seam in :func:`_resolve_dispatch`; persisted per run so a resume
    # keeps the isolation. ``SDLC_SANDBOX`` is the env equivalent honoured directly
    # at the dispatch boundary, so it covers runs this flag never threaded through.
    sandbox: bool = False
    # Story 20.2-001: per-role harness routing. ``harness_map`` maps a pipeline
    # role (build/coverage/review/merge/docs; ``qa`` aliases ``coverage``) to the
    # harness that runs it, e.g. ``{"build": "claude", "review": "codex"}``. Empty
    # = today's behaviour (every role on the built-in ``claude`` default). Parsed
    # eagerly from ``--harness=`` and resolved/validated against the registry in
    # the CLI preflight so an unknown/disabled harness fails fast (no half-run).
    harness_map: dict[str, str] = field(default_factory=dict)
    # Story 23.2-002: gate the merge on the change request's CI/pipeline status.
    # Before the merge stage dispatches, the controller polls the CR's normalised
    # CI status (the `gh pr` check rollup / the GitLab MR pipeline, via the
    # adapter) and only proceeds on green — a red/timed-out pipeline routes the
    # story into the bugfix loop, exactly as a failed merge does. ``ci_gate_timeout_s``
    # bounds the poll so a never-finishing pipeline can never hang the run (0 = a
    # single status read, no wait); ``ci_gate_poll_s`` is the between-poll
    # interval; ``ci_gate_no_ci`` degrades a project with *no* CI signal — ``allow``
    # warns and merges (today's behaviour), ``deny`` blocks. The gate is a no-op for
    # a story with no host mapping or no CR ref, so the unmapped path is unchanged.
    ci_gate_timeout_s: int = 1800
    ci_gate_poll_s: int = 30
    ci_gate_no_ci: str = "allow"
    # Story 28.2-002: compute + record a per-story predicted token cost and
    # predicted rework probability before dispatch, from the ledger's own
    # reconciled history keyed on the Story 28.2-001 discovery features, and
    # reconcile prediction-vs-actual once the story finishes. Off by default so
    # the epic rolls out incrementally: an unconfigured run degrades to today's
    # point-keyed stage estimate (Story 14.1-002) with a logged note. Persisted
    # per run so a resume keeps the same posture.
    predict: bool = False
    # Story 34.5-002: where ``predict`` came from — ``--predict`` / ``--no-predict``
    # (an explicit flag, which wins in either direction), the routing file name
    # (repo-level ``predict: true``), or ``default``. Blank until
    # :func:`resolve_predict` has run; the routing banner prints it.
    predict_source: str = ""
    # Story 28.3-001: per-story escalation signal cache — the *committed*
    # 28.2-002 prediction, keyed by story id, that `_select_stage_model` feeds
    # into `select_model` in place of `story.points`. Populated on the shared
    # build/resume path by `_predict_story_cost` (a fresh forecast, or the
    # ledger's committed row on re-entry, so routing is identical across a run
    # and its resumes). Empty when the predictor is off → points-keyed fallback.
    _story_predictions: dict = field(default_factory=dict, repr=False, compare=False)


# Story 14.1-001: notional API-equivalent rate for converting a ``$``-budget into
# the token primitive the gate enforces. On a Claude Max subscription the dollar
# figure is an API-list-price equivalent computed from token usage — never real
# spend on the flat monthly fee — so this is a documented convenience constant,
# not a billing fact. A blended ~$15/Mtok keeps the conversion easy to reason
# about ($15 ⇒ 1M tokens) without pretending to be authoritative.
NOTIONAL_USD_PER_MILLION_TOKENS = 15.0


def usd_to_notional_tokens(usd: float) -> int:
    """Convert a ``$``-budget into its notional API-equivalent token ceiling.

    Story 14.1-001: the gate's primitive is tokens; a dollar budget is a
    convenience. The rate is notional (see :data:`NOTIONAL_USD_PER_MILLION_TOKENS`),
    so this is guidance for the ceiling, never a billing computation.
    """
    return int(round(usd / NOTIONAL_USD_PER_MILLION_TOKENS * 1_000_000))


def _budget_exceeded(ledger: "Ledger", run_id: str, budget: int) -> bool:
    """Whether the run's accrued tokens have reached the budget ceiling.

    Story 14.1-001: a ``budget`` of 0 means "no ceiling" (never gates). The
    accrual is the live total the ledger exposes, so this reflects every stage
    recorded so far — including those from before a pause, which is what makes a
    resumed run honour the same ceiling rather than continue unbounded.
    """
    return bool(budget) and ledger.run_usage_totals(run_id)["tokens"] >= budget


# ---------------------------------------------------------------------------
# Story 14.1-003: Max rate-limit / quota awareness with automatic resume
# ---------------------------------------------------------------------------

# Cadence of the countdown log emitted while waiting in-process for a rate-limit
# window to reopen. ~5 min keeps the ledger/dashboard showing the run is alive
# and how long is left, without spamming the event log on a multi-hour wait.
RATE_LIMIT_POLL_S = 300


@dataclass
class _RateLimitContext:
    """The injectable knobs the rate-limit wait/park path needs (Story 14.1-003).

    ``window`` is the optional configured rolling-window token budget (None when
    only reactive 429 signals gate). ``clock`` / ``sleep_fn`` are injected so the
    in-process auto-wait is deterministic and instant under test (the per-agent
    dispatch timeout bounds the agent subprocess, not this controller-side wait).

    ``probe`` (issue #564) is the live-API check :func:`_honor_parked_reset` runs
    before honouring a *persisted* reset epoch, returning a
    :class:`~sdlc.capability.ProbeStatus`. ``None`` means "do not probe" — the
    gate then behaves exactly as it did before the probe existed (honour the
    epoch), which is also what an injected-dispatcher run gets so the test suite
    never shells out to a real CLI.
    """

    opts: BuildOptions
    window: "WindowQuota | None"
    clock: Callable[[], float]
    sleep_fn: Callable[[float], None]
    probe: "Callable[[], ProbeStatus] | None" = None


@dataclass
class _StoryRunOutcome:
    """Result of driving one story through the rate-limit-aware runner.

    ``status`` is the terminal story status on a normal finish (then
    ``parked`` is False). When the window reset was beyond the auto-wait cap the
    story is left for `sdlc resume`: ``parked`` is True, ``status`` is None, and
    ``signal`` carries the pause cause. ``waited_s`` is the total time auto-waited
    in-process across any within-cap pauses before this outcome.

    ``probe_status`` (issue #564) is set only by :func:`_honor_parked_reset` — the
    outcome of the live re-probe that decided a persisted reset epoch was still
    real — so the CLI can say whether the re-park was confirmed by a probe or
    merely inherited from the stored epoch. ``None`` on every dispatch-time park.
    """

    status: str | None
    parked: bool = False
    signal: "RateLimitSignal | None" = None
    waited_s: int = 0
    probe_status: str | None = None


class _RateLimitPark(Exception):
    """Internal signal: a rate-limit reset is beyond the auto-wait cap (14.1-003).

    Raised from :func:`_run_story` (which owns the in-process auto-wait so the
    in-story attempt/PR/bugfix state survives a within-cap pause) and caught by
    :func:`_run_story_rate_limited`, which converts it to a ``parked`` outcome so
    the caller durably parks the run RATE_LIMITED. ``waited_s`` is the time
    already auto-waited in-process before giving up and parking.
    """

    def __init__(self, *, signal: "RateLimitSignal", waited_s: int) -> None:
        super().__init__("rate-limit reset beyond auto-wait cap")
        self.signal = signal
        self.waited_s = waited_s


class _CostGatePause(Exception):
    """Internal signal: the interactive pre-dispatch cost gate halted a stage (14.1-002).

    Raised from :func:`_run_story` when an over-threshold estimate must gate a
    stage in interactive mode. It propagates *past* :func:`_run_story_rate_limited`
    (which catches only :class:`_RateLimitPark`) up to the scheduler loop in
    ``run_build`` / ``run_resume``, which pauses the run **resumably** — leaving it
    IN_PROGRESS like a budget pause rather than stamping a NEEDS_ATTENTION terminal
    that :meth:`Ledger.latest_resumable_run` would never surface. Carrying the
    gated stage + estimate lets the close-out write an actionable reason. Raising
    ``--cost-threshold`` on ``sdlc resume`` lets the gated stage proceed.
    """

    def __init__(self, *, story_id: str, stage: str, estimate: StageEstimate) -> None:
        super().__init__(f"cost gate halted {stage} for {story_id}")
        self.story_id = story_id
        self.stage = stage
        self.estimate = estimate


def _make_rate_limit_context(
    opts: BuildOptions,
    *,
    clock: Callable[[], float] | None,
    sleep_fn: Callable[[float], None] | None,
    baseline: int = 0,
    probe: "Callable[[], ProbeStatus] | None" = None,
) -> _RateLimitContext:
    """Build the rate-limit context, defaulting the clock/sleep to wall-clock.

    ``baseline`` is the run's *already-accrued* tokens when the window opens — 0
    for a fresh build (no spend yet), but the current accrual for a **resume**.
    This is essential: the configured window budget measures usage *within* the
    window as ``total - baseline``. If a resume of a durably-parked RATE_LIMITED
    run started the window at baseline 0, the cumulative pre-park spend would
    already exceed the budget and the run would re-park forever, making zero
    forward progress. Seeding the baseline with the current accrual treats the
    resume as a freshly-reopened window (the documented approximate heuristic), so
    each resume can build at least up to another window-budget of work.
    """
    the_clock = clock or time.time
    window: WindowQuota | None = None
    if opts.window_budget > 0:
        window = WindowQuota(
            budget=opts.window_budget,
            window_s=opts.window_s,
            threshold=opts.rate_limit_threshold,
            start=the_clock(),
            baseline=baseline,
        )
    return _RateLimitContext(
        opts=opts, window=window, clock=the_clock, sleep_fn=sleep_fn or time.sleep,
        probe=probe,
    )


def default_rate_limit_probe() -> ProbeStatus:
    """Probe the resolved default harness for a live, unthrottled API (#564).

    The real-run implementation of :attr:`_RateLimitContext.probe`: it runs the
    harness's declared ``rate_limit_probe`` (one tiny request) and reports
    whether the window is actually open. Never raises — an unresolvable harness,
    a missing CLI or any other error degrades to
    :attr:`~sdlc.capability.ProbeStatus.UNKNOWN`, which the gate treats as "no
    evidence" and so keeps the persisted epoch. This gate protects a possibly
    still-closed quota window, so every failure path must stay closed.
    """
    try:
        return probe_rate_limit(resolve_harness()).status
    except Exception:  # noqa: BLE001 - a probe failure must never fail a resume
        return ProbeStatus.UNKNOWN


def _rate_limit_wait(
    ledger: "Ledger",
    run_id: str,
    signal: "RateLimitSignal",
    wait_s: int,
    *,
    sleep_fn: Callable[[float], None],
    story_id: str = "",
    stage: str | None = None,
    probe: "Callable[[], ProbeStatus] | None" = None,
) -> int:
    """Wait in-process for the window to reopen, logging a periodic countdown.

    The run is flagged ``RATE_LIMITED`` for the duration so a concurrent `sdlc
    status` / dashboard read shows the pause distinctly, then restored to
    ``IN_PROGRESS`` before dispatch resumes. The loop is driven by the accumulated
    sleep (not the wall clock) so an injected no-op ``sleep_fn`` terminates
    deterministically under test. Returns the total seconds waited.

    Story 27.3-004: the waited seconds are also recorded in the ``stalls`` table
    against ``story_id``/``stage`` (empty for a run-level or between-dispatch
    wait) — a ledger dimension of its own, distinct from agent runtime, so stage
    durations stay honest and quota-backoff outliers are diagnosable at a glance.

    Issue #727: the announced reset is only a forecast — the user can reset their
    limit early. When ``probe`` is wired, it runs after each poll chunk (one tiny
    request per :data:`RATE_LIMIT_POLL_S`) and an ``AVAILABLE`` verdict ends the
    wait at once; the stall row then records the shortened wait actually served.
    Any other verdict, an error, or no probe keeps waiting — never fails open.
    """
    ledger.run_update_status(run_id, "RATE_LIMITED")
    ledger.event_log(
        run_id, "", "warn", "controller",
        f"rate limit hit ({signal.source}) — waiting ~{wait_s}s in-process for the "
        "window to reopen, then auto-resuming this run (no manual resume needed).",
    )
    waited = 0
    reopened_early = False
    while waited < wait_s:
        chunk = min(RATE_LIMIT_POLL_S, wait_s - waited)
        sleep_fn(chunk)
        waited += chunk
        remaining = wait_s - waited
        if remaining > 0:
            if _wait_probe_reopened(probe):
                reopened_early = True
                break
            ledger.event_log(
                run_id, "", "info", "controller",
                f"rate-limit wait: ~{remaining}s until the window reopens.",
            )
    ledger.stall_log(run_id, story_id, stage, signal.source, waited)
    ledger.run_update_status(run_id, "IN_PROGRESS")
    ledger.event_log(
        run_id, "", "success", "controller",
        "rate-limit re-probe succeeded — window reopened early (before the "
        "announced reset), resuming dispatch."
        if reopened_early
        else "rate-limit window reopened — resuming dispatch.",
    )
    return waited


def _wait_probe_reopened(probe: "Callable[[], ProbeStatus] | None") -> bool:
    """True only when ``probe`` positively reports the window open (issue #727).

    Fail-closed like :func:`_probe_parked_reset`: no probe, ``UNAVAILABLE``,
    ``UNKNOWN`` or a raising probe all mean "keep waiting". Silent on purpose —
    the caller already logs a countdown each chunk, and a per-chunk verdict line
    would double the event-log noise of a multi-hour wait.
    """
    if probe is None:
        return False
    try:
        return probe() is ProbeStatus.AVAILABLE
    except Exception:  # noqa: BLE001 - a probe failure must never cut a wait short
        return False


def apply_rate_limit_park(
    ledger: "Ledger",
    run_id: str,
    signal: "RateLimitSignal",
    *,
    now: float,
    waited_s: int,
    window_s: int,
) -> float:
    """Durably park a run whose window reset is beyond the auto-wait cap (14.1-003).

    Records a distinct ``RATE_LIMITED`` run state — resumable (NOT terminal) and
    deliberately NOT ``NEEDS_ATTENTION``: the run is waiting for *time*, not human
    attention. The process does not hold indefinitely; `sdlc resume` (or a
    scheduled wake) continues it once the window reopens. Committed work from
    finished stories is untouched (R10). Returns the approximate reset epoch.

    The reset epoch is resolved the same way :func:`seconds_until_reset` resolves
    the wait: an explicit ``reset_at`` → a relative ``retry_after`` → else a full
    ``window_s`` fallback. The fallback matters: a throttle that surfaced *no*
    explicit reset (and so parked only because a full window exceeds the cap) must
    still record a reset epoch, or the resume gate would have nothing to honour
    and would dispatch early into the still-closed window.
    """
    reset_at = signal.reset_at
    if reset_at is None and signal.retry_after_s is not None:
        reset_at = now + signal.retry_after_s
    if reset_at is None:
        reset_at = now + window_s  # fallback: assume a full window must elapse
    waited_note = f" after auto-waiting {waited_s}s" if waited_s else ""
    ledger.event_log(
        run_id, "", "warn", "controller",
        f"rate limit hit ({signal.source}); reset is beyond the auto-wait cap"
        f"{waited_note}; window reopens ~epoch {int(reset_at)} — parking run "
        "RATE_LIMITED (waiting for time, not a failure); `sdlc resume` continues "
        "it once the window reopens.",
    )
    # Persist the reset epoch into the run config so a resume *honours* it rather
    # than dispatching early (which would blow the still-closed window). Merge it
    # into the existing config event so no original key is lost; run_config reads
    # the latest config event, so this becomes the effective config on resume.
    cfg = ledger.run_config(run_id)
    cfg["rate_limit_reset_at"] = float(reset_at)
    ledger.event_log(run_id, "", "info", "config", json.dumps(cfg))
    ledger.run_update_status(run_id, "RATE_LIMITED")
    try:  # best-effort lifecycle notification; never fail a run
        notify(
            "rate_limited", run=run_id, source=signal.source,
            reset_at=int(reset_at), waited_s=waited_s, repo=Path.cwd().name,
        )
    except Exception:
        pass
    return reset_at


def _honor_parked_reset(
    ledger: "Ledger",
    run_id: str,
    opts: BuildOptions,
    rl_ctx: _RateLimitContext,
    reset_at: float | None,
) -> _StoryRunOutcome | None:
    """At resume, wait for — or re-park until — a persisted window-reset time.

    Story 14.1-003: a durably-parked ``RATE_LIMITED`` run records the approximate
    epoch its Max window reopens (``apply_rate_limit_park`` persists it in the run
    config). Resuming *before* that epoch must not dispatch early — that would
    spend into a still-closed window and blow the quota the original park was
    protecting. So when ``now`` is before the reset, the controller waits
    in-process (when the remaining time is within the auto-wait cap) or durably
    re-parks (beyond it). Returns a parked :class:`_StoryRunOutcome` to re-park,
    or ``None`` once the window has reopened (or no reset is pending) so the caller
    proceeds with a fresh window. (The fresh-window baseline is seeded by
    :func:`_make_rate_limit_context`, so progress is then unbounded by pre-park
    spend.)

    Issue #564: the stored epoch is an *approximation*, and a park seeded by a
    signal that was never an API verdict (a network outage misread as a throttle)
    could pin it days out — every later resume then re-parked in a second on
    wall-clock arithmetic alone, freezing the run until the weekly boundary. So
    before honouring the epoch the gate re-probes the live API once
    (``rl_ctx.probe``). Only an ``AVAILABLE`` verdict clears the epoch and lets
    the run proceed; ``UNAVAILABLE`` (still throttled / unreachable) and
    ``UNKNOWN`` (not probed, or the probe itself errored) both keep today's
    behaviour. The gate protects a possibly still-closed quota window, so it
    never fails open.
    """
    if reset_at is None:
        return None
    now = rl_ctx.clock()
    if now >= reset_at:
        return None  # the window has already reopened — proceed
    probe_status = _probe_parked_reset(ledger, run_id, rl_ctx, float(reset_at))
    if probe_status is ProbeStatus.AVAILABLE:
        _clear_parked_reset(ledger, run_id)
        return None  # the stored epoch was stale — proceed on a fresh window
    signal = RateLimitSignal(source="window-reset", reset_at=float(reset_at))
    wait_s = seconds_until_reset(signal, now=now, window_s=opts.window_s)
    if not within_wait_cap(wait_s, opts.rate_limit_max_wait_s):
        return _StoryRunOutcome(
            status=None, parked=True, signal=signal, waited_s=0,
            probe_status=probe_status.value,
        )
    _rate_limit_wait(
        ledger, run_id, signal, wait_s, sleep_fn=rl_ctx.sleep_fn, probe=rl_ctx.probe,
    )
    if rl_ctx.window is not None:
        rl_ctx.window.reopen(rl_ctx.clock(), ledger.run_usage_totals(run_id)["tokens"])
    return None


def _probe_parked_reset(
    ledger: "Ledger",
    run_id: str,
    rl_ctx: _RateLimitContext,
    reset_at: float,
) -> ProbeStatus:
    """Re-probe the live API behind a persisted reset epoch, logging the verdict.

    Issue #564. Returns :attr:`~sdlc.capability.ProbeStatus.UNKNOWN` — "no
    evidence, keep the epoch" — when no probe is wired or the probe itself
    raised, so the caller's conservative path is the default in every failure
    mode. The verdict is written to the ledger either way: a re-park that was
    never checked and one a live probe confirmed must be told apart when
    diagnosing a stuck run.
    """
    if rl_ctx.probe is None:
        return ProbeStatus.UNKNOWN
    try:
        status = rl_ctx.probe()
    except Exception:  # noqa: BLE001 - a probe failure must never fail a resume
        status = ProbeStatus.UNKNOWN
    if status is ProbeStatus.AVAILABLE:
        message = (
            f"rate-limit re-probe succeeded: the API answered normally, so the "
            f"persisted reset epoch {int(reset_at)} is stale (issue #564) — "
            "clearing it and resuming dispatch."
        )
        level = "success"
    elif status is ProbeStatus.UNAVAILABLE:
        message = (
            f"rate-limit re-probe found the window still closed — honouring the "
            f"persisted reset epoch {int(reset_at)}."
        )
        level = "info"
    else:
        message = (
            f"rate-limit re-probe unavailable (harness declares none, or it "
            f"errored) — honouring the persisted reset epoch {int(reset_at)} "
            "unchecked."
        )
        level = "info"
    try:  # advisory: a ledger write must never fail a resume
        ledger.event_log(run_id, "", level, "controller", message)
    except Exception:  # noqa: BLE001
        pass
    return status


def _clear_parked_reset(ledger: "Ledger", run_id: str) -> None:
    """Drop a stale ``rate_limit_reset_at`` from the run config (issue #564).

    Appends a corrected config event with the key removed — the same latest-wins
    mechanism :func:`apply_rate_limit_park` writes it with (and the same one the
    manual sqlite workaround in the issue used), so no schema surgery and no
    other config key is disturbed.
    """
    cfg = ledger.run_config(run_id)
    cfg.pop("rate_limit_reset_at", None)
    ledger.event_log(run_id, "", "info", "config", json.dumps(cfg))


def _log_predictor_posture(
    ledger: "Ledger", run_id: str, opts: BuildOptions
) -> None:
    """Note the run's predictor posture once, at run start (Story 28.2-002).

    AC5 asks for a logged note when the predictor is disabled or unconfigured, and
    the posture is a property of the *run* — it is decided once and persisted in
    the run config. Emitting the note per story instead added one advisory
    `events` row per story to every build, since `--predict` is off by default,
    which is noise in `sdlc status` and the dashboard timeline for a feature
    nobody enabled. Advisory, so a ledger that cannot log must never fail a run.
    """
    if opts.predict:
        return
    try:
        ledger.event_log(
            run_id, "", "info", "controller",
            "predictor disabled (--predict off): stories use the point-keyed "
            "stage estimate (14.1-002) and model escalation falls back to "
            "points-keyed (14.2-001)",
        )
    except Exception:  # noqa: BLE001 - the note is advisory, never fatal
        pass


def _predict_story_cost(
    ledger: "Ledger", run_id: str, story: Story, opts: BuildOptions
) -> StoryPrediction | None:
    """Predict + record a story's cost and rework risk before dispatch (28.2-002).

    Trains on the ledger's own reconciled per-story history
    (:meth:`Ledger.prediction_training_rows`), keys on the Story 28.2-001
    discovery features plus the inventory risk flag, writes the forecast onto the
    story row *before* the first stage runs, and logs an inspectable note naming
    the cohort, its sample size and the applied adjustment.

    Returns ``None`` — behaviour degrades to the Story 14.1-002 point-keyed stage
    estimate — in three cases: the predictor is disabled (the default, noted once
    per run by :func:`_log_predictor_posture` rather than once per story), the
    ledger holds no reconciled history to train on yet, or anything at all goes
    wrong. Like the stage estimate this is strictly best-effort: a predictor fault
    must never fail a build.

    Story 28.3-001: whichever forecast governs the story — freshly computed here,
    or the committed row a re-entered story already carries — is also mirrored
    into ``opts._story_predictions`` as the :class:`EscalationSignal` that
    ``_select_stage_model`` keys model escalation on. Replaying the *committed*
    row (never re-predicting) is what keeps routing identical across a run and
    its resumes. A low-confidence signal is cached too, but ``select_model``
    refuses to escalate on it — the points-keyed Epic-14 fallback applies, and
    the event line below says so.
    """
    if not opts.predict:
        return None
    try:
        # A story that already carries a forecast is being *re-entered*, not
        # dispatched for the first time: `sdlc resume` shares this path, and a
        # parked story arrives here with part of its cost already spent and more
        # history on the ledger to train on. Re-predicting would fit the number
        # to work already done — precisely what committing it pre-dispatch
        # exists to prevent — and `predict-quality` would then score a mid-flight
        # estimate as the pre-dispatch forecast, understating error worst for the
        # longest stories. The committed row stands. `sdlc rollback` is the one
        # legitimate reset: it NULLs these columns with the discarded attempt, so
        # a genuine rebuild predicts afresh.
        committed = ledger.story_prediction(run_id, story.id)
        if committed is not None:
            opts._story_predictions[story.id] = EscalationSignal(
                predicted_tokens=committed["predicted_tokens"],
                rework_probability=committed["predicted_rework_prob"],
                low_confidence=(
                    str(committed["prediction_confidence"] or "") == "low"
                ),
            )
            return None
        features = StoryFeatures(
            ac_count=story.ac_count,
            dep_depth=story.dep_depth,
            scope_proxy=story.scope_proxy,
            risk=ledger.story_risk(story.id),
        )
        history = PredictorHistory.from_rows(ledger.prediction_training_rows())
        prediction = predict_story(features, history)
        if prediction is None:
            ledger.event_log(
                run_id, story.id, "info", "controller",
                "predictor: no reconciled story history yet — using the "
                "point-keyed stage estimate (14.1-002) and points-keyed "
                "model escalation (14.2-001)",
            )
            return None
        ledger.story_set_prediction(
            run_id, story.id,
            predicted_tokens=prediction.predicted_tokens,
            predicted_rework_prob=prediction.predicted_rework_probability,
            predictor_version=prediction.version,
            low_confidence=prediction.low_confidence,
        )
        opts._story_predictions[story.id] = EscalationSignal(
            predicted_tokens=prediction.predicted_tokens,
            rework_probability=prediction.predicted_rework_probability,
            low_confidence=prediction.low_confidence,
        )
        confidence = (
            " [low-confidence — model escalation falls back to points-keyed "
            "(14.2-001)]"
            if prediction.low_confidence
            else ""
        )
        ledger.event_log(
            run_id, story.id, "info", "controller",
            f"prediction [{prediction.version}]: ~{prediction.predicted_tokens:,} "
            f"tokens, rework {prediction.predicted_rework_probability:.0%} "
            f"({prediction.basis}){confidence}",
        )
        return prediction
    except Exception:  # noqa: BLE001 - prediction is best-effort, never fatal
        return None


def _prediction_cost_gate(
    ledger: "Ledger",
    run_id: str,
    story: Story,
    prediction: StoryPrediction | None,
    opts: BuildOptions,
) -> None:
    """Warn/gate on the story's predicted cost before any dispatch (Story 28.3-002).

    The 14.1-002 pre-dispatch check, moved up to the calibrated signal: when the
    story carries a 28.2-002 forecast, the warning and the interactive gate
    compare *it* against ``--cost-threshold``, labelled with the prediction's
    confidence. ``prediction`` is the forecast just committed by
    :func:`_predict_story_cost`; a re-entered story (resume) has none, so the
    gate re-reads the committed row — re-enforcing the same gate until the
    threshold is raised, exactly like the stage-level gate. With no forecast at
    all the story falls through to the 14.1-002 stage estimate (the Epic-14
    fallback, whose degradation is already logged by the predictor path).

    The gate raises :class:`_CostGatePause` *before* any stage row exists, so a
    gated story stays a clean resume-at-build-attempt-1 re-entry (R10: no work
    started, nothing discarded). The warn event is best-effort; the pause is not.
    """
    if opts.cost_estimate_threshold <= 0:
        return
    if prediction is not None:
        tokens = prediction.predicted_tokens
        confidence = "low" if prediction.low_confidence else "high"
    elif opts.predict:
        try:
            committed = ledger.story_prediction(run_id, story.id)
        except Exception:  # noqa: BLE001 - the lookup is best-effort
            committed = None
        if committed is None or committed["predicted_tokens"] is None:
            return
        tokens = int(committed["predicted_tokens"])
        confidence = committed["prediction_confidence"] or "low"
    else:
        return
    if tokens < opts.cost_estimate_threshold:
        return
    cost = notional_cost(tokens)
    gated = not opts.auto
    try:
        ledger.event_log(
            run_id, story.id, "warn", "controller",
            f"story predicted ~{tokens:,} tokens [confidence: {confidence}] "
            f"exceeds --cost-threshold={opts.cost_estimate_threshold} "
            f"({notional_cost_label(cost)}) — "
            + (
                "gating before dispatch; raise --cost-threshold or pass "
                "--auto to proceed"
                if gated
                else "proceeding (--auto)"
            ),
        )
    except Exception:  # noqa: BLE001 - the warn is advisory, the pause is not
        pass
    if gated:
        raise _CostGatePause(
            story_id=story.id,
            stage="story",
            estimate=StageEstimate(
                stage="story", prompt_tokens=0, estimated_tokens=tokens,
                estimated_cost_usd=cost,
            ),
        )


def _plan_batch(
    ledger: "Ledger", run_id: str, buildable: list[Story], opts: BuildOptions
) -> tuple[dict[str, StoryPrediction], BatchProjection | None]:
    """Project the batch's predicted cost for budget/window planning (28.3-002).

    Runs once at dispatch start, only when the predictor is on *and* a consumer
    is configured (``--budget`` or ``--window-budget``). Predicts every buildable
    story from the ledger's reconciled history — these planning forecasts are
    **not** recorded; the committed pre-dispatch forecast stays
    :func:`_predict_story_cost`'s, written when the story genuinely runs — and
    sums them into a :class:`BatchProjection`.

    With a window budget configured, logs the projected window fit with its
    confidence: the batch planner's pacing primitive is already tokens (the
    14.1-003 ``WindowQuota`` paces on the actual accrual), so this is the
    forward-looking half — summed *predicted* tokens against the window, in
    place of any points-shaped guess. Returns ``({}, None)`` — the Epic-14
    accrued-tokens view, with the fallback logged — when no story yields a
    usable prediction. Best-effort throughout: a planner fault never fails a run.
    """
    if not opts.predict or not (opts.budget or opts.window_budget):
        return {}, None
    try:
        history = PredictorHistory.from_rows(ledger.prediction_training_rows())
        predictions: dict[str, StoryPrediction] = {}
        for story in buildable:
            features = StoryFeatures(
                ac_count=story.ac_count,
                dep_depth=story.dep_depth,
                scope_proxy=story.scope_proxy,
                risk=ledger.story_risk(story.id),
            )
            prediction = predict_story(features, history)
            if prediction is not None:
                predictions[story.id] = prediction
        projection = project_batch(predictions.get(s.id) for s in buildable)
        if not projection.usable:
            ledger.event_log(
                run_id, "", "info", "controller",
                "batch plan: no usable story prediction — budget/window "
                "projections fall back to the Epic-14 accrued-tokens view "
                "(14.1-001/14.1-003)",
            )
            return {}, None
        if opts.window_budget > 0:
            fits = projection.fits_window(opts.window_budget)
            windows = projection.windows_needed(opts.window_budget)
            ledger.event_log(
                run_id, "", "info" if fits else "warn", "controller",
                f"batch plan: ~{projection.predicted_tokens:,} predicted tokens "
                f"across {projection.predicted_stories} stories vs window "
                f"budget {opts.window_budget:,} — "
                + (
                    "projected to fit the current window"
                    if fits
                    else f"projected to exceed the window (~{windows} windows "
                         "needed)"
                )
                + f" [confidence: {projection.confidence}]",
            )
        return predictions, projection
    except Exception:  # noqa: BLE001 - planning is best-effort, never fatal
        return {}, None


def _flag_budget_projection(
    ledger: "Ledger",
    run_id: str,
    opts: BuildOptions,
    pending: list[Story],
    predictions: dict[str, StoryPrediction],
    projection: BatchProjection | None,
) -> bool:
    """Flag a run whose projection crosses the budget ceiling (Story 28.3-002).

    The forward-looking half of the 14.1-001 gate: accrued tokens *plus* the
    summed predictions for not-yet-run stories, checked at the same pre-dispatch
    seam as the hard gate. Advisory only — the pause/abort decision stays on the
    accrued figure, so a pessimistic forecast can never halt real work — and
    fired once per run (the caller latches the returned flag). ``pending`` may
    include in-flight parallel stories (their status is still TODO); counting
    their full prediction while part is already accrued overstates slightly,
    which is the safe direction for an early warning. Returns True when flagged.
    """
    if projection is None or not opts.budget:
        return False
    try:
        accrued = ledger.run_usage_totals(run_id)["tokens"]
        pending_predicted = sum(
            predictions[s.id].predicted_tokens
            for s in pending
            if s.id in predictions
        )
        if accrued + pending_predicted < opts.budget:
            return False
        ledger.event_log(
            run_id, "", "warn", "controller",
            f"budget projection: accrued {accrued:,} + predicted "
            f"~{pending_predicted:,} tokens for {len(pending)} pending stories "
            f"≥ --budget={opts.budget:,} — run projected to cross the "
            f"ceiling [confidence: {projection.confidence}] (the gate itself "
            "still trips on accrued tokens)",
        )
        return True
    except Exception:  # noqa: BLE001 - the flag is advisory, never fatal
        return False


def _reconcile_batch_plan(
    ledger: "Ledger",
    run_id: str,
    opts: BuildOptions,
    projection: BatchProjection | None,
) -> None:
    """Log the batch's projected-vs-actual window fit after the run (28.3-002).

    The batch-level counterpart of :func:`_reconcile_story_prediction`: the
    planning miss is recorded next to the plan it audits. The *measured* error
    metric stays per-story — every story's prediction row is reconciled
    individually and scored by `sdlc predict-quality` — so this event is the
    window-fit summary, not a second bookkeeping channel. Only fires when a
    window plan was actually reported. Best-effort, never fatal.
    """
    if projection is None or opts.window_budget <= 0:
        return
    try:
        actual = ledger.run_usage_totals(run_id)["tokens"]
        predicted = projection.predicted_tokens
        pct = ((actual - predicted) / predicted * 100.0) if predicted else 0.0
        ledger.event_log(
            run_id, "", "info", "controller",
            f"batch plan reconciled: projected ~{predicted:,} vs actual "
            f"{actual:,} tokens ({pct:+.0f}%) — per-story misses feed "
            "`sdlc predict-quality`",
        )
    except Exception:  # noqa: BLE001 - reconciliation is best-effort, never fatal
        return


def _reconcile_story_prediction(
    ledger: "Ledger", run_id: str, story_id: str
) -> None:
    """Stamp a finished story's actuals next to its prediction (Story 28.2-002).

    The post-run half of the reconciliation, extending the Story 14.1-002
    estimate-vs-actual store from the stage row to the story row: the actuals land
    on the *same* row the prediction was written to, so scoring quality later is a
    join rather than a re-computation, and the pair becomes a training row for the
    next prediction. A no-op when the story carries no recorded prediction, and
    best-effort throughout — never fatal.
    """
    try:
        outcome = ledger.story_reconcile_prediction(run_id, story_id)
        if outcome is None:
            return
        tokens = outcome["actual_tokens"]
        actual = f"{tokens:,} tokens" if tokens is not None else "tokens unavailable"
        rework = "rework" if outcome["actual_rework"] else "no rework"
        ledger.event_log(
            run_id, story_id, "info", "controller",
            f"prediction reconciled: actual {actual}, {rework}",
        )
    except Exception:  # noqa: BLE001 - reconciliation is best-effort, never fatal
        return


def _run_story_rate_limited(
    ctx: _RateLimitContext,
    story: Story,
    ledger: "Ledger",
    run_id: str,
    dispatch: "Dispatcher",
    logs_dir: Path,
    **run_story_kwargs,
) -> _StoryRunOutcome:
    """Drive one story to a terminal status, absorbing Max rate-limit pauses.

    Shared by :func:`run_build` and ``run_resume`` so both react identically.
    Two signal sources are handled the same way — compute the window-reset time,
    then wait in-process (reset within the cap → automatic resume) or return a
    ``parked`` outcome (reset beyond the cap → durable `sdlc resume` handoff):

    * proactive: a configured rolling-window token budget exhausted *before* the
      story is dispatched (checked here);
    * reactive: a :class:`~sdlc.dispatch.RateLimitError` raised mid-stage, which
      :func:`_run_story` absorbs internally (so the in-story attempt/PR/bugfix
      state survives the wait) and escalates as :class:`_RateLimitPark` only when
      the reset is beyond the cap.

    A throttle never enters the bugfix loop, so it can never burn a stage attempt.
    """
    opts = ctx.opts
    waited_total = 0

    # Proactive configured-window-budget gate (before any dispatch this story).
    if ctx.window is not None:
        while ctx.window.exhausted(ledger.run_usage_totals(run_id)["tokens"]):
            signal = ctx.window.signal()
            wait_s = seconds_until_reset(
                signal, now=ctx.clock(), window_s=opts.window_s
            )
            if not within_wait_cap(wait_s, opts.rate_limit_max_wait_s):
                return _StoryRunOutcome(
                    status=None, parked=True, signal=signal, waited_s=waited_total,
                )
            waited_total += _rate_limit_wait(
                ledger, run_id, signal, wait_s, sleep_fn=ctx.sleep_fn,
                story_id=story.id, probe=ctx.probe,
            )
            ctx.window.reopen(ctx.clock(), ledger.run_usage_totals(run_id)["tokens"])

    # Story 28.2-002: the prediction is committed *here* — past every gate, with
    # the story genuinely about to run, and before the first dispatch — so the
    # forecast can never be quietly fitted to the outcome. Shared by build and
    # resume, exactly like the dispatch it precedes.
    prediction = _predict_story_cost(ledger, run_id, story, opts)
    # Story 28.3-002: the pre-dispatch warning/gate consumes that forecast —
    # predicted story tokens vs --cost-threshold, labelled with confidence —
    # before any stage runs. Without a forecast the per-stage 14.1-002 estimate
    # gate below remains the fallback.
    _prediction_cost_gate(ledger, run_id, story, prediction, opts)

    try:
        status = _run_story(
            story, opts, ledger, run_id, dispatch, logs_dir,
            rl_ctx=ctx, **run_story_kwargs,
        )
    except _RateLimitPark as park:
        # Parked, not finished: the story's usage is still accruing, so leave the
        # prediction un-reconciled for the resume that completes it.
        return _StoryRunOutcome(
            status=None, parked=True, signal=park.signal,
            waited_s=waited_total + park.waited_s,
        )
    _reconcile_story_prediction(ledger, run_id, story.id)
    return _StoryRunOutcome(status=status, waited_s=waited_total)


def _park_on_reinstall(
    ledger: Ledger, run_id: str, story_id: str, drive: Callable[[], _StoryRunOutcome]
) -> _StoryRunOutcome:
    """Run ``drive``, or park the story if the controller was replaced (issue #944).

    Shared by build and resume, serial and parallel. A story not yet started
    parks here without a worktree; an import the swap broke parks rather than
    reaching the callers' failure isolation as ``FAILED``, which `sdlc resume`
    could not tell from a real story failure.
    """
    if not install_guard.reinstalled():
        try:
            return drive()
        except ImportError as exc:
            if not install_guard.is_reinstall_crash(exc):
                raise
    ledger.event_log(
        run_id, story_id, "warn", "controller", install_guard.park_message(run_id),
    )
    return _StoryRunOutcome(status="NEEDS_ATTENTION")


# ---------------------------------------------------------------------------
# Story 17.1-001: bounded concurrent cohort execution
# ---------------------------------------------------------------------------

def effective_concurrency(opts: BuildOptions) -> int:
    """The worker cap a run actually dispatches a cohort through (Story 17.1-001).

    ``--sequential`` forces ``1`` — one story at a time, byte-for-byte today's
    serial path — regardless of ``--concurrency``. Otherwise the run honours
    ``opts.concurrency`` (default 5), floored at 1 so a nonsensical 0/negative
    value can never disable dispatch entirely.
    """
    if opts.sequential:
        return 1
    return max(1, opts.concurrency)


def authoritative_mode(opts: BuildOptions) -> str:
    """The run's ``mode`` label, made truthful by actual dispatch behaviour (17.3-001).

    A run drives a cohort through :func:`effective_concurrency` workers; when that
    is ``1`` — ``--sequential`` *or* ``--concurrency=1`` — the run is byte-for-byte
    serial and must never wear a ``parallel`` label. Any higher worker cap is a
    genuine ``parallel`` run. Keeping the label derived from the same figure the
    executor uses means the displayed mode can never disagree with reality (AC2).
    """
    return "serial" if effective_concurrency(opts) == 1 else "parallel"


@dataclass
class _StoryDispatch:
    """One story's result from a concurrent dispatch (Story 17.1-001).

    Exactly one of ``outcome`` / ``cost_gate`` / ``error`` is set. ``outcome``
    is the normal :class:`_StoryRunOutcome` (terminal status or a rate-limit
    park); ``cost_gate`` is a :class:`_CostGatePause` the worker raised; ``error``
    is any *unexpected* exception, captured so one story blowing up never crashes
    the pool or its peers (failure isolation).
    """

    story: Story
    outcome: _StoryRunOutcome | None = None
    cost_gate: _CostGatePause | None = None
    error: BaseException | None = None


def _dispatch_ready_queue(
    stories: list[Story],
    *,
    max_workers: int,
    run_one: Callable[[Story], _StoryRunOutcome],
    triage: Callable[[Story], str] | None = None,
    before_dispatch: Callable[[Story], bool] | None = None,
    before_batch: Callable[[], None] | None = None,
    on_result: Callable[[_StoryDispatch], bool] | None = None,
    on_terminal: Callable[[Story, str], None] | None = None,
) -> list[_StoryDispatch]:
    """Drive stories through a bounded pool as each becomes ready (Story 24.1-001).

    Continuous ready-queue (list) scheduling: this retires the Epic-17 cohort
    **barrier** — a story is submitted the moment its own dependencies are
    satisfied, regardless of which wave it sits in, so a ready story never idles
    behind an unrelated slow or parked sibling. Each story is run by ``run_one``
    (which prepares its isolated worktree and drives the full
    build→coverage→review→merge sequence via :func:`_run_story_rate_limited`) on
    its own worker thread, at most ``max_workers`` at once. Work is I/O-bound on
    the agent subprocesses, so threads suffice — exactly the model
    :mod:`sdlc.adversarial` already uses.

    The scheduler loop, all on the calling thread:

    - ``triage(story)`` classifies each not-yet-dispatched story: ``"ready"``
      (deps satisfied — dispatch), ``"hold"`` (a dep is still pending/in-flight —
      re-evaluated after every completion), or ``"drop"`` (the caller resolved
      the story itself, e.g. marked it BLOCKED — forget it). ``stories`` must be
      topologically ordered (a flattened :func:`compute_cohorts` result), so a
      freshly-blocked chain cascades in a single triage pass. Default: all ready.
    - Ready stories are submitted in **ascending story id** (the deterministic
      tie-break) while a worker slot is free; ``before_dispatch(story)`` gates
      each submission (the budget check) — False halts all further scheduling.
      ``before_batch()`` runs once before a tick's submissions (base-ref refresh).
    - Completed workers are applied via ``on_result`` in ascending story id
      within each completion batch; returning False (a run-level pause: cost
      gate, rate-limit park) halts new submissions while in-flight workers
      drain to completion.

    A worker that raises an unexpected exception is captured on its
    :class:`_StoryDispatch` (``error``) rather than propagated, so the other
    workers run to completion (failure isolation, 17.1-001 AC4).
    ``_CostGatePause`` — a deliberate run-level pause signal — is captured
    separately so the caller can halt the run, exactly as the serial path does.

    Story 19.2-002: ``on_terminal(story, status)`` — when supplied — fires the
    instant a worker reaches a *terminal* outcome (a non-parked status, or an
    unexpected raise → ``FAILED``), so the caller can persist that story's status
    live. A parked outcome is a resumable run-pause, not a terminal story state,
    so it is never credited here.

    Returns every dispatched story's :class:`_StoryDispatch` in submission order.
    """
    results: list[_StoryDispatch] = []
    pending = list(stories)
    in_flight: dict[concurrent.futures.Future, _StoryDispatch] = {}
    halted = False  # stop submitting new work; in-flight workers still drain

    def _worker(dispatch: _StoryDispatch) -> None:
        story = dispatch.story
        try:
            outcome = run_one(story)
        except _CostGatePause as gate:
            dispatch.cost_gate = gate
            return
        except Exception as exc:  # noqa: BLE001 — failure isolation (AC4)
            dispatch.error = exc
            if on_terminal is not None:
                on_terminal(story, "FAILED")
            return
        dispatch.outcome = outcome
        if on_terminal is not None and not outcome.parked:
            on_terminal(story, outcome.status or "FAILED")

    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
        while True:
            if not halted and pending:
                held: list[Story] = []
                ready: list[Story] = []
                for story in pending:
                    verdict = triage(story) if triage is not None else "ready"
                    if verdict == "ready":
                        ready.append(story)
                    elif verdict == "hold":
                        held.append(story)
                    # "drop": triage resolved the story itself — forget it.

                ready.sort(key=lambda s: s.id)  # deterministic tie-break (AC4)
                submit: list[Story] = []
                for story in ready:
                    if len(in_flight) + len(submit) >= max_workers:
                        break  # no free worker — leftovers stay ready next tick
                    if before_dispatch is not None and not before_dispatch(story):
                        halted = True
                        break
                    submit.append(story)

                if submit and before_batch is not None:
                    before_batch()
                submitted = {s.id for s in submit}
                # Held stories keep their topological order (the cascade
                # property); leftover ready stories can never regress, so
                # re-appending them after the held set is safe.
                pending = held + [s for s in ready if s.id not in submitted]
                for story in submit:
                    dispatch = _StoryDispatch(story=story)
                    results.append(dispatch)
                    in_flight[pool.submit(_worker, dispatch)] = dispatch

            if not in_flight:
                # Nothing running and nothing submittable: done, halted, or
                # every remaining story is held/dropped — never spin.
                break

            done, _ = concurrent.futures.wait(
                in_flight, return_when=concurrent.futures.FIRST_COMPLETED
            )
            # Each _worker swallows its own exception, so the futures never
            # raise here; apply outcomes in ascending story id per batch.
            for future in sorted(done, key=lambda f: in_flight[f].story.id):
                dispatch = in_flight.pop(future)
                if on_result is not None and on_result(dispatch) is False:
                    halted = True

    return results


def notional_cost_label(cost_usd: float | None) -> str:
    """Render a dollar figure with the mandated not-real-spend disclaimer.

    Story 14.1-001: any ``$`` the controller surfaces is an API-list-price
    equivalent derived from token usage, never actual spend on a flat-fee Max
    subscription. Centralised so every surface (ledger events, status, dashboard)
    reads identically and a reader can never mistake it for a real bill.
    """
    figure = "$—" if cost_usd is None else f"${cost_usd:.2f}"
    return f"{figure} (API-equivalent, not billed on subscription)"


def _parse_budget_value(raw: str) -> tuple[int, float | None]:
    """Parse a ``--budget`` value into ``(token_ceiling, notional_usd_or_None)``.

    A bare number is a token ceiling (the primary unit). A ``$``-prefixed or
    ``usd``-suffixed value is a convenience dollar budget converted to the
    notional API-equivalent token ceiling (Story 14.1-001). Thousands separators
    (``,`` / ``_``) are tolerated. A negative value is rejected.
    """
    s = raw.strip()
    is_dollars = s.startswith("$") or s.lower().endswith("usd")
    num = s[1:] if s.startswith("$") else s
    if num.lower().endswith("usd"):
        num = num[:-3]
    num = num.strip().replace(",", "").replace("_", "")
    if is_dollars:
        usd = float(num)
        if usd < 0:
            raise ValueError(f"--budget must be non-negative: {raw}")
        return usd_to_notional_tokens(usd), usd
    tokens = int(num)
    if tokens < 0:
        raise ValueError(f"--budget must be non-negative: {raw}")
    return tokens, None


def parse_build_args(args: Iterable[str]) -> BuildOptions:
    """Parse the `sdlc build` argument vector into :class:`BuildOptions`.

    Accepts the exact flags the skill documents:
    ``[scope...] [--dry-run] [--auto] [--skip-coverage] [--limit=N]
    [--sequential] [--concurrency=N] [--coverage-threshold=N] [--skip-preflight]
    [--allow-dirty] [--allow-undenied] [--predict | --no-predict]
    [--rebuild] [--preflight-timeout=SEC]``. Each ``scope`` is ``all``,
    ``epic-NN``, an epic name, or a single story id ``X.Y-NNN`` (default ``all``).
    Several scopes may be given (space- or comma-separated); they are collapsed
    into one canonical, sorted, deduped label so a composite run resolves and
    resumes regardless of the order they were typed (Story 19.1-001). Unknown
    flags raise :class:`ValueError` so a typo never silently changes behaviour.
    """
    opts = BuildOptions()
    scopes: list[str] = []
    args = list(args)
    seen = {a for a in args if a in ("--predict", "--no-predict")}
    # An explicit iterator lets a two-token flag (`--harness build=claude,…`,
    # Story 20.2-001) consume its value; every other flag stays single-token.
    arg_iter = iter(args)
    for arg in arg_iter:
        if arg == "--no-predict":
            # Story 34.5-002: the explicit opt-out that beats a repo `predict: true`.
            opts.predict, opts.predict_source = False, arg
        elif arg in _BOOL_FLAGS:
            setattr(opts, _BOOL_FLAGS[arg], True)
            if arg == "--predict":
                opts.predict_source = arg
        elif arg.startswith("--limit="):
            opts.limit = int(arg.split("=", 1)[1])
        elif arg.startswith("--coverage-threshold="):
            opts.coverage_threshold = int(arg.split("=", 1)[1])
        elif arg.startswith("--host="):
            # Issue #608: override host auto-detection for the deterministic
            # CR open, mirroring `sdlc issues init --host`.
            host_value = arg.split("=", 1)[1].lower()
            if host_value not in SUPPORTED_HOSTS:
                raise ValueError(
                    f"invalid --host: {host_value} (expected one of "
                    f"{', '.join(SUPPORTED_HOSTS)})"
                )
            opts.host = host_value
        elif arg.startswith("--concurrency="):
            # Story 17.1-001: cap on a parallel cohort's concurrent workers.
            # Must be >= 1 — `--concurrency=1` is the explicit serial path.
            concurrency = int(arg.split("=", 1)[1])
            if concurrency < 1:
                raise ValueError(f"--concurrency must be >= 1: {arg}")
            opts.concurrency = concurrency
        elif arg.startswith("--preflight-timeout="):
            opts.preflight_timeout = int(arg.split("=", 1)[1])
        elif arg.startswith("--budget="):
            opts.budget, opts.budget_usd = _parse_budget_value(arg.split("=", 1)[1])
        elif arg.startswith("--budget-policy="):
            policy = arg.split("=", 1)[1]
            if policy not in {"pause", "abort"}:
                raise ValueError(
                    f"invalid --budget-policy: {policy} (expected pause|abort)"
                )
            opts.budget_policy = policy
        elif arg.startswith("--cost-threshold="):
            # Story 14.1-002: per-stage pre-dispatch estimate ceiling. Reuse the
            # token/$ convenience parser — a $-threshold converts to the notional
            # API-equivalent token count, mirroring --budget. 0 = off.
            opts.cost_estimate_threshold, _ = _parse_budget_value(arg.split("=", 1)[1])
        elif arg.startswith("--thinking-cap="):
            # Story 14.2-002: cap per-request thinking tokens (MAX_THINKING_TOKENS).
            # 0 = no cap (today's default thinking budget); negative is nonsense.
            cap = int(arg.split("=", 1)[1])
            if cap < 0:
                raise ValueError(f"--thinking-cap must be non-negative: {arg}")
            opts.thinking_cap = cap
        elif arg.startswith("--ci-gate-timeout="):
            # Story 23.2-002: bounded poll for the merge CI gate (seconds).
            # 0 = a single status read with no wait; negative is nonsense.
            timeout = int(arg.split("=", 1)[1])
            if timeout < 0:
                raise ValueError(f"--ci-gate-timeout must be non-negative: {arg}")
            opts.ci_gate_timeout_s = timeout
        elif arg.startswith("--ci-gate-poll="):
            poll = int(arg.split("=", 1)[1])
            if poll < 0:
                raise ValueError(f"--ci-gate-poll must be non-negative: {arg}")
            opts.ci_gate_poll_s = poll
        elif arg.startswith("--ci-gate-no-ci="):
            policy = arg.split("=", 1)[1]
            if policy not in {"allow", "deny"}:
                raise ValueError(
                    f"invalid --ci-gate-no-ci: {policy} (expected allow|deny)"
                )
            opts.ci_gate_no_ci = policy
        elif arg.startswith("--rate-limit-max-wait="):
            wait = int(arg.split("=", 1)[1])
            if wait < 0:
                raise ValueError(f"--rate-limit-max-wait must be non-negative: {arg}")
            opts.rate_limit_max_wait_s = wait
        elif arg.startswith("--window-budget="):
            # Reuse the token/$ convenience parser (Story 14.1-001) — a $-window
            # budget converts to the notional API-equivalent token ceiling.
            opts.window_budget, _ = _parse_budget_value(arg.split("=", 1)[1])
        elif arg.startswith("--window="):
            window = int(arg.split("=", 1)[1])
            if window <= 0:
                raise ValueError(f"--window must be positive: {arg}")
            opts.window_s = window
        elif arg.startswith("--rate-limit-threshold="):
            threshold = float(arg.split("=", 1)[1])
            if not 0 < threshold <= 1:
                raise ValueError(
                    f"--rate-limit-threshold must be in (0, 1]: {arg}"
                )
            opts.rate_limit_threshold = threshold
        elif arg.startswith("--model-routing="):
            # Story 14.2-001: select the per-stage model map ("" / off = today's
            # CLI-default behaviour). Validated eagerly so a typo'd profile fails
            # the parse rather than silently disabling routing.
            opts.model_profile = arg.split("=", 1)[1]
            routing_config(opts.model_profile)  # raises on an unknown profile
        elif arg.startswith("--model-"):
            # Story 14.2-001: an explicit per-stage model override that wins over
            # the map (escape hatch), e.g. `--model-build=opus`. Restricted to the
            # known pipeline stages so a typo is a hard error, not a silent no-op.
            stage, _, model = arg[len("--model-"):].partition("=")
            if not model:
                raise ValueError(f"--model-<stage> needs a value: {arg}")
            if stage not in _ROUTABLE_STAGES:
                raise ValueError(
                    f"unknown stage in {arg}: {stage} "
                    f"(expected one of {sorted(_ROUTABLE_STAGES)})"
                )
            opts.model_overrides[stage] = model
        elif arg == "--harness" or arg.startswith("--harness="):
            # Story 20.2-001: per-role harness routing, e.g.
            # `--harness build=claude,review=codex,qa=codex` (the space-separated
            # form the skill documents) or `--harness=…`. Parsed eagerly so a
            # malformed entry or unknown role fails the parse; the registry-bound
            # checks (unknown/disabled harness) happen in the CLI preflight.
            from sdlc.role_routing import RoleRoutingError, parse_role_harness_map

            if arg == "--harness":
                spec = next(arg_iter, None)
                if spec is None:
                    raise ValueError(
                        "--harness needs a value, e.g. "
                        "--harness build=claude,review=codex,qa=codex"
                    )
            else:
                spec = arg.split("=", 1)[1]
            try:
                opts.harness_map = parse_role_harness_map(spec)
            except RoleRoutingError as exc:
                raise ValueError(str(exc)) from exc
        elif arg.startswith("--"):
            raise ValueError(f"unknown flag: {arg}")
        else:
            # Story 19.1-001: collect every positional as a scope token instead of
            # rejecting the second. They are canonicalised below into one label.
            scopes.append(arg)
    # Story 19.1-001: fold all positionals into one canonical scope label (sorted,
    # deduped, lowercased, comma-joined). No positional → the BuildOptions default
    # (`all`) is left untouched so the single-scope and `all` paths are unchanged.
    if scopes:
        opts.scope = canonical_scope(scopes)
    if "--predict" in seen and "--no-predict" in seen:
        raise ValueError("--predict and --no-predict are mutually exclusive")
    return opts


# ---------------------------------------------------------------------------
# Ledger — thin wrapper over the Epic-04 SQLite schema (stdlib sqlite3)
# ---------------------------------------------------------------------------

class Ledger:
    """Durable run state, backed by the Epic-04 SQLite schema.

    Single-writer by construction (the controller is the only writer). Every
    write enables foreign keys per-connection because SQLite does not inherit
    enforcement from the DB header — the same discipline `sdlc-state.sh` uses.
    """

    def __init__(self, db_path: str | os.PathLike[str]) -> None:
        self.db_path = Path(db_path)

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        # Commit-or-rollback like sqlite3's own context manager, then *close* the
        # connection so a long run does not leak a file handle per write (the
        # bare ``with sqlite3.connect(...)`` form commits but never closes).
        # ``timeout`` is set explicitly (not left to Python's 5.0s default) and
        # mirrored by an explicit ``PRAGMA busy_timeout`` so concurrent
        # parallel-cohort writers wait out the WAL writer lock and retry
        # internally rather than erroring with "database is locked"
        # (Story 17.1-002).
        conn = sqlite3.connect(self.db_path, timeout=LEDGER_BUSY_TIMEOUT_MS / 1000)
        conn.execute("PRAGMA foreign_keys = ON;")
        conn.execute(f"PRAGMA busy_timeout = {LEDGER_BUSY_TIMEOUT_MS};")
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def init(self) -> None:
        """Create the ledger schema if absent, then apply migrations (idempotent)."""
        with self._connect() as conn:
            conn.executescript(_SCHEMA_DDL)
            _apply_migrations(conn)
        _ensure_repo_ignores(self.db_path)  # keep ledger files out of git status (R9, #739)

    def ensure_migrated(self) -> None:
        """Bring a *pre-existing* ledger up to the current schema (idempotent).

        Unlike :meth:`init`, this never creates the schema: when the DB file is
        absent it is a no-op, so a read/recovery verb launched against a
        never-built repo does not leave behind a spurious empty ledger. When the
        DB exists it opens a *writable* connection (a read-only connection cannot
        ``ALTER TABLE``) and runs :func:`_apply_migrations`, so a verb that then
        reads via :meth:`_connect_ro` can no longer crash with "no such column"
        against a stale schema (e.g. a ledger predating a later migration).

        Concurrent launches are safe. A busy timeout makes a second controller
        wait out the brief writer lock, and ``BEGIN IMMEDIATE`` takes that lock
        *before* the version check so the loser cannot slip an ``ALTER`` in
        between our read of ``_migrations`` and our own ``ALTER`` (which would
        otherwise raise "duplicate column name"); the version guard then makes
        its pass a no-op.
        """
        if not self.db_path.exists():
            return
        with self._connect() as conn:
            conn.execute("PRAGMA busy_timeout = 2000;")
            conn.execute("BEGIN IMMEDIATE;")
            _apply_migrations(conn)

    def run_create(self, scope: str, mode: str) -> str:
        """Insert a fresh run row and return its generated id."""
        run_id = str(uuid.uuid4())
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO runs(id, scope, mode, status, started_at) "
                "VALUES (?, ?, ?, 'IN_PROGRESS', CURRENT_TIMESTAMP)",
                (run_id, scope, mode),
            )
        return run_id

    def parked_story_runs(self, story_ids: Sequence[str]) -> dict[str, dict]:
        """Prior runs that parked one of ``story_ids`` on an open change request (#527).

        For each story id, the most recent run whose story row is terminal-but-
        unfinished (``FAILED`` / ``NEEDS_ATTENTION``), carries a ``pr_number``,
        and actually executed at least one stage. Those three together are what
        make a plain ``sdlc build`` re-run collide: it re-cuts ``feature/<id>``
        from the base ref and re-opens a CR, so the push is a non-fast-forward
        and the CR is a duplicate — silently discarding any manual fix already on
        the branch. ``sdlc resume --run <full-run-id>`` is the path that respects
        that state.

        Returns ``{story_id: {"run_id", "status", "pr_number"}}``, empty when the
        ledger does not exist yet (a first run on this machine).
        """
        ids = list(story_ids)
        if not ids or not self.db_path.exists():
            return {}
        placeholders = ",".join("?" for _ in ids)
        with self._connect_ro() as conn:
            rows = conn.execute(
                f"""
                SELECT s.story_id, s.run_id, s.status, s.pr_number
                FROM stories s
                JOIN runs r ON r.id = s.run_id
                WHERE s.story_id IN ({placeholders})
                  AND s.status IN ('FAILED', 'NEEDS_ATTENTION')
                  AND s.pr_number IS NOT NULL
                  AND EXISTS (
                        SELECT 1 FROM stages st
                        WHERE st.run_id = s.run_id AND st.story_id = s.story_id
                  )
                ORDER BY r.started_at ASC, s.rowid ASC
                """,
                ids,
            ).fetchall()
        # Ascending order means the last write per story wins — the newest run.
        return {
            r["story_id"]: {
                "run_id": r["run_id"],
                "status": r["status"],
                "pr_number": r["pr_number"],
            }
            for r in rows
        }

    def run_update_status(self, run_id: str, status: str) -> None:
        """Transition a run's status; terminal states stamp ``finished_at``."""
        with self._connect() as conn:
            if status in _TERMINAL_RUN_STATES:
                conn.execute(
                    "UPDATE runs SET status = ?, finished_at = CURRENT_TIMESTAMP "
                    "WHERE id = ?",
                    (status, run_id),
                )
            else:
                conn.execute(
                    "UPDATE runs SET status = ? WHERE id = ?", (status, run_id)
                )

    def run_set_mode(self, run_id: str, mode: str) -> None:
        """Re-stamp a run's ``mode`` (Story 17.3-001).

        A resume can change the effective worker cap (``--concurrency``), so the
        run's serial/parallel label must be re-derived to stay authoritative —
        otherwise ``status``/the dashboard would report the original run's stale
        mode and worker cap.
        """
        with self._connect() as conn:
            conn.execute("UPDATE runs SET mode = ? WHERE id = ?", (mode, run_id))

    def run_set_actor(self, run_id: str, actor: str) -> None:
        """Stamp the host login that drove this run (Story 22.5-001).

        Resolved once per run from the code host's own auth (`gh api user` /
        `glab` equivalent) — the host *is* the identity provider, so there is no
        shared token to attribute. When host auth is absent the caller passes
        ``unknown`` (identity degrades, it never crashes); the column stays its
        own writer so a re-stamp never touches the run's other fields.
        """
        with self._connect() as conn:
            conn.execute(
                "UPDATE runs SET actor = ? WHERE id = ?", (actor, run_id)
            )

    def run_get_actor(self, run_id: str) -> str | None:
        """Return the stamped actor for a run, or None when unattributed."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT actor FROM runs WHERE id = ?", (run_id,)
            ).fetchone()
        return row[0] if row else None

    def run_update_counts(self, run_id: str, completed: int, failed: int) -> None:
        """Record the final completed/failed tallies on the run row."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE runs SET completed = ?, failed = ? WHERE id = ?",
                (completed, failed, run_id),
            )

    def set_total(self, run_id: str, total: int) -> None:
        """Record how many stories this run scheduled."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE runs SET total_stories = ? WHERE id = ?", (total, run_id)
            )

    def story_upsert(
        self,
        run_id: str,
        story_id: str,
        epic_id: str,
        title: str,
        priority: str,
        points: int | None,
        agent_type: str,
        branch: str,
        pr_number: int | None,
        status: str,
        *,
        ac_count: int | None = None,
        dep_depth: int | None = None,
        scope_proxy: int | None = None,
    ) -> None:
        """INSERT-or-patch a story row, preserving its stage history.

        Uses ``ON CONFLICT DO UPDATE`` (not ``INSERT OR REPLACE``) so the FK
        cascade never wipes per-attempt stage rows when a story transitions.

        Story 28.2-001: the three predictor features discovery extracted are
        keyword-only and default to ``None`` — *unknown*, never zero — so every
        pre-28.2 positional call site stays valid and a synthesized story (a
        fix-issue run, `sdlc runlog`) simply records no features. ``points`` is
        still written, as the descriptive scope label it now is.
        """
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO stories
                  (run_id, story_id, epic_id, title, priority, points,
                   agent_type, branch, pr_number, status,
                   ac_count, dep_depth, scope_proxy)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(run_id, story_id) DO UPDATE SET
                    epic_id     = excluded.epic_id,
                    title       = excluded.title,
                    priority    = excluded.priority,
                    points      = excluded.points,
                    agent_type  = excluded.agent_type,
                    branch      = excluded.branch,
                    pr_number   = excluded.pr_number,
                    status      = excluded.status,
                    ac_count    = excluded.ac_count,
                    dep_depth   = excluded.dep_depth,
                    scope_proxy = excluded.scope_proxy
                """,
                (
                    run_id,
                    story_id,
                    epic_id or None,
                    title or None,
                    priority or None,
                    points,
                    agent_type or None,
                    branch or None,
                    pr_number,
                    status,
                    ac_count,
                    dep_depth,
                    scope_proxy,
                ),
            )

    def set_story_status(self, run_id: str, story_id: str, status: str) -> None:
        """Patch only the status column of an existing story row."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE stories SET status = ? WHERE run_id = ? AND story_id = ?",
                (status, run_id, story_id),
            )

    def set_story_pr(self, run_id: str, story_id: str, pr_number: int) -> None:
        """Record the PR number once a coverage/build agent creates it."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE stories SET pr_number = ? WHERE run_id = ? AND story_id = ?",
                (pr_number, run_id, story_id),
            )

    def set_story_merge_sha(self, run_id: str, story_id: str, merge_sha: str) -> None:
        """Record the merge commit sha a story landed at (Story 23.2-003).

        Written when the merge stage succeeds (the merge agent's reported
        ``merge_sha``) so the ledger marks the story DONE *with* the GitLab/GitHub
        merge sha (AC3). Host-neutral — a `gh pr merge` and a `glab mr merge` both
        yield a merge commit, so the same column holds either.
        """
        with self._connect() as conn:
            conn.execute(
                "UPDATE stories SET merge_sha = ? WHERE run_id = ? AND story_id = ?",
                (merge_sha, run_id, story_id),
            )

    def story_merge_sha(self, run_id: str, story_id: str) -> str | None:
        """The recorded merge sha for a story, or ``None`` when it has not merged."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT merge_sha FROM stories WHERE run_id = ? AND story_id = ?",
                (run_id, story_id),
            ).fetchone()
        return row[0] if row else None

    def set_story_wave(
        self, run_id: str, story_id: str, wave: int, dependencies: list[str]
    ) -> None:
        """Record a story's cohort wave index and intra-queue dependency list.

        Story 11.2-007: written at schedule time (run_build / resume) from the
        ``compute_cohorts`` result. ``wave`` is the cohort's 0-based position —
        stories sharing a wave run in parallel — and ``dependencies`` is the JSON
        array of in-queue story ids this story waits on. Both columns are
        nullable, so older ledgers read as NULL/empty (no parallelism structure).
        """
        with self._connect() as conn:
            conn.execute(
                "UPDATE stories SET wave = ?, dependencies = ? "
                "WHERE run_id = ? AND story_id = ?",
                (wave, json.dumps(dependencies), run_id, story_id),
            )

    def set_story_worktree(self, run_id: str, story_id: str, path: str) -> None:
        """Record the git worktree a story's agent was dispatched into (17.2-001).

        Written when the controller creates a dedicated per-story worktree so
        concurrent stories cannot collide in a shared checkout. The column is
        nullable — a sequential / shared-root run leaves it NULL — and is read
        back by teardown (17.2-002) and observability to locate the checkout.
        """
        with self._connect() as conn:
            conn.execute(
                "UPDATE stories SET worktree_path = ? "
                "WHERE run_id = ? AND story_id = ?",
                (path, run_id, story_id),
            )

    def story_worktree(self, run_id: str, story_id: str) -> str | None:
        """The recorded worktree path for a story, or ``None`` (shared root)."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT worktree_path FROM stories "
                "WHERE run_id = ? AND story_id = ?",
                (run_id, story_id),
            ).fetchone()
        return row[0] if row else None

    def stage_start(
        self,
        run_id: str,
        story_id: str,
        stage_name: str,
        attempt: int = 1,
        harness: str = DEFAULT_HARNESS,
        model: str | None = None,
        effort: str | None = None,
    ) -> None:
        """Append an IN_PROGRESS stage attempt row.

        ``harness`` (Story 20.2-002) records which harness ran this stage so a
        heterogeneous run is auditable; it defaults to the built-in ``claude``,
        keeping a run that passes no ``--harness`` map unchanged. ``model`` (Issue
        #427) records the resolved model id so history can be segmented per model;
        it is nullable and defaults to None (routing off / un-recorded), leaving
        old rows and the default path unchanged. ``effort`` (Story 34.4-001) is the
        ``--effort`` level the dispatch carries, NULL when none was passed.
        """
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO stages "
                "(run_id, story_id, stage_name, attempt, status, started_at, "
                "harness, model, effort) "
                "VALUES (?, ?, ?, ?, 'IN_PROGRESS', CURRENT_TIMESTAMP, ?, ?, ?)",
                (run_id, story_id, stage_name, attempt, harness, model, effort),
            )

    def stage_next_attempt(self, run_id: str, story_id: str, stage_name: str) -> int:
        """The next unused attempt number for this stage (one past the highest recorded).

        Mirrors :func:`sdlc.fix_issue._fix_resume_point`'s "one past the highest
        recorded attempt" rule, but as a live query rather than a snapshot taken
        once at resume time — so a retry loop always targets an attempt number
        the ledger has not seen yet, even when another writer (e.g. an overlapping
        resume) advanced it since the loop last checked (Issue #589).
        """
        with self._connect_ro() as conn:
            row = conn.execute(
                "SELECT COALESCE(MAX(attempt), 0) AS max_attempt FROM stages "
                "WHERE run_id = ? AND story_id = ? AND stage_name = ?",
                (run_id, story_id, stage_name),
            ).fetchone()
        return int(row["max_attempt"]) + 1

    def stage_set_model(
        self,
        run_id: str,
        story_id: str,
        stage_name: str,
        attempt: int,
        model: str,
    ) -> None:
        """Record the model a stage attempt *actually* ran on (Story 28.1-002).

        ``stage_start`` writes the model the controller *resolved* before
        dispatching — which is None whenever routing is off, and a tier alias
        (``opus``) rather than the served id otherwise. This overwrites it with
        the observed model from the agent's own result envelope, so the column is
        a fact the estimator can segment on rather than a prediction. An empty
        ``model`` is never written: an unknown model stays NULL and is *counted*
        (see :mod:`sdlc.model_backfill`), never coerced to a placeholder.
        """
        if not model:
            return
        with self._connect() as conn:
            conn.execute(
                "UPDATE stages SET model = ? "
                "WHERE run_id = ? AND story_id = ? AND stage_name = ? AND attempt = ?",
                (model, run_id, story_id, stage_name, attempt),
            )

    def stage_finish(
        self,
        run_id: str,
        story_id: str,
        stage_name: str,
        attempt: int,
        status: str,
        failure_category: str = "",
        output_path: str = "",
    ) -> None:
        """Transition a stage attempt to a terminal status."""
        with self._connect() as conn:
            conn.execute(
                "UPDATE stages SET status = ?, finished_at = CURRENT_TIMESTAMP, "
                "failure_category = ?, output_path = ? "
                "WHERE run_id = ? AND story_id = ? AND stage_name = ? AND attempt = ?",
                (
                    status,
                    failure_category or None,
                    output_path or None,
                    run_id,
                    story_id,
                    stage_name,
                    attempt,
                ),
            )

    def stage_set_usage(
        self,
        run_id: str,
        story_id: str,
        stage_name: str,
        attempt: int,
        *,
        session_id: str | None,
        input_tokens: int | None,
        output_tokens: int | None,
        cache_read_tokens: int | None,
        cache_creation_tokens: int | None,
        cost_usd: float | None,
        usage_source: str | None = None,
    ) -> None:
        """Record an agent's token/cost usage on a stage attempt row.

        Called after a dispatch returns the ``--output-format json`` envelope.
        Skipped by the caller when the agent emitted plain text and carried no
        usage, so old rows keep NULL usage and render as "—".

        ``usage_source`` (Story 28.1-001) records the *provenance* of the figures.
        The live dispatch path leaves it None — usage measured as it happened. The
        ledger-vs-logs reconciliation stamps ``log-result`` when it backfilled
        from a session log's authoritative terminal ``result`` line, and
        ``log-recovered`` when it summed a crashed session's streamed turns (token
        counts only; ``cost_usd`` stays NULL because stream-json carries no
        per-turn cost, and a fabricated dollar figure would be worse than none).
        """
        with self._connect() as conn:
            conn.execute(
                "UPDATE stages SET session_id = ?, input_tokens = ?, "
                "output_tokens = ?, cache_read_tokens = ?, "
                "cache_creation_tokens = ?, cost_usd = ?, usage_source = ? "
                "WHERE run_id = ? AND story_id = ? AND stage_name = ? AND attempt = ?",
                (
                    session_id, input_tokens, output_tokens, cache_read_tokens,
                    cache_creation_tokens, cost_usd, usage_source,
                    run_id, story_id, stage_name, attempt,
                ),
            )

    def stage_set_estimate(
        self,
        run_id: str,
        story_id: str,
        stage_name: str,
        attempt: int,
        *,
        estimated_tokens: int | None,
        estimated_cost_usd: float | None,
    ) -> None:
        """Record a stage attempt's pre-dispatch estimate (Story 14.1-002).

        Written *before* the agent runs so the estimate is visible alongside the
        actual usage the terminal :meth:`stage_set_usage` later records on the
        same row — the two columns together are the persisted estimate-vs-actual
        reconciliation. Best-effort estimation skips this when it cannot run, so
        old/un-estimated rows keep NULL and render as "—".
        """
        with self._connect() as conn:
            conn.execute(
                "UPDATE stages SET estimated_tokens = ?, estimated_cost_usd = ? "
                "WHERE run_id = ? AND story_id = ? AND stage_name = ? AND attempt = ?",
                (
                    estimated_tokens, estimated_cost_usd,
                    run_id, story_id, stage_name, attempt,
                ),
            )

    def historical_stage_tokens(
        self,
        stage_name: str,
        *,
        harness: str | None = None,
        model: str | None = None,
    ) -> tuple[float, str] | None:
        """Average recorded total tokens for ``stage_name``, segmented by harness+model.

        Story 14.1-002 calibrates the pre-dispatch estimate against the per-stage
        usage already in the ledger. Issue #427 makes it harness-aware so a Codex
        dispatch is not calibrated from predominantly-Claude history. Tries three
        progressively looser cohorts and returns the first with data, tagged with
        which tier matched:

          1. ``harness+model`` — same harness *and* model as the pending dispatch.
          2. ``harness``       — same harness, any model.
          3. ``any``           — every DONE attempt of the stage (the pre-#427 query).

        Each cohort averages the four token components over DONE attempts *that
        recorded usage* (all-NULL-token rows excluded so un-instrumented stages do
        not drag the mean toward zero). A tier whose ``harness``/``model`` filter is
        unknown (``None``) is skipped, so a caller that passes neither collapses to
        the ``any`` rung — today's behaviour. Pre-migration rows (NULL harness/model)
        never match the ``harness``/``harness+model`` filters, so they cannot pollute
        those cohorts; they still serve the ``any`` rung. Returns ``(avg, tier)``, or
        ``None`` when even the widest cohort has no data (caller falls back to the
        crude heuristic).
        """
        tiers: list[tuple[str, str, tuple[object, ...]]] = []
        if harness is not None and model is not None:
            # Story 28.1-002 overwrites `model` with the *served* id the agent
            # reported ("claude-opus-4-8"), while callers ask by the routed tier
            # alias ("opus"). Normalise both sides through `_model_tier` so
            # the cohort keys on the tier: an exact match would miss forever and
            # silently degrade to the `harness` rung, merging escalated-Opus and
            # base-Sonnet history into one average. A registry model (`gpt-5`)
            # matches no tier and normalises to itself, so those cohorts stay
            # exact. NULL models are excluded explicitly — they normalise to ""
            # and must keep serving only the `any` rung.
            tiers.append(
                (
                    "harness+model",
                    "harness = ? AND model IS NOT NULL AND _model_key(model) = ?",
                    (harness, _model_tier(model)),
                )
            )
        if harness is not None:
            tiers.append(("harness", "harness = ?", (harness,)))
        tiers.append(("any", "", ()))

        base = (
            "SELECT AVG("
            "  COALESCE(input_tokens,0) + COALESCE(output_tokens,0) + "
            "  COALESCE(cache_read_tokens,0) + COALESCE(cache_creation_tokens,0)"
            ") AS avg_tokens "
            "FROM stages WHERE stage_name = ? AND status = 'DONE' AND ("
            "  input_tokens IS NOT NULL OR output_tokens IS NOT NULL OR "
            "  cache_read_tokens IS NOT NULL OR cache_creation_tokens IS NOT NULL)"
        )
        with self._connect_ro() as conn:
            conn.create_function("_model_key", 1, _model_tier, deterministic=True)
            for tier, extra, params in tiers:
                sql = base + (f" AND {extra}" if extra else "")
                row = conn.execute(sql, (stage_name, *params)).fetchone()
                if row is not None and row["avg_tokens"] is not None:
                    return float(row["avg_tokens"]), tier
        return None

    def story_prediction(self, run_id: str, story_id: str) -> dict | None:
        """A story's committed pre-dispatch forecast, or ``None`` (Story 28.3-001).

        Subsumes 28.2-002's boolean ``story_has_prediction`` guard: the shared
        build/resume path both *checks* for a committed forecast (a re-entered
        story must keep the forecast it was given before its first stage ran)
        and *replays* it into the model-escalation signal — never re-predicting,
        so routing is identical across a run and its resumes. Also the read the
        28.3-002 pre-dispatch cost gate re-enforces on a re-entered story (a
        resume carries no fresh prediction, so the gate compares the committed
        ``predicted_tokens``/``prediction_confidence`` instead). Read-only and
        tolerant of a pre-migration ledger: returns ``None`` when the story
        carries no forecast (predictor off, or no prediction columns yet), which
        the caller reads as "predict afresh / fall back to points-keyed".
        """
        if not self.db_path.exists():
            return None
        with self._connect_ro() as conn:
            if not self._has_columns(conn, "stories", ("predicted_tokens",)):
                return None
            row = conn.execute(
                "SELECT predicted_tokens, predicted_rework_prob, "
                "prediction_confidence FROM stories "
                "WHERE run_id = ? AND story_id = ?",
                (run_id, story_id),
            ).fetchone()
        if row is None or (row[0] is None and row[1] is None):
            return None
        return {
            "predicted_tokens": row[0],
            "predicted_rework_prob": row[1],
            "prediction_confidence": row[2],
        }

    def story_set_prediction(
        self,
        run_id: str,
        story_id: str,
        *,
        predicted_tokens: int | None,
        predicted_rework_prob: float | None,
        predictor_version: str,
        low_confidence: bool,
    ) -> None:
        """Record a story's pre-dispatch prediction (Story 28.2-002).

        Written *before* the story's first stage dispatches, so the forecast is
        committed ahead of the work it forecasts and cannot be quietly fitted to
        the outcome. ``low_confidence`` persists as the ``prediction_confidence``
        flag (``low``/``high``) — the quality report never suppresses it.
        """
        with self._connect() as conn:
            conn.execute(
                "UPDATE stories SET predicted_tokens = ?, predicted_rework_prob = ?, "
                "predictor_version = ?, prediction_confidence = ? "
                "WHERE run_id = ? AND story_id = ?",
                (
                    predicted_tokens,
                    predicted_rework_prob,
                    predictor_version,
                    "low" if low_confidence else "high",
                    run_id,
                    story_id,
                ),
            )

    def story_reconcile_prediction(
        self, run_id: str, story_id: str
    ) -> dict | None:
        """Stamp a finished story's measured actuals onto its row (Story 28.2-002).

        The post-run half of the prediction-vs-actual reconciliation: sums the
        story's recorded per-stage usage and derives whether it entered rework,
        then writes both onto the same row the prediction was recorded on — so
        scoring quality later is a join, not a re-computation.

        **Rework** is "the story entered a review retry or a bugfix loop": any
        ``bugfix`` stage row, any stage attempt beyond the first, or any FAILED
        stage attempt. The envelope re-ask and the commit-lint amend are recovery
        *dispatches*, not review retries, so they do not count on their own.

        Returns ``None`` — a deliberate no-op — when the row carries no recorded
        prediction (the predictor was off, or the story never reached dispatch),
        so the caller can invoke it unconditionally. Idempotent: both figures are
        absolute assignments, never accumulations. ``actual_tokens`` stays NULL
        when no stage recorded usage at all, so an un-instrumented story reads as
        unknown rather than as a genuinely free one.
        """
        # ``_connect`` yields tuple rows (no row_factory), so these reads index
        # positionally — the column order in each SELECT is the contract.
        with self._connect() as conn:
            row = conn.execute(
                "SELECT predicted_tokens, predicted_rework_prob FROM stories "
                "WHERE run_id = ? AND story_id = ?",
                (run_id, story_id),
            ).fetchone()
            if row is None or (row[0] is None and row[1] is None):
                return None
            usage = conn.execute(
                f"SELECT SUM({_stage_token_sum()}), "
                "SUM(CASE WHEN input_tokens IS NOT NULL OR output_tokens IS NOT NULL "
                "  OR cache_read_tokens IS NOT NULL "
                "  OR cache_creation_tokens IS NOT NULL THEN 1 ELSE 0 END), "
                f"MAX(CASE WHEN {_stage_rework_predicate()} THEN 1 ELSE 0 END) "
                "FROM stages WHERE run_id = ? AND story_id = ?",
                (run_id, story_id),
            ).fetchone()
            tokens = int(usage[0] or 0) if usage is not None and usage[1] else None
            rework = int(usage[2] or 0) if usage is not None else 0
            conn.execute(
                "UPDATE stories SET actual_tokens = ?, actual_rework = ? "
                "WHERE run_id = ? AND story_id = ?",
                (tokens, rework, run_id, story_id),
            )
        return {"actual_tokens": tokens, "actual_rework": rework}

    def story_prediction_rows(self, run_id: str | None = None) -> list[dict]:
        """Every recorded prediction with its reconciled actuals (Story 28.2-002).

        The join the quality report scores. Restricted to ``run_id`` when given,
        otherwise every run in the ledger. Rows never predicted are excluded; rows
        predicted but not yet reconciled are included with NULL actuals so the
        report can exclude them from *its* sample explicitly.
        """
        if not self.db_path.exists():
            return []
        clause = " AND s.run_id = ?" if run_id else ""
        params: tuple[object, ...] = (run_id,) if run_id else ()
        with self._connect_ro() as conn:
            if not self._has_columns(conn, "stories", ("predicted_tokens",)):
                return []
            rows = conn.execute(
                "SELECT s.run_id, s.story_id, s.title, s.status, s.ac_count, "
                "       s.dep_depth, s.scope_proxy, s.predicted_tokens, "
                "       s.predicted_rework_prob, s.predictor_version, "
                "       s.prediction_confidence, s.actual_tokens, s.actual_rework "
                "FROM stories s WHERE s.predicted_tokens IS NOT NULL" + clause
                + " ORDER BY s.rowid",
                params,
            ).fetchall()
        return [dict(r) for r in rows]

    def prediction_training_rows(self) -> list[dict]:
        """The reconciled per-story history the predictor trains on (Story 28.2-002).

        One row per **completed** story across every run that actually recorded
        usage: its discovery features, its inventory risk flag, the measured token
        total across all its stages, and whether it entered rework. Derived from
        the existing `stories`/`stages` tables rather than the prediction columns,
        so history accumulates whether or not the predictor was ever enabled — a
        first run with the flag on still has something to learn from.

        Stories still in flight are excluded (their usage is incomplete) — which
        includes every *parked* status, not just IN_PROGRESS, because `sdlc
        resume` re-enters those too; see :data:`_TRAINABLE_STORY_STATES`. So are
        stories no stage recorded usage for (they would drag the mean toward zero
        — the same all-NULL exclusion :meth:`historical_stage_tokens` applies).
        """
        if not self.db_path.exists():
            return []
        with self._connect_ro() as conn:
            if not self._has_columns(conn, "stories", ("ac_count",)):
                return []
            placeholders = ", ".join("?" for _ in _TRAINABLE_STORY_STATES)
            rows = conn.execute(
                f"""
                SELECT s.run_id, s.story_id, s.ac_count, s.dep_depth, s.scope_proxy,
                       (SELECT i.risk FROM story_inventory i
                          WHERE i.story_id = s.story_id) AS risk,
                       (SELECT SUM({_stage_token_sum("st.")}) FROM stages st
                          WHERE st.run_id = s.run_id AND st.story_id = s.story_id
                        ) AS actual_tokens,
                       (SELECT MAX(CASE WHEN {_stage_rework_predicate("st.")}
                                        THEN 1 ELSE 0 END)
                          FROM stages st
                          WHERE st.run_id = s.run_id AND st.story_id = s.story_id
                        ) AS actual_rework,
                       (SELECT COUNT(*) FROM stages st
                          WHERE st.run_id = s.run_id AND st.story_id = s.story_id
                            AND (st.input_tokens IS NOT NULL
                                 OR st.output_tokens IS NOT NULL
                                 OR st.cache_read_tokens IS NOT NULL
                                 OR st.cache_creation_tokens IS NOT NULL)
                        ) AS measured
                FROM stories s
                WHERE s.status IN ({placeholders})
                ORDER BY s.rowid
                """,
                tuple(_TRAINABLE_STORY_STATES),
            ).fetchall()
        return [dict(r) for r in rows if r["measured"]]

    def story_risk(self, story_id: str) -> str | None:
        """The inventory's ``**Risk Level**:`` for a story, or None when unknown.

        The predictor's cohort key reads this; an unsynced repo simply has no
        inventory row, which resolves to the ``unknown`` risk flag rather than an
        assumed default.
        """
        return self._inventory_get_column(story_id, "risk")

    @staticmethod
    def _has_columns(
        conn: sqlite3.Connection, table: str, columns: tuple[str, ...]
    ) -> bool:
        """Whether ``table`` carries every column in ``columns``.

        Read-only callers never migrate, so an un-migrated ledger must degrade to
        a clean empty result rather than raising on a missing column.
        """
        present = {r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
        return all(col in present for col in columns)

    def reset_story(self, run_id: str, story_id: str) -> None:
        """Roll a story back to a fresh, unbuilt state (Story 10.2-001).

        Deletes every stage attempt for the story and clears its branch, PR, and
        current stage, then sets its status to TODO so the next ``resume``/
        ``build`` rebuilds it from the first pipeline stage. The story row itself
        is preserved (title/epic/priority stay) so the queue is unaffected. Used
        only by ``sdlc rollback``, which guards merged stories before calling
        this.

        Story 28.2-002: the prediction-vs-actual pair goes with the attempt.
        ``actual_tokens``/``actual_rework`` are *derived from* the stage rows this
        method just deleted, so leaving them would have `predict-quality` score a
        discarded attempt as the story's real outcome; and the prediction was
        recorded for that same discarded dispatch, so keeping it would pair a
        stale forecast with whatever the rebuild goes on to cost. Both halves are
        cleared together — the row reads as never-predicted, which is what "a
        fresh, unbuilt state" means. The discovery features (28.2-001) describe
        the *spec*, not the attempt, so they stay.
        """
        with self._connect() as conn:
            conn.execute(
                "DELETE FROM stages WHERE run_id = ? AND story_id = ?",
                (run_id, story_id),
            )
            conn.execute(
                "UPDATE stories SET status = 'TODO', pr_number = NULL, "
                "branch = NULL, current_stage = NULL, "
                "predicted_tokens = NULL, predicted_rework_prob = NULL, "
                "predictor_version = NULL, prediction_confidence = NULL, "
                "actual_tokens = NULL, actual_rework = NULL "
                "WHERE run_id = ? AND story_id = ?",
                (run_id, story_id),
            )

    def event_log(
        self,
        run_id: str,
        story_id: str,
        level: str,
        source: str,
        message: str,
        *,
        kind: str | None = None,
    ) -> None:
        """Append an audit event row (mirrors every cmux log call).

        ``kind`` (optional) tags a machine-readable event — e.g. the
        ``park-note`` a parked story's status row is read from (35.5-001).
        """
        with self._connect() as conn:
            if kind is None:
                conn.execute(
                    "INSERT INTO events(run_id, story_id, level, source, message) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (run_id or None, story_id or None, level, source or None, message),
                )
                return
            conn.execute(
                "INSERT INTO events(run_id, story_id, level, source, message, kind) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (run_id or None, story_id or None, level, source or None, message, kind),
            )

    def story_park_notes(self, run_id: str) -> dict[str, str]:
        """The latest ``park-note`` label per story for ``run_id`` (Story 35.5-001).

        A story parked on recovery work it pushed reads ``fix pushed · awaiting
        CI`` (or ``· CI red``) in ``sdlc status`` and both dashboards. Read-only;
        an unmigrated ledger without the ``kind`` column degrades to no notes.
        """
        if not self.db_path.exists():
            return {}
        try:
            with self._connect_ro() as conn:
                rows = conn.execute(
                    "SELECT story_id, message FROM events WHERE id IN ("
                    "SELECT MAX(id) FROM events WHERE run_id = ? AND kind = 'park-note' "
                    "GROUP BY story_id)",
                    (run_id,),
                ).fetchall()
        except sqlite3.OperationalError:
            return {}
        return {r[0]: r[1] for r in rows if r[0]}

    def story_status(self, run_id: str, story_id: str) -> str | None:
        """The story row's current status, or ``None`` when it has no row."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT status FROM stories WHERE run_id = ? AND story_id = ?",
                (run_id, story_id),
            ).fetchone()
        return row[0] if row else None

    def progress_log(
        self, run_id: str, story_id: str, stage: str, kind: str, message: str
    ) -> None:
        """Append a fine-grained sub-stage progress event (Story 11.1-002).

        Recorded at ``level = 'progress'`` / ``source = 'agent'`` with the
        sub-stage ``stage`` and a fixed ``kind`` (see :mod:`sdlc.progress`), so
        the dashboard and ``sdlc status`` can show what an agent is doing
        mid-stage. Kept out of the human ``recent_events`` audit list (which
        filters progress rows) so a high-volume stream never floods it.
        """
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO events(run_id, story_id, level, source, message, "
                "stage, kind) VALUES (?, ?, 'progress', 'agent', ?, ?, ?)",
                (run_id or None, story_id or None, message, stage or None, kind or None),
            )

    def stall_log(
        self,
        run_id: str,
        story_id: str,
        stage: str | None,
        source: str | None,
        waited_s: int,
    ) -> None:
        """Record one rate-limit stall as its own ledger dimension (Story 27.3-004).

        ``waited_s`` is the time the controller waited in-process for a window
        to reopen — quota backoff, not agent runtime — so stage durations stay
        unpolluted and outlier runs are diagnosable at a glance. ``story_id`` is
        empty for a run-level wait (a resume honouring a persisted reset);
        ``stage`` is None when the stall happened between dispatches.
        """
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO stalls(run_id, story_id, stage, source, waited_s) "
                "VALUES (?, ?, ?, ?, ?)",
                (run_id, story_id or None, stage or None, source or None, int(waited_s)),
            )

    def run_stall_totals(self, run_id: str) -> dict:
        """Aggregate stall seconds for ``run_id`` (Story 27.3-004).

        Returns ``{"total_s": int, "by_story": {story_id: seconds}}`` — the
        run-wide stall total (including run-level waits with no story) and the
        per-story breakdown. Degrades to zeros when the DB is absent or the
        ledger predates the stalls table (read-only viewers never migrate), so
        the status/dashboard read side can never crash on an old ledger.
        """
        zero = {"total_s": 0, "by_story": {}}
        if not self.db_path.exists():
            return zero
        with self._connect_ro() as conn:
            tables = {
                r[0] for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            if "stalls" not in tables:
                return zero
            rows = conn.execute(
                "SELECT story_id, SUM(waited_s) AS waited FROM stalls "
                "WHERE run_id = ? GROUP BY story_id",
                (run_id,),
            ).fetchall()
        return {
            "total_s": sum(int(r["waited"] or 0) for r in rows),
            "by_story": {
                r["story_id"]: int(r["waited"] or 0)
                for r in rows if r["story_id"]
            },
        }

    # --- Story inventory (Epic-22) -----------------------------------------
    # The cross-backlog cache the MD-spec projector (Story 22.1-002) fills and
    # the host issue mirror + portfolio dashboard read. The projector owns the
    # *spec* columns (epic/feature/title/points/risk); the sync/build paths own
    # the *cache* columns (status/owner/host/issue_ref/harness), so the upsert
    # below deliberately refreshes only the spec columns and leaves the cache
    # columns untouched on conflict.

    def inventory_story_ids(self) -> set[str]:
        """Return the bare story ids already present in the inventory cache."""
        with self._connect() as conn:
            return {
                r[0] for r in conn.execute("SELECT story_id FROM story_inventory")
            }

    def inventory_upsert_specs(
        self, rows: Iterable[tuple[str, str, str, str, int | None, str | None]]
    ) -> None:
        """Upsert MD-projected spec rows in one transaction (Story 22.1-002).

        Each ``rows`` tuple is ``(story_id, epic, feature, title, points, risk)``
        — the spec projected from the MD. On conflict (the story already exists)
        only those spec columns are refreshed; ``status``/``owner``/``host``/
        ``issue_ref``/``harness`` are left as-is so a story already linked to an
        issue keeps its cached host fields (MD owns the spec, sync/build own the
        cache — one writer per field). Rows for stories no longer in the MD are
        never touched here; the projector reports them as removed (it does not
        silently drop them).
        """
        with self._connect() as conn:
            conn.executemany(
                "INSERT INTO story_inventory "
                "  (story_id, epic, feature, title, points, risk, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP) "
                "ON CONFLICT(story_id) DO UPDATE SET "
                "  epic = excluded.epic, "
                "  feature = excluded.feature, "
                "  title = excluded.title, "
                "  points = excluded.points, "
                "  risk = excluded.risk, "
                "  updated_at = CURRENT_TIMESTAMP",
                rows,
            )

    def inventory_ensure_row(self, story_id: str) -> None:
        """Insert a bare inventory row for ``story_id`` when none exists (Story 35.3-002).

        A fleet worker's fresh clone has no projected specs, and
        :meth:`inventory_set_mapping` is a no-op on an absent row — so seeding a
        carried mapping needs the row first. Only the key is written; the
        projector fills the spec columns later and leaves the mapping alone.
        """
        with self._connect() as conn:
            conn.execute(
                "INSERT OR IGNORE INTO story_inventory (story_id) VALUES (?)",
                (story_id,),
            )

    def inventory_get_mapping(self, story_id: str) -> tuple[str, str] | None:
        """Return ``(host, issue_ref)`` for a mapped story, or None when unmapped.

        Story 22.2-003: the story↔issue mapping lives in the inventory cache. A
        row exists for every projected story but is *unmapped* until the mirror
        records its host issue; both columns must be set for a mapping to count
        (a half-written row reads as unmapped, so the mirror recovers it via the
        body marker rather than trusting a dangling ref).
        """
        with self._connect() as conn:
            row = conn.execute(
                "SELECT host, issue_ref FROM story_inventory WHERE story_id = ?",
                (story_id,),
            ).fetchone()
        if row is None or row[0] is None or row[1] is None:
            return None
        return (row[0], row[1])

    def inventory_any_mapped(self) -> bool:
        """True when *any* story in the inventory is mapped to a host issue.

        The evidence that this checkout participates in the story mirror at all
        (issue #677). ``build_issue`` gates its marker-recovery search on it, so
        a repo that never ran ``sdlc issues init`` never pays a live host lookup
        for a story that was simply never mirrored.
        """
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM story_inventory "
                "WHERE host IS NOT NULL AND issue_ref IS NOT NULL LIMIT 1"
            ).fetchone()
        return row is not None

    def inventory_set_mapping(
        self, story_id: str, host: str | None, issue_ref: str | None
    ) -> None:
        """Record (or clear) a story's host issue mapping in the inventory cache.

        Story 22.2-003: the mirror calls this after creating/recovering an issue
        so a re-run updates that issue instead of duplicating it. Passing
        ``None``/``None`` clears the mapping (used to recover a story whose issue
        survives but whose local ref was lost). Spec columns are untouched — one
        writer per field. A no-op when the story row is absent (the projector
        owns row creation).
        """
        with self._connect() as conn:
            conn.execute(
                "UPDATE story_inventory "
                "SET host = ?, issue_ref = ?, updated_at = CURRENT_TIMESTAMP "
                "WHERE story_id = ?",
                (host, issue_ref, story_id),
            )

    # --- Reconcile cache columns (Story 22.4-001) --------------------------
    # The sync reconcile owns `status` (pushed *to* the host as a status label)
    # and the pulled human fields `owner`/`human_status` (read *from* the host).
    # Each is a single-column update so the field-directional contract is exact:
    # push touches managed fields only, pull touches human fields only — one
    # writer per field, no echo loop.

    def _inventory_get_column(self, story_id: str, column: str) -> str | None:
        """Read one inventory cache column for a story, or None when unset/absent.

        ``column`` is one of the fixed reconcile column names (never user input),
        so the f-string is safe — SQLite cannot parametrise a column name.
        """
        with self._connect() as conn:
            row = conn.execute(
                f"SELECT {column} FROM story_inventory WHERE story_id = ?",
                (story_id,),
            ).fetchone()
        return row[0] if row is not None else None

    def _inventory_set_column(self, story_id: str, column: str, value: str | None) -> None:
        """Write one inventory cache column for a story (a no-op when the row is absent)."""
        with self._connect() as conn:
            conn.execute(
                f"UPDATE story_inventory "
                f"SET {column} = ?, updated_at = CURRENT_TIMESTAMP "
                f"WHERE story_id = ?",
                (value, story_id),
            )

    def inventory_get_status(self, story_id: str) -> str | None:
        """The cached execution status the reconcile pushes as a status label."""
        return self._inventory_get_column(story_id, "status")

    def inventory_set_status(self, story_id: str, status: str | None) -> None:
        """Set the cached execution status (build/sync owned)."""
        self._inventory_set_column(story_id, "status", status)

    def build_done_story_ids(self) -> set[str]:
        """Story ids that completed a build run (any run reached ``DONE``).

        Story 22.6-001: `sdlc issues init` adopting an already-built repo seeds the
        inventory `status` from this so the portfolio reflects shipped work instead
        of a blanket TODO. A story counts as done if *any* run completed it — the
        `stories` table is keyed per-run, so it can also hold earlier non-DONE rows.
        """
        with self._connect() as conn:
            return {
                r[0]
                for r in conn.execute(
                    "SELECT DISTINCT story_id FROM stories WHERE status = 'DONE'"
                )
            }

    def inventory_get_owner(self, story_id: str) -> str | None:
        """The cached host assignee pulled by the reconcile."""
        return self._inventory_get_column(story_id, "owner")

    def inventory_set_owner(self, story_id: str, owner: str | None) -> None:
        """Set the cached owner (the pull side writes this from the host assignee)."""
        self._inventory_set_column(story_id, "owner", owner)

    def inventory_get_human_status(self, story_id: str) -> str | None:
        """The pulled human signal (`blocked`/`wontfix`), or None."""
        return self._inventory_get_column(story_id, "human_status")

    def inventory_set_human_status(self, story_id: str, human_status: str | None) -> None:
        """Set the pulled human signal (the pull side writes this from host labels)."""
        self._inventory_set_column(story_id, "human_status", human_status)

    def inventory_wontfix_story_ids(self) -> set[str]:
        """Story ids the host has flagged ``wontfix`` — the build skips these.

        Story 22.4-001: the reconcile pulls a `wontfix` label into
        `human_status`; the build consults this set so it never works a story a
        human has explicitly declined.
        """
        with self._connect() as conn:
            return {
                r[0]
                for r in conn.execute(
                    "SELECT story_id FROM story_inventory WHERE human_status = 'wontfix'"
                )
            }

    def inventory_stories_for_epic(self, epic: str) -> list[str]:
        """Return every story id in ``epic`` from the inventory, sorted.

        Story 22.5-002: the epic-cascade enumerates an epic's stories from the
        inventory (projected by Story 22.1-002). Ordered by story id so a cascade
        is deterministic and a resumed pass covers stories in a stable sequence.
        """
        with self._connect() as conn:
            return [
                r[0]
                for r in conn.execute(
                    "SELECT story_id FROM story_inventory WHERE epic = ? "
                    "ORDER BY story_id",
                    (epic,),
                )
            ]

    def inventory_rows(self) -> list[dict]:
        """Every ``story_inventory`` row, read-only, for the portfolio panel.

        Story 22.6-001: the dashboard portfolio renders offline from this local
        cache (no host call). Read-only with the busy-timeout connection so a
        dashboard poll issued while the controller is writing waits out the lock
        instead of erroring. Returns ``[]`` when the DB is absent or predates the
        inventory migration (a read-only viewer never migrates), so the panel
        shows its empty state rather than raising. Ordered by story id for a
        deterministic render.
        """
        if not self.db_path.exists():
            return []
        with self._connect_ro() as conn:
            tables = {
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table'"
                )
            }
            if "story_inventory" not in tables:
                return []
            rows = conn.execute(
                "SELECT story_id, epic, feature, title, points, risk, status, "
                "owner, human_status, host, issue_ref, harness "
                "FROM story_inventory ORDER BY story_id"
            ).fetchall()
        return [dict(r) for r in rows]

    # --- Read-only queries -------------------------------------------------
    # These power `sdlc status`. They open the ledger read-only with a
    # busy timeout so a poll issued *while the controller is writing* waits out
    # the brief writer lock instead of erroring. A missing DB file is reported
    # as "no run yet" (None / empty), never an exception — the status command
    # and the polling skill treat absence as "not started".

    @contextmanager
    def _connect_ro(self) -> Iterator[sqlite3.Connection]:
        """Open a read-only connection to the ledger (caller guarantees it exists)."""
        conn = sqlite3.connect(f"file:{self.db_path}?mode=ro", uri=True, timeout=2.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA busy_timeout = 2000;")
            yield conn
        finally:
            conn.close()

    def latest_run_id(self) -> str | None:
        """The most recently started run id, or None when there is no run / no DB."""
        if not self.db_path.exists():
            return None
        with self._connect_ro() as conn:
            row = conn.execute(
                "SELECT id FROM runs ORDER BY started_at DESC, rowid DESC LIMIT 1"
            ).fetchone()
        return row["id"] if row else None

    def latest_resumable_run(self, scope: str | None = None) -> str | None:
        """The most recent resumable run id (optionally for ``scope``), or None.

        A clean build close-out stamps a terminal status, so a run still marked
        ``IN_PROGRESS`` is one that was interrupted before finishing — exactly
        what ``sdlc resume`` recovers. Story 14.1-003 adds ``RATE_LIMITED``: a run
        durably parked because the Max plan's window reset is beyond the auto-wait
        cap is *also* resumable (it is waiting for time, not done), so `sdlc
        resume` continues it once the window reopens. ``scope`` ``None``/``all``
        matches any scope; a specific scope (``epic-99``, a story id) filters to
        that run.

        Issue #679: ``FAILED`` is deliberately excluded even though a run the
        controller closed FAILED after a transient dispatch error (an expired
        OAuth session, a #651-class auth/rate failure) can be just as resumable
        as an ``IN_PROGRESS`` one — ``FAILED`` also covers genuine, non-transient
        failures, so auto-picking the latest one here would silently retry a
        permanently broken run. Use :meth:`latest_failed_run` to surface that run
        for an explicit ``sdlc resume --run <id>`` instead.
        """
        if not self.db_path.exists():
            return None
        # Story 19.1-001: a composite scope is stored as a canonical (sorted,
        # deduped) label, so canonicalise the lookup key too — `epic-18 epic-15`
        # and `epic-15,epic-18` then exact-match the same run, order-independent.
        if scope is not None:
            scope = canonical_scope(scope)
        with self._connect_ro() as conn:
            if scope and scope.lower() != "all":
                row = conn.execute(
                    "SELECT id FROM runs WHERE status IN ('IN_PROGRESS', 'RATE_LIMITED') "
                    "AND scope = ? ORDER BY started_at DESC, rowid DESC LIMIT 1",
                    (scope,),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT id FROM runs WHERE status IN ('IN_PROGRESS', 'RATE_LIMITED') "
                    "ORDER BY started_at DESC, rowid DESC LIMIT 1"
                ).fetchone()
        return row["id"] if row else None

    def in_progress_or_failed_runs(self, scope: str) -> list[str]:
        """Every ``IN_PROGRESS`` or ``FAILED`` run id of exactly ``scope``, oldest first (Story 35.4-005)."""
        if not self.db_path.exists():
            return []
        with self._connect_ro() as conn:
            rows = conn.execute(
                "SELECT id FROM runs WHERE status IN ('IN_PROGRESS', 'FAILED') AND scope = ? "
                "ORDER BY started_at, rowid",
                (scope,),
            ).fetchall()
        return [row["id"] for row in rows]

    def latest_failed_run(self, scope: str | None = None) -> str | None:
        """The most recent ``FAILED`` run id (optionally for ``scope``), or None.

        Issue #679: mirrors :meth:`latest_resumable_run`'s query but for the
        ``FAILED`` status that method deliberately excludes from automatic
        discovery. Callers use this to *name* a FAILED run's stories may still
        be resumable via an explicit ``sdlc resume --run <id>`` — never to
        auto-resume it, since ``FAILED`` also covers genuinely dead runs.
        """
        if not self.db_path.exists():
            return None
        if scope is not None:
            scope = canonical_scope(scope)
        with self._connect_ro() as conn:
            if scope and scope.lower() != "all":
                row = conn.execute(
                    "SELECT id FROM runs WHERE status = 'FAILED' "
                    "AND scope = ? ORDER BY started_at DESC, rowid DESC LIMIT 1",
                    (scope,),
                ).fetchone()
            else:
                row = conn.execute(
                    "SELECT id FROM runs WHERE status = 'FAILED' "
                    "ORDER BY started_at DESC, rowid DESC LIMIT 1"
                ).fetchone()
        return row["id"] if row else None

    def state_rows(self, run_id: str) -> list[dict]:
        """Every persisted stage-machine row for ``run_id`` for `sdlc state`.

        Each row is ``{story_id, stage_name, status, attempt, branch,
        pr_number, harness, model}`` in a stable, chronological order (by story,
        then start time) — a greppable dump of the state machine for debugging.
        ``harness`` (Story 20.2-002) is the harness that ran the stage; a
        pre-migration ledger (no ``harness`` column) and old NULL rows both read
        as the built-in default ``claude``. ``model`` (Story 27.2-002 AC4) is
        the resolved model the stage ran on; pre-migration ledgers and unrouted
        rows read as None (CLI default).
        """
        if not self.db_path.exists():
            return []
        with self._connect_ro() as conn:
            # Tolerate a ledger created before the harness column existed
            # (read-only viewers never migrate): select it only when present.
            cols = {r[1] for r in conn.execute("PRAGMA table_info(stages)").fetchall()}
            harness_sel = (
                "COALESCE(st.harness, ?)" if "harness" in cols else "?"
            )
            model_sel = "st.model" if "model" in cols else "NULL"
            rows = conn.execute(
                f"""
                SELECT st.story_id, st.stage_name, st.status, st.attempt,
                       s.branch, s.pr_number, {harness_sel} AS harness,
                       {model_sel} AS model
                FROM stages st
                JOIN stories s
                  ON st.run_id = s.run_id AND st.story_id = s.story_id
                WHERE st.run_id = ?
                ORDER BY st.story_id, st.started_at, st.rowid
                """,
                (DEFAULT_HARNESS, run_id),
            ).fetchall()
        return [dict(r) for r in rows]

    def run_ids_with_prefix(self, prefix: str) -> list[str]:
        """Every run id starting with ``prefix`` (Issue #546).

        An exact id short-circuits to itself, so a full id can never be reported
        ambiguous by a run that happens to extend it. Otherwise this is the raw
        candidate list and the *caller* decides what 0 or 2+ matches mean — the
        CLI turns them into "unknown run id" and "ambiguous run id" errors rather
        than letting a miss masquerade as an empty result.
        """
        if not self.db_path.exists() or not prefix:
            return []
        with self._connect_ro() as conn:
            exact = conn.execute(
                "SELECT id FROM runs WHERE id = ?", (prefix,)
            ).fetchone()
            if exact is not None:
                return [exact["id"]]
            # LIKE would treat `%`/`_` in the prefix as wildcards; compare on a
            # substring of the same length instead so the match stays literal.
            rows = conn.execute(
                "SELECT id FROM runs WHERE substr(id, 1, ?) = ? ORDER BY id",
                (len(prefix), prefix),
            ).fetchall()
        return [r["id"] for r in rows]

    def run_row(self, run_id: str) -> dict | None:
        """The `runs` row for ``run_id`` as a dict, or None when absent."""
        if not self.db_path.exists():
            return None
        with self._connect_ro() as conn:
            row = conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        return dict(row) if row else None

    def run_set_routing(self, run_id: str, snapshot: dict) -> None:
        """Freeze the run's fully-resolved routing config on its row (28.4-001).

        Written once, at run creation, *before* the first dispatch. Every resume
        replays this snapshot instead of re-resolving against the current config
        file or overrides, so routing is identical across a run and all of its
        resumes even if `.sdlc-model-routing.yaml` or a `--model-<stage>` pin
        changed in between.
        """
        with self._connect() as conn:
            conn.execute(
                "UPDATE runs SET model_routing = ? WHERE id = ?",
                (json.dumps(snapshot), run_id),
            )

    def run_routing(self, run_id: str) -> dict:
        """The run's frozen routing snapshot, or ``{}`` when it has none.

        ``{}`` means the run predates Story 28.4-001's resolve-and-freeze (the
        Migration 15 backfill stamps such rows explicitly, so this is only the
        belt-and-braces path for a row written by a code path that does not
        snapshot). Consumers read an absent snapshot as *routing off*, which is
        both the conservative reading and what those runs actually did.
        """
        if not self.db_path.exists():
            return {}
        with self._connect_ro() as conn:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(runs)").fetchall()}
            if "model_routing" not in cols:
                return {}  # ledger predates Migration 15
            row = conn.execute(
                "SELECT model_routing FROM runs WHERE id = ?", (run_id,)
            ).fetchone()
        if row is None or not row["model_routing"]:
            return {}
        try:
            snapshot = json.loads(row["model_routing"])
        except (ValueError, TypeError):
            return {}
        return snapshot if isinstance(snapshot, dict) else {}

    def run_set_harness_routing(self, run_id: str, harness_map: dict) -> None:
        """Freeze the run's effective role->harness map on its row (Issue #543).

        Written once, at run creation, *before* the first dispatch — mirroring
        :meth:`run_set_routing` for models. The CLI has by then layered
        ``--harness`` over the repo ``.sdlc-harness.yaml`` over the registry
        ``default:``, so what is frozen here is the routing the run actually
        dispatches with. Every resume replays it instead of re-resolving, so an
        edit to `.sdlc-harness.yaml` between a run and its resume cannot silently
        move an in-progress run onto a different harness.
        """
        with self._connect() as conn:
            conn.execute(
                "UPDATE runs SET harness_routing = ? WHERE id = ?",
                (json.dumps(harness_map or {}), run_id),
            )

    def run_harness_routing(self, run_id: str) -> dict[str, str]:
        """The run's frozen role->harness map, or ``{}`` when it has none.

        ``{}`` means "no per-role routing" — every role on the built-in ``claude``
        default. A run predating Migration 17 never persisted its map, so that
        migration's backfill (:func:`_backfill_harness_routing`) recovers it from
        the run's own routing event before this ever reads NULL; a run left NULL
        is one the backfill found no routing evidence for, which is the unrouted
        case. Non-string entries in a hand-edited or corrupt snapshot are dropped
        rather than propagated into dispatch.
        """
        if not self.db_path.exists():
            return {}
        with self._connect_ro() as conn:
            cols = {r[1] for r in conn.execute("PRAGMA table_info(runs)").fetchall()}
            if "harness_routing" not in cols:
                return {}  # ledger predates Migration 17
            row = conn.execute(
                "SELECT harness_routing FROM runs WHERE id = ?", (run_id,)
            ).fetchone()
        if row is None or not row["harness_routing"]:
            return {}
        try:
            snapshot = json.loads(row["harness_routing"])
        except (ValueError, TypeError):
            return {}
        if not isinstance(snapshot, dict):
            return {}
        return {
            str(role): harness
            for role, harness in snapshot.items()
            if isinstance(role, str) and isinstance(harness, str) and harness
        }

    def run_usage_totals(self, run_id: str) -> dict:
        """Running token + notional-cost accrual for ``run_id`` (Story 14.1-001).

        Sums the four per-stage token components and the notional ``cost_usd``
        across every recorded stage attempt for the run — the live accrual the
        budget gate reads between stories. The cost is list-priced per attempt
        (:func:`_priced_cost`, Story 34.2-001), matching the dashboard. Returns ``{"tokens": int,
        "cost_usd": float}``; both are 0 when no usage has been recorded yet, the
        ledger predates token capture, or the DB is absent, so the gate degrades
        to "no spend seen" rather than crashing.
        """
        zero = {"tokens": 0, "cost_usd": 0.0}
        if not self.db_path.exists():
            return zero
        with self._connect_ro() as conn:
            stage_cols = {
                r[1] for r in conn.execute("PRAGMA table_info(stages)").fetchall()
            }
            if "input_tokens" not in stage_cols:
                return zero
            model_sel = "model" if "model" in stage_cols else "NULL AS model"
            rows = conn.execute(
                "SELECT input_tokens, output_tokens, cache_read_tokens, "
                f"cache_creation_tokens, cost_usd, {model_sel} "
                "FROM stages WHERE run_id = ?",
                (run_id,),
            ).fetchall()
        return {
            "tokens": sum(_sum_tokens(dict(r)) or 0 for r in rows),
            "cost_usd": float(sum(_priced_cost(dict(r)) or 0.0 for r in rows)),
        }

    def story_rows(self, run_id: str) -> list[dict]:
        """Per-story progress for ``run_id``, newest-stage first.

        ``current_stage`` / ``stage_status`` are derived from the ``stages``
        table (the controller never populates ``stories.current_stage``): the
        latest stage attempt by start time wins.
        """
        if not self.db_path.exists():
            return []
        with self._connect_ro() as conn:
            # Story 11.2-007: the dashboard reads read-only and never migrates, so
            # an unmigrated ledger may lack the wave/dependencies columns. Select
            # them only when present and degrade to NULL otherwise — mirroring the
            # column guard stage_breakdown uses for the usage columns.
            cols = {r[1] for r in conn.execute("PRAGMA table_info(stories)").fetchall()}
            wave_sel = "s.wave" if "wave" in cols else "NULL AS wave"
            deps_sel = (
                "s.dependencies" if "dependencies" in cols else "NULL AS dependencies"
            )
            rows = conn.execute(
                f"""
                SELECT
                    s.story_id, s.title, s.priority, s.status, s.pr_number,
                    {wave_sel}, {deps_sel},
                    (SELECT st.stage_name FROM stages st
                       WHERE st.run_id = s.run_id AND st.story_id = s.story_id
                       ORDER BY st.started_at DESC, st.rowid DESC LIMIT 1) AS current_stage,
                    (SELECT st.status FROM stages st
                       WHERE st.run_id = s.run_id AND st.story_id = s.story_id
                       ORDER BY st.started_at DESC, st.rowid DESC LIMIT 1) AS stage_status
                FROM stories s
                WHERE s.run_id = ?
                ORDER BY s.rowid
                """,
                (run_id,),
            ).fetchall()
        # `dependencies` is stored as a JSON array; an un-recorded story (older
        # ledger, `--sequential` schedule, or a done-skip outside the cohorts)
        # reads back as an empty list / NULL wave.
        out: list[dict] = []
        for r in rows:
            d = dict(r)
            raw_deps = d.get("dependencies")
            d["dependencies"] = json.loads(raw_deps) if raw_deps else []
            out.append(d)
        return out

    def recent_events(self, run_id: str, limit: int = 10) -> list[dict]:
        """The last ``limit`` human audit events for ``run_id``, oldest-first.

        The internal ``config`` marker event (run options) and the high-volume
        ``progress`` sub-stage events (Story 11.1-002, surfaced separately via
        :meth:`latest_progress`) are excluded so neither clutters or floods the
        human-facing event log.
        """
        if not self.db_path.exists():
            return []
        with self._connect_ro() as conn:
            rows = conn.execute(
                "SELECT ts, level, source, story_id, message FROM events "
                "WHERE run_id = ? AND level != 'progress' "
                "AND (source IS NULL OR source != 'config') "
                "ORDER BY id DESC LIMIT ?",
                (run_id, limit),
            ).fetchall()
        return [dict(r) for r in reversed(rows)]

    def latest_progress(self, run_id: str) -> dict[str, dict]:
        """The most recent sub-stage progress event per story for ``run_id``.

        Returns ``{story_id: {stage, kind, message, ts}}`` — the single newest
        ``progress`` event for each story, which is what ``sdlc status`` and the
        dashboard render as current sub-stage activity. Empty when the run has no
        progress events (older runs / captured-mode fallback). The grouped
        ``MAX(id)`` makes SQLite return the bare columns from the latest row.
        """
        if not self.db_path.exists():
            return {}
        with self._connect_ro() as conn:
            # Tolerate a ledger created before the progress columns existed
            # (read-only viewers never migrate): no stage/kind column means no
            # progress events were ever recorded, so report none.
            cols = {r[1] for r in conn.execute("PRAGMA table_info(events)").fetchall()}
            if "stage" not in cols or "kind" not in cols:
                return {}
            rows = conn.execute(
                "SELECT story_id, stage, kind, message, ts, MAX(id) AS id "
                "FROM events WHERE run_id = ? AND level = 'progress' "
                "AND story_id IS NOT NULL GROUP BY story_id",
                (run_id,),
            ).fetchall()
        out: dict[str, dict] = {}
        for r in rows:
            out[r["story_id"]] = {
                "stage": r["stage"],
                "kind": r["kind"],
                "message": r["message"],
                "ts": r["ts"],
            }
        return out

    def run_config(self, run_id: str) -> dict:
        """The run's options, recorded as a ``config`` event at start (or {})."""
        if not self.db_path.exists():
            return {}
        with self._connect_ro() as conn:
            row = conn.execute(
                "SELECT message FROM events WHERE run_id = ? AND source = 'config' "
                "ORDER BY id DESC LIMIT 1",
                (run_id,),
            ).fetchone()
        if row is None:
            return {}
        try:
            return json.loads(row["message"])
        except (ValueError, TypeError):
            return {}

    def run_origins(self) -> dict[str, str | None]:
        """Run id → the origin remote its ``config`` event stamped (Story 34.5-002).

        Only runs that recorded a config event appear; ``None`` is a run that
        predates origin stamping (or had no origin remote), which the calibrator
        cannot attribute to any repo. Read-only and tolerant of a missing ledger.
        """
        if not self.db_path.exists():
            return {}
        with self._connect_ro() as conn:
            rows = conn.execute(
                "SELECT run_id, message FROM events WHERE source = 'config' "
                "AND run_id IS NOT NULL ORDER BY id"
            ).fetchall()
        origins: dict[str, str | None] = {}
        for row in rows:  # the latest config event per run wins
            try:
                config = json.loads(row["message"])
            except (ValueError, TypeError):
                continue
            origin = config.get("origin") if isinstance(config, dict) else None
            origins[row["run_id"]] = origin if isinstance(origin, str) and origin else None
        return origins

    def preflight_state(self, run_id: str, *, now: datetime | None = None) -> dict | None:
        """Where ``run_id``'s preflight stands, from its ``preflight`` events (Story 35.4-005).

        ``None`` when the run never began one (``--skip-preflight``, or a run from
        before preflight was a phase). Otherwise ``{state, command, reason,
        started_at, finished_at, duration_seconds}``: ``state`` is ``running`` /
        ``passed`` / ``failed``, or ``interrupted`` for a gate with no outcome on a
        run that is no longer ``IN_PROGRESS``; ``reason`` the ``PRE_FLIGHT_*`` line
        of a failure, and ``duration_seconds`` the elapsed time so far while
        running (None once interrupted). The latest ``started`` event wins, so a
        resume that re-ran the gate reports its own.
        """
        if not self.db_path.exists():
            return None
        with self._connect_ro() as conn:
            rows = conn.execute(
                "SELECT ts, message FROM events WHERE run_id = ? AND source = 'preflight' "
                "ORDER BY id",
                (run_id,),
            ).fetchall()
            run = conn.execute("SELECT status FROM runs WHERE id = ?", (run_id,)).fetchone()
        return _fold_preflight(rows, now=now, run_status=run["status"] if run else None)

    def preflight_owed(self, run_id: str) -> bool:
        """True when ``run_id`` began a preflight gate that never passed (Story 35.4-005).

        It died mid-suite (``running``) or came back red or timed out (``failed``):
        either way nothing was dispatched, so a resume re-runs the gate before any
        story. ``failed`` counts as much as ``running`` because that FAILED run
        keeps its stories TODO, and ``sdlc resume --run`` (the "failed with
        resumable stories" hint) and a fleet reclaim both resume it. A run that
        never began one (``--skip-preflight``, or from before preflight was a
        phase) owes none.
        """
        state = self.preflight_state(run_id)
        return state is not None and state["state"] != "passed"

    def events_by_source(self, run_id: str, source: str) -> list[str]:
        """Every event message for ``run_id`` from ``source``, earliest first.

        Insertion-ordered by the events table's autoincrement id, so the caller
        can rely on "the first one wins" for a write-once record — which is how
        Issue #547 recovers the plan a fix run actually proceeded on rather than
        any later duplicate.
        """
        if not self.db_path.exists():
            return []
        with self._connect_ro() as conn:
            rows = conn.execute(
                "SELECT message FROM events WHERE run_id = ? AND source = ? "
                "ORDER BY id",
                (run_id, source),
            ).fetchall()
        return [r["message"] for r in rows]

    def stage_breakdown(self, run_id: str) -> dict[str, list[dict]]:
        """All stage attempts for ``run_id``, grouped by story id (chronological).

        Each entry is ``{name, attempt, status, started_at, finished_at,
        failure_category, output_path, session_id, input_tokens, output_tokens,
        cache_read_tokens, cache_creation_tokens, cost_usd, tokens, model}``
        where ``tokens`` is the summed token count (None when no usage was
        recorded) and ``model`` (Story 27.2-002 AC4) is the resolved model the
        stage ran on (None when routing was off / un-recorded).
        Powers the dashboard's per-stage view and its token tooltips.
        """
        if not self.db_path.exists():
            return {}
        with self._connect_ro() as conn:
            # Tolerate a ledger created before token columns existed (read-only
            # viewers never migrate): select usage columns only when present.
            cols = {r[1] for r in conn.execute("PRAGMA table_info(stages)").fetchall()}
            usage_sel = (
                ", session_id, input_tokens, output_tokens, cache_read_tokens, "
                "cache_creation_tokens, cost_usd"
                if "input_tokens" in cols else ""
            )
            # Story 20.2-002: surface the per-stage harness when present; a
            # pre-migration ledger and old NULL rows read as the default claude.
            harness_sel = (
                f", COALESCE(harness, '{DEFAULT_HARNESS}') AS harness"
                if "harness" in cols else f", '{DEFAULT_HARNESS}' AS harness"
            )
            # Story 27.2-002 AC4: surface the resolved per-stage model so the
            # tier a stage ran on is auditable; pre-migration rows read as NULL
            # (routing off), matching stage_start's un-recorded default.
            model_sel = ", model" if "model" in cols else ", NULL AS model"
            rows = conn.execute(
                "SELECT story_id, stage_name AS name, attempt, status, started_at, "
                "finished_at, failure_category, output_path"
                + usage_sel + harness_sel + model_sel +
                " FROM stages WHERE run_id = ? ORDER BY story_id, started_at, rowid",
                (run_id,),
            ).fetchall()
        out: dict[str, list[dict]] = {}
        for r in rows:
            d = dict(r)
            d["tokens"] = _sum_tokens(d)
            d["cost_usd"] = _priced_cost(d)
            out.setdefault(d.pop("story_id"), []).append(d)
        return out

    def stage_attempt_count(self, run_id: str, stage_name: str) -> int:
        """How many attempts of ``stage_name`` ``run_id`` has recorded.

        The counting counterpart to :meth:`stage_breakdown`, for callers that
        want the number and not the rows. The queue's budget breaker
        (``sdlc.scheduler.ledger_fix_rounds``) asks this of every in-flight job
        on every 2s poll, and paying for a full breakdown — every attempt of
        every story, materialised into dicts with summed token counts — to keep
        one stage's rows is a scan per poll for a number ``COUNT(*)`` returns.

        Read-only and read-never-creates: an absent ledger counts zero, matching
        :meth:`stage_breakdown`'s empty answer rather than raising.
        """
        if not self.db_path.exists():
            return 0
        with self._connect_ro() as conn:
            row = conn.execute(
                "SELECT COUNT(*) AS n FROM stages WHERE run_id = ? AND stage_name = ?",
                (run_id, stage_name),
            ).fetchone()
        return int(row["n"]) if row else 0

    def in_progress_stages(self, run_id: str) -> list[tuple[str, str]]:
        """``(story_id, stage_name)`` of every stage attempt still ``IN_PROGRESS``.

        What a stopped controller was in the middle of (Story 35.5-002): those
        rows stay as crashed attempts for `sdlc resume` to re-enter, and the stop
        names each one in the ledger. Read-only; an absent ledger has none.
        """
        if not self.db_path.exists():
            return []
        with self._connect_ro() as conn:
            rows = conn.execute(
                "SELECT story_id, stage_name FROM stages "
                "WHERE run_id = ? AND status = 'IN_PROGRESS' ORDER BY started_at, rowid",
                (run_id,),
            ).fetchall()
        return [(r["story_id"], r["stage_name"]) for r in rows]

    def stage_usage_rows(self, run_id: str) -> list[dict]:
        """Every stage attempt of ``run_id`` with its recorded usage (28.1-001).

        The flat, reconciliation-facing counterpart to :meth:`stage_breakdown`:
        one dict per attempt keyed by the ledger's own primary key
        (``run_id, story_id, stage_name, attempt``) plus ``status``,
        ``output_path``, the four token columns, ``cost_usd``, ``usage_source``
        and ``model`` (the attempt's recorded model attribution, Story 28.1-002).
        Read-only and tolerant of a pre-migration ledger — a DB without the usage
        columns reports them as None rather than raising "no such column", so a
        read-side viewer never has to migrate first.
        """
        if not self.db_path.exists():
            return []
        usage_cols = (
            "session_id", "input_tokens", "output_tokens", "cache_read_tokens",
            "cache_creation_tokens", "cost_usd", "usage_source", "model",
        )
        with self._connect_ro() as conn:
            present = {r[1] for r in conn.execute("PRAGMA table_info(stages)").fetchall()}
            selects = ", ".join(
                col if col in present else f"NULL AS {col}" for col in usage_cols
            )
            rows = conn.execute(
                "SELECT run_id, story_id, stage_name, attempt, status, output_path, "
                + selects
                + " FROM stages WHERE run_id = ? "
                "ORDER BY story_id, started_at, rowid",
                (run_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def change_token(self) -> str:
        """An opaque token that changes whenever a dashboard-visible field does.

        Used by the live SSE transport (Story 11.2-003) to decide when to push a
        delta. ``MAX(events.id)`` alone is not enough: the dashboard also renders
        per-stage status/usage and per-story status/PR, and those are written by
        in-place ``UPDATE``\\ s (``stage_finish``, ``stage_set_usage``,
        ``set_story_status``, ``set_story_pr``) that emit no event row — and the
        ledger runs in WAL mode, so the file's mtime is no proxy either. So we
        digest every mutable field the dashboard shows across ``runs``/
        ``stories``/``stages`` plus the event high-water mark. Returns ``"0"``
        for a missing/unreadable ledger. The row counts here are small (tens of
        rows per run), so this stays cheap enough to poll sub-second.
        """
        if not self.db_path.exists():
            return "0"
        try:
            with self._connect_ro() as conn:
                ev = conn.execute("SELECT COALESCE(MAX(id), 0) FROM events").fetchone()[0]
                runs = conn.execute(
                    "SELECT id, status, total_stories, completed, failed, "
                    "started_at, finished_at FROM runs ORDER BY id"
                ).fetchall()
                stories = conn.execute(
                    "SELECT run_id, story_id, status, pr_number, current_stage "
                    "FROM stories ORDER BY run_id, story_id"
                ).fetchall()
                stages = conn.execute(
                    "SELECT run_id, story_id, stage_name, attempt, status, "
                    "failure_category, output_path, session_id, input_tokens, "
                    "output_tokens, cache_read_tokens, cache_creation_tokens, "
                    "cost_usd, started_at, finished_at FROM stages "
                    "ORDER BY run_id, story_id, stage_name, attempt"
                ).fetchall()
        except sqlite3.Error:
            return "0"
        # Rows come back as ``sqlite3.Row`` (set on the read-only connection),
        # whose ``repr`` embeds the object's memory address and so differs every
        # call — digest the plain tuple values instead, which depend only on the
        # data, so an unchanged ledger yields a stable token.
        payload = (ev, [tuple(r) for r in runs], [tuple(r) for r in stories],
                   [tuple(r) for r in stages])
        digest = hashlib.blake2b(digest_size=16)
        digest.update(repr(payload).encode("utf-8"))
        return digest.hexdigest()

    def list_runs(self, limit: int = 50) -> list[dict]:
        """The most recent ``limit`` runs (newest first) for the runs browser.

        Each entry is ``{id, scope, mode, status, started_at, finished_at,
        duration_seconds, total, done, failed, total_tokens, total_cost_usd,
        phase}`` — ``phase`` as :func:`_run_phase` derives it (Story 35.4-005).
        ``duration_seconds`` is the run's total span (elapsed-so-far while
        in-progress), or None when the start is missing (renders "—"). The
        ``total/done/failed`` tallies are computed live from the per-story rows
        (a single grouped query), so an in-progress run shows accurate counts —
        the run row's stored ``completed/failed`` are 0 until close-out.
        ``total_tokens``/``total_cost_usd`` are None for runs with no recorded
        usage (those predating token capture). Capped at ``limit``.
        """
        if not self.db_path.exists():
            return []
        with self._connect_ro() as conn:
            runs = conn.execute(
                "SELECT id, scope, mode, status, started_at, finished_at, "
                "total_stories FROM runs ORDER BY started_at DESC, rowid DESC "
                "LIMIT ?",
                (limit,),
            ).fetchall()
            grouped = conn.execute(
                "SELECT run_id, status, COUNT(*) AS n FROM stories GROUP BY run_id, status"
            ).fetchall()
            # Token columns are absent on a ledger created before this feature;
            # skip the rollup so a read-only viewer never hits "no such column".
            stage_cols = {r[1] for r in conn.execute("PRAGMA table_info(stages)").fetchall()}
            model_sel = "model" if "model" in stage_cols else "NULL AS model"
            usage_rows = (
                conn.execute(
                    "SELECT run_id, input_tokens, output_tokens, cache_read_tokens, "
                    f"cache_creation_tokens, cost_usd, {model_sel} FROM stages"
                ).fetchall()
                if "input_tokens" in stage_cols else []
            )
            # Story 35.4-005: every live run's preflight events in one query on
            # this connection, not a connection per run on a list polled every tick.
            live_ids = [r["id"] for r in runs if r["status"] == "IN_PROGRESS"]
            placeholders = ",".join("?" for _ in live_ids)
            preflight_rows = (
                conn.execute(
                    "SELECT run_id, ts, message FROM events WHERE source = 'preflight' "
                    f"AND run_id IN ({placeholders}) ORDER BY id",
                    live_ids,
                ).fetchall()
                if live_ids else []
            )

        preflight_events: dict[str, list] = {}
        for row in preflight_rows:
            preflight_events.setdefault(row["run_id"], []).append(row)
        counts: dict[str, dict[str, int]] = {}
        for g in grouped:
            counts.setdefault(g["run_id"], {})[g["status"]] = g["n"]
        # Story 34.2-001: each attempt list-priced (:func:`_priced_cost`) so the
        # runs-list total matches the run header; None stays "no usage recorded".
        usage_by_run: dict[str, dict] = {}
        for row in usage_rows:
            d = dict(row)
            acc = usage_by_run.setdefault(d["run_id"], {"tok": None, "cost": None})
            tok, cost = _sum_tokens(d), _priced_cost(d)
            if tok is not None:
                acc["tok"] = (acc["tok"] or 0) + tok
            if cost is not None:
                acc["cost"] = (acc["cost"] or 0.0) + cost

        out: list[dict] = []
        for r in runs:
            by_status = counts.get(r["id"], {})
            total = r["total_stories"] or sum(by_status.values())
            u = usage_by_run.get(r["id"])
            out.append(
                {
                    "id": r["id"],
                    "scope": r["scope"],
                    "mode": r["mode"],
                    "status": r["status"],
                    "started_at": r["started_at"],
                    "finished_at": r["finished_at"],
                    "duration_seconds": _duration_seconds(
                        r["started_at"], r["finished_at"]
                    ),
                    "total": total,
                    "done": by_status.get("DONE", 0),
                    "failed": by_status.get("FAILED", 0),
                    "total_tokens": u["tok"] if u else None,
                    "total_cost_usd": u["cost"] if u else None,
                    # Story 35.4-005: only a live run has a phase. Its status, story
                    # statuses and preflight events are all already in hand — no
                    # per-run ledger re-read on a list the page polls every tick.
                    "phase": (
                        _run_phase(
                            r["status"], _fold_preflight(preflight_events.get(r["id"], [])),
                            list(by_status),
                        )
                        if r["status"] == "IN_PROGRESS" else None
                    ),
                }
            )
        return out


# ---------------------------------------------------------------------------
# Progress snapshot — shared by `status --json` and the dashboard
# ---------------------------------------------------------------------------

_EMPTY_COUNTS = {
    "total": 0, "done": 0, "failed": 0, "blocked": 0,
    "in_progress": 0, "skipped": 0, "todo": 0, "needs_attention": 0,
    "awaiting_approval": 0,
}

# The four per-stage token components recorded from the agent usage envelope.
_TOKEN_FIELDS = (
    "input_tokens", "output_tokens", "cache_read_tokens", "cache_creation_tokens",
)


# --- durations (Story 11.2-005) --------------------------------------------
# Durations are derived from the ledger timestamps already persisted (no new
# schema). The dashboard renders these with a shared human-readable formatter;
# in-progress spans use a "now" anchor so the value reads as elapsed-so-far.


def _parse_ts(value) -> datetime | None:
    """Parse a ledger timestamp into an aware UTC datetime, or None.

    Tolerates the SQLite ``CURRENT_TIMESTAMP`` shape (``"YYYY-MM-DD HH:MM:SS"``,
    space-separated) and ISO-8601 (``"…T…"``); both are UTC. A naive value is
    assumed UTC. Returns None for null/empty/garbage so callers degrade to "—".
    """
    if not value:
        return None
    try:
        dt = datetime.fromisoformat(str(value))
    except (ValueError, TypeError):
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt


def _duration_seconds(
    started_at, finished_at, now: datetime | None = None, stall_seconds: int | None = None,
) -> int | None:
    """Whole-second span from ``started_at`` to ``finished_at`` (or ``now``).

    Returns None when the start is missing/unparseable (renders "—"), uses
    ``now`` (default: current UTC time) as the end for an in-progress span
    (``finished_at`` null), and degrades a negative span (clock skew / bad
    data) to None so the dashboard never shows a negative duration.

    Story 31.2-001: ``stall_seconds`` (quota-backoff time already recorded as
    its own ledger dimension — see :meth:`Ledger.stall_log`) is subtracted so
    the returned figure is agent time, not agent-time-plus-rate-limit-wait.
    Clamped at 0 rather than degrading to None: a span mostly spent stalled is
    still a real (near-zero) duration, not clock skew. ``None``/``0`` is a
    no-op, so a legacy ledger with no stall rows degrades to raw wall-clock.
    """
    start = _parse_ts(started_at)
    if start is None:
        return None
    end = _parse_ts(finished_at) if finished_at else (now or datetime.now(timezone.utc))
    if end is None:
        return None
    secs = (end - start).total_seconds()
    if secs < 0:
        return None
    if stall_seconds:
        secs = max(0.0, secs - stall_seconds)
    return int(secs)


def _story_duration_seconds(
    stage_attempts: list[dict], now: datetime | None = None, stall_seconds: int | None = None,
) -> int | None:
    """Wall-clock span of a story: earliest stage start → latest stage finish.

    The span (not the sum of stage durations) reflects real elapsed time
    including gaps between stages. An in-flight story (any started stage with no
    ``finished_at``) shows elapsed-so-far against ``now``. Returns None when no
    stage has started yet (renders "—").

    Story 31.2-001: ``stall_seconds`` — this story's share of rate-limit wait
    time — is subtracted for the same reason as :func:`_duration_seconds`
    (agent time, not agent-time-plus-quota-backoff), clamped at 0.
    """
    starts = [_parse_ts(a.get("started_at")) for a in stage_attempts]
    starts = [s for s in starts if s is not None]
    if not starts:
        return None
    earliest = min(starts)
    in_flight = any(a.get("started_at") and not a.get("finished_at") for a in stage_attempts)
    if in_flight:
        end = now or datetime.now(timezone.utc)
    else:
        ends = [_parse_ts(a.get("finished_at")) for a in stage_attempts]
        ends = [e for e in ends if e is not None]
        if not ends:
            return None
        end = max(ends)
    secs = (end - earliest).total_seconds()
    if secs < 0:
        return None
    if stall_seconds:
        secs = max(0.0, secs - stall_seconds)
    return int(secs)


def _sum_tokens(row: dict) -> int | None:
    """Total tokens across the four usage components, or None when none recorded.

    None (not 0) signals "no usage data" so the dashboard renders "—" rather
    than a misleading zero for runs/stages that predate token capture.
    """
    values = [row.get(k) for k in _TOKEN_FIELDS]
    if all(v is None for v in values):
        return None
    return sum(v or 0 for v in values)


def _priced_cost(row: Mapping) -> float | None:
    """The notional ``$`` every surface shows for one stage attempt (Story 34.2-001).

    An attempt with token counts is priced from the list-price table for the
    model it ran on (:func:`usage_cost`, each token class at its own rate), so
    the ``$`` rendered beside ``PRICE_TABLE_VINTAGE`` really came from that
    table. A cost-only attempt (no token counts) keeps its reported
    ``cost_usd``. The ledger column itself stays harness-reported — it is what
    ``usage-reconcile`` checks against the session logs. The run header, runs
    list, per-story cell, per-stage tooltip and budget accrual all read through
    here so one run never shows two different totals.
    """
    if all(row.get(k) is None for k in _TOKEN_FIELDS):
        return row.get("cost_usd")
    return usage_cost(
        row.get("model"),
        input_tokens=row.get("input_tokens") or 0,
        output_tokens=row.get("output_tokens") or 0,
        cache_read_tokens=row.get("cache_read_tokens") or 0,
        cache_creation_tokens=row.get("cache_creation_tokens") or 0,
    )


def _aggregate_run_usage(breakdown: dict[str, list[dict]]) -> dict | None:
    """Sum token/cost usage across every stage attempt of a run.

    Returns ``{input, output, cache_read, cache_creation, total_tokens,
    cost_usd}`` or None when no stage recorded any usage (a pre-capture run).

    Story 34.2-001: each attempt's ``cost_usd`` is already list-priced by
    :meth:`Ledger.stage_breakdown` (:func:`_priced_cost`).
    """
    totals = {"input": 0, "output": 0, "cache_read": 0, "cache_creation": 0}
    key_map = {
        "input": "input_tokens", "output": "output_tokens",
        "cache_read": "cache_read_tokens", "cache_creation": "cache_creation_tokens",
    }
    cost = 0.0
    seen = False
    for attempts in breakdown.values():
        for a in attempts:
            for out_key, in_key in key_map.items():
                v = a.get(in_key)
                if v is not None:
                    totals[out_key] += v
                    seen = True
            c = a.get("cost_usd")
            if c is not None:
                cost += c
                seen = True
    if not seen:
        return None
    return {**totals, "total_tokens": sum(totals.values()), "cost_usd": cost}


def _effective_worker_limit(mode: str | None, config: dict) -> int:
    """The worker cap a persisted run actually dispatched through (Story 17.3-001).

    A ``serial`` run is one worker by definition. A ``parallel`` run honours the
    persisted ``concurrency`` config, floored at 1; when that figure is missing
    (an older ledger) it falls back to the build default so the snapshot still
    reports a sensible cap rather than zero. Mirrors :func:`effective_concurrency`
    on the read side, where only the persisted run row and config are available.
    """
    if mode == "serial":
        return 1
    raw = config.get("concurrency")
    if isinstance(raw, (int, float, str)):
        try:
            return max(1, int(raw))
        except (TypeError, ValueError):
            pass
    return max(1, BuildOptions.concurrency)


def status_snapshot(ledger: Ledger, run_id: str | None = None) -> dict:
    """A read-only progress snapshot of ``run_id`` (default: the latest run).

    Returns the stable shape consumed by both ``sdlc status --json`` and
    the local dashboard: ``{db, run|None, counts, stories, events}``. Counts are
    derived from the per-story rows (not the run row's end-of-run tallies, which
    are 0 mid-run). When there is no run, ``run`` is None and counts are zero.
    """
    rid = run_id or ledger.latest_run_id()
    payload: dict = {
        "db": str(ledger.db_path),
        "run": None,
        "counts": dict(_EMPTY_COUNTS),
        "stories": [],
        "events": [],
    }
    if rid is None:
        return payload

    run_row = ledger.run_row(rid)
    if run_row is None:
        # An explicit run id that doesn't exist → report "no run", not a hollow one.
        return payload

    stories = ledger.story_rows(rid)
    events = ledger.recent_events(rid, limit=10)
    config = ledger.run_config(rid)
    breakdown = ledger.stage_breakdown(rid)
    # Issue #565: a fix run's ledger stage rows include ``investigation`` ahead of
    # the standard build pipeline, but that name is not in ``_STAGES`` so it was
    # silently dropped from every story's rendered pipeline. Union it in — in its
    # canonical (pre-build) position, and only when actually recorded — so a build
    # run's snapshot is unaffected and any future non-``_STAGES`` stage surfaces
    # the same way without another hardcoded branch.
    recorded_stage_names = {a["name"] for attempts in breakdown.values() for a in attempts}
    stage_names = tuple(
        name for name in _CANONICAL_STAGE_ORDER
        if name in _STAGES or name in recorded_stage_names
    )
    activity = ledger.latest_progress(rid)
    park_notes = ledger.story_park_notes(rid)
    # Story 27.3-004: rate-limit stall time is its own dimension, kept apart
    # from stage durations so quota backoff never masquerades as agent runtime.
    stalls = ledger.run_stall_totals(rid)
    # One "now" anchor so the run's elapsed and every in-flight story's
    # elapsed-so-far are measured against the same instant in this snapshot.
    now = datetime.now(timezone.utc)

    def _count(value: str) -> int:
        return sum(1 for s in stories if s.get("status") == value)

    # Attach the per-stage pipeline to each story: the latest attempt of each
    # pipeline stage (build → coverage → review → merge), PENDING when not yet
    # started, SKIPPED for coverage when this run skipped the coverage gate.
    # Also fold in per-story token/cost totals across all of the story's attempts.
    skip_coverage = bool(config.get("skip_coverage"))
    for s in stories:
        attempts = breakdown.get(s["story_id"], [])
        latest: dict[str, dict] = {}
        for a in attempts:  # chronological, so the last write wins per stage
            latest[a["name"]] = a
        pipeline = []
        # A story skipped wholesale (already Done in a prior run) writes no stage
        # rows, so its cells would otherwise render PENDING; surface them SKIPPED.
        story_skipped = s.get("status") == "SKIPPED"
        for name in stage_names:
            row = latest.get(name)
            if row is not None:
                pipeline.append(row)
            elif name == "coverage" and skip_coverage:
                pipeline.append({"name": name, "status": "SKIPPED"})
            elif story_skipped:
                pipeline.append({"name": name, "status": "SKIPPED"})
            else:
                pipeline.append({"name": name, "status": "PENDING"})
        s["stages"] = pipeline
        # Story 27.2-002 AC4: the model used is visible per story — the distinct
        # models across the story's attempts, in first-use order. Since Story
        # 28.1-002 these are the served ids the agents reported, so the list is
        # populated whether or not routing was on; empty only when no attempt
        # recorded a model.
        models: list[str] = []
        for a in attempts:
            m = a.get("model")
            if m and m not in models:
                models.append(m)
        s["models"] = models
        s["bugfix_attempts"] = sum(1 for a in attempts if a["name"] == "bugfix")
        story_tok = [a.get("tokens") for a in attempts]
        s["tokens"] = (
            sum(t or 0 for t in story_tok) if any(t is not None for t in story_tok) else None
        )
        story_cost = [a.get("cost_usd") for a in attempts]
        s["cost_usd"] = (
            sum(c or 0 for c in story_cost) if any(c is not None for c in story_cost) else None
        )
        # Current sub-stage activity (Story 11.1-002): the latest progress event
        # for the story, or None for runs with no streamed progress (captured
        # fallback / older runs) so consumers degrade to the stage name.
        s["activity"] = activity.get(s["story_id"])
        # Story 35.5-001: a story parked on a pushed recovery fix reads "fix
        # pushed · awaiting CI" — only while it is still parked, so a later
        # resume that lands it never shows a stale note.
        s["status_detail"] = (
            park_notes.get(s["story_id"]) if s.get("status") == "NEEDS_ATTENTION" else None
        )
        # Rate-limit stall time for the story (Story 27.3-004), shown apart
        # from the duration; None (not 0) when the story never stalled.
        story_stall = stalls["by_story"].get(s["story_id"])
        s["stall_seconds"] = story_stall
        # Per-story agent-time duration (Story 11.2-005; stall-adjusted since
        # 31.2-001): earliest stage start → latest stage finish, minus this
        # story's stall time, elapsed-so-far while in flight. From the same
        # attempts above, before PENDING/SKIPPED placeholders were appended.
        s["duration_seconds"] = _story_duration_seconds(
            attempts, now=now, stall_seconds=story_stall
        )

    # Run-level usage rollup across every stage attempt of every story.
    run_usage = _aggregate_run_usage(breakdown)

    # Story 17.3-001: surface the run's real concurrency so tooling reflects
    # that several stories run at once, not just one. ``limit`` is the worker
    # cap the executor uses (1 for a serial run); ``active`` is how many of
    # those workers are busy right now. Consumers (e.g. the Epic-11 dashboard)
    # render "active of limit workers busy" — this side produces only the truth.
    concurrency = {
        "limit": _effective_worker_limit(run_row.get("mode"), config),
        "active": _count("IN_PROGRESS"),
    }

    preflight = ledger.preflight_state(rid, now=now)
    payload["run"] = {
        "id": rid,
        "scope": run_row.get("scope"),
        "mode": run_row.get("mode"),
        "status": run_row.get("status"),
        # Story 35.4-005: where the live run is (`preflight` | `stories` |
        # `closing`; None unless IN_PROGRESS) and how its preflight gate stands
        # (`running` | `passed` | `failed` + command/duration/reason; None when
        # it never ran one), both from the one read of its preflight events.
        "phase": _run_phase(
            run_row.get("status"), preflight, [s.get("status") for s in stories]
        ),
        "preflight": preflight,
        "started_at": run_row.get("started_at"),
        "finished_at": run_row.get("finished_at"),
        "duration_seconds": _duration_seconds(
            run_row.get("started_at"), run_row.get("finished_at"), now=now,
            stall_seconds=stalls["total_s"],
        ),
        "config": config,
        # Story 28.4-001: the fully-resolved routing config that *governed* this
        # run — profile plus the effective per-stage map and escalation
        # thresholds after every override — read from the frozen run-row
        # snapshot. `{}` for a run created before the freeze existed (it routed
        # off). The per-stage model each attempt actually ran on is on the stage
        # rows (Story 28.1-002), surfaced above as each story's `models`.
        "routing": ledger.run_routing(rid),
        "concurrency": concurrency,
        "usage": run_usage,
        # Story 34.2-001: the price table every `$` in `usage` was read against.
        "price_vintage": PRICE_TABLE_VINTAGE,
        "stall_seconds": stalls["total_s"],
        # Issue #565: the ordered stage columns this run's snapshot actually
        # populated (see ``stage_names`` above), so the dashboard renders its
        # header/colspan from the data instead of a hardcoded 4-column string.
        "stage_columns": list(stage_names),
    }
    payload["counts"] = {
        "total": run_row.get("total_stories") or len(stories),
        "done": _count("DONE"),
        "failed": _count("FAILED"),
        "blocked": _count("BLOCKED"),
        "in_progress": _count("IN_PROGRESS"),
        "skipped": _count("SKIPPED"),
        "todo": _count("TODO"),
        "needs_attention": _count("NEEDS_ATTENTION"),
        "awaiting_approval": _count("AWAITING_APPROVAL"),
    }
    payload["stories"] = stories
    payload["events"] = events
    return payload


# ---------------------------------------------------------------------------
# Dispatcher protocol + result
# ---------------------------------------------------------------------------

class Dispatcher(Protocol):
    """Callable seam the state machine uses to invoke an agent.

    The production implementation is :func:`sdlc.dispatch.dispatch_agent`; tests
    pass a fake that returns canned schema-valid responses. Keeping this a plain
    callable means the state machine never imports subprocess directly.
    """

    def __call__(
        self, agent_type: str, prompt: str, *, story: Story | None = ..., **kwargs
    ) -> AgentResult: ...


def _resolve_dispatch(
    dispatcher: "Dispatcher | None",
    opts: BuildOptions,
    default: Callable[..., AgentResult] = dispatch_agent,
):
    """The dispatch seam for a run, with the thinking-token cap bound (14.2-002).

    Tests inject a fake ``dispatcher`` and own its signature, so the cap is bound
    only onto the real default seam (``dispatcher is None``) — an injected fake is
    returned untouched. With no cap configured the real seam is returned
    unchanged, so the no-cap path is byte-for-byte today's. The cap is a per-run
    constant, so binding it here once reaches every stage's dispatch
    (build/coverage/review/merge/bugfix/reask) without threading it through each
    call site.

    ``default`` is the real dispatcher to fall back to; each caller passes its
    *own* module-level ``dispatch_agent`` so a test that monkeypatches that
    module's symbol (e.g. ``sdlc.resume.dispatch_agent``) still routes through its
    fake.
    """
    dispatch = dispatcher or default
    if dispatcher is None and opts.thinking_cap:
        dispatch = functools.partial(dispatch, thinking_cap=opts.thinking_cap)
    # Story 13.4-002: bind the container-sandbox flag onto the real seam; dispatch
    # then contains the writer stages (build/coverage/bugfix — issue #614) in the
    # no-egress container. Only the real default seam is wrapped (an injected fake
    # owns its own signature); off → the seam is returned unchanged (host path).
    if dispatcher is None and opts.sandbox:
        dispatch = functools.partial(dispatch, sandbox=True)
    return dispatch


@dataclass
class BuildResult:
    """The terminal outcome of a build run."""

    completed: int = 0
    failed: int = 0
    skipped: int = 0
    blocked: int = 0
    needs_attention: int = 0
    # Story 12.3-003: stories parked waiting on FX's high-risk merge approval —
    # a non-FAILED, non-DONE bucket distinct from NEEDS_ATTENTION.
    awaiting_approval: int = 0
    planned: int = 0
    dry_run: bool = False
    preflight_failed: bool = False
    # Story 12.1-002: set when a real run was short-circuited by the recursion
    # guard (the SDLC_IN_TEST sentinel was set), so the caller can report it and
    # exit cleanly instead of launching preflight/orchestration.
    skipped_in_test: bool = False
    run_id: str | None = None
    story_status: dict[str, str] = field(default_factory=dict)
    # Story 14.1-001: set when the per-run token budget gate halted dispatch.
    # ``budget_policy`` is the honoured policy (``pause``/``abort``);
    # ``accrued_tokens``/``notional_cost_usd`` are the accrual at the stop (the
    # dollar figure is notional API-equivalent, never real subscription spend).
    budget_stopped: bool = False
    budget_policy: str = ""
    accrued_tokens: int = 0
    notional_cost_usd: float = 0.0
    # Story 14.1-003: set when the run was durably parked because the Max plan's
    # rate-limit / quota window reset is beyond the in-process auto-wait cap. The
    # run is left RATE_LIMITED (resumable, not terminal); ``rate_limit_reset_at``
    # is the approximate epoch the window reopens and ``rate_limit_waited_s`` is
    # the total time auto-waited in-process before parking (0 if it parked
    # immediately). ``rate_limited`` stays False on the auto-wait-and-resume path.
    rate_limited: bool = False
    rate_limit_reset_at: float | None = None
    rate_limit_waited_s: int = 0
    # Story 14.1-002: set when the interactive pre-dispatch cost gate paused the
    # run (an estimate crossed ``--cost-threshold`` and ``--auto`` was off). The
    # run is left IN_PROGRESS (resumable, not terminal); raise ``--cost-threshold``
    # on ``sdlc resume`` to continue the gated stage.
    cost_gated: bool = False
    # Issue #527: stories a prior run parked (FAILED / NEEDS_ATTENTION) on an
    # open change request. A plain rebuild would collide with that branch/CR (and
    # any manual fix on it), so the run refuses to start and names the resume
    # path instead. Each entry is ``{story_id, run_id, status, pr_number}``.
    resume_required: list[dict] = field(default_factory=list)
    # Issue #590: tracked paths with uncommitted changes that made the run refuse
    # to start on the shared checkout. Non-empty means nothing was dispatched and
    # no run row exists — the user's work is still exactly where they left it.
    dirty_tree: list[str] = field(default_factory=list)
    # Issue #654: ``(role, harness)`` pairs — host-auth roles routed to a harness
    # that renders no deny baseline — that made the run refuse to start.
    # Non-empty means nothing was dispatched and no run row exists.
    undenied_host_auth: list[tuple[str, str]] = field(default_factory=list)
    # Story 30.1-001 AC3: the one-line reason a malformed `.sdlc-forge.yaml` made
    # the run refuse to start. Non-empty means nothing was dispatched and no run
    # row exists — the declaration is a preflight fact, never a mid-pipeline one.
    forge_error: str = ""


# ---------------------------------------------------------------------------
# Preflight
# ---------------------------------------------------------------------------

def detect_test_command(root: Path) -> list[str] | None:
    """Detect the project's preflight command, preferring its real quality gate.

    Order: the project's own gate first — ``scripts/quality-gate.sh`` or a
    ``gate`` Makefile target — because that is what the repo actually runs in CI
    and pre-push (e.g. ROSETTA's gate runs ``pytest -n 4``). Only if no gate
    exists do we fall back to a generic suite: ``package.json`` (npm test) →
    ``pyproject.toml`` (``uv run pytest``, with ``-n auto`` when pytest-xdist is
    present so it isn't a slow serial run) → ``Makefile`` (make test) → bats.
    Returns ``None`` when nothing is found.
    """
    gate = root / "scripts" / "quality-gate.sh"
    if gate.is_file():
        return ["bash", str(gate)]
    makefile = root / "Makefile"
    makefile_text = makefile.read_text(encoding="utf-8") if makefile.is_file() else ""
    if "gate:" in makefile_text:
        return ["make", "gate"]

    if (root / "package.json").is_file():
        return ["npm", "test"]
    if (root / "pyproject.toml").is_file():
        cmd = ["uv", "run", "pytest"]
        if _has_pytest_xdist(root):
            cmd += ["-n", "auto"]
        if _has_pytest_timeout(root):
            # Bound each test so a hanging agent-added test fails fast with a
            # clear pytest-timeout message rather than stalling until preflight's
            # whole-suite timeout (Story 12.1-002). thread method works without
            # signals so it is safe under xdist workers.
            cmd += [f"--timeout={PER_TEST_TIMEOUT}", "--timeout-method=thread"]
        return cmd
    if "test:" in makefile_text:
        return ["make", "test"]
    if (root / "test").is_dir():
        return ["bats", "test/"]
    return None


def _has_pytest_xdist(root: Path) -> bool:
    """True when pytest-xdist appears in the project's deps/lock (enables -n auto)."""
    for name in ("pyproject.toml", "uv.lock", "requirements.txt"):
        path = root / name
        if path.is_file() and "pytest-xdist" in path.read_text(encoding="utf-8"):
            return True
    return False


def _has_pytest_timeout(root: Path) -> bool:
    """True when pytest-timeout appears in the project's deps/lock (Story 12.1-002)."""
    for name in ("pyproject.toml", "uv.lock", "requirements.txt"):
        path = root / name
        if path.is_file() and "pytest-timeout" in path.read_text(encoding="utf-8"):
            return True
    return False


def default_preflight(
    root: Path | None = None,
    timeout: int = 1800,
    on_failure: Callable[[str], None] | None = None,
) -> bool:
    """Run the detected preflight command and return True when it is green.

    Streams the command's output (no capture) so the user sees progress instead
    of a silent hang, and bounds it with ``timeout`` seconds — on expiry it
    prints a clear message and fails (use ``--skip-preflight`` to bypass).
    ``run_build`` accepts a ``preflight`` callable so tests inject a stub.

    ``on_failure`` receives the ``PRE_FLIGHT_TIMEOUT`` / ``PRE_FLIGHT_RED`` line
    (Story 35.4-005) so the caller can record *why* in the run's ledger instead of
    only the ``bool`` — which cannot tell a cut-off suite from a failing one. A
    command that cannot start at all (not on this host's PATH, not executable) is
    a ``PRE_FLIGHT_RED`` too: the gate runs inside an open run now, so an escaping
    ``OSError`` would strand that run ``IN_PROGRESS`` in ``preflight`` for good.
    """
    root = root or Path.cwd()
    cmd = detect_test_command(root)
    if cmd is None:
        # No suite to run — treat as a pass rather than blocking the build.
        return True
    print(f"preflight: {' '.join(cmd)} (timeout {timeout}s)", file=sys.stderr)
    # Export the recursion-guard sentinel into the child only (a copy of the
    # parent env), so a project test that invokes the controller's `build`/
    # `dashboard` verbs short-circuits instead of recursing into orchestration
    # (Story 12.1-002). The parent process env is left untouched.
    env = {**os.environ, IN_TEST_ENV_VAR: "1"}
    try:
        completed = subprocess.run(cmd, cwd=root, timeout=timeout, env=env)
    except subprocess.TimeoutExpired:
        line = (
            f"PRE_FLIGHT_TIMEOUT: '{' '.join(cmd)}' exceeded {timeout}s — aborting. "
            "Raise --preflight-timeout=N or bypass with --skip-preflight."
        )
        print(line, file=sys.stderr)
        if on_failure is not None:
            on_failure(line)
        return False
    except OSError as exc:
        line = (
            f"PRE_FLIGHT_RED: '{' '.join(cmd)}' could not start ({exc}) — install "
            "it on this host, or bypass with --skip-preflight."
        )
        print(line, file=sys.stderr)
        if on_failure is not None:
            on_failure(line)
        return False
    if completed.returncode != 0:
        # Distinct from PRE_FLIGHT_TIMEOUT above (claude-code-config#688): the
        # caller only sees a bool, so it cannot tell a suite that failed from
        # one that was cut off mid-flight, and it used to report both as "test
        # suite is red on main". Each case now names itself here, where the
        # difference is actually known.
        line = (
            f"PRE_FLIGHT_RED: '{' '.join(cmd)}' exited {completed.returncode} — "
            "the suite is failing. Fix it, or bypass with --skip-preflight."
        )
        print(line, file=sys.stderr)
        if on_failure is not None:
            on_failure(line)
        return False
    return True


def preflight_command_text(root: Path | None = None) -> str:
    """The command :func:`default_preflight` will run, for the run's ``preflight started`` event."""
    cmd = detect_test_command(root or Path.cwd())
    return " ".join(cmd) if cmd else "preflight"


def open_preflight_phase(
    ledger: "Ledger", run_id: str, command: str, registry: "Registry | None" = None
) -> None:
    """Put ``run_id`` in its ``preflight`` phase: the ``started`` event + registry phase.

    :func:`run_preflight_phase` does this itself; ``run_build`` opens it earlier so
    the live tier-model probe, which is part of preflight, already reads as it.
    """
    ledger.event_log(run_id, "", "info", _PREFLIGHT_SOURCE, f"{_PREFLIGHT_STARTED}{command}")
    _registry_phase(registry, run_id, "preflight")


def run_preflight_phase(
    ledger: "Ledger",
    run_id: str,
    check: Callable[[], bool],
    failures: list[str],
    *,
    command: str,
    registry: "Registry | None" = None,
    repo: str | None = None,
    subject: str | None = None,
    render_view: Callable[[str], None] | None = None,
    opened: bool = False,
) -> str | None:
    """Run the preflight gate *as a phase of an existing run* (Story 35.4-005).

    The run row already exists, so a two-minute suite is something a dashboard can
    watch and a red one leaves a record. Emits ``preflight started`` (unless the
    caller already did, ``opened``), then either ``passed`` or — on a red or
    timed-out gate — the ``PRE_FLIGHT_*`` reason as an ``error`` event, stamps the
    run ``FAILED``, finishes its registry and fleet records and tells Telegram, and
    returns that reason. ``None`` means the gate passed and the run carries on,
    same id and counts.

    ``failures`` is the collector :func:`default_preflight` reports its reason
    into; an injected ``check`` that merely returns False gets a generic one.
    """
    if not opened:
        open_preflight_phase(ledger, run_id, command, registry)
    failures.clear()
    # An interrupt or crash in `check` leaves the `started` event open, which is
    # exactly what tells a resume to re-run the gate (nothing was dispatched).
    if check():
        ledger.event_log(run_id, "", "info", _PREFLIGHT_SOURCE, _PREFLIGHT_PASSED)
        _registry_phase(registry, run_id, "stories")
        return None
    reason = failures[-1] if failures else (
        f"PRE_FLIGHT_RED: '{command}' failed — the suite is failing. "
        "Fix it, or bypass with --skip-preflight."
    )
    ledger.event_log(run_id, "", "error", _PREFLIGHT_SOURCE, reason)
    ledger.run_update_status(run_id, "FAILED")
    try:  # best-effort lifecycle notification; never fail a run
        notify(
            "run_finished", run=run_id, terminal="FAILED", repo=repo, subject=subject,
            reason=reason,
        )
    except Exception:
        pass
    if registry is not None:
        _registry_finish(registry, run_id, "FAILED", 0)
    if render_view is not None:
        try:
            render_view(run_id)
        except Exception:
            pass
    return reason


def close_superseded_runs(
    ledger: "Ledger", run_id: str, scope: str, registry: "Registry | None"
) -> list[str]:
    """Close ``ABORTED`` each dead ``scope`` run that never passed its gate (Story 35.4-005).

    A run opens before its gate, so one killed mid-suite (Ctrl-C on a slow suite)
    is left ``IN_PROGRESS`` with every story ``TODO``, and one whose gate came back
    red or timed out is closed ``FAILED`` with every story ``TODO``. ``run_id``, a
    fresh run of the same scope, takes either over: left open, the dead run is the
    newest ``IN_PROGRESS`` one once ``run_id`` finishes; left ``FAILED``, it is the
    run the "failed with resumable stories" hint of a bare ``sdlc resume`` names.
    Resuming either builds its whole scope again — stories ``run_id`` shipped
    included. Nothing was dispatched under it, so closing it loses nothing, and a
    red one keeps its ``PRE_FLIGHT_*`` reason. Only a run the registry proves dead
    is closed (a live one may be in its gate right now, or still on its way out of
    a red one), so with no registry none is. Returns the ids closed.
    """
    if registry is None:
        return []
    closed: list[str] = []
    for old in ledger.in_progress_or_failed_runs(scope):
        if old == run_id or not ledger.preflight_owed(old):
            continue
        if registry.find_live_owner(run_id=old) is not None:
            continue
        ledger.event_log(
            old, "", "warn", "controller",
            f"superseded by run {run_id[:8]}: its preflight gate never passed, "
            "nothing was dispatched — closed ABORTED",
        )
        ledger.run_update_status(old, "ABORTED")
        _registry_finish(registry, old, "ABORTED", 0)
        closed.append(old)
    return closed


def _routed_roles_by_harness(opts: "BuildOptions") -> dict[str, list[str]]:
    """Group ``opts.harness_map``'s roles by their routed, non-default harness.

    Issue #563: the default-slot preflight/degradation gate only ever saw the
    built-in ``claude`` harness, even when a role was routed elsewhere (e.g.
    ``--harness build=codex``), so a codex-routed stage's missing ``parallel`` /
    ``worktree_isolation`` capabilities never surfaced. This resolves each
    distinct routed harness name once — deduping roles that share a harness —
    so the caller can preflight/evaluate every harness that will actually
    dispatch work, not just the default slot.
    """
    from sdlc.role_routing import PIPELINE_ROLES

    roles_by_harness: dict[str, list[str]] = {}
    for role in PIPELINE_ROLES:
        name = opts.harness_map.get(role, DEFAULT_HARNESS)
        if name == DEFAULT_HARNESS:
            continue
        roles_by_harness.setdefault(name, []).append(role)
    return roles_by_harness


def _log_harness_preflight(
    ledger: "Ledger",
    run_id: str,
    requested_mode: str,
    opts: "BuildOptions",
    *,
    undenied: list[tuple[str, str]] | None = None,
) -> None:
    """Resolve and log every dispatch harness's capabilities (Story 20.5-001).

    Resolves the default-slot harness, decides the safe run mode for
    ``requested_mode``, and records each capability/probe/degradation line to
    stderr and the ledger event log. A degradation downgrades the event level to
    ``warn`` so a capability gap is never silent. Best-effort: a logging failure
    must never fail an otherwise-good build.

    Issue #426 (UX): the default-slot preflight always resolves the built-in
    ``claude`` harness — it never consulted ``opts.harness_map`` — so a fully
    per-role-routed Codex run still logged an unlabeled ``harness 'claude': ...``
    line, making a successful Codex run look like it used Claude. When
    ``opts.harness_map`` is set (``--harness role=harness,...``), this now emits
    a ``harness routing: build=... coverage=... review=... merge=... docs=...``
    line first showing the *effective* per-role map, and the default-slot lines
    below it are labeled ``(default slot)`` so they are never confused with the
    harness actually dispatching a stage's work.

    Issue #563 (gate gap): #426 only fixed the labeling — the capability check
    itself still only ever preflighted the default slot, so a role routed to a
    harness lacking ``parallel``/``worktree_isolation`` passed silently. This now
    also preflights every distinct harness named in ``opts.harness_map``,
    labeled by the role(s) routed to it (e.g. ``role=build``), so a routed
    harness's own capability gap is logged just as loudly as the default slot's.

    Issue #654 (bypass): ``undenied`` carries the host-auth routes the
    ``--allow-undenied`` opt-out let through (the guard in :func:`run_build`
    refuses otherwise, so reaching here means the operator asked for it). It is
    announced first — one stderr line and a ``warn`` ledger event naming the role
    and harness — and deliberately sits *outside* the best-effort ``try`` below,
    because an explicit security bypass must never be swallowed with the
    cosmetic preflight logging.
    """
    if undenied:
        from sdlc.role_routing import format_undenied_bypass

        bypass_line = format_undenied_bypass(undenied)
        print(bypass_line, file=sys.stderr)
        ledger.event_log(run_id, "", "warn", "harness", bypass_line)

    try:
        if opts.harness_map:
            from sdlc.role_routing import PIPELINE_ROLES, default_registry_path

            routing = " ".join(
                f"{role}={opts.harness_map.get(role, DEFAULT_HARNESS)}"
                for role in PIPELINE_ROLES
            )
            line = f"harness routing: {routing}"
            print(line, file=sys.stderr)
            ledger.event_log(run_id, "", "info", "harness", line)

            registry_path = default_registry_path()
            for name, roles in _routed_roles_by_harness(opts).items():
                routed_harness = resolve_harness(name, config_path=registry_path)
                routed_preflight = preflight_harness(
                    routed_harness, requested_mode=requested_mode
                )
                routed_level = "warn" if routed_preflight.degraded else "info"
                label = f"role={','.join(roles)}"
                for routed_line in routed_preflight.log_lines(label=label):
                    print(routed_line, file=sys.stderr)
                    ledger.event_log(run_id, "", routed_level, "harness", routed_line)

        harness = resolve_harness()
        preflight = preflight_harness(harness, requested_mode=requested_mode)
        level = "warn" if preflight.degraded else "info"
        for line in preflight.log_lines(label="default slot"):
            print(line, file=sys.stderr)
            ledger.event_log(run_id, "", level, "harness", line)
    except Exception:
        pass


def _probe_tier_models(ledger: "Ledger", run_id: str, opts: "BuildOptions") -> None:
    """Live-probe the tier model ids and warn on each fallback substitution (34.1-002).

    Skipped with ``--skip-preflight`` and whenever ``$SDLC_AGENT_CMD`` owns the
    command (it picks its own model). Best-effort: a probe failure must never
    fail an otherwise-good build — the current ids simply stay in force.
    """
    if opts.skip_preflight or os.environ.get("SDLC_AGENT_CMD"):
        return
    try:
        from sdlc.model_probe import probe_tier_models

        for line in probe_tier_models().warnings:
            print(line, file=sys.stderr)
            ledger.event_log(run_id, "", "warn", "harness", line)
    except Exception:
        pass


def _log_controller_version_check(ledger: "Ledger", run_id: str, root: Path) -> None:
    """Warn beside the harness routing line when the installed `sdlc` is stale (15.1-004).

    Field finding: the PATH-installed `sdlc` is a `uv tool install` snapshot, not
    the checkout — merging to `main` never updates it, and nothing said so.
    Mirrors `sdlc doctor`'s `install` check (:func:`sdlc.doctor.
    check_controller_version`) but at run-start, so the signal lands before any
    agent is dispatched rather than only when someone happens to run doctor.
    This is a signal, never a gate: a mismatch never blocks the run. Best-effort
    like every other preflight log: a lookup failure must never fail a build.
    """
    try:
        from sdlc.doctor import check_controller_version

        finding = check_controller_version(root)
        if finding.status != "WARN":
            return
        line = f"controller version: {finding.detail} — {finding.remedy}"
        print(line, file=sys.stderr)
        ledger.event_log(run_id, "", "warn", "install", line)
    except Exception:
        pass


def _forge_declaration_error(root: Path) -> str:
    """The one-line reason ``root``'s `.sdlc-forge.yaml` is unusable, else "" (AC3).

    Story 30.1-001: a malformed declaration — bad YAML, a non-mapping, a missing
    or unsupported ``forge:``, a non-URL ``<forge>_url:`` — must abort the run at
    preflight, before the ledger, the registry, or any dispatch. It cannot be
    left to :func:`_log_forge_preflight` (best-effort by construction) or to
    :func:`_open_story_cr`'s degradation path, which would turn an operator typo
    into a mid-pipeline warning on a run that already spent tokens.

    Only *declaration* errors are reported. An undetectable remote is not one:
    that path is unchanged (a repo with no recognisable origin still builds, as
    it does today), which is what keeps AC2's "no declaration, no change".
    """
    from sdlc import issue_host

    try:
        issue_host.load_repo_forge_declaration(
            override_path=root / issue_host.FORGE_OVERRIDE_FILENAME
        )
    except issue_host.IssueHostError as exc:
        return str(exc)
    return ""


def _log_forge_preflight(
    ledger: "Ledger", run_id: str, root: Path, opts: "BuildOptions"
) -> None:
    """Resolve and log the run's effective forge — the `.sdlc-forge.yaml` analogue
    of :func:`_log_harness_preflight`'s `harness routing:` line (Story 30.1-001).

    Resolves once, from the run's own root and ``--host``/``opts.host``
    override — the same precedence (CLI/env > repo declaration > auto-detect)
    :func:`sdlc.issue_host.resolve_forge` applies at every per-story CR open
    (:func:`_open_story_cr`, :func:`_bake_review_packet`). Purely additive
    logging: a resolution failure (no remote, unsupported host) is common on a
    non-git ``root`` in tests and must never fail an otherwise-good build. The
    one failure that *is* fatal — a malformed declaration — never reaches here:
    :func:`_forge_declaration_error` already refused the run upstream (AC3).
    """
    try:
        from sdlc import issue_host

        resolution = issue_host.resolve_forge(root, override=opts.host)
        line = issue_host.format_forge_preflight_line(resolution)
        print(line, file=sys.stderr)
        ledger.event_log(run_id, "", "info", "forge", line)
    except Exception:
        pass


def _record_degradations(
    ledger: "Ledger", run_id: str, requested_mode: str, opts: "BuildOptions"
) -> None:
    """Record every dispatch harness's degradation plan in the ledger (Story 20.5-002).

    Resolves the default-slot harness, evaluates the centralized degradation
    matrix for ``requested_mode``, and writes one ``warn`` event per applied
    fallback (parallel→serial, usage "unavailable", rate-limit backoff skipped) to
    the ``degradation`` event source so any capability gap is auditable in the run
    summary (AC3). For the built-in Claude harness the plan is empty, so this is
    purely additive and writes nothing. Best-effort: a logging failure must never
    fail an otherwise-good build.

    Issue #563: when ``opts.harness_map`` routes a role to a non-default
    harness, that harness's own degradation plan is evaluated too (the same
    role-grouped, deduped resolution as :func:`_log_harness_preflight`), so a
    routed harness that cannot honour ``requested_mode`` is recorded even
    though the default slot passes.
    """
    try:
        harness = resolve_harness()
        capabilities = resolve_capabilities(harness)
        plan = evaluate_degradations(
            harness.name, capabilities, requested_mode=requested_mode
        )
        for record in plan.to_records():
            print(record["message"], file=sys.stderr)
            ledger.event_log(run_id, "", "warn", "degradation", record["message"])

        if opts.harness_map:
            from sdlc.role_routing import default_registry_path

            registry_path = default_registry_path()
            for name, roles in _routed_roles_by_harness(opts).items():
                routed_harness = resolve_harness(name, config_path=registry_path)
                routed_capabilities = resolve_capabilities(routed_harness)
                routed_plan = evaluate_degradations(
                    routed_harness.name,
                    routed_capabilities,
                    requested_mode=requested_mode,
                )
                role_label = ",".join(roles)
                for record in routed_plan.to_records():
                    message = f"{record['message']} (role={role_label})"
                    print(message, file=sys.stderr)
                    ledger.event_log(run_id, "", "warn", "degradation", message)
    except Exception:
        pass


# ---------------------------------------------------------------------------
# Prompt rendering (kept terse — the story spec is embedded when available)
# ---------------------------------------------------------------------------

# Story 27.3-002: cap on the embedded story section. A section over this size
# falls back to the read-it-yourself instruction — a truncated spec is never
# injected. Real story sections run ~1-3k chars, so the cap only trips on
# degenerate epics.
STORY_SECTION_MAX_CHARS = 8_000


def _story_section_block(story: Story) -> str:
    """The embedded story-specification block, or ``""`` when unavailable.

    Empty when the story carries no captured section (synthesized fix-issue
    stories, hand-built test stories) or when the section exceeds
    :data:`STORY_SECTION_MAX_CHARS` — both fall back to today's read-the-epic
    prompt so the agent never works from a truncated spec (Story 27.3-002).
    """
    if not story.section or len(story.section) > STORY_SECTION_MAX_CHARS:
        return ""
    return f"## Story Specification (from {story.epic_file})\n\n{story.section}\n\n"


def render_build_prompt(
    story: Story,
    opts: BuildOptions,
    close_link: str | None = None,
    *,
    cr_terms: ChangeRequestTerms = GITHUB_CR_TERMS,
    base_ref: str = "origin/main",
) -> str:
    """Render the build-agent instructions for one story.

    Deliberately mirrors the skill's build-agent prompt: create the branch, read
    the epic, TDD, quality gates, commit, and emit the result block the
    controller validates.

    ``close_link`` (Story 22.4-002) is the ``Closes #N`` keyword for the story's
    mapped issue. It is only appended when *this* agent opens the change request
    (the ``--skip-coverage`` path); otherwise the coverage agent opens it and
    carries the close-link instead.

    ``cr_terms`` (Story 23.2-001) carries the host-correct change-request phrasing
    so a GitLab target opens a *Merge Request* (`glab mr create`) instead of a PR;
    ``base_ref`` is the default branch ``feature/<id>`` is cut from and the change
    request targets. Both default to GitHub's wording, so the GitHub path is
    byte-identical to today (AC2).
    """
    # Issue #614: a contained build has no network — the controller already ran
    # `git fetch origin` on the host before cutting the story clone, and it (not
    # the agent) pushes and opens the change request, even with --skip-coverage.
    sandboxed = _story_sandboxed(opts)
    agent_opens_cr = opts.skip_coverage and not sandboxed
    # Only inject the close-link when the build agent itself opens the change request.
    close_hint = (
        _close_link_instruction(close_link, cr_terms=cr_terms)
        if agent_opens_cr
        else ""
    )
    fetch = "" if sandboxed else "git fetch origin && "
    sandbox_note = (
        "   You are in a network-less sandbox: the controller already fetched "
        f"{base_ref}; do not run git fetch/pull/push. If the story genuinely "
        "needs the internet, emit BUILD_STATUS: FAILED and say so.\n"
        if sandboxed
        else ""
    )
    push = (
        f"6. Push and create {cr_terms.abbr}{cr_terms.cli_hint}; "
        f"include the {cr_terms.ref_noun} in the result block."
        if agent_opens_cr
        # Story 27.3-001: the controller pushes and opens the change request
        # deterministically once the coverage gate completes — no agent does.
        else f"6. Commit locally; the controller pushes and opens the {cr_terms.abbr} "
        + ("after the coverage gate." if not opts.skip_coverage else "before review.")
    )
    # Story 18.3-001: keep user-facing docs current with each story. When the
    # documentation-currency lens is enabled (the default), instruct the build
    # agent to update the affected docs in the SAME commit as the code change —
    # scoped to what the diff actually touches, never the CHANGELOG (Epic-05's
    # release workflow owns that). Disabling the lens reverts to today's prompt.
    docs_instruction = (
        "If this story changes user-facing behavior (a CLI verb/flag, a skill, a "
        "hook, a documented config key, or an installer step), update the affected "
        "user-facing docs (README.md, docs/, usage/help text) in the SAME commit as "
        "step 5 — scoped to what the change actually affects; do not write "
        "speculative docs and do NOT touch the CHANGELOG (the release workflow owns "
        "it).\n\n"
        if doc_currency_enabled()
        else ""
    )
    # Story 12.2-004: derive a commitlint-compliant subject by construction
    # rather than asking the agent to transcribe the (often long, Title-Case)
    # story title verbatim — which fails ``header-max-length``/``subject-case``
    # and forces a re-ask. The ``(#id)`` tag reconciliation keys off is always
    # preserved, and the subject is trimmed to the header budget.
    commit_header = build_commit_header(
        ctype="feat",
        scope=story.epic_name,
        subject=story.title,
        trailer=f" (#{story.id})",
    )
    # Story 27.3-002: embed the story's own epic section (captured at
    # discovery-parse time) so the build agent stops burning turns re-reading
    # and searching the full epic file. Oversized/missing sections keep the
    # read-it-yourself instruction — never a truncated spec.
    section_block = _story_section_block(story)
    spec_step = (
        "2. The full story specification is embedded above — implement exactly "
        "what it specifies; do not re-read the epic file\n"
        if section_block
        else f"2. Read {story.epic_file} and find the full story section for {story.id}\n"
    )
    return (
        f"You are building story {story.id}: {story.title}\n"
        f"Epic: {story.epic_name} (from {story.epic_file})\n"
        f"Priority: {story.priority}\n\n"
        + section_block
        + "## Instructions\n"
        # Story 12.4-001: cut the branch from a freshly-fetched base ref
        # (``base_ref`` — the host default branch, Story 23.2-001 AC3; ``origin/main``
        # by default), not from whatever HEAD happens to be checked out. A base-less
        # ``git checkout -b feature/<id>`` lets the branch stack on a previous
        # story's leftover feature branch, so a later successful merge can
        # transitively land the earlier (parked) story's commits on the base.
        f"1. Create branch: {fetch}git checkout -b feature/{story.id} {base_ref}\n"
        + sandbox_note
        # Issue #214: if the branch cannot be created (it already exists, a worktree
        # conflict, etc.) the agent must NOT fall back to committing story work on the
        # currently checked-out branch (typically main). Fail the build immediately.
        + f"   If branch creation fails for any reason, emit BUILD_STATUS: FAILED "
        "immediately and do not commit on the current branch or any other branch.\n"
        # Issue #590: git answers a checkout on a dirty tree with "commit your
        # changes or stash them", and agents have taken the hint — a bare
        # `git stash` the controller never created, tracks, or restores. When the
        # run then dies, the user's uncommitted work is stranded in stash@{0}
        # while `git status` reads clean. The controller already refuses to start
        # on a dirty checkout; this closes the same door from the agent's side.
        "   Never run `git stash` (or otherwise shelve someone else's "
        "uncommitted changes) to work around a failed checkout: that work is not "
        "yours, nothing here tracks the stash, and an interrupted run strands it "
        "invisibly. Fail instead.\n"
        + spec_step
        + "3. Follow TDD: write failing tests first, then implement\n"
        "4. Run all quality gates (tests, types, lint, security)\n"
        "5. Commit with this exact, conventional-commit-compliant message — do "
        f"not alter it:\n   {commit_header}\n"
        f"{push}\n\n"
        + close_hint
        + docs_instruction
        + _result_wrapper("build-agent-response.schema.json")
    )


def _close_link_instruction(
    close_link: str | None,
    *,
    cr_terms: ChangeRequestTerms = GITHUB_CR_TERMS,
) -> str:
    """The close-link instruction for a change-request-opening stage (22.4-002).

    ``close_link`` is the ``Closes #N`` keyword for the story's mapped issue;
    empty when the story has no issue (then this is the empty string and the
    prompt is byte-for-byte unchanged). When set, the agent is told to include it
    in the change request's description so merging it auto-closes the tracking
    issue. ``cr_terms`` (Story 23.2-001) picks the host noun (PR/MR); GitHub is
    the default, so its phrasing is unchanged.
    """
    if not close_link:
        return ""
    return (
        f'When you open the {cr_terms.abbr}, include "{close_link}" on its own line '
        f"in the {cr_terms.abbr} description so merging the {cr_terms.abbr} "
        "auto-closes the story's tracking issue.\n"
    )


def render_coverage_prompt(
    story: Story,
    opts: BuildOptions,
    close_link: str | None = None,
    *,
    cr_terms: ChangeRequestTerms = GITHUB_CR_TERMS,
    precheck: "coverage_precheck.PrecheckResult | None" = None,
) -> str:
    # Story 12.2-004: the coverage agent authors a commit too (it is linted via
    # the build/coverage success gate), so supply a commitlint-compliant header
    # by construction rather than letting it improvise a non-compliant one.
    commit_header = build_commit_header(
        ctype="test",
        scope=story.epic_name,
        subject=story.title,
        trailer=f" (#{story.id})",
    )
    # Story 27.3-001: the controller pushes the branch and opens the change
    # request itself once this stage completes — the agent only commits, and
    # the close-link (22.4-002) now rides in the controller-opened CR body, so
    # ``close_link`` is accepted for signature stability but never rendered.
    del close_link
    # Story 23.2-001: ``cr_terms`` picks the host noun (PR via gh / MR via glab).
    # Story 27.3-002: embed the story's own epic section (same treatment as the
    # build prompt) so the coverage agent has the spec without re-reading the
    # epic; empty/oversized sections leave the prompt unchanged.
    section_block = _story_section_block(story)
    # Story 27.3-001: when the deterministic pre-check ran, hand the agent its
    # measured numbers so it starts from the real gap instead of re-deriving it.
    precheck_block = ""
    if precheck is not None:
        measured = (
            f"changed-file coverage {precheck.coverage_pct:.1f}%"
            if precheck.coverage_pct is not None
            else "changed-file coverage not measurable"
        )
        precheck_block = (
            "Controller pre-check (already run in the worktree via "
            f"`{precheck.command}`): tests "
            f"{'passed' if precheck.tests_passed else 'FAILED'}; {measured} "
            f"(threshold {opts.coverage_threshold}%).\n"
        )
    # Issue #614: a contained coverage stage has no network — the branch is
    # already checked out in the story clone, so a `git fetch` can only fail.
    fetch_step = (
        "You are in a network-less sandbox: the branch is already checked out; "
        "do not run git fetch/pull/push. Fill coverage gaps"
        if _story_sandboxed(opts)
        else "Fetch the branch, fill coverage gaps"
    )
    return (
        f"Coverage gate for story {story.id}: {story.title}.\n"
        f"Branch: feature/{story.id}. Threshold: {opts.coverage_threshold}%.\n"
        + section_block
        + precheck_block
        + fetch_step
        + ", then commit with this exact, "
        "conventional-commit-compliant message — do not alter it:\n"
        f"   {commit_header}\n"
        f"Commit locally; the controller pushes and opens the {cr_terms.abbr}. "
        "Then emit the result block.\n"
        + _result_wrapper("coverage-agent-response.schema.json")
    )


def render_review_prompt(
    story: Story, pr_number: int | None, *, packet: str | None = None
) -> str:
    # Story 27.3-003: ``packet`` is the pre-baked review packet (CR meta, changed
    # files, diff, test/coverage signals) baked once per review stage entry so
    # the reviewer — including the adversarial slot, which consumes this same
    # rendered prompt — stops re-deriving its inputs with `gh pr view/diff/
    # checkout` round-trips. None (host failure, or oversized past even the
    # summary tier, Issue #674) keeps today's fetch-it-yourself prompt
    # unchanged; the packet itself names whether it carries the full diff or
    # the diff-omitted summary tier.
    packet_block = (
        "Consume the pre-baked Review Packet below instead of re-fetching its "
        "contents with `gh pr view` / `gh pr diff` / `gh pr checkout` — it "
        "already carries the metadata, changed files, and pipeline "
        "test/coverage signals (plus the full diff, unless the packet itself "
        "says it was too large and degraded to a summary). Fetch host-side "
        "only for something the packet does not contain.\n\n"
        f"{packet}\n"
        if packet
        else ""
    )
    # Story 18.3-001: documentation-currency review dimension. When enabled (the
    # default), the reviewer also checks that a behavior-changing diff shipped its
    # doc update; gaps are flagged as advisory findings (never blocks shipping).
    # Disabling the lens reverts to today's review prompt.
    docs_dimension = (
        "Also apply the documentation-currency dimension: if the diff changes "
        "user-facing behavior (a CLI verb/flag, a skill, a hook, a documented "
        "config key, or an installer step) but ships no matching doc update, flag "
        "the stale doc as an advisory finding (name the doc + a one-line why) — "
        "advisory only, it does not block shipping. Stay quiet on "
        "docs-only/behavior-neutral diffs, and never flag the CHANGELOG.\n"
        if doc_currency_enabled()
        else ""
    )
    # Story 26.2-002: the PR description, commit messages, and any implementer
    # summary are self-reports — the reviewer must verify them against the diff
    # rather than accept them (pattern: superpowers task-reviewer-prompt).
    return (
        f"Review the PR for story {story.id}: {story.title} (PR #{pr_number}).\n"
        + packet_block
        + "Check architecture, security, performance, coverage, code quality; "
        "approve when satisfied, then emit the result block.\n"
        "Do not trust the implementer's report: the PR description, commit "
        "messages, and any summary are unverified claims — including design "
        'rationales like "kept it simple per YAGNI" — until you have checked '
        "each claim against the diff itself.\n"
        "Inspect code outside the diff only for a concrete named risk; when "
        "you do, name both the risk and what you checked in your review "
        "summary.\n"
        + docs_dimension
        + _result_wrapper("review-agent-response.schema.json")
    )


def render_merge_drift_block(
    abbr: str, *, ci_status: str | None = None, ci_configured: bool = False
) -> str:
    """The merge agent's baseline-drift and pipeline-wait instructions.

    Shared by the build and fix merge prompts (issues #738, #740). ``ci_status``
    is the CR status the controller's merge CI gate observed on the current head
    (:data:`CR_NONE`, :data:`CR_SUCCESS`, or None when the story was not gated),
    so the agent is told what the controller already knows instead of
    re-deriving it — the gate is the one source of truth on CI. ``ci_configured``
    (story 34.4-001) says whether the repo carries CI config at all: a
    :data:`CR_NONE` on a repo without any is "nothing will ever run" (issue
    #740); on a repo with config it is "no checks registered on this head when
    the gate looked", and a head the agent pushes will start checks it must wait
    for — run 60c2947e pushed a drift merge under the stronger wording and hit
    branch protection.
    """
    # Issue #738 (agentic-coding-monitor #119, MR !102): the mandated rebase
    # replayed a re-run branch's merge commits of origin/main into conflicts a
    # plain forge merge never saw, and a mergeable MR failed three attempts. A
    # rewritten head also discards the pipeline result the gate just verified.
    drift = (
        f"Merge the {abbr} as it stands when the forge reports it mergeable — do "
        "not rebase it: a branch from a re-run or a bugfix pass may carry merge "
        "commits of origin/main, which a rebase replays into conflicts the forge "
        "itself does not see, and a rewritten head discards the pipeline result "
        "the controller just verified.\n"
        f"Only if the forge reports the {abbr} NOT mergeable because it conflicts "
        "with or is behind main, absorb the drift with `git merge origin/main` on "
        "the branch (never a rebase), resolve, and push.\n"
    )
    if ci_status == CR_NONE and not ci_configured:
        # Issue #740: the gate allowed a no-pipeline MR, then the agent invented
        # its own pipeline wait, timed out, and reported a false FAILED that
        # blocked 13 dependents. Say outright that nothing will ever appear.
        return drift + (
            f"This {abbr} has no CI pipeline: the controller's CI gate checked "
            "its head and allowed the merge on that basis. Do not poll, sleep, or "
            "wait for a pipeline — none will appear, not even after a push. Merge "
            f"as soon as the forge reports the {abbr} mergeable.\n"
        )
    if ci_status == CR_SUCCESS:
        verified = (
            "The controller's CI gate verified that the pipeline on the current head "
            "passed; with no new push there is nothing further to wait for.\n"
        )
    elif ci_status == CR_NONE:
        verified = (
            "No checks were registered on the current head when the controller's CI "
            f"gate looked, and it allowed the merge on that basis; this repo does have CI "
            f"config, so merge the {abbr} as-is without waiting — but a head you push "
            "will start checks.\n"
        )
    else:
        verified = ""
    # Run b8fdbc71 (story 27.1-003, merge attempt 3): a rewritten head restarted
    # the PR's required checks; the agent handed the wait to a background
    # watcher + scheduled wakeup and ended its turn with no result block. The
    # wait must stay synchronous — a deferred block is a contract violation in
    # the one-shot dispatch.
    return drift + verified + (
        f"A head you push restarts the {abbr}'s required checks: wait for them "
        "with a blocking foreground watch. If they are still running when you "
        'must answer, report merge_status="FAILED" and set block_reason to '
        '"CHECKS_PENDING" in the result block — the controller then re-polls the '
        "checks itself and retries the merge — never hand the wait to a "
        "background task or scheduled wakeup.\n"
    )


# The plain merge command per host (Story 35.5-003): what the merge prompt tells the
# agent to run, in place of whatever flag set it would reach for on its own.
_PLAIN_MERGE_CMD = {GITHUB: "gh pr merge", GITLAB: "glab mr merge"}

# The block_reason the merge prompt asks for when the merge is refused by policy.
_POLICY_REFUSED_MARKER = "MERGE_REFUSED_BY_POLICY"


def render_merge_prompt(
    story: Story,
    pr_number: int | None,
    *,
    cr_terms: ChangeRequestTerms = GITHUB_CR_TERMS,
    ci_status: str | None = None,
    ci_configured: bool = False,
) -> str:
    # Story 23.2-003: the merge stage is the last change-request prompt that was
    # GitHub-coupled. ``cr_terms`` picks the host noun (PR via gh / MR via glab)
    # and the merge-CLI hint so a GitLab build merges the *MR* via ``glab mr
    # merge``; the ``Closes #N`` injected at create time (Story 22.4-002) then
    # auto-closes the story's issue via the Epic-22 mapping on either host. The
    # GitHub default leaves ``abbr="PR"`` and an empty ``merge_cli_hint`` so this
    # prompt is byte-identical to today on the GitHub path.
    abbr = cr_terms.abbr
    # Issue #699: a non-GitHub forge's iid can collide with an old PR number on a
    # `github` mirror remote, so say outright which CLI owns this reference.
    forge_only = (
        ""
        if cr_terms.host == GITHUB_CR_TERMS.host
        else f"Use the {cr_terms.host} CLI only — never `gh`; {abbr} #{pr_number} "
        "is this repo's own, not a number from any other remote.\n"
    )
    return (
        f"Merge the {abbr}{cr_terms.merge_cli_hint} for story {story.id}: "
        f"{story.title} ({abbr} #{pr_number}).\n"
        + forge_only
        # Story 35.5-003, fleet job 3 run 46e76670: a Haiku merge agent's first call
        # was `gh pr merge 858 --merge --admin`; the deny floor (#653) refused it
        # and the controller read the refusal as a failure to fix. Name the plain
        # command, forbid the override, and give a policy refusal its own report.
        + f"Merge with the plain `{_PLAIN_MERGE_CMD.get(cr_terms.host, 'merge')} "
        f"{pr_number}` command and never `--admin` (or any flag that overrides branch "
        "protection or the risk gate). If the merge is refused by policy — branch "
        "protection, a missing `risk-approved` label, a denied command — do not look "
        'for another route: report merge_status="FAILED", set block_reason to '
        f'"{_POLICY_REFUSED_MARKER}" and put the refusal text in error_summary, so the '
        "run parks for the operator.\n"
        + render_merge_drift_block(abbr, ci_status=ci_status, ci_configured=ci_configured)
        + "Then emit the result block.\n"
        # Story 12.3-003: surface a high-risk human-approval block additively so
        # the controller parks AWAITING_APPROVAL instead of entering the bugfix
        # loop (which cannot self-approve). The instruction below is part of the
        # agent-facing prompt string, not a comment.
        f"If the {abbr} is blocked only by the high-risk approval gate (it carries "
        "the `risk:high` label with no `risk-approved` label and no "
        "`risk-approver` review), do NOT force-merge or override the gate: "
        'report merge_status="FAILED" and set the extra field "block_reason" to '
        '"BLOCKED_HIGH_RISK" so the run is parked awaiting human approval.\n'
        # Issue #586: a retried earlier stage (or a resume) can re-enter merge
        # after the CR already landed. That is the goal state, so it must be
        # reported *with* the landing sha — a bare SKIPPED is indistinguishable
        # from an agent that merged nothing and fails the stage.
        f"If the {abbr} has already been merged, do not merge again: report "
        'merge_status="SKIPPED" and set merge_sha to the sha it landed at (and '
        "merged_at to when) so the controller records the landing instead of "
        "treating the stage as failed.\n"
        # Story 29.1-001, run 8e16140c (merge attempt 1): the agent correctly
        # detected the high-risk block and reported it, but wrote
        # "merged_at": null for the timestamp it did not have. The schema types
        # both fields as strings and only permits them *empty* on a non-MERGED
        # outcome, so the envelope failed validation — and a contract error is
        # classified before block_reason is ever read, so the 12.3-003
        # awaiting-approval park was replaced by a re-ask and the bugfix loop.
        # The empty-string convention lived only in the schema; say it here.
        "merge_sha and merged_at are always JSON strings: when nothing landed "
        "(FAILED, or SKIPPED with no earlier merge to point at) set them both "
        'to the empty string "" — never null, which fails contract validation '
        "and hides the reason you reported.\n"
        + _result_wrapper("merge-agent-response.schema.json")
    )


# ---------------------------------------------------------------------------
# Story 23.2-002: gate the merge on the change request's CI/pipeline status
# ---------------------------------------------------------------------------

# The gate's two verdicts. ``pass`` lets the merge stage dispatch; ``block``
# routes the story into the bugfix loop (a red/timed-out pipeline is a fixable
# failure, never a silent merge). A story with no change request is not gated
# at all (``_run_merge_ci_gate`` returns None). There is no ``skip`` verdict:
# since issue #731 a status the gate cannot read blocks — an unreadable gate is
# a closed one.
_GATE_PASS = "pass"
_GATE_BLOCK = "block"


@dataclass(frozen=True)
class _MergeCIGate:
    """The outcome of polling a change request's CI status before merge (Story 23.2-002)."""

    verdict: str  # _GATE_PASS | _GATE_BLOCK
    status: str | None  # the CR_* status observed (None when unresolvable)
    reason: str
    polls: int
    waited_s: float
    # Whether the repo carries CI config at all (story 34.4-001): decides how a
    # CR_NONE is read — "nothing will ever run" vs "checks not registered yet".
    ci_configured: bool = False


# Story 34.4-001, run 60c2947e: a commitlint re-ask pushed a new head seconds
# before the gate polled; GitHub's statusCheckRollup was still empty, which
# reads as CR_NONE, and the gate allowed the merge "with no CI" on a repo with
# fourteen workflow checks. On a repo that has CI config, a CR_NONE is treated
# as pending for this long before the no-CI policy applies — long enough for
# GitHub/GitLab to register a just-pushed head's checks, short enough that a
# push which legitimately triggers nothing (path filters) does not hang.
_CI_REGISTRATION_GRACE_S = 120.0

_CI_CONFIG_GLOBS = (".github/workflows/*.yml", ".github/workflows/*.yaml", ".gitlab-ci.yml")


def _repo_has_ci_config(root: Path | None) -> bool:
    """True when ``root`` carries GitHub workflow or GitLab CI configuration."""
    if root is None:
        return False
    try:
        return any(next(Path(root).glob(pattern), None) is not None for pattern in _CI_CONFIG_GLOBS)
    except OSError:
        return False


# Issue #731: a failed CI-status lookup is retried on its own short backoff —
# not the CI poll interval, which paces a *running* pipeline — before the merge
# gate gives up and blocks. Covers a transient host error; a permanent one (a
# change-request number that does not exist) costs seconds, not the gate window.
_CI_LOOKUP_BACKOFF_S: tuple[float, ...] = (2.0, 5.0)


def _ci_status_lookup(ledger: "Ledger", story_id: str, pr_number: int) -> str | None:
    """The merge gate's one read of a change request's CI status (the test seam)."""
    return build_issue.change_request_status(ledger, story_id, pr_number)


def _ci_head_sha_lookup(ledger: "Ledger", story_id: str, pr_number: int) -> str | None:
    """The sha of the CR's reported pipeline (the test seam for issue #938)."""
    return build_issue.change_request_head_sha(ledger, story_id, pr_number)


def _poll_cr_status(
    status_fn: Callable[[], str | None],
    *,
    timeout_s: float,
    poll_s: float,
    sleep_fn: Callable[[float], None],
    clock: Callable[[], float],
) -> tuple[str | None, int, float]:
    """Poll ``status_fn`` until the pipeline finishes or the bounded timeout lapses.

    Story 23.2-002 AC1: an open MR/PR with a running pipeline is polled until it
    flips to a terminal status. Returns ``(status, polls, waited_s)``. A status
    other than :data:`CR_PENDING` returns immediately; while pending it sleeps
    ``poll_s`` (clamped so the cumulative wait never overshoots ``timeout_s``) and
    re-reads, returning :data:`CR_PENDING` once the deadline passes so the caller
    treats a never-finishing pipeline as a timeout rather than hanging. ``clock``
    and ``sleep_fn`` are injected so the wait is deterministic under test.
    """
    start = clock()
    polls = 0
    while True:
        status = status_fn()
        polls += 1
        if status != CR_PENDING:
            return status, polls, clock() - start
        elapsed = clock() - start
        if elapsed >= timeout_s:
            return CR_PENDING, polls, elapsed
        sleep_fn(min(poll_s, max(0.0, timeout_s - elapsed)))


def _evaluate_ci_gate(status: str | None, *, no_ci_policy: str) -> tuple[str, str]:
    """Map a terminal CI ``status`` (+ the no-CI policy) to a gate ``(verdict, reason)``.

    Story 23.2-002: a green pipeline passes (AC3); a failed/unknown/timed-out
    (still-pending) pipeline blocks the merge (AC1/AC2); a resolved-but-absent CI
    signal (:data:`CR_NONE`) degrades per ``no_ci_policy`` — ``allow`` warns and
    merges, ``deny`` blocks (AC4); an unresolvable status (None — the lookup
    itself failed) blocks (issue #731): the policy governs a change request with
    no pipeline, never a gate that could not read one.
    """
    if status is None:
        # Issue #731: the gate only runs for a story that HAS a change request,
        # so an unresolvable status is a lookup that failed — a host error, or a
        # change-request number that does not exist. Fail closed: a gate that
        # cannot read CI must not let the merge through.
        return _GATE_BLOCK, (
            "CI status lookup failed (host error or unknown change request; "
            "see warn log) — merge blocked"
        )
    if status == CR_SUCCESS:
        return _GATE_PASS, "pipeline passed"
    if status in (CR_FAILED, CR_UNKNOWN):
        return _GATE_BLOCK, f"pipeline {status} — merge blocked"
    if status == CR_PENDING:
        return _GATE_BLOCK, "pipeline still running at timeout — merge blocked"
    if status == CR_NONE:
        if no_ci_policy == "deny":
            return _GATE_BLOCK, "no pipeline on the MR head (no CI config?) — denied by --ci-gate-no-ci=deny"
        return _GATE_PASS, "no pipeline on the MR head (no CI config?) — allowed by --ci-gate-no-ci=allow"
    return _GATE_BLOCK, f"unexpected CI status {status!r} — merge blocked"


class _CIGateOptions(Protocol):
    """The merge CI gate's knobs — carried by both BuildOptions and FixOptions (#713)."""

    ci_gate_timeout_s: int
    ci_gate_poll_s: int
    ci_gate_no_ci: str


def _run_merge_ci_gate(
    stage: str,
    ledger: Ledger,
    run_id: str,
    story: Story,
    pr_number: int | None,
    opts: _CIGateOptions,
    *,
    status_fn: Callable[[], str | None] | None = None,
    sleep_fn: Callable[[float], None] | None = None,
    clock: Callable[[], float] | None = None,
    repo_root: Path | None = None,
    expected_sha: str | None = None,
    head_sha_fn: Callable[[], str | None] | None = None,
) -> _MergeCIGate | None:
    """Poll the merge stage's CR pipeline and decide whether the merge may proceed.

    Story 23.2-002: the host-neutral analogue of ``gh pr checks``. Returns None
    (a no-op) for any stage other than ``merge`` or when the story has no recorded
    CR ref, so non-merge stages and unmapped stories are unchanged. Otherwise it
    polls the CR's normalised CI status — via :func:`build_issue.change_request_status`
    by default, or the injected ``status_fn`` under test — within
    ``opts.ci_gate_timeout_s``, evaluates the gate, records the outcome in the
    ledger events, and returns the :class:`_MergeCIGate`. A ``_GATE_BLOCK`` tells
    the caller to route the story into the bugfix loop instead of merging.

    ``repo_root`` (story 34.4-001) is where the repo's CI config is looked for:
    on a repo that has one, a :data:`CR_NONE` inside
    :data:`_CI_REGISTRATION_GRACE_S` of the first poll is read as "checks not
    registered yet" and polled like :data:`CR_PENDING`, so a just-pushed head is
    never merged as if the repo had no CI.

    ``expected_sha`` (issue #938) is the head the controller just pushed: a
    pipeline the host reports for any other sha is stale and polled as
    :data:`CR_PENDING`, so a bugfix commit is never gated on its parent's result
    and an unreachable pipeline times out loudly. Issue #947: ``""`` means "a
    push happened but its head is unreadable" and ``None`` "no push"; after a
    push an unreadable head or pipeline sha is never trusted — the gate polls
    as pending until the timeout, then blocks.
    """
    if stage != "merge" or pr_number is None:
        return None
    sleep_fn = sleep_fn or time.sleep
    clock = clock or time.monotonic
    ci_configured = _repo_has_ci_config(repo_root)
    gate_start = clock()

    def _default_status() -> str | None:
        return _ci_status_lookup(ledger, story.id, pr_number)

    raw_status_fn = status_fn or _default_status
    stale_sha: list[str] = []

    def _default_head_sha() -> str | None:
        return _ci_head_sha_lookup(ledger, story.id, pr_number)

    head_sha_fn = head_sha_fn or _default_head_sha

    def _gated_status() -> str | None:
        status = raw_status_fn()
        if expected_sha is not None and status in (CR_SUCCESS, CR_FAILED):
            seen = head_sha_fn()
            if not expected_sha or seen is None or seen != expected_sha:
                # Issue #938/#947: a finished pipeline for an older head says
                # nothing about the pushed one — wait for the right pipeline to
                # appear. Fail closed: an unreadable pushed head or pipeline sha
                # is never trusted as a match (bounded by the gate timeout).
                if not stale_sha:
                    if not expected_sha:
                        why = "pushed head unreadable after a bugfix push"
                    elif seen is None:
                        why = "pipeline sha unreadable after a bugfix push"
                    else:
                        why = f"pipeline is on {seen[:12]}, not the pushed head"
                    ledger.event_log(
                        run_id, story.id, "warn", "controller",
                        f"merge CI gate: {why} — treating status as pending "
                        f"(cr=#{pr_number})",
                    )
                stale_sha[:] = [seen or ""]
                return CR_PENDING
        if status is None and opts.ci_gate_timeout_s > 0:
            # Issue #731: tolerate a transient host error with a short, bounded
            # retry. `--ci-gate-timeout 0` is a single read by contract: no retry.
            for delay in _CI_LOOKUP_BACKOFF_S:
                sleep_fn(delay)
                status = raw_status_fn()
                if status is not None:
                    break
        if status == CR_FAILED:
            view = build_issue.change_request_checks(ledger, story.id, pr_number)
            if view is not None and _gate_red_others_pending(view):
                # Issue #719: a red risk gate makes the rollup "failed" while other
                # checks still run — keep polling so the gate-only park can apply.
                return CR_PENDING
        if (
            status == CR_NONE
            and ci_configured
            and clock() - gate_start < _CI_REGISTRATION_GRACE_S
        ):
            # Story 34.4-001: an empty rollup on a repo that has CI config is a
            # head whose checks have not registered yet, not a repo without CI.
            return CR_PENDING
        return status

    status, polls, waited = _poll_cr_status(
        _gated_status,
        timeout_s=opts.ci_gate_timeout_s,
        poll_s=opts.ci_gate_poll_s,
        sleep_fn=sleep_fn,
        clock=clock,
    )
    # Issue #731 supersedes #699's policy branch: a failed lookup blocks on any
    # repo, declared forge or not. `--ci-gate-no-ci` keeps governing CR_NONE.
    verdict, reason = _evaluate_ci_gate(status, no_ci_policy=opts.ci_gate_no_ci)
    if stale_sha and status == CR_PENDING and expected_sha is not None:
        reason = (
            f"no pipeline for pushed head {expected_sha[:12] or 'unknown'} "
            f"after {int(waited)}s "
            f"(CR pipeline is on {stale_sha[0][:12] or 'unknown'}) — {reason}"
        )
    if status == CR_NONE and ci_configured:
        reason = (
            f"no checks registered on the CR head after {int(waited)}s although the "
            f"repo has CI config — {reason}"
        )
    # A no-CI allow is a notable warning (the merge ships ungated), a block is an
    # error, a clean pass/skip is informational.
    if verdict == _GATE_BLOCK:
        level = "error"
    elif verdict == _GATE_PASS and status in (CR_NONE, None):
        level = "warn"
    else:
        level = "info"
    ledger.event_log(
        run_id, story.id, level, "controller",
        f"merge CI gate: {reason} (status={status}, polls={polls}, "
        f"waited={int(waited)}s, cr=#{pr_number})",
    )
    return _MergeCIGate(
        verdict=verdict, status=status, reason=reason, polls=polls, waited_s=waited,
        ci_configured=ci_configured,
    )


# ---------------------------------------------------------------------------
# Story 27.2-001: change-class detection + docs-only gate skip
# ---------------------------------------------------------------------------


def _story_change_class(
    story: Story, ledger: Ledger, run_id: str, workdir: Path | None, base_ref: str
) -> str:
    """Classify the story's built diff as ``docs-only`` or ``code`` (Story 27.2-001).

    Deterministic: the changed files come from ``git diff --name-only`` on the
    already-committed story branch in the worktree — never from the agent's
    self-reported result — so the same verdict is reached on the original run
    and on a resume (the same stability argument as ``_RISK_AWARE_STAGES``).
    Conservative throughout: an empty/unreadable diff or a malformed per-repo
    allowlist classifies as ``code`` (full gate chain), so a broken lookup can
    only ever run *more* gates, not fewer. The verdict is recorded in the run
    events for the audit trail.
    """
    root = workdir or Path.cwd()
    try:
        patterns = change_class.load_docs_patterns(root=root)
    except change_class.ChangeClassError as exc:
        ledger.event_log(
            run_id, story.id, "warn", "controller",
            f"change-class allowlist ignored ({exc}) — classifying as code",
        )
        return change_class.CODE
    files = change_class.changed_files(root, base_ref, f"feature/{story.id}")
    verdict = change_class.classify_files(files, patterns=patterns)
    ledger.event_log(
        run_id, story.id, "info", "controller",
        f"change class: {verdict} ({len(files)} changed file(s) vs {base_ref})",
    )
    return verdict


def _story_cr_host_override(story: Story, ledger: Ledger, opts: BuildOptions) -> str | None:
    """Resolve the host override for ``story``'s deterministic CR open (issue #608).

    Priority: an explicit ``--host`` always wins; otherwise the story's own
    ``story_inventory`` mapping — recorded by ``sdlc issues init`` and
    authoritative, since it was explicitly chosen for this repo — is
    consulted. ``None`` (unset flag, unmapped story) leaves
    :func:`issue_host.resolve_host` to fall back to its URL heuristics, which
    is today's behaviour.
    """
    if opts.host:
        return opts.host
    mapping = ledger.inventory_get_mapping(story.id)
    return mapping[0] if mapping else None


_PUSH_REJECTION_MARKERS = ("non-fast-forward", "fetch first")


def _push_story_branch(
    root: Path, branch: str, *, lease_sha: str | None = None
) -> subprocess.CompletedProcess[str]:
    """``git push -u origin <branch>``, optionally force-with-lease on ``lease_sha``."""
    cmd = ["git", "push", "-u"]
    if lease_sha:
        cmd.append(f"--force-with-lease={branch}:{lease_sha}")
    cmd += ["origin", branch]
    return subprocess.run(cmd, cwd=root, capture_output=True, text=True, timeout=120)


def _is_push_rejection(stderr: str) -> bool:
    """True when git refused the push because the remote branch diverged."""
    return "[rejected]" in stderr and any(m in stderr for m in _PUSH_REJECTION_MARKERS)


def _reclaim_stale_branch(
    story: Story,
    ledger: Ledger,
    run_id: str,
    root: Path,
    branch: str,
    adapter: Any,
    rejection: str,
) -> None:
    """Replace a leftover remote story branch with the retry's fresh work (#726).

    A retry cuts ``feature/<id>`` fresh from base, so an earlier attempt's push
    (made without a CR) is non-fast-forward. Force only when the remote tip is
    known and no open CR exists for the branch; the push is a lease on that
    exact tip, so anything that moved since is never clobbered. The old tip is
    kept under ``refs/sdlc/stale/<id>/<sha>`` and in the event log. Raises the
    original rejection whenever forcing is not provably safe, leaving the
    caller's park-for-attention path unchanged.
    """
    ls = subprocess.run(
        ["git", "ls-remote", "origin", f"refs/heads/{branch}"],
        cwd=root, capture_output=True, text=True, timeout=60,
    )
    old_sha = ls.stdout.split()[0] if ls.returncode == 0 and ls.stdout.split() else ""
    if not old_sha:
        raise RuntimeError(rejection)
    try:
        open_cr = adapter.cr_find(branch)
    except Exception:  # noqa: BLE001 — unknown CR state is never safe to force over
        raise RuntimeError(rejection) from None
    if open_cr is not None:
        raise RuntimeError(rejection)
    # Best-effort backup so the superseded work stays recoverable.
    backup = f"refs/sdlc/stale/{story.id}/{old_sha}"
    kept = subprocess.run(
        ["git", "fetch", "origin", f"refs/heads/{branch}:{backup}"],
        cwd=root, capture_output=True, text=True, timeout=120,
    ).returncode == 0
    forced = _push_story_branch(root, branch, lease_sha=old_sha)
    if forced.returncode != 0:
        raise RuntimeError(forced.stderr.strip() or rejection)
    ledger.event_log(
        run_id, story.id, "info", "controller",
        f"replaced stale remote {branch} (was {old_sha}, no open CR) with "
        f"--force-with-lease; old tip {'kept at ' + backup if kept else 'not backed up'}",
    )


def _open_story_cr(
    story: Story,
    ledger: Ledger,
    run_id: str,
    workdir: Path | None,
    base_ref: str,
    close_link: str | None,
    cr_terms: ChangeRequestTerms,
    opts: BuildOptions,
    *,
    body: str,
    context: str,
) -> int | None:
    """Push the story branch and open its change request deterministically.

    The coverage agent no longer pushes the branch or opens the PR/MR (Story
    27.3-001) — the controller does both itself via plain git and the
    Epic-22/23 host adapter, on every coverage path: the docs-only skip
    (27.2-001), the green pre-check skip, and after a dispatched coverage
    agent commits. Returns the CR number/iid, or ``None`` on any failure; the
    warn event names ``context`` so the run log says which path degraded.
    """
    root = workdir or Path.cwd()
    branch = f"feature/{story.id}"
    try:
        # Local import mirrors build_issue's adapter usage — keeps the host
        # adapter off this module's hot import path.
        from sdlc import issue_host

        def resolve_adapter() -> issue_host.IssueHostAdapter:
            resolution = issue_host.resolve_forge(
                root, override=_story_cr_host_override(story, ledger, opts)
            )
            return issue_host.get_adapter(
                resolution.host, instance_url=resolution.instance_url
            )

        adapter: issue_host.IssueHostAdapter | None = None
        push = _push_story_branch(root, branch)
        if push.returncode != 0:
            error = push.stderr.strip() or "git push failed"
            if not _is_push_rejection(error):
                raise RuntimeError(error)
            # A rejection may just be a leftover branch from an earlier attempt
            # (#726); reclaim it only when it provably has no open CR.
            adapter = resolve_adapter()
            _reclaim_stale_branch(
                story, ledger, run_id, root, branch, adapter, error
            )
        if adapter is None:
            adapter = resolve_adapter()
        title = build_commit_header(
            ctype="feat",
            scope=story.epic_name,
            subject=story.title,
            trailer=f" (#{story.id})",
        )
        if close_link:
            body += f"\n\n{close_link}"
        # Idempotent: a retried open (resume after a failed push, #698) reuses
        # the CR a previous attempt already created. The lookup is best-effort —
        # any failure falls through to a create.
        try:
            existing = adapter.cr_find(branch)
        except Exception:  # noqa: BLE001
            existing = None
        if existing is not None:
            return int(existing.ref)
        cr = adapter.cr_create(
            branch, title, body, target_branch=base_ref.removeprefix("origin/")
        )
        return int(cr.ref)
    except Exception as exc:  # noqa: BLE001 — the caller owns the degradation path
        ledger.event_log(
            run_id, story.id, "warn", "controller",
            f"{context}: deterministic {cr_terms.abbr} open failed ({exc})",
        )
        return None


def _open_docs_only_cr(
    story: Story,
    ledger: Ledger,
    run_id: str,
    workdir: Path | None,
    base_ref: str,
    close_link: str | None,
    cr_terms: ChangeRequestTerms,
    opts: BuildOptions,
) -> int | None:
    """The docs-only skip's deterministic CR open (Story 27.2-001).

    A thin wrapper over :func:`_open_story_cr` kept as its own seam: on this
    path a ``None`` makes the caller fall back to the full coverage dispatch,
    so a push/host hiccup can never strand a story without a change request.
    """
    return _open_story_cr(
        story, ledger, run_id, workdir, base_ref, close_link, cr_terms, opts,
        body=(
            f"Docs-only change for story {story.id} — coverage gate skipped "
            "(skip_reason=docs-only, Story 27.2-001)."
        ),
        context="docs-only skip (falling back to the full coverage dispatch)",
    )


def _coverage_signals(data: dict) -> str | None:
    """One line of test/coverage signals from a coverage-stage result (27.3-003).

    Rides the review packet so the reviewer sees the pipeline's own numbers
    instead of re-running the suite. None when the result carries none of them
    (e.g. a skipped coverage stage) — the packet then names the gap.
    """
    parts = [
        f"{key}={data[key]}"
        for key in ("coverage_status", "coverage_pct", "tests_added")
        if key in data
    ]
    return f"coverage stage: {', '.join(parts)}" if parts else None


def _bake_review_packet(
    story: Story,
    pr_number: int,
    workdir: Path | None,
    ledger: Ledger,
    run_id: str,
    checks: str | None,
    cr_terms: ChangeRequestTerms,
    opts: BuildOptions,
) -> str | None:
    """Bake the pre-baked review packet for this story's CR, or None (27.3-003).

    Baked once per review stage entry so the review dispatch — and the
    adversarial slot, which consumes the same rendered prompt — reuses one
    packet. Best-effort, tiered (Issue #674): past the size cap this degrades
    to a diff-omitted summary packet before giving up entirely; either
    degradation logs a distinct, size-bearing ledger event so the cap can be
    tuned from evidence, and only a true failure (host error, or even the
    summary tier oversized) drops the prompt to today's fetch-it-yourself
    instructions.
    """
    root = workdir or Path.cwd()
    tier: str = "none"
    full_chars: int | None = None
    text: str | None = None
    try:
        # Local import mirrors _open_docs_only_cr — keeps the host adapter off
        # this module's hot import path.
        from sdlc import issue_host, review_packet

        resolution = issue_host.resolve_forge(
            root, override=_story_cr_host_override(story, ledger, opts)
        )
        adapter = issue_host.get_adapter(resolution.host, instance_url=resolution.instance_url)
        result = review_packet.packet_result(adapter, str(pr_number), checks=checks)
        tier, full_chars, text = result.tier, result.full_chars, result.text
    except Exception:  # noqa: BLE001 — best-effort; the prompt has a fallback path
        pass
    if tier == "summary":
        ledger.event_log(
            run_id, story.id, "info", "controller",
            f"review packet degraded to summary for {cr_terms.abbr} #{pr_number} "
            f"— full render {full_chars} chars over the size cap; diff omitted, "
            "meta/checks/changed-files/diffstat kept",
        )
    elif tier == "none":
        size_note = f" (full render {full_chars} chars)" if full_chars is not None else ""
        ledger.event_log(
            run_id, story.id, "info", "controller",
            f"review packet unavailable or oversized for {cr_terms.abbr} "
            f"#{pr_number}{size_note} — reviewer falls back to host fetch",
        )
    return text


def _review_is_adversarial_slot(opts: BuildOptions) -> bool:
    """True when the run routes the review role to an adversarial reviewer.

    The adversarial slot is the review role running on a registry harness that
    an *enabled* reviewer in ``adversarial-reviewers.yaml`` claims (Story
    20.3-002's ``review_reviewer_for``). The built-in ``claude`` review is the
    standard pipeline reviewer — there is no slot to skip. Best-effort: any
    registry/reviewer resolution error returns False so the docs-only path can
    never fail a build over registry state (the review then simply dispatches
    exactly as routed).
    """
    review = opts.harness_map.get("review")
    if not review or review == DEFAULT_HARNESS:
        return False
    try:
        # Local imports keep the routing/reviewer loaders off the hot path,
        # mirroring role_routing's own convention.
        from sdlc.role_routing import (
            default_registry_path,
            default_reviewers_path,
            resolve_role_routing,
            review_reviewer_for,
        )

        resolved = resolve_role_routing(
            opts.harness_map, config_path=default_registry_path()
        )
        return (
            review_reviewer_for(resolved, reviewers_path=default_reviewers_path())
            is not None
        )
    except Exception:  # noqa: BLE001 — never fail a build on registry state
        return False


def render_bugfix_prompt(story: Story, failed_stage: str, failure: str) -> str:
    # Story 12.2-004: the bugfix agent commits its fix (linted mid-loop), so give
    # it a commitlint-compliant header by construction too.
    commit_header = build_commit_header(
        ctype="fix",
        scope=story.epic_name,
        subject=story.title,
        trailer=f" (#{story.id})",
    )
    # Story 26.1-001: root-cause-first discipline. Investigation precedes any
    # fix, and the reported root_cause must diagnose the defect — the schema
    # makes the field required, so the skeleton below already demands it.
    # Story 26.2-001: review-finding reception. When the failure carries review
    # findings, each is a claim to verify against the code — not an order — with
    # a structured dispute channel (finding_dispositions) for the ones the agent
    # can refute, so a wrong finding is disputed rather than blindly implemented.
    # Story 26.2-003: a right finding the story cannot fix is needs_decision, so
    # the agent's reasoning parks the story instead of failing schema validation.
    return (
        f"Bugfix story {story.id}: {story.title}. Stage '{failed_stage}' failed.\n"
        f"Failure: {failure}\n"
        "Investigate the root cause BEFORE attempting any fix — no guard, retry, "
        "or patch until you can state what broke and why. Refuse the shortcuts: "
        "'the fix is obvious', 'just see if CI passes', 'retry budget is low'. "
        "Report it in root_cause (what broke and why — "
        "not a restatement of the symptom).\n"
        "Review findings are claims, not orders. If the failure carries review "
        "findings, process each with the reception sequence "
        "read → restate → verify → evaluate → respond → implement: verify the "
        "finding against the actual code BEFORE implementing it — never agree "
        "performatively. Implement a finding only once you have confirmed it; "
        "dispute — with concrete technical reasoning — any finding you can refute "
        "against the code. Report every finding's verdict in finding_dispositions "
        "(each an object: finding, disposition implemented|disputed|needs_decision, "
        "and reasoning — required when disputed or needs_decision). A disputed "
        "finding is surfaced, not silently dropped, and is never reported as fixed. "
        "Use needs_decision only for a finding you verified is right but this story "
        "cannot fix (e.g. it needs wiring no story owns); say in reasoning why it is "
        "right and why this story cannot fix it. The story then parks for FX's "
        "decision with no retry. It is never a way to skip a finding the story can "
        "fix.\n"
        "Classify (CODE_BUG/TEST_BUG/ENV_ISSUE), fix where possible. If you "
        "commit the fix, use this exact, conventional-commit-compliant message "
        f"— do not alter it:\n   {commit_header}\n"
        # Issue #527: the cellar responsive-layout story fixed the CSS correctly
        # and left ~12 tests asserting the old values, so the suite stayed red and
        # the loop could never turn the gate green. A fix is not done until the
        # tests coupled to it move with it, in the same commit.
        "A fix is incomplete until the tests coupled to it move with it: update "
        "every test whose assertions depend on the values, strings, selectors or "
        "behaviour you just changed, in the SAME commit as the fix — a code fix "
        "that leaves its coupled tests asserting the old values keeps the suite "
        "red and can never turn the gate green. Then re-run the project's FULL "
        "test suite (not the subset you touched, and not a single file) before "
        "reporting tests_passing: only a green full suite may report true.\n"
        # Story 35.5-001: a failure that is red on the base branch too is not the
        # fix's doing; name it so the controller can exclude it from the verdict.
        "If the suite still fails on a test that ALSO fails on the base branch in "
        "this same environment (check it there; do not assume), list every "
        "still-failing test in failing_tests and the ones that fail on the base "
        "branch too in baseline_failures — the controller judges tests_passing as "
        "'no NEW failures'. Omit both when the suite is green.\n"
        "Then emit the result block.\n"
        + _result_wrapper("bugfix-agent-response.schema.json")
    )


def render_envelope_reask_prompt(
    stage: str, story: Story, opts: BuildOptions, pr_number: int | None
) -> str:
    """Re-prompt the ``stage`` agent to emit ONLY its result block (Story 12.1-001).

    A missing/malformed result envelope usually means the agent finished the work
    but failed only to wrap it in the ``<<<RESULT_JSON>>>`` markers. This is a
    cheap, bounded **envelope-only re-ask**: it tells the agent the work is
    already done and asks it to inspect the current branch state and report the
    result block — explicitly NOT to redo the work or create new commits, so
    committed work is preserved (R10). It validates against the same stage schema
    as the original dispatch.
    """
    schema = AGENT_SCHEMAS[stage]
    pr_hint = f" (PR #{pr_number})" if pr_number is not None else ""
    return (
        f"You already completed the '{stage}' stage for story {story.id}: "
        f"{story.title}{pr_hint}, but your previous reply omitted or malformed "
        f"its {RESULT_START_MARKER} result block. This is an envelope-only re-ask.\n"
        "Do NOT redo the work or create new commits. Inspect the current state of "
        f"branch feature/{story.id} (git log/status, the open PR if any) and report "
        "what you already did as the result block below.\n"
        + _result_wrapper(schema)
    )


def render_commit_lint_reask_prompt(
    stage: str, story: Story, message: str, violations: list[str]
) -> str:
    """Re-prompt the ``stage`` agent to amend a commitlint-violating commit (12.2-002).

    The agent already committed compliant *code*; only the commit *message*
    breaks the repo's commitlint rules and would fail the commit-format CI job at
    PR time. This asks it to ``git commit --amend`` the HEAD commit on the story
    branch into a compliant header — explicitly NOT to change code or add new
    commits, so the work is preserved (R10) — then re-emit the ``stage`` result
    block with the amended ``commit_sha``. Used for any commit-authoring stage
    (build / coverage / bugfix), so the result block is validated against that
    stage's own schema.
    """
    bullets = "\n".join(f"  - {v}" for v in violations)
    return (
        f"The commit you authored on branch feature/{story.id} for the '{stage}' "
        f"stage of story {story.id}: {story.title} violates the repo's commitlint "
        "rules and will fail the commit-format CI job at PR time.\n\n"
        f"Current commit message:\n{message}\n\n"
        f"Violations:\n{bullets}\n\n"
        "Amend ONLY the commit message to be commitlint-compliant: "
        "`git commit --amend` the HEAD commit on the story branch into a "
        "conventional header (`type(scope): subject`) with a lower-case subject, "
        "a header of at most 72 characters, and an allowed type. Do NOT change any "
        f"code or create new commits. Then re-emit the '{stage}' result block with "
        "the amended commit_sha.\n"
        + _result_wrapper(AGENT_SCHEMAS[stage])
    )


# ---------------------------------------------------------------------------
# The state machine
# ---------------------------------------------------------------------------

# Stage pipeline. Coverage is conditionally skipped via --skip-coverage.
_STAGES = ("build", "coverage", "review", "merge")
# Issue #565: every stage name a snapshot may need to surface, in pipeline
# order. ``investigation`` (the `sdlc fix` pipeline's pre-build stage, see
# fix_issue.py) is the only entry outside ``_STAGES`` today; status_snapshot
# includes it only for runs that actually recorded it.
_CANONICAL_STAGE_ORDER = ("investigation",) + _STAGES


def _git_common_dir(start: Path) -> Path | None:
    """The git dir whose ``info/exclude`` governs ``start``, or None outside a repo.

    A filesystem walk first: most test ledgers live outside any repo and this
    runs on every ``Ledger.init()``, so no ``.git`` above ``start`` means no
    subprocess. Only when one is found does git decide (issue #835): a ``.git``
    directory holding just ``info/`` — or nothing — is not a repository, and
    trusting it let a run in ``/tmp`` turn every directory below into a fake
    checkout. ``rev-parse --git-common-dir`` also resolves a linked worktree
    (issue #739) to the shared git dir, the only one git reads
    ``info/exclude`` from.
    """
    if not any((d / ".git").exists() for d in (start, *start.parents)):
        return None
    try:
        proc = _git(start, "rev-parse", "--git-common-dir")
    except (OSError, subprocess.SubprocessError):
        return None
    common = proc.stdout.strip()
    if proc.returncode != 0 or not common:
        return None
    path = Path(common)
    return path if path.is_absolute() else (start / path).resolve()


def _ensure_repo_ignores(db_path: Path) -> None:
    """Keep the ledger files out of the target repo's ``git status`` (R9).

    Adds ``.sdlc-state.db*`` (covering the DB, its ``-shm``/``-wal`` sidecars, and
    the ``.sdlc-state.db.logs`` transcript dir) to the repo's
    ``.git/info/exclude`` — a *local* ignore that never modifies a tracked file,
    so the controller never dirties the repo it is building in. Runs from
    :meth:`Ledger.init` so every creator is covered (issue #739: it was wired
    into ``run_build`` only, and ``sdlc fix`` left ledgers untracked). A repo
    whose own rules already ignore the ledger is left untouched. Best-effort:
    silently does nothing when git does not recognise an enclosing repo, or
    cannot say whether the ledger is already ignored (issue #835).
    """
    pattern = ".sdlc-state.db*"
    try:
        db_path = Path(db_path).resolve()
        start = db_path.parent
        git_dir = _git_common_dir(start)
        if git_dir is None:
            return
        try:
            # Exit 0 = already ignored (by .gitignore or a prior exclude): nothing
            # to write. 1 = not ignored: write. Anything else (128: not a repo) =
            # git could not say, and a guess is how #835 seeded /tmp/.git.
            if _git(start, "check-ignore", "-q", db_path.name).returncode != 1:
                return
        except (OSError, subprocess.SubprocessError):
            return
        exclude = git_dir / "info" / "exclude"
        # No ``parents=True``: the git dir git just named must already exist.
        exclude.parent.mkdir(exist_ok=True)
        existing = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
        if pattern in existing.split():
            return
        with exclude.open("a", encoding="utf-8") as fh:
            if existing and not existing.endswith("\n"):
                fh.write("\n")
            fh.write(f"# sdlc ledger (auto-added)\n{pattern}\n")
    except OSError:
        pass


def _git(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """Run a git command in ``root``, capturing output (10s ceiling)."""
    return subprocess.run(
        ["git", "-C", str(root), *args],
        capture_output=True,
        text=True,
        timeout=10,
    )


# --- shared-checkout dirty-tree guard (issue #590) --------------------------
#
# Both `sdlc build` and `sdlc fix` open their run by telling an agent to run
# ``git fetch origin && git checkout -b <branch> <base>`` in the *shared* repo
# root (per-story worktrees are cut later, and a fix run never cuts one). On a
# dirty tree that checkout fails with git's own "commit your changes or stash
# them" hint, and the agent has been observed taking the hint: it runs a bare
# ``git stash`` to unblock itself. The controller neither creates nor tracks
# that stash, so nothing restores it — and when the run then dies (an unhandled
# exception, a kill, power loss) the user's uncommitted work is left in
# ``stash@{0}`` while ``git status`` reports a clean tree. The work is
# recoverable but undiscoverable, and one ``git stash clear`` from gone.
#
# The controller therefore refuses to start a run on a dirty shared checkout,
# before anything is dispatched: the user commits or stashes deliberately (and
# so knows where their work went), rather than an agent doing it invisibly.
# ``--allow-dirty`` is the explicit opt-out. Resumes are deliberately *not*
# gated: a resumed run legitimately re-enters a checkout its interrupted
# predecessor left dirty, so gating it would make resume impossible.

# At most this many paths are named individually in the refusal message; the
# rest are summarised as "+N more" so the line stays readable.
_DIRTY_TREE_MAX_LISTED = 10

# Where `make_render_view` (ledger_view.py) regenerates the markdown read-model
# on every run, without ever committing it. Issue #610: because that render is
# tracked, a successful run leaves it as the one dirty file in an otherwise
# clean tree — which then trips this very guard on the *next* invocation. The
# path is excluded from the guard rather than the guard being weakened
# generally; ledger_view.py imports this constant so the two can't drift.
_PROGRESS_VIEW_PATH = "docs/stories/.build-progress.md"


def dirty_tree_paths(root: Path) -> list[str]:
    """Tracked paths with uncommitted changes in ``root`` (issue #590).

    Untracked files are excluded (``--untracked-files=no``): they neither block
    ``git checkout -b`` nor land in a default ``git stash``, so counting them
    would refuse runs in any repo carrying scratch files. The controller's own
    ``_PROGRESS_VIEW_PATH`` render is excluded too (issue #610): it is
    regenerated, never committed, by every run, so counting it would make the
    controller refuse its own next invocation. Returns ``[]`` when the check
    cannot run at all (git missing, not a repo, timeout) — an un-inspectable
    tree degrades to today's behaviour rather than blocking every run.
    """
    try:
        res = _git(root, "status", "--porcelain", "--untracked-files=no")
    except (OSError, subprocess.SubprocessError):
        return []
    if res.returncode != 0:
        return []
    # Porcelain v1 lines are ``XY <path>`` — two status columns, a space, then
    # the path (a rename reads ``old -> new``, which is kept verbatim).
    paths = [line[3:].strip() for line in res.stdout.splitlines() if line.strip()]

    def _is_progress_view(path: str) -> bool:
        # A rename ("old -> new") is never expected for this path, but compare
        # against its new-side defensively rather than let it slip through.
        target = path.rsplit(" -> ", 1)[-1]
        return target == _PROGRESS_VIEW_PATH

    return [path for path in paths if not _is_progress_view(path)]


def _controller_owned(path: str) -> bool:
    """Whether ``path`` is churn the controller produces, not agent escape (#607).

    Two sources: the per-story worktrees (gitignored in a real repo, but listed
    by ``--untracked-files=all`` in one without the ignore rule) and the ledger
    render ``render_view`` regenerates between stories. ``_WORKTREE_SUBDIR`` is
    read at call time — it is defined further down this module.
    """
    target = path.rsplit(" -> ", 1)[-1].strip('"')
    if target == _PROGRESS_VIEW_PATH:
        return True
    return target.startswith("/".join(_WORKTREE_SUBDIR) + "/")


def primary_checkout_fingerprint(root: Path) -> str | None:
    """A digest of the operator's checkout state, for escape detection (#607).

    Worktree isolation is supposed to mean the primary checkout stays the
    operator's for the duration of a build. It held on paper and failed in
    practice: an agent `cd`'d into the primary checkout by absolute path, wrote
    the story there, then "corrected" itself with a destructive revert — which
    restores to *HEAD*, not to the operator's uncommitted state. Nothing
    surfaced above ``progress``, so the run carried on silently.

    This is the detector for that. Two `git` probes are folded into one digest:

    * ``status --porcelain --untracked-files=all`` — the *set* of dirty and
      untracked paths. Untracked files count here, deliberately unlike
      :func:`dirty_tree_paths`: an agent depositing new files in the operator's
      tree is precisely the escape being caught. It also catches the dangerous
      direction — an operator's edit *vanishing* from the set is a revert.
    * ``diff HEAD`` — tracked *content*, so overwriting an already-dirty file
      moves the digest too (a path-set comparison alone would miss it).

    Untracked *content* edits are the known gap: a scratch file's presence is
    covered, later edits to it are not. Closing that would mean hashing arbitrary
    untracked bytes on every story boundary, which is not worth the cost.

    Returns ``None`` when the tree cannot be inspected (git missing, not a repo)
    — the check then disables itself rather than accusing every story, matching
    :func:`dirty_tree_paths`'s degrade-to-permissive posture.
    """
    try:
        status = _git(root, "status", "--porcelain", "--untracked-files=all")
        diff = _git(root, "diff", "HEAD")
    except (OSError, subprocess.SubprocessError):
        return None
    if status.returncode != 0 or diff.returncode != 0:
        return None
    entries = sorted(
        line for line in status.stdout.splitlines()
        if line.strip() and not _controller_owned(line[3:])
    )
    payload = "\n".join(entries) + "\0" + diff.stdout
    return hashlib.sha256(payload.encode("utf-8", "surrogateescape")).hexdigest()


def _changed_primary_paths(root: Path) -> list[str]:
    """The dirty/untracked paths in ``root``, for naming them in the event (#607)."""
    try:
        res = _git(root, "status", "--porcelain", "--untracked-files=all")
    except (OSError, subprocess.SubprocessError):
        return []
    if res.returncode != 0:
        return []
    return [
        line[3:].strip() for line in res.stdout.splitlines()
        if line.strip() and not _controller_owned(line[3:])
    ]


def check_primary_checkout_unchanged(
    ledger: "Ledger",
    run_id: str,
    story_id: str,
    root: Path,
    baseline: str | None,
) -> bool:
    """Assert the operator's checkout is where the story left it (issue #607).

    Called at a story's close-out when it ran isolated in its own worktree, with
    the ``baseline`` fingerprint taken before its first agent was dispatched.
    Returns ``True`` when the checkout is untouched (or the check is disabled by
    a ``None`` baseline / un-inspectable tree), ``False`` when it moved.

    A mismatch is logged at ``error`` — the level is the point. #607's specific
    complaint was that the escape produced nothing above ``progress``, so it
    never reached ``sdlc status``.

    This function deliberately **does not** repair anything. Reverting the
    operator's tree is the data-loss step at the heart of the issue: a restore
    goes to HEAD, discarding whatever uncommitted work the operator had sitting
    there. Detection is the safe half; what to do about contamination is the
    operator's call.
    """
    if baseline is None:
        return True
    current = primary_checkout_fingerprint(root)
    if current is None or current == baseline:
        return True
    paths = _changed_primary_paths(root)
    if paths:
        listed = paths[:_DIRTY_TREE_MAX_LISTED]
        more = len(paths) - len(listed)
        detail = ", ".join(listed) + (f" (+{more} more)" if more > 0 else "")
        what = f"now dirty: {detail}"
    else:
        # The checkout moved yet nothing is dirty — it was *cleaned* during the
        # story. That is the destructive direction (#607's revert step) and the
        # one that eats uncommitted operator work, so it is called out by name
        # rather than reported as "no paths".
        what = (
            "the tree is now clean, so uncommitted work present at story start "
            "was reverted or discarded — check `git fsck --lost-found` and "
            "`git stash list`"
        )
    ledger.event_log(
        run_id, story_id, "error", "controller",
        f"primary checkout changed while {story_id} built in its own worktree "
        f"(issue #607): {what}. The controller changed nothing — inspect the "
        "tree before trusting this story's diff.",
    )
    return False


# The bracketed story's return value flows through `guard_primary_checkout`
# untouched — the guard observes, it never substitutes an outcome.
_T = TypeVar("_T")


def guard_primary_checkout(
    ledger: "Ledger",
    run_id: str,
    story_id: str,
    workdir: Path | None,
    run: Callable[[], _T],
) -> _T:
    """Run ``run()`` bracketed by the #607 primary-checkout escape check.

    ``workdir`` is the story's isolated worktree, or ``None`` when it builds in
    the shared root. Only an isolated story is bracketed: a shared-root story
    (``--sequential``, or a fake-dispatcher test) is *supposed* to edit the root,
    so fingerprinting it would report every legitimate build as an escape.

    The check runs in a ``finally`` so a story that raises still reports
    contamination — a crashed story is if anything more likely to have left the
    operator's tree dirty. The check never raises on its own account and never
    changes the story's outcome: it is a detector, and its whole contribution is
    an ``error``-level ledger event where previously there was silence.
    """
    root = Path.cwd()
    baseline = primary_checkout_fingerprint(root) if workdir is not None else None
    try:
        return run()
    finally:
        check_primary_checkout_unchanged(ledger, run_id, story_id, root, baseline)


# The ledger DB, its WAL/SHM siblings and its per-run logs dir all share this
# prefix and change on every stage, so they are never the operator's files.
_LEDGER_FILE_PREFIX = ".sdlc-state.db"


def _file_digest(path: Path) -> str | None:
    """sha256 of ``path``'s bytes (a symlink's target string), or None when absent."""
    try:
        if path.is_symlink():
            return "link:" + os.readlink(path)
        digest = hashlib.sha256()
        with path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return None


def operator_files_snapshot(root: Path) -> dict[str, str | None] | None:
    """The operator's uncommitted files at run start, path -> content digest (#685).

    ``sdlc fix`` runs every stage in the shared checkout, and ``--allow-dirty`` is
    a promise that the operator's pre-existing dirty and untracked files survive
    the run. Unlike :func:`primary_checkout_fingerprint` — whose whole-tree digest
    a build in the *same* checkout moves legitimately — this records each
    pre-existing path individually, so :func:`operator_files_damage` can name the
    exact file an agent deleted or rewrote while ignoring the fix's own changes.

    A tracked deletion (absent on disk) records ``None`` and is never checked.
    Returns ``None`` when the tree cannot be inspected (git missing, not a repo),
    which disables the check rather than accusing every stage.
    """
    try:
        res = _git(root, "status", "--porcelain", "--untracked-files=all")
    except (OSError, subprocess.SubprocessError):
        return None
    if res.returncode != 0:
        return None
    snapshot: dict[str, str | None] = {}
    for line in res.stdout.splitlines():
        if not line.strip() or _controller_owned(line[3:]):
            continue
        path = line[3:].rsplit(" -> ", 1)[-1].strip('"')
        if path.startswith(_LEDGER_FILE_PREFIX):
            continue
        snapshot[path] = _file_digest(root / path)
    return snapshot


def operator_files_damage(
    root: Path, snapshot: dict[str, str | None] | None
) -> list[str]:
    """The snapshotted operator files that were deleted or changed since (#685).

    Each entry reads ``"<path> (deleted)"`` or ``"<path> (modified)"``. Files that
    appeared after the snapshot are the fix's own work and are not reported. A
    ``None`` snapshot (un-inspectable tree at run start) reports nothing.
    """
    damage: list[str] = []
    for path, before in (snapshot or {}).items():
        if before is None:
            continue
        after = _file_digest(root / path)
        if after is None:
            damage.append(f"{path} (deleted)")
        elif after != before:
            damage.append(f"{path} (modified)")
    return damage


def format_dirty_tree(root: Path, paths: list[str], command: str) -> str:
    """The operator-facing refusal for a dirty shared checkout (issue #590)."""
    listed = paths[:_DIRTY_TREE_MAX_LISTED]
    more = len(paths) - len(listed)
    lines = [
        f"DIRTY_WORKING_TREE: {root} has {len(paths)} uncommitted change(s):",
        *(f"  - {path}" for path in listed),
    ]
    if more > 0:
        lines.append(f"  - (+{more} more)")
    lines.extend(
        [
            "",
            "Commit or stash them yourself before starting a run. The controller "
            "refuses to start here because the build agent, hit by a failed "
            "`git checkout -b`, has been seen stashing this work itself "
            "(issue #590) — a stash no run tracks, and one an unexpected exit "
            "strands while `git status` reports a clean tree.",
            f"Bypass with `{command} --allow-dirty` once you have decided the "
            "changes are safe to carry into the run.",
        ]
    )
    return "\n".join(lines)


def list_stashes(root: Path) -> list[tuple[str, str]]:
    """``(ref, subject)`` for every entry on ``root``'s stash stack (issue #590).

    ``ref`` is the addressable ``stash@{N}`` and ``subject`` its message, so a
    caller can print the exact ``git stash apply <ref>`` recovery command.
    Returns ``[]`` when the stack is empty *or* unreadable — this only ever feeds
    advisory reporting, so it must never raise.
    """
    try:
        res = _git(root, "stash", "list", "--format=%gd\t%gs")
    except (OSError, subprocess.SubprocessError):
        return []
    if res.returncode != 0:
        return []
    out: list[tuple[str, str]] = []
    for line in res.stdout.splitlines():
        if not line.strip():
            continue
        ref, _, subject = line.partition("\t")
        out.append((ref.strip(), subject.strip()))
    return out


def _sync_branch_to_remote(root: Path, branch: str) -> bool:
    """Fast-forward the local ``branch`` in ``root`` to ``origin/<branch>`` (issue #794).

    The merge agent pushes to the story branch when it absorbs drift; a bugfix
    worktree that still sits on the older head would then push non-fast-forward
    and park the story. Fetches the branch and fast-forwards only — a diverged
    local branch is left untouched (returns False), as is a branch with no
    remote counterpart; nothing is ever rewritten. True when the local head
    equals the remote head afterwards.
    """
    try:
        fetched = subprocess.run(
            ["git", "fetch", "origin", branch], cwd=root,
            capture_output=True, text=True, timeout=120,
        )
        if fetched.returncode != 0:
            return False
        if _git(root, "rev-parse", "--abbrev-ref", "HEAD").stdout.strip() != branch:
            return False
        ff = _git(root, "merge", "--ff-only", "FETCH_HEAD")
        return ff.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _git_push(root: Path, branch: str) -> subprocess.CompletedProcess[str]:
    """Push ``branch`` to ``origin`` from ``root`` (issue #527).

    Kept apart from :func:`_git` because a push is network-bound: the 10s ceiling
    there is sized for local plumbing, so this mirrors :func:`_open_story_cr`'s
    120s push instead. It is also the seam tests replace.
    """
    return subprocess.run(
        ["git", "push", "origin", branch],
        cwd=root, capture_output=True, text=True, timeout=120,
    )


def _push_bugfix_commit(
    story: Story,
    workdir: Path | None,
    ledger: Ledger,
    run_id: str,
    *,
    lease_sha: str | None = None,
) -> bool:
    """Push the story branch so the retried stage scores the *fixed* head (#527).

    The review packet is baked from the change request's remote diff
    (``adapter.cr_diff``), never from the local worktree — so a bugfix that
    commits without pushing leaves review re-scoring the stale remote head, and
    the loop burns every attempt on a diff that never changed. The only other
    push in this module is :func:`_open_story_cr`'s one-shot at CR-open time, so
    nothing else carries a mid-loop commit to the remote.

    Degrades to a no-op (True) when ``feature/<id>`` does not exist locally: the
    bugfix authored no branch commit, so there is nothing to publish. Returns
    False only on a real push failure — the caller then parks the story
    NEEDS_ATTENTION (work preserved on the branch, R10) rather than retrying the
    stage against a head that cannot have changed.
    """
    root = workdir or Path.cwd()
    branch = f"feature/{story.id}"
    try:
        exists = _git(root, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}")
        if exists.returncode != 0:
            return True
        # Story 35.5-001: a fix already pushed this round may since have been
        # amended by the commitlint re-ask; a lease on the sha we pushed lets
        # that amend land without ever clobbering anyone else's push.
        push = (
            _push_story_branch(root, branch, lease_sha=lease_sha)
            if lease_sha
            else _git_push(root, branch)
        )
    except (OSError, subprocess.SubprocessError) as exc:
        ledger.event_log(
            run_id, story.id, "error", "controller",
            f"bugfix commit push to origin/{branch} failed ({exc})",
        )
        return False
    if push.returncode != 0:
        ledger.event_log(
            run_id, story.id, "error", "controller",
            f"bugfix commit push to origin/{branch} failed: "
            f"{push.stderr.strip() or 'git push failed'}",
        )
        return False
    ledger.event_log(
        run_id, story.id, "info", "controller",
        f"bugfix commit pushed to origin/{branch} — the retried stage scores "
        "the fixed head",
    )
    return True


# --- Story 35.5-001: committed recovery work is pushed, never stranded -------


def _unpushed_commits(root: Path, branch: str) -> tuple[int, str]:
    """``(count, tip sha)`` of the commits on ``branch`` that are not on ``origin``.

    Counted against ``origin/<branch>`` when it is tracked, else against the base
    branch (a branch that was never pushed). ``(0, "")`` for nothing to push — and
    for any git failure or a missing branch, so a broken probe can only ever mean
    "do what happened before this story", never push something unexpected.
    """
    try:
        tip = _git(root, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}")
        if tip.returncode != 0:
            return 0, ""
        remote = f"refs/remotes/origin/{branch}"
        # Issue #938: an untracked branch is counted against origin's default
        # branch, not a possibly stale local main (which inflated the count).
        floor: str | None = (
            remote
            if _git(root, "rev-parse", "--verify", "--quiet", remote).returncode == 0
            else _origin_default_ref(root)
        )
        if floor is None or _git(root, "rev-parse", "--verify", "--quiet", floor).returncode != 0:
            floor = _base_ref(root)
        if floor is None:
            return 0, ""
        ahead = _git(root, "rev-list", "--count", f"{floor}..refs/heads/{branch}")
        count = int(ahead.stdout.strip()) if ahead.returncode == 0 else 0
    except (OSError, subprocess.SubprocessError, ValueError):
        return 0, ""
    return (count, tip.stdout.strip()) if count > 0 else (0, "")


def _local_branch_sha(root: Path, branch: str) -> str | None:
    """The sha the local ``branch`` points at, or ``None`` when it is unreadable."""
    try:
        res = _git(root, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}")
    except (OSError, subprocess.SubprocessError):
        return None
    return res.stdout.strip() or None if res.returncode == 0 else None


def _pushed_head_sha(root: Path, branch: str) -> str:
    """The head a bugfix push published; ``""`` (pushed, unreadable) when unknown.

    Issue #947: never ``None`` — that would read as "no push" and let the merge
    gate trust a stale pipeline status.
    """
    return _local_branch_sha(root, branch) or _remote_tracking_sha(root, branch) or ""


def _remote_tracking_sha(root: Path, branch: str) -> str | None:
    """The sha ``origin/<branch>`` last pointed at, or ``None`` when untracked."""
    try:
        res = _git(root, "rev-parse", "--verify", "--quiet", f"refs/remotes/origin/{branch}")
    except (OSError, subprocess.SubprocessError):
        return None
    return res.stdout.strip() or None if res.returncode == 0 else None


def _try_push_branch(
    root: Path, branch: str, *, lease_sha: str | None = None
) -> tuple[bool, str]:
    """:func:`_push_story_branch` that never raises: ``(ok, error text)``."""
    try:
        push = _push_story_branch(root, branch, lease_sha=lease_sha)
    except (OSError, subprocess.SubprocessError) as exc:
        return False, str(exc)
    if push.returncode == 0:
        return True, ""
    return False, push.stderr.strip() or "git push failed"


@dataclass(frozen=True)
class _PushedFix:
    """Recovery work that reached ``origin`` — what a parked story is read from."""

    sha: str
    ci_red: bool = False
    awaiting_ci: bool = False


def _park_note_label(
    sha: str, pr_number: int | None, ci_state: str | None, *, lead: str = "fix pushed"
) -> str:
    """The status row for a story parked on pushed work: ``fix pushed · awaiting CI · <sha> · PR #N``."""
    parts = [lead, ci_state, sha[:7], f"PR #{pr_number}" if pr_number else None]
    return " · ".join(p for p in parts if p)


def _record_park_note(
    ledger: Ledger, run_id: str, story_id: str, pr_number: int | None, fix: _PushedFix
) -> None:
    """Persist the parked story's status row as a ``park-note`` event (35.5-001)."""
    ci_state = "CI red" if fix.ci_red else "awaiting CI" if fix.awaiting_ci else None
    ledger.event_log(
        run_id, story_id, "info", "controller",
        _park_note_label(fix.sha, pr_number, ci_state), kind="park-note",
    )


def _string_list(value: Any) -> list[str] | None:
    """``value`` as a list of strings, or ``None`` when it is not one."""
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        return None
    return value


def _tests_green_after_baseline(
    data: dict[str, Any], ledger: Ledger, run_id: str, story_id: str
) -> bool:
    """The bugfix envelope's ``tests_passing`` verdict, net of baseline failures.

    A test the agent saw fail on the base branch in the same environment (a
    macOS-only bats failure) is not the fix's doing. With ``baseline_failures``
    and the full ``failing_tests`` list both reported, the verdict is "no *new*
    failure". Anything less (older agent, no enumeration, a non-FIXED round)
    leaves the reported verdict untouched.
    """
    reported = bool(data.get("tests_passing"))
    baseline = _string_list(data.get("baseline_failures")) or []
    if not baseline:
        return reported
    ledger.event_log(
        run_id, story_id, "info", "controller",
        f"bugfix baseline failure(s) also fail on the base branch and are excluded "
        f"from the tests_passing verdict: {', '.join(baseline)}",
    )
    if reported or data.get("fix_status") != "FIXED":
        return reported
    failing = _string_list(data.get("failing_tests")) or []
    return bool(failing) and set(failing) <= set(baseline)


def _preserve_unpushed_on_teardown(
    ledger: Ledger, run_id: str, story_id: str, root: Path, path: str
) -> bool:
    """Push a closing story's unpushed commits; False keeps the worktree (35.5-001).

    *Preserved* means on the remote: the #614 sandbox rule for every worker
    clone. A merged story (DONE) is skipped — its branch is gone by design and
    must not be resurrected. A rejected push keeps the worktree and names the sha.
    """
    if ledger.story_status(run_id, story_id) == "DONE":
        return True
    branch = f"feature/{story_id}"
    count, tip = _unpushed_commits(root, branch)
    if not count:
        return True
    ok, error = _try_push_branch(root, branch)
    if ok:
        ledger.event_log(
            run_id, story_id, "info", "controller",
            f"teardown: {count} unpushed commit(s) pushed to {branch} ({tip})",
        )
        return True
    ledger.event_log(
        run_id, story_id, "warn", "controller",
        f"teardown: {count} commit(s) on {branch} ({tip}) are not on origin and the "
        f"push failed ({error}); worktree kept at {path} so no commit is lost",
    )
    return False


def _base_ref(root: Path) -> str | None:
    """The branch to diff a story branch against: origin/HEAD → main → master."""
    head = _git(root, "symbolic-ref", "--quiet", "refs/remotes/origin/HEAD")
    if head.returncode == 0 and head.stdout.strip():
        # e.g. "refs/remotes/origin/main" → "origin/main"
        return head.stdout.strip().removeprefix("refs/remotes/")
    for candidate in ("main", "master"):
        if _git(root, "rev-parse", "--verify", "--quiet", f"refs/heads/{candidate}").returncode == 0:
            return candidate
    return None


def _origin_default_ref(root: Path) -> str:
    """The ``origin/<default-branch>`` ref a story branch is cut from (Story 23.2-001).

    Resolves the remote's default branch from ``origin/HEAD`` so a build on a
    GitLab target cuts ``feature/<id>`` from — and its MR targets — that project's
    default branch rather than a hardcoded ``main`` (AC3). Falls back to
    ``origin/main`` whenever ``origin/HEAD`` is unset or unresolvable, so a GitHub
    repo (and every prompt-rendering test) is byte-identical to today (AC2).
    """
    try:
        head = _git(root, "symbolic-ref", "--quiet", "refs/remotes/origin/HEAD")
    except (OSError, subprocess.SubprocessError):
        return "origin/main"
    if head.returncode == 0 and head.stdout.strip():
        # e.g. "refs/remotes/origin/develop" → "origin/develop"
        return head.stdout.strip().removeprefix("refs/remotes/")
    return "origin/main"


def _refresh_base_ref(root: Path) -> None:
    """Advance the local ``origin/*`` tracking refs before stories dispatch (#231).

    Story worktrees are created detached at :func:`_base_ref` — ``origin/main``
    when ``origin/HEAD`` is set. In a long parallel run, earlier stories merge and
    push to ``main`` while the run is still in flight, but the *local* ``origin/main``
    ref only moves when something fetches. Without this refresh, a story dispatched
    after an earlier merge would branch from the pre-merge tip — re-introducing the
    avoidable merge conflicts, stale sibling trees, and review noise of #231. A
    guarded ``git fetch origin`` before each submission batch pulls the ref up to
    the current remote tip so new worktrees branch from the latest merged state.

    Best-effort and never fatal (mirrors :func:`reconcile_run`'s fetch contract):
    offline — or any git/OS failure — degrades silently to the current local ref
    rather than aborting the run. Does **not** touch in-flight worktrees; it only
    moves the ref future :func:`create_story_worktree` calls read.
    """
    try:
        _git(root, "fetch", "origin")
    except (OSError, subprocess.SubprocessError):
        pass


def _reposition_head(root: Path) -> None:
    """Return the working dir to the base branch between stories (Story 12.4-001).

    The merge agent only returns HEAD to ``main`` on its success path; on a
    parked/blocked/conflict path it leaves the shared working dir on the story's
    ``feature/<id>`` branch. Repositioning HEAD onto the base before the next
    story keeps that single working dir honest. The target is the **local**
    branch (``main``/``master``) — :func:`_base_ref` yields the remote-tracking
    ref ``origin/main`` when ``origin/HEAD`` is set, and checking that out would
    leave a real run in *detached HEAD*; stripping the ``origin/`` prefix and
    landing on the local branch keeps HEAD on a branch. Only if no matching local
    branch exists does it fall back to the ref ``_base_ref`` returned. Best-effort
    and non-fatal: it only ``checkout``s an existing ref — it **never** deletes a
    feature branch or its commits (R10) — and swallows every git/OS error so it
    can never fail an otherwise-good run.
    """
    try:
        base = _base_ref(root)
        if base is None:
            return
        # Prefer the local branch over the remote-tracking ref so HEAD lands on a
        # branch rather than detached at ``origin/main``.
        target = base.removeprefix("origin/")
        local = _git(root, "rev-parse", "--verify", "--quiet", f"refs/heads/{target}")
        if local.returncode != 0:
            target = base  # no local branch — fall back (rare; may detach)
        _git(root, "checkout", target)
    except (OSError, subprocess.SubprocessError):
        pass


class WorktreeError(Exception):
    """A per-story git worktree could not be created (Story 17.2-001).

    Raised by :func:`create_story_worktree` when ``git worktree add`` fails (no
    repo, a colliding path, a detached base that cannot be resolved). The caller
    (:func:`_prepare_story_workdir`) treats it as recoverable: it logs the reason
    and falls back to the shared repo root, so a worktree problem never fails a
    build.
    """


# Per-story worktrees live under this directory, matching the agent-* convention
# the orphan-sweeper (`hooks/sweep-orphan-worktrees.sh`) and the worktree
# bootstrap hook (`hooks/forge-worktree-bootstrap.sh`) already key off, and it is
# gitignored (`.claude/worktrees/`) so the checkouts never show in git status.
_WORKTREE_SUBDIR = (".claude", "worktrees")


def _worktree_registered_paths(root: Path) -> set[Path]:
    """The resolved paths git currently tracks as live worktrees (Story 17.2-002).

    The single source of truth for "is this checkout in use right now": callers
    consult it before tearing a worktree down (so a peer story's in-flight
    checkout is never removed) and to decide whether a re-entered story can
    re-attach to its existing worktree rather than re-create it. Best-effort —
    outside a git repo, or if ``git worktree list`` fails, it returns an empty
    set rather than raising, so a degraded git never crashes the controller.
    """
    try:
        res = _git(root, "worktree", "list", "--porcelain")
    except (OSError, subprocess.SubprocessError):
        return set()
    if res.returncode != 0:
        return set()
    paths: set[Path] = set()
    for line in res.stdout.splitlines():
        if line.startswith("worktree "):
            paths.add(Path(line.removeprefix("worktree ")).resolve())
    return paths


def create_story_worktree(root: Path, story_id: str, run_id: str) -> Path:
    """Create (or deterministically re-attach) a story's git worktree, returning it.

    Story 17.2-001: the worktree lives at
    ``<root>/.claude/worktrees/agent-<run>-<story>`` so it matches the ``agent-*``
    orphan-sweeper and worktree-bootstrap conventions and stays out of git status.
    It is checked out **detached** at the base ref (``origin/main`` when set, else
    ``HEAD``) so the build agent cuts its own ``feature/<id>`` branch inside it
    exactly as on the shared-root path — concurrent stories therefore land on
    separate worktrees and separate branches over one shared object store, with no
    shared index or working-tree contention. Raises :class:`WorktreeError` when
    ``git worktree add`` fails so the caller can fall back to the shared root.

    Story 17.2-002 makes re-entry deterministic so a `resume` never trips the
    "already exists"/"already registered" `git worktree add` failure:

    * if the target path is **still a live registered worktree**, it is re-attached
      — returned as-is, preserving the in-flight branch and committed work; and
    * if a **stale directory** is left at the path (a crash that git no longer
      tracks), it is cleared and pruned before the fresh ``worktree add``.
    """
    worktrees_dir = root.joinpath(*_WORKTREE_SUBDIR)
    try:
        worktrees_dir.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise WorktreeError(f"could not create {worktrees_dir}: {exc}") from exc
    # A short run prefix keeps the directory unique across concurrent runs while
    # the story id keeps it human-legible and grep-able in `git worktree list`.
    short_run = run_id.split("-")[0]
    path = worktrees_dir / f"agent-{short_run}-{story_id}"
    # Resume re-attach (17.2-002): an already-live worktree at this exact path is
    # reused verbatim — re-adding it would fail, and recreating it would discard
    # the resumed story's in-flight work.
    if path.resolve() in _worktree_registered_paths(root):
        # Re-assert the lock on resume so a pre-fix (unlocked) checkout is still
        # protected from the Stop-hook reaper (#180); idempotent — a redundant
        # lock just returns non-zero, which we ignore.
        _lock_story_worktree(root, path, story_id, run_id)
        return path
    # A directory git no longer tracks (crash debris) would make `worktree add`
    # fail with "already exists"; clear it and prune the registry first so the
    # add below is deterministic.
    if path.exists():
        shutil.rmtree(path, ignore_errors=True)
        _git(root, "worktree", "prune")
    base = _base_ref(root) or "HEAD"
    try:
        res = _git(root, "worktree", "add", "--detach", "--force", str(path), base)
    except (OSError, subprocess.SubprocessError) as exc:
        raise WorktreeError(f"git worktree add failed: {exc}") from exc
    if res.returncode != 0:
        raise WorktreeError(
            f"git worktree add for {story_id} failed: {res.stderr.strip()}"
        )
    # Lock the worktree so the global Stop-hook reaper (hooks/worktree-gc.sh)
    # cannot force-remove it mid-build (#180). A story's feature branch is 0
    # commits ahead of main until the build agent commits late, so the reaper's
    # `git branch --merged main` lists it as "merged"; the lock is what marks it
    # as in-use. Best-effort — a lock failure must not abort the build.
    _lock_story_worktree(root, path, story_id, run_id)
    return path


# --- Issue #614: self-contained story clones for the container sandbox -------
#
# A linked worktree's ``.git`` is a file pointing into the primary ``.git``, so
# git only works inside it if the primary ``.git`` is visible too — and the
# sandbox must never mount it. A contained story therefore gets a standalone
# ``git clone --local --no-hardlinks`` instead: objects are copied, never
# hardlinked (a hardlinked object is the *same inode* as the primary's, so the
# contained agent could overwrite it) and there are no alternates back into the
# primary. ``origin`` keeps the real forge URL for the host-side push/merge
# stages, and its remote-tracking refs are copied from the primary right after
# the controller's own host-side ``git fetch origin``. The clone's ``.git`` is
# writable by the contained agent, yet the controller (and the host-side
# review/merge agents) later run git in it; :func:`reset_sandbox_clone_git`
# rebuilds its config and hooks from trusted state after every contained
# dispatch so nothing planted there ever executes on the host. The
# ``sandbox-`` prefix keeps it clear of the ``agent-*`` orphan sweeper, and
# living under ``_WORKTREE_SUBDIR`` keeps it out of the #607 fingerprint.
_SANDBOX_CLONE_PREFIX = "sandbox-"


def _git_slow(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    """``git`` with a clone/fetch-sized ceiling (the 10s :func:`_git` is too tight)."""
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, text=True, timeout=300,
    )


def is_sandbox_clone(path: Path | None) -> bool:
    """True when ``path`` is a self-contained story clone (its ``.git`` is a dir)."""
    return path is not None and (Path(path) / ".git").is_dir()


def create_story_sandbox_clone(root: Path, story_id: str, run_id: str) -> Path:
    """Create (or re-attach) a story's self-contained clone for the sandbox (#614).

    Detached at the same base :func:`create_story_worktree` would use, so the
    build agent cuts ``feature/<id>`` inside it without ever fetching. Carries
    the operator's git identity (the container has no ``~/.gitconfig``). A
    directory that is already a clone is re-attached verbatim so a resumed story
    keeps its in-flight commits. Raises :class:`WorktreeError` on any failure,
    after removing the partial clone.
    """
    worktrees_dir = root.joinpath(*_WORKTREE_SUBDIR)
    short_run = run_id.split("-")[0]
    path = worktrees_dir / f"{_SANDBOX_CLONE_PREFIX}{short_run}-{story_id}"
    if is_sandbox_clone(path):
        reset_sandbox_clone_git(root, path)
        return path
    try:
        worktrees_dir.mkdir(parents=True, exist_ok=True)
        if path.exists():
            shutil.rmtree(path, ignore_errors=True)
        base = _base_ref(root) or "HEAD"
        base_sha = _git(root, "rev-parse", "--verify", f"{base}^{{commit}}")
        if base_sha.returncode != 0:
            raise WorktreeError(f"cannot resolve base {base!r} for {story_id}")
        origin_url = _git(root, "remote", "get-url", "origin").stdout.strip()
        origin_head = _git(
            root, "symbolic-ref", "--quiet", "refs/remotes/origin/HEAD"
        ).stdout.strip()
        steps: list[tuple[Path, tuple[str, ...]]] = [
            (root, (
                "clone", "--local", "--no-hardlinks", "--no-checkout", "--quiet",
                str(root), str(path),
            )),
            # Drop the clone's view of the *primary's* branches as origin/*.
            (path, ("remote", "remove", "origin")),
        ]
        if origin_url:
            steps += [
                (path, ("remote", "add", "origin", origin_url)),
                # The primary's freshly-fetched origin/* refs, minus the symref.
                (path, (
                    "fetch", "--no-tags", "--quiet", str(root),
                    "+refs/remotes/origin/*:refs/remotes/origin/*",
                    "^refs/remotes/origin/HEAD",
                )),
            ]
        if origin_url and origin_head:
            steps.append((path, ("symbolic-ref", "refs/remotes/origin/HEAD", origin_head)))
        for key in ("user.name", "user.email"):
            value = _git(root, "config", "--get", key).stdout.strip()
            if value:
                steps.append((path, ("config", key, value)))
        # A story re-entered after its clone was torn down (build already DONE)
        # resumes on the branch the primary holds, not on a bare base.
        branch = f"feature/{story_id}"
        if _git(root, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}").returncode == 0:
            steps += [
                (path, ("fetch", "--no-tags", "--quiet", str(root),
                        f"+refs/heads/{branch}:refs/heads/{branch}")),
                (path, ("checkout", "--quiet", branch)),
            ]
        else:
            steps.append((path, ("checkout", "--quiet", "--detach", base_sha.stdout.strip())))
        for cwd, args in steps:
            res = _git_slow(cwd, *args)
            if res.returncode != 0:
                raise WorktreeError(
                    f"sandbox clone for {story_id} failed at `git {args[0]}`: "
                    f"{res.stderr.strip()}"
                )
    except (OSError, subprocess.SubprocessError, WorktreeError) as exc:
        shutil.rmtree(path, ignore_errors=True)
        if isinstance(exc, WorktreeError):
            raise
        raise WorktreeError(f"sandbox clone for {story_id} failed: {exc}") from exc
    return path


# Gitdir entries that make git read config, hooks or objects from somewhere
# other than the clone's own trusted files; none is ever created by the clone.
_SANDBOX_GITDIR_REDIRECTS = ("commondir", "config.worktree", "objects/info/alternates")


def _trusted_clone_config(root: Path) -> str:
    """The clone's ``.git/config``, rebuilt from the primary's trusted values only."""
    object_format = _git(root, "rev-parse", "--show-object-format").stdout.strip() or "sha1"
    lines = [
        "[core]",
        f"\trepositoryformatversion = {0 if object_format == 'sha1' else 1}",
        "\tbare = false",
        "\tlogallrefupdates = true",
    ]
    filemode = _git(root, "config", "--get", "core.filemode").stdout.strip()
    if filemode:
        lines.append(f"\tfilemode = {filemode}")
    if object_format != "sha1":
        lines += ["[extensions]", f"\tobjectformat = {object_format}"]
    origin_url = _git(root, "remote", "get-url", "origin").stdout.strip()
    if origin_url:
        lines += [
            '[remote "origin"]',
            f"\turl = {json.dumps(origin_url, ensure_ascii=False)}",
            "\tfetch = +refs/heads/*:refs/remotes/origin/*",
        ]
    identity = [
        (key, _git(root, "config", "--get", f"user.{key}").stdout.strip())
        for key in ("name", "email")
    ]
    if any(value for _, value in identity):
        lines.append("[user]")
        lines += [
            f"\t{key} = {json.dumps(value, ensure_ascii=False)}"
            for key, value in identity if value
        ]
    return "\n".join(lines) + "\n"


def reset_sandbox_clone_git(root: Path, clone: Path) -> None:
    """Rebuild a story clone's git config and hooks from trusted state (#614).

    The clone is mounted read-write into the container, ``.git`` included, so a
    contained agent can plant a hook, ``core.sshCommand``/``core.fsmonitor``/
    ``core.hooksPath``/``credential.helper``, an ``[include]`` or a
    ``commondir`` redirect — all of which would run on the *host* the next time
    the controller pushes from the clone or a host-side review/merge agent runs
    git there. This discards every such lever: ``.git/config`` is rewritten
    from the primary's trusted values, ``hooks/`` is emptied and the gitdir
    redirects are deleted. Refs, objects and the index (the agent's actual
    work) are untouched. A ``.git`` that is no longer a real directory (swapped
    for a symlink or a gitfile), or whose ``objects``/``refs`` became symlinks, is
    refused with :class:`SandboxUnavailableError`
    rather than trusted.
    """
    gitdir = Path(clone) / ".git"
    # A symlinked objects/ or refs/ would point host-side git at an arbitrary
    # host directory, so it is refused along with a swapped .git.
    if (
        gitdir.is_symlink() or not gitdir.is_dir()
        or any((gitdir / sub).is_symlink() for sub in ("objects", "refs"))
    ):
        raise SandboxUnavailableError(
            f"sandbox clone {clone} refused: its .git is no longer a plain "
            "directory, so host-side git there cannot be trusted"
        )
    try:
        config = gitdir / "config"
        tmp = gitdir / "config.sdlc-trusted"
        tmp.unlink(missing_ok=True)
        tmp.write_text(_trusted_clone_config(root), encoding="utf-8")
        os.replace(tmp, config)
        hooks = gitdir / "hooks"
        if hooks.is_symlink() or hooks.is_file():
            hooks.unlink()
        elif hooks.is_dir():
            shutil.rmtree(hooks)
        hooks.mkdir()
        for rel in _SANDBOX_GITDIR_REDIRECTS:
            target = gitdir / rel
            if target.is_symlink() or target.is_file():
                target.unlink()
            elif target.is_dir():
                shutil.rmtree(target)
    except (OSError, subprocess.SubprocessError) as exc:
        raise SandboxUnavailableError(
            f"sandbox clone {clone} refused: could not reset its git config/hooks ({exc})"
        ) from exc


def sync_sandbox_branch(root: Path, clone: Path, story_id: str) -> bool:
    """Fetch ``feature/<id>`` from a story clone back into the primary (#614).

    Runs on the host after every contained dispatch, so the primary sees the
    branch exactly as it would with a linked worktree (R10 artifact probes,
    reconcile, teardown). A clone with no such branch yet is a no-op success.
    Returns False — never raises — when the fetch fails (e.g. the operator has
    that branch checked out) or the clone's git cannot be reset to trusted state
    first, so the caller can keep the clone rather than lose unpushed commits.
    """
    branch = f"refs/heads/feature/{story_id}"
    try:
        reset_sandbox_clone_git(root, clone)
    except SandboxUnavailableError:
        return False
    try:
        if _git(clone, "rev-parse", "--verify", "--quiet", branch).returncode != 0:
            return True
        res = _git_slow(root, "fetch", "--no-tags", "--quiet", str(clone), f"+{branch}:{branch}")
    except (OSError, subprocess.SubprocessError):
        return False
    return res.returncode == 0


def _syncing_dispatch(dispatch: Callable[..., Any], root: Path, clone: Path, story_id: str):
    """Wrap ``dispatch`` so each call is followed by :func:`sync_sandbox_branch`.

    The clone's git is reset to trusted state first, and a clone that cannot be
    reset fails the stage loud (:class:`SandboxUnavailableError`) — the next
    host-side git in it (push, review, merge) must never meet a planted hook.
    """

    def run(*args: Any, **kwargs: Any) -> Any:
        try:
            return dispatch(*args, **kwargs)
        finally:
            reset_sandbox_clone_git(root, clone)
            sync_sandbox_branch(root, clone, story_id)

    return run


def _story_sandboxed(opts: "BuildOptions") -> bool:
    """Whether this run contains its writer stages (``--sandbox`` or ``$SDLC_SANDBOX``)."""
    return sandbox_enabled(True if opts.sandbox else None)


def _lock_story_worktree(root: Path, path: Path, story_id: str, run_id: str) -> None:
    """Lock a story worktree as in-use so the Stop-hook reaper spares it (#180).

    Best-effort and idempotent: re-locking an already-locked worktree returns
    non-zero, which is ignored, and any git/OS failure is swallowed so a lock
    problem never fails an otherwise-good build.
    """
    try:
        _git(
            root,
            "worktree",
            "lock",
            str(path),
            "--reason",
            f"sdlc run {run_id} story {story_id}",
        )
    except (OSError, subprocess.SubprocessError):
        pass


def remove_story_worktree(root: Path, path: Path) -> bool:
    """Remove one story's worktree on close-out, preserving its branch (Story 17.2-002).

    Reuses the merged-worktree removal semantics of ``hooks/worktree-gc.sh``:
    ``git worktree remove --force`` drops the working-tree checkout and its
    registration, then ``git worktree prune`` clears any dangling metadata. The
    story's ``feature/<id>`` branch and every commit on it are **never** touched —
    the branch/PR is the deliverable, so committed work survives the teardown
    (R10). ``--force`` only discards the worktree's own (expendable) working-tree
    state, not history.

    Best-effort and idempotent: removing a path git no longer tracks (a crash
    already cleaned it, or it was never created) is a no-op that still returns
    ``True``; only a genuine git/OS failure — e.g. not a repo — returns ``False``.
    Never raises, so close-out cannot fail an otherwise-good story.
    """
    try:
        if _git(root, "rev-parse", "--git-dir").returncode != 0:
            return False
        if path.resolve() in _worktree_registered_paths(root):
            # The controller locks its worktrees (#180); unlock before removing
            # since `git worktree remove --force` refuses a locked worktree.
            # Ignore unlock failures — an unlocked worktree returns non-zero.
            _git(root, "worktree", "unlock", str(path))
            _git(root, "worktree", "remove", "--force", str(path))
        # Belt-and-braces: a leftover directory git did not deregister is cleared
        # so the checkout never lingers on disk.
        if path.exists():
            shutil.rmtree(path, ignore_errors=True)
        _git(root, "worktree", "prune")
        return True
    except (OSError, subprocess.SubprocessError):
        return False


def _prepare_story_workdir(
    opts: "BuildOptions",
    story: "Story",
    ledger: "Ledger",
    run_id: str,
    *,
    real_run: bool,
) -> Path | None:
    """The cwd a story's agent should run in: a per-story worktree, or the root.

    Story 17.2-001: a real ``parallel`` run isolates each story in its own git
    worktree (created here and recorded on the story row) so concurrent agents
    never collide in the shared checkout. Returns ``None`` — meaning "reuse the
    repo root", today's behaviour — when:

    * the run has an effective concurrency of 1 — ``--sequential`` *or*
      ``--concurrency=1`` (Story 17.1-001): one story at a time cannot collide,
      so the shared root is kept for byte-for-byte back-compat. Keying off
      :func:`effective_concurrency` (not ``opts.sequential`` alone) is what makes
      a real ``--concurrency=1`` run behave identically to ``--sequential``;
    * this is not a real run (``real_run=False``, i.e. a test injected a fake
      dispatcher): the orchestration is exercised without touching the real repo;
    * worktree creation fails: it degrades to the shared root and logs the
      reason rather than failing the build (best-effort, never fatal).
    """
    if real_run and _story_sandboxed(opts):
        return _prepare_sandbox_clone(story, ledger, run_id)
    if effective_concurrency(opts) == 1 or not real_run:
        return None
    root = Path.cwd()
    try:
        path = create_story_worktree(root, story.id, run_id)
    except WorktreeError as exc:
        ledger.event_log(
            run_id, story.id, "warn", "controller",
            f"worktree isolation unavailable ({exc}); building in the repo root",
        )
        return None
    ledger.set_story_worktree(run_id, story.id, str(path))
    ledger.event_log(
        run_id, story.id, "info", "controller",
        f"isolated build worktree ready at {path}",
    )
    return path


def _prepare_sandbox_clone(story: "Story", ledger: "Ledger", run_id: str) -> Path | None:
    """The contained story's clone — at any concurrency, never the shared root (#614).

    The controller owns ``git fetch origin`` (on the host, with network) before
    the clone is cut, so the in-container agent never needs the forge. A failed
    fetch is a warning — the clone still branches from the last-fetched base. A
    failed clone is an ``error`` and returns ``None``; dispatch then refuses to
    contain the primary checkout, so the story fails loud instead of falling
    back to an uncontained host run.
    """
    root = Path.cwd()
    try:
        fetch = _git_slow(root, "fetch", "--quiet", "origin")
        fetch_err = "" if fetch.returncode == 0 else fetch.stderr.strip()
    except (OSError, subprocess.SubprocessError) as exc:
        fetch_err = str(exc)
    if fetch_err:
        ledger.event_log(
            run_id, story.id, "warn", "controller",
            f"sandbox: host-side `git fetch origin` failed ({fetch_err}); "
            "branching from the last-fetched base",
        )
    try:
        path = create_story_sandbox_clone(root, story.id, run_id)
    except WorktreeError as exc:
        ledger.event_log(
            run_id, story.id, "error", "controller",
            f"sandbox clone unavailable ({exc}); contained stages will refuse to "
            "run rather than fall back to the host",
        )
        return None
    ledger.set_story_worktree(run_id, story.id, str(path))
    ledger.event_log(
        run_id, story.id, "info", "controller",
        f"sandboxed story clone ready at {path} (build/coverage/bugfix run in a "
        "container with only this clone mounted and no network; a stage that "
        "needs the internet fails — there is no host fallback)",
    )
    return path


def _teardown_story_workdir(
    ledger: "Ledger",
    run_id: str,
    story_id: str,
    *,
    real_run: bool,
) -> None:
    """Remove a story's isolated worktree once it closes out (Story 17.2-002).

    Called when a story reaches a terminal outcome (DONE / FAILED /
    NEEDS_ATTENTION): its ``feature/<id>`` branch and PR are the deliverable and
    are preserved, while the now-idle worktree checkout is removed so a long
    parallel run never leaks ``agent-*`` worktrees on disk. Teardown is keyed by
    *this* story's recorded worktree path, so it can never race or remove a peer
    worker's in-flight checkout (AC2).

    A no-op when the story built in the shared root (NULL ``worktree_path`` —
    ``--sequential`` / fallback) or for a fake-dispatcher run that never touched
    the real repo. Best-effort and never fatal: a removal failure is logged, not
    raised, so close-out cannot fail an otherwise-good story. Resumable holds
    (rate-limit park, cost gate) deliberately do **not** call this — their
    worktree is kept so the re-entered story can continue in place.
    """
    if not real_run:
        return
    path = ledger.story_worktree(run_id, story_id)
    if not path:
        return
    # Issue #614: a sandbox clone holds the only local copy of unpushed
    # commits; if they cannot be fetched back to the primary, keep the clone.
    if is_sandbox_clone(Path(path)) and not sync_sandbox_branch(
        Path.cwd(), Path(path), story_id
    ):
        ledger.event_log(
            run_id, story_id, "warn", "controller",
            f"could not fetch feature/{story_id} back from sandbox clone {path}; "
            "clone kept so no commit is lost",
        )
        return
    # Story 35.5-001: "preserved" means on the remote. Commits only on this
    # machine are pushed first; a rejected push keeps the worktree.
    if not _preserve_unpushed_on_teardown(ledger, run_id, story_id, Path.cwd(), path):
        return
    if remove_story_worktree(Path.cwd(), Path(path)):
        ledger.event_log(
            run_id, story_id, "info", "controller",
            f"isolated build worktree torn down ({path}); branch/PR preserved",
        )
    else:
        ledger.event_log(
            run_id, story_id, "warn", "controller",
            f"could not remove worktree {path}; orphan-sweeper will reclaim it",
        )


def story_commit_exists(story_id: str, root: Path | None = None) -> bool:
    """Best-effort: True when ``feature/<story_id>`` holds a commit beyond the base.

    Lets the controller detect that an agent already committed the story even when
    its result block was unparseable, so the work is never discarded (R10).
    Returns False — never raises — when git is absent, there is no repo, or the
    branch does not exist (mirrors ``_ensure_repo_ignores`` defensiveness).
    """
    root = root or Path.cwd()
    branch = f"feature/{story_id}"
    try:
        if _git(root, "rev-parse", "--verify", "--quiet", f"refs/heads/{branch}").returncode != 0:
            return False
        base = _base_ref(root)
        if base is None:
            # No base to diff against, but the branch exists — treat as committed.
            return True
        out = _git(root, "rev-list", "--count", f"{base}..{branch}")
        count = out.stdout.strip()
        return out.returncode == 0 and count.isdigit() and int(count) > 0
    except (OSError, subprocess.SubprocessError):
        return False


def _stage_artifact_exists(
    stage: str,
    story_id: str,
    pr_number: int | None = None,
    root: Path | None = None,
) -> bool:
    """True when ``stage``'s expected git artifact for ``story_id`` actually exists.

    The deliverable differs by stage, so one uniform "did the work survive?"
    probe would misjudge one of them (#232):

    - ``build`` / ``coverage`` / ``review`` author a commit on ``feature/<id>``
      *ahead of base* — not necessarily merged — so :func:`story_commit_exists`
      is the right probe. A merged-to-main check would wrongly reject an honestly
      committed-but-unmerged branch here, so these stages deliberately never
      consult landing detection.
    - ``merge`` *lands* the work, so its artifact is a merged PR / commit present
      on base. Its existence is decided **solely** by reconcile's
      :func:`_detect_landing` (is-ancestor / git-cherry / gh-pr-merged /
      commit-tag) — the same detection a later ``sdlc reconcile`` uses, so the
      two paths agree. The branch-commit probe is deliberately NOT consulted for
      ``merge``: by the time the merge stage runs, ``feature/<id>`` always
      carries the earlier build/coverage/review commits, so
      :func:`story_commit_exists` is unconditionally true here and is *not*
      evidence the merge landed. Accepting it would mask an unlanded merge
      (conflict, ``gh`` failure) as recoverable instead of the honest FAILED.

    Best-effort and never raises: the underlying probes swallow git errors and
    degrade to "no artifact", preserving the conservative hard-FAILED path.
    """
    root = root or Path.cwd()
    if stage == "merge":
        # The merge artifact is a *landed* merge, not a branch commit (which is
        # always present here). Imported lazily: reconcile imports from build, so
        # a top-level import would be circular.
        from sdlc.reconcile import _detect_landing

        base = _base_ref(root)
        return _detect_landing(story_id, pr_number, base, root) is not None
    return story_commit_exists(story_id, root=root)


def _commit_message(ref: str, root: Path | None = None) -> str | None:
    """The full commit message of ``ref``'s tip, or ``None`` if unreadable.

    Used to lint an agent-authored commit against commitlint (Story 12.2-002).
    Returns ``None`` — never raises — when git is absent, there is no repo, or the
    ref does not exist, so a commit-lint check degrades to a no-op exactly like
    :func:`story_commit_exists`.
    """
    root = root or Path.cwd()
    try:
        out = _git(root, "log", "-1", "--format=%B", ref)
        if out.returncode != 0:
            return None
        return out.stdout.rstrip("\n")
    except (OSError, subprocess.SubprocessError):
        return None


def _registry_register(
    registry: Registry, run_id: str, scope: str, db_path: Path, total: int,
    repo: Path | None = None, *, completed: int = 0, started_at: str = "",
) -> None:
    """Register a starting (or resuming) run; swallow any cache IO error.

    ``repo`` is the checkout the run belongs to, defaulting to the process cwd —
    which is what ``run_build`` has always registered. ``run_fix`` passes its
    explicit ``root`` instead (Issue #545), so a fix driven against another
    checkout is discovered under that repo rather than wherever it was launched.

    ``completed``/``started_at`` default to a fresh run's 0/now. Issue #683:
    ``sdlc resume`` passes the run's already-accrued counts instead, so
    re-registering the record under the resuming process's own pid does not
    reset the dashboard's progress display back to 0. A ``started_at`` taken
    from the ledger arrives in SQLite's ``YYYY-MM-DD HH:MM:SS`` (UTC, no
    offset); it is normalised to the registry's ISO-8601 form so the dashboard,
    which sorts run rows by that string, keeps a resumed run in date order (a
    space sorts before ``T``, which sank run 60c2947e to 26th on 2026-09-30).
    """
    from sdlc.queue_client import _repo_origin, push_fleet_run

    try:
        root = str(Path(repo or Path.cwd()).resolve())
        record = RunRecord(
            run_id=run_id,
            repo=root,
            db=str(Path(db_path).resolve()),
            scope=scope,
            pid=os.getpid(),
            status="IN_PROGRESS",
            # registry stamps the start time when blank
            started_at=_registry_iso(started_at),
            total=total,
            completed=completed,
            worker=_registry_worker(),
            # Story 35.4-006: on the record, not only on this process's push. A
            # worker forwards the record on its start, beat and exit writes, and
            # one draining its own host's store hands its jobs no fleet to push to.
            origin=_repo_origin(root),
            controller_version=__version__,
        )
        registry.register(record)
    except OSError:
        # Nor is it pushed: the finish push reads the record back from this
        # file, so a fleet row the file lacks could never be closed.
        return
    # Story 35.4-001: the fleet gets the record too, but the local file above
    # stays authoritative — the push is best-effort and never fails the run.
    push_fleet_run(record)
    _supersede_stopped_runs(registry, record, Path(root))


def _supersede_stopped_runs(registry: Registry, record: RunRecord, root: Path) -> None:
    """Retire the stopped runs ``record`` took over, then push the marks (Story 35.5-012).

    Shared by build, fix and resume through :func:`_registry_register`. Best-effort
    like every registry write: a failure here costs the marks, never the run.
    """
    from sdlc.supersede import supersede_stopped_runs

    try:
        result = supersede_stopped_runs(registry, record, root=root)
    except Exception:  # noqa: BLE001 — the new run must start whatever the cache or scope parser says
        return
    for warning in result.warnings:
        print(warning, file=sys.stderr)
    _push_superseded_runs(registry, record.run_id)


def _registry_phase(registry: "Registry | None", run_id: str, phase: str) -> None:
    """Record ``run_id``'s phase in the local registry and push it to the fleet.

    Story 35.4-005: the push is what lets the fleet view show a remote run in
    ``preflight`` now rather than at the worker's next heartbeat. Best-effort,
    like every registry write. (:func:`_push_finished_run` pushes whatever the
    local record currently says, finished or not.)
    """
    if registry is None:
        return
    try:
        registry.set_phase(run_id, phase)
    except OSError:
        return
    _push_finished_run(registry, run_id)


def _registry_worker() -> str | None:
    """The fleet worker this run belongs to, or None when no fleet is in play.

    ``SDLC_WORKER`` (set by ``queue run --worker`` for the jobs it launches) wins;
    a bare ``sdlc build`` on a machine with a fleet queue configured is named for
    its short hostname, so the fleet view never shows a nameless run.
    """
    from sdlc.queue_client import QueueConfigError, fleet_worker_name, resolve_queue_url

    if os.environ.get(WORKER_ENV, "").strip():
        return os.environ[WORKER_ENV].strip()
    try:
        return fleet_worker_name() if resolve_queue_url() is not None else None
    except (QueueConfigError, OSError):  # a deleted cwd must not cost the local record
        return None


def _registry_iso(stamp: str) -> str:
    """``stamp`` as ISO-8601 with a UTC offset; blank and unparseable pass through.

    The ledger writes ``datetime('now')`` — ``YYYY-MM-DD HH:MM:SS`` in UTC with
    no offset — while the registry (and every ``sdlc build`` row) uses
    ``datetime.isoformat()``; the two must not be mixed in one sortable column.
    """
    if not stamp:
        return stamp
    try:
        parsed = datetime.fromisoformat(stamp.replace(" ", "T"))
    except ValueError:
        return stamp
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.isoformat()


def _registry_finish(
    registry: Registry, run_id: str, status: str, completed: int
) -> None:
    """Stamp a run terminal in the registry; swallow any cache IO error."""
    try:
        registry.mark_finished(run_id, status, completed=completed)
    except OSError:
        pass
    _push_finished_run(registry, run_id)


def _push_finished_run(registry: Registry, run_id: str) -> None:
    """Push a just-finished run's terminal record to the fleet (Story 35.4-001).

    Reads the record back from the local file — the authority — so the push says
    exactly what the worker's own registry now says. Best-effort, like the rest.
    """
    from sdlc.queue_client import push_fleet_run, resolve_queue_url

    try:
        if resolve_queue_url() is None:
            return  # no fleet: leave the local registry untouched by this path
        record = next((r for r in registry.records() if r.run_id == run_id), None)
    except Exception:  # noqa: BLE001 — a bad fleet config or unreadable cache must not fail a build
        return
    if record is not None:
        push_fleet_run(record)
    # Story 35.5-012: a mark an unreachable fleet missed rides this run's next push.
    _push_superseded_runs(registry, run_id)


def _push_superseded_runs(registry: Registry, run_id: str) -> None:
    """Push every record ``run_id`` superseded to the fleet; a no-op with none configured."""
    from sdlc.queue_client import push_fleet_run, resolve_queue_url

    try:
        if resolve_queue_url() is None:
            return
        marked = [r for r in registry.records() if r.superseded_by == run_id]
    except Exception:  # noqa: BLE001 — a bad fleet config or unreadable cache must not fail a build
        return
    for record in marked:
        push_fleet_run(record)


def _story_features(story: Story) -> dict[str, int | None]:
    """The Story 28.2-001 predictor features as ``story_upsert`` keyword args.

    A feature discovery could not compute is ``None`` (unknown) and persists as
    NULL, so the predictor treats it as missing rather than as a real low value.
    """
    return {
        "ac_count": story.ac_count,
        "dep_depth": story.dep_depth,
        "scope_proxy": story.scope_proxy,
    }


def persist_cohort_structure(
    ledger: Ledger, run_id: str, cohorts: list[list[Story]]
) -> None:
    """Persist each story's wave index + intra-queue deps (Story 11.2-007).

    Enumerates the :func:`compute_cohorts` result so a story's ``wave`` is its
    cohort position (stories sharing a wave run in parallel) and records only
    intra-queue dependency edges — matching ``compute_cohorts`` semantics, so a
    dependency on an already-merged (out-of-queue) story is dropped and the
    persisted structure reflects the actual runtime parallelism. Shared by
    ``run_build`` (Phase 2) and ``resume`` so both scheduling paths record
    identical waves for the same queue.
    """
    in_queue = {story.id for cohort in cohorts for story in cohort}
    for wave, cohort in enumerate(cohorts):
        for story in cohort:
            intra_deps = [dep for dep in story.dependencies if dep in in_queue]
            ledger.set_story_wave(run_id, story.id, wave, intra_deps)


def _filter_git_landed(
    buildable: list[Story], done_skips: list[Story], root: Path | None = None
) -> tuple[list[Story], list[Story]]:
    """Move git-landed stories out of ``buildable`` into ``done_skips`` (#227).

    Discovery decides ``Story.done`` from markdown status alone, so a story merged
    in a *prior* run whose markdown was never flipped to ``Status: Done`` is
    markdown-``done=False`` and lands in ``buildable`` — where re-executing it
    fails (the work is already on the base branch) and cascade-blocks every story
    that depends on it, forcing the scoped-build workaround. This pass treats such
    a story as done when its work is *git-landed* on the base branch, exactly as a
    later :func:`sdlc.reconcile.reconcile_run` would (so the two paths agree and
    the partition is idempotent with ``sdlc reconcile``). A landed story moved
    into ``done_skips`` stays out of the cohort DAG, so its dependents see it as a
    satisfied out-of-queue edge rather than a blocked in-queue one.

    Performance: only ``buildable`` stories are probed, and those are by
    construction the *non-markdown-done* set — a markdown-done story is already in
    ``done_skips`` and never reaches the git probe (the short-circuit #227
    requires). Each probe reuses reconcile's :func:`_detect_landing` with
    ``pr_number=None`` so ``gh`` is never shelled — a probe is a small bounded set
    of local git calls, run once per buildable story at schedule time. Best-effort
    and offline-safe: a missing base ref or any git error leaves the story in
    ``buildable``, degrading to today's markdown-only behaviour.
    """
    if not buildable:
        return buildable, done_skips
    root = root or Path.cwd()
    base = _base_ref(root)
    if base is None:
        return buildable, done_skips
    # reconcile imports from build, so a top-level import would be circular.
    from sdlc.reconcile import _detect_landing

    still_buildable: list[Story] = []
    landed: list[Story] = []
    for story in buildable:
        try:
            if _detect_landing(story.id, None, base, root) is not None:
                landed.append(story)
            else:
                still_buildable.append(story)
        except (OSError, subprocess.SubprocessError):
            still_buildable.append(story)
    return still_buildable, done_skips + landed


def _parked_story_conflicts(ledger: Ledger, buildable: list[Story]) -> list[dict]:
    """Queued stories a prior run parked on an open change request (issue #527).

    ``sdlc build`` skips a story only when its markdown says ``Status: Done`` or
    :func:`_filter_git_landed` sees its work on the base branch. A story a prior
    run left FAILED / NEEDS_ATTENTION satisfies neither, so a re-run re-cuts
    ``feature/<id>`` from the base ref and re-opens a CR — a non-fast-forward
    push over, and a duplicate CR beside, whatever (possibly hand-patched) state
    that branch already holds. Rather than rebuild it silently, the run refuses
    and names ``sdlc resume --run <full-run-id>``, which re-enters the story at
    its first non-DONE stage on the branch and CR it already has.

    Deliberately a guard-rail, not an auto-delegation: nothing here calls
    ``compute_resume_plan`` — the operator chooses resume or ``--rebuild``.
    """
    found = ledger.parked_story_runs([s.id for s in buildable])
    return [
        {"story_id": s.id, **found[s.id]} for s in buildable if s.id in found
    ]


def format_resume_required(conflicts: list[dict]) -> str:
    """The operator-facing message for a build blocked by parked stories (#527)."""
    noun = "story" if len(conflicts) == 1 else "stories"
    lines = [
        f"build refused: {len(conflicts)} queued {noun} already parked by a "
        "prior run with an open change request. Rebuilding would re-cut the "
        "branch and duplicate the change request, discarding any manual fix "
        "already on it.",
    ]
    for c in conflicts:
        lines.append(
            f"  - {c['story_id']}: {c['status']} in run {c['run_id']} "
            f"(CR #{c['pr_number']})"
        )
    runs = sorted({c["run_id"] for c in conflicts})
    lines.append("")
    lines.append("Resume each prior run at its first unfinished stage instead:")
    lines.extend(f"  sdlc resume --run {r}" for r in runs)
    lines.append(
        "The run id must be the FULL uuid — a shortened id silently reports "
        "\"nothing to resume\". Pass --rebuild to build these stories from "
        "scratch anyway."
    )
    return "\n".join(lines)


def _stamp_run_actor(
    ledger: Ledger, run_id: str, adapter: IssueHostAdapter | None
) -> str:
    """Stamp this run's actor from host identity (Story 22.5-001 AC1).

    The code host *is* the identity provider (`gh api user` / `glab` equivalent),
    so attribution needs no shared token. Best-effort and self-degrading: with no
    ``adapter`` (the host could not be determined) or when host auth is absent,
    the actor is :data:`~sdlc.identity.UNKNOWN_ACTOR` rather than a crash (AC3) —
    so a run is always attributed *something*. Returns the stamped actor.
    """
    from sdlc.identity import UNKNOWN_ACTOR, cache_actor

    if adapter is None:
        ledger.run_set_actor(run_id, UNKNOWN_ACTOR)
        return UNKNOWN_ACTOR
    # cache_actor resolves via the adapter's whoami and degrades to `unknown`
    # internally when host auth is missing, so this never raises on auth gaps.
    return cache_actor(ledger, run_id, adapter)


def run_build(
    opts: BuildOptions,
    *,
    queue: list[Story],
    ledger: Ledger,
    dispatcher: Dispatcher | None = None,
    preflight: Callable[[], bool] | None = None,
    render_view: Callable[[str], None] | None = None,
    registry: "Registry | None" = None,
    clock: Callable[[], float] | None = None,
    sleep_fn: Callable[[float], None] | None = None,
    root: Path | None = None,
    actor_adapter: "IssueHostAdapter | None" = None,
    dirty_check: Callable[[], list[str]] | None = None,
    rate_limit_probe: Callable[[], ProbeStatus] | None = None,
) -> BuildResult:
    """Run the build-stories orchestration deterministically.

    Phases: preflight → schedule (cohorts) → per-story 4-stage execution with a
    bounded bugfix loop → ledger close-out. Every stage transition is written to
    the ledger before the next stage begins, so a crash leaves a resumable
    state. Schema-invalid agent output is caught here and routed to the bugfix
    loop — the next stage never runs on garbage.

    ``dispatcher`` defaults to the real subprocess-backed
    :func:`sdlc.dispatch.dispatch_agent`. Tests inject a fake. ``preflight``
    defaults to running the detected test suite. ``render_view`` is an optional
    hook that regenerates the markdown progress view from the ledger. ``root``
    is the git project root the git-landed partition probe (#227) consults;
    it defaults to the cwd in production and lets tests point at a non-repo dir.

    ``dirty_check`` is the issue #590 shared-checkout guard's seam: it returns the
    tracked paths with uncommitted changes, and a non-empty result refuses the run
    before anything is dispatched. It defaults to the real git probe only on a
    *real* run — a run given an injected dispatcher launches no agent, so there is
    no shared checkout for one to stash behind the controller's back.

    ``rate_limit_probe`` (issue #727) is the live-API check an in-process
    rate-limit wait runs every poll chunk so an early limit reset resumes the run.
    It defaults to :func:`default_rate_limit_probe` only on a *real* run; an
    injected dispatcher gets no probe, so tests never shell out.
    """
    install_guard.arm()
    resolve_predict(opts, (root or Path.cwd()) / MODEL_ROUTING_OVERRIDE_FILENAME)
    dispatch = _resolve_dispatch(dispatcher, opts, dispatch_agent)
    preflight_failures: list[str] = []
    check_preflight = preflight or (
        lambda: default_preflight(
            timeout=opts.preflight_timeout, on_failure=preflight_failures.append
        )
    )
    check_dirty = dirty_check or (
        (lambda: dirty_tree_paths(root or Path.cwd()))
        if dispatcher is None
        else (lambda: [])
    )

    # --- Partition: shipped (Done) stories are skipped unless --rebuild ------
    if opts.rebuild:
        buildable, done_skips = queue, []
    else:
        buildable = [s for s in queue if not s.done]
        done_skips = [s for s in queue if s.done]
        # Markdown done-detection misses stories merged in a prior run whose
        # markdown was never flipped to Status: Done; treat those as done when
        # their work is git-landed so an epic re-run skips them instead of
        # rebuilding and cascade-blocking their dependents (#227). Only the
        # non-markdown-done `buildable` set is probed — markdown-done stories
        # already sit in `done_skips` and never trigger a git probe. ``root``
        # (default cwd) lets tests point the probe at a non-repo dir to stay
        # hermetic; production resolves git against the project root as before.
        buildable, done_skips = _filter_git_landed(buildable, done_skips, root)

    # --- Limit truncation (applies to the buildable set) ---------------------
    if opts.limit:
        buildable = truncate_queue(buildable, opts.limit)

    # --- Undenied host-auth routing guard (issue #654) -----------------------
    # `DENY_BASELINE` decorates only the argv the controller assembles itself, so
    # a registry harness rendering its own command template receives no deny
    # rules at all. Routing a host-auth role (merge, and by default review) there
    # gives an agent holding gh/glab credentials no secret/egress floor. FX's
    # decision was to refuse rather than shim: a wrapper-level path guard that
    # gives false confidence about .env/.ssh protection would be worse than the
    # documented gap. Refused here — before the dry-run return, preflight, the
    # ledger, and any dispatch — so nothing is written. The guard is pure
    # configuration, so a plan must fail the same way execution would (issue
    # #741: `harness.default: codex` passed --dry-run, then the real build
    # refused). `--allow-undenied` is the explicit opt-out and is instead
    # announced loudly below (see `_log_harness_preflight`).
    from sdlc.role_routing import undenied_host_auth_routes

    undenied = undenied_host_auth_routes(opts.harness_map)
    if undenied and not opts.allow_undenied:
        return BuildResult(undenied_host_auth=undenied, planned=len(buildable))

    # --- Dry run: report the buildable plan, dispatch nothing ----------------
    # A dry run is plan-only — it must not run the (possibly slow/failing)
    # preflight gate, so this returns before Phase 1.
    if opts.dry_run:
        return BuildResult(dry_run=True, planned=len(buildable))

    # --- Recursion guard (Story 12.1-002) ------------------------------------
    # When we are running inside another build's preflight test suite (the
    # SDLC_IN_TEST sentinel is set) AND this is a *real* run using the default
    # dispatcher and preflight (no injected fakes), short-circuit before the real
    # preflight subprocess: otherwise a project test that invoked `sdlc build`
    # bare would recurse into pytest-within-pytest and hang the parent run. Tests
    # that inject a fake dispatcher/preflight are exercising orchestration
    # deliberately, so they are never blocked — this guards only the side-effecting
    # real path, not unit coverage (AC3).
    if dispatcher is None and preflight is None and in_test_sentinel():
        return BuildResult(skipped_in_test=True, planned=len(buildable))

    # --- Parked-story guard-rail (issue #527) --------------------------------
    # A story a prior run left FAILED/NEEDS_ATTENTION on an open CR is invisible
    # to both done-skip filters, so a plain re-run would rebuild it from scratch
    # and collide with the branch/CR it already owns (and any manual fix on it).
    # Refuse before preflight burns a test run, and point at `sdlc resume`.
    # `--rebuild` is explicit operator intent and passes through unchanged.
    if not opts.rebuild:
        conflicts = _parked_story_conflicts(ledger, buildable)
        if conflicts:
            return BuildResult(resume_required=conflicts, planned=len(buildable))

    # --- Dirty shared-checkout guard (issue #590) ----------------------------
    # Refuse before preflight burns a test run, and — critically — before any
    # agent is dispatched into a checkout whose failed `git checkout -b` would
    # tempt it into an untracked `git stash`. Nothing is written yet (no run row,
    # no registry entry), so the user's uncommitted work stays exactly where they
    # left it. `--allow-dirty` is the explicit opt-out.
    if not opts.allow_dirty:
        dirty = check_dirty()
        if dirty:
            return BuildResult(dirty_tree=dirty, planned=len(buildable))

    # --- Malformed forge declaration guard (Story 30.1-001 AC3) --------------
    # The repo's `.sdlc-forge.yaml` decides which forge every CR open, status
    # announcement and merge gate below targets. A typo in it must be reported
    # *here* — before preflight burns a test run and before any run row exists —
    # rather than surfacing as a degraded CR open halfway through the queue.
    forge_error = _forge_declaration_error(root or Path.cwd())
    if forge_error:
        return BuildResult(forge_error=forge_error, planned=len(buildable))

    # --- Ledger bootstrap ----------------------------------------------------
    ledger.init()  # also excludes the ledger files from git status (R9)
    # Story 17.3-001: the label is derived from the worker cap the executor will
    # actually use, so `--concurrency=1` reports `serial` rather than lying.
    mode = authoritative_mode(opts)
    run_id = ledger.run_create(opts.scope, mode)
    teardown.bind_run(ledger, run_id, registry)
    # Story 22.5-001 AC1: stamp the run's actor from host identity, resolved once
    # per run. Best-effort and self-degrading — no adapter (host indeterminate)
    # or absent host auth yields `unknown`, never a crash (AC3).
    _stamp_run_actor(ledger, run_id, actor_adapter)
    ledger.set_total(run_id, len(buildable))
    # Announce the run in the host-level registry so a single dashboard can
    # discover it across repos (Story 11.2-001). Best-effort: a registry IO
    # failure must never fail an otherwise-good build.
    if registry is not None:
        _registry_register(registry, run_id, opts.scope, ledger.db_path, len(buildable))
    # Per-run transcript dir (next to the ledger; covered by the R9 ignore).
    logs_dir = Path(f"{ledger.db_path}.logs") / run_id
    ledger.event_log(
        run_id, "", "info", "controller", f"run started: scope={opts.scope} mode={mode}"
    )
    # Story 35.4-005: this run takes over any dead run of its scope whose gate never
    # passed (died in it, or came back red), so a later bare `sdlc resume` — or its
    # "failed with resumable stories" hint — cannot rebuild the scope under it.
    close_superseded_runs(ledger, run_id, opts.scope, registry)
    # Story 20.5-001: resolve and log the dispatch harness's capabilities so a
    # heterogeneous run is auditable and any mode downgrade is explicit. The
    # default slot is the built-in Claude harness (no probe, all capabilities),
    # so this is purely additive logging and never alters dispatch behaviour.
    _log_harness_preflight(ledger, run_id, mode, opts, undenied=undenied)
    # Story 30.1-001: resolve and log the run's effective forge (github/gitlab,
    # and any declared self-hosted instance) beside the harness routing line —
    # the `.sdlc-forge.yaml` analogue of the `harness routing:` precedent.
    _log_forge_preflight(ledger, run_id, root or Path.cwd(), opts)
    # Story 15.1-004: warn (never block) when the installed `sdlc` disagrees
    # with this checkout's declared controller version, beside the harness
    # routing line — the only prior tell was the dashboard's version badge.
    _log_controller_version_check(ledger, run_id, root or Path.cwd())
    # Issue #543: freeze the run's effective role->harness map on the run row, the
    # same resolve-once discipline Story 28.4-001 applies to models. The CLI has
    # already layered `--harness` > repo `.sdlc-harness.yaml` > registry `default:`
    # into `opts.harness_map`, so this captures what the run actually dispatches
    # with — and a resume replays it instead of reconstructing an empty map and
    # silently collapsing every remaining stage onto the built-in Claude harness.
    ledger.run_set_harness_routing(run_id, opts.harness_map)
    # Story 28.4-001: resolve the run's model routing **once**, freeze it on the
    # run row, and announce it before the first dispatch. Freezing the whole
    # resolved config (not just the profile name) is what makes a resume route
    # identically: a later edit to `.sdlc-model-routing.yaml` or a changed
    # `--model-<stage>` pin cannot reach this run. The banner makes the state
    # visible live (stderr) and post-hoc (a `routing` event), so routing can no
    # longer fail silent-and-expensive.
    # Story 34.1-002: prove the tier ids on this host first, so a substituted
    # (previous-generation) id is what the banner and every dispatch show.
    # Story 35.4-005: the probe is part of preflight (skipped with it) and can take
    # a minute, so the phase opens before it. The gate itself still runs only once
    # routing, config and story rows are recorded, which a resume of a run
    # interrupted in the gate replays.
    if not opts.skip_preflight:
        preflight_command = "preflight" if preflight else preflight_command_text()
        open_preflight_phase(ledger, run_id, preflight_command, registry)
    _probe_tier_models(ledger, run_id, opts)
    routing = _resolve_run_routing(opts)
    opts.model_routing_snapshot = routing
    ledger.run_set_routing(run_id, routing)
    _log_routing_banner(
        ledger, run_id, routing,
        unattended=len(buildable) > 1 or bool(opts.budget),
    )
    # Story 20.5-002: record any safe fallback the harness's capability gaps force
    # (parallel→serial, usage "unavailable", rate-limit backoff skipped) so a
    # degradation is auditable in the run summary, never silent. Empty (no-op) for
    # the built-in Claude harness, which has every capability.
    _record_degradations(ledger, run_id, mode, opts)
    try:  # best-effort lifecycle notification; never fail a build
        epic_name = buildable[0].epic_name if buildable else None
        subject = f"build {opts.scope}" + (f' "{epic_name}"' if epic_name else "")
        notify(
            "run_started", run=run_id, scope=opts.scope, mode=mode,
            repo=Path.cwd().name, subject=subject,
            detail=f"{len(buildable)} stories, {mode}",
        )
    except Exception:
        pass
    # Persist the run's options as an immutable config marker (read back by the
    # dashboard header). Kept as an event so no schema migration is needed.
    ledger.event_log(
        run_id, "", "info", "config",
        json.dumps({
            # Preflight now runs *after* this event (Story 35.4-005), so the gate's
            # own outcome lives in the run's `preflight` events; only the option
            # is frozen here, with the timeout a resume re-runs the gate under.
            "preflight": "skipped" if opts.skip_preflight else "pending",
            "preflight_timeout": opts.preflight_timeout,
            "skip_coverage": opts.skip_coverage,
            "coverage_threshold": opts.coverage_threshold,
            "mode": mode,
            # Story 17.1-001: persist the worker cap so a resume fans out a
            # cohort with the same effective concurrency the original run used.
            "concurrency": opts.concurrency,
            "rebuild": opts.rebuild,
            "limit": opts.limit,
            # Story 14.1-001: persist the budget so a resume re-enforces the same
            # ceiling (a paused run must not continue unbounded). Carried through
            # the accrual already in the ledger; `sdlc resume --budget` raises it.
            "budget": opts.budget,
            "budget_policy": opts.budget_policy,
            # Story 14.1-003: persist the rate-limit knobs so a resume of a
            # RATE_LIMITED run honours the same auto-wait cap and window budget.
            "rate_limit_max_wait_s": opts.rate_limit_max_wait_s,
            "window_budget": opts.window_budget,
            "window_s": opts.window_s,
            "rate_limit_threshold": opts.rate_limit_threshold,
            # Story 14.2-001: persist the model-routing profile + per-stage
            # overrides so a resume routes identically and the dashboard can show
            # which map a run used. "" / off keeps today's CLI-default behaviour.
            "model_profile": opts.model_profile,
            "model_overrides": opts.model_overrides,
            # Story 14.1-002: persist the per-stage cost-estimate threshold so a
            # resume **re-enforces** the same gate. Without this a resumed run
            # would rebuild opts with threshold=0 and silently dispatch a stage
            # the original run gated. `sdlc resume --cost-threshold` raises/clears
            # it to let a gated story proceed.
            "cost_estimate_threshold": opts.cost_estimate_threshold,
            # Story 14.1-002: persist `--auto` so a resumed run keeps the same
            # cost-gate posture. An auto run warns-and-proceeds over the threshold;
            # without this the resume would default to interactive and wrongly gate
            # stages the original auto run would have proceeded through.
            "auto": opts.auto,
            # Story 14.2-002: persist the thinking-token cap so a resume re-applies
            # the same MAX_THINKING_TOKENS bound and the dashboard can show it.
            # 0 keeps today's default thinking budget.
            "thinking_cap": opts.thinking_cap,
            # Story 13.4-002: persist the container-sandbox flag so a resumed run
            # keeps the same isolation posture (and the dashboard can show it).
            # False keeps the host path — unchanged for runs that predate this.
            "sandbox": opts.sandbox,
            # Story 28.2-002: persist the predictor flag so a resumed run keeps
            # predicting (and reconciling) rather than silently degrading to the
            # point-keyed estimate halfway through a run's story set.
            "predict": opts.predict,
            # Story 34.5-002: the repo this run built, so `sdlc routing calibrate`
            # can keep a pooled ledger to one origin. None: no origin remote.
            "origin": _run_origin(root or Path.cwd()),
        }),
    )
    # Record shipped stories as SKIPPED for the audit trail. They are NOT part of
    # the build and deliberately stay out of the cohort `status` map below, so a
    # buildable story that depends on a shipped one is treated as satisfied, not
    # blocked (R2/R4).
    # Story 28.2-001: every story row also carries the predictor features
    # discovery extracted (unknown ones stay NULL), so the ledger accumulates the
    # feature history the cost/rework predictor keys on — including for skipped
    # stories, whose spec is just as much a training row as a built one's.
    for story in done_skips:
        ledger.story_upsert(
            run_id, story.id, story.epic_id, story.title, story.priority,
            story.points, story.agent_type, "", None, "SKIPPED",
            **_story_features(story),
        )
        ledger.event_log(
            run_id, story.id, "info", "controller",
            "skipped: story already Done in epic (use --rebuild to force)",
        )
    for story in buildable:
        ledger.story_upsert(
            run_id, story.id, story.epic_id, story.title, story.priority,
            story.points, story.agent_type, "", None, "TODO",
            **_story_features(story),
        )

    cohorts = compute_cohorts(buildable)
    # Story 11.2-007: record each story's wave (cohort) index + intra-queue deps
    # at schedule time so the dashboard / `sdlc status` can show the run's
    # parallelism structure without re-reading the epic files. Done-skips stay
    # out of the cohorts (NULL wave) — they are not part of the build's DAG.
    persist_cohort_structure(ledger, run_id, cohorts)
    status: dict[str, str] = {s.id: "TODO" for s in buildable}

    # --- Phase 1: Preflight (real runs only) ---------------------------------
    # Story 35.4-005: a phase of the run, not a gate in front of it. The ledger
    # row and the registry/fleet record exist by now, so a long suite is visible
    # as `preflight: running` and a red one stamps this run FAILED with its
    # reason. Still strictly before any dispatch. The phase itself was opened
    # above, before the model probe; this runs its gate.
    if not opts.skip_preflight:
        failure = run_preflight_phase(
            ledger, run_id, check_preflight, preflight_failures,
            command=preflight_command,
            registry=registry, repo=(root or Path.cwd()).name,
            subject=f"build {opts.scope}", render_view=render_view, opened=True,
        )
        if failure is not None:
            return BuildResult(preflight_failed=True, run_id=run_id)

    # --- Phase 2: story dispatch ----------------------------------------------
    # Story 14.1-001: the budget gate is checked *before* dispatching each story
    # (the prior story's stages are already finished/committed, so R10 holds). A
    # crossed ceiling halts further dispatch and hands off to the policy-aware
    # close-out below — pause leaves the run resumable, abort stamps it terminal.
    # The pre-dispatch position means a resume of an already-over run dispatches
    # nothing and re-parks until the budget is raised.
    # Story 14.1-003: the rate-limit context owns the in-process auto-wait. A
    # reactive 429 (RateLimitError) or a proactive configured-window-budget
    # exhaustion pauses the run; within the auto-wait cap it waits and resumes the
    # same run, beyond it durably parks RATE_LIMITED for `sdlc resume`.
    # Seed the window baseline with any accrual already on the run (0 for a fresh
    # build; non-zero only in the degenerate re-run case) so the window measures
    # spend from now — see _make_rate_limit_context for why this matters on resume.
    rl_ctx = _make_rate_limit_context(
        opts, clock=clock, sleep_fn=sleep_fn,
        baseline=ledger.run_usage_totals(run_id)["tokens"],
        # Issue #727: probe during an in-process wait so an early limit reset
        # resumes the run. An injected dispatcher (tests) must never shell out.
        probe=rate_limit_probe or (
            default_rate_limit_probe if dispatcher is None else None
        ),
    )
    # Story 28.2-002: note a disabled predictor once here, before any story runs.
    _log_predictor_posture(ledger, run_id, opts)
    # Story 28.3-002: project the batch's predicted cost once, up front — the
    # summed forecast the budget gate's projected-remaining flag and the
    # window-fit report read. Empty/None when the predictor is off, no consumer
    # is configured, or no story yields a usable prediction (fallback logged).
    batch_predictions, batch_projection = _plan_batch(ledger, run_id, buildable, opts)
    projection_flagged = batch_projection is None  # nothing to flag when unusable
    budget_stopped = False
    rate_limit_park: _StoryRunOutcome | None = None
    cost_gated: _CostGatePause | None = None

    # Story 17.1-001: drive one ready story through its isolated worktree and the
    # full build→coverage→review→merge sequence. Shared verbatim by the serial
    # and parallel paths so the two can never diverge in how a story is run — only
    # in how many run at once.
    def _run_one(story: Story) -> _StoryRunOutcome:
        def _drive() -> _StoryRunOutcome:
            # Story 17.2-001: isolate a real parallel story in its own git worktree
            # so concurrent agents never collide in the shared checkout (None
            # reuses the root for --sequential / fakes / on creation failure).
            workdir = _prepare_story_workdir(
                opts, story, ledger, run_id, real_run=dispatcher is None
            )
            # Issue #607: bracket the story so an agent that escapes its worktree
            # into the operator's checkout is caught at close-out (see
            # :func:`guard_primary_checkout`).
            return guard_primary_checkout(
                ledger, run_id, story.id, workdir,
                lambda: _run_story_rate_limited(
                    rl_ctx, story, ledger, run_id, dispatch, logs_dir, workdir=workdir,
                ),
            )

        return _park_on_reinstall(ledger, run_id, story.id, _drive)

    # Story 19.2-002: credit a parallel story's terminal status the instant its
    # worker finishes — before the scheduler applies the outcome — so
    # status_snapshot's derived done/total counts (and the dashboard's top bar)
    # move live as each story completes. The scheduler's outcome application
    # re-applies the same status as part of its
    # control-flow bookkeeping; set_story_status is a by-value UPDATE on the
    # single story row, so the repeat write can never double-count, keeping the
    # barrier finalize idempotent. Serial mode never routes through here.
    def _credit_terminal(story: Story, outcome_status: str) -> None:
        ledger.set_story_status(run_id, story.id, outcome_status)
        # Story 22.4-002: announce a parked terminal status (NEEDS_ATTENTION etc.)
        # on the story's issue — best-effort, a no-op for DONE / unmapped stories.
        build_issue.announce_terminal(ledger, story.id, outcome_status)

    workers = effective_concurrency(opts)

    # Statuses that make a dependent ineligible: the dependency's work did not
    # cleanly land. NEEDS_ATTENTION counts as not-done: the dependency's work is
    # committed but unmerged (parked for manual push/MR or a commit-message fix),
    # so a dependent built on top of it would race incomplete work — block it
    # like any other non-DONE dependency.
    dep_blocking = {"FAILED", "BLOCKED", "SKIPPED", "NEEDS_ATTENTION", "AWAITING_APPROVAL"}

    if workers == 1:
        # --- Serial path (--sequential / --concurrency=1) ---------------------
        # Byte-for-byte today's one-at-a-time behaviour (17.1-001 AC3, preserved
        # by 24.1-001 AC5): stories run in cohort order, the budget gate is
        # re-checked before *every* story, and a park/gate breaks the loop.
        for story in (s for cohort in cohorts for s in cohort):
            if _budget_exceeded(ledger, run_id, opts.budget):
                budget_stopped = True
                break
            # Story 28.3-002: the projected view of the same ceiling — accrued
            # plus summed predictions for the stories still TODO — flags a run
            # heading for the budget before the accrued-only gate would.
            if not projection_flagged:
                projection_flagged = _flag_budget_projection(
                    ledger, run_id, opts,
                    [s for s in buildable if status.get(s.id) == "TODO"],
                    batch_predictions, batch_projection,
                )
            # A story whose dependency did not cleanly finish cannot proceed.
            blocked_by = [
                dep for dep in story.dependencies if status.get(dep) in dep_blocking
            ]
            if blocked_by:
                status[story.id] = "BLOCKED"
                ledger.set_story_status(run_id, story.id, "BLOCKED")
                ledger.event_log(
                    run_id,
                    story.id,
                    "warn",
                    "controller",
                    f"blocked: dependency not done ({', '.join(blocked_by)})",
                )
                continue

            try:
                sr = _run_one(story)
            except _CostGatePause as gate:
                # Story 14.1-002: the interactive cost gate halted a stage.
                # Park the story NEEDS_ATTENTION but leave the run resumable.
                status[story.id] = "NEEDS_ATTENTION"
                ledger.set_story_status(run_id, story.id, "NEEDS_ATTENTION")
                cost_gated = gate
                break
            if sr.parked:
                # Reset is beyond the auto-wait cap: leave the in-flight story
                # RATE_LIMITED (resumable, distinct from NEEDS_ATTENTION) and
                # hand off to the durable park close-out below.
                status[story.id] = "RATE_LIMITED"
                ledger.set_story_status(run_id, story.id, "RATE_LIMITED")
                rate_limit_park = sr
                break
            outcome = sr.status or "FAILED"  # non-parked always carries a status
            status[story.id] = outcome
            ledger.set_story_status(run_id, story.id, outcome)
            # Story 22.4-002: mirror a parked terminal status onto the issue
            # (best-effort; no-op for DONE / unmapped stories).
            build_issue.announce_terminal(ledger, story.id, outcome)
            if outcome == "FAILED":
                try:  # best-effort; terminal FAILED only (no bugfix-retry noise)
                    notify("story_failed", run=run_id, story_id=story.id, subject=story.title)
                except Exception:
                    pass
            # Story 17.2-002: a terminal story closes out — remove its isolated
            # worktree (branch/PR preserved). Resumable holds above `break`d out
            # first, so they keep their worktree for re-entry.
            _teardown_story_workdir(
                ledger, run_id, story.id, real_run=dispatcher is None
            )

            # Story 12.4-001: reposition HEAD back to the base between stories
            # so a parked/blocked story's feature branch (the merge agent only
            # returns to main on its success path) is never the base the next
            # story's branch stacks on. Real runs only — injected fakes operate
            # on the test's cwd and must not touch the real repo, exactly like
            # the close-out reconcile guard below. Best-effort, never fatal.
            if dispatcher is None:
                _reposition_head(Path.cwd())
    else:
        # --- Parallel path: continuous ready-queue dispatch (Story 24.1-001) --
        # Retires the Epic-17 cohort barrier: a story is submitted the moment its
        # own dependencies are DONE (or out-of-queue), regardless of wave, so a
        # ready story never idles behind an unrelated slow or parked sibling.
        # `compute_cohorts` above still feeds the dashboard's wave view via
        # persist_cohort_structure; it no longer gates execution.

        def _triage(story: Story) -> str:
            # Dependency-block check stays *before* dispatch (17.1-001 AC4): a
            # story whose dep did not cleanly finish is marked BLOCKED and never
            # submitted; one whose dep is still pending/in-flight is held and
            # re-evaluated on each completion.
            blocked_by = [
                dep for dep in story.dependencies if status.get(dep) in dep_blocking
            ]
            if blocked_by:
                status[story.id] = "BLOCKED"
                ledger.set_story_status(run_id, story.id, "BLOCKED")
                ledger.event_log(
                    run_id, story.id, "warn", "controller",
                    f"blocked: dependency not done ({', '.join(blocked_by)})",
                )
                return "drop"
            if any(dep in status and status[dep] != "DONE" for dep in story.dependencies):
                return "hold"
            return "ready"

        def _check_projection() -> None:
            # Story 28.3-002 / issue #539: re-check the projected ceiling.
            #
            # Called both before each submission (_budget_gate) and after each
            # completion (_apply). A submission-only check can miss a run that
            # only crosses the ceiling once an in-flight sibling's usage lands
            # — once the last story is submitted there is no further
            # submission event left to catch up, so a pessimistic snapshot at
            # that last pre-dispatch check would silently never be revisited.
            # Re-checking on every completion closes that gap: accrued always
            # reflects this story's real usage there, and by the final
            # completion `pending` is empty, so the check degrades to
            # accrued-alone — guaranteed to fire if the run really did cross
            # the ceiling. Idempotent (latches once) and best-effort, like the
            # flag itself.
            nonlocal projection_flagged
            if not projection_flagged:
                projection_flagged = _flag_budget_projection(
                    ledger, run_id, opts,
                    [s for s in buildable if status.get(s.id) == "TODO"],
                    batch_predictions, batch_projection,
                )

        def _budget_gate(story: Story) -> bool:
            # Story 14.1-001: with no barrier bounding mid-cohort spend, the
            # ceiling is re-checked before *each* submission instead of once per
            # cohort — the scheduler thread owns dispatch, so the continuous
            # path can afford the per-story check the pool could not interleave.
            nonlocal budget_stopped
            if _budget_exceeded(ledger, run_id, opts.budget):
                budget_stopped = True
                return False
            # Story 28.3-002: same projected-ceiling flag as the serial path,
            # checked on the scheduler thread before each submission.
            _check_projection()
            return True

        def _refresh_base() -> None:
            # Story #231: refresh origin/main before new worktrees are cut so
            # they branch from the latest merged state, not the main captured at
            # run start. Earlier stories merge and push during a long run, so
            # without this a later story would build against a stale base —
            # avoidable conflicts and missing just-merged sibling changes. Real
            # runs only (injected fakes must not touch the real repo, like the
            # close-out reconcile/reposition guards); guarded and best-effort —
            # offline degrades to the current local ref. This moves only the ref
            # future create_story_worktree calls read; in-flight worktrees are
            # never rebased.
            if dispatcher is None:
                _refresh_base_ref(Path.cwd())

        def _apply(result: _StoryDispatch) -> bool:
            # Outcomes are applied on the scheduler thread, in ascending story
            # id per completion batch, so the end state stays deterministic.
            nonlocal cost_gated, rate_limit_park
            story = result.story
            if result.cost_gate is not None:
                status[story.id] = "NEEDS_ATTENTION"
                ledger.set_story_status(run_id, story.id, "NEEDS_ATTENTION")
                if cost_gated is None:  # first gate applied wins
                    cost_gated = result.cost_gate
                _check_projection()
                return False  # deliberate run pause — drain in-flight, submit nothing
            if result.error is not None:
                # Failure isolation (AC4): an unexpected raise is recorded FAILED
                # for this story; its in-flight peers run to completion.
                status[story.id] = "FAILED"
                ledger.set_story_status(run_id, story.id, "FAILED")
                ledger.event_log(
                    run_id, story.id, "error", "controller",
                    f"story raised during concurrent execution: {result.error}",
                )
                try:
                    notify("story_failed", run=run_id, story_id=story.id, subject=story.title)
                except Exception:
                    pass
                # Story 17.2-002: failure isolation still closes the story out —
                # tear its worktree down (committed work stays on its branch).
                _teardown_story_workdir(
                    ledger, run_id, story.id, real_run=dispatcher is None
                )
                _check_projection()
                return True
            sr = result.outcome
            assert sr is not None  # exactly one of outcome/cost_gate/error is set
            if sr.parked:
                status[story.id] = "RATE_LIMITED"
                ledger.set_story_status(run_id, story.id, "RATE_LIMITED")
                if rate_limit_park is None:  # first park applied wins
                    rate_limit_park = sr
                _check_projection()
                return False  # run-level park — drain in-flight, submit nothing
            outcome = sr.status or "FAILED"
            status[story.id] = outcome
            ledger.set_story_status(run_id, story.id, outcome)
            if outcome == "FAILED":
                try:
                    notify("story_failed", run=run_id, story_id=story.id, subject=story.title)
                except Exception:
                    pass
            # Story 17.2-002: terminal story → remove its isolated worktree
            # (applied on the scheduler thread, so this never races a live
            # worker); parked holds returned above keep theirs for re-entry.
            _teardown_story_workdir(
                ledger, run_id, story.id, real_run=dispatcher is None
            )
            # Story 28.3-002 / issue #539: re-check right after this story's
            # real usage lands — see _check_projection for why the pre-dispatch
            # check alone can miss a run that only crosses the ceiling once an
            # in-flight sibling's usage is applied after the last submission.
            _check_projection()
            return True

        _dispatch_ready_queue(
            [story for cohort in cohorts for story in cohort],
            max_workers=workers,
            run_one=_run_one,
            triage=_triage,
            before_dispatch=_budget_gate,
            before_batch=_refresh_base,
            on_result=_apply,
            on_terminal=_credit_terminal,
        )

        # Reposition HEAD once after the scheduler drains (real runs only). Each
        # concurrent story committed in its own worktree, so the shared root only
        # needs returning to base once dispatch is over.
        if dispatcher is None:
            _reposition_head(Path.cwd())

    # Story 14.1-003: a rate-limit park (reset beyond the auto-wait cap) skips the
    # terminal close-out in favour of a durable RATE_LIMITED handoff — resumable,
    # never terminal, distinct from NEEDS_ATTENTION. Committed work is untouched.
    if rate_limit_park is not None:
        return _rate_limit_close_out(
            opts, ledger, run_id, status, done_skips, buildable,
            rate_limit_park, rl_ctx.clock(), render_view,
        )

    # Story 14.1-001: a crossed budget ceiling skips the normal close-out (which
    # would stamp a terminal status and run reconcile network I/O) in favour of a
    # policy-aware handoff: pause keeps the run IN_PROGRESS (resumable), abort
    # stamps it ABORTED. Committed work from finished stories is untouched (R10).
    if budget_stopped:
        return _budget_close_out(
            opts, ledger, run_id, status, done_skips, buildable,
            registry, render_view,
        )

    # Story 14.1-002: the interactive cost gate paused the run. Like a budget
    # pause, leave it IN_PROGRESS (resumable) instead of stamping a terminal —
    # `sdlc resume --cost-threshold` raises the gate to continue.
    if cost_gated is not None:
        return _cost_gate_close_out(
            opts, ledger, run_id, status, done_skips, buildable,
            cost_gated, render_view,
        )

    # Story 28.3-002: the run finished normally — reconcile the batch's projected
    # window fit against the actual accrual (only when a window plan was made).
    _reconcile_batch_plan(ledger, run_id, opts, batch_projection)

    # --- Phase 3: close out via the shared finalize helper (12.3-004) --------
    # finalize_run runs reconciliation against origin/main (real runs only, hence
    # the dispatcher-None gate), recomputes the tally — folding in the shipped
    # `done_skips` skipped before the loop — logs the finish event, stamps the run
    # terminal, and finishes the registry. The identical close-out is shared with
    # `run_resume` so the two paths can never diverge.
    outcome = finalize_run(
        ledger,
        run_id,
        status,
        reconcile=dispatcher is None,
        root=Path.cwd(),
        registry=registry,
        extra_skipped=len(done_skips),
        finish_label="run finished",
        render_view=render_view,
        subject=f"build {opts.scope}",
    )

    # The returned per-story map includes the shipped skips for visibility,
    # even though they were kept out of the cohort `status` used for blocking.
    story_status = {s.id: "SKIPPED" for s in done_skips}
    story_status.update(status)
    return BuildResult(
        completed=outcome.completed,
        failed=outcome.failed,
        skipped=outcome.skipped,
        blocked=outcome.blocked,
        needs_attention=outcome.needs_attention,
        awaiting_approval=outcome.awaiting_approval,
        planned=len(buildable),
        run_id=run_id,
        story_status=story_status,
    )


def apply_budget_stop(
    ledger: "Ledger",
    run_id: str,
    budget: int,
    budget_policy: str,
    completed: int,
    *,
    registry: "Registry | None" = None,
) -> dict:
    """Record a budget-gate stop and apply the policy (Story 14.1-001).

    Shared by :func:`run_build` and ``run_resume`` so both halt identically.
    ``pause`` (the default) records a NEEDS_ATTENTION-style reason and leaves the
    run ``IN_PROGRESS`` so :meth:`Ledger.latest_resumable_run` — and therefore
    ``sdlc resume`` — picks it up once the budget is raised. ``abort`` records the
    stop and stamps the run ``ABORTED`` (terminal). Returns the accrual usage
    dict so the caller can surface it on its result type. Finished stories keep
    their committed work (R10); the unbuilt stories stay ``TODO``.
    """
    usage = ledger.run_usage_totals(run_id)
    label = notional_cost_label(usage["cost_usd"])
    reason = (
        f"budget ceiling crossed: {usage['tokens']} ≥ {budget} tokens "
        f"(notional {label})"
    )
    if budget_policy == "abort":
        ledger.event_log(
            run_id, "", "error", "controller",
            f"{reason} — aborting run (policy=abort).",
        )
        ledger.run_update_status(run_id, "ABORTED")
        if registry is not None:
            _registry_finish(registry, run_id, "ABORTED", completed)
    else:  # pause: leave the run IN_PROGRESS so it resumes like any interruption
        ledger.event_log(
            run_id, "", "warn", "controller",
            f"{reason} — pausing run (policy=pause); raise --budget and "
            "`sdlc resume` to continue.",
        )
    return usage


def _budget_close_out(
    opts: BuildOptions,
    ledger: Ledger,
    run_id: str,
    status: dict[str, str],
    done_skips: list[Story],
    buildable: list[Story],
    registry: "Registry | None",
    render_view: Callable[[str], None] | None,
) -> BuildResult:
    """Close out a ``run_build`` run halted by the budget gate (Story 14.1-001)."""
    completed = sum(1 for v in status.values() if v == "DONE")
    failed = sum(1 for v in status.values() if v == "FAILED")
    blocked = sum(1 for v in status.values() if v == "BLOCKED")
    needs_attention = sum(1 for v in status.values() if v == "NEEDS_ATTENTION")
    awaiting_approval = sum(1 for v in status.values() if v == "AWAITING_APPROVAL")
    skipped = len(done_skips) + sum(1 for v in status.values() if v == "SKIPPED")
    ledger.run_update_counts(run_id, completed, failed)

    usage = apply_budget_stop(
        ledger, run_id, opts.budget, opts.budget_policy, completed,
        registry=registry,
    )

    if render_view is not None:
        render_view(run_id)

    story_status = {s.id: "SKIPPED" for s in done_skips}
    story_status.update(status)
    return BuildResult(
        completed=completed,
        failed=failed,
        skipped=skipped,
        blocked=blocked,
        needs_attention=needs_attention,
        awaiting_approval=awaiting_approval,
        planned=len(buildable),
        run_id=run_id,
        story_status=story_status,
        budget_stopped=True,
        budget_policy=opts.budget_policy,
        accrued_tokens=usage["tokens"],
        notional_cost_usd=usage["cost_usd"],
    )


def apply_cost_gate_pause(
    ledger: "Ledger", run_id: str, threshold: int, gate: "_CostGatePause"
) -> None:
    """Record an interactive cost-gate pause and leave the run resumable (14.1-002).

    Shared by :func:`run_build` and ``run_resume`` so both halt identically. The
    run is deliberately left ``IN_PROGRESS`` (never stamped terminal) so
    :meth:`Ledger.latest_resumable_run` — and therefore ``sdlc resume`` — picks it
    up; raising ``--cost-threshold`` on resume lets the gated stage proceed.
    Finished stories keep their committed work (R10).
    """
    est = gate.estimate
    ledger.event_log(
        run_id, "", "warn", "controller",
        f"cost gate paused run: {gate.stage} for {gate.story_id} estimated "
        f"~{est.estimated_tokens} tokens "
        f"({notional_cost_label(est.estimated_cost_usd)}) ≥ "
        f"--cost-threshold={threshold} — run left IN_PROGRESS; raise "
        "--cost-threshold and `sdlc resume` to continue.",
    )


def _cost_gate_close_out(
    opts: BuildOptions,
    ledger: Ledger,
    run_id: str,
    status: dict[str, str],
    done_skips: list[Story],
    buildable: list[Story],
    gate: "_CostGatePause",
    render_view: Callable[[str], None] | None,
) -> BuildResult:
    """Close out a ``run_build`` run paused by the interactive cost gate (14.1-002)."""
    completed = sum(1 for v in status.values() if v == "DONE")
    failed = sum(1 for v in status.values() if v == "FAILED")
    blocked = sum(1 for v in status.values() if v == "BLOCKED")
    needs_attention = sum(1 for v in status.values() if v == "NEEDS_ATTENTION")
    awaiting_approval = sum(1 for v in status.values() if v == "AWAITING_APPROVAL")
    skipped = len(done_skips) + sum(1 for v in status.values() if v == "SKIPPED")
    ledger.run_update_counts(run_id, completed, failed)

    # Leave the run IN_PROGRESS (resumable) — deliberately skip finalize_run, which
    # would stamp a terminal status `latest_resumable_run` could never surface.
    apply_cost_gate_pause(ledger, run_id, opts.cost_estimate_threshold, gate)

    if render_view is not None:
        render_view(run_id)

    story_status = {s.id: "SKIPPED" for s in done_skips}
    story_status.update(status)
    return BuildResult(
        completed=completed,
        failed=failed,
        skipped=skipped,
        blocked=blocked,
        needs_attention=needs_attention,
        awaiting_approval=awaiting_approval,
        planned=len(buildable),
        run_id=run_id,
        story_status=story_status,
        cost_gated=True,
    )


def _rate_limit_close_out(
    opts: BuildOptions,
    ledger: Ledger,
    run_id: str,
    status: dict[str, str],
    done_skips: list[Story],
    buildable: list[Story],
    park: _StoryRunOutcome,
    now: float,
    render_view: Callable[[str], None] | None,
) -> BuildResult:
    """Close out a ``run_build`` run durably parked for rate limits (Story 14.1-003).

    The run is left ``RATE_LIMITED`` (resumable, not terminal) so `sdlc resume`
    continues it once the Max plan's window reopens. Finished stories keep their
    committed work (R10); the unbuilt stories stay ``TODO`` and the in-flight one
    is ``RATE_LIMITED``.
    """
    completed = sum(1 for v in status.values() if v == "DONE")
    failed = sum(1 for v in status.values() if v == "FAILED")
    blocked = sum(1 for v in status.values() if v == "BLOCKED")
    needs_attention = sum(1 for v in status.values() if v == "NEEDS_ATTENTION")
    awaiting_approval = sum(1 for v in status.values() if v == "AWAITING_APPROVAL")
    skipped = len(done_skips) + sum(1 for v in status.values() if v == "SKIPPED")
    ledger.run_update_counts(run_id, completed, failed)

    assert park.signal is not None  # a park always carries the pause cause
    reset_at = apply_rate_limit_park(
        ledger, run_id, park.signal, now=now, waited_s=park.waited_s,
        window_s=opts.window_s,
    )

    if render_view is not None:
        render_view(run_id)

    story_status = {s.id: "SKIPPED" for s in done_skips}
    story_status.update(status)
    return BuildResult(
        completed=completed,
        failed=failed,
        skipped=skipped,
        blocked=blocked,
        needs_attention=needs_attention,
        awaiting_approval=awaiting_approval,
        planned=len(buildable),
        run_id=run_id,
        story_status=story_status,
        rate_limited=True,
        rate_limit_reset_at=reset_at,
        rate_limit_waited_s=park.waited_s,
    )


def _run_terminal(
    failed: int, blocked: int, needs_attention: int, awaiting_approval: int
) -> str:
    """The run terminal implied by the per-story outcome counts (Story 12.3-003).

    Precedence: a ``FAILED``/``BLOCKED`` story makes the run ``FAILED``;
    otherwise a leftover ``NEEDS_ATTENTION`` (the more-urgent "work is stuck,
    push/fix it" signal) wins over ``AWAITING_APPROVAL`` so a mixed run never
    hides stuck work behind the approval state; a run whose only non-DONE
    stories are ``AWAITING_APPROVAL`` is reported ``AWAITING_APPROVAL`` (never
    ``FAILED``); an all-DONE/SKIPPED run is ``DONE``. Shared by ``run_build`` and
    ``run_resume`` close-out.
    """
    if failed or blocked:
        return "FAILED"
    if needs_attention:
        return "NEEDS_ATTENTION"
    if awaiting_approval:
        return "AWAITING_APPROVAL"
    return "DONE"


@dataclass
class FinalizeOutcome:
    """The per-status tally and run terminal computed by :func:`finalize_run`."""

    run_terminal: str
    completed: int
    failed: int
    blocked: int
    needs_attention: int
    awaiting_approval: int
    skipped: int


def finalize_run(
    ledger: Ledger,
    run_id: str,
    status: dict[str, str],
    *,
    reconcile: bool = False,
    root: Path | None = None,
    registry: "Registry | None" = None,
    extra_skipped: int = 0,
    finish_label: str = "run finished",
    finish_suffix: str = "",
    render_view: Callable[[str], None] | None = None,
    subject: str | None = None,
    pr_number: int | None = None,
) -> FinalizeOutcome:
    """The single close-out shared by ``run_build`` and ``run_resume`` (12.3-004).

    Computing the run terminal (including ``AWAITING_APPROVAL``), recomputing the
    counts, logging the finish event, stamping ``run_update_status`` and the
    optional registry, and — at one defined point — running reconciliation, all
    live here so the ``build`` and ``resume`` paths can never drift apart again.

    ``status`` is mutated in place: any story reconciliation flips to ``DONE`` is
    reflected for the caller's returned per-story map. ``reconcile`` gates the
    real-run-only reconciliation pass (callers pass ``dispatcher is None``);
    ``extra_skipped`` folds in shipped skips counted outside ``status`` (build's
    pre-loop ``done_skips``); ``finish_label``/``finish_suffix`` shape the event
    text; ``registry`` is stamped only on the build path that owns one. ``subject``
    and ``pr_number`` are optional human-context passthroughs for the
    ``run_finished`` notification (issue/epic label, delivered PR); omitted by
    callers that have neither.
    """
    # --- Reconcile parked stories against origin/main (single shared point) ---
    # Only on real runs (it does network/git I/O); injected fakes — the
    # controller's own orchestration tests — skip it. It never raises and never
    # fails an otherwise-good run.
    if reconcile:
        try:
            from sdlc.reconcile import reconcile_run

            recon = reconcile_run(ledger, run_id, root=root or Path.cwd(), fetch=True)
            for item in recon.reclassified:
                status[item["story_id"]] = "DONE"
        except Exception:  # belt-and-suspenders: never fail an otherwise-good run
            pass

    # --- Tally the final per-story outcomes ----------------------------------
    completed = sum(1 for v in status.values() if v == "DONE")
    failed = sum(1 for v in status.values() if v == "FAILED")
    blocked = sum(1 for v in status.values() if v == "BLOCKED")
    needs_attention = sum(1 for v in status.values() if v == "NEEDS_ATTENTION")
    awaiting_approval = sum(1 for v in status.values() if v == "AWAITING_APPROVAL")
    skipped = extra_skipped + sum(1 for v in status.values() if v == "SKIPPED")

    run_terminal = _run_terminal(failed, blocked, needs_attention, awaiting_approval)
    run_level = {
        "DONE": "success", "NEEDS_ATTENTION": "warn", "AWAITING_APPROVAL": "warn",
    }.get(run_terminal, "error")
    ledger.run_update_counts(run_id, completed, failed)
    ledger.event_log(
        run_id,
        "",
        run_level,
        "controller",
        f"{finish_label}: {completed} done, {failed} failed, {blocked} blocked, "
        f"{needs_attention} need attention, {awaiting_approval} awaiting approval, "
        f"{skipped} skipped{finish_suffix}",
    )
    ledger.run_update_status(run_id, run_terminal)
    try:  # best-effort lifecycle notification; never fail a run
        notify(
            "run_finished", run=run_id, terminal=run_terminal,
            repo=(root or Path.cwd()).name, subject=subject, pr=pr_number,
            done=completed, failed=failed, blocked=blocked,
            needs_attention=needs_attention, awaiting_approval=awaiting_approval,
            skipped=skipped,
            total=completed + failed + blocked + needs_attention + awaiting_approval + skipped,
        )
    except Exception:
        pass
    if registry is not None:
        _registry_finish(registry, run_id, run_terminal, completed)

    if render_view is not None:
        render_view(run_id)

    return FinalizeOutcome(
        run_terminal=run_terminal,
        completed=completed,
        failed=failed,
        blocked=blocked,
        needs_attention=needs_attention,
        awaiting_approval=awaiting_approval,
        skipped=skipped,
    )


def _run_story(
    story: Story,
    opts: BuildOptions,
    ledger: Ledger,
    run_id: str,
    dispatch: Dispatcher,
    logs_dir: Path,
    *,
    done_stages: frozenset[str] = frozenset(),
    start_attempt: int = 1,
    start_escalation: int = 0,
    pr_number: int | None = None,
    bugfix_seq: int = 0,
    rl_ctx: "_RateLimitContext | None" = None,
    workdir: Path | None = None,
) -> str:
    """Drive one story through build → coverage → review → merge.

    Story 14.1-003: when ``rl_ctx`` is provided, a :class:`RateLimitError` raised
    by any stage/recovery dispatch is absorbed here as a recoverable, time-based
    pause rather than a stage failure: within the auto-wait cap the controller
    waits in-process and retries the *same* stage as a fresh attempt (the prior
    attempt's IN_PROGRESS row stays as a crashed attempt, so the PR/bugfix state
    and committed work are preserved); beyond the cap it raises
    :class:`_RateLimitPark` so the caller durably parks the run. A throttle thus
    never records a FAILED attempt nor enters the bugfix loop.

    Returns the terminal story status: ``DONE``, ``FAILED``,
    ``NEEDS_ATTENTION``, or ``AWAITING_APPROVAL``. A stage failure (agent FAILED
    status, dispatch error, or schema-invalid output) enters the bounded bugfix
    loop; the stage is retried after a successful fix. A merge blocked only by
    the high-risk human-approval gate short-circuits to ``AWAITING_APPROVAL``
    *before* the bugfix loop (Story 12.3-003) — it cannot self-approve. If a
    result is *unparseable* (contract error) but the
    agent already committed the story branch, the work is preserved as
    ``NEEDS_ATTENTION`` instead of being discarded and rebuilt (R10). Each
    dispatch's transcript is persisted under ``logs_dir`` and its path recorded
    on the stage row (R8).

    Resume parameters (Story 10.1-001) let the controller re-enter mid-story
    without rebuilding completed work: ``done_stages`` are pipeline stages with a
    recorded DONE attempt and are skipped; ``start_attempt`` is the attempt
    number for the first stage actually run (continuing past a crashed attempt);
    ``pr_number`` / ``bugfix_seq`` carry forward the run's prior PR and bugfix
    sequence. ``start_escalation`` (Story 14.2-003) carries the cheap-first model
    escalation level the first resumed stage had reached — the count of its prior
    FAILED attempts — so a stage that had climbed to a stronger tier before an
    interruption resumes on that tier rather than dropping back to its cheap base.
    The defaults reproduce a fresh full build exactly.

    ``workdir`` (Story 17.2-001) is the per-story git worktree the agent runs in.
    When set it is bound onto the dispatch seam as ``cwd`` so **every** dispatch
    for this story — each stage, the envelope re-ask, the commit-lint amend, and
    the bugfix loop — runs inside the isolated checkout. ``None`` keeps the
    shared-root path (sequential / back-compat) byte-for-byte unchanged.
    """
    if workdir is not None:
        dispatch = functools.partial(dispatch, cwd=workdir)
        # Issue #614: a contained story commits in its own clone; fetch the
        # branch back to the primary after every dispatch so host-side probes
        # see it exactly as they would a linked worktree's.
        if is_sandbox_clone(workdir):
            dispatch = _syncing_dispatch(dispatch, Path.cwd(), workdir, story.id)
    stages = [s for s in _STAGES if not (s == "coverage" and opts.skip_coverage)]
    # Already-completed stages are skipped on resume; a fresh build skips none.
    pending = [s for s in stages if s not in done_stages]
    # Mark the story IN_PROGRESS the moment real work starts (Story 11.1-002):
    # without this a story goes straight TODO → terminal, so `sdlc status` /
    # the dashboard never see an in-flight window and never render its live
    # sub-stage activity (and the in_progress count stays 0 mid-run). The
    # terminal status is stamped by the caller once the story finishes; resume
    # is unaffected since it keys off stage rows, not this status, and treats
    # IN_PROGRESS as resumable.
    if pending:
        ledger.set_story_status(run_id, story.id, "IN_PROGRESS")
    # Story 22.4-002: the close-link for this story's mapped issue (``Closes #N``),
    # injected into the PR-opening stage's prompt so the merge auto-closes the
    # issue. Resolved once per story; None when the story has no mapped issue (the
    # common case today) or any host lookup fails — best-effort, never blocks.
    # ``run_id`` rides along so a story that resolves to no issue at all is a
    # visible `warn` event in this run rather than a silent debug log (#677).
    close_link = build_issue.close_link(ledger, story.id, run_id=run_id)
    # Story 23.2-001: the host-correct change-request phrasing (PR via gh / MR via
    # glab) and the default branch ``feature/<id>`` is cut from + the change
    # request targets. Resolved once per story from the story's mapped host and the
    # working tree's ``origin/HEAD``; both fall back to GitHub/``origin/main`` so an
    # unmapped story on GitHub is byte-identical to today (AC2).
    cr_terms = build_issue.change_request_terms(ledger, story.id)
    base_ref = _origin_default_ref(workdir or Path.cwd())
    # Monotonic across the whole story: the "bugfix" stage rows share one
    # (run_id, story_id, stage_name) key, so every bugfix dispatch — across both
    # retries of one stage and across different stages — needs a distinct attempt
    # number, or the second insert hits the stages UNIQUE constraint.

    rl_waited = 0  # cumulative in-process auto-wait across reactive pauses (14.1-003)
    last_status: str | None = None  # last status slug announced on the issue (22.4-002)
    # Story 27.2-001: the story's change class (docs-only vs code), classified
    # lazily from the built branch's real diff at the first gated stage. None
    # until the build stage has produced a branch to classify.
    story_class: str | None = None
    # Story 27.3-003: the coverage stage's reported test/coverage signals, kept
    # to ride the pre-baked review packet. None until (and unless) a coverage
    # dispatch reports them — the packet then names the gap.
    coverage_signals: str | None = None
    for idx, stage in enumerate(pending):
        # Issue #944: never start a stage on a controller swapped out underneath.
        if install_guard.reinstalled():
            ledger.event_log(
                run_id, story.id, "warn", "controller",
                install_guard.park_message(run_id),
            )
            return "NEEDS_ATTENTION"
        # Story 22.4-002: post a live status comment/label on the story's issue as
        # the build enters each stage (building → in-review → merging). Deduped
        # against the previous stage so build→coverage (both "building") is silent.
        # Best-effort and a no-op when the story has no mapped issue.
        slug = build_issue.stage_status(stage)
        if slug and slug != last_status:
            build_issue.announce_status(ledger, story.id, slug)
            last_status = slug
        bugfix_attempts = 0
        # Only the first resumed stage continues a prior attempt count; later
        # stages start fresh at attempt 1.
        attempt = start_attempt if idx == 0 else 1
        # Story 14.2-003: the cheap-first escalation level for this stage is its
        # prior FAILED-attempt count (carried only into the first resumed stage,
        # 0 on a fresh run) plus any bugfix attempts spent in *this* process. So a
        # stage that had already climbed a tier before an interruption resumes on
        # that tier, while later stages and fresh runs start cheap. This is a
        # display/routing offset only — the bounded bugfix budget (``bugfix_attempts``)
        # is unchanged, preserving its existing per-resume reset semantics.
        stage_escalation_base = start_escalation if idx == 0 else 0
        # Issue #728: a manual-acceptance story's merge stage is never
        # dispatched — deterministic and independent of any agent's
        # self-report, so no agent can record the human's verdict on their
        # behalf. build/coverage/review already ran and left their evidence
        # (commits, CR) in place; only the merge itself is withheld pending
        # FX's own approval.
        if stage == "merge" and _manual_acceptance_block(story):
            ledger.stage_start(
                run_id, story.id, stage, attempt,
                harness=_stage_harness(stage, opts), model=None,
            )
            ledger.stage_finish(
                run_id, story.id, stage, attempt, "SKIPPED", "manual-acceptance",
            )
            ledger.event_log(
                run_id, story.id, "warn", "controller",
                "merge not dispatched: story flagged manual-acceptance "
                "(issue #728) — parking AWAITING_APPROVAL with build/coverage/"
                "review evidence attached; only FX's own approval may merge it",
            )
            return "AWAITING_APPROVAL"
        # Story 27.2-001: deterministic change-class gate. Classify once, from
        # the committed branch's real diff, when the first gated stage is
        # reached (post-build; a resumed review re-derives the same verdict
        # from the same diff, and resume treats the SKIPPED/docs-only coverage
        # row as done — see compute_resume_plan — so it is never re-entered).
        # A docs-only story skips the coverage dispatch — the
        # controller pushes the branch and opens the CR itself, recording the
        # skip with its skip_reason (never a passed gate) — and skips the
        # adversarial review slot; the non-adversarial review and the merge run
        # unchanged. Any other class leaves the full gate chain untouched.
        if stage in ("coverage", "review") and story_class is None:
            story_class = _story_change_class(story, ledger, run_id, workdir, base_ref)
        if stage == "coverage" and story_class == change_class.DOCS_ONLY:
            pr = pr_number if pr_number is not None else _open_docs_only_cr(
                story, ledger, run_id, workdir, base_ref, close_link, cr_terms, opts
            )
            if pr is not None:
                pr_number = pr
                ledger.set_story_pr(run_id, story.id, pr_number)
                ledger.stage_start(
                    run_id, story.id, stage, attempt,
                    harness=_stage_harness(stage, opts), model=None,
                )
                ledger.stage_finish(
                    run_id, story.id, stage, attempt, "SKIPPED", "docs-only"
                )
                ledger.event_log(
                    run_id, story.id, "info", "controller",
                    f"coverage skipped (skip_reason=docs-only): every changed "
                    f"file matches the docs patterns; {cr_terms.abbr} "
                    f"#{pr_number} opened by the controller",
                )
                continue
            # The deterministic CR open failed — never strand the story without
            # a change request: fall through to the full coverage dispatch.
        # Story 27.3-001: deterministic coverage pre-check. Before paying for
        # the coverage dispatch on a code story, run the project's own test +
        # coverage command in the worktree. Tests green AND changed-file
        # coverage >= threshold means there is no gap for the agent to fill:
        # skip the dispatch (recorded SKIPPED with its skip_reason — never a
        # passed gate) and open the change request deterministically, exactly
        # like the docs-only path. Anything else — red tests, a gap, or an
        # unmeasurable repo (pre-check None) — dispatches the agent as before,
        # with the measured numbers injected into its prompt. The 90% criterion
        # itself is unchanged.
        precheck: coverage_precheck.PrecheckResult | None = None
        if (
            stage == "coverage"
            and story_class != change_class.DOCS_ONLY
            and _story_sandboxed(opts)
        ):
            # #614 (review round 6): the pre-check runs the project's own test
            # command — which the contained build agent may have rewritten
            # (a committed conftest.py, a changed coverage command) — on the
            # HOST, with the operator's environment, network and filesystem.
            # That is the #607 escape by another door. A sandboxed run
            # therefore never pre-checks: it always hands off to the contained
            # coverage agent, and only the agent's verdict decides the stage.
            ledger.event_log(
                run_id, story.id, "info", "controller",
                "coverage pre-check skipped: sandboxed run — the story's test "
                "command never executes on the host; dispatching the contained "
                "coverage agent",
            )
        if (
            stage == "coverage"
            and story_class != change_class.DOCS_ONLY
            and not _story_sandboxed(opts)
        ):
            precheck = coverage_precheck.run_precheck(
                workdir or Path.cwd(), base_ref, f"feature/{story.id}",
                timeout=opts.preflight_timeout,
            )
            if precheck is not None and coverage_precheck.passes(
                precheck, opts.coverage_threshold
            ):
                pr = pr_number if pr_number is not None else _open_story_cr(
                    story, ledger, run_id, workdir, base_ref, close_link, cr_terms,
                    opts,
                    body=(
                        f"Coverage pre-check passed for story {story.id} — "
                        f"coverage agent skipped (skip_reason="
                        f"{coverage_precheck.SKIP_REASON}, Story 27.3-001): tests "
                        f"green, changed-file coverage {precheck.coverage_pct:.1f}% "
                        f">= {opts.coverage_threshold}%."
                    ),
                    context=(
                        "coverage pre-check skip (falling back to the full "
                        "coverage dispatch)"
                    ),
                )
                if pr is not None:
                    pr_number = pr
                    ledger.set_story_pr(run_id, story.id, pr_number)
                    ledger.stage_start(
                        run_id, story.id, stage, attempt,
                        harness=_stage_harness(stage, opts), model=None,
                    )
                    ledger.stage_finish(
                        run_id, story.id, stage, attempt, "SKIPPED",
                        coverage_precheck.SKIP_REASON,
                    )
                    ledger.event_log(
                        run_id, story.id, "info", "controller",
                        f"coverage skipped (skip_reason="
                        f"{coverage_precheck.SKIP_REASON}): tests green and "
                        f"changed-file coverage {precheck.coverage_pct:.1f}% >= "
                        f"{opts.coverage_threshold}%; {cr_terms.abbr} #{pr_number} "
                        "opened by the controller",
                    )
                    continue
                # The deterministic CR open failed — never strand the story:
                # fall through to the full coverage dispatch (the post-stage
                # CR open below then gets a second chance).
        if (
            stage == "review"
            and story_class == change_class.DOCS_ONLY
            and _review_is_adversarial_slot(opts)
        ):
            # Drop only the review role from the harness map so this story's
            # review (and any bugfix retry of it) collapses to the built-in
            # default reviewer; build/coverage already ran and merge/docs
            # routings are untouched.
            opts = replace(
                opts,
                harness_map={
                    r: h for r, h in opts.harness_map.items() if r != "review"
                },
            )
            ledger.event_log(
                run_id, story.id, "info", "controller",
                "adversarial slot skipped (skip_reason=docs-only) — review "
                "dispatched non-adversarially on the default harness",
            )
        # Story 27.3-003: bake the review packet once per review stage entry so
        # the review dispatch — adversarial slot included, and every bugfix
        # retry of it — reuses the same packet. None (no CR yet, host failure,
        # oversized) leaves the prompt on its fetch-it-yourself fallback.
        review_packet_block: str | None = None
        if stage == "review" and pr_number is None and (
            "coverage" in stages or _story_sandboxed(opts)
        ):
            # Issue #698: coverage is DONE but its deterministic CR open failed
            # (the story parked and resume re-enters here). Issue #614: a
            # sandboxed --skip-coverage build cannot push, so this is where its
            # CR is first opened. Retry it before
            # review — a review with no CR burns dispatches on a "PR #None"
            # prompt. On failure re-park without touching the review budget.
            pr_number = _open_story_cr(
                story, ledger, run_id, workdir, base_ref, close_link, cr_terms,
                opts,
                body=(
                    f"Change request for story {story.id} opened by the "
                    "controller on review entry (issue #698)."
                ),
                context="pre-review",
            )
            if pr_number is None:
                ledger.event_log(
                    run_id, story.id, "warn", "controller",
                    f"review not dispatched: no {cr_terms.abbr} and the "
                    f"deterministic open failed — parking NEEDS_ATTENTION; "
                    f"work preserved on feature/{story.id}, resume retries",
                )
                return "NEEDS_ATTENTION"
            ledger.set_story_pr(run_id, story.id, pr_number)
        if stage == "review" and pr_number is not None:
            review_packet_block = _bake_review_packet(
                story, pr_number, workdir, ledger, run_id, coverage_signals, cr_terms,
                opts,
            )
        regated = False  # issue #794: one merge re-gate per stage
        pushed_bugfix_head: str | None = None  # issue #938: head the next gate must see
        pushed_fix: _PushedFix | None = None  # story 35.5-001: a fix already on origin
        ci_rerun_green = False  # story 35.5-007: a no-commit round's re-gate was green
        while True:
            # Issue #427: resolve the (harness, model) for this dispatch *before*
            # the ledger write and the estimate, so both record the identical
            # resolution the dispatch will use. escalation_steps (the cheap-first
            # retry lever, Story 14.2-003) drives model selection, so it must be
            # known here — see the block below where it is also consumed for the
            # retry-escalation log.
            escalation_steps = stage_escalation_base + bugfix_attempts
            stage_harness = _stage_harness(stage, opts)
            resolved_model = _resolved_stage_model(
                stage, story, opts, escalation_steps=escalation_steps
            )
            effort_choice = _resolved_stage_effort(
                stage, story, opts, escalation_steps=escalation_steps
            )
            ledger.stage_start(
                run_id, story.id, stage, attempt,
                harness=stage_harness, model=resolved_model,
                effort=effort_choice.level,
            )
            _log_effort_omission(ledger, run_id, story.id, effort_choice)
            _log_effort_held(ledger, run_id, story.id, effort_choice)
            tpath = logs_dir / f"{story.id}-{stage}-{attempt}.log"
            sink = _make_progress_sink(ledger, run_id, story.id, stage, attempt)
            # Story 14.1-002: estimate this stage's usage before dispatch, record
            # it on the row, and (when a threshold is configured) warn — gating
            # the stage before any spend in interactive mode. Issue #427: the
            # estimate is harness+model-aware via the resolved (harness, model).
            estimate = _estimate_stage_cost(
                stage, story, opts, pr_number, ledger, run_id, attempt,
                harness=stage_harness, model=resolved_model,
            )
            if estimate is not None and _over_cost_threshold(estimate, opts):
                gated = not opts.auto
                ledger.event_log(
                    run_id, story.id, "warn", "controller",
                    f"{stage} estimate ~{estimate.estimated_tokens} tokens exceeds "
                    f"--cost-threshold={opts.cost_estimate_threshold} "
                    f"({notional_cost_label(estimate.estimated_cost_usd)}) — "
                    + (
                        "gating before dispatch; raise --cost-threshold or pass "
                        "--auto to proceed"
                        if gated
                        else "proceeding (--auto)"
                    ),
                )
                if gated:
                    ledger.stage_finish(
                        run_id, story.id, stage, attempt, "SKIPPED",
                        "cost-gate", str(tpath),
                    )
                    ledger.event_log(
                        run_id, story.id, "warn", "controller",
                        f"{stage} gated pre-dispatch: no agent dispatched, run "
                        "paused for review (R10: no work started, nothing discarded)",
                    )
                    # Pause the *run* resumably (IN_PROGRESS), not a terminal park:
                    # propagate to the scheduler loop so `sdlc resume --cost-threshold`
                    # can raise the gate and continue the gated stage.
                    raise _CostGatePause(
                        story_id=story.id, stage=stage, estimate=estimate
                    )
            # Story 14.2-003: ``escalation_steps`` (computed above, before the
            # ledger write) is the cheap-first escalation level for this dispatch —
            # the bugfix attempts already spent on this stage (0 on the first,
            # cheap pass, +1 per retry) plus any tier already reached before a
            # resume (``stage_escalation_base``). A passing first attempt on a
            # fresh run therefore never escalates (the common path stays cheap);
            # only a stage that failed into the bugfix loop (or resumed mid-climb)
            # is retried one tier stronger.
            if escalation_steps > 0:
                esc_model = _select_stage_model(
                    stage, story, opts, escalation_steps=escalation_steps
                )
                ledger.event_log(
                    run_id, story.id, "info", "controller",
                    f"{stage} retry (attempt {attempt}) escalated to "
                    f"model={esc_model or 'cli-default'} "
                    f"effort={effort_choice.level or 'default'} after {escalation_steps} "
                    "failed attempt(s) (Story 14.2-003 cheap-first)",
                )
            try:
                # Story 23.2-002: gate the merge on the CR's CI/pipeline status.
                # A red/timed-out pipeline is a synthetic stage failure (kind
                # ``ci-gate``) so the existing bugfix loop tries to fix it before a
                # retry re-polls; a green/no-CI-allow/unmapped gate falls through to
                # the normal merge dispatch. The gate is a no-op for non-merge
                # stages, so build/coverage/review are unchanged.
                gate = _run_merge_ci_gate(
                    stage, ledger, run_id, story, pr_number, opts,
                    repo_root=workdir or Path.cwd(),
                    expected_sha=pushed_bugfix_head,
                )
                pushed_bugfix_head = None
                if gate is not None and gate.verdict == _GATE_BLOCK:
                    ok, result, failure, kind = False, None, gate.reason, "ci-gate"
                else:
                    # Story 35.5-003: an approved, green, cleanly mergeable CR is
                    # merged by the controller itself; anything else dispatches
                    # the merge agent as before.
                    controller_merge = _controller_merge(
                        stage, gate, ledger, run_id, story, pr_number
                    )
                    if controller_merge.merged is not None:
                        ok, result, failure, kind = (
                            True, controller_merge.merged, "", ""
                        )
                    elif controller_merge.refused is not None:
                        ok, result, kind = False, None, controller_merge.refused
                        failure = controller_merge.reason
                    else:
                        ok, result, failure, kind = _dispatch_stage(
                            stage, story, opts, pr_number, dispatch, tpath,
                            on_progress=sink, escalation_steps=escalation_steps,
                            close_link=close_link, cr_terms=cr_terms, base_ref=base_ref,
                            precheck=precheck,
                            review_packet=review_packet_block, ci_gate=gate,
                        )
                    if ok and stage == "merge":
                        # Issue #699: never mark DONE on an agent's word alone.
                        unverified = _merge_unverified_reason(ledger, story, pr_number)
                        if unverified:
                            ok, failure, kind = False, unverified, "merge-unverified"
                if ok:
                    ledger.stage_finish(
                        run_id, story.id, stage, attempt, "DONE", output_path=str(tpath)
                    )
                    _record_stage_usage(
                        ledger, run_id, story.id, stage, attempt, result,
                        capabilities=_stage_capabilities(stage, opts),
                    )
                    # Story 14.1-002: reconcile the pre-dispatch estimate against
                    # the authoritative usage now known, for future calibration.
                    _reconcile_estimate(
                        ledger, run_id, story.id, stage, estimate, result
                    )
                    pr_number = _adopt_pr(ledger, run_id, story.id, result, pr_number)
                    if pr_number is not None:
                        ledger.set_story_pr(run_id, story.id, pr_number)
                    # Story 27.3-003: keep the coverage stage's reported signals
                    # for the review packet baked at the next stage.
                    if stage == "coverage" and result is not None:
                        coverage_signals = _coverage_signals(result.data)
                    # Story 23.2-003: a landed merge records its sha so the story
                    # is marked DONE *with* the GitLab/GitHub merge sha (AC3);
                    # no-op for non-merge stages.
                    _record_merge_landing(
                        stage, result, ledger, run_id, story, pr_number
                    )
                    # Story 12.2-002: lint the commit a commit-authoring stage just
                    # produced against commitlint before it can reach a PR; bounded
                    # amend re-ask on violation, no-op when there is no config /
                    # nothing to lint. Build and coverage both author commits on the
                    # story branch; review/merge do not. If the message is still
                    # non-compliant after the bounded re-asks, park the story rather
                    # than advance a known-non-compliant commit to review/merge/PR
                    # (work preserved on the branch, R10).
                    if stage in ("build", "coverage"):
                        bugfix_seq, lint_ok = _lint_stage_commit(
                            stage, story, opts, pr_number, ledger, run_id, dispatch,
                            logs_dir, bugfix_seq,
                        )
                        if not lint_ok:
                            return "NEEDS_ATTENTION"
                    # Issue #445: the over-engineering lens (Story 18.2-001) shipped
                    # but was never dispatched. Wire it here, advisory-only, right
                    # after a successful review — a best-effort side note that can
                    # never fail the stage or block the merge that follows.
                    if stage == "review":
                        _dispatch_overengineering_advisory(
                            story, pr_number, ledger, run_id
                        )
                    break

                # Stage failed: record it, then attempt a bounded bugfix.
                ledger.stage_finish(
                    run_id, story.id, stage, attempt, "FAILED", f"{stage}-error", str(tpath)
                )
                # A schema-valid-but-FAILED agent response still carries usage.
                _record_stage_usage(
                    ledger, run_id, story.id, stage, attempt, result,
                    capabilities=_stage_capabilities(stage, opts),
                )
                ledger.event_log(
                    run_id, story.id, "error", "controller", f"{stage} failed: {failure}"
                )

                # Story 25.1-001: the agent-text detection in _dispatch_stage is
                # advisory and proved path-dependent — a pre-dispatch CI-gate
                # block (kind="ci-gate") or an agent that omits block_reason
                # carries no marker at all (the exact epic-23 resume gap, run
                # 0541804d). Deterministically re-check any other merge failure
                # against the CR itself (risk labels + named check states) so a
                # gate-only block parks identically on build and resume.
                if (
                    stage == "merge"
                    and kind != "awaiting_approval"
                    and _merge_gate_only_block(ledger, run_id, story, pr_number)
                ):
                    kind = "awaiting_approval"

                # Story 12.3-003: a merge blocked only by the high-risk human-approval
                # gate is parked in a distinct AWAITING_APPROVAL terminal — *before*
                # any recovery. The bugfix loop cannot self-approve and would only
                # exhaust into FAILED, misreporting a run that is honestly
                # awaiting-human. The committed work / open PR are preserved (R10):
                # nothing is discarded or rebuilt. Reconciliation (12.3-001) flips it
                # to DONE once FX approves and the PR merges.
                if kind == "awaiting_approval":
                    ledger.event_log(
                        run_id, story.id, "warn", "controller",
                        f"merge blocked awaiting human approval (high-risk) — parking "
                        f"AWAITING_APPROVAL; PR/branch on feature/{story.id} preserved",
                    )
                    return _park_merge_refusal(
                        ledger, run_id, story, pr_number, cr_terms, kind, failure
                    )

                # Story 35.5-003: a merge refused by policy (deny-floor `--admin`,
                # branch protection) is the operator's call. Park it before any
                # recovery: a bugfix round cannot lift a policy, and would only
                # spend the stage's fix budget on a merge that was never broken
                # (run 46e76670: five rounds, PR #858 left unmerged).
                if kind == "policy_refused":
                    return _park_merge_refusal(
                        ledger, run_id, story, pr_number, cr_terms, kind, failure
                    )

                # Issue #794: the merge agent pushed a head (a drift merge for a
                # real conflict) and the forge's checks on it were still running
                # when it had to answer. Nothing is broken, so bugfix has nothing
                # to fix — and its push from a stale worktree head would be
                # rejected non-fast-forward (run 60c2947e, story 34.4-001). Loop
                # once more: the CI gate at the top of the attempt polls the new
                # head to a terminal status, a green retries the merge, a red is
                # the ordinary `ci-gate` block that routes to bugfix. Once per
                # stage: a second CHECKS_PENDING is an agent not making progress.
                if kind == "checks_pending" and not regated:
                    regated = True
                    ledger.event_log(
                        run_id, story.id, "warn", "controller",
                        "merge re-gate: checks pending on the head the merge agent "
                        "pushed — re-polling the CI gate and retrying the merge "
                        "instead of entering the bugfix loop (issue #794)",
                    )
                    attempt += 1
                    continue

                # Story 12.1-001: a missing/malformed result envelope (contract
                # error) usually means the agent did good work but failed only to
                # emit the result block. Before any heavier recovery, issue a cheap,
                # bounded envelope-only re-ask (AC1). On success the stage is treated
                # as DONE and the run proceeds exactly as if the agent had emitted the
                # block the first time (AC4); committed work is never discarded (R10).
                if kind == "contract":
                    bugfix_seq += 1
                    rpath = logs_dir / f"{story.id}-reask-{stage}-{bugfix_seq}.log"
                    ok_r, result_r = _reask_envelope(
                        stage, story, opts, pr_number, ledger, run_id, dispatch,
                        rpath, bugfix_seq,
                    )
                    if ok_r:
                        # Issue #480 (defect 1): keep the original row pointing at
                        # its own (expensive) log — not the reask log — and do NOT
                        # re-record usage here. The original session's usage was
                        # already persisted from the contract-error result above,
                        # and the reask's own usage lives on its "reask" row.
                        ledger.stage_finish(
                            run_id, story.id, stage, attempt, "DONE",
                            output_path=str(tpath),
                        )
                        pr_number = _adopt_pr(
                            ledger, run_id, story.id, result_r, pr_number
                        )
                        if pr_number is not None:
                            ledger.set_story_pr(run_id, story.id, pr_number)
                        # Story 23.2-003: an envelope-recovered merge still landed —
                        # record its sha so the DONE story carries the merge sha (AC3).
                        _record_merge_landing(
                            stage, result_r, ledger, run_id, story, pr_number
                        )
                        # Story 12.2-002: an envelope-recovered stage committed work
                        # just like a first-pass success — lint its commit too, or
                        # an envelope-only failure would smuggle a non-compliant
                        # header straight to the PR. Park on exhausted re-asks (R10).
                        if stage in ("build", "coverage"):
                            bugfix_seq, lint_ok = _lint_stage_commit(
                                stage, story, opts, pr_number, ledger, run_id,
                                dispatch, logs_dir, bugfix_seq,
                            )
                            if not lint_ok:
                                return "NEEDS_ATTENTION"
                        break

                # Issue #527: the budget scales with the finding spread the
                # reviewer reported (`change_count`) — a cross-file rejection gets
                # one more round than a single-line one. Every other stage keeps
                # the flat MAX_BUGFIX_ATTEMPTS.
                # Story 35.5-001: a round whose pushed fix came back CI-red loops
                # straight into one more round while the budget lasts.
                while True:
                    if bugfix_attempts >= _bugfix_budget(stage, result):
                        # Recovery exhausted (AC2). R10: never discard committed
                        # work — commits are pushed and the story parked for
                        # attention rather than reported as an outright failure.
                        return _exhausted_status(
                            kind, stage, story.id, pr_number, ledger, run_id,
                            workdir=workdir, pushed_fix=pushed_fix,
                        )

                    bugfix_attempts += 1
                    bugfix_seq += 1
                    bpath = logs_dir / f"{story.id}-bugfix-{stage}-{bugfix_seq}.log"
                    if stage == "merge":
                        # Issue #794: the merge agent may have advanced the remote
                        # branch (a drift merge); fast-forward the worktree first so
                        # the bugfix commit is not pushed non-fast-forward over it.
                        if not _sync_branch_to_remote(workdir or Path.cwd(), f"feature/{story.id}"):
                            ledger.event_log(
                                run_id, story.id, "warn", "controller",
                                f"could not fast-forward feature/{story.id} to its remote "
                                "head before bugfix (diverged or no remote branch); the "
                                "bugfix push may be rejected",
                            )
                    head_before = _local_branch_sha(workdir or Path.cwd(), f"feature/{story.id}")
                    bugfix_round = _run_bugfix_round(
                        story, stage, failure, opts, ledger, run_id, dispatch,
                        bpath, bugfix_seq,
                        escalation_steps=stage_escalation_base + bugfix_attempts,
                        root=workdir or Path.cwd(), pr_number=pr_number,
                    )
                    pushed_fix = bugfix_round.pushed_fix() or pushed_fix
                    if bugfix_round.decisions:
                        # Story 26.2-003: a retry cannot settle a finding the story
                        # cannot fix — park for FX now, burning no further attempts.
                        return _park_for_decision(
                            story.id, ledger, run_id,
                            bugfix_round.decisions, workdir=workdir,
                        )
                    if bugfix_round.ci_red:
                        failure = (
                            f"CI pipeline is red on bugfix commit {bugfix_round.pushed_sha} "
                            f"pushed to feature/{story.id}; fix what the pipeline reports"
                        )
                        continue
                    # Story 35.5-007: a merge round that committed nothing (the
                    # agent re-ran a red/cancelled job) is judged by the gate on
                    # the same head, not written off as exhausted.
                    if (
                        stage == "merge"
                        and not bugfix_round.fixed
                        and head_before is not None
                        and _local_branch_sha(workdir or Path.cwd(), f"feature/{story.id}")
                        == head_before
                    ):
                        regate = _regate_after_ci_rerun(
                            story, ledger, run_id, pr_number, opts, cr_terms,
                            workdir or Path.cwd(),
                        )
                        if regate.park is not None:
                            return regate.park
                        if regate.failure:
                            failure = regate.failure
                            continue
                        ci_rerun_green = regate.green
                    break
                if ci_rerun_green:
                    # Nothing was committed, so there is nothing to lint or push:
                    # retry the merge on the head the gate just found green.
                    ci_rerun_green = False
                    attempt += 1
                    continue
                if not bugfix_round.fixed:
                    return _exhausted_status(
                        kind, stage, story.id, pr_number, ledger, run_id,
                        workdir=workdir, pushed_fix=pushed_fix,
                    )
                # Story 12.2-002: the bugfix agent authors a commit too — lint its
                # message and amend early. This is best-effort (no park): the stage
                # is about to be retried, and that retry's own success-time lint is
                # the terminal gate that parks a still-non-compliant commit.
                bugfix_seq, _ = _lint_stage_commit(
                    "bugfix", story, opts, pr_number, ledger, run_id, dispatch,
                    logs_dir, bugfix_seq,
                )
                # Issue #527: publish the (now linted) bugfix commit before the
                # retry. Review scores the remote CR diff, so an unpushed fix
                # would have the stage re-run against the identical stale head
                # and exhaust the budget on a diff that never moved. A failed
                # push is not silently retried — the story parks NEEDS_ATTENTION
                # with the work preserved on the branch (R10).
                push_kwargs = {"lease_sha": pushed_fix.sha} if pushed_fix else {}
                if not _push_bugfix_commit(story, workdir, ledger, run_id, **push_kwargs):
                    ledger.event_log(
                        run_id, story.id, "warn", "controller",
                        f"bugfix fix could not reach origin/feature/{story.id} — "
                        f"parking NEEDS_ATTENTION instead of retrying {stage} "
                        "against a stale head; commits preserved on the branch",
                    )
                    return "NEEDS_ATTENTION"
                # Issue #527: the packet baked at stage entry embeds the CR diff
                # as it stood *before* this bugfix. Pushing the fix (above) only
                # moves the remote head — the retry would still be handed that
                # pre-fix snapshot and re-reject the diff it already rejected,
                # defeating the push guarantee. Re-bake so the retry scores what
                # the bugfix actually published. None (host failure, oversized)
                # leaves the prompt on its fetch-it-yourself fallback, which is
                # strictly fresher than a known-stale packet.
                if stage == "review" and pr_number is not None:
                    review_packet_block = _bake_review_packet(
                        story, pr_number, workdir, ledger, run_id,
                        coverage_signals, cr_terms, opts,
                    )
                # Bugfix succeeded — retry the same stage as a new attempt.
                if stage == "merge":
                    pushed_bugfix_head = _pushed_head_sha(
                        workdir or Path.cwd(), f"feature/{story.id}"
                    )
                attempt += 1
            except ContextOverflowError as exc:
                # Issue #104: the agent's prompt exceeded the model context
                # window. A fresh dispatch cannot shrink the in-session context,
                # so the bugfix loop would only re-overflow — fail the stage fast
                # with a distinct failure_category="context-overflow". Prompt
                # reductions (merge-update-prompt.md) prevent recurrence; any
                # committed work on the branch is preserved (R10).
                ledger.stage_finish(
                    run_id, story.id, stage, attempt, "FAILED",
                    "context-overflow", str(tpath),
                )
                ledger.event_log(
                    run_id, story.id, "error", "controller",
                    f"{stage} failed: context window exceeded — failing fast "
                    f"(no bugfix loop): {exc}",
                )
                return "FAILED"
            except RateLimitError as exc:
                # Story 14.1-003: a Max rate-limit hit anywhere in this stage's
                # dispatch/recovery is a recoverable, time-based pause — never a
                # stage FAILED. The interrupted attempt's IN_PROGRESS row is left as
                # a crashed attempt; we wait in-process (within the cap) and retry
                # the same stage as a *fresh* attempt, or escalate _RateLimitPark
                # (beyond the cap) so the caller durably parks the run.
                if rl_ctx is None:
                    raise
                wait_s = seconds_until_reset(
                    exc.signal, now=rl_ctx.clock(), window_s=rl_ctx.opts.window_s
                )
                if not within_wait_cap(wait_s, rl_ctx.opts.rate_limit_max_wait_s):
                    raise _RateLimitPark(signal=exc.signal, waited_s=rl_waited) from exc
                rl_waited += _rate_limit_wait(
                    ledger, run_id, exc.signal, wait_s, sleep_fn=rl_ctx.sleep_fn,
                    story_id=story.id, stage=stage, probe=rl_ctx.probe,
                )
                if rl_ctx.window is not None:
                    rl_ctx.window.reopen(
                        rl_ctx.clock(), ledger.run_usage_totals(run_id)["tokens"]
                    )
                attempt += 1
                continue

        # Story 27.3-001: the change request is opened by deterministic
        # controller code once the coverage stage completes — the agent no
        # longer pushes or runs `gh pr create`/`glab mr create`. Runs after the
        # success-path commit lint above, so an amended commit message is what
        # gets pushed. A legacy agent that still reports a pr_number keeps it
        # (no double-open). If the deterministic open fails, park the story
        # rather than advance to review without a change request — the
        # committed branch is preserved (R10).
        if stage == "coverage" and pr_number is None:
            pr_number = _open_story_cr(
                story, ledger, run_id, workdir, base_ref, close_link, cr_terms,
                opts,
                body=(
                    f"Coverage gate passed for story {story.id} — change "
                    "request opened by the controller (Story 27.3-001)."
                ),
                context="post-coverage",
            )
            if pr_number is None:
                ledger.event_log(
                    run_id, story.id, "warn", "controller",
                    f"coverage done but the deterministic {cr_terms.abbr} open "
                    f"failed — parking NEEDS_ATTENTION; work preserved on "
                    f"feature/{story.id}",
                )
                return "NEEDS_ATTENTION"
            ledger.set_story_pr(run_id, story.id, pr_number)

    return "DONE"


def _bugfix_budget(stage: str, result: AgentResult | None) -> int:
    """Bugfix rounds allowed before recovery is declared exhausted (issue #527).

    The flat :data:`MAX_BUGFIX_ATTEMPTS` everywhere except a *review* rejection
    that reported ``change_count >= BUGFIX_SPREAD_THRESHOLD``. Findings spanning
    several files rarely close in two rounds — each round tends to land one
    cluster of coupled edits — so the budget scales with the spread the reviewer
    already measured (the review schema requires ``change_count``, so this reads
    a field that is always present on a schema-valid rejection).

    Every other stage keeps the constant: build/coverage/merge failures carry no
    finding spread, so their behaviour is unchanged. Anything unreadable (no
    result, a contract error's empty ``data``, a non-integer count) also falls
    back to the constant — the budget never grows on a guess.
    """
    if stage != "review" or result is None:
        return MAX_BUGFIX_ATTEMPTS
    data = getattr(result, "data", None)
    if not isinstance(data, dict):
        return MAX_BUGFIX_ATTEMPTS
    count = data.get("change_count")
    # `bool` is an `int` subclass — a True here is malformed, not a count of 1.
    if isinstance(count, bool) or not isinstance(count, int):
        return MAX_BUGFIX_ATTEMPTS
    return (
        MAX_BUGFIX_ATTEMPTS_SPREAD
        if count >= BUGFIX_SPREAD_THRESHOLD
        else MAX_BUGFIX_ATTEMPTS
    )


def _park_pushed(
    ledger: Ledger, run_id: str, story_id: str, pr_number: int | None, fix: _PushedFix
) -> str:
    """Record the ``fix pushed · …`` status row and park the story (35.5-001)."""
    _record_park_note(ledger, run_id, story_id, pr_number, fix)
    return "NEEDS_ATTENTION"


# Story 26.2-003: the park-note prefix the queue keys its job reason on.
DECISION_PARK_PREFIX = "needs decision · "


def _park_for_decision(
    story_id: str,
    ledger: Ledger,
    run_id: str,
    decisions: tuple[str, ...],
    *,
    workdir: Path | None = None,
) -> str:
    """Park a story on review findings only FX can decide (Story 26.2-003).

    The bugfix agent confirmed each finding but could not fix it inside the
    story. Commits it made for other findings are pushed, as on any park, and the
    findings with their reasoning become the story's ``park-note`` — read by
    ``sdlc status``, both dashboards and the queue job's reason. Recorded after
    the push, so it is the note that stands.
    """
    root = workdir or Path.cwd()
    branch = f"feature/{story_id}"
    count, tip = _unpushed_commits(root, branch)
    if count:
        ok, error = _try_push_branch(root, branch)
        ledger.event_log(
            run_id, story_id, "warn", "controller",
            f"{count} unpushed commit(s) pushed to {branch} ({tip})" if ok else
            f"{count} unpushed commit(s) on {branch} ({tip}) could not be pushed "
            f"({error}); kept on the local branch",
        )
    ledger.event_log(
        run_id, story_id, "warn", "controller",
        DECISION_PARK_PREFIX + "; ".join(decisions), kind="park-note",
    )
    return "NEEDS_ATTENTION"


def _exhausted_status(
    kind: str,
    stage: str,
    story_id: str,
    pr_number: int | None,
    ledger: Ledger,
    run_id: str,
    *,
    workdir: Path | None = None,
    pushed_fix: _PushedFix | None = None,
) -> str:
    """Terminal status once bounded recovery is exhausted (Story 12.1-001 AC2).

    Story 35.5-001: before anything is decided, commits the story branch holds
    that are not on ``origin`` are pushed, and the story parks ``NEEDS_ATTENTION``
    for *every* ``kind`` — as it does when a bugfix round already pushed its fix
    (``pushed_fix``). ``FAILED`` is reserved for a round that produced no commit.
    A failed push still parks (the commits stay on the branch; teardown keeps the
    worktree), and says so.

    R10: a contract failure (missing/malformed envelope) whose stage already
    produced its expected git artifact is parked ``NEEDS_ATTENTION`` for manual
    push/MR — committed work is never discarded. The artifact probe is
    stage-aware (#232): ``build``/``coverage``/``review`` look for a commit on
    ``feature/<id>``; ``merge`` looks for a landed PR via reconcile's
    ``_detect_landing`` (a commit-ahead probe cannot see a merged-away branch).
    Any other exhausted failure (a ``dispatch``/``reported`` kind, or a contract
    failure with no artifact) is an outright ``FAILED``, unchanged from before —
    a genuine no-work failure is never masked. The parking decision is recorded
    in the ledger events.
    """
    root = workdir or Path.cwd()
    branch = f"feature/{story_id}"
    count, tip = _unpushed_commits(root, branch)
    if count:
        ok, error = _try_push_branch(root, branch)
        if not ok:
            ledger.event_log(
                run_id, story_id, "warn", "controller",
                f"recovery exhausted; {count} unpushed commit(s) on {branch} ({tip}) "
                f"could not be pushed ({error}); kept on the local branch",
            )
            return "NEEDS_ATTENTION"
        ledger.event_log(
            run_id, story_id, "warn", "controller",
            f"recovery exhausted; {count} unpushed commit(s) pushed to {branch} ({tip})",
        )
        return _park_pushed(
            ledger, run_id, story_id, pr_number,
            _PushedFix(tip, awaiting_ci=pr_number is not None and _repo_has_ci_config(root)),
        )
    if pushed_fix is not None:
        ledger.event_log(
            run_id, story_id, "warn", "controller",
            f"recovery exhausted; bugfix commit {pushed_fix.sha} is on {branch}",
        )
        return _park_pushed(ledger, run_id, story_id, pr_number, pushed_fix)
    if kind == "contract" and _stage_artifact_exists(stage, story_id, pr_number):
        ledger.event_log(
            run_id, story_id, "warn", "controller",
            f"recovery exhausted but work committed on feature/{story_id} — "
            "preserved for manual push/MR (no further re-run)",
        )
        return "NEEDS_ATTENTION"
    return "FAILED"


def _make_progress_sink(
    ledger: Ledger, run_id: str, story_id: str, stage: str, attempt: int = 1
):
    """A best-effort sink that maps stream events → coalesced ledger progress rows.

    Returned callable is handed to ``dispatch_agent(on_progress=…)`` (Story
    11.1-002). It maps each stream-json event to zero or more
    :class:`~sdlc.progress.ProgressEvent`, rate-limits/de-dupes them through a
    per-stage :class:`~sdlc.progress.ProgressCoalescer`, and appends the
    survivors to the ledger. Coalescing keeps ledger writes infrequent so the
    agent stream is never materially blocked; dispatch already isolates any
    exception raised here so progress recording can never fail the run.

    It also accrues running token usage (Story 11.1-003): each usage-bearing
    event folds into a :class:`~sdlc.progress.UsageAccumulator`, and the new
    running total is written to this stage attempt's row, so a mid-stage query
    sees spend building up. The stage's terminal :func:`_record_stage_usage`
    later overwrites this with the authoritative envelope figure — final value
    wins, no double counting (both write the same columns via
    :meth:`Ledger.stage_set_usage`).
    """
    coalescer = ProgressCoalescer()
    usage = UsageAccumulator()

    def sink(event: dict) -> None:
        now = time.monotonic()
        for pe in map_stream_event(event):
            if coalescer.admit(pe, now):
                ledger.progress_log(run_id, story_id, stage, pe.kind, pe.message)
        if usage.observe(event):
            t = usage.totals
            ledger.stage_set_usage(
                run_id, story_id, stage, attempt,
                session_id=t.session_id,
                input_tokens=t.input_tokens,
                output_tokens=t.output_tokens,
                cache_read_tokens=t.cache_read_tokens,
                cache_creation_tokens=t.cache_creation_tokens,
                cost_usd=None,
            )

    return sink


# Story 14.2-001: the stages this controller actually dispatches and therefore
# routes — the four pipeline stages plus the bugfix/reask recovery agents (all
# go through the dispatch seam and receive a routed `--model`). A
# `--model-<stage>` CLI override is accepted only for these, so an override for a
# stage routing can't honour is a hard error rather than a silent no-op.
# `discovery` and `adversarial` are dispatched outside this pipeline (the
# discovery agent and the standalone adversarial-reviewer slot), so they are
# deliberately excluded here even though the profile map still defines their
# tiers for `select_model` / the adversarial Opus floor (27.2-002).
_ROUTABLE_STAGES = frozenset(
    {"build", "coverage", "review", "merge", "bugfix", "reask"}
)

# Story 20.2-002: map a dispatch stage to the pipeline role whose harness runs it
# so the ledger can record *which* harness executed each stage. The pipeline
# stages (`_STAGES`) map 1:1 to roles; the recovery stages (bugfix/reask/
# commitlint) re-dispatch the *originating* stage's agent, so callers pass that
# originating stage here rather than the recovery stage's own name. Any unknown
# stage falls back to the build role — the conservative default for a heavy
# code-producing dispatch.
_STAGE_ROLE: dict[str, str] = {
    "build": "build",
    "coverage": "coverage",
    "review": "review",
    "merge": "merge",
    "docs": "docs",
}


def _stage_harness(stage: str, opts: BuildOptions) -> str:
    """The harness name that runs ``stage`` (Story 20.2-002).

    Resolves the stage's pipeline role and looks it up in the run's per-role
    ``--harness`` map (Story 20.2-001). A role absent from the map collapses to
    the built-in default ``claude`` — today's behaviour — so a run with no
    ``--harness`` flag records every stage as ``claude``.
    """
    role = _STAGE_ROLE.get(stage, "build")
    return opts.harness_map.get(role) or DEFAULT_HARNESS


def _stage_capabilities(stage: str, opts: BuildOptions) -> Mapping[str, bool] | None:
    """The resolved capability map of the harness that runs ``stage`` (31.2-002).

    Drives the honest-usage gate in :func:`_record_stage_usage` off the harness's
    own declaration rather than a name check, so a harness that grows usage
    telemetry later (Epic-29's 29.2-003 for OpenCode) only has to flip its
    ``usage_tracking`` flag. Best-effort: an unreadable registry returns ``None``,
    which keeps today's behaviour rather than silently blanking a run's usage.
    """
    try:
        from sdlc.role_routing import default_registry_path

        return resolve_capabilities(
            resolve_harness(
                _stage_harness(stage, opts), config_path=default_registry_path()
            )
        )
    except Exception:  # noqa: BLE001 — never fail a build over a capability lookup
        return None


def _harness_dispatch_kwargs(
    harness_stage: str,
    opts: BuildOptions,
    model: str | None,
    effort: str | None = None,
) -> dict[str, object]:
    """Per-role ``--harness`` routing → dispatch kwargs (Story 20.7-001).

    Resolves the harness that runs ``harness_stage`` (the same role lookup
    :func:`_stage_harness` records in the ledger) and returns the
    ``agent_cmd``/``parser`` that route the dispatch to it — so a role mapped to
    a registry harness (e.g. ``codex``) *actually runs* that harness's argv with
    its declared parser, not just a label in the ledger. The ``builtin``/``env``
    Claude slots return ``parser=None`` so dispatch keeps its stream-json
    default, and ``model`` still decorates the Claude argv via
    :meth:`HarnessConfig.to_argv`. A registry harness owns its own argv: it
    ignores the Claude tier alias in ``model`` and instead routes *its own* model
    per stage — ``harness_stage`` is threaded into :meth:`HarnessConfig.to_argv`
    so a registry entry with a ``{model}`` placeholder launches with the model its
    ``models`` map assigns this stage (Story 20.7-004).

    Returns an **empty dict** when no ``--harness`` map is set, so the default
    path passes no ``agent_cmd``/``parser`` and dispatch is byte-identical to
    today (AC3). The registry is the repo's checked-in
    ``controller/config/harnesses.yaml`` — already validated in ``cli.py`` before
    any stage runs; an absent registry resolves the built-in Claude default.
    """
    if not opts.harness_map:
        return {}
    from sdlc.role_routing import default_registry_path

    harness = resolve_harness(
        _stage_harness(harness_stage, opts), config_path=default_registry_path()
    )
    return {
        "agent_cmd": harness.to_argv(
            model=model, stage=harness_stage, effort=effort
        ),
        "parser": None if harness.source in ("builtin", "env") else harness.parser,
    }


# Story 14.2-001: stages whose changed-files risk signal is *stable* at the
# moment their model is chosen — the story branch is already pushed, so the same
# diff (and therefore the same risk verdict) is seen on the original run and on a
# resume. `build` is deliberately excluded: its branch does not yet exist when
# its model is chosen on a fresh run, so a live-git lookup would return False on
# first build but True on resume (the branch now exists), silently changing the
# routed model between the two. `build` therefore escalates on resume-stable
# signals only: the story's *committed* 28.2-002 prediction (frozen on the
# ledger before the first dispatch and replayed verbatim on re-entry — Story
# 28.3-001), with points as the spec-derived Epic-14 fallback. `review`
# escalation still uses the risk signal (stable there).
_RISK_AWARE_STAGES = frozenset({"review"})


def _run_origin(root: Path) -> str | None:
    """The credential-free ``origin`` remote of ``root``, or None (never raises)."""
    from sdlc.queue_client import _repo_origin

    return _repo_origin(str(root))


def resolve_predict(opts: BuildOptions, override_path: Path) -> None:
    """Settle whether this build predicts, and record where that came from (34.5-002).

    Precedence: an explicit ``--predict`` / ``--no-predict`` wins in either
    direction; else the repo's ``predict:`` key in ``.sdlc-model-routing.yaml``;
    else off, exactly as before. The file is the only way a queue/fleet job —
    which replays a frozen flag vector that never carries ``--predict`` — can
    run with the same thresholds as a local build. A resume does not come through
    here: it replays the ``predict`` its run persisted.
    """
    if opts.predict_source:
        return
    repo_setting = repo_predict_setting(override_path)
    if repo_setting is None:
        opts.predict_source = "default"
        return
    opts.predict = repo_setting
    opts.predict_source = MODEL_ROUTING_OVERRIDE_FILENAME


def _routing_config_for(opts: BuildOptions) -> ModelRoutingConfig | None:
    """Resolve (and memoize) the run's model-routing config (Story 14.2-001).

    Returns None when routing is off (an explicit ``off`` profile — since Story
    28.4-001 an *unset* profile resolves to Balanced instead).

    A frozen ``model_routing_snapshot`` short-circuits resolution entirely: a
    resume replays the snapshot its original run persisted, so neither the
    profile table, the per-repo override file, nor a changed ``--model-<stage>``
    pin can move a resumed run's routing. Otherwise the override file
    (``.sdlc-model-routing.yaml`` at the working tree root) is read at most once
    per run — the result is cached on ``opts._model_config`` — so per-stage
    selection stays cheap.
    """
    cached = opts._model_config
    if cached is not _UNRESOLVED:
        return cached  # type: ignore[return-value]
    if opts.model_routing_snapshot:
        config = config_from_snapshot(opts.model_routing_snapshot)
    else:
        config = load_routing_config(
            opts.model_profile, override_path=Path(MODEL_ROUTING_OVERRIDE_FILENAME)
        )
    opts._model_config = config
    return config


def _resolve_run_routing(opts: BuildOptions) -> dict:
    """Resolve the run's routing **once** and return the snapshot to freeze (28.4-001).

    Called at run creation, before the first dispatch. Captures the profile, the
    effective per-stage map after the explicit ``--model-<stage>`` pins, the
    escalation thresholds, and whether ``SDLC_AGENT_CMD`` replaced the agent
    command wholesale — everything that decides which model a stage runs on. The
    resolved config is memoized onto ``opts`` by :func:`_routing_config_for`, so
    the rest of the run reuses this single resolution rather than re-reading the
    override file.
    """
    config = _routing_config_for(opts)
    return routing_snapshot(
        config,
        overrides=opts.model_overrides,
        agent_cmd=os.environ.get("SDLC_AGENT_CMD", ""),
        predict=opts.predict,
        predict_source=opts.predict_source,
    )


def _log_routing_banner(
    ledger: "Ledger", run_id: str, snapshot: dict, *, unattended: bool = False
) -> None:
    """Print and ledger-log the run-start routing banner (Story 28.4-001).

    The banner is the answer to "which profile governed this run": it is written
    to stderr for the live operator and to the run's events as ``source=routing``
    so ``sdlc status`` and the dashboard can show it post-hoc. Routing-off logs at
    ``warn`` — the state is expensive, so it must not read as routine info — and
    an *unattended-looking* routing-off invocation (a multi-story batch or a
    ``--budget`` ceiling, i.e. exactly the runs nobody watches) adds an explicit
    preflight warning, mirroring the ``sdlc doctor`` check.

    Best-effort: a logging failure must never fail an otherwise-good build.
    """
    try:
        off = is_routing_off(snapshot)
        lines = list(routing_banner(snapshot))
        if off and unattended:
            lines.append(
                "WARNING: routing is off on an unattended-looking run "
                "(batch > 1 story or --budget set) — every stage will bill at the "
                "CLI default model; engage a profile or run it attended"
            )
        level = "warn" if off else "info"
        for line in lines:
            print(line, file=sys.stderr)
            ledger.event_log(run_id, "", level, "routing", line)
    except Exception:  # noqa: BLE001 - visibility must never fail a build
        pass


def _story_high_risk(story: Story, opts: BuildOptions) -> bool:
    """Best-effort: does this story touch a high-risk path (Epic-08 risk_gate)?

    Used to escalate the **review** model to Opus (Story 14.2-001). The signal is
    the changed files on the story branch matched against the risk-gate patterns.
    It is consulted only for stages where the branch is already pushed (see
    ``_RISK_AWARE_STAGES``), so the same verdict is reached on the original run
    and on a resume — routing never silently changes across a resume. Entirely
    best-effort: any git/import error degrades to False so routing never fails a
    build, and it is a no-op when routing is off.
    """
    # Asks the resolved config (memoized) rather than re-reading the profile
    # string: since Story 28.4-001 an unset profile means Balanced, not off, and
    # a resumed run's routing comes from its frozen snapshot, not its profile.
    if _routing_config_for(opts) is None:
        return False
    try:
        from sdlc.risk_gate import match_high_risk

        changed = subprocess.run(
            ["git", "diff", "--name-only", f"origin/main...feature/{story.id}"],
            capture_output=True, text=True, timeout=30,
        )
        files = [ln for ln in changed.stdout.splitlines() if ln.strip()]
        if not files:
            return False
        return bool(match_high_risk(files))
    except Exception:  # noqa: BLE001 - risk detection is strictly best-effort
        return False


def _select_stage_model(
    stage: str, story: Story, opts: BuildOptions, *, escalation_steps: int = 0
) -> str | None:
    """Pick the model for ``stage`` (Story 14.2-001), or None for the CLI default.

    Precedence: an explicit ``--model-<stage>`` override wins over the map (and is
    an operator pin — never escalated); then the routing profile's
    :func:`select_model` (with the story's committed 28.2-002 prediction and a
    best-effort high-risk signal driving build/review escalation); else None when
    routing is off — in which case the dispatcher adds no ``--model`` and
    behaviour is unchanged from today.

    Story 28.3-001: escalation keys on the story's **committed** prediction (the
    ``EscalationSignal`` cached by ``_predict_story_cost`` — a fresh pre-dispatch
    forecast, or the ledger row a re-entered story already carries). The
    committed signal is resume-stable by construction, so *build* may escalate on
    it deterministically — unlike the live-git risk signal it deliberately
    ignores (see ``_RISK_AWARE_STAGES``). ``story.points`` is passed only as the
    labelled Epic-14 **fallback** for a disabled / uncalibrated / low-confidence
    predictor; with a confident prediction present it is never read as an
    escalation input.

    ``escalation_steps`` (Story 14.2-003) bumps the mapped tier up the ladder by
    that many steps, capped at the strongest tier — the cheap-first retry lever.
    It defaults to 0 (the common passing path), so the first dispatch of every
    stage runs on its cheap mapped tier; only a bugfix retry passes a positive
    count. An explicit override and the routing-off path both ignore it, so an
    operator pin and today's behaviour are never silently escalated.
    """
    override = opts.model_overrides.get(stage)
    if override:
        return override
    config = _routing_config_for(opts)
    if config is None:
        return None
    # The file-based risk signal is consulted only where the diff is stable at
    # decision time (review), so a resume routes identically to the original run.
    high_risk = _story_high_risk(story, opts) if stage in _RISK_AWARE_STAGES else False
    base = select_model(
        stage,
        config,
        fallback_points=story.points,
        high_risk=high_risk,
        signal=opts._story_predictions.get(story.id),
    )
    return escalate_model(base, escalation_steps)


def _resolved_stage_model(
    stage: str, story: Story, opts: BuildOptions, *, escalation_steps: int = 0
) -> str | None:
    """The model id the harness that runs ``stage`` will actually use (Issue #427).

    For the built-in/env Claude slot this is the routed tier alias from
    :func:`_select_stage_model`; a registry harness (e.g. ``codex``) owns its own
    per-stage model map, so :meth:`HarnessConfig.resolve_model` wins there. Shared
    by dispatch (:func:`_dispatch_stage`) and the pre-dispatch estimate/ledger
    write so the two can never resolve a different model for the same stage. The
    common Claude-only path (no ``--harness`` map) never touches the registry.
    Best-effort on the registry path: any resolve error degrades to the routed
    Claude model rather than failing a build.
    """
    claude_model = resolve_model_id(
        _select_stage_model(stage, story, opts, escalation_steps=escalation_steps)
    )
    if not opts.harness_map:
        return claude_model
    try:
        from sdlc.role_routing import default_registry_path

        harness = resolve_harness(
            _stage_harness(stage, opts), config_path=default_registry_path()
        )
    except Exception:  # noqa: BLE001 - registry resolution is best-effort
        return claude_model
    if harness.source in ("builtin", "env"):
        return claude_model
    return harness.resolve_model(stage)


def _resolved_recovery_model(
    role_stage: str,
    harness_stage: str,
    story: Story,
    opts: BuildOptions,
    *,
    escalation_steps: int = 0,
) -> str | None:
    """Model the recovery dispatch actually runs on, for the ledger row (Issue #483).

    The Claude slot routes recovery on its own cheap ``role_stage`` tier, but a
    registry harness (Story 20.7) ignores that alias and runs ``harness_stage``'s
    own mapped model — so the ledger must record the registry model for that
    stage, mirroring _dispatch_stage / _harness_dispatch_kwargs. This splits the
    two stage args that :func:`_resolved_stage_model` collapses into one: recovery
    routes Claude on ``role_stage`` (``reask``/``bugfix``) but re-dispatches the
    *originating* stage's harness (``harness_stage``). Best-effort on the registry
    path: any resolve error degrades to the routed Claude model, never failing a
    build.
    """
    claude_model = resolve_model_id(
        _select_stage_model(
            role_stage, story, opts, escalation_steps=escalation_steps
        )
    )
    if not opts.harness_map:
        return claude_model
    try:
        from sdlc.role_routing import default_registry_path

        harness = resolve_harness(
            _stage_harness(harness_stage, opts), config_path=default_registry_path()
        )
    except Exception:  # noqa: BLE001 - registry resolution is best-effort
        return claude_model
    if harness.source in ("builtin", "env"):
        return claude_model
    return harness.resolve_model(harness_stage)


def _resolved_stage_effort(
    stage: str,
    story: Story,
    opts: BuildOptions,
    *,
    escalation_steps: int = 0,
    harness_stage: str | None = None,
) -> EffortChoice:
    """The ``--effort`` level ``stage`` dispatches with (Story 34.4-001).

    The routing map's per-stage level, climbed with ``escalation_steps`` in step
    with the tier, then dropped (with a reason the caller logs at ``debug``) when
    the model cannot take it (Haiku 4.5) or the harness that runs it does not
    declare ``effort_aware`` — a registry harness such as codex, or an
    ``SDLC_AGENT_CMD`` override that owns its own command. ``harness_stage``
    names the stage whose harness runs the dispatch (recovery stages re-dispatch
    their originating stage's harness); it defaults to ``stage``.
    """
    model = resolve_model_id(
        _select_stage_model(stage, story, opts, escalation_steps=escalation_steps)
    )
    choice = select_effort(
        stage, _routing_config_for(opts), model, escalation_steps=escalation_steps
    )
    if choice.level is None:
        return choice
    harness_stage = harness_stage or stage
    if opts.harness_map:
        try:
            from sdlc.capability import resolve_capabilities
            from sdlc.role_routing import default_registry_path

            harness = resolve_harness(
                _stage_harness(harness_stage, opts),
                config_path=default_registry_path(),
            )
            supported = resolve_capabilities(harness).get("effort_aware", False)
            owner = f"harness {harness.name}"
        except Exception:  # noqa: BLE001 - registry resolution is best-effort
            return choice
    else:
        supported = not os.environ.get("SDLC_AGENT_CMD")
        owner = "SDLC_AGENT_CMD"
    if supported:
        return choice
    return EffortChoice(
        reason=f"effort {choice.level} omitted for {stage}: {owner} does not "
        "declare effort_aware"
    )


def _log_effort_held(
    ledger: Ledger, run_id: str, story_id: str, choice: EffortChoice
) -> None:
    """Say at ``info`` that the stage's effort ceiling held a retry's climb back."""
    if choice.held:
        ledger.event_log(run_id, story_id, "info", "controller", choice.held)


def _log_effort_omission(
    ledger: Ledger, run_id: str, story_id: str, choice: EffortChoice
) -> None:
    """Say at ``debug`` why a configured effort level was not passed."""
    if choice.level is None and choice.reason:
        ledger.event_log(run_id, story_id, "debug", "controller", choice.reason)


def _model_tier(model: str | None) -> str:
    """Classify a model id into its tier for usage, cost and escalation grouping.

    Routing yields the Claude tier aliases (``haiku``/``sonnet``/``opus``)
    directly, but an operator pin, a served id or a per-repo override can name a
    full id (e.g. ``claude-opus-4-8``, ``claude-fable-5-1``). The configured
    ``TIER_MODEL_IDS`` are matched exactly first; any other Claude id falls to the
    tier-substring rule, so older generations keep folding into their tier. A
    registry harness's own id (e.g. ``gpt-6-astra``) matches no tier and returns
    unchanged, so the rate lookup falls through to ``DEFAULT_USD_PER_MILLION_TOKENS``.
    """
    if not model:
        return ""
    for tier, tier_id in TIER_MODEL_IDS.items():
        if model == tier_id:
            return tier
    lowered = model.lower()
    for tier in ("haiku", "sonnet", "opus", "fable"):
        if tier in lowered:
            return tier
    return model


def _dispatch_stage(
    stage: str,
    story: Story,
    opts: BuildOptions,
    pr_number: int | None,
    dispatch: Dispatcher,
    transcript_path: Path | None = None,
    on_progress=None,
    *,
    escalation_steps: int = 0,
    close_link: str | None = None,
    cr_terms: ChangeRequestTerms = GITHUB_CR_TERMS,
    base_ref: str = "origin/main",
    precheck: "coverage_precheck.PrecheckResult | None" = None,
    review_packet: str | None = None,
    ci_gate: _MergeCIGate | None = None,
) -> tuple[bool, AgentResult | None, str, str]:
    """Dispatch one stage's agent and classify the outcome.

    Returns ``(ok, result, failure_summary, kind)``. ``ok`` is False on a
    dispatch error, a schema-invalid response (caught here, never passed
    downstream), or an agent that reported a non-success status for its stage.
    ``kind`` names the failure cause — ``"contract"`` / ``"dispatch"`` /
    ``"reported"`` (empty on success) — so the caller can treat an unparseable
    result that nonetheless committed work as recoverable rather than discard it
    (R10). ``on_progress`` (Story 11.1-002) is forwarded to the dispatcher so the
    streamed stage emits sub-stage progress to the ledger. ``precheck`` (Story
    27.3-001) carries the deterministic pre-check numbers into a dispatched
    coverage agent's prompt; ``None`` for every other stage or an inconclusive
    pre-check. ``ci_gate`` (issue #740) is the merge CI gate's verdict on the
    current head, told to the merge agent so it never re-derives it.
    """
    prompt = _render_stage_prompt(
        stage, story, opts, pr_number, close_link=close_link,
        cr_terms=cr_terms, base_ref=base_ref, precheck=precheck,
        review_packet=review_packet, ci_gate=ci_gate,
    )
    # Issue #427: resolve the effective model through the shared helper so
    # dispatch and the pre-dispatch estimate/ledger write can never diverge. For
    # the built-in/env Claude slot this is the routed tier alias (identical to the
    # prior _select_stage_model call); a registry harness's own model id is inert
    # here — to_argv (registry branch) and resolve_agent_cmd (agent_cmd present)
    # both ignore the passed model — so dispatch stays byte-identical.
    model = _resolved_stage_model(stage, story, opts, escalation_steps=escalation_steps)
    # Story 20.7-001: route this stage to its mapped harness's argv/parser when a
    # `--harness` map is set; empty (the default path) leaves dispatch unchanged.
    effort = _resolved_stage_effort(
        stage, story, opts, escalation_steps=escalation_steps
    ).level
    harness_kwargs = _harness_dispatch_kwargs(stage, opts, model, effort)
    # Only a real level is passed, so a dispatcher without the kwarg is untouched.
    if effort:
        harness_kwargs["effort"] = effort
    try:
        result = dispatch(
            stage, prompt, story=story, model=model,
            transcript_path=transcript_path, on_progress=on_progress,
            **harness_kwargs,
        )
    except RateLimitError:
        # Story 14.1-003: a Max rate-limit hit is a recoverable, time-based pause,
        # NOT a stage failure — let it propagate past the bugfix loop so a throttle
        # never burns a bugfix attempt. The caller (run_build/run_resume) waits or
        # durably parks. Re-raised before the AgentDispatchError catch below since
        # RateLimitError subclasses it.
        raise
    except ContextOverflowError:
        # Issue #104: a context-window overflow is unshrinkable in-session — let
        # it propagate past the generic AgentDispatchError catch so _run_story
        # fails the stage fast instead of re-overflowing through the bugfix loop.
        # Re-raised before the AgentDispatchError catch since it subclasses it.
        raise
    except ContractError as exc:
        # Malformed / schema-invalid agent output is a build failure. Issue #480
        # (defect 1): the original session still burned tokens/cost — parsers.py
        # _validate_with_telemetry (#435) tags them onto the exception. Carry them
        # back on a data-less AgentResult so the caller's terminal
        # _record_stage_usage persists the ORIGINAL session's usage on this
        # (stage, attempt) row instead of orphaning it. ``data={}`` / empty raw
        # keep the FAILED path from mistaking this for a valid envelope — the
        # contract path only reads ``result`` for usage, never ``.data``.
        failed = AgentResult(
            agent_type=stage,
            data={},
            raw="",
            usage=getattr(exc, "usage", None),
            cost_usd=getattr(exc, "cost_usd", None),
            usage_available=getattr(exc, "usage_available", True),
            # Story 28.1-002: and the model that burned them. The envelope re-ask
            # below finishes *this* row DONE while keeping its usage, so without
            # the model here a recovered stage lands DONE with `model` NULL.
            model=getattr(exc, "model", None),
        )
        return False, failed, f"contract violation: {exc}", "contract"
    except AgentDispatchError as exc:
        return False, None, f"dispatch error: {exc}", "dispatch"

    if not _stage_succeeded(stage, result.data):
        # Story 12.3-003: a merge blocked only by the high-risk human-approval
        # gate is not a generic stage failure — it is a run waiting on FX. Tag
        # it ``awaiting_approval`` so the caller short-circuits before the bugfix
        # loop (which cannot self-approve) and parks it as a distinct,
        # non-FAILED terminal rather than exhausting into FAILED.
        if _merge_awaiting_approval(stage, result.data):
            kind = "awaiting_approval"
        elif _merge_checks_pending(stage, result.data):
            # Issue #794: checks pending on a head the merge agent pushed — the
            # caller re-polls the CI gate and retries the merge, no bugfix.
            kind = "checks_pending"
        else:
            # Story 35.5-003: a policy refusal is the operator's call, never a
            # bugfix round's — the caller parks it.
            kind = _merge_refusal_kind(stage, result.data) or "reported"
        return False, result, _stage_failure_summary(stage, result.data), kind
    return True, result, "", ""


def _render_stage_prompt(
    stage: str,
    story: Story,
    opts: BuildOptions,
    pr_number: int | None,
    close_link: str | None = None,
    *,
    cr_terms: ChangeRequestTerms = GITHUB_CR_TERMS,
    base_ref: str = "origin/main",
    precheck: "coverage_precheck.PrecheckResult | None" = None,
    review_packet: str | None = None,
    ci_gate: _MergeCIGate | None = None,
) -> str:
    if stage == "build":
        return render_build_prompt(
            story, opts, close_link=close_link, cr_terms=cr_terms, base_ref=base_ref
        )
    if stage == "coverage":
        return render_coverage_prompt(
            story, opts, close_link=close_link, cr_terms=cr_terms, precheck=precheck
        )
    if stage == "review":
        return render_review_prompt(story, pr_number, packet=review_packet)
    return render_merge_prompt(
        story, pr_number, cr_terms=cr_terms,
        ci_status=ci_gate.status if ci_gate is not None else None,
        ci_configured=ci_gate.ci_configured if ci_gate is not None else False,
    )


def _stage_succeeded(stage: str, data: dict) -> bool:
    """Interpret a stage's schema-valid response as success or failure."""
    if stage == "build":
        return data.get("build_status") == "SUCCESS"
    if stage == "coverage":
        return data.get("coverage_status") != "FAIL"
    if stage == "review":
        return data.get("final_status") == "APPROVED"
    if stage == "merge":
        return _merge_landed(data)
    return False


def _merge_landed(data: dict) -> bool:
    """True when a merge response means the change request is on the base branch.

    ``MERGED`` is the agent merging it here. ``SKIPPED`` *carrying a merge_sha*
    is the idempotent case: the PR had already landed (a retried earlier stage
    re-entered merge, or a resume replayed it), so the agent verified the merge
    and reported the landing sha instead of merging again. Both leave the stage
    at its goal state (issue #586, run 570d5db3 — PR #588 was already merged, so
    the MERGED-only check logged ``merge-error`` and dropped a landed fix into
    the bugfix loop).

    A SKIPPED response with no sha stays a failure: that is an agent that merged
    nothing and knows of no merge — e.g. run 6212933d (story 27.1-003), where it
    ``cd``'d into the wrong directory and skipped. So does a high-risk approval
    block, which reports FAILED with an empty sha (Story 12.3-003).
    """
    status = data.get("merge_status")
    if status == "MERGED":
        return True
    sha = data.get("merge_sha")
    return status == "SKIPPED" and isinstance(sha, str) and bool(sha.strip())


def _stage_failure_summary(stage: str, data: dict) -> str:
    if stage == "build":
        return data.get("error_summary", "build reported FAILED")
    if stage == "merge" and _merge_awaiting_approval(stage, data):
        return "merge blocked awaiting human approval (high-risk gate)"
    if _merge_refusal_kind(stage, data) is not None:
        return f"merge refused by policy: {_merge_refusal_text(data)}"
    return f"{stage} reported non-success status"


# Markers a merge agent uses to signal a high-risk human-approval block. The
# merge schema enum is only MERGED|FAILED|SKIPPED (re-enumerating it is a
# non-goal), so the block is surfaced *additively* — a ``block_reason`` field
# (extra properties are allowed) and/or the marker named in free text.
_AWAITING_APPROVAL_MARKERS = ("BLOCKED_HIGH_RISK", "AWAITING_APPROVAL")
# Free-text fields a merge agent might name the block in when it omits the
# explicit ``block_reason`` field.
_BLOCK_TEXT_FIELDS = ("block_reason", "error_summary", "detail", "summary", "notes")


def _merge_awaiting_approval(stage: str, data: dict) -> bool:
    """True when a non-success merge response is a high-risk approval block (12.3-003).

    A PR carrying ``risk:high`` (from ``risk_gate.py`` /
    ``.github/workflows/risk-gate.yml``) with no ``risk-approved`` label or
    ``risk-approver`` review is blocked pending FX's manual approval, not a
    fixable failure. Only the ``merge`` stage can be awaiting approval. The
    primary signal is an additive ``block_reason`` field equal to a known marker
    (case-insensitive); a free-text fallback recognizes the marker embedded in
    other reason fields, so the signal survives even when the agent narrates it.
    """
    if stage != "merge":
        return False
    reason = str(data.get("block_reason", "")).strip().upper()
    if reason in _AWAITING_APPROVAL_MARKERS:
        return True
    haystack = " ".join(str(data.get(k, "")) for k in _BLOCK_TEXT_FIELDS).upper()
    return any(marker in haystack for marker in _AWAITING_APPROVAL_MARKERS)


# Story 35.5-003: a merge the forge or the controller's deny floor refused on
# policy grounds — the #653 `--admin` deny rule, branch protection, a missing
# `risk-approved` label. None of these is a defect the bugfix agent can fix; the
# operator decides. The first two are what the harness and `gh`/`glab` themselves
# say (run 46e76670: MERGE_COMMAND_BLOCKED_PERMISSION after a denied `--admin`).
_POLICY_REFUSAL_PATTERNS = (
    _POLICY_REFUSED_MARKER, "MERGE_COMMAND_BLOCKED", "--ADMIN", "BRANCH PROTECTION",
    "PROTECTED BRANCH", "BRANCH POLICY", "HAS BEEN DENIED", "PERMISSION DENIED",
    "RISK-APPROVED",
)


def _merge_refusal_text(data: dict) -> str:
    """The refusal wording a merge response carries, in the order the agent gave it."""
    parts = [str(data.get(k, "")).strip() for k in _BLOCK_TEXT_FIELDS]
    return "; ".join(p for p in parts if p) or "no reason given"


def _classify_merge_refusal(text: str) -> str | None:
    """``awaiting_approval`` / ``policy_refused`` when ``text`` is a policy refusal, else None.

    A refusal naming the missing ``risk-approved`` label is the high-risk gate
    waiting on FX (the existing AWAITING_APPROVAL park); any other policy marker
    is a refusal only the operator can lift.
    """
    upper = text.upper()
    if not any(pattern in upper for pattern in _POLICY_REFUSAL_PATTERNS):
        return None
    return "awaiting_approval" if "RISK-APPROVED" in upper else "policy_refused"


def _merge_refusal_kind(stage: str, data: dict) -> str | None:
    """:func:`_classify_merge_refusal` over a non-success merge response (merge only)."""
    if stage != "merge":
        return None
    return _classify_merge_refusal(_merge_refusal_text(data))


# Issue #794: the merge agent pushed a head itself (a drift merge for a real
# conflict) and had to answer while the forge's checks on it were still
# running. The explicit marker is what the merge prompt asks for; the free-text
# patterns are how run 60c2947e's agent (story 34.4-001) described the same
# situation before the marker existed.
_CHECKS_PENDING_MARKER = "CHECKS_PENDING"
_CHECKS_PENDING_PATTERNS = (
    "CHECKS_PENDING", "REQUIRES_PASSING_CHECKS", "CHECKS STILL RUNNING",
    "CHECKS ARE STILL RUNNING", "CHECKS IN PROGRESS", "PIPELINE STILL RUNNING",
)


def _merge_checks_pending(stage: str, data: dict) -> bool:
    """True when a non-success merge response says checks are pending on a head
    the agent pushed (issue #794) — a re-gate condition, never a bugfix one.

    Only the ``merge`` stage can report it. The explicit ``block_reason`` marker
    is primary; the free-text fallback mirrors :func:`_merge_awaiting_approval`
    so an agent that narrates the block is still routed correctly. A high-risk
    block is checked first by the caller and never reaches here.
    """
    if stage != "merge":
        return False
    reason = str(data.get("block_reason", "")).strip().upper()
    if reason == _CHECKS_PENDING_MARKER:
        return True
    haystack = " ".join(str(data.get(k, "")) for k in _BLOCK_TEXT_FIELDS).upper()
    return any(pattern in haystack for pattern in _CHECKS_PENDING_PATTERNS)


# The check/job name the high-risk gate publishes on a change request, per
# host: the GitHub workflow job (`.github/workflows/risk-gate.yml` →
# `name: High-risk file approval gate`) and the GitLab CI template job
# (`templates/gitlab-ci.yml` → `risk-gate`). Matched case-insensitively.
_GATE_CHECK_NAMES = frozenset({"high-risk file approval gate", "risk-gate"})


def _gate_only_block(view: ChangeRequestChecks) -> bool:
    """True when a CR's own state says it is blocked *solely* by the high-risk gate.

    Story 25.1-001: the deterministic, host-side complement to
    :func:`_merge_awaiting_approval`. The agent-text detection proved
    path-dependent — on the epic-23 resume (run ``0541804d``) the gate check was
    already red when the merge stage re-entered, so the pre-dispatch CI-gate
    block (Story 23.2-002) fired first and no agent ``block_reason`` ever
    existed to parse. The authoritative signal is the CR itself: the
    ``risk:high`` label with no ``risk-approved`` label, every failing check
    being the gate's own check, and no *other* check still pending (an
    in-flight check could yet fail — parking then would be a false positive;
    the normal failure path re-polls instead).
    """
    labels = {label.strip().lower() for label in view.labels}
    if RISK_LABEL not in labels or RISK_APPROVED_LABEL in labels:
        return False
    failing = [name for name, status in view.checks if status == CR_FAILED]
    if not failing:
        return False
    if any(name.strip().lower() not in _GATE_CHECK_NAMES for name in failing):
        return False
    return not any(
        status == CR_PENDING and name.strip().lower() not in _GATE_CHECK_NAMES
        for name, status in view.checks
    )


def _gate_red_others_pending(view: ChangeRequestChecks) -> bool:
    """True when the only red checks are the risk gate's and another check is pending.

    Issue #719: the rollup reads ``failed`` as soon as the human gate is red, but
    :func:`_gate_only_block` refuses to park while any other check is in flight.
    The merge CI gate keeps polling in that state until the pending checks settle.
    """
    failing = [name for name, status in view.checks if status == CR_FAILED]
    if not failing or any(n.strip().lower() not in _GATE_CHECK_NAMES for n in failing):
        return False
    return any(status == CR_PENDING for _, status in view.checks)


def _merge_gate_only_block(
    ledger: Ledger, run_id: str, story: Story, pr_number: int | None
) -> bool:
    """Re-check a failed merge against the CR's own gate state (Story 25.1-001).

    Reads the CR's labels + named check states through the best-effort
    :func:`build_issue.change_request_checks` seam and applies
    :func:`_gate_only_block`. An unmapped story or any host failure reads as
    False, so the existing failure routing is unchanged whenever the CR cannot
    be consulted.
    """
    if pr_number is None:
        return False
    view = build_issue.change_request_checks(ledger, story.id, pr_number)
    if view is None or not _gate_only_block(view):
        return False
    ledger.event_log(
        run_id, story.id, "info", "controller",
        "merge re-check: CR blocked solely by the high-risk approval gate "
        f"(risk:high unapproved, cr=#{pr_number}) — treating as awaiting approval",
    )
    return True


@dataclass(frozen=True)
class _ControllerMerge:
    """The outcome of the controller's own merge attempt (Story 35.5-003).

    ``merged`` carries a synthetic ``MERGED`` result (no agent ran); ``refused``
    names the park kind (``awaiting_approval`` / ``policy_refused``) with the
    host's refusal text in ``reason``. Neither set means the merge was not
    attempted or failed for a non-policy reason, and the merge agent handles it.
    """

    merged: AgentResult | None = None
    refused: str | None = None
    reason: str = ""


def _high_risk_unapproved(labels: tuple[str, ...]) -> bool:
    """True when ``labels`` carry ``risk:high`` without ``risk-approved``."""
    names = {label.strip().lower() for label in labels}
    return RISK_LABEL in names and RISK_APPROVED_LABEL not in names


def _controller_merge(
    stage: str,
    gate: _MergeCIGate | None,
    ledger: Ledger,
    run_id: str,
    story: Story,
    pr_number: int | None,
) -> _ControllerMerge:
    """Merge an approved, green, cleanly mergeable CR through the host adapter.

    Story 35.5-003: review returned ``APPROVED`` and the merge CI gate passed by
    the time this runs, so the only open questions are the host's — is the CR
    cleanly mergeable, and does it carry a high-risk block. When both are fine
    the controller calls ``cr_merge`` itself and no merge agent is dispatched
    (fleet job 3, run 46e76670: a Haiku agent fumbled a merge the controller
    could have made). Anything short of a clean, unblocked CR — behind base,
    conflicts, drift, an unreadable host — is the merge agent's, as before. A
    refusal that reads as policy is returned as such so the caller parks it
    instead of starting a bugfix round; any other host error falls back to the
    agent.
    """
    if stage != "merge" or pr_number is None or gate is None or gate.verdict != _GATE_PASS:
        return _ControllerMerge()
    view = build_issue.change_request_mergeability(ledger, story.id, pr_number)
    if view is None or not view.clean or _high_risk_unapproved(view.labels):
        why = "host state unreadable" if view is None else (view.detail or "not clean")
        ledger.event_log(
            run_id, story.id, "info", "controller",
            f"merge by the controller skipped ({why}, cr=#{pr_number}) — "
            "dispatching the merge agent",
        )
        return _ControllerMerge()
    try:
        cr = build_issue.change_request_merge(ledger, story.id, pr_number)
    except IssueHostError as exc:
        refused = _classify_merge_refusal(str(exc))
        if refused is not None:
            return _ControllerMerge(refused=refused, reason=str(exc))
        ledger.event_log(
            run_id, story.id, "warn", "controller",
            f"merge by the controller failed ({exc}) — dispatching the merge agent",
        )
        return _ControllerMerge()
    if cr is None:
        return _ControllerMerge()
    if not cr.merge_sha:
        ledger.event_log(
            run_id, story.id, "warn", "controller",
            f"cr=#{pr_number} merged by the controller but the host reported no "
            "landing sha — none recorded",
        )
    ledger.event_log(
        run_id, story.id, "info", "controller",
        f"cr=#{pr_number} merged by the controller via cr_merge on {cr.host} — "
        "no merge agent dispatched",
    )
    return _ControllerMerge(merged=AgentResult(
        agent_type="merge",
        data={
            "pr_number": pr_number,
            "merge_status": "MERGED",
            "merge_sha": cr.merge_sha or "",
            "merged_at": datetime.now(timezone.utc).isoformat(),
        },
        raw="",
    ))


@dataclass(frozen=True)
class _CIRerunRegate:
    """The merge CI gate re-polled after a bugfix round that committed nothing (35.5-007).

    ``green`` retries the merge; ``park`` is the story's terminal status
    (``AWAITING_APPROVAL`` for a gate-only block, ``NEEDS_ATTENTION`` awaiting
    CI); ``failure`` names the still-red check for the next round. None set:
    the existing exhausted path decides.
    """

    green: bool = False
    park: str | None = None
    failure: str = ""


def _regate_after_ci_rerun(
    story: Story,
    ledger: Ledger,
    run_id: str,
    pr_number: int | None,
    opts: _CIGateOptions,
    cr_terms: ChangeRequestTerms,
    root: Path,
) -> _CIRerunRegate:
    """Re-poll the merge CI gate on the same head after a no-commit bugfix round.

    Story 35.5-007 (fleet job 43): a bugfix agent that re-ran a timed-out or
    cancelled job has nothing to commit, so its round is never ``fixed`` — and
    the story read FAILED with every check green, or with only the high-risk
    gate red. The gate (:func:`_run_merge_ci_gate`, same grace and cap) decides
    instead: green retries the merge, a gate-only block parks
    ``AWAITING_APPROVAL``, a lapsed cap parks "awaiting CI" as 35.5-001 does,
    and a non-gate red hands that check's name to the next round.
    """
    gate = _run_merge_ci_gate("merge", ledger, run_id, story, pr_number, opts, repo_root=root)
    if gate is None:
        return _CIRerunRegate()
    if gate.verdict == _GATE_PASS:
        ledger.event_log(
            run_id, story.id, "success", "controller",
            "merge CI gate passed after a bugfix round that re-ran CI without a "
            "commit — retrying the merge",
        )
        return _CIRerunRegate(green=True)
    if gate.status == CR_PENDING:
        sha = _remote_tracking_sha(root, f"feature/{story.id}") or ""
        ledger.event_log(
            run_id, story.id, "info", "controller",
            _park_note_label(sha, pr_number, "awaiting CI", lead="CI re-run"),
            kind="park-note",
        )
        return _CIRerunRegate(park="NEEDS_ATTENTION")
    if _merge_gate_only_block(ledger, run_id, story, pr_number):
        return _CIRerunRegate(park=_park_merge_refusal(
            ledger, run_id, story, pr_number, cr_terms, "awaiting_approval", gate.reason
        ))
    if gate.status not in (CR_FAILED, CR_UNKNOWN):
        return _CIRerunRegate()
    view = build_issue.change_request_checks(ledger, story.id, pr_number)
    red = [
        name for name, status in (view.checks if view is not None else ())
        if status == CR_FAILED and name.strip().lower() not in _GATE_CHECK_NAMES
    ]
    checks = f"check(s) {', '.join(red)}" if red else "pipeline"
    return _CIRerunRegate(failure=(
        f"CI {checks} still red on feature/{story.id} after a bugfix round that "
        "re-ran CI without a commit; fix what it reports"
    ))


def _park_merge_refusal(
    ledger: Ledger, run_id: str, story: Story, pr_number: int | None,
    cr_terms: ChangeRequestTerms, kind: str, failure: str,
) -> str:
    """Log a policy-refused merge with the operator's command; return the park status.

    Story 35.5-003: ``awaiting_approval`` (the missing ``risk-approved`` label)
    parks AWAITING_APPROVAL, every other policy refusal NEEDS_ATTENTION. Either
    way the refusal text and the command that merges the CR by hand reach the
    ledger, and no bugfix round runs — so the job's fix-round budget is untouched.
    The committed work and open CR are preserved (R10).
    """
    command = (
        build_issue.change_request_merge_command(ledger, story.id, pr_number)
        if pr_number is not None else None
    ) or f"merge {cr_terms.abbr} #{pr_number} with the {cr_terms.host} CLI"
    status = "AWAITING_APPROVAL" if kind == "awaiting_approval" else "NEEDS_ATTENTION"
    ledger.event_log(
        run_id, story.id, "warn", "controller",
        f"merge blocked by policy — parking {status} without a bugfix round; "
        f"refusal: {failure}; once policy allows, merge it with: {command}",
    )
    return status


def _manual_acceptance_block(story: Story) -> bool:
    """True when ``story``'s merge stage must never be dispatched (issue #728).

    A manual-acceptance story's acceptance criteria call for a human's own
    subjective verdict (e.g. "same person across all 5 photos: yes or no").
    Unlike the high-risk gate above, this reads only the epic-parsed
    ``story.manual`` flag — never an agent's report — so nothing a build/
    coverage/review agent writes (including a fabricated verdict) can move a
    manual-acceptance story past this gate.
    """
    return story.manual


def _record_stage_usage(
    ledger: Ledger,
    run_id: str,
    story_id: str,
    stage: str,
    attempt: int,
    result: AgentResult | None,
    *,
    capabilities: Mapping[str, bool] | None = None,
) -> None:
    """Persist a stage's token/cost usage — and its verified model — from its result.

    Maps the agent envelope's usage keys (``cache_read_input_tokens`` etc.) to
    the ledger's column names. Skipped entirely when the agent emitted plain
    text (custom ``SDLC_AGENT_CMD``) and carried no usage.

    Story 28.1-002: the envelope's observed model is written first, and
    independently of usage. It is the single terminal hook every dispatched stage
    passes through — primary (success, schema-valid failure *and* contract
    violation), ``reask``, ``commitlint`` and ``bugfix`` — so recording it here
    lands a non-NULL ``stages.model`` on every stage type without threading the
    model through each call site. A harness with no model telemetry writes nothing, leaving the
    model ``stage_start`` resolved from the registry / routing profile in place.

    Story 31.2-002: ``capabilities`` is the dispatching harness's resolved
    capability map. A harness that does not declare ``usage_tracking`` records
    *nothing* on the usage columns — they stay NULL and every surface renders "—"
    — rather than persisting figures it is not entitled to report or a fabricated
    zero that would make the arm look free. Model telemetry above is a separate
    axis and is recorded either way. ``None`` (no map resolved) keeps today's
    behaviour for the built-in dispatch seam.
    """
    if result is None:
        return
    if result.model:
        ledger.stage_set_model(run_id, story_id, stage, attempt, result.model)
    if not usage_is_tracked(capabilities):
        return
    if result.usage is None and result.cost_usd is None:
        return
    u = result.usage or {}
    ledger.stage_set_usage(
        run_id, story_id, stage, attempt,
        session_id=result.session_id,
        input_tokens=u.get("input_tokens"),
        output_tokens=u.get("output_tokens"),
        cache_read_tokens=u.get("cache_read_input_tokens"),
        cache_creation_tokens=u.get("cache_creation_input_tokens"),
        cost_usd=result.cost_usd,
    )


# Map of the agent envelope's usage keys (Story 14.1-002 reconciliation reads the
# same keys _record_stage_usage maps to the ledger columns).
_RESULT_USAGE_KEYS = (
    "input_tokens", "output_tokens",
    "cache_read_input_tokens", "cache_creation_input_tokens",
)


def _result_total_tokens(result: AgentResult | None) -> int | None:
    """Sum the four token components of an AgentResult's usage envelope, or None.

    None (not 0) means the agent carried no usage (plain-text custom agent), so
    reconciliation is skipped rather than comparing against a misleading zero.
    """
    if result is None or result.usage is None:
        return None
    vals = [result.usage.get(k) for k in _RESULT_USAGE_KEYS]
    if all(v is None for v in vals):
        return None
    return sum(int(v or 0) for v in vals)


def _estimate_stage_cost(
    stage: str,
    story: Story,
    opts: BuildOptions,
    pr_number: int | None,
    ledger: Ledger,
    run_id: str,
    attempt: int,
    *,
    harness: str | None = None,
    model: str | None = None,
) -> StageEstimate | None:
    """Estimate + record a stage's usage before dispatch (Story 14.1-002).

    Renders the same prompt the dispatcher will send, estimates its total usage
    (calibrating against the ledger's historical per-stage average when present),
    records the estimate on the stage row, and logs a notional-$ info event.
    Issue #427: the token forecast calibrates from same-``harness``+``model``
    history via :meth:`Ledger.historical_stage_tokens`'s fallback ladder, and the
    notional dollar figure uses the resolved model's blended rate instead of the
    flat default. Entirely best-effort: any failure (render/DB error) degrades to
    None so a bad estimate never breaks a build — the stage dispatches exactly as
    today.
    """
    try:
        prompt = _render_stage_prompt(stage, story, opts, pr_number)
        calibration = ledger.historical_stage_tokens(
            stage, harness=harness, model=model
        )
        historical = calibration[0] if calibration is not None else None
        rate = blended_usd_per_million(model)
        est = estimate_stage(
            stage, prompt,
            config=CostEstimateConfig(usd_per_million_tokens=rate),
            historical_tokens=historical,
        )
        ledger.stage_set_estimate(
            run_id, story.id, stage, attempt,
            estimated_tokens=est.estimated_tokens,
            estimated_cost_usd=est.estimated_cost_usd,
        )
        suffix = ""
        if est.calibrated and calibration is not None:
            suffix = f" [calibrated from history: {calibration[1]}]"
        ledger.event_log(
            run_id, story.id, "info", "controller",
            f"{stage} pre-dispatch estimate: ~{est.estimated_tokens} tokens "
            f"({notional_cost_label(est.estimated_cost_usd)})"
            + suffix,
        )
        return est
    except Exception:  # noqa: BLE001 - estimation is best-effort, never fatal
        return None


def _over_cost_threshold(
    estimate: StageEstimate | None, opts: BuildOptions
) -> bool:
    """Whether a stage estimate crosses the configured per-stage threshold.

    A threshold of 0 (the default) means "no gate" — the estimate is still
    computed and recorded, but never warns or gates (behaviour unchanged).
    """
    return (
        estimate is not None
        and opts.cost_estimate_threshold > 0
        and estimate.estimated_tokens >= opts.cost_estimate_threshold
    )


def _reconcile_estimate(
    ledger: Ledger,
    run_id: str,
    story_id: str,
    stage: str,
    estimate: StageEstimate | None,
    result: AgentResult | None,
) -> None:
    """Log estimate-vs-actual once the authoritative usage is known (14.1-002).

    The persisted reconciliation is the estimate + actual columns on the same
    stage row (written by :meth:`Ledger.stage_set_estimate` /
    :meth:`Ledger.stage_set_usage`); this surfaces the delta as a calibration
    event. No-op when there is no estimate or the agent carried no usage.
    """
    if estimate is None:
        return
    actual = _result_total_tokens(result)
    if actual is None:
        return
    pct = (
        (actual - estimate.estimated_tokens) / estimate.estimated_tokens * 100.0
        if estimate.estimated_tokens
        else 0.0
    )
    ledger.event_log(
        run_id, story_id, "info", "controller",
        f"{stage} estimate reconciled: est ~{estimate.estimated_tokens} vs "
        f"actual {actual} tokens ({pct:+.0f}%)",
    )


def _extract_pr(result: AgentResult | None, current: int | None) -> int | None:
    """The run's change-request number after a stage.

    Issue #731: the number the controller already holds — it opened the change
    request itself (Story 27.3-001) or recorded it from an earlier stage — is
    authoritative. An agent's self-reported ``pr_number`` is adopted only when
    the controller has none: on 2026-09-27 a reviewer reported the *issue*
    number, it overwrote the real one, and the merge gate went blind.
    """
    if current is not None:
        return current
    if result is None:
        return None
    pr = result.data.get("pr_number")
    return pr if isinstance(pr, int) and not isinstance(pr, bool) else None


def _adopt_pr(
    ledger: "Ledger",
    run_id: str,
    story_id: str,
    result: AgentResult | None,
    current: int | None,
) -> int | None:
    """:func:`_extract_pr`, plus forge verification when the controller holds none.

    A held number stays authoritative; a disagreeing report logs a ``warn`` (#731).
    Issue #1006: with no held number the CR is resolved from ``feature/<story>``
    on the forge; an agent-reported number is adopted only when the forge shows
    it is that branch's CR; a report the forge contradicts is rejected, and one it
    cannot check is adopted with a ``warn``.
    """
    reported = result.data.get("pr_number") if result is not None else None
    if not isinstance(reported, int) or isinstance(reported, bool):
        reported = None
    if current is not None:
        if reported is not None and reported != current:
            ledger.event_log(
                run_id, story_id, "warn", "controller",
                f"agent reported pr_number #{reported} but the controller's change "
                f"request is #{current} — keeping #{current}",
            )
        return current

    branch = f"feature/{story_id}"
    found = build_issue.change_request_find(ledger, story_id, branch)
    if found is not None and str(found.ref).isdigit():
        number = int(found.ref)
        if reported is not None and reported != number:
            ledger.event_log(
                run_id, story_id, "warn", "controller",
                f"agent reported pr_number #{reported} but {branch} has change "
                f"request #{number} on the forge — using #{number}",
            )
        return number
    if reported is None:
        return None
    cr = build_issue.change_request_view(ledger, story_id, reported)
    if cr is None or not cr.source_branch:
        # Forge unreachable/unmapped: nothing contradicts the report, and
        # blocking here would fail runs on a lookup hiccup. Keep it, loudly.
        ledger.event_log(
            run_id, story_id, "warn", "controller",
            f"agent-reported pr_number #{reported} could not be verified against "
            f"{branch} on the forge — adopting it unverified",
        )
        return reported
    if cr.source_branch == branch:
        return reported
    ledger.event_log(
        run_id, story_id, "warn", "controller",
        f"agent reported pr_number #{reported} but it is from "
        f"{cr.source_branch!r}, not {branch} — ignoring it",
    )
    return None


def _merge_unverified_reason(
    ledger: Ledger, story: Story, pr_number: int | None
) -> str | None:
    """Why an agent-reported merge cannot be trusted, or None when it holds (#699).

    The agent's ``MERGED``/``SKIPPED`` verdict is checked against the CR on the
    repo's forge: it must read ``merged`` and be the story's own
    ``feature/<id>`` CR (an iid can collide with an unrelated PR number). An
    unresolvable lookup is best-effort — it never blocks a merge on its own.
    """
    if pr_number is None:
        return None
    cr = build_issue.change_request_view(ledger, story.id, pr_number)
    if cr is None:
        return None
    if cr.source_branch and cr.source_branch != f"feature/{story.id}":
        return (
            f"CR #{pr_number} on {cr.host} is from {cr.source_branch!r}, "
            f"not feature/{story.id} — merge verdict rejected"
        )
    if cr.state != "merged":
        return (
            f"merge reported landed but CR #{pr_number} is {cr.state or 'unknown'} "
            f"on {cr.host}"
        )
    return None


def _extract_merge_sha(result: AgentResult | None) -> str | None:
    """The merge commit sha from a successful merge agent response, or None (23.2-003).

    The merge schema requires a non-empty ``merge_sha`` on a ``MERGED`` outcome;
    a FAILED/SKIPPED response carries an empty string. Returns the trimmed sha
    only when it is a non-blank string so the ledger records a real landing sha
    and never an empty one.
    """
    if result is None:
        return None
    sha = result.data.get("merge_sha")
    if isinstance(sha, str) and sha.strip():
        return sha.strip()
    return None


def _record_merge_landing(
    stage: str,
    result: AgentResult | None,
    ledger: Ledger,
    run_id: str,
    story: Story,
    pr_number: int | None,
) -> None:
    """Stamp a landed merge's sha onto the story row (Story 23.2-003 AC3).

    A no-op for any stage other than ``merge`` or when the merge agent reported
    no sha, so every non-merge stage and a non-MERGED outcome are unchanged. When
    a merge lands, the caller is about to mark the story DONE; this records the
    GitLab/GitHub merge sha (and logs the landing) so the ledger marks the story
    DONE *with* the merge sha. The story's issue auto-closes via the ``Closes #N``
    injected at create time (Story 22.4-002), so no separate close call is needed
    here (AC1); branch teardown is handled by the existing worktree/branch GC
    (``hooks/worktree-gc.sh`` / :func:`remove_story_worktree`), host-agnostic
    local git, so it works unchanged on a GitLab target (AC2).

    Story 32.1-003: the epic markdown's ``**Status**: Done`` marker is no
    longer stamped here — the ledger (via ``set_story_merge_sha`` below) is the
    sole source of truth for the duration of a run, so the shared checkout
    stays untouched and two build runs can overlap in one repo without
    tripping the #590 dirty-tree guard. The marker is rendered into the
    checkout on demand instead (``sdlc reconcile``; ``story_markdown.py`` is
    now a pure renderer over that ledger state).
    """
    if stage != "merge":
        return
    sha = _extract_merge_sha(result)
    if not sha:
        return
    ledger.set_story_merge_sha(run_id, story.id, sha)
    cr = f" (cr=#{pr_number})" if pr_number is not None else ""
    ledger.event_log(
        run_id, story.id, "info", "controller",
        f"merge landed: story DONE at {sha}{cr}",
    )


def _dispatch_overengineering_advisory(
    story: Story, pr_number: int | None, ledger: Ledger, run_id: str
) -> None:
    """Advisory-only over-engineering lens dispatch after a successful review (#445).

    Story 18.2-001 shipped the lens (config, prompt, schema, policy routing) but
    nothing dispatched it. This wires it in: disabled by default (the bundled
    ``overengineering-lens.yaml``'s ``enabled: false``), so an un-opted-in run is
    byte-for-byte unchanged — :func:`dispatch_overengineering_lens` itself
    short-circuits without spending any quota when disabled. When enabled, a
    non-empty delete-list is recorded as a ledger event only; it is *never*
    surfaced as a stage failure and never gates the merge that follows,
    regardless of the configured policy (``route_to_simplify`` is honoured only
    as far as labelling the log line — routing cuts into the bugfix loop is
    deliberately left for a future story, not done here).

    A no-op when there is no PR yet (nothing for the lens to review) or the
    bundled config is missing. Any error loading the config, invoking the lens,
    or parsing its response is caught and logged rather than raised — this is a
    best-effort side note, not a gate, so it must never fail the review stage.
    """
    if pr_number is None:
        return
    from sdlc.role_routing import bundled_config_path

    config_path = bundled_config_path("overengineering-lens.yaml")
    if config_path is None:
        return

    from sdlc.overengineering import (
        OverEngineeringContractError,
        OverEngineeringError,
        dispatch_overengineering_lens,
    )

    try:
        outcome = dispatch_overengineering_lens(
            pr_number=pr_number, story_id=story.id, diff="", config_path=config_path,
        )
    except (OverEngineeringError, OverEngineeringContractError) as exc:
        ledger.event_log(
            run_id, story.id, "warn", "controller",
            f"over-engineering lens failed (advisory-only, ignored): {exc}",
        )
        return
    except Exception as exc:  # noqa: BLE001 - advisory-only, must never fail the stage
        ledger.event_log(
            run_id, story.id, "warn", "controller",
            f"over-engineering lens raised an unexpected error (advisory-only, "
            f"ignored): {exc}",
        )
        return

    if not outcome.has_findings:
        return  # disabled or clean — stay quiet, no ledger noise
    ledger.event_log(
        run_id, story.id, "info", "controller",
        f"over-engineering lens ({outcome.action}): {outcome.advisory_comment()}",
    )


def _reask_envelope(
    stage: str,
    story: Story,
    opts: BuildOptions,
    pr_number: int | None,
    ledger: Ledger,
    run_id: str,
    dispatch: Dispatcher,
    transcript_path: Path | None,
    seq: int,
) -> tuple[bool, AgentResult | None]:
    """Bounded envelope-only re-ask after a missing/malformed result block (12.1-001).

    The agent likely did good ``stage`` work but failed only to emit a valid
    ``<<<RESULT_JSON>>>`` block. Before any heavier recovery, re-prompt the same
    stage agent to emit just the result block for the work it already did. This
    is cheaper than a full stage re-run and never discards committed work (R10).

    Returns ``(ok, result)``. ``ok`` is True only when the re-ask yields a
    schema-valid response that reports success for ``stage`` — then the caller
    treats the stage as DONE and proceeds (AC4). A dispatch/contract error or a
    non-success status is a failed recovery (``ok=False``), not fatal: the caller
    falls through to the bugfix path (AC2). The attempt is recorded as a
    ``reask`` stage row and logged to the ledger events (AC3).
    """
    # Story 14.2-001: the envelope-only re-ask is cheap reformatting work, so it
    # routes on the map's `reask` tier (its own override beats it) rather than the
    # stage's — and never the unconfigured CLI default under an active profile.
    # Issue #480 (defect 3): resolve the model BEFORE stage_start so it lands on
    # the reask row (stage_start records `model`); otherwise the recovery row's
    # model column is NULL.
    # Issue #483: the dispatch keeps the cheap Claude `reask` alias, but the row
    # records the RESOLVED (registry-aware) model — under a --harness map routing
    # `stage` to a registry harness, that harness runs its OWN model and ignores
    # the alias, so the alias would misreport what actually ran.
    model = resolve_model_id(_select_stage_model("reask", story, opts))
    # The re-ask re-dispatches the originating `stage` agent, so record it on the
    # harness that runs that stage (Story 20.2-002), not a notional "reask" role.
    ledger.stage_start(
        run_id, story.id, "reask", seq,
        harness=_stage_harness(stage, opts),
        model=_resolved_recovery_model("reask", stage, story, opts),
    )
    out = str(transcript_path) if transcript_path is not None else ""
    ledger.event_log(
        run_id, story.id, "warn", "controller",
        f"{stage} result envelope missing/malformed — issuing envelope-only re-ask",
    )
    prompt = render_envelope_reask_prompt(stage, story, opts, pr_number)
    sink = _make_progress_sink(ledger, run_id, story.id, "reask", seq)
    # The re-ask re-dispatches the originating `stage` agent, so route it to that
    # stage's harness too (Story 20.7-001) — the ledger and reality stay in sync.
    harness_kwargs = _harness_dispatch_kwargs(stage, opts, model)
    try:
        result = dispatch(
            stage, prompt, story=story, model=model,
            transcript_path=transcript_path, on_progress=sink,
            **harness_kwargs,
        )
    except RateLimitError:
        # Story 14.1-003: a throttle during recovery is a pause, not a failed fix —
        # propagate so the controller waits/parks. The reask row stays IN_PROGRESS
        # (from stage_start), so resume re-enters cleanly.
        raise
    except (ContractError, AgentDispatchError) as exc:
        ledger.stage_finish(run_id, story.id, "reask", seq, "FAILED", "reask-error", out)
        ledger.event_log(
            run_id, story.id, "error", "controller", f"envelope re-ask failed: {exc}"
        )
        return False, None

    if not _stage_succeeded(stage, result.data):
        ledger.stage_finish(
            run_id, story.id, "reask", seq, "FAILED", "reask-reported", out
        )
        ledger.event_log(
            run_id, story.id, "warn", "controller",
            f"envelope re-ask returned a non-success {stage} status",
        )
        return False, result

    ledger.stage_finish(run_id, story.id, "reask", seq, "DONE", output_path=out)
    _record_stage_usage(
        ledger, run_id, story.id, "reask", seq, result,
        capabilities=_stage_capabilities(stage, opts),
    )
    ledger.event_log(
        run_id, story.id, "success", "controller",
        f"envelope re-ask recovered the {stage} result block",
    )
    return True, result


def _lint_stage_commit(
    stage: str,
    story: Story,
    opts: BuildOptions,
    pr_number: int | None,
    ledger: Ledger,
    run_id: str,
    dispatch: Dispatcher,
    logs_dir: Path,
    seq: int,
) -> tuple[int, bool]:
    """Lint a stage's commit against commitlint and re-ask on violation (12.2-002).

    After any commit-authoring stage (build / coverage / bugfix) succeeds,
    validate the HEAD commit message of ``feature/<story_id>`` against the repo's
    commitlint rules. When the message violates them, issue a bounded
    message-only re-ask (``git commit --amend`` by the *same* ``stage`` agent) so
    a non-compliant header never reaches a PR and fails the commit-format CI job.
    Graceful no-op when the repo has no commitlint config, the commit can't be
    read, or the message is already compliant — then there is no behaviour
    change.

    Story 12.2-004 (AC4): a re-ask whose response is malformed (a missing/garbled
    result envelope, e.g. the missing ``branch_name`` of run ``7df64f19``) must
    not dead-end the story. Such a contract error is routed through the same
    envelope-only recovery other stages use (:func:`_reask_envelope`, 12.1-001):
    the amend itself almost always landed, so the recovered envelope lets the
    re-lint see the now-compliant message instead of parking on a transport-level
    failure.

    Returns ``(seq, compliant)``. ``seq`` is the (possibly advanced) attempt
    counter so the caller keeps stage rows unique. ``compliant`` is False only
    when the message still violates commitlint after the bounded re-asks are
    exhausted — the caller then **parks the story** rather than advancing a
    known-non-compliant commit to a PR (the epic's "zero commitlint failures
    reach a PR" guarantee). Committed work is never discarded (R10); the no-op
    cases all report ``True``.
    """
    root = Path.cwd()
    config = load_commitlint_config(root)
    if config is None:
        return seq, True  # No config → invent no rules (AC2).
    ref = f"feature/{story.id}"
    message = _commit_message(ref, root)
    if message is None:
        return seq, True  # Unreadable commit → degrade to a no-op.
    violations = lint_commit_message(message, config)
    if not violations:
        return seq, True  # Compliant → no behaviour change (AC3).

    attempt = 0
    while violations and attempt < MAX_COMMITLINT_REASK:
        attempt += 1
        seq += 1
        lint_seq = seq
        ledger.event_log(
            run_id, story.id, "warn", "controller",
            f"{stage} commit message violates commitlint "
            f"({'; '.join(violations)}) — re-asking the {stage} agent to amend",
        )
        cpath = logs_dir / f"{story.id}-commitlint-{lint_seq}.log"
        # The amend re-dispatches the originating `stage` agent (Story 20.2-002).
        ledger.stage_start(
            run_id, story.id, "commitlint", lint_seq,
            harness=_stage_harness(stage, opts),
        )
        prompt = render_commit_lint_reask_prompt(stage, story, message, violations)
        sink = _make_progress_sink(ledger, run_id, story.id, "commitlint", lint_seq)
        # The amend re-dispatches the originating `stage` agent (Story 20.7-001).
        harness_kwargs = _harness_dispatch_kwargs(stage, opts, None)
        try:
            result = dispatch(
                stage, prompt, story=story, transcript_path=cpath, on_progress=sink,
                **harness_kwargs,
            )
        except RateLimitError:
            # Story 14.1-003: a throttle during the commit-lint amend is a pause,
            # not a failed lint — propagate so the controller waits/parks.
            raise
        except (ContractError, AgentDispatchError) as exc:
            # Story 12.2-004 AC4: a malformed re-ask envelope is recovered via
            # the shared envelope-only re-ask (12.1-001), not dead-ended. The
            # amend usually landed; the recovered envelope lets us re-read and
            # re-lint the now-compliant commit on the next iteration.
            ledger.event_log(
                run_id, story.id, "warn", "controller",
                f"commit-lint re-ask response malformed ({exc}) — routing "
                "through envelope recovery (12.2-004)",
            )
            seq += 1
            rpath = logs_dir / f"{story.id}-reask-commitlint-{seq}.log"
            ok_r, _ = _reask_envelope(
                stage, story, opts, pr_number, ledger, run_id, dispatch,
                rpath, seq,
            )
            if not ok_r:
                ledger.stage_finish(
                    run_id, story.id, "commitlint", lint_seq, "FAILED",
                    "commitlint-error", str(cpath),
                )
                break
            ledger.stage_finish(
                run_id, story.id, "commitlint", lint_seq, "DONE",
                output_path=str(cpath),
            )
            message = _commit_message(ref, root)
            if message is None:
                break
            violations = lint_commit_message(message, config)
            continue
        _record_stage_usage(
            ledger, run_id, story.id, "commitlint", lint_seq, result,
            capabilities=_stage_capabilities(stage, opts),
        )
        ledger.stage_finish(
            run_id, story.id, "commitlint", lint_seq, "DONE", output_path=str(cpath)
        )
        message = _commit_message(ref, root)
        if message is None:
            break
        violations = lint_commit_message(message, config)

    if violations:
        ledger.event_log(
            run_id, story.id, "warn", "controller",
            f"{stage} commit message still violates commitlint after {attempt} "
            f"re-ask(s) ({'; '.join(violations)}) — parking for manual fix so a "
            "non-compliant header never reaches the PR (work preserved)",
        )
        return seq, False
    ledger.event_log(
        run_id, story.id, "success", "controller",
        f"{stage} commit message is now commitlint-compliant",
    )
    return seq, True


@dataclass(frozen=True)
class _BugfixRound:
    """One bugfix round's outcome (Story 35.5-001).

    ``pushed_sha`` is the fix commit the round published to ``origin`` while
    CI-adjudicating a not-green local verdict; ``ci_red`` says that pipeline
    came back red (the loop spends one more round); ``awaiting_ci`` that it had
    not finished when the gate's cap lapsed. ``decisions`` (Story 26.2-003) are
    the ``finding: reasoning`` lines of the review findings the agent confirmed but
    could not fix in this story; any one of them parks the story for FX.
    """

    fixed: bool
    pushed_sha: str | None = None
    ci_red: bool = False
    awaiting_ci: bool = False
    decisions: tuple[str, ...] = ()

    def pushed_fix(self) -> _PushedFix | None:
        if not self.pushed_sha:
            return None
        return _PushedFix(self.pushed_sha, ci_red=self.ci_red, awaiting_ci=self.awaiting_ci)


def _run_bugfix(
    story: Story,
    failed_stage: str,
    failure: str,
    opts: BuildOptions,
    ledger: Ledger,
    run_id: str,
    dispatch: Dispatcher,
    transcript_path: Path | None = None,
    attempt: int = 1,
    *,
    escalation_steps: int = 0,
) -> bool:
    """Dispatch the bugfix agent. Returns True when the fix is confirmed.

    A bugfix is "confirmed" only when ``fix_status == FIXED`` and
    ``tests_passing`` is true — exactly the skill's Step 5d2 gate. Any dispatch
    or contract error during bugfix is itself a failure (no fix). ``attempt`` is
    a story-level monotonic sequence so each bugfix row is unique (the "bugfix"
    stage recurs across retries and stages and would otherwise collide on the
    stages UNIQUE key). The local-verdict-only form of :func:`_run_bugfix_round`:
    it never pushes or consults CI.
    """
    return _run_bugfix_round(
        story, failed_stage, failure, opts, ledger, run_id, dispatch,
        transcript_path, attempt, escalation_steps=escalation_steps,
    ).fixed


def _adjudicate_pushed_fix(
    story: Story,
    opts: BuildOptions,
    ledger: Ledger,
    run_id: str,
    root: Path,
    pr_number: int | None,
    pre_round_sha: str | None,
) -> _BugfixRound:
    """Publish a FIXED-but-not-green round's commit and let CI adjudicate (35.5-001).

    The worker's local verdict is advisory wherever hosted CI exists: a fix the
    agent committed is pushed (lease on the pre-round sha) before anything is
    declared failed. With CI config and a PR the pipeline is polled through the
    merge CI-gate seam — same grace, same cap — and a green counts as
    ``tests_passing``. No CI or no PR: the local verdict stays authoritative.
    """
    branch = f"feature/{story.id}"
    count, sha = _unpushed_commits(root, branch)
    if not count:
        return _BugfixRound(fixed=False)
    ok, error = _try_push_branch(root, branch, lease_sha=pre_round_sha)
    if not ok:
        ledger.event_log(
            run_id, story.id, "warn", "controller",
            f"bugfix commit {sha} could not be pushed to {branch} ({error}); "
            "the local verdict stands",
        )
        return _BugfixRound(fixed=False)
    ledger.event_log(
        run_id, story.id, "info", "controller",
        f"bugfix commit {sha} pushed to {branch}; CI adjudicates",
    )
    if pr_number is None or not _repo_has_ci_config(root):
        return _BugfixRound(fixed=False, pushed_sha=sha)
    gate = _run_merge_ci_gate("merge", ledger, run_id, story, pr_number, opts, repo_root=root)
    if gate is None:
        return _BugfixRound(fixed=False, pushed_sha=sha)
    if gate.status == CR_SUCCESS:
        ledger.event_log(
            run_id, story.id, "success", "controller",
            f"CI is green on bugfix commit {sha}: counts as tests_passing",
        )
        return _BugfixRound(fixed=True, pushed_sha=sha)
    if gate.status in (CR_FAILED, CR_UNKNOWN):
        return _BugfixRound(fixed=False, pushed_sha=sha, ci_red=True)
    # Still running at the cap, no pipeline registered, or an unreadable lookup:
    # neither green nor red, so the local verdict stands and the push stays.
    return _BugfixRound(fixed=False, pushed_sha=sha, awaiting_ci=gate.status == CR_PENDING)


def _run_bugfix_round(
    story: Story,
    failed_stage: str,
    failure: str,
    opts: BuildOptions,
    ledger: Ledger,
    run_id: str,
    dispatch: Dispatcher,
    transcript_path: Path | None = None,
    attempt: int = 1,
    *,
    escalation_steps: int = 0,
    root: Path | None = None,
    pr_number: int | None = None,
) -> _BugfixRound:
    """Dispatch the bugfix agent and judge the round (Story 35.5-001).

    Like :func:`_run_bugfix`, but with ``root`` (the story's workdir) a round
    that reports ``FIXED`` with ``tests_passing`` false and committed to
    ``feature/<id>`` is pushed and handed to CI (:func:`_adjudicate_pushed_fix`)
    instead of being written off; ``baseline_failures`` are excluded from the
    local verdict first.
    """
    # Story 14.2-001: route the bugfix agent on the map's `bugfix` tier (its own
    # override beats it) instead of the unconfigured CLI default.
    # Story 14.2-003: ``escalation_steps`` bumps that tier one rung per bugfix
    # attempt (capped at the strongest tier), so a stuck stage's recovery climbs
    # toward Opus rather than re-running on the model that just failed. Record the
    # chosen model per attempt so the eval harness (Epic-18) can see cheap-first's
    # success rate.
    # Issue #480 (defect 3): resolve the model BEFORE stage_start so it lands on
    # the bugfix row (stage_start records `model`); otherwise the recovery row's
    # model column is NULL.
    # Issue #483: the dispatch keeps the cheap Claude `bugfix` alias, but the row
    # records the RESOLVED (registry-aware) model — under a --harness map routing
    # `failed_stage` to a registry harness, that harness runs its OWN model and
    # ignores the alias, so the alias would misreport what actually ran.
    model = resolve_model_id(
        _select_stage_model("bugfix", story, opts, escalation_steps=escalation_steps)
    )
    # Story 34.4-001: bugfix effort climbs with the tier, like the model above.
    effort_choice = _resolved_stage_effort(
        "bugfix", story, opts, escalation_steps=escalation_steps,
        harness_stage=failed_stage,
    )
    # The bugfix re-dispatches the originating `failed_stage` agent, so record it
    # on that stage's harness (Story 20.2-002).
    ledger.stage_start(
        run_id, story.id, "bugfix", attempt,
        harness=_stage_harness(failed_stage, opts),
        model=_resolved_recovery_model(
            "bugfix", failed_stage, story, opts, escalation_steps=escalation_steps
        ),
        effort=effort_choice.level,
    )
    _log_effort_omission(ledger, run_id, story.id, effort_choice)
    _log_effort_held(ledger, run_id, story.id, effort_choice)
    out = str(transcript_path) if transcript_path is not None else ""
    pre_round_sha = (
        _remote_tracking_sha(root, f"feature/{story.id}") if root is not None else None
    )
    prompt = render_bugfix_prompt(story, failed_stage, failure)
    sink = _make_progress_sink(ledger, run_id, story.id, "bugfix", attempt)
    ledger.event_log(
        run_id, story.id, "info", "controller",
        f"bugfix attempt {attempt} for {failed_stage} on "
        f"model={model or 'cli-default'} effort={effort_choice.level or 'default'} "
        f"(escalation +{escalation_steps}, "
        "Story 14.2-003 cheap-first)",
    )
    # The bugfix re-dispatches the originating `failed_stage` agent, so route it
    # to that stage's harness (Story 20.7-001), matching its ledger record above.
    harness_kwargs = _harness_dispatch_kwargs(
        failed_stage, opts, model, effort_choice.level
    )
    if effort_choice.level:
        harness_kwargs["effort"] = effort_choice.level
    try:
        result = dispatch(
            "bugfix", prompt, story=story, model=model,
            transcript_path=transcript_path, on_progress=sink,
            **harness_kwargs,
        )
    except RateLimitError:
        # Story 14.1-003: a throttle during the bugfix dispatch is a pause, not a
        # failed fix — propagate so the controller waits/parks rather than burning
        # the bugfix attempt. The bugfix row stays IN_PROGRESS for a clean resume.
        raise
    except (ContractError, AgentDispatchError) as exc:
        ledger.stage_finish(
            run_id, story.id, "bugfix", attempt, "FAILED", "bugfix-error", out
        )
        ledger.event_log(
            run_id, story.id, "error", "controller", f"bugfix dispatch failed: {exc}"
        )
        return _BugfixRound(fixed=False)

    data = result.data
    # Story 26.2-003: a finding left for FX's decision means the stage cannot pass
    # on a retry, so the round is never a fix — whatever fix_status says.
    decisions = _needs_decision_findings(data)
    reported_fixed = data.get("fix_status") == "FIXED" and not decisions
    fixed = reported_fixed and _tests_green_after_baseline(data, ledger, run_id, story.id)
    adjudication = _BugfixRound(fixed=fixed)
    if reported_fixed and not fixed and root is not None:
        adjudication = _adjudicate_pushed_fix(
            story, opts, ledger, run_id, root, pr_number, pre_round_sha
        )
        fixed = adjudication.fixed
    ledger.stage_finish(
        run_id,
        story.id,
        "bugfix",
        attempt,
        "DONE" if fixed else "FAILED",
        str(data.get("failure_category", "")),
        out,
    )
    _record_stage_usage(
        ledger, run_id, story.id, "bugfix", attempt, result,
        capabilities=_stage_capabilities(failed_stage, opts),
    )
    outcome = (
        "resolved" if fixed else "parked for a decision" if decisions else "exhausted"
    )
    ledger.event_log(
        run_id,
        story.id,
        "success" if fixed else "error",
        "controller",
        f"bugfix {outcome}: {failed_stage}",
    )
    _surface_finding_dispositions(ledger, run_id, story.id, data)
    return replace(adjudication, fixed=fixed, decisions=decisions)


# Story 26.2-003: the ledger wording for each surfaced disposition.
_SURFACED_DISPOSITIONS = {
    "disputed": "review finding disputed",
    "needs_decision": "review finding needs a decision",
}


def _disposition_line(item: dict[str, Any]) -> str:
    """``finding: reasoning`` for one disposition, or just the finding."""
    finding = str(item.get("finding", "")).strip() or "(unnamed finding)"
    reasoning = str(item.get("reasoning", "")).strip()
    return f"{finding}: {reasoning}" if reasoning else finding


def _needs_decision_findings(data: dict[str, Any]) -> tuple[str, ...]:
    """The ``needs_decision`` findings of a bugfix response (Story 26.2-003)."""
    dispositions = data.get("finding_dispositions")
    if not isinstance(dispositions, list):
        return ()
    return tuple(
        _disposition_line(item) for item in dispositions
        if isinstance(item, dict) and item.get("disposition") == "needs_decision"
    )


def _surface_finding_dispositions(
    ledger: Ledger, run_id: str, story_id: str, data: dict[str, Any]
) -> None:
    """Surface each disputed review finding as a visible ledger event (Story 26.2-001).

    A bugfix agent dispatched with review findings reports each one's disposition
    in ``finding_dispositions`` (``implemented`` | ``disputed`` | ``needs_decision``).
    A dispute is a claim the agent refuted against the code — it must never be
    silently swallowed, and the story must not falsely report the finding as fixed.
    Each dispute becomes a ``warn`` audit event so it shows up in ``sdlc status``
    and the dashboard's recent-events, in front of FX and the ledger. A
    ``needs_decision`` finding (Story 26.2-003) surfaces the same way, with the
    agent's reasoning.
    Implemented dispositions are the normal path and stay quiet so the log is not
    flooded.
    """
    dispositions = data.get("finding_dispositions")
    if not isinstance(dispositions, list):
        return
    for item in dispositions:
        if not isinstance(item, dict):
            continue
        label = _SURFACED_DISPOSITIONS.get(str(item.get("disposition")))
        if label is None:
            continue
        ledger.event_log(
            run_id, story_id, "warn", "controller",
            f"{label} — {_disposition_line(item)}",
        )
