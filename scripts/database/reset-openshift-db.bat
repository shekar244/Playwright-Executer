@echo off
echo ERROR: This reset helper is disabled pending verification of database targets and consistent backups.
echo No changes were made. Do not use an older copy or skip the backup.
exit /b 1

setlocal enabledelayedexpansion

:: Drop and recreate Amplify SQLite and Grid PostgreSQL tables in the currently selected OpenShift project.
:: Pure Windows Command Prompt (.bat) — avoids PowerShell AllSigned execution policy restrictions.
::
:: Usage:
::   reset-openshift-db.bat
::   reset-openshift-db.bat --clear-artifacts --reset-server-config
::   reset-openshift-db.bat --skip-grid
::   reset-openshift-db.bat --skip-amplify
::   reset-openshift-db.bat --skip-backup

set "SQL_DIR=%~dp0"
if "%SQL_DIR:~-1%"=="\" set "SQL_DIR=%SQL_DIR:~0,-1%"

set "CLEAR_ARTIFACTS=0"
set "RESET_SERVER_CONFIG=0"
set "SKIP_GRID=0"
set "SKIP_AMPLIFY=0"
set "SKIP_BACKUP=0"

:parse_args
if "%~1"=="" goto args_done
if /I "%~1"=="--clear-artifacts" (
    set "CLEAR_ARTIFACTS=1"
) else if /I "%~1"=="--reset-server-config" (
    set "RESET_SERVER_CONFIG=1"
) else if /I "%~1"=="--skip-grid" (
    set "SKIP_GRID=1"
) else if /I "%~1"=="--skip-amplify" (
    set "SKIP_AMPLIFY=1"
) else if /I "%~1"=="--skip-backup" (
    set "SKIP_BACKUP=1"
) else if /I "%~1"=="--help" (
    echo Usage: %~nx0 [--clear-artifacts] [--reset-server-config] [--skip-grid] [--skip-amplify] [--skip-backup]
    exit /b 0
) else (
    echo Unknown option: %~1
    echo Usage: %~nx0 [--clear-artifacts] [--reset-server-config] [--skip-grid] [--skip-amplify] [--skip-backup]
    exit /b 1
)
shift
goto parse_args

:args_done

:: 1. Verify oc CLI, active login, and active project
where oc >nul 2>&1
if errorlevel 1 (
    echo ERROR: 'oc' CLI was not found in PATH.
    exit /b 1
)

set "OC_USER="
for /f "usebackq delims=" %%i in (`oc whoami 2^>nul`) do set "OC_USER=%%i"
if not defined OC_USER (
    echo ERROR: Not logged into OpenShift. Run 'oc login ...' first.
    exit /b 1
)

set "OC_SERVER="
for /f "usebackq delims=" %%i in (`oc whoami --show-server 2^>nul`) do set "OC_SERVER=%%i"

set "OC_PROJECT="
for /f "usebackq delims=" %%i in (`oc project -q 2^>nul`) do set "OC_PROJECT=%%i"
if not defined OC_PROJECT (
    echo ERROR: No OpenShift project is selected. Run 'oc project ^<namespace^>' first.
    exit /b 1
)

:: 2. Verify SQL files beside this script and required deployments
set "GRID_DROP=%SQL_DIR%\grid-drop.sql"
set "GRID_CREATE=%SQL_DIR%\grid-create.sql"
set "AMP_DROP=%SQL_DIR%\amplify-drop.sql"
set "AMP_CREATE=%SQL_DIR%\amplify-create.sql"

if "%SKIP_GRID%"=="0" (
    if not exist "%GRID_DROP%" (
        echo ERROR: Missing SQL file: %GRID_DROP%
        exit /b 1
    )
    if not exist "%GRID_CREATE%" (
        echo ERROR: Missing SQL file: %GRID_CREATE%
        exit /b 1
    )
    oc get deployment postgres-db >nul 2>&1
    if errorlevel 1 (
        echo ERROR: Deployment 'postgres-db' not found in project '%OC_PROJECT%'. Use --skip-grid if using external Postgres.
        exit /b 1
    )
)

if "%SKIP_AMPLIFY%"=="0" (
    if not exist "%AMP_DROP%" (
        echo ERROR: Missing SQL file: %AMP_DROP%
        exit /b 1
    )
    if not exist "%AMP_CREATE%" (
        echo ERROR: Missing SQL file: %AMP_CREATE%
        exit /b 1
    )
    oc get deployment amplify-qea-grid >nul 2>&1
    if errorlevel 1 (
        echo ERROR: Deployment 'amplify-qea-grid' not found in project '%OC_PROJECT%'.
        exit /b 1
    )
)

echo.
echo === Active OpenShift Context ===
echo   Server  : %OC_SERVER%
echo   User    : %OC_USER%
echo   Project : %OC_PROJECT%
echo   SQL Dir : %SQL_DIR%

