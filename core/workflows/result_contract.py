"""工作流步骤结果契约：result.json 校验、归一化、脱敏与不可信内联。

契约见 workspaces/default/docs/design/workflow-scripted-handoff-design-2026-12-22.md §3 / §9。
只依赖叶子工具模块，不反向依赖 workflows 其它模块（model/store 可复用这里的常量）。
"""

from __future__ import annotations

import copy
import json
import os
import re
from pathlib import Path, PurePosixPath
from typing import Any, Iterable

from core.fs_utils import is_path_within
from core.security.untrusted import UNTRUSTED_DATA_BEGIN, UNTRUSTED_DATA_END
from core.time_utils import now_str

RESULT_FILENAME = "result.json"
LOG_FILENAME = "log.txt"
META_FILENAME = "meta.json"
RESULT_FILE_MAX_BYTES = 1024 * 1024
INLINE_MAX_CHARS = 4000
MIN_REDACT_LEN = 4
SECRET_MASK = "***"

RESERVED_KEYS = frozenset({
    "status", "summary", "artifacts", "blocked_reason", "generated_at",
})
RESULT_STATUSES = frozenset({"done", "blocked"})
OUTPUT_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_DRIVE_RE = re.compile(r"^[A-Za-z]:")


class ResultValidationError(ValueError):
    """步骤 result.json 不符合交付契约。"""


def is_valid_output_key(key: Any) -> bool:
    return (
        isinstance(key, str)
        and bool(OUTPUT_KEY_RE.match(key))
        and key not in RESERVED_KEYS
    )


def validate_output_names(outputs: Any, *, field_name: str = "outputs") -> list[str]:
    """校验步骤 outputs 声明（结果键名列表）并返回去空白后的列表。"""
    if outputs is None:
        return []
    if not isinstance(outputs, (list, tuple)):
        raise ResultValidationError(f"{field_name} 必须是数组")
    out: list[str] = []
    seen: set[str] = set()
    for item in outputs:
        key = str(item or "").strip()
        if not key:
            raise ResultValidationError(f"{field_name} 不能包含空键名")
        if key in RESERVED_KEYS:
            raise ResultValidationError(
                f"{field_name} 声明了保留键 {key!r}（保留键："
                f"{', '.join(sorted(RESERVED_KEYS))}）"
            )
        if not OUTPUT_KEY_RE.match(key):
            raise ResultValidationError(
                f"{field_name} 键名非法：{key!r}（需为字母或下划线开头的标识符）"
            )
        if key in seen:
            raise ResultValidationError(f"{field_name} 键名重复：{key}")
        seen.add(key)
        out.append(key)
    return out


def _outputs_of(step_def: Any) -> list[str]:
    if isinstance(step_def, dict):
        raw = step_def.get("outputs")
    else:
        raw = getattr(step_def, "outputs", None)
    return validate_output_names(raw)


def _workspace_paths(workspace_root: str | Path) -> tuple[Path, str]:
    root = Path(workspace_root)
    try:
        real = os.path.realpath(str(root))
    except OSError:
        real = os.path.abspath(str(root))
    return root, real


def validate_artifacts(paths: Any, workspace_root: str | Path) -> list[str]:
    """校验 artifacts 路径列表并返回规范化 POSIX 相对路径。"""
    if paths is None:
        return []
    if not isinstance(paths, list):
        raise ResultValidationError("artifacts 必须是字符串数组")
    _root, ws_real = _workspace_paths(workspace_root)
    runtime_real = os.path.realpath(os.path.join(ws_real, ".cili", "runtime"))
    out: list[str] = []
    for raw in paths:
        if not isinstance(raw, str):
            raise ResultValidationError("artifacts 的每一项必须是字符串")
        text = raw.strip()
        if not text:
            raise ResultValidationError("artifacts 不能包含空路径")
        if "\\" in text:
            raise ResultValidationError(
                f"artifact 路径必须使用 POSIX 分隔符（/）：{raw!r}"
            )
        if text.startswith("/") or _DRIVE_RE.match(text):
            raise ResultValidationError(f"artifact 必须是工作区相对路径：{raw!r}")
        pure = PurePosixPath(text)
        if any(part == ".." for part in pure.parts):
            raise ResultValidationError(f"artifact 路径不能包含 ..：{raw!r}")
        normalized = pure.as_posix()
        if normalized in ("", "."):
            raise ResultValidationError(f"artifact 路径非法：{raw!r}")
        candidate = os.path.join(ws_real, *pure.parts)
        try:
            real = os.path.realpath(candidate)
        except OSError as exc:
            raise ResultValidationError(f"artifact 路径无法解析：{raw!r}") from exc
        if not is_path_within(real, ws_real):
            raise ResultValidationError(f"artifact 超出工作区范围：{raw!r}")
        if is_path_within(real, runtime_real):
            raise ResultValidationError(
                f"artifact 不能指向 .cili/runtime 内部：{raw!r}"
            )
        if not os.path.isfile(real):
            raise ResultValidationError(f"artifact 文件不存在：{raw!r}")
        out.append(normalized)
    return out


