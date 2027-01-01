# ABOUTME: Typer entry point for the `sdlc` controller CLI (Story 7.1-001).
# ABOUTME: Ships --version, --help, and every build/resume/observability verb.

from __future__ import annotations

import functools
import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import typer

from sdlc import __version__
from sdlc.contracts import AGENT_SCHEMAS, ContractError, parse_and_validate
from sdlc.eval_compare import DEFAULT_TOLERANCE
from sdlc.queue import HEARTBEAT_SECONDS, QueueBackend, QueueError, WorkerRecord
# `sdlc queue run`'s defaults live with the scheduler, so `--help` prints the
# real figures rather than a copy that can drift (Story 32.1-002).
from sdlc.scheduler import (
    DEFAULT_APPROVAL_POLL_SECONDS,
    DEFAULT_POLL_SECONDS,
    DEFAULT_SLOTS,
    MAX_APPROVAL_POLL_SECONDS,
    MIN_APPROVAL_POLL_SECONDS,
)
from sdlc.teardown import stop_guard

# The full set of planned subcommands with one-line descriptions. `--help`
# renders these even while the bodies are stubs, so the surface area is visible
# from day one. Keep the keys in sync with the Epic-07 success metrics.
PLANNED_SUBCOMMANDS: dict[str, str] = {
    "build": "Run the full build-stories orchestration for a scope.",
    "fix": "Autonomously fix a single GitHub issue end-to-end (investigate → merge).",
    "resume": "Resume an interrupted build from the ledger state.",
    "status": "Show the current run status and stage progress.",
    "doctor": "Health-check the install, ledger, runs, config, and dependencies.",
    "runs": "List every known run from the host-level registry.",
    "state": "Inspect the persisted state machine for a run.",
    "validate": "Validate an agent response against its JSON schema.",
    "rollback": "Roll a run back to a prior ledger checkpoint.",
    "reconcile": "Re-check a run against origin/main and correct the ledger.",
    "usage-reconcile": "Backfill per-stage usage from the session logs and score agreement.",
    "model-backfill": "Backfill per-stage model attribution from the session logs.",
    "predict-quality": "Score recorded story predictions against their reconciled actuals.",
    "postmortem": "Mine a completed run's ledger + git history for candidate learnings (spike).",
    "promote-learning": "Promote a high-confidence post-mortem learning to a reviewable draft.",
    "clean": "Garbage-collect build leftovers (orphan worktrees, merged branches, stale logs).",
    "sync-check": "Verify the Codex mirror's shared-skills submodule is in sync.",
    "generate-skills": "Generate Claude + Codex skill files from the neutral sources.",
    "repair": "Restore the framework's managed symlinks/config without a full reinstall.",
    "sast": "Classify a semgrep report into a CLEAN | WARN | BLOCK gate verdict.",
    "depscan": "Classify an osv-scanner report into a CLEAN | WARN | BLOCK gate verdict.",
    "supplychain": "Scan hooks/skills/MCP/settings for dangerous patterns (CLEAN | WARN | BLOCK).",
    "typecheck": "Gate a mypy report against the committed baseline (new violations only).",
    "run-open": "Register a fix-issue run so the dashboard surfaces it.",
    "run-stage": "Log a fix-issue phase start/finish to the ledger.",
    "run-close": "Finalize a fix-issue run (DONE/FAILED) in ledger + registry.",
    "review-packet": "Bake the deterministic review packet (CR meta, files, diff) for a PR/MR.",
    "eval": "Run the agentic eval harness over a fixed ticket set and emit a scoreboard.",
    "eval-compare": "Compare two eval scoreboards (A/B) with a per-metric delta + verdict.",
    "eval-baseline": "Check an eval scoreboard against a committed baseline; flag regressions.",
}

app = typer.Typer(
    name="sdlc",
    help="External controller for the autonomous-SDLC state machine.",
    no_args_is_help=True,
    add_completion=False,
)


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(__version__)
        raise typer.Exit()


@app.callback()
def main(
    _version: bool = typer.Option(
        False,
        "--version",
        callback=_version_callback,
        is_eager=True,
        help="Show the controller version and exit.",
    ),
) -> None:
    """sdlc — deterministic controller for autonomous SDLC runs."""


def _effective_harness_map(cli_map: dict[str, str] | None) -> dict[str, str]:
    """The run's effective role->harness map, from every configured source.

    Precedence: ``--harness`` flag > repo ``.sdlc-harness.yaml`` (Story 20.7-005)
    > the registry's top-level ``default:`` (Story 21.2-001) > built-in ``claude``.
    A malformed file, an unknown role, or a ``default:`` naming an undefined
    harness exits 2 here rather than surfacing a traceback mid-run.

    Shared by ``build`` and ``fix`` (Issue #551): the fix pipeline resolved none
    of this, so a repo declaring ``default: codex`` silently ran `sdlc fix` on
    Claude. One helper is what keeps the two from drifting apart again.
    """
    from sdlc.harness import HarnessError
    from sdlc.role_routing import (
        RoleRoutingError,
        apply_registry_default,
        apply_repo_harness_defaults,
        default_registry_path,
        registry_default_harness,
    )

    try:
        resolved = apply_repo_harness_defaults(cli_map)
        return apply_registry_default(
            resolved, registry_default_harness(default_registry_path())
        )
    except (RoleRoutingError, HarnessError) as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2) from exc


def _resolve_run_option(ledger, value: str | None, *, strict: bool = True) -> str | None:
    """Resolve a ``--run`` value (full id or prefix) to a real run id (#546).

    Every ``--run`` consumer matched on ``WHERE run_id = ?``, so a truncated id —
    the short form ``sdlc status`` and ``sdlc runs`` actually *print* — selected
    no rows and then surfaced as a plausible result: "no incomplete stories" from
    ``resume``, "0 stage rows" from ``state``. Both are indistinguishable from a
    genuinely finished or empty run, which is the worst available failure for
    commands whose purpose is recovering work after a crash.

    ``None`` passes through so each command keeps its own default (latest run).
    An ambiguous prefix always exits 2 — silently picking one of several runs is
    never recoverable by the operator.

    ``strict=False`` returns an unmatched value unchanged instead of exiting, for
    the ``run-stage``/``run-close`` verbs: those document "exit 1 when the ledger
    write failed" and are driven by external skills, so a miss must stay their own
    failure rather than becoming a new exit code. They gain the prefix
    convenience without a contract change.
    """
    if value is None:
        return None
    matches = ledger.run_ids_with_prefix(value)
    if not matches:
        if not strict:
            return value
        typer.echo(f"error: unknown run id: {value}", err=True)
        raise typer.Exit(code=2)
    if len(matches) > 1:
        listed = ", ".join(m[:12] for m in matches[:5])
        more = f" (+{len(matches) - 5} more)" if len(matches) > 5 else ""
        typer.echo(
            f"error: ambiguous run id: {value} matches {len(matches)} runs: "
            f"{listed}{more}",
            err=True,
        )
        raise typer.Exit(code=2)
    return matches[0]


_FLEET_FLAGS = ("--host", "--pool")


def _split_fleet_flags(args: list[str], *, enqueue: bool) -> tuple[list[str], str | None, str | None]:
    """Pull the fleet-only ``--host <host>`` / ``--pool <pool>`` out of the flag vector (35.3-001).

    Both flags take ``--flag value`` or ``--flag=value``, and the value — never
    the form — decides what a ``--host`` is: ``github``/``gitlab`` is the forge
    override that predates the fleet (issues #606/#608) and goes back into
    ``args`` as ``--host=<forge>``, the one form the run's own parser takes; any
    other value is a fleet pin. A machine named ``github`` or ``gitlab``
    therefore cannot be pinned. Pin and pool are rejected without ``--enqueue``
    — a run that starts now has no queue to steer.
    """
    from sdlc.issue_host import SUPPORTED_HOSTS

    rest: list[str] = []
    values: dict[str, str] = {}
    tokens = iter(args)
    for arg in tokens:
        flag, eq, inline = arg.partition("=")
        if flag not in _FLEET_FLAGS:
            rest.append(arg)
            continue
        value = inline if eq else next(tokens, "")
        if not value or value.startswith("--"):
            typer.echo(f"error: {flag} requires a value", err=True)
            raise typer.Exit(code=2)
        if flag == "--host" and value.lower() in SUPPORTED_HOSTS:
            rest.append(f"--host={value}")
            continue
        values[flag] = value
    if values and not enqueue:
        given = " and ".join(f"{flag} {value}" for flag, value in sorted(values.items()))
        forge = (
            " (--host github|gitlab, the forge override, needs no --enqueue)"
            if "--host" in values
            else ""
        )
        typer.echo(
            f"error: --enqueue is required for {given}: a fleet pin or pool steers a "
            f"queued job, and a run that starts now has no queue{forge}",
            err=True,
        )
        raise typer.Exit(code=2)
    return rest, values.get("--host"), values.get("--pool")


def _job_requirements(cli_args: list[str], harness_map: dict[str, str]) -> dict[str, str]:
    """What a worker must have to run this job: repo name + origin, harness(es), sandbox (35.3-001).

    ``harness`` is the comma-joined set of harnesses the job's role routing
    reaches — resolved by :func:`_effective_harness_map`, exactly as the run
    will resolve it, with any role still unnamed left on the default — so a
    worker lacking one of them can be skipped. ``origin`` is what lets a worker
    that does not have the clone fetch it (35.2-002); a repo with no ``origin``
    remote simply omits it. It is recorded with any URL credential stripped —
    the queue service never holds a token, and the worker clones with its own
    forge login. ``platform`` is the comma-joined ``platforms`` the repo's
    ``.sdlc-forge.yaml`` declares (Story 35.2-015), omitted when it declares none;
    a malformed declaration raises :class:`~sdlc.issue_host.IssueHostError`.
    """
    from sdlc.harness import DEFAULT_HARNESS
    from sdlc.issue_host import (
        FORGE_OVERRIDE_FILENAME,
        _remote_url,
        load_repo_platforms,
        strip_remote_credentials,
    )
    from sdlc.role_routing import PIPELINE_ROLES

    routed = _effective_harness_map(harness_map)
    harnesses = set(routed.values())
    if not harnesses or set(PIPELINE_ROLES) - set(routed):
        harnesses.add(DEFAULT_HARNESS)
    root = Path.cwd().resolve()
    requirements = {"repo": root.name, "harness": ",".join(sorted(harnesses))}
    origin = _remote_url(root)
    if origin:
        requirements["origin"] = strip_remote_credentials(origin)
    if "--sandbox" in cli_args:
        requirements["sandbox"] = "container"
    platforms = load_repo_platforms(override_path=root / FORGE_OVERRIDE_FILENAME)
    if platforms:
        requirements["platform"] = ",".join(platforms)
    return requirements


def _scope_issue_mappings(scope: str) -> str | None:
    """The ``{story_id: [host, ref]}`` JSON for a build scope's mirrored stories (35.3-002).

    Read from this checkout's ledger inventory — what ``sdlc issues init`` left
    here — so a worker whose clone never mirrored can still open each change
    request with ``Closes #N``. Stories with no mapping are left out; ``None``
    when nothing in the scope is mapped, or there is no ledger (it is never
    created here). Best-effort: enqueueing stays offline and instant, and a
    ledger or discovery hiccup just means the job carries nothing.
    """
    from sdlc.discovery import discover_queue
    from sdlc.ledger_view import Ledger, default_db_path

    db_path = default_db_path()
    if not db_path.exists():
        return None
    try:
        ledger = Ledger(db_path)
        ledger.ensure_migrated()
        mappings: dict[str, list[str]] = {}
        for story in discover_queue(scope):
            mapping = ledger.inventory_get_mapping(story.id)
            if mapping is not None:
                mappings[story.id] = list(mapping)
    except Exception:  # noqa: BLE001 — the mirror never blocks an enqueue
        return None
    return json.dumps(mappings, sort_keys=True) if mappings else None


def _enqueue_job(
    *,
    kind: str,
    scope: str,
    cli_args: list[str],
    harness_map: dict[str, str] | None = None,
    host: str | None = None,
    pool: str | None = None,
) -> None:
    """Record a `queued` job for `build --enqueue` / `fix --enqueue` (32.1-001).

    ``cli_args`` is the exact CLI flag vector the job was invoked with (minus
    ``--enqueue`` itself), frozen as JSON — the same "replay verbatim" contract
    ``runs.harness_routing``/``model_routing`` use for a resume, but here it is
    the raw argv rather than a resolved config: a later verb re-parses it with
    the same ``parse_build_args``/``parse_fix_args`` this command already ran,
    so freezing the source flags (not the parsed dataclass, which carries
    internal non-JSON-safe fields) is what makes a replay byte-identical.
    Prints the queued job id; the caller exits 0 immediately after (no run
    starts — AC1/AC2).

    No ``priority`` is passed, so the store derives the class from ``kind``
    (Story 32.3-001): a `fix` job outranks a `build` job. Labels are
    deliberately not fetched — enqueueing must stay offline and instant — so
    the bug-over-enhancement half of that order needs `sdlc queue add --label`
    or a later `sdlc queue prioritise`.

    Story 35.3-001: on a fleet queue the job also carries ``requirements`` (see
    :func:`_job_requirements`) and the optional ``host`` pin / ``pool``. The pin
    is checked against the service's worker registry (Story 35.2-001); a pin or
    pool with no fleet queue configured is refused, since nothing would honour it.
    A local job carries only its ``origin`` (Story 35.2-002), which is what a
    worker syncs or clones the repo from before dispatch.

    Story 35.3-002: a ``build`` job also carries the issue mapping of each story in
    its scope (:func:`_scope_issue_mappings`) — data, never a token — which the
    worker seeds into its clone's ledger before the first stage.

    Story 35.2-015: a repo that declares ``platforms`` refuses a ``--host`` whose
    workers all run another one, before anything is recorded; unpinned, the job is
    recorded with a warning when no registered worker can run it yet.
    """
    from sdlc.issue_host import IssueHostError
    from sdlc.queue_client import QueueClient, open_queue
    from sdlc.queue_worker import origin_requirements

    # Story 35.1-002: with a fleet queue configured the job goes there — and if
    # that service is down this fails, it never falls back to the local queue
    # (a job silently stranded on this machine is the worse outcome).
    try:
        store = open_queue()
        fleet = isinstance(store, QueueClient)
        if (host or pool) and not fleet:
            raise QueueError(
                "--host/--pool need a fleet queue: set SDLC_QUEUE_URL "
                "(or queue_url in .sdlc-queue.yaml / ~/.sdlc-fleet.yaml)"
            )
        requirements = _job_requirements(cli_args, harness_map or {}) if fleet else {}
        platforms = _csv_values(requirements.get("platform"))
        warning = None
        if host:
            _require_platform_host(
                _require_known_host(store, host), host, platforms, kind=kind, scope=scope
            )
        elif platforms:
            warning = _no_platform_worker_warning(store, platforms, kind=kind, scope=scope)
        store.init()
        repo = str(Path.cwd().resolve())
        # One requirements value either way. A fleet job's already carries the
        # origin; a local job records just that (Story 35.2-002), so a worker can
        # clone the repo, or check its own clone against it, without a path.
        requirements_json = (
            json.dumps(requirements) if fleet else origin_requirements(Path(repo))
        )
        fleet_fields: dict[str, Any] = {"host": host, "pool": pool} if fleet else {}
        job_id = store.add_job(
            repo=repo, kind=kind, scope=scope, options_json=json.dumps(cli_args),
            requirements_json=requirements_json,
            issues_json=_scope_issue_mappings(scope) if kind == "build" else None,
            **fleet_fields,
        )
    except (QueueError, IssueHostError) as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    where = f" on {store.url}" if isinstance(store, QueueClient) else ""
    pinned = "".join(f", {label} {value}" for label, value in (("host", host), ("pool", pool)) if value)
    typer.echo(f"queued: job {job_id} ({kind} {scope}){where} in {repo}{pinned}")
    if warning:
        typer.echo(f"warning: {warning}", err=True)


def _csv_values(value: str | None) -> list[str]:
    """``"darwin,linux"`` → ``["darwin", "linux"]``; nothing for ``None``/blank."""
    return [part for part in (value or "").split(",") if part]


def _platform_fix_hint(
    platforms: list[str], workers: list[WorkerRecord], *, kind: str, scope: str
) -> str:
    """Run it locally, or name the hosts whose workers run one of ``platforms``.

    Only ``sdlc build`` takes ``--auto``; ``sdlc fix`` is unattended already and
    refuses the flag, so its local command is the bare verb and scope.
    """
    hosts = sorted({w.host for w in workers if w.platform in platforms})
    where = f" ({', '.join(hosts)})" if hosts else ""
    local = f"sdlc {kind} {scope}" + (" --auto" if kind == "build" else "")
    return f"run it locally (`{local}`) or pick a matching host{where}"


def _require_platform_host(
    workers: list[WorkerRecord], host: str, platforms: list[str], *, kind: str, scope: str
) -> None:
    """Refuse a ``--host`` whose workers all run a platform the repo does not (Story 35.2-015).

    A worker that never reported its platform may run anything, so it keeps the
    pin acceptable, exactly as it would satisfy the claim matcher's need.
    """
    pinned = [w for w in workers if w.host == host]
    if not platforms or any(w.platform is None or w.platform in platforms for w in pinned):
        return
    theirs = ", ".join(sorted({w.platform for w in pinned if w.platform}))
    raise QueueError(
        f"host {host!r} runs {theirs}, but this repo builds only on "
        f"{', '.join(platforms)} (platforms in .sdlc-forge.yaml): "
        + _platform_fix_hint(platforms, workers, kind=kind, scope=scope)
    )


def _no_platform_worker_warning(
    store: QueueBackend, platforms: list[str], *, kind: str, scope: str
) -> str | None:
    """Why an unpinned job no registered worker can run yet will wait, or None.

    Best-effort: the job is recorded either way, so a service that cannot list its
    workers just means no warning.
    """
    try:
        workers = store.list_workers()
    except QueueError:
        return None
    if any(w.platform is None or w.platform in platforms for w in workers):
        return None
    return (
        f"no registered worker runs {' or '.join(platforms)} yet — the job waits "
        f"until one does; " + _platform_fix_hint(platforms, workers, kind=kind, scope=scope)
    )


def _require_known_host(store: QueueBackend, host: str) -> list[WorkerRecord]:
    """Refuse a ``--host`` no registered worker runs on, naming the ones that do.

    A pin is matched on a worker's ``host`` (Story 35.2-001's claim matching), so
    that is what is checked — a worker's name is not a host. A service that
    cannot list its workers fails the enqueue: an unchecked pin may strand the job.
    Returns the registered workers, for the platform check that follows.
    """
    workers = store.list_workers()
    if any(worker.host == host for worker in workers):
        return workers
    known = ", ".join(f"{worker.name} (host {worker.host})" for worker in workers)
    raise QueueError(
        f"unknown host {host!r}: " + (f"known workers: {known}" if known else "no workers are registered")
    )


# Note: there is no `init` verb. Epic-07 scaffolded one as a stub, but `build`
# already creates the SQLite ledger on first use (`Ledger.init()` runs inside
# `run_build`), so a separate workspace-scaffold command had no distinct job.
# Story 10.2-001 resolved it by removal — see docs/adr/001-controller-runtime.md.


_BUILD_EPILOG = """\
\b
Scope (positional, default `all`):
  all              every epic
  epic-NN          one epic by number, e.g. epic-34
  <name>           epic-name substring, e.g. user-management
  X.Y-NNN          a single story, e.g. 34.5-003
  nfr              every NFR story in non-functional-requirements.md
  NFR-AREA-NNN     a single NFR story, e.g. NFR-SEC-002 (story ids match in
                   any case)
  epic-A epic-B    several scopes (space- or comma-separated, any order) build the
                   union of their incomplete stories in one run, e.g.
                   `epic-15 epic-18` or `epic-15,epic-18`; `all` mixed in wins

\b
Flags:
  --enqueue                 record a `queued` job in the host queue
                             ($XDG_STATE_HOME/sdlc/queue.db) instead of running
                             now; no run starts. Manage it with `sdlc queue`,
                             drain it with `sdlc queue run`. Omitted: runs now.
                             With SDLC_QUEUE_URL set the job goes to the fleet
                             queue instead, with the repo, origin URL and the
                             harness/sandbox it needs recorded (Story 35.3-001)
  --host=WORKER-HOST        --enqueue only: pin the fleet job to the machine
                             named (`--host home-lab` or `--host=home-lab`); an
                             unknown host is refused, listing the known workers,
                             and so is a host whose workers run none of the
                             repo's `platforms` (.sdlc-forge.yaml, Story 35.2-015).
                             `--host github|gitlab` (either form) is still the
                             forge override below
  --pool=POOL               --enqueue only: run the fleet job only on a worker
                             serving that subscription pool (e.g. claude-shared)
  --dry-run                 plan only; dispatch nothing
  --auto                    non-interactive run
  --skip-coverage           build agent opens the PR directly (no coverage gate)
  --skip-preflight          skip the preflight quality gate
  --rebuild                 rebuild stories the epic already marks Done
  --allow-undenied          start even with a host-auth role (merge/review) routed
                            to a harness that renders no deny baseline (issue #654)
  --sequential              one story at a time (no cohort parallelism)
  --concurrency=N           max stories of a cohort to run at once in parallel
                            mode (default 5; --sequential forces 1)
  --limit=N                 build at most N stories
  --coverage-threshold=N    required new-code coverage % (default 90)
  --preflight-timeout=SEC   abort the preflight gate after SEC seconds (default 1800)
  --host=HOST               github|gitlab — override host auto-detection for the
                            deterministic change-request open (issue #608).
                            Default: the story's own `story_inventory` mapping
                            (as recorded by `sdlc issues init --host`), else
                            auto-detect from the origin remote
  --budget=N                token ceiling for the run; a $-value (e.g. $5) is
                            converted to a notional API-equivalent token ceiling
  --budget-policy=POLICY    on crossing the ceiling: pause (resumable, default)
                            or abort (terminal stop)
  --rate-limit-max-wait=SEC in-process auto-wait cap for a Max rate-limit pause
                            (default 18000 ≈ 5h); a reset within it auto-resumes
                            the same run, beyond it parks RATE_LIMITED for resume
  --window-budget=N         configured per-window token budget (a $-value
                            converts to a notional ceiling); 0 = rely only on
                            live rate-limit signals (default)
  --window=SEC              rolling rate-limit window length (default 18000 ≈ 5h)
  --rate-limit-threshold=F  pause at this fraction of the window budget
                            (default 1.0; <1 pauses near the limit)
  --cost-threshold=N        per-stage pre-dispatch estimate ceiling; over it,
                            --auto warns and proceeds, interactive gates the
                            stage before spend. A $-value converts to a notional
                            token ceiling; 0 = estimate only, no gate (default)
  --model-routing=PROFILE   per-stage model map: balanced | quality-first |
                            quota-max | off. DEFAULT: balanced — routing is on
                            unless you pass an explicit `off`, which falls back
                            to the CLI default model for every stage. Balanced
                            cuts quota burn; the adversarial skeptic keeps an
                            Opus floor on high-risk / large stories and tiers
                            down to Sonnet on low-risk ones. Every run prints
                            and ledger-logs the routing it resolved
  --model-<stage>=MODEL     pin one stage's model, winning over the map (escape
                            hatch), e.g. --model-build=opus --model-merge=haiku
  --harness ROLE=NAME,...   route pipeline roles to harnesses from the registry
                            (controller/config/harnesses.yaml), e.g.
                            --harness build=claude,review=codex,qa=codex. Roles:
                            build, coverage (qa), review, merge, docs. Unmapped
                            roles run on the default (claude). An unknown/disabled
                            harness fails fast in preflight. A repo can set its own
                            default in a root .sdlc-harness.yaml (the flag wins);
                            see docs/harness-adapters.md
  --thinking-cap=N          cap per-request thinking tokens (MAX_THINKING_TOKENS)
                            on every dispatched agent; 0 = no cap (default)
  --sandbox                 run the writer agents (build/coverage/bugfix) inside
                            a no-egress, cap-dropped, non-root container with only
                            a self-contained story clone mounted (recommended for
                            untrusted repos); fails fast if no container runtime
                            or pinned image is present. SDLC_SANDBOX=1 is the
                            per-repo config equivalent
  --predict                 compute + record a per-story predicted token cost and
                            rework probability before dispatch, from the ledger's
                            own reconciled history, and reconcile prediction-vs-
                            actual after. With it on, --cost-threshold gates on
                            the predicted story cost (confidence-labelled),
                            --budget flags a run whose accrued + predicted-
                            remaining tokens project past the ceiling, and
                            --window-budget reports the batch's projected window
                            fit; each falls back to the point-keyed estimate,
                            logged, when no usable prediction exists. Off by
                            default (stage estimates then use the 14.1-002
                            heuristic) unless the repo's .sdlc-model-routing.yaml
                            sets `predict: true` (the routing banner says which);
                            score it with `sdlc predict-quality`
  --no-predict              switch prediction off for this run, beating a
                            repo-level `predict: true`
"""


