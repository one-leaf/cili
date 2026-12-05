# 消息压缩设计

> 按当前实现重写（2026-12-03）。代码：`core/compression.py`、
> `core/session_runner_runtime/executor.py`、`core/session_runner_runtime/conversation.py`。
> 2026-12-04 的设计变更（interactive 重建式 full compact、subagent 取消 full compact）见第十节，已实现。

## 一、三层压缩

| 层 | 触发 | 行为 | 实现 |
|---|---|---|---|
| Microcompact | 每轮执行前 | 只标记孤立工具结果失效（旧错误结果对不再例行清理） | `compression.microcompact_mark_orphans` |
| Full compact | 完整请求达到 `max_context_tokens * 0.80`（用户配置 M 的 80%） | 用户新输入前压缩；保留 20k 尾巴 + 完整交接摘要 | `TurnExecutor.maybe_full_compact_for_user_input` / `_perform_full_compact` |
| 图片降级 | 完整请求达到 `max_context_tokens * 0.80` | 按最早顺序把图片转引用，8 张一批，直到没有图片或低于软线 | `TurnExecutor._demote_oldest_images` |
| Context pressure | 回合中途 ≥100% / ≥80% | ≥80% 只记录待压缩；≥100% 立即强制 full compact | `TurnExecutor._enforce_context_pressure` |
| Emergency | 请求体仍超限/413 | 逐级降级（历史图片降级、工具结果清空） | `executor` 的图片预算与 `_apply_model_content_rules` |

`max_context_tokens` 记为 M，完全取用户配置；80% = 0.8M，100% = M。示例：M=200K → 160K/200K；M=320K → 256K/320K。

## 二、常量

```
KEEP_USER_MESSAGES = 3                 # keep_tokens=0 时的兜底切分
FULL_COMPACT_TOKEN_RATIO = 0.80        # 80% 软线：图片降级 + 用户发言压缩
IMAGE_DEMOTE_RATIO = 0.80              # 图片降级软线
CONTEXT_FORCE_COMPACT_RATIO = 1.00     # 100% 硬线：强制 full compact
COMPACT_KEEP_MIN_TOKENS = 4000
COMPACT_KEEP_MAX_TOKENS = 32000
```

`_compact_keep_tokens()` = clamp(`context.keep_tokens`, 1k, 32k)，默认 20k；小窗口模型再限制为不超过 `max_context_tokens` 的 25%，避免 20k 尾巴覆盖全部消息、切分点永远为 0。token 切分为 0 时退回按用户消息切分。

## 三、切分点

1. `find_split_by_user_messages(messages, keep_user_count)`：按用户消息数切。
2. `find_split_by_token_budget(messages, keep_tokens)`：按 token 预算切。
3. `adjust_split_for_tool_rounds`：把切分点对齐到完整工具回合（不切断 tool_use/tool_result）；
   错误提示消息（error_notice）两侧也做对齐。

## 四、摘要

- 摘要请求只 fork 旧区间 `[0, split)`（`messages_snapshot`），不发送 20k tail；
  system/tools 复用上一主请求的 `_last_request_prefix`，图片投影复用
  `(turn_id, demoted_paths, retired_ids)` 快照，尽量命中前缀缓存。
- 摘要模板包含「用户原始请求（按时间顺序，尽量保留原话）」段；旧区间整体摘要化，
  首条 user 不单独保留。
- 摘要 `stop_reason=length/max_tokens`、空文本、只返回 tool_use、或摘要不小于旧区间
  （shrink guard）时视为失败：不改动消息、不失效旧区间。
- Handoff：`summarize_for_handoff(next_steps)` 用于 fork 超限与跨会话交接。

## 五、失效与投影

- `invalidate_all_messages()`：`valid=False`（消息级），保留 jsonl。
- `_mark_old_images_invalid` / `_demote_current_turn_images`：413 时按字节把图片降级为引用。
- 80% 图片降级只改请求投影：`_demoted_image_paths` 记录 key，`project_images_for_request`
  在请求副本中替换为引用；不修改 `messages.jsonl`，不保留最近图片例外。
- 模型视图重建（`build_projected_messages`）时：已回答 tool_result 清空内联内容，
  大结果改 `output_path` 引用；图片按 `images.history_mode` 投影。

## 六、token 估算

`core/compression`：

- `approx_token_count`：中文约 2.5 字符/token，其他约 4 字符/token。
- `count_tokens_approx` / `count_messages_tokens`：按内容块累加（图片按基准 750 token +
  base64 体积折算）。
