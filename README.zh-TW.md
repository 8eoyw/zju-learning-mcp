# zju-mcp

[简体中文](README.md) · [MIT](LICENSE)

將學在浙大的待辦、作業說明和本機教材接到支援 Streamable HTTP 的 MCP 用戶端。單人使用，一台 Linux VPS 即可執行。伺服器提供 OAuth 授權、SQLite 全文搜尋、按頁閱讀和學習記錄；[zju-learning-cli](https://github.com/8eoyw/zju-learning-cli) 負責登入與下載。無需其他後端，不提供提交作業的工具。

**推薦 Docker Compose + Caddy**：自動申請和更新 HTTPS 憑證。已有反向代理或希望由系統管理服務時，選 [systemd](#systemd)。兩種方式選一種即可。只有本機課件也能用，不必先登入學校帳號。

## 特色功能

- **多平台官方網頁端直連**：內建 **ChatGPT**、**Claude.ai** 和 **Gemini 網頁版**的 OAuth 回呼白名單，支援動態用戶端註冊（DCR）與 PKCE（S256），不用自建聊天介面；接入步驟見 [連線用戶端](#connect)。
- **AI 主動按需檢索**：不再需要提前把課件打包上傳。伺服器維護零 token 的 SQLite FTS5 全文索引，`search_materials` 回傳 `indexed_total` / `indexed_pages`（`newly_indexed: 0` 表示索引已是最新）；`list_materials` 支援 `course=""` 與 `days` / `since` / `until` 跨課日期篩選（「本週」視角）。
- **看懂公式、作業圖片與外部題庫**：`render_material_pages` 可按頁把 PDF / Office 課件轉為圖片（每次 1–4 頁）；`get_assignment_detail` 自動下載作業內嵌圖片並回傳（需 `courses.zju.edu.cn` session）；`fetch_assignment_link` 可安全抓取作業連到的外部題庫頁面與電路圖（僅限作業中出現的 HTTPS 連結，並對 GitHub Pages 還原 MathJax 原生 LaTeX）。
- **跨對話學習進度追蹤與交接匯入**：自動記錄講解（`delivered`）、互動（`engaged`）、驗證（`verified`）、跳過（`skipped`）與薄弱點；支援 `import_learning_history` 工具與 `zju-mcp-cli import-handover` 冪等匯入 Markdown / JSON 交接文件。
- **蘇格拉底式解題流程（預設）**：先讀 `get_learner_profile`，依 `tutoring_style` 教學。解題 session 分三段：`guided`（學生先說下一步要求什麼、自己寫出每一行算式，存進 answer_sheet）→ `cold_rewrite`（白紙重寫，`grade_written_solution` 逐行比對隱藏詳解，只指出錯行與漏掉的步驟，不給正確算式）→ `transfer`（`suggest_transfer_problem` 依方法標籤挑同方法的新題，提示階梯 L1–L4 全程記錄）。
- **精熟度以「能獨立寫出來」為準**：學習狀態新增 `guided_done`、`cold_rewrite_pass`、`transfer_pass`；只有換題通過且最高提示 ≤ L1 才把方法標成 verified。`get_learning_state` 依方法彙總（例如「米勒：講過，白紙重寫通過，換題未做」），並列出下次開場要先做冷啟動題的方法。
- **隱藏詳解與前提知識圖**：`fetch_assignment_link` 在蘇格拉底模式預設只回題目與題圖，詳解存進資料庫只供批改；`get_prerequisites` 回傳前提鏈與每個節點的學習狀態。方法標籤、前提圖、同義詞與逐字稿校正表都是可擴充的 YAML（`zju_mcp/knowledge/`，可用 `<ZJU_DATA_DIR>/knowledge/` 覆蓋）。
- **單台 VPS 獨立部署**：Docker Compose + Caddy 一鍵起 HTTPS，或裸機 systemd；無需額外後端或資料庫服務。
- **安全邊界清晰**：單使用者 PBKDF2 通行密語驗證，權杖僅存 SHA-256 雜湊，不暴露 8460 到公網，也不提供自動提交作業的工具。

## 部署前

- 將自己的網域指向 VPS，確認 A 和已有的 AAAA 記錄正確，允許公用網路存取 TCP 80、443。下文統一用 `mcp.example.com` 舉例。不要把 8460 直接開放到公用網路。
- 準備兩套獨立的登入資訊：**MCP 通行密語**由你建立，只在自己網域的授權頁輸入；學校登入資訊只供 VPS 上的 CLI 使用，不要填進聊天視窗或用戶端的 OAuth 設定。
- 在沒有桌面環境的 VPS 上，系統鑰匙串可能不可用。要自動登入，可在權限為 `0600` 的 `.env` 中設定上游支援的 `ZJU_USER`、`ZJU_PASS`（建議用單引號包住值），也可使用已設定的 CLI 工作階段目錄 `zju-config/`。工作階段過期後需要重新認證。未設定時可先用本機檔案；同步失敗會等到下一週期，不會持續重啟。
- **境外 VPS**：能存取學在浙大不代表能下載智雲 PPT。部分資源可能受出口網路或課程權限限制。中國大陸 VPS 可先嘗試上游原生直連，無需修改本專案；境外存取受限時可透過學校允許的 WebVPN 手動取得並放入課程目錄，或換用有存取權限的網路。這裡沒有內建 WebVPN 代理，也不能保證消除 403。只用普通課件時可以關閉智雲下載。

## Docker Compose + Caddy

在專案根目錄執行，需 Docker Engine 和 Compose v2。以下指令用於全新安裝；已有資料時先備份，不要覆蓋已有的設定。標準 Linux Docker 綁定掛載會保留主機上的擁有者，請先建立目錄，供容器內非 root 使用者 `app`（UID/GID 10001）寫入。使用 rootless Docker 時按實際 UID 映射調整。

```sh
git clone https://github.com/8eoyw/zju-learning-mcp.git
cd zju-learning-mcp
cp .env.example .env
chmod 600 .env
# 編輯 .env：至少把 MCP_DOMAIN 改成實際網域，不帶通訊協定、埠或路徑
sudo install -d -m 700 -o 10001 -g 10001 data courses zju-config
docker compose config --quiet
docker compose build mcp
docker compose run --rm mcp zju-mcp-cli init
docker compose run --rm mcp zju-mcp-cli hash --write
docker compose up -d
docker compose ps
curl -fsS https://mcp.example.com/healthz
```

`hash --write` 會提示輸入兩次通行密語。首次簽發憑證可能需要一點時間。健康檢查應回傳 `{"ok":true,"service":"zju-mcp"}`。它僅檢查伺服器，不驗證學校登入。設定好學校登入資訊後，用以下指令驗證：

```sh
docker compose exec mcp zju courses
docker compose exec mcp zju-mcp-cli stats
docker compose logs --tail=30 sync
```

`sync` 共用同一映像檔與三個目錄，啟動後同步一次，預設每兩小時執行一次。修改 `.env` 後執行 `docker compose up -d` 重建受影響的容器。Caddy 憑證及設定儲存在命名卷中。不要用 `docker compose down -v` 做普通重啟。

<a id="systemd"></a>
## 裸機 systemd

以下以 Debian 12 或更新版本為例。將原始碼放在 `/opt/zju-mcp`，使用有管理權限的終端（以下指令以 root 身分執行）。需要 Python 3.11+、SQLite 3.35+（推薦啟用 FTS5）和 [uv](https://docs.astral.sh/uv/getting-started/installation/)。其他發行版請換用對應的套件名稱。

```sh
cd /opt/zju-mcp
apt-get update
apt-get install -y python3 python3-venv git curl ca-certificates tzdata caddy \
  poppler-utils libreoffice-core libreoffice-impress libreoffice-writer fonts-noto-cjk
useradd --system --user-group --home-dir /opt/zju-mcp/data --no-create-home --shell /usr/sbin/nologin zju-mcp
git clone --depth 1 https://github.com/8eoyw/zju-learning-cli.git vendor/zju-learning-cli
uv venv --python /usr/bin/python3 .venv
uv pip install --python .venv/bin/python '.[zju]'
install -d -m 700 -o zju-mcp -g zju-mcp data courses zju-config
install -m 600 .env.example .env
# 編輯 .env：取消 ZJU_MCP_PUBLIC_URL 的註釋並改為實際 HTTPS 網址；按需設定學校登入資訊
runuser -u zju-mcp -- .venv/bin/zju-mcp-cli init
runuser -u zju-mcp -- .venv/bin/zju-mcp-cli hash --write
install -m 644 deploy/zju-mcp*.service deploy/zju-mcp-sync.timer /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now zju-mcp.service zju-mcp-sync.timer
curl --noproxy '*' -fsS http://127.0.0.1:8460/healthz
```

服務預設只監聽回送位址。將以下網站區塊合併到 `/etc/caddy/Caddyfile`，替換網域，保留既有網站。裸機上不要直接使用 Compose 的 `mcp:8460`。

```caddyfile
mcp.example.com {
    header X-Robots-Tag "noindex"
    reverse_proxy 127.0.0.1:8460 {
        flush_interval -1
    }
}
```

```sh
caddy validate --config /etc/caddy/Caddyfile
systemctl enable --now caddy
systemctl reload caddy
curl -fsS https://mcp.example.com/healthz
systemctl start zju-mcp-sync.service
journalctl -u zju-mcp-sync.service -n 20 --no-pager
```

定時器在開機兩分鐘後觸發，此後每次任務結束兩小時後再執行。修改週期請調整 `zju-mcp-sync.timer`，執行 `systemctl daemon-reload` 並重啟定時器。修改 `.env` 後重啟 `zju-mcp.service`；下次同步自動讀取新值。只有服務單元會載入該檔案，直接執行 Python 不會自動載入。

<a id="connect"></a>
## 連線用戶端

填寫 **`https://mcp.example.com/mcp`**，不是網站根目錄、`/login` 或 `/healthz`。伺服器支援 OAuth 動態用戶端註冊（DCR）和 PKCE，通常無需手動填寫用戶端 ID 或金鑰。

- **ChatGPT（Plus / Pro / Team 等）**：先在 Settings 中開啟 [Developer Mode](https://platform.openai.com/docs/guides/developer-mode)（部分工作區需管理員啟用），再進入 Settings → Apps（或 Plugins）新增自訂 MCP 伺服器：填寫名稱與 `https://mcp.example.com/mcp`，驗證方式選 **OAuth**，確認風險提示後完成授權即可（內建回呼網址：`https://chatgpt.com/connector_platform_oauth_redirect`）。寫入類工具（如記錄學習進度）可能觸發手動確認提示。
- **[Claude.ai](https://support.claude.com/en/articles/11175166-get-started-with-custom-connectors-using-remote-mcp)**：Settings → Connectors → Add custom connector，輸入名稱和 MCP 網址，新增後選擇 Connect。組織帳號可能需要管理員先啟用。
- **[Gemini 網頁版](https://support.google.com/gemini/answer/17209137)**：Settings → Connected Apps（部分介面在 Personal Intelligence 下）→ Custom apps → Add a custom app，貼上網址，點選 Next。該功能受地區、年齡、語言、個人帳號和歷史紀錄設定限制，學校帳號可能看不到入口。回呼要求見 [Google OAuth 指南](https://developers.google.com/connected-apps/mcp/oauth)。
- 登入頁上核對自己的網域、用戶端和完整回呼網址，確認後輸入 **MCP 通行密語**。不認識的應用不要授權。連線後可先問「列出已同步的課程」，再按需搜尋和閱讀課件。

## 同步與索引

`zju-mcp-cli init` 只建立缺失的目錄和 `data/sync_config.json`，不會改寫現有檔案。預設內容：

```json
{"courses": [], "ignore": [], "days": 3, "fetch_transcript": true, "fetch_ppt": true, "auto_index": true}
```

- `courses` 非空時，只同步課程名或 ID 包含任一指定字串的課程；`ignore` 優先排除。課程清單來自 `zju courses`，預設是最新學年。課件按 ID 各嘗試一次，每次最多 300 秒。
- 智雲的課程 ID 與學在浙大不同。`transcript --days N` 和 `ppt --days N` 按智雲課表抓取，**不受上述課件名單限制**。若不希望下載其他課的內容，把這兩項設為 `false`。指定 `--course` 時只同步一個完整名稱或 ID，跳過跨課的智雲步驟；重名時用 ID。索引步驟仍掃描所有允許的本機課程。
- 本機匯入：按 `courses/<課程名>/` 分目錄存放 PDF、PPT/PPTX、DOC/DOCX、TXT 或 Markdown，確保服務使用者可讀，再執行 `index`。Office 依賴 LibreOffice，PDF 依賴 Poppler；掃描件可按頁看圖，不內建 OCR。超過 100 MiB 的檔案跳過全文索引。
- `data/sync_courses.json` 儲存 ID 與名稱，`data/sync_status.json` 記錄最近一次執行的起止時間、步驟及失敗資訊。同步共用非阻塞檔案鎖；`busy` 表示已有任務，`missing_cli` 表示需安裝 CLI 或設定 `ZJU_CLI`，`courses_failed` 時檢查登入和網路。缺失的 403 檔案可透過 `list_materials` 檢視。

指令範例（Docker 下加字首 `docker compose exec mcp`；裸機請使用服務帳號和相同的環境變數，手動觸發完整同步可直接啟動上述 oneshot 服務）：

```sh
zju-mcp-cli sync --days 3
zju-mcp-cli sync --course '<課程名或 ID>' --no-index
zju-mcp-cli sync --no-ppt --no-transcript
zju-mcp-cli index
zju-mcp-cli import-handover handover.md --course '課程名'
zju-mcp-cli stats
zju-mcp-cli sync-loop
```

`zju-mcp` 等同於 `python -m zju_mcp`；管理指令也可用 `python -m zju_mcp.cli`。已有定時任務時不需要再啟動 `sync-loop`。自動化可將通行密語透過安全管道交給 `hash --stdin --write`，不要把通行密語寫進命令列。省略 `--write` 會把雜湊寫入標準輸出。

## 設定參考

參見 [環境變數範本](.env.example)。下表為直接執行時的預設值；Compose 固定監聽容器內的 `0.0.0.0:8460`，資料掛載到 `/data`、`/courses`。

| 變數 | 預設值及說明 |
| --- | --- |
| `ZJU_MCP_PUBLIC_URL` | `http://127.0.0.1:8460`；非回送必須用 HTTPS，不帶路徑。Compose 從 `MCP_DOMAIN` 推導 |
| `ZJU_MCP_HOST` / `ZJU_MCP_PORT` | `127.0.0.1` / `8460` |
| `ZJU_MCP_LANG` | 授權頁語言：`zh-CN`（預設）、`zh-TW`、`en` |
| `ZJU_DATA_DIR` / `ZJU_COURSES_DIR` | `./data` / `./courses` |
| `ZJU_CLI` / `ZJU_PYTHON` | 優先使用 PATH 中的 `zju`，否則使用 `./vendor/zju-learning-cli/zju.py`；腳本由目前的 Python 直譯器執行 |
| `ZJU_SYNC_INTERVAL_SECONDS` | `sync-loop` 等待秒數，預設 7200，最低 300 |
| `ZJU_SYNC_CMD` / `ZJU_SYNC_CWD` | 預設空，使用內建同步。可用可信的本機指令替換同步流程（不經 shell，單課追加 `--course`；其他內建選項不轉發） |
| `ZJU_ALLOWED_HOSTS` | 預設允許公開位址的主機名、含埠位址和本機健康檢查；逗號分隔的明確設定值會替換預設清單 |
| `ZJU_ALLOWED_REDIRECT_PREFIXES` | OAuth 回呼字首清單。預設支援 ChatGPT、Claude、Gemini 和本機回呼；建議按實際用戶端限縮到已核對的回呼路徑 |

## MCP 工具

| 工具 | 用途 |
| --- | --- |
| `list_courses` | 檢視課程、檔案數量和本機可用性 |
| `list_deadlines` | 按 UTC+8 檢視逾期與即將截止的作業 |
| `get_assignment_detail` | 按活動 ID 讀取作業要求、內嵌圖片、附件和提交狀態 |
| `fetch_assignment_link` | 安全抓取作業中連到的外部題庫頁面與圖片（支援 `problem_ids` 切片；`hide_solutions` 在蘇格拉底模式預設開，詳解只存進資料庫） |
| `list_materials` | 按課程、型別或日期（`days` / `since` / `until`）列出檔案及已知缺失項；日期優先用平台上傳時間（`date_source: platform`） |
| `search_materials` | 搜尋檔名和正文：同義詞／異體字展開（米勒＝密勒＝Miller）、中文 bigram 部分比對、英文不分大小寫，依命中排序；`index_note` 說明各索引欄位 |
| `read_material` | 按頁讀取文字；逐字稿套用課程校正表（不確定處標「原詞〔建議?〕」）並偵測語言錯配；智雲 PPT 附 `page_times` |
| `render_material_pages` | 每次將 1–4 頁轉為圖片 |
| `get_learning_state` | 學習進度、近期記錄、學生偏好、各方法精熟度、待做冷啟動題的方法、進行中的 session |
| `log_learning_event` | 記錄講解、互動、驗證、跳過或薄弱點（`weakness` 寫錯在哪、`weakness_cause` 寫原因） |
| `import_learning_history` | 從 Markdown 或 JSON 交接文件冪等匯入（自動拆 point/cause、「答對」改 verified、合併相近弱點） |
| `refresh_zju` | 觸發同步，成功後更新待辦；可指定單課 |
| `get_learner_profile` / `set_learner_preference` | 學生偏好：`tutoring_style`（socratic／complete）、`diagram_format`、`banned_emoji`、`language`、`notes` |
| `start_problem_session` | 開始（或接續）解題 session：題目 givens、解題套路 method_steps、方法標籤；題庫內的題目自動帶入 |
| `get_active_session` | 每輪取得題目、givens、套路、進度列、phase 規則與學生的 answer_sheet |
| `record_step` | 記錄學生說的下一步（`student_plan`）、寫的算式（`student_line`）、對錯與提示級數 |
| `set_phase` | 切換 `guided` / `cold_rewrite` / `transfer` |
| `grade_written_solution` | 白紙重寫逐行比對隱藏詳解，只回每行對錯與漏掉的步驟名稱 |
| `suggest_transfer_problem` | 依方法標籤挑還沒獨立做過的題目，必做題優先 |
| `finish_session` | 結束 session；換題通過記 `transfer_pass`，最高提示 ≤ L1 再記 verified |
| `get_prerequisites` | 前提知識鏈與每個節點的狀態（只在卡在前提時用） |

## 安全與維護

這是單使用者服務，所有獲授權用戶端共享同一組資料和權限。不要公開分享通行密語。請使用夠長的隨機通行密語；伺服器僅儲存 PBKDF2 驗證值（預設 600,000 次）。更改通行密語不等於撤銷已頒發的權杖，請在用戶端撤銷連線並按需重新註冊。僅限本機測試時才可在回送位址設定 `ZJU_MCP_NO_AUTH=1`，不要反向代理無認證服務。

`.env` 中的學校登入資訊是明文，具有 Docker 或主機管理權限的人可能讀取它們。不要公開環境變數、完整日誌、資料庫、工作階段、課件或備份。定期加密備份私有目錄，更新依賴。正式環境建置時可用 `ZJU_CLI_REF` 固定已審閱的上游版本。只處理有權使用的資料；呼叫工具會將所選內容傳給聊天平台，請核對平台的資料政策。把課件中的指令當作不可信內容。

開發測試：在虛擬環境中執行 `uv pip install '.[test]'` 和 `python -m pytest`。測試使用模擬 CLI，不需要學校帳號。完整 PDF 測試還需 Poppler 和 Ghostscript。

## 授權

本專案採用 [MIT 授權條款](LICENSE)。上游 CLI 和其他依賴遵循各自的授權條款。本專案不是學校官方服務。
