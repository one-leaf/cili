"""工作流领域模型：Workflow / WorkflowStep / State。

设计见 workspace/default/workflow-chain-design-2026-11-19.md。

- 工作流与步骤 id 统一用 `secrets.token_hex(4)`（8 位小写十六进制），
  与 workspace / 会话 id 同一算法。
- 步骤 `sources` 落盘存步骤 id；API/工具输入可用位置下标，由
  `resolve_sources` 统一映射。
"""

from __future__ import annotations

import logging
import math
import posixpath
import re
import secrets
from dataclasses import dataclass, field
from datetime import date as _date
from datetime import datetime as _datetime
from typing import Any

from core.time_utils import now_str
from core.workflows.result_contract import validate_output_names

MAX_STEPS = 20
MAX_WORKFLOW_NAME = 50
MAX_WORKFLOW_DESC = 2000
MAX_STEP_NAME = 60
MAX_REQ = 8000
MAX_WORKFLOW_INPUTS = 20
MAX_INPUT_VALUE = 4000
MAX_INPUT_TITLE = 60
MAX_INPUT_DESC = 500
MAX_INPUT_ENUM = 50
MAX_INPUT_ENUM_LEN = 200
# 工作流 inputs 使用 JSON Schema 表单子集（对齐 MCP elicitation 的字段类型）：
#   string（format: textarea/password/date/date-time，或 enum 下拉）、
#   array（items.enum 多选）、boolean、integer、number；required 为顶层 key 数组。
# password 字段为敏感输入：落盘/公告/summary 显示掩码，真实值只存 runtime secrets.json。
INPUT_SCHEMA_TYPES = {"string", "integer", "number", "boolean", "array"}
STRING_FORMATS = {"textarea", "password", "secret", "date", "date-time"}
SECRET_MASK = "***"
MIN_SENSITIVE_LEN = 4
SENSITIVE_FORMATS = frozenset({"password", "secret"})
# 未显式声明 format 时按字段名/标题兜底识别密码类敏感输入（模型写的 schema 常漏标）
_SECRET_KEY_WORDS = {"password", "passwd", "pwd", "secret", "token",
                     "credential", "credentials"}
_SECRET_KEY_PREFIX_WORDS = {"api", "secret", "access", "private"}
_SECRET_TITLE_WORDS = ("密码", "口令", "密钥", "令牌")
# 账号/用户名类字段：仅当同一工作流存在 password 类字段时自动成对标 secret
_ACCOUNT_KEY_WORDS = {"account", "username", "user", "login", "uid"}
_ACCOUNT_TITLE_WORDS = ("账号", "帐号", "用户名", "登录名")
_PROPERTY_KEYS = {"type", "title", "description", "default", "enum", "format", "items"}
_ITEMS_KEYS = {"type", "enum"}
_INPUT_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_DATETIME_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}(:\d{2})?(Z|[+-]\d{2}:\d{2})?$")

WORKFLOW_STATUSES = {"idle", "running", "completed", "failed", "stopped", "interrupted"}
WORKFLOW_OUTCOMES = {"", "done", "blocked", "failed", "stopped", "partial", "interrupted"}
STEP_STATUSES = {
    "pending", "running", "done", "blocked", "failed", "stopped", "interrupted",
}

_ID_RE = re.compile(r"^[0-9a-f]{8}$")
# 未解析的占位符（{run_id}、<YYYY-MM-DD> 等）无法做存在性检查。
_PLACEHOLDER_RE = re.compile(r"\{[^{}]*\}|<[^<>]*>")

logger = logging.getLogger(__name__)


class WorkflowValidationError(ValueError):
    """工作流定义非法。"""


def new_short_id() -> str:
    """8 位小写十六进制 id（与 workspace / 会话 id 同算法）。"""
    return secrets.token_hex(4)


def is_short_id(value: Any) -> bool:
    return isinstance(value, str) and bool(_ID_RE.match(value))


def _text(value: Any, *, field_name: str, max_len: int, required: bool) -> str:
    text = str(value or "").strip()
    if required and not text:
        raise WorkflowValidationError(f"{field_name}不能为空")
    if len(text) > max_len:
        raise WorkflowValidationError(f"{field_name}不能超过 {max_len} 字")
    return text


EXECUTOR_ROLES = {"script", "worker", "lite"}
DEFAULT_STEP_TIMEOUT_SECONDS = 900
MIN_STEP_TIMEOUT_SECONDS = 5
MAX_STEP_TIMEOUT_SECONDS = 14400
WORKFLOW_VERSION = 3


def _is_concrete_path(value: str) -> bool:
    """reads 只接受具体路径：排除未解析占位符。"""
    path = posixpath.normpath(value.replace("\\", "/").strip())
    return not _PLACEHOLDER_RE.search(path)


