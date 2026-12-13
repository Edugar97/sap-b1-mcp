import json
from datetime import date

import httpx
import pytest

import src.service_layer as sl_module
from src.service_layer import (AuthenticationError, NotFoundError, ServiceLayerClient,
                               ServiceLayerError, WriteNotAllowedError, odata_literal)


def make_client(handler):
    return ServiceLayerClient("https://sl.test/b1s/v1", "DEMO_DB", "user", "pw",
                              transport=httpx.MockTransport(handler))


def login_ok():
    return httpx.Response(200, json={"SessionId": "x", "SessionTimeout": 30},
                          headers={"Set-Cookie": "B1SESSION=abc; Path=/"})


def test_odata_literal_escapes_quotes():
    assert odata_literal("O'Brien") == "'O''Brien'"


def test_login_failure_raises_authentication_error():
    def handler(req):
        return httpx.Response(401, json={"error": {"code": -304, "message": {"value": "Invalid password"}}})
    with pytest.raises(AuthenticationError) as exc:
        make_client(handler).login()
    assert "pw" not in str(exc.value)


def test_lazy_login_and_stock_per_warehouse():
    calls = []

    def handler(req):
        calls.append(req.url.path)
        if req.url.path.endswith("/Login"):
            return login_ok()
        return httpx.Response(200, json={"ItemCode": "A1", "ItemName": "Widget",
            "ItemWarehouseInfoCollection": [
                {"WarehouseCode": "01", "InStock": 10, "Committed": 3, "Ordered": 5}]})

    stock = make_client(handler).get_item_stock("A1")
    assert calls[0].endswith("/Login")
    assert stock["warehouses"][0]["available"] == 12


def test_relogin_once_when_session_expires():
    state = {"logins": 0, "first": True}

    def handler(req):
        if req.url.path.endswith("/Login"):
            state["logins"] += 1
            return login_ok()
        if state["first"]:
            state["first"] = False
            return httpx.Response(401, json={"error": {"code": -1, "message": {"value": "Invalid session"}}})
        return httpx.Response(200, json={"value": []})

    assert make_client(handler).get_open_orders()["orders"] == []
    assert state["logins"] == 2


def test_missing_item_raises_not_found():
    def handler(req):
        if req.url.path.endswith("/Login"):
            return login_ok()
        return httpx.Response(404, json={"error": {"code": -2028, "message": {"value": "Unknown object"}}})
    with pytest.raises(NotFoundError):
        make_client(handler).get_item("NOPE")


def test_filter_encoded_and_injection_safe():
    seen = {}

    def handler(req):
        if req.url.path.endswith("/Login"):
            return login_ok()
        seen["url"] = str(req.url)
        return httpx.Response(200, json={"value": []})

    make_client(handler).get_open_orders(card_code="C' or 1 eq 1")
    assert "%20" in seen["url"] and "+" not in seen["url"].split("?")[1]
    assert "C'' or 1 eq 1" in seen["url"].replace("%20", " ")


def test_server_error_message_surfaced():
    def handler(req):
        if req.url.path.endswith("/Login"):
            return login_ok()
        return httpx.Response(400, json={"error": {"code": -5002, "message": {"value": "Bad filter"}}})
    with pytest.raises(ServiceLayerError, match="Bad filter"):
        make_client(handler).get_open_orders()


def test_search_items_builds_substringof_filter():
    seen = {}

    def handler(req):
        if req.url.path.endswith("/Login"):
            return login_ok()
        seen["url"] = str(req.url)
        return httpx.Response(200, json={"value": [{"ItemCode": "A1"}]})

    assert make_client(handler).search_items("Café") == [{"ItemCode": "A1"}]
    assert "substringof" in seen["url"]


def activity_row(code, **extra):
    row = {"ActivityCode": code, "ActivityDate": "2024-01-15T00:00:00Z",
           "ActivityTime": "10:30:00", "Activity": "cn_Task", "CardCode": "C001",
           "HandledBy": 7, "Notes": "Follow up", "Status": -2, "Closed": "tNO",
           "Phone": "not a key field"}
    row.update(extra)
    return row