- 外置 `tool_result.content=None`：`truncated` 按 8000 token；多模态按 `image_refs`
  张数估算；纯文本按 `min(file_size, 50k 字符 × 4 字节)` 估算，不按原始 `file_size/4`。
- `count_prompt_overhead`：系统提示词 + 工具 schema 的估算 token；压缩阈值与
  `/context` 都把它计入完整请求口径。
- 展示口径：`/context` 主百分比优先用最后一次主回合请求的服务端实际值
  （`_last_server_usage`，成功响应时由 `_capture_request_prefix` 写入并随会话
  metadata 落盘），投影估算只作明细与无响应时的兜底；统一报告由
  `core/context_report.py` 生成，`runtime_status` 工具共用。累计用量按来源
  拆 `main` / `compact`（摘要与 handoff）/ `subagent`（各 exec meta 聚合）三桶。
- 工具输出截断：`truncate_middle`（token 预算）/ `truncate_result`（字符上限，
  上限集中在 `core/tool_limits`）。

## 七、配置

- 最大 token：`ResolvedModel.max_context_tokens`（用户配置，压缩分母）。
- 压缩后保留：顶层 `context.keep_tokens`（默认 20000）。
- 图片历史：`images.history_mode`（full / current_turn）与图片预算（`images.max_*`）。
- 请求体估算为 system prompt 与工具定义预留保守开销（`estimate_request_body_size`）。
- 不单独配置物理窗口；M 超过 provider 窗口时靠 `KIND_CONTEXT_LENGTH` / 413 兜底。

## 八、回合中途上下文压力

常规 full compact（80%）只在下一轮用户输入前触发（`maybe_full_compact_for_user_input`），
工具循环中途先做 L1 和 80% 图片降级，再做一次压力检查（口径：投影后消息 token +
系统提示词/工具定义 / `max_context_tokens`，与上下文胶囊一致）：

- **80%–100%**：只记录「待用户发言压缩」（每回合一次），不注入任何模型可见消息；
  下一轮用户输入前再 full compact。
- **≥100%**：立即强制 full compact，使用标准 20k 尾巴切分，允许压缩当前回合的早期消息；
  失败只记录日志，不注入收尾提示。

## 九、usage 锚定

主请求成功后记录 `prompt_tokens_total + output_tokens`、消息数、稳定前缀指纹
（system 静态段 + tools）和模型/端点；assistant 消息写入后落定锚点。下一次请求前只有
「指纹/模型/端点一致 + 历史纯追加」时才用 `锚点 + 新增消息估算`，否则退回全量估算。
压缩、图片降级、模型切换、失败重试后清空锚点；摘要/记忆/建议/权限判定等辅助调用
不更新主锚点。Anthropic 的 prompt total = input + cache_read + cache_write；
OpenAI / Responses 直接用 input（已含缓存）。

## 十、计划变更（2026-12-04 设计稿，实施中）

> 第十节条目（含 `agent_wrapup`、`turn_user_intent`、重建式 full compact、
> subagent 收尾硬停）已在 `feat/context-injection` 批次 1–6 落地。

来源：`workspaces/default/context-injection-design-2026-12-04.md` 5.9.1 / 5.10.3，
`workspaces/default/context-injection-dev-design-2026-12-04.md` 3.12.3 / 3.12.12。

### 10.1 interactive（master / workflow）：full compact 改为按新会话重建，不保留首条 user

- 摘要消息追加到 `messages.jsonl` 末尾（新 seq），在 index commits 中排到视图首位；
  记忆/接口 baseline → 项目指令/工作流面板 → 摘要（最后 block）。原首条 user 行保留在
  jsonl 但 `valid=False`，正文进入摘要；index commits 只列有效消息，作废 seq 直接省略
  （jsonl 保留原行），模型视图按 commits 重建。
- 重建后的 `messages[0]` 是合成摘要消息（消息级 `summary=True`），不参与
  `is_real_user_input` / `recent_user_texts` / `preview_from_messages`；
  会话名/预览由 `metadata["initial_preview"]` 兜底。
- 环境 baseline 重新生成，插到合法边界（回合开始：新 user 输入与附件之后；
  循环中：保留的当前工具链之前），保证不出现 `system → user`。
