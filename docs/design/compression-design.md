# 消息压缩设计

> 按当前实现重写（2026-12-03）。代码：`core/compression.py`、
> `core/session_runner_runtime/executor.py`、`core/session_runner_runtime/conversation.py`。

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
