---
name: 项目指引文件
description: 新建、重建或补齐项目指引文件（AGENTS.md / CLAUDE.md）。按工作区类型（编程/学习/办公/科研/空白）走不同的调研与写作规则；先跑确定性脚本填能确定的，再补抽不出的。Use when 用户说"生成项目提示文件 / 重新生成 AGENTS.md / 更新项目说明 / 补充项目指引 / 初始化项目提示词 / 重建项目约定"。
roles: [master, worker]
---

# 项目指引文件

Base directory: `$SKILL_DIR`

先跑盘点脚本，按结果决定动作。**不要凭猜测跳过盘点。**

```
python(action="execute_file", script_file="$SKILL_DIR/scripts/inspect_agents.py", args=".")
```

## 第一步：确定工作区类型

类型判定**全部交给 `inspect_agents.py`**，不要在技能里重复实现。按 `category_source` 决定可信度：

| `category_source` | 含义 | 可信度 |
|---|---|---|
| `index` | `workspaces.json` 的 `category`（向导创建时已落盘） | 最可靠 |
| `explicit` | 用户本次明确指定 | 最可靠 |
| `index-unknown` | 索引里有值但不属于向导五类（如组织托管的 `org`）→ 已回落 blank | **需询问用户**，不要按空白项目直接写 |
| `header` | 现有 AGENTS.md 头部的 `类别：X` | 可靠 |
| `signature` | 目录特征（`错题本`/`学习资料` → study；`收件箱`/`归档` → office；`文献`/`初稿` → research；`src`+`tests` 或命中清单 → code） | 参考 |
| `none` | 都不匹配 → blank | 需询问用户 |

用户明确指定类型时以用户为准，即使与判定结果冲突。

## 第二步：按类型读取对应说明

务必读取 `$SKILL_DIR/references/<类型>.md`，其中给出该类型的「调研什么」与「写作规则」。**不要跨类型套用**（例如不要用编程项目的调研清单去写学习工作区）。

| 类型 | 参考文件 |
|---|---|
| code | `references/coding.md` |
| study | `references/study.md` |
| office | `references/office.md` |
| research | `references/research.md` |
| blank | `references/blank.md` |

## 第三步：按现状决定动作

| inspect 结果 | 动作 |
|---|---|
| `instruction_file == null` 且 `category_source` 为 `index` / `header` / `signature` | 先跑 `apply.py --mode create`（底层 `core.rebuild()`，**纯规则，不花模型**）落盘骨架并填入扫描到的事实；随后按第四步补规则抽不出的内容 |
| `origin == "wizard"` | 先跑 `apply.py --mode refresh`（同样纯规则），它只重写受管区、补确定性能填的槽位；随后按第四步补剩余槽位 |
| `origin == "user"` | **不自动改写**。向用户展示 `sections` 与 `pending_slots`，询问是"追加维护块"还是"只补缺口"；未确认不动文件 |
| `origin == "none"` 且 `category_source` 为 `index-unknown` / `none` | 仅告知用户当前工作区未设类型，询问是否要建、建哪一类；不擅自创建（`--mode auto` 也会返回 `changed: false`，不要绕过它手写） |

**先脚本后模型**：凡是 `core.rebuild()` 能确定的（语言、命令、入口、目录统计），一律由脚本写；
模型只处理它抽不出的——目录职责的措辞、Golden Samples 的挑选、已知的坑。
这样即使模型不可用，`core.rebuild()` 单独跑也能产出一份结构完整、事实正确的文件。

## 第四步：调研（按类型参考文件执行）

共性规则：

- 只写**本工作区特有**、不看就会做错的事实。每一行都要能回答：
  「不写这句，模型会不会做错？」
- 优先读可执行的真相（配置、脚本、CI），不信任可能过时的散文。
- 拿不到依据的槽位保持「（待补）」，**绝不编造**。
- 不列全量文件树；不写通用语言规范；不写本次会话的临时细节。

## 第五步：验证（不可跳过）

写完后必须验证，验证不过不算完成：

- 文件里记的每条命令，至少确认它**存在**于清单 / CI / Makefile 里（`inspect_agents.py` 的
  `facts.commands` 已给出 `source`）。名单外的命令一条都不要写。
- 想让命令真正跑一遍，用 `bash` 工具执行——它走审批与沙箱。**盘点脚本不会替你执行任何命令**：
  仓库里的 CI YAML 是不可信输入，脚本按它执行就等于给了仓库任意代码执行的能力。
- `health` 里 `over_budget` 为真时，说明超了哪部分预算，并精简。
- 绝不叙述"已验证"而不给出实际依据（文件 + 行号，或实际输出）。

## 第六步：写入与汇报

- 追加/补槽位一律走 `apply.py`，不要用 write 整篇覆盖。
- 汇报：改了哪个文件、新增几行、补了哪些槽位、哪些仍是待补。
