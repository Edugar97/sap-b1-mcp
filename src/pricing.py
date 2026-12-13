"""Plant prices from a local price-list workbook (.xlsx), never from SAP.

The workbook has three sheets that are read (any other sheet is ignored):

- ``list_prices``: valid_from, stage, product_name, list_price_usd. One block of
  rows per publication; the price used is the row of the stage with the latest
  ``valid_from`` that is on or before the quotation date.
- ``discount_bands``: contract_type, min_qty, max_qty, discount_pct. An empty
  ``max_qty`` means no upper limit.
- ``rules``: key, value, note. Only ``eventual_to_annual_threshold`` (and
  optionally ``currency``) are used.

Unit price = list price x (1 - discount_pct), not rounded. Only the band that
applies is ever returned, never the whole band table.
"""
from __future__ import annotations

import math
import tomllib
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

CONTRACT_TYPES = ("eventual", "1_year", "5_years")
WEEKS_PER_YEAR = 52


class PricingError(ValueError):
    """Missing or invalid price-list configuration or data."""


@dataclass(frozen=True)
class ListPrice:
    valid_from: date
    stage: str
    price: Decimal
    product_name: str = ""


@dataclass(frozen=True)
class Band:
    contract_type: str
    min_qty: Decimal
    max_qty: Decimal | None   # None: no upper limit
    discount_pct: Decimal


@dataclass(frozen=True)
class PriceList:
    list_prices: tuple[ListPrice, ...]
    bands: tuple[Band, ...]
    eventual_to_annual_threshold: Decimal
    currency: str = "USD"


# --------------------------------------------------------------------------- #
# Configuration and loading
# --------------------------------------------------------------------------- #
def load_pricing_path(config_path: str | Path, root: str | Path) -> Path:
    """Path of the price-list workbook from the ``[pricing]`` section."""
    with open(config_path, "rb") as fh:
        section = tomllib.load(fh).get("pricing")
    if not section or not section.get("price_list_path"):
        raise PricingError(
            f"No [pricing] price_list_path in {config_path}: see config.example.toml")
    path = Path(section["price_list_path"])
    return path if path.is_absolute() else Path(root) / path


def _decimal(value: Any, what: str) -> Decimal:
    if isinstance(value, bool) or value is None or str(value).strip() == "":
        raise PricingError(f"{what}: a number is required")
    try:
        # str() first so 0.85 stays 0.85 instead of its binary expansion.
        return Decimal(str(value).strip())
    except ArithmeticError:
        raise PricingError(f"{what}: {value!r} is not a number") from None


def _date(value: Any, what: str) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value).strip()[:10])
    except ValueError:
        raise PricingError(f"{what}: {value!r} is not a date") from None


def _rows(workbook: Any, sheet: str, required: tuple[str, ...]) -> list[dict[str, Any]]:
    """Non-empty rows of ``sheet`` as dicts keyed by the (lower-case) header."""
    if sheet not in workbook.sheetnames:
        raise PricingError(f"Price list has no sheet {sheet!r}")
    rows = workbook[sheet].iter_rows(values_only=True)
    header = [str(h).strip().lower() if h is not None else "" for h in next(rows, ())]
    missing = [c for c in required if c not in header]
    if missing:
        raise PricingError(f"Sheet {sheet!r} is missing column(s) {missing}")
    out = []
    for row in rows:
        if all(v is None or str(v).strip() == "" for v in row):
            continue
        out.append(dict(zip(header, row)))
    return out


def load_price_list(path: str | Path) -> PriceList:
    """Read the workbook (values only, formulas already calculated by Excel)."""
    import openpyxl  # imported here so the rest of the server works without it

    path = Path(path)
    if not path.is_file():
        raise PricingError(f"Price list file not found: {path}")
    workbook = openpyxl.load_workbook(path, read_only=True, data_only=True)
    try:
        prices = []
        for i, r in enumerate(_rows(workbook, "list_prices",
                                    ("valid_from", "stage", "product_name",
                                     "list_price_usd")), start=2):
            prices.append(ListPrice(
                _date(r["valid_from"], f"list_prices row {i} valid_from"),
                str(r["stage"] or "").strip().lower(),
                _decimal(r["list_price_usd"], f"list_prices row {i} list_price_usd"),
                str(r["product_name"] or "").strip()))

        bands = []
        for i, r in enumerate(_rows(workbook, "discount_bands",
                                    ("contract_type", "min_qty", "max_qty", "discount_pct")),
                              start=2):
            contract = str(r["contract_type"] or "").strip().lower()
            if contract not in CONTRACT_TYPES:
                raise PricingError(f"discount_bands row {i}: unknown contract_type {contract!r}")
            max_qty = r["max_qty"]
            bands.append(Band(
                contract,
                _decimal(r["min_qty"], f"discount_bands row {i} min_qty"),
                None if max_qty is None or str(max_qty).strip() == ""
                else _decimal(max_qty, f"discount_bands row {i} max_qty"),
                _decimal(r["discount_pct"], f"discount_bands row {i} discount_pct")))

        rules = {str(r["key"]).strip(): r["value"]
                 for r in _rows(workbook, "rules", ("key", "value")) if r["key"] is not None}
    finally:
        workbook.close()

    if "eventual_to_annual_threshold" not in rules:
        raise PricingError("Sheet 'rules' has no eventual_to_annual_threshold")
    return PriceList(
        tuple(prices), tuple(bands),
        _decimal(rules["eventual_to_annual_threshold"], "rules eventual_to_annual_threshold"),
        str(rules.get("currency") or "USD").strip())


