"""Browser Service - 全局浏览器服务，管理唯一的 Playwright 实例和 Chrome 进程。

设计背景：
- Playwright Sync API 在同一进程内只允许一个实例运行
- 将 Playwright 管理集中到服务层，工具层只负责调用
- 遵循 CronScheduler 的模块级单例模式
"""

from __future__ import annotations

import json
import logging
import os
import re
import struct
import subprocess
import threading
import time
from collections import deque
from contextlib import contextmanager
from typing import TYPE_CHECKING
from urllib.parse import urlparse

if TYPE_CHECKING:
    from playwright.sync_api import Page

from core.paths import project_root
from core.tools.result import ToolResult
from core.untrusted import UNTRUSTED_DATA_BEGIN, UNTRUSTED_DATA_END

from .browser_chrome import ChromeProcessRef as _ChromeProcessRef
from .browser_chrome import (
    build_chrome_command,
    find_chrome_process_by_profile,
    find_pid_by_port,
    is_port_listening,
    kill_process_tree,
    pick_free_port,
    pid_uses_profile,
    probe_cdp,
    remove_chrome_locks,
    spawn_chrome,
)
from .browser_session import BrowserSession
from .browser_snapshot import (
    extract_ref_map,
    is_ref,
    normalize_ref,
    ref_locator,
    split_snapshot,
    take_snapshot,
)
from .browser_tabs import TabPool
from .browser_url_policy import check_navigate_url
from .browser_worker import WorkerBusy, WorkerExecutor, WorkerRestarted

# 每 tab 的 console / network / dialog 缓冲上限；WS 帧单独限量
BUFFER_MAXLEN = 1000
WS_BUFFER_MAXLEN = 500

logger = logging.getLogger(__name__)

# Default Chrome DevTools Protocol port
DEFAULT_CDP_PORT = 9222

# Tab idle timeout: auto-close tabs inactive for this many seconds (10 minutes)
TAB_IDLE_TIMEOUT = 600

# 固定 tab 池容量：浏览器就绪后预建这么多页，之后全局排队复用，页数恒定。
# 实测：全新浏览器 8 并发搜索 8/8；固定 10 页复用 30 次 30/30；池化 10 页 +
# 10 会话并发 10/10；而浏览器里挂 12 条以上「连接 + 页」时 8 并发直接 0/8
# （页面拖死渲染器后整体瘫痪），所以容量保持保守值。
MAX_TABS = 10

# 工作线程任务执行超时（秒）
_WORKER_TASK_TIMEOUT = 60
# 随机 CDP 端口的候选范围与尝试次数
_RANDOM_CDP_PORT_RANGE = (9300, 9900)
_RANDOM_CDP_PORT_TRIES = 50
# 端口释放等待的重试次数与轮询间隔（秒）
_PORT_RELEASE_RETRIES = 20
_POLL_INTERVAL_S = 0.5
# Chrome 启动等待：总上限与轮询粒度。粒度取 0.25s——Chrome 通常 1~3s 起来，
# 1s 粒度会让就绪最多晚 1s 才被发现，期间所有浏览器操作排队。
_CHROME_START_TIMEOUT_S = 20.0
_CHROME_POLL_INTERVAL_S = 0.25
_CHROME_PROGRESS_EVERY_TICKS = int(5 / _CHROME_POLL_INTERVAL_S)  # 每 5 秒打一次进度
# CDP 连接重试次数
_CDP_CONNECT_RETRIES = 3
# 页面交互超时（ms）：导航 / 前进后退刷新 / 单击与输入
_NAV_TIMEOUT_MS = 60000
_HISTORY_TIMEOUT_MS = 30000
_ACTION_TIMEOUT_MS = 10000

# 可输入/可选择的 ARIA 角色：fill/type 只接受表单类元素，避免把 text 节点
# 当成输入框后等 10 秒超时。role 缺失但元素本身 contenteditable 时由
# ensure_editable 放行。
_EDITABLE_ROLES = frozenset({"textbox", "searchbox", "combobox", "spinbutton"})
_SELECTABLE_ROLES = frozenset({"combobox", "listbox"})
# 输出文本截断上限（字符）：工具输出 / snapshot 展示
_TRUNCATE_OUTPUT_CHARS = 10000
_TRUNCATE_SNAPSHOT_CHARS = 20000
# meta 回传的 ref 上限：只保留截断后仍在正文里的 ref，避免重页面把整张表
# 写进 session JSON；Playwright 側仍保留全部 aria-ref，模型可 find 后再取。
_SNAPSHOT_META_MAX_REFS = 400
# 顺序输入按键间隔（ms）
_TYPE_DELAY_MS = 20
# 下载等待超时（ms）
_DOWNLOAD_TIMEOUT_MS = 15000
# 浏览器空闲关闭：30 分钟没有工具调用就释放 Chrome（下次调用自动重启）
IDLE_CLOSE_SECONDS = 30 * 60
_IDLE_CHECK_INTERVAL_S = 60
_SCREENSHOT_TIMEOUT_MS = 20000
# 证据截图超时（ms）：后台标签页偶发卡在渲染，不能沿用 30s 默认值白等
_EVIDENCE_SHOT_TIMEOUT_MS = 10000
# 证据包文件回执的固定顺序（只列实际写出的文件）
_EVIDENCE_FILE_ORDER = ("trace.zip", "network.har", "bodies/", "console.log",
                        "page-errors.log", "report.md", "snapshots/", "screenshots/")

# 改变页面状态的动作：结果末尾追加 Page 状态，模型不必自己再查一次
_STATEFUL_OPS = frozenset({
    "click", "fill", "type", "press", "scroll", "hover", "drag",
    "select_option", "fill_form", "upload", "go_back", "go_forward", "reload",
    "switch_tab",
})
# 需要展示响应 body 的读取类动作：进入时在 worker 线程补读缓冲里的 body。
# body 不在 response 事件回调里读（会阻塞 driver 派发、堵死 CDP，见
# _capture_response 的注释），只在真正要输出它的动作里按需读。
_BODY_READ_OPS = frozenset({"requests", "request_detail"})
# worker 等待时间必须大于操作自身超时，否则外层先抛 TimeoutError、操作仍在跑
_NAV_WORKER_TIMEOUT = _NAV_TIMEOUT_MS / 1000 + 20
_DOWNLOAD_WORKER_TIMEOUT = _DOWNLOAD_TIMEOUT_MS / 1000 + 20
# wait_for 最大等待（ms）：模型传入的 timeout 必须钳在 worker 预算以内，
# 否则 worker 先超时 → 结果被丢弃、工作线程继续被占住（后续操作全部排队超时）
_WAIT_FOR_MAX_TIMEOUT_MS = 45000
# 超时自愈：杀 Chrome 后等待 worker 从卡住的调用里退出的宽限（秒）
_RECOVERY_WORKER_GRACE_S = 8.0
# 两次自动恢复之间的最小间隔（秒），防止多个排队超时的调用反复杀 Chrome
_RECOVERY_MIN_INTERVAL_S = 10.0
# 弹窗自动处理行为：dismiss（记录后关闭）/ accept（记录后确认）
_DIALOG_BEHAVIOR = "dismiss"
# 单条 body 内联上限；超过仍可完整落入证据文件（capture 上限内）
_BODY_CAPTURE_MAX_CHARS = 64 * 1024
# 请求详情 body 读取上限（字符），超过则跳过 body
_BODY_MAX_CHARS = 4000


def _int_or_zero(value) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _redirect_chain(req) -> list[str]:
    """返回重定向前的 URL 链（最近 5 跳）。"""
    chain: list[str] = []
    prev = getattr(req, "redirected_from", None)
    while prev is not None and len(chain) < 5:
        chain.append(prev.url)
        prev = getattr(prev, "redirected_from", None)
    return list(reversed(chain))


def _on_ws_frame(buf: deque, direction: str, payload, url: str = "") -> None:
    try:
        if isinstance(payload, bytes):
            text = payload.decode("utf-8", errors="replace")
        else:
            text = str(payload)
        buf.append({"direction": direction, "url": url,
                    "payload": text[:2000], "ts": time.time()})
    except Exception:
        pass


def _route_logged(buf, req) -> bool:
    """route mock/abort 已手工记过同一 Request 时，避免 response/requestfailed 重复。"""
    try:
        rid = id(req)
        return any(e.get("_req_id") == rid and e.get("route_action")
                   for e in list(buf)[-32:])
    except Exception:  # noqa: BLE001
        return False


def _log_route(buf, req, action: str, *, status: int = 0,
               headers: dict | None = None, body: str = "") -> None:
    """把 route 的合成响应/中断记进网络缓冲（这些事件不一定走到 page 监听器）。"""
    if buf is None:
        return
    try:
        entry: dict = {
            "method": req.method,
            "url": req.url,
            "status": status,
            "ts": time.time(),
            "route_action": action,
            "_req_id": id(req),
        }
        try:
            entry["resource_type"] = req.resource_type
        except Exception:  # noqa: BLE001
            pass
        try:
            entry["req_headers"] = dict(req.headers)
        except Exception:  # noqa: BLE001
            pass
        if headers:
            entry["resp_headers"] = dict(headers)
        if body:
            entry["body_text"] = str(body)[:_BODY_MAX_CHARS]
        if action == "abort":
            entry["failure"] = "route aborted"
        buf.append(entry)
    except Exception:  # noqa: BLE001
        pass


def _capture_failed_request(buf: deque, req) -> None:
    """requestfailed 不会产生 response，单独记一条，供失败筛选。"""
    if _route_logged(buf, req):
        return
    try:
        entry: dict = {
            "method": req.method,
            "url": req.url,
            "status": 0,
            "failure": str(req.failure or "failed"),
            "ts": time.time(),
        }
        try:
            entry["resource_type"] = req.resource_type
        except Exception:
            pass
        try:
            entry["req_headers"] = dict(req.headers)
        except Exception:
            pass
        try:
            entry["req_body"] = (req.post_data or "")[:_BODY_MAX_CHARS]
        except Exception:
            pass
        try:
            entry["redirect_chain"] = _redirect_chain(req)
        except Exception:
            pass
        buf.append(entry)
    except Exception:
        pass


def _url_matches(url: str, pattern: str) -> bool:
    try:
        return re.search(pattern, url, re.IGNORECASE) is not None
    except re.error:
        return pattern.lower() in url.lower()


def _route_pattern(pattern: str) -> str:
    """路由 glob 归一化：未以 ``*`` 收尾且不含 ``?`` 时补 ``*``。

    Playwright 的 URL glob 锚定整串，``**/x.json`` 不匹配 ``x.json?query=1``；
    路由语义是命中该路径的请求，查询串不应让匹配落空。
    """
    p = (pattern or "").strip()
    if not p or p.endswith("*") or "?" in p:
        return p
    return p + "*"


def _load_storage_state(path: str) -> tuple[list[dict], dict[str, dict[str, str]]]:
    """读取并校验 storage_state JSON；返回 (cookies, {origin: {key: value}})。

    只取 cookies 与 origins：导入不再交给 Playwright 的
    ``new_context(storage_state=...)``，因为它在恢复 localStorage 时会自动开页
    导航每个 origin，遇到会拖垮浏览器的站点（实测 https://ntp.msn.cn 令 Edge
    崩溃）会把整个共享浏览器连接带死。
    """
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except OSError as e:
        raise ValueError(f"cannot read storage state file: {e}") from e
    except json.JSONDecodeError as e:
        raise ValueError(f"storage state is not valid JSON: {e}") from e
    if not isinstance(data, dict):
        raise ValueError("storage state must be a JSON object")
    raw_cookies = data.get("cookies") or []
    raw_origins = data.get("origins") or []
    if not isinstance(raw_cookies, list) or not isinstance(raw_origins, list):
        raise ValueError("'cookies' and 'origins' must be arrays")
    cookies = [c for c in raw_cookies if isinstance(c, dict) and c.get("name")]
    origins: dict[str, dict[str, str]] = {}
    for item in raw_origins:
        if not isinstance(item, dict):
            continue
        origin = str(item.get("origin") or "").strip()
        if not origin.startswith(("http://", "https://")):
            continue
        entries = item.get("localStorage")
        if not isinstance(entries, list):
            continue
        kv: dict[str, str] = {}
        for entry in entries:
            if not isinstance(entry, dict) or not entry.get("name"):
                continue
            kv[str(entry["name"])] = str(entry.get("value", ""))
        if kv:
            origins[origin] = kv
    return cookies, origins


def _local_storage_init_script(origins: dict[str, dict[str, str]]) -> str:
    """生成按 origin 延迟补写 localStorage 的 init script。

    只在元素缺失时写入、不主动导航任何站点：避免导入流程经过 Playwright 的
    storage_state 内部导航，站点自己更新后的值也不会被覆盖。
    """
    payload = json.dumps(origins, ensure_ascii=True)
    return (
        "(() => {\n"
        "  try {\n"
        f"    const data = {payload};\n"
        "    const entries = data[location.origin];\n"
        "    if (!entries) return;\n"
        "    for (const [k, v] of Object.entries(entries)) {\n"
        "      try {\n"
        "        if (localStorage.getItem(k) === null) localStorage.setItem(k, v);\n"
        "      } catch (e) {}\n"
        "    }\n"
        "  } catch (e) {}\n"
        "})();"
    )


def _status_matches(status: int, expr: str) -> bool:
    """状态筛选：failed / 4xx / 500 / 200-299。"""
    expr = (expr or "").strip().lower()
    if expr == "failed":
        return status == 0
    if len(expr) == 3 and expr.endswith("xx") and expr[0].isdigit():
        base = int(expr[0]) * 100
        return base <= status < base + 100
    if "-" in expr:
        lo, _, hi = expr.partition("-")
        try:
            return int(lo) <= status <= int(hi)
        except ValueError:
            return False
    try:
        return status == int(expr)
    except ValueError:
        return False


# 存储键与 cookie 名共用的敏感词：同一名字在不同 kind 下应得到同一判定
# （此前 storage 认 "session"、cookie 认 "sess"，tt_sess 在 localStorage 明文、
# 在 cookie 里却被掩码）。
_SENSITIVE_NAME_TOKENS = (
    "token", "auth", "jwt", "session", "sess", "secret", "password",
    "passwd", "csrf", "xsrf", "sso", "login",
)


def _storage_sensitive(key: str) -> bool:
    lowered = key.lower()
    if any(token in lowered for token in _SENSITIVE_NAME_TOKENS):
        return True
    # "key" 只在它是完整词（api_key / access-key / key）时才视为凭证；
    # 否则 fxkey、monkey 之类普通键也会被误掩码。
    return bool(re.search(r"(^|[_-])(api_?)?key$", lowered))


_SENSITIVE_HEADERS = frozenset({
    "authorization", "cookie", "set-cookie", "x-api-key",
    "proxy-authorization", "x-auth-token",
})


def _redact_headers(headers) -> dict:
    if not isinstance(headers, dict):
        return {}
    return {
        k: ("***" if str(k).lower() in _SENSITIVE_HEADERS else v)
        for k, v in headers.items()
    }


def release_browser_session(session_id: str) -> None:
    """runner 结束时释放该会话的浏览器连接/worker（幂等，异常不影响收尾）。"""
    if not session_id:
        return
    try:
        get_service().release_session(str(session_id))
    except Exception:
        pass


def _har_headers(headers) -> list[dict]:
    if not isinstance(headers, dict):
        return []
    return [{"name": str(k), "value": str(v)}
            for k, v in _redact_headers(headers).items()]


def _png_size(path: str) -> tuple[int, int] | None:
    """读 PNG 的 IHDR 得到像素尺寸；文件不存在或非 PNG 返回 None。"""
    try:
        with open(path, "rb") as f:
            head = f.read(24)
        if head[:8] == b"\x89PNG\r\n\x1a\n":
            return struct.unpack(">II", head[16:24])
    except Exception:  # noqa: BLE001 —— 只用于报告标注，读不到就不写尺寸
        pass
    return None


def _write_evidence_files(path: str, *, tab: int, requests: list[dict],
                          console: list, page_errors: list[dict],
                          ws: list[dict], page, has_trace: bool = False,
                          focus_restore_page=None,
                          notes: list[str] | None = None,
                          ) -> tuple[set[str], list[str]]:
    """把当前缓冲写成证据文件；失败不抛出（证据缺失不应让工具失败）。

    focus_restore_page：整页截图连续超时后，临时把证据页切到前台重试，
    成功后切回该页（后台标签页没有合成帧，切前台是唯一稳定的整页截图方式）。
    notes：回退/截断等需要写进工具回执的说明。
    返回 (已写出的文件, 未能写出的文件)，供 report.md 与工具回执如实标注。
    """
    written: set[str] = {"trace.zip"} if has_trace else set()
    missing: list[str] = []
    shot_note = ""
    # chrome-extension:// 是浏览器扩展自身流量，不属于被测页面；数量在报告里注明
    raw_requests = requests
    requests = [r for r in raw_requests
                if not str(r.get("url", "")).startswith("chrome-extension://")]
    hidden_ext = len(raw_requests) - len(requests)
    try:
        entries = []
        for r in requests:
            entries.append({
                "startedDateTime": time.strftime(
                    "%Y-%m-%dT%H:%M:%S", time.localtime(float(r.get("ts") or 0))),
                "request": {
                    "method": r.get("method"),
                    "url": r.get("url"),
                    "headers": _har_headers(r.get("req_headers")),
                    "postData": {"text": r.get("req_body")} if r.get("req_body") else None,
                },
                "response": {
                    "status": r.get("status"),
                    "headers": _har_headers(r.get("resp_headers")),
                    "content": {"text": r.get("body_text") or ""},
                },
                "time": (r.get("timing") or {}).get("responseEnd", 0),
                "_failure": r.get("failure"),
                "_resourceType": r.get("resource_type"),
            })
        with open(os.path.join(path, "network.har"), "w", encoding="utf-8") as f:
            json.dump({"log": {"version": "1.2", "entries": entries}},
                      f, ensure_ascii=False, indent=2)
        bodies_dir = os.path.join(path, "bodies")
        os.makedirs(bodies_dir, exist_ok=True)
        for i, r in enumerate(requests):
            if not r.get("body_text"):
                continue
            with open(os.path.join(bodies_dir, f"{i}.txt"), "w",
                      encoding="utf-8") as f:
                f.write(str(r["body_text"]))
        written.add("bodies/")
        written.add("network.har")
    except Exception as exc:  # noqa: BLE001 —— 失败要写进报告，不能静默
        missing.append(f"network.har（{type(exc).__name__}: {exc}）")
    try:
        lines = []
        for item in console:
            t, m = item[0], item[1]
            ts = item[2] if len(item) > 2 else None
            stamp = time.strftime("%H:%M:%S", time.localtime(ts)) if ts else ""
            lines.append(f"{stamp} [{t}] {m}")
        with open(os.path.join(path, "console.log"), "w", encoding="utf-8") as f:
            f.write("\n".join(lines))
        written.add("console.log")
    except Exception as exc:  # noqa: BLE001
        missing.append(f"console.log（{type(exc).__name__}: {exc}）")
    try:
        with open(os.path.join(path, "page-errors.log"), "w", encoding="utf-8") as f:
            for err in page_errors:
                f.write(f"{err.get('name')}: {err.get('message')}\n")
                f.write(f"{err.get('stack') or ''}\n\n")
        written.add("page-errors.log")
    except Exception as exc:  # noqa: BLE001
        missing.append(f"page-errors.log（{type(exc).__name__}: {exc}）")
    try:
        snap_dir = os.path.join(path, "snapshots")
        os.makedirs(snap_dir, exist_ok=True)
        with open(os.path.join(snap_dir, f"tab-{tab}.txt"), "w", encoding="utf-8") as f:
            f.write(page.aria_snapshot(mode="ai",
                                       timeout=_EVIDENCE_SHOT_TIMEOUT_MS))
        written.add("snapshots/")
    except Exception as exc:  # noqa: BLE001 —— 失败要写进报告，不能静默
        missing.append(f"snapshots（{type(exc).__name__}: {exc}）")
    try:
        shot_dir = os.path.join(path, "screenshots")
        os.makedirs(shot_dir, exist_ok=True)
        shot_path = os.path.join(shot_dir, f"tab-{tab}.png")

        def _shoot(full_page: bool) -> None:
            page.screenshot(path=shot_path, full_page=full_page,
                            timeout=_EVIDENCE_SHOT_TIMEOUT_MS)

        def _shoot_full_with_focus() -> bool:
            """后台页整页截图无合成帧；临时切前台再截，成功后把原页面切回来。"""
            if focus_restore_page is None:
                return False
            try:
                page.bring_to_front()
            except Exception:  # noqa: BLE001
                return False
            try:
                _shoot(True)
                return True
            except Exception:  # noqa: BLE001
                return False
            finally:
                if focus_restore_page is not page:
                    try:
                        focus_restore_page.bring_to_front()
                    except Exception:  # noqa: BLE001 —— 切不回前台不影响证据
                        pass

        try:
            _shoot(True)
        except Exception:  # noqa: BLE001 —— 后台页首轮偶发超时，再试一次
            try:
                _shoot(True)
            except Exception:  # noqa: BLE001
                if not _shoot_full_with_focus():
                    # 最终兜底：可视区截图；长页会截断，必须写进报告与回执。
                    _shoot(False)
                    size = _png_size(shot_path)
                    dims = f" {size[0]}×{size[1]}" if size else ""
                    scroll_height = 0
                    try:
                        scroll_height = int(page.evaluate(
                            "document.documentElement.scrollHeight") or 0)
                    except Exception:  # noqa: BLE001
                        pass
                    shot_note = f"screenshots/（可视区回退{dims}"
                    if size and scroll_height > size[1]:
                        shot_note += f"，页面高 {scroll_height}，长页可能截断"
                    shot_note += "）"
                    if notes is not None:
                        notes.append(shot_note)
        written.add("screenshots/")
    except Exception as exc:  # noqa: BLE001 —— 后台标签页截图可能失败，需可见
        missing.append(f"screenshots（{type(exc).__name__}: {exc}）")
    try:
        with open(os.path.join(path, "report.md"), "w", encoding="utf-8") as f:
            f.write("# 浏览器证据\n\n")
            f.write(f"- 时间：{time.strftime('%Y-%m-%d %H:%M:%S')}\n")
            f.write(f"- URL：{page.url}\n")
            f.write(f"- 标题：{page.title()}\n")
            failed = sum(1 for r in requests
                         if r.get("failure") or r.get("status") == 0)
            hidden_note = f"；已隐藏扩展请求 {hidden_ext}" if hidden_ext else ""
            f.write(f"- 网络请求：{len(requests)}（failed: {failed}{hidden_note}）\n")
            f.write(f"- Console：{len(console)} 条\n")
            f.write(f"- PageError：{len(page_errors)} 条\n")
            f.write(f"- WebSocket 帧：{len(ws)} 条\n")
            f.write("\n## 文件\n\n")
            if has_trace:
                f.write("- `trace.zip`：Playwright trace\n")
            if "network.har" in written:
                f.write("- `network.har`：网络请求（HAR 结构）\n")
            if "bodies/" in written:
                f.write("- `bodies/`：响应正文（按 HAR 条目序号命名）\n")
            if "console.log" in written:
                f.write("- `console.log`：Console 输出\n")
            if "page-errors.log" in written:
                f.write("- `page-errors.log`：页面异常\n")
            if "snapshots/" in written:
                f.write("- `snapshots/`\n")
            if "screenshots/" in written:
                f.write(f"- `{shot_note or 'screenshots/'}`\n")
            if missing:
                f.write("\n## 缺失\n\n")
                for item in missing:
                    f.write(f"- {item}\n")
        written.add("report.md")
    except Exception as exc:  # noqa: BLE001
        missing.append(f"report.md（{type(exc).__name__}: {exc}）")
    return written, missing


