<#
.SYNOPSIS
  Unlocks a SAP user in the organization-mode connector (run elevated).

.DESCRIPTION
  After [org] login_max_failures_per_user (3) consecutive logins rejected by
  SAP, the connector stops sending that user's attempts to SAP, with no
  expiry. This script resets the user's counter and writes the
  "user_unlocked" event to the audit trail (with the Windows user who ran it).
  The service does not need to be restarted.

  It does NOT unlock the user in SAP: if SAP locked the account, an SAP
  administrator must unlock it there too.

.EXAMPLE
  .\scripts\unlock_user.ps1 USER01
  .\scripts\unlock_user.ps1 -List
  .\scripts\unlock_user.ps1 USER01 -Config D:\srv\org.toml
#>
[CmdletBinding(DefaultParameterSetName = 'Unlock')]
param(
    [Parameter(Mandatory, Position = 0, ParameterSetName = 'Unlock')] [string]$User,
    [Parameter(Mandatory, ParameterSetName = 'List')] [switch]$List,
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
        & $python -m src.org.lockout list --config $Config
    } else {
        & $python -m src.org.lockout unlock $User --config $Config
    }
    $code = $LASTEXITCODE
} finally {
    Pop-Location
}
exit $code
