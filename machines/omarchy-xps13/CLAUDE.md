# omarchy-xps13 — Workspace Instructions

This file is `machines/omarchy-xps13/CLAUDE.md` in `claude-code-config`, linked
to `~/Work/CLAUDE.md` by `./install.sh --core` on this host only. It loads on
top of the global `~/.claude/CLAUDE.md` for every session started in `~/Work`.
Edit it in the repo and push to GitLab before and after, like any config.

## What `~/Work` is

- The session folder for running and maintaining the Dell XPS 13 (`omarchy-xps13`).
- The SDLC fleet worker's clone root: the controller resolves a job's repo as
  `~/Work/<name>`, so any other directory that appears here is a worker clone
  synced from its forge. Do not hand-edit those; they are reset on dispatch.
- `claude-code-config/` is the live config checkout. The `~/.claude` symlinks
  (CLAUDE.md, agents, commands, hooks, docs, keybindings, reference-docs,
  statusline) and the per-skill links under `~/.claude/skills` point into it.
- Human checkouts live in `~/projects/<name>`, not here (27 repos at the
  2026-11-08 survey). `~/Work` holds only this config checkout, worker clones and
  the session's own output in `reports/` and `research_notes/`.

## Maintaining the laptop from here

- Anything under `~/.config` (Hyprland Lua, `omarchy/shell.json`, Foot,
  starship, hooks, plugins, themes): load the `omarchy` skill first. Never edit
  `/usr/share/omarchy`; override in `~/.config` and validate with
  `hyprctl reload && hyprctl configerrors`.
- After `omarchy update` and the reboot that follows: run the
  `post-upgrade-check` skill. Its collector keeps each run under
  `~/.local/state/post-upgrade-check/` and compares with the previous one;
  reports go to `~/Work/reports/post-upgrade-<date>-<kernel>.md`.
- A process that crashed or vanished: load the `omarchy-diagnose-crash` skill
  and start from `coredumpctl`.
- Diagnostics without root: `omarchy-debug --no-sudo --print`,
  `inxi -Fxxxz --no-sudo`, `hyprctl monitors`, `hyprctl devices`,
  `boltctl list`, `sensors`.
- Packages: `omarchy update` for the system, `omarchy pkg add` / `pacman` for
  packages, `yay` only for AUR. Never `brew`. User services via `systemctl --user`.
- Root is needed for `dmidecode`, `smartctl`, `nvme smart-log`, `snapper list`,
  the Docker socket, system-scope `systemctl` and `/etc`. The system journal is
  readable without root (`fxmartin` is in `wheel`).
  Say which command and why before running any of them, then wait.
- Omarchy's own skills live in `/usr/share/omarchy/default/agents/skills`;
  `./install.sh --core` links them into `~/.claude/skills` and Codex reads them
  from `~/.agents/skills`.

## Machine Profile

Surveyed 2026-11-08 without root; refreshed 2026-12-05 after the update to
Omarchy 4.6.0 (versions, display manager, swap, battery, disk, network,
software, services and boot log), 2026-12-06 after a 24 h checkup (user
services, Bluetooth and keyring log notes), 2026-12-09 after a log audit
(kernel, battery, journal access, Docker socket, `cos-push`, 1Password),
2026-12-10 after the update to Omarchy 4.6.1 and kernel 7.3.6-17 (versions,
mise tools, pacman hooks, `thermald` and `sshd` log notes), 2026-12-18
after omarchy-voice and `whisper-cpp` were removed (plugins, software, user
services), 2026-12-25 after the update to Omarchy 4.6.3 and kernel
7.3.10-6 (versions, swap, kernel command line, journal cap, battery, disk,
snapshots, user services, log notes), 2026-12-28 after the update to
kernel 7.3.11-1 (kernel, battery, disk, snapshots, voxtype unit, log notes)
and 2027-01-01 after a sleep-drain check (hibernation, s2idle drain, idle
suspend rule, log notes).
Refresh with `omarchy-debug --no-sudo --print`
(`omarchy debug --no-sudo --print` works too since 4.6.0),
`inxi -Fxxxz --no-sudo`, `hyprctl monitors`, `hyprctl devices`, `lsusb -t`,
`boltctl list`, `bluetoothctl devices Connected`, `pacman -Qe`.

**Identity and firmware**
- Dell XPS 13 9350, board `0MMW13` rev A01, SKU `0CC9`. BIOS 1.26.0
  (2026-09-21, installed through fwupd on 2026-11-21). UEFI 2.70, Secure Boot
  off, TPM 2.0 (`/dev/tpm0`), measured UKI.
