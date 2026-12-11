"""Tests for SequencedDispatcher ordered delivery and gap handling.

Covers:
- In-order pass-through delivers immediately.
- Out-of-order arrival is buffered, then flushed in order when the gap fills.
- First-arrival adoption: a fresh dispatcher starts at whatever seq arrives
  first (e.g. 500), not at zero.
- Gap timeout eviction invokes on_gap with the correct missing list and
  advances delivery past the abandoned range.
- max_pending cap evicts oldest buffered entries and reports the gap.
- reset() clears state so the next dispatch re-adopts its sequence number.
- Duplicate/straggler payloads below the delivery start are dropped.
- Concurrent dispatch from multiple threads never delivers out of order or
  corrupts internal state.
"""

import threading
import time

from ruida_pa.rpalib.sequenced_dispatch import SequencedDispatcher


def _collector(sink):
    """Return a callback appending (payload, seq) pairs to *sink*."""
    return lambda payload, seq: sink.append((payload, seq))


def test_in_order_passthrough():
    got = []
    d = SequencedDispatcher(_collector(got))
    for i in range(5):
        d.dispatch(f"p{i}", i)
    assert got == [(f"p{i}", i) for i in range(5)]


def test_out_of_order_buffered_then_flushed():
    got = []
    d = SequencedDispatcher(_collector(got))
    d.dispatch("x", 10)
    d.dispatch("z", 12)
    assert got == [("x", 10)]  # z buffered waiting for 11
    d.dispatch("y", 11)
    assert got == [("x", 10), ("y", 11), ("z", 12)]


def test_first_arrival_adoption():
    got = []
    gaps = []
    d = SequencedDispatcher(_collector(got), on_gap=gaps.append)
    d.dispatch("a", 500)
    # Delivered immediately at seq 500 — no waiting for 0..499, no gap report.
    assert got == [("a", 500)]
    assert gaps == []
    d.dispatch("b", 501)
    assert got == [("a", 500), ("b", 501)]


def test_gap_timeout_eviction_reports_missing():
    got = []
    gaps = []
    d = SequencedDispatcher(
        _collector(got), on_gap=gaps.append, gap_timeout=0.05
    )
    d.dispatch("p1", 0)
    d.dispatch("p3", 2)  # seq 1 lost; p3 buffered waiting for it
    assert got == [("p1", 0)]
    assert gaps == []
    time.sleep(0.08)  # let the buffered entry go stale
    d.dispatch("p4", 3)
    # Buffered p3 evicted as stale; abandoned range [1, 2] reported once.
    assert got == [("p1", 0), ("p4", 3)]
    assert gaps == [[1, 2]]


def test_gap_timeout_eviction_drops_buffered_in_range():
    got = []
    gaps = []
    d = SequencedDispatcher(
        _collector(got), on_gap=gaps.append, gap_timeout=0.05
    )
    d.dispatch("p1", 0)
    d.dispatch("p2", 1)
    assert got == [("p1", 0), ("p2", 1)]
    # Buffer an entry behind a lost prefix (seqs 2, 3 never arrive).
    d.dispatch("p5", 4)
    assert got == [("p1", 0), ("p2", 1)]
    time.sleep(0.08)
    d.dispatch("p6", 5)
    # p5 went stale -> evicted; abandoned range [2, 4] reported once and
    # delivery resumes at the next contiguous payload.
    assert gaps == [[2, 3, 4]]
    assert got == [("p1", 0), ("p2", 1), ("p6", 5)]


def test_max_pending_cap_eviction():
    got = []
    gaps = []
    d = SequencedDispatcher(
        _collector(got), on_gap=gaps.append, max_pending=2
    )
    for i in (0, 2, 4, 6):
        d.dispatch(f"p{i}", i)
    # p0 delivered; buffer capped at 2 -> oldest buffered entry evicted with
    # its missing prefix reported.
    assert got == [("p0", 0)]
    assert gaps[0] == [1, 2]


def test_reset_readopts_sequence():
    got = []
    d = SequencedDispatcher(_collector(got))
    d.dispatch("a", 7)
    d.reset()
    # After reset the dispatcher is fresh: next arrival adopts its seq.
    d.dispatch("b", 100)
    assert got == [("a", 7), ("b", 100)]

def test_duplicate_below_start_dropped():
    got = []
    gaps = []
    d = SequencedDispatcher(_collector(got), on_gap=gaps.append)
    d.dispatch("a", 5)
    d.dispatch("late", 4)  # straggler below delivery start
    assert got == [("a", 5)]
    assert gaps == []


def test_callback_exception_isolated():
    got = []

    def flaky(payload, seq):
        if payload == "bad":
            raise RuntimeError("boom")
        got.append((payload, seq))

    d = SequencedDispatcher(flaky)
    d.dispatch("bad", 0)
    d.dispatch("good", 1)
    assert got == [("good", 1)]


def test_concurrent_dispatch_never_out_of_order():
    got = []
    lock = threading.Lock()

    def record(payload, seq):
        with lock:
            got.append(seq)

    d = SequencedDispatcher(record, gap_timeout=30.0)
    # Settle adoption single-threaded so the concurrent phase exercises
    # buffering/flushing under contention rather than first-arrival racing.
    d.dispatch("seed", 0)

    threads_per_block = 4
    count_per_thread = 200
    threads = [
        threading.Thread(
            target=_dispatch_range, args=(d, base * count_per_thread + 1, count_per_thread)
        )
        for base in range(threads_per_block)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    # Every seq delivered exactly once, strictly in order.
    assert got == [0] + list(range(1, threads_per_block * count_per_thread + 1))


def _dispatch_range(d, start_seq, count):
    """Dispatch a contiguous block of sequence numbers from one thread."""
    for i in range(count):
        d.dispatch(f"t{start_seq + i}", start_seq + i)
