# 工作流（Workflow）设计

> 按当前实现整理（2026-11-28）。代码：`core/workflows/`、`core/tools/workflow.py`、
> `core/tools/workflow_agent.py`、`web/routes_workflows.py`、`web/static/workflow-pane.js`、
> `core/session_registry.py`、`core/outbox.py`。

## 一、定位

一个工作流由若干**严格顺序**的步骤组成。执行时由一个业务无关的监督者会话逐步派发，
每一步由全新 worker/lite 会话执行；步骤之间不 fork、不共享会话，只通过**文件产物**传递数据。

- 监督者角色 `workflow`：只能看到步骤序号与名称，不接触业务需求；
- 执行器角色 `worker` / `lite`：由步骤定义决定，执行器内部不能再派发步骤（一层委派）；
- 产物契约：每一步必须写出 `steps/{n}/result.md`（或步骤声明的 `outputs`），缺失即判失败。

## 二、数据模型（`core/workflows/model.py`）

### Workflow

| 字段 | 约束 |
|---|---|
| `id` | 8 位小写十六进制（`secrets.token_hex(4)`，与 workspace/会话同算法） |
| `name` | 必填，≤50 字 |
| `description` | ≤2000 字 |
| `inputs` | JSON Schema 表单对象（`type=object`），properties ≤20 项、key 匹配 `[A-Za-z_][A-Za-z0-9_]{0,39}` |
| `steps` | 0–20 步（0 步是「新建工作流」的空草稿，运行前必须补齐） |
| `hidden` | 侧栏隐藏，与会话 `hidden` 同语义 |
| `owner` | 创建者归属（`owner_node_id/name` + `owner_user_id/label`），与会话 owner 同一判定；不随编辑变化 |

### WorkflowStep

| 字段 | 说明 |
|---|---|
| `id` | 8 位十六进制；缺省生成，更新时带上以保留同一步骤 |
| `name` / `requirement` | 名称 ≤60 字；要求 ≤8000 字 |
| `sources` | 上游步骤：0-based 下标或步骤 id；落盘统一存 id；必须排在当前步骤之前且不重复 |
| `executor` | `worker` 或 `lite`，缺省 `worker` |
| `reads` | 显式读取的产物路径；缺省读上游 `result.md` |
| `outputs` | 显式声明的产物路径；与默认 `steps/{n}/result.md` 一起做存在性检查 |

### inputs（JSON Schema 表单）

`inputs` 直接存 JSON Schema 对象：`{type:"object", properties:{...}, required:[...]}`。
支持字段类型（对齐 MCP elicitation 子集）：

| type | 表单控件 | 额外约束 |
|---|---|---|
| `string` | 文本框 | `format` 可为 `textarea`（多行）、`date`、`date-time`；带 `enum` 时为下拉 |
| `array` | 多选复选框 | `items` 必须是 `{type:"string", enum:[...]}` |
| `boolean` | 开关 | — |
| `integer` / `number` | 数字输入 | `default` 必须同类型 |

每项可带 `title`（显示名，缺省用 key）、`description`、`default`（类型必须匹配，
字符串下拉的默认值必须在 enum 内）；字符串/数字单值 ≤4000 字。
运行前由面板表单收集，`validate_run_inputs` 按 schema 校验并归一化
（布尔/数字保留原生类型，多选保留数组），缺失时抛 `WorkflowInputRequiredError`，
`input_fields()` 提供渲染/提示用的扁平字段列表。

### WorkflowState / StepState

- `WorkflowState.status`：`idle | running | completed | failed | stopped | interrupted`；
  记录起止时间、`current_index`、`panel_session_id`（编辑与运行共用的唯一对话）、
  `origin_session_id`、`results_dir`（工作流主目录，工作区相对路径）、
  `run_inputs`、`items`（按步骤 id）。没有 run_id / 运行历史：会话本身即记录。
- `StepState`：`status(pending|running|done|failed|stopped|interrupted)`、`session_id`、`executor`、
  `artifact`、起止/耗时、`summary/error`、`truncated`、`completion_declared/declared_status`、
  `phase/current_tool/iterations/stats`。

## 三、存储布局

