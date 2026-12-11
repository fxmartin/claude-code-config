#!/bin/bash
# ABOUTME: Static scanner for the omarchy-plugin-audit skill: inventories an Omarchy shell plugin folder.
# ABOUTME: Read-only. Never executes, builds, installs or enables anything from the plugin it scans.

# No `set -e`: each probe is best-effort and a missing tool becomes a note.
set -uo pipefail

usage() {
    cat <<'USAGE'
Usage: scan.sh <plugin-folder> [--out DIR]

Scans one Omarchy shell plugin folder (installed under
~/.config/omarchy/plugins/<id>, or a fresh clone anywhere) and writes one text
file per area into a run directory. It only reads files: no plugin code, build
script or installer is run, and git is called with hooks and fsmonitor off.

  --out   Run directory. Default: a new directory under
          $OPA_STATE_DIR/<plugin-id>/ (default
          ~/.local/state/omarchy-plugin-audit).

Earlier reports are looked up as plugin-audit-<id>-*.md in $OPA_REPORT_DIR
(default ~/Work/reports).

Pattern matches are leads for a human or model reading the code, not verdicts:
a hit can be harmless and a clean scan does not prove a plugin safe.
The last line printed is the run directory. Read INDEX.txt there first.
USAGE
}

# Mask anything that looks like a credential before it reaches the output.
redact() {
    sed -E \
        -e 's#(://)[^/@ :"]+:[^/@ "]+@#\1[redacted]@#g' \
        -e 's/(([Aa]uthorization|AUTHORIZATION)[=: ]+)([Bb]earer |[Bb]asic )?[^ ]+/\1[redacted]/g' \
        -e 's/(([A-Za-z0-9_-]*)(token|TOKEN|Token|secret|SECRET|Secret|passw(or)?d|PASSW(OR)?D|Passw(or)?d|passphrase|api[_-]?key|API[_-]?KEY|ApiKey|apiKey)[A-Za-z0-9_-]*["'"'"']?[=:] *["'"'"']?)[^ "'"'"',;]{6,}/\1[redacted]/g' \
        -e 's/(gh[pousr]_|glpat-|sk-|xox[abp]-|AKIA)[A-Za-z0-9_-]{6,}/[redacted]/g'
}

TARGET=""
OUT=""
while [ $# -gt 0 ]; do
    case "$1" in
        -h | --help) usage; exit 0 ;;
        --out) OUT="${2:-}"; shift 2 || { usage >&2; exit 2; } ;;
        -*) echo "scan.sh: unknown option: $1" >&2; usage >&2; exit 2 ;;
        *) [ -z "$TARGET" ] || { echo "scan.sh: one plugin folder at a time" >&2; exit 2; }; TARGET="$1"; shift ;;
    esac
done

if [ -z "$TARGET" ] || [ ! -d "$TARGET" ]; then
    echo "scan.sh: plugin folder not found: ${TARGET:-<none given>}" >&2
    usage >&2
    exit 2
fi

# The installed folder may be a symlink to a checkout elsewhere; scan the real tree.
ROOT="$(cd "$TARGET" && pwd -P)"
PROBE_TIMEOUT="${OPA_TIMEOUT:-30}"
STATE_DIR="${OPA_STATE_DIR:-${XDG_STATE_HOME:-$HOME/.local/state}/omarchy-plugin-audit}"

have() { command -v "$1" >/dev/null 2>&1; }
t() { if have timeout; then timeout "$PROBE_TIMEOUT" "$@"; else "$@"; fi; }
heading() { printf '\n### %s\n' "$1"; }

# git on an untrusted repository: its own config can name programs to run
# (fsmonitor, hooks, pager, external diff). Override each on the command line,
# which outranks the repository's config.
g() {
    git -C "$ROOT" -c core.fsmonitor=false -c core.hooksPath=/dev/null -c core.pager=cat \
        -c diff.external= -c protocol.ext.allow=never --no-pager "$@"
}
is_git() { have git && [ -e "$ROOT/.git" ]; }

