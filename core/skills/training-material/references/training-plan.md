# Mind map plan JSON contract (schema_version 1.0)

The model outputs only this JSON; the renderer owns SVG layout, text truncation, detail pages, and template assembly.

## Top level

```json
{
  "schema_version": "1.0",
  "template": "business-v1",
  "meta": { "title": "跨境电商进出口通关培训", "root": {}, "scope_note": "" },
  "branches": [{ "至少 1 个分支节点，见下": "" }]
}
```

| Field | Required | Notes |
|---|---|---|
| `schema_version` | yes | fixed `"1.0"` |
| `template` | yes | fixed `"business-v1"` |
| `meta.title` | yes | document title; also the page title |
| `meta.root` | yes | root node, see below |
| `meta.scope_note` | no | global baseline (data cut-off, as-of date); rendered in the amber bar at the bottom of the map |
| `branches` | yes | branch list, at least 1 |

Fixed values (do not write them): audience = trainees; language = Chinese; template = `business-v1`; colors and font sizes come from the template.

## Nodes

```json
{
  "id": "contract",
  "name": "合同初始化",
  "sub": "手工录入",
  "icon": "📋",
  "detail": {},
  "leaves": []
}
```

| Field | Required | Notes |
|---|---|---|
| `id` | no | node id: lowercase letters, digits, hyphens; auto-generated as `b1`, `b1l1` when omitted |
| `name` | yes | main title |
| `sub` | leaves only | subtitle: a one-line conclusion; optional for root/branches |
| `icon` | no | a single emoji |
| `detail` | yes | detail page data, see below |
| `leaves` | branches only | leaf list, at least 1; the root has no `leaves` |

Leaves use the same shape as branches (no `leaves` field).

## Detail page (`detail`)

| Field | Required | Notes |
|---|---|---|
| `scenario` | yes | what this is and when it applies (1–2 sentences) |
| `category` | no | badge text, e.g. `库存初始化 · 单据 2/5`, ≤18 chars; auto-generated when omitted |
| `fields` | no | array of field-name strings, rendered as chips |
| `field_highlight` | no | array of field indexes to highlight, e.g. `[5]` |
| `rule` | no | coding/numbering rule object: `{label, formula, examples[]}` |
| `steps` | no | array of step strings, 3–4 steps is ideal |
| `flow` | no | business-flow chain, array of strings, e.g. `["已入库","未收票","纳入系统","确认应付"]` |
| `relation` | no | related-business object: `{title, text}`; use only when it closes a loop with other documents |
| `note` | no | key reminder object: `{tone, text}`; `tone` is `success` / `warning` / `info` |

`steps`, `flow`, and `fields` must be string arrays (a single long string is split per character), and `note`, `relation`, `rule` must be objects; the renderer validates this.

Module order is fixed: scenario → core fields → steps → flow → related business → key reminder. Missing modules are skipped.

Body text supports exactly one markup: `**bold**`. Do not write HTML.

## Text limits (hard layout constraint)

| Node | Field | Max (CJK chars) | Ideal |
|---|---|---|---|
| Root | `name` | 14 | 8–12 |
| Root | `sub` | 14 | 6–10 |
| Branch | `name` | **6** | 4 |
| Branch | `sub` | 14 | ≤10 |
| Leaf | `name` | 8 | 5–7 |
| Leaf | `sub` | 16 | ≤12 |

- Overlong text must be shortened or split into two leaves; beyond the node width the renderer truncates with an ellipsis and QA reports a blocker.
- Flow subtitles use the compact arrow: `合同→订单→入库→结算`, not `合同 → 订单 → 入库`.
- Do not prefix `sub` with `X 节 ·` or `步骤 X ·`; put numbering in `category`.
- Global baseline notes go into `meta.scope_note`, not into a node.

## Structure guidance

- 2–5 branches and ≤6 leaves per branch: one screen keeps the whole picture visible and detail pages stay focused.
- Root detail = overall view: the main sections, the end-to-end flow, the entry method.
- Branch detail = module overview: which documents are involved and in what order.
- Every node (root and branches included) must have `detail.scenario`; every node opens a detail page when clicked.

## Example

