#!/usr/bin/env bats
# Story 3.1-001 — behavior tests for the modal installer.
#
# install.sh dispatches to install/core.sh, install/tools.sh, install/mcp.sh,
# install/shell.sh based on flags. Each mode must be idempotent and --dry-run
# must EXACTLY match the actions that the actual run would perform.
#
# Tests isolate state by pointing HOME at a per-test temp directory.

INSTALL="${BATS_TEST_DIRNAME}/../install.sh"

setup() {
    FAKE_HOME="$(mktemp -d)"
    # Stub PATH that strips brew / apt so --tools never tries to actually
    # install anything on the runner; the dispatcher should still report what
    # it *would* do.
    STUB_BIN="$(mktemp -d)"
    # Provide a stub "command" wrapper so brew / apt detection both return
    # false even on a Mac-with-brew runner.
    export FAKE_HOME STUB_BIN
}

teardown() {
    [ -n "${FAKE_HOME:-}" ] && rm -rf "${FAKE_HOME}"
    [ -n "${STUB_BIN:-}"  ] && rm -rf "${STUB_BIN}"
    # A real (non-dry-run) --core run stamps the actual repo checkout
    # (SCRIPT_DIR is always the real repo here, not FAKE_HOME) with the
    # primary-root marker (#630/#642) — remove it so tests never leave the
    # working tree dirty.
    rm -f "${BATS_TEST_DIRNAME}/../.sdlc-primary-root"
    # The leftover-link test plants an untracked symlink in the clone's skills/.
    rm -f "${BATS_TEST_DIRNAME}/../skills/zz-leftover-test"
    # Likewise --core seeds the gitignored settings.json (#693); drop it only
    # if this test created it.
    [ -n "${SEEDED_SETTINGS:-}" ] && rm -f "${BATS_TEST_DIRNAME}/../settings.json"
    return 0
}

# Run installer with a pristine HOME and no .env loaded.
_run_install() {
    run env HOME="${FAKE_HOME}" CLAUDE_CONFIG_NO_ENV=1 bash "${INSTALL}" "$@"
}

@test "--help prints usage and exits 0" {
    _run_install --help
    [ "$status" -eq 0 ]
    [[ "$output" == *"--core"* ]]
    [[ "$output" == *"--tools"* ]]
    [[ "$output" == *"--mcp"* ]]
    [[ "$output" == *"--shell"* ]]
    [[ "$output" == *"--all"* ]]
}

# ─── --core ──────────────────────────────────────────────────────────

@test "--core --dry-run exits 0 and makes no changes" {
    _run_install --core --dry-run
    [ "$status" -eq 0 ]
    [ ! -e "${FAKE_HOME}/.claude" ]
    [ ! -e "${FAKE_HOME}/.claude.json" ]
    # zero real symlinks anywhere under HOME
    run find "${FAKE_HOME}" -type l
    [ -z "$output" ]
}

@test "--core --dry-run lists exactly the symlink set" {
    _run_install --core --dry-run
    [ "$status" -eq 0 ]
    for target in \
        CLAUDE.md agents commands settings.json statusline-command.sh \
        keybindings.json reference-docs docs skills hooks AGENTS.md \
        codex-build-adapter.sh qwen-build-adapter.sh opencode-build-adapter.sh \
        overengineering-lens.sh
    do
        [[ "$output" == *"[dry-run]"*"${target}"* ]]
    done
    # 14 ln -s lines expected (10 config items into ~/.claude + AGENTS.md into
    # ~/.codex + 4 build adapters onto PATH, Story 21.3-001 + the opencode
    # adapter of Story 29.2-001). Shared skills are committed relative symlinks
    # inside commands/, so the installer no longer links them in separately
    # (they would dirty the repo). The marketplace is declared in settings.json
    # as a directory source, not symlinked (#743).
    ln_lines="$(printf '%s\n' "$output" | grep '\[dry-run\] ln -s' | grep -vc '/\.claude/skills/')"
    [ "$ln_lines" -eq 14 ]
}

@test "--core --dry-run previews git submodule init" {
    _run_install --core --dry-run
    [ "$status" -eq 0 ]
    # skills/model-shelf is a git submodule; a plain clone leaves it empty,
    # so --core must initialize submodules or the symlinked skill is dead.
    [[ "$output" == *"[dry-run] git -C"*"submodule update --init"* ]]
}

@test "--core creates the symlink set and exits 0" {
    [ -e "${BATS_TEST_DIRNAME}/../settings.json" ] || SEEDED_SETTINGS=1
    _run_install --core
    [ "$status" -eq 0 ]
    [ -L "${FAKE_HOME}/.claude/CLAUDE.md" ]
    [ -e "${FAKE_HOME}/.claude/CLAUDE.md" ]
    [ -L "${FAKE_HOME}/.claude/agents" ]
    [ -e "${FAKE_HOME}/.claude/agents" ]
    [ -L "${FAKE_HOME}/.claude/commands" ]
    [ -e "${FAKE_HOME}/.claude/commands" ]
    [ -d "${FAKE_HOME}/.claude/skills" ] && [ ! -L "${FAKE_HOME}/.claude/skills" ]
    [ -L "${FAKE_HOME}/.claude/skills/telegram" ]
    [ -e "${FAKE_HOME}/.claude/skills/telegram" ]
    [ -L "${FAKE_HOME}/.claude/hooks" ]
    [ -e "${FAKE_HOME}/.claude/hooks" ]
    [ -L "${FAKE_HOME}/.claude/settings.json" ]
    [ -e "${FAKE_HOME}/.claude/settings.json" ]
    [ -L "${FAKE_HOME}/.claude/statusline-command.sh" ]
    [ -e "${FAKE_HOME}/.claude/statusline-command.sh" ]
    [ -L "${FAKE_HOME}/.claude/keybindings.json" ]
    [ -e "${FAKE_HOME}/.claude/keybindings.json" ]
    [ -L "${FAKE_HOME}/.claude/reference-docs" ]
    [ -e "${FAKE_HOME}/.claude/reference-docs" ]
    [ -L "${FAKE_HOME}/.claude/docs" ]
    [ -e "${FAKE_HOME}/.claude/docs" ]
    # #743: no marketplace symlink — Claude Code flags a marketplaces/ entry
    # that resolves outside ~/.claude/plugins as a corrupted installLocation.
    [ ! -e "${FAKE_HOME}/.claude/plugins/marketplaces/fx-claude-config" ]
}