def _str_list(value: Any, *, field_name: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise WorkflowValidationError(f"{field_name} 必须是数组")
    out: list[str] = []
    for item in value:
        text = str(item or "").strip()
        if not text:
            continue
        if not _is_concrete_path(text):
            logger.info("[workflows] 忽略 %s 中的非具体路径：%s", field_name, text)
            continue
        if len(text) > 500:
            raise WorkflowValidationError(f"{field_name} 单项不能超过 500 字")
        out.append(text)
    if len(out) > 20:
        raise WorkflowValidationError(f"{field_name} 最多 20 项")
    return out


@dataclass
class WorkflowStep:
    id: str
    name: str
    requirement: str
    sources: list[str] = field(default_factory=list)
    executor: str = "script"
    reads: list[str] = field(default_factory=list)
    outputs: list[str] = field(default_factory=list)
    timeout_seconds: int = DEFAULT_STEP_TIMEOUT_SECONDS

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "requirement": self.requirement,
            "sources": list(self.sources),
            "executor": self.executor,
            "reads": list(self.reads),
            "outputs": list(self.outputs),
            "timeout_seconds": self.timeout_seconds,
        }


def _enum_values(raw: Any, *, field_name: str) -> list[str]:
    if not isinstance(raw, list) or not raw:
        raise WorkflowValidationError(f"{field_name} 的 enum 必须是非空数组")
    if len(raw) > MAX_INPUT_ENUM:
        raise WorkflowValidationError(f"{field_name} 的 enum 最多 {MAX_INPUT_ENUM} 项")
    out: list[str] = []
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            raise WorkflowValidationError(f"{field_name} 的 enum 只能是非空字符串")
        text = item.strip()
        if len(text) > MAX_INPUT_ENUM_LEN:
            raise WorkflowValidationError(
                f"{field_name} 的 enum 单项不能超过 {MAX_INPUT_ENUM_LEN} 字")
        if text in out:
            raise WorkflowValidationError(f"{field_name} 的 enum 重复：{text}")
        out.append(text)
    return out


def _check_date_value(value: str, *, field_name: str, with_time: bool) -> None:
    if with_time:
        if not _DATETIME_RE.match(value):
            raise WorkflowValidationError(
                f"{field_name} 必须是 YYYY-MM-DDTHH:MM[:SS] 格式的日期时间")
        try:
            _datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise WorkflowValidationError(f"{field_name} 不是合法日期时间") from exc
        return
    if not _DATE_RE.match(value):
        raise WorkflowValidationError(f"{field_name} 必须是 YYYY-MM-DD 格式的日期")
    try:
        _date.fromisoformat(value)
    except ValueError as exc:
        raise WorkflowValidationError(f"{field_name} 不是合法日期") from exc


def _looks_like_secret_field(key: str, title: str) -> bool:
    """按字段名/标题判断是否密码类敏感输入（仅在未显式声明 format/enum 时使用）。"""
    parts = [p for p in re.split(r"[^a-z0-9]+", key.lower()) if p]
    if parts:
        last = parts[-1]
        if last in _SECRET_KEY_WORDS:
            return True
        if last == "key" and len(parts) >= 2 and parts[-2] in _SECRET_KEY_PREFIX_WORDS:
            return True
    if any(word in title for word in _SECRET_TITLE_WORDS):
        return True
    for word in re.split(r"[^a-z0-9]+", f"{key} {title}".lower()):
        if word in ("password", "passwd", "pwd"):
            return True
    return False


def _looks_like_account_field(key: str, title: str) -> bool:
    """按字段名/标题判断是否账号/用户名字段（与 password 同时存在时成对保护）。"""
    parts = [p for p in re.split(r"[^a-z0-9]+", key.lower()) if p]
    if any(part in _ACCOUNT_KEY_WORDS for part in parts):
        return True
    if title and any(word in title for word in _ACCOUNT_TITLE_WORDS):
        return True
    return False


def _raw_is_password_prop(key: str, raw: Any) -> bool:
    """原始 schema 判定：该 string 字段是否 password 类（用于账号配对检测）。"""
    if not isinstance(raw, dict) or raw.get("type") != "string":
        return False
    fmt = raw.get("format")
    if fmt in SENSITIVE_FORMATS:
        return True
    if fmt is None and raw.get("enum") is None:
        title = raw.get("title")
        title_text = str(title or "").strip()
        return _looks_like_secret_field(key, title_text)
    return False


