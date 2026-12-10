# AI / 開發者接力指南 (Handoff Guide)

這份文件是為接手開發 **Shrink** 的下一個 AI 對話或人類協作者準備的完整技術規格、設計決策脈絡與交接摘要。

---

## ⏳ 臨時待辦（完成後請整段刪除）

> **下次在 Mac 上開啟本專案時，AI 請優先主動執行並告知使用者：**
>
> 1. 將 Mac 的 Git 身分改成與 Windows 一致：
>    ```bash
>    git config --global user.name "廖晨傑"
>    git config --global user.email "angelo0963718878@gmail.com"
>    ```
> 2. 確認 `點我開啟_Mac.command` 仍可執行（若不行：`chmod +x 點我開啟_Mac.command`）。
> 3. 完成後，**刪除本「臨時待辦」整段**並提交 Git。
>
> 背景：`F:\Shrink` 是使用者的隨身碟，Mac 與 Windows 共用同一份專案；Windows 電腦已於 2026-12-11 設定好上述身分。

---

## 1. 專案現況與核心約束

- **專案名稱**：Shrink（私人離線生活影片、相片與漫畫瀏覽器）
- **現行版本**：`v0.9.0`（Git `main` 分支已對齊最新穩定版；已建立 `.gitignore` 保護隱私資料）
- **使用者環境**：macOS（Apple Silicon MacBook Air，預設瀏覽器為 Chrome，常瀏覽外接硬碟如 `/Volumes/AngeloPhoto/...`）；**亦會把整個 Shrink 資料夾放在外接硬碟（exFAT，如 `F:\Shrink`）直接拿到 Windows 電腦上測試**，Mac 與 Windows 共用同一份工作目錄。
- **溝通偏好**：
  - **一律使用繁體中文回覆**（使用者常以語音輸入，轉出文字可能是簡體中文，除非明確要求，否則一律以繁體中文作答）。
  - 使用者非技術背景，回覆請用**自然口語、清楚易懂的說明**，不需解釋底層技術細節。
  - **「存檔」指令慣例**：當使用者說「存檔」時，務必先將本次改動與新確認的設計偏好同步更新至 `HANDOFF.md` 與 `CHANGELOG.md`，再一併提交至 Git。
- **核心不可違反約束**：
  1. **絕對不可自動修改、更名或移動使用者的原始檔案**（除非未來使用者明確點選並二次確認專屬操作）。
  2. **不汙染外部裝置**：所有設定（`shrink_config.json`）、中繼資料（`metadata.json`）與高速縮圖快取（`.thumb_cache/`）皆集中存在 Shrink 自身目錄，瀏覽外接硬碟或他人 USB 時絕不在對方硬碟建立設定檔（僅在主動點擊「擷取畫面為封面」時才存封面圖）。
  3. **100% 離線運作**：`index.html` 不可引入任何外部 CDN 或網路字體。
  4. **零外部套件相依（Python 版）**：`server.py` 僅使用 Python 3 標準函式庫（可呼叫 macOS 內建 `osascript`、`sips` 與 Windows 內建 PowerShell）。
  5. **極致效能與零延遲（技術不設限）**：維持百部影片＋大量高解析度相片捲動的極速流暢度與高 UI/UX 品質是最高目標，所有重資源（字幕、字型、全解析度大圖、影片預覽）一律**按需載入**；未來若功能增多觸及效能天花板，使用者完全接受更換程式語言或重構底層，只要表面體驗與資料無縫維持一致即可。

---

## 2. 檔案結構

```text
Shrink/
├── server.py               # 本機多執行緒 HTTP/1.1 伺服器、工作區/媒體掃描、縮圖快取、CBZ 與 ASS/SRT 字幕解析
├── index.html              # 單檔離線前端（Obsidian 側欄 + 雙風格網格 + 劇院播放器 + 漫畫/相片閱讀器 + 設定）
├── .gitignore              # 排除 shrink_config.json、metadata.json、.thumb_cache/、.DS_Store 等私密與暫存檔
├── .gitattributes          # 強制 *.bat 為 CRLF、*.command 為 LF（跨平台換行保護）
├── shrink_config.json      # [本機忽略] 記錄最後工作區與歷史工作區清單
├── metadata.json           # [本機忽略] v2 集中式資料庫（標題、標籤、備註、工作區設定、片長/解析度快取）
├── .thumb_cache/           # [本機忽略] 本機 SSD 高速縮圖快取（macOS sips 產生 ~25KB JPEG，快取命中 ~0.2ms）
├── 點我開啟_Mac.command     # macOS 雙擊啟動腳本（已設 chmod +x）
├── 點我開啟_Win.bat         # Windows 雙擊啟動腳本（必須 CRLF 換行、UTF-8 無 BOM；中文只能出現在 echo 行）
├── README.md               # 使用者操作手冊
├── VISION.md               # 產品願景與功能規格
├── HANDOFF.md              # 本文件（技術交接與設計決策脈絡）
└── CHANGELOG.md            # 版本與修改紀錄（每次改動須同步更新）
```

