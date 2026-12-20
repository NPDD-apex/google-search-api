# 上游协议笔记（行为规格）

本文记录本项目所依赖的 Google AI Mode（`udm=50`）网页请求流程与 HTML 解析约定。它是
clean-room 实现的行为依据，只描述可观察到的请求/响应事实，不包含第三方源码。上游未公开
承诺该协议，任何字段都可能变化。

## 1. 会话入口：搜索页

```
GET https://{host}/search?q={urlencoded query}&udm=50[&hl={hl}]
Referer: https://{host}/   （由页面内导航自然产生）
```

首次访问前需要先在浏览器中打开 `https://{host}/` 预热片刻；新建的浏览器档案直接跳到
搜索页更容易被重定向到验证页面。

页面中需要读取的 `data-*` 属性：

| 属性 | 用途 |
|---|---|
| `data-ei` | 请求标识 `ei` |
| `data-stkp` | 页面/会话布局 token |
| `data-elrc`（回退 `data-ce-elrc`） | 会话布局 token |
| `data-xsrf-folif-token` | `/async/folif` 的 xsrf（必需） |
| `data-ved` | 可选 |
| `data-srtst` | 可选 |

页面状态判断：

- HTML 含 `/sorry/`、`unusual traffic`、`recaptcha`、`captcha-form`、`our systems have detected`
  之一 → 视为验证码/异常流量拦截。
- HTML 含 `SG_REL` → 视为自动化软拦截。
- 没有验证码/软拦截迹象但缺少 `data-xsrf-folif-token` → 视为 bootstrap 失败。

## 2. 问答片段：`/async/folif`

新对话：

```
GET https://{host}/async/folif
  ?ei=…&yv=3&udm=50[&hl=…]&stkp=…&cs=0&csuir=0&elrc=…
  &q={urlencoded query}
  &async=_fmt:adl,_xsrf:{data-xsrf-folif-token}
  [&ved=…][&srtst=…]
```

续聊（同一端点，不重新打开搜索页）：

```
GET https://{host}/async/folif
  ?ei={state.ei}&yv=3&udm=50[&hl=…]&stkp={state.stkp}&cs=0&csuir=0&elrc={state.elrc}
  &csui=3&mstk={state.mstk}
  &q={urlencoded message}
  &async=_fmt:adl,_xsrf:{state.xsrf_folif}
```

响应是 HTML 片段。片段中可能携带更新后的：

- `data-mstk`：续聊令牌（必需项之一）
- `data-session-thread-id`：会话/线程 ID
- `data-ei`、`data-stkp`、`data-elrc` / `data-ce-elrc`、`data-xsrf-folif-token`：下一轮要用的 token

这些属性使用与搜索页相同的 `extract_attr`（首个非空属性值，HTML 实体反转义）读取；片段
缺少某个字段时沿用上一轮的值。

片段同样按第 1 节的标记判断软拦截与验证码。解析后的 Markdown 正文为空则视为不完整答案。

## 3. 片段 → Markdown

### 3.1 截取答案区域

从片段起点开始，在以下任一标记首次出现的位置截断（标记本身不包含在答案内）：

- `aria-label="<数字> sites"`（佐证站点面板）
- `data-type="hovc"`
- 元素 class 列表中出现 `N6Axvb`
- 尾部操作栏 class `vIWmYe`（Copy / 分享等 UI）

行内引用芯片的 `aria-label`（例如 `Opens in new tab`、`在新标签页中打开`）不是截断点。
没有上述标记时按原样解析整个片段。

### 3.2 元素映射

