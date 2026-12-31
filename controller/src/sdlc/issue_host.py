# ABOUTME: Code-host adapter — one stable interface, a GitHub (`gh`) and a GitLab (`glab`) backend.
# ABOUTME: Story 22.2-001 — the same `sdlc issues …` ops route to either host; differences hidden.

from __future__ import annotations

import atexit
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
from abc import ABC, abstractmethod
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol
from urllib.parse import urlparse, urlsplit, urlunsplit

import yaml

__all__ = [
    "GITHUB",
    "GITLAB",
    "SUPPORTED_HOSTS",
    "CR_SUCCESS",
    "CR_FAILED",
    "CR_PENDING",
    "CR_NONE",
    "CR_UNKNOWN",
    "IssueHostError",
    "RunResult",
    "Issue",
    "ChangeRequest",
    "ChangeRequestTerms",
    "GITHUB_CR_TERMS",
    "GITLAB_CR_TERMS",
    "IssueHostAdapter",
    "GitHubAdapter",
    "GitLabAdapter",
    "ChangeRequestApproval",
    "get_adapter",
    "repo_runner",
    "host_from_remote",
    "detect_host",
    "resolve_host",
    "FORGE_OVERRIDE_FILENAME",
    "ForgeDeclaration",
    "ForgeResolution",
    "load_repo_forge_declaration",
    "load_repo_platforms",
    "SUPPORTED_PLATFORMS",
    "resolve_forge",
    "declared_instance_for",
    "format_forge_preflight_line",
    "gitlab_instance_env",
    "github_instance_env",
]

# The two code hosts this epic targets. GitHub is FX's personal forge (where the
# framework was built); GitLab is the company corporate standard. Values are the
# inventory's `host` column literals (Story 22.1-001).
GITHUB = "github"
GITLAB = "gitlab"
SUPPORTED_HOSTS = (GITHUB, GITLAB)

# A network call to either CLI can hang; cap each so a wedged request can never
# stall a batched mirror/sync pass.
_CLI_TIMEOUT = 30.0

# Parse the issue *ref* out of a created-issue URL — GitHub `.../issues/123`,
# GitLab `.../-/issues/5` or `.../-/work_items/5`. The ref is the GitHub issue
# *number* or the GitLab per-project *iid*, normalised to a string behind
# `issue_ref` (Story 22.1-001).
#
# `work_items` is GitLab's newer issue URL form (confirmed on 19.2.1): `glab issue
# create` creates the issue and then prints a work-item URL, so matching only
# `/issues/` left a real issue on the board with no inventory mapping and failed every
# story of a backfill.
_ISSUE_REF_RE = re.compile(r"/(?:issues|work_items)/(\d+)")

# Parse the change-request *ref* out of a created-CR URL — GitHub PR
# `.../pull/123`, GitLab MR `.../-/merge_requests/5`. The ref is the PR *number*
# or the MR *iid*, normalised to a string behind `cr_ref` (Story 23.1-001), the
# exact PR↔MR / number↔iid hiding the build loop routes through.
_CR_REF_RE = re.compile(r"/(?:pull|merge_requests)/(\d+)")

# Normalised CI/pipeline status for a change request — the host-neutral signal
# the merge gate (Story 23.2-002) polls. GitHub's status-check rollup and
# GitLab's MR pipeline status both map onto these five values:
#   success — every check/the pipeline is green (the gate may merge)
#   failed  — at least one check failed or the pipeline failed/was canceled
#   pending — checks/the pipeline are still in flight (keep polling)
#   none    — no CI signal to gate on (no checks, no pipeline, or only skipped)
#   unknown — the host reported a status this adapter does not recognise
CR_SUCCESS = "success"
CR_FAILED = "failed"
CR_PENDING = "pending"
CR_NONE = "none"
CR_UNKNOWN = "unknown"


class IssueHostError(Exception):
    """An unsupported/unauthenticated host, or a failed host CLI call."""


@dataclass(frozen=True)
class RunResult:
    """The outcome of one host-CLI invocation."""

    returncode: int
    stdout: str
    stderr: str


class Runner(Protocol):
    """Runs one CLI argv and returns its :class:`RunResult`.

    Injected into adapters so tests can stub `gh`/`glab` without a live CLI,
    mirroring the dispatch-seam philosophy of Epic-20 (swap the CLI behind a
    stable interface). ``env`` (Story 30.1-001) is an optional mapping merged
    onto the invocation's environment; :func:`_default_runner` and
    :func:`repo_runner` both honour it. :class:`IssueHostAdapter` only ever
    passes it when an adapter carries a declared instance URL, so a runner
    that ignores the keyword (a pre-existing test double) is never called with
    it.
    """

    def __call__(
        self, argv: Sequence[str], *, env: Mapping[str, str] | None = None
    ) -> RunResult: ...


@dataclass(frozen=True)
class IssueComment:
    """A comment on a host issue.

    ``association`` is the GitHub ``authorAssociation`` (``OWNER``/``MEMBER``/
    ``COLLABORATOR``/…); the GitLab adapter maps a project member with Developer
    access or above to ``MEMBER`` and everyone else to ``NONE``, so callers can
    judge trust uniformly across hosts.
    """

    author: str
    association: str
    body: str


@dataclass(frozen=True)
class Issue:
    """A host issue, normalised across GitHub and GitLab.

    ``ref`` is the GitHub issue *number* or the GitLab *iid* as a string — the
    value the inventory stores in `issue_ref` alongside `host`. `state` is
    normalised to ``open``/``closed`` (GitHub `OPEN`/`CLOSED`, GitLab
    `opened`/`closed`); `assignees` to a tuple of login/username strings.
    ``body`` and ``labels`` are populated by :meth:`IssueHostAdapter.issue_view`
    (the reconcile path reads them to push the managed block without clobbering
    human content and to pull human labels); other verbs leave them empty.
    """

    host: str
    ref: str
    url: str | None = None
    title: str | None = None
    state: str | None = None
    assignees: tuple[str, ...] = ()
    body: str | None = None
    labels: tuple[str, ...] = ()
    comments: tuple[IssueComment, ...] = ()


@dataclass(frozen=True)
class ChangeRequest:
    """A host change request (GitHub *Pull Request* / GitLab *Merge Request*).

    ``ref`` is the GitHub PR *number* or the GitLab MR *iid* as a string — the
    `cr_ref` the build loop records and every later CR verb routes through, so a
    caller never branches on PR↔MR or number↔iid. ``state`` is normalised
    (``open``/``closed``/``merged``); ``source_branch``/``target_branch`` are the
    story branch and the branch it targets. ``status`` holds the normalised
    CI/pipeline signal (:data:`CR_SUCCESS` etc.) when populated by
    :meth:`IssueHostAdapter.cr_status`; the other verbs leave it ``None``.
    """

    host: str
    ref: str
    url: str | None = None
    title: str | None = None
    state: str | None = None
    source_branch: str | None = None
    target_branch: str | None = None
    status: str | None = None
    # The sha the change request landed at; set by :meth:`IssueHostAdapter.cr_merge`
    # when the host reports it (Story 35.5-003), None otherwise.
    merge_sha: str | None = None


@dataclass(frozen=True)
class ChangeRequestMergeability:
    """Whether the host would merge a change request as it stands (Story 35.5-003).

    ``clean`` is true only when the host itself reports the change request
    mergeable with nothing left to resolve — not behind its base, no conflicts, no
    unmet protection rule. ``detail`` is the host's own word for the state
    (GitHub ``mergeStateStatus`` / GitLab ``detailed_merge_status``) so a refusal
    to merge deterministically can say why; ``labels`` are the CR's label names
    verbatim, for the high-risk check.
    """

    clean: bool
    detail: str = ""
    labels: tuple[str, ...] = ()


@dataclass(frozen=True)
class ChangeRequestChecks:
    """A change request's labels + named per-check statuses (Story 25.1-001).

    The deterministic feed for gate-only-block recognition: ``labels`` are the
    CR's label names verbatim; ``checks`` pairs each named check/job (a GitHub
    ``statusCheckRollup`` entry / a GitLab head-pipeline job) with its
    normalised :data:`CR_SUCCESS`/:data:`CR_FAILED`/:data:`CR_PENDING`/… status,
    so the merge stage can see *which* check is red rather than only the
    aggregate :meth:`IssueHostAdapter.cr_status` rollup.
    """

    labels: tuple[str, ...] = ()
    checks: tuple[tuple[str, str], ...] = ()  # (check/job name, CR_* status)


@dataclass(frozen=True)
class ChangeRequestApproval:
    """A change request's approval-relevant state (Story 32.2-002).

    The read the approval-aware queue polls a parked job's CR with: is it still
    open, which labels does it carry, and has a human approved it. ``state`` is
    normalised (``open``/``closed``/``merged``); ``labels`` are the CR's label
    names verbatim; ``approved`` is true when the host reports an approving
    review (GitHub) or an approver (GitLab) — the *label* half of the approval
    rule is policy and lives in :mod:`sdlc.approval`, not in the adapter.
    """

    state: str | None = None
    labels: tuple[str, ...] = ()
    approved: bool = False


@dataclass(frozen=True)
class ChangeRequestTerms:
    """Host-correct phrasing for the change request a build agent opens (Story 23.2-001).

    The build loop's PR-creation prompts route through these so the GitHub path
    tells the agent to open a *Pull Request* and the GitLab path a *Merge
    Request* — same per-story branch/PR lifecycle, only the noun/CLI differs.
    ``abbr`` is the short token the prompt interpolates (``PR``/``MR``);
    ``ref_noun`` names the identifier the agent reports in its result block
    (``PR number``/``MR iid``); ``cli_hint`` is an *additive* parenthetical naming
    the create command for the non-default host, and is the empty string for
    GitHub so its prompt stays byte-identical to today (Story 23.2-001 AC2).
    ``merge_cli_hint`` (Story 23.2-003) is the same additive parenthetical for the
    *merge* command (``glab mr merge``), again empty for GitHub so the merge
    prompt's GitHub path stays byte-identical.
    """

    host: str
    abbr: str
    ref_noun: str
    cli_hint: str
    merge_cli_hint: str


