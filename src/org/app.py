"""Organization mode server: remote MCP connector over Streamable HTTP with
OAuth 2.1, one SAP Service Layer session per user. See docs/org-mode-design.md.

    .venv\\Scripts\\python -m src.org.app [--config config.toml] [--public-url https://...]

Listens on 127.0.0.1 only; a Cloudflare tunnel publishes it. Only the
read-only tools in the [org] tools whitelist are registered.
"""
from __future__ import annotations

import argparse
import logging
import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import httpx  # noqa: E402
import uvicorn  # noqa: E402
from mcp.server.auth.middleware.auth_context import get_access_token  # noqa: E402
from mcp.server.auth.settings import (AuthSettings, ClientRegistrationOptions,  # noqa: E402
                                      RevocationOptions)
from mcp.server.mcpserver import MCPServer  # noqa: E402
from mcp.server.mcpserver.exceptions import ToolError  # noqa: E402
from mcp.server.transport_security import TransportSecuritySettings  # noqa: E402
from mcp.types import ToolAnnotations  # noqa: E402
from starlette.applications import Starlette  # noqa: E402

from src.config import Settings, load_settings  # noqa: E402
from src.org.audit import AuditLog, row_count  # noqa: E402
from src.org.cert_check import CertificateExpiryWatch  # noqa: E402
from src.org.config import BIND_HOST, OrgSettings, load_org_settings  # noqa: E402
from src.org.lockout import UserLockout  # noqa: E402
from src.org.login import TAKEOVER_PATH, LoginPage  # noqa: E402
from src.org.maintenance import SessionMaintainer  # noqa: E402
from src.org.provider import SapOAuthProvider  # noqa: E402
from src.org.rate_limit import LoginRateLimiter  # noqa: E402
from src.org.sessions import LOCK_WAIT_SECONDS, SessionStore  # noqa: E402
from src.activity_fields import (ActivityFields,  # noqa: E402
                                 load_activity_fields_from_config)
from src.inventory_fields import (InventoryFields,  # noqa: E402
                                  load_inventory_fields_from_config)
from src.bonus_rules import BonusRules, load_bonus_rules_from_config  # noqa: E402
from src.operator_hours import (OperatorHoursSettings,  # noqa: E402
                                check_quantity_fields, load_operator_hours_settings)
from src.readonly_tools import Action, build_tools, with_database  # noqa: E402
from src.service_layer import (ServiceLayerError, SessionExpiredError,  # noqa: E402
                               UserSessionClient)

log = logging.getLogger("sap_b1_mcp.org")

READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False,
                            idempotent_hint=True, open_world_hint=False)
SESSION_ENDED = "The SAP session ended: reconnect the connector and sign in again"

INSTRUCTIONS = (
    "Read-only access to SAP Business One with the SAP user of the person signed in: "
    "results only include what that SAP user is authorized to see. "
    "For the last activity entered, call list_recent_activities with top=1. To name the "
    "employee of an activity, call get_employee with its HandledByEmployee (only first "
    "and last name are available). For production orders use list_production_orders "
    "(filters: status planned / released / closed / cancelled, item, and due / posting / "
    "start date) and get_production_order for one order with its components. "
    "Activity dates: StartDate is the date of the activity (its start); ActivityDate is "
    "only when it was entered in SAP. Date filters use the start date. Activities show "
    "names (type, subject, business partner, employee, users, linked document); a value "
    "like '12 (code)' means the name could not be read. Use "
    "include_user_fields to see the activity's extra fields with readable labels. "
    "For hours worked per operator (task activities, by operator, by operator and "
    "activity, or in detail) use operator_hours_report; separate operation hours from "
    "absences with hours_by_category and mention its warnings. "
    "For productivity, quality, factor and bonus of the operators of a level use "
    "operator_bonus_report (give the reason when there is no bonus); for quality alone "
    "by stage, lot or activity use operator_quality_report; for team leads use "
    "responsible_team_report. These need SAP permission to read employees' levels: if "
    "the tool says the user may not see bonuses, say so. get_activity also lists an "
    "activity's follow-ups with their losses, or the main activity of a follow-up. "
    "For stock and cost of one item per warehouse use get_item_inventory (item by code "
    "or name); for a stock list (by warehouse, item group or text, ordered by value or "
    "quantity) use list_inventory; for the batches of an item use list_item_batches; "
    "to locate a batch number use find_batch; for batches about to expire use "
    "list_expiring_batches; for the movements of batch items with their cost use "
    "list_batch_cost_movements. Answer with the `labels` the tools return, and "
    "mention their warnings (for example, a user who may not see costs gets none). "
    "If a tool says the SAP session ended, tell the user to reconnect the connector. "
    "Never invent data: if a tool returns an error or an empty result, say so."
)


@dataclass
class OrgApp:
    app: Starlette
    server: MCPServer
    store: SessionStore
    provider: SapOAuthProvider
    limiter: LoginRateLimiter
    audit: AuditLog
    settings: OrgSettings
    lockout: UserLockout
    maintainer: SessionMaintainer


