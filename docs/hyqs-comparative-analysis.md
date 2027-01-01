<!-- ABOUTME: Comparative analysis of Hyqs (clementmilville/hyqs) against this repo's sdlc controller. -->
<!-- ABOUTME: Lists the mechanisms worth adopting, ranked, with the epic/issue each one maps to. -->

# Hyqs vs `claude-code-config` — comparative analysis

**Date:** 2026-12-29 (first written 2026-09-23 against v2.71.1) · **Subject:** [hyqs.milville.com](https://hyqs.milville.com/how-it-works/) and [github.com/clementmilville/hyqs](https://github.com/clementmilville/hyqs) · **Against:** this repo at v2.140.0 (`sdlc` controller, `autonomous-sdlc` plugin)
**Method (September):** read every `how-it-works` page, the Hyqs README and repo tree, and four source modules (`gate_guard.py`, `personas.py`, `conflict_autoresolve.py`, `limits.py`); cross-checked each mechanism against `controller/src/sdlc/`, `docs/controller-architecture.md`, `REVIEW.md` and the open issue list.
**Method (December refresh):** re-read the `how-it-works` index and ten of its twelve chapters (intake, pipeline, deploy, testing, security, workers, regulated, evidence, economics, reference); the console and get-started chapters and the Hyqs source were not re-read. Some tables on the reference page (settings, the 38 MCP tools, the role matrix) did not extract. Adoption status on our side was checked by searching `controller/src/sdlc/` for each mechanism and reading the matching code, not by reading every module. Hyqs figures are self-reported from its own ledger and were not reproduced.

---

## 1. Verdict in thirty seconds

Hyqs and this repo solve the same problem — an unattended plan → build → gate → merge loop driven by Claude. In September the big difference was scale target: Hyqs a hosted multi-project service, this repo a per-repo controller on one machine. That gap has narrowed from our side: Epic-32 (development queue) and Epic-35 (fleet execution, 44/45) give us leased workers across hosts, using Hyqs's 90 s / 30 s lease figures, without Postgres. Hyqs still reports one host in production.

Two things are true three months on:

- **Most of the September recommendations are still unbuilt.** Of twelve items, one is done in a different form, two are partial and nine are open (table below). The reasoning behind each still holds; section 3 is unchanged apart from this status.
- **Hyqs has moved past the merge.** Its additions since September are almost all post-merge: a continuous tester on main, a vulnerability watch, a runtime reliability agent, a merge re-validation step and a regulatory control map (section 8). Our contract still ends at a merged change request.

| Item | Status at v2.140.0 |
|---|---|
| A1 Gate guard | **Open.** No snapshot-and-restore around read-only stages. #614 (sandbox containment) is closed, but the sandbox is opt-in and wraps only the writer roles. |
| A2 Deny write tools for read-only roles, cap turns | **Partial.** `SUMMARY_DENY_RULES` removes `Edit`/`Write`/`NotebookEdit` from the summary role (#852). Review and investigation still have them. No `--max-turns`. |
| A3 Deterministic lint stage before review | **Open.** |
| A4 Structured review findings, closed reason list, path checklists | **Open.** `review-agent-response.schema.json` still requires only `pr_number`, `approval_status`, `change_count`, `final_status`. |
| A5 Per-class retry budgets | **Partial.** Queue jobs carry a `JobBudget` of fix rounds and wall clock per priority class (#763, 32.3-001). In-run `MAX_BUGFIX_ATTEMPTS` is 2, or 3 for a spread of findings (#527). No per-failure-class isolation, no story token ceiling, no alternating-verdict escalation. |
| A6 Pure-append conflict resolution without a model | **Open.** |
| A7 Decision record per merged story | **Open.** Epic-16 is still planned. |
| B1 Footprint cap on the built diff | **Open.** |
| B2 Wedge and stale-job alerts | **Not found.** The scheduler notifies on terminal jobs and pauses; no "all slots busy, nothing advanced" alert was found. Not confirmed absent. |
| B3 Unknown model pricing | **Done differently.** An unpriced model is costed at the Opus rate and flagged by `sdlc doctor`, which overstates where Hyqs's zero understates. |
| B4 Ledger status triggers | **Open.** |
| B5 Enqueue idempotency | **Open** under #578. |

**Recommendation:** finish A2 (minutes of work), then A4 and A6, then add the two post-merge items from section 8 that cost little: a capped fix job when main is red twice on one commit, and a scheduled dependency scan on main. Fix #992 before building anything new at the merge boundary.

---

## 2. Side-by-side

| Dimension | Hyqs | This repo | Edge |
|---|---|---|---|
| Runtime | Python 3.11, Starlette + React console, **Postgres** job store, systemd `--user` units, Docker | Python 3.11, Typer CLI, **SQLite** per-repo ledger + host registry + host queue (WAL), dashboard over SSE | Even — different scale targets |
| Agent runtime | Claude **Agent SDK** in-process; Codex as a prompt-prefixed second provider | `claude -p` subprocess by default; **config-driven harness registry** (claude, codex, qwen, opencode) | **Ours** |
| Forge | GitHub only | GitHub and GitLab (PR/MR, CI gate, issue mirror) | **Ours** |
| Stages | PLAN → BUILD → **LINT → TEST** → REVIEW → SECURITY → (DESIGN) → MERGE → DEPLOY | preflight → discovery → BUILD → COVERAGE → REVIEW → MERGE; security and lint live in CI at the merge gate | Hyqs (deterministic gates before the AI review) |
| Gate scope | "Judged on the files it changed, never on pre-existing debt" — per gate | Coverage pre-check measures changed-file coverage; review packet carries changed files + diff; CI runs repo-wide | Hyqs |
| Read-only roles | `Write`/`Edit`/`NotebookEdit` **removed at the SDK**; worktree snapshotted before and after each review, a mutation is discarded, the gate re-runs once, then the job fails | `DESTRUCTIVE_DENY_FLOOR` for investigation/review/summary (#685); summary also loses `Edit`/`Write`/`NotebookEdit` (#852); review and investigation can still `Edit` | **Hyqs** |
| Coder containment | Worktree-confined writes, isolation guard fails the job on out-of-tree mutation, 120-turn cap; **no sandbox** — the coder sees the worker environment, so Hyqs advises a dedicated server | Per-story worktree; escape detected (#612); container sandbox for writer roles, opt-in via `--sandbox` (#614 closed); no turn cap | **Ours** when the sandbox is on; Hyqs for the turn cap |
| Explorer / chat | bubblewrap sandbox, no Bash, no network | n/a | n/a |
| Review | Persona checklist selected by path class (db, frontend, authz, infra); schema-bound verdict with a **closed list of blocking reasons**; weakening a test is itself blocking | One generic prompt + docs-currency dimension; schema requires only `approval_status`/`change_count`/`final_status`, findings unstructured | Hyqs |
| Retry budgets | Isolated per class: 5 fix rounds, 5 rebase attempts (30 s → 10 min backoff), 2 stage timeouts, 1 plan re-ask, 3 DB retries, 5 supervisor requeues per failure class; alternating review/security verdicts escalate to a human | `MAX_BUGFIX_ATTEMPTS=2` (3 for spread findings); queue `JobBudget` of 3/5/5/8 fix rounds and 2–8 h wall clock by priority class; envelope re-ask ×1, commit-lint re-ask ×2, per-run token budget | Hyqs (isolation per class) |
| Merge conflicts | Pure two-sided append resolved **without a model**; else conflict-fix agent on the rebase budget | Merge agent rebases and resolves via the model every time | Hyqs |
| Plan sizing | >5 stories or >8 files ⇒ split into chained child jobs or parked | Story points from `/generate-epics`; predictor estimates tokens/rework; no footprint cap | Hyqs (cheap check) |
| Scheduling | Postgres leases (90 s / 30 s renew), symmetric workers, supervisor elected by advisory lock, 120 s scan, 17 failure classes with remediation, dead-letter after 5 requeues; one host in production | Queue service with leases at the same figures, slots, per-repo exclusivity, file-overlap serialisation, approval park, shared rate-limit pause; fleet workers on several hosts (Epic-35, 44/45) | Even; Hyqs for failure classification |
| Rate limits | Typed `ProviderUnavailable`, job back to PENDING, provider idled until reset (max 6 h) | `RateLimitSignal`, story parked `RATE_LIMITED`, one shared host pause, auto-resume | Even |
| Cost | Usage ledger per model call incl. cache tokens; publishes its own gaps: 93.8% of historical rows lack model metadata, two ledgers disagree by about 6%, 405 jobs have no usage row | Stage usage from `stream-json`, `usage-reconcile` agreement rate, predictor, `sdlc eval` A/B, explicit current-generation model ids and prices (Epic-34 complete) | **Ours** |
| Human gate | States it has no named human approval before merge; only production promotion needs a person | `risk:high` label + GitHub check, `AWAITING_APPROVAL` state, deterministic gate-block recognition, approval park with auto-resume | **Ours** |
| Recovery | Supervisor reconciles "merged but stuck" | `reconcile_run` verifies landing on `origin/main` by four signals; `rollback`, `repair`, `doctor` | **Ours** |
| Evidence | 9 record types; DB triggers on 13 tables stamp actor + `backend_pid`/`client_addr`; **one decision record per merged job in git**; 8 roles × 26 permissions | Ledger `events` with `source`, per-stage transcripts, dashboard; no decision records | Hyqs |
| Deploy | Probe-first cutover, build once / promote by digest, signed images, declared-not-read secrets, fix-forward (no rollback) | Out of scope: the pipeline stops at merge | n/a |
| Intake | Console, wave, MCP (38 tools, idempotency keys), interview with a nine-field deterministic gate, architect ≤10 jobs; "the queue takes no advice from the model" | `/project-init` → `/brainstorm` → `/generate-epics`; issue mirror; `/fix-issue all`; auto-fix trigger planned (#578) | Even |
| Tests / hygiene | Not visible (8 squash commits in September, `tests/` present) | 6,250 test functions under `controller/tests` (4,138 in September); CI incl. gitleaks and supply-chain scan | **Ours** |
| Post-merge testing | Continuous tester re-runs main every 120 s, confirms a failure with a second run, files capped fix jobs | None; the auto-fix trigger is planned (#578) | **Hyqs** |
| Vulnerability watch | Hourly match of a component inventory against OSV, CISA known-exploited and EPSS; CycloneDX export | `osv-scanner` gate on a change; no scheduled scan in `.github/workflows` | **Hyqs** |

---

## 3. Recommended amendments, ranked

Effort: XS < 0.5 d · S 0.5–1.5 d · M 2–4 d. Every item is a controller change; none touches the plugin surface.

### A1 · Gate guard: snapshot-and-restore around every read-only stage — **S**

**Hyqs.** `run_guarded_gate()` records `git status --porcelain -z` before a review/security gate, compares after, tolerates only lockfile regeneration, restores and re-runs once on any other mutation, then fails the job with `GateIsolationError`.
**Us.** Issue #685 showed a review agent `rm -f`-ing an untracked file. The fix was a deny floor on `rm`/`git reset`/… — a string-matched list that a compound command or an `Edit` call walks past. #614 (sandbox containment) is the heavyweight answer and is still open.
**Amend.** Wrap `_dispatch_stage` for `READ_ONLY_ROLES` (review, investigation, summary, adversarial, over-engineering lens) in a worktree fingerprint check — the `#607` `_checkout_fingerprint` helper already exists in `build.py`. On drift: `git checkout -- . && git clean -fd` inside the *story worktree only*, log an `error` event, re-dispatch once, then park `NEEDS_ATTENTION`. Deterministic, no model, no container. Complements #614 rather than replacing it.
**Maps to:** Epic-13 (agent runtime security), closes the residual of #685.

### A2 · Remove write tools from read-only roles at the CLI, and cap turns — **XS**

**Hyqs.** Planner and reviewer roles have `Write`/`Edit`/`NotebookEdit` removed at the SDK; "tool policies are decided by the SDK, not by the prompt". Coder capped at 120 turns.
**Us.** `resolve_deny_rules(role)` already appends a per-role floor. It blocks destructive shell but leaves `Edit`, `Write`, `MultiEdit`, `NotebookEdit` available to a reviewer.
**Amend.** Extend `DESTRUCTIVE_DENY_FLOOR` for `READ_ONLY_ROLES` with `Edit`, `Write`, `MultiEdit`, `NotebookEdit`. Add `--max-turns` per role (from `harnesses.yaml`, e.g. build 120, review 40, merge 30) as the outer cost breaker that REVIEW.md's "8h13m over four review rounds" finding asked for. Both are argv decorations in `resolve_agent_cmd`; the codex/qwen/opencode adapters already refuse host-auth roles without a deny baseline (#654), so the policy stays honest across harnesses.
**Maps to:** Epic-13, Epic-14 (cost governance).

### A3 · Deterministic LINT + TEST stage on changed files, before the review dispatch — **M**

**Hyqs.** Lint (lockfile drift, `ruff`/`prettier`/`eslint` on changed files, 5-min cap) and Test (suite + import smoke + migration-head check, 15-min cap) are pure subprocesses run *before* any reviewer token is spent; a job with no detectable test suite is refused. Review consumes 13% of Hyqs tokens because it only ever sees green diffs.
**Us.** `coverage_precheck.py` already runs the project's test + coverage command deterministically and skips the coverage agent when there is no gap. There is no lint equivalent, so a formatting or lockfile slip reaches the reviewer (a model call) or CI (after the PR is open).
**Amend.** Generalise the pre-check into a `gates.py` stage runner: detect `ruff`/`eslint`/`prettier` from the repo and run them on `git diff --name-only origin/main...HEAD`; run `uv lock --check` / `npm ci --dry-run` when a lockfile is tracked; a red result routes to the bugfix agent with the tool's output as the finding — the existing `CODE_BUG`/`TEST_BUG` path — instead of to review. Record it as a `lint` stage row so the dashboard shows it. Keep it changed-files-only so pre-existing debt never blocks a story (Hyqs's convergence argument).
**Maps to:** Epic-27 (token optimisation); closes the "security gate runs only in CI" gap in `docs/security-gates.md` for lint.

### A4 · Structured review findings with a closed blocking-reason list and path-classified checklists — **M**

**Hyqs.** `personas.py` appends a db / frontend / authz / infra checklist to the review prompt based on the diff's paths, assembled in fixed order. The verdict schema has a closed list of blocking reasons; "weakening an existing test is itself a blocking finding"; edits to the project constitution get heightened scrutiny.
**Us.** `render_review_prompt` is one generic prompt plus the docs-currency dimension. `review-agent-response.schema.json` requires no findings at all, so a `CHANGES_NEEDED` verdict carries no machine-readable *why*, and the bugfix agent's `finding_dispositions` has nothing typed to dispose of.
**Amend.** (1) Add `findings[]` to the review schema: `{path, line?, reason ∈ enum, severity ∈ {block, warn}, summary}` with a closed `reason` enum (`test-weakened`, `security`, `correctness`, `missing-test`, `contract-drift`, `docs-stale`, `over-engineering`, …); require ≥1 `block` finding when `approval_status == CHANGES_NEEDED`. (2) Add a `review_personas.yaml` keyed by path globs, assembled deterministically by the same matcher `change_class.py` and `high-risk-patterns.yaml` use, and inject the matching checklists into the prompt. (3) Make "a diff that deletes or loosens an assertion" a checklist item that must be reported as `test-weakened`. This gives the bugfix loop typed input and makes the review verdict auditable.
**Maps to:** Epic-18 (agent output quality), Epic-26 (process discipline).

### A5 · Per-class retry budgets, story-level spend ceiling, alternating-verdict escalation — **M**

**Hyqs.** Budgets are isolated per failure class so one class cannot exhaust another; rebase retries back off 30 s → 10 min; "alternating review/security verdicts escalate to a human ruling"; 17 failure classes each map to a fixed remediation.
**Us.** One `MAX_BUGFIX_ATTEMPTS=2` covers build, coverage, review and merge failures alike; the envelope and commit-lint re-asks are separately bounded (good). REVIEW.md documented a story that ran review ×2 / merge ×2 / bugfix ×2 and another that burned eight hours across four review rounds; there is no cumulative per-story ceiling.
**Amend.** Introduce a `Budgets` dataclass on `BuildOptions`: `fix_rounds` (per story, default 3), `rebase_attempts` (default 3, exponential backoff), `stage_timeouts` (default 2), plus `story_token_ceiling` (default derived from the predictor's estimate × 3, floor 2 M). Track each in the ledger `stages` rows (columns exist for attempts). Add the escalation rule: two consecutive review re-entries whose `findings[].reason` sets are disjoint ⇒ park `NEEDS_ATTENTION` with both verdicts in the event — the model is oscillating, not converging. Expose all of it in `sdlc status`.
**Maps to:** Epic-12 (robustness), Epic-14 (cost governance); the story-ceiling item is the open REVIEW.md "cumulative spend" gap.

### A6 · Deterministic pure-append conflict resolution before the merge agent — **S**

**Hyqs.** `conflict_autoresolve.py`: a conflict hunk where both sides are non-empty, of different lengths, with no `|||||||` ancestor block, is resolved as ours-then-theirs with zero model involvement; anything else goes to the conflict-fix agent. Every file must qualify or nothing is written.
**Us.** Every rebase conflict is handed to the merge agent. In this repo the dominant conflict shape is exactly pure append: parallel stories all touch `CHANGELOG.md`, `STORIES.md` and the epic file's status lines. Each one costs a merge-agent round and, on failure, a bugfix round.
**Amend.** Port the ~150-line pure function into `sdlc/conflict_autoresolve.py` with its rejection rules verbatim, call it from the merge stage after `git rebase origin/main` fails and before dispatching the merge agent; on full success continue the rebase, on any rejection fall through unchanged. Add the CHANGELOG / stories fixtures as tests.
**Maps to:** Epic-17/24 (parallel execution) — the mechanism that makes parallel cohorts cheap.

### A7 · Decision record per merged story, committed to git — **S**

**Hyqs.** One markdown file per merged job under `.hyqs/decisions/`; the architect grounds new plans in "the last fifteen decision records". It is the only evidence record that lives in the repo rather than the database.
**Us.** Rationale lives in PR bodies, ledger events and transcripts — none of which a future build agent reads. Epic-16 (continuous learning, stories 16.1-001/002 still open) wants exactly this substrate.
**Amend.** Have the merge stage (controller-side, deterministic) write `docs/decisions/<story-id>.md` from the ledger: story, PR/MR, root causes from any bugfix rows, review findings, files touched, tokens/cost. Commit it with the merge. Inject the last N records into the build and review prompts the way `Story.section` is injected today (bounded by the same 8 k-char rule).
**Maps to:** Epic-16.

### Smaller items worth a story each

| # | Mechanism | Effort | Note |
|---|---|---|---|
| B1 | **Footprint cap after build** — park a story whose diff exceeds N files / N LOC (Hyqs: 8 files) as `NEEDS_ATTENTION` instead of sending an oversized diff to review | XS | Reuse `change_class.py`'s `git diff --name-only`; default N=15 files, override in `.sdlc-change-class.yaml` |
| B2 | **Wedge and stale-job alerts in `sdlc queue run`** — all slots busy and no stage advanced in 5 min ⇒ one Telegram alert per episode; job older than 24 h ⇒ alert | XS | Hyqs supervisor items 2 and 4; the queue loop already has the data |
| B3 | **Unknown model priced zero and flagged** in usage accounting; longest-prefix match for dated snapshots | XS | Check `cost_estimate.py` / `usage.py`; Hyqs's "never guessed" rule keeps the ledger honest |
| B4 | **SQLite triggers on `stories.status` / `runs.status`** appending to `events` with `source='trigger'` so a hand edit to the ledger is visible to `sdlc doctor` | S | Hyqs audits 13 tables; we need two |
| B5 | **Idempotency key on `sdlc queue add` / `--enqueue`** and a 10 s dedup window, ahead of the Epic-30 webhook daemon (#577/#578) | S | Hyqs's MCP `create_job` semantics; #578 already lists idempotency as a requirement — this is the primitive it needs |

---

## 4. Where this repo is ahead — keep, do not "harmonise"

- **Harness registry** (`harnesses.yaml`, parsers, capability flags, degradation matrix). Hyqs binds to the Claude Agent SDK and bolts Codex on as a prompt prefix "with the same guards applied post-hoc". Our design is the more portable one; the Hyqs lesson is only that the *policy* must not depend on the harness — which #654 already enforces.
- **Forge neutrality and the human gate.** GitHub + GitLab, `AWAITING_APPROVAL`, deterministic gate-block recognition, approval park with auto-resume. Hyqs has one "needs human" bucket, no labelled high-risk path detection, and says on its control-map page that nothing requires a named human approval before merge.
- **Envelope re-ask and commit-lint by construction.** Hyqs treats malformed output as "needs human"; we recover it for one cheap call.
- **Reconciliation against `origin/main`** by four independent landing signals. Hyqs's supervisor reconciles "merged but stuck" against its own DB.
- **Empirical routing and evaluation** — predictor, Balanced profile with escalation on predicted rework, `sdlc eval` A/B with regression baselines. Hyqs routes by a per-project roster you edit by hand.
- **Test discipline.** Nothing in Hyqs's public repo shows its coverage; ours is measured.

## 5. Not worth adopting

- **Postgres, supervisor election, RBAC.** These solve a multi-tenant hosted service. September's version of this line also ruled out symmetric workers; Epic-35 has since built leased workers across hosts on the existing queue service, which covers the need without a database server. Postgres and role-based access stay out.
- **DEPLOY stage** (probe-first cutover, digest promotion, image signing, fix-forward). Right design for a platform; this repo's contract ends at a merged PR. If a target project needs it, it is a project-level `podman-compose` skill, not a controller stage.
- **Explorer bubblewrap sandbox and the console job-chat.** No equivalent surface here; the dashboard is read-only by construction.
- **Hardware accounting via transient systemd scopes.** Linux-only; the primary hosts are macOS.
- **"The queue takes no advice from the model"** (a human clicks to file every job). Our posture is the opposite by design — `/fix-issue all`, the auto-fix trigger. Keep ours, but borrow the idempotency primitive (B5).

## 6. Caveats on the source

In September Hyqs's public repository was eight squash commits from one author with no stars, no issues and no visible CI beyond a secrets scan, and the pipeline package was `store.py` 372 KB, `supervisor.py` 130 KB, `runner.py` 71 KB — the same god-module shape REVIEW.md flagged in our `build.py`, at three times the size. The source was not re-read in December.

All production figures come from Hyqs's own ledger on one installation of six repositories and cannot be checked independently. The site's footers read "figures from our own installation, 6 September 2026" while the pages describe changes dated 23 and 26 December 2026. The economics chapter covers 30 June to 25 August 2026, so its $3.69 per delivered change predates the December test-selection change. The control map is, in Hyqs's words, its own reading: not audited and not certified.

The mechanisms recommended here were chosen because each is small, pure and independently testable, not because Hyqs as a whole is a better codebase.

## 7. Proposed issue list (ready for `/create-issue`)

1. `feat(dispatch): snapshot-and-restore gate guard around read-only stages` — A1, S
2. `feat(dispatch): deny Edit/Write tools and cap turns for read-only roles` — A2, XS
3. `feat(build): deterministic lint+lockfile stage on changed files before review` — A3, M
4. `feat(contracts): structured review findings with closed reason enum and path-classified checklists` — A4, M
5. `feat(build): per-class retry budgets, story token ceiling, alternating-verdict escalation` — A5, M
6. `feat(merge): resolve pure two-sided-append conflicts without a model` — A6, S
7. `feat(merge): write a decision record per merged story and feed it to build/review prompts` — A7, S
8. `feat(build): footprint cap on the built diff` — B1, XS
9. `feat(queue): wedge and stale-job alerts` — B2, XS
10. `fix(usage): price unknown models at zero and flag them` — B3, XS
11. `feat(ledger): status-change triggers into events` — B4, S
12. `feat(queue): idempotency key and dedup window on enqueue` — B5, S
13. `feat(queue): enqueue one capped fix job when main is red twice on one commit` — C1, S
14. `feat(build): do not blame a story for tests already red on main` — C2, S
15. `ci: scheduled osv-scanner run on main with known-exploited prioritisation` — C3, S

Items 1–12 are as proposed in September; the status of each is in section 1. Item 2 is reduced to the review and investigation roles plus the turn cap, and item 5 to the parts #763 did not cover.

## 8. December 2026 refresh — what Hyqs added, and what it means here

### What is new on the Hyqs side

| Mechanism | How it works | Relevance here |
|---|---|---|
| **Continuous tester on main** | Polls every 120 s on the leader host. Quick pass on changed files, then a full pass in a detached worktree. Each failing test is re-run once on the same commit; a pass on re-run is recorded `flaky` and never filed. Confirmed failures open one fix job per commit range, by rule. Caps: 2 fix jobs per test, then `escalated` and a person is told once; 3 fix jobs per project per day. | High — see C1 |
| **Known-red subtraction** | Tests the tester has already confirmed failing on main are removed from every job's failures and listed on its test event. | High — see C2 |
| **Merge validation** | After absorbing new base commits and before the squash-merge: lint and tests on the merged tree, same-hunk overlap detection, and a review and security re-run scoped to the merge delta. | Medium — our equivalent is the forge CI gate, which has an open defect (#992) |
| **Security watch** | Inventory from lockfiles, manifests, Dockerfiles, running images and host packages; each library tagged as imported by production code, by tests only, or not at all. Hourly match against OSV, the CISA known-exploited catalogue and EPSS, with a fixed decision table and no model. A person files the upgrade job. | Medium — see C3 |
| **Coverage-map test selection** (23 Dec) | A job runs only the tests that executed its changed lines, from a per-test coverage map built by the last full run on main. Introduced because import-following selected 205 of 290 test files and most runs hit a 30-minute cap. Pytest only. | Low — solves a suite-duration problem we have not measured as one |
| **Reliability agent** (26 Dec) | Three matching exceptions in five minutes open an incident. Observation-only at present; automatic mode can file a reproduce-and-fix job, capped at 3 per project per day, and checks for recurrence after a verified deploy. | None — we have no deploy or runtime surface |
| **Incident analyst** | The one model call in the supervisor. Picks a remedy from a closed menu, executed only above 0.70 confidence and only after a whitelist check. | Low — worth remembering if `sdlc repair` ever gets a model |
| **Learned invariants** | Scripts in `.hyqs/invariants/` run after tests on every job. | Low — a project's own CI covers this |
| **Control map** | Maps ten controls to DORA, ISO 27001:2022, NIS2 and the Cyber Resilience Act, opening with what Hyqs cannot do. Self-authored, unaudited. | No — see below |

### Recommended additions

**C1 · Capped fix job when main is red twice on one commit — S.** The first consumer of the auto-fix trigger (#578). The rule is Hyqs's, and it is all deterministic: a main pipeline that fails, is retried once on the same commit and fails again enqueues one `sdlc fix` job carrying the failing tests and the last green commit. No refile while that job is open; at most 2 jobs per test and 3 per repo per day, then a Telegram message and stop. A pass on retry is recorded as flaky and files nothing. Needs the idempotency key from B5.

**C2 · Do not blame a story for tests already red on main — S.** When a story's test run fails, compare the failing set with the last recorded result for `origin/main` and route only the difference to the bugfix agent. No such comparison was found in the controller, so a red main can cost an in-flight story a bugfix round on a failure it did not cause, and with fleet workers there are more stories in flight. Confirm against the build stage's test handling before writing the story.

**C3 · Scheduled dependency scan on main — S.** `osv-scanner` runs when a change is proposed, so an advisory published against a dependency nobody touches goes unseen until the next unrelated change trips over it. A scheduled CI job on main closes that. Borrow the Hyqs decision table for priority: known-exploited or EPSS of 10% or more alerts at once, the rest opens an issue.

**Merge boundary.** No new mechanism is recommended until #992 is fixed. It reports the GitLab merge gate reading a stale `pipeline` field and `cr_merge` reporting a merge when `glab` only armed auto-merge. Hyqs's merge validation guards exactly this boundary, and a re-test bolted onto a gate that can mis-report would inherit the defect.

**Priority shift among the September items.** A6 (pure-append conflict resolution) is worth more now than in September: fleet workers produce more parallel stories, and each one touches `CHANGELOG.md` and `STORIES.md`. A4 (typed findings) remains the prerequisite for alternating-verdict escalation in A5 and for decision records in A7.

### Not adopting from the December additions

- **Coverage-map selection.** It answers a 39-minute suite. Revisit only if a target repo's suite becomes the bottleneck.
- **Reliability agent and everything under deploy.** Out of scope for the same reason as in section 5.
- **The control map as a feature.** It is documentation, not mechanism. It would become worth writing only if the framework were used in a regulated setting; the five-colleague pilot that might have needed it (#305) was dropped on 2027-01-01. We would start from a stronger position on one line of it: Hyqs has no named human approval before merge, and we do.
