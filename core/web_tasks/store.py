"""网页任务（web_task）存储层。

目录布局（workspace_uuid 解析到 {workspace}/.cili/）：

    web-tasks/<slug>/meta.json        任务静态定义（共享，随工作区 git 同步）
    web-tasks/<slug>/script.py        可执行脚本（argparse 与 params 一一对应）
    web-tasks/<slug>/plan.md          关键点清单（可选）
    runtime/web-tasks/<slug>/stats.json    运行态与统计（本机，不进 git）
    runtime/web-tasks/<slug>/storage.json  登录态（敏感，本机）
    runtime/web-tasks/<slug>/runs/run_N/   每次运行产物

运行状态（status / usage_count / fail_count / script_sha1 …）只写 stats.json，
meta.json 只放静态定义；两者读取时合并成「有效状态」。
"""

from __future__ import annotations

import ast
import hashlib
import json
import logging
import re
import shutil
import threading
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

from core.fs_utils import atomic_write_json, atomic_write_text, keyed_lock
from core.paths import project_root
from core.time_utils import now_str
from core.ws.workspace_layout import workspace_runtime_dir
from core.ws.workspaces import get_workspace_data_dir

logger = logging.getLogger(__name__)

SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,47}$")
PARAM_TYPES = ("str", "int", "float", "bool", "enum")
DEFAULT_TIMEOUT_SECONDS = 300
STALE_AFTER_FAILS = 2
RUN_NAME_RE = re.compile(r"^run_(\d+)$")

# ── 锁（进程内） ──────────────────────────────────────────────

_RUN_LOCKS: dict[tuple[str, str], threading.Lock] = {}
_RUN_LOCKS_GUARD = threading.Lock()
_STATS_LOCKS: dict[tuple[str, str], threading.Lock] = {}
_STATS_LOCKS_GUARD = threading.Lock()

# script sha1 → inspect_script_args 解析结果（脚本没变不重复解析）
_INSPECT_CACHE: dict[str, dict[str, Any]] = {}


class WebTaskError(Exception):
    """任务定义/校验/运行前置条件错误（用户可读）。"""


class WebTaskBusyError(WebTaskError):
    """任务正在运行，管理动作被拒绝。"""


@contextmanager
def run_lock(workspace_uuid: str, slug: str):
    lock = keyed_lock(_RUN_LOCKS, _RUN_LOCKS_GUARD, (workspace_uuid, slug))
    if not lock.acquire(blocking=False):
        raise WebTaskBusyError(f"任务 '{slug}' 正在运行，请稍后再试")
    try:
        yield
    finally:
        lock.release()


@contextmanager
def stats_lock(workspace_uuid: str, slug: str):
    lock = keyed_lock(_STATS_LOCKS, _STATS_LOCKS_GUARD, (workspace_uuid, slug))
    lock.acquire()
    try:
        yield
    finally:
        lock.release()


# ── 路径 ──────────────────────────────────────────────────────


def web_tasks_dir(workspace_uuid: str) -> Path:
    return get_workspace_data_dir(workspace_uuid) / "web-tasks"


def task_dir(workspace_uuid: str, slug: str) -> Path:
    return web_tasks_dir(workspace_uuid) / slug


def runtime_task_dir(workspace_uuid: str, slug: str) -> Path:
    return workspace_runtime_dir(workspace_uuid) / "web-tasks" / slug


def stats_path(workspace_uuid: str, slug: str) -> Path:
    return runtime_task_dir(workspace_uuid, slug) / "stats.json"


def runs_dir(workspace_uuid: str, slug: str) -> Path:
    return runtime_task_dir(workspace_uuid, slug) / "runs"


# ── 基础校验 ──────────────────────────────────────────────────


