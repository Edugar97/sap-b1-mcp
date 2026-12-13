import pytest
from mcp.server.mcpserver.exceptions import ToolError

import src.server as srv
from src.activity_fields import ActivityFields
from src.service_layer import NotFoundError


class FakeClient:
    def get_item(self, code):
        raise NotFoundError(f"Item {code!r} not found", 404)

    def search_items(self, text, top):
        return [{"ItemCode": "A1", "ItemName": f"{text} thing", "QuantityOnStock": 3}]

    def list_recent_activities(self, top, card_code, handled_by_user, date_from, date_to,
                               include_user_fields, date_property="StartDate"):
        self.activity_args = (top, card_code, handled_by_user, date_from, date_to,
                              include_user_fields, date_property)
        return [{"ActivityCode": 10, "U_Extra": "x"}]

    def get_collection(self, entity_set, fields, **kwargs):
        return [], False          # no lookup table: names fall back to codes

    def get_activity(self, code, include_user_fields):
        raise NotFoundError(f"Activity {code} not found", 404)

    def get_employee(self, emp_id):
        raise NotFoundError(f"Employee {emp_id} not found", 404)

    def get_open_orders(self, card_code=None, **kwargs):
        self.order_args = (card_code, kwargs)
        return {"orders": [], "count": 0, "has_more": False}

    def get_sales_order(self, doc_num=None, doc_entry=None, **kwargs):
        self.sales_order_args = (doc_num, doc_entry, kwargs)
        return {"DocEntry": 7}

    def run_sql_query(self, code, param_list, max_results):
        self.sql_query_args = (code, param_list, max_results)
        return {"code": code, "rows": [], "count": 0, "has_more": False}

    def list_recent_employees(self, top, active_only):
        self.employee_args = (top, active_only)
        return [{"EmployeeID": 818}]


@pytest.fixture(autouse=True)
def fake_client(monkeypatch):
    client = FakeClient()
    monkeypatch.setattr(srv, "get_client", lambda: client)
    return client


def test_sap_errors_become_tool_errors():
    with pytest.raises(ToolError, match="not found"):
        srv.get_item("NOPE")


def test_search_passes_through():
    assert srv.search_items("Widget")[0]["ItemCode"] == "A1"


@pytest.mark.anyio
async def test_all_tools_registered_as_read_only():
    tools = {t.name: t for t in await srv.server.list_tools()}
    assert set(tools) == {"search_items", "get_item", "get_item_inventory", "list_inventory",
                          "list_item_batches", "find_batch", "list_expiring_batches", "list_batch_cost_movements",
                          "get_business_partner", "list_open_sales_orders",
                          "list_recent_activities", "get_activity", "get_employee",
                          "list_recent_employees", "get_sales_order",
                          "list_approved_queries", "run_approved_query",
                          "check_plant_availability", "preview_sales_quotation",
                          "check_availability_for_customer", "reserve_demo_availability",
                          "identify_customer",
                          "reset_demo_reservations",
                          "list_production_orders", "get_production_order",
                          "operator_hours_report", "operator_bonus_report",
                          "operator_quality_report", "responsible_team_report"}
    local_writers = {"reserve_demo_availability", "reset_demo_reservations"}
    assert all(t.annotations.read_only_hint for n, t in tools.items() if n not in local_writers)
    assert not any(tools[n].annotations.read_only_hint for n in local_writers)
    assert "highest ActivityCode" in tools["list_recent_activities"].description


def test_recent_activities_passes_arguments(fake_client, monkeypatch):
    monkeypatch.setattr(srv, "_activity_fields", lambda: ActivityFields())
    [row] = srv.list_recent_activities(top=1, card_code="C1", include_user_fields=True)
    assert row["ActivityCode"] == 10
    assert row["user_fields"] == {"Unclassified": {"U_Extra": "x"}}
    # User fields are always read (for labels and follow-up losses); the date
    # filter is on the start date.
    assert fake_client.activity_args == (1, "C1", None, None, None, True, "StartDate")
    [plain] = srv.list_recent_activities(top=1)
    assert not any(k.startswith("U_") for k in plain) and "codes" not in plain


def test_missing_activity_becomes_tool_error():
    with pytest.raises(ToolError, match="Activity 5 not found"):
        srv.get_activity(5)


def test_missing_employee_becomes_tool_error():
    with pytest.raises(ToolError, match="Employee 9 not found"):
        srv.get_employee(9)


def test_recent_employees_passes_arguments(fake_client):
    assert srv.list_recent_employees(top=5, active_only=True) == [{"EmployeeID": 818}]
    assert fake_client.employee_args == (5, True)


def test_open_orders_passes_arguments(fake_client):
    srv.list_open_sales_orders(card_code="C1", order_by="due_date", due_from="2024-03-01",
                               due_to="2024-03-31", overdue_only=True, max_results=7,
                               extra_fields=["Comments"], include_lines=True)
    assert fake_client.order_args == ("C1", {
        "order_by": "due_date", "due_from": "2024-03-01", "due_to": "2024-03-31",
        "overdue_only": True, "max_results": 7, "extra_fields": ["Comments"],
        "include_lines": True})


