import importlib.util
import json
import sys
from pathlib import Path

import httpx
import pytest

from src.service_layer import WriteNotAllowedError

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("register_queries",
                                               ROOT / "scripts" / "register_queries.py")
reg = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = reg  # dataclasses look the module up while it loads
_spec.loader.exec_module(reg)

SQL = "-- comment\nSELECT A\nFROM T0\nWHERE B = :P1\n"
CATALOG = """
[[query]]
code = "MCP_ONE"
name = "One"
description = "First test query."
file = "one.sql"
[query.params.P1]
type = "int"
"""


class FakeSap:
    """In-memory /SQLQueries endpoint that records every request."""

    def __init__(self, existing=None):
        self.queries = dict(existing or {})
        self.requests = []

    def handler(self, req):
        path = req.url.path.removeprefix("/b1s/v1")
        if path in ("/Login", "/Logout"):
            return httpx.Response(200, json={"SessionTimeout": 30})
        self.requests.append((req.method, path))
        if req.method == "GET" and path == "/SQLQueries":
            return httpx.Response(200, json={"value": [{"SqlCode": c} for c in self.queries]})
        if path.startswith("/SQLQueries('"):
            code = path[len("/SQLQueries('"):-2]
            if req.method == "GET":
                if code not in self.queries:
                    return httpx.Response(404, json={"error": {"code": -2028,
                                                               "message": {"value": "No match"}}})
                return httpx.Response(200, json={"SqlCode": code, **self.queries[code]})
            if req.method == "PATCH":
                self.queries[code].update(json.loads(req.content))
                return httpx.Response(204)
        if req.method == "POST" and path == "/SQLQueries":
            body = json.loads(req.content)
            self.queries[body.pop("SqlCode")] = body
            return httpx.Response(201, json={})
        return httpx.Response(400, json={"error": {"code": -1, "message": {"value": "unexpected"}}})

    def writes(self):
        return [(m, p) for m, p in self.requests if m != "GET"]

    def client(self):
        return reg.QueryAdminClient("https://sl.test/b1s/v1", "DB", "user",
                                    transport=httpx.MockTransport(self.handler))


@pytest.fixture
def catalog(tmp_path):
    (tmp_path / "one.sql").write_text(SQL, encoding="utf-8")
    path = tmp_path / "catalog.toml"
    path.write_text(CATALOG, encoding="utf-8")
    return path


def run(sap, catalog, *extra):
    return reg.main(["--user", "user", "--catalog", str(catalog), *extra],
                    client_factory=sap.client, ask=lambda prompt: "pw")


def test_dry_run_plans_create_without_writing(catalog, capsys):
    sap = FakeSap()
    assert run(sap, catalog) == 0
    out = capsys.readouterr().out
    assert "[CREATE] MCP_ONE" in out and "--apply" in out
    assert sap.writes() == []


def test_apply_creates_query_with_clean_sql(catalog):
    sap = FakeSap()
    assert run(sap, catalog, "--apply") == 0
    assert sap.writes() == [("POST", "/SQLQueries")]
    assert sap.queries["MCP_ONE"] == {"SqlName": "One", "SqlText": "SELECT A\nFROM T0\nWHERE B = :P1",
                                      "ParamList": "P1"}


TWO_QUERIES = CATALOG + """
[[query]]
code = "MCP_TWO"
name = "Two"
description = "Second test query."
file = "two.sql"
"""


@pytest.fixture
def two_queries(catalog):
    (catalog.parent / "two.sql").write_text("SELECT B FROM T1", encoding="utf-8")
    catalog.write_text(TWO_QUERIES, encoding="utf-8")
    return catalog


class RejectingSap(FakeSap):
    """Answers like SAP when it cannot parse the SQL of one query."""

    def __init__(self, rejected):
        super().__init__()
        self.rejected = rejected

    def handler(self, req):
        if req.method == "POST" and req.url.path.endswith("/SQLQueries"):
            if json.loads(req.content)["SqlCode"] == self.rejected:
                self.requests.append((req.method, "/SQLQueries"))
                return httpx.Response(400, json={"error": {"code": -1, "message": {
                    "value": "Invalid SQL syntax: Incorrect syntax near '('."}}})
        return super().handler(req)


def test_a_rejected_query_does_not_stop_the_others(two_queries, capsys):
    sap = RejectingSap("MCP_ONE")
    assert run(sap, two_queries, "--apply") == 1
    out = capsys.readouterr().out
    assert "[FAILED] MCP_ONE" in out and "Incorrect syntax" in out
    assert "[DONE] MCP_TWO (create)" in out
    assert "Applied 1 change(s); 1 failed: ['MCP_ONE']" in out
    assert set(sap.queries) == {"MCP_TWO"}


def test_only_registers_the_codes_given(two_queries, capsys):
    sap = FakeSap()
    assert run(sap, two_queries, "--apply", "--only", "MCP_TWO") == 0
    assert set(sap.queries) == {"MCP_TWO"}
    assert "MCP_ONE" not in capsys.readouterr().out


def test_only_does_not_call_other_catalog_queries_orphans(two_queries, capsys):
    sap = FakeSap({"MCP_ONE": {"SqlName": "x", "SqlText": "SELECT 1", "ParamList": None}})
    assert run(sap, two_queries, "--only", "MCP_TWO") == 0
    assert "NOT IN CATALOG" not in capsys.readouterr().out


def test_only_with_unknown_code_is_refused_before_contacting_sap(two_queries, capsys):
    sap = FakeSap()
    assert run(sap, two_queries, "--only", "MCP_NOPE") == 2
    assert sap.requests == []


