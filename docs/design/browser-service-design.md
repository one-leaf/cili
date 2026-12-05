# 浏览器服务设计

> 按当前实现重写（2026-11-25）。代码：`core/browser_service.py`、`core/browser_chrome.py`、
> `core/browser_worker.py`、`core/browser_tabs.py`、`core/browser_snapshot.py`、
> `core/browser_url_policy.py`、`core/tools/browser/`、`core/tools/browser_actions.py`、
> `core/process_utils.py`。

## 一、组成

| 模块 | 职责 |
|---|---|
| `browser_service.BrowserService` | 全局单例门面：Chrome 生命周期/会话路由/动作分发 |
| `browser_session.BrowserSession` | 每 cili 会话的连接、tab 池、ref 代际、采集缓冲与工作线程 |
| `browser_chrome` | Chrome/Edge 进程：端口与 PID 探测、profile 校验、锁清理、杀进程树、启动命令与 CDP 探测 |
| `browser_worker.WorkerExecutor` | Playwright 同步 API 的专用工作线程：懒启动、任务槽位、超时回调、换代重建 |
| `browser_tabs.TabPool` | tab 页码分配/回收、活跃页、空闲过期判定 |
| `browser_snapshot` | Playwright AI 快照（`eN`/`fNeM`）+ 文档代际 |
| `browser_url_policy` | 导航 URL 安全判定（硬禁协议/本机地址；可选允许非公网） |
| `process_utils` | 监听 PID 与进程命令行（CIM/netstat/lsof，与 port_guard 共用） |
| `tools/browser/` | 工具层：23 个一动作一工具（`browser_*`），共享基类与参数 schema |
| `tools/browser_actions.py` | 内部动作分发器：参数校验、审批/路径门，委托服务单例 |

单例获取：`core.browser_service.get_service()`；应用启动时由 `core.app_context` 初始化。

## 二、连接模型

- Playwright `chromium.connect_over_cdp(http://localhost:{port})` 连接**独立 Chrome 进程**
  （用户数据目录 `data/deps/browser/`，与用户个人 Chrome 隔离）。
- 端口：默认 9222；被非本项目 Chrome/其他程序占用时切换到随机空闲端口（9300–9900，
  失败回退顺序扫描）。
- 已有本项目 Chrome：通过进程命令行校验 profile 后复用；外来进程绝不误杀。
- 关闭：`close()/stop()` 断开连接但**保留 Chrome 进程**；`reset()` 杀 Chrome 并作废连接，
  下一次动作自动重启（原生弹窗/渲染阻塞时的自愈入口）。

## 三、工作线程

- **每个 cili 会话一个 `WorkerExecutor`**：所有 Playwright 同步调用在该会话线程执行，
  跨线程通过队列 + 独立结果槽位；不同会话并发时互不串行。
- 每个会话有独立的 Playwright 实例，通过 CDP 连到**同一个共享 Chrome**；Chrome 的
  端口选择、启动与首连由进程级 `_chrome_lock` 串行化。
- 任务超时（默认 60s/按操作分级）只复位本会话：作废该会话的连接/tab/缓冲，
  换代其 worker；共享 Chrome 与其他会话的 worker、页面不受影响。
- 每次执行任务前做本会话的空闲 tab 清理（`TAB_IDLE_TIMEOUT = 600s`，保留活跃页）。

## 四、标签页

`TabPool`（每会话一份；tab_index 只在所属会话内有效，不同会话都可以有 tab 1）：

- `allocate()`：优先复用已释放页码，否则递增；
- `touch(index, page, ts)`：记录活跃时间并设为活跃页；
- `expired(now, idle)`：非活跃且超时；
- `release(index)`：移出并回收页码；
- `clear(reset_indices=)`：连接作废/重启时清空。

## 五、动作集合

`browser_*` 工具与内部动作分发器共用同一套 action 枚举
（分发器仍保留 `tab_index`/`frame` 参数）：

