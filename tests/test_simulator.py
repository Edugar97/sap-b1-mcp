"""Simulated mode: the OData interpreter, the Service Layer simulator and the
MCP tools end to end over sample_data/ (no network, no credentials)."""
import json
from datetime import date, timedelta
from pathlib import Path

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError

import src.availability as av
import src.server as srv
from src.client_factory import build_client
from src.config import load_config, load_settings
from src.service_layer import (NotFoundError, ServiceLayerClient, ServiceLayerError,
                               WriteNotAllowedError)
from src.simulator import SimulatedServiceLayer
from src.simulator.odata import ODataError, apply_orderby, parse_filter

ROOT = Path(srv.ROOT)
SAMPLE = ROOT / "sample_data"
EXAMPLE = ROOT / "config.example.toml"


# -- OData interpreter ------------------------------------------------------ #
ROWS = [
    {"Code": "A", "Name": "Alpha Farm", "Kind": "cCustomer", "N": 3, "Due": "2030-01-05T00:00:00Z"},
    {"Code": "B", "Name": "Beta", "Kind": "cSupplier", "N": 1, "Due": "2030-02-01T00:00:00Z"},
    {"Code": "C", "Name": "O'Brien Farm", "Kind": "cCustomer", "N": 2, "Due": None},
]


@pytest.mark.parametrize("text,codes", [
    ("Kind eq 'cCustomer'", ["A", "C"]),
    ("Kind ne 'cCustomer'", ["B"]),
    ("N ge 2 and Kind eq 'cCustomer'", ["A", "C"]),
    ("N lt 2 or Code eq 'C'", ["B", "C"]),
    ("Kind eq 'cCustomer' and (substringof('Farm', Name) or substringof('farm', Name))",
     ["A", "C"]),
    ("substringof('O''Brien', Name)", ["C"]),
    ("Due le '2030-01-31'", ["A"]),
    ("Due eq null", ["C"]),
    ("not (Kind eq 'cCustomer')", ["B"]),
])
def test_filter(text, codes):
    pred = parse_filter(text)
    assert [r["Code"] for r in ROWS if pred(r)] == codes


@pytest.mark.parametrize("text", ["Kind eq", "Kind == 'x'", "(Kind eq 'x'", "Kind eq 'x' junk"])
def test_bad_filter(text):
    with pytest.raises(ODataError):
        parse_filter(text)({})


def test_orderby_several_keys_and_nulls():
    rows = apply_orderby(ROWS, "Kind asc,N desc")
    assert [r["Code"] for r in rows] == ["A", "C", "B"]
    assert [r["Code"] for r in apply_orderby(ROWS, "Due desc")][-1] == "C"


# -- Simulator through the real client -------------------------------------- #
@pytest.fixture
def client():
    c = ServiceLayerClient("https://simulated.invalid/b1s/v1", "SIMULATED", "u", "",
                           transport=SimulatedServiceLayer(SAMPLE))
    yield c
    c.close()


def test_requests_need_a_session():
    transport = SimulatedServiceLayer(SAMPLE)
    raw = httpx.Client(base_url="https://simulated.invalid/b1s/v1", transport=transport)
    assert raw.get("/Items").status_code == 401
    assert raw.post("/Login", json={}).status_code == 200
    assert raw.get("/Items").status_code == 200


def test_items_search_stock_and_prices(client):
    found = client.search_items("blueberry")
    assert [i["ItemCode"] for i in found] == ["SAMPLE-GH-01", "SAMPLE-LAB-01", "SAMPLE-NUR-01"]
    assert client.search_items("Blueberry") == []                # case-sensitive, like HANA
    stock = client.get_item_stock("SAMPLE-NUR-01")
    assert stock["item_code"] == "SAMPLE-NUR-01" and stock["warehouses"]
    item = client.get_item("SAMPLE-GH-01", include_prices=True)
    assert item["ItemPrices"][0]["PriceList"] == 1
    with pytest.raises(NotFoundError, match="not found"):
        client.get_item("NOPE")


def test_business_partners_and_customer_matching(client):
    bp = client.get_business_partner("C-1002", include_user_fields=True)
    assert bp["AdditionalID"] == "999102-2" and bp["U_CustomerSegment"] == "Cooperative"
    customers = client.list_customers(["AdditionalID"])
    assert len(customers) == 6 and all(c["CardType"] == "cCustomer" for c in customers)
    assert {c["CardCode"] for c in client.find_customers_by_word("LUNA")} == {"C-1003", "C-1004"}
    assert [c["CardCode"] for c in client.find_customers_by_word("COLIBRI")] == ["C-1002"]


