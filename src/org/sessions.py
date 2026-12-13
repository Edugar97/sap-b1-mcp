"""In-memory store of pending authorizations, authorization codes, access
tokens and the Service Layer session behind each token.

Rules (docs/org-mode-design.md):
- Each SAP user (case-insensitive) may have up to ``[org]
  max_sessions_per_user`` open sessions (``session_overrides`` per user). A
  login beyond the limit is refused, or, when the person confirms a takeover,
  the user's OLDEST session is closed (token invalidated, POST /Logout).
- A token lives until the absolute limit (``max_token_hours`` after the
  login) or, when ``idle_hours`` > 0, until that long without use. While it
  lives, its Service Layer session is kept alive with a minimal read every
  ``keepalive_minutes`` (always shorter than the SessionTimeout from /Login).
- When SAP answers 401 (session gone), the token is invalidated.
- Only in memory: a restart ends every session. Nothing here ever holds a
  password. Tokens, codes and takeover tokens are random 256-bit values; only
  a hash prefix of a token is ever logged (``fingerprint``).

Methods that close Service Layer sessions do network I/O: call them from a
worker thread, not from the event loop.
"""
from __future__ import annotations

import hashlib
import logging
import secrets
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from mcp.server.auth.provider import AuthorizationCode, AuthorizationParams, construct_redirect_uri

from src.service_layer import UserSessionClient

log = logging.getLogger(__name__)

PENDING_SECONDS = 600      # /authorize -> login form
CODE_SECONDS = 300         # authorization code -> /token
TAKEOVER_SECONDS = 120     # "close the other session" button -> confirmation
LOCK_WAIT_SECONDS = 30
KEEPALIVE_RETRY_SECONDS = 60   # after a keepalive that could not reach SAP
KEEPALIVE_MARGIN_SECONDS = 300  # keepalive at least this long before SessionTimeout


def fingerprint(secret: str) -> str:
    """Short, non-reversible id of a token for logs and the audit trail."""
    return hashlib.sha256(secret.encode()).hexdigest()[:12]


def user_key(sap_user: str) -> str:
    return sap_user.strip().casefold()


def keepalive_interval(configured_seconds: float, timeout_seconds: float) -> float:
    """Seconds between keepalives: the configured value, but always shorter
    than the Service Layer SessionTimeout (5 minutes before it, or half of it
    when it is shorter than 10 minutes)."""
    ceiling = max(timeout_seconds - KEEPALIVE_MARGIN_SECONDS, timeout_seconds / 2)
    return max(1.0, min(configured_seconds, ceiling))


@dataclass(eq=False)
class UserSession:
    """One user's Service Layer session (never the password)."""
    sap_user: str
    client: UserSessionClient
    timeout_seconds: int                # SessionTimeout from /Login
    created: float
    last_used: float                    # last tool call of the person
    deadline: float                     # absolute limit (max_token_hours)
    idle_seconds: float = 0.0           # 0 = no inactivity expiry
    keepalive_seconds: float = 1200.0
    next_keepalive: float = 0.0
    lock: threading.Lock = field(default_factory=threading.Lock)
    token: str | None = None
    code: str | None = None
    closed: bool = False
    superuser_check: str = "ok"           # for the audit trail of a takeover

    def expires_at(self) -> float:
        if self.idle_seconds > 0:
            return min(self.last_used + self.idle_seconds, self.deadline)
        return self.deadline

    def expiry_reason(self, now: float) -> str | None:
        """"cap" (absolute limit), "idle" or None while the session is valid."""
        if now >= self.deadline:
            return "cap"
        if self.idle_seconds > 0 and now >= self.last_used + self.idle_seconds:
            return "idle"
        return None

    @property
    def id(self) -> str:
        return fingerprint(self.token) if self.token else "-"

    def close(self) -> None:
        """POST /Logout (best effort) and release the HTTP client. Waits for a
        call in progress on this session to finish first."""
        acquired = self.lock.acquire(timeout=LOCK_WAIT_SECONDS)
        try:
            self.client.close()
        except Exception:  # noqa: BLE001  never let a logout failure escape
            log.warning("Logout of a Service Layer session failed")
        finally:
            self.closed = True
            if acquired:
                self.lock.release()