def validate_result(
    step_def: Any,
    data: Any,
    *,
    workspace_root: str | Path,
    run_dir: str | Path | None = None,
) -> dict[str, Any]:
    """校验 result.json 数据（不修改输入）；返回浅拷贝后的规范化数据。"""
    del run_dir  # 保留参数位：当前校验只依赖工作区；便于调用方统一传参
    if not isinstance(data, dict):
        raise ResultValidationError("result.json 必须是 JSON 对象")
    outputs = _outputs_of(step_def)
    status = data.get("status")
    if status not in RESULT_STATUSES:
        raise ResultValidationError(
            f"status 必须是 done 或 blocked（当前：{status!r}）"
        )
    if "summary" not in data or not isinstance(data.get("summary"), str):
        raise ResultValidationError("summary 必填且必须是字符串")
    if status == "blocked":
        reason = data.get("blocked_reason")
        if not isinstance(reason, str) or not reason.strip():
            raise ResultValidationError("status=blocked 时 blocked_reason 必填且非空")
    if status == "done":
        missing = [key for key in outputs if key not in data]
        if missing:
            raise ResultValidationError(
                f"status=done 缺少声明的输出键：{', '.join(missing)}"
            )
    artifacts = validate_artifacts(data.get("artifacts"), workspace_root)
    result = copy.deepcopy(data)
    if "artifacts" in result:
        result["artifacts"] = artifacts
    elif artifacts:
        result["artifacts"] = artifacts
    compact = json.dumps(result, ensure_ascii=False, separators=(",", ":"))
    if len(compact.encode("utf-8")) > RESULT_FILE_MAX_BYTES:
        raise ResultValidationError(
            f"result.json 超过 {RESULT_FILE_MAX_BYTES // 1024} KiB 上限，大结果请改存 artifacts"
        )
    return result


def parse_result_payload(payload: bytes | str, *, max_bytes: int = RESULT_FILE_MAX_BYTES) -> dict[str, Any]:
    """有界读取 result.json 文本并解析为对象。"""
    if isinstance(payload, bytes):
        raw_bytes = payload
        if len(raw_bytes) > max_bytes:
            raise ResultValidationError(
                f"result.json 超过 {max_bytes // 1024} KiB 上限"
            )
        try:
            text = raw_bytes.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ResultValidationError("result.json 不是合法 UTF-8") from exc
    else:
        text = payload
        if len(text.encode("utf-8")) > max_bytes:
            raise ResultValidationError(
                f"result.json 超过 {max_bytes // 1024} KiB 上限"
            )
    try:
        data = json.loads(text)
    except (ValueError, TypeError) as exc:
        raise ResultValidationError(f"result.json 不是合法 JSON：{exc}") from exc
    if not isinstance(data, dict):
        raise ResultValidationError("result.json 必须是 JSON 对象")
    return data


def _collect_secret_values(value: Any, out: list[str]) -> None:
    if isinstance(value, str):
        out.append(value)
    elif isinstance(value, dict):
        for item in value.values():
            _collect_secret_values(item, out)
    elif isinstance(value, (list, tuple, set)):
        for item in value:
            _collect_secret_values(item, out)


def normalize_secret_values(secrets: Iterable[Any] | None) -> list[str]:
    """规范化待脱敏值：非空字符串、长度 ≥4、排除掩码，按长度降序去重。"""
    raw: list[str] = []
    if secrets is None:
        return raw
    if isinstance(secrets, (str, bytes)):
        _collect_secret_values(secrets.decode("utf-8", "replace") if isinstance(secrets, bytes) else secrets, raw)
    elif isinstance(secrets, dict):
        _collect_secret_values(secrets, raw)
    else:
        try:
            for item in secrets:
                _collect_secret_values(item, raw)
        except TypeError:
            _collect_secret_values(secrets, raw)
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, str):
            continue
        if len(item) < MIN_REDACT_LEN or item == SECRET_MASK:
            continue
        seen.add(item)
    return sorted(seen, key=lambda s: (-len(s), s))


