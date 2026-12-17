"""权限配置 schema：setting.json → permissions（不放进 system 块）。"""

from __future__ import annotations

import os
from dataclasses import dataclass, field

# ── 工作区权限预设 ─────────────────────────────────────────────────────
# 预设只描述「策略字段」；additional_directories 与运行时参数（judge 其余字段、
# approval、rules_hot_reload）不随预设走。界面与 API 只暴露命名预设，
# custom 由高级字段改出时保存完整 policy（与预设同结构）。
PRESET_NAMES = ("off", "standard", "strict")

PRESETS: dict[str, dict] = {
    "off": {
        "enabled": False,
        "default_mode": "ai",
        "outside": {"read": "allow", "write": "ask", "delete": "ask", "navigate": "allow"},
        "readonly_bypass": True,
        "judge_enabled": True,
    },
    "standard": {
        "enabled": True,
        "default_mode": "ai",
        "outside": {"read": "allow", "write": "ai", "delete": "ai", "navigate": "allow"},
        "readonly_bypass": True,
        "judge_enabled": True,
    },
    "strict": {
        "enabled": True,
        "default_mode": "ask",
        "outside": {"read": "ask", "write": "ask", "delete": "ask", "navigate": "ask"},
        "readonly_bypass": True,
        "judge_enabled": False,
    },
}

# 预设的界面说明（任务语言，不出现 allow/ai/ask 等引擎枚举词）
PRESET_META: tuple[dict, ...] = (
    {
        "name": "off",
        "label": "关闭权限",
        "description": "不询问、不拦截（青少年模式与内置硬性保护仍生效）",
    },
    {
        "name": "standard",
        "label": "标准（推荐）",
        "description": "工作区内的读写直接执行；工作区外写入/删除、未知命令由 AI 先判断：判定不通过时会弹出审批卡由你确认（凭据外泄等硬性禁止直接拒绝）",
    },
    {
        "name": "strict",
        "label": "严格",
        "description": "未知命令、工作区外的读写删改、非常规网页访问都先询问你；只读查看仍然直接放行",
    },
)


def _as_bool(value, default: bool) -> bool:
    """宽松布尔解析：字符串 "false"/"0"/"no"/"off" 视为 False。"""
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, str):
        text = value.strip().lower()
        if text in ("false", "0", "no", "off", ""):
            return False
        if text in ("true", "1", "yes", "on"):
            return True
    return bool(value)


