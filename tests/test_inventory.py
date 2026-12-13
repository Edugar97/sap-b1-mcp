"""Inventory and batch tools over the simulator (invented data in sample_data/)."""
import json
import re
from datetime import date
from pathlib import Path

import pytest

from src import inventory as inv
from src.inventory_fields import (DEFAULT_LABELS, InventoryFields, InventoryFieldsError,
                                  inventory_fields_from_dict, load_inventory_fields,
                                  load_inventory_fields_from_config)
from src.org.config import ELIGIBLE_TOOLS
from src.queries import load_catalog
from src.readonly_tools import build_tools
from src.service_layer import AccessDeniedError, ServiceLayerClient
from src.simulator import SimulatedServiceLayer
from src.simulator.queries import SIMULATED_QUERIES

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "sample_data"
EXAMPLE = DATA / "inventory_fields.example.toml"
TODAY = date(2027, 1, 5)
USER = "tester"


@pytest.fixture(autouse=True)
def frozen_today(monkeypatch):
    monkeypatch.setattr(inv, "today", lambda: TODAY)


@pytest.fixture
def sim():
    return SimulatedServiceLayer(DATA)


@pytest.fixture
def client(sim):
    c = ServiceLayerClient("https://sl.test/b1s/v1", "DB", USER, "pw", transport=sim)
    yield c
    c.close()


@pytest.fixture(scope="module")
def fields():
    return load_inventory_fields(EXAMPLE)


def items_json():
    return {i["ItemCode"]: i for i in json.loads((DATA / "items.json").read_text("utf-8"))}


# -- get_item_inventory --------------------------------------------------------- #
def test_available_value_and_totals(client, fields):
    item = items_json()["SAMPLE-GH-01"]
    cost = item["AvgStdPrice"]
    result = inv.get_item_inventory(client, fields, "SAMPLE-GH-01")
    expected = [w for w in item["ItemWarehouseInfoCollection"]
                if w["InStock"] or w["Committed"] or w["Ordered"]]
    assert len(result["warehouses"]) == len(expected)
    for row, w in zip(result["warehouses"], expected):
        assert row["available"] == w["InStock"] - w["Committed"] + w["Ordered"]
        assert row["average_cost"] == cost
        assert row["value"] == round(w["InStock"] * cost, 2)
    totals = result["totals"]
    assert totals["in_stock"] == item["QuantityOnStock"]
    assert totals["available"] == sum(r["available"] for r in result["warehouses"])
    assert totals["value"] == round(item["QuantityOnStock"] * cost, 2)
    assert result["warehouses_without_stock_omitted"] == 2
    assert result["cost_basis"] == inv.COST_BASIS_ITEM
    assert "warnings" not in result


def test_names_instead_of_codes_and_item_by_name(client, fields):
    result = inv.get_item_inventory(client, fields, "acclimatized BLUEBERRY seedling")
    assert result["item"] == {"code": "SAMPLE-GH-01",
                              "name": "Acclimatized blueberry seedling, greenhouse stage"}
    assert result["item_group"] == "Plants"
    assert result["valuation_method"] == "Moving average"
    assert [w["warehouse"] for w in result["warehouses"]] == ["Greenhouse", "Main store"]
    assert "warehouse_code" not in result["warehouses"][0]
    assert result["user_fields"] == {"Production": {"Stage": "Acclimatization"}}
    assert result["labels"]["in_stock"] == "On hand"
    coded = inv.get_item_inventory(client, fields, "SAMPLE-GH-01", include_codes=True)
    assert coded["warehouses"][0]["warehouse_code"] == "GH"
    assert coded["codes"] == {"item_group": 100, "valuation_method": "bis_MovingAverage"}


def test_ambiguous_or_unknown_item_and_warehouse(client, fields):
    with pytest.raises(inv.InventoryError, match="Several items match.*SAMPLE-GH-01"):
        inv.get_item_inventory(client, fields, "blueberry")
    with pytest.raises(inv.InventoryError, match="No item"):
        inv.get_item_inventory(client, fields, "unobtainium")
    with pytest.raises(inv.InventoryError, match="Unknown warehouse"):
        inv.get_item_inventory(client, fields, "SAMPLE-GH-01", warehouse="Moon base")


