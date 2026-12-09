# 思考档位重构：统一档位模型 + 按协议翻译

> 状态：已实现（2026-12-09，P1–P6 全部落地）
> 背景：会话 `9b7c9a62` 中断——思考参数发错，且思考与正文共享 `max_tokens` 被思考吃满。
> 关联：`docs/design/llm-api-reference.md`、`docs/design/content-block-design.md`。
> 设计参照：pi 的 thinking level 体系（`packages/ai/src/providers/model-schema.ts`、
> `models.ts`、各 API adapter）。

## 一、问题

1. **`budget_tokens` 是过时写法。** Anthropic 现行模型对它返回 400；思考深度由
   `output_config.effort` 控制。`anthropic.py::_apply_thinking_config` 仍在按档位换算 budget。
2. **兼容端点不执行 `budget_tokens`。** 实测网关（litellm → vLLM → DeepSeek V4）上
   budget=1024/4096/16384 三档思考量完全相同，唯一生效的是 `thinking.type` 开关。
3. **思考与正文共享 `max_tokens`**，思考写满后正文与 `tool_use` 没有空间，上游静默结束。
4. **三套协议的档位名混用**：`reasoning` 同时承载 Anthropic effort、OpenAI
   `reasoning_effort`、Responses `reasoning.effort`，各适配器各自解释，UI 靠协议粗分。

## 二、pi 的做法（设计依据）

pi 把「档位」和「线上字段」彻底分开：

```
用户/Agent 层：一个统一的 thinking level
              minimal | low | medium | high | xhigh | max | off
                        ↓
模型层：thinkingLevelMap   —— 每个模型为每档声明线上值（字符串=发什么，null=这档不可用）
        getSupportedThinkingLevels()  —— 按 map 算出该模型支持哪些档
        clampThinkingLevel()          —— 用户选到不支持的档 → 就近收窄
                        ↓
协议层：各 adapter 把 level 翻译成自己的字段
        anthropic-messages : thinking:{type} + output_config:{effort}
        openai-responses   : reasoning:{effort, summary}
        openai-completions : reasoning_effort（或 thinkingFormat 家族字段）
```

关键点：

- **统一档位**：应用层只见一套 level，模型差异全部收敛到 `thinkingLevelMap`。
- **每模型一张表**：默认只开放 `off`–`high`，`xhigh`/`max` 必须显式映射才出现在 UI
  （见 `getSupportedThinkingLevels`）。
- **就近收窄**：用户选的档在该模型不可用时，先往上找、再往下找最近的可用档
  （`clampThinkingLevel`），不是直接报错。
- **关闭思考是一个档**（`off`），不是特殊分支；各协议各自翻译（Anthropic 的
  `disabled` / OpenAI 的 `effort:"none"`）。
- **思考预算与答案空间**：token 预算类协议（旧 Anthropic、部分兼容端点）用
  `thinkingBudgets` 表把 level 换算成 token 数，并保证答案至少留 `MIN_ANSWER_TOKENS=1024`。

## 三、目标设计

### 3.1 统一档位（应用层）

模型配置只存一个档位字符串，取值域统一：

```
off | minimal | low | medium | high | xhigh | max
```

默认 `medium`。这就是现有的 `reasoning` 字段——**不新增字段，只把取值域补齐**。

`model_type: "chat"` 表示非推理模型，等价于固定 `off`。

### 3.2 每模型声明可用档位（模型层）

`ModelSpec` 新增可选字段 `thinking_levels`，缺省时按协议给一套默认可用档：

| 协议 | 默认可用档 |
|---|---|
| anthropic | `off/low/medium/high` |
| openai | `off/minimal/low/medium/high` |
| openai-responses | `off/low/medium/high` |

**`xhigh` 与 `max` 对所有协议默认关闭**，必须通过 `thinking_levels` 显式声明才会出现在
UI 与请求中。理由：这两档只在部分模型上有效，且思考开销最大，默认开放容易让用户在
不支持的模型上选中后被静默收窄，产生"设了没生效"的误解。

用户可以显式覆盖，例如某个中转模型只认 `low/high/max`：

```json
"thinking_levels": ["off", "low", "high", "max"]
```

模型行「思考」下拉只展示该模型声明的档位，不再按协议粗分两套选项。

### 3.3 就近收窄（核心复用）

用户配置的档位不在模型可用集合里时，按 pi 的规则收窄，而不是报错：

```
如果请求档在可用集合           → 原样用
否则从请求档往上找最近可用档
再否则往下找最近可用档
都没有                         → 用可用集合第一个
```

