# Deploying organization mode

This guide publishes organization mode as a remote connector for Claude. Each person signs in with their own SAP Business One user, and the server runs as a Windows service behind a Cloudflare Tunnel.

The examples use the domain `mcp.example.com` and the private folder `C:\srv`. Replace them with your own values.

## Try it locally first

[`org.example.toml`](../org.example.toml) runs organization mode on your machine in simulated mode, with the invented data in `sample_data/`. It needs no SAP, no tunnel and no stored passwords.

```powershell
.venv\Scripts\python -m src.org.app --config org.example.toml
```

```bash
.venv/bin/python -m src.org.app --config org.example.toml
```

The server listens on `http://127.0.0.1:8790`. Open `http://127.0.0.1:8790/.well-known/oauth-authorization-server`, or connect an MCP client to `http://127.0.0.1:8790/mcp` and sign in with a demo user from the comments of `org.example.toml`. Press Ctrl+C to stop it.

Do not use `org.example.toml` for a real deployment. It allows localhost redirects and turns off the Cloudflare IP header.

## How the parts fit together

```mermaid
flowchart LR
    C["Claude<br/>(Anthropic servers)"] -->|"/mcp and OAuth endpoints"| CF["Cloudflare<br/>WAF and Tunnel"]
    B["User's browser"] -->|"/authorize and /login"| CF
    CF --> T["cloudflared<br/>(Windows service)"]
    T -->|"http://127.0.0.1:8765"| S["SapB1McpOrg<br/>(Windows service)"]
    S -->|"HTTPS, verified with ca_bundle"| SL["SAP Business One<br/>Service Layer"]
```

The service always listens on `127.0.0.1`. The configuration has no host option, so only the tunnel on the same server can reach it. For the full design, see [org-mode-design.md](org-mode-design.md).

## 1. Requirements

