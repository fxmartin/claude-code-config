# ABOUTME: `sdlc doctor` — read-side health-check across install/ledger/runs/config/deps.
# ABOUTME: Story 15.1-001. Each finding carries a CLEAN/WARN/FAIL status and a remedy.

from __future__ import annotations

import fnmatch
import ipaddress
import itertools
import json
import os
import platform
import plistlib
import re
import shlex
import shutil
import socket
import sqlite3
import subprocess
import tempfile
import tomllib
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import yaml

from sdlc import __version__ as INSTALLED_VERSION
from sdlc.build import _MIGRATIONS, Ledger, list_stashes, status_snapshot
from sdlc.cost_estimate import PRICE_TABLE_VINTAGE, price_id
from sdlc.harness import DEFAULT_HARNESS
from sdlc.ledger_view import default_db_path
from sdlc.model_routing import is_routing_off
from sdlc.queue import _MIGRATIONS as _QUEUE_MIGRATIONS
from sdlc.queue import QueueError, QueueStore, WorkerRecord, default_queue_path
from sdlc.queue_client import (
    QUEUE_TOKEN_ENV,
    QueueClient,
    QueueRefused,
    resolve_queue_token,
    resolve_queue_url,
)
from sdlc.queue_server import WhoisUnavailable, tailscale_whois
from sdlc.registry import Registry, derive_state, registry_path_for
from sdlc.worker_selfcheck import WORKER_UNIT

__all__ = [
    "FOREIGN_SKILL_NAMES",
    "MANAGED_PATHS",
    "DEPENDENCIES",
    "Finding",
    "DoctorReport",
    "base_ref_controller_version",
    "check_controller_version",
    "self_update_controller",
    "check_deny_baseline",
    "check_fleet_agent_drift",
    "check_forge_credentials",
    "check_glab_dependency",
    "check_harness_pin",
    "check_model_coverage",
    "check_model_routing",
    "check_queue_service",
    "check_queue_whois",
    "check_registry_path",
    "check_run_versions",
    "check_sandbox_userns",
    "check_stashes",
    "check_usage_agreement",
    "check_worker_dashboard",
    "check_worker_keychain",
    "default_worker_unit",
    "installed_worker_identity",
    "read_worker_unit",
    "run_doctor",
    "worst_status",
]

# The framework's managed install artifacts, mirroring `install/core.sh`'s
# --core symlink set. `doctor` checks each of these exists (and, when a symlink,
# resolves) under ~/.claude — exactly what `install.sh --core` would restore.
MANAGED_PATHS: tuple[str, ...] = (
    "CLAUDE.md",
    "agents",
    "commands",
    "settings.json",
    "statusline-command.sh",
    "keybindings.json",
    "reference-docs",
    "docs",
    "skills",
    "hooks",
)

# Entries of the clone's skills/ that are runtime leftovers, not skills the
# repo ships, along with any dot-entry (#694). Keep in sync with the name
# branch of install/core.sh's _skill_entry_is_foreign;
# test_foreign_skill_names_match_install_core_sh asserts they never diverge.
# The Omarchy-shipped skills are no longer foreign by name: link_distro_skills
# owns them, and core.sh recognises pre-4.5 leftover links by their target.
FOREIGN_SKILL_NAMES: tuple[str, ...] = ("synced",)

# The plugin marketplace is not a managed path: since #743/#800 `install.sh
# --core` registers it as a `directory` source in settings.json and removes the
# old `plugins/marketplaces/<name>` location (Claude Code flags it as a
# corrupted installLocation). `check_install` verifies the registration instead.
MARKETPLACE_NAME = "fx-claude-config"
_LEGACY_MARKETPLACE_PATH = Path("plugins") / "marketplaces" / MARKETPLACE_NAME

# External tools the framework shells out to. `gh`/`claude` drive the core
# workflow; `semgrep`/`osv-scanner` gate the security stages. A missing tool
# degrades a feature rather than breaking the install, so it is a WARN.
DEPENDENCIES: tuple[tuple[str, str, str], ...] = (
    ("gh", "GitHub CLI (gh)", "install gh — https://cli.github.com"),
    (
        "claude",
        "Claude Code CLI (claude)",
        "install Claude Code — https://claude.com/claude-code",
    ),
    (
        "semgrep",
        "SAST scanner (semgrep)",
        "install semgrep — `uv tool install semgrep`",
    ),
    (
        "osv-scanner",
        "dependency scanner (osv-scanner)",
        "install osv-scanner — https://google.github.io/osv-scanner",
    ),
)

# Story 35.1-003: the LaunchAgent that keeps `sdlc queue serve` resident on
# home-lab (template: templates/launchd/com.fxmartin.sdlc-queue.plist).
QUEUE_SERVICE_LABEL = "com.fxmartin.sdlc-queue"

# How long the liveness probe waits for the service's socket. A local/tailnet
# connect that has not answered in this long is as good as down for a health line.
_QUEUE_SERVICE_PROBE_TIMEOUT_S = 3.0

# Status severity ordering: a report's overall status is the worst of its parts.
_SEVERITY = {"CLEAN": 0, "WARN": 1, "FAIL": 2}

# A run still IN_PROGRESS in the registry with no live owner and no activity for
# longer than this is reported stale (seconds). Generous so a slow stage that is
# genuinely still running is never mislabelled stuck.
_STALE_AFTER_S = 6 * 3600

# How many recent runs the ledger-vs-logs agreement check reads (Story 28.1-001).
# Bounded because the check parses every stage attempt's transcript, and those can
# be megabytes each; the most recent runs are also the ones whose logs survive
# `sdlc clean`, so a wider sweep would mostly add unverifiable rows.
_AGREEMENT_RUN_LIMIT = 5

# At most this many residual disagreements are named individually in the finding's
# detail; the rest are summarised as "+N more" so the line stays readable.
_AGREEMENT_MAX_LISTED = 5

# At most this many stash entries are named individually in the leftover-stash
# finding (issue #590); the rest are summarised as "+N more".
_STASH_MAX_LISTED = 5


def worst_status(statuses: list[str]) -> str:
    """The most severe status in ``statuses`` (CLEAN < WARN < FAIL; empty=CLEAN)."""
    worst = "CLEAN"
    for status in statuses:
        if _SEVERITY.get(status, 0) > _SEVERITY[worst]:
            worst = status
    return worst


@dataclass(frozen=True)
class Finding:
    """One health-check result: a status plus an actionable remedy.

    ``check`` is the category id (install/ledger/runs/config/dependency);
    ``name`` is a human label; ``remedy`` is the command or doc that fixes the
    problem, and is empty for a CLEAN finding.
    """

    check: str
    name: str
    status: str  # CLEAN | WARN | FAIL
    detail: str
    remedy: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class DoctorReport:
    """The aggregate of every check, with a derived overall ``status``."""

    findings: list[Finding] = field(default_factory=list)

    @property
    def status(self) -> str:
        return worst_status([f.status for f in self.findings])

    def to_dict(self) -> dict:
        return {
            "status": self.status,
            "findings": [f.to_dict() for f in self.findings],
        }


# ---------------------------------------------------------------------------
# Individual checks
# ---------------------------------------------------------------------------


def _marketplace_problem(claude_dir: Path) -> str | None:
    """Why the ``fx-claude-config`` marketplace registration is unusable, or None.

    Reads ``settings.json`` (through the ~/.claude symlink) the way
    ``install.sh --core`` writes it: a ``directory`` source whose path exists.
    """
    try:
        settings = json.loads((claude_dir / "settings.json").read_text(encoding="utf-8"))
        source = settings["extraKnownMarketplaces"][MARKETPLACE_NAME]["source"]
    except (OSError, ValueError, KeyError, TypeError):
        return f"marketplace {MARKETPLACE_NAME} is not registered in settings.json"
    if not isinstance(source, dict) or source.get("source") != "directory":
        return f"marketplace {MARKETPLACE_NAME} is not a directory source in settings.json"
    path = source.get("path")
    if not isinstance(path, str) or not Path(path).expanduser().is_dir():
        return f"marketplace {MARKETPLACE_NAME} points at a missing directory: {path}"
    return None


def _blocked_skills(claude_dir: Path) -> list[str]:
    """Shipped skills whose ~/.claude/skills link is blocked by a real entry.

    The shipped set is read from the clone ``CLAUDE.md`` links to — the same
    ``skills/`` that ``install.sh --core`` links per entry. A legacy
    directory-level ``skills`` symlink has no per-skill links to block.
    """
    skills_dst = claude_dir / "skills"
    claude_md = claude_dir / "CLAUDE.md"
    if skills_dst.is_symlink() or not claude_md.is_symlink():
        return []
    shipped_dir = claude_md.resolve().parent / "skills"
    try:
        shipped = [p.name for p in shipped_dir.iterdir()]
    except OSError:
        return []
    return sorted(
        name
        for name in shipped
        if not name.startswith(".")
        and name not in FOREIGN_SKILL_NAMES
        and (skills_dst / name).exists()
        and not (skills_dst / name).is_symlink()
    )


def _foreign_skills_symlink(claude_dir: Path) -> str | None:
    """Target of a ~/.claude/skills symlink into anywhere but the install clone.

    Such a link (e.g. into an older second clone) leaves every shipped skill
    unlinked, and ``install.sh --core`` refuses to write through it (35.2-019).
    The legacy directory-level link into the clone itself is not foreign.
    """
    skills_dst = claude_dir / "skills"
    claude_md = claude_dir / "CLAUDE.md"
    if not skills_dst.is_symlink() or not claude_md.is_symlink():
        return None
    if skills_dst.resolve() == (claude_md.resolve().parent / "skills").resolve():
        return None
    return os.readlink(skills_dst)


def check_install(claude_dir: Path) -> Finding:
    """Verify the managed ~/.claude symlinks/files and the plugin marketplace."""
    if not claude_dir.exists():
        return Finding(
            "install",
            "Install integrity",
            "FAIL",
            f"{claude_dir} does not exist — framework not installed",
            "run: ./install.sh --core",
        )
    # A name is broken when it is absent or a dangling symlink (a symlink whose
    # target is gone): Path.exists() follows the link, so it is False for both.
    broken = [name for name in MANAGED_PATHS if not (claude_dir / name).exists()]
    problems = [f"missing/broken managed paths under {claude_dir}: {', '.join(broken)}"] if broken else []
    marketplace_problem = _marketplace_problem(claude_dir)
    if marketplace_problem:
        problems.append(marketplace_problem)
    if problems:
        return Finding(
            "install",
            "Install integrity",
            "FAIL",
            "; ".join(problems),
            "run: ./install.sh --core (restores managed symlinks and the marketplace)",
        )
    # lexists, not exists: a dangling symlink is just as stale. It never counts
    # as the marketplace being present — the registration above decides that.
    legacy = claude_dir / _LEGACY_MARKETPLACE_PATH
    warnings: list[tuple[str, str]] = []
    if os.path.lexists(legacy):
        warnings.append((
            f"stale marketplace install location {legacy} — Claude Code flags it as a corrupted installLocation",
            f"remove it: rm -rf {legacy}",
        ))
    skills_target = _foreign_skills_symlink(claude_dir)
    if skills_target is not None:
        warnings.append((
            f"{claude_dir / 'skills'} is a symlink to {skills_target}, so no shipped skill is linked",
            "replace the symlink with a real directory, keeping its synced/ folder, then re-run: ./install.sh --core",
        ))
    blocked = _blocked_skills(claude_dir)
    if blocked:
        warnings.append((
            (
                f"real directories under {claude_dir / 'skills'} block the links to shipped skills "
                f"(stale copies that never update): {', '.join(blocked)}"
            ),
            "run: ./install.sh --core --replace-stale-skills (moves them to skills/.replaced-<timestamp>/)",
        ))
    if warnings:
        return Finding(
            "install",
            "Install integrity",
            "WARN",
            "; ".join(detail for detail, _ in warnings),
            "; ".join(remedy for _, remedy in warnings),
        )
    return Finding(
        "install",
        "Install integrity",
        "CLEAN",
        f"all {len(MANAGED_PATHS)} managed paths and the {MARKETPLACE_NAME} marketplace present under {claude_dir}",
    )


def _parse_semver(text: str) -> tuple[int, int, int]:
    """Fallback tuple parse of a ``MAJOR.MINOR.PATCH``-shaped version string.

    Tolerates a trailing pre-release/build suffix (``2.57.0rc1`` -> ``(2, 57, 0)``)
    by taking only the leading digits of each dotted component.
    """
    core = text.split("+", 1)[0]
    parts = core.split(".")[:3]
    nums = []
    for part in parts:
        digits = ""
        for ch in part:
            if not ch.isdigit():
                break
            digits += ch
        nums.append(int(digits) if digits else 0)
    while len(nums) < 3:
        nums.append(0)
    return (nums[0], nums[1], nums[2])


def _compare_versions(a: str, b: str) -> int:
    """-1/0/1 comparing version strings ``a`` and ``b``.

    Prefers ``packaging.version`` (a transitive dependency already resolved by
    `typer`/`pydantic` in `uv.lock`) so pre-release/build metadata compares
    correctly; falls back to a stdlib ``MAJOR.MINOR.PATCH`` tuple parse if it is
    ever unavailable, so this check never grows a hard new dependency.
    """
    try:
        from packaging.version import Version

        va, vb = Version(a), Version(b)
    except Exception:  # noqa: BLE001 — packaging missing/unparsable: fall back
        pa, pb = _parse_semver(a), _parse_semver(b)
        return -1 if pa < pb else (1 if pa > pb else 0)
    return -1 if va < vb else (1 if va > vb else 0)


# Issue #709: the refs a repo's controller version is read from, in order. The
# working tree is only the last resort — a merge parked on its feature branch
# leaves the checkout there, and that branch's older `pyproject.toml` would
# report the installed controller as "ahead" (and a reinstall from it would be
# a downgrade).
_BASE_REFS = ("origin/main", "main")
_CONTROLLER_PYPROJECT = "controller/pyproject.toml"