def make_runner(store: SessionStore, audit: AuditLog) -> Callable[[str, dict[str, Any], Action], Any]:
    """Run a tool with the Service Layer session of the bearer token's owner."""

    def run(name: str, params: dict[str, Any], action: Action) -> Any:
        access = get_access_token()
        session = store.session_for_token(access.token) if access is not None else None
        if session is None:
            audit.write("tool_call", tool=name, params=params, result="denied")
            raise ToolError(SESSION_ENDED)
        started = time.perf_counter()

        def finish(result: str, **extra: Any) -> None:
            audit.write("tool_call", sap_user=session.sap_user, session=session.id, tool=name,
                        params=params, result=result,
                        duration_ms=round((time.perf_counter() - started) * 1000), **extra)

        if not session.lock.acquire(timeout=LOCK_WAIT_SECONDS):
            finish("error", error="busy")
            raise ToolError("Another request of this user is still running; try again")
        try:
            try:
                value = action(session.client)
            except SessionExpiredError:
                store.drop(session)
                session.closed = True
                session.client.close()      # the session is gone in SAP: no Logout needed
                finish("error", error=SESSION_ENDED)
                raise ToolError(SESSION_ENDED) from None
            except ServiceLayerError as exc:
                finish("error", error=str(exc))
                raise ToolError(str(exc)) from None
            store.touch(session)
        finally:
            session.lock.release()
        finish("ok", rows=row_count(value))
        return value

    return run