PLUGIN_ID=""
if [ -r "$ROOT/manifest.json" ]; then
    if have jq; then
        PLUGIN_ID="$(jq -r '.id // empty' "$ROOT/manifest.json" 2>/dev/null)"
    else
        PLUGIN_ID="$(sed -nE 's/.*"id"[[:space:]]*:[[:space:]]*"([^"]+)".*/\1/p' "$ROOT/manifest.json" | head -1)"
    fi
fi
[ -n "$PLUGIN_ID" ] || PLUGIN_ID="$(basename "$TARGET")"
PLUGIN_ID="$(printf '%s' "$PLUGIN_ID" | tr -c 'A-Za-z0-9._-' '_')"
# The short name people and file paths use: the part after the last dot.
SHORT_NAME="${PLUGIN_ID##*.}"

COMMIT="nogit"
if is_git; then COMMIT="$(g rev-parse --short=12 HEAD 2>/dev/null || echo nogit)"; fi

# The newest earlier scan of this plugin, and the newest written report for it.
# They are different things: a scan alone means nobody recorded a review.
REPORT_DIR="${OPA_REPORT_DIR:-$HOME/Work/reports}"
PREVIOUS_REPORT=""
if [ -d "$REPORT_DIR" ]; then
    PREVIOUS_REPORT="$(find "$REPORT_DIR" -maxdepth 1 -type f -name "plugin-audit-$PLUGIN_ID-*.md" 2>/dev/null | sort | tail -1)"
fi
PREVIOUS_RUN=""
if [ -d "$STATE_DIR/$PLUGIN_ID" ]; then
    PREVIOUS_RUN="$(find "$STATE_DIR/$PLUGIN_ID" -mindepth 1 -maxdepth 1 -type d 2>/dev/null | sort | tail -1)"
fi

if [ -z "$OUT" ]; then
    OUT="$STATE_DIR/$PLUGIN_ID/$(date +%Y%m%d-%H%M%S)-$COMMIT"
    base="$OUT"
    suffix=2
    while [ -e "$OUT" ]; do
        OUT="$base-$suffix"
        suffix=$((suffix + 1))
    done
fi
mkdir -p "$OUT/snapshots" || { echo "scan.sh: cannot create $OUT" >&2; exit 1; }
[ "$PREVIOUS_RUN" = "$OUT" ] && PREVIOUS_RUN=""

# Directories holding third-party or generated code. They are inventoried in
# 01-files but left out of the pattern sections, where they would bury the
# plugin's own code; the audit must say they were not read.
SKIP_DIRS=(.git node_modules vendor .venv venv target dist build .cache __pycache__)
GREP_EXCLUDES=()
FIND_PRUNE=()
for d in "${SKIP_DIRS[@]}"; do
    GREP_EXCLUDES+=("--exclude-dir=$d")
    FIND_PRUNE+=(-name "$d" -o)
done
unset 'FIND_PRUNE[${#FIND_PRUNE[@]}-1]'
GREP_EXCLUDES+=(--exclude='*.sum' --exclude='*.lock' --exclude='package-lock.json' --exclude='*.svg' --exclude='*.map')

# hits "label" 'regex' [max] [extra grep args...] : file:line:text for every
# match in the plugin's own text files, with the total when it is truncated.
hits() {
    local label="$1" re="$2" max="${3:-60}" out n
    shift 2
    [ $# -gt 0 ] && shift
    heading "$label"
    out="$(cd "$ROOT" && grep -rnEI "${GREP_EXCLUDES[@]}" --exclude='*.md' "$@" -e "$re" . 2>/dev/null | sed 's|^\./||' | cut -c1-240)"
    if [ -z "$out" ]; then
        printf 'no match\n'
        return 0
    fi
    n="$(printf '%s\n' "$out" | grep -c '')"
    printf '%s\n' "$out" | head -n "$max"
    [ "$n" -gt "$max" ] && printf '(%s matches in total; first %s shown)\n' "$n" "$max"
    return 0
}

own_files() {
    (cd "$ROOT" && find . \( "${FIND_PRUNE[@]}" \) -prune -o -type f -print 2>/dev/null | sed 's|^\./||' | sort)
}

magic() { head -c 4 "$1" 2>/dev/null | od -An -tx1 2>/dev/null | tr -d ' \n'; }

# ---------------------------------------------------------------------------

s00_identity() {
    printf 'plugin id: %s\nscanned folder: %s\nresolved to: %s\ncollected: %s\nrun directory: %s\nprevious scan: %s\nprevious report: %s\n' \
        "$PLUGIN_ID" "$TARGET" "$ROOT" "$(date '+%Y-%m-%d %H:%M:%S %Z')" "$OUT" "${PREVIOUS_RUN:-none}" "${PREVIOUS_REPORT:-none}"
    case "$ROOT" in
        "$HOME/.config/omarchy/plugins/"*) printf 'location: installed plugin folder\n' ;;
        *) printf 'location: outside ~/.config/omarchy/plugins (a checkout, a clone under review, or a symlink target)\n' ;;
    esac
    heading "manifest.json"
    if [ -r "$ROOT/manifest.json" ]; then
        if have jq && jq -e . "$ROOT/manifest.json" >/dev/null 2>&1; then
            jq '{schemaVersion, id, name, version, author, license, description, kinds, entryPoints, homepage, repository, defaults: (.barWidget.defaults // null), settings: [(.barWidget.schema // [])[] | {key, type, defaultValue}]}' "$ROOT/manifest.json" 2>/dev/null
        else
            head -80 "$ROOT/manifest.json"
        fi
    else
        printf 'PROBLEM: no manifest.json; this is not a plugin folder the shell would load\n'
    fi
    heading "manifest validation (omarchy plugin validate)"
    if have omarchy-plugin-validate; then
        # The validator prints nothing when the manifest passes, so state the result.
        local validation rc
        validation="$(t omarchy-plugin-validate "$ROOT" 2>&1)"
        rc=$?
        [ -n "$validation" ] && printf '%s\n' "$validation" | tail -15
        if [ "$rc" -eq 0 ]; then printf 'result: valid\n'; else printf 'result: INVALID (exit %s)\n' "$rc"; fi
    else
        printf '(omarchy-plugin-validate: not installed)\n'
    fi
    heading "entry points exist"
    if have jq && [ -r "$ROOT/manifest.json" ]; then
        jq -r '(.entryPoints // {}) | to_entries[] | "\(.key)\t\(.value)"' "$ROOT/manifest.json" 2>/dev/null | while IFS="$(printf '\t')" read -r kind file; do
            if [ -f "$ROOT/$file" ]; then printf '%s: %s (present)\n' "$kind" "$file"; else printf '%s: %s (MISSING)\n' "$kind" "$file"; fi
        done
    fi
    if ! is_git; then
        heading "source control"
        printf 'not a git checkout: no upstream, no commit to pin, no history to review\n'
        return 0
    fi
    heading "git: remotes, commit, branch"
    g remote -v 2>&1
    printf 'HEAD: %s\nbranch: %s\ndescribe: %s\n' "$(g rev-parse HEAD 2>/dev/null)" "$(g rev-parse --abbrev-ref HEAD 2>/dev/null)" "$(g describe --tags --always 2>/dev/null)"
    heading "git: local modifications (a dirty tree is not what upstream ships)"
    g status --porcelain 2>&1 | head -40
    heading "git: history"
    printf 'commits: %s\nfirst commit: %s\nlast commit: %s\n' "$(g rev-list --count HEAD 2>/dev/null)" \
        "$(g log --reverse --format='%ad %an' --date=short 2>/dev/null | head -1)" "$(g log -1 --format='%ad %an' --date=short 2>/dev/null)"
    heading "git: authors"
    g shortlog -sne HEAD 2>/dev/null | head -12
    heading "git: last 20 commits"
    g log -20 --format='%h %ad %an | %s' --date=short 2>/dev/null | cut -c1-160
    heading "git: repository config (keys that run programs matter: fsmonitor, hooksPath, sshCommand, pager, filter, alias)"
    [ -f "$ROOT/.git/config" ] && cat "$ROOT/.git/config"
    heading "git: active hooks in the checkout"
    find "$ROOT/.git/hooks" -type f ! -name '*.sample' 2>/dev/null | sed "s|$ROOT/||"
    heading "git: submodules and attribute filters"
    [ -f "$ROOT/.gitmodules" ] && cat "$ROOT/.gitmodules"
    [ -f "$ROOT/.gitattributes" ] && grep -nE 'filter=|diff=|merge=' "$ROOT/.gitattributes"
    echo "identity section complete"
}

s01_files() {
    local f m mode
    own_files > "$OUT/snapshots/own-files.list"
    printf 'files in the plugin (third-party and generated directories excluded): %s\n' "$(wc -l < "$OUT/snapshots/own-files.list")"
    printf 'size on disk: %s\n' "$(du -sh "$ROOT" 2>/dev/null | cut -f1)"
    heading "files by extension"
    sed -E 's/.*\.([A-Za-z0-9_]+)$/\1/; t; s/.*/(none)/' "$OUT/snapshots/own-files.list" | sort | uniq -c | sort -rn | head -30
    heading "lines of text by extension (what there is to read)"
    (cd "$ROOT" && while read -r f; do
        case "$f" in *.qml | *.js | *.mjs | *.ts | *.go | *.py | *.sh | *.lua | *.cpp | *.hpp | *.c | *.h | *.rs)
            printf '%s %s\n' "${f##*.}" "$(wc -l < "$f" 2>/dev/null)" ;;
        esac
    done < "$OUT/snapshots/own-files.list" | awk '{ n[$1] += $2; c[$1]++ } END { for (e in n) printf "%-6s %6d lines in %d files\n", e, n[e], c[e] }' | sort -k2 -rn)
    heading "directories excluded from the pattern sections (present = code nobody has read)"
    for f in "${SKIP_DIRS[@]}"; do
        [ "$f" = ".git" ] && continue
        (cd "$ROOT" && find . -type d -name "$f" -not -path './.git/*' 2>/dev/null | sed 's|^\./||' | while read -r d; do
            printf '%s (%s files)\n' "$d" "$(find "$d" -type f 2>/dev/null | wc -l)"
        done)
    done
    heading "compiled binaries, by magic number (opaque code: where is the source, who built it?)"
    (cd "$ROOT" && find . -path ./.git -prune -o -type f -print 2>/dev/null | sed 's|^\./||' | while read -r f; do
        m="$(magic "$f")"
        case "$m" in
            7f454c46) printf 'ELF        %s\n' "$f" ;;
            4d5a*) printf 'PE/DOS     %s\n' "$f" ;;
            cffaedfe | cefaedfe | cafebabe) printf 'Mach-O/JVM %s\n' "$f" ;;
            0061736d) printf 'WebAssembly %s\n' "$f" ;;
        esac
    done | head -60)
    heading "object files, libraries, bytecode and archives"
    grep -E '\.(o|so|a|dylib|dll|pyc|class|jar|wasm|zip|tar|gz|tgz|xz|bz2|7z|whl|deb|rpm|AppImage)$' "$OUT/snapshots/own-files.list" | head -40
    heading "files with the executable bit"
    (cd "$ROOT" && while read -r f; do [ -x "$f" ] && printf '%s\n' "$f"; done < "$OUT/snapshots/own-files.list" | head -60)
    heading "setuid or setgid files"
    (cd "$ROOT" && find . -path ./.git -prune -o -type f \( -perm -4000 -o -perm -2000 \) -print 2>/dev/null | sed 's|^\./||')
    heading "symlinks (a link out of the folder pulls in code that is not under review)"
    (cd "$ROOT" && find . -path ./.git -prune -o -type l -print 2>/dev/null | sed 's|^\./||' | while read -r f; do
        printf '%s -> %s\n' "$f" "$(readlink "$f")"
    done | head -40)
    heading "hidden files"
    grep -E '(^|/)\.[^/]+$' "$OUT/snapshots/own-files.list" | head -30
    heading "files over 1 MiB"
    (cd "$ROOT" && find . -path ./.git -prune -o -type f -size +1024k -print 2>/dev/null | sed 's|^\./||' | head -20)
    heading "files on disk that git does not track (built or dropped locally, not what upstream ships)"
    is_git && g ls-files --others 2>/dev/null | head -40
    heading "world-writable files"
    (cd "$ROOT" && find . -path ./.git -prune -o -type f -perm -0002 -print 2>/dev/null | sed 's|^\./||' | head -20)
    # Content digest of every file, for the next audit to diff against.
    (cd "$ROOT" && find . -path ./.git -prune -o -type f -print 2>/dev/null | sed 's|^\./||' | sort | while read -r f; do
        mode="$(sha256sum "$f" 2>/dev/null | cut -d' ' -f1)"
        printf '%s  %s\n' "$mode" "$f"
    done) > "$OUT/snapshots/tree.sha256"
    printf '\ndigest of %s files written to snapshots/tree.sha256\n' "$(wc -l < "$OUT/snapshots/tree.sha256")"
}

