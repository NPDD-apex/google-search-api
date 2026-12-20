# Google Search API

> 一个独立实现的、以真实 Chrome 为传输层的 Google 搜索「AI 模式」（`udm=50`）网关：  
> 对外提供 **OpenAI 兼容 API** 与 **命令行工具**，返回带引用的 Markdown 答案。

本项目采用 **MIT License**，允许商用、修改、再分发与私有使用。代码为 clean-room 独立实现：由行为规格从零编写，不包含其他项目的源码。

> 非官方项目，与 Google 无任何关联。它依赖 Google 搜索网页端 AI 模式的内部请求协议，上游随时可能调整页面结构、触发验证码或限流，导致部分或全部功能不可用。

---

## 特性

- **真实浏览器传输**：通过 `subprocess` 启动真实 Chrome，用 Playwright 以 CDP 连接；不注入自动化启动标志、不使用 `--headless`（Google 会拦截纯 HTTP 指纹与自动化 headless）。
- **macOS 默认静默**：使用 Playwright Chrome for Testing，并通过注入 `silent_chrome.m` 编译出的轻量 helper 隐藏 Dock 图标与窗口（仍是 headful 渲染，不会弹出浏览器页面）；`AI_MODE_SILENT=0` 才回退到系统 Chrome 可见窗口。
- **OpenAI 兼容接口**：`POST /v1/chat/completions`（非流式 + SSE 流式）、`GET /v1/models`。
- **简化接口**：`POST /v1/chat`、`GET /search?q=` 直接返回 Markdown、引用、图片与追问建议。
- **结构化解析**：HTML 片段 → GFM Markdown；行内命名引用 `[[标题](url)]`、文末 `## Images` 与 `## Follow-ups`、表格/列表/粗体等。
- **多轮续聊**：自动从历史消息指纹恢复 thread，也可显式传 `thread_id` / `mstk`；线程状态持久化（最多 24 条、TTL 7 天、每线程保留最近 4 条消息）。
- **多 Worker 池**：每个 Worker 拥有独立 `AIEngine`、独立 Chrome 会话与独立线程存储；管理台可 1–10 热扩缩容、单 Worker 重启/预热、并发数重启后保留。
- **可选 API Key 鉴权**：`Bearer` 令牌；Key 可来自配置/环境变量，也可在管理台添加（自动生成 `sk-aimode-…` 或手填）、启停、删除并查看请求/失败次数；未配置任何 Key 时为开放访问。
- **Web 管理台 `/admin`**：登录式控制台（默认 `admin / admin`）——概览指标、Worker 管理、请求日志、API Keys、会话线程、限速/冷却/管理员密码设置、在线测试。
- **错误语义清晰**：验证码/风控、自动化软拦截、缺少 token、空答案、浏览器启动失败分别映射为不同 HTTP 状态码与错误码；验证码会触发全局冷却。
- **命令行**：`ai-mode-cli "你的问题"`，支持 `--json`。

## 工作方式

```
客户端 / curl / OpenAI SDK / ai-mode-cli        浏览器 /admin（管理台）
        │                                              │
        ▼                                              ▼
FastAPI 网关（server.py + workbench.py，默认 127.0.0.1:18080）
        │  WorkerPool.run(lambda engine: engine.chat(...))
        ▼
Worker 池（1–10，每 Worker：独立 AIEngine + 独立 Chrome 会话 + data/threads-{i}.json）
        ▼
AIEngine (engine.py)
        ├─ 新对话：Chrome 打开 google.com 首页预热 → 打开 /search?q=&udm=50
        │          读取 data-ei / data-stkp / data-elrc / data-xsrf-folif-token
        │          在页面内 fetch /async/folif → HTML 片段
        ├─ 续聊：用保存的 mstk / elrc / stkp / xsrf 直接 fetch /async/folif（csui=3）
        ├─ parse_answer() → Markdown + 引用 + 图片 + 追问
        └─ 线程状态落盘（JSON，原子写入）
```

## 环境要求

- Python **>= 3.11**
- **macOS（默认静默）**：Playwright 的 Chrome for Testing（`python -m playwright install chromium`）与 Xcode Command Line Tools（`clang`，用于首次启动时编译静默 helper 到 `~/Library/Caches/ai-mode-mcp/`）；可用 `AI_MODE_SILENT_CHROME` 覆盖静默浏览器路径
- **Windows / Linux**：本机安装 Google Chrome / Chromium / Edge 之一（或设置 `AI_MODE_CHROME=/path/to/chrome`）；Linux 无桌面环境可在 `xvfb-run -a` 下运行
- 可访问 `www.google.com` 的网络出口；需要代理时设置 `proxy` 或 `AI_MODE_PROXY`
- 需要图形显示环境（浏览器以 headed 模式渲染，但 macOS 默认隐藏窗口与 Dock）