- Omarchy 4.6.3-1 (`omarchy-version`), kernel `linux-omarchy` 7.3.11-1, systemd 262,
  Hyprland 0.57.2 under uwsm, greetd display manager (SDDM is still installed
  but disabled since 4.6.0), Limine 12.11.3 bootloader. `omarchy-boot-secure`,
  `sbctl` and `systemd-boot-omarchy-signed` are installed but Secure Boot
  stays off.
- Kernel command line: since 2026-12-19 the local
  `/etc/limine-entry-tool.d/crash-capture.conf` adds
  `efi_pstore.pstore_disable=0 softlockup_panic=1` and `systemd-pstore` is
  enabled, set up after the hard freeze of that day. `/sys/fs/pstore` and
  `/var/lib/systemd/pstore` (root) were empty on 2026-12-28.
- Locale `en_US.UTF-8`, keyboard `fr` (console, X11 and Hyprland, option
  `omarchy:shift_caps_compose`), time zone Europe/Luxembourg, NTP on.
- Fingerprint reader enrolled for `fxmartin` (Goodix MOC, right index finger).

**Compute**
- CPU: Intel Core Ultra 7 258V (Lunar Lake), 4 P-cores up to 4.8 GHz + 4 E-cores
  up to 3.7 GHz, 8 threads (no SMT), VT-x. L2 14 MiB, L3 12 MiB. Governor
  `intel_pstate` powersave / `balance_power`; `power-profiles-daemon` on
  `balanced`; `thermald` and `intel_lpmd` running. Microcode 0x128; every
  listed CPU vulnerability is mitigated or not affected.
- RAM: 32 GiB LPDDR5X on the CPU package, not upgradable. Per-module detail
  needs root (`dmidecode -t 17`).
- GPU: Intel Arc 140V (Xe2, kernel driver `xe`, Mesa Vulkan 1.4), integrated
  only. Intel media driver, compute runtime, Level Zero, oneAPI MKL and DPC++
  installed. `ggml-vulkan` is built against it.
- NPU: Intel AI Boost present (`intel_vpu`, `/dev/accel/accel0`), idle at survey.

**Storage and boot**
- SK hynix PVC10 1024 GB NVMe (DRAM-less, PCIe 4.0 x4, firmware 61001171), 31 °C.
  SMART needs root (`smartctl`, `nvme smart-log`); on 2026-12-28 it passed with
  0 % wear, 7.23 TB written, no media errors and 23 unsafe shutdowns in 62
  power cycles (22 in 58 on 2026-12-09; the extra one is the 2026-12-19
  freeze). `btrfs device stats /` was all zero; no scrub has ever run.
- GPT: `nvme0n1p1` 2 GiB vfat `/boot`; `nvme0n1p2` LUKS → `/dev/mapper/root`
  btrfs, subvolume `@` on `/` plus `/home`, `/var/log`, `/var/cache/pacman/pkg`.
  ~276 GiB used of 952 GiB. Snapper snapshots synced to Limine
  (`limine-snapper-sync`); `snapper list` needs root. Limine keeps five
  snapshot entries; on 2026-12-28 all five (63 to 67) booted 7.3.10-6, the
  kernel that had run for the three days before 7.3.11-1.
- Swap: 8 GiB zram (lzo-rle, priority 100) only in normal use. The 31 GiB
  `/swap/swapfile` is `noauto` in `/etc/fstab` since the Omarchy 4.6.2
  migration of 2026-12-23: `omarchy-hibernate-swap.service` turns it on just
  before hibernating and off after resume, and a logind drop-in sets
  `SYSTEMD_BYPASS_HIBERNATION_MEMORY_CHECK=1`. `resume=` is still on the
  kernel cmdline. First exercised on 2027-01-01 (kernel 7.3.11-1), when
  `upower` hibernated the machine at 5 % battery: swapfile on, image
  written, resume 15 minutes later on the charger, swapfile off again. The
  resume logged `BT reprobe failed`, an `intel-ipu7` firmware authentication
  failure and an unknown NMI, as the 2026-12-22 hibernation on the old
  always-on swapfile had; Bluetooth worked afterwards, the camera was not
  checked.
  Swappiness 1, cache-pressure 100. Suspend is s2idle and costs 0.6 to
  0.7 % of charge an hour (337 mW measured over 6.1 h on 2026-12-30 with
  99.6 % of the time in S0i2.2), about 15 % a day, the same on kernels
  7.3.8-4, 7.3.10-6 and 7.3.11-1. Per-suspend residency comes from
  `/sys/devices/system/cpu/cpuidle/low_power_idle_system_residency_us`
  sampled before and after (no root); a baseline log is in
  `~/.local/state/sleep-probe/log.tsv`. Before
  4.6.0 this was 31 GiB zstd zram with swappiness 150 and cache-pressure 50;
  the zram drop-in is now `/usr/lib/systemd/zram-generator.conf.d/90-omarchy.conf`.

