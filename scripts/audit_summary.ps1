<#
.SYNOPSIS
  Error summary of the organization-mode audit trail (run elevated).

.DESCRIPTION
  Per SAP user: tool calls and errors. Per tool: errors grouped by type and
  message (quoted values and numbers masked). Sign-in: rejected logins, locks,
  duplicate sessions (session limit) and takeovers. Sessions and service:
  keepalive_failed, update_failed and more. Never tool parameters, IP
  addresses or tokens. Default: today.

.EXAMPLE
  .\scripts\audit_summary.ps1
  .\scripts\audit_summary.ps1 -Date 2031-03-10
  .\scripts\audit_summary.ps1 -Days 7          # the last 7 days, today included
#>
[CmdletBinding()]
param(
    [string]$Date = '',
    [ValidateRange(1, 366)] [int]$Days = 1,
    [string]$Config = ''
)
$ErrorActionPreference = 'Stop'
$repo = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$python = Join-Path $repo '.venv\Scripts\python.exe'
if (-not $Config) {
    $Config = if ($env:SAP_B1_MCP_ORG_CONFIG) { $env:SAP_B1_MCP_ORG_CONFIG } else { Join-Path $repo '..\org.toml' }
}
if (-not (Test-Path -LiteralPath $Config)) { Write-Host "Config not found: $Config" -ForegroundColor Red; exit 1 }
if ($Date -and $Date -notmatch '^\d{4}-\d{2}-\d{2}$') { Write-Host "-Date must be YYYY-MM-DD" -ForegroundColor Red; exit 1 }

$principal = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
if (-not $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
    Write-Host "Run this script from an elevated PowerShell (administrator)." -ForegroundColor Red
    exit 1
}

$arguments = @('-B', '-m', 'src.org.audit_summary', '--config', $Config, '--days', $Days)
if ($Date) { $arguments += @('--date', $Date) }
Push-Location $repo
try {
    & $python @arguments
    $code = $LASTEXITCODE
} finally {
    Pop-Location
}
exit $code
