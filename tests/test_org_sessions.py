"""Organization mode session policy, end to end against the simulator:
keepalive, 7-day limit, sessions per user, takeover, administration
(sessions.ps1 back end) and service restart. All users and passwords are
invented.
"""
from __future__ import annotations

import json
import re
import threading
import time
import urllib.parse
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient

from src.org import maintenance
from src.org.config import OrgConfigError, org_settings_from_dict
from src.org.sessions import keepalive_interval
from src.service_layer import ConnectionFailedError
from tests.test_org import (PASS_ANA, PASS_LUIS, PUBLIC, ROOT, Recorder, audit_lines, build,
                            call_tool, connect, exchange, login, mcp_session, register,
                            start_authorization, tool_result)

LIMIT_TEXT = "This user already has an open session."
BUTTON_TEXT = "Close the other session and sign in here"


@contextmanager
def org_env(tmp_path, overrides=None, timeout_minutes=30):
    app, sim, clock, rate_clock = build(tmp_path, overrides, timeout_minutes=timeout_minutes)
    sim.clock = clock          # SAP's SessionTimeout follows the same fake clock
    with TestClient(app.app, base_url=PUBLIC, follow_redirects=False,
                    client=("127.0.0.1", 50000)) as client:
        yield SimpleNamespace(org=app, sim=sim, clock=clock, rate_clock=rate_clock,
                              http=Recorder(client), tmp=tmp_path)


@pytest.fixture
def env(tmp_path):
    with org_env(tmp_path) as e:
        yield e


def works(e, token, sid):
    _, body = call_tool(e.http, token, sid, "get_activity", {"activity_code": 1})
    return tool_result(body)["ActivityCode"] == 1


def events(e):
    return [x["event"] for x in audit_lines(e)]


def try_login(http, user, password):
    """A full /authorize + /login; returns the login response and the flow."""
    client_id = register(http).json()["client_id"]
    req, verifier, state = start_authorization(http, client_id)
    resp = login(http, req, user, password)
    return resp, SimpleNamespace(client_id=client_id, req=req, verifier=verifier, state=state)


def takeover_field(resp):
    match = re.search(r'name="takeover" value="([^"]+)"', resp.text)
    return match.group(1) if match else None


def confirm(http, req, token):
    return http.post("/login/takeover", data={"req": req, "takeover": token})


def finish(http, resp, flow):
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(resp.headers["location"]).query)
    assert query["state"] == [flow.state]
    token = exchange(http, flow.client_id, query["code"][0], flow.verifier)
    assert token.status_code == 200, token.text
    return token.json()["access_token"]


# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #
def test_session_defaults():
    s = org_settings_from_dict({"public_url": PUBLIC}, ROOT)
    assert (s.max_token_hours, s.idle_hours, s.keepalive_minutes) == (168, 0, 20)
    assert (s.max_sessions_per_user, s.session_overrides, s.allow_takeover) == (1, {}, True)
    s = org_settings_from_dict({"public_url": PUBLIC, "session_overrides": {"Ops.Demo": 2}},
                               ROOT)
    assert s.session_limit("OPS.demo ") == 2 and s.session_limit("ana.demo") == 1


@pytest.mark.parametrize("bad", [
    {"idle_hours": -1}, {"keepalive_minutes": 0}, {"max_sessions_per_user": 0},
    {"max_sessions_per_user": 1.5}, {"session_overrides": {"x": 0}},
    {"session_overrides": ["x"]}, {"session_overrides": {" ": 2}}, {"max_token_hours": 0}])
def test_session_config_validation(bad):
    with pytest.raises(OrgConfigError):
        org_settings_from_dict({"public_url": PUBLIC, **bad}, ROOT)


