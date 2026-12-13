"""Availability (ATP) logic, providers and the two MCP tools. Invented data only."""
from datetime import date
from pathlib import Path

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError

import src.availability as av
import src.server as srv
from src.availability import (AvailabilityError, CsvSnapshotProvider, SimulatedProvider,
                              check_availability, load_availability_settings)
from src.quotation import PREVIEW_STATUS
from src.service_layer import ServiceLayerClient

FIXTURES = Path(__file__).parent / "fixtures"
CONFIG = FIXTURES / "availability_config.toml"
FRESH = date(2030, 3, 6)   # ISO week 2030-W10, two days after the snapshot
OLD = date(2030, 3, 20)    # sixteen days after the snapshot


@pytest.fixture
def settings():
    return load_availability_settings(CONFIG, srv.ROOT)


@pytest.fixture
def snapshot(settings):
    return av.build_provider(settings).load()


# -- CSV provider ----------------------------------------------------------- #
def test_csv_provider_maps_configured_columns(snapshot):
    assert [r.key for r in snapshot.weeks][:2] == [(2030, 10), (2030, 11)]
    assert snapshot.weeks[0].stages["greenhouse"].accumulated == -500
    assert snapshot.snapshot_date == date(2030, 3, 4)
    assert snapshot.source == "csv:availability_sample.csv"


def test_csv_provider_uses_file_date_when_no_snapshot_date(settings):
    provider = CsvSnapshotProvider(settings.csv_path, settings.columns)
    expected = date.fromtimestamp(settings.csv_path.stat().st_mtime)
    assert provider.load().snapshot_date == expected


def test_csv_provider_reports_missing_mapping_and_columns(settings, tmp_path):
    with pytest.raises(AvailabilityError, match="nursery_accumulated"):
        CsvSnapshotProvider(settings.csv_path,
                            {k: v for k, v in settings.columns.items()
                             if k != "nursery_accumulated"})
    columns = dict(settings.columns, lab_projection="NoSuchColumn")
    with pytest.raises(AvailabilityError, match="NoSuchColumn"):
        CsvSnapshotProvider(settings.csv_path, columns).load()


# -- ATP logic -------------------------------------------------------------- #
def test_atp_minimum_of_accumulated_until_horizon(snapshot):
    # Nursery accumulated: W11 6000, but W12 drops to 2000 -> only 2000 promisable.
    result = check_availability(snapshot, "nursery", 2030, 11, on=FRESH)
    assert result["available_to_promise"] == 2000
    assert result["limiting_week"] == "2030-W12"
    assert result["weeks"][0]["accumulated"] == 6000
    assert result["weeks"][0]["available_to_promise"] == 2000


def test_negative_accumulated_gives_zero_atp(snapshot):
    result = check_availability(snapshot, "greenhouse", 2030, 10, quantity=100, on=FRESH)
    assert result["min_accumulated_to_horizon"] == -500
    assert result["available_to_promise"] == 0
    assert result["fits"] is False
    assert result["first_week_that_fits"] == "2030-W12"


def test_quantity_that_does_not_fit_finds_first_week(snapshot):
    result = check_availability(snapshot, "nursery", 2030, 11, quantity=5000, on=FRESH)
    assert result["fits"] is False
    # W13 ATP = 4000 (still short), W14 ATP = min(7000, 8000, 9000, 9500) = 7000.
    assert result["first_week_that_fits"] == "2030-W14"


def test_quantity_that_fits(snapshot):
    result = check_availability(snapshot, "lab", 2030, 10, quantity=1000, on=FRESH)
    assert result["fits"] is True and result["first_week_that_fits"] == "2030-W10"


def test_quantity_never_fits_in_horizon(snapshot):
    result = check_availability(snapshot, "lab", 2030, 10, quantity=10**6, on=FRESH)
    assert result["first_week_that_fits"] is None
    assert any("does not fit" in w for w in result["warnings"])


def test_old_snapshot_warns_and_fresh_does_not(snapshot):
    old = check_availability(snapshot, "lab", 2030, 12, on=OLD)
    assert old["snapshot_age_days"] == 16
    assert any("16 days old" in w for w in old["warnings"])
    assert check_availability(snapshot, "lab", 2030, 12, on=FRESH)["warnings"] == []


