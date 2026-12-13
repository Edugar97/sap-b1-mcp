"""Organization mode: OAuth flow, per-user Service Layer sessions, whitelist,
audit trail and login limits, end to end against the simulator (no network).

All users and passwords here are invented.
"""
from __future__ import annotations

import base64
import hashlib
import itertools
import json
import logging
import re
import secrets
import urllib.parse
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient

from src.config import Settings
from src.org.app import build_org_app
from src.org.audit import AuditLog
from src.org.config import OrgConfigError, org_settings_from_dict
from src.simulator import SimulatedServiceLayer

ROOT = Path(__file__).resolve().parents[1]
PUBLIC = "https://mcp.test"
RESOURCE = PUBLIC + "/mcp"
REDIRECT = "https://claude.ai/api/mcp/auth_callback"
PROTOCOL = "2025-11-25"
# Unique sentinels: searched for in everything the tests capture.
PASS_ANA = "Sentinel-Ana-7qZ!x9&w"
PASS_LUIS = "Sentinel-Luis-K3v#p2"
USERS = {"ana.demo": PASS_ANA, "luis.demo": PASS_LUIS}


class Clock:
    def __init__(self, start: float) -> None:
        self.t = start

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


class Recorder:
    """TestClient wrapper that keeps every response (status, headers, body)."""

    def __init__(self, client: TestClient) -> None:
        self.client = client
        self.seen: list[str] = []

    def __getattr__(self, name):
        method = getattr(self.client, name)
        if name not in ("get", "post", "request"):
            return method

        def call(*args, **kwargs):
            resp = method(*args, **kwargs)
            self.seen.append(f"{resp.status_code} {dict(resp.headers)} {resp.text}")
            return resp
        return call


def build(tmp_path, org_overrides=None, timeout_minutes=30, users=None):
    sim = SimulatedServiceLayer(ROOT / "sample_data", users=users or USERS,
                                session_timeout_minutes=timeout_minutes)
    clock, rate_clock = Clock(1_900_000_000.0), Clock(10_000.0)
    org = {"public_url": PUBLIC, "audit_dir": str(tmp_path / "logs"),
           "data_dir": str(tmp_path / "org_data")}
    org.update(org_overrides or {})
    settings = org_settings_from_dict(org, ROOT)
    sl = Settings(base_url="https://sl.invalid/b1s/v1", company_db="SIMULATED",
                  username="", verify=True, timeout=5, mode="live")
    app = build_org_app(settings, sl, transport=sim, clock=clock, rate_clock=rate_clock)
    return app, sim, clock, rate_clock


@pytest.fixture
def env(tmp_path):
    app, sim, clock, rate_clock = build(tmp_path)
    with TestClient(app.app, base_url=PUBLIC, follow_redirects=False,
                    client=("127.0.0.1", 50000)) as client:
        yield SimpleNamespace(org=app, sim=sim, clock=clock, rate_clock=rate_clock,
                              http=Recorder(client), tmp=tmp_path)


# --------------------------------------------------------------------------- #
# OAuth helpers
# --------------------------------------------------------------------------- #
def register(http, redirect=REDIRECT):
    return http.post("/register", json={
        "redirect_uris": [redirect], "token_endpoint_auth_method": "none",
        "grant_types": ["authorization_code", "refresh_token"], "response_types": ["code"],
        "client_name": "test client"})


def start_authorization(http, client_id, public=PUBLIC):
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode()).digest()).decode().rstrip("=")
    state = secrets.token_urlsafe(8)
    resp = http.get("/authorize", params={
        "response_type": "code", "client_id": client_id, "redirect_uri": REDIRECT,
        "code_challenge": challenge, "code_challenge_method": "S256", "state": state,
        "resource": public + "/mcp"})
    assert resp.status_code == 302, resp.text
    location = resp.headers["location"]
    assert location.startswith(public + "/login?req=")
    req = urllib.parse.parse_qs(urllib.parse.urlsplit(location).query)["req"][0]
    return req, verifier, state


def login(http, req, user, password, ip=None):
    headers = {"CF-Connecting-IP": ip} if ip else {}
    return http.post("/login", data={"req": req, "username": user, "password": password},
                     headers=headers)


def exchange(http, client_id, code, verifier, public=PUBLIC):
    return http.post("/token", data={
        "grant_type": "authorization_code", "code": code, "redirect_uri": REDIRECT,
        "client_id": client_id, "code_verifier": verifier, "resource": public + "/mcp"})


def connect(http, user, password, public=PUBLIC):
    client_id = register(http).json()["client_id"]
    req, verifier, state = start_authorization(http, client_id, public)
    resp = login(http, req, user, password)
    assert resp.status_code == 302, resp.text
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(resp.headers["location"]).query)
    assert query["state"] == [state]
    token = exchange(http, client_id, query["code"][0], verifier, public)
    assert token.status_code == 200, token.text
    body = token.json()
    assert "refresh_token" not in body
    return body["access_token"], client_id


# --------------------------------------------------------------------------- #
# MCP helpers (JSON-RPC over Streamable HTTP)
# --------------------------------------------------------------------------- #
def _rpc_body(resp):
    if resp.headers.get("content-type", "").startswith("text/event-stream"):
        for line in resp.text.splitlines():
            if line.startswith("data:") and line[5:].strip():
                return json.loads(line[5:])
        return None
    return resp.json() if resp.content else None


def mcp_post(http, token, payload, session_id=None):
    headers = {"Accept": "application/json, text/event-stream",
               "Content-Type": "application/json", "MCP-Protocol-Version": PROTOCOL}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if session_id:
        headers["Mcp-Session-Id"] = session_id
    return http.post("/mcp", content=json.dumps(payload), headers=headers)


def mcp_session(http, token):
    resp = mcp_post(http, token, {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
        "protocolVersion": PROTOCOL, "capabilities": {},
        "clientInfo": {"name": "test", "version": "1"}}})
    assert resp.status_code == 200, resp.text
    sid = resp.headers.get("mcp-session-id")
    mcp_post(http, token, {"jsonrpc": "2.0", "method": "notifications/initialized"}, sid)
    return sid


_REQUEST_IDS = itertools.count(100)   # JSON-RPC ids must be unique within a session


def call_tool(http, token, sid, name, arguments=None):
    resp = mcp_post(http, token, {"jsonrpc": "2.0", "id": next(_REQUEST_IDS),
                                  "method": "tools/call",
                                  "params": {"name": name, "arguments": arguments or {}}}, sid)
    return resp, (_rpc_body(resp) if resp.status_code == 200 else None)


def tool_names(http, token, sid):
    resp = mcp_post(http, token, {"jsonrpc": "2.0", "id": 3, "method": "tools/list"}, sid)
    return sorted(t["name"] for t in _rpc_body(resp)["result"]["tools"])


def tool_result(body):
    result = body["result"]
    assert not result.get("isError"), result
    if result.get("structuredContent") is not None:
        content = result["structuredContent"]
        return content.get("result", content) if set(content) == {"result"} else content
    return json.loads(result["content"][0]["text"])


