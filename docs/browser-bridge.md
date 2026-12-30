# 浏览器桥（`xiaoyu serve` 的 `/session/{id}/browser`）

让 agent 反向操作用户**正在用的那个浏览器**：读页、点击、输入、截图、开标签页。
这是 serve 的又一条通道，契约在这里定义；小羽 Chrome 扩展
是它的第一个实现，别的浏览器扩展照这份契约实现即可。

```
xiaoyu serve                                       浏览器扩展
────────────                                       ──────────
/session/{id}/browser  ◀── WebSocket（扩展主动连）──  hello: 我支持这些工具
  · 把扩展声明支持的工具注册进该会话的 Toolbox         ◀── call {id, tool, args}
  · 模型调用 = 经 socket 发 call、阻塞等 result         ──▶ result {id, ok, content|error}
  · 写类工具默认走审批回路；断线即注销
```

方向是定死的：**扩展不能监听端口**，只能扩展连 serve。桥**按会话**绑定——一台机器
可能同时开着几个侧栏 / 几个 Chrome profile，会话私有才不会串（与 agent 自带 MCP server
「会话私有、关会话即收」同一纪律）。

## 连接

- URL：`ws://127.0.0.1:8420/session/{session_id}/browser`
- 鉴权：浏览器的 WebSocket API 发不了自定义头，所以 token 放**第一帧** `hello` 里，
  不放 URL（会进日志）。`hello` 之前的任何其它帧 → 关闭码 `4401`
- 一个会话同一时刻只接一条桥连接；后来的把先来的顶掉（用户重开侧栏时旧连接可能还没死）
- 会话关闭 → 服务端发 `bye` 后关闭；扩展断线 → 该会话的浏览器工具立即注销、在途调用报错
- 心跳：服务端每 20s 发 WebSocket ping（uvicorn 默认），扩展照标准 pong 即可；20s 没 pong 视为断线
- 关闭码（应用段）：`4401` 未鉴权 / 第一帧不是 hello / 10s 内没发 hello；`4404` 未知会话；
  `4409` 被更新的连接顶掉；`4410` 会话已关闭。后两种前面都有 `bye`——扩展收到 `bye` 或
  `error` 就别再重连，其它关闭才按断线重连

## 本机免配置连接（native messaging）

本机用户不必手动起 serve、复制 token：跑一次

```bash
xiaoyu chrome install        # 默认放行 xiaoyu-chrome；别的扩展加 --extension-id <id>（chrome://extensions 卡片上）
```

它把 native messaging host `xiaoyu.chrome_host` 登记进本机已装的 Chromium 系浏览器
（Chrome / Edge / Brave / Arc 等，macOS 与 Linux），之后扩展调
`chrome.runtime.sendNativeMessage("xiaoyu.chrome_host", {type: "ensure"})`，Chrome 拉起
`xiaoyu chrome host`，它找到或拉起 serve 并回：

```json
{"ok": true, "baseUrl": "http://127.0.0.1:8420", "token": "…", "version": "0.91.0",
 "started": true, "restarted": false}
```

失败回 `{"ok": false, "code": "…", "message": "…"}`，`code` 取 `not_installed`（没跑 install）、
`serve_unavailable`（缺 `[serve]` 依赖）、`start_failed` / `start_timeout`（附 `log` 路径与 `detail`
日志尾）、`no_port`、`unknown_type`。另有 `{type: "status"}` 只报状态、不拉起；
`{type: "restart"}` 与 `ensure` 回同样的内容，但在跑的那个 serve 即使版本和配置都没变也会被换掉
（扩展设置里的「重启本机 serve」；正在跑的那一轮会断）。扩展拿到
`baseUrl` 与 `token` 之后照常走 REST / SSE / 本页的 WebSocket——host 只是启动器。

- 起出来的 serve 绑 `127.0.0.1`，端口从 8420 往上找空闲的（你手动起的 serve 占着也不冲突），
  token 每次拉起新生成，只在 0600 的状态文件和 serve 的环境变量里。之后常驻；小羽升级或
  重跑 install 改了选项，下次连接时**直接重启**（正在跑的那一轮会断，会话清单落盘可恢复）
- root 默认 `~`，审批默认 `ask`，都只能由 `install` 的命令行定（`--workspace` / `--approval`），
  扩展发来的消息改不了