s02_execution() {
    local f
    hits "QML process launchers (Process, execDetached, command arrays)" \
        '\bProcess[[:space:]]*\{|execDetached|startDetached|Quickshell\.exec|(^|[^A-Za-z])command[[:space:]]*:'
    hits "shell interpreters invoked with -c (the command is a string: check how it is built)" \
        '"(ba|z|da|fi)?sh"[[:space:]]*,[[:space:]]*"-[a-z]*c"|\b(ba|z)?sh[[:space:]]+-[a-z]*c\b|/bin/(ba)?sh'
    hits "shell command strings built from variables (injection candidates)" \
        '("-[a-z]*c"|sh -c|bash -c).*(\+|\$\{|%[sv]|Sprintf|format\(|`)'
    hits "process execution in helper code (Go, Python, JS, C++, Rust)" \
        'os/exec|exec\.Command|subprocess|os\.system|os\.popen|child_process|\bspawn(Sync)?\(|\bexecv?p?e?\(|popen\(|\bsystem\(|Runtime\.getRuntime|Command::new|QProcess'
    hits "privilege escalation" \
        '\b(sudo|pkexec|doas)\b|\bsu -|setcap|chmod[[:space:]]+[ug]?\+s|chown[[:space:]]+root|polkit|sudoers'
    hits "download-and-run and package installs at runtime or install time" \
        '(curl|wget)[^|;&]*[|][[:space:]]*(sudo[[:space:]]+)?(ba)?sh|bash[[:space:]]+<\(|go install [^ ]+@|npm (i|install) -g|pip3? install|cargo install|pacman -S|yay -S|omarchy pkg|uv tool install|npx |bunx ' 60
    heading "install instructions in the documentation (what the author tells the user to run)"
    (cd "$ROOT" && grep -rnEI "${GREP_EXCLUDES[@]}" --include='*.md' --include='*.txt' -e '(curl|wget) |sudo |chmod \+x|\./[a-z_-]+\.sh|make install|omarchy plugin add|systemctl' . 2>/dev/null | sed 's|^\./||' | cut -c1-220 | head -40)
    heading "scripts and build files (run by the user or the installer; each needs reading in full)"
    grep -E '(\.(sh|bash|zsh|fish|ps1|bat)$|(^|/)(Makefile|makefile|justfile|Justfile|PKGBUILD|Dockerfile|Containerfile|CMakeLists\.txt|setup\.py|build\.[a-z]+|install[^/]*|postinstall[^/]*|configure)$)' "$OUT/snapshots/own-files.list"
    heading "package.json scripts (npm runs install hooks automatically)"
    (cd "$ROOT" && grep -E '(^|/)package\.json$' "$OUT/snapshots/own-files.list" | while read -r f; do
        printf '%s:\n' "$f"
        if have jq; then jq -r '(.scripts // {}) | to_entries[] | "  \(.key): \(.value)"' "$f" 2>/dev/null; else grep -n '"scripts"' -A 12 "$f"; fi
    done)
    heading "contents of shell scripts and build files (first 120 lines each)"
    (cd "$ROOT" && grep -E '(\.(sh|bash)$|(^|/)(Makefile|makefile|justfile|Justfile|PKGBUILD)$)' "$OUT/snapshots/own-files.list" | head -12 | while read -r f; do
        printf -- '----- %s (%s lines)\n' "$f" "$(wc -l < "$f")"
        head -120 "$f"
    done)
}

