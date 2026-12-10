#!/bin/bash
# ABOUTME: Read-only evidence collector for the post-upgrade-check skill (Arch / Omarchy hosts).
# ABOUTME: Writes one text file per area into a run directory; never calls sudo, never changes state.

# No `set -e`: every probe is best-effort. A missing tool or a failing command
# becomes a note in the output, because a half-collected run is still useful
# and an aborted one is not.
set -uo pipefail

usage() {
    cat <<'USAGE'
Usage: collect.sh [--since "YYYY-MM-DD HH:MM"] [--out DIR]
       collect.sh --redact            (filter stdin, masking credentials)

Collects post-upgrade evidence without root and without changing anything.

  --since   Start of the upgrade window. Default: the start of the previous
            boot, so the window holds every package transaction made since
            the machine last came up on the old kernel.
  --out     Run directory. Default: a new timestamped directory under
            $PUC_STATE_DIR (default ~/.local/state/post-upgrade-check).

Environment: PUC_STATE_DIR, PUC_TIMEOUT (seconds per probe, default 20).
The last line printed is the run directory. Read INDEX.txt there first.
USAGE
}

# Mask anything that looks like a credential. Journal lines and unit command
# lines occasionally carry one, and the output is read into a model context.
redact() {
    sed -E \
        -e 's/(([Aa]uthorization|AUTHORIZATION)[=: ]+)([Bb]earer |[Bb]asic )?[^ ]+/\1[redacted]/g' \
        -e 's/(([A-Za-z0-9_-]*)(token|TOKEN|Token|secret|SECRET|Secret|passw(or)?d|PASSW(OR)?D|Passw(or)?d|passphrase|api[_-]?key|API[_-]?KEY)[A-Za-z0-9_-]*["'"'"']?[=:] *["'"'"']?)[^ "'"'"',;]+/\1[redacted]/g' \
        -e 's/((cryptdevice|resume|root)=)[^ ]+/\1[redacted]/g' \
        -e 's/(gh[pousr]_|glpat-|sk-|xox[abp]-)[A-Za-z0-9_-]{6,}/[redacted]/g'
}

SINCE=""
OUT=""
while [ $# -gt 0 ]; do
    case "$1" in
        -h | --help) usage; exit 0 ;;
        --redact) redact; exit 0 ;;
        --since) SINCE="${2:-}"; shift 2 || { usage >&2; exit 2; } ;;
        --out) OUT="${2:-}"; shift 2 || { usage >&2; exit 2; } ;;
        *) echo "collect.sh: unknown option: $1" >&2; usage >&2; exit 2 ;;
    esac
done

PROBE_TIMEOUT="${PUC_TIMEOUT:-20}"
STATE_DIR="${PUC_STATE_DIR:-${XDG_STATE_HOME:-$HOME/.local/state}/post-upgrade-check}"
KERNEL="$(uname -r 2>/dev/null || echo unknown)"

have() { command -v "$1" >/dev/null 2>&1; }

# Run a command with a time limit so one hung probe cannot stall the run.
t() {
    if have timeout; then timeout "$PROBE_TIMEOUT" "$@"; else "$@"; fi
}

# probe "label" cmd args... : print a heading, then the output or why there is none.
probe() {
    local label="$1" rc
    shift
    printf '\n### %s\n' "$label"
    if ! have "$1"; then
        printf '(%s: not installed)\n' "$1"
        return 0
    fi
    t "$@" 2>&1
    rc=$?
    if [ "$rc" -eq 124 ]; then
        printf '(timed out after %ss)\n' "$PROBE_TIMEOUT"
    elif [ "$rc" -ne 0 ]; then
        printf '(exit %s)\n' "$rc"
    fi
    return 0
}

# probe_none "label" cmd args... : for commands that exit non-zero when they
# have nothing to list (pacman -Qdtq, checkupdates, coredumpctl). Empty output
# reads as "none" instead of as a failed probe.
probe_none() {
    local label="$1" out
    shift
    printf '\n### %s\n' "$label"
    if ! have "$1"; then
        printf '(%s: not installed)\n' "$1"
        return 0
    fi
    out="$(t "$@" 2>&1)"
    if [ -n "$out" ]; then printf '%s\n' "$out"; else printf 'none\n'; fi
}

heading() { printf '\n### %s\n' "$1"; }

# Collapse the parts of a log line that differ between two occurrences of the
# same event (pids, addresses, counters) so identical events group together.
normalise() {
    sed -E 's/\[[0-9]+\]//g; s/0x[0-9a-fA-F]+/0xN/g; s/[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-9]/PCI/g; s/[0-9]{2,}/N/g'
}

# journal_lines <journalctl args...> : "identifier<TAB>message", one per entry.
journal_lines() {
    if have jq; then
        t journalctl "$@" --no-pager -o json 2>/dev/null |
            jq -r '[(.SYSLOG_IDENTIFIER // ._COMM // "?"), (.MESSAGE | tostring | .[0:180])] | @tsv' 2>/dev/null
    else
        t journalctl "$@" --no-pager -o short 2>/dev/null | cut -d' ' -f5- | cut -c1-190
    fi
}

grouped() { journal_lines "$@" | normalise | sort | uniq -c | sort -rn; }
as_set() { journal_lines "$@" | normalise | sort -u; }

need_journal() {
    if have journalctl; then return 0; fi
    printf '(journalctl: not installed)\n'
    return 1
}

# ---------------------------------------------------------------------------
# Window and run directory
# ---------------------------------------------------------------------------

if [ -z "$SINCE" ] && have journalctl; then
    SINCE="$(journalctl --list-boots --no-pager 2>/dev/null | awk '$1 == -1 { print $4 " " $5 }')"
fi
if [ -z "$SINCE" ]; then
    SINCE="$(date -d '2 days ago' '+%Y-%m-%d %H:%M:%S' 2>/dev/null || date '+%Y-%m-%d 00:00:00')"
fi
# pacman.log stamps look like [2026-12-10T07:11:42+0100]; compare on the first 19 characters.
SINCE_ISO="$(date -d "$SINCE" '+%Y-%m-%dT%H:%M:%S' 2>/dev/null || echo "$SINCE")"

PREVIOUS_RUN=""
if [ -d "$STATE_DIR" ]; then
    PREVIOUS_RUN="$(find "$STATE_DIR" -mindepth 1 -maxdepth 1 -type d 2>/dev/null | sort | tail -1)"
fi

if [ -z "$OUT" ]; then
    OUT="$STATE_DIR/$(date +%Y%m%d-%H%M%S)-$KERNEL"
    suffix=2
    base="$OUT"
    while [ -e "$OUT" ]; do
        OUT="$base-$suffix"
        suffix=$((suffix + 1))
    done
