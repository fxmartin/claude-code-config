# ABOUTME: Tests for issue_host — the code-host adapter (gh / glab) for the story mirror.
# ABOUTME: Story 22.2-001; every gh/glab call is stubbed, so there is no live CLI dependency.

from __future__ import annotations

import json
import shutil
import tempfile
from pathlib import Path

import pytest
import yaml

from sdlc import issue_host as ih


@pytest.fixture(autouse=True)
def _no_real_host_cli():
    """Override the conftest stub: this module tests the real ``_default_runner``.

    The ``test_default_runner_*`` cases exercise the real subprocess path with
    harmless local argv (``printf``, a missing binary) — every gh/glab-shaped
    call here still goes through an injected :class:`FakeRunner`.
    """
    yield


# --- a recording fake runner -------------------------------------------------


class FakeRunner:
    """Record argv and return canned :class:`RunResult`s keyed by an argv needle.

    ``mapping`` keys are matched as a substring of the joined argv; the value is
    the ``RunResult`` (or a ``(returncode, stdout, stderr)`` tuple) to return. A
    bare default models the happy path; an unmatched call returns ``default``.
    """

    def __init__(self, mapping=None, default=(0, "", "")):
        self.mapping = mapping or {}
        self.default = default
        self.calls: list[list[str]] = []
        self.envs: list[dict | None] = []

    def __call__(self, argv, timeout=None, env=None):
        self.calls.append(list(argv))
        self.envs.append(env)
        joined = " ".join(argv)
        for needle, result in self.mapping.items():
            if needle in joined:
                return _as_result(result)
        return _as_result(self.default)


def _as_result(value):
    if isinstance(value, ih.RunResult):
        return value
    rc, out, err = value
    return ih.RunResult(returncode=rc, stdout=out, stderr=err)


# --- host detection ----------------------------------------------------------


@pytest.mark.parametrize(
    "remote, expected",
    [
        ("git@github.com:fxmartin/repo.git", ih.GITHUB),
        ("https://github.com/fxmartin/repo.git", ih.GITHUB),
        ("ssh://git@github.com/fxmartin/repo.git", ih.GITHUB),
        ("git@gitlab.com:group/sub/repo.git", ih.GITLAB),
        ("https://gitlab.example.com/group/repo.git", ih.GITLAB),
        ("https://gitlab.corp.internal/team/repo", ih.GITLAB),
        ("git@bitbucket.org:team/repo.git", None),
        ("", None),
        ("not-a-url", None),
    ],
)
def test_host_from_remote(remote, expected) -> None:
    assert ih.host_from_remote(remote) is expected


@pytest.mark.parametrize(
    "remote,expected",
    [
        # http(s): user and password are both credential slots (a PAT can be either).
        ("https://oauth2:glpat-SECRET@gitlab.com/root/x.git", "https://gitlab.com/root/x.git"),
        ("https://ghp_SECRET@github.com/fx/r.git", "https://github.com/fx/r.git"),
        ("http://u:p@gitlab.test:8080/root/x.git", "http://gitlab.test:8080/root/x.git"),
        # ssh: the login user is needed to clone and is no secret; a password is dropped.
        ("ssh://git:SECRET@gitlab.com:2222/root/x.git", "ssh://git@gitlab.com:2222/root/x.git"),
        ("ssh://git@github.com/fx/r.git", "ssh://git@github.com/fx/r.git"),
        # Nothing to strip: scp-like, plain URL, local path.
        ("git@github.com:fx/r.git", "git@github.com:fx/r.git"),
        ("http://gitlab.test/root/x.git", "http://gitlab.test/root/x.git"),
        ("/srv/git/x.git", "/srv/git/x.git"),
    ],
)
def test_strip_remote_credentials(remote, expected) -> None:
    assert ih.strip_remote_credentials(remote) == expected


def test_detect_host_reads_origin(monkeypatch) -> None:
    monkeypatch.setattr(ih, "_remote_url", lambda root: "git@github.com:fx/r.git")
    assert ih.detect_host(".") == ih.GITHUB


def test_detect_host_no_remote(monkeypatch) -> None:
    monkeypatch.setattr(ih, "_remote_url", lambda root: None)
    assert ih.detect_host(".") is None


# --- host resolution + fail-fast --------------------------------------------


def test_resolve_host_override_wins(monkeypatch) -> None:
    monkeypatch.setattr(ih, "_remote_url", lambda root: "git@github.com:fx/r.git")
    # An explicit override beats the auto-detected GitHub remote.
    assert ih.resolve_host(".", override="gitlab") == ih.GITLAB


def test_resolve_host_auto_detect(monkeypatch) -> None:
    monkeypatch.setattr(ih, "_remote_url", lambda root: "git@gitlab.com:g/r.git")
    assert ih.resolve_host(".") == ih.GITLAB


def test_resolve_host_unknown_fails_fast(monkeypatch) -> None:
    monkeypatch.setattr(ih, "_remote_url", lambda root: "git@bitbucket.org:g/r.git")
    with pytest.raises(ih.IssueHostError) as exc:
        ih.resolve_host(".")
    assert "could not determine" in str(exc.value).lower()


def test_resolve_host_unsupported_override_fails_fast() -> None:
    with pytest.raises(ih.IssueHostError) as exc:
        ih.resolve_host(".", override="bitbucket")
    assert "unsupported" in str(exc.value).lower()


# --- adapter selection -------------------------------------------------------


def test_get_adapter_github() -> None:
    a = ih.get_adapter(ih.GITHUB)
    assert isinstance(a, ih.GitHubAdapter)
    assert a.host == ih.GITHUB and a.cli == "gh"


def test_get_adapter_gitlab() -> None:
    a = ih.get_adapter(ih.GITLAB)
    assert isinstance(a, ih.GitLabAdapter)
    assert a.host == ih.GITLAB and a.cli == "glab"


def test_get_adapter_unknown_raises() -> None:
    with pytest.raises(ih.IssueHostError):
        ih.get_adapter("bitbucket")


# --- close keyword (host-correct form) --------------------------------------


def test_close_keyword_github() -> None:
    assert ih.get_adapter(ih.GITHUB).close_keyword("42") == "Closes #42"


def test_close_keyword_gitlab() -> None:
    # GitLab MRs accept the same `Closes #N` form for issues in the same project.
    assert ih.get_adapter(ih.GITLAB).close_keyword("42") == "Closes #42"


def test_close_keyword_accepts_issue() -> None:
    issue = ih.Issue(host=ih.GITHUB, ref="7")
    assert ih.get_adapter(ih.GITHUB).close_keyword(issue) == "Closes #7"


# --- GitHub adapter: every verb ---------------------------------------------


def test_github_whoami() -> None:
    runner = FakeRunner({"api user": (0, "octocat\n", "")})
    assert ih.GitHubAdapter(runner=runner).whoami() == "octocat"
    assert runner.calls[-1] == ["gh", "api", "user", "--jq", ".login"]


def test_github_issue_create() -> None:
    runner = FakeRunner({"issue create": (0, "https://github.com/fx/r/issues/123\n", "")})
    issue = ih.GitHubAdapter(runner=runner).issue_create(
        title="Story 22.2-001", body="spec", labels=["story", "epic:22"], assignee="fx"
    )
    assert issue.ref == "123"
    assert issue.host == ih.GITHUB
    assert issue.url == "https://github.com/fx/r/issues/123"
    argv = runner.calls[-1]
    assert argv[:3] == ["gh", "issue", "create"]
    assert "--title" in argv and "Story 22.2-001" in argv
    assert "--body" in argv and "spec" in argv
    assert argv.count("--label") == 2
    assert "story" in argv and "epic:22" in argv
    assert "--assignee" in argv and "fx" in argv


def test_github_issue_update() -> None:
    runner = FakeRunner({"issue edit": (0, "https://github.com/fx/r/issues/9\n", "")})
    issue = ih.GitHubAdapter(runner=runner).issue_update(
        "9", title="new", body="newbody", labels=["points:5"]
    )
    assert issue.ref == "9"
    argv = runner.calls[-1]
    assert argv[:4] == ["gh", "issue", "edit", "9"]
    assert "--title" in argv and "--body" in argv
    assert "--add-label" in argv and "points:5" in argv