- 扩展没给 workspace 的会话落在空目录 `<用户配置目录>/chrome/scratch`（serve 的
  `--default-workspace`）：能操作浏览器、写临时文件，碰不到代码；要处理某个仓库就显式给 workspace
- 浏览器拉起的进程读不到 `~/.zshrc` 里 export 的变量：API key 放进 `xiaoyu config` 写的用户级
  `.env`。PATH 取 install 那一刻 shell 里的值
- `xiaoyu chrome status` 看清单与 serve 状态，`stop` 停掉由扩展拉起的 serve，`uninstall` 全部撤掉

## 报文（JSON 文本帧）

扩展 → 服务端：

```jsonc
{"type": "hello", "token": "…", "client": "xiaoyu-chrome/0.1.0",
 "supports": ["browser_tabs", "browser_read_page", "browser_click", …]}   // 支持的工具名子集
{"type": "result", "id": "c1", "ok": true,  "content": "…文本…"}
{"type": "result", "id": "c1", "ok": true,  "content": "…", "image": {"media_type": "image/png", "data": "<base64>"}}
{"type": "result", "id": "c1", "ok": false, "error": "没有该站点的权限"}
```

服务端 → 扩展：

```jsonc
{"type": "hello.ok", "session_id": "…", "registered": ["browser_tabs", …],   // 实际注册上的，顺序按服务端清单
 "ignored": ["…"], "timeout": 60}                                             // 未知名字；服务端等 result 的秒数
{"type": "error", "message": "token 不对"}                                   // 随后关闭
{"type": "call", "id": "c1", "tool": "browser_click", "args": {"ref": "e12"}, "timeout": 60}
{"type": "bye", "reason": "session closed"}                                   // 或 "replaced by a newer connection"
```

- `id` 由服务端生成，`result` 原样带回；一个 `call` 恰好对应一个 `result`
- `timeout`（秒）是服务端等 `result` 的上限（`--browser-timeout`，默认 60），超时按工具错误
  回给模型；扩展应尽量在此之前回 `ok:false`，而不是让它超时。别把它调到 30 以下：
  `browser_navigate` / `browser_open` 要等页面 load，扩展侧的等待上限就有 20s
- `content` 是给模型看的文本；`image` 可选，仅 `browser_screenshot` 用

## 工具清单（名字与 schema 由服务端定义）

v1：

| 工具 | 参数 | 返回 | 审批 |
|---|---|---|---|
| `browser_tabs` | — | 每行 `tab_id · 标题 · URL`，当前标签页标 `*` | 否 |
| `browser_open` | `url`（必填），`active`=true | `tab_id` | **是** |
| `browser_navigate` | `url`（必填），`tab_id` | 加载完成后的标题 | **是** |
| `browser_read_page` | `tab_id`，`mode`=`text`\|`interactive`，`max_chars`=12000 | 见下 | 否 |
| `browser_click` | `ref`（必填），`tab_id` | 点击后页面标题 / URL 是否变化 | **是** |
| `browser_type` | `ref`、`text`（必填），`submit`=false，`tab_id` | 同上 | **是** |
| `browser_screenshot` | `tab_id` | `image` + 一行说明 | 否 |

v2（追加在 v1 之后，顺序即注册顺序；旧扩展不声明就不注册，新扩展连旧 serve 则落进 `ignored`）：

| 工具 | 参数 | 返回 | 审批 |
|---|---|---|---|
| `browser_scroll` | `direction`=`up`\|`down`\|`top`\|`bottom`，`amount`=1（屏），`ref`，`tab_id` | 滚动位置、是否到顶 / 到底、滚的是哪个容器 | 否 |
| `browser_hover` | `ref`（必填），`tab_id` | 悬停了谁 | 否 |
| `browser_key` | `key`（必填，如 `Enter` / `Escape` / `Control+a`），`ref`，`tab_id` | 页面是否接管、标题 / URL 是否变化 | **是** |
| `browser_find` | `query`（必填），`tab_id` | 命中的元素，每个带 ref | 否 |
| `browser_back` | `direction`=`back`\|`forward`，`tab_id` | 加载完成后的标题与 URL | **是** |
| `browser_close` | `tab_id`（**必填**） | 关了哪个 | **是** |
| `browser_wait` | `text`，`gone`=false，`seconds`=5（≤30），`tab_id` | 等到了 / 超时（超时 `ok:false`） | 否 |

- `browser_scroll`：文档本身不能滚时，扩展应挑可见面积最大的可滚容器（SPA 常见）；`ref` + `direction` =
  滚该元素所在的容器，只给 `ref` = 滚到视口中间