fi
mkdir -p "$OUT/snapshots" || { echo "collect.sh: cannot create $OUT" >&2; exit 1; }
[ "$PREVIOUS_RUN" = "$OUT" ] && PREVIOUS_RUN=""

PACMAN_LOG="${PUC_PACMAN_LOG:-/var/log/pacman.log}"
pacman_window() {
    [ -r "$PACMAN_LOG" ] || return 0
    awk -v s="$SINCE_ISO" 'substr($0, 2, 19) >= s' "$PACMAN_LOG"
}

# ---------------------------------------------------------------------------
# Sections
# ---------------------------------------------------------------------------

s00_meta() {
    printf 'host: %s\ncollected: %s\nuser: %s (uid %s)\n' "$(uname -n)" "$(date '+%Y-%m-%d %H:%M:%S %Z')" "$(id -un 2>/dev/null)" "$(id -u 2>/dev/null)"
    printf 'upgrade window starts: %s\nrun directory: %s\nprevious run: %s\n' "$SINCE" "$OUT" "${PREVIOUS_RUN:-none}"
    printf 'running kernel: %s\n' "$KERNEL"
    probe "omarchy version" omarchy-version
    probe "os-release" head -6 /etc/os-release
    probe "uptime" uptime
    heading "running kernel versus installed kernel packages"
    if have pacman; then
        pacman -Q 2>/dev/null | awk '$1 ~ /^linux(-[a-z0-9]+)?(-headers)?$/'
        printf 'module trees: '
        ls /usr/lib/modules 2>/dev/null | tr '\n' ' '
        printf '\n'
        if [ -d "/usr/lib/modules/$KERNEL" ]; then
            printf 'OK: /usr/lib/modules/%s exists (the running kernel can load modules)\n' "$KERNEL"
        else
            printf 'PROBLEM: no module tree for the running kernel %s: reboot is pending or the upgrade is half applied\n' "$KERNEL"
        fi
    else
        printf '(pacman: not installed)\n'
    fi
    heading "kernel command line (device identifiers redacted)"
    cat /proc/cmdline 2>/dev/null
    probe "boots (last 8)" journalctl --list-boots --no-pager -n 8
}

s01_packages() {
    if [ ! -r "$PACMAN_LOG" ]; then
        printf '(%s: not readable; not an Arch host?)\n' "$PACMAN_LOG"
        return 0
    fi
    pacman_window > "$OUT/pacman-window.log"
    printf 'full log slice: %s (%s lines)\n' "$OUT/pacman-window.log" "$(wc -l < "$OUT/pacman-window.log")"
    heading "commands run"
    grep -F '[PACMAN] Running' "$OUT/pacman-window.log" | cut -c1-200
    heading "transactions (started / completed must pair up)"
    grep -E 'transaction (started|completed)|starting full system upgrade' "$OUT/pacman-window.log"
    printf 'started=%s completed=%s\n' \
        "$(grep -c 'transaction started' "$OUT/pacman-window.log")" \
        "$(grep -c 'transaction completed' "$OUT/pacman-window.log")"
    heading "package changes"
    grep -E '\[ALPM\] (upgraded|installed|removed|downgraded|reinstalled) ' "$OUT/pacman-window.log" |
        sed -E 's/^\[([^]]+)\] \[ALPM\] /\1 /'
    heading "counts by operation"
    grep -oE '\[ALPM\] (upgraded|installed|removed|downgraded|reinstalled)' "$OUT/pacman-window.log" | sort | uniq -c
    heading "warnings and errors in the transactions"
    grep -iE 'warning|error|fail|cannot|could not|not an ELF|pacnew|pacsave|conflict|corrupt|unable' "$OUT/pacman-window.log" |
        sed -E 's/^\[[^]]+\] //' | sort | uniq -c | sort -rn | head -60
    heading "hooks that ran (new ones deserve a read)"
    grep -oE "running '[^']+'" "$OUT/pacman-window.log" | sort | uniq -c | sort -rn
    heading "boot image builds"
    grep -E 'Building UKI|Starting build|image generation successful|Unified kernel image generation|Copied:|Updated:|not signing|Possibly missing firmware|dkms|DKMS' "$OUT/pacman-window.log" |
        sed -E 's/^\[([^]]+)\] \[ALPM-SCRIPTLET\] /\1 /' | cut -c1-200
    heading "transaction summary, last 14 days (context)"
    awk -v s="$(date -d '14 days ago' '+%Y-%m-%dT%H:%M:%S' 2>/dev/null)" 'substr($0, 2, 19) >= s' "$PACMAN_LOG" |
        grep -E '\[ALPM\] (upgraded|installed|removed|downgraded) ' | cut -c2-11 | sort | uniq -c
}

s02_package_integrity() {
    if ! have pacman; then
        printf '(pacman: not installed)\n'
        return 0
    fi
    heading "database lock (must be absent when no pacman is running)"
    if [ -e /var/lib/pacman/db.lck ]; then echo "PROBLEM: /var/lib/pacman/db.lck exists"; else echo "absent"; fi
    heading "package totals"
    printf 'all=%s explicit=%s foreign=%s orphans=%s\n' \
        "$(pacman -Qq 2>/dev/null | wc -l)" "$(pacman -Qeq 2>/dev/null | wc -l)" \
        "$(pacman -Qmq 2>/dev/null | wc -l)" "$(pacman -Qdtq 2>/dev/null | wc -l)"
    probe "foreign packages (not in any repo; they break first on library bumps)" pacman -Qm
    probe_none "orphans" pacman -Qdtq
    heading "missing files per package (pacman -Qk; a file this user cannot read counts as missing, so root-only paths show here)"
    t pacman -Qk 2>/dev/null | grep -v ' 0 missing files' | head -60
    heading "the paths behind those counts"
    t pacman -Qk 2>&1 >/dev/null | sed -E 's/^warning: //' | head -60
    heading ".pacnew / .pacsave files (config merges the upgrade left for a human)"
    find /etc /usr/share -xdev \( -name '*.pacnew' -o -name '*.pacsave' \) 2>/dev/null | head -40
    heading "files under /etc changed since the window started"
    find /etc -xdev -type f -newermt "$SINCE" 2>/dev/null | sort | head -80
    heading "IgnorePkg / IgnoreGroup / repos (held packages cause partial upgrades)"
    grep -E '^\s*(IgnorePkg|IgnoreGroup|\[[a-z0-9_-]+\]|Server|Include)' /etc/pacman.conf 2>/dev/null
    probe_none "updates still pending" checkupdates
    probe_none "AUR helper pending (yay -Qua)" yay -Qua
}