def test_keepalive_interval_is_always_shorter_than_session_timeout():
    assert keepalive_interval(20 * 60, 30 * 60) == 20 * 60
    assert keepalive_interval(20 * 60, 10 * 60) == 5 * 60      # SessionTimeout 10 min
    assert keepalive_interval(20 * 60, 60) < 60
    for timeout in (60, 300, 600, 1800, 3600):
        assert keepalive_interval(20 * 60, timeout) < timeout


# --------------------------------------------------------------------------- #
# Keepalive, limits, 401
# --------------------------------------------------------------------------- #
def test_without_keepalive_sap_drops_an_idle_session(env):
    """Control case: the simulator really ends sessions after SessionTimeout."""
    token, _ = connect(env.http, "ana.demo", PASS_ANA)
    sid = mcp_session(env.http, token)
    env.clock.advance(31 * 60)                       # no maintenance run
    _, body = call_tool(env.http, token, sid, "get_activity", {"activity_code": 1})
    assert body["result"]["isError"] and "reconnect" in body["result"]["content"][0]["text"]
    resp, _ = call_tool(env.http, token, sid, "get_activity", {"activity_code": 1})
    assert resp.status_code == 401


def test_keepalive_keeps_the_session_alive_past_the_timeout(env):
    token, _ = connect(env.http, "ana.demo", PASS_ANA)
    sid = mcp_session(env.http, token)
    env.sim.served.clear()
    for _ in range(3 * 24):                           # one day without any tool call
        env.clock.advance(20 * 60)
        env.org.maintainer.run_once()
    assert works(env, token, sid)
    pings = [p for u, m, p in env.sim.served if p == "/ActivityTypes"]
    assert len(pings) >= 70 and {u for u, _, _ in env.sim.served} == {"ana.demo"}
    assert "session_expired" not in events(env)


def test_tool_calls_postpone_the_keepalive(env):
    token, _ = connect(env.http, "ana.demo", PASS_ANA)
    sid = mcp_session(env.http, token)
    env.clock.advance(15 * 60)
    assert works(env, token, sid)
    env.sim.served.clear()
    env.clock.advance(15 * 60)                        # 30 min after login, 15 after use
    env.org.maintainer.run_once()
    assert not [p for _, _, p in env.sim.served if p == "/ActivityTypes"]


def test_token_ends_at_the_seven_day_limit(env):
    token, _ = connect(env.http, "ana.demo", PASS_ANA)
    sid = mcp_session(env.http, token)
    for _ in range(168 * 3 - 1):                      # 20-minute ticks up to 167:40 h
        env.clock.advance(20 * 60)
        env.org.maintainer.run_once()
    assert works(env, token, sid)
    env.clock.advance(20 * 60)                        # 168 h after the login
    env.org.maintainer.run_once()
    resp, _ = call_tool(env.http, token, sid, "get_activity", {"activity_code": 1})
    assert resp.status_code == 401
    assert env.sim.logouts == ["ana.demo"]            # closed in SAP too
    capped = [x for x in audit_lines(env) if x["event"] == "session_expired_cap"]
    assert len(capped) == 1 and capped[0]["sap_user"] == "ana.demo"
    assert env.org.store.active_users() == []


def test_idle_hours_when_configured(tmp_path):
    with org_env(tmp_path, {"idle_hours": 2}) as e:
        token, _ = connect(e.http, "ana.demo", PASS_ANA)
        sid = mcp_session(e.http, token)
        for _ in range(5):                            # 100 min idle, kept alive
            e.clock.advance(20 * 60)
            e.org.maintainer.run_once()
        assert works(e, token, sid)                   # use resets the idle time
        for _ in range(7):                            # 140 min idle
            e.clock.advance(20 * 60)
            e.org.maintainer.run_once()
        resp, _ = call_tool(e.http, token, sid, "get_activity", {"activity_code": 1})
        assert resp.status_code == 401
        assert "session_expired" in events(e) and e.sim.logouts == ["ana.demo"]


