<div align="center">

# 草履虫 Cili Agent

**会动手的个人 AI 助理 · 学习、编程、办公、日常一站搞定**

<img src="web/static/cili-paramecium.png" width="200" alt="草履虫">

[![Windows](https://img.shields.io/badge/Windows-10%2F11-blue.svg)](#快速开始)
[![License](https://img.shields.io/badge/License-MIT-green.svg)](LICENSE)
[![Guide](https://img.shields.io/badge/操作指南-可视化-brightgreen.svg)](docs/guide/index.html)

</div>

---

**Cili（草履虫）**是一个自托管的个人 AI 助理，面向学习、编程、办公和日常任务。它不只是问答：能读写文件、跑命令、开浏览器、拆分任务、定时执行、按步骤跑工作流，最后把结果整理成报告、课件、文档交到你手上。对话还能在网页、QQ、微信和邮件之间接力，走到哪聊到哪。

> 名字取自草履虫——结构精简，功能完备。

## 快速开始

只需 Windows 10/11。**不用手动装 Python、Git Bash 或 PowerShell 7**，启动脚本会自动准备。

1. 双击 **`start.cmd`**。
2. 浏览器会自动打开 `http://localhost:1618`（端口被占用时自动顺延）。
3. 首次使用，在「设置 → 模型列表」填入你的模型供应商与 API Key，即可开聊。

也可以用 PowerShell 指定端口：`start.ps1 --port 8080`。

## 它能做什么

### 📚 学习教练

- 六种学习模式：学习阶梯、20 小时计划、测验、速查表、资源筛选、费曼学习法
- 内置上千本中小学教材知识库，按章节懒加载，支持跨版本检索
- 一句「我想学初三物理的电学，从零带上手」就能启动一套结构化学习

### 🔎 调研与写作

- 只采信官方一手来源，自动过滤自媒体与二手解读，输出带引用链的报告
- 长文档翻译、课件生成（HTML 幻灯片 / 讲稿 / 测验 / 错题）
- Mermaid / TikZ / 等轴测立体图，出版级图表面向论文与教学

### 💻 编程与自动化

- 读写编辑文件、Git Bash / PowerShell、Python 执行
- 真实浏览器自动化：JS 渲染、反爬站点、网页搜索与抓取
- **定时任务**：一句话创建「每天早上 9 点汇总 AI 新闻」
- **工作流**：监督者拆步骤，worker/lite 执行；编辑与运行都在同一个对话里

### 📄 办公文档

- Office → PDF（Word / Excel / PPT），批量转换
- Word / Excel / PPT / PDF 处理技能
- MinerU 文档解析：PDF、图片等转 Markdown；LaTeX 排版

### 🧠 长期记忆

- 自动沉淀事实、偏好、技能、参考四类记忆，跨会话复用
- 记住你的表达习惯与决策方式，越用越顺手
- 记忆管理面板：按类型/状态/关键词过滤，查看、归档、一键整合

### 🏠 工作区即房间

- 一个项目一个房间：文件、会话、记忆、自动化各自隔离
- 数据迁移：跨盘复制校验、中断可恢复
- 版本管理、MCP 服务器、技能按工作区安装
- 组织托管：加入公司组织后，共享工作区与会话、记忆、定时任务自动同步，设备令牌只存本机

### 🔗 多端接力

- 网页、QQ 官方机器人、个人微信、邮件共享同一个 Agent
- 每端可绑定各自的工作区；会话可跨端接着聊
- 邮箱只处理白名单来信，安全可控

### 🛡️ 安全与边界

- 权限规则（允许 / 询问 / 拒绝）、审批卡、只读白名单
- 青少年模式：家长密码、受保护路径、时段与时长限制
- 敏感词与隐私信息上行过滤

## 界面速览

| 主界面 | 任务清单 |
|---|---|
| ![主界面](docs/guide/shots/01-overview.png) | ![任务清单](docs/guide/shots/09-todo.png) |
| **记忆管理** | **工作流** |
| ![记忆管理](docs/guide/shots/07-memory.png) | ![工作流](docs/guide/shots/08-workflow.png) |

<details>
<summary>更多截图</summary>

![文件预览](docs/guide/shots/02-preview.png)
![回答与文件交付](docs/guide/shots/10-answer.png)
![新建工作区](docs/guide/shots/12-wizard.png)
![暗色主题](docs/guide/shots/13-dark.png)

</details>

## 文档与链接

- 📖 **操作指南（可视化）**：[docs/guide/index.html](docs/guide/index.html)（本地用浏览器打开）
- 📕 **操作指南 PDF**：[docs/guide/Cili操作指南.pdf](docs/guide/Cili操作指南.pdf)
- 🧭 **设计文档**：在默认工作区 `workspaces/default/docs/design/`（随使用产生，不随仓库分发）
- ⬆️ **升级脚本**：`scripts/upgrade.cmd` / `scripts/upgrade.ps1`（下载后立即解压覆盖，不依赖 Python；也可用内置的后台自动升级）
- 🧩 **技能目录**：[core/skills/](core/skills/)

## 其他

- **自动升级**：启动后自动检查更新并覆盖代码，只保留 `data/` 与 `workspaces/`；想冻结版本，在 `setting.json` 设置 `system.auto_update=false`
- **开发**：架构与实现细节见默认工作区 `workspaces/default/docs/design/`（不随仓库分发）；测试用 `python -m pytest test/ -v`

## 许可证

本项目基于 [MIT License](LICENSE) 开源。

内嵌的第三方组件及其许可声明见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)。

---

<div align="center">

**草履虫** — 结构精简，功能完备

*by OneLeaf*

</div>