s03_omarchy() {
    if ! have omarchy-version; then
        printf '(omarchy-version: not installed; not an Omarchy host)\n'
        return 0
    fi
    local state="$HOME/.local/state/omarchy" root="${OMARCHY_PATH:-/usr/share/omarchy}" m id
    probe "version" omarchy-version
    heading "migrations recorded since the window started (id, then what each announces)"
    if [ -d "$state/migrations" ]; then
        find "$state/migrations" -maxdepth 1 -type f -newermt "$SINCE" 2>/dev/null | sort | while read -r m; do
            id="$(basename "$m")"
            printf '%s  %s\n' "$id" "$(grep -m1 -E '^echo ' "$root/migrations/$id" 2>/dev/null | cut -c1-170)"
        done
    fi
    heading "skipped migrations (each one is unfinished work)"
    ls -la "$state/migrations/skipped" 2>/dev/null || echo "none"
    heading "pending next-boot actions"
    ls -A "$state/next-boot" 2>/dev/null || true
    heading "pacman hooks added or changed since the window started"
    find /usr/share/libalpm/hooks /etc/pacman.d/hooks -type f -newermt "$SINCE" 2>/dev/null | sort
    heading "Omarchy /etc overrides shipped"
    find "$root/etc-overrides" -type f 2>/dev/null | sed "s|$root/etc-overrides||" | sort | head -60
    heading "user config files changed since the window started (the update or its migrations may have rewritten them)"
    find "$HOME/.config" -maxdepth 4 -type f -newermt "$SINCE" \
        -not -path '*/chromium/*' -not -path '*/google-chrome/*' -not -path '*/Code*/*' \
        -not -path '*/1Password/*' -not -path '*/obsidian/*' -not -path '*/Claude/*' \
        -not -path '*/Codex/*' -not -path '*/syncthing/*' -not -path '*/libreoffice/*' \
        -not -path '*/pulse/*' -not -path '*/dconf/*' -not -path '*/Cache*/*' \
        -not -path '*/NativeMessagingHosts/*' -not -path '*/telemetry/*' \
        -not -path '*/ibus/*' -not -path '*/fcitx/dbus/*' \
        -not -name '*.log' -not -name '*.lock' 2>/dev/null | sort | head -80
    heading "backup files Omarchy left beside configs"
    find "$HOME/.config" /etc -maxdepth 4 \( -name '*.bak.*' -o -name '*.omarchy-bak.*' \) -newermt "$SINCE" 2>/dev/null | head -30
    heading "agent skills shipped by the distro"
    ls "$root/default/agents/skills" 2>/dev/null | tr '\n' ' '
    printf '\n'
}

s04_boot() {
    probe "boot time" systemd-analyze
    heading "slowest units (top 15)"
    have systemd-analyze && t systemd-analyze blame --no-pager 2>&1 | head -15
    heading "critical chain"
    have systemd-analyze && t systemd-analyze critical-chain --no-pager 2>&1 | head -25
    probe "system state" systemctl is-system-running
    probe "failed units (system)" systemctl --failed --no-pager --no-legend
    probe "failed units (user)" systemctl --user --failed --no-pager --no-legend
    heading "units stuck activating, reloading or restarting"
    if have systemctl; then
        t systemctl list-units --no-pager --no-legend --state=activating,reloading,deactivating,auto-restart 2>&1 | head -20
        t systemctl --user list-units --no-pager --no-legend --state=activating,reloading,deactivating,auto-restart 2>&1 | head -20
    fi
    heading "queued jobs (should be empty once boot has settled)"
    have systemctl && t systemctl list-jobs --no-pager 2>&1 | head -15
    heading "/boot and ESP space (a full ESP breaks the next kernel install)"
    df -h /boot /boot/efi /efi 2>/dev/null
    heading "boot loader and Secure Boot (partial without root)"
    have bootctl && t bootctl status --no-pager 2>&1 | grep -iE 'firmware|secure boot|tpm2|measured|product|current boot loader|boot loader spec|stub' | head -15
    heading "first 40 lines of this boot at notice level or worse, system journal"
    need_journal && t journalctl -b 0 -p notice --no-pager -o short-monotonic 2>/dev/null | grep -v 'UFW BLOCK' | head -40 | cut -c1-200
}

decode_taint() {
    local value="$1" bit names
    names=(
        "P proprietary module" "F module force-loaded" "S out-of-spec system" "R module force-unloaded"
        "M machine check" "B bad page" "U userspace-requested" "D kernel died (OOPS or BUG)"
        "A ACPI table overridden" "W kernel WARNING issued" "C staging driver loaded" "I firmware workaround"
        "O out-of-tree module" "E unsigned module" "L soft lockup" "K live-patched"
        "X auxiliary" "T struct randomisation" "N in-kernel test"
    )
    for bit in "${!names[@]}"; do
        if [ $(((value >> bit) & 1)) -eq 1 ]; then printf '  bit %s: %s\n' "$bit" "${names[$bit]}"; fi
    done
}

