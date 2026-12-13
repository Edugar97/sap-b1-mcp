"""SAP Business One Service Layer client.

Handles login, session keep-alive, transparent re-login when the session
expires, logout, and a small set of read-only OData queries.

Security notes:
- Credentials are passed in by the caller (see ``config.py``); this module never
  reads or writes them to disk.
- Neither the password nor the session cookie is ever logged or included in
  exception messages.
"""
from __future__ import annotations

import logging
import re
import time
from datetime import date
from typing import Any
from urllib.parse import quote

import httpx

log = logging.getLogger(__name__)


# --------------------------------------------------------------------------- #
# Exceptions
# --------------------------------------------------------------------------- #
class ServiceLayerError(Exception):
    """Base error for any Service Layer failure."""

    def __init__(self, message: str, status_code: int | None = None,
                 sap_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.sap_code = sap_code


class AuthenticationError(ServiceLayerError):
    """Login failed (bad credentials, bad CompanyDB, locked user...)."""


class PasswordExpiredError(AuthenticationError):
    """SAP accepted the credentials but the password expired or must be changed
    before the user can sign in. The message never carries SAP's text."""


# How the Service Layer words an expired / must-change password (English or
# Spanish client). Only used to classify; the text itself is never shown.
_PASSWORD_EXPIRED_TEXT = re.compile(
    r"password.{0,40}(expir|chang|renew)|(expir|chang).{0,40}password"
    r"|contrase.{0,40}(venc|caduc|cambi)|(venc|caduc|cambi).{0,40}contrase",
    re.IGNORECASE | re.DOTALL)


class NotFoundError(ServiceLayerError):
    """The requested entity does not exist."""


class ConnectionFailedError(ServiceLayerError):
    """Network or TLS problem reaching the Service Layer."""


class WriteNotAllowedError(ServiceLayerError):
    """A request would modify SAP and this client does not allow it."""


ACCESS_DENIED_MESSAGE = "The SAP user does not have permission to see this information."
# Service Layer authorization failures: HTTP 403, or an error whose message
# speaks of authorization / permission.
_ACCESS_DENIED_TEXT = re.compile(r"authori[sz]|permission|not permitted", re.IGNORECASE)


class AccessDeniedError(ServiceLayerError):
    """The SAP user may not read this information. The message never carries
    technical details."""


class SessionExpiredError(ServiceLayerError):
    """The Service Layer session of a user ended and cannot be renewed here
    (the client does not know the password)."""


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def odata_literal(value: str) -> str:
    """Return ``value`` as a safe OData string literal (quotes doubled)."""
    return "'" + str(value).replace("'", "''") + "'"


def _iso_date(value: str) -> str:
    """Validate ``value`` as an ISO date (YYYY-MM-DD) and return it normalized."""
    try:
        text = str(value).strip()
        if len(text) != 10:
            raise ValueError
        return date.fromisoformat(text).isoformat()
    except ValueError:
        # Not a ValueError: the server maps those to "configuration problem".
        raise ServiceLayerError(f"Invalid date {value!r}: expected YYYY-MM-DD") from None


def _today() -> date:
    """Today's date (a function so tests can freeze it)."""
    return date.today()


def _next_link(data: dict[str, Any]) -> str | None:
    """The next-page link of an OData response (v1 or v4 spelling), if any."""
    return data.get("odata.nextLink") or data.get("@odata.nextLink")


_FIELD_NAME = re.compile(r"[A-Za-z0-9_]+")
# The only non-GET request this client sends through _request: running an
# approved (MCP_ prefixed) stored query. Login/Logout use the session methods.
_SQL_QUERY_LIST_PATH = re.compile(r"/SQLQueries\('MCP_[A-Z0-9_]{1,26}'\)/List")


def _validate_field_names(names: list[str] | None, max_count: int) -> list[str]:
    """Allow only plain field names (letters, digits, underscore) into ``$select``."""
    if not names:
        return []
    if isinstance(names, str):
        names = [names]
    if len(names) > max_count:
        raise ServiceLayerError(f"Too many extra fields: at most {max_count}")
    bad = [n for n in names if not isinstance(n, str) or not _FIELD_NAME.fullmatch(n)]
    if bad:
        raise ServiceLayerError(
            f"Invalid field name(s) {bad!r}: only letters, digits and underscore are allowed")
    return list(names)


def _odata_metadata_key(key: str) -> bool:
    return key.startswith("odata.") or key.startswith("@odata") or key.startswith("@")


def _empty_value(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, bool):
        return False
    if isinstance(value, (int, float)):
        return value == 0
    if isinstance(value, str):
        return value.strip() == ""
    if isinstance(value, (list, dict)):
        return len(value) == 0
    return False


def _clean(value: Any, keep: frozenset[str] = frozenset()) -> Any:
    """Recursively drop OData metadata and null / empty / zero values.

    Keys in ``keep`` survive even when empty; nested objects that end up empty
    are dropped too.
    """
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if _odata_metadata_key(k):
                continue
            v = _clean(v, keep)
            if k in keep and v is not None:
                out[k] = v
            elif not _empty_value(v):
                out[k] = v
        return out
    if isinstance(value, list):
        items = [_clean(v, keep) for v in value]
        return [v for v in items if not _empty_value(v)]
    return value


def _drop_user_fields(value: Any) -> Any:
    """Recursively remove user-defined fields (U_*)."""
    if isinstance(value, dict):
        return {k: _drop_user_fields(v) for k, v in value.items() if not k.startswith("U_")}
    if isinstance(value, list):
        return [_drop_user_fields(v) for v in value]
    return value


def _query_string(params: dict[str, Any]) -> str:
    # Service Layer is happiest with %20 rather than '+' for spaces.
    return "&".join(
        f"{k}={quote(str(v), safe=chr(39) + '$(),/:')}" for k, v in params.items()
    )


def _parse_error(resp: httpx.Response) -> tuple[str, int | None]:
    """Extract (message, sap_code) from a Service Layer error body."""
    try:
        err = resp.json().get("error", {})
        message = err.get("message", {}).get("value") or resp.reason_phrase
        return str(message), err.get("code")
    except (ValueError, AttributeError):
        return resp.reason_phrase or "Unknown error", None


# --------------------------------------------------------------------------- #
# Client
# --------------------------------------------------------------------------- #
class ServiceLayerClient:
    """Thin, session-aware client for the SAP B1 Service Layer.

    Args:
        base_url: e.g. ``https://host:50000/b1s/v1``.
        company_db: SAP company database name.
        username / password: dedicated, least-privilege SAP user.
        verify: ``True`` (default), a path to a CA bundle, or ``False``.
            Prefer a CA bundle for self-signed certificates; ``False`` disables
            validation and logs a warning.
        timeout: per-request timeout in seconds.
        session_minutes: fallback session lifetime if the server does not report one.
        transport: optional ``httpx`` transport (used by the tests and the mock).
    """

    _EXPIRY_MARGIN = 60  # seconds: renew slightly before the server drops us

    def __init__(self, base_url: str, company_db: str, username: str, password: str,
                 *, verify: bool | str = True, timeout: float = 30.0,
                 session_minutes: int = 30,
                 transport: httpx.BaseTransport | None = None) -> None:
        self._company_db = company_db
        self._username = username
        self._password = password
        self._default_session_seconds = session_minutes * 60
        self._expires_at = 0.0
        if verify is False:
            log.warning("TLS verification is DISABLED. Use a CA bundle instead.")
        self._http = httpx.Client(
            base_url=base_url.rstrip("/"),
            verify=verify,
            timeout=timeout,
            transport=transport,
            # Service Layer returns 20 rows per page by default.
            headers={"Prefer": "odata.maxpagesize=100"},
        )

    def __repr__(self) -> str:  # never expose secrets
        return f"ServiceLayerClient(company_db={self._company_db!r}, user={self._username!r})"

    # -- context manager ---------------------------------------------------- #
    def __enter__(self) -> "ServiceLayerClient":
        self.login()
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    # -- session ------------------------------------------------------------ #
    @property
    def has_session(self) -> bool:
        return time.monotonic() < self._expires_at - self._EXPIRY_MARGIN

    def login(self) -> None:
        self._open_session(self._password)

    @property
    def session_seconds(self) -> int:
        """Inactivity timeout of the session (SessionTimeout from the login)."""
        return int(self._default_session_seconds)

    def _open_session(self, password: str) -> None:
        """POST /Login. ``password`` is used for this request only."""
        self._http.cookies.clear()
        try:
            resp = self._http.post("/Login", json={
                "CompanyDB": self._company_db,
                "UserName": self._username,
                "Password": password,
            })
        except httpx.HTTPError as exc:
            raise self._connection_error(exc) from None
        if resp.status_code != 200:
            message, code = _parse_error(resp)
            if _PASSWORD_EXPIRED_TEXT.search(message):
                raise PasswordExpiredError("Login failed: the SAP password expired",
                                           resp.status_code, code)
            raise AuthenticationError(f"Login failed: {message}", resp.status_code, code)
        # B1SESSION (and ROUTEID behind a load balancer) are kept in the cookie jar.
        try:
            minutes = int(resp.json().get("SessionTimeout") or 0)
        except (ValueError, TypeError, AttributeError):
            minutes = 0
        seconds = minutes * 60 if minutes > 0 else self._default_session_seconds
        self._default_session_seconds = seconds
        self._expires_at = time.monotonic() + seconds
        log.info("Service Layer session opened (company_db=%s)", self._company_db)

    def logout(self) -> None:
        if not self.has_session:
            return
        try:
            self._http.post("/Logout")
        except httpx.HTTPError:
            pass  # best effort: the session will expire on its own
        finally:
            self._expires_at = 0.0
            self._http.cookies.clear()

    def close(self) -> None:
        self.logout()
        self._http.close()

    # -- low-level request -------------------------------------------------- #
    def _write_allowed(self, method: str, path: str) -> bool:
        """Whether a non-GET request may be sent. ``path`` has no query string.

        This client is read-only: the single exception is POST to an approved
        query's List action. Subclasses (only the manual registration script)
        may widen this; the MCP server never does.
        """
        return method == "POST" and bool(_SQL_QUERY_LIST_PATH.fullmatch(path))

    def _request(self, method: str, path: str, *, params: dict[str, Any] | None = None,
                 json: Any = None, _retry: bool = True) -> Any:
        method = method.upper()
        if method != "GET" and not self._write_allowed(method, path.split("?", 1)[0]):
            raise WriteNotAllowedError(
                f"{method} {path.split('?', 1)[0]} is not allowed: this client is read-only")
        if not self.has_session:
            self.login()
        url = f"{path}?{_query_string(params)}" if params else path
        try:
            resp = self._http.request(method, url, json=json)
        except httpx.HTTPError as exc:
            raise self._connection_error(exc) from None

        if resp.status_code == 401 and _retry:
            self._session_rejected()
            return self._request(method, path, params=params, json=json, _retry=False)

        if resp.status_code == 404:
            message, code = _parse_error(resp)
            raise NotFoundError(message, 404, code)
        if resp.status_code >= 400:
            message, code = _parse_error(resp)
            if resp.status_code == 403 or (resp.status_code < 500 and resp.status_code != 401
                                           and _ACCESS_DENIED_TEXT.search(message)):
                log.info("Service Layer refused access (HTTP %s, code %s)",
                         resp.status_code, code)
                raise AccessDeniedError(ACCESS_DENIED_MESSAGE, resp.status_code, code)
            raise ServiceLayerError(message, resp.status_code, code)

        # Activity extends the (inactivity-based) session.
        self._expires_at = time.monotonic() + self._default_session_seconds
        return resp.json() if resp.content else None

    def _session_rejected(self) -> None:
        """The server answered 401: forget the session so the retry logs in again."""
        log.info("Session rejected by server; logging in again")
        self._expires_at = 0.0

    @staticmethod
    def _connection_error(exc: httpx.HTTPError) -> ConnectionFailedError:
        text = str(exc) or "no details"
        hint = ""
        if "CERTIFICATE_VERIFY_FAILED" in text or "certificate" in text.lower():
            hint = (" The server certificate is not trusted: set 'ca_bundle' in the "
                    "config to your CA/self-signed certificate.")
        # httpx messages contain the host and reason, never credentials.
        return ConnectionFailedError(
            f"Cannot reach the Service Layer ({type(exc).__name__}: {text}).{hint}")

    # -- read-only queries -------------------------------------------------- #
    def get_item(self, item_code: str, include_prices: bool = False) -> dict[str, Any]:
        """Basic item data. ``include_prices`` adds ItemPrices (one entry per
        price list: PriceList, Price, Currency)."""
        select = ("ItemCode,ItemName,ItemType,InventoryItem,QuantityOnStock,"
                  "QuantityOrderedFromVendors,QuantityOrderedByCustomers")
        if include_prices:
            select += ",SalesItem,Frozen,ItemPrices"
        try:
            return self._request("GET", f"/Items({odata_literal(item_code)})",
                                 params={"$select": select})
        except NotFoundError:
            raise NotFoundError(f"Item {item_code!r} not found", 404) from None

    def get_item_stock(self, item_code: str) -> dict[str, Any]:
        """Stock of one item, per warehouse."""
        try:
            data = self._request("GET", f"/Items({odata_literal(item_code)})", params={
                "$select": "ItemCode,ItemName,ItemWarehouseInfoCollection",
            })
        except NotFoundError:
            raise NotFoundError(f"Item {item_code!r} not found", 404) from None
        warehouses = []
        for w in data.get("ItemWarehouseInfoCollection", []):
            in_stock = w.get("InStock") or 0
            committed = w.get("Committed") or 0
            ordered = w.get("Ordered") or 0
            warehouses.append({
                "warehouse": w.get("WarehouseCode"),
                "in_stock": in_stock,
                "committed": committed,
                "ordered": ordered,
                "available": in_stock - committed + ordered,
            })
        return {"item_code": data["ItemCode"], "item_name": data.get("ItemName"),
                "warehouses": warehouses}

    def search_items(self, text: str, top: int = 20) -> list[dict[str, Any]]:
        """Items whose code or name contains ``text`` (case-sensitive on HANA)."""
        literal = odata_literal(text)
        data = self._request("GET", "/Items", params={
            "$filter": f"substringof({literal}, ItemCode) or substringof({literal}, ItemName)",
            "$select": "ItemCode,ItemName,QuantityOnStock",
            "$orderby": "ItemCode",
            "$top": max(1, min(int(top), 100)),
        })
        return data.get("value", [])

    BP_FIELDS = ("CardCode", "CardName", "CardType", "Currency", "CurrentAccountBalance",
                 "OpenOrdersBalance", "OpenDeliveryNotesBalance", "Frozen", "PriceListNum")
    # Standard tax-identification fields returned with include_user_fields.
    BP_TAX_ID_FIELDS = ("FederalTaxID", "AdditionalID", "UnifiedFederalTaxID")

    def get_business_partner(self, card_code: str,
                             include_user_fields: bool = False) -> dict[str, Any]:
        """Business partner with balances.

        With ``include_user_fields`` the standard tax-identification fields and
        every user-defined field (U_*) are added.
        """
        # Without $select the Service Layer returns every field, including U_*.
        params = {} if include_user_fields else {"$select": ",".join(self.BP_FIELDS)}
        try:
            row = self._request("GET", f"/BusinessPartners({odata_literal(card_code)})",
                                params=params)
        except NotFoundError:
            raise NotFoundError(f"Business partner {card_code!r} not found", 404) from None
        if not include_user_fields:
            return row
        result = {k: row.get(k) for k in self.BP_FIELDS + self.BP_TAX_ID_FIELDS}
        result.update({k: v for k, v in row.items() if k.startswith("U_")})
        return result

    MAX_CUSTOMERS = 50000

    def list_customers(self, extra_fields: list[str] | None = None) -> list[dict[str, Any]]:
        """Every customer (CardType cCustomer, never vendors or leads) with
        CardCode, CardName, CardType and the validated ``extra_fields``, following
        every page up to ``MAX_CUSTOMERS``. Used for matching only: callers must
        never return this list to the user."""
        fields = ["CardCode", "CardName", "CardType"]
        fields += [f for f in _validate_field_names(extra_fields, 5) if f not in fields]
        data = self._request("GET", "/BusinessPartners", params={
            "$filter": "CardType eq 'cCustomer'",
            "$select": ",".join(fields),
            "$orderby": "CardCode",
        })
        rows: list[dict[str, Any]] = list(data.get("value", []))
        next_link = _next_link(data)
        while next_link and len(rows) < self.MAX_CUSTOMERS:
            data = self._request("GET", self._relative_link(next_link))
            rows.extend(data.get("value", []))
            next_link = _next_link(data)
        return [{k: r.get(k) for k in fields} for r in rows]

    def find_customers_by_word(self, word: str, limit: int = 50) -> list[dict[str, Any]]:
        """Customers (CardType cCustomer) whose CardName contains ``word``.

        Comparison on HANA is case-sensitive, so the word is searched in upper,
        title and lower case. Returns at most ``limit + 1`` rows so the caller
        can tell that the limit was exceeded. Used for matching only: callers
        must never return these rows to the user.
        """
        variants = dict.fromkeys((word.upper(), word.title(), word.lower()))
        contains = " or ".join(f"substringof({odata_literal(v)}, CardName)" for v in variants)
        data = self._request("GET", "/BusinessPartners", params={
            "$filter": f"CardType eq 'cCustomer' and ({contains})",
            "$select": "CardCode,CardName,CardType",
            "$orderby": "CardCode",
            "$top": max(1, int(limit)) + 1,
        })
        rows: list[dict[str, Any]] = list(data.get("value", []))
        next_link = _next_link(data)
        while next_link and len(rows) <= limit:
            data = self._request("GET", self._relative_link(next_link))
            rows.extend(data.get("value", []))
            next_link = _next_link(data)
        return [{k: r.get(k) for k in ("CardCode", "CardName", "CardType")}
                for r in rows[:limit + 1]]

    # -- sales orders (ORDR) ------------------------------------------------ #
    ORDER_FIELDS = ("DocEntry", "DocNum", "CardCode", "CardName", "DocDate",
                    "DocDueDate", "DocTotal", "DocCurrency")
    # DocEntry is the tie-breaker so that paging over equal dates is stable.
    ORDER_SORTS = {
        "doc_date": "DocDate desc,DocEntry desc",
        "due_date": "DocDueDate asc,DocEntry asc",
        "due_date_desc": "DocDueDate desc,DocEntry desc",
    }
    ORDER_LINE_SUMMARY_FIELDS = ("LineNum", "ItemCode", "ItemDescription", "Quantity",
                                 "RemainingOpenQuantity", "ShipDate", "LineTotal")
    MAX_RESULTS_LIMIT = 1000
    MAX_EXTRA_FIELDS = 50

    def get_open_orders(self, card_code: str | None = None, *,
                        order_by: str = "doc_date",
                        due_from: str | None = None, due_to: str | None = None,
                        overdue_only: bool = False,
                        max_results: int = 100,
                        extra_fields: list[str] | None = None,
                        include_lines: bool = False) -> dict[str, Any]:
        """Open sales orders, optionally for one customer and/or a due-date range.

        ``order_by``: ``"doc_date"`` (newest document first), ``"due_date"``
        (earliest delivery date first) or ``"due_date_desc"`` (latest delivery
        date first). ``due_from`` / ``due_to`` are inclusive ISO dates on
        DocDueDate. ``overdue_only`` keeps orders whose DocDueDate is before today.
        ``extra_fields`` adds header fields to each summary (names are validated
        before they reach ``$select``). ``include_lines`` adds a short summary of
        every document line. Pages are followed through ``odata.nextLink`` until
        ``max_results`` rows are collected; ``has_more`` tells whether SAP had
        more matching orders that were not returned.
        """
        if order_by not in self.ORDER_SORTS:
            raise ServiceLayerError(
                f"Invalid order_by {order_by!r}: expected one of {sorted(self.ORDER_SORTS)}")
        limit = max(1, min(int(max_results), self.MAX_RESULTS_LIMIT))
        header_fields = list(self.ORDER_FIELDS)
        for name in _validate_field_names(extra_fields, self.MAX_EXTRA_FIELDS):
            if name not in header_fields:
                header_fields.append(name)
        select = header_fields + (["DocumentLines"] if include_lines else [])

        filters = ["DocumentStatus eq 'bost_Open'"]
        if card_code:
            filters.append(f"CardCode eq {odata_literal(card_code)}")
        for op, value in (("ge", due_from), ("le", due_to)):
            if value:
                filters.append(f"DocDueDate {op} {odata_literal(_iso_date(value))}")
        if overdue_only:
            filters.append(f"DocDueDate lt {odata_literal(_today().isoformat())}")

        data = self._request("GET", "/Orders", params={
            "$filter": " and ".join(filters),
            "$select": ",".join(select),
            "$orderby": self.ORDER_SORTS[order_by],
        })
        rows: list[dict[str, Any]] = list(data.get("value", []))
        next_link = _next_link(data)
        while next_link and len(rows) < limit:
            data = self._request("GET", self._relative_link(next_link))
            rows.extend(data.get("value", []))
            next_link = _next_link(data)

        has_more = len(rows) > limit or bool(next_link)
        orders = []
        for row in rows[:limit]:
            order = {k: row.get(k) for k in header_fields}
            if include_lines:
                order["Lines"] = [{k: line.get(k) for k in self.ORDER_LINE_SUMMARY_FIELDS}
                                  for line in row.get("DocumentLines") or []]
            orders.append(order)
        return {"orders": orders, "count": len(orders), "has_more": has_more}

    # Kept even when zero: a zero here is information, not noise (LineNum 0 is
    # the first line, an open quantity of 0 means fully delivered).
    ORDER_KEEP_WHEN_EMPTY = frozenset({
        "DocEntry", "DocNum", "DocTotal", "LineNum", "Quantity",
        "RemainingOpenQuantity", "Price", "LineTotal",
    })

    def get_sales_order(self, doc_num: int | None = None, doc_entry: int | None = None, *,
                        include_lines: bool = True, include_user_fields: bool = True,
                        raw: bool = False) -> dict[str, Any]:
        """Every field of one sales order (ORDR header, RDR1 lines in DocumentLines).

        Give exactly one of ``doc_num`` (resolved to DocEntry first) or
        ``doc_entry``. User-defined fields (U_*) are discovered dynamically.
        Unless ``raw`` is set, OData metadata and null / empty / zero values are
        removed (except the key fields in ``ORDER_KEEP_WHEN_EMPTY``).
        """
        if (doc_num is None) == (doc_entry is None):
            raise ServiceLayerError("Give exactly one of doc_num or doc_entry")
        entry = int(doc_entry) if doc_entry is not None else self._order_entry(int(doc_num))
        try:
            # No $select: the entity endpoint then returns every field, U_* included.
            order = self._request("GET", f"/Orders({entry})")
        except NotFoundError:
            raise NotFoundError(f"Sales order with DocEntry {entry} not found", 404) from None

        if not include_lines:
            order.pop("DocumentLines", None)
        if not include_user_fields:
            order = _drop_user_fields(order)
        return order if raw else _clean(order, self.ORDER_KEEP_WHEN_EMPTY)

    # -- approved stored queries (SQLQueries) ------------------------------- #
    def run_sql_query(self, code: str, param_list: str = "",
                      max_results: int = 100) -> dict[str, Any]:
        """Run a stored query through ``POST /SQLQueries('code')/List``.

        ``param_list`` must already be validated (see ``src.queries``). Pages are
        followed (re-posting the same body) until ``max_results`` rows.
        """
        path = f"/SQLQueries('{code}')/List"
        if not _SQL_QUERY_LIST_PATH.fullmatch(path):
            raise WriteNotAllowedError(f"Query code {code!r} is not an approved MCP_ query")
        limit = max(1, min(int(max_results), self.MAX_RESULTS_LIMIT))
        body = {"ParamList": param_list} if param_list else None
        try:
            data = self._request("POST", path, json=body)
        except NotFoundError:
            raise NotFoundError(
                f"Query {code} is not registered in SAP: run scripts/register_queries.py "
                "--apply", 404) from None
        rows: list[dict[str, Any]] = list(data.get("value", []))
        next_link = _next_link(data)
        while next_link and len(rows) < limit:
            data = self._request("POST", self._relative_link(next_link), json=body)
            rows.extend(data.get("value", []))
            next_link = _next_link(data)
        has_more = len(rows) > limit or bool(next_link)
        clean = [{k: v for k, v in r.items() if not _odata_metadata_key(k)} for r in rows[:limit]]
        return {"code": code, "rows": clean, "count": len(clean), "has_more": has_more}

    def _order_entry(self, doc_num: int) -> int:
        """Resolve a sales order DocNum to its DocEntry."""
        data = self._request("GET", "/Orders", params={
            "$filter": f"DocNum eq {doc_num}",
            "$select": "DocEntry,DocNum,DocDate",
        })
        rows = data.get("value", [])
        if not rows:
            raise NotFoundError(f"Sales order {doc_num} not found", 404)
        if len(rows) > 1:  # DocNum repeats across numbering series
            options = ", ".join(f"DocEntry {r.get('DocEntry')} ({r.get('DocDate')})" for r in rows)
            raise ServiceLayerError(
                f"DocNum {doc_num} matches several sales orders: {options}. "
                "Call again with doc_entry.")
        return int(rows[0]["DocEntry"])

    def _relative_link(self, link: str) -> str:
        """Turn a Service Layer nextLink into a path relative to the base URL.

        Absolute links are refused so a crafted response can never send the
        session cookie to another host.
        """
        if "://" in link or link.startswith("//"):
            raise ServiceLayerError("Unexpected absolute nextLink from the Service Layer")
        base_path = self._http.base_url.path.rstrip("/")
        if base_path and link.startswith(base_path + "/"):
            link = link[len(base_path):]
        return link if link.startswith("/") else "/" + link

    # -- activities (OCLG) -------------------------------------------------- #
    # Key fields returned for every activity. User-defined fields (U_*) are
    # added dynamically when requested, so none of them is named here.
    ACTIVITY_FIELDS = (
        "ActivityCode", "ActivityDate", "ActivityTime", "StartDate", "StartTime",
        "EndDueDate", "EndTime", "Duration", "DurationType", "PreviousActivity",
        "Activity", "ActivityType", "Subject", "Priority",
        "CardCode", "HandledBy", "HandledByEmployee", "UserSignature",
        "DocType", "DocTypeEx", "DocEntry", "DocNum",
        "Notes", "Details", "Status", "Closed", "CloseDate",
    )

    @classmethod
    def _shape_activity(cls, row: dict[str, Any], include_user_fields: bool) -> dict[str, Any]:
        """Keep the key fields (in a stable order) plus, optionally, every U_* field."""
        result = {k: row.get(k) for k in cls.ACTIVITY_FIELDS}
        if include_user_fields:
            result.update({k: v for k, v in row.items() if k.startswith("U_")})
        return result

    def _activity_params(self, include_user_fields: bool) -> dict[str, Any]:
        # Without $select the Service Layer returns every field, including U_*.
        return {} if include_user_fields else {"$select": ",".join(self.ACTIVITY_FIELDS)}

    def list_recent_activities(self, top: int = 20, card_code: str | None = None,
                               handled_by_user: int | None = None,
                               date_from: str | None = None, date_to: str | None = None,
                               include_user_fields: bool = False,
                               date_property: str = "StartDate") -> list[dict[str, Any]]:
        """Most recently entered activities first (highest ActivityCode first).

        ``date_from`` / ``date_to`` are inclusive ISO dates (YYYY-MM-DD) on
        ``date_property``: StartDate (the activity's start date, OCLG.Recontact)
        by default; ActivityDate is the date it was entered (OCLG.CntctDate).
        ``handled_by_user`` is the internal SAP user code (HandledBy).
        """
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]*", date_property):
            raise ServiceLayerError(f"Invalid date property {date_property!r}")
        filters = []
        if card_code:
            filters.append(f"CardCode eq {odata_literal(card_code)}")
        if handled_by_user is not None:
            filters.append(f"HandledBy eq {int(handled_by_user)}")
        for op, value in (("ge", date_from), ("le", date_to)):
            if value:
                iso = _iso_date(value)
                filters.append(f"{date_property} {op} {odata_literal(iso)}")
        params = self._activity_params(include_user_fields)
        if filters:
            params["$filter"] = " and ".join(filters)
        params["$orderby"] = "ActivityCode desc"
        params["$top"] = max(1, min(int(top), 100))
        data = self._request("GET", "/Activities", params=params)
        return [self._shape_activity(r, include_user_fields) for r in data.get("value", [])]

    def get_activity(self, activity_code: int,
                     include_user_fields: bool = False) -> dict[str, Any]:
        """One activity by its code."""
        code = int(activity_code)
        try:
            row = self._request("GET", f"/Activities({code})",
                                params=self._activity_params(include_user_fields))
        except NotFoundError:
            raise NotFoundError(
                f"Activity {code} not found: no activity has that code. Use "
                "list_recent_activities to get valid activity codes.", 404) from None
        return self._shape_activity(row, include_user_fields)

    # -- employees (OHEM) --------------------------------------------------- #
    # Identification fields only: no salary, ID numbers, addresses or contact data.
    EMPLOYEE_FIELDS = (
        "EmployeeID", "FirstName", "MiddleName", "LastName", "JobTitle",
        "Department", "Position", "Branch", "ApplicationUserID", "StartDate", "Active",
    )

    @classmethod
    def _shape_employee(cls, row: dict[str, Any]) -> dict[str, Any]:
        """Keep the identification fields and add FullName."""
        result = {k: row.get(k) for k in cls.EMPLOYEE_FIELDS}
        names = (row.get("FirstName"), row.get("MiddleName"), row.get("LastName"))
        result["FullName"] = " ".join(n.strip() for n in names if n and n.strip()) or None
        return result

    def get_employee(self, employee_id: int) -> dict[str, Any]:
        """One employee by its EmployeeID (empID), e.g. an activity's HandledByEmployee."""
        emp_id = int(employee_id)
        try:
            row = self._request("GET", f"/EmployeesInfo({emp_id})",
                                params={"$select": ",".join(self.EMPLOYEE_FIELDS)})
        except NotFoundError:
            raise NotFoundError(f"Employee {emp_id} not found", 404) from None
        return self._shape_employee(row)

    def list_recent_employees(self, top: int = 20,
                              active_only: bool = False) -> list[dict[str, Any]]:
        """Most recently registered employees first (highest EmployeeID first)."""
        params: dict[str, Any] = {"$select": ",".join(self.EMPLOYEE_FIELDS)}
        if active_only:
            params["$filter"] = "Active eq 'tYES'"
        params["$orderby"] = "EmployeeID desc"
        params["$top"] = max(1, min(int(top), 100))
        data = self._request("GET", "/EmployeesInfo", params=params)
        return [self._shape_employee(r) for r in data.get("value", [])]

    # Letters, digits and "_": user tables are exposed as U_<TABLE>.
    _ENTITY_SET = re.compile(r"[A-Za-z][A-Za-z0-9_]*")

    def get_collection(self, entity_set: str, fields: list[str] | None, *,
                       filter: str | None = None, orderby: str | None = None,
                       max_rows: int = 10000) -> tuple[list[dict[str, Any]], bool]:
        """Read-only GET of an entity set, following every page up to
        ``max_rows``. ``fields`` are validated before they reach ``$select``;
        None means no $select (every field, user-defined fields included;
        OData metadata removed). ``filter`` / ``orderby`` must be built by the
        caller from validated or escaped values. Returns (rows, has_more)."""
        if not self._ENTITY_SET.fullmatch(entity_set):
            raise ServiceLayerError(f"Invalid entity set {entity_set!r}")
        select = None if fields is None else _validate_field_names(fields, 100)
        params: dict[str, Any] = {} if select is None else {"$select": ",".join(select)}
        if filter:
            params["$filter"] = filter
        if orderby:
            params["$orderby"] = orderby
        data = self._request("GET", f"/{entity_set}", params=params)
        rows: list[dict[str, Any]] = list(data.get("value", []))
        next_link = _next_link(data)
        while next_link and len(rows) <= max_rows:
            data = self._request("GET", self._relative_link(next_link))
            rows.extend(data.get("value", []))
            next_link = _next_link(data)
        has_more = len(rows) > max_rows or bool(next_link)
        if select is None:
            clean = [{k: v for k, v in r.items() if not _odata_metadata_key(k)}
                     for r in rows[:max_rows]]
        else:
            clean = [{k: r.get(k) for k in select} for r in rows[:max_rows]]
        return clean, has_more

    def get_employee_name(self, employee_id: int) -> dict[str, Any]:
        """First and last name of one employee, and nothing else (organization mode)."""
        emp_id = int(employee_id)
        try:
            row = self._request("GET", f"/EmployeesInfo({emp_id})",
                                params={"$select": "FirstName,LastName"})
        except NotFoundError:
            raise NotFoundError(f"Employee {emp_id} not found", 404) from None
        return {"FirstName": row.get("FirstName"), "LastName": row.get("LastName")}

    # -- production orders (OWOR / WOR1) ------------------------------------ #
    PRODUCTION_ORDER_FIELDS = (
        "AbsoluteEntry", "DocumentNumber", "ItemNo", "ProductDescription",
        "ProductionOrderStatus", "ProductionOrderType", "PlannedQuantity",
        "CompletedQuantity", "RejectedQuantity", "PostingDate", "StartDate", "DueDate",
        "Warehouse", "Remarks",
    )
    PRODUCTION_ORDER_STATUSES = {
        "planned": "boposPlanned", "released": "boposReleased",
        "closed": "boposClosed", "cancelled": "boposCancelled",
    }
    PRODUCTION_DATE_FIELDS = {"due_date": "DueDate", "posting_date": "PostingDate",
                              "start_date": "StartDate"}
    # AbsoluteEntry is the tie-breaker so that paging over equal values is stable.
    PRODUCTION_ORDER_SORTS = {
        "due_date": "DueDate asc,AbsoluteEntry asc",
        "doc_num_desc": "DocumentNumber desc,AbsoluteEntry desc",
    }
    PRODUCTION_KEEP_WHEN_EMPTY = frozenset({
        "AbsoluteEntry", "DocumentNumber", "LineNumber", "PlannedQuantity",
        "CompletedQuantity", "RejectedQuantity", "BaseQuantity", "IssuedQuantity",
    })

    def list_production_orders(self, statuses: list[str] | None = None,
                               item_code: str | None = None, *,
                               date_field: str = "due_date",
                               date_from: str | None = None, date_to: str | None = None,
                               order_by: str = "due_date", max_results: int = 100,
                               include_user_fields: bool = False) -> dict[str, Any]:
        """Production orders filtered by status, produced item and a date range.

        ``statuses``: any of planned / released / closed / cancelled (default:
        planned and released). ``date_field``: due_date / posting_date /
        start_date; ``date_from`` / ``date_to`` are inclusive ISO dates.
        """
        if statuses is None:
            statuses = ["planned", "released"]
        elif isinstance(statuses, str):
            statuses = [statuses]
        statuses = list(dict.fromkeys(statuses))
        bad = [s for s in statuses if s not in self.PRODUCTION_ORDER_STATUSES]
        if bad or not statuses:
            raise ServiceLayerError(f"Invalid status {bad!r}: expected any of "
                                    f"{list(self.PRODUCTION_ORDER_STATUSES)}")
        if date_field not in self.PRODUCTION_DATE_FIELDS:
            raise ServiceLayerError(f"Invalid date_field {date_field!r}: expected one of "
                                    f"{list(self.PRODUCTION_DATE_FIELDS)}")
        if order_by not in self.PRODUCTION_ORDER_SORTS:
            raise ServiceLayerError(f"Invalid order_by {order_by!r}: expected one of "
                                    f"{list(self.PRODUCTION_ORDER_SORTS)}")
        limit = max(1, min(int(max_results), self.MAX_RESULTS_LIMIT))

        status_filter = " or ".join(f"ProductionOrderStatus eq '{self.PRODUCTION_ORDER_STATUSES[s]}'"
                                    for s in statuses)
        filters = [f"({status_filter})"]
        if item_code:
            filters.append(f"ItemNo eq {odata_literal(item_code)}")
        field = self.PRODUCTION_DATE_FIELDS[date_field]
        for op, value in (("ge", date_from), ("le", date_to)):
            if value:
                filters.append(f"{field} {op} {odata_literal(_iso_date(value))}")
        params: dict[str, Any] = {
            "$filter": " and ".join(filters),
            "$orderby": self.PRODUCTION_ORDER_SORTS[order_by],
        }
        # Without $select the Service Layer returns every field, including U_*.
        if not include_user_fields:
            params["$select"] = ",".join(self.PRODUCTION_ORDER_FIELDS)
        data = self._request("GET", "/ProductionOrders", params=params)
        rows: list[dict[str, Any]] = list(data.get("value", []))
        next_link = _next_link(data)
        while next_link and len(rows) < limit:
            data = self._request("GET", self._relative_link(next_link))
            rows.extend(data.get("value", []))
            next_link = _next_link(data)

        has_more = len(rows) > limit or bool(next_link)
        orders = []
        for row in rows[:limit]:
            order = {k: row.get(k) for k in self.PRODUCTION_ORDER_FIELDS}
            if include_user_fields:
                order.update({k: v for k, v in row.items() if k.startswith("U_")})
            orders.append(order)
        return {"orders": orders, "count": len(orders), "has_more": has_more}

    def get_production_order(self, doc_num: int | None = None,
                             absolute_entry: int | None = None, *,
                             include_lines: bool = True, include_user_fields: bool = False,
                             raw: bool = False) -> dict[str, Any]:
        """Every field of one production order (OWOR header, WOR1 lines in
        ProductionOrderLines). Give exactly one of ``doc_num`` (DocumentNumber,
        resolved first) or ``absolute_entry``."""
        if (doc_num is None) == (absolute_entry is None):
            raise ServiceLayerError("Give exactly one of doc_num or absolute_entry")
        entry = (int(absolute_entry) if absolute_entry is not None
                 else self._production_entry(int(doc_num)))
        try:
            order = self._request("GET", f"/ProductionOrders({entry})")
        except NotFoundError:
            raise NotFoundError(f"Production order with AbsoluteEntry {entry} not found",
                                404) from None
        if not include_lines:
            order.pop("ProductionOrderLines", None)
        if not include_user_fields:
            order = _drop_user_fields(order)
        return order if raw else _clean(order, self.PRODUCTION_KEEP_WHEN_EMPTY)

    def _production_entry(self, doc_num: int) -> int:
        """Resolve a production order DocumentNumber to its AbsoluteEntry."""
        data = self._request("GET", "/ProductionOrders", params={
            "$filter": f"DocumentNumber eq {doc_num}",
            "$select": "AbsoluteEntry,DocumentNumber,PostingDate",
        })
        rows = data.get("value", [])
        if not rows:
            raise NotFoundError(f"Production order {doc_num} not found", 404)
        if len(rows) > 1:  # DocumentNumber repeats across numbering series
            options = ", ".join(f"AbsoluteEntry {r.get('AbsoluteEntry')} ({r.get('PostingDate')})"
                                for r in rows)
            raise ServiceLayerError(
                f"Production order number {doc_num} matches several orders: {options}. "
                "Call again with absolute_entry.")
        return int(rows[0]["AbsoluteEntry"])