@app.command(
    help=PLANNED_SUBCOMMANDS["build"],
    epilog=_BUILD_EPILOG,
    context_settings={"allow_extra_args": True, "ignore_unknown_options": True},
)
def build(ctx: typer.Context) -> None:
    """Run the full build-stories orchestration for a scope.

    Scope is ``all``, ``epic-NN``, ``nfr``, an epic name, or a single story
    ``X.Y-NNN`` / ``NFR-<AREA>-NNN``.
    Flags: ``--dry-run --auto --skip-coverage --skip-preflight --rebuild
    --sequential --limit=N --coverage-threshold=N --preflight-timeout=SEC`` (see
    the epilog in ``build --help``). The controller owns the state machine;
    agents are dispatched as subprocesses and every response is schema-validated
    before the next stage runs.
    """
    from sdlc.build import parse_build_args, run_build
    from sdlc.discovery import discover_queue
    from sdlc.ledger_view import Ledger, default_db_path, make_render_view
    from sdlc.registry import Registry

    # Story 32.1-001: `--enqueue` records a job in the host queue instead of
    # running now. Stripped before parsing so the rest of the flag surface is
    # unchanged; when absent this is a no-op and behaviour stays byte-identical
    # to before this story (AC2).
    enqueue = "--enqueue" in ctx.args
    args, pin_host, pin_pool = _split_fleet_flags(
        [arg for arg in ctx.args if arg != "--enqueue"], enqueue=enqueue
    )

    try:
        opts = parse_build_args(args)
    except ValueError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2) from exc

    if enqueue:
        _enqueue_job(
            kind="build", scope=opts.scope, cli_args=args,
            harness_map=opts.harness_map, host=pin_host, pool=pin_pool,
        )
        raise typer.Exit(code=0)

    # Story 20.7-005: merge a repo-root `.sdlc-harness.yaml` under the CLI
    # `--harness` map (precedence: CLI flag > repo file > built-in default) so the
    # preflight below and every stage dispatch see one effective role->harness map.
    # A malformed file or an unknown role fails fast here, the same path as the flag.
    # The harness registry's top-level `default:` is the global default harness: it
    # routes every role left unmapped by `--harness` and the repo
    # `.sdlc-harness.yaml`. Precedence: --harness flag > repo file > registry
    # default > built-in claude. A registry default of `claude` (or a missing
    # registry) is a no-op, so the empty-map fast path below still skips routing
    # and behaviour is byte-identical to today.
    opts.harness_map = _effective_harness_map(opts.harness_map)

    # Story 20.2-001: resolve and validate per-role harness routing before any
    # stage runs. An unknown/disabled harness, a missing registry, or a conflict
    # with the adversarial-reviewers registry fails fast here (no half-run). With
    # no `--harness` map (and no repo file) this is skipped entirely — behaviour is
    # unchanged.
    if opts.harness_map:
        from sdlc.role_routing import (
            RoleRoutingError,
            check_review_bridge,
            default_registry_path,
            default_reviewers_path,
            reconcile_reviewer_registry,
            resolve_role_routing,
        )

        try:
            resolved_harnesses = resolve_role_routing(
                opts.harness_map, config_path=default_registry_path()
            )
            check_review_bridge(
                resolved_harnesses, reviewers_path=default_reviewers_path()
            )
            # Story 20.3-002: the reviewer registry is a view over the harness
            # registry — fail fast if a Codex reviewer link has diverged from its
            # harness (dangling link, or enabled-reviewer/disabled-harness).
            reconcile_reviewer_registry(
                registry_path=default_registry_path(),
                reviewers_path=default_reviewers_path(),
            )
        except RoleRoutingError as exc:
            typer.echo(f"error: {exc}", err=True)
            raise typer.Exit(code=2) from exc

    queue = discover_queue(opts.scope)

    # A targeted scope that matches nothing is almost always a typo or an
    # unsupported form — fail loudly rather than reporting a hollow success.
    # (`all` legitimately yields an empty queue in a fresh repo; leave it be.)
    if opts.scope.lower() != "all" and not queue:
        typer.echo(
            f"error: scope '{opts.scope}' matched no stories — check the story id "
            "or epic name/number.",
            err=True,
        )
        raise typer.Exit(code=2)

    ledger = Ledger(default_db_path())
    # Bring a pre-existing ledger up to the current schema before the build
    # reads or writes it (run_build's init() also migrates, but a stale DB must
    # be safe the moment any code touches it). No-op when no DB exists yet.
    ledger.ensure_migrated()
    # Story 22.5-001 AC1: resolve the host adapter once so run_build can stamp the
    # run's actor from host identity. Best-effort — a repo with no/unsupported
    # host remote yields no adapter, and run_build degrades the actor to
    # `unknown` (it never blocks a build; AC3).
    from sdlc.issue_host import IssueHostError, get_adapter, resolve_forge

    try:
        resolution = resolve_forge(Path.cwd())
        actor_adapter = get_adapter(resolution.host, instance_url=resolution.instance_url)
    except IssueHostError:
        actor_adapter = None
    # Story 35.5-002: SIGTERM / Ctrl-C take the agents down and close the run.
    with stop_guard():
        result = run_build(
            opts,
            queue=queue,
            ledger=ledger,
            render_view=make_render_view(ledger.db_path),
            registry=Registry(),
            actor_adapter=actor_adapter,
        )

    if result.skipped_in_test:
        # Story 12.1-002: the recursion guard fired (SDLC_IN_TEST set) — a project
        # test invoked `sdlc build` bare during preflight. Report and exit cleanly
        # so the parent suite does not recurse into pytest-within-pytest.
        from sdlc.build import IN_TEST_ENV_VAR

        typer.echo(
            f"{IN_TEST_ENV_VAR} is set — skipping real build orchestration "
            "(recursion guard, Story 12.1-002)."
        )
        raise typer.Exit(code=0)

    if result.dirty_tree:
        # Issue #590: refused before any dispatch — nothing was stashed, moved, or
        # committed, so the changes below are still exactly where FX left them.
        from sdlc.build import format_dirty_tree

        typer.echo(
            format_dirty_tree(Path.cwd(), result.dirty_tree, "sdlc build"), err=True
        )
        raise typer.Exit(code=1)

    if result.undenied_host_auth:
        # Issue #654: refused before any dispatch — a host-auth role was routed to
        # a harness that renders no deny baseline.
        from sdlc.role_routing import format_undenied_host_auth

        typer.echo(
            format_undenied_host_auth(result.undenied_host_auth, "sdlc build"),
            err=True,
        )
        raise typer.Exit(code=1)

    if result.forge_error:
        # Story 30.1-001 AC3: a malformed `.sdlc-forge.yaml` — refused before
        # preflight, the ledger, and any dispatch. Exit 2 (a bad declaration is a
        # configuration error), matching `sdlc fix`/`issues init`/`dashboard`.
        typer.echo(f"error: {result.forge_error}", err=True)
        raise typer.Exit(code=2)

    if result.preflight_failed:
        typer.echo(
            "PRE_FLIGHT_FAILURE: the preflight gate did not pass — see the "
            "PRE_FLIGHT_TIMEOUT or PRE_FLIGHT_RED line above for which. "
            "Fix before building.",
            err=True,
        )
        raise typer.Exit(code=1)

    if result.resume_required:
        # Issue #527: a queued story is already parked on an open change request
        # from a prior run — rebuilding it would collide with that branch/CR.
        from sdlc.build import format_resume_required

        typer.echo(format_resume_required(result.resume_required), err=True)
        raise typer.Exit(code=1)

    if result.dry_run:
        typer.echo(f"dry run: {result.planned} stories queued (not building).")
        raise typer.Exit(code=0)

    typer.echo(
        f"build finished: {result.completed} done, {result.failed} failed, "
        f"{result.blocked} blocked, {result.needs_attention} need attention, "
        f"{result.awaiting_approval} awaiting approval, {result.skipped} skipped."
    )
    # Story 14.1-001: a budget-gated stop is reported with the labelled-notional
    # dollar figure so the $ is never mistaken for real subscription spend. Pause
    # leaves the run resumable; abort is a terminal stop.
    if result.budget_stopped:
        from sdlc.build import notional_cost_label

        tail = (
            "run paused — raise --budget and `sdlc resume` to continue."
            if result.budget_policy == "pause"
            else "run aborted."
        )
        typer.echo(
            f"budget ceiling crossed: {result.accrued_tokens} tokens accrued "
            f"(ceiling {opts.budget}); "
            f"{notional_cost_label(result.notional_cost_usd)} — {tail}"
        )
    # Story 14.1-003: a rate-limit park (reset beyond the auto-wait cap) leaves
    # the run RATE_LIMITED (resumable). Report it as a time-based pause, not a
    # failure, so a wrapper knows `sdlc resume` will continue it once the window
    # reopens. (Within-cap auto-waits never reach here — they resume in-process.)
    if result.rate_limited:
        waited = (
            f" (auto-waited {result.rate_limit_waited_s}s first)"
            if result.rate_limit_waited_s
            else ""
        )
        typer.echo(
            f"rate limit reached{waited} — run parked RATE_LIMITED; `sdlc resume` "
            "continues it once the Max plan's window reopens."
        )
    # Story 14.1-002: the interactive cost gate paused the run (resumable). Report
    # it so a wrapper knows to raise --cost-threshold and resume.
    if result.cost_gated:
        typer.echo(
            "cost gate reached — run paused IN_PROGRESS; raise --cost-threshold "
            "and `sdlc resume` to continue the gated stage."
        )
    # An AWAITING_APPROVAL run is honestly not a failure (Story 12.3-003), but it
    # still needs FX to act, so it is not "clean" — exit non-zero like
    # NEEDS_ATTENTION so a wrapping script never reads it as fully done. A
    # budget-stopped, rate-limited, or cost-gated run is likewise not fully done.
    clean = (
        result.failed == 0
        and result.blocked == 0
        and result.needs_attention == 0
        and result.awaiting_approval == 0
        and not result.budget_stopped
        and not result.rate_limited
        and not result.cost_gated
    )
    raise typer.Exit(code=0 if clean else 1)


_FIX_EPILOG = """\
\b
Target (positional — pass exactly one):
  <issue-number>   a single open GitHub issue, e.g. `sdlc fix 123`
  all              every open issue (bugs first, then enhancements by priority)
  next             the highest-priority open bug (see --limit for the top N)

\b
Flags:
  --enqueue                 record a `queued` job in the host queue
                             ($XDG_STATE_HOME/sdlc/queue.db) instead of running
                             now; no run starts. Manage it with `sdlc queue`,
                             drain it with `sdlc queue run`. Omitted: runs now.
                             With SDLC_QUEUE_URL set the job goes to the fleet
                             queue instead, with the repo, origin URL and the
                             harness/sandbox it needs recorded (Story 35.3-001)
  --host=WORKER-HOST        --enqueue only: pin the fleet job to the machine
                             named (`--host home-lab` or `--host=home-lab`); an
                             unknown host is refused, listing the known workers,
                             and so is a host whose workers run none of the
                             repo's `platforms` (.sdlc-forge.yaml, Story 35.2-015).
                             `--host github|gitlab` (either form) is still the
                             forge override (issue #606)
  --pool=POOL               --enqueue only: run the fleet job only on a worker
                             serving that subscription pool (e.g. claude-shared)
  --limit=N                 batch only: cap the issue set (`next` defaults to 1)
  --sequential              batch only: one issue fully completes before the next
  --concurrency=N           batch only: issue-level worker cap (default 5)
  --skip-coverage           build agent opens the PR directly (no coverage gate)
  --coverage-threshold=N    required new-code coverage % (default 90)
  --skip-preflight          skip the preflight quality gate
  --preflight-timeout=SEC   abort the preflight gate after SEC seconds (default 1800)
  --allow-dirty             no effect: a fix runs in its own worktree and never
                            touches the checkout (kept for compatibility)
  --allow-undenied          start even with a host-auth role (merge/review) routed
                            to a harness that renders no deny baseline (issue #654)
  --force                   take over a run/scope another (dead) process still shows live (issue #595)
  --e2e-gate=warn|off       run the advisory E2E gate after review (default off)
  --skip-e2e                alias for --e2e-gate=off
  --host=github|gitlab      override host auto-detection (default: auto-detect from origin)
  --ci-gate-timeout=SECS    merge CI gate: max wait for the PR/MR pipeline (default 1800)
  --ci-gate-poll=SECS       merge CI gate: seconds between status polls (default 30)
  --ci-gate-no-ci=allow|deny  merge CI gate: merge or refuse when no pipeline exists (default allow)

\b
Every issue is fixed in its own worktree (`.claude/worktrees/agent-<run>-issue-<N>`)
on `feature/issue-<N>`; your checkout's branch, index and uncommitted changes are
never touched. The worktree is removed when the fix closes (branch/PR kept) and
kept for `sdlc resume` when the fix parks on a rate limit.

Batch runs investigate every issue first, then serialize only issues that touch
overlapping files while independent ones run concurrently. The run appears in
`sdlc dashboard` beside `sdlc build` runs.
"""


@app.command(
    help=PLANNED_SUBCOMMANDS["fix"],
    epilog=_FIX_EPILOG,
    context_settings={"allow_extra_args": True, "ignore_unknown_options": True},
)
def fix(ctx: typer.Context) -> None:
    """Autonomously fix one or many GitHub issues end-to-end.

    Fetches the issue(s), investigates the root cause, then drives the reused
    build → coverage → review → merge pipeline (with the bounded bugfix loop and
    high-risk merge parking) before a best-effort summary — mirroring the
    fix-issue skill in the controller (issue #436). ``all`` / ``next`` fan the
    pipeline out across many issues, serializing only those with overlapping files.
    """
    from sdlc.fix_issue import (
        FixBatchOptions,
        FixConfigError,
        FixOptions,
        parse_fix_args,
        run_fix,
        run_fix_batch,
    )
    from sdlc.issue_host import IssueHostError
    from sdlc.ledger_view import Ledger, default_db_path, make_render_view

    # Story 32.1-001: `--enqueue` records a job in the host queue instead of
    # running now — mirrors `sdlc build --enqueue` (see its comment there).
    enqueue = "--enqueue" in ctx.args
    args, pin_host, pin_pool = _split_fleet_flags(
        [arg for arg in ctx.args if arg != "--enqueue"], enqueue=enqueue
    )

    try:
        opts = parse_fix_args(args)
    except FixConfigError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2) from exc

    if enqueue:
        scope = str(opts.issue) if isinstance(opts, FixOptions) else opts.target
        _enqueue_job(
            kind="fix", scope=scope, cli_args=args,
            harness_map=opts.harness_map, host=pin_host, pool=pin_pool,
        )
        raise typer.Exit(code=0)

    # Issue #551: resolve the same role->harness map `sdlc build` does, so a repo
    # configured for another harness stops silently running its fixes on Claude.
    # An empty map (no config anywhere) leaves dispatch byte-identical.
    opts.harness_map = _effective_harness_map(opts.harness_map)

    ledger = Ledger(default_db_path())
    ledger.ensure_migrated()

    # Story 30.1-001 AC3: `_resolve_fix_forge` raises on a malformed
    # `.sdlc-forge.yaml` so a typo fails at preflight rather than mid-pipeline —
    # but "fails fast" must mean one actionable line and exit 2, not a raw
    # traceback out of the command. Only the declaration error is caught here;
    # `_run_fix_batch_cli`'s own `typer.Exit` passes straight through.
    try:
        with stop_guard():  # Story 35.5-002: a stop takes the agents down
            if isinstance(opts, FixBatchOptions):
                # _run_fix_batch_cli always raises typer.Exit — it never returns here.
                _run_fix_batch_cli(opts, ledger, run_fix_batch, make_render_view)

            result = run_fix(
                opts, ledger=ledger, render_view=make_render_view(ledger.db_path)
            )
    except IssueHostError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2) from exc

    if result.undenied_host_auth:
        # Issue #654: refused before any dispatch — a host-auth role was routed to
        # a harness that renders no deny baseline.
        from sdlc.role_routing import format_undenied_host_auth

        typer.echo(
            format_undenied_host_auth(result.undenied_host_auth, "sdlc fix"), err=True
        )
        raise typer.Exit(code=1)

    if result.preflight_failed:
        typer.echo(
            "PRE_FLIGHT_FAILURE: the preflight gate did not pass — see the "
            "PRE_FLIGHT_TIMEOUT or PRE_FLIGHT_RED line above for which. "
            "Fix before running `sdlc fix`.",
            err=True,
        )
        raise typer.Exit(code=1)

    if result.aborted:
        typer.echo(f"fix aborted for issue #{result.issue}: {result.abort_reason}")
        raise typer.Exit(code=1)

    if result.investigation_blocked:
        typer.echo(
            f"fix blocked for issue #{result.issue}: investigation needs a human "
            f"decision ({result.block_reason})."
        )
        raise typer.Exit(code=1)

    pr = f" (PR #{result.pr_number})" if result.pr_number else ""
    typer.echo(f"fix finished for issue #{result.issue}: {result.status}{pr}.")
    raise typer.Exit(code=0 if result.status == "DONE" else 1)


def _run_fix_batch_cli(opts, ledger, run_fix_batch, make_render_view) -> None:
    """Drive a batch fix run and translate its outcome into output + an exit code.

    Exit 0 only when every issue landed cleanly (run terminal DONE and nothing
    failed); any failed/blocked/parked issue, a preflight failure, or a batch that
    could not even select issues exits non-zero.
    """
    result = run_fix_batch(
        opts, ledger=ledger, render_view=make_render_view(ledger.db_path)
    )

    if result.undenied_host_auth:
        # Issue #654: refused before any dispatch — a host-auth role was routed to
        # a harness that renders no deny baseline.
        from sdlc.role_routing import format_undenied_host_auth

        typer.echo(
            format_undenied_host_auth(result.undenied_host_auth, "sdlc fix"), err=True
        )
        raise typer.Exit(code=1)

    if result.preflight_failed:
        typer.echo(
            "PRE_FLIGHT_FAILURE: the preflight gate did not pass — see the "
            "PRE_FLIGHT_TIMEOUT or PRE_FLIGHT_RED line above for which. "
            "Fix before running `sdlc fix`.",
            err=True,
        )
        raise typer.Exit(code=1)

    if result.no_issues:
        typer.echo(result.summary or "no issues matched the batch target.")
        raise typer.Exit(code=0 if result.status == "DONE" else 1)

    typer.echo(result.summary)
    clean = result.status == "DONE" and result.failed == 0
    raise typer.Exit(code=0 if clean else 1)