def _as_int(value, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def get_permission_config(config) -> "PermissionConfig":
    """从运行时 Config 取顶层权限配置；缺省/测试替身场景回退默认值。"""
    permissions = getattr(config, "permissions", None)
    if isinstance(permissions, PermissionConfig):
        return permissions
    return PermissionConfig()


@dataclass
class OutsideConfig:
    """工作区外访问策略（权限配置的 outside 子块）。"""

    read: str = "allow"      # allow | ai | ask | deny
    write: str = "ask"       # allow | ai | ask | deny
    delete: str = "ask"      # allow | ai | ask | deny
    navigate: str = "ai"     # allow | ai | ask | deny

    _CHOICES = ("allow", "ai", "ask", "deny")

    @classmethod
    def _choice(cls, data: dict, key: str, default: str) -> str:
        value = str(data.get(key, default))
        return value if value in cls._CHOICES else default

    @classmethod
    def from_dict(cls, data: dict) -> "OutsideConfig":
        data = data if isinstance(data, dict) else {}
        return cls(
            read=cls._choice(data, "read", "allow"),
            write=cls._choice(data, "write", "ask"),
            delete=cls._choice(data, "delete", "ask"),
            navigate=cls._choice(data, "navigate", "ai"),
        )

    def to_dict(self) -> dict:
        return {
            "read": self.read,
            "write": self.write,
            "delete": self.delete,
            "navigate": self.navigate,
        }


@dataclass
class JudgeConfig:
    """AI 判定器参数（权限配置的 judge 子块，设计 §7.3）。"""

    enabled: bool = True
    timeout_seconds: int = 60
    on_error: str = "deny"  # ask | deny
    max_consecutive_failures: int = 3
    model: str = ""               # 判定模型引用；空 = 使用 lite 角色
    two_stage: bool = True
    stage1_threshold: int = 25    # t1：stage 1 超过则进入 stage 2
    block_threshold: int = 35     # t2：最终 severity 超过则 block
    max_transcript_chars: int = 40000
    project_instructions: bool = True
    git_status: bool = True

    @classmethod
    def from_dict(cls, data: dict) -> "JudgeConfig":
        data = data if isinstance(data, dict) else {}
        on_error = str(data.get("on_error", "deny"))
        if on_error not in ("ask", "deny"):
            on_error = "deny"
        t1 = _as_int(data.get("stage1_threshold"), 25)
        t2 = _as_int(data.get("block_threshold"), 35)
        if not (0 <= t1 <= t2 <= 100):
            t1, t2 = 25, 35
        max_chars = _as_int(data.get("max_transcript_chars"), 40000)
        if max_chars <= 0:
            max_chars = 40000
        return cls(
            enabled=_as_bool(data.get("enabled"), True),
            timeout_seconds=max(5, _as_int(data.get("timeout_seconds"), 60)),
            on_error=on_error,
            max_consecutive_failures=max(1, _as_int(data.get("max_consecutive_failures"), 3)),
            model=str(data.get("model") or ""),
            two_stage=_as_bool(data.get("two_stage"), True),
            stage1_threshold=t1,
            block_threshold=t2,
            max_transcript_chars=max_chars,
            project_instructions=_as_bool(data.get("project_instructions"), True),
            git_status=_as_bool(data.get("git_status"), True),
        )

    def to_dict(self) -> dict:
        return {
            "enabled": self.enabled,
            "timeout_seconds": self.timeout_seconds,
            "on_error": self.on_error,
            "max_consecutive_failures": self.max_consecutive_failures,
            "model": self.model,
            "two_stage": self.two_stage,
            "stage1_threshold": self.stage1_threshold,
            "block_threshold": self.block_threshold,
            "max_transcript_chars": self.max_transcript_chars,
            "project_instructions": self.project_instructions,
            "git_status": self.git_status,
        }


@dataclass
class ApprovalConfig:
    """审批卡生命周期参数（权限配置的 approval 子块）。

    - ``timeout_seconds``：卡片存活时长；0 = 不自动过期（兼容/调试）。
    - ``auto_resume``：超时后是否自动恢复循环。``web`` 只对 Web 恢复；
      ``all`` 对有服务端推送通道的接口（Web）恢复；``none`` 一律只结算。
      IM 无入站消息时送不出去，因此不参与自动恢复。
    """

    timeout_seconds: int = 300
    auto_resume: str = "web"  # web | all | none

    _AUTO_RESUME = ("web", "all", "none")
    _MIN_TIMEOUT = 30
    _MAX_TIMEOUT = 86400

    @classmethod
    def from_dict(cls, data: dict) -> "ApprovalConfig":
        data = data if isinstance(data, dict) else {}
        timeout = _as_int(data.get("timeout_seconds"), 300)
        if timeout < 0:
            timeout = 300
        if timeout > 0:
            timeout = max(cls._MIN_TIMEOUT, min(cls._MAX_TIMEOUT, timeout))
        auto_resume = str(data.get("auto_resume", "web"))
        if auto_resume not in cls._AUTO_RESUME:
            auto_resume = "web"
        return cls(timeout_seconds=timeout, auto_resume=auto_resume)

    def to_dict(self) -> dict:
        return {
            "timeout_seconds": self.timeout_seconds,
            "auto_resume": self.auto_resume,
        }


@dataclass
class PermissionConfig:
    """顶层权限配置：``setting.json → permissions``（不放进 system 块）。

    默认值：外部读取允许、外部写/删询问、未命中规则的命令交 AI 判定（判定器
    关闭时转人工）、只读白名单开启。工作区内的写/删仍由安全区直接放行。
    完整设计见 workspace/default/permission-settings-plan-2026-10-26.md。
    """

    enabled: bool = True
    default_mode: str = "ai"  # allow | ai | ask
    readonly_bypass: bool = True
    outside: OutsideConfig = field(default_factory=OutsideConfig)
    rules_hot_reload: bool = True
    default_preset: str = "standard"  # 新建/无 permission.json 工作区的默认预设
    additional_directories: list[str] = field(default_factory=list)
    judge: JudgeConfig = field(default_factory=JudgeConfig)
    approval: ApprovalConfig = field(default_factory=ApprovalConfig)

    @classmethod
    def from_dict(cls, data: dict) -> "PermissionConfig":
        data = data if isinstance(data, dict) else {}
        mode = str(data.get("default_mode", "ai"))
        if mode not in ("allow", "ai", "ask"):
            mode = "ai"
        default_preset = str(data.get("default_preset") or "standard")
        if default_preset not in PRESET_NAMES:
            default_preset = "standard"
        dirs = data.get("additional_directories")
        if isinstance(dirs, str):
            dirs = [dirs]
        if not isinstance(dirs, list):
            dirs = []
        return cls(
            enabled=_as_bool(data.get("enabled"), True),
            default_mode=mode,
            readonly_bypass=_as_bool(data.get("readonly_bypass"), True),
            outside=OutsideConfig.from_dict(data.get("outside") or {}),
            rules_hot_reload=_as_bool(data.get("rules_hot_reload"), True),
            default_preset=default_preset,
            additional_directories=[
                os.path.expanduser(str(d).strip()) for d in dirs if str(d).strip()
            ],
            judge=JudgeConfig.from_dict(data.get("judge") or {}),
            approval=ApprovalConfig.from_dict(data.get("approval") or {}),
        )

    def to_dict(self) -> dict:
        return {
            "enabled": self.enabled,
            "default_mode": self.default_mode,
            "readonly_bypass": self.readonly_bypass,
            "outside": self.outside.to_dict(),
            "rules_hot_reload": self.rules_hot_reload,
            "default_preset": self.default_preset,
            "additional_directories": list(self.additional_directories),
            "judge": self.judge.to_dict(),
            "approval": self.approval.to_dict(),
        }
