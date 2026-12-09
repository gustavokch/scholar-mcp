import asyncio
import threading
import time
import pytest

from scholar_mcp.config import Settings
from scholar_mcp.utils.http import AsyncHttpClient
from scholar_mcp.utils.rate_limit import AsyncRateLimiter


@pytest.mark.asyncio
async def test_rate_limiter_throttles():
    limiter = AsyncRateLimiter(rate_per_sec=10.0)
    start = time.monotonic()
    for _ in range(5):
        await limiter.acquire()
    # 5 tokens at 10/s cannot complete faster than ~0.4s after the initial token
    assert time.monotonic() - start >= 0.3


@pytest.mark.asyncio
async def test_rate_limiter_throttle_backoff():
    limiter = AsyncRateLimiter(rate_per_sec=100.0)
    # First call is immediate
    await limiter.acquire()

    # Apply dynamic throttle of 0.15s
    limiter.throttle(0.15)

    start = time.monotonic()
    await limiter.acquire()
    elapsed = time.monotonic() - start
    assert elapsed >= 0.12


@pytest.mark.asyncio
async def test_rate_limiter_safe_pacing_prevents_burst_in_window():
    # 2.8 rps requires ~0.357s per token.
    # 4 requests (1 initial + 3 subsequent) must take > 1.0s to never exceed 3 req/1s window.
    limiter = AsyncRateLimiter(rate_per_sec=2.8)
    start = time.monotonic()
    for _ in range(4):
        await limiter.acquire()
    elapsed = time.monotonic() - start
    assert elapsed >= 1.0


@pytest.mark.asyncio
async def test_rate_limiter_concurrent_acquires():
    limiter = AsyncRateLimiter(rate_per_sec=20.0)
    start = time.monotonic()
    await asyncio.gather(*(limiter.acquire() for _ in range(5)))
    elapsed = time.monotonic() - start
    assert elapsed >= 0.15


def test_rate_limiter_rejects_invalid_rate():
    with pytest.raises(ValueError, match="positive and finite"):
        AsyncRateLimiter(rate_per_sec=0.0)

    with pytest.raises(ValueError, match="positive and finite"):
        AsyncRateLimiter(rate_per_sec=-5.0)

    with pytest.raises(ValueError, match="positive and finite"):
        AsyncRateLimiter(rate_per_sec=float("inf"))

    with pytest.raises(ValueError, match="positive and finite"):
        AsyncRateLimiter(rate_per_sec=float("nan"))


def test_rate_limiter_throttle_sanitizes_non_finite():
    limiter = AsyncRateLimiter(rate_per_sec=10.0)
    baseline = limiter.throttled_until
    limiter.throttle(float("nan"))
    assert limiter.throttled_until == baseline

    limiter.throttle(float("inf"))
    assert limiter.throttled_until == baseline

    limiter.throttle(-10.0)
    assert limiter.throttled_until >= baseline


def test_limiter_survives_a_second_event_loop():
    """One limiter, two sequential loops. An asyncio.Lock binds to the first
    loop that awaits it, so the old limiter raised RuntimeError here once a
    waiter had to block: its future was created on the first loop."""
    limiter = AsyncRateLimiter(rate_per_sec=100.0)

    async def contend() -> None:
        # Throttle so the first acquire sleeps while holding the bucket and
        # the second blocks on the lock -- the path that used to bind an
        # asyncio.Lock to whichever loop ran first.
        limiter.throttle(0.01)
        await asyncio.gather(*(limiter.acquire() for _ in range(2)))

    asyncio.run(contend())  # burst 1 + 1 refill interval; binds the old lock
    asyncio.run(contend())  # must not raise "is bound to a different event loop"


def test_spacing_holds_across_loops():
    limiter = AsyncRateLimiter(rate_per_sec=5.0)  # 0.2s per token, burst 1
    start = time.monotonic()
    for _ in range(3):
        asyncio.run(limiter.acquire())
    # First call spends the burst token; the next two each pay an interval.
    assert time.monotonic() - start >= 0.4


def test_concurrent_acquires_are_spaced_not_stacked():
    limiter = AsyncRateLimiter(rate_per_sec=5.0)

    async def main() -> float:
        start = time.monotonic()
        await asyncio.gather(*(limiter.acquire() for _ in range(3)))
        return time.monotonic() - start

    assert asyncio.run(main()) >= 0.4


def test_throttle_from_another_thread_is_observed():
    limiter = AsyncRateLimiter(rate_per_sec=100.0)
    t = threading.Thread(target=limiter.throttle, args=(0.3,))
    t.start()
    t.join()

    start = time.monotonic()
    asyncio.run(limiter.acquire())
    assert time.monotonic() - start >= 0.25


async def test_acquire_before_declines_a_late_slot_without_claiming_it():
    limiter = AsyncRateLimiter(rate_per_sec=5.0)  # 0.2s per token, burst 1
    siblings = [asyncio.create_task(limiter.acquire()) for _ in range(3)]
    await asyncio.sleep(0)  # each reserves its slot: now, +0.2s, +0.4s
    started = time.monotonic()

    assert not await limiter.acquire_before(started + 0.5)
    assert time.monotonic() - started < 0.05

    assert await limiter.acquire_before(started + 1.0)
    # The +0.6s slot: the declined call left it unclaimed.
    assert time.monotonic() - started < 0.75
    await asyncio.gather(*siblings)


async def test_throttle_installed_while_a_turn_waits_delays_that_turn():
    limiter = AsyncRateLimiter(rate_per_sec=5.0)  # 0.2s per token, burst 1
    await limiter.acquire()  # spends the burst: the next turn is 0.2 s out
    started = time.monotonic()
    turn = asyncio.create_task(limiter.acquire())
    await asyncio.sleep(0.05)
    limiter.throttle(0.5)  # a sibling's 429 lands while the turn sleeps

    await turn

    assert time.monotonic() - started >= 0.55


async def test_acquire_before_declines_a_turn_a_later_throttle_pushes_past_latest():
    limiter = AsyncRateLimiter(rate_per_sec=5.0)  # 0.2s per token, burst 1
    await limiter.acquire()
    started = time.monotonic()
    turn = asyncio.create_task(limiter.acquire_before(started + 0.4))
    await asyncio.sleep(0.05)
    limiter.throttle(0.5)

    assert await turn is False


async def test_throttle_keeps_waiting_turns_in_their_order():
    limiter = AsyncRateLimiter(rate_per_sec=5.0)  # 0.2s per token, burst 1
    await limiter.acquire()
    order = []

    async def turn(name):
        await limiter.acquire()
        order.append(name)

    first = asyncio.create_task(turn("first"))  # slot +0.2 s
    await asyncio.sleep(0)
    second = asyncio.create_task(turn("second"))  # slot +0.4 s
    await asyncio.sleep(0.05)
    limiter.throttle(0.2)  # covers the first slot, not the second

    await asyncio.gather(first, second)

    assert order == ["first", "second"]


async def test_is_throttled_reflects_limiter_state():
    AsyncHttpClient.reset_limiters()
    client = AsyncHttpClient(Settings.load())
    try:
        host = "pesquisa.bvsalud.org"
        assert client.is_throttled(host) is False

        client._limiter_for(host).throttle(0.2)
        assert client.is_throttled(host) is True

        AsyncHttpClient.reset_limiters()
        assert client.is_throttled(host) is False
    finally:
        await client.aclose()