def test_sales_order_passes_arguments(fake_client):
    assert srv.get_sales_order(doc_num=1001, raw=True) == {"DocEntry": 7}
    assert fake_client.sales_order_args == (1001, None, {
        "include_lines": True, "include_user_fields": True, "raw": True})


@pytest.mark.anyio
async def test_open_orders_tool_schema_and_description():
    tool = {t.name: t for t in await srv.server.list_tools()}["list_open_sales_orders"]
    props = tool.input_schema["properties"]
    assert props["order_by"]["enum"] == ["doc_date", "due_date", "due_date_desc"]
    assert {"due_from", "due_to", "overdue_only", "max_results",
            "extra_fields", "include_lines"} <= set(props)
    assert "top" not in props
    text = " ".join(tool.description.split())
    assert "upcoming deliveries" in text and "overdue_only=True" in text
    assert "use get_sales_order" in text


@pytest.mark.anyio
async def test_sales_order_tool_schema_and_description():
    tool = {t.name: t for t in await srv.server.list_tools()}["get_sales_order"]
    props = tool.input_schema["properties"]
    assert {"doc_num", "doc_entry", "include_lines", "include_user_fields", "raw"} == set(props)
    assert props["include_lines"]["default"] is True and props["raw"]["default"] is False
    text = " ".join(tool.description.split())
    assert "list_open_sales_orders" in text and "ShipDate" in text


SAMPLE = "MCP_SO_OPEN_BY_DUE_MONTH"


def test_list_approved_queries_reads_local_catalog():
    queries = {q["code"]: q for q in srv.list_approved_queries()}
    assert SAMPLE in queries
    assert queries[SAMPLE]["params"]["FromDate"]["type"] == "date"
    assert all(code.startswith("MCP_") for code in queries)


def test_run_approved_query_validates_and_builds_param_list(fake_client):
    result = srv.run_approved_query(SAMPLE, {"FromDate": "20240101", "ToDate": "20241231"},
                                    max_results=5)
    assert result["code"] == SAMPLE
    # A month rollup query reads every day first, then adds them up per month.
    assert fake_client.sql_query_args == (
        SAMPLE, "FromDate='20240101'&ToDate='20241231'", 1000)


def test_month_rollup_adds_days_per_month():
    from src.queries import MonthRollup
    rollup = MonthRollup("DueDate", "DueYear", "DueMonth", ("OpenOrders", "OpenTotal"))
    rows = [{"DueDate": "2026-01-05T00:00:00Z", "OpenOrders": 2, "OpenTotal": 10.5},
            {"DueDate": "2026-01-20", "OpenOrders": 1, "OpenTotal": 4.25},
            {"DueDate": "20260203", "OpenOrders": 3, "OpenTotal": 1.0}]
    assert rollup.apply(rows) == [
        {"DueYear": 2026, "DueMonth": 1, "OpenOrders": 3, "OpenTotal": 14.75},
        {"DueYear": 2026, "DueMonth": 2, "OpenOrders": 3, "OpenTotal": 1.0}]


@pytest.mark.parametrize("code", ["LEGACY_INV_STOCK", "MCP_NOT_IN_CATALOG", "mcp_so_open_by_due_month",
                                  f"{SAMPLE}')/List?x=('"])
def test_run_approved_query_refuses_codes_outside_catalog(fake_client, code):
    with pytest.raises(ToolError, match="Unknown query code"):
        srv.run_approved_query(code, {"FromDate": "20240101", "ToDate": "20241231"})
    assert not hasattr(fake_client, "sql_query_args")


@pytest.mark.parametrize("params,message", [
    ({"FromDate": "20240101' OR '1'='1", "ToDate": "20241231"}, "FromDate"),
    ({"FromDate": "20240101&ToDate='29991231'", "ToDate": "20241231"}, "FromDate"),
    ({"FromDate": "20240101", "ToDate": "20241231", "Extra": "x"}, "Unknown parameter"),
    ({"FromDate": "20240101"}, "Missing parameter"),
    ({"FromDate": "2024-01-01", "ToDate": "20241231"}, "YYYYMMDD"),
])
def test_run_approved_query_rejects_bad_params_before_calling_sap(fake_client, params, message):
    with pytest.raises(ToolError, match=message):
        srv.run_approved_query(SAMPLE, params)
    assert not hasattr(fake_client, "sql_query_args")


def test_broken_catalog_gives_tool_error(monkeypatch, tmp_path):
    monkeypatch.setattr(srv, "CATALOG_PATH", tmp_path / "missing.toml")
    with pytest.raises(ToolError, match="Query catalog problem"):
        srv.list_approved_queries()


def test_server_never_imports_the_registration_script():
    source = (srv.ROOT / "src" / "server.py").read_text(encoding="utf-8")
    assert "register_queries" not in source.replace("scripts/register_queries.py", "")


def test_missing_config_gives_clear_error(monkeypatch, tmp_path):
    monkeypatch.setattr(srv, "get_client", srv.__dict__["_real_get_client"])
    monkeypatch.setattr(srv, "CONFIG_PATH", tmp_path / "missing.toml")
    monkeypatch.setattr(srv, "_client", None)
    with pytest.raises(ToolError, match="Config file not found"):
        srv.get_item("A1")