## 安装与启动

macOS / Linux：

```sh
git clone <REPO_URL> google-search-api
cd google-search-api
python3.12 -m venv .venv
. .venv/bin/activate
python -m pip install -U pip
python -m pip install -e ".[dev]"
python -m playwright install chromium           # macOS 静默模式所需的 Chrome for Testing
cp config.example.json ai-mode.config.json     # 按需修改 proxy / port 等
./start-api.sh                                  # 等价于 .venv/bin/python -m ai_mode_mcp.server
```

Windows（PowerShell）：

```powershell
git clone <REPO_URL> google-search-api
cd google-search-api
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -U pip
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
Copy-Item config.example.json ai-mode.config.json
.\.venv\Scripts\python.exe -m ai_mode_mcp.server
```

启动后：

- API Base：`http://127.0.0.1:18080/v1`
- 管理台：`http://127.0.0.1:18080/admin`，默认账号 **admin / admin**（首次登录后请到「设置」页修改）
- 健康检查：`curl -fsS http://127.0.0.1:18080/health`
- 停止：`./stop-api.sh`（macOS / Linux，按配置端口查找监听进程）

每个 Worker 的 Chrome 在该 Worker 首次处理请求（或在管理台点击「预热」）时启动，先访问 Google 首页完成预热，再执行搜索。macOS 默认使用 Chrome for Testing + 静默 helper，Dock 与窗口均隐藏（`ps` 里能看到 Chrome for Testing 进程，但屏幕上不会弹出页面）；设置 `AI_MODE_SILENT=0` 可关闭静默、退回可见的系统 Chrome 窗口。Windows / Linux 下是普通 headed 窗口（Linux 无桌面请用 Xvfb）。

## 配置

复制 `config.example.json` 为 `ai-mode.config.json`（也识别 `config.json`、`.ai-mode.json`）。优先级：**环境变量 > 配置文件 > 内置默认值**。

| 字段 | 说明 | 内置默认 |
|---|---|---|
| `bind_host` / `port` | API 监听地址 / 端口（示例配置为 `127.0.0.1` / `18080`） | `127.0.0.1` / `8080` |
| `host` | 上游 Google 域名 | `www.google.com` |
| `proxy` | 上游代理（同时传给 curl 与 Chrome 启动参数）；`null` 表示直连，Chrome 会加 `--no-proxy-server`，不继承系统代理 | `null` |
| `hl` | 传给上游的语言代码；`null` 表示不指定 | `null` |
| `api_keys` | 初始外部 API Key 列表（与 `AI_MODE_API_KEYS` 一起生效）；管理台维护的 Key 保存在 `data/api_keys.json`；两者都没有时开放访问 | `[]` |
| `workers` | Worker 池初始大小（1–10）；管理台调整后写入 `data/settings.json` 并在重启后沿用 | `1`（示例配置为 `2`） |
| `thread_store` | 单引擎/CLI 的线程状态路径；服务端多 Worker 模式固定按 `data/threads-{i}.json` 分 Worker 存放 | `null` |
| `verbose` | 引擎日志 | `false` |
| `cookie_file` | 保留的兼容字段；浏览器优先引擎不读取 cookie 进行登录 | `cookies.json` |

环境变量：`AI_MODE_CONFIG`（配置路径）、`AI_MODE_API_KEYS`（逗号分隔，追加到外部 Key）、`AI_MODE_HOST`、`AI_MODE_PROXY`、`AI_MODE_HL`、`AI_MODE_THREAD_STORE`、`AI_MODE_DATA_DIR`（默认 `<cwd>/data`）、`AI_MODE_CHROME`（可见模式下的浏览器可执行文件路径）、`AI_MODE_SILENT`（macOS 默认 `1` 静默；`0/false/no/off` 关闭）、`AI_MODE_SILENT_CHROME`（覆盖静默模式使用的 Chrome for Testing 路径）、`AI_MODE_COOKIE_FILE`、`AI_MODE_VERBOSE`、`HOST`（绑定地址）、`PORT`。

运行时文件（均已 `.gitignore`，**不要提交**）：

- `data/api_keys.json` —— 管理台维护的 API Keys 与用量（明文）
- `data/settings.json` —— 管理台设置（限速、冷却、管理员用户名/密码、Worker 数）
- `data/requests.jsonl` —— 最近 2000 条请求日志（滚动）
- `data/threads-{i}.json` —— 各 Worker 的线程状态（含上游 token）
- `ai-mode.config.json`、`.ai_mode_threads.json`、`cookies*.json`、Chrome profile

## 🖥️ 管理台（工作台）

打开 `http://127.0.0.1:18080/admin`，使用管理员账号登录（默认 `admin / admin`，Cookie 会话名 `gaim_admin`，12 小时有效；登录状态保存在进程内存中）。

