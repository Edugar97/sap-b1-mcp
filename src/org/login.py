"""Login page of organization mode: GET/POST /login and GET /login/logo.

POST /login opens the user's own Service Layer session (POST /Login with the
SAP user name and password). The password is used for that one request and
is never stored, logged, audited, echoed back or put in an error message.
The page never says which credential was wrong.
"""
from __future__ import annotations

import asyncio
import html
import logging
import weakref
from pathlib import Path
from string import Template
from typing import Callable
from urllib.parse import urlsplit

import anyio.to_thread
from starlette.requests import Request
from starlette.responses import FileResponse, HTMLResponse, RedirectResponse, Response

from src.org.audit import AuditLog
from src.org.config import OrgSettings
from src.org.lockout import UserLockout
from src.org.provider import close_sessions
from src.org.rate_limit import LoginRateLimiter
from src.org.sessions import SessionStore
from src.service_layer import (AuthenticationError, PasswordExpiredError, ServiceLayerError,
                               UserSessionClient)

log = logging.getLogger(__name__)

NEUTRAL_TEMPLATE = Path(__file__).parent / "templates" / "login.html"
LOGO_TYPES = {".png": "image/png", ".svg": "image/svg+xml", ".jpg": "image/jpeg",
              ".jpeg": "image/jpeg", ".webp": "image/webp"}
MAX_FIELD_LENGTH = 256
FAVICON_TYPES = {"favicon.ico": "image/x-icon", "favicon.png": "image/png"}
SCRIPT_PATH = "/login/login.js"
TAKEOVER_PATH = "/login/takeover"
SCRIPT_TAG = f'<script src="{SCRIPT_PATH}" defer></script>'
# Disables the submit button once the form is sent (no double submit) and
# enables it again when the page comes back from the browser's cache.
LOGIN_SCRIPT = """\
(function () {
  "use strict";
  var forms = document.querySelectorAll("form[action^='/login']");
  if (!forms.length) { return; }
  var buttons = document.querySelectorAll("form[action^='/login'] button");
  for (var f = 0; f < forms.length; f++) {
    forms[f].addEventListener("submit", function () {
      for (var i = 0; i < buttons.length; i++) {
        buttons[i].disabled = true;
        buttons[i].setAttribute("aria-busy", "true");
      }
    });
  }
  window.addEventListener("pageshow", function (event) {
    if (!event.persisted) { return; }
    for (var i = 0; i < buttons.length; i++) {
      buttons[i].disabled = false;
      buttons[i].removeAttribute("aria-busy");
    }
  });
})();
"""

BASE_HEADERS = {
    "Cache-Control": "no-store",
    "Pragma": "no-cache",
    "X-Frame-Options": "DENY",
    "X-Content-Type-Options": "nosniff",
    # "same-origin", not "no-referrer": with no-referrer browsers send
    # "Origin: null" on the form POST, which the origin check must reject.
    # Cross-origin requests (the redirect to Claude) still get no Referer.
    "Referrer-Policy": "same-origin",
}


def form_action_sources(settings: OrgSettings) -> list[str]:
    """CSP form-action sources: 'self' plus the origin of every allowed
    redirect URI. Chrome applies form-action to the redirect that follows the
    POST, so the 302 to Claude needs its origin listed."""
    sources = ["'self'"]
    for uri in settings.allowed_redirect_uris:
        origin = _origin_of(str(uri))
        if origin and origin not in sources:
            sources.append(origin)
    if settings.allow_localhost_redirects:   # development flag only
        sources += ["http://localhost:*", "http://127.0.0.1:*"]
    return sources


def security_headers(settings: OrgSettings) -> dict[str, str]:
    csp = ("default-src 'none'; script-src 'self'; style-src 'unsafe-inline'; "
           "img-src 'self'; form-action " + " ".join(form_action_sources(settings)) +
           "; frame-ancestors 'none'; base-uri 'none'")
    return {**BASE_HEADERS, "Content-Security-Policy": csp}

SessionFactory = Callable[[str], UserSessionClient]