def test_one_warehouse_by_name(client, fields):
    result = inv.get_item_inventory(client, fields, "SAMPLE-GH-01", warehouse="main STORE")
    assert [w["warehouse"] for w in result["warehouses"]] == ["Main store"]
    assert result["totals"]["in_stock"] == 1200


def test_names_without_permission_fall_back_to_codes(sim, client, fields):
    sim.denied[USER] = {"Warehouses", "ItemGroups"}
    result = inv.get_item_inventory(client, fields, "SAMPLE-GH-01")
    assert result["item_group"] == "100 (code)"
    assert result["warehouses"][0]["warehouse"] == "GH (code)"
    assert inv.NO_WAREHOUSE_NAMES in result["warnings"]
    assert inv.NO_GROUP_NAMES in result["warnings"]
    assert result["totals"]["value"] is not None          # costs still shown


@pytest.mark.parametrize("mode", ["hidden", "refused"])
def test_user_without_cost_permission_sees_quantities_only(sim, client, fields, mode):
    cost_fields = {"AvgStdPrice", "StandardAveragePrice"}
    if mode == "hidden":
        sim.hidden_fields[USER] = cost_fields
    else:
        sim.denied_fields[USER] = cost_fields
    result = inv.get_item_inventory(client, fields, "SAMPLE-GH-01")
    assert result["warnings"] == [inv.NO_COST_PERMISSION]
    assert all("average_cost" not in w and "value" not in w for w in result["warehouses"])
    assert "value" not in result["totals"] and "cost_basis" not in result
    assert result["totals"]["in_stock"] == 97550
    listing = inv.list_inventory(client, fields)
    assert inv.NO_COST_PERMISSION in listing["warnings"]
    assert all("value" not in r for r in listing["items"])


# Sample warehouse journal of SAMPLE-RGT-01 (valued by batch): total cost of
# every line (TransValue, revaluation included) in MAIN and in COLD.
RGT01_MAIN, RGT01_COLD = 1008 - 336 + 342 - 320 + 10, 8 * 42 + 20 * 40.5 + 6 * 44


def test_item_valued_by_batch_is_valued_with_its_batch_costs(client, fields):
    result = inv.get_item_inventory(client, fields, "SAMPLE-RGT-01")
    assert result["valuation_method"] == "By batch"
    assert result["cost_basis"] == inv.COST_BASIS_BATCH
    rows = {w["warehouse"]: w for w in result["warehouses"]}
    assert list(rows) == ["Main store", "Cold room"]
    assert rows["Main store"]["value"] == RGT01_MAIN
    assert rows["Main store"]["average_cost"] == round(RGT01_MAIN / 17, 6)
    assert rows["Cold room"]["value"] == RGT01_COLD
    assert result["totals"]["value"] == RGT01_MAIN + RGT01_COLD
    assert "warnings" not in result
    one = inv.get_item_inventory(client, fields, "SAMPLE-RGT-01", warehouse="COLD")
    assert one["totals"]["value"] == RGT01_COLD and "warnings" not in one


def cost_query_calls(sim):
    return [p for _, m, p in sim.served if "MCP_INV_BATCH_COST" in p or "MCP_INV_BATCH_MOVES" in p]


@pytest.mark.parametrize("how", ["hidden", "refused", "zero"])
def test_cost_queries_never_run_for_a_user_sap_hides_costs_from(sim, client, fields, how):
    if how == "hidden":
        sim.hidden_fields[USER] = {"AvgStdPrice"}
    elif how == "refused":
        sim.denied_fields[USER] = {"AvgStdPrice"}
    else:   # SAP answers 0 for every moving-average item: treated as hidden
        for i in sim.rows("Items"):
            if i["CostAccountingMethod"] == "bis_MovingAverage":
                i["AvgStdPrice"] = 0.0
    item = inv.get_item_inventory(client, fields, "SAMPLE-RGT-01")
    assert "value" not in item["totals"] and inv.NO_COST_PERMISSION in item["warnings"]
    batches = inv.list_item_batches(client, fields, "SAMPLE-RGT-01")
    assert all("unit_cost" not in b for b in batches["batches"])
    assert inv.NO_COST_PERMISSION in batches["warnings"]
    moves = inv.list_batch_cost_movements(client, fields, date_from="2026-06-01",
                                          date_to="2026-12-31")
    assert moves["movements"] == [] and moves["warnings"] == [inv.NO_COST_PERMISSION_MOVES]
    with pytest.raises(inv.InventoryError, match="costs"):
        inv.run_inventory_query(client, inv.BATCH_COST,
                                {"ItemCode": "%", "Warehouse": "%", "Batch": "%"}, [])
    assert cost_query_calls(sim) == []


