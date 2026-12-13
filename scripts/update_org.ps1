<#
.SYNOPSIS
  Update procedure of the organization-mode service (run elevated, from any folder).

.DESCRIPTION
  1. Optionally installs requirements.txt (-InstallRequirements).
  2. Runs the whole test suite WHILE THE SERVICE KEEPS RUNNING. If it fails,
     the service is not touched: the error is shown and the exit code is 1.
  3. Only if every test passes: stops the service (this closes every session:
     everybody reconnects) and starts it again. "Again" means: if it was
     running before, or if -Start is given; a stopped service stays stopped.
  4. Checks that /login answers, first on 127.0.0.1 and then through the
     public URL of [org] public_url (the tunnel).
  If the service does not start (or /login does not answer locally), it is
  stopped, "update_failed" is written to the audit trail and the exit code is
  1. If it answers locally but not through the public URL, it stays running
  (the problem is the tunnel), "update_failed" is written and the exit code
  is 1. A successful update writes "update_ok".

.EXAMPLE
  .\scripts\update_org.ps1
  .\scripts\update_org.ps1 -InstallRequirements -Start
#>
[CmdletBinding()]
param(
    [string]$ServiceName = 'SapB1McpOrg',
    [string]$Config = '',
    [switch]$InstallRequirements,
    [switch]$Start,
    [int]$CheckSeconds = 60
)
$ErrorActionPreference = 'Stop'
[Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
$repo = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$python = Join-Path $repo '.venv\Scripts\python.exe'
if (-not $Config) {
    $Config = if ($env:SAP_B1_MCP_ORG_CONFIG) { $env:SAP_B1_MCP_ORG_CONFIG } else { Join-Path $repo '..\org.toml' }
}

function Write-Audit([string]$EventName, [string]$Reason) {
    Push-Location $repo
    try { & $python -B -m src.org.audit write $EventName --config $Config --reason $Reason | Out-Null }
    catch { Write-Host "(could not write $EventName to the audit trail: $($_.Exception.Message))" -ForegroundColor Yellow }
    finally { Pop-Location }
}

function Stop-Unchanged([string]$Message) {
    Write-Host ""
    Write-Host "UPDATE FAILED: $Message" -ForegroundColor Red
    Write-Host "The service $ServiceName was NOT touched." -ForegroundColor Red
    exit 1
}

function Stop-Failed([string]$Message, [switch]$KeepRunning) {
    Write-Audit 'update_failed' $Message
    Write-Host ""
    Write-Host "UPDATE FAILED: $Message" -ForegroundColor Red
    if ($KeepRunning) {
        Write-Host "The service $ServiceName stays RUNNING (it answers locally)." -ForegroundColor Red
    } else {
        Stop-Service -Name $ServiceName -ErrorAction SilentlyContinue
        Write-Host "The service $ServiceName is STOPPED. See org-service.log." -ForegroundColor Red
    }
    exit 1
}

function Test-Login([string]$Url) {
    # Without a valid request id /login answers 403 with its own page. The
    # page's Content-Security-Policy (form-action) proves the connector itself
    # answered, not an error page of the tunnel.
    try {
        $resp = Invoke-WebRequest -Uri $Url -UseBasicParsing -TimeoutSec 15 -MaximumRedirection 0
        $status = [int]$resp.StatusCode; $csp = "$($resp.Headers['Content-Security-Policy'])"
    } catch [System.Net.WebException] {
        if (-not $_.Exception.Response) { return $false }
        $status = [int]$_.Exception.Response.StatusCode
        $csp = "$($_.Exception.Response.Headers['Content-Security-Policy'])"
    }
    return (($status -eq 200 -or $status -eq 403) -and $csp -match "form-action 'self'")
}

$service = Get-Service -Name $ServiceName -ErrorAction SilentlyContinue
if (-not $service) { Stop-Unchanged "service $ServiceName is not installed" }
if (-not (Test-Path -LiteralPath $Config)) { Stop-Unchanged "config not found: $Config" }
$wasRunning = $service.Status -eq 'Running'

Push-Location $repo
try {
    if ($InstallRequirements) {
        Write-Host "== Installing requirements.txt"
        & $python -m pip install --disable-pip-version-check -r requirements.txt
        if ($LASTEXITCODE -ne 0) { Stop-Unchanged "pip install failed (exit code $LASTEXITCODE)" }
    }
    Write-Host "== Running the test suite (the service keeps running: $($service.Status))"
    & $python -m pytest -q -p no:cacheprovider
    if ($LASTEXITCODE -ne 0) { Stop-Unchanged "the test suite failed (exit code $LASTEXITCODE): see the output above" }
    $urls = & $python -B -c "import sys; from pathlib import Path; from src.org.config import load_org_settings as l; s = l(sys.argv[1], Path('.')); print(f'http://127.0.0.1:{s.port}/login'); print(s.public_url + '/login')" $Config
    if ($LASTEXITCODE -ne 0 -or @($urls).Count -ne 2) { Stop-Unchanged "cannot read [org] port / public_url from $Config" }
    $localUrl, $publicUrl = $urls
} finally {
    Pop-Location
}

if (-not ($wasRunning -or $Start)) {
    Write-Host "Tests passed. $ServiceName was stopped and stays stopped (use -Start to start it)." -ForegroundColor Green
    exit 0
}

Write-Host "== Tests passed; restarting $ServiceName (every session closes: users reconnect)"
try {
    if ($wasRunning) {
        Stop-Service -Name $ServiceName -ErrorAction Stop
        (Get-Service -Name $ServiceName).WaitForStatus('Stopped', [TimeSpan]::FromSeconds(60))
    }
    Start-Service -Name $ServiceName -ErrorAction Stop
    (Get-Service -Name $ServiceName).WaitForStatus('Running', [TimeSpan]::FromSeconds(30))
} catch {
    Stop-Failed "the service did not start: $($_.Exception.Message)"
}

Write-Host "== Checking $localUrl"
$deadline = (Get-Date).AddSeconds($CheckSeconds)
$localOk = $false
while ((Get-Date) -lt $deadline) {
    if ((Get-Service -Name $ServiceName).Status -ne 'Running') { break }
    if (Test-Login $localUrl) { $localOk = $true; break }
    Start-Sleep -Seconds 2
}
if (-not $localOk) { Stop-Failed "/login does not answer on $localUrl after the start" }

Write-Host "== Checking $publicUrl"
$publicOk = $false
$deadline = (Get-Date).AddSeconds($CheckSeconds)
while ((Get-Date) -lt $deadline) {
    if (Test-Login $publicUrl) { $publicOk = $true; break }
    Start-Sleep -Seconds 3
}
if (-not $publicOk) { Stop-Failed "/login answers locally but not through $publicUrl (check the tunnel)" -KeepRunning }

Write-Audit 'update_ok' 'tests passed, service restarted, /login answers through the public URL'
Write-Host "Update finished: $ServiceName is running and /login answers at $publicUrl." -ForegroundColor Green
