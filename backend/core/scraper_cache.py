from __future__ import annotations

import asyncio
from collections import OrderedDict
from collections.abc import Awaitable, Callable
import time
from typing import Any, TypeVar

T = TypeVar("T")


def _mark_future_retrieved(fut: asyncio.Future[Any]) -> None:
    if not fut.cancelled():
        try:
            fut.exception()
        except Exception:
            pass


class _InflightEntry:
    __slots__ = ("task", "waiters")

    def __init__(self, task: asyncio.Task[Any]) -> None:
        self.task = task
        self.waiters = 0


class AsyncTTLCache:
    """
    轻量级进程内 LRU + TTL 异步缓存，带同事件循环 Singleflight 并发去重与取消隔离：
    - 多个并发调用共享同一次底层拉取；
    - 单个调用方取消（如切源/断连/超时）不会把 CancelledError 传播给仍在等待的其他调用方；
    - 仅当全部等待方均退出时才取消底层任务，避免悬挂连接泄漏。
    """

    def __init__(self, max_size: int = 256, ttl: float = 300.0) -> None:
        self.max_size = max(1, int(max_size))
        self.ttl = max(1.0, float(ttl))
        self._entries: OrderedDict[str, tuple[Any, float]] = OrderedDict()
        self._inflight: dict[tuple[int, str], _InflightEntry] = {}

    def get(self, key: str) -> tuple[bool, Any]:
        entry = self._entries.get(key)
        if entry is None:
            return False, None
        val, expires_at = entry
        if expires_at <= time.monotonic():
            self._entries.pop(key, None)
            return False, None
        self._entries.move_to_end(key)
        return True, val

    def set(self, key: str, value: Any) -> None:
        self._entries[key] = (value, time.monotonic() + self.ttl)
        self._entries.move_to_end(key)
        while len(self._entries) > self.max_size:
            self._entries.popitem(last=False)

    def clear(self) -> None:
        self._entries.clear()

    async def get_or_fetch(
        self,
        key: str,
        fetcher: Callable[[], Awaitable[T]],
        *,
        clone_fn: Callable[[T], T] | None = None,
        should_cache: Callable[[T], bool] | None = None,
    ) -> T:
        hit, cached = self.get(key)
        if hit:
            return clone_fn(cached) if clone_fn else cached

        try:
            loop = asyncio.get_running_loop()
            inflight_key = (id(loop), key)
        except RuntimeError:
            res = await fetcher()
            if should_cache is None or should_cache(res):
                self.set(key, clone_fn(res) if clone_fn else res)
            return res

        for _ in range(2):
            hit, cached = self.get(key)
            if hit:
                return clone_fn(cached) if clone_fn else cached

            entry = self._inflight.get(inflight_key)
            if entry is None or entry.task.done():
                entry_holder: list[_InflightEntry] = []

                async def _runner() -> T:
                    try:
                        res_inner = await fetcher()
                        if should_cache is None or should_cache(res_inner):
                            self.set(key, clone_fn(res_inner) if clone_fn else res_inner)
                        return res_inner
                    finally:
                        if entry_holder and self._inflight.get(inflight_key) is entry_holder[0]:
                            self._inflight.pop(inflight_key, None)

                task = loop.create_task(_runner())
                task.add_done_callback(_mark_future_retrieved)
                entry = _InflightEntry(task)
                entry_holder.append(entry)
                self._inflight[inflight_key] = entry

            entry.waiters += 1
            try:
                res = await asyncio.shield(entry.task)
                return clone_fn(res) if clone_fn else res
            except asyncio.CancelledError:
                current_task = asyncio.current_task()
                # 若是当前调用方自身被取消，正常向上传播；否则说明仅旧领跑任务被取消，自动重跑接棒
                if current_task is not None and current_task.cancelling() > 0:
                    raise
                if not entry.task.cancelled():
                    raise
                continue
            finally:
                entry.waiters -= 1
                if entry.waiters <= 0 and not entry.task.done():
                    if self._inflight.get(inflight_key) is entry:
                        self._inflight.pop(inflight_key, None)
                    entry.task.cancel()

        res = await fetcher()
        if should_cache is None or should_cache(res):
            self.set(key, clone_fn(res) if clone_fn else res)
        return clone_fn(res) if clone_fn else res


search_cache = AsyncTTLCache(max_size=256, ttl=300.0)
detail_cache = AsyncTTLCache(max_size=512, ttl=900.0)
asset_cache = AsyncTTLCache(max_size=256, ttl=300.0)


class ByteLRUTTLCache:
    """按字节容量与条目上限限制的进程内 LRU + TTL 缓存（用于缩略图代理等二进制响应）。"""

    def __init__(
        self,
        max_bytes: int = 32 * 1024 * 1024,
        max_entry_bytes: int = 2 * 1024 * 1024,
        ttl: float = 300.0,
        max_entries: int = 512,
    ) -> None:
        self.max_bytes = max(1, int(max_bytes))
        self.max_entry_bytes = max(1, int(max_entry_bytes))
        self.ttl = max(1.0, float(ttl))
        self.max_entries = max(1, int(max_entries))
        self._entries: OrderedDict[str, tuple[bytes, str, float]] = OrderedDict()
        self._total_bytes = 0

    @property
    def total_bytes(self) -> int:
        return self._total_bytes

    def get(self, key: str) -> tuple[bytes, str] | None:
        entry = self._entries.get(key)
        if entry is None:
            return None
        data, content_type, expires_at = entry
        if expires_at <= time.monotonic():
            self._entries.pop(key, None)
            self._total_bytes = max(0, self._total_bytes - len(data))
            return None
        self._entries.move_to_end(key)
        return data, content_type

    def set(self, key: str, data: bytes, content_type: str) -> bool:
        size = len(data)
        if size == 0 or size > self.max_entry_bytes:
            return False

        old = self._entries.pop(key, None)
        if old is not None:
            self._total_bytes = max(0, self._total_bytes - len(old[0]))

        self._entries[key] = (data, content_type, time.monotonic() + self.ttl)
        self._entries.move_to_end(key)
        self._total_bytes += size

        while self._entries and (
            self._total_bytes > self.max_bytes or len(self._entries) > self.max_entries
        ):
            _evicted_key, (evicted_data, _ct, _exp) = self._entries.popitem(last=False)
            self._total_bytes = max(0, self._total_bytes - len(evicted_data))

        return True

    def clear(self) -> None:
        self._entries.clear()
        self._total_bytes = 0


proxy_image_cache = ByteLRUTTLCache(
    max_bytes=32 * 1024 * 1024,
    max_entry_bytes=2 * 1024 * 1024,
    ttl=300.0,
    max_entries=512,
)


def clear_scraper_caches() -> None:
    search_cache.clear()
    detail_cache.clear()
    asset_cache.clear()
    proxy_image_cache.clear()