运行时（工作区数据，remote-wins 共享）：

```
{workspace}/.cili/workflows/{workflow_id}/
  workflow.json            # 定义
{workspace}/.cili/runtime/workflows/{workflow_id}/
  state.json               # 当前状态
```

工作流主目录（每次运行复用；工作量数据都在这里，不藏在 .cili）：

```
{workspace}/workflows/{name}-{id}/
  summary.md               # 唯一用户可见结果（状态 + 运行参数 + 步骤产物 + 最终总结）
  steps/{n}/result.md      # 每步工作产物（供后续步骤读取）
  steps/{n}/attempts/...   # 重跑前的旧产物归档
```

- 所有写盘走 `atomic_write_json` / 原子文本；进程内锁：全局、工作流；
- 没有 run_id / runs/ / 运行历史：每次运行覆盖主目录，过程记录在对话里；
- 结果目录名只由工作流名与 id 决定。

## 四、运行模型（`core/workflows/runner.py`）

### 启动

`service.run_workflow`：

1. 读取定义与状态，`is_workflow_running` 忙检查；
2. `validate_run_inputs` 校验输入（缺参抛 `WorkflowInputRequiredError`，API 返回 `missing_inputs`，**不启动**）；
3. 写入 `origin_session_id`，启动 `WorkflowRunner` 后台线程；同一工作流同时只允许一个运行。

编辑与运行共用工作流唯一对话（`panel_session_id`）：运行开始先等对话空闲并认领执行权，
再插入一条 `▶ 运行工作流…` 的 user 消息，监督者输出与步骤卡片都写进这个会话。

### 主循环 `_loop`

```
reset_run → 确定主目录（results_dir）→ save_state
→ ensure_panel_session → 等对话空闲并认领 → 插入运行 user 消息
→ 创建监督者 SessionRunner（绑定工作流对话）
→ 对每个步骤：
    build_supervisor_prompt(i) → supervisor.run(prompt)
    → 期望监督者调用 workflow_agent(step=i) → 步骤状态离开 pending
    → pending 未执行 / failed / stopped 分别终止
→ 全部完成：state=completed → 监督者最终总结
→ 写 state、summary.md、收件箱通知
```

- 监督者提示词只含步骤序号与名称，不传业务要求；
- `WorkflowAgentTool` 只在监督者会话动态注入，`executor` 完成实际步骤，执行器内没有该工具。

### 单步执行 `_execute_step`

1. 建 `steps/{n}/`（主目录下）与步骤 `SessionStore`；
2. `SessionRunner(config, role=executor, cwd=工作区, initial_session=步骤会话,
   master_session_id=工作流对话)`，注册进 `SessionRegistry`；
3. 步骤会话输出通过 `OutputSink` 同时写自己的 sink 与父会话事件（text/thinking/tool_use/tool_result/tool_output）；
4. `STEP_TIMEOUT_SECONDS = 3600` 定时器，超时置 `_step_timed_out` 并停止 runner；
5. 提取本轮 assistant 最终文本，进入评估。

### 步骤判定 `_assess_step`

按顺序：

1. 超时 → `failed`（“步骤超时”）；
2. 用户停止 → `stopped`；
3. 有 pending 审批/提问 → **无人值守结算**：审批一律 `deny`，`ask_user` 自动回复“请基于现有信息自行决策”，
   然后判 `failed`（“步骤在等待用户输入，工作流无人值守”）；
4. 达到最大迭代次数 → `failed`；
5. 缺少 `outputs` 或默认 `result.md` → `failed`（“缺少输出产物：…”）；
6. 文本匹配 `状态: 受阻: …` → `failed`；匹配 `状态: 完成` → `done`；
7. 其余按 `done` 处理（记录 `declared_status`）。

## 五、停止与单步重跑

- **停止**：`stop_workflow` → `request_stop()` 置停止事件并停止当前步骤 runner 与监督者；
  状态落成 `stopped`，事件 `run_finished`。
- **单步重跑**：`run_step`（工作流对话）复用工作流主目录、运行参数与上游产物，
  只重跑指定步骤；**不重算下游步骤，也不重新生成总结**。要求先有一次完整运行。