class UserSessionClient(ServiceLayerClient):
    """Client bound to ONE user's Service Layer session (organization mode).

    It never keeps the password: ``open`` uses it for the login request only.
    It never logs in again: when the Service Layer rejects the session it
    raises ``SessionExpiredError``. Session lifetime is tracked by the caller
    (src/org/sessions.py). The read-only rules of the base client apply.
    """

    def __init__(self, base_url: str, company_db: str, username: str, *,
                 verify: bool | str = True, timeout: float = 30.0,
                 transport: httpx.BaseTransport | None = None) -> None:
        super().__init__(base_url, company_db, username, "", verify=verify, timeout=timeout,
                         transport=transport)
        self._active = False

    @property
    def username(self) -> str:
        return self._username

    def open(self, password: str) -> None:
        """POST /Login with the user's credentials (raises AuthenticationError)."""
        self._open_session(password)
        self._active = True

    @property
    def has_session(self) -> bool:
        return self._active

    def is_superuser(self) -> bool | None:
        """Whether the signed-in user is a SAP superuser (Users.Superuser).

        GET /Users filtered by the user code (as typed, upper and lower case:
        comparisons on HANA are case-sensitive), matched case-insensitively.
        Returns None when SAP does not let this user read its own record
        (no authorization, not found or any other Service Layer error).
        """
        name = self._username
        variants = dict.fromkeys((name, name.upper(), name.lower()))
        try:
            data = self._request("GET", "/Users", params={
                "$filter": " or ".join(f"UserCode eq {odata_literal(v)}" for v in variants),
                "$select": "UserCode,Superuser",
            })
        except ServiceLayerError:
            return None
        rows = [r for r in (data or {}).get("value", [])
                if str(r.get("UserCode") or "").casefold() == name.casefold()]
        if len(rows) != 1 or rows[0].get("Superuser") not in ("tYES", "tNO"):
            return None
        return rows[0]["Superuser"] == "tYES"

    # Keepalive read: one code of one activity type (a few bytes). Every org
    # user reads activity types (activity tools), and the answer is not used.
    KEEPALIVE_PATH = "/ActivityTypes"
    KEEPALIVE_PARAMS = {"$select": "Code", "$top": "1"}

    def ping(self) -> None:
        """Minimal read that keeps the Service Layer session alive.

        Raises SessionExpiredError when SAP answers 401 (session gone) and
        ConnectionFailedError / ServiceLayerError on network or server
        problems. A refusal (403) or "not found" still proves the session is
        alive and counts as success.
        """
        try:
            self._request("GET", self.KEEPALIVE_PATH, params=dict(self.KEEPALIVE_PARAMS))
        except (AccessDeniedError, NotFoundError):
            pass

    def login(self) -> None:
        raise SessionExpiredError("The SAP session ended: reconnect the connector", 401)

    def _session_rejected(self) -> None:
        self._active = False
        self._http.cookies.clear()
        raise SessionExpiredError("The SAP session ended: reconnect the connector", 401)

    def logout(self) -> None:
        if not self._active:
            return
        try:
            self._http.post("/Logout")
        except httpx.HTTPError:
            pass  # best effort: the session will expire on its own
        finally:
            self._active = False
            self._http.cookies.clear()
