"""浏览器会话状态：共享的 Playwright 连接、固定 tab 池、ref 代际与采集缓冲。

Chrome 进程/CDP 端口与 Playwright 连接都是进程级唯一的（见
BrowserService._session_for）；各 cili 会话只记录自己最近使用的 tab。
"""

from __future__ import annotations

from .browser_tabs import TabPool
from .browser_worker import WorkerExecutor


class BrowserSession:
    def __init__(self, key: str) -> None:
        self.key = key

        # Playwright 连接（进程内共享一条）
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
        # MCP 语义辅助：待处理文件选择器、预置弹窗响应队列、最近一次导航时的 console 下标
        self.file_choosers: dict = {}
        self.dialog_responses: dict = {}
        self.console_nav_mark: dict = {}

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
        # 诊断：最近活跃页 URL、最近错误、恢复次数
        self.last_url = ""
        self.last_error = ""
        self.recoveries = 0
        self.tab_urls: dict = {}
        # 会话 key → 该会话最近使用的 tab（连接与页池进程级共享，见
        # BrowserService._session_for；让「不指定 tab_index」的操作落在各自
        # 会话上次用的页上，而不是抢全局 active）。
        self.session_tabs: dict = {}
        # 内部辅助 tab（如 web_search 抓取搜索结果）：触碰时只更新时间戳，
        # 不改写 session_tabs，避免顶掉会话正在看的页面。
        self.aux_tabs: set[int] = set()

        # 专用工作线程（懒启动）
        self.worker: WorkerExecutor | None = None
