from types import SimpleNamespace
from unittest.mock import Mock, mock_open

import pytest
from ruida_pa.rpa import _write_rd
from ruida_pa.rpalib.rpa_swizzler import RpaSwizzler
from ruida_pa.rpascript.interpreter import ScriptParser
from ruida_pa.rpascript.rd_export import encode_rd
from ruida_pa.rpascript.tui_adapter import TuiAdapter
from ruida_pa.ruidadriver.rd_gluescript import GlueScript


@pytest.mark.parametrize("end_job", ["END_JOB", "END_JOB 0"])
def test_encode_rd_calculates_checksum(end_job):
    payload = encode_rd(["START_JOB", "new_packet", end_job, "EOF"])
    assert payload[:10] == b"RDWORKV\x00\x00\x00"
    raw = RpaSwizzler().unswizzle(bytearray(payload[10:]))
    assert raw == bytes.fromhex("d8 00 e5 05 00 00 00 03 2f d7")


def test_encode_rd_accepts_staged_gluescript():
    job = GlueScript()
    job.stage_gluescript(
        [
            "declare_job('test', 'MACHINE')",
            "declare_layer('layer', '#ff0000')",
            "move_xy_to(1, 2)",
            "cut_xy_to(3, 4)",
            "end_job()",
        ]
    )
    payload = encode_rd(job.rpascript, magic=0x44)
    raw = RpaSwizzler(0x44).unswizzle(bytearray(payload[10:]))
    assert raw[-8:-6] == b"\xe5\x05"
    assert raw[-1] == 0xD7


@pytest.mark.parametrize(
    "lines",
    [
        [],
        ["START_JOB", "EOF"],
        ["START_JOB", "END_JOB", "END_JOB", "EOF"],
        ["START_JOB", "END_JOB", "EOF", "START_JOB"],
        ["START_JOB", "NOT_A_COMMAND", "END_JOB", "EOF"],
        ["START_JOB", "GET_SETTING MEM_CARD_ID", "END_JOB", "EOF"],
        ["session start", "START_JOB", "END_JOB", "EOF"],
        ["START_JOB", "JOB_COPIES 1", "END_JOB", "EOF"],
        ["START_JOB", "JOB_TOP_RIGHT X=bad Y=2mm", "END_JOB", "EOF"],
        ["START_JOB", "END_JOB 1 2", "EOF"],
    ],
)
def test_encode_rd_rejects_invalid_jobs(lines):
    with pytest.raises(ValueError):
        encode_rd(lines)


@pytest.mark.parametrize("magic", [-1, 256, "0x88"])
def test_encode_rd_rejects_invalid_magic(magic):
    with pytest.raises(ValueError, match="Magic"):
        encode_rd(["START_JOB", "END_JOB", "EOF"], magic=magic)


def test_existing_exporters_preserve_raw_script_and_skip_queries(monkeypatch):
    lines = ["START_JOB", "GET_SETTING MEM_CARD_ID", "END_JOB", "EOF"]
    parser = ScriptParser()
    commands = parser.parse_lines(lines)
    output = mock_open()
    monkeypatch.setattr("builtins.open", output)

    summary = _write_rd(
        commands, parser.mnemonic_map, parser.mt_map, "job.rd", 0x88
    )
    tui = SimpleNamespace(_parser=parser, _log_error=Mock())
    tui_payload = TuiAdapter._encode_rd_bytes(tui, lines)

    written = output().write.call_args.args[0]
    assert written == tui_payload
    assert summary == "Wrote 5 bytes (5 swizzled) to job.rd"
    raw = RpaSwizzler().unswizzle(bytearray(written[10:]))
    assert raw == bytes.fromhex("d8 00 e5 05 d7")


def test_existing_exporters_report_query_only_script(capsys):
    lines = ["GET_SETTING MEM_CARD_ID"]
    parser = ScriptParser()
    commands = parser.parse_lines(lines)

    assert (
        _write_rd(commands, parser.mnemonic_map, parser.mt_map, "job.rd", 0x88)
        is None
    )
    assert capsys.readouterr().err == "No encodable commands.\n"

    tui = SimpleNamespace(_parser=parser, _log_error=Mock())
    assert TuiAdapter._encode_rd_bytes(tui, lines) is None
    tui._log_error.assert_called_once_with("No encodable commands in script.")