s05_kernel() {
    local taint
    printf 'kernel: %s\n' "$KERNEL"
    heading "taint"
    taint="$(cat /proc/sys/kernel/tainted 2>/dev/null || echo 0)"
    printf 'value: %s\n' "$taint"
    decode_taint "$taint"
    heading "microcode"
    grep -m1 microcode /proc/cpuinfo 2>/dev/null
    heading "CPU vulnerabilities"
    grep -H . /sys/devices/system/cpu/vulnerabilities/* 2>/dev/null | sed 's|.*/vulnerabilities/||' | cut -c1-150
    heading "lockdown / LSM"
    cat /sys/kernel/security/lockdown 2>/dev/null
    cat /sys/kernel/security/lsm 2>/dev/null
    printf '\n'
    need_journal || return 0
    heading "kernel messages at warning or worse, this boot (firewall drops excluded, first 120)"
    t journalctl -k -b 0 -p warning --no-pager -o short-monotonic 2>/dev/null | grep -v 'UFW BLOCK' | cut -c1-220 | head -120
    as_set -k -b 0 -p warning | grep -v 'UFW BLOCK' > "$OUT/snapshots/kernel-warnings.now"
    as_set -k -b -1 -p warning | grep -v 'UFW BLOCK' > "$OUT/snapshots/kernel-warnings.prev"
    heading "kernel warnings NEW in this boot (absent from the previous boot)"
    comm -23 "$OUT/snapshots/kernel-warnings.now" "$OUT/snapshots/kernel-warnings.prev" | cut -c1-220
    heading "kernel warnings GONE in this boot (the previous boot ran longer, so some only need time to reappear)"
    comm -13 "$OUT/snapshots/kernel-warnings.now" "$OUT/snapshots/kernel-warnings.prev" | cut -c1-220 | head -60
    heading "serious kernel events, this boot (oops, BUG, call trace, MCE, hung task, I/O error, timeout, throttling)"
    t journalctl -k -b 0 --no-pager -o short-monotonic 2>/dev/null |
        grep -iE 'oops|BUG:|WARNING: CPU|Call Trace|general protection|segfault|machine check|mce:|hung task|soft lockup|rcu.*stall|I/O error|blk_update_request|nvme.*(timeout|reset|abort)|EXT4-fs error|BTRFS (error|critical)|corrupt|thermal.*throttl|out of memory|oom-kill|Killed process|GPU HANG|xe .*\*ERROR\*|i915 .*\*ERROR\*|amdgpu .*\*ERROR\*|drm.*\*ERROR\*' |
        cut -c1-220 | head -60
    heading "firmware loading, this boot (failures and fallbacks)"
    t journalctl -k -b 0 --no-pager -o short-monotonic 2>/dev/null |
        grep -iE 'firmware' | grep -iE 'fail|error|not found|missing|fallback|-2\b' | cut -c1-220 | head -30
    heading "ACPI and firmware-bug lines, this boot"
    t journalctl -k -b 0 --no-pager -o short-monotonic 2>/dev/null |
        grep -E 'ACPI (Error|BIOS Error|Warning)|\[Firmware Bug\]' | cut -c1-200 | head -30
    heading "firewall drops, this boot (count, then top sources and destination ports)"
    t journalctl -k -b 0 --no-pager -o cat 2>/dev/null | grep 'UFW BLOCK' > "$OUT/snapshots/ufw-blocks.txt"
    printf 'drops: %s\n' "$(wc -l < "$OUT/snapshots/ufw-blocks.txt")"
    grep -oE 'SRC=[^ ]+' "$OUT/snapshots/ufw-blocks.txt" | sort | uniq -c | sort -rn | head -8
    grep -oE 'PROTO=[A-Z0-9]+ SPT=[0-9]+ DPT=[0-9]+' "$OUT/snapshots/ufw-blocks.txt" | sed -E 's/SPT=[0-9]+ //' | sort | uniq -c | sort -rn | head -8
    heading "loaded modules"
    if have lsmod; then
        lsmod | awk 'NR > 1 { print $1 }' | sort > "$OUT/snapshots/modules.list"
        printf 'count: %s (full list in snapshots/modules.list)\n' "$(wc -l < "$OUT/snapshots/modules.list")"
    fi
    probe "DKMS modules (must be built for the running kernel)" dkms status
    heading "PCI devices without a driver bound"
    have lspci && t lspci -k 2>/dev/null | awk '/^[0-9a-f]/ { if (dev != "" && !drv) print dev; dev = $0; drv = 0 } /Kernel driver in use/ { drv = 1 } END { if (dev != "" && !drv) print dev }' | head -20
}

s06_journal() {
    need_journal || return 0
    heading "error level or worse, THIS boot, grouped (count, identifier, message)"
    grouped -b 0 -p err | head -60
    heading "error level or worse, PREVIOUS boot, grouped"
    grouped -b -1 -p err | head -60
    as_set -b 0 -p err > "$OUT/snapshots/errors.now"
    as_set -b -1 -p err > "$OUT/snapshots/errors.prev"
    heading "errors NEW in this boot (absent from the previous boot)"
    comm -23 "$OUT/snapshots/errors.now" "$OUT/snapshots/errors.prev"
    heading "warning level, THIS boot, grouped (top 50, firewall drops excluded)"
    journal_lines -b 0 -p warning..warning | grep -v 'UFW BLOCK' | normalise | sort | uniq -c | sort -rn | head -50
    heading "the upgrade window itself: warning or worse during the package transactions"
    if [ -s "$OUT/pacman-window.log" ]; then
        local first last
        first="$(grep -m1 'transaction started' "$OUT/pacman-window.log" | cut -c2-20 | tr 'T' ' ')"
        last="$(grep 'transaction completed' "$OUT/pacman-window.log" | tail -1 | cut -c2-20 | tr 'T' ' ')"
        if [ -n "$first" ] && [ -n "$last" ]; then
            printf 'from %s to %s\n' "$first" "$last"
            journal_lines --since "$first" --until "$last" -p warning | grep -v 'UFW BLOCK' | normalise | sort | uniq -c | sort -rn | head -40
        fi
    fi
    heading "shutdown of the previous boot: its last 3 minutes at warning or worse (services that die on stop show only here)"
    local last_entry
    last_entry="$(t journalctl -b -1 -n 1 --no-pager -o short-unix 2>/dev/null | awk 'NR == 1 { print int($1) }')"
    if [ -n "$last_entry" ] && [ "$last_entry" -gt 180 ]; then
        t journalctl -b -1 -p warning --since "@$((last_entry - 180))" --no-pager -o short 2>/dev/null | grep -v 'UFW BLOCK' | tail -80 | cut -c1-240
    fi
    heading "crashes, kills and OOM since the window started"
    t journalctl --since "$SINCE" --no-pager -o short 2>/dev/null |
        grep -E 'code=dumped|core-dump|status=[0-9]+/(SEGV|ABRT|TRAP|KILL|BUS|ILL|FPE)|Out of memory|oom-kill|systemd-oomd.*[Kk]illed|Killed process|watchdog timeout|Failed with result' |
        cut -c1-220 | tail -60
    probe_none "core dumps since the window started" coredumpctl list --since "$SINCE" --no-pager
    heading "units that logged a start failure since the window started"
    t journalctl --since "$SINCE" --no-pager -o cat 2>/dev/null | grep -E '^Failed to start ' | sort | uniq -c | sort -rn | head -30
    heading "user journal, error level or worse, this boot, grouped"
    grouped --user -b 0 -p err | head -40
    heading "journal health"
    t journalctl --disk-usage 2>&1
    t journalctl --verify --no-pager 2>&1 | grep -ivE '^PASS' | head -10
}

