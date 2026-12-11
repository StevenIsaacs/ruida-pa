"""Tests for RdDriver per-kind sequence numbers on listener callbacks.

Covers:
- Status seq strictly increases across firing paths (injected events,
  StatusDict emission via injected replies, SCRIPT_ERROR, skipped scripts).
- Error and reply counters are independent of the status counter.
- Replayed events carry sequence numbers and continue the counter; replay
  goes only to the newly registered listener.

The driver stamps its first event with seq 1 (counter starts at 0 and is
incremented under the lock before stamping).
"""

from ruida_pa.rpalib.ruida_transcoder import RdEncoder
from ruida_pa.ruidadriver.rd_status import RdStatusEvent
from ruida_pa.ruidadriver.ruida_driver import RdDriver


def _reply(msb: int, lsb: int, value: int) -> bytearray:
    """Build a minimal 0xDA status reply carrying ``value`` for a status address."""
    return bytearray([0xDA, 0x01, msb, lsb]) + RdEncoder().encode_uint35(value)


def _collector(sink):
    """Two-arg listener recording ``(payload, seq)`` tuples into *sink*."""
    return lambda payload, seq: sink.append((payload, seq))


# ------------------------------------------------------------------ #
#  Status sequence — monotonic across firing paths
# ------------------------------------------------------------------ #

def test_first_stamped_event_carries_seq_one():
    driver = RdDriver()
    seen = []
    driver.register_status_listener(_collector(seen))
    # Registration replay of DISCONNECTED is the first stamped event.
    assert seen == [(RdStatusEvent.DISCONNECTED, 1)]


def test_status_seq_strictly_increases_across_firing_paths():
    driver = RdDriver()
    seen = []
    driver.register_status_listener(_collector(seen))

    driver.inject_status_event(RdStatusEvent.CONNECTED)
    driver._on_reply([_reply(0x04, 0x21, 100)])  # StatusDict emission
    driver._notify_script_error("boom")  # SCRIPT_ERROR status + error stream
    driver._notify_script_skipped()  # DISCONNECTED status

    seqs = [seq for _, seq in seen]
    payloads = [payload for payload, _ in seen]
    assert seqs == [1, 2, 3, 4, 5]  # replay + four firing paths
    assert payloads[0] is RdStatusEvent.DISCONNECTED  # replay
    assert payloads[1] is RdStatusEvent.CONNECTED
    assert isinstance(payloads[2], dict) and "POSITION_X" in payloads[2]
    assert payloads[3] is RdStatusEvent.SCRIPT_ERROR
    assert payloads[4] is RdStatusEvent.DISCONNECTED


def test_status_dict_emission_via_injected_reply_carries_seq():
    driver = RdDriver()
    seen = []
    driver.register_status_listener(_collector(seen))
    seen.clear()  # drop the registration replay

    driver._on_reply([_reply(0x04, 0x21, 500)])
    assert len(seen) == 1
    payload, seq = seen[0]
    assert isinstance(payload, dict) and "POSITION_X" in payload
    assert payload["POSITION_X"][0] == RdDriver.decode_status_value(
        0x0421, _reply(0x04, 0x21, 500)
    )
    assert seq == 2  # replay took 1; first live emission takes 2

    driver._on_reply([_reply(0x04, 0x21, 600)])
    assert seen[-1][1] == 3


def test_injected_events_continue_monotonic_sequence():
    driver = RdDriver()
    seen = []
    driver.register_status_listener(_collector(seen))
    driver.inject_status_event(RdStatusEvent.CONNECTED)
    driver.inject_status_event(RdStatusEvent.DISCONNECTED)
    assert [seq for _, seq in seen] == [1, 2, 3]


# ------------------------------------------------------------------ #
#  Independent per-kind counters
# ------------------------------------------------------------------ #

def test_error_and_reply_counters_independent_of_status():
    driver = RdDriver()
    status_seen = []
    error_seen = []
    reply_seen = []
    driver.register_status_listener(_collector(status_seen))
    driver.register_error_listener(_collector(error_seen))
    driver.register_reply_listener(_collector(reply_seen))

    driver.inject_status_event(RdStatusEvent.CONNECTED)  # status 2 (1=replay)
    driver._notify_script_error("e1")  # status 3 + error 1
    driver._emit_replies(["0x0102: 42"])  # reply 1
    driver.inject_status_event(RdStatusEvent.DISCONNECTED)  # status 4

    assert [seq for _, seq in status_seen] == [1, 2, 3, 4]
    assert [seq for _, seq in error_seen] == [1]
    assert [seq for _, seq in reply_seen] == [1]
    assert error_seen[0][0] == "e1"


def test_error_counter_increments_per_message():
    driver = RdDriver()
    seen = []
    driver.register_error_listener(_collector(seen))
    driver._emit_error("first")
    driver._emit_error("second")
    assert [(msg, seq) for msg, seq in seen] == [("first", 1), ("second", 2)]


def test_reply_listener_receives_sequenced_forwarded_replies():
    driver = RdDriver()
    seen = []
    driver.register_reply_listener(_collector(seen))
    # Non-handled address: forwarded (formatted) to reply listeners.
    driver._on_reply([_reply(0x01, 0x02, 42)])
    driver._on_reply([_reply(0x01, 0x03, 43)])
    assert [seq for _, seq in seen] == [1, 2]
    assert isinstance(seen[0][0], list) and len(seen[0][0]) == 1


# ------------------------------------------------------------------ #
#  Replay carries sequence numbers
# ------------------------------------------------------------------ #

def test_replayed_event_carries_seq_and_continues_counter():
    driver = RdDriver()
    first_seen = []
    second_seen = []
    driver.register_status_listener(_collector(first_seen))
    driver.inject_status_event(RdStatusEvent.CONNECTED)  # status 2
    # Late registration: replay stamped with the NEXT seq, delivered only
    # to the new listener.
    driver.register_status_listener(_collector(second_seen))
    assert second_seen == [(RdStatusEvent.DISCONNECTED, 3)]
    assert first_seen == [
        (RdStatusEvent.DISCONNECTED, 1),
        (RdStatusEvent.CONNECTED, 2),
    ]


def test_replay_after_many_events_stays_monotonic():
    driver = RdDriver()
    late_seen = []
    for i in range(5):
        driver.inject_status_event(RdStatusEvent.CONNECTED)
    driver.register_status_listener(_collector(late_seen))
    assert late_seen == [(RdStatusEvent.DISCONNECTED, 6)]