**Display, audio, camera, input**
- Internal panel eDP-1: LG Display 13.4" 1920x1200 @ 120 Hz (60 Hz available),
  scale 1.25 set in `~/.config/hypr/monitors.lua`, sRGB preset. Three DP
  outputs (`DP-1..3`) exist through USB-C, none connected.
- Audio: Intel HD Audio over SoundWire (`sof-audio-pci-intel-lnl`), PipeWire
  1.6.12 + WirePlumber 0.5.19. Sinks: speaker (default) and three HDMI/DP;
  source: SoundWire microphone array.
- Camera: OmniVision OV02C10 on Intel IPU7 (`intel-ipu7`, libcamera). The USB
  device "SLS Lattice AI USB 2.0" is the internal camera's USBIO bridge, not a
  peripheral.
- Input: Dell keyboard and touchpad (`VEN_0488:1072`), lid switch, Dell WMI
  hotkeys and privacy driver, Intel HID 5-button array. fcitx5's virtual
  keyboard is Hyprland's main keyboard device.

**Wireless, ports, power**
- Wi-Fi: Intel BE200 Wi-Fi 7 (`iwlwifi`, interface `wlp0s20f3`). Bluetooth 5.4
  (`btintel_pcie`, `hci0`, adapter name `omarchy-xps13`).
- Ports: two USB-C / Thunderbolt 4 (USB4) ports (`00:07.0`, `00:07.2`, Intel
  Gen16 controllers via `bolt`). No USB-A, HDMI or Ethernet on the chassis.
- Battery: Dell `J7H5M58C` 54 Wh Li-polymer, 63 cycles, health 100 %
  (54.3 of 54.1 Wh per `upower` on 2026-12-28; it read ~93 % on 2026-12-05).
  Charge mode `Custom` with thresholds 50/90 since 2026-12-09, set as root by
  writing `Custom` to `/sys/class/power_supply/BAT0/charge_types`; under
  `Adaptive` it charged to 100 %. `omarchy-battery-limit` reports this
  battery as unsupported. Two fans
  (max 6800 / 6500 rpm), readable via `dell_smm_hwmon`; `sensors` covers CPU, NVMe, Wi-Fi and chassis temperatures.

**Peripherals (state at survey)**
- Nothing external attached: on battery, both USB-C ports empty, only internal
  USB devices (camera bridge, Goodix fingerprint). All Thunderbolt DP outputs
  disconnected.
- Known dock: Ugreen TBT5 Docking Station 17-in-1 (USB4), authorised in `bolt`
  with `iommu` policy, last connected 2026-12-20.
- Bluetooth: only François-Xavier's AirPods are paired. Known devices include
  iPad mini 7, Plaud Note Pro, Samsung The Frame 55, a RingConn Gen3, several
  Schneider BLE devices and a Hue Signe gradient floor lamp. None connected
  at survey time.
- Network: Wi-Fi on `FRITZ!Box 4690 LT` (replaced the 7490), 5 GHz channel 40,
  WPA2/WPA3 on 2026-12-05.
  Tailscale up as `omarchy-xps13`; active peers at survey: `home-lab`,
  `macbook-pro-m3-max`, `dev-server`, `hermes-agent`, `nas-luxembourg`.
  `gitlab.test` resolves through the tailnet (split DNS).

**Desktop and where settings live**
- Hyprland is configured in Lua (Omarchy 4): `~/.config/hypr/hyprland.lua`
  bootstraps `/usr/share/omarchy/default/hypr/` and then loads the personal
  overrides `monitors.lua`, `input.lua`, `bindings.lua`, `looknfeel.lua`,
  `autostart.lua`. Edit only the `~/.config` files; the `/usr/share/omarchy`
  tree is owned by the package.