def test_defaults_to_current_week_and_limits_rows(snapshot):
    result = check_availability(snapshot, "lab", quantity=None, weeks_ahead=3, on=FRESH)
    assert result["requested_week"] == "2030-W10"
    assert [w["week"] for w in result["weeks"]] == ["2030-W10", "2030-W11", "2030-W12"]


@pytest.mark.parametrize("kwargs,message", [
    ({"stage": "orchard"}, "Unknown stage"),
    ({"stage": "lab", "year": 2031, "week": 5}, "after the end"),
    ({"stage": "lab", "year": 2030}, "together with"),
    ({"stage": "lab", "week": 60}, "out of range"),
    ({"stage": "lab", "quantity": 0}, "greater than zero"),
])
def test_invalid_requests(snapshot, kwargs, message):
    with pytest.raises(AvailabilityError, match=message):
        check_availability(snapshot, on=FRESH, **kwargs)


# -- Simulated provider ----------------------------------------------------- #
def test_simulated_provider_deterministic_and_marked():
    a = SimulatedProvider(weeks=10, seed=1, start=FRESH).load()
    b = SimulatedProvider(weeks=10, seed=1, start=FRESH).load()
    assert a == b
    assert len(a.weeks) == 10 and a.weeks[0].key == (2030, 10)
    assert set(a.weeks[0].stages) == {"lab", "greenhouse", "nursery"}
    for stage in av.STAGES:  # accumulated is a running balance
        for prev, cur in zip(a.weeks, a.weeks[1:]):
            f = cur.stages[stage]
            assert f.accumulated == prev.stages[stage].accumulated + f.projection - f.contracted
    result = check_availability(a, "nursery", quantity=1000, on=FRESH)
    assert any("SIMULATED" in w for w in result["warnings"])


def test_simulated_the_default_provider(tmp_path):
    cfg = tmp_path / "c.toml"
    cfg.write_text("[availability]\n", encoding="utf-8")
    settings = load_availability_settings(cfg, tmp_path)
    assert isinstance(av.build_provider(settings), SimulatedProvider)


def test_missing_section_an_error(tmp_path):
    cfg = tmp_path / "c.toml"
    cfg.write_text("[service_layer]\n", encoding="utf-8")
    with pytest.raises(AvailabilityError, match=r"\[availability\]"):
        load_availability_settings(cfg, tmp_path)


# -- MCP tools -------------------------------------------------------------- #
def write_config(tmp_path, customer_mode=False):
    """The fixture config with absolute paths and a temporary reservations file."""
    text = CONFIG.read_text(encoding="utf-8").replace(
        'csv_path = "tests/fixtures/availability_sample.csv"',
        f"csv_path = '{FIXTURES / 'availability_sample.csv'}'\n"
        f"reservations_path = '{tmp_path / 'demo_reservations.csv'}'\n"
        f"usage_path = '{tmp_path / 'demo_usage.json'}'\n"
        f"customer_mode = {'true' if customer_mode else 'false'}")
    path = tmp_path / "config.toml"
    path.write_text(text, encoding="utf-8")
    return path


@pytest.fixture
def tool_env(monkeypatch, tmp_path):
    monkeypatch.setattr(srv, "CONFIG_PATH", write_config(tmp_path))
    monkeypatch.setattr(av, "today", lambda: FRESH)
    monkeypatch.setattr(srv, "_previews", {})
    monkeypatch.setattr(srv, "_identified", {})
    monkeypatch.setattr(srv, "_session_checks", {})
    monkeypatch.setattr(srv, "_customer_cache", {"field": None, "at": 0.0, "rows": None})
    return tmp_path


def test_check_plant_availability_tool(tool_env):
    result = srv.check_plant_availability("nursery", 2030, 11, quantity=5000)
    assert result["available_to_promise"] == 2000
    assert result["first_week_that_fits"] == "2030-W14"
    assert result["snapshot_date"] == "2030-03-04"


def test_check_plant_availability_tool_errors(tool_env):
    with pytest.raises(ToolError, match="after the end"):
        srv.check_plant_availability("lab", 2031, 1)