@test "--core removes the marketplace symlink an older install planted (#743)" {
    REPO_ROOT="$(cd "${BATS_TEST_DIRNAME}/.." && pwd)"
    mkdir -p "${FAKE_HOME}/.claude/plugins/marketplaces"
    ln -s "${REPO_ROOT}" "${FAKE_HOME}/.claude/plugins/marketplaces/fx-claude-config"
    # An unrelated entry of the same name is not ours to touch.
    mkdir -p "${FAKE_HOME}/.claude/plugins/marketplaces/other-market"
    _run_install --core
    [ "$status" -eq 0 ]
    [ ! -L "${FAKE_HOME}/.claude/plugins/marketplaces/fx-claude-config" ]
    [ -d "${FAKE_HOME}/.claude/plugins/marketplaces/other-market" ]
}

@test "--core leaves a foreign marketplaces/fx-claude-config alone (#743)" {
    mkdir -p "${FAKE_HOME}/.claude/plugins/marketplaces/fx-claude-config"
    touch "${FAKE_HOME}/.claude/plugins/marketplaces/fx-claude-config/marker"
    _run_install --core
    [ "$status" -eq 0 ]
    [ -f "${FAKE_HOME}/.claude/plugins/marketplaces/fx-claude-config/marker" ]
}

@test "the template declares fx-claude-config as a directory marketplace under ~/Work (#743)" {
    # The tracked template is shared across machines, so its seed path is the
    # portable tilde form (Claude Code expands ~; it does not expand $HOME).
    run jq -r '.extraKnownMarketplaces["fx-claude-config"].source | "\(.source) \(.path)"' \
        "${BATS_TEST_DIRNAME}/../settings.template.json"
    [ "$status" -eq 0 ]
    [ "$output" = "directory ~/Work/claude-code-config" ]
}

@test "--core registers this checkout as the marketplace path in settings.json (#800)" {
    # The ~/Work seed is only right on one machine; the nix-managed Macs keep
    # the checkout under nix-install. --core writes the absolute SCRIPT_DIR into
    # the per-machine (gitignored) settings.json, which nix and install.sh seed
    # once and never overwrite.
    REPO_ROOT="$(cd "${BATS_TEST_DIRNAME}/.." && pwd)"
    [ -e "${REPO_ROOT}/settings.json" ] || SEEDED_SETTINGS=1
    _run_install --core
    [ "$status" -eq 0 ]
    run jq -r '.extraKnownMarketplaces["fx-claude-config"].source | "\(.source) \(.path)"' \
        "${REPO_ROOT}/settings.json"
    [ "$output" = "directory ${REPO_ROOT}" ]
    # Every other key survives the rewrite.
    run jq -e '.enabledPlugins["autonomous-sdlc@fx-claude-config"] == true' "${REPO_ROOT}/settings.json"
    [ "$status" -eq 0 ]
    # Idempotent: a second run reports it is already registered.
    _run_install --core
    [[ "$output" == *"already points at this checkout"* ]]
}

@test "--core --dry-run previews the marketplace registration and writes nothing (#800)" {
    REPO_ROOT="$(cd "${BATS_TEST_DIRNAME}/.." && pwd)"
    before="$(cat "${REPO_ROOT}/settings.json" 2>/dev/null || true)"
    _run_install --core --dry-run
    [ "$status" -eq 0 ]
    [[ "$output" == *"[dry-run]"*"fx-claude-config"*"${REPO_ROOT}"* ]]
    after="$(cat "${REPO_ROOT}/settings.json" 2>/dev/null || true)"
    [ "$before" = "$after" ]
}

@test "--core links AGENTS.md into ~/.codex for Codex" {
    # Codex reads its global instructions from ~/.codex/AGENTS.md. The file is
    # the Codex counterpart of CLAUDE.md and lives in this repo so one source
    # serves every machine, including Linux hosts where nix-install cannot run.
    _run_install --core
    [ "$status" -eq 0 ]
    [ -L "${FAKE_HOME}/.codex/AGENTS.md" ]
    # The link must resolve to this repo's AGENTS.md, not merely exist.
    # SCRIPT_DIR is cd+pwd-resolved, so compare against the resolved repo root
    # rather than the unnormalized "${BATS_TEST_DIRNAME}/.." spelling.
    repo_root="$(cd "${BATS_TEST_DIRNAME}/.." && pwd)"
    [ "$(readlink "${FAKE_HOME}/.codex/AGENTS.md")" = "${repo_root}/AGENTS.md" ]
    [ -f "${FAKE_HOME}/.codex/AGENTS.md" ]
}

@test "--core is idempotent for the Codex link" {
    _run_install --core
    [ "$status" -eq 0 ]
    _run_install --core
    [ "$status" -eq 0 ]
    [ -L "${FAKE_HOME}/.codex/AGENTS.md" ]
}

@test "--core stamps the repo root with the primary-root marker (#630/#642)" {
    # sdlc repair's is_allowed_root trusts a non-$HOME repo root only when this
    # marker is present; --core must leave it behind or that branch is
    # unreachable in practice. Cleaned up by teardown().
    _run_install --core
    [ "$status" -eq 0 ]
    [ -f "${BATS_TEST_DIRNAME}/../.sdlc-primary-root" ]
}

@test "--core --dry-run does not stamp the primary-root marker" {
    _run_install --core --dry-run
    [ "$status" -eq 0 ]
    [ ! -f "${BATS_TEST_DIRNAME}/../.sdlc-primary-root" ]
}

