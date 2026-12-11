# Omarchy plugin audit checklist

Eleven areas, in the order of the scanner's section files, then two that only
reading the code can answer. For each: what to establish, what a problem looks
like, why it matters. An area with nothing to report still gets a line in the
report ("no process execution anywhere in the plugin"), because the absence of
a capability is the most useful thing an owner can learn.

Contents: 1 Identity and provenance · 2 Files · 3 Code execution · 4 Network ·
5 Data access · 6 Dynamic and hidden code · 7 UI injection · 8 Persistence and
system changes · 9 Dependencies and build · 10 Runtime state · 11 Changes
since the last scan · 12 Claims against behaviour · 13 Hostile-input walk

## 1. Identity and provenance (`00-identity.txt`)

Establish who wrote it, where it comes from, and exactly which version is
under review.

- Manifest: id, author, version, kinds, entry points. Does the id match the
  folder name and the `<username>.<name>` convention? Does every entry point
  exist? Does `omarchy plugin validate` pass? Do the declared settings and
  their defaults turn on anything sensitive by default (a provider, telemetry,
  a background refresh)?
- Git: remote URL, HEAD commit, branch. Is the remote the repository the user
  thinks it is (typo-squatted owner or name)? Is the tree dirty, so that what
  runs is not what upstream published? Who modified it locally and why?
- History: number of commits, age, number of authors, last activity. A single
  squashed commit, a repository created days ago, or a sudden change of author
  before a large commit are not proof of anything but lower the trust the
  reading must make up for. Read the subjects of the last 20 commits; open any
  that touches execution, network or build files with `git show`.
- `.git/config` of the checkout: `core.fsmonitor`, `core.hooksPath`,
  `core.sshCommand`, `core.pager`, filters, aliases and `url.*.insteadOf` can
  all run programs or redirect fetches. Active hooks in `.git/hooks` likewise.
  Submodules pull code from a second place: each is in scope.
- A plugin folder that is a symlink: audit the target, and note who can write
  to it (a package in `/usr/share` is the distribution's; a checkout in a home
  directory is whoever edits it).

## 2. Files (`01-files.txt`)

Establish that everything in the folder is accounted for.

- Compiled binaries, object files, archives, bytecode. For each: is the source
  in the repository, was it built locally (untracked in git) or shipped by the
  author (tracked)? A tracked binary cannot be reviewed; it is High unless it
  can be shown to match a build from the reviewed source. For Go binaries
  `go version -m <file>` lists the module versions compiled in without running
  the binary; compare them with `go.mod`.
- Executable bit on files that have no reason to be executable; setuid or
  setgid bits anywhere (Critical); world-writable files that the shell loads.
- Symlinks leaving the folder; hidden files; files far larger than their
  purpose explains; images or fonts that are not what their extension says.
- Directories the scanner left out of its pattern sections (`node_modules`,
  `vendor`, `dist`, `build`): third-party or generated code that nobody read.
  Either review them, or tie them to a lockfile and say they were not read.

## 3. Code execution (`02-execution.txt`)

Establish every program the plugin starts, with which arguments, and where
each argument comes from.

- List every `Process`, `execDetached` and helper-side `exec`. For each: the
  program, whether it is an absolute path, a name resolved through `PATH`, or
  a file inside the plugin folder; when it runs (load, timer, click).
- Shell with `-c`: the command is a string. Trace every piece concatenated or
  interpolated into it back to its origin. Text from the network, a file, a
  setting, a window title, a notification, a device name or a chat message
  reaching a shell string is command injection (High, Critical when the text
  is controlled by a remote party). An argument array without a shell is the
  safe form; check it is not handed to `sh -c` one layer down.
- Privilege: `sudo`, `pkexec`, polkit rules, sudoers files, `setcap`. A bar
  plugin has no business being root; any of these needs a specific,
  documented reason and is at least High without one.
- Install and build path: read every script and Makefile whole. What does it
  download, from where, pinned to what (a tag is mutable; a commit hash or a
  checksum is not)? A download piped straight into a shell, `go install …@latest`, `npm install` with
  lifecycle scripts, and "download the latest release binary" all mean the
  code that runs is not the code that was reviewed.
- What the README tells the user to run by hand is part of the attack surface.

## 4. Network (`03-network.txt`)

Establish every remote endpoint, what is sent to it, when, and whether the
user can tell and can turn it off.

- Build the complete host list and explain each host. A host the feature does
  not need is a finding; so is a host reached through a computed URL the scan
  cannot show (string concatenation, a setting, a redirect that is followed).
