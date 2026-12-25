---
name: Mermaid
description: 生成 Mermaid 图表并直接渲染成 SVG：流程图、架构草图、时序图、状态图、ER 图、脑图、用户旅程、时间线。Use when 用户说"画个流程图 / 架构草图 / 时序图 / ER 图 / mermaid / 路线图 / 用户旅程"。出版级或科学绘图用 TikZ。需要成品级视觉、展示/汇报用图、品牌风格或数据图表（柱状、折线、散点、热力、甘特、桑基等）时优先用 diagram-design。
roles: [master, worker, lite]
---

# Mermaid Diagram Generator

Generate valid Mermaid diagram code from text descriptions. Output is wrapped in ` ```mermaid ` code blocks.

Rendering depends on the current interface: the Web UI renders mermaid blocks as diagrams natively; chat-only interfaces (QQ, WeChat) show the raw code as plain text. When replying through a chat interface and the user needs an actual image, save the diagram source to `docs/diagrams/` (e.g. `docs/diagrams/diagram.mmd`; create the directory if needed) and deliver it with `send_user_file` (render it to `.svg`/`.png` first if a renderer is available), and do not rely on the code block being displayed graphically.

**Routing.** Use Mermaid for quick structural sketches that render inline: flowchart, sequence, state, ER, mindmap, timeline, journey. When the diagram is a finished deliverable — presentation, brand style, editorial layout, or data charts (bar, line, scatter, heatmap, Gantt, Sankey, waterfall) — use the `diagram-design` skill; for LaTeX/publication figures use `tikz`.

## Diagram Type Selection

| 需求 | 推荐类型 | Mermaid 关键字 |
|------|----------|----------------|
| 业务流程 / 逻辑流程 | Flowchart | `flowchart TD` |
| 系统交互 / API 时序 | Sequence | `sequenceDiagram` |
| 产品架构 / 系统结构 | Flowchart / C4 | `flowchart LR` |
| 状态机 / 用户状态 | State | `stateDiagram-v2` |
| 脑图 / 功能树 | Mindmap | `mindmap` |
| 数据库结构 | ER | `erDiagram` |
| 项目时间线 | Timeline | `timeline` |
| 用户旅程 | Journey | `journey` |

## Output Rules

1. Always wrap output in ` ```mermaid ` code blocks
2. Use Chinese labels when the user writes in Chinese
3. Add comments (`%%`) for complex diagrams to explain sections
4. Keep node names short (≤10 chars) to avoid layout issues
5. Validate syntax mentally before outputting — common mistakes:
   - Missing quotes around labels with spaces/Chinese
   - Wrong arrow syntax (`-->` vs `---` vs `->>`)
   - Unclosed brackets

## Quick Syntax Reference

```
flowchart TD
    A[开始] --> B{判断条件}
    B -- 是 --> C[执行操作]
    B -- 否 --> D[结束]
    C --> D
```

```
sequenceDiagram
    用户->>服务端: 发起请求
    服务端->>数据库: 查询数据
    数据库-->>服务端: 返回结果
    服务端-->>用户: 响应
```

```
mindmap
  root((产品名))
    功能A
      子功能1
      子功能2
    功能B
```

---

# Mermaid 图模式库

Common diagram patterns with complete example code.

## 1. 产品架构图（分层）

```mermaid
flowchart TB
    subgraph UX["用户体验层"]
        A1[Web端] 
        A2[移动端] 
        A3[API接入]
    end
    subgraph Product["产品功能层"]
        B1[核心功能A]
        B2[核心功能B]
        B3[核心功能C]
    end
    subgraph AI["AI/数据层"]
        C1[推荐模型]
        C2[用户画像]
        C3[内容理解]
    end
    subgraph Infra["基础设施层"]
        D1[计算集群]
        D2[数据存储]
        D3[消息队列]
    end
    UX --> Product
    Product --> AI
    AI --> Infra
```

## 2. 用户旅程图

```mermaid
journey
    title 用户使用流程
    section 发现
      看到广告: 3: 用户
      搜索产品: 4: 用户
    section 注册
      点击注册: 5: 用户
      填写信息: 3: 用户
      验证邮箱: 2: 用户
    section 首次使用
      引导教程: 4: 用户, 系统
      完成任务: 5: 用户
    section 留存
      次日回访: 3: 用户
      付费转化: 4: 用户
```

## 3. 业务流程图（带判断）

```mermaid
flowchart TD
    Start([用户触发]) --> A[系统接收请求]
    A --> B{用户已登录?}
    B -- 否 --> C[跳转登录页]
    C --> D[完成登录] --> B
    B -- 是 --> E{权限检查}
    E -- 无权限 --> F[返回403]
    E -- 有权限 --> G[处理业务逻辑]
    G --> H{处理成功?}
    H -- 是 --> I[返回结果]
    H -- 否 --> J[记录错误日志]
    J --> K[返回错误提示]
    I --> End([结束])
    K --> End
```

## 4. 系统交互时序图

```mermaid
sequenceDiagram
    participant U as 用户
    participant FE as 前端
    participant BE as 后端
    participant AI as AI服务
    participant DB as 数据库

    U->>FE: 输入请求
    FE->>BE: API调用
    BE->>DB: 查询用户数据
    DB-->>BE: 返回用户画像
    BE->>AI: 推理请求(+上下文)
    AI-->>BE: 返回结果
    BE-->>FE: 响应数据
    FE-->>U: 展示结果
    
    Note over BE,DB: 异步写入行为日志
```

## 5. 推荐系统策略流程图

```mermaid
flowchart LR
    Input[用户请求] --> Recall{召回层}
    Recall --> R1[协同过滤]
    Recall --> R2[内容召回]
    Recall --> R3[热门兜底]
    R1 & R2 & R3 --> Merge[合并去重]
    Merge --> Rank[粗排\n轻量模型]
    Rank --> Rerank[精排\n精准模型]
    Rerank --> Filter{业务过滤}
    Filter -- 安全/去重/打散 --> Result[返回结果]
```

## 6. 用户状态机

```mermaid
stateDiagram-v2
    [*] --> 新用户
    新用户 --> 活跃用户 : 完成首次核心操作
    活跃用户 --> 付费用户 : 订阅/购买
    活跃用户 --> 沉睡用户 : 7天未访问
    付费用户 --> 活跃用户 : 订阅到期
    沉睡用户 --> 活跃用户 : 召回成功
    沉睡用户 --> 流失用户 : 30天未访问
    流失用户 --> 活跃用户 : 重激活
    流失用户 --> [*] : 注销账号
```

## 7. 功能脑图

```mermaid
mindmap
  root((产品功能))
    用户管理
      注册/登录
      个人资料
      权限管理
    核心功能
      功能模块A
        子功能1
        子功能2
      功能模块B
    数据与分析
      数据看板
      报表导出
    设置
      通知设置
      账号安全
```

## 8. 产品时间线（Roadmap）

```mermaid
timeline
    title 产品路线图 2026
    Q1 : MVP上线
       : 核心功能验证
    Q2 : 用户规模化
       : AI能力增强
    Q3 : 商业化探索
       : 付费功能上线
    Q4 : 生态建设
       : 开放平台
```