def test_github_issue_assign() -> None:
    runner = FakeRunner({"issue edit": (0, "", "")})
    ih.GitHubAdapter(runner=runner).issue_assign("9", "alice")
    assert runner.calls[-1] == ["gh", "issue", "edit", "9", "--add-assignee", "alice"]


def test_github_user_exists_true() -> None:
    runner = FakeRunner({"api users/": (0, '{"login": "alice"}', "")})
    assert ih.GitHubAdapter(runner=runner).user_exists("alice") is True
    assert runner.calls[-1] == ["gh", "api", "users/alice"]


def test_github_user_exists_false_on_404() -> None:
    # `gh api users/<login>` exits non-zero (404) for an unknown account.
    runner = FakeRunner({"api users/": (1, "", "Not Found (HTTP 404)")})
    assert ih.GitHubAdapter(runner=runner).user_exists("ghost") is False


def test_github_issue_close() -> None:
    runner = FakeRunner({"issue close": (0, "", "")})
    issue = ih.GitHubAdapter(runner=runner).issue_close("9")
    assert issue.ref == "9" and issue.state == "closed"
    assert runner.calls[-1] == ["gh", "issue", "close", "9"]


def test_github_issue_find_matches_marker() -> None:
    marker = "<!-- sdlc-story: 22.2-001 -->"
    payload = json.dumps(
        [
            {"number": 5, "url": "u5", "title": "other", "state": "OPEN",
             "body": "nothing here", "assignees": []},
            {"number": 7, "url": "u7", "title": "the one", "state": "OPEN",
             "body": f"head\n{marker}\ntail", "assignees": [{"login": "fx"}]},
        ]
    )
    runner = FakeRunner({"issue list": (0, payload, "")})
    issue = ih.GitHubAdapter(runner=runner).issue_find(marker)
    assert issue is not None
    assert issue.ref == "7"
    assert issue.state == "open"
    assert issue.assignees == ("fx",)


def test_github_issue_find_no_match_returns_none() -> None:
    runner = FakeRunner({"issue list": (0, "[]", "")})
    assert ih.GitHubAdapter(runner=runner).issue_find("<!-- sdlc-story: x -->") is None


# --- GitLab adapter: every verb ---------------------------------------------


def test_gitlab_whoami() -> None:
    # `glab api` has no `--jq` flag (unlike `gh api`), so the adapter must
    # request the raw JSON and extract the username itself.
    runner = FakeRunner({"api user": (0, '{"id": 1, "username": "rootuser"}\n', "")})
    assert ih.GitLabAdapter(runner=runner).whoami() == "rootuser"
    assert runner.calls[-1] == ["glab", "api", "user"]


def test_gitlab_issue_create() -> None:
    runner = FakeRunner({"issue create": (0, "https://gitlab.com/g/r/-/issues/5\n", "")})
    issue = ih.GitLabAdapter(runner=runner).issue_create(
        title="t", body="d", labels=["story"], assignee="fx"
    )
    assert issue.ref == "5"
    assert issue.host == ih.GITLAB
    argv = runner.calls[-1]
    assert argv[:3] == ["glab", "issue", "create"]
    assert "--title" in argv and "--description" in argv
    assert "--yes" in argv
    assert "--label" in argv and "story" in argv
    assert "--assignee" in argv and "fx" in argv


def test_gitlab_issue_create_accepts_work_item_url() -> None:
    """GitLab now returns work-item URLs for issues; the iid still has to parse.

    `glab issue create` against a modern GitLab (confirmed on 19.2.1) prints
    `.../-/work_items/<iid>` rather than `.../-/issues/<iid>`. The issue is created either
    way, so failing to parse the ref strands a real issue with no inventory mapping.
    """
    runner = FakeRunner(
        {"issue create": (0, "http://gitlab.test/root/llmbench/-/work_items/1\n", "")}
    )
    issue = ih.GitLabAdapter(runner=runner).issue_create(
        title="t", body="d", labels=["story"], assignee="fx"
    )
    assert issue.ref == "1"
    assert issue.host == ih.GITLAB


@pytest.mark.parametrize(
    "url, expected",
    [
        ("https://github.com/fx/r/issues/9", "9"),
        ("https://gitlab.com/g/r/-/issues/5", "5"),
        ("http://gitlab.test/root/llmbench/-/work_items/1", "1"),
        ("https://gitlab.corp.internal/team/r/-/work_items/88", "88"),
        ("https://github.com/fx/r/pull/123", None),  # a CR, not an issue
        ("no url at all", None),
    ],
)
def test_issue_ref_from_url(url, expected) -> None:
    assert ih._ref_from_url(url) == expected


def test_gitlab_issue_update() -> None:
    runner = FakeRunner({"issue update": (0, "", "")})
    ih.GitLabAdapter(runner=runner).issue_update("5", title="t", body="d", labels=["risk:high"])
    argv = runner.calls[-1]
    assert argv[:4] == ["glab", "issue", "update", "5"]
    assert "--title" in argv and "--description" in argv
    assert "--label" in argv and "risk:high" in argv


def test_gitlab_issue_assign() -> None:
    runner = FakeRunner({"issue update": (0, "", "")})
    ih.GitLabAdapter(runner=runner).issue_assign("5", "alice")
    assert runner.calls[-1] == ["glab", "issue", "update", "5", "--assignee", "alice"]


def test_gitlab_user_exists_true() -> None:
    # `glab api users?username=<u>` returns a non-empty array for a real account.
    runner = FakeRunner({"users?username=": (0, '[{"username": "alice"}]', "")})
    assert ih.GitLabAdapter(runner=runner).user_exists("alice") is True
    assert runner.calls[-1] == ["glab", "api", "users?username=alice"]


def test_gitlab_user_exists_false_on_empty_array() -> None:
    runner = FakeRunner({"users?username=": (0, "[]", "")})
    assert ih.GitLabAdapter(runner=runner).user_exists("ghost") is False


def test_gitlab_user_exists_false_on_error() -> None:
    runner = FakeRunner({"users?username=": (1, "", "boom")})
    assert ih.GitLabAdapter(runner=runner).user_exists("x") is False


def test_gitlab_issue_close() -> None:
    runner = FakeRunner({"issue close": (0, "", "")})
    issue = ih.GitLabAdapter(runner=runner).issue_close("5")
    assert issue.ref == "5" and issue.state == "closed"
    assert runner.calls[-1] == ["glab", "issue", "close", "5"]


def test_gitlab_issue_find_matches_marker() -> None:
    marker = "<!-- sdlc-story: 22.2-001 -->"
    payload = json.dumps(
        [
            {"iid": 3, "web_url": "u3", "title": "no", "state": "opened",
             "description": "blah", "assignees": []},
            {"iid": 8, "web_url": "u8", "title": "yes", "state": "opened",
             "description": f"x {marker} y", "assignees": [{"username": "fx"}]},
        ]
    )
    runner = FakeRunner({"issue list": (0, payload, "")})
    issue = ih.GitLabAdapter(runner=runner).issue_find(marker)
    assert issue is not None
    assert issue.ref == "8"
    assert issue.state == "open"
    assert issue.assignees == ("fx",)


# --- issue_view: reconcile read path (body + labels + assignees) ------------
# Story 22.4-001: the reconcile reads the live issue to push only the managed
# block and to pull human labels/assignee. issue_view must populate body and
# labels (which the other verbs leave empty) off each host's JSON shape.


def test_github_issue_view_populates_body_and_labels() -> None:
    payload = json.dumps(
        {
            "number": 42,
            "url": "https://github.com/fx/r/issues/42",
            "title": "Story 22.4-001",
            "state": "OPEN",
            "body": "head\n<!-- sdlc-story: 22.4-001 -->\ntail",
            "labels": [{"name": "story"}, {"name": "wontfix"}],
            "assignees": [{"login": "fx"}],
        }
    )
    runner = FakeRunner({"issue view": (0, payload, "")})
    issue = ih.GitHubAdapter(runner=runner).issue_view("42")
    assert issue.host == ih.GITHUB
    assert issue.ref == "42"
    assert issue.url == "https://github.com/fx/r/issues/42"
    assert issue.state == "open"
    assert issue.body == "head\n<!-- sdlc-story: 22.4-001 -->\ntail"
    assert issue.labels == ("story", "wontfix")
    assert issue.assignees == ("fx",)
    argv = runner.calls[-1]
    assert argv[:4] == ["gh", "issue", "view", "42"]
    assert "--json" in argv
    assert "number,url,title,state,body,labels,assignees,comments" in argv