def test_keepalive_401_invalidates_token_and_frees_the_session(env):
    token, _ = connect(env.http, "ana.demo", PASS_ANA)
    sid = mcp_session(env.http, token)
    env.sim.end_sessions_of("ana.demo")               # SAP dropped it
    env.clock.advance(20 * 60)
    env.org.maintainer.run_once()
    failed = [x for x in audit_lines(env) if x["event"] == "keepalive_failed"]
    assert failed and failed[0]["reason"] == "session_rejected"
    assert env.org.store.active_users() == []
    resp, _ = call_tool(env.http, token, sid, "get_activity", {"activity_code": 1})
    assert resp.status_code == 401
    # The session is free: the same user signs in again without the limit message.
    resp, _ = try_login(env.http, "ana.demo", PASS_ANA)
    assert resp.status_code == 302


def test_keepalive_network_error_keeps_the_session_and_retries(env, monkeypatch):
    token, _ = connect(env.http, "ana.demo", PASS_ANA)
    sid = mcp_session(env.http, token)
    session = env.org.store.debug_state()["by_user"]["ana.demo"][0]
    real_ping = session.client.ping

    def down():
        raise ConnectionFailedError("Cannot reach the Service Layer (simulated)")
    monkeypatch.setattr(session.client, "ping", down)
    env.clock.advance(20 * 60)
    env.org.maintainer.run_once()
    failed = [x for x in audit_lines(env) if x["event"] == "keepalive_failed"]
    assert failed[0]["action"] == "retry"
    assert env.org.store.active_users() == ["ana.demo"]
    monkeypatch.setattr(session.client, "ping", real_ping)
    env.clock.advance(60)                             # retried a minute later
    env.sim.served.clear()
    env.org.maintainer.run_once()
    assert [p for _, _, p in env.sim.served] == ["/ActivityTypes"]
    assert works(env, token, sid)


def test_query_401_invalidates_token_and_frees_the_session(env):
    token, _ = connect(env.http, "ana.demo", PASS_ANA)
    sid = mcp_session(env.http, token)
    env.sim.end_sessions_of("ana.demo")
    _, body = call_tool(env.http, token, sid, "get_activity", {"activity_code": 1})
    assert body["result"]["isError"]
    assert env.org.store.active_users() == []
    resp, _ = try_login(env.http, "ana.demo", PASS_ANA)
    assert resp.status_code == 302


# --------------------------------------------------------------------------- #
# Sessions per user and takeover
# --------------------------------------------------------------------------- #
def test_second_login_is_refused_with_the_message_and_takeover_button(env):
    first, _ = connect(env.http, "ana.demo", PASS_ANA)
    sid = mcp_session(env.http, first)
    resp, flow = try_login(env.http, "ana.demo", PASS_ANA)
    assert resp.status_code == 409 and "location" not in resp.headers
    assert LIMIT_TEXT in resp.text and BUTTON_TEXT in resp.text
    assert 'action="/login/takeover"' in resp.text
    assert PASS_ANA not in resp.text
    assert env.org.store.active_users() == ["ana.demo"]        # still one session
    assert works(env, first, sid)                              # the first one is untouched
    rejected = [x for x in audit_lines(env) if x["event"] == "login_rejected_session_limit"]
    assert rejected[0]["open_sessions"] == 1 and rejected[0]["limit"] == 1
    # A second user is not affected.
    assert try_login(env.http, "luis.demo", PASS_LUIS)[0].status_code == 302


def test_without_takeover_the_new_sap_session_is_logged_out(tmp_path):
    with org_env(tmp_path, {"allow_takeover": False}) as e:
        connect(e.http, "ana.demo", PASS_ANA)
        resp, _ = try_login(e.http, "ana.demo", PASS_ANA)
        assert resp.status_code == 409
        assert LIMIT_TEXT in resp.text and "Contact IT." in resp.text
        assert BUTTON_TEXT not in resp.text and "/login/takeover" not in resp.text
        assert e.sim.logouts == ["ana.demo"]                   # the one just opened
        assert e.sim.active_users() == ["ana.demo"]            # the first one lives


