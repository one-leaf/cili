"""提问答案的纯文本格式化（纯叶子：只用标准库，不读会话）。"""

from __future__ import annotations


def format_question_answers(
    questions: list[dict] | None,
    *,
    answers: list[dict] | None = None,
    text: str | None = None,
) -> str:
    """把结构化答案或自由文本格式化为模型可读文本（``问题 答案``）。

    与旧路径 ``approval_cards.format_structured_answers`` / ``build_other_answer``
    保持同一输出格式，便于模型和前端历史卡一致消费。
    """
    questions = list(questions or [])
    if answers is not None:
        if not questions:
            return "\n".join(
                ", ".join(
                    [*(a.get("selected") or []), str(a.get("custom") or "").strip()]
                ).strip(", ")
                for a in answers
                if isinstance(a, dict)
            ).strip()
        by_id = {str(a.get("id")): a for a in answers if isinstance(a, dict)}
        lines: list[str] = []
        for idx, q in enumerate(questions):
            ans = (
                by_id.get(str(q.get("id") or idx))
                or by_id.get(str(idx))
                or {}
            )
            selected = [str(s) for s in (ans.get("selected") or [])]
            custom = str(ans.get("custom") or "").strip()
            value = ", ".join([*selected, *([custom] if custom else [])])
            lines.append(f"{q.get('question', '')} {value}".strip())
        return "\n".join(lines)

    raw = "" if text is None else str(text)
    if not questions:
        return raw
    parts = [
        f"{q.get('question', '')} {raw}" for q in questions if q.get("question")
    ]
    return "\n".join(parts) if parts else raw


def map_choice_text(questions: list[dict] | None, content: str) -> str:
    """IM 文本答案回映射：单问题时数字 ``1`` → 对应选项 label。

    多问题时编号在每个问题内重新开始，单个数字有歧义，原样透传。
    """
    text = "" if content is None else str(content)
    stripped = text.strip()
    if not stripped.isdigit():
        return text
    questions = list(questions or [])
    if len(questions) != 1:
        return text
    idx = int(stripped) - 1
    options = questions[0].get("options") or []
    if 0 <= idx < len(options):
        return str(options[idx].get("label") or text)
    return text

def format_pending_card(
    card: dict | None,
    *,
    index: int = 1,
    total: int = 1,
) -> str:
    """把待答卡片 DTO 格式化为 IM 串行文本（队首 1/N）。

    纯展示：不读会话、不决定决议；选项按顺序编号，供 IM 入站编号回映射。
    """
    card = card if isinstance(card, dict) else {}
    kind = str(card.get("kind") or "")
    questions = list(card.get("questions") or [])
    if not questions:
        return ""
    title = "🔐 权限确认" if kind == "approval" else "💬 需要你的输入"
    if total and total > 1:
        title += f"（{index} / {total}）"
    lines = ["", "---", "", title, ""]
    single = len(questions) == 1
    for qi, q in enumerate(questions, start=1):
        if not isinstance(q, dict):
            continue
        header = str(q.get("header") or "").strip()
        if header:
            lines.append(f"**{header}**")
        text = str(q.get("question") or "").strip()
        if text:
            lines.append(text if single else f"**{qi}. {text}**")
        for oi, opt in enumerate(q.get("options") or [], start=1):
            if not isinstance(opt, dict):
                continue
            label = str(opt.get("label") or "")
            desc = str(opt.get("description") or "")
            lines.append(f"{oi}. {label} — {desc}" if desc else f"{oi}. {label}")
        lines.append("")
    if single:
        lines.append("_回复序号即可（如 `1`），也可直接输入其他内容。_")
    else:
        lines.append("_请按 `问题序号: 选项序号` 回复（如 `1: 2`），也可直接输入其他内容。_")
    return "\n".join(lines) + "\n"
