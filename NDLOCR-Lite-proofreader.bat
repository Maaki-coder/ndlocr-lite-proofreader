@echo off
setlocal

set "ROOT=%~dp0"
set "PYTHON=%ROOT%.venv\Scripts\python.exe"
set "APP=%ROOT%project\proofread_gui.py"

if not exist "%PYTHON%" (
    echo Python仮想環境が見つかりません。
    echo .venvフォルダを確認してください。
    pause
    exit /b 1
)

"%PYTHON%" "%APP%"

if errorlevel 1 (
    echo.
    echo アプリケーションでエラーが発生しました。
    pause
)

endlocal