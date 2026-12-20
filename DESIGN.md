# 架构设计

更细的上游请求与解析约定见 [docs/PROTOCOL.md](docs/PROTOCOL.md)。

## 目标

- **浏览器优先**：所有 Google 请求经由真实 Chrome 发出——由 `subprocess` 启动并开启远程调试端口，Playwright 通过 CDP 接入，避免纯 HTTP 客户端和自动化 headless 被识别。
- **OpenAI 兼容**：`POST /v1/chat/completions` 支持普通与 SSE 两种响应。
- **结构化输出**：解析 `/async/folif` 返回的 HTML 片段，输出 Markdown、行内命名引用、图片与追问。
- **多轮续聊**：服务端用消息指纹恢复 thread，也支持显式 `thread_id` / `mstk`。
- **可测试**：网络与浏览器层都可用 fake 替换，全部单测离线运行。

## 模块

```
src/ai_mode_mcp/
  models.py           # Citation / ChatMessage / SearchResult / ThreadState / 异常体系
  config.py           # 配置加载：环境变量 > 配置文件 > 默认值；项目根探测；相对路径解析
  cookie_manager.py   # Cookie 文件读写、Set-Cookie 合并、代理选择、RotateCookies（curl_cffi）
  browser.py          # ChromeSession：查找浏览器、启动子进程、等待 CDP、连接、goto/content/evaluate/fetch_text
  parser.py           # extract_answer_region + parse_answer：HTML 片段 → Markdown / 引用 / 图片 / 追问
  engine.py           # AIEngine：bootstrap → folif、续聊、线程状态落盘与指纹匹配、浏览器生命周期
  server.py           # create_app / FastAPI 路由 / Bearer 鉴权 / 错误映射 / SSE / main
  cli.py              # 命令行单次查询（argparse）
scripts/
  build_cookies.py    # 浏览器 Cookie 导出整理为 cookies.json（当前引擎不依赖它登录）
tests/                # 90 个离线测试（配置、Cookie、浏览器参数、解析、引擎、服务端）
```

## 请求数据流

```
server.py / cli.py
      │  AIEngine.chat(message, thread_id=..., mstk=..., memory_key=...)
      ▼
engine.py
  ├─ 已有线程状态 ──► 组装 /async/folif（含 mstk、csui=3、保存的 ei/stkp/elrc/xsrf）
  │                    └► session.fetch_text(url) ──► fragment
  └─ 无线程状态 ───► 首次：session.goto(https://host/) 预热
                     session.goto(https://host/search?q=…&udm=50)
                     session.content() → 提取 tokens
                     session.fetch_text(/async/folif?…) ──► fragment
      ▼
parser.parse_answer(fragment) → ParsedAnswer(content, citations, images, follow_ups)
      ▼
ThreadState 更新（LRU、TTL、消息裁剪）→ 原子写 JSON
      ▼
SearchResult → server 序列化为 OpenAI / 简化 JSON / SSE
```

### 浏览器会话

- `ChromeSession.start()`：定位 Chrome（`AI_MODE_CHROME` > 平台候选路径）、创建临时或指定 profile、选空闲端口、启动子进程（`--remote-debugging-port`、`--user-data-dir`、`--no-first-run`、`--no-default-browser-check`、`--window-size`，代理参数为 `--proxy-server=…` 或 `--no-proxy-server`），轮询 `/json/version` 就绪后用 `chromium.connect_over_cdp` 连接，取第一个 context 的页面。
- `fetch_text(url)`：在页面上下文内执行 `fetch(url, {credentials: "include"})` 并返回文本，因此请求携带真实浏览器的 TLS/HTTP2 指纹与 Cookie。
- `close()`：幂等；只结束自己启动的子进程，仅清理由自己创建的临时 profile。

### 新对话与 token

1. 首次请求先访问 `https://{host}/` 预热 1 秒，再打开 `/search?q={query}&udm=50[&hl=…]`。
2. 从页面 HTML 读取 `data-ei`、`data-stkp`、`data-elrc`（回退 `data-ce-elrc`）、`data-xsrf-folif-token`、可选 `data-ved` / `data-srtst`。
3. 页面命中验证码/异常流量标记抛 `BlockedError`；命中 `SG_REL` 抛 `SoftBlockedError`；缺少 `data-xsrf-folif-token` 抛 `BootstrapError`。
4. `/async/folif` 的公共参数：`ei`、`yv=3`、`udm=50`、可选 `hl`、`stkp`、`cs=0`、`csuir=0`、`elrc`、`q`、`async=_fmt:adl,_xsrf:{xsrf}`，可选 `ved`、`srtst`。续聊追加 `csui=3`、`mstk`，不设置 `csui` 的即为新对话。