def test_open_orders_filters_sorting_and_paging(client):
    every = client.get_open_orders(max_results=1000)
    assert every["count"] == 14 and not every["has_more"]
    by_due = client.get_open_orders(order_by="due_date", max_results=1000)["orders"]
    dues = [o["DocDueDate"] for o in by_due]
    assert dues == sorted(dues)
    page = client.get_open_orders(max_results=5)
    assert page["count"] == 5 and page["has_more"] is True
    window = client.get_open_orders(due_from="2027-01-01", due_to="2027-03-31",
                                    max_results=1000)["orders"]
    assert window and all("2027-01-01" <= o["DocDueDate"][:10] <= "2027-03-31" for o in window)
    one = client.get_open_orders("C-1001", include_lines=True, extra_fields=["Comments"])
    assert all(o["CardCode"] == "C-1001" and o["Lines"] for o in one["orders"])


def test_paging_follows_next_links():
    transport = SimulatedServiceLayer(SAMPLE)
    c = ServiceLayerClient("https://simulated.invalid/b1s/v1", "S", "u", "", transport=transport)
    c._http.headers["Prefer"] = "odata.maxpagesize=3"
    assert c.get_open_orders(max_results=1000)["count"] == 14
    assert len(c.list_customers()) == 6
    c.close()


def test_sales_order_by_doc_num_and_duplicate_doc_num(client):
    order = client.get_sales_order(doc_num=1003)
    assert order["DocEntry"] == 3 and order["DocumentLines"][0]["LineNum"] == 0
    with pytest.raises(ServiceLayerError, match="several sales orders"):
        client.get_sales_order(doc_num=1005)
    assert client.get_sales_order(doc_entry=20)["DocNum"] == 1005


def test_activities_and_employees(client):
    recent = client.list_recent_activities(top=3)
    assert [a["ActivityCode"] for a in recent] == [77, 76, 75]   # the bonus block is last
    linked = client.list_recent_activities(top=100, card_code="C-1003")
    assert linked and all(a["CardCode"] == "C-1003" for a in linked)
    dated = client.list_recent_activities(top=100, date_from="2026-10-01", date_to="2026-10-15")
    assert dated and all("2026-10-01" <= a["ActivityDate"][:10] <= "2026-10-15" for a in dated)
    employee = client.get_employee(recent[0]["HandledByEmployee"])
    assert employee["FullName"]
    assert len(client.list_recent_employees(top=100, active_only=True)) == 16  # 4 office + 6 operators + 6 bonus


def test_simulated_query_and_unknown_query(client):
    result = client.run_sql_query("MCP_SO_OPEN_BY_DUE_MONTH",
                                  "FromDate='20260101'&ToDate='20271231'")
    assert result["count"] > 0
    assert sum(r["OpenOrders"] for r in result["rows"]) == 14
    with pytest.raises(NotFoundError, match="not registered"):
        client.run_sql_query("MCP_NOT_SIMULATED")


def test_simulator_read_only(client):
    with pytest.raises(WriteNotAllowedError):
        client._request("PATCH", "/Items('SAMPLE-LAB-01')")
    raw = httpx.Client(base_url="https://simulated.invalid/b1s/v1",
                       transport=SimulatedServiceLayer(SAMPLE))
    raw.post("/Login", json={})
    assert raw.post("/Orders", json={}).status_code == 405
    assert raw.delete("/Items('SAMPLE-LAB-01')").status_code == 405


# -- Configuration ----------------------------------------------------------- #
def test_simulated_mode_reads_no_credentials():
    settings, password = load_config(EXAMPLE)      # keyring is blocked in tests
    assert settings.mode == "simulated" and password == ""


def test_live_mode_still_needs_credentials(tmp_path):
    cfg = tmp_path / "c.toml"
    cfg.write_text('[service_layer]\nmode = "live"\nbase_url = "https://x.invalid/b1s/v1"\n'
                   'company_db = "DB"\nusername = "u"\n', encoding="utf-8")
    assert load_settings(cfg).mode == "live"
    with pytest.raises(AssertionError, match="credential manager"):
        load_config(cfg)


def test_unknown_mode_rejected(tmp_path):
    cfg = tmp_path / "c.toml"
    cfg.write_text('[service_layer]\nmode = "offline"\n', encoding="utf-8")
    with pytest.raises(ValueError, match="mode"):
        load_settings(cfg)


def test_build_client_in_simulated_mode_uses_no_network():
    client = build_client(load_settings(EXAMPLE), "", ROOT)
    assert client.get_business_partner("C-1001")["CardName"].startswith("VERDANT")
    client.close()