`navigate` `snapshot` `find` `click` `fill` `type` `press` `scroll` `hover` `drag`
`select` `upload` `get_text` `get_links` `wait_for` `execute_script` `screenshot`
`save_pdf` `extract` `extract_table` `console` `page_errors` `requests` `request_detail`
`websocket` `dialogs` `get_frames` `switch_tab` `list_tabs` `close_tab`
`get_cookies` `set_cookie` `clear_cookies` `storage_get/set/remove/clear`
`api_request` `route` `emulate` `evidence_start/stop` `verify`
`context_new/close/list/export` `reset`

测试/调试能力不单独分组：console/pageerror/network/request/websocket 并入
`browser_observe`；cookie/localStorage/sessionStorage 并入 `browser_storage`；
断言、接口重放、路由 mock、trace 证据、隔离 context、视口仿真各为一个普通
`browser_*` 工具，随浏览器组一次激活。

交互流程：`snapshot/find` 产出 ref → `click/fill/type/press/scroll/hover/drag` 使用 ref。
快照使用 Playwright 原生 `aria_snapshot(mode="ai")`，ref 形如 `e12`（iframe 内 `f1e2`），
动作通过 `aria-ref=` 选择器定位；不再自写 YAML 解析。主 frame 每次导航推进文档代际，
旧代际的 ref 会明确报错，要求重新快照。
`web_search` 工具同样委托本服务（导航到 cn.bing.com/search 并提取结果）。

对外工具拆分为 23 个 `browser_*`（一动作一工具），动作语义在此枚举基础上归并：
`browser_type` 覆盖 fill/type，`browser_tabs`/`browser_observe`/`browser_extract`/
`browser_file`/`browser_storage`/`browser_history` 用各自的 `kind` 或 `action` 子参数区分。
全部工具声明 `group="browser"`；`tool_search` 命中 `browser`/`浏览器` 时整组一次激活。

采集与证据：

- 每 tab 缓冲 console/network/dialog/页面异常；网络条目含 method/url/status/
  resource_type/请求头/请求体/响应头/响应体/timing/size/failure/redirect chain；
- `requestfailed` 单独记 `status=0` 与 failure；`pageerror` 记 message/stack；
  页面 WebSocket 记 open/close 与收发帧；
- 响应体文本内联上限 4KB，采集上限 64KB；`browser_evidence` 导出时写
  `.cili/browser/evidence/{timestamp}/` 下的 trace.zip / network.har /
  console.log / page-errors.log / snapshots / screenshots / report.md / bodies；
- `browser_verify` 失败自动留证（截图 + 快照 + 最近网络/console）。

## 六、安全

- 导航前 `check_navigate_url`：拒绝 `file:/data:/javascript:` 等危险协议与本机/内网地址
  （`hard_deny_reason` 不可绕过；`allow_non_public` 仅用于用户显式授权路径）。
- `browser_api` 使用同一 URL 门：高风险协议/元数据端点直接拒绝，私网/环回需批准，
  避免绕过 `navigate` 直接访问内网接口。
- 网络/接口输出与证据 HAR 对 `authorization`、`cookie`、`set-cookie`、
  `x-api-key` 等头脱敏；cookie/localStorage 的敏感键值同样掩码。
- `upload`：路径必须位于工作区内（介质校验）。
- 截图/PDF/快照落文件/context 导出走工作区写门；context 导入 storage state
  走读门；证据目录名只允许 `[A-Za-z0-9._-]`，禁止路径穿越。
- 浏览器上传/下载行为受青少年模式策略约束（`browser_upload: deny`）。
- 本机端点（如 `/api/open-in-explorer`）与浏览器无关，见 `web-api-design.md`。

## 七、前端/状态

- 会话状态按 `session_id` 隔离：`BrowserSession` 持有自己的 tab 池、活跃页、
  ref 代际、console/network/pageerror/WS 缓冲、隔离 context 与证据目录。
- 工具调用通过 `BrowserService.session_scope(session_id)` 标注归属；未标注的调用
  （如 `web_search`）使用默认会话。
- 会话切走不关闭浏览器；tab 按空闲时间回收，超时只影响本会话。