def test_update_shows_sql_diff_and_only_writes_with_apply(catalog, capsys):
    sap = FakeSap({"MCP_ONE": {"SqlName": "One", "SqlText": "SELECT A\nFROM T0\nWHERE B = 1",
                               "ParamList": None}})
    assert run(sap, catalog) == 0
    out = capsys.readouterr().out
    assert "[UPDATE] MCP_ONE" in out
    assert "-WHERE B = 1" in out and "+WHERE B = :P1" in out
    assert "ParamList: None -> 'P1'" in out
    assert sap.writes() == []

    assert run(sap, catalog, "--apply") == 0
    assert sap.writes() == [("PATCH", "/SQLQueries('MCP_ONE')")]
    assert sap.queries["MCP_ONE"]["SqlText"] == "SELECT A\nFROM T0\nWHERE B = :P1"


def test_unchanged_query_left_alone(catalog, capsys):
    sap = FakeSap({"MCP_ONE": {"SqlName": "One", "SqlText": "SELECT A\r\nFROM T0\r\nWHERE B = :P1",
                               "ParamList": "P1"}})
    assert run(sap, catalog, "--apply") == 0
    assert "Nothing to do" in capsys.readouterr().out
    assert sap.writes() == []


def test_identifiers_quoted_by_sap_are_not_a_change(catalog, capsys):
    sap = FakeSap({"MCP_ONE": {"SqlName": "One", "SqlText": 'SELECT "A"\nFROM "T0"\nWHERE "B" = :P1',
                               "ParamList": "P1"}})
    assert run(sap, catalog, "--apply") == 0
    assert "Nothing to do" in capsys.readouterr().out
    assert sap.writes() == []


def test_other_queries_in_sap_are_never_read_or_touched(catalog, capsys):
    sap = FakeSap({"LEGACY_INV_STOCK": {"SqlName": "x", "SqlText": "SELECT 1", "ParamList": None},
                   "MCP_OLD": {"SqlName": "old", "SqlText": "SELECT 1", "ParamList": None}})
    assert run(sap, catalog, "--apply") == 0
    out = capsys.readouterr().out
    assert "[NOT IN CATALOG] MCP_OLD" in out and "LEGACY" not in out
    assert ("GET", "/SQLQueries('LEGACY_INV_STOCK')") not in sap.requests
    assert sap.writes() == [("POST", "/SQLQueries")]
    assert "MCP_OLD" in sap.queries  # never deleted


@pytest.mark.parametrize("code", ["LEGACY_INV_STOCK", "OTHER"])
def test_catalog_without_prefix_refused_before_contacting_sap(tmp_path, code, capsys):
    (tmp_path / "one.sql").write_text(SQL, encoding="utf-8")
    path = tmp_path / "catalog.toml"
    path.write_text(CATALOG.replace("MCP_ONE", code), encoding="utf-8")
    sap = FakeSap()
    assert run(sap, path, "--apply") == 2
    assert "must start with MCP_" in capsys.readouterr().err
    assert sap.requests == []


def test_non_select_sql_refused_before_contacting_sap(catalog, capsys):
    (catalog.parent / "one.sql").write_text("SELECT A FROM T0 WHERE B = :P1; DELETE FROM T0",
                                           encoding="utf-8")
    sap = FakeSap()
    assert run(sap, catalog, "--apply") == 2
    assert "one SQL statement" in capsys.readouterr().err
    assert sap.requests == []


def test_apply_plan_refuses_codes_without_prefix():
    sap = FakeSap()
    query = reg.ApprovedQuery("LEGACY_X", "x", "", "SELECT 1", ())
    with pytest.raises(reg.QueryCatalogError):
        reg.apply_plan(sap.client(), [reg.Action(query, "create")])
    assert sap.requests == []


@pytest.mark.parametrize("method,path", [
    ("DELETE", "/SQLQueries('MCP_ONE')"),
    ("PATCH", "/SQLQueries('LEGACY_INV_STOCK')"),
    ("POST", "/Orders"),
    ("PATCH", "/Orders(1)"),
    ("PUT", "/SQLQueries('MCP_ONE')"),
])
def test_admin_client_still_refuses_other_writes(method, path):
    sap = FakeSap()
    with pytest.raises(WriteNotAllowedError):
        sap.client()._request(method, path, json={})
    assert sap.requests == []


def test_rejected_login_stops_without_retrying(catalog, capsys):
    sap = FakeSap()
    logins = []

    def handler(req):
        path = req.url.path.removeprefix("/b1s/v1")
        if path == "/Login":
            logins.append(json.loads(req.content)["UserName"])
            return httpx.Response(401, json={"error": {"code": -304, "message": {
                "value": "Invalid login credential."}}})
        return sap.handler(req)

    def client():
        return reg.QueryAdminClient("https://sl.test/b1s/v1", "DB", "user",
                                    transport=httpx.MockTransport(handler))
    code = reg.main(["--user", "user", "--catalog", str(catalog), "--apply"],
                    client_factory=client, ask=lambda prompt: "wrong")
    assert code == 1
    assert logins == ["user"]                       # one attempt, never retried
    assert sap.requests == []
    out = capsys.readouterr().out
    assert "SAP rejected the login. The script does not retry, so the account gets no closer to a lockout." in out
    assert "Invalid login" not in out


def test_user_is_mandatory(catalog):
    with pytest.raises(SystemExit):
        reg.main(["--catalog", str(catalog)], client_factory=FakeSap().client,
                 ask=lambda prompt: "pw")