- Omarchy shell (bar, plugins, idle/lock): `~/.config/omarchy/shell.json`.
  The shell has no suspend stage; `~/.config/hypr/hypridle.conf` adds one:
  after 15 minutes idle it suspends on battery, and on mains it starts the
  transient user unit `idle-suspend-wait`, which checks the charger every
  minute and suspends once it is unplugged (input stops the unit). logind
  ignores the lid switch.
  Hooks: `~/.config/omarchy/hooks/{battery-low,font-set,post-boot,post-update,pre-refresh-pacman,theme-set}.d`.
  Plugins: `~/.config/omarchy/plugins/` (`fxmartin.acm`, `fxmartin.stats`,
  `jankeesvw.time-machine`, `io.github.thisisgm.omapods`,
  `akshar.radio-atlas`, `io.voxtype.settings`,
  `io.github.fross100.omaplug`, `io.github.itscallssh.nap`,
  `yamz8.newmarchy`, `omamessages`). Menu extension:
  `~/.config/omarchy/extensions/omarchy-menu.jsonc`. Themes: `themes/`,
  `themed/` templates, background set `flexoki-light`, branding in `branding/`.
- Shipped defaults for every app live in `/usr/share/omarchy/config/<app>`;
  user copies are in `~/.config/<app>` (foot, starship, btop, lazygit, tmux,
  nvim, wireplumber, fcitx5, xdg-desktop-portal, …).
- Terminal Foot (`~/.config/foot/foot.ini`), bash 5 + starship
  (`~/.config/starship.toml`), editor `omarchy-launch-editor` → Neovim 0.12
  (`omarchy-nvim`). Input method fcitx5 with mozc, chewing, hangul add-ons.
- The `omarchy` CLI has 81 groups (`omarchy commands --all`, `omarchy debug`,
  `omarchy theme set`, `omarchy bar put`); 703 `omarchy-*` scripts are on PATH.
- Claude Code: `~/.claude/{CLAUDE.md,agents,commands,hooks,docs,keybindings.json,reference-docs,statusline-command.sh}`
  are symlinks into `~/Work/claude-code-config`. `~/.claude/settings.json` is a
  per-machine real file. A second copy of the repo exists at
  `~/projects/claude-code-config` (created 2026-11-08 and copied back to
  `~/Work` the same day, then deleted); `~/Work` is the only checkout. Other
  agent homes: `~/.codex`, `~/.config/Codex`, `~/.config/opencode`, `~/.gemini`,
  `~/.hermes`.
- Omarchy 4.6.0 ships seven agent skills in `/usr/share/omarchy/default/agents/skills`:
  `omarchy` (desktop and `~/.config` customisation, required for any such
  edit), `omarchy-diagnose-crash` (coredumps), `omarchy-contribute` (upstream
  bugs and PRs) and `omarchy-make-app`, `-make-game`, `-make-plugin`,
  `-make-theme`. 4.5.0 had three, named `omarchy`, `omarchy-app` and
  `diagnose-crash`. Codex gets them via `~/.agents/skills`. Since 2026-11-08
  `./install.sh --core` links them all into `~/.claude/skills` as well (`link_distro_skills` in
  `install/core.sh`; the old #694 name-based exclusion of `omarchy` and
  `diagnose-crash` is gone). `--uninstall` removes only those links.

**Installed software** (pacman: 1327 packages, 261 explicit, 3 foreign
`cellar-hifi`, `en-croissant-bin`, `stockfish`; no Flatpak; repos are Omarchy stable only, `pkgs.omarchy.org`
and `stable-mirror.omarchy.org`)
- Omarchy apps: hype, monologue, omacut, omawrite, omasnap, omacalc, omaview,
  folio, owe + owe-lockfeed, signed, tobi-try, gliff, cliamp, herdr, fantasi,
  flowtunes, omarchy-settings, omarchy-local-ai, omarchy-screensaver,
  omarchy-hyprland-titlebars, quickshell.
- Desktop: Chromium (default browser through `omarchy-browser`), Google
  Chrome, 1Password + CLI, Obsidian, LibreOffice Fresh, Calibre, Kdenlive,
  OBS Studio, Pinta, Xournal++, Anki, Papers, Foliate, gThumb, mpv, Moonlight,
  LocalSend, Geary, Telegram Desktop, Claude Desktop, Codex Desktop, Hermes
  Desktop, Zed, Proton VPN, Tailscale, Syncthing, system-config-printer/CUPS,
  En Croissant + Stockfish + chess-tui. Nautilus, Evince and imv were removed
  with 4.6.0; NordVPN is gone.
- Web apps (Chromium `--app`): Basecamp, Discord, Google Messages / Maps /
  Contacts / Photos, Hetzner Cloud, YouTube, Teams, WhatsApp, X, Tailscale,
  HEY, Zoom, Game Vibes, and the local `sdlc` dashboard.
