# Continuous learning — run post-mortem spike (Story 16.1-001)

**Date**: 2027-01-01 · **Verdict**: conditional GO for 16.1-002, after a rescope (below)

## What was built

`sdlc postmortem <run> [--db PATH] [--repo PATH] [--store DIR | --no-store] [--json]`
(`controller/src/sdlc/postmortem.py`) mines one **completed** run and prints
candidate learnings. Each candidate has a short description, the evidence it
came from, and a confidence score.

- **Inputs**: the ledger's `stages` (status, attempt, `failure_category`,
  log path), its `warn`/`error` `events`, its `stalls`, and `git log
  --no-merges origin/main..feature/<story>` for each story branch that still
  exists.
- **Heuristics** (a pattern needs at least 2 occurrences):
  - `recurring-failure`: failed stages grouped by stage and `failure_category`.
  - `recurring-error`: warn/error events grouped by message template, with
    numbers, quoted strings and SHAs collapsed.
  - `chronic-retry`: a stage that needed 3 or more attempts in a story.
  - `chronic-stall`: rate-limit stalls grouped by source.
  - `repeated-fix`: files that follow-up commits changed again after the build
    commit.
- **Score**: `confidence = frequency × consistency`, where
  `frequency = min(1, occurrences / 5)` and
  `consistency = stories affected / stories in run`. Both factors are stored
  with the product, so a score can be checked by hand.
- **Store**: `<store>/<repo>/<run>.json`. The store is `$SDLC_LEARNINGS_DIR`,
  else `$XDG_STATE_HOME/sdlc/learnings`, else `~/.sdlc/learnings`. It sits
  outside every working tree and is never committed. The report keeps every
  evidence row; the terminal shows the first five per candidate.
- **Safety**: the ledger is opened with SQLite `mode=ro` and never migrated,
  and git is only queried. A run that is not `DONE`, `FAILED`, `ABORTED` or
  `NEEDS_ATTENTION` is refused with exit 2; `AWAITING_APPROVAL` is refused
  because a resume still merges it. Nothing in `build`, `fix` or `resume` calls
  the verb, so it cannot block or change a build.

## What it found on real data

The spike ran over the `claude-code-config` ledger: 33 completed runs, 51
stories, 2 epic runs (epic-34 with 8 stories, epic-35 with 12) and 31
single-issue fix runs.

| Measure | Result |
|---|---|
| Runs with at least one candidate | 9 of 33 |
| Candidates in all | 62 (18 recurring-error, 17 chronic-retry, 17 repeated-fix, 10 recurring-failure) |
| Candidates with confidence ≥ 0.5 | 15 |
| Stories with branch history in git | 19 of 51 (the others' branches were deleted after the squash merge) |
| Stalls recorded | 0 |

The strongest candidates for epic-35, the richest run, are:

- **0.58**: review needed 3 or more attempts in 7 of 12 stories, 20 retries in
  all.
- **0.58**: the same 20 review failures, seen again as `recurring-failure` and
  as `recurring-error`.
- **0.42**: bugfix needed 4 rounds in 5 stories.
- **0.25**: merge failed with `merge-error` 6 times in 3 stories.

Across all runs the same `recurring-failure:review/review-error`,
`chronic-retry:review` and `chronic-retry:bugfix` candidates appear in 5 to 7
runs. `review-error` accounts for 38 of the ledger's 95 categorised stage
failures.

## Assessment

**There is real signal, but the per-run view is not where the lessons are.**

1. **It restates the ledger.** "Review fails repeatedly" is true and ranked
   correctly, but `sdlc status` already shows it. The category says *that*
   review failed, not *why*. The why is in the review transcripts the evidence
   points to (`.sdlc-state.db.logs/<run>/<story>-review-<n>.log`), which the
   spike does not read.
2. **One failure is counted three times.** A review that fails repeatedly
   shows up as a `recurring-failure`, a `recurring-error` and a
   `chronic-retry`. Three candidates with the same score is noise.
3. **The actionable lessons are cross-run, and a per-run view misses them.**
   The ledger has 13 commitlint violations in 10 runs, 8 of them
   `header-max-length` in 7 runs. That is exactly the lesson FX already
   captured by hand as a memory ("measure the header before committing"). The
   high-risk approval gate blocked merges in 2 runs. Each occurs about once per
   run, so the 2-occurrence threshold never fires inside a run.
4. **Git adds little.** Only 37 % of stories still have a branch, and
   `repeated-fix` mostly lists the files a story touched anyway: README, the
   architecture doc, `cli.py`. It is the noisiest heuristic.
5. **Stalls can't be judged.** The `stalls` table is empty on this host, so
   `chronic-stall` is tested only against a synthetic fixture.

## Recommendation

- **GO on 16.1-002** (human-gated promotion to a skill or doc draft), but only
  after these changes, so it has something worth promoting:
  1. Aggregate across runs. The per-run JSON store already allows this: group
     candidates by `id` over `<store>/<repo>/*.json` and score consistency as
     the share of runs affected. This is what would have surfaced the
     commitlint lesson.
  2. Fold the three views of one failure into a single candidate.
  3. Read the review transcripts for the evidence text. The findings there are
     the actual lesson; `review-error` is only a label.
  4. Drop `repeated-fix`, or take commits from the forge's merged PR instead of
     branches that get deleted.
- **NO-GO** on anything that applies learnings automatically or feeds them
  into agent prompts without FX's approval. With this precision (about a
  quarter of candidates are confidence ≥ 0.5, several of them duplicates), an
  unreviewed learner would mostly add noise to the context.

The spike code stays as the read-only basis for those steps. No build path
depends on it.

## Follow-up: promotion (Story 16.1-002)

`sdlc promote-learning <run> <learning-id>` reads the stored report and writes a
draft `SKILL.md` (or, with `--kind doc`, a best-practices note) under
`<store>/<repo>/drafts/`. A learning below the confidence gate, 0.5 by default and
the bar 15 of the 62 real candidates reached, is refused with its score and the
threshold. The draft is never installed: it is approved by handing it to
`/create-skill`, whose output goes through a merge request. The cross-run
aggregation and de-duplication recommended above are not part of that story.