def test_github_issue_view_accepts_issue_ref() -> None:
    payload = json.dumps({"number": 7, "url": "u7", "state": "OPEN",
                          "body": "b", "labels": [], "assignees": []})
    runner = FakeRunner({"issue view": (0, payload, "")})
    issue = ih.Issue(host=ih.GITHUB, ref="7")
    out = ih.GitHubAdapter(runner=runner).issue_view(issue)
    assert out.ref == "7"
    assert runner.calls[-1][:4] == ["gh", "issue", "view", "7"]


def test_github_issue_view_falls_back_to_ref_when_number_missing() -> None:
    # No usable number in the payload → ref falls back to the requested ref.
    payload = json.dumps({"url": "u", "state": "OPEN", "body": "b",
                          "labels": [], "assignees": []})
    runner = FakeRunner({"issue view": (0, payload, "")})
    assert ih.GitHubAdapter(runner=runner).issue_view("99").ref == "99"


def test_github_issue_view_empty_raises() -> None:
    runner = FakeRunner({"issue view": (0, "", "")})
    with pytest.raises(ih.IssueHostError) as exc:
        ih.GitHubAdapter(runner=runner).issue_view("13")
    assert "no issue" in str(exc.value).lower()


def test_gitlab_issue_view_populates_body_and_labels() -> None:
    payload = json.dumps(
        {
            "iid": 8,
            "web_url": "https://gitlab.com/g/r/-/issues/8",
            "title": "Story 22.4-001",
            "state": "opened",
            "description": "x\n<!-- sdlc-story: 22.4-001 -->\ny",
            "labels": ["story", "blocked"],
            "assignees": [{"username": "fx"}],
        }
    )
    runner = FakeRunner({"issue view": (0, payload, "")})
    issue = ih.GitLabAdapter(runner=runner).issue_view("8")
    assert issue.host == ih.GITLAB
    assert issue.ref == "8"
    assert issue.url == "https://gitlab.com/g/r/-/issues/8"
    assert issue.state == "open"
    # GitLab maps `description` → body and yields plain-string labels.
    assert issue.body == "x\n<!-- sdlc-story: 22.4-001 -->\ny"
    assert issue.labels == ("story", "blocked")
    assert issue.assignees == ("fx",)
    argv = runner.calls[0]
    assert argv[:4] == ["glab", "issue", "view", "8"]
    assert "--output" in argv and "json" in argv


def test_gitlab_issue_view_falls_back_to_ref_when_iid_missing() -> None:
    payload = json.dumps({"web_url": "u", "state": "opened", "description": "b",
                          "labels": [], "assignees": []})
    runner = FakeRunner({"issue view": (0, payload, "")})
    assert ih.GitLabAdapter(runner=runner).issue_view("55").ref == "55"


def test_gitlab_issue_view_empty_raises() -> None:
    runner = FakeRunner({"issue view": (0, "", "")})
    with pytest.raises(ih.IssueHostError) as exc:
        ih.GitLabAdapter(runner=runner).issue_view("21")
    assert "no issue" in str(exc.value).lower()


# --- unauthenticated / failure fail-fast ------------------------------------


def test_ensure_ready_unauth_fails_fast_github() -> None:
    runner = FakeRunner({"auth status": (1, "", "not logged in")})
    with pytest.raises(ih.IssueHostError) as exc:
        ih.GitHubAdapter(runner=runner).ensure_ready()
    msg = str(exc.value).lower()
    assert "github" in msg and "auth" in msg


def test_ensure_ready_unauth_fails_fast_gitlab() -> None:
    runner = FakeRunner({"auth status": (1, "", "not logged in")})
    with pytest.raises(ih.IssueHostError) as exc:
        ih.GitLabAdapter(runner=runner).ensure_ready()
    msg = str(exc.value).lower()
    assert "gitlab" in msg and "auth" in msg


def test_ensure_ready_ok_returns_login() -> None:
    runner = FakeRunner({"auth status": (0, "", ""), "api user": (0, "fx\n", "")})
    assert ih.GitHubAdapter(runner=runner).ensure_ready() == "fx"


def test_nonzero_call_raises_with_stderr() -> None:
    runner = FakeRunner({"issue close": (1, "", "issue not found")})
    with pytest.raises(ih.IssueHostError) as exc:
        ih.GitHubAdapter(runner=runner).issue_close("999")
    assert "issue not found" in str(exc.value)


def test_missing_cli_raises(monkeypatch) -> None:
    # The default subprocess runner raises a clean IssueHostError if the CLI is absent.
    def boom(argv, timeout=None):
        raise FileNotFoundError(argv[0])

    a = ih.GitHubAdapter(runner=boom)
    with pytest.raises(ih.IssueHostError):
        a.whoami()


# --- issue_create with no parseable URL fails fast --------------------------


def test_github_issue_create_no_url_raises() -> None:
    runner = FakeRunner({"issue create": (0, "no url here\n", "")})
    with pytest.raises(ih.IssueHostError) as exc:
        ih.GitHubAdapter(runner=runner).issue_create(title="t", body="b")
    assert "no issue URL" in str(exc.value)


def test_gitlab_issue_create_no_url_raises() -> None:
    runner = FakeRunner({"issue create": (0, "", "")})
    with pytest.raises(ih.IssueHostError) as exc:
        ih.GitLabAdapter(runner=runner).issue_create(title="t", body="b")
    assert "no issue URL" in str(exc.value)


def test_gitlab_issue_find_no_match_returns_none() -> None:
    payload = json.dumps(
        [{"iid": 1, "web_url": "u", "title": "x", "state": "opened",
          "description": "unrelated", "assignees": []}]
    )
    runner = FakeRunner({"issue list": (0, payload, "")})
    assert ih.GitLabAdapter(runner=runner).issue_find("<!-- sdlc-story: z -->") is None


# --- shared parsing / state-normalisation helpers ----------------------------


@pytest.mark.parametrize("stdout", ["", None, "not json{", "{\"not\": \"a list\"}"])
def test_parse_json_array_bad_input_returns_empty(stdout) -> None:
    assert ih._parse_json_array(stdout) == []


def test_parse_json_array_valid_list() -> None:
    assert ih._parse_json_array('[{"a": 1}]') == [{"a": 1}]


@pytest.mark.parametrize("stdout", ["", None, "not json{", "[1, 2, 3]"])
def test_parse_json_object_bad_input_returns_empty(stdout) -> None:
    # Empty/garbage, and a JSON array (not an object) all collapse to {}.
    assert ih._parse_json_object(stdout) == {}


def test_parse_json_object_valid_object() -> None:
    assert ih._parse_json_object('{"number": 9, "state": "OPEN"}') == {
        "number": 9,
        "state": "OPEN",
    }


@pytest.mark.parametrize(
    "labels, expected",
    [
        # GitHub shape: list of objects keyed by name.
        ([{"name": "story"}, {"name": "wontfix"}], ("story", "wontfix")),
        # GitLab shape: list of plain strings.
        (["story", "blocked"], ("story", "blocked")),
        # Mixed + malformed entries are skipped, valid ones survive in order.
        (["a", {"name": "b"}, {"noname": "x"}, 7, {"name": 5}], ("a", "b")),
        ([], ()),
        # Non-list (None / object) → empty tuple.
        (None, ()),
        ({"name": "x"}, ()),
    ],
)
def test_label_names_normalises_both_host_shapes(labels, expected) -> None:
    assert ih._label_names(labels) == expected


@pytest.mark.parametrize(
    "raw, expected",
    [
        (None, None),
        ("", None),
        ("OPEN", "open"),
        ("opened", "open"),
        ("CLOSED", "closed"),
        ("closed", "closed"),
        ("close", "closed"),
        ("weird", "weird"),
    ],
)
def test_norm_state(raw, expected) -> None:
    assert ih._norm_state(raw) == expected


# --- the default subprocess runner + remote reader (live, no host CLI) -------


def test_default_runner_runs_a_real_command() -> None:
    result = ih._default_runner(["printf", "hi"])
    assert result.returncode == 0
    assert result.stdout == "hi"