def test_wrong_password_never_reveals_an_open_session(env):
    connect(env.http, "ana.demo", PASS_ANA)
    with_session, _ = try_login(env.http, "ana.demo", "wrong-" + PASS_ANA)
    without_session, _ = try_login(env.http, "luis.demo", "wrong-" + PASS_LUIS)
    for resp in (with_session, without_session):
        assert resp.status_code == 401
        assert "Incorrect user name or password." in resp.text
        assert LIMIT_TEXT not in resp.text and "takeover" not in resp.text
    # Byte-for-byte the same page apart from the request id.
    strip = lambda r: re.sub(r'name="req" value="[^"]*"', "", r.text)   # noqa: E731
    assert strip(with_session) == strip(without_session)
    assert env.org.lockout.failures("ana.demo") == 1           # still counts for lockout


def test_takeover_closes_the_old_session_and_signs_in(env):
    old, _ = connect(env.http, "ana.demo", PASS_ANA)
    old_sid = mcp_session(env.http, old)
    resp, flow = try_login(env.http, "ana.demo", PASS_ANA)
    done = confirm(env.http, flow.req, takeover_field(resp))
    assert done.status_code == 302
    new = finish(env.http, done, flow)
    assert env.sim.logouts == ["ana.demo"]                     # the old one, in SAP
    assert env.org.store.active_users() == ["ana.demo"]
    resp, _ = call_tool(env.http, old, old_sid, "get_activity", {"activity_code": 1})
    assert resp.status_code == 401
    assert works(env, new, mcp_session(env.http, new))
    taken = [x for x in audit_lines(env) if x["event"] == "session_takeover"]
    assert len(taken) == 1 and taken[0]["sap_user"] == "ana.demo"
    ok = [x for x in audit_lines(env) if x["event"] == "login_ok"]
    assert ok[-1].get("takeover") is True
    # Only two SAP logins: the password was never sent again.
    assert env.sim.login_attempts == ["ana.demo", "ana.demo"]


def test_takeover_closes_the_oldest_session(tmp_path):
    with org_env(tmp_path, {"session_overrides": {"ana.demo": 2}}) as e:
        oldest, _ = connect(e.http, "ana.demo", PASS_ANA)
        e.clock.advance(60)
        newer, _ = connect(e.http, "ana.demo", PASS_ANA)
        resp, flow = try_login(e.http, "ana.demo", PASS_ANA)
        done = confirm(e.http, flow.req, takeover_field(resp))
        finish(e.http, done, flow)
        assert e.org.store.active_users() == ["ana.demo", "ana.demo"]
        assert call_tool(e.http, oldest, None, "get_activity", {})[0].status_code == 401
        assert works(e, newer, mcp_session(e.http, newer))


def test_expired_takeover_token_does_not_work(env):
    old, _ = connect(env.http, "ana.demo", PASS_ANA)
    old_sid = mcp_session(env.http, old)
    resp, flow = try_login(env.http, "ana.demo", PASS_ANA)
    env.clock.advance(121)                                    # 2 minutes passed
    late = confirm(env.http, flow.req, takeover_field(resp))
    assert late.status_code == 403 and "location" not in late.headers
    assert "expired or was already used" in late.text
    assert env.sim.logouts == ["ana.demo"]                    # the parked session closed
    assert works(env, old, old_sid)                           # the old one untouched
    assert "takeover_rejected" in events(env)


def test_takeover_expires_on_its_own(env):
    connect(env.http, "ana.demo", PASS_ANA)
    try_login(env.http, "ana.demo", PASS_ANA)
    assert env.sim.active_users() == ["ana.demo", "ana.demo"]   # parked for 2 minutes
    env.clock.advance(121)
    env.org.maintainer.run_once()
    assert env.sim.active_users() == ["ana.demo"]
    assert "takeover_expired" in events(env)


