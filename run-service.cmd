@echo off
REM Supervisor entry point for the Phase A observation loop (Section 22).
REM
REM Section 22 leaves process-level restart to the OS on purpose, so this file
REM is only what a scheduled task or container needs to invoke: it fixes the
REM working directory and the log destination, and nothing else. The interval
REM deliberately does NOT pass --interval. The cadence is a quota decision, so
REM it lives in service.CONFIGURED_INTERVAL_SECONDS next to the guard that
REM enforces it and the readers that report against it. Passing it here made it
REM a number every reader had to be told separately, and `dashboard` was not -
REM it reported `stale after 3.0 h` against a 28-hour loop, which is Phase 10's
REM watchdog defect a second time. One constant, pinned by a test.
cd /d "%~dp0"
if not exist logs mkdir logs
REM The database is a container, so the daemon is a dependency of the loop and
REM not of the machine. Docker Desktop does not autostart on this box and at
REM logon the supervisor beats it every time - which left the loop retrying for
REM 23 hours against a daemon nobody had started (2026-08-26). Starting it here
REM keeps the fix in the repo; a machine toggle would not survive a checkout.
REM No wait loop on purpose: `serve` already retries the connection every 60s,
REM which is exactly the patience a daemon boot needs, and it costs no quota.
docker info >nul 2>&1 || start "" "%ProgramFiles%\Docker\Docker\Docker Desktop.exe"
"%USERPROFILE%\.local\bin\uv" run python -m better_bettor.service run >> logs\service.log 2>&1
