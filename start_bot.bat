@echo off
cd /d "%~dp0"

if not exist ".env" (
    echo [EROARE] Nu exista fisierul .env!
    echo Copiaza .env.example in .env si completeaza TELEGRAM_BOT_TOKEN.
    pause
    exit /b 1
)

echo Pornesc OLX Telegram Alert Bot...
".venv\Scripts\python.exe" main.py
echo.
echo Botul s-a oprit.
pause