## 六、触发面

| 场景 | 可用 action |
|---|---|
| 工作流对话（`metadata.workflow_panel`） | `list/get/run/run_step/stop/status/update/update_inputs/delete/fork/send_to_user`（改/删仅创建者） |
| 运行中的监督者（工作流对话） | 动态注入 `workflow_agent(step)`；运行结束后对话恢复 master 工具集 |

普通 master/worker/lite 会话不加载 `workflow` 工具（按会话 metadata 动态注入面板会话），
运行入口只有工作流面板。

`run` 的 `inputs` 必须是 `{key: value}`；缺必填项返回 `{"error":"missing_inputs","missing":[...]}`，
提示用户补充后再重试，绝不自行编造输入。`update/update_inputs/delete` 仅面板可用；面板会话始终绑定一个工作流（新建时为 0 步草稿）。

## 七、HTTP 接口（`web/routes_workflows.py`）

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/workspaces/{ws}/workflows` | 列出工作流 |
| POST | `/api/workspaces/{ws}/workflows` | 创建（导入；「新建工作流」走 panel-sessions） |
| GET/PUT | `/api/workspaces/{ws}/workflows/{id}` | 读取/更新定义 |
| POST | `.../hidden` | 侧栏隐藏 |
| DELETE | `.../{id}` | 删除（运行中拒绝） |
| POST | `.../{id}/run` | `{inputs, origin_session_id}`，缺参返回 `missing_inputs` |
| POST | `.../{id}/stop` | 停止 |
| GET | `.../{id}/state` | 当前状态 |
| POST | `.../panel-sessions` | 新建或复用面板会话；未带 `workflow_id` 时创建空草稿并绑定 |
| GET | `.../panel-sessions/by-session/{sid}` | 会话 → 工作流绑定 |
| GET | `/v/{ws}?path=…` | 独立文件查看页，Markdown 渲染工作流 summary.md |

## 八、事件与前端

- 全局事件：`workflow_changed`（action：created/updated/deleted/run_started/step_started/run_finished/…）、
  `files_changed`；
- 运行实时事件（事件总线，不落盘）：`session_start`、`text`、`thinking`、`tool_use`、
  `tool_result`、`tool_output`、`session_complete`、`workflow_run_announcement`；
- 前端侧栏「工作流」分区 + 面板视图；编辑与运行共用一套对话（无标签）：运行开始时后端插入一条 user 消息，
  监督者输出与步骤卡片都出现在同一会话里，不直接改定义；
- 面板「结果」按钮把 `summary.md` 在独立查看页 `/v/{ws}?path=…` 打开（Markdown 渲染），
  步骤产物在 summary 里是可点击的相对链接。

## 九、守卫与约束

- **创建者归属**：`workflow.json.owner` 记录 node/user（与会话 owner 同一模型）；
  `workflow` 的 update/update_inputs/delete 仅创建者可操作（非创建者 403，提示先 fork）；
  `fork` 把定义与步骤复制到当前用户名下；更新保留原 owner；无 owner 的旧数据视为可改；
- **禁止直接写定义**：`core/workflows/guards.py` 拦截对 `{cwd}/.cili/workflows/` 的 write/edit，
  要求走 `workflow` 工具，避免绕过校验与面板绑定；
- 运行中拒绝 update/run/delete；删除需用户明确确认；
- 步骤 id 与 workspace 同算法；来源只能用前面的步骤；单步重跑不改变下游与总结；
- 结果目录由代码生成，不信任模型传入的路径。

## 十、测试

`test/test_workflow_model.py`、`test_workflow_store.py`、`test_workflow_runner.py`、
`test_workflow_role.py`、`test_workflow_tool.py`、`test_workflow_panel_layer.py`、
`test_web_workflows.py`。

## 十一、已知边界

- 步骤不共享会话，跨步骤只能靠文件；模型需在产物里写清结论；
- 单步重跑不会自动重算下游产物，也不重新生成总结；
- 每次运行覆盖工作流主目录，不保留运行历史；步骤超时固定 1 小时（常量，不对外开放参数）；
- 监督者与执行器都在本进程线程内运行，无跨进程调度。
