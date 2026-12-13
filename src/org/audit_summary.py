"""Daily error summary of the organization-mode audit trail (pilot follow-up).

    python -m src.org.audit_summary --config <org.toml> [--date YYYY-MM-DD] [--days N]

Reads <[org] audit_dir>/org_audit-YYYY-MM-DD.jsonl for the N days ending on
--date (default: today, 1 day) and prints:
- per SAP user: tool calls, errors and calls refused for lack of a session;
- per tool: errors grouped by type and message;
- sign-in: logins OK / rejected (with reason), locks, unlocks, duplicate
  sessions (session limit), takeovers;
- sessions: expiries, keepalive_failed, closures by IT, service stops;
- update_failed (and update_ok).

Never printed: tool parameters, IP addresses, tokens. Error messages are
shown with quoted values and numbers masked ('…', #), so a message that names
an item or a document number does not show it.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter, defaultdict
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Callable, Iterable

_QUOTED = re.compile(r"'[^']*'|\"[^\"]*\"")
_NUMBER = re.compile(r"\d+(?:[.,]\d+)?")
MAX_MESSAGE = 140

# (type, pattern on the message), first match wins.
ERROR_TYPES = (
    ("session_ended", re.compile(r"SAP session ended|reconnect", re.I)),
    ("busy", re.compile(r"still running|^busy$", re.I)),
    ("no_permission", re.compile(r"permission|authori[sz]", re.I)),
    ("not_found", re.compile(r"not found|no matching|does not exist", re.I)),
    ("connection", re.compile(r"Cannot reach|timed? ?out|connection", re.I)),
    ("query_not_registered", re.compile(r"not registered", re.I)),
    ("invalid_input", re.compile(r"invalid|must be|expected|too many|at most", re.I)),
)


def mask(message: str) -> str:
    text = _QUOTED.sub("'…'", str(message or ""))
    text = _NUMBER.sub("#", text)
    text = " ".join(text.split())
    return text if len(text) <= MAX_MESSAGE else text[:MAX_MESSAGE - 1] + "…"


def error_type(message: str) -> str:
    for name, pattern in ERROR_TYPES:
        if pattern.search(message or ""):
            return name
    return "sap_error"


def read_events(audit_dir: Path, last_day: date, days: int) -> tuple[list[dict[str, Any]],
                                                                     list[str]]:
    events: list[dict[str, Any]] = []
    missing: list[str] = []
    for offset in range(days - 1, -1, -1):
        day = last_day - timedelta(days=offset)
        path = audit_dir / f"org_audit-{day.isoformat()}.jsonl"
        if not path.is_file():
            missing.append(day.isoformat())
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            try:
                record = json.loads(line)
            except ValueError:
                continue
            if isinstance(record, dict):
                events.append(record)
    return events, missing


def summarize(events: Iterable[dict[str, Any]], out: Callable[[str], None] = print) -> None:
    events = list(events)
    by_event: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for e in events:
        by_event[str(e.get("event"))].append(e)

    def user(e: dict[str, Any]) -> str:
        return str(e.get("sap_user") or "(no user)")

    # -- tool calls per user ------------------------------------------------- #
    calls = by_event.get("tool_call", [])
    out("== Tool calls per user")
    per_user: dict[str, Counter] = defaultdict(Counter)
    for e in calls:
        per_user[user(e)]["calls"] += 1
        result = e.get("result")
        if result == "error":
            per_user[user(e)]["errors"] += 1
        elif result == "denied":
            per_user[user(e)]["no_session"] += 1
    if not per_user:
        out("  (none)")
    for name, c in sorted(per_user.items(), key=lambda kv: (-kv[1]["calls"], kv[0])):
        extra = f", no session {c['no_session']}" if c["no_session"] else ""
        out(f"  {name:<20} calls {c['calls']:>5}   errors {c['errors']:>4}{extra}")

    # -- errors per tool ----------------------------------------------------- #
    out("== Errors per tool (type / message)")
    per_tool: dict[str, Counter] = defaultdict(Counter)
    for e in calls:
        if e.get("result") != "error":
            continue
        message = str(e.get("error") or "")
        per_tool[str(e.get("tool"))][(error_type(message), mask(message))] += 1
    if not per_tool:
        out("  (none)")
    for tool in sorted(per_tool, key=lambda t: (-sum(per_tool[t].values()), t)):
        out(f"  {tool}: {sum(per_tool[tool].values())}")
        for (kind, message), n in per_tool[tool].most_common():
            out(f"    {n:>4}  {kind:<22} {message}")

    # -- sign-in ---------------------------------------------------------------- #
    out("== Sign-in")
    ok = Counter(user(e) for e in by_event.get("login_ok", []))
    out(f"  successful logins: {sum(ok.values())}"
        + (f" ({', '.join(f'{u} {n}' for u, n in sorted(ok.items()))})" if ok else ""))
    rejected = Counter()
    for name in ("login_failed", "login_denied", "login_blocked", "login_rejected",
                 "takeover_rejected"):
        for e in by_event.get(name, []):
            reason = e.get("reason") or (f"sap_{e.get('sap_code')}" if e.get("sap_code")
                                         else "credentials")
            rejected[(name, user(e), str(reason))] += 1
    out(f"  rejected logins: {sum(rejected.values())}")
    for (name, who, reason), n in sorted(rejected.items()):
        out(f"    {n:>4}  {who:<20} {name} ({reason})")
    for name, label in (("user_locked", "user lockouts"),
                        ("user_unlocked", "unlocks (IT)")):
        found = Counter(user(e) for e in by_event.get(name, []))
        out(f"  {label}: {sum(found.values())}"
            + (f" ({', '.join(sorted(found))})" if found else ""))
    dup = Counter(user(e) for e in by_event.get("login_rejected_session_limit", []))
    out(f"  duplicate sessions (per-user limit): {sum(dup.values())}"
        + (f" ({', '.join(f'{u} {n}' for u, n in sorted(dup.items()))})" if dup else ""))
    take = Counter(user(e) for e in by_event.get("session_takeover", []))
    out(f"  takeovers: {sum(take.values())}"
        + (f" ({', '.join(f'{u} {n}' for u, n in sorted(take.items()))})" if take else ""))
    expired_t = len(by_event.get("takeover_expired", []))
    if expired_t:
        out(f"  unconfirmed takeovers (expired): {expired_t}")

    # -- sessions and service ---------------------------------------------------- #
    out("== Sessions and service")
    for name, label in (("session_expired_cap", "sessions at the token time limit"),
                        ("session_expired", "expired sessions (other)"),
                        ("sessions_closed_admin", "closed by IT (sessions.ps1)"),
                        ("service_stopped", "service stops")):
        out(f"  {label}: {len(by_event.get(name, []))}")
    keep = by_event.get("keepalive_failed", [])
    out(f"  keepalive_failed: {len(keep)}")
    for (who, reason, action), n in sorted(Counter(
            (user(e), str(e.get("reason")), str(e.get("action"))) for e in keep).items()):
        out(f"    {n:>4}  {who:<20} {reason} -> {action}")
    upd = by_event.get("update_failed", [])
    out(f"  update_failed: {len(upd)}")
    for e in upd:
        out(f"    {str(e.get('ts', ''))[:19].replace('T', ' ')}  {mask(e.get('reason', ''))}")
    out(f"  update_ok: {len(by_event.get('update_ok', []))}")


def main(argv: list[str] | None = None, out: Callable[[str], None] = print) -> int:
    root = Path(__file__).resolve().parents[2]
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    from src.org.config import load_org_settings

    parser = argparse.ArgumentParser(prog="python -m src.org.audit_summary")
    parser.add_argument("--config", required=True)
    parser.add_argument("--date", type=date.fromisoformat, default=None,
                        help="last day (YYYY-MM-DD); default today")
    parser.add_argument("--days", type=int, default=1, help="number of days ending on --date")
    args = parser.parse_args(argv)
    if not 1 <= args.days <= 366:
        parser.error("--days must be between 1 and 366")
    last = args.date or date.today()
    settings = load_org_settings(args.config, root)
    events, missing = read_events(settings.audit_dir, last, args.days)
    first = last - timedelta(days=args.days - 1)
    span = last.isoformat() if args.days == 1 else f"{first.isoformat()} to {last.isoformat()}"
    out(f"Organization mode audit trail: {span} ({len(events)} events)")
    if missing:
        out(f"  days without a file: {', '.join(missing)}")
    summarize(events, out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
