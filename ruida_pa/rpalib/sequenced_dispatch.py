"""Ordered delivery of sequence-stamped events to a user callback.

RdDriver stamps every status/error/reply emission with a monotonic per-kind
sequence number, but delivery order across producer threads is not guaranteed
(see the driver's ``_emit_*`` methods). ``SequencedDispatcher`` restores strict
ordering for consumers that need it: payloads are buffered until their
predecessor arrives, then delivered to the user callback in sequence order.

Gaps (lost events) are handled by eviction: a buffered payload whose
predecessor never shows up is abandoned after ``gap_timeout`` seconds, or when
the pending buffer exceeds ``max_pending`` entries. The abandoned range is
reported once per eviction batch through the optional ``on_gap`` hook so the
consumer can resynchronize (e.g. by querying current status).

Example::

    dispatcher = SequencedDispatcher(
        callback=lambda payload, seq: print(payload, seq),
        on_gap=lambda missing: print("gap:", missing),
    )
    driver.register_status_listener(dispatcher.dispatch)

The dispatcher owns no threads or timers; all state changes happen inside
``dispatch()`` / ``reset()`` under an internal lock.
"""

from __future__ import annotations

import threading
import time
from typing import Any, Callable, Optional


class SequencedDispatcher:
    """Buffers ``(payload, seq)`` events and delivers them in sequence order.

    Thread-safe; no threads or timers of its own. The user ``callback`` is
    invoked as ``callback(payload, seq)`` while the internal lock is held, so
    concurrent ``dispatch()`` calls never deliver out of order. For the same
    reason, callbacks (and the ``on_gap`` hook) must not call back into this
    dispatcher (e.g. ``reset()`` from within a callback would deadlock).

    Sequencing semantics:

    - The first payload received adopts its sequence number as the delivery
      start; counters are not assumed to begin at zero (a freshly connected
      or re-registered stream may start anywhere).
    - Payloads arriving ahead of the expected sequence are buffered until the
      gap fills, then flushed contiguously in order.
    - A payload whose sequence is below the delivery start (a duplicate or a
      straggler from an abandoned range) is dropped silently.
    - Buffered payloads older than ``gap_timeout`` seconds (checked at each
      arrival) are evicted together with the missing prefix they were waiting
      for; the same applies to the oldest buffered entries when more than
      ``max_pending`` payloads are pending. Each eviction batch reports the
      full abandoned range ``[start, horizon]`` to ``on_gap`` exactly once and
      advances delivery past it.

    Exceptions raised by ``callback`` or ``on_gap`` are isolated per event so
    one bad consumer cannot stall delivery of subsequent events.
    """

    def __init__(
        self,
        callback: Callable[[Any, int], None],
        on_gap: Optional[Callable[[list[int]], None]] = None,
        max_pending: int = 256,
        gap_timeout: float = 5.0,
    ) -> None:
        """Create a dispatcher.

        Args:
            callback: Invoked as ``callback(payload, seq)`` in sequence order.
            on_gap: Optional hook invoked as ``on_gap(missing)`` with the list
                of abandoned sequence numbers after an eviction batch.
            max_pending: Maximum number of out-of-order payloads to buffer;
                exceeding it evicts the oldest buffered entries.
            gap_timeout: Seconds a payload may wait for its predecessor before
                being evicted (checked at each arrival). Must be positive for
                buffering to be meaningful.
        """
        if max_pending < 1:
            raise ValueError("max_pending must be >= 1")
        self._callback = callback
        self._on_gap = on_gap
        self._max_pending = max_pending
        self._gap_timeout = gap_timeout
        self._lock = threading.Lock()
        # seq -> (arrival monotonic time, payload)
        self._pending: dict[int, tuple[float, Any]] = {}
        # Next expected sequence number; None until the first arrival adopts one.
        self._start: Optional[int] = None

    def __call__(self, payload: Any, seq: int) -> None:
        """Callable-interface alias for :meth:`dispatch`.

        Lets a dispatcher instance be passed directly wherever a
        ``(payload, seq)`` listener is expected — including as an RPyC
        netref callback (verified: rpyc calls back bare callable instances).
        """
        self.dispatch(payload, seq)

    def dispatch(self, payload: Any, seq: int) -> None:
        """Accept one ``(payload, seq)`` event and deliver what is now contiguous.

        Buffers *payload* under *seq*, evicts abandoned entries (timeout or
        capacity), reports the abandoned range to ``on_gap`` if any, then
        delivers the contiguous run starting at the expected sequence number.

        Args:
            payload: Event payload handed to the user callback unchanged.
            seq: Monotonic per-kind sequence number stamped by the producer.
        """
        with self._lock:
            if self._start is None:
                # First-arrival adoption: the stream may start at any value.
                self._start = seq
            if seq < self._start:
                # Duplicate or straggler from an already-delivered/abandoned
                # range; nothing to do.
                return

            now = time.monotonic()
            self._pending[seq] = (now, payload)

            evicted = self._evict(now)
            if evicted:
                horizon = max(evicted)
                # Buffered entries always sit at or above the delivery start,
                # so the abandoned range is [start, horizon]; anything still
                # buffered inside it can no longer be delivered in order.
                missing = list(range(self._start, horizon + 1))
                for stale_seq in [s for s in self._pending if s <= horizon]:
                    del self._pending[s]
                self._start = horizon + 1
                if self._on_gap is not None:
                    try:
                        self._on_gap(missing)
                    except Exception:
                        pass  # Isolate bad hooks

            self._flush()

    def reset(self) -> None:
        """Clear all buffered state (e.g. on re-registration or reconnect).

        After a reset the next ``dispatch`` adopts its sequence number as the
        new delivery start, exactly like a freshly constructed dispatcher.
        """
        with self._lock:
            self._pending.clear()
            self._start = None

    def _evict(self, now: float) -> list[int]:
        """Remove stale and over-capacity entries; return their sequence numbers.

        Must be called with ``self._lock`` held. Returns the (possibly empty)
        list of evicted sequence numbers — timeout-stale entries first, then
        oldest-arrival entries until the pending buffer fits ``max_pending``.
        """
        evicted: list[int] = []
        for seq in [s for s, (t, _) in self._pending.items()
                    if now - t > self._gap_timeout]:
            del self._pending[seq]
            evicted.append(seq)
        while len(self._pending) > self._max_pending:
            oldest = min(self._pending, key=lambda s: self._pending[s][0])
            del self._pending[oldest]
            evicted.append(oldest)
        return evicted

    def _flush(self) -> None:
        """Deliver the contiguous run from the expected sequence number.

        Must be called with ``self._lock`` held so concurrent dispatches can
        never interleave deliveries out of order.
        """
        while self._start is not None and self._start in self._pending:
            _, payload = self._pending.pop(self._start)
            seq = self._start
            self._start += 1
            try:
                self._callback(payload, seq)
            except Exception:
                pass  # Isolate bad callbacks