def make_recording_client(requests):
    """A real ServiceLayerClient over a fake transport that records every request."""
    def handler(req):
        requests.append((req.method, req.url.path))
        path = req.url.path
        if path.endswith("/Login"):
            return httpx.Response(200, json={"SessionId": "x", "SessionTimeout": 30})
        if path.endswith("/Logout"):
            return httpx.Response(204)
        if "/BusinessPartners(" in path:
            code = path.split("('", 1)[1].split("')", 1)[0]
            return httpx.Response(200, json={
                "CardCode": code, "CardName": "Demo Customer", "CardType": "cCustomer",
                "Currency": "USD", "Frozen": "tNO", "PriceListNum": 2})
        if "/Items(" in path:
            return httpx.Response(200, json={
                "ItemCode": "DEMO-NUR", "ItemName": "Demo plant", "SalesItem": "tYES",
                "Frozen": "tNO", "ItemPrices": [
                    {"PriceList": 1, "Price": 9.0, "Currency": "USD"},
                    {"PriceList": 2, "Price": 0.25, "Currency": "USD"}]})
        if path.endswith("/BusinessPartners"):
            return httpx.Response(200, json={"value": [
                {"CardCode": "C-DEMO", "CardName": "Demo Customer S.A. de C.V.",
                 "CardType": "cCustomer", "TaxRegNo": "999123-4"}]})
        return httpx.Response(404, json={"error": {"code": -1, "message": {"value": "?"}}})
    return ServiceLayerClient("https://sl.test/b1s/v1", "DEMO_DB", "user", "pw",
                              transport=httpx.MockTransport(handler))




def identified(card_code="C-DEMO"):
    """Register an identified customer the way identify_customer does."""
    customer_id = f"CU-{card_code}"
    srv._identified[customer_id] = {"card_code": card_code, "name": "Demo Customer"}
    return customer_id


def preview_weeks(weeks, contract_type="eventual", card_code="C-DEMO", **kwargs):
    customer_id = identified(card_code) if card_code else None
    return srv.preview_sales_quotation(
        "nursery", [{"year": 2030, "week": w, "quantity": q} for w, q in weeks],
        contract_type, customer_id=customer_id, **kwargs)


def test_preview_sales_quotation_builds_preview_and_never_writes(tool_env, monkeypatch):
    requests = []
    client = make_recording_client(requests)
    monkeypatch.setattr(srv, "get_client", lambda: client)

    preview = preview_weeks([(11, 1500)])
    client.close()

    assert preview["status"] == PREVIEW_STATUS == "PREVIEW - NOT SENT TO SAP"
    assert preview["customer"] == {"name": "Demo Customer"}
    assert preview["item"]["sap_item_code"] == "DEMO-NUR"
    # Price list (not SAP): 2030-03-01 publication, nursery 5.00, eventual 2 %.
    assert preview["pricing"]["list_price"] == 5
    assert preview["pricing"]["price_published"] == "2030-03-01"
    assert preview["pricing"]["discount_pct"] == 2
    assert preview["pricing"]["unit_price"] == 4.9
    assert preview["lines"] == [{"week": "2030-W11", "week_starts": "2030-03-11",
                                 "quantity": 1500, "total": 7350}]
    assert preview["grand_total"] == 7350
    assert preview["availability"]["available_for_full_request"] is True

    data_requests = [(m, p) for m, p in requests if not p.endswith(("/Login", "/Logout"))]
    assert data_requests and all(m == "GET" for m, _ in data_requests)
    assert not any("Quotations" in p for _, p in requests)


def test_preview_several_weeks_totals(tool_env, monkeypatch):
    monkeypatch.setattr(srv, "get_client", lambda: make_recording_client([]))
    preview = preview_weeks([(11, 1000), (12, 1000)])
    assert [l["total"] for l in preview["lines"]] == [4900, 4900]
    assert preview["total_quantity"] == 2000 and preview["grand_total"] == 9800


def test_preview_returns_only_the_applied_band(tool_env, monkeypatch):
    monkeypatch.setattr(srv, "get_client", lambda: make_recording_client([]))
    text = repr(preview_weeks([(11, 1500)]))
    for other in ("0.04", "0.06", "0.1", "0.12", "0.15", "0.2", "0.25", "20001", "50000"):
        assert other not in text