def test_default_runner_missing_binary_raises() -> None:
    with pytest.raises(ih.IssueHostError) as exc:
        ih._default_runner(["sdlc-no-such-binary-xyz"])
    assert "not found on PATH" in str(exc.value)


def test_default_runner_os_error_raises(monkeypatch) -> None:
    def boom(*a, **k):
        raise OSError("exec format error")

    monkeypatch.setattr(ih.subprocess, "run", boom)
    with pytest.raises(ih.IssueHostError) as exc:
        ih._default_runner(["whatever"])
    assert "invocation failed" in str(exc.value)


def test_remote_url_reads_origin(tmp_path) -> None:
    import subprocess as sp

    sp.run(["git", "init", "-q", str(tmp_path)], check=True)
    sp.run(["git", "-C", str(tmp_path), "remote", "add", "origin",
            "git@github.com:fx/r.git"], check=True)
    assert ih._remote_url(tmp_path) == "git@github.com:fx/r.git"


def test_remote_url_no_remote_returns_none(tmp_path) -> None:
    import subprocess as sp

    sp.run(["git", "init", "-q", str(tmp_path)], check=True)
    # No origin configured → non-zero git exit → None.
    assert ih._remote_url(tmp_path) is None


def test_remote_url_git_failure_returns_none(monkeypatch) -> None:
    def boom(*a, **k):
        raise OSError("git missing")

    monkeypatch.setattr(ih.subprocess, "run", boom)
    assert ih._remote_url(".") is None


# --- issue_comment + status-label removal (Story 22.4-002) -------------------


def test_github_issue_comment() -> None:
    runner = FakeRunner({"issue comment": (0, "", "")})
    ih.GitHubAdapter(runner=runner).issue_comment("9", "status: building")
    assert runner.calls[-1] == ["gh", "issue", "comment", "9", "--body", "status: building"]


def test_gitlab_issue_comment() -> None:
    runner = FakeRunner({"issue note": (0, "", "")})
    ih.GitLabAdapter(runner=runner).issue_comment("5", "status: building")
    assert runner.calls[-1] == ["glab", "issue", "note", "5", "--message", "status: building"]


def test_github_issue_comment_accepts_issue_object() -> None:
    runner = FakeRunner({"issue comment": (0, "", "")})
    issue = ih.Issue(host=ih.GITHUB, ref="11")
    ih.GitHubAdapter(runner=runner).issue_comment(issue, "hi")
    assert runner.calls[-1][:4] == ["gh", "issue", "comment", "11"]


def test_github_issue_update_removes_labels() -> None:
    runner = FakeRunner({"issue edit": (0, "https://github.com/fx/r/issues/9\n", "")})
    ih.GitHubAdapter(runner=runner).issue_update(
        "9", labels=["status:building"], remove_labels=["status:in-review", "status:merging"],
    )
    argv = runner.calls[-1]
    assert "--add-label" in argv and "status:building" in argv
    assert argv.count("--remove-label") == 2
    assert "status:in-review" in argv and "status:merging" in argv


def test_gitlab_issue_update_unlabels() -> None:
    runner = FakeRunner({"issue update": (0, "", "")})
    ih.GitLabAdapter(runner=runner).issue_update(
        "5", labels=["status:building"], remove_labels=["status:in-review"],
    )
    argv = runner.calls[-1]
    assert "--label" in argv and "status:building" in argv
    assert "--unlabel" in argv and "status:in-review" in argv


# --- ensure_labels: provision the taxonomy (Story 22.3-001 label gap) ---------


def test_github_ensure_labels_creates_each_idempotently():
    runner = FakeRunner()
    ih.GitHubAdapter(runner=runner).ensure_labels(["story", "epic:22", "risk:high"])
    creates = [c for c in runner.calls if c[:3] == ["gh", "label", "create"]]
    assert [c[3] for c in creates] == ["story", "epic:22", "risk:high"]
    # every create is idempotent (create-or-update) and carries a colour
    for c in creates:
        assert "--force" in c
        assert "--color" in c


def test_github_ensure_labels_dedupes_preserving_order():
    runner = FakeRunner()
    ih.GitHubAdapter(runner=runner).ensure_labels(["story", "story", "epic:22"])
    names = [c[3] for c in runner.calls if c[:3] == ["gh", "label", "create"]]
    assert names == ["story", "epic:22"]  # the duplicate `story` collapsed


def test_gitlab_ensure_labels_creates_each():
    runner = FakeRunner()
    ih.GitLabAdapter(runner=runner).ensure_labels(["story", "points:3"])
    creates = [c for c in runner.calls if c[:3] == ["glab", "label", "create"]]
    assert len(creates) == 2
    assert "--name" in creates[0] and "story" in creates[0]
    assert any(a.startswith("#") for a in creates[0])  # colour passed with leading '#'


def test_gitlab_ensure_labels_tolerates_already_exists():
    # glab errors when the label exists; that one case must be an idempotent no-op.
    runner = FakeRunner(mapping={"label create": (1, "", "label already been taken")})
    ih.GitLabAdapter(runner=runner).ensure_labels(["story"])  # must not raise


def test_gitlab_ensure_labels_raises_on_other_failure():
    runner = FakeRunner(mapping={"label create": (1, "", "401 unauthorized")})
    with pytest.raises(ih.IssueHostError):
        ih.GitLabAdapter(runner=runner).ensure_labels(["story"])


def test_label_color_is_categorised():
    assert ih._label_color("story") == "5319e7"
    assert ih._label_color("epic:22") == "0e8a16"
    assert ih._label_color("feature:22.1") == "1d76db"
    assert ih._label_color("points:3") == "fbca04"
    assert ih._label_color("risk:high") == "d93f0b"
    assert ih._label_color("risk:low") == "c2e0c6"
    # Story 23.5-001: the high-risk gate's maintainer-approval signal gets its
    # own green colour — distinct from the `risk:` family — so it reads as an
    # approval on the board (the sole approval path on GitLab Free/Core).
    assert ih._label_color("risk-approved") == "0e8a16"
    assert ih._label_color("anything-else") == "ededed"


def test_repo_runner_invokes_the_host_cli_inside_the_repo(tmp_path, monkeypatch) -> None:
    """`gh`/`glab` resolve the repo from cwd, so a multi-repo poller must set it."""
    seen: dict = {}

    class Completed:
        returncode = 0
        stdout = "{}"
        stderr = ""

    def fake_run(argv, **kwargs):
        seen["argv"] = argv
        seen["cwd"] = kwargs.get("cwd")
        return Completed()

    monkeypatch.setattr(ih.subprocess, "run", fake_run)

    result = ih.repo_runner(tmp_path)(["gh", "pr", "view", "1"])

    assert result.returncode == 0
    assert seen["cwd"] == str(tmp_path)
    assert seen["argv"] == ["gh", "pr", "view", "1"]


def test_default_runner_no_env_override_passes_none(monkeypatch) -> None:
    seen: dict = {}

    class Completed:
        returncode = 0
        stdout = ""
        stderr = ""

    def fake_run(argv, **kwargs):
        seen.update(kwargs)
        return Completed()

    monkeypatch.setattr(ih.subprocess, "run", fake_run)
    ih._default_runner(["gh", "pr", "view", "1"])
    assert seen["env"] is None


def test_default_runner_env_override_merges_onto_os_environ(monkeypatch) -> None:
    seen: dict = {}

    class Completed:
        returncode = 0
        stdout = ""
        stderr = ""

    def fake_run(argv, **kwargs):
        seen.update(kwargs)
        return Completed()

    monkeypatch.setattr(ih.subprocess, "run", fake_run)
    monkeypatch.setenv("SOME_EXISTING_VAR", "keep-me")
    ih._default_runner(["glab", "mr", "view", "1"], env={"GITLAB_HOST": "http://127.0.0.1:8080"})
    assert seen["env"]["GITLAB_HOST"] == "http://127.0.0.1:8080"
    assert seen["env"]["SOME_EXISTING_VAR"] == "keep-me"


