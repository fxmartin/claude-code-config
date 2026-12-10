# Report template

Use this structure. Keep every heading, in this order, so reports from
different upgrades can be compared side by side. Write "none" under a heading
rather than dropping it. Fill tables with facts from the run directory; no
row without evidence.

```markdown
# Post-upgrade check: <host>, <YYYY-MM-DD HH:MM>

**Verdict:** <one sentence: healthy / healthy with open items / regressed, and the one thing that matters most>

- Kernel: <old> → <new>   · Distro release: <old> → <new>
- Upgrade window: <start> to <last transaction>; rebooted <time>; uptime at check <duration>
- Evidence: <run directory>   · Baseline: <profile path and date, previous report or "none">
- Root checks: <done / declined / skipped with --no-root>

## 1. Regressions
<numbered; each: what, evidence (line, count, time), cause or "cause not established", impact, suggested next step. "None found" if none.>

## 2. Unexplained
<new or changed, cause not yet known; what was tried>

## 3. What the upgrade changed
### Packages
| Package | From | To | Note |
<every upgraded, installed, removed, downgraded package; Note = rebuild only / major bump / removed because …>

### System and configuration
<boot image builds, new or changed hooks, migrations applied versus skipped at the hardware guard (counts), /etc files changed and by whom, user config rewritten, new units, kernel command line changes>

## 4. State after reboot
| Area | Result | Evidence |
<one row per checklist area 2 to 16: OK / regression / open, with the key fact>

## 5. New but benign
<new since the upgrade, explained, harmless>

## 6. Known noise
<one line each, with this boot's count or rate against the baseline's>

## 7. Not verified
<probes that were unavailable or timed out; root-only checks not run, each with the command; user-only checks still open>

## 8. Recommended actions
<ordered; each says who acts (user or assistant on request) and whether it needs root>

## 9. Baseline updates
<lines of the machine profile that are now stale, with the new value; or "profile is current">
```

Then, in the reply to the user (not in the file), give: the verdict, the
regressions, the not-verified list and the path of the saved report.