def test_preview_without_customer_priced_but_flagged(tool_env, monkeypatch):
    monkeypatch.setattr(srv, "get_client", lambda: make_recording_client([]))
    preview = preview_weeks([(11, 100)], card_code=None)
    assert preview["customer"] is None and preview["grand_total"] == 490
    assert any("identify_customer" in w for w in preview["warnings"])
    with pytest.raises(ToolError, match="no identified customer"):
        srv.reserve_demo_availability(preview["quotation_preview_id"])


def test_preview_unknown_customer_id_refused(tool_env):
    with pytest.raises(ToolError, match="identify_customer"):
        srv.preview_sales_quotation("nursery", [{"year": 2030, "week": 11, "quantity": 1}],
                                    "eventual", customer_id="CU-NOPE")


def test_preview_warns_when_full_request_does_not_fit(tool_env, monkeypatch):
    monkeypatch.setattr(srv, "get_client", lambda: make_recording_client([]))
    preview = preview_weeks([(11, 5000)])
    assert preview["availability"]["available_for_full_request"] is False
    assert preview["availability"]["weeks"][0]["first_week_that_fits"] == "2030-W14"


def test_preview_flow_cannot_write_even_if_it_tried():
    client = make_recording_client([])
    for method in ("POST", "PATCH", "DELETE"):
        with pytest.raises(Exception, match="read-only"):
            client._request(method, "/Quotations")


def test_preview_refuses_vendor(tool_env, monkeypatch):
    class VendorClient:
        def get_business_partner(self, code):
            return {"CardCode": code, "CardType": "cSupplier"}

        def get_item(self, *a, **k):  # pragma: no cover - must not be reached
            raise AssertionError
    monkeypatch.setattr(srv, "get_client", lambda: VendorClient())
    with pytest.raises(ToolError, match="not a customer"):
        preview_weeks([(11, 10)], card_code="V-DEMO")


# -- Customer mode ---------------------------------------------------------- #
import re  # noqa: E402

WEEK_LABEL = re.compile(r"\d{4}-W\d{2}")


def assert_no_numbers(value, path="result"):
    """No numeric value anywhere, and the only digits are in week labels."""
    if isinstance(value, bool):
        return
    assert not isinstance(value, (int, float)), f"number at {path}: {value!r}"
    if isinstance(value, dict):
        for k, v in value.items():
            assert_no_numbers(v, f"{path}.{k}")
    elif isinstance(value, list):
        for i, v in enumerate(value):
            assert_no_numbers(v, f"{path}[{i}]")
    elif isinstance(value, str):
        assert not re.search(r"\d", WEEK_LABEL.sub("", value)), f"digits at {path}: {value!r}"


def test_customer_tool_exposes_no_numbers(tool_env):
    result = srv.check_availability_for_customer(identified(), "nursery", [
        {"year": 2030, "week": 11, "quantity": 2000},
        {"year": 2030, "week": 13, "quantity": 2500},
        {"year": 2031, "week": 1, "quantity": 5},
    ])
    assert set(result) == {"status", "product_name", "stage", "weeks",
                           "available_for_full_request", "next_step"}
    assert result["status"] == "ok" and result["product_name"] == "Demo plant"
    assert all(set(w) == {"week", "available"} for w in result["weeks"])
    assert_no_numbers(result)


def test_customer_full_request_counts_earlier_weeks(tool_env):
    result = srv.check_availability_for_customer(identified(), "nursery", [
        {"year": 2030, "week": 13, "quantity": 2500},
        {"year": 2030, "week": 11, "quantity": 2000},
    ])
    assert result["weeks"] == [{"week": "2030-W11", "available": True},
                               {"week": "2030-W13", "available": True}]
    assert result["available_for_full_request"] is False
    ok = srv.check_availability_for_customer(identified(), "nursery", [
        {"year": 2030, "week": 11, "quantity": 2000},
        {"year": 2030, "week": 13, "quantity": 2000}])
    assert ok["available_for_full_request"] is True


