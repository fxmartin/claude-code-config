# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [v2.142.0] - 2027-01-01

### Added

- feat(continuous-learning): human-gated promotion to a (#16.1-002)


## [v2.141.0] - 2027-01-01

### Added

- feat(continuous-learning): (spike) run post-mortem pattern (#16.1-001)


## [v2.140.7] - 2027-01-01

### Fixed

- fix(fix): verify agent-reported pr_number against the forge (#1006) (#1010)


## [v2.140.6] - 2026-12-31

### Fixed

- fix(fix): retry a killed build from its pushed branch (#995) (#1005)


## [v2.140.5] - 2026-12-31

### Fixed

- fix(fix): accept --preflight-timeout on sdlc fix (#968) (#1008)


## [v2.140.4] - 2026-12-31

### Fixed

- fix(issue-host): gitlab merge gate reads head_pipeline (#992) (#1007)


## [v2.140.3] - 2026-12-31

### Fixed

- fix(templates): run gitlab-ci ruff job on the uv image (#1003) (#1004)


## [v2.140.2] - 2026-12-31

### Fixed

- fix(project-init): add required --target to the mirror command (#1002)


## [v2.140.1] - 2026-12-31

### Fixed

- fix(fleet): name a hand-started run for the installed worker (#1000)


## [v2.140.0] - 2026-12-12

### Added

- feat(fleet-execution): a newer run retires the stopped (#35.5-012) (#991)


## [v2.139.0] - 2026-12-12

### Added

- feat(mcp): declare the shared memory server in the mcp template (#990)


## [v2.138.1] - 2026-12-11

### Fixed

- fix(skills): close four gaps found by the first plugin audit (#987)


## [v2.138.0] - 2026-12-10

### Added

- feat(skills): add omarchy-plugin-audit skill (#986)


## [v2.137.0] - 2026-12-10

### Added

- feat(skills): add post-upgrade-check skill (#984)


## [v2.136.0] - 2026-11-15

### Added

- feat(hooks): telegram ping on session wait or long turn (#977)


## [v2.135.2] - 2026-11-15

### Fixed

- fix(notify): 1password fallback and visible unconfigured telegram (#976)


### Fixed

- fix(notify): 1Password fallback for Telegram credentials, daily log line and `sdlc doctor` check for an unconfigured host, dry-run no longer prints the token, `scripts/setup-telegram.sh` (#974)

## [v2.135.1] - 2026-11-14

### Fixed

- fix(sdlc): clear resolved failed runs and failed queue jobs (#972) (#973)


## [v2.135.0] - 2026-11-08

### Added

- feat(install): link per-host workspace instructions into the work dir
- feat(install): link the skills omarchy ships into ~/.claude/skills

### Fixed

- fix(doctor): foreign skills by name are synced and dot-entries only


## [v2.134.0] - 2026-11-04

### Added

- feat(memory): shared-memory instructions for codex (#967)


## [v2.133.0] - 2026-11-04

### Added

- feat(memory): pre-approve the two memory read tools (#966)


## [v2.132.0] - 2026-11-04

### Added

- feat(memory): shared-memory instructions for claude code (#965)


## [v2.131.0] - 2026-11-01

### Added

- feat(fleet-execution): replacing stale skills never writes (#35.2-019) (#963)
- feat(fleet-execution): a bootstrap that only has doctor (#35.2-020)


## [v2.130.0] - 2026-11-01

### Added

- feat(fleet-execution): a worker that cannot build the (#35.2-016) (#957)


## [v2.129.0] - 2026-11-01

### Added

- feat(fleet-execution): a real skill directory that blocks (#35.2-017) (#956)


## [v2.128.0] - 2026-11-01

### Added

- feat(fleet-execution): the bootstrap does not enable a (#35.2-018)


## [v2.127.3] - 2026-11-01

### Fixed

- fix(fix-issue): push review bugfix before the re-review (#949) (#950)


## [v2.127.2] - 2026-11-01

### Fixed

- fix(controller): keep the merge gate warn in the mypy baseline (#947)
- fix(issue-host): report the github pr head sha to the merge gate (#947)
- fix(contracts): accept null pr_number/pr_url in coverage response (#947)
- fix(controller): fail closed on unreadable sha in merge re-gate (#947)


## [v2.127.1] - 2026-10-30

### Fixed

- fix(controller): install a dropped self-update from main (#944)
- fix(controller): point a dropped self-update at deploy.sh (#944)
- fix(controller): address #944 review findings
- fix(controller): name the run in the reinstall park hint (#944)
- fix(controller): park runs when the install is swapped (#944)


## [v2.127.0] - 2026-10-30

### Added

- feat(fleet-execution): a repo that builds only on linux (#35.2-015)

### Fixed

- fix(fleet-execution): a repo that builds only on linux (#35.2-015)


## [v2.126.1] - 2026-10-30

### Fixed

- fix(sdlc): push merge bugfix and gate on the pushed head (#940)


## [v2.126.0] - 2026-10-29

### Added

- feat(controller-robustness): the ledger exclude is written (#12.2-005)


## [v2.125.0] - 2026-10-29

### Added

- feat(fleet-execution): `sdlc fix` runs in its own worktree (#35.5-011)


## [v2.124.0] - 2026-10-29

### Added

- feat(fleet-execution): a broken `tailscale whois` is (#35.1-005)


## [v2.123.0] - 2026-10-29

### Added

- feat(fleet-execution): the linux worker advertises its (#35.2-010)

### Fixed

- fix(fleet-execution): the linux worker advertises its (#35.2-010)
- fix(fleet-execution): the linux worker advertises its (#35.2-010)


## [v2.122.0] - 2026-10-28

### Added

- feat(fleet-execution): reconcile on a worker leaves its (#35.5-010)


## [v2.121.0] - 2026-10-28

### Added

- feat(agent-process-discipline): a confirmed finding the (#26.2-003)


## [v2.120.0] - 2026-10-28

### Added

- feat(fleet-execution): a bugfix that only re-ran ci (#35.5-007)


## [v2.119.0] - 2026-10-28

### Added

- feat(fleet-execution): reconcile from an ssh shell can (#35.5-008)


## [v2.118.0] - 2026-10-28

### Added

- feat(fleet-execution): doctor warns when a mac worker's (#35.2-014) (#911)


## [v2.117.0] - 2026-10-28

### Added

- feat(fleet-execution): a failed worker self-check names (#35.2-013) (#910)


## [v2.116.0] - 2026-10-27

### Added

- feat(buildable-nfr-stories): nfr template emits standard (#36.2-001)


## [v2.115.0] - 2026-10-27

### Added

- feat(buildable-nfr-stories): discover, select and mark nfr (#36.1-001)


## [v2.114.0] - 2026-10-20

### Added

- feat(fleet-execution): an approved parked job resumes on (#35.5-005)


## [v2.113.0] - 2026-10-20

### Added

- feat(fleet-execution): doctor checks the plugin (#35.2-012)


## [v2.112.0] - 2026-10-20

### Added

- feat(fleet-execution): reconcile updates the run's fleet (#35.5-006)


## [v2.111.0] - 2026-10-19

### Added

- feat(fleet-execution): a mac worker finds its glab login, (#35.2-011)

### Fixed

- fix(fleet-execution): a mac worker finds its glab login, (#35.2-011)


## [v2.110.0] - 2026-10-17

### Added

- feat(current-generation-models): effort escalation stops (#34.5-003)

### Fixed

- fix(current-generation-models): effort escalation stops at (#34.5-003)


## [v2.109.0] - 2026-10-17

### Added

- feat(current-generation-models): haiku 5.5 tier, gated on (#34.5-001)


## [v2.108.0] - 2026-10-17

### Added

- feat(current-generation-models): escalation thresholds (#34.5-002)


## [v2.107.0] - 2026-10-16

### Added

- feat(fleet-execution): the queue service accepts a burst (#35.1-004)


## [v2.106.0] - 2026-10-16

### Added

- feat(fleet-execution): one command sets up a macos worker, (#35.2-009)

### Fixed

- fix(fleet-execution): one command sets up a macos worker, (#35.2-009)
- fix(fleet-execution): one command sets up a macos worker, (#35.2-009)
- fix(fleet-execution): one command sets up a macos worker, (#35.2-009)


## [v2.105.0] - 2026-10-16

### Added

- feat(fleet-execution): a fleet-built story's change (#35.3-002)


## [v2.104.0] - 2026-10-16

### Added

- feat(fleet-execution): an approved, green change request (#35.5-003)


## [v2.103.0] - 2026-10-11

### Added

- feat(fleet-execution): a stopped job takes its agents down (#35.5-002) (#868)


## [v2.102.0] - 2026-10-11

### Added

- feat(fleet-execution): dispatched agents hold no fleet (#35.5-004) (#867)


## [v2.101.0] - 2026-10-11

### Added

- feat(fleet-execution): preflight is a visible run phase (#35.4-005) (#857)


## [v2.100.0] - 2026-10-10

### Added

- feat(fleet-execution): worker git access is (#35.2-006)

### Fixed

- fix(fleet-execution): worker git access is non-interactive (#35.2-006)
- fix(fleet-execution): worker git access is (#35.2-006)
- fix(fleet-execution): worker git access is (#35.2-006)
- fix(fleet-execution): worker git access is non-interactive (#35.2-006)


## [v2.99.0] - 2026-10-08

### Added

- feat(fleet-execution): resident linux worker on the (#35.2-008)

### Fixed

- fix(fleet-execution): run bootstrap doctor from the repo root
- fix(fleet-execution): resident linux worker on the hetzner (#35.2-008)
- fix(fleet-execution): resident linux worker on the hetzner (#35.2-008)
- fix(fleet-execution): wire glab credentials on the linux worker
- fix(fleet-execution): resident linux worker on the hetzner (#35.2-008)
- fix(fleet-execution): resident linux worker on the hetzner (#35.2-008)


## [v2.98.1] - 2026-10-08

### Fixed

- fix(controller): contain summary stage and guard main (#852) (#853)


## [v2.98.0] - 2026-10-05

### Added

- feat(fleet-execution): committed recovery work is pushed (#35.5-001)

### Fixed

- fix(fleet-execution): committed recovery work is pushed (#35.5-001)


## [v2.97.1] - 2026-10-05

### Changed

- perf(dashboard): read each run ledger once per tick and view (#850)


## [v2.97.0] - 2026-10-05

### Added

- feat(fleet-execution): a remote run shows the same detail (#35.4-006)

### Fixed

- fix(fleet-execution): a remote run shows the same detail (#35.4-006)
- fix(fleet-execution): a remote run shows the same detail (#35.4-006)
- fix(fleet-execution): a remote run shows the same detail (#35.4-006)


## [v2.96.0] - 2026-10-04

### Added

- feat(fleet-execution): a worker proves it can run an agent (#35.2-007) (#843)


## [v2.95.0] - 2026-10-02

### Added

- feat(fleet-execution): worker drains the fleet queue over (#35.2-005)


## [v2.94.0] - 2026-10-02

### Added

- feat(fleet-execution): repo auto-sync before dispatch (#35.2-002)

### Fixed

- fix(fleet-execution): repo auto-sync before dispatch (#35.2-002)
- fix(fleet-execution): repo auto-sync before dispatch (#35.2-002)
- fix(fleet-execution): repo auto-sync before dispatch (#35.2-002)
- fix(fleet-execution): repo auto-sync before dispatch (#35.2-002)


## [v2.93.0] - 2026-10-02

### Added

- feat(fleet-execution): resident worker on the m3 max (#35.2-004) (#822)


## [v2.92.0] - 2026-10-02

### Added

- feat(fleet-execution): remote transcripts and console log (#35.4-002)


## [v2.91.0] - 2026-10-02

### Added

- feat(fleet-execution): telegram names the worker and the (#35.4-004)


## [v2.90.0] - 2026-10-02

### Added

- feat(fleet-execution): fleet registry — every run on the (#35.4-001)

### Fixed

- fix(fleet-execution): fleet registry — every run on the (#35.4-001)
- fix(fleet-execution): fleet registry — every run on the (#35.4-001)
- fix(fleet-execution): fleet registry — every run on the (#35.4-001)


## [v2.89.0] - 2026-10-02

### Added

- feat(fleet-execution): queue control from the xps (#35.4-003)

### Fixed

- fix(fleet-execution): queue control from the xps (#35.4-003)
- fix(fleet-execution): queue control from the xps (#35.4-003)


## [v2.88.0] - 2026-10-02

### Added

- feat(fleet-execution): `--enqueue` targets the fleet, with (#35.3-001)

### Fixed

- fix(fleet-execution): `--enqueue` targets the fleet, with (#35.3-001)
- fix(fleet-execution): `--enqueue` targets the fleet, with (#35.3-001)


## [v2.87.0] - 2026-10-02

### Added

- feat(fleet-execution): rate-limit pauses per subscription (#35.2-003)


## [v2.86.0] - 2026-10-02

### Added

- feat(fleet-execution): resident service on home-lab (#35.1-003)

### Fixed

- fix(fleet-execution): resident service on home-lab (#35.1-003)
- fix(fleet-execution): resident service on home-lab (#35.1-003)


## [v2.85.0] - 2026-10-02

### Added

- feat(fleet-execution): worker registration and (#35.2-001)


## [v2.84.0] - 2026-10-02

### Added

- feat(fleet-execution): `queueclient` and the (#35.1-002)


## [v2.83.0] - 2026-10-02

### Added

- feat(fleet-execution): `sdlc queue serve` — the store (#35.1-001) (#817)


## [v2.82.3] - 2026-10-01

### Fixed

- fix(dashboard): reload the page once when the served version changes (#803)


## [v2.82.2] - 2026-10-01

### Fixed

- fix(install): register the marketplace at this checkout, per machine (#801)


## [v2.82.1] - 2026-10-01

### Fixed

- fix(merge): re-gate on pending checks instead of entering bugfix (#794) (#798)


## [v2.82.0] - 2026-09-30

### Added

- feat(current-generation-models): benchmark gate before the (#34.4-003) (#797)


## [v2.81.1] - 2026-09-30

### Fixed

- fix(routing): the sonnet tier resolves to claude-sonnet-5-5 (#796)


## [v2.81.0] - 2026-09-30

### Added

- feat(current-generation-models): codex and opencode (#34.3-001) (#784)


## [v2.80.1] - 2026-09-30

### Fixed

- fix(merge): read a fresh empty check rollup as pending on repos with ci (#793)


## [v2.80.0] - 2026-09-30

### Added

- feat(current-generation-models): per-stage effort map in (#34.4-001) (#792)


## [v2.79.0] - 2026-09-30

### Added

- feat(current-generation-models): price table keyed by (#34.2-001)

### Fixed

- fix(current-generation-models): price table keyed by model (#34.2-001)
- fix(current-generation-models): price table keyed by model (#34.2-001)
- fix(current-generation-models): price table keyed by model (#34.2-001)


## [v2.78.0] - 2026-09-30

### Added

- feat(current-generation-models): live entitlement probe (#34.1-002) (#790)


## [v2.77.1] - 2026-09-30

### Fixed

- fix(resume): register resumed runs with an iso start time and own scope (#787)


## [v2.77.0] - 2026-09-30

### Added

- feat(current-generation-models): prompt audit of stage (#34.4-002)


## [v2.76.0] - 2026-09-30

### Added

- feat(current-generation-models): tier detection and (#34.1-003)


## [v2.75.0] - 2026-09-30

### Added

- feat(current-generation-models): tier-to-model-id map with (#34.1-001) (#786)


## [v2.74.4] - 2026-09-30

### Fixed

- fix(install): declare the marketplace as a directory source (#743) (#745)


## [v2.74.3] - 2026-09-30

### Fixed

- fix(build): apply the host-auth routing guard to --dry-run too (#741) (#746)
- fix(ledger): exclude the ledger from git status in every repo (#739) (#744)


## [v2.74.2] - 2026-09-30

### Fixed

- fix(merge): merge as-is and pass the ci gate verdict to the agent (#740) (#742)


## [v2.74.1] - 2026-09-28

### Fixed

- fix(dashboard): collapse the development queue panel by default (#736) (#737)


## [v2.74.0] - 2026-09-28

### Added

- feat(settings): keep claude code transcripts for ten years (#735)


## [v2.73.4] - 2026-09-28

### Fixed

- fix(build): probe during rate-limit wait to catch early reset (#727) (#734)


### Fixed

- fix(build): probe the API during an in-process rate-limit wait (one tiny request per 5 min) so an early limit reset resumes the run instead of sleeping out the announced reset (#727)

## [v2.73.3] - 2026-09-28

### Fixed

- fix(build): replace a stale remote story branch on cr open (#726) (#733)


## [v2.73.2] - 2026-09-28

### Fixed

- fix(build): trust the controller's pr number, fail the gate closed (#732)


## [v2.73.1] - 2026-09-27

### Fixed

- fix(sdlc): park manual-acceptance stories at merge (#728) (#730)


## [v2.73.0] - 2026-09-26

### Added

- feat(development-queue): operator-declared limit reset — (#32.2-003) (#725)


## [v2.72.3] - 2026-09-26

### Fixed

- fix(fix): include issue comments in investigation prompt (#715) (#724)


## [v2.72.2] - 2026-09-26

### Fixed

- fix(queue): restart terminal run fresh instead of false done (#716) (#723)


## [v2.72.1] - 2026-09-26

### Fixed

- fix(build): keep polling merge gate when only risk gate is red (#719) (#722)


## [v2.72.0] - 2026-09-26

### Added

- feat(project-init): support gitlab-master repos (#697) (#720)


## [v2.71.12] - 2026-09-26

### Fixed

- fix(sandbox): contain writer stages so a worktree escape is impossible (#717)


## [v2.71.11] - 2026-09-26

### Fixed

- fix(fix): gate sdlc fix merges on the deterministic ci check (#713) (#714)


## [v2.71.10] - 2026-09-26

### Fixed

- fix(dispatch): deny gh/glab --web and force a no-op browser for agents (#700)


## [v2.71.9] - 2026-09-26

### Fixed

- fix(repair): stop managing skills as one symlink; dedupe bats test (#712)


## [v2.71.8] - 2026-09-26

### Fixed

- fix(queue): self-update the controller instead of stalling (#709) (#710)


## [v2.71.7] - 2026-09-26

### Fixed

- fix(install): link skills per entry so foreign skills survive --core (#707)


## [v2.71.6] - 2026-09-26

### Fixed

- fix(registry): overlay live ledger counts in sdlc runs view (#701) (#708)


## [v2.71.5] - 2026-09-26

### Fixed

- fix(install): seed settings.json from template so --core works (#706)


## [v2.71.4] - 2026-09-26

### Fixed

- fix(build): retry cr open before review when resume finds no cr (#704)


## [v2.71.3] - 2026-09-26

### Fixed

- fix(build): route merge and reconcile via the declared forge (#699) (#703)


## [v2.71.2] - 2026-09-26

### Fixed

- fix(build): resolve merge CI gate without a story mirror (#696) (#702)


## [v2.71.1] - 2026-09-21

### Fixed

- fix(preflight): raise the default ceiling and stop calling a timeout red (#689)


## [v2.71.0] - 2026-09-21

### Added

- feat(install): symlink codex instructions into ~/.codex (#690)


## [v2.70.0] - 2026-09-16

### Added

- feat(install): arch linux / omarchy support (#687)


## [v2.69.7] - 2026-09-11

### Fixed

- fix: protect operator files from destructive stage agents (#685) (#686)


## [v2.69.6] - 2026-09-09

### Fixed

- fix(resume): re-register the run in the host registry with its own pid (#684)


## [v2.69.5] - 2026-09-09

### Fixed

- fix(resume): name the latest failed run as a --run suggestion (#682)


## [v2.69.4] - 2026-09-09

### Fixed

- fix(dashboard): bound ledger migration to a per-sweep deadline (#678) (#681)


## [v2.69.3] - 2026-09-09

### Fixed

- fix(build): recover the story mirror mapping from the host (#677) (#680)


## [v2.69.2] - 2026-09-08

### Fixed

- fix(review-packet): degrade to a summary tier instead of dropping oversized packets (#676)


## [v2.69.1] - 2026-09-08

### Fixed

- fix(fix-pipeline): gate build/coverage commits with commitlint (#675)


## [v2.69.0] - 2026-09-07

### Added

- feat(local-forge-event-driven-dispatch): `.sdlc-forge.yaml` (#30.1-001) (#672)


## [v2.68.2] - 2026-09-07

### Fixed

- fix(dashboard): scroll wide dag panels instead of overflowing (#655) (#671)


## [v2.68.1] - 2026-09-07

### Fixed

- fix(ledger): make migration idempotency name-aware (#621) (#670)


## [v2.68.0] - 2026-09-07

### Added

- feat(development-queue): one rate-limit window for the (#32.2-001) (#668)


## [v2.67.0] - 2026-09-07

### Added

- feat(development-queue): priority classes, per-job (#32.3-001)

### Fixed

- fix(development-queue): priority classes, per-job budgets, (#32.3-001)
- fix(development-queue): priority classes, per-job budgets, (#32.3-001)


## [v2.66.0] - 2026-09-07

### Added

- feat(development-queue): approval-aware queue — re-poll (#32.2-002) (#669)


## [v2.65.0] - 2026-09-07

### Added

- feat(development-queue): status markers off the shared (#32.1-003)


## [v2.64.0] - 2026-09-07

### Added

- feat(development-queue): scheduler loop with leased (#32.1-002) (#664)


## [v2.63.0] - 2026-09-07

### Added

- feat(development-queue): queue panel on the dashboard (#32.3-002)


## [v2.62.0] - 2026-09-07

### Added

- feat(development-queue): queue store and `sdlc queue` verbs (#32.1-001)


## [v2.61.0] - 2026-09-07

### Added

- feat(controller-ux): dashboard sidebar — filter runs by (#19.2-003)


## [v2.60.0] - 2026-09-07

### Added

- feat(harness): refuse host-auth roles on an undenied harness (#654) (#658)


## [v2.59.4] - 2026-09-07

### Fixed

- fix(dispatch): deny admin-override merges in deny_baseline (#653) (#656)


## [v2.59.3] - 2026-09-07

### Fixed

- fix(repair): refuse unsafe repair roots and missing artifact sources (#651)


## [v2.59.2] - 2026-09-07

### Fixed

- fix(dispatch): kill the whole process group on a captured-path timeout (#650)


## [v2.59.1] - 2026-09-06

### Fixed

- fix(risk-gate): evaluate detector and policy from trusted base ref (#649)


## [v2.59.0] - 2026-09-06

### Added

- feat(operability-self-service): `sdlc doctor` warns when (#15.1-004) (#648)


## [v2.58.0] - 2026-09-06

### Added

- feat(dashboard): toggle to hide the runs sidebar (#646)


## [v2.57.0] - 2026-09-06

### Added

- feat(qwen): point the harness at a local openai-compatible server (#639)


## [v2.56.0] - 2026-09-06

### Added

- feat(harness-parallelism): opencode usage telemetry from (#29.2-003)

### Fixed

- fix(opencode): an all-zero step is absent usage, not a real zero
- fix(harness-parallelism): opencode usage telemetry from (#29.2-003)
- fix(harness-parallelism): opencode usage telemetry from (#29.2-003)


## [v2.55.0] - 2026-09-05

### Added

- feat(harness-parallelism): verify and enable opencode (#29.2-002) (#637)


## [v2.54.0] - 2026-09-05

### Added

- feat(harness-parallelism): opencode adapter and registry (#29.2-001) (#634)


## [v2.53.0] - 2026-09-05

### Added

- feat(harness-parallelism): verify and enable qwen worktree (#29.1-001) (#633)


## [v2.52.1] - 2026-09-05

### Fixed

- fix(adapters): exec the agent cli instead of piping into sed (#635)


## [v2.52.0] - 2026-09-05

### Added

- feat(harness-benchmarking-baseline): benchmarking method (#31.3-002) (#631)


## [v2.51.0] - 2026-09-05

### Added

- feat(harness-benchmarking-baseline): a cost figure that (#31.2-003) (#629)


## [v2.50.0] - 2026-09-05

### Added

- feat(harness-benchmarking-baseline): recorded (#31.3-001) (#628)


## [v2.49.0] - 2026-09-05

### Added

- feat(harness-benchmarking-baseline): honest token (#31.2-002) (#627)


## [v2.48.0] - 2026-09-05

### Added

- feat(harness-benchmarking-baseline): scoreboard provenance (#31.1-002) (#626)


## [v2.47.0] - 2026-09-05

### Added

- feat(harness-benchmarking-baseline): stall-adjusted (#31.2-001) (#623)


## [v2.46.1] - 2026-09-05

### Fixed

- fix(adapters): correct the opencode example and strip ansi (#624)


## [v2.46.0] - 2026-09-05

### Added

- feat(harness-benchmarking-baseline): harness selection in (#31.1-001) (#622)


## [v2.45.12] - 2026-08-11

### Fixed

- fix(sdlc): route fix_issue through the code-host abstraction (#616)


## [v2.45.11] - 2026-08-11

### Fixed

- fix(sdlc): detect agent escapes into the primary checkout (#607) (#612)


## [v2.45.10] - 2026-08-11

### Fixed

- fix(sdlc): refuse concurrent fix/resume runs on a live-owned run (#613)


## [v2.45.9] - 2026-08-11

### Fixed

- fix(sdlc): exclude build-progress render from dirty-tree guard (#611)


## [v2.45.8] - 2026-08-11

### Fixed

- fix(sdlc): resolve deterministic mr-open host from story_inventory


## [v2.45.7] - 2026-08-10

### Fixed

- fix(sdlc): add host-aware glab check to sdlc doctor (#599) (#604)


## [v2.45.6] - 2026-08-10

### Fixed

- fix(sdlc): write Status: Done back to story markdown on landing (#603)


## [v2.45.5] - 2026-08-10

### Fixed

- fix(issues): parse gitlab work-item issue urls


## [v2.45.4] - 2026-08-08

### Fixed

- fix(model-shelf): point submodule at fork with managed-config init fix


## [v2.45.3] - 2026-08-07

### Fixed

- fix(sdlc): refuse runs on a dirty checkout to stop stash orphans (#590)


## [v2.45.2] - 2026-08-07

### Fixed

- fix(merge): treat a skipped merge carrying a sha as landed


## [v2.45.1] - 2026-08-07

### Fixed

- fix(sdlc): make stage retries collision-safe (#589) (#592)


## [v2.45.0] - 2026-08-06

### Added

- feat(ci): add a ratcheted mypy type-check gate (#586)

### Fixed

- fix(type-check): resolve mypy from the dev extra and survive bash 3.2


## [v2.44.0] - 2026-08-05

### Added

- feat(notify): render human-readable telegram lifecycle messages (#584)


## [v2.43.4] - 2026-08-04

### Fixed

- fix(controller): evaluate routed harnesses in the parallel-mode gate (#569)


## [v2.43.3] - 2026-08-04

### Fixed

- fix(dashboard): surface fix-run investigation stage and status (#567)


## [v2.43.2] - 2026-08-04

### Fixed

- fix(controller): re-probe live api before honouring parked reset (#564) (#566)


## [v2.43.1] - 2026-08-02

### Fixed

- fix(fix-issue): exclude story-mirror issues from batch selection (#558) (#559)


## [v2.43.0] - 2026-07-29

### Added

- feat(doctor): surface repos whose harness routing is unpinned (#554)


## [v2.42.11] - 2026-07-29

### Fixed

- fix(fix-issue): route fix runs through the repo harness config (#551)


## [v2.42.10] - 2026-07-28

### Fixed

- fix(resume): resume fix-issue runs instead of closing them out (#547)
- fix(cli): resolve run-id prefixes and reject unknown ids (#546)
- fix(fix-issue): register fix runs in the host registry (#545)


## [v2.42.9] - 2026-07-28

### Fixed

- fix(resume): recover harness routing only from the routing event (#543)
- fix(resume): backfill harness routing for pre-upgrade runs (#543)
- fix(resume): freeze and replay the run's harness routing (#543)


## [v2.42.8] - 2026-07-27

### Fixed

- fix(build): re-check budget projection after each completion (#539) (#542)


## [v2.42.7] - 2026-07-27

### Fixed

- fix(resume): don't block on deps skipped as git-landed (#540)


## [v2.42.6] - 2026-07-27

### Fixed

- fix(resume): don't block on deps already done in the epic (#536) (#538)


## [v2.42.5] - 2026-07-27

### Fixed

- fix(skills): make the controller-missing hint reachable (#535)

### Shared skills

Codex mirror artifact: bump the `shared-skills` submodule to this tag and run `git submodule update --remote` (see ADR-002).

- fix(skills): make the controller-missing hint reachable (#535)


## [v2.42.4] - 2026-07-27

### Fixed

- fix(sync): verify the codex mirror in verify-generated (#533)


## [v2.42.3] - 2026-07-27

### Fixed

- fix(skills): give the codex wrapper a guarded sdlc fallback (#532)

### Shared skills

Codex mirror artifact: bump the `shared-skills` submodule to this tag and run `git submodule update --remote` (see ADR-002).

- fix(skills): give the codex wrapper a guarded sdlc fallback (#532)


## [v2.42.2] - 2026-07-27

### Fixed

- fix(skills): correct build-stories prompt rendering contract (#530)

### Shared skills

Codex mirror artifact: bump the `shared-skills` submodule to this tag and run `git submodule update --remote` (see ADR-002).

- fix(skills): correct build-stories prompt rendering contract (#530)


## [v2.42.1] - 2026-07-27

### Fixed

- fix: bugfix loop convergence — push guarantee, budget scaling, resume guard (#527) (#528)


## [v2.42.0] - 2026-07-22

### Added

- feat(empirical-estimation): route model escalation on (#28.3-001) (#526)


## [v2.41.0] - 2026-07-22

### Added

- feat(empirical-estimation): budget gate, pre-dispatch (#28.3-002) (#525)


## [v2.40.0] - 2026-07-22

### Added

- feat(empirical-estimation): per-story token and (#28.2-002) (#523)


## [v2.39.0] - 2026-07-22

### Added

- feat(empirical-estimation): engage balanced routing by (#28.4-001)

### Fixed

- fix(empirical-estimation): engage balanced routing by (#28.4-001)


## [v2.38.0] - 2026-07-22

### Added

- feat(empirical-estimation): verified per-attempt model (#28.1-002)

### Fixed

- fix(empirical-estimation): verified per-attempt model (#28.1-002)
- fix(estimation): key harness+model cohort on the normalized model tier
- fix(empirical-estimation): verified per-attempt model (#28.1-002)
- fix(empirical-estimation): verified per-attempt model (#28.1-002)


## [v2.37.0] - 2026-07-22

### Added

- feat(empirical-estimation): ledger-vs-logs reconciliation (#28.1-001) (#521)


## [v2.36.0] - 2026-07-22

### Added

- feat(empirical-estimation): extend discovery output with (#28.2-001) (#520)


## [v2.35.0] - 2026-07-22

### Added

- feat(empirical-estimation): batch doc-update records its (#28.1-003) (#519)


## [v2.34.3] - 2026-07-19

### Fixed

- fix(ledger): record resolved harness model on recovery rows (#483) (#484)


## [v2.34.2] - 2026-07-19

### Fixed

- fix(ledger): record original session usage on reask + recovery model (#482)


## [v2.34.1] - 2026-07-19

### Fixed

- fix(fix-issue): record per-stage token/cost usage in ledger (#478)


## [v2.34.0] - 2026-07-16

### Added

- feat(performance-token-optimization): pre-baked review (#27.3-003)


## [v2.33.0] - 2026-07-15

### Added

- feat(performance-token-optimization): deterministic (#27.3-001)


## [v2.32.0] - 2026-07-15

### Added

- feat(performance-token-optimization): single-source shared (#27.1-003)

### Fixed

- fix(performance-token-optimization): single-source shared (#27.1-003)


## [v2.31.0] - 2026-07-15

### Added

- feat(performance-token-optimization): commit the measured (#27.0-001)


## [v2.30.0] - 2026-07-15

### Added

- feat(performance-token-optimization): adversarial slot (#27.2-002)

### Fixed

- fix(performance-token-optimization): adversarial slot risk (#27.2-002)


## [v2.29.0] - 2026-07-15

### Added

- feat(performance-token-optimization): fix-issue mirror — (#27.2-003)


## [v2.28.0] - 2026-07-15

### Added

- feat(performance-token-optimization): change-class (#27.2-001)

### Fixed

- fix(performance-token-optimization): change-class (#27.2-001)


## [v2.27.0] - 2026-07-15

### Added

- feat(performance-token-optimization): ledger stall telemetry (#27.3-004) (#472)


## [v2.26.0] - 2026-07-15

### Added

- feat(performance-token-optimization): story-section injection into build/coverage prompts (#27.3-002) (#470)


## [v2.25.0] - 2026-07-15

### Added

- feat(performance-token-optimization): split fix-issue (#27.1-004) (#471)


## [v2.24.0] - 2026-07-15

### Added

- feat(performance-token-optimization): align fix-issue with Balanced profile (#27.1-001) (#467)


## [v2.23.0] - 2026-07-15

### Added

- feat: explicit model frontmatter on repo code agents (#27.1-002) (#466)


## [v2.22.0] - 2026-07-15

### Added

- feat: e2e gate, batch doc-update, and fix-issue skill collapse (#436, pr 3/3) (#463)


## [v2.21.0] - 2026-07-15

### Added

- feat: batch mode for sdlc fix via ready-queue scheduling (#436, pr 2/3) (#462)


## [v2.20.0] - 2026-07-15

### Added

- feat: sdlc fix verb — single-issue controller pipeline (#436, pr 1/3) (#461)


## [v2.19.0] - 2026-07-15

### Added

- feat(continuous-scheduling): ready-queue dispatch — retire the cohort barrier (#24.1-001) (#460)


## [v2.18.3] - 2026-07-15

### Fixed

- fix: harness-aware pre-dispatch cost estimate (#427) (#459)


## [v2.18.2] - 2026-07-15

### Fixed

- fix(lens): fail closed on malformed findings instead of dropping them (#458)


## [v2.18.1] - 2026-07-15

### Fixed

- fix(lens): ship the overengineering-lens.sh wrapper the config invokes (#457)


## [v2.18.0] - 2026-07-15

### Added

- feat: dispatch the over-engineering lens as a review advisory (#445) (#455)


## [v2.17.2] - 2026-07-15

### Fixed

- fix(harness): label default-slot preflight and log per-role routing (#454)
- fix(contracts): drop unread security_status from coverage contract (#453)


## [v2.17.1] - 2026-07-15

### Fixed

- fix: eval harness captures metrics from live runs (#435) (#451)


## [v2.17.0] - 2026-07-15

### Added

- feat(awaiting-approval-detection): a gate-blocked merge (#25.1-001) (#450)


## [v2.16.0] - 2026-07-15

### Added

- feat: enforce the high-risk approval gate on gitlab (#448) (#449)


## [v2.15.0] - 2026-07-11

### Added

- feat(agent-process-discipline): reviewers treat the (#26.2-002)


## [v2.14.0] - 2026-07-11

### Added

- feat(agent-process-discipline): red/green pressure-tests (#26.3-001)


## [v2.13.0] - 2026-07-11

### Added

- feat(agent-process-discipline): bugfix agents verify (#26.2-001)


## [v2.12.0] - 2026-07-11

### Added

- feat(agent-process-discipline): bugfix agents must state a (#26.1-001)


## [v2.11.1] - 2026-07-11

### Fixed

- fix(deploy): update the plugin before installing the controller (#434)


## [v2.11.0] - 2026-07-11

### Added

- feat(deploy): add single-command controller + plugin deploy (#432)


## [v2.10.0] - 2026-07-07

### Added

- feat(pipeline-on-gitlab): forge-agnostic dashboard (#23.7-001)


## [v2.9.1] - 2026-07-07

### Fixed

- fix(issue-host): glab api has no --jq, parse username in python


## [v2.9.0] - 2026-06-30

### Added

- feat(pipeline-on-gitlab): gitlab release flow (semver tag (#23.4-001)

### Fixed

- fix(pipeline-on-gitlab): detect host by hostname, not the repo path


## [v2.8.0] - 2026-06-30

### Added

- feat(pipeline-on-gitlab): "adopt a gitlab project" guide + (#23.6-002)


## [v2.7.0] - 2026-06-30

### Added

- feat(pipeline-on-gitlab): `.gitlab-ci.yml` quality-gate (#23.3-001)

### Fixed

- fix(pipeline-on-gitlab): `.gitlab-ci.yml` quality-gate (#23.3-001)


## [v2.6.0] - 2026-06-30

### Added

- feat(pipeline-on-gitlab): `glab mr diff` adversarial (#23.5-001)


## [v2.5.0] - 2026-06-30

### Added

- feat(pipeline-on-gitlab): merge the mr + close the story (#23.2-003)


## [v2.4.0] - 2026-06-30

### Added

- feat(pipeline-on-gitlab): gate the merge on gitlab ci (#23.2-002)


## [v2.3.0] - 2026-06-30

### Added

- feat(pipeline-on-gitlab): build opens merge requests on a (#23.2-001)


## [v2.2.0] - 2026-06-30

### Added

- feat(pipeline-on-gitlab): gitlab auth & ci tokens (#23.6-001)


## [v2.1.0] - 2026-06-30

### Added

- feat(pipeline-on-gitlab): mr/pr operation interface + (#23.1-001)


## [v2.0.0] - 2026-06-30

### Added

- feat!: autonomous sdlc 2.0 — shared github backlog board


## [v1.109.3] - 2026-06-29

### Fixed

- fix(github-story-mirror): close ledger-done issues to match done status
- fix(github-story-mirror): portfolio status seed + column alignment


## [v1.109.2] - 2026-06-29

### Fixed

- fix(github-story-mirror): end story body at the next section heading
- fix(github-story-mirror): init provisions taxonomy labels first


## [v1.109.1] - 2026-06-29

### Fixed

- fix(github-story-mirror): decide assign idempotency from host truth


## [v1.109.0] - 2026-06-29

### Added

- feat(github-story-mirror): all-epics/all-stories portfolio (#22.6-001)


## [v1.108.0] - 2026-06-29

### Added

- feat(github-story-mirror): `sdlc issues assign` — assign a (#22.5-002)

### Fixed

- fix(github-story-mirror): provision schema in issues assign (#22.5-002)


## [v1.107.0] - 2026-06-29

### Added

- feat(github-story-mirror): resolve developer identity; (#22.5-001)

### Fixed

- fix(github-story-mirror): stamp run actor; use owner_from_issue


## [v1.106.0] - 2026-06-28

### Added

- feat(github-story-mirror): `sdlc issues init` — full (#22.3-001)


## [v1.105.0] - 2026-06-28

### Added

- feat(github-story-mirror): build-loop integration — (#22.4-002)


## [v1.104.0] - 2026-06-28

### Added

- feat(github-story-mirror): `sdlc issues sync` — reconcile (#22.4-001)


## [v1.103.0] - 2026-06-28

### Added

- feat(github-story-mirror): idempotent story ↔ issue mapping (#22.2-003)


## [v1.102.0] - 2026-06-28

### Added

- feat(github-story-mirror): issue rendering + board/label (#22.2-002)


## [v1.101.0] - 2026-06-28

### Added

- feat(github-story-mirror): project the md specs into the (#22.1-002)


## [v1.100.0] - 2026-06-28

### Added

- feat(github-story-mirror): story inventory schema + (#22.1-001)


## [v1.99.0] - 2026-06-28

### Added

- feat(github-story-mirror): code-host adapter — github (#22.2-001)


## [v1.98.0] - 2026-06-28

### Added

- feat(install): symlink build adapters onto path in core mode (#241)


## [v1.97.0] - 2026-06-28

### Added

- feat(controller): ship config in wheel and wire harness default (#239)


## [v1.96.7] - 2026-06-28

### Fixed

- fix(controller): merge artifact requires landing, not a branch commit (#238)


## [v1.96.6] - 2026-06-28

### Fixed

- fix(controller): branch each cohort worktree from current origin main (#237)


## [v1.96.5] - 2026-06-28

### Fixed

- fix(controller): make discovery done-detection git-aware (#236)


## [v1.96.4] - 2026-06-28

### Fixed

- fix(controller): treat committed-but-unvalidated stage as recoverable (#235)


## [v1.96.3] - 2026-06-28

### Fixed

- fix(controller): tolerate fenced and trailing result-block deviations (#234)


## [v1.96.2] - 2026-06-28

### Fixed

- fix(harness): codex defaults to account model, not fixed ids (#230)


## [v1.96.1] - 2026-06-28

### Fixed

- fix(controller): embed schema-derived field skeleton in result wrapper (#229)


## [v1.96.0] - 2026-06-27

### Added

- feat(cross-harness-portability): document codex-worker (#20.7-003)


## [v1.95.0] - 2026-06-27

### Added

- feat(cross-harness-portability): per-harness, per-stage (#20.7-004)


## [v1.94.0] - 2026-06-27

### Added

- feat(cross-harness-portability): bring `build-stories` (#20.7-002)

### Shared skills

Codex mirror artifact: bump the `shared-skills` submodule to this tag and run `git submodule update --remote` (see ADR-002).

- feat(cross-harness-portability): bring `build-stories` (#20.7-002)


## [v1.93.0] - 2026-06-27

### Added

- feat(cross-harness-portability): per-repo default harness (#20.7-005)


## [v1.92.0] - 2026-06-27

### Added

- feat(cross-harness-portability): wire per-role `--harness` (#20.7-001)


## [v1.91.2] - 2026-06-27

### Fixed

- fix(controller): keep dispatched agents from nested builds and browsers


## [v1.91.1] - 2026-06-27

### Fixed

- fix(controller): stop sdlc build committing on the checked-out branch


## [v1.91.0] - 2026-06-27

### Added

- feat: add qwen harness privacy defaults


## [v1.90.0] - 2026-06-27

### Added

- feat(cross-harness-portability): cross-harness parity ci (#20.4-003)

### Shared skills

Codex mirror artifact: bump the `shared-skills` submodule to this tag and run `git submodule update --remote` (see ADR-002).

- feat(cross-harness-portability): cross-harness parity ci (#20.4-003)


## [v1.89.0] - 2026-06-27

### Added

- feat(cross-harness-portability): route review/qa roles to (#20.3-002)


## [v1.88.0] - 2026-06-27

### Added

- feat(cross-harness-portability): "add a new harness" guide (#20.6-001)
- feat(cross-harness-portability): skill generator/transpiler (#20.4-002)

### Shared skills

Codex mirror artifact: bump the `shared-skills` submodule to this tag and run `git submodule update --remote` (see ADR-002).

- feat(cross-harness-portability): skill generator/transpiler (#20.4-002)


## [v1.87.0] - 2026-06-27

### Added

- feat(cross-harness-portability): codex build/qa adapter (#20.3-001)


## [v1.86.0] - 2026-06-26

### Added

- feat(cross-harness-portability): degradation matrix and (#20.5-002)


## [v1.85.0] - 2026-06-26

### Added

- feat(cross-harness-portability): record and surface (#20.2-002)


## [v1.84.0] - 2026-06-26

### Added

- feat(cross-harness-portability): role→harness assignment (#20.2-001)


## [v1.83.0] - 2026-06-26

### Added

- feat(cross-harness-portability): pluggable per-harness (#20.1-002)


## [v1.82.0] - 2026-06-26

### Added

- feat(cross-harness-portability): harness capability probe (#20.5-001)


## [v1.81.0] - 2026-06-26

### Added

- feat(cross-harness-portability): define the harness (#20.1-001)


## [v1.80.0] - 2026-06-26

### Added

- feat(cross-harness-portability): harness-neutral skill (#20.4-001)

### Shared skills

Codex mirror artifact: bump the `shared-skills` submodule to this tag and run `git submodule update --remote` (see ADR-002).

- feat(cross-harness-portability): harness-neutral skill (#20.4-001)


## [v1.79.2] - 2026-06-26

### Fixed

- fix(controller): refresh the host registry on sdlc reconcile


## [v1.79.1] - 2026-06-26

### Fixed

- fix(controller): guard sdlc repair against an agent-worktree root


## [v1.79.0] - 2026-06-25

### Added

- feat(controller-ux): live progress credits each parallel (#19.2-002)

### Fixed

- fix(controller-ux): live progress credits each parallel (#19.2-002)


## [v1.78.0] - 2026-06-25

### Added

- feat(agent-output-quality): wire a lightweight eval into (#18.1-003)


## [v1.77.0] - 2026-06-25

### Added

- feat(agent-output-quality): variant comparison and (#18.1-002)


## [v1.76.0] - 2026-06-25

### Added

- feat(agent-output-quality): reproducible agentic eval (#18.1-001)


## [v1.75.0] - 2026-06-25

### Added

- feat(agent-output-quality): keep user-facing docs current (#18.3-001)


## [v1.74.0] - 2026-06-25

### Added

- feat(agent-output-quality): over-engineering review lens (#18.2-001)


## [v1.73.2] - 2026-06-25

### Fixed

- fix(install): refuse --core install from an agent worktree


## [v1.73.1] - 2026-06-25

### Fixed

- fix(controller): lock worktrees so gc hook cannot reap mid-build


## [v1.73.0] - 2026-06-25

### Added

- feat(operability-self-service): `sdlc status --markdown` (#15.1-002)


## [v1.72.0] - 2026-06-25

### Added

- feat(operability-self-service): hook profiles and context (#15.2-001)


## [v1.71.0] - 2026-06-25

### Added

- feat(operability-self-service): `sdlc repair` — restore (#15.1-003)


## [v1.70.0] - 2026-06-25

### Added

- feat(operability-self-service): `sdlc doctor` health-check (#15.1-001)


## [v1.69.0] - 2026-06-25

### Added

- feat(operability-self-service): `sdlc clean` — safe (#15.3-001)


## [v1.68.0] - 2026-06-25

### Added

- feat(agent-runtime-security): scan (#13.2-001) (#171)


## [v1.67.0] - 2026-06-24

### Added

- feat(agent-runtime-security): optional container sandbox (#13.4-002)


## [v1.66.0] - 2026-06-24

### Added

- feat(agent-runtime-security): sanitize untrusted inputs (#13.3-001)

### Fixed

- fix(agent-runtime-security): sanitize untrusted inputs (#13.3-001)


## [v1.65.0] - 2026-06-24

### Added

- feat(agent-runtime-security): kill-switch and heartbeat (#13.4-001)


## [v1.64.0] - 2026-06-24

### Added

- feat(agent-runtime-security): deny-rules baseline for (#13.1-001)


## [v1.63.0] - 2026-06-23

### Added

- feat(parallel-execution): make `mode` authoritative and (#17.3-001)

### Fixed

- fix(parallel-execution): resume override widens serial run (#17.3-001)
- fix(parallel-execution): re-stamp worker cap on resume (#17.3-001)


## [v1.62.0] - 2026-06-23

### Added

- feat(parallel-execution): safe worktree integration and (#17.2-002)


## [v1.61.0] - 2026-06-23

### Added

- feat(parallel-execution): bounded concurrent execution of (#17.1-001)


## [v1.60.0] - 2026-06-23

### Added

- feat(parallel-execution): controller-owned git worktree (#17.2-001)


## [v1.59.0] - 2026-06-23

### Added

- feat(parallel-execution): concurrency-safe ledger writes (#17.1-002)


## [v1.58.2] - 2026-06-23

### Fixed

- fix(install): stop --core rewriting command symlinks as absolute (#156)


## [v1.58.1] - 2026-06-23

### Changed

- refactor(commands): relative symlinks into shared-skills (#155)


## [v1.58.0] - 2026-06-23

### Added

- feat(realtime-observability): stack each story into a (#11.2-014)


## [v1.57.3] - 2026-06-23

### Fixed

- fix(dashboard): keep view-session link on one line (#152)


## [v1.57.2] - 2026-06-23

### Changed

- refactor(hooks): remove cmux integration; extract notify-telegram (#143) (#151)


## [v1.57.1] - 2026-06-23

### Changed

- refactor(hooks): relocate worktree gc out of cmux-stop (#142) (#150)


## [v1.57.0] - 2026-06-23

### Added

- feat(controller): emit telegram notifications at run lifecycle events (#141) (#149)


## [v1.56.1] - 2026-06-23

### Fixed

- fix(release): bump controller version in lockstep with the tag (#148)


## [v1.56.0] - 2026-06-23

### Added

- feat(realtime-observability): show story titles on the dashboard (#147)


## [v1.55.0] - 2026-06-23

### Added

- feat(realtime-observability): stable-height live regions (#11.2-011) (#146)


## [v1.54.0] - 2026-06-23

### Added

- feat(realtime-observability): wave-column dependency dag in run detail (#140)


## [v1.53.0] - 2026-06-22

### Added

- feat(realtime-observability): github repo health on the dashboard

### Fixed

- fix(realtime-observability): refresh github stats on a steady cadence


## [v1.52.0] - 2026-06-22

### Added

- feat(realtime-observability): surface fix-issue runs (#11.2-013)


## [v1.51.0] - 2026-06-22

### Added

- feat(realtime-observability): live story status in dashboard (#11.2-009)


## [v1.50.0] - 2026-06-22

### Added

- feat(realtime-observability): persist story wave + deps (#11.2-007)
- feat(realtime-observability): central run registry (#11.2-001)


## [v1.49.10] - 2026-06-22

### Fixed

- fix(controller): render skipped-story pipeline cells as skipped (#131)


## [v1.49.9] - 2026-06-22

### Fixed

- fix(controller): apply stream resetsat to matched rate-limit signals (#127)


## [v1.49.8] - 2026-06-22

### Fixed

- fix(controller): surface stream resetsat into rate-limit reset_at signal (#126)


## [v1.49.7] - 2026-06-22

### Fixed

- fix(deps): audit project deps not pip-audit tool env (#119) (#125)


## [v1.49.6] - 2026-06-22

### Fixed

- fix(dashboard): render times in viewer local timezone (#77) (#124)


## [v1.49.5] - 2026-06-22

### Fixed

- fix(controller-robustness): refresh registry on resume finalize (#121) (#123)


## [v1.49.4] - 2026-06-21

### Fixed

- fix(controller-robustness): classify context-overflow distinctly (#104) (#118)


## [v1.49.3] - 2026-06-21

### Fixed

- fix(controller-robustness): backfill pr and stages on reconcile (#105) (#117)


## [v1.49.2] - 2026-06-21

### Fixed

- fix(controller-robustness): reject empty branch in reconcile (#111) (#116)


## [v1.49.1] - 2026-06-21

### Fixed

- fix(controller-robustness): detect 429 session-limit (#109) (#115)


## [v1.49.0] - 2026-06-21

### Added

- feat(cost-model-governance): thinking-token cap and early-compaction


## [v1.48.0] - 2026-06-21

### Added

- feat(cost-model-governance): cheap-first dispatch with retry escalation

### Fixed

- fix(cost-model-governance): preserve cheap-first escalation on resume


## [v1.47.0] - 2026-06-21

### Added

- feat(cost-model-governance): pre-dispatch cost estimate (#14.1-002)


## [v1.46.0] - 2026-06-21

### Added

- feat(cost-model-governance): per-task model routing (#14.2-001)

### Fixed

- fix(cost-model-governance): route bugfix/reask stages (#14.2-001)
- fix(cost-model-governance): resume-deterministic routing (#14.2-001)


## [v1.45.0] - 2026-06-21

### Added

- feat(cost-model-governance): per-run token budget gate (#14.1-001)

### Changed

- refactor(controller-robustness): normalize discovery format (#12.5-001)

### Fixed

- fix(cost-model-governance): re-enforce budget on resume (#14.1-001)


## [v1.44.0] - 2026-06-21

### Added

- feat(controller-robustness): share run-finalization helper (#12.3-004)


## [v1.43.0] - 2026-06-21

### Added

- feat(controller-robustness): parse intended dependency edges (#12.5-001)


## [v1.42.0] - 2026-06-21

### Added

- feat(controller-robustness): cut branches from origin/main (#12.4-001)


## [v1.41.0] - 2026-06-21

### Added

- feat(controller-robustness): add awaiting_approval run state (#12.3-003)


## [v1.40.0] - 2026-06-21

### Added

- feat(controller-robustness): add sdlc reconcile verb (#12.3-002)


## [v1.39.0] - 2026-06-21

### Added

- feat(controller-robustness): generate compliant commit subjects (#12.2-004) (#96)


## [v1.38.0] - 2026-06-21

### Added

- feat(controller-robustness): reconcile per-story status before terminal


## [v1.37.0] - 2026-06-21

### Added

- feat(controller-robustness): guard preflight recursion hangs (#12.1-002)


## [v1.36.0] - 2026-06-21

### Added

- feat(controller-robustness): auto-migrate ledger at launch (#12.2-003)

### Fixed

- fix(controller-robustness): add missing _migrations table (#12.2-003)


## [v1.35.0] - 2026-06-21

### Added

- feat(controller-robustness): lint agent commit messages (#12.2-002)
- feat(controller-robustness): make renderer non-destructive (#12.2-001)
- feat(controller-robustness): recover malformed envelope (#12.1-001)

### Fixed

- fix(controller-robustness): include commitlint rows in resume seq
- fix(controller-robustness): splice first matched marker pair (#12.2-001)
- fix(controller-robustness): keep render idempotent (#12.2-001)


## [v1.34.0] - 2026-06-20

### Added

- feat(realtime-observability): show run/story durations (#11.2-005)


## [v1.33.0] - 2026-06-20

### Added

- feat(realtime-observability): live per-run detail view (#11.2-004)
- feat(realtime-observability): live auto-refresh transport (#11.2-003)
- feat(realtime-observability): multi-run dashboard overview (#11.2-002)


## [v1.32.0] - 2026-06-20

### Added

- feat(realtime-observability): track running token usage (#11.1-003)

### Fixed

- fix(realtime-observability): don't write zero-token rows (#11.1-003)


## [v1.31.0] - 2026-06-20

### Added

- feat(realtime-observability): emit sub-stage progress events (#11.1-002)


## [v1.30.0] - 2026-06-20

### Added

- feat(realtime-observability): central run registry (#11.2-001)

### Fixed

- fix(realtime-observability): harden registry vs bad rows (#11.2-001)


## [v1.29.0] - 2026-06-20

### Added

- feat(realtime-observability): stream agent output with transcript tee

### Fixed

- fix(realtime-observability): prevent watchdog false-timeout race
- fix(realtime-observability): enforce wall-clock timeout on streamed run


## [v1.28.0] - 2026-06-20

### Added

- feat(controller): rollback verb and remove init stub (#10.2-001) (#71)


### Added

- feat(controller-hardening): implement rollback and resolve the init stub (#10.2-001)

### Removed

- The redundant `sdlc init` verb — `build` already creates the ledger on first use (#10.2-001)

## [v1.27.0] - 2026-06-20

### Added

- feat(controller): native resume, status, and state verbs (#10.1-001)

## [v1.26.0] - 2026-06-20

### Added

- feat(dashboard): per-stage pipeline, run config, and token/cost (#67)


## [v1.25.0] - 2026-06-19

### Added

- feat(controller): dashboard, status, tolerant parsing, version badge (#66)


## [v1.24.0] - 2026-06-17

### Added

- feat: dependency scan with osv-scanner (#9.1-002) (#60)


## [v1.23.0] - 2026-06-16

### Added

- feat(security): gitleaks secrets scan on every pr (#9.2-001) (#59)


### Added

- feat(security): dependency scan with osv-scanner (#9.1-002)
- feat(security): gitleaks secrets scan on every pr (#9.2-001)

## [v1.22.0] - 2026-06-16

### Added

- feat: semgrep sast inside the coverage stage (#9.1-001) (#58)

## [v1.21.0] - 2026-06-16

### Added

- feat: codex reference implementation of adversarial slot (#8.1-002) (#54)


## [v1.20.1] - 2026-06-16

### Fixed

- fix(risk-gate): make high-risk approval satisfiable on solo repos (#56)


## [v1.20.0] - 2026-06-15

### Added

- feat(commands): add workflow helper commands (#49)


## [v1.19.0] - 2026-06-15

### Added

- feat: high-risk file pattern detection and approval block (#8.2-001) (#52)


### Added

- feat(adversarial): codex reference implementation of the reviewer slot
  (#8.1-002). A new `scripts/codex-adversarial-review.sh` wrapper is the first
  concrete plug-in for the Story 8.1-001 reviewer slot: it fetches a PR via
  `gh`, runs a Codex review skill (`roast` or `project-review`) through
  `codex exec`, and emits JSON that validates against the
  `adversarial-reviewer-response` schema, so the controller's
  `parse_reviewer_response()` accepts it unchanged. The `codex` reviewer is
  registered and enabled by default in
  `controller/config/adversarial-reviewers.yaml`; users without Codex set
  `enabled: false` for no behavior change. Covered by
  `tests/codex-adversarial-review.bats` and
  `controller/tests/test_codex_adversarial_review.py` (both hermetic via a
  captured-transcript seam). Documented in `docs/adversarial-review.md`.
- feat(risk-gate): high-risk file pattern detection and human-approval block
  (#8.2-001). A new `risk-gate` GitHub workflow flags any PR touching high-risk
  paths (auth, payments, migrations, infra, secrets, destructive shell) with the
  `risk:high` label, comments the matched files, and fails until a
  `risk-approver` team member approves. Detection logic ships as
  `scripts/risk-gate-detect.sh` and `controller/src/sdlc/risk_gate.py`, driven by
  `controller/config/high-risk-patterns.yaml` with additive per-repo overrides
  via `.sdlc-risk-config.yaml`. The merge agent refuses to merge a `risk:high` PR
  without human approval and never bypasses with `gh pr merge --admin`. Documented
  in `docs/high-risk-gate.md`.

## [v1.17.1] - 2026-06-12

### Fixed

- fix(controller): epic-07 e2e gate fixes (#44) (#45)


### Fixed

- fix(controller): bundle the agent JSON schemas inside the `sdlc` package
  (`controller/src/sdlc/schemas/`) and resolve them via `importlib.resources`,
  so `sdlc validate` works under `uv tool install` (the schemas previously lived
  outside the package and broke once the source tree was gone — Epic-07 E2E
  defect). Added a packaging regression test and a CI `sdlc validate` round-trip
  after install (#44).
- fix(agents): move `agents/contracts.md` to `docs/contracts.md`; the file is
  I/O contract documentation, not an agent definition, and its presence under
  `agents/` broke the "agents/ root contains exactly 8 plugin agents" invariant
  (#44).

## [v1.17.0] - 2026-06-12

### Added

- feat(controller): codex mirror sync mechanism (#7.4-001) (#43)

### Shared skills

Codex mirror artifact: bump the `shared-skills` submodule to this tag and run `git submodule update --remote` (see ADR-002).

- feat(controller): codex mirror sync mechanism (#7.4-001) (#43)


### Changed

- Established the Codex mirror sync mechanism (Epic-07, Story 7.4-001). The seven
  shared skills (`check-releases`, `coverage`, `create-issue`,
  `create-project-summary-stats`, `plan-release-update`, `project-review`,
  `roast`) now live in a single source of truth at `shared-skills/`; their
  duplicate copies under `commands/` are removed. The `nix-install` Codex mirror
  consumes them as a git submodule (ADR-002), updating with
  `git submodule update --remote` and verifying parity via `sdlc sync-check`
  (`scripts/sync-shared-skills.sh`). Each release tag is the versioned shared-skills
  artifact.

## [v1.16.0] - 2026-06-12

### Added

- feat(controller): port build-stories orchestration (#7.3-001) (#42)


### Changed

- Ported the `build-stories` orchestration out of the Claude skill into the
  external `sdlc` controller (Epic-07, Story 7.3-001). The controller now owns
  the deterministic state machine — preflight, story discovery from the
  markdown epics, dependency-cohort scheduling, the build → coverage → review →
  merge pipeline, and a bounded bugfix loop — in Python (`controller/src/sdlc/`:
  `build.py`, `cohort.py`, `dispatch.py`, `discovery.py`, `ledger_view.py`).
  Every agent is dispatched as a subprocess and its response is validated
  against the 7.2-001 JSON-schema contracts *before* the next stage runs; a
  malformed or schema-invalid response is treated as a build failure and routed
  to the bugfix loop. Stage transitions are persisted to the Epic-04 SQLite
  ledger after every step. `sdlc build [scope]` accepts the same flags the
  skill did (`--dry-run`, `--auto`, `--skip-coverage`, `--limit=N`,
  `--sequential`, `--coverage-threshold=N`, `--skip-preflight`).

  **Migration note:** `build-stories/SKILL.md` is now a thin wrapper that shells
  out to `sdlc build $ARGUMENTS` (falling back to `uv run sdlc` from the
  `controller/` checkout when the tool is not installed). Users still invoke
  `/build-stories` exactly as before — the change is invisible at the call site.
  Architecture is documented in `docs/controller-architecture.md`.

## [v1.15.0] - 2026-06-12

### Added

- feat(controller): define agent i/o json-schema contracts (#7.2-001) (#41)


### Added

- Typed agent I/O JSON-schema contracts (Epic-07, Story 7.2-001). Five JSON
  Schema draft 2020-12 schemas in `controller/schemas/` for the `build`,
  `coverage`, `review`, `merge`, and `bugfix` agent responses. Agents now emit
  their structured result as the final line of their response, fenced with
  `<<<RESULT_JSON>>>` ... `<<<END_RESULT>>>` markers. A new `sdlc.contracts`
  module parses the marker block and validates it (`jsonschema`), surfacing
  validation errors as actionable messages that name the offending field. The
  `sdlc validate <agent-type> [file]` command exposes this on the CLI (reads a
  file or stdin). Build-stories agent prompts updated to require the result
  block. New `docs/contracts.md` documents the contract; test harness
  `controller/tests/test_schemas.py` covers valid-passes, missing-required-fails
  -with-field-name, and extra-field-allowed (forward-compat).

## [v1.14.0] - 2026-06-12

### Added

- feat(controller): choose runtime and scaffold the cli (#7.1-001) (#40)


### Added

- External controller scaffold (Epic-07, Story 7.1-001). New `controller/`
  Python package managed with uv, exposing the `sdlc` CLI with `--version`,
  `--help`, an `init` stub, and stub subcommands for the full planned surface
  (`build`, `resume`, `status`, `state`, `validate`, `rollback`). The runtime
  decision (Python + uv + Typer + Pydantic) is recorded in
  `docs/adr/001-controller-runtime.md`. Installable via `uv tool install .`
  from `controller/`, or via the new `scripts/install-controller.sh` wrapper
  which bootstraps uv first for users who do not have it. A new CI
  `controller-smoke` job installs the CLI and asserts `sdlc --version` matches
  `controller/pyproject.toml` on macOS and Ubuntu, and runs the controller
  pytest suite (`controller/tests/test_cli.py`, 7 tests).

## [v1.13.2] - 2026-06-11

### Changed

- refactor(tests): fold test/ shell checkers into tests/

### Fixed

- fix(install): initialize git submodules during --core install
- fix(templates): use a valid model id in frontmatter examples


### Added

- Pilot kit for the five-LTM-colleague smoke test (#6.3-001). New
  `docs/pilot-kit/` houses four colleague-facing artifacts plus an
  environment-capture helper: `README.md` (one-page "what's expected of you"
  brief — onboarding read, one `/build-stories` run, one feedback form),
  `feedback-template.md` (blank structured form covering install time,
  blockers, what worked / didn't, 1–5 recommendation score, project
  details), `pilot-tracker.md` (FX's per-colleague ledger with platform /
  install path / gate dates / verdict / issue count columns), and
  `decision-record.md` (post-pilot pass/fail checklist tied to the epic-06
  acceptance criteria, must-fix vs deferred lists, and a three-option
  go/no-go decision block — all fields blank until the pilot actually
  runs). New `scripts/pilot-helper.sh` prints a paste-ready markdown
  Environment block (OS, architecture, shell, Claude Code / `gh` / `git`
  versions, install path) for the feedback form, with
  `PILOT_HELPER_NONINTERACTIVE=1` for CI / scripted use. README links to
  the pilot kit from the top of the Install section. New
  `tests/pilot-kit.bats` (7 assertions) pins the kit's structure and the
  helper's output contract. The actual five-colleague pilot remains
  pending — this delivers the kit, not the results.
- LTM colleague onboarding guide (#6.1-001). New `docs/onboarding.md` walks a
  new colleague from "I heard about this" to "I just ran `/build-stories` on a
  fresh project" in under 15 minutes. Sections cover prerequisites, both
  install paths (marketplace + `install.sh --core`/`--tools`/`--mcp`/`--shell`
  /`--all`), a first-run smoke test, the full `/brainstorm → /generate-epics
  → /create-epic → /create-story → /build-stories` walkthrough with expected
  events on success and failure modes on failure, optional cmux and Telegram
  integrations (both opt-in; cmux is macOS-only), Conventional Commits
  conventions, the SQLite state ledger and `/build-stories resume`, getting
  help, known limitations, and a "Tested with" footer dated 2026-05-20.
  README links to it from the top of the Install section. New
  `tests/onboarding-doc.bats` pins the cross-references. Colleague review
  remains pending until the Story 6.3-001 pilot kicks off.

## [v1.13.1] - 2026-05-20

### Changed

- refactor(plugin): separate personal config from autonomous-sdlc plugin (#6.2-001) (#33)


## [v1.13.0] - 2026-05-20

### Added

- feat(installer): verify both plugin install paths end-to-end (#6.4-001) (#34)
- Plugin install path verification (#6.4-001). New
  `scripts/verify-plugin-install.sh` validates the `/plugin marketplace add
  fxmartin/claude-code-config` path B structurally: marketplace manifest is
  valid JSON, every declared plugin resolves to a real directory with a
  valid `plugin.json`, and every `skills/<name>/SKILL.md` frontmatter `name:`
  matches its directory. Wired into `.github/workflows/ci.yml` static-checks
  alongside the existing path-A `scripts/smoke-test.sh`. New bats suite
  `tests/plugin-install-paths.bats` pins the contract. `docs/smoke-test.md`
  grows a "Two install paths" section listing the exact manual steps for the
  parts CI cannot reach (real `/plugin install` inside a Claude Code session
  on macOS and WSL2).

### Changed

- Separated personal config from the autonomous-sdlc plugin (#6.2-001).
  The four personal-helper agents — `crypto-coin-analyzer`,
  `crypto-market-agent`, `executive-summary-generator`, and
  `professional-profile-researcher` — moved from `agents/` to
  `agents/personal/`. The plugin-scope agents stay directly under
  `agents/` so an LTM colleague installing `autonomous-sdlc` sees only
  SDLC-relevant agents in their roster. The agent-registry validator
  (`scripts/validate-agent-registry.sh`) now walks `agents/`
  recursively so references in either location continue to resolve;
  every existing `subagent_type=` call still validates. The README
  agent roster splits into two tables (SDLC plugin agents vs Personal
  extras) so the boundary is documented for both colleagues and the
  forthcoming `docs/onboarding.md` (Story 6.1-001).
## [v1.12.0] - 2026-05-20

### Added

- feat(state): resume run from ledger state (#4.3-001) (#32)


### Added

- Resume build-stories runs from SQLite ledger state (#4.3-001).
  `scripts/sdlc-state.sh` grows three resume subcommands —
  `latest-incomplete-run`, `mark-stages-stale <run> <story> <stage>`,
  and `resume-plan <run>` — that let `/build-stories resume` rebuild
  the in-flight queue directly from SQLite. Branch names and PR numbers
  are preserved verbatim across the resume so the merge agent reuses the
  existing PR instead of creating a new one. `resume-plan` skips DONE
  stories, re-evaluates BLOCKED stories against the recorded dependency
  events (a BLOCKED story flips to PENDING once every dependency is DONE),
  surfaces FAILED / SKIPPED entries as-is for the orchestrator's
  `--auto` path, and emits a JSON envelope compatible with the discovery
  agent's `QUEUE_JSON:` contract. The discovery-agent prompt now drives
  Phase 3 resume through the ledger; the markdown progress file is the
  fallback path only when no ledger is configured. The merge-update
  prompt gained a resume-aware preflight that checks the PR still exists
  and exits `MERGE_STATUS: PR_MISSING` if the PR has been closed or
  deleted since the prior attempt.

## [v1.11.0] - 2026-05-20

### Added

- feat(state): generate .build-progress.md from sqlite ledger (#4.2-002) (#31)


### Added

- Windows install guide (WSL2-based) (#3.2-001)
- Markdown view generator: regenerate .build-progress.md from SQLite ledger (#4.2-002)
## [v1.9.0] - 2026-05-20

### Added

- feat(state): orchestrator and agents write to the ledger (#4.2-001) (#28)


### Added

- Orchestrator and build-stories agents now write run/story/stage/event
  records to the SQLite ledger (#4.2-001). `scripts/sdlc-state.sh` grows a
  write-path API (`run-create`, `run-update-status`, `story-upsert`,
  `stage-start`, `stage-finish`, `event-log`) with single-quote-doubled
  TEXT parameters and integer coercion for numeric IDs — no raw user input
  reaches SQL. A new `hooks/sdlc-state-emit.sh` wrapper is the single
  ingress for agents: it resolves the ledger DB from `$SDLC_STATE_DB`
  (set by the orchestrator) or the repo-root `.sdlc-state.db`, and
  silently no-ops when no ledger is configured so legacy environments
  are not broken. The `build-stories` skill, the parallel/sequential
  build prompts, the coverage-gate prompt, the review prompt, the
  merge-update prompt, and the E2E-gate path all emit ledger updates
  alongside their existing `cmux-bridge log` calls. The markdown
  progress file (`.build-progress.md`) remains the human-readable view;
  story 4.2-002 will switch it to a SELECT-only renderer over this
  ledger.

## [v1.8.0] - 2026-05-20

### Added

- WSL2 detection and platform-aware behavior in installer (#3.1-002)
## [v1.7.0] - 2026-05-20

### Added

- feat(state): define SQLite ledger schema and migration tooling (#4.1-001) (#25)


## [v1.6.0] - 2026-05-20

### Added

- feat(installer): split install.sh into --core/--tools/--mcp/--shell/--all modes (#3.1-001) (#26)
- SQLite ledger schema and migration tooling (Epic-04 foundation): a new
  `state/schema.sql` documents the canonical ledger shape (`runs`, `stories`,
  `stages`, `events`, `_migrations`), the first migration lives at
  `state/migrations/001-init.sql`, and `scripts/sdlc-state.sh` provides
  `init` / `migrate` / `show` / `prune --older-than` / `backup` subcommands
  over `sqlite3`. WAL journal mode is enabled at init. The DB path is
  configurable via `--db` (default `.sdlc-state.db`); the file is
  `.gitignore`d alongside its WAL companions. A bats suite
  (`tests/sdlc-state.bats`, 22 tests) covers fresh-DB init, idempotent
  re-migrate, schema introspection, composite primary keys, show, prune
  (with IN_PROGRESS run protection), and backup. Stories 4.2-001, 4.2-002,
  and 4.3-001 will build write helpers, a markdown renderer, and a resume
  subcommand on top of this. (#4.1-001)

### Changed

- `install.sh` is now a thin dispatcher over per-mode modules in `install/`.
  New flags `--core`, `--tools`, `--mcp`, `--shell`, and `--all` let you opt
  into exactly the parts of the framework you want. The default when no mode
  flag is passed is `--core` (symlinks only), a conservative, additive
  default. Every mode is idempotent and `--dry-run` now exactly previews the
  actions that the real run would perform — the dry-run drift around
  "Created ~/.claude" reported by Codex is fixed (`mkdir -p` now goes through
  the same `run` guard as everything else). `--mcp` normalises its JSON
  output through `jq` so a second run is byte-identical to the first.
  Backward-compatible: `--skip-mcp` (≡ `--core --tools --shell`) and
  `--skip-tools` (≡ `--core --mcp --shell`) still work but now emit a
  deprecation warning pointing at the new modes; both will be removed in the
  next MAJOR release. (#3.1-001)

## [v1.5.0] - 2026-05-19

### Added

- feat: changelog bootstrap and auto-maintenance (#5.3-001) (#24)


## [v1.4.0] - 2026-05-19

### Added

- Automatic release pipeline: a new `.github/workflows/release.yml` that, on
  every push to `main`, computes the next semantic version from the
  Conventional Commits since the last tag, aligns the `version` fields of
  `plugins/autonomous-sdlc/.claude-plugin/plugin.json` and
  `.claude-plugin/marketplace.json`, prepends a CHANGELOG section, commits the
  bump as a `chore(release):` commit, tags it `vX.Y.Z`, and publishes a GitHub
  Release with auto-generated notes. Bump rules: `BREAKING CHANGE:`/`!` →
  MAJOR, `feat` → MINOR, `fix`/`perf`/`refactor` → PATCH, and a
  chore/docs-only push is a clean no-op. The semver maths lives in a
  shellcheck-clean, bats-tested helper `scripts/compute-release.sh`. The
  workflow is non-recursive and idempotent. (#5.2-001)
- Conventional Commits enforcement: a `.commitlintrc.json` extending
  `@commitlint/config-conventional` that restricts types to `feat`, `fix`,
  `chore`, `docs`, `refactor`, `test`, `ci`, `perf`, `build`, `revert`, makes
  scope optional but lower-case, and enforces a lower-case subject start, no
  trailing period, and a 72-character header cap. A new `commit-format` CI job
  in `.github/workflows/ci.yml` runs `commitlint --from origin/main --to HEAD`
  on every pull request. A "Commit Format" section in `CLAUDE.md` documents how
  to write a commit message with three concrete examples. (#5.1-001)
- Behavior test suites under `tests/`: `cmux-bridge.bats` extended with
  `notify` JSON-validity cases and graceful-degradation exit checks, and a new
  `install-dry-run.bats` that runs `./install.sh --dry-run` against an isolated
  `HOME`. A new `behavior-tests` CI job runs both suites. (#2.1-002)
- GitHub Actions workflow `.github/workflows/ci.yml` with a `static-checks`
  job: `shellcheck` on the project's shell scripts, `jq -e .` validation of
  plugin/MCP/settings JSON, and `markdown-link-check` on every tracked `*.md`
  file. (#2.1-001)
- Agent-registry validator `scripts/validate-agent-registry.sh` plus a
  `contract-checks` CI job that resolves every `subagent_type=` reference
  against the file basenames in `agents/`, so the `qa-expert` class of bug
  cannot recur. (#2.1-003)

### Fixed

- Corrected a broken table-of-contents anchor in `docs/claude-md-guide.md`
  ("Part IV") and consumed unused stdin in the `cmux-permission` hooks so the
  `static-checks` CI job passes on `main`. (#2.1-001)
- Reconciled slash-command references in `CLAUDE.md` to the bare-name form used
  in `README.md` and `WORKFLOW-v2.md`. Every command referenced in `CLAUDE.md`
  now resolves to an existing file. (#1.1-002)
- Aligned `qa-expert` references to `qa-engineer` across all SDLC skills, agent
  definitions, command files, and `CLAUDE.md` so QA coverage and E2E gates
  dispatch the defined specialist agent instead of silently falling back to
  `general-purpose`. (#1.1-001)
- Resolved dangling references to `WORKFLOW.md` and `workflow-diagram.png` in
  the foundation docs. (#1.2-001)
- Fixed the `.env` source path and a worktree leak in the cmux integration.
  (#1.3-002)
- Fixed Telegram JSON escaping in `cmux-bridge.sh`. (#1.3-001)

## [v1.3.0] - 2026-05-19

### Added

- Rate-limit segment in the statusline.
- `/create-story` skill that infers the epic from a requirement and gates
  too-large asks.
- MVP and roadmap epics seeded under `docs/stories/` for sharing the framework.

### Changed

- Enabled Codex auto permissions and documented Codex adversarial reviews.

## [v1.2.0] - 2026-05-19

### Added

- `autonomous-sdlc` plugin packaging the SDLC skills, usable both from Claude
  and from Codex.

### Changed

- Documented the dual `autonomous-sdlc` plugin (Claude + Codex) in `README.md`,
  split the plugin install instructions into GitHub-direct vs local-clone
  paths, and added a parallel build screenshot.
- Enabled the `autonomous-sdlc` plugin and push notifications.

## [v1.1.0] - 2026-05-19

### Added

- `project-init` and `brainstorm` skills, with seed-document support.
- Per-agent structured cmux log events for parallel `/build-stories`.
- `forge-worktree-bootstrap` hook for inheriting Bash permissions in worktrees.
- `--skip-tools` flag and CLI-tools installation in `install.sh`.
- Best-practice reference docs for Python, containers, testing, and databases.
- Deep-dive guide on `CLAUDE.md` structure, guardrails, and maintenance.
- Karpathy surgical-changes and verifiable-goals rules adopted in `CLAUDE.md`.
- `dev()` cmux workspace function in `install.sh`.

### Changed

- Made parallel worktree mode the default for `/build-stories`.
- Replaced workflow docs with diagram images and added a vision-doc-review
  skill.

### Fixed

- Cleared stale permission pills in the cmux sidebar on the `Stop` and
  `PreToolUse` hooks.

### Security

- Wrapped untrusted GitHub issue bodies in delimited input tags for sub-agent
  prompts.

## [v1.0.0] - 2026-05-19

### Added

- Initial public release of the Claude Code configuration framework: agents,
  skills, commands, hooks, the cmux integration, and the install script.
