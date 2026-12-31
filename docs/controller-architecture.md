<!-- ABOUTME: Architecture of the external sdlc controller and the build state machine. -->
<!-- ABOUTME: Story 7.3-001 — documents the port of build-stories out of the skill. -->

# Controller Architecture (Epic-07)

The `sdlc` controller (`controller/`) owns the autonomous-SDLC state machine.
Before Epic-07 the orchestration lived inside the `build-stories` skill prompt,
which meant an LLM interpreted the control flow. Story 7.3-001 ports that
control flow into deterministic Python. The skill is now a thin wrapper that
shells out to `sdlc build $ARGUMENTS`.

## Module map

| Module | Responsibility |
|--------|----------------|
| `sdlc/cli.py` | Typer entry point. `build` parses args and drives `run_build`. |
| `sdlc/build.py` | The state machine: options, `Ledger`, preflight, prompts, `run_build`. |
| `sdlc/cohort.py` | Pure dependency-cohort scheduling + `--limit` truncation. |
| `sdlc/dispatch.py` | The agent-dispatch boundary — shells out, validates output. |
| `sdlc/parsers.py` | Pluggable per-harness output parsers — interpret an agent's stdout into a validated `AgentResult`, registered by id (Story 20.1-002). |
| `sdlc/harness.py` | Config-driven harness registry — declares each agent harness (claude, codex, …) and how to invoke it (Story 20.1-001); `dispatch_on_harness` runs an agent on a resolved harness (Story 20.3-001). |
| `sdlc/capability.py` | Harness capability resolution, optional CLI probe, and the preflight mode decision (Story 20.5-001). |
| `sdlc/degradation.py` | Centralized degradation matrix — maps capability gaps to safe fallbacks (parallel→serial, usage "unavailable", rate-limit skipped) (Story 20.5-002). |
| `sdlc/role_routing.py` | Per-role harness routing — maps build/coverage/review/merge/docs to harnesses, fails fast on unknown/disabled (Story 20.2-001). |
| `sdlc/change_class.py` | Deterministic change-class detection — classifies a built diff as `docs-only` vs `code` from `git diff --name-only`, so docs-only `build-stories` skip the coverage dispatch and the adversarial slot (Story 27.2-001) and docs-only `sdlc fix` runs skip coverage + the E2E gate (Story 27.2-003). |
| `sdlc/portability.py` | The in-process-agent boundary — cross-harness vs Claude-only skills, with a fail-fast guard pointing at the boundary doc (Story 20.6-002). |
| `sdlc/discovery.py` | Reads stories from the markdown epic files into the queue. |
| `sdlc/contracts.py` | JSON-schema parse + validation (Story 7.2-001). |
| `sdlc/ledger_view.py` | DB-path resolution + markdown render hook. |
| `sdlc/resume.py` | Crash-resume: derives each story's resume point from the ledger and re-enters the loop (Story 10.1-001). |
| `sdlc/status.py` | Read-side `state` helpers — a greppable state-machine dump (Story 10.1-001). |
| `sdlc/rollback.py` | Returns a run to a prior checkpoint by resetting the later stories (Story 10.2-001). |
| `sdlc/reconcile.py` | Verifies parked stories against `origin/main` and recomputes the run terminal — shared by close-out and `sdlc reconcile` (Stories 12.3-001/12.3-002). |
| `sdlc/usage_reconcile.py` | Ledger-vs-logs usage reconciliation — re-derives per-stage token/cost usage from the session transcripts, backfills the correct attempt row, and scores the agreement rate (Story 28.1-001). |
| `sdlc/model_backfill.py` | Per-stage model attribution — backfills historical `stages.model` NULLs from the session transcripts' `modelUsage` and scores model coverage for `sdlc doctor` (Story 28.1-002). |
| `sdlc/predictor.py` | Per-story cost + rework predictor — a crude, inspectable model (cohort means keyed on the discovery features, nudged by them) trained on the ledger's own reconciled history, plus the prediction-quality metrics (Story 28.2-002). |
| `sdlc/registry.py` | Host-level run registry — a cross-repo discovery cache for `sdlc runs`/dashboard (Story 11.2-001). |
| `sdlc/supersede.py` | Retires the stopped registry records a newer run's scope covers (Story 35.5-012). |
| `sdlc/install_guard.py` | Parks a direct run's stories `NEEDS_ATTENTION` when the controller is reinstalled under it: eager imports at start, an install marker checked at stage boundaries (issue #944). |
| `sdlc/queue.py` | Host-level development queue — SQLite/WAL job store `sdlc build/fix --enqueue` write to and `sdlc queue list\|add\|cancel\|requeue\|prioritise\|unpause` manage (Story 32.1-001); also holds the approval park (`parked`, `pr_number`, `poll_after` — Story 32.2-002), the one host-level rate-limit pause every repo shares (Story 32.2-001), and the queue's pure policy: priority classes, per-class budgets, and repo-scoped file-overlap serialisation (Story 32.3-001). |
| `sdlc/scheduler.py` | The `sdlc queue run` drain loop — leased claims over `queue.py`, per-repo exclusivity, a host-wide agent-slot cap, reclaim-and-resume for a killed scheduler (Story 32.1-002), the approval park + auto-resume (Story 32.2-002), one shared rate-limit window discovered and waited out once (Story 32.2-001), and the per-job budget breaker (Story 32.3-001). |
| `sdlc/queue_client.py` | `QueueClient` (the `QueueBackend` verbs over HTTP), the `SDLC_QUEUE_URL` / `.sdlc-queue.yaml` / `~/.sdlc-fleet.yaml` switch and the `open_queue()` factory every queue consumer opens its store through (Story 35.1-002). |
| `sdlc/queue_server.py` | `sdlc queue serve` — the queue store behind a tailnet-only HTTP API (stdlib `ThreadingHTTPServer`): one route per `QueueStore` verb, a bind that refuses wildcards, and the `tailscale whois` identity gate (Story 35.1-001); plus the worker registry routes (Story 35.2-001). |
| `sdlc/queue_worker.py` | What a fleet worker advertises — `WorkerProfile` and `detect_worker_profile`: host, declared pools, harnesses whose CLI answers, the container runtime, and the git clones under `~/Work` (Story 35.2-001); `prepare_repo`, the pre-dispatch clone sync (Story 35.2-002). |
| `sdlc/approval.py` | Read-only change-request approval probe — "is PR #N approved / merged / closed?" behind the queue's park (Story 32.2-002). |
| `sdlc/clean.py` | Safe workspace garbage collection — dry-run-by-default reclamation of orphan worktrees, merged branches, and stale transcript logs, registry/pid-aware (Story 15.3-001). |
| `sdlc/doctor.py` | Read-side health-check across install/ledger/runs/config/deps — powers `sdlc doctor` (Story 15.1-001). |

## The state machine

```
preflight ─▶ discovery ─▶ cohorts ─▶ for each story:
                                        build ─▶ coverage ─▶ review ─▶ merge
                                          │         │          │        │
                                          └─────────┴──────────┴────────┘
                                                     ▼ (on failure)
                                                  bugfix loop  (max 2 attempts)
```

1. **Preflight** — `default_preflight` shells out to the detected test command
   (`uv run pytest`, `npm test`, `make test`, or `bats test/`). A red suite
   stops the run before any agent is dispatched (skip with `--skip-preflight`).

   **Preflight is a run phase (Story 35.4-005).** Once the guards that need no
   run have passed (dry-run, undenied host-auth, forge declaration, dirty tree,
   parked conflicts), `sdlc build` / `sdlc fix` / `sdlc fix all` open the run —
   ledger row, local registry record and, on a fleet, the pushed fleet record —
   *then* run the gate as the run's first phase. The run reads `IN_PROGRESS` with
   `phase: preflight`, and the dashboard header (and `sdlc status`) show
   `preflight: running (<command>, <elapsed>)` live, then
   `preflight: passed (<duration>)`; the run id, registry record and counts are
   the same ones the rest of the pipeline carries. A red or timed-out gate — or
   a test command that cannot start on this host (`PRE_FLIGHT_RED … could not
   start`) — stamps the run `FAILED` with the `PRE_FLIGHT_RED` /
   `PRE_FLIGHT_TIMEOUT` line (and the command) as an `error` event, finishes its
   registry and fleet records `FAILED`, finishes the fleet job `failed` with that
   reason (a run that opened and finished between two scheduler polls is linked
   to its job when the job's process is reaped: the record of the job's repo
   with that pid that started after the launch, so the job no longer reads
   `run status 1`), and
   sends it to Telegram — it no longer leaves *no* run at all. `sdlc resume` of a
   build or single-issue fix run whose gate never passed re-runs the gate
   (nothing was dispatched) rather than skipping it — whether the run was
   interrupted in preflight or came back red and was closed `FAILED`, which
   `sdlc resume --run <id>` (the "failed with resumable stories" hint) and a
   fleet reclaim both resume; a red re-run exits with `PRE_FLIGHT_FAILURE`. A
   resumed fix re-applies `sdlc fix`'s stop conditions before its gate: an issue
   closed, labelled `wontfix` or reassigned since the run died stops the resume,
   and an interrupted run is closed `ABORTED` (a red one stays `FAILED`).
   Starting the scope afresh instead — `sdlc build` / `sdlc fix` / `sdlc fix all`
   of the same scope — supersedes a run whose gate never passed, whether it died
   in its gate or came back red and was closed `FAILED`: once the registry shows
   its process gone, the fresh run closes it `ABORTED` (nothing was dispatched;
   a red one keeps its `PRE_FLIGHT_*` reason), so a later bare `sdlc resume`
   cannot pick it — nor its "failed with resumable stories" hint name it — and
   build the scope again under the fresh run, and a fleet reclaim of its job
   starts afresh rather than resuming it. A run still alive, one past its gate,
   or one of another scope is left alone. An
   `sdlc fix all` / `next` batch has no resume path (`resume_fix` takes only an
   `issue-<N>` scope, and the epic resume cannot rebuild an issue queue), so a
   batch whose gate never passed is not resumed at all: `sdlc resume` refuses it
   and its hint never names it, and a fleet reclaim restarts the job as a fresh
   `sdlc fix` — exactly as when the gate ran before the run existed. A batch
   interrupted in the gate (left `IN_PROGRESS`) is closed `ABORTED` by that
   refusal or reclaim — or by a fresh batch of its scope, as above — so it does
   not stay the run a bare `sdlc resume` picks ahead of an older interrupted
   build; a red one stays `FAILED` until a fresh batch of its scope supersedes it.
   `sdlc build` opens the phase before its live tier-model probe
   (Story 34.1-002), which is part of preflight, but runs the gate itself only
   after the run's routing, config and story rows are recorded — the state a
   resume of a run interrupted in the gate replays.

   `status_snapshot` carries `run.phase` (`preflight` | `stories` | `closing`;
   none unless the run is `IN_PROGRESS`, so a finished or `RATE_LIMITED` run has
   none) and `run.preflight` (`state`, `command`,
   `duration_seconds`, `reason`), both derived from the ledger's `preflight`
   events. A gate with no outcome on a run that is no longer `IN_PROGRESS` (one
   superseded, or a batch closed `ABORTED`) is `state: interrupted` with no
   duration, and the header and `sdlc status` read `preflight: interrupted` —
   never a `running` gate whose elapsed keeps counting. `/api/runs` and `sdlc runs --json` rows carry the live `phase` read from the run's ledger, and the fleet record's `phase` is
   refreshed on each worker heartbeat, so the runs sidebar names a remote run's
   worker *and* its phase.
   The whole command is bounded by `--preflight-timeout` (default 1800s), and when
   the project ships `pytest-timeout` the detected pytest command also gets a
   per-test bound (`--timeout=60 --timeout-method=thread`, `PER_TEST_TIMEOUT`) so
   a single hanging agent-added test fails fast instead of stalling the suite
   until the whole-command timeout (Story 12.1-002).

   **Recursion guard (`SDLC_IN_TEST` sentinel).** `default_preflight` runs the
   test command with `SDLC_IN_TEST=1` exported into the *child* environment only
   (the parent env is untouched). The guard then blocks **only the side-effecting
   real path**, never unit coverage (AC3):
   - `run_build` short-circuits (returns `BuildResult(skipped_in_test=True)`,
     reported by the verb as an exit-0 note) when `in_test_sentinel()` is true
     **and** it is a real run — i.e. no fake `dispatcher`/`preflight` was injected
     (`dispatcher is None and preflight is None`). Tests that inject a
     `FakeDispatcher`/stub preflight are deliberately exercising orchestration and
     run unblocked, even when the sentinel is set (the controller's own preflight
     case). Dry-run returns before the guard.
   - The `dashboard` verb short-circuits before `serve()` (after `--stop`/
     `--restart`, which only kill a server) so it never binds a socket under the
     sentinel.

   The net effect: a project test that invokes `sdlc build`/`sdlc dashboard` bare
   cannot recurse into real orchestration (pytest-within-pytest) or bind a server
   and hang the parent run, while the controller's own dry-run, arg/scope-error,
   stubbed-`run_build`, and fake-dispatcher tests all still pass with the sentinel
   set (Story 12.1-002).
