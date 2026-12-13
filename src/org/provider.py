"""OAuth 2.1 authorization server provider for organization mode.

Follows the pattern of the MCP Python SDK "simple-auth" example: ``authorize``
does not issue a code itself; it sends the browser to our /login page, which
checks the SAP credentials against the Service Layer and then issues the code
(see src/org/login.py). Tokens are opaque random strings tied to the user's
Service Layer session (src/org/sessions.py). No refresh tokens.
"""
from __future__ import annotations

import logging
import re
from collections import OrderedDict

import anyio.to_thread
from mcp.server.auth.provider import (AccessToken, AuthorizationCode, AuthorizationParams,
                                      AuthorizeError, RefreshToken, RegistrationError,
                                      TokenError)
from mcp.shared.auth import OAuthClientInformationFull, OAuthToken

from src.org.audit import AuditLog
from src.org.config import OrgSettings
from src.org.sessions import SessionStore, UserSession

log = logging.getLogger(__name__)

MAX_CLIENTS = 1000
_LOCALHOST_REDIRECT = re.compile(r"^http://(localhost|127\.0\.0\.1)(:\d{1,5})?/[^\s]*$")


def close_sessions(sessions: list[UserSession], audit: AuditLog, event: str,
                   **fields: object) -> None:
    """POST /Logout for each session (blocking: run in a worker thread)."""
    for session in sessions:
        audit.write(event, sap_user=session.sap_user, session=session.id, **fields)
        session.close()


# Audit event of each expiry reason (see SessionStore.expired).
EXPIRY_EVENTS = {"cap": "session_expired_cap", "idle": "session_expired",
                 "code_not_exchanged": "session_expired", "takeover_expired": "takeover_expired"}


def close_expired(store: SessionStore, audit: AuditLog) -> int:
    """Close the Service Layer sessions of expired tokens (blocking)."""
    gone = store.expired()
    for session, reason in gone:
        close_sessions([session], audit, EXPIRY_EVENTS[reason], reason=reason)
    return len(gone)


class SapOAuthProvider:
    """Implements mcp.server.auth.provider.OAuthAuthorizationServerProvider."""

    def __init__(self, settings: OrgSettings, store: SessionStore, audit: AuditLog) -> None:
        self.settings = settings
        self.store = store
        self.audit = audit
        self._clients: OrderedDict[str, OAuthClientInformationFull] = OrderedDict()

    # -- clients (dynamic registration) ------------------------------------ #
    def redirect_allowed(self, uri: str) -> bool:
        if uri in self.settings.allowed_redirect_uris:
            return True
        return self.settings.allow_localhost_redirects and bool(_LOCALHOST_REDIRECT.match(uri))

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        return self._clients.get(client_id)

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        uris = [str(u) for u in client_info.redirect_uris or []]
        bad = [u for u in uris if not self.redirect_allowed(u)]
        if not uris or bad:
            log.warning("Client registration refused: redirect URI not allowed")
            raise RegistrationError("invalid_redirect_uri",
                                    "redirect_uri is not allowed by this server")
        self._clients[client_info.client_id] = client_info
        while len(self._clients) > MAX_CLIENTS:   # memory bound; oldest first
            self._clients.popitem(last=False)

    # -- authorization ------------------------------------------------------- #
    async def authorize(self, client: OAuthClientInformationFull,
                        params: AuthorizationParams) -> str:
        resource = self.settings.resource_url
        if params.resource and params.resource.rstrip("/") != resource:
            raise AuthorizeError("invalid_target", "Unknown resource")
        params = params.model_copy(update={"resource": resource})
        req = self.store.add_pending(client.client_id, params)
        return f"{self.settings.public_url}/login?req={req}"

    async def load_authorization_code(self, client: OAuthClientInformationFull,
                                      authorization_code: str) -> AuthorizationCode | None:
        return self.store.load_code(authorization_code, client.client_id)

    async def exchange_authorization_code(self, client: OAuthClientInformationFull,
                                          authorization_code: AuthorizationCode) -> OAuthToken:
        exchanged = self.store.exchange_code(authorization_code.code)
        if exchanged is None:
            raise TokenError("invalid_grant", "authorization code is no longer valid")
        token, session = exchanged
        # expires_in announces what is left of the absolute limit
        # (max_token_hours). The token ends earlier only after idle_hours
        # without use (when configured), when SAP drops the session (401) or
        # when it is closed (takeover, administrator, restart): then 401.
        expires_in = max(1, int(session.deadline - self.store.clock()))
        return OAuthToken(access_token=token, token_type="Bearer", expires_in=expires_in)

    # -- no refresh tokens: the token ends with the SAP session ---------------- #
    async def load_refresh_token(self, client: OAuthClientInformationFull,
                                 refresh_token: str) -> RefreshToken | None:
        return None

    async def exchange_refresh_token(self, client: OAuthClientInformationFull,
                                     refresh_token: RefreshToken,
                                     scopes: list[str]) -> OAuthToken:
        raise TokenError("invalid_grant", "refresh tokens are not supported")

    # -- bearer verification -------------------------------------------------- #
    async def load_access_token(self, token: str) -> AccessToken | None:
        await self.sweep()
        info = self.store.token_info(token)
        if info is None:
            return None
        client_id, resource, session = info
        return AccessToken(token=token, client_id=client_id, scopes=[],
                           expires_at=int(session.expires_at()), resource=resource,
                           subject=session.sap_user)

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        session = self.store.revoke(token.token)
        if session is not None:
            await anyio.to_thread.run_sync(close_sessions, [session], self.audit,
                                           "token_revoked")

    async def sweep(self) -> None:
        """Close the Service Layer sessions of expired tokens."""
        gone = self.store.expired()
        if gone:
            def close() -> None:
                for session, reason in gone:
                    close_sessions([session], self.audit, EXPIRY_EVENTS[reason], reason=reason)
            await anyio.to_thread.run_sync(close)