def capture_handler(seen, payload):
    def handler(req):
        if req.url.path.endswith("/Login"):
            return login_ok()
        assert req.method == "GET"
        seen["method"] = req.method
        seen["path"] = req.url.path
        seen["query"] = str(req.url).split("?", 1)[1].replace("%20", " ") if "?" in str(req.url) else ""
        return httpx.Response(200, json=payload)
    return handler


def test_recent_activities_order_select_and_shape():
    seen = {}
    client = make_client(capture_handler(seen, {"value": [activity_row(42, U_Sample=1)]}))
    rows = client.list_recent_activities(top=1)
    assert seen["path"].endswith("/Activities")
    assert "$orderby=ActivityCode desc" in seen["query"]
    assert "$top=1" in seen["query"]
    assert "$select=ActivityCode," in seen["query"]
    assert "$filter" not in seen["query"]
    assert rows[0]["ActivityCode"] == 42
    assert "Phone" not in rows[0] and "U_Sample" not in rows[0]
    assert set(rows[0]) == set(ServiceLayerClient.ACTIVITY_FIELDS)


def test_recent_activities_filters_are_combined_and_escaped():
    seen = {}
    client = make_client(capture_handler(seen, {"value": []}))
    client.list_recent_activities(card_code="C' or 1 eq 1", handled_by_user=7,
                                  date_from="2024-01-01", date_to="2024-01-31")
    q = seen["query"]
    assert "CardCode eq 'C'' or 1 eq 1'" in q
    assert "HandledBy eq 7" in q
    # Dates filter on the start date (OCLG.Recontact), not on the entry date.
    assert "StartDate ge '2024-01-01'" in q
    assert "StartDate le '2024-01-31'" in q
    assert "ActivityDate ge" not in q
    assert q.count(" and ") == 3
    client.list_recent_activities(date_from="2024-01-01", date_property="ActivityDate")
    assert "ActivityDate ge '2024-01-01'" in seen["query"]
    with pytest.raises(ServiceLayerError):
        client.list_recent_activities(date_from="2024-01-01", date_property="X ge 1 or Y")


def test_recent_activities_top_clamped():
    seen = {}
    make_client(capture_handler(seen, {"value": []})).list_recent_activities(top=500)
    assert "$top=100" in seen["query"]


def test_recent_activities_rejects_bad_date_before_calling_sap():
    calls = []

    def handler(req):
        calls.append(req.url.path)
        return login_ok()
    with pytest.raises(ServiceLayerError, match="Invalid date"):
        make_client(handler).list_recent_activities(date_from="2024-01-01' or 1 eq 1")
    assert not any(p.endswith("/Activities") for p in calls)


def test_user_fields_are_included_dynamically_without_select():
    seen = {}
    client = make_client(capture_handler(seen, {"value": [
        activity_row(5, U_Sample="x", U_Other=None)]}))
    row = client.list_recent_activities(include_user_fields=True)[0]
    assert "$select" not in seen["query"]
    assert row["U_Sample"] == "x" and "U_Other" in row
    assert "Phone" not in row


def test_get_activity_by_code():
    seen = {}
    client = make_client(capture_handler(seen, activity_row(42, U_Sample=1)))
    row = client.get_activity(42)
    assert seen["path"].endswith("/Activities(42)")
    assert row["ActivityCode"] == 42 and "U_Sample" not in row
    assert client.get_activity(42, include_user_fields=True)["U_Sample"] == 1


def test_get_activity_missing_raises_not_found():
    def handler(req):
        if req.url.path.endswith("/Login"):
            return login_ok()
        return httpx.Response(404, json={"error": {"code": -2028, "message": {"value": "No matching records"}}})
    with pytest.raises(NotFoundError, match="Activity 999 not found") as info:
        make_client(handler).get_activity(999)
    assert "no activity has that code" in str(info.value)
    assert "list_recent_activities" in str(info.value)