| Requirement | Notes |
|---|---|
| Windows Server, with administrator rights | The service, the permission script and the operations scripts run in an elevated PowerShell. |
| Python 3.12 or later | Install it for all users (for example under `C:\Program Files`). The service runs the base `python.exe` that the `.venv` was created from. |
| A SAP Business One Service Layer reachable from that server | Over HTTPS, for example `https://sap-sl.example.internal:50000/b1s/v1`. |
| A domain on Cloudflare | The tunnel publishes `mcp.example.com`. The server needs no open inbound port. |
| A Claude plan that allows custom connectors | See [Anthropic's help on custom connectors](https://support.claude.com/en/articles/11175166-get-started-with-custom-connectors-using-remote-mcp). |

Each person also needs a SAP user with the read authorizations listed in [sap-authorizations.md](sap-authorizations.md).

Set up the code and its virtual environment:

```powershell
cd C:\srv\sap-b1-mcp
py -3.12 -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
.venv\Scripts\python -m pytest -q
```

On Windows, `requirements.txt` also installs pywin32, which `scripts\org_service.py` needs to run as a Windows service.

## 2. A private folder outside the repository

Keep everything that belongs to your company outside the repository. The repository code never needs these files to be committed.

```text
C:\srv\
├─ sap-b1-mcp\              repository (code and .venv)
├─ org.toml                 configuration, made from config.example.toml
├─ activity_fields.toml     activity field dictionary
├─ inventory_fields.toml    inventory field dictionary (optional)
├─ bonus_rules.toml         bonus rules (optional)
├─ tls\
│  └─ service-layer.pem     Service Layer certificate (ca_bundle)
├─ branding\                login.html and logo.* (optional custom page)
├─ logs\
│  ├─ service\              service log (org-service.log)
│  └─ audit\                audit log ([org] audit_dir)
└─ state\                   service data ([org] data_dir)
```

| Item | Where it is set | Notes |
|---|---|---|
| `org.toml` | `--config` of `scripts\org_service.py install` | The operations scripts look for `..\org.toml` next to the repository folder. Use `-Config` or the `SAP_B1_MCP_ORG_CONFIG` environment variable for another path. |
| Activity field dictionary | `[activities] activity_fields_file` | Structure: [`sample_data/activity_fields.example.toml`](../sample_data/activity_fields.example.toml). |
| Inventory field dictionary | `[inventory] inventory_fields_file` | Structure: [`sample_data/inventory_fields.example.toml`](../sample_data/inventory_fields.example.toml). |
| Bonus rules | `[bonus] rules_file` | Structure: [`sample_data/bonus_rules.example.toml`](../sample_data/bonus_rules.example.toml). Without it, the bonus tools answer that bonuses are not configured. |
| Certificate | `[service_layer] ca_bundle` | See [step 3](#3-tls-to-the-service-layer). |
| Login template | `[org] login_template_dir` | `login.html` and an optional logo (`logo.png`, `logo.svg`, `logo.jpg` or `logo.webp`). Leave the setting empty to use the built-in page. |
| Service log | `--log-dir` of `scripts\org_service.py install` | Rotates at midnight and keeps 30 days. |
| Audit log | `[org] audit_dir` | One JSONL file per day, kept `audit_retention_days` (90 by default). |
| Service data | `[org] data_dir` | Login lockout state and the session list for `scripts\sessions.ps1`. |

Use absolute paths in `org.toml`. Relative paths of the dictionaries, `audit_dir`, `data_dir` and `login_template_dir` resolve against the repository folder. `ca_bundle` is opened as written, so a relative path depends on the working directory of the service.

The `branding` folder is needed only for a custom sign-in page. With the built-in page, leave `login_template_dir` empty and leave out `-LoginTemplate` when you run `scripts\set_org_permissions.ps1`.

## 3. TLS to the Service Layer

The connector verifies the Service Layer certificate with the file in `[service_layer] ca_bundle`. Never set `verify_tls = false`. With TLS verification off in live mode, the service writes the warning `TLS verification to the Service Layer is DISABLED: set ca_bundle` to its log.

### Get the certificate

If the Service Layer uses a certificate from an internal CA, ask the SAP administrator for the CA certificate in PEM format. If it uses a self-signed certificate, fetch it from the server.

With PowerShell (Windows):

```powershell
$hostName = 'sap-sl.example.internal'
$tcp = [Net.Sockets.TcpClient]::new($hostName, 50000)
$acceptAny = [Net.Security.RemoteCertificateValidationCallback] { $true }   # checked by fingerprint below
$ssl = [Net.Security.SslStream]::new($tcp.GetStream(), $false, $acceptAny)
$ssl.AuthenticateAsClient($hostName)
$cert = [Security.Cryptography.X509Certificates.X509Certificate2]::new($ssl.RemoteCertificate)
$ssl.Dispose(); $tcp.Dispose()
$pem = "-----BEGIN CERTIFICATE-----`r`n" +
       [Convert]::ToBase64String($cert.RawData, 'InsertLineBreaks') +
       "`r`n-----END CERTIFICATE-----`r`n"
Set-Content -Path C:\srv\tls\service-layer.pem -Value $pem -Encoding Ascii -NoNewline
```

With OpenSSL (Linux, macOS or Windows):

```bash
openssl s_client -connect sap-sl.example.internal:50000 -servername sap-sl.example.internal </dev/null 2>/dev/null \
  | openssl x509 -outform PEM > service-layer.pem
```

The fetch itself is not trusted yet. The next step proves the file is the right one.

### Compare the SHA-256 fingerprint

Read the fingerprint of the file:

```powershell
certutil -decode C:\srv\tls\service-layer.pem $env:TEMP\service-layer.cer
certutil -hashfile $env:TEMP\service-layer.cer SHA256
Remove-Item $env:TEMP\service-layer.cer
```

```bash
openssl x509 -in service-layer.pem -noout -sha256 -fingerprint -subject -enddate
```

`certutil -decode` turns the PEM file into the binary certificate, and the SHA-256 hash of that binary file is the certificate fingerprint. Do not hash the `.pem` file directly: that hashes the text, not the certificate.

Ask the SAP administrator to read the fingerprint on the SAP host itself (for example in the certificate viewer of the server, or in a browser opened on that host). Compare all the characters. Ignore case, spaces and colons. If they differ, do not use the file: someone or something between the two servers answered instead of the Service Layer.

The certificate must also include the host name or IP address that `base_url` uses. If it does not, verification fails.

### Set `ca_bundle`

```toml
[service_layer]
mode = "live"
base_url = "https://sap-sl.example.internal:50000/b1s/v1"
ca_bundle = 'C:\srv\tls\service-layer.pem'
verify_tls = true
```

### Expiry warning

In live mode with a `ca_bundle`, the service checks every certificate in the bundle at startup and then once every 24 hours. It only reads the file; nothing goes over the network. When a certificate expires in fewer than 60 days (`WARN_DAYS` in [`src/org/cert_check.py`](../src/org/cert_check.py)), or has already expired:

- the service log gets a warning: `Service Layer certificate <subject> expires in <N> days (<date> UTC, SHA-256 <fingerprint>). Renew it and update ca_bundle.` (or `has EXPIRED`);
- the audit log gets a `certificate_expiring` event with `subject`, `sha256`, `not_after`, `days_left` and `ca_bundle`.

If the file cannot be read, the log gets `Cannot read the Service Layer certificate bundle`. To renew the certificate, follow [operations.md](operations.md#renew-the-service-layer-certificate).

## 4. Configuration

Copy `config.example.toml` to `C:\srv\org.toml` and edit the copy. In `[service_layer]`, set `mode = "live"`, `base_url`, `company_db`, `company_label`, `test_database` and `ca_bundle` (see step 3). Organization mode ignores `username` and never reads the OS credential manager. Point `[activities]`, `[inventory]` and `[bonus]` to your files in `C:\srv`.

The rest of this step is the `[org]` section. Every option below exists in [`src/org/config.py`](../src/org/config.py); an invalid value stops the service at startup with an `[org] ...` error in the service log.

### Address and tools

| Option | Default | What to set |
|---|---|---|
| `public_url` | none (required) | `"https://mcp.example.com"`. Only the scheme and host: no path, query or fragment. Plain `http` is accepted only for `127.0.0.1` and `localhost`. |
| `port` | `8765` | The local port. The tunnel points here. The service always listens on `127.0.0.1`. |
| `tools` | every eligible tool | A subset of the read-only tools in `ELIGIBLE_TOOLS`. The list in `config.example.toml` includes all 15; remove the ones you do not want to expose. An unknown name stops the service. |
| `allowed_redirect_uris` | Claude's two callback URLs | Keep the default. |
| `allow_localhost_redirects` | `false` | Keep `false`. It is for development only. |
| `trust_cloudflare_ip_header` | `true` | Keep `true` behind the tunnel. The `CF-Connecting-IP` header is used only for connections from `127.0.0.1`. |

### Who may sign in

User names are SAP user names, compared without regard to case.

| Option | Default | Behavior |
|---|---|---|
| `blocked_users` | `["manager"]` | Never allowed. Checked before SAP is called. If you set this list, keep `"manager"` in it: your list replaces the default. |
| `allowed_users` | `[]` | Empty means everyone who is not blocked. With names, only those users may sign in. `blocked_users` wins over it. |
| `allowed_superusers` | `[]` | After a successful login, the connector reads the user's own SAP record and refuses superusers that are not in this list. A listed superuser must still pass the two lists above. If SAP does not let the user read the record, only the lists apply. |

A user refused by `blocked_users` or `allowed_users` sees the same message as for a wrong password. The audit log records the reason in a `login_denied` event.

### Sessions

Sessions live in memory only. A service restart closes all of them, and people reconnect from Claude.

| Option | Default | Behavior |
|---|---|---|
| `max_token_hours` | `168` | Absolute lifetime of a token after the login (7 days). |
| `idle_hours` | `0` | `0` means no inactivity expiry. With a value above 0, the token also ends after that long without tool calls. |
| `keepalive_minutes` | `20` | A minimal read keeps the user's Service Layer session alive. The interval is always kept shorter than the Service Layer `SessionTimeout`. |
| `max_sessions_per_user` | `1` | Open sessions per SAP user. |
| `session_overrides` | `{}` | Exceptions per user, for example `{ "jdoe" = 2 }`. |
| `allow_takeover` | `true` | A user at the limit sees a button that closes their oldest session. With `false`, the page tells them to contact IT. |

### Login lockout

SAP locks a user after its own number of consecutive failed logins, and that counter does not reset with time. The connector must stop first.

| Option | Default | Behavior |
|---|---|---|
| `login_max_failures_per_user` | `3` | Consecutive logins rejected by SAP that lock the user in the connector. Allowed values: 1 to 4. The lock has no expiry: only a successful login or `scripts\unlock_user.ps1` resets it. The state is kept in `data_dir`. |
| `login_max_failures_per_ip` | `10` | Failed logins from one IP inside the window. |
| `login_window_minutes` | `15` | The window for the per-IP count. |
| `login_lockout_minutes` | `15` | How long an IP stays blocked. The per-IP state is in memory. |

Check the lockout setting of your SAP Business One password policy. Make sure SAP allows more failed attempts than `login_max_failures_per_user`; otherwise SAP locks the user before the connector does.

### Files and logs

| Option | Default | Example value |
|---|---|---|
| `audit_dir` | `"logs"` | `'C:\srv\logs\audit'` |
| `audit_retention_days` | `90` | `90` |
| `data_dir` | `"org_data"` | `'C:\srv\state'` |
| `login_template_dir` | `""` (built-in page) | `'C:\srv\branding'` |

The login page texts can be replaced in `[org.login]`. `config.example.toml` includes a commented Spanish localization example.

### Example

```toml
[org]
public_url = "https://mcp.example.com"
port = 8765
tools = ["list_recent_activities", "get_activity", "get_employee",
         "list_production_orders", "get_production_order", "operator_hours_report",
         "get_item_inventory", "list_inventory", "list_item_batches", "find_batch",
         "list_expiring_batches", "list_batch_cost_movements",
         "operator_bonus_report", "operator_quality_report", "responsible_team_report"]
allow_localhost_redirects = false
trust_cloudflare_ip_header = true
max_token_hours = 168
idle_hours = 0
keepalive_minutes = 20
max_sessions_per_user = 1
session_overrides = { "jdoe" = 2 }
allow_takeover = true
login_max_failures_per_user = 3
login_max_failures_per_ip = 10
login_window_minutes = 15
login_lockout_minutes = 15
audit_dir = 'C:\srv\logs\audit'
data_dir = 'C:\srv\state'
audit_retention_days = 90
login_template_dir = ""
blocked_users = ["manager"]
allowed_users = []
allowed_superusers = []
```

## 5. Register the MCP_ queries in SAP

The batch tools run the five `MCP_INV_*` stored queries of [`queries/catalog.toml`](../queries/catalog.toml). They must exist in SAP before those tools work. `scripts\register_queries.py` creates or updates them.

What the script does:

- It signs in once as `--user` and asks for that user's password with a hidden prompt. It never stores the password and never reads stored passwords. If SAP rejects the login, it stops at once without retrying.
- It only reads, creates or updates codes that start with `MCP_`. It never deletes anything. `MCP_` queries in SAP that are not in the catalog are only reported.
- It refuses to run when `[service_layer] mode = "simulated"`.

Use a SAP user that may create stored queries, for example `manager`. Open a **separate console window** yourself (PowerShell or Command Prompt), not the terminal of an AI tool. The password prompt needs an interactive console, and the password should only ever be typed by you.

1. Run the dry run. It prints the plan and writes nothing:

   ```powershell
   cd C:\srv\sap-b1-mcp
   .venv\Scripts\python scripts\register_queries.py --config C:\srv\org.toml --user manager
   ```

   Each query shows as `[CREATE]`, `[UPDATE]` (with the changes and the SQL difference) or `[UNCHANGED]`. The last line says how many changes are planned.

2. Read the plan. Then apply it:

   ```powershell
   .venv\Scripts\python scripts\register_queries.py --config C:\srv\org.toml --user manager --apply
   ```

   Each query prints `[DONE]` or `[FAILED]`. A failed query does not stop the others, and the exit code is then 1.

To register only some codes, add `--only CODE` (repeatable), for example `--only MCP_INV_BATCH_BY_ITEM`.

If SAP rejects the two queries with cost because a table is "not accessible", the Service Layer administrator must allow that table in the Service Layer table list (`b1s_sqltable.conf`). See [sap-authorizations.md](sap-authorizations.md#inventory-costs).

## 6. Windows service

`scripts\org_service.py` registers the service `SapB1McpOrg` ("SAP B1 MCP (organization mode)"). It runs as the virtual service account `NT SERVICE\SapB1McpOrg`:

- no password to manage;
- no administrator rights;
- one privilege only (`SeChangeNotifyPrivilege`, to traverse folders);
- restart on failure after 10 s, then 60 s, then every 5 minutes.

Run these steps in an **elevated** PowerShell, from the repository folder.

1. Install the service. It is created stopped, with manual start:

   ```powershell
   .venv\Scripts\python scripts\org_service.py install --config C:\srv\org.toml --log-dir C:\srv\logs\service
   ```

   Add `--auto` to install it with automatic (delayed) start instead. The configuration path and the log folder are fixed in the service command line.

2. Set the folder permissions:

   ```powershell
   .\scripts\set_org_permissions.ps1 -Config C:\srv\org.toml -Dictionary C:\srv\activity_fields.toml `
       -InventoryDictionary C:\srv\inventory_fields.toml -BonusRules C:\srv\bonus_rules.toml `
       -Certs C:\srv\tls -LoginTemplate C:\srv\branding `
       -Logs C:\srv\logs -DataDir C:\srv\state -BackupDir C:\srv\backups
   ```

   | Path | Access for the service account |
   |---|---|
   | Repository, `.venv` and the base Python | Read and execute |
   | `-Config`, `-Dictionary`, `-InventoryDictionary`, `-BonusRules` | Read. Inheritance removed; full control for Administrators only. |
   | `-Certs`, `-LoginTemplate` | Read and execute. Inheritance removed; full control for Administrators only. |
   | `-Logs`, `-DataDir` | Modify. Inheritance removed. |
   | The repository's own `config.toml` and `data\`, if they exist | None. Administrators only. |

   The script saves the previous ACLs in `-BackupDir` first (`icacls /save`). `-InventoryDictionary`, `-BonusRules` and `-LoginTemplate` are optional; a path that is left out is not touched. Add `-KeepSystem` if a backup agent running as `SYSTEM` must keep access to the private files. The script can run again at any time.

3. Start the service and check it locally:

   ```powershell
   Start-Service SapB1McpOrg
   Get-Content C:\srv\logs\service\org-service.log -Tail 30
   curl.exe -s -o NUL -w "%{http_code}`n" http://127.0.0.1:8765/login
   ```

   The log lists the tools, the database, the sign-in rules, the lockout and the session settings. `/login` without a sign-in request answers `403` with the connector's own page ("Your sign-in expired. Connect again from Claude."). That is the expected answer.

When you edit a private file later, many editors save a new file that inherits the folder permissions again. Check it with `icacls <file>` and run `set_org_permissions.ps1` again if the permissions changed.

## 7. Cloudflare Tunnel

Use a named tunnel, not a temporary one. In the Cloudflare dashboard (Zero Trust, Networks, Tunnels):

1. Create a tunnel of type Cloudflared, with a neutral name such as `erp-connector`. Choose Windows as the environment.
2. Add a public hostname (published application route): `mcp.example.com`, service type `HTTP`, URL `127.0.0.1:8765` (the `[org] port`).
3. Install `cloudflared` on the server from [Cloudflare's downloads](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/downloads/).
4. Install it as a Windows service with the tunnel token, as shown below.

The dashboard shows an install command with the token in it. Do not paste that command. The token lets anyone run your tunnel, and a pasted command stays in the PowerShell history file (`(Get-PSReadLineOption).HistorySavePath`). Read the token into a variable instead, so the history only shows the variable name:

```powershell
$secure = Read-Host 'Tunnel token' -AsSecureString
$token = [Net.NetworkCredential]::new('', $secure).Password
& cloudflared.exe service install $token
Remove-Variable token, secure
```

- Do not save the token in a file, a script, a ticket, a chat or an AI tool.
- `cloudflared` stores the token in the Windows service configuration, which only administrators can read.
- If the token leaks, rotate it in the Cloudflare dashboard and install the service again.

Check that the tunnel service runs and starts automatically:

```powershell
Get-Service Cloudflared
sc.exe qc Cloudflared
```

The tunnel service is separate from `SapB1McpOrg`. Both must start with Windows.

For details, see [Cloudflare Tunnel](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/).

## 8. WAF rules and optional Cloudflare Access

### Allow the MCP and OAuth endpoints only from Anthropic

Claude calls `/mcp` and the OAuth endpoints from Anthropic's servers, not from the user's browser. Block those paths for every other source.

Anthropic publishes its egress IP ranges at [platform.claude.com/docs/en/api/ip-addresses](https://platform.claude.com/docs/en/api/ip-addresses). Today they are `160.79.104.0/21` and `153.61.208.0/20`. Check that page when you create the rule, and again from time to time.

Create a custom WAF rule with action **Block**:

```text
(http.host eq "mcp.example.com"
 and (starts_with(http.request.uri.path, "/mcp")
      or http.request.uri.path in {"/token" "/register" "/revoke"}
      or starts_with(http.request.uri.path, "/.well-known/"))
 and not ip.src in {160.79.104.0/21 153.61.208.0/20})
```

These ranges are shared by every Anthropic customer, so the rule only narrows who can reach the endpoints. It is not the only control. The access controls are OAuth (with PKCE and Claude's fixed redirect URIs) and the SAP sign-in of each person.

`/authorize` and `/login` stay open, because the user's browser opens them. The login lockout protects them.

### Rate-limit `/login`

Add a rate limiting rule for the sign-in form, counted per IP:

```text
(http.host eq "mcp.example.com"
 and starts_with(http.request.uri.path, "/login")
 and http.request.method eq "POST")
```

Choose a request count, period and block duration your Cloudflare plan allows, for example a few requests per period per IP. This rule works in front of the connector's own per-IP and per-user limits.

### Cloudflare Access (optional)

Cloudflare Access can add a company identity check before the SAP sign-in. If you use it, protect **only** `/authorize` and `/login*` (for example a self-hosted application for `mcp.example.com/authorize` and `mcp.example.com/login`). Every other path must stay outside Access or have a Bypass policy.

Never put Access on `/mcp`, `/token`, `/register`, `/revoke` or `/.well-known/*`. Anthropic's servers call those paths directly, without a browser, so they cannot complete an Access login, and the connector stops working.

See [Cloudflare WAF](https://developers.cloudflare.com/waf/) and [Cloudflare Access](https://developers.cloudflare.com/cloudflare-one/access-controls/policies/).

## 9. Add the connector in Claude

1. In Claude, open the connector settings and add a custom connector.
2. Give it a name, for example "SAP Business One".
3. Set the URL to `https://mcp.example.com/mcp`.
4. Leave the OAuth client ID and secret empty. Claude registers itself through `/register`.

On Team and Enterprise plans, an owner adds the connector for the organization, and each member then connects it. Menu names can change; see [Anthropic's help on custom connectors](https://support.claude.com/en/articles/11175166-get-started-with-custom-connectors-using-remote-mcp).

When a person connects, Claude opens the sign-in page in the browser. After SAP accepts the user and password, the page sends the person back to Claude. Web, desktop and mobile share the same connection, because it belongs to the Claude account.

Once everything works, set automatic start for the service:

```powershell
sc.exe config SapB1McpOrg start= delayed-auto
```

## 10. Checklist

Run the first three checks from a network outside Anthropic's ranges, for example your own computer.

| Check | How | Expected result |
|---|---|---|
| `/mcp` is blocked | `curl -i https://mcp.example.com/mcp` | Cloudflare's block page (403). |
| `/.well-known` is blocked | `curl -i https://mcp.example.com/.well-known/oauth-authorization-server` | Cloudflare's block page (403). |
| `/login` opens | Open `https://mcp.example.com/login` in a browser | The connector's page with "Your sign-in expired. Connect again from Claude." |
| A normal user signs in | Connect the connector in Claude and sign in with a regular SAP user | Claude shows the connector as connected and a tool call returns data. The audit log has `login_ok`. |
| The lockout works | See below | The user is locked in the connector before SAP locks it. |
| The service survives a restart | `Restart-Service SapB1McpOrg`, then use Claude again | Claude asks to reconnect, and the sign-in works again. |

To test the lockout safely:

1. Use a **test SAP user**, never a person's real account.
2. Confirm that SAP allows more failed attempts than `login_max_failures_per_user`, and that the test user has no recent failed logins in SAP.
3. Sign in through Claude with a wrong password `login_max_failures_per_user` times. Before the limit, the page says "Incorrect user name or password.". At the limit it says "This user is locked out of this connector after several failed attempts. Contact IT to unlock it.".
4. Check the audit log for `login_failed` and `user_locked`, and run `.\scripts\unlock_user.ps1 -List`.
5. Unlock the user with `.\scripts\unlock_user.ps1 <USER>` and sign in once with the correct password.

Do not go past `login_max_failures_per_user`: the connector stops sending attempts to SAP once the user is locked, and SAP's own counter does not reset with time. The connector cannot unlock a user in SAP; only the SAP administrator can.

## 11. Day-to-day operation

[operations.md](operations.md) covers the work after the deployment:

- updating the code with `scripts\update_org.ps1` (it runs the test suite before it restarts the service);
- listing and closing sessions with `scripts\sessions.ps1`;
- unlocking users with `scripts\unlock_user.ps1`;
- reading the audit log and the service log;
- renewing the Service Layer certificate;
- what happens when Windows restarts.

For an error summary of the audit log, run `.\scripts\audit_summary.ps1` in an elevated PowerShell. It groups tool errors per user and per tool, rejected logins, locks and session events, without tool parameters, IP addresses or tokens. By default it covers today; use `-Date YYYY-MM-DD` for another day or `-Days 7` for the last seven days.