def client_ip(request: Request, trust_cloudflare_header: bool) -> str:
    """The client IP. CF-Connecting-IP is trusted only on connections from the
    local tunnel (127.0.0.1)."""
    peer = request.client.host if request.client else "unknown"
    if trust_cloudflare_header and peer == "127.0.0.1":
        forwarded = request.headers.get("cf-connecting-ip", "").strip()
        if forwarded:
            return forwarded[:64]
    return peer


def _origin_of(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}" if parts.scheme and parts.netloc else ""


def form_origin_problem(request: Request, public_origin: str) -> str | None:
    """Why a POST /login must be refused as cross-site, or None when it is fine.

    The check compares against the public URL (behind the tunnel the local Host
    is irrelevant). Origin decides when the browser sends a real one; when it
    is absent or "null" (privacy settings), the Referer origin or the
    browser-set Sec-Fetch-Site header decides.
    """
    origin = request.headers.get("origin", "").strip()
    if origin and origin != "null":
        return None if origin == public_origin else f"origin {origin[:100]!r} is not the public URL"
    referer = request.headers.get("referer", "").strip()
    if referer:
        if _origin_of(referer) == public_origin:
            return None
        return f"referer origin {_origin_of(referer)[:100]!r} is not the public URL"
    site = request.headers.get("sec-fetch-site", "").strip().lower()
    if site:
        return None if site == "same-origin" else f"sec-fetch-site is {site[:20]!r}"
    if origin == "null":
        return "origin is null and there is no referer or sec-fetch-site"
    return None   # no browser headers at all: not a browser, so not CSRF