def test_get_employee_selects_safe_fields_and_builds_full_name():
    seen = {}
    client = make_client(capture_handler(seen, {
        "EmployeeID": 759, "FirstName": "Ana", "MiddleName": None, "LastName": "López",
        "ApplicationUserID": 12, "Active": "tYES", "Salary": 999}))
    emp = client.get_employee(759)
    assert seen["path"].endswith("/EmployeesInfo(759)")
    assert "$select=EmployeeID," in seen["query"] and "Salary" not in seen["query"]
    assert emp["FullName"] == "Ana López"
    assert "Salary" not in emp


# --------------------------------------------------------------------------- #
# Open sales orders
# --------------------------------------------------------------------------- #
def order_row(entry, due="2024-03-10T00:00:00Z"):
    return {"odata.etag": 'W/"x"', "DocEntry": entry, "DocNum": entry + 1000,
            "CardCode": "C001", "CardName": "Customer One", "DocDate": "2024-01-01T00:00:00Z",
            "DocDueDate": due, "DocTotal": 10.5, "DocCurrency": "USD"}


def paged_handler(requests, pages):
    """Serve ``pages`` in order and record every non-login request."""
    remaining = list(pages)

    def handler(req):
        if req.url.path.endswith("/Login"):
            return login_ok()
        requests.append(req)
        return httpx.Response(200, json=remaining.pop(0))
    return handler


def decoded_query(req):
    url = str(req.url)
    return url.split("?", 1)[1].replace("%20", " ") if "?" in url else ""


def test_open_orders_default_sort_and_shape():
    reqs = []
    result = make_client(paged_handler(reqs, [{"value": [order_row(1)]}])).get_open_orders()
    q = decoded_query(reqs[0])
    assert reqs[0].method == "GET" and reqs[0].url.path.endswith("/Orders")
    assert "$orderby=DocDate desc,DocEntry desc" in q
    assert "$filter=DocumentStatus eq 'bost_Open'&" in q
    assert "$top" not in q
    assert result == {"orders": [{k: order_row(1)[k] for k in ServiceLayerClient.ORDER_FIELDS}],
                      "count": 1, "has_more": False}
    assert "odata.etag" not in result["orders"][0]


def test_open_orders_sorted_by_due_date():
    reqs = []
    make_client(paged_handler(reqs, [{"value": []}])).get_open_orders(order_by="due_date")
    assert "$orderby=DocDueDate asc,DocEntry asc" in decoded_query(reqs[0])


def test_open_orders_rejects_unknown_sort_before_calling_sap():
    reqs = []
    with pytest.raises(ServiceLayerError, match="Invalid order_by"):
        make_client(paged_handler(reqs, [])).get_open_orders(order_by="total")
    assert reqs == []


def test_open_orders_due_date_range_filter():
    reqs = []
    make_client(paged_handler(reqs, [{"value": []}])).get_open_orders(
        card_code="C001", due_from="2024-03-01", due_to="2024-03-31")
    q = decoded_query(reqs[0])
    assert "CardCode eq 'C001'" in q
    assert "DocDueDate ge '2024-03-01'" in q
    assert "DocDueDate le '2024-03-31'" in q
    assert q.split("&$select")[0].count(" and ") == 3


def test_open_orders_rejects_bad_due_date_before_calling_sap():
    reqs = []
    with pytest.raises(ServiceLayerError, match="Invalid date"):
        make_client(paged_handler(reqs, [])).get_open_orders(due_to="2024-03-31' or 1 eq 1")
    assert reqs == []


def test_open_orders_overdue_only_uses_today(monkeypatch):
    monkeypatch.setattr(sl_module, "_today", lambda: date(2024, 3, 15))
    reqs = []
    make_client(paged_handler(reqs, [{"value": []}])).get_open_orders(overdue_only=True)
    q = decoded_query(reqs[0])
    assert "DocDueDate lt '2024-03-15'" in q

    reqs.clear()
    make_client(paged_handler(reqs, [{"value": []}])).get_open_orders()
    assert "DocDueDate" not in decoded_query(reqs[0]).split("&$select")[0]


