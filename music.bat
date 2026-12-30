@echo off
chcp 65001 >nul
cd /d "%~dp0"
python -c "import mutagen, shazamio, certifi" 2>nul || python -m pip install mutagen shazamio certifi
python music.py %*
pause
