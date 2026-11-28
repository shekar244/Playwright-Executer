<#
.SYNOPSIS
    Drop and recreate Amplify SQLite and Grid PostgreSQL tables in the currently selected OpenShift project.

.DESCRIPTION
    Uses the active `oc` login and selected project (`oc project -q`), backs up both databases outside the
    repository by default, pauses persistent runner Deployments, runs the SQL scripts located beside this
    script (`grid-drop.sql`, `grid-create.sql`, `amplify-drop.sql`, `amplify-create.sql`), restarts the
    deployments, restores runner replica counts, and prints the recreated tables.

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\scripts\database\reset-openshift-db.ps1

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File .\scripts\database\reset-openshift-db.ps1 -ClearArtifacts -ResetServerConfig
#>
[CmdletBinding()]
param(
    [string]$SqlDir = $PSScriptRoot,
    [string]$BackupRoot = (Join-Path ([System.IO.Path]::GetTempPath()) "amplify-db-backups"),
    [switch]$ClearArtifacts,
    [switch]$ResetServerConfig,
    [switch]$SkipGrid,
    [switch]$SkipAmplify,
    [switch]$SkipBackup
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

function Invoke-Oc {
    param([Parameter(Mandatory)][string[]]$ArgsList)
    & oc @ArgsList
    if ($LASTEXITCODE -ne 0) {
        throw "oc $($ArgsList -join ' ') failed with exit code $LASTEXITCODE"
    }
}

function Get-OcValue {
    param([Parameter(Mandatory)][string[]]$ArgsList)
    $out = (& oc @ArgsList 2>&1)
    if ($LASTEXITCODE -ne 0) {
        return $null
    }
    return (($out | Out-String).Trim())
}

function Test-OcDeployment {
    param([Parameter(Mandatory)][string]$Name)
    & oc get deployment $Name *> $null
    return ($LASTEXITCODE -eq 0)
}

# 1. Verify oc CLI, active login, and active project
if (-not (Get-Command oc -ErrorAction SilentlyContinue)) {
    throw "'oc' CLI was not found in PATH."
}

$ocUser = Get-OcValue @("whoami")
if (-not $ocUser) {
    throw "Not logged into OpenShift. Run 'oc login ...' first."
}
$ocServer = Get-OcValue @("whoami", "--show-server")
$ocProject = Get-OcValue @("project", "-q")
if (-not $ocProject) {
    throw "No OpenShift project is selected. Run 'oc project <namespace>' first."
}

# 2. Verify SQL scripts beside this script (or in -SqlDir)
if (-not $SqlDir) {
    $SqlDir = Join-Path (Get-Location).Path "scripts\database"
}

$gridDrop   = Join-Path $SqlDir "grid-drop.sql"
$gridCreate = Join-Path $SqlDir "grid-create.sql"
$ampDrop    = Join-Path $SqlDir "amplify-drop.sql"
$ampCreate  = Join-Path $SqlDir "amplify-create.sql"

if (-not $SkipGrid) {
    foreach ($f in @($gridDrop, $gridCreate)) {
        if (-not (Test-Path $f)) { throw "Missing SQL file: $f" }
    }
    if (-not (Test-OcDeployment "postgres-db")) {
        throw "Deployment 'postgres-db' not found in project '$ocProject'. Use -SkipGrid if using external Postgres."
    }
}
if (-not $SkipAmplify) {
    foreach ($f in @($ampDrop, $ampCreate)) {
        if (-not (Test-Path $f)) { throw "Missing SQL file: $f" }
    }
    if (-not (Test-OcDeployment "amplify-qea-grid")) {
        throw "Deployment 'amplify-qea-grid' not found in project '$ocProject'."
    }
}

Write-Host "=== Active OpenShift Context ===" -ForegroundColor Cyan
Write-Host "  Server  : $ocServer"
Write-Host "  User    : $ocUser"
Write-Host "  Project : $ocProject" -ForegroundColor Green
Write-Host "  SQL Dir : $SqlDir"

# 3. Inspect current tables before touching anything
Write-Host "`n=== Existing tables in project '$ocProject' ===" -ForegroundColor Cyan
if (-not $SkipGrid) {
    Write-Host "[Grid PostgreSQL — deployment/postgres-db]" -ForegroundColor Yellow
    Invoke-Oc @("exec", "deployment/postgres-db", "--", "sh", "-c", 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "\dt"')
}
if (-not $SkipAmplify) {
    Write-Host "[Amplify SQLite — deployment/amplify-qea-grid]" -ForegroundColor Yellow
    Invoke-Oc @(
        "exec", "deployment/amplify-qea-grid", "--", "python", "-c",
        'import sqlite3; c=sqlite3.connect("/app/data/amplify_server.db"); print([r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type = ? ORDER BY name", ("table",))])'
    )
}

Write-Host "`nWARNING: About to DROP and RECREATE tables in project '$ocProject' (all rows will be deleted):" -ForegroundColor Red
if (-not $SkipGrid)     { Write-Host "  - Grid PostgreSQL (deployment/postgres-db)" -ForegroundColor Red }
if (-not $SkipAmplify)  { Write-Host "  - Amplify SQLite (/app/data/amplify_server.db)" -ForegroundColor Red }
if ($ClearArtifacts)    { Write-Host "  - Coordinator /data artifacts" -ForegroundColor Red }
if ($ResetServerConfig) { Write-Host "  - Amplify /app/data/server_config.json" -ForegroundColor Red }

$confirm = Read-Host "Type YES to continue against project '$ocProject'"
if ($confirm -ne "YES") {
    Write-Host "Aborted. No changes were made." -ForegroundColor Yellow
    exit 0
}

# 4. Back up before dropping (stored outside the git repo by default)
if (-not $SkipBackup) {
    $stamp = Get-Date -Format "yyyyMMdd-HHmmss"
    $backupDir = Join-Path $BackupRoot "$ocProject-$stamp"
    New-Item -ItemType Directory -Force -Path $backupDir | Out-Null
    Write-Host "`n=== Backing up to $backupDir ===" -ForegroundColor Cyan

    if (-not $SkipGrid) {
        $pgOut = Join-Path $backupDir "grid-db-backup.sql"
        & oc exec deployment/postgres-db -- sh -c 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB"' | Out-File -Encoding utf8 $pgOut
        if ($LASTEXITCODE -ne 0) { throw "PostgreSQL backup failed" }
        Write-Host "  Saved $pgOut"
    }
    if (-not $SkipAmplify) {
        $ampPod = Get-OcValue @("get", "pod", "-l", "app=amplify-qea-grid", "--field-selector=status.phase=Running", "-o", "jsonpath={.items[0].metadata.name}")
        if (-not $ampPod) { throw "Could not find a running amplify-qea-grid pod" }
        $ampDir = Join-Path $backupDir "amplify-data"
        New-Item -ItemType Directory -Force -Path $ampDir | Out-Null
        Invoke-Oc @("rsync", "${ampPod}:/app/data/", $ampDir)
        Write-Host "  Saved $ampDir"
    }
}

# 5. Pause runner deployments (remember replica counts) and remove old runner Jobs
$runnerReplicas = @{}
$runnerLines = Get-OcValue @("get", "deployment", "-l", "app=playwright-runner", "-o", 'jsonpath={range .items[*]}{.metadata.name}={.spec.replicas}{"\n"}{end}')
if ($runnerLines) {
    foreach ($line in ($runnerLines -split "`r?`n")) {
        if ($line -match '^([^=]+)=(\d+)$') {
            $runnerReplicas[$Matches[1]] = [int]$Matches[2]
        }
    }
}

if ($runnerReplicas.Count -gt 0) {
    Write-Host "`n=== Pausing runner deployments ===" -ForegroundColor Cyan
    foreach ($name in $runnerReplicas.Keys) {
        Invoke-Oc @("scale", "deployment/$name", "--replicas=0")
    }
}
& oc delete job -l app=playwright-runner --ignore-not-found=true | Out-Null

# 6. Drop & recreate Grid PostgreSQL
if (-not $SkipGrid) {
    Write-Host "`n=== Dropping & recreating Grid PostgreSQL tables ===" -ForegroundColor Cyan
    Get-Content -Raw $gridDrop | & oc exec -i deployment/postgres-db -- sh -c 'psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"'
    if ($LASTEXITCODE -ne 0) { throw "grid-drop.sql failed" }

    Get-Content -Raw $gridCreate | & oc exec -i deployment/postgres-db -- sh -c 'psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"'
    if ($LASTEXITCODE -ne 0) { throw "grid-create.sql failed" }

    if ($ClearArtifacts -and (Test-OcDeployment "central-coordinator")) {
        Write-Host "  Clearing /data artifacts on central-coordinator..."
        Invoke-Oc @("exec", "deployment/central-coordinator", "--", "sh", "-c", "rm -rf /data/code/* /data/test-data/* /data/allure/* /data/playwright/* /data/reports/*")
    }
}

# 7. Drop & recreate Amplify SQLite
if (-not $SkipAmplify) {
    Write-Host "`n=== Dropping & recreating Amplify SQLite tables ===" -ForegroundColor Cyan
    $pyExec = 'import sqlite3, sys; c=sqlite3.connect("/app/data/amplify_server.db"); c.executescript(sys.stdin.read()); c.commit()'

    Get-Content -Raw $ampDrop | & oc exec -i deployment/amplify-qea-grid -- python -c $pyExec
    if ($LASTEXITCODE -ne 0) { throw "amplify-drop.sql failed" }

    Get-Content -Raw $ampCreate | & oc exec -i deployment/amplify-qea-grid -- python -c $pyExec
    if ($LASTEXITCODE -ne 0) { throw "amplify-create.sql failed" }

    if ($ResetServerConfig) {
        Write-Host "  Removing /app/data/server_config.json..."
        Invoke-Oc @("exec", "deployment/amplify-qea-grid", "--", "rm", "-f", "/app/data/server_config.json")
    }
}

# 8. Restart affected deployments
Write-Host "`n=== Restarting deployments in '$ocProject' ===" -ForegroundColor Cyan
if (-not $SkipGrid -and (Test-OcDeployment "central-coordinator")) {
    Invoke-Oc @("rollout", "restart", "deployment/central-coordinator")
    Invoke-Oc @("rollout", "status", "deployment/central-coordinator", "--timeout=180s")
}
if (-not $SkipAmplify) {
    Invoke-Oc @("rollout", "restart", "deployment/amplify-qea-grid")
    Invoke-Oc @("rollout", "status", "deployment/amplify-qea-grid", "--timeout=120s")
    if (Test-OcDeployment "jira-hub") {
        Invoke-Oc @("rollout", "restart", "deployment/jira-hub")
        Invoke-Oc @("rollout", "status", "deployment/jira-hub", "--timeout=180s")
    }
}

# 9. Restore runner deployments to their previous replica counts
if ($runnerReplicas.Count -gt 0) {
    Write-Host "`n=== Restoring runner deployments ===" -ForegroundColor Cyan
    foreach ($name in $runnerReplicas.Keys) {
        $count = $runnerReplicas[$name]
        if ($count -gt 0) {
            Invoke-Oc @("scale", "deployment/$name", "--replicas=$count")
            Invoke-Oc @("rollout", "status", "deployment/$name", "--timeout=180s")
        }
    }
}

# 10. Verify recreated tables
Write-Host "`n=== Verification ($ocProject) ===" -ForegroundColor Green
if (-not $SkipGrid) {
    Write-Host "[Grid PostgreSQL tables]" -ForegroundColor Yellow
    Invoke-Oc @("exec", "deployment/postgres-db", "--", "sh", "-c", 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "\dt"')
}
if (-not $SkipAmplify) {
    Write-Host "[Amplify SQLite tables]" -ForegroundColor Yellow
    Invoke-Oc @(
        "exec", "deployment/amplify-qea-grid", "--", "python", "-c",
        'import sqlite3; c=sqlite3.connect("/app/data/amplify_server.db"); print([r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type = ? ORDER BY name", ("table",))])'
    )
}

Write-Host "`nDone. Tables in '$ocProject' were dropped and recreated from the latest schema scripts." -ForegroundColor Green