def test_open_orders_follow_next_link_until_exhausted():
    reqs = []
    pages = [
        {"value": [order_row(1), order_row(2)], "odata.nextLink": "Orders?$skip=2"},
        {"value": [order_row(3)]},
    ]
    result = make_client(paged_handler(reqs, pages)).get_open_orders(max_results=10)
    assert [o["DocEntry"] for o in result["orders"]] == [1, 2, 3]
    assert result["has_more"] is False and result["count"] == 3
    assert reqs[1].url.path == "/b1s/v1/Orders" and "$skip=2" in str(reqs[1].url)
    assert all(r.method == "GET" for r in reqs)


def test_open_orders_next_link_with_base_path_and_v4_spelling():
    reqs = []
    pages = [
        {"value": [order_row(1)], "@odata.nextLink": "/b1s/v1/Orders?$skip=1"},
        {"value": [order_row(2)]},
    ]
    result = make_client(paged_handler(reqs, pages)).get_open_orders()
    assert result["count"] == 2
    assert reqs[1].url.path == "/b1s/v1/Orders"


def test_open_orders_stop_at_max_results_and_report_more():
    reqs = []
    pages = [{"value": [order_row(1), order_row(2)], "odata.nextLink": "Orders?$skip=2"}]
    result = make_client(paged_handler(reqs, pages)).get_open_orders(max_results=2)
    assert len(reqs) == 1  # no extra page was fetched
    assert result["count"] == 2 and result["has_more"] is True


def test_open_orders_trim_last_page_to_max_results():
    reqs = []
    pages = [
        {"value": [order_row(1), order_row(2)], "odata.nextLink": "Orders?$skip=2"},
        {"value": [order_row(3), order_row(4)]},
    ]
    result = make_client(paged_handler(reqs, pages)).get_open_orders(max_results=3)
    assert [o["DocEntry"] for o in result["orders"]] == [1, 2, 3]
    assert result["has_more"] is True


def test_open_orders_max_results_clamped():
    reqs = []
    pages = [{"value": [order_row(1)], "odata.nextLink": "Orders?$skip=1"}]
    result = make_client(paged_handler(reqs, pages)).get_open_orders(max_results=0)
    assert result["count"] == 1 and result["has_more"] is True


def test_open_orders_refuse_absolute_next_link():
    reqs = []
    pages = [{"value": [order_row(1)], "odata.nextLink": "https://elsewhere.test/Orders?$skip=1"}]
    with pytest.raises(ServiceLayerError, match="absolute nextLink"):
        make_client(paged_handler(reqs, pages)).get_open_orders()
    assert len(reqs) == 1


def test_open_orders_sorted_by_due_date_desc():
    reqs = []
    make_client(paged_handler(reqs, [{"value": []}])).get_open_orders(order_by="due_date_desc")
    assert "$orderby=DocDueDate desc,DocEntry desc" in decoded_query(reqs[0])


def test_open_orders_extra_fields_are_selected_and_returned():
    reqs = []
    row = dict(order_row(1), Comments="note", SalesPersonCode=3)
    result = make_client(paged_handler(reqs, [{"value": [row]}])).get_open_orders(
        extra_fields=["Comments", "SalesPersonCode", "DocTotal"])
    select = decoded_query(reqs[0]).split("$select=")[1].split("&")[0].split(",")
    assert select[-2:] == ["Comments", "SalesPersonCode"]
    assert select.count("DocTotal") == 1  # no duplicates
    assert result["orders"][0]["Comments"] == "note"
    assert result["orders"][0]["SalesPersonCode"] == 3


@pytest.mark.parametrize("bad", [
    ["DocTotal,CardCode"], ["U_X) or (1 eq 1"], ["Doc Total"], ["DocTotal&$top=1"],
    ["Café"], [""], [None],
])
def test_open_orders_reject_invalid_extra_fields_before_calling_sap(bad):
    reqs = []
    with pytest.raises(ServiceLayerError, match="Invalid field name"):
        make_client(paged_handler(reqs, [])).get_open_orders(extra_fields=bad)
    assert reqs == []