def test_cost_permission_is_checked_once_per_session(client, fields, monkeypatch):
    probes = []
    real = client.get_collection

    def counting(entity_set, fields_, **kw):
        if kw.get("filter") == inv.COST_PROBE_FILTER:
            probes.append(entity_set)
        return real(entity_set, fields_, **kw)
    monkeypatch.setattr(client, "get_collection", counting)
    inv.get_item_inventory(client, fields, "SAMPLE-RGT-01")
    inv.list_item_batches(client, fields, "SAMPLE-RGT-01")
    inv.list_inventory(client, fields)
    assert probes == ["Items"]


def test_batch_cost_query_not_registered_or_journal_not_matching_stock(sim, client, fields):
    real = SIMULATED_QUERIES.pop("MCP_INV_BATCH_COST")
    try:
        result = inv.get_item_inventory(client, fields, "SAMPLE-RGT-01")
    finally:
        SIMULATED_QUERIES["MCP_INV_BATCH_COST"] = real
    assert "value" not in result["totals"] or result["totals"]["value"] is None
    assert any(inv.BATCH_COST_NOT_REGISTERED in w for w in result["warnings"])
    # Journal quantity of COLD differs from its stock: COLD has no value.
    for m in sim.table("batch_moves.json"):
        if m["Batch"] == "MED-2612":
            m["InQty"] = 19
    result = inv.get_item_inventory(client, fields, "SAMPLE-RGT-01")
    rows = {w["warehouse"]: w for w in result["warehouses"]}
    assert rows["Main store"]["value"] == RGT01_MAIN and "value" not in rows["Cold room"]
    assert result["totals"]["value"] is None
    assert any("does not match the stock" in w and "Cold room" in w for w in result["warnings"])
    batches = inv.list_item_batches(client, fields, "SAMPLE-RGT-01", warehouse="COLD")
    assert all("unit_cost" not in b for b in batches["batches"])
    assert "value" not in batches["totals"]


def test_cost_per_warehouse_when_sap_keeps_one(sim, client, fields):
    item = next(i for i in sim.rows("Items") if i["ItemCode"] == "SAMPLE-GH-01")
    for w in item["ItemWarehouseInfoCollection"]:
        w["StandardAveragePrice"] = {"GH": 0.2, "MAIN": 0.5}.get(w["WarehouseCode"], 0.0)
    result = inv.get_item_inventory(client, fields, "SAMPLE-GH-01")
    assert result["cost_basis"] == inv.COST_BASIS_WAREHOUSE
    assert [w["value"] for w in result["warehouses"]] == [96350 * 0.2, 1200 * 0.5]


# -- list_inventory ------------------------------------------------------------ #
def test_list_totals_cover_every_item_and_paging(client, fields):
    items = items_json()
    with_stock = [i for i in items.values() if i["QuantityOnStock"]]
    result = inv.list_inventory(client, fields, top=2)
    assert result["count"] == 2 and result["has_more"] is True
    assert result["totals"]["items"] == len(with_stock)
    assert result["totals"]["in_stock"] == sum(i["QuantityOnStock"] for i in with_stock)
    valued = [i for i in with_stock if i["CostAccountingMethod"] != "bis_SNB"]
    # Items valued by batch are included with the value of their batches.
    assert result["totals"]["value"] == round(
        sum(i["QuantityOnStock"] * i["AvgStdPrice"] for i in valued)
        + RGT01_MAIN + RGT01_COLD, 2)
    assert "items_without_value" not in result["totals"] and "warnings" not in result
    everything = inv.list_inventory(client, fields, top=500)
    assert everything["has_more"] is False and everything["count"] == len(with_stock)
    values = [r.get("value") for r in everything["items"]]
    assert values == sorted(values, reverse=True)
    by_code = {r["item"]["code"]: r for r in everything["items"]}
    assert by_code["SAMPLE-RGT-01"]["value"] == RGT01_MAIN + RGT01_COLD
    cold = inv.list_inventory(client, fields, warehouse="COLD")
    assert {r["item"]["code"]: r["value"] for r in cold["items"]} == {
        "SAMPLE-RGT-01": RGT01_COLD, "SAMPLE-RGT-02": 3 * 18.5}