- For each request: method, what goes into the URL, headers and body. Look for
  identifiers (hostname, username, machine-id, hardware ids), file contents,
  window titles, clipboard, message text. Disclosed and needed is Info;
  undisclosed is High; unrelated to the feature is Critical.
- Transport: plain `http://`, disabled certificate checks, `ssh` with host-key
  checking off. Credentials in URLs.
- Timing: requests fired by a timer happen whether or not the widget is used.
  Interval, whether the widget stops when hidden or disabled, whether there is
  a setting.
- Listeners: any socket the plugin or its helper opens. A Unix socket: path,
  mode, and what a local process that connects can make it do without
  authenticating. A TCP or UDP listener: bind address (`127.0.0.1` against
  `0.0.0.0`), port, protocol, authentication. Anything listening beyond
  loopback is High before further reading.
- Responses: size limits, timeouts, validation before use. A response that is
  written to disk, executed, used as a path or rendered as markup carries on
  into areas 3, 5 and 7.

## 5. Data access (`04-data-access.txt`)

Establish what private data the plugin reads, writes and keeps.

- Reads outside its own folder and its own state directory. Browser profiles
  and cookie stores, SSH and GPG keys, keyrings, password managers, cloud and
  agent credentials, shell history, other applications' session files,
  `/proc/<pid>/environ`: each needs a reason the feature makes obvious.
- Writes and deletes: paths built from external input (traversal with `..`,
  absolute paths, symlink following), recursive deletes, overwriting files it
  does not own.
- What it stores: tokens, sessions, message history, caches. Where, with which
  mode, encrypted or not, removed on uninstall or left behind. A token in a
  world-readable file is High. Use `09-runtime.txt` for the modes; do not open
  the stored files.
- Sensors and input: clipboard, screen capture, microphone, camera, synthetic
  key or pointer events, exclusive keyboard focus. Each is at least Info and
  must be user-triggered and visible.
- Hardcoded credentials and gitleaks findings: whose are they, and do they
  grant the author access to an account the user's data flows through?
- Logging: does it print message text, tokens or URLs with credentials to the
  journal, where every local process of the user can read them?

## 6. Dynamic and hidden code (`05-dynamic-code.txt`)

Establish that the code that was read is the code that runs.

- `eval`, `new Function`, `Qt.createQmlObject`, `Loader` or
  `Qt.createComponent` with a computed source, `importlib`, `dlopen`,
  `plugin.Open`: where does the text or path come from? From the network or a
  writable file is Critical.
- Decoding next to execution: base64 or hex decoded and then run, written to
  an executable file, or passed to a shell.
- Long encoded strings, hex blobs, minified one-line files, files that do not
  match the style of the rest. Decode literals by hand to see what they are
  (`base64 -d` on a copied literal is reading, not execution).
- Invisible or direction-control Unicode in code, look-alike characters in
  identifiers and host names.
- Self-update: a plugin that pulls, clones or downloads newer code on its own
  removes the user's chance to review it. At least High.
- Behaviour that depends on date, hostname, username, locale, or on whether a
  debugger, VM or CI is detected has no place in a bar widget.

## 7. UI injection (`06-ui-injection.txt`)

Establish what happens when text the plugin displays is hostile. The shell
draws the lock screen, notifications and polkit prompts too, so a plugin that
can be made to draw or load arbitrary content sits in a trusted surface.

- QML `Text` without `textFormat: Text.PlainText` interprets markup. For each
  such element, where does `text` come from? Plugin-owned literals and
  translated strings are fine. Network responses, file contents, command
  output, notification bodies, window titles, device names, chat messages are
  not: markup such as `<img src="https://…">` makes the shell fetch a remote
  resource (a tracking beacon at best), and `<a href>` with `onLinkActivated`
  opens whatever the sender chose.
- Dynamic text passed to shared components (tooltips, notifications, list
  delegates) whose inner `Text` the plugin does not control.
- `Qt.openUrlExternally` and link handlers: is the scheme checked? `file:`,
  `javascript:` and custom schemes handled by other applications are the risk.
- `Image`, `AnimatedImage`, `Loader` with a source from external data: remote
  fetches, local file probing, decoder exposure.
- `WebEngineView` or any embedded web content: a browser inside the shell
  process, High unless the content is fixed and local.
- Notification text handed to `notify-send` or a notification object: markup
  and action buttons defined by remote input.

## 8. Persistence and system changes (`07-persistence.txt`)

Establish what outlives the widget and what the plugin changes outside its
folder.