2. **Discovery** — `discover_queue(scope)` parses `##### Story X.Y-NNN:` headers
   from `docs/stories/epic-*.md`, extracting priority, points, intra-project
   dependencies, and the [predictor features](#predictor-features-and-points-as-metadata-story-282-001).

   **NFR stories (Story 36.1-001).** `### Story NFR-<AREA>-NNN:` headings in
   `docs/stories/non-functional-requirements.md` (the file generate-epics
   writes) parse the same way, as epic `nfr`. A prose-only NFR file yields no
   stories. The scope `nfr` selects every NFR story; `all` includes them; an
   NFR id is a single-story scope. Story ids match in any case (`nfr-sec-002`)
   but keep their canonical spelling (`NFR-SEC-002`) in the ledger, registry
   and branch names, and a `**Dependencies**:` line may name an NFR id in
   either direction. `find_epic_file` resolves an `NFR-` id to the NFR file, so
   `sdlc reconcile` stamps its `**Status**: Done` line and, when the file has a
   `## NFR Progress` table with a `Status` column, that story's row. `sdlc
   issues init`/`sync` mirror NFR stories like epic stories (labels
   `epic:nfr`, `feature:nfr-<area>`). The generate-epics NFR template writes
   each story's fields (`**Story Points**`, `**Risk Level**`, ...) on their own
   lines, the only form the parser reads (Story 36.2-001);
   `tests/test_nfr_template.py` parses that template, so the two cannot drift.
   A legacy one-line `**Priority**: … · **Story Points**: N` story is still
   found, with its points and risk left missing rather than guessed.

   **Dependencies-line convention (Story 12.5-001).** Edge extraction reads only
   the *leading edge list* of a `**Dependencies**:` line — the run of bare
   `X.Y-NNN` ids before the first parenthetical (`(`), `;`, em/en-dash, or
   sentence-ending period (`_dependency_head`/`_parse_dependency_edges` in
   `discovery.py`). Story ids that appear only in parenthetical or sentence prose
   are **not** edges, and a line that leads with `None`/`N/A`/`TBD` resolves to
   zero dependencies. This stops a benignly-worded rationale (e.g.
   `12.3-001 (reconcile flips it once 12.3-004 lands)`) from minting a phantom
   edge to `12.3-004` and crashing `compute_cohorts` with a false cycle. **Authoring
   rule:** put real edges on the `**Dependencies**:` line as a leading
   comma/whitespace ID list (or `None`); put rationale/sequencing notes either in
   a trailing parenthetical/sentence or on a separate `**Sequencing**:` line — the
   parser ignores ids there, but a genuine intended cycle still fails fast with the
   story-named `compute_cohorts` error.
3. **Scheduling** — `compute_cohorts` groups stories whose dependencies
   are all satisfied (already merged or in an earlier cohort). A cycle is a hard
   `ValueError`, never an infinite loop. Since Story 24.1-001 the cohorts are the
   *display* grouping (the dashboard's wave view, persisted by
   `persist_cohort_structure`) and the serial ordering — they no longer gate
   parallel execution.

   **Continuous ready-queue dispatch (Story 24.1-001, retiring the Epic-17
   cohort barrier).** A `parallel` run (the default) drives stories through a
   bounded `ThreadPoolExecutor` — at most `effective_concurrency(opts)` at once
   (default **5**, set with `--concurrency=N`). Work is I/O-bound on the agent
   subprocesses, so threads suffice (the same model `adversarial.py` uses).
   `_dispatch_ready_queue` maintains a ready set (deps ⊆ done) plus an in-flight
   set and submits a story the moment its *own* dependencies are `DONE` (or
   absent from the queue), regardless of which wave it sits in — readiness is
   recomputed on every completion, so a ready story never idles behind an
   unrelated slow or human-gated sibling in the same cohort (previously
   `_dispatch_cohort` was a **barrier** that waited for the whole wave). The
   dependency-block check still runs **before** a story is submitted — a story
   whose dependency did not cleanly finish is marked `BLOCKED` (transitively)
   and never dispatched; one whose dependency is still pending/in-flight is
   *held* and re-evaluated — and a worker that raises mid-flight is captured
   (failure isolation): its story is recorded `FAILED` while its peers run to
   completion. When the ready set outnumbers free workers, ties break by
   **ascending story id**, and outcomes are applied on the scheduler thread in
   ascending story id per completion batch, so the schedule stays deterministic
   regardless of which worker finished first. A run-level pause (cost gate,
   rate-limit park) halts new submissions while in-flight workers drain.
   `--sequential` (or `--concurrency=1`) forces an effective cap of **1**,
   taking a separate, byte-for-byte-unchanged serial path: stories run one at a
   time in cohort order, the budget gate is re-checked before every story and a
   cost-gate/rate-limit park breaks the loop, exactly as before. The budget gate
   on the parallel path is re-checked before **each submission** (the scheduler
   thread owns dispatch, so the continuous path affords the per-story check the
   barrier could not interleave). `resume` mirrors the same scheduler — it
   rebuilds the ready set from the ledger-derived plan, treats a dependency as
   blocking only once it is *resolved in this run* (the seeded ledger status is
   stale for a dependency the resume re-enters, e.g. a FAILED retry — a
   dependent holds for the retry's fresh outcome instead of being pre-judged
   `BLOCKED`), and adds `NEEDS_ATTENTION` to its blocking set so a dependency
   parked mid-run resolves its dependents `BLOCKED` rather than holding them
   forever — and honours the persisted (or `--concurrency`-overridden) worker
   cap. Concurrent ledger writes
   are kept safe by the WAL + `busy_timeout` work in Story 17.1-002 (see
   *Concurrency-safe writes* below).
4. **Per-story execution** — each story walks `build → coverage → review →
   merge` (coverage is skipped under `--skip-coverage`). Each stage dispatches
   an agent and the response is validated against its schema *before* the next
   stage runs.

   **Docs-only gate skip (Story 27.2-001).** After the build stage the
   controller classifies the story's change class deterministically —
   `git diff --name-only` on the committed `feature/<id>` branch (never the
   agent's self-report), matched against the docs patterns (`**/*.md`,
   `docs/**`, plus an additive per-repo allowlist in `.sdlc-change-class.yaml`
   under a `docs_patterns:` key, mirroring the `.sdlc-risk-config.yaml`
   convention). A `docs-only` story skips the **coverage dispatch** — the
   controller pushes the branch and opens the PR/MR itself via the host
   adapter, and records the stage as `SKIPPED` with `failure_category`
   `docs-only` (the skip_reason shown by `sdlc status`/the dashboard — never
   displayed as a passed gate) — and skips the **adversarial review slot**
   (when the review role is routed to an adversarial-reviewer harness, the
   review collapses to the built-in default reviewer instead). The
   non-adversarial review and the merge still run unchanged. Everything is
   conservative: any non-docs file, an empty/unreadable diff, a malformed
   allowlist, or a failed deterministic PR open falls back to the full gate
   chain — a broken lookup can only ever run *more* gates, not fewer.

   **Coverage pre-check + controller-owned PR creation (Story 27.3-001).**
   Before dispatching the coverage agent on a *code* story, the controller
   runs the project's own test + coverage command deterministically in the
   story worktree (`sdlc/coverage_precheck.py`, reusing the same per-repo
   command detection as the preflight; only pytest + pytest-cov repos are
   instrumentable). Tests green **and** changed-file coverage ≥ the threshold
   (default 90%, unchanged) means there is no gap to fill: the coverage
   dispatch is skipped — recorded `SKIPPED` with `failure_category`
   `coverage-pre-check`, never a passed gate — and the controller pushes the
   branch and opens the PR/MR itself. A red suite or a gap dispatches the
   agent exactly as before, with the measured numbers injected into its
   prompt; an unmeasurable repo (gate script/npm/make, no pytest-cov) is
   *inconclusive* and also dispatches as before. On every coverage path the
   change request is now opened by deterministic controller code via the host
   adapter — the coverage agent commits locally and never runs
   `git push`/`gh pr create`; if the deterministic open fails after a
   dispatched gate, the story parks `NEEDS_ATTENTION` with the branch
   preserved rather than advancing without a change request.

   **Fix-issue mirror (Story 27.2-003).** `sdlc fix` applies the same tiering
   from the same shared docs-pattern list (`sdlc/change_class.py`, never a
   forked copy): after the build stage it classifies the `feature/issue-<N>`
   diff against `origin/main`, and a `docs-only` fix skips the **coverage
   dispatch** (Phase 5) — the controller pushes the branch and opens the PR
   itself with `Closes #<N>` in the body — and the advisory **E2E warn-gate**
   (Phase 7, only when `--e2e-gate=warn` is set); both are recorded as `SKIPPED`
   with `failure_category` `docs-only`. The review (Phase 6) and the merge run
   unchanged, and every failure mode falls back to the full chain identically.

   **Branch isolation (Story 12.4-001).** The build prompt
   (`render_build_prompt`) cuts the story branch from a freshly-fetched remote
   base — `git fetch origin && git checkout -b feature/<id> origin/main` — not
   the base-less `git checkout -b feature/<id>`. In a real `parallel` run each
   story now builds in its **own git worktree** (see *Per-story worktree
   isolation* below), so concurrent agents no longer share a working dir; a
   `--sequential` run keeps the shared root for back-compat. The merge agent only
   returns HEAD to `main` on its **success** path; on a parked/blocked/conflict
   path it leaves
   the working dir on the story's feature branch. A base-less checkout would then
   stack the next story on that leftover branch, so a later successful merge would
   transitively land the earlier (parked) story's commits on `main` — leaving the
   ledger out of sync with reality. To close the gap on both ends, `run_build` and
   `run_resume` call `_reposition_head(root)` between stories (real runs only —
   injected fakes skip it, like the close-out reconcile guard): it lands HEAD on
   the **local** base branch (`main`/`master`) — stripping the `origin/` prefix
   `_base_ref` yields so the working dir ends on a branch, not detached at
   `origin/main` — regardless of where the merge agent left it. Repositioning is
   best-effort and **never** deletes a
   feature branch or its commits (R10): committed-but-unmerged work on a parked
   branch is preserved. The deliberate tension this accepts: branch-from-`main`
   means a genuinely-incomplete story now FAILS honestly instead of silently
   shipping, and close-out reconciliation (step 9) is what still rescues work that
   *truly* landed.

   **Story-section injection (Story 27.3-002).** The build and coverage prompts
   embed the story's own epic section under a `## Story Specification` block —
   captured verbatim by the discovery parser (`parse_epic_file`, header line
   through the line before the next heading) and carried on `Story.section` —
   replacing the "Read the epic file and find the story" instruction, so the
   agent stops burning turns re-reading and searching the full epic. A section
   over `STORY_SECTION_MAX_CHARS` (8k chars), or an empty one (synthesized
   fix-issue stories), falls back to the read-it-yourself instruction — a
   truncated spec is never injected.
5. **Envelope re-ask** — a stage that exits cleanly but omits or malforms its
   `<<<RESULT_JSON>>>` block (a `ContractError`) usually means the agent did good
   work and failed only to wrap it. Before any heavier recovery, the controller
   issues a bounded **envelope-only re-ask** (`render_envelope_reask_prompt` →
   `_reask_envelope`): it re-prompts the *same* stage agent to inspect the branch
   it already built and emit just the result block — explicitly **not** to redo
   the work or create new commits (R10). On a schema-valid, success-reporting
   reply the stage is marked DONE and the run proceeds exactly as if the agent
   had emitted the block the first time. The attempt is recorded as a `reask`
   stage row and logged to the ledger `events` (Story 12.1-001).
6. **Bugfix loop** — a stage failure (agent FAILED status, dispatch error, or
   **schema-invalid output**), or an envelope re-ask that still fails, routes to
   the bugfix agent. A fix is confirmed only when `fix_status == FIXED` and
   `tests_passing` is true; the stage is then retried. Bounded to
   `MAX_BUGFIX_ATTEMPTS` (2) per story. Only once this bounded recovery is
   exhausted is the story parked: `NEEDS_ATTENTION` when committed work exists on
   `feature/<story>` (preserved for manual push/MR, R10), otherwise `FAILED`
   (`_exhausted_status`).

   **Committed recovery work is pushed first (Story 35.5-001).** A round that
   reports `FIXED` with `tests_passing` false but committed to `feature/<story>`
   is pushed (`_push_story_branch`, force-with-lease on the pre-round sha) and
   logged `bugfix commit <sha> pushed to feature/<story>; CI adjudicates`. With
   CI config and a PR the pipeline is polled through the merge CI-gate seam (same
   grace, same cap): green counts as `tests_passing`, red buys one more round
   while the budget lasts. With no CI or no PR yet the worker's local verdict
   stays authoritative. `baseline_failures` (tests that also fail on the base
   branch) are excluded from that verdict. When recovery is exhausted at any
   stage with commits not on `origin`, `_exhausted_status` pushes them first and
   parks `NEEDS_ATTENTION` for every failure `kind` — `FAILED` is reserved for a
   round that produced no commit. Worktree teardown does the same: unpushed
   commits are pushed, or on a rejected push the worktree is kept and the sha
   logged (*preserved* means on the remote). A parked story's row in
   `sdlc status` and the dashboards (including the fleet view, which relays the
   worker's snapshot) reads `fix pushed · awaiting CI` / `· CI red` with the sha
   and PR (`status_detail`).

   **Parked for a decision (Story 26.2-003).** A bugfix round that reports a
   review finding `needs_decision` is not a fix and is not retried. The finding
   is right, but this story cannot fix it. `_park_for_decision` pushes any
   unpushed commits and parks the story `NEEDS_ATTENTION` at once. Its
   `status_detail` reads `needs decision · <finding>: <reasoning>`. The queue
   job's reason carries the same text (`ledger_decision_park`).

   **A merge round that only re-ran CI re-checks the gate (Story 35.5-007).** A
   merge-stage bugfix round that leaves `feature/<story>` where it was (the
   agent re-ran a timed-out or cancelled job) is not written off as exhausted:
   the controller re-polls the merge CI gate (`_run_merge_ci_gate`, same grace,
   same cap) on the same head. Green retries the merge stage; red only on the
   high-risk approval gate (`risk:high` without `risk-approved`) parks
   `AWAITING_APPROVAL` with no further rounds; red on any other check hands that
   check's name to the next round, or runs the exhausted path once the budget is
   spent; a cap that lapses with checks still running parks `NEEDS_ATTENTION`
   reading `CI re-run · awaiting CI` with the sha and PR, never `DONE`. A round
   that committed is unchanged (CI adjudicates its pushed fix, above).

   **Awaiting human approval (Story 12.3-003).** A merge blocked *only* by the
   high-risk human-approval gate — a PR carrying `risk:high` (from `risk_gate.py`
   / `.github/workflows/risk-gate.yml`) with no `risk-approved` label or
   `risk-approver` review — is **not** a fixable failure: the bugfix loop cannot
   self-approve and would only exhaust into `FAILED`, misreporting a run that is
   honestly awaiting FX. The merge `merge_status` enum stays `MERGED|FAILED|SKIPPED`
   (re-enumerating it is a non-goal); the block is surfaced **additively** — the
   merge agent sets a documented `block_reason` field (extra properties are
   allowed) and/or names the marker in free text, which `_merge_awaiting_approval`
   recognizes and `_dispatch_stage` tags `kind="awaiting_approval"`. The schema's
   `merge_sha`/`merged_at` are required to be non-empty only when
   `merge_status == MERGED` (`if/then`), so a real blocked response — which has no
   SHA — passes validation and reaches this classification instead of being
   rejected as a contract error first. `_run_story`
   short-circuits that kind to `AWAITING_APPROVAL` **before** the bugfix loop,
   preserving the committed work and open PR (R10). Reconciliation
   (`reconcile_run`) flips the story to `DONE` once FX approves and the PR
   merges. `AWAITING_APPROVAL` is orthogonal to epic-14's `PAUSED`/`RATE_LIMITED`
   (waiting on a *person* vs. waiting on *time*); none of these is `FAILED`.

   **Deterministic gate-block recognition (Story 25.1-001).** The agent-text
   detection above is advisory and proved path-dependent: on the epic-23 resume
   (run `0541804d`) the gate check was already concluded red when the merge
   stage re-entered, so the pre-dispatch merge CI gate (Story 23.2-002) blocked
   with `kind="ci-gate"` before any merge agent could emit `block_reason` — the
   story burned the bugfix loop and read `FAILED`. Any merge failure not
   already tagged `awaiting_approval` is therefore deterministically re-checked
   against the change request itself (`_merge_gate_only_block` →
   `build_issue.change_request_checks` → the adapter's `cr_checks`, i.e. the
   PR's labels + named check rollup on GitHub / the MR's labels + head-pipeline
   jobs on GitLab). `_gate_only_block` reclassifies to `awaiting_approval` only
   when the CR carries `risk:high` without `risk-approved`, **every** failing
   check is the gate's own check (`High-risk file approval gate` / `risk-gate`),
   and no other check is still pending — so a real conflict, a failing test, or
   a non-gate CI red still routes to the bugfix loop (no false-positive
   parking). Because the re-check runs inside `_run_story`, the shared path for
   `build` and `resume`, a gate-only block parks `AWAITING_APPROVAL` identically
   on both entry points; an unmapped story or any host hiccup reads as "not a
   gate block" and leaves today's routing untouched.
7. **Commit-message lint** — after any **commit-authoring** stage succeeds
   (build, coverage, a confirmed bugfix, and an *envelope-recovered* build/
   coverage stage), the controller lints the HEAD commit of `feature/<story>`
   against the repo's commitlint rules
   (`load_commitlint_config` → `lint_commit_message`) so a non-compliant header
   never reaches a PR and fails the `commit-format` CI job. On a violation it
   issues a bounded **message-only re-ask** (`render_commit_lint_reask_prompt` →
   `_lint_stage_commit`): the *same* stage agent `git commit --amend`s the header
   into a compliant form — explicitly **not** changing code or adding commits
   (R10) — bounded to `MAX_COMMITLINT_REASK` (2), with the re-ask validated
   against that stage's own schema. It is a graceful no-op when the repo has no
   commitlint config, the commit can't be read, or the message is already
   compliant. If the message is **still** non-compliant once the bounded re-asks
   are exhausted, the story is parked `NEEDS_ATTENTION` (the build/coverage
   success gate) rather than advancing a known-non-compliant commit to
   review/merge/PR — committed work is preserved on the branch (R10), upholding
   the epic's "zero commitlint failures reach a PR" guarantee. (The mid-loop
   lint of a *bugfix* commit is best-effort and does not park: that stage is
   about to be retried, and the retry's own success-time lint is the terminal
   gate.) Each attempt is a `commitlint` stage row, logged to the ledger
   `events` (Story 12.2-002).

   **Compliant by construction (Story 12.2-004).** The lint above is the
   backstop, not the first line of defence. The build prompt no longer asks the
   agent to transcribe the (often long, Title-Case) story title as the commit
   subject — which routinely blew `header-max-length`/`subject-case` and made the
   run depend on the re-ask succeeding. Instead every commit-authoring prompt
   (`render_build_prompt` → `feat`, `render_coverage_prompt` → `test`,
   `render_bugfix_prompt` → `fix`) supplies an already-compliant header built by
   `build_commit_header`
   (`commitlint.compliant_subject`): the subject is lower-cased, stripped of a
   trailing period, and trimmed on a word boundary to the `header-max-length`
   budget left after the fixed `type(scope): ` prefix and the `(#<id>)` tag (which
   reconciliation keys off and is always preserved intact). An already-compliant
   subject is left unchanged (idempotent), so the common case passes the gate on
   the first attempt with **no** re-ask dispatched. When a commit-format re-ask
   *is* still needed and its reply omits or malforms the result envelope (e.g. the
   missing `branch_name` of run `7df64f19`), `_lint_stage_commit` routes that
   contract error through the same **envelope-only recovery** as other stages
   (`_reask_envelope`, step 5) rather than dead-ending the story into
   `NEEDS_ATTENTION` — the amend itself usually landed, so the recovered envelope
   lets the re-lint see the now-compliant message. Only when that recovery *also*
   fails is the story parked.
8. **Dependency blocking** — if a dependency ends FAILED/BLOCKED/SKIPPED/
   NEEDS_ATTENTION/AWAITING_APPROVAL, the dependent story is marked BLOCKED and
   never dispatched. These all count as not-done: the dependency's work is
   committed but unmerged (parked for manual push/MR, a commit-message fix, or
   FX's high-risk approval), so a dependent built on top of it would race
   incomplete work.
9. **Close-out reconciliation** — after the dispatch loop and **before** the
   terminal tally, the shared `finalize_run` helper (real runs only — injected
   fakes skip it, like the recursion guard) calls `reconcile.reconcile_run` to
   re-check every parked story against the remote. The in-memory tally can lag
   reality: a PR that merged after a 429, by hand the next morning, or
   transitively as part of a stacked PR leaves a story parked even though its
   work shipped. Reconciliation verifies the truth on `origin/main` and corrects
   the ledger so the run terminal reports DONE instead of a stale
   FAILED/NEEDS_ATTENTION. See
   [Reconciliation](#reconciliation-against-originmain) below.
10. **Run terminal** — the **one** shared `finalize_run` helper (Story 12.3-004,
    in `build.py`) is the single close-out point for both `run_build` and
    `run_resume`: it runs reconciliation (step 9) at one defined point, recomputes
    the counts, logs the finish event, stamps the run terminal via the shared
    `_run_terminal` helper, and finishes the host registry (build path only —
    parameterized). Because both paths route through it, the terminal computation
    and the `AWAITING_APPROVAL` handling can never drift between `build` and
    `resume`. `_run_terminal` maps per-story outcomes to one run terminal: any
    `FAILED`/`BLOCKED` story ⇒ `FAILED`; else any
    `NEEDS_ATTENTION` ⇒ `NEEDS_ATTENTION` (the more-urgent "work is stuck" signal
    wins so a mix never hides it); else any `AWAITING_APPROVAL` ⇒
    `AWAITING_APPROVAL` (Story 12.3-003 — a non-FAILED, non-DONE bucket); else
    `DONE`. The CLI reports an `AWAITING_APPROVAL` run honestly (not a failure)
    but exits non-zero, since FX must still act. `reconcile._compute_terminal`
    mirrors this so a standalone `sdlc reconcile` over a not-yet-approved run
    keeps the `AWAITING_APPROVAL` signal rather than downgrading it.

## Reconciliation against origin/main

`reconcile.reconcile_run(ledger, run_id, root=None, fetch=True)` reconciles a
run's parked stories against the remote and recomputes its terminal. It is the
shared engine behind both automatic close-out (above) and the manual recovery
verb (`sdlc reconcile`, Story 12.3-002 — the counterpart to `resume`/`rollback`).

- **Scope.** Only stories parked `NEEDS_ATTENTION`/`FAILED`/`BLOCKED`/
  `AWAITING_APPROVAL` are candidates; already-`DONE`/`SKIPPED` stories are left
  untouched (no redundant work, no duplicate `merge` row). When no story is
  parkable, it is a no-op and never touches the network.
- **Fetch first, degrade offline.** It runs `git fetch origin` before inspecting
  refs. A fetch failure (offline / no remote) degrades to a **no-op skip** — it
  never raises and never fails an otherwise-good run, because stale local refs
  can't be trusted to reflect what landed.
- **Landing detection** treats a story as landed if **any** signal fires
  (complementary across merge styles, closing the gap that `story_commit_exists`
  — which only counts commits *ahead of* base — cannot):
  - `git merge-base --is-ancestor feature/<id> origin/main` (fast-forward /
    merge-commit landings);
  - `git cherry origin/main feature/<id>` reports nothing left to apply
    (patch-id equivalence — rebase / single-commit squash / transitive-stacked);
  - `gh pr view <pr> --json state` is `MERGED` (PR merged, branch deleted);
  - `origin/main` carries a commit whose message holds the mandated
    `(#<story_id>)` tag (multi-commit squash, where patch-id no longer matches).
- **Effect.** A landed story is set `DONE`, a DONE `merge` stage row is
  recorded/updated (the signal `rollback._story_merged` and `compute_resume_plan`
  key off), and a `source="reconcile"` audit event names the winning signal and
  merge SHA. The run terminal is then recomputed from the reconciled per-story
  statuses.
- **Idempotent.** A re-run over an already-reconciled run produces no status
  flips and no duplicate rows — only a "nothing to reconcile" event.

## Why schema validation is the safety boundary

Every agent returns a `<<<RESULT_JSON>>> … <<<END_RESULT>>>` block. The
controller parses and validates it against the schemas bundled in the `sdlc`
package (`controller/src/sdlc/schemas/`). A missing or
malformed block raises a `ContractError` — the next stage never runs on garbage.
This is the deterministic-control-flow guarantee Epic-07 was created for. Rather
than dead-end such a stage, the state machine first attempts the bounded
envelope re-ask described above (step 5) and then the bugfix loop, so a single
malformed agent message recovers automatically in the common case instead of
stranding otherwise-good work for manual rescue (Story 12.1-001).

## The ledger

`Ledger` writes the Epic-04 SQLite schema (`state/schema.sql`) using stdlib
`sqlite3`. Every stage transition is persisted **before** the next stage begins,
so a crash leaves a resumable state. The DDL is embedded in `build.py` so a
standalone `uv tool install` works with no repo checkout. The markdown
read-model (`docs/stories/.build-progress.md`) is regenerated from the ledger
via `sdlc-state.sh render` when that script is present (best-effort — a render
failure never fails an otherwise-good build).

### Concurrency-safe writes (Story 17.1-002)

The DDL opens the ledger in **WAL** mode (`PRAGMA journal_mode = WAL`), which
allows concurrent readers alongside a single writer. Under a `parallel` run
(Epic-17), several concurrent workers drive `_run_story` on separate threads and
write story/stage/event rows at the same instant, so two writers can contend for
the one WAL write lock. To keep that contention from surfacing as a
"database is locked" error, the write connection (`Ledger._connect`) sets an
**explicit** `busy_timeout` — `LEDGER_BUSY_TIMEOUT_MS` (5000ms), mirrored on the
`sqlite3.connect(timeout=…)` argument — so a contended writer retries internally
for that window and waits the brief lock out rather than failing. It is set
explicitly (not left to Python's implicit `sqlite3.connect` default) so the
guarantee can never be silently dropped by a later change to the connect call,
and is at least as generous as the read connection's 2000ms (`_connect_ro`).
Because each write method runs a single-statement transaction, writers never
hold the lock long, so the timeout is never approached in practice. A
single-threaded (`--sequential` / `--concurrency=1`) run sees identical
behaviour — the same effective timeout it always had.

### Schema migrations (auto-applied at launch)

The schema evolves additively: each `_MIGRATIONS` entry in `build.py` is
`(version, name, table, columns, create_sql)`. Most entries add missing columns
to an existing ledger via `ALTER TABLE`, guarded by `PRAGMA table_info` so a
fresh DB built from the current DDL is a no-op, and record their version in the
`_migrations` table so they run at most once per DB (`_apply_migrations`). An
entry whose `create_sql` is set instead runs a `CREATE TABLE IF NOT EXISTS` to
bring a *whole new table* onto a pre-existing ledger (the column-add path cannot,
since `PRAGMA table_info` is empty for an absent table) — used by Migration 7 for
the Epic-22 `story_inventory` cross-backlog cache. The new-table DDL lives in a
standalone constant (`_STORY_INVENTORY_DDL`) embedded into `_SCHEMA_DDL` *and*
referenced by its migration, so the fresh-create and upgrade paths are identical.
A fresh `build` gets all of this for free — `Ledger.init()` runs the DDL then
`_apply_migrations`.

The read/recovery verbs, however, open the ledger **read-only** (`_connect_ro`),
and a read-only connection cannot `ALTER TABLE`. So a ledger that predates a
migration (e.g. one missing the columns a later entry adds) would otherwise
crash `status`/`state`/`dashboard`/`resume`/`rollback` with a "no such column"
error. `Ledger.ensure_migrated()` (Story 12.2-003) closes that gap: every verb
calls it at launch, **before** any read or write. It is idempotent and:

- **No-op when the DB does not exist** — a read verb against a never-built repo
  reports "no run" and does **not** materialise a spurious empty ledger; migrate
  only an already-present DB.
- **Uses a writable connection up front** — it opens the writable path to run
  `_apply_migrations`; subsequent reads still take the read-only path.
- **Concurrent-launch safe** — a SQLite busy timeout makes a second controller
  wait out the brief writer lock, and `BEGIN IMMEDIATE` takes that lock *before*
  the version check so two launchers cannot both `ALTER` the same column; the
  `_migrations` version guard then makes the loser's pass a no-op.

The dashboard covers both modes: single-`--db` mode migrates the one ledger, and
registry-discovery mode (`sdlc dashboard` with no `--db`) migrates *every*
discovered run's own ledger up front (`_migrate_registry_ledgers`), best-effort
— a missing/corrupt ledger is skipped rather than failing startup, since the
read paths already tolerate an unreachable ledger.

### Predictor features, and points as metadata (Story 28.2-001)

The 2026-07-19 dataset showed story points do **not** predict a story's cost on
this factory's own work: 172 of 193 builds carried one of two point values, so
the label is near-constant and carries almost no signal. Epic-28 replaces it with
features the predictor can actually key on. Discovery extracts three, per story,
from the same `parse_epic_file` pass, and they ride the `Story` record into the
ledger's `stories` table (Migration 13):

| Feature | Column | Extracted from |
|---------|--------|----------------|
| `ac_count` | `ac_count` | Top-level bullets under the story's `**Acceptance Criteria**:` block, up to the next `**Label**:` block or heading. A criterion that wraps onto an indented continuation line stays one criterion. |
| `dep_depth` | `dep_depth` | Longest dependency chain reaching the story, resolved across the epic's graph. `**Dependencies**: None` is depth 0; a dependency on a depth-`d` story is `d + 1`; an edge to a story outside the epic counts as one level. |
| `scope_proxy` | `scope_proxy` | Count of **distinct** path-like inline-code spans in the story's section (`controller/src/sdlc/build.py`, `README.md`, …) — the epic's own statement of how much surface the story touches. A file named twice counts once. |

**Unknown is not zero.** A feature the epic does not state enough to compute is
recorded as `None` / SQL `NULL`, never `0`, so the predictor treats it as
*missing* rather than as a genuinely tiny story. That covers a story with no
acceptance-criteria block, one naming no files, one stating no `**Dependencies**:`
line at all, and — defensively — one sitting on a dependency cycle (discovery
records unknown depth and never raises; a real cycle is still a hard error where
it matters, in `compute_cohorts`).

**Points survive, demoted.** `**Story Points**:` is still parsed, still written
to `Story.points` and the `stories.points` column, and still rendered as the
human-facing `points:N` issue label, the story doc's own line, and the dashboard
size hint. It is a **descriptive scope label**: the machine reads the features
above (and, from Story 28.2-002, the prediction derived from them), not the
label. (Story 28.3-001 retired the last machine reader: the Epic-14
model-escalation threshold now keys on predicted tokens and rework risk, with
points surviving only as the labelled fallback for a disabled / low-confidence
predictor — see the model-routing section.)

**Additive and backward compatible.** The three `Story` fields default to unknown,
so a synthesized story (`fix-issue`, `sdlc runlog`) and every pre-28.2 caller stay
valid unchanged; `Ledger.story_upsert`'s new arguments are keyword-only with
`None` defaults, so existing positional call sites are untouched; and Migration 13
leaves every pre-existing story row — `points` included — exactly as it was, with
NULL (unknown) features. Epic-22/Epic-11 story consumers see only new columns.

### Story inventory: projecting the MD specs (Story 22.1-002)

The `story_inventory` table (Story 22.1-001) is a cross-backlog cache — one row
per story across *every* epic — that the Epic-22 host issue mirror and the
portfolio dashboard both render from. `story_inventory.py` fills it by
projecting the Markdown specs: `parse_inventory_specs()` walks every
`docs/stories/epic-*.md` (the authoritative per-story source; `STORIES.md` is the
epic-level index and carries no per-story spec rows) and parses each
`##### Story N.F-NNN:` block into a `StorySpec` — `story_id`, `epic`/`feature`
(derived from the id: `22.1-002` → epic `22`, feature `22.1`), `title`, `points`,
and `risk` (first word of the `**Risk Level**:` line; a trailing ` — prose` aside
is discarded). It reuses `discovery.py`'s story-header regex so both readers stay
in lock-step on the epic format.

`project_specs(ledger, root)` is **idempotent and field-directional**: it upserts
each spec via `Ledger.inventory_upsert_specs()`, whose `ON CONFLICT(story_id)`
clause refreshes *only* the spec columns (`epic`/`feature`/`title`/`points`/
`risk`). The cache columns the sync and build paths own —
`status`/`owner`/`host`/`issue_ref`/`harness` — are deliberately left untouched,
so a story already linked to a host issue keeps its cached mapping across
re-projections (MD owns the spec, sync/build own the cache — one writer per
field). The pass returns a `ProjectionResult` reporting `added`, `updated`, and
`removed` story ids; **removed stories are flagged, not deleted** — a row whose
story disappeared from the MD survives (it may still point at a live host issue)
and is surfaced for the caller to decide on, never silently dropped.

### Rendering a story issue + the taxonomy (Story 22.2-002)

`story_render.py` turns a story into its host issue — **pure**: a `StoryDoc`
(spec parsed from the MD, including the verbatim spec body) in, markdown + labels
out. The issue body wraps the spec in a **managed region** (`<!-- managed: do not
edit -->` … `<!-- /managed -->`) carrying a hidden `<!-- sdlc-story: <id> -->`
marker. `replace_managed_block()` regenerates *only* that region on sync (**MD
wins** — a hand-edit inside it is reverted) while leaving human discussion
outside the markers untouched; the marker is the exact-id identity, the `story`
label only the coarse filter. `story_labels()` is the portable cross-host
baseline (`story`, `epic:NN`, `feature:NN.F`, `points:N`, `risk:*`), and
`status_surface(host, …)` adds the per-host board surface — GitHub gets a
Projects v2 `Status` field and a `Points` number field; GitLab Free gets neither
and maps the epic to an `epic-NN` milestone (points stay the `points:N` label).
The full label/board schema per host is in
[`docs/issue-host-adapters.md`](issue-host-adapters.md).

### Idempotent story ↔ issue mapping (Story 22.2-003)

`story_mirror.py` is the engine that maps each story to **exactly one** host
issue, so re-running the mirror **updates** issues instead of duplicating them.
The mapping lives in the inventory (`story_inventory.host` + `issue_ref`) and is
recoverable from the issue body's `<!-- sdlc-story: <id> -->` marker via the
adapter's `issue_find`. `mirror_story(adapter, ledger, doc)` resolves in three
steps and returns a `MirrorOutcome` (`created` / `updated` / `recovered` /
`recreated`):

1. **By inventory ref** — if the story is mapped *on this host* and the ref still
   resolves, the issue is updated (`updated`). A ref recorded for a *different*
   host is ignored (this host is unmapped); cross-host refs never collide.
2. **By marker** — if there is no usable ref, or the ref no longer resolves (the
   issue was deleted on the host), the issue is re-discovered by its marker via
   `issue_find`. Found → refreshed and the mapping re-recorded (`recovered`), so
   a wiped local ledger never produces a duplicate.
3. **Create / re-create** — nothing maps and nothing is found: a fresh story gets
   a new issue (`created`); an orphaned mapping whose issue *and* marker are both
   gone is re-created (`recreated`), never silently dropped.

The mapping is read/written through `Ledger.inventory_get_mapping()` /
`inventory_set_mapping()`, which touch only the cache columns — the projector
still owns the spec columns (one writer per field). `mirror_stories()` batches
the pass through the single adapter (one rate-limit seam) and persists each
mapping as it goes, so an interrupted run resumes cheaply. The update step writes
the freshly rendered managed block; preserving human content *outside* the
managed region is the reconcile/sync path's concern (Story 22.4-001), not the
mapping engine's.

### Build-loop integration — close-link + live status (Story 22.4-002)

`build_issue.py` lets a story's issue move **on its own** as the build runs, so
status is truthful without anyone setting it by hand. It is wired into the
existing build pipeline (`build.py`) at two seams and is **best-effort
throughout**: every host call is wrapped so a failure (no auth, rate limit,
missing label) is logged and the build continues. A story with **no mapped
issue** — the common case today — is a clean no-op (`inventory_get_mapping`
returns `None`), so builds are unchanged unless the mirror has run.

- **Close-link (`Closes #N`).** `build_issue.close_link(ledger, story_id)` returns
  the host-correct `Closes #N` keyword (via the adapter's `close_keyword`) for the
  story's mapped issue. `_run_story` resolves it once and threads it into the
  **PR-opening stage's** prompt only — the coverage agent on the default path, or
  the build agent under `--skip-coverage` — so the opened PR carries the link and
  **merging it auto-closes the story issue**. Review/merge prompts (the PR already
  exists) are untouched. The mapping is a per-checkout cache, so a fleet-built
  story reaches it two ways (Story 35.3-002). `sdlc build <story…> --enqueue`
  records each scoped story's `{story_id: [host, ref]}` on the job (the additive
  `issues` column — data, never a credential; `sdlc queue list --json` shows it),
  and a worker writes it into its clone's inventory before the first stage. A job
  carrying none (enqueued from an unmirrored host) falls back to the marker
  search, which now runs whenever the repo names a forge — an `.sdlc-forge.yaml`
  or an auto-detected `origin` — even with an empty inventory; only a repo with
  no mapping *and* no resolvable forge skips the host call and the `warn`.
- **Live status.** On entering each stage, `_run_story` calls
  `build_issue.announce_status(ledger, story_id, slug)` where `slug` is the coarse
  status (`build`/`coverage` → `building`, `review` → `in-review`, `merge` →
  `merging`); the build→coverage step is deduped to one comment. Each transition
  posts a short comment and stamps a single `status:<slug>` label (adding the new
  one, removing every other status label). A parked terminal (`NEEDS_ATTENTION` /
  `FAILED` / `AWAITING_APPROVAL`) is announced via `announce_terminal` at the
  status-recording seam (`DONE` is silent — the PR's `Closes #N` closes the issue).
  Attribution is free: the comment is posted through the running developer's own
  `gh`/`glab` auth, so no shared bot token is involved.

The adapter gains two capabilities for this: `issue_comment(ref, body)` (`gh issue
comment` / `glab issue note`) and a `remove_labels=` argument on `issue_update`
(`gh --remove-label` / `glab --unlabel`) so the live `status:` label is *swapped*
forward rather than accreted.

**GitLab-MR note.** On a GitLab target the build opens a **Merge Request** instead
of a PR (the *"Pipeline on GitLab" epic*, Epic-23). The change-request adapter below
(Story 23.1-001) is the seam that makes that possible, and the build loop is wired
to it (Story 23.2-001): the build/coverage agent's change-request prompt resolves
the story's mapped host and tells the agent to open a **PR via `gh`** on GitHub or
an **MR via `glab mr create`** on GitLab — same per-story branch lifecycle, host
noun/CLI hidden behind the adapter's change-request *terms*. The branch is cut from
(and the change request targets) the host's **default branch** (`origin/HEAD`), not
a hardcoded `main`. The `Closes #N` close-link rides the change-request description
on **both** hosts, and the issue-status **comments and labels work on both hosts**
via the adapter. An unmapped story falls back to the GitHub PR wording, so that path
is byte-identical to before this story.

### Change-request adapter — MR/PR operations (Story 23.1-001)

The same code-host adapter that hides issue ops also hides **change-request** ops,
so the build loop opens / diffs / status-checks / merges a change without knowing
whether it is a GitHub **Pull Request** or a GitLab **Merge Request**. Every verb
takes and returns host-neutral values behind a `cr_ref` (the PR *number* / MR
*iid* as a string) and a `ChangeRequest` record:

| Verb | What it does | `gh pr` | `glab mr` |
|------|--------------|---------|-----------|
| `cr_create(source_branch, title, body, target_branch=None, draft=False)` | open a PR/MR for the story branch; `body` carries the `Closes #N` line | `gh pr create --head … [--base …]` | `glab mr create --source-branch … --yes [--target-branch …]` |
| `cr_diff(ref)` | the unified diff (the adversarial-review feed, Story 23.5-001) | `gh pr diff` | `glab mr diff` |
| `cr_status(ref)` | the normalised CI signal — the merge gate (Story 23.2-002) polls it | `gh pr view --json statusCheckRollup` | `glab mr view --output json` → `.pipeline.status` |
| `cr_merge(ref)` | merge the change; the `Closes #N` auto-closes the story issue | `gh pr merge --merge` | `glab mr merge --yes` |
| `cr_url(ref)` | the change's web URL (offline when the `ChangeRequest` already holds it) | `gh pr view --json url` | `glab mr view --output json` → `.web_url` |

`cr_status` collapses both hosts onto five normalised values — `success`,
`failed`, `pending`, `none` (no CI signal: no checks, no pipeline, or a
skipped/neutral one), `unknown` — so the gate logic is identical on either host.
The host differences the adapter hides are **PR↔MR**, **number↔iid**, and the
created-CR URL shape (`…/pull/N` vs `…/-/merge_requests/N`). The GitHub path is
unchanged: a GitHub remote still routes every verb through `gh pr`. Everything
stays inside GitLab **Free/Core** (no merge trains, no Premium-only keywords). See
[`docs/issue-host-adapters.md`](issue-host-adapters.md) for the full contract.

### Merge CI gate — only merge on green (Story 23.2-002)

Before the **merge** stage dispatches, the controller gates the merge on the change
request's CI/pipeline status — the host-neutral analogue of `gh pr checks`. It polls
`cr_status(cr_ref)` (the `gh pr` check rollup / the GitLab MR pipeline, via the
adapter) and only lets the merge proceed on green:

- **`success`** → the gate passes and the merge stage dispatches as normal.
- **`failed` / `unknown` / a timed-out still-`pending` pipeline** → the gate **blocks**
  the merge and feeds the story into the existing **bugfix loop** (a synthetic
  `ci-gate` stage failure), so a fix is attempted before a retry re-polls. After the
  bounded bugfix attempts are exhausted the story ends `FAILED`, never merged — its
  branch/MR preserved (R10).
- **`none`** (the project has no CI signal) → degrades per policy, not a hang:
  `--ci-gate-no-ci=allow` (the default) warns and merges, `--ci-gate-no-ci=deny` blocks.
- **The lookup itself fails** (a host error, or a change-request number the forge
  does not know) → the gate **blocks** (issue #731). It retries on a short backoff
  of its own (2 s, then 5 s) to ride out a transient error, then refuses the merge;
  `--ci-gate-timeout=0` is a single read and does not retry. An unreadable gate is
  a closed one: `--ci-gate-no-ci` governs a change request that has *no pipeline*,
  never a gate that could not read one. This supersedes the issue #699 behaviour,
  where a lookup failure on a declared forge followed that policy.
- A story with **no recorded change request** → the gate is a no-op.

**The change-request number is the controller's, not the agent's (issue #731).**
Once the controller has opened or recorded a change request, an agent's
self-reported `pr_number` never replaces it; it is adopted only when the
controller has none. A mismatch keeps the controller's number and logs a `warn`
event naming both. On 2026-09-27 a reviewer reported the *issue* number as
`pr_number`; it overwrote the real one, the gate's lookup failed, the gate (then
fail-open) skipped, and a merge landed with a check still pending.

The poll is bounded so a never-finishing pipeline can never stall a run. Config
(`sdlc build` flags):

| Flag | Default | Meaning |
|------|---------|---------|
| `--ci-gate-timeout=SEC` | `1800` | Max seconds to poll a running pipeline (`0` = a single status read, no wait). |
| `--ci-gate-poll=SEC` | `30` | Interval between status polls. |
| `--ci-gate-no-ci=allow\|deny` | `allow` | What to do when the CR has **no** CI signal — warn + merge, or block. |

The gate uses the same five normalised `cr_status` values on both hosts, so a red
GitLab MR pipeline blocks the merge exactly as a failed GitHub Actions check does.

Two refinements from the Epic-34 run (`60c2947e`, story 34.4-001):

- **Registration grace (#793).** A just-pushed head has no checks registered for
  a few seconds, and an empty rollup reads as `none`. On a repo that carries CI
  config (`.github/workflows/*`, `.gitlab-ci.yml`) the gate treats `none` as
  `pending` for `_CI_REGISTRATION_GRACE_S` (120 s) before the no-CI policy
  applies, and the merge prompt's "nothing will appear" wording is reserved for
  repos without any CI config.
- **Re-gate on `CHECKS_PENDING` (#794).** The merge agent pushes a head itself
  when it merges `origin/main` in for a real conflict; if the forge's checks on
  it are still running when it must answer, it reports `merge_status="FAILED"`
  with `block_reason="CHECKS_PENDING"`. That is a re-gate condition, not a
  bugfix one: the stage loop logs `merge re-gate`, loops once, the gate polls
  the new head to a terminal status, a green retries the merge and a red routes
  to bugfix as usual. At most one re-gate per stage. Before any merge-stage
  bugfix the controller fast-forwards the story branch to `origin/<branch>`
  (`_sync_branch_to_remote`), so a bugfix push is never rejected
  non-fast-forward over a head the merge agent advanced.

### Merge, close, and clean up — ending the loop on either host (Story 23.2-003)

Once the gate is green the **merge** stage merges the change request via the
adapter and the GitLab loop ends the same way the GitHub one does:

- **Merge + issue close.** The merge prompt is host-neutral: `cr_terms` pick the
  noun and merge-CLI hint — "Merge the PR …" via `gh`, "Merge the MR
  (`glab mr merge`) …" via `glab`. The story's tracking issue auto-closes from
  the `Closes #<issue>` injected into
  the change-request description at create time (Story 22.4-002) — no separate
  close call, and the Epic-22 story↔issue mapping resolves the link on either
  host. The GitHub default (`abbr="PR"`, empty merge hint) keeps the prompt
  byte-identical to before this story.
- **Ledger DONE + merge sha.** When the merge lands, the merge agent's
  `merge_sha` is recorded on the story row (`stories.merge_sha`, migration 10), so
  the ledger marks the story **DONE *with* the GitLab/GitHub merge sha**. The same
  column holds either host's merge commit; an unmerged outcome (FAILED/SKIPPED)
  leaves it NULL. A landing event is logged for the audit trail.
- **The controller merges a clean CR itself (Story 35.5-003).** Once review is
  `APPROVED` and the merge CI gate has passed, the controller reads
  `cr_mergeability` (GitHub `mergeStateStatus == CLEAN`; GitLab
  `detailed_merge_status == mergeable`, no conflicts) and, when the CR is clean and
  carries no unapproved `risk:high` label, calls `cr_merge` on the story's host
  adapter. No merge agent is dispatched; the landing sha comes from the host and is
  recorded as above. A CR that is behind its base, conflicts, or cannot be read
  goes to the merge agent as before — whose prompt now names the plain
  `gh pr merge` / `glab mr merge` command and forbids `--admin`. A merge refused
  by policy — the #653 deny floor, branch protection, a missing `risk-approved`
  label — on either path parks the story (`AWAITING_APPROVAL` for the missing
  label, `NEEDS_ATTENTION` otherwise) with the refusal text and the operator's
  merge command in the run events; it never starts a bugfix round, so the stage's
  fix budget is untouched. Any other `cr_merge` error falls back to the agent.
  `merge_command(ref)` on each adapter is the command shown to the operator.
- **Branch cleanup.** The story branch and its worktree are torn down by the
  **existing** worktree/branch GC (`hooks/worktree-gc.sh` /
  `remove_story_worktree`) — host-agnostic local git, so it works unchanged on a
  GitLab target. The branch/commits are the deliverable and survive teardown (R10).

Per Epic-12's non-goals there is no `sdlc migrate` verb — migrations apply
automatically at launch.

The render is **non-destructive** (Story 12.2-001). The auto-generated document
is fenced between a managed-region marker pair:

```
<!-- BEGIN SDLC LEDGER (auto-generated by sdlc-state render — do not edit this region) -->
... regenerated from SQLite ...
<!-- END SDLC LEDGER -->
```

On `render --out <file>` the renderer only ever rewrites the bytes *between*
those markers, so any hand-maintained or markdown-workflow history outside the
region (e.g. epics tracked before the SQLite ledger existed) survives a
re-render. Three cases:

- **File already has the markers** → the managed block is spliced in place;
  everything before `BEGIN` and after `END` is preserved verbatim.
- **File exists but has no markers** (legacy / hand-maintained) → the existing
  content is preserved and a fresh managed region is appended below it, so the
  next render is a clean in-place splice.
- **No file yet** (greenfield) → the full managed document is written as-is.

Re-rendering the same ledger state is byte-identical (idempotent): the marker
pair is never nested or duplicated. Plain `render` to stdout emits the same
marker-fenced document.

### Identity, ownership & attribution (Story 22.5-001)

**The code host is the identity provider — there is no custom auth and no shared
account.** `identity.py` resolves *who is doing what* straight from each
developer's own host login, so attribution costs nothing extra and never invents
a credential of its own:

- **Actor** (who drove a run) — `resolve_actor(adapter)` calls the adapter's
  `whoami` (`gh api user` / the `glab` equivalent) and `cache_actor(ledger,
  run_id, adapter)` stamps the resolved login on the run row (`runs.actor`,
  Migration 8). Resolved once per run.
- **Owner** (who a story belongs to) — `owner_from_issue(issue)` reads the host
  issue's first assignee and `cache_owner(ledger, story_id, issue)` writes it to
  `story_inventory.owner`. This is a **cached read**: the assignee *on the host*
  stays authoritative; the cache merely lets a local build show or skip by owner
  **without an API call**. An unassigned issue clears the cache (passing `None`).

Both writers stay in their own lane — stamping `actor` touches no other run
column, and caching `owner` touches neither the spec columns (MD-owned) nor the
`host`/`issue_ref` mapping (mirror-owned). One writer per field, as everywhere in
the inventory cache.

**Graceful degradation, never a crash.** When host auth is absent — not logged
in, the CLI is missing, or `whoami` returns blank — `resolve_actor` returns the
sentinel `unknown` rather than raising, so a run is always attributed to *some*
value and identity resolution can never wedge a build.

> **Anti-pattern — the shared service token.** Do *not* wire the controller to a
> single bot/service account and attribute every run to it. That collapses
> attribution (everyone shows up as the bot), defeats the host's own per-user
> audit trail and permissions, and turns one leaked token into everyone's
> access. Let each developer authenticate as themselves; the host already knows
> who they are.

### Portfolio panel — all epics, all stories (Story 22.6-001)

The dashboard gains a second view: a **Portfolio** panel that lists *every* epic
and story with its status, owner, and harness, grouped by epic. It is a new view
on the *same* dashboard server (a top-bar **Builds / Portfolio** switch), not a
parallel dashboard — the Builds view stays the per-run pipeline detail.

`portfolio.py` is **pure**: `portfolio_view(rows)` takes `story_inventory` rows
and returns `{available, epics, total}`, where each epic carries its stories
(status + owner + a **harness badge**) and a per-harness **roll-up** (e.g.
*Epic-13: 4 on codex, 1 on claude*). Epics sort numerically; an unbuilt story
defaults to `TODO` status and the built-in default harness (`claude`), mirroring
the `state` view's COALESCE — the inventory `harness`/`status`/`owner` columns are
sync/build-populated (Epic-20 20.2-002), so the panel simply *surfaces* whatever
the cache holds, host-agnostic (GitHub or GitLab).

The panel renders **offline from the local ledger cache** — `Ledger.inventory_rows()`
is a read-only query over `story_inventory` (an absent ledger or a pre-inventory
ledger yields `[]`, so the panel shows its "run `sdlc issues init`/`sync` first"
empty state rather than erroring), and the `/api/portfolio` endpoint never calls
the host. Registry-discovery mode resolves the selected run's own per-repo ledger,
so each repo shows its own inventory; the refresh button (and opening the view)
just re-reads the cache. The owner shown is the `22.5-001` cached read of the host
assignee.

### Queue panel — the host-level development queue (Story 32.3-002)

The Builds view gains a **Queue** panel (not a new view — it sits alongside the
GitHub and DAG panels) that answers "what will run next, and why isn't it
running" for the host-level development queue (`sdlc/queue.py`, Story
32.1-001). Unlike every other panel, the queue is **host-level**: one store
spans every repo, so the panel is independent of the selected run and fetched
on its own route rather than as part of the per-run status snapshot.

`queue_view()` (`dashboard.py`) reads `QueueStore` directly and returns
`{"pause": …|null, "jobs": [JobRecord.to_dict(), …]}` — the exact JSON shape
`sdlc queue list --json` emits, served unmodified at `/api/queue`. This is
deliberate: the CLI and the dashboard are two consumers of the one source, so
they can never drift. The envelope (rather than a bare array) is what gives the
host-level rate-limit pause somewhere to live that is *not* a job — see below.
A host that has never enqueued anything degrades to `{"pause": null, "jobs":
[]}` (matching `QueueStore.list_jobs()`'s read-never-creates contract), which
the client renders as a muted **"no queue"** line — the same graceful-degrade
precedent as the GitHub panel's "unavailable" state, never an error.

The client groups jobs by `state` (known states ordered first, any future
state sorted after), shows each job's repo/scope/priority/age — and beneath it
the job's `reason`, as `sdlc queue list` prints it (Story 35.2-006: a worker
that cannot authenticate to the forge, `repo sync stalled`) — and computes
**slot usage** as a live count of `running` jobs (there is no configured slot
*cap* to show a fraction against yet — that lands with the scheduler in Story
32.1-002). The rate-limit pause is read off `data.pauses` (`data.pause` for an older server) — the **queue's** own
state, never a job's — and rendered as a single banner with its reset time
(`paused_until`) and reason: one Max window shared by every repo is one pause,
not N independently parked rows (Story 32.2-001 AC4) — and one banner line
per paused subscription pool (Story 35.2-003). An elapsed window is
reported as no pause at all, so the banner can never go stale. Forward
compatibility still applies to
`pr_number`/`pr_url`: rendered as a link when a job carries them (Story
32.2-002's `parked` state), otherwise the cell degrades to `-`. Because the
queue's data isn't a ledger event, the panel re-ticks on the GitHub badge's
existing 30-second cadence (`GH_REFRESH_INTERVAL`) rather than a new timer.
Following the DAG panel's overflow lesson (issue #655), the panel's jobs table
scrolls horizontally *inside* its own box (`.queue-scroll { overflow-x: auto }`)
rather than overflowing into the page.

## Resume, status, and state

Because every stage transition is persisted **before** the next stage runs, the
ledger alone is enough to recover an interrupted run — no separate journal.

- **`sdlc resume [scope]`** (`sdlc/resume.py`) finds the most recent run still
  marked `IN_PROGRESS` (a clean close-out stamps a terminal status, so a run
  left `IN_PROGRESS` is by definition interrupted), recomputes the queue from
  the markdown epics, and derives a per-story resume point with
  `compute_resume_plan`: the pipeline stages that already have a DONE attempt
  are skipped, the first stage still owed is re-entered, and the attempt counter
  continues past any crashed attempt (so a half-written IN_PROGRESS row is never
  overwritten). The PR number and bugfix sequence carry forward. `run_resume`
  reuses `_run_story` (via its `done_stages` / `start_attempt` / `pr_number` /
  `bugfix_seq` parameters), `compute_cohorts`, and the same dependency-blocking
  and close-out logic as `run_build`, so a resumed run reaches the same end
  state a full build would. Completed stories are never rebuilt; a run with no
  incomplete stories is a no-op.
- **`sdlc status`** reports the active/most-recent run from the ledger
  (`status_snapshot`): scope, run id, per-story current stage, and aggregate
  counts (done / failed / blocked / in-progress). It never reads
  `.build-progress.md`. **Truthful mode + concurrency (Story 17.3-001):** the
  run's `mode` is derived from `authoritative_mode(opts)` — the same
  `effective_concurrency` figure the executor dispatches through — so a
  `--concurrency=1` run is labelled `serial`, never `parallel`. The snapshot's
  `run.concurrency` block carries `{limit, active}` (the worker cap and how many
  workers are busy now), and every `IN_PROGRESS` story is in `stories[]` — so a
  parallel run surfaces *all* active stories at once, not just one. The CLI
  renders this as `N/M workers busy`; the Epic-11 dashboard reads the same
  block. A `resume` re-stamps `runs.mode` and the persisted `concurrency` from
  `authoritative_mode(opts)` after applying any `--concurrency` override, so a
  resumed run reports the worker cap *it* runs with rather than the original
  run's stale figure. This epic produces the truth; rendering stays in Epic-11
  (no double-implementation).
- **`sdlc status --markdown [--write <file>]`** (`format_markdown` in
  `sdlc/status.py`, Story 15.1-002) renders a **portable handoff** — a single
  self-contained markdown document a colleague can paste into an issue or chat
  when asking for help. It reuses the `status_snapshot` and the `doctor` report
  (15.1-001) to cover readiness, install health, the active/recent run and its
  stages, and pending risk-gate approvals (stories parked `AWAITING_APPROVAL`).
  Home paths are scrubbed to `~` (the only PII the snapshot/doctor strings carry)
  so the export is secret-free. `--markdown` is an *added* format: plain `status`
  and `status --json` are byte-for-byte unchanged.
- **`sdlc state`** (`sdlc/status.py` + `Ledger.state_rows`) dumps every stage
  row (story id, stage, status, attempt, harness, model, PR, branch) in a
  stable, greppable format for debugging. The `HARNESS` column (Story 20.2-002)
  records which harness ran each stage so a heterogeneous `--harness` run is
  auditable; the ledger's nullable `stages.harness` column defaults to `claude`
  for rows that predate harness routing (an existing pre-migration ledger still
  loads via the additive Migration 6). The `MODEL` column (Story 27.2-002 AC4)
  shows the model each stage attempt actually ran on: `stages.model` is seeded
  at dispatch with the resolved tier (Issue #427) and then overwritten with the
  served id the agent's own result envelope reported (Story 28.1-002), so the
  column is populated whether or not routing is on; `-` only when the harness
  reported no model telemetry and no backfill has run. `sdlc status` likewise
  shows a per-story `MODEL` roll-up (the distinct models used,
  first-use order), and `status --json` carries it as each story's `models`
  list — so the tier the adversarial/review work actually ran on is visible per
  story without opening the ledger.

## Rollback

A run's stories are scheduled in a stable order (the ledger's insertion order,
which mirrors cohort order), so any completed story is a natural **checkpoint**
— no separate checkpoint table is needed.

- **`sdlc rollback [run] --to <story_id>`** (`sdlc/rollback.py`) returns a run to
  the checkpoint named by `--to`: that story and every story scheduled *before*
  it are kept untouched, while every story scheduled *after* it is reset to a
  fresh unbuilt state via `Ledger.reset_story` (stage rows deleted, PR/branch
  cleared, status `TODO`). The run is reopened to `IN_PROGRESS`, so the next
  `sdlc resume`/`sdlc build` rebuilds **only** the reset stories — the checkpoint
  is never rebuilt.
- **Guard rails.** `run_rollback` raises `RollbackError` (CLI exit 2) and mutates
  nothing when there is no run, when the checkpoint is not a story in the run, or
  when a to-be-reset story has an already-merged PR (a `merge` stage marked
  DONE). A merged PR is committed work the ledger cannot unwind — revert it in
  git instead. Rolling back to the latest story is a benign no-op.

## Reconcile (recovery verb)

`sdlc reconcile` is the **manual** counterpart to the automatic close-out
reconciliation — a recovery verb in the same family as `resume`/`rollback`, not
new orchestration. Its job is to rescue a run that aborted (e.g. a 429) before
its already-open PRs were merged by hand the next morning, so the ledger no
longer shows FAILED days after the work actually shipped.

- **`sdlc reconcile [run] [--db PATH] [--render-docs/--no-render-docs]`** (`sdlc/cli.py`) runs `ledger.ensure_migrated()`
  and then the shared `reconcile.reconcile_run` (see
  [Reconciliation](#reconciliation-against-originmain)) — the identical algorithm
  close-out runs — and prints a human summary of the reclassifications and the
  run-status transition (e.g. `reconciled 3 story(ies) to DONE; run ced08c0f
  FAILED → DONE`).
- **Defaults to the latest run** (mirrors `rollback`) when no run id is passed.
- **Idempotent.** A run with nothing to reconcile reports `nothing to reconcile`
  and exits 0; offline / no-remote degrades to a clean skip notice.
- **Clean absence.** No ledger / no runs reports cleanly and never materialises a
  spurious empty ledger; only a genuinely-unknown *explicit* run id exits
  non-zero (CLI exit 2).
- **Fleet record and worker registry (Story 35.5-006).** A run closed by hand must
  stop reading as live on the XPS dashboard and the desk widget. When `reconcile`
  lands a run `DONE`/`FAILED` and a fleet is configured (`SDLC_QUEUE_URL` or
  `queue_url:` in `~/.sdlc-fleet.yaml`) that holds a record for it,
  `queue_client.finish_fleet_run` `PUT`s that record with the new status, done count
  and `finished_at`, keeping its `worker`, `dashboard_url` and `origin` as the worker
  pushed them. No fleet, no record, or `SDLC_IN_TEST` / `SDLC_FLEET_DISABLED` pushes
  nothing and prints nothing. An unreachable service leaves the ledger and local
  registry closed and exit code unchanged, with one warning line naming the stale run
  and `sdlc queue runs prune <id>`. The final status is also stamped into the registry
  the installed worker agent resolves from its own environment (`XDG_STATE_HOME`
  pinned in the plist or unit), which an SSH shell without it would never open;
  `sdlc doctor` WARNs (`registry-path`) when the shell and the agent resolve
  different registry files. The fleet `PUT` (and every other queue command)
  presents this shell's `SDLC_QUEUE_TOKEN`, else the one the installed worker agent
  carries (Story 35.5-008, `queue_client.resolve_queue_token`, the lookup `sdlc
  doctor` already made): an SSH shell has none and the service would answer 403.
  Under `SDLC_IN_TEST` / `SDLC_FLEET_DISABLED` the agent's token is never read.
- **The on-demand epic-markdown renderer (Story 32.1-003).** `reconcile_run`
  itself never touches the shared checkout — it only ever updates the ledger,
  so two build runs sharing a repo never trip the #590 dirty-tree guard on
  each other's leftovers (`sdlc build`'s per-merge callback stopped writing
  `**Status**: Done` into `docs/stories/*.md` mid-run for the same reason).
  After `reconcile_run` returns, the CLI calls `reconcile.render_docs(ledger,
  run_id)`, which reads every `DONE` story off the ledger, groups the ids by
  their resolved epic file (`story_markdown.find_epic_file`), and writes each
  file's `**Status**: Done` markers in one pass
  (`story_markdown.render_epic_file`) — the ids and epic files touched are
  echoed as `rendered <ids> → <epic file>`. `story_markdown.py` is a pure
  renderer (`render_story_done`/`render_done_markers` take text in, return
  text out, touch no disk); `mark_story_done`/`render_epic_file` are its thin
  write-on-request wrappers, so this is the only place in the controller that
  writes the shared checkout's status markers.
- **No markers on a worker host (Story 35.5-010).** A fleet worker never
  stashes (#590), so a marker `reconcile` wrote into its clone held its next job
  as `DIRTY_WORKING_TREE`. Where a worker agent is installed (the LaunchAgent
  plist or systemd unit `doctor.worker_registry_path` finds), `sdlc reconcile`
  updates the ledger, registries and fleet record as usual but writes no epic
  file: it calls `render_docs(..., dry_run=True)` and prints each still-pending
  marker as `pending <ids> → <epic file>` with a hint to land them through a PR.
  `--render-docs` writes them anyway and warns that the worker refuses jobs until
  the change is committed; `--no-render-docs` lists instead of writing on any
  host. A host with no worker agent (the XPS) renders as before, and with every
  marker already on `main` nothing about markers is printed.

## Usage reconciliation (ledger vs session logs)

The ledger is the cost record the estimator calibrates against
([pre-dispatch cost estimate](#pre-dispatch-cost-estimate-and-warning-story-141-002)),
so a stage attempt whose usage was never written — or was overwritten by a cheap
recovery attempt — leaves the meter permanently wrong. `sdlc usage-reconcile`
(`sdlc/usage_reconcile.py`, Story 28.1-001) re-derives each attempt's usage from
its **own** transcript and writes it back through `Ledger.stage_set_usage`. It is
deliberately a separate module from `reconcile.py`, which reclassifies parked
story *status* against `origin/main` and has no usage awareness.

- **`sdlc usage-reconcile [run] [--db PATH] [--all] [--dry-run] [--json]`**.
  Defaults to the latest run; `--all` sweeps every run in the ledger.
- **Ground truth is the transcript.** Session logs under
  `.sdlc-state.db.logs/<run_id>/` are raw `stream-json`. The terminal
  `{"type":"result"}` event is the *only* authoritative cost line — per-turn
  events carry token counts but no dollars — so cost is recoverable only for
  sessions that actually completed. A transcript that is instead one whole
  (possibly pretty-printed) `--output-format json` envelope, as the non-streaming
  dispatch path writes, is read too.
- **Crashed sessions recover tokens only** (absorbs Issue #481). With no terminal
  `result` line the per-turn `message.usage` blocks are summed via the shared
  `progress.UsageAccumulator`, written as **tokens with cost left unavailable**,
  and stamped `usage_source='log-recovered'` so the provenance is auditable. A
  dollar figure is never fabricated.
- **The right row, not the recovery row.** Logs are located from the row's own
  key via build.py's naming convention (`<story>-<stage>-<attempt>.log`, and
  `<story>-{reask,bugfix}-<stage>-<seq>.log` / `<story>-commitlint-<seq>.log` for
  the recovery roles, whose ledger rows key on `(role, sequence)`), **not** from
  the row's recorded `output_path`. Overwrite-era rows had `output_path` rewritten
  to the cheap re-ask transcript when a contract-error recovery fired (the defect
  PR #482 fixed going forward), so trusting it would copy the *recovery's* cheap
  usage onto the original expensive session — precisely the ~17% under-reporting
  this pass exists to undo. `output_path` is consulted only as a fallback for a
  transcript outside the convention.
- **Idempotent by construction.** Every write *assigns* the log's absolute
  totals; nothing is ever accumulated, so a second pass finds the row already
  matching and writes nothing — no double-counting, no re-summing. An attempt
  still `IN_PROGRESS` under a **live** run is skipped entirely: its transcript is
  not final and the controller may still write the authoritative usage itself.
  The same row under a *terminal* run is skipped by nothing — it *is* the crashed
  attempt (build.py deliberately leaves an interrupted row `IN_PROGRESS`), so
  blanket-skipping would make crash recovery inert.
- **Never fabricates, never guesses.** A row whose transcript was pruned is
  reported `no-log` and left completely untouched; a transcript that carries no
  usage at all (a plain-text custom `SDLC_AGENT_CMD`) reports `no-usage`. Both
  count as **unverifiable** and are excluded from the agreement rate, so a repo
  with no logs left reports "unknown" rather than a vacuous 100%.
- **Provenance column.** Migration 14 adds `stages.usage_source`: NULL means the
  usage was measured live by dispatch, `log-result` means it was backfilled from
  an authoritative terminal `result` line, and `log-recovered` means it was summed
  from a crashed session's stream (tokens only).
- **`--dry-run`** audits without writing — the same read-only mode `sdlc doctor`
  uses to score agreement. `--json` emits
  `{run_ids, applied, verifiable, matched, unverifiable, agreement_rate, counts,
  updated, residual}`.

## Per-stage model attribution (Story 28.1-002)

`stages.model` exists since schema v11 (Story 14.2-003) so cost can be segmented
per model, but the 2026-07-19 dataset found it NULL on **all 374 rows**. Two
causes, both now closed:

- **The recovery rows** (`reask` / `bugfix`) resolved their model *after*
  `stage_start` had already written the row — fixed in PRs #482 and #484.
- **The primary path** (`build`/`coverage`/`review`/`merge`) wrote whatever
  `_resolved_stage_model` predicted *before* dispatch, and that is `None`
  whenever model routing is off (the default). A NULL was therefore the correct
  prediction, and the column stayed empty on every fresh run.

The fix makes the column a record of **what actually ran**, not a prediction:

- **The parser reads the served model.** `ClaudeStreamJsonParser` extracts the
  result envelope's `modelUsage` map — Claude reports usage *per model*, because
  one session can touch several — and `progress.dominant_model` picks the one
  that carried it (by dollars, then output tokens, then name for a deterministic
  tie). It lands on `AgentResult.model`.
- **One terminal hook writes it.** `_record_stage_usage` — the single point every
  dispatched stage passes through, primary (on success *and* on a schema-valid
  failure), `reask`, `commitlint` and `bugfix` — calls `Ledger.stage_set_model`,
  overwriting the pre-dispatch prediction with the observed id. So the row
  records `claude-opus-4-8`, not the `opus` tier alias and not NULL.
- **A registry harness keeps its own model.** `codex`-style harnesses parse with
  `PlainResultParser`, which reports no model telemetry, so nothing overwrites
  the model `stage_start` resolved from the harness's `models` map (Story
  20.7-004). `stage_set_model` ignores an empty model precisely so this holds.
- **SKIPPED rows keep a NULL model, by design.** The docs-only, cost-gate and
  coverage-pre-check paths write their rows with `model=None` because no agent
  ran; they are excluded from coverage rather than counted as gaps.

### Backfilling history

**`sdlc model-backfill [run] [--db PATH] [--all] [--dry-run] [--json]`**
(`sdlc/model_backfill.py`) re-reads each NULL row's own transcript — located by
the same naming convention `usage-reconcile` uses — and writes the model it
finds. The terminal `result` envelope's `modelUsage` is authoritative; a session
that crashed before emitting one falls back to the most frequent `message.model`
across its assistant turns.

Per-row outcomes: `recorded` (already attributed — never overwritten, the live
recording outranks a later re-read), `backfilled`, `recoverable` (`--dry-run`
only), `unrecoverable`, and `not-dispatched` (SKIPPED / still-running). A row
whose transcript was pruned, or which only ever held plain-text output, **stays
NULL and is counted** — the coverage of the column is reported rather than
papered over with a placeholder. Idempotent: every write assigns an absolute
value onto a NULL row, so a second pass finds it `recorded` and writes nothing.

`--json` emits `{run_ids, applied, dispatched, populated, unrecoverable,
coverage, counts, updated, residual}`.

## Per-story cost + rework prediction (Story 28.2-002)

The Story 14.1-002 estimate answers "how big is *this stage's prompt*". It cannot
answer "what will this whole story cost, and is it likely to bounce through
review". `sdlc/predictor.py` does, by training on the factory's own reconciled
history — the usage Story 28.1-001 fixed and the discovery features Story
28.2-001 extracted — instead of on a story-point guess.

### The model, deliberately crude

Two numbers per story, both derived from one inspectable formula:

1. **Cohort mean.** Walk a three-rung ladder — `band+risk` → `band` → `global` —
   and take the first rung holding at least `MIN_COHORT_SAMPLE` (5) reconciled
   stories. `band` is the scope proxy bucketed `s`/`m`/`l` (≤3 / ≤8 / >8 distinct
   files-or-areas named); `risk` is the story inventory's `**Risk Level**:`
   normalised to `low`/`med`/`high`. This mirrors `historical_stage_tokens`'
   harness+model ladder, one level up at the story.
2. **Feature adjustment.** Nudge that mean by the discovery features relative to
   their reference values: `±15%` per acceptance-criterion-count doubling, `±20%`
   per scope-proxy doubling, `+5%` per dependency-depth level, clamped to
   `[0.5×, 2×]`. Rework probability starts at the cohort's *observed* rework rate
   and takes the same three features additively, clamped to `[2%, 95%]`.

The weights are **priors, not fitted coefficients** — the reconciled dataset was
n=76 when this shipped, far too thin to fit on, and the clamps exist so a crude
linear nudge cannot produce an absurd number for an outlier. The measured part is
the cohort mean; the adjustment is deliberately small so the measurement
dominates. Every prediction carries an inspectable `basis` string naming the
cohort, its sample size and the applied multiplier.

**Why not the points band the AC names.** Story 28.2-001 established that points
are near-constant on this factory's work (172 of 193 builds carried one of two
values), so a points band is effectively a single bucket and would key every
story into the same cohort. The band is therefore cut from the scope proxy — a
files-touched proxy the AC itself names as an input — and points stay the
descriptive label 28.2-001 demoted them to.

**Versioned.** `PREDICTOR_VERSION` is stamped onto every recorded prediction and
must be bumped alongside any weight, band edge or ladder change. `predict-quality`
pools every scored row into one median regardless of version and reports the
distinct versions in the sample next to it, so a sample straddling a re-tuning is
*visible* — read it as a mixed sample, not as the new model's error. Segmenting
the metrics per version is a follow-up, not something the report does today.

### Record before, reconcile after

- **Before dispatch.** `_predict_story_cost` runs in `_run_story_rate_limited` —
  past every gate, with the story genuinely about to run, and before the first
  stage dispatch — so the forecast is committed ahead of the work it forecasts
  and can never be quietly fitted to the outcome. It is shared by `run_build` and
  `run_resume`, exactly like the dispatch it precedes.
  `Ledger.story_set_prediction` writes `predicted_tokens`,
  `predicted_rework_prob`, `predictor_version` and `prediction_confidence` onto
  the story row (Migration 16).
- **After the story finishes.** `_reconcile_story_prediction` calls
  `Ledger.story_reconcile_prediction`, which sums the story's recorded per-stage
  usage and derives whether it entered rework, writing `actual_tokens` /
  `actual_rework` onto the **same** row. This extends the 14.1-002
  estimate-vs-actual store from the stage row up to the story row: scoring quality
  later is a join, not a re-computation. A parked (rate-limited) story is *not*
  reconciled — its usage is still accruing — so the resume that finishes it does
  the reconciliation. Idempotent: both figures are absolute assignments.
- **A rolled-back story is un-predicted.** `sdlc rollback` → `Ledger.reset_story`
  deletes the story's stage rows, and `actual_tokens`/`actual_rework` are derived
  from exactly those rows — so the reset clears the prediction *and* the actuals
  together. Otherwise the report would score a discarded attempt as the story's
  real outcome. The 28.2-001 discovery features describe the spec, not the
  attempt, and survive the reset.
- **Rework is defined observably**: any `bugfix` stage row, or a **pipeline**
  stage (`build`/`coverage`/`review`/`merge`) with an attempt beyond the first or
  a FAILED attempt. The retry clauses are scoped to the pipeline stages on
  purpose: `bugfix`/`reask`/`commitlint` rows share one monotonic per-story
  sequence in `attempt` (`bugfix_seq`, so their inserts cannot collide on the
  stages primary key), so a second *successful* commit-lint amend sits at
  `attempt = 2` with nothing having been retried. The envelope re-ask and the
  commit-lint amend are recovery *dispatches*, not review retries, and do not
  count alone — including when they themselves fail, since the pipeline stage
  they serve records that retry on its own row.
- **Training reads the tables, not the prediction columns.**
  `Ledger.prediction_training_rows` derives history from `stories` + `stages`
  directly, so it accumulates whether or not the predictor was ever enabled — the
  first run with `--predict` on still has something to learn from. Only `DONE`
  stories are trainable (`_TRAINABLE_STORY_STATES`): every other post-dispatch
  status is *parked*, not finished — `run_resume` re-enters anything outside
  `{DONE, SKIPPED}` that still owes a stage — so a `FAILED` /
  `NEEDS_ATTENTION` / `AWAITING_APPROVAL` row would present a partial token total
  as the story's full cost and bias the cohort mean low. Stories no stage recorded
  usage for are excluded too (they would drag the mean toward zero — the same
  all-NULL exclusion `historical_stage_tokens` applies).

### Low confidence is never suppressed

A prediction is flagged `low` — and the flag is reported everywhere the numbers
are — when **any** of:

- it fell back to the **global** mean (its band, or its band+risk pair, was too
  thin);
- the whole ledger holds fewer than `MIN_GLOBAL_SAMPLE` (10) reconciled stories;
- any *discovery* feature is unknown. A story whose scope proxy the epic never
  stated has no band to key on, so both band rungs are skipped entirely rather
  than pooled into a fake "unknown" bucket — unknown is not zero, and it is not a
  cohort either.

With **no** reconciled history at all the predictor returns nothing and logs why;
the run degrades to the 14.1-002 point-keyed stage estimate rather than inventing
a number from an empty ledger.

### Measuring the predictor

**`sdlc predict-quality [run] [--db PATH] [--json]`** scores every recorded
prediction against its reconciled actual:

- **median absolute error** of predicted vs actual tokens (and the median
  absolute *percentage* error), with its sample size;
- a **rework calibration summary** — predicted-probability buckets (0–.25, …,
  .75–1) each showing predicted mean vs observed rate and its own `n` — plus a
  Brier score;
- the **low-confidence share** and every predictor version in the sample.

Rows whose actual is still unknown are excluded from *that* metric rather than
scored as agreement, so an unreconciled ledger reports an honest "no sample"
instead of a vacuous zero error. Every figure carries its `n` for the same
reason: a small error over three low-confidence predictions is not a calibrated
model, and the report must not let it read as one.

### Off by default, safe to roll out

`--predict` (persisted in the run config, so a resume keeps the posture) enables
the whole path — as does `predict: true` in the repo's `.sdlc-model-routing.yaml`
(Story 34.5-002; see *Repo-level `predict` and calibrated bars* below). Without it the controller behaves exactly as today — the 14.1-002
stage estimate and gate, unchanged — and logs a note saying so **once per run**
(`_log_predictor_posture`, at run start). Per run, not per story: the posture is a
property of the run, and the flag is off by default, so a per-story note would add
an advisory `events` row per story to every build for a feature nobody enabled.
Everything on the
enabled path is best-effort too: a predictor or ledger fault degrades to `None`
and the story dispatches exactly as it would have.

## Prediction consumers: budget gate, pre-dispatch gate, batch planner (Story 28.3-002)

Story 28.2-002 produces the calibrated per-story forecast; this story makes the
three Epic-14 consumers that made points load-bearing read it instead. All three
are `--predict`-gated, advisory-first, and degrade to the exact Epic-14
behaviour — the batch never blocks on a missing prediction (AC4), and every
fallback is logged.

- **Pre-dispatch warning/gate (14.1-002).** `_prediction_cost_gate` runs on the
  shared build/resume path right after `_predict_story_cost`: the story's
  predicted tokens are compared against the same `--cost-threshold`, and the
  warn event carries the forecast's confidence label. Interactive mode raises
  the same `_CostGatePause` the stage gate uses — but *before any stage row
  exists*, so a gated story resumes cleanly at build attempt 1 with nothing
  discarded (R10). A re-entered story has no fresh forecast, so the gate
  re-reads the committed row (`Ledger.story_prediction`) — re-enforcing the
  gate until `sdlc resume --cost-threshold` raises it, exactly like the stage
  gate. With no forecast at all the per-stage 14.1-002 estimate gate below
  remains the fallback.
- **Budget gate projection (14.1-001).** `_plan_batch` predicts every buildable
  story once at dispatch start (planning forecasts are *not* recorded — the
  committed pre-dispatch forecast stays `_predict_story_cost`'s) and
  `_flag_budget_projection` checks, at the same pre-dispatch seam as the hard
  gate, whether **accrued + summed predictions for still-TODO stories** crosses
  `--budget`. It warns once per run, labelled with the batch confidence, so a
  run heading for the ceiling is flagged earlier than the accrued-only view —
  but the pause/abort decision itself stays on accrued tokens, so a pessimistic
  forecast can never halt real work.
- **Batch planner window fit (14.1-003).** With `--window-budget` configured,
  the same batch projection is reported against the rolling window: summed
  predicted tokens vs the window budget, "projected to fit" (info) or
  "projected to exceed (~k windows needed)" (warn), with confidence. The pacing
  primitive was already tokens — the `WindowQuota` paces dispatch on the actual
  accrual — so this is the forward-looking half; nothing points-shaped remains
  in the loop. After a normally-finished run, `_reconcile_batch_plan` logs the
  projected-vs-actual window fit (AC5); the *measured* error metric stays
  per-story, where each reconciled prediction row feeds `sdlc predict-quality`.

A batch with no usable prediction (predictor off, empty history, or every story
degraded) logs `batch plan: no usable story prediction — … fall back to the
Epic-14 accrued-tokens view` and leaves all three consumers on their shipped
Epic-14 behaviour. The `BatchProjection` sum lives in `sdlc/cost_estimate.py`
(`project_batch`), duck-typed on `predicted_tokens`/`low_confidence` so the
estimate side consumes the prediction without importing the model. Confidence is
`high` only when **every** story in the batch predicted with high confidence —
any fallback story contributes zero tokens to the sum, so a partial projection
always reads `low` rather than letting an undercount look tight.

## Clean (workspace garbage collection)

`sdlc clean` makes build-leftover cleanup a safe, repeatable verb instead of a
manual `git worktree`/`git branch` ritual. It promotes the orphan-worktree sweep
(`hooks/sweep-orphan-worktrees.sh`) and the merged-worktree teardown into a
first-class controller command and pairs with `sdlc doctor` (15.1-001 *detects*
the cruft → `clean` *fixes* it).

- **`sdlc clean [--force/--yes] [--db PATH] [--json]`** (`sdlc/cli.py` →
  `clean.run_clean`). **Dry-run by default**: it reports what it *would* remove
  and removes nothing until `--force`/`--yes` is passed.
- **Three classes of cruft** (`clean.plan_clean`):
  - **Orphan `agent-*` worktrees** — a registered worktree under
    `.claude/worktrees/` is reclaimable only when it is **not dirty** and its
    owning run is terminal or its pid is dead; untracked `agent-*` debris dirs a
    crash left behind are swept too. The main worktree and the cwd are always
    spared.
  - **Squash-merged `feature/<id>` branches** — "merged" is decided by the
    ledger (`status=DONE`) **and** the PR's merge state (`gh pr list --head … --state
    merged`), **not** `git branch --merged`, which misreports squash-merged
    branches as unmerged (the observed 0-of-18 case). Deletion is via
    `git branch -D`, so the tip stays reachable via reflog (recoverable).
  - **Stale transcript logs** — `.sdlc-state.db.logs/<run_id>/` dirs whose run is
    terminal; a live run's transcripts are kept.
- **Safe beside a live build.** Every candidate is cross-checked against the host
  run registry + a live-pid probe (`registry.pid_alive`): a worktree or branch an
  `IN_PROGRESS` run owns — here or in another session/clone sharing this repo path
  — is never touched. This registry-awareness is the differentiator over the blunt
  hook sweeper. A crashed run (ledger still `IN_PROGRESS` but dead pid) is *not*
  live, so its leftovers are reclaimable.
- **Never mutates the remote.** `clean` only reads git, the ledger, the registry,
  and a read-only `gh pr list`; it never pushes or fetches. Each removal is logged
  to stdout; `--json` emits the full `{candidates, protected, errors}` plan. Exits
  0.

## Doctor (health-check verb)

`sdlc doctor` (`sdlc/doctor.py`, Story 15.1-001) is a **read-side** self-service
diagnostic: one command that answers "is my install healthy and is anything
stuck?" and prints a concrete remedy for each problem, so a colleague resolves
common breakages without pinging FX. It never mutates the ledger or the install
— a behind-on-migrations DB is *reported*, not migrated (Epic-12 12.2-003 fixes
it on the next real run).

- **Checks** (each yields a `CLEAN` / `WARN` / `FAIL` `Finding` with a remedy):
  - **Install integrity** — every managed `~/.claude` symlink/file from
    `install/core.sh` is present and resolves (a dangling link counts as broken).
    Missing/broken → `FAIL`, remedy `./install.sh --core`. The
    `fx-claude-config` plugin marketplace is checked as `install.sh --core`
    registers it (Story 35.2-012): a `directory` source in `settings.json` whose
    path exists. Unregistered or dangling → `FAIL`, same remedy. A leftover
    `plugins/marketplaces/fx-claude-config` (symlink or directory) is a stale
    install location → `WARN` to remove it; it never counts as the marketplace
    being present. A real directory at `~/.claude/skills/<name>` for a skill the
    install clone ships blocks that skill's link, so agents run a stale copy
    (Story 35.2-017) → `WARN` naming the skills, remedy
    `./install.sh --core --replace-stale-skills`; foreign skills never count.
    A `~/.claude/skills` that is itself a symlink to anywhere but the install
    clone (e.g. an older second clone) leaves every shipped skill unlinked, and
    `install.sh --core` refuses to write through it (Story 35.2-019) → `WARN`
    naming the target, remedy: replace the symlink with a real directory,
    keeping its `synced/` folder, then re-run `./install.sh --core`.
  - **Installed controller vs checkout** (Story 15.1-004) — compares
    `sdlc.__version__` (the PATH-installed `uv tool install` snapshot) against
    `[project].version` in the target repo's `controller/pyproject.toml` (the
    checkout). A merge to `main` never updates an already-installed tool, and
    the version badge in the dashboard was the only prior tell — this reports
    the disagreement everywhere doctor runs. Equal → `CLEAN`. Installed behind
    the checkout → `WARN`, remedy `bash scripts/install-controller.sh` then
    `sdlc dashboard --restart`. Installed *ahead* of the checkout → `WARN` too
    (the two disagree either way), but the remedy names the other side
    (`git pull` the checkout) — never a reinstall that would go backwards. A
    target repo with no `controller/pyproject.toml` (any project `sdlc` is
    pointed at that is not this framework) declares no controller version, so
    the check is **not applicable** — always `CLEAN`, never `WARN`/`FAIL`.
    Offline by construction: it reads only the local `pyproject.toml` with
    `tomllib`, no network or `gh`/git call. `sdlc build` and `sdlc fix` run the
    same comparison at preflight — see
    [Harness capability probe and preflight](#harness-capability-probe-and-preflight-story-205-001)
    below — so the warning lands before any agent is dispatched, not only when
    someone happens to run `doctor`.
  - **Ledger schema + integrity** — the ledger opens read-only and every
    `_MIGRATIONS` version is applied. Behind / pre-migration-framework → `WARN`
    (auto-migrates on the next `sdlc` verb); unreadable/corrupt → `FAIL`. No
    ledger yet is `CLEAN` ("nothing built").
  - **Development queue** (`sdlc/queue.py`, Story 32.1-001) — the host-level
    `queue.db` `sdlc build/fix --enqueue` and `sdlc queue` write to opens
    read-only, every migration is applied, and job counts by lifecycle state
    (`queued`/`running`/`parked`/`done`/`failed`/`cancelled`/`blocked`/
    `needs_attention`) are reported. Same
    severity ladder as the ledger check: behind / pre-migration-framework →
    `WARN`; unreadable/corrupt → `FAIL`; no queue yet ("nothing enqueued on
    this host") → `CLEAN`.
  - **Stuck / stale runs** — reuses the registry's pid logic
    ([the run registry](#the-run-registry-cross-repo-discovery)): an
    `IN_PROGRESS` run whose pid is dead derives `DEAD` → `FAIL` (remedy
    `sdlc reconcile` then `sdlc runs --prune`); a ledger run `IN_PROGRESS` with
    no registry liveness and no activity for >6h → `WARN`.
  - **Config validity** — the packaged JSON schemas and the managed
    `settings.json` parse. A malformed file → `FAIL`.
  - **Ledger-vs-logs usage agreement** (Story 28.1-001) — the share of
    *verifiable* stage attempts across the last 5 runs whose recorded usage
    matches its session log within tolerance, plus every residual disagreement
    and its reason (`still-divergent`, `log-recovered`, `no-log`, `no-usage`).
    Actionable drift (`still-divergent`) → `WARN`, remedy
    `sdlc usage-reconcile --all`; the rest is reported at `CLEAN` so the metric
    is visible on every health check. Attempts whose transcript was pruned are
    counted as **unverifiable** and excluded from the rate — never reported as
    agreement. Read-only like every other check: it *reports* drift,
    [`usage-reconcile`](#usage-reconciliation-ledger-vs-session-logs) fixes it.
  - **Per-stage model attribution** (Story 28.1-002) — the share of *dispatched*
    stage attempts across the same window carrying a non-NULL `stages.model`
    (SKIPPED and still-running rows never ran an agent, so they owe no model and
    are excluded). A **`DONE` attempt on the latest run whose own transcript
    names a model it did not record is a `FAIL`**: the live recording had the
    model in hand and dropped it. A `DONE` NULL with *no* recoverable model is
    not a regression — `reconcile_run` synthesizes DONE stage rows for a
    parked-then-landed story without dispatching an agent, and a plain-text
    `SDLC_AGENT_CMD` harness names no model. Severity then follows the same rule
    as the usage check: only the `recoverable` share — NULLs whose transcript
    still names a model — is a `WARN`, remedy `sdlc model-backfill --all`. Rows
    whose model is genuinely `unrecoverable` stay `CLEAN`, because no pass can
    attribute them and warning would print a remedy that updates nothing; they
    remain counted in the coverage share and listed in the detail — never
    coerced to a placeholder. Read-only:
    [`model-backfill`](#per-stage-model-attribution-story-281-002) is the verb
    that writes.
  - **Dependencies** — one finding per external tool (`gh`, `claude`, `semgrep`,
    `osv-scanner`), each probed via `<tool> --version`. A missing tool is a `WARN`
    (it degrades a feature, not the install) with an install remedy.
- **Overall status** is the worst finding (`worst_status`: CLEAN < WARN < FAIL).
- **Exit code.** Defaults to **0** so it is safe to run anywhere; `--exit-code`
  makes a WARN exit 1 and a FAIL exit 2 so a wrapping script can gate on health.
- **`--json`** emits `{status, findings:[{check, name, status, detail, remedy}]}`
  for tooling and the markdown handoff (Story 15.1-002).
- **Overrides.** `--db`, `--claude-dir`, and `--repo-root` make every check
  point at an explicit location (used by tests and for diagnosing a non-default
  install).

## The run registry (cross-repo discovery)

The per-repo ledger (`.sdlc-state.db`) is authoritative for a single run's
detail, but it can only be found if you already know its path. To let **one**
dashboard watch builds running in several repos at once, each `sdlc build`
announces itself in a host-level **registry** (`sdlc/registry.py`).

- **Location.** `default_registry_path()` resolves `SDLC_REGISTRY_PATH` (explicit
  override, used by tests) → `XDG_STATE_HOME/sdlc/registry.json` →
  `~/.sdlc/registry.json`. It is a single JSON array of run entries.
- **Lifecycle.** `run_build` calls `Registry.register` right after `run_create`
  (entry: `run_id`, absolute `repo`, ledger `db`, `scope`, `pid`, `status`,
  `started_at`, `total`, `completed`) and `Registry.mark_finished` at clean
  close-out (stamps the terminal `status`, `finished_at`, reconciled `completed`).
  Both calls are best-effort — a registry IO error never fails a build.
- **Concurrency + atomicity.** Two builds may register at once, so every
  read-modify-write runs under an exclusive `flock` on a sidecar `.lock` file and
  commits via an atomic `os.replace` of a temp file. A missing or corrupt file
  degrades to an empty list — a damaged cache must never break discovery.
- **Stale/dead detection.** The registry is a cache, not truth: a crashed build
  leaves an `IN_PROGRESS` entry whose `finished_at` is never stamped.
  `derive_state` reports such an entry as `DEAD` when its `pid` is no longer alive
  (`os.kill(pid, 0)`), so it does not linger as in-progress forever.
  `Registry.prune` drops `DEAD` entries (and, optionally, finished ones).
- **`sdlc runs`** lists the registry view (repo, scope, derived state, progress);
  `--json` emits it for tooling and `--prune` clears crashed entries first;
  `--active` prints only live, unfinished runs, which `scripts/deploy.sh` reads
  before it reinstalls the controller (issue #944).
- **A newer run retires the stopped records of its scope** (Story 35.5-012). When
  a build, fix or resume registers, every `FAILED`, `ABORTED` or `NEEDS_ATTENTION`
  record of the same repo that the new run's scope *covers* is marked
  `superseded_by` the new run's id and reads `SUPERSEDED` (a terminal state)
  in `sdlc runs`, `sdlc runs --json`, the dashboard and the fleet `GET /runs`.
  Cover is judged on resolved story/issue ids, not scope strings: `epic-08`
  covers `08.2-004`, `all` covers an epic, but `01.1-003,01.1-004` does not
  cover `all`, and one story does not cover the epic an older run failed on. The
  older ledger is untouched. A record stays as it is when its pid is alive, when
  it is newer than the new run, or when its ledger names a branch holding commits
  not on the remote that the new run will not use (a warning names the branch).
  The mark is pushed to the fleet with `PUT /runs` (`superseded_by` on the
  record); an unreachable service never blocks the run, and the mark is pushed
  again with the run's next record push. With no fleet configured it is local only.
  `sdlc queue runs prune <id>` stays the manual tool for a bogus record.

## The queue scheduler (`sdlc queue run`, Story 32.1-002)

`sdlc build --enqueue` / `sdlc fix --enqueue` only *record* a job. `sdlc queue
run` is what drains them: a foreground loop (`sdlc/scheduler.py`) over
`queue.py` + `registry.py` that starts each job with the existing `build`/`fix`
machinery. It is deliberately thin — every job runs as a **subprocess in its own
process group**, so a job's crash cannot take the scheduler down and a stop
reaches the job's own agents rather than just its parent.

- **Claim = one guarded UPDATE.** `QueueStore.claim_job` is
  `UPDATE … WHERE state='queued' AND (lease_until IS NULL OR lease_until < now)`.
  SQLite's write lock makes it atomic, so two schedulers racing for a row
  produce exactly one winner; the loser retries the next candidate. Candidate
  *selection* (`peek_claimable`) is a separate read, because the scheduler must
  weigh a job's slot cost — something SQL cannot compute — before taking it.
- **What a job dispatches.** `sdlc <kind> <scope> <flags…>`. Two shapes reach
  the store and both must resolve to the same command: `--enqueue` freezes the
  whole argv, scope positional included, so the job re-runs byte-identically;
  `sdlc queue add build epic-3 --options '["--auto"]'` records the scope in its
  own column and *only flags* in `options`, exactly as that flag's help says.
  So the scope is prepended unless the frozen vector already carries a
  positional — replaying the `--options` vector as-is dropped it and silently
  widened the job to `build`'s `all` default. "Carries a positional" mirrors the
  parsers: any token not starting with `--`, except the value of `--harness`,
  the one two-token flag. Nothing else is injected.
- **Leases.** A claim carries `lease_until = now + 90s`, renewed every 30s
  (Hyqs's tested figures). A lease is the only thing that says "a live scheduler
  owns this job"; nothing else has to be cleaned up when one dies.
- **Reclaim and resume.** On each pass, any `running` job whose lease lapsed is
  a reclaim candidate. If its run's pid still answers (`registry.pid_alive`) it
  is **left alone** — the lease lapsed but the work did not, and two drivers on
  one run is exactly what the registry guard exists to prevent. Otherwise the
  job is reclaimed and re-entered through **`sdlc resume --run <id>`**, never a
  fresh `build`/`fix`: `resume.py` picks each story up at the stage it died in.
  A job claimed but with no run yet goes back to `queued` — nothing to resume.
- **Priority classes decide claim order.** `peek_claimable` orders by class
  (`urgent` > `high` > `normal` > `low`), then by age — FIFO inside a class. A
  job's class is *derived* when nothing says otherwise (`queue.default_priority`,
  Story 32.3-001): a `fix` job outranks a `build` job, and a `fix` on an issue
  labelled `bug` outranks one labelled `enhancement` — the same judgement
  `sdlc fix all` already makes with `_category_rank`, and it reuses `fix all`'s
  own `_is_bug` predicate so the two orders cannot drift. The four classes are
  coarser than that three-way rank, so an enhancement and an unlabelled fix share
  `high`; the classes are an operator vocabulary too (`sdlc queue prioritise
  <id> <class>`), and more of them would cost more than the ordering is worth.
  Labels are never *fetched* — `sdlc fix --enqueue 42` must stay offline and
  instant — so the label half applies where labels are already in hand
  (`sdlc queue add --label bug`) or after a `prioritise`.
- **Overlapping jobs in one repo serialise.** Two jobs in the *same* repo whose
  investigated `files_to_modify` intersect must not run at once — they would race
  the same paths. `queue.overlap_dependencies` is
  `fix_issue.build_overlap_dependencies` (issue #436) applied **once per repo**
  instead of once per `fix all` batch: the same union-find over the file-overlap
  graph, the same ascending-id chain within each connected component, the same
  path normalisation, grouped by repo first so two checkouts can never chain to
  each other however identical their file lists look. `QueueStore.overlap_holds`
  builds that graph over the *pending* jobs only (`queued` + `running`), which is
  what makes a hold release itself: the predecessor reaching any terminal drops
  out of the graph, and its successor is claimable on the next pass with no
  bookkeeping to unwind. Held jobs are filtered out of `peek_claimable` and
  stamped `reason=waiting on job N (overlapping files)`. Within a component the
  chain runs oldest-first, which outranks the priority class — a component is a
  correctness constraint, and classes order work *across* components. Nothing
  deadlocks: the head of every chain is always claimable. Today per-repo
  exclusivity already serialises a whole repo, so this constrains nothing extra.

  Be precise about what it will buy later, because the mechanism is narrower
  than "overlapping jobs never run together". It holds a job whose **recorded**
  footprint overlaps a pending peer's, and a footprint is only recorded once a
  run has frozen its plan — so two *never-run* jobs in one repo are both
  singletons, both claimable, and would both start before either footprint
  exists. Story 32.1-003, which lets two non-overlapping jobs share a checkout,
  therefore needs a start-time step of its own — investigate before claiming, or
  re-check the graph when a plan lands and yield the loser — layered *on top of*
  this graph. What this graph gives 32.1-003 for free is the returning case: a
  requeued or second-wave job held on the strength of what its predecessor
  touched last time.

  The graph's **write** side is `scheduler.ledger_plan_files`, run once per
  launch right after a job is linked to its run. It reads the `fix-plan` event
  `fix_issue` already freezes for resume (issue #547) and copies that plan's
  `files_to_modify` onto the job row with `QueueStore.record_files` — the queue
  reads the run's own public record rather than having the job subprocess write
  back, so a job stays ignorant of the queue that spawned it, exactly as
  `ledger_fix_rounds` does for the budget breaker. Two consequences worth
  stating: investigation happens *inside* the run, so a job's footprint is only
  known from the moment its plan lands (before that it is a singleton in the
  graph, and nothing is held); and the row keeps that footprint after the job
  finishes, which is what lets a requeued job be held on the strength of what it
  touched last time. A `build` job records nothing — its stories are not
  investigated up front — and is a singleton by construction.
- **Per-job budgets — the outer breaker.** Each job carries its class's budget,
  frozen onto the row at enqueue and shown in `sdlc queue list` as
  `<rounds>r/<clock>` (`5r/4h`). Two numbers, because a job runs away in two
  directions:

  | class | max fix rounds | wall clock |
  |-------|----------------|------------|
  | `urgent` | 8 | 8h |
  | `high` | 5 | 6h |
  | `normal` | 5 | 4h |
  | `low` | 3 | 2h |

  A more important job gets more rope, which is the point of having classes.
  `SDLC_QUEUE_MAX_FIX_ROUNDS` / `SDLC_QUEUE_WALL_CLOCK_MINUTES` override the
  numbers host-wide for every class; a malformed or non-positive value is
  ignored rather than honoured, because disarming a breaker by typo is the one
  failure mode a breaker must not have. They are read where a budget is
  **stamped** — `sdlc queue add`, `--enqueue`, `sdlc queue prioritise` — and not
  at `sdlc queue run`, because the budget lives on the row: that freeze is what
  makes the `queue list` column the ceiling the job is actually held to, and the
  price of it is that exporting the variables before a drain changes nothing
  about jobs already enqueued. `sdlc queue prioritise` re-stamps the budget along
  with the class — leaving the old one behind would make the move a half-move,
  and it doubles as the way to reprice a job in flight. Exceeding either ceiling
  stops the job's process group, parks it **`needs_attention`** with the reason
  naming which ceiling and by how much, and fires the same `queue_job_finished`
  notification any other terminal does.

  Both ceilings are re-based when they fire, so `sdlc queue requeue` is a real
  exit and not a loop. The wall clock is measured from *this launch*, so a
  resumed job gets a fresh one rather than inheriting a dead scheduler's. Fix
  rounds are the harder half: `ledger_fix_rounds` counts every `bugfix` row the
  *run* has recorded and a requeue re-enters that same run, so a naive
  comparison would stop the resumed job on its first poll having made no
  progress at all. The breaker therefore banks the rounds burned into the job's
  `fix_rounds_baseline` column as it parks, and the cap is measured from there —
  one human decision buys exactly one more class allowance, and the breaker
  still fires an allowance later if the job is still thrashing. Only the thrash
  arm banks: a job the clock stopped has not spent its rounds, and crediting
  them would hand it an allowance it never earned. The baseline is its own
  column rather than a key inside `budget` because the two are different kinds
  of fact — `budget` is policy copied from the class and re-stamped wholesale by
  `prioritise`, the baseline is consumption measured off the ledger, and a class
  change must not erase it.
- **Two layers of retry budget, two knobs.** This is deliberately **not** the
  pipeline's own retry budget, and the two must not be conflated:

  | | `build.MAX_BUGFIX_ATTEMPTS` (=2, `MAX_BUGFIX_ATTEMPTS_SPREAD`=3) | `JobBudget.max_fix_rounds` |
  |---|---|---|
  | scope | one **story**'s bugfix loop | the whole **job** |
  | who enforces | the pipeline, from inside the run | the scheduler, from outside it |
  | read from | its own in-loop counter | the run's ledger (`stage_attempt_count`, `bugfix` rows) |
  | on exhaustion | the story ends `FAILED`; the run continues | the job is stopped and parked `needs_attention` |

  The inner knob decides when a *story* gives up; the outer one decides when the
  host stops paying for the *job* at all — a run can thrash story after story
  while every individual loop stays legal, and that is exactly the cumulative
  spend the outer breaker exists to cap (REVIEW.md item 8). The scheduler never
  touches `MAX_BUGFIX_ATTEMPTS`; it only counts the rows that loop already wrote.
- **`blocked` vs `needs_attention`.** Two parks, two causes, so `queue list`
  says which happened. `blocked` means the *run* parked itself (rate-limit
  window, approval gate) or the scheduler refused to start the job at all (stale
  installed controller). `needs_attention` means the run believed it was making
  progress and the **queue** stopped it for spending too much. Both are terminal
  and neither is a dead end: `sdlc queue cancel` retires either, and `sdlc queue
  requeue` re-arms either with its frozen options intact — as a *resume* when a
  run was already opened, so the spend so far is not thrown away.
- **Per-repo exclusivity.** Enforced twice, in the two places it has to be.
  Candidate *selection* reads `running_repos()` from the store — not from one
  scheduler's memory — and skips a busy repo; and `claim_job`'s UPDATE carries
  the same rule as a `NOT EXISTS (… state='running' AND repo = …)` predicate, so
  two `sdlc queue run` processes that both peek before either claims cannot each
  take a *different* job in one repo. The read alone was time-of-check/time-of-use;
  the claim-side predicate is what makes the cross-scheduler guarantee real. A job
  held back this way is stamped `reason=repo busy` so `sdlc queue list` says why.
  Nothing is bypassed to make a job fit: no `--allow-dirty`, no stash, no
  `--force`. (Story 32.1-003 will narrow this to *fix* jobs so two builds in one
  repo may overlap.)
- **Agent slots.** `--slots` (default 2) caps *agent subprocesses* host-wide,
  not runs. A job costs one slot, or the worker cap its own frozen
  `--concurrency=N` declares. A job larger than the cap is still run — alone —
  so an oversized job can never starve.
- **Per-job version check.** Before each launch, Story 15.1-004's
  `check_controller_version` runs against **that job's repo**. A repo whose
  installed `sdlc` disagrees with its own `controller/pyproject.toml` parks the
  job `blocked` carrying the reinstall remedy, rather than running it on stale
  code.
- **Terminal states.** A finished job mirrors its run, and the exit code alone
  is not enough to read that. The paths that pause a run *resumably* — a
  rate-limit window, the interactive cost gate, `--budget-policy=pause` — exit
  non-zero but deliberately skip `finalize_run` so `latest_resumable_run` can
  still find the run, which leaves the registry record **open** (`finished_at`
  empty, status still `IN_PROGRESS`). So: exit 0 → `done`; a non-zero exit whose
  run record is still open → `blocked` (parked, resumable — calling that
  `failed` would bury it); a terminal that still needs a human
  (`AWAITING_APPROVAL` / `NEEDS_ATTENTION`, and `RATE_LIMITED` should a future
  writer put it there) → `blocked`; otherwise `failed`. An `AWAITING_APPROVAL`
  run whose change request is knowable is the one exception — it becomes
  `parked`, not `blocked` (see the approval park below). A `blocked` job is not a
  dead end: `sdlc queue cancel` retires it and `sdlc queue requeue` re-arms it
  with its frozen options intact — and if it already opened a run, the requeue
  returns it to `running` with an expired lease so the next drain **resumes**
  rather than restarts it. A run whose stories are all terminal
  (`BLOCKED`/`FAILED`, e.g. an investigation park) has nothing to resume, so the
  drain restarts the scope as a fresh run instead (#716).
- **Notify.** Each terminal fires the existing Telegram path under its own
  `queue_job_finished` event. Deliberately *not* `run_finished`: a drained job's
  own subprocess already emits that for its run (`finalize_run`), inheriting the
  scheduler's environment and credentials, so reusing the name meant every job
  announced itself twice. The queue event names the job (`queue job 7 (build
  epic-3)`) and is the one that also covers a job parked before any run started.
- **One rate-limit window for the whole queue (Story 32.2-001).** FX runs every
  repo on one Max subscription, so a closed window is a property of the *host*,
  not of the run that happened to find it. Each pass asks the queue one question
  — which `running` jobs' runs are parked `RATE_LIMITED` in their own ledgers? —
  and caches the *latest* reset epoch any of them recorded as the queue's
  `paused_until` (one `queue_pauses` row per pool — a single pool-less row on a local queue; see
  *Pause per subscription pool* below). Every park is read, not
  just the first: parked jobs routinely outnumber free slots, and a window sized
  off one park would be lifted while another's ledger still records a later
  reset — a second pause, from evidence the resumed job had already disproved.
  While it holds, `_fill_slots` claims **nothing**, fresh
  or resumed; jobs already in flight are left alone, because a run that parked
  itself knows how to wait. Once it passes the pause is cleared and the parked
  job is re-entered the ordinary way — `sdlc resume --run <id>` through the
  reclaim path — so the queue resumes itself rather than waiting for the next
  `sdlc queue run`. That is also why a one-shot drain stays alive across a
  window instead of exiting.
  - **Nothing here detects a rate limit.** `rate_limit.py` is pure and
    `build.py` already writes the verdict per run; the queue only *caches* the
    reset. The ledger stays the single source of truth.
  - **A job whose run parked is not terminal.** Its claim is handed back the
    `release_claim` way (state `running`, lease expired), never stamped
    `blocked` — that would need a manual `sdlc queue requeue` to undo.
  - **Announced once.** `QueueStore.pause_dispatch` returns whether *this* call
    opened the window, so a second repo hitting the same wall is silent: one
    `queue_paused` notify and one `queue_resumed`, not one per job. A later
    signal carrying a longer wait extends the window; a shorter one never
    shortens it.
  - **Attributable pings (35.4-004).** `notify.py` takes two optional fields:
    `worker` (defaults to `SDLC_WORKER`, which `queue run --worker` hands each
    job) renders `worker=<name>`, and `pool` renders `pool=<name> resumes <time>`
    on `queue_paused`/`rate_limited`. Both are absent in local mode, where the
    message is unchanged.
  - **A served window's evidence is spent.** Only as many parks as there are
    free slots get resumed, so the rest stay `running` with a ledger that still
    says `RATE_LIMITED`. Lifting the pause therefore re-words their `reason`
    from "waiting for the shared window" to "awaiting a free slot", and
    discovery skips that second wording. Without it a leftover park re-opened a
    *second* window from the same limit — harmless once a recorded epoch had
    passed, but a reset-less park's window is a sliding `now + max_wait_s` that
    can never be over, and an early probe reopen leaves every epoch still in
    the future. Either case idled the queue another full window per leftover
    repo. A park recording a reset *beyond* the window just served keeps it (a
    job in flight when the pause opened can hit a genuinely later limit), and a
    run that re-parks after its resume is stamped afresh by the reap path, so
    the next real window still opens.
  - **No reset time?** A usage-limit with no retry-after pauses for the run's
    own configured `rate_limit_max_wait_s` (~one Max window, the same
    conservative "assume a full window" heuristic `seconds_until_reset` uses).
    That is a *guess*, so it only sizes the window when no parked run recorded a
    real reset — otherwise a five-hour blind cap would outrank the evidence.
    Either way the held queue re-probes the live API on a 5-minute throttle by
    **reusing** `build._probe_parked_reset` — same function, same
    never-fail-open contract (only `AVAILABLE` reopens; `UNAVAILABLE` and
    `UNKNOWN` keep the window shut), and the verdict lands in the parked run's
    own ledger so a queue-side check and a resume-side one read identically.
  - **Surfaced as queue state.** `sdlc queue list` prints one banner above the
    table (and `--json` carries it under `pause`); the dashboard renders the
    same field as one banner. Never N parked rows.
  - **Operator-declared reset (Story 32.2-003).** `sdlc queue unpause
    [--dry-run]` is for after FX resets the Max limit or switches subscription.
    It trusts the operator — no probe (after a switch the last probe result is
    meaningless): `sdlc/unpause.py` deletes the `queue_pauses` row(s) and, for every
    registry run (`Registry.records()`, every repo) that is unfinished, not live
    and `RATE_LIMITED`, appends a config event without `rate_limit_reset_at`,
    moves its `RATE_LIMITED` stories and the run back to `IN_PROGRESS`, and logs
    an `events` row with `source="operator"`. Clearing the run status matters as
    much as the epoch: discovery reads a `RATE_LIMITED` run with no epoch as a
    reset-less park and would reopen a `max_wait_s` window from it. A live
    `queue run` needs no signal — it re-reads the row and the ledgers every
    pass, so it resumes within one poll. The safety net is the next dispatch: a
    window that is still closed re-parks the run with a fresh reset and the
    queue re-pauses once, exactly as above. Each clear is recorded in
    `queue_pause_clears` (timestamp, reason `operator`, the pause it dropped,
    runs cleared). Nothing paused or parked prints "nothing to clear" and
    writes nothing; `--dry-run` lists and writes nothing.
- **The dashboard needs no change.** The job's subprocess registers itself the
  way any `sdlc build` does, so a queued job appears as an ordinary run. The
  scheduler never writes to the registry; it only reads it (joining a child's
  pid to its `run_id`, which is what makes resume-not-restart possible).
- **Ctrl-C.** Children are stopped first (SIGTERM → SIGKILL on the process
  group, with headroom), leases released second — the reverse order would invite
  a second scheduler onto a still-live run. A job that never started a run goes
  back to `queued`; a job with a run stays `running` with an expired lease, so
  the next drain resumes it. Exit code 130.
- **Daemonising is out of scope here.** The documented path is the Epic-30
  30.3-001 LaunchAgent pattern (KeepAlive, standard logs, secret from the
  env/file convention) wrapping this same foreground verb. `--follow` keeps the
  loop alive on an empty queue so an intake — the `sdlc listen` supervisor this
  loop becomes — can enqueue into a scheduler that is already draining.

## The fleet queue service (`sdlc queue serve`, Story 35.1-001)

`sdlc queue serve --bind <tailnet-ip>:8790 --allow <login>` puts the host queue
(`queue.db`, the same file every `sdlc queue` verb reads) behind an HTTP API so
a job enqueued on one machine can be claimed on another — no second database.
It is `sdlc/queue_server.py`: stdlib `ThreadingHTTPServer`, the pattern
`dashboard.py` uses, no new dependency. Its `listen()` backlog is 64 (not the
stdlib's 5): macOS resets the overflow of a burst of simultaneous clients where
Linux retries it.

**API.** One route per `QueueStore` method of the same name; JSON in, JSON out,
errors as `{"error": "..."}`. Job responses are `JobRecord.to_dict()` — exactly
what `sdlc queue list --json` emits.

| Route | Store method | Notes |
|-------|--------------|-------|
| `GET /health` | — | `{ok, controller_version}` — a 200 means the identity gate admitted the caller; what `sdlc doctor` probes (Story 35.1-002) |
| `GET /jobs[?repo=PATH]` | `list_jobs` | `{pause, jobs}`, the `queue list --json` envelope |
| `POST /jobs` | `add_job` | `repo, kind, scope` + optional `priority, options[], labels[], host, pool, requirements{repo,origin,harness,sandbox}`; 201 |
| `POST /jobs/claim` | `claim_next` | `worker` + optional `lease_seconds, host, pools[]`; the best claimable job, or 204. Held while the queue is paused. |
| `POST /workers` · `GET /workers` | `register_worker` · `list_workers` | register a worker, or heartbeat (the same call): `worker, host` + optional `pools[], harnesses[], sandbox, repos[], slots, slots_free`; `GET` returns `{workers}` with an `online` flag each (Story 35.2-001, see below) |
| `POST /jobs/{id}/renew` · `/release` | `renew_lease` · `release_claim` | `worker` must hold the claim, else 409 |
| `POST /jobs/{id}/finish` | `finish_job` | `state` (a terminal), optional `reason`, `worker` (when given, it must still hold the claim as the state is written — the check is in the UPDATE — else 409) |
| `POST /jobs/{id}/cancel` · `/requeue` | `cancel_job` · `requeue_job` | a refused state change is 409. Cancel of a `running` held job answers 200 with the job still `running` and `cancel_requested: true` (Story 35.4-003, below) |
| `POST /jobs/{id}/prioritise` | `prioritise_job` | `priority` |
| `POST /pause` · `DELETE /pause[?pool=P]` | `pause_dispatch` · `clear_pause` | `until` (ISO-8601) + optional `reason, run_id, repo, source, pool`; returns `{opened, pause}`. `DELETE` is the bare `clear_pause` (one pool's window with `?pool=`, else every window) — no audit row, no re-arm of `RATE_LIMITED` runs — so it is not `sdlc queue unpause` |

An unknown job is 404, bad input 400, an oversized (> 1 MiB) body 413, a body
that is not `Content-Type: application/json` 415.

**Cancelling a running job (Story 35.4-003).** The queue never kills a process —
the run lives on the worker's machine. `cancel_job` on a `running` job that has a
holder sets `jobs.cancel_requested` (migration 9) and writes `cancel requested`
as its reason; a `running` job nobody holds is retired at once (the UPDATE
re-checks that no one holds it, so a job reclaimed meanwhile is flagged
instead). The holding scheduler reads the flag every pass (`_honour_cancels`,
before `_renew`, so a lease is never extended on a doomed job), stops the run through
`JobProcess.stop()` — the process-group SIGTERM→SIGKILL kill of Story 13.4-001 —
and finishes the job `cancelled` (`finish_job` accepts it as the holder's
acknowledgement), which clears the claim, lease and flag. A claim released with
the flag set (worker interrupted) retires the job rather than resuming it, and
so does a lapsed lease — but only once the run is gone too. A job whose run's
pid still answers is not retired: only its holder can stop that run, and
retiring the row under it would leave the run going, unwatched, behind a
`cancelled` row — so it stays flagged until the run ends, then is retired, never
resumed. A holder that finds its job already `cancelled` (a peer drain retired it
while the holder stalled past its lease) still stops its run. A run that stops
`AWAITING_APPROVAL` before its holder saw the flag, or after a peer retired the
job, is not parked: `park_job` leaves it `cancelled` rather than parking it for
an approval to resume. `requeue` and an approval's take-back clear
any leftover flag, so a re-armed job is never re-cancelled. The run's own ledger
is left as it stood. A `queue run` started before this change does not read the
flag — restart it after upgrading, or a cancel only waits for the run to end.
`claim_next` is `peek_claimable` in dispatch order, filtered to the caller's
`host`/`pools` (a job pinned to a `host` goes only there; a `pool` job only to a
worker serving it), then the existing guarded `claim_job` UPDATE — so the lease
transaction is still what picks the winner. A claimer that has registered as a
worker (below) is instead matched on what it registered, `requirements`
included.

Pins and requirements are honoured by `/jobs/claim` and by a drain started with
`sdlc queue run --worker`. A plain `sdlc queue run` (no `--worker`) still claims
through `peek_claimable`/`claim_job` with no `host`/`pool`/`requirements`
filter, so a plain drain on the serving host takes a job pinned elsewhere, and
reclaims a fleet claim whose lease lapsed. Do not run a plain local drain on the
serving host while pinned jobs are queued; run it as a worker.

### Workers and capability-matched claims (Story 35.2-001)

`sdlc queue run --worker m3max --pool claude-m3 --pool codex-shared [--host
NAME]` makes a drain a fleet worker. At start it registers
`{worker, host, platform, pools, harnesses, sandbox, repos, slots, slots_free}` and then
re-registers every 30 s (registration *is* the heartbeat), carrying the live
free-slot count (`--slots` minus the slots running jobs hold):

- `harnesses` — the bundled registry's enabled harnesses whose CLI answers
  doctor's dependency probe (`claude`, `codex`, …);
- `sandbox` — the container runtime `--sandbox` would use (`podman`/`docker`),
  or none;
- `repos` — names of the git clones directly under `~/Work`;
- `host` — the short hostname unless `--host` says otherwise; a job's `--host`
  pin matches it;
- `platform` — `platform.system().lower()`, `darwin` or `linux` (Story
  35.2-015, queue.db migration 19; `sdlc queue workers` shows it, `-` for a
  worker that predates it);
- `pools` — free-form and declared, never detected, because only the operator
  knows which subscription a machine is signed in to. The recommended names are
  `claude-m3`, `claude-shared` and `codex-shared`. A declared `codex-shared` is
  still advertised only while the `codex` harness is (Story 35.2-008): a codex
  stage needs both, so a worker may declare it before Codex is installed.

**Online/offline.** A worker silent for three heartbeats (90 s) is `offline`
(`sdlc queue workers`). On every registration and claim the service cuts the
leases of jobs held by offline workers to now, so they surface as expired
running jobs for whoever drives the queue — which still checks the run's pid
before resuming, so a worker that only lost its network loses nothing.

**Eligibility.** A job needs: its `host` pin to equal the worker's host; its
`pool` to be among the worker's; `requirements.repo` to be among its repos —
unless the job also records `requirements.origin`, which any worker can clone
it from before dispatch (Story 35.2-002, below), so every job `--enqueue` puts
on the fleet from a repo with a remote leaves the repo need out;
every `requirements.harness` to be among its harnesses (`harness` may list
several, `claude,codex`); and `requirements.sandbox` to be met (`true`/
`container` = any runtime, `podman`/`docker` = that runtime, `false`/empty = not
needed). A job with `codex` among its harnesses also needs the `codex-shared`
pool. A job whose `requirements.platform` lists platforms (Story 35.2-015) needs
a worker on one of them — `platform linux` in `no eligible worker (needs …)`;
a worker that never reported a platform may run it, and a job without one runs
anywhere. A worker with no free slot claims nothing.

**Ordering.** Eligible first, then *least loaded*: a worker defers a job when
another online, eligible worker has strictly more free slots (a tie goes to
whoever asks first); then the usual priority class, then age. A claimer that
never registered keeps the 35.1-001 rules (host and pool only).

**Unsatisfiable jobs.** When no *online* worker can run a queued job, it stays
`queued` and its `reason` reads `no eligible worker (needs repo X, sandbox)` —
the needs nobody has, or all of them when each is met somewhere but never
together. It is stamped on enqueue and re-judged on every heartbeat and claim,
and cleared the moment a capable worker appears. Only `sdlc queue list`'s reason
line and `--json` carry it; a host that never registered a worker is untouched.

### Resident worker on the M3 Max (Story 35.2-004)

`templates/launchd/com.fxmartin.sdlc-worker.plist` runs `sdlc queue run --worker
m3max --pool claude-m3 --pool codex-shared --dashboard-url
http://<tailnet-ip>:8787 --follow` as a LaunchAgent so the Mac
drains its queue from login on. It has the 35.1-003 service's shape (an
absolute argv, a pinned environment, launchd's own log keys). The install in
the template's header fills its `__HOME__`, `__USER__` and `__TAILNET_IP__`
placeholders with
`sed`, writes the result to `~/Library/LaunchAgents/` and loads it with
`launchctl bootstrap gui/$(id -u)`. It starts at load — at login, not at boot:
an agent runs in the user's session, where the keychain holding its jobs'
Claude login lives, so after a reboot (FileVault allows no auto-login) nothing
drains until you log in — and `KeepAlive` restarts it on any exit (throttled
to 30 s). `--follow` keeps the drain heartbeating while idle, which is what
keeps it `online`.

- **Logs** go to `~/.local/state/sdlc/worker.log`: `StandardOutPath` and
  `StandardErrorPath` name the same file, so progress and errors read in order.
  launchd does not create the directory; the install's `mkdir -p` does.
- **State is pinned.** launchd starts the worker with a bare environment, which
  resolves `~/.sdlc/queue.db` and `~/.sdlc/registry.json`. The plist sets
  `SDLC_QUEUE_PATH` and `XDG_STATE_HOME`, so the worker and every job it
  launches use `~/.local/state/sdlc/` — the files a shell exporting
  `XDG_STATE_HOME=$HOME/.local/state` reads with `sdlc queue`, `sdlc doctor`
  and the dashboard. macOS sets no `XDG_STATE_HOME`, so export it in your shell
  profile, as the template's header says: otherwise `sdlc queue add` and
  `--enqueue` write `~/.sdlc/queue.db`, which the worker never drains, and its
  runs stay off this shell's dashboard.
- **Interactive priority.** Each job is the agent's child and inherits its
  launchd resource class, so `ProcessType` is `Interactive`. `Background` (the
  queue service's class) means low CPU priority and throttled disk I/O, on
  Apple Silicon efficiency cores only, and even the unset default throttles CPU
  and I/O; either would push a long build towards its queue wall-clock budget.
- **Awake while a job runs.** On macOS (`platform.system() == "Darwin"`, with
  `caffeinate` on PATH) a worker prefixes each job it launches with
  `caffeinate -i`, so the idle-sleep assertion lives exactly as long as the job
  and the Mac may sleep between jobs. `-i` holds off idle sleep only: closing
  the lid still sleeps the MacBook unless it runs in clamshell mode (on power,
  with an external display), so keep the M3 Max open or docked. Elsewhere
  nothing is added, and on Linux nothing is needed: the Hetzner dev box is a
  server that never idle-sleeps, so neither `caffeinate` nor `systemd-inhibit`
  wraps its jobs (Story 35.2-008 — see "Linux worker on the Hetzner dev box"
  below). A plain drain without `--worker` is not wrapped. The wrapper
  must *become* the job: the queue links a job to its run by the pid it
  spawned and reads the job's state from that process's exit code.
  `caffeinate` keeps both (its original process execs the job while a forked
  child holds the assertion); `systemd-inhibit` runs the job as its child, so
  it could never have been a drop-in.
- **Stopping it.** launchd stops the worker with SIGTERM (`launchctl bootout`,
  which every reinstall of the plist runs, or `kickstart -k`), and the drain
  takes it as it takes Ctrl-C: it stops each running job (SIGTERM to its
  process group, SIGKILL after 10 s), releases its lease and exits 130.
  Unhandled, SIGTERM would kill the worker alone — each job runs in a session
  of its own, out of reach of launchd's process-group cleanup — and leave its
  jobs running with no budget, no slot and their rows `running` on a live
  lease. `ExitTimeOut` is 60 s: stopping two jobs one after the other can take
  40 s, and launchd's default (typically 20 s) would SIGKILL the worker
  part-way.
- **Which queue it drains (Story 35.2-005).** Without a fleet URL the worker
  drains this Mac's own `queue.db`. With one — `SDLC_QUEUE_URL` in the plist's
  `EnvironmentVariables`, or `queue_url:` in `~/.sdlc-fleet.yaml`, which the
  agent reads as the user — it drains the fleet queue on home-lab through
  `QueueClient` (see "The scheduler over HTTP" below), so a job enqueued from the
  XPS runs here. Put `SDLC_QUEUE_TOKEN` in the plist too if the Mac has no
  Tailscale CLI for the service's identity gate.
- **Upgrades.** The guard (Story 15.1-004/32.1-004) compares a checkout
  with the version the worker *imported*, so a resident `--follow` worker would
  otherwise park every framework job on its own staleness and never exit. Each
  pass a worker re-reads the installed controller version
  (`installed_controller_version`); once it differs from the one it runs, the
  worker claims nothing more (fresh or parked) and heartbeats no free slot, so
  peers stop deferring to it; it lets its in-flight jobs finish and exits
  **75** — which `KeepAlive` turns into a restart on the new code. Queued jobs
  are left untouched for the restarted worker. Its own `--self-update` counts
  too: that points the guard at the new install, but the process still runs
  the scheduler it started on. An unreadable
  install (mid-reinstall) is never a reason to restart. When the install itself
  is behind the checkout, a restart cures nothing: the per-job guard still
  parks the job `blocked` with the reinstall remedy, and the worker exits once
  that reinstall lands. A plain drain without `--worker` never probes.
  Reinstall while the worker is idle (nothing `running` in `sdlc queue list`):
  `uv tool install --force` replaces the environment its running jobs still
  import from lazily — the hazard `--self-update` (#709) defers around.
- **`sdlc doctor`** adds a `Fleet worker` finding on a machine that has the
  LaunchAgent installed. It asks the store the plist pins (resolved from the
  plist's `EnvironmentVariables`, as for the 35.1-003 service), not the
  shell's: `CLEAN` when a worker for this host is registered there and online;
  `WARN` when it is, but this shell's `sdlc queue` resolves a different file,
  with the `SDLC_QUEUE_PATH` to export, or a fleet queue this shell enqueues to
  that the worker's plist does not point at; when the plist (or
  `~/.sdlc-fleet.yaml`) names a fleet queue the service is asked instead of the
  file; `FAIL` when none has registered, it has
  gone offline, or the plist or the store cannot be read (a corrupt `queue.db`
  is a finding, never a doctor crash). A machine without the plist gets no
  finding. It looks for `~/Library/LaunchAgents/com.fxmartin.sdlc-worker.plist`
  (`default_worker_plist`); `run_doctor(worker_plist=…)` overrides that, as
  `queue_service_plist` does for 35.1-003. Beside it, the **Worker dashboard**
  finding (Story 35.4-006) checks that the dashboard the worker advertises with
  `--dashboard-url` answers — see the fleet run registry below.
- **Self-check before registering (Story 35.2-007).** Over ssh the worker's
  disk and Keychain checks all pass — sshd carries disk access and sees no
  dialogs — while the same agent under launchd stalls on a macOS dialog (Keychain,
  Privacy & Security) or reads `~/.claude` through a TCC-protected folder
  (`~/Documents`, `~/Desktop`, `~/Downloads`, a cloud-drive root) and is denied.
  The cost used to be a 300 s stall per agent, found only after two failed fleet
  jobs. So the worker runs the check itself, from its own process context
  (`sdlc.worker_selfcheck`), before its first registration: first a path test on
  `os.path.realpath` of `~/.claude` and of its `settings.json`, `CLAUDE.md`,
  `hooks`, `commands`, `agents` and `skills` (macOS only; it fails fast with
  `~/.claude/settings.json → ~/Documents/…: launchd agents cannot read TCC protected
  folders; move the checkout (nix-install: ~/.config/nix-install)`), then one real
  turn — the 34.1-002 entitlement probe, `claude -p ok --model <haiku id>
  --output-format json` — under a 90 s cap that kills the probe's whole process
  group. A completed turn registers the worker. A probe with no output in 90 s does
  not: the worker logs `worker self-check failed: agent produced no output in 90s —
  a dialog is probably waiting on this Mac …` (once per distinct cause), stays up
  unregistered and claiming nothing — `KeepAlive` never restart-loops it — retries
  every 60 s and registers the moment a probe completes, i.e. once the dialog was
  answered. The heartbeat carries `self_check: {ok, at, reason}` (`workers.self_check`,
  migration 13): `sdlc queue workers` reads `online — cannot run agents: <why>` and
  `0/N` slots for a worker whose probe failed, and the matcher gives it no free slot
  and does not defer to it. The worker also records each result, and where it ran,
  in `~/.local/state/sdlc/worker-self-check.json`; **`sdlc doctor`** adds a
  `worker-self-check` finding beside `Fleet worker` — the last probe result, its
  timestamp and the TCC verdict — which is `CLEAN` only when that probe completed
  from the LaunchAgent, not from the shell doctor runs in. A plain drain without
  `--worker` never probes.
  **A failed probe names the real error (Story 35.2-013).** The probe runners keep
  stderr *and* stdout, so a benign warning on stderr (`[claude-code:unrecognized_model]`)
  cannot hide the answer on stdout. The reason is the `result` of the `"is_error": true`
  JSON the CLI printed (e.g. `Not logged in · Please run /login`); for non-JSON output
  it is the first line that is not a known benign warning. On macOS, a "Not logged in"
  failure while `security show-keychain-info` reports the login Keychain locked reads
  `login Keychain is locked … run security unlock-keychain` instead. The heartbeat,
  `sdlc queue workers` and the worker log all carry that one reason; the entitlement
  probe (`model_probe.classify_probe`) reads both streams too.
  Beside the probe, doctor's **`worker-keychain`** check (Story 35.2-014) reads
  `security show-keychain-info ~/Library/Keychains/login.keychain-db`: `CLEAN` for
  `no-timeout`; a `timeout=<n>s` or `lock-on-sleep` is a WARN — the Keychain holds the
  Claude login, so the worker drops out when it locks — remedied by `security
  set-keychain-settings ~/Library/Keychains/login.keychain-db` (no flags: no
  auto-lock, no lock on sleep). A Keychain locked right now cannot be read ("User
  interaction is not allowed"): a WARN naming `security unlock-keychain`. Linux and a
  Mac without the worker LaunchAgent skip it; it is never a FAIL.

`--worker` drives the scheduler on the queue this host owns (`SDLC_QUEUE_PATH`) or,
with a fleet URL, on the service's (Story 35.2-005). The registry (`workers`
table, migration 7) lives with the jobs it serves.

**Repo auto-sync before dispatch (Story 35.2-002).** `sdlc build --enqueue`,
`sdlc fix --enqueue` and `sdlc queue add` record the clone's `origin`
(`git remote get-url origin`) in the job's `requirements` — offline, so a job
is self-describing; on a fleet queue it rides with 35.3-001's `repo`/`harness`/
`sandbox`, on a local one alone — and without credentials
(`strip_remote_credentials`, the one helper both paths use): a job is stored,
served to every queue client and printed by `sdlc queue list`, so an http(s)
URL loses its whole userinfo (`https://oauth2:<token>@…`, or a GitHub token
alone in the user slot) and an ssh URL keeps its `git@` user but no password.
A recorded origin also meets the job's `repo` need (see *Eligibility*): a
worker without the clone may take the job, since it clones it. A `--worker`
drain then prepares the clone *after* claiming a fresh job and *before*
launching it (a resumed run re-enters its own tree and is never synced):

1. the clone is the job's own path if that directory exists on this host, else
   `~/Work/<name>` — a path recorded on another machine means nothing here.
   Under either name the clone must be free of every *other* live job, and of
   every live run in the host registry (unfinished, its pid answering): the
   sync checks out and fast-forwards it, a write to the shared checkout that
   the claim's build/build overlap (Story 32.1-003) assumes no job makes
   mid-run — and a `fix`, or a `--sequential` build on `feature/<id>`, works in
   that very checkout, whether the queue launched it or FX did by hand. So a
   clone in use sends the job back to `queued` with `repo busy`, before git
   touches it, and the job then waits for that clone *unclaimed* — it is not
   claimed and handed back on every poll — so two builds in one repo take
   turns on a worker;
2. absent clone → `git clone -- <recorded origin>` (an origin starting with `-`
   is refused; git reaches an `http(s)` forge only through the forge CLI —
   see *Non-interactive git access* below); a clone cut short — timed out, or Ctrl-C — has its
   half-written directory removed, since git killed mid-way cannot;
3. the clone's `origin` must be the recorded one (compared by host + path, so
   `git@host:o/r.git`, `ssh://…` and `https://…` agree) — otherwise the job is
   parked `blocked` with `origin mismatch: <path> has origin A but the job
   records B`, both shown without credentials;
4. a tracked-dirty tree (`dirty_tree_paths`; untracked scratch is ignored) sends
   the job back to `queued` with a `DIRTY_WORKING_TREE` reason — the #590 rule,
   never a stash — to be retried once its wait is up (see *Retries* below);
5. `git fetch origin && git checkout -q <default> && git merge --ff-only
   origin/<default>`, where `<default>` is the branch `origin/HEAD` names — the
   ref the build cuts story branches from (Story 23.2-001) — else `main`; a
   default branch that cannot fast-forward parks the job `blocked`, untouched
   (the reason says "diverged" only when `merge-base --is-ancestor` confirms it
   — a merge also aborts on local changes to the exempt progress render). A
   checkout or merge that fails on a lock another git process holds (an IDE
   refreshing its status: `….lock': File exists`) clears on its own, so that
   job goes back to `queued` instead. A fetch or clone that fails or times out
   is the forge, not the job — down, rebooting, a credential to renew — so the
   job goes back to `queued` with git's error as its reason, and every job on
   that origin waits on the forge with it; a forge outage leaves the queue
   `queued`, never `blocked`;
6. the scheduler renews the claim (and every running job's lease the sync held
   up) before launching — a peer that reclaimed the job during a slow clone owns
   it, so it is neither launched twice nor parked by the scheduler that lost
   it (a `blocked` refusal is stamped only while the claim is still its
   own; a refused sync renews the running jobs' leases too) — then records the
   clone path as the job's `repo` and the resulting sha as its `synced_sha`
   (migration 12, in `sdlc queue list --json`), and launches the job there.
   Run attach, resume, reconcile and the approval probe all read `repo`, so
   they follow the clone, not the path the enqueuing machine recorded.

**Non-interactive git access (Story 35.2-006).** A worker has no one at its
screen, so its fetch and clone never prompt. For an `http(s)` origin git runs
with `-c credential.helper=` (clearing every inherited helper, so the user's
`osxkeychain` is never consulted — the first fleet job hung for minutes behind
its Keychain dialog while its lease kept renewing) then `-c
credential.helper=!glab auth git-credential` (`gh` for a GitHub host) and `-c
core.askPass=` with `GIT_ASKPASS`/`SSH_ASKPASS` dropped from its env (git asks
an askpass program before it honours `GIT_TERMINAL_PROMPT=0`, and an IDE
terminal exports one), plus `GIT_TERMINAL_PROMPT=0` and the
`GITLAB_HOST`/`GLAB_CONFIG_DIR` (or `GH_HOST`) that `issue_host` sets for a
plaintext instance. ssh and local-path origins are left to git. Any `http(s)`
host but GitHub is taken for a GitLab, so a clone from another forge (Gitea,
Bitbucket) is refused with a `glab` remedy that cannot help — give it an ssh
origin. Two guards turn a hang into a refusal back to `queued`:

- **No credential.** If the fetch or clone fails the way git does when its
  helper had nothing and prompting is off (`terminal prompts disabled`, a 401),
  the job is refused with `worker <name> cannot authenticate to <host> (glab
  auth login --hostname <host>)`. The scheduler flags the host
  `forges: {<host>: false}` on a heartbeat of its own — `forges` rides the
  worker registration (queue.db migration 15) — and the matcher stops offering
  that worker jobs whose origin is on it (`forge credential for <host>` in
  `no eligible worker (needs …)`; a host a worker never reported is "may try").
  The refusal reason is kept on the job rather than overwritten by that stamp,
  and shows in `sdlc queue list` and beneath the job's row on the dashboard's
  queue panel. The worker looks for a login again every 5 minutes (`<cli> auth
  git-credential get`, a local read; an empty `password=` counts as none) over
  the scheme its clone uses — a host flagged at start-up included, since an
  `http://` GitLab's login is read through the private `GLAB_CONFIG_DIR` — and
  clears the flag when it finds one.
- **Stall.** Every sync git call runs in its own process group. Fetch and
  clone — the calls that can wait on a credential — run with `--progress` (the
  clone without `-q`, which would leave its checkout, and off http its download,
  silent despite it), so a healthy transfer talks throughout, and 60 s with no
  output kills the group (SIGTERM, then SIGKILL) and refuses the job with
  `repo sync stalled`; the
  sync's keepalive is joined before the refusal, so a stalled sync's lease is
  never renewed past it. Local plumbing (`status`, `checkout`, `merge
  --ff-only`) is silent on a pipe however long a big tree takes, so it is held
  only to the 120 s timeout, never to the silence limit. A fetch or clone that
  fails after its transfer began is refused with git's `fatal:`/`error:` lines
  alone, not the meters `--progress` redrew with `\r` ahead of them; output with
  no meter in it is kept whole.

`sdlc doctor` on a machine running the resident worker reports a *Forge
credentials* finding: for each forge host its clones under `~/Work` sit on,
whether the CLI credential is present and usable non-interactively, with the
`glab auth login --hostname …` remedy when not.

**Retries.** A refusal that clears on its own — a dirty tree, a held lock, a
forge that failed the fetch or clone — is not retried on the next poll: every
2 s, one job would cost a claim and a `git status`, or a fetch that holds the
drain for up to the git timeout, for as long as the cause lasts. It waits 30 s
instead, doubling per refusal up to 10 min, and a sync that succeeds resets the
wait. A dirty tree or a lock holds back that clone; a forge's failure holds back
every job on its origin (compared as in step 3), so an outage costs one fetch
per wait, not one per queued job. A job held back is left unclaimed and its
reason names the refusal it waits on, one it may never have hit itself. The
waits are the worker's own view — its clone, its credentials, its route to the
forge — kept in memory: a new `sdlc queue run` tries every job at once, and a
plain drain never stays up to wait one out (the job stays `queued` for the next
run, like any refused job), while a `--follow` worker retries it when its wait
is up. A clone in use waits for the clone instead (step 1).

**A slow forge.** The sync runs inline in the drain loop, and a fetch or clone
may take up to the 120 s git timeout — longer than the 90 s lease and the 90 s
offline window. So while one is in flight a side thread (`_kept_alive`, every
10 s) heartbeats, renews the running jobs' leases and holds the claim being
synced for: a peer never reads the worker offline, nor reclaims and relaunches
its work, mid-sync. Reaping, budgets and cancels still wait for the git call to
return, which the retry wait keeps to one call per origin per wait. A first
clone that cannot finish inside the timeout is retried and so never completes —
clone such a repo under `~/Work` by hand once. Ctrl-C mid-sync hands that job's
claim back with the rest, rather than leaving it to lapse.

A job that records no origin (enqueued before this story, or from a repo with
no remote) and a drain without `--worker` are not synced.

**Single writer.** The service's handlers take one write lock, so within the
service a claim's peek-then-UPDATE never interleaves with another's. It is not
the only writer: local `sdlc queue` verbs and `sdlc queue run` still write
`queue.db` directly. What makes concurrent `/jobs/claim` calls — and any local
claimer — give each job exactly one winner is `claim_job`'s guarded UPDATE under
SQLite's write lock.

**Bind rules.** The service never binds `0.0.0.0` or `::`. `--bind` must be an IP
literal in the tailnet space (`100.64.0.0/10`, `fd7a:115c:a1e0::/48`) or
loopback (unreachable from the tailnet; for local development). Hostnames,
LAN and public addresses are refused — by the CLI and again by `make_server`.
A bind that fails (address in use, tailnet address not up) exits 2 with the
reason. Each socket read has a 30-second deadline, so a connection that goes
silent is dropped rather than holding a handler thread. The deadline is per
read, not per request: a peer that sends a byte inside every window still holds
its thread (one per connection, uncapped), and only the tailnet-only bind limits
who can do that.

**Identity model.** A request is served only when all of these hold, else it is
refused with 403 and a `WARNING` log line naming the peer and the reason:

1. the peer address is on the tailnet (an IPv4-mapped IPv6 peer is judged as its
   IPv4), and
2. either it presents `Authorization: Bearer $SDLC_QUEUE_TOKEN` — the shared
   secret for a host without the Tailscale CLI — or `tailscale whois --json
   <peer-ip>` returns a `UserProfile.LoginName` in the allowlist (`--allow`,
   repeatable, plus comma-separated `SDLC_QUEUE_ALLOW`), and
3. no browser sent it: it carries no `Origin` header (checked first).

Gate (3) exists because whois vouches for a machine, not a program. A browser
on an allowlisted host would lend that identity to any page it renders, and a
page can POST cross-site with no CORS preflight (a `text/plain` form, a
`no-cors` fetch) — enough to enqueue a build, pause the fleet or cancel a job.
Browsers attach `Origin` to every POST and DELETE (`null` when they withhold the
page) and a page cannot strip it; urllib, curl and the queue client never send
it. A request body must also be `Content-Type: application/json` (415
otherwise): no page can send that type cross-site without a preflight, which the
service never answers, so it backs up (3) for a client that omits `Origin`. One
gap stays open: a DNS-rebinding page can still *read* `GET /jobs`, because a
same-origin GET carries no `Origin` and browsers send the `Sec-Fetch-*` headers
only to HTTPS or localhost origins, never to `http://<tailnet-ip>`. That exposes
job metadata, never a write; closing it needs a `Host` allowlist.

The token never bypasses (1). Whois answers are cached per peer IP for 60 seconds
(errors are not cached); a whois that cannot run admits nobody. A whois that
exits 0 without JSON is a lookup that cannot run too, refused as `identity
unavailable: <the CLI's first line>`; only valid JSON without a
`UserProfile.LoginName` is `peer has no Tailscale identity`. **The Tailscale GUI
app limits this gate on a Mac:** its app-bundle CLI cannot answer under launchd
(it prints `The Tailscale GUI failed to start: … (Tailscale.CLIError error 3.)`
and exits 0, #833), so a service there identifies nobody by whois, and
`SDLC_QUEUE_TOKEN` is the supported path. With no allowlist
and no token the service refuses to start, and a non-ASCII `SDLC_QUEUE_TOKEN` is
refused too (header values arrive latin-1 decoded, so it could never match). A
gate that errors on a request answers 403, never a dropped connection. Tagged
nodes carry no user login, so they authenticate by token. On a loopback bind,
gate (1) admits loopback peers instead of the tailnet. Whois cannot vouch for a
loopback peer, so local development authenticates by token, and a loopback bind
without `SDLC_QUEUE_TOKEN` refuses to start. Add
`SDLC_QUEUE_PATH` to point the service at a non-default store.

**Resident service (Story 35.1-003).** On home-lab the service runs under
launchd from `templates/launchd/com.fxmartin.sdlc-queue.plist`: `RunAtLoad` +
`KeepAlive` (so it comes back at login after a reboot, and whenever it exits),
logs in `~/.local/state/sdlc/queue-service.{out,err}.log`, no secret in the
file. A controller reinstall does not restart it: the running service keeps the
old code until `launchctl kickstart -k gui/$(id -u)/com.fxmartin.sdlc-queue`.
The template's header documents the three substitutions and the install
commands; `nix-install` renders the same shape from the snippet below. The plist pins
`SDLC_QUEUE_PATH` because launchd's environment is bare — export the same value
in the shell so local `sdlc queue` verbs write the file the service serves.
`sdlc doctor` reads the installed plist (`check_queue_service`, finding
`queue-service`): **CLEAN** with the bind address and store path when the bind
accepts a TCP connection (or "not installed" off home-lab), **FAIL** when
nothing listens or the plist is unusable (remedy: `launchctl kickstart -k
gui/$(id -u)/com.fxmartin.sdlc-queue`, then the log the plist's own
`StandardErrorPath` names), **WARN** when the service's store is not
the one this shell's `sdlc queue` uses. The probe is a bare connect, not an HTTP
call: the API refuses unauthenticated callers and doctor stays read-only. When
the plist sets an identity allowlist, doctor also runs `tailscale whois` against
its own `--bind` address (`check_queue_whois`, finding `queue-identity`): a
lookup that fails is a **WARN** quoting the CLI's message, with
`SDLC_QUEUE_TOKEN` as the remedy. A lookup that answers, no allowlist or a
loopback bind adds no finding. Doctor asks from your shell, not from launchd, so
a CLI that only fails under launchd can still pass here. This
supersedes the 30.3-001 pattern for the queue; `sdlc listen` keeps its own.

**nix-install wiring.** The nix side lands in `nix-install` (home-lab only) and
mirrors the template. Keep the label: doctor finds the agent as
`~/Library/LaunchAgents/com.fxmartin.sdlc-queue.plist`, and its remedy and the
recovery runbook address it by that label. nix-darwin names the plist after
`serviceConfig.Label`, and its default — `org.nixos.sdlc-queue`, the convention
every other nix-install agent follows — would read to doctor as "not
installed". `homeDir`, `tailnetIp` and `allowedLogins` stand for the template's
three placeholders, and `~/.local/state/sdlc/` must be created first, as the
template's install does (an activation `mkdir -p`, like nix-install's for
`~/.local/log`).

```nix
launchd.user.agents.sdlc-queue.serviceConfig = {
  Label = "com.fxmartin.sdlc-queue"; # not nix-darwin's org.nixos.* default
  ProgramArguments = [
    "${homeDir}/.local/bin/sdlc" "queue" "serve" "--bind" "${tailnetIp}:8790"
  ];
  EnvironmentVariables = {
    PATH = "${homeDir}/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin";
    SDLC_QUEUE_PATH = "${homeDir}/.local/state/sdlc/queue.db";
    SDLC_QUEUE_ALLOW = allowedLogins;
  };
  RunAtLoad = true;
  KeepAlive = true;
  ThrottleInterval = 10;
  StandardOutPath = "${homeDir}/.local/state/sdlc/queue-service.out.log";
  StandardErrorPath = "${homeDir}/.local/state/sdlc/queue-service.err.log";
  ProcessType = "Background";
};
```

**Schema.** One additive migration (`fleet_job_columns`) adds `host` (pin),
`pool`, `requirements` (JSON) and `worker` (who holds the claim) to `jobs`, all
nullable: an older `queue.db` upgrades in place and its rows read as "run
anywhere, held by nobody". `worker` is set by the claim verbs and cleared with
`claimed_by`.

### Linux worker on the Hetzner dev box (Story 35.2-008)

The Hetzner `dev-server` (Ubuntu 24.04 x86_64, 4 CPU / 7 GB, Determinate Nix,
`systemd --user` with lingering on) drains the `claude-shared` pool as a third
worker named `dev`, beside `m3max` and `home-lab`. A shared-pool job then runs
even when both Macs are busy or gated by a GUI dialog nobody can answer
remotely; the box has no Keychain, no TCC and no outbound filter in front of its
agents. It is the same verb as the Macs' LaunchAgent with a different
supervisor: `templates/systemd/sdlc-worker.service`.

**Bootstrap** (`scripts/fleet-bootstrap.sh`, run inside the dev shell because
every tool lives there, not on the login PATH). The box starts with no clone, so
make one first at `~/Work/claude-code-config`: that is where the worker resolves
this repo's jobs ("Repo paths" below) and where `install.sh --core` points
`~/.claude`, so it must be a lasting path. Clone over HTTPS: git authenticates
through `gh` here, not an SSH key, and the worker matches origins by host and
path whatever the scheme. Besides `claude`, `gh` and `uv`, the dev shell needs
`jq` (the bootstrap reads the queue with it before restarting a busy worker),
`glab`, logged in to the local GitLab ("Self-checks" below says why the
bootstrap insists), and the scanners `sdlc doctor` checks for, `semgrep` and
`osv-scanner`: without them doctor is not `CLEAN`, and the coverage gate reports
a missing scanner `SKIPPED` rather than blocking, so a story built on `dev`
would merge unscanned — which is why the bootstrap will not start the worker
without them.

```bash
ssh -J home-lab dev-server
nix develop ~/.config/nix-dev-env -c \
  git clone https://github.com/fxmartin/claude-code-config.git ~/Work/claude-code-config
nix develop ~/.config/nix-dev-env -c glab auth login --hostname gitlab.test
nix develop ~/.config/nix-dev-env -c \
  ~/Work/claude-code-config/scripts/fleet-bootstrap.sh --queue-url http://home-lab.<tailnet>:8790
```

`install.sh --core` and `scripts/deploy.sh` are platform-neutral, but
`deploy.sh` only *updates* a plugin that is already installed and neither writes
the fleet config nor installs a unit, so the script wraps them: `install.sh
--core`; `claude plugin marketplace add` and `claude plugin install
autonomous-sdlc@fx-claude-config` when absent; `deploy.sh` (the plugin pointer
and `sdlc` as a `uv tool`); `gh auth setup-git` and `glab`'s credential helper
for the local GitLab, so git authenticates through `gh`/`glab` and
`GIT_TERMINAL_PROMPT=0` makes a missing credential fail at once;
`~/.sdlc-fleet.yaml` naming the queue (an existing file is never overwritten);
`sdlc doctor --exit-code`; and finally the unit — copied, enabled and started.
Preflight refuses, before changing anything, a box whose `gh` is logged out;
one whose `glab` is missing or not logged in to the local GitLab, unless
`--github-only`; and one without `semgrep` or `osv-scanner`, which no flag
overrides — a worker that merges unscanned work has no safe degraded mode.
`--skip-service` starts no worker, so neither of the last two refuses it.
Doctor runs *before* the unit: a worker that has not registered yet is a `FAIL`
by design, so judging the bootstrap after step 7 would fail every first run. Its
status is the script's exit status, returned once the unit is in place so a
re-run can repair a worker that is down. Two verdicts stop the run before any
unit is installed, because the worker could only restart-loop (Story 35.2-018):
a doctor that crashes — a Python traceback, such as an `sdlc` that cannot import,
or an exit other than doctor's own 0/1/2 — prints the traceback's last line and
exits non-zero, on a Mac too; and on Linux a `Fleet queue` FAIL with 403 while
neither the shell nor `~/.config/sdlc/worker.env` holds an `SDLC_QUEUE_TOKEN`
names that file (created empty, 0600) and how to fill it from the queue host
(`plutil -extract EnvironmentVariables.SDLC_QUEUE_TOKEN raw
~/Library/LaunchAgents/com.fxmartin.sdlc-queue.plist` on home-lab). Any other
FAIL — the worker not registered yet — carries on as before: only the running
unit clears it. Every step is idempotent: a second run
adds no marketplace or plugin, reloads and restarts nothing, and leaves every
file it writes byte-identical (`tests/fleet-bootstrap.bats`). `deploy.sh` does
reinstall the controller each time (`uv tool install --force`), which is
harmless: the worker restarts only when the installed *version* changes.
`--dry-run` prints the steps and `--skip-service` stops short of the unit.

**A podman that cannot build the sandbox image** (Story 35.2-016). Ubuntu 24.04
sets `kernel.apparmor_restrict_unprivileged_userns = 1`: only a binary an
AppArmor profile attaches to may create the user namespace rootless podman
needs. `/etc/apparmor.d/podman` covers `/usr/bin/podman`, not the dev shell's
`/nix/store` one, so `podman info` works and `podman build` fails with
`failed to reexec: Permission denied`. `deploy.sh`'s build error then names the
sysctl, the runtime's path and the way out; `sdlc doctor`'s `sandbox-userns`
check warns ahead of time, naming the same sysctl, podman's resolved path and
both remedies — an AppArmor profile for that path (allowing `userns,`), or
`fleet-bootstrap.sh --skip-sandbox-image`, which passes the flag to `deploy.sh`,
bootstraps the rest and leaves `sandbox-userns` out of its doctor verdict (the
flag is the answer to it, so the run still exits 0; a plain `sdlc doctor` on
the box keeps warning). The check is n/a off Linux, on a kernel without the
sysctl, and without podman; CLEAN when unrestricted or a profile attaches to
podman; never FAIL. A worker advertises a sandbox only with both a container
runtime and a pinned image (or `$SDLC_SANDBOX_IMAGE`), so a box deployed without
the image registers none and `SDLC_SANDBOX=1` jobs go to workers that can run
them.

- **The unit.** `ExecStart` is `/nix/var/nix/profiles/default/bin/nix develop
  %h/.config/nix-dev-env -c sdlc queue run --worker dev --pool claude-shared
  --pool codex-shared --follow`: the nix binary by absolute path, then the dev
  shell supplies `claude`, `gh`, `uv` and `node`; `~/.local/bin` (the `sdlc` uv
  tool) is on the unit's `PATH`. `Restart=always` (exit 75, a controller
  reinstalled under the worker, restarts it on the new code, as `on-failure`
  would too; `always` also restarts a clean exit, so the worker never stays down),
  `RestartSec=30` like the LaunchAgent's `ThrottleInterval`, `KillMode=mixed` and
  `TimeoutStopSec=60` so the worker alone gets SIGTERM and has the 40 s it needs
  to stop two jobs. It starts at boot, because `loginctl enable-linger` is on.
  Logs go to the journal: `journalctl --user -u sdlc-worker -f`. `XDG_STATE_HOME`
  is pinned to `~/.local/state`, as for the Macs.
- **Identity.** On Linux the `tailscale` CLI works unattended, so the queue
  service identifies the worker by `tailscale whois` (`tag:trusted`) and the #833
  misreport does not apply. `SDLC_QUEUE_TOKEN` is only the fallback: put it in
  `~/.config/sdlc/worker.env` (mode 0600; the bootstrap creates it empty and
  re-asserts the mode), which the unit reads through an optional
  `EnvironmentFile=-`. Never in the unit.
- **Pools are a capability of the login on the box.** The shared Max
  (`mail@fxmartin.me`, Max 20x) is `claude-shared`. The unit declares
  `codex-shared` too, but capability registration decides, not the unit file:
  a declared `codex-shared` is advertised only while the `codex` CLI is on the
  PATH — as is the `codex` harness, which a codex stage also needs — so `dev` is
  offered no codex stage until Codex is installed. To join, put Codex in the dev
  shell, log it in to the shared account and restart the worker (`systemctl
  --user restart sdlc-worker`; it reads what is installed at start-up), with no
  edit to the unit. Install it only with that login ready: registration sees
  the CLI, not the account. A `claude-shared` job goes to the least-loaded of
  `home-lab` and `dev`.
- **Repo paths.** A job enqueued from the XPS carries
  `/home/fxmartin/Work/claude-code-config`. No such path exists on `dev`, whose
  login is `fx`, so the worker resolves the clone under *its own* home —
  `/home/fx/Work/claude-code-config` — the way the Macs map it to
  `/Users/fxmartin/…`, and clones it from the job's recorded origin if absent.
  `dev` is the first worker whose user name differs from the XPS's, so this
  mapping is exercised rather than assumed (`test_repo_sync.py`).
- **Self-checks.** The 35.2-007 probe runs from the unit's own context: one real
  `claude -p ok` turn on Haiku, capped at 90 s; the TCC path test is skipped off
  macOS. The worker records where it ran (`systemd: true`, recognised by its
  cgroup being `…/sdlc-worker.service` — `INVOCATION_ID` alone would also be
  inherited by a shell started from a service). Git access needs no GUI:
  `gh auth setup-git` (run with `GH_PATH=gh`, so the helper stays a PATH lookup
  rather than a `/nix/store` path a garbage collection deletes) plus
  `GIT_TERMINAL_PROMPT=0`. The bootstrap also makes `glab auth git-credential`
  the helper for `http://gitlab.test`, after a blank entry as `gh auth
  setup-git` writes for GitHub, so a catch-all helper from `/etc/gitconfig` or
  an older `credential.helper` is never asked first. **Without that helper
  `dev` can only sync GitHub repos**, and that hurts more than it helps: most
  `~/Work` repos are private on the local GitLab, so a GitLab job `dev` claims
  fails its clone and goes back to `queued` while `dev` backs off privately
  (`scheduler.py`), yet `dev` keeps reporting free slots — and a peer skips a
  job another online worker with more free slots could run (`queue.py`), so
  `home-lab` holds GitLab jobs back until it is idle. So the bootstrap will not
  make such a box a worker: with `glab` missing or not logged in there it stops
  before changing anything, unless run with `--github-only` — then pin GitLab
  jobs with `--host home-lab` until 35.2-006's forge-credential selection
  lands. The sync stall watchdog of 35.2-006 is not part of this story.
- **`sdlc doctor`.** Where there is no LaunchAgent but the unit is installed
  (`~/.config/systemd/user/sdlc-worker.service`, or under `$XDG_CONFIG_HOME`;
  `run_doctor(worker_unit=…)` overrides it), the `Fleet worker` finding reads the
  unit's environment (`Environment=` plus the `EnvironmentFile`, `%h` expanded,
  then the `sdlc-worker.service.d/*.conf` drop-ins `systemctl --user edit`
  writes, in name order, an empty assignment resetting as in systemd)
  instead of a plist, and its remedies name `systemctl --user` and `journalctl
  --user -u sdlc-worker`. `worker-self-check` is `CLEAN` only for a probe that
  completed from the unit, reads `TCC n/a (not macOS)`, and on failure points at
  the journal — there is no dialog to answer. The *Forge credentials* finding (Story
  35.2-006) reports for the unit as it does for the LaunchAgent, and so — since
  Story 35.2-010 — do `worker-dashboard` (the `--dashboard-url` in the unit's
  `ExecStart`, drop-ins included) and `fleet-agent-drift` (below).
- **Reaching the box.** The Tailscale SSH policy denies the XPS, and public port
  22 is home-IP-only. Operate it through the home-lab: `ssh -J home-lab
  dev-server`, or widen the ACL in `nix-install`.

### One command sets up a Mac worker; doctor catches drift (Story 35.2-009)

`scripts/fleet-bootstrap.sh` branches on `uname -s`. On Darwin, `--worker NAME
--pool P [--pool P ...]` renders `com.fxmartin.sdlc-worker` and
`com.fxmartin.sdlc-dashboard` from `templates/launchd/` — the templates' `sed`
install, done for you: `__HOME__`, `__USER__`, `__TAILNET_IP__` (`tailscale ip
-4`), the worker's name and one `--pool` pair per pool, plus `--host HOST` /
`--slots N` when given (which a re-run keeps from the installed worker agent: an
M3 re-rendered without its `--host m3max` would register as `m3-max` and strand
every job pinned to `m3max`) — and, with
`--queue-service` (home-lab), `com.fxmartin.sdlc-queue` (`--queue-allow LOGIN`
fills `__LOGIN__`; a re-run keeps the login of the installed agent). Linux keeps
its systemd path and gains `sdlc-dashboard.service` as a second user unit. Story
35.2-010 gives the worker unit the same `__TAILNET_IP__` placeholder, rendered into
`--dashboard-url http://<tailnet ip>:8787` from the one `tailscale ip -4` value the
dashboard unit binds: before it, `dev`'s runs reached the XPS without a dashboard
URL and read "detail unavailable". The dashboard unit is installed first, and a
changed worker unit is restarted only once `sdlc queue list --json` shows worker
`dev` with nothing running (asked with `worker.env`'s `SDLC_QUEUE_TOKEN` /
`SDLC_QUEUE_URL` when it has them) — otherwise it is left as installed, pending
restart, and the run exits 1, as on a Mac.

Each agent is compared byte for byte with what is installed:

| Installed | Result |
|-----------|--------|
| identical, loaded | left alone |
| identical, not loaded | `launchctl bootstrap` only |
| different or absent | `bootout`, written, `bootstrap`; `--dry-run` prints the `diff -u` instead |
| different, **worker with a job in flight** | `pending restart (job N running)`: file and process left for the next run; the script exits 1 |

"In flight" is `sdlc queue list --json` (the fleet queue once `queue_url:` is
configured) filtered to `state == running` on the name the installed worker
agent registered (a rename's old jobs are the ones a bootout kills); a queue that cannot
be read counts as busy, since a lost build costs more than a delayed restart. It
asks the queue the worker drains: the agent's own `SDLC_QUEUE_URL`, else
`~/.sdlc-fleet.yaml` — never the shell's `SDLC_QUEUE_URL` or `SDLC_FLEET_DISABLED`,
which launchd does not hand the worker. If
`tailscale ip -4` prints nothing the run stops in preflight, before any agent is
written: a blank host would bind every interface. The agent is booted out before
its file is replaced: the file is what a re-run and doctor judge, so a `bootout`
that fails stops the run with the old file in place, still a visible difference,
rather than a file that reads current over the old agent launchd keeps running. A
`bootstrap` launchd refuses right after the `bootout` (it may still hold the label)
is retried briefly, then fails the run naming the agent left unloaded.

No template carries a queue token, yet the M3's worker has one by hand
(`tailscale whois` fails under launchd, #833) and the client reads it only from
its environment. So the render keeps an installed agent's `SDLC_QUEUE_TOKEN` —
appended to `EnvironmentVariables` through awk's environment, never an argv
`ps` would show — installs that plist `0600`, asks the in-flight question with
the worker's own token, and masks the value in the `--dry-run` diff.

Step 6's verdict (`sdlc doctor --exit-code`) leaves out, on a Mac and (since
35.2-010) on Linux, `fleet-agent-drift` and `worker-dashboard` (`sdlc doctor --skip CHECK`): both
judge the agents step 7 is about to re-render, so counting them would exit 1 on
exactly the run that repairs them. Step 7 answers for them instead — a worker
left pending restart exits 1. `worker-keychain` is left out of step 6 too: it is
n/a until the worker agent exists, so on a first run step 6 could never show it.
The closing summary runs `sdlc doctor --exit-code --only worker-keychain` once step 7
has installed the agent, and its WARN is the run's exit status (Story 35.2-014).
Step 4 on a home-manager Mac, whose global git
config links into the read-only `/nix/store`, cannot write the credential
helpers: there it warns and goes on (the helpers belong in nix-install; the M3
uses `osxkeychain`), where it used to stop before rendering any agent. Linux
still stops. `--queue-service` assumes the queue agent is installed from its
template, as home-lab's is today; if nix-install renders it (the
nix-install wiring of the queue service, above), leave the flag off.

`sdlc doctor` closes the loop with `fleet-agent-drift` (`check_fleet_agent_drift`):
for each installed worker, dashboard and queue agent it compares
`ProgramArguments` with the template rendered for this host — `__HOME__` is the
home, the worker's own `--worker` / `--pool` / `--host` / `--slots` choices stand
(the worker's only: the dashboard's `--host` must still be a tailnet address), and
any tailnet (`100.64.0.0/10`) address satisfies `__TAILNET_IP__`, so doctor never
asks tailscale. A difference is a WARN naming the agent and its missing or
unexpected arguments, with the `fleet-bootstrap.sh` command that re-renders them
(repeating the worker's own choices).
It reads `templates/launchd/` from the checkout doctor runs in, else from the
config checkout `~/.claude/CLAUDE.md` links into (`install.sh --core`), so it
checks from `~` or any project too; a host with neither, or without any of the
agents, has nothing to report. On Linux it compares each installed
`sdlc-worker.service` / `sdlc-dashboard.service` `ExecStart` (drop-ins included)
with `templates/systemd/` the same way; nothing in those is the host's to choose,
and the remedy is the plain `fleet-bootstrap.sh --queue-url URL` the box takes.

## Using the fleet queue (`QueueClient`, Story 35.1-002)

Remote execution is additive: every queue consumer (`sdlc queue list|add|cancel|
requeue|prioritise`, `build/fix --enqueue`, `sdlc doctor`, the dashboard's
`/api/queue`) opens its store through `open_queue()` in `sdlc/queue_client.py`,
which returns the local `QueueStore` unless a queue URL is configured, in which
case it returns a `QueueClient`. Both satisfy the `QueueBackend` Protocol in
`queue.py` — the verbs the service exposes — so the callers cannot tell them
apart.

**Configuration**, highest precedence first (mirroring `.sdlc-forge.yaml`):

1. `SDLC_QUEUE_URL=http://home-lab.<tailnet>:8790` (blank counts as unset).
2. `queue_url:` in `.sdlc-queue.yaml` in the working directory.
3. `queue_url:` in `~/.sdlc-fleet.yaml`.
4. None — the local SQLite queue, exactly as before.

A URL that is set but malformed is an error, never a silent fallback to local.
The client sends `Authorization: Bearer $SDLC_QUEUE_TOKEN` when the variable is
set (the same secret `sdlc queue serve` reads); otherwise the service identifies
the machine through Tailscale.

**Failure contract.** `QueueClient` uses `urllib` (no new dependency) with a
10 s timeout and one retry on a connection error — a read after any transport
error, a write only when the connection never opened (a reset after the request
went out may mean it landed, and replaying `add` would enqueue twice). An
unreachable service or 5xx raises `QueueUnavailable`, a 403 `QueueRefused`; both
name the URL, and the CLI shows one `error:` line (exit 2). `--enqueue` with the
service down fails — it never enqueues locally — while a plain `sdlc build`
never opens the queue and does not depend on it: with a URL configured it only
pushes its run record to the fleet registry, best-effort (Story 35.4-001, below).

**Targeting the fleet (Story 35.3-001).** On a fleet queue `--enqueue` adds
`requirements` to the job — `{repo, origin, harness, sandbox}`, all strings:
`repo` is the checkout's directory name, `origin` its `git remote get-url origin`
(omitted when there is none; it is what lets a worker clone the repo) with any
URL credential stripped — `https://oauth2:<token>@host/…` is recorded as
`https://host/…`, an `ssh://` login user is kept — since the service never holds
a token and the worker clones with its own forge login, `harness`
the comma-joined set of harnesses the role routing reaches (resolved as the run
resolves it: `--harness` over the repo `.sdlc-harness.yaml` over the harness
registry's `default:`; a role none of them names counts as the built-in
`claude`), `sandbox` `container` when `--sandbox` was passed. `--host <host>` /
`--pool <pool>` (also `=` form) are enqueue-only: they are stripped from the
frozen flags and recorded as the job's `host` pin and `pool`, which the claim
matcher honours. They need a fleet queue (otherwise exit 2: nothing would honour
them), and a `--host` is checked against the hosts of the workers registered
with the service (`GET /workers`, Story 35.2-001 — a pin matches a worker's
host, not its name): unknown → exit 2 listing the registered workers, and a
service that cannot list them fails the enqueue rather than accept a pin no
worker may ever claim. A `github`/`gitlab` value, in either form, keeps its
older meaning — the forge override, handed to the run as `--host=<forge>` — so
a machine named `github` or `gitlab` cannot be pinned.

**Platforms (Story 35.2-015).** A repo whose suite passes only on some OSes
declares them beside `forge:` in its `.sdlc-forge.yaml` — `platforms: [linux]`
(`darwin`/`linux`; a bare string works, anything else fails the enqueue, exit 2)
— and its fleet jobs carry `requirements.platform` (comma-joined), which the
claim matcher holds to a worker's advertised `platform`. A `--host` whose
workers all report another platform is refused before anything is recorded,
naming both platforms with the remedy: run it locally (`sdlc build <scope>
--auto`, or `sdlc fix <issue>` — `fix` has no `--auto`) or pick a matching host
(listed when one is registered). Unpinned, the
job is recorded even when no registered worker runs a declared platform, with a
`warning:` saying so. The service must be upgraded before an enqueuer that sends
the key: an older one refuses an unknown requirement with a 400. `sdlc queue list` gained
`WORKER`, `HOST` and `POOL` columns, each as wide as its longest value.

`sdlc queue run --worker` drains it (Story 35.2-005, next section) and a bare `queue run` refuses while a fleet queue is configured; `sdlc queue unpause --pool` works against it (Story 35.2-003); `sdlc queue serve` always serves the local store.

### The scheduler over HTTP (Story 35.2-005)

`QueueBackend` (`queue.py`) is the whole surface the scheduler reads and writes —
not just the verbs 35.1 exposed — and `_Scheduler` is typed against it.
`QueueStore` is the local implementation, `QueueClient` the second full one, and
`open_queue()` picks between them, so `sdlc queue run` takes the same path with
or without `SDLC_QUEUE_URL`; without it nothing differs from the local drain.
Every verb the scheduler uses has a route on `sdlc queue serve` (listed in its
`--help`) and a client method: `peek_claimable`, `claimable_for_worker`,
`expired_running_jobs`, `due_parked_jobs`, `running_repos`, `overlap_holds`,
`get_worker`, the three lease takes (`claim_job`, `reclaim_job`,
`take_parked_job` — `409` is a lost race and reads as `None`), `park_job`,
`repark_job`, `schedule_poll`, `set_reason`, `attach_run`, `record_sync`, `record_files`,
`record_fix_rounds_baseline`, `restart_fresh`, `mark_pause_probed`, and a *raw*
`GET /pause` (an elapsed window stays listed, which is how the worker tells a
resume from never-paused). `now` is accepted and ignored by the client: the
service's clock (`make_server(clock=…)` in tests) judges every lease, so a
worker's clock skew cannot decide who owns a job.

- **A network drop does not end a drain.** A transport failure
  (`QueueUnavailable`) ends only the pass it hit: the worker keeps its running
  jobs, says `fleet queue unreachable` once, retries every `--poll-interval`, and
  renews its leases when the service answers. A child that exits during the
  outage stays in flight until its finish is recorded. A one-shot drain with
  nothing running that cannot reach the service exits 2 instead of looping;
  `--follow` waits. Ctrl-C during an outage stops the children and lets the
  leases lapse.
- **Lapsed lease, registered peer's job.** The service shows it as expired
  (`expired_running_jobs`), but only the holder can tell whether the run's pid
  still answers, so a peer leaves it alone — a cancel included, as for any live
  run. On its next heartbeat the holder
  releases every expired job of its own whose run is gone (`worker` cleared);
  then any eligible worker with a free slot reclaims it — the holder resuming its
  own run, a peer starting a fresh one, since the run's ledger is on the holder's
  disk and `sdlc resume --run` cannot reach it. A claim by an identity that never
  registered has no holder to wait for and keeps the pre-fleet rule (reclaim after
  the run's own pid check). A registered holder that never comes back leaves its
  job `running` until it does — `sdlc queue workers` shows it `offline`.
- **Fleet drain needs `--worker`.** A bare `queue run` against a fleet queue
  would claim without the eligibility match; it exits 2 naming the flag.
`sdlc doctor` adds a `fleet-queue` finding — reachable, identity accepted, the
service's controller version — only when a URL is configured.

### The fleet run registry (Story 35.4-001)

The per-host `registry.json` cannot show a run on another machine, so the service
holds a second table, `fleet_runs` (migration 10): one row per run id, the
`RunRecord` fields plus `worker` and `updated_at`. The worker's local file stays
authoritative for the worker; the table is the fleet's summary.

- **Worker writes.** `queue run --worker` pushes each run's row through its
  queue backend (`put_fleet_run`, named for the worker — `PUT /runs` when the
  backend is the `QueueClient`, a direct write on the host that owns the store),
  like its heartbeat registration: when `_attach_runs`
  links the run to its job, on each 30 s heartbeat with done/total read live from
  the ledger, and once the job's process is gone — reaped, stopped by its budget,
  by an operator's cancel (Story 35.4-003), or by Ctrl-C. That last write carries
  the worker's own `derive_state`, so a run that exited unfinished (killed,
  crashed, parked) reads `DEAD` on the fleet as it does on the worker's dashboard.
  A failed write is logged, never fatal to the drain.
- **Build pushes.** `_registry_register` / `_registry_finish` (and so `build`,
  `fix` and `resume`) call `queue_client.push_fleet_run` after the local write;
  it reaches the service only where a fleet URL is configured — inside the jobs
  of a worker draining the fleet over HTTP (they inherit its URL), never inside
  those of a worker draining the store its own host owns, whose writes are then
  the run's only ones. The push never fails the build: 3 s per attempt, and
  `PUT /runs` is replayed once, so an unreachable service can hold a build's start
  or finish for about 6 s. A record the local write could not store is not
  pushed. The `worker` name is `SDLC_WORKER` (set by `queue run --worker` for its
  jobs), else the installed worker agent's `--worker` — a build started by hand
  belongs to the worker that machine runs, and takes its `--dashboard-url` too —
  else the short hostname. Nothing outlives a build that dies outside a
  worker, so its row keeps its last pushed status (its own host shows `DEAD`).
- **Upsert.** `PUT /runs` and the worker's writes share one upsert: a finished
  row is final against its own pid — a stale in-progress write cannot reopen it,
  while `resume` (a new process, so a new pid) does.
- **Read.** `GET /runs` returns `{runs}`, each flagged `worker_online` from the
  `workers` table (`null` when the worker never registered — unknown, not gone).
- **Dashboard.** `/api/runs` merges the fleet's runs into the local registry view
  and dedupes by run id (the local row wins). `derive_state(record, remote=True,
  worker_online=…)` judges a remote run by its worker's heartbeat instead of a pid
  that names a process on another machine. Selecting a remote run serves a
  header-only snapshot built from the pushed record. `/api/fleet` reports
  `{configured, available, error}`; unreachable, the page keeps the local runs and
  shows a muted "fleet unavailable" line. One cached fetch (2 s) serves
  `/api/runs`, `/api/fleet` and the SSE change token; a failed fetch is kept
  for 30 s, so an offline service stalls the page at most once per window.
- **Phase (Story 35.4-005).** A run's row also carries `phase` (migration 16):
  `preflight` while its gate runs, then `stories`, then `closing`, empty once the run
  is finished. A build pushes it as the phase changes and a worker refreshes it from
  the run's own ledger on each heartbeat, so the runs sidebar shows a remote run in
  preflight beside its worker without anyone reading the worker's ledger.
- **Transcripts (Story 35.4-002).** A run's row also carries `dashboard_url` (migration
  11): the origin of its worker's own dashboard, started with `sdlc dashboard --host
  <tailnet-ip>`. A worker advertises it with `queue run --worker NAME --dashboard-url
  http://NAME.<tailnet>:8787` and hands it to its jobs as `SDLC_DASHBOARD_URL`
  (Story 35.4-006), which is what a bare build reads — so a job's own start and
  finish pushes carry the worker's URL instead of blanking it until a beat. It is
  normalised to a bare `http(s)://host[:port]` origin (`registry.normalize_dashboard_url`)
  at the CLI, at `PUT /runs` (400 otherwise) and again where it is used. "view
  session" on a remote run makes the XPS dashboard fetch the worker's `/api/logs`
  server-side (5 s, no redirects, no env proxy) and relay it with `worker` and
  `origin`, so the modal says who served it and the page stays on one origin — the
  worker's logs are not opened to cross-origin reads. Path confinement is the
  worker's, untouched: its `/api/logs` and `/log` resolve inside that run's
  `<db>.logs`; the XPS reads nothing from its own disk for a remote run. With no
  story it gathers every story of the run. A worker that does not answer (or never
  advertised a URL) gives `error` plus `logs_root`, the `<db>.logs` directory on
  the worker, which the modal shows. Nothing passes through the queue service.
- **Run detail (Story 35.4-006).** The 35.4-002 relay, generalised. Selecting a
  remote run whose record carries a `dashboard_url` makes the XPS fetch the worker
  dashboard's own `/api/status?run=<id>` (same 5 s / no redirect / no proxy fetch)
  and pass its JSON through plus `worker` and `origin`, so the header (now naming
  the worker), counts, stories table, stage attempts, DAG, events, usage/cost and
  routing banner render as for a local run; stage links go to the worker's own
  `/log`. The page renders relayed values as text, never markup: numbers it
  formats are coerced (a non-number is escaped), and the project and PR links are
  `http(s)` or not links at all. One fetch is shared per second between the
  status request and the SSE change token (`/api/stream?run=<id>`, reconnected on
  a selection change), which digests what moved on the worker (not its
  clock-driven durations); once the run has finished (`finished_at` set) it is
  re-read every 10 s instead, since only a resume moves it again; a failure is
  remembered for 10 s, and older entries are dropped, so a run nobody watches
  holds no memory. When the worker does not answer, advertised no URL, or has no
  record of the run, the pushed-record header snapshot is served with
  `detail_unavailable` (`detail unavailable — m3max dashboard not reachable`),
  which the page shows in place of `no stories yet…`. A local run is untouched.
- **Agents hold no fleet credentials (Story 35.5-004).** The token is a write
  credential for the whole fleet (enqueue, requeue, cancel, `PUT /runs`), so
  `_dispatch_env` — the one environment every agent dispatch runs under, Claude or
  registry harness, sandboxed or not — drops `SDLC_QUEUE_URL`, `SDLC_QUEUE_TOKEN` and
  `SDLC_WORKER` from the copy it hands the agent and sets `SDLC_FLEET_DISABLED=1`.
  `resolve_queue_url` returns no fleet for that marker ahead of the variable and both
  config files, so an agent's ad-hoc controller code finds nothing even with a
  `~/.sdlc-fleet.yaml` on disk. `push_fleet_run` is also a no-op under `SDLC_IN_TEST`
  (the marker every dispatch sets), so a fake `run_build` an agent runs outside pytest
  cannot register ghost runs; the local registry is unchanged either way. The worker's
  own process keeps its credentials.
- **Pruning a record (Story 35.5-004).** `sdlc queue runs prune <run-id>` sends an
  authenticated `DELETE /runs/<id>` (200 `{"ok": true}`, 404 for an unknown id, 403
  without the token or an allowed identity; `DELETE /runs` is 405), so a bogus or
  stale record leaves the XPS dashboard on its next fleet refresh. It removes only
  the pushed record, never a run's ledger or its worker's registry entry; with no
  fleet configured it prunes the local queue's copy and exits 2 when there is none.
  Every relay fetch (status and `/api/logs`) carries `X-Sdlc-Relayed`, and a
  dashboard answers such a request from its own ledger only, never relaying it
  on: a worker's dashboard sees the fleet too, so a run it no longer holds
  (pruned) still names that same dashboard, and without the mark each hop would
  relay again until the server ran out of threads.
  The **forge panel** resolves from the record's `origin` (migration 14): the
  repo's git remote, credentials stripped, stamped on the run's registry record
  when it registers, so every push of the run carries it. Its hostname
  picks `github`/`gitlab` and a non-public host is the instance to query, so a
  repo at `/Users/…/Work/…` that does not exist on the XPS still shows its
  issues/PRs/CI; a run with no `origin` — or one with an impossible port —
  shows the panel as unavailable. A later push that could not read the remote
  keeps the stored `origin` rather than clearing it.
  The worker's dashboard is its own LaunchAgent,
  `templates/launchd/com.fxmartin.sdlc-dashboard.plist` (`sdlc dashboard --host
  <tailnet-ip> --port 8787`, a sibling of the worker agent so a worker restart
  does not blank the XPS's view), and the worker plist advertises it with
  `--dashboard-url http://<tailnet-ip>:8787`; both installs `sed` in
  `__TAILNET_IP__` (`tailscale ip -4`) and stop, writing nothing, when it prints
  no address (Tailscale stopped or logged out). `sdlc dashboard` refuses a blank
  `--host` outright (exit 2): Python binds `""` as every interface, which would
  put the login-less dashboard on whatever network the Mac is on. `sdlc doctor`
  adds a **Worker dashboard** finding on a machine with the worker agent: `WARN`
  when the plist's `--dashboard-url` — the only place `queue run` takes it from;
  `SDLC_DASHBOARD_URL` in the agent's environment is a bare build's, not the
  worker's — is missing or unusable, or the advertised dashboard does not answer
  (`GET /favicon.ico`, 3 s).
  Unlike the worker, the dashboard does not exit on a controller reinstall; restart
  it with `launchctl kickstart -k gui/$(id -u)/com.fxmartin.sdlc-dashboard`.

### Pause per subscription pool (Story 35.2-003)

With a fleet, one rate limit is one *subscription's* limit, not the host's: two
Claude Max pools and a Codex pool each have their own window. `queue_pauses`
(migration 8, which also moves an old `queue_state` row across) holds one row per
`pool`; `''` is the pool-less window of a local queue, so Story 32.2-001's single
pause is simply the one-pool case and `SDLC_QUEUE_URL` unset behaves as before.

- **What a job spends from** (`queue.job_pools`): the job's pinned `pool`, else
  the claiming worker's declared Claude pool (its first pool that is not
  `codex-shared`), plus `codex-shared` when a routed stage uses `codex`.
- **Claims.** `claim_next` yields nothing while a pool-less window is open;
  otherwise it drops only the jobs whose pools intersect a paused pool, so
  `claude-m3` keeps building while `claude-shared` waits for its window. The
  scheduler applies the same filter to fresh claims, resumes and approval polls,
  judging a previously held job by its last holder's pools.
- **Discovery.** A `RATE_LIMITED` park is attributed to the pool of the worker
  that held its job; one window per pool, sized off that pool's latest reset.
- **Probe.** Any scheduler whose worker serves a paused pool may run the early
  reset probe (a worker outside the pool must not — its credentials say nothing
  about it). Success deletes that pool's row, which releases every worker of the
  pool at once; with no ledger reachable for a window another host found, the
  probe still runs and simply has nowhere to log its verdict.
- **Operator.** `sdlc queue unpause --pool P` clears just that pool — against the
  fleet queue (`DELETE /pause?pool=P`) when one is configured — and re-arms only
  this host's parked runs whose queue job spends from `P`. `queue list` and the
  dashboard print one line per paused pool; `--json`/`GET /jobs` carry `pauses`
  (and `pause`, the first, for older readers). Fleet clears are not written to
  `queue_pause_clears`, which lives in the service's `queue.db`.

## The approval park (`parked`, Story 32.2-002)

`AWAITING_APPROVAL` is terminal for a *run* and must stay so — the merge is
blocked by the high-risk gate and the bugfix loop cannot self-approve, so
`build.py` parks rather than burning attempts. The queue is the layer that
outlives the run: it takes the wait over, so a night's high-risk work is waiting
for FX's label in the morning rather than for the label *and* three
`sdlc resume` commands.

- **Park, not block.** When a reaped job's run ended `AWAITING_APPROVAL`, the
  scheduler resolves the change request from the run's own ledger
  (`RunRecord.db` → `story_rows`, read-only) and records the job `parked` with
  that `pr_number`. `parked` is deliberately *not* a terminal state: `blocked`
  needs an operator command to leave, `parked` leaves on its own the moment the
  forge says so. A run with no resolvable CR has nothing to poll, so it keeps
  the pre-32.2 `blocked` terminal and says so.
- **Parked jobs hold nothing.** The park drops the claim and the lease, so the
  job leaves `running_repos()` — its repo and its agent slot go straight back to
  the pool and the next job in that repo starts immediately.
- **Bounded, read-only polling.** `poll_after` on the job row is the rate-limit
  bound: a due job is read once per `--approval-poll-interval` (default 300s,
  clamped to 30–3600s) no matter how fast the loop spins, and a job whose repo is
  busy or for which no slot is free is skipped *before* the read — there would be
  nothing to do with the answer. The read itself is one `gh pr view` /
  `glab mr view` through `sdlc/approval.py`; nothing merges, labels, comments or
  closes. An unreadable host (offline, unauthenticated, rate-limited) returns
  None and the job simply stays parked — reading a dropped packet as "closed"
  would fail a job over a network blip.
- **What releases a park.** The `risk-approved` label or an approving review —
  either means a human said yes, and the winning signal is named in the
  notification. On GitHub an approving review counts even when `reviewDecision`
  has since flipped back (a pushed fixup dismisses stale approvals; the approval
  still happened). On GitLab the premium-gated approvals endpoint is only queried
  while the MR is open, and its failure degrades to "no approver".
- **Three outcomes, three existing verbs.** Approved → `sdlc resume --run <id>`,
  so the *controller* performs the merge and records DONE in the ledger. Merged
  by hand while parked → `sdlc reconcile <run>`, which is the verb that already
  exists for exactly this; resuming would re-enter a merge stage against an
  already-merged CR. Closed without merging → the job is `failed` with
  `reason=pr closed`. All three go through the same `_start` path as any other
  job, so the per-repo version check, the slot accounting and the launch-failure
  handling are not re-implemented.
- **Notify on park and on resume.** `queue_job_parked` names the CR to label;
  `queue_job_resumed` names the signal that released it. Both are queue events
  beside the run's own `run_finished`, the same separation `queue_job_finished`
  draws.
- **On a fleet, the worker that ran it takes it back (Story 35.5-005).** The
  run lives on one worker's disk, so a peer that resumed it would fail it on
  `unknown run id`. `park_job` records the holder as `parked_by` (migration 18),
  and the take-back keeps it, so a resume that parks again still waits for the
  same worker. `due_parked_jobs(worker=…)` (`GET /jobs/due?worker=`) hands a
  worker only the parks it may take back: its own, or ones with no registered
  owner (a local drain's park, a legacy row, a worker since removed — the rule a
  lapsed lease follows). For a registered worker the job's `--host`/`--pool` pins
  also apply, as they do to a claim. Peers skip the job without reading its CR,
  and `take_parked_job` re-asserts the owner and pins in its guarded UPDATE. This
  applies to the reconcile after a hand merge as well as to the resume.
  - *Owner offline.* The job never fails over to a peer. Once its owner has
    been silent for 24 h (`PARKED_OWNER_OFFLINE_SECONDS`), every heartbeat's
    sweep sets its reason to `awaiting worker <name> (offline since …)`. The
    reason names the run and the `sdlc queue requeue` / `cancel` exits. The
    owner's first poll after it comes back restores the approval reason.
  - *No such run.* A worker that takes a job back and finds no record of its
    run (a legacy row, a lost registry) does not launch it. `repark_job` puts it
    back to `parked` with an `unknown run id: …` reason and the next poll time.
    `parked_by` is left as it was, so an ownerless row stays open to the worker
    that does hold the run.
- **Where the loop ends.** Without `--follow` a drain polls its parks once and
  exits, leaving them in the store for the next `sdlc queue run` — so a morning
  `sdlc queue run` picks up last night's approvals and drives them to DONE. With
  `--follow` (the LaunchAgent shape) the scheduler keeps polling on the interval,
  which is the overnight configuration the story is written for.

## Run-logging CLI for non-controller pipelines (Story 11.2-013)

> **Superseded for `fix-issue` (2026-07-15, issue #436):** `fix-issue` was
> migrated into the controller (`sdlc fix` / `sdlc/fix_issue.py`) and now calls
> `Ledger`/`Registry` in-process exactly like `run_build`, so the run-logging
> shim below is legacy for it. The minimal CLI is retained for any remaining
> markdown pipeline that still shells out.

The `fix-issue` skill is a **markdown skill** (bash + `Agent` sub-agents), not the
controller, so it cannot call `Ledger`/`Registry` in-process the way `run_build`
does. To let a `fix-issue` session show up in the same dashboard as a `sdlc build`
run, the controller exposes a **minimal run-logging CLI** (`sdlc/runlog.py`) that
the skill shells out to per phase. It deliberately reuses the existing storage —
no new tables, no new render path — so the multi-run dashboard surfaces these runs
as-is:

- **`sdlc run-open --scope issue-N [--db --repo --mode --story-id --title --pid]`** —
  `run_open` calls `Ledger.init` + `run_create` (mode defaults to `fix-issue`),
  seeds **one** synthetic story (the issue itself, so stages have a FK parent),
  and `Registry.register`s the run. It prints the new `run_id` on stdout (or
  `{run_id, db, story_id}` with `--json`) for the skill to capture and thread into
  later calls. **`--pid` is the long-lived orchestrator's pid**, whose liveness
  stands in for the run's so `derive_state` can flag a crash as `DEAD`. A markdown
  skill must pass its `$PPID` (the Claude session): the `sdlc run-open` subprocess
  exits the instant it returns, so registering its *own* pid — the default — would
  make the registry derive a still-running fix `DEAD`. The in-process default
  (`os.getpid()`) only suits a long-running caller, as `sdlc build` is.
- **`sdlc run-stage <start|finish> --run ID --stage NAME [--db --story-id --attempt --status --failure-category]`**
  — `run_stage` calls `Ledger.stage_start` / `stage_finish` against the run's sole
  story (resolved from the ledger when `--story-id` is omitted). The skill emits
  one per `fix-issue` phase; the `build`/`coverage`/`review`/`merge` stage names
  line up with the dashboard's pipeline columns (`_STAGES`), while extra phases
  (`investigate`, `e2e`) live in the run's stage history.
- **`sdlc run-close --run ID [--db --status --completed --story-id]`** —
  `run_close` stamps the run (and its story) terminal via `Ledger.run_update_status`
  and mirrors it into the registry with `Registry.mark_finished`. A session that
  crashes before closing is detected as `DEAD` by dead pid, exactly like a
  controller run.

**Best-effort by construction.** Every verb swallows ledger/registry IO errors
(`run_open` returns `None`, the others return `False`) and the skill suffixes each
call with `2>/dev/null || true`, so a missing `sdlc`, an unwritable ledger, or a
corrupt registry never blocks or fails the fix — the pipeline still completes; the
dashboard simply doesn't show that run. `sdlc build` runs are untouched: the CLI is
additive and shares the same storage read by `status_snapshot`. Scope is
**fix-issue-only** for now; `build-stories` and future skills can adopt the same
verbs later.

## Live dashboard transport (Story 11.2-003)

The dashboard updates itself — no manual reload — over a **Server-Sent Events**
stream (`/api/stream`) served by the same stdlib `http.server`, so the
dependency footprint stays at zero web frameworks.

- **Change detection.** `Ledger.change_token()` returns an opaque digest that
  moves whenever any **dashboard-visible** field does. `MAX(events.id)` alone is
  insufficient: the dashboard also renders per-stage status/usage and per-story
  status/PR, which are set by in-place `UPDATE`s (`stage_finish`,
  `stage_set_usage`, `set_story_status`, `set_story_pr`) that write no event row
  — and the ledger runs in **WAL** mode, so the file mtime is no proxy and
  SQLite's `PRAGMA data_version` is meaningless across the fresh read-only
  connections we poll with. So the token is a `blake2b` digest over the mutable
  fields of `runs`/`stories`/`stages` plus the event high-water mark (row counts
  are tens per run, so it stays cheap to poll sub-second). `_change_token(server)`
  wraps it: single-`--db` mode returns the one ledger's token; registry-discovery
  mode digests every run's `id`/derived-state/token so the stream also fires when
  a run appears, finishes, or changes across repos. An unreachable ledger
  contributes `"0"` rather than breaking the stream.
- **The stream.** `_serve_stream` polls the token on a short interval
  (`_SSE_POLL_INTERVAL`, ~1 s ⇒ under the 2 s latency target) and pushes an SSE
  `change` event carrying the new token only when it moves; otherwise it emits a
  bare `: heartbeat` comment every `_SSE_HEARTBEAT_INTERVAL` to keep the
  connection (and any proxy) alive. Idle ⇒ no `change` traffic, negligible CPU.
  Each connection runs in its own `ThreadingHTTPServer` thread, so multiple
  browser tabs each get an independent stream; the loop exits the moment a write
  fails (client gone).
- **Client.** The page subscribes with `EventSource` and, on each pushed
  `change`, refetches `/api/runs` + `/api/status` — the same idempotent whole-
  snapshot render it always did. `EventSource` reconnects on its own, and because
  the render replaces (never appends) DOM, a dropped-and-resumed connection never
  duplicates rows. Browsers without `EventSource` fall back to gentle polling.

## Repo health on the dashboard (Story 11.2-006 GitHub + 23.7-001 GitLab)

Each run's external forge state — open/closed issues, open/closed PRs (GitLab:
MRs), and the latest **default-branch** CI conclusion — is shown alongside the
ledger-driven view: a **compact badge on every overview row** and a **full panel
in the selected run's detail view**. The surface is **forge-agnostic**: a GitHub
run shows GitHub health via `gh`, a GitLab run shows GitLab health via `glab`.
The work lives in `sdlc/github_stats.py`; the dashboard only wires it in.

- **Slug + host resolution.** `dashboard.repo_slug(root)` reuses
  `git_project_url` (and thus the shared `_SCP_REMOTE`/`_URL_REMOTE` regexes) to
  derive the run's `owner/repo` slug from its git remote. No remote ⇒ `None` ⇒
  the "unavailable" state. `dashboard.repo_host(root)` detects the forge via the
  Epic-22/23.1 adapter's `detect_host` (`github`/`gitlab`), defaulting to GitHub
  when the host can't be determined so a GitHub repo behaves exactly as before.
  The repo comes from the registry's `RunRecord.repo` (registry mode) or the
  ledger's parent dir (single-`--db` mode), so stats are per-repo with no
  cross-repo bleed.
- **Fetch.** `github_stats.fetch_stats(slug, host)` routes to the host's fetcher
  behind one stats shape. **GitHub** (`_fetch_github_stats`) reads counts via the
  search API (`gh api search/issues` `total_count` for each
  `type:issue|pr state:open|closed` — closed PRs include merged) and the latest
  default-branch run via `gh run list --branch <default>`. **GitLab**
  (`fetch_gitlab_stats`) counts `glab issue list`/`glab mr list`
  (open + `--closed`, targeted with `-R <slug>`) and reads the latest
  default-branch pipeline via `glab api projects/<enc>/pipelines?ref=<default>`,
  normalising the pipeline `status` onto the shared CI vocabulary. `gh`/`glab`
  talk to the **forge's** rate limit, not the Claude Max window. Every call
  degrades to `None` on failure; when *all* fail the repo is reported
  `unavailable` (CLI absent/unauthenticated/rate-limited), and a partial result
  (counts but no CI run yet) still renders.
- **Cache, off the request path.** `GitHubStatsCache` keys entries by
  `(host, slug)` with a ~60 s TTL (the class name is retained to avoid churning
  importers; the surface is forge-agnostic). A `get()` never drives `gh`/`glab`
  on the request path: a fresh entry is served as-is; a stale/absent one returns
  the last-known value (or a muted pending sentinel) and schedules a
  **background** refresh, deduped per key. So N runs in one repo — and any number
  of polling tabs — cost one fetch per TTL window. The overview view
  (`_registry_runs_view`) further dedups the read **per repo** within a render.
- **Wiring.** `/api/github?run=<id>` (`_github_stats`) serves the detail panel;
  `_registry_runs_view` enriches each overview row with a compact `github`
  summary carrying the resolved `host`. The client's existing ~2.5 s poll fetches
  `/api/github` alongside `/api/runs` + `/api/status` and reads the cache — it
  never itself drives `gh`/`glab`. The stats carry the `host` so the client words
  the badge/panel per forge (GitLab MRs vs GitHub PRs); a missing/unavailable
  summary degrades to a muted "GitLab/GitHub unavailable" badge/panel without
  ever throwing or blocking the ledger-driven dashboard.

## Story status lifecycle and dashboard labels (Story 11.2-009)

A story row's ledger status tracks its actual progress, and the dashboard maps
that status to a human-facing label:

- **Start.** `_run_story` sets the story `IN_PROGRESS` the moment its first
  pending stage begins (Story 11.1-002), *before* any stage dispatch. Both
  scheduling paths inherit this: `run_build` and `resume` drive a story through
  `_run_story_rate_limited` → `_run_story`, so neither leaves a story on `TODO`
  while its stages run. Without this a story went `TODO` → terminal with no
  in-flight window, so `sdlc status`, the dashboard, and `counts.in_progress`
  never reflected work happening mid-run.
- **Terminal.** Once `_run_story` returns, the caller stamps the terminal status
  (`set_story_status(outcome)`): `DONE`, `FAILED`, `NEEDS_ATTENTION`, `BLOCKED`
  (unmet dependency), `RATE_LIMITED`, or `AWAITING_APPROVAL`. Stories skipped as
  already-merged are seeded `SKIPPED`.
- **Display labels.** The dashboard renders the status via a small label map
  (`LABELS` in the embedded page): `IN_PROGRESS` → **STARTED**, so the status
  column reads `TODO → STARTED → DONE/FAILED`. Only `IN_PROGRESS` is remapped —
  `BLOCKED`, `NEEDS_ATTENTION`, `SKIPPED`, `RATE_LIMITED`, and
  `AWAITING_APPROVAL` keep their own distinct labels so no real state is hidden.
  The badge's CSS class stays the **raw** status (e.g. `IN_PROGRESS`), so colours
  and the `counts.*` summary chips are unchanged; `.STARTED` shares the
  `.IN_PROGRESS` style. The shared `badge()` helper applies the map everywhere a
  status is rendered (the per-story status column, the run badges, and the
  summary chips), so an in-progress run reads `STARTED` consistently. This is
  foundational for Epic-17 17.3-001, which extends "started" to *multiple*
  concurrently-active stages.

## In-dashboard transcript viewer (Story 11.2-010)

Each story row carries a **"view session"** control that opens a modal listing
that story's stage transcripts — build, coverage, review, merge, and any bugfix
retries — and renders each one inline, so FX reads what every `claude -p`
session did without hunting for `.log` files or leaving the page. The work is in
`sdlc/dashboard.py`: a small JSON endpoint plus the embedded modal.

- **Endpoint.** `/api/logs?run=<id>&story=<id>` (`_serve_logs`) resolves the
  run's ledger (the registry record in discovery mode, the latest run in
  single-`--db` mode), reads `Ledger.stage_breakdown(run)`, and for the story
  enumerates **every** stage attempt — so a bugfix retry shows as its own
  transcript, not just the latest attempt the stage-pipeline view collapses to.
  Each entry is `{stage, attempt, status, path, exists, content}`.
- **Path confinement, shared with `/log`.** Transcript content is read through
  `_read_confined(root, output_path)`, which applies the same
  `Path.resolve().relative_to(logs_root)` guard as the `/log` route (factored
  into the shared `_logs_root(run)` helper). A ledger row whose `output_path`
  escapes the logs root — or points at a file that was never written — yields
  `exists: False` with empty content, so a bad/missing path can never leak a
  file outside the logs tree and the viewer shows a **placeholder, not an
  error**. An unknown/blank story or unreachable ledger returns an empty list
  (HTTP 200, never 404/500).
- **Rendering + graceful degradation.** The client's `renderTranscriptContent`
  shows plain-text transcripts (today) verbatim and readably. Once Epic-11
  11.1-001 streaming lands and logs become **stream-json** (one JSON object per
  line), it collapses each event to a compact `type: message` line and falls
  back to the raw line for anything that is not valid JSON — so a mixed or
  future format degrades rather than breaking.
- **Fallback preserved.** The existing new-tab `/log` link is kept per
  transcript (and on the stage badges), so the previous behaviour is a
  no-regression fallback. The modal closes on its backdrop, its × button, or
  `Esc`; the per-story control is bound by delegation on the `#stories`
  container, which the live transport re-renders each tick. Transcripts stay on
  disk (an Epic-11 non-goal: not in SQLite); the localhost-only surface means
  raw agent output is acceptable here and dovetails with Epic-13 sanitization.

## Stable-height live regions (Story 11.2-011)

The live transport (11.2-003) and the live detail view (11.2-004) re-render the
auto-updating regions with a full `innerHTML` swap on **every** tick. Their
content is variable-height — the run summary `#head` is 1–3 lines (run line +
optional config line + optional usage line), the per-story `.substage` activity
line can wrap, and `#updated` is a single clock line — so a swap that changed a
region's box height would reflow everything below it and make the page jump (and
shift content under a scrolled cursor). This is fixed in CSS only (**no backend
change**), in `sdlc/dashboard.py`'s embedded stylesheet:

- **`#head` reserves its 3-line maximum** (`min-height: 4.5em`), so toggling
  between 1, 2 and 3 lines never changes its height — the bar/chips/stories
  below it stay put.
- **`#updated` reserves one line** (`min-height: 1.5em`).
- **The `.substage` activity content clamps to a single line** via the
  line-clamp idiom (`.act { display: -webkit-box; -webkit-box-orient: vertical;
  -webkit-line-clamp: 1; overflow: hidden }`, full message on hover via
  `title`), so a long milestone is clipped rather than growing the row.
  `activityRow` wraps its content in that `.act` element. `white-space: nowrap`
  + `text-overflow: ellipsis` is deliberately **not** used here: the activity
  rides in a `colspan` cell of an auto-layout table, where a nowrap cell widens
  the column (and scrolls `.main` sideways) instead of ellipsizing. Line-clamp
  keeps normal wrapping — so the cell stays at the table width — then clips to
  one line. Verified live with a long message: the row stays one line and the
  table does not overflow horizontally.

Scroll position is preserved for free: `renderMain` only swaps the `innerHTML`
of individual child regions inside the `.main` scroll container, so a fixed-box
swap leaves `.main.scrollTop` untouched — there is no jump-to-top and no shift.

## There is no `init` verb

Epic-07 scaffolded an `init` stub, but `build` already creates the SQLite ledger
on first use (`Ledger.init()` runs inside `run_build` before any story is
dispatched), so a separate workspace-scaffold command had no distinct purpose.
Story 10.2-001 resolved it by **removal** rather than inventing a job for it; see
the addendum in `docs/adr/001-controller-runtime.md`.

## The dispatch seam

`dispatch_agent(agent_type, prompt, …)` is the single place the controller
shells out to a Claude Code agent (prompt on stdin, response on stdout). It is
the only seam tests mock: the entire suite injects a fake dispatcher that
returns canned schema-valid responses, so **no real agent is ever invoked in
CI**. Infrastructure failures (non-zero exit, timeout, missing executable)
surface as `AgentDispatchError`; contract failures surface as the
`ContractError` subclasses from `sdlc.contracts`.

### Harness registry (Story 20.1-001)

`sdlc/harness.py` generalizes the dispatch seam and the
`sdlc/config/adversarial-reviewers.yaml` pattern into one config-driven **harness
abstraction**: a `sdlc/config/harnesses.yaml` keyed by harness name (`claude`,
`codex`, …) where each entry declares a **command template**, **invocation
flags**, **capability flags** (`worktree_isolation`, `parallel`, `json_contract`,
`usage_tracking`, `rate_limit_aware`, `deny_baseline`), and an
**output-parser id**. The file is
validated against `schemas/harness-registry.schema.json` (draft 2020-12) on load;
`load_harnesses_config` raises `HarnessError` with an actionable, field-named
message on any malformed entry. Command templates reuse the
`{pr_number}`/`{pr_url}`/`{story_id}` placeholder style of the reviewer registry.

`resolve_harness(name=None, *, config_path=None)` returns a `HarnessConfig` and is
the seam the rest of Epic-20 builds on. Its **default slot** (`name` is `None` or
`"claude"`) is deliberately backward-compatible:

- **No registry wired and no `SDLC_AGENT_CMD`** → the built-in Claude harness
  (`source="builtin"`), whose argv resolves through the *existing*
  `resolve_agent_cmd`, so it is **byte-identical** to today's `DEFAULT_AGENT_CMD`
  path (deny baseline + routed `--model` decoration included).
- **`SDLC_AGENT_CMD` set** → that override is **re-expressed as an ad-hoc registry
  entry** (`source="env"`), not removed; its argv is again `resolve_agent_cmd`'s
  env path, and the escape hatch owns its own model.

A **named non-default** harness (e.g. `codex`) is resolved from the registry and
renders its own template; an absent `config_path` or an unknown name fails fast
with `HarnessError` rather than half-running. The default slot does **not** consult
`harnesses.yaml` for its argv, so the shipped registry is a reference + the
foundation for parsers (Story 20.1-002) and role routing (Story 20.2-001) without
changing today's dispatch behaviour. `resolve_agent_argv(...)` is the convenience
wrapper returning the launch argv directly.

### Harness capability probe and preflight (Story 20.5-001)

`sdlc/capability.py` turns the registry's declared capability flags into a
**preflight decision** so a run plans safely *before* dispatching. It is the seam
the degradation matrix (Story 20.5-002) centralizes on.

- **`resolve_capabilities(harness)`** returns the full canonical capability map.
  Declared flags win; any **undeclared** canonical key defaults to `False` — an
  undeclared capability is assumed *absent* (conservative), so a harness only
  earns a capability it explicitly claims. Extra, non-canonical flags are
  preserved.
- **`probe_harness(harness)`** runs the optional `probe` command from the
  registry entry to confirm the CLI is installed/authenticated. A zero exit is
  `available`, a non-zero exit is `unavailable` (with the captured detail), and a
  harness with **no** `probe` command is `unknown` — never probed, no subprocess.
- **`preflight_harness(harness, requested_mode=...)`** resolves capabilities,
  probes, and decides the **effective run mode**. A `parallel` request requires
  both the `parallel` and `worktree_isolation` capabilities; when either is
  missing the controller **degrades to `serial`** and records a warning rather
  than failing mid-run (the safe alternative — Story 20.5-002 owns the full
  matrix). `serial` is always supportable. The returned `HarnessPreflight` is
  immutable and yields `log_lines()` for the ledger/stderr.

`run_build` calls this in preflight (after the run row is created) for the
default-slot harness and writes each line to the `harness` event source — `info`
normally, `warn` on any downgrade. For the built-in Claude harness this is purely
additive logging (all capabilities `true`, no probe), so dispatch is unchanged.

Right beside that call, `run_build` and `run_fix` also run the [installed
controller vs checkout](#doctor-health-check-verb) comparison
(`_log_controller_version_check` / `_log_fix_controller_version_check`, Story
15.1-004) and, on a mismatch, write one `warn` event to the `install` source —
`sdlc build` also prints it to stderr beside the `harness routing:` line. This
is a signal, not a gate: the run always proceeds, so a merge to `main` can
never again leave a run executing on stale code without a visible warning
before any tokens are spent.

**Capability matrix** (canonical flags; the shipped `harnesses.yaml` values):

| Capability | Meaning | `claude` | `codex` | `qwen` | `opencode` |
|---|---|---|---|---|---|
| `worktree_isolation` | Can run each story in its own git worktree | ✅ | ❌ | ❌ | ✅ |
| `parallel` | Can fan a cohort across concurrent workers | ✅ | ❌ | ❌ | ✅ |
| `json_contract` | Emits the `<<<RESULT_JSON>>>` contract | ✅ | ✅ | ✅ | ✅ |
| `usage_tracking` | Reports token usage / cost | ✅ | ❌ | ❌ | ✅ |
| `rate_limit_aware` | Surfaces 429 / reset semantics for backoff | ✅ | ❌ | ❌ | ❌ |
| `deny_baseline` | Dispatched command carries `DENY_BASELINE` (13.1-001 secret/egress floor) | ✅ | ❌ | ❌ | ❌ |

A `parallel` request on `codex` or `qwen` (neither declares
`worktree_isolation` or `parallel`) degrades to `serial` with an explicit
warning; their missing `usage_tracking` / `rate_limit_aware` are recorded as
"unavailable" rather than fabricated (Story 20.5-002, below). `opencode`
declares `worktree_isolation` and `parallel` (Story 29.2-002, evidence:
`controller/eval/results/opencode-worktree-smoke-29.2-002.json`), so a
`parallel` request routed to it runs concurrently with per-story isolation
instead of degrading, and `usage_tracking` (Story 29.2-003), so its stages
record real tokens/cost instead of "unavailable". Only its missing
`rate_limit_aware` still falls back the same way as codex/qwen.

`deny_baseline` (issue #654) is structurally different from the other four: it
is not something a harness *could* implement, it is a fact about who builds the
argv. `dispatch.resolve_agent_cmd` appends the deny rules as `--disallowedTools`
only to the built-in command, so the `claude` slot is the only one that carries
the floor; every registry harness renders its own command template and receives
no deny rules at all. The `env` slot (`SDLC_AGENT_CMD`) also declares it `false`
— that override is the documented escape hatch and owns its own permission
posture — but the routing gate below deliberately scopes itself to *non-default*
routed harnesses, so setting `SDLC_AGENT_CMD` behaves exactly as it does today.

**Host-auth roles.** `merge` (mandatory) and, by default, `review` are the
pipeline roles that can invoke mutating `gh`/`glab` operations, so their agent
holds real host credentials (`degradation.HOST_AUTH_ROLES` — a pipeline-level
constant, not a per-harness declaration). `role_routing.undenied_host_auth_routes`
reports every host-auth role routed to a harness without `deny_baseline`, and
`run_build` / `run_fix` / `run_fix_batch` **refuse to start** on one — beside the
`--allow-dirty` guard, before preflight, the ledger and any dispatch, so nothing
is written. `--allow-undenied` is the explicit opt-out: the run proceeds, prints
the bypass line at preflight and records a `warn` `harness` event naming the role
and harness. Non-host-auth roles (`build`, `coverage`, `docs`) route anywhere
unchanged. There is deliberately **no wrapper-level path shim** — a guard giving
false confidence about `.env`/`.ssh` protection would be worse than the
documented gap. `sdlc doctor`'s `check_deny_baseline` lists the undenied
harnesses and warns when the repo's own pin routes a host-auth role to one.

The guard applies to `--dry-run` too (issue #741). It is pure configuration —
no dispatch, no preflight, nothing written — so a plan that would be refused at
execution is refused at planning, with the same `UNDENIED_HOST_AUTH` line. That
line names the exact reroute to paste (`--harness merge=claude,review=claude`,
or the same map under `roles:` in `.sdlc-harness.yaml`). The consequence is
worth stating plainly: **a fully Codex-, Qwen- or OpenCode-backed lifecycle is
unsupported under this enforcement model.** `harness.default: <non-claude>`
expands into `merge` and `review` routes the guard refuses, so the supported
shape is mixed routing — `build`/`coverage`/`docs` on the alternate harness,
`merge` (and `review`) on `claude`. Lifting that would require the alternate
CLI to enforce an equivalent permission floor natively, which the controller
cannot verify from outside; until then `--allow-undenied` is the only path, and
it is a deliberate, announced acceptance of the gap, not a configuration.

The `opencode` adapter (Story 29.2-001) is a stdin→CLI wrapper like
`codex`/`qwen`, but — unlike them — it is **not** on the no-telemetry recipe:
`scripts/opencode-build-adapter.sh` receives the prompt on stdin and passes it
straight through to `opencode run --pure --format json` (which reads its
message from stdin when given no positional), strips the ANSI colour OpenCode
emits even off a TTY, and forwards the resulting NDJSON event stream to the
`opencode-json` parser (Story 29.2-003), which recovers the
`<<<RESULT_JSON>>>` block from the stream's `text` events and real per-session
tokens/cost from its `step_finish` events. Unattended dispatch requires the target repo's
`opencode.json` to set `"permission": { "edit": "allow", "bash": "allow" }` —
without it OpenCode blocks on an interactive approval prompt with no TTY to
answer it and the run hangs rather than failing fast. Story 29.2-002 verified
this holds under two concurrent worktrees: each edit landed only in its own
worktree, the scratch repo root stayed untouched, and OpenCode's shared global
session store (`~/.local/share/opencode/opencode.db`, WAL-mode SQLite — there
is no per-worktree `.opencode/` state) tolerated both concurrent writers with
no lock contention.

### Degradation matrix and safe fallbacks (Story 20.5-002)

`sdlc/degradation.py` is the **single, testable decision point** for what the
controller does when a harness lacks a capability — so a capability gap never
crashes a run and never degrades silently. `evaluate_degradations(harness,
capabilities, *, requested_mode=...)` returns an immutable `DegradationPlan`
listing every fallback applied (each a `Degradation` with a stable `kind`, the
`missing` capability flag(s), and a human-readable `message`).

| Missing capability | Requested | Fallback (`DegradationKind`) | Effect |
|---|---|---|---|
| `parallel` or `worktree_isolation` | `parallel` | `parallel_to_serial` | the cohort runs **serially** (the safe alternative), one explicit log line |
| `usage_tracking` | any | `usage_unavailable` | cost/usage recorded as **"unavailable"**, not fabricated as zero (the `PlainResultParser` returns `usage_available=False`). Story 31.2-002 enforces this at the write: `_record_stage_usage` leaves the usage columns NULL for such a harness, whatever the dispatch printed, so every surface renders `—` |
| `rate_limit_aware` | any | `rate_limit_skipped` | **rate-limit backoff is skipped** — no fabricated 429 handling (a non-zero exit is a plain dispatch error) |
| `deny_baseline` | any, with a host-auth role in `roles=` | `undenied_host_auth` | **not a fallback — a refusal** (`Degradation.refusal=True`). There is nothing to fall back to: the controller cannot impose a permission floor on a CLI whose argv it does not build. `run_build`/`run_fix` refuse to start unless `--allow-undenied` (issue #654) |

A **fully capable** harness (the built-in Claude harness — every flag `true`)
yields an **empty plan**, so wiring this in is purely additive for the default
path; nothing is recorded and dispatch is unchanged.

`capability.preflight_harness` (Story 20.5-001) **delegates** its mode decision to
this matrix — it surfaces only the `parallel_to_serial` fallback as a preflight
warning, while the build flow records the full plan. `run_build` calls
`_record_degradations` right after the capability preflight: it resolves the
default-slot harness, evaluates the matrix for the run's mode, and writes one
`warn` event per fallback to the `degradation` event source — so any degradation
is auditable in the run summary (AC3). `DegradationPlan.to_records()` yields the
structured rows (`harness`, `kind`, `missing`, `message`, `requested_mode`,
`effective_mode`, `refusal`, `roles`) the ledger/summary persists.

`evaluate_degradations` takes an optional `roles=` argument naming the pipeline
roles the harness will actually run; it is what activates the `undenied_host_auth`
refusal above. Omitting it (every pre-#654 call site) can never yield a refusal,
so the matrix's existing behaviour is unchanged. `DegradationPlan.refusals`
returns the refusal entries — the flag callers gate on instead of re-deriving
the rule.

### Cross-harness benchmarking (Story 31.3-002)

Comparing two harnesses' `sdlc eval` scoreboards (Epic-18, above) is not
plain arithmetic once more than one harness is in the registry — a harness's
declared capabilities decide what is even comparable. `usage_tracking: false`
means the token/cost axes are unavailable, never `0`; `rate_limit_aware:
false` means there is no stall to subtract, so its absence is correct, not a
faster run; `parallel: false` means the eval already ran that arm serially,
same as every other arm (the eval harness never exercises parallelism on
either side). The method note at
[`docs/harness-benchmarking-method.md`](harness-benchmarking-method.md)
writes down each metric's source and precision (the ledger's whole-second
`CURRENT_TIMESTAMP` vs the eval's sub-second `time.monotonic()` — never
mixed in one table), the known non-comparabilities above, the admission
criteria a harness must meet before joining a comparison (probe passes,
capabilities declared, telemetry status known), and the literal command
sequence to reproduce a baseline for a new harness or model.

### Per-role harness routing (Story 20.2-001)

`sdlc/role_routing.py` maps each **pipeline role** to a harness so that, for
example, Claude builds while Codex reviews and QAs in one run. The role catalog is
the controller's dispatch stages:

| Role | Runs | Notes |
|------|------|-------|
| `build` | the build agent (story implementation + PR) | |
| `coverage` | the coverage/QA gate agent | `qa` is an accepted alias |
| `review` | the adversarial review slot | bridged to `adversarial-reviewers.yaml` |
| `merge` | the merge agent | |
| `docs` | the doc-currency agent | |

The map is supplied with `sdlc build --harness ROLE=NAME,…` (space- or
`--harness=`-joined), e.g.:

```
# Claude builds; Codex reviews and QAs:
sdlc build epic-20 --harness build=claude,review=codex,qa=codex

# Everything on the default (claude) — equivalent to no flag at all:
sdlc build epic-20
```

`parse_role_harness_map` canonicalises role names (`qa` → `coverage`), rejects an
unknown role or a malformed entry at parse time, and refuses two different
harnesses for the same role (`coverage=claude,qa=codex`). `resolve_role_routing`
then resolves **every** role to a `HarnessConfig`: a role absent from the map
collapses to the default harness (today's behaviour), and a role mapped to a
non-default harness is resolved from `sdlc/config/harnesses.yaml`. An **unknown** or
**disabled** harness, or a missing registry, raises `RoleRoutingError` so the CLI
**fails fast in preflight** (exit 2, no half-run) before any stage runs.

`check_review_bridge` is the Epic-08 coordination point: when the `review` role is
routed to a harness that *also* appears as a reviewer in
`adversarial-reviewers.yaml`, that reviewer must be **enabled** there — otherwise
the two configs would conflict (route review to a harness the reviewer registry has
switched off). A review harness absent from the reviewer registry, or a missing
reviewers file, is a no-op. Epic-08 still owns the reviewer-consensus semantics;
this bridge only prevents the registries from disagreeing.

**Wiring routing into actual dispatch (Story 20.7-001).** Resolving the map is only
half the job — until Story 20.7-001 the resolved harnesses were validated in `cli.py`
and then **discarded**, so `--harness build=codex` *labelled* the ledger but every
stage still ran on `claude`. The routing is now wired through the build loop:
`_dispatch_stage` (and the recovery re-dispatches: envelope re-ask, commitlint amend,
bugfix) call `_harness_dispatch_kwargs(stage, opts, model)`, which resolves the
stage's harness via the same `_stage_harness` role lookup the ledger records and
returns the dispatch kwargs that route it — `agent_cmd=harness.to_argv(model=model)`
and `parser=(None if harness.source in ("builtin","env") else harness.parser)` — into
the existing `dispatch` seam. So a role mapped to `codex` **actually runs** the Codex
adapter argv with the `codex-exec` parser, and the ledger `harness` column matches
what ran. With **no** `--harness` map the helper returns an empty dict, so the
dispatch passes no `agent_cmd`/`parser` and is byte-identical to today's default path
(the `_resolve_dispatch` thinking-cap/sandbox binding and test injection are
preserved). A registry harness owns its own argv, so the routed `--model` decorates
only the built-in/`env` Claude slots — a codex stage ignores it.

**Resolve-and-freeze on the run row (Issue #543).** The effective map is resolved
**once**, in `cli.py`, layering `--harness` > the repo `.sdlc-harness.yaml` > the
registry `default:`. `run_build` then persists that resolved `opts.harness_map` as
JSON on the `runs.harness_routing` column (`Ledger.run_set_harness_routing`,
Migration 17) before the first dispatch, and `run_resume` reads it back with
`Ledger.run_harness_routing` and replays it into the reconstructed
`BuildOptions.harness_map` — the same discipline Story 28.4-001 applies to model
routing. Without the freeze, resume rebuilt options with the dataclass's *empty*
map, so every remaining stage of a Codex-routed run silently collapsed onto the
built-in Claude harness and the ledger recorded Claude for it.

Migration 17 carries a **data backfill** (`_backfill_harness_routing`), because a
run interrupted *before* the upgrade resolved a map and dispatched on it but
persisted it nowhere — leaving that column NULL would read as "unrouted" and
resume it onto Claude, which is the defect itself.

Recovery is **exact or nothing**, from one source: the `harness routing: …` event
every routed run logs at run creation (Issue #426/#454). That line is written
before the first dispatch and states the whole effective map, so it is lossless
and a resume already damaged by #543 cannot have corrupted it. A run with no such
event never had a map and is correctly left unrouted.

Recorded stage harnesses are deliberately **not** a second source. "Every stage
ran on codex, so the run was codex" cannot distinguish a whole-repo default from
a mixed `build=codex,review=claude` map whose Claude roles had not run yet, so
inferring it would silently reroute a role the run deliberately ran on Claude —
the same class of harm this issue reports. Runs the event cannot vouch for are
confined to the two releases between the `.sdlc-harness.yaml` feature and the
event line (v2.16.0–v2.17.1); resume one with `SDLC_AGENT_CMD` set, or start a
fresh run, to put it back on Codex.

### `.sdlc-forge.yaml` forge declaration (Story 30.1-001)

Mirrors `.sdlc-harness.yaml`'s pattern for the **code host** instead of the
harness: a repo whose origin is a local/self-hosted forge (e.g. GitLab at
`http://127.0.0.1:8080/...`) checks in a `.sdlc-forge.yaml` naming the forge
kind and instance, so hostname auto-detection (`issue_host.host_from_remote`,
which keys on a `github`/`gitlab` substring in the remote hostname) never has
to guess at an unrecognisable host:

```yaml
forge: gitlab
gitlab_url: http://127.0.0.1:8080
```

`forge:` must be one of `issue_host.SUPPORTED_HOSTS`; `<forge>_url:` (e.g.
`gitlab_url:`, `github_url:`) is optional and names the instance's base URL.

**Resolution precedence** (`issue_host.resolve_forge`), mirroring the harness
pin's `--harness` > repo file > registry `default:`:

1. An explicit CLI/env override (`--host`, a story's inventory-mapped host, …)
2. The repo's `.sdlc-forge.yaml`
3. The `origin` remote's auto-detected hostname (today's behaviour)

Host and instance are **separate axes**. Every tier above resolves the forge
*kind*; only the declaration ever names an instance. So a winning override
takes the host and the declaration still supplies `instance_url` when the two
name the same forge (`issue_host.declared_instance_for`). Tier 1 is the common
path, not the exotic one — `build._story_cr_host_override` returns the
inventory's recorded host for every story on any repo that ran `sdlc issues
init` — so short-circuiting the file read on an override would leave the
declared instance unused on precisely the local-forge repos it exists for, and
send each CR open to `gitlab.com`. A declaration for a *different* forge
contributes nothing, so `--host github` never inherits a GitLab instance.

No file present is byte-identical to today: `resolve_host` (the existing
host-only API every pre-existing call site uses) is now a thin wrapper over
`resolve_forge(...).host`, so the declaration is purely additive. A malformed
declaration (unsupported `forge:`, a non-URL `<forge>_url:`, or a file that is
not UTF-8 text) raises `IssueHostError` so the run **fails fast at preflight**,
never mid-pipeline —
the same contract `load_repo_harness_defaults` enforces for a malformed
`.sdlc-harness.yaml`.

"Fails fast" is enforced per entry point, because each owns a different refusal
surface, and the error must be *one actionable line*, never a traceback:

| Entry point | Guard | Exit |
|---|---|---|
| `sdlc build` | `build._forge_declaration_error`, beside the dirty-tree and undenied-host-auth guards — before preflight, the ledger row, and any dispatch (`BuildResult.forge_error`) | 2 |
| `sdlc fix` / `sdlc resume` | `fix_issue._resolve_fix_forge` raises; the CLI verbs catch `IssueHostError` | 2 |
| `sdlc issues init`, `sdlc issues assign`, `sdlc review-packet` | `resolve_forge` raises inside each command's existing `except IssueHostError` | 2 |
| `sdlc dashboard` (single-repo `--db` mode) | validated once at startup | 2 |

Only *declaration* errors are fatal. An undetectable remote is not one — that
path is unchanged, which is what keeps "no declaration, no change" true. The
deliberately best-effort seams (`build_issue`'s mirror lifecycle,
`approval.poll_approval`, registry-discovery dashboard mode) keep degrading to a
clean no-op instead: they run *after* the guard above, so reaching them with a
bad file means the safe answer is "do nothing", never "guess an instance".

**Threading the instance URL.** A declared instance is only useful if the CLI
calls an adapter makes actually target it. `issue_host.get_adapter(host,
instance_url=...)` threads it onto the adapter, which passes it to every
invocation as a **per-call** env override (`IssueHostAdapter._invoke`) — never
by mutating the CLI's persistent global config, so a controller process touching
several repos on several instances in one run never cross-contaminates them.
`GitLabAdapter` sets `GITLAB_HOST` (`issue_host.gitlab_instance_env`);
`GitHubAdapter` sets `GH_HOST` to the URL's hostname
(`issue_host.github_instance_env`) — without that, a declared `github_url:`
would rewrite the dashboard's deep links while every `gh` subprocess still hit
github.com, so links and API calls would name different forges.

A **plaintext** (`http://`) GitLab instance needs one thing more: `glab` reads
`GITLAB_HOST` but discards the URL's scheme, forcing `https` for every host bar
the hardcoded GDK default `127.0.0.1:8080`. The story's own example passes by
coincidence; `http://gitlab.corp:8080` or `http://127.0.0.1:8929` would TLS-fail
on every call, and because most host seams are best-effort those failures are
silent. The only mechanism `glab` honours for the protocol is a config file's
per-host `api_protocol`, so `gitlab_instance_env` also emits a
**controller-owned** `GLAB_CONFIG_DIR`: a 0700 temp dir (one per instance URL
per process, `atexit`-removed, made again if a temp cleaner removes it under a
long-lived process) whose 0600 `config.yml` carries just that host's
entry with `api_protocol: http`. The user's own glab config is read-only input
— the first `config.yml` found in `GLAB_CONFIG_DIR`, `$XDG_CONFIG_HOME/glab-cli`
(`~/.config/glab-cli`), then glab's macOS default `~/Library/Application
Support/glab-cli` — that one host's entry is re-copied on every call, so a `glab
auth login` token still authenticates even when it was made after a long-lived
process (the resident fleet worker, the dashboard) started, and no unrelated
forge's token is duplicated to disk.

The declaration-aware call sites: `sdlc
build` (`_open_story_cr`/`_bake_review_packet`, the run-start actor-identity
resolve, and `build_issue`'s whole issue-mirror lifecycle — close-link, CR
terms, the merge gate's CI poll, status announcements — which resolves the
instance for the inventory's recorded *kind* from cwd, where its `gh`/`glab`
subprocesses run), `sdlc fix` (`_resolve_fix_forge` mirrors `_resolve_fix_host`'s
non-raising auto-detect fallback but still raises on a malformed declaration;
threaded through `fetch_issue`/`stop_reason`/the stage loop/batch selection),
`sdlc issues init`, `sdlc issues assign`, `sdlc review-packet`, the scheduler's
approval poll (`approval.poll_approval` — a parked job in a local-forge repo
must poll that instance, or it never sees FX's approval and stays parked), and
the dashboard (`git_project_url` rewrites the PR/MR deep-link web base to the
declared instance, and `repo_forge` hands the host *and* instance to the
repo-health fetch — `github_stats.fetch_stats`/the per-`(host, slug, instance)`
TTL cache — so a declared local repo never reports the health of whatever
project shares its slug on gitlab.com; `make_server`'s single-repo mode
validates the declaration once at startup — registry-discovery mode resolves it
per-repo, per-request, best-effort, so one repo's bad file can't take the whole
dashboard down).

**Preflight line.** Every routed build/fix run logs `forge routing: <host>
[instance=<url>] (<source>)` beside the `harness routing: …` line
(`format_forge_preflight_line`), so which forge a run targeted — and whether
that came from an override, a declaration, or auto-detection — is always
auditable from the run log, not just inferred from behaviour.

### Codex build/QA adapter (Story 20.3-001)

The `codex` registry entry is the first concrete **non-Claude** adapter, proving
the abstraction end-to-end: a build or coverage/QA agent runs on Codex through the
same registry the default Claude slot uses.

- **Wrapper.** `scripts/codex-build-adapter.sh` receives the controller-assembled
  prompt on **stdin**, runs Codex headlessly via `codex exec`, and **forwards
  Codex's stdout verbatim** so the agent's `<<<RESULT_JSON>>>` block round-trips
  untouched. `--self-test` emits a schema-valid `build` block with no real Codex,
  and `HARNESS_AGENT_CMD` overrides the underlying command (e.g. to add
  `--full-auto`). Because the wrapper only ever runs `codex`, a run routed here
  spawns **zero `claude` processes** (AC3).
- **Dispatch seam.** `harness.dispatch_on_harness(harness, agent_type, prompt, …)`
  expresses the contract for running an agent on a resolved `HarnessConfig`: render
  the harness's own argv (`to_argv`), select its declared parser, and hand both to
  `dispatch_agent`. A registry harness (codex) uses its declared `codex-exec` parser;
  the built-in/`env` Claude slots keep the stream-json parser (`parser=None`), so the
  default path is unchanged. The build loop applies that same contract inline via
  `_harness_dispatch_kwargs` (Story 20.7-001, see *Per-role harness routing* above) so
  the routed `agent_cmd`/`parser` flow through the existing `dispatch` seam — keeping
  its thinking-cap/sandbox binding and test injection — rather than bypassing it.
- **Parsing.** Codex output is interpreted by the `codex-exec` parser
  (`PlainResultParser`, Story 20.1-002): it reads the result block straight from
  stdout, records usage as **unavailable** (never fabricated as zero), and treats
  any non-zero exit as a plain dispatch failure (no fabricated 429). The stage then
  advances exactly like a Claude stage.

### Streaming vs captured dispatch (Story 11.1-001)

The default command is `claude -p --output-format stream-json --verbose
--dangerously-skip-permissions`. When the resolved command requests
`stream-json`, `dispatch_agent` takes the **streaming** path
(`_dispatch_streaming`): it launches the agent with `subprocess.Popen`, writes
the prompt to stdin, and reads stdout **line by line**. Each line is appended
and flushed to the per-stage transcript
(`.sdlc-state.db.logs/<run>/<story>-<stage>-<attempt>.log`) as it arrives, so
`tail -f` on that file shows live activity within ~1 s instead of only when the
stage finishes. stderr is drained on a background thread to avoid a pipe-buffer
deadlock. Because reading stdout line-by-line blocks, a watchdog timer enforces
the wall-clock `timeout` the captured path got for free from
`subprocess.run(timeout=…)`: a stalled agent is killed at the deadline, which
closes stdout, ends the read loop, and surfaces as an `AgentDispatchError`
instead of hanging the build.

The terminal `result` event in the stream has the **same shape** as the old
`--output-format json` envelope, so the controller captures it during the loop
and hands it, with the accumulated stdout, to a shared `_interpret` step. That
step is harness-neutral: it builds a `CollectedOutput` and delegates to the
harness's **output parser** (see below), which owns `<<<RESULT_JSON>>>`
extraction, `usage`/`total_cost_usd`/`session_id` capture, and schema validation.
Unknown / non-JSON stream lines are teed to the transcript but ignored for
control flow.

Any command **without** `stream-json` (a custom `SDLC_AGENT_CMD`, or an older
agent) takes the **captured** path (`_dispatch_captured`, the original
`subprocess.run` with `capture_output=True`). A streamed run whose terminal
`result` event never arrives degrades gracefully: `_interpret` falls back to
parsing the accumulated stdout exactly as the captured path would, so a
malformed stream never fails the run on its own. The streaming path keeps the
verbatim stream in the transcript (it is the live view); the captured envelope
path still rewrites the transcript to the readable agent text.

### Pluggable output parsers (Story 20.1-002)

The Claude-specific *interpretation* (envelope unwrapping, usage/cost capture,
429/`resetsAt` rate-limit and "prompt is too long" context-overflow recognition)
used to live inline in `dispatch._interpret`. It is now an **output-parser
interface** (`sdlc/parsers.py`) so a non-Claude harness gets proper handling
instead of the lossy plain-stdout fallback. The split is *collection* vs
*interpretation*:

- **Collection** stays in `dispatch.py`: running the subprocess, streaming vs
  captured I/O, the kill-switch / heartbeat. It hands the result to a parser as a
  harness-neutral `CollectedOutput` (agent type, stdout/stderr, returncode,
  transcript path, the optional Claude `result` envelope, and any stream-captured
  reset epoch).
- **Interpretation** is per-harness, owned by an `OutputParser` resolved **by id**
  through `get_parser(parser_id)`. Each `harnesses.yaml` entry declares its parser
  id; `None` selects the built-in default. An **unregistered id fails fast** with
  `UnknownParserError` (the typo + the registered ids), never a silent mis-parse.

Three parsers ship:

- **`claude-stream-json`** — `ClaudeStreamJsonParser`, the built-in default. The
  former `_interpret` body, preserved **verbatim**, so the Claude path is
  byte-for-byte today's: the `<<<RESULT_JSON>>>` contract, `usage` /
  `total_cost_usd` / `session_id`, structured-429 / `resetsAt` rate-limits, and
  context-overflow detection all behave exactly as before.
- **`codex-exec`** — `PlainResultParser`, for a harness with a JSON contract but
  **no usage / rate-limit semantics**. It reads the harness-neutral
  `<<<RESULT_JSON>>>` block straight out of stdout and validates it against the
  *same* contract schema, but it does **not** unwrap a Claude envelope and has no
  rate-limit / context-overflow recognition — a non-zero exit is always a plain
  `AgentDispatchError`, never a fabricated 429. Usage is recorded as
  **unavailable** (`AgentResult.usage_available=False`, `usage=None`) rather than
  fabricated as zero, so cost tracking skips the stage and the run still advances.
- **`opencode-json`** — `OpenCodeJsonParser` (Story 29.2-003), for `opencode run
  --format json`'s NDJSON event stream: one JSON object per line, no envelope.
  It concatenates the `text` events' `part.text` back into the agent's response
  (which is where the `<<<RESULT_JSON>>>` block lives) and **sums** every
  `step_finish` event's `part.tokens` / `part.cost` — they are per-step, not
  cumulative — into the same four-key usage envelope the ledger reads, folding
  `reasoning` into `output_tokens` (no dedicated column, same as Claude's
  envelope). Like `codex-exec` it has no rate-limit/overflow semantics, and it
  never fabricates: an unparsable line is skipped, a stream that yields no
  `step_finish` records `usage=None`, and a stream that is not NDJSON at all
  degrades to reading raw stdout as the plain contract path. A contract miss
  still carries the run's telemetry on the exception (Issue #435), so an
  opencode stage that ends in prose records the tokens it really burned. When
  the stream yielded no usage at all but did name its session, the parser falls
  back to asking OpenCode itself — `opencode export <sessionID>`, captured to a
  **file** (the export truncates at ~64 KB through a pipe) with a 30s ceiling,
  and best-effort throughout: a missing CLI, a non-zero exit or a timeout leaves
  usage unavailable rather than failing a stage whose work already succeeded.

The `<<<RESULT_JSON>>>` contract (`sdlc.contracts.parse_and_validate`) is the
harness-neutral seam all three parsers validate against. `dispatch_agent(…, parser=…)`
threads the id from the resolved harness; with no id the default keeps today's
Claude behaviour, so the change is fully backward compatible. Adding a harness
that reuses an existing parser shape needs **no new Python** — only a
`harnesses.yaml` entry naming a registered parser id.

On the streaming path the same per-stage progress sink also accrues **running
token usage** (Story 11.1-003): a `UsageAccumulator` sums each assistant turn's
`message.usage`, and the running total is written to that stage attempt's row
(`stages.input_tokens` etc.) via `Ledger.stage_set_usage` as events arrive — so
a query mid-stage (`sdlc status`, the dashboard) sees spend building up rather
than only the end-of-stage total. The terminal `result` event is excluded from
the accumulator; when the stage finishes, `_record_stage_usage` overwrites the
row with the envelope's authoritative `usage`/`total_cost_usd` — **final value
wins, no double counting**, because both writes target the same columns. Cost is
not carried per turn in `stream-json`, so it lands only at this reconciliation
(still a strict improvement over the previous run-level-only total). The per-run
and per-story/stage breakdowns surface through the existing query path
(`stage_breakdown`, `_aggregate_run_usage`, `status_snapshot`) with no new schema.

**Run-level phases are metered too (Story 28.1-003).** The batch `sdlc fix`
doc-update phase (skill Phase 10b) dispatches a full agent once per batch, but
originally called only `event_log` — no `stage_start`/`stage_finish` — and dropped
the `AgentResult`, so its spend was *structurally* invisible: `stage_set_usage` is
an `UPDATE ... WHERE run_id/story_id/stage_name/attempt`, a 0-row no-op without a
pre-existing row, so no recording call alone could fix it and reconciliation had
nothing to repair. `_run_doc_update` now mirrors the same
`stage_start` → dispatch → `stage_finish` → `_record_stage_usage` shape every other
stage uses, writing a `doc-update` stage row whose tokens/cost are non-NULL. It
stays **advisory**: a dispatch failure closes the stage `FAILED` with
`failure_category` `doc-update-error` and whatever usage was available, and every
ledger call is wrapped so a ledger/DB fault in this path can never change the
batch's terminal. The stage is story-less (`story_id` `""`, matching what
`event_log` already records for the phase). Because `stages` carries a composite
foreign key onto `stories`, the phase first upserts a story-less **anchor row**
whose status is `PHASE` — deliberately outside the story-status vocabulary
`status_snapshot` tallies, so a batch-level phase satisfies the FK without ever
inflating the run's done/failed counts. `doc-update` is not one of the fixed
`build`/`coverage`/`review`/`merge` dashboard columns, so it renders in the run's
stage history. A single-issue `sdlc fix` never reaches this phase (the PostToolUse
hook covers those) and its telemetry is unchanged.

Reconciliation treats the anchor the same way. `reconcile_run` derives the run
terminal from the per-story statuses, and `PHASE` is neither `DONE` nor `SKIPPED`,
so an unfiltered pass would read the anchor as a permanent leftover and pin an
otherwise fully-landed batch to `NEEDS_ATTENTION` — the exact "residual
disagreement" Story 28.1-003 rules out. The terminal and the completed/failed
tallies therefore skip story-less rows: real stories always carry an id, run-level
phase anchors never do. The anchor is also outside `_PARKED`, so it is never a
reclassification candidate.

### The in-process-agent boundary (Story 20.6-002)

Epic-20 makes the controller's dispatch path **cross-harness**: `build-stories`
assembles a prompt and shells out through the dispatch seam (`sdlc/dispatch.py`),
so a role can be routed to any registry harness (`claude`, `codex`, …) via
`--harness`. Two skills deliberately stay **Claude-only**: `fix-issue` and
`resume-build-agents`.

> **Update (2026-07-15, issue #436):** `fix-issue` was migrated into the
> controller (`sdlc fix`) and now dispatches through the same seam as
> `build-stories`, so it is no longer in-process. It stays **Claude-only by
> policy** (not by mechanism): `sdlc fix` exposes no `--harness` flag, and
> `portability.py` keeps it in `CLAUDE_ONLY_SKILLS`. `resume-build-agents` is the
> only skill that still spawns its sub-agents in-process.

`resume-build-agents` spawns its sub-agents **in-process** with the Claude Code
`Agent` tool (`subagent_type` / `model` / `isolation="worktree"`). That tool is a
Claude Code primitive with **no CLI-harness equivalent** — there is no prompt to
hand to `codex exec`, so there is nothing to port. This is a design boundary, not
a gap to be closed later.

| Skill | Dispatch mechanism | Harness support |
|-------|--------------------|-----------------|
| `build-stories` | controller dispatch seam (`sdlc/dispatch.py`) | **Any registry harness** (`--harness build=claude,review=codex,…`) |
| `fix-issue` | controller dispatch seam (`sdlc fix` / `sdlc/fix_issue.py`) | **Claude only** (by policy — no `--harness` wiring yet) |
| `resume-build-agents` | in-process `Agent` tool (`subagent_type` / `isolation`) | **Claude only** |

`sdlc/portability.py` encodes this matrix as the single source of truth
(`CROSS_HARNESS_SKILLS`, `CLAUDE_ONLY_SKILLS`, `support_matrix()`) and exposes a
fail-fast guard: `assert_harness_supports_skill(skill, harness)` raises
`HarnessError` pointing back at this section when a Claude-only skill is asked to
run on a non-Claude harness, so a misrouted invocation fails before doing half a
run rather than crashing deep inside a sub-agent call.

### Kill-switch and heartbeat dead-man (Story 13.4-001)

A dispatched agent that hangs or loops must never hold an unattended run (or the
machine) hostage, so `_dispatch_streaming` bounds *any* stall and kills cleanly:

- **Process-group kill, not just the parent.** The agent is launched with
  `start_new_session=True` so it leads its own session / process group. When it
  must be terminated, the controller signals the whole **group**
  (`os.killpg(os.getpgid(pid), …)`) so a tool subprocess the agent spawned cannot
  be orphaned and survive the kill. `_signal_process_group` falls back to
  signalling just the direct child when the group cannot be reached (no pid yet,
  already reaped, or a platform without POSIX process groups).
- **Graceful then hard (`SIGTERM` → grace → `SIGKILL`).**
  `_terminate_process_group` sends `SIGTERM` to the group first so a well-behaved
  agent can flush and exit, waits `_TERM_GRACE_S` (10 s), then escalates to
  `SIGKILL` so a runaway is terminated for certain. A child that exits on
  `SIGTERM` is never `SIGKILL`-ed.
- **A stopped controller takes its agents down (Story 35.5-002).** Each agent's
  own session is out of reach of a signal aimed at the controller's group — the
  scheduler's `killpg` on a stopped job (budget cap, `cancel_requested`, the
  worker's shutdown) and a bare `kill` of `sdlc build` alike. So `sdlc build`,
  `fix` and `resume` run under `teardown.stop_guard()`: on SIGTERM or Ctrl-C the
  controller terminates every live agent's group through
  `_terminate_process_group` (concurrently, 3 s grace each), writes
  `<stage>: stopped by worker: <reason>` for every interrupted stage — the
  scheduler's own reason (`budget exhausted: …`, `cancelled by operator`,
  `worker shutdown`) when it stopped the job, else the signal (`SIGTERM` /
  `SIGINT`) — closes the run `FAILED` (never left `IN_PROGRESS`; the stage rows
  stay as crashed attempts, so `sdlc resume --run <id>` re-enters from that stage) and exits `128 + signal`
  (143 / 130). No new agent is dispatched once a stop is under way, and the stop
  is a `BaseException`, so no stage or bugfix handler records it as a failure.
  A foreign SIGTERM/SIGINT handler already in place is left alone.
- **Backstop for a controller killed first.** The scheduler launches every job
  with `SDLC_AGENT_PIDS_DIR` set; the controller keeps one `agent-<pid>` file
  (`<pid> <pgid>`) there for each live agent, and the scheduler writes its
  `stop-reason` there just before signalling the job. After stopping a job the
  scheduler kills any group still on file (SIGTERM, then SIGKILL) and logs
  `job N: reaped orphaned agent pid P` — at all three stop sites.
- **Two independent kill triggers.** The existing wall-clock `timeout` (default
  `DEFAULT_TIMEOUT_S`, 3600 s) is joined by a **heartbeat dead-man**: an
  output-idle monitor thread that kills the agent after `stall_timeout` seconds
  with no stream line (`DEFAULT_STALL_TIMEOUT_S`, 300 s; `None` disables it). The
  monitor re-arms on every line received, so slow-but-productive work is never
  killed, while a genuine hang is caught far inside the wall-clock bound. The
  raised `AgentDispatchError` names which trigger fired (`stalled: no output for
  Ns` vs `timed out after Ns`).
- **Quarantine + ledger.** On a kill the partial transcript is copied to a
  `<transcript>.killed` sibling (`_quarantine_transcript`) so the event can be
  reviewed without the next run overwriting the live log, and the quarantine path
  is included in the error message — which the build loop records as the failed
  stage's `event_log` entry, so the kill is captured in the ledger through the
  existing dispatch-error path (no new schema).

The **captured** path (a non-streaming `SDLC_AGENT_CMD`) also launches with
`start_new_session=True` for group isolation, but relies on
`subprocess.run(timeout=…)` reaping the direct child; full graceful
process-group escalation and the heartbeat live on the streaming path, which is
the default real-agent dispatch. This complements Epic-12 story 12.1-002
(preflight hang guard, which prevents recursive self-invocation): 12.1-002 bounds
the test command, this bounds the agent subprocess itself.

### Per-story working directory (Story 17.2-001)

`dispatch_agent(…, cwd=…)` is the seam that lets the controller run an agent in
a directory other than its own cwd. It threads straight onto the `subprocess`
call of **both** dispatch paths (`subprocess.run(cwd=…)` /
`subprocess.Popen(cwd=…)`); `cwd=None` inherits the parent's working directory,
so the no-isolation path is byte-for-byte today's.

### Deny baseline under the permission bypass (Story 13.1-001)

Every dispatched agent runs `claude -p … --dangerously-skip-permissions`: with no
human to approve tool calls, the bypass is what lets a headless agent actually
write files, commit, and call `gh` instead of being silently denied. That same
bypass, though, gives the agent the blast radius of the whole machine. The deny
baseline narrows it back down **without** reintroducing prompts (which would
break unattended runs).

The flag suppresses the permission *prompt*; it does **not** disable an explicit
deny list supplied on the command surface. `settings.json`'s `permissions.deny`
*is* bypassed by the flag — so it is the wrong enforcement point — but
`--disallowedTools` on the `claude` invocation is honoured. So `resolve_agent_cmd`
appends the baseline as `--disallowedTools "<rule>,<rule>,…"` to the **built-in
default command only**. The default baseline (`DENY_BASELINE` in
`dispatch.py`) is:

| Rule | Blocks |
|------|--------|
| `Read(~/.ssh/**)` / `Write(~/.ssh/**)` | reading or tampering with SSH keys |
| `Read(~/.aws/**)` | reading AWS credentials |
| `Read(**/.env*)` | reading `.env` secret files anywhere in the tree |
| `Bash(curl * \| bash)` | "pipe the internet into a shell" remote execution |
| `Bash(ssh *)` | outbound SSH egress |

The rules are deliberately narrow — they block only the listed secret paths and
egress shells, so ordinary development (editing repo files, running the test
command) is unaffected.

Precedence mirrors model routing (Story 14.2-001): the baseline decorates only the
built-in default. A `SDLC_AGENT_CMD` or an explicit `agent_cmd` is the escape
hatch and **owns its own permission posture**, so no deny rules are appended to it
— an operator taking over the command can set their own `--disallowedTools`.

**Per-repo override.** Set `SDLC_DENY_BASELINE` to a comma-separated rule list to
*replace* the baseline for one repo without editing controller code, or to the
empty string to opt out entirely (the flag is then omitted and the default is
byte-for-byte its pre-13.1 form). Whitespace is trimmed and blank entries
dropped, so `"Read(~/.aws/**), , Bash(ssh *)"` resolves to two rules. Unset → the
built-in baseline, so the secure default needs no configuration.

The stronger option for genuinely untrusted repos is the opt-in container sandbox
(Story 13.4-002); the deny baseline is the host-path floor that always applies.

### Container sandbox for untrusted repos (Story 13.4-002)

The deny baseline narrows what a dispatched agent can touch on the **host**. For a
genuinely untrusted repo — one you're reviewing or building but don't trust — the
stronger, **recommended** option is to give the agent no host or network reach at
all: run it inside a container. This is opt-in (`--sandbox`, or `SDLC_SANDBOX=1`
per repo); trusted local runs stay on the host, where the deny baseline is the
floor.

When enabled, `dispatch_agent` resolves the agent command exactly as on the host
path (default, `SDLC_AGENT_CMD`, deny baseline, routed model — all unchanged) and
then **wraps** it in a hardened `<runtime> run` invocation (`_apply_sandbox` /
`sandbox_wrap` in `dispatch.py`). The wrap is transparent: the prompt still
arrives on stdin and the agent's `stream-json` / `<<<RESULT_JSON>>>` envelope
still streams out on stdout, so usage extraction, schema validation, the branch,
and the commits are **byte-for-byte the host path's** — the result contract is
unchanged.

**Containment, not detection (issue #614).** Only the code-writing roles —
`build`, `coverage`, `bugfix` (`SANDBOXED_ROLES`) — are wrapped; review keeps the
read-only deny floor (#685) on the host and merge stays on the host for forge
auth. A contained story never gets a linked worktree (its `.git` file points
into the primary `.git`, which is never mounted): `_prepare_story_workdir` cuts a
self-contained `git clone --local --no-hardlinks` (no object file shared with
the primary) at `.claude/worktrees/sandbox-<run>-<story>` at
*any* concurrency, after the controller's own host-side `git fetch origin`, so
the build prompt branches from the fetched base and never fetches. `origin`
keeps the real forge URL for the host-side push/merge stages, and after every
contained dispatch the controller fetches `feature/<id>` back into the primary.
Before that fetch-back — and before any host-side git in the clone (the
controller's push, the host review/merge agents) — `reset_sandbox_clone_git`
rewrites the clone's `.git/config` from the primary's trusted values, empties
`.git/hooks` and deletes `commondir`/`config.worktree`/alternates redirects, so a
hook, `core.sshCommand`, `core.fsmonitor`, `core.hooksPath` or
`credential.helper` planted by the contained agent never executes on the host. A
clone whose `.git` is no longer a plain directory is refused, loud. A clone
re-created for a story whose branch the primary already holds checks that
branch out. Teardown keeps the clone if the fetch-back fails, so no unpushed
commit is lost.
Dispatch refuses (`SandboxUnavailableError`) to mount the primary checkout (the
`cwd=None` shared-root path), any ancestor of it, or a linked worktree — so a
`cd /abs/primary && git ...` escape (#607) cannot resolve inside the container.
The #612 primary-checkout detector stays on as the belt.

The container is locked down:

| Flag | Effect |
|------|--------|
| `--network bridge` | the runtime's ordinary network (default) — the contained agent is the claude CLI and must reach the API; what the sandbox contains is the **filesystem**. `SDLC_SANDBOX_NETWORK` points at an egress proxy network when one exists |
| `--cap-drop ALL` | every Linux capability dropped |
| `--security-opt no-new-privileges` | no privilege escalation inside the container |
| `--user <uid>:<gid>` | runs as the **host operator's non-root uid/gid**, so mounted files stay owned by you |
| `--userns keep-id` (podman only) | rootless podman maps that uid 1:1, otherwise git rejects the clone as "dubious ownership" |
| `--pull never` | only the locally built, pinned image ever runs — dispatch never fetches one |
| `-v <story clone>:/workspace:Z` + `-w /workspace` | the story's self-contained clone is the only writable mount; the agent runs there |
| `-v <uv/npm cache>:/cache/{uv,npm}:ro,z` | host package caches, read-only, with `UV_OFFLINE=1` / `npm_config_offline=true` — mounted only if present |
| `--rm` | the container is discarded after the stage |

**Fail-fast (AC3).** If `--sandbox` is requested but no container runtime is on
`PATH`, dispatch raises `SandboxUnavailableError` **before any agent launches** —
it never silently falls back to an unsandboxed host run. Runtime is auto-detected
(`podman`, then `docker`) or forced with `SDLC_SANDBOX_RUNTIME`.

**Configuration knobs** (all optional):

| Env var | Default | Purpose |
|---------|---------|---------|
| `SDLC_SANDBOX` | unset (off) | per-repo opt-in equivalent of `--sandbox`; also covers resumed runs |
| `SDLC_SANDBOX_IMAGE` | the pinned image id for this host's arch | override the image. The default is built from `controller/sandbox/Containerfile` by `scripts/deploy.sh`, which records its `sha256:` image id in `controller/src/sdlc/config/sandbox-image.yaml` (one line per arch — each host builds its own). No pin for this arch and no override → dispatch refuses; a tag is never honoured as a pin. The Containerfile itself builds from upstream tags, so two builds are not byte-identical — reproducibility lives in the recorded image id, not in the build |
| `SDLC_SANDBOX_RUNTIME` | auto (`podman`→`docker`) | force a specific runtime |
| `SDLC_SANDBOX_NETWORK` | `bridge` | network mode — point at an egress-filtering network when the host runs one; an allowlisted egress network is a later story |

Because egress is off by default, an agent inside the sandbox cannot reach the
Anthropic API unless the operator opts into a filtering egress network via
`SDLC_SANDBOX_NETWORK` (and mounts/forwards credentials accordingly). Building
that proxy is out of scope; the hook is the network knob. The `--sandbox` flag is
bound onto the real dispatch seam in `_resolve_dispatch` and persisted per run, so
a resumed run keeps the same isolation; `SDLC_SANDBOX` is honoured directly at the
dispatch boundary and so covers runs the flag never threaded through.

## Per-story worktree isolation (Story 17.2-001)

Until concurrency, every story built in the **shared repo root**: the build
agent ran `git checkout -b feature/<id>` in one working tree. That is unsafe the
moment two stories run at once — they would fight over one index and working
tree. So a real `parallel` run now gives each story its **own git worktree**.

`_prepare_story_workdir(opts, story, ledger, run_id, real_run=…)` decides, per
story, what cwd its agent runs in:

- **Real `parallel` run** → `create_story_worktree(root, story_id, run_id)` makes
  a checkout at `<root>/.claude/worktrees/agent-<run>-<story>`. The path follows
  the `agent-*` convention the orphan-sweeper (`hooks/sweep-orphan-worktrees.sh`)
  and the worktree-bootstrap hook (`hooks/forge-worktree-bootstrap.sh`) already
  key off, and `.claude/worktrees/` is gitignored so the checkouts never show in
  `git status`. The worktree is checked out **detached at the base ref**
  (`origin/main` when set, else `HEAD`), so the build agent cuts its own
  `feature/<id>` branch **inside** it exactly as on the shared-root path — the
  build prompt is unchanged. Concurrent stories therefore land on separate
  worktrees and separate branches over one **shared object store**, with no
  shared index or working-tree contention.
- **`--sequential` (or `--concurrency=1`)** → `None`: one story at a time cannot
  collide, so the shared root is kept for byte-for-byte back-compat.
- **A fake-dispatcher (test) run** (`real_run=False`) → `None`: orchestration is
  exercised without touching the real repo, exactly like the `_reposition_head`
  and close-out reconcile guards.
- **Worktree creation fails** (no repo, colliding path) → it logs the reason and
  falls back to the shared root: a `WorktreeError` is recoverable, **never**
  fatal to the build.

The chosen path is recorded on the story row (`stories.worktree_path`, added by
migration 5) so teardown (Story 17.2-002) and observability can locate the
checkout. `_run_story` binds the worktree onto the dispatch seam as `cwd` via
`functools.partial`, so **every** dispatch for that story — each stage, the
envelope re-ask, the commit-lint amend, and the bugfix loop — runs inside the
isolated checkout.

## Per-story worktree teardown (Story 17.2-002)

Creating a worktree per concurrent story (17.2-001) is only safe if each one is
cleaned up again — otherwise a long `parallel` run leaks `agent-*` checkouts on
disk, or a crash/resume trips a duplicate `git worktree add`. Story 17.2-002
closes the lifecycle, reusing the merged-worktree-removal semantics of
`hooks/worktree-gc.sh` and the registration-aware safety of
`hooks/sweep-orphan-worktrees.sh`.

- **Close-out (AC1).** When a story reaches a **terminal** outcome — `DONE`,
  `FAILED`, or a per-story `NEEDS_ATTENTION` (including the failure-isolation
  `FAILED` of a worker that raised) — `_teardown_story_workdir` looks up the
  story's recorded `worktree_path` and calls `remove_story_worktree`, which runs
  `git worktree remove --force` then `git worktree prune`. The `feature/<id>`
  branch and its commits are **never** touched: the branch/PR is the deliverable,
  so committed work survives (R10); `--force` only discards the worktree's own
  expendable working-tree state. Teardown is **keyed by the story's own recorded
  path**, so it can never race or remove a peer worker's in-flight checkout — and
  on the parallel path it runs on the scheduler thread as each outcome is applied
  (never inside a live worker) for belt-and-braces. It is best-effort and never
  fatal: a removal failure is logged (the orphan-sweeper will later reclaim it),
  not raised.
- **Resumable holds keep their worktree.** A rate-limit park (`RATE_LIMITED`) or
  cost-gate pause `break`s/`continue`s *before* teardown, so the in-flight story's
  worktree is preserved for re-entry rather than torn down mid-flight.
- **Orphan sweep (AC2).** A crash or abort leaves the worktree behind. The
  existing `hooks/sweep-orphan-worktrees.sh` (6-hour `agent-*` sweep) reclaims it,
  and crucially **never removes a checkout `git worktree list` still tracks** —
  the same registration guard the controller uses via
  `_worktree_registered_paths`, so an in-flight story's worktree is safe even
  while the sweeper runs.
- **Resume re-attach (AC3).** `create_story_worktree` is deterministic on
  re-entry: if the target path is **still a live registered worktree** it is
  re-attached (returned as-is, preserving the resumed branch and committed work)
  rather than re-added; if a **stale directory** git no longer tracks is found, it
  is cleared and pruned before a fresh `worktree add`. Either way a `resume` never
  hits an "already exists"/"already registered" failure.
- **Resume close-out of end-crash stories.** A story whose stages are all `DONE`
  but whose status was never finalised ("end-crash") owns no stage to dispatch,
  yet it is **not** nothing-to-resume — it is closed out (`DONE`, no dispatch) and
  its worktree torn down, both in the dispatch loop *and* when it is the only kind
  of work left. (Previously an end-crash-only run short-circuited as a no-op,
  stranding the run `IN_PROGRESS` and leaking its worktree — tearing the worktree
  down while leaving the run resumable would be an incoherent half-state, so the
  story is finalised instead.) `run_resume` therefore treats a run as
  nothing-to-resume only when it has neither dispatchable work nor an end-crash
  story to finalise.

`--sequential` / `--concurrency=1` and fake-dispatcher (test) runs record no
worktree, so teardown is a no-op and the shared-root path stays byte-for-byte
unchanged.

## `sdlc fix` worktrees (Story 35.5-011)

`sdlc fix` used to run every stage in the operator's checkout. Its agents'
opening `git checkout -b` switched the user's branch, its draft commits leaked
into an unrelated docs MR, and its merge prompt's "return to main" pulled local
`main` under the user (#799). An interrupted run also left the checkout on an
empty `feature/issue-<N>`. The #590 dirty-tree guard existed only because of
that shared checkout.

Every **real** fix now works in its own worktree, at any concurrency. Unlike a
build, there is no shared-root mode and no fallback:

- **Single issue** — `run_fix` calls `_open_fix_worktree` right after the run
  row opens and before preflight. That helper is `create_story_worktree` plus
  `set_story_worktree`, giving `.claude/worktrees/agent-<run>-issue-<N>`,
  detached at the base ref. The dispatch seam is bound to it with
  `functools.partial(dispatch, cwd=workdir)`, so investigation, every stage, the
  commit-lint amend, the bugfix loop and the summary all run there. The agent
  cuts `feature/issue-<N>` inside the worktree.
- **Batch** (`sdlc fix all` / `next`) — each issue gets its own worktree in
  `_run_one`, including under `--sequential` / `--concurrency=1`. The batch no
  longer runs `_reposition_head` on the checkout. The doc-update phase cuts its
  branch in a worktree of its own (`agent-<run>-doc-update`), removed
  afterwards. Batch investigation is read-only and still shares the repo root.
- **No worktree, no fix.** A `WorktreeError` refuses the run with the reason: a
  single fix is closed `ABORTED` before preflight, and a batch issue is
  `FAILED`. A doc-update phase with no worktree is skipped. None of them falls
  back to the checkout.
- **Close-out.** A single fix's terminal exits (merged, failed,
  `NEEDS_ATTENTION`, `AWAITING_APPROVAL`, a red preflight, a blocked
  investigation) call `_teardown_story_workdir`, as a build story's close-out
  does. The branch/PR is kept, and unpushed commits are pushed first
  (Story 35.5-001). A `RATE_LIMITED` park keeps its worktree.
- **Resume.** `resume_fix` re-attaches to the worktree recorded on the story
  row. The path is deterministic, so a worktree that was torn down is re-cut in
  the same place. If it cannot be created, the resume is refused and the run
  stays as resumable as it was.
- **Operator files (#685).** The snapshot and damage check still guard the
  operator's checkout (`operator_root`), not the fix's worktree.
- **Dirty checkouts.** A dirty checkout no longer refuses a fix. `--allow-dirty`
  is still accepted so existing scripts and frozen queue argv parse, but it has
  no effect. A fleet worker's own sync check (a tracked-dirty clone is
  refused) is unchanged.

Preflight still runs in the repo root, as `sdlc build`'s does. Fake-dispatcher
(test) runs get no worktree.

## Per-run token budget gate (Story 14.1-001)

`sdlc build --budget=<N>` sets a **token** ceiling the controller respects
between stories. Tokens — not dollars — are the governance primitive: on a
Claude Max subscription the `total_cost_usd` the agent envelope reports is an
**API-list-price equivalent** computed from usage, never real spend on the flat
monthly fee. A `$`-denominated budget (`--budget=$5`, `--budget=30usd`) is
accepted as a convenience and converted to a notional token ceiling via
`usd_to_notional_tokens` (rate `NOTIONAL_USD_PER_MILLION_TOKENS`, a documented
≈$15/Mtok constant — guidance, not a billing fact); the original dollars are
kept only for display.

The gate reads the live accrual from `Ledger.run_usage_totals(run_id)` — the
same per-stage token columns the 11.1-003 streaming path writes — and is checked
in `run_build` **before each story is dispatched** (per submission on the
continuous parallel scheduler, per story on the serial path), never mid-stage.
Because the just-finished story's stages are already committed and the unbuilt
stories are still `TODO`, no committed work is ever discarded (R10 holds). When
accrued tokens cross the ceiling, `_budget_close_out` applies the
`--budget-policy`:

- **`pause`** (default): records a NEEDS_ATTENTION-style reason and leaves the
  run `IN_PROGRESS`, so `Ledger.latest_resumable_run` — and therefore
  `sdlc resume` — picks it up once the budget is raised.
- **`abort`**: records the reason and stamps the run `ABORTED` (terminal); not
  auto-resumable.

The budget (and policy) is persisted in the run's config event, and `run_resume`
**re-enforces** it: the same pre-dispatch `_budget_exceeded` check runs in the
resume loop, and because the accrual carried in the ledger already counts the
pre-pause spend, resuming a paused run *without* raising the ceiling re-pauses
immediately (dispatching nothing) rather than continuing unbounded.
`sdlc resume --budget=<N>` raises the ceiling so the run can finish — that is
what "resumable once the budget is raised" means. The pause/abort close-out is
shared between `run_build` and `run_resume` via `apply_budget_stop`, so a resume
halts identically to a fresh build.

Either way the reason logged to the ledger — and the `sdlc build` summary line —
renders any dollar figure through `notional_cost_label`, e.g.
`$0.62 (API-equivalent, not billed on subscription)`, so the `$` is never
mistaken for actual spend (the dashboard, owned by Epic-11, renders the same
label). With no `--budget` the path is byte-for-byte today's behaviour (the gate
is skipped; `0` means "no ceiling", never "ceiling of zero").

## Pre-dispatch cost estimate and warning (Story 14.1-002)

Before each stage is dispatched the controller computes a lightweight **usage
estimate**, records it on the stage row, and surfaces it — so an operator sees
roughly what a stage will spend *before* it runs, and can gate expensive work.
This is guidance only; the authoritative figure remains the post-stage
`--output-format` usage envelope reconciled at completion.

The estimator lives in `sdlc/cost_estimate.py`. `estimate_stage(stage, prompt,
*, historical_tokens)` returns a `StageEstimate` (prompt tokens, projected total
tokens, notional `$`, and a `calibrated` flag):

- **Heuristic.** Prompt tokens are `len(prompt) // ~4` chars; the projected total
  is `prompt_tokens × stage_factor`, where the per-stage factor (`build` 12×,
  `merge` 3×, …) reflects how much a stage amplifies its prompt into output +
  tool round-trips. The projection is floored at the prompt's own tokens.
- **Calibration.** When the ledger already holds recorded usage for that stage,
  `Ledger.historical_stage_tokens(stage)` (the average of past DONE attempts that
  recorded usage) overrides the crude factor — the estimate self-improves as the
  ledger fills, and the event is tagged `[calibrated from history]`.
- **Notional `$`.** Tokens convert to dollars at the same notional rate as the
  budget gate and render through `notional_cost_label`, so the `$` is never
  mistaken for real spend on the subscription.
- **Price table (Story 34.2-001).** `MODEL_USD_PER_MILLION_TOKENS` is keyed by
  exact model id (`claude-opus-5-5`, `claude-sonnet-5-5`, `claude-sonnet-5`,
  `claude-haiku-5-5`, `claude-haiku-4-5`, …) with separate input / output /
  cache-read rates, and carries `PRICE_TABLE_VINTAGE`. `claude-haiku-5-5` is
  priced by prompt length ($0.10 / $0.50 up to 100,000 prompt tokens, $0.50 /
  $2.50 above, per Anthropic's pricing page): a stage row aggregates many
  requests, so `usage_cost()` prices it at the short tier unless the caller
  passes `long_prompt=True` — a lower bound for a long-prompt stage. Tier aliases resolve through
  `model_routing.TIER_MODEL_IDS`; a dated snapshot id matches its base id.
  `usage_cost()` prices a stage usage row per token class (cache writes at 1.25×
  input). Every displayed `$` — run header, runs list, per-story cell,
  per-stage tooltip and the budget-gate accrual — reads each attempt through
  `_priced_cost` (table price when it has token counts, reported `cost_usd`
  otherwise), so one run never shows two totals; the ledger `cost_usd` column
  stays harness-reported for `usage-reconcile`. The pre-dispatch estimate, which only knows a token total, uses the
  input/output average (`blended_usd_per_million`). The dashboard run header and
  `sdlc status` show the vintage beside the `$` (`$0.231 · prices 2026-10-17`).
  An id with no entry costs at the opus default and `sdlc doctor` warns once per
  id (`Model pricing`). `DEFAULT_USD_PER_MILLION_TOKENS` (the budget-gate prior)
  is unchanged for the routing-off path.

`_estimate_stage_cost` (in `build.py`, called from `_run_story` before
`_dispatch_stage`) renders the prompt, estimates, writes the estimate to the
stage row via `Ledger.stage_set_estimate`, and logs a `pre-dispatch estimate`
event. It is **best-effort**: any failure degrades to `None` and the stage
dispatches exactly as today.

**Threshold gate.** `sdlc build --cost-threshold=<N>` sets a per-stage token
ceiling for the *estimate* (a `$` value is accepted and converted, like
`--budget`). When an estimate crosses it (`_over_cost_threshold`):

- in `--auto` the controller **warns and proceeds** (the warning names the
  estimate, the threshold, and the notional `$`);
- **interactively** (no `--auto`) it **gates before any spend** — the stage row
  is finished `SKIPPED` with category `cost-gate`, the gated story is parked
  `NEEDS_ATTENTION`, and no agent is dispatched (R10: no work started, nothing
  discarded).

A threshold of `0` (the default) means "no gate": the estimate is still computed
and recorded, but never warns or gates — behaviour is otherwise unchanged.

**Resumable, not a silent bypass.** The interactive gate pauses the *run*
resumably — mirroring the budget pause, it raises an internal `_CostGatePause`
that the scheduler turns into a `cost_gated` close-out which leaves the run
`IN_PROGRESS` (never a terminal status `latest_resumable_run` couldn't surface).
The threshold is **persisted in the run config**, so `sdlc resume`
**re-enforces** the same gate rather than rebuilding options with `threshold=0`
and silently dispatching the stage the original run gated. To continue a gated
story, raise or clear the gate on resume: `sdlc resume <scope> --cost-threshold=0`
(disable) or `--cost-threshold=<higher>`. The persisted threshold + the SKIPPED
(not DONE) gated-stage row mean the resumed run re-attempts exactly that stage.
`--auto` is persisted alongside the threshold too, so a resumed auto run keeps
its **warn-and-proceed** posture and never flips to interactive and wrongly gates
a stage the original auto run would have run straight through.

**Estimate-vs-actual reconciliation.** On a stage's successful completion,
`_reconcile_estimate` compares the recorded estimate against the authoritative
token total from the agent envelope and logs an `estimate reconciled: est ~X vs
actual Y tokens (±Z%)` event. The persisted reconciliation is the
`estimated_tokens`/`estimated_cost_usd` columns sitting alongside the actual
usage columns on the same stage row (ledger Migration 3), which is also what
feeds the next run's historical calibration.

## Per-task model routing (Story 14.2-001, engaged by default in Story 28.4-001)

Not every stage needs Opus. `sdlc build --model-routing=<profile>` dispatches
each pipeline stage on a model matched to its cognitive load, cutting quota burn
where quality is not at stake while pinning the strong tier where it is. The map
lives in `sdlc/model_routing.py` as a frozen `ModelRoutingConfig` (per-stage map
+ escalation policy), and
`select_model(stage, config, *, fallback_points, high_risk, signal)` is the
single chooser. Since Story 28.3-001 the escalation input is the story's
committed 28.2-002 prediction (`signal`, an `EscalationSignal`), not its point
label — see "Prediction-keyed escalation" below.

### Routing states

There are exactly two, and the difference is what an **absent** setting means:

| `model_profile` | Effective routing |
|---|---|
| unset (absent / empty) | **Balanced** — the shipped default map below |
| `balanced` / `quality-first` / `quota-max` | that profile |
| `off` / `none` (explicit only) | no `--model` on any stage; the CLI default model runs everything |
| anything else | hard error (a typo must never quietly re-route a high-stakes stage) |

**Story 28.4-001 flipped the default.** Under the original Story 14.2-001
semantics an empty `model_profile` meant "routing off" — and empty was the state
of every run, so the cost control never actually engaged. The 2026-07-19 dataset
(336 session logs, 374 stage attempts) shows the signature: zero Sonnet sessions
anywhere, `merge` — mechanical fetch/resolve/PR work — running 37 times on Opus
4.8 and 33 on Fable 5 (11.6% of spend), and the model tracking whatever the CLI
default of the day was (all Opus in June, all Fable 5 in July), which is what no
`--model` flag being passed looks like. A governance control that fails
silent-and-expensive is worse than no control, so an unset profile now resolves
to Balanced and only an explicit `off` disables routing.

**Every run announces its routing.** Before the first dispatch, `run_build`
prints a banner to stderr and writes the same lines to the run's events with
`source='routing'`: the resolved profile, the effective per-stage map *after*
every override, and the escalation thresholds in effect. Routing off logs at
`warn` and prints loudly —
`MODEL ROUTING OFF: CLI default model used for ALL stages` — so the expensive
state is never mistaken for routine. `sdlc status --markdown` and the dashboard
render the same facts post-hoc from the run row (below), alongside the per-stage
model each attempt actually ran on (the `stages.model` column, Story 28.1-002).

**`sdlc doctor` guards against the regression** (`check_model_routing`): it
reports the routing that governed the most recent run — CLEAN with the profile
name when engaged, **WARN** when off on an attended single-story run, and
**FAIL** when off on an *unattended-looking* one (a batch of more than one story,
or a `--budget` ceiling set — nobody is watching those, and a budget means cost
was explicitly a concern). `run_build` raises the same warning in its preflight
banner.

### Resolve-and-freeze (resume identity)

The controller guarantees a resumed run behaves identically to the original
(Epic-10 resume machinery, Epic-12 resume discipline), so the flip must never
reach an in-flight run. Two rules enforce that:

1. **The whole resolved config is frozen, not just the profile name.**
   `_resolve_run_routing` resolves once at run creation — profile, effective
   per-stage map after overrides, escalation thresholds, and whether
   `SDLC_AGENT_CMD` replaced the agent command — and `Ledger.run_set_routing`
   persists it as JSON on the `runs.model_routing` column (Migration 15).
   `run_resume` reads it back with `Ledger.run_routing` and replays it via
   `config_from_snapshot`, never re-reading `.sdlc-model-routing.yaml` or the
   overrides. Freezing only the *name* would be insufficient: a resume that
   re-derived the map from the name could still pick up an edited config file.
   A deliberate routing change on resume is out of scope for a plain resume — it
   would need an explicit re-resolve flag.
2. **Legacy runs are migrated, not reinterpreted.** Runs created before the flip
   persisted `model_profile: ""`, which meant off then and would mean Balanced
   now. Migration 15 carries a data backfill (`_MIGRATION_BACKFILLS`) stamping
   every pre-existing run row with an explicit `off` snapshot, so resuming one
   keeps its original routing-off behaviour rather than being silently upgraded.
   A run row with no snapshot at all reads as off for the same reason.

### The Balanced map

The shipped default profile is **Balanced**:

| Stage | Default | Escalates to Opus when… |
|---|---|---|
| `discovery` | Haiku | — (structured extraction) |
| `build` | Sonnet | predicted-heavy (28.3-001) — see the resume-determinism note below |
| `coverage` | Sonnet | — (tests need correctness) |
| `review` | Sonnet | high-risk (`risk_gate`) **or** predicted-heavy |
| `adversarial` | Sonnet | high-risk (`risk_gate`) **or** predicted-heavy — an Opus **floor**, not a pin (Story 27.2-002) |
| `merge` | Haiku | — (mechanical) |

The adversarial skeptic's Opus is a **floor tierable downward for low-risk only**
(Story 27.2-002): a low-risk story (predicted cheap, no high-risk flag) runs it
on Sonnet, but a high-risk or predicted-heavy story keeps Opus. Tiering can never
downgrade a high-risk story below the floor. When the review slot resolves to an
external reviewer (the Codex CLI backend in `config/adversarial-reviewers.yaml`)
there is no model choice to tier — the reviewer owns its own runtime.

Two documented alternatives ship alongside it: **Quality-first** (Opus
everywhere) and **Quota-max** (cheapest everywhere, with the adversarial skeptic
tiered to Sonnet on low-risk work but keeping its Opus floor on high-risk /
predicted-heavy stories, and a higher escalation bar). A per-repo
`.sdlc-model-routing.yaml` additively overrides the chosen profile's stage map,
escalation thresholds, or escalation model — mirroring `risk_gate.py`'s
`.sdlc-risk-config.yaml` convention. A missing file is a silent no-op; a
malformed one is a hard error.

### Prediction-keyed escalation (Story 28.3-001)

**"Predicted-heavy" replaces "points ≥ threshold" as the escalation input.**
The 2026-07-19 dataset showed points are near-constant noise on this factory's
own work (172/193 builds on one of two values), so keying model escalation on
them — with routing about to be engaged by default — would have keyed model
choice to noise. `select_model` now escalates an escalatable stage when the
story's **committed 28.2-002 prediction** is confident and crosses either bar:

| Threshold | Balanced | Quota-max | Override key (`.sdlc-model-routing.yaml`) |
|---|---|---|---|
| Predicted story-total tokens | 2,000,000 | 4,000,000 | `predicted_tokens_threshold` (int) |
| Predicted rework probability | 0.5 | 0.75 | `rework_threshold` (number in [0, 1]) |

Like the predictor's own weights these defaults are documented **priors anchored
to the dataset's scale**, not fitted cut points — n=76 reconciled stories is far
too thin to fit thresholds on. 2M predicted tokens (~$30 notional at the
documented $15/Mtok rate) marks a story forecast to sit in the heavy tail of the
factory's own story totals; an even-odds rework forecast means the cheap tier is
more likely than not to pay for a retry. The per-repo override is the
calibration lever as a repo's own reconciled history accumulates.

#### Repo-level `predict` and calibrated bars (Story 34.5-002)

`--predict` used to exist only as a CLI flag, and a queue/fleet job replays a
frozen flag vector that never carries it — so a fleet build silently ran the
points-keyed fallback. `model_routing: {predict: true}` in
`.sdlc-model-routing.yaml` now turns prediction on for every build of the repo.
`resolve_predict` (called at the top of `run_build`) settles it once:
`--predict` / `--no-predict` > the repo file > off, and the routing banner prints
the winner (`model routing: prediction on (from .sdlc-model-routing.yaml)`). A
repo with no routing file, or one without the key, behaves exactly as before; a
resume replays the `predict` its run persisted rather than re-resolving.

The bars themselves are fitted by `sdlc routing calibrate` (`calibrate.py`), an
operator command rather than something a build computes, because each host's
ledger holds only its own history. It merges the reconciled stories of every
`--ledger` (the `prediction_training_rows` reader the predictor trains on),
deduplicates by `(run_id, story_id)`, and drops runs whose `config` event stamped
a different `origin` than the current repo's (a run that stamped none — one
predating this story — is kept). `predicted_tokens_threshold` is the p75 of actual
story-total tokens; `rework_threshold` is twice the observed rework rate, clamped
to [0.05, 0.95]. Fewer than `MIN_GLOBAL_SAMPLE` stories → "no sample", exit 1,
nothing written.

The plumbing: `_predict_story_cost` (the shared build/resume pre-dispatch hook)
mirrors whichever forecast governs the story — a fresh prediction, or the
committed ledger row a re-entered story already carries (`Ledger.story_prediction`)
— into a per-story `EscalationSignal` cache on the run's options, and
`_select_stage_model` feeds it to `select_model`. Because the signal is
**committed before the first dispatch and replayed verbatim on re-entry**, it is
resume-stable by construction — which is why `build` may escalate on it
deterministically even though it still ignores the live-git risk signal.

**The Epic-08 risk input is unchanged.** `high_risk` (from `risk_gate.py`) still
escalates build/review and still holds the adversarial slot's Opus floor,
regardless of what the prediction says — 28.3-001 replaced the *points* input,
not the risk input.

**Fallback (safe rollout).** When the predictor is disabled (`--predict` off,
the default), has no reconciled history, or the prediction is low-confidence,
escalation falls back to today's Epic-14 behaviour — `fallback_points ≥
points_threshold` (or the CLI default when routing is off) — and the fallback is
logged (the run-start predictor-posture note, the per-story "no reconciled
story history" note, and the `[low-confidence — model escalation falls back to
points-keyed]` suffix on the prediction event). `story.points` is **never read
as an escalation input on the prediction path**: with a confident forecast
present, points can neither escalate nor de-escalate a stage (enforced by
`test_prediction_routing.py`'s source-level check on `_select_stage_model`).
The `points_threshold` field and its override key survive for exactly this
fallback. The 28.4-001 routing snapshot freezes both new thresholds, so a
resume escalates identically to its original run even if the override file
changes in between.

**Validation before broad trust.** Compare prediction-keyed escalation against
the points-keyed baseline with the Epic-18 eval harness (`sdlc eval` + `sdlc
eval-compare`) — run the same ticket set under a profile with the prediction
thresholds engaged vs one with the predictor off, and check the quality gate
pass-rate holds before relying on the new bars beyond this repo.

**Where the `--model` is applied.** Every dispatch this controller makes routes:
the four pipeline stages via `_dispatch_stage`, plus the two recovery agents —
the envelope-only re-ask (`_reask_envelope`, on the map's `reask` tier) and the
bugfix agent (`_run_bugfix`, on the `bugfix` tier; per-attempt escalation on
retry is layered on by Story 14.2-003 — see below). Each calls
`_select_stage_model(stage, story, opts)` and threads
the result into `dispatch_agent(model=…)`, which appends `--model <model>` to the
**default** command only. `_ROUTABLE_STAGES` — the stages a `--model-<stage>`
override is accepted for — is exactly this routed set (`build`, `coverage`,
`review`, `merge`, `bugfix`, `reask`); `discovery` and `adversarial` are
dispatched outside this pipeline, so an override for them is a hard error rather
than a silent no-op (the profile map still defines their tiers for `select_model`
and the adversarial Opus floor). Precedence, highest first:

1. an explicit per-stage `--model-<stage>=<model>` flag (the escape hatch);
2. a `SDLC_AGENT_CMD` override — the custom command owns its own model, so the
   routed model never decorates it (`resolve_agent_cmd` returns it untouched);
3. the routing profile's `select_model` — which, since Story 28.4-001, is
   reached on an unset `--model-routing` too (it resolves to Balanced);
4. routing explicitly off (`--model-routing=off`) → **no `--model`**, so the CLI
   default model stands for every stage.

The high-risk signal (`_story_high_risk`) matches the story branch's changed
files against the Epic-08 risk-gate patterns, best-effort (any git/import error
→ `False`). It is consulted **only for `review`** (`_RISK_AWARE_STAGES`), where
the branch is already pushed so the same diff — and the same verdict — is seen on
the original run and on a resume. `build` deliberately ignores it and escalates
on **resume-stable signals** alone — the committed prediction, with points as
the Epic-14 fallback (Story 28.3-001): build's branch does not exist when its
model is chosen on a fresh run, so a live-git lookup would return `False` on
first build but `True` on a resume (branch now present), silently changing the
routed model across the resume. Routing build off signals frozen before the
first dispatch keeps it deterministic. The resolved config is memoized on `opts` so the override file is
read at most once per run. The profile and per-stage overrides are persisted in
the run's config event and rehydrated by `run_resume`, so a resumed run routes
identically. The `<<<RESULT_JSON>>>`
contract and schema validation are untouched — routing changes only *which model*
runs a stage, never how its output is parsed.

### Tier → model-id map (Story 34.1-001)

Profiles speak in tiers; the tier is resolved to an exact model id only where it
leaves the routing layer, so the `claude --model` argv and the ledger's
`stage_attempts.model` name the model a stage actually ran on. The single source
of truth is `TIER_MODEL_IDS` in `sdlc/model_routing.py` (vintage 2026-10-17):

| Tier | Model id |
|------|----------|
| `haiku` | `claude-haiku-5-5` |
| `sonnet` | `claude-sonnet-5-5` |
| `opus` | `claude-opus-5-5` |

Existing `.sdlc-model-routing.yaml` files that say `opus` keep working (the alias
maps through the same table; the routing banner prints `build=opus →
claude-opus-5-5`, or `build=claude-opus-5-5@high` where an effort applies), and a pinned full id (`build: claude-opus-4-8`) passes through
untouched. Escalation still climbs the ladder by tier and dispatches the mapped
id. The built-in rate-limit probe (`harnesses.yaml` / `CLAUDE_RATE_LIMIT_PROBE`)
reads the same table.

### Per-stage effort (Story 34.4-001)

The Balanced profile also carries a per-stage `--effort` level so Opus 5.5's
`medium` default never silently under-thinks review and mechanical stages do not
over-spend: `discovery: low, docs: low, coverage: medium, build: high, review:
xhigh, merge: medium, bugfix: high`. A stage absent from the map (and every stage
on Quality-first / Quota-max) passes no flag. Override per repo, additively, in
`.sdlc-model-routing.yaml`:

```yaml
model_routing:
  effort: {review: max}   # low | medium | high | xhigh | max
```

The level is frozen in the run's routing snapshot, printed in the banner
(`review=claude-opus-5-5@max`) and recorded on the `stages.effort` ledger column
(NULL = no flag passed). It is **omitted — never a CLI error —** with a `debug`
event giving the reason when the routed model takes no `effort` (Haiku 4.5 — what the `haiku` tier
resolves to when the probe degrades it; Haiku 5.5 takes all five levels), the
model is not a known tier, or the stage's harness does not declare
`effort_aware: true` (codex and every other registry harness, and an
`SDLC_AGENT_CMD` override, which owns its own command). On a cheap-first retry the
level climbs one step per escalation step (`escalate_effort`) and the escalation
event names both the model and the effort.

#### Effort ceiling (Story 34.5-003)

The climb stops at a per-stage ceiling, so a stage that keeps failing retries on a
stronger *model* (Haiku → Sonnet → Opus, unchanged) instead of climbing to Opus at
`max` effort. Balanced defaults: `xhigh` for review and bugfix, `high` for build,
`medium` for discovery, docs, coverage and merge. Override per repo in
`.sdlc-model-routing.yaml`:

```yaml
model_routing:
  effort_ceiling: {review: max}   # any stage → low | medium | high | xhigh | max
```

An unknown level, or a ceiling below the stage's base effort, is rejected when
routing loads. Raising a stage's base `effort:` above its *default* ceiling lifts
that default to match. When a ceiling holds a retry back the dispatch logs
`effort held at xhigh for review (would have been max; ceiling from default)`
(`default` or `.sdlc-model-routing.yaml`). The run-start banner and the
`sdlc status --markdown` handoff print each stage's `base→ceiling`
(`review xhigh→xhigh`, `build high→high`). A run whose frozen snapshot predates
the ceilings replays uncapped, and a profile with no effort map has none.

### Live entitlement probe and previous-generation fallback (Story 34.1-002)

At run start (skipped by `--skip-preflight` or a `$SDLC_AGENT_CMD` override) the
controller runs `claude -p ok --model <id>` for each id in `TIER_MODEL_IDS`
(`sdlc/model_probe.py`). A non-zero exit with model-not-found / entitlement
wording substitutes the previous generation from `TIER_FALLBACK_IDS`
(`claude-opus-5-5 → claude-opus-5`, `claude-sonnet-5-5 → claude-sonnet-5`,
`claude-haiku-5-5 → claude-haiku-4-5`): a `warn` `harness` event names the
substitution, the routing banner shows it (`opus → claude-opus-5 (claude-opus-5-5
unavailable on this host)`), and the run proceeds. A rate-limit error is never
read as an entitlement failure — the RATE_LIMITED path owns it — and a timeout or
missing CLI is inconclusive (the current id stays). When the probe succeeds,
dispatch adds `--fallback-model <previous id>` so a mid-run 404/overload degrades
in place. Results are cached per host for 24h in
`~/.local/state/sdlc/model-probe.json`, so parallel cohorts share one probe, and
`sdlc doctor` lists each tier's id and probe result from the same cache.

### Cheap-first dispatch with model escalation on retry (Story 14.2-003)

Routing makes the *common* path cheap; cheap-first makes the *stuck* path strong
without paying for it up front. A stage runs on its mapped (cheaper) tier on the
first pass — the passing path, which is the common one. Only when a stage **fails
into the bugfix loop** does it climb: each bugfix attempt escalates the model one
tier up the ladder (`TIER_LADDER = (haiku, sonnet, opus)`), capped at the
strongest tier, rather than retrying on the model that just failed. So Opus is
paid for exactly when a stage is actually stuck — not on every build.

`escalate_model(base, steps)` in `sdlc/model_routing.py` is the chooser: it bumps
`base` up the ladder by `steps`, and is a deliberate no-op when `steps <= 0` (the
cheap first pass), when `base is None` (routing off — no tier to climb), when
`base` is already at the top tier (escalating Opus does nothing), or when `base`
is a custom / pinned model id the ladder cannot reason about (returned verbatim,
never silently rewritten). `_select_stage_model(…, escalation_steps=N)` applies it
*after* the base map selection — and an explicit `--model-<stage>` pin is returned
*before* it, so an operator's pin is never escalated.

The escalation level is the **count of bugfix attempts already spent on this
stage**, threaded through `_run_story`'s loop: `0` on the first dispatch, `+1` per
retry. Both the retried stage (`_dispatch_stage(…, escalation_steps=bugfix_attempts)`)
and the bugfix agent itself (`_run_bugfix(…, escalation_steps=bugfix_attempts)`)
climb together. The existing `MAX_BUGFIX_ATTEMPTS` budget is unchanged, so a stage
already mapped to Opus simply re-runs on Opus (escalation no-op) without extra
attempts. The model chosen per attempt is recorded as a ledger event
(`info`, `controller`, tagged `Story 14.2-003`) for both the retry dispatch and
the bugfix agent, so the Epic-18 eval harness can measure cheap-first's
success rate. Worked example on **Balanced** (`build` = Sonnet): first build on
Sonnet fails → bugfix and the build retry both escalate to Opus. On **Quota-max**
(`build` = Haiku) two failures walk the full ladder Haiku → Sonnet → Opus.

The climb survives a resume. The escalation level is `start_escalation +
bugfix_attempts`, where `start_escalation` is the resumed stage's prior
FAILED-attempt count reconstructed from the ledger (`compute_resume_plan`). So a
stage that had already climbed to a stronger tier before an interruption resumes
on that tier rather than dropping back to its cheap base — mirroring the
resume-determinism guarantee routing established in 14.2-001. Only **FAILED**
attempts count: a crashed or rate-limited `IN_PROGRESS` attempt never escalated,
so it never inflates the level. This is a routing offset only — the bounded
`MAX_BUGFIX_ATTEMPTS` budget is untouched, keeping its existing per-resume reset
semantics.

## Thinking-token cap and early-compaction config (Story 14.2-002)

Extended thinking is a hidden per-request cost: every dispatched agent may spend
thinking tokens the result envelope never surfaces as a stage knob. On a long
overnight batch that cost compounds. `sdlc build --thinking-cap=<N>` bounds it.

**How the cap is applied.** The cap is an *environment* knob, not a CLI flag.
`dispatch.py` exports it as **`MAX_THINKING_TOKENS`** on a copy of the current
environment (`_dispatch_env`), handed to both the streamed `Popen` and the
captured `subprocess.run`. Because it rides the environment rather than the
agent's argv, the same cap applies to the built-in default command *and* any
`SDLC_AGENT_CMD` / explicit override — `claude -p` honours `MAX_THINKING_TOKENS`
regardless of the rest of the command. With no cap (`--thinking-cap` unset or
`0`) `_dispatch_env` returns `None`, the subprocess inherits the parent
environment unchanged, and the agent keeps its default thinking budget — the
no-cap path is byte-for-byte today's.

**One bind, every stage.** The cap is a per-run constant, so it is bound once
onto the real dispatch seam in `_resolve_dispatch` (a `functools.partial` over
`dispatch_agent`) rather than threaded through each `dispatch(...)` call site.
That single bind reaches every routed stage (build / coverage / review / merge /
bugfix / reask). An *injected* dispatcher (the orchestration tests' fake) is
returned untouched — it owns its own signature — so the cap is bound only on the
real `dispatcher is None` path.

**Recorded per run, re-applied on resume.** The cap is persisted in the run's
`config` event (`thinking_cap`) so the dashboard can show it and `sdlc resume`
re-applies the same bound (`_options_from_config` carries it; legacy runs without
the field default to no cap).

**Early compaction.** Auto-compaction is left at Claude Code's default (enabled,
`autoCompactEnabled`): the controller never sets `DISABLE_AUTO_COMPACT`, so a long
run keeps compacting context near the limit. There is no documented env var to
lower the compaction *threshold*, so "early compaction" here means **honouring —
not disabling — the built-in behaviour** while the thinking cap does the bounding
of hidden per-request cost.

## Rate-limit / quota awareness with automatic resume (Story 14.1-003)

On a Claude Max subscription the real overnight failure mode is not dollars (they
are flat) but **finite quota**: a 5-hour rolling window and a weekly cap. Without
handling, a limit hit surfaced as a non-zero `claude -p` exit → `AgentDispatchError`
→ the bugfix loop re-dispatched (also throttled) → the story parked
`NEEDS_ATTENTION`/`FAILED` and the night's run died. Story 14.1-003 replaces that
with detect → pause → auto-wait-or-park → resume.

**Detection.** `sdlc/rate_limit.py` (`detect_rate_limit`) scans the agent's
stderr / error-envelope text for a throttle signal — a `429`, a `rate limit` /
`rate_limit_error` / `usage limit reached`, or an explicit `Retry-After` / reset
epoch. `dispatch.py` raises a distinct **`RateLimitError`** (a subclass of
`AgentDispatchError`, so any older `except AgentDispatchError` still degrades
gracefully) carrying a `RateLimitSignal`. When **no** signal is present the
exit is the ordinary `AgentDispatchError` and behaviour is exactly today's (AC7).

**A throttle is never a stage failure.** `_dispatch_stage` (and the reask /
bugfix / commit-lint dispatch sites) re-raise `RateLimitError` *before* the
generic `AgentDispatchError` handling, so a 429 never records a `FAILED` attempt
nor burns a bugfix attempt. `_run_story` (given an `rl_ctx`) absorbs it: the
interrupted attempt's `IN_PROGRESS` row is left as a crashed attempt and the
*same* stage is retried as a fresh attempt — preserving the PR/bugfix state and
any committed work (R10).

**Auto-wait vs durable park.** The reset time is computed by `seconds_until_reset`
(explicit `retry-after` → absolute reset epoch → else a full `--window`, the
documented approximate heuristic). If it is within the configurable
**`--rate-limit-max-wait`** cap (default ≈ one window, ~5h), the controller
**waits in-process** (`_rate_limit_wait`, flagging the run `RATE_LIMITED` with a
periodic countdown event) and **auto-resumes the same run** — no manual
`sdlc resume`. The per-agent dispatch timeout is unaffected: it bounds the agent
subprocess, not this controller-side wait. If the reset is **beyond** the cap
(e.g. a weekly cap days away), the controller does not hold the process: it
durably parks the run **`RATE_LIMITED`** and exits.

**`RATE_LIMITED` is a distinct, resumable state** — deliberately *not*
`NEEDS_ATTENTION` (the run waits for *time*, not human attention) and *not*
terminal. `Ledger.latest_resumable_run` matches it alongside `IN_PROGRESS`, so
`sdlc resume` (or a scheduled wake) continues it once the window reopens; an
interrupted (machine sleep/crash) paused run resumes the same way from the
committed ledger state. It renders with its own badge in `sdlc status` /
the dashboard (Epic-11 11.2-009).

**Resume honours the parked reset time.** The park persists the approximate
reset epoch into the run config (`rate_limit_reset_at`), and `_honor_parked_reset`
gates the resume on it *before* dispatching anything: a resume that arrives
**before** the window reopens waits in-process (when the remaining time is within
the cap) or durably re-parks (beyond it), so an early resume can never dispatch
into a still-closed window and blow the quota. Once the reset has passed, the
window is treated as freshly reopened — the `WindowQuota` baseline is seeded with
the run's *current* accrual (not 0), so the resumed run makes forward progress
rather than re-parking forever on pre-park spend.

**A stored epoch is re-probed, never trusted blind (issue #564).** Wall-clock
arithmetic alone once froze runs for days: a network outage was classified as a
rate limit, the park recorded the *weekly* reset boundary, and every later resume
re-parked in about a second without touching the API. Two guards close that.
First, classification — `rate_limit.is_connection_failure` recognises transport
failures (DNS, connect timeout, refused/reset connection, unreachable network)
and `detect_rate_limit` returns `None` for any text carrying one, so a request
that never reached the API can no longer seed a park; a genuine limit still
detects on its own wording or on the parser's structured 429 envelope fields
(issue #109's lesson, applied in reverse). Second, the gate — before honouring a
persisted epoch, `_honor_parked_reset` runs one cheap live request through the
harness's `rate_limit_probe` (`capability.probe_rate_limit`; the built-in Claude
slot declares `claude -p ok --model claude-haiku-5-5`). Only an `AVAILABLE` verdict — zero
exit *and* no rate-limit wording in the output — clears `rate_limit_reset_at` via
a corrected config event and lets the run proceed. `UNAVAILABLE` (still closed)
and `UNKNOWN` (no probe declared, or the probe itself errored) both keep the
epoch: the gate protects a possibly still-closed quota window, so it never fails
open. The probe is injectable (`run_resume(rate_limit_probe=…)`) and only a real
run (`dispatcher is None`) probes by default, so the test suite never shells out
to a CLI. `sdlc resume`'s re-park line states which of the three verdicts applied.

**Configured window budget (proactive).** When no live rate-limit header is
available, a configured per-window token budget gates dispatch instead:
`--window-budget=<N|$>` (tokens, or a `$` convenience converted via the same
notional rate as 14.1-001) tracked over a `--window=<s>` rolling window via the
11.1-003 accrual, pausing at `--rate-limit-threshold` (default `1.0`; `<1` pauses
*near* the limit). `WindowQuota` measures usage from a baseline captured at the
window's open; `_run_story_rate_limited` checks it *before* dispatching each story
and waits/parks identically.

All four knobs are persisted in the run's config event, so `run_resume`
re-enforces the same cap and window budget (carried via `_options_from_config`);
the wait/park is shared between `run_build` and `run_resume` (`_make_rate_limit_context`,
`_run_story_rate_limited`, `apply_rate_limit_park`) so a resume reacts identically
to a fresh build. The `clock` / `sleep_fn` are injectable so the in-process wait
is deterministic and instant under test.

## Documentation-currency lens (Story 18.3-001)

The four stages never used to tell an agent to touch user-facing docs, so docs
drifted from behaviour across unattended batches and FX hand-ran `/sync-progress`
after every run. `doc_currency.py` closes that gap at two surgical touch-points —
no new stage:

1. **Build prompt + story-template DoD.** When the lens is enabled (the default),
   `render_build_prompt` appends an instruction to update the affected user-facing
   docs (`README.md`, `docs/`, usage/help text) **in the same commit** as the code
   change — scoped to what the diff actually touches, never the CHANGELOG (the
   Epic-05 release workflow owns that). The matching DoD line ships in the
   `create-epic` / `generate-epics` story templates.
2. **Review dimension.** `render_review_prompt` appends a documentation-currency
   dimension, and `doc_currency.analyze_diff` / `analyze_paths` are the
   deterministic core: they parse a `git diff`, classify each touched path against
   a conservative behaviour heuristic — a CLI verb/flag (`controller/src/sdlc/cli.py`),
   a skill (`skills/**`), a hook (`hooks/**`), or an installer step
   (`setup.sh` / `bootstrap*.sh` / `lib/*.sh`) — and emit one finding per category
   (which doc looks stale + a one-line why) **only** when a behaviour-changing diff
   ships with no doc update. Any doc touch in the same diff suppresses all findings
   (the low-false-positive choice), test/fixture files never count as behaviour,
   and a CHANGELOG bump neither satisfies currency nor is ever flagged.

**Policy.** `SDLC_DOC_CURRENCY_POLICY` selects `advisory` (default — record on the
PR, never blocks shipping) or `route_to_bugfix` (hand the gap to the bounded
bugfix loop). `DocCurrencyResult.route_to_bugfix` is true only when the policy
routes *and* there is a finding to route.

**Disable switch.** `SDLC_DOC_CURRENCY` set to `0`/`false`/`no`/`off` reverts to
today's behaviour — the build prompt and review prompt drop their docs language,
and the lens returns no findings. Default is on.

## Backward compatibility

Users still type `/build-stories` in Claude Code. The skill shells out to
`sdlc build $ARGUMENTS` (falling back to `uv run sdlc` from the `controller/`
checkout when the tool is not installed). The migration is invisible to end
users; the worker agent prompts in the skill directory are unchanged.

## Known divergences from the legacy skill

The port preserves the skill's argument surface and end state, but a few of the
skill's behaviours are intentionally not (yet) reproduced. They are listed here
so the fidelity claim is honest:

- **Sequential execution only.** The controller walks cohorts and stories in a
  single thread regardless of `--sequential`. The skill's parallel
  batch-per-stage worktree scheduling (up to five concurrent agents, sequential
  merge stage) is deferred. The flag is accepted for compatibility; it is a
  no-op until parallel dispatch lands.
- **`--auto` is inert.** The controller is always non-interactive (it never
  prompts), so it already behaves as the skill did under `--auto` for the
  no-prompt aspect. It does **not** reclassify a FAILED story's dependents as
  SKIPPED — they are marked BLOCKED. The flag is accepted for compatibility.
- **Per-stage observability is ledger-based.** Stage transitions are written to
  the ledger `events` table and surfaced via the markdown render hook. Run
  lifecycle milestones are mirrored to Telegram via `notify.py`.
- **`current_stage` is not written.** The column exists in the schema for the
  resume story (4.3-001); the build state machine does not populate it yet.