def test_open_orders_reject_too_many_extra_fields():
    with pytest.raises(ServiceLayerError, match="Too many extra fields"):
        make_client(paged_handler([], [])).get_open_orders(
            extra_fields=[f"F{i}" for i in range(51)])


def test_open_orders_include_lines_summary():
    reqs = []
    row = dict(order_row(1), DocumentLines=[
        {"LineNum": 0, "ItemCode": "I1", "ItemDescription": "Item one", "Quantity": 4,
         "RemainingOpenQuantity": 1, "ShipDate": "2024-03-12T00:00:00Z",
         "LineTotal": 40.0, "WarehouseCode": "W1"}])
    result = make_client(paged_handler(reqs, [{"value": [row]}])).get_open_orders(
        include_lines=True)
    assert decoded_query(reqs[0]).split("$select=")[1].split("&")[0].endswith(",DocumentLines")
    assert result["orders"][0]["Lines"] == [{
        "LineNum": 0, "ItemCode": "I1", "ItemDescription": "Item one", "Quantity": 4,
        "RemainingOpenQuantity": 1, "ShipDate": "2024-03-12T00:00:00Z", "LineTotal": 40.0}]
    assert "DocumentLines" not in result["orders"][0]


def test_open_orders_without_lines_does_not_select_them():
    reqs = []
    result = make_client(paged_handler(reqs, [{"value": [order_row(1)]}])).get_open_orders()
    assert "DocumentLines" not in decoded_query(reqs[0])
    assert "Lines" not in result["orders"][0]


# --------------------------------------------------------------------------- #
# Sales order detail
# --------------------------------------------------------------------------- #
def full_order(entry=7):
    return {
        "odata.metadata": "$metadata#Orders/@Element", "odata.etag": 'W/"x"',
        "DocEntry": entry, "DocNum": 1001, "CardCode": "C001", "Comments": None,
        "NumAtCard": "", "DiscountPercent": 0.0, "DocTotal": 0, "Confirmed": "tYES",
        "U_Sample": "abc", "U_Empty": None,
        "AddressExtension": {"ShipToCity": "Town", "ShipToState": None},
        "TaxExtension": {"Carrier": None},
        "DocumentLines": [
            {"LineNum": 0, "ItemCode": "I1", "Quantity": 2, "RemainingOpenQuantity": 0,
             "ShipDate": "2024-03-12T00:00:00Z", "WarehouseCode": "W1", "Price": 5.0,
             "DiscountPercent": 0.0, "TaxCode": "T1", "TaxTotal": 1.3, "LineTotal": 10.0,
             "FreeText": None, "U_LineSample": 9, "SerialNumbers": [],
             "BatchNumbers": [{"BatchNumber": "B1", "Quantity": 2, "Notes": None}]},
        ],
    }


def test_get_sales_order_by_entry_cleans_result():
    reqs = []
    order = make_client(paged_handler(reqs, [full_order()])).get_sales_order(doc_entry=7)
    assert len(reqs) == 1 and reqs[0].method == "GET"
    assert reqs[0].url.path.endswith("/Orders(7)") and "$select" not in str(reqs[0].url)
    # metadata, null, empty and zero values are gone ...
    for gone in ("odata.metadata", "odata.etag", "Comments", "NumAtCard",
                 "DiscountPercent", "U_Empty", "TaxExtension"):
        assert gone not in order
    assert order["AddressExtension"] == {"ShipToCity": "Town"}
    # ... but key fields are kept even when zero, and user fields are included.
    assert order["DocTotal"] == 0 and order["U_Sample"] == "abc"
    assert order["Confirmed"] == "tYES"
    line = order["DocumentLines"][0]
    assert line["LineNum"] == 0 and line["RemainingOpenQuantity"] == 0
    assert line["ShipDate"] == "2024-03-12T00:00:00Z" and line["WarehouseCode"] == "W1"
    assert line["TaxTotal"] == 1.3 and line["U_LineSample"] == 9
    assert "DiscountPercent" not in line and "FreeText" not in line
    assert "SerialNumbers" not in line
    assert line["BatchNumbers"] == [{"BatchNumber": "B1", "Quantity": 2}]