:: 3. Inspect current tables before touching anything
echo.
echo === Existing tables in project '%OC_PROJECT%' ===
if "%SKIP_GRID%"=="0" (
    echo [Grid PostgreSQL - deployment/postgres-db]
    oc exec deployment/postgres-db -- sh -c "psql -U $POSTGRES_USER -d $POSTGRES_DB -c '\dt'"
    if errorlevel 1 exit /b 1
)
if "%SKIP_AMPLIFY%"=="0" (
    echo [Amplify SQLite - deployment/amplify-qea-grid]
    oc exec deployment/amplify-qea-grid -- python -c "import sqlite3; c=sqlite3.connect('/app/data/amplify_server.db'); print([r[0] for r in c.execute('SELECT name FROM sqlite_master WHERE type=? ORDER BY name', ('table',))])"
    if errorlevel 1 exit /b 1
)

echo.
echo WARNING: About to DROP and RECREATE tables in project '%OC_PROJECT%' (all rows will be deleted):
if "%SKIP_GRID%"=="0" echo   - Grid PostgreSQL (deployment/postgres-db)
if "%SKIP_AMPLIFY%"=="0" echo   - Amplify SQLite (/app/data/amplify_server.db)
if "%CLEAR_ARTIFACTS%"=="1" echo   - Coordinator /data artifacts
if "%RESET_SERVER_CONFIG%"=="1" echo   - Amplify /app/data/server_config.json
echo.

set "CONFIRM="
set /p "CONFIRM=Type YES to continue against project '%OC_PROJECT%': "
if not "%CONFIRM%"=="YES" (
    echo Aborted. No changes were made.
    exit /b 0
)

:: 4. Back up before dropping (outside the git repo, under %TEMP%\amplify-db-backups)
if "%SKIP_BACKUP%"=="0" (
    set "STAMP=%DATE%-%TIME%"
    set "STAMP=!STAMP: =0!"
    set "STAMP=!STAMP:/=-!"
    set "STAMP=!STAMP:\=-!"
    set "STAMP=!STAMP::=-!"
    set "STAMP=!STAMP:.=-!"
    set "STAMP=!STAMP:,=-!"
    set "BACKUP_DIR=%TEMP%\amplify-db-backups\%OC_PROJECT%-!STAMP!"
    mkdir "!BACKUP_DIR!" >nul 2>&1
    echo.
    echo === Backing up to !BACKUP_DIR! ===

    if "%SKIP_GRID%"=="0" (
        oc exec deployment/postgres-db -- sh -c "pg_dump -U $POSTGRES_USER -d $POSTGRES_DB" > "!BACKUP_DIR!\grid-db-backup.sql"
        if errorlevel 1 (
            echo ERROR: PostgreSQL backup failed.
            exit /b 1
        )
        echo   Saved !BACKUP_DIR!\grid-db-backup.sql
    )

    if "%SKIP_AMPLIFY%"=="0" (
        set "AMP_POD="
        set "AMP_POD_FILE=%TEMP%\amplify-pod-%RANDOM%.txt"
        oc get pod -l "app=amplify-qea-grid" --field-selector "status.phase=Running" -o "jsonpath={.items[0].metadata.name}" > "!AMP_POD_FILE!" 2>nul
        if exist "!AMP_POD_FILE!" (
            set /p AMP_POD=<"!AMP_POD_FILE!"
            del /f /q "!AMP_POD_FILE!" >nul 2>&1
        )
        if not defined AMP_POD (
            echo ERROR: Could not find a running amplify-qea-grid pod for backup.
            exit /b 1
        )
        mkdir "!BACKUP_DIR!\amplify-data" >nul 2>&1
        oc rsync "!AMP_POD!:/app/data/" "!BACKUP_DIR!\amplify-data"
        if errorlevel 1 (
            echo ERROR: Amplify /app/data backup failed.
            exit /b 1
        )
        echo   Saved !BACKUP_DIR!\amplify-data
    )
)

:: 5. Pause persistent runner deployments (recording current replicas) and remove old runner Jobs
set "RUNNER_FILE=%TEMP%\amplify-runner-replicas-%RANDOM%.txt"
if exist "%RUNNER_FILE%" del /f /q "%RUNNER_FILE%" >nul 2>&1
oc get deployment -l "app=playwright-runner" -o "go-template={{range .items}}{{.metadata.name}}={{.spec.replicas}}{{println}}{{end}}" > "%RUNNER_FILE%" 2>nul

echo.
echo === Pausing runner deployments and cleaning up Jobs ===
for /f "usebackq tokens=1,2 delims==" %%a in ("%RUNNER_FILE%") do (
    if not "%%a"=="" (
        echo   Scaling deployment/%%a to 0 -- previous replicas: %%b
        oc scale "deployment/%%a" "--replicas=0"
        if errorlevel 1 (
            del /f /q "%RUNNER_FILE%" >nul 2>&1
            exit /b 1
        )
    )
)
oc delete job -l "app=playwright-runner" --ignore-not-found=true >nul 2>&1