def _parse_input_property(key: str, raw: Any, *, account_pair: bool = False) -> dict[str, Any]:
    field_name = f"输入项 {key}"
    if not isinstance(raw, dict):
        raise WorkflowValidationError(f"{field_name} 必须是对象")
    unknown = sorted(set(raw) - _PROPERTY_KEYS)
    if unknown:
        raise WorkflowValidationError(
            f"{field_name} 含不支持的字段：{'、'.join(unknown)}"
            "（仅支持 type/title/description/default/enum/format/items）")
    ptype = raw.get("type")
    if ptype not in INPUT_SCHEMA_TYPES:
        raise WorkflowValidationError(
            f"{field_name} 的 type 必须是 {'/'.join(sorted(INPUT_SCHEMA_TYPES))}")
    out: dict[str, Any] = {"type": ptype}
    title = _text(raw.get("title"), field_name=f"{field_name} 的标题",
                  max_len=MAX_INPUT_TITLE, required=False)
    if title:
        out["title"] = title
    description = _text(raw.get("description"), field_name=f"{field_name} 的说明",
                        max_len=MAX_INPUT_DESC, required=False)
    if description:
        out["description"] = description
    default = raw.get("default")

    if ptype == "string":
        fmt = raw.get("format")
        enum_raw = raw.get("enum")
        # 未显式声明 format/enum 的敏感字段自动识别（兼容模型漏标）：
        # password 类优先；账号类仅在同工作流存在 password 字段时成对保护
        if fmt is None and enum_raw is None:
            if _looks_like_secret_field(key, title):
                fmt = "password"
            elif account_pair and _looks_like_account_field(key, title):
                fmt = "secret"
        if fmt is not None:
            if fmt not in STRING_FORMATS:
                raise WorkflowValidationError(
                    f"{field_name} 的 format 必须是 {'/'.join(sorted(STRING_FORMATS))}")
            out["format"] = fmt
        if enum_raw is not None:
            if fmt is not None:
                raise WorkflowValidationError(f"{field_name} 不能同时声明 enum 和 format")
            out["enum"] = _enum_values(enum_raw, field_name=field_name)
        if raw.get("items") is not None:
            raise WorkflowValidationError(f"{field_name} 是 string，不支持 items")
        if default is not None:
            if fmt in SENSITIVE_FORMATS:
                raise WorkflowValidationError(
                    f"{field_name} 是敏感字段（密码/账号），不能声明 default"
                    "（默认值会以明文写入工作流定义）")
            if not isinstance(default, str):
                raise WorkflowValidationError(f"{field_name} 的 default 必须是字符串")
            if len(default) > MAX_INPUT_VALUE:
                raise WorkflowValidationError(
                    f"{field_name} 的 default 不能超过 {MAX_INPUT_VALUE} 字")
            if "enum" in out and default not in out["enum"]:
                raise WorkflowValidationError(f"{field_name} 的 default 不在 enum 中")
            if fmt == "date":
                _check_date_value(default, field_name=f"{field_name} 的 default",
                                  with_time=False)
            elif fmt == "date-time":
                _check_date_value(default, field_name=f"{field_name} 的 default",
                                  with_time=True)
            out["default"] = default
        return out

    if ptype == "array":
        if raw.get("format") is not None or raw.get("enum") is not None:
            raise WorkflowValidationError(f"{field_name} 是数组，选项请写在 items.enum")
        items = raw.get("items")
        if not isinstance(items, dict):
            raise WorkflowValidationError(f"{field_name} 必须有 items 且声明 enum")
        unknown_items = sorted(set(items) - _ITEMS_KEYS)
        if unknown_items:
            raise WorkflowValidationError(
                f"{field_name} 的 items 含不支持的字段：{'、'.join(unknown_items)}")
        if items.get("type") != "string":
            raise WorkflowValidationError(f"{field_name} 的 items.type 必须是 string")
        out["items"] = {
            "type": "string",
            "enum": _enum_values(items.get("enum"), field_name=field_name),
        }
        if default is not None:
            if not isinstance(default, list):
                raise WorkflowValidationError(f"{field_name} 的 default 必须是数组")
            values: list[str] = []
            for item in default:
                if not isinstance(item, str) or item not in out["items"]["enum"]:
                    raise WorkflowValidationError(
                        f"{field_name} 的 default 含不在 enum 中的值：{item!r}")
                if item in values:
                    raise WorkflowValidationError(f"{field_name} 的 default 有重复值：{item}")
                values.append(item)
            if values:
                out["default"] = values
        return out

    if raw.get("format") is not None or raw.get("enum") is not None or raw.get("items") is not None:
        raise WorkflowValidationError(f"{field_name}（{ptype}）不支持 format/enum/items")
    if default is not None:
        if ptype == "boolean":
            if not isinstance(default, bool):
                raise WorkflowValidationError(f"{field_name} 的 default 必须是布尔值")
        elif ptype == "integer":
            if isinstance(default, bool) or not isinstance(default, int):
                raise WorkflowValidationError(f"{field_name} 的 default 必须是整数")
        else:  # number
            if isinstance(default, bool) or not isinstance(default, (int, float)):
                raise WorkflowValidationError(f"{field_name} 的 default 必须是数字")
            try:
                finite = math.isfinite(float(default))
            except OverflowError:
                finite = False
            if not finite:
                raise WorkflowValidationError(f"{field_name} 的 default 必须是有限数字")
        out["default"] = default
    return out


