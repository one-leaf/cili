---
name: Web 产品测试
description: 用浏览器工具测试其他产品的 Web 应用：走查页面、抓取网络请求与响应、定位 console/pageerror 报错、用浏览器登录态直接调后台接口、mock 错误态、断言页面状态、导出 trace/HAR/截图证据并写测试报告。Use when 用户说"测一下这个网站 / Web 应用测试 / 页面报错 / 接口返回不对 / 抓包 / 复现 bug / 前端联调 / 回归测试 / web app testing"，或需要验证某个后台管理系统、SaaS 页面、前后端联调问题。不用于纯接口压测、安全渗透或服务器日志采集。
roles: [master, worker]
---

# Web 产品测试

Base directory for this skill: `$SKILL_DIR`

目标：把“页面哪里不对”定位到“前端渲染 / 接口返回 / 资源加载 / 运行时异常”中的一层，并留下可复现证据。

## 工具边界

- 浏览器能看到：页面 DOM/快照、console、未捕获异常、网络请求与响应、WebSocket 帧、cookie/localStorage/sessionStorage。
- 浏览器**看不到**：服务器日志、数据库、容器状态。本地/可访问产品用 `bash`、`read`、`python` 读日志；远程产品需要用户提供日志访问方式。
- 先取证，再下结论。没有复现步骤和证据的“应该是后端问题”一律标为推测。

## 标准流程

1. **准备**
   - 需要干净登录态：`browser_debug(action="context", sub_action="new")`。
   - 需要保留现场：`browser_debug(action="evidence", sub_action="start", name="...")`。
2. **打开页面**
   - `browser_navigate(url)` → `browser_snapshot()` 拿 ref。
   - 页面有 iframe 时，快照里的 `fNeM` ref 直接可用。
3. **操作**
   - `browser_click` / `browser_type` / `browser_press_key` / `browser_select_option` / `browser_fill_form`。
   - 元素定位优先用 ref；需要稳定选择器时也可传 CSS selector（`target`）。
4. **收集证据**
   - `browser_console_messages(level="error")`
   - `browser_observe(kind="pageerror")`
   - `browser_observe(kind="network", status="4xx")` / `status="5xx"` / `failed_only=true`
   - `browser_observe(kind="request", index=-1)` 看单条请求的请求体/响应体/时序/重定向。
   - `browser_observe(kind="websocket")` 查实时通道断连或帧异常。
5. **定位层级**
   - 接口 4xx/5xx 或返回体错误 → 后端/接口层。
   - 接口 200 但页面不对 → 前端渲染/状态层（看 console/pageerror、hydration、资源 404）。
   - `requestfailed` → DNS、超时、CORS、证书、断网（必要时 `browser_debug(action="network_state", state="offline")` 复现）。
6. **接口重放**
   - 从 network 列表找到实际接口后，用 `browser_debug(action="api", url=...)` 带同一登录态重放，改参数验证边界。
   - 该动作不受页面 CORS 限制；它共享浏览器 cookie。
7. **错误态与边界**
   - `browser_debug(action="route", sub_action="mock", pattern="**/api/x", status=500, body="...")`
   - `browser_debug(action="route", sub_action="abort", pattern="**/api/x")`
   - `browser_debug(action="route", sub_action="delay", pattern="**/api/x", delay_ms=3000)`
   - `browser_debug(action="route", sub_action="offline", offline=true)`
8. **断言**
   - `browser_debug(action="verify", checks=[...])`，支持 `visible/text/value/count/url/status`。
   - 元素不存在或超时会返回 `INCONCLUSIVE`，不会误报 PASS；失败自动留证。
9. **导出**
   - `browser_debug(action="evidence", sub_action="stop")`：`trace.zip`、`network.har`、`console.log`、
     `page-errors.log`、`snapshots/`、`screenshots/`、`report.md`。
   - 证据目录：`{workspace}/.cili/browser/evidence/{时间戳}/`。

## 报告模板

```markdown
# Web 测试报告：<产品/页面>

## 环境
- URL：
- 浏览器/视口：
- 账号/数据准备：
- 证据目录：

## 结论
- 总体：通过 / 有问题 / 阻塞
- 问题分级：P0 阻断 / P1 严重 / P2 一般 / P3 建议

## 用例
| # | 步骤 | 预期 | 实际 | 结果 | 证据 |
|---|------|------|------|------|------|
| 1 | ... | ... | ... | PASS/FAIL | network.har #12 |

## 问题详情
### P1：<标题>
- 复现步骤：
- 实际请求/响应：
- console / pageerror：
- 判断层级：前端 / 接口 / 资源 / 环境
- 建议：
```

## 排错清单

- 4xx/5xx：看请求体、响应体、鉴权头、参数类型。
- 401/403：cookie 是否过期、CSRF、权限角色。
- CORS/CSP：console 报错 + 预检请求；用 `browser_debug(action="api", url=...)` 区分是浏览器策略还是接口问题。
- 资源 404：network 里 `resource_type=script/stylesheet/image`。
- hydration/白屏：pageerror + console，确认 JS 是否加载成功。
- WebSocket 断连：`browser_observe(kind="websocket")` 看 close 前后帧。
- 慢请求：`browser_observe(kind="request")` 的 timing；必要时 `browser_debug(action="route", sub_action="delay", ...)` 复现。
- 第三方脚本报错：先确认是否影响主流程，再判断归属。

## 禁止事项

- 不把“浏览器网络面板”当服务器日志。
- 不在没有证据时断言“后端 bug”。
- 不修改被测系统的数据后不记录；测试数据要可回滚或明确标注。
- 不把 trace/HAR 里的 cookie、Authorization 原样贴进报告；只引用键名或脱敏值。