@dataclass
class PendingAuthorization:
    client_id: str
    params: AuthorizationParams
    created: float


@dataclass(eq=False)
class Takeover:
    """A validated login waiting for the person to confirm "close the other
    session". Holds the Service Layer session opened by that login (the
    password is not kept), for TAKEOVER_SECONDS at most."""
    req: str
    session: UserSession
    created: float
    ip: str


@dataclass
class LoginResult:
    status: str                          # "ok", "limit" or "expired"
    url: str | None = None
    evicted: list[UserSession] = field(default_factory=list)
    open_sessions: int = 0


class SessionStore:
    def __init__(self, max_token_hours: float, clock: Callable[[], float] = time.time, *,
                 idle_hours: float = 0.0, keepalive_minutes: float = 20.0,
                 takeover_seconds: float = TAKEOVER_SECONDS) -> None:
        self.max_token_seconds = max_token_hours * 3600
        self.idle_seconds = idle_hours * 3600
        self.keepalive_seconds = keepalive_minutes * 60
        self.takeover_seconds = takeover_seconds
        self.clock = clock
        self._lock = threading.RLock()
        self._pending: dict[str, PendingAuthorization] = {}
        self._completed: dict[str, float] = {}   # req -> when its login succeeded
        self._codes: dict[str, tuple[AuthorizationCode, UserSession]] = {}
        self._tokens: dict[str, tuple[str, str | None, UserSession]] = {}  # client, resource
        self._by_user: dict[str, list[UserSession]] = {}
        self._takeovers: dict[str, Takeover] = {}

    # -- /authorize -> login --------------------------------------------- #
    def add_pending(self, client_id: str, params: AuthorizationParams) -> str:
        req = secrets.token_urlsafe(32)
        with self._lock:
            self._prune_pending()
            self._pending[req] = PendingAuthorization(client_id, params, self.clock())
        return req

    def pending(self, req: str | None) -> PendingAuthorization | None:
        if not req:
            return None
        with self._lock:
            self._prune_pending()
            return self._pending.get(req)

    def completed(self, req: str | None) -> bool:
        """True when ``req`` already finished with a successful login (kept for
        PENDING_SECONDS, so a second click can say so instead of "expired")."""
        if not req:
            return False
        with self._lock:
            self._prune_pending()
            return req in self._completed

    def _prune_pending(self) -> None:
        now = self.clock()
        for req in [r for r, p in self._pending.items() if now - p.created > PENDING_SECONDS]:
            del self._pending[req]
        for req in [r for r, t in self._completed.items() if now - t > PENDING_SECONDS]:
            del self._completed[req]

    # -- login -------------------------------------------------------------- #
    def new_session(self, client: UserSessionClient) -> UserSession:
        now = self.clock()
        interval = keepalive_interval(self.keepalive_seconds, client.session_seconds)
        return UserSession(sap_user=client.username, client=client,
                           timeout_seconds=client.session_seconds, created=now, last_used=now,
                           deadline=now + self.max_token_seconds,
                           idle_seconds=self.idle_seconds, keepalive_seconds=interval,
                           next_keepalive=now + interval)

    def open_sessions(self, sap_user: str) -> int:
        with self._lock:
            return len(self._by_user.get(user_key(sap_user), []))

    def complete_login(self, req: str, session: UserSession, limit: int,
                       takeover: bool = False) -> LoginResult:
        """Bind ``session`` to a new authorization code for the pending request.

        - "expired": the request is no longer pending (the caller closes
          ``session``).
        - "limit": the user already has ``limit`` open sessions and
          ``takeover`` is False; the request stays pending, nothing changes.
        - "ok": ``url`` is the redirect with code and state. With ``takeover``,
          ``evicted`` holds the user's oldest sessions that had to go (already
          forgotten here; the caller closes them).
        """
        with self._lock:
            pending = self._pending.get(req)
            if pending is None or self.clock() - pending.created > PENDING_SECONDS:
                self._pending.pop(req, None)
                return LoginResult("expired")
            key = user_key(session.sap_user)
            current = sorted(self._by_user.get(key, []), key=lambda s: s.created)
            evicted: list[UserSession] = []
            if len(current) >= limit:
                if not takeover:
                    return LoginResult("limit", open_sessions=len(current))
                evicted = current[:len(current) - limit + 1]
                for old in evicted:
                    self._forget(old)
            del self._pending[req]
            code = secrets.token_urlsafe(32)
            params = pending.params
            self._codes[code] = (AuthorizationCode(
                code=code, scopes=params.scopes or [], expires_at=self.clock() + CODE_SECONDS,
                client_id=pending.client_id, code_challenge=params.code_challenge,
                redirect_uri=params.redirect_uri,
                redirect_uri_provided_explicitly=params.redirect_uri_provided_explicitly,
                resource=params.resource, subject=session.sap_user), session)
            session.code = code
            self._by_user.setdefault(key, []).append(session)
            self._completed[req] = self.clock()
        url = construct_redirect_uri(str(params.redirect_uri), code=code, state=params.state)
        return LoginResult("ok", url=url, evicted=evicted, open_sessions=len(current))

    # -- takeover ("close the other session and sign in here") -------------- #
    def park_takeover(self, req: str, session: UserSession, ip: str
                      ) -> tuple[str, list[UserSession]]:
        """Keep a validated login's session for TAKEOVER_SECONDS behind a
        single-use token. Returns (token, sessions to close): an earlier
        takeover of the same request is replaced."""
        token = secrets.token_urlsafe(32)
        with self._lock:
            replaced = [t.session for k, t in self._takeovers.items() if t.req == req]
            for k in [k for k, t in self._takeovers.items() if t.req == req]:
                del self._takeovers[k]
            self._takeovers[token] = Takeover(req, session, self.clock(), ip)
        return token, replaced

    def claim_takeover(self, token: str, req: str) -> tuple[Takeover | None, str]:
        """Consume a takeover token. Returns (takeover, "ok") when it is valid
        for ``req``; (takeover, "expired") when it is too old (the caller
        closes its session); (None, reason) otherwise. A token presented with
        another request is left untouched."""
        if not token:
            return None, "missing"
        with self._lock:
            found = self._takeovers.get(token)
            if found is None:
                return None, "unknown_or_used"
            if not secrets.compare_digest(found.req.encode(), req.encode()):
                return None, "wrong_request"
            del self._takeovers[token]
            if self.clock() - found.created > self.takeover_seconds:
                return found, "expired"
            return found, "ok"

    # -- /token ------------------------------------------------------------- #
    def load_code(self, code: str, client_id: str) -> AuthorizationCode | None:
        with self._lock:
            entry = self._codes.get(code)
            if entry is None or entry[0].client_id != client_id:
                return None
            return entry[0]

    def exchange_code(self, code: str) -> tuple[str, UserSession] | None:
        """Single use: the code is consumed. Returns (access token, session)."""
        with self._lock:
            entry = self._codes.pop(code, None)
            if entry is None:
                return None
            auth_code, session = entry
            session.code = None
            if session.closed or session not in self._by_user.get(user_key(session.sap_user), []):
                return None
            token = secrets.token_urlsafe(32)
            session.token = token
            self._tokens[token] = (auth_code.client_id, auth_code.resource, session)
            return token, session

    # -- bearer tokens ------------------------------------------------------ #
    def token_info(self, token: str) -> tuple[str, str | None, UserSession] | None:
        """(client_id, resource, session) of a live token, or None."""
        with self._lock:
            entry = self._tokens.get(token)
            if entry is None:
                return None
            if entry[2].closed or entry[2].expiry_reason(self.clock()) is not None:
                return None
            return entry

    def session_for_token(self, token: str) -> UserSession | None:
        info = self.token_info(token)
        return info[2] if info else None

    def touch(self, session: UserSession) -> None:
        """A tool call succeeded: counts as use and as a keepalive."""
        with self._lock:
            now = self.clock()
            session.last_used = now
            session.next_keepalive = now + session.keepalive_seconds

    def revoke(self, token: str) -> UserSession | None:
        """Forget the token's session; the caller closes it."""
        with self._lock:
            entry = self._tokens.get(token)
            if entry is None:
                return None
            self._forget(entry[2])
            return entry[2]

    def drop(self, session: UserSession) -> None:
        with self._lock:
            self._forget(session)

    # -- keepalive ---------------------------------------------------------- #
    def keepalive_due(self) -> list[UserSession]:
        now = self.clock()
        with self._lock:
            return [s for sessions in self._by_user.values() for s in sessions
                    if not s.closed and now >= s.next_keepalive
                    and s.expiry_reason(now) is None]

    def keepalive_done(self, session: UserSession, ok: bool) -> None:
        with self._lock:
            delay = session.keepalive_seconds if ok else min(KEEPALIVE_RETRY_SECONDS,
                                                             session.keepalive_seconds)
            session.next_keepalive = self.clock() + delay

    # -- expiry and closing ------------------------------------------------- #
    def expired(self) -> list[tuple[UserSession, str]]:
        """Remove and return every session to close, with its reason: "cap",
        "idle", "code_not_exchanged" or "takeover_expired". The caller closes
        them."""
        now = self.clock()
        with self._lock:
            gone: list[tuple[UserSession, str]] = []
            for sessions in self._by_user.values():
                for s in sessions:
                    reason = s.expiry_reason(now)
                    if reason is None and s.token is None and s.code is None:
                        reason = "code_not_exchanged"
                    if reason is not None:
                        gone.append((s, reason))
            seen = {id(s) for s, _ in gone}
            for auth_code, session in list(self._codes.values()):
                if now >= auth_code.expires_at and id(session) not in seen:
                    gone.append((session, "code_not_exchanged"))
                    seen.add(id(session))
            for session, _ in gone:
                self._forget(session)
            for key, t in list(self._takeovers.items()):
                if now - t.created > self.takeover_seconds:
                    del self._takeovers[key]
                    gone.append((t.session, "takeover_expired"))
            return gone

    def take_user(self, sap_user: str) -> list[UserSession]:
        """Remove and return every session of ``sap_user`` (also a login
        waiting for a takeover). The caller closes them."""
        key = user_key(sap_user)
        with self._lock:
            sessions = list(self._by_user.get(key, []))
            for s in sessions:
                self._forget(s)
            for k, t in list(self._takeovers.items()):
                if user_key(t.session.sap_user) == key:
                    del self._takeovers[k]
                    sessions.append(t.session)
            return sessions

    def take_all(self) -> list[UserSession]:
        """Remove and return every session (service stop)."""
        with self._lock:
            sessions = [s for group in self._by_user.values() for s in group]
            for s in sessions:
                self._forget(s)
            sessions += [t.session for t in self._takeovers.values()]
            self._takeovers.clear()
            return sessions

    def _forget(self, session: UserSession) -> None:
        if session.token is not None:
            self._tokens.pop(session.token, None)
        if session.code is not None:
            self._codes.pop(session.code, None)
        key = user_key(session.sap_user)
        group = self._by_user.get(key)
        if group and session in group:
            group.remove(session)
            if not group:
                del self._by_user[key]

    # -- views -------------------------------------------------------------- #
    def active_users(self) -> list[str]:
        """One entry per open session (a user with two sessions appears twice)."""
        with self._lock:
            return sorted(s.sap_user for group in self._by_user.values() for s in group)

    def snapshot(self) -> list[dict[str, Any]]:
        """Open sessions for administration: no token, code or cookie."""
        with self._lock:
            rows = [{"user": s.sap_user, "started": s.created, "last_used": s.last_used,
                     "expires": s.expires_at(),
                     "state": "active" if s.token else "signing_in"}
                    for group in self._by_user.values() for s in group]
            rows += [{"user": t.session.sap_user, "started": t.created,
                      "last_used": t.created, "expires": t.created + self.takeover_seconds,
                      "state": "waiting_takeover"} for t in self._takeovers.values()]
        return sorted(rows, key=lambda r: (user_key(r["user"]), r["started"]))

    def debug_state(self) -> dict[str, Any]:  # for tests
        with self._lock:
            return {"pending": dict(self._pending), "codes": dict(self._codes),
                    "tokens": dict(self._tokens),
                    "by_user": {k: list(v) for k, v in self._by_user.items()},
                    "takeovers": dict(self._takeovers)}