s03_network() {
    hits "network calls from QML and JavaScript" \
        'XMLHttpRequest|\bfetch[[:space:]]*\(|WebSocket|Qt\.openUrlExternally|NetworkAccessManager|QNetwork|source[[:space:]]*:[[:space:]]*"https?:'
    hits "network use in helper code" \
        'net/http|http\.(Get|Post|Head|NewRequest|Client|ListenAndServe)|net\.(Dial|Listen)|\brequests\.|urllib|aiohttp|httpx|axios|node-fetch|\bsocket\.|grpc|websocket|reqwest|libcurl|QTcpSocket|QUdpSocket'
    hits "network command-line tools" '\b(curl|wget|nc|ncat|socat|ssh|scp|sftp|rsync|ftp|telnet)\b'
    hits "listening sockets and bind addresses (who can connect?)" \
        'ListenAndServe|net\.Listen|\.listen\(|bind\(|0\.0\.0\.0|INADDR_ANY|\[::\]|localhost:[0-9]+|127\.0\.0\.1:[0-9]+|\.sock\b|Socket[[:space:]]*\{|IpcHandler'
    heading "every host the code names (count, host)"
    (cd "$ROOT" && grep -rhoEI "${GREP_EXCLUDES[@]}" -e 'https?://[A-Za-z0-9._~%@:-]+' . 2>/dev/null | sed -E 's#^https?://##; s#^[^@/]*@##; s#:[0-9]+$##' | tr 'A-Z' 'a-z' | sort | uniq -c | sort -rn | head -60)
    hits "plain http:// URLs (no transport security)" 'http://[A-Za-z0-9]' 30
    hits "literal IP addresses" '\b([0-9]{1,3}\.){3}[0-9]{1,3}\b' 30
    hits "transport security switched off" \
        'InsecureSkipVerify|verify[[:space:]]*=[[:space:]]*False|rejectUnauthorized[^,;]*false|--insecure|curl[^|;]* -k\b|NODE_TLS_REJECT_UNAUTHORIZED|ssl[._-]?verify[^,;]*(false|0)|StrictHostKeyChecking[= ]no' 30
    hits "telemetry, analytics and crash reporting" \
        'telemetry|analytics|sentry|posthog|mixpanel|segment\.(io|com)|amplitude|crashlytics|datadog|\btrack(Event)?\(|phone.?home|beacon' 30
    hits "timers and polling (background traffic the user does not trigger)" \
        'Timer[[:space:]]*\{|interval[[:space:]]*:|setInterval|time\.(NewTicker|Tick)|repeat[[:space:]]*:[[:space:]]*true' 40
}

