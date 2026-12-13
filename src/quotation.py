"""Sales Quotation PREVIEW: what a quotation would look like, never sent to SAP.

Only read methods of the Service Layer client are used (get_business_partner
and get_item); this module never creates, updates or deletes anything. Prices
come from the local price list (src/pricing.py), not from SAP.
"""
from __future__ import annotations

from datetime import date
from typing import Any

from src import availability as av
from src.availability import (AvailabilityError, AvailabilitySettings, Snapshot,
                              check_availability, check_customer_request, week_label)
from src.pricing import PriceList, PricingError, product_name, quote

PREVIEW_STATUS = "PREVIEW - NOT SENT TO SAP"


def normalize_weeks(weeks: list[dict[str, Any]]) -> list[tuple[int, int, float]]:
    """[{year, week, quantity}] -> sorted [(year, week, quantity)], same week added up."""
    if not weeks:
        raise AvailabilityError("Give at least one week")
    if len(weeks) > av.MAX_CUSTOMER_WEEKS:
        raise AvailabilityError(f"At most {av.MAX_CUSTOMER_WEEKS} weeks per quotation")
    merged: dict[tuple[int, int], float] = {}
    for req in weeks:
        try:
            key = (int(req["year"]), int(req["week"]))
            qty = float(req["quantity"])
        except (KeyError, TypeError, ValueError):
            raise AvailabilityError(
                "Each week needs integer `year` and `week` and a numeric `quantity`") from None
        if not 1 <= key[1] <= 53:
            raise AvailabilityError(f"Week {key[1]} out of range (1-53)")
        if qty <= 0:
            raise AvailabilityError("Every `quantity` must be greater than zero")
        merged[key] = merged.get(key, 0.0) + qty
    return [(y, w, q) for (y, w), q in sorted(merged.items())]


def _week_start(year: int, week: int) -> str | None:
    try:
        return date.fromisocalendar(year, week, 1).isoformat()
    except ValueError:  # week 53 in a year that has only 52
        return None


def _availability(snapshot: Snapshot, settings: AvailabilitySettings, stage: str,
                  weeks: list[tuple[int, int, float]], on: date,
                  customer_mode: bool) -> tuple[dict[str, Any], list[str]]:
    requests = [{"year": y, "week": w, "quantity": q} for y, w, q in weeks]
    together = check_customer_request(snapshot, stage, requests)
    if customer_mode:
        # Yes / no only: no quantities, snapshot dates or numeric warnings.
        # Only the requested weeks: never alternative weeks or a "first week".
        warnings = [] if together["available_for_full_request"] else [
            "Not available for what was requested. Offer to have a sales advisor "
            "contact the customer; do not suggest other weeks or quantities."]
        return together, warnings

    rows, warnings = [], []
    for y, w, q in weeks:
        try:
            check = check_availability(snapshot, stage, y, w, q, weeks_ahead=1,
                                       max_age_days=settings.max_age_days, on=on)
        except AvailabilityError as exc:
            rows.append({"week": week_label(y, w), "fits": False, "note": str(exc)})
            continue
        for message in check["warnings"]:
            if message not in warnings:
                warnings.append(message)
        rows.append({k: check[k] for k in (
            "evaluated_week", "available_to_promise", "fits", "first_week_that_fits")}
                    | {"week": week_label(y, w)})
    view = {"weeks": rows,
            "available_for_full_request": together["available_for_full_request"],
            "snapshot_date": snapshot.snapshot_date.isoformat(),
            "source": snapshot.source}
    if not together["available_for_full_request"]:
        warnings.append("The full request does not fit: earlier weeks use up availability "
                        "for the following ones.")
    return view, warnings


def _item_view(price_list: PriceList, stage: str, day: date, item: dict[str, Any],
               item_code: str, customer_mode: bool) -> dict[str, Any]:
    """The product as the customer sees it: the price list's product_name.
    SAP's item code and name are added only outside customer mode."""
    view: dict[str, Any] = {"stage": stage,
                            "product_name": product_name(price_list, stage, day)}
    if not customer_mode:
        view["sap_item_code"] = item.get("ItemCode", item_code)
        view["sap_item_name"] = item.get("ItemName")
    return view


def build_quotation_preview(client: Any, settings: AvailabilitySettings, snapshot: Snapshot,
                            price_list: PriceList, customer: dict[str, Any] | None,
                            stage: str, weeks: list[dict[str, Any]], contract_type: str,
                            on: date | None = None, customer_mode: bool = False,
                            plants_per_year: float | None = None) -> dict[str, Any]:
    """Check the customer and item in SAP (GET only), price the order from the
    price list and check availability. Raises AvailabilityError / PricingError
    for bad input.

    ``customer`` is the result of identify_customer ({"card_code", "name"}) or
    None when the customer has not been identified yet."""
    stage = (stage or "").strip().lower()
    if stage not in av.STAGES:
        raise AvailabilityError(f"Unknown stage {stage!r}: use one of {list(av.STAGES)}")
    day = on or av.today()
    order = normalize_weeks(weeks)
    labels = [(week_label(y, w), q) for y, w, q in order]
    pricing = quote(price_list, stage, contract_type, labels, day, plants_per_year)

    item_code = settings.items.get(stage)
    if not item_code:
        raise AvailabilityError(
            f"No item configured for stage {stage!r}: add it to [availability.items]")

    warnings: list[str] = list(pricing.pop("warnings"))
    customer_view = None
    if customer is None:
        warnings.append("Customer not identified: call identify_customer before a final offer.")
    else:
        bp = client.get_business_partner(customer["card_code"])
        if bp.get("CardType") != "cCustomer":
            raise AvailabilityError("The identified business partner is not a customer")
        if bp.get("Frozen") == "tYES":
            warnings.append("The customer is frozen (inactive) in SAP.")
        customer_view = {"name": bp.get("CardName") or customer.get("name")}

    item = client.get_item(item_code)
    label = "The product" if customer_mode else f"Item {item_code}"
    if item.get("SalesItem") == "tNO":
        warnings.append(f"{label} is not marked as a sales item in SAP.")
    if item.get("Frozen") == "tYES":
        warnings.append(f"{label} is frozen (inactive) in SAP.")

    availability, availability_warnings = _availability(
        snapshot, settings, stage, order, day, customer_mode)
    warnings.extend(availability_warnings)

    lines = [{"week": row["week"], "week_starts": _week_start(y, w),
              "quantity": row["quantity"], "total": row["total"]}
             for row, (y, w, _) in zip(pricing.pop("weeks"), order)]
    return {
        "status": PREVIEW_STATUS,
        "document": "Sales Quotation",
        "customer": customer_view,
        "item": _item_view(price_list, stage, day, item, item_code, customer_mode),
        "contract_type": pricing["contract_type"],
        "pricing": {k: pricing[k] for k in (
            "list_price", "discount_pct", "unit_price", "currency", "price_published",
            "price_date", "volume_basis", "discount_band_contract_type")},
        "lines": lines,
        "total_quantity": pricing["total_quantity"],
        "grand_total": pricing["grand_total"],
        "totals_are": "before tax",
        "availability": availability,
        "warnings": warnings,
    }


__all__ = ["PREVIEW_STATUS", "PricingError", "build_quotation_preview", "normalize_weeks"]