s07_services() {
    if ! have systemctl; then
        printf '(systemctl: not installed)\n'
        return 0
    fi
    t systemctl list-units --type=service --state=running --no-legend --no-pager 2>/dev/null | awk '{ print $1 }' | sort > "$OUT/snapshots/system-running.list"
    t systemctl --user list-units --type=service --state=running --no-legend --no-pager 2>/dev/null | awk '{ print $1 }' | grep -vE '^(dbus-:|app-.*@|run-)' | sort > "$OUT/snapshots/user-running.list"
    t systemctl list-unit-files --state=enabled --no-legend --no-pager 2>/dev/null | awk '{ print $1 }' | sort > "$OUT/snapshots/system-enabled.list"
    t systemctl --user list-unit-files --state=enabled --no-legend --no-pager 2>/dev/null | awk '{ print $1 }' | sort > "$OUT/snapshots/user-enabled.list"
    heading "running system services"
    tr '\n' ' ' < "$OUT/snapshots/system-running.list"
    heading "running user services"
    tr '\n' ' ' < "$OUT/snapshots/user-running.list"
    heading "enabled services that are not active (system)"
    while read -r unit; do
        case "$unit" in *.service) ;; *) continue ;; esac
        case "$unit" in *@.service) continue ;; esac
        state="$(systemctl is-active "$unit" 2>/dev/null)"
        [ "$state" = "active" ] || printf '%s: %s\n' "$unit" "$state"
    done < "$OUT/snapshots/system-enabled.list"
    heading "enabled services that are not active (user)"
    while read -r unit; do
        case "$unit" in *.service) ;; *) continue ;; esac
        case "$unit" in *@.service) continue ;; esac
        state="$(systemctl --user is-active "$unit" 2>/dev/null)"
        [ "$state" = "active" ] || printf '%s: %s\n' "$unit" "$state"
    done < "$OUT/snapshots/user-enabled.list"
    heading "services restarted by systemd this boot (NRestarts > 0)"
    while read -r unit; do
        n="$(systemctl show -p NRestarts --value "$unit" 2>/dev/null)"
        [ -n "$n" ] && [ "$n" != "0" ] && printf 'system %s: %s restarts\n' "$unit" "$n"
    done < "$OUT/snapshots/system-running.list"
    while read -r unit; do
        n="$(systemctl --user show -p NRestarts --value "$unit" 2>/dev/null)"
        [ -n "$n" ] && [ "$n" != "0" ] && printf 'user %s: %s restarts\n' "$unit" "$n"
    done < "$OUT/snapshots/user-running.list"
    heading "unit files changed on disk and not reloaded"
    t systemctl list-units --all --no-legend --no-pager 2>/dev/null | awk '{ print $1 }' | head -400 | while read -r unit; do
        [ "$(systemctl show -p NeedDaemonReload --value "$unit" 2>/dev/null)" = "yes" ] && echo "$unit"
    done | head -20
    heading "local overrides of packaged units (an upgrade can change the unit underneath them)"
    have systemd-delta && t systemd-delta --no-pager --type=overridden,extended,masked,redirected 2>/dev/null | grep -E '^\[' | head -40
    heading "unit files added or changed since the window started"
    find /usr/lib/systemd/system /usr/lib/systemd/user /etc/systemd "$HOME/.config/systemd" -type f -newermt "$SINCE" 2>/dev/null | sort | head -60
    heading "timers"
    t systemctl list-timers --all --no-pager 2>/dev/null | head -25 | cut -c1-200
    t systemctl --user list-timers --all --no-pager 2>/dev/null | head -15 | cut -c1-200
}

s08_power_storage() {
    local bat f
    heading "battery"
    for bat in /sys/class/power_supply/BAT*; do
        [ -d "$bat" ] || continue
        for f in status capacity cycle_count charge_types charge_control_start_threshold charge_control_end_threshold energy_full energy_full_design; do
            [ -r "$bat/$f" ] && printf '%s %s: %s\n' "$(basename "$bat")" "$f" "$(cat "$bat/$f" 2>/dev/null)"
        done
    done
    have upower && t upower -i "$(upower -e 2>/dev/null | grep -m1 BAT)" 2>/dev/null | grep -E 'state|percentage|capacity|energy-full|charge-cycles|time to' | sed 's/^ *//'
    heading "AC adapter"
    grep -H . /sys/class/power_supply/A*/online 2>/dev/null
    probe "power profile" powerprofilesctl get
    heading "CPU frequency policy"
    printf 'driver=%s governor=%s epp=%s\n' \
        "$(cat /sys/devices/system/cpu/cpu0/cpufreq/scaling_driver 2>/dev/null)" \
        "$(cat /sys/devices/system/cpu/cpu0/cpufreq/scaling_governor 2>/dev/null)" \
        "$(cat /sys/devices/system/cpu/cpu0/cpufreq/energy_performance_preference 2>/dev/null)"
    heading "sleep states"
    printf 'mem_sleep: %s\nstate: %s\ndisk: %s\n' "$(cat /sys/power/mem_sleep 2>/dev/null)" "$(cat /sys/power/state 2>/dev/null)" "$(cat /sys/power/disk 2>/dev/null)"
    heading "suspend / resume / hibernate cycles this boot (zero means sleep is still untested on this kernel)"
    if have journalctl; then
        printf 'suspend entries: %s, exits: %s, hibernation entries: %s\n' \
            "$(t journalctl -k -b 0 --no-pager -o cat 2>/dev/null | grep -c 'PM: suspend entry')" \
            "$(t journalctl -k -b 0 --no-pager -o cat 2>/dev/null | grep -c 'PM: suspend exit')" \
            "$(t journalctl -k -b 0 --no-pager -o cat 2>/dev/null | grep -c 'PM: hibernation: hibernation entry')"
        t journalctl -k -b 0 --no-pager -o short 2>/dev/null | grep -iE 'PM: .*(fail|error|abort)|failed to (suspend|resume)|Some devices failed' | tail -10 | cut -c1-200
    fi
    probe "sleep inhibitors" systemd-inhibit --list --no-pager
    probe "temperatures and fans" sensors
    heading "thermal zones"
    for f in /sys/class/thermal/thermal_zone*; do
        [ -r "$f/temp" ] && printf '%s %s: %s\n' "$(basename "$f")" "$(cat "$f/type" 2>/dev/null)" "$(awk '{ printf "%.1f C", $1 / 1000 }' "$f/temp" 2>/dev/null)"
    done | head -20
    heading "memory and swap"
    have free && free -h
    probe "swap devices" swapon --show
    printf 'swappiness=%s vfs_cache_pressure=%s\n' "$(cat /proc/sys/vm/swappiness 2>/dev/null)" "$(cat /proc/sys/vm/vfs_cache_pressure 2>/dev/null)"
    probe "zram" zramctl
    heading "filesystems"
    df -hT -x tmpfs -x devtmpfs -x efivarfs 2>/dev/null
    have findmnt && t findmnt -t btrfs,ext4,xfs,vfat -o TARGET,SOURCE,FSTYPE,OPTIONS --noheadings 2>/dev/null | cut -c1-200
    probe "block devices" lsblk -o NAME,SIZE,TYPE,FSTYPE,MOUNTPOINTS
    heading "mounts that came up read-only"
    have findmnt && t findmnt -rno TARGET,OPTIONS -t btrfs,ext4,xfs,vfat 2>/dev/null | awk '$2 ~ /(^|,)ro(,|$)/'
    heading "storage errors since the window started"
    have journalctl && t journalctl -k --since "$SINCE" --no-pager -o short 2>/dev/null |
        grep -iE 'BTRFS (error|critical|warning)|I/O error|nvme.*(timeout|reset|abort|error)|medium error|EXT4-fs error|FAT-fs.*error' | grep -v 'swapfile extents' | tail -20 | cut -c1-200
}

