@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8
echo 正在啟動 Shrink 私人離線影片瀏覽器...
echo （關閉這個視窗即可停止程式）
echo.

rem Try the py launcher first, then python. Use --version to make sure it really runs
rem (the WindowsApps python alias only opens the Microsoft Store when Python is missing)
py -3 --version >nul 2>&1
if not errorlevel 1 (
    py -3 server.py %*
    goto :end
)
python --version >nul 2>&1
if not errorlevel 1 (
    python server.py %*
    goto :end
)

echo 找不到 Python。請到 Microsoft Store 免費搜尋並安裝「Python 3」，安裝後再雙擊此檔案即可。
pause
exit /b 1

:end
if errorlevel 1 goto :failed
endlocal
exit /b 0

:failed
echo.
echo Shrink 異常結束，請把上方訊息截圖回報。
pause
endlocal
exit /b 1