---

## 3. `metadata.json`（v2 格式）與跨路徑防遺失機制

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
  "workspace_settings": {
    "/Volumes/MyDrive/生活影片": {
      "enable_images": true,
      "group_image_folders": false,
      "enable_cbz": true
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
        "width": 1920,
        "height": 1080,
        "_size": 55889120,
        "cover": "2025海邊旅行/cover.jpg"
      }
    }
  }
}
```

- **跨路徑智慧檔名回溯（`v0.8.1` 重要決策）**：使用者曾將已編輯好 39 集標題的 `JOJO Golden Wind` 搬移資料夾導致路徑變更。`server.py` 現已於掃描時建立 `(kind, basename)` 回溯索引（搭配 `_size` 精準消歧），若新路徑尚無編輯紀錄，會自動跨子資料夾／跨工作區救回原本的標題、標籤、日期與備註。
- **Item ID 命名慣例**：
  - 影片：`rel/path/to/video.mkv`
  - 圖片子資料夾圖集：`comic:rel/path/to/folder`
  - 個別照片：`photo:rel/path/to/img.jpg`
  - CBZ 壓縮漫畫：`cbz:rel/path/to/book.cbz`

---

## 4. 後端 REST API 契約（未來替換為 Rust 時請維持相容）

| Method | Path | 說明 |
| :--- | :--- | :--- |
| `GET` | `/` | 回傳 `index.html` |
| `GET` | `/api/library` | 回傳 `{ ok, needs_workspace, workspace, workspaces, settings, tag_groups, videos }`（支援 `?refresh=1` 強制繞過工作階段快照） |
| `GET` | `/api/scan-progress` | 即時回傳目前掃描進度 `{ active, phase, workspace, done, total, files_seen }` |
| `POST` | `/api/scan-cancel` | 立即設定中止旗標並停止目前大型資料夾掃描（約 25ms 回應） |
| `POST` | `/api/workspace/select` | 切換至 `{ path }` 並寫入 `shrink_config.json`，回傳最新掃描結果 |
| `POST` | `/api/workspace/pick` | 呼叫系統原生資料夾選擇視窗（macOS `osascript` / Windows COM `IFileOpenDialog`，含 PowerShell 備援） |
| `POST` | `/api/workspace/remove` | 從歷史清單移除 `{ path }`（絕不刪除硬碟檔案） |
| `POST` | `/api/workspace/tag-groups` | 更新目前工作區獨立的 `{ tag_groups }`（各工作區完全隔離） |
| `POST` | `/api/workspace/settings` | 更新目前工作區開關 `{ enable_images, group_image_folders, enable_cbz }` 並重掃 |
| `POST` | `/api/video/update` | 更新單一項目（影片／漫畫／照片）的 `title`、`description`、`tags`、`custom_date` |
| `POST` | `/api/video/duration` | 快取影片的 `duration`、`width`、`height` |
| `POST` | `/api/video/cover` | 接收 `{ id, image_data }`（JPEG data URL），存檔並更新封面路徑 |
| `POST` | `/api/comic/cover` | 為資料夾漫畫或 `.cbz` 指定 `{ id, cover_rel }` 作為封面（僅寫入 `metadata.json`，不改原檔） |
| `POST` | `/api/item/reveal` | 在系統檔案總管中顯示並選取項目 `{ id }`（macOS `open -R` / Windows `explorer /select,`） |
| `POST` | `/api/item/rename` | 修改實際檔名／資料夾名 `{ id, new_stem }`（鎖定副檔名並自動遷移 `metadata.json`） |
| `POST` | `/api/item/reset` | 清除項目 `{ id }` 的自訂標題／日期／標籤／備註／封面（不動原檔，並標記 `_reset` 防回溯誤復原） |
| `POST` | `/api/item/trash` | 安全移至系統垃圾桶／資源回收筒 `{ id }`（macOS Finder / Windows 原生 `SHFileOperationW` `FOF_ALLOWUNDO`，絕不永久刪除；前端樂觀移除不重掃） |
| `GET/HEAD` | `/media/<rel_path>` | 串流原始影片、原圖與字型檔；**支援 HTTP `Range` (`206`)**、路徑穿越防護與 macOS NFC/NFD 容錯 |
| `GET/HEAD` | `/thumb/<rel_path>` | 回傳本機 SSD 快取的 560px 輕量圖片縮圖（`immutable` 長效快取；支援 `PIL` / `sips` / WinShell） |
| `GET/HEAD` | `/video-thumb/<rel_path>` | 回傳本機 SSD 快取的 560px 影片封面抽幀縮圖（~20KB JPEG，自動跳過全黑片頭；支援 `cv2` / `ffmpeg` / WinShell） |
| `GET/HEAD` | `/cbz/<rel_cbz>?p=<inner>` | 免解壓直接串流 `.cbz` 內原始頁面圖片 |
| `GET/HEAD` | `/cbz-thumb/<rel_cbz>?p=<inner>` | 回傳 `.cbz` 單頁的本機快取縮圖 |
| `GET` | `/subtitle/<rel_path>` | 解析 `.ass` / `.ssa` / `.srt` / `.vtt`（支援 UTF-8/UTF-16/Big5/GB18030）並回傳結構化樣式與字幕時間軸 |

---

## 5. 重要設計決策與使用者偏好脈絡（接手必讀！）

### 美術與視覺方向
- **左上角品牌區**：加大版手繪像素 `Shrink` 字標（不加多餘 Logo 框）＋「一個留給回憶的房間。」＋ `160×58` 高精細純像素山湖畫框（日夜雙版本）＋「回憶小屋 · 部數 · OFFLINE」。
- **頂部工具列風格**：使用者**明確偏好保留原版像素風（2px 直角邊框＋硬陰影＋與側欄一致底色），不要過度平面化**；但喜歡精簡後的項目配置（媒體類型、標籤多選、篩選／排序全置頂為下拉選單；懸停預覽秒數收進「設定」；網格／清單改圖示鈕）。
- **白天模式底色**：已依使用者回饋將秋湖白日模式調淡約 10%（`--bg: #FAF7F2`、`--sidebar-bg: #F3EDE4`），維持輕盈不沉重。
- **雙卡片風格與自由排版（`v0.9.0`）**：
  - 圖示維持原版紮實的**純像素風**（已實測過細圓潤線條圖示，使用者認為與像素邊框重量感落差太大，故不採用）。
  - 設定頁可切換「像素療癒風」與「極簡純淨風」、調整**卡片間距滑桿（0px～36px）**、自由開關卡片顯示欄位（標題／日期／解析度／大小／格式／標籤／備註），並可切換單行文字超長時採「單行省略」或「隨卡片寬度自動縮小」。
  - 縮圖右下角支援顯示實際格式（照片替換為 `JPG/PNG`，影片顯示於片長左側如 `MP4 · 04:32`）；縮圖右上角有懸停浮現的小巧「編輯」按鈕。
  - 影片懸停預覽固定為 `4×5 秒精華預覽`（已移除多餘下拉選單）；左側資料夾樹無子資料夾項目不保留空白箭頭縮排，圖示貼左對齊。
  - 清單模式卡片滿版延伸抵至右緣；網格模式下再點一次「網格圖示鈕」可一鍵切換「固定比例」與「動態比例（依照片／影片原始長寬呈現）」。
