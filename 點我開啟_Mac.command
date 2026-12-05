#!/bin/bash
cd "$(dirname "$0")"
echo "正在啟動 Shrink 私人離線影片瀏覽器..."
echo "（關閉這個視窗即可停止程式）"
echo ""
if command -v python3 >/dev/null 2>&1; then
  python3 server.py
else
  echo "找不到 python3，請先安裝 Python 3 或 Xcode Command Line Tools。"
  read -p "按 Enter 鍵關閉..."
fi
