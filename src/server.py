"""MCP server exposing read-only SAP Business One queries to Claude.

Run directly (stdio transport):
    python src/server.py

Every tool here is read-only: nothing in this module creates, updates or deletes
data in SAP. The client refuses every non-GET request except POST to the List
action of an approved MCP_ stored query (see src/queries.py). Registering those
queries is done by hand with scripts/register_queries.py, never from here.
"""
from __future__ import annotations

import atexit
import functools
import logging
import os
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Literal, TypedDict

# Allow `python src/server.py` as well as `python -m src.server`.
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mcp.server.mcpserver import MCPServer  # noqa: E402
from mcp.server.mcpserver.exceptions import ToolError  # noqa: E402
from mcp.types import ToolAnnotations  # noqa: E402

from src.availability import (AvailabilityError, AvailabilitySettings,  # noqa: E402
                              Snapshot, build_provider, check_availability,
                              check_customer_request, load_availability_settings,
                              week_label)
from src.reservations import ReservationStore, apply_reservations  # noqa: E402
from src.client_factory import build_client  # noqa: E402
from src.config import load_config, load_settings  # noqa: E402
from src.customers import (NEEDS_NRC, CustomerConfigError, load_nrc_field,  # noqa: E402
                           match_by_name, match_by_nrc, search_word)
from src import availability as av  # noqa: E402  (av.today() so tests can freeze it)
from src.pricing import (PriceList, PricingError, load_price_list,  # noqa: E402
                         load_pricing_path, product_name)
from src.usage import DailyUsage, UsageError  # noqa: E402
from src.queries import QueryCatalogError, build_param_list, load_catalog  # noqa: E402
from src.quotation import build_quotation_preview  # noqa: E402
from src.activity_fields import (ActivityFields,  # noqa: E402
                                 load_activity_fields_from_config)
from src.inventory_fields import (InventoryFields,  # noqa: E402
                                  load_inventory_fields_from_config)
from src.bonus_rules import BonusRules, load_bonus_rules_from_config  # noqa: E402
from src.operator_hours import load_operator_hours_settings  # noqa: E402
from src.readonly_tools import build_tools, with_database  # noqa: E402
from src.service_layer import ServiceLayerClient, ServiceLayerError  # noqa: E402

