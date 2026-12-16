"""审批卡按钮文案。

放在独立模块：``core.approval.approval_cards`` 负责流程，``core.approval.permission_text``
负责给 LLM 的文案，两者都要这几个常量，但后者不能反过来导入前者（否则
``tool_gate`` → ``permission_text`` → ``approval_cards`` → ``security`` 成环）。
"""

APPROVE_LABEL = "允许本次会话"
REMEMBER_LABEL = "一直允许（此类操作）"
REJECT_LABEL = "拒绝"
ABORT_LABEL = "终止任务"
