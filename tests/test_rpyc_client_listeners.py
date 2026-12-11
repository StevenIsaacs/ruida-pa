"""Unit tests for RpcRdDriver's sequenced listener wiring (mock ``_svc``).

No RPC connection is made; the server-side service is a MagicMock. Covers:
- register_* wraps the user callback in a SequencedDispatcher and forwards
  that dispatcher instance to the service, tracking ``(cb, dispatcher)``
  pairs per kind.
- unregister_* maps the user callback back to the identical dispatcher
  instance (netref equality requires identity) and forwards it; first match
  wins; unknown callbacks are silent no-ops.
- The job-running cache listener applies a staleness guard on seq: stale or
  duplicate arrivals never roll the cache backwards, and (re-)registration
  resets the high-water mark because a recreated server-side driver restarts
  its sequence counter.

Requires an environment where ``rpyc`` is importable (dev venv)::

    PYTHONPATH=.venv/lib/python3.14/site-packages \\
        python3 -m pytest tests/test_rpyc_client_listeners.py
"""

from unittest.mock import MagicMock

from ruida_pa.rpalib.rpyc_client import RpcRdDriver
from ruida_pa.rpalib.sequenced_dispatch import SequencedDispatcher


def _driver():
    """Build an RpcRdDriver backed by a MagicMock service."""
    svc = MagicMock()
    return RpcRdDriver(svc), svc


# ------------------------------------------------------------------ #
#  Registration wrapping (T4.4)
# ------------------------------------------------------------------ #

def test_register_status_wraps_in_dispatcher_and_tracks_pair():
    driver, svc = _driver()
    seen = []
    cb = lambda payload, seq: seen.append((payload, seq))
    driver.register_status_listener(cb)

    svc.register_status_listener.assert_called_once()
    registered = svc.register_status_listener.call_args[0][0]
    assert isinstance(registered, SequencedDispatcher)
    assert driver._status_dispatchers == [(cb, registered)]


def test_registered_dispatcher_delivers_ordered_payload_seq():
    driver, svc = _driver()
    seen = []
    driver.register_status_listener(lambda payload, seq: seen.append((payload, seq)))
    dispatcher = svc.register_status_listener.call_args[0][0]

    # Out-of-order arrival (as rpyc async dispatch may deliver): the
    # dispatcher buffers and flushes contiguous runs in seq order.
    dispatcher.dispatch("a", 1)
    dispatcher.dispatch("c", 3)
    dispatcher.dispatch("b", 2)
    assert seen == [("a", 1), ("b", 2), ("c", 3)]


def test_error_and_reply_registration_wrap_independently():
    driver, svc = _driver()
    err_cb = lambda message, seq: None
    rep_cb = lambda replies, seq: None
    driver.register_error_listener(err_cb)
    driver.register_reply_listener(rep_cb)

    svc.register_error_listener.assert_called_once()
    svc.register_reply_listener.assert_called_once()
    err_disp = svc.register_error_listener.call_args[0][0]
    rep_disp = svc.register_reply_listener.call_args[0][0]
    assert isinstance(err_disp, SequencedDispatcher)
    assert isinstance(rep_disp, SequencedDispatcher)
    assert driver._error_dispatchers == [(err_cb, err_disp)]
    assert driver._reply_dispatchers == [(rep_cb, rep_disp)]


# ------------------------------------------------------------------ #
#  Unregister mapping (T4.5 / D8)
# ------------------------------------------------------------------ #

def test_unregister_forwards_identical_dispatcher_instance():
    driver, svc = _driver()
    cb = lambda payload, seq: None
    driver.register_status_listener(cb)
    registered = svc.register_status_listener.call_args[0][0]

    driver.unregister_status_listener(cb)
    svc.unregister_status_listener.assert_called_once_with(registered)
    assert svc.unregister_status_listener.call_args[0][0] is registered
    assert driver._status_dispatchers == []


def test_two_registrations_same_cb_first_match_removed():
    driver, svc = _driver()
    cb = lambda payload, seq: None
    driver.register_status_listener(cb)
    first = svc.register_status_listener.call_args[0][0]
    driver.register_status_listener(cb)
    second = svc.register_status_listener.call_args[0][0]
    assert first is not second

    driver.unregister_status_listener(cb)
    # First-match removal mirrors the server's pair-removal semantics.
    svc.unregister_status_listener.assert_called_once_with(first)
    assert len(driver._status_dispatchers) == 1


def test_unregister_unknown_listener_is_silent_noop():
    driver, svc = _driver()
    cb = lambda payload, seq: None
    driver.register_status_listener(cb)
    n = svc.unregister_status_listener.call_count

    driver.unregister_status_listener(lambda payload, seq: None)
    assert svc.unregister_status_listener.call_count == n
    assert len(driver._status_dispatchers) == 1


def test_unregister_error_does_not_touch_reply_list():
    driver, svc = _driver()
    err_cb = lambda message, seq: None
    rep_cb = lambda replies, seq: None
    driver.register_error_listener(err_cb)
    driver.register_reply_listener(rep_cb)

    driver.unregister_error_listener(err_cb)
    assert driver._error_dispatchers == []
    assert len(driver._reply_dispatchers) == 1


# ------------------------------------------------------------------ #
#  Job-running cache staleness guard (T4.6 / D9)
# ------------------------------------------------------------------ #

def test_cache_listener_skips_stale_and_duplicate_seq():
    driver, _svc = _driver()
    driver._on_status_event_for_cache({"MACHINE_STATUS_JOB_RUNNING": True}, 5)
    assert driver._job_running_cache is True
    assert driver._last_status_seq == 5

    # Stale arrival must not roll the cache backwards.
    driver._on_status_event_for_cache({"MACHINE_STATUS_JOB_RUNNING": False}, 3)
    assert driver._job_running_cache is True
    # Duplicate of the newest applied seq is also skipped.
    driver._on_status_event_for_cache({"MACHINE_STATUS_JOB_RUNNING": False}, 5)
    assert driver._job_running_cache is True

    driver._on_status_event_for_cache({"MACHINE_STATUS_JOB_RUNNING": False}, 6)
    assert driver._job_running_cache is False
    assert driver._last_status_seq == 6


def test_cache_listener_disconnected_resets_registration():
    driver, _svc = _driver()
    driver._on_status_event_for_cache({"MACHINE_STATUS_JOB_RUNNING": True}, 1)
    driver._on_status_event_for_cache("DISCONNECTED", 2)
    assert driver._job_running_cache is False
    assert driver._job_running_cache_registered is False


def test_job_running_resets_staleness_guard_on_reregistration():
    driver, svc = _driver()
    # A stale high-water mark from a previous server-driver generation must
    # not skip fresh events after re-registration (counter restarts at 1).
    driver._last_status_seq = 99
    assert driver._job_running() is False
    svc.register_status_listener.assert_called_once()
    assert driver._last_status_seq == -1

    listener = svc.register_status_listener.call_args[0][0]
    listener({"MACHINE_STATUS_JOB_RUNNING": True}, 1)
    assert driver._job_running_cache is True
