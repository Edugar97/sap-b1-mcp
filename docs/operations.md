# Running organization mode (Windows service)

Generic guide. Keep the real paths and names of each server in a runbook
**outside the repository**. Organization mode design: `docs/org-mode-design.md`.

## Parts

| Part | What it is |
|---|---|
| `SapB1McpOrg` service | `scripts/org_service.py` (pywin32). Display name: "SAP B1 MCP (organization mode)" |
| Account | `NT SERVICE\SapB1McpOrg`, a virtual service account: no password, no administrator rights, one privilege only (`SeChangeNotifyPrivilege`, to traverse folders) |
| Process | The **base** `python.exe` (not the venv launcher) with `-I -S`. The script adds the `.venv` `site-packages` |
| Listens on | `127.0.0.1:<[org] port>`. The Cloudflare tunnel publishes it |
| Service log | `<log-dir>\org-service.log`. Rotates at midnight and keeps 30 days. Everything the process writes to stdout or stderr also goes there |
| Audit log | `[org] audit_dir`, JSONL, one file per day (§7 of the design) |
| Restart on failure | After 10 s, then after 60 s, then every 5 min. The counter resets after 24 h without failures |

If the server stops on its own (exception, port in use, invalid
configuration), the process exits with code 1 **without** reporting "stopped".
Windows then counts it as a failure and applies the restart.

## Install

Run in an **elevated** PowerShell, from the project folder:

```powershell
.venv\Scripts\python scripts\org_service.py install --config <org.toml> --log-dir <logs>\service
.\scripts\set_org_permissions.ps1 -Config <org.toml> -Dictionary <activity_fields.toml> `
    -Certs <tls> [-LoginTemplate <branding>] -Logs <logs> -DataDir <state> -BackupDir <folder>
```

- `install` leaves the service **stopped, with manual start**. With `--auto`
  it starts automatically (delayed). The configuration and the log folder
  are fixed in the service command line.
- `set_org_permissions.ps1` first saves the previous ACLs (`icacls /save`)
  and then sets these permissions:
  - repository code, `.venv` and base Python: read and execute;
  - org configuration, dictionaries (`-InventoryDictionary` and `-BonusRules`
    are optional), `tls` and login template (`-LoginTemplate`, optional): read only, no inheritance,
    full control for administrators only;
  - `logs` and the data folder (`-DataDir`, `[org] data_dir`): modify.
  - The repository `config.toml` and `data\` are not for the service: only
    administrators have access.
  - With `-KeepSystem`, `SYSTEM` also keeps full control over the private
    files (for example, when a backup agent runs as `SYSTEM`).
- Uninstall: `.venv\Scripts\python scripts\org_service.py remove`.
- **When you edit a private file** (org configuration, dictionary), many
  editors save a new file that inherits the folder permissions again: the
  service loses read access and others gain it. After editing, check with
  `icacls <file>` and run `set_org_permissions.ps1` again if it changed.

## Go live (once the tunnel has a domain)

1. In the org configuration, set `[org] public_url = "https://<domain>"`.
2. Set automatic (delayed) start:
   `sc.exe config SapB1McpOrg start= delayed-auto`.
3. Run `Start-Service SapB1McpOrg` and check `org-service.log`.

## Start, stop, status

```powershell
Start-Service SapB1McpOrg
Stop-Service SapB1McpOrg        # stops the server; waits up to 10 s for open connections
Get-Service SapB1McpOrg
sc.exe qc SapB1McpOrg           # account, command line, start type
sc.exe qfailure SapB1McpOrg     # restart actions
```

Stopping the service **closes all sessions**: each person has to reconnect
the connector in Claude.

## Update

After copying the new code:

```powershell
.\scripts\update_org.ps1                       # -InstallRequirements if requirements.txt changed
```

The script:
1. runs the full test suite **without touching the service**; if it fails,
   it shows the error, exits with code 1 and leaves the service as it was;
2. only if the suite passes, stops the service (all sessions close) and
   starts it again;
3. checks that `/login` answers on `127.0.0.1` and on the public URL
   (`[org] public_url`).

It starts the service only if it was running before the update, or with
`-Start`. If the service does not start or `/login` does not answer locally,
the script leaves it **stopped**; if it answers locally but not on the public
URL (tunnel), the script leaves it running. In both cases it writes
`update_failed` to the audit log and exits with code 1. On success it writes
`update_ok`.

The config path defaults to `..\org.toml` (next to the repository folder), or
the `SAP_B1_MCP_ORG_CONFIG` environment variable; pass `-Config` to use another.

New files in the repository inherit the folder permissions. If you move
folders or reinstall Python, run `set_org_permissions.ps1` again. If the
Python path changes, also reinstall the service (`remove` + `install`).

## Open sessions

Each SAP user has at most `[org] max_sessions_per_user` sessions (1 by
default; exceptions in `session_overrides`). Each one lasts up to 7 days
(`max_token_hours`) and a keepalive keeps it alive. To list or close them
(elevated PowerShell, no service restart):

```powershell
.\scripts\sessions.ps1 -List             # user, sessions/limit, start, last use, expiry
.\scripts\sessions.ps1 -Close USER       # closes ALL their sessions (token and /Logout in SAP)
```

If someone sees "This user already has an open session.", they can use the
"Close the other session and sign in here" button (if
`allow_takeover = true`), or IT closes their sessions with `-Close`.
Restarting the service closes the sessions of **everyone**. To check that SAP
accepts several sessions of the same user:
`.venv\Scripts\python scripts\check_sessions.py --config <org.toml> --user USER`.

## User locked in the connector

After `[org] login_max_failures_per_user` consecutive logins rejected by SAP
(3 by default; allowed values 1 to 4), the user is locked in the connector
**with no expiry**. The connector must stop before SAP's own lockout limit
(configurable in SAP), and SAP's counter does not reset with time. The person
sees "This user is locked out of this connector after several failed attempts.
Contact IT to unlock it."

```powershell
.\scripts\unlock_user.ps1 -List          # users with failures and locked users
.\scripts\unlock_user.ps1 USER           # resets their counter (event user_unlocked)
```

Run it in an elevated PowerShell; no service restart is needed. The script
does **not** unlock the user in SAP: if SAP also locked the user, the SAP
administrator does that. Before unlocking, confirm with the person that they
know their password: they get the same number of attempts again.

The state is stored in `[org] data_dir\login_failures.json` (the service's
private folder; it survives restarts).

## Check the audit log and the service log

```powershell
# Events of the day
Get-Content <audit_dir>\org_audit-$(Get-Date -Format yyyy-MM-dd).jsonl |
    ConvertFrom-Json | Format-Table ts, event, sap_user, tool, result, reason