# The GitHub default — chosen so an unmapped story (the common case for the
# framework's own repo) renders the change-request prompts exactly as before this
# story. ``cli_hint``/``merge_cli_hint`` are empty: GitHub's prompts name no CLI,
# keeping them identical.
GITHUB_CR_TERMS = ChangeRequestTerms(
    host=GITHUB, abbr="PR", ref_noun="PR number", cli_hint="", merge_cli_hint=""
)
# GitLab opens a Merge Request via `glab mr create` and merges it via
# `glab mr merge`; the hints disambiguate the CLI for the agent on a GitLab
# target (where it must not reach for `gh`).
GITLAB_CR_TERMS = ChangeRequestTerms(
    host=GITLAB,
    abbr="MR",
    ref_noun="MR iid",
    cli_hint=" (`glab mr create`)",
    merge_cli_hint=" (`glab mr merge`)",
)


def _default_runner(
    argv: Sequence[str],
    timeout: float = _CLI_TIMEOUT,
    cwd: "str | Path | None" = None,
    env: Mapping[str, str] | None = None,
) -> RunResult:
    """Run ``argv`` via subprocess; raise :class:`IssueHostError` if the CLI is absent.

    ``cwd`` matters because both host CLIs resolve *which repository* they are
    talking to from the working directory. Callers that already run inside the
    target repo (the build and fix pipelines) leave it None; a caller driving
    several repos from one process (`sdlc queue run`) passes the repo root via
    :func:`repo_runner`.

    ``env`` (Story 30.1-001) merges onto the *current* environment for this one
    invocation only — never mutates ``os.environ`` or the user's global CLI
    config — so a GitLab adapter carrying a declared instance URL can point
    `glab` at it (``GITLAB_HOST``) per call, and every other invocation on the
    process (a different repo, a different host) is unaffected.
    """
    try:
        out = subprocess.run(
            list(argv),
            capture_output=True,
            text=True,
            timeout=timeout,
            cwd=str(cwd) if cwd is not None else None,
            env={**os.environ, **env} if env is not None else None,
        )
    except FileNotFoundError as exc:
        raise IssueHostError(f"{argv[0]} not found on PATH — install the host CLI") from exc
    except (OSError, subprocess.SubprocessError) as exc:
        raise IssueHostError(f"{argv[0]} invocation failed: {exc}") from exc
    return RunResult(returncode=out.returncode, stdout=out.stdout, stderr=out.stderr)


def repo_runner(root: "str | Path") -> Runner:
    """A :data:`Runner` that invokes the host CLI inside ``root`` (Story 32.2-002).

    `gh`/`glab` infer the repository from the working directory, so a process
    that polls change requests across several repos — the queue scheduler —
    cannot use the default runner, which inherits its own cwd. Everything else
    (missing-CLI handling, timeouts, the :class:`RunResult` shape, the optional
    per-invocation ``env`` — Story 30.1-001) is the default runner's.
    """

    def _run(
        argv: Sequence[str],
        timeout: float = _CLI_TIMEOUT,
        env: Mapping[str, str] | None = None,
    ) -> RunResult:
        return _default_runner(argv, timeout, cwd=root, env=env)

    return _run


# --- host auto-detection -----------------------------------------------------


