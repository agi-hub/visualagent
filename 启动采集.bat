@echo off
title screen_salient launcher
cd /d D:\visualagent

rem ===== 1. check LocateAnything API service =====
curl -s --max-time 2 http://192.168.9.24:8000/health >nul 2>&1
if errorlevel 1 (
    echo [WARN] API service 192.168.9.24:8000 offline, no red/purple boxes
) else (
    echo [OK] API service online
)

rem ===== 2. check debug-mode Edge, start if needed =====
curl -s --max-time 2 http://127.0.0.1:9222/json/version >nul 2>&1
if errorlevel 1 (
    echo Starting debug-mode Edge...
    start "" "C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe" --user-data-dir=D:\edge_debug --force-renderer-accessibility --remote-debugging-port=9222 --no-first-run
    timeout /t 6 /nobreak >nul
) else (
    echo [OK] debug Edge already running
)

rem ===== 3. start capture + recognize + preview =====
echo Starting screen_salient (web orange boxes ON)...
python screen_salient.py --monitor 1 --cdp %*
pause