- Helper daemons: who starts them (the QML, a user unit, autostart), do they
  stop when the plugin is disabled or removed, do they restart themselves?
- systemd user units, timers, autostart entries, cron: created by the plugin
  or its installer, with or without telling the user.
- Edits to `~/.bashrc`, Hyprland configuration (bindings, autostart, exec
  rules), `shell.json`, Omarchy hooks, MIME associations, desktop entries.
  Each change is a way to run code later, outside the plugin.
- IPC surface: `IpcHandler` targets and global shortcuts are callable by any
  local process of the user through `omarchy-shell -q`. What can a caller make
  the plugin do, and with what arguments?
- System level: anything under `/etc`, `/usr`, udev, kernel parameters,
  firewall. Needs root, therefore area 3 as well.
- Uninstall: does `omarchy plugin remove` leave a daemon, a unit, stored
  credentials or configuration edits behind? Say exactly what.

## 9. Dependencies and build (`08-dependencies.txt`)

Establish what third-party code is compiled or loaded in, and how firmly it is
pinned.

- Count direct and transitive dependencies. Is each direct one plausible for
  the feature? Unknown or very young packages, names one typo away from a
  popular one, and packages fetched from a git URL or tarball instead of the
  registry deserve a look at their source.
- Lockfiles present and consistent (`go.sum`, `package-lock.json`,
  `Cargo.lock`, `uv.lock`). `replace` directives in `go.mod`, `overrides` and
  `resolutions` in `package.json`.
- Install-time code: npm lifecycle scripts, `setup.py`, `build.rs`,
  `go generate` directives. They run on the user's machine at build time.
- Known vulnerabilities: `osv-scanner --lockfile <file>` sends package names
  and versions to osv.dev. Ask first. Report by reachability where you can
  tell: a vulnerable function the plugin never calls is Low, one on the
  network path is High.
- Toolchain: which compiler or runtime version is required, and does the
  build download one?
- QML imports: `Quickshell.Io` gives processes, files and sockets;
  `Quickshell.Services.*` gives notifications, tray, MPRIS, PipeWire, UPower,
  Bluetooth; `QtWebEngine` a browser; `QtMultimedia` camera and microphone.
  An import the code never uses is a capability held in reserve: ask why.
- Licence: present, and compatible with how the user intends to use it.

## 10. Runtime state (`09-runtime.txt`; installed plugins only)

Establish what is true on this machine now, against what the code says.

- Enabled and active state, and the settings in `shell.json`: do they enable
  something the owner decided against?
- Processes running from the plugin folder: expected ones only, with the
  arguments the code would give them. `ls -l /proc/<pid>/exe` shows whether
  the binary on disk was replaced after start.
- Listening sockets of those processes: compare with area 4.
- Stored data: location, owner, mode. Anything readable by other users that
  holds a session or token.
- Journal lines from the shell naming the plugin: errors that reveal a code
  path, or secrets being logged.
- Do not probe a running helper (no test requests to its socket): that is
  using the plugin, not auditing it.

## 11. Changes since the last scan (`10-changes.txt`)

- No previous scan: the whole tree is unreviewed; say so and treat this run
  as the baseline.
- A previous scan but `previous report: none`: the comparison shows what
  changed on disk, nothing more. No review was recorded, so unchanged files
  are as unreviewed as changed ones.
- A previous report: every changed or added file is read in full; unchanged
  files may rest on that report, which is then named. A change that adds a
  capability (first network call, first process, first write outside the
  state directory, a new dependency, a new binary) is reported as such even
  when the code is clean.
- With `--update`: review the incoming commits, not only the final diff; a
  payload can be added in one commit and hidden by the next refactor.

## 12. Claims against behaviour (no scanner section)

Write down, from the manifest and README only, what the plugin says it does
and what it says it accesses. Then list what the code does. Report every
difference, in both directions: undisclosed behaviour is the classic finding,
but a documented feature with no code behind it (a "local only" claim, an
"encrypted" claim, an "opt-in" that defaults to on) matters as much.

## 13. Hostile-input walk (no scanner section)

List every source of data the plugin does not control: each remote endpoint,
each file it reads, each IPC call, each setting, each piece of desktop state
(window titles, notification text, device names, SSIDs, media metadata,
clipboard). For each, follow the value to where it ends up and name the sink:
shell string, argument, file path, URL, markup, SQL, format string, log line.
A source that reaches a dangerous sink without validation is a finding even
if no exploit is written. Sources with no dangerous sink get one line saying
so.
