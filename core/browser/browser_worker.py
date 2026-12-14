"""专用工作线程执行器：单线程串行执行，每次调用独立结果槽位。

Playwright 的同步 API 必须在同一线程调用；执行器负责懒启动、换代重建、
超时回调与在 worker 内部直接执行（避免死锁）。业务状态清理仍由调用方完成。
"""

from __future__ import annotations

import logging
import queue
import threading

logger = logging.getLogger(__name__)


class WorkerRestarted(RuntimeError):
    """换代时还没执行的排队任务：立即失败，让调用方重试而不是空等自己的超时。"""


class WorkerExecutor:
    def __init__(self, *, name: str, task_timeout: float, on_timeout,
                 before_task=None):
        self._name = name
        self._task_timeout = task_timeout
        self._on_timeout = on_timeout
        self._before_task = before_task

        self._thread: threading.Thread | None = None
        self._queue: queue.Queue = queue.Queue()
        self._generation = 0
        # 每次提交分配独立结果槽位（task_id → Event / 结果）
        self._task_lock = threading.Lock()
        self._events: dict[int, threading.Event] = {}
        self._results: dict[int, tuple[bool, object]] = {}
        self._counter = 0
        # RLock：submit 持锁提交，ensure_started 内部再次加锁
        self.start_lock = threading.RLock()

    @property
    def thread(self) -> threading.Thread | None:
        return self._thread

    @property
    def generation(self) -> int:
        return self._generation

    def ensure_started(self) -> None:
        """启动工作线程；每次启动分配新队列与代号（换代）。"""
        with self.start_lock:
            self._ensure_started_locked()

    def _ensure_started_locked(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._generation += 1
        generation = self._generation
        task_queue: queue.Queue = queue.Queue()
        self._queue = task_queue
        self._thread = threading.Thread(
            target=self._loop,
            args=(task_queue, generation),
            name=f"{self._name}-Worker-{generation}",
            daemon=True,
        )
        self._thread.start()
        logger.debug("[BrowserWorker] Worker thread started (generation %s)", generation)

    def _loop(self, task_queue: queue.Queue, generation: int) -> None:
        """工作线程主循环；换代后旧线程按 sentinel/代号退出。"""
        while True:
            try:
                item = task_queue.get()
                if item is None or (isinstance(item, tuple) and item and item[0] is None):
                    break
                if generation != self._generation:
                    # 已取出的任务也属于旧代：让等待方立刻拿到失败
                    if isinstance(item, tuple) and item:
                        self._fail_task(item[0])
                    break

                task_id, task_func, task_args, task_kwargs = item
                if self._before_task is not None:
                    try:
                        self._before_task()
                    except Exception as e:  # noqa: BLE001
                        logger.debug("[BrowserWorker] before_task error (non-fatal): %s", e)

                try:
                    task_result = (True, task_func(*task_args, **task_kwargs))
                except Exception as e:  # noqa: BLE001
                    logger.warning("[BrowserWorker] Worker task error: %s", e)
                    task_result = (False, e)

                # 调用方已超时放弃则不存（避免泄漏）
                with self._task_lock:
                    event = self._events.pop(task_id, None)
                    if event is not None:
                        self._results[task_id] = task_result
                if event is not None:
                    event.set()
            except Exception as e:  # noqa: BLE001
                logger.error("[BrowserWorker] Worker loop error: %s", e, exc_info=True)

    def _next_task_id(self) -> int:
        with self._task_lock:
            self._counter += 1
            return self._counter

    def _fail_task(self, task_id: int, exc: BaseException | None = None) -> None:
        """让仍在等待的任务立即失败（换代/停止时排队中或被遗弃的任务）。"""
        with self._task_lock:
            event = self._events.pop(task_id, None)
            if event is not None:
                self._results[task_id] = (False, exc or WorkerRestarted(
                    "browser worker was replaced before this task ran; retry"))
        if event is not None:
            event.set()

    def _fail_pending(self) -> None:
        """换代/退出前把队列里排着的任务全部标记失败。

        以前旧队列里的任务被静默丢弃：调用方只能等满自己的 60/80s 预算才
        拿到超时，还把浏览器复位误报成「页面被弹窗卡住」。换代意味着这些
        任务根本没跑，应立即失败。
        """
        old_queue = self._queue
        while True:
            try:
                item = old_queue.get_nowait()
            except queue.Empty:
                return
            if item is None or (isinstance(item, tuple) and item and item[0] is None):
                continue
            if isinstance(item, tuple) and item:
                self._fail_task(item[0])

    def submit(self, func, *args, timeout: float | None = None,
               notify_timeout: bool = True, **kwargs):
        """在工作线程执行函数；worker 内部调用时直接执行。

        ``notify_timeout=False`` 供清理类调用使用：超时只抛错放弃，不触发
        自愈回调（自愈会重启整个浏览器）。
        """
        if threading.current_thread() is self._thread:
            return func(*args, **kwargs)

        # 启动线程与提交任务在同一把锁内：换代期间不会投进废弃队列
        with self.start_lock:
            self._ensure_started_locked()
            task_id = self._next_task_id()
            event = threading.Event()
            with self._task_lock:
                self._events[task_id] = event
            self._queue.put((task_id, func, args, kwargs))

        effective_timeout = timeout if timeout is not None else self._task_timeout
        if not event.wait(timeout=effective_timeout):
            with self._task_lock:
                self._events.pop(task_id, None)
            if notify_timeout and self._on_timeout is not None:
                self._on_timeout(
                    f"worker task timeout ({effective_timeout:.0f}s)"
                )
            raise TimeoutError(f"Task execution timeout ({effective_timeout:.0f}s)")

        with self._task_lock:
            success, result = self._results.pop(task_id)
        if not success:
            raise result
        return result

    def replace_locked(self) -> None:
        """调用方持 ``start_lock`` 时换代：旧队列里的任务立即失败，再起新线程。"""
        old_queue = self._queue
        self._thread = None
        self._fail_pending()
        try:
            old_queue.put(None)
        except Exception:  # noqa: BLE001
            pass
        self._ensure_started_locked()

    def stop(self, join_timeout: float = 5) -> bool:
        """发送退出信号并等待；返回线程是否仍存活。"""
        # 全程持 start_lock：否则并发提交的任务会落在 sentinel 之后，既不执行
        # 也不失败，调用方白等满自己的超时。持锁期间 submit 会阻塞到 stop 结束，
        # 之后看到 thread=None 起新一代，语义正确。
        with self.start_lock:
            thread = self._thread
            if thread is None:
                return False
            self._fail_pending()
            try:
                self._queue.put(None)
            except Exception:  # noqa: BLE001
                pass
            thread.join(timeout=join_timeout)
            alive = thread.is_alive()
            # 摘除引用后再兜一次：join 期间不可能有新任务进旧队列，但旧线程可能
            # 在退出前把取出的任务遗弃（代际不符），这里一并失败。
            self._fail_pending()
            # 无论是否退出都摘除引用：卡死线程被放弃后，下一次 submit 应换代新建，
            # 而不是把任务排到旧队列里等满超时。
            self._thread = None
            return alive
