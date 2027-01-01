"""web_task tool —— 网页任务（自动化脚本）的创建、维护与执行。

一个工具包揽全部动作：list / search / get / create / register / remove /
mark_stale / run。数据在 ``{ws}/.cili/web-tasks/<slug>/``（共享）与
``{ws}/.cili/runtime/web-tasks/<slug>/``（本机）。定位是网站测试与自动化，
不加审批门；青少年模式下整类禁用。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from core.tools.base import UNTRUSTED_DATA_BEGIN, UNTRUSTED_DATA_END, Tool
from core.tools.result import ToolResult
from core.web_tasks import store
from core.web_tasks.store import WebTaskError

# 结果摘要与 stderr 的展示上限（字符）
_SUMMARY_MAX_CHARS = 4000
_STDERR_TAIL_CHARS = 2000
_LOG_TAIL_CHARS = 1500


def _kill_process_tree(proc: subprocess.Popen) -> None:
    """终止脚本及其子进程（Windows 用 taskkill /T /F，POSIX 杀进程组）。"""
    pid = proc.pid
    try:
        if sys.platform == "win32":
            subprocess.run(
                ["taskkill", "/T", "/F", "/PID", str(pid)],
                capture_output=True, timeout=15,
            )
        else:
            import os as _os
            import signal
            try:
                _os.killpg(_os.getpgid(pid), signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                proc.kill()
    except Exception:  # noqa: BLE001
        try:
            proc.kill()
        except Exception:  # noqa: BLE001
            pass
    try:
        proc.wait(timeout=10)
    except Exception:  # noqa: BLE001
        pass


def _tail(text: str, limit: int) -> str:
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return "...(截断)...\n" + text[-limit:]


def _coerce_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1", "yes", "on")
    if value is None:
        return default
    return bool(value)


class WebTaskTool(Tool):
    name = "web_task"
    # 网页任务不做权限审批门（仅青少年门），由 executor 在 execute 前取得准入
    permission_gated = False
    prompt_snippet = (
        "网页任务（网站测试/自动化脚本）：search 找已有任务，run 按参数执行；"
        "没有合适的先 create 再写 script.py、register。"
    )
    prompt_guidelines = (
        "Before creating a new web task, call web_task(action='search') to check whether an existing task already covers it; run that instead of rewriting.",
        "A web task is a standalone Playwright script; run it with web_task(action='run', slug=..., params={...}). Never invoke script.py directly.",
        "For real external side effects (submitting orders/forms, deleting data) confirm with the user via ask_user first.",
    )
    description = (
        "Create, maintain and run reusable **web tasks** (standalone Playwright scripts) for a website: "
        "repeating flows such as filter → sort → paginate → extract, bulk form filling, download, or site smoke tests. "
        "Each task lives in `{workspace}/.cili/web-tasks/<slug>/` (meta.json + script.py) and stores run logs/result.json/screenshots "
        "under `{workspace}/.cili/runtime/web-tasks/<slug>/runs/run_N/`.\n\n"
        "Actions (required):\n"
        "- search: query keywords (space-separated, all must match) over slug/name/site/purpose/task_template/params; "
        "ALWAYS search before creating a new task.\n"
        "- list: list all tasks in this workspace with effective status.\n"
        "- get: show one task's meta and stats; include_script=true also returns script.py.\n"
        "- create: create a new task: slug + meta {name, site, purpose, task_template?, params, required?, outputs?, requires_login?, timeout_seconds?}; "
        "writes meta.json and renders a script.py skeleton (argparse pre-filled), returns the guide. Fails if slug exists.\n"
        "- register: validate meta.json + script.py (argparse flags must match meta.params), mark the task runnable, clear stale.\n"
        "- remove: delete a task and its runtime data (requires confirm=true; refused while running).\n"
        "- mark_stale: mark a task stale with a reason.\n"
        "- run: execute the script with params (defaults applied; bool passed as --flag/--no-flag), returns result.json + evidence run dir. "
        "Refused when stale or unregistered; if script.py was edited after register it still runs while its argparse matches meta.params "
        "(status shows 'unverified' until the next successful run or register), otherwise refused.\n\n"
        "Workflow: search → (hit: get → run) | (miss: create → explore the page with browser_* tools → edit script.py → register → run to self-verify). "
        "Script conventions: launch the browser with channel='msedge' (fallback 'chrome'); write log.txt, result.json (outputs keys + generated_at), "
        "screenshots/; optional storage_state at `{workspace}/.cili/runtime/web-tasks/<slug>/storage.json`. "
        "The script runs standalone and must NOT connect to cili's browser. "
        "Before real side effects on a live site (order, submit, delete), confirm with the user via ask_user. "
        "Never write .cili/web-tasks directly to bypass create/register."
    )
    mutates_workspace = True

    @property
    def parameters(self) -> dict:
        return {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["list", "search", "get", "create", "register", "remove",
                             "mark_stale", "run"],
                    "description": "Action to perform. REQUIRED.",
                },
                "slug": {
                    "type": "string",
                    "description": "Task id: lowercase letters/digits/hyphens, ≤48 chars.",
                },
                "query": {
                    "type": "string",
                    "description": "search: keywords separated by spaces; all must match (Chinese or English).",
                },
                "meta": {
                    "type": "object",
                    "description": (
                        "create: task definition {name, site, purpose, task_template?, params, "
                        "required?, outputs?, requires_login?, timeout_seconds?}. params is "
                        "{name: {type: str|int|float|bool|enum, default?, desc?, options?}}; "
                        "enum needs non-empty options; slug/timestamps are filled by the tool."
                    ),
                },
                "params": {
                    "type": "object",
                    "description": "run: {name: value} matching meta.params (defaults applied for omitted ones).",
                },
                "include_script": {
                    "type": "boolean",
                    "default": False,
                    "description": "get: also return script.py content.",
                },
                "reason": {
                    "type": "string",
                    "description": "mark_stale: why this task is stale.",
                },
                "confirm": {
                    "type": "boolean",
                    "default": False,
                    "description": "remove: must be true to actually delete.",
                },
            },
            "required": ["action"],
        }

    # ── 入口 ───────────────────────────────────────────────

    def execute(self, action: str | None = None, slug: str | None = None,
                query: str | None = None, meta: Any = None, params: Any = None,
                include_script: bool = False, reason: str = "",
                confirm: bool = False, **kwargs) -> ToolResult:
        action_name = str(action or "").strip()
        if not action_name:
            return ToolResult("Error: action is required", error=True)
        teen = self._teen_gate()
        if teen is not None:
            return teen
        include_script = _coerce_bool(include_script)
        confirm = _coerce_bool(confirm)
        try:
            if action_name == "list":
                return self._list()
            if action_name == "search":
                return self._search(query)
            if action_name == "get":
                return self._get(slug, include_script=include_script)
            if action_name == "create":
                return self._create(slug, meta)
            if action_name == "register":
                return self._register(slug)
            if action_name == "remove":
                return self._remove(slug, confirm)
            if action_name == "mark_stale":
                return self._mark_stale(slug, reason)
            if action_name == "run":
                return self._run(slug, params)
        except WebTaskError as exc:
            return ToolResult(f"Error: {exc}", error=True)
        return ToolResult(f"Error: unknown action {action_name!r}", error=True)

    def _teen_gate(self) -> ToolResult | None:
        return self._gate().teen_web_task()

    # ── 动作 ───────────────────────────────────────────────

    def _list(self) -> ToolResult:
        entries = store.list_tasks(self.workspace_uuid)
        if not entries:
            return ToolResult("暂无网页任务。可用 web_task(action='create') 新建。")
        lines = []
        for e in entries:
            params_desc = ", ".join(
                f"{name}:{spec['type']}" + ("?" if name not in e["required"] else "")
                for name, spec in e["params"].items()
            ) or "（无参数）"
            status = e["status"]
            if status == "unverified":
                status = "unverified（脚本已改，未 register）"
            elif status == "unregistered":
                status = "unregistered（未 register）"
            elif status == "stale":
                status = "stale（" + (e["stale_reason"] or "已标记")[:80] + "）"
            lines.append(
                f"- {e['slug']} | {e['name']} | {e['site']} | {params_desc} | "
                f"{status} | uses={e['usage_count']} | verified={e['last_verified'] or '-'}"
            )
        return ToolResult("\n".join(lines))

    def _search(self, query: str | None) -> ToolResult:
        hits = store.search_tasks(self.workspace_uuid, query or "")
        if not hits:
            return ToolResult(json.dumps({
                "query": query, "matches": [],
                "hint": "没有匹配任务；可用 list 查看全部，或无命中则 create 新建。",
            }, ensure_ascii=False, indent=2))
        return ToolResult(json.dumps({"query": query, "matches": hits},
                                     ensure_ascii=False, indent=2))

    def _get(self, slug: str | None, *, include_script: bool) -> ToolResult:
        if not slug:
            return ToolResult("Error: get 需要 slug", error=True)
        entry = store.get_task(self.workspace_uuid, slug)
        payload = {
            "slug": entry["slug"],
            "status": entry["status"],
            "last_verified": entry["last_verified"],
            "stale_reason": entry["stale_reason"],
            "usage_count": entry["usage_count"],
            "last_used": entry["last_used"],
            "fail_count": entry["fail_count"],
            "last_error": entry["last_error"],
            "last_run": entry["last_run"],
            "meta": entry["meta"],
        }
        if include_script:
            payload["script"] = store.read_script(self.workspace_uuid, entry["slug"])
        return ToolResult(json.dumps(payload, ensure_ascii=False, indent=2))

    def _create(self, slug: str | None, meta: Any) -> ToolResult:
        if not slug:
            return ToolResult("Error: create 需要 slug", error=True)
        if isinstance(meta, str):
            try:
                meta = json.loads(meta)
            except ValueError as exc:
                return ToolResult(f"Error: meta 不是合法 JSON：{exc}", error=True)
        result = store.create_task(self.workspace_uuid, slug, meta)
        payload = {
            "created": result["slug"],
            "dir": result["dir"],
            "meta_path": result["meta_path"],
            "script_path": result["script_path"],
            "next": "先用 browser_* 探索页面确认选择器，再 edit script.py 补全 task()，然后 register。",
            "guide": result["guide"],
        }
        return ToolResult(json.dumps(payload, ensure_ascii=False, indent=2))

    def _register(self, slug: str | None) -> ToolResult:
        if not slug:
            return ToolResult("Error: register 需要 slug", error=True)
        result = store.register(self.workspace_uuid, slug)
        return ToolResult(
            f"任务 '{result['slug']}' 已登记（参数：{', '.join(result['params']) or '无'}）。"
            f"可用 web_task(action='run', slug='{result['slug']}', params={{...}}) 执行。"
        )

    def _remove(self, slug: str | None, confirm: bool) -> ToolResult:
        if not slug:
            return ToolResult("Error: remove 需要 slug", error=True)
        if not confirm:
            return ToolResult(
                f"确认删除任务 '{slug}' 及其运行记录？请再次调用 remove 并传 confirm=true。",
                error=True,
            )
        result = store.remove_task(self.workspace_uuid, slug)
        return ToolResult(f"已删除任务 '{result['removed']}'。")

    def _mark_stale(self, slug: str | None, reason: str) -> ToolResult:
        if not slug:
            return ToolResult("Error: mark_stale 需要 slug", error=True)
        result = store.mark_stale(self.workspace_uuid, slug, reason)
        return ToolResult(f"任务 '{result['slug']}' 已标记 stale：{result['stale_reason']}")

    def _run(self, slug: str | None, params: Any) -> ToolResult:
        if not slug:
            return ToolResult("Error: run 需要 slug", error=True)
        slug = store.validate_slug(slug)
        if params is None:
            params = {}
        if isinstance(params, str):
            try:
                params = json.loads(params)
            except ValueError as exc:
                return ToolResult(f"Error: params 不是合法 JSON：{exc}", error=True)
        if not isinstance(params, dict):
            return ToolResult("Error: params 必须是对象 {name: value}", error=True)
        # 读取 + 校验 + 执行整体在任务运行锁内：避免校验后被并发的 remove/register 改掉
        try:
            with store.run_lock(self.workspace_uuid, slug):
                return self._run_locked_entry(slug, params)
        except store.WebTaskBusyError as exc:
            return ToolResult(f"Error: {exc}", error=True)

    def _run_locked_entry(self, slug: str, params: dict) -> ToolResult:
        meta = store.load_meta(self.workspace_uuid, slug)
        if meta is None:
            return ToolResult(f"Error: 任务 '{slug}' 不存在，可用 list/search 查看", error=True)
        stats = store.load_stats(self.workspace_uuid, slug)
        status = stats.get("status") or "unregistered"
        if status == "stale":
            return ToolResult(
                f"Error: 任务 '{slug}' 已标记 stale（原因：{stats.get('stale_reason') or '未知'}）。"
                f"请用 web_task(action='get', slug='{slug}', include_script=true) 检查并修改脚本，"
                "再 register 后运行。", error=True,
            )
        if status == "unregistered" or not stats.get("script_sha1"):
            return ToolResult(
                f"Error: 任务 '{slug}' 尚未 register（脚本未校验）。请先 web_task(action='register', slug='{slug}')。",
                error=True,
            )

        # 参数校验：未知参数、必填、类型/枚举
        unknown = sorted(set(params) - set(meta["params"]))
        if unknown:
            return ToolResult(
                f"Error: 未知参数：{', '.join(unknown)}；可用参数：{', '.join(meta['params'])}",
                error=True,
            )
        values: dict[str, Any] = {}
        problems: list[str] = []
        for name, spec in meta["params"].items():
            if name in params:
                value = params[name]
            elif "default" in spec:
                value = spec["default"]
            else:
                value = None
            if value is None:
                if name in meta["required"]:
                    problems.append(f"缺少必填参数 {name}")
                values[name] = None
                continue
            bad = self._check_param(name, spec, value)
            if bad:
                problems.append(bad)
            values[name] = value
        if problems:
            return ToolResult("Error: " + "；".join(problems), error=True)

        # 对齐校验：脚本被改过（与 register 时 sha1 不同）→ 重新核对 argparse 声明，不一致拒跑
        script_path = store.task_dir(self.workspace_uuid, slug) / "script.py"
        if not script_path.is_file():
            return ToolResult(f"Error: 任务 '{slug}' 的 script.py 不存在", error=True)
        current_sha = store.script_sha1(self.workspace_uuid, slug)
        if current_sha != stats.get("script_sha1"):
            try:
                inspect = store.inspect_script_args(store.read_script(self.workspace_uuid, slug))
            except WebTaskError as exc:
                return ToolResult(f"Error: 任务 '{slug}' 脚本无效：{exc}", error=True)
            problem = self._alignment_problem(meta, inspect)
            if problem:
                return ToolResult(f"Error: 任务 '{slug}' {problem}，请修正后重新 register。",
                                  error=True)
            # 参数仍对齐：照常运行（状态仍显示“未验证”，成功运行会刷新哈希与 last_verified）

        return self._run_locked(slug, meta, values, script_path)

    @staticmethod
    def _alignment_problem(meta: dict, inspect: dict) -> str:
        """script.py 的 argparse 声明与 meta.params 不一致时返回说明；一致返回空串。"""
        param_names = set(meta["params"])
        script_names = set(inspect["names"])
        detail: list[str] = []
        missing = sorted(param_names - script_names)
        extra = sorted(script_names - param_names)
        if missing:
            detail.append("script 缺少：" + "、".join(missing))
        if extra:
            detail.append("script 多出：" + "、".join(extra))
        if not inspect["has_run_dir"]:
            detail.append("script 缺少 --run-dir")
        bad_bool = sorted(
            name for name, spec in meta["params"].items()
            if spec["type"] == "bool" and name not in inspect["boolean_optional"]
        )
        if bad_bool:
            detail.append("bool 参数需用 BooleanOptionalAction：" + "、".join(bad_bool))
        if not detail:
            return ""
        return "的 meta.params 与 script.py 参数不一致（" + "；".join(detail) + "）"

    @staticmethod
    def _check_param(name: str, spec: dict, value: Any) -> str:
        ptype = spec["type"]
        if ptype == "int" and not (isinstance(value, int) and not isinstance(value, bool)):
            return f"参数 {name} 需要整数，收到 {value!r}"
        if ptype == "float" and not (isinstance(value, (int, float))
                                     and not isinstance(value, bool)):
            return f"参数 {name} 需要数字，收到 {value!r}"
        if ptype == "bool" and not isinstance(value, bool):
            return f"参数 {name} 需要布尔值，收到 {value!r}"
        if ptype == "str" and not isinstance(value, str):
            return f"参数 {name} 需要字符串，收到 {value!r}"
        if ptype == "enum" and (not isinstance(value, str) or value not in spec["options"]):
            return f"参数 {name} 必须是 {spec['options']} 之一，收到 {value!r}"
        return ""

    def _run_locked(self, slug: str, meta: dict, values: dict,
                    script_path: Path | None = None) -> ToolResult:
        script_path = script_path or (store.task_dir(self.workspace_uuid, slug) / "script.py")
        run_dir, run_name = store.next_run_dir(self.workspace_uuid, slug)
        argv = [sys.executable, "-u", str(script_path)]
        for name, spec in meta["params"].items():
            value = values.get(name)
            flag = f"--{name.replace('_', '-')}"
            if spec["type"] == "bool":
                if value is None:
                    # 可选且无默认的 bool：不传 flag，让脚本用自身默认值
                    continue
                argv.append(flag if value else f"--no-{name.replace('_', '-')}")
            elif value is not None:
                # 单 token `--flag=value`：值以 '-' 开头也不会被 argparse 当成选项
                argv.append(f"{flag}={value}")
        argv += ["--run-dir", str(run_dir)]
        env = {**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8"}
        timeout = meta.get("timeout_seconds", store.DEFAULT_TIMEOUT_SECONDS)
        popen_kwargs: dict[str, Any] = {}
        if sys.platform != "win32":
            # POSIX：独立进程组，超时才能 killpg 把 Chromium 等子进程一起带走
            popen_kwargs["start_new_session"] = True
        proc = subprocess.Popen(
            argv, cwd=self.cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace", env=env, **popen_kwargs,
        )
        timed_out = False
        try:
            _, err = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            _kill_process_tree(proc)
            try:
                _, err = proc.communicate(timeout=5)
            except Exception:  # noqa: BLE001
                err = ""
        returncode = proc.returncode
        log_path = run_dir / "log.txt"
        log_tail = ""
        if log_path.is_file():
            try:
                log_tail = _tail(log_path.read_text(encoding="utf-8", errors="replace"),
                                 _LOG_TAIL_CHARS)
            except OSError:
                log_tail = ""
        if timed_out:
            error_summary = f"超时（>{timeout}s）"
            store.record_run(self.workspace_uuid, slug, ok=False,
                             error=error_summary, run_name=run_name)
            return ToolResult(self._failure_text(
                slug, run_name, run_dir, error_summary, err, log_tail), error=True)

        result_path = run_dir / "result.json"
        result_data = None
        result_problem = ""
        if returncode == 0:
            if result_path.is_file():
                try:
                    result_data = json.loads(result_path.read_text(encoding="utf-8"))
                    if not isinstance(result_data, dict):
                        result_problem = "result.json 顶层必须是对象"
                        result_data = None
                except (OSError, ValueError) as exc:
                    result_problem = f"result.json 无法解析：{exc}"
            else:
                result_problem = "缺少 result.json"
        if returncode == 0 and result_data is not None and not result_problem:
            missing_outputs = [k for k in meta.get("outputs", []) if k not in result_data]
            if missing_outputs:
                result_problem = "result.json 缺少 outputs 键：" + ", ".join(missing_outputs)

        ok = returncode == 0 and result_data is not None and not result_problem
        if ok:
            store.record_run(self.workspace_uuid, slug, ok=True, run_name=run_name)
            # result.json / log.txt 的内容来自网页：只放在 UNTRUSTED 标记内展示，
            # 标记外只给工具自己生成的元信息（避免注入文本落在可信区域）。
            header = (
                f"网页任务 {slug} 完成（{run_name}）\n"
                f"证据目录：{run_dir}\n"
                f"截图：{run_dir / 'screenshots'} / 日志：{run_dir / 'log.txt'}\n\n"
            )
            return ToolResult(
                f"{header}{UNTRUSTED_DATA_BEGIN}"
                f"{self._untrusted_payload(result_data, log_tail)}"
                f"{UNTRUSTED_DATA_END}"
            )
        if returncode == 0 and result_problem:
            error_summary = result_problem
        else:
            error_summary = (_tail(err, 300) or f"退出码 {returncode}").splitlines()[-1][:300]
        store.record_run(self.workspace_uuid, slug, ok=False,
                         error=error_summary, run_name=run_name)
        return ToolResult(self._failure_text(
            slug, run_name, run_dir, error_summary, err, log_tail), error=True)

    @staticmethod
    def _untrusted_payload(result_data: Any, log_tail: str) -> str:
        summary = json.dumps(result_data, ensure_ascii=False, indent=2, default=str)
        if len(summary) > _SUMMARY_MAX_CHARS:
            summary = summary[:_SUMMARY_MAX_CHARS] + "\n... (truncated)"
        parts = ["[result.json]", summary]
        if log_tail:
            parts += ["", "[log.txt 末尾]", log_tail]
        return "\n".join(parts)

    @staticmethod
    def _failure_text(slug: str, run_name: str, run_dir: Path, error_summary: str,
                      stderr: str, log_tail: str) -> str:
        # stderr / log 可能来自脚本对网页的打印：一律放进 UNTRUSTED 标记内
        lines = [
            f"Error: 网页任务 {slug} 运行失败（{run_name}）",
            f"证据目录：{run_dir}",
            f"{UNTRUSTED_DATA_BEGIN}"
            f"[error] {error_summary}\n"
            f"[stderr]\n{_tail(stderr, _STDERR_TAIL_CHARS) or '（无 stderr）'}"
        ]
        if log_tail:
            lines.append(f"\n[log.txt 末尾]\n{log_tail}")
        lines.append(UNTRUSTED_DATA_END)
        return "\n".join(lines)