def _git_base_ref(repo_root: Path) -> str | None:
    """The first of :data:`_BASE_REFS` that carries a controller pyproject."""
    for ref in _BASE_REFS:
        try:
            proc = subprocess.run(
                ["git", "-C", str(repo_root), "cat-file", "-e",
                 f"{ref}:./{_CONTROLLER_PYPROJECT}"],
                capture_output=True, timeout=10, check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if proc.returncode == 0:
            return ref
    return None


def _declared_version(text: str) -> str | None:
    try:
        return str(tomllib.loads(text)["project"]["version"])
    except (tomllib.TOMLDecodeError, KeyError, TypeError):
        return None


def base_ref_controller_version(repo_root: Path) -> str | None:
    """The controller version ``repo_root``'s base ref declares, or None.

    Reads committed history only (``git show``) — never the working tree, never
    the network. None when ``repo_root`` is not a git repo or no base ref
    carries a readable ``controller/pyproject.toml``.
    """
    ref = _git_base_ref(repo_root)
    if ref is None:
        return None
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_root), "show", f"{ref}:./{_CONTROLLER_PYPROJECT}"],
            capture_output=True, text=True, timeout=10, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return _declared_version(proc.stdout) if proc.returncode == 0 else None


def _run_install_script(tree: Path) -> bool:
    """The real installer: `scripts/install-controller.sh` run from ``tree``."""
    try:
        proc = subprocess.run(
            ["bash", str(tree / "scripts" / "install-controller.sh")],
            cwd=tree, capture_output=True, timeout=600, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0


def self_update_controller(
    repo_root: Path,
    installed_version: str,
    *,
    installer: Callable[[Path], bool] = _run_install_script,
    fetch: bool = True,
) -> str | None:
    """Reinstall the controller from ``repo_root``'s base ref when it is ahead.

    Issue #709 — the remedy the version guard prints, applied by the queue
    (`sdlc queue run --self-update`). Returns the version now installed, or
    None when nothing was (or could be) installed.

    * Only ever installs *forward*: a base ref at or behind
      ``installed_version`` is left alone, so a checkout behind the installed
      controller is never reinstalled from.
    * Installs from a throwaway detached worktree of the base ref, never from
      the working tree — which may be sitting on a parked feature branch.
    * ``fetch`` first refreshes ``origin/main`` (best effort): the release
      that bumps the version is cut remotely after a merge.
    """
    if _git_base_ref(repo_root) is None:
        return None  # not this controller's source repo — nothing to fetch
    if fetch:
        try:
            subprocess.run(
                ["git", "-C", str(repo_root), "fetch", "--quiet", "origin", "main"],
                capture_output=True, timeout=60, check=False,
            )
        except (OSError, subprocess.SubprocessError):
            pass  # offline: decide on the refs we already have
    target = base_ref_controller_version(repo_root)
    ref = _git_base_ref(repo_root)
    if target is None or ref is None or _compare_versions(installed_version, target) >= 0:
        return None

    tree = Path(tempfile.mkdtemp(prefix="sdlc-self-update-")) / "tree"
    try:
        added = subprocess.run(
            ["git", "-C", str(repo_root), "worktree", "add", "--quiet", "--detach",
             str(tree), ref],
            capture_output=True, timeout=60, check=False,
        )
        if added.returncode != 0:
            return None
        return target if installer(tree) else None
    except (OSError, subprocess.SubprocessError):
        return None
    finally:
        try:
            subprocess.run(
                ["git", "-C", str(repo_root), "worktree", "remove", "--force", str(tree)],
                capture_output=True, timeout=60, check=False,
            )
        except (OSError, subprocess.SubprocessError):
            pass  # the rmtree below still drops the tree; `git worktree prune` reaps it
        shutil.rmtree(tree.parent, ignore_errors=True)


def check_controller_version(
    repo_root: Path, *, installed_version: str | None = None
) -> Finding:
    """Warn when the installed `sdlc` differs from the checkout's declared version.

    Story 15.1-004 — field finding: the PATH-installed `sdlc` is a
    `uv tool install` snapshot, not the checkout. A merge to `main` never
    updates it, and nothing said so: every run silently dispatches on stale
    code until someone notices the version badge. This makes the disagreement
    a visible, actionable finding instead.

    Offline by construction: it reads `controller/pyproject.toml` from the
    repo's base ref (`origin/main`, else `main` — issue #709: a checkout parked
    on an older feature branch must not read as behind), falling back to the
    working tree outside git — no network, no `gh`, no git fetch.

    * A target repo with no `controller/pyproject.toml` (any project `sdlc` is
      pointed at that is not this framework) declares no controller version —
      the check is **not applicable**, reported `CLEAN` rather than `WARN`.
    * Equal versions — `CLEAN`.
    * Installed behind the checkout — `WARN`, remedy: reinstall from the
      checkout, then restart the dashboard.
    * Installed ahead of the checkout — `WARN` too (the two disagree either
      way), but the remedy names the other side (`git pull` the checkout),
      never a reinstall that would go backwards.

    Running from a source checkout via `uv run` (development mode) reads this
    same `pyproject.toml` for `sdlc.__version__` (`_resolve_version()`'s
    fallback), so it naturally compares equal — no false positive for the way
    the test suite and local development invoke it.
    """
    name = "Installed controller vs checkout"
    installed = installed_version if installed_version is not None else INSTALLED_VERSION
    checkout = base_ref_controller_version(repo_root)
    if checkout is None:
        pyproject = repo_root / "controller" / "pyproject.toml"
        if not pyproject.is_file():
            return Finding(
                "install", name, "CLEAN",
                f"not applicable — no {pyproject} (not the sdlc framework checkout)",
            )
        try:
            checkout = _declared_version(pyproject.read_text(encoding="utf-8"))
        except OSError:
            checkout = None
        if checkout is None:
            return Finding(
                "install", name, "CLEAN",
                f"not applicable — {pyproject} has no readable [project].version",
            )

    if installed == checkout:
        return Finding(
            "install", name, "CLEAN",
            f"installed {installed} matches checkout {checkout}",
        )

    cmp = _compare_versions(installed, checkout)
    if cmp == 0:
        return Finding(
            "install", name, "CLEAN",
            f"installed {installed} matches checkout {checkout}",
        )
    if cmp < 0:
        return Finding(
            "install", name, "WARN",
            f"installed {installed}, checkout {checkout} — the installed "
            "controller is behind this checkout",
            "reinstall from the checkout: bash scripts/install-controller.sh "
            "&& sdlc dashboard --restart",
        )
    return Finding(
        "install", name, "WARN",
        f"installed {installed}, checkout {checkout} — the installed "
        "controller is ahead of this checkout",
        "git pull the checkout to catch up to the installed controller",
    )


def check_ledger(db_path: Path) -> Finding:
    """Verify the ledger is readable and its schema is current (migrations applied)."""
    if not db_path.exists():
        return Finding(
            "ledger",
            "Ledger schema + integrity",
            "CLEAN",
            "no ledger yet — nothing has been built in this repo",
        )

    expected = {version: name for version, name, *_ in _MIGRATIONS}
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)
    except sqlite3.Error as exc:
        return Finding(
            "ledger",
            "Ledger schema + integrity",
            "FAIL",
            f"ledger could not be opened: {exc}",
            "inspect/restore .sdlc-state.db (a fresh build recreates it)",
        )
    try:
        try:
            applied = {
                row[0]: row[1]
                for row in conn.execute("SELECT version, name FROM _migrations").fetchall()
            }
        except sqlite3.DatabaseError:
            # Either the file is corrupt or it predates the migration framework
            # (no _migrations table). Probe the runs table to tell them apart.
            try:
                conn.execute("SELECT count(*) FROM runs").fetchone()
            except sqlite3.DatabaseError as exc:
                return Finding(
                    "ledger",
                    "Ledger schema + integrity",
                    "FAIL",
                    f"ledger is unreadable / corrupt: {exc}",
                    "inspect/restore .sdlc-state.db (a fresh build recreates it)",
                )
            return Finding(
                "ledger",
                "Ledger schema + integrity",
                "WARN",
                "ledger predates the migration framework (no _migrations table)",
                "any `sdlc` verb auto-migrates it on next use (Epic-12 12.2-003)",
            )
        # _migrations read; confirm the core table reads too (integrity probe).
        conn.execute("SELECT count(*) FROM runs").fetchone()
    except sqlite3.DatabaseError as exc:
        return Finding(
            "ledger",
            "Ledger schema + integrity",
            "FAIL",
            f"ledger is unreadable / corrupt: {exc}",
            "inspect/restore .sdlc-state.db (a fresh build recreates it)",
        )
    finally:
        conn.close()

    # Name-aware, not version-only (Issue #621): a ledger bootstrapped before a
    # migration renumbering can hold a stale row (e.g. legacy ``(1, 'init')``)
    # whose version matches but whose name disagrees with the migration's
    # current identity. Comparing names as well as versions surfaces that drift
    # as behind-schema instead of falsely reporting CLEAN.
    missing = {version for version, name in expected.items() if applied.get(version) != name}
    if missing:
        return Finding(
            "ledger",
            "Ledger schema + integrity",
            "WARN",
            f"schema behind by {len(missing)} migration(s): {sorted(missing)}",
            "any `sdlc` verb auto-migrates it on next use (Epic-12 12.2-003)",
        )
    return Finding(
        "ledger",
        "Ledger schema + integrity",
        "CLEAN",
        "schema current, ledger readable",
    )