- **安全檔案管理（`v0.9.0`）**：影片與閱讀器編輯欄底部皆整合「在 Finder／檔案總管顯示」、「鎖定副檔名修改實際檔名（同步遷移 `metadata.json`）」、「重置自訂資訊」與「安全移到系統垃圾桶／資源回收筒（附二次確認，絕不永久刪除；刪除後立即關閉視窗並樂觀更新列表，無須等待重掃）」；匯入／重掃大型資料夾附 20 格像素綠色進度條與「停止載入」（`Esc`）一鍵中止。
- **設定開關對齊**：Toggle 滑塊已精準上下左右四邊等距 3px 置中。

### 媒體瀏覽、排序與效能決策
- **圖片展開 vs 圖集打包獨立開關**：
  - `enable_images` 開啟時，預設**展開顯示所有子資料夾照片與影片**（左側頂端顯示「全部顯示」，點各層資料夾即可篩選特定資料夾）；已配對給影片的封面圖會自動排除不重複。
  - `group_image_folders` 開啟時，才將含圖片的子資料夾合併成一本本「漫畫／圖集」卡片。
  - `enable_cbz` 為獨立開關，專門免解壓讀取 `.cbz` 漫畫檔。
- **網格比例規則**：影片維持 `16:9`；散裝照片統一鎖定 `4:3`（避免直照撐出整排空白洞，點開閱讀器仍為完整原比例）；漫畫／圖集封面採自適應比例（直式書本／橫式相簿）。
- **純 Python 平行掃描與持久化 SQLite 探測快取**：
  - 掃描改用多執行緒平行 `os.scandir`（Windows 零額外 `stat` 呼叫），解析 MP4/MOV/M4V 的 `moov` 時一次取得拍攝時間（`com.apple.quicktime.creationdate` / `mvhd`）、**片長（`mvhd`）與解析度含直拍旋轉（`tkhd`）**，免除瀏覽器逐一開片探測。
  - 首次同步僅平行探測前 `SYNC_PROBE_LIMIT = 120` 筆未快取檔案，其餘交由背景執行緒低優先權完成並寫入本機 SSD 的 `probe_cache.sqlite3`（SQLite WAL 模式，Windows 位於 `%LOCALAPPDATA%\Shrink\probe_cache.sqlite3`），重啟後掃描快取命中僅需數十毫秒；`shrink_config.json` 亦改為記憶體快取＋0.4s 非阻塞延遲寫入隨身碟。
  - 過濾影片配對封面時先以同資料夾檔名比對，避免對數千張圖片重複呼叫 `Path.resolve()`。