@app.command(help=PLANNED_SUBCOMMANDS["resume"])
def resume(
    scope: list[str] | None = typer.Argument(
        None,
        help="Scope(s) of the run to resume: all, epic-NN, an epic name, or "
        "X.Y-NNN. Several scopes (space- or comma-separated, any order) resume a "
        "composite run; default all.",
    ),
    run: str | None = typer.Option(
        None,
        "--run",
        help="Resume a specific run id (default: the latest incomplete run).",
    ),
    db: Path | None = typer.Option(
        None, "--db", help="Ledger DB path (default: ./.sdlc-state.db)."
    ),
    budget: str | None = typer.Option(
        None,
        "--budget",
        help="Raise/override the run's token budget (a $-value converts to a "
        "notional API-equivalent ceiling). Required to continue a budget-paused run.",
    ),
    budget_policy: str | None = typer.Option(
        None,
        "--budget-policy",
        help="Override the budget policy: pause or abort.",
    ),
    cost_threshold: str | None = typer.Option(
        None,
        "--cost-threshold",
        help="Raise/override the per-stage cost-estimate gate (a $-value converts "
        "to a notional token ceiling; 0 disables it). Pass this to continue a "
        "story the gate parked.",
    ),
    concurrency: int | None = typer.Option(
        None,
        "--concurrency",
        help="Override the cohort worker cap for this resume (>= 1; default: the "
        "value the original run used). A serial-mode run stays one-at-a-time.",
        min=1,
    ),
    force: bool = typer.Option(
        False,
        "--force",
        help="Take over a run the registry shows already live under another pid "
        "(issue #595). Use only once you have confirmed that pid is gone.",
    ),
) -> None:
    """Resume an interrupted build from the SQLite ledger.

    Finds the most recent incomplete run for ``scope`` (a run still marked
    IN_PROGRESS because it never reached a clean close-out), recomputes the
    remaining queue from the markdown epics, and re-enters the 4-stage loop at
    the exact stage each story was interrupted in — branch, PR number, and
    attempt count preserved. Completed stories are not rebuilt. A run with no
    incomplete stories is a no-op that reports "nothing to resume" and exits 0.

    Issue #679: a run the controller closed FAILED (e.g. every dispatch hit a
    transient auth/rate error) is never auto-picked here — FAILED also covers
    genuinely dead runs — but if the scope's latest FAILED run still has
    resumable stories, the "nothing to resume" message names it and the exact
    ``sdlc resume --run <id>`` command that would finish it.

    Story 14.1-001: a budget-paused run carries its token ceiling, so resuming
    without raising it re-pauses immediately. Pass ``--budget`` to raise it and
    continue.

    Issue #547: an interrupted ``sdlc fix`` run resumes here too — it is handed to
    the fix pipeline, which re-enters at the stage it died in rather than being
    run through the markdown-queue path (which used to dispatch nothing and then
    close the run out DONE). A fix run that recorded no investigation plan — one
    started before that plan was persisted — is refused and left resumable rather
    than continued on a freshly invented plan.

    Story 35.4-005: a run whose preflight gate never passed re-runs the gate
    before any story. An ``sdlc fix all`` / ``next`` batch has no resume path, so
    one whose gate never passed is refused (exit 1) — re-run the batch instead.
    One interrupted in the gate is closed ABORTED, so the next resume moves on.
    A fresh ``sdlc build`` / ``sdlc fix`` of the same scope closes a dead run whose
    gate never passed — died in it, or came back red — ABORTED too, so neither
    resume nor its "failed with resumable stories" hint rebuilds what it took over.

    Issue #595: refused (exit 1, run untouched) when the host registry shows this
    run already live under another pid — two processes must never drive the same
    run at once. Pass ``--force`` to take over, but only once you have confirmed
    that pid is actually gone. ``sdlc runs`` shows a stale run as ``DEAD``, and a
    run whose pid is gone is not refused, so plain resume takes it.
    """
    from sdlc.build import _parse_budget_value
    from sdlc.discovery import canonical_scope
    from sdlc.issue_host import IssueHostError
    from sdlc.ledger_view import Ledger, default_db_path, make_render_view
    from sdlc.resume import has_resumable_work, run_resume

    # Story 19.1-001: fold the (possibly several) positional scopes into one
    # canonical label so a composite run resumes in any order; no positional
    # defaults to `all`, exactly as before.
    scope_label = canonical_scope(scope or ["all"])

    budget_tokens: int | None = None
    if budget is not None:
        try:
            budget_tokens, _ = _parse_budget_value(budget)
        except ValueError as exc:
            typer.echo(f"error: {exc}", err=True)
            raise typer.Exit(code=2) from exc
    if budget_policy is not None and budget_policy not in {"pause", "abort"}:
        typer.echo(
            f"error: invalid --budget-policy: {budget_policy} (expected pause|abort)",
            err=True,
        )
        raise typer.Exit(code=2)
    cost_threshold_tokens: int | None = None
    if cost_threshold is not None:
        try:
            cost_threshold_tokens, _ = _parse_budget_value(cost_threshold)
        except ValueError as exc:
            typer.echo(f"error: {exc}", err=True)
            raise typer.Exit(code=2) from exc

    db_path = db or default_db_path()
    ledger = Ledger(db_path)
    # Migrate a pre-existing (possibly stale) ledger before resume reads it.
    ledger.ensure_migrated()
    run = _resolve_run_option(ledger, run)
    # Story 30.1-001 AC3: resuming a fix run re-resolves the forge
    # (`fix_issue.resume_fix`), so a malformed `.sdlc-forge.yaml` must report one
    # actionable line here too rather than escaping as a traceback — the same
    # contract `sdlc fix` honours.
    try:
        with stop_guard():  # Story 35.5-002: a stop takes the agents down
            result = run_resume(
                scope_label,
                ledger=ledger,
                run_id=run,
                render_view=make_render_view(db_path),
                budget=budget_tokens,
                budget_policy=budget_policy,
                cost_threshold=cost_threshold_tokens,
                concurrency=concurrency,
                force=force,
            )
    except IssueHostError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2) from exc

    if result.refused:
        typer.echo(result.refusal_reason, err=True)
        raise typer.Exit(code=1)

    if result.preflight_failed:
        typer.echo(
            "PRE_FLIGHT_FAILURE: the preflight gate did not pass on resume — see the "
            "PRE_FLIGHT_TIMEOUT or PRE_FLIGHT_RED line above for which. "
            "The run is marked FAILED and nothing was dispatched: fix the suite and "
            "resume again, or start a fresh run, which is where --skip-preflight "
            "and --preflight-timeout apply.",
            err=True,
        )
        raise typer.Exit(code=1)

    if result.nothing_to_resume:
        if result.run_id is None:
            # Issue #679: latest_resumable_run deliberately never auto-picks a
            # FAILED run (it may be genuinely dead), but one closed FAILED on a
            # transient dispatch error can still finish via an explicit --run —
            # name it instead of silently reporting nothing to do.
            failed_run_id = ledger.latest_failed_run(scope_label)
            if failed_run_id is not None and has_resumable_work(ledger, failed_run_id):
                typer.echo(
                    f"nothing to resume: no incomplete run for scope '{scope_label}', "
                    f"but run {failed_run_id[:8]} failed with resumable stories — try: "
                    f"sdlc resume --run {failed_run_id} {scope_label}"
                )
            else:
                typer.echo(f"nothing to resume: no incomplete run for scope '{scope_label}'.")
        else:
            typer.echo(
                f"nothing to resume: run {result.run_id[:8]} has no incomplete stories."
            )
        raise typer.Exit(code=0)

    typer.echo(
        f"resume finished: {result.completed} done, {result.failed} failed, "
        f"{result.blocked} blocked, {result.needs_attention} need attention, "
        f"{result.awaiting_approval} awaiting approval ({result.resumed} resumed)."
    )
    if result.budget_stopped:
        from sdlc.build import notional_cost_label

        tail = (
            "run paused — raise --budget further and `sdlc resume` to continue."
            if result.budget_policy == "pause"
            else "run aborted."
        )
        typer.echo(
            f"budget ceiling crossed: {result.accrued_tokens} tokens accrued; "
            f"{notional_cost_label(result.notional_cost_usd)} — {tail}"
        )
    # Story 14.1-003: a resume that re-hit the window beyond the cap re-parks.
    if result.rate_limited:
        # Issue #564: say whether the persisted reset epoch was re-checked against
        # the live API, so a re-park nobody verified is never mistaken for one a
        # probe confirmed (the symptom that hid a week-long freeze).
        probed = {
            "unavailable": " (live re-probe confirmed the window is still closed)",
            "unknown": " (no live re-probe available — the stored reset epoch was "
                       "honoured unchecked)",
        }.get(result.rate_limit_probe_status or "", "")
        typer.echo(
            f"rate limit still in effect{probed} — run re-parked RATE_LIMITED; "
            "`sdlc resume` again once the Max plan's window reopens."
        )
    # Story 14.1-002: an un-raised resume re-trips the cost gate (still IN_PROGRESS).
    if result.cost_gated:
        typer.echo(
            "cost gate still in effect — run left IN_PROGRESS; raise "
            "--cost-threshold further and `sdlc resume` to continue."
        )
    clean = (
        result.failed == 0
        and result.blocked == 0
        and result.needs_attention == 0
        and result.awaiting_approval == 0
        and not result.budget_stopped
        and not result.rate_limited
        and not result.cost_gated
    )
    raise typer.Exit(code=0 if clean else 1)


@app.command(help=PLANNED_SUBCOMMANDS["status"])
def status(
    run: str | None = typer.Option(
        None, "--run", help="Run id to inspect (default: the most recent run)."
    ),
    db: Path | None = typer.Option(
        None, "--db", help="Ledger DB path (default: ./.sdlc-state.db)."
    ),
    as_json: bool = typer.Option(
        False, "--json", help="Emit a machine-readable JSON snapshot."
    ),
    markdown: bool = typer.Option(
        False,
        "--markdown",
        help="Emit a portable, secret-free markdown handoff (readiness + run + approvals).",
    ),
    write: Path | None = typer.Option(
        None,
        "--write",
        help="With --markdown, write the report to this file instead of stdout.",
    ),
) -> None:
    """Show the progress of a build run from the SQLite ledger.

    Reads the ledger **read-only** (safe to poll while a build is writing) and
    prints a run summary, a per-story table, and the most recent events. With
    ``--json`` it emits one object so the build-stories skill can poll it and
    report progress. With ``--markdown`` (optionally ``--write <file>``) it emits
    a portable handoff a colleague can paste into an issue or chat. When there is
    no ledger or no run yet it says so and exits 0 — absence means "not started",
    not an error.
    """
    from sdlc.build import Ledger, status_snapshot
    from sdlc.ledger_view import default_db_path

    db_path = db or default_db_path()
    ledger = Ledger(db_path)
    # Apply any pending migrations (writable connection) before the read-only
    # snapshot, so a stale ledger never crashes the query with "no such column".
    # No-op when the DB does not exist — absence stays "not started".
    ledger.ensure_migrated()
    snap = status_snapshot(ledger, _resolve_run_option(ledger, run))

    # The markdown handoff (Story 15.1-002) renders even with no run — readiness
    # and "no active run" are exactly what a colleague needs to share.
    if markdown:
        from sdlc.doctor import run_doctor
        from sdlc.status import format_markdown

        report = run_doctor(db_path=db_path)
        md = format_markdown(snap, report.to_dict())
        if write is not None:
            write.write_text(md, encoding="utf-8")
            typer.echo(f"wrote status handoff to {write}")
        else:
            typer.echo(md, nl=False)
        raise typer.Exit(code=0)

    if snap["run"] is None:
        if as_json:
            typer.echo(json.dumps(snap, default=str))
        else:
            typer.echo(f"no build run found in ledger: {db_path}")
        raise typer.Exit(code=0)

    if as_json:
        typer.echo(json.dumps(snap, default=str))
        raise typer.Exit(code=0)

    # Human-readable snapshot.
    run_id = snap["run"]["id"]
    counts = snap["counts"]
    stories = snap["stories"]
    events = snap["events"]
    # Story 17.3-001: surface the run's real concurrency — "N/M workers busy" —
    # so a parallel run shows several stories active at once, not just one. Only
    # a genuine parallel run (cap > 1) carries the figure; a serial run is silent.
    concurrency = snap["run"].get("concurrency") or {}
    worker_limit = concurrency.get("limit") or 1
    workers = (
        f", {concurrency.get('active', 0)}/{worker_limit} workers busy"
        if worker_limit > 1
        else ""
    )
    typer.echo(
        f"run {run_id[:8]}  {snap['run'].get('status', '?')}  "
        f"{counts['done']}/{counts['total']} done, {counts['failed']} failed, "
        f"{counts['blocked']} blocked, {counts['in_progress']} in progress  "
        f"(scope={snap['run'].get('scope', '?')}, {snap['run'].get('mode', '?')}{workers})"
    )
    # Story 35.4-005: the preflight gate, named while it runs and — for a run it
    # failed — with the PRE_FLIGHT_* reason, which no story row can carry.
    from sdlc.status import format_preflight

    preflight_line = format_preflight(
        snap["run"].get("preflight"), phase=snap["run"].get("phase")
    )
    if preflight_line:
        typer.echo(preflight_line)
    # Story 27.3-004: rate-limit stall time, kept apart from stage durations so
    # quota backoff is diagnosable at a glance. Silent when the run never stalled.
    stall_s = snap["run"].get("stall_seconds") or 0
    if stall_s:
        typer.echo(
            f"rate-limit stalls: {stall_s}s waited (not counted as agent runtime)"
        )
    run_usage = snap["run"].get("usage") or {}
    if run_usage.get("cost_usd") is not None:
        from sdlc.cost_estimate import price_vintage_label

        typer.echo(
            f"cost: {price_vintage_label(run_usage['cost_usd'])} "
            "(API-equivalent, not billed on subscription)"
        )
    if stories:
        # Story 27.2-002 AC4: MODEL shows the tier(s) the story's stages ran on
        # (first-use order); "-" when routing was off (CLI default everywhere).
        typer.echo(f"  {'STORY':<14}{'STATUS':<13}{'STAGE':<11}{'PR':<7}MODEL")
        for s in stories:
            stage = s.get("current_stage") or "-"
            pr = s.get("pr_number")
            pr_disp = f"#{pr}" if pr else "-"
            models_disp = ",".join(s.get("models") or []) or "-"
            typer.echo(
                f"  {str(s.get('story_id', '?')):<14}"
                f"{str(s.get('status', '?')):<13}{str(stage):<11}"
                f"{pr_disp:<7}{models_disp}"
            )
            # Story 35.5-001: a story parked on pushed recovery work says so —
            # "fix pushed · awaiting CI · <sha> · PR #N" — instead of a bare status.
            if s.get("status_detail"):
                typer.echo(f"    ↳ {s['status_detail']}")
            # Sub-stage activity for an in-flight story (Story 11.1-002): the
            # latest progress milestone, e.g. "↳ build: editing cli.py". Absent
            # for finished stories or runs without streamed progress.
            activity = s.get("activity")
            if s.get("status") == "IN_PROGRESS" and activity:
                msg = activity.get("message") or activity.get("kind") or ""
                act_stage = activity.get("stage") or stage
                if msg:
                    typer.echo(f"    ↳ {act_stage}: {msg}")
            # Per-story stall time (Story 27.3-004): only stories that actually
            # waited on a rate limit carry the line.
            if s.get("stall_seconds"):
                typer.echo(f"    ⏸ stalled {s['stall_seconds']}s on rate limits")
    if events:
        typer.echo("recent:")
        for e in events:
            typer.echo(
                f"  {e.get('ts', '')}  {str(e.get('level', '')):<8}"
                f"{str(e.get('source') or ''):<11} {e.get('message', '')}"
            )
    raise typer.Exit(code=0)


@app.command(help=PLANNED_SUBCOMMANDS["doctor"])
def doctor(
    db: Path | None = typer.Option(
        None, "--db", help="Ledger DB path (default: ./.sdlc-state.db)."
    ),
    queue: Path | None = typer.Option(
        None,
        "--queue",
        help="Host queue DB path (default: $XDG_STATE_HOME/sdlc/queue.db).",
    ),
    claude_dir: Path | None = typer.Option(
        None,
        "--claude-dir",
        help="Install dir to check (default: ~/.claude).",
    ),
    repo_root: Path | None = typer.Option(
        None,
        "--repo-root",
        help="Config repo root for config checks (default: the git toplevel).",
    ),
    exit_code: bool = typer.Option(
        False,
        "--exit-code",
        help="Exit non-zero when any check is WARN (1) or FAIL (2), for automation.",
    ),
    as_json: bool = typer.Option(
        False, "--json", help="Emit the report as a JSON object."
    ),
    gitlab: bool = typer.Option(
        False,
        "--gitlab",
        help="Also run the GitLab adoption preflight (glab auth, project, CI, gate template).",
    ),
    target: Path | None = typer.Option(
        None,
        "--target",
        help="Target repo root for the GitLab preflight (default: cwd).",
    ),
    skip: list[str] = typer.Option(
        [],
        "--skip",
        help="Leave out every finding of this check id (repeatable), e.g. fleet-agent-drift.",
    ),
    only: list[str] = typer.Option(
        [],
        "--only",
        help="Report only the findings of this check id (repeatable), e.g. worker-keychain.",
    ),
) -> None:
    """Check the install and run state, reporting a remedy for each problem.

    Runs read-only health-checks across install integrity (managed symlinks),
    ledger schema currency + integrity, host queue schema currency + job counts
    by state (Story 32.1-001, ``sdlc queue``'s store), stuck/stale runs (an
    IN_PROGRESS run with a dead pid or no recent activity), config validity
    (settings/schemas parse), ledger-vs-logs usage agreement, per-stage model
    attribution, and dependency
    availability (gh, claude, semgrep, osv-scanner, and a host-aware check for
    glab — WARN when the repo's origin targets GitLab, or is undetectable, and
    glab is missing; not-applicable on a GitHub-targeted repo). Each finding
    reports CLEAN/WARN/FAIL plus the command or doc that fixes it.

    The **model attribution** check (Story 28.1-002) reports the share of
    dispatched stage attempts across the same window carrying a non-NULL
    `stages.model` — the column cost-by-model reads. A completed stage on the
    *latest* run whose own transcript names a model it did not record FAILs (the
    live recording had it and dropped it); older, non-DONE, or unrecoverable
    NULLs WARN and are fixable with `sdlc model-backfill --all` where the
    transcript survives. Rows whose model is genuinely unrecoverable are counted
    as such, never coerced to a placeholder.

    The **usage agreement** check (Story 28.1-001) scores the share of verifiable
    stage attempts across the last 5 runs whose recorded token/cost usage matches
    its session log's ground truth, and enumerates the residual disagreements with
    their reason — `still-divergent` (WARN; run `sdlc usage-reconcile --all` to
    backfill), `log-recovered` (a crashed session: tokens recovered, cost genuinely
    unavailable), or `no-log`/`no-usage` (the transcript was pruned or carried no
    usage — reported as *unverifiable* and excluded from the rate, never counted
    as agreement).

    ``--gitlab`` additionally runs the GitLab adoption preflight against
    ``--target`` (default: cwd): glab installed/authenticated, the project +
    default branch exist, CI is enabled, and the `.gitlab-ci.yml` gate template is
    present (Story 23.6-002). See docs/gitlab-adoption.md for the worked example.

    Always exits 0 by default so it is safe to run anywhere; ``--exit-code`` makes
    a WARN exit 1 and a FAIL exit 2 so a wrapping script can gate on health.

    ``--skip CHECK`` drops that check's findings from the report and its status —
    for a wrapper about to settle the check itself: ``scripts/fleet-bootstrap.sh``
    skips ``fleet-agent-drift`` and ``worker-dashboard`` on a Mac, since the agents
    it re-renders next are what those two judge (Story 35.2-009).

    ``--only CHECK`` keeps just that check's findings: the bootstrap's closing
    summary on a Mac shows ``worker-keychain`` once the worker agent it gates is
    installed (Story 35.2-014).
    """
    from sdlc.doctor import run_doctor

    report = run_doctor(
        repo_root=repo_root,
        claude_dir=claude_dir,
        db_path=db,
        queue_path=queue,
    )

    if gitlab:
        from sdlc.gitlab_preflight import run_gitlab_preflight

        preflight = run_gitlab_preflight(repo_root=target or Path.cwd())
        report.findings.extend(preflight.findings)

    if skip:
        report.findings = [f for f in report.findings if f.check not in skip]
    if only:
        report.findings = [f for f in report.findings if f.check in only]

    if as_json:
        typer.echo(json.dumps(report.to_dict(), default=str))
        raise typer.Exit(code=0)

    for finding in report.findings:
        typer.echo(f"[{finding.status}] {finding.name} — {finding.detail}")
        if finding.remedy:
            typer.echo(f"    ↳ remedy: {finding.remedy}")
    if report.status == "CLEAN":
        typer.echo(f"doctor: all {len(report.findings)} checks passed (CLEAN).")
    else:
        typer.echo(f"doctor: overall {report.status} — see remedies above.")

    if exit_code and report.status != "CLEAN":
        raise typer.Exit(code=2 if report.status == "FAIL" else 1)
    raise typer.Exit(code=0)


@app.command(help=PLANNED_SUBCOMMANDS["runs"])
def runs(
    as_json: bool = typer.Option(
        False, "--json", help="Emit the registry view as a JSON array."
    ),
    prune: bool = typer.Option(
        False, "--prune", help="Remove crashed (dead-pid) entries before listing."
    ),
    finished: bool = typer.Option(
        False, "--finished",
        help="With --prune, also remove finished (FAILED/ABORTED/DONE) entries.",
    ),
    active: bool = typer.Option(
        False, "--active",
        help="List only live, unfinished runs, one per line; nothing when none is.",
    ),
) -> None:
    """List every known run across repos from the host-level registry.

    The registry is a discovery cache written by each ``sdlc build`` (default
    ``~/.sdlc/registry.json``, XDG-aware). A run whose process has died without a
    clean finish surfaces as ``DEAD`` rather than lingering as in-progress;
    ``--prune`` drops those entries, and ``--prune --finished`` also drops
    finished rows (a resolved FAILED/ABORTED run). A stopped run that a newer run
    on the same repo took over reads ``SUPERSEDED`` (with ``superseded_by`` in
    ``--json``) and is not listed by ``--active``. Each repo's own ledger stays authoritative
    for run detail. Exits 0 even when empty — no runs means "nothing started".
    """
    from sdlc.registry import Registry

    if finished and not prune:
        raise typer.BadParameter("--finished requires --prune")
    registry = Registry()
    if prune:
        removed = registry.prune(include_finished=finished)
        if not as_json:
            typer.echo(f"pruned {removed} run(s)." if finished else f"pruned {removed} dead run(s).")

    if active:
        for run in registry.active_sdlc_runs():
            typer.echo(f"{run.run_id} {run.scope} pid {run.pid} {run.repo}")
        raise typer.Exit(code=0)

    rows = registry.view()
    if as_json:
        typer.echo(json.dumps(rows, default=str))
        raise typer.Exit(code=0)

    if not rows:
        typer.echo("no runs registered.")
        raise typer.Exit(code=0)

    typer.echo(f"{'RUN':<14}{'SCOPE':<14}{'STATE':<14}{'PROGRESS':<10}REPO")
    for r in rows:
        run_disp = str(r.get("run_id", "?"))[:12]
        total = r.get("total")
        completed = r.get("completed")
        progress = f"{completed}/{total}" if total is not None else "-"
        typer.echo(
            f"{run_disp:<14}{str(r.get('scope', '?')):<14}"
            f"{str(r.get('state', '?')):<14}{progress:<10}{r.get('repo', '?')}"
        )
    raise typer.Exit(code=0)


@app.command(name="run-open", help=PLANNED_SUBCOMMANDS["run-open"])
def run_open_cmd(
    scope: str = typer.Option(
        ..., "--scope", help="The issue being fixed (e.g. issue-42); the run's scope."
    ),
    db: Path | None = typer.Option(
        None, "--db", help="Ledger DB path (default: ./.sdlc-state.db)."
    ),
    repo: Path | None = typer.Option(
        None, "--repo", help="Repo path recorded in the registry (default: cwd)."
    ),
    mode: str = typer.Option(
        "fix-issue", "--mode", help="Run lineage tag (default: fix-issue)."
    ),
    story_id: str | None = typer.Option(
        None, "--story-id", help="Synthetic story id (default: the scope)."
    ),
    title: str | None = typer.Option(
        None, "--title", help="Human title for the run's story (default: the scope)."
    ),
    pid: int | None = typer.Option(
        None,
        "--pid",
        help="Orchestrator pid whose liveness stands in for the run's (a markdown "
        "skill passes its $PPID, not this subprocess's pid). Default: this process.",
    ),
    as_json: bool = typer.Option(
        False, "--json", help="Emit {run_id, db, story_id} as JSON instead of the id."
    ),
) -> None:
    """Open a fix-issue run in the ledger + host registry.

    Minimal run-logging verb the markdown ``fix-issue`` skill shells out to so its
    session shows up in the multi-run dashboard beside ``sdlc build`` runs. Prints
    the new run id on stdout for the skill to capture; exits non-zero when logging
    is unavailable so the skill's best-effort guard (``|| true``) can carry on.

    Pass ``--pid`` the *orchestrator's* long-lived pid (the skill's ``$PPID``): the
    ``sdlc run-open`` process itself exits immediately, so registering its own pid
    would make the registry derive a still-running fix ``DEAD``.
    """
    from sdlc.runlog import run_open

    handle = run_open(
        scope=scope,
        db=db,
        repo=repo,
        mode=mode,
        story_id=story_id,
        title=title,
        pid=pid,
    )
    if handle is None:
        typer.echo("run-open: logging unavailable (fix continues unlogged).", err=True)
        raise typer.Exit(code=1)
    if as_json:
        typer.echo(
            json.dumps(
                {"run_id": handle.run_id, "db": handle.db, "story_id": handle.story_id}
            )
        )
    else:
        typer.echo(handle.run_id)
    raise typer.Exit(code=0)


@app.command(name="run-stage", help=PLANNED_SUBCOMMANDS["run-stage"])
def run_stage_cmd(
    action: str = typer.Argument(..., help="start | finish"),
    run: str = typer.Option(..., "--run", help="Run id from run-open."),
    stage: str = typer.Option(
        ..., "--stage", help="Phase name (investigate/build/coverage/review/e2e/merge)."
    ),
    db: Path | None = typer.Option(
        None, "--db", help="Ledger DB path (default: ./.sdlc-state.db)."
    ),
    story_id: str | None = typer.Option(
        None, "--story-id", help="Story id (default: the run's sole story)."
    ),
    attempt: int = typer.Option(1, "--attempt", help="Attempt number (default: 1)."),
    status: str = typer.Option(
        "DONE", "--status", help="Terminal status for `finish` (default: DONE)."
    ),
    failure_category: str = typer.Option(
        "", "--failure-category", help="Optional failure category for `finish`."
    ),
) -> None:
    """Log a fix-issue phase boundary to the ledger (best-effort).

    ``start`` appends an IN_PROGRESS stage row; ``finish`` transitions it to
    ``--status``. Exits 2 on a bad action and 1 when the write failed, so the
    skill can ignore logging failures without aborting the fix.
    """
    if action not in ("start", "finish"):
        typer.echo("run-stage: action must be 'start' or 'finish'.", err=True)
        raise typer.Exit(code=2)

    from sdlc.ledger_view import Ledger, default_db_path
    from sdlc.runlog import run_stage

    run = _resolve_run_option(Ledger(db or default_db_path()), run, strict=False) or run
    ok = run_stage(
        action=action,
        run_id=run,
        stage=stage,
        db=db,
        story_id=story_id,
        attempt=attempt,
        status=status,
        failure_category=failure_category,
    )
    raise typer.Exit(code=0 if ok else 1)


