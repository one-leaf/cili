# 记忆系统设计

> 按当前实现重写（2026-12-03）。代码：`core/memory_store.py`、`core/memory_journal.py`、
> `core/memory_pipeline.py`、`core/memory_service.py`、`core/memory_maintenance.py`、
> `core/prompt_sections.py`、`core/tools/memory.py`。

## 一、定位

工作区隔离的长期记忆（v3）：条目文件 + 摄入日志 + 提取/整合流水线 + 模型按需检索。
记忆功能按工作区开关（`workspaces.json` 的 `memory_enabled`），默认关闭。
不再维护 `MEMORY.md` 索引：上下文只注入检索指令、基础摘要和本机详细摘要。

## 二、存储布局

```
{workspace_dir}/.cili/
  memory/
    entries/{type}/{name}.md  条目（YAML frontmatter + 正文）
    archive/{type}/{name}.md  归档条目
    journal.jsonl             旧全局摄入日志（append-only）
    .cursor                   旧全局游标
  runtime/memory/sessions/{session_id}/
    journal.jsonl             会话级摄入日志
    .cursor                   会话级游标
  cache/memory/summary.md     本机详细摘要（五节，LLM 生成）
  config/memory/basic-summary.json       共享基础摘要（代码生成，随工作区 Git）
  config/memory-maintenance.json         月度维护状态 + lease（共享）
```

- `type`：`fact / preference / skill / reference`；`source`：`session / user / web / file / python / derived`。
- 状态：`active / stale(30 天) / archived(90 天)`；名称经 `validate_name` 校验。
- `description` 存储上限 1024 字符；写入统一原子写，按目录加锁；frontmatter 字段顺序固定。
- 旧 `MEMORY.md` 启动时备份到 `data/cili/backup/memory-v4-*` 后删除。

## 三、模块

| 模块 | 职责 |
|---|---|
| `memory_store.MemoryStore` | 条目 CRUD、老化/归档、检索 `find`、目录 `catalog`/指纹、基础摘要 |
| `memory_journal.Journal` | journal 追加（按 key 去重）、游标水位、`integrated`/`pending` 逐记录记账 |
| `memory_pipeline` | 提取 `run_extraction`、整合 `run_consolidation`、`apply_ops`、摘要刷新、密钥脱敏 |
| `memory_service` | 回合后提取调度、开关、摘要兜底、全工作区整合、每 6h 维护检查 |
| `memory_maintenance` | 月度去重/合并/归档、全量摘要、共享状态 + lease 认领 |
| `prompt_sections` | 记忆段落（检索指令 + Basic Summary + 本机详细摘要） |
| `tools/memory` | 模型侧工具（store/find/read/update/delete/list/stat/consolidate/maintain/archive/restore） |

## 四、写路径

1. 回合结束：`core.turn_hooks.schedule_after_turn_hooks` → `memory_service.schedule_extraction`
   （仅 `memory_enabled` 的工作区，后台线程不阻塞）。
2. 提取：把新消息（按会话指针去重）交给 lite 模型，产出结构化条目 → 写 journal。
   提取输入不再附索引；去重放在整合阶段。
3. 整合：`run_consolidation` 读取未整合记录，连同完整/抽样目录与匹配条目交给 lite；
   每个 op 绑定记录 `cursor`。成功记录标 `integrated`，`skip` 记录保留 `pending`
   （水位可越过，下轮仍会读到）；失败/未覆盖记录停在水位之后等待重跑。
4. `store()` 派生 name 时先按同类型同标题查找既有条目，命中则原地更新，减少近重复。
5. 手动：memory 工具的 `consolidate` / `maintain`；全局整合由 cron 种子定期执行。

## 五、读路径

- system prompt（`memory` block，`prompt_sections.build_memory_section`）：
  1. 固定检索指令：任务相关时先 `find` 再 `read`，quick pass ≤4–6 步；按类型检索；
     记忆可能过期，断言前先验证；只在明确要求或形成长期偏好/决策时写入。
  2. `### Basic Summary`：代码生成的统计、Top tags、最近条目；共享文件指纹一致时直接用。
  3. `### Memory Summary (local)`：本机 LLM 详细摘要（五节）。
- 无索引、无标题清单注入；额度与内容量不随条目数线性增长。
- 工具检索：`memory(action="find", query=...)` 多关键词 AND，未命中时部分匹配兜底；
  结果按命中数/usage/updated 排序。`read` 取全文并计 usage。
- 本机摘要过期（24h）或落后于 entries 时，`ensure_summary` 后台刷新；基础摘要始终可零成本重算。

## 六、月度维护与分布式协调

- 周期 30 天 + 0–72h 抖动；启动时与每 6h 检查是否到期。
- 共享状态 `config/memory-maintenance.json` 记录 `next_due_at`、上次结果、目录指纹与 `lease`。
- 认领：先拉取共享状态，无有效他人 lease 时写入本机 lease（2h），只提交该文件并 push；
  push 失败视为竞争失败。lease 过期可被任何机器接管，没有固定 owner。
- 开工前重新校验目录指纹；运行顺序：备份 → 候选分组（同名/近标题）→ LLM 合并
  （`source=user` 不自动归档）→ `archive_stale` → 全量摘要 → 写状态与审计报告。
- 本机报告：`runtime/memory/maintenance/{run_id}.json`；备份：
  `data/cili/backup/memory-maintenance/{run_id}/`。

## 七、密钥与安全

- `redact_secrets` 在提取输入侧脱敏（token/api key/密码模式）。
- 青少年模式策略可禁止记忆删除/归档（`deny_memory_delete`）。
- 记忆文件位于工作区 `.cili/` 内，受受保护路径与工作区边界约束。

## 八、配置

- 开关：工作区 `memory_enabled`（记忆管理页或 `PUT …/memory/settings`）。
- 模型：提取/整合/摘要/维护合并使用角色 `lite` 模型（`config.model_for_role("lite")`）。
- 摘要：详细摘要 ≤1,500 tokens（生成侧校验），注入上限 6KB。
- 维护：`MAINTENANCE_INTERVAL_DAYS=30`、`LEASE_HOURS=2`、`JITTER_HOURS=72`。