s04_data_access() {
    hits "paths to credentials, browsers, keys and other private data" \
        '\.ssh\b|\.gnupg|\.aws\b|\.kube\b|\.netrc|\.git-credentials|\.config/(chromium|google-chrome|BraveSoftware|vivaldi|microsoft-edge|1Password|op|gh|glab-cli|Claude|rclone|Signal|discord)|\.mozilla|Cookies\b|Login Data|Local State|keyrings|secret-tool|libsecret|org\.freedesktop\.secrets|gnome-keyring|kwallet|\bop (read|item|signin|run)\b|(^|[^A-Za-z])\.env\b|id_(rsa|ed25519|ecdsa)|wallet|seed.?phrase|mnemonic|/etc/(passwd|shadow|sudoers)|/proc/[a-z0-9$]+/(environ|mem|cmdline|maps)|_history\b|TelegramDesktop|\.claude\b|\.codex\b|\.password-store|\.local/share/(keyrings|Trash)'
    hits "file reads and writes" \
        'FileView[[:space:]]*\{|\.setText\(|writeFile|readFile|os\.(Open|OpenFile|ReadFile|WriteFile|Remove|RemoveAll|Rename|Chmod|MkdirAll)|ioutil\.|\bopen\([^)]*["'"'"'][wax]|fs\.(read|write|unlink|rm|append)|shutil\.|\brm -r?f|\bunlink\(|std::(fs|ofstream)'
    hits "environment and identity lookups" \
        'Quickshell\.env|os\.Getenv|os\.Environ|process\.env|os\.environ|getenv\(|\bwhoami\b|hostname|machine-id|/etc/os-release|\buname\b|user\.Current'
    hits "clipboard, screen, microphone, camera and keyboard access" \
        'wl-paste|wl-copy|cliphist|Clipboard|\bgrim\b|\bslurp\b|wf-recorder|ScreencopyView|screencopy|omarchy capture|screenrecord|pw-record|pw-cat|arecord|parecord|/dev/video|v4l2|\bwtype\b|ydotool|libinput|evdev|/dev/input|/dev/uinput|WlrKeyboardFocus\.Exclusive|keyboardFocus'
    hits "session bus and desktop control" \
        'dbus|DBus|busctl|gdbus|qdbus|org\.freedesktop|loginctl|hyprctl|notify-send|wpctl|playerctl|bluetoothctl|nmcli|tailscale'
    heading "possible hardcoded credentials (values masked; the file and line are what matter)"
    (cd "$ROOT" && grep -rnEI "${GREP_EXCLUDES[@]}" -e '(api[_-]?key|secret|token|passw(or)?d|bearer|client[_-]?secret|private[_-]?key)["'"'"']?[[:space:]]*[:=][[:space:]]*["'"'"'][^"'"'"' ]{8,}' -e '-----BEGIN [A-Z ]*PRIVATE KEY-----' -e '://[^/@ :"]+:[^/@ "]+@' . 2>/dev/null | sed 's|^\./||' | cut -c1-200 | head -30)
    heading "gitleaks (local scan of the working tree, values redacted)"
    if have gitleaks; then
        t gitleaks detect --no-git --redact --no-banner --source "$ROOT" --report-format json --report-path "$OUT/snapshots/gitleaks.json" >/dev/null 2>&1
        if [ -s "$OUT/snapshots/gitleaks.json" ] && have jq; then
            jq -r '.[] | "\(.RuleID)\t\(.File):\(.StartLine)"' "$OUT/snapshots/gitleaks.json" 2>/dev/null | sed "s|$ROOT/||" | sort | uniq -c | head -30
            printf 'findings: %s\n' "$(jq 'length' "$OUT/snapshots/gitleaks.json" 2>/dev/null)"
        else
            printf 'no findings reported\n'
        fi
    else
        printf '(gitleaks: not installed)\n'
    fi
}