def validate_slug(slug: str) -> str:
    value = str(slug or "").strip()
    if not SLUG_RE.match(value):
        raise WebTaskError(
            f"slug 不合法：{slug!r}（只允许小写字母/数字/短横线，≤48 字符，不能以短横线开头）"
        )
    return value


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _check_default(spec: dict, value: Any) -> str:
    ptype = spec["type"]
    if ptype == "int":
        ok = isinstance(value, int) and not isinstance(value, bool)
    elif ptype == "float":
        ok = _is_number(value)
    elif ptype == "bool":
        ok = isinstance(value, bool)
    elif ptype == "str":
        ok = isinstance(value, str)
    else:  # enum
        ok = isinstance(value, str) and value in spec["options"]
    return "" if ok else f"默认值 {value!r} 与类型 {ptype} 不匹配"


def validate_meta(meta: Any, slug: str | None = None) -> dict[str, Any]:
    """校验 meta 静态定义；不合法抛 ``WebTaskError``。返回归一化后的 meta。"""
    if not isinstance(meta, dict):
        raise WebTaskError("meta 必须是 JSON 对象")

    meta_slug = str(meta.get("slug") or slug or "")
    if slug is not None and meta_slug != slug:
        raise WebTaskError(f"meta.slug {meta_slug!r} 与目录名 {slug!r} 不一致")
    validate_slug(meta_slug)

    for key in ("name", "site", "purpose"):
        if not str(meta.get(key) or "").strip():
            raise WebTaskError(f"meta 缺少必填字段 {key}")

    params = meta.get("params")
    if not isinstance(params, dict):
        raise WebTaskError("meta.params 必须是对象 {name: {type, default?, desc?, options?}}")
    normalized_params: dict[str, dict[str, Any]] = {}
    for pname, spec in params.items():
        if not isinstance(pname, str) or not re.match(r"^[a-z][a-z0-9_]*$", pname):
            raise WebTaskError(f"参数名不合法：{pname!r}（小写字母开头，只含小写字母/数字/下划线）")
        if not isinstance(spec, dict):
            raise WebTaskError(f"参数 {pname} 的 spec 必须是对象")
        ptype = spec.get("type")
        if ptype not in PARAM_TYPES:
            raise WebTaskError(f"参数 {pname} 的 type 不合法：{ptype!r}（可选 {', '.join(PARAM_TYPES)}）")
        clean = dict(spec)
        if ptype == "enum":
            options = spec.get("options")
            if not isinstance(options, list) or not options or not all(
                isinstance(o, str) and o for o in options
            ):
                raise WebTaskError(f"参数 {pname} 为 enum，必须有非空字符串列表 options")
            clean["options"] = list(options)
        if "desc" in spec and not isinstance(spec["desc"], str):
            raise WebTaskError(f"参数 {pname} 的 desc 必须是字符串")
        if "default" in spec and spec["default"] is not None:
            problem = _check_default(clean, spec["default"])
            if problem:
                raise WebTaskError(f"参数 {pname}：{problem}")
        normalized_params[pname] = clean

    required = meta.get("required", [])
    if not isinstance(required, list) or not all(isinstance(r, str) for r in required):
        raise WebTaskError("meta.required 必须是参数名列表")
    unknown = [r for r in required if r not in normalized_params]
    if unknown:
        raise WebTaskError(f"required 中的参数未在 params 中定义：{', '.join(unknown)}")
    with_default = [r for r in required if "default" in normalized_params[r]]
    if with_default:
        raise WebTaskError(
            f"required 中的参数不能同时有 default：{', '.join(with_default)}（required = 调用方必须提供的参数）"
        )

    outputs = meta.get("outputs", [])
    if not isinstance(outputs, list) or not all(isinstance(o, str) and o for o in outputs):
        raise WebTaskError("meta.outputs 必须是字符串列表")

    requires_login = meta.get("requires_login", False)
    if not isinstance(requires_login, bool):
        raise WebTaskError("meta.requires_login 必须是布尔值")

    timeout = meta.get("timeout_seconds", DEFAULT_TIMEOUT_SECONDS)
    if not _is_number(timeout) or timeout <= 0:
        raise WebTaskError("meta.timeout_seconds 必须是正数")

    task_template = meta.get("task_template", "")
    if not isinstance(task_template, str):
        raise WebTaskError("meta.task_template 必须是字符串")

    normalized: dict[str, Any] = {
        "slug": meta_slug,
        "name": str(meta["name"]).strip(),
        "site": str(meta["site"]).strip(),
        "purpose": str(meta["purpose"]).strip(),
        "task_template": task_template,
        "params": normalized_params,
        "required": list(dict.fromkeys(required)),
        "outputs": list(dict.fromkeys(outputs)),
        "requires_login": requires_login,
        "timeout_seconds": int(timeout) if float(timeout).is_integer() else float(timeout),
    }
    for key in ("created_at", "updated_at"):
        if isinstance(meta.get(key), str):
            normalized[key] = meta[key]
    return normalized


