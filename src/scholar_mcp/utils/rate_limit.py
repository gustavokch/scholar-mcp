import asyncio
import math
import threading
import time
from collections import deque
from dataclasses import dataclass


@dataclass(eq=False)
class _Reservation:
    """A slot a caller sleeps on; ``throttle`` moves ``slot`` back in place."""

    slot: float
    tokens: float
    queued: bool = False


class AsyncRateLimiter:
    """Async token bucket rate limiter with dynamic throttle and backoff.

    The token state is guarded by a ``threading.Lock`` held across plain
    arithmetic only -- never across an await -- so one limiter may be shared
    by any number of event loops and threads. ``acquire`` reserves its slot
    under the lock and sleeps outside it; a throttle that lands during that
    sleep moves every pending slot back by the same amount, so the callers
    keep their order and spacing.
    """

    def __init__(self, rate_per_sec: float, max_burst: float = 1.0) -> None:
        rate = float(rate_per_sec)
        if not math.isfinite(rate) or rate <= 0:
            raise ValueError(f"rate_per_sec must be positive and finite, got {rate_per_sec}")
        self.rate_per_sec = rate
        self.capacity = float(max_burst)
        self.tokens = self.capacity
        self.last_update = time.monotonic()
        self.throttled_until = 0.0
        self._lock = threading.Lock()
        # Slots callers are still sleeping on, oldest first.
        self._pending: deque[_Reservation] = deque()

    def throttle(self, duration: float) -> None:
        """Pause every request on this bucket for ``duration`` seconds.

        Called from the 429 path in ``AsyncHttpClient.get`` so sibling coroutines
        on the same host back off too, not just the one that was rejected.

        Takes ``_lock``; this is safe because no caller ever sleeps while
        holding it. The limiter registry is process-global, so a request
        handling thread may legitimately throttle a bucket that another
        thread or event loop is acquiring from.

        ``last_update`` is pushed forward to ``throttled_until`` on purpose: it
        stops the bucket from accruing tokens during the pause, so the first
        request after the throttle still pays a full token interval instead of
        firing immediately into the host that just rejected us. Slots callers
        are already sleeping on move back together until the oldest starts
        that same interval after the pause; a slot already past that point
        stays put.
        """
        if not math.isfinite(duration) or duration <= 0.0:
            return
        with self._lock:
            now = time.monotonic()
            self.throttled_until = max(self.throttled_until, now + duration)
            self.tokens = 0.0
            self.last_update = max(self.last_update, self.throttled_until)
            if not self._pending:
                return
            head = self._pending[0]
            push = self.throttled_until + head.tokens / self.rate_per_sec - head.slot
            if push <= 0.0:
                return
            for reservation in self._pending:
                reservation.slot += push
            self.last_update = max(self.last_update, self._pending[-1].slot)

    def _reserve(self, tokens: float, latest: float = math.inf) -> _Reservation | None:
        """Claim ``tokens`` and return the ``time.monotonic()`` slot they start at.

        Holds ``_lock`` across arithmetic only -- never across an await -- so
        the limiter belongs to no single event loop and is safe to share
        across threads. ``earliest`` folds in ``last_update`` so a second
        caller that arrives while the first is still sleeping queues behind
        it instead of reserving the same instant. A slot that would start at
        or after ``latest`` is not claimed: the bucket is left as it was and
        None is returned. A slot still ahead is queued in ``_pending`` until
        the caller lets it go with ``_release``.
        """
        with self._lock:
            now = time.monotonic()
            earliest = max(now, self.throttled_until, self.last_update)
            elapsed = earliest - self.last_update
            available = min(self.capacity, self.tokens + elapsed * self.rate_per_sec)
            slot = earliest + max(0.0, (tokens - available) / self.rate_per_sec)
            if slot >= latest:
                return None
            self.tokens = max(0.0, available - tokens)
            self.last_update = slot
            reservation = _Reservation(slot, tokens)
            if slot > now:
                reservation.queued = True
                self._pending.append(reservation)
            return reservation

    def _release(self, reservation: _Reservation) -> None:
        if reservation.queued:
            with self._lock:
                self._pending.remove(reservation)
            reservation.queued = False

    async def acquire(self, tokens: float = 1.0) -> None:
        await self.acquire_before(math.inf, tokens)

    async def acquire_before(self, latest: float, tokens: float = 1.0) -> bool:
        """Acquire unless the slot would start at or after ``latest`` (``time.monotonic()``).

        Declining up front claims nothing, so siblings queued behind keep
        their slots. A throttle installed while this call sleeps moves its
        slot back (see ``throttle``); once that puts it at or after
        ``latest``, the call gives the slot up and declines.
        """
        reservation = self._reserve(tokens, latest)
        if reservation is None:
            return False
        try:
            while (delay := reservation.slot - time.monotonic()) > 0.0:
                if reservation.slot >= latest:
                    return False
                await asyncio.sleep(delay)
            return True
        finally:
            self._release(reservation)