s05_dynamic_code() {
    local f
    hits "code built or loaded at run time" \
        '\beval[[:space:]]*\(|new Function[[:space:]]*\(|Qt\.createQmlObject|Qt\.createComponent|Loader[[:space:]]*\{|setSource\(|importScripts|Qt\.include|\bexec\(compile|__import__|importlib|\bdlopen|LD_PRELOAD|LD_LIBRARY_PATH|\bptrace|plugin\.Open|vm\.(run|Script)|require\([^"'"'"']'
    hits "encoding and decoding that can hide a payload" \
        '\batob\(|\bbtoa\(|fromCharCode|base64 (-d|--decode)|b64decode|base64\.StdEncoding\.Decode|base64\.URLEncoding\.Decode|Buffer\.from\([^)]*base64|\bunescape\(|decodeURIComponent\(escape|\bxxd -r|openssl enc|\bgunzip\b|zlib\.decompress|\brot13'
    hits "self-update and code fetched after install" \
        'git (pull|fetch|clone)|omarchy plugin (add|update|install)|self.?update|auto.?update|releases/(latest|download)|download[A-Za-z]*(Binary|Release|Update)|go run [^ ]*@|update.?check'
    heading "long base64-looking strings (160+ characters)"
    (cd "$ROOT" && grep -rnEI "${GREP_EXCLUDES[@]}" --exclude='*.md' -e '[A-Za-z0-9+/]{160,}={0,2}' . 2>/dev/null | sed 's|^\./||' | cut -c1-120 | head -20)
    heading "hex or escape-sequence blobs"
    (cd "$ROOT" && grep -rnEI "${GREP_EXCLUDES[@]}" --exclude='*.md' -e '(\\x[0-9a-fA-F]{2}){16,}' -e '(\\u[0-9a-fA-F]{4}){12,}' -e '(0x[0-9a-fA-F]{2},[[:space:]]*){24,}' . 2>/dev/null | sed 's|^\./||' | cut -c1-120 | head -20)
    heading "very long lines in code files (minified or generated: file, line, length)"
    (cd "$ROOT" && while read -r f; do
        case "$f" in *.qml | *.js | *.mjs | *.ts | *.go | *.py | *.sh | *.lua)
            awk -v f="$f" 'length($0) > 1500 { printf "%s:%d: %d characters\n", f, NR, length($0) }' "$f" 2>/dev/null ;;
        esac
    done < "$OUT/snapshots/own-files.list" | head -20)
    heading "invisible and direction-control Unicode in code (can hide or reorder what a reviewer sees)"
    if printf 'x' | grep -qP 'x' 2>/dev/null; then
        (cd "$ROOT" && grep -rnPI "${GREP_EXCLUDES[@]}" --exclude='*.md' -e '[\x{200B}-\x{200F}\x{202A}-\x{202E}\x{2060}-\x{2064}\x{2066}-\x{2069}\x{FEFF}]' . 2>/dev/null | sed 's|^\./||' | cut -c1-80 | head -20)
    else
        printf '(grep -P unavailable: not checked)\n'
    fi
    heading "code files containing non-ASCII bytes (look for look-alike characters in identifiers and URLs)"
    (cd "$ROOT" && while read -r f; do
        case "$f" in *.qml | *.js | *.mjs | *.ts | *.go | *.py | *.sh | *.lua)
            n="$(LC_ALL=C grep -c '[^ -~	]' "$f" 2>/dev/null)"
            [ "${n:-0}" -gt 0 ] && printf '%s: %s lines\n' "$f" "$n" ;;
        esac
    done < "$OUT/snapshots/own-files.list" | head -40)
    echo "dynamic-code section complete"
}

s06_ui_injection() {
    local f texts formats
    texts="$(cd "$ROOT" && grep -rhoEI "${GREP_EXCLUDES[@]}" --include='*.qml' -e '(^|[^A-Za-z0-9_.])Text[[:space:]]*\{' . 2>/dev/null | grep -c '')"
    formats="$(cd "$ROOT" && grep -rhoEI "${GREP_EXCLUDES[@]}" --include='*.qml' -e 'textFormat[[:space:]]*:' . 2>/dev/null | grep -c '')"
    printf 'Text elements: %s\nwith textFormat: %s\n' "$texts" "$formats"
    printf 'A Text without textFormat renders markup found in its string. That only matters where the\nstring comes from outside the plugin (network, files, IPC, command output, settings).\n'
    heading "per file: Text elements against textFormat settings (files where some Text has none)"
    (cd "$ROOT" && grep -E '\.qml$' "$OUT/snapshots/own-files.list" | while read -r f; do
        a="$(grep -oE '(^|[^A-Za-z0-9_.])Text[[:space:]]*\{' "$f" 2>/dev/null | grep -c '')"
        b="$(grep -oE 'textFormat[[:space:]]*:' "$f" 2>/dev/null | grep -c '')"
        [ "$a" -gt "$b" ] && printf '%s: %s Text, %s textFormat\n' "$f" "$a" "$b"
    done | head -60)
    hits "rich text, markdown and link handling" \
        'Text\.(RichText|StyledText|MarkdownText|AutoText)|onLinkActivated|onLinkHovered|linkColor|TextEdit[[:space:]]*\{|TextArea[[:space:]]*\{' 40 --include='*.qml'
    hits "web content embedded in the shell" 'WebEngineView|WebView|QtWebEngine|QtWebView|loadHtml' 20
    hits "images and components loaded from a computed source" \
        '(source|icon|iconSource)[[:space:]]*:[[:space:]]*[^"'"'"'[:space:]]' 40 --include='*.qml'
    hits "notifications and tooltips fed with dynamic text" 'notify-send|Notification[[:space:]]*\{|tooltip(Text)?[[:space:]]*:' 40
}

s07_persistence() {
    local f
    hits "services, autostart and scheduled jobs" \
        'systemctl|systemd/user|\.service\b|\.timer\b|WantedBy|autostart|crontab|/etc/cron|\bat now\b|nohup|setsid|disown|daemon(ize)?\b' 50
    hits "writes to shell start-up files and desktop configuration" \
        '\.bashrc|\.bash_profile|\.profile\b|\.zshrc|\.config/hypr|hyprland\.(lua|conf)|bindings\.lua|autostart\.lua|hyprctl (keyword|dispatch exec)|omarchy/hooks|omarchy hook|shell\.json|omarchy-menu|uwsm|env\.d|mimeapps|xdg-mime|xdg-settings|\.local/share/applications|\.desktop\b' 50
    hits "system-level changes" '/etc/|/usr/(local/)?(bin|lib|share)|udev|modprobe|sysctl|/sys/|ufw |iptables|nft ' 40
    hits "commands the plugin exposes to other local programs (IpcHandler targets, global shortcuts)" \
        'IpcHandler|target[[:space:]]*:[[:space:]]*"|GlobalShortcut|omarchy-shell -q|qs ipc' 40
    heading "unit files, desktop entries and hook scripts shipped in the plugin"
    grep -E '\.(service|timer|socket|path|desktop|rules)$|(^|/)hooks?/' "$OUT/snapshots/own-files.list" | head -20
    (cd "$ROOT" && grep -E '\.(service|timer|socket|desktop)$' "$OUT/snapshots/own-files.list" | head -6 | while read -r f; do
        printf -- '----- %s\n' "$f"
        head -40 "$f"
    done)
}

