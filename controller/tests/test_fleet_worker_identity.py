# ABOUTME: A build started by hand on a machine with an installed worker agent registers under
# ABOUTME: that agent's --worker name and --dashboard-url, not under the short hostname.

from __future__ import annotations

import plistlib
from pathlib import Path

import pytest

import sdlc.doctor as doctor
import sdlc.queue_client as qc
from sdlc.doctor import installed_worker_identity
from sdlc.queue_client import fleet_worker_name, push_fleet_run
from sdlc.registry import DASHBOARD_URL_ENV, WORKER_ENV

from test_fleet_registry import _fleet_env, _record, live, store  # noqa: F401

DASHBOARD = "http://100.84.13.82:8787"


def _agent_plist(tmp_path: Path, *args: str) -> Path:
    path = tmp_path / "com.fxmartin.sdlc-worker.plist"
    program = ["/Users/fx/.local/bin/sdlc", "queue", "run", *args, "--follow"]
    path.write_bytes(plistlib.dumps({"Label": doctor.WORKER_LABEL, "ProgramArguments": program}))
    return path


@pytest.fixture
def installed_agent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The M3 Max's agent: worker `m3max` on a host whose hostname is `m3-max`."""
    plist = _agent_plist(
        tmp_path, "--worker", "m3max", "--host", "m3max", "--dashboard-url", DASHBOARD
    )
    monkeypatch.setattr(doctor, "default_worker_plist", lambda: plist)
    monkeypatch.setattr(qc.socket, "gethostname", lambda: "m3-max")
    return plist


# --- installed_worker_identity ------------------------------------------------------


def test_the_plist_command_line_names_the_worker_and_its_dashboard(tmp_path) -> None:
    plist = _agent_plist(tmp_path, "--worker", "m3max", "--dashboard-url", DASHBOARD)
    assert installed_worker_identity(agent_path=plist) == ("m3max", DASHBOARD)


def test_a_systemd_unit_is_read_from_its_exec_start(tmp_path) -> None:
    unit = tmp_path / "sdlc-worker.service"
    unit.write_text(
        "[Service]\n"
        "ExecStart=/nix/bin/nix develop %h/env -c sdlc queue run --worker dev "
        f"--pool claude-shared --dashboard-url {DASHBOARD} --follow\n"
    )
    absent = tmp_path / "absent.plist"
    assert installed_worker_identity(agent_path=absent, unit_path=unit) == ("dev", DASHBOARD)


def test_an_agent_without_the_flags_has_no_identity(tmp_path) -> None:
    assert installed_worker_identity(agent_path=_agent_plist(tmp_path)) == (None, None)


def test_no_installed_agent_has_no_identity(tmp_path) -> None:
    absent = tmp_path / "absent"
    assert installed_worker_identity(agent_path=absent, unit_path=absent) == (None, None)


def test_an_unreadable_agent_has_no_identity(tmp_path) -> None:
    plist = tmp_path / "broken.plist"
    plist.write_bytes(b"not a plist")
    assert installed_worker_identity(agent_path=plist) == (None, None)


# --- fleet_worker_name --------------------------------------------------------------


def test_a_bare_run_is_named_for_the_installed_worker_not_the_hostname(installed_agent) -> None:
    assert fleet_worker_name() == "m3max"


def test_sdlc_worker_still_wins_over_the_installed_agent(installed_agent, monkeypatch) -> None:
    monkeypatch.setenv(WORKER_ENV, "xps")
    assert fleet_worker_name() == "xps"


def test_without_an_installed_agent_the_short_hostname_names_the_run(monkeypatch) -> None:
    monkeypatch.setattr(qc.socket, "gethostname", lambda: "omarchy-xps13.tailnet.ts.net")
    assert fleet_worker_name() == "omarchy-xps13"


@pytest.mark.parametrize("sentinel", ["SDLC_IN_TEST", "SDLC_FLEET_DISABLED"])
def test_a_dispatched_agent_never_borrows_the_worker_identity(
    installed_agent, monkeypatch, sentinel
) -> None:
    monkeypatch.setenv(sentinel, "1")
    assert fleet_worker_name() == "m3-max"


# --- push_fleet_run -----------------------------------------------------------------


def test_a_bare_run_is_pushed_as_the_installed_worker_with_its_dashboard(
    installed_agent, live, store, monkeypatch  # noqa: F811
) -> None:
    _fleet_env(monkeypatch, live.url)
    push_fleet_run(_record(worker=None))
    [row] = store.list_fleet_runs()
    assert (row["worker"], row["dashboard_url"]) == ("m3max", DASHBOARD)


def test_an_exported_dashboard_url_wins_over_the_installed_agents(
    installed_agent, live, store, monkeypatch  # noqa: F811
) -> None:
    _fleet_env(monkeypatch, live.url)
    monkeypatch.setenv(DASHBOARD_URL_ENV, "http://100.1.2.3:9000")
    push_fleet_run(_record(worker=None))
    assert store.list_fleet_runs()[0]["dashboard_url"] == "http://100.1.2.3:9000"


def test_a_run_under_another_worker_name_does_not_borrow_the_agents_dashboard(
    installed_agent, live, store, monkeypatch  # noqa: F811
) -> None:
    _fleet_env(monkeypatch, live.url)
    push_fleet_run(_record(worker="xps"))
    [row] = store.list_fleet_runs()
    assert (row["worker"], row["dashboard_url"]) == ("xps", None)
