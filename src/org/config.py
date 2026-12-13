"""[org] configuration: organization mode (remote connector, one SAP user per token).

See docs/org-mode-design.md. The Service Layer connection comes from
[service_layer] (base_url, company_db, ca_bundle, mode); in organization mode
its ``username`` is ignored and the OS credential manager is never read.
"""
from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

# Tools organization mode may expose. Fixed in code (read-only); the [org]
# tools list can only narrow it.
ELIGIBLE_TOOLS = ("list_recent_activities", "get_activity", "get_employee",
                  "list_production_orders", "get_production_order", "operator_hours_report",
                  "get_item_inventory", "list_inventory", "list_item_batches", "find_batch",
                  "list_expiring_batches", "list_batch_cost_movements",
                  "operator_bonus_report", "operator_quality_report", "responsible_team_report")
DEFAULT_REDIRECT_URIS = ("https://claude.ai/api/mcp/auth_callback",
                         "https://claude.com/api/mcp/auth_callback")
BIND_HOST = "127.0.0.1"   # never configurable: the tunnel connects locally
# SAP users that may never sign in to organization mode (case-insensitive).
DEFAULT_BLOCKED_USERS = frozenset({"manager"})

# Login page texts; each one can be replaced in [org.login] (see the Spanish
# localization example in config.example.toml). "lang" is the page language.
DEFAULT_LOGIN_TEXTS = {
    "lang": "en",
    "title": "SAP Business One sign-in",
    "intro": "Sign in with your SAP Business One user and password. "
             "This access is read-only.",
    "note": "Your password is used once to open your SAP session. It is not stored.",
    "button": "Sign in",
    "user_label": "User",
    "password_label": "Password",
    "invalid_credentials": "Incorrect user name or password.",
    # Only after SAP accepted the password (e.g. a superuser not allowed).
    "access_denied": "This SAP user does not have access to this connector. Contact IT.",
    "blocked": "Too many attempts. Try again in a few minutes.",
    "unavailable": "Could not connect to SAP. Try again in a few minutes.",
    "expired_request": "Your sign-in expired. Connect again from Claude.",
    "already_completed": "This sign-in is already complete. "
                         "You can close this window and go back to Claude.",
    "form_rejected": "The form could not be validated. Connect again from Claude.",
    "user_locked": "This user is locked out of this connector after several failed attempts. "
                   "Contact IT to unlock it.",
    "password_expired": "Your SAP password has expired. Change it in SAP and connect again "
                        "from Claude.",
    "session_limit": "This user already has an open session.",
    "takeover_button": "Close the other session and sign in here",
    "contact_it": "Contact IT.",
    "takeover_expired": "The option to close the other session expired or was already used. "
                        "Sign in again.",
}
_LANG_TAG = re.compile(r"[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*")
# SAP locks a user after its own limit of consecutive failures (configurable
# in SAP); the connector must stop earlier.
MAX_USER_FAILURES_LIMIT = 4


class OrgConfigError(ValueError):
    """Invalid [org] configuration."""


