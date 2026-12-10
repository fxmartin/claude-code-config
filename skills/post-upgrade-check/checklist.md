# Post-upgrade checklist

Work through every area. Each one names the collector file it reads, what a
healthy machine shows, what to look for and why it matters. "Baseline" means
the machine profile and the previous report (SKILL.md step 2).

Contents: 1 What changed · 2 Package integrity · 3 Omarchy release ·
4 Boot · 5 Kernel · 6 Journal · 7 Services · 8 Power and storage ·
9 Desktop · 10 Audio, camera, input, Bluetooth · 11 Network · 12 Security ·
13 Toolchain · 14 Firmware · 15 Linkage · 16 Drift · Root-only checks ·
Checks only the user can do

---

## 1. What changed (`01-packages.txt`, `pacman-window.log`)

Everything else is judged against this list, so build it first.

- **Every transaction paired.** `started` and `completed` counts must match.
  An unpaired start is an interrupted upgrade: the package database and the
  files on disk may disagree, and nothing else in this report can be trusted
  until that is resolved.
- **"starting full system upgrade" with no transaction after it** means
  pacman found nothing to do. Harmless; do not report it as a failed run.
- **Package table.** List every upgraded, installed, removed and downgraded
  package with old and new version. Call out: kernel and headers, `systemd`,
  `glibc`, `mesa` and GPU drivers, `linux-firmware`, microcode, `pipewire`
  and `wireplumber`, `networkmanager`, `bluez`, the compositor, the distro
  package itself, anything the user works in daily. These are the packages
  whose regressions are felt.
- **Rebuilds versus upgrades.** A change in the part after the last `-` only
  (`1.2.3-1` to `1.2.3-2`) is a repackage or rebuild, usually against a new
  library. Say so; it explains why many unrelated packages moved together.
- **Removals and downgrades** are never routine. Find out what removed them
  (a replaced package, a migration, a dependency change).
- **Major version jumps.** Flag any package whose first version component
  changed: behaviour and config formats may have changed with it.
- **Scriptlet warnings and errors.** Read each distinct line. Classify against
  the baseline; a warning the profile already explains is known, any other
  needs an explanation.
- **Hooks.** A hook that ran for the first time, or a new hook file (section
  3 lists them), changes how future upgrades behave. Read the hook file and
  the script it calls and summarise what it does.
- **Boot image.** For a kernel upgrade there must be a successful initramfs
  and unified kernel image build for the *new* version, and a line showing it
  was copied to the boot partition or the loader config updated. A build for
  the old version only, or a failed build, means the next boot may not come
  up. Note signing status ("not signing" is expected only where Secure Boot
  is off). DKMS lines must show a build for the new kernel.
- **The 14-day summary** shows cadence. Several upgrades without a reboot in
  between means the previous boot ran a mix of old kernel and new userspace;
  mention it when judging "previous boot" errors.

## 2. Package integrity (`02-package-integrity.txt`)

- **Running kernel has a module tree** (`00-meta.txt`). If not, a reboot is
  pending or failed: the machine cannot load any module not already loaded
  (USB devices, filesystems, VPN). Stop and report this first.
- **Running kernel equals installed kernel package.** A mismatch after a
  reboot means the boot loader started an old image.
- **Database lock** absent.
- **Missing files.** Without root, files the user cannot read count as
  missing; the path list shows which. Only paths that are *not*
  permission-denied are real. Real missing files mean a damaged package.
- **`.pacnew` / `.pacsave`.** Each is a config change the upgrade could not
  merge. Name the file, say what differs if readable, and whether the live
  file is now missing a setting the new version needs.
- **Files changed under `/etc`.** For each, identify who changed it: the
  package (`pacman -Qo`), a distro override, or the user. A security-relevant
  file (`pam.d`, `sudoers.d`, `ssh`, `security`, `nsswitch.conf`,
  firewall) gets its content read and summarised, not just listed.
- **Foreign packages and orphans.** Foreign packages are not rebuilt with the
  system; cross-check them against section 15. New orphans are leftovers of
  removed dependencies.
- **Held packages** (`IgnorePkg`) and non-standard repos create partial
  upgrades, the classic source of "library not found" after an update.
- **Pending updates.** Anything still pending right after an upgrade means it
  did not complete or a repo was out of sync.

## 3. Omarchy release (`03-omarchy.txt`); skip on plain Arch