# ── 读取与有效状态 ────────────────────────────────────────────


def _meta_path(workspace_uuid: str, slug: str) -> Path:
    return task_dir(workspace_uuid, slug) / "meta.json"


def _script_path(workspace_uuid: str, slug: str) -> Path:
    return task_dir(workspace_uuid, slug) / "script.py"




def read_script(workspace_uuid: str, slug: str) -> str:
    path = _script_path(workspace_uuid, slug)
    try:
        return path.read_text(encoding="utf-8")
    except OSError as exc:
        raise WebTaskError(f"无法读取 {path}：{exc}") from exc


def script_sha1(workspace_uuid: str, slug: str) -> str:
    """当前 script.py 的 sha1（按原始字节，与 register 记录一致）；不存在返回空串。"""
    path = _script_path(workspace_uuid, slug)
    try:
        return hashlib.sha1(path.read_bytes()).hexdigest()
    except OSError:
        return ""


def load_meta(workspace_uuid: str, slug: str) -> dict[str, Any] | None:
    """读取并校验 meta.json；不存在返回 None；非法抛 WebTaskError。"""
    path = _meta_path(workspace_uuid, slug)
    if not path.is_file():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise WebTaskError(f"meta.json 无法解析：{exc}") from exc
    if not isinstance(raw, dict):
        raise WebTaskError("meta.json 顶层必须是 JSON 对象")
    raw.setdefault("slug", slug)
    return validate_meta(raw, slug)


def _to_int(value: Any) -> int:
    """stats 计数字段的容错整数转换（坏值回落 0，不拖垮 list/search）。"""
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _default_stats() -> dict[str, Any]:
    return {
        "status": "unregistered",
        "last_verified": "",
        "stale_reason": "",
        "usage_count": 0,
        "last_used": "",
        "fail_count": 0,
        "last_error": "",
        "last_run": "",
        "script_sha1": "",
    }


def load_stats(workspace_uuid: str, slug: str) -> dict[str, Any]:
    """读取 stats.json（缺失/损坏回落默认值）。"""
    path = stats_path(workspace_uuid, slug)
    base = _default_stats()
    if path.is_file():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                base.update(data)
        except (OSError, ValueError):
            logger.warning(f"[web_task] stats.json 损坏，按默认值处理: {path}")
    return base


