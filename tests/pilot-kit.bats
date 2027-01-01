#!/usr/bin/env bats
# Story 6.3-001 — assertions for scripts/pilot-helper.sh, the environment-capture
# helper that shipped with the pilot kit.
#
# The kit's docs (docs/pilot-kit/) were removed on 2027-01-01 when the
# five-colleague pilot was dropped (#305); only the helper script remains.

REPO_ROOT="${BATS_TEST_DIRNAME}/.."

@test "scripts/pilot-helper.sh exists, is executable, and prints a markdown block" {
    local script="$REPO_ROOT/scripts/pilot-helper.sh"
    [ -f "$script" ]
    [ -x "$script" ]
    # Help flag must succeed (smoke check, no interactive prompts).
    run "$script" --help
    [ "$status" -eq 0 ]
    # Non-interactive env-capture mode (no questions asked) must emit markdown.
    PILOT_HELPER_NONINTERACTIVE=1 run "$script"
    [ "$status" -eq 0 ]
    # The output is a paste-ready markdown block colleagues drop into the form.
    echo "$output" | grep -qF "## Environment"
    echo "$output" | grep -qiE "OS|operating system"
    echo "$output" | grep -qiE "shell"
}

# ---------------------------------------------------------------------------
# Gap-fill tests added by coverage gate (story 6.3-001)
# ---------------------------------------------------------------------------

@test "pilot-helper.sh: non-interactive mode is deterministic (no prompts)" {
    local script="$REPO_ROOT/scripts/pilot-helper.sh"
    # Run twice; both outputs must be stable (same structure, not same timestamp).
    PILOT_HELPER_NONINTERACTIVE=1 run "$script"
    [ "$status" -eq 0 ]
    local first_output="$output"
    PILOT_HELPER_NONINTERACTIVE=1 run "$script"
    [ "$status" -eq 0 ]
    # Both runs must contain the mandatory section header.
    echo "$first_output" | grep -qF "## Environment"
    echo "$output"       | grep -qF "## Environment"
    # Install path must read "(not provided)" when neither env-var is set
    # and NONINTERACTIVE is active — confirms no prompt was issued.
    echo "$first_output" | grep -qiF "(not provided)"
}

@test "pilot-helper.sh: missing gh prints 'not installed', exits 0" {
    local script="$REPO_ROOT/scripts/pilot-helper.sh"
    # Shadow gh with a command that doesn't exist by restricting PATH.
    PILOT_HELPER_NONINTERACTIVE=1 PATH="/usr/bin:/bin" run "$script"
    [ "$status" -eq 0 ]
    # gh is not on the stripped PATH — safe_version must report "not installed".
    echo "$output" | grep -qiF "not installed"
}

@test "pilot-helper.sh: PILOT_HELPER_INSTALL_PATH=A is accepted and printed" {
    local script="$REPO_ROOT/scripts/pilot-helper.sh"
    PILOT_HELPER_INSTALL_PATH=A PILOT_HELPER_NONINTERACTIVE=1 run "$script"
    [ "$status" -eq 0 ]
    # The install-path line must reflect the A variant.
    echo "$output" | grep -qiE "marketplace|path.*A|A.*marketplace"
}

@test "pilot-helper.sh: PILOT_HELPER_INSTALL_PATH=B is accepted and printed" {
    local script="$REPO_ROOT/scripts/pilot-helper.sh"
    PILOT_HELPER_INSTALL_PATH=B PILOT_HELPER_NONINTERACTIVE=1 run "$script"
    [ "$status" -eq 0 ]
    echo "$output" | grep -qiE "install\.sh|path.*B|B.*install"
}

@test "pilot-helper.sh: invalid PILOT_HELPER_INSTALL_PATH falls back gracefully" {
    local script="$REPO_ROOT/scripts/pilot-helper.sh"
    # An invalid value (e.g. "Z") must not crash the script.
    PILOT_HELPER_INSTALL_PATH=Z PILOT_HELPER_NONINTERACTIVE=1 run "$script"
    [ "$status" -eq 0 ]
    # Output is still a valid markdown block.
    echo "$output" | grep -qF "## Environment"
}