- **概览**：请求总数/成功/失败、成功率、活跃 Worker、平均耗时、会话线程数、验证码冷却倒计时、状态码分布、最近 30 分钟请求柱状图
- **Worker**：每个 Worker 的忙闲、浏览器预热状态、当前任务、完成/失败数、上次耗时与错误；支持 **1–10 热扩缩容**（可勾选扩容后自动预热）、**单 Worker 重启**（关闭 Chrome 并清空其复用线程，不删 profile）、**预热未就绪 Worker**。缩容只移除空闲的高编号 Worker，忙碌时返回 409
- **请求日志**：时间、方法、路径、状态码、耗时、Key 标签、来源 IP；来自 `data/requests.jsonl`
- **API Keys**：查看/复制明文 Key、添加（留空自动生成 `sk-aimode-<32位hex>` 或手填）、启停、重命名、删除；显示每 Key 请求数/失败数/最近使用时间
- **会话**：各 Worker 线程汇总（按更新时间倒序 Top 12）+ 一键清空
- **设置**：全局最小间隔 `global_gap`（秒）、随机抖动 `global_jitter`（秒）、验证码冷却 `cooldown_seconds`（默认 45s，最小 1s）、管理员用户名/密码；修改后立即生效并持久化
- **测试**：在页面内直接调用 `/v1/chat/completions`（可选流式），使用列表中第一个启用的 Key