| 输入特征 | 输出 |
|---|---|
| class `otQkpb`，或 `h1`–`h6` | 标题 `## …`（普通标题标签按层级输出 `#`） |
| `p`、class `n6owBd` / `T286Pc` | 段落，块间空行 |
| `li`、class `Z1qcYe` | `- ` 列表项，支持按嵌套缩进 |
| `strong` / `b`、class `Yjhzub` | `**粗体**` |
| `em` / `i` | `*斜体*` |
| `code` / `pre` | 行内代码 / 围栏代码块 |
| `a` 且 class 含 `NMq1me` 或 `PMDqCb`，或 `aria-label` 含 `related links` | 引用芯片：`[[标题](url)]`，同时登记 `Citation` |
| 其他 `<a href>` | `[文本](url)` |
| `img` 且 `src` 含 `encrypted-tbn` | 收集到 `images`（不在正文内联），文末 `## Images` 输出 `![](url)` |
| class `zckduc` / `RkJvxe` / `YHsVn` | 追问建议：不进入正文，文末 `## Follow-ups` 输出 `- 问题` |
| `table` | GFM 表格：首行表头 + `| --- |` 分隔行 + 数据行 |
| `br` | 当前块内换行 |

需要整体忽略的内容：`script`、`style`、`noscript`、`template`、`svg`、`head`、`meta`、`link`
以及 `aria-hidden="true"` 的元素。

### 3.3 引用、图片、追问

- 引用芯片内可能嵌有 favicon `<img>` 等 void 元素，必须忽略它们且不影响后续正文。
- 芯片标题需去掉站点数量角标（如 `3 sites`）、多余括号与首尾空白；标题为空时使用 URL 主机名。
- `Citation.index` 从 1 开始递增；同一 URL 只登记一次。
- 图片按首次出现顺序去重；只收集绝对 `https://` 且包含 `encrypted-tbn` 的缩略图 URL。
- 追问文本保持原标点（含问号），去重、忽略 Copy / Share / Good response 等纯 UI 文案。
- 最终正文清理 `[Highlight start]`、`[Highlight end]` 与零宽字符，折叠连续空行（最多保留
  一个空行），去掉行尾空白；不追加 `## Sources` 列表。

## 4. 线程与续聊

本地 `ThreadState` 字段：`thread_id`、`mstk`、`ei`、`stkp`、`elrc`、`xsrf_folif`、`query`、
`messages`、`updated_at`。

- 每轮把用户消息与 assistant 结果追加到 `messages`，只保留最近 4 条。
- 线程数上限 24（LRU：最近使用的移到末尾，超限淘汰最旧）；超过 7 天未更新的线程淘汰。
- 指纹匹配：把 assistant 正文（或用户问题）转小写、折叠空白、取 120 字符前缀，分别建立到
  `thread_id` 的映射；客户端只带 `messages` 时，先按最后一条 assistant 正文匹配，再回退到
  最后一条 user 问题。
- 状态以 JSON 原子写入（同目录临时文件 + `os.replace`）。

## 5. 传输层选择

- 纯 HTTP 客户端（如 curl_cffi impersonate）会被 TLS/HTTP2 指纹检测拦截。
- Playwright 直接启动浏览器或 headless 模式会暴露自动化特征。
- 当前实现：`subprocess` 启动本机真实的 Chrome/Chromium（显式 `--remote-debugging-port` 与
  `--user-data-dir`，不加 `--headless`），再用 Playwright `connect_over_cdp()` 接入；页面内
  `fetch()` 发送 `/async/folif` 请求，天然复用浏览器指纹与 Cookie。

## 6. 错误语义

| 现象 | 异常 | HTTP | code |
|---|---|---|---|
| 验证码 / 异常流量页面 | `BlockedError` | 403 | `blocked` |
| `SG_REL` 自动化软拦截 | `SoftBlockedError` | 503 | `soft_block` |
| 搜索页缺少 xsrf token | `BootstrapError` | 502 | `bootstrap_tokens` |
| 片段正文为空 | `IncompleteAnswerError` | 502 | `incomplete_answer` |
| 上游限流 | `RateLimitError` | 429 | `rate_limit` |
| Cookie 过期 | `CookieExpiredError` | 401 | `cookie_expired` |
| Chrome 启动/CDP 失败 | `BrowserLaunchError` | 503 | `browser_unavailable` |
| 其他引擎错误 | `AIError` | 502 | `upstream_error` |

验证码需要人工更换出口网络或稍后重试；本项目不尝试自动破解验证码。
