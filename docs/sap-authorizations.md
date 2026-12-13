# SAP authorizations for organization mode

In organization mode each person signs in with **their own SAP user**, and
every call uses that person's Service Layer session. What the connector can
show is what SAP lets that user read. The connector only reads (GET), so
**"Read Only"** on each object is enough. "Full Authorization" is never needed.

Assign authorizations in *Administration → System Initialization →
Authorizations → General Authorizations* (or through an authorization group).
Node names can vary slightly with the SAP client version and language:
confirm them in that window. The "Service Layer entity" column is the exact
reference the code uses.

## What the person sees when an authorization is missing

There are two cases:

- **The tool's main object is missing**: SAP answers 403 or an authorization
  error, and the tool returns the error
  *"The SAP user does not have permission to see this information."*, without
  technical details. Claude tells the person that their SAP user is not
  allowed to see that information. The audit log records `tool_call` with
  `result: "error"`.
- **A name table is missing** (types, subjects, employees, business
  partners, users): the tool **does not fail**. Instead of the name it shows
  the code followed by "(code)", for example `12 (code)`, and Claude explains
  that the name could not be read.

If the database uses **data ownership authorizations**, SAP can return fewer
rows without an error. The connector cannot detect this: the person sees only
the records SAP allows.

## By tool

| Tool | Service Layer entity (table) | SAP authorization (read only) | If missing |
|---|---|---|---|
| `list_recent_activities`, `get_activity` | `Activities` (OCLG) | Business Partners → Activity | Permission error |
| | `ActivityTypes` (OCLT) | Administration → Setup → Business Partners → Activities → Activity Types | Type as `n (code)` |
| | `ActivitySubjects` (OCLS) | Administration → Setup → Business Partners → Activities → Activity Subjects | Subject as `n (code)` |
| | `EmployeesInfo` (OHEM): first, middle and last name | Human Resources → Employee Master Data | Assigned employee as `n (code)` |
| | `BusinessPartners` (OCRD): code and name | Business Partners → Business Partner Master Data | Partner name as `C0001 (code)` |
| | `Users` (OUSR): user name | Administration → Setup → General → Users | "Assigned to" and "Assigned by" as `n (code)` |
| `get_employee` | `EmployeesInfo` (OHEM): first and last name only | Human Resources → Employee Master Data | Permission error |
| `list_production_orders`, `get_production_order` | `ProductionOrders` (OWOR, WOR1) | Production → Production Order | Permission error |
| `operator_hours_report` | `Activities` (OCLG) | Business Partners → Activity | Permission error |
| | `ActivityTypes`, `ActivitySubjects`, `EmployeesInfo` | The same as above | Area, subject and operator as `n (code)`. An `area` or `operator` filter **by name** finds no match; **by code** still works |
| | `ProductionOrders` (OWOR): number, item, description, lot | Production → Production Order | The report does not fail: hours are shown anyway, tasks linked to an order show only the activity's document number (no item, description or lot) and `warnings` says once "no permission to see production orders; hours are shown without their data" |

| `get_item_inventory`, `list_inventory` | `Items` (OITM, OITW): quantities per warehouse | Inventory → Item Master Data | Permission error |
| | `Items`: cost (`AvgStdPrice`, `StandardAveragePrice`) | Whatever SAP applies to item cost for that user (for example "Display Item Cost" or the cost field in Item Master Data; confirm it in your installed version) | The tool **does not fail**: it shows quantities without cost or value and `warnings` says once "no permission to see costs: quantities are shown without cost or value" |
| | `Warehouses` (OWHS): name | Inventory → Setup → Warehouses (or Administration → Setup → Inventory → Warehouses) | Warehouse as `MAIN (code)` and a single warning |
| | `ItemGroups` (OITB): name | Administration → Setup → Inventory → Item Groups | Group as `100 (code)` and a single warning. An `item_group` filter **by name** does not find the group; **by number** still works |
| `list_item_batches`, `find_batch`, `list_expiring_batches` | `BatchNumberDetails` (OBTN): status, dates, attributes | Inventory → Item Transactions → Batch Numbers (batch details) | Permission error (batches are the main object; no query runs) |
| | `SQLQueries('MCP_INV_BATCH_*')/List`: quantity per batch and warehouse (OBTQ, OBTN) | None of its own: any Service Layer user can run them, superuser or not. They must be **registered** in SAP (`scripts/register_queries.py --apply`) | If they are not registered: error "Query … is not registered in SAP" |
| | `Items`, `Warehouses`: names; `Items`: average cost (`list_item_batches` only) | The same as above | Names as `X (code)`; no cost, with a warning |
| `get_item_inventory`, `list_inventory`, `list_item_batches` (items valued by batch) | `SQLQueries('MCP_INV_BATCH_COST')/List`: total cost and total quantity of the warehouse journal per item and warehouse (OINM, OITM) | SAP must show the user the cost in `Items` (see "Inventory costs"). The tables must also be allowed in the Service Layer (`b1s_sqltable.conf`) and the query registered | No cost permission: quantities without cost and the warning "no permission to see costs…"; the query **does not run**. Query not registered or table not allowed: no cost and a warning with the cause |
| `list_batch_cost_movements` | `BatchNumberDetails` (batch permission) and `SQLQueries('MCP_INV_BATCH_MOVES')/List`: movements with cost (OINM, OITM, OITL, ITL1, OBTN, OWOR) | Batches, and SAP must show the user the cost in `Items`. Tables allowed in the Service Layer and query registered | No batch permission: permission error. No cost permission: no movements and the warning "no permission to see costs: SAP does not show you item costs, so movements with cost are not read"; the query **does not run** |