@dataclass(frozen=True)
class OrgSettings:
    public_url: str
    port: int = 8765
    tools: tuple[str, ...] = ELIGIBLE_TOOLS
    allowed_redirect_uris: tuple[str, ...] = DEFAULT_REDIRECT_URIS
    allow_localhost_redirects: bool = False
    # Sessions: the Service Layer session is kept alive with a minimal read
    # every keepalive_minutes while its token is valid; the token ends
    # max_token_hours after the login, or after idle_hours without use
    # (0 = no inactivity expiry).
    max_token_hours: float = 168.0
    idle_hours: float = 0.0
    keepalive_minutes: float = 20.0
    # Open sessions per SAP user (case-insensitive keys, stored casefolded).
    max_sessions_per_user: int = 1
    session_overrides: dict[str, int] = field(default_factory=dict)
    allow_takeover: bool = True
    trust_cloudflare_ip_header: bool = True
    # Consecutive SAP-rejected logins per user before the connector locks it
    # (persistent, no expiry; see src/org/lockout.py).
    login_max_failures_per_user: int = 3
    login_max_failures_per_ip: int = 10
    data_dir: Path = Path("org_data")     # service state (lockout counters)
    login_window_minutes: float = 15.0
    login_lockout_minutes: float = 15.0
    audit_dir: Path = Path("logs")
    audit_retention_days: int = 90
    login_template_dir: Path | None = None
    login_texts: dict[str, str] = field(default_factory=lambda: dict(DEFAULT_LOGIN_TEXTS))
    # SAP user names, compared case-insensitively (stored casefolded).
    blocked_users: frozenset[str] = DEFAULT_BLOCKED_USERS
    allowed_users: frozenset[str] = frozenset()   # empty = everyone not blocked
    # SAP superusers that may sign in; any other superuser is refused.
    allowed_superusers: frozenset[str] = frozenset()

    def session_limit(self, username: str) -> int:
        """Open sessions ``username`` may have at the same time."""
        return self.session_overrides.get(username.strip().casefold(),
                                          self.max_sessions_per_user)

    def superuser_allowed(self, username: str) -> bool:
        return username.strip().casefold() in self.allowed_superusers

    def login_denial(self, username: str) -> str | None:
        """Why ``username`` may not sign in by configuration, or None."""
        name = username.strip().casefold()
        if name in self.blocked_users:
            return "blocked_user"
        if self.allowed_users and name not in self.allowed_users:
            return "not_in_allowed_users"
        return None

    @property
    def resource_url(self) -> str:
        return self.public_url + "/mcp"

    @property
    def public_origin(self) -> str:
        parts = urlsplit(self.public_url)
        return f"{parts.scheme}://{parts.netloc}"

    @property
    def public_host(self) -> str:
        return urlsplit(self.public_url).netloc


def _public_url(value: Any) -> str:
    text = str(value or "").strip().rstrip("/")
    parts = urlsplit(text)
    local = parts.hostname in ("127.0.0.1", "localhost")
    if not parts.netloc or parts.scheme not in ("https", "http") or (
            parts.scheme == "http" and not local):
        raise OrgConfigError("[org] public_url must be the public https:// URL of the tunnel")
    if parts.path or parts.query or parts.fragment:
        raise OrgConfigError("[org] public_url must not have a path, query or fragment")
    return text


def _positive(name: str, value: Any, kind: type = int) -> Any:
    try:
        number = kind(value)
    except (TypeError, ValueError):
        raise OrgConfigError(f"[org] {name} must be a number") from None
    if number <= 0:
        raise OrgConfigError(f"[org] {name} must be greater than zero")
    return number


def _non_negative(name: str, value: Any) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise OrgConfigError(f"[org] {name} must be a number") from None
    if number < 0:
        raise OrgConfigError(f"[org] {name} must be zero or greater")
    return number