- **照片 EXIF 拍攝時間**：JPEG 以串流尋址讀取標記（不再受 64 KB 檔頭限制，超大 EXIF/XMP/ICC 也能讀到 SOF 尺寸），依序採用 `DateTimeOriginal` → `DateTimeDigitized` → `DateTime`；無 EXIF 時退回檔案建立／修改時間中較早者。項目回傳 `recorded_source`（`exif` / `metadata` / `file`）與 `has_custom_date`。
- **顯示日期來源（設定頁）**：「拍攝日期優先（預設）」／「跟隨排序自動切換」／「檔案修改日期」；使用者自訂日期永遠優先顯示。網格縮圖（`/thumb/`、`/video-thumb/` 560px）載入後**不可**覆寫原始解析度。
- **百倍相片與超大型影片庫載入加速**：
  - **雙埠口專用縮圖通道**：啟動時於相鄰埠口另開縮圖專用 `ShrinkHTTPServer`（`thumb_base_url`，帶 `Access-Control-Allow-Origin: *`），突破瀏覽器同源 6 條連線上限，縮圖載入完全不搶佔影片串流、API 與閱讀器原圖的連線。
  - **網格零 `<video>` 元件與漸進式渲染**：無封面影片一律透過 `/video-thumb/` 取得 ~20KB 靜態 JPEG；前端採首批 72 張＋`IntersectionObserver` 逐批 96 張漸進式渲染，編輯單一項目採 DOM 原地替換不重繪整頁，搜尋採 80ms 防抖；`withScanProgress` 超過 180ms 才顯示進度框，消除快速切換時的黑屏閃爍；閱讀器開圖以 `thumb_url` 鋪底再無縫切換原圖。
  - **本機 SSD 快取分離與 `PIL.Image.draft()`**：在 Windows（`%LOCALAPPDATA%\Shrink\`）或從 macOS `/Volumes/` 外接碟執行時（`~/Library/Caches/Shrink/`），縮圖與 SQLite 探測快取皆放本機 SSD（唯讀回退檢查舊 `.thumb_cache/`）；JPEG 縮圖使用 `im.draft()` 硬體 DCT 降採樣加速並於空閒時背景預熱；`shrink_config.json` 與 `metadata.json` 仍留存於 Shrink 自身目錄。
  - **高吞吐尾部感知串流與 I/O 禮讓**：`ShrinkHTTPServer`（`request_queue_size=128`、`daemon_threads=True`、`disable_nagle_algorithm=True`），影片開放式 `Range` 請求採 2MB／8MB 分段、檔尾 32MB 以內（`moov=END`）單次完整傳送，且回傳 `Cache-Control: private, max-age=3600` 讓預覽後點擊播放瞬間起播；背景縮圖限制 2 併發且遇到 `/media/` 影片串流時主動讓路。
  - **懸停預覽引擎**：`preload="auto"`、已知片長直接 `#t=` 跳轉第一精華片段、等 `playing` 才啟動 5 秒倒數；預覽與播放期間暫停背景探測佇列。

