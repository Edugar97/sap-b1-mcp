"""Read-only tools shared by stdio mode (src/server.py) and organization mode
(src/org/app.py).

Each tool is defined once here. A mode supplies a ``run`` callable that gets
the Service Layer client and executes the action:

    run(tool_name, params, action) -> result

stdio mode runs it with its single client; organization mode runs it with the
client of the user who owns the bearer token, and writes the audit log.
"""
from __future__ import annotations

import functools
import inspect
import typing
from typing import Any, Callable, Literal

from mcp.server.mcpserver.exceptions import ToolError

from src.activity_fields import ActivityFields, ActivityFieldsError
from src.activity_names import present_activities
from src import bonus
from src.bonus_rules import BonusRules, BonusRulesError
from src import inventory as inv
from src.inventory_fields import InventoryFields, InventoryFieldsError
from src.operator_hours import (OperatorHoursError, OperatorHoursSettings,
                                operator_hours_report as build_report, without_codes)
from src.service_layer import ServiceLayerClient

Action = Callable[[ServiceLayerClient], Any]
Runner = Callable[[str, dict[str, Any], Action], Any]
ProductionStatus = Literal["planned", "released", "closed", "cancelled"]


def attach_database(result: Any, database: dict[str, Any]) -> dict[str, Any]:
    """The tool answer with the connected database first. Lists go under
    "results" (with "count") so the answer is always an object."""
    if isinstance(result, dict):
        return {"database": database, **result}
    if isinstance(result, list):
        return {"database": database, "results": result, "count": len(result)}
    return {"database": database, "result": result}


def with_database(fn: Callable[..., Any],
                  database: Callable[[], dict[str, Any]]) -> Callable[..., Any]:
    """Wrap a tool so its MCP answer carries the database it was read from.
    The wrapped function keeps the parameters (same schema), returns an object."""
    # Resolve string annotations in the tool's own module (the wrapper lives here).
    hints = typing.get_type_hints(fn, include_extras=True)
    signature = inspect.signature(fn)
    params = [p.replace(annotation=hints.get(p.name, p.annotation))
              for p in signature.parameters.values()]

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> dict[str, Any]:
        return attach_database(fn(*args, **kwargs), database())

    wrapper.__signature__ = signature.replace(  # type: ignore[attr-defined]
        parameters=params, return_annotation=dict[str, Any])
    wrapper.__annotations__ = {**{k: v for k, v in hints.items() if k != "return"},
                               "return": dict[str, Any]}
    return wrapper