def test_repo_runner_threads_env_alongside_cwd(monkeypatch, tmp_path) -> None:
    seen: dict = {}

    class Completed:
        returncode = 0
        stdout = ""
        stderr = ""

    def fake_run(argv, **kwargs):
        seen.update(kwargs)
        return Completed()

    monkeypatch.setattr(ih.subprocess, "run", fake_run)
    ih.repo_runner(tmp_path)(
        ["glab", "mr", "view", "1"], env={"GITLAB_HOST": "http://127.0.0.1:8080"}
    )
    assert seen["cwd"] == str(tmp_path)
    assert seen["env"]["GITLAB_HOST"] == "http://127.0.0.1:8080"


# --- `.sdlc-forge.yaml` declaration (Story 30.1-001) -------------------------


def test_load_repo_forge_declaration_missing_file_returns_none(tmp_path) -> None:
    path = tmp_path / ih.FORGE_OVERRIDE_FILENAME
    assert ih.load_repo_forge_declaration(override_path=path) is None


def test_load_repo_forge_declaration_blank_text_returns_none() -> None:
    assert ih.load_repo_forge_declaration(override_text="") is None
    assert ih.load_repo_forge_declaration(override_text="   \n") is None


def test_load_repo_forge_declaration_parses_forge_and_instance_url() -> None:
    decl = ih.load_repo_forge_declaration(
        override_text="forge: gitlab\ngitlab_url: http://127.0.0.1:8080\n"
    )
    assert decl == ih.ForgeDeclaration(forge=ih.GITLAB, instance_url="http://127.0.0.1:8080")


def test_load_repo_forge_declaration_forge_only_has_no_instance_url() -> None:
    decl = ih.load_repo_forge_declaration(override_text="forge: github\n")
    assert decl == ih.ForgeDeclaration(forge=ih.GITHUB, instance_url=None)


def test_load_repo_forge_declaration_is_case_and_whitespace_insensitive() -> None:
    decl = ih.load_repo_forge_declaration(override_text="forge: '  GitLab  '\n")
    assert decl.forge == ih.GITLAB


def test_load_repo_forge_declaration_reads_from_path(tmp_path) -> None:
    path = tmp_path / ih.FORGE_OVERRIDE_FILENAME
    path.write_text("forge: gitlab\ngitlab_url: http://127.0.0.1:8080\n")
    decl = ih.load_repo_forge_declaration(override_path=path)
    assert decl.forge == ih.GITLAB
    assert decl.instance_url == "http://127.0.0.1:8080"


def test_load_repo_forge_declaration_bad_yaml_raises() -> None:
    with pytest.raises(ih.IssueHostError, match="not valid YAML"):
        ih.load_repo_forge_declaration(override_text="forge: [gitlab\n")


def test_load_repo_forge_declaration_non_mapping_raises() -> None:
    with pytest.raises(ih.IssueHostError, match="mapping"):
        ih.load_repo_forge_declaration(override_text="- gitlab\n")


def test_load_repo_forge_declaration_missing_forge_key_raises() -> None:
    with pytest.raises(ih.IssueHostError, match="'forge'"):
        ih.load_repo_forge_declaration(override_text="gitlab_url: http://127.0.0.1:8080\n")


def test_load_repo_forge_declaration_empty_forge_raises() -> None:
    with pytest.raises(ih.IssueHostError, match="'forge'"):
        ih.load_repo_forge_declaration(override_text="forge: ''\n")


def test_load_repo_forge_declaration_unsupported_forge_raises() -> None:
    with pytest.raises(ih.IssueHostError, match="unsupported forge"):
        ih.load_repo_forge_declaration(override_text="forge: bitbucket\n")


def test_load_repo_forge_declaration_malformed_url_raises() -> None:
    with pytest.raises(ih.IssueHostError, match="not a valid URL"):
        ih.load_repo_forge_declaration(override_text="forge: gitlab\ngitlab_url: not-a-url\n")


def test_load_repo_forge_declaration_empty_url_raises() -> None:
    with pytest.raises(ih.IssueHostError, match="non-empty URL"):
        ih.load_repo_forge_declaration(override_text="forge: gitlab\ngitlab_url: ''\n")


def test_load_repo_forge_declaration_non_string_url_raises() -> None:
    with pytest.raises(ih.IssueHostError, match="non-empty URL"):
        ih.load_repo_forge_declaration(override_text="forge: gitlab\ngitlab_url: 8080\n")


def test_load_repo_forge_declaration_non_utf8_file_raises_issue_host_error(tmp_path) -> None:
    """Story 30.1-001 AC3: every caller catches :class:`IssueHostError` only, so a
    UTF-16 save must not escape the fail-fast guards as a raw UnicodeDecodeError."""
    path = tmp_path / ih.FORGE_OVERRIDE_FILENAME
    path.write_bytes("forge: gitlab\n".encode("utf-16"))
    with pytest.raises(ih.IssueHostError, match="could not be read as UTF-8"):
        ih.load_repo_forge_declaration(override_path=path)


def test_load_repo_forge_declaration_unreadable_file_raises_issue_host_error(
    tmp_path, monkeypatch
) -> None:
    path = tmp_path / ih.FORGE_OVERRIDE_FILENAME
    path.write_text("forge: gitlab\n")

    def boom(self, *a, **kw):
        raise OSError("EIO")

    monkeypatch.setattr(ih.Path, "read_text", boom)
    with pytest.raises(ih.IssueHostError, match="could not be read as UTF-8"):
        ih.load_repo_forge_declaration(override_path=path)


def test_load_repo_forge_declaration_utf8_bom_is_accepted(tmp_path) -> None:
    path = tmp_path / ih.FORGE_OVERRIDE_FILENAME
    path.write_bytes("forge: gitlab\n".encode("utf-8-sig"))
    assert ih.load_repo_forge_declaration(override_path=path).forge == ih.GITLAB


# --- resolve_forge precedence (Story 30.1-001) -------------------------------


