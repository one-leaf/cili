"""浏览器标签页池：页码分配/回收、活跃页与空闲过期判定。"""

from __future__ import annotations


class TabPool:
    def __init__(self, max_tabs: int | None = None) -> None:
        # tab_index → (page, last_active_ts)
        self.pages: dict[int, tuple] = {}
        self.next_index = 1
        self.free: list[int] = []
        self.active: int | None = None
        # 池容量上限（None = 不限制）。达到上限后 allocate() 返回 None，
        # 调用方负责排队等待（见 BrowserService._open_new_page）。
        self.max_tabs = max_tabs

    def get(self, tab_index: int):
        entry = self.pages.get(tab_index)
        return entry[0] if entry else None

    def entry(self, tab_index: int):
        return self.pages.get(tab_index)

    def touch(self, tab_index: int, page, now: float) -> None:
        self.pages[tab_index] = (page, now)
        self.active = tab_index
        # 被使用中的页不再是空闲页：过期回收后显式指定 tab_index 复用的页
        # 若仍留在 free 里，下一次 new/借用会把它再次分配出去覆盖内容。
        if tab_index in self.free:
            self.free.remove(tab_index)

    def at_capacity(self) -> bool:
        """池已满（开着的页数达到上限）。"""
        return self.max_tabs is not None and len(self.pages) >= self.max_tabs

    def free_order(self) -> list[int]:
        """空闲槽位按轮询顺序排列：最早使用的优先（未使用页创建时间最早，自然排前）。"""
        return sorted(
            self.free,
            key=lambda idx: (
                self.pages[idx][1] if idx in self.pages else 0.0, idx),
        )

    def pick_free(self) -> int | None:
        """按轮询顺序取下一个空闲槽位（不修改状态）；没有则 None。"""
        ordered = self.free_order()
        return ordered[0] if ordered else None

    def allocate(self) -> int | None:
        """分配一个 tab 编号；池满时返回 None（调用方需等待空闲槽位）。"""
        if self.free:
            index = self.pick_free()
            self.free.remove(index)
            return index
        if self.max_tabs is not None and len(self.pages) >= self.max_tabs:
            return None
        index = self.next_index
        self.next_index += 1
        return index

    def release(self, tab_index: int) -> None:
        self.pages.pop(tab_index, None)
        self.mark_free(tab_index)
        if self.active == tab_index:
            self.active = None

    def mark_free(self, tab_index: int) -> None:
        """把槽位标记为可借（页仍在池里）。"""
        if tab_index not in self.free:
            self.free.append(tab_index)
            self.free.sort()

    def expired(self, now: float, idle_timeout: float) -> list[tuple[int, object]]:
        """超过空闲时限且非活跃的页（空闲可借的页不参与）。"""
        return [
            (idx, page) for idx, (page, ts) in self.pages.items()
            if now - ts > idle_timeout and idx != self.active and idx not in self.free
        ]

    def clear(self, *, reset_indices: bool = False) -> None:
        self.pages.clear()
        self.active = None
        self.free.clear()
        if reset_indices:
            self.next_index = 1
