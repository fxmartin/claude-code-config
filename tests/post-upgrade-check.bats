#!/usr/bin/env bats
# ABOUTME: Tests for skills/post-upgrade-check/scripts/collect.sh, the read-only evidence collector.
# ABOUTME: Runs offline and as root in CI; every probe must degrade to a note, never to a failure.

setup() {
    REPO_ROOT="$(cd "$BATS_TEST_DIRNAME/.." && pwd)"
    COLLECT="$REPO_ROOT/skills/post-upgrade-check/scripts/collect.sh"
    WORK="$(mktemp -d)"
    STATE="$WORK/state"
    FAKE_BIN="$WORK/bin"
    mkdir -p "$FAKE_BIN"
    # A sudo that leaves evidence: the collector must never call it.
    cat > "$FAKE_BIN/sudo" <<FAKE
#!/bin/sh
echo called >> "$WORK/sudo.marker"
exit 1
FAKE
    chmod +x "$FAKE_BIN/sudo"
}

teardown() {
    [ -n "${WORK:-}" ] && rm -rf "$WORK"
}

# A PATH holding only the basic tools, so the run is the same on a laptop and
# in a bare CI container: no journalctl, pacman, systemctl, hyprctl, ...
minimal_path() {
    local dir="$WORK/minbin" tool path
    mkdir -p "$dir"
    for tool in bash sh date sed awk sort uniq head tail cut mkdir cat tr grep wc ls rm \
        comm find basename dirname uname id mktemp sleep timeout readlink stat df env cp mv; do
        path="$(command -v "$tool" 2>/dev/null)" || continue
        ln -sf "$path" "$dir/$tool"
    done
    printf '%s:%s' "$FAKE_BIN" "$dir"
}

latest_run() {
    find "$STATE" -mindepth 1 -maxdepth 1 -type d | sort | tail -1
}

@test "--help prints usage and exits 0" {
    run bash "$COLLECT" --help
    [ "$status" -eq 0 ]
    [[ "$output" == *"Usage:"* ]]
    [[ "$output" == *"--since"* ]]
}

@test "an unknown option exits 2" {
    run bash "$COLLECT" --bogus
    [ "$status" -eq 2 ]
}

@test "a run with only basic tools completes and writes every section" {
    run env PATH="$(minimal_path)" PUC_STATE_DIR="$STATE" bash "$COLLECT"
    [ "$status" -eq 0 ]
    run_dir="$(latest_run)"
    [ -s "$run_dir/INDEX.txt" ]
    for section in 00-meta 01-packages 02-package-integrity 03-omarchy 04-boot 05-kernel \
        06-journal 07-services 08-power-storage 09-desktop 10-media-input 11-network \
        12-security 13-toolchain 14-firmware 15-linkage 16-drift; do
        [ -s "$run_dir/$section.txt" ] || { echo "missing or empty: $section"; false; }
    done
    grep -q 'not installed' "$run_dir/06-journal.txt"
}

@test "the collector never calls sudo" {
    run env PATH="$FAKE_BIN:$PATH" PUC_STATE_DIR="$STATE" PUC_TIMEOUT=5 bash "$COLLECT"
    [ "$status" -eq 0 ]
    [ ! -e "$WORK/sudo.marker" ]
}

@test "the last line of stdout is the run directory" {
    run env PATH="$(minimal_path)" PUC_STATE_DIR="$STATE" bash "$COLLECT"
    [ "$status" -eq 0 ]
    [ -d "${lines[-1]}" ]
    [ "${lines[-1]}" = "$(latest_run)" ]
}

@test "a second run reports drift against the first" {
    env PATH="$(minimal_path)" PUC_STATE_DIR="$STATE" bash "$COLLECT"
    first="$(latest_run)"
    grep -q 'no previous run' "$first/16-drift.txt"
    env PATH="$(minimal_path)" PUC_STATE_DIR="$STATE" bash "$COLLECT"
    second="$(latest_run)"
    [ "$first" != "$second" ]
    grep -q "previous run: $first" "$second/16-drift.txt"
}

@test "--redact masks credentials on stdin" {
    run bash -c "printf '%s\n' 'Authorization: Bearer abc123def' 'token=xyz789 ok' 'password: hunter2' 'API_KEY=sk-live-1' 'plain line' | bash '$COLLECT' --redact"
    [ "$status" -eq 0 ]
    [[ "$output" != *"abc123def"* ]]
    [[ "$output" != *"xyz789"* ]]
    [[ "$output" != *"hunter2"* ]]
    [[ "$output" != *"sk-live-1"* ]]
    [[ "$output" == *"plain line"* ]]
}

@test "--since accepts a date and records it" {
    run env PATH="$(minimal_path)" PUC_STATE_DIR="$STATE" bash "$COLLECT" --since "2026-12-01 00:00"
    [ "$status" -eq 0 ]
    grep -q '2026-12-01' "$(latest_run)/00-meta.txt"
}