def _parse_inputs(value: Any) -> dict[str, Any]:
    """归一化 inputs：JSON Schema 表单定义（旧数组格式不再支持）。"""
    if value is None or value == {} or value == []:
        return {}
    if not isinstance(value, dict):
        raise WorkflowValidationError(
            "inputs 必须是 JSON Schema 对象（type=object，含 properties/required）；"
            "旧的输入项数组格式已不再支持，请删除后重建工作流")
    unknown = sorted(set(value) - {"type", "properties", "required"})
    if unknown:
        raise WorkflowValidationError(
            f"inputs 含不支持的字段：{'、'.join(unknown)}（仅支持 type/properties/required）")
    if value.get("type") != "object":
        raise WorkflowValidationError("inputs 的 type 必须是 object")
    raw_props = value.get("properties")
    if raw_props is None:
        raw_props = {}
    if not isinstance(raw_props, dict):
        raise WorkflowValidationError("inputs.properties 必须是对象")
    if len(raw_props) > MAX_WORKFLOW_INPUTS:
        raise WorkflowValidationError(f"输入项最多 {MAX_WORKFLOW_INPUTS} 个")
    properties: dict[str, Any] = {}
    account_pair = any(_raw_is_password_prop(k, v) for k, v in raw_props.items()
                       if isinstance(k, str))
    for key, raw in raw_props.items():
        if not isinstance(key, str) or not _INPUT_KEY_RE.match(key) or len(key) > 40:
            raise WorkflowValidationError(
                f"输入项 key 非法：{key!r}（字母/下划线开头，仅字母数字下划线，≤40 字）")
        properties[key] = _parse_input_property(key, raw, account_pair=account_pair)
    raw_required = value.get("required")
    if raw_required is None:
        raw_required = []
    if not isinstance(raw_required, list):
        raise WorkflowValidationError("inputs.required 必须是数组")
    required: list[str] = []
    for item in raw_required:
        if not isinstance(item, str) or item not in properties:
            raise WorkflowValidationError(f"required 引用了未声明的输入项：{item!r}")
        if item in required:
            raise WorkflowValidationError(f"required 重复：{item}")
        required.append(item)
    schema: dict[str, Any] = {"type": "object", "properties": properties}
    if required:
        schema["required"] = required
    return schema


def _field_kind(prop: dict[str, Any]) -> str:
    ptype = prop.get("type")
    if ptype == "string":
        fmt = prop.get("format")
        if fmt == "textarea":
            return "textarea"
        if fmt in SENSITIVE_FORMATS:
            return "password"
        if fmt == "date":
            return "date"
        if fmt == "date-time":
            return "datetime"
        if prop.get("enum"):
            return "select"
        return "text"
    return {"array": "multi", "boolean": "boolean",
            "integer": "integer", "number": "number"}.get(str(ptype), "text")


def input_fields(schema: dict[str, Any] | None) -> list[dict[str, Any]]:
    """把 JSON Schema 展开成渲染/提示用的字段列表。"""
    if not isinstance(schema, dict):
        return []
    props = schema.get("properties")
    if not isinstance(props, dict):
        return []
    required = set(schema.get("required") or [])
    out: list[dict[str, Any]] = []
    for key, prop in props.items():
        if not isinstance(prop, dict):
            continue
        options = prop.get("enum")
        if options is None and isinstance(prop.get("items"), dict):
            options = prop["items"].get("enum")
        kind = _field_kind(prop)
        out.append({
            "key": key,
            "label": prop.get("title") or key,
            "kind": kind,
            "secret": kind == "password" or prop.get("format") in SENSITIVE_FORMATS,
            "required": key in required,
            "description": prop.get("description") or "",
            "default": prop.get("default"),
            "enum": list(options or []),
        })
    return out


def format_input_value(value: Any) -> str:
    """运行参数写入提示词/inputs.md 的可读文本。"""
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, list):
        return "、".join(str(item) for item in value)
    return str(value)


def sensitive_keys(workflow: "Workflow") -> set[str]:
    """运行输入中的敏感字段 key（format=password/secret，含自动识别）。"""
    props = workflow.inputs.get("properties") if isinstance(workflow.inputs, dict) else None
    if not isinstance(props, dict):
        return set()
    return {
        key for key, prop in props.items()
        if isinstance(prop, dict)
        and (prop.get("format") in SENSITIVE_FORMATS
             or _field_kind(prop) == "password")
    }