# --------------------------------------------------------------------------- #
# Calculation
# --------------------------------------------------------------------------- #
def list_price_for(price_list: PriceList, stage: str, on: date) -> ListPrice | None:
    """The stage's row with the latest valid_from on or before ``on``."""
    candidates = [p for p in price_list.list_prices if p.stage == stage and p.valid_from <= on]
    return max(candidates, key=lambda p: p.valid_from) if candidates else None


def product_name(price_list: PriceList, stage: str, on: date) -> str | None:
    """Customer-facing product name of a stage: product_name of the price row in
    force on ``on`` (or, before the first publication, of the earliest row).
    None when the price list has no name for the stage."""
    stage = (stage or "").strip().lower()
    row = list_price_for(price_list, stage, on)
    if row is None or not row.product_name:
        named = sorted((p for p in price_list.list_prices
                        if p.stage == stage and p.product_name), key=lambda p: p.valid_from)
        row = named[0] if named else None
    return row.product_name if row else None


def band_for(price_list: PriceList, contract_type: str, quantity: Decimal) -> Band | None:
    """The band whose range holds ``quantity``.

    The band with the highest ``min_qty`` not above the quantity is taken, so a
    fractional quantity between two integer bands (e.g. 20000.5) stays in the
    lower one. None when the quantity is below every band or above the
    ``max_qty`` of the highest one.
    """
    candidates = [b for b in price_list.bands
                  if b.contract_type == contract_type and b.min_qty <= quantity]
    if not candidates:
        return None
    band = max(candidates, key=lambda b: b.min_qty)
    if band.max_qty is not None and quantity > band.max_qty:
        higher = [b for b in price_list.bands
                  if b.contract_type == contract_type and b.min_qty > band.min_qty]
        if not higher:
            return None
    return band


def _num(value: Decimal) -> int | float:
    return int(value) if value == value.to_integral_value() else float(value)


def quote(price_list: PriceList, stage: str, contract_type: str,
          weeks: list[tuple[str, float]], on: date,
          plants_per_year: float | None = None) -> dict[str, Any]:
    """Price an order of ``weeks`` = [(week label, quantity), ...] chronologically.

    Volume for the discount band: ``eventual`` uses the total plants of the
    order; ``1_year`` / ``5_years`` use plants per year (``plants_per_year`` if
    given, else the order total divided by the number of years its delivery
    weeks cover: ceil(weeks / 52), at least one). An eventual order above ``eventual_to_annual_threshold`` is
    priced with the 1_year bands.
    """
    stage = (stage or "").strip().lower()
    contract_type = (contract_type or "").strip().lower()
    if contract_type not in CONTRACT_TYPES:
        raise PricingError(f"Unknown contract_type {contract_type!r}: use one of "
                           f"{list(CONTRACT_TYPES)}")
    if not weeks:
        raise PricingError("Give at least one week")
    quantities = [(label, _decimal(qty, f"quantity for {label}")) for label, qty in weeks]
    total_qty = sum((q for _, q in quantities), Decimal(0))
    warnings: list[str] = []

    if contract_type == "eventual":
        volume, basis = total_qty, "total plants in the order"
    elif plants_per_year is not None:
        volume, basis = _decimal(plants_per_year, "plants_per_year"), "plants per year (given)"
    else:
        years = max(1, math.ceil(len(quantities) / WEEKS_PER_YEAR))
        volume = total_qty / years
        basis = ("plants per year (order total)" if years == 1
                 else f"plants per year (order total / {years} years)")
    if volume <= 0:
        raise PricingError("The volume for the discount band must be greater than zero")

    bands_used = contract_type
    if contract_type == "eventual" and volume > price_list.eventual_to_annual_threshold:
        bands_used = "1_year"
        warnings.append("Eventual order above the annual threshold: priced with the "
                        "1_year discount band.")

    listed = list_price_for(price_list, stage, on)
    band = band_for(price_list, bands_used, volume)
    result: dict[str, Any] = {
        "contract_type": contract_type,
        "discount_band_contract_type": bands_used,
        "volume_basis": basis,
        "currency": price_list.currency,
        "price_date": on.isoformat(),
        "list_price": None,
        "price_published": None,
        "discount_pct": None,
        "unit_price": None,
        "weeks": [{"week": label, "quantity": _num(q), "total": None}
                  for label, q in quantities],
        "total_quantity": _num(total_qty),
        "grand_total": None,
        "warnings": warnings,
    }
    if listed is None:
        warnings.append(f"No list price published for stage {stage!r} on or before "
                        f"{on.isoformat()}; totals not calculated.")
        return result
    result["list_price"] = _num(listed.price)
    result["price_published"] = listed.valid_from.isoformat()
    if band is None:
        warnings.append("No discount band applies to this volume; totals not calculated.")
        return result

    unit = listed.price * (1 - band.discount_pct)
    result["discount_pct"] = _num(band.discount_pct * 100)
    result["unit_price"] = _num(unit)
    for row, (_, q) in zip(result["weeks"], quantities):
        row["total"] = _num(q * unit)
    result["grand_total"] = _num(total_qty * unit)
    return result
