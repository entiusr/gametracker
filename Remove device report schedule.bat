@echo off
rem Removes the Windows scheduled tasks created by "Schedule device report.bat".
rem Game Tracker itself and your data are not touched. Run on each PC where you want to stop automatic scans.
set FOUND=0
for %%T in ("Game Tracker device report" "Game Tracker device report (logon)") do (
  schtasks /Query /TN %%T >nul 2>nul && (
    schtasks /Delete /TN %%T /F >nul && (echo Removed: %%~T & set FOUND=1) || echo Could not remove: %%~T
  ) || echo Not scheduled: %%~T
)
echo.
if "%FOUND%"=="1" (echo Automatic device scans are switched off on this PC.) else (echo There was nothing to remove.)
echo You can still scan manually in Game Tracker, or run "Schedule device report.bat" to switch them on again.
pause
