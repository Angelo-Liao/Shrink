@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo 正在啟動 Shrink 私人離線影片瀏覽器...
echo （關閉這個視窗即可停止程式）
echo.
where python >nul 2>nul
if %errorlevel%==0 (
    python server.py
    goto :end
)
where py >nul 2>nul
if %errorlevel%==0 (
    py -3 server.py
    goto :end
)
echo 找不到 Python。請到 Microsoft Store 免費搜尋並安裝「Python 3」，安裝後再雙擊此檔案即可。
pause
:end