例：用户选 `medium`，模型只支持 `["off","low","high","max"]` → 收到 `high`。
这条规则同时解决"设置页换了协议、旧档位失效"和"切换模型后档位越界"两类问题。

### 3.4 协议翻译

统一原则：**只有 `off` 是特殊值，其余档位只传 effort，不传开关。**
这与 OpenAI 的语义一致（`none` 关、其余档直传 effort）。

#### Anthropic

```
off    → thinking:{type:"disabled"}（不附带 output_config）
其余档  → 只发 output_config:{effort: level}（不发 thinking.type）
```

依据：目标网关与 DeepSeek 官方都默认「省略 `thinking` = 开思考」，实测只发
`output_config` 时思考块照常产出。

适用范围：**Anthropic 兼容端点**（DeepSeek / GLM / Kimi / 自建网关 / 中转站）。
本项目面向这些端点；官方 Claude 端点的代际差异不在本次处理范围内（见「不在范围」）。

#### OpenAI Chat Completions

```
off  → reasoning_effort:"none"
其余 → reasoning_effort: level
```

#### OpenAI Responses

```
off  → reasoning:{effort:"none"}
其余 → reasoning:{effort: level, summary:"auto"} + include:["reasoning.encrypted_content"]
```

OpenAI 两个适配器**现有实现已符合该形态**，本次只需接入统一档位与就近收窄。

#### 汇总

| 档位 | Anthropic | OpenAI Chat | OpenAI Responses |
|---|---|---|---|
| `off` | `thinking:{type:"disabled"}` | `reasoning_effort:"none"` | `reasoning:{effort:"none"}` |
| 其余 | 只有 `output_config:{effort}` | 只有 `reasoning_effort` | 只有 `reasoning:{effort,summary}` |

### 3.5 思考预算与答案空间

**不发任何 token 预算。** 思考深度只由 `effort` 控制，服务端自行决定；旧模型的
`budget_tokens` 写法不再生成（Haiku 4.5 及更早不在支持范围）。

**不自动抬 `max_tokens`**：思考与正文共享输出预算，靠配置里给足 `max_output_tokens` 解决。

### 3.6 UI

- 「思考」下拉按模型的 `thinking_levels` 渲染，缺省按协议默认集。
- 不新增额外选择项：档位下拉 + 现有的协议选择已足够。
- `model_type=chat` 时禁用档位选择。
- 帮助文案标注：`off` 是关闭思考；`xhigh/max` 默认不出现，需在模型配置中显式开启。

## 四、改动面

| 文件 | 动作 |
|---|---|
| `core/config.py` | `reasoning` 取值域注释更新；`ModelSpec`/`ResolvedModel` 新增 `thinking_levels`，`from_dict/to_dict/resolve_model` 透传 |
| `core/config_migrations.py` | 旧 `reasoning_effort` → `reasoning` 保留；未知档位（如 `default`）映射 `medium` |
| **`core/llm/thinking.py`（新建）** | 统一档位常量、`resolve_level(model, requested)`（含就近收窄）、`supported_levels(model)` |
| `core/llm/anthropic.py` | 重写 `_apply_thinking_config`：off→disabled、其余→只发 effort；删除 budget 路径；`drop_thinking` 判 `off` |
| `core/llm/openai.py` | 接入统一档位；`off→none`；思考块回放判据改用 `thinking_disabled()` |
| `core/llm/openai_responses.py` | 同上 |
| `web/routes_config.py` | `ModelSpecRequest` 新增 `thinking_levels` |
| `web/static/provider-settings.js` | 档位下拉按模型可用集渲染；协议/模型变化重算 |
| `core/security/permission_judge.py` | 用 `reasoning="off"` 不变；删除 budget 注释 |
| `core/tools/deepseek_web.py` | `reasoning="off"` 不变 |
| `test/test_thinking.py`（新建） | 档位解析、就近收窄、各协议翻译矩阵 |
| `test/test_llm_adapters.py` | 替换 5 条 budget 断言 |
| `test/test_config.py` | 新增 `thinking_levels` 往返 |
| `docs/design/llm-api-reference.md` | 新增「思考档位」章节，含三协议映射表 |
| `main.py`（生成 `setting.example.json` 的模板） | 同步新字段示例 |

## 五、分阶段

