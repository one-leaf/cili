# System Prompt 设计

> 按当前实现重写（2026-11-25）。代码：`core/prompt_builder.py`、`core/prompt_sections.py`、
> `core/project_instructions.py`。

## 一、两层注入

| 层 | 载体 | 生成器 |
|---|---|---|
| system blocks | `role_cfg.system_prompt.blocks` 顺序拼装，返回字符串列表 | `SYSTEM_BLOCK_GENERATORS` |
| user 层 | 每次请求从磁盘/会话动态生成，不持久化到 messages | `USER_LAYER_GENERATORS` |

拼装结果按 `DYNAMIC_BOUNDARY` 分割：boundary 之前为**静态区**（跨会话共享，
Anthropic 侧 `cache_control scope=global`），之后为**动态区**（会话特定，不全局缓存）。

## 二、System blocks

| block | 生成器 | 内容 |
|---|---|---|
| `text` | `_gen_text` | 角色基础提示词（role JSON `system_prompt.text`） |
| `tools` | `_gen_tools` | 工具索引段（name + 一句话摘要，按当前可见工具生成） |
| `rules` | `_gen_rules` | 汇总 active 工具自带的 `prompt_guidelines`（去重保序） |
| `skills` | `_gen_skills` | 技能发现（按角色与接口列出技能名 + id，完整 description 走 `skill(action='search')`） |
| `context` | `_gen_context` | 环境上下文：工作区/目录/平台/记忆等（不含当前时间；时间由 `clock` 工具获取） |
| `interface_hint` | `_gen_interface_hint` | 接口专属散文（仅当前驱动接口命中时注入） |
| `interface_caps` | `_gen_interface_caps` | 接口能力段（渲染面/交付形态/约束） |
| `teen_mode` | `_gen_teen_mode` | 青少年模式约束块（模式开启且策略允许时；全角色） |

- `teen_mode` 不依赖 role JSON，始终参与拼装；关闭时返回空字符串自动跳过。
- 工具描述本身不随青少年模式变化（避免污染缓存与提示词测试）。
- `tools` 只做索引：优先 `Tool.prompt_snippet`，否则取 description 首句并截断到 120 字符；完整说明仍随 tool schema 发送，不在 system prompt 重复。
- `rules` 只汇总 active 工具的 `Tool.prompt_guidelines`；被 deferred、接口或模型能力门控过滤掉的工具不会带出规则。
- 记忆索引注入预算 8K 字符，按完整行截断（见 `memory-system-design.md`）。

## 三、User 层

`USER_LAYER_GENERATORS`：

| layer | 生成器 | 内容 |
|---|---|---|
| `project_instructions` | `_gen_project_instructions` | 工作区 AGENTS.md/agent.md/CLAUDE.md/claude.md（优先级顺序，`core/project_instructions`） |
| `workflow_panel` | `_gen_workflow_panel` | 工作流面板会话的步骤上下文 |

user 层由 `session_runner._build_user_layer_blocks` 产出，**统一包在
`<system-reminder>` 外壳里**（与记忆/接口能力一致）；新会话首次请求时写进
`messages[0]` 的注入前缀（`dynamic_context.ensure_baseline`），旧会话走只读 overlay。
之后的变更由 `dynamic_context.sync_diff` 按块比较、只在末尾追加 `+`/`-` 差异，
不再重写 `messages[0]`。

## 四、分层职责

- `core/prompt_sections.py`：工具/技能/环境上下文等段落生成函数。
- `core/project_instructions.py`：项目指令文件查找与注入消息构造；另有纯规则的
  类型判定 / 事实抽取 / 骨架渲染 / 受管区重建（`detect_category`、`extract_facts`、
  `render_agents_md`、`rebuild`、`apply_refresh`），供工作区向导、Web 重建端点与
  `project-instructions` 技能共用，全程不联网、不调模型。
- `core/prompt_builder.py`：块注册表、顺序拼装、user 层注入与合并。
- `core/interface_profile.py`：接口能力档案（`render_capability_section`）。

## 五、缓存配合

- 静态区放在 `DYNAMIC_BOUNDARY` 之前；动态区（环境/接口）之后，避免每次变化打断前缀缓存。
- 环境段在 session 内缓存；工具集变化（deferred 激活、模型切换、接口切换）时清 `env_context`，避免工具可用性描述过期。当前时间不注入，模型需要时调用 `clock`。
- 工具定义顺序稳定（按角色白名单顺序实例化），保证 tools 缓存断点稳定。
- 详见 `prompt-cache-design.md`。