def test_get_sales_order_by_doc_num_resolves_entry_first():
    reqs = []
    pages = [{"value": [{"DocEntry": 7, "DocNum": 1001}]}, full_order(7)]
    order = make_client(paged_handler(reqs, pages)).get_sales_order(doc_num=1001)
    assert "$filter=DocNum eq 1001" in decoded_query(reqs[0])
    assert reqs[1].url.path.endswith("/Orders(7)")
    assert order["DocEntry"] == 7
    assert all(r.method == "GET" for r in reqs)


def test_get_sales_order_unknown_doc_num():
    with pytest.raises(NotFoundError, match="Sales order 5 not found"):
        make_client(paged_handler([], [{"value": []}])).get_sales_order(doc_num=5)


def test_get_sales_order_ambiguous_doc_num_lists_entries():
    pages = [{"value": [{"DocEntry": 7, "DocNum": 5, "DocDate": "2023-01-01"},
                        {"DocEntry": 9, "DocNum": 5, "DocDate": "2024-01-01"}]}]
    with pytest.raises(ServiceLayerError, match="DocEntry 7 .*DocEntry 9"):
        make_client(paged_handler([], pages)).get_sales_order(doc_num=5)


def test_get_sales_order_missing_entry():
    def handler(req):
        if req.url.path.endswith("/Login"):
            return login_ok()
        return httpx.Response(404, json={"error": {"code": -2028, "message": {"value": "x"}}})
    with pytest.raises(NotFoundError, match="DocEntry 3 not found"):
        make_client(handler).get_sales_order(doc_entry=3)


@pytest.mark.parametrize("kwargs", [{}, {"doc_num": 1, "doc_entry": 2}])
def test_get_sales_order_needs_exactly_one_key(kwargs):
    reqs = []
    with pytest.raises(ServiceLayerError, match="exactly one"):
        make_client(paged_handler(reqs, [])).get_sales_order(**kwargs)
    assert reqs == []


def test_get_sales_order_without_lines_or_user_fields():
    order = make_client(paged_handler([], [full_order()])).get_sales_order(
        doc_entry=7, include_lines=False, include_user_fields=False)
    assert "DocumentLines" not in order
    assert not any(k.startswith("U_") for k in order)

    order = make_client(paged_handler([], [full_order()])).get_sales_order(
        doc_entry=7, include_user_fields=False)
    assert not any(k.startswith("U_") for k in order["DocumentLines"][0])


def test_get_sales_order_raw_returns_everything():
    order = make_client(paged_handler([], [full_order()])).get_sales_order(doc_entry=7, raw=True)
    assert order == full_order()


# --------------------------------------------------------------------------- #
# Write guard and approved stored queries
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("method,path", [
    ("POST", "/Orders"),
    ("PATCH", "/Orders(1)"),
    ("DELETE", "/Orders(1)"),
    ("PUT", "/Items('A1')"),
    ("POST", "/SQLQueries"),                                  # create a query
    ("PATCH", "/SQLQueries('MCP_X')"),                        # update a query
    ("DELETE", "/SQLQueries('MCP_X')"),
    ("POST", "/SQLQueries('LEGACY_X')/List"),                  # not an MCP_ query
    ("POST", "/SQLQueries('mcp_x')/List"),
    ("POST", "/SQLQueries('MCP_X')/List/../../Orders"),
    ("POST", "/SQLQueries('MCP_X'%29/List"),
    ("POST", "/SQLQueries('MCP_X')/Cancel"),
    ("patch", "/Orders(1)"),
])
def test_client_refuses_every_write_except_approved_list(method, path):
    calls = []

    def handler(req):
        calls.append(req)
        return login_ok()
    with pytest.raises(WriteNotAllowedError, match="not allowed"):
        make_client(handler)._request(method, path, json={})
    assert calls == []  # refused before even logging in


def test_client_allows_post_to_approved_list_only():
    reqs = []
    client = make_client(paged_handler(reqs, [{"value": []}, {"value": []}]))
    client._request("POST", "/SQLQueries('MCP_X')/List", json={})
    client._request("POST", "/SQLQueries('MCP_X')/List?$skip=20", json={})
    assert [r.method for r in reqs] == ["POST", "POST"]


