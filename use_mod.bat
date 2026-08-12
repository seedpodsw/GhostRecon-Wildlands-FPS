@echo off
cd /d "%~dp0"
python -u toggle_game_files.py eac --run --driver
pause
