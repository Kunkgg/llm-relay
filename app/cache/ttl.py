from __future__ import annotations

import asyncio
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Generic, TypeVar

T = TypeVar("T")


@dataclass(slots=True)
class _CacheEntry(Generic[T]):
    value: T
    expires_at: float


@dataclass(slots=True)
class _KeyLockState:
    lock: asyncio.Lock
    waiters: int = 0


class TTLCache(Generic[T]):
    """Async-safe, bounded LRU TTL cache with injectable monotonic clock."""

    def __init__(
        self,
        *,
        max_size: int = 32,
        default_ttl_sec: float = 300.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if max_size < 1:
            raise ValueError("max_size must be >= 1")
        if default_ttl_sec <= 0:
            raise ValueError("default_ttl_sec must be > 0")
        self._max_size = max_size
        self._default_ttl_sec = default_ttl_sec
        self._clock = clock
        self._entries: OrderedDict[str, _CacheEntry[T]] = OrderedDict()
        self._lock = asyncio.Lock()
        self._key_locks: dict[str, _KeyLockState] = {}

    def _purge_expired_locked(self, now: float) -> None:
        expired_keys = [k for k, entry in self._entries.items() if entry.expires_at <= now]
        for key in expired_keys:
            self._entries.pop(key, None)

    async def get(self, key: str) -> T | None:
        async with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None
            if entry.expires_at <= self._clock():
                self._entries.pop(key, None)
                return None
            self._entries.move_to_end(key)
            return entry.value

    async def set(self, key: str, value: T, *, ttl_sec: float | None = None) -> None:
        ttl = self._default_ttl_sec if ttl_sec is None else ttl_sec
        if ttl <= 0:
            raise ValueError("ttl_sec must be > 0")
        async with self._lock:
            now = self._clock()
            self._purge_expired_locked(now)
            if key in self._entries:
                self._entries.pop(key)
            elif len(self._entries) >= self._max_size:
                self._entries.popitem(last=False)
            self._entries[key] = _CacheEntry(value=value, expires_at=now + ttl)

    async def invalidate(self, key: str) -> None:
        async with self._lock:
            self._entries.pop(key, None)

    async def clear(self) -> None:
        async with self._lock:
            self._entries.clear()

    async def get_or_set(
        self,
        key: str,
        loader: Callable[[], Awaitable[T]],
        *,
        ttl_sec: float | None = None,
    ) -> T:
        """Return cached value or load single-flight per key."""
        cached = await self.get(key)
        if cached is not None:
            return cached

        state = self._key_locks.get(key)
        if state is None:
            state = _KeyLockState(lock=asyncio.Lock())
            self._key_locks[key] = state
        state.waiters += 1

        try:
            async with state.lock:
                cached = await self.get(key)
                if cached is not None:
                    return cached
                value = await loader()
                await self.set(key, value, ttl_sec=ttl_sec)
                return value
        finally:
            state.waiters -= 1
            if state.waiters == 0 and self._key_locks.get(key) is state:
                self._key_locks.pop(key, None)