def test_run_sql_query_posts_param_list_and_pages():
    reqs = []
    pages = [
        {"odata.metadata": "m", "SqlText": "SELECT ...", "value": [
            {"odata.etag": "e", "Col": 1}, {"Col": 2}],
         "odata.nextLink": "SQLQueries('MCP_X')/List?$skip=2"},
        {"value": [{"Col": 3}]},
    ]
    result = make_client(paged_handler(reqs, pages)).run_sql_query(
        "MCP_X", "FromDate='20240101'&Count=3", max_results=10)
    assert [r.method for r in reqs] == ["POST", "POST"]
    assert reqs[0].url.path == "/b1s/v1/SQLQueries('MCP_X')/List"
    assert reqs[1].url.path == "/b1s/v1/SQLQueries('MCP_X')/List" and "$skip=2" in str(reqs[1].url)
    for r in reqs:  # the same validated body on every page
        assert json.loads(r.content) == {"ParamList": "FromDate='20240101'&Count=3"}
    assert result == {"code": "MCP_X", "rows": [{"Col": 1}, {"Col": 2}, {"Col": 3}],
                      "count": 3, "has_more": False}


def test_run_sql_query_without_params_sends_no_body_and_reports_more():
    reqs = []
    pages = [{"value": [{"Col": 1}, {"Col": 2}], "odata.nextLink": "SQLQueries('MCP_X')/List?$skip=2"}]
    result = make_client(paged_handler(reqs, pages)).run_sql_query("MCP_X", "", max_results=1)
    assert reqs[0].content == b""
    assert result["rows"] == [{"Col": 1}] and result["has_more"] is True


def test_run_sql_query_refuses_unapproved_codes():
    reqs = []
    for code in ("LEGACY_INV", "MCP_X')/List?x=('", "OTHER"):
        with pytest.raises(WriteNotAllowedError):
            make_client(paged_handler(reqs, [])).run_sql_query(code, "")
    assert reqs == []


def test_run_sql_query_next_link_cannot_escape_to_other_paths():
    reqs = []
    pages = [{"value": [{"Col": 1}], "odata.nextLink": "Orders?$skip=1"}]
    with pytest.raises(WriteNotAllowedError):
        make_client(paged_handler(reqs, pages)).run_sql_query("MCP_X", "")
    assert len(reqs) == 1


def test_run_sql_query_not_registered():
    def handler(req):
        if req.url.path.endswith("/Login"):
            return login_ok()
        return httpx.Response(404, json={"error": {"code": -2028, "message": {"value": "x"}}})
    with pytest.raises(NotFoundError, match="register_queries.py"):
        make_client(handler).run_sql_query("MCP_X", "")


def test_recent_employees_order_filter_and_clamp():
    seen = {}
    client = make_client(capture_handler(seen, {"value": [
        {"EmployeeID": 818, "FirstName": "Carles", "LastName": "312 García", "Salary": 1}]}))
    rows = client.list_recent_employees(top=500, active_only=True)
    assert seen["path"].endswith("/EmployeesInfo")
    assert "$orderby=EmployeeID desc" in seen["query"] and "$top=100" in seen["query"]
    assert "Active eq 'tYES'" in seen["query"]
    assert rows[0]["FullName"] == "Carles 312 García" and "Salary" not in rows[0]
    client.list_recent_employees()
    assert "$filter" not in seen["query"]


def test_get_employee_missing_raises_not_found():
    def handler(req):
        if req.url.path.endswith("/Login"):
            return login_ok()
        return httpx.Response(404, json={"error": {"code": -2028, "message": {"value": "No matching records"}}})
    with pytest.raises(NotFoundError, match="Employee 1 not found"):
        make_client(handler).get_employee(1)


def test_connection_error_includes_reason():
    def handler(req):
        raise httpx.ConnectError("connection refused")
    with pytest.raises(ServiceLayerError, match="connection refused"):
        make_client(handler).login()
