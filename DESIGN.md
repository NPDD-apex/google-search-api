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
  browser.py          # ChromeSession：查找浏览器、启动子进程、等待 CDP、连接、goto/content/evaluate/fetch_text；macOS 默认静默
  silent_chrome.m     # macOS 静默 helper（Objective-C）：注入 Chrome for Testing，隐藏 Dock 与窗口但保持 headful
  parser.py           # extract_answer_region + parse_answer：HTML 片段 → Markdown / 引用 / 图片 / 追问
  engine.py           # AIEngine：bootstrap → folif、续聊、线程状态落盘与指纹匹配、浏览器生命周期
  storage.py          # GatewayStore：data/api_keys.json、settings.json、requests.jsonl
  auth.py             # AdminAuth：管理台 Cookie 会话（gaim_admin，12h，内存）
  metrics.py          # Metrics：进程内请求指标（总数/成功/失败/状态码/路径/平均耗时）
  worker_pool.py      # WorkerPool：固定大小线程池，每线程惰性创建并独占一个引擎
  workbench.py        # WorkbenchRuntime + /admin 页面与 /admin/api/* 管理接口
  handlers/
    dashboard.html    # 管理台单页（登录、概览、Worker、日志、Keys、会话、设置、测试）
  server.py           # create_app / FastAPI 路由 / Bearer 鉴权 / 错误映射 / SSE / main
  cli.py              # 命令行单次查询（argparse）
scripts/
  build_cookies.py    # 浏览器 Cookie 导出整理为 cookies.json（当前引擎不依赖它登录）
tests/                # 108 个离线测试（含管理台集成、Worker 池、既有单测）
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

- **macOS 静默默认**：`ChromeSession(silent=None)` 在 `sys.platform == "darwin"` 且未显式传 `chrome_path`、且 `AI_MODE_SILENT` 不为 `0/false/no/off` 时启用静默。此时通过 `_find_silent_chrome()` 定位 Playwright Chrome for Testing（`~/Library/Caches/ms-playwright/chromium-*/chrome-mac*/…`，`AI_MODE_SILENT_CHROME` 可覆盖），首次使用时 `_ensure_silent_helper()` 用 `clang -dynamiclib -framework Cocoa` 将 `src/ai_mode_mcp/silent_chrome.m` 编译缓存为 `~/Library/Caches/ai-mode-mcp/libSilentChrome-<hash>-<arch>.dylib`；启动时附加 `_SILENT_CHROME_FLAGS`（mock keychain、禁用后台节流、MacWebContentsOcclusion 等）并以 `DYLD_INSERT_LIBRARIES=<dylib>` 注入。helper 把进程设为 `NSApplicationActivationPolicyAccessory`、窗口保持 ordered-out，因此 Dock 与窗口都不可见，但页面仍是正常 headful 渲染。`AI_MODE_SILENT=0` 或显式 `chrome_path`/`AI_MODE_CHROME` 时退回可见的系统 Chrome。
- `ChromeSession.start()`：定位 Chrome（可见模式：`AI_MODE_CHROME` > 平台候选路径）、创建临时或指定 profile、选空闲端口、启动子进程（`--remote-debugging-port`、`--user-data-dir`、`--no-first-run`、`--no-default-browser-check`、`--window-size`，代理参数为 `--proxy-server=…` 或 `--no-proxy-server`），轮询 `/json/version` 就绪后用 `chromium.connect_over_cdp` 连接，取第一个 context 的页面。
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

### 服务端与 Worker 池

