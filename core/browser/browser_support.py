"""浏览器服务的共享常量、无状态辅助函数与模块级纯逻辑。

从 ``browser_service.py`` 的模块级部分抽出；BrowserService 的各类 mixin
（runtime / lifecycle / page_ops / observe / interact / context_data）与门面
都从这里导入共享常量与 helper。
"""


from __future__ import annotations

import json
import logging
import os
import re
import struct
import time
from collections import deque
from typing import TYPE_CHECKING
from urllib.parse import urlparse

if TYPE_CHECKING:
    pass



# 每 tab 的 console / network / dialog 缓冲上限；WS 帧单独限量
BUFFER_MAXLEN = 1000
WS_BUFFER_MAXLEN = 500

logger = logging.getLogger("core.browser.browser_service")  # 保持原 logger 名，兼容日志过滤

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
        from .browser_service import get_service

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


