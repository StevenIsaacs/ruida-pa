"""Tests for TUI status log line formatting.

Driver-event lines in the status log carry the per-kind sequence number as a
``#N`` prefix (e.g. ``#7 CONNECTED``). Connection-monitor diagnostics keep
their own ``[STATUS]`` text and are not covered here.
"""

from ruida_pa.rpascript.tui_adapter import TuiAdapter
from ruida_pa.ruidadriver.rd_status import RdStatusEvent


def test_enum_event_logged_with_seq_prefix():
    adapter = TuiAdapter()
    adapter.on_status_event(RdStatusEvent.CONNECTED, 7)
    assert adapter._status_log_buffer[-1] == "#7 CONNECTED"


def test_status_dict_logged_with_seq_prefix():
    adapter = TuiAdapter()
    adapter.on_status_event({"CARD_ID": (42, "0042")}, 9)
    assert adapter._status_log_buffer[-1] == "#9 {'CARD_ID': (42, '0042')}"


if __name__ == "__main__":
    for name, fn in sorted(list(globals().items())):
        if name.startswith("test_") and callable(fn):
            fn()
            print(f"PASS {name}")
