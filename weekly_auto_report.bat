@echo off
rem ============================================================
rem  Weekly sales report (Task Scheduler: every Wednesday 09:00)
rem  - Runs from the folder of this file (sales_manager)
rem  - Output : output\weekly_reports\YYYY-MM-DD\  (changeable in the web app sidebar)
rem  - Log    : logs\weekly_auto_report.log
rem  - Options: --no-collect  (report only, no API collection)
rem             --out <folder> (report root folder)
rem  Guide: WEEKLY_REPORT_SETUP.md
rem ============================================================
chcp 65001 > nul
cd /d "%~dp0"
set PYTHONIOENCODING=utf-8
".venv\Scripts\python.exe" weekly_auto_report.py %*
exit /b %ERRORLEVEL%
