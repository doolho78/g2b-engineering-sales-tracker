@echo off
rem ============================================================
rem  Register "weekly report every Wednesday 09:00" in Windows Task Scheduler
rem  (runs as the current user, no admin rights needed)
rem  Remove: schtasks /Delete /TN "KPRP_WeeklySalesReport" /F
rem  Guide : WEEKLY_REPORT_SETUP.md
rem ============================================================
chcp 65001 > nul
cd /d "%~dp0"
schtasks /Create /TN "KPRP_WeeklySalesReport" /TR "\"%~dp0weekly_auto_report.bat\"" /SC WEEKLY /D WED /ST 09:00 /F
if errorlevel 1 (
  echo [FAILED] Could not register the task. See "manual registration" in WEEKLY_REPORT_SETUP.md
) else (
  echo [OK] weekly_auto_report.bat will run every Wednesday at 09:00.
  echo      Check: schtasks /Query /TN "KPRP_WeeklySalesReport" /V /FO LIST
)
pause