# Rejected or failed logins only
Get-Content <audit_dir>\org_audit-*.jsonl | ConvertFrom-Json |
    Where-Object event -in 'login_failed','login_denied','login_blocked','login_rejected'

# Service log
Get-Content <logs>\service\org-service.log -Tail 50
```

Useful events:
- `login_denied`: reasons `blocked_user`, `not_in_allowed_users` and `superuser`.
- `login_failed` with `failures` (the user's count so far), `user_locked`,
  `login_blocked` with `reason: "user_locked"` or `"ip_limit"`, and
  `user_unlocked` (with `by`, the Windows user who unlocked it).
- `login_failed` with `reason: "password_expired"`: the SAP password expired.
- `login_ok` with `superuser_check: "unavailable"`: SAP did not let the user read their own record.
- `login_ok` with `superuser_check: "allowed_superuser"`: a superuser listed in
  `allowed_superusers` signed in (`login_denied` with `superuser` = a superuser not listed).
- `certificate_expiring`: the Service Layer certificate is about to expire.
- `tool_call` with `result: "error"`.

## Error summary of the audit log

`scripts\audit_summary.ps1` reads the daily audit files and prints a summary
of tool errors, sign-in problems and session events. It only reads files: it
does not contact SAP and does not need the service to be running. It is also
mentioned in [§11 of the deployment guide](remote-deployment.md#11-day-to-day-operation).

Run it in an **elevated** PowerShell, from the project folder:

```powershell
.\scripts\audit_summary.ps1                        # today
.\scripts\audit_summary.ps1 -Date 2026-06-10       # one day
.\scripts\audit_summary.ps1 -Days 7                # the last 7 days, today included
.\scripts\audit_summary.ps1 -Date 2026-06-30 -Days 30
```

| Parameter | Default | What it does |
|---|---|---|
| `-Date` | today | Last day of the period, as `YYYY-MM-DD`. |
| `-Days` | `1` | Number of days that end on `-Date` (1 to 366). |
| `-Config` | `SAP_B1_MCP_ORG_CONFIG`, else `..\org.toml` | Org configuration. The script reads `[org] audit_dir` from it. |

The script runs `python -m src.org.audit_summary --config <org.toml>
--days <N> [--date <YYYY-MM-DD>]` with the repository `.venv`. It exits with
code 1 if the configuration file does not exist, if `-Date` is not
`YYYY-MM-DD`, or if PowerShell is not elevated.

It reads `<audit_dir>\org_audit-YYYY-MM-DD.jsonl` for each day of the
period and skips lines that are not valid JSON. Days without a file appear in
a `days without a file` line under the header.

### What it shows

| Section | Content |
|---|---|
| Header | Period and number of events read. |
| `Tool calls per user` | Per SAP user: tool calls and errors. Calls refused because the token had no session (`result: "denied"`) carry no user: they appear under `(no user)` as `no session`. |
| `Errors per tool (type / message)` | Per tool: errors grouped by type and masked message, most frequent first. |
| `Sign-in` | Successful logins per user. Rejected logins (`login_failed`, `login_denied`, `login_blocked`, `login_rejected`, `takeover_rejected`) per user and reason. User lockouts (`user_locked`), unlocks by IT (`user_unlocked`), duplicate sessions (`login_rejected_session_limit`), takeovers (`session_takeover`) and, only if there are any, expired takeovers (`takeover_expired`). |
| `Sessions and service` | Sessions that reached the token time limit (`session_expired_cap`), other expired sessions (`session_expired`), sessions closed by IT (`sessions_closed_admin`), service stops (`service_stopped`), `keepalive_failed` per user, reason and action, `update_failed` with time and reason, and the `update_ok` count. |

The reason of a rejected login is the event's `reason`. Without one, it is
`sap_<code>` when SAP returned an error code, or `credentials`.

Error types, first match on the message wins:

| Type | The message mentions |
|---|---|
| `session_ended` | The SAP session ended, or reconnecting. |
| `busy` | A request that is still running. |
| `no_permission` | A permission or authorization. |
| `not_found` | Something not found, with no match, or that does not exist. |
| `connection` | Cannot reach, a timeout, or the connection. |
| `query_not_registered` | An approved query that is not registered in SAP. |
| `invalid_input` | Invalid input, a value that must be or was expected to be something else, too many values, or an "at most" limit. |
| `sap_error` | Anything else. |

The summary never prints tool parameters, IP addresses or tokens. Error
messages are masked: quoted values become `'…'`, numbers become `#`, and
messages are cut at 140 characters. A message that names an item or a
document number does not show it.

