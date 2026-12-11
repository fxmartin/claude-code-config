# Report template

Use these headings in this order. Keep a heading even when it has nothing to
report, with one line saying what was checked and found absent.

```markdown
# Plugin audit: <plugin id> — <YYYY-MM-DD>

**Verdict: <Install | Install with conditions | Do not install | Keep | Keep
with conditions | Disable now | Update | Update with conditions | Stay on the
current commit>.** <One sentence giving the reason.>

| | |
|---|---|
| Source | <git URL, or "no git remote"> |
| Commit | <full hash>, <date>, tree <clean | dirty: N files> |
| Author | <manifest author; commit authors> |
| Audited as | <installed plugin | clone at PATH | incoming update A..B> |
| Size | <N files, N lines of own code; languages> |
| Read | <by whom: yourself, sub-agents (how many, which parts); lines read of total; what was left out> |
| Scan | <run directory> |

## 1. What it does

<Three to six sentences: the feature, the moving parts (QML, helper daemon,
scripts), how they talk to each other, what starts when.>

## 2. Findings

<Most severe first. One block per finding.>

### <Severity>: <short statement of the problem>

- **Where**: `file:line` (quote the line)
- **What happens**: <the code path, from input to effect>
- **Why it matters**: <what an attacker or the author gains>
- **Condition or fix**: <what would make this acceptable>

## 3. Capabilities

| Capability | Used for | Needed | Disclosed | Notes |
|---|---|---|---|---|
| Starts programs | | | | |
| Network: <host> | | | | |
| Reads outside its folder | | | | |
| Writes outside its folder | | | | |
| Stores credentials or sessions | | | | |
| Listens on a socket | | | | |
| Background activity | | | | |
| Clipboard, screen, audio, camera, input | | | | |
| Persistence outside the shell | | | | |

<One row per actual capability; write "none" in the first column's row when a
capability is absent rather than deleting the row.>

## 4. Claims against behaviour

<What the manifest and README say, what the code does, every difference.>

## 5. Hostile input

| Source | Reaches | Validated | Result |
|---|---|---|---|

## 6. Dependencies and build

<Direct and transitive counts, pinning, install-time code, binaries and how
they were produced, known vulnerabilities if checked.>

## 7. State on this machine

<Installed plugins only: enabled, settings, processes, sockets, stored data
and modes. For a clone: "not installed".>

## 8. Changes since the previous audit

<First audit, or the earlier report relied on, the changed files and any added capability. An earlier scan without a report counts as a first audit.>

## 9. Not verified

<Every file or directory not read, every tool that was missing, every check
that needed the network or the user's approval and was not run.>

## 10. Conditions and follow-up

<The conditions attached to the verdict, as commands or settings where
possible. The commit this audit covers, and that any later update needs
`--update` first.>
```