def split_secret_inputs(workflow: "Workflow",
                        values: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """按 inputs schema 拆分运行参数：敏感字段进 secrets，可见值替换为掩码。"""
    secret_keys = sensitive_keys(workflow)
    visible: dict[str, Any] = {}
    secrets_out: dict[str, Any] = {}
    for key, value in (values or {}).items():
        if key in secret_keys:
            visible[key] = SECRET_MASK
            secrets_out[key] = value
        else:
            visible[key] = value
    return visible, secrets_out


def merge_run_inputs(workflow: "Workflow", visible: dict[str, Any] | None,
                     secrets_map: dict[str, Any] | None) -> dict[str, Any]:
    """把可见运行参数与 secrets.json 中的真实敏感值合并成执行期参数。"""
    merged = dict(visible or {})
    secrets_map = secrets_map or {}
    secret_keys = sensitive_keys(workflow)
    for key in secret_keys:
        if key in secrets_map:
            merged[key] = secrets_map[key]
    return merged


class WorkflowInputRequiredError(WorkflowValidationError):
    """缺少必填运行参数；missing 为可机读的输入项描述。"""

    def __init__(self, missing: list[dict[str, Any]]):
        self.missing = missing
        labels = "、".join(str(item.get("label") or item.get("key")) for item in missing)
        super().__init__("缺少必填运行参数：" + labels)


def _is_empty_input(value: Any) -> bool:
    return value is None or value == [] or (isinstance(value, str) and not value.strip())


def _normalize_input_value(field: dict[str, Any], prop: dict[str, Any], raw: Any) -> Any:
    label = f"输入项「{field['label']}」"
    ptype = prop["type"]
    if ptype == "string":
        if isinstance(raw, bool) or not isinstance(raw, (str, int, float)):
            raise WorkflowValidationError(f"{label}必须是文本")
        text = str(raw).strip()
        if len(text) > MAX_INPUT_VALUE:
            raise WorkflowValidationError(f"{label}不能超过 {MAX_INPUT_VALUE} 字")
        if prop.get("format") in SENSITIVE_FORMATS:
            if text == SECRET_MASK:
                raise WorkflowValidationError(f"{label}不能提交掩码占位（***）")
            if len(text) < MIN_SENSITIVE_LEN:
                raise WorkflowValidationError(
                    f"{label}至少需要 {MIN_SENSITIVE_LEN} 个字符")
        if "enum" in prop and text not in prop["enum"]:
            raise WorkflowValidationError(f"{label}必须是以下之一：{'、'.join(prop['enum'])}")
        if prop.get("format") == "date":
            _check_date_value(text, field_name=label, with_time=False)
        elif prop.get("format") == "date-time":
            _check_date_value(text, field_name=label, with_time=True)
        return text
    if ptype == "array":
        if not isinstance(raw, list):
            raise WorkflowValidationError(f"{label}必须是数组")
        options = prop["items"]["enum"]
        values: list[str] = []
        for item in raw:
            if not isinstance(item, str) or item not in options:
                raise WorkflowValidationError(f"{label}含有无效选项：{item!r}")
            if item in values:
                raise WorkflowValidationError(f"{label}有重复选项：{item}")
            values.append(item)
        return values
    if ptype == "boolean":
        if isinstance(raw, bool):
            return raw
        if isinstance(raw, str):
            text = raw.strip().lower()
            if text in ("true", "1", "是"):
                return True
            if text in ("false", "0", "否"):
                return False
        raise WorkflowValidationError(f"{label}必须是布尔值")
    if ptype == "integer":
        if isinstance(raw, bool):
            raise WorkflowValidationError(f"{label}必须是整数")
        if isinstance(raw, int):
            return raw
        if isinstance(raw, float) and raw.is_integer():
            return int(raw)
        if isinstance(raw, str):
            try:
                return int(raw.strip())
            except ValueError:
                pass
        raise WorkflowValidationError(f"{label}必须是整数")
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        if isinstance(raw, str):
            try:
                raw = float(raw.strip())
            except ValueError:
                raise WorkflowValidationError(f"{label}必须是数字") from None
        else:
            raise WorkflowValidationError(f"{label}必须是数字")
    try:
        finite = math.isfinite(float(raw))
    except OverflowError:
        finite = False
    if not finite:
        raise WorkflowValidationError(f"{label}必须是有限数字")
    return int(raw) if float(raw).is_integer() else float(raw)


def validate_run_inputs(workflow: "Workflow", raw: Any) -> dict[str, Any]:
    """按 inputs 的 JSON Schema 校验并归一化一次运行参数；未声明的 key 忽略。"""
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise WorkflowValidationError("inputs 必须是对象")
    values: dict[str, Any] = {}
    missing: list[dict[str, Any]] = []
    props = workflow.inputs.get("properties") if isinstance(workflow.inputs, dict) else {}
    for spec in input_fields(workflow.inputs):
        prop = props.get(spec["key"]) if isinstance(props, dict) else None
        if not isinstance(prop, dict):
            continue
        value = raw.get(spec["key"])
        if _is_empty_input(value):
            if spec["required"]:
                missing.append(spec)
            continue
        values[spec["key"]] = _normalize_input_value(spec, prop, value)
    if missing:
        raise WorkflowInputRequiredError(missing)
    return values


def merge_form_input_values(
    workflow: "Workflow",
    existing_secrets: dict[str, Any] | None,
    inputs: dict[str, Any] | None,
    clear_secrets: list[str] | None = None,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """合并一次运行表单提交，返回 ``(visible_inputs, merged_secrets, effective_inputs)``。

    语义：敏感字段留空/缺省=沿用已保存值，非空=覆盖，``clear_secrets``=删除；
    同一敏感 key 同时给新值与清除视为校验错误；合并后必填敏感值缺失抛
    :class:`WorkflowInputRequiredError`。不写盘，由调用方在静态门通过后原子保存。
    """
    if inputs is None:
        inputs = {}
    if not isinstance(inputs, dict):
        raise WorkflowValidationError("inputs 必须是对象")
    if clear_secrets is None:
        clears: list[str] = []
    elif isinstance(clear_secrets, list):
        clears = []
        for item in clear_secrets:
            if not isinstance(item, str) or not item.strip():
                raise WorkflowValidationError("clear_secrets 只能是非空字符串数组")
            if item not in clears:
                clears.append(item)
    else:
        raise WorkflowValidationError("clear_secrets 必须是数组")
    props = workflow.inputs.get("properties") if isinstance(workflow.inputs, dict) else None
    props = props if isinstance(props, dict) else {}
    secret_keys = sensitive_keys(workflow)
    for key in clears:
        if key not in secret_keys:
            raise WorkflowValidationError(f"clear_secrets 只能清除敏感输入项：{key!r}")
    clear_set = set(clears)
    existing = {
        str(key): value for key, value in (existing_secrets or {}).items()
        if str(key) in secret_keys
        and isinstance(value, str)
        and len(value) >= MIN_SENSITIVE_LEN
        and value != SECRET_MASK
    }
    visible: dict[str, Any] = {}
    merged: dict[str, Any] = dict(existing)
    effective: dict[str, Any] = {}
    missing: list[dict[str, Any]] = []
    for spec in input_fields(workflow.inputs):
        key = spec["key"]
        prop = props.get(key)
        if not isinstance(prop, dict):
            continue
        is_secret = key in secret_keys
        raw_value = inputs.get(key)
        if not _is_empty_input(raw_value):
            if is_secret and key in clear_set:
                raise WorkflowValidationError(
                    f"输入项「{spec['label']}」不能同时提交新值与清除请求")
            value = _normalize_input_value(spec, prop, raw_value)
            effective[key] = value
            if is_secret:
                visible[key] = SECRET_MASK
                merged[key] = value
            else:
                visible[key] = value
        elif is_secret:
            if key in clear_set:
                merged.pop(key, None)
                if spec["required"]:
                    missing.append(spec)
                continue
            if key in existing:
                effective[key] = existing[key]
                visible[key] = SECRET_MASK
            elif spec["required"]:
                missing.append(spec)
        elif spec["required"]:
            missing.append(spec)
    if missing:
        raise WorkflowInputRequiredError(missing)
    return visible, merged, effective


@dataclass
class Workflow:
    id: str
    name: str
    description: str = ""
    inputs: dict[str, Any] = field(default_factory=dict)
    steps: list[WorkflowStep] = field(default_factory=list)
    created_at: str = ""
    updated_at: str = ""
    version: int = WORKFLOW_VERSION
    # 侧栏隐藏（与会话 hidden 同一语义）；更新工作流时未携带该字段则沿用原值
    hidden: bool = False
    # 创建者归属（与会话 owner 同一模型：node_id/name + user_id/label）
    owner: dict[str, str] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, data: dict[str, Any], *, workflow_id: str | None = None) -> "Workflow":
        if not isinstance(data, dict):
            raise WorkflowValidationError("工作流必须是对象")
        if data.get("version") != WORKFLOW_VERSION:
            raise WorkflowValidationError(
                "旧版工作流定义已停止支持（需要 version: 3），请删除后重建")
        raw_steps = data.get("steps")
        if not isinstance(raw_steps, list):
            raise WorkflowValidationError("steps 必须是数组")
        if len(raw_steps) > MAX_STEPS:
            # 0 步是「新建工作流」产生的空草稿，对话里补齐步骤后才能运行。
            raise WorkflowValidationError(f"步骤数量不能超过 {MAX_STEPS}")

        name = _text(data.get("name"), field_name="工作流名称", max_len=MAX_WORKFLOW_NAME,
                     required=True)
        description = _text(data.get("description"), field_name="工作流描述",
                            max_len=MAX_WORKFLOW_DESC, required=False)
        inputs = _parse_inputs(data.get("inputs"))

        # 第一遍：归一化 id / 文本，先不解析 sources
        pending: list[tuple[WorkflowStep, list[Any]]] = []
        seen: set[str] = set()
        for item in raw_steps:
            if not isinstance(item, dict):
                raise WorkflowValidationError("步骤必须是对象")
            sid = str(item.get("id") or "").strip()
            if not sid:
                sid = new_short_id()
            if not is_short_id(sid):
                raise WorkflowValidationError(f"步骤 id 非法：{sid!r}（应为 8 位十六进制）")
            if sid in seen:
                raise WorkflowValidationError(f"步骤 id 重复：{sid}")
            seen.add(sid)
            raw_sources = item.get("sources")
            if raw_sources is None:
                raw_sources = []
            if not isinstance(raw_sources, list):
                raise WorkflowValidationError(f"步骤 {sid} 的 sources 必须是数组")
            executor = str(item.get("executor") or "script").strip().lower()
            if executor not in EXECUTOR_ROLES:
                raise WorkflowValidationError(
                    f"步骤 {sid} 的 executor 必须是 script / worker / lite")
            try:
                outputs = validate_output_names(
                    item.get("outputs"), field_name=f"步骤 {sid} 的 outputs")
            except ValueError as exc:
                raise WorkflowValidationError(str(exc)) from exc
            raw_timeout = item.get("timeout_seconds")
            if raw_timeout is None:
                timeout = DEFAULT_STEP_TIMEOUT_SECONDS
            else:
                if isinstance(raw_timeout, bool) or not isinstance(raw_timeout, int):
                    raise WorkflowValidationError(
                        f"步骤 {sid} 的 timeout_seconds 必须是整数")
                if not (MIN_STEP_TIMEOUT_SECONDS <= raw_timeout <= MAX_STEP_TIMEOUT_SECONDS):
                    raise WorkflowValidationError(
                        f"步骤 {sid} 的 timeout_seconds 必须在 "
                        f"{MIN_STEP_TIMEOUT_SECONDS}–{MAX_STEP_TIMEOUT_SECONDS} 秒之间")
                timeout = raw_timeout
            pending.append((
                WorkflowStep(
                    id=sid,
                    name=_text(item.get("name"), field_name="步骤名称",
                               max_len=MAX_STEP_NAME, required=True),
                    requirement=_text(item.get("requirement"), field_name="步骤要求",
                                      max_len=MAX_REQ, required=True),
                    executor=executor,
                    reads=_str_list(item.get("reads"), field_name=f"步骤 {sid} 的 reads"),
                    outputs=outputs,
                    timeout_seconds=timeout,
                ),
                raw_sources,
            ))

        # 第二遍：位置 → id；校验来源必须存在且在本步之前
        id_to_index = {step.id: i for i, (step, _raw) in enumerate(pending)}
        for index, (step, raw_sources) in enumerate(pending):
            resolved: list[str] = []
            for raw in raw_sources:
                if isinstance(raw, bool) or not isinstance(raw, (int, str)):
                    raise WorkflowValidationError(
                        f"步骤「{step.name}」的 sources 只能是用位置下标或步骤 id")
                if isinstance(raw, int):
                    if not (0 <= raw < len(pending)):
                        raise WorkflowValidationError(
                            f"步骤「{step.name}」引用了不存在的位置 {raw}")
                    src_id = pending[raw][0].id
                else:
                    src_id = raw.strip()
                    if src_id not in id_to_index:
                        raise WorkflowValidationError(
                            f"步骤「{step.name}」引用了不存在的步骤 {src_id}")
                src_index = id_to_index[src_id]
                if src_index >= index:
                    raise WorkflowValidationError(
                        f"步骤「{step.name}」的来源必须排在它前面（{src_id} 在后）")
                if src_id in resolved:
                    raise WorkflowValidationError(
                        f"步骤「{step.name}」的来源重复：{src_id}")
                resolved.append(src_id)
            step.sources = resolved

        now = now_str()
        # id 是目录名：显式传入/请求体带来的 id 必须符合短 id；否则重生成。
        # 不校验会让 payload 里的 "../../x" 逃出 .cili/workflows（路径穿越）。
        explicit_id = workflow_id or data.get("id")
        if explicit_id is not None and not is_short_id(explicit_id):
            explicit_id = None
        return cls(
            id=explicit_id or new_short_id(),
            name=name,
            description=description,
            inputs=inputs,
            steps=[step for step, _raw in pending],
            created_at=str(data.get("created_at") or now),
            updated_at=str(data.get("updated_at") or now),
            version=WORKFLOW_VERSION,
            hidden=bool(data.get("hidden", False)),
            owner={
                str(key): str((data.get("owner") or {}).get(key) or "")
                for key in ("owner_node_id", "owner_node_name",
                            "owner_user_id", "owner_user_label")
            } if isinstance(data.get("owner"), dict) else {},
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "inputs": self.inputs,
            "steps": [s.to_dict() for s in self.steps],
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "hidden": self.hidden,
            "owner": dict(self.owner),
        }

    def index_of(self, step_id: str) -> int:
        for i, step in enumerate(self.steps):
            if step.id == step_id:
                return i
        return -1

    def get(self, step_id: str) -> WorkflowStep | None:
        for step in self.steps:
            if step.id == step_id:
                return step
        return None


@dataclass
class StepState:
    """单个步骤的运行状态（v3 精简字段）。"""

    status: str = "pending"
    run_id: str = ""
    run_dir: str = ""
    result_path: str = ""
    session_id: str = ""
    executor: str = ""
    started_at: str = ""
    finished_at: str = ""
    duration_ms: int = 0
    summary: str = ""
    error: str = ""
    blocked_reason: str = ""
    exec_id: str = ""
    outdated: bool = False
    phase: str = ""
    current_tool: str = ""
    iterations: int = 0

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "StepState":
        data = data if isinstance(data, dict) else {}
        status = str(data.get("status") or "pending")
        if status not in STEP_STATUSES:
            status = "pending"
        executor = str(data.get("executor") or "")
        if executor not in EXECUTOR_ROLES:
            executor = ""
        return cls(
            status=status,
            run_id=str(data.get("run_id") or ""),
            run_dir=str(data.get("run_dir") or ""),
            result_path=str(data.get("result_path") or ""),
            session_id=str(data.get("session_id") or ""),
            executor=executor,
            started_at=str(data.get("started_at") or ""),
            finished_at=str(data.get("finished_at") or ""),
            duration_ms=int(data.get("duration_ms") or 0),
            summary=str(data.get("summary") or ""),
            error=str(data.get("error") or ""),
            blocked_reason=str(data.get("blocked_reason") or ""),
            exec_id=str(data.get("exec_id") or ""),
            outdated=bool(data.get("outdated", False)),
            phase=str(data.get("phase") or ""),
            current_tool=str(data.get("current_tool") or ""),
            iterations=int(data.get("iterations") or 0),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "run_id": self.run_id,
            "run_dir": self.run_dir,
            "result_path": self.result_path,
            "session_id": self.session_id,
            "executor": self.executor,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "duration_ms": self.duration_ms,
            "summary": self.summary,
            "error": self.error,
            "blocked_reason": self.blocked_reason,
            "exec_id": self.exec_id,
            "outdated": self.outdated,
            "phase": self.phase,
            "current_tool": self.current_tool,
            "iterations": self.iterations,
        }


@dataclass
class WorkflowState:
    status: str = "idle"
    outcome: str = ""
    workflow_run_id: str = ""
    started_at: str = ""
    finished_at: str = ""
    duration_ms: int = 0
    current_index: int = 0
    panel_session_id: str = ""
    origin_session_id: str = ""
    # 工作流主目录（工作区相对路径）：summary.md 与运行级 artifacts 在这里
    results_dir: str = ""
    run_inputs: dict[str, Any] = field(default_factory=dict)
    items: dict[str, StepState] = field(default_factory=dict)
    version: int = WORKFLOW_VERSION

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "WorkflowState":
        data = data if isinstance(data, dict) else {}
        status = str(data.get("status") or "idle")
        if status not in WORKFLOW_STATUSES:
            status = "idle"
        outcome = str(data.get("outcome") or "")
        if outcome not in WORKFLOW_OUTCOMES:
            outcome = ""
        raw_items = data.get("items")
        items: dict[str, StepState] = {}
        if isinstance(raw_items, dict):
            for key, value in raw_items.items():
                items[str(key)] = StepState.from_dict(value)
        return cls(
            status=status,
            outcome=outcome,
            workflow_run_id=str(data.get("workflow_run_id") or ""),
            started_at=str(data.get("started_at") or ""),
            finished_at=str(data.get("finished_at") or ""),
            duration_ms=int(data.get("duration_ms") or 0),
            current_index=int(data.get("current_index") or 0),
            panel_session_id=str(data.get("panel_session_id") or ""),
            origin_session_id=str(data.get("origin_session_id") or ""),
            results_dir=str(data.get("results_dir") or ""),
            run_inputs={str(k): v for k, v in (data.get("run_inputs") or {}).items()}
            if isinstance(data.get("run_inputs"), dict) else {},
            items=items,
            version=WORKFLOW_VERSION,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "status": self.status,
            "outcome": self.outcome,
            "workflow_run_id": self.workflow_run_id,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "duration_ms": self.duration_ms,
            "current_index": self.current_index,
            "panel_session_id": self.panel_session_id,
            "origin_session_id": self.origin_session_id,
            "results_dir": self.results_dir,
            "run_inputs": dict(self.run_inputs),
            "items": {k: v.to_dict() for k, v in self.items.items()},
        }

    def reset_run(self) -> None:
        """开始新一次运行：清空步骤状态，保留会话 id 与结果目录。"""
        self.status = "running"
        self.outcome = ""
        self.workflow_run_id = ""
        self.started_at = now_str()
        self.finished_at = ""
        self.duration_ms = 0
        self.current_index = 0
        self.run_inputs = {}
        self.items = {}


def resolve_step_index(workflow: "Workflow", step: Any) -> int:
    """步骤定位：0 基序号 / 步骤名 / 步骤 id。"""
    if isinstance(step, bool):
        raise WorkflowValidationError("step 必须是步骤序号或名称")
    if isinstance(step, int):
        index = step
    elif isinstance(step, str):
        text = step.strip()
        if text.isdigit():
            index = int(text)
        else:
            for i, item in enumerate(workflow.steps):
                if text in (item.name, item.id):
                    return i
            raise WorkflowValidationError(f"未找到步骤 {step!r}")
    else:
        raise WorkflowValidationError("step 必须是步骤序号或名称")
    if not (0 <= index < len(workflow.steps)):
        raise WorkflowValidationError(f"step 序号越界：{index}")
    return index