```json
{
  "schema_version": "1.0",
  "template": "business-v1",
  "meta": {
    "title": "跨境电商进出口通关培训",
    "root": {
      "name": "跨境电商通关业务",
      "sub": "进出口全流程",
      "icon": "🛃",
      "detail": {
        "scenario": "面向新入职关务与运营岗：掌握跨境电商出口、进口通关的申报流程、单证与监管要求。",
        "steps": ["出口通关：三单推送→清单申报→查验放行", "进口通关：保税备货→清单出区→税费缴纳", "异常处理：退单、改单与查验不符"],
        "flow": ["出口申报", "查验放行", "进口报关", "缴税提货"],
        "note": { "tone": "warning", "text": "**合规提醒：**监管方式与税收政策以海关最新规定为准。" }
      }
    },
    "scope_note": "📌 数据基准：2026 年第三季度海关与平台后台数据"
  },
  "branches": [
    {
      "id": "export",
      "name": "出口通关",
      "sub": "清单→查验→放行",
      "icon": "📤",
      "detail": {
        "scenario": "跨境电商出口以清单申报为主，核对商品归类、价格与收发货人信息后放行。",
        "steps": ["按监管方式（9610/9710/9810）选择申报通道", "推送订单、支付、物流三单信息", "查验放行后交承运人"]
      },
      "leaves": [
        {
          "id": "manifest",
          "name": "清单申报",
          "sub": "三单比对→申报→放行",
          "icon": "📋",
          "detail": {
            "scenario": "出口清单申报要求订单、支付、物流三单信息一致。",
            "steps": ["确认监管方式与申报口岸", "推送三单信息至海关", "比对通过后放行"],
            "flow": ["三单推送", "数据比对", "清单放行"],
            "note": { "tone": "info", "text": "三单不一致会被退单，申报前**先核对**订单与物流信息。" }
          }
        },
        {
          "id": "export-inspection",
          "name": "出口查验",
          "sub": "布控→开箱→放行",
          "icon": "🔍",
          "detail": {
            "scenario": "海关布控命中后，货物需现场查验，核对品名、数量与申报是否一致。",
            "steps": ["接到查验通知后预约查验", "配合开箱核对品名、数量、编码", "查验无误后放行"],
            "flow": ["查验布控", "现场开箱", "核对单货", "放行"],
            "note": { "tone": "warning", "text": "单货不符会**改单或处罚**，申报要素必须准确。" }
          }
        }
      ]
    },
    {
      "id": "import",
      "name": "进口通关",
      "sub": "报关→缴税→提货",
      "icon": "📥",
      "detail": {
        "scenario": "跨境电商进口按保税备货或直购模式申报，完成税费缴纳后提货。",
        "steps": ["按 1210/9610 模式准备订单与身份信息", "报关并缴纳跨境电商综合税", "放行后从保税仓或口岸提货"]
      },
      "leaves": [
        {
          "id": "bonded",
          "name": "保税备货",
          "sub": "入区→清单→出区",
          "icon": "🏬",
          "detail": {
            "scenario": "保税仓备货模式：货物整批入区，按订单逐票清单出区。",
            "fields": ["商品编码", "申报价格", "订单号", "身份证号", "税费"],
            "field_highlight": [0],
            "rule": {
              "label": "商品编码规则",
              "formula": "HS 编码 = 章 + 品目 + 子目",
              "examples": ["手机配件归入 8517 项下"]
            },
            "steps": ["整批入区备案", "按订单生成清单申报", "税费缴纳后出区派送"],
            "flow": ["整批入区", "清单申报", "税费缴纳", "出区派送"],
            "note": { "tone": "warning", "text": "申报价格必须与**实际成交价**一致，低报会被追税。" }
          }
        },
        {
          "id": "tax-payment",
          "name": "税费缴纳",
          "sub": "计税→缴纳→放行",
          "icon": "💰",
          "detail": {
            "scenario": "进口清单放行前需完成税费缴纳，跨境电商综合税按商品类别适用不同税率。",
            "fields": ["完税价格", "综合税率", "应缴税额"],
            "rule": {
              "label": "税额计算",
              "formula": "应缴税额 = 完税价格 × 综合税率",
              "examples": ["100 元 × 9.1% ≈ 9.1 元"]
            },
            "steps": ["确定商品适用税率", "计算应缴税额并支付", "支付成功同步海关后放行"],
            "flow": ["确定税率", "计算税额", "完成缴纳", "海关放行"],
            "note": { "tone": "warning", "text": "税率随政策调整，以**海关最新公告**为准。" }
          }
        }
      ]
    }
  ]
}
```
