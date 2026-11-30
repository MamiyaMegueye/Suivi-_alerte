@echo off
REM ============================================================
REM  Redemarre le service Windows "Alerte-Baisse"
REM  (double-clic : les droits administrateur sont demandes)
REM ============================================================
chcp 65001 >nul

REM --- Relance en administrateur si necessaire ---
net session >nul 2>&1
if %errorlevel% neq 0 (
    powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -Verb RunAs"
    exit /b
)

echo Arret du service Alerte-Baisse...
net stop Alerte-Baisse
echo.
echo Demarrage du service Alerte-Baisse...
net start Alerte-Baisse
if %errorlevel% neq 0 (
    echo.
    echo *** Le service n'a pas demarre. Voir alerte-baisse.log ***
) else (
    echo.
    echo Service redemarre. Rafraichissez la page avec Ctrl+F5.
)
echo.
pause