def effective_entry(workspace_uuid: str, slug: str, meta: dict[str, Any] | None = None) -> dict[str, Any]:
    """合并 meta（静态）与 stats（运行态）为对外的单条记录。"""
    meta = meta if meta is not None else load_meta(workspace_uuid, slug)
    if meta is None:
        raise WebTaskError(f"任务 '{slug}' 不存在")
    stats = load_stats(workspace_uuid, slug)
    status = str(stats.get("status") or "unregistered")
    current_sha = script_sha1(workspace_uuid, slug)
    registered_sha = str(stats.get("script_sha1") or "")
    if status == "ok":
        if not registered_sha:
            status = "unregistered"
        elif current_sha and current_sha != registered_sha:
            status = "unverified"
    entry = {
        "slug": slug,
        "name": meta["name"],
        "site": meta["site"],
        "purpose": meta["purpose"],
        "task_template": meta.get("task_template", ""),
        "params": meta["params"],
        "required": meta["required"],
        "outputs": meta["outputs"],
        "requires_login": meta["requires_login"],
        "timeout_seconds": meta["timeout_seconds"],
        "status": status,
        "last_verified": str(stats.get("last_verified") or ""),
        "stale_reason": str(stats.get("stale_reason") or ""),
        "usage_count": _to_int(stats.get("usage_count")),
        "last_used": str(stats.get("last_used") or ""),
        "fail_count": _to_int(stats.get("fail_count")),
        "last_error": str(stats.get("last_error") or ""),
        "last_run": str(stats.get("last_run") or ""),
    }
    return entry


def _iter_slugs(workspace_uuid: str) -> list[str]:
    root = web_tasks_dir(workspace_uuid)
    if not root.is_dir():
        return []
    return sorted(
        p.name for p in root.iterdir()
        if p.is_dir() and not p.name.startswith(".") and p.name != "__pycache__"
    )


def _scan_tasks(workspace_uuid: str) -> list[tuple[dict[str, Any], dict[str, Any]]]:
    """扫描目录得到 (meta, 有效 entry) 列表（非法 meta 跳过并告警）。"""
    out: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for slug in _iter_slugs(workspace_uuid):
        try:
            meta = load_meta(workspace_uuid, slug)
            if meta is None:
                continue
            out.append((meta, effective_entry(workspace_uuid, slug, meta)))
        except WebTaskError as exc:
            logger.warning(f"[web_task] 跳过非法任务 {slug}: {exc}")
    return out


def list_tasks(workspace_uuid: str) -> list[dict[str, Any]]:
    """扫描目录得到全部任务（非法 meta 跳过并告警）。"""
    return [entry for _meta, entry in _scan_tasks(workspace_uuid)]


def get_task(workspace_uuid: str, slug: str) -> dict[str, Any]:
    slug = validate_slug(slug)
    meta = load_meta(workspace_uuid, slug)
    if meta is None:
        raise WebTaskError(f"任务 '{slug}' 不存在，可用 list 查看已有任务")
    entry = effective_entry(workspace_uuid, slug, meta)
    entry["meta"] = meta
    return entry


# ── 搜索 ──────────────────────────────────────────────────────

# 字段权重：slug/name/site 最高，purpose/task_template 次之，params 最低
_SEARCH_WEIGHT_HIGH = 3
_SEARCH_WEIGHT_MID = 2
_SEARCH_WEIGHT_LOW = 1


def _search_weights(meta: dict[str, Any]) -> list[tuple[int, str]]:
    fields: list[tuple[int, str]] = [
        (_SEARCH_WEIGHT_HIGH, str(meta.get("slug") or "")),
        (_SEARCH_WEIGHT_HIGH, str(meta.get("name") or "")),
        (_SEARCH_WEIGHT_HIGH, str(meta.get("site") or "")),
        (_SEARCH_WEIGHT_MID, str(meta.get("purpose") or "")),
        (_SEARCH_WEIGHT_MID, str(meta.get("task_template") or "")),
    ]
    for pname, spec in (meta.get("params") or {}).items():
        fields.append((_SEARCH_WEIGHT_LOW, str(pname)))
        fields.append((_SEARCH_WEIGHT_LOW, str(spec.get("desc") or "")))
    return [(weight, text.lower()) for weight, text in fields if text]


