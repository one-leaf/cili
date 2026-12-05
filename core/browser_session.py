"""浏览器会话状态：每个 cili 会话独立的 tab 池、ref 代际与采集缓冲。

Chrome 进程/CDP 端口仍是全局唯一的；会话之间共享同一个 Chrome，但各自维护
自己的 Playwright 连接、工作线程、tab 池与缓冲区，超时/故障不会波及其他会话。
"""

from __future__ import annotations

from core.browser_tabs import TabPool
from core.browser_worker import WorkerExecutor


class BrowserSession:
    def __init__(self, key: str) -> None:
        self.key = key

        # Playwright 连接（每会话独立，连同一个 Chrome）
        self.playwright = None
        self.browser = None
        self.context = None
        self.external_cdp = False

        # tab 池与活跃页
        self.tabs = TabPool()

        # ref / 文档代际
        self.snapshot_refs: dict = {}
        self.snapshot_gen: dict = {}
        self.doc_generation: dict = {}

        # 采集缓冲
        self.console_buffers: dict = {}
        self.request_buffers: dict = {}
        self.dialog_buffers: dict = {}
        self.page_error_buffers: dict = {}
        self.ws_buffers: dict = {}
        self.listener_pages: set = set()

        # 隔离 context 与证据目录
        self.tab_contexts: dict = {}
        self.extra_contexts: dict = {}
        self.evidence_dir: str | None = None
        # 录制范围：开始时的 tab + 录制期间同一 context 新开的 tab。
        # 停止时只按时间筛这些 tab 的缓冲，别的标签页流量不混入证据包。
        self.evidence_tab: int | None = None
        self.evidence_tabs: set[int] = set()
        self.evidence_since: float = 0.0
        self.evidence_context = None
        # 用户显式批准过的非公网 origin：重定向/子文档请求放行同一 origin
        self.approved_origins: set = set()
        # 诊断：最近活跃页 URL、最近错误、恢复次数
        self.last_url = ""
        self.last_error = ""
        self.recoveries = 0
        self.tab_urls: dict = {}

        # 专用工作线程（懒启动）
        self.worker: WorkerExecutor | None = None