def test_reused_or_foreign_takeover_token_does_not_work(env):
    connect(env.http, "ana.demo", PASS_ANA)
    resp, flow = try_login(env.http, "ana.demo", PASS_ANA)
    token = takeover_field(resp)
    # Another request (another login flow) cannot use it, and does not burn it.
    other, other_flow = try_login(env.http, "luis.demo", PASS_LUIS)
    assert confirm(env.http, other_flow.req, token).status_code in (403, 409)
    assert confirm(env.http, flow.req, "forged-" + token).status_code == 403
    done = confirm(env.http, flow.req, token)
    assert done.status_code == 302
    again = confirm(env.http, flow.req, token)
    assert again.status_code in (403, 409) and "location" not in again.headers
    assert env.org.store.active_users().count("ana.demo") == 1


def test_takeover_refused_cross_site(env):
    connect(env.http, "ana.demo", PASS_ANA)
    resp, flow = try_login(env.http, "ana.demo", PASS_ANA)
    evil = env.http.post("/login/takeover", data={"req": flow.req,
                                                  "takeover": takeover_field(resp)},
                         headers={"Origin": "https://evil.example"})
    assert evil.status_code == 403
    # Still usable by the real page afterwards.
    assert confirm(env.http, flow.req, takeover_field(resp)).status_code == 302


def test_override_user_gets_two_sessions_and_the_third_is_refused(tmp_path):
    with org_env(tmp_path, {"session_overrides": {"LUIS.DEMO": 2}}) as e:
        first, _ = connect(e.http, "luis.demo", PASS_LUIS)
        second, _ = connect(e.http, "luis.demo", PASS_LUIS)   # override key is upper case
        assert works(e, first, mcp_session(e.http, first))
        assert works(e, second, mcp_session(e.http, second))
        third, _ = try_login(e.http, "luis.demo", PASS_LUIS)
        assert third.status_code == 409 and LIMIT_TEXT in third.text
        # ana keeps the default of one.
        connect(e.http, "ana.demo", PASS_ANA)
        assert try_login(e.http, "ana.demo", PASS_ANA)[0].status_code == 409


# --------------------------------------------------------------------------- #
# Administration (scripts/sessions.ps1) and restart
# --------------------------------------------------------------------------- #
def test_sessions_list_shows_users_without_tokens(tmp_path, capsys):
    with org_env(tmp_path, {"session_overrides": {"luis.demo": 2}}) as e:
        ana, _ = connect(e.http, "ana.demo", PASS_ANA)
        luis1, _ = connect(e.http, "luis.demo", PASS_LUIS)
        luis2, _ = connect(e.http, "luis.demo", PASS_LUIS)
        e.org.maintainer.write_snapshot(force=True)
        raw = (tmp_path / "org_data" / maintenance.SNAPSHOT_FILE).read_text(encoding="utf-8")
        for secret in (ana, luis1, luis2, PASS_ANA, PASS_LUIS, "simulated-session"):
            assert secret not in raw
        snap = json.loads(raw)
        assert snap["running"] is True
        assert sorted((s["user"], s["sessions"], s["limit"]) for s in snap["sessions"]) == [
            ("ana.demo", 1, 1), ("luis.demo", 2, 2), ("luis.demo", 2, 2)]
        assert all({"started", "last_used", "expires"} <= set(s) for s in snap["sessions"])
        assert maintenance.print_list(tmp_path / "org_data", now=snap["written_epoch"]) == 0
        out = capsys.readouterr().out
        assert "ana.demo" in out and "1/1" in out and "2/2" in out
        for secret in (ana, luis1, luis2):
            assert secret not in out


