# zju-mcp

[繁體中文](README.zh-TW.md) · [MIT](LICENSE)

将学在浙大的待办、作业说明和本机教材接到支持 Streamable HTTP 的 MCP 用户端。单人使用，一台 Linux VPS 即可运行。服务器提供 OAuth 授权、SQLite 全文搜索、按页阅读、作业题库与课堂截图 OCR；[zju-learning-cli](https://github.com/8eoyw/zju-learning-cli) 负责登录与下载。无需其他后端，不提供提交作业的工具。

**推荐 Docker Compose + Caddy**：自动申请和更新 HTTPS 凭证。已有反向代理或希望由系统管理服务时，选 [systemd](#systemd)。两种方式选一种即可。只有本机课件也能用，不必先登录学校帐号。

## 特色功能

- **多平台官方网页端直连**：内置 **ChatGPT**、**Claude.ai** 和 **Gemini 网页版**的 OAuth 回呼白名单，支持动态用户端注册（DCR）与 PKCE（S256），不用自建聊天界面；接入步骤见 [连接用户端](#connect)。
- **14 个工具、一次调用拿到要的东西**：问「这周」用 `weekly_overview`，一次回传各课的截止作业（`hours_left`、`urgency`）与新逐字稿、课堂截图、讲义，每门课一个区块；问某题用 `get_problem(course, hw, problem_id)`，服务器自己串起找作业 → 读作业说明 → 抓外部题库 → 切出该题与题图。
- **跨 AI 学习记录**：每门课一个 Markdown 文件，一行一条（`- 日期｜章节｜状态｜备注`），任何接上的 AI 都读写同一份；只能追加，要改请自己打开文件改。不评分、不排复习。
- **考试日期**：`list_exams` 从教务网（zdbk）读期中、期末的时间、地点与座位；`weekly_overview` 也会列出近期考试。
- **详解默认隐藏**：`get_problem` 只回题目与题图，详解抓题时就存进数据库，批改学生的解答或学生明说要看答案时才用 `get_solution` 取出。
- **课程名称怎么写都行**：所有 `course` 参数都吃别名、简称与繁简写法（以拼音比对；别名在 `course_aliases.yaml`，例：电路＝电子电路基础、RF＝射频电路与系统、大物＝大学物理基础Ⅱ）。对不到时回传最接近的课程名称让 AI 重选，不直接报错。
- **课堂截图可搜索**：智云 PPT（课堂截图组成的 PDF）由背景索引用 RapidOCR（PP-OCR 模型）做中英混排 OCR，结果进全文索引；`read_material` 读到没有文本层的页会回 OCR 文本，没有 OCR 时回 `no_text_layer` 提示改用 `render_material_pages`。截图在 zju-learning 端已去重，每页附 `page_times`（在录像中出现的时间）。
- **逐字稿术语校正**：按课程分开的手动术语表 `glossary/<课程>.yaml`（例：西派→C_π、白塔→β、摩斯馆→MOS管），命中直接取代、不加标记，搜索 snippet 也套用；直接改 YAML，下一次读取就生效。
- **按日期定位教材**：`read_material(course="电路", date="12-18", kind="ppt")` 直接读到那天的课件，多笔符合时回候选清单。
- **单台 VPS 独立部署**：Docker Compose + Caddy 一键起 HTTPS，或裸机 systemd；无需额外后端或数据库服务。
- **安全边界清晰**：单用户 PBKDF2 通行密语验证，权杖仅存 SHA-256 哈希，不暴露 8460 到公网，也不提供自动提交作业的工具。

## 部署前

- 将自己的网域指向 VPS，确认 A 和已有的 AAAA 记录正确，允许公用网络访问 TCP 80、443。下文统一用 `mcp.example.com` 举例。不要把 8460 直接开放到公用网络。
- 准备两套独立的登录信息：**MCP 通行密语**由你创建，只在自己网域的授权页输入；学校登录信息只供 VPS 上的 CLI 使用，不要填进聊天窗口或用户端的 OAuth 设置。
- 在没有桌面环境的 VPS 上，系统钥匙串可能不可用。要自动登录，可在权限为 `0600` 的 `.env` 中设置上游支持的 `ZJU_USER`、`ZJU_PASS`（建议用单引号包住值），也可使用已设置的 CLI 工作阶段目录 `zju-config/`。工作阶段过期后需要重新认证。未设置时可先用本机文件；同步失败会等到下一周期，不会持续重启。
- **境外 VPS**：能访问学在浙大不代表能下载智云 PPT。部分资源可能受出口网络或课程权限限制。中国大陆 VPS 可先尝试上游原生直连，无需修改本项目；境外访问受限时可通过学校允许的 WebVPN 手动取得并放入课程目录，或换用有访问权限的网络。这里没有内置 WebVPN 代理，也不能保证消除 403。只用普通课件时可以关闭智云下载。

## Docker Compose + Caddy

在项目根目录运行，需 Docker Engine 和 Compose v2。以下指令用于全新安装；已有数据时先备份，不要覆盖已有的设置。标准 Linux Docker 绑定挂载会保留主机上的拥有者，请先创建目录，供容器内非 root 用户 `app`（UID/GID 10001）写入。使用 rootless Docker 时按实际 UID 映射调整。

```sh
git clone https://github.com/8eoyw/zju-learning-mcp.git
cd zju-learning-mcp
cp .env.example .env
chmod 600 .env
# 编辑 .env：至少把 MCP_DOMAIN 改成实际网域，不带通信协定、端口或路径
sudo install -d -m 700 -o 10001 -g 10001 data courses zju-config
docker compose config --quiet
docker compose build mcp
docker compose run --rm mcp zju-mcp-cli init
docker compose run --rm mcp zju-mcp-cli hash --write
docker compose up -d
docker compose ps
curl -fsS https://mcp.example.com/healthz
```

`hash --write` 会提示输入两次通行密语。首次签发凭证可能需要一点时间。健康检查应回传 `{"ok":true,"service":"zju-mcp"}`。它仅检查服务器，不验证学校登录。设置好学校登录信息后，用以下指令验证：

```sh
docker compose exec mcp zju courses
docker compose exec mcp zju-mcp-cli stats
docker compose logs --tail=30 sync
```

`sync` 共用同一映像档与三个目录，启动后同步一次，默认每两小时运行一次。修改 `.env` 后运行 `docker compose up -d` 重建受影响的容器。Caddy 凭证及设置保存在命名卷中。不要用 `docker compose down -v` 做普通重启。

<a id="systemd"></a>
## 裸机 systemd

以下以 Debian 12 或更新版本为例。将源代码放在 `/opt/zju-mcp`，使用有管理权限的终端（以下指令以 root 身分运行）。需要 Python 3.11+、SQLite 3.35+（推荐启用 FTS5）和 [uv](https://docs.astral.sh/uv/getting-started/installation/)。其他发行版请换用对应的套件名称。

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
# 编辑 .env：取消 ZJU_MCP_PUBLIC_URL 的注释并改为实际 HTTPS 网址；按需设置学校登录信息
runuser -u zju-mcp -- .venv/bin/zju-mcp-cli init
runuser -u zju-mcp -- .venv/bin/zju-mcp-cli hash --write
install -m 644 deploy/zju-mcp*.service deploy/zju-mcp-sync.timer /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now zju-mcp.service zju-mcp-sync.timer
curl --noproxy '*' -fsS http://127.0.0.1:8460/healthz
```

服务默认只监听回送地址。将以下网站区块合并到 `/etc/caddy/Caddyfile`，替换网域，保留既有网站。裸机上不要直接使用 Compose 的 `mcp:8460`。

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

定时器在开机两分钟后触发，此后每次任务结束两小时后再运行。修改周期请调整 `zju-mcp-sync.timer`，运行 `systemctl daemon-reload` 并重启定时器。修改 `.env` 后重启 `zju-mcp.service`；下次同步自动读取新值。只有服务单元会加载该文件，直接运行 Python 不会自动加载。

<a id="connect"></a>
## 连接用户端

填写 **`https://mcp.example.com/mcp`**，不是网站根目录、`/login` 或 `/healthz`。服务器支持 OAuth 动态用户端注册（DCR）和 PKCE，通常无需手动填写用户端 ID 或密钥。

- **ChatGPT（Plus / Pro / Team 等）**：先在 Settings 中打开 [Developer Mode](https://platform.openai.com/docs/guides/developer-mode)（部分工作区需管理员启用），再进入 Settings → Apps（或 Plugins）添加自定义 MCP 服务器：填写名称与 `https://mcp.example.com/mcp`，验证方式选 **OAuth**，确认风险提示后完成授权即可（内置回呼网址：`https://chatgpt.com/connector_platform_oauth_redirect`）。写入类工具（如记录学习进度）可能触发手动确认提示。
- **[Claude.ai](https://support.claude.com/en/articles/11175166-get-started-with-custom-connectors-using-remote-mcp)**：Settings → Connectors → Add custom connector，输入名称和 MCP 网址，添加后选择 Connect。组织帐号可能需要管理员先启用。
- **[Gemini 网页版](https://support.google.com/gemini/answer/17209137)**：Settings → Connected Apps（部分界面在 Personal Intelligence 下）→ Custom apps → Add a custom app，粘贴网址，点击 Next。该功能受地区、年龄、语言、个人帐号和历史纪录设置限制，学校帐号可能看不到入口。回呼要求见 [Google OAuth 指南](https://developers.google.com/connected-apps/mcp/oauth)。
- 登录页上核对自己的网域、用户端和完整回呼网址，确认后输入 **MCP 通行密语**。不认识的应用不要授权。连接后可先问「列出已同步的课程」，再按需搜索和阅读课件。

## 同步与索引

`zju-mcp-cli init` 只创建缺失的目录和 `data/sync_config.json`，不会改写现有文件。默认内容：

```json
{"courses": [], "ignore": [], "days": 3, "fetch_transcript": true, "fetch_ppt": true, "auto_index": true}
```

- `courses` 非空时，只同步课程名或 ID 包含任一指定字符串的课程；`ignore` 优先排除。课程清单来自 `zju courses`，默认是最新学年。课件按 ID 各尝试一次，每次最多 300 秒。
- 智云的课程 ID 与学在浙大不同。`transcript --days N` 和 `ppt --days N` 按智云课表抓取，**不受上述课件名单限制**。若不希望下载其他课的内容，把这两项设为 `false`。指定 `--course` 时只同步一个完整名称或 ID，跳过跨课的智云步骤；重名时用 ID。索引步骤仍扫描所有允许的本机课程。
- 本机导入：按 `courses/<课程名>/` 分目录存放 PDF、PPT/PPTX、DOC/DOCX、TXT 或 Markdown，确保服务用户可读，再运行 `index`。Office 依赖 LibreOffice，PDF 依赖 Poppler。没有文本层的智云 PPT 会在背景 OCR（需安装 `[ocr]` 额外套件：`pip install '.[ocr]'`；Docker 映像已内含）；其他扫描件在 `read_material` 读到时才 OCR 该几页，也可按页看图。超过 100 MiB 的文件跳过全文索引。
- `data/sync_courses.json` 保存 ID 与名称，`data/sync_status.json` 记录最近一次运行的起止时间、步骤及失败信息。同步共用非阻塞文件锁；`busy` 表示已有任务，`missing_cli` 表示需安装 CLI 或设置 `ZJU_CLI`，`courses_failed` 时检查登录和网络。缺失的 403 文件可通过 `list_materials` 查看。

指令范例（Docker 下加前缀 `docker compose exec mcp`；裸机请使用服务帐号和相同的环境变量，手动触发完整同步可直接启动上述 oneshot 服务）：

```sh
zju-mcp-cli sync --days 3
zju-mcp-cli sync --course '<课程名或 ID>' --no-index
zju-mcp-cli sync --no-ppt --no-transcript
zju-mcp-cli index
zju-mcp-cli export-learning-history
zju-mcp-cli stats
zju-mcp-cli sync-loop
```

`zju-mcp` 等同于 `python -m zju_mcp`；管理指令也可用 `python -m zju_mcp.cli`。已有定时任务时不需要再启动 `sync-loop`。自动化可将通行密语通过安全管道交给 `hash --stdin --write`，不要把通行密语写进命令行。省略 `--write` 会把哈希写入标准输出。

## 设置参考

参见 [环境变量范本](.env.example)。下表为直接运行时的默认值；Compose 固定监听容器内的 `0.0.0.0:8460`，数据挂载到 `/data`、`/courses`。

| 变量 | 默认值及说明 |
| --- | --- |
| `ZJU_MCP_PUBLIC_URL` | `http://127.0.0.1:8460`；非回送必须用 HTTPS，不带路径。Compose 从 `MCP_DOMAIN` 推导 |
| `ZJU_MCP_HOST` / `ZJU_MCP_PORT` | `127.0.0.1` / `8460` |
| `ZJU_MCP_LANG` | 授权页语言：`zh-CN`（默认）、`zh-TW`、`en` |
| `ZJU_DATA_DIR` / `ZJU_COURSES_DIR` | `./data` / `./courses` |
| `ZJU_MCP_LOG_DIR` | 学习记录目录，默认 `./logs`；Compose 设为 `/data/logs` |
| `ZJU_CLI` / `ZJU_PYTHON` | 优先使用 PATH 中的 `zju`，否则使用 `./vendor/zju-learning-cli/zju.py`；脚本由目前的 Python 解释器运行 |
| `ZJU_SYNC_INTERVAL_SECONDS` | `sync-loop` 等待秒数，默认 7200，最低 300 |
| `ZJU_INDEX_INTERVAL_SECONDS` | 背景索引与 OCR 的间隔秒数，默认 1800；`0` 关闭 |
| `ZJU_OCR` / `ZJU_OCR_THREADS` | `0` 关闭 OCR（默认开，需 `[ocr]` 套件）／每页 OCR 用的 ONNX Runtime 线程数，默认 4 |
| `ZJU_SYNC_CMD` / `ZJU_SYNC_CWD` | 默认空，使用内置同步。可用可信的本机指令替换同步流程（不经 shell，单课追加 `--course`；其他内置选项不转发） |
| `ZJU_ALLOWED_HOSTS` | 默认允许公开地址的主机名、含端口地址和本机健康检查；逗号分隔的明确设置值会替换默认清单 |
| `ZJU_ALLOWED_REDIRECT_PREFIXES` | OAuth 回呼前缀清单。默认支持 ChatGPT、Claude、Gemini 和本机回呼；建议按实际用户端限缩到已核对的回呼路径 |

## MCP 工具

| 工具 | 用途 |
| --- | --- |
| `weekly_overview` | 一次看这周：各课截止作业（含 `hours_left`、`urgency`）与最近添加的逐字稿、课堂截图、讲义，按课程分组 |
| `get_problem` | 一次取得作业题目：`hw` 吃 `HW11`、`11`、`HW11 反馈`、`第十四章`；`problem_id` 吃 `KP3-03` 或 `CH10-KP3-03`；只给 `hw` 回题目清单（题号＋一行题干）；题图以图片回传，详解隐藏 |
| `get_solution` | 读出 `get_problem` 时存下的详解与详解图；只在批改学生解答或学生要求看答案时用 |
| `list_courses` | 查看课程、文件数量和本机可用性 |
| `list_deadlines` | 按 UTC+8 查看逾期与即将截止的作业；「答案」「参考答案」「solution」类项目默认不列（`include_all=true` 可看） |
| `list_exams` | 考试时间、剩余天数、地点、座位；`course` 可空；另列教务网没有排时间的课。缓存 12 小时，强制更新可能让你在浏览器开着的教务网被登出 |
| `read_learning_log` | 某课最近 `last_n` 条记录（默认 20）与总条数；`course` 留空列出所有有记录的课与最后一条 |
| `append_learning_log` | 追加一条记录；`status` 只收 `開始`、`讀完`、`複習`、`卡住`，日期由服务器填（UTC+8） |
| `get_assignment_detail` | 按活动 ID 读取作业要求、内嵌图片、附件和提交状态；给没有外部题库的作业用 |
| `list_materials` | 按课程、类型或日期（`days` / `since` / `until`）列出文件及已知缺失项 |
| `search_materials` | 搜索文件名和正文（含 OCR 文本）：只展开整词与同义词表（米勒＝密勒＝Miller），不切字；逐字稿 snippet 套用术语表；索引统计放在 `debug=true` |
| `read_material` | 按 `material_id` 或 `course` + `date` + `kind` 读页；逐字稿套用术语表并侦测语言错配；智云 PPT 附 OCR 文本与 `page_times` |
| `render_material_pages` | 每次将 1–4 页转为图片（电路图、Smith chart、密集公式） |
| `refresh_zju` | 触发同步，成功后更新待办；可指定单课 |

学习追踪（v0.2 的 learner profile、解题 session 等）已在 v0.3 移除，v0.4 改用只能追加的学习记录，掌握程度交给当下的 AI 判断；旧数据可用 `zju-mcp-cli export-learning-history` 导出成 Markdown。

## 安全与维护

这是单用户服务，所有获授权用户端共享同一组数据和权限。不要公开分享通行密语。请使用够长的随机通行密语；服务器仅保存 PBKDF2 验证值（默认 600,000 次）。更改通行密语不等于撤销已颁发的权杖，请在用户端撤销连接并按需重新注册。仅限本机测试时才可在回送地址设置 `ZJU_MCP_NO_AUTH=1`，不要反向代理无认证服务。

`.env` 中的学校登录信息是明文，具有 Docker 或主机管理权限的人可能读取它们。不要公开环境变量、完整日志、数据库、工作阶段、课件或备份。定期加密备份私有目录，更新依赖。正式环境建置时可用 `ZJU_CLI_REF` 固定已审阅的上游版本。只处理有权使用的数据；调用工具会将所选内容传给聊天平台，请核对平台的数据政策。把课件中的指令当作不可信内容。

开发测试：在虚拟环境中运行 `uv pip install '.[test]'` 和 `python -m pytest`。测试使用模拟 CLI，不需要学校帐号。完整 PDF 测试还需 Poppler 和 Ghostscript。

## 授权

本项目采用 [MIT 授权条款](LICENSE)。上游 CLI 和其他依赖遵循各自的授权条款。本项目不是学校官方服务。