def test_customer_week_outside_horizon_not_available(tool_env):
    result = srv.check_availability_for_customer(identified(), "lab", [{"year": 2031, "week": 1, "quantity": 1}])
    assert result["weeks"] == [{"week": "2031-W01", "available": False}]
    assert result["available_for_full_request"] is False


@pytest.mark.anyio
async def test_customer_mode_hides_internal_tool():
    try:
        srv.configure_tools(customer_mode=True)
        names = {t.name for t in await srv.server.list_tools()}
        assert "check_plant_availability" not in names
        assert {"check_availability_for_customer", "preview_sales_quotation",
                "identify_customer"} <= names
    finally:
        srv.configure_tools(customer_mode=False)
    names = {t.name for t in await srv.server.list_tools()}
    assert "check_plant_availability" in names


def test_customer_mode_read_from_config(tmp_path, monkeypatch):
    monkeypatch.setattr(srv, "CONFIG_PATH", write_config(tmp_path, customer_mode=True))
    assert srv._configured_customer_mode() is True
    monkeypatch.setattr(srv, "CONFIG_PATH", tmp_path / "missing.toml")
    assert srv._configured_customer_mode() is False


def test_customer_mode_preview_has_no_availability_figures(tool_env, monkeypatch):
    monkeypatch.setattr(srv, "CONFIG_PATH", write_config(tool_env, customer_mode=True))
    monkeypatch.setattr(srv, "get_client", lambda: make_recording_client([]))
    preview = preview_weeks([(11, 5000)])
    assert set(preview["availability"]) == {"stage", "weeks", "available_for_full_request"}
    assert preview["availability"]["available_for_full_request"] is False
    assert_no_numbers(preview["availability"])
    assert_no_numbers(preview["warnings"])


# -- Demo reservations ------------------------------------------------------ #
def preview_for(monkeypatch, card_code, quantity, week):
    monkeypatch.setattr(srv, "get_client", lambda: make_recording_client([]))
    return preview_weeks([(week, quantity)], card_code=card_code)


def test_reservation_discounts_from_its_week_onward(tool_env, monkeypatch):
    preview = preview_for(monkeypatch, "C-ONE", 1000, 13)
    result = srv.reserve_demo_availability(preview["quotation_preview_id"])
    assert result["status"].startswith("RESERVED") and "NOT IN SAP" in result["status"]

    weeks = {w["week"]: w["accumulated"]
             for w in srv.check_plant_availability("nursery", 2030, 10)["weeks"]}
    assert weeks["2030-W12"] == 2000          # before the reservation week: unchanged
    assert weeks["2030-W13"] == 3000          # 4000 - 1000
    assert weeks["2030-W17"] == 8500          # 9500 - 1000
    lines = (tool_env / "demo_reservations.csv").read_text(encoding="utf-8").splitlines()
    assert lines[0] == "timestamp,card_code,stage,year,week,quantity,quotation_preview_id"
    assert ",C-ONE,nursery,2030,13,1000" in lines[1]


def test_reservation_of_several_weeks_writes_every_week(tool_env, monkeypatch):
    monkeypatch.setattr(srv, "get_client", lambda: make_recording_client([]))
    preview = preview_weeks([(13, 500), (14, 700)], card_code="C-ONE")
    result = srv.reserve_demo_availability(preview["quotation_preview_id"])
    assert result["weeks"] == [{"week": "2030-W13"}, {"week": "2030-W14"}]
    lines = (tool_env / "demo_reservations.csv").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 3


def test_second_customer_sees_reduced_availability(tool_env, monkeypatch):
    first = preview_for(monkeypatch, "C-ONE", 2000, 11)   # takes all of W11's ATP
    srv.reserve_demo_availability(first["quotation_preview_id"])

    answer = srv.check_availability_for_customer(identified(), 
        "nursery", [{"year": 2030, "week": 11, "quantity": 1}])
    assert answer["available_for_full_request"] is False
    assert srv.check_plant_availability("nursery", 2030, 11)["available_to_promise"] == 0

    second = preview_for(monkeypatch, "C-TWO", 500, 11)
    assert second["availability"]["weeks"][0]["fits"] is False
    with pytest.raises(ToolError, match="Not available anymore"):
        srv.reserve_demo_availability(second["quotation_preview_id"])