def build_org_app(settings: OrgSettings, sl: Settings, *,
                  transport: httpx.BaseTransport | None = None,
                  clock: Callable[[], float] = time.time,
                  rate_clock: Callable[[], float] = time.monotonic,
                  audit: AuditLog | None = None,
                  operator_hours: OperatorHoursSettings | None = None,
                  activity_fields: ActivityFields | None = None,
                  inventory_fields: InventoryFields | None = None,
                  bonus_rules: BonusRules | None = None) -> OrgApp:
    """Assemble the organization-mode app. ``transport`` replaces the network
    (simulator); ``clock`` / ``rate_clock`` are injectable for tests."""
    if sl.mode == "simulated" and transport is None:
        from src.simulator import SimulatedServiceLayer

        data_dir = Path(sl.sample_data_dir)
        if not data_dir.is_absolute():
            data_dir = ROOT / data_dir
        transport = SimulatedServiceLayer.with_users_file(data_dir)

    store = SessionStore(settings.max_token_hours, clock=clock, idle_hours=settings.idle_hours,
                         keepalive_minutes=settings.keepalive_minutes)
    audit = audit or AuditLog(settings.audit_dir, settings.audit_retention_days)
    limiter = LoginRateLimiter(max_per_ip=settings.login_max_failures_per_ip,
                               window_minutes=settings.login_window_minutes,
                               lockout_minutes=settings.login_lockout_minutes, clock=rate_clock)
    lockout = UserLockout(settings.data_dir, settings.login_max_failures_per_user)
    provider = SapOAuthProvider(settings, store, audit)

    def open_client(username: str) -> UserSessionClient:
        return UserSessionClient(sl.base_url, sl.company_db, username, verify=sl.verify,
                                 timeout=sl.timeout, transport=transport)

    server = MCPServer(
        name="sap-b1-org",
        instructions=INSTRUCTIONS,
        auth_server_provider=provider,
        auth=AuthSettings(
            issuer_url=settings.public_url,
            resource_server_url=settings.resource_url,
            client_registration_options=ClientRegistrationOptions(enabled=True),
            revocation_options=RevocationOptions(enabled=True),
            validate_token_resource=True,
        ),
    )
    report_settings = operator_hours or OperatorHoursSettings()
    dictionary = activity_fields or ActivityFields()
    inventory_dictionary = inventory_fields or InventoryFields()
    rules = bonus_rules or BonusRules()
    check_quantity_fields(report_settings, dictionary)     # fail at startup, not per call
    tools = build_tools(make_runner(store, audit), employee_name_only=True,
                        operator_hours_settings=lambda: report_settings,
                        activity_fields=lambda: dictionary,
                        inventory_fields=lambda: inventory_dictionary,
                        bonus_rules=lambda: rules)
    database = sl.database_info()       # one fixed company database
    for name in settings.tools:
        server.add_tool(with_database(tools[name], lambda: database), name=name,
                        annotations=READ_ONLY)

    page = LoginPage(settings, store, limiter, audit, open_client, lockout)
    server.custom_route("/login", methods=["GET"])(page.get)
    server.custom_route("/login", methods=["POST"])(page.post)
    server.custom_route(TAKEOVER_PATH, methods=["POST"])(page.takeover)
    server.custom_route("/login/logo", methods=["GET"])(page.logo_file)
    server.custom_route("/login/login.js", methods=["GET"])(page.script)
    server.custom_route("/favicon.ico", methods=["GET"])(page.favicon_file)

    app = server.streamable_http_app(
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=[settings.public_host, "127.0.0.1", "127.0.0.1:*",
                           "localhost", "localhost:*"],
            allowed_origins=[settings.public_origin, "http://127.0.0.1", "http://127.0.0.1:*",
                             "http://localhost", "http://localhost:*"],
        ),
        host=BIND_HOST,
    )
    maintainer = SessionMaintainer(store, audit, settings.data_dir, settings.session_limit)
    return OrgApp(app, server, store, provider, limiter, audit, settings, lockout, maintainer)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="SAP B1 MCP, organization mode")
    parser.add_argument("--config", default=os.environ.get("SAP_B1_MCP_CONFIG",
                                                           str(ROOT / "config.toml")))
    parser.add_argument("--public-url", help="overrides [org] public_url (e.g. a temporary "
                                             "tunnel URL)")
    args = parser.parse_args(argv)
    logging.basicConfig(stream=sys.stderr, level=logging.WARNING,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    configure_loggers()
    build_server(args.config, args.public_url).run()


def configure_loggers() -> None:
    logging.getLogger("httpx").setLevel(logging.WARNING)
    log.setLevel(logging.INFO)
    logging.getLogger("src.org").setLevel(logging.INFO)


def build_server(config_path: str | Path, public_url: str | None = None):
    """The uvicorn server of organization mode, ready to ``run()``. The
    Windows service (scripts/org_service.py) stops it with ``should_exit``."""
    settings = load_org_settings(config_path, ROOT, public_url)
    sl = load_settings(config_path)
    fields = load_activity_fields_from_config(config_path, ROOT)
    inventory = load_inventory_fields_from_config(config_path, ROOT)
    rules = load_bonus_rules_from_config(config_path, ROOT)
    org = build_org_app(settings, sl,
                        operator_hours=load_operator_hours_settings(config_path),
                        activity_fields=fields, inventory_fields=inventory,
                        bonus_rules=rules)
    log.info("Bonus rules: %s", f"{len(rules.levels)} levels" if rules.configured
             else "not configured")
    log.info("Activity field dictionary: %d fields, date filter on %s, duration storage %s",
             len(fields.fields), fields.activity_date_property, fields.storage)
    log.info("Inventory field dictionary: %s user fields",
             {t: len(f.fields) for t, f in inventory.tables.items()} or "none")
    if sl.mode == "live" and isinstance(sl.verify, str):
        # Warns from WARN_DAYS before the ca_bundle certificate expires; daily.
        CertificateExpiryWatch(sl.verify, org.audit).start()
    elif sl.mode == "live" and sl.verify is False:
        log.warning("TLS verification to the Service Layer is DISABLED: set ca_bundle")

    log.info("Organization mode on http://%s:%d (public URL %s, %s mode, tools: %s)",
             BIND_HOST, settings.port, settings.public_url, sl.mode, ", ".join(settings.tools))
    info = sl.database_info()
    log.info("Database: company_db=%s, label=%r, test_database=%s",
             info["company_db"], info["label"], info["test_database"])
    log.info("Sign-in: blocked_users=%s, allowed_users=%s (case-insensitive); SAP superusers "
             "refused when their record can be read, except allowed_superusers=%s",
             sorted(settings.blocked_users),
             sorted(settings.allowed_users) or "everyone not blocked",
             sorted(settings.allowed_superusers))
    locked = [u for u, e in org.lockout.snapshot().items()
              if e.get("failures", 0) >= org.lockout.max_failures]
    log.info("Login lockout: %d consecutive SAP-rejected logins lock a user (no expiry; "
             "state in %s); locked now: %s", org.lockout.max_failures, org.lockout.path,
             locked or "none")
    log.info("Sessions: token up to %g h after login, %s; keepalive every %g min (always "
             "shorter than SessionTimeout); %d session(s) per user, overrides %s; takeover %s",
             settings.max_token_hours,
             f"ends after {settings.idle_hours:g} h without use" if settings.idle_hours
             else "no inactivity expiry", settings.keepalive_minutes,
             settings.max_sessions_per_user, settings.session_overrides or "none",
             "allowed" if settings.allow_takeover else "not allowed")
    return OrgServer(uvicorn.Config(
        org.app, host=BIND_HOST, port=settings.port, access_log=False, log_level="warning",
        proxy_headers=False, server_header=False, log_config=None), org)


class OrgServer(uvicorn.Server):
    """uvicorn server that runs the session maintenance (keepalive, expiry,
    administration) while it serves, and on stop closes every session with
    POST /Logout: a restart ends all sessions, in the connector and in SAP."""

    def __init__(self, config, org: OrgApp) -> None:
        super().__init__(config)
        self.org = org

    async def serve(self, sockets=None) -> None:
        self.org.maintainer.start()
        try:
            await super().serve(sockets)
        finally:
            closed = self.org.maintainer.shutdown()
            log.info("Stopped: %d session(s) closed", closed)


if __name__ == "__main__":
    main()
