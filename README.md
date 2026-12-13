# SAP Business One MCP server

Read-only access to SAP Business One for AI assistants, through the Service
Layer, with each person signed in as their own SAP user.

[![CI](https://github.com/Edugar97/sap-b1-mcp/actions/workflows/ci.yml/badge.svg)](https://github.com/Edugar97/sap-b1-mcp/actions/workflows/ci.yml)
[![Python 3.12+](https://img.shields.io/badge/python-3.12%2B-blue)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)
[![SAP access: read-only](https://img.shields.io/badge/SAP%20access-read--only-informational)](#safety-model)

## Context

This is an [MCP](https://modelcontextprotocol.io) server that lets Claude and
other MCP clients answer questions about SAP Business One data: inventory and
batches, sales orders, activities, production orders, hours per operator and
bonus reports.

It has been in production since December 2026 at an agro-industrial company in
El Salvador, in a pilot with 5 users, on the company's production database. It
was validated against the company's SAP reports:

- the inventory value matched the stock audit report;
- the hours of one day matched the company's procedure;
- the bonus report matched in 41 of 41 rows, with differences of 0.01 from
  rounding.

This public version is generic. All data in it is invented, for a fictional
company called *Verdant Labs*. You can run everything without
SAP, without network access and without credentials.

## Highlights

- **Read-only by design.** The Service Layer client refuses every request
  except `GET` and `POST` to the `List` action of an approved `MCP_` query.
- **Each person uses their own SAP user.** In organization mode every call runs
  in that person's Service Layer session, so SAP applies their own
  authorizations.
- **OAuth 2.1 with its own sign-in page.** Dynamic client registration, PKCE,
  no refresh tokens, a per-user login lockout that stops before SAP's own
  lockout, and no passwords stored.
- **No open inbound ports.** The server listens on `127.0.0.1` only and is
  published through Cloudflare Tunnel.
- **Audit trail.** Organization mode writes one JSONL line per sign-in, tool
  call and session event, without passwords, tokens or returned data.
- **Full simulated mode.** A local Service Layer simulator and invented sample
  data run the demo and the 687 automated tests with no network.

## Contents

- [Demo](#demo)
- [Quick start (simulated mode)](#quick-start-simulated-mode)
- [Try organization mode locally](#try-organization-mode-locally)
- [Architecture](#architecture)
- [Tools](#tools)
- [Safety model](#safety-model)
- [Configuration](#configuration)
- [Deploying for an organization](#deploying-for-an-organization)
- [Connecting to a real SAP Business One](#connecting-to-a-real-sap-business-one)
- [Data files](#data-files)
- [Tests](#tests)
- [Project layout](#project-layout)
- [Limitations and next steps](#limitations-and-next-steps)
- [Documentation](#documentation)
- [License](#license)
- [Author](#author)

## Demo

![Demo](docs/demo.gif)

The recording runs in simulated mode with invented data. Run
[`scripts/demo_simulated.py`](scripts/demo_simulated.py) to see the tools
work against the simulator.

## Quick start (simulated mode)

Requirements: Python 3.12 or later.

Windows (PowerShell):

```powershell
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
.venv\Scripts\python scripts\demo_simulated.py
```

Linux and macOS:

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python scripts/demo_simulated.py
```

The demo uses [`config.example.toml`](config.example.toml) as it is
(`[service_layer] mode = "simulated"`, data in `sample_data/`). It calls the
tools directly and prints each result:

- staff tools: item search, inventory per warehouse, open sales orders, one
  sales order, recent activities, an approved query and plant availability;
- a customer flow: identify a customer by name and by NRC (tax registration
  number), check availability, preview a quotation, reserve it in a local
  file, and reach the per-session limit (`contact_sales`).

A customer availability check answers per week (`available`) and for the
whole request (`available_for_full_request`). In the "30,000/week" step some
weeks can be available on their own while the full request is not: each
accepted week uses up stock that later weeks also need.

### Use it from an MCP client (stdio)

The stdio server is `src/server.py`. It reads the file in
`SAP_B1_MCP_CONFIG`, or `config.toml` in the project root when the variable is
not set.

Register it in Claude Code from the project folder.

Windows (PowerShell):

```powershell
claude mcp add sap-b1 -e SAP_B1_MCP_CONFIG="$PWD\config.example.toml" -- "$PWD\.venv\Scripts\python.exe" "$PWD\src\server.py"
```

Linux and macOS:

```bash
claude mcp add sap-b1 -e SAP_B1_MCP_CONFIG="$PWD/config.example.toml" -- "$PWD/.venv/bin/python" "$PWD/src/server.py"
```

Other MCP clients (for example Claude Desktop) take the same command in their
JSON configuration. Use absolute paths:

```json
{
  "mcpServers": {
    "sap-b1": {
      "command": "C:\\path\\to\\sap-b1-mcp\\.venv\\Scripts\\python.exe",
      "args": ["C:\\path\\to\\sap-b1-mcp\\src\\server.py"],
      "env": { "SAP_B1_MCP_CONFIG": "C:\\path\\to\\sap-b1-mcp\\config.example.toml" }
    }
  }
}
```

Then ask, for example: "Which open sales orders are due first?" or "Show the
stock of SAMPLE-NUR-01 per warehouse."

## Try organization mode locally

Organization mode is the remote connector: MCP over Streamable HTTP with
OAuth 2.1 and a sign-in page. [`org.example.toml`](org.example.toml) runs it
in simulated mode on `127.0.0.1:8790`.

1. Start the server.

   Windows (PowerShell):

   ```powershell
   .venv\Scripts\python -m src.org.app --config org.example.toml
   ```

   Linux and macOS:

   ```bash
   .venv/bin/python -m src.org.app --config org.example.toml
   ```

2. In another terminal, add it to Claude Code:

   ```bash
   claude mcp add --transport http sap-b1-demo http://127.0.0.1:8790/mcp
   ```

3. Inside Claude Code, run `/mcp`, select `sap-b1-demo` and sign in. The
   browser opens the sign-in page. Use a demo user from
   [`sample_data/sim_users.json`](sample_data/sim_users.json):

   | User | Password |
   |---|---|
   | `ana.demo` | `Demo-Ana-2026` |
   | `luis.demo` | `Demo-Luis-2026` |

4. Ask, for example: "List the released production orders", "Which batches
   expire between January and March 2027?" or "Show the Level A bonus report
   for June 2026". The sample data has a bonus block for June 2026, so the
   three bonus tools return results in simulated mode.

5. Stop the server with Ctrl+C.

`org.example.toml` sets `allow_localhost_redirects = true` so that Claude Code
can use a `http://localhost` redirect URI. This is for development only: keep
it `false` on a real deployment. The demo writes its audit trail and lockout
state to `demo_state/` (git-ignored). After each sign-in the log shows
"Could not read the SAP user record after login": the simulator does not serve
the user record used for the superuser check, so only `blocked_users` /
`allowed_users` apply. That is expected here.

You can also open
`http://127.0.0.1:8790/.well-known/oauth-authorization-server` in a browser to
see the OAuth metadata.

## Architecture

### Local mode (stdio)

```mermaid
flowchart LR
    client["MCP client<br/>(Claude Code, Claude Desktop, IDE)"] -->|"stdio (MCP)"| server["MCP server<br/>src/server.py"]
    server --> local["Local files<br/>availability snapshot, price list,<br/>demo reservations and counters"]
    server --> sl["Read-only Service Layer client<br/>src/service_layer.py"]
    sl -->|"mode = live<br/>HTTPS, GET only*"| sap[("SAP Business One<br/>Service Layer")]
    sl -->|"mode = simulated<br/>in-process, no network"| sim["Service Layer simulator<br/>src/simulator/ + sample_data/"]
```

\* Plus `POST` to the `List` action of approved `MCP_` queries.

### Organization mode (remote connector)

```mermaid
flowchart LR
    claude["Claude<br/>(web, desktop, mobile, Claude Code)"] -->|"HTTPS"| edge["Cloudflare edge<br/>WAF rules, login rate limit"]
    edge -->|"Cloudflare Tunnel<br/>outbound connection only"| tunnel["cloudflared<br/>on the same server"]
    subgraph org["Organization server: src/org/app.py, 127.0.0.1 only"]
        oauth["OAuth 2.1<br/>registration, PKCE, tokens"]
        login["Sign-in page<br/>/login"]
        sessions["Per-user sessions<br/>in memory"]
        mcp["MCP endpoint /mcp<br/>15 read-only tools"]
        audit["Audit trail<br/>daily JSONL files"]
    end
    tunnel -->|"HTTP to 127.0.0.1"| org
    sessions -->|"HTTPS, TLS verified with ca_bundle<br/>one Service Layer session per user"| sap[("SAP Business One<br/>Service Layer")]
```

The WAF and rate-limiting rules are configured in Cloudflare, not in this
repository. See [docs/remote-deployment.md](docs/remote-deployment.md). The
sign-in flow step by step is in
[docs/org-mode-design.md](docs/org-mode-design.md#33-flow).

## Tools

The tool set depends on the mode:

| Mode | How it runs | Tools |
|---|---|---|
| stdio | `src/server.py`, `customer_mode = false` (default) | 29 |
| stdio, customer mode | `src/server.py`, `customer_mode = true` | 28 (removes `check_plant_availability`) |
| Organization | `python -m src.org.app` | 15 (`ELIGIBLE_TOOLS` in [`src/org/config.py`](src/org/config.py)); `[org] tools` can only narrow the list |

All tools are read-only in SAP. Only the two demo reservation tools write, and
only to a local file.

### Inventory and batches

| Tool | What it returns | stdio | Org |
|---|---|---|---|
| `search_items` | Items whose code or name contains a text. | Yes | No |
| `get_item` | Item master data and total quantities. | Yes | No |
| `get_item_inventory` | One item (by code or name) per warehouse: in stock, committed, ordered, available, average cost and value, with totals. | Yes | Yes |
| `list_inventory` | Stock list by warehouse, item group or text, ordered by value, quantity or item, with totals and `has_more`. | Yes | Yes |
| `list_item_batches` | Batches of an item per warehouse: quantity, committed, status, dates and user fields. | Yes | Yes |
| `find_batch` | Where a batch number is. | Yes | Yes |
| `list_expiring_batches` | Batches with stock that expire in a date range. | Yes | Yes |
| `list_batch_cost_movements` | Stock movements of batch-managed items with cost in a date range (at most `[inventory] max_movement_days`), with totals per item and warehouse. | Yes | Yes |

Batch quantities come from the `MCP_INV_BATCH_*` queries of
[`queries/catalog.toml`](queries/catalog.toml), which must be registered in
SAP. Items valued by batch get their cost from the warehouse journal
(`MCP_INV_BATCH_COST`). Costs appear only for users that SAP shows item costs
to. Details: [docs/sap-authorizations.md](docs/sap-authorizations.md#inventory-costs).

### Sales and business partners

| Tool | What it returns | stdio | Org |
|---|---|---|---|
| `get_business_partner` | A customer or vendor with balances; optionally tax-ID and user-defined fields. | Yes | No |
| `list_open_sales_orders` | Open sales orders with filters (customer, due dates, overdue), sorting and paging. | Yes | No |
| `get_sales_order` | Every header and line field of one sales order. | Yes | No |
| `check_plant_availability` | Weekly plant availability by sales stage, with quantities (staff view). | Yes, not in customer mode | No |

### Activities, production and people

| Tool | What it returns | stdio | Org |
|---|---|---|---|
| `list_recent_activities` | Activities (calls, meetings, tasks, notes) with names instead of codes, filtered by start date. | Yes | Yes |
| `get_activity` | One activity, with its follow-ups or its main activity. | Yes | Yes |
| `get_employee` | Employee identification fields. | Yes | Yes, first and last name only |
| `list_recent_employees` | Most recently registered employees. | Yes | No |
| `list_production_orders` | Production orders filtered by status, item and due, posting or start date. | Yes | Yes |
| `get_production_order` | One production order with its components. | Yes | Yes |
| `operator_hours_report` | Hours per operator from task activities (by operator, by operator and activity, or detail), with production order data, hours by category and duration checks. | Yes | Yes |
| `operator_bonus_report` | Per operator of one bonus level: productivity, quality, factor and bonus, and the reason when there is none. `compare_corrections=true` shows how optional rule corrections would change the figures. | Yes | Yes |
| `operator_quality_report` | Quality per operator by stage, lot or activity, with losses and follow-ups. | Yes | Yes |
| `responsible_team_report` | Per team lead: hours, productivity, quality and their bonuses. | Yes | Yes |

The three bonus tools need SAP's HR permission to read the employees' level,
and the rules in `[bonus] rules_file` (example:
[`sample_data/bonus_rules.example.toml`](sample_data/bonus_rules.example.toml)).
The labels of activity and inventory fields come from the dictionaries in
`[activities]` and `[inventory]` (examples in `sample_data/*.example.toml`).

### Approved queries

| Tool | What it does | stdio | Org |
|---|---|---|---|
| `list_approved_queries` | Lists the approved SQL queries of `queries/catalog.toml`. | Yes | No |
| `run_approved_query` | Runs one approved query with typed, validated parameters. | Yes | No |

### Customer-facing tools (stdio only)

| Tool | What it does |
|---|---|
| `identify_customer` | Identifies the customer by NRC or company name. Never asks for an SAP code and never reveals other customers. |
| `check_availability_for_customer` | Answers only *available / not available* for exactly the weeks and quantities requested. No figures, no alternative weeks. |
| `preview_sales_quotation` | A quotation **preview** priced from the local price list. Nothing is created in SAP. |
| `reserve_demo_availability` | Demo only: reserves an accepted preview in a local CSV file. |
| `reset_demo_reservations` | Demo only: clears those local reservations. |

## Safety model

**Both modes**

- **Read-only in SAP.** The client refuses every non-GET request except `POST`
  to the `List` action of an approved query whose code starts with `MCP_`
  (sign-in and sign-out use their own session calls). Quotation previews are
  never sent to SAP.
- **Approved queries only.** Each query in `queries/catalog.toml` is a single
  `SELECT`, and every parameter is typed and validated before it reaches SAP.
  The server never registers queries in SAP: a person does it by hand with
  `scripts/register_queries.py`.
- **TLS.** Use `[service_layer] ca_bundle` with your Service Layer certificate.
  `verify_tls = false` is for throwaway local tests only; organization mode
  logs a warning when it is off.

**stdio mode**

- One dedicated SAP user for the server. Its password lives in the OS
  credential manager (`keyring`), never in files, logs or error messages.
- **Customer mode** (`customer_mode = true`) removes `check_plant_availability`.
  The customer tools:
  - answer only yes or no, for exactly what the customer asked;
  - identify a customer only when exactly one matches; otherwise they ask for
    the NRC without revealing names, codes or match counts;
  - name products only with the `product_name` of the price list;
  - allow 2 availability checks or previews per customer per server session
    (then `contact_sales`) and `max_checks_per_customer_per_day` checks per day
    (then `limit_reached`).

**Organization mode**

- **Per-user SAP sessions.** Each person signs in with their own SAP user. SAP
  applies that user's authorizations to every call; there is no shared
  client. See [docs/sap-authorizations.md](docs/sap-authorizations.md).
- **Allowlist.** Only the 15 eligible tools exist, fixed in code.
  `get_employee` asks SAP for first and last name only. Approved queries and
  customer tools are not available.
- **OAuth 2.1.** Dynamic client registration, PKCE S256, 256-bit single-use
  authorization codes, opaque access tokens and no refresh tokens. Redirect
  URIs are limited to Claude's callbacks by default.
- **Who may sign in.** `blocked_users` (default `["manager"]`),
  `allowed_users`, and SAP superusers refused unless listed in
  `allowed_superusers`.
- **Login lockout.** After `login_max_failures_per_user` consecutive logins
  rejected by SAP (default 3, at most 4) the connector stops sending that
  user's attempts to SAP, before SAP's own lockout. The lock has no expiry: a
  successful login or `scripts/unlock_user.ps1` resets it. A per-IP limit
  blocks an address for 15 minutes after 10 failures in 15 minutes (defaults).
- **No passwords stored.** The password is used once to open the Service
  Layer session and then discarded. Sessions live in memory only; a restart
  closes them all.
- **Audit trail.** One JSONL file per day in `[org] audit_dir`, kept
  `audit_retention_days` (default 90). It records sign-ins, refusals, lockouts,
  tool calls (tool, parameters, result, row count, duration) and session
  events. It never stores passwords, tokens, codes, cookies or returned data.
- **Local only.** The server always binds to `127.0.0.1`; there is no host
  option.

## Configuration

Everything is in one TOML file. Set its path with `SAP_B1_MCP_CONFIG` (stdio)
or `--config` (organization mode); the default is `config.toml` in the project
root (git-ignored).

| File | Use |
|---|---|
| [`config.example.toml`](config.example.toml) | Full reference, every section commented. Runs as it is in simulated mode. Copy it to `config.toml` for a real SAP. |
| [`org.example.toml`](org.example.toml) | Organization mode in simulated mode on `127.0.0.1:8790`, with every eligible tool. For local tests only. |

| Section | Purpose |
|---|---|
| `[service_layer]` | `mode = "live"` or `"simulated"`; URL, company database, user, TLS and timeout for live mode. |
| `[availability]` | Snapshot provider, customer mode, local demo files and the daily check limit. |
| `[availability.columns]` | Logical name → column header of your availability export. |
| `[availability.items]` | Sales stage (`lab`, `greenhouse`, `nursery`) → SAP item code. |
| `[pricing]` | Path of the price-list workbook. |
| `[org]` | Organization mode: public URL, port (default 8765), tool allowlist, redirect URIs, sessions, lockout, sign-in rules, audit folder. |
| `[org.login]` | Optional texts of the sign-in page. `config.example.toml` has a commented Spanish localization example. |
| `[activities]` | Path of the activity field dictionary. |
| `[inventory]` | Path of the inventory field dictionary and `max_movement_days`. |
| `[bonus]` | Path of the bonus rules. Without it the bonus tools answer that bonuses are not configured. |
| `[operator_hours]` | Range limits, production order link, quantity fields and subject multipliers of `operator_hours_report`. |
| `[customers]` | `nrc_field`: Service Layer field of the business partner that holds the NRC. |

In `config.example.toml` and `org.example.toml`, `[org] tools` lists all 15
organization-mode tools; remove any you do not want to expose.

Availability providers (`[availability] provider`):

| Provider | Source |
|---|---|
| `csv` | An exported weekly snapshot (`csv_path`). |
| `sample` | Invented weeks generated relative to today on every load (fixed seed), so the demo never expires. |
| `simulated` | Simple random numbers, kept for backwards compatibility. |

## Deploying for an organization

A real deployment runs organization mode on a Windows server next to SAP:

1. A private configuration file outside the repository, with `mode = "live"`,
   the Service Layer URL, `ca_bundle` and the `[org]` section.
2. The Windows service `SapB1McpOrg` (`scripts/org_service.py`, pywin32) under
   a virtual service account without administrator rights, listening on
   `127.0.0.1:8765`.
3. A named Cloudflare Tunnel to that port, so no inbound port is opened.
4. Cloudflare WAF rules that accept `/mcp`, `/token`, `/register`, `/revoke`
   and `/.well-known/*` only from
   [Anthropic's outbound IP ranges](https://platform.claude.com/docs/en/api/ip-addresses),
   plus a rate limit on the sign-in page.
5. Each person adds the connector in Claude and signs in with their SAP user.

Step-by-step guide: [docs/remote-deployment.md](docs/remote-deployment.md).
Day-to-day operation (sessions, unlocking users, updates, certificates):
[docs/operations.md](docs/operations.md).

## Connecting to a real SAP Business One

This section is for the stdio server. For organization mode, see
[Deploying for an organization](#deploying-for-an-organization).

1. Create a dedicated, least-privilege SAP user for the server.
2. Copy `config.example.toml` to `config.toml`. Set `mode = "live"` and fill in
   `base_url`, `company_db` and `username`. Prefer `ca_bundle` over disabling
   TLS verification.
3. Store the password in the OS credential manager:

   ```powershell
   .venv\Scripts\python -m src.config set-credentials --company-db MY_COMPANY_DB --user mcp_readonly
   ```

4. Check the connection:

   ```powershell
   .venv\Scripts\python scripts\check_connection.py --user SAP_USER --item ITEM-CODE
   ```

5. Register the approved queries in SAP. Review the dry run first, then apply:

   ```powershell
   .venv\Scripts\python scripts\register_queries.py --user SAP_USER
   .venv\Scripts\python scripts\register_queries.py --user SAP_USER --apply
   ```

   Every script that talks to SAP (`check_*.py`, `register_queries.py`)
   requires `--user`, always asks for that user's password and never reads
   stored passwords. If SAP rejects the login, it stops at once without
   retrying, so the account does not get closer to SAP's lockout. Run them in
   a separate console, not from an AI assistant's shell.

6. Point `[availability]` to your exported snapshot (`provider = "csv"`) and
   map its column headers in `[availability.columns]`. Point `[pricing]` to
   your price list and set `[customers] nrc_field`.
7. Keep your real field dictionaries and bonus rules outside the repository
   and point `[activities]`, `[inventory]` and `[bonus]` to them.

Keep real exports in `data/` (git-ignored). The SAP authorizations each tool
needs are in [docs/sap-authorizations.md](docs/sap-authorizations.md).

## Data files

### Availability snapshot (CSV)

One row per week. For every sales stage the server needs the weekly
projection, the contracted quantity and the cumulative balance (which can be
negative). Extra columns are ignored. The sample file
[`sample_data/availability_snapshot.csv`](sample_data/availability_snapshot.csv)
shows the format:

```text
year,week,lab_projection,lab_contracted,lab_cumulative,greenhouse_gross_projection,...
```

Available to promise for a week is the **minimum** cumulative balance from
that week to the end of the horizon, floored at zero: promising more would
leave a later week short.

### Price list (XLSX)

Three sheets are read (any other sheet is ignored):

| Sheet | Columns |
|---|---|
| `list_prices` | `valid_from`, `stage`, `product_name`, `list_price_usd` |
| `discount_bands` | `contract_type` (`eventual`, `1_year`, `5_years`), `min_qty`, `max_qty` (empty = no upper limit), `discount_pct` |
| `rules` | `key`, `value`, `note`; `eventual_to_annual_threshold` is required |

Pricing rules:

- **List price:** the stage's row with the latest `valid_from` on or before
  the quotation date.
- **Discount band volume:** the order total for `eventual`; plants per year
  for `1_year` and `5_years`.
- **Large eventual orders:** an eventual order above
  `eventual_to_annual_threshold` uses the `1_year` bands.
- **Unit price:** `list_price × (1 − discount_pct)`, not rounded.

Only the band that applies is ever returned.

### Sample data

`sample_data/` holds the invented *Verdant Labs* data for simulated mode:
items, warehouses and batches, six customers (including long cooperative names
and two that share a word), two vendors, 20 sales orders, 77 activities, 22
production orders, employees, the two demo users, the price list, example
dictionaries and bonus rules, and a reference availability snapshot. Of
those, a separate bonus block has 6 employees, 4 production orders (lots `B-0601` to
`B-0604`), 17 activities (main activities in May 2026, tasks and quality
follow-ups in June 2026), and `user_tables.json`: the user tables that
the bonus tools read (`U_TARGETS`, `U_WEEKS`, `STAGES` and `U_LEADS`). Report
June 2026 (`2026-06-01` to `2026-06-30`) to see bonus results.
Regenerate it with:

```powershell
.venv\Scripts\python scripts\build_sample_data.py
```

## Tests

The suite has 687 tests. It runs in simulated mode: any connection to a
non-loopback address and any read of the OS credential manager fails the test
run.

```powershell
.venv\Scripts\python -m pytest -q
```

```bash
.venv/bin/python -m pytest -q
```

Organization mode is tested end to end in process (register → authorize →
sign in → token → `/mcp`), including user isolation, session limits,
keepalive and expiry, the allowlist and the login lockout. A sentinel password
is checked to appear in no log, response, audit line or session object.

`tests/test_no_forbidden_terms.py` fails if a term listed in
`tests/forbidden_terms.py` appears anywhere in the repository (case- and
accent-insensitive, `.xlsx` contents included). Use that list to keep private
names out of the public code. To publish, export a clean copy:

```powershell
.venv\Scripts\python scripts\export_public.py C:\path\to\public-copy
```

It copies only publishable files and leaves out private data, configuration,
caches, logs and data files outside `sample_data/` and `tests/fixtures/`. The
private term list is replaced with an empty template, and every exported file
is scanned with the private list.

CI ([`.github/workflows/ci.yml`](.github/workflows/ci.yml)) runs the suite and
the simulated demo on Ubuntu and Windows with Python 3.12, 3.13 and 3.14, plus
a secret scan.

## Project layout

```text
src/
  server.py            stdio MCP server and tools
  readonly_tools.py    read-only tools shared by stdio and organization mode
  service_layer.py     read-only Service Layer client (shared and per-user)
  client_factory.py    live or simulated client
  config.py            configuration and credentials
  inventory.py         inventory, batches and cost per warehouse
  inventory_fields.py  inventory field dictionary
  activity_fields.py   activity field dictionary
  activity_names.py    names instead of codes in activities
  operator_hours.py    hours per operator
  bonus.py             productivity, quality and bonus reports
  bonus_rules.py       bonus rules loader
  availability.py      snapshot providers and available-to-promise logic
  pricing.py           price list loading and quotation pricing
  quotation.py         quotation preview
  customers.py         customer identification by NRC or name
  queries.py           approved query catalog and parameter validation
  reservations.py      local demo reservations
  usage.py             daily check counter
  script_login.py      sign-in of the command-line scripts
  org/                 organization mode
    app.py             builds and runs the HTTP server
    config.py          [org] settings and ELIGIBLE_TOOLS
    provider.py        OAuth 2.1 authorization server provider
    login.py           sign-in page
    templates/         neutral login.html
    sessions.py        tokens and per-user Service Layer sessions
    maintenance.py     keepalive, expiry and session administration
    rate_limit.py      per-IP login limit
    lockout.py         per-user login lockout (on disk)
    audit.py           JSONL audit trail
    audit_summary.py   daily error summary of the audit trail
    cert_check.py      Service Layer certificate expiry watch
  simulator/           Service Layer simulator, OData interpreter, sample snapshot
queries/               approved SQL queries (catalog.toml + .sql files)
scripts/               demo, checks, query registration, Windows service and admin scripts
sample_data/           invented data for simulated mode
docs/                  design, deployment, operations and SAP authorizations
tests/                 test suite and invented fixtures
```

## Limitations and next steps

- **Availability is a snapshot, not a live read.** Availability is computed
  outside the Service Layer, so the server reads an exported CSV and warns
  when the snapshot is older than `max_age_days`. Next step: a scheduled
  export or a read-only view exposed through an approved query.
- **No writes to SAP.** Quotations are previews and "reservations" are a local
  demo file. Next step: create real documents only as **drafts** that a person
  reviews and approves in SAP, behind a separate tool with explicit
  confirmation.
- **Audit trail in organization mode only.** The stdio server writes only
  warnings to stderr.
- **Customer mode is not a separate server.** It removes only
  `check_plant_availability`; the other staff tools stay registered. A
  customer-facing deployment needs its own instance with a narrower tool set.
- **Inferring quantities with repeated questions.** The customer tools never
  return figures, but a determined user could try to infer them with many
  yes/no questions. Mitigations: only exactly what was asked is checked, no
  alternative weeks are suggested, the customer must be identified first, and
  the limits count per customer (2 per server session, plus a daily limit).
  Next steps: persist the session limits, add per-channel limits and hand the
  conversation to a sales advisor sooner.
- **Organization mode keeps state in memory.** A restart closes every session
  and forgets OAuth client registrations; people reconnect and Claude
  registers again on its own. There are no refresh tokens.
- **OAuth metadata comes from the MCP SDK.** It advertises the `refresh_token`
  grant (refresh requests are refused) and lists no `none` auth method for the
  token endpoint, although public clients with PKCE work. A public client
  cannot call `/revoke`; its token simply expires (`max_token_hours`).
- **No approved queries in organization mode.** `run_approved_query` is
  stdio-only; the inventory tools run only the fixed `MCP_INV_*` queries.
- **The service wrapper is Windows-only.** `scripts/org_service.py` and the
  admin scripts (`*.ps1`) target Windows (`requirements.txt` installs `pywin32`
  on Windows only).
- **The simulator ignores case in text search.** `search_items` is
  case-sensitive on a real Service Layer, as its description says, but the
  simulator matches any case.
- **Field names to confirm on each installation.** Production order and
  activity fields follow the Service Layer documentation. Confirm them with
  `scripts/check_metadata.py` before using a real SAP.

## Documentation

| Document | Content |
|---|---|
| [docs/remote-deployment.md](docs/remote-deployment.md) | Step-by-step deployment of organization mode with Cloudflare Tunnel. |
| [docs/org-mode-design.md](docs/org-mode-design.md) | Design of organization mode: OAuth flow, sessions, sign-in page, lockout, audit trail. |
| [docs/operations.md](docs/operations.md) | Running the Windows service: install, update, sessions, unlocking users, certificates. |
| [docs/sap-authorizations.md](docs/sap-authorizations.md) | SAP authorizations each tool needs and what happens when one is missing. |

## License

[MIT](LICENSE) © 2026 Raúl Eduardo García Cuéllar.

## Author

**Raúl Eduardo García Cuéllar**

[![LinkedIn](https://img.shields.io/badge/LinkedIn-0A66C2?style=flat&logo=linkedin&logoColor=white)](https://www.linkedin.com/in/raúl-eduardo-garcía-cuéllar-5843bb40a/)
[![GitHub](https://img.shields.io/badge/GitHub-Edugar97-181717?style=flat&logo=github&logoColor=white)](https://github.com/Edugar97)
