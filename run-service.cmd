@echo off
REM Supervisor entry point for the Phase A observation loop (Section 22).
REM
REM Section 22 leaves process-level restart to the OS on purpose, so this file
REM is only what a scheduled task or container needs to invoke: it fixes the
REM working directory and the log destination, and nothing else. The interval
REM is here rather than in the task definition because it is a quota decision -
REM the-odds-api allows 500 requests per month and bills (regions x markets)
REM per call, so nine leagues at h2h+totals costs 18 per tick and 28 hours is
REM the fastest cadence that fits (463/month, the same headroom the h2h-only
REM 14-hour config had). Halving the cadence is what buying a second live
REM market cost: before 2026-08-26 the-odds-api was asked for h2h only, so
REM totals had one book on the whole board and was never once predicted.
REM Changing this without changing the league or market list overruns the
REM plan; `service run` refuses if you get it wrong, which is the guard.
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
"%USERPROFILE%\.local\bin\uv" run python -m better_bettor.service run --interval 100800 >> logs\service.log 2>&1