def audit_lines(env):
    lines = []
    for path in sorted((env.tmp / "logs").glob("*.jsonl")):
        lines += [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    return lines


# --------------------------------------------------------------------------- #
# Tests
# --------------------------------------------------------------------------- #
def test_metadata_and_unauthenticated_mcp_is_401(env):
    meta = env.http.get("/.well-known/oauth-protected-resource/mcp").json()
    assert meta["resource"] == RESOURCE
    assert meta["authorization_servers"] == [PUBLIC] or meta["authorization_servers"] == [PUBLIC + "/"]
    resp = mcp_post(env.http, None, {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert resp.status_code == 401
    assert "resource_metadata=" in resp.headers["www-authenticate"]


def test_login_ok_issues_token_and_tools_work(env):
    token, _ = connect(env.http, "ana.demo", PASS_ANA)
    sid = mcp_session(env.http, token)
    _, body = call_tool(env.http, token, sid, "list_production_orders",
                        {"status": ["released"], "max_results": 3})
    result = tool_result(body)
    assert result["count"] >= 1
    assert all(o["ProductionOrderStatus"] == "boposReleased" for o in result["orders"])
    # Every call reached SAP with ana's own session; never another user's.
    assert {u for u, _, _ in env.sim.served} == {"ana.demo"}


def test_login_wrong_password_gives_generic_message_and_no_code(env):
    client_id = register(env.http).json()["client_id"]
    req, _, _ = start_authorization(env.http, client_id)
    bad = login(env.http, req, "ana.demo", "wrong-" + PASS_ANA)
    unknown = login(env.http, req, "nobody.demo", "whatever-123")
    for resp in (bad, unknown):
        assert resp.status_code == 401
        assert "location" not in resp.headers
        assert "Incorrect user name or password." in resp.text
        assert resp.headers["cache-control"] == "no-store"
        assert resp.headers["x-frame-options"] == "DENY"
    # Same page for a wrong password and an unknown user: nothing says which failed.
    assert bad.text == unknown.text
    assert env.org.store.active_users() == []
    events = [e["event"] for e in audit_lines(env)]
    assert events.count("login_failed") == 2


def test_password_never_appears_anywhere(env, caplog, capfd):
    caplog.set_level(logging.DEBUG)
    token, client_id = connect(env.http, "ana.demo", PASS_ANA)
    sid = mcp_session(env.http, token)
    call_tool(env.http, token, sid, "get_activity", {"activity_code": 5})
    call_tool(env.http, token, sid, "get_activity", {"activity_code": 99999})   # error path
    # Failed logins (wrong password containing the real one, and blocked attempts).
    req, _, _ = start_authorization(env.http, client_id)
    for _ in range(6):
        login(env.http, req, "ana.demo", PASS_ANA + "-wrong")
    out, err = capfd.readouterr()

    server_side = "\n".join([caplog.text, out, err,
                             *(p.read_text(encoding="utf-8")
                               for p in (env.tmp / "logs").glob("*.jsonl"))])
    captured = server_side + "\n".join(env.http.seen)
    for form in (PASS_ANA, urllib.parse.quote(PASS_ANA), urllib.parse.quote_plus(PASS_ANA),
                 json.dumps(PASS_ANA)[1:-1], html_escape(PASS_ANA)):
        assert form not in captured
    # Nor in what the server keeps in memory.
    for session in [s for g in env.org.store.debug_state()["by_user"].values() for s in g]:
        assert session.client._password == ""
        assert PASS_ANA not in repr(vars(session)) + repr(vars(session.client))
    # The token is returned once by /token; it is never logged or audited.
    assert token not in server_side


def html_escape(text):
    import html
    return html.escape(text)


def test_two_users_are_isolated(env):
    token_a, _ = connect(env.http, "ana.demo", PASS_ANA)
    token_l, _ = connect(env.http, "luis.demo", PASS_LUIS)
    sid_a = mcp_session(env.http, token_a)
    sid_l = mcp_session(env.http, token_l)

    env.sim.served.clear()
    call_tool(env.http, token_a, sid_a, "get_activity", {"activity_code": 1})
    # The activity and its name lookups (type, subject, partner...): all ana's.
    assert {u for u, _, _ in env.sim.served} == {"ana.demo"}
    assert [p for _, _, p in env.sim.served].count("/Activities(1)") == 1
    env.sim.served.clear()
    call_tool(env.http, token_l, sid_l, "get_production_order", {"doc_num": 7001})
    # Two requests (resolve the number, read the order), both with luis's session.
    assert [u for u, _, _ in env.sim.served] == ["luis.demo", "luis.demo"]

    # A user's MCP session cannot be used with the other user's token.
    resp, _ = call_tool(env.http, token_l, sid_a, "get_activity", {"activity_code": 1})
    assert resp.status_code in (401, 403, 404)
    assert sorted(env.org.store.active_users()) == ["ana.demo", "luis.demo"]
    sessions = env.org.store.debug_state()["by_user"]
    assert sessions["ana.demo"][0].client is not sessions["luis.demo"][0].client


def test_concurrent_calls_of_two_users_do_not_cross(tmp_path):
    """Real uvicorn on 127.0.0.1 (the in-process TestClient is not thread-safe)."""
    import concurrent.futures
    import socket
    import threading
    import time

    import httpx
    import uvicorn

    app, sim, _, _ = build(tmp_path)
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app.app, host="127.0.0.1", port=port,
                                           log_level="warning", access_log=False))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        for _ in range(100):
            if server.started:
                break
            time.sleep(0.05)
        base = f"http://127.0.0.1:{port}"

        def client():
            return Recorder(httpx.Client(base_url=base, follow_redirects=False, timeout=20))

        tokens = {u: connect(client(), u, p)[0] for u, p in USERS.items()}
        sids = {u: mcp_session(client(), t) for u, t in tokens.items()}
        sim.served.clear()

        def work(user):
            _, body = call_tool(client(), tokens[user], sids[user], "list_recent_activities",
                                {"top": 2})
            return user, tool_result(body)

        with concurrent.futures.ThreadPoolExecutor(8) as pool:
            results = list(pool.map(work, ["ana.demo", "luis.demo"] * 6))
    finally:
        server.should_exit = True
        thread.join(10)
    assert len(results) == 12
    # Six activity reads per user, each with that user's session (name lookups
    # are extra requests, cached per session).
    reads = [u for u, _, p in sim.served if p == "/Activities"]
    assert reads.count("ana.demo") == 6 and reads.count("luis.demo") == 6
    lookups = [(u, p) for u, _, p in sim.served if p == "/ActivityTypes"]
    assert sorted(lookups) == [("ana.demo", "/ActivityTypes"), ("luis.demo", "/ActivityTypes")]
    lines = [json.loads(line) for p in (tmp_path / "logs").glob("*.jsonl")
             for line in p.read_text(encoding="utf-8").splitlines()]
    calls = [e for e in lines if e["event"] == "tool_call"]
    assert len(calls) == 12 and all(e["result"] == "ok" for e in calls)
    # Each audit line names the owner of the token that made the call.
    by_session = {hashlib.sha256(t.encode()).hexdigest()[:12]: u for u, t in tokens.items()}
    assert all(by_session[e["session"]] == e["sap_user"] for e in calls)


def test_expires_in_is_the_absolute_limit(env):
    client_id = register(env.http).json()["client_id"]
    req, verifier, _ = start_authorization(env.http, client_id)
    location = login(env.http, req, "ana.demo", PASS_ANA).headers["location"]
    code = urllib.parse.parse_qs(urllib.parse.urlsplit(location).query)["code"][0]
    env.clock.advance(90)          # time between the login and the /token call
    body = exchange(env.http, client_id, code, verifier).json()
    # 7 days (168 h) from the login, not the 30-minute SessionTimeout.
    assert body["expires_in"] == 168 * 3600 - 90


def test_expires_in_follows_configured_limit(tmp_path):
    app, *_ = build(tmp_path, {"max_token_hours": 3})
    with TestClient(app.app, base_url=PUBLIC, follow_redirects=False) as client:
        http = Recorder(client)
        client_id = register(http).json()["client_id"]
        req, verifier, _ = start_authorization(http, client_id)
        location = login(http, req, "ana.demo", PASS_ANA).headers["location"]
        code = urllib.parse.parse_qs(urllib.parse.urlsplit(location).query)["code"][0]
        assert exchange(http, client_id, code, verifier).json()["expires_in"] == 3 * 3600


def test_token_absolute_limit(tmp_path):
    app, sim, clock, _ = build(tmp_path, {"max_token_hours": 1})
    with TestClient(app.app, base_url=PUBLIC, follow_redirects=False) as client:
        http = Recorder(client)
        token, _ = connect(http, "ana.demo", PASS_ANA)
        sid = mcp_session(http, token)
        for _ in range(3):
            clock.advance(20 * 60 - 1)
            _, body = call_tool(http, token, sid, "get_activity", {"activity_code": 1})
            assert tool_result(body)["ActivityCode"] == 1
        clock.advance(10)                # past one hour from login, though active
        resp, _ = call_tool(http, token, sid, "get_activity", {"activity_code": 1})
        assert resp.status_code == 401


def test_session_closed_in_sap_invalidates_token(env):
    token, _ = connect(env.http, "ana.demo", PASS_ANA)
    sid = mcp_session(env.http, token)
    env.sim.end_sessions_of("ana.demo")
    resp, body = call_tool(env.http, token, sid, "get_activity", {"activity_code": 1})
    assert resp.status_code == 200 and body["result"]["isError"]
    assert "reconnect" in body["result"]["content"][0]["text"]
    resp, _ = call_tool(env.http, token, sid, "get_activity", {"activity_code": 1})
    assert resp.status_code == 401
    assert env.org.store.active_users() == []
    # No re-login was attempted: only the original login reached SAP.
    assert env.sim.active_users() == []


def test_refresh_tokens_are_refused(env):
    _, client_id = connect(env.http, "ana.demo", PASS_ANA)
    resp = env.http.post("/token", data={"grant_type": "refresh_token",
                                         "refresh_token": "anything", "client_id": client_id})
    assert resp.status_code == 400
    assert resp.json()["error"] == "invalid_grant"


def test_authorization_code_is_single_use(env):
    client_id = register(env.http).json()["client_id"]
    req, verifier, _ = start_authorization(env.http, client_id)
    location = login(env.http, req, "ana.demo", PASS_ANA).headers["location"]
    code = urllib.parse.parse_qs(urllib.parse.urlsplit(location).query)["code"][0]
    assert exchange(env.http, client_id, code, "wrong-verifier-" + "x" * 40).status_code == 400
    assert exchange(env.http, client_id, code, verifier).status_code == 200
    assert exchange(env.http, client_id, code, verifier).status_code == 400


def test_whitelist_registers_only_configured_tools(env):
    token, _ = connect(env.http, "ana.demo", PASS_ANA)
    sid = mcp_session(env.http, token)
    assert tool_names(env.http, token, sid) == sorted([
        "list_recent_activities", "get_activity", "get_employee",
        "list_production_orders", "get_production_order", "operator_hours_report",
        "get_item_inventory", "list_inventory", "list_item_batches", "find_batch",
        "list_expiring_batches", "list_batch_cost_movements", "operator_bonus_report",
        "operator_quality_report", "responsible_team_report"])
    # Without bonus rules the bonus tools answer that they are not configured.
    _, body = call_tool(env.http, token, sid, "operator_bonus_report",
                        {"date_from": "2026-11-01", "date_to": "2026-11-30", "level": "A"})
    assert "not configured" in json.dumps(body, ensure_ascii=False)
    # The inventory tools run with the user's own session, through the
    # internal batch queries only (run_approved_query stays unavailable).
    _, body = call_tool(env.http, token, sid, "find_batch", {"batch_number": "LOT-100"})
    assert tool_result(body)["count"] == 2
    _, body = call_tool(env.http, token, sid, "get_item_inventory",
                        {"item": "SAMPLE-RGT-02"})
    assert tool_result(body)["totals"]["in_stock"] == 19
    _, body = call_tool(env.http, token, sid, "list_batch_cost_movements",
                        {"date_from": "2026-06-01", "date_to": "2026-12-31",
                         "item": "SAMPLE-RGT-01"})
    assert tool_result(body)["totals"]["movements"] == 9
    for name in ("check_availability_for_customer", "reserve_demo_availability",
                 "preview_sales_quotation", "identify_customer", "run_approved_query",
                 "get_business_partner", "list_open_sales_orders"):
        _, body = call_tool(env.http, token, sid, name, {})
        assert "error" in body or body["result"].get("isError"), name


def test_whitelist_can_narrow_and_rejects_unknown_names(tmp_path):
    app, *_ = build(tmp_path, {"tools": ["get_activity"]})
    with TestClient(app.app, base_url=PUBLIC, follow_redirects=False) as client:
        http = Recorder(client)
        token, _ = connect(http, "ana.demo", PASS_ANA)
        assert tool_names(http, token, mcp_session(http, token)) == ["get_activity"]
    for tools in (["get_activity", "check_availability_for_customer"],
                  ["run_approved_query"], []):
        with pytest.raises(OrgConfigError):
            org_settings_from_dict({"public_url": PUBLIC, "tools": tools}, ROOT)


def test_operator_hours_report_uses_the_users_session_and_permissions(env):
    token_a, _ = connect(env.http, "ana.demo", PASS_ANA)
    token_l, _ = connect(env.http, "luis.demo", PASS_LUIS)
    sid_a, sid_l = mcp_session(env.http, token_a), mcp_session(env.http, token_l)
    env.sim.denied["luis.demo"] = {"Activities"}
    args = {"date_from": "2026-10-01", "date_to": "2026-10-30"}
    _, ok = call_tool(env.http, token_a, sid_a, "operator_hours_report", args)
    assert tool_result(ok)["totals"]["activities"] > 0
    _, denied = call_tool(env.http, token_l, sid_l, "operator_hours_report", args)
    assert denied["result"]["isError"]
    text = denied["result"]["content"][0]["text"]
    assert "does not have permission to see this information" in text
    assert "-5006" not in text and "403" not in text
    calls = [e for e in audit_lines(env) if e.get("tool") == "operator_hours_report"]
    assert [(e["sap_user"], e["result"]) for e in calls] == [("ana.demo", "ok"),
                                                             ("luis.demo", "error")]


def test_get_employee_returns_only_first_and_last_name(env):
    token, _ = connect(env.http, "ana.demo", PASS_ANA)
    sid = mcp_session(env.http, token)
    env.sim.served.clear()
    _, body = call_tool(env.http, token, sid, "get_employee", {"employee_id": 2})
    result = tool_result(body)
    # Every answer says which company database it comes from.
    assert result.pop("database") == {"company_db": "SIMULATED", "label": "SIMULATED",
                                      "test_database": False}
    assert result == {"FirstName": "Mateo", "LastName": "Quintanilla"}


# --------------------------------------------------------------------------- #
# Per-user lockout: 3 consecutive SAP-rejected logins, persistent, no expiry
# --------------------------------------------------------------------------- #
LOCKED_TEXT = ("This user is locked out of this connector after several failed attempts. "
               "Contact IT to unlock it.")
PASSWORD_EXPIRED_TEXT = ("Your SAP password has expired. Change it in SAP and connect again "
                         "from Claude.")


def sap_logins(e, user):
    return e.sim.login_attempts.count(user)


def fail_times(e, user, times, ip=None):
    return [login_attempt_ip(e, user, "wrong-password-1", ip) for _ in range(times)]


def login_attempt_ip(e, user, password, ip=None):
    client_id = register(e.http).json()["client_id"]
    req, _, _ = start_authorization(e.http, client_id)
    return login(e.http, req, user, password, ip=ip)


def test_three_failures_lock_the_user_and_sap_never_sees_a_fourth(env):
    first, second, third = fail_times(env, "ana.demo", 3)
    for resp in (first, second):          # below the limit: only the generic message
        assert resp.status_code == 401
        assert GENERIC_FAILURE in resp.text and LOCKED_TEXT not in resp.text
    assert third.status_code == 403 and LOCKED_TEXT in third.text
    assert sap_logins(env, "ana.demo") == 3
    # Right password, other IPs, other spelling: still locked, SAP not called.
    for user, ip in (("ana.demo", None), ("ANA.DEMO", "203.0.113.9"), (" Ana.Demo ", "198.51.100.4")):
        resp = login_attempt_ip(env, user, PASS_ANA, ip)
        assert resp.status_code == 403 and LOCKED_TEXT in resp.text
        assert "location" not in resp.headers
    assert sap_logins(env, "ana.demo") == 3
    events = audit_lines(env)
    assert [e["failures"] for e in events if e["event"] == "login_failed"] == [1, 2, 3]
    assert [e["event"] for e in events].count("user_locked") == 1
    assert [e.get("reason") for e in events if e["event"] == "login_blocked"] == ["user_locked"] * 3
    assert PASS_ANA not in json.dumps(events)
    # Other users are not affected.
    assert login_attempt_ip(env, "luis.demo", PASS_LUIS).status_code == 302


def test_lock_survives_restart_and_time(tmp_path):
    with org_env(tmp_path) as e:
        fail_times(e, "ana.demo", 3)
    lock_file = tmp_path / "org_data" / "login_failures.json"
    assert json.loads(lock_file.read_text(encoding="utf-8"))["users"]["ana.demo"]["failures"] == 3
    with org_env(tmp_path) as e:          # a new process: same data_dir
        e.rate_clock.advance(365 * 24 * 3600)
        e.clock.advance(365 * 24 * 3600)
        resp = login_attempt_ip(e, "ana.demo", PASS_ANA)
        assert resp.status_code == 403 and LOCKED_TEXT in resp.text
        assert sap_logins(e, "ana.demo") == 0


def test_failures_do_not_expire_but_success_resets_them(tmp_path):
    with org_env(tmp_path) as e:
        fail_times(e, "ana.demo", 2)
    with org_env(tmp_path) as e:          # restarted, much later: still 2 of 3
        e.rate_clock.advance(30 * 24 * 3600)
        assert e.org.lockout.failures("ana.demo") == 2
        assert login_attempt_ip(e, "ana.demo", PASS_ANA).status_code == 302   # resets
        assert e.org.lockout.failures("ana.demo") == 0
        first, second = fail_times(e, "ana.demo", 2)
        assert first.status_code == second.status_code == 401             # count from 0
        # Right password again: accepted by SAP (409 = session limit, since the
        # first login still holds ana's only session) and the counter resets.
        assert login_attempt_ip(e, "ana.demo", PASS_ANA).status_code == 409
        assert e.org.lockout.failures("ana.demo") == 0


def test_denials_before_sap_do_not_count(tmp_path):
    with org_env(tmp_path, {"allowed_users": ["ana.demo"]}) as e:
        for _ in range(4):
            login_attempt_ip(e, "luis.demo", PASS_LUIS)       # not in allowed_users
            login_attempt_ip(e, "ana.demo", "")               # empty password
        assert e.org.lockout.snapshot() == {}
        assert login_attempt_ip(e, "ana.demo", PASS_ANA).status_code == 302


def test_parallel_submits_cannot_pass_the_limit(env):
    """Attempts of one user are serialized: never more SAP logins than the limit."""
    import concurrent.futures

    reqs = []
    for _ in range(8):
        client_id = register(env.http).json()["client_id"]
        reqs.append(start_authorization(env.http, client_id)[0])
    with concurrent.futures.ThreadPoolExecutor(8) as pool:
        list(pool.map(lambda r: login(env.http, r, "ana.demo", "wrong-password-1"), reqs))
    assert sap_logins(env, "ana.demo") == 3


def run_lockout_cli(tmp_path, *args):
    from src.org.lockout import _main

    config = tmp_path / "org.toml"
    config.write_text(
        f'[org]\npublic_url = "{PUBLIC}"\n'
        f'audit_dir = "{(tmp_path / "logs").as_posix()}"\n'
        f'data_dir = "{(tmp_path / "org_data").as_posix()}"\n', encoding="utf-8")
    return _main([*args, "--config", str(config)])


def test_unlock_releases_the_user_and_is_audited(tmp_path, capsys):
    with org_env(tmp_path) as e:
        fail_times(e, "ana.demo", 3)
        assert run_lockout_cli(tmp_path, "list") == 0
        assert "ana.demo" in capsys.readouterr().out
        # Unlocked from another process while the service runs.
        assert run_lockout_cli(tmp_path, "unlock", "ANA.DEMO") == 0
        assert "had 3 failed login(s), was LOCKED" in capsys.readouterr().out
        assert login_attempt_ip(e, "ana.demo", PASS_ANA).status_code == 302
        unlocked = [x for x in audit_lines(e) if x["event"] == "user_unlocked"]
        assert len(unlocked) == 1
        assert unlocked[0]["sap_user"] == "ANA.DEMO" and unlocked[0]["previous_failures"] == 3
        assert unlocked[0]["was_locked"] is True and unlocked[0]["by"]


def test_expired_password_gives_its_message_and_does_not_count(env):
    env.sim.expired_passwords.add("ana.demo")
    for _ in range(4):
        resp = login_attempt_ip(env, "ana.demo", PASS_ANA)
        assert resp.status_code == 403 and PASSWORD_EXPIRED_TEXT in resp.text
        assert GENERIC_FAILURE not in resp.text and "Password has expired" not in resp.text
    assert env.org.lockout.failures("ana.demo") == 0
    assert sap_logins(env, "ana.demo") == 4               # never locked by it
    reasons = [x.get("reason") for x in audit_lines(env) if x["event"] == "login_failed"]
    assert reasons == ["password_expired"] * 4
    # Once changed in SAP, the user signs in.
    env.sim.expired_passwords.clear()
    assert login_attempt_ip(env, "ana.demo", PASS_ANA).status_code == 302


def test_unreadable_lockout_file_fails_closed(env):
    env.org.lockout.path.parent.mkdir(parents=True, exist_ok=True)
    env.org.lockout.path.write_text("not json", encoding="utf-8")
    resp = login_attempt_ip(env, "ana.demo", PASS_ANA)
    assert resp.status_code == 503 and sap_logins(env, "ana.demo") == 0


def test_user_failure_limit_never_above_four():
    for value in (5, 0):
        with pytest.raises(OrgConfigError):
            org_settings_from_dict({"public_url": PUBLIC, "login_max_failures_per_user": value},
                                   ROOT)
    assert org_settings_from_dict({"public_url": PUBLIC}, ROOT).login_max_failures_per_user == 3


# --------------------------------------------------------------------------- #
# Who may sign in: blocked_users, allowed_users, SAP superusers
# --------------------------------------------------------------------------- #
PASS_MANAGER = "Sentinel-Manager-4m$Lq8"
GENERIC_FAILURE = "Incorrect user name or password."
ACCESS_DENIED = "This SAP user does not have access to this connector. Contact IT."


@contextmanager
def org_env(tmp_path, org_overrides=None, users=None):
    app, sim, clock, rate_clock = build(tmp_path, org_overrides, users=users)
    with TestClient(app.app, base_url=PUBLIC, follow_redirects=False,
                    client=("127.0.0.1", 50000)) as client:
        yield SimpleNamespace(org=app, sim=sim, clock=clock, rate_clock=rate_clock,
                              http=Recorder(client), tmp=tmp_path)


def set_sap_users(sim, rows):
    """Add invented SAP user records (Users: UserCode, Superuser) to the simulator."""
    users = sim.rows("Users")
    for n, (code, superuser) in enumerate(rows, start=900):
        users.append({"InternalKey": n, "UserCode": code, "UserName": code,
                      "Superuser": superuser})


def login_attempt(e, user, password):
    client_id = register(e.http).json()["client_id"]
    req, _, _ = start_authorization(e.http, client_id)
    return login(e.http, req, user, password)


def assert_generic_failure(e, resp, wrong_password_page):
    assert resp.status_code == 401
    assert "location" not in resp.headers
    assert GENERIC_FAILURE in resp.text
    # Same page as a wrong password: nothing tells the user why.
    strip = lambda text: re.sub(r'name="req" value="[^"]*"', "", text)   # noqa: E731
    assert strip(resp.text) == strip(wrong_password_page.text)


def denied_events(e):
    return [x for x in audit_lines(e) if x["event"] == "login_denied"]


def test_blocked_user_is_refused_case_insensitively_without_calling_sap(tmp_path):
    users = {**USERS, "Manager": PASS_MANAGER}
    with org_env(tmp_path, users=users) as e:
        wrong = login_attempt(e, "ana.demo", "wrong-password-1")
        logins_before = e.sim._counter
        for name in ("manager", "MANAGER", " Manager "):
            resp = login_attempt(e, name, PASS_MANAGER)     # right password, still refused
            assert_generic_failure(e, resp, wrong)
        assert e.sim._counter == logins_before           # SAP /Login was never called
        assert e.org.store.active_users() == []
        events = denied_events(e)
        assert [x["reason"] for x in events] == ["blocked_user"] * 3
        assert PASS_MANAGER not in json.dumps(audit_lines(e))
        # Other users are not affected.
        assert login_attempt(e, "ana.demo", PASS_ANA).status_code == 302


def test_blocked_users_list_is_configurable(tmp_path):
    with org_env(tmp_path, {"blocked_users": ["LUIS.demo"]}) as e:
        wrong = login_attempt(e, "ana.demo", "wrong-password-1")
        assert_generic_failure(e, login_attempt(e, "luis.demo", PASS_LUIS), wrong)
        assert [x["reason"] for x in denied_events(e)] == ["blocked_user"]
        assert login_attempt(e, "ana.demo", PASS_ANA).status_code == 302


def test_allowed_users_lets_only_those_users_in(tmp_path):
    with org_env(tmp_path, {"allowed_users": ["Ana.Demo"]}) as e:
        wrong = login_attempt(e, "ana.demo", "wrong-password-1")
        logins_before = e.sim._counter
        assert_generic_failure(e, login_attempt(e, "luis.demo", PASS_LUIS), wrong)
        assert e.sim._counter == logins_before
        assert [x["reason"] for x in denied_events(e)] == ["not_in_allowed_users"]
        assert login_attempt(e, "ANA.DEMO", PASS_ANA).status_code == 401   # wrong case in SAP
        assert login_attempt(e, "ana.demo", PASS_ANA).status_code == 302


def test_blocked_users_wins_over_allowed_users(tmp_path):
    with org_env(tmp_path, {"allowed_users": ["ana.demo"],
                            "blocked_users": ["ana.demo"]}) as e:
        assert login_attempt(e, "ana.demo", PASS_ANA).status_code == 401
        assert [x["reason"] for x in denied_events(e)] == ["blocked_user"]


def assert_access_denied(resp):
    """Right password, user refused by policy: only the owner sees this page."""
    assert resp.status_code == 403
    assert "location" not in resp.headers
    assert ACCESS_DENIED in resp.text
    assert GENERIC_FAILURE not in resp.text


def test_superuser_is_refused_and_its_session_closed(env):
    set_sap_users(env.sim, [("LUIS.DEMO", "tYES"), ("ana.demo", "tNO")])
    # Wrong password of the superuser: SAP rejects it, generic message.
    wrong = login_attempt(env, "luis.demo", "wrong-password-1")
    assert wrong.status_code == 401
    assert GENERIC_FAILURE in wrong.text and ACCESS_DENIED not in wrong.text
    assert denied_events(env) == []
    resp = login_attempt(env, "luis.demo", PASS_LUIS)
    assert_access_denied(resp)
    assert PASS_LUIS not in resp.text
    assert env.sim.logouts == ["luis.demo"]              # the SAP session was closed
    assert env.sim.active_users() == []
    assert env.org.store.active_users() == []
    assert [x["reason"] for x in denied_events(env)] == ["superuser"]
    # Only GET requests were made with the refused session.
    assert {m for u, m, _ in env.sim.served if u == "luis.demo"} == {"GET"}
    # A regular user signs in and the check is recorded as done.
    assert login_attempt(env, "ana.demo", PASS_ANA).status_code == 302
    ok = [x for x in audit_lines(env) if x["event"] == "login_ok"]
    assert ok[-1]["superuser_check"] == "ok"


def test_allowed_superuser_signs_in_and_others_are_refused(tmp_path):
    with org_env(tmp_path, {"blocked_users": [], "allowed_superusers": ["LUIS.demo"]}) as e:
        set_sap_users(e.sim, [("luis.demo", "tYES"), ("ana.demo", "tYES")])
        assert login_attempt(e, "luis.demo", PASS_LUIS).status_code == 302
        ok = [x for x in audit_lines(e) if x["event"] == "login_ok"]
        assert ok[-1]["superuser_check"] == "allowed_superuser"
        # A superuser not in the list is still refused and its session closed.
        assert_access_denied(login_attempt(e, "ana.demo", PASS_ANA))
        assert [x["reason"] for x in denied_events(e)] == ["superuser"]
        assert "ana.demo" in e.sim.logouts


def test_allowed_superuser_still_obeys_the_lists(tmp_path):
    with org_env(tmp_path, {"allowed_superusers": ["luis.demo"],
                            "blocked_users": ["luis.demo"]}) as e:
        set_sap_users(e.sim, [("luis.demo", "tYES")])
        assert login_attempt(e, "luis.demo", PASS_LUIS).status_code == 401
        assert [x["reason"] for x in denied_events(e)] == ["blocked_user"]


@pytest.mark.parametrize("deny_users_read", [True, False])
def test_unreadable_user_record_falls_back_to_the_lists(env, deny_users_read):
    if deny_users_read:
        env.sim.denied["ana.demo"] = {"Users"}           # 403 on /Users
    # else: ana.demo has no record in Users (not found).
    assert login_attempt(env, "ana.demo", PASS_ANA).status_code == 302
    ok = [x for x in audit_lines(env) if x["event"] == "login_ok"]
    assert ok[-1]["superuser_check"] == "unavailable"
    assert denied_events(env) == []


def test_user_lists_config_validation(tmp_path):
    settings = org_settings_from_dict({"public_url": PUBLIC}, ROOT)
    assert settings.blocked_users == {"manager"} and settings.allowed_users == frozenset()
    assert settings.login_denial("MANAGER") == "blocked_user"
    assert settings.login_denial("ana.demo") is None
    assert settings.allowed_superusers == frozenset()
    assert org_settings_from_dict({"public_url": PUBLIC, "blocked_users": []},
                                  ROOT).login_denial("manager") is None
    for bad in ({"blocked_users": "manager"}, {"allowed_users": ["ok", " "]},
                {"allowed_superusers": "manager"}):
        with pytest.raises(OrgConfigError):
            org_settings_from_dict({"public_url": PUBLIC, **bad}, ROOT)


def test_login_limit_per_ip(env):
    client_id = register(env.http).json()["client_id"]
    req, _, _ = start_authorization(env.http, client_id)
    for n in range(10):      # different users, same IP
        login(env.http, req, f"user{n}.demo", "bad-password-1", ip="198.51.100.7")
    blocked = login(env.http, req, "ana.demo", PASS_ANA, ip="198.51.100.7")
    assert blocked.status_code == 429
    ok = login(env.http, req, "ana.demo", PASS_ANA, ip="198.51.100.8")
    assert ok.status_code == 302


def test_cloudflare_ip_header_trusted_only_from_loopback(tmp_path):
    app, *_ = build(tmp_path)
    with TestClient(app.app, base_url=PUBLIC, follow_redirects=False,
                    client=("192.0.2.50", 1234)) as client:
        http = Recorder(client)
        client_id = register(http).json()["client_id"]
        req, _, _ = start_authorization(http, client_id)
        for n in range(10):  # a spoofed header per attempt must not dodge the IP limit
            login(http, req, f"user{n}.demo", "bad-password-1", ip=f"203.0.113.{n}")
        assert login(http, req, "ana.demo", PASS_ANA, ip="203.0.113.200").status_code == 429


@pytest.mark.parametrize("uri", ["https://evil.example/callback",
                                 "http://localhost:3000/callback"])
def test_registration_rejects_redirects_not_allowed(env, uri):
    resp = register(env.http, uri)
    assert resp.status_code == 400
    assert resp.json()["error"] == "invalid_redirect_uri"


def test_localhost_redirect_only_with_dev_flag(tmp_path):
    app, *_ = build(tmp_path, {"allow_localhost_redirects": True})
    with TestClient(app.app, base_url=PUBLIC, follow_redirects=False) as client:
        assert register(client, "http://localhost:3000/callback").status_code == 201
        assert register(client, "http://evil.example/callback").status_code == 400


def test_login_page_texts_and_headers(env):
    client_id = register(env.http).json()["client_id"]
    req, _, _ = start_authorization(env.http, client_id)
    page = env.http.get("/login", params={"req": req})
    assert page.status_code == 200
    for text in ('<html lang="en">', "SAP Business One sign-in",
                 "Sign in with your SAP Business One user and password. "
                 "This access is read-only.",
                 "Your password is used once to open your SAP session. It is not stored.",
                 "Sign in"):
        assert text in page.text
    assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
    assert page.headers["referrer-policy"] == "same-origin"   # never "no-referrer"
    forged = env.http.get("/login", params={"req": "forged"})
    assert forged.status_code == 403 and EXPIRED_TEXT in forged.text
    # A cross-site POST is refused, in the page template.
    resp = env.http.post("/login", data={"req": req, "username": "ana.demo",
                                         "password": PASS_ANA},
                         headers={"Origin": "https://evil.example"})
    assert resp.status_code == 403
    assert "SAP Business One sign-in" in resp.text and "Forbidden" not in resp.text
    assert env.sim.active_users() == []            # SAP /Login never called


def test_login_language_and_texts_come_from_the_config(tmp_path):
    # Spanish localization example (the only Spanish allowed besides config.example.toml).
    app, *_ = build(tmp_path, {"login": {"lang": "es-SV", "title": "Acceso a SAP"}})
    with TestClient(app.app, base_url=PUBLIC, follow_redirects=False) as client:
        client_id = register(client).json()["client_id"]
        req, _, _ = start_authorization(client, client_id)
        page = client.get("/login", params={"req": req})
        assert '<html lang="es-SV">' in page.text and "Acceso a SAP" in page.text
    for bad in ("", "e", "es SV", 'en" onload="x', "english-language-tag"):
        with pytest.raises(OrgConfigError, match="lang"):
            org_settings_from_dict({"public_url": PUBLIC, "login": {"lang": bad}}, ROOT)
    with pytest.raises(OrgConfigError, match="unknown keys"):
        org_settings_from_dict({"public_url": PUBLIC, "login": {"language": "es"}}, ROOT)


def test_spanish_localization_example_covers_every_login_text():
    import tomllib
    from src.org.config import DEFAULT_LOGIN_TEXTS
    lines = (ROOT / "config.example.toml").read_text(encoding="utf-8").splitlines()
    start = lines.index("# Example: Spanish localization (uncomment to use)") + 1
    block = []
    for line in lines[start:]:
        if not line.startswith("# "):
            break
        block.append(line[2:])
    texts = tomllib.loads("\n".join(block))["org"]["login"]
    assert set(texts) == set(DEFAULT_LOGIN_TEXTS) and texts["lang"] == "es"
    settings = org_settings_from_dict({"public_url": PUBLIC, "login": texts}, ROOT)
    assert settings.login_texts == texts


@pytest.mark.parametrize("logo_name", ["logo.png", "logo-Brand.png"])
def test_custom_template_dir_and_logo(tmp_path, logo_name):
    folder = tmp_path / "brand"
    folder.mkdir()
    (folder / "login.html").write_text("<html><body>CUSTOM $title $logo $error"
                                       "<form><input name=req value=\"$req\"></form>"
                                       "</body></html>", encoding="utf-8")
    (folder / logo_name).write_bytes(b"\x89PNG\r\n\x1a\nfake")
    app, *_ = build(tmp_path, {"login_template_dir": str(folder)})
    with TestClient(app.app, base_url=PUBLIC, follow_redirects=False) as client:
        client_id = register(client).json()["client_id"]
        req, _, _ = start_authorization(client, client_id)
        page = client.get("/login", params={"req": req})
        assert "CUSTOM SAP Business One sign-in" in page.text and 'src="/login/logo"' in page.text
        logo = client.get("/login/logo")
        assert logo.status_code == 200 and logo.headers["content-type"] == "image/png"
        assert logo.content.startswith(b"\x89PNG")


# --------------------------------------------------------------------------- #
# Behind the Cloudflare tunnel: public Host/Origin, connection from 127.0.0.1
# --------------------------------------------------------------------------- #
EXPIRED_TEXT = "Your sign-in expired. Connect again from Claude."
TUNNEL_PUBLIC = "https://quiet-river-example.trycloudflare.com"


@pytest.fixture
def tunnel(tmp_path):
    """The app as cloudflared reaches it: plain http on 127.0.0.1, but with the
    public Host header and browser headers of the https public URL."""
    app, sim, clock, rate_clock = build(tmp_path, {"public_url": TUNNEL_PUBLIC})
    host = TUNNEL_PUBLIC.split("://", 1)[1]
    with TestClient(app.app, base_url="http://127.0.0.1:8765", follow_redirects=False,
                    client=("127.0.0.1", 50123), headers={"Host": host}) as client:
        yield SimpleNamespace(org=app, sim=sim, clock=clock, http=Recorder(client),
                              tmp=tmp_path)


def _browser_post(http, req, user, password, ip, **headers):
    """A form POST the way a browser sends it from the public login page."""
    base = {"CF-Connecting-IP": ip, "Sec-Fetch-Site": "same-origin",
            "Sec-Fetch-Mode": "navigate", "Content-Type": "application/x-www-form-urlencoded"}
    base.update(headers)
    return http.post("/login", data={"req": req, "username": user, "password": password},
                     headers={k: v for k, v in base.items() if v is not None})


@pytest.mark.parametrize("origin_headers", [
    {"Origin": TUNNEL_PUBLIC, "Referer": None},                       # normal browser
    {"Origin": "null", "Referer": None},                              # Origin hidden
    {"Origin": "null", "Referer": TUNNEL_PUBLIC + "/login?req=x"},    # Referer present
    {"Origin": None, "Referer": None},                                # no Origin at all
], ids=["origin", "origin-null", "null-with-referer", "no-origin"])
def test_login_behind_tunnel_completes_to_claude(tunnel, origin_headers):
    http = tunnel.http
    meta = http.get("/.well-known/oauth-protected-resource/mcp").json()
    assert meta["resource"] == TUNNEL_PUBLIC + "/mcp"
    client_id = register(http).json()["client_id"]
    resp = http.get("/authorize", params={
        "response_type": "code", "client_id": client_id, "redirect_uri": REDIRECT,
        "code_challenge": "A" * 43, "code_challenge_method": "S256", "state": "st1",
        "resource": TUNNEL_PUBLIC + "/mcp"})
    assert resp.headers["location"].startswith(TUNNEL_PUBLIC + "/login?req=")
    req = urllib.parse.parse_qs(urllib.parse.urlsplit(resp.headers["location"]).query)["req"][0]
    assert http.get("/login", params={"req": req}).status_code == 200

    done = _browser_post(http, req, "ana.demo", PASS_ANA, "198.51.100.23", **origin_headers)
    assert done.status_code == 302, done.text
    location = done.headers["location"]
    assert location.startswith(REDIRECT + "?")
    query = urllib.parse.parse_qs(urllib.parse.urlsplit(location).query)
    assert query["state"] == ["st1"] and query["code"]
    assert "set-cookie" not in done.headers        # the form needs no cookie
    ok = [e for e in audit_lines(tunnel) if e["event"] == "login_ok"]
    assert ok and ok[0]["ip"] == "198.51.100.23"   # CF-Connecting-IP from the tunnel


def test_full_flow_behind_tunnel_reaches_mcp(tunnel):
    """Login, token and an MCP tool call, all with the public Host header."""
    token, _ = connect(tunnel.http, "ana.demo", PASS_ANA, TUNNEL_PUBLIC)
    sid = mcp_session(tunnel.http, token)
    resp, body = call_tool(tunnel.http, token, sid, "list_recent_activities", {"top": 1})
    assert resp.status_code == 200 and not body["result"].get("isError")


@pytest.mark.parametrize("origin_headers", [
    {"Origin": "https://evil.example"},
    {"Origin": "http://127.0.0.1:8765"},                   # local origin is not the public one
    {"Origin": "null", "Referer": "https://evil.example/page"},
    {"Origin": "null", "Sec-Fetch-Site": "cross-site"},
], ids=["evil", "local-origin", "null-evil-referer", "null-cross-site"])
def test_cross_site_login_behind_tunnel_is_refused(tunnel, origin_headers):
    http = tunnel.http
    client_id = register(http).json()["client_id"]
    req, _, _ = start_authorization(http, client_id, TUNNEL_PUBLIC)
    resp = _browser_post(http, req, "ana.demo", PASS_ANA, "198.51.100.24", **origin_headers)
    assert resp.status_code == 403
    assert "SAP Business One sign-in" in resp.text and "Forbidden" not in resp.text
    assert tunnel.sim.active_users() == []         # SAP /Login never called
    rejected = [e for e in audit_lines(tunnel) if e["event"] == "login_rejected"]
    assert rejected[0]["reason"] == "cross_origin" and rejected[0]["ip"] == "198.51.100.24"
    assert PASS_ANA not in json.dumps(audit_lines(tunnel))


def test_expired_login_request_shows_message_in_template(tunnel):
    http = tunnel.http
    client_id = register(http).json()["client_id"]
    req, _, _ = start_authorization(http, client_id, TUNNEL_PUBLIC)
    tunnel.clock.advance(11 * 60)                  # pending authorization lasts 10 min
    resp = _browser_post(http, req, "ana.demo", PASS_ANA, "198.51.100.25",
                         Origin=TUNNEL_PUBLIC)
    assert resp.status_code == 403
    assert EXPIRED_TEXT in resp.text and "SAP Business One sign-in" in resp.text
    assert "<form" in resp.text                    # rendered with the page template
    # An invalid (unknown) request id gets the same page.
    bad = _browser_post(http, "not-a-real-request", "ana.demo", PASS_ANA, "198.51.100.25",
                        Origin=TUNNEL_PUBLIC)
    assert bad.status_code == 403 and EXPIRED_TEXT in bad.text
    assert tunnel.sim.active_users() == []         # SAP never contacted


def test_mcp_dns_rebinding_allows_public_and_local_hosts(tunnel):
    http = tunnel.http
    host = TUNNEL_PUBLIC.split("://", 1)[1]
    token, _ = connect(http, "ana.demo", PASS_ANA, TUNNEL_PUBLIC)
    for headers in ({"Host": host, "Origin": TUNNEL_PUBLIC},
                    {"Host": "127.0.0.1:8765"}, {"Host": "localhost:8765"},
                    {"Host": "127.0.0.1:8765", "Origin": "http://127.0.0.1:8765"}):
        resp = http.post("/mcp", content=json.dumps({
            "jsonrpc": "2.0", "id": next(_REQUEST_IDS), "method": "initialize", "params": {
                "protocolVersion": PROTOCOL, "capabilities": {},
                "clientInfo": {"name": "t", "version": "1"}}}),
            headers={"Accept": "application/json, text/event-stream",
                     "Content-Type": "application/json", "MCP-Protocol-Version": PROTOCOL,
                     "Authorization": f"Bearer {token}", **headers})
        assert resp.status_code == 200, (headers, resp.status_code, resp.text)
    evil = http.post("/mcp", content="{}", headers={
        "Content-Type": "application/json", "Authorization": f"Bearer {token}",
        "Origin": "https://evil.example"})
    assert evil.status_code == 403


def _csp(resp):
    return {part.strip().split(" ", 1)[0]: part.strip().split(" ")[1:]
            for part in resp.headers["content-security-policy"].split(";")}


def test_csp_form_action_allows_claude_redirect_origins(tunnel):
    http = tunnel.http
    client_id = register(http).json()["client_id"]
    req, _, _ = start_authorization(http, client_id, TUNNEL_PUBLIC)
    page = http.get("/login", params={"req": req})
    csp = _csp(page)
    assert csp["form-action"] == ["'self'", "https://claude.ai", "https://claude.com"]
    assert csp["script-src"] == ["'self'"] and csp["default-src"] == ["'none'"]
    assert csp["frame-ancestors"] == ["'none'"]
    # The 302 to Claude carries the same policy, and its target is allowed by it.
    done = _browser_post(http, req, "ana.demo", PASS_ANA, "198.51.100.30", Origin=TUNNEL_PUBLIC)
    assert done.status_code == 302
    target = urllib.parse.urlsplit(done.headers["location"])
    assert f"{target.scheme}://{target.netloc}" in _csp(done)["form-action"]
    ok = [e for e in audit_lines(tunnel) if e["event"] == "login_ok"][0]
    assert ok["redirect_status"] == 302 and ok["redirect_origin"] == "https://claude.ai"
    code = urllib.parse.parse_qs(target.query)["code"][0]
    assert code not in json.dumps(audit_lines(tunnel))


def test_csp_form_action_follows_configured_redirects(tmp_path):
    app, *_ = build(tmp_path, {"allowed_redirect_uris": [
        "https://chat.example.org/oauth/cb", "https://chat.example.org/other",
        "https://second.example.net:8443/cb"]})
    with TestClient(app.app, base_url=PUBLIC, follow_redirects=False) as client:
        page = client.get("/login", params={"req": "x"})
        assert _csp(page)["form-action"] == [
            "'self'", "https://chat.example.org", "https://second.example.net:8443"]
        assert "https://claude.ai" not in page.headers["content-security-policy"]


def test_second_submit_after_success_says_already_completed(tunnel):
    http = tunnel.http
    client_id = register(http).json()["client_id"]
    req, _, _ = start_authorization(http, client_id, TUNNEL_PUBLIC)
    first = _browser_post(http, req, "ana.demo", PASS_ANA, "198.51.100.31", Origin=TUNNEL_PUBLIC)
    assert first.status_code == 302
    again = _browser_post(http, req, "ana.demo", PASS_ANA, "198.51.100.31",
                          Origin=TUNNEL_PUBLIC)
    assert again.status_code == 409
    assert ("This sign-in is already complete. You can close this window and go back to "
            "Claude.") in again.text
    assert EXPIRED_TEXT not in again.text
    assert http.get("/login", params={"req": req}).status_code == 409
    assert tunnel.sim.active_users() == ["ana.demo"]      # no second SAP session
    # After the pending window it falls back to "expired".
    tunnel.clock.advance(11 * 60)
    late = http.get("/login", params={"req": req})
    assert late.status_code == 403 and EXPIRED_TEXT in late.text


def test_submit_button_script_is_external_and_allowed_by_csp(tunnel):
    http = tunnel.http
    client_id = register(http).json()["client_id"]
    req, _, _ = start_authorization(http, client_id, TUNNEL_PUBLIC)
    page = http.get("/login", params={"req": req})
    assert '<script src="/login/login.js" defer></script>' in page.text
    # No inline script anywhere (the CSP has no 'unsafe-inline' or nonce for scripts).
    assert page.text.count("<script") == 1
    script = http.get("/login/login.js")
    assert script.status_code == 200
    assert script.headers["content-type"].startswith("text/javascript")
    assert "disabled = true" in script.text and "submit" in script.text


def test_custom_template_without_scripts_placeholder_still_gets_script(tmp_path):
    folder = tmp_path / "brand"
    folder.mkdir()
    (folder / "login.html").write_text("<html><body>$title<form method=post action=/login>"
                                       "<button>$button</button></form></body></html>",
                                       encoding="utf-8")
    app, *_ = build(tmp_path, {"login_template_dir": str(folder)})
    with TestClient(app.app, base_url=PUBLIC, follow_redirects=False) as client:
        page = client.get("/login", params={"req": "x"})
        assert '<script src="/login/login.js" defer></script></body>' in page.text


def test_favicon_from_template_dir_or_204(tmp_path):
    app, *_ = build(tmp_path)
    with TestClient(app.app, base_url=PUBLIC, follow_redirects=False) as client:
        assert client.get("/favicon.ico").status_code == 204
    for name, kind in (("favicon.ico", "image/x-icon"), ("favicon.png", "image/png")):
        folder = tmp_path / f"brand-{name}"
        folder.mkdir()
        (folder / name).write_bytes(b"\x00\x00\x01\x00icon")
        app, *_ = build(tmp_path, {"login_template_dir": str(folder)})
        with TestClient(app.app, base_url=PUBLIC, follow_redirects=False) as client:
            resp = client.get("/favicon.ico")
            assert resp.status_code == 200 and resp.headers["content-type"] == kind


def test_client_ip_uses_cf_header_only_from_127_0_0_1():
    from starlette.requests import Request
    from src.org.login import client_ip

    def request(peer):
        return Request({"type": "http", "client": (peer, 1), "headers": [
            (b"cf-connecting-ip", b"203.0.113.9")]})
    assert client_ip(request("127.0.0.1"), True) == "203.0.113.9"
    assert client_ip(request("192.0.2.4"), True) == "192.0.2.4"
    assert client_ip(request("::1"), True) == "::1"
    assert client_ip(request("127.0.0.1"), False) == "127.0.0.1"


def test_audit_records_tool_calls_without_secrets(env):
    token, _ = connect(env.http, "ana.demo", PASS_ANA)
    sid = mcp_session(env.http, token)
    call_tool(env.http, token, sid, "list_recent_activities", {"top": 3})
    call_tool(env.http, token, sid, "get_activity", {"activity_code": 99999})
    calls = [e for e in audit_lines(env) if e["event"] == "tool_call"]
    ok, err = calls
    assert ok["sap_user"] == "ana.demo" and ok["tool"] == "list_recent_activities"
    assert ok["params"]["top"] == 3 and ok["result"] == "ok" and ok["rows"] == 3
    assert isinstance(ok["duration_ms"], int) and ok["ts"]
    assert err["result"] == "error" and "not found" in err["error"]
    assert "list_recent_activities" in err["error"]   # the user is told how to get valid codes
    assert ok["session"] == hashlib.sha256(token.encode()).hexdigest()[:12]
    raw = "".join(p.read_text(encoding="utf-8") for p in (env.tmp / "logs").glob("*.jsonl"))
    assert token not in raw and "simulated-session" not in raw and PASS_ANA not in raw


def test_audit_rotates_daily_and_prunes_old_files(tmp_path):
    from datetime import datetime, timedelta, timezone

    moment = [datetime(2026, 11, 1, 23, 59, tzinfo=timezone.utc)]
    old = tmp_path / "org_audit-2026-07-01.jsonl"
    old.write_text("{}\n", encoding="utf-8")
    keep = tmp_path / "org_audit-2026-10-01.jsonl"
    keep.write_text("{}\n", encoding="utf-8")
    audit = AuditLog(tmp_path, retention_days=90, now=lambda: moment[0])
    audit.write("tool_call", tool="x", password="must-not-appear", token="nor-this")
    moment[0] += timedelta(minutes=2)
    audit.write("tool_call", tool="y")
    assert not old.exists() and keep.exists()
    first = (tmp_path / "org_audit-2026-11-01.jsonl").read_text(encoding="utf-8")
    assert "must-not-appear" not in first and "nor-this" not in first
    assert (tmp_path / "org_audit-2026-11-02.jsonl").exists()


def test_config_refuses_host_and_plain_http(tmp_path):
    with pytest.raises(OrgConfigError):
        org_settings_from_dict({"public_url": PUBLIC, "host": "0.0.0.0"}, ROOT)
    with pytest.raises(OrgConfigError):
        org_settings_from_dict({"public_url": "http://mcp.example.com"}, ROOT)
    with pytest.raises(OrgConfigError):
        org_settings_from_dict({"public_url": PUBLIC,
                                "allowed_redirect_uris": ["http://x.example/cb"]}, ROOT)


def test_org_mode_never_imports_customer_tools():
    import subprocess
    import sys

    code = ("import sys; import src.org.app; "
            "bad = [m for m in ('src.server', 'src.availability', 'src.pricing', "
            "'src.reservations', 'src.customers', 'src.quotation') if m in sys.modules]; "
            "print(bad); sys.exit(1 if bad else 0)")
    result = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True,
                            text=True)
    assert result.returncode == 0, result.stdout + result.stderr
