"""scripts/check_sessions.py against the simulator (invented users)."""
from __future__ import annotations

import importlib.util
from pathlib import Path

from src.config import Settings
from src.simulator import SimulatedServiceLayer

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("check_sessions",
                                              ROOT / "scripts" / "check_sessions.py")
check_sessions = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(check_sessions)

SECRET = "Sentinel-Ops-4f#Q9z"
SETTINGS = Settings(base_url="https://sl.invalid/b1s/v1", company_db="SIMULATED",
                    username="", verify=True, timeout=5, mode="simulated")


def test_two_sessions_of_one_user_both_work(capsys):
    sim = SimulatedServiceLayer(ROOT / "sample_data", users={"ops.demo": SECRET})
    assert check_sessions.check(SETTINGS, "ops.demo", SECRET, 2, sim) is True
    out = capsys.readouterr().out
    assert "VERDICT: SAP ACCEPTS 2 simultaneous sessions" in out
    assert SECRET not in out
    assert sim.active_users() == [] and sim.logouts == ["ops.demo", "ops.demo"]
    # Only logins, the keepalive read and logouts: no business data read.
    assert {p for _, _, p in sim.served} == {"/ActivityTypes"}


class SingleSessionSAP(SimulatedServiceLayer):
    """A Service Layer that ends a user's earlier session at each new login."""

    def _login(self, request):
        user = __import__("json").loads(request.content)["UserName"]
        self.end_sessions_of(user)
        return super()._login(request)


def test_reports_when_a_new_session_ends_the_other(capsys):
    sim = SingleSessionSAP(ROOT / "sample_data", users={"ops.demo": SECRET})
    assert check_sessions.check(SETTINGS, "ops.demo", SECRET, 2, sim) is False
    assert "DOES NOT ACCEPT" in capsys.readouterr().out


def test_wrong_password_is_reported_without_details(capsys):
    sim = SimulatedServiceLayer(ROOT / "sample_data", users={"ops.demo": SECRET})
    assert check_sessions.check(SETTINGS, "ops.demo", "wrong", 2, sim) is False
    out = capsys.readouterr().out
    assert "SAP rejected the login. The script does not retry" in out and "Invalid login" not in out
    assert sim.login_attempts == ["ops.demo"]          # stopped after the first