def search_tasks(workspace_uuid: str, query: str, limit: int = 20) -> list[dict[str, Any]]:
    """关键词搜索：空白切词、全部命中（AND）、按字段权重累加排序。"""
    terms = [t.lower() for t in str(query or "").split() if t.strip()]
    if not terms:
        raise WebTaskError("search 需要非空的 query")
    scored: list[tuple[int, int, str, dict[str, Any]]] = []
    for meta, entry in _scan_tasks(workspace_uuid):
        fields = _search_weights(meta)
        total = 0
        matched_all = True
        for term in terms:
            best = 0
            for weight, text in fields:
                if term in text and weight > best:
                    best = weight
            if best == 0:
                matched_all = False
                break
            total += best
        if not matched_all:
            continue
        scored.append((total, entry["usage_count"], entry["last_used"], entry))
    # 相关度降序 → usage_count 降序 → last_used 降序（两次稳定排序）
    scored.sort(key=lambda item: item[2], reverse=True)
    scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
    out: list[dict[str, Any]] = []
    for _score, _usage, _last, entry in scored[:limit]:
        out.append({
            "slug": entry["slug"],
            "name": entry["name"],
            "site": entry["site"],
            "purpose": entry["purpose"],
            "task_template": entry["task_template"],
            "params": {
                name: str(spec.get("desc") or "")
                for name, spec in entry["params"].items()
            },
            "status": entry["status"],
            "last_verified": entry["last_verified"],
            "usage_count": entry["usage_count"],
        })
    return out


# ── 脚本参数解析（AST，不执行脚本） ─────────────────────────────


def inspect_script_args(source: str) -> dict[str, Any]:
    """解析 script.py 的 argparse 声明（不执行脚本）。

    返回 ``{"names": frozenset[str], "has_run_dir": bool,
    "boolean_optional": set[str]}``：

    - ``names``：参数名（下划线形式）。只看 ``add_argument("--foo-bar")`` 的字符串
      字面量；``--run-dir`` 与 ``--help`` 不计入。同一次调用里同时出现 ``--foo``
      与 ``--no-foo`` 时视为同一布尔参数，只保留 ``--foo``；单独声明的
      ``--no-cache`` 是正常参数。
    - ``has_run_dir``：脚本是否声明了 ``--run-dir``（运行必传）。
    - ``boolean_optional``：用 ``BooleanOptionalAction``（或显式 ``--flag`` +
      ``--no-flag``）声明的参数，run 才能传 ``--no-flag`` 关闭 true 默认值。
    """
    digest = hashlib.sha1(source.encode("utf-8")).hexdigest()
    cached = _INSPECT_CACHE.get(digest)
    if cached is not None:
        return cached
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        raise WebTaskError(f"script.py 无法解析：{exc}") from exc
    names: set[str] = set()
    boolean_optional: set[str] = set()
    has_run_dir = False
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not (isinstance(func, ast.Attribute) and func.attr == "add_argument"):
            continue
        is_bool_optional = False
        for kw in node.keywords:
            if kw.arg != "action":
                continue
            value = kw.value
            if isinstance(value, ast.Attribute) and value.attr == "BooleanOptionalAction":
                is_bool_optional = True
            elif (isinstance(value, ast.Constant) and isinstance(value.value, str)
                  and value.value == "BooleanOptionalAction"):
                is_bool_optional = True
        call_names: list[str] = []
        for arg in node.args:
            if not (isinstance(arg, ast.Constant) and isinstance(arg.value, str)):
                continue
            flag = arg.value
            if not flag.startswith("--") or flag == "--help":
                continue
            raw = flag[2:]
            names.add(raw.replace("-", "_"))
            call_names.append(raw)
            if raw == "run-dir":
                has_run_dir = True
        # 同一次调用里的 --foo 与 --no-foo 是同一个布尔参数的两种写法
        no_twins = {raw for raw in call_names
                    if raw.startswith("no-") and raw[3:] in call_names}
        for raw in no_twins:
            names.discard(raw.replace("-", "_"))
        if is_bool_optional or no_twins:
            for raw in call_names:
                if raw in no_twins:
                    continue
                boolean_optional.add(raw.replace("-", "_"))
    names.discard("run_dir")
    result = {
        "names": frozenset(names),
        "has_run_dir": has_run_dir,
        "boolean_optional": boolean_optional,
    }
    _INSPECT_CACHE[digest] = result
    return result