s09_desktop() {
    printf 'session: XDG_SESSION_TYPE=%s XDG_CURRENT_DESKTOP=%s\n' "${XDG_SESSION_TYPE:-unset}" "${XDG_CURRENT_DESKTOP:-unset}"
    probe "Hyprland version" hyprctl version
    heading "Hyprland config errors (must be empty)"
    have hyprctl && t hyprctl configerrors 2>&1
    probe "monitors" hyprctl monitors
    heading "keyboards and layouts"
    have hyprctl && t hyprctl devices 2>/dev/null | grep -A8 -E '^\s*Keyboard at' | grep -E 'Keyboard at|^\s+[a-z].*|layout|keymap|main' | head -40
    probe "Hyprland plugins" hyprctl plugin list
    heading "GPU"
    have lspci && t lspci -k 2>/dev/null | grep -A3 -E 'VGA|3D|Display' | head -12
    have vulkaninfo && t vulkaninfo --summary 2>/dev/null | grep -E 'deviceName|driverName|driverInfo|apiVersion' | head -8
    heading "render and accelerator nodes"
    ls -la /dev/dri /dev/accel 2>/dev/null | cut -c1-120
    heading "desktop processes"
    for p in Hyprland quickshell omarchy-shell hypridle hyprlock xdg-desktop-portal xdg-desktop-portal-hyprland fcitx5 pipewire wireplumber; do
        if have pgrep && pgrep -x "$p" >/dev/null 2>&1; then
            printf '%s: running\n' "$p"
        elif have pgrep && pgrep -f "$p" >/dev/null 2>&1; then
            printf '%s: running (matched on command line)\n' "$p"
        else
            printf '%s: not found\n' "$p"
        fi
    done
    heading "shell, compositor and portal complaints this boot, grouped (top 40)"
    if have journalctl; then
        journal_lines --user -b 0 -p warning | grep -iE '^(omarchy-shell|quickshell|Hyprland|hyprland|xdg-desktop-portal|hypridle|hyprlock|fcitx5|uwsm)' | normalise | sort | uniq -c | sort -rn | head -40
        journal_lines -b 0 | grep -E '^(omarchy-shell|quickshell)' | grep -iE 'error|fail|not found|undefined|cannot|TypeError|ReferenceError' | normalise | sort | uniq -c | sort -rn | head -30
    fi
    heading "current theme"
    readlink "$HOME/.config/omarchy/current/theme" 2>/dev/null
    heading "default applications"
    have xdg-settings && t xdg-settings get default-web-browser 2>/dev/null
    have xdg-mime && t xdg-mime query default inode/directory 2>/dev/null
}

s10_media_input() {
    heading "audio servers"
    have pipewire && t pipewire --version 2>&1 | tail -1
    have wireplumber && t wireplumber --version 2>&1 | tail -1
    heading "sinks and sources"
    have wpctl && t wpctl status 2>/dev/null | sed -n '/^Audio/,/^Video/p' | head -40
    heading "audio problems this boot"
    have journalctl && journal_lines -b 0 | grep -E '^(pipewire|wireplumber|pipewire-pulse|kernel)' | grep -iE 'sof|soundwire|snd_|alsa|pipewire|wireplumber' | grep -iE 'error|fail|xrun|timeout|no such|killed|rtkit' | normalise | sort | uniq -c | sort -rn | head -25
    heading "cameras"
    have cam && t cam -l 2>&1 | grep -vE '^\[' | head -10
    ls /dev/video* /dev/media* 2>/dev/null | tr '\n' ' '
    printf '\n'
    heading "camera driver problems this boot"
    have journalctl && t journalctl -k -b 0 --no-pager -o cat 2>/dev/null | grep -iE 'ipu[0-9]|ov[0-9]{4}|uvcvideo|usbio' | grep -iE 'fail|error|timeout' | normalise | sort | uniq -c | head -10
    heading "fingerprint"
    have fprintd-list && t fprintd-list "$(id -un)" 2>&1 | head -8
    heading "Bluetooth"
    have rfkill && t rfkill list 2>/dev/null
    have bluetoothctl && t bluetoothctl show 2>/dev/null | grep -E 'Controller|Name|Powered|Discovering|Pairable' | sed 's/^\s*//'
    have bluetoothctl && printf 'paired devices: %s, connected: %s\n' "$(t bluetoothctl devices Paired 2>/dev/null | wc -l)" "$(t bluetoothctl devices Connected 2>/dev/null | wc -l)"
    heading "Bluetooth errors this boot, grouped"
    have journalctl && journal_lines -b 0 -u bluetooth -p err | normalise | sort | uniq -c | sort -rn | head -10
    heading "input devices"
    have libinput && t libinput list-devices 2>/dev/null | grep -E '^Device:' | head -20
    heading "USB and Thunderbolt"
    have lsusb && t lsusb 2>/dev/null | head -20
    have boltctl && t boltctl list 2>/dev/null | grep -E 'name|status|authorized|connected' | sed 's/^\s*//' | head -20
    heading "printing"
    have lpstat && t lpstat -t 2>&1 | head -8
}