def test_reservation_rechecks_availability_at_reserve_time(tool_env, monkeypatch):
    a = preview_for(monkeypatch, "C-ONE", 1500, 11)
    b = preview_for(monkeypatch, "C-TWO", 1500, 11)       # both fit when previewed
    srv.reserve_demo_availability(a["quotation_preview_id"])
    with pytest.raises(ToolError, match="Not available anymore"):
        srv.reserve_demo_availability(b["quotation_preview_id"])


def test_preview_reserved_once_and_unknown_ids_refused(tool_env, monkeypatch):
    preview = preview_for(monkeypatch, "C-ONE", 100, 14)
    srv.reserve_demo_availability(preview["quotation_preview_id"])
    with pytest.raises(ToolError, match="already reserved"):
        srv.reserve_demo_availability(preview["quotation_preview_id"])
    with pytest.raises(ToolError, match="Unknown quotation_preview_id"):
        srv.reserve_demo_availability("QP-NOPE")


def test_reset_restores_availability(tool_env, monkeypatch):
    preview = preview_for(monkeypatch, "C-ONE", 2000, 11)
    srv.reserve_demo_availability(preview["quotation_preview_id"])
    assert srv.check_plant_availability("nursery", 2030, 11)["available_to_promise"] == 0
    assert srv.reset_demo_reservations() == {"status": "DEMO RESERVATIONS CLEARED",
                                             "removed": 1}
    assert srv.check_plant_availability("nursery", 2030, 11)["available_to_promise"] == 2000


def test_reservation_flow_never_writes_to_sap(tool_env, monkeypatch):
    requests = []
    client = make_recording_client(requests)
    monkeypatch.setattr(srv, "get_client", lambda: client)
    assert srv.identify_customer(nrc="9991234")["status"] == "identified"
    preview = preview_weeks([(14, 100)], card_code="C-ONE")
    srv.reserve_demo_availability(preview["quotation_preview_id"])
    srv.check_availability_for_customer(identified(), "nursery", [{"year": 2030, "week": 14, "quantity": 1}])
    srv.reset_demo_reservations()
    client.close()
    data_requests = [(m, p) for m, p in requests if not p.endswith(("/Login", "/Logout"))]
    assert data_requests and all(m == "GET" for m, _ in data_requests)


# -- Daily limit of customer checks ---------------------------------------- #
import json  # noqa: E402

ONE_WEEK = [{"year": 2030, "week": 11, "quantity": 1}]


def daily_check(customer_id, stage="nursery", weeks=ONE_WEEK):
    """One check in a NEW server session, so only the daily limit applies."""
    srv._session_checks.clear()
    return srv.check_availability_for_customer(customer_id, stage, weeks)


def test_sixth_check_same_customer_same_day_limited(tool_env):
    customer_id = identified("C-ONE")
    for _ in range(5):
        assert daily_check(customer_id)["status"] == "ok"
    sixth = daily_check(customer_id)
    assert sixth["status"] == "limit_reached"
    assert set(sixth) == {"status", "message"} and "sales advisor" in sixth["message"]
    usage = json.loads((tool_env / "demo_usage.json").read_text(encoding="utf-8"))
    assert usage == {"2030-03-06": {"C-ONE": 5}}


def test_limit_counts_the_customer_not_the_customer_id(tool_env):
    for i in range(5):     # identify_customer gives a new id every time
        srv._identified[f"CU-{i}"] = {"card_code": "C-ONE", "name": "x"}
        daily_check(f"CU-{i}")
    srv._identified["CU-NEW"] = {"card_code": "C-ONE", "name": "x"}
    assert daily_check("CU-NEW")["status"] == "limit_reached"


def test_limit_per_customer_and_per_day(tool_env, monkeypatch):
    one, two = identified("C-ONE"), identified("C-TWO")
    for _ in range(5):
        daily_check(one)
    assert daily_check(two)["status"] == "ok"
    monkeypatch.setattr(av, "today", lambda: date(2030, 3, 7))
    assert daily_check(one)["status"] == "ok"
    usage = json.loads((tool_env / "demo_usage.json").read_text(encoding="utf-8"))
    assert list(usage) == ["2030-03-07"]          # older days are dropped