# stdout is the MCP channel: logs must go to stderr only.
logging.basicConfig(stream=sys.stderr, level=logging.WARNING,
                    format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("sap_b1_mcp")

CONFIG_PATH = Path(os.environ.get("SAP_B1_MCP_CONFIG", ROOT / "config.toml"))
CATALOG_PATH = ROOT / "queries" / "catalog.toml"
READ_ONLY = ToolAnnotations(read_only_hint=True, destructive_hint=False,
                            idempotent_hint=True, open_world_hint=False)
# Demo reservation tools write a LOCAL file (never SAP): not read-only, so the
# client asks for confirmation.
LOCAL_WRITE = ToolAnnotations(read_only_hint=False, destructive_hint=False,
                              idempotent_hint=False, open_world_hint=False)
LOCAL_RESET = ToolAnnotations(read_only_hint=False, destructive_hint=True,
                              idempotent_hint=True, open_world_hint=False)

server = MCPServer(
    name="sap-b1",
    instructions=(
        "Read-only access to SAP Business One through the Service Layer. "
        "Use search_items when the user gives a product name instead of a code. "
        "For the last activity entered, call list_recent_activities with top=1. "
        "To name the employee of an activity, call get_employee with its HandledByEmployee. "
        "For upcoming deliveries use list_open_sales_orders with order_by='due_date' and "
        "due_from=today; for late orders use overdue_only=True. "
        "For the full detail of one sales order (all header and line fields) use "
        "get_sales_order. "
        "For production orders use list_production_orders (filters by status, item "
        "and due / posting / start date) and get_production_order for one order "
        "with its components. "
        "For hours worked per operator (task activities) use operator_hours_report. "
        "For productivity, quality, factor and bonus per operator level use "
        "operator_bonus_report; for quality alone (by stage, lot or activity) use "
        "operator_quality_report; for team leads use responsible_team_report. "
        "For stock and cost per warehouse of one item use get_item_inventory; for a stock "
        "list use list_inventory; for batches use list_item_batches, find_batch and "
        "list_expiring_batches; for batch movements with cost use list_batch_cost_movements. "
        "When no other tool fits, check list_approved_queries and run one with "
        "run_approved_query; only catalog queries can be run. "
        "For plant availability by sales stage (lab, greenhouse, nursery): when "
        "talking to a customer use check_availability_for_customer and say only "
        "whether it is available or not, never quantities; check_plant_availability "
        "(when present) is for internal staff. Identify a customer with "
        "identify_customer (NRC or company name), never by asking for an SAP code; "
        "if it returns needs_nrc, ask for the NRC. To show what a sales quotation would "
        "look like use preview_sales_quotation (a preview only: nothing is created "
        "in SAP); ask the customer for the contract type (eventual, 1_year or "
        "5_years) if they have not said it. When talking to a customer, always reply "
        "in the language the customer writes in, and name products only with the "
        "product_name the tools return (never invent product names). With a customer, "
        "check only the weeks and quantities they explicitly asked for; never search "
        "for or suggest other weeks, periods, quantities or stages. If there is no "
        "availability, or check_availability_for_customer returns contact_sales or "
        "limit_reached, offer to have a sales advisor contact the customer. "
        "Only if the customer accepts the offer, call "
        "reserve_demo_availability with its quotation_preview_id (local demo file). "
        "Quantities are in the item's inventory unit. Never invent data: if a tool "
        "returns an error or an empty result, say so."
    ),
)

_client: ServiceLayerClient | None = None


def get_client() -> ServiceLayerClient:
    """Create the Service Layer client on first use and reuse its session."""
    global _client
    if _client is None:
        settings, password = load_config(CONFIG_PATH)
        # mode = "simulated": same client over the local simulator, no network.
        _client = build_client(settings, password, ROOT)
        atexit.register(_client.close)
    return _client


_real_get_client = get_client  # reference kept for tests


def _run(action: Callable[[ServiceLayerClient], Any]) -> Any:
    """Run ``action`` with the shared client, turning failures into readable tool errors."""
    try:
        return action(get_client())
    except ServiceLayerError as exc:
        raise ToolError(str(exc)) from None
    except FileNotFoundError:
        raise ToolError(f"Config file not found: {CONFIG_PATH}") from None
    except (RuntimeError, KeyError, ValueError) as exc:  # credentials / config problems
        raise ToolError(f"Configuration problem: {exc}") from None


@functools.lru_cache(maxsize=1)
def _database_info() -> dict[str, Any]:
    return load_settings(CONFIG_PATH).database_info()


def _database() -> dict[str, Any]:
    """The connected company database ([service_layer] company_db and
    company_label), attached to every tool answer."""
    try:
        return _database_info()
    except (OSError, KeyError, ValueError):
        return {"company_db": None, "label": "unknown (config not readable)",
                "test_database": None}


def _tool(**options: Any) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Like @server.tool, but the MCP answer carries the database it was read
    from. The module-level function stays unchanged (returns its own result)."""
    def register(fn: Callable[..., Any]) -> Callable[..., Any]:
        server.add_tool(with_database(fn, lambda: _database()), name=fn.__name__, **options)
        return fn
    return register


# --------------------------------------------------------------------------- #
# Tools
# --------------------------------------------------------------------------- #
@_tool(annotations=READ_ONLY)
def search_items(text: str, top: int = 20) -> list[dict[str, Any]]:
    """Find items whose code or name contains `text`.

    The match is case-sensitive, so try the capitalization used in SAP
    (for example "Blueberry" rather than "blueberry"). Returns up to `top` items
    (max 100) with code, name and total stock.
    """
    return _run(lambda c: c.search_items(text, top))


@_tool(annotations=READ_ONLY)
def get_item(item_code: str) -> dict[str, Any]:
    """Master data for one item: name, type and total quantities
    (on hand, ordered from vendors, committed to customers)."""
    return _run(lambda c: c.get_item(item_code))


@_tool(annotations=READ_ONLY)
def get_business_partner(card_code: str, include_user_fields: bool = False) -> dict[str, Any]:
    """A customer or vendor by code, with currency and balances.
    Balances may be missing if the SAP user is not authorized to see them.
    Set `include_user_fields` to also return the standard tax-identification
    fields (FederalTaxID, AdditionalID, UnifiedFederalTaxID) and every
    user-defined field (U_*)."""
    return _run(lambda c: c.get_business_partner(card_code, include_user_fields))


@_tool(annotations=READ_ONLY)
def list_open_sales_orders(card_code: str | None = None,
                           order_by: Literal["doc_date", "due_date",
                                             "due_date_desc"] = "doc_date",
                           due_from: str | None = None, due_to: str | None = None,
                           overdue_only: bool = False,
                           max_results: int = 100,
                           extra_fields: list[str] | None = None,
                           include_lines: bool = False) -> dict[str, Any]:
    """List open sales orders (a summary per order), optionally for one
    customer (`card_code`). For every field of ONE order (all header fields,
    all line fields, user-defined fields) use get_sales_order instead.

    Sorting (`order_by`):
    - "doc_date" (default): newest order document first. Use it for "latest
      orders entered".
    - "due_date": earliest delivery date (DocDueDate) first. Use it for upcoming
      deliveries ("orders due soonest"), usually together
      with `due_from` set to today so overdue orders are left out.
    - "due_date_desc": latest delivery date first ("orders due last").

    Filters: `due_from` / `due_to` are inclusive YYYY-MM-DD dates on DocDueDate
    (for example, deliveries due this week). `overdue_only=True` returns only
    open orders whose delivery date is before today (late / overdue orders).

    Extra data: `extra_fields` adds header fields by their Service Layer name
    (letters, digits and underscore only, e.g. "Comments" or "SalesPersonCode").
    `include_lines=True` adds per order a "Lines" summary: LineNum, ItemCode,
    ItemDescription, Quantity, RemainingOpenQuantity (still to deliver),
    ShipDate (line delivery date) and LineTotal.

    Returns {"orders": [...], "count": n, "has_more": bool}. Results are paged
    up to `max_results` (default 100, max 1000); `has_more` is true when SAP has
    more matching orders that were not returned, so say so instead of treating
    the list as complete. Only orders the SAP user is authorized to see are
    returned."""
    return _run(lambda c: c.get_open_orders(
        card_code, order_by=order_by, due_from=due_from, due_to=due_to,
        overdue_only=overdue_only, max_results=max_results,
        extra_fields=extra_fields, include_lines=include_lines))


@_tool(annotations=READ_ONLY)
def get_sales_order(doc_num: int | None = None, doc_entry: int | None = None,
                    include_lines: bool = True, include_user_fields: bool = True,
                    raw: bool = False) -> dict[str, Any]:
    """Full detail of ONE sales order (open or closed): every header field
    (ORDR) and, with `include_lines`, every line in DocumentLines (RDR1) with
    all its fields: ItemCode, Quantity, RemainingOpenQuantity, ShipDate,
    WarehouseCode, Price, DiscountPercent, TaxCode, TaxTotal, LineTotal and more.
    Use list_open_sales_orders to find or list orders; use this tool when the
    user asks about the content or details of a specific order.

    Give exactly one of `doc_num` (the order number users see) or `doc_entry`
    (internal key). If a DocNum matches several orders (different numbering
    series) the error lists their DocEntry values: call again with doc_entry.
    `include_user_fields` keeps every user-defined field (U_*).

    By default the result is cleaned for reading: OData metadata and fields
    that are null, empty or zero are removed (DocEntry, DocNum, DocTotal,
    LineNum, Quantity, RemainingOpenQuantity, Price and LineTotal are always
    kept). A missing field therefore means empty or zero. Set `raw=True` to get
    every field exactly as SAP returns it."""
    return _run(lambda c: c.get_sales_order(
        doc_num, doc_entry, include_lines=include_lines,
        include_user_fields=include_user_fields, raw=raw))


# Shared read-only tools (also used by organization mode): activities,
# employee and production orders.
@functools.lru_cache(maxsize=1)
def _activity_fields() -> ActivityFields:
    """[activities] activity_fields_file, read once (at startup when run as a
    server); no config file or no setting means an empty dictionary."""
    if not CONFIG_PATH.is_file():
        return ActivityFields()
    return load_activity_fields_from_config(CONFIG_PATH, ROOT)


@functools.lru_cache(maxsize=1)
def _inventory_fields() -> InventoryFields:
    """[inventory] inventory_fields_file, read once; no config file or no
    setting means the built-in labels only."""
    if not CONFIG_PATH.is_file():
        return InventoryFields()
    return load_inventory_fields_from_config(CONFIG_PATH, ROOT)


@functools.lru_cache(maxsize=1)
def _bonus_rules() -> BonusRules:
    """[bonus] rules_file, read once; no config file or no setting means no
    rules (the bonus tools then say they are not configured)."""
    if not CONFIG_PATH.is_file():
        return BonusRules()
    return load_bonus_rules_from_config(CONFIG_PATH, ROOT)


_shared = build_tools(lambda name, params, action: _run(action),
                      operator_hours_settings=lambda: load_operator_hours_settings(CONFIG_PATH),
                      activity_fields=lambda: _activity_fields(),
                      inventory_fields=lambda: _inventory_fields(),
                      bonus_rules=lambda: _bonus_rules())
for _shared_tool in _shared.values():
    server.add_tool(with_database(_shared_tool, lambda: _database()), name=_shared_tool.__name__,
                    annotations=READ_ONLY)
list_recent_activities = _shared["list_recent_activities"]
get_activity = _shared["get_activity"]
get_employee = _shared["get_employee"]
list_production_orders = _shared["list_production_orders"]
get_production_order = _shared["get_production_order"]
operator_hours_report = _shared["operator_hours_report"]
get_item_inventory = _shared["get_item_inventory"]
list_inventory = _shared["list_inventory"]
list_item_batches = _shared["list_item_batches"]
find_batch = _shared["find_batch"]
list_expiring_batches = _shared["list_expiring_batches"]
list_batch_cost_movements = _shared["list_batch_cost_movements"]
operator_bonus_report = _shared["operator_bonus_report"]
operator_quality_report = _shared["operator_quality_report"]
responsible_team_report = _shared["responsible_team_report"]


@_tool(annotations=READ_ONLY)
def list_recent_employees(top: int = 20, active_only: bool = False) -> list[dict[str, Any]]:
    """Most recently registered employees, ordered by EmployeeID descending
    (the last employee entered in SAP is the first row with top=1). This is
    registration order in SAP, not hire date: StartDate is often empty.
    Returns up to `top` employees (max 100) with the same fields as
    get_employee. Set `active_only` to skip inactive employees."""
    return _run(lambda c: c.list_recent_employees(top, active_only))


def _catalog() -> dict[str, Any]:
    try:
        return load_catalog(CATALOG_PATH)
    except QueryCatalogError as exc:
        raise ToolError(f"Query catalog problem: {exc}") from None


@_tool(annotations=READ_ONLY)
def list_approved_queries() -> list[dict[str, Any]]:
    """Approved SQL queries that run_approved_query can execute, read from the
    local catalog (queries/catalog.toml): code, name, description, parameters
    (name, type, description) and the SQL text. Parameter types: date
    (YYYYMMDD), int, decimal (e.g. 123.45) and text (no ' & = or backslash).
    Call this before run_approved_query to pick the code and its parameters."""
    return [q.describe() for q in _catalog().values()]


@_tool(annotations=READ_ONLY)
def run_approved_query(code: str, params: dict[str, str | int | float] | None = None,
                       max_results: int = 100) -> dict[str, Any]:
    """Run one approved, read-only SQL query from the local catalog (see
    list_approved_queries) and return its rows. Only catalog codes starting
    with MCP_ are accepted; any other stored query in SAP is refused.

    `params` maps each declared parameter to its value; all are required:
    date as "YYYYMMDD" (e.g. "20260131"), int, decimal, or text. Values are
    validated against their type before anything is sent to SAP.

    Returns {"code", "rows": [...], "count", "has_more"}; rows are paged up to
    `max_results` (default 100, max 1000) and `has_more` says whether SAP had
    more rows that were not returned."""
    query = _catalog().get(code)
    if query is None:
        raise ToolError(f"Unknown query code {code!r}. Approved codes: {sorted(_catalog())}")
    try:
        param_list = build_param_list(query, params)
    except QueryCatalogError as exc:
        raise ToolError(str(exc)) from None
    if query.month_rollup is None:
        return _run(lambda c: c.run_sql_query(query.code, param_list, max_results))
    # Per-day rows from SAP, added up per month here: read them all first.
    result = _run(lambda c: c.run_sql_query(query.code, param_list, 1000))
    if result["has_more"]:
        raise ToolError(f"{query.code}: more than 1000 days in the range; use a shorter range")
    limit = max(1, min(int(max_results), 1000))
    months = query.month_rollup.apply(result["rows"])
    return {"code": query.code, "rows": months[:limit], "count": len(months[:limit]),
            "has_more": len(months) > limit}


def _availability_settings() -> AvailabilitySettings:
    try:
        return load_availability_settings(CONFIG_PATH, ROOT)
    except FileNotFoundError:
        raise ToolError(f"Config file not found: {CONFIG_PATH}") from None
    except AvailabilityError as exc:
        raise ToolError(str(exc)) from None
    except (OSError, ValueError) as exc:
        raise ToolError(f"Configuration problem: {exc}") from None


def _availability() -> tuple[AvailabilitySettings, Snapshot]:
    """Settings plus the EFFECTIVE snapshot: the snapshot minus local demo
    reservations (no SAP access)."""
    settings = _availability_settings()
    try:
        snapshot = build_provider(settings).load()
        reservations = ReservationStore(settings.reservations_path).load()
        return settings, apply_reservations(snapshot, reservations)
    except AvailabilityError as exc:
        raise ToolError(str(exc)) from None
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise ToolError(f"Availability snapshot problem: {exc}") from None


def check_plant_availability(stage: Literal["lab", "greenhouse", "nursery"],
                             year: int | None = None, week: int | None = None,
                             quantity: float | None = None,
                             weeks_ahead: int = 12) -> dict[str, Any]:
    """Weekly plant availability for one sales stage ("lab", "greenhouse" or
    "nursery") from the latest availability snapshot (not live SAP data).

    `year` / `week` are ISO year and week; both default to the current week
    (`week` alone uses the current year). Returns:
    - `weeks`: up to `weeks_ahead` rows (default 12, max 104) from the requested
      week, each with projection, contracted, accumulated (running balance, can
      be negative) and available_to_promise.
    - `available_to_promise`: what can still be promised in the requested week.
      It is the MINIMUM accumulated balance from that week to the end of the
      horizon (floored at 0), not that week's accumulated alone;
      `limiting_week` is where that minimum occurs.
    - With `quantity`: `fits` (true if it can be promised in the requested
      week) and `first_week_that_fits` (earliest week from the requested one
      where it can; null if none within the horizon).
    - `snapshot_date`, `snapshot_age_days` and `warnings` (e.g. snapshot older
      than 7 days, simulated data). Always tell the user the snapshot date and
      any warning.
    Local demo reservations (reserve_demo_availability) are already subtracted.
    Internal use only: never show these quantities to a customer."""
    settings, snapshot = _availability()
    try:
        return check_availability(snapshot, stage, year, week, quantity, weeks_ahead,
                                  max_age_days=settings.max_age_days)
    except AvailabilityError as exc:
        raise ToolError(str(exc)) from None


class WeekRequest(TypedDict):
    year: int
    week: int
    quantity: float


# Customers identified by this server process, by customer_id. Kept in memory
# only: a restart forgets them (identify the customer again).
_identified: dict[str, dict[str, Any]] = {}
# Short-lived cache of the customer list used for matching (never returned).
_customer_cache: dict[str, Any] = {"field": None, "at": 0.0, "rows": None}
CUSTOMER_CACHE_SECONDS = 300


def _customers_for_matching(nrc_field: str) -> list[dict[str, Any]]:
    cache = _customer_cache
    if (cache["rows"] is not None and cache["field"] == nrc_field
            and time.monotonic() - cache["at"] < CUSTOMER_CACHE_SECONDS):
        return cache["rows"]
    rows = _run(lambda c: c.list_customers([nrc_field]))
    cache.update(field=nrc_field, at=time.monotonic(), rows=rows)
    return rows


NAME_CANDIDATE_LIMIT = 50  # more candidates than this: ask for the NRC


def _identify(nrc: str | None, name: str | None) -> dict[str, Any] | None:
    """The one matching customer, or None. Reasons go to the server log only."""
    if nrc and nrc.strip():
        try:
            nrc_field = load_nrc_field(CONFIG_PATH)
        except FileNotFoundError:
            raise ToolError(f"Config file not found: {CONFIG_PATH}") from None
        except (CustomerConfigError, ValueError) as exc:
            raise ToolError(str(exc)) from None
        found = match_by_nrc(_customers_for_matching(nrc_field), nrc_field, nrc)
        if len(found) == 1:
            return found[0]
        log.warning("identify_customer by NRC: %s",
                    "no customer" if not found else f"{len(found)} customers")
    if name and name.strip():
        word = search_word(name)
        if word is None:
            log.warning("identify_customer by name: only generic words")
            return None
        candidates = _run(lambda c: c.find_customers_by_word(word, NAME_CANDIDATE_LIMIT))
        if len(candidates) > NAME_CANDIDATE_LIMIT:
            log.warning("identify_customer by name: more than %d candidates for the "
                        "search word", NAME_CANDIDATE_LIMIT)
            return None
        found = match_by_name(candidates, name)
        if len(found) == 1:
            return found[0]
        log.warning("identify_customer by name: %s",
                    "no customer" if not found else f"{len(found)} customers")
    return None


@_tool(annotations=READ_ONLY)
def identify_customer(nrc: str | None = None, name: str | None = None) -> dict[str, Any]:
    """Identify the customer you are talking to by NRC (tax registration
    number, preferred) or by company name. Never ask the customer for an SAP
    code. Only customers are considered (never vendors).

    - NRC: exact match; hyphens and spaces are ignored.
    - Name: case, accents, punctuation and generic words (legal forms such as
      "S.A. de C.V." or "de R.L.", cooperative / association words,
      connectors) are ignored; accepted only if exactly ONE customer contains
      every remaining word, so a short name like the company's main word is
      enough.

    Returns {"status": "identified", "customer_id", "name"}: pass customer_id
    to preview_sales_quotation. Otherwise {"status": "needs_nrc"}: ask for the
    NRC. No other customer data is ever returned. Always reply in the
    language the customer writes in."""
    if not (nrc and nrc.strip()) and not (name and name.strip()):
        raise ToolError("Give the NRC or the company name")
    found = _identify(nrc, name)
    if found is None:
        return dict(NEEDS_NRC)
    customer_id = "CU-" + uuid.uuid4().hex[:10].upper()
    _identified[customer_id] = {"card_code": found["CardCode"], "name": found.get("CardName")}
    return {"status": "identified", "customer_id": customer_id, "name": found.get("CardName")}


def _price_list() -> PriceList:
    try:
        return load_price_list(load_pricing_path(CONFIG_PATH, ROOT))
    except FileNotFoundError:
        raise ToolError(f"Config file not found: {CONFIG_PATH}") from None
    except (PricingError, OSError, ValueError) as exc:
        raise ToolError(f"Price list problem: {exc}") from None


@_tool(annotations=READ_ONLY)
def preview_sales_quotation(stage: Literal["lab", "greenhouse", "nursery"],
                            weeks: list[WeekRequest],
                            contract_type: Literal["eventual", "1_year", "5_years"],
                            customer_id: str | None = None,
                            plants_per_year: float | None = None) -> dict[str, Any]:
    """PREVIEW of a sales quotation for plants: shows what the quotation would
    look like. It is NEVER created in SAP (status "PREVIEW - NOT SENT TO SAP");
    tell the user it is only a preview.

    - `customer_id`: from identify_customer (never an SAP code). Required when
      talking to a customer; previews count toward the same per-conversation
      limit as availability checks, and status "contact_sales" means: do not
      try again, offer to have a sales advisor contact the customer.
    - `stage`: "lab", "greenhouse" or "nursery" (the item configured for it).
    - `weeks`: the deliveries as {year, week, quantity} (ISO year and week).
    - `contract_type`: "eventual" (one-off order), "1_year" or "5_years". If
      the customer has not said which, ASK THEM before calling; do not assume.
    - `plants_per_year`: optional, for 1_year / 5_years when the customer
      states the yearly volume; by default it is taken from the order.

    Prices come from the company price list (not SAP): list price, the
    discount % of the one band that applies, unit price, total per week, grand
    total (before tax) and the publication date of the price used. Never
    mention other discount bands. Refer to the product ONLY by
    `item.product_name` (from the price list); never invent product names. Returns a `quotation_preview_id`; if the
    customer accepts the offer, pass it to reserve_demo_availability. In
    customer mode availability only says available or not: never mention
    quantities available, surplus or that more could be committed, and never
    search for or suggest other weeks, periods, quantities or stages (if it is
    not available, offer to have a sales advisor contact the customer). Always
    reply in the language the customer writes in."""
    settings, snapshot = _availability()
    price_list = _price_list()
    customer = None
    if customer_id:
        customer = _identified.get(customer_id)
        if customer is None:
            raise ToolError(f"Unknown customer_id {customer_id!r}: call identify_customer first")
    if settings.customer_mode:
        # Previews show availability too, so they share the per-session limit
        # of customer checks; an anonymous preview would bypass it.
        if customer is None:
            raise ToolError("Identify the customer first (identify_customer)")
        if _session_checks.get(customer["card_code"], 0) >= MAX_CHECKS_PER_CUSTOMER_PER_SESSION:
            log.warning("preview_sales_quotation: session limit reached")
            return dict(CONTACT_SALES)

    def action(client: ServiceLayerClient) -> dict[str, Any]:
        try:
            return build_quotation_preview(client, settings, snapshot, price_list, customer,
                                           stage, [dict(w) for w in weeks], contract_type,
                                           customer_mode=settings.customer_mode,
                                           plants_per_year=plants_per_year)
        except (AvailabilityError, PricingError) as exc:
            raise ToolError(str(exc)) from None

    preview = _run(action)
    if settings.customer_mode:
        card_code = customer["card_code"]
        _session_checks[card_code] = _session_checks.get(card_code, 0) + 1
    preview_id = "QP-" + uuid.uuid4().hex[:10].upper()
    preview["quotation_preview_id"] = preview_id
    _previews[preview_id] = {
        "card_code": customer["card_code"] if customer else None,
        "stage": preview["item"]["stage"],
        "weeks": [{"year": int(l["week"][:4]), "week": int(l["week"][-2:]),
                   "quantity": l["quantity"]} for l in preview["lines"]],
    }
    return preview


# Previews generated by this server process, by quotation_preview_id. Kept in
# memory only: a restart forgets them (generate the preview again).
_previews: dict[str, dict[str, Any]] = {}


LIMIT_REACHED = {
    "status": "limit_reached",
    "message": "Daily limit of availability checks reached for this customer. "
               "Offer to put the customer in contact with a sales advisor.",
}
CONTACT_SALES = {
    "status": "contact_sales",
    "message": "No more availability checks in this conversation. Do not look "
               "for other weeks, periods, quantities or stages: offer to have a "
               "sales advisor contact the customer.",
}
NOT_AVAILABLE_NEXT_STEP = (
    "Tell the customer there is no availability for what they requested and offer "
    "to have a sales advisor contact them. Do not suggest or check other weeks, "
    "periods, quantities or stages.")
MAX_CHECKS_PER_CUSTOMER_PER_SESSION = 2

# Customer availability checks in this server process (session), by card code.
# Kept in memory only.
_session_checks: dict[str, int] = {}


# Marked read-only on purpose (no confirmation prompt per check): it reads SAP
# data only; its one side effect is the LOCAL usage counter (data/demo_usage.json).
@_tool(annotations=READ_ONLY)
def check_availability_for_customer(customer_id: str,
                                    stage: Literal["lab", "greenhouse", "nursery"],
                                    weeks: list[WeekRequest]) -> dict[str, Any]:
    """Customer-facing availability check: answers ONLY whether there is
    availability or not, for EXACTLY what the customer asked. Use it when
    talking to a customer.

    `customer_id` comes from identify_customer: identify the customer first
    (NRC or company name, never an SAP code). `weeks` must contain only the
    weeks and quantities the customer explicitly requested, as {year, week,
    quantity} (ISO year and week). Returns `status` "ok", `product_name`, per
    requested week `available` (true/false) and `available_for_full_request`
    (true/false) for the whole request taken together.

    Never search for or suggest other weeks, periods, quantities or stages,
    and never make several calls to find an alternative. If the answer is no,
    say there is no availability for what was requested and offer to have a
    sales advisor contact the customer.

    Limits per identified customer: a few checks per conversation and a daily
    limit. Status "contact_sales" or "limit_reached" means: do not check again;
    tell the customer kindly and offer contact with a sales advisor.

    When answering: refer to the product ONLY by the `product_name` returned
    (from the price list); never invent or translate product names. Do NOT
    mention quantities, surplus, margins, snapshot dates or that more could be
    committed. Always reply in the language the customer writes in."""
    customer = _identified.get(customer_id)
    if customer is None:
        raise ToolError(f"Unknown customer_id {customer_id!r}: call identify_customer first")
    card_code = customer["card_code"]
    if _session_checks.get(card_code, 0) >= MAX_CHECKS_PER_CUSTOMER_PER_SESSION:
        log.warning("check_availability_for_customer: session limit reached")
        return dict(CONTACT_SALES)
    settings, snapshot = _availability()
    price_list = _price_list()
    usage = DailyUsage(settings.usage_path, settings.max_checks_per_customer_per_day)
    day = av.today()
    try:
        if not usage.allowed(card_code, day):
            log.warning("check_availability_for_customer: daily limit reached")
            return dict(LIMIT_REACHED)
        result = check_customer_request(snapshot, stage, [dict(w) for w in weeks])
        usage.record(card_code, day)
    except (AvailabilityError, UsageError) as exc:
        raise ToolError(str(exc)) from None
    except OSError as exc:
        raise ToolError(f"Cannot write the usage file: {exc}") from None
    _session_checks[card_code] = _session_checks.get(card_code, 0) + 1
    answer = {"status": "ok", "product_name": product_name(price_list, result["stage"], day),
              "stage": result["stage"], "weeks": result["weeks"],
              "available_for_full_request": result["available_for_full_request"]}
    if not result["available_for_full_request"]:
        answer["next_step"] = NOT_AVAILABLE_NEXT_STEP
    return answer


@_tool(annotations=LOCAL_WRITE)
def reserve_demo_availability(quotation_preview_id: str) -> dict[str, Any]:
    """DEMO ONLY: reserve the quantity of a quotation preview in a LOCAL file
    (data/demo_reservations.csv). Nothing is written to SAP.

    Use it ONLY when the customer explicitly accepts the offer. It reserves
    exactly what the preview `quotation_preview_id` (from
    preview_sales_quotation) contains (every week), and only if the whole
    request is still available; later availability checks then see less
    availability from each delivery week onward. The preview must be for an
    identified customer. A preview can be reserved only once."""
    preview = _previews.get(quotation_preview_id)
    if preview is None:
        raise ToolError(f"Unknown quotation_preview_id {quotation_preview_id!r}: "
                        "generate the preview with preview_sales_quotation first")
    if not preview["card_code"]:
        raise ToolError("The preview has no identified customer: call identify_customer "
                        "and generate the preview again")
    settings, snapshot = _availability()
    store = ReservationStore(settings.reservations_path)
    try:
        if any(r.quotation_preview_id == quotation_preview_id for r in store.load()):
            raise ToolError(f"Preview {quotation_preview_id} is already reserved")
        check = check_customer_request(snapshot, preview["stage"], preview["weeks"])
        if not check["available_for_full_request"]:
            raise ToolError("Not available anymore for the full request: nothing was reserved")
        for w in preview["weeks"]:
            store.add(preview["card_code"], preview["stage"], w["year"], w["week"],
                      w["quantity"], quotation_preview_id)
    except AvailabilityError as exc:
        raise ToolError(str(exc)) from None
    except OSError as exc:
        raise ToolError(f"Cannot write the demo reservations file: {exc}") from None
    return {"status": "RESERVED - DEMO, LOCAL FILE ONLY, NOT IN SAP",
            "quotation_preview_id": quotation_preview_id, "stage": preview["stage"],
            "weeks": [{"week": week_label(w["year"], w["week"])} for w in preview["weeks"]]}


@_tool(annotations=LOCAL_RESET)
def reset_demo_reservations() -> dict[str, Any]:
    """DEMO ONLY: delete every demo reservation from the LOCAL file
    (data/demo_reservations.csv), restoring the snapshot availability. Nothing
    in SAP is touched."""
    settings = _availability_settings()
    try:
        removed = ReservationStore(settings.reservations_path).reset()
    except AvailabilityError as exc:
        raise ToolError(str(exc)) from None
    except OSError as exc:
        raise ToolError(f"Cannot write the demo reservations file: {exc}") from None
    return {"status": "DEMO RESERVATIONS CLEARED", "removed": removed}


# -- customer mode ------------------------------------------------------------ #
_internal_tool_registered = False


def configure_tools(customer_mode: bool) -> None:
    """Register the internal check_plant_availability (with quantities) only
    when customer mode is off."""
    global _internal_tool_registered
    if customer_mode and _internal_tool_registered:
        server.remove_tool("check_plant_availability")
        _internal_tool_registered = False
    elif not customer_mode and not _internal_tool_registered:
        server.add_tool(with_database(check_plant_availability, lambda: _database()),
                        name="check_plant_availability", annotations=READ_ONLY)
        _internal_tool_registered = True


def _configured_customer_mode() -> bool:
    """customer_mode from the config; a missing file or section means False."""
    try:
        return load_availability_settings(CONFIG_PATH, ROOT).customer_mode
    except (OSError, AvailabilityError, ValueError):
        return False


configure_tools(_configured_customer_mode())


if __name__ == "__main__":
    _activity_fields()   # load the activity field dictionary at startup (fails fast)
    _inventory_fields()  # same for the inventory field dictionary
    _bonus_rules()       # and for the bonus rules
    server.run()  # stdio