- Dev: git 2.56, gh, glab, lazygit, lazydocker, Neovim, tmux, Docker 29 +
  compose + buildx (daemon inactive, `docker.socket` enabled and listening; the socket needs the `docker` group), Podman 6
  + podman-compose, clang/llvm 23, cmake, ninja, JDK 21 and 27, .NET runtime,
  Ruby 3.4, Lua 5.1 + luarocks, Qt 6 tools, tree-sitter, shellcheck, bats,
  playwright-cli. From pacman since 4.6.0: `claude-code` 2.1.358,
  `openai-codex` 0.180.0, `opencode`, `pi-coding-agent`, python 3.14, uv 0.13
  (`claude` and `codex` resolve through
  `~/.local/state/omarchy/agent-accounts/bin`). Via mise: bun 1.3.14,
  node 26.15, go 1.27.5, typst 0.15.1. rust 1.98.1, just 1.58.0 and gh are
  still installed under mise but `~/.config/mise/config.toml` has listed only
  bun, go, node and typst after it was rewritten on 2026-12-09 at 20:50,
  during an `omarchy update` run, and the `rustc`, `cargo` and `just` shims
  failed with "No version is set for shim". Fixed on 2026-12-10 with
  `mise use -g rust@1.98.1 just@1.58.0`; all three ran on 2026-12-25.
- AI / local inference: ollama (installed, not running), voxtype 1.4.4,
  ggml-vulkan. The voxtype daemon runs from the packaged unit since
  2026-12-28, with the `DISABLE_RTKIT=1` and `LimitRTPRIO=0` lines 1.4.4
  added against rtkit SIGKILLs; the local unit that shadowed it since
  2026-09-21 is kept as `~/.config/systemd/user/voxtype.service.bak.1798448911`. omarchy-voice (OMA, with its `voice.indicator` and `voice.orb`
  plugins and the `omarchy-voice` and `whisper-server` user units) was
  uninstalled with `--purge` on 2026-12-18 and `whisper-cpp` was removed the
  same day; the fork stays in `~/projects/omarchy-voice-local`.
- Security / system: ufw active (+ ufw-docker; default deny incoming, only
  LocalSend 53317 and the Docker DNS rule allowed on 2026-12-09), sshd active, gnome-keyring,
  fprintd, gitleaks, osv-scanner, restic, smartmontools, snapper, zram-generator,
  bolt, fwupd, intel-ucode, android-tools.
- User services running: syncthing, omarchy-tailscale-receive, voxtype,
  cellar, acmd, owed, librepods, bt-agent, hypridle, omarchy-fcitx5,
  omarchy-browser-prewarm, omarchy-crash-watch, omarchy-sleep-lock,
  omarchy-nap (plugin `io.github.itscallssh.nap`).
  `xps-nas-backup-tunnel` is static and starts on demand. User timers:
  `cos-push`, `calibre-nas-sync`, `koreader-state-backup`,
  `agent-sessions-backup`, `omarchy-time-machine@tnas-xps`. Proton Mail
  Bridge listens on 127.0.0.1:1025 and :1143.
- System services running: NetworkManager + wpa_supplicant, tailscaled,
  bluetooth, bolt, cups, avahi, sshd, proton VPN, thermald, intel_lpmd,
  power-profiles-daemon, upower, udisks2, greetd, limine-snapper-sync,
  rtkit-daemon, systemd-resolved, systemd-oomd. `rtkit` is explicitly
  installed again (it had been removed after it got voxtype and WirePlumber
  killed).

