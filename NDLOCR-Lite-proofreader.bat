@echo off
rem 保存形式：文字コード Shift_JIS（CP932）、改行コード CRLF（Windows向け）
setlocal EnableExtensions

rem スクリプトがあるフォルダを基準にする
set "ROOT=%~dp0"
set "VENV_PY=%ROOT%.venv\Scripts\python.exe"
set "APP_SCRIPT=%ROOT%project\proofread_gui.py"

pushd "%ROOT%" >nul 2>&1

if not exist "%VENV_PY%" (
    echo [確認が必要です] Python仮想環境（.venv）が見つかりません。
    echo.
    echo セットアップ手順の「仮想環境の作成・パッケージ導入」が完了しているか、
    echo フォルダ構成（%ROOT%.venv）をご確認ください。
    echo.
    pause
    popd >nul 2>&1
    exit /b 1
)

if not exist "%APP_SCRIPT%" (
    echo [確認が必要です] 起動ファイル（project\proofread_gui.py）が見つかりません。
    echo.
    echo 必要なファイルが揃っているかご確認ください。
    echo.
    pause
    popd >nul 2>&1
    exit /b 1
)

"%VENV_PY%" "%APP_SCRIPT%"
set "EXIT_CODE=%ERRORLEVEL%"

if not "%EXIT_CODE%"=="0" (
    echo.
    echo [お知らせ] アプリケーションの終了コード: %EXIT_CODE%
    echo 起動中または実行中にエラーが発生した可能性があります。
    echo 上に表示されているメッセージをご確認のうえ、必要に応じてお知らせください。
    echo.
    pause
)

popd >nul 2>&1
endlocal
exit /b %EXIT_CODE%