def parse_script_args(source: str) -> frozenset[str]:
    """从 script.py 源码提取 argparse 长选项对应的参数名（下划线形式）。"""
    return inspect_script_args(source)["names"]


# ── 模板渲染 ──────────────────────────────────────────────────

_TEMPLATE_DIR = ("core", "templates", "web_tasks")


def _read_template(name: str) -> str:
    path = project_root().joinpath(*_TEMPLATE_DIR, name)
    try:
        return path.read_text(encoding="utf-8")
    except OSError as exc:
        raise WebTaskError(f"模板缺失：{path}（{exc}）") from exc


def _render_argparse(params: dict[str, dict[str, Any]], required: list[str]) -> str:
    lines: list[str] = []
    req = set(required)
    for name, spec in params.items():
        flag = name.replace("_", "-")
        ptype = spec["type"]
        help_text = str(spec.get("desc") or "")
        parts = [f'"--{flag}"']
        is_required = name in req
        if ptype == "bool":
            parts.append("action=argparse.BooleanOptionalAction")
            if is_required:
                parts.append("required=True")
            else:
                default = spec.get("default", False)
                parts.append(f"default={bool(default)!r}")
        elif ptype == "enum":
            parts.append("choices=[" + ", ".join(repr(o) for o in spec.get("options") or []) + "]")
            if is_required:
                parts.append("required=True")
            elif "default" in spec and spec["default"] is not None:
                parts.append(f"default={spec['default']!r}")
        else:
            parts.append(f"type={ptype}")
            if is_required:
                parts.append("required=True")
            elif "default" in spec and spec["default"] is not None:
                parts.append(f"default={spec['default']!r}")
            else:
                parts.append("default=None")
        if help_text:
            parts.append(f"help={json.dumps(help_text, ensure_ascii=False)}")
        lines.append("    parser.add_argument(" + ", ".join(parts) + ")")
    return "\n".join(lines) if lines else "    pass  # 无参数"


def _render_outputs(outputs: list[str]) -> str:
    if not outputs:
        return ""
    return "\n".join(f"    {json.dumps(key, ensure_ascii=False)}," for key in outputs)


def render_script(meta: dict[str, Any]) -> str:
    """按 meta 渲染 script.py 骨架。"""
    template = _read_template("script_template.py")
    today = datetime.now().strftime("%Y-%m-%d")
    # 文档字符串内容用 json.dumps 转义后再去掉外层引号：反斜杠/引号/换行都不会破坏
    # 模板里的三引号上下文，且不会出现 `""""` 这种观感（延续 json 转义语义）
    purpose_text = json.dumps(meta["purpose"], ensure_ascii=False)[1:-1]
    rendered = (
        template.replace("{{slug}}", meta["slug"])
        .replace("{{purpose_text}}", purpose_text)
        .replace("{{date}}", today)
    )
    # 占位符标记行替换：argparse 参数行 / outputs 预填键
    rendered = rendered.replace(
        "    # {{params_argparse}}",
        _render_argparse(meta["params"], meta["required"]),
    )
    outputs = _render_outputs(meta["outputs"])
    rendered = rendered.replace(
        "    # {{outputs_init}}",
        outputs if outputs else "    # （meta.outputs 为空）",
    )
    return rendered


def load_guide() -> str:
    return _read_template("guide.md")


# ── 写操作 ────────────────────────────────────────────────────

# meta.json 落盘的字段（白名单：模型塞进来的 status 之类的运行态字段不写入静态定义）
_META_FIELDS = (
    "slug", "name", "site", "purpose", "task_template", "params", "required",
    "outputs", "requires_login", "timeout_seconds", "created_at", "updated_at",
)