**Observed in the logs** (2026-12-05 and 2026-12-06, first boots on Omarchy 4.6.0): `sshd` fails
its first start at every boot because `ListenAddress` is the tailnet IP and it
is not assigned yet; `Restart=on-failure` brings it up about 5 s later (six
failures on 2026-11-08, one on 2026-11-21, one on 2026-12-05; omarchy-install
issue #2). `bluetoothd` logged ~16,500 "Unable to register device interface"
errors on 2026-11-14..16, about 1,800 between 2026-12-01 and 2026-12-05 and
3,744 in the first 24 h on 4.6.0, all for address `00:00:00:00:00:00`. The
source is the `librepods` user service: its BLE scan keeps the adapter in
discovery, and on 2026-12-06 the errors stopped within seconds of
`systemctl --user stop librepods` (none in 4 minutes) and returned on start
(4 in 4 minutes; 260 to 315 an hour overnight). Nothing else breaks.
`gkr-pam: couldn't unlock the login keyring` at boot also happens under
greetd (seen 2026-12-05), as it did with SDDM autologin. `mkinitcpio` warns "Possibly missing firmware" for
`xhci_pci_renesas` and `qat_6xxx` on every kernel or initramfs rebuild; this
machine has neither device, neither module is loaded and the kernel log shows
no firmware load failure, so the warnings are noise. `cos-push` fails
whenever `home-lab` is unreachable and retries by design (about 195 failures
in the 14 days to 2026-12-09, 149 of them on 2026-11-30 and 2026-12-01).
1Password dies with SIGTRAP at every logout or reboot, never in use. The last
voxtype and WirePlumber SIGKILLs were on 2026-12-03 and 2026-12-04, on 4.5.0;
none on 4.6.0 by 2026-12-09. `thermald` 2.5.13 aborted once while stopping at
the 2026-12-10 reboot (a `std::vector` bounds assertion, SIGABRT, core dump
lost because the journal was stopping); it was the first such abort in 30
days and the package was not part of that upgrade. On the first boot of
kernel 7.3.6-17 `sshd` needed two restarts instead of one before the tailnet
address was up. Omarchy 4.6.1 added the pacman hooks
`05-omarchy-passwordless-revoke`, `10-omarchy-hyprland-reload-pause`,
`90-omarchy-hyprland-reload-resume` and `91-omarchy-initcpio-rebuild`; the
last one builds the boot image a second time whenever `omarchy-settings` is
upgraded. `pam_exec … omarchy-hw-laptop-closed failed: exit code 1` at every
`sudo` or polkit prompt is the lid-open answer of that helper, not a fault.
`thermald` aborted again while stopping at the 2026-12-25 reboot, with the
same assertion: a pattern at shutdown, harmless so far. The journal is capped
at 100 MiB by `/etc/systemd/journald.conf.d/10-omarchy.conf` (in force by
2026-12-20), which is about 6 days here, so 30-day look-backs no longer
work. Omarchy 4.6.2 and 4.6.3 added the pacman hooks
`00-omarchy-update-guard` (aborts an upgrade not started through
`omarchy update`) and `90-omarchy-boot-splash`, and migration 1797234598
removed the Lunar Lake `omarchy-intel-lpmd-wake-boost` sleep hook once
`intel-lpmd` 0.1.1 was in. `powerprofilesctl set balanced` dumped core once at
the 2026-12-25 login (Python aborting during interpreter exit, profile
applied); it did not repeat at the 2026-12-28 login. Wi-Fi power save stays off on battery too: the BE200 is
on Omarchy's broken-firmware list. LVFS offered BIOS 1.27.1 on 2026-12-25
(urgency High, "improved the stability of the system"); still not installed
on 2026-12-28. At the first boot of kernel 7.3.11-1 (2026-12-28) the user
manager started 0.6 s before `bluetooth.service`, so `bt-agent` was skipped
by its `ExecCondition` and never retried (started by hand afterwards), and
`thermald` logged `NO RAPL sysfs present` and `Thermal DTS: No coretemp
sysfs found` at start; whether that boot order recurs is open. `thermald`
stopped cleanly at that reboot. On 7.3.10-6 every resume from s2idle logged
`intel-ipu7 0000:00:05.0: Failed to get runtime PM` (6 of 6). The 2026-12-26
burst of `cos-push`, `systemd-resolved` and Syncthing relay failures came
from an unstable Wi-Fi link away from home, not from the machine.
On 2027-01-01 the laptop stayed awake on battery from about 00:25 to 11:16
and fell from 89 % to 5 %: it had gone idle on the charger at 20:42, the
hypridle rule of the time checked for mains only once, at the timeout, and
nothing re-checked when the charger was pulled. The `idle-suspend-wait`
waiter was added that day; the idle-then-unplug path was not yet observed
working when this was written. Restarting `hypridle` in a running session
hands the `org.freedesktop.ScreenSaver` D-Bus name to the shell's
`screensaver.py` until the next login. The embedded controller GPE
(`gpe6E`) fires about 48,700 times an hour awake and 160 to 1,480 asleep;
it does not keep the platform out of S0i2.2.

**Needs root on this machine (ask first)**: `dmidecode`, `smartctl` /
`nvme smart-log`, `snapper list`, `fwupdmgr refresh`, the Docker socket,
`pacman -S/-R/-U`, system-scope `systemctl`, `ufw status` and anything under
`/etc`. `journalctl` reads the system journal without root.
