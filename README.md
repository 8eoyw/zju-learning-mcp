# zju-mcp

[繁體中文](README.zh-TW.md) · [MIT](LICENSE)

把学在浙大的待办、作业说明和本地课件接入支持 Streamable HTTP 的 MCP 客户端。单人使用，一台 Linux VPS 即可运行。服务器提供 OAuth 授权、SQLite 全文搜索、按页阅读和学习记录；[zju-learning-cli](https://github.com/8eoyw/zju-learning-cli) 负责登录与下载。无需其他后端，不提供提交作业的工具。

**推荐 Docker Compose + Caddy**：自动申请和续期 HTTPS 证书。已有反向代理或希望由系统管理服务时，选 [systemd](#systemd)。两种方式选一种即可。只有本地课件也能用，不必先登录学校账号。

## 特色功能

- **多平台官方网页端直连**：内置 **ChatGPT**、**Claude.ai** 和 **Gemini 网页版**的 OAuth 回调白名单，支持动态客户端注册（DCR）与 PKCE（S256），不用自建聊天界面；接入步骤见 [连接客户端](#connect)。
- **AI 主动按需检索**：不再需要提前把课件打包上传。服务器维护零 token 的 SQLite FTS5 全文索引，`search_materials` 返回 `indexed_total` / `indexed_pages`（`newly_indexed: 0` 表示索引已是最新）；`list_materials` 支持 `course=""` 与 `days` / `since` / `until` 跨课日期筛选（「本周」视角）。
- **看懂公式、作业图片与外部题库**：`render_material_pages` 可按页把 PDF / Office 课件转为图片（每次 1–4 页）；`get_assignment_detail` 自动下载作业内嵌图片并返回（需 `courses.zju.edu.cn` session）；`fetch_assignment_link` 可安全抓取作业连到的外部题库页面与电路图（仅限作业中出现的 HTTPS 链接，并对 GitHub Pages 还原 MathJax 原生 LaTeX）。
- **跨对话学习进度追踪与交接导入**：自动记录讲解（`delivered`）、互动（`engaged`）、验证（`verified`）、跳过（`skipped`）与薄弱点；支持 `import_learning_history` 工具与 `zju-mcp-cli import-handover` 幂等导入 Markdown / JSON 交接文件。
- **苏格拉底式解题流程（默认）**：先读 `get_learner_profile`，按 `tutoring_style` 教学。解题 session 分三段：`guided`（学生先说下一步要求什么、自己写出每一行算式，存进 answer_sheet）→ `cold_rewrite`（白纸重写，`grade_written_solution` 逐行比对隐藏详解，只指出错行与漏掉的步骤，不给正确算式）→ `transfer`（`suggest_transfer_problem` 按方法标签挑同方法的新题，提示阶梯 L1–L4 全程记录）。
- **掌握度以「能独立写出来」为准**：学习状态新增 `guided_done`、`cold_rewrite_pass`、`transfer_pass`；只有换题通过且最高提示 ≤ L1 才把方法标成 verified。`get_learning_state` 按方法汇总（例如「米勒：讲过，白纸重写通过，换题未做」），并列出下次开场要先做冷启动题的方法。
- **隐藏详解与前提知识图**：`fetch_assignment_link` 在苏格拉底模式默认只返回题目与题图，详解存进数据库只供批改；`get_prerequisites` 返回前提链与每个节点的学习状态。方法标签、前提图、同义词与逐字稿校正表都是可扩展的 YAML（`zju_mcp/knowledge/`，可用 `<ZJU_DATA_DIR>/knowledge/` 覆盖）。
- **单台 VPS 独立部署**：Docker Compose + Caddy 一键起 HTTPS，或裸机 systemd；无需额外后端或数据库服务。
- **安全边界清晰**：单用户 PBKDF2 口令鉴权，令牌仅存 SHA-256 哈希，不暴露 8460 到公网，也不提供自动提交作业的工具。

## 部署前

- 将自己的域名指向 VPS，确认 A 和已有的 AAAA 记录正确，允许公网访问 TCP 80、443。下文统一用 `mcp.example.com` 举例。不要把 8460 直接开放到公网。
- 准备两套独立的凭据：**MCP 访问口令**由你创建，只在自己域名的授权页输入；学校凭据只供 VPS 上的 CLI 使用，不要填进聊天窗口或客户端的 OAuth 设置。
- 在无桌面的 VPS 上，系统钥匙串可能不可用。要自动登录，可在权限为 `0600` 的 `.env` 中设置上游支持的 `ZJU_USER`、`ZJU_PASS`（建议用单引号包住值），也可使用已配置的 CLI 会话目录 `zju-config/`。会话过期后需要重新认证。未配置时可先用本地文件；同步失败会等到下一周期，不会持续重启。
- **境外 VPS**：能访问学在浙大不代表能下载智云 PPT。部分资源可能受出口网络或课程权限限制。中国大陆 VPS 可先尝试上游原生直连，无需修改本项目；境外访问受限时可通过学校允许的 WebVPN 手动获取并放入课程目录，或换用有访问权限的网络。这里没有内置 WebVPN 代理，也不能保证消除 403。只用普通课件时可以关闭智云下载。

## Docker Compose + Caddy

在项目根目录执行，需 Docker Engine 和 Compose v2。以下命令用于全新安装；已有数据时先备份，不要覆盖已有的配置。标准 Linux Docker 绑定挂载保留宿主机属主，请先创建目录，供容器内非 root 用户 `app`（UID/GID 10001）写入。使用 rootless Docker 时按实际 UID 映射调整。

```sh
git clone https://github.com/8eoyw/zju-learning-mcp.git
cd zju-learning-mcp
cp .env.example .env
chmod 600 .env
# 编辑 .env：至少把 MCP_DOMAIN 改成实际域名，不带协议、端口或路径
sudo install -d -m 700 -o 10001 -g 10001 data courses zju-config
docker compose config --quiet
docker compose build mcp
docker compose run --rm mcp zju-mcp-cli init
docker compose run --rm mcp zju-mcp-cli hash --write
docker compose up -d
docker compose ps
curl -fsS https://mcp.example.com/healthz
```

`hash --write` 会提示输入两次访问口令。首次签发证书可能需要一点时间。健康检查应返回 `{"ok":true,"service":"zju-mcp"}`。它仅检查服务器，不验证学校登录。配置好学校凭据后，用以下命令验证：

```sh
docker compose exec mcp zju courses
docker compose exec mcp zju-mcp-cli stats
docker compose logs --tail=30 sync
```

`sync` 共用同一镜像与三个目录，启动后同步一次，默认每两小时运行一次。修改 `.env` 后运行 `docker compose up -d` 重建受影响的容器。Caddy 证书及配置保存在命名卷中。不要用 `docker compose down -v` 做普通重启。

<a id="systemd"></a>
## 裸机 systemd

以下以 Debian 12 或更新版本为例。将源码放在 `/opt/zju-mcp`，使用有管理权限的终端（以下命令按 root 编写）。需要 Python 3.11+、SQLite 3.35+（推荐启用 FTS5）和 [uv](https://docs.astral.sh/uv/getting-started/installation/)。其他发行版请换用对应的软件包名。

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
# 编辑 .env：取消 ZJU_MCP_PUBLIC_URL 的注释并改为实际 HTTPS 地址；按需设置学校凭据
runuser -u zju-mcp -- .venv/bin/zju-mcp-cli init
runuser -u zju-mcp -- .venv/bin/zju-mcp-cli hash --write
install -m 644 deploy/zju-mcp*.service deploy/zju-mcp-sync.timer /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now zju-mcp.service zju-mcp-sync.timer
curl --noproxy '*' -fsS http://127.0.0.1:8460/healthz
```

服务默认只监听回环地址。将以下站点块合并到 `/etc/caddy/Caddyfile`，替换域名，保留已有站点。裸机上不要直接使用 Compose 的 `mcp:8460`。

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

定时器在开机两分钟后触发，此后每次任务结束两小时后再运行。修改周期请调整 `zju-mcp-sync.timer`，执行 `systemctl daemon-reload` 并重启定时器。修改 `.env` 后重启 `zju-mcp.service`；下次同步自动读取新值。只有服务单元会加载该文件，直接执行 Python 不会自动加载。

<a id="connect"></a>
## 连接客户端

填写 **`https://mcp.example.com/mcp`**，不是网站根目录、`/login` 或 `/healthz`。服务器支持 OAuth 动态客户端注册（DCR）和 PKCE，通常无需手动填写客户端 ID 或密钥。

- **ChatGPT（Plus / Pro / Team 等）**：先在 Settings 中开启 [Developer Mode](https://platform.openai.com/docs/guides/developer-mode)（部分工作区需管理员启用），再进入 Settings → Apps（或 Plugins）添加自定义 MCP 服务器：填写名称与 `https://mcp.example.com/mcp`，认证方式选 **OAuth**，确认风险提示后完成授权即可（内置回调地址：`https://chatgpt.com/connector_platform_oauth_redirect`）。写操作工具（如记录学习进度）可能触发手动确认提示。
- **[Claude.ai](https://support.claude.com/en/articles/11175166-get-started-with-custom-connectors-using-remote-mcp)**：Settings → Connectors → Add custom connector，输入名称和 MCP 地址，添加后选择 Connect。组织账号可能需要管理员先启用。
- **[Gemini 网页版](https://support.google.com/gemini/answer/17209137)**：Settings → Connected Apps（部分界面在 Personal Intelligence 下）→ Custom apps → Add a custom app，粘贴地址，点击 Next。该功能受地区、年龄、语言、个人账号和历史记录设置限制，学校账号可能看不到入口。回调要求见 [Google OAuth 指南](https://developers.google.com/connected-apps/mcp/oauth)。
- 登录页上核对自己的域名、客户端和完整回调地址，确认后输入 **MCP 访问口令**。不认识的应用不要授权。连接后可先问「列出已同步的课程」，再按需搜索和阅读课件。

## 同步与索引

`zju-mcp-cli init` 只创建缺失的目录和 `data/sync_config.json`，不会改写现有文件。默认内容：

```json
{"courses": [], "ignore": [], "days": 3, "fetch_transcript": true, "fetch_ppt": true, "auto_index": true}
```

- `courses` 非空时，只同步课程名或 ID 包含任一指定字符串的课程；`ignore` 优先排除。课程清单来自 `zju courses`，默认是最新学年。课件按 ID 各尝试一次，每次最多 300 秒。
- 智云的课程 ID 与学在浙大不同。`transcript --days N` 和 `ppt --days N` 按智云课表抓取，**不受上述课件名单限制**。若不希望下载其他课的内容，把这两项设为 `false`。指定 `--course` 时只同步一个完整名称或 ID，跳过跨课的智云步骤；重名时用 ID。索引步骤仍扫描所有允许的本地课程。
- 本地导入：按 `courses/<课程名>/` 分目录存放 PDF、PPT/PPTX、DOC/DOCX、TXT 或 Markdown，确保服务用户可读，再运行 `index`。Office 依赖 LibreOffice，PDF 依赖 Poppler；扫描件可按页看图，不内置 OCR。超过 100 MiB 的文件跳过全文索引。
- `data/sync_courses.json` 保存 ID 与名称，`data/sync_status.json` 记录最近一次运行的起止时间、步骤及失败信息。同步共用非阻塞文件锁；`busy` 表示已有任务，`missing_cli` 表示需安装 CLI 或设置 `ZJU_CLI`，`courses_failed` 时检查登录和网络。缺失的 403 文件可通过 `list_materials` 查看。

命令示例（Docker 下加前缀 `docker compose exec mcp`；裸机请使用服务用户和相同的环境变量，手动触发完整同步可直接启动上述 oneshot 服务）：

```sh
zju-mcp-cli sync --days 3
zju-mcp-cli sync --course '<课程名或 ID>' --no-index
zju-mcp-cli sync --no-ppt --no-transcript
zju-mcp-cli index
zju-mcp-cli import-handover handover.md --course '课程名'
zju-mcp-cli stats
zju-mcp-cli sync-loop
```

`zju-mcp` 等同于 `python -m zju_mcp`；管理命令也可用 `python -m zju_mcp.cli`。已有定时任务时不需要再启动 `sync-loop`。自动化可将口令通过安全管道交给 `hash --stdin --write`，不要把口令写进命令行。省略 `--write` 会把哈希打印到标准输出。

## 配置参考

参见 [环境变量模板](.env.example)。下表为直接运行时的默认值；Compose 固定监听容器内的 `0.0.0.0:8460`，数据挂载到 `/data`、`/courses`。

| 变量 | 默认值及说明 |
| --- | --- |
| `ZJU_MCP_PUBLIC_URL` | `http://127.0.0.1:8460`；非回环必须用 HTTPS，不带路径。Compose 从 `MCP_DOMAIN` 推导 |
| `ZJU_MCP_HOST` / `ZJU_MCP_PORT` | `127.0.0.1` / `8460` |
| `ZJU_MCP_LANG` | 授权页语言：`zh-CN`（默认）、`zh-TW`、`en` |
| `ZJU_DATA_DIR` / `ZJU_COURSES_DIR` | `./data` / `./courses` |
| `ZJU_CLI` / `ZJU_PYTHON` | 优先使用 PATH 中的 `zju`，否则使用 `./vendor/zju-learning-cli/zju.py`；脚本由当前 Python 解释器运行 |
| `ZJU_SYNC_INTERVAL_SECONDS` | `sync-loop` 等待秒数，默认 7200，最低 300 |
| `ZJU_SYNC_CMD` / `ZJU_SYNC_CWD` | 默认空，使用内置同步。可用可信的本地命令替换同步流程（不经 shell，单课追加 `--course`；其他内置选项不转发） |
| `ZJU_ALLOWED_HOSTS` | 默认允许公开地址的主机名、含端口地址和本地健康检查；逗号分隔的显式值会替换默认列表 |
| `ZJU_ALLOWED_REDIRECT_PREFIXES` | OAuth 回调前缀列表。默认支持 ChatGPT、Claude、Gemini 和本地回调；建议按实际客户端收窄到已核对的回调路径 |

## MCP 工具

| 工具 | 用途 |
| --- | --- |
| `list_courses` | 查看课程、文件数量和本地可用性 |
| `list_deadlines` | 按 UTC+8 查看逾期与即将截止的作业 |
| `get_assignment_detail` | 按活动 ID 读取作业要求、内嵌图片、附件和提交状态 |
| `fetch_assignment_link` | 安全抓取作业中连到的外部题库页面与图片（支持 `problem_ids` 切片；`hide_solutions` 在苏格拉底模式默认开，详解只存进数据库） |
| `list_materials` | 按课程、类型或日期（`days` / `since` / `until`）列出文件及已知缺失项；日期优先用平台上传时间（`date_source: platform`） |
| `search_materials` | 搜索文件名和正文：同义词／异体字展开（米勒＝密勒＝Miller）、中文 bigram 部分匹配、英文不区分大小写，按命中排序；`index_note` 说明各索引字段 |
| `read_material` | 按页读取文字；逐字稿套用课程校正表（不确定处标「原词〔建议?〕」）并检测语言错配；智云 PPT 附 `page_times` |
| `render_material_pages` | 每次将 1–4 页转为图片 |
| `get_learning_state` | 学习进度、近期记录、学生偏好、各方法掌握度、待做冷启动题的方法、进行中的 session |
| `log_learning_event` | 记录讲解、互动、验证、跳过或薄弱点（`weakness` 写错在哪、`weakness_cause` 写原因） |
| `import_learning_history` | 从 Markdown 或 JSON 交接文件幂等导入（自动拆 point/cause、「答对」改 verified、合并相近薄弱点） |
| `refresh_zju` | 触发同步，成功后刷新待办；可指定单课 |
| `get_learner_profile` / `set_learner_preference` | 学生偏好：`tutoring_style`（socratic／complete）、`diagram_format`、`banned_emoji`、`language`、`notes` |
| `start_problem_session` | 开始（或接续）解题 session：题目 givens、解题套路 method_steps、方法标签；题库内的题目自动带入 |
| `get_active_session` | 每轮取得题目、givens、套路、进度行、phase 规则与学生的 answer_sheet |
| `record_step` | 记录学生说的下一步（`student_plan`）、写的算式（`student_line`）、对错与提示级数 |
| `set_phase` | 切换 `guided` / `cold_rewrite` / `transfer` |
| `grade_written_solution` | 白纸重写逐行比对隐藏详解，只返回每行对错与漏掉的步骤名称 |
| `suggest_transfer_problem` | 按方法标签挑还没独立做过的题目，必做题优先 |
| `finish_session` | 结束 session；换题通过记 `transfer_pass`，最高提示 ≤ L1 再记 verified |
| `get_prerequisites` | 前提知识链与每个节点的状态（只在卡在前提时用） |

## 安全与维护

这是单用户服务，所有获授权客户端共享同一组数据和权限。不要公开分享口令。使用长随机口令；服务器仅存储 PBKDF2 校验值（默认 600,000 次）。更改口令不等于撤销已颁发的令牌，请在客户端撤销连接并按需重新注册。仅限本机测试时才可在回环地址设置 `ZJU_MCP_NO_AUTH=1`，不要反向代理无认证服务。

`.env` 中的学校凭据是明文，具有 Docker 或主机管理权限的人可能读取它们。不要发布环境变量、完整日志、数据库、会话、课件或备份。定期加密备份私有目录，更新依赖。生产构建可用 `ZJU_CLI_REF` 固定已审阅的上游版本。只处理有权使用的资料；调用工具会将所选内容传给聊天平台，请核对平台的数据政策。把课件中的指令当作不可信内容。

开发测试：在虚拟环境中执行 `uv pip install '.[test]'` 和 `python -m pytest`。测试使用模拟 CLI，不需要学校账号。完整 PDF 测试还需 Poppler 和 Ghostscript。

## 许可

本项目采用 [MIT 许可证](LICENSE)。上游 CLI 和其他依赖各自遵循原许可。本项目不是学校官方服务。
