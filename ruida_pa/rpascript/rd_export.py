"""Offline encoding of rpascript into RD files."""

from ruida_pa.rpalib.rpa_swizzler import RpaSwizzler
from ruida_pa.rpalib.ruida_transcoder import RdEncoder
from ruida_pa.rpascript.encoding import (
    encode_command,
    is_end_job,
    should_include_in_checksum,
)
from ruida_pa.rpascript.interpreter import ScriptParser


class _NoEncodableCommandsError(ValueError):
    pass


def _encode_rd_commands(
    commands: list[dict],
    mnemonic_map: dict,
    mt_map: dict,
    magic: int,
    update_checksum: bool = False,
) -> bytes:
    encoder = RdEncoder()
    raw = bytearray()
    checksum = 0
    checksum_offset = None
    for command in commands:
        if command.get("type") in (
            "new_packet",
            "SESSION_START",
            "SESSION_END",
        ):
            continue
        mnemonic = command.get("mnemonic")
        # Skip read-only query commands (GET_SETTING, GET_UNKNOWN) — they
        # have no place in a write-only .rd binary export.
        if not mnemonic or mnemonic.startswith("GET_"):
            continue
        try:
            encoded = encode_command(command, mnemonic_map, mt_map, encoder)
        except (ValueError, TypeError) as error:
            raise ValueError(
                f"Encoding failed for command '{mnemonic}' "
                f"(params={command.get('params', [])!r}): {error}"
            ) from error
        if update_checksum:
            if is_end_job(command, mnemonic_map):
                if not command["params"]:
                    encoded.extend(b"\x00" * 5)
                checksum_offset = len(raw) + len(encoded) - 5
            elif should_include_in_checksum(command, mnemonic_map):
                checksum += sum(encoded)
        raw.extend(encoded)

    if not raw:
        raise _NoEncodableCommandsError("No encodable commands.")
    if update_checksum:
        if checksum_offset is None:
            raise ValueError("Missing END_JOB checksum.")
        raw[checksum_offset : checksum_offset + 5] = encoder.encode_uint35(
            checksum
        )
    return bytes(b"RDWORKV\x00\x00\x00" + RpaSwizzler(magic).swizzle(raw))


def _raise_parse_warning(message: str, syntax: str) -> None:
    raise ValueError(f"{message}  |  Syntax: {syntax}")


def encode_rd(script_lines: list[str], magic: int = 0x88) -> bytes:
    """Encode a complete rpascript job as RD bytes without a connection.

    The script must contain one START_JOB and end with END_JOB and EOF.
    Packet boundaries are ignored; queries and session/server directives are
    rejected. The END_JOB checksum is calculated, replacing any supplied
    value. Invalid scripts raise ValueError.
    """
    if not isinstance(magic, int) or not 0 <= magic <= 0xFF:
        raise ValueError("Magic must be an integer from 0 to 255.")

    parser = ScriptParser(warning_callback=_raise_parse_warning)
    parsed = parser.parse_lines(script_lines)
    commands = [
        command for command in parsed if command["type"] != "new_packet"
    ]
    for command in commands:
        mnemonic = command["mnemonic"]
        if (
            command["type"]
            in ("SESSION_START", "SESSION_END", "SERVER_START", "SERVER_STOP")
            or mnemonic.startswith("GET_")
            or command.get("expected") is not None
        ):
            raise ValueError(f"Command '{mnemonic}' cannot be exported.")
        info = parser.mnemonic_map[mnemonic]
        entry = info[-1]
        param_count = len(entry) - 1 if entry is not None else 0
        actual = len(command["params"])
        if actual != param_count and not (
            mnemonic == "END_JOB" and actual == 0
        ):
            raise ValueError(
                f"Command '{mnemonic}' expects {param_count} parameters, "
                f"got {actual}."
            )

    mnemonics = [command["mnemonic"] for command in commands]
    if (
        mnemonics.count("START_JOB") != 1
        or mnemonics.count("END_JOB") != 1
        or mnemonics.count("EOF") != 1
        or mnemonics[-2:] != ["END_JOB", "EOF"]
    ):
        raise ValueError(
            "Expected one complete job ending in END_JOB and EOF."
        )

    return _encode_rd_commands(
        commands,
        parser.mnemonic_map,
        parser.mt_map,
        magic,
        update_checksum=True,
    )