@test "--core is idempotent on second run" {
    _run_install --core
    [ "$status" -eq 0 ]
    # Snapshot inodes / link targets after the first run.
    before="$(find "${FAKE_HOME}/.claude" -maxdepth 3 | LC_ALL=C sort)"
    _run_install --core
    [ "$status" -eq 0 ]
    after="$(find "${FAKE_HOME}/.claude" -maxdepth 3 | LC_ALL=C sort)"
    [ "$before" = "$after" ]
}

# ─── --core build adapters on PATH (Story 21.3-001) ──────────────────

@test "--core symlinks the build adapters onto PATH" {
    _run_install --core
    [ "$status" -eq 0 ]
    # The harness registry dispatches the workers by bare name, so the adapters
    # must resolve on PATH — the installer mirrors them into ~/.local/bin (where
    # uv places sdlc), which under the test HOME is $FAKE_HOME/.local/bin.
    local repo codex qwen opencode
    repo="$(cd "${BATS_TEST_DIRNAME}/.." && pwd)"
    codex="${FAKE_HOME}/.local/bin/codex-build-adapter.sh"
    qwen="${FAKE_HOME}/.local/bin/qwen-build-adapter.sh"
    opencode="${FAKE_HOME}/.local/bin/opencode-build-adapter.sh"
    [ -L "$codex" ]
    [ -L "$qwen" ]
    [ -L "$opencode" ]
    [ "$(readlink "$codex")" = "${repo}/scripts/codex-build-adapter.sh" ]
    [ "$(readlink "$qwen")"  = "${repo}/scripts/qwen-build-adapter.sh" ]
    [ "$(readlink "$opencode")" = "${repo}/scripts/opencode-build-adapter.sh" ]
    # Symlinks resolve to executable regular files.
    [ -x "$codex" ]
    [ -x "$qwen" ]
    [ -x "$opencode" ]
}

@test "--core adapter symlinks are idempotent" {
    _run_install --core
    [ "$status" -eq 0 ]
    local codex qwen opencode before_codex before_qwen before_opencode
    codex="${FAKE_HOME}/.local/bin/codex-build-adapter.sh"
    qwen="${FAKE_HOME}/.local/bin/qwen-build-adapter.sh"
    opencode="${FAKE_HOME}/.local/bin/opencode-build-adapter.sh"
    before_codex="$(readlink "$codex")"
    before_qwen="$(readlink "$qwen")"
    before_opencode="$(readlink "$opencode")"
    _run_install --core
    [ "$status" -eq 0 ]
    [ -L "$codex" ]
    [ -L "$qwen" ]
    [ -L "$opencode" ]
    [ "$(readlink "$codex")" = "$before_codex" ]
    [ "$(readlink "$qwen")"  = "$before_qwen" ]
    [ "$(readlink "$opencode")" = "$before_opencode" ]
}

@test "--core warns when the bin dir is not on PATH" {
    # The randomized $FAKE_HOME/.local/bin is never on the inherited PATH, so the
    # installer must emit the actionable "add it to PATH" warning with the exact
    # export line.
    _run_install --core
    [ "$status" -eq 0 ]
    [[ "$output" == *"is not on your PATH"* ]]
    [[ "$output" == *"export PATH=\"${FAKE_HOME}/.local/bin:"* ]]
}

@test "--core (no other flag) skips tools, mcp, shell" {
    _run_install --core
    [ "$status" -eq 0 ]
    # MCP file must not be created when --mcp is not selected.
    [ ! -e "${FAKE_HOME}/.claude.json" ]
    # shellrc files must not be touched.
    [ ! -e "${FAKE_HOME}/.zshrc" ]
    [ ! -e "${FAKE_HOME}/.bashrc" ]
}

# ─── --tools ─────────────────────────────────────────────────────────

@test "--tools --dry-run previews homebrew/apt actions without running them" {
    _run_install --tools --dry-run
    [ "$status" -eq 0 ]
    # Expect dry-run output to reference at least one package manager
    # (brew/apt) or a fallback warning when neither is present.
    [[ "$output" == *"brew"* || "$output" == *"apt"* || "$output" == *"Homebrew"* || "$output" == *"pacman"* ]]
    # No real install should have happened; the marker file used by the
    # tools module to track yazi config must be absent.
    [ ! -e "${FAKE_HOME}/.config/yazi/yazi.toml" ]
    [ ! -e "${FAKE_HOME}/.config/yazi/init.lua" ]
}

@test "--tools --dry-run does not create yazi config files" {
    _run_install --tools --dry-run
    [ "$status" -eq 0 ]
    [ ! -e "${FAKE_HOME}/.config" ]
}

# ─── --mcp ───────────────────────────────────────────────────────────

@test "--mcp --dry-run previews the jq merge" {
    _run_install --mcp --dry-run
    [ "$status" -eq 0 ]
    # Output references MCP / jq / config.template merge intent
    [[ "$output" == *"MCP"* || "$output" == *"mcp"* ]]
    # No claude.json should have been created.
    [ ! -e "${FAKE_HOME}/.claude.json" ]
}

@test "--mcp creates ~/.claude.json from template" {
    _run_install --mcp
    [ "$status" -eq 0 ]
    [ -f "${FAKE_HOME}/.claude.json" ]
    # File must be valid JSON
    run jq -e '.mcpServers' "${FAKE_HOME}/.claude.json"
    [ "$status" -eq 0 ]
}

@test "--mcp declares the shared memory server over HTTP" {
    # The agent-memory endpoint (tailnet-only, ADR-0006 there) is an HTTP MCP
    # server: no command, a URL. OAuth tokens stay in Claude Code's own store.
    _run_install --mcp
    [ "$status" -eq 0 ]
    run jq -r '.mcpServers.memory.type' "${FAKE_HOME}/.claude.json"
    [ "$output" = "http" ]
    run jq -r '.mcpServers.memory.url' "${FAKE_HOME}/.claude.json"
    [ "$output" = "https://hermes-agent.tailac3c7a.ts.net/mcp" ]
    run jq -e '.mcpServers.memory | has("command") | not' "${FAKE_HOME}/.claude.json"
    [ "$status" -eq 0 ]
}