@app.command(name="run-close", help=PLANNED_SUBCOMMANDS["run-close"])
def run_close_cmd(
    run: str = typer.Option(..., "--run", help="Run id from run-open."),
    db: Path | None = typer.Option(
        None, "--db", help="Ledger DB path (default: ./.sdlc-state.db)."
    ),
    status: str = typer.Option(
        "DONE", "--status", help="Terminal run status (DONE/FAILED/ABORTED)."
    ),
    completed: int | None = typer.Option(
        None, "--completed", help="Completed count recorded on the run + registry."
    ),
    story_id: str | None = typer.Option(
        None, "--story-id", help="Story id (default: the run's sole story)."
    ),
) -> None:
    """Finalize a fix-issue run terminal in the ledger and the registry.

    Stamps the run (and its sole story) ``--status`` and mirrors it into the
    registry so a clean finish stops deriving as DEAD. Exits 1 when the ledger
    write failed; the registry mirror is best-effort.
    """
    from sdlc.ledger_view import Ledger, default_db_path
    from sdlc.runlog import run_close

    run = _resolve_run_option(Ledger(db or default_db_path()), run, strict=False) or run
    ok = run_close(
        run_id=run, db=db, status=status, completed=completed, story_id=story_id
    )
    raise typer.Exit(code=0 if ok else 1)


@app.command(help="Serve a local web dashboard of live build progress.")
def dashboard(
    run: str | None = typer.Option(
        None, "--run", help="Run id to show (default: always the most recent run)."
    ),
    db: Path | None = typer.Option(
        None, "--db", help="Ledger DB path (default: ./.sdlc-state.db)."
    ),
    port: int = typer.Option(8787, "--port", help="Port to bind (default: 8787)."),
    host: str = typer.Option(
        "127.0.0.1",
        "--host",
        help="Host to bind (default: localhost-only). A blank value is refused: it "
        "would bind every interface.",
    ),
    open_browser: bool = typer.Option(
        False, "--open", help="Open the dashboard in a browser on start."
    ),
    stop: bool = typer.Option(
        False, "--stop", help="Stop a dashboard running on this host:port and exit."
    ),
    restart: bool = typer.Option(
        False,
        "--restart",
        help="Stop any running dashboard on this host:port, then start fresh.",
    ),
) -> None:
    """Serve an auto-refreshing local dashboard of build progress.

    Reads the SQLite ledger read-only and serves it at ``http://host:port`` —
    progress display runs independently of any agent/turn loop, so it stays live
    for the whole build. Runs until Ctrl-C. Binds localhost only by default.

    Use ``--stop`` to stop a (possibly backgrounded) dashboard on this port, or
    ``--restart`` to replace it — handy after upgrading the controller.

    With no ``--db`` the dashboard discovers every run across repos from the
    host-level registry; pass ``--db <path>`` for the single-repo view.
    """
    from sdlc.build import in_test_sentinel
    from sdlc.dashboard import serve, stop_dashboard

    if stop or restart:
        n = stop_dashboard(host, port)
        typer.echo(
            f"stopped {n} dashboard process(es) on {host}:{port}."
            if n
            else f"no dashboard running on {host}:{port}."
        )
        if stop:
            raise typer.Exit(code=0)

    # Story 35.4-006: Python binds a blank host as every interface, and a worker's
    # LaunchAgent rendered while `tailscale ip -4` printed nothing passes exactly
    # that — the login-less dashboard would serve on whatever network the Mac is
    # on. Refused before any bind; --stop/--restart above still reach such a server.
    if not host.strip():
        typer.echo(
            "error: --host is blank, which would bind every interface — pass the "
            "address to serve on (e.g. `tailscale ip -4`), or omit it for localhost-only",
            err=True,
        )
        raise typer.Exit(code=2)

    # Story 12.1-002: never bind a server when running inside another build's
    # preflight test suite (sentinel set) — a project test that invokes `sdlc
    # dashboard` bare would otherwise block the run on a socket. Placed after the
    # --stop/--restart handling (which only kills a server, never binds one) so
    # that legitimate coverage of those paths still runs under the sentinel (AC3).
    if in_test_sentinel():
        from sdlc.build import IN_TEST_ENV_VAR

        typer.echo(
            f"{IN_TEST_ENV_VAR} is set — skipping dashboard server "
            "(recursion guard, Story 12.1-002)."
        )
        raise typer.Exit(code=0)

    from sdlc.issue_host import IssueHostError

    try:
        # db is None → registry-discovery mode (multi-run overview, Story 11.2-002).
        serve(db, host=host, port=port, run_id=run, open_browser=open_browser)
    except OSError as exc:
        # Almost always "address already in use" — a dashboard is likely running.
        typer.echo(
            f"could not bind {host}:{port} ({exc}). A dashboard is probably already "
            f"running at http://{host}:{port} — use `sdlc dashboard --restart` "
            f"to replace it, or `--stop` to stop it.",
            err=True,
        )
        raise typer.Exit(code=0) from exc
    except IssueHostError as exc:
        # Story 30.1-001: a malformed `.sdlc-forge.yaml` in single-repo (--db)
        # mode aborts server startup — the dashboard's preflight.
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2) from exc


@app.command(help=PLANNED_SUBCOMMANDS["state"])
def state(
    run: str | None = typer.Option(
        None, "--run", help="Run id to dump (default: the most recent run)."
    ),
    db: Path | None = typer.Option(
        None, "--db", help="Ledger DB path (default: ./.sdlc-state.db)."
    ),
    as_json: bool = typer.Option(
        False, "--json", help="Emit the stage rows as a JSON array."
    ),
) -> None:
    """Dump the persisted state-machine rows for a run, for debugging.

    Reads the ledger **read-only** and prints one line per stage attempt
    (story id, stage, status, attempt, PR, branch) in a stable, greppable
    format. With ``--json`` it emits the same rows as an array. When there is no
    run it says so and exits 0.
    """
    from sdlc.build import Ledger
    from sdlc.ledger_view import default_db_path
    from sdlc.status import format_state, state_report

    db_path = db or default_db_path()
    ledger = Ledger(db_path)
    # Migrate a pre-existing (possibly stale) ledger before the read-only dump.
    ledger.ensure_migrated()
    rid = _resolve_run_option(ledger, run) or ledger.latest_run_id()

    if rid is None:
        if as_json:
            typer.echo(json.dumps([]))
        else:
            typer.echo(f"no build run found in ledger: {db_path}")
        raise typer.Exit(code=0)

    rows = state_report(ledger, rid)
    if as_json:
        typer.echo(json.dumps(rows, default=str))
        raise typer.Exit(code=0)

    typer.echo(f"state for run {rid[:8]} ({len(rows)} stage rows)")
    for line in format_state(rows):
        typer.echo(line)
    raise typer.Exit(code=0)


@app.command(help=PLANNED_SUBCOMMANDS["validate"])
def validate(
    agent_type: str = typer.Argument(
        ...,
        help=f"Agent type to validate. One of: {', '.join(sorted(AGENT_SCHEMAS))}.",
    ),
    response_file: Path | None = typer.Argument(
        None,
        help="File containing the agent response. Reads stdin when omitted.",
    ),
) -> None:
    """Validate an agent response against its JSON-schema contract.

    Reads the agent's free-form response (from a file or stdin), extracts the
    fenced result block, validates it against the schema for ``agent_type``,
    and prints the validated JSON. Validation failures exit non-zero with an
    actionable message naming the offending field.
    """
    if agent_type not in AGENT_SCHEMAS:
        valid = ", ".join(sorted(AGENT_SCHEMAS))
        typer.echo(
            f"error: unknown agent type {agent_type!r}; expected one of: {valid}",
            err=True,
        )
        raise typer.Exit(code=2)

    if response_file is not None:
        response = response_file.read_text(encoding="utf-8")
    else:
        response = sys.stdin.read()

    try:
        data = parse_and_validate(agent_type, response)
    except ContractError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1) from exc

    typer.echo(json.dumps(data, indent=2, sort_keys=True))


@app.command(name="review-packet", help=PLANNED_SUBCOMMANDS["review-packet"])
def review_packet(
    cr_ref: str = typer.Argument(
        ..., help="Change-request ref to bake: the PR number (GitHub) / MR iid (GitLab)."
    ),
    repo_root: Path = typer.Option(
        Path("."), "--repo-root",
        help="Repository whose origin remote decides the host adapter (gh/glab).",
    ),
    host: str | None = typer.Option(
        None, "--host", help="Override host auto-detection: github or gitlab."
    ),
    checks: str | None = typer.Option(
        None, "--checks",
        help="Test/coverage signals to embed verbatim in the packet's signals section.",
    ),
    max_chars: int | None = typer.Option(
        None, "--max-chars",
        help="Rendered-size cap; an oversized packet exits 3 (fallback) instead of truncating.",
        show_default="review_packet.PACKET_MAX_CHARS",
    ),
) -> None:
    """Bake the pre-baked review packet for one change request (Story 27.3-003).

    Prints the markdown packet — CR metadata, changed files, the full unified
    diff, and optional test/coverage signals — that the controller embeds into
    review prompts, so a reviewer (or FX) can produce the same artifact by
    hand. Exits 1 on a host failure and 3 when the rendered packet exceeds the
    cap: the consumer must then fall back to fetch-it-yourself review, never a
    truncated diff.
    """
    from sdlc.issue_host import IssueHostError, get_adapter, resolve_forge
    from sdlc.review_packet import PACKET_MAX_CHARS, build_review_packet

    cap = max_chars if max_chars is not None else PACKET_MAX_CHARS
    try:
        # Story 30.1-001: a declared self-hosted instance must reach the packet's
        # `glab` calls too — baking a packet against gitlab.com for a local-forge
        # repo yields a host failure, not a packet.
        resolution = resolve_forge(repo_root, host)
        adapter = get_adapter(resolution.host, instance_url=resolution.instance_url)
        packet = build_review_packet(adapter, cr_ref, checks=checks)
    except IssueHostError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1) from exc
    rendered = packet.render()
    if len(rendered) > cap:
        typer.echo(
            f"error: rendered packet is {len(rendered)} chars (cap {cap}) — "
            "fall back to fetch-it-yourself review (gh pr view/diff or glab mr view/diff)",
            err=True,
        )
        raise typer.Exit(code=3)
    typer.echo(rendered)


@app.command(help=PLANNED_SUBCOMMANDS["rollback"])
def rollback(
    run: str | None = typer.Argument(
        None, help="Run id to roll back (default: the most recent run)."
    ),
    to: str = typer.Option(
        ...,
        "--to",
        help="Checkpoint story id to roll back to (kept; later stories reset).",
    ),
    db: Path | None = typer.Option(
        None, "--db", help="Ledger DB path (default: ./.sdlc-state.db)."
    ),
) -> None:
    """Roll a run back to a prior ledger checkpoint.

    ``--to <story_id>`` names the checkpoint to return to: that story and every
    story scheduled before it are kept untouched, while every story scheduled
    *after* it is reset to a fresh unbuilt state (stage history deleted, PR and
    branch cleared, status TODO). The run is reopened so the next ``sdlc
    resume``/``sdlc build`` rebuilds only the reset stories.

    Refuses (non-zero exit) when the checkpoint does not exist or when the
    rollback would discard a story whose PR has already merged — a merged PR is
    committed work the ledger cannot unwind. Rolling back to the latest story is
    a benign no-op.
    """
    from sdlc.ledger_view import Ledger, default_db_path
    from sdlc.rollback import RollbackError, run_rollback

    db_path = db or default_db_path()
    ledger = Ledger(db_path)
    # Migrate a pre-existing (possibly stale) ledger before rollback reads/writes.
    ledger.ensure_migrated()
    try:
        result = run_rollback(ledger, run, to)
    except RollbackError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2) from exc

    if not result.reset_stories:
        typer.echo(
            f"nothing to roll back: '{to}' is already the latest checkpoint in "
            f"run {result.run_id[:8]}."
        )
        raise typer.Exit(code=0)

    typer.echo(
        f"rolled run {result.run_id[:8]} back to '{result.checkpoint}': "
        f"reset {len(result.reset_stories)} story(ies) "
        f"({', '.join(result.reset_stories)}) — "
        f"run `sdlc resume` to rebuild them."
    )
    raise typer.Exit(code=0)


@app.command(help=PLANNED_SUBCOMMANDS["reconcile"])
def reconcile(
    run: str | None = typer.Argument(
        None, help="Run id to reconcile (default: the most recent run)."
    ),
    db: Path | None = typer.Option(
        None, "--db", help="Ledger DB path (default: ./.sdlc-state.db)."
    ),
    render_docs_flag: bool | None = typer.Option(
        None,
        "--render-docs/--no-render-docs",
        help=(
            "Write the run's **Status**: Done markers into the epic files "
            "(default: yes, except on a host with an installed worker agent, "
            "where they are only listed)."
        ),
    ),
) -> None:
    """Re-check a finished/interrupted run against ``origin/main``, then re-terminal.

    The manual counterpart to the automatic close-out reconciliation (Story
    12.3-001): a recovery verb in the same spirit as ``resume``/``rollback`` — not
    new orchestration. When an overnight run aborts (e.g. a 429) before its
    already-open PRs were merged by hand the next morning, the ledger can show
    FAILED days later even though the work shipped. ``sdlc reconcile`` runs the
    same ``reconcile_run`` algorithm as close-out: it fetches ``origin``,
    reclassifies any parked story whose ``feature/<id>`` work is provably on the
    base, re-stamps the run terminal, and prints a human summary.

    Defaults to the most recent run (mirrors ``rollback``). Idempotent — a run
    with nothing to reconcile reports "nothing to reconcile" and exits 0. Offline
    / no-remote degrades to a clean skip. No ledger / no runs reports cleanly;
    only a genuinely-unknown *explicit* run id exits non-zero, and no spurious
    empty ledger is ever created.

    Story 32.1-003: this is also the on-demand trigger for the epic markdown's
    ``**Status**: Done`` markers — ``reconcile_run`` itself only ever touches
    the ledger, so after it returns this command renders every ``DONE`` story
    of the run into its epic file via ``render_docs``. A write failure there
    is reported but does not change the command's exit code (mirrors the old
    best-effort write-back's non-fatal posture).

    Story 35.5-010: on a fleet worker host (an installed LaunchAgent or systemd
    unit) the markers are only listed by default — a written marker would leave
    the worker's clone dirty and it would refuse its next job
    (``DIRTY_WORKING_TREE``). ``--render-docs`` writes them anyway, with a
    warning; ``--no-render-docs`` lists them on any host.
    """
    from sdlc.doctor import worker_registry_path
    from sdlc.ledger_view import Ledger, default_db_path
    from sdlc.queue_client import finish_fleet_run
    from sdlc.reconcile import reconcile_run, render_docs
    from sdlc.registry import Registry

    db_path = db or default_db_path()
    ledger = Ledger(db_path)
    # Migrate a pre-existing (possibly stale) ledger before reconcile reads it, so
    # an old DB never crashes with "no such column". No-op when no DB exists.
    ledger.ensure_migrated()

    # An explicit run id that does not exist is the one genuinely-unknown case
    # that exits non-zero; absence of any ledger/run reports cleanly below.
    if run is not None and ledger.run_row(run) is None:
        typer.echo(f"error: no such run '{run}' in ledger: {db_path}", err=True)
        raise typer.Exit(code=2)

    # Story 35.5-006: an SSH shell may lack the XDG_STATE_HOME the worker's agent
    # pins, so its default registry never held the run. Stamp the worker's too,
    # but only one that exists — never conjure a registry the worker does not read.
    shell_registry = Registry()
    agent_path = worker_registry_path()
    worker_registry = (
        Registry(agent_path)
        if agent_path is not None and agent_path != shell_registry.path and agent_path.is_file()
        else None
    )
    result = reconcile_run(
        ledger, run, registry=shell_registry, worker_registry=worker_registry,
        fleet_sync=finish_fleet_run,
    )

    if not result.run_id:
        typer.echo(f"no build run found in ledger: {db_path}")
        raise typer.Exit(code=0)

    if result.skipped:
        typer.echo(
            f"reconcile skipped for run {result.run_id[:8]}: could not fetch "
            "origin (offline / no remote)."
        )
        raise typer.Exit(code=0)

    worker_host = agent_path is not None
    write_docs = render_docs_flag if render_docs_flag is not None else not worker_host
    try:
        if write_docs:
            rendered = render_docs(ledger, result.run_id)
        else:
            rendered = render_docs(ledger, result.run_id, dry_run=True)
    except OSError as exc:
        rendered = {}
        typer.echo(f"epic markdown render failed (non-fatal): {exc}", err=True)
    verb = "rendered" if write_docs else "pending"
    for epic_file, story_ids in rendered.items():
        typer.echo(f"  {verb} {', '.join(story_ids)} → {epic_file}")
    if rendered and not write_docs:
        typer.echo(
            "  **Status**: Done markers not written to this checkout — land them "
            "through a PR (`sdlc reconcile --render-docs` in a clone that is not "
            "a fleet worker, then commit)."
        )
    elif rendered and worker_host:
        typer.echo(
            "warning: this host runs a fleet worker, which refuses jobs "
            "(DIRTY_WORKING_TREE) until these markers are committed.",
            err=True,
        )
    if result.fleet_warning:
        typer.echo(result.fleet_warning, err=True)

    if not result.changed:
        typer.echo(f"nothing to reconcile: run {result.run_id[:8]} unchanged.")
        raise typer.Exit(code=0)

    for item in result.reclassified:
        sha = item.get("sha") or ""
        typer.echo(
            f"  {item['story_id']}: {item['from_status']} → DONE "
            f"via {item['signal']}" + (f" ({sha[:8]})" if sha else "")
        )
    typer.echo(
        f"reconciled {len(result.reclassified)} story(ies) to DONE; "
        f"run {result.run_id[:8]} {result.run_status_before} → "
        f"{result.run_status_after}."
    )
    raise typer.Exit(code=0)


# How many residual (non-updated) rows `usage-reconcile` names individually. A
# repo whose transcripts were pruned by `sdlc clean` can carry hundreds of
# unverifiable rows; dumping them all would bury the summary. `--json` always
# carries the complete list.
_USAGE_RESIDUAL_LIST_CAP = 20


@app.command(name="usage-reconcile", help=PLANNED_SUBCOMMANDS["usage-reconcile"])
def usage_reconcile(
    run: str | None = typer.Argument(
        None, help="Run id to reconcile (default: the most recent run)."
    ),
    db: Path | None = typer.Option(
        None, "--db", help="Ledger DB path (default: ./.sdlc-state.db)."
    ),
    all_runs: bool = typer.Option(
        False, "--all", help="Sweep every run in the ledger, not just the latest."
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Report what would change without writing to the ledger."
    ),
    as_json: bool = typer.Option(
        False, "--json", help="Emit the reconciliation report as a JSON object."
    ),
) -> None:
    """Backfill per-stage token/cost usage from the session logs (Story 28.1-001).

    The ledger is the cost record the estimator trains on, but it under-reported:
    a stage whose usage was never written (or was overwritten by a cheap recovery
    attempt) leaves the meter wrong forever. This pass re-derives each stage
    attempt's usage from its own transcript under ``.sdlc-state.db.logs/<run>/``
    and writes the log-derived figures onto the correct attempt row.

    The transcript's terminal ``{"type":"result"}`` line is the only authoritative
    cost record — per-turn stream-json events carry tokens but no dollars. A
    crashed or interrupted session therefore recovers **tokens only**, flagged
    ``log-recovered`` with cost left unavailable rather than fabricated.

    Idempotent: every write assigns the log's absolute totals (never accumulates),
    so re-running changes nothing. Stages still ``IN_PROGRESS`` are skipped, and a
    row whose transcript was pruned is reported *unverifiable* and left untouched
    — never counted as agreement. ``sdlc doctor`` reports the resulting agreement
    rate on every health check.
    """
    from sdlc.ledger_view import Ledger, default_db_path
    from sdlc.usage_reconcile import reconcile_usage

    db_path = db or default_db_path()
    ledger = Ledger(db_path)
    # Migrate a pre-existing ledger before the pass reads/writes `usage_source`.
    # No-op when no DB exists, so a never-built repo keeps a clean absence.
    ledger.ensure_migrated()

    if run is not None and ledger.run_row(run) is None:
        typer.echo(f"error: no such run '{run}' in ledger: {db_path}", err=True)
        raise typer.Exit(code=2)

    result = reconcile_usage(ledger, run, all_runs=all_runs, apply=not dry_run)

    if as_json:
        typer.echo(json.dumps(result.to_dict(), default=str))
        raise typer.Exit(code=0)

    if not result.run_ids:
        typer.echo(f"no build run found in ledger: {db_path}")
        raise typer.Exit(code=0)

    for audit in result.updated:
        cost = "cost unavailable (crashed session)"
        if audit.log_cost_usd is not None:
            cost = f"${audit.log_cost_usd:.2f}"
        typer.echo(
            f"  {audit.label}: backfilled {audit.log_tokens:,} tokens, {cost} "
            f"[{audit.reason}]"
        )
    pending = [a for a in result.residual if not a.updated]
    for audit in pending[:_USAGE_RESIDUAL_LIST_CAP]:
        typer.echo(f"  {audit.label}: {audit.reason}")
    if len(pending) > _USAGE_RESIDUAL_LIST_CAP:
        typer.echo(
            f"  … +{len(pending) - _USAGE_RESIDUAL_LIST_CAP} more residual row(s) "
            "(use --json for the full list)"
        )

    if dry_run:
        # Nothing was written, so "updated" is always empty — report the residual
        # disagreements the pass *would* act on instead of a misleading zero.
        summary = (
            f"usage-reconcile (dry-run): {len(result.residual)} "
            "residual disagreement(s)"
        )
    else:
        summary = f"usage-reconcile: {len(result.updated)} row(s) updated"
    if result.agreement_rate is not None:
        summary += (
            f"; agreement {result.matched}/{result.verifiable} "
            f"({result.agreement_rate:.0%})"
        )
    if result.unverifiable:
        summary += f"; {result.unverifiable} unverifiable (no readable session log)"
    if result.skipped_in_progress:
        summary += f"; {result.skipped_in_progress} in-progress row(s) skipped"
    typer.echo(summary + ".")
    raise typer.Exit(code=0)