s11_network() {
    probe "NetworkManager" nmcli -t -f STATE,CONNECTIVITY general
    probe "devices" nmcli -t -f DEVICE,TYPE,STATE,CONNECTION device
    heading "active Wi-Fi link"
    have iw && for dev in /sys/class/net/wl*; do [ -e "$dev" ] && t iw dev "$(basename "$dev")" link 2>/dev/null | grep -E 'SSID|freq|signal|bitrate' | sed 's/^\s*//'; done
    heading "addresses and routes"
    have ip && t ip -brief address 2>/dev/null
    have ip && t ip route 2>/dev/null | head -8
    heading "DNS"
    have resolvectl && t resolvectl status --no-pager 2>/dev/null | grep -E 'Global|Link|Current DNS|DNS Servers|DNS Domain|DNSSEC|Protocols' | head -24
    heading "name resolution"
    for name in archlinux.org gitlab.test; do
        if have getent; then
            printf '%s -> %s\n' "$name" "$(t getent hosts "$name" 2>/dev/null | awk '{ print $1 }' | head -1)"
        fi
    done
    probe "Tailscale" tailscale status
    heading "wireless and network driver problems this boot"
    have journalctl && t journalctl -b 0 --no-pager -o cat 2>/dev/null | grep -iE 'iwlwifi|wpa_supplicant|NetworkManager|tailscaled' | grep -iE 'error|fail|crash|firmware|timeout|deauth|disconnect' | grep -v 'UFW' | normalise | sort | uniq -c | sort -rn | head -25
    heading "listening sockets (a listener that appeared with the upgrade needs an explanation)"
    if have ss; then
        # Loopback listeners on ephemeral ports change at every start of the
        # program that owns them; folding the port keeps the drift diff quiet.
        t ss -Hltnu 2>/dev/null | awk '{
            n = split($5, part, ":"); port = part[n]
            if (($5 ~ /^127\./ || $5 ~ /^\[::1\]/) && port + 0 >= 32768) sub(/:[0-9]+$/, ":ephemeral", $5)
            print $1, $5
        }' | sort -u > "$OUT/snapshots/listeners.list"
        cat "$OUT/snapshots/listeners.list"
    else
        printf '(ss: not installed)\n'
    fi
    heading "sshd"
    have systemctl && printf 'sshd: %s\n' "$(systemctl is-active sshd 2>/dev/null)"
    have journalctl && t journalctl -u sshd -b 0 --no-pager -o short 2>/dev/null | grep -E 'listening|fatal|error|Failed|restart' | tail -8 | cut -c1-160
}