@test "--mcp is idempotent" {
    _run_install --mcp
    [ "$status" -eq 0 ]
    before="$(cat "${FAKE_HOME}/.claude.json")"
    _run_install --mcp
    [ "$status" -eq 0 ]
    after="$(cat "${FAKE_HOME}/.claude.json")"
    [ "$before" = "$after" ]
}

# ─── --shell ─────────────────────────────────────────────────────────

@test "--shell --dry-run previews zshrc/bashrc appends" {
    _run_install --shell --dry-run
    [ "$status" -eq 0 ]
    [[ "$output" == *"dev()"* || "$output" == *"y()"* || "$output" == *"zshrc"* || "$output" == *"bashrc"* ]]
    # No shellrc must have been created.
    [ ! -e "${FAKE_HOME}/.zshrc" ]
    [ ! -e "${FAKE_HOME}/.bashrc" ]
}

@test "--shell appends dev() and y() to ~/.zshrc" {
    touch "${FAKE_HOME}/.zshrc"
    # Pin zsh: on Linux with a bash $SHELL, --shell targets ~/.bashrc instead.
    SHELL=/bin/zsh _run_install --shell
    [ "$status" -eq 0 ]
    run grep -q 'function dev()' "${FAKE_HOME}/.zshrc"
    [ "$status" -eq 0 ]
    run grep -q 'function y()' "${FAKE_HOME}/.zshrc"
    [ "$status" -eq 0 ]
}

@test "--shell is idempotent" {
    touch "${FAKE_HOME}/.zshrc"
    SHELL=/bin/zsh _run_install --shell
    [ "$status" -eq 0 ]
    before="$(cat "${FAKE_HOME}/.zshrc")"
    SHELL=/bin/zsh _run_install --shell
    [ "$status" -eq 0 ]
    after="$(cat "${FAKE_HOME}/.zshrc")"
    [ "$before" = "$after" ]
}

# ─── --all ───────────────────────────────────────────────────────────

@test "--all --dry-run exercises every mode and exits 0" {
    _run_install --all --dry-run
    [ "$status" -eq 0 ]
    # Every mode's marker phrase appears at least once.
    [[ "$output" == *"core"* ]]
    [[ "$output" == *"tools"* || "$output" == *"Tools"* ]]
    [[ "$output" == *"MCP"* || "$output" == *"mcp"* ]]
    [[ "$output" == *"shell"* || "$output" == *"Shell"* ]]
    # No real changes
    [ ! -e "${FAKE_HOME}/.claude" ]
    [ ! -e "${FAKE_HOME}/.claude.json" ]
}

@test "--all dry-run output equals union of per-mode dry-runs for ln + jq" {
    _run_install --all --dry-run
    [ "$status" -eq 0 ]
    all_ln="$(printf '%s\n' "$output" | grep '\[dry-run\] ln -s' | grep -vc '/\.claude/skills/')"
    # 14 = the --core symlink set (tools/shell modes create no symlinks).
    [ "$all_ln" -eq 14 ]
}

# ─── Backward-compat flags ───────────────────────────────────────────

@test "--skip-mcp emits deprecation warning" {
    _run_install --skip-mcp --dry-run
    [ "$status" -eq 0 ]
    [[ "$output" == *"deprecat"* || "$output" == *"DEPRECAT"* ]]
}

@test "--skip-mcp is equivalent to --core --tools --shell (dry-run)" {
    _run_install --skip-mcp --dry-run
    [ "$status" -eq 0 ]
    out_legacy="$output"
    _run_install --core --tools --shell --dry-run
    [ "$status" -eq 0 ]
    out_new="$output"
    # Both should perform the same number of ln operations (14 core)
    # and neither should attempt the MCP jq merge.
    legacy_ln="$(printf '%s\n' "$out_legacy" | grep '\[dry-run\] ln -s' | grep -vc '/\.claude/skills/')"
    new_ln="$(printf '%s\n'    "$out_new"    | grep '\[dry-run\] ln -s' | grep -vc '/\.claude/skills/')"
    [ "$legacy_ln" -eq 14 ]
    [ "$new_ln" -eq 14 ]
    # Neither should mention writing to ~/.claude.json
    [[ "$out_legacy" != *"Merged MCP"* ]]
    [[ "$out_new" != *"Merged MCP"* ]]
}

@test "--skip-tools emits deprecation warning" {
    _run_install --skip-tools --dry-run
    [ "$status" -eq 0 ]
    [[ "$output" == *"deprecat"* || "$output" == *"DEPRECAT"* ]]
}

@test "--skip-tools is equivalent to --core --mcp --shell (dry-run)" {
    _run_install --skip-tools --dry-run
    [ "$status" -eq 0 ]
    out_legacy="$output"
    _run_install --core --mcp --shell --dry-run
    [ "$status" -eq 0 ]
    out_new="$output"
    legacy_ln="$(printf '%s\n' "$out_legacy" | grep '\[dry-run\] ln -s' | grep -vc '/\.claude/skills/')"
    new_ln="$(printf '%s\n'    "$out_new"    | grep '\[dry-run\] ln -s' | grep -vc '/\.claude/skills/')"
    [ "$legacy_ln" -eq 14 ]
    [ "$new_ln" -eq 14 ]
}

# ─── --uninstall ─────────────────────────────────────────────────────

@test "--uninstall removes symlinks created by --core" {
    _run_install --core
    [ "$status" -eq 0 ]
    [ -L "${FAKE_HOME}/.claude/CLAUDE.md" ]
    _run_install --uninstall
    [ "$status" -eq 0 ]
    [ ! -L "${FAKE_HOME}/.claude/CLAUDE.md" ]
    [ ! -L "${FAKE_HOME}/.claude/agents" ]
    [ ! -L "${FAKE_HOME}/.claude/skills/telegram" ]
}