@app.command(name="model-backfill", help=PLANNED_SUBCOMMANDS["model-backfill"])
def model_backfill(
    run: str | None = typer.Argument(
        None, help="Run id to backfill (default: the most recent run)."
    ),
    db: Path | None = typer.Option(
        None, "--db", help="Ledger DB path (default: ./.sdlc-state.db)."
    ),
    all_runs: bool = typer.Option(
        False, "--all", help="Sweep every run in the ledger, not just the latest."
    ),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Report what would change without writing to the ledger."
    ),
    as_json: bool = typer.Option(
        False, "--json", help="Emit the backfill report as a JSON object."
    ),
) -> None:
    """Backfill the ledger's per-stage `model` from the session logs (Story 28.1-002).

    ``stages.model`` is what makes cost-by-model a fact in the ledger rather than
    something re-derived by parsing logs — but every attempt recorded before the
    verified per-attempt recording landed reads NULL. This pass re-reads each
    attempt's own transcript under ``.sdlc-state.db.logs/<run>/`` and writes the
    model the session actually ran on onto that exact row.

    The transcript's terminal ``{"type":"result"}`` envelope carries a
    ``modelUsage`` map — the authoritative record of every model the session
    touched; the one that carried the session (by cost, then output tokens) is
    what lands. A session that crashed before that envelope falls back to the
    model its assistant turns name.

    **Never coerced.** A row whose transcript was pruned, or which only ever held
    plain-text output, stays NULL and is *counted* as unrecoverable, so the
    column's true coverage is known instead of papered over with a placeholder. A
    row that already attributes a model is never overwritten.

    Idempotent: a second run finds every backfilled row already recorded and
    writes nothing. ``sdlc doctor`` reports the resulting coverage on every
    health check and fails on a fresh-run regression to NULL.
    """
    from sdlc.ledger_view import Ledger, default_db_path
    from sdlc.model_backfill import backfill_models

    db_path = db or default_db_path()
    ledger = Ledger(db_path)
    # Migrate a pre-existing ledger before the pass reads/writes `model`. No-op
    # when no DB exists, so a never-built repo keeps a clean absence.
    ledger.ensure_migrated()

    if run is not None and ledger.run_row(run) is None:
        typer.echo(f"error: no such run '{run}' in ledger: {db_path}", err=True)
        raise typer.Exit(code=2)

    result = backfill_models(ledger, run, all_runs=all_runs, apply=not dry_run)

    if as_json:
        typer.echo(json.dumps(result.to_dict(), default=str))
        raise typer.Exit(code=0)

    if not result.run_ids:
        typer.echo(f"no build run found in ledger: {db_path}")
        raise typer.Exit(code=0)

    for audit in result.updated:
        typer.echo(f"  {audit.label}: model={audit.log_model} [{audit.reason}]")
    pending = [a for a in result.residual if not a.updated]
    for audit in pending[:_USAGE_RESIDUAL_LIST_CAP]:
        typer.echo(f"  {audit.label}: {audit.reason}")
    if len(pending) > _USAGE_RESIDUAL_LIST_CAP:
        typer.echo(
            f"  … +{len(pending) - _USAGE_RESIDUAL_LIST_CAP} more row(s) without a "
            "model (use --json for the full list)"
        )

    if dry_run:
        # Nothing was written, so "updated" is always empty — report the rows
        # still missing a model instead of a misleading zero. That count spans
        # both residual reasons, so it is the size of the gap, not a promise of
        # what a real pass would attribute (the unrecoverable share never will).
        summary = (
            f"model-backfill (dry-run): {len(result.residual)} row(s) without a model"
        )
    else:
        summary = f"model-backfill: {len(result.updated)} row(s) updated"
    if result.coverage is not None:
        summary += (
            f"; coverage {result.populated}/{result.dispatched} "
            f"({result.coverage:.0%})"
        )
    if result.unrecoverable:
        summary += f"; {result.unrecoverable} unrecoverable (no model in the session log)"
    typer.echo(summary + ".")
    raise typer.Exit(code=0)


@app.command(name="predict-quality", help=PLANNED_SUBCOMMANDS["predict-quality"])
def predict_quality(
    run: str | None = typer.Argument(
        None, help="Run id to score (default: every run in the ledger)."
    ),
    db: Path | None = typer.Option(
        None, "--db", help="Ledger DB path (default: ./.sdlc-state.db)."
    ),
    as_json: bool = typer.Option(
        False, "--json", help="Emit the quality report as a JSON object."
    ),
) -> None:
    """Score recorded story predictions against their actuals (Story 28.2-002).

    Reports the **median absolute error** of predicted vs actual tokens and a
    **calibration summary** for the predicted rework probability — each with its
    own sample size, so prediction quality is measured rather than asserted. A
    ledger with nothing reconciled reports "no sample", never a vacuous zero
    error, and the share of low-confidence predictions is always printed
    alongside: a small error over three low-confidence guesses is not a
    calibrated model.
    """
    from sdlc.ledger_view import Ledger, default_db_path
    from sdlc.predictor import prediction_quality

    db_path = db or default_db_path()
    ledger = Ledger(db_path)
    ledger.ensure_migrated()

    if run is not None and ledger.run_row(run) is None:
        typer.echo(f"error: no such run '{run}' in ledger: {db_path}", err=True)
        raise typer.Exit(code=2)

    records = ledger.story_prediction_rows(run)
    report = prediction_quality(records)

    if as_json:
        typer.echo(json.dumps(report.to_dict(), default=str))
        raise typer.Exit(code=0)

    if not records:
        typer.echo(
            f"predict-quality: no recorded predictions in ledger: {db_path} "
            "(run `sdlc build --predict` to start recording)."
        )
        raise typer.Exit(code=0)

    if report.token_median_abs_error is None:
        typer.echo("tokens: no reconciled prediction yet (n=0)")
    else:
        pct = (
            f", {report.token_median_abs_pct_error:.0f}%"
            if report.token_median_abs_pct_error is not None
            else ""
        )
        typer.echo(
            f"tokens: median absolute error {report.token_median_abs_error:,.0f}"
            f"{pct} (n={report.token_sample})"
        )

    if not report.rework_bins:
        typer.echo("rework: no reconciled prediction yet (n=0)")
    else:
        typer.echo(f"rework calibration (n={report.rework_sample}):")
        for bucket in report.rework_bins:
            typer.echo(
                f"  p {bucket.lower:.2f}–{bucket.upper:.2f}: "
                f"predicted {bucket.predicted_mean:.0%} vs observed "
                f"{bucket.observed_rate:.0%} (n={bucket.sample})"
            )
        if report.rework_brier is not None:
            typer.echo(f"  brier score {report.rework_brier:.3f}")

    if report.low_confidence_share is not None:
        typer.echo(
            f"low-confidence share: {report.low_confidence_share:.0%} "
            f"of {len(records)} recorded prediction(s)"
        )
    if report.versions:
        typer.echo(f"predictor version(s) in sample: {', '.join(report.versions)}")
    raise typer.Exit(code=0)


@app.command(name="postmortem", help=PLANNED_SUBCOMMANDS["postmortem"])
def postmortem(
    run: str = typer.Argument(..., help="Id of a completed run to mine."),
    db: Path | None = typer.Option(
        None, "--db", help="Ledger DB path (default: ./.sdlc-state.db)."
    ),
    repo: Path | None = typer.Option(
        None, "--repo", help="Git checkout holding the run's branches (default: the ledger's directory)."
    ),
    store: Path | None = typer.Option(
        None,
        "--store",
        help="Learnings store dir (default: $SDLC_LEARNINGS_DIR, else $XDG_STATE_HOME/sdlc/learnings).",
    ),
    no_store: bool = typer.Option(
        False, "--no-store", help="Print the candidates without writing the store."
    ),
    as_json: bool = typer.Option(False, "--json", help="Emit the full report as JSON."),
) -> None:
    """Extract confidence-scored candidate learnings from one run (Story 16.1-001, spike).

    Read-only: the ledger is opened ``mode=ro`` and never migrated, git is only
    queried, and a run that has not completed is refused (exit 2). Each candidate
    is printed with the evidence it came from; the full report is written to
    ``<store>/<repo>/<run>.json``, outside any working tree.
    """
    from sdlc.ledger_view import default_db_path
    from sdlc.postmortem import (
        PostmortemError,
        default_store_dir,
        run_postmortem,
        write_report,
    )

    db_path = db or default_db_path()
    try:
        report = run_postmortem(db_path, run, repo=repo)
    except PostmortemError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2) from exc

    if not no_store:
        report["stored_at"] = str(write_report(report, store or default_store_dir()))

    if as_json:
        typer.echo(json.dumps(report, default=str))
        raise typer.Exit(code=0)

    inputs = report["inputs"]
    typer.echo(
        f"postmortem {report['run_id']} ({report['scope']}, {report['run_status']}): "
        f"{inputs['stories']} stories, {inputs['failed_stages']} failed stage(s), "
        f"{inputs['events']} events, {inputs['stalls']} stall(s), {inputs['commits']} "
        f"commit(s) from {inputs['stories_with_git_history']} branch(es)"
    )
    learnings = report["learnings"]
    if not learnings:
        typer.echo("no recurring pattern found")
    shown = 5
    for ln in learnings:
        typer.echo(
            f"\n[{ln['confidence']:.2f}] {ln['id']}\n  {ln['description']}\n"
            f"  frequency {ln['frequency']:.2f} × consistency {ln['consistency']:.2f}; "
            f"stories: {', '.join(ln['stories']) or '-'}\n  evidence:"
        )
        for ev in ln["evidence"][:shown]:
            typer.echo("    - " + ", ".join(f"{k}={v}" for k, v in ev.items() if v is not None))
        if len(ln["evidence"]) > shown:
            typer.echo(f"    … and {len(ln['evidence']) - shown} more (see the stored report)")
    if "stored_at" in report:
        typer.echo(f"\nstored: {report['stored_at']}")
    raise typer.Exit(code=0)


@app.command(name="promote-learning", help=PLANNED_SUBCOMMANDS["promote-learning"])
def promote_learning_cmd(
    run: str = typer.Argument(..., help="Id of the run whose stored post-mortem holds the learning."),
    learning_id: str = typer.Argument(..., help="Learning id, as `sdlc postmortem` printed it."),
    kind: str = typer.Option("skill", "--kind", help="Draft kind: skill (a SKILL.md) or doc (a note)."),
    name: str | None = typer.Option(
        None, "--name", help="Draft name (default: derived from the learning id)."
    ),
    min_confidence: float | None = typer.Option(
        None, "--min-confidence", help="Confidence gate (default: 0.5)."
    ),
    store: Path | None = typer.Option(
        None,
        "--store",
        help="Learnings store dir (default: $SDLC_LEARNINGS_DIR, else $XDG_STATE_HOME/sdlc/learnings).",
    ),
    repo_name: str | None = typer.Option(
        None, "--repo-name", help="Repo key in the store (default: the current directory's name)."
    ),
    force: bool = typer.Option(False, "--force", help="Overwrite an existing draft."),
    as_json: bool = typer.Option(False, "--json", help="Emit the result as JSON."),
) -> None:
    """Write a draft skill or doc for one learning (Story 16.1-002).

    A deliberate operator action: nothing calls it automatically. A learning
    below the confidence gate is refused with the reason (exit 2). The draft is
    written to ``<store>/<repo>/drafts/``, outside every working tree, so it is
    never installed; approving it means handing it to ``/create-skill`` (or
    moving it onto a branch) and opening a merge request.
    """
    from sdlc.postmortem import PostmortemError, default_store_dir
    from sdlc.promote import (
        PROMOTION_THRESHOLD,
        PromotionRefusedError,
        load_learning,
        promote_learning,
    )

    store_dir = store or default_store_dir()
    repo_key = repo_name or Path.cwd().name
    threshold = PROMOTION_THRESHOLD if min_confidence is None else min_confidence
    try:
        _, learning = load_learning(store_dir, repo_key, run, learning_id)
        path = promote_learning(
            store_dir, repo_key, run, learning_id,
            kind=kind, threshold=threshold, name=name, force=force,
        )
    except PromotionRefusedError as exc:
        typer.echo(f"refused: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    except (PostmortemError, ValueError) as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2) from exc

    if as_json:
        typer.echo(json.dumps({
            "learning_id": learning_id,
            "kind": kind,
            "confidence": learning.get("confidence"),
            "threshold": threshold,
            "draft": str(path),
        }))
        raise typer.Exit(code=0)

    typer.echo(f"draft {kind} for {learning_id} (confidence {float(learning.get('confidence') or 0):.2f}): {path}")
    typer.echo("It is not installed. To approve it, review and edit the draft, then:")
    if kind == "skill":
        typer.echo(f"  /create-skill {path}")
        typer.echo("and open a merge request for the generated skill, so review and CI gate it.")
    else:
        typer.echo("  move it into docs/ on a branch and open a merge request, so review and CI gate it.")
    raise typer.Exit(code=0)

# --- `sdlc routing` command group (Story 34.5-002) --------------------------
routing_app = typer.Typer(
    name="routing",
    help="Model-routing tooling (escalation-threshold calibration).",
    no_args_is_help=True,
    add_completion=False,
)
app.add_typer(routing_app, name="routing")


@routing_app.command(name="calibrate")
def routing_calibrate(
    ledger: list[Path] = typer.Option(
        [], "--ledger",
        help="A ledger (.sdlc-state.db) to merge, repeatable — e.g. a copy of each "
        "host's. Stories are deduplicated by run id + story id.",
    ),
    write: bool = typer.Option(
        False, "--write",
        help="Write the two bars into the routing file with a dated comment.",
    ),
    file: Path = typer.Option(
        Path(".sdlc-model-routing.yaml"), "--file",
        help="Routing file --write updates (default: ./.sdlc-model-routing.yaml).",
    ),
) -> None:
    """Propose `predicted_tokens_threshold` / `rework_threshold` from real history.

    Merges the reconciled stories (DONE, usage measured) of every `--ledger`,
    scoped to this repo's origin, and prints the sample size, the p75 of actual
    story-total tokens, the observed rework rate and the YAML to adopt. Below the
    predictor's `MIN_GLOBAL_SAMPLE` it reports "no sample", exits 1 and `--write`
    leaves the file untouched.
    """
    from datetime import UTC, datetime

    from sdlc.calibrate import calibrate, load_sample, write_thresholds
    from sdlc.queue_client import _repo_origin

    if not ledger:
        typer.echo("error: pass at least one --ledger PATH", err=True)
        raise typer.Exit(code=2)
    missing = [str(p) for p in ledger if not p.is_file()]
    if missing:
        typer.echo(f"error: no such ledger: {', '.join(missing)}", err=True)
        raise typer.Exit(code=2)

    sample = load_sample(ledger, origin=_repo_origin(str(Path.cwd())))
    result = calibrate(sample)
    if result is None:
        from sdlc.predictor import MIN_GLOBAL_SAMPLE

        typer.echo(
            f"no sample: {len(sample.rows)} reconciled stories across "
            f"{sample.ledgers} ledger(s), need at least {MIN_GLOBAL_SAMPLE}; "
            "nothing written."
        )
        raise typer.Exit(code=1)

    typer.echo(
        f"sample: {result.sample_size} reconciled stories from {sample.ledgers} "
        f"ledger(s) ({sample.duplicates} duplicate(s), "
        f"{sample.out_of_scope} from other origins dropped)"
    )
    typer.echo(f"p75 actual story tokens: {result.p75_tokens:,}")
    typer.echo(f"rework rate: {result.rework_rate:.0%}")
    typer.echo("proposed:")
    typer.echo(result.proposed_yaml().rstrip("\n"))
    if write:
        try:
            write_thresholds(file, result, ledgers=ledger, today=datetime.now(UTC).date())
        except ValueError as exc:
            typer.echo(f"error: {exc}", err=True)
            raise typer.Exit(code=2) from exc
        typer.echo(f"wrote {file}")
    raise typer.Exit(code=0)


@app.command(help=PLANNED_SUBCOMMANDS["clean"])
def clean(
    force: bool = typer.Option(
        False,
        "--force",
        "--yes",
        help="Actually remove the candidates. Without it, clean is dry-run only.",
    ),
    db: Path | None = typer.Option(
        None, "--db", help="Ledger DB path (default: ./.sdlc-state.db)."
    ),
    as_json: bool = typer.Option(
        False, "--json", help="Emit the plan as JSON instead of a human summary."
    ),
) -> None:
    """Safely garbage-collect build leftovers — dry-run by default.

    Reclaims three classes of cruft a finished/crashed build leaves behind:
    orphaned ``agent-*`` git worktrees, squash-merged ``feature/<id>`` branches,
    and stale ``.sdlc-state.db.logs/`` transcript dirs. It is **dry-run by
    default** — it reports what it *would* remove and removes nothing until
    ``--force``/``--yes`` is passed.

    Leftover **stash** entries are reported too (issue #590) but are never
    candidates: a crashed run could strand the user's uncommitted work in a
    stash that ``git status`` does not show, and dropping it would destroy the
    only copy. Each is listed with its exact ``git stash apply`` recovery
    command; removing it stays a deliberate manual act.

    Safe to run beside a live build: every candidate is cross-checked against the
    host run registry + a live-pid probe, so a worktree or branch an
    ``IN_PROGRESS`` run owns (here or in another session/clone) is never touched.
    "Merged" is decided by the ledger (``status=DONE``) and the PR's merge state —
    not ``git branch --merged``, which misreports squash-merges. Removals are
    recoverable where git allows (a deleted branch's tip stays reachable via
    reflog) and the command never pushes to or fetches from the remote. Exits 0.
    """
    from sdlc.clean import run_clean
    from sdlc.ledger_view import default_db_path

    db_path = db or default_db_path()
    plan = run_clean(db_path=db_path, force=force)

    if as_json:
        typer.echo(json.dumps(plan.to_dict(), default=str))
        raise typer.Exit(code=0)

    verb = "removed" if force else "would remove"

    # Issue #590: leftover stashes are reported *before* the early "nothing to do"
    # return and are never candidates — dropping one would destroy the very
    # un-backed-up work this exists to surface. Printing them unconditionally is
    # the point: a stash a crashed run left behind is invisible to `git status`.
    for item in plan.stashes:
        typer.echo(f"  ! leftover: {item.name} — {item.reason}")

    if not plan.candidates:
        typer.echo("clean: nothing to do — workspace already tidy.")
        raise typer.Exit(code=0)

    for kind, label in (("worktree", "worktrees"), ("branch", "branches"), ("logs", "logs")):
        items = plan.by_kind(kind)
        if not items:
            continue
        typer.echo(f"{label} ({len(items)}):")
        for item in items:
            mark = "✓" if item.removed else ("·" if not force else "✗")
            target = item.path or item.name
            typer.echo(f"  {mark} {verb}: {target} — {item.reason}")

    if force:
        typer.echo(f"clean: removed {plan.removed_count}/{plan.total} candidate(s).")
        for err in plan.errors:
            typer.echo(f"  warning: {err}", err=True)
    else:
        typer.echo(
            f"clean: {plan.total} candidate(s) — dry-run, nothing removed. "
            "Re-run with --force to act."
        )
    raise typer.Exit(code=0)


@app.command(help=PLANNED_SUBCOMMANDS["sast"])
def sast(
    report_file: Path | None = typer.Argument(
        None,
        help="semgrep --json report. Reads stdin when omitted.",
    ),
    config_file: Path = typer.Option(
        Path(".sast-config.yaml"),
        "--config",
        help="Per-repo SAST overrides (suppressions, extra rulesets).",
    ),
) -> None:
    """Classify a semgrep report into a SAST gate verdict.

    Reads a semgrep ``--json`` report (from a file or stdin), applies any
    per-repo suppressions from ``.sast-config.yaml``, and prints the verdict as
    ``SAST_STATUS: CLEAN | WARN | BLOCK`` followed by one line per gating
    finding. Exits 0 for CLEAN/WARN and 1 for BLOCK so a shell gate can branch
    on the exit code.
    """
    from sdlc.security_scan import (
        SastConfigError,
        SastReportError,
        classify_report,
        load_sast_config,
    )

    report = (
        report_file.read_text(encoding="utf-8") if report_file else sys.stdin.read()
    )

    try:
        config = load_sast_config(config_file)
        result = classify_report(report, config=config)
    except (SastReportError, SastConfigError) as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2) from exc

    typer.echo(f"SAST_STATUS: {result.status}")
    for finding in result.findings:
        typer.echo(f"  [{finding.severity}] {finding.location()} {finding.check_id}")
    for finding in result.suppressed:
        typer.echo(f"  [suppressed] {finding.location()} {finding.check_id}")

    raise typer.Exit(code=1 if result.status == "BLOCK" else 0)


@app.command(help=PLANNED_SUBCOMMANDS["depscan"])
def depscan(
    report_file: Path | None = typer.Argument(
        None,
        help="osv-scanner --format=json report. Reads stdin when omitted.",
    ),
    suppressions_file: Path = typer.Option(
        Path(".dep-scan-suppressions.yaml"),
        "--suppressions",
        help="Per-repo OSV-ID suppressions (each needs a reason and an expiry).",
    ),
) -> None:
    """Classify an osv-scanner report into a dependency-scan gate verdict.

    Reads an osv-scanner ``--format=json`` report (from a file or stdin),
    applies any per-repo suppressions from ``.dep-scan-suppressions.yaml``, and
    prints the verdict as ``DEP_SCAN_STATUS: CLEAN | WARN | BLOCK`` followed by
    one line per gating finding. Exits 0 for CLEAN/WARN and 1 for BLOCK so a
    shell gate can branch on the exit code. A malformed report or an expired
    suppression exits 2.
    """
    from sdlc.dependency_scan import (
        DepScanConfigError,
        DepScanReportError,
        classify_osv_report,
        load_dep_scan_suppressions,
    )

    report = (
        report_file.read_text(encoding="utf-8") if report_file else sys.stdin.read()
    )

    try:
        suppressions = load_dep_scan_suppressions(suppressions_file)
        result = classify_osv_report(report, suppressions=suppressions)
    except (DepScanReportError, DepScanConfigError) as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2) from exc

    typer.echo(f"DEP_SCAN_STATUS: {result.status}")
    for finding in result.findings:
        typer.echo(
            f"  [{finding.severity}] {finding.coordinate()} "
            f"({finding.ecosystem}) {finding.osv_id}"
        )
    for finding in result.suppressed:
        typer.echo(f"  [suppressed] {finding.coordinate()} {finding.osv_id}")

    raise typer.Exit(code=1 if result.status == "BLOCK" else 0)


@app.command(help=PLANNED_SUBCOMMANDS["supplychain"])
def supplychain(
    root: Path = typer.Argument(
        Path("."),
        help="Repo root to scan (hooks/, skills/, plugins/*/skills/, mcp, settings.json).",
    ),
    allowlist_file: Path = typer.Option(
        Path(".supply-chain-allowlist.yaml"),
        "--allowlist",
        help="Per-finding allowlist (each entry needs path, pattern, and reason).",
    ),
) -> None:
    """Scan installed hooks/skills/MCP/settings for dangerous patterns.

    Treats those config artifacts as supply-chain inputs and flags egress tools,
    MCP auto-trust, ANTHROPIC_BASE_URL overrides, encoded payloads, and hidden
    Unicode. Prints ``SUPPLY_CHAIN_STATUS: CLEAN | WARN | BLOCK`` followed by one
    line per gating finding (file, line, pattern). Exits 0 for CLEAN/WARN and 1
    for BLOCK so a CI gate can branch on the exit code. A malformed allowlist
    exits 2.
    """
    from sdlc.supply_chain_scan import (
        SupplyChainConfigError,
        load_allowlist,
        scan_repo,
    )

    try:
        allowlist = load_allowlist(allowlist_file)
        result = scan_repo(root, allowlist=allowlist)
    except SupplyChainConfigError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2) from exc

    typer.echo(f"SUPPLY_CHAIN_STATUS: {result.status}")
    for finding in result.findings:
        # The sha256 is printed so an operator can copy path/line/pattern/sha256
        # straight into a .supply-chain-allowlist.yaml entry.
        typer.echo(
            f"  [{finding.band}] {finding.location()} {finding.pattern_id}"
            f" sha256:{finding.digest} — {finding.description}"
        )
    for finding in result.suppressed:
        typer.echo(
            f"  [suppressed] {finding.location()} {finding.pattern_id}"
            f" sha256:{finding.digest}"
        )

    raise typer.Exit(code=1 if result.status == "BLOCK" else 0)