def check_ledger_ignored(repo_root: Path, db_path: Path) -> Finding:
    """Warn when the ledger would show up in the repo's ``git status`` (issue #739).

    ``Ledger.init()`` excludes its own files, but a ledger created by an older
    controller, or one whose exclude was lost with a re-clone, sits untracked
    until the next run — visible as a dirty repo and one ``git add -A`` from a
    committed SQLite database. Asked of git itself (``check-ignore``), so any
    ignore source counts. CLEAN when there is no ledger yet, or the check cannot
    run (no git, not a repo, ledger outside the repo): advisory only.
    """
    name = "Ledger ignored by git"
    if not db_path.exists():
        return Finding("ledger", name, "CLEAN", "no ledger yet — nothing to ignore")
    try:
        rel = db_path.resolve().relative_to(repo_root.resolve())
    except ValueError:
        return Finding("ledger", name, "CLEAN", f"ledger lives outside {repo_root}")
    try:
        res = subprocess.run(
            ["git", "-C", str(repo_root), "check-ignore", "-q", str(rel)],
            capture_output=True, text=True, timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return Finding("ledger", name, "CLEAN", "git unavailable — ignore status unknown")
    if res.returncode == 0:
        return Finding("ledger", name, "CLEAN", f"{rel} is ignored")
    if res.returncode != 1:
        return Finding("ledger", name, "CLEAN", f"{repo_root} is not a git repo")
    return Finding(
        "ledger",
        name,
        "WARN",
        f"{rel} (and its -shm/-wal sidecars and .logs/ dir) is not ignored — "
        "it shows as untracked in `git status` and a `git add -A` would commit it",
        "the next `sdlc build`/`sdlc fix` adds `.sdlc-state.db*` to .git/info/exclude; "
        "or add that line to .gitignore now",
    )


def check_fleet_queue(client: QueueClient) -> Finding:
    """Probe the fleet queue (Story 35.1-002): reachable, identity accepted, version.

    One ``GET /health``: any answer proves reachability, a 200 proves the
    service's identity gate admitted this machine, and its body carries the
    controller version the service runs.
    """
    name = "Fleet queue"
    try:
        health = client.health()
    except QueueRefused:
        return Finding(
            "fleet-queue",
            name,
            "FAIL",
            f"{client.url} is reachable but identity not accepted (403)",
            "add this machine's tailnet login to the service's --allow / SDLC_QUEUE_ALLOW, "
            "or set SDLC_QUEUE_TOKEN to the service's shared secret",
        )
    except QueueError as exc:
        return Finding(
            "fleet-queue",
            name,
            "FAIL",
            str(exc),
            "check `sdlc queue serve` is running on the host and its tailnet address "
            "matches SDLC_QUEUE_URL; unset SDLC_QUEUE_URL to use the local queue",
        )
    version = health.get("controller_version")
    shown = f"v{version}" if version else "unknown version"
    return Finding(
        "fleet-queue",
        name,
        "CLEAN",
        f"{client.url} reachable · identity accepted · service controller {shown}",
    )


def check_fleet_queue_configured(
    *, agent_path: Path | None = None, unit_path: Path | None = None
) -> Finding | None:
    """:func:`check_fleet_queue` for the configured URL, or ``None`` when there is none.

    The token is this shell's ``SDLC_QUEUE_TOKEN``, else the one the installed worker
    agent carries (Story 35.2-011): an SSH shell has none, and the service would
    refuse it (403) while the worker it admits is registered and heartbeating.
    """
    try:
        url = resolve_queue_url()
    except QueueError as exc:
        return Finding(
            "fleet-queue",
            "Fleet queue",
            "FAIL",
            str(exc),
            "fix SDLC_QUEUE_URL / .sdlc-queue.yaml / ~/.sdlc-fleet.yaml (queue_url: http://host:8790)",
        )
    if url is None:
        return None
    token = resolve_queue_token(agent_path=agent_path, unit_path=unit_path)
    return check_fleet_queue(QueueClient(url, token=token))


# Story 35.2-004: the LaunchAgent that keeps a fleet worker resident on the M3
# Max (template: templates/launchd/com.fxmartin.sdlc-worker.plist).
WORKER_LABEL = "com.fxmartin.sdlc-worker"


def default_worker_plist() -> Path:
    """Where `launchctl` loads the resident worker's LaunchAgent from."""
    return Path.home() / "Library" / "LaunchAgents" / f"{WORKER_LABEL}.plist"


# Story 35.2-008: the Linux twin — a systemd --user unit on the Hetzner dev box
# (template: templates/systemd/sdlc-worker.service). Its name, `WORKER_UNIT`, comes
# from `worker_selfcheck`, which is how the worker recognises its own cgroup.
def default_worker_unit() -> Path:
    """Where `systemctl --user` loads the resident worker's unit from."""
    config = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(config) / "systemd" / "user" / WORKER_UNIT


# Story 35.2-009: the Linux worker's dashboard, a sibling unit beside the worker's.
DASHBOARD_UNIT = "sdlc-dashboard.service"


def default_dashboard_unit() -> Path:
    """Where `systemctl --user` loads the worker's dashboard unit from."""
    return default_worker_unit().with_name(DASHBOARD_UNIT)


def _unit_exec_start(path: Path) -> list[str]:
    """The unit's ``ExecStart`` argv, as systemd would run it (Story 35.2-010).

    The unit's ``*.conf`` drop-ins follow it in name order, a later ``ExecStart=``
    replacing an earlier one and an empty one clearing it. Specifiers (``%h``)
    stay unexpanded: the templates carry them too. Raises ``OSError`` /
    ``ValueError`` for a unit that cannot be read or split.
    """
    command = ""
    drop_ins = sorted(path.with_name(f"{path.name}.d").glob("*.conf"))
    for source in (path, *drop_ins):
        in_service = False
        for raw in source.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if line.startswith("["):
                in_service = line == "[Service]"
            elif in_service and line.partition("=")[0].strip() == "ExecStart":
                command = line.partition("=")[2].strip()
    return shlex.split(command)


def _unit_value(value: str, home: Path) -> str:
    """Expand the two specifiers the template uses: ``%h`` (home) and ``%%``."""
    return value.replace("%%", "\0").replace("%h", str(home)).replace("\0", "%")


def _environment_file(path: Path) -> dict[str, str]:
    """``KEY=VALUE`` lines of an ``EnvironmentFile``; absent or unreadable is empty.

    The file is optional (``EnvironmentFile=-…``): it only carries the fallback
    ``SDLC_QUEUE_TOKEN``, and a worker without it simply goes by `tailscale whois`.
    """
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return {}
    env: dict[str, str] = {}
    for raw in lines:
        line = raw.strip().removeprefix("export ").strip()
        if not line or line.startswith(("#", ";")) or "=" not in line:
            continue
        key, _, value = line.partition("=")
        value = value.strip()
        # As systemd: an unquoted value is the whole rest of the line, spaces and all.
        if value.startswith(("'", '"')):
            try:
                words = shlex.split(value)
            except ValueError:
                words = [value]
            value = words[0] if words else ""
        env[key.strip()] = value
    return env


def read_worker_unit(path: Path, *, home: Path | None = None) -> dict[str, str]:
    """The worker unit's own environment — what systemd starts the worker with.

    The systemd counterpart of reading the LaunchAgent plist: the worker is
    started with the unit's environment (and its ``EnvironmentFile``, which
    overrides ``Environment=`` as in systemd), not the shell's, so that is what
    decides which queue it drains. As systemd does, the unit is followed by its
    ``*.conf`` drop-ins in ``<unit>.d/`` — where ``systemctl --user edit``
    writes, and which a bootstrap re-run never overwrites — in name order: a
    later assignment wins, an empty one resets the list before it, and a key
    may be spaced from its ``=``. Raises ``OSError``/``ValueError`` for a unit
    that cannot be read; the caller turns that into a FAIL.
    """
    home = home or Path.home()
    env: dict[str, str] = {}
    env_files: list[Path] = []
    drop_ins = sorted(path.with_name(f"{path.name}.d").glob("*.conf"))
    for source in (path, *drop_ins):
        in_service = False
        for raw in source.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith(("#", ";")):
                continue
            if line.startswith("["):
                in_service = line == "[Service]"
                continue
            key, _, value = line.partition("=")
            if not in_service:
                continue
            key = key.strip()
            value = _unit_value(value.strip(), home)
            if key == "Environment":
                if not value:
                    env.clear()
                for word in shlex.split(value):
                    name, _, setting = word.partition("=")
                    env[name] = setting
            elif key == "EnvironmentFile":
                if value:
                    env_files.append(Path(value.removeprefix("-")))
                else:
                    env_files.clear()
    for file in env_files:
        env.update(_environment_file(file))
    return env


def check_fleet_worker(
    list_workers: Callable[[], list[WorkerRecord]], *, host: str, service: str = "launchd"
) -> Finding:
    """Is this machine's resident worker registered with the queue and online? (Story 35.2-004)

    Matches on ``host`` rather than a worker name: the LaunchAgent template owns
    the name, and "a worker for this machine is heartbeating" is the question.
    ``service`` says which supervisor owns the worker (``systemd`` on the Linux
    dev box, Story 35.2-008) and so which remedy reads right.
    """
    name = "Fleet worker"
    if service == "systemd":
        remedy = (
            "check the unit is running (`systemctl --user status sdlc-worker`) "
            "and read `journalctl --user -u sdlc-worker`"
        )
    else:
        remedy = (
            f"check the LaunchAgent is loaded (`launchctl print gui/$(id -u)/{WORKER_LABEL}`) "
            "and read ~/.local/state/sdlc/worker.log"
        )
    try:
        workers = [w for w in list_workers() if w.host == host]
    # A local store that is not a database raises sqlite3.DatabaseError
    # (`list_workers` absorbs only a missing table). `check_queue` reports the
    # file itself; this check must FAIL beside it, never crash `sdlc doctor`.
    except (QueueError, sqlite3.DatabaseError) as exc:
        return Finding("fleet-worker", name, "FAIL", f"could not list workers: {exc}", remedy)
    if not workers:
        return Finding(
            "fleet-worker", name, "FAIL", f"not registered — no worker for host {host}", remedy
        )
    online = [w for w in workers if w.is_online()]
    if not online:
        newest = max(workers, key=lambda w: w.last_heartbeat)
        return Finding(
            "fleet-worker",
            name,
            "FAIL",
            f"{newest.name} is registered but offline (last heartbeat {newest.last_heartbeat})",
            remedy,
        )
    return Finding(
        "fleet-worker",
        name,
        "CLEAN",
        f"{', '.join(w.name for w in online)} registered and online ({host})",
    )


def check_forge_credentials(
    *,
    agent_path: Path | None = None,
    unit_path: Path | None = None,
    work_dir: Path | None = None,
    probe: Callable[[str, str], bool] | None = None,
) -> Finding | None:
    """Per forge host this worker may be offered jobs for: can its CLI authenticate git? (35.2-006)

    A worker clones and fetches over ``http(s)`` with the forge CLI as the credential
    helper and no UI, so a missing login does not prompt — the job is refused. The
    hosts are the ones its clones under ``~/Work`` sit on. ``None`` on a machine that
    runs no resident worker — neither the LaunchAgent nor the systemd unit (Story
    35.2-008) — or whose clones are all ssh or local.
    """
    from sdlc.queue_worker import (
        clone_forge_hosts,
        default_work_dir,
        forge_cli,
        forge_credential_ok,
    )

    installed = (agent_path or default_worker_plist(), unit_path or default_worker_unit())
    if not any(path.exists() for path in installed):
        return None
    hosts = clone_forge_hosts(work_dir if work_dir is not None else default_work_dir())
    if not hosts:
        return None
    can_authenticate = probe or forge_credential_ok
    missing = {host: scheme for host, scheme in hosts.items() if not can_authenticate(host, scheme)}
    name = "Forge credentials"
    state = ", ".join(
        f"{host} ({forge_cli(host)}) {'missing' if host in missing else 'ok'}"
        for host in sorted(hosts)
    )
    if not missing:
        return Finding(
            "forge-credentials", name, "CLEAN", f"usable non-interactively: {state}"
        )
    return Finding(
        "forge-credentials", name, "FAIL",
        f"{state} — the worker refuses (and stops being offered) jobs on a missing one "
        "rather than prompt",
        "; ".join(f"{forge_cli(host)} auth login --hostname {host}" for host in sorted(missing)),
    )


# Story 35.4-006: the worker's own dashboard, which the XPS relays a remote run's
# detail from (template: templates/launchd/com.fxmartin.sdlc-dashboard.plist).
DASHBOARD_LABEL = "com.fxmartin.sdlc-dashboard"
_DASHBOARD_PROBE_TIMEOUT_S = 3.0


def _plist_option(args: list[str], flag: str) -> str | None:
    """``flag``'s value in a ProgramArguments list (`--flag X` or `--flag=X`)."""
    for i, arg in enumerate(args):
        if arg == flag:
            return args[i + 1] if i + 1 < len(args) else None
        if arg.startswith(f"{flag}="):
            return arg.removeprefix(f"{flag}=")
    return None


def _dashboard_probe(origin: str) -> str | None:
    """Why ``origin``'s dashboard does not answer, or None when it does.

    A plain GET of `/favicon.ico` (a 204, no ledger read): read-only and quiet,
    reached directly like the XPS reaches it — never through an env proxy.
    """
    import urllib.request

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(f"{origin}/favicon.ico", timeout=_DASHBOARD_PROBE_TIMEOUT_S):
            return None
    except Exception as exc:  # noqa: BLE001 - any failure to answer is the finding
        return str(getattr(exc, "reason", None) or exc)


def check_worker_dashboard(
    *,
    agent_path: Path | None = None,
    unit_path: Path | None = None,
    probe: Callable[[str], str | None] | None = None,
) -> Finding | None:
    """Does the dashboard this worker advertises answer? (Story 35.4-006)

    ``None`` on a machine that installed neither the worker LaunchAgent nor —
    Story 35.2-010 — the Linux worker unit, and when the installed one cannot be
    read (:func:`check_fleet_worker_installed` reports that). The XPS shows a
    remote run's stories, events and cost by relaying this dashboard, so a worker
    that advertises none — or one that does not answer — leaves every run it owns
    header-only there. Both paths default to the installed ones only when neither
    is given.

    Only the plist's (or unit's ``ExecStart``) ``--dashboard-url`` counts: it is
    all `queue run` reads. ``SDLC_DASHBOARD_URL`` in the agent's environment is a
    bare build's input, which the worker ignores — its pushes would still blank
    the run's URL, so counting it would report CLEAN for a dashboard the XPS is
    never told of.
    """
    from sdlc.registry import normalize_dashboard_url

    if agent_path is None and unit_path is None:
        agent_path, unit_path = default_worker_plist(), default_worker_unit()
    name = "Worker dashboard"
    try:
        if agent_path is not None and agent_path.exists():
            plist = plistlib.loads(agent_path.read_bytes())
            args = [str(a) for a in plist.get("ProgramArguments") or []]
            remedy = (
                "re-run scripts/fleet-bootstrap.sh from the config repo: it renders both agents from "
                "templates/launchd/, the worker advertising the dashboard with --dashboard-url "
                f"(`launchctl print gui/$(id -u)/{DASHBOARD_LABEL}` shows the dashboard)"
            )
        elif unit_path is not None and unit_path.exists():
            args = _unit_exec_start(unit_path)
            remedy = (
                "re-run scripts/fleet-bootstrap.sh from the config repo: it renders both units from "
                "templates/systemd/, the worker advertising the dashboard with --dashboard-url "
                "(`systemctl --user status sdlc-dashboard` shows the dashboard)"
            )
        else:
            return None
    except Exception:  # noqa: BLE001 - see check_fleet_worker_installed
        return None
    advertised = _plist_option(args, "--dashboard-url")
    if not advertised:
        return Finding(
            "worker-dashboard", name, "WARN",
            "the worker advertises no dashboard URL — its runs show header-only on the XPS",
            remedy,
        )
    try:
        origin = normalize_dashboard_url(advertised)
    except ValueError as exc:
        return Finding("worker-dashboard", name, "WARN", f"the advertised URL is unusable: {exc}", remedy)
    failure = (probe or _dashboard_probe)(origin)
    if failure is not None:
        return Finding(
            "worker-dashboard", name, "WARN",
            f"{origin} does not answer ({failure}) — its runs show header-only on the XPS",
            remedy,
        )
    return Finding("worker-dashboard", name, "CLEAN", f"{origin} answers")


# Story 35.2-009: an installed agent whose arguments no longer match its template.
# 35.4-006 added `--dashboard-url` to the worker template, merged, and no Mac ever
# re-rendered the agent — so every remote run read "detail unavailable".
_FLEET_AGENT_LABELS = (WORKER_LABEL, DASHBOARD_LABEL, QUEUE_SERVICE_LABEL)
# Story 35.2-010: the Linux twins, compared by their ExecStart. Always worker `dev` on
# the shared pools, so nothing in them is the host's to choose.
_FLEET_UNITS = (WORKER_UNIT, DASHBOARD_UNIT)
_TAILNET_IP = "__TAILNET_IP__"
# `tailscale ip -4` is always in the CGNAT block 100.64.0.0/10 — never 0.0.0.0 or a LAN address.
_TAILNET_IPV4 = r"100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])(?:\.\d{1,3}){2}"
# What the worker's host chooses, not the template: the M3's name and pools are its defaults,
# and a registered `--host` (the M3 is `m3max`, its hostname `m3-max`) or `--slots` cap is its
# own — the bootstrap keeps both. Worker only: the dashboard's `--host` must stay a tailnet IP.
_HOST_CHOSEN_FLAGS = ("--worker", "--pool", "--host", "--slots")


def default_dashboard_plist() -> Path:
    """Where `launchctl` loads the worker's dashboard LaunchAgent from."""
    return Path.home() / "Library" / "LaunchAgents" / f"{DASHBOARD_LABEL}.plist"


def _argument_groups(args: list[str]) -> list[str]:
    """ProgramArguments as comparable units: ``--flag value`` is one, a bare word is one."""
    groups: list[str] = []
    i = 0
    while i < len(args):
        arg = args[i]
        if arg.startswith("--") and "=" in arg:
            flag, _, value = arg.partition("=")
            groups.append(f"{flag} {value}")
        elif arg.startswith("--") and i + 1 < len(args) and not args[i + 1].startswith("--"):
            groups.append(f"{arg} {args[i + 1]}")
            i += 1
        else:
            groups.append(arg)
        i += 1
    return groups


def _drift(
    expected: list[str], installed: list[str], host_chosen: tuple[str, ...] = ()
) -> tuple[list[str], list[str]]:
    """(missing, unexpected) argument groups. A tailnet address matches any tailnet address.

    A ``host_chosen`` flag's installed value stands in for the template's, and is
    no drift where the template has none.
    """
    for flag in host_chosen:
        own = [g for g in installed if g.startswith(f"{flag} ")]
        template_own = [g for g in expected if g.startswith(f"{flag} ")]
        if template_own or own:
            expected = [g for g in expected if g not in template_own] + (
                own or [f"{flag} <{flag.removeprefix('--')}>"]
            )
    remaining = list(installed)
    missing: list[str] = []
    for want in expected:
        pattern = re.compile(_TAILNET_IPV4.join(re.escape(part) for part in want.split(_TAILNET_IP)))
        hit = next((g for g in remaining if pattern.fullmatch(g)), None)
        if hit is None:
            missing.append(want.replace(_TAILNET_IP, "<tailnet ip>"))
        else:
            remaining.remove(hit)
    return missing, remaining


def check_fleet_agent_drift(
    repo_root: Path,
    *,
    agents: dict[str, Path] | None = None,
    units: dict[str, Path] | None = None,
    home: Path | None = None,
) -> Finding | None:
    """Do the installed fleet LaunchAgents still match their templates? (Story 35.2-009)

    Each installed worker, dashboard or queue agent's ``ProgramArguments`` is
    compared with ``templates/launchd/<label>.plist`` rendered for this host
    (``__HOME__`` is the home; the worker's own ``--worker`` / ``--pool`` /
    ``--host`` / ``--slots`` choices stand; any tailnet (100.64.0.0/10) address satisfies ``__TAILNET_IP__``, so doctor never asks
    tailscale). The templates are this checkout's, else those of the config checkout
    ``~/.claude/CLAUDE.md`` links into (``install.sh --core``), so doctor run from
    ``~`` or another project still checks. ``None`` when no agent is installed here
    or neither checkout carries templates; an agent whose plist cannot be read is
    left to the checks that report it. A WARN names each drifting agent and its
    missing or unexpected arguments, and the bootstrap run that re-renders them.

    The Linux worker's systemd units (Story 35.2-010) are compared the same way,
    by ``ExecStart`` against ``templates/systemd/<unit>``. ``agents`` and
    ``units`` default to the installed paths only when neither is given.
    """
    home = home or Path.home()
    if agents is None and units is None:
        agents = {
            WORKER_LABEL: default_worker_plist(),
            DASHBOARD_LABEL: default_dashboard_plist(),
            QUEUE_SERVICE_LABEL: default_queue_service_plist(),
        }
        units = {WORKER_UNIT: default_worker_unit(), DASHBOARD_UNIT: default_dashboard_unit()}
    agents, units = agents or {}, units or {}
    if not (repo_root / "templates" / "launchd").is_dir():
        try:
            repo_root = (home / ".claude" / "CLAUDE.md").resolve().parent
        except (OSError, RuntimeError):  # a symlink loop (RuntimeError before 3.13): no checkout
            return None
    templates = repo_root / "templates" / "launchd"
    installed_args: dict[str, list[str]] = {}
    drifting: list[str] = []
    checked = 0
    for label in _FLEET_AGENT_LABELS:
        path, template = agents.get(label), templates / f"{label}.plist"
        if path is None or not path.is_file() or not template.is_file():
            continue
        try:
            args = [str(a) for a in plistlib.loads(path.read_bytes()).get("ProgramArguments") or []]
            expected = [
                str(a).replace("__HOME__", str(home))
                for a in plistlib.loads(template.read_bytes())["ProgramArguments"]
            ]
        except Exception:  # noqa: BLE001 - see check_queue_service
            continue
        checked += 1
        installed_args[label] = args
        host_chosen = _HOST_CHOSEN_FLAGS if label == WORKER_LABEL else ()
        missing, unexpected = _drift(_argument_groups(expected), _argument_groups(args), host_chosen)
        if missing or unexpected:
            parts = [f"missing `{g}`" for g in missing] + [f"unexpected `{g}`" for g in unexpected]
            drifting.append(f"{label}: {'; '.join(parts)}")
    agents_drift = bool(drifting)
    for unit in _FLEET_UNITS:
        path, template = units.get(unit), repo_root / "templates" / "systemd" / unit
        if path is None or not path.is_file() or not template.is_file():
            continue
        try:
            args, expected = _unit_exec_start(path), _unit_exec_start(template)
        except (OSError, UnicodeDecodeError, ValueError):
            continue
        checked += 1
        missing, unexpected = _drift(_argument_groups(expected), _argument_groups(args))
        if missing or unexpected:
            parts = [f"missing `{g}`" for g in missing] + [f"unexpected `{g}`" for g in unexpected]
            drifting.append(f"{unit}: {'; '.join(parts)}")
    name = "Fleet agents"
    if not checked:
        return None
    if not drifting:
        return Finding("fleet-agent-drift", name, "CLEAN", f"{checked} installed agent(s) match their templates")

    try:
        url = resolve_queue_url()
    except QueueError:
        url = None
    detail = "installed agent no longer matches its template — " + " | ".join(drifting)
    if not agents_drift:
        # Linux refuses --worker / --pool: the units are always worker dev.
        command = f"{repo_root}/scripts/fleet-bootstrap.sh --queue-url {url or 'URL'}"
        return Finding(
            "fleet-agent-drift", name, "WARN", detail,
            f"{command} (re-renders both units from templates/systemd/; a worker with a job "
            "in flight is left pending restart)",
        )
    worker = _argument_groups(installed_args.get(WORKER_LABEL, []))
    name_flag = next((g for g in worker if g.startswith("--worker ")), "--worker NAME")
    pools = [g for g in worker if g.startswith("--pool ")] or ["--pool POOL"]
    # Repeated so the re-render keeps them even where the installed plist cannot be read back.
    own = [g for g in worker if g.startswith(("--host ", "--slots "))]
    command = f"{repo_root}/scripts/fleet-bootstrap.sh {name_flag} {' '.join(pools + own)}"
    command += f" --queue-url {url or 'URL'}"
    if QUEUE_SERVICE_LABEL in installed_args:
        command += " --queue-service"
    return Finding(
        "fleet-agent-drift", name, "WARN", detail,
        f"{command} (re-renders every agent from templates/launchd/; --dry-run shows the diff)",
    )


def _installed_worker_agent(plist: Path, unit: Path) -> tuple[dict[str, str], str | None]:
    """The installed worker's environment and its ``--host``, or ``({}, None)``.

    Best-effort, for the checks that only borrow the agent's identity: an absent or
    unreadable agent yields nothing, and :func:`check_fleet_worker_installed` is the
    one that reports it. Only the LaunchAgent carries ``--host``.
    """
    try:
        if plist.exists():
            data = plistlib.loads(plist.read_bytes())
            env = {str(k): str(v) for k, v in (data.get("EnvironmentVariables") or {}).items()}
            return env, _agent_host(data)
        if unit.exists():
            return read_worker_unit(unit), None
    except Exception:  # noqa: BLE001 - see check_fleet_worker_installed
        return {}, None
    return {}, None


def worker_registry_path(
    *, agent_path: Path | None = None, unit_path: Path | None = None
) -> Path | None:
    """The registry the installed worker agent resolves, or None with no agent installed.

    launchd and systemd start the worker with the agent's environment, not the
    shell's, so ``XDG_STATE_HOME`` pinned there sends its runs (and its dashboard's
    reads) to a registry an SSH shell without it never opens (Story 35.5-006).
    """
    plist = agent_path or default_worker_plist()
    unit = unit_path or default_worker_unit()
    if not (plist.exists() or unit.exists()):
        return None
    env, _host = _installed_worker_agent(plist, unit)
    return registry_path_for(env)


def check_registry_path(
    *,
    agent_path: Path | None = None,
    unit_path: Path | None = None,
    shell_path: Path | None = None,
) -> Finding | None:
    """WARN when this shell and the installed worker agent resolve different registries.

    Story 35.5-006. A run the worker registered is only found, and a hand-closed
    one only updated, in the worker's registry; a shell resolving another file
    reads a registry that never held the run. ``None`` where no worker is
    installed: there is no second registry to disagree with.
    """
    worker = worker_registry_path(agent_path=agent_path, unit_path=unit_path)
    if worker is None:
        return None
    shell = shell_path if shell_path is not None else registry_path_for(os.environ)
    if worker == shell:
        return Finding(
            "registry-path", "Run registry path", "CLEAN",
            f"this shell and the worker agent both use {worker}",
        )
    return Finding(
        "registry-path", "Run registry path", "WARN",
        f"the worker agent keeps its runs in {worker} but this shell resolves {shell}",
        f"export XDG_STATE_HOME to the worker agent's value (e.g. $HOME/.local/state) in "
        f"your shell profile, or set SDLC_REGISTRY_PATH={worker}",
    )


def _agent_host(plist_data: dict) -> str | None:
    """The name after ``--host`` in a worker plist's ``ProgramArguments``, if any."""
    args = [str(a) for a in plist_data.get("ProgramArguments") or []]
    for flag, value in itertools.pairwise(args):
        if flag == "--host":
            return value
    return None


def installed_worker_identity(
    *, agent_path: Path | None = None, unit_path: Path | None = None
) -> tuple[str | None, str | None]:
    """The installed worker agent's ``--worker`` name and ``--dashboard-url``.

    A build started by hand has no ``SDLC_WORKER``; named for the hostname it
    lands in the fleet view under a worker that never registered (``m3-max``
    beside the agent's ``m3max``) and advertises no dashboard. Best-effort like
    :func:`_installed_worker_agent`: no agent, or one that cannot be read, is
    ``(None, None)``.
    """
    plist = agent_path or default_worker_plist()
    unit = unit_path or default_worker_unit()
    try:
        if plist.exists():
            data = plistlib.loads(plist.read_bytes())
            args = [str(a) for a in data.get("ProgramArguments") or []]
        elif unit.exists():
            args = _unit_exec_start(unit)
        else:
            return None, None
    except Exception:  # noqa: BLE001 - see check_fleet_worker_installed
        return None, None
    flags = dict(itertools.pairwise(args))
    return flags.get("--worker"), flags.get("--dashboard-url")


def check_fleet_worker_installed(
    *,
    agent_path: Path | None = None,
    unit_path: Path | None = None,
    host: str | None = None,
    queue_path: Path | None = None,
) -> Finding | None:
    """:func:`check_fleet_worker`, but only on a machine that installed the worker agent.

    That is the LaunchAgent on a Mac or — Story 35.2-008 — the systemd ``--user``
    unit on the Linux dev box; the LaunchAgent wins where both exist. ``None``
    elsewhere: a laptop that never runs a resident worker has nothing to report,
    and doctor must not nag it.

    launchd and systemd start the worker with the agent's environment, not this
    shell's, so that is what decides which queue it drains. When the agent (or the
    per-user ``~/.sdlc-fleet.yaml`` it reads) names a fleet queue (Story 35.2-005)
    the worker registers *there*, and that service is the one asked. Otherwise it
    registers in the store its agent pins, which is asked instead; when that
    differs from this shell's (``queue_path``, default ``default_queue_path()``),
    an online worker is a WARN: jobs enqueued from this shell land in a file it
    never drains. So is a fleet queue only this shell resolves
    (``resolve_queue_url``): its enqueues go to a service the worker is not
    pointed at.
    """
    path = agent_path or default_worker_plist()
    unit = unit_path or default_worker_unit()
    if path.exists():
        service, installed, template = "launchd", path, "templates/launchd/com.fxmartin.sdlc-worker.plist"
    elif unit.exists():
        service, installed, template = "systemd", unit, "templates/systemd/sdlc-worker.service"
    else:
        return None
    try:
        if service == "launchd":
            plist = plistlib.loads(path.read_bytes())
            env = {str(k): str(v) for k, v in (plist.get("EnvironmentVariables") or {}).items()}
            # The worker registers as its agent's `--host` (the M3 Max: `m3max`, not `m3-max`).
            host = host or _agent_host(plist)
        else:
            env = read_worker_unit(unit)
    # As in check_queue_service: plistlib's errors are not a closed set, and a
    # plist that is not a dict fails on `.get` — a FAIL either way, never a crash.
    except Exception as exc:  # noqa: BLE001
        return Finding(
            "fleet-worker", "Fleet worker", "FAIL",
            f"{installed} is unreadable: {exc}",
            f"reinstall it from {template}",
        )
    host = host or socket.gethostname().split(".")[0]
    try:
        worker_url = resolve_queue_url(environ=env)
    except QueueError as exc:
        return Finding(
            "fleet-worker", "Fleet worker", "FAIL",
            f"the worker's fleet queue URL is unusable: {exc}",
            "fix queue_url: in ~/.sdlc-fleet.yaml, or SDLC_QUEUE_URL in the worker's "
            + ("plist" if service == "launchd" else "~/.config/sdlc/worker.env"),
        )
    if worker_url is not None:
        # The worker drains the service, so it is the service that knows it.
        token = env.get(QUEUE_TOKEN_ENV) or os.environ.get(QUEUE_TOKEN_ENV) or None
        return check_fleet_worker(
            QueueClient(worker_url, token=token).list_workers, host=host, service=service
        )
    store = _service_store_path(env)
    finding = check_fleet_worker(QueueStore(store).list_workers, host=host, service=service)
    if finding.status != "CLEAN":
        return finding
    try:
        url = resolve_queue_url()
    except QueueError:
        url = None  # malformed: `--enqueue` refuses it and the fleet-queue finding FAILs it
    if url is not None:
        if service == "systemd":
            owner = "the unit's environment"
            fix = (
                "set queue_url: in ~/.sdlc-fleet.yaml (the unit reads it as you) so it drains "
                "the fleet queue, or unset SDLC_QUEUE_URL here to enqueue to this box's own queue"
            )
        else:
            owner = "launchd's environment"
            fix = (
                "set SDLC_QUEUE_URL in the worker plist's EnvironmentVariables (or queue_url: in "
                "~/.sdlc-fleet.yaml) so it drains the fleet queue, or unset it here to enqueue "
                "to this Mac's own queue"
            )
        return Finding(
            "fleet-worker", "Fleet worker", "WARN",
            f"{finding.detail} — but this shell enqueues to the fleet queue at {url}, which "
            f"the worker is not pointed at ({owner} does not carry it), so jobs "
            "enqueued here never reach it",
            fix,
        )
    local = queue_path if queue_path is not None else default_queue_path()
    if store == local:
        return finding
    return Finding(
        "fleet-worker", "Fleet worker", "WARN",
        f"{finding.detail} — but it drains {store} and this shell's `sdlc queue` uses "
        f"{local}, so jobs enqueued here never reach it",
        f"point both at one file: set SDLC_QUEUE_PATH={store} in your shell",
    )


def check_worker_self_check(
    *,
    state_dir: Path | None = None,
    claude_dir: Path | None = None,
    home: Path | None = None,
    system: str | None = None,
    service: str = "launchd",
) -> Finding:
    """What the resident worker last proved about running an agent (Story 35.2-007).

    Doctor runs in a shell, which carries disk access and sees no dialogs, so it
    cannot witness launchd's context itself. It reads the probe the worker ran
    from its own process — recorded with where it ran — and is CLEAN only for one
    that completed from the LaunchAgent. The TCC path verdict is a path test, the
    same from any context, so it is re-evaluated live.

    ``service="systemd"`` (Story 35.2-008) is the Linux dev box: the probe must
    have completed from the systemd unit, TCC does not exist there, and a failed
    probe is read from the journal — there is no dialog to answer.
    """
    from sdlc.worker_selfcheck import read_last_result, tcc_verdict

    name = "Worker self-check"
    systemd = service == "systemd"
    restart = (
        "systemctl --user restart sdlc-worker"
        if systemd
        else f"launchctl kickstart -k gui/$(id -u)/{WORKER_LABEL}"
    )
    context = "systemd unit" if systemd else "LaunchAgent"
    tcc = tcc_verdict(claude_dir=claude_dir, home=home, system=system)
    last = read_last_result(state_dir)
    if last is None:
        seen = "no self-check recorded — the worker has not completed one yet"
    else:
        outcome = "completed" if last["ok"] else f"failed ({last.get('reason') or 'no reason'})"
        from_service = last.get("systemd" if systemd else "launchd")
        origin = f"the {context}" if from_service else "a shell"
        seen = f"last probe {outcome} at {last.get('at') or 'an unknown time'} from {origin}"
    if tcc is not None:
        return Finding(
            "worker-self-check", name, "FAIL", f"{tcc}; {seen}",
            "move the checkout out of the protected folder, then " + restart,
        )
    verdict = "TCC paths clear" if (system or platform.system()) == "Darwin" else "TCC n/a (not macOS)"
    detail = f"{seen}; {verdict}"
    if last is None:
        return Finding("worker-self-check", name, "WARN", detail, restart)
    if not last["ok"]:
        return Finding(
            "worker-self-check", name, "FAIL", detail,
            (
                "read `journalctl --user -u sdlc-worker` (is `claude` logged in inside the dev "
                "shell?); the worker retries every 60 s and registers on its own"
                if systemd
                else "answer the dialog on the Mac (Keychain / Privacy & Security); the worker "
                "retries every 60 s and registers on its own — see ~/.local/state/sdlc/worker.log"
            ),
        )
    if not last.get("systemd" if systemd else "launchd"):
        context_name = "the unit's" if systemd else "launchd's"
        return Finding(
            "worker-self-check", name, "WARN",
            f"{detail} — that proves nothing about {context_name} context",
            restart if systemd else "restart the LaunchAgent so it probes from its own context: " + restart,
        )
    return Finding("worker-self-check", name, "CLEAN", detail)


# Story 35.2-014: the login Keychain holds the Claude login. When it locks — after an
# inactivity timeout or on sleep — the LaunchAgent's `claude` reads as not logged in
# and the worker drops out of the fleet until someone unlocks it at the Mac.
_LOGIN_KEYCHAIN = Path("Library") / "Keychains" / "login.keychain-db"
_KEYCHAIN_REMEDY = f"security set-keychain-settings ~/{_LOGIN_KEYCHAIN}"
_KEYCHAIN_TIMEOUT_S = 10


def _security_runner(argv: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(argv, capture_output=True, text=True, timeout=_KEYCHAIN_TIMEOUT_S, check=False)


def check_worker_keychain(
    *,
    agent_path: Path | None = None,
    home: Path | None = None,
    system: str | None = None,
    runner: Callable[[list[str]], subprocess.CompletedProcess[str]] | None = None,
) -> Finding | None:
    """Can this Mac worker's login Keychain lock on its own? (Story 35.2-014)

    ``None`` (n/a) off macOS and on a Mac without the worker LaunchAgent. Reads
    ``security show-keychain-info``: CLEAN only for ``no-timeout`` without
    ``lock-on-sleep``. A Keychain locked right now cannot be read ("User
    interaction is not allowed") — a WARN too, since the worker cannot reach the
    Claude login through it. Never FAIL: the worker may be up at this moment.
    """
    if (system or platform.system()) != "Darwin":
        return None
    if not (agent_path or default_worker_plist()).exists():
        return None
    keychain = (home or Path.home()) / _LOGIN_KEYCHAIN
    argv = ["security", "show-keychain-info", str(keychain)]
    name = "Worker Keychain"
    try:
        proc = (runner or _security_runner)(argv)
    except (OSError, subprocess.SubprocessError) as exc:
        return Finding(
            "worker-keychain", name, "WARN", f"could not read the login Keychain's settings: {exc}",
            f"run `security show-keychain-info ~/{_LOGIN_KEYCHAIN}` to see why",
        )
    output = f"{proc.stdout or ''}\n{proc.stderr or ''}".strip()
    if proc.returncode != 0:
        if "user interaction is not allowed" in output.lower():
            return Finding(
                "worker-keychain", name, "WARN",
                "the login Keychain is locked — the worker cannot reach the Claude login it holds",
                f"security unlock-keychain ~/{_LOGIN_KEYCHAIN}, then {_KEYCHAIN_REMEDY} "
                "so it stays unlocked",
            )
        first = next((line for line in output.splitlines() if line.strip()), "no output")
        return Finding(
            "worker-keychain", name, "WARN", f"could not read the login Keychain's settings: {first}",
            f"run `security show-keychain-info ~/{_LOGIN_KEYCHAIN}` to see why",
        )
    # The settings follow the quoted keychain path, which may itself contain any word.
    settings = output.rpartition('"')[2].split()
    locks = [s for s in settings if s == "lock-on-sleep" or s.startswith("timeout=")]
    if locks:
        return Finding(
            "worker-keychain", name, "WARN",
            f"the login Keychain locks on its own ({' '.join(locks)}) — the worker drops out "
            "of the fleet when it does",
            f"{_KEYCHAIN_REMEDY} (no flags: no auto-lock, no lock on sleep)",
        )
    return Finding("worker-keychain", name, "CLEAN", f"the login Keychain never locks on its own ({' '.join(settings)})")


# Story 35.2-016: Ubuntu lets only binaries an AppArmor profile attaches to create
# unprivileged user namespaces. /etc/apparmor.d/podman covers /usr/bin/podman, but a
# dev shell's podman lives in /nix/store: `podman info` works, `podman build` fails
# with `failed to reexec: Permission denied`, and deploy.sh cannot build the image.
_USERNS_SYSCTL = "kernel.apparmor_restrict_unprivileged_userns"
_USERNS_SYSCTL_PATH = Path("/proc/sys/kernel/apparmor_restrict_unprivileged_userns")
_APPARMOR_PROFILE_DIR = Path("/etc/apparmor.d")
# A profile header's attachment: `profile NAME /path … {`, `profile /path {` or `/path {`.
# Rules (`/nix/store/** rix,`) end in a comma, not a `{`, so they never match; a comma
# inside parentheses (`flags=(unconfined,attach_disconnected)`) separates flags instead.
_APPARMOR_ATTACHMENT_RE = re.compile(r"^\s*(?:profile\s+(?:[^\s/]\S*\s+)?)?(/[^\s{]+)(?:[^{,(]|\([^)]*\))*\{")


def _read_userns_sysctl() -> str | None:
    try:
        return _USERNS_SYSCTL_PATH.read_text(encoding="utf-8").strip()
    except OSError:
        return None


def _apparmor_attachments(profile_dir: Path) -> list[str]:
    """The executable paths (globs allowed) the profiles in ``profile_dir`` attach to."""
    try:
        files = [path for path in profile_dir.iterdir() if path.is_file()]
    except OSError:
        return []
    attachments: list[str] = []
    for path in files:
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        attachments += [m.group(1) for m in map(_APPARMOR_ATTACHMENT_RE.match, text.splitlines()) if m]
    return attachments


def check_sandbox_userns(
    *,
    system: str | None = None,
    read_sysctl: Callable[[], str | None] | None = None,
    which: Callable[[str], str | None] | None = None,
    profile_dir: Path | None = None,
) -> Finding | None:
    """Can rootless podman build the sandbox image under AppArmor? (Story 35.2-016)

    ``None`` (n/a) off Linux, on a kernel without the sysctl, and without podman.
    CLEAN when user namespaces are unrestricted or a profile attaches to podman's
    resolved path. WARN otherwise — never FAIL: the host still works as a worker,
    only without the sandbox (``--skip-sandbox-image``).
    """
    if (system or platform.system()) != "Linux":
        return None
    restricted = (read_sysctl or _read_userns_sysctl)()
    if restricted is None:
        return None
    name = "Sandbox user namespaces"
    if restricted != "1":
        return Finding("sandbox-userns", name, "CLEAN", f"{_USERNS_SYSCTL} = {restricted}: user namespaces are not restricted")
    podman = (which or shutil.which)("podman")
    if podman is None:
        return None
    resolved = os.path.realpath(podman)
    profiles = profile_dir or _APPARMOR_PROFILE_DIR
    attachments = _apparmor_attachments(profiles)
    if any(fnmatch.fnmatchcase(path, glob) for glob in attachments for path in {podman, resolved}):
        return Finding(
            "sandbox-userns", name, "CLEAN",
            f"{_USERNS_SYSCTL} = 1, and an AppArmor profile in {profiles} covers podman ({resolved})",
        )
    return Finding(
        "sandbox-userns", name, "WARN",
        f"{_USERNS_SYSCTL} = 1 and podman ({resolved}) is outside every AppArmor profile in "
        f"{profiles}: rootless `podman build` fails (failed to reexec: Permission denied), so "
        "the sandbox image cannot be built here",
        f"give {resolved} an AppArmor profile that allows `userns,` (as /etc/apparmor.d/podman "
        "does for /usr/bin/podman), or bootstrap without the sandbox: "
        "scripts/fleet-bootstrap.sh --skip-sandbox-image (scripts/deploy.sh --skip-sandbox-image)",
    )


def check_queue(queue_path: Path) -> Finding:
    """Verify the host-level development queue is readable and current.

    Reports schema currency the same way :func:`check_ledger` does, plus job
    counts by lifecycle state (Story 32.1-001 DoD). A queue that has never
    been written to (no host job has ever been enqueued) is CLEAN, not a
    problem — mirroring the absent-ledger case.
    """
    if not queue_path.exists():
        return Finding(
            "queue",
            "Development queue",
            "CLEAN",
            "no queue yet — nothing has been enqueued on this host",
        )

    expected = {version: name for version, name, *_ in _QUEUE_MIGRATIONS}
    try:
        conn = sqlite3.connect(f"file:{queue_path}?mode=ro", uri=True, timeout=2.0)
    except sqlite3.Error as exc:
        return Finding(
            "queue",
            "Development queue",
            "FAIL",
            f"queue could not be opened: {exc}",
            "inspect/restore queue.db (`sdlc queue add` recreates it)",
        )
    try:
        try:
            applied = {
                row[0]: row[1]
                for row in conn.execute("SELECT version, name FROM _migrations").fetchall()
            }
        except sqlite3.DatabaseError:
            try:
                conn.execute("SELECT count(*) FROM jobs").fetchone()
            except sqlite3.DatabaseError as exc:
                return Finding(
                    "queue",
                    "Development queue",
                    "FAIL",
                    f"queue is unreadable / corrupt: {exc}",
                    "inspect/restore queue.db (`sdlc queue add` recreates it)",
                )
            return Finding(
                "queue",
                "Development queue",
                "WARN",
                "queue predates the migration framework (no _migrations table)",
                "any `sdlc queue` verb auto-migrates it on next use",
            )
        counts = dict(
            conn.execute("SELECT state, COUNT(*) FROM jobs GROUP BY state").fetchall()
        )
    except sqlite3.DatabaseError as exc:
        return Finding(
            "queue",
            "Development queue",
            "FAIL",
            f"queue is unreadable / corrupt: {exc}",
            "inspect/restore queue.db (`sdlc queue add` recreates it)",
        )
    finally:
        conn.close()

    breakdown = (
        ", ".join(f"{n} {state}" for state, n in sorted(counts.items()))
        if counts
        else "no jobs recorded"
    )
    # Name-aware, not version-only (Issue #621) — see check_ledger.
    missing = {version for version, name in expected.items() if applied.get(version) != name}
    if missing:
        return Finding(
            "queue",
            "Development queue",
            "WARN",
            f"schema behind by {len(missing)} migration(s): {sorted(missing)}; {breakdown}",
            "any `sdlc queue` verb auto-migrates it on next use",
        )
    return Finding(
        "queue",
        "Development queue",
        "CLEAN",
        f"schema current; {breakdown} (host-wide)",
    )


def default_queue_service_plist() -> Path:
    """Where `launchctl` loads the queue service's LaunchAgent from."""
    return Path.home() / "Library" / "LaunchAgents" / f"{QUEUE_SERVICE_LABEL}.plist"


def _tcp_probe(host: str, port: int) -> bool:
    """True when something accepts a TCP connection on ``host:port``.

    Deliberately not an HTTP call: the service refuses unauthenticated callers
    (and logs each refusal), and doctor stays read-only and quiet.
    """
    try:
        with socket.create_connection((host, port), timeout=_QUEUE_SERVICE_PROBE_TIMEOUT_S):
            return True
    except OSError:
        return False


def _plist_bind(args: list[str]) -> str | None:
    """The ``--bind`` value in a ProgramArguments list (`--bind X` or `--bind=X`)."""
    for i, arg in enumerate(args):
        if arg == "--bind":
            return args[i + 1] if i + 1 < len(args) else None
        if arg.startswith("--bind="):
            return arg.removeprefix("--bind=")
    return None


def _service_store_path(env: dict[str, str]) -> Path:
    """The queue file the service resolves, from the plist's own environment.

    launchd starts it with a bare environment, so this repeats
    ``default_queue_path``'s order against the plist's variables rather than
    the shell's — the two disagreeing is exactly what the caller warns about.
    """
    if env.get("SDLC_QUEUE_PATH"):
        return Path(env["SDLC_QUEUE_PATH"])
    if env.get("XDG_STATE_HOME"):
        return Path(env["XDG_STATE_HOME"]) / "sdlc" / "queue.db"
    return Path.home() / ".sdlc" / "queue.db"


def check_queue_service(
    plist_path: Path,
    *,
    probe: Callable[[str, int], bool] = _tcp_probe,
    queue_path: Path | None = None,
) -> Finding:
    """Report whether the fleet queue service is up, where, and on which store.

    Story 35.1-003. The installed LaunchAgent plist is the source of truth for
    the bind address and the store, so doctor reads it rather than guessing:

    * **CLEAN, not installed** — no plist: this host does not serve the queue
      (every machine but home-lab), so the check is not applicable.
    * **FAIL** — a plist that cannot be read or names no ``--bind``, or a bind
      nothing is listening on (the service is down or crash-looping).
    * **WARN** — running, but on a store other than the one this shell's
      `sdlc queue` verbs use: jobs enqueued locally would never be served.
    * **CLEAN** — running; the detail names the bind and the store path.

    ``queue_path`` is the shell's own store (default: ``default_queue_path()``).
    """
    name = "Queue service"
    if not plist_path.is_file():
        return Finding(
            "queue-service", name, "CLEAN",
            f"not installed — this host does not serve the fleet queue "
            f"(no {plist_path.name})",
        )
    try:
        plist = plistlib.loads(plist_path.read_bytes())
        args = [str(a) for a in plist.get("ProgramArguments", [])]
        env = {str(k): str(v) for k, v in (plist.get("EnvironmentVariables") or {}).items()}
        err_log = str(plist.get("StandardErrorPath") or "")
    # Doctor is a diagnostic: a plist it cannot use is this check's FAIL, never a
    # crash of `sdlc doctor` / `sdlc status --markdown`. plistlib's errors are not
    # a closed set (expat's ExpatError, an IndexError for a stray <key>) and a
    # scalar ProgramArguments is a TypeError, so no exception tuple stays complete.
    except Exception as exc:  # noqa: BLE001
        return Finding(
            "queue-service", name, "FAIL",
            f"{plist_path} is unreadable: {exc}",
            "reinstall it from templates/launchd/com.fxmartin.sdlc-queue.plist",
        )
    bind = _plist_bind(args)
    if bind is None:
        return Finding(
            "queue-service", name, "FAIL",
            f"{plist_path} runs no `--bind` — `sdlc queue serve` will not start",
            "reinstall it from templates/launchd/com.fxmartin.sdlc-queue.plist",
        )

    store = _service_store_path(env)
    host, _, port = bind.rpartition(":")
    try:
        alive = probe(host.strip("[]"), int(port))
    except ValueError:
        alive = False
    if not alive:
        remedy = f"launchctl kickstart -k gui/$(id -u)/{QUEUE_SERVICE_LABEL}"
        # The plist says where stderr goes; without StandardErrorPath launchd
        # discards it, so there is no log to point at.
        if err_log:
            remedy += f"; then read {err_log}"
        return Finding(
            "queue-service", name, "FAIL",
            f"nothing is listening on {bind} (store {store})",
            remedy,
        )

    local = queue_path if queue_path is not None else default_queue_path()
    detail = f"running, listening on {bind}; store {store}"
    if store != local:
        return Finding(
            "queue-service", name, "WARN",
            f"{detail} — but this shell's `sdlc queue` uses {local}, so jobs "
            "enqueued here are not served",
            f"point both at one file: set SDLC_QUEUE_PATH={store} in your shell "
            "(or in the plist's EnvironmentVariables)",
        )
    return Finding("queue-service", name, "CLEAN", detail)


def check_queue_whois(
    plist_path: Path,
    *,
    whois: Callable[[str], str | None] = tailscale_whois,
) -> Finding | None:
    """Can `tailscale whois` answer for this host's own tailnet address? (Story 35.1-005)

    Only a queue agent with an identity allowlist (``--allow`` or
    ``SDLC_QUEUE_ALLOW`` in its plist) asks whois per request, so only then is it
    worth asking here, against the agent's own ``--bind`` address. A lookup that
    fails is a **WARN** quoting the CLI: on a Mac running the Tailscale GUI app
    the CLI cannot answer under launchd (#833), and every allowlisted peer would
    be refused as "identity unavailable". ``None`` when there is no agent, no
    allowlist, a loopback bind (token-only by design) or the lookup answers;
    an unusable plist is :func:`check_queue_service`'s FAIL, not this check's.
    """
    if not plist_path.is_file():
        return None
    try:
        plist = plistlib.loads(plist_path.read_bytes())
        args = [str(a) for a in plist.get("ProgramArguments", [])]
        env = {str(k): str(v) for k, v in (plist.get("EnvironmentVariables") or {}).items()}
    except Exception:  # noqa: BLE001 - see check_queue_service
        return None
    allowlist = [_plist_option(args, "--allow") or "", *env.get("SDLC_QUEUE_ALLOW", "").split(",")]
    bind = _plist_bind(args)
    if not any(entry.strip() for entry in allowlist) or bind is None:
        return None
    host = bind.rpartition(":")[0].strip("[]")
    try:
        if ipaddress.ip_address(host).is_loopback:
            return None
    except ValueError:
        return None
    try:
        whois(host)
    except WhoisUnavailable as exc:
        return Finding(
            "queue-identity", "Queue identity lookup", "WARN",
            f"`tailscale whois {host}` cannot answer: {exc} — the service refuses "
            "every allowlisted peer as \"identity unavailable\"",
            "on a Mac running the Tailscale GUI app the CLI cannot answer under launchd: "
            "give each worker SDLC_QUEUE_TOKEN (the service's shared secret) instead",
        )
    return None


def check_run_versions(registry: Registry, *, installed_version: str | None = None) -> Finding:
    """Warn when a live run started on a controller older than the install (issue #944).

    A reinstall swaps the tool's environment under every run on the host. Such a
    run parks its stories at the next stage boundary; this says why before it does.
    """
    name = "Live runs vs installed controller"
    installed = installed_version if installed_version is not None else INSTALLED_VERSION
    behind = [
        f"{run.run_id} ({run.controller_version})"
        for run in registry.active_sdlc_runs()
        if run.controller_version and _compare_versions(installed, run.controller_version) > 0
    ]
    if not behind:
        return Finding("runs", name, "CLEAN", f"no live run is behind the install ({installed})")
    return Finding(
        "runs", name, "WARN",
        f"installed {installed} is newer than live run(s): {', '.join(behind)}",
        "expect their stories to park needs_attention, then, in each run's repo, "
        "run: sdlc resume --run <id>",
    )


def check_runs(
    ledger: Ledger,
    registry: Registry,
    *,
    now: datetime | None = None,
    stale_after_s: int = _STALE_AFTER_S,
) -> Finding:
    """Detect stuck/stale runs: an IN_PROGRESS run with a dead pid or no activity.

    The registry's pid logic (Epic-11 11.2-001) is authoritative for liveness: a
    run still IN_PROGRESS whose pid is gone derives ``DEAD`` (crashed). A run with
    no registry entry is checked against the ledger's last activity instead, so a
    run whose registry record was pruned still surfaces when stale.
    """
    now = now or datetime.now(timezone.utc)

    dead: list[str] = []
    live_run_ids: set[str] = set()
    for record in registry.records():
        if derive_state(record) == "DEAD":
            dead.append(record.run_id)
        elif not record.finished_at:
            live_run_ids.add(record.run_id)

    # Ledger-side stale check: the latest run still IN_PROGRESS with no registry
    # liveness signal and no recent event is likely stuck (orphaned). A corrupt
    # or unreadable ledger is already reported by check_ledger — degrade to the
    # registry-only signal here rather than crashing the whole report.
    stale: list[str] = []
    try:
        snap = status_snapshot(ledger)
    except sqlite3.DatabaseError:
        snap = {}
    run = snap.get("run")
    if run and run.get("status") == "IN_PROGRESS":
        rid = run["id"]
        if rid not in live_run_ids and rid not in dead:
            last = _last_activity(snap)
            if last is not None and (now - last).total_seconds() > stale_after_s:
                stale.append(rid)

    if dead:
        ids = ", ".join(r[:8] for r in dead)
        return Finding(
            "runs",
            "Stuck / stale runs",
            "FAIL",
            f"{len(dead)} run(s) IN_PROGRESS with a dead pid (crashed): {ids}",
            "`sdlc reconcile` to re-check against origin, then `sdlc runs --prune`",
        )
    if stale:
        ids = ", ".join(r[:8] for r in stale)
        return Finding(
            "runs",
            "Stuck / stale runs",
            "WARN",
            f"{len(stale)} run(s) IN_PROGRESS with no activity for >"
            f"{stale_after_s // 3600}h: {ids}",
            "`sdlc status` to inspect, then `sdlc resume` or `sdlc reconcile`",
        )
    return Finding(
        "runs",
        "Stuck / stale runs",
        "CLEAN",
        "no stuck or stale runs detected",
    )


def _last_activity(snap: dict) -> datetime | None:
    """The most recent event/started_at timestamp in a status snapshot, or None."""
    candidates: list[str] = []
    run = snap.get("run") or {}
    if run.get("started_at"):
        candidates.append(str(run["started_at"]))
    for event in snap.get("events") or []:
        if event.get("ts"):
            candidates.append(str(event["ts"]))
    latest: datetime | None = None
    for raw in candidates:
        parsed = _parse_ts(raw)
        if parsed is not None and (latest is None or parsed > latest):
            latest = parsed
    return latest


def _parse_ts(raw: str) -> datetime | None:
    """Parse a ledger timestamp (SQLite ``CURRENT_TIMESTAMP`` or ISO) as UTC-aware."""
    text = raw.strip()
    try:
        # SQLite CURRENT_TIMESTAMP is naive UTC: "YYYY-MM-DD HH:MM:SS".
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


# Sentinel so `check_harness_pin(root, registry_default=None)` can mean "no
# registry default" rather than "read it from the bundled registry".
_UNSET: str = "\x00unset"


def _registry_default_or_claude() -> str:
    """The registry's ``default:``, degrading to ``claude`` if it cannot be read.

    Doctor is a diagnostic: an unreadable registry is already reported by the
    config check, and must not make this one raise.
    """
    try:
        from sdlc.role_routing import default_registry_path, registry_default_harness

        return registry_default_harness(default_registry_path()) or DEFAULT_HARNESS
    except Exception:  # noqa: BLE001
        return DEFAULT_HARNESS


def _harness_defined(name: str) -> bool:
    """True when the registry defines ``name`` (unknown names are a FAIL)."""
    try:
        from sdlc.harness import load_harnesses_config
        from sdlc.role_routing import default_registry_path

        return name in load_harnesses_config(default_registry_path())
    except Exception:  # noqa: BLE001
        # Cannot verify — do not invent a failure the operator cannot act on.
        return True


def check_config(repo_root: Path) -> Finding:
    """Verify packaged JSON schemas and the managed settings.json parse cleanly."""
    bad: list[str] = []

    schemas_dir = Path(__file__).resolve().parent / "schemas"
    for schema in sorted(schemas_dir.glob("*.json")):
        try:
            json.loads(schema.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            bad.append(schema.name)

    settings = repo_root / "settings.json"
    if settings.is_file():
        try:
            json.loads(settings.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            bad.append("settings.json")

    if bad:
        return Finding(
            "config",
            "Config validity",
            "FAIL",
            f"invalid JSON in: {', '.join(bad)}",
            "fix the malformed JSON (validate with `jq . <file>`)",
        )
    return Finding(
        "config",
        "Config validity",
        "CLEAN",
        "settings + packaged schemas parse",
    )


def check_harness_pin(
    repo_root: Path, *, registry_default: str | None = _UNSET
) -> Finding:
    """Report whether this repo pins its agent harness (#551 follow-up).

    A repo with no ``.sdlc-harness.yaml`` does not have "no routing" — it has
    *implicit* routing that follows the installed controller's registry
    ``default:``. That registry ships inside the wheel, so every
    ``install-controller.sh`` resets it. This is the same class of silent drift
    #543 and #551 fixed *inside* a run (freeze the map, replay it), observed one
    level up: nothing in the repo records which agent its work was done by, so a
    reinstall or a differently-configured colleague can move it without a trace.

    * **FAIL** — a file exists but is malformed, or names a harness the registry
      does not define. That is not a missing pin, it is a broken one: the CLI
      preflight exits 2 on it, so *every* run in this repo is blocked until fixed.
    * **WARN** — no pin. The detail names the harness the repo currently follows,
      and says so more pointedly when that is not ``claude`` (a reinstall would
      silently move the repo back to the built-in default).
    * **CLEAN** — pinned; the finding names what it is pinned to.

    ``registry_default`` is injectable for tests; by default it is read from the
    bundled registry, and an unreadable registry degrades to ``claude`` rather
    than failing the check.
    """
    name = "Harness routing pinned"
    from sdlc.role_routing import (
        HARNESS_OVERRIDE_FILENAME,
        RoleRoutingError,
        load_repo_harness_defaults,
    )

    if registry_default is _UNSET:
        registry_default = _registry_default_or_claude()
    effective_default = registry_default or DEFAULT_HARNESS

    path = repo_root / HARNESS_OVERRIDE_FILENAME
    if not path.is_file():
        detail = (
            f"no {HARNESS_OVERRIDE_FILENAME}; this repo follows the installed "
            f"registry default ({effective_default})"
        )
        if effective_default != DEFAULT_HARNESS:
            detail += (
                " — which a reinstall resets to "
                f"{DEFAULT_HARNESS}, silently moving this repo off "
                f"{effective_default} with nothing in the repo recording it"
            )
        else:
            detail += ", which a reinstall or another machine can change"
        return Finding(
            "harness", name, "WARN", detail,
            f"pin it: printf 'harness:\\n  default: {effective_default}\\n' > "
            f"{HARNESS_OVERRIDE_FILENAME}",
        )

    try:
        file_default, roles = load_repo_harness_defaults(override_path=path)
    except RoleRoutingError as exc:
        return Finding(
            "harness", name, "FAIL",
            f"{HARNESS_OVERRIDE_FILENAME} is invalid: {exc}",
            f"fix {HARNESS_OVERRIDE_FILENAME} — every run here exits 2 until it parses",
        )

    named = {h for h in ([file_default] if file_default else []) + list(roles.values())}
    unknown = sorted(h for h in named if not _harness_defined(h))
    if unknown:
        return Finding(
            "harness", name, "FAIL",
            f"{HARNESS_OVERRIDE_FILENAME} names undefined harness(es): "
            f"{', '.join(unknown)}",
            "use a harness the registry defines, or add it to "
            "`sdlc/config/harnesses.yaml`",
        )

    parts = []
    if file_default:
        parts.append(f"default={file_default}")
    parts.extend(f"{role}={harness}" for role, harness in sorted(roles.items()))
    return Finding(
        "harness", name, "CLEAN",
        f"pinned by {HARNESS_OVERRIDE_FILENAME} ({', '.join(parts)})",
    )


def check_deny_baseline(
    repo_root: Path, *, registry_path: Path | None = None
) -> Finding:
    """Report which harnesses lack the deny baseline, and whether this repo
    routes a host-auth role to one (issue #654).

    `dispatch.DENY_BASELINE` — the Story 13.1-001 secret/egress floor — decorates
    only the argv the controller assembles itself. A registry harness renders its
    own command template, so it receives no deny rules at all. That gap was
    invisible: nothing named which harnesses lacked the floor.

    * **WARN** — this repo's effective routing puts a host-auth role (merge,
      review) on an undenied harness, so `sdlc build` / `sdlc fix` refuse to
      start here unless `--allow-undenied` is passed.
    * **CLEAN** — no host-auth role is routed to one. The detail still *lists*
      the undenied harnesses, because routing a non-host-auth role (build,
      coverage, docs) to them is a supported configuration worth knowing about,
      not a problem to fix.
    * **FAIL** — the registry itself does not parse (every routed run fails).
    """
    name = "Harness deny baseline"
    from sdlc.degradation import DENY_BASELINE_CAPABILITY, HOST_AUTH_ROLES
    from sdlc.harness import HarnessError, load_harnesses_config
    from sdlc.role_routing import (
        HARNESS_OVERRIDE_FILENAME,
        RoleRoutingError,
        apply_registry_default,
        default_registry_path,
        load_repo_harness_defaults,
        merge_harness_defaults,
        undenied_host_auth_routes,
    )

    path = registry_path if registry_path is not None else default_registry_path()
    if path is None or not Path(path).exists():
        return Finding(
            "harness", name, "CLEAN",
            "no harness registry wired; only the built-in claude slot dispatches, "
            "and it carries the deny baseline",
        )
    try:
        registry = load_harnesses_config(path)
    except HarnessError as exc:
        return Finding(
            "harness", name, "FAIL",
            f"harness registry is invalid: {exc}",
            "fix the harness registry — every routed run fails until it parses",
        )

    undenied = sorted(
        harness_name
        for harness_name, harness in registry.items()
        if harness.enabled
        and not harness.capabilities.get(DENY_BASELINE_CAPABILITY, False)
    )
    inventory = (
        f"harness(es) without the deny baseline: {', '.join(undenied)}"
        if undenied
        else "every enabled harness declares deny_baseline"
    )

    # What this repo would actually dispatch with: the same precedence a run
    # resolves (repo `.sdlc-harness.yaml` > registry `default:`), minus the
    # `--harness` flag, which is per-invocation and not inspectable from here.
    try:
        file_default, file_roles = load_repo_harness_defaults(
            override_path=repo_root / HARNESS_OVERRIDE_FILENAME
        )
    except RoleRoutingError:
        # A broken pin is `check_harness_pin`'s FAIL to report, not ours.
        file_default, file_roles = None, {}
    raw = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    reg_default = raw.get("default") if isinstance(raw, dict) else None
    effective = apply_registry_default(
        merge_harness_defaults(None, file_default, file_roles),
        str(reg_default) if reg_default else None,
    )
    routed = undenied_host_auth_routes(effective, config_path=path)
    if not routed:
        return Finding("harness", name, "CLEAN", inventory)

    pairs = ", ".join(f"{role}={harness}" for role, harness in routed)
    roles = "/".join(HOST_AUTH_ROLES)
    return Finding(
        "harness", name, "WARN",
        f"{inventory}; this repo routes host-auth role(s) {pairs} to one, so a "
        "merge/review agent would run with no secret/egress floor",
        f"route the host-auth roles ({roles}) to a harness that declares "
        "deny_baseline — `sdlc build` / `sdlc fix` refuse such a route unless "
        "`--allow-undenied` (issue #654)",
    )


def check_usage_agreement(
    db_path: Path,
    *,
    run_limit: int = _AGREEMENT_RUN_LIMIT,
    logs_root: Path | None = None,
) -> Finding:
    """Score the ledger's per-stage usage against the session logs (Story 28.1-001).

    The ledger is the cost record the estimator trains on, so silent drift between
    it and the transcripts that actually ran is a calibration bug, not a cosmetic
    one. This reports the **agreement rate** — the share of *verifiable* stage
    attempts whose recorded usage matches its log's ground truth within tolerance
    — plus every residual disagreement and its reason, so drift shows up on every
    health check rather than only when someone goes looking.

    Read-only, like every other doctor check: divergence is *reported*, and
    ``sdlc usage-reconcile`` is the verb that fixes it. Attempts whose transcript
    was pruned (or which never carried usage) are counted as **unverifiable** and
    excluded from the rate, so a repo with no logs left reports "unknown" instead
    of a vacuous 100%.
    """
    from sdlc.usage_reconcile import (
        LOG_RECOVERED,
        NO_LOG,
        NO_USAGE,
        STILL_DIVERGENT,
        reconcile_usage,
    )

    name = "Ledger-vs-logs usage agreement"
    if not db_path.exists():
        return Finding(
            "usage", name, "CLEAN", "no ledger yet — no stage usage to verify"
        )

    try:
        audit = reconcile_usage(
            Ledger(db_path), run_limit=run_limit, logs_root=logs_root, apply=False
        )
    except sqlite3.DatabaseError as exc:
        # A corrupt/unreadable ledger is already a FAIL from check_ledger; do not
        # double-report it as a usage problem.
        return Finding(
            "usage", name, "WARN",
            f"usage agreement could not be computed: {exc}",
            "fix the ledger first (see the ledger finding above)",
        )

    if not audit.audits:
        return Finding(
            "usage", name, "CLEAN", "no completed stage attempts to verify"
        )

    counts = audit.counts()
    residual_counts = ", ".join(
        f"{reason}={counts[reason]}"
        for reason in (STILL_DIVERGENT, LOG_RECOVERED, NO_LOG, NO_USAGE)
        if counts.get(reason)
    )

    scope = f"over the last {len(audit.run_ids)} run(s)"
    if audit.agreement_rate is None:
        detail = (
            f"unverifiable {scope}: none of the {len(audit.audits)} stage attempt(s) "
            "has a readable session log (transcripts pruned)"
        )
    else:
        detail = (
            f"agreement {audit.matched}/{audit.verifiable} "
            f"({audit.agreement_rate:.0%}) {scope}"
        )
        if audit.unverifiable:
            detail += f"; {audit.unverifiable} unverifiable (no readable session log)"
    if residual_counts:
        detail += f"; residual: {residual_counts}"
        listed = audit.residual[:_AGREEMENT_MAX_LISTED]
        detail += " — " + ", ".join(f"{a.label} ({a.reason})" for a in listed)
        if len(audit.residual) > len(listed):
            detail += f", +{len(audit.residual) - len(listed)} more"

    if counts.get(STILL_DIVERGENT):
        return Finding(
            "usage", name, "WARN", detail,
            "`sdlc usage-reconcile --all` to backfill usage from the session logs",
        )
    return Finding("usage", name, "CLEAN", detail)


def check_model_coverage(
    db_path: Path,
    *,
    run_limit: int = _AGREEMENT_RUN_LIMIT,
    logs_root: Path | None = None,
) -> Finding:
    """Score how much of ``stages.model`` is populated (Story 28.1-002).

    Model attribution is what makes cost-by-model a *fact* in the ledger instead
    of something re-derived by parsing logs, so a NULL there is a measurement
    gap. This reports the share of **dispatched** stage attempts (SKIPPED and
    still-running rows never ran an agent, so they owe no model) carrying one,
    across the same recent-run window as the usage-agreement check.

    Severity follows what the NULL *means*:

    * **FAIL** — a ``DONE`` attempt on the most recent run has no model *and its
      own transcript names one*. The recording had the model in hand and dropped
      it, so that is a live regression (AC3).
    * **WARN** — older or non-DONE NULLs whose transcript still names a model: a
      genuine history gap, and ``sdlc model-backfill`` closes it.
    * **CLEAN** — every dispatched attempt is attributed, or the only NULLs left
      are ones no pass can attribute. Those stay *counted* in the detail; the
      coverage share, not the severity, is what reports them.

    Read-only, like every other doctor check: rows are *reported*, never coerced
    to a placeholder, so the column's true coverage is what is shown.
    """
    from sdlc.model_backfill import (
        RECOVERABLE,
        UNRECOVERABLE,
        VERIFIED_STATUSES,
        backfill_models,
    )

    name = "Per-stage model attribution"
    if not db_path.exists():
        return Finding(
            "model", name, "CLEAN", "no ledger yet — no stage attributions to verify"
        )

    try:
        audit = backfill_models(
            Ledger(db_path), run_limit=run_limit, logs_root=logs_root, apply=False
        )
    except sqlite3.DatabaseError as exc:
        # A corrupt/unreadable ledger is already a FAIL from check_ledger.
        return Finding(
            "model", name, "WARN",
            f"model coverage could not be computed: {exc}",
            "fix the ledger first (see the ledger finding above)",
        )

    if audit.coverage is None:
        return Finding(
            "model", name, "CLEAN",
            "no dispatched stage attempts to attribute",
        )

    scope = f"over the last {len(audit.run_ids)} run(s)"
    detail = (
        f"model recorded on {audit.populated}/{audit.dispatched} dispatched stage "
        f"attempt(s) ({audit.coverage:.0%}) {scope}"
    )
    counts = audit.counts()
    residual_counts = ", ".join(
        f"{reason}={counts[reason]}"
        for reason in (UNRECOVERABLE, RECOVERABLE)
        if counts.get(reason)
    )
    if residual_counts:
        detail += f"; residual: {residual_counts}"
        listed = audit.residual[:_AGREEMENT_MAX_LISTED]
        detail += " — " + ", ".join(f"{a.label} ({a.reason})" for a in listed)
        if len(audit.residual) > len(listed):
            detail += f", +{len(audit.residual) - len(listed)} more"

    remedy = "`sdlc model-backfill --all` to backfill model from the session logs"
    # The most recent run is the "fresh run" the AC guards: a completed stage
    # there with no model means the live recording path regressed, not that
    # history is merely thin.
    #
    # Narrowed to RECOVERABLE rows — the transcript proves a model *was*
    # available and the recording dropped it. An UNRECOVERABLE DONE row cannot
    # be a recording regression: not every DONE row dispatched an agent.
    # `reconcile_run` (which runs on every close-out, not just the standalone
    # verb) synthesizes DONE build/coverage/review/merge rows for a
    # parked-then-landed story, and a plain-text `SDLC_AGENT_CMD` harness names
    # no model at all. FAILing those would assert a regression that never
    # happened and print a remedy `model-backfill` cannot apply — a permanent
    # `sdlc doctor --exit-code` 2. They stay a WARN, counted, never coerced.
    fresh = audit.run_ids[0] if audit.run_ids else None
    regressions = [
        a
        for a in (audit.nulls_in(fresh, VERIFIED_STATUSES) if fresh else [])
        if a.reason == RECOVERABLE
    ]
    if regressions:
        return Finding(
            "model", name, "FAIL",
            detail + (
                f"; regression: {len(regressions)} completed stage(s) on the latest "
                "run recorded no model"
            ),
            remedy,
        )
    # Same narrowing, one severity down: WARN only where the remedy can act.
    # An UNRECOVERABLE row has no attribution to recover anywhere, so warning on
    # it prints a `model-backfill` that updates 0 rows and leaves the check WARN
    # forever — a permanent `sdlc doctor --exit-code` 1 nothing can clear. It
    # stays counted in `detail` above, which is what AC2 ("counted and reported,
    # never coerced") asks for. This matches `check_usage_agreement`, which
    # WARNs on STILL_DIVERGENT alone and leaves its structurally-unverifiable
    # NO_LOG / NO_USAGE rows clean.
    if counts.get(RECOVERABLE):
        return Finding("model", name, "WARN", detail, remedy)
    return Finding("model", name, "CLEAN", detail)


def _default_dep_probe(tool: str) -> bool:
    """True when ``tool`` is on PATH and answers ``--version`` with exit 0.

    A missing binary short-circuits via ``shutil.which`` (no subprocess). A
    present-but-broken binary (non-zero ``--version``) reports False so doctor
    flags it rather than silently trusting it.
    """
    if shutil.which(tool) is None:
        return False
    try:
        proc = subprocess.run(
            [tool, "--version"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0


def check_model_routing(db_path: Path) -> Finding:
    """Report whether model routing was engaged on the most recent run (28.4-001).

    Routing off is not a neutral setting: every stage falls back to the CLI
    default model, so mechanical work (merge, reask) bills at whatever the CLI
    ships that day. That is precisely how the control failed before this story —
    374 stage attempts, zero Sonnet sessions, while the operator believed routing
    was on — so doctor states the routing that actually governed the last run
    rather than leaving it to be inferred.

    Severity follows how unsupervised the off state was:

    * **FAIL** — routing off on an *unattended-looking* run: a batch of more than
      one story, or a ``--budget`` ceiling set. Nobody is watching those, and a
      budget ceiling means cost was explicitly a concern.
    * **WARN** — routing off on a single-story, unbudgeted run (attended).
    * **CLEAN** — routing engaged; the finding names the governing profile.

    Read-only, like every other doctor check.
    """
    name = "Model routing engaged"
    if not db_path.exists():
        return Finding(
            "routing", name, "CLEAN", "no ledger yet — no run to report routing for"
        )
    ledger = Ledger(db_path)
    try:
        rid = ledger.latest_run_id()
        routing = ledger.run_routing(rid) if rid else {}
        config = ledger.run_config(rid) if rid else {}
        run_row = ledger.run_row(rid) if rid else None
    except sqlite3.DatabaseError as exc:
        # A corrupt/unreadable ledger is already a FAIL from check_ledger.
        return Finding(
            "routing", name, "WARN",
            f"model routing could not be read: {exc}",
            "fix the ledger first (see the ledger finding above)",
        )
    if rid is None:
        return Finding("routing", name, "CLEAN", "no runs yet")

    if not is_routing_off(routing):
        return Finding(
            "routing", name, "CLEAN",
            f"last run routed on profile '{routing.get('profile')}'",
        )

    batch = int((run_row or {}).get("total_stories") or 0)
    budget = int(config.get("budget") or 0)
    where = f"last run {rid[:8]}"
    remedy = (
        "engage routing: `sdlc build --model-routing=balanced` (or unset "
        "`model_profile` — it now defaults to balanced)"
    )
    if batch > 1 or budget:
        why = f"batch of {batch} stories" if batch > 1 else f"--budget={budget}"
        return Finding(
            "routing", name, "FAIL",
            f"MODEL ROUTING OFF on {where}, which looks unattended ({why}) — "
            "every stage billed at the CLI default model",
            remedy,
        )
    return Finding(
        "routing", name, "WARN",
        f"MODEL ROUTING OFF on {where} — every stage billed at the CLI default model",
        remedy,
    )


def check_model_pricing(db_path: Path) -> Finding:
    """Warn once per model id the ledger ran that has no list price (34.2-001).

    An unpriced id (a Codex free-form id, a model newer than the price table) is
    costed at the opus default, so its `$` figures may be off; naming it lets the
    operator add a table entry. Read-only, like every other doctor check.
    """
    name = "Model pricing"
    if not db_path.exists():
        return Finding("pricing", name, "CLEAN", "no ledger yet — no models to price")
    try:
        with sqlite3.connect(f"file:{db_path}?mode=ro", uri=True) as conn:
            models = [
                r[0]
                for r in conn.execute(
                    "SELECT DISTINCT model FROM stages "
                    "WHERE model IS NOT NULL AND model != '' ORDER BY model"
                )
            ]
    except sqlite3.DatabaseError:
        # A corrupt/unreadable ledger is already a FAIL from check_ledger.
        return Finding("pricing", name, "CLEAN", "ledger unreadable — pricing not checked")
    unpriced = [m for m in models if price_id(m) is None]
    if not unpriced:
        return Finding(
            "pricing", name, "CLEAN",
            f"every model has a list price (table {PRICE_TABLE_VINTAGE})",
        )
    return Finding(
        "pricing", name, "WARN",
        "; ".join(
            f"{m} has no list price; $ figures use the opus default" for m in unpriced
        ),
        "add the id to cost_estimate.MODEL_USD_PER_MILLION_TOKENS",
    )


def check_telegram(resolver: Callable[[], Any] | None = None) -> Finding:
    """WARN when no source yields Telegram credentials, so dropped pings are visible.

    Uses the notifier's own resolution order (env, ``.env`` file, 1Password),
    so doctor agrees with what the hook and controller will actually do.
    """
    from sdlc import notify

    creds = (resolver or notify.resolve_creds)()
    if getattr(creds, "configured", False):
        return Finding(
            "telegram", "Telegram", "CLEAN",
            f"token from {creds.token_source}, chat id from {creds.chat_source}",
        )
    return Finding(
        "telegram", "Telegram", "WARN",
        "telegram: unconfigured — skill and controller pings are silently dropped",
        notify.UNCONFIGURED_FIX,
    )


def check_model_probe(
    *,
    runner=None,
    state_dir: Path | None = None,
    now: datetime | None = None,
) -> Finding:
    """List each tier's model id and whether the live probe succeeded (Story 34.1-002).

    Shares the 24h per-host probe cache with the build preflight, so a doctor run
    right after a build costs no extra call. WARN when a current id is unusable
    (the controller falls back to the previous generation).
    """
    from sdlc.model_probe import ENTITLEMENT, OK, gather_statuses
    from sdlc.model_routing import TIER_MODEL_IDS

    statuses, cached = gather_statuses(runner=runner, state_dir=state_dir, now=now)
    label = {OK: "ok", ENTITLEMENT: "unavailable"}
    parts = [
        f"{tier}={mid} ({label.get(statuses.get(mid, ''), 'unknown')})"
        for tier, mid in TIER_MODEL_IDS.items()
    ]
    detail = ", ".join(parts) + (" [cached]" if cached else "")
    bad = [m for m in TIER_MODEL_IDS.values() if statuses.get(m) == ENTITLEMENT]
    if bad:
        return Finding(
            "model-probe", "Model entitlement", "WARN", detail,
            "runs fall back to the previous-generation id; check your plan or the CLI version",
        )
    return Finding("model-probe", "Model entitlement", "CLEAN", detail)


def check_stashes(repo_root: Path) -> Finding:
    """Surface stash entries as recoverable-but-invisible work (issue #590).

    A crashed run used to leave the user's uncommitted changes in a stash nothing
    announced: ``git status`` reported a clean tree, the traceback never mentioned
    the stash, and one ``git stash clear`` would have destroyed the work for good.
    Doctor is the natural place to make that leftover visible again.

    Every entry is reported, not only controller-shaped ones: the stashes this
    hazard produced were bare ``WIP on <branch>`` entries with nothing tying them
    to a run, so a name filter would miss exactly the cases that matter. A stash
    the user made deliberately is still worth one WARN line naming the exact
    recovery command — doctor never drops anything itself.
    """
    entries = list_stashes(repo_root)
    if not entries:
        return Finding(
            "stash", "Stashed work", "CLEAN", f"no stash entries in {repo_root}"
        )
    listed = entries[:_STASH_MAX_LISTED]
    shown = "; ".join(f"{ref} {subject}" for ref, subject in listed)
    more = len(entries) - len(listed)
    if more > 0:
        shown += f"; +{more} more"
    return Finding(
        "stash",
        "Stashed work",
        "WARN",
        f"{len(entries)} stash entr{'y' if len(entries) == 1 else 'ies'} in "
        f"{repo_root} — uncommitted work invisible to `git status`: {shown}",
        f"inspect with `git stash list`, recover with "
        f"`git stash apply {entries[0][0]}`; drop only once you have the work back",
    )


def check_dependencies(probe: Callable[[str], bool]) -> list[Finding]:
    """One finding per external dependency: CLEAN when present, WARN when absent."""
    findings: list[Finding] = []
    for tool, label, remedy in DEPENDENCIES:
        if probe(tool):
            findings.append(Finding("dependency", label, "CLEAN", f"{tool} available"))
        else:
            findings.append(
                Finding(
                    "dependency",
                    label,
                    "WARN",
                    f"{tool} not found (a feature that uses it will be unavailable)",
                    remedy,
                )
            )
    return findings


def check_glab_dependency(
    repo_root: Path, probe: Callable[[str], bool], *, host: str | None = _UNSET
) -> Finding:
    """Host-aware presence check for the GitLab CLI (issue #599).

    `gh` and `glab` are alternatives, not both-required: `DEPENDENCIES` above
    only probes `gh`, so a machine with no `glab` reported a fully CLEAN doctor
    run seconds before every GitLab code-host operation failed (#599). But
    flagging a missing `glab` on a GitHub-only repo would just be noise, so this
    resolves the repo's host the same way `issues init` does (`issue_host.
    detect_host`, injectable here as ``host`` for tests) and only warns when it
    matters:

    * host is GitHub — `glab` is not applicable; CLEAN, no remedy.
    * host is GitLab, or undetectable (e.g. a self-hosted origin `detect_host`
      cannot classify) — WARN when missing, matching the WARN-for-missing-
      optional-tool severity `DEPENDENCIES` uses for `gh`. The ambiguous case is
      not skipped: reporting the gap beats guessing it away.
    """
    from sdlc.issue_host import GITHUB, GITLAB, detect_host

    if host is _UNSET:
        host = detect_host(repo_root)

    label = "GitLab CLI (glab)"
    if host == GITHUB:
        return Finding(
            "dependency", label, "CLEAN",
            "not applicable — repo remote targets GitHub",
        )
    if probe("glab"):
        return Finding("dependency", label, "CLEAN", "glab available")
    if host == GITLAB:
        detail = "glab not found (repo remote targets GitLab — GitLab operations will fail)"
    else:
        detail = (
            "glab not found (repo host undetected — install glab if this repo "
            "targets GitLab)"
        )
    return Finding(
        "dependency", label, "WARN", detail,
        "install glab — https://gitlab.com/gitlab-org/cli (`brew install glab`)",
    )


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------


def _detect_repo_root() -> Path:
    """The config repo root: the git toplevel of cwd, else the package's ancestor."""
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return Path(proc.stdout.strip())
    except (OSError, subprocess.SubprocessError):
        pass
    # doctor.py -> sdlc -> src -> controller -> <config repo root>
    return Path(__file__).resolve().parents[3]


def run_doctor(
    *,
    repo_root: Path | None = None,
    claude_dir: Path | None = None,
    db_path: Path | None = None,
    queue_path: Path | None = None,
    queue_service_plist: Path | None = None,
    dashboard_plist: Path | None = None,
    worker_plist: Path | None = None,
    worker_unit: Path | None = None,
    dashboard_unit: Path | None = None,
    registry: Registry | None = None,
    dep_probe: Callable[[str], bool] | None = None,
    now: datetime | None = None,
    stale_after_s: int = _STALE_AFTER_S,
    telegram_resolver: Callable[[], object] | None = None,
) -> DoctorReport:
    """Run every health-check and return the aggregated :class:`DoctorReport`.

    Read-only: doctor never mutates the ledger, queue, or the install — a
    behind-on-migrations DB is *reported* (Epic-12 12.2-003 fixes it), not
    migrated here. All inputs are injectable so the checks are testable
    against seeded-broken fixtures.
    """
    repo_root = repo_root or _detect_repo_root()
    claude_dir = claude_dir or (Path.home() / ".claude")
    db_path = db_path or default_db_path()
    queue_path = queue_path or default_queue_path()
    queue_service_plist = queue_service_plist or default_queue_service_plist()
    dashboard_plist = dashboard_plist or default_dashboard_plist()
    worker_plist = worker_plist or default_worker_plist()
    worker_unit = worker_unit or default_worker_unit()
    dashboard_unit = dashboard_unit or default_dashboard_unit()
    registry = registry or Registry()
    dep_probe = dep_probe or _default_dep_probe

    findings: list[Finding] = [
        check_install(claude_dir),
        check_controller_version(repo_root),
        check_ledger(db_path),
        check_ledger_ignored(repo_root, db_path),
        check_queue(queue_path),
        check_queue_service(queue_service_plist, queue_path=queue_path),
        check_runs(Ledger(db_path), registry, now=now, stale_after_s=stale_after_s),
        check_run_versions(registry),
        check_config(repo_root),
        check_harness_pin(repo_root),
        check_deny_baseline(repo_root),
        check_usage_agreement(db_path),
        check_model_coverage(db_path),
        check_model_routing(db_path),
        check_model_pricing(db_path),
        check_stashes(repo_root),
        check_model_probe(),
        check_telegram(telegram_resolver),
    ]
    findings.extend(check_dependencies(dep_probe))
    findings.append(check_glab_dependency(repo_root, dep_probe))
    queue_identity = check_queue_whois(queue_service_plist)
    if queue_identity is not None:
        findings.append(queue_identity)
    fleet = check_fleet_queue_configured(agent_path=worker_plist, unit_path=worker_unit)
    if fleet is not None:
        findings.append(fleet)
    worker = check_fleet_worker_installed(
        agent_path=worker_plist, unit_path=worker_unit, queue_path=queue_path
    )
    if worker is not None:
        findings.append(worker)
    registry_split = check_registry_path(
        agent_path=worker_plist, unit_path=worker_unit, shell_path=registry.path
    )
    if registry_split is not None:
        findings.append(registry_split)
    credentials = check_forge_credentials(agent_path=worker_plist, unit_path=worker_unit)
    if credentials is not None:
        findings.append(credentials)
    dashboard = check_worker_dashboard(agent_path=worker_plist, unit_path=worker_unit)
    if dashboard is not None:
        findings.append(dashboard)
    drift = check_fleet_agent_drift(
        repo_root,
        agents={
            WORKER_LABEL: worker_plist,
            DASHBOARD_LABEL: dashboard_plist,
            QUEUE_SERVICE_LABEL: queue_service_plist,
        },
        units={WORKER_UNIT: worker_unit, DASHBOARD_UNIT: dashboard_unit},
    )
    if drift is not None:
        findings.append(drift)
    if worker_plist.exists():
        findings.append(check_worker_self_check())
    elif worker_unit.exists():
        findings.append(check_worker_self_check(service="systemd"))
    keychain = check_worker_keychain(agent_path=worker_plist)
    if keychain is not None:
        findings.append(keychain)
    userns = check_sandbox_userns()
    if userns is not None:
        findings.append(userns)
    return DoctorReport(findings=findings)