@test "--core keeps foreign skills and links repo skills per entry (#694)" {
    local sk="${FAKE_HOME}/.claude/skills"
    mkdir -p "$sk/foreign-real" "$sk/synced" "${FAKE_HOME}/elsewhere/other"
    ln -s "${FAKE_HOME}/elsewhere/other" "$sk/foreign-link"
    _run_install --core
    [ "$status" -eq 0 ]
    [ -d "$sk" ] && [ ! -L "$sk" ]
    [ -d "$sk/foreign-real" ] && [ ! -L "$sk/foreign-real" ]
    [ -d "$sk/synced" ] && [ ! -L "$sk/synced" ]
    [ "$(readlink "$sk/foreign-link")" = "${FAKE_HOME}/elsewhere/other" ]
    for d in "${BATS_TEST_DIRNAME}"/../skills/*/; do
        n="$(basename "$d")"
        case "$n" in synced) continue ;; esac
        # A symlink in the clone's skills/ is a pre-4.5 leftover into the
        # Omarchy tree, owned by link_distro_skills, not a repo skill.
        [ -L "${d%/}" ] && continue
        [ -L "$sk/$n" ]
    done
    # Nothing was moved to the backup dir, and the clone is not written into.
    [ ! -e "${FAKE_HOME}/.claude/backups" ]
    [ ! -e "${BATS_TEST_DIRNAME}/../skills/foreign-real" ]
    # Re-run is a no-op.
    _run_install --core
    [ "$status" -eq 0 ]
    [ ! -e "${FAKE_HOME}/.claude/backups" ]
}

@test "--core migrates a legacy directory-level skills symlink (#694)" {
    mkdir -p "${FAKE_HOME}/.claude"
    ln -s "$(cd "${BATS_TEST_DIRNAME}/.." && pwd)/skills" "${FAKE_HOME}/.claude/skills"
    _run_install --core
    [ "$status" -eq 0 ]
    [ ! -L "${FAKE_HOME}/.claude/skills" ]
    [ -L "${FAKE_HOME}/.claude/skills/telegram" ]
}

@test "--uninstall removes only repo skill links and keeps foreign skills (#694)" {
    mkdir -p "${FAKE_HOME}/.claude/skills/foreign-real"
    _run_install --core
    [ "$status" -eq 0 ]
    _run_install --uninstall
    [ "$status" -eq 0 ]
    [ -d "${FAKE_HOME}/.claude/skills/foreign-real" ]
    [ ! -L "${FAKE_HOME}/.claude/skills/telegram" ]
}

# Omarchy ships its agent skills under $OMARCHY_PATH/default/agents/skills.
# --core links them like repo skills; OMARCHY_PATH points the tests at a fake
# tree so they run the same on a Mac runner and on an Omarchy laptop.
_make_fake_omarchy() {
    FAKE_OMARCHY="${FAKE_HOME}/omarchy-tree"
    local s
    for s in omarchy omarchy-app diagnose-crash; do
        mkdir -p "$FAKE_OMARCHY/default/agents/skills/$s"
        echo "# $s" > "$FAKE_OMARCHY/default/agents/skills/$s/SKILL.md"
    done
}

_run_install_omarchy() {
    run env HOME="${FAKE_HOME}" OMARCHY_PATH="${FAKE_OMARCHY}" CLAUDE_CONFIG_NO_ENV=1 bash "${INSTALL}" "$@"
}

@test "--core links the Omarchy-shipped skills from OMARCHY_PATH" {
    _make_fake_omarchy
    _run_install_omarchy --core
    [ "$status" -eq 0 ]
    local s
    for s in omarchy omarchy-app diagnose-crash; do
        [ "$(readlink "${FAKE_HOME}/.claude/skills/$s")" = "$FAKE_OMARCHY/default/agents/skills/$s" ]
    done
    [ ! -e "${FAKE_HOME}/.claude/backups" ]
    # Re-run is a no-op.
    _run_install_omarchy --core
    [ "$status" -eq 0 ]
    [ ! -e "${FAKE_HOME}/.claude/backups" ]
}

@test "--core links no Omarchy skills where no Omarchy tree exists" {
    FAKE_OMARCHY="${FAKE_HOME}/no-such-tree"
    _run_install_omarchy --core
    [ "$status" -eq 0 ]
    [ ! -e "${FAKE_HOME}/.claude/skills/omarchy" ]
    [ ! -L "${FAKE_HOME}/.claude/skills/omarchy" ]
    [[ "$output" != *"Omarchy skill"* ]]
}

@test "--core leaves a real directory in an Omarchy skill's place alone" {
    _make_fake_omarchy
    mkdir -p "${FAKE_HOME}/.claude/skills/omarchy"
    echo "mine" > "${FAKE_HOME}/.claude/skills/omarchy/SKILL.md"
    _run_install_omarchy --core
    [ "$status" -eq 0 ]
    [ -d "${FAKE_HOME}/.claude/skills/omarchy" ] && [ ! -L "${FAKE_HOME}/.claude/skills/omarchy" ]
    [ "$(cat "${FAKE_HOME}/.claude/skills/omarchy/SKILL.md")" = "mine" ]
    [[ "$output" == *"Skipping Omarchy skill omarchy"* ]]
    [ -L "${FAKE_HOME}/.claude/skills/diagnose-crash" ]
    [ ! -e "${FAKE_HOME}/.claude/backups" ]
}

@test "--core --dry-run previews Omarchy skill links and creates nothing" {
    _make_fake_omarchy
    _run_install_omarchy --core --dry-run
    [ "$status" -eq 0 ]
    [[ "$output" == *"[dry-run] ln -s"*"/.claude/skills/omarchy"* ]]
    [[ "$output" == *"[dry-run] ln -s"*"/.claude/skills/diagnose-crash"* ]]
    [ ! -e "${FAKE_HOME}/.claude" ]
}

@test "--uninstall removes the Omarchy skill links it created and keeps foreign skills" {
    _make_fake_omarchy
    mkdir -p "${FAKE_HOME}/.claude/skills/foreign-real"
    _run_install_omarchy --core
    [ "$status" -eq 0 ]
    [ -L "${FAKE_HOME}/.claude/skills/omarchy" ]
    _run_install_omarchy --uninstall
    [ "$status" -eq 0 ]
    [ ! -L "${FAKE_HOME}/.claude/skills/omarchy" ]
    [ ! -L "${FAKE_HOME}/.claude/skills/diagnose-crash" ]
    [ ! -L "${FAKE_HOME}/.claude/skills/omarchy-app" ]
    [ -d "${FAKE_HOME}/.claude/skills/foreign-real" ]
}

@test "--core skips a clone-side leftover link into the Omarchy tree (#694)" {
    _make_fake_omarchy
    # Pre-4.5 installs dropped symlinks to the shipped skills into the clone's
    # skills/ dir. They must not be re-linked under their leftover name.
    ln -s "$FAKE_OMARCHY/default/agents/skills/omarchy" "${BATS_TEST_DIRNAME}/../skills/zz-leftover-test"
    _run_install_omarchy --core
    rm -f "${BATS_TEST_DIRNAME}/../skills/zz-leftover-test"
    [ "$status" -eq 0 ]
    [ ! -e "${FAKE_HOME}/.claude/skills/zz-leftover-test" ]
    [ ! -L "${FAKE_HOME}/.claude/skills/zz-leftover-test" ]
    [ -L "${FAKE_HOME}/.claude/skills/omarchy" ]
}

# machines/<host>/CLAUDE.md → $HOME/Work/CLAUDE.md. CLAUDE_MACHINE_NAME stands in
# for the hostname; machines/omarchy-xps13 is the one directory the repo ships.
_run_install_machine() {
    local name="$1"; shift
    run env HOME="${FAKE_HOME}" CLAUDE_MACHINE_NAME="$name" CLAUDE_CONFIG_NO_ENV=1 bash "${INSTALL}" "$@"
}

@test "--core links machines/<host>/CLAUDE.md into ~/Work when both exist" {
    mkdir -p "${FAKE_HOME}/Work"
    _run_install_machine omarchy-xps13 --core
    [ "$status" -eq 0 ]
    [ "$(readlink "${FAKE_HOME}/Work/CLAUDE.md")" = "$(cd "${BATS_TEST_DIRNAME}/.." && pwd)/machines/omarchy-xps13/CLAUDE.md" ]
    [ ! -e "${FAKE_HOME}/.claude/backups" ]
    _run_install_machine omarchy-xps13 --core
    [ "$status" -eq 0 ]
    [ ! -e "${FAKE_HOME}/.claude/backups" ]
}

@test "--core links no machine CLAUDE.md for a host the repo has no directory for" {
    mkdir -p "${FAKE_HOME}/Work"
    _run_install_machine no-such-host --core
    [ "$status" -eq 0 ]
    [ ! -e "${FAKE_HOME}/Work/CLAUDE.md" ]
    [ ! -L "${FAKE_HOME}/Work/CLAUDE.md" ]
}

@test "--core skips the machine CLAUDE.md when ~/Work does not exist" {
    _run_install_machine omarchy-xps13 --core
    [ "$status" -eq 0 ]
    [ ! -e "${FAKE_HOME}/Work" ]
    [[ "$output" == *"Skipping machine CLAUDE.md"* ]]
}

@test "--core --dry-run previews the machine CLAUDE.md link and creates nothing" {
    mkdir -p "${FAKE_HOME}/Work"
    _run_install_machine omarchy-xps13 --core --dry-run
    [ "$status" -eq 0 ]
    [[ "$output" == *"[dry-run] ln -s"*"/Work/CLAUDE.md"* ]]
    [ ! -e "${FAKE_HOME}/Work/CLAUDE.md" ]
}

@test "--uninstall removes the machine CLAUDE.md link it created" {
    mkdir -p "${FAKE_HOME}/Work"
    _run_install_machine omarchy-xps13 --core
    [ "$status" -eq 0 ]
    [ -L "${FAKE_HOME}/Work/CLAUDE.md" ]
    _run_install_machine omarchy-xps13 --uninstall
    [ "$status" -eq 0 ]
    [ ! -L "${FAKE_HOME}/Work/CLAUDE.md" ]
    [ -d "${FAKE_HOME}/Work" ]
}

@test "--uninstall leaves a hand-written ~/Work/CLAUDE.md alone" {
    mkdir -p "${FAKE_HOME}/Work"
    echo "hand written" > "${FAKE_HOME}/Work/CLAUDE.md"
    _run_install_machine omarchy-xps13 --uninstall
    [ "$status" -eq 0 ]
    [ "$(cat "${FAKE_HOME}/Work/CLAUDE.md")" = "hand written" ]
}

@test "--uninstall removes the Codex AGENTS.md link" {
    _run_install --core
    [ "$status" -eq 0 ]
    [ -L "${FAKE_HOME}/.codex/AGENTS.md" ]
    _run_install --uninstall
    [ "$status" -eq 0 ]
    [ ! -L "${FAKE_HOME}/.codex/AGENTS.md" ]
}

@test "--uninstall leaves an unrelated ~/.codex/AGENTS.md alone" {
    # remove_symlink only unlinks a link pointing at our own source, so a
    # hand-written AGENTS.md must survive an uninstall.
    mkdir -p "${FAKE_HOME}/.codex"
    echo "hand written" > "${FAKE_HOME}/.codex/AGENTS.md"
    _run_install --uninstall
    [ "$status" -eq 0 ]
    [ -f "${FAKE_HOME}/.codex/AGENTS.md" ]
    [ "$(cat "${FAKE_HOME}/.codex/AGENTS.md")" = "hand written" ]
}

@test "--uninstall removes the adapter symlinks" {
    _run_install --core
    [ "$status" -eq 0 ]
    [ -L "${FAKE_HOME}/.local/bin/codex-build-adapter.sh" ]
    [ -L "${FAKE_HOME}/.local/bin/qwen-build-adapter.sh" ]
    [ -L "${FAKE_HOME}/.local/bin/opencode-build-adapter.sh" ]
    _run_install --uninstall
    [ "$status" -eq 0 ]
    [ ! -L "${FAKE_HOME}/.local/bin/codex-build-adapter.sh" ]
    [ ! -L "${FAKE_HOME}/.local/bin/qwen-build-adapter.sh" ]
    [ ! -L "${FAKE_HOME}/.local/bin/opencode-build-adapter.sh" ]
}

# ─── Dry-run drift fix (the Codex regression) ────────────────────────

@test "--core --dry-run does NOT print 'Created ~/.claude' when dir is absent" {
    [ ! -e "${FAKE_HOME}/.claude" ]
    _run_install --core --dry-run
    [ "$status" -eq 0 ]
    # The legacy bug printed "Created ~/.claude" during dry-run even though no
    # directory was actually created. The fix routes mkdir through the same
    # dry-run guard as everything else, so the user-facing message must be
    # absent (or clearly tagged [dry-run]) when nothing actually happened.
    if [[ "$output" == *"Created ${FAKE_HOME}/.claude"* ]]; then
        # If the line appears it MUST be tagged as a preview.
        [[ "$output" == *"[dry-run]"*"${FAKE_HOME}/.claude"* ]]
    fi
    # Belt-and-braces: the directory itself was not created.
    [ ! -e "${FAKE_HOME}/.claude" ]
}

@test "--core leaves a real skill dir that collides with a repo skill untouched (#694)" {
    local sk="${FAKE_HOME}/.claude/skills"
    mkdir -p "$sk/telegram"
    echo mine > "$sk/telegram/SKILL.md"
    _run_install --core
    [ "$status" -eq 0 ]
    [[ "$output" == *"Skipping skill telegram"* ]]
    [ ! -L "$sk/telegram" ]
    [ "$(cat "$sk/telegram/SKILL.md")" = "mine" ]
    [ -L "$sk/create-skill" ]
}

@test "--core ends with a WARN listing blocked skills and the replace command (35.2-017)" {
    local sk="${FAKE_HOME}/.claude/skills"
    mkdir -p "$sk/telegram" "$sk/demo" "$sk/foreign-real"
    _run_install --core
    [ "$status" -eq 0 ]
    [ -d "$sk/telegram" ] && [ ! -L "$sk/telegram" ]
    [ -d "$sk/demo" ] && [ ! -L "$sk/demo" ]
    last="$(printf '%s\n' "$output" | tail -n 1)"
    [[ "$last" == *"⚠"* ]]
    [[ "$last" == *"demo"* ]]
    [[ "$last" == *"telegram"* ]]
    [[ "$last" == *"--replace-stale-skills"* ]]
    [[ "$last" != *"foreign-real"* ]]
}

@test "--core prints no blocked-skills WARN when nothing blocks a link (35.2-017)" {
    _run_install --core
    [ "$status" -eq 0 ]
    [[ "$output" != *"--replace-stale-skills"* ]]
}

@test "--core --replace-stale-skills moves a blocking dir aside then links it (35.2-017)" {
    local sk="${FAKE_HOME}/.claude/skills"
    mkdir -p "$sk/telegram" "$sk/foreign-real"
    echo mine > "$sk/telegram/SKILL.md"
    echo theirs > "$sk/foreign-real/SKILL.md"
    _run_install --core --replace-stale-skills
    [ "$status" -eq 0 ]
    [ -L "$sk/telegram" ]
    [ "$(readlink "$sk/telegram")" = "$(cd "${BATS_TEST_DIRNAME}/.." && pwd)/skills/telegram" ]
    moved=( "$sk"/.replaced-*/telegram )
    [ "${#moved[@]}" -eq 1 ]
    [ "$(cat "${moved[0]}/SKILL.md")" = "mine" ]
    # The foreign skill is never moved.
    [ "$(cat "$sk/foreign-real/SKILL.md")" = "theirs" ]
    [ ! -e "$sk"/.replaced-*/foreign-real ]
    [[ "$output" != *"Skipping skill"* ]]
}

