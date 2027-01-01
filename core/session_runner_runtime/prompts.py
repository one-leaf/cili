"""回合循环用到的固定提示词。

从 ``loop`` 拆出：``executor`` 与 ``loop`` 都要用这些字符串，放在独立模块后
两者不再互相 import（``executor ↔ loop`` 环消除）。
"""

from __future__ import annotations

SUBAGENT_WRAPUP_PROMPT = (
    "## Wrap-Up Handoff\n\n"
    "The budget for this run is nearly exhausted. **Do NOT start any new tool calls**; "
    "output a handoff summary directly in your final reply, organized under these fixed headings:\n"
    "1. Completed work and artifact locations\n"
    "2. Unfinished / unverified parts and why\n"
    "3. Key decisions and caveats\n"
    "4. Verification status (checks run / not run)\n"
    "5. Suggested next steps"
)

EXHAUSTION_SUMMARY_PROMPT = (
    "## Budget Exhausted: Wrap-Up Summary\n\n"
    "This run has exhausted its iteration budget and the task loop was forcibly stopped. "
    "Based on the full history above, output a handoff summary. Do NOT call any tools. "
    "Organize it under these fixed headings:\n"
    "1. Completed work and artifact locations\n"
    "2. Unfinished / unverified parts and why\n"
    "3. Key decisions and caveats\n"
    "4. Verification status (checks run / not run)\n"
    "5. Suggested next steps"
)

# Check phase prompt (injected after main execution completes)
CHECK_PROMPT = (
    "## 检查阶段\n\n"
    "执行阶段已完成。现在进入 **检查** 环节，逐项验证任务是否正确完成，"
    "不允许只凭之前的工具结果印象下结论：\n\n"
    "1. 重新阅读上方的「任务目标」和「执行计划」，提炼可验证的验收标准\n"
    "2. 逐项核对执行结果：每一项都要**用工具取证**（运行测试、读取实际文件、"
    "检查输出与配置），不要仅凭记忆\n"
    "3. 如发现遗漏或错误，**立即修复**，并在修复后重新验证该项\n"
    "4. 全部核对完成后，输出最终总结报告，**必须包含**：\n"
    "   - 已逐项验证的内容（附取证来源）\n"
    "   - 未能验证或未验证的项及原因\n"
    "   - 检查过程中修复的问题\n"
    "5. 总结前回顾本次任务：若发现值得跨会话复用的**非显然知识**"
    "（操作经验、关键决策、踩坑教训），用 `memory(action='store', memory_type=..., ...)` 存入"
    "（memory_type 选 skill 或 fact，必填）\n"
)
