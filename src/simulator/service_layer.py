"""In-process simulator of the SAP Business One Service Layer.

It is an ``httpx`` transport: the real ``ServiceLayerClient`` talks to it
exactly as it would to SAP (login, OData query options, paging, errors), but
nothing leaves the process. Data comes from the invented JSON files in
``sample_data/``. The simulator is read-only as well: the only non-GET calls
it accepts are Login, Logout and the List action of a simulated query.
"""
from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qsl, urlencode

import httpx

from src.simulator.odata import ODataError, apply_orderby, apply_select, parse_filter
from src.simulator.queries import SIMULATED_QUERIES, parse_param_list

# Entity set -> (JSON file, key field, key is a string)
ENTITY_SETS: dict[str, tuple[str, str, bool]] = {
    "Items": ("items.json", "ItemCode", True),
    "BusinessPartners": ("business_partners.json", "CardCode", True),
    "Orders": ("orders.json", "DocEntry", False),
    "Activities": ("activities.json", "ActivityCode", False),
    "EmployeesInfo": ("employees.json", "EmployeeID", False),
    "ProductionOrders": ("production_orders.json", "AbsoluteEntry", False),
    "ActivityTypes": ("activity_types.json", "Code", False),
    "ActivitySubjects": ("activity_subjects.json", "Code", False),
    "Users": ("users.json", "InternalKey", False),
    "Warehouses": ("warehouses.json", "WarehouseCode", True),
    "ItemGroups": ("item_groups.json", "Number", False),
    "BatchNumberDetails": ("batches.json", "DocEntry", False),
}
DEFAULT_PAGE_SIZE = 20
SESSION_COOKIE = "B1SESSION"
ROUTE_COOKIE = "ROUTEID"
# Invented users for organization mode in simulated mode (see sample_data/).
USERS_FILE = "sim_users.json"
# User tables and objects: optional sample file {entity set: [rows]}, key Code.
USER_TABLES_FILE = "user_tables.json"
_ENTITY = re.compile(r"^/(?P<set>[A-Za-z][A-Za-z0-9_]*)\((?P<key>'(?:[^']|'')*'|-?\d+)\)$")
_COLLECTION = re.compile(r"^/(?P<set>[A-Za-z][A-Za-z0-9_]*)$")
_QUERY_LIST = re.compile(r"^/SQLQueries\('(?P<code>[A-Za-z0-9_]+)'\)/List$")


def _error(status: int, message: str, code: int = -1) -> httpx.Response:
    return httpx.Response(status, json={"error": {"code": code, "message": {
        "lang": "en-us", "value": message}}})