s08_dependencies() {
    local f
    heading "dependency manifests and lockfiles"
    (cd "$ROOT" && find . -path ./.git -prune -o -path '*/node_modules' -prune -o -type f \( -name go.mod -o -name go.sum -o -name package.json \
        -o -name package-lock.json -o -name 'bun.lock*' -o -name yarn.lock -o -name pnpm-lock.yaml -o -name 'requirements*.txt' \
        -o -name pyproject.toml -o -name uv.lock -o -name poetry.lock -o -name Cargo.toml -o -name Cargo.lock \
        -o -name CMakeLists.txt -o -name 'conanfile*' -o -name vcpkg.json \) -print 2>/dev/null | sed 's|^\./||' | sort)
    heading "Go modules: requirements and replace directives (a replace can swap in other code)"
    (cd "$ROOT" && find . -path ./.git -prune -o -name go.mod -print 2>/dev/null | while read -r f; do
        printf '%s: go %s, %s direct, %s indirect\n' "${f#./}" "$(sed -nE 's/^go ([0-9.]+).*/\1/p' "$f" | head -1)" \
            "$(grep -cE '^[[:space:]]+[^ ]+ v[0-9]' "$f" | head -1)" "$(grep -c '// indirect' "$f")"
        grep -nE '^(replace|toolchain)|=>' "$f"
        grep -E '^[[:space:]]+[^ ]+ v[0-9][^/]*$' "$f" | grep -v '// indirect' | sed 's/^[[:space:]]*/  /' | head -40
    done)
    heading "JavaScript packages: dependencies (git and URL sources bypass the registry)"
    (cd "$ROOT" && find . -path ./.git -prune -o -path '*/node_modules' -prune -o -name package.json -print 2>/dev/null | while read -r f; do
        printf '%s:\n' "${f#./}"
        if have jq; then
            jq -r '[(.dependencies // {}), (.devDependencies // {}), (.optionalDependencies // {})] | add | to_entries[] | "  \(.key) \(.value)"' "$f" 2>/dev/null | head -60
        else
            grep -nE '"(dependencies|devDependencies)"' -A 30 "$f" | head -60
        fi
    done)
    heading "Python requirements (unpinned lines install whatever is newest)"
    (cd "$ROOT" && find . -path ./.git -prune -o \( -name 'requirements*.txt' -o -name pyproject.toml \) -print 2>/dev/null | while read -r f; do
        printf '%s:\n' "${f#./}"
        grep -vE '^[[:space:]]*(#|$)' "$f" | head -40 | sed 's/^/  /'
    done)
    heading "manifests without a lockfile beside them"
    (cd "$ROOT" && find . -path ./.git -prune -o -path '*/node_modules' -prune -o -type f \( -name go.mod -o -name package.json -o -name Cargo.toml \) -print 2>/dev/null | while read -r f; do
        d="$(dirname "$f")"
        case "$(basename "$f")" in
            go.mod) [ -f "$d/go.sum" ] || grep -qcE '^[[:space:]]+[^ ]+ v[0-9]|^require ' "$f" && [ ! -f "$d/go.sum" ] && printf '%s: no go.sum\n' "${f#./}" ;;
            package.json) ls "$d"/package-lock.json "$d"/bun.lock* "$d"/yarn.lock "$d"/pnpm-lock.yaml >/dev/null 2>&1 || printf '%s: no lockfile\n' "${f#./}" ;;
            Cargo.toml) [ -f "$d/Cargo.lock" ] || printf '%s: no Cargo.lock\n' "${f#./}" ;;
        esac
    done)
    heading "QML and JavaScript imports (each module is a capability the plugin can use)"
    (cd "$ROOT" && grep -rhEI "${GREP_EXCLUDES[@]}" --include='*.qml' --include='*.js' --include='*.mjs' -e '^[[:space:]]*(import|\.import|\.pragma)[[:space:]]' . 2>/dev/null | sed -E 's/^[[:space:]]+//; s/[[:space:]]+as[[:space:]]+[A-Za-z_]+$//' | sort | uniq -c | sort -rn | head -50)
    heading "licence files"
    grep -iE '(^|/)(licen[cs]e|copying|notice)[^/]*$' "$OUT/snapshots/own-files.list"
    echo "dependency section complete"
}