### Windows 相容性注意事項
- **啟動腳本換行**：`點我開啟_Win.bat` 若被存成 LF 換行，cmd.exe 會解析錯亂、雙擊閃退（曾發生過）。已加 `.gitattributes` 保護；在 Mac 編輯此檔時務必維持 CRLF。
- **UTF-8 批次檔限制**：`chcp 65001` 下，`rem` 註解中的中文會被 cmd 切碎成怪指令（如 `'exe' is not recognized`），註解一律用英文，中文只放在 `echo`。
- **Python 偵測**：先試 `py -3 --version` 再試 `python --version`（WindowsApps 的 `python.exe` 假捷徑在未安裝時只會開 Microsoft Store，`where python` 無法判斷）。
- **工作區路徑不跨平台**：`shrink_config.json` 記錄的 Mac 路徑（`/Users/...`、`/Volumes/...`）在 Windows 上會自動顯示「尚未指定」，重新選擇資料夾即可。
- **Git**：exFAT 不記錄擁有者與執行權限，Windows 上操作需 `-c safe.directory=F:/Shrink -c core.filemode=false`，以免誤把 `.command` / `server.py` 的 `100755` 權限改成 `100644`。

### 播放器與閱讀器體驗
- **劇院優先影片播放器**：點開先專心看片（窄邊框緊湊視窗），影片下方顯示資訊、**`-10m` / `-1m` / `-10s` / `+10s` / `+1m` / `+10m`** 快轉倒退鈕（鍵盤 `←` / `→` 進退 10 秒、`Shift + ←/→` 進退 1 分鐘、空白鍵播放暫停、`F` 全螢幕）、倍速切換、字幕軌選擇、「擷取畫面為封面」與「編輯影片資訊」（點擊才展開右側編輯欄）。
- **外掛字幕與字型**：自動配對同資料夾同名或前綴字幕（如 `檔名.tc_jp.ass`），自動過濾動漫 OP 逐字 `\pos` 特效與 `furigana` 振假名；同資料夾與 `Fonts/` 字型按需透過 `FontFace` 載入；**雙重全螢幕字幕保險**（自訂 ASS 疊層＋自動同步原生 WebVTT `<track>`，無論點右上角全螢幕或 Chrome 原生右下角全螢幕皆有字幕）。
- **專業級漫畫／相片閱讀器**：支援單頁／雙頁跨頁／長捲動、智慧翻頁方向（預設單頁按右、雙頁自動按左且右頁為第 1 頁、左頁為第 2 頁）、滑鼠滾輪／雙擊縮放至 500%＋按住拖曳、**100% 無邊框三分區全螢幕**（進入時顯示半透明虛線分區引導，點中央滑出／收起上下工具列）。

---

## 6. 已討論但尚未實作的候選待辦 (Backlog)

以下項目曾與使用者討論過，可視後續需求接續開發：
1. **批次多選工具列**：在網格開啟多選模式，支援一次勾選多張照片／多部影片批次貼標籤或批次移到系統垃圾桶。
2. **影片瞬間書籤（時間點筆記）**：播放影片時隨時記下關鍵秒數與短筆記，點擊即可直接跳轉該瞬間。
3. **「選擇任意圖片作為封面」按鈕**：除了從播放畫面擷取外，直接挑選本機圖片指定為影片封面。
4. **小相機 `.AVI`（Motion JPEG）支援**：純 Python 抽出 MJPG 幀當封面＋解析度／片長，並加「用本機播放器（QuickTime/IINA/VLC）開啟」備援按鈕；或選配安裝 `ffmpeg` 自動即時轉碼串流。
5. **iPhone `.HEIC` / `.HEIF` 照片支援**：透過 macOS `sips` 自動轉縮圖與瀏覽用 JPEG（不改原檔）。
6. **Phase 3（選配）**：將後端重寫為 Rust 雙平台獨立執行檔，維持與本文件相同的 REST API 與 `metadata.json` 格式。
