"""src/org/audit_summary.py: counts and grouped errors, never parameters or IPs."""
from __future__ import annotations

import json
from datetime import date

from src.org import audit_summary

DAY = date(2031, 3, 10)
EVENTS = [
    {"event": "tool_call", "sap_user": "ana.demo", "tool": "get_activity",
     "params": {"activity_code": 987654}, "result": "ok"},
    {"event": "tool_call", "sap_user": "ana.demo", "tool": "get_activity",
     "params": {"activity_code": 987654}, "result": "error",
     "error": "Activity 987654 not found: no activity has that code."},
    {"event": "tool_call", "sap_user": "ana.demo", "tool": "get_activity",
     "params": {"activity_code": 123456}, "result": "error",
     "error": "Activity 123456 not found: no activity has that code."},
    {"event": "tool_call", "sap_user": "luis.demo", "tool": "get_item_inventory",
     "params": {"item": "SECRET-ITEM-9"}, "result": "error",
     "error": "Item 'SECRET-ITEM-9' not found"},
    {"event": "tool_call", "sap_user": "luis.demo", "tool": "list_inventory",
     "result": "error", "error": "The SAP user does not have permission to see this information."},
    {"event": "tool_call", "tool": "list_inventory", "params": {}, "result": "denied"},
    {"event": "login_ok", "sap_user": "ana.demo", "ip": "203.0.113.77"},
    {"event": "login_failed", "sap_user": "luis.demo", "ip": "203.0.113.78", "sap_code": -304},
    {"event": "user_locked", "sap_user": "luis.demo", "ip": "203.0.113.78"},
    {"event": "login_rejected_session_limit", "sap_user": "ana.demo", "ip": "203.0.113.77"},
    {"event": "session_takeover", "sap_user": "ana.demo", "ip": "203.0.113.77"},
    {"event": "keepalive_failed", "sap_user": "ana.demo", "reason": "session_rejected",
     "action": "session_closed"},
    {"event": "update_failed", "ts": "2031-03-10T08:00:00", "reason": "/login does not answer"},
]


def write_day(folder, day, events):
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"org_audit-{day.isoformat()}.jsonl").write_text(
        "\n".join(json.dumps(e) for e in events) + "\nnot json\n", encoding="utf-8")


def run(tmp_path, *args):
    logs = tmp_path / "logs"
    write_day(logs, DAY, EVENTS)
    config = tmp_path / "org.toml"
    config.write_text(f'[org]\npublic_url = "https://mcp.test"\n'
                      f'audit_dir = "{logs.as_posix()}"\n', encoding="utf-8")
    lines = []
    assert audit_summary.main(["--config", str(config), *args], out=lines.append) == 0
    return "\n".join(lines)


def test_summary_counts_and_groups(tmp_path):
    text = run(tmp_path, "--date", DAY.isoformat())
    assert "(13 events)" in text
    assert "ana.demo             calls     3   errors    2" in text
    assert "luis.demo            calls     2   errors    2" in text
    assert "no session 1" in text
    # The two "not found" errors of different activities group together.
    assert "   2  not_found              Activity # not found: no activity has that code." in text
    assert "no_permission" in text
    assert "rejected logins: 1" in text and "sap_-304" in text
    assert "user lockouts: 1 (luis.demo)" in text
    assert "duplicate sessions (per-user limit): 1 (ana.demo 1)" in text
    assert "takeovers: 1 (ana.demo 1)" in text
    assert "session_rejected -> session_closed" in text
    assert "update_failed: 1" in text and "/login does not answer" in text


def test_summary_never_shows_parameters_values_or_ips(tmp_path):
    text = run(tmp_path, "--date", DAY.isoformat())
    for secret in ("987654", "123456", "SECRET-ITEM-9", "203.0.113", "activity_code"):
        assert secret not in text


def test_days_and_missing_files(tmp_path):
    text = run(tmp_path, "--date", "2031-03-11", "--days", "3")
    assert "2031-03-09 to 2031-03-11" in text
    assert "days without a file: 2031-03-09, 2031-03-11" in text
    assert "(13 events)" in text


def test_empty_day(tmp_path):
    text = run(tmp_path, "--date", "2031-01-01")
    assert "(0 events)" in text and "(none)" in text