def test_list_order_filters_and_names(client, fields):
    by_quantity = inv.list_inventory(client, fields, order_by="quantity")
    quantities = [r["in_stock"] for r in by_quantity["items"]]
    assert quantities == sorted(quantities, reverse=True)
    by_item = inv.list_inventory(client, fields, order_by="item")
    codes = [r["item"]["code"] for r in by_item["items"]]
    assert codes == sorted(codes)
    reagents = inv.list_inventory(client, fields, item_group="reagents")
    assert {r["item"]["code"] for r in reagents["items"]} == {"SAMPLE-RGT-01", "SAMPLE-RGT-02"}
    assert reagents["filters"]["item_group"] == "Reagents"
    assert {r["item_group"] for r in reagents["items"]} == {"Reagents"}
    all_reagents = inv.list_inventory(client, fields, item_group=102, only_with_stock=False)
    assert "SAMPLE-RGT-03" in {r["item"]["code"] for r in all_reagents["items"]}
    found = inv.list_inventory(client, fields, search="RASPBERRY")
    assert [r["item"]["code"] for r in found["items"]] == ["SAMPLE-LAB-02"]
    cold = inv.list_inventory(client, fields, warehouse="cold room")
    assert cold["filters"]["warehouse"] == "Cold room"
    assert {r["item"]["code"]: r["in_stock"] for r in cold["items"]} == {
        "SAMPLE-RGT-01": 34, "SAMPLE-RGT-02": 3}
    with pytest.raises(inv.InventoryError, match="order_by"):
        inv.list_inventory(client, fields, order_by="price")


# -- batches -------------------------------------------------------------------- #
def test_batches_of_an_item_valued_by_batch(client, fields):
    result = inv.list_item_batches(client, fields, "culture medium")
    rows = result["batches"]
    assert [(r["batch"], r["warehouse"]) for r in rows] == [
        ("MED-2508", "Main store"), ("MED-2611", "Cold room"), ("MED-2611", "Main store"),
        ("LOT-100", "Cold room"), ("MED-2612", "Cold room")]       # by expiration
    main = rows[2]
    assert (main["quantity"], main["committed"], main["available"]) == (12, 2, 10)
    assert main["status"] == "Released" and rows[0]["status"] == "Locked"
    assert main["expiration_date"] == "2027-01-20" and main["days_to_expiration"] == 15
    assert rows[0]["days_to_expiration"] == -16
    assert main["attribute_1"] == "SUP-A-7781"
    assert main["user_fields"] == {"Quality": {"QC result": "Approved"}}
    assert rows[4]["user_fields"]["Unclassified"] == {"U_Supplier": "Lab Supply Co"}
    # Valued by batch: unit cost of the warehouse = total cost / total
    # quantity of its journal; each batch = its quantity x that cost.
    main, cold = RGT01_MAIN / 17, RGT01_COLD / 34
    assert [(r["batch"], r["warehouse"], r["unit_cost"], r["value"]) for r in rows] == [
        ("MED-2508", "Main store", round(main, 6), round(5 * main, 2)),
        ("MED-2611", "Cold room", round(cold, 6), round(8 * cold, 2)),
        ("MED-2611", "Main store", round(main, 6), round(12 * main, 2)),
        ("LOT-100", "Cold room", round(cold, 6), round(6 * cold, 2)),
        ("MED-2612", "Cold room", round(cold, 6), round(20 * cold, 2))]
    assert result["cost_basis"] == inv.BATCH_COST_BASIS_SNB
    assert "warnings" not in result
    assert result["totals"] == {"batches": 4, "quantity": 51, "committed": 2, "available": 49,
                                "value": RGT01_MAIN + RGT01_COLD}
    assert result["stock_check"] == {"batch_quantity": 51, "item_stock": 51, "matches": True}
    assert result["labels"]["attribute_1"] == "Supplier batch"