def test_resolve_forge_no_file_falls_back_to_auto_detect(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(ih, "_remote_url", lambda root: "git@github.com:fx/r.git")
    resolution = ih.resolve_forge(tmp_path)
    assert resolution == ih.ForgeResolution(
        host=ih.GITHUB, instance_url=None, source="auto-detect"
    )


def test_resolve_forge_declaration_wins_over_ambiguous_remote(tmp_path, monkeypatch) -> None:
    (tmp_path / ih.FORGE_OVERRIDE_FILENAME).write_text(
        "forge: gitlab\ngitlab_url: http://127.0.0.1:8080\n"
    )
    # An origin the hostname heuristic cannot classify would otherwise fail.
    monkeypatch.setattr(ih, "_remote_url", lambda root: "git@bitbucket.org:g/r.git")
    resolution = ih.resolve_forge(tmp_path)
    assert resolution == ih.ForgeResolution(
        host=ih.GITLAB, instance_url="http://127.0.0.1:8080", source="declaration"
    )


def test_resolve_forge_override_wins_over_declaration(tmp_path) -> None:
    (tmp_path / ih.FORGE_OVERRIDE_FILENAME).write_text(
        "forge: gitlab\ngitlab_url: http://127.0.0.1:8080\n"
    )
    resolution = ih.resolve_forge(tmp_path, override="github")
    assert resolution == ih.ForgeResolution(host=ih.GITHUB, instance_url=None, source="override")


def test_resolve_forge_override_keeps_declared_instance_for_the_same_forge(tmp_path) -> None:
    """Story 30.1-001: an override names the forge *kind*; only the declaration
    ever names an instance. `sdlc build` reaches here with the story
    inventory's recorded host on every mapped story, so dropping the declared
    instance whenever an override is present would point `glab` at gitlab.com
    for exactly the local-forge repos this story exists to support."""
    (tmp_path / ih.FORGE_OVERRIDE_FILENAME).write_text(
        "forge: gitlab\ngitlab_url: http://127.0.0.1:8080\n"
    )
    resolution = ih.resolve_forge(tmp_path, override="gitlab")
    assert resolution == ih.ForgeResolution(
        host=ih.GITLAB, instance_url="http://127.0.0.1:8080", source="override"
    )


def test_resolve_forge_override_for_a_different_forge_drops_the_instance(tmp_path) -> None:
    """A declared GitLab instance must not leak onto an explicitly GitHub run."""
    (tmp_path / ih.FORGE_OVERRIDE_FILENAME).write_text(
        "forge: gitlab\ngitlab_url: http://127.0.0.1:8080\n"
    )
    assert ih.resolve_forge(tmp_path, override="GitHub ") == ih.ForgeResolution(
        host=ih.GITHUB, instance_url=None, source="override"
    )


def test_resolve_forge_unsupported_override_beats_a_malformed_declaration(tmp_path) -> None:
    """The override is validated before the file is read, so an unsupported
    host still reports "unsupported host" rather than the file's error."""
    (tmp_path / ih.FORGE_OVERRIDE_FILENAME).write_text("forge: bitbucket\n")
    with pytest.raises(ih.IssueHostError, match="unsupported host"):
        ih.resolve_forge(tmp_path, override="bitbucket")


def test_resolve_forge_bad_declaration_aborts(tmp_path) -> None:
    (tmp_path / ih.FORGE_OVERRIDE_FILENAME).write_text("forge: bitbucket\n")
    with pytest.raises(ih.IssueHostError, match="unsupported forge"):
        ih.resolve_forge(tmp_path)


def test_resolve_forge_malformed_url_aborts(tmp_path) -> None:
    (tmp_path / ih.FORGE_OVERRIDE_FILENAME).write_text(
        "forge: gitlab\ngitlab_url: not-a-url\n"
    )
    with pytest.raises(ih.IssueHostError, match="not a valid URL"):
        ih.resolve_forge(tmp_path)


def test_resolve_forge_unknown_fails_fast(tmp_path, monkeypatch) -> None:
    monkeypatch.setattr(ih, "_remote_url", lambda root: "git@bitbucket.org:g/r.git")
    with pytest.raises(ih.IssueHostError, match="could not determine"):
        ih.resolve_forge(tmp_path)


def test_resolve_forge_unsupported_override_fails_fast(tmp_path) -> None:
    with pytest.raises(ih.IssueHostError, match="unsupported host"):
        ih.resolve_forge(tmp_path, override="bitbucket")


def test_resolve_forge_unsupported_auto_detected_host_fails_fast(tmp_path, monkeypatch) -> None:
    """Defensive branch: an auto-detected host outside SUPPORTED_HOSTS still
    fails fast with the same "unsupported host" message as an unsupported
    override, even though `detect_host` today only ever returns github/gitlab/None."""
    monkeypatch.setattr(ih, "detect_host", lambda root: "bitbucket")
    with pytest.raises(ih.IssueHostError, match="unsupported host"):
        ih.resolve_forge(tmp_path)


def test_format_forge_preflight_line_no_instance() -> None:
    resolution = ih.ForgeResolution(host=ih.GITHUB, instance_url=None, source="auto-detect")
    assert ih.format_forge_preflight_line(resolution) == "forge routing: github (auto-detect)"


def test_format_forge_preflight_line_with_instance() -> None:
    resolution = ih.ForgeResolution(
        host=ih.GITLAB, instance_url="http://127.0.0.1:8080", source="declaration"
    )
    assert ih.format_forge_preflight_line(resolution) == (
        "forge routing: gitlab instance=http://127.0.0.1:8080 (declaration)"
    )


# --- resolve_host stays byte-identical with no declaration (AC2) -------------


def test_resolve_host_delegates_declaration_first(tmp_path) -> None:
    (tmp_path / ih.FORGE_OVERRIDE_FILENAME).write_text(
        "forge: gitlab\ngitlab_url: http://127.0.0.1:8080\n"
    )
    assert ih.resolve_host(tmp_path) == ih.GITLAB


def test_resolve_host_no_file_is_byte_identical(monkeypatch) -> None:
    monkeypatch.setattr(ih, "_remote_url", lambda root: "git@gitlab.com:g/r.git")
    assert ih.resolve_host(".") == ih.GITLAB


# --- GitLab adapter threads the declared instance URL per invocation (AC5) ---


def test_get_adapter_gitlab_with_instance_url_sets_env() -> None:
    runner = FakeRunner(mapping={"api user": (0, '{"username": "fx"}', "")})
    adapter = ih.get_adapter(ih.GITLAB, runner=runner, instance_url="https://gitlab.corp")
    assert adapter.whoami() == "fx"
    assert runner.envs[-1] == {"GITLAB_HOST": "https://gitlab.corp"}


def test_gitlab_adapter_without_instance_url_passes_no_env() -> None:
    runner = FakeRunner(mapping={"api user": (0, '{"username": "fx"}', "")})
    adapter = ih.GitLabAdapter(runner=runner)
    adapter.whoami()
    assert runner.envs[-1] is None


def test_get_adapter_github_with_instance_url_sets_gh_host() -> None:
    """Story 30.1-001: a declared `github_url:` must reach `gh` too, or the
    dashboard's declared deep links and the adapter's API calls name different
    forges."""
    runner = FakeRunner(mapping={"api user": (0, "fx", "")})
    adapter = ih.get_adapter(
        ih.GITHUB, runner=runner, instance_url="https://github.corp.example.com"
    )
    assert isinstance(adapter, ih.GitHubAdapter)
    assert adapter.instance_url == "https://github.corp.example.com"
    adapter.whoami()
    assert runner.envs[-1] == {"GH_HOST": "github.corp.example.com"}


def test_github_adapter_without_instance_url_passes_no_env() -> None:
    runner = FakeRunner(mapping={"api user": (0, "fx", "")})
    ih.GitHubAdapter(runner=runner).whoami()
    assert runner.envs[-1] is None


def test_github_instance_env_drops_a_url_with_no_host() -> None:
    assert ih.github_instance_env(None) == {}
    assert ih.github_instance_env("not-a-url") == {}


# --- a plaintext GitLab instance needs a private `glab` config (AC5) ---------


def test_gitlab_instance_env_http_adds_config_dir_pinning_api_protocol(monkeypatch) -> None:
    """`glab` discards the URL scheme and forces https for every host but the GDK
    default, so an http instance is only reachable via a config `api_protocol`."""
    monkeypatch.setattr(ih, "_GLAB_HTTP_CONFIG_DIRS", {})
    monkeypatch.delenv("GLAB_CONFIG_DIR", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(Path(tempfile.mkdtemp())))
    env = ih.gitlab_instance_env("http://gitlab.corp:8080")
    assert env["GITLAB_HOST"] == "http://gitlab.corp:8080"
    config = yaml.safe_load(Path(env["GLAB_CONFIG_DIR"], "config.yml").read_text())
    assert config["hosts"]["gitlab.corp:8080"]["api_protocol"] == "http"
    assert config["hosts"]["gitlab.corp:8080"]["api_host"] == "gitlab.corp:8080"


# --- where `glab` keeps the login (Story 35.2-011) ----------------------------


def _glab_login(config_dir: Path, token: str) -> None:
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "config.yml").write_text(f"hosts:\n  gitlab.test:\n    token: {token}\n")


@pytest.fixture
def glab_home(tmp_path, monkeypatch) -> Path:
    """A home with no glab config anywhere, and no env override."""
    monkeypatch.setattr(ih, "_home", lambda: str(tmp_path))
    monkeypatch.delenv("GLAB_CONFIG_DIR", raising=False)
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    return tmp_path


def test_user_glab_entry_is_found_in_the_macos_config_dir(glab_home) -> None:
    """glab's macOS default is ~/Library/Application Support/glab-cli, not ~/.config."""
    _glab_login(glab_home / "Library" / "Application Support" / "glab-cli", "mac-token")
    assert ih._user_glab_host_entry("gitlab.test") == {"token": "mac-token"}


def test_user_glab_entry_prefers_xdg_over_the_macos_dir(glab_home) -> None:
    _glab_login(glab_home / ".config" / "glab-cli", "xdg-token")
    _glab_login(glab_home / "Library" / "Application Support" / "glab-cli", "mac-token")
    assert ih._user_glab_host_entry("gitlab.test")["token"] == "xdg-token"


def test_user_glab_entry_honours_xdg_config_home(glab_home, monkeypatch) -> None:
    _glab_login(glab_home / "xdg" / "glab-cli", "xdg-token")
    _glab_login(glab_home / "Library" / "Application Support" / "glab-cli", "mac-token")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(glab_home / "xdg"))
    assert ih._user_glab_host_entry("gitlab.test")["token"] == "xdg-token"