@test "--core --replace-stale-skills --dry-run changes nothing (35.2-017)" {
    local sk="${FAKE_HOME}/.claude/skills"
    mkdir -p "$sk/telegram"
    _run_install --core --replace-stale-skills --dry-run
    [ "$status" -eq 0 ]
    [[ "$output" == *"[dry-run] mv $sk/telegram $sk/.replaced-"* ]]
    [ -d "$sk/telegram" ] && [ ! -L "$sk/telegram" ]
    ! compgen -G "$sk/.replaced-*" >/dev/null
    [ ! -e "${FAKE_HOME}/.claude/backups" ]
}

# A ~/.claude/skills symlink into another clone (35.2-019): its "stale" skills
# are that clone's tracked files, so nothing may be moved or linked beneath it.
_symlink_skills_to_other_clone() {
    OTHER_SKILLS="${FAKE_HOME}/projects/other-clone/skills"
    mkdir -p "$OTHER_SKILLS/telegram" "$OTHER_SKILLS/synced" "${FAKE_HOME}/.claude"
    echo tracked > "$OTHER_SKILLS/telegram/SKILL.md"
    ln -s "$OTHER_SKILLS" "${FAKE_HOME}/.claude/skills"
}

@test "--core --replace-stale-skills writes nothing behind a skills symlink (35.2-019)" {
    _symlink_skills_to_other_clone
    _run_install --core --replace-stale-skills
    [ "$status" -eq 0 ]
    [ "$(readlink "${FAKE_HOME}/.claude/skills")" = "$OTHER_SKILLS" ]
    [ -d "$OTHER_SKILLS/telegram" ] && [ ! -L "$OTHER_SKILLS/telegram" ]
    [ "$(cat "$OTHER_SKILLS/telegram/SKILL.md")" = "tracked" ]
    [ -z "$(compgen -G "$OTHER_SKILLS/.replaced-*")" ]
    [ -z "$(find "$OTHER_SKILLS" -type l)" ]
    [[ "$output" != *"Moved stale skill"* ]]
    last="$(printf '%s\n' "$output" | tail -n 1)"
    [[ "$last" == *"⚠"* ]]
    [[ "$last" == *"symlink to $OTHER_SKILLS"* ]]
    [[ "$last" == *"synced/"* ]]
}