### 解析约定

- 先截取答案区域：在首个 `aria-label="<n> sites"`、`data-type="hovc"`、class token `N6Axvb` 或尾部 UI `vIWmYe` 处截断；行内引用芯片的 `aria-label`（如“在新标签页中打开”）不截断。
- 输出 Markdown：`otQkpb`/`h1–h6` 标题、段落、列表、粗斜体、代码、GFM 表格；引用芯片输出 `[[标题](url)]` 并生成 `Citation`（按 URL 去重、1 起始编号）；`encrypted-tbn` 图片收进文末 `## Images`；`zckduc`/`RkJvxe`/`YHsVn` 追问芯片收进文末 `## Follow-ups`。
- 解析器必须对截断或畸形 HTML 容错，不抛异常。

### 线程状态

`ThreadState` 保存 `thread_id/mstk/ei/stkp/elrc/xsrf_folif/query/messages/updated_at`。每个引擎最多保留 24 条线程（LRU，最近使用移到末尾）、TTL 7 天、每线程仅最近 4 条消息。指纹索引：最近一条 assistant 正文前缀 → thread_id；用户问题前缀 → thread_id。`resolve_thread_from_messages()` 先匹配 assistant，再回退 user，使用小写/折叠空白的 120 字符前缀与包含匹配。

### 服务端

- `create_app(engine_factory=None, settings=None)`：应用创建时不启动引擎；首次需要时用锁串行创建并调用。默认线程存储为 `AI_MODE_DATA_DIR`（或 `<cwd>/data`）下的 `threads.json`。
- 鉴权：`settings["api_keys"]` + 环境变量 `AI_MODE_API_KEYS` 合并去重；为空则开放；否则对 `/v1/*`、`/search`、`/rotate` 校验 `Authorization: Bearer`（`hmac.compare_digest`）。
- SSE：先发 role 块，再将最终答案按 ~16–32 字符（优先换行/空白边界）分片发送 `delta.content`，最后发 stop 块与 `[DONE]`；所有分片拼接严格等于原答案。
- 错误映射见 `server.py` 中的表：`BlockedError→403 blocked`、`SoftBlockedError→503 soft_block`、`BootstrapError→502 bootstrap_tokens`、`IncompleteAnswerError→502 incomplete_answer`、`RateLimitError→429 rate_limit`、`CookieExpiredError→401 cookie_expired`、`BrowserLaunchError→503 browser_unavailable`、其余 `AIError`/未知异常→502 upstream_error；引擎工厂失败→503 engine_unavailable。

## 配置优先级

`环境变量` > `ai-mode.config.json`（或 `config.json` / `.ai-mode.json`）> 代码默认值。

| 键 | 含义 | 默认 |
|---|---|---|
| `cookie_file` | Cookie 文件（兼容字段） | `cookies.json` |
| `proxy` | HTTP 代理；`null` 直连且 Chrome 不继承系统代理 | `null` |
| `host` | Google 域名 | `www.google.com` |
| `bind_host` / `port` | API 监听 | `127.0.0.1` / `8080` |
| `hl` | 语言代码 | `null` |
| `api_keys` | API Key 列表 | `[]` |
| `thread_store` | 线程状态路径 | `null`（CLI 用 cwd `.ai_mode_threads.json`，服务端用 `data/threads.json`） |
| `verbose` | 引擎日志 | `false` |

## 扩展点

- **换网络出口**：改 `proxy` 或 `AI_MODE_PROXY`。
- **换浏览器**：`AI_MODE_CHROME=/path/to/chrome` 或传入 `browser_profile_dir` 复用登录态 profile。
- **解析样式**：`parser.py` 中的区域截断常量、引用渲染与文末段落。
- **流式策略**：`server.py` 的分片函数；`engine.chat()` 目前一次返回完整结果。
- **更多上游 token / 参数**：`engine._extract_bootstrap_tokens`、`_build_folif_url`。
