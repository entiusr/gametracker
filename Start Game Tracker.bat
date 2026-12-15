@echo off
rem pushd also works when this file is on a network path (\\NAS\share), unlike cd
pushd "%~dp0"
where py >nul 2>nul && (py game_tracker.py) || (python game_tracker.py)
popd
pause
