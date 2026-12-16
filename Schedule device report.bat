@echo off
rem Creates Windows scheduled tasks that record this PC's installed games in the shared library:
rem 5 minutes after logon and every 6 hours. Run once on each PC (after giving it a name in the app).
set SCRIPT=%~dp0game_tracker.py
for /f "delims=" %%P in ('where pyw 2^>nul') do set PYW=%%P
if not defined PYW for /f "delims=" %%P in ('where pythonw 2^>nul') do set PYW=%%P
if not defined PYW (echo Python not found. Install it from python.org first. & pause & exit /b 1)
schtasks /Create /F /TN "Game Tracker device report" /SC HOURLY /MO 6 /TR "\"%PYW%\" \"%SCRIPT%\" --report"
schtasks /Create /F /TN "Game Tracker device report (logon)" /SC ONLOGON /DELAY 0005:00 /TR "\"%PYW%\" \"%SCRIPT%\" --report"
echo.
echo Scheduled. To switch automatic scans off again, run "Remove device report schedule.bat".
pause