def test_batches_of_a_moving_average_item_use_the_warehouse_cost(client, fields):
    cost = items_json()["SAMPLE-RGT-02"]["AvgStdPrice"]
    result = inv.list_item_batches(client, fields, "SAMPLE-RGT-02")
    assert result["cost_basis"] == inv.BATCH_COST_BASIS
    assert all(r["unit_cost"] == cost and r["value"] == round(r["quantity"] * cost, 2)
               for r in result["batches"])
    assert result["totals"]["value"] == round(19 * cost, 2)
    assert {r["status"] for r in result["batches"]} == {"Released", "Not accessible"}
    one = inv.list_item_batches(client, fields, "SAMPLE-RGT-02", warehouse="COLD")
    assert [(r["batch"], r["quantity"]) for r in one["batches"]] == [("HRM-002", 3)]
    assert one["stock_check"]["matches"] is True


def test_batch_rows_without_stock_only_on_request(client, fields):
    assert inv.list_item_batches(client, fields, "SAMPLE-RGT-03")["batches"] == []
    rows = inv.list_item_batches(client, fields, "SAMPLE-RGT-03",
                                 only_with_stock=False)["batches"]
    assert [(r["batch"], r["quantity"]) for r in rows] == [("AGR-001", 0)]


def test_item_without_batches(client, fields):
    result = inv.list_item_batches(client, fields, "SAMPLE-GH-01")
    assert result["batches"] == [] and "not managed by batches" in result["note"]


def test_find_batch_in_several_warehouses_and_items(client, fields):
    result = inv.find_batch(client, fields, "MED-2611")
    (batch,) = result["items"]
    assert batch["item"]["name"] == "Culture medium powder 1 kg"
    assert {w["warehouse"]: w["quantity"] for w in batch["warehouses"]} == {
        "Main store": 12, "Cold room": 8}
    assert batch["total_quantity"] == 20
    shared = inv.find_batch(client, fields, "LOT-100")
    assert [b["item"]["code"] for b in shared["items"]] == ["SAMPLE-RGT-01", "SAMPLE-RGT-02"]
    empty = inv.find_batch(client, fields, "AGR-001")["items"][0]
    assert empty["warehouses"] == [] and empty["note"]
    with pytest.raises(inv.InventoryError, match="No batch"):
        inv.find_batch(client, fields, "NOPE-1")


def test_expiring_batches_in_range_ordered(client, fields):
    result = inv.list_expiring_batches(client, fields, days=30)
    assert (result["date_from"], result["date_to"]) == ("2027-01-05", "2027-02-04")
    assert [(b["batch"], b["warehouse"]) for b in result["batches"]] == [
        ("MED-2611", "Cold room"), ("MED-2611", "Main store"), ("HRM-001", "Main store")]
    assert result["totals"] == {"batches": 2, "items": 2, "quantity": 25}
    dates = [b["expiration_date"] for b in result["batches"]]
    assert dates == sorted(dates)
    # Expired batches with a past date_from; batches without stock never appear.
    past = inv.list_expiring_batches(client, fields, date_from="2026-12-01",
                                     date_to="2027-02-28")
    names = [b["batch"] for b in past["batches"]]
    assert names[0] == "MED-2508" and past["batches"][0]["days_to_expiration"] == -16
    assert "AGR-001" not in names and "MED-2612" not in names
    only = inv.list_expiring_batches(client, fields, days=60, warehouse="Main store",
                                     item="SAMPLE-RGT-01")
    assert [(b["batch"], b["warehouse"]) for b in only["batches"]] == [("MED-2611",
                                                                         "Main store")]
    paged = inv.list_expiring_batches(client, fields, days=60, top=1)
    assert paged["count"] == 1 and paged["has_more"] is True


def test_expiring_batches_validates_dates(client, fields):
    with pytest.raises(inv.InventoryError, match="YYYY-MM-DD"):
        inv.list_expiring_batches(client, fields, date_from="05/01/2027")
    with pytest.raises(inv.InventoryError, match="before"):
        inv.list_expiring_batches(client, fields, date_from="2027-02-01", date_to="2027-01-01")
    with pytest.raises(inv.InventoryError, match="days"):
        inv.list_expiring_batches(client, fields, days=0)