class SimulatedServiceLayer(httpx.BaseTransport):
    """``httpx`` transport that answers like the Service Layer (read-only)."""

    def __init__(self, data_dir: str | Path, users: dict[str, str] | None = None,
                 session_timeout_minutes: int = 30) -> None:
        """``users`` maps user name -> password. None accepts any credentials
        (single technical user of stdio mode)."""
        self.data_dir = Path(data_dir)
        if not self.data_dir.is_dir():
            raise FileNotFoundError(f"Sample data folder not found: {self.data_dir}")
        self._data: dict[str, list[dict[str, Any]]] = {}
        self._users = users
        self.session_timeout_minutes = session_timeout_minutes
        self._sessions: dict[str, str] = {}      # session id -> user name
        # Like SAP: a session ends after SessionTimeout without requests.
        self.clock: Callable[[], float] = time.time
        self._last_seen: dict[str, float] = {}
        self._counter = 0
        # (user, method, path) of every authorized request, for the tests.
        self.served: list[tuple[str, str, str]] = []
        self.logouts: list[str] = []             # user of every Logout
        # user name -> entity sets that user may not read (answered with 403).
        self.denied: dict[str, set[str]] = {}
        # user name -> fields SAP leaves out of every answer for that user
        # (e.g. costs hidden), and fields whose request SAP refuses with 403
        # (asked in $select, or read without $select).
        self.hidden_fields: dict[str, set[str]] = {}
        self.denied_fields: dict[str, set[str]] = {}
        self._tables: dict[str, list[dict[str, Any]]] = {}
        self._user = ""
        # Users whose (correct) password has expired: Login answers like SAP.
        self.expired_passwords: set[str] = set()
        self.login_attempts: list[str] = []      # user of every POST /Login

    @classmethod
    def with_users_file(cls, data_dir: str | Path) -> "SimulatedServiceLayer":
        """Simulator that checks credentials against ``sim_users.json``."""
        path = Path(data_dir) / USERS_FILE
        with open(path, encoding="utf-8") as fh:
            users = {u["UserName"]: u["Password"] for u in json.load(fh)}
        return cls(data_dir, users)

    def end_sessions_of(self, user: str) -> None:
        """Drop every session of ``user`` (as if an administrator closed them)."""
        for sid in [s for s, u in self._sessions.items() if u == user]:
            del self._sessions[sid]
            self._last_seen.pop(sid, None)

    def active_users(self) -> list[str]:
        return sorted(self._sessions.values())

    # -- data ---------------------------------------------------------------- #
    def rows(self, entity_set: str) -> list[dict[str, Any]]:
        if entity_set not in self._data:
            if entity_set not in ENTITY_SETS:
                self._data[entity_set] = self.user_tables()[entity_set]
                return self._data[entity_set]
            file_name = ENTITY_SETS[entity_set][0]
            with open(self.data_dir / file_name, encoding="utf-8") as fh:
                self._data[entity_set] = json.load(fh)
        return self._data[entity_set]

    def user_tables(self) -> dict[str, list[dict[str, Any]]]:
        """The sample user tables / objects ({} when there is no file)."""
        if USER_TABLES_FILE not in self._tables:
            path = self.data_dir / USER_TABLES_FILE
            self._tables[USER_TABLES_FILE] = {}  # type: ignore[assignment]
            if path.is_file():
                with open(path, encoding="utf-8") as fh:
                    self._tables[USER_TABLES_FILE] = json.load(fh)
        return self._tables[USER_TABLES_FILE]  # type: ignore[return-value]

    def _known(self, entity_set: str) -> bool:
        return entity_set in ENTITY_SETS or entity_set in self.user_tables()

    def _key_of(self, entity_set: str) -> tuple[str, bool]:
        if entity_set in ENTITY_SETS:
            return ENTITY_SETS[entity_set][1], ENTITY_SETS[entity_set][2]
        return "Code", True

    def table(self, file_name: str) -> list[dict[str, Any]]:
        """A sample data file that is not an entity set (e.g. the batch
        quantities the simulated stored queries read)."""
        if file_name not in self._tables:
            with open(self.data_dir / file_name, encoding="utf-8") as fh:
                self._tables[file_name] = json.load(fh)
        return self._tables[file_name]

    def _shape(self, row: dict[str, Any], select: str | None) -> dict[str, Any]:
        """``row`` as this user receives it: $select applied, hidden fields
        removed (nested collections too)."""
        hidden = self.hidden_fields.get(self._user, set())

        def strip(value: Any) -> Any:
            if isinstance(value, dict):
                return {k: strip(v) for k, v in value.items() if k not in hidden}
            if isinstance(value, list):
                return [strip(v) for v in value]
            return value
        return strip(apply_select(row, select))

    def _refused(self, row_fields: set[str], select: str | None) -> bool:
        denied = self.denied_fields.get(self._user, set())
        if not denied:
            return False
        asked = {f.strip() for f in select.split(",")} if select else row_fields
        return bool(denied & asked)

    # -- transport ----------------------------------------------------------- #
    def handle_request(self, request: httpx.Request) -> httpx.Response:
        path = re.sub(r"^/b1s/v\d+", "", request.url.path) or "/"   # base URL prefix
        method = request.method.upper()
        try:
            if path == "/Login" and method == "POST":
                return self._login(request)
            if path == "/Logout" and method == "POST":
                return self._logout(request)
            if not self._authorized(request):
                return _error(401, "Invalid session or session already timeout.", 301)
            user = self._sessions[self._session_of(request) or ""]
            self._user = user
            self.served.append((user, method, path))
            entity_set = re.match(r"^/([A-Za-z][A-Za-z0-9_]*)", path)
            if entity_set and entity_set.group(1) in self.denied.get(user, set()):
                return _error(403, "No authorization to access this object", -5006)
            query = _QUERY_LIST.match(path)
            if query and method == "POST":
                return self._run_query(query.group("code"), request)
            if method != "GET":
                return _error(405, f"{method} is not supported by the read-only simulator")
            params = dict(parse_qsl(request.url.query.decode(), keep_blank_values=True))
            entity = _ENTITY.match(path)
            if entity:
                return self._get_entity(entity.group("set"), entity.group("key"), params)
            collection = _COLLECTION.match(path)
            if collection:
                return self._get_collection(collection.group("set"), params, request)
            return _error(404, f"Resource not found for the segment '{path.strip('/')}'")
        except ODataError as exc:
            return _error(400, str(exc))

    # -- session ------------------------------------------------------------- #
    def _login(self, request: httpx.Request) -> httpx.Response:
        try:
            body = json.loads(request.content or b"{}") or {}
        except ValueError:
            body = {}
        user = str(body.get("UserName") or "")
        self.login_attempts.append(user)
        if self._users is not None and (user not in self._users
                                        or self._users[user] != body.get("Password")):
            # Like the real Service Layer, the message never echoes the credentials.
            return _error(401, "Invalid login credential.", -304)
        if user in self.expired_passwords:
            return _error(401, "Password has expired; change the password to log on.", -310)
        self._counter += 1
        session = f"simulated-session-{self._counter}"
        self._sessions[session] = user
        self._last_seen[session] = self.clock()
        return httpx.Response(
            200,
            json={"SessionId": session, "Version": "simulated",
                  "SessionTimeout": self.session_timeout_minutes},
            headers=[("Set-Cookie", f"{SESSION_COOKIE}={session}; Path=/"),
                     ("Set-Cookie", f"{ROUTE_COOKIE}=.node{self._counter % 2 + 1}; Path=/")])

    def _session_of(self, request: httpx.Request) -> str | None:
        for part in request.headers.get("cookie", "").split(";"):
            name, _, value = part.strip().partition("=")
            if name == SESSION_COOKIE:
                return value
        return None

    def _authorized(self, request: httpx.Request) -> bool:
        sid = self._session_of(request)
        if sid not in self._sessions:
            return False
        now = self.clock()
        if now - self._last_seen.get(sid, now) > self.session_timeout_minutes * 60:
            del self._sessions[sid]                 # timed out, as in SAP
            self._last_seen.pop(sid, None)
            return False
        self._last_seen[sid] = now
        return True

    def _logout(self, request: httpx.Request) -> httpx.Response:
        sid = self._session_of(request) or ""
        self._last_seen.pop(sid, None)
        user = self._sessions.pop(sid, None)
        if user is not None:
            self.logouts.append(user)
        return httpx.Response(204)

    # -- reads --------------------------------------------------------------- #
    def _find(self, entity_set: str, raw_key: str) -> dict[str, Any] | None:
        key_field, is_text = self._key_of(entity_set)
        if is_text:
            if not raw_key.startswith("'"):
                return None
            key: Any = raw_key[1:-1].replace("''", "'")
        else:
            if raw_key.startswith("'"):
                return None
            key = int(raw_key)
        return next((r for r in self.rows(entity_set) if r.get(key_field) == key), None)

    def _get_entity(self, entity_set: str, raw_key: str,
                    params: dict[str, str]) -> httpx.Response:
        if not self._known(entity_set):
            return _error(404, f"Resource not found for the segment '{entity_set}'")
        row = self._find(entity_set, raw_key)
        if row is None:
            return _error(404, "No matching records found (ODBC -2028)", -2028)
        if self._refused(set(row), params.get("$select")):
            return _error(403, "No authorization to access this object", -5006)
        return httpx.Response(200, json=self._shape(row, params.get("$select")))

    def _get_collection(self, entity_set: str, params: dict[str, str],
                        request: httpx.Request) -> httpx.Response:
        if not self._known(entity_set):
            return _error(404, f"Resource not found for the segment '{entity_set}'")
        predicate = parse_filter(params.get("$filter"))
        rows = [r for r in self.rows(entity_set) if predicate(r)]
        rows = apply_orderby(rows, params.get("$orderby"))
        skip = int(params.get("$skip") or 0)
        top = int(params["$top"]) if params.get("$top") else None
        window = rows[skip:skip + top] if top is not None else rows[skip:]
        size = _page_size(request)
        page = window[:size]
        if self._refused(set().union(*(set(r) for r in rows)) if rows else set(),
                         params.get("$select")):
            return _error(403, "No authorization to access this object", -5006)
        body: dict[str, Any] = {"value": [self._shape(r, params.get("$select")) for r in page]}
        if len(window) > size:
            following = dict(params, **{"$skip": str(skip + size)})
            if top is not None:
                following["$top"] = str(top - size)
            body["odata.nextLink"] = f"{entity_set}?{urlencode(following)}"
        return httpx.Response(200, json=body)

    # -- simulated stored queries -------------------------------------------- #
    def _run_query(self, code: str, request: httpx.Request) -> httpx.Response:
        handler: Callable[..., list[dict[str, Any]]] | None = SIMULATED_QUERIES.get(code)
        if handler is None:
            return _error(404, "No matching records found (ODBC -2028)", -2028)
        body = json.loads(request.content or b"{}") or {}
        try:
            values = parse_param_list(body.get("ParamList") or "")
            rows = handler(self, **values)
        except (TypeError, ValueError) as exc:
            return _error(400, f"Invalid ParamList for {code}: {exc}")
        return httpx.Response(200, json={"SqlText": "(simulated)", "value": rows})


def _page_size(request: httpx.Request) -> int:
    match = re.search(r"odata\.maxpagesize=(\d+)", request.headers.get("prefer", ""))
    return max(1, int(match.group(1))) if match else DEFAULT_PAGE_SIZE