管理 API（需要登录 Cookie，或携带有效的 Bearer API Key）：

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/admin/api/login` `/admin/api/logout` | `{username,password}` 登录 / 退出 |
| GET | `/admin/api/state` | 概览、指标、Worker 池、线程、Key、日志、设置 |
| POST | `/admin/api/keys` | `{name,key}` 新增 Key（`key` 留空自动生成） |
| POST | `/admin/api/keys/update` | `{id,enabled?,name?}` 启停/重命名 |
| POST | `/admin/api/keys/remove` | `{id}` 删除 |
| POST | `/admin/api/settings` | 更新限速、冷却、管理员账号密码 |
| POST | `/admin/api/workers/scale` | `{size,prewarm?}` 调整并发数 |
| POST | `/admin/api/workers/restart` | `{index,prewarm?}` 重启单个 Worker |
| POST | `/admin/api/workers/prewarm` | `{index?}` 预热指定或全部未预热 Worker |
| POST | `/admin/api/threads/clear` | 清空所有 Worker 的线程 |

行为说明：

- 只要存在任何 Key（配置、环境变量或 `data/api_keys.json` 中任意条目，即使全部处于禁用状态），`/v1/*`、`/search`、`/rotate` 就需要有效的 Bearer Key；未启用任何 Key 时返回 401，不会退化为开放访问。只有从未配置过任何 Key 时接口才开放。
- 上游返回验证码（`blocked`）后进入全局冷却（默认 45 秒），冷却期间请求直接返回 `429 rate_limit`。
- 命中 `BlockedError` 的请求与后续被冷却拒绝的请求都会计入指标与请求日志；`/admin` 页面轮询不进入 API 指标。

## API

启动后如果从未配置任何 API Key（配置、环境变量、管理台都没有），所有接口可直接访问；配置了 Key 则需要请求头 `Authorization: Bearer <key>`。管理台默认账号 `admin / admin`，对外提供服务前请务必修改管理员密码，并保持默认的 `127.0.0.1` 监听或自行加反向代理鉴权。

```sh
curl -s -X POST "http://127.0.0.1:18080/v1/chat/completions" \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer sk-aimode-xxxxxxxx" \
  -d '{"model":"google-search-api","stream":false,"messages":[{"role":"user","content":"今天适合做什么？"}]}'
```

```python
from openai import OpenAI

client = OpenAI(base_url="http://127.0.0.1:18080/v1", api_key="sk-aimode-xxxxxxxx")
resp = client.chat.completions.create(
    model="google-search-api",
    messages=[{"role": "user", "content": "2026 年有哪些值得关注的 AI 开源项目？"}],
)
print(resp.choices[0].message.content)
```

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/v1/models` | 模型列表（`google-search-api`） |
| POST | `/v1/chat/completions` | OpenAI Chat Completions；`stream=true` 时返回 SSE `chat.completion.chunk`，以 `data: [DONE]` 结束 |
| POST | `/v1/chat` | 请求 `{"message","thread_id"?,"mstk"?}`，返回 `content/citations/images/follow_up_questions/thread_id/mstk` |
| GET | `/search?q=` | 直接搜索，返回结构同上 |
| POST | `/rotate` | 兼容接口，浏览器优先模式下为空操作，返回 `{"status":"ok"}` |
| GET | `/health` `/healthz` `/readyz` | 健康检查（无需鉴权） |

说明：

- `messages` 中所有 `system` 消息会并入最后一条 `user` 消息前一起发送；`model` 字段仅回显。
- 多轮请求：把完整 `messages` 发来即可，服务端会按最后一条 assistant 正文（或更早的 user 问题）匹配已有 thread 并续聊；未匹配到时自动开启新对话。
- 错误响应为 OpenAI 风格：`{"error":{"message","type","code"}}`。常见 `code`：`invalid_messages`(400)、`cookie_expired`(401)、`blocked`(403)、`rate_limit`(429)、`incomplete_answer` / `bootstrap_tokens` / `upstream_error`(502)、`soft_block` / `browser_unavailable` / `engine_unavailable`(503)。

## 命令行

```sh
ai-mode-cli "今天北京天气怎么样？"            # 输出 Markdown 与引用
ai-mode-cli --json "解释一下 SQLite WAL"       # 输出完整 JSON（含 citations/images/thread_id）
ai-mode-cli --help
```

CLI 使用当前目录的 `ai-mode.config.json`；可在命令行覆盖 `--proxy`、`--host`、`--hl`、`--thread-store`、`-v`。

## 项目结构

```
google-search-api/
├─ pyproject.toml             # 包定义与入口点
├─ config.example.json        # 配置示例
├─ cookies.example.json       # Cookie 格式示例（占位值）
├─ LICENSE / NOTICE           # MIT 许可与来源声明
├─ DESIGN.md                  # 架构与数据流
├─ docs/PROTOCOL.md           # 上游请求协议与解析约定
├─ scripts/build_cookies.py   # Cookie-Editor JSON / name=value → cookies.json
├─ src/ai_mode_mcp/
│   ├─ models.py              # 数据模型与异常
│   ├─ config.py              # 配置加载
│   ├─ cookie_manager.py      # Cookie 读写/合并/RotateCookies（curl_cffi）
│   ├─ browser.py             # ChromeSession：启动真实 Chrome + CDP + 页内 fetch；macOS 默认静默
│   ├─ silent_chrome.m        # macOS 静默 helper 源码（运行时编译并注入 Chrome for Testing）
│   ├─ parser.py              # HTML 片段 → Markdown / 引用 / 图片 / 追问
│   ├─ engine.py              # 新对话、续聊、线程持久化、浏览器生命周期
│   ├─ storage.py             # JSON 持久化：API Keys / 请求日志 / 设置
│   ├─ auth.py                # 管理台会话（Cookie，12h，进程内存）
│   ├─ metrics.py             # 进程内请求指标
│   ├─ worker_pool.py         # 线程绑定 Worker 池：LIFO、热扩缩容、单 Worker 重置
│   ├─ workbench.py           # 管理台运行时与管理 API（概览/Worker/Keys/日志/设置）
│   ├─ handlers/dashboard.html# /admin 管理台单页
│   ├─ server.py              # FastAPI 网关与入口
│   └─ cli.py                 # 命令行
└─ tests/                     # 108 个离线测试
```

## 测试

```sh
. .venv/bin/activate
python -m pip install -e ".[dev]"
python -m pytest -q
```

全部测试均为离线测试：配置/模型、Cookie 管理、Chrome 启动参数与 CDP 生命周期（mock）、HTML→Markdown 解析、引擎请求构造与线程状态（fake session）、FastAPI 路由与 SSE（TestClient + fake engine）、Worker 池扩缩容、管理台静态控件、管理台登录/Key 生命周期/设置/预热/重启/忙碌 409/线程清空/指标记录/验证码冷却。

## 已知限制

- 当前版本为 **浏览器优先** 的实现：不含 MCP 服务、Docker 镜像与 curl_cffi 上游快速路径；这些可作为后续扩展。
- 每个 Worker 在首次请求或预热时启动一个真实 Chrome 进程；Worker 越多占用内存越高。缩容时忙碌的 Worker 会返回 409，不会强行中断请求。
- 每次查询依赖真实浏览器进程；速度受页面加载影响。SSE 流式输出是在拿到完整答案后按文本分片发送。
- macOS 静默模式需要 `clang` 与 Playwright Chrome for Testing；缺少时会报 `browser_unavailable` 并提示安装/设置 `AI_MODE_SILENT=0`。
- 某些 IP / 网络环境会被 Google 直接返回验证码或 `/sorry/` 页面；此时会得到 `403 blocked`，需更换出口网络或稍后重试。
- 本项目不绕过验证码，也不保证上游协议长期稳定。

## 许可

MIT License，允许商用、修改、再分发与私有使用；再分发时请保留 [LICENSE](LICENSE) 与 [NOTICE](NOTICE)。详见 [LICENSE](LICENSE)。
