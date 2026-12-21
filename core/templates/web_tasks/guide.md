# web_task 脚本编写约定

脚本是独立运行的 Playwright 程序，由 `web_task(action="run")` 以
`python script.py --参数... --run-dir <dir>` 启动。它自己启动浏览器，不依赖 cili 进程。

## 运行约定

- **浏览器**：用系统已装的 Edge/Chrome：`p.chromium.launch(channel="msedge", headless=True)`，
  失败再试 `channel="chrome"`。不要用 Playwright 自带的 Chromium（cili 从未安装它）。
  调试时可临时 `headless=False` 看页面。
- **不连 cili 的浏览器**：不要连 `BrowserService` 的 CDP 端口；脚本的浏览器/context 完全独立。
- **参数**：每个 `meta.params` 参数一个 `--flag`（下划线转短横线）；`bool` 用
  `argparse.BooleanOptionalAction`（接受 `--flag` / `--no-flag`）；`required` 标 `required=True`。
  必须另有可选的 `--run-dir`。
- **运行目录**：`--run-dir` 给了就用它（父进程已建好）；缺省时自己在
  `runtime/web-tasks/<slug>/runs/` 下取下一个 `run_N`。
- **日志**：运行目录里的 `log.txt`。首行 `step 0 params: {...}`；每个约束动作写
  `step N action: ...`（例如 `step 1 action: 价格区间 2000-3000，按销量排序`）。
- **截图**：每个关键点一张到 `run_dir/screenshots/NN_<action>.png`（视口 1280×1800，
  不要 `full_page=True`）。
- **结果**：结尾写 `run_dir/result.json`，必须包含 `meta.outputs` 声明的顶层键和
  `generated_at`。脚本退出码 0 表示成功，非 0 表示失败。
- **自检**：若写了 `<slug>/plan.md`（关键点清单），回报前按关键点逐条列出对应证据
  （截图路径或 `log.txt` 的行），不要只说“完成了”。
- **登录态**：`runtime/web-tasks/<slug>/storage.json` 存在就作为 `storage_state` 加载，不存在
  则用全新 context。导出方式：
  `browser_debug(action="context", sub_action="export", path="{workspace}/.cili/runtime/web-tasks/<slug>/storage.json")`。
  注意导出只包含 cookies 和**当前已打开页面**的 localStorage——导出前先用 `browser_*` 导航到目标站点页。
- **编码**：Windows 下所有文件统一 UTF-8；路径用 `pathlib`。
- **安全**：只访问 `meta.site` 对应站点和工作区/runtime 目录；不打印、不写日志、不把
  `storage.json` 发出去。

## 选择器

优先级从高到低：

1. `page.get_by_role(role, name=...)`（无障碍角色 + 名称，最稳定）
2. `get_by_label` / `get_by_placeholder` / `get_by_test_id`
3. CSS 选择器（放最后；避免哈希类名、位置索引、动态 id）

先用 `browser_snapshot`（ARIA 快照）或 `browser_find` 看页面的真实 role 与名称，再写进脚本。
中文页面的名称常带空格/全角符号，以快照里的实际值为准。

## 等待

- `await page.wait_for_load_state("domcontentloaded")`；跳转用 `page.wait_for_url(...)`。
- 元素出现/可见：`await expect(locator).to_be_visible()` 或 `await locator.wait_for(...)`。
- 避免裸 `time.sleep` / `wait_for_timeout`；只有轮询类接口必须间隔时再用短超时。
- 分页/“加载更多”：循环直到没有新内容或达到 `top_n`，结果按稳定键去重。

## 常见坑

- **抽屉/弹窗/下拉**：点开后再取选项，选中态被收起就重新打开或截取可见摘要标签作为证据。
- **懒加载/虚拟滚动**：先滚到容器里的元素再取；一次只取可视区会漏。
- **iframe**：`page.frame_locator("iframe >> nth=0")` 或 `page.frame(url=...)`。
- **新标签页**：`async with context.expect_page() as info: await page.get_by_role(...).click()`
  然后 `new_page = await info.value`。
- **登录页/验证码**：不绕过。登录态用 `storage.json` 复用；需要人工处理时停止并在结果/日志里如实说明。
- **反爬/风控**：本地裸启动可能被拦截（如 `ERR_HTTP2_PROTOCOL_ERROR`、HTTP 412）。先把
  浏览器配置调到正常用户环境——这些属合理本机浏览器配置，不算绕过：
  - 启动加 `--disable-blink-features=AutomationControlled`（去掉 Playwright 默认自动化特征）；
  - 用 `channel="msedge"`（回退 `chrome`），`user_agent` 用与所装浏览器一致的桌面 UA，
    `viewport`、`locale="zh-CN"` 设合理值；
  - 复用 `storage.json` 登录态；
  - 被拒前要有不止一次来自真实页面的证据（如先打开正常列表页确认不是风控页）。
  - 仍被拒（验证码/滑块/412 等）时停止并如实报告；不做验证码识别/破解、不伪造 referer
    链或轮换代理池。
- **数字/日期/单位**：按页面原样提取并在结果里保留，不要猜测格式化；排序/筛选必须用站点
  自己的控件（不能靠脚本再过滤冒充“站点排序”）。