- **Version before and after.** Read the release's own notes if shipped
  (`omarchy` CLI or the package's docs) and summarise user-visible changes.
- **Migrations.** For each one recorded in the window, read the script under
  the Omarchy tree and decide: did it apply to this hardware, or exit at its
  hardware guard? State the count of each. For those that applied, say what
  they changed (files, kernel options, services) and verify the change is
  present. A migration that rebuilt a boot image or changed the kernel
  command line needs a reboot to take effect; check the live command line.
- **Skipped migrations** are unfinished work. Report each with its reason.
- **Pending next-boot actions.** List them; they explain behaviour at the
  next reboot.
- **`/etc` overrides.** The release re-applies its overrides; cross-check
  with section 2 that a user's own edit to the same file was not reverted.
- **User config changed in the window.** For each file under `~/.config`,
  decide whether the update or a migration wrote it, or the user or an app
  did. A config the user maintains that was rewritten or backed up
  (`*.bak.*`) is a finding: show what changed.
- **Distro agent skills.** If the set changed, the links in
  `~/.claude/skills` and `~/.agents/skills` may be stale (section 13).

## 4. Boot (`04-boot.txt`)

- **System state** `running`. `degraded` means at least one failed unit:
  name it. `starting` minutes after boot means a job is stuck: list the jobs.
- **Failed units**, system and user: none, or each explained.
- **Boot time.** Compare firmware, loader, kernel and userspace with the
  baseline or previous report. A kernel phase tens of seconds longer usually
  includes the disk-unlock prompt; a userspace jump points at one unit in
  the blame list. Report the delta, not just the number.
- **Critical chain.** A unit new to the chain delays every boot.
- **Queued jobs** empty once the machine has settled.
- **Boot partition space.** Under roughly 100 MiB free, the next kernel
  install can fail half-way; report the free space.
- **Early journal.** The first lines of the boot show what failed before the
  desktop existed. Read them all.

## 5. Kernel (`05-kernel.txt`)

- **New warnings** (present in this boot, absent from the previous): each is
  either a regression in a driver or a new diagnostic. Identify the driver
  and device, and whether the device works (sections 8 to 11).
- **Gone warnings.** The previous boot ran longer, so a "gone" line may only
  need time or an event (suspend, camera use) to reappear. Say which ones
  need a recheck rather than claiming they are fixed.
- **Serious events.** Any oops, BUG, call trace, machine check, hung task,
  soft lockup, RCU stall, I/O error, NVMe timeout or reset, filesystem error
  or GPU error is a regression until proven otherwise. Quote it in full and
  identify the subsystem.
- **Taint.** Decode it. A staging driver or out-of-tree module that was
  already there is baseline; a new bit is a finding. Bit 7 (kernel died) or
  bit 9 (WARNING issued) means read the serious-events list again.
- **Firmware load failures.** A device whose firmware did not load is
  running without it or not at all. Distinguish these from the initramfs
  builder's "possibly missing firmware" notes for hardware the machine does
  not have (check `lspci` and loaded modules before calling it noise).
- **Firmware-bug and ACPI lines** are usually vendor defects that predate
  the upgrade; confirm against the baseline rather than assuming.
- **Microcode revision** and **CPU vulnerabilities.** Report a changed
  revision. Any vulnerability line reading `Vulnerable` is a finding.
- **Devices without a driver.** A device that had a driver before the
  upgrade and has none now is a regression.
- **DKMS.** Every module must be built and installed for the running kernel.
- **Firewall drops.** The count and the top sources tell whether the
  firewall is up and what is knocking. A sudden absence of drops on a busy
  LAN can mean the firewall is not loaded (section 12).
- **Kernel command line** (`00-meta.txt`). Compare with the baseline: an
  option added or lost by a migration or a loader update changes behaviour
  silently (resume device, GPU memory limits, mitigations).

## 6. Journal (`06-journal.txt`)

- **Errors new in this boot.** The set difference is the fastest path to
  regressions. An empty difference is a strong result; say so.
- **Errors in both boots.** Match each to the baseline. For recurring ones
  compute a rate (count over uptime) for both boots; a known message at ten
  times its old rate is a regression even though the text is unchanged.
- **Warnings.** Read the whole grouped list. Most are noise; the point is to
  have looked. Report any that names a failure of something the user uses.
- **The upgrade window itself.** Messages logged while packages were being
  replaced show services that were restarted, reloaded or broken in place.
  Daemons complaining about replaced binaries or libraries here are expected
  until the reboot; anything that persists into the new boot is not.
- **Shutdown of the previous boot.** Services that crash while stopping only
  ever show here. A core dump or a stop timeout at shutdown is a real defect
  in that service: name it, quote the assertion or signal, check whether the
  service's package was part of the upgrade, and whether it happened in
  earlier shutdowns (`journalctl -u <unit> --since "30 days ago"`).
- **Crashes, kills and OOM.** Every `code=dumped`, fatal signal, OOM kill
  and watchdog timeout in the window gets one line: what, when, how often,
  before or after the reboot. `coredumpctl` may be empty for crashes at
  shutdown because the journal was already stopping; the journal line is
  still evidence.
- **Start failures.** A unit that failed and then succeeded on restart is a
  race (often a network address not yet assigned); report the restart count
  and whether the baseline knows it.
- **User journal errors.** Desktop apps and user services log here.
- **Journal health.** Verification failures or a journal at its size cap
  mean older evidence is gone or unreliable; say so.

## 7. Services (`07-services.txt`)

- **Running set versus baseline.** Compare both lists with the profile's
  service lists and with section 16. Report every service that is gone, new,
  or changed state. A service the profile says was deliberately stopped or
  disabled and is now running was re-enabled by the upgrade: a finding.
- **Enabled but inactive.** One-shot units and on-demand units are normal
  here; decide per unit (`systemctl cat`, `Type=`, `ConditionPathExists=`).
- **Restart counts.** Any non-zero count in a boot this young is a service
  that failed at least once; tie it to the journal lines.
- **Units changed on disk, not reloaded.** After a reboot this list should
  be empty.
- **Local overrides and drop-ins.** When the packaged unit underneath a
  local override changed in this upgrade (cross-check the "unit files
  changed" list), the override may now mask a new directive or reference a
  removed one. Read both for any unit that is both overridden and changed.
- **Unit files added in the window.** New units are new behaviour: name
  them and say what each does and whether it is enabled.
- **Timers.** A timer with no next run, or one whose last run failed.

## 8. Power and storage (`08-power-storage.txt`)

- **Battery.** Charge thresholds and charge mode must match the baseline;
  kernel or firmware updates reset them on some machines. Report health
  (full versus design energy) and cycle count against the last report.
- **Power profile, governor, EPP.** A change here alters battery life and
  heat without any error anywhere.
- **Sleep states.** `mem_sleep` mode and the presence of `disk` in
  `/sys/power/state` must match the baseline; hibernation also needs the
  `resume=` option on the command line.
- **Suspend cycles this boot.** Zero means sleep is untested on this kernel.
  If there are cycles, entries and exits must pair and there must be no
  device suspend or resume failures.
- **Inhibitors.** A stale inhibitor left by the update process blocks sleep.
- **Temperatures and fans.** Compare idle temperatures with the baseline. A
  machine idling much hotter after a kernel update points at a power-state
  regression (GPU or NVMe not entering low power).
- **Memory and swap.** Swap devices, priorities, zram size and algorithm,
  swappiness: compare with the baseline, since distro updates do change
  these.
- **Filesystems.** Usage, mount options, nothing read-only, subvolumes all
  mounted. A root filesystem that came up read-only is an emergency.
- **Storage errors.** None expected. SMART and filesystem device statistics
  need root (below).

## 9. Desktop (`09-desktop.txt`)

- **Compositor version and config errors.** Config errors must be empty. A
  compositor upgrade can retire an option; the error names the file and
  line. Load the `omarchy` skill before proposing any change.
- **Monitors.** Resolution, refresh rate, scale and colour settings match
  the baseline.
- **Keyboard layout and options** match the baseline.
- **Plugins** all loaded; a plugin built against the old compositor version
  fails to load after an upgrade.
- **GPU.** The expected driver is bound, Vulkan reports the expected device,
  render and accelerator nodes exist.
- **Desktop processes** all running: compositor, shell, idle daemon,
  portals, input method, audio servers.
- **Shell and plugin complaints.** Group them. Errors from a shell plugin
  (missing file, undefined property, type error) after a shell upgrade mean
  that plugin needs updating: name the plugin and the line.
- **Theme and default applications** unchanged unless the user changed them.

## 10. Audio, camera, input, Bluetooth (`10-media-input.txt`)

- **Sinks and sources.** The expected devices exist and the default is
  right. A missing internal speaker or microphone after a kernel or firmware
  update is a topology or firmware regression; check the kernel audio lines.
- **Audio errors.** Server restarts, kills, xruns at idle.
- **Camera.** The device enumerates and the driver logged no failure.
  Whether it produces an image is a user check.
- **Fingerprint.** Enrolled fingers still listed.
- **Bluetooth.** Controller powered, paired devices retained, error rate
  compared with the baseline rate.
- **Input devices, USB, Thunderbolt.** Internal devices all present; docks
  still authorised. Printing only if the user prints.

## 11. Network (`11-network.txt`)

- **Connectivity** full, expected connection active, link quality sane.
- **DNS.** Resolver configuration and split-DNS domains match the baseline;
  both a public name and the internal forge name resolve.
- **VPN / tailnet.** Up, peers reachable.
- **Driver and supplicant problems.** Firmware crashes, repeated
  deauthentication, reconnect loops since boot.
- **Listening sockets.** Compare with the previous run. Every new listener
  on a non-loopback address needs an owner and a reason; this is how an
  upgrade that enables a new network service gets noticed.
- **SSH.** Active and bound to the expected address.

## 12. Security (`12-security.txt`)

- **Authentication stack changes.** Read every changed PAM, security,
  sudoers, polkit and SSH file you can read and summarise the effective
  change (lockout thresholds, new helpers, fingerprint or key steps).
- **Sudoers drop-ins.** Names only without root. Updates sometimes install
  temporary passwordless grants; confirm with root (below) that none remain.
- **PAM helpers.** A helper that fails on every authentication floods the
  log at error level; decide whether it is a real failure or a helper whose
  non-zero exit is its normal "no" answer (read the script).
- **Failed logins and lockouts** in the window: none expected.
- **Sudo commands in the window.** The list should be explained by the
  update tooling and the user's own work.
- **Keyrings.** Login keyring unlock; package signing keyring updates and
  any signature or trust complaint during the upgrade.
- **Secure Boot** state unchanged. If it is on, the new boot image must be
  signed (section 1).
- **Setuid changes.** Each changed setuid file must belong to a package that
  was upgraded in the window (`pacman -Qo`).
- **Firewall** service active. The rule set itself needs root.

## 13. Toolchain (`13-toolchain.txt`)

The machine is a workstation; an upgrade that leaves the desktop fine and
the tools broken is still a failed upgrade.

- **Every tool resolves and reports a version.** A version line that is
  actually an error message (a version manager shim with no version set, a
  missing interpreter) is a broken tool: report it as a regression and find
  what changed (the version manager's config is in section 3's changed-files
  list if it was touched in the window).
- **Changed major versions** of language runtimes break projects pinned to
  the old one.
- **Path each tool resolves to.** A tool now resolving to a different
  location (distro package versus version manager versus a wrapper) changes
  which version every script gets.
- **Container engines.** Socket and service state match the baseline.
- **Agent homes.** No broken symlinks; the skill set includes the distro's.
- **`sdlc doctor`** if present: report its status and every non-clean item.
- **Forge reachability.**

## 14. Firmware (`14-firmware.txt`)

- BIOS version and date against the baseline; firmware and microcode package
  versions; firmware packages changed in the window (these change device
  behaviour as much as a kernel does).
- fwupd devices with problems, failed updates in history, pending updates.
  Metadata may be stale without a root refresh; say so.

## 15. Linkage (`15-linkage.txt`)

- **Unresolved libraries** in foreign packages, local binaries and user
  service executables. Each is a program that will fail to start. Optional
  plug-ins that link against a toolkit the user does not have (for example
  a browser's alternative-toolkit shim) are benign: say why.
- **Linker cache complaints** during the upgrade: check each against the
  baseline; a linker script mistaken for a library is noise.
- **Python tools** installed against the system interpreter: after an
  interpreter minor-version bump their environments break. Run one tool's
  `--version` or `--help` if the interpreter changed in the window.

## 16. Drift (`16-drift.txt`)

Compares running and enabled units, listeners and kernel modules with the
previous run. Explain every line. On the first run there is nothing to
compare; say so and note that this run is now the baseline.

---

## Root-only checks

Ask once, listing each command and its reason. Never run them unasked.

| Command | What it proves |
|---|---|
| `snapper list` (or the distro's snapshot tool) | A pre-upgrade snapshot exists, so rollback is possible. |
| `ls -la /boot/EFI/Linux /boot` and reading the loader config | The new boot image is in place with today's date and the loader's default entry points at it; older entries or snapshots remain as a fallback. |
| `smartctl -a <disk>` / `nvme smart-log <disk>` | Disk health, wear, media errors, unsafe shutdown count against the last report. |
| `btrfs device stats /` and `btrfs scrub status /` | Filesystem-level error counters. |
| `ufw status verbose` (or `nft list ruleset`) | The firewall rule set is loaded and unchanged. |
| `ls -la /etc/sudoers.d` and reading new drop-ins | No temporary passwordless grant survived the update. |
| `pacman -Qkk` on the upgraded packages | Files on disk match the packages (mtime, size, permissions), with root-only paths readable. |
| `bootctl status` / `sbctl status` | Loader, Secure Boot and signing state in full. |
| `fwupdmgr refresh` | Fresh firmware metadata before trusting "no updates". |
| `dmesg --level=err,warn` | Only if the journal's kernel view is restricted on this host. |

## Checks only the user can do

List these in the report as open until the user confirms them or the logs of
this boot show them working:

- suspend and resume, lid close and open; hibernate and resume;
- external display and dock, charging through the dock;
- camera image and microphone in a real call;
- Bluetooth audio device connects and plays;
- fingerprint unlock and `sudo` with fingerprint;
- dictation or other voice tooling the machine runs;
- the user's main applications start and open their last work;
- a container starts under each engine in use.