def test_sessions_close_closes_every_session_of_the_user(tmp_path):
    with org_env(tmp_path, {"session_overrides": {"luis.demo": 2}}) as e:
        ana, _ = connect(e.http, "ana.demo", PASS_ANA)
        luis1, _ = connect(e.http, "luis.demo", PASS_LUIS)
        luis2, _ = connect(e.http, "luis.demo", PASS_LUIS)
        result = {}
        asker = threading.Thread(target=lambda: result.update(
            maintenance.request_close(tmp_path / "org_data", "LUIS.DEMO", "it.admin",
                                      wait_seconds=20) or {}))
        asker.start()
        for _ in range(200):                     # the service's maintenance ticks
            e.org.maintainer.handle_requests()
            if not asker.is_alive():
                break
            time.sleep(0.05)
        asker.join(5)
        assert result == {"ok": True, "user": "LUIS.DEMO", "closed": 2}
        assert sorted(e.sim.logouts) == ["luis.demo", "luis.demo"]
        for token in (luis1, luis2):
            assert call_tool(e.http, token, None, "get_activity", {})[0].status_code == 401
        assert e.org.store.active_users() == ["ana.demo"]
        admin = [x for x in audit_lines(e) if x["event"] == "sessions_closed_admin"]
        assert admin[0]["sessions"] == 2 and admin[0]["by"] == "it.admin"
        assert not list((tmp_path / "org_data" / maintenance.REQUESTS_DIR).iterdir())
        # The user may sign in again right away.
        assert try_login(e.http, "luis.demo", PASS_LUIS)[0].status_code == 302


def test_close_command_line_without_service_times_out(tmp_path, capsys, monkeypatch):
    config = tmp_path / "org.toml"
    config.write_text(f'[org]\npublic_url = "{PUBLIC}"\n'
                      f'data_dir = "{(tmp_path / "data").as_posix()}"\n', encoding="utf-8")
    monkeypatch.setattr(maintenance, "CLOSE_WAIT_SECONDS", 0.3)
    assert maintenance._main(["close", "ana.demo", "--config", str(config)]) == 1
    assert "did not answer" in capsys.readouterr().out
    assert not list((tmp_path / "data" / maintenance.REQUESTS_DIR).iterdir())
    assert maintenance._main(["list", "--config", str(config)]) == 1


def test_restart_closes_every_session(tmp_path):
    """Real uvicorn: stopping the server logs every session out of SAP."""
    import socket

    import httpx
    from src.org.app import OrgServer
    import uvicorn

    app, sim, _, _ = build(tmp_path, {"session_overrides": {"luis.demo": 2}})
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    server = OrgServer(uvicorn.Config(app.app, host="127.0.0.1", port=port,
                                      log_level="warning", access_log=False), app)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        for _ in range(100):
            if server.started:
                break
            time.sleep(0.05)
        http = Recorder(httpx.Client(base_url=f"http://127.0.0.1:{port}",
                                     follow_redirects=False, timeout=20))
        tokens = [connect(http, "ana.demo", PASS_ANA)[0],
                  connect(http, "luis.demo", PASS_LUIS)[0],
                  connect(http, "luis.demo", PASS_LUIS)[0]]
        assert len(sim.active_users()) == 3
    finally:
        server.should_exit = True
        thread.join(30)
    assert not thread.is_alive()
    assert sorted(sim.logouts) == ["ana.demo", "luis.demo", "luis.demo"]
    assert sim.active_users() == []
    assert app.store.active_users() == []
    snap = json.loads((tmp_path / "org_data" / maintenance.SNAPSHOT_FILE)
                      .read_text(encoding="utf-8"))
    assert snap["running"] is False and snap["sessions"] == []
    stopped = [x for x in (json.loads(line) for p in (tmp_path / "logs").glob("*.jsonl")
                           for line in p.read_text(encoding="utf-8").splitlines())
               if x["event"] == "service_stopped"]
    assert stopped and stopped[0]["sessions"] == 3
    # A new process knows none of the old tokens.
    fresh, *_ = build(tmp_path)
    assert all(fresh.store.token_info(t) is None for t in tokens)