@app.command(help=PLANNED_SUBCOMMANDS["typecheck"])
def typecheck(
    report_file: Path | None = typer.Argument(
        None,
        help="mypy text output. Reads stdin when omitted.",
    ),
    baseline_file: Path = typer.Option(
        Path(".mypy-baseline.json"),
        "--baseline",
        help="Committed snapshot of the accepted type-violation backlog.",
    ),
    update: bool = typer.Option(
        False,
        "--update",
        help="Rewrite the baseline from this report instead of gating on it.",
    ),
) -> None:
    """Gate a mypy run against the committed baseline.

    Reads mypy's text output (from a file or stdin) and compares it to the
    accepted backlog in ``.mypy-baseline.json``. Prints the verdict as
    ``TYPE_CHECK_STATUS: CLEAN | WARN | BLOCK`` followed by one line per new
    violation. Exits 0 for CLEAN/WARN and 1 for BLOCK so a shell gate can
    branch on the exit code; a malformed baseline exits 2.

    ``--update`` regenerates the baseline — use it to prune entries after
    draining backlog, never to wave through a fresh violation.
    """
    from sdlc.type_check import (
        TypeCheckBaselineError,
        build_baseline,
        compare_to_baseline,
        load_baseline,
        parse_mypy_output,
        render_baseline,
    )

    report = (
        report_file.read_text(encoding="utf-8") if report_file else sys.stdin.read()
    )
    diagnostics = parse_mypy_output(report)

    if update:
        baseline = build_baseline(diagnostics)
        baseline_file.write_text(render_baseline(baseline), encoding="utf-8")
        typer.echo(f"TYPE_CHECK_STATUS: UPDATED ({baseline.total} violations)")
        typer.echo(f"  wrote {baseline_file}")
        raise typer.Exit(code=0)

    try:
        baseline = load_baseline(baseline_file)
    except TypeCheckBaselineError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2) from exc

    result = compare_to_baseline(diagnostics, baseline)

    typer.echo(
        f"TYPE_CHECK_STATUS: {result.status} "
        f"({result.total} violations, baseline {result.baseline_total})"
    )
    for diagnostic in result.new_violations:
        typer.echo(
            f"  [new] {diagnostic.location()}: {diagnostic.message}"
            f"  [{diagnostic.code}]"
        )
    if result.fixed:
        typer.echo(
            f"  [fixed] {result.fixed_total} baselined violation(s) no longer "
            "reported — regenerate with --update to tighten the ratchet:"
        )
        for signature, count in sorted(result.fixed.items()):
            typer.echo(f"    -{count} {signature}")

    raise typer.Exit(code=1 if result.status == "BLOCK" else 0)


@app.command(name="sync-check", help=PLANNED_SUBCOMMANDS["sync-check"])
def sync_check(
    source_dir: Path = typer.Argument(
        ...,
        help="Source-of-truth shared-skills directory (this repo). With "
        "--neutral, the directory holding the committed generated bodies.",
    ),
    consumer_dir: Path = typer.Argument(
        None,
        help="Consumer submodule checkout (e.g. the nix-install Codex mirror). "
        "Optional when only a --neutral parity check is wanted.",
        show_default=False,
    ),
    neutral_dir: Path = typer.Option(
        None,
        "--neutral",
        help="Harness-neutral skill sources dir. When set, also verify that "
        "SOURCE_DIR's committed bodies match what these sources generate "
        "(Story 20.4-003).",
        show_default=False,
    ),
    skill_base: Path = typer.Option(
        None,
        "--skill-base",
        help="Plugin skills base dir (e.g. plugins/autonomous-sdlc/skills). When "
        "set with --neutral, also verify that every committed pipeline "
        "<name>/SKILL.md matches what its neutral source generates (Story "
        "20.7-002).",
        show_default=False,
    ),
    harness: str = typer.Option(
        "claude",
        "--harness",
        help="Harness whose generated body to compare against the neutral "
        "source (default: claude).",
    ),
    pipeline_only: bool = typer.Option(
        False,
        "--pipeline-only",
        help="Run only the --skill-base pipeline gate, skipping the body-mirror "
        "gate on SOURCE_DIR. Use for the Codex mirror, whose shared-skill "
        "bodies are Claude-rendered (issue #529).",
    ),
    fix: bool = typer.Option(
        False,
        "--fix",
        help="Regenerate SOURCE_DIR's bodies (and --skill-base SKILL.md files) "
        "from the neutral sources instead of reporting drift (requires "
        "--neutral).",
    ),
) -> None:
    """Verify shared-skill parity — between repos, and against neutral sources.

    Two complementary checks, either or both run in one invocation:

    * Consumer mirror (``sync-check SOURCE CONSUMER``): a consumer's
      shared-skills submodule mirrors the source of truth byte-for-byte. Run
      after ``git submodule update --remote``.
    * Generated parity (``sync-check SOURCE --neutral NEUTRAL``): every committed
      generated body under SOURCE matches what its harness-neutral source
      regenerates, so Claude and Codex skill files cannot silently diverge.
      ``--fix`` rewrites the bodies from the sources instead of reporting drift.
    * Pipeline parity (``--skill-base BASE`` with ``--neutral``): every committed
      pipeline ``<name>/SKILL.md`` under BASE matches what its neutral source
      generates (Story 20.7-002). Folds into the same exit code and ``--fix``.

    Exits 0 when everything is in sync, 1 on drift, and 2 when a directory is
    missing or a neutral source is malformed.
    """
    from sdlc.skill_format import SkillFormatError
    from sdlc.sync import (
        GeneratedState,
        SkillState,
        generated_parity_report,
        parity_report,
        pipeline_parity_report,
        write_generated_skills,
        write_pipeline_skills,
    )

    if skill_base is not None and neutral_dir is None:
        typer.echo("error: --skill-base requires --neutral.", err=True)
        raise typer.Exit(code=2)

    if neutral_dir is None and consumer_dir is None:
        typer.echo(
            "error: provide a CONSUMER_DIR and/or --neutral NEUTRAL_DIR.", err=True
        )
        raise typer.Exit(code=2)

    if fix and neutral_dir is None:
        typer.echo("error: --fix requires --neutral.", err=True)
        raise typer.Exit(code=2)

    if pipeline_only and skill_base is None:
        typer.echo("error: --pipeline-only requires --skill-base.", err=True)
        raise typer.Exit(code=2)

    exit_code = 0

    if neutral_dir is not None and not pipeline_only:
        try:
            if fix:
                written = write_generated_skills(
                    neutral_dir, source_dir, harness=harness
                )
                typer.echo(
                    f"regenerated {len(written)} {harness} skill(s) "
                    f"from {neutral_dir}."
                )
            else:
                report = generated_parity_report(
                    neutral_dir, source_dir, harness=harness
                )
                if report.in_sync:
                    typer.echo(
                        f"generated {harness} skills in sync "
                        f"({len(report.skills)} skills)."
                    )
                else:
                    for skill in report.skills:
                        if skill.state is not GeneratedState.IN_SYNC:
                            typer.echo(f"{skill.name}: {skill.state.value}")
                            if skill.diff:
                                typer.echo(skill.diff)
                    typer.echo(
                        "generated skills drifted — regenerate with "
                        f"`sdlc sync-check {source_dir} --neutral {neutral_dir} "
                        f"--harness {harness} --fix`."
                    )
                    exit_code = 1
        except (FileNotFoundError, SkillFormatError) as exc:
            typer.echo(f"error: {exc}", err=True)
            raise typer.Exit(code=2) from exc

    if skill_base is not None:
        try:
            if fix:
                written = write_pipeline_skills(
                    neutral_dir, skill_base, harness=harness
                )
                typer.echo(
                    f"regenerated {len(written)} {harness} pipeline skill(s) "
                    f"into {skill_base}."
                )
            else:
                report = pipeline_parity_report(
                    neutral_dir, skill_base, harness=harness
                )
                if report.in_sync:
                    typer.echo(
                        f"generated {harness} pipeline skills in sync "
                        f"({len(report.skills)} skills)."
                    )
                else:
                    for skill in report.skills:
                        if skill.state is not GeneratedState.IN_SYNC:
                            typer.echo(f"{skill.name}: {skill.state.value}")
                            if skill.diff:
                                typer.echo(skill.diff)
                    typer.echo(
                        "pipeline skills drifted — regenerate with "
                        f"`sdlc sync-check {source_dir} --neutral {neutral_dir} "
                        f"--skill-base {skill_base} --harness {harness} --fix` "
                        "(or `scripts/generate-skills.sh generate`)."
                    )
                    exit_code = 1
        except (FileNotFoundError, SkillFormatError) as exc:
            typer.echo(f"error: {exc}", err=True)
            raise typer.Exit(code=2) from exc

    if consumer_dir is not None:
        try:
            report = parity_report(source_dir, consumer_dir)
        except FileNotFoundError as exc:
            typer.echo(f"error: {exc}", err=True)
            raise typer.Exit(code=2) from exc

        if report.in_sync:
            typer.echo(f"shared skills in sync ({len(report.skills)} skills).")
        else:
            for skill in report.skills:
                if skill.state is not SkillState.IN_SYNC:
                    typer.echo(f"{skill.name}: {skill.state.value}")
            typer.echo("shared skills drifted — run `git submodule update --remote`.")
            exit_code = 1

    raise typer.Exit(code=exit_code)


@app.command(name="generate-skills", help=PLANNED_SUBCOMMANDS["generate-skills"])
def generate_skills(
    neutral_dir: Path = typer.Argument(
        ...,
        help="Neutral skill sources directory (e.g. shared-skills/neutral).",
    ),
    claude_base: Path = typer.Option(
        ...,
        "--claude-base",
        help="Base dir for Claude skills (e.g. plugins/autonomous-sdlc/skills).",
    ),
    codex_base: Path = typer.Option(
        ...,
        "--codex-base",
        help="Base dir for Codex skills (the nix-install mirror's skills dir).",
    ),
) -> None:
    """Generate Claude + Codex ``SKILL.md`` files from the neutral sources.

    One authored neutral source per skill emits both harness files, so the two
    runtimes stay in lock-step automatically. Exits 0 on success and 2 when the
    neutral directory is missing or a source fails to parse.
    """
    from sdlc.skill_generator import SkillGeneratorError, generate_all

    try:
        generated = generate_all(neutral_dir, claude_base, codex_base)
    except (FileNotFoundError, SkillGeneratorError) as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2) from exc

    for skill in generated:
        targets = [
            label
            for label, path in (
                ("claude", skill.claude_path),
                ("codex", skill.codex_path),
            )
            if path is not None
        ]
        typer.echo(f"{skill.name}: {', '.join(targets)}")
    typer.echo(f"generated {len(generated)} skill(s).")


@app.command(help=PLANNED_SUBCOMMANDS["repair"])
def repair(
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Report what would be restored without changing anything.",
    ),
    claude_dir: Path = typer.Option(
        None,
        "--claude-dir",
        help="Claude config dir to repair (default: ~/.claude).",
        show_default=False,
    ),
    root: Path = typer.Option(
        None,
        "--root",
        help="Framework repo root that owns the managed set (default: this install).",
        show_default=False,
    ),
) -> None:
    """Restore the framework's managed symlinks/config without a full reinstall.

    Recreates any of the install's managed symlinks (``CLAUDE.md``, ``agents/``,
    ``hooks/``, the plugin marketplace, …) that are missing or have drifted to a
    wrong target. A real file occupying a managed slot is moved into a timestamped
    backup dir (never deleted) before linking. Idempotent: a healthy install is a
    no-op, and nothing outside the managed set is ever touched. ``--dry-run``
    reports the plan without acting.
    """
    from sdlc.repair import (
        MissingSourceError,
        RepairAction,
        UnsafeRepairRootError,
        WorktreeRootError,
        apply_plan,
        build_plan,
        default_backup_dir,
        default_claude_dir,
        default_repo_root,
    )

    repo_root = (root or default_repo_root()).resolve()
    cdir = claude_dir or default_claude_dir()

    try:
        plan = build_plan(repo_root, cdir)
    except (WorktreeRootError, UnsafeRepairRootError, MissingSourceError) as exc:
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1) from exc
    if plan.healthy:
        typer.echo(
            f"install healthy — {len(plan.artifacts)} managed artifacts in place, "
            "nothing to repair."
        )
        raise typer.Exit(code=0)

    results = apply_plan(plan, dry_run=dry_run, backup_dir=default_backup_dir(cdir))

    prefix = "[dry-run] would " if dry_run else ""
    restored = 0
    for r in results:
        a = r.artifact
        if r.action is RepairAction.LINKED:
            typer.echo(f"{prefix}link {a.rel_dest} → {a.src} (was missing)")
        elif r.action is RepairAction.RELINKED:
            typer.echo(f"{prefix}relink {a.rel_dest} → {a.src} (pointed elsewhere)")
        elif r.action is RepairAction.BACKED_UP:
            typer.echo(
                f"{prefix}back up {a.rel_dest} to {r.backup_path} and link → {a.src} "
                "(a real file occupied the slot)"
            )
        else:
            continue
        restored += 1

    verb = "would restore" if dry_run else "restored"
    typer.echo(f"{verb} {restored} managed artifact(s).")
    raise typer.Exit(code=0)


@app.command(name="eval", help=PLANNED_SUBCOMMANDS["eval"])
def eval_cmd(
    config_file: Path = typer.Option(
        Path("eval/eval-config.yaml"),
        "--config",
        help="Versioned eval config (sample target + fixed ticket set + n runs).",
    ),
    n: int = typer.Option(
        None,
        "--n",
        help="Override the config's runs-per-ticket (e.g. --n 1 for a quick pass).",
        show_default=False,
    ),
    harness: str = typer.Option(
        None,
        "--harness",
        help=(
            "Override the config's harness (a name from "
            "controller/src/sdlc/config/harnesses.yaml, e.g. qwen/opencode); wins "
            "over the config's `harness:` field, mirroring the model-override "
            "precedence (CLI > config > default). Omit both for the built-in "
            "claude default. An unknown/disabled harness, a failed CLI probe, or "
            "a harness that cannot take the eval's model pin fails fast (exit 2) "
            "before any ticket dispatches."
        ),
        show_default=False,
    ),
    model: str = typer.Option(
        None,
        "--model",
        help=(
            "Override the config's model pin (a tier alias or full id, e.g. "
            "`sonnet` / `claude-sonnet-5`); wins over the config's `model:` "
            "field (CLI > config > Balanced-profile default). Lets a benchmark "
            "gate (Story 34.4-003) pin one run to a previous-generation id and "
            "another to the current one without maintaining two config files."
        ),
        show_default=False,
    ),
    effort: str = typer.Option(
        None,
        "--effort",
        help=(
            "Override the config's `effort:` field with a `--effort` level for "
            "the build-stage dispatch (e.g. `high`); wins over the config, "
            "which defaults to no flag. This is a raw pin, unlike the routed "
            "pipeline's `select_effort` (Story 34.4-001) — pick a level the "
            "pinned `--model` actually supports, or the harness rejects it."
        ),
        show_default=False,
    ),
    as_json: bool = typer.Option(
        False,
        "--json",
        help="Emit the scoreboard as JSON instead of a text table.",
    ),
    workspace: Path = typer.Option(
        None,
        "--workspace",
        help="Throwaway dir for per-run git checkouts (default: a temp dir).",
        show_default=False,
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="List the tickets the eval would run and exit (dispatch nothing).",
    ),
) -> None:
    """Run the agentic eval harness over a fixed ticket set and emit a scoreboard.

    Drives the build agent headlessly against a versioned sample target — once per
    ticket × ``n`` runs, each in an isolated git checkout — and scores every result
    on LOC delta, token usage, cost, wall-time, and a quality check (the ticket's
    ``quality_cmd``, exit 0 = pass). Cost is a real/notional $/Mtok figure for a
    metered (hosted) harness, unchanged from today; a harness with no per-token
    price (e.g. local inference, declared ``metered: false`` in the harness
    registry) renders "not metered" instead of a dollar figure, or a configured
    ``local_rate_usd_per_million_tokens`` if one is set. The framework repo and
    the sample target are never mutated and no PRs are opened. ``--dry-run``
    lists the tickets without spending any quota. A malformed config, or an
    unusable harness, exits 2.
    """
    import tempfile

    from sdlc.capability import ProbeStatus, probe_harness, resolve_capabilities
    from sdlc.evaluate import (
        EvalConfig,
        EvalConfigError,
        aggregate,
        build_provenance,
        dispatcher_for_harness,
        load_config,
        render_table,
        resolve_eval_harness,
        run_eval,
        scoreboard_to_dict,
    )
    from sdlc.role_routing import default_registry_path

    try:
        config = load_config(config_file)
    except EvalConfigError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2) from exc

    if n is not None:
        if n < 1:
            typer.echo("error: --n must be >= 1", err=True)
            raise typer.Exit(code=2)
        config = EvalConfig(
            name=config.name,
            target=config.target,
            tickets=config.tickets,
            n=n,
            seed=config.seed,
            agent_type=config.agent_type,
            usd_per_million_tokens=config.usd_per_million_tokens,
            model=config.model,
            harness=config.harness,
            effort=config.effort,
        )

    if harness is not None:
        config = EvalConfig(
            name=config.name,
            target=config.target,
            tickets=config.tickets,
            n=config.n,
            seed=config.seed,
            agent_type=config.agent_type,
            usd_per_million_tokens=config.usd_per_million_tokens,
            model=config.model,
            harness=harness,
            effort=config.effort,
        )

    if model is not None:
        config = EvalConfig(
            name=config.name,
            target=config.target,
            tickets=config.tickets,
            n=config.n,
            seed=config.seed,
            agent_type=config.agent_type,
            usd_per_million_tokens=config.usd_per_million_tokens,
            model=model,
            harness=config.harness,
            effort=config.effort,
        )

    if effort is not None:
        config = EvalConfig(
            name=config.name,
            target=config.target,
            tickets=config.tickets,
            n=config.n,
            seed=config.seed,
            agent_type=config.agent_type,
            usd_per_million_tokens=config.usd_per_million_tokens,
            model=config.model,
            harness=config.harness,
            effort=effort,
        )

    # Story 31.1-001 AC4/AC5/AC6: resolve + preflight the harness before any
    # dispatch (including a --dry-run listing) — an unknown/disabled harness, a
    # failed probe, or an unsupported model pin fails fast here, never mid-ticket.
    try:
        resolved_harness = resolve_eval_harness(
            config, config_path=default_registry_path()
        )
    except EvalConfigError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2) from exc

    if dry_run:
        typer.echo(
            f"eval: {config.name} — {len(config.tickets)} ticket(s) × {config.n} run(s) "
            f"against {config.target} (harness: {config.harness})"
        )
        for ticket in config.tickets:
            typer.echo(f"  - {ticket.id}")
        raise typer.Exit(code=0)

    with tempfile.TemporaryDirectory(prefix="sdlc-eval-") as tmp:
        ws = workspace or Path(tmp)
        ws.mkdir(parents=True, exist_ok=True)
        # Story 31.2-002: the resolved harness's capabilities gate its usage —
        # a harness that does not declare ``usage_tracking`` scores tokens/cost
        # as unavailable rather than zero, so the cheap arm never looks free.
        results = run_eval(
            config,
            ws,
            dispatcher=dispatcher_for_harness(resolved_harness),
            capabilities=resolve_capabilities(resolved_harness),
            metered=resolved_harness.metered,
            local_rate_usd_per_million_tokens=resolved_harness.local_rate_usd_per_million_tokens,
        )

    # Story 31.1-002 AC1: the same probe the preflight above already ran is the
    # source of truth for the recorded harness version — a harness declaring no
    # `probe` (e.g. the built-in claude harness) leaves this `None`, not an error.
    probe = probe_harness(resolved_harness)
    harness_version = probe.detail if probe.status is ProbeStatus.AVAILABLE else None
    # Story 31.2-003: record the harness's cost-provenance fields alongside the
    # rest of the run's conditions, so a scoreboard's dollars carry the
    # assumption they were computed under.
    provenance = build_provenance(
        config,
        harness_version=harness_version,
        metered=resolved_harness.metered,
        local_rate_usd_per_million_tokens=resolved_harness.local_rate_usd_per_million_tokens,
    )

    board = aggregate(results, config.name, harness=config.harness, provenance=provenance)
    if as_json:
        typer.echo(json.dumps(scoreboard_to_dict(board), indent=2))
    else:
        typer.echo(render_table(board))
    raise typer.Exit(code=0)


@app.command(name="eval-compare", help=PLANNED_SUBCOMMANDS["eval-compare"])
def eval_compare_cmd(
    baseline: Path = typer.Option(
        ...,
        "--baseline",
        help="Variant-A scoreboard JSON (from `sdlc eval --json`).",
    ),
    candidate: Path = typer.Option(
        ...,
        "--candidate",
        help="Variant-B scoreboard JSON to compare against the baseline.",
    ),
    tolerance: float = typer.Option(
        DEFAULT_TOLERANCE,
        "--tolerance",
        help="Relative move (fraction of baseline) before a metric flags as better/worse.",
    ),
    as_json: bool = typer.Option(
        False,
        "--json",
        help="Emit the comparison as JSON instead of a text table.",
    ),
    out: Path = typer.Option(
        None,
        "--out",
        help="Also persist the comparison JSON to this path (records the A/B decision).",
        show_default=False,
    ),
    force: bool = typer.Option(
        False,
        "--force",
        help=(
            "Compare anyway when the two scoreboards' ticket sets (config name/"
            "seed/ticket ids) disagree — the mismatch prints as a warning instead "
            "of a refusal."
        ),
    ),
) -> None:
    """Compare two eval scoreboards on the same tickets — per-metric delta + verdict.

    Reads two scoreboard JSON files (variant A vs B: a prompt/skill/model change run
    through `sdlc eval --json`), produces a side-by-side delta and a clear
    better/worse/neutral verdict per ticket and overall, and can persist the
    comparison (`--out`) so a prompt/model decision is backed by data, not vibes. A
    malformed scoreboard exits 2. Story 31.1-002: the two scoreboards must share a
    ticket-set identity (config name + seed + ticket ids) or the comparison is
    refused (exit 2) — pass `--force` to compare mismatched ticket sets anyway. A
    scoreboard predating provenance tracking is still accepted, with a warning.
    """
    from sdlc.eval_compare import (
        BaselineError,
        comparison_to_dict,
        compare_scoreboards,
        load_scoreboard,
        provenance_warnings,
        render_comparison_table,
        ticket_set_mismatches,
    )

    try:
        base_board = load_scoreboard(baseline)
        cand_board = load_scoreboard(candidate)
    except BaselineError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2) from exc

    mismatches = ticket_set_mismatches(base_board, cand_board)
    if mismatches and not force:
        typer.echo("error: refusing to compare different ticket sets (not an A/B):", err=True)
        for reason in mismatches:
            typer.echo(f"  - {reason}", err=True)
        typer.echo("pass --force to compare anyway", err=True)
        raise typer.Exit(code=2)

    warnings = provenance_warnings(base_board, cand_board)
    if mismatches:  # only reached with --force
        warnings = [*warnings, *(f"ticket-set mismatch (forced): {r}" for r in mismatches)]
    for warning in warnings:
        typer.echo(f"warning: {warning}", err=True)

    comparison = compare_scoreboards(base_board, cand_board, tolerance=tolerance)
    payload = comparison_to_dict(comparison)
    payload["warnings"] = warnings
    if out is not None:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

    if as_json:
        typer.echo(json.dumps(payload, indent=2))
    else:
        typer.echo(render_comparison_table(comparison))
    raise typer.Exit(code=0)