s09_runtime() {
    local pids pid d
    case "$ROOT" in
        "$HOME/.config/omarchy/plugins/"*) ;;
        *)
            if [ ! -e "$HOME/.config/omarchy/plugins/$PLUGIN_ID" ] && [ ! -e "$HOME/.config/omarchy/plugins/$SHORT_NAME" ]; then
                printf 'not installed on this machine: nothing to observe at run time\n'
                return 0
            fi
            printf 'installed through a link from ~/.config/omarchy/plugins\n'
            ;;
    esac
    heading "state in the shell (omarchy plugin list)"
    if have omarchy-plugin-list && have jq; then
        t omarchy-plugin-list --json 2>/dev/null | jq -c --arg id "$PLUGIN_ID" '.[] | select(.id == $id)'
    else
        printf '(omarchy-plugin-list or jq: not installed)\n'
    fi
    heading "settings for this plugin in ~/.config/omarchy/shell.json"
    if [ -r "$HOME/.config/omarchy/shell.json" ]; then
        grep -nF -A 12 "\"$PLUGIN_ID\"" "$HOME/.config/omarchy/shell.json" 2>/dev/null | head -60
    fi
    heading "processes started from the plugin folder"
    pids=""
    if have pgrep; then
        pgrep -af -- "$ROOT" 2>/dev/null | grep -v 'scan.sh' | cut -c1-200
        [ "$TARGET" != "$ROOT" ] && pgrep -af -- "$TARGET" 2>/dev/null | grep -v 'scan.sh' | cut -c1-200
        pids="$(pgrep -f -- "$ROOT" 2>/dev/null | tr '\n' ' ')"
    fi
    heading "sockets those processes listen on"
    if have ss && [ -n "$pids" ]; then
        for pid in $pids; do t ss -Hltnup 2>/dev/null | grep "pid=$pid," | awk '{ print $1, $5, $NF }'; done | sort -u
    fi
    heading "user services and autostart entries that reference the plugin"
    grep -rlF -e "$ROOT" -e "$PLUGIN_ID" "$HOME/.config/systemd/user" "$HOME/.config/autostart" 2>/dev/null | head -10
    heading "data the plugin keeps outside its folder (name matches; mode, owner, size)"
    for d in "$HOME/.local/state" "$HOME/.local/share" "$HOME/.cache" "$HOME/.config" "${XDG_RUNTIME_DIR:-/run/user/$(id -u)}"; do
        [ -d "$d" ] && find "$d" -maxdepth 2 \( -iname "*$SHORT_NAME*" -o -iname "*$PLUGIN_ID*" \) -not -path "$HOME/.config/omarchy/plugins/*" -not -path "$STATE_DIR/*" 2>/dev/null
    done | sort -u | head -20 | while read -r d; do
        ls -ld "$d" 2>/dev/null | awk '{ print $1, $3, $5, $NF }'
    done
    heading "stored files readable by other users, or named like credentials"
    for d in "$HOME/.local/state" "$HOME/.local/share" "$HOME/.cache" "$HOME/.config"; do
        [ -d "$d" ] && find "$d" -maxdepth 2 \( -iname "*$SHORT_NAME*" -o -iname "*$PLUGIN_ID*" \) -not -path "$HOME/.config/omarchy/plugins/*" -not -path "$STATE_DIR/*" 2>/dev/null
    done | sort -u | head -10 | while read -r d; do
        find "$d" -maxdepth 4 -type f \( -perm -0004 -o -perm -0040 -o -iname '*token*' -o -iname '*session*' -o -iname '*cookie*' -o -iname '*cred*' -o -iname '*auth*' -o -iname '*.db' -o -iname '*.sqlite*' -o -iname '*key*' \) 2>/dev/null | head -30 | while read -r f; do
            ls -l "$f" 2>/dev/null | awk '{ print $1, $5, $NF }'
        done
    done
    heading "journal lines from the shell that name the plugin, this boot (last 30)"
    if have journalctl; then
        t journalctl --user -b 0 --no-pager -o short 2>/dev/null | grep -F -e "$PLUGIN_ID" -e "plugins/$SHORT_NAME" | tail -30 | cut -c1-220
    fi
    echo "runtime section complete"
}

s10_changes() {
    printf '%s\n' "$COMMIT" > "$OUT/snapshots/commit"
    if [ -z "$PREVIOUS_RUN" ] || [ ! -f "$PREVIOUS_RUN/snapshots/tree.sha256" ]; then
        printf 'no previous scan of %s: everything in the folder is unreviewed, and this run is the baseline for the next one\n' "$PLUGIN_ID"
        printf 'previous report: %s\n' "${PREVIOUS_REPORT:-none}"
        return 0
    fi
    local prev_commit
    prev_commit="$(cat "$PREVIOUS_RUN/snapshots/commit" 2>/dev/null || echo nogit)"
    printf 'previous scan: %s\nprevious commit: %s\ncurrent commit: %s\n' "$PREVIOUS_RUN" "$prev_commit" "$COMMIT"
    printf 'previous report: %s\n' "${PREVIOUS_REPORT:-none}"
    [ -n "$PREVIOUS_REPORT" ] || printf 'A scan is not a review: with no report, unchanged files are still unreviewed.\n'
    heading "files changed, added and removed since the previous scan (by content digest)"
    awk 'NR == FNR { old[substr($0, 67)] = $1; next }
         { f = substr($0, 67); if (!(f in old)) print "added: " f; else if (old[f] != $1) print "changed: " f; seen[f] = 1 }
         END { for (f in old) if (!(f in seen)) print "removed: " f }' \
        "$PREVIOUS_RUN/snapshots/tree.sha256" "$OUT/snapshots/tree.sha256" | sort | head -200
    if is_git && [ "$prev_commit" != "nogit" ] && [ "$prev_commit" != "$COMMIT" ] && g cat-file -e "$prev_commit" 2>/dev/null; then
        heading "commits since the previous scan"
        g log --format='%h %ad %an | %s' --date=short "$prev_commit..HEAD" 2>/dev/null | cut -c1-160 | head -60
        heading "diff summary since the previous scan"
        g diff --stat "$prev_commit" HEAD 2>/dev/null | tail -40
    fi
}

# ---------------------------------------------------------------------------

: > "$OUT/INDEX.txt"

run_section() {
    local name="$1" func="$2" file
    file="$OUT/$name.txt"
    {
        printf '# %s\n' "$name"
        "$func"
        printf '\n'
    } 2>&1 | redact > "$file"
    printf '%-22s %6s lines\n' "$name.txt" "$(wc -l < "$file")" >> "$OUT/INDEX.txt"
    printf 'scanned %s\n' "$name"
}

run_section 00-identity s00_identity
run_section 01-files s01_files
run_section 02-execution s02_execution
run_section 03-network s03_network
run_section 04-data-access s04_data_access
run_section 05-dynamic-code s05_dynamic_code
run_section 06-ui-injection s06_ui_injection
run_section 07-persistence s07_persistence
run_section 08-dependencies s08_dependencies
run_section 09-runtime s09_runtime
run_section 10-changes s10_changes

printf '%s\n' "$OUT"