def test_user_glab_entry_prefers_glab_config_dir_over_everything(glab_home, monkeypatch) -> None:
    _glab_login(glab_home / "explicit", "env-token")
    _glab_login(glab_home / ".config" / "glab-cli", "xdg-token")
    _glab_login(glab_home / "Library" / "Application Support" / "glab-cli", "mac-token")
    monkeypatch.setenv("GLAB_CONFIG_DIR", str(glab_home / "explicit"))
    assert ih._user_glab_host_entry("gitlab.test")["token"] == "env-token"


def test_user_glab_entry_skips_a_dir_without_a_config_file(glab_home, monkeypatch) -> None:
    """The first config *file* that exists wins, not the first directory."""
    (glab_home / "explicit").mkdir()
    monkeypatch.setenv("GLAB_CONFIG_DIR", str(glab_home / "explicit"))
    _glab_login(glab_home / "Library" / "Application Support" / "glab-cli", "mac-token")
    assert ih._user_glab_host_entry("gitlab.test")["token"] == "mac-token"


def test_user_glab_entry_stops_at_the_first_existing_file(glab_home) -> None:
    """A present ~/.config file with no entry for the host is not skipped past."""
    _glab_login(glab_home / ".config" / "glab-cli", "other")
    (glab_home / ".config" / "glab-cli" / "config.yml").write_text("hosts:\n  elsewhere:\n    token: x\n")
    _glab_login(glab_home / "Library" / "Application Support" / "glab-cli", "mac-token")
    assert ih._user_glab_host_entry("gitlab.test") == {}


def test_user_glab_entry_is_empty_without_any_config(glab_home) -> None:
    assert ih._user_glab_host_entry("gitlab.test") == {}


def test_the_suite_never_reads_the_developers_own_glab_login() -> None:
    """conftest's `_no_real_glab_login` keeps every candidate off the real home: on a
    dev Mac, ~/Library/Application Support/glab-cli holds a real gitlab.test token."""
    real_home = Path.home().resolve()
    candidates = [f.resolve() for f in ih._user_glab_config_files()]
    assert candidates
    assert not [f for f in candidates if f.is_relative_to(real_home)]


def test_private_glab_config_carries_the_macos_token(glab_home, monkeypatch) -> None:
    """The controller's private plaintext-GitLab config gets the Mac user's token."""
    monkeypatch.setattr(ih, "_GLAB_HTTP_CONFIG_DIRS", {})
    _glab_login(glab_home / "Library" / "Application Support" / "glab-cli", "mac-token")
    env = ih.gitlab_instance_env("http://gitlab.test")
    config = yaml.safe_load(Path(env["GLAB_CONFIG_DIR"], "config.yml").read_text())
    assert config["hosts"]["gitlab.test"]["token"] == "mac-token"
    assert config["hosts"]["gitlab.test"]["api_protocol"] == "http"


def test_gitlab_instance_env_https_passes_only_gitlab_host(monkeypatch) -> None:
    monkeypatch.setattr(ih, "_GLAB_HTTP_CONFIG_DIRS", {})
    assert ih.gitlab_instance_env("https://gitlab.corp") == {
        "GITLAB_HOST": "https://gitlab.corp"
    }


def test_gitlab_instance_env_without_instance_is_empty() -> None:
    assert ih.gitlab_instance_env(None) == {}
    assert ih.gitlab_instance_env("") == {}


def test_gitlab_instance_env_reuses_one_config_dir_per_instance(monkeypatch) -> None:
    monkeypatch.setattr(ih, "_GLAB_HTTP_CONFIG_DIRS", {})
    monkeypatch.setenv("XDG_CONFIG_HOME", str(Path(tempfile.mkdtemp())))
    first = ih.gitlab_instance_env("http://127.0.0.1:8929")["GLAB_CONFIG_DIR"]
    second = ih.gitlab_instance_env("http://127.0.0.1:8929")["GLAB_CONFIG_DIR"]
    assert first == second


def test_gitlab_instance_env_copies_the_users_token_for_that_host(monkeypatch, tmp_path) -> None:
    """Redirecting `GLAB_CONFIG_DIR` would otherwise drop a `glab auth login`
    token; only the declared host's entry is copied, never another forge's."""
    monkeypatch.setattr(ih, "_GLAB_HTTP_CONFIG_DIRS", {})
    (tmp_path / "config.yml").write_text(
        "hosts:\n"
        "  '127.0.0.1:8080':\n"
        "    token: local-token\n"
        "    username: fx\n"
        "  gitlab.com:\n"
        "    token: dot-com-token\n"
    )
    monkeypatch.setenv("GLAB_CONFIG_DIR", str(tmp_path))
    env = ih.gitlab_instance_env("http://127.0.0.1:8080")
    config = yaml.safe_load(Path(env["GLAB_CONFIG_DIR"], "config.yml").read_text())
    assert config["hosts"]["127.0.0.1:8080"]["token"] == "local-token"
    assert config["hosts"]["127.0.0.1:8080"]["username"] == "fx"
    assert config["hosts"]["127.0.0.1:8080"]["api_protocol"] == "http"
    assert "gitlab.com" not in config["hosts"]


def test_gitlab_instance_env_follows_a_login_made_after_the_first_call(monkeypatch, tmp_path) -> None:
    """A long-lived caller (the resident fleet worker, the dashboard) keeps one
    config dir per instance, but its entry tracks the user's — a later `glab auth
    login` authenticates, and a logout stops authenticating (Story 35.2-006)."""
    monkeypatch.setattr(ih, "_GLAB_HTTP_CONFIG_DIRS", {})
    monkeypatch.setenv("GLAB_CONFIG_DIR", str(tmp_path))
    user_config = tmp_path / "config.yml"

    def private_entry(env: dict[str, str]) -> dict:
        config = yaml.safe_load(Path(env["GLAB_CONFIG_DIR"], "config.yml").read_text())
        return config["hosts"]["gitlab.test"]

    before = ih.gitlab_instance_env("http://gitlab.test")
    assert "token" not in private_entry(before)

    user_config.write_text("hosts:\n  gitlab.test:\n    token: fresh\n")
    after_login = ih.gitlab_instance_env("http://gitlab.test")
    assert after_login["GLAB_CONFIG_DIR"] == before["GLAB_CONFIG_DIR"]
    assert private_entry(after_login)["token"] == "fresh"
    assert private_entry(after_login)["api_protocol"] == "http"

    user_config.write_text("hosts: {}\n")
    assert "token" not in private_entry(ih.gitlab_instance_env("http://gitlab.test"))


def test_gitlab_instance_env_makes_again_a_config_dir_removed_under_it(monkeypatch, tmp_path) -> None:
    """The resident fleet worker outlives its temp dir — `systemd-tmpfiles` and macOS's
    $TMPDIR purge remove idle entries — so a removed dir is made again rather than
    written into, which raised `FileNotFoundError` on every later call (Story 35.2-006)."""
    monkeypatch.setattr(ih, "_GLAB_HTTP_CONFIG_DIRS", {})
    monkeypatch.setenv("GLAB_CONFIG_DIR", str(tmp_path))
    (tmp_path / "config.yml").write_text("hosts:\n  gitlab.test:\n    token: tok\n")
    shutil.rmtree(ih.gitlab_instance_env("http://gitlab.test")["GLAB_CONFIG_DIR"])

    again = ih.gitlab_instance_env("http://gitlab.test")["GLAB_CONFIG_DIR"]

    config = yaml.safe_load(Path(again, "config.yml").read_text())
    assert config["hosts"]["gitlab.test"]["token"] == "tok"
    assert config["hosts"]["gitlab.test"]["api_protocol"] == "http"


@pytest.mark.parametrize(
    "user_config",
    [
        "hosts: [not, a, mapping]\n",   # `hosts` is not a mapping
        "- not-a-mapping-at-all\n",     # the whole config is not a mapping
        "hosts: {gitlab.com: nope}\n",  # the host entry is not a mapping
        "*** not: yaml\n",              # unparseable
    ],
)
def test_gitlab_instance_env_tolerates_an_unusable_user_config(
    monkeypatch, tmp_path, user_config
) -> None:
    """The user's config is best-effort input: anything unusable degrades to a
    token-less entry (auth then falls back to `GITLAB_TOKEN`), never a crash."""
    monkeypatch.setattr(ih, "_GLAB_HTTP_CONFIG_DIRS", {})
    (tmp_path / "config.yml").write_text(user_config)
    monkeypatch.setenv("GLAB_CONFIG_DIR", str(tmp_path))
    env = ih.gitlab_instance_env("http://gitlab.corp:8080")
    config = yaml.safe_load(Path(env["GLAB_CONFIG_DIR"], "config.yml").read_text())
    assert config["hosts"]["gitlab.corp:8080"] == {
        "api_protocol": "http",
        "api_host": "gitlab.corp:8080",
    }


