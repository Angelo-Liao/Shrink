# Changelog — 修改歷程記錄

本檔案記錄 Shrink 的所有重要版本更新與設計決策，方便自己、同事或其他 AI 工具追蹤專案演進。

## [0.4.0] - 2026-12-06

### 新增與升級 (Added & Changed)
- **各工作區獨立標籤組（完全隔離）**：
  - `metadata.json` 新增 `workspace_tag_groups`（以工作區路徑為 key），不同工作區各自擁有專屬的標籤群組與常用標籤，切換工作區時互不干擾（例如「同學」與「同事」各自獨立）。
  - 新增 `POST /api/workspace/tag-groups` 端點與前端視覺化標籤組管理介面，可隨時新增／刪除群組與常用標籤。
- **設定視窗（⚙️）— 網格大小、資訊密度與字體自訂**：
  - 支援網格卡片寬度滑桿（160px～380px）與四段快速預設（超密約 6 格／緊湊約 5 格／標準約 4 格／大圖約 3 格）。
  - 支援卡片資訊密度切換（精簡／標準／寬鬆）、離線系統字體風格切換（系統清晰黑體／圓潤柔和／優雅明體／復古等寬）與文字大小縮放。
- **讀取影片檔案拍攝時間與篩選排序**：
  - `server.py` 以純 Python 標準庫快速解析 MP4/MOV/M4V 內嵌拍攝時間（優先讀取 QuickTime `com.apple.quicktime.creationdate` 與 `mvhd` 建立時間，無內嵌時自動回退至檔案建立／修改時間並以記憶體快取維持零延遲）。
  - 工具列新增**拍攝年份快速篩選**、**依拍攝時間（年月）分組**，以及**拍攝時間（新到舊／舊到新）**與**檔案大小**排序；影片資訊面板亦顯示偵測到的拍攝時間與來源。

## [0.3.1] - 2026-12-06

### 後端升級與修復 (Backend — `server.py` v0.2.0)
- **補齊多工作區管理 API（修復 `/api/workspace/pick`、`/api/workspace/select` 404 問題）**：
  - 新增 `shrink_config.json` 管理，記錄 `last_workspace` 與歷史 `workspaces` 清單；啟動時自動還原上次工作區，若未指定或外接硬碟已拔除則回傳 `needs_workspace: true`。
  - 升級集中式 `metadata.json` 為 v2 格式（以工作區路徑為 key 儲存於 Shrink 目錄），確保瀏覽外接硬碟／他人 USB 時不汙染外部裝置。
  - 實作 `GET /api/library`、`POST /api/workspace/select`、`POST /api/workspace/pick`（macOS `osascript` / Windows PowerShell `FolderBrowserDialog`）、`POST /api/workspace/remove`（僅移出歷史清單，絕不刪除硬碟檔案）及影片更新／片長快取／封面擷取端點。
  - 強化 `/media/<rel_path>` 串流：保留 `ThreadingHTTPServer` 與完整 HTTP `206 Partial Content`（Range）支援、路徑穿越防護，並加入工作區快取隔離參數（`?w=`）與 macOS Unicode NFC/NFD 檔名容錯。
- **啟動權限**：為 `點我開啟_Mac.command` 與 `server.py` 補上可執行權限（`chmod +x`）。

## [0.3.0] - 2026-12-06

### 視覺與介面升級 (Visual & UI)
- **Cozy Pixel Art 美術系統（參考《Cast n Chill》）**：
  - 導入日夜雙主題配色：**淺色模式（秋湖白日）**採用暖羊皮紙底、秋楓鐵鏽紅與松林綠；**深色模式（暮色深湖）**採用靜謐深湖靛藍與晚霞蜜桃粉。
  - 全介面改採俐落的像素 2px 直角邊框、硬陰影與按壓回饋，並以手繪 `shape-rendering="crispEdges"` 像素圖示取代原本的通用 Emoji 與圓滑向量圖示。
  - 於左側欄頂端、歡迎空畫面與工作區切換視窗加入克制的**像素山湖地平線橫幅**（會隨淺色／深色模式切換白日秋湖與暮色深湖），一打開即可感受像素美術基底，同時維持主瀏覽區乾淨清爽。
- **高清晰度閱讀字體**：影片標題、個人備註與標籤維持高密度清晰系統字體，僅於時間長度、計數徽章與品牌字標搭配等寬像素感點綴，確保長時間瀏覽零負擔。

## [0.2.0] - 2026-12-06

### 新增與變更 (Added & Changed)
- **Obsidian 風格左側邊欄與資料夾樹**：可收合側欄呈現目前工作區的巢狀資料夾結構與影片計數，點擊即可即時篩選。
- **左下角工作區切換器與初次啟動指定路徑**：支援系統原生資料夾選擇視窗（macOS Finder / Windows 檔案總管）、貼上路徑與歷史工作區一鍵切換。
- **集中式 `metadata.json` 與 `shrink_config.json`**：紀錄統一保存在 Shrink 目錄，瀏覽他人 USB 時不汙染對方硬碟。

## [0.1.0] - 2026-12-06

### 新增 (Added)
- 建立專案文件體系（`VISION.md`、`README.md`、`HANDOFF.md`、`CHANGELOG.md`）、零相依 Python 本機引擎（`server.py`）、離線迷你 YouTube 前端（`index.html`）與 Mac/Windows 啟動檔。