| `operator_bonus_report`, `operator_quality_report`, `responsible_team_report` | `EmployeesInfo` (OHEM) **with the level field** of the bonus rules (plus code, user and name) | Human Resources → Employee Master Data | Error "No permission to see bonuses: your SAP user cannot read the employees' level (an HR permission in SAP).": the tool computes **nothing** if SAP refuses the read or does not return the level field |
| | `Activities` (OCLG), `ActivitySubjects` (OCLS) | Business Partners → Activity; Activity Subjects | Permission error / subject without a name (the activity does not count) |
| | `ProductionOrders` (OWOR): number, item, lot | Production → Production Order | Error "No permission to read production orders." |
| | `Items` (OITM): stage and weeks | Inventory → Item Master Data | Permission error |
| | User tables of the rules (`U_<TABLE>` without an object; the table with a registered object is read through the object's code) | None of its own for tables without an object; for the table with an object, the authorization of that user-defined object, if one was defined | Error "No permission to read the user table …" |
| `get_activity` (follow-ups) | `Activities` filtered by previous activity | Business Partners → Activity | No `follow_ups` list |

User fields (U_) of activities, orders, items, warehouses and batches have no
separate authorization: they come with the object.

### Bonuses

- The bonus permission is SAP's human resources permission: before computing,
  the connector reads `EmployeesInfo` with the level field **using the
  user's own session**. If SAP refuses it or does not return the field, the
  answer is that the user has no permission to see bonuses. The same applies
  to `operator_quality_report`.
- Of the employees, only **code and name** are returned; the level, the SAP
  user and any other data are used for the calculation and are not returned.
- The rules (tables, fields, levels, subjects, thresholds, bonus tables and
  optional corrections) live in a local file outside the repository
  (`[bonus] rules_file`); the repository ships an invented example in
  `sample_data/bonus_rules.example.toml`.
- Check fields and access without reading business data:
  `scripts/check_bonus.py --table <TABLE> ... --level-field <U_field>`
  (`--user <SAP_USER> --access-only` for another user).

### Inventory costs

- SAP controls costs: the connector shows the cost only if it comes in the
  standard `Items` entity for that user. There are no custom cost lists.
- Stored queries (SQLQueries) read the tables directly and do **not** apply
  the user's cost authorization. That is why:
  - the quantity queries (`MCP_INV_BATCH_BY_ITEM`, `_BY_NUMBER`,
    `_EXPIRING`) never return costs;
  - the two queries with cost (`MCP_INV_BATCH_COST`, `MCP_INV_BATCH_MOVES`)
    run only after checking, **with the user's own session**, that SAP shows
    the user the average cost (`AvgStdPrice`) in `Items` for items valued by
    average with stock (at least one other than zero). If SAP hides it,
    refuses it or returns zero, they do not run and the user gets the
    warning. The result is kept in the session (one check per session).
- Items **valued by batch**: their average cost in `Items` is 0. No Service
  Layer entity provides their cost; it comes from `MCP_INV_BATCH_COST`, which
  sums the warehouse journal (OINM) per item and warehouse: unit cost = total
  cost (`TransValue`) / total quantity (receipts − issues). The warehouse
  value is then the one of the stock audit report, including value-only lines
  without a batch (for example, production order costs). Each batch is shown
  with that unit cost (value = batch quantity × cost). If the journal quantity
  does not match the warehouse stock, that warehouse is shown without a value
  and with a warning.
- `ParamList`: the Service Layer URL-decodes it, so the `%` wildcard is sent
  as `%25` (otherwise SAP answers "Parameter error").
- In `list_item_batches`, the cost of a batch of an item **not** valued by
  batch is the item's average cost in that warehouse.
- `run_approved_query` (free queries from the catalog) is **never** exposed
  in organization mode; the inventory tools run only the five `MCP_INV_*`
  queries.
- Service Layer tables: SQLQueries can read only the tables that the Service
  Layer server allows in `b1s_sqltable.conf`. If `OINM` (or another table of
  the queries) is not allowed, SAP rejects the registration of the two queries
  with cost ("Table '…' not accessible") until the Service Layer
  administrator adds it.

## At sign-in

After the login, the connector reads the user's own record
(`GET /Users`, fields `UserCode` and `Superuser`) to refuse superusers. If SAP
does not let the user read it (without the
*Administration → Setup → General → Users* authorization), the login **does
not fail**: only `blocked_users` and `allowed_users` apply, and the audit log
records `superuser_check: "unavailable"` in `login_ok`. For the superuser
check to work for everyone, give "Read Only" on Users.

## Recommended minimum set

For every organization mode tool to show names and not fail, with
"Read Only":

1. Business Partners → Activity
2. Business Partners → Business Partner Master Data
3. Activity Types and Activity Subjects (Administration → Setup → Business Partners → Activities)
4. Human Resources → Employee Master Data
5. Production → Production Order
6. Administration → Setup → General → Users
7. Inventory → Item Master Data (and, if the user must see costs, the item
   cost authorization)
8. Warehouses and Item Groups (Administration → Setup → Inventory)
9. Batch Numbers (batch details), for the batch tools (and the item cost
   authorization, if the user must see batch costs or
   `list_batch_cost_movements`)

If you remove a tool from `[org] tools`, you can remove the authorization
that only that tool uses.