class LoginPage:
    def __init__(self, settings: OrgSettings, store: SessionStore, limiter: LoginRateLimiter,
                 audit: AuditLog, open_client: SessionFactory, lockout: UserLockout) -> None:
        self.settings = settings
        self.store = store
        self.limiter = limiter
        self.lockout = lockout
        self._user_locks: weakref.WeakValueDictionary[str, asyncio.Lock] = (
            weakref.WeakValueDictionary())
        self.audit = audit
        self.open_client = open_client
        self.texts = settings.login_texts
        self.template = Template(self._template_path().read_text(encoding="utf-8"))
        self.logo = self._logo_path()
        self.favicon = self._favicon_path()
        self.headers = security_headers(settings)

    def _favicon_path(self) -> Path | None:
        folder = self.settings.login_template_dir
        if folder is None:
            return None
        return next((folder / name for name in FAVICON_TYPES if (folder / name).is_file()), None)

    def _template_path(self) -> Path:
        folder = self.settings.login_template_dir
        if folder is not None and (folder / "login.html").is_file():
            return folder / "login.html"
        return NEUTRAL_TEMPLATE

    def _logo_path(self) -> Path | None:
        folder = self.settings.login_template_dir
        if folder is None:
            return None
        # "logo.<ext>" (e.g. "logo.png") first, then any "logo*.<ext>".
        candidates = [folder / f"logo{suffix}" for suffix in LOGO_TYPES]
        if folder.is_dir():
            candidates += sorted(p for p in folder.iterdir()
                                 if p.name.lower().startswith("logo")
                                 and p.suffix.lower() in LOGO_TYPES)
        return next((p for p in candidates if p.is_file()), None)

    # -- rendering ----------------------------------------------------------- #
    def render(self, req: str, error_key: str | None = None, status: int = 200,
               takeover: str | None = None) -> HTMLResponse:
        t = {k: html.escape(v) for k, v in self.texts.items()}
        error = (f'<p class="error" role="alert">{t[error_key]}</p>' if error_key else "")
        if error_key == "session_limit":
            if takeover is not None:
                # Single-use token of this validated login (no password inside).
                error += (f'<form method="post" action="{TAKEOVER_PATH}" class="takeover">'
                          f'<input type="hidden" name="req" value="{html.escape(req, quote=True)}">'
                          f'<input type="hidden" name="takeover" '
                          f'value="{html.escape(takeover, quote=True)}">'
                          f'<button type="submit">{t["takeover_button"]}</button></form>')
            else:
                error = (f'<p class="error" role="alert">{t["session_limit"]} '
                         f'{t["contact_it"]}</p>')
        logo = '<img class="logo" src="/login/logo" alt="">' if self.logo else ""
        source = self.template.template
        page = self.template.safe_substitute(
            lang=t["lang"], title=t["title"], intro=t["intro"], note=t["note"], button=t["button"],
            user_label=t["user_label"], password_label=t["password_label"],
            error=error, logo=logo, req=html.escape(req or "", quote=True), scripts=SCRIPT_TAG)
        if "$scripts" not in source and "${scripts}" not in source:
            # Templates without the placeholder still get the script.
            lower = page.lower()
            at = lower.rfind("</body>")
            page = (page[:at] + SCRIPT_TAG + page[at:]) if at >= 0 else page + SCRIPT_TAG
        return HTMLResponse(page, status_code=status, headers=self.headers)

    def _closed_request(self, req: str) -> HTMLResponse:
        """Page for a request id that is no longer pending."""
        if self.store.completed(req):
            return self.render("", "already_completed", 409)
        return self.render("", "expired_request", 403)

    # -- routes -------------------------------------------------------------- #
    async def get(self, request: Request) -> Response:
        req = request.query_params.get("req", "")
        if self.store.pending(req) is None:
            return self._closed_request(req)
        return self.render(req)

    async def script(self, request: Request) -> Response:
        return Response(LOGIN_SCRIPT, media_type="text/javascript; charset=utf-8",
                        headers={"Cache-Control": "public, max-age=3600",
                                 "X-Content-Type-Options": "nosniff"})

    async def favicon_file(self, request: Request) -> Response:
        if self.favicon is None:
            return Response(status_code=204, headers={"Cache-Control": "public, max-age=86400"})
        return FileResponse(self.favicon, media_type=FAVICON_TYPES[self.favicon.name],
                            headers={"Cache-Control": "public, max-age=86400",
                                     "X-Content-Type-Options": "nosniff"})

    async def logo_file(self, request: Request) -> Response:
        if self.logo is None:
            return Response(status_code=404)
        return FileResponse(self.logo, media_type=LOGO_TYPES[self.logo.suffix.lower()],
                            headers={"Cache-Control": "public, max-age=86400",
                                     "X-Content-Type-Options": "nosniff"})

    def _deny(self, req: str, ip: str, username: str, reason: str,
              password_checked: bool = False) -> HTMLResponse:
        """A user not allowed in organization mode. It counts for the IP limit;
        not for the user's lockout (SAP did not reject a password).

        Refused before SAP (blocked_users / allowed_users): the password was
        never checked, so the page is the same as for wrong credentials.
        Refused after SAP accepted the password (superuser not allowed): only
        the owner of the password gets here, so the page says the user has no
        access. The reason itself goes only to the audit trail."""
        self.limiter.failure(ip)
        self.audit.write("login_denied", sap_user=username, ip=ip, reason=reason)
        if password_checked:
            return self.render(req, "access_denied", 403)
        return self.render(req, "invalid_credentials", 401)

    def _lockout_unavailable(self, req: str, ip: str, username: str,
                             exc: Exception) -> HTMLResponse:
        """The lockout file cannot be read or written: refuse (fail closed)."""
        log.error("Login lockout state unavailable (%s): %s", type(exc).__name__, exc)
        self.audit.write("login_unavailable", sap_user=username, ip=ip,
                         error=f"lockout_{type(exc).__name__}")
        return self.render(req, "unavailable", 503)

    def _user_lock(self, username: str) -> asyncio.Lock:
        """One SAP login at a time per user, so parallel submits cannot get
        past the lockout limit between the check and the count."""
        key = UserLockout.key(username)
        lock = self._user_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._user_locks[key] = lock
        return lock

    async def post(self, request: Request) -> Response:
        ip = client_ip(request, self.settings.trust_cloudflare_ip_header)
        problem = form_origin_problem(request, self.settings.public_origin)
        if problem is not None:
            log.warning("POST /login rejected: %s", problem)
            self.audit.write("login_rejected", ip=ip, reason="cross_origin")
            return self.render("", "form_rejected", 403)
        form = await request.form()
        req = str(form.get("req") or "")[:MAX_FIELD_LENGTH]
        username = str(form.get("username") or "").strip()[:MAX_FIELD_LENGTH]
        password = str(form.get("password") or "")
        if len(password) > MAX_FIELD_LENGTH:
            password = ""
        await form.close()
        if self.store.pending(req) is None:
            reason = "already_completed" if self.store.completed(req) else "expired_request"
            log.warning("POST /login rejected: %s", reason.replace("_", " "))
            self.audit.write("login_rejected", ip=ip, reason=reason)
            return self._closed_request(req)

        if self.limiter.blocked(ip):
            self.audit.write("login_blocked", sap_user=username, ip=ip, reason="ip_limit")
            return self.render(req, "blocked", 429)
        if not username or not password:
            self.limiter.failure(ip)
            self.audit.write("login_failed", sap_user=username, ip=ip, reason="empty_field")
            return self.render(req, "invalid_credentials", 401)
        denial = self.settings.login_denial(username)
        if denial is not None:
            # Refused before SAP is called: the password never leaves this request.
            return self._deny(req, ip, username, denial)

        async with self._user_lock(username):
            try:
                locked = await anyio.to_thread.run_sync(self.lockout.is_locked, username)
            except (OSError, ValueError) as exc:
                return self._lockout_unavailable(req, ip, username, exc)
            if locked:
                # SAP is not called: the user's SAP counter must not move again.
                self.audit.write("login_blocked", sap_user=username, ip=ip,
                                 reason="user_locked")
                return self.render(req, "user_locked", 403)

            client = self.open_client(username)
            try:
                await anyio.to_thread.run_sync(client.open, password)
            except PasswordExpiredError as exc:
                client.close()
                # Right password, expired: not a failure (no count, no IP strike).
                self.audit.write("login_failed", sap_user=username, ip=ip,
                                 reason="password_expired", sap_code=exc.sap_code,
                                 http_status=exc.status_code)
                return self.render(req, "password_expired", 403)
            except AuthenticationError as exc:
                client.close()
                self.limiter.failure(ip)
                try:
                    failures, now_locked = await anyio.to_thread.run_sync(
                        self.lockout.record_failure, username)
                except (OSError, ValueError) as lock_exc:
                    return self._lockout_unavailable(req, ip, username, lock_exc)
                # Only SAP's numeric error code is kept, never its message.
                self.audit.write("login_failed", sap_user=username, ip=ip,
                                 sap_code=exc.sap_code, http_status=exc.status_code,
                                 failures=failures)
                if now_locked:
                    self.audit.write("user_locked", sap_user=username, ip=ip,
                                     failures=failures)
                    log.warning("SAP user %s locked in the connector after %d failed logins",
                                username, failures)
                    return self.render(req, "user_locked", 403)
                return self.render(req, "invalid_credentials", 401)
            except ServiceLayerError as exc:
                client.close()
                log.warning("Login could not reach the Service Layer (%s)", type(exc).__name__)
                self.audit.write("login_unavailable", sap_user=username, ip=ip,
                                 error=type(exc).__name__)
                return self.render(req, "unavailable", 503)
            finally:
                password = ""  # noqa: F841  not kept beyond this request

            superuser = await anyio.to_thread.run_sync(client.is_superuser)
            if superuser and not self.settings.superuser_allowed(username):
                await anyio.to_thread.run_sync(client.close)     # POST /Logout
                return self._deny(req, ip, username, "superuser", password_checked=True)
            superuser_check = ("unavailable" if superuser is None
                               else "allowed_superuser" if superuser else "ok")
            if superuser is None:
                log.warning("Could not read the SAP user record after login; "
                            "only blocked_users / allowed_users apply")
            try:
                await anyio.to_thread.run_sync(self.lockout.reset, username)
            except (OSError, ValueError) as exc:
                await anyio.to_thread.run_sync(client.close)
                return self._lockout_unavailable(req, ip, username, exc)

        session = self.store.new_session(client)
        session.superuser_check = superuser_check
        limit = self.settings.session_limit(username)
        done = self.store.complete_login(req, session, limit)
        if done.status == "expired":   # expired, or a parallel submit finished it first
            await anyio.to_thread.run_sync(session.close)
            return self._closed_request(req)
        if done.status == "limit":
            # Only reached with the RIGHT password: a wrong one never gets here.
            offer = self.settings.allow_takeover
            self.audit.write("login_rejected_session_limit", sap_user=username, ip=ip,
                             open_sessions=done.open_sessions, limit=limit,
                             takeover_offered=offer)
            if not offer:
                await anyio.to_thread.run_sync(session.close)      # POST /Logout
                return self.render(req, "session_limit", 409)
            token, replaced = self.store.park_takeover(req, session, ip)
            if replaced:
                await anyio.to_thread.run_sync(close_sessions, replaced, self.audit,
                                               "takeover_replaced")
            return self.render(req, "session_limit", 409, takeover=token)
        return self._signed_in(done.url, session, username, ip, superuser_check)

    def _signed_in(self, url: str, session, username: str, ip: str,
                   superuser_check: str, **extra: object) -> Response:
        # Only the redirect's origin is recorded (the URL carries the code).
        self.audit.write("login_ok", sap_user=username, ip=ip, superuser_check=superuser_check,
                         session_timeout_minutes=session.timeout_seconds // 60,
                         keepalive_minutes=round(session.keepalive_seconds / 60, 1),
                         redirect_status=302, redirect_origin=_origin_of(url), **extra)
        return RedirectResponse(url, status_code=302, headers=self.headers)

    async def takeover(self, request: Request) -> Response:
        """POST /login/takeover: the person confirmed "close the other session
        and sign in here". Valid only with the single-use token issued by a
        validated login of the same request, within TAKEOVER_SECONDS. The
        password is not asked again (and was never kept)."""
        ip = client_ip(request, self.settings.trust_cloudflare_ip_header)
        problem = form_origin_problem(request, self.settings.public_origin)
        if problem is not None:
            log.warning("POST %s rejected: %s", TAKEOVER_PATH, problem)
            self.audit.write("takeover_rejected", ip=ip, reason="cross_origin")
            return self.render("", "form_rejected", 403)
        form = await request.form()
        req = str(form.get("req") or "")[:MAX_FIELD_LENGTH]
        token = str(form.get("takeover") or "")[:MAX_FIELD_LENGTH]
        await form.close()
        if self.limiter.blocked(ip):
            self.audit.write("login_blocked", ip=ip, reason="ip_limit")
            return self.render(req if self.store.pending(req) else "", "blocked", 429)
        parked, reason = self.store.claim_takeover(token, req)
        if parked is not None and reason != "ok":
            await anyio.to_thread.run_sync(parked.session.close)    # POST /Logout
        if parked is None or reason != "ok":
            self.limiter.failure(ip)
            self.audit.write("takeover_rejected", ip=ip, reason=reason,
                             sap_user=parked.session.sap_user if parked else None)
            if self.store.pending(req) is None:
                return self._closed_request(req)
            return self.render(req, "takeover_expired", 403)
        session = parked.session
        username = session.sap_user
        limit = self.settings.session_limit(username)
        done = self.store.complete_login(req, session, limit, takeover=True)
        if done.status != "ok":
            await anyio.to_thread.run_sync(session.close)
            return self._closed_request(req)
        for old in done.evicted:
            self.audit.write("session_takeover", sap_user=username, ip=ip,
                             closed_session=old.id, limit=limit)
        if done.evicted:
            await anyio.to_thread.run_sync(close_sessions, done.evicted, self.audit,
                                           "session_closed_takeover")
        return self._signed_in(done.url, session, username, ip, session.superuser_check,
                               takeover=True)