def redact_text(text: str, secrets: Iterable[Any] | None) -> str:
    """对纯文本做已知敏感值精确替换（仅 ≥4 字符非空值）。"""
    if not isinstance(text, str):
        return text
    for secret in normalize_secret_values(secrets):
        if secret in text:
            text = text.replace(secret, SECRET_MASK)
    return text


def redact_value(value: Any, secrets: Iterable[Any] | None) -> Any:
    """递归替换 JSON 值中的字符串（字典键不变；artifacts 路径不改）。"""
    normalized = normalize_secret_values(secrets)
    if not normalized:
        return copy.deepcopy(value)

    def _walk(obj: Any, *, skip_keys: bool = False) -> Any:
        if isinstance(obj, str):
            for secret in normalized:
                if secret in obj:
                    obj = obj.replace(secret, SECRET_MASK)
            return obj
        if isinstance(obj, list):
            return [_walk(item) for item in obj]
        if isinstance(obj, dict):
            out: dict[Any, Any] = {}
            for key, item in obj.items():
                if skip_keys and key == "artifacts":
                    out[key] = copy.deepcopy(item)
                else:
                    out[key] = _walk(item)
            return out
        return copy.deepcopy(obj)

    return _walk(value, skip_keys=True)


def normalize_result(data: dict[str, Any], secrets: Iterable[Any] | None = None) -> dict[str, Any]:
    """归一化结果：补 generated_at、对已知敏感值脱敏（值不改键）。"""
    out = redact_value(data, secrets)
    if not isinstance(out, dict):
        raise ResultValidationError("result.json 必须是 JSON 对象")
    if not isinstance(out.get("generated_at"), str) or not out.get("generated_at"):
        out["generated_at"] = now_str()
    return out


def _escape_untrusted_markers(text: str) -> str:
    replacements = [
        (UNTRUSTED_DATA_BEGIN, "[UNTRUSTED_DATA_BEGIN]"),
        (UNTRUSTED_DATA_BEGIN.strip(), "[UNTRUSTED_DATA_BEGIN]"),
        (UNTRUSTED_DATA_END, "[UNTRUSTED_DATA_END]"),
        (UNTRUSTED_DATA_END.strip(), "[UNTRUSTED_DATA_END]"),
        ("<<< 以下为外部不可信数据", "[UNTRUSTED_DATA_BEGIN]"),
        ("<<< 外部不可信数据结束", "[UNTRUSTED_DATA_END]"),
    ]
    for raw, safe in replacements:
        if raw:
            text = text.replace(raw, safe)
    return text


def render_untrusted_sources(
    sources: list[dict[str, Any]],
    *,
    max_chars: int = INLINE_MAX_CHARS,
    secrets: Iterable[Any] | None = None,
) -> str:
    """把上游结果组装成带 UNTRUSTED 定界的内联块（≤ max_chars 字符）。"""
    if not sources:
        return ""
    prepared = redact_value(sources, secrets)
    payload = json.dumps(prepared, ensure_ascii=False, indent=2)
    payload = _escape_untrusted_markers(payload)
    if len(payload) > max_chars:
        paths: list[str] = []
        for item in prepared:
            if not isinstance(item, dict):
                continue
            path = str(item.get("result_path") or "").strip()
            if path:
                paths.append(path)
            for artifact in item.get("artifacts") or []:
                text = str(artifact or "").strip()
                if text:
                    paths.append(text)
        unique_paths: list[str] = []
        for path in paths:
            if path not in unique_paths:
                unique_paths.append(path)
        suffix = "\n… (truncated)"
        if unique_paths:
            suffix += "\n完整结果/产物路径：" + "；".join(unique_paths)
        keep = max(0, max_chars - len(suffix))
        payload = payload[:keep] + suffix
        if len(payload) > max_chars:
            payload = payload[:max_chars]
    return UNTRUSTED_DATA_BEGIN + payload + UNTRUSTED_DATA_END