| 阶段 | 内容 | 验收 |
|---|---|---|
| P1 | `core/llm/thinking.py`：常量、`supported_levels`、`resolve_level` 收窄 | 单测覆盖每协议默认集 + 收窄方向 + 未知档 |
| P2 | 配置层：`thinking_levels` 往返；迁移兜底 | `test_config` 往返；旧配置可直接加载 |
| P3 | Anthropic 适配器：off/其余两分支，删除 budget 主路径 | 翻译矩阵单测（off 与各档） |
| P4 | OpenAI 两适配器接入统一档位 | 现有用例迁移后全绿 |
| P5 | UI：下拉按可用集渲染 | 前端收集/回填用例 |
| P6 | 文档与示例 | `llm-api-reference.md` 可独立解释 |

每阶段独立可回滚；P1 纯新增模块，风险最低。

## 六、已定决策

1. **不新增独立「思考方式」字段**——统一档位即 `reasoning`，补全取值域。
2. **保留 `off` 档**，作为关闭思考的唯一入口；各协议自行翻译成 `disabled` / `none`。
3. **不生成 `budget_tokens`**：旧模型不在支持范围，思考深度全部由 `effort` 表达。
4. **effort 原样透传**，不做客户端映射；由上游按官方规则处理。
5. **不自动抬 `max_tokens`**：思考与正文共享输出预算，靠配置给足。
6. **模型级可用档位用 `thinking_levels` 声明**，缺省按协议给默认集，`xhigh/max` 需显式开启。
7. **翻译形态：只有 `off` 特殊。** 关闭是唯一需要显式开关的档位（Anthropic `disabled` /
   OpenAI `none`）；其余档位只传 `effort`，不传 `thinking.type`。三协议统一。

## 七、P0 实测记录（2026-12-09，`ai.bg114.com.cn/llm` → DeepSeek V4）

| 探测项 | 结果 |
|---|---|
| `budget_tokens` 三档 | 思考量相同且贴 `max_tokens` 上限 → 被忽略 |
| `thinking:{type:"disabled"}` 单独 | 思考 0 |
| `disabled` + `output_config` | 思考重新出现 → off 时严禁附带 output_config |
| `output_config.effort` low/high/max | 单次噪声大，无稳定单调关系；无法反推映射 |
| `medium` / `xhigh` | 网关 200，不校验 |
| `adaptive` / `display:"summarized"` | 网关接受不校验；relay 的 `claude-opus-5-5` 连 `disabled` 都不执行 → 模型名不可信 |
| 历史思考块保留 vs 丢弃 × enabled/disabled | 全部 200，网关不校验配对 |
| **只发 `output_config`（省略 thinking）** | **思考块照常产出**（910/1204 字符）→「省略=开」成立，支撑极简翻译形态 |
| 思考长度 vs `max_tokens` | 线性跟随（3000→2747 tokens，12000→10101）；无 `stop_reason`、usage=0 时静默结束 |
| 响应缓存 | 同请求二次 ~1.5s 逐字节回放，调试需 nonce |

## 八、不在本次范围

- 上游静默截断的识别（有思考块但无 finish、usage 全 0），独立缺陷，建议单独修。
- 网关响应缓存对调试的影响。
- 新模型「思考永远开启」的厂商策略差异（Fable/Opus5.5/Sonnet5.5），本次只做翻译，不评估自定义兜底。

## 九、落地记录（2026-12-09）

- 新增 `core/llm/thinking.py`（统一档位、`supported_levels`、`resolve_level` 就近收窄）。
- `core/config.py`：`ModelSpec` / `ResolvedModel` 增加 `thinking_levels`，`resolve_model` 透传。
- `core/config_migrations.py`：旧 `reasoning_effort` 中非统一档位的值（`default` / `none`）映射 `medium`。
- 三个适配器改用统一档位：Anthropic `off`→`disabled` 单独发、其余只发 `output_config.effort`；
  OpenAI / Responses `off`→`none`、其余直传；OpenAI 思考块回放的判据改用 `thinking_disabled()`。
- 探测级请求（`max_tokens` ≤ 64，连接探测 / 标题生成）三个适配器都不发思考参数
  （`thinking.is_probe_request`）。
- Web：`ModelSpecRequest` 增加 `thinking_levels`；设置页下拉按模型可用集渲染，模型行以
  `data-thinking-levels` 保留显式声明（收集时只回存显式值，避免把协议缺省集写成声明）。
- 测试：新增 `test/test_thinking.py`；`test_llm_adapters.py` 的 budget 断言换成翻译矩阵；
  `test_config.py` 增加往返与迁移用例；`test_openai_responses.py` 补探测级与默认档用例。
  全量套件除 DGX 真机用例（本地端点 501，环境相关）外全绿，`ruff check` 通过。