def _meta_out(meta: dict[str, Any], now: str) -> dict[str, Any]:
    out = {key: meta[key] for key in _META_FIELDS if key in meta}
    out["slug"] = meta["slug"]
    out.setdefault("created_at", now)
    out["updated_at"] = now
    return out


def create_task(workspace_uuid: str, slug: str, meta: dict[str, Any]) -> dict[str, Any]:
    """新建任务：建目录、写 meta.json、渲染 script.py 骨架、建 runtime 目录。"""
    slug = validate_slug(slug)
    if not isinstance(meta, dict):
        raise WebTaskError("meta 必须是 JSON 对象")
    raw = dict(meta)
    raw["slug"] = slug
    normalized = validate_meta(raw, slug)
    tdir = task_dir(workspace_uuid, slug)
    try:
        tdir.mkdir(parents=True, exist_ok=False)
    except FileExistsError as exc:
        raise WebTaskError(f"任务 '{slug}' 已存在；可用 get 查看，或 remove 后重建") from exc
    try:
        now = now_str()
        meta_out = _meta_out(normalized, now)
        script_text = render_script(normalized)
        atomic_write_json(_meta_path(workspace_uuid, slug), meta_out)
        atomic_write_text(_script_path(workspace_uuid, slug), script_text)
        rdir = runtime_task_dir(workspace_uuid, slug)
        rdir.mkdir(parents=True, exist_ok=True)
        with stats_lock(workspace_uuid, slug):
            atomic_write_json(stats_path(workspace_uuid, slug), _default_stats())
    except BaseException:
        # 写一半失败不留半成品目录
        shutil.rmtree(tdir, ignore_errors=True)
        raise
    return {
        "slug": slug,
        "dir": str(tdir),
        "meta_path": str(_meta_path(workspace_uuid, slug)),
        "script_path": str(_script_path(workspace_uuid, slug)),
        "guide": load_guide(),
    }


def register(workspace_uuid: str, slug: str) -> dict[str, Any]:
    """校验并登记任务：刷新 updated_at/script_sha1，清 stale。"""
    slug = validate_slug(slug)
    with run_lock(workspace_uuid, slug):
        meta = load_meta(workspace_uuid, slug)
        if meta is None:
            raise WebTaskError(f"任务 '{slug}' 不存在")
        script_path = _script_path(workspace_uuid, slug)
        if not script_path.is_file():
            raise WebTaskError(f"script.py 不存在：{script_path}")
        raw_bytes = script_path.read_bytes()
        source = raw_bytes.decode("utf-8", errors="replace")
        inspected = inspect_script_args(source)
        script_names = inspected["names"]
        param_names = set(meta["params"].keys())
        missing = sorted(param_names - script_names)
        extra = sorted(script_names - param_names)
        if missing or extra:
            parts = []
            if missing:
                parts.append("script 缺少参数：" + "、".join(missing))
            if extra:
                parts.append("script 多出参数：" + "、".join(extra))
            raise WebTaskError(
                "meta.params 与 script.py 的 argparse 参数不一致（"
                + "；".join(parts) + "），请修正后重新 register"
            )
        if not inspected["has_run_dir"]:
            raise WebTaskError("script.py 缺少 --run-dir 参数（运行目录由 web_task 传入）")
        bool_params = sorted(
            name for name, spec in meta["params"].items() if spec["type"] == "bool"
        )
        bad_bool = [name for name in bool_params
                    if name not in inspected["boolean_optional"]]
        if bad_bool:
            raise WebTaskError(
                "bool 参数必须用 argparse.BooleanOptionalAction 声明（支持 --flag/--no-flag）："
                + "、".join(bad_bool)
            )
        now = now_str()
        meta_out = _meta_out(meta, now)
        atomic_write_json(_meta_path(workspace_uuid, slug), meta_out)
        sha = hashlib.sha1(raw_bytes).hexdigest()
        with stats_lock(workspace_uuid, slug):
            stats = load_stats(workspace_uuid, slug)
            stats.update({
                "status": "ok",
                "fail_count": 0,
                "last_error": "",
                "stale_reason": "",
                "script_sha1": sha,
            })
            atomic_write_json(stats_path(workspace_uuid, slug), stats)
        return {"ok": True, "slug": slug, "params": sorted(param_names), "script_sha1": sha}


