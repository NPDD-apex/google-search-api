# Google Search API

> 一个独立实现的、以真实 Chrome 为传输层的 Google 搜索「AI 模式」（`udm=50`）网关：  
> 对外提供 **OpenAI 兼容 API** 与 **命令行工具**，返回带引用的 Markdown 答案。

本项目采用 **MIT License**，允许商用、修改、再分发与私有使用。代码为 clean-room 独立实现：由行为规格从零编写，不包含其他项目的源码。

> 非官方项目，与 Google 无任何关联。它依赖 Google 搜索网页端 AI 模式的内部请求协议，上游随时可能调整页面结构、触发验证码或限流，导致部分或全部功能不可用。

---

## 特性

- **真实浏览器传输**：通过 `subprocess` 启动本机已安装的 Chrome/Chromium，用 Playwright 以 CDP 连接；不注入自动化启动标志、不使用 `--headless`（Google 会拦截纯 HTTP 指纹与自动化 headless）。
- **OpenAI 兼容接口**：`POST /v1/chat/completions`（非流式 + SSE 流式）、`GET /v1/models`。
- **简化接口**：`POST /v1/chat`、`GET /search?q=` 直接返回 Markdown、引用、图片与追问建议。
- **结构化解析**：HTML 片段 → GFM Markdown；行内命名引用 `[[标题](url)]`、文末 `## Images` 与 `## Follow-ups`、表格/列表/粗体等。
- **多轮续聊**：自动从历史消息指纹恢复 thread，也可显式传 `thread_id` / `mstk`；线程状态持久化（最多 24 条、TTL 7 天、每线程保留最近 4 条消息）。
- **可选 API Key 鉴权**：`Bearer` 令牌，Key 来自配置或环境变量；未配置 Key 时为开放访问（仅适合本机）。
- **错误语义清晰**：验证码/风控、自动化软拦截、缺少 token、空答案、浏览器启动失败分别映射为不同 HTTP 状态码与错误码。
- **命令行**：`ai-mode-cli "你的问题"`，支持 `--json`。

## 工作方式

```
客户端 / curl / OpenAI SDK / ai-mode-cli
        │
        ▼
FastAPI 网关 (server.py，默认 127.0.0.1:18080)
        │  AIEngine.chat() / search()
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
- 本机安装 **Google Chrome / Chromium / Edge** 之一；除非在标准位置，否则设置 `AI_MODE_CHROME=/path/to/chrome`
- 可访问 `www.google.com` 的网络出口；需要代理时设置 `proxy` 或 `AI_MODE_PROXY`
- 需要图形显示环境（浏览器以 headed 模式运行）。无桌面的 Linux 可在 `xvfb-run -a` 下启动
- 不需要 `playwright install chromium`（我们启动的是系统浏览器）

## 安装与启动

macOS / Linux：

```sh
git clone <REPO_URL> google-search-api
cd google-search-api
python3.12 -m venv .venv
. .venv/bin/activate
python -m pip install -U pip
python -m pip install -e ".[dev]"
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
- 健康检查：`curl -fsS http://127.0.0.1:18080/health`
- 停止：`./stop-api.sh`（macOS / Linux，按配置端口查找监听进程）

首次请求会启动一个 Chrome 窗口并短暂访问 Google 首页完成预热，然后执行搜索。请保持该窗口存活（可在后台或虚拟显示器中运行）。

## 配置

复制 `config.example.json` 为 `ai-mode.config.json`（也识别 `config.json`、`.ai-mode.json`）。优先级：**环境变量 > 配置文件 > 内置默认值**。

| 字段 | 说明 | 内置默认 |
|---|---|---|
| `bind_host` / `port` | API 监听地址 / 端口（示例配置为 `127.0.0.1` / `18080`） | `127.0.0.1` / `8080` |
| `host` | 上游 Google 域名 | `www.google.com` |
| `proxy` | 上游代理（同时传给 curl 与 Chrome 启动参数）；`null` 表示直连，Chrome 会加 `--no-proxy-server`，不继承系统代理 | `null` |
| `hl` | 传给上游的语言代码；`null` 表示不指定 | `null` |
| `api_keys` | 允许访问 API 的 Key 列表；为空时不鉴权 | `[]` |
| `thread_store` | 线程状态 JSON 路径；服务端默认使用 `data/threads.json` | `null` |
| `verbose` | 引擎日志 | `false` |
| `cookie_file` | 保留的兼容字段；浏览器优先引擎不读取 cookie 进行登录 | `cookies.json` |

环境变量：`AI_MODE_CONFIG`（配置路径）、`AI_MODE_API_KEYS`（逗号分隔，追加到 `api_keys`）、`AI_MODE_HOST`、`AI_MODE_PROXY`、`AI_MODE_HL`、`AI_MODE_THREAD_STORE`、`AI_MODE_DATA_DIR`（默认 `<cwd>/data`）、`AI_MODE_CHROME`（浏览器可执行文件路径）、`AI_MODE_COOKIE_FILE`、`AI_MODE_VERBOSE`、`HOST`（绑定地址）、`PORT`。

运行时文件（均已 `.gitignore`，**不要提交**）：`data/threads.json`、`.ai_mode_threads.json`、`ai-mode.config.json`、`cookies*.json`、`.chrome-*` profile。

## API

启动后如果 `api_keys` 为空，所有接口可直接访问；配置了 Key 则需要请求头 `Authorization: Bearer <key>`。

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
│   ├─ browser.py             # ChromeSession：启动真实 Chrome + CDP + 页内 fetch
│   ├─ parser.py              # HTML 片段 → Markdown / 引用 / 图片 / 追问
│   ├─ engine.py              # 新对话、续聊、线程持久化、浏览器生命周期
│   ├─ server.py              # FastAPI 网关与入口
│   └─ cli.py                 # 命令行
└─ tests/                     # 90 个离线单元测试
```

## 测试

```sh
. .venv/bin/activate
python -m pip install -e ".[dev]"
python -m pytest -q
```

全部测试均为离线测试：配置/模型、Cookie 管理、Chrome 启动参数与 CDP 生命周期（mock）、HTML→Markdown 解析、引擎请求构造与线程状态（fake session）、FastAPI 路由与 SSE（TestClient + fake engine）。

## 已知限制

- 当前版本为 **浏览器优先** 的精简实现：不含原型的 Web 管理台、API Key 管理页面、MCP 服务、多 Worker 池、Docker 镜像与 curl_cffi 快速路径；这些可作为后续扩展。
- 每次查询依赖真实浏览器窗口；速度受页面加载影响。SSE 流式输出是在拿到完整答案后按文本分片发送。
- 某些 IP / 网络环境会被 Google 直接返回验证码或 `/sorry/` 页面；此时会得到 `403 blocked`，需更换出口网络或稍后重试。
- 本项目不绕过验证码，也不保证上游协议长期稳定。

## 许可

MIT License，允许商用、修改、再分发与私有使用；再分发时请保留 [LICENSE](LICENSE) 与 [NOTICE](NOTICE)。详见 [LICENSE](LICENSE)。