def test_batch_tools_need_the_batch_permission(sim, client, fields):
    sim.denied[USER] = {"BatchNumberDetails"}
    for call in (lambda: inv.list_item_batches(client, fields, "SAMPLE-RGT-02"),
                 lambda: inv.find_batch(client, fields, "LOT-100"),
                 lambda: inv.list_expiring_batches(client, fields)):
        with pytest.raises(AccessDeniedError):
            call()
    assert not any("SQLQueries" in path for _, _, path in sim.served)   # no SQL ran


# -- batch cost movements --------------------------------------------------------- #
def test_batch_cost_movements_value_each_batch_not_the_line(client, fields):
    result = inv.list_batch_cost_movements(client, fields, date_from="2026-06-01",
                                           date_to="2026-12-31", item="SAMPLE-RGT-01")
    issue = [m for m in result["movements"] if m["date"] == "2026-12-15"]
    # One line issued two batches (line value -320, unit cost 40): each batch
    # row is its own quantity x 40, not -320 repeated.
    assert [(m["batch"], m["quantity"], m["value"]) for m in issue] == [
        ("MED-2508", -4, -160.0), ("MED-2611", -4, -160.0)]
    assert issue[0]["transaction"] == "Goods issue"
    assert issue[0]["production_order"] == 5001
    reval = [m for m in result["movements"] if m["batch"] is None]
    assert [(m["transaction"], m["value"]) for m in reval] == [("Inventory revaluation", 10.0)]
    totals = {t["warehouse"]: t for t in result["totals"]["by_item_and_warehouse"]}
    assert totals["Main store"] == {
        "item": {"code": "SAMPLE-RGT-01", "name": "Culture medium powder 1 kg"},
        "warehouse": "Main store", "quantity_in": 33, "quantity_out": 16, "net_quantity": 17,
        "value": 1008 - 336 + 342 - 160 - 160 + 10, "movements": 6}
    assert totals["Cold room"]["value"] == RGT01_COLD
    assert totals["Cold room"]["net_quantity"] == 34
    assert result["labels"]["transaction"] == "Transaction type"


def test_batch_cost_movements_filters_paging_and_range(client, fields):
    one = inv.list_batch_cost_movements(client, fields, date_from="2026-06-01",
                                        date_to="2026-12-31", batch="MED-2611",
                                        warehouse="Cold room")
    assert [(m["batch"], m["warehouse"], m["quantity"]) for m in one["movements"]] == [
        ("MED-2611", "Cold room", 8)]
    every = inv.list_batch_cost_movements(client, fields, date_from="2026-06-01",
                                          date_to="2026-12-31", top=3)
    assert every["count"] == 3 and every["has_more"] is True
    assert every["totals"]["movements"] == 16
    assert {t["item"]["code"] for t in every["totals"]["by_item_and_warehouse"]} == {
        "SAMPLE-RGT-01", "SAMPLE-RGT-02", "SAMPLE-RGT-03"}
    with pytest.raises(inv.InventoryError, match="longer than 366"):
        inv.list_batch_cost_movements(client, fields, date_from="2025-01-01",
                                      date_to="2026-12-31")
    short = InventoryFields(max_movement_days=30)
    with pytest.raises(inv.InventoryError, match="longer than 30"):
        inv.list_batch_cost_movements(client, short, date_from="2026-11-01",
                                      date_to="2026-12-31")
    with pytest.raises(inv.InventoryError, match="before"):
        inv.list_batch_cost_movements(client, fields, date_from="2026-12-31",
                                      date_to="2026-12-01")


# -- stored queries and costs --------------------------------------------------- #
COST_COLUMN = re.compile(r"price|cost|value|balance|calc|avg", re.IGNORECASE)


def test_only_the_cost_queries_have_cost_columns():
    catalog = load_catalog(ROOT / "queries" / "catalog.toml")
    assert inv.COST_QUERIES == {"MCP_INV_BATCH_COST", "MCP_INV_BATCH_MOVES"}
    for code in inv.INVENTORY_QUERIES:
        assert bool(COST_COLUMN.search(catalog[code].sql)) == (code in inv.COST_QUERIES), code
        assert code in SIMULATED_QUERIES