@app.command(name="eval-baseline", help=PLANNED_SUBCOMMANDS["eval-baseline"])
def eval_baseline_cmd(
    baseline: Path = typer.Option(
        Path("eval/baseline.json"),
        "--baseline",
        help="Committed baseline scoreboard to check against (or write with --update).",
    ),
    candidate: Path = typer.Option(
        None,
        "--candidate",
        help="Fresh scoreboard JSON (from `sdlc eval --json`) to check / promote.",
        show_default=False,
    ),
    tolerance: float = typer.Option(
        DEFAULT_TOLERANCE,
        "--tolerance",
        help="Relative move (fraction of baseline) before a metric counts as a regression.",
    ),
    update: bool = typer.Option(
        False,
        "--update",
        help="Promote the candidate to the baseline file (no regression check).",
    ),
    warn_only: bool = typer.Option(
        False,
        "--warn-only",
        help="Report regressions but still exit 0 (advisory, not a gate).",
    ),
) -> None:
    """Flag metrics that regressed beyond tolerance vs a committed baseline.

    Compares a fresh scoreboard (`--candidate`, from `sdlc eval --json`) against the
    committed baseline and lists any metric that got materially worse (quality down,
    or LOC/tokens/cost/wall up beyond `--tolerance`). Exits 1 when regressions are
    found (unless `--warn-only`), 0 when clean. `--update` promotes the candidate to
    the baseline file instead of checking. A malformed file exits 2.
    """
    from sdlc.eval_compare import (
        BaselineError,
        compare_scoreboards,
        excluded_axes,
        load_scoreboard,
        regressions,
        save_scoreboard,
    )

    if candidate is None:
        typer.echo("error: --candidate is required", err=True)
        raise typer.Exit(code=2)

    try:
        cand_board = load_scoreboard(candidate)
    except BaselineError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2) from exc

    if update:
        save_scoreboard(cand_board, baseline)
        typer.echo(f"baseline updated: {baseline}")
        raise typer.Exit(code=0)

    try:
        base_board = load_scoreboard(baseline)
    except BaselineError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2) from exc

    comparison = compare_scoreboards(base_board, cand_board, tolerance=tolerance)
    flagged = regressions(comparison)
    # Story 31.2-002: an axis the two scoreboards are not made of the same thing
    # on is excluded from the verdict, so this gate never checked it. Say so —
    # "no regressions" over an unchecked axis is the very thing that story closes.
    skipped = excluded_axes(comparison)
    for label, reason in skipped:
        typer.echo(f"not compared — {label}: {reason}", err=True)
    if not flagged:
        scope = "the comparable metrics" if skipped else "all metrics"
        typer.echo(
            f"baseline OK: no regressions beyond {tolerance:.0%} on {scope} "
            f"({comparison.candidate_name} vs {comparison.baseline_name})"
        )
        raise typer.Exit(code=0)

    typer.echo(f"regressions vs baseline (tolerance {tolerance:.0%}):", err=True)
    for ticket_id, metric in flagged:
        base = "—" if metric.baseline is None else f"{metric.baseline:.4g}"
        cand = "—" if metric.candidate is None else f"{metric.candidate:.4g}"
        pct = "—" if metric.pct is None else f"{metric.pct * 100:+.0f}%"
        typer.echo(f"  {ticket_id}: {metric.label} {base} -> {cand} ({pct})", err=True)
    raise typer.Exit(code=0 if warn_only else 1)


# --- `sdlc issues` command group (Epic-22) ----------------------------------
# A dedicated group for the host story-mirror verbs. The bare `init` verb is
# deliberately *not* reused (Epic-10 removed it); host backfill lives under
# `issues` so its scope is unmistakable.
issues_app = typer.Typer(
    name="issues",
    help="Mirror the story backlog onto a code host (GitHub/GitLab).",
    no_args_is_help=True,
    add_completion=False,
)
app.add_typer(issues_app, name="issues")


@issues_app.command(name="init")
def issues_init(
    host: str | None = typer.Option(
        None, "--host", help="github|gitlab (default: auto-detect from origin)."
    ),
    db: Path | None = typer.Option(
        None, "--db", help="Ledger DB path (default: ./.sdlc-state.db)."
    ),
    root: Path | None = typer.Option(
        None, "--root", help="Repo root holding docs/stories (default: cwd)."
    ),
) -> None:
    """Backfill the full board: an issue for every story across every epic.

    The one command to adopt a repo (Story 22.3-001). Provisions the taxonomy and
    creates one issue per story via the host adapter, recording each mapping in the
    inventory. A story already Done is created **and immediately closed**, so the
    board shows full history while the open-issues list stays = real remaining
    work. Idempotent: an interrupted or rate-limited run resumes cheaply —
    already-mapped stories are updated, never duplicated.

    With no framework-format stories it exits 1 pointing at ``generate-epics``; an
    undeterminable/unsupported host or an unauthenticated CLI exits 2.
    """
    from sdlc.issue_host import IssueHostError, format_forge_preflight_line, get_adapter, resolve_forge
    from sdlc.ledger_view import Ledger, default_db_path
    from sdlc.story_init import NoStoriesError, init_issues
    from sdlc.story_render import parse_story_docs

    root_path = root or Path.cwd()

    # No-stories guidance is independent of host auth — check before any host work.
    if not parse_story_docs(root_path):
        typer.echo(
            "no framework-format stories found under docs/stories/; "
            "run `generate-epics` to author them first",
            err=True,
        )
        raise typer.Exit(code=1)

    try:
        resolution = resolve_forge(root_path, host)
        typer.echo(format_forge_preflight_line(resolution), err=True)
        adapter = get_adapter(resolution.host, instance_url=resolution.instance_url)
        adapter.ensure_ready()
    except IssueHostError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2) from exc

    db_path = db or default_db_path(root_path)
    ledger = Ledger(db_path)
    # init (not ensure_migrated) so adopting a never-built repo provisions the
    # schema; idempotent CREATE-IF-NOT-EXISTS leaves an existing ledger intact.
    ledger.init()

    try:
        result = init_issues(adapter, ledger, root=root_path)
    except NoStoriesError as exc:  # defensive — the pre-check above usually wins
        typer.echo(str(exc), err=True)
        raise typer.Exit(code=1) from exc
    except IssueHostError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2) from exc

    actions: dict[str, int] = {}
    for outcome in result.outcomes:
        actions[outcome.action] = actions.get(outcome.action, 0) + 1
    breakdown = ", ".join(f"{n} {action}" for action, n in sorted(actions.items()))
    typer.echo(
        f"init {result.host}: {result.total} story(ies) backfilled"
        + (f" ({breakdown})" if breakdown else "")
        + f"; {len(result.closed)} Done issue(s) closed."
    )
    raise typer.Exit(code=0)


# `assign` (Story 22.5-002) is the one place a CLI writes ownership *to* the host
# — the host (GitHub/GitLab) stays authoritative; the ledger `owner` is the
# cached read.
@issues_app.command("assign")
def issues_assign(
    target: str = typer.Argument(
        ...,
        help="A story id (NN.F-NNN) to assign one story, or an epic id (epic-NN) "
        "to cascade to every story in that epic.",
    ),
    user: str = typer.Argument(..., help="Host login/username to assign the work to."),
    host: str | None = typer.Option(
        None,
        "--host",
        help="Force the code host (github|gitlab); default: auto-detect from the "
        "git remote.",
    ),
    db: Path | None = typer.Option(
        None, "--db", help="Ledger DB path (default: ./.sdlc-state.db)."
    ),
) -> None:
    """Assign a single story or a whole epic to a host user.

    ``sdlc issues assign <story-id> <user>`` sets that story issue's assignee on
    the host and caches the ``owner`` locally. ``sdlc issues assign epic-NN
    <user>`` cascades to every story in the epic in one idempotent pass. The host
    (GitHub/GitLab) stays authoritative — the ledger ``owner`` is the cached read.

    Fails fast (exit 2) on an unknown user, a malformed target, or an epic with no
    stories — nothing is half-assigned. Exits 1 when one or more requested stories
    have no issue on this host (reported, never silently skipped).
    """
    from sdlc.issue_host import IssueHostError, get_adapter, resolve_forge
    from sdlc.ledger_view import Ledger, default_db_path
    from sdlc.story_assign import AssignError, assign

    db_path = db or default_db_path()
    ledger = Ledger(db_path)
    # init (not ensure_migrated) so assigning against a never-mirrored repo
    # provisions the schema rather than reading a missing `story_inventory` table
    # (ensure_migrated is a no-op when the DB is absent, which left the inventory
    # SELECT crashing with an uncaught OperationalError). Idempotent
    # CREATE-IF-NOT-EXISTS leaves an existing ledger intact, same as `issues init`.
    ledger.init()

    try:
        # Story 30.1-001: same declaration-aware resolution as every other
        # host-touching command, so assigning on a local instance reaches it.
        resolution = resolve_forge(Path.cwd(), override=host)
        resolved = resolution.host
        adapter = get_adapter(resolved, instance_url=resolution.instance_url)
        # Fail fast on an unauthenticated host before any assignment.
        adapter.ensure_ready()
        result = assign(adapter, ledger, target, user)
    except (IssueHostError, AssignError) as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2) from exc

    scope = f"epic {result.target}" if result.is_epic else f"story {result.target}"
    typer.echo(
        f"{scope} → {result.user} ({resolved}): "
        f"{len(result.assigned)} assigned, {len(result.already)} already, "
        f"{len(result.unmapped)} unmapped"
    )
    for sid in result.assigned:
        typer.echo(f"  ✓ {sid}")
    for sid in result.already:
        typer.echo(f"  · {sid} (already {result.user})")
    for sid in result.unmapped:
        typer.echo(
            f"  ! {sid} — no issue on {resolved}; mirror it first "
            "(`sdlc issues init`)",
            err=True,
        )
    # An unmapped story means the pass could not cover everything — exit non-zero
    # so a partial run is never read as a clean success (Story 22.5-002 AC3).
    raise typer.Exit(code=1 if result.unmapped else 0)


# ---------------------------------------------------------------------------
# `sdlc queue` — the host-level development queue (Story 32.1-001)
# ---------------------------------------------------------------------------

queue_app = typer.Typer(
    name="queue",
    help="Manage the host-level development queue (jobs `--enqueue` records).",
    no_args_is_help=True,
    add_completion=False,
)
app.add_typer(queue_app, name="queue")

queue_runs_app = typer.Typer(
    name="runs",
    help="Manage the run records workers push to the fleet.",
    no_args_is_help=True,
    add_completion=False,
)
queue_app.add_typer(queue_runs_app, name="runs")


def _queue_errors(func: Callable[..., None]) -> Callable[..., None]:
    """Turn a refused/unreachable queue into one `error:` line and exit 2.

    The local store raises `QueueError` only for bad input; the fleet client also
    raises it for a down or refusing service, which no verb should show as a
    traceback.
    """

    @functools.wraps(func)
    def wrapper(*args: Any, **kwargs: Any) -> None:
        try:
            func(*args, **kwargs)
        except QueueError as exc:
            typer.echo(f"error: {exc}", err=True)
            raise typer.Exit(code=2) from exc

    return wrapper


def _format_age(now: datetime, created_at: str) -> str:
    """A short human age like ``3m``/``2h``/``5d`` from an ISO `created_at`."""
    try:
        created = datetime.fromisoformat(created_at)
    except ValueError:
        return "?"
    if created.tzinfo is None:
        created = created.replace(tzinfo=now.tzinfo)
    seconds = max(0, int((now - created).total_seconds()))
    if seconds < 3600:
        return f"{seconds // 60}m"
    if seconds < 86400:
        return f"{seconds // 3600}h"
    return f"{seconds // 86400}d"


@queue_app.command("list")
@_queue_errors
def queue_list_cmd(
    as_json: bool = typer.Option(
        False, "--json", help="Emit the queue as JSON: {pause, jobs}."
    ),
) -> None:
    """List every job on the host across every repo.

    Reads ``$XDG_STATE_HOME/sdlc/queue.db`` (``SDLC_QUEUE_PATH`` overrides it).
    With ``SDLC_QUEUE_URL`` set (or ``queue_url:`` in ``.sdlc-queue.yaml`` /
    ``~/.sdlc-fleet.yaml``) it reads the fleet queue instead (Story 35.1-002).
    Never mutates the store — a host that has never enqueued anything reports
    "no jobs queued" rather than creating an empty one. Sorted highest-priority
    first, then FIFO within a priority class.

    ``BUDGET`` is the job's per-class spend ceiling (Story 32.3-001) as
    ``<fix rounds>r/<wall clock>`` — e.g. ``5r/4h``. Exceeding either parks the
    job `needs_attention`.

    A rate-limit pause (Story 32.2-001) is reported as the **queue's** own
    state — one banner above the table — because that is what it is: one Max
    window shared by every repo, waited out once, not N independently parked
    runs. ``--json`` emits ``{"pause": …|null, "pauses": [...], "jobs": [...]}``
    for the same reason: the pause needs somewhere to live that is not a job.
    With subscription pools (Story 35.2-003) each paused pool is its own line and
    its own entry in ``pauses``; ``pause`` stays the first, for older readers.
    """
    from sdlc.queue_client import open_queue

    store = open_queue()
    rows = store.list_jobs()
    now = datetime.now(timezone.utc)
    # A window that already reopened is not the queue's state now.
    pauses = [p for p in store.dispatch_pauses() if p.is_active(now)]
    if as_json:
        typer.echo(
            json.dumps(
                {
                    "pause": pauses[0].to_dict() if pauses else None,
                    "pauses": [p.to_dict() for p in pauses],
                    "jobs": [r.to_dict() for r in rows],
                },
                default=str,
            )
        )
        raise typer.Exit(code=0)

    for pause in pauses:  # one line per paused pool
        detail = f" · {pause.reason}" if pause.reason else ""
        label = f" ({pause.pool})" if pause.pool else ""
        typer.echo(f"queue paused{label} until {pause.paused_until}{detail}")

    if not rows:
        typer.echo("no jobs queued.")
        raise typer.Exit(code=0)

    # WORKER/HOST/POOL (Story 35.3-001) widen to their longest value: a fleet
    # host name like `macbook-pro-m3-max` outgrows any fixed width, and a value
    # that fills its column runs straight into the next one.
    worker_w = max([12] + [len(r.worker or "-") + 2 for r in rows])
    host_w = max([14] + [len(r.host or "-") + 2 for r in rows])
    pool_w = max([16] + [len(r.pool or "-") + 2 for r in rows])
    typer.echo(
        f"{'ID':<6}{'STATE':<16}{'PRIORITY':<10}{'BUDGET':<9}{'KIND':<7}"
        f"{'SCOPE':<16}{'AGE':<6}{'PR':<7}{'RUN':<14}"
        f"{'WORKER':<{worker_w}}{'HOST':<{host_w}}{'POOL':<{pool_w}}REPO"
    )
    for r in rows:
        run_disp = (r.run_id or "-")[:12]
        # The CR a `parked` job is waiting on (Story 32.2-002) — the one number
        # an operator needs to go and label.
        pr_disp = f"#{r.pr_number}" if r.pr_number is not None else "-"
        typer.echo(
            f"{r.id:<6}{r.state:<16}{r.priority:<10}{r.job_budget().label():<9}"
            f"{r.kind:<7}{r.scope:<16}"
            f"{_format_age(now, r.created_at):<6}{pr_disp:<7}{run_disp:<14}"
            f"{r.worker or '-':<{worker_w}}{r.host or '-':<{host_w}}"
            f"{r.pool or '-':<{pool_w}}{r.repo}"
        )
        # Why it is standing still (Story 35.2-001: "no eligible worker (needs
        # repo X, sandbox)"; also `repo busy`, a version-guard remedy, …).
        if r.reason:
            typer.echo(f"      \u2514 {r.reason}")
    raise typer.Exit(code=0)


def _format_since(now: datetime, moment: str) -> str:
    """``12s ago`` / ``3m ago`` / ``2h ago`` / ``5d ago`` for an ISO timestamp."""
    try:
        then = datetime.fromisoformat(moment)
    except ValueError:
        return "?"
    if then.tzinfo is None:
        then = then.replace(tzinfo=now.tzinfo)
    seconds = max(0, int((now - then).total_seconds()))
    for limit, unit, size in ((60, "s", 1), (3600, "m", 60), (86400, "h", 3600)):
        if seconds < limit:
            return f"{seconds // size}{unit} ago"
    return f"{seconds // 86400}d ago"


def _self_check_reason(worker) -> str:
    """Why a worker's own probe failed (Story 35.2-007), for the STATUS column."""
    return str((worker.self_check or {}).get("reason") or "self-check failed")


@queue_app.command("workers")
@_queue_errors
def queue_workers_cmd(
    as_json: bool = typer.Option(
        False, "--json", help="Emit the workers as JSON: {workers: [...]} with every capability."
    ),
) -> None:
    """List the fleet's registered workers (Story 35.2-001).

    One row per worker that `sdlc queue run --worker` has registered with this
    queue — the fleet's (``SDLC_QUEUE_URL``) when one is configured, else the
    local one: its host, its platform (`darwin`/`linux`, `-` for a worker that
    never reported one — Story 35.2-015), the subscription pools it serves, free/total agent
    slots as of its last heartbeat, how long ago that was, and whether it is
    `online`. A worker silent for three heartbeats (90 s) is `offline`, and the
    leases it held become reclaimable. A worker whose own agent probe failed
    (Story 35.2-007) reads `online — cannot run agents: <why>` with 0 free slots. `--json` adds the harnesses, sandbox
    runtime and repos each worker advertised, and its `forges` — whether its forge
    CLI can authenticate git to each forge host (Story 35.2-006).
    """
    from sdlc.queue_client import open_queue

    workers = open_queue().list_workers()
    now = datetime.now(timezone.utc)
    if as_json:
        typer.echo(json.dumps({"workers": [w.to_dict(now) for w in workers]}, default=str))
        raise typer.Exit(code=0)
    if not workers:
        typer.echo("no workers registered.")
        raise typer.Exit(code=0)
    typer.echo(
        f"{'NAME':<16}{'HOST':<20}{'PLATFORM':<10}{'POOLS':<34}{'SLOTS':<8}{'HEARTBEAT':<12}STATUS"
    )
    for w in workers:
        typer.echo(
            f"{w.name:<16}{w.host:<20}{w.platform or '-':<10}{','.join(w.pools) or '-':<34}"
            f"{f'{w.effective_slots_free}/{w.slots}':<8}{_format_since(now, w.last_heartbeat):<12}"
            f"{'online' if w.is_online(now) else 'offline'}"
            f"{'' if w.can_run_agents else ' — cannot run agents: ' + _self_check_reason(w)}"
        )
    raise typer.Exit(code=0)


@queue_runs_app.command("prune")
@_queue_errors
def queue_runs_prune_cmd(
    run_id: str = typer.Argument(..., help="Id of the run record to remove."),
) -> None:
    """Remove a bogus or stale run record from the fleet registry (Story 35.5-004).

    Sends an authenticated ``DELETE /runs/<id>`` to the fleet service
    (``SDLC_QUEUE_URL`` + ``SDLC_QUEUE_TOKEN``), so the record drops off the XPS
    dashboard; with no fleet configured it prunes the local queue's copy. Only the
    pushed record goes — a run's own ledger and registry entry on its worker are
    untouched. Exits 2 when no such record exists.
    """
    from sdlc.queue_client import open_queue

    store = open_queue()
    store.ensure_migrated()
    try:
        removed = store.delete_fleet_run(run_id)
    except QueueError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    if not removed:
        typer.echo(f"error: no run record {run_id!r} on the fleet", err=True)
        raise typer.Exit(code=2)
    typer.echo(f"pruned: run {run_id}")
    raise typer.Exit(code=0)


@queue_app.command("add")
@_queue_errors
def queue_add_cmd(
    kind: str = typer.Argument(..., help="build|fix"),
    scope: str = typer.Argument(
        ..., help="Scope/target for the job (epic-NN, story id, issue number, all, next)."
    ),
    repo: Path | None = typer.Option(
        None, "--repo", help="Repo path the job runs against (default: cwd)."
    ),
    priority: str | None = typer.Option(
        None,
        "--priority",
        help="low|normal|high|urgent. Omitted: derived from kind and labels — "
        "`fix` outranks `build`, a `bug` outranks an `enhancement`, mirroring "
        "`fix all`'s order.",
    ),
    label: list[str] = typer.Option(
        [],
        "--label",
        help="Issue label, repeatable. Only used to derive the priority class "
        "when --priority is omitted (the enqueue path is offline, so labels are "
        "never fetched for you).",
    ),
    options: str | None = typer.Option(
        None,
        "--options",
        help="JSON array of CLI flags to replay, e.g. '[\"--auto\"]' (default: "
        "none). Flags only — the scope above is dispatched for you.",
    ),
) -> None:
    """Add a job to the host queue directly (without going through --enqueue).

    The job's priority class carries its budget — max `bugfix` rounds and a
    wall-clock cap — and that budget is frozen onto the row here, which is what
    makes the ceiling `sdlc queue list` shows the one the job is actually held
    to. `SDLC_QUEUE_MAX_FIX_ROUNDS` / `SDLC_QUEUE_WALL_CLOCK_MINUTES` override
    the per-class defaults host-wide and are read *at this point*, not at
    `sdlc queue run`; a malformed or non-positive value is ignored.
    """
    from sdlc.queue_client import open_queue
    from sdlc.queue_worker import origin_requirements

    store = open_queue()
    store.init()
    repo_path = str((repo or Path.cwd()).resolve())
    try:
        job_id = store.add_job(
            repo=repo_path, kind=kind, scope=scope, priority=priority,
            options_json=options, labels=label,
            requirements_json=origin_requirements(Path(repo_path)),
        )
    except QueueError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    typer.echo(f"queued: job {job_id} ({kind} {scope}) in {repo_path}")
    raise typer.Exit(code=0)


