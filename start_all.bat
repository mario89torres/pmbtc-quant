@echo off
set PYTHONIOENCODING=utf-8
set PYTHONUTF8=1
echo ===================================================
echo Iniciando entorno de pmbtc-quant y polymarket_bot
echo ===================================================
echo.

set NODE="C:\nvm4w\nodejs\node.exe"

echo [1/3] Iniciando proceso de ingesta (collect.js)...
start "PMBTC-Quant Collect" cmd /c "cd /d C:\Users\Invitadow\pmbtc-quant && %NODE% collect.js & pause"

echo [2/3] Iniciando el servidor y API de Node (server.js)...
start "PMBTC-Quant Server" cmd /c "cd /d C:\Users\Invitadow\pmbtc-quant && %NODE% server.js & pause"

echo [3/3] Iniciando el Bot de Trading en Python...
start "PMBTC-Quant Python Bot" cmd /c "cd /d C:\Users\Invitadow\pmbtc-quant\polymarket_bot && venv\Scripts\uvicorn.exe backend.main:app --host 127.0.0.1 --port 8000 --reload & pause"

echo.
echo Activando estrategia MAKER en segundo plano...
start "PMBTC-Bot Autostart" cmd /c "cd /d C:\Users\Invitadow\pmbtc-quant && python autostart_bot.py & pause"

echo.
echo Todos los servicios han sido lanzados.
echo - Dashboard Node:   http://localhost:8787
echo - Dashboard Python: http://127.0.0.1:8000
echo.