- `browser_close` 不吃「缺省 = 当前标签页」：不可撤销的动作要点名
- `browser_wait` 的上限 30s 是为了留在服务端 `timeout`（默认 60）之内
- **iframe 的 ref 带框架前缀**：`[f37.e4]` = frameId 37 里的 e4。前缀由扩展加、由扩展解，服务端与模型都只
  原样传递；`read_page` / `find` 的输出里子框架内容列在 `[iframe f37 · <url>]` 小节下
- `tab_id` 缺省 = 扩展侧栏当前所在的标签页（扩展决定，不由模型猜）
- `browser_read_page`：`text` 模式返回标题、URL、正文（`main/article` 优先，超长截断并注明）；
  `interactive` 模式在正文之外列出可交互元素，每个带 **ref**：`[e12] button "提交"`、
  `[e13] input[type=email] placeholder="邮箱"`。ref 由扩展在页面里编号并记住（同一 tab 内
  导航前稳定），`click` / `type` 只认 ref，不认选择器——选择器让模型猜，猜错就点错地方
- 只读 / 不改变页面状态的（tabs / read_page / screenshot / scroll / hover / find / wait）默认免审批；
  七件写类（open / navigate / click / type / key / back / close）默认 `requires_approval`，
  走既有 `/permissions` 回路。一轮里反复填字、点按钮不想每次都点放行：审批卡片上答
  `allow_session`（挂起项带 `session_scope`，如 `browser_type`），本会话内这个工具不再问，
  会话结束即失效，`GET /permissions` 的 `granted` 能看、`DELETE …/granted/{name}` 能收回。
  七件写类不想逐个点七次：挂起项的 `session_scopes` 还列了粗档 `browser:*`，`allow_session`
  带 `scope: "browser:*"` 一次放开本会话全部浏览器写操作（读类本来免审），同样能看、能收回。
  站点维度不在这里收：扩展侧按站点授权（逐站点 origin）已经是一道闸，有效范围 = 本会话 ×
  该工具 × 已授权站点。想跨会话长期免确认，才用 `--mode auto` 配 `/allow browser_click` 之类规则
- 扩展对 `chrome://` / 扩展页 / 无权限站点一律回 `ok:false`，说明原因；不要静默做半截
- 站点权限要提前拿：`permissions.request` 需要用户手势，agent 调用时没有手势可用。
  扩展要么在用户打开「浏览器桥」开关那一下把 `<all_urls>` 申请下来，要么让用户逐个站点点授权
  （xiaoyu-chrome 0.2 起默认后者）；没授权的站点上工具回 `ok:false` 并说明"请用户点授权"，模型据此转告用户

## 服务端行为

- `GET /session/{id}/status` 的 `browser` 字段：`null` = 没连桥；否则
  `{"connected": true, "client": "xiaoyu-chrome/0.1.0", "tools": [...], "in_flight": 0}`
- 事件流多两种：`browser.connected`（带 `client` / `tools`）与 `browser.disconnected`

- 扩展 `hello` 后，`supports` ∩ 清单 才注册进**该会话**的 Toolbox；模型看到的工具描述、
  schema 全部来自服务端，扩展只声明"我做得了哪些"
- 调用 = 经 socket 发 `call` → 工作线程阻塞等 `result`（与审批同一等法）→ 文本（及图片）
  作为工具输出回模型；`image` 走多模态工具结果（同 TUI 贴图）
- 断线：在途调用立即以错误收场；之后模型再调 → 工具错误「浏览器未连接」（工具已注销，
  正常情况下模型看不到它们）
- 事件流照旧：`tool.pending / permission.requested / tool.running / tool.completed`，
  侧栏不需要为浏览器工具另画一套

## 刻意不做

- **本桥不做 CDP 直连**：此通道由用户浏览器扩展接入当前标签页。
  [Chrome DevTools MCP](plugins/chrome-devtools.md) 是另一种接入方式，可以通过
  `--autoConnect` 连接已有 Chrome 并复用登录态；具体条件和实测范围见指南。
- **不做「录制回放」/ 宏**：那是另一类产品
- **不做跨会话共享的浏览器**：会话私有是纪律
- **不做按工具分别的超时**：一个 `timeout` 覆盖全部；扩展知道每个工具自己要等多久，
  在上限之前自己回 `ok:false` 即可