def _whole(name: str, value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise OrgConfigError(f"[org] {name} must be a whole number of at least 1")
    return value


def _session_overrides(value: Any) -> dict[str, int]:
    if not isinstance(value, dict):
        raise OrgConfigError('[org] session_overrides must be a table, e.g. '
                             '{ "SAP_USER" = 2 }')
    result: dict[str, int] = {}
    for name, limit in value.items():
        key = str(name).strip().casefold()
        if not key:
            raise OrgConfigError("[org] session_overrides must not contain empty names")
        result[key] = _whole(f"session_overrides.{name}", limit)
    return result


def _user_failures(value: Any) -> int:
    number = _positive("login_max_failures_per_user", value)
    if number > MAX_USER_FAILURES_LIMIT:
        raise OrgConfigError(f"[org] login_max_failures_per_user must be at most "
                             f"{MAX_USER_FAILURES_LIMIT}, below SAP's own lockout limit")
    return number


def _user_names(name: str, value: Any) -> frozenset[str]:
    if isinstance(value, str) or not isinstance(value, (list, tuple)):
        raise OrgConfigError(f"[org] {name} must be a list of SAP user names")
    names = [str(v).strip() for v in value]
    if any(not n for n in names):
        raise OrgConfigError(f"[org] {name} must not contain empty names")
    return frozenset(n.casefold() for n in names)


def org_settings_from_dict(org: dict[str, Any], root: Path,
                           public_url_override: str | None = None) -> OrgSettings:
    """Build and validate OrgSettings from the [org] table."""
    if "host" in org:
        raise OrgConfigError("[org] host is not configurable: the service listens on "
                             f"{BIND_HOST} only")
    public_url = _public_url(public_url_override or org.get("public_url"))
    tools = tuple(org.get("tools", ELIGIBLE_TOOLS))
    unknown = [t for t in tools if t not in ELIGIBLE_TOOLS]
    if unknown or not tools:
        raise OrgConfigError(f"[org] tools: {unknown or 'empty list'} not allowed; "
                             f"eligible tools: {list(ELIGIBLE_TOOLS)}")
    redirects = tuple(org.get("allowed_redirect_uris", DEFAULT_REDIRECT_URIS))
    bad = [u for u in redirects if not str(u).startswith("https://")]
    if bad:
        raise OrgConfigError(f"[org] allowed_redirect_uris must be https URLs: {bad}")
    port = _positive("port", org.get("port", 8765))
    if port > 65535:
        raise OrgConfigError("[org] port must be between 1 and 65535")
    texts = dict(DEFAULT_LOGIN_TEXTS)
    extra = org.get("login", {})
    unknown_texts = [k for k in extra if k not in DEFAULT_LOGIN_TEXTS]
    if unknown_texts:
        raise OrgConfigError(f"[org.login] unknown keys: {unknown_texts}")
    texts.update({k: str(v) for k, v in extra.items()})
    if not _LANG_TAG.fullmatch(texts["lang"]):
        raise OrgConfigError('[org.login] lang must be a language tag such as "en" or "es-SV"')

    def path(value: Any) -> Path:
        p = Path(str(value))
        return p if p.is_absolute() else root / p

    template_dir = str(org.get("login_template_dir") or "").strip()
    return OrgSettings(
        public_url=public_url,
        port=port,
        tools=tools,
        allowed_redirect_uris=redirects,
        allow_localhost_redirects=bool(org.get("allow_localhost_redirects", False)),
        max_token_hours=_positive("max_token_hours", org.get("max_token_hours", 168), float),
        idle_hours=_non_negative("idle_hours", org.get("idle_hours", 0)),
        keepalive_minutes=_positive("keepalive_minutes", org.get("keepalive_minutes", 20),
                                    float),
        max_sessions_per_user=_whole("max_sessions_per_user",
                                     org.get("max_sessions_per_user", 1)),
        session_overrides=_session_overrides(org.get("session_overrides", {})),
        allow_takeover=bool(org.get("allow_takeover", True)),
        trust_cloudflare_ip_header=bool(org.get("trust_cloudflare_ip_header", True)),
        login_max_failures_per_user=_user_failures(org.get("login_max_failures_per_user", 3)),
        data_dir=path(org.get("data_dir", "org_data")),
        login_max_failures_per_ip=_positive(
            "login_max_failures_per_ip", org.get("login_max_failures_per_ip", 10)),
        login_window_minutes=_positive(
            "login_window_minutes", org.get("login_window_minutes", 15), float),
        login_lockout_minutes=_positive(
            "login_lockout_minutes", org.get("login_lockout_minutes", 15), float),
        audit_dir=path(org.get("audit_dir", "logs")),
        audit_retention_days=_positive("audit_retention_days",
                                       org.get("audit_retention_days", 90)),
        login_template_dir=path(template_dir) if template_dir else None,
        login_texts=texts,
        blocked_users=_user_names("blocked_users",
                                  org.get("blocked_users", sorted(DEFAULT_BLOCKED_USERS))),
        allowed_users=_user_names("allowed_users", org.get("allowed_users", [])),
        allowed_superusers=_user_names("allowed_superusers",
                                       org.get("allowed_superusers", [])),
    )


def load_org_settings(config_path: str | Path, root: str | Path,
                      public_url_override: str | None = None) -> OrgSettings:
    with open(config_path, "rb") as fh:
        data = tomllib.load(fh)
    if "org" not in data and not public_url_override:
        raise OrgConfigError(f"No [org] section in {config_path}")
    return org_settings_from_dict(data.get("org", {}), Path(root), public_url_override)
