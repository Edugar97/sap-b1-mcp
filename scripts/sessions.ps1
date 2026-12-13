<#
.SYNOPSIS
  Lists or closes organization-mode sessions (run elevated).

.DESCRIPTION
  -List: every open session with its SAP user, the user's open sessions and
  limit (e.g. 1/1), start, last use and expiry. Never tokens.
  -Close <USER>: closes ALL sessions of that SAP user: their tokens stop
  working and each Service Layer session gets POST /Logout. The service is
  NOT restarted and other users are not affected. Writes
  "sessions_closed_admin" to the audit trail with the Windows user who ran it.

  The service publishes its sessions in <[org] data_dir>\sessions.json and
  reads close requests from <data_dir>\admin-requests\ (Administrators and the
  service account only). Nothing listens on the network for this.

.EXAMPLE
  .\scripts\sessions.ps1 -List
  .\scripts\sessions.ps1 -Close USER01
  .\scripts\sessions.ps1 -List -Config D:\srv\org.toml
#>
[CmdletBinding(DefaultParameterSetName = 'List')]
param(
    [Parameter(Mandatory, ParameterSetName = 'List')] [switch]$List,
    [Parameter(Mandatory, ParameterSetName = 'Close')] [string]$Close,
    [string]$Config = ''
)
$ErrorActionPreference = 'Stop'
$repo = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$python = Join-Path $repo '.venv\Scripts\python.exe'
if (-not $Config) {
    $Config = if ($env:SAP_B1_MCP_ORG_CONFIG) { $env:SAP_B1_MCP_ORG_CONFIG } else { Join-Path $repo '..\org.toml' }
}
if (-not (Test-Path -LiteralPath $Config)) { Write-Host "Config not found: $Config" -ForegroundColor Red; exit 1 }

$principal = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    Write-Host "Run this script from an elevated PowerShell (administrator)." -ForegroundColor Red
    exit 1
}

Push-Location $repo
try {
    if ($List) {
        & $python -B -m src.org.maintenance list --config $Config
    } else {
        & $python -B -m src.org.maintenance close $Close --config $Config
    }
    $code = $LASTEXITCODE
} finally {
    Pop-Location
}
exit $code