def test_limit_configurable_and_zero_means_no_limit(tool_env, monkeypatch):
    cfg = srv.CONFIG_PATH
    text = cfg.read_text(encoding="utf-8").replace(
        "[availability]\n", "[availability]\nmax_checks_per_customer_per_day = 2\n", 1)
    cfg.write_text(text, encoding="utf-8")
    customer_id = identified()
    assert [daily_check(customer_id)["status"] for _ in range(3)] == [
        "ok", "ok", "limit_reached"]
    cfg.write_text(text.replace("= 2\n", "= 0\n"), encoding="utf-8")
    assert all(daily_check(identified("C-X"))["status"] == "ok" for _ in range(8))


# -- Session limit and no alternative weeks -------------------------------- #
def test_third_check_in_the_session_returns_contact_sales(tool_env):
    customer_id = identified("C-ONE")
    assert srv.check_availability_for_customer(customer_id, "nursery", ONE_WEEK)[
        "status"] == "ok"
    assert srv.check_availability_for_customer(customer_id, "nursery", ONE_WEEK)[
        "status"] == "ok"
    third = srv.check_availability_for_customer(customer_id, "nursery", [
        {"year": 2030, "week": 14, "quantity": 1}])
    assert third["status"] == "contact_sales"
    assert set(third) == {"status", "message"} and "sales advisor" in third["message"]
    assert_no_numbers(third)
    # Not counted against the daily limit.
    usage = json.loads((tool_env / "demo_usage.json").read_text(encoding="utf-8"))
    assert usage == {"2030-03-06": {"C-ONE": 2}}


def test_session_limit_per_customer(tool_env):
    one, two = identified("C-ONE"), identified("C-TWO")
    for _ in range(2):
        srv.check_availability_for_customer(one, "nursery", ONE_WEEK)
    assert srv.check_availability_for_customer(one, "nursery", ONE_WEEK)[
        "status"] == "contact_sales"
    assert srv.check_availability_for_customer(two, "nursery", ONE_WEEK)["status"] == "ok"


def test_new_customer_id_does_not_reset_the_session_limit(tool_env):
    for i in range(2):
        srv._identified[f"CU-{i}"] = {"card_code": "C-ONE", "name": "x"}
        srv.check_availability_for_customer(f"CU-{i}", "nursery", ONE_WEEK)
    srv._identified["CU-NEW"] = {"card_code": "C-ONE", "name": "x"}
    assert srv.check_availability_for_customer("CU-NEW", "nursery", ONE_WEEK)[
        "status"] == "contact_sales"


def test_customer_check_returns_only_the_requested_weeks(tool_env):
    # 5000 in W11 does not fit (the internal tool would point to W14).
    result = srv.check_availability_for_customer(identified(), "nursery", [
        {"year": 2030, "week": 11, "quantity": 5000}])
    assert result["available_for_full_request"] is False
    assert [w["week"] for w in result["weeks"]] == ["2030-W11"]
    assert set(result) == {"status", "product_name", "stage", "weeks",
                           "available_for_full_request", "next_step"}
    text = repr(result)
    assert "first_week" not in text and "2030-W14" not in text
    assert "sales advisor" in result["next_step"]
    assert_no_numbers(result)


def test_customer_mode_preview_has_no_alternative_weeks(tool_env, monkeypatch):
    monkeypatch.setattr(srv, "CONFIG_PATH", write_config(tool_env, customer_mode=True))
    monkeypatch.setattr(srv, "get_client", lambda: make_recording_client([]))
    preview = preview_weeks([(11, 5000)])
    text = repr(preview["availability"]) + repr(preview["warnings"])
    assert "first_week" not in text and "2030-W14" not in text
    assert [w["week"] for w in preview["availability"]["weeks"]] == ["2030-W11"]
    assert any("sales advisor" in w for w in preview["warnings"])


@pytest.mark.anyio
async def test_customer_tool_description_forbids_alternatives():
    tools = {t.name: t for t in await srv.server.list_tools()}
    text = " ".join(tools["check_availability_for_customer"].description.split())
    assert "Never search for or suggest other weeks, periods, quantities or stages" in text
    assert "never make several calls to find an alternative" in text
    assert "sales advisor" in text


