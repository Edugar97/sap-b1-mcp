<#
.SYNOPSIS
  Folder permissions for the organization-mode Windows service (run elevated).

.DESCRIPTION
  The service account (NT SERVICE\<ServiceName>, created by
  scripts\org_service.py install) may:
    - read and execute: the code (this repository, .venv included) and the
      base Python installation the venv was created from;
    - read: the org config, the activity field dictionary, the inventory
      field dictionary (-InventoryDictionary, optional), the bonus rules
      (-BonusRules, optional), the certificate folder and the login template
      folder (-LoginTemplate, optional: only for a custom sign-in page; when
      it is left out the script does not touch that path);
    - write (modify): only the logs folder and the data folder (login lockout state).
  Configuration (org config, local config.toml, dictionary, certs, login
  template, data\), logs and the service data folder: inheritance removed, Administrators full
  control, the service only what it needs, nobody else. With -KeepSystem,
  NT AUTHORITY\SYSTEM keeps full control there too (e.g. for a backup agent).

  Idempotent: it can be run again after an update. The previous ACLs are
  saved first with icacls /save (restore with icacls <parent> /restore <file>).

.EXAMPLE
  .\scripts\set_org_permissions.ps1 -Config C:\srv\org.toml -Dictionary C:\srv\activity_fields.toml `
      -Certs C:\srv\tls -LoginTemplate C:\srv\branding -Logs C:\srv\logs -DataDir C:\srv\state -BackupDir C:\srv\backups
#>
[CmdletBinding()]
param(
    [string]$ServiceName = 'SapB1McpOrg',
    [string]$Repo = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path,
    [Parameter(Mandatory)] [string]$Config,
    [Parameter(Mandatory)] [string]$Dictionary,
    [string]$InventoryDictionary = '',
    [string]$BonusRules = '',
    [Parameter(Mandatory)] [string]$Certs,
    [string]$LoginTemplate = '',
    [Parameter(Mandatory)] [string]$Logs,
    [Parameter(Mandatory)] [string]$DataDir,
    [Parameter(Mandatory)] [string]$BackupDir,
    [string]$PythonHome = '',
    [switch]$KeepSystem
)
$ErrorActionPreference = 'Stop'

$account = "NT SERVICE\$ServiceName"
$admins = '*S-1-5-32-544'          # BUILTIN\Administrators, any language
$system = '*S-1-5-18'              # NT AUTHORITY\SYSTEM

if (-not (Get-Service -Name $ServiceName -ErrorAction SilentlyContinue)) {
    throw "Service $ServiceName does not exist: install it first (scripts\org_service.py install)."
}
if (-not $PythonHome) {
    $cfg = Get-Content (Join-Path $Repo '.venv\pyvenv.cfg') | Where-Object { $_ -match '^home\s*=' }
    $PythonHome = ($cfg -replace '^home\s*=\s*', '').Trim()
}
$optional = @($InventoryDictionary, $BonusRules | Where-Object { $_ })
$template = @($LoginTemplate | Where-Object { $_ })     # empty when not given
foreach ($p in @($Repo, $PythonHome, $Config, $Dictionary, $Certs) + $template + $optional) {
    if (-not (Test-Path -LiteralPath $p)) { throw "Not found: $p" }
}
New-Item -ItemType Directory -Force -Path $Logs | Out-Null
New-Item -ItemType Directory -Force -Path $DataDir | Out-Null

function Invoke-Icacls {
    & icacls.exe @args | Out-Null
    if ($LASTEXITCODE -ne 0) { throw "icacls $($args -join ' ') failed ($LASTEXITCODE)" }
}

# 1. Save the current ACLs (one file per path, restorable with icacls /restore).
$stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
$backup = Join-Path $BackupDir "acl-backup-$stamp"
New-Item -ItemType Directory -Force -Path $backup | Out-Null
$i = 0
foreach ($p in @($Repo, $PythonHome, $Config, $Dictionary, $Certs, $Logs, $DataDir) + $template + $optional) {
    $i++
    Invoke-Icacls $p /save (Join-Path $backup ("{0:D2}-{1}.acl" -f $i, (Split-Path $p -Leaf))) /T /C /Q
}
Write-Host "Previous ACLs saved in $backup"

# 2. Code and runtime: read and execute (added to what is inherited).
Invoke-Icacls $Repo /grant "${account}:(OI)(CI)RX"
Invoke-Icacls $PythonHome /grant "${account}:(OI)(CI)RX"

# 3. Private items: inheritance removed, explicit ACL only.
function Set-Private([string]$Path, [string]$ServiceRight) {
    $isDir = (Get-Item -LiteralPath $Path).PSIsContainer
    $inherit = if ($isDir) { '(OI)(CI)' } else { '' }
    $grants = @('/grant:r', "${admins}:${inherit}F")
    if ($KeepSystem) { $grants += "${system}:${inherit}F" }
    if ($ServiceRight) { $grants += "${account}:${inherit}$ServiceRight" }
    Invoke-Icacls $Path /reset /C /Q                # drop any old explicit entry
    Invoke-Icacls $Path /inheritance:r @grants
    if ($isDir) {
        # Children: drop explicit entries so they inherit exactly this ACL.
        Invoke-Icacls (Join-Path $Path '*') /reset /T /C /Q
    }
}
Set-Private $Config 'R'
Set-Private $Dictionary 'R'
foreach ($d in $optional) { Set-Private $d 'R' }
Set-Private $Certs 'RX'
foreach ($d in $template) { Set-Private $d 'RX' }
Set-Private $Logs 'M'
Set-Private $DataDir 'M'
# In the repository: the local config and real data exports are not for the service.
foreach ($name in @('config.toml', 'data')) {
    $p = Join-Path $Repo $name
    if (Test-Path -LiteralPath $p) { Set-Private $p '' }
}

Write-Host "Permissions set for $account"
foreach ($p in @($Repo, $PythonHome, $Config, $Dictionary, $Certs, $Logs, $DataDir) + $template + $optional + @(
                 (Join-Path $Repo 'config.toml'), (Join-Path $Repo 'data'))) {
    if (Test-Path -LiteralPath $p) { & icacls.exe $p | Select-Object -SkipLast 2 }
}
