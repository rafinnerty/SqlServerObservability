<#
.SYNOPSIS
  Captures README screenshots of every Grafana tab, a live plan and the alert
  webhook page from the running stack, using headless Microsoft Edge (no installs).

.DESCRIPTION
  1. Temporarily enables anonymous read-only (Viewer) access in Grafana
     (tools/docker-compose.screenshots.yml), because headless Edge cannot log in.
  2. Starts a short, harmless demo workload on sql1 from inside plan-bridge
     (tools/verify_live.py --demo-workload) so Live Activity has something to show.
  3. Saves PNGs to docs/screenshots/.
  4. Always switches Grafana back to the normal login-only configuration.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File tools\capture-screenshots.ps1
#>
param(
    [string]$Repo = (Split-Path -Parent $PSScriptRoot),
    [int]$DemoSeconds = 180,
    [string]$WindowSize = '1600,1500'
)
$ErrorActionPreference = 'Continue'
Set-Location $Repo
if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
    $dockerBin = Join-Path $env:ProgramFiles 'Docker\Docker\resources\bin'
    if (Test-Path $dockerBin) { $env:Path = "$dockerBin;$env:Path" }
}

$edge = @("${env:ProgramFiles(x86)}\Microsoft\Edge\Application\msedge.exe",
          "$env:ProgramFiles\Microsoft\Edge\Application\msedge.exe") |
        Where-Object { Test-Path $_ } | Select-Object -First 1
if (-not $edge) { Write-Output 'Microsoft Edge not found - screenshots skipped.'; exit 1 }

$out = Join-Path $Repo 'docs\screenshots'
New-Item -ItemType Directory -Force -Path $out | Out-Null
$edgeProfile = Join-Path $env:TEMP 'sqlobs-edge-shots'

function Wait-Grafana {
    for ($i = 0; $i -lt 60; $i++) {
        try {
            if ((Invoke-WebRequest -UseBasicParsing 'http://localhost:3000/api/health' -TimeoutSec 3).StatusCode -eq 200) { return $true }
        } catch { }
        Start-Sleep -Seconds 2
    }
    return $false
}

Write-Output 'Enabling temporary anonymous Viewer access in Grafana for headless capture...'
docker compose -f docker-compose.yml -f tools/docker-compose.screenshots.yml up -d grafana 2>&1 | Out-Null
try {
    if (-not (Wait-Grafana)) { Write-Output 'Grafana did not become healthy.'; return }
    Start-Sleep -Seconds 5
    docker exec -u 0 plan-bridge rm -f /tmp/verify_live.py | Out-Null
    docker cp tools/verify_live.py plan-bridge:/tmp/verify_live.py | Out-Null
    $demo = Start-Job -ScriptBlock {
        param($s) docker exec plan-bridge python /tmp/verify_live.py --demo-workload $s --demo-only --wait-demo
    } -ArgumentList $DemoSeconds
    Start-Sleep -Seconds 30
    $sid = ((docker exec plan-bridge python /tmp/verify_live.py --demo-session) | Out-String).Trim()

    $g = 'http://localhost:3000'
    $shots = [ordered]@{
        '02-live-activity.png'   = "$g/d/live-activity-memory-grants?orgId=1&var-ds=mssql-sql1&from=now-30m&to=now"
    }
    if ($sid -match '^\d+$') { $shots['10-live-plan.png'] = "http://localhost:8080/live-plan?target=sql1&session_id=$sid" }
    $shots['01-overview.png']         = "$g/d/sql-server-overview?orgId=1&from=now-3h&to=now"
    $shots['03-query-store.png']      = "$g/d/sql-server-performance?orgId=1&var-ds=mssql-sql1&var-database=StackOverflow2013&from=now-7d&to=now"
    $shots['04-index-statistics.png'] = "$g/d/index-statistics-health?orgId=1&var-ds=mssql-sql1&var-database=StackOverflow2013"
    $shots['05-storage.png']          = "$g/d/storage-capacity-trending?orgId=1&from=now-24h&to=now"
    $shots['06-always-on.png']        = "$g/d/always-on-ag-deep-dive?orgId=1&var-ds=mssql-sql1&from=now-3h&to=now"
    $shots['07-ops-deadlocks.png']    = "$g/d/sql-server-locking-deadlocks?orgId=1&var-ds=mssql-sql1&from=now-24h&to=now"
    $shots['08-security.png']         = "$g/d/security-drift-watch?orgId=1&var-ds=mssql-sql1&var-database=StackOverflow2013&from=now-24h&to=now"
    $shots['09-alert-rules.png']      = "$g/alerting/list?view=list"
    $shots['11-alert-webhook.png']    = 'http://localhost:8080/alerts'

    foreach ($name in $shots.Keys) {
        $file = Join-Path $out $name
        Remove-Item $file -ErrorAction SilentlyContinue
        $edgeArgs = @('--headless=new', '--disable-gpu', '--hide-scrollbars', '--no-first-run',
                      '--no-default-browser-check', '--disable-extensions', '--mute-audio',
                      "--user-data-dir=$edgeProfile", '--force-device-scale-factor=1',
                      "--window-size=$WindowSize", '--virtual-time-budget=30000',
                      "--screenshot=$file", $shots[$name])
        $p = Start-Process -FilePath $edge -ArgumentList $edgeArgs -PassThru -WindowStyle Hidden
        if (-not $p.WaitForExit(120000)) { $p | Stop-Process -Force -ErrorAction SilentlyContinue }
        Start-Sleep -Milliseconds 500
        if (Test-Path $file) { Write-Output ("captured {0} ({1:N0} KB)" -f $name, ((Get-Item $file).Length / 1KB)) }
        else { Write-Output "FAILED  $name" }
    }
    Receive-Job $demo -Wait -AutoRemoveJob 2>&1 | Out-Null
}
finally {
    Write-Output 'Restoring the normal login-only Grafana configuration...'
    docker compose up -d grafana 2>&1 | Out-Null
    [void](Wait-Grafana)
    try {
        $code = (Invoke-WebRequest -UseBasicParsing "http://localhost:3000/api/search" -TimeoutSec 5).StatusCode
    } catch { $code = $_.Exception.Response.StatusCode.value__ }
    Write-Output "Anonymous access check (expect 401): $code"
}
