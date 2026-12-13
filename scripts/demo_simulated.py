"""Demo of the MCP tools in SIMULATED mode: no SAP, no network, invented data.

    .venv\\Scripts\\python scripts\\demo_simulated.py

It uses config.example.toml (mode = "simulated", data in sample_data/) and
calls the same functions the MCP server exposes, printing each result. The
local demo state (demo_state/: reservations and usage counters) is cleared at
the start so every run behaves the same.
"""
from __future__ import annotations

import json
import os
from datetime import date, timedelta
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ["SAP_B1_MCP_CONFIG"] = str(ROOT / "config.example.toml")

from src import server as srv  # noqa: E402  (reads the config above)
from mcp.server.mcpserver.exceptions import ToolError  # noqa: E402


def show(title: str, call, *args, **kwargs) -> object:
    print(f"\n=== {title} ===")
    try:
        result = call(*args, **kwargs)
    except ToolError as exc:
        print(f"ToolError: {exc}")
        return None
    print(json.dumps(result, indent=2, ensure_ascii=False))
    return result


def week_from_now(offset: int) -> tuple[int, int]:
    """ISO (year, week) ``offset`` weeks after the current week."""
    iso = (date.today() + timedelta(weeks=offset)).isocalendar()
    return iso.year, iso.week


def weeks(first: int, last: int, quantity: int) -> list[dict]:
    """Deliveries from ``first`` to ``last`` weeks after the current week."""
    return [dict(zip(("year", "week"), week_from_now(o)), quantity=quantity)
            for o in range(first, last + 1)]


def main() -> None:
    shutil.rmtree(ROOT / "demo_state", ignore_errors=True)

    print("Internal (staff) tools")
    show("search_items('blueberry')", srv.search_items, "blueberry")
    show("get_item_inventory('SAMPLE-NUR-01')", srv.get_item_inventory, "SAMPLE-NUR-01")
    show("list_open_sales_orders (3 most urgent)", srv.list_open_sales_orders,
         order_by="due_date", max_results=3)
    show("get_sales_order(doc_num=1003)", srv.get_sales_order, doc_num=1003)
    show("list_recent_activities(top=2)", srv.list_recent_activities, top=2)
    show("run_approved_query MCP_SO_OPEN_BY_DUE_MONTH", srv.run_approved_query,
         "MCP_SO_OPEN_BY_DUE_MONTH", {"FromDate": "20260101", "ToDate": "20271231"})
    show("check_plant_availability: nursery, 40,000 plants in 8 weeks",
         srv.check_plant_availability, "nursery", *week_from_now(8), quantity=40000,
         weeks_ahead=3)

    print("\nCustomer flow (staff view: config.example.toml has customer_mode = false;"
          " with true the preview shows availability only as yes / no)")
    show("identify_customer(name='Luna')  -> two customers share the word",
         srv.identify_customer, name="Luna")
    show("identify_customer(name='Colibrí Índigo')  -> long cooperative name",
         srv.identify_customer, name="Colibrí Índigo")
    customer = show("identify_customer(nrc='9991022')  -> NRC without hyphen",
                    srv.identify_customer, nrc="9991022")
    customer_id = customer["customer_id"]
    show("check_availability_for_customer: 4,000 nursery plants/week, weeks +6..+11",
         srv.check_availability_for_customer, customer_id, "nursery", weeks(6, 11, 4000))
    preview = show("preview_sales_quotation (eventual)", srv.preview_sales_quotation,
                   "nursery", weeks(6, 11, 4000), "eventual", customer_id=customer_id)
    if preview and preview.get("quotation_preview_id"):
        show("reserve_demo_availability (customer accepted)", srv.reserve_demo_availability,
             preview["quotation_preview_id"])
    show("check_availability_for_customer: 30,000/week, weeks +10..+19 -> not available",
         srv.check_availability_for_customer, customer_id, "nursery", weeks(10, 19, 30000))
    show("third check in this session -> contact_sales",
         srv.check_availability_for_customer, customer_id, "nursery", weeks(20, 21, 4000))


if __name__ == "__main__":
    main()