def test_gitlab_adapter_http_instance_threads_the_config_dir_per_call(monkeypatch) -> None:
    monkeypatch.setattr(ih, "_GLAB_HTTP_CONFIG_DIRS", {})
    monkeypatch.setenv("XDG_CONFIG_HOME", str(Path(tempfile.mkdtemp())))
    runner = FakeRunner(mapping={"api user": (0, '{"username": "fx"}', "")})
    adapter = ih.get_adapter(ih.GITLAB, runner=runner, instance_url="http://127.0.0.1:8080")
    adapter.whoami()
    assert runner.envs[-1]["GITLAB_HOST"] == "http://127.0.0.1:8080"
    assert "GLAB_CONFIG_DIR" in runner.envs[-1]


def test_github_cr_find_returns_open_cr_for_branch() -> None:
    runner = FakeRunner({"pr list": (0, '[{"number": 5, "url": "u", "title": "t"}]', "")})
    cr = ih.GitHubAdapter(runner=runner).cr_find("feature/x")
    assert cr is not None and cr.ref == "5"
    assert runner.calls[-1][:5] == ["gh", "pr", "list", "--head", "feature/x"]


def test_github_cr_find_none_when_no_cr() -> None:
    runner = FakeRunner({"pr list": (0, "[]", "")})
    assert ih.GitHubAdapter(runner=runner).cr_find("feature/x") is None


def test_gitlab_cr_find_only_open_mrs() -> None:
    payload = '[{"iid": 3, "state": "merged"}, {"iid": 4, "state": "opened", "web_url": "u"}]'
    runner = FakeRunner({"mr list": (0, payload, "")})
    cr = ih.GitLabAdapter(runner=runner).cr_find("feature/x")
    assert cr is not None and cr.ref == "4"
    assert "--source-branch" in runner.calls[-1]


def test_gitlab_cr_find_none_when_empty() -> None:
    runner = FakeRunner({"mr list": (0, "[]", "")})
    assert ih.GitLabAdapter(runner=runner).cr_find("feature/x") is None


def test_base_adapter_cr_find_defaults_to_not_found() -> None:
    # An adapter without a lookup must degrade to "not found" so the caller
    # falls through to cr_create.
    adapter = ih.GitHubAdapter(runner=FakeRunner({}))
    assert ih.IssueHostAdapter.cr_find(adapter, "feature/x") is None


# --- issue_view: comments (issue #715) ---------------------------------------


def test_github_issue_view_maps_comments() -> None:
    payload = json.dumps({
        "number": 5, "state": "OPEN", "body": "b", "labels": [], "assignees": [],
        "comments": [
            {"author": {"login": "fx"}, "authorAssociation": "OWNER", "body": "decided"},
            {"author": None, "authorAssociation": "NONE", "body": "drive-by"},
            {"author": {"login": "x"}, "authorAssociation": "NONE", "body": ""},
        ],
    })
    runner = FakeRunner({"issue view": (0, payload, "")})
    issue = ih.GitHubAdapter(runner=runner).issue_view("5")
    assert issue.comments == (
        ih.IssueComment("fx", "OWNER", "decided"),
        ih.IssueComment("unknown", "NONE", "drive-by"),
    )


def test_github_issue_view_without_comments_is_empty() -> None:
    payload = json.dumps({"number": 5, "state": "OPEN", "body": "b"})
    runner = FakeRunner({"issue view": (0, payload, "")})
    assert ih.GitHubAdapter(runner=runner).issue_view("5").comments == ()


def test_gitlab_issue_view_maps_notes_and_skips_system() -> None:
    issue_payload = json.dumps({"iid": 8, "state": "opened", "description": "d"})
    notes = json.dumps([
        {"author": {"username": "fx"}, "body": "use option A", "system": False},
        {"author": {"username": "bot"}, "body": "changed label", "system": True},
        {"author": {"username": "rando"}, "body": "hi", "system": False},
    ])
    members = json.dumps([
        {"username": "fx", "access_level": 40},
        {"username": "rando", "access_level": 10},
    ])
    runner = FakeRunner({
        "issue view": (0, issue_payload, ""),
        "/notes": (0, notes, ""),
        "members/all": (0, members, ""),
    })
    issue = ih.GitLabAdapter(runner=runner).issue_view("8")
    assert issue.comments == (
        ih.IssueComment("fx", "MEMBER", "use option A"),
        ih.IssueComment("rando", "NONE", "hi"),
    )


def test_gitlab_issue_view_notes_failure_degrades_to_no_comments() -> None:
    issue_payload = json.dumps({"iid": 8, "state": "opened", "description": "d"})
    runner = FakeRunner({
        "issue view": (0, issue_payload, ""),
        "/notes": (1, "", "403"),
    })
    issue = ih.GitLabAdapter(runner=runner).issue_view("8")
    assert issue.body == "d"
    assert issue.comments == ()


# --- #992: stale `pipeline` field and auto-merge-only merges ----------------


def _stale_pipeline_view() -> str:
    return json.dumps({
        "pipeline": {"id": 4687, "status": "success", "sha": "65fbf30"},
        "head_pipeline": {"id": 4696, "status": "pending", "sha": "dc9d974"},
    })


def test_gitlab_prefers_head_pipeline_over_stale_pipeline_field() -> None:
    runner = FakeRunner({"mr view": (0, _stale_pipeline_view(), "")})
    adapter = ih.GitLabAdapter(runner=runner)
    assert adapter.cr_head_pipeline_sha("5") == "dc9d974"
    assert adapter.cr_status("5") == ih.CR_PENDING


def test_gitlab_cr_checks_reads_jobs_of_head_pipeline() -> None:
    runner = FakeRunner({"mr view": (0, _stale_pipeline_view(), ""), "pipelines/": (0, "[]", "")})
    ih.GitLabAdapter(runner=runner).cr_checks("5")
    assert "projects/:id/pipelines/4696/jobs?per_page=100" in runner.calls[-1]


def test_gitlab_falls_back_to_pipeline_when_head_pipeline_absent() -> None:
    view = json.dumps({"pipeline": {"id": 1, "status": "success", "sha": "abc"}})
    adapter = ih.GitLabAdapter(runner=FakeRunner({"mr view": (0, view, "")}))
    assert adapter.cr_head_pipeline_sha("5") == "abc"


def test_gitlab_cr_merge_disables_auto_merge() -> None:
    runner = FakeRunner({"mr view": (0, json.dumps({"state": "merged"}), "")})
    adapter = ih.GitLabAdapter(runner=runner)
    adapter.cr_merge("5")
    assert "--auto-merge=false" in runner.calls[0]
    assert "--auto-merge=false" in adapter.merge_command("5")


def test_gitlab_cr_merge_raises_when_mr_is_still_open() -> None:
    view = json.dumps({"state": "opened", "merge_commit_sha": None})
    runner = FakeRunner({"mr view": (0, view, ""), "mr merge": (0, "", "")})
    with pytest.raises(ih.IssueHostError, match="still open"):
        ih.GitLabAdapter(runner=runner).cr_merge("5")


def test_gitlab_cr_merge_tolerates_unreadable_view_after_merge() -> None:
    runner = FakeRunner({"mr view": (1, "", "boom"), "mr merge": (0, "", "")})
    cr = ih.GitLabAdapter(runner=runner).cr_merge("5")
    assert cr.state == "merged"
    assert cr.merge_sha is None


def test_gitlab_cr_checks_maps_head_pipeline_jobs() -> None:
    jobs = json.dumps([{"name": "lint", "status": "success"}])
    runner = FakeRunner({"mr view": (0, _stale_pipeline_view(), ""), "pipelines/": (0, jobs, "")})
    checks = ih.GitLabAdapter(runner=runner).cr_checks("5")
    assert [name for name, _ in checks.checks] == ["lint"]