# -- MCP tools end to end with config.example.toml ---------------------------- #
@pytest.fixture
def example_env(monkeypatch, tmp_path):
    """config.example.toml as is, with the demo state moved to tmp_path."""
    text = EXAMPLE.read_text(encoding="utf-8")
    text = text.replace('"demo_state/demo_reservations.csv"',
                        repr(str(tmp_path / "reservations.csv")))
    text = text.replace('"demo_state/demo_usage.json"', repr(str(tmp_path / "usage.json")))
    cfg = tmp_path / "config.toml"
    cfg.write_text(text, encoding="utf-8")
    monkeypatch.setattr(srv, "CONFIG_PATH", cfg)
    monkeypatch.setattr(srv, "_client", None)
    monkeypatch.setattr(srv, "_identified", {})
    monkeypatch.setattr(srv, "_previews", {})
    monkeypatch.setattr(srv, "_session_checks", {})
    monkeypatch.setattr(srv, "_customer_cache", {"field": None, "at": 0.0, "rows": None})
    yield tmp_path
    if srv._client is not None:
        srv._client.close()


def rel_week(offset: int) -> tuple[int, int]:
    """ISO (year, week) ``offset`` weeks from the current week (no fixed dates)."""
    iso = (av.today() + timedelta(weeks=offset)).isocalendar()
    return iso.year, iso.week


def rel_weeks(first: int, last: int, quantity: int) -> list[dict]:
    return [dict(zip(("year", "week"), rel_week(o)), quantity=quantity)
            for o in range(first, last + 1)]


def test_example_config_runs_every_internal_tool(example_env):
    assert srv.search_items("raspberry")[0]["ItemCode"] == "SAMPLE-LAB-02"
    assert srv.get_item_inventory("SAMPLE-LAB-01")["warehouses"]
    assert srv.list_inventory(top=2)["has_more"] is True
    assert srv.list_item_batches("SAMPLE-RGT-02")["stock_check"]["matches"] is True
    assert srv.find_batch("LOT-100")["count"] == 2
    assert "batches" in srv.list_expiring_batches(date_from="2027-01-01", days=60)
    assert srv.get_business_partner("C-1006")["CardType"] == "cCustomer"
    assert srv.list_open_sales_orders(max_results=1000)["count"] == 14
    assert srv.get_sales_order(doc_num=1001)["DocEntry"] == 1
    assert srv.list_recent_activities(top=1)[0]["ActivityCode"] == 77
    assert srv.get_employee(1)["FullName"]
    assert srv.run_approved_query("MCP_SO_OPEN_BY_DUE_MONTH",
                                  {"FromDate": "20000101", "ToDate": "20991231"})["count"]
    check = srv.check_plant_availability("nursery", *rel_week(6), quantity=1000)
    assert check["fits"] is True and check["source"].startswith("sample")
    assert check["snapshot_age_days"] == 0 and check["warnings"] == []


def test_example_config_customer_flow(example_env):
    from decimal import Decimal

    from src.pricing import list_price_for, load_price_list
    # Accent in the input, long cooperative name in SAP.
    by_name = srv.identify_customer(name="Colibrí Índigo")
    assert by_name["status"] == "identified"
    assert by_name["name"] == "ASOC. COOP. DE PRODUCCION AGROP. COLIBRI INDIGO DE R.L."
    # Two customers share the word LUNA; a vendor shares COLIBRI.
    assert srv.identify_customer(name="Luna")["status"] == "needs_nrc"
    assert srv.identify_customer(name="Luna Verdemar")["status"] == "identified"
    assert srv.identify_customer(nrc="999202-2")["status"] == "needs_nrc"     # vendor
    customer_id = srv.identify_customer(nrc="999101 1")["customer_id"]
    weeks = rel_weeks(6, 11, 4000)
    answer = srv.check_availability_for_customer(customer_id, "nursery", weeks)
    assert answer["status"] == "ok" and answer["available_for_full_request"] is True
    assert answer["product_name"] == "Nursery plant"
    preview = srv.preview_sales_quotation("nursery", weeks, "eventual", customer_id=customer_id)
    # Expected price: the latest sample publication on or before today, 24,000
    # plants eventual -> 5 % band of the sample price list.
    listed = list_price_for(load_price_list(SAMPLE / "price_list.xlsx"), "nursery", av.today())
    unit = listed.price * Decimal("0.95")
    assert preview["pricing"]["price_published"] == listed.valid_from.isoformat()
    assert preview["pricing"]["discount_pct"] == 5
    assert preview["pricing"]["unit_price"] == float(unit)
    assert preview["grand_total"] == float(unit * 24000)
    reserved = srv.reserve_demo_availability(preview["quotation_preview_id"])
    assert reserved["status"].startswith("RESERVED")
    usage = json.loads((example_env / "usage.json").read_text(encoding="utf-8"))
    assert usage == {av.today().isoformat(): {"C-1001": 1}}


