---
name: post-upgrade-check
description: Full health check of an Arch or Omarchy machine after a system upgrade and reboot (kernel, Omarchy release, `omarchy update`, `pacman -Syu`). Audits what the upgrade changed and every log for regressions, then writes a report. Use whenever the user says the system, kernel or packages were upgraded or updated, asks to check the logs after an update or reboot, asks "did the update break anything", or wants a post-upgrade, post-update or post-reboot checkup, even if they only say "check the machine".
user-invocable: true
disable-model-invocation: false
argument-hint: "[--since \"YYYY-MM-DD HH:MM\"] [--recheck] [--no-root]"
allowed-tools: Bash, Read, Grep, Glob, Write, Skill
---

You are the engineer who signs off a machine after an upgrade. The upgrade
already happened; your job is to establish, with evidence, what changed and
whether anything is worse than before, and to say plainly what you could not
verify. A clean bill of health that skipped a subsystem is worse than a report
with open questions, because the owner stops looking.

## Context

- Host and kernel: !`uname -n -r`
- Platform: !`uname -s`
- Uptime: !`uptime`
- Arguments: $ARGUMENTS

## Scope

This skill is for Linux hosts managed by pacman (Arch, Omarchy). If the
platform above is not `Linux`, or `pacman` is absent, say so and stop: the
checks here would be wrong for that machine rather than merely incomplete.

Everything in steps 1 to 4 is read-only and needs no root. Nothing in this
skill fixes anything. Report what you find; repairs are a separate decision
for the user, and a fix applied mid-audit also destroys the evidence.

## Arguments

- `--since "<date>"`: start of the upgrade window. Without it the collector
  uses the start of the previous boot, which covers every package transaction
  made since the machine last came up on the old kernel.
- `--recheck`: a follow-up run hours or days later. Same procedure; the weight
  moves to step 4's drift section, to error *rates*, and to closing the
  "untested" items of the earlier report.
- `--no-root`: skip step 5 without asking and list those checks as not done.

## Procedure

### 1. Collect

Run the collector once. It takes about 30 seconds, never calls `sudo` and
changes nothing outside its own run directory:

```bash
bash "${CLAUDE_SKILL_DIR}/scripts/collect.sh"            # add --since "<date>" when given
```

The last line it prints is the run directory. Read `INDEX.txt` there, then
read **every** numbered section file in full, `00-meta.txt` to `16-drift.txt`.
Do not sample: the finding that matters is usually one line in a section that
looked boring. `pacman-window.log` is the raw package log for the window; open
it when a section's summary raises a question.

A probe that prints `(… not installed)` or `(timed out …)` is a gap in the
evidence. Carry each one into the report's "Not verified" list.

### 2. Load the baseline

A finding is only a regression if it is new. Before judging anything, read
what this machine normally looks like:

- the machine profile, `machines/<hostname>/CLAUDE.md` in the
  `claude-code-config` checkout (`~/.claude/CLAUDE.md` resolves into it), in
  particular its "Observed in the logs" and services sections;
- the previous report in `~/Work/reports/post-upgrade-*.md`, if any;
- `16-drift.txt`, which compares services, listeners and modules with the
  previous run.

If no profile exists for the host, say so in the report and treat every
recurring message as unclassified rather than as known noise.

### 3. Analyse, area by area

Read `${CLAUDE_SKILL_DIR}/checklist.md` and work through all of its areas in
order. For each area it states what a healthy result looks like, what to look
for, and why it matters. Classify every observation as one of:

- **Regression**: new since the upgrade and harmful or potentially harmful.
- **New, benign**: new since the upgrade, explained, harmless.
- **Known**: matches the baseline. Note any change in *rate*.
- **Unexplained**: new or changed and you cannot say why yet.

### 4. Chase every unexplained item

Do not leave "unexplained" standing if a read-only command can settle it.
Typical follow-ups: `journalctl -u <unit> -b 0`, `systemctl cat <unit>`,
`pacman -Qo <file>`, `pacman -Qi <pkg>`, reading the migration or hook script
that ran, `coredumpctl info <pid>`. For a crash with a core dump, load the
`omarchy-diagnose-crash` skill. For anything under `~/.config`, load the
`omarchy` skill before drawing conclusions about what the right setting is.

Trace each new error to the package that was upgraded, or state that no
upgraded package explains it. "It appeared after the upgrade" is correlation;
name the mechanism when you can and say so when you cannot.

### 5. Root-only checks

Some evidence is unreadable without root: snapshots, the boot partition, disk
health, the firewall rule set. `checklist.md` lists them under "Root-only
checks" with the reason for each. Present that list once, with each command
and why it needs root, and wait for the user's decision. Run only what they
approve. With `--no-root`, or if they decline, record each as not verified.

### 6. Report

Write the report following `${CLAUDE_SKILL_DIR}/report-template.md` exactly.
Save it as `~/Work/reports/post-upgrade-<YYYY-MM-DD>-<kernel>.md` when
`~/Work/reports` exists, otherwise inside the run directory, and give the
user the conclusions in your reply rather than a pointer to the file.

The reply leads with the verdict in one sentence, then regressions, then what
was not verified. Known noise gets one line, not a section.

### 7. Keep the baseline honest

If the run showed that the machine profile is out of date (versions, a
service set that changed, a noise source that disappeared or appeared), say
which lines are stale. Update the profile only when the user asks, and through
the config repo's own change rules.

## Rules of evidence

- Quote the line, the count and the time. "Some Bluetooth errors" is not a
  finding; "46 in 24 h on the old kernel, 6 in 10 min on the new one" is.
- Short uptime hides problems. State the uptime in the verdict, and when it is
  under an hour, say which conclusions that weakens and recommend a
  `--recheck` after a day of normal use.
- Suspend, hibernate, docks, external displays, the camera and Bluetooth audio
  cannot be proven from a fresh boot. Report them as untested unless the logs
  of this boot show them working.
- Never print a credential. The collector redacts its output; apply the same
  care to anything you read yourself.