def remove_task(workspace_uuid: str, slug: str) -> dict[str, Any]:
    """删除任务共享目录与 runtime 目录（运行中拒绝）。"""
    slug = validate_slug(slug)
    with run_lock(workspace_uuid, slug):
        tdir = task_dir(workspace_uuid, slug)
        if not tdir.is_dir():
            raise WebTaskError(f"任务 '{slug}' 不存在")
        shutil.rmtree(tdir)
        rdir = runtime_task_dir(workspace_uuid, slug)
        if rdir.exists():
            shutil.rmtree(rdir, ignore_errors=True)
        return {"ok": True, "removed": slug}


def mark_stale(workspace_uuid: str, slug: str, reason: str = "") -> dict[str, Any]:
    """手动标 stale（修不好/下线）。"""
    slug = validate_slug(slug)
    with run_lock(workspace_uuid, slug):
        if load_meta(workspace_uuid, slug) is None:
            raise WebTaskError(f"任务 '{slug}' 不存在")
        with stats_lock(workspace_uuid, slug):
            stats = load_stats(workspace_uuid, slug)
            stats["status"] = "stale"
            stats["stale_reason"] = str(reason or "").strip() or "手动标记为 stale"
            atomic_write_json(stats_path(workspace_uuid, slug), stats)
        return {"ok": True, "slug": slug, "stale_reason": stats["stale_reason"]}


def record_run(workspace_uuid: str, slug: str, *, ok: bool, error: str = "",
               run_name: str = "") -> dict[str, Any]:
    """回写一次运行结果到 stats.json（调用方已持运行锁）。"""
    with stats_lock(workspace_uuid, slug):
        stats = load_stats(workspace_uuid, slug)
        now = now_str()
        stats["last_run"] = run_name
        if ok:
            stats["usage_count"] = _to_int(stats.get("usage_count")) + 1
            stats["last_used"] = now
            stats["last_verified"] = now[:10]
            stats["fail_count"] = 0
            stats["last_error"] = ""
            current_sha = script_sha1(workspace_uuid, slug)
            if current_sha:
                stats["script_sha1"] = current_sha
            if stats.get("status") in ("ok", "unverified", "", None):
                stats["status"] = "ok"
        else:
            stats["fail_count"] = _to_int(stats.get("fail_count")) + 1
            stats["last_error"] = str(error or "运行失败")[:500]
            if stats["fail_count"] >= STALE_AFTER_FAILS:
                stats["status"] = "stale"
                stats["stale_reason"] = stats["last_error"]
        atomic_write_json(stats_path(workspace_uuid, slug), stats)
        return stats


def next_run_dir(workspace_uuid: str, slug: str) -> tuple[Path, str]:
    """在 runs/ 下用独占 mkdir 抢一个新编号，返回 (路径, 'run_N')。"""
    base = runs_dir(workspace_uuid, slug)
    base.mkdir(parents=True, exist_ok=True)
    max_n = 0
    for child in base.iterdir():
        m = RUN_NAME_RE.match(child.name)
        if m:
            max_n = max(max_n, int(m.group(1)))
    start = max_n + 1
    for n in range(start, start + 100):
        candidate = base / f"run_{n:04d}"
        try:
            candidate.mkdir()
        except FileExistsError:
            continue
        return candidate, candidate.name
    raise WebTaskError(f"无法分配运行目录（run_{start} 附近已被占用）")
