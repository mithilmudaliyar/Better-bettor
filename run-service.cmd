@echo off
REM Supervisor entry point for the Phase A observation loop (Section 22).
REM
REM Section 22 leaves process-level restart to the OS on purpose, so this file
REM is only what a scheduled task or container needs to invoke: it fixes the
REM working directory and the log destination, and nothing else. The interval
REM is here rather than in the task definition because it is a quota decision -
REM the-odds-api allows 500 requests per month and nine leagues costs 9 per
REM tick, so 14 hours is the fastest cadence that fits (463/month). Changing it
REM without changing the league count overruns the plan; `service run` refuses
REM if you get it wrong, which is the point of the guard.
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
"%USERPROFILE%\.local\bin\uv" run python -m better_bettor.service run --interval 50400 >> logs\service.log 2>&1