- `create_app(engine_factory=None, settings=None, enable_workbench=None, data_dir=None, max_workers=10, worker_engine_factory=None)`：生产默认（不传 `engine_factory`）创建 `WorkbenchRuntime`：`WorkerPool(size, factory, max_size)`；初始 `size` 取 `data/settings.json` 的 `workers`，否则配置 `workers`，限制在 1–`max_workers`。每个 Worker 的引擎由 `_default_engine_factory(cfg, worker_index=i)` 建立，线程存储为 `<data_dir>/threads-{i}.json`。传入 `engine_factory` 时保持单引擎 + 锁的轻量测试模式；`enable_workbench=True` 可强制启用工作台。
- 请求执行：`runtime.execute(action)` 先检查全局冷却（激活时抛 `CooldownError→429 rate_limit`），再按 `global_gap` + 随机 `global_jitter` 等待，然后 `pool.run(action)`；`BlockedError` 会把 `cooldown_until` 设为 now+`cooldown_seconds` 再抛出。`/v1/chat/completions` 的 `thread_id` 解析与 `chat()` 在同一个 Worker 上执行，保证命中该 Worker 的线程库。
- 中间件：非 `/admin` 请求记录到 `runtime.metrics` 与 `data/requests.jsonl`（ts/method/path/status/ms/key 标签/ip），携带 Bearer 的 `/v1/*`、`/search`、`/rotate` 请求还会调用 `store.record_usage(token, ok)` 更新 Key 用量。
- 鉴权：外部 Key = `settings["api_keys"]` + 环境变量 `AI_MODE_API_KEYS`；运行中还包括 `data/api_keys.json` 中启用的 Key。只要存在任何 Key（含全部禁用的情况）就要求 `Authorization: Bearer`（`hmac.compare_digest`）；从未配置任何 Key 时开放。
- SSE：先发 role 块，再将最终答案按 ~16–32 字符（优先换行/空白边界）分片发送 `delta.content`，最后发 stop 块与 `[DONE]`；所有分片拼接严格等于原答案。
- 错误映射见 `server.py` 中的表：`BlockedError→403 blocked`、`SoftBlockedError→503 soft_block`、`BootstrapError→502 bootstrap_tokens`、`IncompleteAnswerError→502 incomplete_answer`、`RateLimitError→429 rate_limit`、`CookieExpiredError→401 cookie_expired`、`BrowserLaunchError→503 browser_unavailable`、`CooldownError→429 rate_limit`、`WorkerBusyError→503 busy`、其余 `AIError`/未知异常→502 upstream_error；引擎工厂失败→503 engine_unavailable。

### 管理台（workbench.py）

- `WorkbenchRuntime` 持有 `GatewayStore`、`AdminAuth`、`Metrics`、`WorkerPool`、预热集合与节奏/冷却状态；`snapshot_state()` 汇总 `service / metrics / pool / threads / keys / requests / settings`，字段与 `handlers/dashboard.html` 的 `render()` 对应。
- 管理 API：`/admin`、`/admin/api/login|logout|state`、`/admin/api/keys|keys/remove|keys/update`、`/admin/api/settings`、`/admin/api/workers/scale|restart|prewarm`、`/admin/api/threads/clear`。除登录/退出/页面外都要求有效 `gaim_admin` Cookie 或有效的 Bearer API Key；错误为 `{"error":{"message","code",…}}`，401 时仪表盘自动显示登录页。
- 预热：`start_prewarm(indices)` 为每个目标启动后台线程，调用 `pool.run_on(i, lambda eng: eng.warm_browser())`，期间 `pool.warming` 显示在快照中。
- 线程概览：读取 `<data_dir>/threads-*.json` 聚合，按 `updated_at` 倒序取前 12；`threads/clear` 对每个 Worker 调用 `engine.clear_threads()`。
- 设置：`global_gap/global_jitter/cooldown_seconds/admin_username/admin_password/workers` 写入 `data/settings.json`；管理员凭据由 `AdminAuth.creds()` 实时读取 store 覆盖默认 `admin/admin`。
- `WorkerPool.snapshot()` 的 `browser_ready` 通过 `_is_ready(engine)` 兼容方法/属性两种形式。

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
| `thread_store` | 单引擎/CLI 线程状态路径 | `null`（CLI 用 cwd `.ai_mode_threads.json`；服务端多 Worker 用 `data/threads-{i}.json`） |
| `workers` | Worker 池初始大小（1–10），管理台修改后写入 `data/settings.json` | `1` |
| `verbose` | 引擎日志 | `false` |

## 扩展点

- **换网络出口**：改 `proxy` 或 `AI_MODE_PROXY`。
- **换浏览器**：`AI_MODE_CHROME=/path/to/chrome` 或传入 `browser_profile_dir` 复用登录态 profile。
- **解析样式**：`parser.py` 中的区域截断常量、引用渲染与文末段落。
- **流式策略**：`server.py` 的分片函数；`engine.chat()` 目前一次返回完整结果。
- **更多上游 token / 参数**：`engine._extract_bootstrap_tokens`、`_build_folif_url`。
- **管理台扩展**：`workbench.py` 的 `WorkbenchRuntime.snapshot_state()` 与 `register_admin_routes()`；前端在 `handlers/dashboard.html`。
- **限速与调度**：`WorkbenchRuntime.execute()` 中的全局间隔、抖动与冷却；Worker 数量通过 `pool.resize()`。
