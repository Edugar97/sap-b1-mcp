"""Price list loading and calculation. Invented data only (see fixtures)."""
from datetime import date
from pathlib import Path

import pytest

import src.server as srv
from src.pricing import PricingError, load_price_list, load_pricing_path, quote

FIXTURE = Path(__file__).parent / "fixtures" / "price_list_sample.xlsx"
ON = date(2030, 3, 6)   # nursery list price 5.00 (2030-03-01 publication)


@pytest.fixture(scope="module")
def prices():
    return load_price_list(FIXTURE)


def one(prices, qty, contract="eventual", on=ON, stage="nursery", **kw):
    return quote(prices, stage, contract, [("2030-W11", qty)], on, **kw)


def test_loads_only_the_three_sheets(prices):
    assert len(prices.list_prices) == 6 and len(prices.bands) == 8
    assert prices.eventual_to_annual_threshold == 100000 and prices.currency == "USD"


def test_unit_price_and_totals_not_rounded(prices):
    r = one(prices, 3)
    assert (r["list_price"], r["discount_pct"], r["unit_price"]) == (5, 2, 4.9)
    assert r["weeks"][0]["total"] == r["grand_total"] == 14.7
    r = quote(prices, "lab", "eventual", [("2030-W11", 1)], ON)
    assert r["unit_price"] == 1.225          # 1.25 x 0.98, kept exact


@pytest.mark.parametrize("qty,pct", [(20000, 2), (20001, 4), (50000, 4), (50001, 6)])
def test_band_edges(prices, qty, pct):
    assert one(prices, qty)["discount_pct"] == pct


def test_eventual_total_of_all_weeks_sets_the_band(prices):
    r = quote(prices, "nursery", "eventual",
              [("2030-W11", 10000), ("2030-W12", 10000), ("2030-W13", 1)], ON)
    assert r["discount_pct"] == 4 and r["total_quantity"] == 20001


def test_eventual_threshold_switches_to_1_year(prices):
    at = one(prices, 100000)
    above = one(prices, 100001)
    assert (at["discount_band_contract_type"], at["discount_pct"]) == ("eventual", 6)
    assert (above["discount_band_contract_type"], above["discount_pct"]) == ("1_year", 12)
    assert any("1_year" in w for w in above["warnings"])


def test_open_ended_band(prices):
    assert one(prices, 10_000_000, "1_year")["discount_pct"] == 15
    assert one(prices, 10_000_000, "5_years")["discount_pct"] == 25


def test_contracts_use_plants_per_year(prices):
    weeks = [(f"W{i}", 2000) for i in range(104)]       # 208,000 over two years
    r = quote(prices, "nursery", "5_years", weeks, ON)
    assert r["discount_pct"] == 20                        # 104,000 per year
    assert "2 years" in r["volume_basis"]
    r = quote(prices, "nursery", "5_years", weeks, ON, plants_per_year=250000)
    assert r["discount_pct"] == 25


def test_month_without_new_publication_uses_the_latest(prices):
    r = one(prices, 10, on=date(2030, 5, 20))
    assert (r["list_price"], r["price_published"]) == (5, "2030-03-01")
    r = one(prices, 10, on=date(2030, 2, 28))
    assert (r["list_price"], r["price_published"]) == (4, "2030-01-01")


def test_date_before_first_publication_has_no_price(prices):
    r = one(prices, 10, on=date(2029, 12, 31))
    assert r["list_price"] is None and r["unit_price"] is None and r["grand_total"] is None
    assert any("No list price" in w for w in r["warnings"])


def test_only_the_applied_band_returned(prices):
    text = repr(one(prices, 1500))
    for other in ("0.04", "0.06", "0.1", "0.12", "0.15", "0.2", "0.25", "20001", "100001"):
        assert other not in text
    assert "min_qty" not in text and "max_qty" not in text


def test_invalid_contract_type(prices):
    with pytest.raises(PricingError, match="contract_type"):
        one(prices, 1, "2_years")


def test_pricing_path_from_config(tmp_path):
    cfg = tmp_path / "c.toml"
    cfg.write_text('[pricing]\nprice_list_path = "data/x.xlsx"\n', encoding="utf-8")
    assert load_pricing_path(cfg, tmp_path) == tmp_path / "data" / "x.xlsx"
    cfg.write_text("[service_layer]\n", encoding="utf-8")
    with pytest.raises(PricingError, match=r"\[pricing\]"):
        load_pricing_path(cfg, tmp_path)
    assert load_pricing_path(Path(srv.ROOT, "config.example.toml"), srv.ROOT).name


def test_missing_file_and_missing_sheet(tmp_path):
    with pytest.raises(PricingError, match="not found"):
        load_price_list(tmp_path / "nope.xlsx")
    import openpyxl
    wb = openpyxl.Workbook()
    wb.active.title = "list_prices"
    path = tmp_path / "bad.xlsx"
    wb.save(path)
    with pytest.raises(PricingError):
        load_price_list(path)


def test_product_name_per_stage_and_before_first_publication(prices):
    from src.pricing import product_name
    assert product_name(prices, "nursery", ON) == "Demo plant"
    assert product_name(prices, "lab", date(2029, 1, 1)) == "Demo plantlet"
    assert product_name(prices, "orchard", ON) is None