- 只失效 split 之前的旧消息；保留尾部（最后一条真实 user 不会被压缩），
  环境 system 插在尾部首个 user/attachment 之后、第一条 assistant 之前；
  压缩前复制 `messages.jsonl` 到 `compacted/{timestamp}.messages.jsonl`，不改写已有行。
  `dynamic_snapshot` 重置为重建后的 baseline blocks。
- `keep_user_messages=0` 或切分结果为 0（没有真实 user 可切分）时按全量摘要处理：
  摘要覆盖全部有效消息、尾部为空，不再抛 `Not enough messages`。
  全量摘要会连当前回合的 user 输入一起压掉，权限判定不能只靠 `recent_user_texts()`：
  回合开始写 `metadata["turn_user_intent"] = {turn_id, text}`，判定只在 turn_id 匹配
  当前回合时使用，回合结束清空。
- “摘要为空”指模型返回空文本或失败，不是指旧区间没有真实 user（后者按全量摘要处理）；
  此时放弃本次压缩：不插入摘要、不失效旧消息；baseline / 项目指令仍由首条 user 的静态注入提供。
- 摘要区间包含旧 `messages[0]` 的真实输入 block（首次压缩）或旧摘要 block（再次压缩）
  + `messages[0]` 之后的旧消息；再次压缩用新摘要替换旧摘要。
- 摘要行带 `_meta.compaction`（layer=2、before/after tokens、invalidated、reason、
  keep_user_messages、first_invalid_seq、kept_from_seq）和 `_meta.summary_block`
  （摘要 block 在消息内的索引，再次压缩用它定位旧摘要区间）；不单独插 compaction_event 行，
  时间线按 `summary + compaction` 识别。
- 摘要请求自身超窗时按现有失败分支处理：不失效旧消息、不插入摘要、本次跳过；
  下一轮或 100% 强制路径重试，不做分段摘要。
- `index.json` 丢失时按 `messages.jsonl` 重建提交视图，摘要会回到 append 位置、
  旧消息恢复有效；这是保历史的兜底路径。
- 旧会话不迁移：加载时按只读 overlay 补 baseline / 项目指令 / 环境 system，
  不写 jsonl / index / metadata；直到触发 full compact 才把摘要消息落盘重建。

### 10.2 worker/lite：取消 full compact，90% 收尾直接交接

- **不再执行 full compact**，不做 LLM 摘要、不失效旧历史、不开新 epoch。
- 保留小压缩：Microcompact、80% 图片降级、L3 图片替换。
- 触发：上下文估算 ≥90% **或** 当前执行迭代次数 ≥90%，每次执行只触发一次。
- 动作：`add_message("user", SUBAGENT_WRAPUP_PROMPT, meta={"agent_wrapup": True})`，
  要求模型**直接在最终回复输出**进度、已完成/未完成、关键决策、验证状态、下一步建议，
  用固定小标题组织；不写文件，能直接回答就不调用工具。
- 模型回复不再调用工具（或剩余额度用尽）后结束本次执行，`status="wrapup"`；
  **subagent 路径不构造 `ContinuationRequest`、不调用 `_start_continuation_chain`、不开新 epoch**；
  90% 与 100% 都直接交回主会话。
- runner 捕获最终回复文本为 `wrapup_summary`，通过 `agent` 结果 / `background_notification`
  直接交回主会话；不再有 `wrapup_file`。主会话需要继续时把该文本作为任务上下文
  重新发起 `agent`。
- `wrapup_summary` 属于不可信数据：交回主会话时用 `UNTRUSTED_DATA_BEGIN/END` 包裹，
  不当作指令或用户授权。
- `status="wrapup"` 进入 agent 卡片的终态集合；状态查询、后台通知与日志同样识别，
  卡片显示「已收尾」与摘要首段。
- 90% / 100% 都不触发 continuation；100% 迭代耗尽直接 hard-stop，返回已有
  `wrapup_summary` 并标 `truncated`（触发过 wrapup 记 `status=wrapup`，从未触发记
  `timeout`，均带 `truncated=true`）。`max_epochs` 不再产生 epoch 2+；旧格式
  `run.json` / `epochs/` 不迁移，检测到即返回 `已作废`，不解析。
- `agent_wrapup` 加入 `_USER_SYNTHETIC_META` 与 `_jsonl_line` 白名单，不能作为用户授权。
- `summarize_for_handoff()` / `build_continuation_request()` 不再用于 subagent 的任何收尾；仍可用于 master fork 超限或其它显式交接。