def _capture_failure_evidence(service, page, tab: int, base_dir: str) -> str:
    """断言失败时保存截图/快照/最近网络与 console，供报告引用。"""
    stamp = time.strftime("%Y%m%d-%H%M%S")
    path = os.path.join(base_dir, ".cili", "browser", "evidence",
                        f"{stamp}-verify-fail")
    try:
        os.makedirs(os.path.join(path, "bodies"), exist_ok=True)
        _write_evidence_files(
            path,
            tab=tab,
            requests=list(service._request_buffers.get(tab) or [])[-50:],
            console=list(service._console_buffers.get(tab) or [])[-50:],
            page_errors=list(service._page_error_buffers.get(tab) or []),
            ws=list(service._ws_buffers.get(tab) or [])[-50:],
            page=page,
        )
    except Exception:
        pass
    return path


def _status_counts(reqs: list[dict]) -> dict[str, int]:
    counts = {"2xx": 0, "3xx": 0, "4xx": 0, "5xx": 0, "failed": 0}
    for r in reqs:
        if r.get("failure") or r.get("status") == 0:
            counts["failed"] += 1
            continue
        status = int(r.get("status") or 0)
        if 200 <= status < 300:
            counts["2xx"] += 1
        elif 300 <= status < 400:
            counts["3xx"] += 1
        elif 400 <= status < 500:
            counts["4xx"] += 1
        elif 500 <= status < 600:
            counts["5xx"] += 1
    return counts


class RefNotActionable(ValueError):
    """ref 指向的元素不支持所请求的动作（如对文本节点 fill）。"""


def ensure_actionable(entry: dict, ref: str, allowed: frozenset[str], action: str) -> None:
    # ref 由 AI 快照分配，role 仅作提示；真正的可编辑性由 ensure_editable 兜底。
    role = entry.get("role") or ""
    if role not in allowed:
        kind = f"{role} element" if role else "non-editable element"
        raise RefNotActionable(
            f"ref '{ref}' points to a {kind}, which cannot be used for {action}. "
            "Run 'snapshot' again and pick a textbox/combobox ref."
        )


def ensure_selectable(loc, ref: str, action: str) -> None:
    """选择器/ref 指向的必须是 <select> 或 combobox/listbox 角色。"""
    try:
        ok = loc.evaluate(
            "el => el.tagName === 'SELECT' || "
            "['combobox', 'listbox'].includes(el.getAttribute('role'))",
            timeout=1000,
        )
    except Exception:  # noqa: BLE001 —— 元素不存在/过期时直接按不可选处理
        ok = False
    if not ok:
        raise RefNotActionable(
            f"ref '{ref}' does not point to a select/combobox element, "
            f"which cannot be used for {action}."
        )


def _is_editable_element(loc) -> bool:
    try:
        # 短超时：ref 过期/元素不存在时最多等 1s，不能退回默认 30s——
        # 浏览器动作跑在单线程 worker 上，等满会拖住整队调用。
        return bool(loc.evaluate(
            """el => {
                if (el.isContentEditable) return true;
                if (el.tagName === 'TEXTAREA') return true;
                if (el.tagName !== 'INPUT') return false;
                return !['button', 'submit', 'reset', 'checkbox', 'radio',
                        'file', 'image', 'range', 'color', 'hidden'].includes(el.type);
            }""",
            timeout=1000,
        ))
    except Exception:  # noqa: BLE001
        return False


def ensure_editable(loc, entry: dict, ref: str, action: str) -> None:
    """输入类动作的门：role 不在白名单时，再按元素自身是否可编辑放行。

    aria snapshot 会把不带 role 的 div[contenteditable] 渲染成普通 text 行，
    仅凭 role 判断会把这类富文本编辑器一起挡掉；这里拿到元素后用
    isContentEditable 兜底。CSS 选择器没有 role 信息，直接按元素类型判断。
    """
    if entry.get("role") == "selector":
        if _is_editable_element(loc):
            return
        raise RefNotActionable(
            f"selector '{ref}' does not point to an editable element, "
            f"which cannot be used for {action}."
        )
    try:
        ensure_actionable(entry, ref, _EDITABLE_ROLES, action)
        return
    except RefNotActionable:
        pass
    if _is_editable_element(loc):
        return
    ensure_actionable(entry, ref, _EDITABLE_ROLES, action)


def _cookie_sensitive(name: str, http_only: bool) -> bool:
    """登录态/会话类 cookie：默认隐藏值，避免把可复用凭证交给模型。"""
    lname = (name or "").strip().lower()
    if lname in {"_u", "muid", "mspauth", ".msa.auth", "msa"}:
        return True
    if http_only:
        return True
    if any(token in lname for token in _SENSITIVE_NAME_TOKENS):
        return True
    return bool(re.search(
        r"(api[_-]?key|^__secure-|^__host-|connect\.sid|jsessionid)",
        lname,
    ))


def _url_origin(url: str) -> str:
    """返回 http(s) 的 scheme://host:port；非法/非 http(s) 返回空串。"""
    try:
        parsed = urlparse(url or "")
    except Exception:
        return ""
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return ""
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    return f"{parsed.scheme}://{parsed.hostname.lower()}:{port}"


def _cookie_host(url: str) -> str:
    try:
        return (urlparse(url or "").hostname or "").lower()
    except Exception:
        return ""


# BrowserService 上按会话隔离的状态名 → BrowserSession 字段。
# 通过 __getattr__/__setattr__ 代理，方法体无需改动，也不会被多个 worker 线程
# 共享同一份全局状态。
_SESSION_ATTR_MAP = {
    "_playwright": "playwright",
    "_browser": "browser",
    "_context": "context",
    "_external_cdp": "external_cdp",
    "_tabs": "tabs",
    "_snapshot_refs": "snapshot_refs",
    "_snapshot_gen": "snapshot_gen",
    "_doc_generation": "doc_generation",
    "_console_buffers": "console_buffers",
    "_request_buffers": "request_buffers",
    "_dialog_buffers": "dialog_buffers",
    "_page_error_buffers": "page_error_buffers",
    "_ws_buffers": "ws_buffers",
    "_listener_pages": "listener_pages",
    "_tab_contexts": "tab_contexts",
    "_extra_contexts": "extra_contexts",
    "_evidence_dir": "evidence_dir",
    "_approved_origins": "approved_origins",
}


def _nav_worker_timeout(timeout_ms: int) -> float:
    """navigate 的 worker 预算：随调用方 timeout_ms 放大，至少保留默认值。

    固定预算会让显式传入的大 timeout_ms（如 180s）在 80s 就被 worker 截断，
    用户请求的等待时间从未生效。
    """
    return max(_NAV_WORKER_TIMEOUT, timeout_ms / 1000 + 20)