def test_example_config_large_request_does_not_fit(example_env):
    customer_id = srv.identify_customer(nrc="999103-3")["customer_id"]
    answer = srv.check_availability_for_customer(customer_id, "nursery",
                                                 rel_weeks(10, 19, 30000))
    assert answer["available_for_full_request"] is False and "next_step" in answer


def test_sample_data_has_the_promised_shape():
    partners = json.loads((SAMPLE / "business_partners.json").read_text(encoding="utf-8"))
    customers = [p for p in partners if p["CardType"] == "cCustomer"]
    assert len(customers) == 6
    assert all(__import__("re").fullmatch(r"\d{6}-\d", c["AdditionalID"]) for c in customers)
    assert len(json.loads((SAMPLE / "orders.json").read_text(encoding="utf-8"))) == 20
    # 20 CRM activities, 40 operator tasks (some are meetings or have no duration)
    # and 17 activities of the bonus block.
    assert len(json.loads((SAMPLE / "activities.json").read_text(encoding="utf-8"))) == 77
    items = json.loads((SAMPLE / "items.json").read_text(encoding="utf-8"))
    assert all(i["ItemCode"].startswith("SAMPLE-") for i in items)


GENERIC_HEADERS = [
    "year", "week", "lab_projection", "lab_contracted", "lab_cumulative",
    "greenhouse_gross_projection", "greenhouse_discount", "greenhouse_projection",
    "greenhouse_contracted", "greenhouse_cumulative",
    "nursery_gross_projection", "nursery_discount", "nursery_projection",
    "nursery_contracted", "nursery_cumulative"]


def test_sample_snapshot_file_and_price_list_structure():
    from src.pricing import load_price_list
    header = (SAMPLE / "availability_snapshot.csv").read_text(encoding="utf-8-sig").splitlines()[0]
    assert header.split(",") == GENERIC_HEADERS
    prices = load_price_list(SAMPLE / "price_list.xlsx")
    assert {p.stage for p in prices.list_prices} == {"lab", "greenhouse", "nursery"}
    assert {b.contract_type for b in prices.bands} == {"eventual", "1_year", "5_years"}
    assert any(b.max_qty is None for b in prices.bands)


def test_sample_file_works_with_the_csv_provider():
    from src.availability import CsvSnapshotProvider
    settings = av.load_availability_settings(EXAMPLE, ROOT)
    snapshot = CsvSnapshotProvider(SAMPLE / "availability_snapshot.csv", settings.columns).load()
    assert len(snapshot.weeks) == 101


# -- Sample snapshot generated relative to today ------------------------------ #
def sample_snapshot(day: date):
    from src.simulator.snapshot import SampleSnapshotProvider
    settings = av.load_availability_settings(EXAMPLE, ROOT)
    original = av.today
    av.today = lambda: day
    try:
        return SampleSnapshotProvider(settings.columns).load()
    finally:
        av.today = original


def test_sample_snapshot_window_relative_to_today():
    today = av.today()
    snapshot = sample_snapshot(today)
    current = today.isocalendar()
    keys = [w.key for w in snapshot.weeks]
    assert len(keys) == 20 + 1 + 80
    assert keys[20] == (current.year, current.week)
    first = (today - timedelta(weeks=20)).isocalendar()
    last = (today + timedelta(weeks=80)).isocalendar()
    assert keys[0] == (first.year, first.week) and keys[-1] == (last.year, last.week)
    assert snapshot.snapshot_date == today


@pytest.mark.parametrize("day", [date(2031, 2, 12), date(2045, 7, 30)])
def test_sample_snapshot_same_relative_to_any_today(day):
    figures = lambda snap: [(s.projection, s.contracted, s.accumulated)
                            for w in snap.weeks for s in w.stages.values()]
    assert figures(sample_snapshot(day)) == figures(sample_snapshot(av.today()))


def test_sample_snapshot_atp_same_relative_to_any_today():
    def atp(day):
        snap = sample_snapshot(day)
        iso = (day + timedelta(weeks=6)).isocalendar()
        return av.check_availability(snap, "nursery", iso.year, iso.week, quantity=24000,
                                     on=day)["available_to_promise"]
    assert atp(date(2030, 1, 9)) == atp(date(2041, 10, 3)) == atp(av.today())


def test_simulated_tools_never_touch_the_network(example_env):
    # The conftest guard raises on any non-loopback connection; reaching here
    # after a full flow proves none was attempted.
    srv.search_items("blueberry")
    srv.identify_customer(nrc="999102-2")


def test_unknown_customer_id_still_refused(example_env):
    with pytest.raises(ToolError, match="identify_customer"):
        srv.check_availability_for_customer("CU-NOPE", "nursery", rel_weeks(1, 1, 1))
