from __future__ import annotations

import asyncio

import pytest

from app.cache.ttl import TTLCache


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


@pytest.mark.asyncio
async def test_ttl_cache_set_get_expiry_and_invalidate() -> None:
    clock = FakeClock(100.0)
    cache: TTLCache[str] = TTLCache(max_size=4, default_ttl_sec=10.0, clock=clock)

    assert await cache.get("models") is None
    await cache.set("models", "v1")
    assert await cache.get("models") == "v1"

    clock.advance(9.9)
    assert await cache.get("models") == "v1"

    clock.advance(0.2)
    assert await cache.get("models") is None

    await cache.set("models", "v2")
    assert await cache.get("models") == "v2"
    await cache.invalidate("models")
    assert await cache.get("models") is None


@pytest.mark.asyncio
async def test_ttl_cache_bounded_capacity_and_lru_eviction() -> None:
    clock = FakeClock(50.0)
    cache: TTLCache[int] = TTLCache(max_size=2, default_ttl_sec=60.0, clock=clock)

    await cache.set("a", 1)
    await cache.set("b", 2)
    # Touch "a" so "b" becomes least recently used
    assert await cache.get("a") == 1
    await cache.set("c", 3)

    assert await cache.get("b") is None
    assert await cache.get("a") == 1
    assert await cache.get("c") == 3


@pytest.mark.asyncio
async def test_ttl_cache_single_flight_get_or_set() -> None:
    clock = FakeClock(200.0)
    cache: TTLCache[str] = TTLCache(max_size=4, default_ttl_sec=30.0, clock=clock)
    calls = 0

    async def loader() -> str:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.02)
        return f"loaded-{calls}"

    results = await asyncio.gather(*(cache.get_or_set("models", loader) for _ in range(10)))
    assert calls == 1
    assert results == ["loaded-1"] * 10


def test_ttl_cache_validates_bounds() -> None:
    with pytest.raises(ValueError):
        TTLCache(max_size=0, default_ttl_sec=10.0)
    with pytest.raises(ValueError):
        TTLCache(max_size=2, default_ttl_sec=0.0)


@pytest.mark.asyncio
async def test_ttl_cache_releases_per_key_locks_after_completion_error_and_cancel() -> None:
    clock = FakeClock(300.0)
    cache: TTLCache[str] = TTLCache(max_size=2, default_ttl_sec=30.0, clock=clock)

    # 1. Many distinct keys must not leave orphaned locks behind
    for i in range(50):
        val = await cache.get_or_set(f"k-{i}", lambda i=i: asyncio.sleep(0, result=f"v-{i}"))
        assert val == f"v-{i}"
    assert len(cache._key_locks) == 0

    # 2. Loader failure releases its key lock cleanly
    async def failing_loader() -> str:
        await asyncio.sleep(0)
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        await cache.get_or_set("fail-key", failing_loader)
    assert len(cache._key_locks) == 0

    # 3. Cancelled waiter releases its key lock cleanly
    started = asyncio.Event()
    blocker = asyncio.Event()

    async def slow_loader() -> str:
        started.set()
        await blocker.wait()
        return "never"

    task = asyncio.create_task(cache.get_or_set("cancel-key", slow_loader))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert len(cache._key_locks) == 0