@queue_app.command("run")
@_queue_errors
def queue_run_cmd(
    slots: int = typer.Option(
        DEFAULT_SLOTS,
        "--slots",
        min=1,
        help=f"Host-wide agent-slot cap (default: {DEFAULT_SLOTS}). A job costs "
        "one slot, or the worker cap its own `--concurrency=N` declares.",
    ),
    follow: bool = typer.Option(
        False,
        "--follow",
        help="Keep waiting on an empty queue instead of exiting, so an intake "
        "can enqueue into a draining scheduler.",
    ),
    poll_interval: float = typer.Option(
        DEFAULT_POLL_SECONDS,
        "--poll-interval",
        min=0.1,
        help=f"Seconds between loop passes (default: {DEFAULT_POLL_SECONDS}).",
    ),
    approval_poll_interval: float = typer.Option(
        DEFAULT_APPROVAL_POLL_SECONDS,
        "--approval-poll-interval",
        min=MIN_APPROVAL_POLL_SECONDS,
        max=MAX_APPROVAL_POLL_SECONDS,
        help="Seconds between reads of a parked job's PR/MR (default: "
        f"{int(DEFAULT_APPROVAL_POLL_SECONDS)}; bounded to "
        f"{int(MIN_APPROVAL_POLL_SECONDS)}-{int(MAX_APPROVAL_POLL_SECONDS)} so "
        "polling stays inside the host's API rate limits).",
    ),
    self_update: bool = typer.Option(
        False,
        "--self-update",
        help="When a job's repo's `main` declares a newer controller than the "
        "installed one, reinstall from `main` (never the checked-out branch) and "
        "requeue that repo's version-guard parks, instead of stalling the drain. "
        "Only for a drain over this controller's own source repo.",
    ),
    as_json: bool = typer.Option(
        False, "--json", help="Emit the drain summary as JSON."
    ),
    worker: str | None = typer.Option(
        None,
        "--worker",
        help="Run as a named fleet worker (Story 35.2-001): register this "
        "machine's repos, harnesses and sandbox with the queue, heartbeat every "
        f"{HEARTBEAT_SECONDS}s, and claim only jobs it can run.",
    ),
    pool: list[str] = typer.Option(
        [],
        "--pool",
        help="Subscription pool this worker serves, repeatable (e.g. claude-m3, "
        "claude-shared, codex-shared — advertised only while the codex CLI is "
        "installed). Needs --worker.",
    ),
    host: str | None = typer.Option(
        None,
        "--host",
        help="Host name to register, matched by a job's `--host` pin (default: "
        "this machine's short hostname). Needs --worker.",
    ),
    dashboard_url: str | None = typer.Option(
        None,
        "--dashboard-url",
        help="Origin of this worker's dashboard, e.g. http://m3max.<tailnet>:8787 "
        "(`sdlc dashboard --host <tailnet-ip>`). Pushed with each run so the XPS "
        "dashboard can show its detail and open its transcripts. Needs --worker.",
    ),
) -> None:
    """Drain the host queue in the foreground — claim jobs and run them.

    Claims each queued job under a short renewable lease (90s, renewed every
    30s) and starts it with the existing `sdlc build` / `sdlc fix` machinery as
    a subprocess, so a job's crash cannot take the scheduler down. Two jobs
    never run in one repo, and the host-wide agent-slot cap is never exceeded.
    Each job registers as a normal run, so `sdlc dashboard` sees it unchanged.

    A job whose repo's installed controller disagrees with its own
    `controller/pyproject.toml` is parked `blocked` with the reinstall remedy
    rather than executed on stale code (Story 15.1-004). The version is read
    from the repo's `origin/main` (else `main`), so a checkout left on a parked
    feature branch is not mis-reported. With `--self-update` the queue applies
    that remedy itself: after a job finishes, or before a stale launch, it
    reinstalls from a clean `main` worktree when `main` is ahead — never when
    the installed controller is ahead — and requeues the repo's guard parks.

    Each job is held to the budget frozen on it at enqueue — max `bugfix` rounds
    (read from the run's ledger) and a wall-clock cap per launch. Exceeding
    either stops the job and parks it `needs_attention` with a notification, so
    a runaway is capped by policy rather than by someone noticing. This is the
    queue's outer breaker; the pipeline's own per-story `MAX_BUGFIX_ATTEMPTS` is
    untouched.

    The budget is read off the job's row, so `SDLC_QUEUE_MAX_FIX_ROUNDS` /
    `SDLC_QUEUE_WALL_CLOCK_MINUTES` do nothing here — they are read when a job
    is stamped (`sdlc queue add`, `--enqueue`, `sdlc queue prioritise`). To
    change an already-enqueued job's ceiling, re-stamp it with `sdlc queue
    prioritise`.
    One Max subscription serves every repo, so one rate limit stops everything:
    when any live job's run parks `RATE_LIMITED`, the queue records the reset as
    its own `paused_until`, claims nothing until it passes, and then resumes the
    parked job itself through `sdlc resume` — one pause and one resume for the
    whole host, not one per repo. The command therefore keeps running while it
    waits out a window rather than exiting and leaving the job for the next
    invocation (Story 32.2-001).

    A killed scheduler loses nothing: the next `sdlc queue run` reclaims every
    job whose lease lapsed and re-enters it through `sdlc resume` — never from
    scratch — while a job whose run pid still answers is left alone. Ctrl-C,
    or SIGTERM (what launchd sends to stop a LaunchAgent), stops the jobs it
    started and hands their leases back (exit 130).

    A job whose run stops `AWAITING_APPROVAL` is recorded `parked` with its
    PR/MR number and holds no slot (Story 32.2-002). Its change request is
    re-read every `--approval-poll-interval` seconds, read-only. The moment it
    carries `risk-approved` (or an approving review) the queue resumes the run,
    so the controller performs the merge and records DONE — no hand-merge, no
    `sdlc resume`. A PR merged by hand is reconciled instead; one closed without
    merging fails the job with `reason=pr closed`. Without `--follow` a drain
    polls its parks once and exits, leaving them in the queue for the next run.

    With `--worker NAME` the drain is a fleet worker (Story 35.2-001). It
    registers `{worker, host, pools, harnesses, sandbox, repos under ~/Work,
    slots_free}` (`--pool`/`--host` declare the pools and host name; a
    declared `codex-shared` is registered only while the `codex` CLI is
    installed, Story 35.2-008) and heartbeats every 30 s with its live
    free-slot count; a worker silent for three beats is `offline` in
    `sdlc queue workers` and its leases become
    reclaimable. It claims only jobs it is eligible for — the job's
    `requirements` (repo, harness, sandbox), `--host` pin and `--pool` met by
    what it registered, a `codex` stage also needing the `codex-shared` pool —
    and defers a job to an eligible peer with more free slots. A job nobody can
    run stays `queued`, with `no eligible worker (needs …)` in `sdlc queue
    list`. `--slots` is the worker's cap. `--dashboard-url` advertises the
    worker's own dashboard origin (Story 35.4-002) in each run it pushes, so the
    XPS dashboard's "view session" reads that worker's transcripts. Works on the
    queue this host owns, and — Story 35.2-005 — on the fleet's: with
    `SDLC_QUEUE_URL` (or `queue_url:` in `.sdlc-queue.yaml` /
    `~/.sdlc-fleet.yaml`) set, every step above (register, heartbeat, claim,
    renew, release, finish, park, reclaim, sync/files/fix-round records, the
    fleet run push) goes to `sdlc queue serve` over HTTP, so a job enqueued on
    the XPS runs here. A fleet drain must be a worker (`--worker NAME`): the
    claim is matched on what it registered. A worker whose network drops keeps
    its jobs running and its leases renewing once the service answers; a lease
    that lapses meanwhile is reclaimed by a peer only after this worker's next
    beat finds the run's process gone (it never takes a job whose run may still
    be going), and then as a fresh run — the old one's ledger lives here. A
    one-shot drain that cannot reach the service at all exits 2; `--follow`
    keeps retrying. Once the controller is reinstalled under a worker (Story
    35.2-004) it claims nothing more, lets its running jobs finish and exits 75,
    so a supervisor (`KeepAlive`) restarts it on the new code.

    Before its first registration a worker proves it can run an agent from its
    own process context (Story 35.2-007): a TCC path check on `~/.claude`
    (macOS), then one `claude -p ok` Haiku turn capped at 90 s. If the probe
    stalls, the worker logs the cause once, registers nothing, claims nothing,
    stays up and retries every 60 s, registering the moment a probe completes;
    each heartbeat then carries `self_check: {ok, at, reason}`.

    Before launching a fresh job a worker syncs its clone (Story 35.2-002):
    `git fetch origin && git checkout -q main && git merge --ff-only
    origin/main` — the branch `origin/HEAD` names in place of `main` when the
    forge's default is another — recording the sha as the job's `synced_sha`.
    A missing clone is cloned from the origin the job recorded at enqueue
    (never with a credential: the worker's own `gh`/`glab` login is used) —
    under `~/Work/<name>` when the recorded path does not exist here, which
    then becomes the job's repo — so a job that records its origin needs no
    worker that already has the clone. A tracked-dirty tree
    (`DIRTY_WORKING_TREE`, never stashed), a forge that is unreachable or slow
    (a failed or timed-out fetch or clone) or a lock another git process holds
    sends the job back to `queued`, retried after a wait that doubles from 30 s
    to 10 min (a forge's failure holds back every job on that origin); so does
    a clone another live job or run on this host is using (`repo busy` — the
    sync writes to its checkout, so even two builds take turns, and a `sdlc
    fix` started by hand counts), and the job then waits for it unclaimed. An `origin mismatch`, a default branch
    that cannot fast-forward or a directory that is no clone parks it
    `blocked`. While a fetch or clone is in flight the worker keeps beating
    and renewing its leases. A resumed run is never synced.

    The sync never prompts (Story 35.2-006): over `http(s)` git uses the forge
    CLI as its only credential helper (`glab auth git-credential`, or `gh`),
    never the interactive Keychain or an inherited askpass. A forge the CLI is
    not logged in to refuses the job back to `queued` with `worker NAME cannot
    authenticate to HOST (glab auth login …)` and the heartbeat flags that host
    (`forges`) so the worker is offered no more of its jobs until the login is
    there; a fetch or clone silent for 60 s is killed and refused as `repo sync
    stalled`. `sdlc doctor` reports each forge credential.

    This is the foreground command. Daemonising it is the Epic-30 30.3-001
    LaunchAgent pattern (KeepAlive, standard logs) wrapping this same verb —
    deliberately not built into the controller.
    """
    from sdlc.scheduler import SchedulerConfig, run_queue

    if worker is None and (pool or host is not None or dashboard_url is not None):
        typer.echo(
            "error: --pool, --host and --dashboard-url only apply with --worker NAME", err=True
        )
        raise typer.Exit(code=2)
    profile = None
    if worker is not None:
        from sdlc.queue_worker import detect_worker_profile

        try:
            profile = detect_worker_profile(
                worker, pools=pool, host=host, dashboard_url=dashboard_url
            )
        except ValueError as exc:
            typer.echo(f"error: {exc}", err=True)
            raise typer.Exit(code=2) from exc

    from sdlc.queue_client import QueueClient, open_queue

    store = open_queue()
    if isinstance(store, QueueClient) and worker is None:
        # Without a registered profile the drain would claim by hand-picked job
        # id, bypassing the eligibility match (repos, harness, pins, pools) the
        # fleet queue exists to enforce.
        typer.echo(
            f"error: SDLC_QUEUE_URL points `sdlc queue run` at the fleet queue "
            f"({store.url}); drain it as a worker: `sdlc queue run --worker NAME "
            "--pool POOL` (or unset SDLC_QUEUE_URL, and any .sdlc-queue.yaml / "
            "~/.sdlc-fleet.yaml, to drain the local queue)",
            err=True,
        )
        raise typer.Exit(code=2)
    store.init()

    self_check = None
    if profile is not None:
        from sdlc.worker_selfcheck import run_self_check

        self_check = run_self_check

    result = run_queue(
        store,
        config=SchedulerConfig(
            slots=slots,
            follow=follow,
            poll_seconds=poll_interval,
            approval_poll_seconds=approval_poll_interval,
            self_update=self_update,
            worker=profile,
        ),
        echo=typer.echo,
        # The worker name is the claim holder, so the queue's `worker` column,
        # the lease renewals and the registry row all name the same party.
        identity=profile.name if profile is not None else None,
        self_check=self_check,
    )

    if as_json:
        typer.echo(json.dumps(result.to_dict()))
    else:
        typer.echo(
            f"queue drained: {result.started} started, {result.resumed} resumed, "
            f"{result.reconciled} reconciled, {result.done} done, "
            f"{result.failed} failed, {result.parked} parked"
            + (
                f", {result.paused} rate-limit window"
                f"{'s' if result.paused != 1 else ''} waited out"
                if result.paused
                else ""
            )
            + (" (interrupted)" if result.interrupted else "")
        )
    if result.interrupted:
        # 130 is the conventional "terminated by SIGINT" status, so a wrapper
        # (a LaunchAgent, a shell loop) can tell an operator Ctrl-C from a real
        # failure.
        raise typer.Exit(code=130)
    if result.restart:
        # Story 35.2-004: the controller was reinstalled under this worker. 75
        # (EX_TEMPFAIL, "try again") is the exit the LaunchAgent's KeepAlive
        # turns into a restart on the new code. stderr, so `--json` keeps its
        # payload last on stdout (it carries `"restart": true` already).
        typer.echo(
            "controller reinstalled under this worker — exiting so its supervisor "
            "restarts it on the new code",
            err=True,
        )
        raise typer.Exit(code=75)
    raise typer.Exit(code=1 if result.failed else 0)


@queue_app.command("cancel")
@_queue_errors
def queue_cancel_cmd(
    job_id: int = typer.Argument(..., help="Job id to cancel."),
) -> None:
    """Cancel a `queued`, `parked` or `blocked` job, or ask a `running` one to stop.

    `parked` is the approval wait (Story 32.2-002): cancelling one abandons the
    wait, leaving the change request exactly as it is for a human to finish.

    Story 35.4-003: cancelling a `running` job does not kill anything from
    here — it flags the job on the queue (the fleet's, with `SDLC_QUEUE_URL`
    set, so this works from the XPS). The worker holding it sees the flag on its
    next pass, terminates the run's whole process group (SIGTERM, then SIGKILL)
    and releases the lease; `sdlc queue list` then shows the job `cancelled`.
    Until then it reads `running` with `cancel requested` beneath it. If that
    worker is gone but its run is still alive, nothing else may kill the run: the
    job stays flagged until the run ends, then reads `cancelled` — never resumed.
    """
    from sdlc.queue_client import open_queue

    store = open_queue()
    store.ensure_migrated()
    try:
        store.cancel_job(job_id)
    except QueueError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    job = store.get_job(job_id)
    if job is not None and job.state == "running":
        typer.echo(
            f"cancel requested: job {job_id} — its worker ({job.worker or job.claimed_by}) "
            "stops the run and releases the lease on its next pass"
        )
        raise typer.Exit(code=0)
    typer.echo(f"cancelled: job {job_id}")
    raise typer.Exit(code=0)


@queue_app.command("requeue")
@_queue_errors
def queue_requeue_cmd(
    job_id: int = typer.Argument(..., help="Job id to put back in the queue."),
) -> None:
    """Re-arm a `blocked`, `parked`, `failed` or `cancelled` job for the next drain.

    The exit from the `blocked` park (Story 32.1-002): follow the remedy the job
    carries, then requeue it — its frozen options, priority, kind and scope are
    kept, so nothing has to be retyped. A job that already opened a run returns
    to `running` with an expired lease so the next `sdlc queue run` **resumes**
    it rather than restarting it from scratch. Refuses a `running` job.

    A `parked` job (Story 32.2-002) is normally left alone — the queue resumes
    it by itself once its change request is approved. Requeue one only to force
    that resume now, without waiting for the next poll.

    Also the exit from a `needs_attention` budget park: the resumed job gets a
    fresh wall clock (it is measured per launch) and one more class allowance of
    fix rounds counted from the spend the breaker banked, so it makes real
    progress rather than being stopped again on its first poll — and the breaker
    still fires an allowance later if it is still thrashing.
    """
    from sdlc.queue_client import open_queue

    store = open_queue()
    store.ensure_migrated()
    try:
        store.requeue_job(job_id)
    except QueueError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    job = store.get_job(job_id)
    tail = " (will resume its run)" if job is not None and job.run_id else ""
    typer.echo(f"requeued: job {job_id}{tail}")
    raise typer.Exit(code=0)


@queue_app.command("unpause")
@_queue_errors
def queue_unpause_cmd(
    dry_run: bool = typer.Option(
        False, "--dry-run", help="List what would be cleared; write nothing."
    ),
    pool: str | None = typer.Option(
        None,
        "--pool",
        help="Resume only this subscription pool (e.g. claude-shared); the others stay paused.",
    ),
) -> None:
    """Declare the rate-limit window reset: clear the pause, re-arm parked runs.

    Story 32.2-003. For after you reset the Max usage limit or switched
    subscription. Clears the queue's shared `paused_until` and, for every run on
    the host parked `RATE_LIMITED` (found through the registry, across every
    repo), drops its persisted reset epoch and re-arms its `RATE_LIMITED`
    stories — so the next `sdlc queue run` (a live one picks it up within one
    poll) or `sdlc resume` dispatches at once, with no wait and no probe.

    You are trusted: if the window is in fact still closed, the next dispatch
    re-parks the run with a fresh reset and the queue re-pauses — once. Each
    clear is audited on the queue (reason `operator`) and in every touched
    ledger. Nothing paused or parked exits 0 with "nothing to clear".

    Story 35.2-003: on a fleet queue each subscription pool has its own window.
    `--pool NAME` resumes just that pool — from any machine, against the fleet
    queue — and re-arms only this host's runs that spend from it; without it
    every pool resumes. Fleet clears are not written to the audit table, which
    lives in the queue service's `queue.db`.
    """
    from sdlc.queue_client import open_queue
    from sdlc.registry import Registry
    from sdlc.unpause import clear_rate_limit

    result = clear_rate_limit(open_queue(), Registry(), pool=pool, dry_run=dry_run)
    if result.nothing_to_clear:
        typer.echo("nothing to clear")
        raise typer.Exit(code=0)
    verb = "would clear" if dry_run else "cleared"
    for paused in result.pauses:
        detail = f" · {paused.reason}" if paused.reason else ""
        label = f" ({paused.pool})" if paused.pool else ""
        typer.echo(f"{verb} queue pause{label} until {paused.paused_until}{detail}")
    for run in result.runs:
        stories = ", ".join(run.stories) or "no stories"
        typer.echo(
            f"{verb} run {run.run_id[:8]} ({Path(run.repo).name}): "
            f"reset epoch {run.reset_at}; re-armed {stories}"
        )
    raise typer.Exit(code=0)


@queue_app.command("prioritise")
@_queue_errors
def queue_prioritise_cmd(
    job_id: int = typer.Argument(..., help="Job id to reprioritise."),
    priority_class: str = typer.Argument(..., help="low|normal|high|urgent"),
) -> None:
    """Reorder a job by changing its priority class.

    The class carries the job's budget (max fix rounds, wall-clock cap), so a
    move re-stamps it — a job promoted to `urgent` is held to `urgent`'s
    ceiling from then on, not the one it was enqueued with. Re-stamping is also
    how `SDLC_QUEUE_MAX_FIX_ROUNDS` / `SDLC_QUEUE_WALL_CLOCK_MINUTES` reach a
    job that is already enqueued: they are read here and at `sdlc queue add`,
    never at `sdlc queue run`.

    The rounds a job has already burned are not erased by the move — a class
    change reprices the work, it does not forgive the spend.
    """
    from sdlc.queue_client import open_queue

    store = open_queue()
    store.ensure_migrated()
    try:
        store.prioritise_job(job_id, priority_class)
    except QueueError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    typer.echo(f"prioritised: job {job_id} -> {priority_class}")
    raise typer.Exit(code=0)


# The help's `\\[` escapes stop Rich markup swallowing the `[optional]` API fields.
@queue_app.command("serve")
def queue_serve_cmd(
    bind: str = typer.Option(
        ...,
        "--bind",
        help="<ip>:<port> to listen on — a tailnet address (100.64.0.0/10, "
        "fd7a:115c:a1e0::/48) or loopback, e.g. 100.101.102.103:8790. "
        "Wildcards, LAN/public addresses and hostnames are refused.",
    ),
    allow: list[str] = typer.Option(
        [],
        "--allow",
        help="Tailscale login name allowed to call the API, repeatable "
        "(also read, comma-separated, from $SDLC_QUEUE_ALLOW).",
    ),
) -> None:
    """Serve the host queue to the tailnet over HTTP (Story 35.1-001).

    One queue, reachable from every machine on the tailnet: a job enqueued
    anywhere can be claimed anywhere. The service is a thin front on the same
    `queue.db` (`SDLC_QUEUE_PATH`) every other `sdlc queue` verb uses, and every
    route maps one-to-one onto the `QueueStore` method of the same name,
    returning the `JobRecord` JSON `sdlc queue list --json` emits.

    \b
    API (JSON bodies; errors are {"error": "..."}):
      GET    /health                 {ok, controller_version} — `sdlc doctor`
      GET    /jobs[?repo=PATH]       {pause, pauses, jobs} — `queue list --json`
      POST   /jobs                   add: repo, kind, scope, \\[priority, options,
                                     labels, host, pool, requirements, issues] -> 201
      POST   /jobs/claim             worker, \\[lease_seconds, host, pools]
                                     -> job, or 204 when nothing is claimable
      POST   /workers                register or heartbeat: worker, host, \\[pools,
                                     harnesses, sandbox, repos, slots, slots_free,
                                     forges, platform]
                                     -> a claim by a registered worker is matched
                                     on these (see `queue run --worker`)
      GET    /workers                {workers} with an `online` flag each
      PUT    /runs                   a build pushes its run record (the registry.json
                                     fields + worker + phase) on start, on each phase
                                     change and on finish; a worker pushes its runs'
                                     rows the same way
      GET    /runs                   {runs}: each with its worker's `worker_online`
                                     (the XPS dashboard's fleet view)
      POST   /jobs/{id}/renew        worker, \\[lease_seconds]
      POST   /jobs/{id}/release      worker, \\[reason]
      POST   /jobs/{id}/finish       state, \\[reason, worker]
      POST   /jobs/{id}/cancel
      POST   /jobs/{id}/requeue
      POST   /jobs/{id}/prioritise   priority
      POST   /pause                  until, \\[reason, run_id, repo, source, pool]
      DELETE /pause[?pool=P]         one pool's window, or every window
      GET    /pause                  {pauses}: every recorded window, elapsed ones
                                     too (what a worker announces a resume from)

    The scheduler routes (Story 35.2-005) — what `sdlc queue run --worker`
    drives through the QueueClient, one per store verb; the service's own clock
    judges every lease:
      GET    /workers/{name}         one worker, or 404
      GET    /jobs/claimable[?busy=PATH&fix_busy=PATH]   {jobs} in dispatch order
      POST   /jobs/eligible          worker, job_ids, \\[slots_free] -> {jobs} it may take
      GET    /jobs/expired           {jobs}: running with a lapsed lease
      GET    /jobs/due[?worker=NAME] {jobs}: parked, change request due a re-read —
                                     only those NAME may take back (its own parks)
      GET    /jobs/running-repos[?kind=K&excluding=ID]   {repos}
      GET    /jobs/holds             {holds}: file-overlap holds {job: holder}
      POST   /jobs/{id}/claim        claimed_by, \\[lease_seconds, worker]  (409: lost)
      POST   /jobs/{id}/reclaim      same, for a lapsed lease
      POST   /jobs/{id}/take         same, for a parked job (its parker only)
      POST   /jobs/{id}/park         pr_number, reason, \\[poll_after]
      POST   /jobs/{id}/repark       claimed_by, reason, \\[poll_after]  -> {parked}
      POST   /jobs/{id}/poll         \\[poll_after]
      POST   /jobs/{id}/reason       \\[reason]
      POST   /jobs/{id}/run          run_id
      POST   /jobs/{id}/sync         repo, sha
      POST   /jobs/{id}/files        paths
      POST   /jobs/{id}/fix-rounds   rounds
      POST   /jobs/{id}/restart      reason
      POST   /pause/probed           \\[pool]
    404 unknown job/route · 400 bad input · 409 not the claim holder or state
    refuses the move · 403 refused identity or a browser · 415 a body that is
    not Content-Type: application/json.

    Bind rules: the service never binds 0.0.0.0 (or `::`); `--bind` must be a
    tailnet IP or loopback, and the same check runs again inside the server.

    Identity model: a request is served only when (1) its peer address is on
    the tailnet, and (2) either it carries `Authorization: Bearer
    $SDLC_QUEUE_TOKEN` (the shared-secret fallback for a host without the
    Tailscale CLI) or `tailscale whois --json <peer-ip>` names a login in the
    allowlist (`--allow`). Anything else is refused with 403 and logged. Whois
    answers are cached per peer IP for a minute; a failing whois admits
    nobody. With no allowlist and no token the service will not start. On a
    loopback bind (local development) the peer gate admits loopback instead
    of the tailnet; whois cannot vouch for a loopback peer, so it needs the
    token and will not start without one.

    Browser-originated requests are refused (403) whatever the identity: any
    request carrying an `Origin` header, which browsers attach to every POST
    and DELETE and curl/urllib never send. Whois names a machine, not a
    program, so this keeps a web page from spending the host's identity.
    """
    import ipaddress
    import logging
    import os

    from sdlc.queue import QueueStore, default_queue_path
    from sdlc.queue_server import (
        LOOPBACK_NETWORKS,
        TAILNET_NETWORKS,
        AccessPolicy,
        BindError,
        parse_bind,
        serve,
    )

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    allowed = [*allow, *os.environ.get("SDLC_QUEUE_ALLOW", "").split(",")]
    try:
        host, port = parse_bind(bind)
        # A loopback socket is reachable only from this host, so its peers are
        # loopback; gating them on the tailnet ranges would refuse every call.
        loopback = ipaddress.ip_address(host).is_loopback
        token = os.environ.get("SDLC_QUEUE_TOKEN")
        policy = AccessPolicy(
            allow=allowed,
            token=token,
            networks=LOOPBACK_NETWORKS if loopback else TAILNET_NETWORKS,
        )
        if loopback and not token:
            # An allowlist alone would start a server that refuses every call.
            raise ValueError(
                "a loopback --bind needs SDLC_QUEUE_TOKEN: tailscale whois "
                "cannot vouch for a loopback peer"
            )
    except (BindError, ValueError) as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    try:
        serve(QueueStore(default_queue_path()), policy, host, port)
    except OSError as exc:  # address in use, tailnet address not up, ...
        typer.echo(f"error: cannot serve on {bind}: {exc}", err=True)
        raise typer.Exit(code=2) from exc
    raise typer.Exit(code=0)


if __name__ == "__main__":
    app()