@test "--core names the skills symlink, not stale copies, in its summary (35.2-019)" {
    _symlink_skills_to_other_clone
    _run_install --core
    [ "$status" -eq 0 ]
    [ -z "$(find "$OTHER_SKILLS" -type l)" ]
    last="$(printf '%s\n' "$output" | tail -n 1)"
    [[ "$last" == *"symlink to $OTHER_SKILLS"* ]]
    [[ "$last" == *"telegram"* ]]
    [[ "$last" != *"Stale skill copies"* ]]
}

@test "--core --replace-stale-skills --dry-run previews nothing behind a skills symlink (35.2-019)" {
    _symlink_skills_to_other_clone
    _run_install --core --replace-stale-skills --dry-run
    [ "$status" -eq 0 ]
    [ -z "$(printf '%s\n' "$output" | grep -F "${FAKE_HOME}/.claude/skills/" | grep -F '[dry-run]')" ]
    [[ "$output" != *"[dry-run] rm ${FAKE_HOME}/.claude/skills"* ]]
}

@test "--core --replace-stale-skills leaves a dangling skills symlink alone (35.2-019)" {
    mkdir -p "${FAKE_HOME}/.claude"
    ln -s "${FAKE_HOME}/gone/skills" "${FAKE_HOME}/.claude/skills"
    _run_install --core --replace-stale-skills
    [ "$status" -eq 0 ]
    [ "$(readlink "${FAKE_HOME}/.claude/skills")" = "${FAKE_HOME}/gone/skills" ]
    [ ! -e "${FAKE_HOME}/gone" ]
    last="$(printf '%s\n' "$output" | tail -n 1)"
    [[ "$last" == *"symlink to ${FAKE_HOME}/gone/skills"* ]]
}