def build_tools(run: Runner, *, employee_name_only: bool = False,
                operator_hours_settings: Callable[[], OperatorHoursSettings] = OperatorHoursSettings,
                activity_fields: Callable[[], ActivityFields] = ActivityFields,
                inventory_fields: Callable[[], InventoryFields] = InventoryFields,
                bonus_rules: Callable[[], BonusRules] = BonusRules,
                ) -> dict[str, Callable[..., Any]]:
    """The shared tools, by name. ``employee_name_only`` makes get_employee
    return only FirstName and LastName (organization mode).
    ``operator_hours_settings`` returns the [operator_hours] configuration,
    ``activity_fields`` the activity field dictionary, ``inventory_fields``
    the inventory field dictionary and ``bonus_rules`` the bonus rules."""

    def inventory_dictionary() -> InventoryFields:
        try:
            return inventory_fields()
        except (InventoryFieldsError, OSError, ValueError) as exc:
            raise ToolError(f"Inventory field dictionary problem: {exc}") from None

    def dictionary() -> ActivityFields:
        try:
            return activity_fields()
        except (ActivityFieldsError, OSError, ValueError) as exc:
            raise ToolError(f"Activity field dictionary problem: {exc}") from None

    def bonus_dictionary() -> BonusRules:
        try:
            return bonus_rules()
        except (BonusRulesError, OSError, ValueError) as exc:
            raise ToolError(f"Bonus rules problem: {exc}") from None

    def report_settings() -> OperatorHoursSettings:
        try:
            return operator_hours_settings()
        except (OperatorHoursError, OSError, ValueError) as exc:
            raise ToolError(f"Operator hours configuration problem: {exc}") from None

    def list_recent_activities(top: int = 20, card_code: str | None = None,
                               handled_by_user: int | None = None,
                               date_from: str | None = None, date_to: str | None = None,
                               include_user_fields: bool = False,
                               include_codes: bool = False) -> list[dict[str, Any]]:
        """Most recently entered SAP activities (calls, meetings, tasks, notes...),
        ordered by ActivityCode descending. The "last activity entered" is the one
        with the highest ActivityCode, i.e. the first row returned with top=1.

        Dates: StartDate (with StartTime / EndTime) is the date of the activity
        (its start date); ActivityDate is only the date it was entered in SAP.

        Optional filters: `card_code` (business partner), `handled_by_user`
        (internal SAP user code, HandledBy), `date_from` / `date_to` (inclusive,
        YYYY-MM-DD, on the start date). Returns up to `top` activities (max 100)
        as the SAP screen shows them, with names instead of codes: ActivityType
        (type name), Subject, BusinessPartner (code and name), AssignedEmployee,
        AssignedToUser, AssignedBy, LinkedDocument (document type name and
        number), plus dates and times, duration and `hours`, notes and status.
        A name that could not be read is shown as its code followed by
        "(code)". `duration_warning` appears when the duration disagrees with
        the start and end times. Follow-up activities include `follow_up` with
        their losses, the total and the original activity. Set
        `include_user_fields` to also get `user_fields`: the user-defined fields
        that have a value, with readable labels, grouped by topic. Set
        `include_codes` to also get the internal codes (type, subject,
        employee, users, document) under `codes`."""
        params = dict(locals())
        fields = dictionary()
        strip = report_settings().strip_last_name_number
        return run("list_recent_activities", params, lambda c: present_activities(
            c, c.list_recent_activities(top, card_code, handled_by_user, date_from, date_to,
                                        True, date_property=fields.activity_date_property),
            fields, include_user_fields=include_user_fields, include_codes=include_codes,
            strip_last_name_number=strip))

    def get_activity(activity_code: int, include_user_fields: bool = False,
                     include_codes: bool = False) -> dict[str, Any]:
        """One SAP activity by its ActivityCode, as the SAP screen shows it, with
        the same fields as list_recent_activities (names instead of codes;
        StartDate is the activity date; ActivityDate the date it was entered).
        Set `include_user_fields` to also get `user_fields`: the user-defined
        fields that have a value, with readable labels, grouped by topic. Set
        `include_codes` to also get the internal codes under `codes`.

        `follow_ups` lists the activities that follow this one (its
        follow-ups), each with its losses by type and in total; for a
        follow-up, `main_activity` is the main activity it follows
        (code, subject, date and final quantity)."""
        params = dict(locals())
        fields = dictionary()
        strip = report_settings().strip_last_name_number
        try:        # without valid bonus rules the losses come from the dictionary
            rules = bonus_rules()
        except (BonusRulesError, OSError, ValueError):
            rules = BonusRules()

        def action(c: ServiceLayerClient) -> dict[str, Any]:
            row = c.get_activity(activity_code, True)
            shown = present_activities(c, [row], fields, include_user_fields=include_user_fields,
                                       include_codes=include_codes,
                                       strip_last_name_number=strip)[0]
            return {**shown, **bonus.activity_links(c, row, rules, fields)}
        return run("get_activity", params, action)

    def get_employee(employee_id: int) -> dict[str, Any]:
        """One employee by EmployeeID (empID in OHEM), for example the
        `HandledByEmployee` of an activity. Returns first, middle and last name,
        FullName, job title, department, position and branch codes, the linked SAP
        user (ApplicationUserID), start date and whether the employee is active."""
        params = dict(locals())
        return run("get_employee", params, lambda c: c.get_employee(employee_id))

    def get_employee_name(employee_id: int) -> dict[str, Any]:
        """First and last name of one employee by EmployeeID, for example the
        `HandledByEmployee` of an activity. Returns only FirstName and LastName."""
        params = dict(locals())
        return run("get_employee", params, lambda c: c.get_employee_name(employee_id))

    def list_production_orders(status: list[ProductionStatus] | None = None,
                               item_code: str | None = None,
                               date_field: Literal["due_date", "posting_date",
                                                   "start_date"] = "due_date",
                               date_from: str | None = None, date_to: str | None = None,
                               order_by: Literal["due_date", "doc_num_desc"] = "due_date",
                               max_results: int = 100,
                               include_user_fields: bool = False) -> dict[str, Any]:
        """List production orders (a summary per order). For the components
        (lines) of ONE order use get_production_order.

        Filters:
        - `status`: any of "planned", "released", "closed", "cancelled".
          Default: planned and released (open orders).
        - `item_code`: the item being produced (ItemNo).
        - `date_from` / `date_to`: inclusive YYYY-MM-DD dates on `date_field`:
          "due_date" (DueDate, default), "posting_date" (PostingDate) or
          "start_date" (StartDate). For "orders due this week" use the default
          date_field with this week's dates.

        `order_by`: "due_date" (earliest due date first, default) or
        "doc_num_desc" (newest order number first). Each order has
        AbsoluteEntry, DocumentNumber (the number users see), ItemNo,
        ProductDescription, ProductionOrderStatus, ProductionOrderType,
        PlannedQuantity, CompletedQuantity, RejectedQuantity, PostingDate,
        StartDate, DueDate, Warehouse and Remarks. Set `include_user_fields` to
        also return every user-defined field (U_*).

        Returns {"orders": [...], "count": n, "has_more": bool}, paged up to
        `max_results` (default 100, max 1000); when `has_more` is true there are
        more matching orders that were not returned, so say so."""
        params = dict(locals())
        return run("list_production_orders", params, lambda c: c.list_production_orders(
            status, item_code, date_field=date_field, date_from=date_from, date_to=date_to,
            order_by=order_by, max_results=max_results,
            include_user_fields=include_user_fields))

    def get_production_order(doc_num: int | None = None, absolute_entry: int | None = None,
                             include_lines: bool = True, include_user_fields: bool = False,
                             raw: bool = False) -> dict[str, Any]:
        """Full detail of ONE production order: every header field and, with
        `include_lines`, its components in ProductionOrderLines (ItemNo,
        ItemType, BaseQuantity, PlannedQuantity, IssuedQuantity, Warehouse,
        ProductionOrderIssueType and more).

        Give exactly one of `doc_num` (DocumentNumber, the number users see) or
        `absolute_entry` (internal key). If a number matches several orders
        (different numbering series) the error lists their AbsoluteEntry
        values: call again with absolute_entry. Set `include_user_fields` to keep
        every user-defined field (U_*).

        By default OData metadata and fields that are null, empty or zero are
        removed (keys and quantities are always kept), so a missing field means
        empty or zero. Set `raw=True` to get every field as SAP returns it."""
        params = dict(locals())
        return run("get_production_order", params, lambda c: c.get_production_order(
            doc_num, absolute_entry, include_lines=include_lines,
            include_user_fields=include_user_fields, raw=raw))

    def operator_hours_report(date_from: str, date_to: str, operator: str | int | None = None,
                              area: str | int | None = None,
                              group_by: Literal["operator", "operator_activity",
                                                "detail"] = "operator",
                              include_all_types: bool = False,
                              include_codes: bool = False) -> dict[str, Any]:
        """Hours worked per operator, from SAP task activities (action type
        "task") whose START date is between `date_from` and `date_to`
        (inclusive, YYYY-MM-DD; not the date they were entered; the range has a
        maximum length, 31 days by default). Only tasks with hours > 0 count,
        whether or not they are linked to a document.

        By default only the operation activity types configured (production
        areas) count; set `include_all_types` to count every type. Hours are
        the activity duration in hours, multiplied by the factor configured for
        its subject (some subjects count double, for example). Each subject
        has a category (operation, absences, training...): totals include
        `hours_by_category`, so say how much is operation and how much is
        absence. Optional filters: `operator` (employee name or code) and
        `area` (activity type name or code; an explicit area is always used).
        `warnings` lists activities whose duration disagrees with their start
        and end times: mention it. Operators, areas and subjects are shown by
        name (a name that could not be read appears as its code followed by
        "(code)"); set `include_codes` to also get their codes.

        `group_by`:
        - "operator" (default): per operator, total hours, start and end
          quantities, number of activities and how many have a production
          order, plus the grand total.
        - "operator_activity": the same per operator, area and subject.
        - "detail": one row per activity with date, operator, area, subject,
          duration and unit, multiplier, hours, quantities and its production
          order (number, item, description, lot) when the activity is linked to
          one; activities linked to another kind of document show
          production_order null. Rows are capped (200 by default): when
          `has_more` is true, say that the list is incomplete; `totals` always
          covers every activity.

        If the SAP user may not see this information, say so plainly."""
        params = dict(locals())
        fields = dictionary()
        settings = report_settings()

        def action(c: ServiceLayerClient) -> dict[str, Any]:
            result = build_report(
                c, settings, date_from=date_from, date_to=date_to, operator=operator,
                area=area, group_by=group_by, include_all_types=include_all_types,
                fields=fields)
            return result if include_codes else without_codes(result)
        return run("operator_hours_report", params, action)

    def get_item_inventory(item: str, warehouse: str | None = None,
                           include_codes: bool = False) -> dict[str, Any]:
        """Stock and cost of ONE item per warehouse. `item` is the item code or
        its name (a unique match of the words; if several items match, the
        error lists them: ask the user or call again with the code).
        `warehouse` (code or name) limits it to one warehouse.

        Per warehouse: in_stock, committed (to customers), ordered (from
        vendors), available = in_stock - committed + ordered, average_cost
        and value = in_stock x cost, with the item totals. Items, item group
        and warehouses are shown by name ("X (code)" when the name cannot
        be read). Warehouses without any quantity are omitted (counted in
        warehouses_without_stock_omitted). `cost_basis` says which cost is
        used. Cost and value appear only when SAP lets the user see the cost.
        For an item valued by batch the value is the sum of its batches
        (stock x each batch's cost) and average_cost = value / in_stock; if a
        batch cost cannot be read, `warnings` explains it: say so. `labels`
        gives the display label of
        each key: use them when answering. Set `include_codes` to also get
        warehouse and group codes."""
        params = dict(locals())
        fields = inventory_dictionary()
        return run("get_item_inventory", params, lambda c: inv.get_item_inventory(
            c, fields, item, warehouse, include_codes))

    def list_inventory(warehouse: str | None = None, item_group: str | None = None,
                       search: str | None = None, only_with_stock: bool = True,
                       order_by: Literal["value", "quantity", "item"] = "value",
                       top: int = 50, include_codes: bool = False) -> dict[str, Any]:
        """General stock list: one row per item (all warehouses added up, or
        only `warehouse`, by code or name) with in_stock, committed, ordered,
        available, value and average_cost. Filters: `item_group` (name or
        number), `search` (text in the item code or name), `only_with_stock`
        (default true: items with stock in the scope). `order_by`: "value"
        (highest value first, default), "quantity" or "item" (code).

        Returns up to `top` rows (default 50, max 500); `totals` always covers
        EVERY matching item (count, quantities, value, items_without_value).
        When `has_more` is true the list is incomplete: say so. Quantities of
        items with different units are added as they are. Items valued by
        batch are valued with the cost of each batch. Items whose cost cannot
        be shown have no value (counted in items_without_value): mention the
        `warnings`."""
        params = dict(locals())
        fields = inventory_dictionary()
        return run("list_inventory", params, lambda c: inv.list_inventory(
            c, fields, warehouse=warehouse, item_group=item_group, search=search,
            only_with_stock=only_with_stock, order_by=order_by, top=top,
            include_codes=include_codes))

    def list_item_batches(item: str, warehouse: str | None = None,
                          only_with_stock: bool = True,
                          include_codes: bool = False) -> dict[str, Any]:
        """Batches of ONE item (code or name) per warehouse: quantity,
        committed, available, status (released / not accessible / locked),
        admission, manufacturing and expiration dates, days_to_expiration,
        attributes and labelled user fields; earliest expiration first.
        `warehouse` limits it to one warehouse; `only_with_stock` (default)
        hides batch rows without stock.

        Cost: for an item NOT valued by batch, unit_cost and value use the
        item's average cost in that warehouse. For an item valued by batch,
        unit_cost is the cost of that batch (its latest movement in that
        warehouse) and value = quantity x unit_cost. `cost_basis` says which;
        no cost appears when SAP does not let the user see costs (a warning
        says so). `stock_check` compares the batch total with the item stock.
        If the item does not manage batches, `note` says so."""
        params = dict(locals())
        fields = inventory_dictionary()
        return run("list_item_batches", params, lambda c: inv.list_item_batches(
            c, fields, item, warehouse, only_with_stock, include_codes))

    def find_batch(batch_number: str, include_codes: bool = False) -> dict[str, Any]:
        """Locates a batch number: the item(s) that have it (the same number
        can exist for several items), its status and dates, and its quantity
        per warehouse (committed and available too) with the total. No
        costs."""
        params = dict(locals())
        fields = inventory_dictionary()
        return run("find_batch", params, lambda c: inv.find_batch(
            c, fields, batch_number, include_codes))

    def list_expiring_batches(days: int = 30, date_from: str | None = None,
                              date_to: str | None = None, warehouse: str | None = None,
                              item: str | None = None, top: int = 100,
                              include_codes: bool = False) -> dict[str, Any]:
        """Batches WITH stock whose expiration date falls in a range, earliest
        first, one row per batch and warehouse (item, quantity, committed,
        available, status, days_to_expiration). Range: from today to today +
        `days` (default 30), or `date_from` / `date_to` (YYYY-MM-DD,
        inclusive; date_from alone uses date_from + days). Already expired
        batches: give a past date_from. Optional `warehouse` and `item` (code
        or name). Up to `top` rows (max 500); `has_more` means the list is
        incomplete; `totals` cover every match. Batches without an expiration
        date never appear."""
        params = dict(locals())
        fields = inventory_dictionary()
        return run("list_expiring_batches", params, lambda c: inv.list_expiring_batches(
            c, fields, days=days, date_from=date_from, date_to=date_to, warehouse=warehouse,
            item=item, top=top, include_codes=include_codes))

    def list_batch_cost_movements(date_from: str, date_to: str, item: str | None = None,
                                  warehouse: str | None = None, batch: str | None = None,
                                  top: int = 100,
                                  include_codes: bool = False) -> dict[str, Any]:
        """Stock movements of batch-managed items WITH COST between date_from
        and date_to (YYYY-MM-DD, inclusive; the longest range allowed is set
        by the administrator, ~1 year by default), one row per document line
        and batch: date, transaction type, document, production order, item,
        warehouse, batch, quantity (+ in / - out), unit_cost and value =
        batch quantity x unit cost (a line without batch detail, such as a
        revaluation, keeps its own value). Optional `item` (code or name),
        `warehouse` (code or name) and `batch` (number; % works as a wildcard).
        Up to `top` rows (max 500); `has_more` means the list is incomplete.
        `totals.by_item_and_warehouse` gives quantity in / out, net and value
        per item and warehouse for EVERY movement found. A user who cannot
        see costs in SAP gets no movements and a warning: say so."""
        params = dict(locals())
        fields = inventory_dictionary()
        return run("list_batch_cost_movements", params, lambda c: inv.list_batch_cost_movements(
            c, fields, date_from=date_from, date_to=date_to, item=item, warehouse=warehouse,
            batch=batch, top=top, include_codes=include_codes))

    def operator_bonus_report(date_from: str, date_to: str, level: str,
                              operator: str | int | None = None,
                              compare_corrections: bool = False) -> dict[str, Any]:
        """Productivity, quality, factor and bonus of the operators of one
        bonus `level` (as configured, e.g. its label) for the period
        `date_from`..`date_to` (inclusive, YYYY-MM-DD, at most 62 days; the
        bonuses are normally computed per calendar month). Optional `operator`: employee code or
        name.

        Per operator: productivity per activity (hours and %), total hours and
        total productivity; quality per stage (and per lot when the level
        breaks it down), the groups the bonus validation uses (stage or
        activity) marking those under the minimum, total finals (final quantities) and total
        quality; factor = productivity x quality / 100; bonus (%) and, when
        there is no bonus, `reason`: say it. `summary` has the
        number of operators and their hours. `warnings` lists missing data (for
        example products without configured weeks): mention it.

        Set `compare_corrections` to also get `correction_comparison`: for
        each optional correction of the rules, how each operator's
        productivity, quality, factor and bonus would change with it; the
        official result does not change.

        Only users that SAP lets read the employees' level (HR permission)
        get an answer; otherwise say that the user has no permission to see
        bonuses. Employees are shown by code and name only."""
        params = dict(locals())
        rules = bonus_dictionary()
        fields = dictionary()
        strip = report_settings().strip_last_name_number
        return run("operator_bonus_report", params, lambda c: bonus.operator_bonus_report(
            c, rules, date_from=date_from, date_to=date_to, level=level, operator=operator,
            compare_corrections=compare_corrections, fields=fields, strip_number=strip))

    def operator_quality_report(date_from: str, date_to: str,
                                operator: str | int | None = None,
                                level: str | None = None,
                                group_by: Literal["stage", "lot", "activity"] = "stage",
                                ) -> dict[str, Any]:
        """Quality of the operators' work for the period `date_from`..`date_to`
        (inclusive, YYYY-MM-DD, at most 62 days), from the follow-ups of their
        main activities, with the same rules as the bonus. Optional `operator`
        (employee code or name) and `level` (one bonus level; default every
        level). `group_by`: "stage" (default), "lot" (stage and lot)
        or "activity" (activity name).

        Per operator and group: finals (final quantity), quality %, losses by type and in
        total, number of follow-ups and of main activities; plus the
        operator's total finals and total quality (as the bonus computes it).
        `warnings` lists missing data: mention it. Requires the same HR
        permission as the bonus; otherwise say the user has no permission."""
        params = dict(locals())
        rules = bonus_dictionary()
        fields = dictionary()
        strip = report_settings().strip_last_name_number
        return run("operator_quality_report", params, lambda c: bonus.operator_quality_report(
            c, rules, date_from=date_from, date_to=date_to, operator=operator, level=level,
            group_by=group_by, fields=fields, strip_number=strip))

    def responsible_team_report(date_from: str, date_to: str,
                                compare_corrections: bool = False) -> dict[str, Any]:
        """Per team lead, for the period `date_from`..`date_to`
        (inclusive, YYYY-MM-DD, at most 62 days): hours, productivity and its
        bonus, quality and its bonus, from the activities of the
        lead's team (activities done by the team lead do not count).
        Set `compare_corrections` to also see how each figure would change
        with each optional correction of the rules (the official result does
        not change). `warnings` lists missing data: mention it. Requires the
        same HR permission as the bonus; otherwise say the user has no
        permission to see bonuses."""
        params = dict(locals())
        rules = bonus_dictionary()
        fields = dictionary()
        strip = report_settings().strip_last_name_number
        return run("responsible_team_report", params, lambda c: bonus.responsible_team_report(
            c, rules, date_from=date_from, date_to=date_to,
            compare_corrections=compare_corrections, fields=fields, strip_number=strip))

    get_employee_name.__name__ = "get_employee"
    return {
        "operator_bonus_report": operator_bonus_report,
        "operator_quality_report": operator_quality_report,
        "responsible_team_report": responsible_team_report,
        "list_batch_cost_movements": list_batch_cost_movements,
        "get_item_inventory": get_item_inventory,
        "list_inventory": list_inventory,
        "list_item_batches": list_item_batches,
        "find_batch": find_batch,
        "list_expiring_batches": list_expiring_batches,
        "operator_hours_report": operator_hours_report,
        "list_recent_activities": list_recent_activities,
        "get_activity": get_activity,
        "get_employee": get_employee_name if employee_name_only else get_employee,
        "list_production_orders": list_production_orders,
        "get_production_order": get_production_order,
    }