def _remote_url(root: str | Path) -> str | None:
    """``git remote get-url origin`` for ``root``, or None when unavailable."""
    try:
        out = subprocess.run(
            ["git", "-C", str(root), "remote", "get-url", "origin"],
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if out.returncode != 0:
        return None
    return out.stdout.strip()


def strip_remote_credentials(remote: str) -> str:
    """``remote`` without any credential embedded in its URL userinfo (35.3-001).

    For http(s) the whole userinfo goes — a token can sit in either the user or
    the password slot (``https://oauth2:glpat-…@`` / ``https://ghp_…@``). Other
    scheme URLs (``ssh://``) keep the login user, which a clone needs and which is
    no secret, and lose only a password. scp-like remotes and local paths carry
    no URL userinfo and are returned unchanged.
    """
    parts = urlsplit(remote)
    if "@" not in parts.netloc:
        return remote
    userinfo, _, hostport = parts.netloc.rpartition("@")
    user = userinfo.partition(":")[0]
    keep = f"{user}@" if user and parts.scheme not in ("http", "https") else ""
    return urlunsplit(parts._replace(netloc=keep + hostport))


# scp-like remote: git@host:owner/sub/repo.git
_SCP_REMOTE = re.compile(r"^[\w.-]+@([\w.-]+):")
# url remote: ssh|https|http://[user[:pw]@]host[:port]/owner/…
_URL_REMOTE = re.compile(r"^(?:ssh|https?)://(?:[^@/]+@)?([\w.-]+)")


def host_from_remote(remote: str | None) -> str | None:
    """Map a git remote URL to ``github``/``gitlab`` by hostname, or None.

    Matches the hostname substring so self-hosted GitLab (e.g.
    ``gitlab.corp.internal``) still resolves; anything else returns None and the
    caller must pass an explicit override.
    """
    if not remote:
        return None
    remote = remote.strip()
    host = None
    for pattern in (_SCP_REMOTE, _URL_REMOTE):
        m = pattern.match(remote)
        if m:
            host = m.group(1).lower()
            break
    if host is None:
        return None
    if "github" in host:
        return GITHUB
    if "gitlab" in host:
        return GITLAB
    return None


def detect_host(root: str | Path) -> str | None:
    """Auto-detect the code host from ``root``'s ``origin`` remote, or None."""
    return host_from_remote(_remote_url(root))


# --- `.sdlc-forge.yaml` declaration (Story 30.1-001) -------------------------

# The additive per-repo file a consumer repo may ship at its root to declare
# its forge kind/instance ahead of hostname auto-detection — so a repo whose
# origin points at a local/self-hosted instance (`http://127.0.0.1:8080/...`)
# never depends on the remote's hostname carrying a `gitlab`/`github` tell.
# Mirrors the existing `.sdlc-*` convention (`.sdlc-harness.yaml`,
# `.sdlc-model-routing.yaml`, `.sdlc-risk-config.yaml`).
FORGE_OVERRIDE_FILENAME = ".sdlc-forge.yaml"


@dataclass(frozen=True)
class ForgeDeclaration:
    """A repo's `.sdlc-forge.yaml` contents: which forge, and (optionally) which instance.

    ``forge`` is one of :data:`SUPPORTED_HOSTS`; ``instance_url`` is the
    self-hosted/local instance's base URL (the file's ``<forge>_url`` key, e.g.
    ``gitlab_url``), or None when the file names only the kind.
    """

    forge: str
    instance_url: str | None = None


def _load_forge_file(
    *, override_path: Path | None, override_text: str | None
) -> dict | None:
    """The parsed ``.sdlc-forge.yaml`` mapping, or None when absent or blank.

    Shared by :func:`load_repo_forge_declaration` and :func:`load_repo_platforms`
    so both keys of the one file fail the same way on a malformed file.
    """
    text = override_text
    if text is None and override_path is not None and override_path.is_file():
        # A non-UTF-8 file (a UTF-16 save from a Windows editor) or an
        # unreadable one must fail the same way every other malformed
        # declaration does: callers catch :class:`IssueHostError` only, so a raw
        # `UnicodeDecodeError`/`OSError` here would escape every fail-fast guard
        # as a traceback and break the "one actionable line" contract (AC3).
        try:
            text = override_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise IssueHostError(
                f"{FORGE_OVERRIDE_FILENAME} could not be read as UTF-8 text: {exc}"
            ) from exc
    if text is None:
        return None

    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise IssueHostError(
            f"{FORGE_OVERRIDE_FILENAME} is not valid YAML: {exc}"
        ) from exc
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise IssueHostError(f"{FORGE_OVERRIDE_FILENAME} must be a mapping")
    return raw


def load_repo_forge_declaration(
    *,
    override_path: Path | None = None,
    override_text: str | None = None,
) -> ForgeDeclaration | None:
    """Load a repo's ``.sdlc-forge.yaml`` (Story 30.1-001), or None when absent.

    A missing file / blank text returns None — today's behaviour, so the common
    (undeclared) repo costs one ``stat``. ``override_text`` is the inline form
    tests use; otherwise the YAML at ``override_path`` is read when it exists.

    The file is flat: a top-level ``forge:`` key (must be one of
    :data:`SUPPORTED_HOSTS`) and an optional ``<forge>_url:`` key naming the
    instance (e.g. ``gitlab_url: http://127.0.0.1:8080``). A present-but-malformed
    file (bad YAML, not a mapping, a missing/unsupported ``forge:``, or a
    malformed URL) raises :class:`IssueHostError` so a typo fails fast at
    preflight rather than silently guessing wrong.
    """
    raw = _load_forge_file(override_path=override_path, override_text=override_text)
    if raw is None:
        return None

    forge = raw.get("forge")
    if not isinstance(forge, str) or not forge.strip():
        raise IssueHostError(
            f"{FORGE_OVERRIDE_FILENAME} must declare a non-empty 'forge' key"
        )
    forge = forge.strip().lower()
    if forge not in SUPPORTED_HOSTS:
        raise IssueHostError(
            f"{FORGE_OVERRIDE_FILENAME} names unsupported forge {forge!r}; "
            f"supported forges: {', '.join(SUPPORTED_HOSTS)}"
        )

    url_key = f"{forge}_url"
    instance_url_raw = raw.get(url_key)
    instance_url: str | None = None
    if instance_url_raw is not None:
        if not isinstance(instance_url_raw, str) or not instance_url_raw.strip():
            raise IssueHostError(
                f"{FORGE_OVERRIDE_FILENAME} {url_key!r} must be a non-empty URL"
            )
        instance_url = instance_url_raw.strip()
        parsed = urlparse(instance_url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise IssueHostError(
                f"{FORGE_OVERRIDE_FILENAME} {url_key!r} is not a valid URL: "
                f"{instance_url!r}"
            )

    return ForgeDeclaration(forge=forge, instance_url=instance_url)


# Story 35.2-015: the values a worker advertises as its platform
# (``platform.system().lower()``) on the machines the fleet runs on.
SUPPORTED_PLATFORMS = ("darwin", "linux")


def load_repo_platforms(
    *,
    override_path: Path | None = None,
    override_text: str | None = None,
) -> list[str] | None:
    """The platforms a repo's suite passes on — ``.sdlc-forge.yaml``'s ``platforms`` key.

    ``platforms: [linux]`` (or a bare ``platforms: linux``) keeps the repo's fleet
    jobs off a worker on any other platform (Story 35.2-015). None when the file
    or the key is absent: such a repo runs anywhere, as before. Values are
    lower-cased and de-duplicated in order; an empty list or a name outside
    :data:`SUPPORTED_PLATFORMS` raises :class:`IssueHostError`, so a typo fails
    the enqueue rather than strand the job on a platform no worker reports.
    """
    raw = _load_forge_file(override_path=override_path, override_text=override_text)
    if raw is None or raw.get("platforms") is None:
        return None
    value = raw["platforms"]
    items = [value] if isinstance(value, str) else value
    if not isinstance(items, list) or not items or not all(
        isinstance(item, str) and item.strip() for item in items
    ):
        raise IssueHostError(
            f"{FORGE_OVERRIDE_FILENAME} 'platforms' must list one or more of: "
            f"{', '.join(SUPPORTED_PLATFORMS)}"
        )
    platforms = list(dict.fromkeys(item.strip().lower() for item in items))
    unknown = [name for name in platforms if name not in SUPPORTED_PLATFORMS]
    if unknown:
        raise IssueHostError(
            f"{FORGE_OVERRIDE_FILENAME} 'platforms' names unsupported "
            f"{', '.join(repr(name) for name in unknown)}; supported platforms: "
            f"{', '.join(SUPPORTED_PLATFORMS)}"
        )
    return platforms


def declared_instance_for(
    declaration: ForgeDeclaration | None, host: str
) -> str | None:
    """The declared instance URL that applies to ``host``, or None (Story 30.1-001).

    Shared by :func:`resolve_forge` and ``fix_issue._resolve_fix_forge`` so both
    apply one rule: a declaration only contributes its instance to the forge it
    actually names. ``host`` is compared case-insensitively, since overrides
    arrive verbatim from a CLI flag or the ledger's inventory cache.
    """
    if declaration is None or not declaration.instance_url:
        return None
    return declaration.instance_url if declaration.forge == host.strip().lower() else None


@dataclass(frozen=True)
class ForgeResolution:
    """The outcome of resolving a run's forge (Story 30.1-001).

    ``source`` names which precedence tier decided the *host* — ``"override"``
    (an explicit CLI/env host), ``"declaration"`` (the repo's
    `.sdlc-forge.yaml`), or ``"auto-detect"`` (today's hostname heuristic) — so
    the preflight line (:func:`format_forge_preflight_line`) can say *why* a
    host was picked, not just what it resolved to.

    ``instance_url`` is a separate axis and always comes from the declaration:
    no override or auto-detection names a specific self-hosted instance, so a
    winning override sets ``host`` while the declaration still supplies the
    instance whenever the two agree on the forge.
    """

    host: str
    instance_url: str | None
    source: str


def resolve_forge(root: str | Path, override: str | None = None) -> ForgeResolution:
    """Resolve the run's forge: CLI/env ``override`` > repo declaration > auto-detect.

    Mirrors :func:`sdlc.role_routing.merge_harness_defaults`'s precedence for
    harness routing (Story 20.7-005): an explicit override always wins; absent
    one, a checked-in ``.sdlc-forge.yaml`` (Story 30.1-001) wins over guessing
    from the ``origin`` remote's hostname. Fails fast with a one-line actionable
    :class:`IssueHostError` when no host can be determined, when an override or
    declared forge is unsupported, or when the declaration file itself is
    malformed — never mid-pipeline. The override is validated *before* the file
    is read, so an unsupported ``--host`` reports itself rather than a
    (possibly also broken) declaration.

    Host and instance are separate axes. An override names the forge *kind*
    only — neither a `--host` flag nor the story inventory's recorded host
    names a specific self-hosted instance — so a declaration for that same
    forge still supplies ``instance_url``. Without that merge, every mapped
    story's CR open (``build._story_cr_host_override`` returns the inventory's
    host on any repo that ran ``sdlc issues init``) would silently target
    gitlab.com instead of the repo's declared local instance. A declaration for
    a *different* forge contributes nothing, so an explicit `--host github`
    never inherits a GitLab instance.
    """
    host: str | None = None
    if override:
        host = override.strip().lower()
        if host not in SUPPORTED_HOSTS:
            raise IssueHostError(
                f"unsupported host {host!r}; supported hosts: {', '.join(SUPPORTED_HOSTS)}"
            )

    declaration = load_repo_forge_declaration(
        override_path=Path(root) / FORGE_OVERRIDE_FILENAME
    )
    if host is not None:
        return ForgeResolution(
            host=host,
            instance_url=declared_instance_for(declaration, host),
            source="override",
        )
    if declaration is not None:
        return ForgeResolution(
            host=declaration.forge, instance_url=declaration.instance_url,
            source="declaration",
        )

    host = detect_host(root) or ""
    if not host:
        raise IssueHostError(
            "could not determine code host from git remote; "
            f"pass an explicit host (github|gitlab) or add {FORGE_OVERRIDE_FILENAME}"
        )
    if host not in SUPPORTED_HOSTS:
        raise IssueHostError(
            f"unsupported host {host!r}; supported hosts: {', '.join(SUPPORTED_HOSTS)}"
        )
    return ForgeResolution(host=host, instance_url=None, source="auto-detect")


def format_forge_preflight_line(resolution: ForgeResolution) -> str:
    """The `harness routing:` precedent's forge analogue — one preflight log line."""
    instance = f" instance={resolution.instance_url}" if resolution.instance_url else ""
    return f"forge routing: {resolution.host}{instance} ({resolution.source})"


def resolve_host(root: str | Path, override: str | None = None) -> str:
    """Pick the host: explicit ``override`` wins, else the repo's declared forge
    (`.sdlc-forge.yaml`, Story 30.1-001), else auto-detect from the remote.

    A thin wrapper over :func:`resolve_forge` for callers that only need the
    host string (not the declared instance URL) — every existing call site's
    behaviour is unchanged when the repo declares nothing (AC2).
    """
    return resolve_forge(root, override=override).host


# --- per-invocation CLI env for a declared instance (Story 30.1-001 AC5) -----

# `glab` derives the API base from `GITLAB_HOST` but **discards the URL's
# scheme**: every host is forced to https except the one hardcoded GDK default
# `127.0.0.1:8080`. A declaration that names any other plaintext instance
# (`http://127.0.0.1:8929`, `http://gitlab.corp:8080`) would therefore TLS-fail
# on every call — silently, because most host seams are best-effort. The only
# mechanism `glab` honours for the protocol is a config file's per-host
# `api_protocol`, so an http declaration gets a **controller-owned** config dir
# (`GLAB_CONFIG_DIR`) holding just that host's entry. The user's own
# glab config (`~/.config/glab-cli/` or macOS's `~/Library/Application Support/`)
# is never written to; its entry for that host
# is copied in read-only so a `glab auth login` token still authenticates.
_GLAB_HTTP_CONFIG_DIRS: dict[str, str] = {}
_GLAB_HTTP_CONFIG_LOCK = threading.Lock()


def _user_glab_config_files() -> list[Path]:
    """Where the user's own `glab` login may live, most specific first.

    ``GLAB_CONFIG_DIR``, then ``$XDG_CONFIG_HOME/glab-cli`` (``~/.config/glab-cli``),
    then glab's macOS default ``~/Library/Application Support/glab-cli`` — where
    ``glab auth login`` stores it on a Mac that has no ``~/.config/glab-cli``.
    """
    home = _home()
    xdg_config = os.environ.get("XDG_CONFIG_HOME") or os.path.join(home, ".config")
    dirs = [
        os.environ.get("GLAB_CONFIG_DIR"),
        os.path.join(xdg_config, "glab-cli"),
        os.path.join(home, "Library", "Application Support", "glab-cli"),
    ]
    return [Path(d, "config.yml") for d in dirs if d]


def _home() -> str:
    """The user's home, under which glab's default config dirs live.

    The seam the test suite repoints: a dev Mac's real ``gitlab.test`` token sits in
    ``~/Library/Application Support/glab-cli``, and must never be copied into a test.
    """
    return os.path.expanduser("~")


def _user_glab_host_entry(netloc: str) -> dict:
    """The user's own `glab` config entry for ``netloc`` (token, username), or {}.

    Read-only and best-effort: an absent/unreadable/malformed config yields an
    empty entry, and authentication then falls back to ``GITLAB_TOKEN`` in the
    environment — the same credential source a fresh machine uses. The first
    config file that exists is the one read (see :func:`_user_glab_config_files`).
    """
    config = next((f for f in _user_glab_config_files() if f.exists()), None)
    if config is None:
        return {}
    try:
        raw = yaml.safe_load(config.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return {}
    if not isinstance(raw, dict):
        return {}
    hosts = raw.get("hosts")
    entry = hosts.get(netloc) if isinstance(hosts, dict) else None
    return dict(entry) if isinstance(entry, dict) else {}


def _glab_http_config_dir(instance_url: str) -> str:
    """A private `glab` config dir pinning ``instance_url``'s host to plain http.

    One dir per instance URL per process (adapters are constructed per
    operation), removed at interpreter exit. Its entry is re-copied from the
    user's config on every call, so a `glab auth login` (or logout) made after
    the process started reaches a long-lived caller — the resident fleet worker
    re-checks a missing login on its beat (Story 35.2-006). That worker also
    outlives the dir itself: a temp cleaner (`systemd-tmpfiles`, macOS's
    $TMPDIR purge) may remove it, so a dir that is gone is made again. Only the
    one host's entry is copied, so no unrelated forge token is duplicated onto
    disk; the file is written 0600 inside a 0700 temp dir, replaced atomically
    so a `glab` reading it never sees a half-written one.
    """
    netloc = urlparse(instance_url).netloc
    entry = _user_glab_host_entry(netloc)
    entry["api_protocol"] = "http"
    entry.setdefault("api_host", netloc)
    wanted = yaml.safe_dump({"hosts": {netloc: entry}})
    with _GLAB_HTTP_CONFIG_LOCK:
        config_dir = _GLAB_HTTP_CONFIG_DIRS.get(instance_url)
        if config_dir is None or not os.path.isdir(config_dir):
            config_dir = tempfile.mkdtemp(prefix="sdlc-glab-")
            atexit.register(shutil.rmtree, config_dir, True)
            _GLAB_HTTP_CONFIG_DIRS[instance_url] = config_dir
        config = Path(config_dir, "config.yml")
        try:
            current = config.read_text(encoding="utf-8")
        except OSError:
            current = None
        if current != wanted:
            staged = Path(config_dir, "config.yml.tmp")
            staged.write_text(wanted, encoding="utf-8")
            staged.chmod(0o600)
            os.replace(staged, config)
        return config_dir


def gitlab_instance_env(instance_url: str | None) -> dict[str, str]:
    """Per-invocation env pointing `glab` at ``instance_url`` (Story 30.1-001 AC5).

    ``GITLAB_HOST`` selects the instance; a plaintext (``http://``) instance also
    needs ``GLAB_CONFIG_DIR`` because `glab` ignores the URL's scheme (see the
    module comment above). No declared instance means no override at all, so an
    undeclared repo invokes `glab` exactly as before this story.
    """
    if not instance_url:
        return {}
    env = {"GITLAB_HOST": instance_url}
    if urlparse(instance_url).scheme == "http":
        env["GLAB_CONFIG_DIR"] = _glab_http_config_dir(instance_url)
    return env


def github_instance_env(instance_url: str | None) -> dict[str, str]:
    """Per-invocation env pointing `gh` at ``instance_url`` (Story 30.1-001 AC1).

    `gh` targets a non-default (Enterprise Server) install via ``GH_HOST``, which
    takes a bare **hostname**, not a URL — so the declaration's URL is reduced to
    its netloc. Without this the dashboard would rewrite deep links to a declared
    ``github_url`` while every `gh` subprocess still hit github.com.
    """
    if not instance_url:
        return {}
    netloc = urlparse(instance_url).netloc
    return {"GH_HOST": netloc} if netloc else {}


# --- the adapter interface ---------------------------------------------------


def _ref_of(ref: "str | Issue") -> str:
    return ref.ref if isinstance(ref, Issue) else str(ref)


def _cr_ref_of(ref: "str | ChangeRequest") -> str:
    return ref.ref if isinstance(ref, ChangeRequest) else str(ref)


class IssueHostAdapter(ABC):
    """One stable issue interface; a GitHub and a GitLab implementation behind it.

    Each verb takes/returns host-neutral values (`Issue`, the `issue_ref`
    string) so the same `sdlc issues …` command works on either host. The CLI
    `runner` is injected so the host call is the single seam to stub in tests.
    """

    host: str
    cli: str
    # Host-correct change-request phrasing the build loop's PR-creation prompts
    # route through (Story 23.2-001); each backend binds its own constant.
    cr_terms: ChangeRequestTerms

    def __init__(self, runner: Runner | None = None, instance_url: str | None = None) -> None:
        self._runner = runner or _default_runner
        # The repo's declared self-hosted instance (`.sdlc-forge.yaml`, Story
        # 30.1-001), if any. Each backend turns it into its own CLI's
        # per-invocation env override (`GITLAB_HOST`/`GH_HOST`); the base class
        # only records it.
        self.instance_url = instance_url
        self._instance_env: dict[str, str] | None = None

    # -- shared close-keyword (host-correct form) --
    def close_keyword(self, ref: "str | Issue") -> str:
        """The PR/MR close-link for an issue ref.

        Both GitHub PRs and GitLab MRs accept ``Closes #N`` to auto-close an
        issue in the same project on merge, so the form is shared.
        """
        return f"Closes #{_ref_of(ref)}"

    # -- the abstract verbs --
    @abstractmethod
    def whoami(self) -> str:
        """Resolve the authenticated user's login/username."""

    @abstractmethod
    def ensure_ready(self) -> str:
        """Verify the CLI is installed and authenticated; return the login or raise."""

    @abstractmethod
    def ensure_labels(self, labels: Sequence[str]) -> None:
        """Create each taxonomy label on the host if absent (idempotent).

        `sdlc issues init` calls this to provision the board's taxonomy (`story`,
        ``epic:NN``, ``feature:NN.F``, ``points:N``, ``risk:*``) *before* the
        backfill, so ``issue_create --label`` never fails against a fresh repo
        whose labels do not yet exist (Story 22.3-001 AC: init provisions the
        board + taxonomy). Re-running, or a label a human already created, is a
        harmless no-op.
        """

    @abstractmethod
    def issue_create(
        self,
        title: str,
        body: str,
        labels: Sequence[str] | None = None,
        assignee: str | None = None,
    ) -> Issue:
        """Create an issue; return it with its `issue_ref` populated."""

    @abstractmethod
    def issue_update(
        self,
        ref: "str | Issue",
        title: str | None = None,
        body: str | None = None,
        labels: Sequence[str] | None = None,
        remove_labels: Sequence[str] | None = None,
    ) -> Issue:
        """Update an existing issue's title/body, adding ``labels`` and removing ``remove_labels``.

        ``remove_labels`` (Story 22.4-002) lets a caller *swap* a label set — e.g.
        move the live ``status:<slug>`` label forward as the build advances —
        rather than only accreting labels.
        """

    @abstractmethod
    def issue_comment(self, ref: "str | Issue", body: str) -> None:
        """Post a comment on an issue, attributed to the running CLI's identity.

        Story 22.4-002: the build loop posts a short status comment per stage
        transition; the host's own auth (the developer's ``gh``/``glab`` login)
        is the attribution, so no shared bot token is involved.
        """

    @abstractmethod
    def issue_assign(self, ref: "str | Issue", assignee: str) -> Issue:
        """Assign an issue to a single user (Free-tier: one assignee)."""

    @abstractmethod
    def user_exists(self, user: str) -> bool:
        """Report whether ``user`` is a real account on the host.

        The assign command validates the target user once, up front, so an unknown
        user fails fast rather than partially assigning a cascade (Story 22.5-002).
        """

    @abstractmethod
    def issue_close(self, ref: "str | Issue") -> Issue:
        """Close an issue."""

    @abstractmethod
    def issue_find(self, marker: str) -> Issue | None:
        """Find a managed issue by its hidden ``<!-- sdlc-story: <id> -->`` marker."""

    @abstractmethod
    def issue_view(self, ref: "str | Issue") -> Issue:
        """Fetch one issue *with* its `body`, `labels`, and `assignees` populated.

        The reconcile path (Story 22.4-001) reads the live body to regenerate only
        the managed block (preserving human content outside it) and the live
        labels/assignees to pull human signals. Raises :class:`IssueHostError`
        when the ref no longer resolves (deleted on the host)."""

    # -- change-request (PR/MR) verbs (Story 23.1-001) --
    def cr_find(self, source_branch: str) -> "ChangeRequest | None":
        """Return the open CR whose source is ``source_branch``, else ``None``.

        Best-effort and non-abstract so a lookup-less adapter degrades to
        "not found" — callers then fall through to :meth:`cr_create`. Lets a
        retried CR open reuse the CR a previous attempt already created.
        """
        return None

    @abstractmethod
    def cr_create(
        self,
        source_branch: str,
        title: str,
        body: str,
        target_branch: str | None = None,
        draft: bool = False,
    ) -> ChangeRequest:
        """Open a change request (GitHub PR / GitLab MR) for ``source_branch``.

        ``body`` carries the ``Closes #<issue>`` line (see :meth:`close_keyword`)
        so the merge auto-closes the story issue. ``target_branch`` defaults to
        the repo's default branch when omitted. Returns the CR with its `cr_ref`
        populated; raises :class:`IssueHostError` if the host returns no CR URL.
        """

    @abstractmethod
    def cr_diff(self, ref: "str | ChangeRequest") -> str:
        """Return the unified diff of a change request (the adversarial-review feed)."""

    def cr_view(self, ref: "str | ChangeRequest") -> ChangeRequest:
        """Return a change request's metadata (title, state, url, branches).

        Story 27.3-003: the meta feed for the pre-baked review packet.
        Deliberately **not** abstract (mirrors :meth:`cr_checks`): a backend
        without an implementation raises :class:`IssueHostError`, which the
        best-effort packet builder degrades to the fetch-it-yourself fallback.
        """
        raise IssueHostError(f"{self.host} adapter does not implement cr_view")

    @abstractmethod
    def cr_status(self, ref: "str | ChangeRequest") -> str:
        """Return the normalised CI status of a change request (one of `CR_*`).

        The host-neutral analogue of ``gh pr checks`` / the GitLab MR pipeline:
        :data:`CR_SUCCESS`/:data:`CR_FAILED`/:data:`CR_PENDING`/:data:`CR_NONE`/
        :data:`CR_UNKNOWN`. The merge gate (Story 23.2-002) polls this.
        """

    def cr_head_pipeline_sha(self, ref: "str | ChangeRequest") -> str | None:
        """The commit sha the change request's CI pipeline ran on, or None.

        Issue #938: lets the merge gate refuse a pipeline for a stale head.
        Deliberately **not** abstract: a host that does not expose the sha
        returns None and the gate keeps reading the status alone.
        """
        return None

    def cr_checks(self, ref: "str | ChangeRequest") -> ChangeRequestChecks:
        """Return a change request's labels and named per-check statuses.

        Story 25.1-001: the merge stage re-checks a failed merge against the CR
        itself — the ``risk:high``/``risk-approved`` labels plus *which* named
        check is red — to recognise a merge blocked solely by the high-risk
        approval gate. Deliberately **not** abstract: a backend without an
        implementation raises :class:`IssueHostError`, which the best-effort
        caller (:func:`sdlc.build_issue.change_request_checks`) degrades to
        None (no reclassification) rather than a hard failure.
        """
        raise IssueHostError(f"{self.host} adapter does not implement cr_checks")

    def cr_approval(self, ref: "str | ChangeRequest") -> ChangeRequestApproval:
        """Return a change request's open/closed/merged state, labels, and approval.

        Story 32.2-002: the read-only poll behind the approval-aware queue. Like
        :meth:`cr_checks` this is deliberately **not** abstract — a backend
        without an implementation raises :class:`IssueHostError`, which the
        best-effort caller (:func:`sdlc.approval.poll_approval`) degrades to
        None, leaving the job parked rather than mis-deciding its fate.
        """
        raise IssueHostError(f"{self.host} adapter does not implement cr_approval")

    def cr_mergeability(self, ref: "str | ChangeRequest") -> ChangeRequestMergeability:
        """Return whether the host reports a change request cleanly mergeable.

        Story 35.5-003: the read the controller gates its own :meth:`cr_merge`
        on. Like :meth:`cr_checks` it is deliberately **not** abstract — a
        backend without an implementation raises :class:`IssueHostError`, which
        the best-effort caller degrades to None (the merge agent handles it).
        """
        raise IssueHostError(f"{self.host} adapter does not implement cr_mergeability")

    @abstractmethod
    def cr_merge(self, ref: "str | ChangeRequest") -> ChangeRequest:
        """Merge a change request; return it with ``state`` set to ``merged``.

        Story 35.5-003: ``merge_sha`` is set when the host reports the landing
        sha. A refusal (branch protection, a missing label, a denied command)
        raises :class:`IssueHostError` carrying the host's own text.
        """

    def merge_command(self, ref: "str | ChangeRequest") -> str:
        """The shell command that merges a change request as :meth:`cr_merge` does.

        Story 35.5-003: what the controller shows the operator when a merge is
        refused by policy and parks for a human to run it.
        """
        raise IssueHostError(f"{self.host} adapter does not implement merge_command")

    @abstractmethod
    def cr_url(self, ref: "str | ChangeRequest") -> str:
        """Resolve a change request's web URL.

        A :class:`ChangeRequest` already carrying its ``url`` is returned without
        a host call; a bare ref is resolved via the host CLI.
        """

    # -- shared call plumbing --
    def _invoke(self, *args: str) -> RunResult:
        """Run ``<cli> ARGS`` through the runner; a missing/broken CLI raises IssueHostError.

        When this adapter carries a declared instance (Story 30.1-001), the
        env override is passed *per invocation* — the runner merges it onto
        that one subprocess's environment — never by mutating `glab`'s global
        config or `os.environ` for the process.
        """
        argv = [self.cli, *args]
        try:
            if self._instance_env:
                return self._runner(argv, env=self._instance_env)
            return self._runner(argv)
        except (OSError, subprocess.SubprocessError) as exc:
            raise IssueHostError(f"{self.cli} invocation failed: {exc}") from exc

    def _run(self, *args: str) -> RunResult:
        """Run ``<cli> ARGS``, raising :class:`IssueHostError` on a non-zero exit."""
        result = self._invoke(*args)
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "").strip()
            raise IssueHostError(f"{self.cli} {args[0]} failed: {detail}")
        return result

    def _ensure_ready(self, login_hint: str) -> str:
        """Shared `ensure_ready`: check `<cli> auth status`, then `whoami`."""
        status = self._invoke("auth", "status")
        if status.returncode != 0:
            raise IssueHostError(
                f"not authenticated to {self.host}; run `{login_hint}`"
            )
        return self.whoami()


def _ref_from_url(url: str) -> str | None:
    m = _ISSUE_REF_RE.search(url)
    return m.group(1) if m else None


def _cr_ref_from_url(url: str) -> str | None:
    """Parse the PR/MR ref out of a created-CR URL (`…/pull/N`, `…/merge_requests/N`)."""
    m = _CR_REF_RE.search(url)
    return m.group(1) if m else None


# A 6-hex colour (no leading `#`) per taxonomy category, so the provisioned board
# reads at a glance: structural labels share a hue, risk is graded green→red. An
# unrecognised name falls back to a neutral grey (matches GitHub's default).
def _label_color(name: str) -> str:
    if name == "story":
        return "5319e7"  # purple — the framework-managed marker
    if name.startswith("epic:"):
        return "0e8a16"  # green
    if name.startswith("feature:"):
        return "1d76db"  # blue
    if name.startswith("points:"):
        return "fbca04"  # amber
    if name.startswith("risk:"):
        return {"risk:low": "c2e0c6", "risk:medium": "fbca04", "risk:high": "d93f0b"}.get(
            name.lower(), "ededed"
        )
    if name == "risk-approved":
        return "0e8a16"  # green — the high-risk gate's maintainer-approval signal
    return "ededed"  # neutral grey


# --- GitHub (gh) -------------------------------------------------------------


class GitHubAdapter(IssueHostAdapter):
    """GitHub backend — routes every verb through the `gh` CLI."""

    host = GITHUB
    cli = "gh"
    cr_terms = GITHUB_CR_TERMS

    def __init__(self, runner: Runner | None = None, instance_url: str | None = None) -> None:
        super().__init__(runner=runner, instance_url=instance_url)
        # A declared `github_url:` names an Enterprise Server install; `gh`
        # targets it via `GH_HOST` (Story 30.1-001, :func:`github_instance_env`).
        # Without this the dashboard's declared-instance deep links and this
        # adapter's `gh` calls would name different forges.
        self._instance_env = github_instance_env(instance_url) or None

    def whoami(self) -> str:
        return self._run("api", "user", "--jq", ".login").stdout.strip()

    def ensure_ready(self) -> str:
        return self._ensure_ready("gh auth login")

    def ensure_labels(self, labels: Sequence[str]) -> None:
        # `gh label create --force` is create-or-update, so it is idempotent: a
        # missing label is created, an existing one (a prior init, or a label a
        # human already made) is harmlessly refreshed rather than erroring.
        for name in dict.fromkeys(labels):  # de-dupe, preserve order
            self._run("label", "create", name, "--color", _label_color(name), "--force")

    def issue_create(
        self,
        title: str,
        body: str,
        labels: Sequence[str] | None = None,
        assignee: str | None = None,
    ) -> Issue:
        args = ["issue", "create", "--title", title, "--body", body]
        for label in labels or []:
            args += ["--label", label]
        if assignee:
            args += ["--assignee", assignee]
        url = self._run(*args).stdout.strip()
        ref = _ref_from_url(url)
        if ref is None:
            raise IssueHostError(f"gh issue create returned no issue URL: {url!r}")
        return Issue(host=self.host, ref=ref, url=url, title=title, state="open",
                     assignees=(assignee,) if assignee else ())

    def issue_update(
        self,
        ref: "str | Issue",
        title: str | None = None,
        body: str | None = None,
        labels: Sequence[str] | None = None,
        remove_labels: Sequence[str] | None = None,
    ) -> Issue:
        ref = _ref_of(ref)
        args = ["issue", "edit", ref]
        if title is not None:
            args += ["--title", title]
        if body is not None:
            args += ["--body", body]
        for label in labels or []:
            args += ["--add-label", label]
        for label in remove_labels or []:
            args += ["--remove-label", label]
        url = self._run(*args).stdout.strip() or None
        return Issue(host=self.host, ref=ref, url=url, title=title)

    def issue_comment(self, ref: "str | Issue", body: str) -> None:
        self._run("issue", "comment", _ref_of(ref), "--body", body)

    def issue_assign(self, ref: "str | Issue", assignee: str) -> Issue:
        ref = _ref_of(ref)
        self._run("issue", "edit", ref, "--add-assignee", assignee)
        return Issue(host=self.host, ref=ref, assignees=(assignee,))

    def user_exists(self, user: str) -> bool:
        # `gh api users/<login>` is 200 for a real account, 404 (non-zero) for an
        # unknown one — so a clean exit means the user exists. Use `_invoke` (not
        # `_run`) so a 404 reads as "no such user" rather than raising.
        return self._invoke("api", f"users/{user}").returncode == 0

    def issue_close(self, ref: "str | Issue") -> Issue:
        ref = _ref_of(ref)
        self._run("issue", "close", ref)
        return Issue(host=self.host, ref=ref, state="closed")

    def issue_find(self, marker: str) -> Issue | None:
        out = self._run(
            "issue", "list", "--state", "all", "--search", marker,
            "--json", "number,url,title,state,body,assignees", "--limit", "50",
        ).stdout
        for row in _parse_json_array(out):
            if marker in (row.get("body") or ""):
                return Issue(
                    host=self.host,
                    ref=str(row.get("number")),
                    url=row.get("url"),
                    title=row.get("title"),
                    state=_norm_state(row.get("state")),
                    assignees=tuple(a.get("login") for a in row.get("assignees") or []),
                )
        return None

    def issue_view(self, ref: "str | Issue") -> Issue:
        ref = _ref_of(ref)
        out = self._run(
            "issue", "view", ref,
            "--json", "number,url,title,state,body,labels,assignees,comments",
        ).stdout
        row = _parse_json_object(out)
        if not row:
            raise IssueHostError(f"gh issue view {ref} returned no issue")
        return Issue(
            host=self.host,
            ref=str(row.get("number") or ref),
            url=row.get("url"),
            title=row.get("title"),
            state=_norm_state(row.get("state")),
            body=row.get("body"),
            labels=_label_names(row.get("labels")),
            assignees=tuple(a.get("login") for a in row.get("assignees") or []),
            comments=_github_comments(row.get("comments")),
        )

    # -- change-request verbs (gh pr) --
    def cr_find(self, source_branch: str) -> ChangeRequest | None:
        out = self._run(
            "pr", "list", "--head", source_branch, "--state", "open",
            "--json", "number,url,title,headRefName,baseRefName", "--limit", "1",
        ).stdout
        rows = _parse_json_array(out)
        if not rows:
            return None
        row = rows[0]
        return ChangeRequest(
            host=self.host, ref=str(row.get("number")), url=row.get("url"),
            title=row.get("title"), state="open",
            source_branch=row.get("headRefName") or source_branch,
            target_branch=row.get("baseRefName"),
        )

    def cr_create(
        self,
        source_branch: str,
        title: str,
        body: str,
        target_branch: str | None = None,
        draft: bool = False,
    ) -> ChangeRequest:
        args = ["pr", "create", "--head", source_branch, "--title", title, "--body", body]
        if target_branch:
            args += ["--base", target_branch]
        if draft:
            args.append("--draft")
        url = self._run(*args).stdout.strip()
        ref = _cr_ref_from_url(url)
        if ref is None:
            raise IssueHostError(f"gh pr create returned no change-request URL: {url!r}")
        return ChangeRequest(host=self.host, ref=ref, url=url, title=title, state="open",
                             source_branch=source_branch, target_branch=target_branch)

    def cr_diff(self, ref: "str | ChangeRequest") -> str:
        return self._run("pr", "diff", _cr_ref_of(ref)).stdout

    def cr_view(self, ref: "str | ChangeRequest") -> ChangeRequest:
        ref = _cr_ref_of(ref)
        out = self._run(
            "pr", "view", ref,
            "--json", "number,url,title,state,headRefName,baseRefName",
        ).stdout
        row = _parse_json_object(out)
        if not row:
            raise IssueHostError(f"gh pr view {ref} returned no change request")
        return ChangeRequest(
            host=self.host,
            ref=str(row.get("number") or ref),
            url=row.get("url"),
            title=row.get("title"),
            state=_norm_state(row.get("state")),
            source_branch=row.get("headRefName"),
            target_branch=row.get("baseRefName"),
        )

    def cr_status(self, ref: "str | ChangeRequest") -> str:
        out = self._run(
            "pr", "view", _cr_ref_of(ref), "--json", "statusCheckRollup"
        ).stdout
        return _github_rollup_status(_parse_json_object(out).get("statusCheckRollup"))

    def cr_head_pipeline_sha(self, ref: "str | ChangeRequest") -> str | None:
        # Issue #947: the check rollup belongs to the PR head commit, so its sha
        # is the head's; without it the fail-closed gate times out on every push.
        out = self._run("pr", "view", _cr_ref_of(ref), "--json", "headRefOid").stdout
        sha = _parse_json_object(out).get("headRefOid")
        return str(sha) if sha else None

    def cr_checks(self, ref: "str | ChangeRequest") -> ChangeRequestChecks:
        out = self._run(
            "pr", "view", _cr_ref_of(ref), "--json", "labels,statusCheckRollup"
        ).stdout
        row = _parse_json_object(out)
        rollup = row.get("statusCheckRollup")
        checks: list[tuple[str, str]] = []
        if isinstance(rollup, list):
            for item in _github_latest_checks(rollup):
                # A CheckRun is named by `name`, a StatusContext by `context`.
                name = str(item.get("name") or item.get("context") or "")
                checks.append((name, _github_check_status(item)))
        return ChangeRequestChecks(
            labels=_label_names(row.get("labels")), checks=tuple(checks)
        )

    def cr_approval(self, ref: "str | ChangeRequest") -> ChangeRequestApproval:
        out = self._run(
            "pr", "view", _cr_ref_of(ref),
            "--json", "state,labels,reviewDecision,reviews",
        ).stdout
        row = _parse_json_object(out)
        if not row:
            raise IssueHostError(f"gh pr view {_cr_ref_of(ref)} returned no change request")
        # `reviewDecision` is the *current* verdict and flips back to
        # REVIEW_REQUIRED whenever a new commit dismisses stale approvals, so an
        # approving review in the list counts on its own too: FX approving and
        # the run then pushing a fixup must not silently un-approve the job.
        reviews = row.get("reviews")
        approved = str(row.get("reviewDecision") or "").upper() == "APPROVED" or any(
            isinstance(r, dict) and str(r.get("state") or "").upper() == "APPROVED"
            for r in (reviews if isinstance(reviews, list) else [])
        )
        return ChangeRequestApproval(
            state=_norm_state(row.get("state")),
            labels=_label_names(row.get("labels")),
            approved=approved,
        )

    def cr_mergeability(self, ref: "str | ChangeRequest") -> ChangeRequestMergeability:
        out = self._run(
            "pr", "view", _cr_ref_of(ref), "--json", "mergeable,mergeStateStatus,labels"
        ).stdout
        row = _parse_json_object(out)
        if not row:
            raise IssueHostError(f"gh pr view {_cr_ref_of(ref)} returned no change request")
        state = str(row.get("mergeStateStatus") or "").upper()
        mergeable = str(row.get("mergeable") or "").upper()
        return ChangeRequestMergeability(
            clean=state == "CLEAN" and mergeable == "MERGEABLE",
            detail=state or mergeable,
            labels=_label_names(row.get("labels")),
        )

    def cr_merge(self, ref: "str | ChangeRequest") -> ChangeRequest:
        ref = _cr_ref_of(ref)
        self._run("pr", "merge", ref, "--merge")
        return ChangeRequest(
            host=self.host, ref=ref, state="merged", merge_sha=self._landing_sha(ref)
        )

    def merge_command(self, ref: "str | ChangeRequest") -> str:
        return f"gh pr merge {_cr_ref_of(ref)} --merge"

    def _landing_sha(self, ref: str) -> str | None:
        """The sha a just-merged PR landed at, or None — never fails the merge."""
        try:
            out = self._run("pr", "view", ref, "--json", "mergeCommit").stdout
        except IssueHostError:
            return None
        commit = _parse_json_object(out).get("mergeCommit")
        sha = commit.get("oid") if isinstance(commit, dict) else None
        return sha if isinstance(sha, str) and sha.strip() else None

    def cr_url(self, ref: "str | ChangeRequest") -> str:
        if isinstance(ref, ChangeRequest) and ref.url:
            return ref.url
        return self._run(
            "pr", "view", _cr_ref_of(ref), "--json", "url", "--jq", ".url"
        ).stdout.strip()


# --- GitLab (glab) -----------------------------------------------------------


class GitLabAdapter(IssueHostAdapter):
    """GitLab backend — routes every verb through the `glab` CLI.

    Targets GitLab Free/Core: a single assignee, labels for taxonomy (no native
    epics/weight). `glab` is GitLab's official CLI (issues, MRs, auth).
    """

    host = GITLAB
    cli = "glab"
    cr_terms = GITLAB_CR_TERMS

    def __init__(self, runner: Runner | None = None, instance_url: str | None = None) -> None:
        super().__init__(runner=runner, instance_url=instance_url)
        # `glab` reads `GITLAB_HOST` to target a non-default instance, plus a
        # private `GLAB_CONFIG_DIR` for a plaintext one (Story 30.1-001 AC5,
        # :func:`gitlab_instance_env`) — set only when a declaration named an
        # instance, so a plain GitLab adapter invokes `glab` exactly as before.
        self._instance_env = gitlab_instance_env(instance_url) or None

    def whoami(self) -> str:
        # `glab api` has no `--jq` flag (unlike `gh api`), so parse the JSON here.
        out = self._run("api", "user").stdout
        return str(_parse_json_object(out).get("username", "")).strip()

    def ensure_ready(self) -> str:
        return self._ensure_ready("glab auth login")

    def ensure_labels(self, labels: Sequence[str]) -> None:
        # `glab label create` has no create-or-update flag and errors when the
        # label already exists, so tolerate that one case to stay idempotent; any
        # other failure (auth, network) still raises. Colour takes a leading `#`.
        for name in dict.fromkeys(labels):  # de-dupe, preserve order
            result = self._invoke(
                "label", "create", "--name", name, "--color", f"#{_label_color(name)}"
            )
            if result.returncode != 0:
                detail = (result.stderr or result.stdout or "").lower()
                if "already" in detail or "taken" in detail:
                    continue  # label exists → idempotent no-op
                raise IssueHostError(f"glab label create failed: {detail.strip()}")

    def issue_create(
        self,
        title: str,
        body: str,
        labels: Sequence[str] | None = None,
        assignee: str | None = None,
    ) -> Issue:
        args = ["issue", "create", "--title", title, "--description", body, "--yes"]
        for label in labels or []:
            args += ["--label", label]
        if assignee:
            args += ["--assignee", assignee]
        url = self._run(*args).stdout.strip()
        ref = _ref_from_url(url)
        if ref is None:
            raise IssueHostError(f"glab issue create returned no issue URL: {url!r}")
        return Issue(host=self.host, ref=ref, url=url, title=title, state="open",
                     assignees=(assignee,) if assignee else ())

    def issue_update(
        self,
        ref: "str | Issue",
        title: str | None = None,
        body: str | None = None,
        labels: Sequence[str] | None = None,
        remove_labels: Sequence[str] | None = None,
    ) -> Issue:
        ref = _ref_of(ref)
        args = ["issue", "update", ref]
        if title is not None:
            args += ["--title", title]
        if body is not None:
            args += ["--description", body]
        for label in labels or []:
            args += ["--label", label]
        for label in remove_labels or []:
            args += ["--unlabel", label]
        self._run(*args)
        return Issue(host=self.host, ref=ref, title=title)

    def issue_comment(self, ref: "str | Issue", body: str) -> None:
        self._run("issue", "note", _ref_of(ref), "--message", body)

    def issue_assign(self, ref: "str | Issue", assignee: str) -> Issue:
        ref = _ref_of(ref)
        self._run("issue", "update", ref, "--assignee", assignee)
        return Issue(host=self.host, ref=ref, assignees=(assignee,))

    def user_exists(self, user: str) -> bool:
        # GitLab has no per-login endpoint; `glab api users?username=<u>` returns a
        # (possibly empty) array — a non-empty result means the username resolves.
        result = self._invoke("api", f"users?username={user}")
        if result.returncode != 0:
            return False
        return bool(_parse_json_array(result.stdout))

    def issue_close(self, ref: "str | Issue") -> Issue:
        ref = _ref_of(ref)
        self._run("issue", "close", ref)
        return Issue(host=self.host, ref=ref, state="closed")

    def issue_find(self, marker: str) -> Issue | None:
        out = self._run(
            "issue", "list", "--search", marker, "--all", "--output", "json",
        ).stdout
        for row in _parse_json_array(out):
            if marker in (row.get("description") or ""):
                return Issue(
                    host=self.host,
                    ref=str(row.get("iid")),
                    url=row.get("web_url"),
                    title=row.get("title"),
                    state=_norm_state(row.get("state")),
                    assignees=tuple(a.get("username") for a in row.get("assignees") or []),
                )
        return None

    def issue_view(self, ref: "str | Issue") -> Issue:
        ref = _ref_of(ref)
        out = self._run("issue", "view", ref, "--output", "json").stdout
        row = _parse_json_object(out)
        if not row:
            raise IssueHostError(f"glab issue view {ref} returned no issue")
        return Issue(
            host=self.host,
            ref=str(row.get("iid") or ref),
            url=row.get("web_url"),
            title=row.get("title"),
            state=_norm_state(row.get("state")),
            body=row.get("description"),
            labels=_label_names(row.get("labels")),
            assignees=tuple(a.get("username") for a in row.get("assignees") or []),
            comments=self._issue_comments(ref),
        )

    def _issue_comments(self, ref: str) -> tuple[IssueComment, ...]:
        """Human notes on the issue, oldest first; empty when they cannot be read.

        Best-effort: a notes/members lookup failure must not break the issue
        fetch, so the fix run degrades to today's body-only behaviour.
        """
        notes = self._invoke(
            "api", f"projects/:id/issues/{ref}/notes?sort=asc&per_page=100"
        )
        if notes.returncode != 0:
            return ()
        members = self._invoke("api", "projects/:id/members/all?per_page=100")
        trusted = {
            m.get("username")
            for m in _parse_json_array(members.stdout if members.returncode == 0 else "")
            if isinstance(m.get("access_level"), int) and m["access_level"] >= 30
        }
        out: list[IssueComment] = []
        for note in _parse_json_array(notes.stdout):
            if note.get("system") or not note.get("body"):
                continue
            author = (note.get("author") or {}).get("username") or "unknown"
            out.append(IssueComment(
                author=author,
                association="MEMBER" if author in trusted else "NONE",
                body=note["body"],
            ))
        return tuple(out)

    # -- change-request verbs (glab mr) --
    def cr_find(self, source_branch: str) -> ChangeRequest | None:
        out = self._run(
            "mr", "list", "--source-branch", source_branch, "--output", "json",
        ).stdout
        rows = [
            r for r in _parse_json_array(out)
            if _norm_state(r.get("state")) == "open"
        ]
        if not rows:
            return None
        row = rows[0]
        return ChangeRequest(
            host=self.host, ref=str(row.get("iid")), url=row.get("web_url"),
            title=row.get("title"), state="open",
            source_branch=row.get("source_branch") or source_branch,
            target_branch=row.get("target_branch"),
        )

    def cr_create(
        self,
        source_branch: str,
        title: str,
        body: str,
        target_branch: str | None = None,
        draft: bool = False,
    ) -> ChangeRequest:
        args = [
            "mr", "create", "--source-branch", source_branch,
            "--title", title, "--description", body, "--yes",
        ]
        if target_branch:
            args += ["--target-branch", target_branch]
        if draft:
            args.append("--draft")
        url = self._run(*args).stdout.strip()
        ref = _cr_ref_from_url(url)
        if ref is None:
            raise IssueHostError(f"glab mr create returned no change-request URL: {url!r}")
        return ChangeRequest(host=self.host, ref=ref, url=url, title=title, state="open",
                             source_branch=source_branch, target_branch=target_branch)

    def cr_diff(self, ref: "str | ChangeRequest") -> str:
        return self._run("mr", "diff", _cr_ref_of(ref)).stdout

    def cr_view(self, ref: "str | ChangeRequest") -> ChangeRequest:
        ref = _cr_ref_of(ref)
        out = self._run("mr", "view", ref, "--output", "json").stdout
        row = _parse_json_object(out)
        if not row:
            raise IssueHostError(f"glab mr view {ref} returned no change request")
        return ChangeRequest(
            host=self.host,
            ref=str(row.get("iid") or ref),
            url=row.get("web_url"),
            title=row.get("title"),
            state=_norm_state(row.get("state")),
            source_branch=row.get("source_branch"),
            target_branch=row.get("target_branch"),
        )

    def cr_status(self, ref: "str | ChangeRequest") -> str:
        out = self._run("mr", "view", _cr_ref_of(ref), "--output", "json").stdout
        row = _parse_json_object(out)
        pipeline = _gitlab_head_pipeline(row)
        raw = pipeline.get("status") if isinstance(pipeline, dict) else None
        return _gitlab_pipeline_status(raw)

    def cr_head_pipeline_sha(self, ref: "str | ChangeRequest") -> str | None:
        out = self._run("mr", "view", _cr_ref_of(ref), "--output", "json").stdout
        row = _parse_json_object(out)
        pipeline = _gitlab_head_pipeline(row)
        sha = pipeline.get("sha") if isinstance(pipeline, dict) else None
        return str(sha) if sha else None

    def cr_checks(self, ref: "str | ChangeRequest") -> ChangeRequestChecks:
        out = self._run("mr", "view", _cr_ref_of(ref), "--output", "json").stdout
        row = _parse_json_object(out)
        labels = _label_names(row.get("labels"))
        # The named per-check states are the head pipeline's jobs; an MR with no
        # pipeline has no checks to name. `:id` is glab's current-project
        # placeholder, so no explicit project path is needed.
        pipeline = _gitlab_head_pipeline(row)
        pipeline_id = pipeline.get("id") if isinstance(pipeline, dict) else None
        checks: list[tuple[str, str]] = []
        if pipeline_id is not None:
            jobs_out = self._run(
                "api", f"projects/:id/pipelines/{pipeline_id}/jobs?per_page=100"
            ).stdout
            for job in _parse_json_array(jobs_out):
                name = str(job.get("name") or "")
                checks.append((name, _gitlab_pipeline_status(job.get("status"))))
        return ChangeRequestChecks(labels=labels, checks=tuple(checks))

    def cr_approval(self, ref: "str | ChangeRequest") -> ChangeRequestApproval:
        ref = _cr_ref_of(ref)
        out = self._run("mr", "view", ref, "--output", "json").stdout
        row = _parse_json_object(out)
        if not row:
            raise IssueHostError(f"glab mr view {ref} returned no change request")
        state = _norm_state(row.get("state"))
        labels = _label_names(row.get("labels"))
        # The approvals endpoint is a second call and is premium-gated on some
        # instances, so it is only made when it could still change the answer (a
        # closed or merged MR is decided already) and its failure degrades to
        # "no approver" rather than losing the state and labels we do have.
        approved = False
        if state == "open":
            try:
                approvals = _parse_json_object(
                    self._run(
                        "api", f"projects/:id/merge_requests/{ref}/approvals"
                    ).stdout
                )
                approved = bool(approvals.get("approved")) or bool(
                    approvals.get("approved_by")
                )
            except IssueHostError:
                approved = False
        return ChangeRequestApproval(state=state, labels=labels, approved=approved)

    def cr_mergeability(self, ref: "str | ChangeRequest") -> ChangeRequestMergeability:
        out = self._run("mr", "view", _cr_ref_of(ref), "--output", "json").stdout
        row = _parse_json_object(out)
        if not row:
            raise IssueHostError(f"glab mr view {_cr_ref_of(ref)} returned no change request")
        detail = str(row.get("detailed_merge_status") or row.get("merge_status") or "")
        return ChangeRequestMergeability(
            clean=detail == "mergeable" and not row.get("has_conflicts"),
            detail=detail,
            labels=_label_names(row.get("labels")),
        )

    def cr_merge(self, ref: "str | ChangeRequest") -> ChangeRequest:
        ref = _cr_ref_of(ref)
        # glab >= 1.114 defaults to --auto-merge while a pipeline runs, which
        # exits 0 having only armed the merge; ask for an immediate merge.
        self._run("mr", "merge", ref, "--yes", "--auto-merge=false")
        return ChangeRequest(
            host=self.host, ref=ref, state="merged", merge_sha=self._landing_sha(ref)
        )

    def merge_command(self, ref: "str | ChangeRequest") -> str:
        return f"glab mr merge {_cr_ref_of(ref)} --yes --auto-merge=false"

    def _landing_sha(self, ref: str) -> str | None:
        """The sha a just-merged MR landed at, or None when it cannot be read.

        An unreadable view never fails the merge (the controller's landing check
        verifies it), but a readable MR that is not merged is a merge that did
        not happen and raises.
        """
        try:
            out = self._run("mr", "view", ref, "--output", "json").stdout
        except IssueHostError:
            return None
        row = _parse_json_object(out)
        state = _norm_state(row.get("state")) if row.get("state") else None
        if state is not None and state != "merged":
            raise IssueHostError(
                f"glab mr merge {ref} exited 0 but the MR is still open on gitlab"
            )
        sha = row.get("merge_commit_sha") or row.get("squash_commit_sha")
        return sha if isinstance(sha, str) and sha.strip() else None

    def cr_url(self, ref: "str | ChangeRequest") -> str:
        if isinstance(ref, ChangeRequest) and ref.url:
            return ref.url
        out = self._run("mr", "view", _cr_ref_of(ref), "--output", "json").stdout
        return (_parse_json_object(out).get("web_url") or "").strip()


# --- shared parsing helpers --------------------------------------------------


def _gitlab_head_pipeline(row: dict) -> object:
    """The MR's current head pipeline.

    `head_pipeline` tracks the MR's head; the deprecated `pipeline` field can
    still point at the previous head's finished pipeline (#992).
    """
    return row.get("head_pipeline") or row.get("pipeline")


def _parse_json_array(stdout: str | None) -> list[dict]:
    """Parse a CLI's `--json`/`--output json` array; empty list on bad/empty output."""
    if not stdout:
        return []
    try:
        data = json.loads(stdout)
    except (json.JSONDecodeError, ValueError):
        return []
    return data if isinstance(data, list) else []


def _parse_json_object(stdout: str | None) -> dict:
    """Parse a CLI's single-issue `--json`/`--output json` object; empty dict on bad/empty output."""
    if not stdout:
        return {}
    try:
        data = json.loads(stdout)
    except (json.JSONDecodeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _github_comments(raw: object) -> tuple[IssueComment, ...]:
    """Map `gh issue view --json comments` rows to :class:`IssueComment`s."""
    if not isinstance(raw, list):
        return ()
    return tuple(
        IssueComment(
            author=(c.get("author") or {}).get("login") or "unknown",
            association=c.get("authorAssociation") or "NONE",
            body=c["body"],
        )
        for c in raw
        if isinstance(c, dict) and c.get("body")
    )


def _label_names(labels: object) -> tuple[str, ...]:
    """Normalise a host's label list to a tuple of names.

    GitHub `--json labels` yields objects (`{"name": …}`); GitLab `--output json`
    yields plain strings. Accept either (and a string-keyed object) so the same
    reconcile reads labels off both hosts.
    """
    if not isinstance(labels, list):
        return ()
    names: list[str] = []
    for label in labels:
        if isinstance(label, str):
            names.append(label)
        elif isinstance(label, dict):
            name = label.get("name")
            if isinstance(name, str):
                names.append(name)
    return tuple(names)


# GitLab pipeline `status` → normalised `CR_*`. Free/Core pipeline states; a
# canceled pipeline is *not* green (→ failed), an in-flight one keeps the gate
# polling (→ pending), a skipped one carries no pass/fail signal (→ none).
_GITLAB_PIPELINE_STATUS = {
    "success": CR_SUCCESS,
    "failed": CR_FAILED,
    "canceled": CR_FAILED,
    "cancelled": CR_FAILED,
    "running": CR_PENDING,
    "pending": CR_PENDING,
    "created": CR_PENDING,
    "preparing": CR_PENDING,
    "waiting_for_resource": CR_PENDING,
    "manual": CR_PENDING,
    "scheduled": CR_PENDING,
    "skipped": CR_NONE,
}


def _gitlab_pipeline_status(raw: str | None) -> str:
    """Map a GitLab MR pipeline `status` to a normalised `CR_*` value."""
    if not raw:
        return CR_NONE
    return _GITLAB_PIPELINE_STATUS.get(raw.lower(), CR_UNKNOWN)


# GitHub check-run `conclusion` / status-context `state` → normalised `CR_*`.
# Anything not green and not pending (timeouts, cancellations, action-required)
# blocks the merge; neutral/skipped checks carry no gating signal.
_GITHUB_CONCLUSION = {
    "SUCCESS": CR_SUCCESS,
    "FAILURE": CR_FAILED,
    "TIMED_OUT": CR_FAILED,
    "CANCELLED": CR_FAILED,
    "STARTUP_FAILURE": CR_FAILED,
    "ACTION_REQUIRED": CR_FAILED,
    "ERROR": CR_FAILED,
    "NEUTRAL": CR_NONE,
    "SKIPPED": CR_NONE,
    "STALE": CR_NONE,
    "PENDING": CR_PENDING,
    "EXPECTED": CR_PENDING,
}
# A check-run whose `status` is not COMPLETED is still in flight.
_GITHUB_INFLIGHT = {"QUEUED", "IN_PROGRESS", "PENDING", "WAITING", "REQUESTED"}


def _github_check_status(item: dict) -> str:
    """Normalise one statusCheckRollup entry (CheckRun or StatusContext) to `CR_*`."""
    # StatusContext: a flat `state` (no separate status/conclusion).
    if item.get("status") is None and item.get("state") is not None:
        return _GITHUB_CONCLUSION.get(str(item.get("state")).upper(), CR_UNKNOWN)
    # CheckRun: in flight until COMPLETED, then read the conclusion.
    status = str(item.get("status") or "").upper()
    if status in _GITHUB_INFLIGHT:
        return CR_PENDING
    conclusion = item.get("conclusion")
    if conclusion is None:
        return CR_PENDING if status != "COMPLETED" else CR_NONE
    return _GITHUB_CONCLUSION.get(str(conclusion).upper(), CR_UNKNOWN)


def _github_check_recency(item: dict) -> tuple[bool, str]:
    """Sort key for runs of one check: an in-flight run is newest, then `startedAt`.

    gh emits a zero time for a still-queued run, so `startedAt` alone would rank
    a fresh re-run below the stale run it replaces.
    """
    return _github_check_status(item) == CR_PENDING, str(item.get("startedAt") or "")


def _github_latest_checks(rollup: list) -> list[dict]:
    """Keep only the latest run of each check in a statusCheckRollup.

    A workflow re-triggered on the same head commit (the Risk Gate re-fires on
    `labeled` / review events) adds a *new* check run beside the old one, and the
    rollup returns both. GitHub's merge state and `gh pr checks` count only the
    latest; folding in the superseded red run blocked a merge the human had
    already approved (story 35.2-010). A check is keyed by workflow + name (a
    StatusContext by `context`); a nameless entry cannot be matched, so it stays.
    """
    latest: dict[object, dict] = {}
    for index, item in enumerate(rollup):
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or item.get("context") or "")
        key: object = (str(item.get("workflowName") or ""), name) if name else index
        current = latest.get(key)
        if current is None or _github_check_recency(item) >= _github_check_recency(current):
            latest[key] = item
    return list(latest.values())


def _github_rollup_status(rollup: object) -> str:
    """Aggregate a GitHub statusCheckRollup to a single normalised `CR_*`.

    Failure dominates (a red check blocks the merge); else a pending check keeps
    the gate polling; else a green check passes; an empty/neutral-only rollup
    carries no gating signal (`CR_NONE`).
    """
    if not isinstance(rollup, list) or not rollup:
        return CR_NONE
    statuses = {_github_check_status(item) for item in _github_latest_checks(rollup)}
    if CR_FAILED in statuses:
        return CR_FAILED
    if CR_PENDING in statuses:
        return CR_PENDING
    if CR_SUCCESS in statuses:
        return CR_SUCCESS
    if CR_UNKNOWN in statuses:
        return CR_UNKNOWN
    return CR_NONE


def _norm_state(state: str | None) -> str | None:
    """Normalise GitHub `OPEN`/`CLOSED` and GitLab `opened`/`closed` to `open`/`closed`."""
    if not state:
        return None
    s = state.lower()
    if s in ("open", "opened"):
        return "open"
    if s in ("close", "closed"):
        return "closed"
    return s


def get_adapter(
    host: str, runner: Runner | None = None, instance_url: str | None = None
) -> IssueHostAdapter:
    """Build the adapter for ``host`` (``github``/``gitlab``); raise if unsupported.

    ``instance_url`` (Story 30.1-001) is the repo's declared self-hosted
    instance — threaded onto whichever adapter is built so every subprocess it
    runs targets that instance: `glab` via ``GITLAB_HOST`` (plus a private
    ``GLAB_CONFIG_DIR`` for a plaintext instance), `gh` via ``GH_HOST``.
    """
    host = (host or "").lower()
    if host == GITHUB:
        return GitHubAdapter(runner=runner, instance_url=instance_url)
    if host == GITLAB:
        return GitLabAdapter(runner=runner, instance_url=instance_url)
    raise IssueHostError(
        f"unsupported host {host!r}; supported hosts: {', '.join(SUPPORTED_HOSTS)}"
    )