def test_tool_answers_never_take_cost_from_stored_queries(sim, client, fields):
    # Even if a stored query returned a cost column, the tools ignore it.
    real = SIMULATED_QUERIES["MCP_INV_BATCH_BY_ITEM"]
    SIMULATED_QUERIES["MCP_INV_BATCH_BY_ITEM"] = lambda s, **kw: [
        dict(r, CostTotal=999.0) for r in real(s, **kw)]
    try:
        result = inv.list_item_batches(client, fields, "SAMPLE-RGT-01")
    finally:
        SIMULATED_QUERIES["MCP_INV_BATCH_BY_ITEM"] = real
    assert "999" not in json.dumps(result)


def test_only_inventory_queries_can_run(client):
    with pytest.raises(inv.InventoryError, match="not an inventory query"):
        inv.run_inventory_query(client, "MCP_SO_OPEN_BY_DUE_MONTH", {}, [])


# -- dictionary ----------------------------------------------------------------- #
def test_dictionary_ignores_fields_missing_from_the_database(client, fields):
    assert "U_NotInDatabase" in fields.tables["item"].fields
    result = inv.get_item_inventory(client, fields, "SAMPLE-RGT-02")
    shown = json.dumps(result["user_fields"], ensure_ascii=False)
    assert "Field that does not exist" not in shown
    assert result["user_fields"]["Storage"] == {"Shelf life (days)": 180,
                                                "Hazardous material": "Yes"}


def test_dictionary_defaults_and_validation(tmp_path):
    empty = InventoryFields()
    assert empty.label("expiration_date") == DEFAULT_LABELS["expiration_date"]
    assert empty.value("batch_status", "bdsStatus_Locked") == "Locked"
    assert empty.value("batch_status", "bdsStatus_New") == "bdsStatus_New"
    base = {"groups": {"g": "G"}}
    for bad, message in (
            ({"field": [{"table": "order", "name": "U_X", "kind": "text", "group": "g"}]},
             "table must be one of"),
            ({"field": [{"table": "item", "name": "U_X", "kind": "rating", "group": "g"}]},
             "kind must be one of"),
            ({"field": [{"table": "batch", "name": "X", "kind": "text", "group": "g"}]},
             "user field"),
            ({"field": [{"table": "item", "name": "U_X", "kind": "choice", "group": "g"}]},
             "needs values")):
        with pytest.raises(InventoryFieldsError, match=message):
            inventory_fields_from_dict({**base, **bad})
    config = tmp_path / "config.toml"
    config.write_text("[service_layer]\nmode = \"simulated\"\n", encoding="utf-8")
    assert load_inventory_fields_from_config(config, ROOT).tables == {}
    config.write_text(f"[inventory]\ninventory_fields_file = '{EXAMPLE.as_posix()}'\n",
                      encoding="utf-8")
    loaded = load_inventory_fields_from_config(config, ROOT)
    assert loaded.label("value") == "Inventory value"
    assert loaded.max_movement_days == 366
    config.write_text(f"[inventory]\ninventory_fields_file = '{EXAMPLE.as_posix()}'\n"
                      "max_movement_days = 90\n", encoding="utf-8")
    assert load_inventory_fields_from_config(config, ROOT).max_movement_days == 90
    for bad in ("0", "5000", "'90'"):
        config.write_text(f"[inventory]\nmax_movement_days = {bad}\n", encoding="utf-8")
        with pytest.raises(InventoryFieldsError, match="max_movement_days"):
            load_inventory_fields_from_config(config, ROOT)


# -- tools ---------------------------------------------------------------------- #
def test_inventory_tools_are_shared_and_eligible_in_org_mode(client, fields):
    names = ("get_item_inventory", "list_inventory", "list_item_batches", "find_batch",
             "list_expiring_batches", "list_batch_cost_movements")
    calls = []

    def run(name, params, action):
        calls.append(name)
        return action(client)
    tools = build_tools(run, inventory_fields=lambda: fields)
    assert all(n in tools and n in ELIGIBLE_TOOLS for n in names)
    assert "run_approved_query" not in ELIGIBLE_TOOLS
    assert tools["find_batch"]("LOT-100")["count"] == 2
    assert calls == ["find_batch"]
