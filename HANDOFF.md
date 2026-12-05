# AI / 開發者接力指南 (Handoff Guide)

這份文件是為接手開發 **Shrink** 的其他 AI 助手（例如 Antigravity、Claude Code、Cursor）或人類協作者準備的技術規格摘要。

## 1. 專案定位與約束

- **專案名稱**：Shrink（私人離線生活影片瀏覽器，現行版本 `v0.4.0`）
- **核心約束**：
  1. **絕對不可修改、重新命名或移動使用者的原始影片檔**。
  2. **不汙染外部裝置**：瀏覽臨時插入的他人 USB 時，所有設定與中繼資料均集中存在 Shrink 自身目錄（`shrink_config.json` 與 `metadata.json`），不在外部 USB 亂建設定檔（僅在使用者主動點擊「設為封面」時寫入封面圖）。
  3. **100% 離線運作**：`index.html` 不可引入任何需要網路的外部 CDN。
  4. **零外部套件相依（Python 版）**：`server.py` 僅使用 Python 3 標準函式庫。
  5. **效能優先**：維持近零延遲的列表捲動與單一共享 `<video>` 元素的懸停預覽。

## 2. 檔案結構

```text
Shrink/
├── server.py               # 本機多執行緒 HTTP 伺服器、工作區管理、資料夾掃描器、JSON 資料庫 API
├── index.html              # 單檔離線前端（Obsidian 風格側欄 + 迷你 YouTube 主區 + 編輯器）
├── shrink_config.json      # 自動產生：記錄目前工作區與所有歷史工作區清單
├── metadata.json           # 自動產生：集中儲存所有工作區的影片標題、Emoji、標籤、備註、片長快取
├── 點我開啟_Mac.command     # macOS 雙擊啟動腳本
├── 點我開啟_Win.bat         # Windows 雙擊啟動腳本
├── README.md               # 使用者操作手冊
├── VISION.md               # 產品願景與功能規格
├── HANDOFF.md              # 本文件（技術交接指南）
└── CHANGELOG.md            # 版本與修改紀錄
```

## 3. `metadata.json` 與 `shrink_config.json` 格式

`metadata.json` 依工作區路徑（`workspace_key`）分組儲存，累積記錄每一次開過的路徑與編輯資訊：

```json
{
  "version": 2,
  "tag_groups": {
    "人物": ["同學", "父母", "家人"],
    "主題": ["旅遊", "對自己講的話"]
  },
  "workspace_tag_groups": {
    "/Volumes/MyDrive/生活影片": {
      "大學同學": ["小明", "阿華"],
      "主題": ["旅遊", "聚餐"]
    }
  },
  "workspaces": {
    "/Volumes/MyDrive/生活影片": {
      "2025海邊旅行/IMG_4821.mov": {
        "title": "🌊 宜蘭海邊日落：跟大家聊天",
        "description": "那天風很大，但心情很好。",
        "tags": ["同學", "旅遊"],
        "custom_date": "2025-08-14",
        "duration": 142.5,
        "cover": "2025海邊旅行/cover.jpg"
      }
    }
  }
}
```

## 4. 後端 REST API 契約（未來替換為 Rust 時請維持相容）

| Method | Path | 說明 |
| :--- | :--- | :--- |
| `GET` | `/` | 回傳 `index.html` |
| `GET` | `/api/library` | 回傳目前工作區狀態 `{ needs_workspace, workspace, workspaces, tag_groups, videos }` |
| `POST` | `/api/workspace/select` | 切換至指定 `{ path }` 並寫入 `shrink_config.json`，回傳最新掃描結果 |
| `POST` | `/api/workspace/pick` | 呼叫系統原生資料夾選擇器（macOS `osascript` / Windows PowerShell），回傳 `{ ok, path }` |
| `POST` | `/api/workspace/remove` | 從歷史清單移除 `{ path }`（不刪除硬碟檔案） |
| `POST` | `/api/workspace/tag-groups` | 更新目前工作區專屬的 `{ tag_groups }`（各工作區獨立隔離） |
| `POST` | `/api/video/update` | 更新目前工作區內單支影片的 `title`、`description`、`tags`、`custom_date` |
| `POST` | `/api/video/duration` | 快取單支影片的 `duration`（秒） |
| `POST` | `/api/video/cover` | 接收 `{ id, image_data }`（data URL JPEG），存檔並更新封面路徑 |
| `GET` | `/media/<rel_path>` | 串流目前工作區內的影片與封面圖片，**必須支援 HTTP `Range` (`206`)** 與路徑穿越防護 |