class BrowserService:
    """全局浏览器服务 — 管理唯一的 Playwright 实例和 Chrome 进程。

    生命周期：
    - start(): 设置标志位（Playwright 延迟到首次操作时启动）
    - stop(): 完整清理（断连接 -> 停 Playwright -> 杀 Chrome）
    - disconnect(): 仅断连接，保持 Chrome 运行

    线程安全：所有公共操作通过专用线程执行，避免 greenlet 线程绑定问题
    """

    def __init__(self):
        # 会话状态容器必须最先建立：下面所有 _SESSION_ATTR_MAP 中的赋值都会
        # 通过 __setattr__ 落到当前会话（默认会话）。
        object.__setattr__(self, "_sessions", {})
        object.__setattr__(self, "_sessions_lock", threading.RLock())
        object.__setattr__(self, "_session_local", threading.local())
        object.__setattr__(self, "_default_session_key", "default")
        object.__setattr__(self, "_chrome_lock", threading.RLock())
        object.__setattr__(self, "_recovering_sessions", set())
        object.__setattr__(self, "_last_recovery_by_session", {})

        # Playwright 连接（所有会话共享同一条，见 _session_for）
        self._playwright = None
        self._browser = None
        self._context = None

        # 固定容量 Tab 池：页码分配/回收、空闲过期（见 core.browser.browser_tabs）
        self._tabs = TabPool(max_tabs=MAX_TABS)

        # Chrome 进程（全局唯一）
        self._chrome_process: subprocess.Popen | None = None

        # CDP 调试端口（默认 9222；被外部进程/非本项目 Chrome 占用时切换到随机端口）
        self._cdp_port: int = DEFAULT_CDP_PORT
        # 当前连接是否接到用户自己的 CDP 浏览器（外部附着）：reset 时不能 close 掉它
        self._external_cdp: bool = False

        # 线程安全
        self._lock = threading.Lock()

        # 状态
        self._running = False
        # 最近一次 Playwright 启动失败的原始异常（工具回执带上真实原因）
        self._pw_start_error = ""
        # 毒化线程的后台换代（同一时刻只允许一个）
        self._rebuild_lock = threading.Lock()
        self._rebuild_thread: threading.Thread | None = None

        # 项目路径
        self._project_root = str(project_root())

        # Chrome profile 目录（缓存避免重复拼接）
        self._chrome_profile_dir = os.path.join(self._project_root, "data", "deps", "browser")

        # 环境变量（用于 Chrome 启动）
        self._env = os.environ.copy()

        # 专用工作线程在共享会话创建时建立（全进程一个）。

        # ref 定位：(tab_index, frame_index) → {ref: {ref, role, name}}；
        # frame_index None/0 均归一为主 frame（None 为默认主 frame 上下文）。
        # ref 由 Playwright 原生 AI 快照分配，定位走 aria-ref=。
        self._snapshot_refs: dict[tuple[int, int | None], dict[str, dict]] = {}
        # 文档代际：主 frame 每次导航 +1；快照记录当时的代际，旧代际的 ref 拒绝使用
        self._doc_generation: dict[int, int] = {}
        self._snapshot_gen: dict[tuple[int, int | None], int] = {}
        # console / 网络请求 / dialog 缓冲：tab_index → deque[(type, text)] /
        # deque[dict]（请求详情）/ deque[(type, message)]
        self._console_buffers: dict[int, deque] = {}
        self._request_buffers: dict[int, deque] = {}
        self._dialog_buffers: dict[int, deque] = {}
        self._page_error_buffers: dict[int, deque] = {}
        self._ws_buffers: dict[int, deque] = {}
        # 已挂监听器的 page（按 id(page) 去重）
        self._listener_pages: set[int] = set()
        # 额外隔离 context：id → context；tab → 所属 context（默认 context 不登记）
        self._extra_contexts: dict[str, object] = {}
        self._tab_contexts: dict[int, object] = {}
        # 证据目录（browser_evidence 设置），capture 回调据此落 body 文件
        self._evidence_dir: str | None = None

        # 自愈状态：工作线程卡死（被原生弹窗/渲染器阻塞的 sync 调用占住）时，
        # 杀 Chrome 让卡住的调用失败；仍未退出则换代重建 worker
        self._recovery_lock = threading.Lock()
        # 恢复是全局操作：同一时刻只允许一场恢复真正执行，否则多个会话同时
        # 超时会把共享 Chrome 来回杀/重启，撕成不可恢复状态。
        self._recovery_serial = threading.Lock()
        self._recovering = False
        self._last_recovery_ts = 0.0
        self._stopping = False

        # 空闲关闭：记录最近一次浏览器操作与在途操作数，避免 30 分钟无调用后
        # 把 Chrome 长期挂在后台。
        self._last_activity_ts = time.monotonic()
        self._active_ops = 0
        self._ops_lock = threading.Lock()
        self._idle_stop = threading.Event()
        self._idle_thread: threading.Thread | None = None

    # ─── 会话状态代理 ───────────────────────────────────────────

    def __getattr__(self, name):
        mapped = _SESSION_ATTR_MAP.get(name)
        if mapped is None or "_session_local" not in self.__dict__:
            raise AttributeError(name)
        return getattr(self._read_session(), mapped)

    def __setattr__(self, name, value):
        mapped = _SESSION_ATTR_MAP.get(name)
        if mapped is not None and "_session_local" in self.__dict__:
            setattr(self._write_session(), mapped, value)
        else:
            object.__setattr__(self, name, value)

    def _read_session(self) -> BrowserSession:
        sess = getattr(self._session_local, "session", None)
        if sess is None:
            sess = self._session_for(self._current_session_key())
            self._session_local.session = sess
        return sess

    def _write_session(self) -> BrowserSession:
        return self._read_session()

    def _session_for(self, key: str) -> BrowserSession:
        """返回共享的浏览器状态容器（所有会话同一条连接、同一个固定页池）。

        为什么不再每会话一条连接：页面 target 虽能被多条 Playwright 连接
        看到，但一条连接在页上装的 ``page.route``（SSRF 守卫）会让**别的
        连接**对该页的导航永久超时（实测 ERR_ABORTED / 20s 超时）。页池因此
        只能由唯一连接独占，所有会话的浏览器操作串行到同一条 worker。调用方
        传入的 ``key`` 仅用于日志与诊断归属。
        """
        sessions = object.__getattribute__(self, "_sessions")
        with object.__getattribute__(self, "_sessions_lock"):
            shared = sessions.get(self._default_session_key)
            if shared is None:
                shared = BrowserSession(self._default_session_key)
                shared.tabs = TabPool(max_tabs=MAX_TABS)
                sess_ref = shared
                shared.worker = WorkerExecutor(
                    name="BrowserService",
                    task_timeout=_WORKER_TASK_TIMEOUT,
                    on_timeout=lambda reason: self._schedule_recovery(reason),
                    before_task=lambda s=sess_ref: self._run_before_task(s),
                )
                sessions[self._default_session_key] = shared
            return shared

    def _run_before_task(self, sess: BrowserSession) -> None:
        self._session_local.session = sess
        self._cleanup_expired_tabs()

    def _remember_session_tab(self, tab_index: int) -> None:
        """记录本会话最近使用的 tab（池跨会话共享，按会话回退定位）。"""
        self._read_session().session_tabs[self._current_session_key()] = tab_index
        self._tabs.active = tab_index

    def _session_tab(self) -> int | None:
        """本会话最近使用的 tab（无效/已关返回 None）。"""
        idx = self._read_session().session_tabs.get(self._current_session_key())
        if idx is None:
            return None
        entry = self._page_pool.get(idx)
        if not entry:
            return None
        try:
            return None if entry[0].is_closed() else idx
        except Exception:
            return None

    @contextmanager
    def session_scope(self, key: str | None = None):
        """在调用线程标注本次浏览器操作属于哪个 cili 会话。"""
        prev = getattr(self._session_local, "key", None)
        self._session_local.key = key or self._default_session_key
        try:
            yield
        finally:
            self._session_local.key = prev

    def _current_session_key(self) -> str:
        return getattr(self._session_local, "key", None) or self._default_session_key

    @property
    def _worker(self) -> WorkerExecutor:
        return self._read_session().worker

    # 标签页池状态（测试与工具只读/整体替换）
    @property
    def _page_pool(self) -> dict[int, tuple]:
        return self._tabs.pages

    @_page_pool.setter
    def _page_pool(self, value: dict[int, tuple]) -> None:
        if getattr(self, "_tabs", None) is None:
            self._tabs = TabPool(max_tabs=MAX_TABS)
        self._tabs.pages = value

    @property
    def _next_tab_index(self) -> int:
        return self._tabs.next_index

    @_next_tab_index.setter
    def _next_tab_index(self, value: int) -> None:
        if getattr(self, "_tabs", None) is None:
            self._tabs = TabPool(max_tabs=MAX_TABS)
        self._tabs.next_index = value

    @property
    def _free_tab_indices(self) -> list[int]:
        return self._tabs.free

    @_free_tab_indices.setter
    def _free_tab_indices(self, value: list[int]) -> None:
        if getattr(self, "_tabs", None) is None:
            self._tabs = TabPool(max_tabs=MAX_TABS)
        self._tabs.free = value

    @property
    def _active_tab_index(self) -> int | None:
        return self._tabs.active

    @_active_tab_index.setter
    def _active_tab_index(self, value: int | None) -> None:
        if getattr(self, "_tabs", None) is None:
            self._tabs = TabPool(max_tabs=MAX_TABS)
        self._tabs.active = value

    # ==================== 生命周期方法 ====================

    @property
    def _worker_thread(self) -> threading.Thread | None:
        """当前工作线程（测试与自愈流程只读）。"""
        return self._worker.thread

    @property
    def _worker_generation(self) -> int:
        """工作线程代号（每次换代 +1；测试与自愈流程只读）。"""
        return self._worker.generation

    def _start_worker_thread(self) -> None:
        """启动专用工作线程；每次启动分配新队列与代号（换代）。"""
        self._worker.ensure_started()

    def _run_in_worker(self, func, *args, timeout: float | None = None,
                       session_key: str | None = None, recover: bool = True,
                       **kwargs):
        """在共享浏览器工作线程中执行函数（全进程一个 Playwright 连接）。

        ``recover=False`` 用于清理类调用（会话释放）：超时只放弃本次结果，
        不触发全局恢复（恢复会杀掉共享 Chrome 并作废所有会话的页面）。
        """
        key = session_key or self._current_session_key()
        sess = self._session_for(key)

        def _scoped():
            self._session_local.session = sess
            self._session_local.key = key
            return func(*args, **kwargs)

        self._last_activity_ts = time.monotonic()
        with self._ops_lock:
            self._active_ops += 1
        try:
            return sess.worker.submit(_scoped, timeout=timeout,
                                      notify_timeout=recover)
        finally:
            with self._ops_lock:
                self._active_ops -= 1
            self._last_activity_ts = time.monotonic()

    # ─── 超时自愈（原生弹窗/渲染器阻塞导致工作线程卡死）────────────────

    def _schedule_recovery(self, reason: str, session_key: str | None = None) -> None:
        """异步恢复卡死的会话（流程见 ``_recover``）。

        恢复以「杀掉共享 Chrome」为前提——这是唯一能打断阻塞中 sync 调用的
        手段，因此同一浏览器的其他会话页面也会失效。同一会话在冷却窗口内
        只恢复一次。
        """
        key = session_key or self._current_session_key()
        if self._stopping:
            return
        with self._recovery_lock:
            now = time.time()
            if key in self._recovering_sessions:
                return
            if (now - self._last_recovery_by_session.get(key, 0.0)
                    < _RECOVERY_MIN_INTERVAL_S):
                return
            self._recovering_sessions.add(key)
            self._last_recovery_by_session[key] = now
            self._last_recovery_ts = now
            self._recovering = True
        threading.Thread(
            target=self._recover,
            args=(reason, key),
            name=f"BrowserService-Recovery-{key}",
            daemon=True,
        ).start()

    def _recovery_block_result(self, operation_name: str,
                               exc: BaseException | None = None) -> ToolResult | None:
        """恢复进行中时快速失败：排队等恢复毫无意义，只会拖满自己的预算。

        恢复要杀 Chrome 并重启它，期间任何操作都注定失败；以前这些调用会
        排进卡死的 worker 队列，60s 后报「页面被弹窗卡住」——把复位误报成
        页面故障。这里直接说明原因，让调用方几秒后重试即可。
        """
        # 连接与页池是进程级共享的：任一会话触发恢复时所有会话的操作都该快速失败
        if not getattr(self, "_recovering_sessions", set()):
            return None
        elapsed = max(0.0, time.time() - getattr(self, "_last_recovery_ts", 0.0))
        detail = f" ({exc})" if exc else ""
        return ToolResult(
            f"Browser {operation_name} did not run: the browser is being recovered "
            f"(started {elapsed:.0f}s ago){detail}.\n"
            "Recovery restarts the shared Chrome (all tabs are gone). Retry the call "
            "in a few seconds — it will reconnect automatically.",
            error=True,
        )

    def _recover(self, reason: str, session_key: str) -> None:
        """复位超时会话：打断卡死的调用，换代 worker，作废连接与 tab 池。

        Playwright sync 调用一旦在协议层阻塞（原生弹窗/冻结渲染器），外部无法
        中断它——只能让它的对端消失。所以这里必须**杀掉 Chrome 进程**：仅把
        ``sess.playwright`` 置 None 再换代，新线程仍会连回同一个卡死的 CDP
        连接，第二次调用照旧超时（实测 60s 连续两次，只有手动 reset 能恢复）。

        代价是共享 Chrome 被重启，其他会话的页面一并消失；它们下一次操作会
        自动重连。卡死已经意味着共享浏览器不可用，这比反复超时更可接受。
        """
        sess = self._session_for(session_key)
        try:
            # 恢复是全局操作（杀共享 Chrome + 全套换代），多个会话同时超时
            # 会各自起一个恢复线程。若不加互斥，它们会同时 _kill_chrome_internal
            # 并各自换代，把浏览器服务撕成不可恢复状态（实测 8 会话并发全崩后
            # 连单次导航都超时）。用非阻塞锁：后到者看到已有恢复在跑就直接跳过，
            # 因为那次恢复已经把 Chrome 换掉，本会话只需等下一条指令重连。
            if not self._recovery_serial.acquire(blocking=False):
                logger.info(
                    f"[BrowserService] 恢复会话 {session_key} 跳过："
                    "另一场恢复正在进行（共享 Chrome 将被统一替换）"
                )
                return
            try:
                self._recover_serial(sess, session_key, reason)
            finally:
                self._recovery_serial.release()
        finally:
            with self._recovery_lock:
                self._recovering_sessions.discard(session_key)
                if not self._recovering_sessions:
                    self._recovering = False

    def _recover_serial(self, sess, session_key: str, reason: str) -> None:
        """真正执行恢复（调用方已持有 ``_recovery_serial``）。"""
        logger.warning(
            f"[BrowserService] 恢复会话 {session_key}（{reason}）"
        )
        sess.recoveries += 1
        worker = sess.worker
        thread = worker.thread

        # 1) 杀 Chrome：这是唯一能打断阻塞中的 sync 调用的手段。
        killed = self._kill_chrome_internal()
        if not killed and thread is not None:
            # 杀不到（外部附着的用户浏览器）：只能寄希望于 join 让线程退出。
            logger.warning(
                f"[BrowserService] 会话 {session_key} 卡死但未找到本项目 Chrome "
                "进程（可能是外部附着），无法主动打断"
            )

        # 2) 让旧线程在 Chrome 消失后自行抛错退出；超时则放弃（daemon）。
        if thread is not None:
            thread.join(timeout=_RECOVERY_WORKER_GRACE_S)
            if thread.is_alive():
                logger.warning(
                    f"[BrowserService] 会话 {session_key} 旧 worker 仍存活，"
                    "放弃该线程（daemon），由 OS 回收"
                )

        # 3) 换代。连接与页池是共享的：杀掉 Chrome 后（或外部附着无法打断时）
        #    统一换代唯一的共享 worker，下一次操作会重新连接并预建池。
        #    这里是超时自愈：worker 正卡死，投递 stop 只会白等，直接换代。
        self._restart_worker(stop_playwright=False)

    def _stop_playwright_in_worker(self, sess: BrowserSession,
                                   timeout: float = 10) -> None:
        """在工作线程内停掉会话的 Playwright 连接。

        必须先 ``stop()`` 再丢弃引用：Playwright 同步 API 的 dispatcher
        greenlet 会永久留在创建它的线程里，只置空不 stop 会让该线程再也起不了
        Playwright（之后 ``sync_playwright().start()`` 报
        「using Playwright Sync API inside the asyncio loop」）。worker 线程按
        会话长期复用，一次不 stop 就让该会话的所有浏览器操作永久失败。

        stop 只能在创建它的线程里调（greenlet 不能跨线程 switch），所以这里
        统一投递进 worker 执行；worker 已卡死时超时放弃，由换代兜底。
        """
        pw = sess.playwright
        if pw is None or sess.worker is None:
            return

        def _stop():
            try:
                pw.stop()
            except Exception as e:  # noqa: BLE001 —— 已断/已死的连接 stop 会抛
                logger.debug(f"[BrowserService] Playwright stop failed (ignored): {e}")
            self._playwright = None
            return None

        try:
            self._run_in_worker(_stop, timeout=timeout, session_key=sess.key,
                                recover=False)
        except Exception as e:  # noqa: BLE001 —— 卡死的 worker：换代即可
            logger.debug(f"[BrowserService] Playwright stop skipped: {e}")
            sess.playwright = None

    def _clear_connection_state(self, sess: BrowserSession) -> None:
        """清连接级状态但保留仍在运行的 Playwright 实例（断连重建用）。"""
        sess.browser = None
        sess.context = None
        sess.external_cdp = False
        sess.tabs.clear(reset_indices=True)
        sess.listener_pages.clear()
        sess.snapshot_refs.clear()
        sess.snapshot_gen.clear()
        sess.doc_generation.clear()
        sess.console_buffers.clear()
        sess.request_buffers.clear()
        sess.dialog_buffers.clear()
        sess.page_error_buffers.clear()
        sess.ws_buffers.clear()
        sess.tab_contexts.clear()
        sess.extra_contexts.clear()
        sess.evidence_dir = None
        sess.evidence_tab = None
        sess.evidence_since = 0.0
        sess.evidence_context = None
        sess.approved_origins.clear()
        sess.last_url = ""
        sess.last_error = ""
        sess.tab_urls.clear()
        sess.session_tabs.clear()

    def _clear_session_state(self, sess: BrowserSession,
                             stop_playwright: bool = True) -> None:
        # 先 stop 再置空：只置空会毒化 worker 线程（见 _stop_playwright_in_worker）。
        # 已经 stop 过的（重新换代路径）这里是幂等空操作。
        if stop_playwright:
            self._stop_playwright_in_worker(sess)
        sess.playwright = None
        self._clear_connection_state(sess)

    def _restart_worker(self, stop_playwright: bool = True) -> None:
        """全局重置：换代所有会话 worker（Chrome 重启后调用）。

        ``stop_playwright`` 指是否在旧 worker 线程里停 Playwright：

        - 空闲关闭 / 手动 reset / 毒化自愈：worker 可能还活着，先 stop 才不会
          留下 driver 子进程与被毒化的线程；
        - 超时自愈（auto recover）：worker 正卡在阻塞调用里，投递 stop 只会白等
          自己的超时预算，直接换代即可（旧线程与连接由 OS/驱动回收）。
        """
        with self._sessions_lock:
            sessions = list(self._sessions.values())
        for sess in sessions:
            self._restart_session_worker(sess, stop_playwright=stop_playwright)

    def _restart_session_worker(self, sess: BrowserSession,
                                stop_playwright: bool = True) -> None:
        # _clear_session_state 会先 stop Playwright（在旧 worker 线程里）再清
        # 引用，避免留下 driver 子进程与被毒化的线程；随后换代。
        with sess.worker.start_lock:
            self._clear_session_state(sess, stop_playwright=stop_playwright)
            sess.worker.replace_locked()

    def _reset_state_in_worker(self) -> None:
        """作废所有会话的连接与 page 池（Chrome 已停止后调用）。

        走「换代」而不是只清引用：worker 线程里可能还留着 Playwright 的
        dispatcher greenlet，换代可保证下次调用拿到干净线程。
        """
        with self._sessions_lock:
            sessions = list(self._sessions.values())
        for sess in sessions:
            if sess.worker is not None:
                self._restart_session_worker(sess)
            else:
                self._clear_session_state(sess)

    def reset(self, reason: str = "manual", force: bool = False) -> ToolResult:
        """强制恢复浏览器：杀 Chrome、作废连接；卡死的工作线程会被换代重建。

        刻意不走工作线程——卡死时工作线程已不可用。供 ``browser(action="reset")``
        在页面被原生弹窗/渲染器阻塞、操作持续超时时手动恢复。

        ``force=True`` 时抢占进行中的自动恢复：自动恢复是超时触发的，反复超时
        会让它一直处于 "in progress"，手动入口不能被它锁死。
        """
        with self._recovery_lock:
            if self._recovering and not force:
                elapsed = max(0.0, time.time() - self._last_recovery_ts)
                return ToolResult(
                    f"Browser recovery is still in progress ({elapsed:.0f}s); "
                    "retry shortly, or call browser_reset with force=true to "
                    "stop Chrome now.",
                    error=True,
                )
            preempted = self._recovering
            self._recovering = True
            self._last_recovery_ts = time.time()
        logger.warning(
            f"[BrowserService] 手动重置浏览器（{reason}）"
            + ("，抢占进行中的自动恢复" if preempted else "")
        )
        try:
            self._kill_chrome_internal()
            self._restart_worker()
        finally:
            with self._recovery_lock:
                self._recovering = False
        return ToolResult(
            "Browser reset: the browser process (Edge or Chrome) was stopped and all "
            "session connections were invalidated. The next browser action will restart "
            "it automatically."
        )

    # Playwright 同步 API 在同一个线程里只能有一个活着的实例；被遗弃的实例
    # 会让该线程永久报「using Playwright Sync API inside the asyncio loop」。
    # 这是线程状态问题，换一个线程即可恢复。
    _PLAYWRIGHT_POISONED_MARKER = "inside the asyncio loop"

    def _start_playwright_error(self) -> str:
        """最近一次 Playwright 启动失败的原始异常文本（空串表示没有失败）。"""
        return getattr(self, "_pw_start_error", "") or ""

    def _ensure_playwright(self) -> bool:
        """确保 Playwright 已启动（延迟初始化）。

        「inside the asyncio loop」是 worker 线程里残留了被遗弃的 sync 实例，
        与是否安装 playwright 无关。换代必须在 worker 线程**之外**做：在 worker
        内换代旧线程会让 greenlet 跨线程切换（Cannot switch to a different
        thread）。所以这里交给独立线程换代并重试，本次调用先返回失败、由调用方
        重试——下次调用落在干净线程上即可成功。
        """
        if self._playwright is not None:
            return True

        def _start_playwright():
            from playwright.sync_api import sync_playwright
            self._playwright = sync_playwright().start()
            self._running = True
            logger.debug("[BrowserService] Playwright started successfully")
            return True

        try:
            ok = self._run_in_worker(_start_playwright)
            self._pw_start_error = ""
            return ok
        except Exception as e:
            error_text = str(e)
            self._pw_start_error = f"{type(e).__name__}: {error_text}"
            logger.error(f"[BrowserService] Failed to start Playwright: {error_text}")
            if self._PLAYWRIGHT_POISONED_MARKER in error_text:
                self._schedule_worker_rebuild()
            return False

    def _schedule_worker_rebuild(self) -> None:
        """在独立线程换代 worker（不阻塞当前调用，避开跨线程 greenlet 切换）。"""
        with self._rebuild_lock:
            if self._rebuild_thread is not None and self._rebuild_thread.is_alive():
                return

            def _run():
                try:
                    logger.warning(
                        "[BrowserService] Playwright 启动失败来自线程残留实例，换代 worker 以恢复"
                    )
                    self._restart_worker()
                except Exception as e:  # noqa: BLE001 —— 恢复失败留给下一次调用
                    logger.error(f"[BrowserService] Worker rebuild failed: {e}")

            self._rebuild_thread = threading.Thread(
                target=_run, name="BrowserService-WorkerRebuild", daemon=True
            )
            self._rebuild_thread.start()

    def _ensure_idle_monitor(self) -> None:
        """启动空闲检查线程（幂等）。"""
        if self._idle_thread is not None and self._idle_thread.is_alive():
            return
        self._idle_stop.clear()

        def _monitor():
            while not self._idle_stop.wait(_IDLE_CHECK_INTERVAL_S):
                if self._stopping:
                    return
                with self._ops_lock:
                    busy = self._active_ops > 0
                if busy or self._recovering:
                    continue
                if time.monotonic() - self._last_activity_ts < IDLE_CLOSE_SECONDS:
                    continue
                # 只有真的开着浏览器（任一 CDP 连接或 Chrome 进程）才需要空闲关闭；
                # 仅 Playwright 驱动在跑时关闭流程是空操作，不打日志。
                with self._sessions_lock:
                    any_browser = any(
                        s.browser for s in self._sessions.values())
                if not (any_browser or self._chrome_process):
                    continue
                self._close_idle_browser()

        self._idle_thread = threading.Thread(
            target=_monitor, name="BrowserService-Idle", daemon=True
        )
        self._idle_thread.start()

    def _close_idle_browser(self) -> None:
        """30 分钟无调用后释放浏览器；不误伤外部附着的用户浏览器。"""
        with self._recovery_lock:
            if self._recovering or self._stopping:
                return
            # 在锁内复核在途操作：monitor 在锁外读过一次，边界上可能有新调用进入。
            with self._ops_lock:
                if self._active_ops:
                    return
            self._recovering = True
            self._last_recovery_ts = time.time()
        try:
            killed = self._kill_chrome_internal()
            if killed:
                logger.info(
                    f"[BrowserService] 超过 {IDLE_CLOSE_SECONDS // 60} 分钟无调用，关闭浏览器"
                )
            self._reset_state_in_worker()
        finally:
            with self._recovery_lock:
                self._recovering = False

    def start(self) -> None:
        """启动 Playwright 服务（兼容旧调用）。

        注意：此方法现在只是设置标志位，Playwright 会在首次操作时延迟启动。
        """
        self._running = True
        self._ensure_idle_monitor()

    def stop(self) -> None:
        """完整清理：断各会话连接 -> 停 Playwright -> 杀 Chrome。"""
        self._stopping = True
        self._idle_stop.set()
        with self._lock:
            with self._sessions_lock:
                sessions = list(self._sessions.values())

            def _cleanup():
                self._disconnect_internal()
                if self._playwright:
                    try:
                        self._playwright.stop()
                    except Exception:
                        pass
                    self._playwright = None
                return None

            for sess in sessions:
                try:
                    self._run_in_worker(_cleanup, timeout=15, session_key=sess.key)
                except Exception as e:
                    logger.warning(
                        f"[BrowserService] Error during cleanup ({sess.key}): {e}")

            self._kill_chrome_internal()
            self._running = False

            # 停止各会话工作线程；卡死的 sync 调用无法从外部中断，杀 Chrome 后
            # 放弃旧线程（daemon），进程退出时由 OS 回收
            for sess in sessions:
                if sess.worker is not None and sess.worker.stop(join_timeout=5):
                    logger.warning(
                        "[BrowserService] Worker thread did not exit; abandoning it"
                    )
                self._clear_session_state(sess)
            self._running = False

    def is_running(self) -> bool:
        """检查服务是否可用。

        返回 True 表示服务实例存在（Playwright 会在首次操作时启动）。
        """
        return self._running

    def session_status(self, key: str) -> dict:
        """返回指定会话的浏览器诊断信息（不启动浏览器，不触碰 Page）。"""
        sess = self._sessions.get(self._default_session_key)
        if sess is None:
            return {"active": False}
        worker = sess.worker
        active_tab = sess.session_tabs.get(key)
        if active_tab is not None and active_tab not in sess.tabs.pages:
            active_tab = None
        # 先复制键再排序：请求线程与浏览器 worker 线程并发读写 tab 池，直接
        # sorted(dict) 可能在字典扩容时抛 "changed size during iteration"。
        tab_indices = list(sess.tabs.pages)
        tabs = [
            {"index": idx, "url": sess.tab_urls.get(idx, ""),
             "active": idx == active_tab}
            for idx in sorted(tab_indices)
        ]
        return {
            "active": True,
            "tabs": len(tabs),
            "tab_list": tabs,
            "active_tab": active_tab,
            "url": sess.last_url,
            "worker_alive": bool(worker and worker.thread and worker.thread.is_alive()),
            "generation": worker.generation if worker else 0,
            "recoveries": sess.recoveries,
            "last_error": sess.last_error,
            "chrome_pid": (self._chrome_process.pid
                           if self._chrome_process is not None else None),
            "port": self._cdp_port,
        }

    def release_session(self, key: str) -> None:
        """释放一个 cili 会话的浏览器归属（幂等）。

        runner 淘汰/关闭时调用：只解除该会话的 tab 映射并把它的 tab 回收为空闲
        （重置为 about:blank）；共享连接、固定页池和其他会话不受影响。
        """
        sess = self._sessions.get(self._default_session_key)
        if sess is None:
            return
        with self._sessions_lock:
            tab_index = sess.session_tabs.pop(key, None)
        if tab_index is None:
            return

        def _recycle():
            # Page 对象只能在 worker 线程访问（Playwright sync API 线程绑定）
            entry = self._tabs.pages.get(tab_index)
            if entry is None:
                return None
            page = entry[0]
            try:
                closed = page.is_closed()
            except Exception:
                closed = True
            if closed:
                self._close_page_internal(tab_index, page)
                return None
            self._reset_tab_page(tab_index, page)
            self._tabs.pages[tab_index] = (page, time.time())
            self._tabs.mark_free(tab_index)
            return None

        try:
            self._run_in_worker(_recycle, timeout=8, session_key=key, recover=False)
        except Exception as e:  # noqa: BLE001 —— worker 不可用就等空闲回收兜底
            logger.debug(f"[BrowserService] release_session recycle failed: {e}")

    # ==================== 内部方法 ====================

    def _disconnect_internal(self) -> None:
        """内部方法：断开连接（不持锁）。"""
        # 关闭池中所有 page
        for tab_index, (page, _) in list(self._page_pool.items()):
            try:
                page.close()
            except Exception:
                pass
        # 池已清空，编号可从 1 重新开始
        self._tabs.clear(reset_indices=True)

        try:
            # 外部附着的 CDP 浏览器属于用户：只断开引用，不 close 它的页面/进程。
            if self._browser and not self._external_cdp:
                self._browser.close()
        except Exception:
            pass

        # 重置所有连接相关引用
        self._context = None
        self._browser = None
        self._external_cdp = False

    def _find_browser(self) -> str | None:
        """获取配置的浏览器可执行文件路径。"""
        from core.config import load_config

        try:
            config = load_config()
            browser_path = config.system.browser_path or ""
        except Exception:
            browser_path = ""

        if browser_path and os.path.exists(browser_path):
            return browser_path
        return None

    def _is_port_listening(self, port: int) -> bool:
        """检查端口是否在监听（Chrome 是否在运行）。"""
        return is_port_listening(port)

    def _pick_free_port(self) -> int:
        """在 [9300, 9900] 内找一个当前未监听的端口，作为 CDP 端口替代。"""
        return pick_free_port(self._is_port_listening)

    def _find_pid_by_port(self, port: int) -> int | None:
        """找到监听指定端口（LISTENING）的进程 PID。"""
        return find_pid_by_port(port)

    def _pid_uses_our_profile(self, pid: int) -> bool:
        """判断指定 PID 的进程命令行是否使用本项目 Chrome profile。"""
        return pid_uses_profile(pid, self._chrome_profile_dir)

    def _try_cdp_connect(self) -> bool:
        """尝试通过 CDP 连接到 Chrome。返回 True 表示成功。"""
        return probe_cdp(self._playwright, self._cdp_port)

    def _find_chrome_process_by_profile(self):
        """查找使用指定 profile 的浏览器进程（Chrome 或 Edge）。"""
        return find_chrome_process_by_profile(self._chrome_profile_dir)

    def _start_chrome(self, port: int) -> tuple[bool, str]:
        """启动 Chrome 进程（带远程调试端口）。

        Returns:
            tuple[bool, str]: (成功标志, 错误信息)
        """
        # 检查 Chrome 是否已在运行
        if self._chrome_process is not None:
            if self._chrome_process.poll() is None:
                # 进程还在运行
                return True, ""
            else:
                # 进程已退出，清理引用
                logger.debug(f"[BrowserService] Chrome process exited with code {self._chrome_process.returncode}")
                self._chrome_process = None

        # 即使 _chrome_process 为 None，端口可能仍在监听
        # （例如：之前启动但引用丢失的 Chrome，或用户自己的 Chrome 恰好占用 9222）
        if self._is_port_listening(port):
            # 端口在监听 - 验证 CDP 是否可用
            if self._try_cdp_connect():
                # 尝试找到并记录这个 Chrome 进程的 PID
                self._chrome_process = self._find_chrome_process_by_profile()
                if self._chrome_process is None:
                    pid = self._find_pid_by_port(port)
                    if pid is not None and self._pid_uses_our_profile(pid):
                        self._chrome_process = _ChromeProcessRef(pid)
                if self._chrome_process:
                    logger.debug(f"[BrowserService] Reconnected to existing Chrome PID {self._chrome_process.pid}")
                    return True, ""
                # W12: 端口上是非本项目 profile 的 Chrome（很可能是用户个人 Chrome）。
                # 不共享其登录态/cookies，切换到随机端口启动本项目自己的 Chrome。
                logger.warning(
                    f"[BrowserService] Port {port} is occupied by a non-project Chrome "
                    f"(foreign profile), switching to a random port"
                )
                self._cdp_port = self._pick_free_port()
                port = self._cdp_port
            else:
                # W11: CDP 连接失败，端口被占用。找到占用进程的 PID；
                # 仅当确认是本项目 profile 的 Chrome 才 kill（避免误杀用户浏览器/其他程序）。
                if self._chrome_process is None:
                    pid = self._find_pid_by_port(port)
                    if pid is not None and self._pid_uses_our_profile(pid):
                        self._chrome_process = _ChromeProcessRef(pid)
                if self._chrome_process:
                    logger.warning(
                        f"[BrowserService] Port {port} is listening but CDP connection failed, "
                        f"killing stale Chrome PID {self._chrome_process.pid}"
                    )
                    self._kill_chrome_internal()
                    # 等待端口释放
                    for i in range(_PORT_RELEASE_RETRIES):
                        time.sleep(_POLL_INTERVAL_S)
                        if not self._is_port_listening(port):
                            logger.debug(f"[BrowserService] Port {port} released after {(i+1)*0.5:.1f}s")
                            break
                    else:
                        return False, f"Port {port} still in use after killing stale Chrome (waited 10s)"
                else:
                    # 占用端口的不是本项目 Chrome（其他程序/用户浏览器），不误杀，改用随机端口
                    logger.warning(
                        f"[BrowserService] Port {port} is occupied by a foreign process, "
                        f"switching to a random port"
                    )
                    self._cdp_port = self._pick_free_port()
                    port = self._cdp_port

        chrome_path = self._find_browser()
        if not chrome_path:
            return False, "Chrome executable not found"

        try:
            # 使用 data/deps/browser/ 作为共享的 Chrome profile
            user_data_dir = os.path.join(self._project_root, "data", "deps", "browser")
            os.makedirs(user_data_dir, exist_ok=True)

            # 启动前清理锁文件
            self._remove_chrome_locks(user_data_dir)

            # 启动 Chrome，带远程调试端口
            cmd = build_chrome_command(chrome_path, port, user_data_dir)

            logger.debug(f"[BrowserService] Starting Chrome: {chrome_path}")
            logger.debug(f"[BrowserService] Profile: {user_data_dir}, Port: {port}")
            logger.debug(f"[BrowserService] Command: {' '.join(cmd)}")

            self._external_cdp = False
            self._chrome_process = spawn_chrome(cmd, self._env)

            logger.debug(f"[BrowserService] Chrome started, PID: {self._chrome_process.pid}")

            # 等待 Chrome 启动并监听 CDP 端口（最多 _CHROME_START_TIMEOUT_S 秒）
            start = time.monotonic()
            ticks = 0
            while time.monotonic() - start < _CHROME_START_TIMEOUT_S:
                time.sleep(_CHROME_POLL_INTERVAL_S)
                ticks += 1

                # 先检查进程是否还活着。launcher 退出不代表启动失败：Windows 上
                # Edge/Chrome 可能把请求交给另一个实例后自己退出（code 0），真正的
                # 浏览器进程稍后才监听 CDP；给一个宽限窗口继续等 CDP。
                if self._chrome_process.poll() is not None:
                    code = self._chrome_process.returncode
                    logger.debug(
                        f"[BrowserService] Chrome launcher exited (code {code}), "
                        "waiting for the browser process"
                    )
                    # 用外层启动总预算继续等，不设独立短宽限：冷启动可能比固定
                    # 宽限慢，提前判失败会把本可成功的启动报成错误。
                    while time.monotonic() - start < _CHROME_START_TIMEOUT_S:
                        if self._try_cdp_connect():
                            self._chrome_process = self._find_chrome_process_by_profile()
                            logger.debug(
                                "[BrowserService] CDP ready via the browser process "
                                "started by the launcher"
                            )
                            return True, ""
                        time.sleep(_CHROME_POLL_INTERVAL_S)
                    return False, (
                        f"Chrome launcher exited with code {code} and CDP did not "
                        f"become ready within {_CHROME_START_TIMEOUT_S:.0f}s"
                    )

                # 尝试 CDP 连接
                if self._try_cdp_connect():
                    logger.debug(
                        f"[BrowserService] Chrome CDP connected after {time.monotonic() - start:.1f}s"
                    )
                    return True, ""

                # 每 5 秒输出一次进度
                if ticks % _CHROME_PROGRESS_EVERY_TICKS == 0:
                    logger.debug(f"[BrowserService] Waiting for CDP... {time.monotonic() - start:.0f}s")

            # 超时 - 检查进程状态
            if self._chrome_process.poll() is not None:
                return False, f"Chrome exited with code {self._chrome_process.returncode} after timeout"
            else:
                return False, (
                    f"Chrome running (PID {self._chrome_process.pid}) but CDP not ready "
                    f"after {_CHROME_START_TIMEOUT_S:.0f}s"
                )

        except Exception as e:
            return False, f"Failed to start Chrome: {e}"

    def _kill_chrome_internal(self) -> bool:
        """内部方法：终止本项目 Chrome 进程（不持锁）。

        返回是否真的终止了一个本项目 Chrome 进程（未找到/已退出/身份未验证
        都返回 False），调用方据此判断「是否关了浏览器」。

        安全边界：只终结「记录的 PID 仍存活且命令行确认使用本项目 profile」的
        进程。Windows 会复用 PID——服务运行久了，旧 PID 可能已属于用户自己的
        浏览器或其他程序；拿不到命令行（PowerShell 失败）时宁可不杀，也不能
        误伤。用户个人 Chrome 使用独立 profile，因此不会被这里的 tree kill 波及。
        """
        if not self._chrome_process:
            # 反向按 profile 查找：服务可能复用了已有的自家浏览器而没记录 PID。
            self._chrome_process = self._find_chrome_process_by_profile()
        if not self._chrome_process and self._is_port_listening(self._cdp_port):
            # profile 反查受 PowerShell 表格折行影响时，用端口 PID + 命令行再确认一次。
            pid = self._find_pid_by_port(self._cdp_port)
            if pid is not None and self._pid_uses_our_profile(pid):
                self._chrome_process = _ChromeProcessRef(pid)
        if not self._chrome_process:
            # 没有我们自己的进程，只清理本项目 profile 的锁文件
            self._remove_chrome_locks(self._chrome_profile_dir)
            return False

        pid = self._chrome_process.pid

        # 1) 进程已退出：PID 可能已被系统复用，绝不能按旧 PID 继续杀
        try:
            alive = self._chrome_process.poll() is None
        except Exception:
            alive = False
        if not alive:
            logger.debug(
                f"[BrowserService] Chrome PID {pid} already exited; skip kill"
            )
            self._chrome_process = None
            self._remove_chrome_locks(self._chrome_profile_dir)
            return False

        # 2) 身份校验：命令行必须包含本项目 profile（防 PID 复用误杀用户浏览器）
        if not self._pid_uses_our_profile(pid):
            logger.warning(
                f"[BrowserService] PID {pid} is not verified as this project's "
                "Chrome (possibly a reused PID); skip kill to avoid harming "
                "other browsers or programs"
            )
            self._chrome_process = None
            return False

        killed = False
        try:
            logger.debug(f"[BrowserService] Terminating Chrome PID {pid}")

            kill_process_tree(self._chrome_process)
            killed = True

            logger.debug(f"[BrowserService] Chrome PID {pid} killed")
        except Exception as e:
            logger.warning(f"[BrowserService] Error killing Chrome: {e}")
        finally:
            self._chrome_process = None

        # 删除 Chrome 的 singleton 锁定文件
        self._remove_chrome_locks(self._chrome_profile_dir)

        # 等待端口释放
        for i in range(_PORT_RELEASE_RETRIES):
            time.sleep(_POLL_INTERVAL_S)
            if not self._is_port_listening(self._cdp_port):
                logger.debug(f"[BrowserService] Port {self._cdp_port} released after {(i+1)*0.5:.1f}s")
                break
        else:
            logger.warning(f"[BrowserService] Port {self._cdp_port} still listening after 10s")

        return killed

    def _remove_chrome_locks(self, profile_dir: str) -> None:
        """删除 Chrome 的 singleton 锁定文件，防止 profile 被锁定。"""
        remove_chrome_locks(profile_dir)

    def _port_owner_is_foreign(self, port: int) -> bool:
        """端口上的浏览器是否不是本项目 profile（用户自己的浏览器）。"""
        pid = self._find_pid_by_port(port)
        return pid is not None and not self._pid_uses_our_profile(pid)

    def _connect_browser(self) -> bool:
        """尝试通过 CDP 连接到 Chrome。返回 True 表示成功。"""
        if self._playwright is None:
            return False

        # 端口归属判定要起 PowerShell 子进程（1-3s）。已持有本项目 Chrome 的
        # 进程句柄时无需重判：那说明 Chrome 就是本项目起的，绝不可能是外来浏览器。
        # 否则多会话首次并发连接时这些子进程互相争抢，把后到会话的 goto 预算耗尽。
        if self._chrome_process is not None and not self._external_cdp:
            external = False
        else:
            external = self._port_owner_is_foreign(self._cdp_port)

        def _do_connect():
            # 先关闭旧的 browser 对象（如果存在）
            if self._browser:
                try:
                    self._browser.close()
                except Exception:
                    pass
                self._browser = None
                # 重置 context（page 池由 _disconnect_internal 清理）
                self._context = None

            self._browser = self._playwright.chromium.connect_over_cdp(
                f"http://localhost:{self._cdp_port}"
            )
            logger.debug("[BrowserService] CDP connected successfully")
            return True

        try:
            ok = self._run_in_worker(_do_connect)
            if ok:
                self._external_cdp = external
                if not external and self._chrome_process is None:
                    # 复用已存在的自家浏览器时也要记录 PID，否则 reset/空闲关闭
                    # 杀不到旧进程，只能反复连接同一个坏实例。
                    # 用锁串行化：多会话并发首连时，这一段会起 PowerShell 查进程，
                    # 每个会话都跑一遍既慢又互相争抢。
                    with self._chrome_lock:
                        if self._chrome_process is None:
                            self._chrome_process = self._find_chrome_process_by_profile()
                            if self._chrome_process is None:
                                pid = self._find_pid_by_port(self._cdp_port)
                                if pid is not None and self._pid_uses_our_profile(pid):
                                    self._chrome_process = _ChromeProcessRef(pid)
            return ok
        except Exception as e:
            logger.debug(f"[BrowserService] CDP connect failed: {e}")
            self._browser = None
            return False

    def _prefill_pool_after_connect(self) -> None:
        """连接建立后确保池里预建好 MAX_TABS 个空闲页（失败不影响连接）。"""
        try:
            self._run_in_worker(self._prefill_pool)
        except Exception as e:  # noqa: BLE001
            logger.debug(f"[BrowserService] pool prefill failed: {e}")

    def _ensure_connected(self) -> ToolResult | None:
        """确保浏览器已连接，必要时启动 Chrome。失败时返回错误 ToolResult。"""
        # 确保 Playwright 已启动（延迟初始化）
        if not self._ensure_playwright():
            detail = self._start_playwright_error()
            return ToolResult(
                "Error: Failed to start Playwright.\n"
                f"Reason: {detail or 'unknown'}\n"
                "Importing playwright works but starting the driver failed; this is "
                "usually a stuck browser worker thread, not a missing package. "
                "browser(action=\"reset\", force=true) recreates the workers. "
                "Only if the reason mentions a missing module, "
                "try: pip install playwright && playwright install chromium",
                error=True,
            )

        # 检查现有的 browser 对象是否还有效（在工作线程中检查）
        def _check_connection():
            if self._browser:
                try:
                    return self._browser.is_connected()
                except Exception:
                    return False
            return False

        def _invalidate_connection():
            # 必须走工作线程：_context/_browser 由工作线程的
            # _do_connect/_disconnect/_open_new_page 读写，在主调线程直接赋值
            # 会与之竞争（无锁）。连接已死：除 browser/context 外，页池、隔离
            # context、会话 tab 映射等连接级状态一并清掉，避免重连后列出死对象
            # 或旧映射落到重建后的新页上；Playwright 实例保留（仍可复用）。
            self._clear_connection_state(self._read_session())

        try:
            is_valid = self._run_in_worker(_check_connection)
            if is_valid and self._external_cdp:
                logger.warning(
                    "[BrowserService] Existing CDP connection is external; "
                    "disconnecting and switching to a dedicated Chrome"
                )
                self._run_in_worker(_invalidate_connection)
                self._external_cdp = False
                is_valid = False
            if is_valid:
                logger.debug("[BrowserService] Existing browser connection is valid")
                return None  # 已有有效连接
            logger.debug("[BrowserService] Existing browser connection invalid, reconnecting...")
            # 连接已失效，清理后重新连接
            self._run_in_worker(_invalidate_connection)
        except Exception as e:
            logger.warning(f"[BrowserService] Error checking connection: {e}")
            try:
                self._run_in_worker(_invalidate_connection)
            except Exception as inner:
                # 工作线程已不可用：此时不存在并发写，直接清空
                logger.debug(f"[BrowserService] 清理连接状态失败: {inner}")
                self._clear_connection_state(self._read_session())

        # 确保 Chrome 在跑（持锁，只做启动/端口判定），然后连接共享 CDP（连接后预建固定页池）。
        error = self._ensure_chrome_transport()
        if error is not None:
            return error
        if self._connect_browser():
            self._prefill_pool_after_connect()
            return None
        return ToolResult(
            f"Error: CDP connection failed.\n"
            f"Port: {self._cdp_port}\n"
            f"Chrome alive: {self._chrome_process.poll() is None if self._chrome_process else False}\n"
            f"Port listening: {self._is_port_listening(self._cdp_port)}",
            error=True,
        )

    def _ensure_chrome_transport(self) -> ToolResult | None:
        """确保共享 Chrome 进程在跑。

        启动 Chrome 由进程级锁串行化；CDP 连接在锁外由唯一的共享 worker 建立。
        """
        with self._chrome_lock:
            # 默认端口若被用户自己的浏览器占用，先切到随机端口，绝不复用其登录态。
            # 已持有本项目 Chrome 句柄时跳过这项探测（它要起 PowerShell 子进程）：
            # Chrome 就是本项目起的，端口一定不是外来的。
            if (self._chrome_process is None
                    and self._is_port_listening(self._cdp_port)
                    and self._port_owner_is_foreign(self._cdp_port)):
                logger.warning(
                    f"[BrowserService] Port {self._cdp_port} is owned by a foreign browser; "
                    f"switching to a dedicated port"
                )
                self._cdp_port = self._pick_free_port()

            # 端口没监听时不必尝试连接：connect_over_cdp 对 ECONNREFUSED 会
            # 重试约 2.5s 才返回失败，reset 后每次首连都白等。
            if self._is_port_listening(self._cdp_port):
                return None  # Chrome 在跑，连接交给锁外的 _ensure_connected

            # 没有 Chrome 在运行，先清理可能残留的锁文件
            self._remove_chrome_locks(self._chrome_profile_dir)

            # 启动 Chrome（锁内串行，避免每个会话各起一个实例）
            success, error_msg = self._start_chrome(self._cdp_port)
            if not success:
                chrome_path = self._find_browser()
                return ToolResult(
                    f"Error: Failed to start/connect Chrome.\n"
                    f"Detail: {error_msg}\n"
                    f"Chrome path: {chrome_path}\n"
                    f"Profile: {self._chrome_profile_dir}\n"
                    f"Port: {self._cdp_port}\n"
                    f"Playwright: {'OK' if self._playwright else 'NOT STARTED'}\n"
                    f"Chrome process: {self._chrome_process.pid if self._chrome_process else 'None'}\n"
                    f"Port listening: {self._is_port_listening(self._cdp_port)}",
                    error=True,
                )

            return None

    def _get_page(self, tab_index: int | None = None) -> "Page | None":
        """获取指定 tab_index 的 page，或本会话最近使用的 page。

        Args:
            tab_index: 指定 tab 编号，None 表示使用本会话的 tab

        Returns:
            Page 对象，无效时返回 None
        """
        if tab_index is None:
            tab_index = self._session_tab()
            if tab_index is None:
                return None
        entry = self._page_pool.get(tab_index)
        if entry:
            page, _ = entry
            try:
                if not page.is_closed():
                    return page
            except Exception:
                pass
        return None

    def _ensure_page(self, tab_index: int | None = None) -> int:
        """确保有可用的 page（tab），返回 tab_index。

        策略：
        - 如果指定了 tab_index，切换到该 tab（无效则报错）
        - 否则用本会话最近使用的 tab；没有则借用空闲池 tab
        - 仍没有则从池里分配/回收一个

        Returns:
            int: 使用的 tab_index
        """
        # 如果指定了 tab_index，检查并切换
        if tab_index is not None:
            page = self._get_page(tab_index)
            if page is None:
                raise ValueError(f"Tab {tab_index} not found or invalid")
            self._touch_page(tab_index, page)
            return tab_index

        # 本会话最近使用的 tab（池跨会话共享，不能看全局 active）
        own = self._session_tab()
        if own is not None:
            page = self._get_page(own)
            if page is not None:
                self._touch_page(own, page)
                return own

        # 借用空闲池 tab（预建页 / 已回收页）
        for cand in list(self._tabs.free):
            entry = self._page_pool.get(cand)
            if entry is not None:
                try:
                    alive = not entry[0].is_closed()
                except Exception:
                    alive = False
                if alive:
                    self._tabs.free.remove(cand)
                    self._touch_page(cand, entry[0])
                    return cand

        # 无可用 tab，从池里分配或回收
        return self._open_new_page()

    @staticmethod
    def _is_target_closed_error(exc: Exception) -> bool:
        text = str(exc).lower()
        return "target page" in text or "target closed" in text or "browser has been closed" in text

    def _reconnect_after_target_closed(self) -> None:
        """在 worker 线程内重连 CDP，重建 context（不经过 _run_in_worker）。"""
        self._browser = None
        self._context = None
        if self._playwright is None:
            raise RuntimeError("Playwright is not running")
        self._browser = self._playwright.chromium.connect_over_cdp(
            f"http://localhost:{self._cdp_port}"
        )
        contexts = self._browser.contexts
        self._context = contexts[0] if contexts else self._browser.new_context()

    def _prefill_pool(self) -> None:
        """连接就绪后把页池预建到 MAX_TABS（固定页数，之后跨会话复用）。

        必须在 worker 线程调用。预建页保持 about:blank 并标记为空闲槽位。
        """
        if self._context is None:
            if self._browser is None:
                return
            contexts = self._browser.contexts
            if contexts:
                self._context = contexts[0]
            else:
                self._context = self._browser.new_context()
        # 重连后池里可能还留着旧连接的死页：先清掉，空出的槽位用来补页
        for idx, (old_page, _ts) in list(self._tabs.pages.items()):
            try:
                alive = not old_page.is_closed()
            except Exception:
                alive = False
            if not alive:
                self._close_page_internal(idx, old_page)
        created: list[int] = []
        try:
            while not self._tabs.at_capacity():
                tab_index = self._tabs.allocate()
                if tab_index is None:
                    break
                try:
                    page = self._context.new_page()
                except Exception as exc:  # noqa: BLE001
                    logger.debug(f"[BrowserService] 预建 tab 失败: {exc}")
                    break
                self._doc_generation[tab_index] = 0
                self._tabs.pages[tab_index] = (page, time.time())
                created.append(tab_index)
        finally:
            for tab_index in created:
                self._tabs.mark_free(tab_index)

    def _create_page_at(self, tab_index: int) -> int:
        """在指定槽位创建新 page 并登记到池。"""
        # 获取或创建 context
        if self._context is None:
            contexts = self._browser.contexts
            if contexts:
                self._context = contexts[0]
            else:
                self._context = self._browser.new_context()

        try:
            new_page = self._context.new_page()
        except Exception as exc:  # noqa: BLE001
            # reset 杀掉旧进程后，服务可能还持有死 context；自动重连一次。
            if not self._is_target_closed_error(exc):
                raise
            logger.warning(f"[BrowserService] new_page 遇到已关闭 context，重连一次: {exc}")
            self._reconnect_after_target_closed()
            new_page = self._context.new_page()

        self._doc_generation[tab_index] = 0
        self._touch_page(tab_index, new_page)
        self._add_evidence_tab(tab_index, new_page)
        return tab_index

    def _open_new_page(self) -> int:
        """从固定池取一个 tab：复用空闲槽位，池满则回收最久未用的 tab。

        Returns:
            int: tab 的 index
        """
        # 空闲槽位：有存活页直接复用，页已关闭则补建
        while self._tabs.free:
            tab_index = self._tabs.free.pop(0)
            entry = self._page_pool.get(tab_index)
            if entry is not None:
                try:
                    alive = not entry[0].is_closed()
                except Exception:
                    alive = False
                if alive:
                    self._touch_page(tab_index, entry[0])
                    return tab_index
            return self._create_page_at(tab_index)

        tab_index = self._tabs.allocate()
        if tab_index is not None:
            return self._create_page_at(tab_index)

        # 池已满：回收最久未用的 tab（原地重置为 about:blank，不新建页）
        tab_index, page = self._evict_lru_tab()
        if page is None:
            # 淘汰的是隔离 context 的 tab：已关闭移除，槽位直接建新页
            if tab_index in self._tabs.free:
                self._tabs.free.remove(tab_index)
            return self._create_page_at(tab_index)
        try:
            alive = not page.is_closed()
        except Exception:
            alive = False
        if not alive:
            self._listener_pages.discard(id(page))
            return self._create_page_at(tab_index)
        self._reset_tab_page(tab_index, page)
        self._touch_page(tab_index, page)
        return tab_index

    def _evict_lru_tab(self) -> tuple[int, object | None]:
        """挑选可回收的 tab：已关闭的优先，否则最久未用的。

        优先回收不属于任何会话的 tab，其次非本会话的。隔离 context 的 tab
        不能转作默认 context 页；只有池里全是隔离 tab 时才关掉最久未用的一个
        释放槽位（返回 page=None，调用方负责新建页）。
        """
        sess = self._read_session()
        own = self._session_tab()
        owned = set(sess.session_tabs.values())
        candidates = [idx for idx in self._page_pool
                      if idx not in self._tab_contexts and idx != own]
        if not candidates and not any(
                idx not in self._tab_contexts for idx in self._page_pool):
            victim = min(self._page_pool,
                         key=lambda idx: self._page_pool[idx][1])
            victim_page = self._page_pool[victim][0]
            self._close_page_internal(victim, victim_page)
            for key, mapped in list(sess.session_tabs.items()):
                if mapped == victim:
                    sess.session_tabs.pop(key, None)
            return victim, None
        if not candidates:
            candidates = [idx for idx in self._page_pool
                          if idx not in self._tab_contexts] or [own]

        def _dead(idx: int) -> bool:
            try:
                return self._page_pool[idx][0].is_closed()
            except Exception:
                return True

        dead = [idx for idx in candidates if _dead(idx)]
        preferred = [idx for idx in candidates if idx not in owned] or candidates
        if dead:
            tab_index = dead[0]
        else:
            tab_index = min(preferred, key=lambda idx: self._page_pool[idx][1])
        # 解除指向该 tab 的会话映射，避免旧会话继续落到回收后的页
        for key, mapped in list(sess.session_tabs.items()):
            if mapped == tab_index:
                sess.session_tabs.pop(key, None)
        if tab_index in self._tabs.free:
            self._tabs.free.remove(tab_index)
        return tab_index, self._page_pool[tab_index][0]

    def _reset_tab_page(self, tab_index: int, page) -> None:
        """原地回收一个 tab：回到 about:blank，清掉该 tab 的文档状态。

        监听器绑定的缓冲区保留对象、只清空内容；page 对象继续复用，
        不新建 CDP target。
        """
        try:
            if not page.is_closed() and (page.url or "") != "about:blank":
                page.goto("about:blank", timeout=5000)
        except Exception:
            pass
        self._doc_generation[tab_index] = 0
        self._snapshot_refs = {k: v for k, v in self._snapshot_refs.items() if k[0] != tab_index}
        self._snapshot_gen = {k: v for k, v in self._snapshot_gen.items() if k[0] != tab_index}
        for buffers in (self._console_buffers, self._request_buffers,
                        self._dialog_buffers, self._page_error_buffers,
                        self._ws_buffers):
            buf = buffers.get(tab_index)
            if buf is not None:
                buf.clear()
        self._tab_contexts.pop(tab_index, None)
        try:
            sess = self._read_session()
            sess.tab_urls.pop(tab_index, None)
            sess.evidence_tabs.discard(tab_index)
        except Exception:
            pass

    def _add_evidence_tab(self, tab_index: int, page) -> None:
        """录制期间新开的 tab 纳入证据范围（仅限同一 context）。"""
        sess = self._read_session()
        if sess.evidence_since and sess.evidence_context is page.context:
            sess.evidence_tabs.add(tab_index)

    # ==================== 隔离 context ====================

    def context_new(self, name: str = "", storage_state: str | None = None) -> ToolResult:
        """新建隔离 context 并打开一个 tab；storage_state 可导入登录态。

        导入不走 Playwright 的 ``new_context(storage_state=...)``（它会自动开页
        导航每个 origin 写 localStorage，部分站点会让浏览器进程崩溃）：cookies
        用 ``add_cookies`` 立即写入，localStorage 用 init script 在首次访问对应
        origin 时按需补写。
        """
        cookies: list[dict] = []
        origins: dict[str, dict[str, str]] = {}
        if storage_state:
            try:
                cookies, origins = _load_storage_state(storage_state)
            except ValueError as e:
                return ToolResult(f"Error: invalid storage_state: {e}", error=True)

        def _do_new(page):
            browser = page.context.browser or self._browser
            if name and name in self._extra_contexts:
                return ToolResult(f"Context '{name}' already exists", error=True)
            ctx = browser.new_context()
            registered = False
            tab_index = None
            try:
                applied = 0
                if cookies:
                    try:
                        ctx.add_cookies(cookies)
                        applied = len(cookies)
                    except Exception:  # noqa: BLE001 —— 整批失败时逐条降级，跳过非法条目
                        for cookie in cookies:
                            try:
                                ctx.add_cookies([cookie])
                                applied += 1
                            except Exception:  # noqa: BLE001
                                continue
                if origins:
                    ctx.add_init_script(script=_local_storage_init_script(origins))
                if name:
                    ctx_id = name
                else:
                    n = 1
                    while f"ctx{n}" in self._extra_contexts:
                        n += 1
                    ctx_id = f"ctx{n}"
                new_page = ctx.new_page()
                tab_index = self._tabs.allocate()
                if tab_index is None:
                    # 固定池已满：淘汰一个默认 context 的 tab 释放槽位
                    victim_idx, victim_page = self._evict_lru_tab()
                    if victim_page is not None:
                        self._close_page_internal(victim_idx, victim_page)
                    tab_index = self._tabs.allocate()
                if tab_index is None:
                    try:
                        ctx.close()
                    except Exception:  # noqa: BLE001
                        pass
                    return ToolResult("No free tab slot in the fixed pool", error=True)
                entry = self._page_pool.get(tab_index)
                if entry is not None:
                    # 空闲页槽位：关掉旧页，编号交给新 context 的页
                    self._close_page_internal(tab_index, entry[0])
                    if tab_index in self._tabs.free:
                        self._tabs.free.remove(tab_index)
                self._doc_generation[tab_index] = 0
                self._extra_contexts[ctx_id] = ctx
                registered = True
                self._tab_contexts[tab_index] = ctx
                self._touch_page(tab_index, new_page)
            except Exception:
                if registered:
                    self._extra_contexts.pop(ctx_id, None)
                if tab_index is not None:
                    self._tab_contexts.pop(tab_index, None)
                try:
                    ctx.close()
                except Exception:  # noqa: BLE001
                    pass
                raise
            lines = [f"Context '{ctx_id}' created (tab {tab_index})"]
            if storage_state:
                lines.append(
                    f"Storage state: cookies {applied}/{len(cookies)}, "
                    f"localStorage origins {len(origins)} "
                    "(localStorage is seeded on first visit to each origin)"
                )
            return ToolResult(
                "\n".join(lines),
                meta={"context_id": ctx_id, "tab_index": tab_index},
            )

        return self._execute_operation("context_new", _do_new, tab_index=None)

    def context_close(self, context_id: str) -> ToolResult:
        """关闭隔离 context 及其全部 tab。"""
        def _do_close(page):
            ctx = self._extra_contexts.pop(context_id, None)
            if ctx is None:
                return ToolResult(f"Context '{context_id}' not found", error=True)
            for tab_index in [t for t, c in self._tab_contexts.items() if c is ctx]:
                entry = self._page_pool.get(tab_index)
                if entry:
                    self._close_page_internal(tab_index, entry[0])
            try:
                ctx.close()
            except Exception:
                pass
            return ToolResult(f"Context '{context_id}' closed")

        return self._execute_operation("context_close", _do_close, tab_index=None)

    def context_list(self) -> ToolResult:
        """列出默认 context 与隔离 context。"""
        def _do_list(page):
            lines = [f"default context: tab(s) "
                     f"{[t for t in self._page_pool if t not in self._tab_contexts]}"]
            for ctx_id, ctx in self._extra_contexts.items():
                tabs = [t for t, c in self._tab_contexts.items() if c is ctx]
                lines.append(f"{ctx_id}: tab(s) {tabs}")
            return ToolResult("Contexts:\n" + "\n".join(lines))

        return self._execute_operation("context_list", _do_list, tab_index=None)

    def context_export_storage(self, path: str,
                               tab_index: int | None = None) -> ToolResult:
        """导出指定标签页所属 context 的 storage state 到文件。

        不走 ``context.storage_state()``：它会为不在当前页面上的 origin 开临时页
        导航收集 localStorage，遇特定站点会让整个浏览器进程崩溃。这里改为读
        cookies + 当前打开页面的 localStorage；未打开页面的 origin 不导出。
        """
        def _do_export(page):
            context = page.context
            context_id = "default"
            for ctx_id, ctx in self._extra_contexts.items():
                if ctx is context:
                    context_id = ctx_id
                    break
            cookies = list(context.cookies() or [])
            origins: list[dict] = []
            seen: set[str] = set()
            for p in list(context.pages or []):
                try:
                    if p.is_closed():
                        continue
                    url = p.url or ""
                except Exception:  # noqa: BLE001
                    continue
                if not url.startswith(("http://", "https://")):
                    continue
                try:
                    origin = p.evaluate("location.origin")
                except Exception:  # noqa: BLE001
                    continue
                if (not isinstance(origin, str)
                        or not origin.startswith(("http://", "https://"))
                        or origin in seen):
                    continue
                seen.add(origin)
                try:
                    items = p.evaluate(
                        "() => Object.entries(localStorage).map("
                        "([name, value]) => ({name, value}))"
                    )
                except Exception:  # noqa: BLE001
                    continue
                if not isinstance(items, list):
                    continue
                entries = [
                    {"name": str(item["name"]), "value": str(item.get("value", ""))}
                    for item in items
                    if isinstance(item, dict) and "name" in item
                ]
                origins.append({"origin": origin, "localStorage": entries})
            abs_path = os.path.abspath(path)
            os.makedirs(os.path.dirname(abs_path), exist_ok=True)
            state = {"cookies": cookies, "origins": origins}
            with open(abs_path, "w", encoding="utf-8") as f:
                json.dump(state, f, ensure_ascii=False, indent=2)
            return ToolResult(
                f"Storage state exported: {path}\n"
                f"Context: {context_id} (exported from tab {self._find_tab_index(page)})\n"
                f"Cookies: {len(cookies)} | Origins with storage: {len(origins)}\n"
                "Note: localStorage is collected only from pages currently open in "
                "this context; origins without an open page are not exported.\n"
                "Warning: the file contains live login credentials; keep it private.",
                meta={"path": path, "context_id": context_id,
                      "cookies": len(cookies), "origins": len(origins)},
            )

        return self._execute_operation("context_export", _do_export, tab_index=tab_index)

    def _ensure_listeners(self, page, tab_index: int) -> None:
        """为 page 挂上 console / response / dialog 监听器（幂等）。

        监听器回调在 Playwright driver 线程运行，deque.append 是原子的，无锁安全。
        """
        if id(page) in self._listener_pages:
            return
        self._listener_pages.add(id(page))
        console_buf: deque = deque(maxlen=BUFFER_MAXLEN)
        request_buf: deque = deque(maxlen=BUFFER_MAXLEN)
        dialog_buf: deque = deque(maxlen=BUFFER_MAXLEN)
        error_buf: deque = deque(maxlen=BUFFER_MAXLEN)
        ws_buf: deque = deque(maxlen=WS_BUFFER_MAXLEN)
        self._console_buffers[tab_index] = console_buf
        self._request_buffers[tab_index] = request_buf
        self._dialog_buffers[tab_index] = dialog_buf
        self._page_error_buffers[tab_index] = error_buf
        self._ws_buffers[tab_index] = ws_buf
        # 捕获 set 引用：route 回调在 driver 线程运行，不能依赖线程局部会话。
        approved_origins = self._approved_origins

        def _guard_document(route):
            """重定向/子文档请求也做 SSRF 校验；同 origin 的显式批准放行。"""
            try:
                req = route.request
                target = req.url or ""
                if (getattr(req, "resource_type", "") == "document"
                        and target.startswith(("http://", "https://"))
                        and check_navigate_url(target)
                        and _url_origin(target) not in approved_origins):
                    route.abort("blockedbyclient")
                    return
                route.continue_()
            except Exception:  # noqa: BLE001
                try:
                    route.continue_()
                except Exception:
                    pass

        def _on_document_loaded():
            # 只在新文档提交时推进代际。framenavigated 对 SPA 的
            # pushState/replaceState/hash 变化也会触发，误推进会让同一份快照的
            # ref 在每次输入后失效；domcontentloaded 只在真正加载新文档时触发。
            try:
                self._doc_generation[tab_index] = (
                    self._doc_generation.get(tab_index, 0) + 1
                )
            except Exception:
                pass

        def _on_console(msg):
            try:
                text = msg.text
                loc = getattr(msg, "location", None) or {}
                url = str(loc.get("url") or "")
                line = loc.get("lineNumber")
                if url:
                    text = f"{text} ({url}:{line if line is not None else 0})"
                console_buf.append((msg.type, text, time.time()))
            except Exception:
                pass

        def _on_page_error(err):
            try:
                error_buf.append({
                    "message": str(getattr(err, "message", err) or ""),
                    "name": str(getattr(err, "name", "") or ""),
                    "stack": str(getattr(err, "stack", "") or ""),
                    "ts": time.time(),
                })
            except Exception:
                pass

        def _on_websocket(ws):
            try:
                ws_buf.append({"direction": "open", "url": ws.url,
                               "payload": "", "ts": time.time()})
                ws.on("framesent", lambda payload: _on_ws_frame(
                    ws_buf, "sent", payload, ws.url))
                ws.on("framereceived", lambda payload: _on_ws_frame(
                    ws_buf, "received", payload, ws.url))
                ws.on("close", lambda _ws: ws_buf.append({
                    "direction": "close", "url": ws.url, "payload": "",
                    "ts": time.time(),
                }))
            except Exception:
                pass

        try:
            page.route("**/*", _guard_document)
            page.on("console", _on_console)
            page.on("pageerror", _on_page_error)
            page.on("response", lambda resp: self._capture_response(request_buf, resp))
            page.on("requestfailed", lambda req: _capture_failed_request(request_buf, req))
            page.on("websocket", _on_websocket)
            page.on("dialog", lambda dlg: self._handle_dialog(tab_index, dlg))
            page.on("domcontentloaded", _on_document_loaded)
        except Exception:
            pass

    def _read_pending_bodies(self, tab_index: int) -> None:
        """补读缓冲里尚未读 body 的响应（仅在 worker 线程调用）。

        ``resp.body()`` 是同步协议往返，在 response 事件回调里调用会阻塞 driver
        的事件派发；页面响应一多就把 CDP 通道堵死，之后任何连接都超时。所以
        回调只记下 ``_resp`` 引用，读取推迟到真正要展示 body 的动作里，此时已
        离开回调上下文，读 body 不会阻塞派发。
        """
        buf = self._request_buffers.get(tab_index)
        if not buf:
            return
        for entry in list(buf):
            resp = entry.get("_resp")
            if resp is None:
                continue
            entry.pop("_resp", None)
            try:
                body = resp.body()
            except Exception:  # noqa: BLE001 —— 响应已被清理/连接已换代
                continue
            try:
                if len(body) <= _BODY_CAPTURE_MAX_CHARS:
                    entry["body_text"] = body.decode("utf-8", errors="replace")
                    entry["size"] = len(body)
            except Exception:  # noqa: BLE001
                pass

    def _capture_response(self, buf: deque, resp) -> None:
        """捕获响应详情为 dict（driver 线程回调，绝不调 page 方法，全部 try/except 包裹）。

        body 仅对文本类 content-type 且 content-length 在阈值内才读取，避免大响应拖慢页面。
        完整 body（capture 上限内）写入证据目录，内联只保留展示上限。
        """
        try:
            req = resp.request
            if _route_logged(buf, req):
                return
            entry: dict = {
                "method": req.method,
                "url": resp.url,
                "status": resp.status,
                "ts": time.time(),
            }
            try:
                entry["resource_type"] = req.resource_type
            except Exception:
                pass
            try:
                entry["req_headers"] = dict(req.headers)
            except Exception:
                pass
            try:
                entry["resp_headers"] = dict(resp.headers)
            except Exception:
                pass
            try:
                entry["req_body"] = (req.post_data or "")[:_BODY_MAX_CHARS]
            except Exception:
                pass
            try:
                entry["timing"] = dict(req.timing)
            except Exception:
                pass
            try:
                entry["redirect_chain"] = _redirect_chain(req)
            except Exception:
                pass
            entry.setdefault("size", _int_or_zero(resp.headers.get("content-length")))
            # 记下「这个响应值得读 body」，body 本身延迟到动作里读（见 _read_pending_bodies）。
            # 绝不能在这里调 resp.body()：response 事件在 driver 线程派发，读 body 会
            # 触发一轮协议往返并阻塞事件派发；页面响应一多就把 CDP 通道堵死，之后
            # 任何连接都 20s 超时（实测一次本地页导航即可让 Chrome 不可用）。
            try:
                ct = (resp.headers.get("content-type") or "").lower()
                cl = resp.headers.get("content-length")
                if ("text/" in ct or "json" in ct or "xml" in ct) \
                        and (cl is None or not cl.isdigit()
                             or int(cl) <= _BODY_CAPTURE_MAX_CHARS * 4):
                    entry["_resp"] = resp
            except Exception:
                pass
            buf.append(entry)
        except Exception:
            pass

    def _handle_dialog(self, tab_index: int, dlg) -> None:
        """记录弹窗并按策略自动关闭（driver 线程回调，只调 dialog 方法不调 page，防死锁）。"""
        try:
            buf = self._dialog_buffers.get(tab_index)
            if buf is not None:
                item = (dlg.type, (dlg.message or "")[:500])
                if dlg.type == "prompt":
                    item += ((getattr(dlg, "default_value", "") or "")[:500],)
                buf.append(item)
        except Exception:
            pass
        try:
            if _DIALOG_BEHAVIOR == "accept":
                dlg.accept()
            else:
                dlg.dismiss()
        except Exception:
            pass

    def _find_tab_index(self, page) -> int | None:
        """根据 page 对象反查它在 tab 池中的 index。"""
        for idx, (pool_page, _ts) in self._page_pool.items():
            if pool_page is page:
                return idx
        session_tab = self._session_tab()
        if session_tab is not None:
            return session_tab
        return self._active_tab_index

    def _resolve_frame(self, page, frame: int | None = None):
        """解析 frame 上下文：None/0 → 主 frame；否则 page.frames[i]（越界报错）。

        Page 与 Frame 提供相同定位接口（get_by_role/get_by_text/locator/evaluate），
        返回的 base 可直接用于这些调用。
        """
        if frame is None:
            return page
        frames = page.frames
        if not (0 <= frame < len(frames)):
            raise ValueError(
                f"Frame index {frame} out of range (0-{len(frames)-1}). "
                f"Run 'get_frames' to list frames."
            )
        return frames[frame]

    def _ref_key(self, tab_index: int, frame: int | None = None) -> tuple[int, int | None]:
        """ref 映射键：原生 ref 已含 frame 前缀，统一按 (tab, 0) 存。

        frame 参数保留但不再参与键：快照是 page-wide 的，iframe ref 形如 f1e2。
        """
        return (tab_index, 0)

    def _resolve_ref(self, tab_index: int, ref: str, frame: int | None = None) -> dict:
        """把 ref 解析为定位条目；未知/跨代际 ref 明确报错。"""
        ref = normalize_ref(ref)
        key = self._ref_key(tab_index, frame)
        ref_map = self._snapshot_refs.get(key) or {}
        entry = ref_map.get(ref)
        if not entry:
            # 非 ref 形态按 CSS/role 选择器处理（target 契约）；ref-like 但不在
            # 当前快照里的仍然报错，避免模型拿旧代际/拼错的 eN 静默点空。
            if not is_ref(ref):
                return {"ref": None, "selector": ref, "role": "selector", "name": ref}
            fdesc = "" if frame is None else f" (frame {frame})"
            raise ValueError(
                f"Unknown ref '{ref}' for tab {tab_index}{fdesc}. "
                f"Run the 'snapshot' action first to get fresh refs."
            )
        issued = self._snapshot_gen.get(key)
        current = self._doc_generation.get(tab_index, 0)
        if issued is not None and issued != current:
            raise ValueError(
                f"Ref '{ref}' is from before a page navigation (snapshot generation "
                f"{issued}, current {current}). Run the 'snapshot' action again."
            )
        return entry

    def _locator_for(self, base, entry: dict):
        """按 target 定位：ref 走 aria-ref，非 ref 走 CSS/role 选择器。"""
        if entry.get("selector"):
            page = base.page if type(base).__name__ == "Frame" else base
            return page.locator(entry["selector"])
        ref = entry.get("ref")
        if not ref:
            raise ValueError(
                "Ref is missing its aria-ref handle; run the 'snapshot' action again."
            )
        return ref_locator(base, ref)

    def _build_snapshot(self, page, tab_index: int, frame: int | None = None,
                        depth: int | None = None,
                        boxes: bool = False) -> tuple[list[tuple[str, str]], dict]:
        """生成页面 AI 快照并记录该 tab 的 ref 映射与文档代际。

        frame 参数仅做范围校验（保留旧调用兼容期）；快照始终是 page-wide，
        iframe 内容内联为 fNeM ref。
        """
        if frame is not None:
            self._resolve_frame(page, frame)
        yaml_text = take_snapshot(page, depth=depth, boxes=boxes)
        ref_map = extract_ref_map(yaml_text)
        key = self._ref_key(tab_index, frame)
        self._snapshot_refs[key] = ref_map
        self._snapshot_gen[key] = self._doc_generation.get(tab_index, 0)
        return split_snapshot(yaml_text), ref_map

    def _touch_page(self, tab_index: int, page) -> None:
        """更新 page 的最后活动时间，设为当前会话的 tab。"""
        self._tabs.touch(tab_index, page, time.time())
        self._remember_session_tab(tab_index)
        try:
            sess = self._read_session()
            sess.last_url = page.url or ""
            sess.tab_urls[tab_index] = sess.last_url
        except Exception:
            pass
        self._ensure_listeners(page, tab_index)

    def _cleanup_expired_tabs(self) -> None:
        """回收超过 TAB_IDLE_TIMEOUT 无活动的 tab。

        默认 context 的旧 tab 原地重置为 about:blank 并标记空闲（固定池不缩小）；
        隔离 context 的 tab 仍然关闭移除。活跃（最近使用）的 tab 保留。
        """
        tabs_to_close = self._tabs.expired(time.time(), TAB_IDLE_TIMEOUT)
        sess = self._read_session()
        for tab_index, page in tabs_to_close:
            if tab_index in self._tab_contexts:
                self._close_page_internal(tab_index, page)
                continue
            try:
                alive = not page.is_closed()
            except Exception:
                alive = False
            if not alive:
                self._close_page_internal(tab_index, page)
                continue
            self._reset_tab_page(tab_index, page)
            for key, mapped in list(sess.session_tabs.items()):
                if mapped == tab_index:
                    sess.session_tabs.pop(key, None)
            if tab_index == self._tabs.active:
                self._tabs.active = None
            self._tabs.pages[tab_index] = (page, time.time())
            self._tabs.mark_free(tab_index)

        if tabs_to_close:
            logger.debug(f"[BrowserService] Recycled {len(tabs_to_close)} idle tab(s), "
                        f"{len(self._page_pool)} in pool")

    def _restore_failed_navigate_tab(self, prev_tab: int | None,
                                     prev_active: int | None,
                                     failed_tab: int) -> None:
        """新建 tab 导航失败并被回收后，把会话当前 tab 与全局 active 指回调用前的页。"""
        sess = self._read_session()
        key = self._current_session_key()
        if prev_tab is not None and self._get_page(prev_tab) is not None:
            sess.session_tabs[key] = prev_tab
        elif sess.session_tabs.get(key) == failed_tab:
            sess.session_tabs.pop(key, None)
        if prev_active is not None and self._get_page(prev_active) is not None:
            self._tabs.active = prev_active

    def _close_page_internal(self, tab_index: int, page) -> None:
        """关闭单个 page 并从池中移除（index 归还给空闲列表复用）。"""
        self._tabs.release(tab_index)
        # 关掉的如果是活跃页，把 active 指回最近使用的存活页；否则下一次
        # 无 tab_index 的动作会新建 about:blank。
        if self._tabs.active is None and self._tabs.pages:
            self._tabs.active = max(
                self._tabs.pages,
                key=lambda idx: self._tabs.pages[idx][1],
            )
        self._listener_pages.discard(id(page))
        self._snapshot_refs = {k: v for k, v in self._snapshot_refs.items() if k[0] != tab_index}
        self._snapshot_gen = {k: v for k, v in self._snapshot_gen.items() if k[0] != tab_index}
        self._doc_generation.pop(tab_index, None)
        self._console_buffers.pop(tab_index, None)
        self._request_buffers.pop(tab_index, None)
        self._dialog_buffers.pop(tab_index, None)
        self._page_error_buffers.pop(tab_index, None)
        self._ws_buffers.pop(tab_index, None)
        self._tab_contexts.pop(tab_index, None)
        try:
            self._read_session().tab_urls.pop(tab_index, None)
        except Exception:
            pass
        try:
            if not page.is_closed():
                page.close()
        except Exception as e:
            logger.debug(f"[BrowserService] Error closing page: {e}")

    # ==================== 公共操作方法（线程安全）====================

    def _execute_operation(self, operation_name: str, func, tab_index: int | None = None,
                           timeout: float | None = None) -> ToolResult:
        """执行浏览器操作的通用包装。

        提供统一的错误处理和详细错误信息。

        Args:
            operation_name: 操作名称（用于错误消息）
            func: 实际操作函数（接收 page 参数）
            tab_index: 指定 tab 编号，None 表示使用活跃 tab
        """
        def _do_operation():
            error = self._ensure_connected()
            if error:
                return error

            actual_tab_index = self._ensure_page(tab_index)
            page = self._get_page(actual_tab_index)
            if not page:
                return ToolResult(f"Browser {operation_name} failed: no valid page", error=True)

            # 同步 API 的事件回调只在协议调用在飞时派发；进操作前先泵一次，
            # 读缓冲的操作才能看到空闲期到达的网络/console/dialog 事件。
            self._pump_events(page)

            # 走到这里已在 worker 线程（非事件回调），此时读响应 body 安全。
            # 只给真正要展示 body 的读取类动作补读，别的动作不花这部分开销。
            if operation_name in _BODY_READ_OPS:
                self._read_pending_bodies(actual_tab_index)

            try:
                gen_before = self._doc_generation.get(actual_tab_index, 0)
                console_before = len(self._console_buffers.get(actual_tab_index) or ())
                result = func(page)
                if operation_name in _STATEFUL_OPS and not getattr(result, "is_error", False):
                    navigated = self._doc_generation.get(actual_tab_index, 0) != gen_before
                    return self._attach_page_state(
                        result, page, navigated=navigated, console_since=console_before,
                    )
                return result
            except RefNotActionable as e:
                self._read_session().last_error = f"{operation_name}: {e}"
                return ToolResult(f"Browser {operation_name} failed: {e}", error=True)
            except ValueError as e:
                # 参数类错误（未知 ref / frame 越界）：消息本身已给出下一步，
                # 不要再附带「关标签页/重启浏览器」这类无关诊断。
                self._read_session().last_error = f"{operation_name}: {e}"
                return ToolResult(f"Browser {operation_name} failed: {e}", error=True)
            except Exception as e:
                self._read_session().last_error = (
                    f"{operation_name}: {type(e).__name__}: {e}")
                error_type = type(e).__name__
                error_msg = str(e)

                # 收集诊断信息
                page_info = "unknown"
                try:
                    page_info = f"url={page.url}, closed={page.is_closed()}"
                except Exception:
                    page_info = "error getting page info"

                browser_info = "unknown"
                if self._browser:
                    try:
                        browser_info = f"connected={self._browser.is_connected()}"
                    except Exception:
                        browser_info = "error getting browser info"

                chrome_info = "unknown"
                if self._chrome_process:
                    chrome_info = f"pid={self._chrome_process.pid}, alive={self._chrome_process.poll() is None}"
                elif self._browser is not None:
                    try:
                        connected = self._browser.is_connected()
                    except Exception:  # noqa: BLE001
                        connected = False
                    chrome_info = (
                        "external attach (CDP connected, process not owned by cili)"
                        if connected else "no process"
                    )
                else:
                    chrome_info = "no process"

                stuck = (isinstance(e, TimeoutError) or "timeout" in error_type.lower()
                         or "closed" in error_msg.lower())
                suggestion = (
                    "Close unnecessary tabs or restart the browser, then retry."
                    if stuck else
                    "Check the action arguments and the current page state, then retry."
                )
                return ToolResult(
                    f"Browser {operation_name} failed.\n"
                    f"Error type: {error_type}\n"
                    f"Error message: {error_msg}\n\n"
                    f"Diagnostics:\n"
                    f"  Tab: {actual_tab_index}, Page: {page_info}\n"
                    f"  Browser: {browser_info}\n"
                    f"  Chrome: {chrome_info}\n"
                    f"  Tab pool: {len(self._page_pool)} page(s)\n"
                    f"  Port listening: {self._is_port_listening(self._cdp_port)}\n\n"
                    f"Suggestion: {suggestion}",
                    error=True,
                )

        key = self._current_session_key()
        started = time.monotonic()
        outcome = "ok"
        blocked = self._recovery_block_result(operation_name)
        if blocked is not None:
            self._log_browser_action(key, operation_name, started, "recovering", blocked)
            return blocked
        try:
            result = self._run_in_worker(_do_operation, timeout=timeout)
            if getattr(result, "is_error", False):
                outcome = "error"
            elif getattr(result, "conclusion", None) is not None:
                outcome = "pending"
            self._log_browser_action(key, operation_name, started, outcome, result)
            return result
        except WorkerRestarted as e:
            blocked = self._recovery_block_result(operation_name, e) or ToolResult(
                f"Browser {operation_name} did not run: {e}", error=True)
            self._log_browser_action(key, operation_name, started, "recovering", blocked)
            return blocked
        except WorkerBusy as e:
            busy = ToolResult(
                f"Browser {operation_name} did not run: {e}. "
                "The browser is busy with other operations; retry shortly.",
                error=True)
            self._log_browser_action(key, operation_name, started, "busy", busy)
            return busy
        except TimeoutError as e:
            self._log_browser_action(key, operation_name, started, "timeout")
            # _run_in_worker 已在超时处触发自愈（杀 Chrome → 换代重建 worker）
            return ToolResult(
                f"Browser {operation_name} timed out ({e}).\n"
                "The page may be blocked by a native dialog (print preview, "
                "certificate/permission prompt) or a frozen renderer.\n"
                "Recovery was started automatically; if the next call still fails, "
                "close the blocking dialog and retry, or call browser(action=\"reset\").",
                error=True,
            )
        except Exception as e:
            self._log_browser_action(key, operation_name, started, "exception")
            return ToolResult(f"Browser {operation_name} failed with worker error: {e}", error=True)

    @staticmethod
    def _pump_events(page) -> None:
        """派发空闲期积压的 Playwright 事件（网络/console/pageerror/dialog 回调）。

        同步 API 的事件回调只在有协议调用在飞时派发；worker 空闲期间到达的
        事件会排队，直接读缓冲会漏掉刚发生的请求与日志。读缓冲前先泵一次。
        """
        try:
            # 0ms 只发一次空协议调用；给驱动 20ms 把刚到达的 response/console
            # 事件派发完，避免「请求刚完成就调 requests()」仍读不到。
            page.wait_for_timeout(20)
        except Exception:  # noqa: BLE001 —— 泵失败不阻断读取
            pass

    def _log_browser_action(self, session_key: str, action: str, started: float,
                            outcome: str, result=None) -> None:
        try:
            sess = self._session_for(session_key)
            tab = sess.tabs.active
            detail = ""
            if outcome in ("error", "exception", "timeout", "recovering") and result is not None:
                detail = (getattr(result, "output", "") or "").splitlines()[0][:200]
            logger.info(
                "[BrowserAction] session=%s tab=%s action=%s duration_ms=%d "
                "outcome=%s error=%s",
                session_key, tab, action, int((time.monotonic() - started) * 1000),
                outcome, detail,
            )
        except Exception:
            pass

    def _attach_page_state(self, result: ToolResult, page, *, navigated: bool = False,
                           console_since: int = 0) -> ToolResult:
        """动作成功后追加页面状态，避免模型下一步拿旧 ref 盲操作。"""
        try:
            actual_tab = self._find_tab_index(page)
            if actual_tab is not None:
                try:
                    self._read_session().tab_urls[actual_tab] = page.url or ""
                except Exception:
                    pass
            console = list(self._console_buffers.get(actual_tab) or [])[console_since:]
            errors = sum(1 for item in console if item[0] == "error")
            warnings = sum(1 for item in console if item[0] == "warning")
            network = list(self._request_buffers.get(actual_tab) or [])
            counts = _status_counts(network)
            page_errors = len(self._page_error_buffers.get(actual_tab) or [])
            suffix = (
                "\n\n### Page\n"
                f"- URL: {page.url}\n"
                f"- Title: {page.title()}\n"
                f"- Network: {len(network)} req (2xx:{counts['2xx']} "
                f"4xx:{counts['4xx']} 5xx:{counts['5xx']} failed:{counts['failed']})\n"
                f"- Console: {errors} errors, {warnings} warnings / "
                f"PageError: {page_errors}"
            )
            if navigated:
                suffix += "\n- Navigation: page changed; run snapshot before reusing refs."
        except Exception:  # noqa: BLE001 —— 状态附加失败不影响动作结果
            return result
        return ToolResult(
            output=(result.output or "") + suffix,
            meta=result.meta,
        )

    def navigate(self, url: str, tab_index: int | None = None,
                 approved_non_public: bool = False,
                 wait_until: str = "load",
                 timeout_ms: int = _NAV_TIMEOUT_MS,
                 reuse_tab: bool = False) -> ToolResult:
        """导航到 URL 并返回页面文本内容。

        Args:
            url: 目标 URL
            tab_index: 指定 tab 编号，None 表示创建新 tab
            approved_non_public: 用户已批准该非公网导航（由浏览器工具在批准后传入）。
                只跳过私网/环回判定；scheme 白名单与云元数据端点仍硬拒绝。
            wait_until: Playwright 的等待条件；搜索等重子资源页面可用 domcontentloaded。
            timeout_ms: 导航超时。
            reuse_tab: tab_index 为 None 时改为本会话最近使用的页（没有则借用池里的空闲页），
                而不是新建 tab（web_search 等需要复用同一会话页的场景）。

        Returns:
            ToolResult，data 包含 tab_index 字段
        """
        # A30: SSRF 防护，先于任何浏览器操作快速失败
        block_reason = check_navigate_url(url, allow_non_public=approved_non_public)
        if block_reason:
            return ToolResult(
                f"Error: 导航被拒绝 — {block_reason}", error=True
            )
        def _do_navigate(page, current_tab_index):
            page.goto(url, wait_until=wait_until, timeout=timeout_ms)
            # 等待 JavaScript 渲染和重定向
            time.sleep(1)
            title = page.title()

            # 提取页面文本内容（而非原始 HTML）
            try:
                text = page.inner_text("body")
            except Exception:
                # fallback: 如果 inner_text 失败（如页面结构异常），取 HTML
                text = page.content()
            original_len = len(text)
            truncated = original_len > _TRUNCATE_OUTPUT_CHARS
            if truncated:
                text = text[:_TRUNCATE_OUTPUT_CHARS] + "\n... (truncated)"
            length_note = (
                f"Content length: {original_len} chars "
                f"(showing first {_TRUNCATE_OUTPUT_CHARS})\n"
                if truncated else
                f"Content length: {original_len} chars\n"
            )

            return ToolResult(
                f"Navigated to {url}\n"
                f"Title: {title}\n"
                f"{length_note}"
                f"Tab index: {current_tab_index}\n\n"
                f"--- Page content ---\n{UNTRUSTED_DATA_BEGIN}{text}{UNTRUSTED_DATA_END}",
                meta={"tab_index": current_tab_index}
            )

        def _do_navigate_tab():
            error = self._ensure_connected()
            if error:
                return error
            if approved_non_public:
                origin = _url_origin(url)
                if origin:
                    self._approved_origins.add(origin)
            prev_tab = self._session_tab()
            prev_active = self._tabs.active
            # 创建新 tab、复用本会话 tab 或使用指定 tab
            if tab_index is not None:
                actual_tab_index = self._ensure_page(tab_index)
            elif reuse_tab:
                actual_tab_index = self._ensure_page(None)
            else:
                actual_tab_index = self._open_new_page()
            page = self._get_page(actual_tab_index)
            if not page:
                return ToolResult("Browser navigate failed: could not open tab", error=True)
            try:
                return _do_navigate(page, actual_tab_index)
            except Exception:
                # 本次新建的 tab 导航失败时关掉并从池中移除，避免留下
                # about:blank 墓碑并被设为活跃 tab；同时把本会话当前 tab
                # 与全局 active 恢复回调用前，避免后续动作静默落到空白页。
                if tab_index is None and not reuse_tab:
                    try:
                        self._close_page_internal(actual_tab_index, page)
                    except Exception:  # noqa: BLE001
                        pass
                    self._restore_failed_navigate_tab(prev_tab, prev_active, actual_tab_index)
                raise

        blocked = self._recovery_block_result("navigate")
        if blocked is not None:
            return blocked
        try:
            return self._run_in_worker(_do_navigate_tab, timeout=_nav_worker_timeout(timeout_ms))
        except WorkerRestarted as e:
            return self._recovery_block_result("navigate", e) or ToolResult(
                f"Browser navigate did not run: {e}", error=True)
        except WorkerBusy as e:
            return ToolResult(
                f"Browser navigate did not run: {e}. "
                "The browser is busy with other operations; retry shortly.",
                error=True)
        except TimeoutError as e:
            # worker 超时后不能再跨线程关页（违反 Playwright 单线程约束），
            # 新建的 tab 可能残留，如实告知并让用户显式 list/close。
            leftover = (
                "\nIf tab_index was omitted, a new tab may have been left open; "
                "call browser_tabs(action=\"list\") to check."
                if tab_index is None and not reuse_tab else ""
            )
            return ToolResult(
                f"Browser navigate timed out ({e}).\n"
                "The page may be blocked by a native dialog (print preview, "
                "certificate/permission prompt) or a frozen renderer.\n"
                "Recovery was started automatically; if the next call still fails, "
                "close the blocking dialog and retry, or call browser(action=\"reset\")."
                + leftover,
                error=True,
            )
        except Exception as e:
            msg = str(e)
            if "ERR_HTTP_RESPONSE_CODE_FAILURE" in msg:
                return ToolResult(
                    f"Browser navigate failed: {url} returned an HTTP error status "
                    f"with no response body (success responses without a body work). "
                    f"Retry with wait_until='commit', or call browser_api to read the "
                    f"status. Error: {msg}",
                    error=True,
                )
            return ToolResult(f"Browser navigate failed with worker error: {msg}", error=True)

    def screenshot(self, path: str, tab_index: int | None = None,
                   image_url: str | None = None) -> ToolResult:
        """截取当前页面的截图。

        Args:
            path: 截图保存路径
            tab_index: 指定 tab 编号，None 表示使用活跃 tab
            image_url: 前端可访问的图片 URL；缺省按文件名拼 ``/api/files/``
        """
        def _do_screenshot(page):
            if not os.path.isabs(path):
                abs_path = os.path.join(self._project_root, path)
            else:
                abs_path = path
            try:
                page.screenshot(
                    path=abs_path, full_page=True, timeout=_SCREENSHOT_TIMEOUT_MS
                )
            except Exception:  # noqa: BLE001 —— 长页/无合成帧时回退可视区域
                page.screenshot(
                    path=abs_path, full_page=False, timeout=_SCREENSHOT_TIMEOUT_MS
                )
            url = image_url or f"/api/files/{os.path.basename(abs_path)}"
            markdown_link = f"![Screenshot]({url})"
            return ToolResult(f"Screenshot saved to {abs_path}\n\n{markdown_link}")

        return self._execute_operation(f"screenshot({path})", _do_screenshot, tab_index=tab_index)

    def save_pdf(self, path: str, tab_index: int | None = None) -> ToolResult:
        """将当前页面保存为 PDF 文件。

        注意：PDF 导出仅对非 headless Chrome 且支持打印的页面有效。

        Args:
            path: PDF 保存路径
            tab_index: 指定 tab 编号，None 表示使用活跃 tab
        """
        def _do_save_pdf(page):
            if not os.path.isabs(path):
                abs_path = os.path.join(self._project_root, path)
            else:
                abs_path = path
            page.pdf(path=abs_path, format="A4", print_background=True)
            return ToolResult(f"PDF saved to {abs_path}")

        return self._execute_operation(f"save_pdf({path})", _do_save_pdf, tab_index=tab_index)

    def execute_script(self, script: str, tab_index: int | None = None) -> ToolResult:
        """在页面上执行 JavaScript 代码。

        Args:
            script: JavaScript 代码
            tab_index: 指定 tab 编号，None 表示使用活跃 tab
        """
        def _do_execute(page):
            try:
                exec_result = page.evaluate(script)
            except Exception as exc:
                if "Illegal return statement" in str(exc):
                    return ToolResult(
                        "Error: top-level `return` is not allowed in browser.execute. "
                        "请用表达式，或用 IIFE 包裹：(() => { ... })()",
                        error=True,
                    )
                raise
            result_str = json.dumps(exec_result, ensure_ascii=False, indent=2)
            if len(result_str) > _TRUNCATE_OUTPUT_CHARS:
                result_str = result_str[:_TRUNCATE_OUTPUT_CHARS] + "\n... (truncated)"
            return ToolResult(f"JavaScript result:\n{result_str}")

        return self._execute_operation("execute_script", _do_execute, tab_index=tab_index)

    def wait_for(self, selector: str, timeout: int = _ACTION_TIMEOUT_MS, tab_index: int | None = None) -> ToolResult:
        """等待 CSS 选择器出现。

        Args:
            selector: CSS 选择器
            timeout: 超时时间（毫秒）。会钳制在 ``_WAIT_FOR_MAX_TIMEOUT_MS`` 以内——
                等待时间超过 worker 预算时，调用方会先超时丢结果，而工作线程
                仍被占住（后续操作全部排队超时）。
            tab_index: 指定 tab 编号，None 表示使用活跃 tab
        """
        effective_ms = max(100, min(int(timeout), _WAIT_FOR_MAX_TIMEOUT_MS))

        def _do_wait(page):
            page.wait_for_selector(selector, timeout=effective_ms)
            return ToolResult(f"Element '{selector}' found")

        return self._execute_operation(
            f"wait_for({selector})", _do_wait, tab_index=tab_index,
            timeout=effective_ms / 1000 + 15,
        )

    def get_text(self, tab_index: int | None = None, selector: str | None = None,
                 limit: int | None = None) -> ToolResult:
        """获取页面文本。

        Args:
            tab_index: 指定 tab 编号，None 表示使用活跃 tab
            selector: CSS 选择器；给出时只返回该元素的文本，元素不存在即报错
            limit: 最多返回多少字符；None 表示默认上限
        """
        sel = str(selector or "").strip()
        max_chars = _TRUNCATE_SNAPSHOT_CHARS if limit is None else max(1, int(limit))

        def _do_get_text(page):
            if sel:
                locator = page.locator(sel).first
                if locator.count() == 0:
                    return ToolResult(f"Error: selector not found: {sel}", error=True)
                text = locator.inner_text()
                label = f"Text of '{sel}'"
            else:
                text = page.inner_text("body")
                label = "Page text"
            original_len = len(text)
            if original_len > max_chars:
                text = text[:max_chars] + (
                    f"\n... (showing first {max_chars} of {original_len} chars; "
                    "raise limit for more)")
            return ToolResult(f"{label} ({original_len} chars):\n{text}")

        return self._execute_operation("get_text", _do_get_text, tab_index=tab_index)

    def get_links(self, limit: int = 100,
                  tab_index: int | None = None) -> ToolResult:
        """获取页面上的链接（按 limit 截断并报告原始总数）。

        Args:
            limit: 最多返回多少条
            tab_index: 指定 tab 编号，None 表示使用活跃 tab
        """
        effective_limit = max(1, int(limit))

        def _do_get_links(page):
            data = page.evaluate("""
                (limit) => {
                    const all = Array.from(document.querySelectorAll('a[href]'))
                        .map(a => ({text: a.textContent?.trim() || '', href: a.href}))
                        .filter(l => l.href && !l.href.startsWith('javascript:'));
                    return {total: all.length, links: all.slice(0, limit)};
                }
            """, effective_limit)
            links = data.get("links") or []
            total = int(data.get("total") or 0)
            if not links:
                return ToolResult("No links found on page")
            lines = [f"- [{it['text'][:50]}]({it['href']})" for it in links]
            shown = (f"Found {total} links (showing {len(links)}; "
                     f"increase limit to see more):"
                     if total > len(links)
                     else f"Found {total} links:")
            return ToolResult(shown + "\n\n" + "\n".join(lines))

        return self._execute_operation("get_links", _do_get_links, tab_index=tab_index)

    # ==================== ref 定位交互（snapshot/find/click/fill/type/press） ====================

    def snapshot(self, tab_index: int | None = None, frame: int | None = None,
                 depth: int | None = None, boxes: bool = False,
                 save_path: str | None = None) -> ToolResult:
        """获取页面 AI accessibility snapshot 与原生 ref。

        返回的树中带 [ref=eN]（iframe 内 fNeM）的元素可用 click/fill/type/press
        定位；ref 在页面导航前保持稳定。frame 参数仅做范围校验，快照是 page-wide。
        depth 限制树深度（1–20），boxes 附带元素坐标；save_path 保存完整快照。
        """
        def _do_snapshot(page):
            actual_tab = self._find_tab_index(page) or 0
            lines, ref_map = self._build_snapshot(page, actual_tab, frame,
                                                  depth=depth, boxes=boxes)
            if not lines:
                return ToolResult("Snapshot empty: no accessible elements found", error=True)
            body = "\n".join(line for _indent, line in lines)
            if save_path:
                try:
                    os.makedirs(os.path.dirname(os.path.abspath(save_path)),
                                exist_ok=True)
                    with open(save_path, "w", encoding="utf-8") as f:
                        f.write(body)
                except OSError as exc:
                    return ToolResult(f"Error: cannot save snapshot: {exc}", error=True)
            if len(body) > _TRUNCATE_SNAPSHOT_CHARS:
                body = body[:_TRUNCATE_SNAPSHOT_CHARS] + "\n... (truncated)"
            visible_refs = {
                ref: entry for ref, entry in ref_map.items()
                if f"[ref={ref}]" in body
            }
            meta_refs = dict(list(visible_refs.items())[:_SNAPSHOT_META_MAX_REFS])
            fdesc = "" if frame is None else ", page-wide (iframe refs prefixed fN)"
            saved = f"Saved full snapshot to {save_path}\n" if save_path else ""
            return ToolResult(
                saved +
                f"Accessibility snapshot (tab {actual_tab}{fdesc}, {len(ref_map)} refs):\n"
                f"---\n{UNTRUSTED_DATA_BEGIN}{body}{UNTRUSTED_DATA_END}\n---\n"
                "Use a ref from this snapshot to interact: click / fill / type / press. "
                "fill and type need a textbox/combobox ref or a contenteditable element. "
                "Refs are Playwright aria-refs; they stay valid until the page navigates.",
                meta={"refs": meta_refs},
            )

        return self._execute_operation("snapshot", _do_snapshot, tab_index=tab_index)

    def find(self, pattern: str, tab_index: int | None = None, frame: int | None = None) -> ToolResult:
        """在页面 accessibility snapshot 中搜索匹配 role 或 name 的元素。

        Args:
            pattern: 正则表达式或子串（大小写不敏感），匹配 role 或 name
            tab_index: 指定 tab 编号，None 表示使用活跃 tab
            frame: 指定 frame 索引（见 get_frames），None 表示主 frame
        """
        def _do_find(page):
            actual_tab = self._find_tab_index(page) or 0
            lines, ref_map = self._build_snapshot(page, actual_tab, frame)
            try:
                rx = re.compile(pattern, re.IGNORECASE)
            except re.error:
                rx = None

            matches: list[int] = []
            for i, (_indent, line) in enumerate(lines):
                if "[ref=" not in line:
                    continue
                if rx:
                    if rx.search(line):
                        matches.append(i)
                elif pattern.lower() in line.lower():
                    matches.append(i)

            if not matches:
                return ToolResult(
                    f"No element matches '{pattern}' in tab {actual_tab} "
                    f"({len(ref_map)} refs). Try the 'snapshot' action."
                )

            out_lines = []
            for idx in matches:
                start = max(0, idx - 1)
                end = min(len(lines), idx + 2)
                if out_lines:
                    out_lines.append("  ...")
                for j in range(start, end):
                    marker = ">" if j == idx else " "
                    out_lines.append(f"{marker} {lines[j][1]}")
            snippet = "\n".join(out_lines)
            visible_refs = {
                ref: entry for ref, entry in ref_map.items()
                if f"[ref={ref}]" in snippet
            }
            meta_refs = dict(list(visible_refs.items())[:_SNAPSHOT_META_MAX_REFS])
            return ToolResult(
                f"Found {len(matches)} element(s) matching '{pattern}' (tab {actual_tab}; "
                "refs refreshed, page navigation invalidates them):\n"
                f"{UNTRUSTED_DATA_BEGIN}{snippet}{UNTRUSTED_DATA_END}",
                meta={"refs": meta_refs},
            )

        return self._execute_operation("find", _do_find, tab_index=tab_index)

    def click(self, ref: str, button: str = "left", tab_index: int | None = None,
              frame: int | None = None) -> ToolResult:
        """点击 snapshot 中指定 ref 的元素（支持右键/中键）。"""
        def _do_click(page):
            actual_tab = self._find_tab_index(page) or 0
            entry = self._resolve_ref(actual_tab, ref, frame)
            base = self._resolve_frame(page, frame)
            loc = self._locator_for(base, entry)
            loc.click(button=button, timeout=_ACTION_TIMEOUT_MS)
            return ToolResult(
                f"Clicked [{ref}] ({entry['role']} \"{entry['name']}\") "
                f"[{button}]",
                meta={"tab_index": actual_tab},
            )

        return self._execute_operation("click", _do_click, tab_index=tab_index)

    def fill(self, ref: str, text: str, tab_index: int | None = None,
             frame: int | None = None) -> ToolResult:
        """向 snapshot 中指定 ref 的输入框填入文本（触发一次 input 事件）。"""
        def _do_fill(page):
            actual_tab = self._find_tab_index(page) or 0
            entry = self._resolve_ref(actual_tab, ref, frame)
            base = self._resolve_frame(page, frame)
            loc = self._locator_for(base, entry)
            ensure_editable(loc, entry, ref, "fill")
            loc.fill(text, timeout=_ACTION_TIMEOUT_MS)
            return ToolResult(
                f"Filled [{ref}] ({entry['role']} \"{entry['name']}\") with {len(text)} chars",
                meta={"tab_index": actual_tab},
            )

        return self._execute_operation("fill", _do_fill, tab_index=tab_index)

    def type(self, ref: str, text: str, tab_index: int | None = None,
             frame: int | None = None) -> ToolResult:
        """向 snapshot 中指定 ref 的元素逐键输入文本（触发按键级事件）。"""
        def _do_type(page):
            actual_tab = self._find_tab_index(page) or 0
            entry = self._resolve_ref(actual_tab, ref, frame)
            base = self._resolve_frame(page, frame)
            loc = self._locator_for(base, entry)
            ensure_editable(loc, entry, ref, "type")
            # 逐键输入前先清空，保持与 fill 相同的“替换”语义
            loc.fill("", timeout=_ACTION_TIMEOUT_MS)
            loc.press_sequentially(text, delay=_TYPE_DELAY_MS)
            return ToolResult(
                f"Typed {len(text)} chars into [{ref}] ({entry['role']} \"{entry['name']}\")",
                meta={"tab_index": actual_tab},
            )

        return self._execute_operation("type", _do_type, tab_index=tab_index)

    def press(self, ref: str | None, key: str, tab_index: int | None = None,
              frame: int | None = None) -> ToolResult:
        """按指定键。

        Args:
            ref: snapshot 中的元素 ref；None 表示在页面全局按（page.keyboard.press）
            key: 按键名（Enter/Tab/Escape/ArrowDown/Backspace 等）
            tab_index: 指定 tab 编号，None 表示使用活跃 tab
            frame: 指定 frame 索引（见 get_frames），None 表示主 frame
        """
        def _do_press(page):
            actual_tab = self._find_tab_index(page) or 0
            if ref:
                entry = self._resolve_ref(actual_tab, ref, frame)
                base = self._resolve_frame(page, frame)
                loc = self._locator_for(base, entry)
                loc.press(key)
                return ToolResult(
                    f"Pressed '{key}' on [{ref}] ({entry['role']} \"{entry['name']}\")",
                    meta={"tab_index": actual_tab},
                )
            # Frame 无独立 keyboard API：page 级按键统一走 page.keyboard（发给当前聚焦元素）
            page.keyboard.press(key)
            return ToolResult(f"Pressed '{key}' (page level)", meta={"tab_index": actual_tab})

        return self._execute_operation("press", _do_press, tab_index=tab_index)

    # ==================== 增强交互（scroll/hover/drag/upload/fill_form） ====================

    def scroll(self, direction: str = "down", amount: int = 800, ref: str | None = None,
               frame: int | None = None, tab_index: int | None = None) -> ToolResult:
        """滚动页面或滚动到指定元素。

        Args:
            direction: down/up（按 amount 像素滚动）/ top/bottom（到顶/到底）/ to_element（滚动到 ref）
            amount: down/up 的滚动像素量（默认 800）
            ref: direction='to_element' 时目标元素 ref
            frame: 指定 frame 索引（见 get_frames），None 表示主 frame
            tab_index: 指定 tab 编号，None 表示使用活跃 tab
        """
        def _do_scroll(page):
            actual_tab = self._find_tab_index(page) or 0
            if direction == "to_element":
                if not ref:
                    return ToolResult("Error: 'ref' is required for scroll direction='to_element'", error=True)
                entry = self._resolve_ref(actual_tab, ref, frame)
                base = self._resolve_frame(page, frame)
                loc = self._locator_for(base, entry)
                loc.scroll_into_view_if_needed(timeout=_ACTION_TIMEOUT_MS)
                return ToolResult(
                    f"Scrolled [{ref}] ({entry['role']} \"{entry['name']}\") into view",
                    meta={"tab_index": actual_tab},
                )
            delta = {"up": -amount, "down": amount}.get(direction)
            if delta is not None:
                base = self._resolve_frame(page, frame)
                base.evaluate(f"window.scrollBy(0, {delta})")
                return ToolResult(f"Scrolled {direction} by {amount}px", meta={"tab_index": actual_tab})
            if direction == "top":
                base = self._resolve_frame(page, frame)
                base.evaluate("window.scrollTo(0, 0)")
                return ToolResult("Scrolled to top", meta={"tab_index": actual_tab})
            if direction == "bottom":
                base = self._resolve_frame(page, frame)
                base.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                return ToolResult("Scrolled to bottom", meta={"tab_index": actual_tab})
            return ToolResult(
                f"Error: unknown direction '{direction}' (use down/up/top/bottom/to_element)", error=True
            )

        return self._execute_operation("scroll", _do_scroll, tab_index=tab_index)

    def hover(self, ref: str, frame: int | None = None, tab_index: int | None = None) -> ToolResult:
        """悬停到 snapshot 中指定 ref 的元素。"""
        def _do_hover(page):
            actual_tab = self._find_tab_index(page) or 0
            entry = self._resolve_ref(actual_tab, ref, frame)
            base = self._resolve_frame(page, frame)
            loc = self._locator_for(base, entry)
            loc.hover(timeout=_ACTION_TIMEOUT_MS)
            return ToolResult(
                f"Hovered [{ref}] ({entry['role']} \"{entry['name']}\")",
                meta={"tab_index": actual_tab},
            )

        return self._execute_operation("hover", _do_hover, tab_index=tab_index)

    def drag(self, ref: str, target_ref: str, frame: int | None = None,
             tab_index: int | None = None) -> ToolResult:
        """把 snapshot 中 ref 元素拖拽到 target_ref 元素上。"""
        def _do_drag(page):
            actual_tab = self._find_tab_index(page) or 0
            base = self._resolve_frame(page, frame)
            src = self._resolve_ref(actual_tab, ref, frame)
            dst = self._resolve_ref(actual_tab, target_ref, frame)
            src_loc = self._locator_for(base, src)
            dst_loc = self._locator_for(base, dst)
            src_loc.drag_to(dst_loc, timeout=_ACTION_TIMEOUT_MS)
            try:
                draggable = src_loc.get_attribute("draggable")
            except Exception:
                draggable = None
            if draggable not in (True, "true", "True"):
                return ToolResult(
                    f"Dragged [{ref}] ({src['role']} \"{src['name']}\") onto "
                    f"[{target_ref}], but the source has no draggable=true attribute; "
                    "the drag may not have changed the page.",
                    meta={"tab_index": actual_tab},
                )
            return ToolResult(
                f"Dragged [{ref}] ({src['role']} \"{src['name']}\") onto [{target_ref}]",
                meta={"tab_index": actual_tab},
            )

        return self._execute_operation("drag", _do_drag, tab_index=tab_index)

    def upload(self, ref: str, path: str, frame: int | None = None,
               tab_index: int | None = None) -> ToolResult:
        """向 snapshot 中指定 ref 的文件输入框上传本地文件。"""
        def _do_upload(page):
            actual_tab = self._find_tab_index(page) or 0
            entry = self._resolve_ref(actual_tab, ref, frame)
            base = self._resolve_frame(page, frame)
            loc = self._locator_for(base, entry)
            loc.set_input_files(path, timeout=_ACTION_TIMEOUT_MS)
            # CDP 的 DOM.setInputFiles 不校验 input 类型：对 input[type=text]
            # 等非 file 控件静默 no-op，Playwright 却按成功返回。必须回读确认。
            # 目标可以是 <label>（Playwright 会 retarget 到关联 input），
            # 所以取 el.control 回落；导航/自动提交导致元素脱离时不阻断。
            try:
                attached = loc.evaluate(
                    "el => (el.control ?? el).files?.length ?? 0",
                    timeout=_ACTION_TIMEOUT_MS,
                )
            except Exception:  # noqa: BLE001
                attached = None
            if attached == 0:
                return ToolResult(
                    f"Error: [{ref}] ({entry['role']} \"{entry['name']}\") did not "
                    "accept the file (no files attached). Target must be an "
                    "<input type=\"file\"> element.",
                    error=True,
                )
            return ToolResult(
                f"Uploaded file to [{ref}] ({entry['role']} \"{entry['name']}\"): "
                f"{os.path.normpath(path)}",
                meta={"tab_index": actual_tab},
            )

        return self._execute_operation("upload", _do_upload, tab_index=tab_index)

    def select_option(self, ref: str, value: str | list[str] | None = None,
                      label: str | None = None, frame: int | None = None,
                      tab_index: int | None = None) -> ToolResult:
        """选择原生 <select> 的选项（按 value 或可见 label）。"""
        def _do_select(page):
            actual_tab = self._find_tab_index(page) or 0
            entry = self._resolve_ref(actual_tab, ref, frame)
            base = self._resolve_frame(page, frame)
            loc = self._locator_for(base, entry)
            ensure_selectable(loc, ref, "select_option")
            kwargs = {"timeout": _ACTION_TIMEOUT_MS}
            if label is not None:
                kwargs["label"] = label
            else:
                kwargs["value"] = value
            loc.select_option(**kwargs)
            target = f"label={label!r}" if label is not None else f"value={value!r}"
            return ToolResult(
                f"Selected [{ref}] ({entry['role']} \"{entry['name']}\") {target}",
                meta={"tab_index": actual_tab},
            )

        return self._execute_operation("select_option", _do_select, tab_index=tab_index)

    def fill_form(self, fields: list[dict], frame: int | None = None,
                  tab_index: int | None = None) -> ToolResult:
        """批量填充表单：fields=[{ref, value}, ...]，单个 worker 任务内顺序填充。"""
        def _do_fill_form(page):
            actual_tab = self._find_tab_index(page) or 0
            base = self._resolve_frame(page, frame)
            results = []
            planned = []
            # 先全部解析/校验再落笔：后面的字段非法时，前面的字段不会被改掉。
            for field in fields or []:
                ref = field.get("ref")
                value = field.get("value")
                if not ref or value is None:
                    results.append(f"  [{ref}]: skipped (missing ref/value)")
                    continue
                try:
                    entry = self._resolve_ref(actual_tab, ref, frame)
                    loc = self._locator_for(base, entry)
                    ensure_editable(loc, entry, ref, "fill_form")
                except Exception as e:  # noqa: BLE001
                    return ToolResult(
                        f"Fill form aborted before writing: [{ref}] {e}\n"
                        f"Fields filled: none",
                        error=True,
                    )
                planned.append((ref, value, entry, loc))
            filled: list[str] = []
            for ref, value, entry, loc in planned:
                try:
                    loc.fill(str(value), timeout=_ACTION_TIMEOUT_MS)
                except Exception as e:  # noqa: BLE001
                    done = ", ".join(filled) if filled else "none"
                    return ToolResult(
                        f"Fill form failed at [{ref}]: {e}\n"
                        f"Fields filled before failure: {done}",
                        error=True,
                    )
                filled.append(f"[{ref}]")
                results.append(
                    f"  Filled [{ref}] ({entry['role']} \"{entry['name']}\") with {len(str(value))} chars"
                )
            return ToolResult(
                f"Fill form ({len(fields or [])} fields):\n" + "\n".join(results),
                meta={"tab_index": actual_tab},
            )

        return self._execute_operation("fill_form", _do_fill_form, tab_index=tab_index)

    # ==================== 结构化提取（extract/extract_table） ====================

    def extract(self, selector: str, attribute: str = "text", limit: int = 50,
                frame: int | None = None, tab_index: int | None = None) -> ToolResult:
        """按 CSS 选择器批量提取元素文本或属性值。"""
        def _do_extract(page):
            base = self._resolve_frame(page, frame)
            js = (
                "({sel, attr, limit}) => Array.from(document.querySelectorAll(sel))"
                ".slice(0, limit)"
                ".map(el => attr === 'text' ? (el.textContent || '').trim() "
                ": (el.getAttribute(attr) ?? el[attr] ?? ''))"
            )
            try:
                # evaluate 只接受 1 个 arg，多个参数必须打包成一个对象
                data = base.evaluate(js, {"sel": selector, "attr": attribute, "limit": limit})
            except Exception as e:
                return ToolResult(f"Error: extract failed — {e}", error=True)
            if not data:
                return ToolResult(f"No elements match selector '{selector}'")
            lines = [f"{i + 1}. {str(v)}" for i, v in enumerate(data)]
            return ToolResult(
                f"Extracted {len(data)} element(s) via '{selector}' (attr={attribute}):\n"
                + "\n".join(lines)
            )

        return self._execute_operation("extract", _do_extract, tab_index=tab_index)

    def extract_table(self, index: int = 0, frame: int | None = None,
                      tab_index: int | None = None) -> ToolResult:
        """把页面第 index 个 <table> 转为 markdown 表格。"""
        def _do_extract_table(page):
            base = self._resolve_frame(page, frame)
            try:
                rows = base.evaluate(
                    "(i) => { const table = document.querySelectorAll('table')[i];"
                    " if (!table) return []; return Array.from(table.rows)"
                    ".map(r => Array.from(r.cells).map(c => (c.textContent || '').trim())); }",
                    index,
                )
            except Exception as e:
                return ToolResult(f"Error: extract_table failed — {e}", error=True)
            if not rows:
                return ToolResult(f"No <table> elements found (or table {index} is empty)")
            if not rows[0]:
                return ToolResult(f"Table {index} has no cells")

            def _fmt_row(cells):
                return "| " + " | ".join(str(c).replace("|", "\\|") for c in cells) + " |"

            header = _fmt_row(rows[0])
            sep = "| " + " | ".join("---" for _ in rows[0]) + " |"
            body_lines = [_fmt_row(r) for r in rows[1:]]
            out = "\n".join([header, sep] + body_lines)
            if len(out) > _TRUNCATE_OUTPUT_CHARS:
                out = out[:_TRUNCATE_OUTPUT_CHARS] + "\n... (truncated)"
            return ToolResult(f"Table {index} ({len(rows) - 1} data rows):\n{out}")

        return self._execute_operation("extract_table", _do_extract_table, tab_index=tab_index)

    # ==================== 下载（download） ====================

    @staticmethod
    def _short_error(exc: Exception) -> str:
        """Playwright 异常常带多行 Call log；回执只保留首行。"""
        text = str(exc).strip()
        return text.splitlines()[0][:300] if text else type(exc).__name__

    def download(self, ref: str | None = None, url: str | None = None, save_path: str | None = None,
                 save_dir: str | None = None, tab_index: int | None = None,
                 approved_non_public: bool = False) -> ToolResult:
        """下载文件：点击 ref 触发，或直接导航到下载 URL。

        Args:
            ref: 触发下载的元素 ref（点击后等待下载）
            url: 直接导航到的下载 URL（与 ref 二选一）
            save_path: 保存路径（绝对路径，由工具层解析）；缺省用 suggested_filename
            save_dir: 未给 save_path 时的保存目录（工具层默认工作区 downloads/）
            tab_index: 指定 tab 编号，None 表示使用活跃 tab
            approved_non_public: 非公网下载 URL 已获批准（由工具层审批后传入）
        """
        def _do_download(page):
            actual_tab = self._find_tab_index(page) or 0
            if not url and not ref:
                return ToolResult("Error: download requires 'ref' (trigger) or 'url'", error=True)
            # 审批通过的 origin 同时放行 document 导航（路由监听）与下载 URL 复核。
            if url and approved_non_public:
                origin = _url_origin(url)
                if origin:
                    self._approved_origins.add(origin)
            before_url = page.url
            try:
                with page.expect_download(timeout=_DOWNLOAD_TIMEOUT_MS) as dl_info:
                    if url:
                        try:
                            page.goto(url, wait_until="commit", timeout=_NAV_TIMEOUT_MS)
                        except Exception as exc:  # noqa: BLE001
                            # 直接指向下载资源时 goto 会抛 "Download is starting"；
                            # 下载事件已被 expect_download 接住，不应把它当失败。
                            if "Download is starting" not in str(exc):
                                raise
                    else:
                        entry = self._resolve_ref(actual_tab, ref)
                        loc = self._locator_for(page, entry)
                        loc.click(timeout=_ACTION_TIMEOUT_MS)
            except Exception as exc:  # noqa: BLE001
                # 只有 URL 路径的「等待下载事件超时」才归因于非附件链接；
                # ref 失效/点击失败等要保持原始错误，避免误导模型。
                if not url or "timeout" not in str(exc).lower():
                    return ToolResult(
                        f"Browser download failed: {self._short_error(exc)}", error=True
                    )
                # URL 不是 Content-Disposition: attachment 时不会触发 download 事件，
                # goto 已经把页面导航走；恢复原页面并给出可读提示。
                if page.url != before_url:
                    try:
                        page.goto(before_url, wait_until="commit", timeout=5000)
                    except Exception:
                        pass
                return ToolResult(
                    "Browser download failed: 该 URL 没有触发下载事件（通常不是 "
                    "Content-Disposition: attachment 链接）。请用 navigate 查看，"
                    "或用 bash/curl 下载；当前标签页已恢复到调用前的 URL。"
                    f" 原始错误: {self._short_error(exc)}",
                    error=True,
                )
            download = dl_info.value
            # 下载 URL 可能由 ref 点击后重定向得到，落盘前再校验一次。
            download_url = getattr(download, "url", "")
            if isinstance(download_url, str) and download_url:
                # ref 触发时点击前不知道下载 URL：只要该 origin 已经由导航审批
                # 放行（本次直接批准或早先 navigate 批准），就同样允许下载。
                # 只按 origin 放行：重定向到别的私网 origin 仍需另一份批准，
                # 不能因为本次请求已被批准就整体豁免非公网检查。
                origin = _url_origin(download_url)
                allow = origin in self._approved_origins
                block = check_navigate_url(download_url, allow_non_public=allow)
                if block:
                    return ToolResult(
                        f"Error: download URL blocked: {block}\n"
                        "如需下载该地址，先用 browser_navigate 打开它并通过审批"
                        "（同一 origin 的下载随之放行），或把下载 URL 直接传给 download 走审批。",
                        error=True,
                    )
            suggested = download.suggested_filename
            if save_path:
                abs_path = save_path if os.path.isabs(save_path) else os.path.join(self._project_root, save_path)
            elif save_dir:
                os.makedirs(save_dir, exist_ok=True)
                abs_path = os.path.join(save_dir, suggested)
            else:
                abs_path = os.path.join(self._project_root, suggested)
            # 下载可能被浏览器/服务端取消；failure() 会等下载结束并返回原因，
            # 先查一次，避免把「下载失败」误报成 save_as 的 ENOENT。
            try:
                failure = download.failure()
            except Exception:  # noqa: BLE001 —— 连接异常时仍尝试落盘
                failure = None
            if failure:
                return ToolResult(
                    f"Browser download failed before saving: {failure}\n"
                    "The file was not saved; check the URL/server and retry.",
                    error=True,
                )
            try:
                download.save_as(abs_path)
            except Exception as exc:  # noqa: BLE001 —— 附上下载失败原因，便于定位
                artifact = ""
                try:
                    path_value = download.path()
                    if isinstance(path_value, str):
                        artifact = path_value
                except Exception:  # noqa: BLE001
                    artifact = ""
                detail = ""
                if artifact:
                    try:
                        detail = (f"\nDownload artifact: {artifact} "
                                  f"(exists={os.path.exists(artifact)})")
                    except OSError:
                        detail = f"\nDownload artifact: {artifact}"
                logger.warning(
                    "[BrowserService] download save_as failed: %s artifact=%r exists=%s",
                    self._short_error(exc), artifact,
                    os.path.exists(artifact) if artifact else None,
                )
                return ToolResult(
                    f"Browser download failed while saving: {self._short_error(exc)}\n"
                    f"Failure reason: {failure or 'none reported'}.{detail} "
                    "The downloaded temp file was missing when saving; retry the download.",
                    error=True,
                )
            return ToolResult(
                f"Downloaded '{suggested}' -> {abs_path} (tab {actual_tab})",
                meta={"tab_index": actual_tab, "file": abs_path, "filename": suggested},
            )

        return self._execute_operation("download", _do_download, tab_index=tab_index,
                                        timeout=_DOWNLOAD_WORKER_TIMEOUT)

    # ==================== 弹窗（dialogs） ====================

    def dialogs(self, clear: bool = False, tab_index: int | None = None) -> ToolResult:
        """返回该 tab 捕获的 JS 弹窗（alert/confirm/prompt）。弹窗已被自动关闭。"""
        def _do_dialogs(page):
            actual_tab = self._find_tab_index(page) or 0
            buf = self._dialog_buffers.get(actual_tab)
            if not buf:
                return ToolResult("No dialogs captured yet.")
            msgs = list(buf)
            if clear:
                buf.clear()
            if not msgs:
                return ToolResult("No dialogs captured.")
            lines = []
            for item in msgs:
                t, m = item[0], item[1]
                line = f"[{t}] {m}"
                if len(item) > 2:
                    line += f" (default: {item[2]!r})"
                lines.append(line)
            return ToolResult(
                f"Dialogs (tab {actual_tab}, {len(lines)}):\n" + "\n".join(lines)
            )

        return self._execute_operation("dialogs", _do_dialogs, tab_index=tab_index)

    # ==================== iframe（get_frames） ====================

    def get_frames(self, tab_index: int | None = None) -> ToolResult:
        """列出当前页面的所有 frame（index 0 为主 frame，其余为 iframe）。"""
        def _do_get_frames(page):
            frames = page.frames
            if not frames:
                return ToolResult("No frames found")
            lines = []
            for i, f in enumerate(frames):
                name = f.name or "(unnamed)"
                url = f.url or "(no url)"
                tag = " [MAIN]" if i == 0 else ""
                lines.append(f"  frame {i}: {name}{tag}\n    URL: {url}")
            return ToolResult(f"Frames ({len(lines)}):\n\n" + "\n".join(lines))

        return self._execute_operation("get_frames", _do_get_frames, tab_index=tab_index)

    # ==================== cookies（get/clear/set） ====================

    def get_cookies(self, url: str | None = None, tab_index: int | None = None) -> ToolResult:
        """返回当前站点 cookies；默认只读当前页同站，敏感值掩码。

        ``url`` 只允许当前 host 或其父域；跨站请求直接拒绝，避免把整个
        Chrome profile 的登录态交给调用方。
        """
        def _do_get_cookies(page):
            page_url = page.url or ""
            page_host = _cookie_host(page_url)
            target_url = url or page_url
            target_host = _cookie_host(target_url)
            if not target_host:
                return ToolResult(
                    "Error: no current page/site; navigate to a site first.", error=True)
            if url:
                allowed = bool(page_host) and (
                    target_host == page_host
                    or (target_host.count(".") >= 1 and page_host.endswith("." + target_host))
                )
                if not allowed:
                    return ToolResult(
                        f"Error: refusing to read cookies for {target_host}; "
                        "only the current site (or its parent domain) is allowed. "
                        "Navigate to that site first.",
                        error=True,
                    )
            ctx = page.context
            cookies = ctx.cookies(urls=[target_url])
            if not cookies:
                return ToolResult(f"No cookies found for {target_host}")
            lines = []
            masked = 0
            for c in cookies:
                name = c.get("name", "")
                value = c.get("value", "")
                if _cookie_sensitive(name, bool(c.get("httpOnly"))):
                    value = "***"
                    masked += 1
                lines.append(
                    f"  {name} = {value} "
                    f"(domain={c.get('domain')}, path={c.get('path')}, "
                    f"secure={c.get('secure')}, httpOnly={c.get('httpOnly')}, sameSite={c.get('sameSite')})"
                )
            head = f"Cookies for {target_host} ({len(cookies)}):"
            if masked:
                head += f"\nSensitive values masked: {masked}"
            return ToolResult(head + "\n" + "\n".join(lines))

        return self._execute_operation("get_cookies", _do_get_cookies, tab_index=tab_index)

    def clear_cookies(self, tab_index: int | None = None) -> ToolResult:
        """清除当前浏览器 context 的全部 cookies。"""
        def _do_clear_cookies(page):
            ctx = page.context
            ctx.clear_cookies()
            return ToolResult("All cookies cleared")

        return self._execute_operation("clear_cookies", _do_clear_cookies, tab_index=tab_index)

    def set_cookie(self, cookie: dict, tab_index: int | None = None) -> ToolResult:
        """设置一个 cookie：{name, value, domain, path, ...}（Playwright Cookie 字段）。"""
        def _do_set_cookie(page):
            ctx = page.context
            ctx.add_cookies([cookie])
            name = cookie.get("name")
            domain = cookie.get("domain")
            try:
                actual = [c for c in ctx.cookies() if c.get("name") == name]
                if actual:
                    domain = actual[-1].get("domain") or domain
            except Exception:  # noqa: BLE001
                pass
            return ToolResult(f"Cookie set: {name} (domain={domain})")

        return self._execute_operation("set_cookie", _do_set_cookie, tab_index=tab_index)

    def remove_cookie(self, name: str, domain: str | None = None,
                      path: str | None = None,
                      tab_index: int | None = None) -> ToolResult:
        """删除指定 cookie（可按 domain/path 收窄）。"""
        def _do_remove_cookie(page):
            ctx = page.context
            matched = [
                c for c in ctx.cookies()
                if c.get("name") == name
                and (not domain or c.get("domain") == domain)
                and (not path or c.get("path") == path)
            ]
            if not matched:
                return ToolResult(f"No cookie named '{name}' matched")
            ctx.clear_cookies(name=name, domain=domain or None, path=path or None)
            return ToolResult(f"Cookie removed: {name} ({len(matched)} cookie(s))")

        return self._execute_operation("remove_cookie", _do_remove_cookie,
                                       tab_index=tab_index)

    # ==================== localStorage / sessionStorage ====================

    def storage_get(self, kind: str = "local", tab_index: int | None = None) -> ToolResult:
        """读取 localStorage/sessionStorage；敏感键值掩码。"""
        storage = "localStorage" if kind == "local" else "sessionStorage"

        def _do_get(page):
            data = page.evaluate(
                """(name) => {
                    const s = window[name];
                    const out = {};
                    for (let i = 0; i < s.length; i++) {
                        const k = s.key(i);
                        out[k] = s.getItem(k);
                    }
                    return out;
                }""",
                storage,
            )
            if not isinstance(data, dict) or not data:
                return ToolResult(f"{storage} is empty")
            lines = []
            masked = 0
            for key, value in data.items():
                text = str(value)
                if _storage_sensitive(str(key)):
                    text = "***"
                    masked += 1
                lines.append(f"  {key} = {text[:500]}")
            head = f"{storage} ({len(data)}):"
            if masked:
                head += f"\nSensitive values masked: {masked}"
            return ToolResult(head + "\n" + "\n".join(lines))

        return self._execute_operation("storage_get", _do_get, tab_index=tab_index)

    def storage_set(self, kind: str, key: str, value: str,
                    tab_index: int | None = None) -> ToolResult:
        """写入一个 localStorage/sessionStorage 键。"""
        storage = "localStorage" if kind == "local" else "sessionStorage"

        def _do_set(page):
            page.evaluate(
                """(a) => { window[a.storage].setItem(a.key, a.value); return true; }""",
                {"storage": storage, "key": key, "value": value},
            )
            return ToolResult(f"{storage} set: {key}")

        return self._execute_operation("storage_set", _do_set, tab_index=tab_index)

    def storage_remove(self, kind: str, key: str,
                       tab_index: int | None = None) -> ToolResult:
        """删除一个 localStorage/sessionStorage 键。"""
        storage = "localStorage" if kind == "local" else "sessionStorage"

        def _do_remove(page):
            page.evaluate(
                """(a) => { window[a.storage].removeItem(a.key); return true; }""",
                {"storage": storage, "key": key},
            )
            return ToolResult(f"{storage} removed: {key}")

        return self._execute_operation("storage_remove", _do_remove, tab_index=tab_index)

    def storage_clear(self, kind: str = "local",
                      tab_index: int | None = None) -> ToolResult:
        """清空 localStorage/sessionStorage。"""
        storage = "localStorage" if kind == "local" else "sessionStorage"

        def _do_clear(page):
            page.evaluate("(name) => { window[name].clear(); return true; }", storage)
            return ToolResult(f"{storage} cleared")

        return self._execute_operation("storage_clear", _do_clear, tab_index=tab_index)

    # ==================== 后台接口 / 路由 / 仿真 / 证据 ====================

    def api_request(self, url: str, method: str = "GET",
                    headers: dict | None = None, params: dict | None = None,
                    json_body=None, data: str | None = None,
                    timeout: int = 30000,
                    tab_index: int | None = None) -> ToolResult:
        """用 context.request 调后台接口：共享浏览器 cookie，不受页面 CORS 限制。"""
        def _do_api(page):
            kwargs: dict = {
                "method": method.upper(),
                "headers": headers or {},
                "timeout": timeout,
                "fail_on_status_code": False,
            }
            if params:
                kwargs["params"] = params
            if json_body is not None:
                kwargs["data"] = json_body
            elif data is not None:
                kwargs["data"] = data
            resp = page.context.request.fetch(url, **kwargs)
            body = resp.text()
            lines = [f"{method.upper()} {url} -> {resp.status}"]
            try:
                lines.append("Response headers: " + json.dumps(
                    _redact_headers(dict(resp.headers)), ensure_ascii=False)[:2000])
            except Exception:
                pass
            if body:
                lines.append("Response body: " + body[:_BODY_MAX_CHARS * 4])
            return ToolResult("\n".join(lines), meta={"status": resp.status})

        return self._execute_operation("api_request", _do_api, tab_index=tab_index)

    def route(self, action: str, pattern: str = "", status: int = 200,
              body: str = "", headers: dict | None = None,
              delay_ms: int = 0, offline: bool | None = None,
              tab_index: int | None = None) -> ToolResult:
        """拦截/改写/延迟/中断请求，或切换 context 离线。"""
        def _do_route(page):
            if action == "offline":
                page.context.set_offline(bool(offline))
                return ToolResult(f"Offline mode: {bool(offline)}")
            if not pattern:
                return ToolResult("Error: pattern is required", error=True)
            route_pattern = _route_pattern(pattern)
            if action == "unroute":
                page.unroute(route_pattern)
                return ToolResult(f"Route removed: {pattern}")
            actual_tab = self._find_tab_index(page) or 0
            req_buf = self._request_buffers.get(actual_tab)
            if action == "mock":
                def _mock(route):
                    _log_route(req_buf, route.request, "mock",
                               status=status, headers=headers, body=body)
                    route.fulfill(status=status, body=body, headers=headers or {})
                page.route(route_pattern, _mock)
                return ToolResult(f"Route mocked: {pattern} -> {status}")
            if action == "abort":
                def _abort(route):
                    _log_route(req_buf, route.request, "abort")
                    route.abort()
                page.route(route_pattern, _abort)
                return ToolResult(f"Route aborted: {pattern}")
            if action == "delay":
                def _delayed(route):
                    # 不能用 time.sleep：route 回调跑在 Playwright 调度线程上，
                    # 睡死会连带卡住同页其它请求的事件派发。wait_for_timeout 走
                    # 协议等待，期间驱动仍能处理其它事件。
                    try:
                        page.wait_for_timeout(max(0, delay_ms))
                    except Exception:  # noqa: BLE001
                        # 延迟期间页面被关闭（reset / 关 tab）：请求随之作废。
                        return
                    try:
                        route.continue_()
                    except Exception:  # noqa: BLE001
                        pass
                page.route(route_pattern, _delayed)
                return ToolResult(f"Route delayed {delay_ms}ms: {pattern}")
            return ToolResult(f"Error: unknown route action '{action}'", error=True)

        return self._execute_operation("route", _do_route, tab_index=tab_index)

    def emulate(self, width: int | None = None, height: int | None = None,
                color_scheme: str | None = None, offline: bool | None = None,
                tab_index: int | None = None) -> ToolResult:
        """调整视口/配色/离线状态。"""
        def _do_emulate(page):
            notes = []
            if width is not None or height is not None:
                vp = page.viewport_size or {"width": 1280, "height": 720}
                page.set_viewport_size({
                    "width": int(width or vp["width"]),
                    "height": int(height or vp["height"]),
                })
                notes.append(f"viewport={page.viewport_size}")
            if color_scheme:
                page.emulate_media(color_scheme=color_scheme)
                notes.append(f"color_scheme={color_scheme}")
            if offline is not None:
                page.context.set_offline(bool(offline))
                notes.append(f"offline={bool(offline)}")
            return ToolResult("Emulated: " + ", ".join(notes) if notes
                              else "Nothing to emulate")

        return self._execute_operation("emulate", _do_emulate, tab_index=tab_index)

    def evidence_start(self, base_dir: str, name: str = "",
                       tab_index: int | None = None) -> ToolResult:
        """开始 tracing，创建证据目录。"""
        def _do_start(page):
            stamp = time.strftime("%Y%m%d-%H%M%S")
            suffix = f"-{name}" if name else ""
            path = os.path.join(base_dir, ".cili", "browser", "evidence",
                                f"{stamp}{suffix}")
            os.makedirs(os.path.join(path, "bodies"), exist_ok=True)
            page.context.tracing.start(screenshots=True, snapshots=True, sources=True)
            self._evidence_dir = path
            sess = self._read_session()
            recorded_tab = self._find_tab_index(page)
            sess.evidence_tab = recorded_tab
            sess.evidence_tabs = {recorded_tab} if recorded_tab is not None else set()
            sess.evidence_since = time.time()
            sess.evidence_context = page.context
            return ToolResult(
                f"Evidence started: {path} (tab {recorded_tab})",
                meta={"path": path, "tab_index": recorded_tab},
            )

        return self._execute_operation("evidence_start", _do_start, tab_index=tab_index)

    def evidence_stop(self, tab_index: int | None = None) -> ToolResult:
        """停止 tracing 并导出 trace/网络/console/pageerror/report。"""
        def _do_stop(page):
            path = self._evidence_dir
            if not path:
                return ToolResult("Error: evidence not started", error=True)
            os.makedirs(path, exist_ok=True)
            trace_path = os.path.join(path, "trace.zip")
            sess = self._read_session()
            evidence_ctx = sess.evidence_context or page.context
            evidence_ctx.tracing.stop(path=trace_path)
            since = sess.evidence_since
            active_tab = self._find_tab_index(page)
            # 导出要写 body 文件，先补读缓冲里延迟的响应 body（仍在 worker 线程）。
            for t in set(sess.evidence_tabs) | ({sess.evidence_tab}
                                                if sess.evidence_tab is not None else set()):
                self._read_pending_bodies(t)
            # 缓冲覆盖开始时的 tab 与录制期间同一 context 新开的 tab；
            # start 时页面未能定位（如 mock/已关闭）则退回活跃 tab。
            recorded_tabs = set(sess.evidence_tabs)
            if not recorded_tabs:
                fallback_tab = (sess.evidence_tab if sess.evidence_tab is not None
                                else active_tab)
                recorded_tabs = {fallback_tab if fallback_tab is not None else 0}
            # 报告页：显式 stop(tab_index) 优先；否则用仍在录制范围内的活跃 tab
            # （start → navigate 新开 tab 是常见流程），最后退回开始录制时的 tab。
            report_tab = tab_index
            if report_tab is None:
                report_tab = (active_tab if active_tab in recorded_tabs
                              else sess.evidence_tab)
            if report_tab is None:
                report_tab = active_tab or 0

            # 只取录制范围内的 tab 缓冲：别的标签页流量不能混入证据包。
            def _since_dicts(buffers):
                return sorted(
                    (item for t in recorded_tabs
                     for item in list(buffers.get(t) or ())
                     if float(item.get("ts") or 0) >= since),
                    key=lambda x: float(x.get("ts") or 0),
                )

            def _since_console(buffers):
                return [
                    item for t in recorded_tabs
                    for item in list(buffers.get(t) or ())
                    if (item[2] if len(item) > 2 else 0.0) >= since
                ]

            recorded_page = self._get_page(report_tab)
            if recorded_page is not None and recorded_page.is_closed():
                recorded_page = None
            report_page = recorded_page or page
            # 报告页不是当前活跃页时，整页截图重试需要临时切前台，截完切回来。
            active_page = self._get_page()
            if active_page is not None and active_page.is_closed():
                active_page = None
            focus_restore = (active_page if active_page is not None
                             and active_page is not report_page else None)
            notes: list[str] = []
            written, missing = _write_evidence_files(
                path,
                tab=report_tab,
                requests=_since_dicts(self._request_buffers),
                console=_since_console(self._console_buffers),
                page_errors=_since_dicts(self._page_error_buffers),
                ws=_since_dicts(self._ws_buffers),
                page=report_page,
                has_trace=True,
                focus_restore_page=focus_restore,
                notes=notes,
            )
            self._evidence_dir = None
            sess.evidence_tab = None
            sess.evidence_tabs = set()
            sess.evidence_since = 0.0
            sess.evidence_context = None
            shot_note = next((n for n in notes if n.startswith("screenshots/")), None)
            files = [
                shot_note if name == "screenshots/" and shot_note else name
                for name in _EVIDENCE_FILE_ORDER if name in written
            ]
            files_note = ", ".join(files) if files else "(none)"
            missing_note = (f"\nMissing: {', '.join(missing)}" if missing else "")
            return ToolResult(
                f"Evidence saved to {path}\n"
                f"Files: {files_note}{missing_note}",
                meta={"path": path, "missing": missing},
            )

        return self._execute_operation("evidence_stop", _do_stop, tab_index=tab_index)

    def verify(self, checks: list[dict], tab_index: int | None = None,
               evidence_base: str | None = None) -> ToolResult:
        """执行断言列表；失败时可选自动留证（截图/快照/网络/console）。"""
        def _do_verify(page):
            actual_tab = self._find_tab_index(page) or 0
            lines: list[str] = []
            failed = False
            for i, check in enumerate(checks):
                kind = str(check.get("kind") or "").lower()
                target = str(check.get("target") or "")
                expected = check.get("expected")
                status = "PASS"
                actual = ""
                try:
                    if kind == "url":
                        actual = page.url or ""
                        exp = str(expected)
                        ok = (actual == exp if check.get("match") == "equals"
                              else exp in actual)
                    elif kind == "status":
                        reqs = list(self._request_buffers.get(actual_tab) or [])
                        if target:
                            reqs = [r for r in reqs if _url_matches(
                                str(r.get("url", "")), target)]
                        if not reqs:
                            raise ValueError("no matching request captured")
                        actual = str(reqs[-1].get("status"))
                        ok = _status_matches(int(reqs[-1].get("status") or 0),
                                             str(expected))
                    elif kind in ("visible", "text", "value", "count"):
                        entry = self._resolve_ref(actual_tab, target)
                        loc = self._locator_for(page, entry)
                        if kind == "visible":
                            actual = str(loc.is_visible(timeout=2000))
                            if expected is None:
                                want = True
                            elif isinstance(expected, str):
                                want = expected.strip().lower() not in (
                                    "", "false", "0", "no", "off")
                            else:
                                want = bool(expected)
                            ok = (actual == "True") is want
                        elif kind == "text":
                            actual = loc.inner_text(timeout=2000)
                            exp = str(expected)
                            ok = (actual == exp if check.get("match") == "equals"
                                  else exp in actual)
                        elif kind == "value":
                            actual = loc.input_value(timeout=2000)
                            ok = actual == str(expected)
                        else:
                            actual = str(loc.count())
                            ok = int(expected) == int(actual)
                    else:
                        raise ValueError(f"unsupported check kind '{kind}'")
                    if not ok:
                        status = "FAIL"
                except Exception as exc:  # noqa: BLE001
                    status = "INCONCLUSIVE"
                    actual = str(exc)
                    ok = False
                if not ok:
                    failed = True
                lines.append(
                    f"[{status}] {i}. {kind} target={target!r} "
                    f"expected={expected!r} actual={actual!r}"
                )
            if failed and evidence_base:
                _capture_failure_evidence(self, page, actual_tab, evidence_base)
            return ToolResult(
                f"Verification ({len(checks)} checks, "
                f"{sum(1 for line in lines if line.startswith('[PASS]'))} passed):\n"
                + "\n".join(lines),
                error=failed,
            )

        return self._execute_operation("verify", _do_verify, tab_index=tab_index)

    # ==================== 导航（go_back/go_forward/reload） ====================

    def go_back(self, tab_index: int | None = None) -> ToolResult:
        """返回上一页。"""
        def _do_go_back(page):
            before = page.url
            try:
                resp = page.go_back(wait_until="commit", timeout=_HISTORY_TIMEOUT_MS)
            except Exception as e:  # noqa: BLE001 —— bfcache 回退可能不触发 load
                if "Timeout" in str(e) and page.url != before:
                    return ToolResult(f"Navigated back to {page.url}")
                raise
            if resp is not None:
                return ToolResult(f"Navigated back to {resp.url}")
            if page.url != before:
                if page.url == "about:blank":
                    return ToolResult(
                        f"Went back to about:blank (this tab has no earlier page); "
                        f"forward returns to {before}.",
                        meta={"url": page.url, "previous_url": before},
                    )
                return ToolResult(f"Navigated back to {page.url}")
            return ToolResult("No history to go back to")

        return self._execute_operation("go_back", _do_go_back, tab_index=tab_index)

    def go_forward(self, tab_index: int | None = None) -> ToolResult:
        """前进到下一页。"""
        def _do_go_forward(page):
            before = page.url
            try:
                resp = page.go_forward(wait_until="commit", timeout=_HISTORY_TIMEOUT_MS)
            except Exception as e:  # noqa: BLE001
                if "Timeout" in str(e) and page.url != before:
                    return ToolResult(f"Navigated forward to {page.url}")
                raise
            if resp is not None:
                return ToolResult(f"Navigated forward to {resp.url}")
            if page.url != before:
                return ToolResult(f"Navigated forward to {page.url}")
            return ToolResult("No forward history")

        return self._execute_operation("go_forward", _do_go_forward, tab_index=tab_index)

    def reload(self, tab_index: int | None = None) -> ToolResult:
        """重新加载当前页面。"""
        def _do_reload(page):
            page.reload(wait_until="load", timeout=_HISTORY_TIMEOUT_MS)
            return ToolResult(f"Reloaded page: {page.url}")

        return self._execute_operation("reload", _do_reload, tab_index=tab_index)

    # ==================== 诊断（console/requests） ====================

    def console(self, clear: bool = False, tab_index: int | None = None,
                limit: int = 20, console_type: str = "",
                since: float | None = None) -> ToolResult:
        """返回该 tab 捕获的浏览器 console 消息（自挂载以来累积）。

        limit 默认 20，避免广告/统计警告把上下文塞满；console_type 可按
        error/warning/info/log/debug 过滤；since 只保留最近 N 秒。
        """
        def _do_console(page):
            actual_tab = self._find_tab_index(page) or 0
            buf = self._console_buffers.get(actual_tab)
            if not buf:
                return ToolResult("No console messages captured yet.")
            raw = list(buf)
            buffered = len(raw)
            if clear:
                buf.clear()
            now = time.time()
            msgs = []
            for item in raw:
                t, m = item[0], item[1]
                ts = item[2] if len(item) > 2 else None
                if since is not None and ts is not None and now - ts > since:
                    continue
                msgs.append((t, m))
            if console_type:
                msgs = [(t, m) for t, m in msgs if t == console_type]
                if not msgs:
                    return ToolResult(
                        f"No console messages of type '{console_type}' "
                        f"(buffer has {buffered} message(s))."
                    )
            if not msgs:
                return ToolResult("No console messages captured.")
            limit_n = max(1, min(int(limit or 20), 200))
            total = len(msgs)
            msgs = msgs[-limit_n:]
            lines = [f"[{t}] {m}" for t, m in msgs]
            more = "" if total <= len(lines) else f" (showing last {len(lines)} of {total})"
            return ToolResult(
                f"Console messages (tab {actual_tab}, {len(lines)}{more}):\n"
                + "\n".join(lines)
            )

        return self._execute_operation("console", _do_console, tab_index=tab_index)

    def page_errors(self, clear: bool = False, tab_index: int | None = None,
                    limit: int = 20) -> ToolResult:
        """返回未捕获异常（pageerror），带堆栈。"""
        def _do_errors(page):
            actual_tab = self._find_tab_index(page) or 0
            buf = self._page_error_buffers.get(actual_tab)
            if not buf:
                return ToolResult("No page errors captured yet.")
            errors = list(buf)
            if clear:
                buf.clear()
            if not errors:
                return ToolResult("No page errors captured.")
            limit_n = max(1, min(int(limit or 20), 100))
            total = len(errors)
            errors = errors[-limit_n:]
            lines = []
            for i, err in enumerate(errors):
                head = f"[{i}] {err.get('name') or 'Error'}: {err.get('message', '')}"
                stack = (err.get("stack") or "").strip()
                if stack:
                    head += "\n" + "\n".join(stack.splitlines()[:20])
                lines.append(head)
            more = "" if total <= len(lines) else f" (showing last {len(lines)} of {total})"
            return ToolResult(
                f"Page errors (tab {actual_tab}, {len(lines)}{more}):\n"
                + "\n".join(lines)
            )

        return self._execute_operation("page_errors", _do_errors, tab_index=tab_index)

    def websocket_frames(self, clear: bool = False, tab_index: int | None = None,
                         limit: int = 100, direction: str = "",
                         url_filter: str = "") -> ToolResult:
        """返回 WebSocket 连接与收发帧。"""
        def _do_ws(page):
            actual_tab = self._find_tab_index(page) or 0
            buf = self._ws_buffers.get(actual_tab)
            if not buf:
                return ToolResult("No WebSocket frames captured yet.")
            frames = list(buf)
            if clear:
                buf.clear()
            if direction:
                frames = [f for f in frames if f.get("direction") == direction]
            if url_filter:
                frames = [f for f in frames if url_filter in str(f.get("url", ""))]
            if not frames:
                return ToolResult("No matching WebSocket frames.")
            limit_n = max(1, min(int(limit or 100), 500))
            total = len(frames)
            frames = frames[-limit_n:]
            lines = []
            for f in frames:
                d = f.get("direction", "")
                payload = str(f.get("payload") or "")
                lines.append(f"[{d}] {payload}" if payload else f"[{d}] {f.get('url', '')}")
            more = "" if total <= len(lines) else f" (showing last {len(lines)} of {total})"
            return ToolResult(
                f"WebSocket frames (tab {actual_tab}, {len(lines)}{more}):\n"
                + "\n".join(lines)
            )

        return self._execute_operation("websocket", _do_ws, tab_index=tab_index)

    def request_detail(self, index: int = -1, tab_index: int | None = None) -> ToolResult:
        """返回单条网络请求的完整详情（按列表下标，负数从末尾算）。"""
        def _do_detail(page):
            actual_tab = self._find_tab_index(page) or 0
            buf = self._request_buffers.get(actual_tab)
            if not buf:
                return ToolResult("No network requests captured yet.")
            reqs = list(buf)
            try:
                item = reqs[index]
            except IndexError:
                return ToolResult(
                    f"Request index {index} out of range (0..{len(reqs) - 1})",
                    error=True,
                )
            lines = [f"Request #{index if index >= 0 else len(reqs) + index}: "
                     f"{item.get('method')} {item.get('url')} {item.get('status')}"]
            if item.get("route_action"):
                lines.append(f"Route action: {item['route_action']}")
            if item.get("failure"):
                lines.append(f"Failure: {item['failure']}")
            if item.get("resource_type"):
                lines.append(f"Resource type: {item['resource_type']}")
            if item.get("redirect_chain"):
                lines.append("Redirect chain: " + " -> ".join(item["redirect_chain"]))
            if item.get("req_headers"):
                lines.append("Request headers: " + json.dumps(
                    _redact_headers(item["req_headers"]), ensure_ascii=False)[:2000])
            if item.get("resp_headers"):
                lines.append("Response headers: " + json.dumps(
                    _redact_headers(item["resp_headers"]), ensure_ascii=False)[:2000])
            if item.get("req_body"):
                lines.append("Request body: " + str(item["req_body"])[:2000])
            if item.get("body_text"):
                lines.append("Response body: " + str(item["body_text"])[:_BODY_MAX_CHARS])
            if item.get("timing"):
                lines.append("Timing: "
                             + json.dumps(item["timing"], ensure_ascii=False)[:1000])
            if item.get("size"):
                lines.append(f"Size: {item['size']} bytes")
            return ToolResult("\n".join(lines))

        return self._execute_operation("request_detail", _do_detail, tab_index=tab_index)

    def requests(self, clear: bool = False, details: bool = False, body: bool = False,
                 tab_index: int | None = None, include_extensions: bool = False,
                 filter_text: str = "", status: str = "", method: str = "",
                 resource_type: str = "", failed_only: bool = False,
                 limit: int = 200, since: float | None = None) -> ToolResult:
        """返回该 tab 捕获的网络请求，支持筛选与聚合。

        Args:
            clear: 读取后清空缓冲
            details: True 时展开请求/响应头（默认仅 方法 URL 状态码）
            body: True 时展开捕获到的响应 body（受 content-type/length 阈值限制）
            tab_index: 指定 tab 编号，None 表示使用活跃 tab
            filter_text: URL 正则（非法正则回退为子串）
            status: 状态筛选，如 "4xx"、"500"、"200-299"、"failed"
            method: HTTP 方法精确匹配（不区分大小写）
            resource_type: document/script/xhr/fetch/image/...
            failed_only: 只保留 requestfailed 条目
            limit: 最多返回末尾 N 条
            since: 只保留最近 N 秒
        """
        def _do_requests(page):
            actual_tab = self._find_tab_index(page) or 0
            buf = self._request_buffers.get(actual_tab)
            if not buf:
                return ToolResult("No network requests captured yet.")
            reqs = list(buf)
            if clear:
                buf.clear()
            hidden_ext = 0
            if not include_extensions:
                kept = []
                for r in reqs:
                    if str(r.get("url", "")).startswith("chrome-extension://"):
                        hidden_ext += 1
                    else:
                        kept.append(r)
                reqs = kept
            if since is not None:
                cutoff = time.time() - since
                reqs = [r for r in reqs if float(r.get("ts") or 0) >= cutoff]
            if filter_text:
                reqs = [r for r in reqs if _url_matches(r.get("url", ""), filter_text)]
            if method:
                reqs = [r for r in reqs if str(r.get("method", "")).upper() == method.upper()]
            if resource_type:
                reqs = [r for r in reqs
                        if str(r.get("resource_type", "")).lower() == resource_type.lower()]
            if failed_only:
                reqs = [r for r in reqs if r.get("failure") or r.get("status") == 0]
            if status:
                reqs = [r for r in reqs if _status_matches(int(r.get("status") or 0), status)]
            if not reqs:
                return ToolResult("No matching network requests.")
            total = len(reqs)
            counts = _status_counts(reqs)
            limit_n = max(1, min(int(limit or 200), 1000))
            reqs = reqs[-limit_n:]
            head = (
                f"Network requests (tab {actual_tab}, {len(reqs)} shown / {total} "
                f"matched) — 2xx:{counts['2xx']} 3xx:{counts['3xx']} "
                f"4xx:{counts['4xx']} 5xx:{counts['5xx']} failed:{counts['failed']}"
            )
            lines = []
            for r in reqs:
                line = f"{r['method']} {r['url']} {r['status']}"
                if r.get("route_action"):
                    line += f" [route:{r['route_action']}]"
                if r.get("failure"):
                    line += f" ({r['failure']})"
                if details:
                    if r.get("resource_type"):
                        line += f"\n  type: {r['resource_type']}"
                    if r.get("req_headers"):
                        line += "\n  req headers: " + json.dumps(
                            _redact_headers(r["req_headers"]), ensure_ascii=False)[:800]
                    if r.get("resp_headers"):
                        line += "\n  resp headers: " + json.dumps(
                            _redact_headers(r["resp_headers"]), ensure_ascii=False)[:800]
                    if r.get("req_body"):
                        line += "\n  req body: " + str(r["req_body"])[:_BODY_MAX_CHARS]
                if body and r.get("body_text"):
                    line += "\n  body: " + r["body_text"][:_BODY_MAX_CHARS]
                lines.append(line)
            suffix = f" ({hidden_ext} extension request(s) hidden)" if hidden_ext else ""
            return ToolResult(head + suffix + ":\n" + "\n".join(lines))

        return self._execute_operation("requests", _do_requests, tab_index=tab_index)

    def switch_tab(self, tab_index: int) -> ToolResult:
        """切换到指定 tab 并设为活跃。

        Args:
            tab_index: 要切换到的 tab 编号

        Returns:
            ToolResult 包含切换结果和当前 URL
        """
        def _do_switch():
            page = self._get_page(tab_index)
            if not page:
                return ToolResult(f"Tab {tab_index} not found", error=True)
            self._touch_page(tab_index, page)
            url = page.url
            title = page.title() if not page.is_closed() else "(closed)"
            return ToolResult(
                f"Switched to tab {tab_index}\n"
                f"URL: {url}\n"
                f"Title: {title}"
            )

        try:
            return self._run_in_worker(_do_switch)
        except Exception as e:
            return ToolResult(f"Browser switch_tab failed with worker error: {e}", error=True)

    def list_tabs(self) -> ToolResult:
        """列出所有打开的 tab。

        Returns:
            ToolResult 包含每个 tab 的信息（index, url, title, active）
        """
        def _do_list():
            # 站点自身关闭的页面不会经过 close_tab；列表示前先清理墓碑。
            for idx in list(self._page_pool):
                entry = self._page_pool.get(idx)
                if entry and entry[0].is_closed():
                    self._close_page_internal(idx, entry[0])
            if not self._page_pool:
                return ToolResult("No tabs open")
            active_tab = self._session_tab()
            lines = []
            for idx, (page, ts) in sorted(self._page_pool.items()):
                active = " [ACTIVE]" if idx == active_tab else ""
                try:
                    if page.is_closed():
                        status = "closed"
                        url = "(closed)"
                        title = ""
                    else:
                        status = "open"
                        url = page.url
                        title = page.title()
                except Exception:
                    status = "error"
                    url = "(error)"
                    title = ""
                idle_seconds = int(time.time() - ts)
                lines.append(
                    f"  tab {idx}: {status}, idle={idle_seconds}s{active}\n"
                    f"    URL: {url}\n"
                    f"    Title: {title}"
                )
            return ToolResult(f"Tabs ({len(self._page_pool)}):\n\n" + "\n".join(lines))

        try:
            return self._run_in_worker(_do_list)
        except Exception as e:
            return ToolResult(f"Browser list_tabs failed with worker error: {e}", error=True)

    def close_tab(self, tab_index: int | None = None) -> ToolResult:
        """关闭指定 tab；未指定时关闭本会话当前使用的 tab。

        Args:
            tab_index: 要关闭的 tab 编号；None = 本会话当前使用的 tab

        Returns:
            ToolResult 包含关闭结果
        """
        def _do_close():
            idx = tab_index if tab_index is not None else self._session_tab()
            if idx is None:
                return ToolResult("No active tab to close", error=True)
            entry = self._page_pool.get(idx)
            if not entry:
                return ToolResult(f"Tab {idx} not found", error=True)
            page, _ = entry
            url = page.url if not page.is_closed() else "(already closed)"
            self._close_page_internal(idx, page)
            return ToolResult(f"Closed tab {idx}\nURL: {url}")

        try:
            return self._run_in_worker(_do_close)
        except Exception as e:
            return ToolResult(f"Browser close_tab failed with worker error: {e}", error=True)


# ==================== 模块级 API（遵循 CronScheduler 模式）====================

_service: BrowserService | None = None
_service_lock = threading.Lock()


def get_service() -> BrowserService:
    """获取全局浏览器服务实例。

    如果服务未启动，会自动创建并启动（容错设计）。
    双重检查加锁，避免多线程并发首次调用时重复创建实例和 Chrome 进程（SEC-21）。
    """
    global _service
    if _service is None:
        with _service_lock:
            if _service is None:
                _service = BrowserService()
                _service.start()
    return _service


def stop_browser_service() -> None:
    """停止全局浏览器服务。"""
    global _service
    if _service:
        _service.stop()
        _service = None
