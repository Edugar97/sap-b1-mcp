"""Production orders, name-only employee and the per-user session client,
against the simulator (invented data in sample_data/)."""
from pathlib import Path

import pytest

import src.server as srv
from src.service_layer import (AuthenticationError, ServiceLayerClient, ServiceLayerError,
                               SessionExpiredError, UserSessionClient, WriteNotAllowedError)
from src.simulator import SimulatedServiceLayer

DATA = Path(__file__).resolve().parents[1] / "sample_data"
BASE = "https://sl.invalid/b1s/v1"


@pytest.fixture
def client():
    with ServiceLayerClient(BASE, "SIMULATED", "tech", "", transport=SimulatedServiceLayer(DATA)) as c:
        yield c


def test_default_lists_planned_and_released(client):
    result = client.list_production_orders()
    statuses = {o["ProductionOrderStatus"] for o in result["orders"]}
    assert statuses == {"boposPlanned", "boposReleased"}
    dues = [o["DueDate"] for o in result["orders"]]
    assert dues == sorted(dues)
    assert set(result["orders"][0]) == set(ServiceLayerClient.PRODUCTION_ORDER_FIELDS)


def test_filters_by_status_item_and_dates(client):
    closed = client.list_production_orders(["closed", "cancelled"])["orders"]
    assert closed and {o["ProductionOrderStatus"] for o in closed} <= {"boposClosed",
                                                                       "boposCancelled"}
    item = client.list_production_orders(["planned", "released", "closed", "cancelled"],
                                         "SAMPLE-GH-01")["orders"]
    assert item and {o["ItemNo"] for o in item} == {"SAMPLE-GH-01"}
    every = client.list_production_orders(["planned", "released", "closed", "cancelled"],
                                          max_results=1000)["orders"]
    starts = sorted(o["StartDate"][:10] for o in every)
    lo, hi = starts[3], starts[8]
    ranged = client.list_production_orders(["planned", "released", "closed", "cancelled"],
                                           date_field="start_date", date_from=lo, date_to=hi,
                                           max_results=1000)["orders"]
    assert ranged and all(lo <= o["StartDate"][:10] <= hi for o in ranged)


def test_paging_and_has_more(client):
    result = client.list_production_orders(["planned", "released", "closed", "cancelled"],
                                           max_results=5)
    assert result["count"] == 5 and result["has_more"]


def test_user_fields_only_on_request(client):
    plain = client.list_production_orders()["orders"][0]
    assert not any(k.startswith("U_") for k in plain)
    with_udf = client.list_production_orders(include_user_fields=True)["orders"][0]
    assert "U_LotReference" in with_udf and "ProductionOrderLines" not in with_udf


@pytest.mark.parametrize("kwargs", [{"statuses": ["open"]}, {"date_field": "close_date"},
                                    {"order_by": "random"}, {"date_from": "2026-13-01"}])
def test_invalid_arguments(client, kwargs):
    with pytest.raises(ServiceLayerError):
        client.list_production_orders(**kwargs)


def test_get_production_order_by_number_and_entry(client):
    by_num = client.get_production_order(doc_num=7003)
    assert by_num["AbsoluteEntry"] == 503
    lines = by_num["ProductionOrderLines"]
    assert [l["LineNumber"] for l in lines] == [0, 1]
    assert "U_LotReference" not in by_num
    assert client.get_production_order(absolute_entry=503, include_user_fields=True)[
        "U_LotReference"]
    assert "ProductionOrderLines" not in client.get_production_order(absolute_entry=503,
                                                                     include_lines=False)
    with pytest.raises(ServiceLayerError):
        client.get_production_order()
    with pytest.raises(ServiceLayerError, match="not found"):
        client.get_production_order(doc_num=1)


def test_employee_name_only(client):
    assert client.get_employee_name(1) == {"FirstName": "Lucia", "LastName": "Herrera"}


def test_stdio_tools_pass_arguments(monkeypatch):
    calls = {}

    class Fake:
        def list_production_orders(self, statuses, item_code, **kwargs):
            calls["list"] = (statuses, item_code, kwargs)
            return {"orders": [], "count": 0, "has_more": False}

        def get_production_order(self, doc_num, absolute_entry, **kwargs):
            calls["get"] = (doc_num, absolute_entry, kwargs)
            return {"AbsoluteEntry": 1}

    monkeypatch.setattr(srv, "get_client", lambda: Fake())
    srv.list_production_orders(status=["closed"], item_code="X", date_field="posting_date",
                               date_from="2026-01-01")
    assert calls["list"][0] == ["closed"] and calls["list"][2]["date_field"] == "posting_date"
    srv.get_production_order(doc_num=5)
    assert calls["get"][:2] == (5, None)


# -- UserSessionClient --------------------------------------------------------- #
def make_user_client(sim, user):
    return UserSessionClient(BASE, "SIMULATED", user, transport=sim)


def test_user_client_keeps_no_password_and_never_logs_in_again():
    sim = SimulatedServiceLayer(DATA, users={"ana.demo": "pw-ana-1"}, session_timeout_minutes=45)
    c = make_user_client(sim, "ana.demo")
    c.open("pw-ana-1")
    assert c.session_seconds == 45 * 60
    assert "pw-ana-1" not in repr(vars(c))
    assert c.get_activity(1)["ActivityCode"] == 1
    sim.end_sessions_of("ana.demo")
    logins = sim._counter
    with pytest.raises(SessionExpiredError):
        c.get_activity(1)
    assert sim._counter == logins          # no automatic re-login
    with pytest.raises(SessionExpiredError):
        c.get_activity(1)


def test_user_client_bad_password_and_read_only():
    sim = SimulatedServiceLayer(DATA, users={"ana.demo": "pw-ana-1"})
    c = make_user_client(sim, "ana.demo")
    with pytest.raises(AuthenticationError) as info:
        c.open("wrong")
    assert "wrong" not in str(info.value)
    c.open("pw-ana-1")
    with pytest.raises(WriteNotAllowedError):
        c._request("PATCH", "/ProductionOrders(501)", json={"Remarks": "x"})
    with pytest.raises(WriteNotAllowedError):
        c._request("POST", "/ProductionOrders", json={})
    c.close()
    assert sim.logouts == ["ana.demo"]