Example (illustrative):

```text
Organization mode audit trail: 2026-06-10 (36 events)
== Tool calls per user
  ana.demo             calls    21   errors    1
  luis.demo            calls     9   errors    0
  (no user)            calls     1   errors    0, no session 1
== Errors per tool (type / message)
  get_production_order: 1
       1  not_found              Production order # not found
== Sign-in
  successful logins: 3 (ana.demo 2, luis.demo 1)
  rejected logins: 1
       1  luis.demo            login_denied (not_in_allowed_users)
  user lockouts: 0
  unlocks (IT): 0
  duplicate sessions (per-user limit): 0
  takeovers: 0
== Sessions and service
  sessions at the token time limit: 0
  expired sessions (other): 1
  closed by IT (sessions.ps1): 0
  service stops: 0
  keepalive_failed: 0
  update_failed: 0
  update_ok: 0
```

## Renew the Service Layer certificate

The service checks the `ca_bundle` at startup and once a day. If fewer than
60 days remain, it writes a warning to the log and the
`certificate_expiring` event.

1. When the SAP administrator renews the Service Layer certificate, get the
   new one (TLS handshake only) and compare its SHA-256 fingerprint with the
   one the SAP server or the browser shows.
2. Replace the `ca_bundle` file in `tls` (keep the old one under another
   name until you confirm).
3. Test the connection with `scripts\check_connection.py --config <config> --user <USER>`
   in a separate console (it asks for the password; if SAP rejects it, it does not retry).
4. Restart the service: `Restart-Service SapB1McpOrg`.

If the new certificate does not include the IP or host name that `base_url`
uses, verification fails. Never use `verify_tls = false` as a workaround.

## What happens when the server (Windows) restarts

- **Manual start** (initial state): the service does **not** start. Start it
  by hand.
- **Automatic delayed start** (production): it starts on its own, a few
  minutes after Windows starts.
- All sessions and tokens live in memory and are lost. People reconnect the
  connector, and Claude asks for it on its own (HTTP 401). OAuth client
  registrations are lost too; Claude registers again without help.
- The Cloudflare tunnel is a separate service: install it as a service with
  automatic start.
- The audit log and the service log are kept, because they are on disk.