s12_security() {
    heading "authentication stack files changed since the window started"
    find /etc/pam.d /etc/security /etc/sudoers.d /etc/polkit-1 /usr/share/polkit-1/rules.d /etc/ssh -type f -newermt "$SINCE" 2>/dev/null | sort
    heading "sudoers drop-ins (names only; a temporary passwordless grant left behind matters)"
    ls -la /etc/sudoers.d 2>&1 | cut -c1-120
    heading "PAM entry points that run a helper"
    grep -H 'pam_exec' /etc/pam.d/* 2>/dev/null | cut -c1-200
    heading "failed logins and lockouts since the window started"
    have journalctl && t journalctl --since "$SINCE" --no-pager -o cat 2>/dev/null |
        grep -iE 'authentication failure|FAILED LOGIN|faillock|Failed password|Invalid user|incorrect password|maximum authentication attempts' | normalise | sort | uniq -c | sort -rn | head -20
    heading "sudo commands run since the window started (count by command)"
    have journalctl && t journalctl --since "$SINCE" --no-pager -o cat 2>/dev/null | grep -oE 'COMMAND=[^ ]+( [a-zA-Z-]+)?' | sort | uniq -c | sort -rn | head -30
    heading "keyring"
    have journalctl && t journalctl -b 0 --no-pager -o cat 2>/dev/null | grep -iE 'gkr-pam|gnome-keyring' | sort | uniq -c | head -8
    heading "pacman keyring"
    have pacman-key && t pacman-key --list-keys 2>/dev/null | grep -cE '^pub' | sed 's/^/public keys: /'
    grep -E 'trustdb|keyring|signature|PGP|unknown trust' "$OUT/pacman-window.log" 2>/dev/null | sed -E 's/^\[[^]]+\] //' | sort | uniq -c | head -15
    heading "Secure Boot"
    if have od; then
        for f in /sys/firmware/efi/efivars/SecureBoot-*; do
            [ -r "$f" ] && printf 'SecureBoot efivar last byte: %s (1 = on, 0 = off)\n' "$(od -An -t u1 "$f" 2>/dev/null | awk '{ print $NF }')"
        done
    fi
    heading "setuid files changed since the window started"
    find /usr/bin /usr/lib -xdev -perm -4000 -type f -newermt "$SINCE" 2>/dev/null | head -20
    heading "firewall service"
    have systemctl && printf 'ufw: %s, firewalld: %s, nftables: %s\n' "$(systemctl is-active ufw 2>/dev/null)" "$(systemctl is-active firewalld 2>/dev/null)" "$(systemctl is-active nftables 2>/dev/null)"
}

s13_toolchain() {
    local tool path version link
    heading "tools: path and version (a tool that vanished or changed major version breaks work silently)"
    for tool in claude codex opencode pi sdlc git gh glab node bun deno python python3 uv go rustc cargo typst \
        docker podman nvim tmux mise just jq rg fd bat shellcheck bats gcc clang cmake java ruby lua \
        ollama tailscale restic gitleaks playwright-cli op; do
        path="$(command -v "$tool" 2>/dev/null)" || { printf '%-14s (absent)\n' "$tool"; continue; }
        case "$tool" in
            go) version="$(t go version 2>&1 | head -1)" ;;
            java) version="$(t java -version 2>&1 | head -1)" ;;
            lua) version="$(t lua -v 2>&1 | head -1)" ;;
            tmux) version="$(t tmux -V 2>&1 | head -1)" ;;
            restic | gitleaks) version="$(t "$tool" version 2>&1 | head -1)" ;;
            shellcheck) version="$(t shellcheck --version 2>&1 | grep -m1 '^version')" ;;
            ollama) version="$(t ollama --version 2>&1 | tail -1)" ;;
            *) version="$(t "$tool" --version 2>&1 | head -1)" ;;
        esac
        printf '%-14s %s  [%s]\n' "$tool" "$(printf '%s' "$version" | cut -c1-70)" "$path"
    done
    probe "mise tools" mise ls --current
    heading "container engines"
    have systemctl && printf 'docker.service=%s docker.socket=%s podman.socket(user)=%s\n' "$(systemctl is-active docker 2>/dev/null)" "$(systemctl is-active docker.socket 2>/dev/null)" "$(systemctl --user is-active podman.socket 2>/dev/null)"
    have podman && t podman info --format '{{.Host.OCIRuntime.Name}} {{.Version.Version}} graph={{.Store.GraphDriverName}}' 2>&1 | head -2
    heading "broken symlinks in agent homes (config links must survive the upgrade)"
    for link in "$HOME/.claude" "$HOME/.agents" "$HOME/.codex" "$HOME/.local/bin"; do
        [ -d "$link" ] && find "$link" -maxdepth 3 -xtype l -not -name '*.sock' 2>/dev/null
    done | head -30
    heading "skills visible to Claude Code"
    ls "$HOME/.claude/skills" 2>/dev/null | tr '\n' ' '
    printf '\n'
    PROBE_TIMEOUT=90 probe "sdlc doctor" sdlc doctor --json
    heading "git reachability of the forge"
    have getent && printf 'gitlab.test resolves: %s\n' "$(t getent hosts gitlab.test >/dev/null 2>&1 && echo yes || echo no)"
}

s14_firmware() {
    heading "system firmware"
    for f in sys_vendor product_name product_sku board_name bios_vendor bios_version bios_date bios_release; do
        [ -r "/sys/class/dmi/id/$f" ] && printf '%s: %s\n' "$f" "$(cat "/sys/class/dmi/id/$f" 2>/dev/null)"
    done
    heading "microcode and firmware packages"
    have pacman && pacman -Q 2>/dev/null | grep -E '^(intel-ucode|amd-ucode|linux-firmware[a-z-]*|sof-firmware|fwupd|alsa-ucm-conf) '
    heading "firmware packages changed in the window"
    grep -E '\[ALPM\] (upgraded|installed|removed|downgraded) (linux-firmware|intel-ucode|amd-ucode|sof-firmware|fwupd|alsa-ucm-conf)' "$OUT/pacman-window.log" 2>/dev/null | sed -E 's/^\[([^]]+)\] \[ALPM\] /\1 /'
    heading "fwupd devices (name, version, problems)"
    have fwupdmgr && t fwupdmgr get-devices --no-unreported-check 2>&1 | grep -E '─|Current version|Problems|Update Error|Update State' | cut -c1-140 | head -80
    probe "fwupd updates (uses cached metadata; refreshing needs root)" fwupdmgr get-updates --no-unreported-check
    heading "fwupd history"
    have fwupdmgr && t fwupdmgr get-history --no-unreported-check 2>&1 | grep -E '─|Previous version|New version|Update State|Update Error|Last modified' | cut -c1-140 | head -40
}

# ldd every ELF executable or library a package owns; print the unresolved ones.
check_linkage() {
    local owner="$1" file
    while read -r file; do
        [ -f "$file" ] && [ ! -L "$file" ] || continue
        [ "$(head -c 4 "$file" 2>/dev/null | tr -d '\0')" = "$(printf '\177ELF')" ] || continue
        t ldd "$file" 2>/dev/null | grep 'not found' | sed "s|^|$owner $file:|"
    done
}

s15_linkage() {
    local pkg
    if ! have ldd; then
        printf '(ldd: not installed)\n'
        return 0
    fi
    heading "unresolved shared libraries in foreign packages"
    if have pacman; then
        for pkg in $(pacman -Qmq 2>/dev/null); do
            pacman -Qlq "$pkg" 2>/dev/null | head -600 | check_linkage "$pkg"
        done | sort -u | head -40
    fi
    heading "unresolved shared libraries in locally installed binaries"
    find /usr/local/bin /usr/local/lib "$HOME/.local/bin" /opt -maxdepth 3 -type f \( -perm -u+x -o -name '*.so*' \) 2>/dev/null | head -800 | check_linkage local | sort -u | head -40
    heading "unresolved shared libraries behind running user services"
    if have systemctl && [ -s "$OUT/snapshots/user-running.list" ]; then
        while read -r unit; do
            exe="$(systemctl --user show -p ExecStart --value "$unit" 2>/dev/null | grep -oE 'path=[^ ;]+' | head -1 | cut -d= -f2)"
            [ -n "$exe" ] && printf '%s\n' "$exe"
        done < "$OUT/snapshots/user-running.list" | sort -u | check_linkage user-service | head -20
    fi
    heading "dynamic linker cache complaints in the window"
    grep -F 'ldconfig' "$OUT/pacman-window.log" 2>/dev/null | sed -E 's/^\[[^]]+\] \[ALPM-SCRIPTLET\] //' | sort | uniq -c
    heading "Python: system interpreter and tools tied to it"
    have python3 && t python3 -c 'import sys; print(sys.version.split()[0], sys.prefix)' 2>&1
    have uv && t uv tool list 2>&1 | head -20
    have pipx && t pipx list --short 2>&1 | head -20
    echo "linkage check complete"
}

s16_drift() {
    local name
    if [ -z "$PREVIOUS_RUN" ] || [ ! -d "$PREVIOUS_RUN/snapshots" ]; then
        printf 'no previous run to compare with; this run becomes the baseline for the next one\n'
        return 0
    fi
    printf 'previous run: %s\n' "$PREVIOUS_RUN"
    for name in system-running user-running system-enabled user-enabled listeners modules; do
        heading "$name: gone since the previous run (<) and new in this run (>)"
        if [ -f "$PREVIOUS_RUN/snapshots/$name.list" ] && [ -f "$OUT/snapshots/$name.list" ]; then
            comm -23 "$PREVIOUS_RUN/snapshots/$name.list" "$OUT/snapshots/$name.list" | sed 's/^/< /'
            comm -13 "$PREVIOUS_RUN/snapshots/$name.list" "$OUT/snapshots/$name.list" | sed 's/^/> /'
        else
            printf '(no list on one side)\n'
        fi
    done
}

# ---------------------------------------------------------------------------
# Driver
# ---------------------------------------------------------------------------

: > "$OUT/INDEX.txt"
: > "$OUT/pacman-window.log"

run_section() {
    local name="$1" func="$2" file
    file="$OUT/$name.txt"
    {
        printf '# %s\n' "$name"
        "$func"
        printf '\n'
    } 2>&1 | redact > "$file"
    printf '%-24s %6s lines\n' "$name.txt" "$(wc -l < "$file")" >> "$OUT/INDEX.txt"
    printf 'collected %s\n' "$name"
}

run_section 00-meta s00_meta
run_section 01-packages s01_packages
run_section 02-package-integrity s02_package_integrity
run_section 03-omarchy s03_omarchy
run_section 04-boot s04_boot
run_section 05-kernel s05_kernel
run_section 06-journal s06_journal
run_section 07-services s07_services
run_section 08-power-storage s08_power_storage
run_section 09-desktop s09_desktop
run_section 10-media-input s10_media_input
run_section 11-network s11_network
run_section 12-security s12_security
run_section 13-toolchain s13_toolchain
run_section 14-firmware s14_firmware
run_section 15-linkage s15_linkage
run_section 16-drift s16_drift

printf '%s\n' "$OUT"