def test_customer_check_needs_an_identified_customer(tool_env):
    with pytest.raises(ToolError, match="identify_customer"):
        srv.check_availability_for_customer("CU-NOPE", "nursery", ONE_WEEK)


def test_invalid_limit_in_config(tmp_path):
    cfg = tmp_path / "c.toml"
    cfg.write_text("[availability]\nmax_checks_per_customer_per_day = -1\n", encoding="utf-8")
    with pytest.raises(AvailabilityError, match="max_checks_per_customer_per_day"):
        load_availability_settings(cfg, tmp_path)


# -- Product names from the price list ------------------------------------- #
def test_preview_uses_price_list_product_name(tool_env, monkeypatch):
    monkeypatch.setattr(srv, "get_client", lambda: make_recording_client([]))
    item = preview_weeks([(11, 100)])["item"]
    assert item["product_name"] == "Demo plant"
    assert item["sap_item_code"] == "DEMO-NUR"           # internal mode only


def test_customer_mode_preview_shows_only_product_name(tool_env, monkeypatch):
    monkeypatch.setattr(srv, "CONFIG_PATH", write_config(tool_env, customer_mode=True))
    monkeypatch.setattr(srv, "get_client", lambda: make_recording_client([]))
    preview = preview_weeks([(11, 100)])
    assert preview["item"] == {"stage": "nursery", "product_name": "Demo plant"}
    assert "DEMO-NUR" not in repr(preview)


@pytest.mark.parametrize("stage,name", [("lab", "Demo plantlet"),
                                        ("greenhouse", "Demo seedling"),
                                        ("nursery", "Demo plant")])
def test_customer_check_product_name_per_stage(tool_env, stage, name):
    result = srv.check_availability_for_customer(identified(), stage, ONE_WEEK)
    assert result["product_name"] == name


# -- Previews share the session limit (customer mode) ---------------------- #
def customer_mode_env(tool_env, monkeypatch):
    monkeypatch.setattr(srv, "CONFIG_PATH", write_config(tool_env, customer_mode=True))
    monkeypatch.setattr(srv, "get_client", lambda: make_recording_client([]))


def test_check_plus_preview_then_third_returns_contact_sales(tool_env, monkeypatch):
    customer_mode_env(tool_env, monkeypatch)
    customer_id = identified("C-ONE")
    assert srv.check_availability_for_customer(customer_id, "nursery", ONE_WEEK)[
        "status"] == "ok"
    first = srv.preview_sales_quotation("nursery", ONE_WEEK, "eventual", customer_id=customer_id)
    assert first["status"] == PREVIEW_STATUS
    third = srv.preview_sales_quotation("nursery", ONE_WEEK, "1_year", customer_id=customer_id)
    assert third == srv.CONTACT_SALES
    assert srv.check_availability_for_customer(customer_id, "nursery", ONE_WEEK)[
        "status"] == "contact_sales"
    # The accepted preview can still be reserved.
    assert srv.reserve_demo_availability(first["quotation_preview_id"])["status"].startswith(
        "RESERVED")


def test_two_previews_then_check_returns_contact_sales(tool_env, monkeypatch):
    customer_mode_env(tool_env, monkeypatch)
    customer_id = identified("C-ONE")
    for contract in ("eventual", "1_year"):
        srv.preview_sales_quotation("nursery", ONE_WEEK, contract, customer_id=customer_id)
    assert srv.check_availability_for_customer(customer_id, "nursery", ONE_WEEK)[
        "status"] == "contact_sales"


def test_customer_mode_preview_needs_identified_customer(tool_env, monkeypatch):
    customer_mode_env(tool_env, monkeypatch)
    with pytest.raises(ToolError, match="identify_customer"):
        srv.preview_sales_quotation("nursery", ONE_WEEK, "eventual")


def test_internal_mode_previews_are_not_limited(tool_env, monkeypatch):
    monkeypatch.setattr(srv, "get_client", lambda: make_recording_client([]))
    customer_id = identified("C-ONE")
    for _ in range(4):
        assert srv.preview_sales_quotation("nursery", ONE_WEEK, "eventual",
                                           customer_id=customer_id)["status"] == PREVIEW_STATUS