:: 6. Drop & recreate Grid PostgreSQL
if "%SKIP_GRID%"=="0" (
    echo.
    echo === Dropping and recreating Grid PostgreSQL tables ===
    oc exec -i deployment/postgres-db -- sh -c "psql -v ON_ERROR_STOP=1 -U $POSTGRES_USER -d $POSTGRES_DB" < "%GRID_DROP%"
    if errorlevel 1 goto cleanup_fail

    oc exec -i deployment/postgres-db -- sh -c "psql -v ON_ERROR_STOP=1 -U $POSTGRES_USER -d $POSTGRES_DB" < "%GRID_CREATE%"
    if errorlevel 1 goto cleanup_fail

    if "%CLEAR_ARTIFACTS%"=="1" (
        oc get deployment central-coordinator >nul 2>&1
        if not errorlevel 1 (
            echo   Clearing /data artifacts on central-coordinator...
            oc exec deployment/central-coordinator -- sh -c "rm -rf /data/code/* /data/test-data/* /data/allure/* /data/playwright/* /data/reports/*"
            if errorlevel 1 goto cleanup_fail
        )
    )
)

:: 7. Drop & recreate Amplify SQLite
if "%SKIP_AMPLIFY%"=="0" (
    echo.
    echo === Dropping and recreating Amplify SQLite tables ===
    oc exec -i deployment/amplify-qea-grid -- python -c "import sqlite3,sys; c=sqlite3.connect('/app/data/amplify_server.db'); c.executescript(sys.stdin.read()); c.commit(); print('Dropped Amplify tables')" < "%AMP_DROP%"
    if errorlevel 1 goto cleanup_fail

    oc exec -i deployment/amplify-qea-grid -- python -c "import sqlite3,sys; c=sqlite3.connect('/app/data/amplify_server.db'); c.executescript(sys.stdin.read()); c.commit(); print('Recreated Amplify tables')" < "%AMP_CREATE%"
    if errorlevel 1 goto cleanup_fail

    if "%RESET_SERVER_CONFIG%"=="1" (
        echo   Removing /app/data/server_config.json...
        oc exec deployment/amplify-qea-grid -- rm -f /app/data/server_config.json
        if errorlevel 1 goto cleanup_fail
    )
)

:: 8. Restart deployments and wait for rollouts
echo.
echo === Restarting deployments in '%OC_PROJECT%' ===
if "%SKIP_GRID%"=="0" (
    oc get deployment central-coordinator >nul 2>&1
    if not errorlevel 1 (
        oc rollout restart deployment/central-coordinator
        if errorlevel 1 goto cleanup_fail
        oc rollout status deployment/central-coordinator --timeout=180s
        if errorlevel 1 goto cleanup_fail
    )
)

if "%SKIP_AMPLIFY%"=="0" (
    oc rollout restart deployment/amplify-qea-grid
    if errorlevel 1 goto cleanup_fail
    oc rollout status deployment/amplify-qea-grid --timeout=120s
    if errorlevel 1 goto cleanup_fail

    oc get deployment jira-hub >nul 2>&1
    if not errorlevel 1 (
        oc rollout restart deployment/jira-hub
        if errorlevel 1 goto cleanup_fail
        oc rollout status deployment/jira-hub --timeout=180s
        if errorlevel 1 goto cleanup_fail
    )
)

:: 9. Restore runner deployments to their previous replica counts
echo.
echo === Restoring runner deployments ===
for /f "usebackq tokens=1,2 delims==" %%a in ("%RUNNER_FILE%") do (
    if not "%%a"=="" (
        if not "%%b"=="0" (
            echo   Scaling deployment/%%a back to %%b
            oc scale deployment/%%a --replicas=%%b
            if errorlevel 1 goto cleanup_fail
            oc rollout status deployment/%%a --timeout=180s
            if errorlevel 1 goto cleanup_fail
        )
    )
)
if exist "%RUNNER_FILE%" del /f /q "%RUNNER_FILE%" >nul 2>&1

:: 10. Verify recreated schemas
echo.
echo === Verification (%OC_PROJECT%) ===
if "%SKIP_GRID%"=="0" (
    echo [Grid PostgreSQL tables]
    oc exec deployment/postgres-db -- sh -c "psql -U $POSTGRES_USER -d $POSTGRES_DB -c '\dt'"
)
if "%SKIP_AMPLIFY%"=="0" (
    echo [Amplify SQLite tables]
    oc exec deployment/amplify-qea-grid -- python -c "import sqlite3; c=sqlite3.connect('/app/data/amplify_server.db'); print([r[0] for r in c.execute('SELECT name FROM sqlite_master WHERE type=? ORDER BY name', ('table',))])"
)

echo.
echo Done. Tables in '%OC_PROJECT%' were dropped and recreated from the latest schema scripts.
exit /b 0

:cleanup_fail
if exist "%RUNNER_FILE%" del /f /q "%RUNNER_FILE%" >nul 2>&1
echo ERROR: Database reset failed. Check the output above.
exit /b 1