@test "--help documents --replace-stale-skills (35.2-017)" {
    _run_install --help
    [[ "$output" == *"--replace-stale-skills"* ]]
}

@test "--core seeds settings.json from the template in a fresh clone (#693)" {
    CLONE="$(mktemp -d)"
    git -C "${BATS_TEST_DIRNAME}/.." ls-files -z | (cd "${BATS_TEST_DIRNAME}/.." && xargs -0 -I{} cp --parents -P {} "${CLONE}" 2>/dev/null) || true
    rm -f "${CLONE}/settings.json"
    run env HOME="${FAKE_HOME}" CLAUDE_CONFIG_NO_ENV=1 bash "${CLONE}/install.sh" --core
    [ "$status" -eq 0 ]
    [ -e "${FAKE_HOME}/.claude/settings.json" ]
    jq -e . "${FAKE_HOME}/.claude/settings.json" >/dev/null
    rm -rf "${CLONE}"
}

@test "--core never overwrites an existing settings.json (#693)" {
    CLONE="$(mktemp -d)"
    git -C "${BATS_TEST_DIRNAME}/.." ls-files -z | (cd "${BATS_TEST_DIRNAME}/.." && xargs -0 -I{} cp --parents -P {} "${CLONE}" 2>/dev/null) || true
    echo '{"sentinel": true}' > "${CLONE}/settings.json"
    for _ in 1 2; do
        run env HOME="${FAKE_HOME}" CLAUDE_CONFIG_NO_ENV=1 bash "${CLONE}/install.sh" --core
        [ "$status" -eq 0 ]
    done
    [ "$(jq -r .sentinel "${CLONE}/settings.json")" = "true" ]
    rm -rf "${CLONE}"
}

@test "--core --dry-run announces seeding and creates nothing (#693)" {
    CLONE="$(mktemp -d)"
    git -C "${BATS_TEST_DIRNAME}/.." ls-files -z | (cd "${BATS_TEST_DIRNAME}/.." && xargs -0 -I{} cp --parents -P {} "${CLONE}" 2>/dev/null) || true
    rm -f "${CLONE}/settings.json"
    run env HOME="${FAKE_HOME}" CLAUDE_CONFIG_NO_ENV=1 bash "${CLONE}/install.sh" --core --dry-run
    [ "$status" -eq 0 ]
    [[ "$output" == *"cp"*"settings.template.json"* ]]
    [ ! -e "${CLONE}/settings.json" ]
    rm -rf "${CLONE}"
}

@test "create_symlink warns when the source does not exist (#693)" {
    run env SCRIPT_DIR="${BATS_TEST_DIRNAME}/.." CLAUDE_DIR="${FAKE_HOME}/.claude" DRY_RUN=false \
        BACKUP_DIR="${FAKE_HOME}/bk" bash -c '
        source "$SCRIPT_DIR/install/common.sh"
        mkdir -p "$CLAUDE_DIR"
        create_symlink "$CLAUDE_DIR/missing-src" "$CLAUDE_DIR/link"'
    [ "$status" -eq 0 ]
    [[ "$output" == *"does not exist"*"dangle"* ]]
    [ -L "${FAKE_HOME}/.claude/link" ]
}

@test "create_symlink stays quiet when the source exists (#693)" {
    run env SCRIPT_DIR="${BATS_TEST_DIRNAME}/.." CLAUDE_DIR="${FAKE_HOME}/.claude" DRY_RUN=false \
        BACKUP_DIR="${FAKE_HOME}/bk" bash -c '
        source "$SCRIPT_DIR/install/common.sh"
        mkdir -p "$CLAUDE_DIR"
        : > "$CLAUDE_DIR/src"
        create_symlink "$CLAUDE_DIR/src" "$CLAUDE_DIR/link"'
    [ "$status" -eq 0 ]
    [[ "$output" != *"dangle"* ]]
}
