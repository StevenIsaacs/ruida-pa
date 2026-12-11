"""
L6 Ruida Driver — command encoding, queued script execution, and status monitoring integration.

RdDriver provides:
- Script interpretation via Background Script Runner (queue-based daemon thread)
- Encoded command transmission through the Session (L5)
- Status and reply listener infrastructure forwarding to application callbacks
- Internal machine status tracking (position, status bits, card ID)
"""

from __future__ import annotations

import queue
import threading
import logging
import warnings
from typing import Any, Callable, TypedDict

import ruida_pa.protocols.ruida.ruida_protocol as rdap
from ruida_pa.rpalib.ruida_transcoder import RdDecoder, RdEncoder
from ruida_pa.rpascript.encoding import (
    encode_command,
    is_end_job,
    parse_value,
    should_include_in_checksum,
)
from ruida_pa.rpascript.interpreter import ScriptParser
from ruida_pa.ruidadriver.rd_session import RdSession
from ruida_pa.rpascript.gluescript import (
    GlueScript,
    JobRunningError,
    REGISTRY_METHODS,
)
from ruida_pa.ruidadriver.rd_status import RdStatusEvent
from ruida_pa.ruidadriver.rd_transport import RdTransport, _resolve_network_host

_UNSET = object()  # Sentinel for "never seen before" in status change detection


class StatusDict(TypedDict, total=False):
    """Status update dict sent from RdDriver to status listeners.

    All fields are optional — only keys that changed are present.
    Non-bool values are (decoded_value, formatted_string) tuples.

    MACHINE_STATUS carries the raw status bitfield (tuple[int, str]);
    its decoded bool flags MACHINE_STATUS_MOVING / _PAUSED /
    _JOB_RUNNING appear as separate keys when their bits change.
    Dimension values (POSITION_*, BED_SIZE_*) are tuple[float, str]
    with the float in mm.

    TRANSPORT is only ever present in ``RdDriver.current_status`` (derived
    live from the session); it is never fired as a change event. Its value
    is ``(event_name, label)`` — e.g. ``("TRANSPORT_UDP", "UDP")`` — reusing
    the RdStatusEvent transport identifiers.
    """

    POSITION_X: tuple[float, str]
    POSITION_Y: tuple[float, str]
    POSITION_Z: tuple[float, str]
    POSITION_U: tuple[float, str]
    CARD_ID: tuple[int, str]
    BED_SIZE_X: tuple[float, str]
    BED_SIZE_Y: tuple[float, str]
    MACHINE_FEATURES: tuple[int, str]
    MAINBOARD_VERSION: tuple[int, str]
    MACHINE_STATUS: tuple[int, str]
    MACHINE_STATUS_MOVING: bool
    MACHINE_STATUS_PAUSED: bool
    MACHINE_STATUS_JOB_RUNNING: bool
    TRANSPORT: tuple[str, str]


class RdDriver:
    """Ruida Driver Layer (L6) — script interpretation and background execution.

    Manages script execution via a background daemon thread, with queued
    command transmission, connection-aware retry, and status/reply event
    forwarding to registered application listeners.

    Composes a :class:`~ruida_pa.rpascript.gluescript.GlueScript` instance
    (``self._gluescript``) for high-level job scripting. Every public
    GlueScript method is delegated to it, so the job-authoring API is
    available directly on the driver.

    Usage::
        driver = RdDriver()
        driver.register_status_listener(...)
        driver.connect(network_host='192.168.1.100')
        driver.run(['GET_SETTING MEM_CARD_ID'])
        # ... script executes in background ...
        driver.disconnect()
    """

    # Generic status-dict key emitted for each handled reply address.
    # Decouples application adapters from Ruida protocol mnemonics.
    _STATUS_KEY_BY_ADDRESS = {
        0x0421: "POSITION_X",
        0x0431: "POSITION_Y",
        0x0441: "POSITION_Z",
        0x0451: "POSITION_U",
        0x057E: "CARD_ID",
        0x057F: "MAINBOARD_VERSION",
        0x0026: "BED_SIZE_X",
        0x0036: "BED_SIZE_Y",
        0x030F: "MACHINE_FEATURES",
        0x0400: "MACHINE_STATUS",
    }
    # Generic keys whose values are positions in mm
    _POSITION_KEYS = {"POSITION_X", "POSITION_Y", "POSITION_Z", "POSITION_U"}

    # Ping command — MEM_CARD_ID reply detects controller changes
    _PING_SCRIPT = ["GET_SETTING MEM_CARD_ID"]

    # Query command segment — sent at configured query_interval
    _QUERY_SCRIPT = [
        "GET_SETTING MEM_MACHINE_STATUS",
        "GET_SETTING MEM_CURRENT_POSITION_X",
        "GET_SETTING MEM_CURRENT_POSITION_Y",
        "GET_SETTING MEM_CURRENT_POSITION_Z",
        "GET_SETTING MEM_CURRENT_POSITION_U",
    ]

    # Commands triggered on MEM_CARD_ID reply
    _FEATURES_SCRIPT = [
        "GET_SETTING MEM_BED_SIZE_X",
        "GET_SETTING MEM_BED_SIZE_Y",
        "GET_SETTING MEM_MACHINE_FEATURES",
        "GET_SETTING MEM_MAINBOARD_VERSION",
    ]

    def __init__(self) -> None:
        """Initialize RdDriver. No session yet — call connect() to connect."""
        self._gluescript = GlueScript()
        self._gluescript._live_sender = self
        self._session: RdSession | None = None
        self._script_queue: queue.Queue = queue.Queue()
        self._runner_thread: threading.Thread | None = None
        self._status_listeners: list[Callable] = []
        self._error_listeners: list[Callable[[str, int], None]] = []
        self._reply_listeners: list[Callable] = []
        # Monotonic per-kind event sequence numbers, stamped at emission by
        # the _emit_status/_emit_error/_emit_replies choke points. Each kind
        # has an independent counter starting at 0; gaps in a consumer's
        # observed stream indicate dropped delivery.
        self._status_seq: int = 0
        self._error_seq: int = 0
        self._reply_seq: int = 0
        self._lock: threading.RLock = threading.RLock()
        self._shutdown: threading.Event = threading.Event()
        self._cancel_flag: bool = False
        self._protect: bool = True
        self._start_network_host: str = ""
        self._start_usb_device: str = ""
        self._start_magic: int = 0x88
        self._start_protocol: str = "udp"
        self._decoded_values: dict[int, Any] = {}
        self._current_status: StatusDict = {}
        self._build_status_map()
        self._head_script: list[str] = [
            "REF_POINT_MACHINE",
            "SET_ABSOLUTE",
            "REF_POINT_SET",
            "ENABLE_BLOCK_CUTTING State:OFF",
        ]
        self._tail_script: list[str] = []

    # ---- GlueScript composition (delegation) ----

    def __getattr__(self, name: str) -> Any:
        """Forward attribute reads to the composed GlueScript instance.

        Handles GlueScript state not explicitly mirrored on RdDriver (e.g.
        ``_job_complete``, ``_layer_attributes``, ``_layer_actions``,
        ``max_cut_speed``, and the ``job_complete`` property). Only called
        for attributes missing from the driver's own namespace.
        """
        gluescript = self.__dict__.get("_gluescript")
        if gluescript is not None:
            return getattr(gluescript, name)
        raise AttributeError(
            f"{type(self).__name__!r} object has no attribute {name!r}"
        )

    @property
    def gluescript(self) -> list[str]:
        """The generated high-level gluescript transcript (delegated)."""
        return self._gluescript.gluescript

    @gluescript.setter
    def gluescript(self, value: list[str]) -> None:
        self._gluescript.gluescript = value

    @property
    def rpascript(self) -> list[str]:
        """The assembled low-level rpascript transcript (delegated)."""
        return self._gluescript.rpascript

    @rpascript.setter
    def rpascript(self, value: list[str]) -> None:
        self._gluescript.rpascript = value

    def _build_status_map(self) -> None:
        """Build address resolution maps from _PING_SCRIPT, _QUERY_SCRIPT,
        _FEATURES_SCRIPT.

        Populates:
            _handled_addresses: set[int] — fast membership check for reply filtering
            _address_to_status_key: dict[int, str] — status-dict key per handled address
            _machine_status_address: int — resolved MEM_MACHINE_STATUS address (0x0400)
            _address_to_bit_keys: dict[int, list[tuple[str, int]]] — maps machine-status address to bit descriptors
            _address_to_spec: dict[int, tuple] — (format_string, decoder_fn, raw_type) per handled address
        """
        from ruida_pa.protocols.ruida.ruida_protocol import MT
        from ruida_pa.rpascript.interpreter import ScriptParser

        parser = ScriptParser(warning_callback=lambda msg, syn: logging.warning(f"{msg}  |  Syntax: {syn}"))

        self._handled_addresses: set[int] = set()
        self._address_to_status_key: dict[int, str] = {}

        # Resolve MEM_MACHINE_STATUS address from MT table (same lookup as query scripts)
        mt_entry = parser._mt_map.get("MEM_MACHINE_STATUS")
        if mt_entry is None:
            raise ValueError(
                "MEM_MACHINE_STATUS not found in MT table — cannot build status map"
            )
        msb, lsb = mt_entry
        self._machine_status_address = (msb << 8) | lsb

        # Map machine-status address to (bit_key_name, bit_mask) for individual status bits
        self._address_to_bit_keys: dict[int, list[tuple[str, int]]] = {}
        self._address_to_bit_keys[self._machine_status_address] = [
            ("MACHINE_STATUS_MOVING", rdap.MACHINE_STATUS_MOVING[0]),
            ("MACHINE_STATUS_PAUSED", rdap.MACHINE_STATUS_PAUSED[0]),
            ("MACHINE_STATUS_JOB_RUNNING", rdap.MACHINE_STATUS_JOB_RUNNING[0]),
        ]
        self._address_to_spec: dict[int, tuple[str, str, str]] = {}

        scripts = [
            ("_PING_SCRIPT", self._PING_SCRIPT),
            ("_QUERY_SCRIPT", self._QUERY_SCRIPT),
            ("_FEATURES_SCRIPT", self._FEATURES_SCRIPT),
        ]

        for script_name, script_lines in scripts:
            parsed = parser.parse_lines(script_lines)
            for cmd in parsed:
                if cmd.get("mnemonic") == "GET_SETTING":
                    params = cmd.get("params", [])
                    if params:
                        mnemonic = params[0]
                        mt_entry = parser._mt_map.get(mnemonic)
                        if mt_entry is not None:
                            msb, lsb = mt_entry
                            address = (msb << 8) | lsb
                            self._handled_addresses.add(address)
                            # The parser's mt_map holds only (msb, lsb); the
                            # format spec (format_string, decoder_fn, raw_type)
                            # lives in the protocol MT table — the same lookup
                            # _build_decoder uses.
                            self._address_to_spec[address] = MT[msb][lsb][1]
                            status_key = self._STATUS_KEY_BY_ADDRESS.get(address)
                            if status_key is None:
                                raise ValueError(
                                    f"No generic status key for handled address "
                                    f"0x{address:04X} (GET_SETTING {mnemonic}) — "
                                    f"add it to _STATUS_KEY_BY_ADDRESS"
                                )
                            self._address_to_status_key[address] = status_key

        # Guard: every handled address must have a generic status key
        # (checked above) and every configured key must be requested by a
        # query script — otherwise status tracking silently degrades.
        # Keep _STATUS_KEY_BY_ADDRESS in sync with the query scripts:
        # every configured key must be requested (else the reverse guard
        # fires), and every handled address must have a generic key (else
        # the ValueError above fires). A subclass that intentionally drops
        # a query (e.g. no U axis) must also drop the matching key here —
        # the key then simply never appears in events, which is expected.
        unrequested = set(self._STATUS_KEY_BY_ADDRESS) - self._handled_addresses
        if unrequested:
            raise AssertionError(
                "No query script requests status addresses "
                + ", ".join(f"0x{a:04X}" for a in sorted(unrequested))
                + " — add them to a script or remove from _STATUS_KEY_BY_ADDRESS"
            )

    # ---- Driver Lifecycle ----

    def connect(
        self,
        network_host: str | None = None,
        usb_device: str | None = None,
        magic: int | None = None,
        protocol: str | None = None,
        udp_host: str | None = None,
    ) -> bool:
        """Connect the driver: create session, configure transport, open, start script runner.

        Creates an RdSession, configures transport with the given parameters,
        opens the transport (non-fatal if it fails — status monitor retries),
        then starts the script runner and status monitor.

        Args:
            network_host: Network host address or hostname. None reuses previous value.
            usb_device: USB serial device path. None reuses previous value.
            magic: Controller swizzle magic number. None reuses previous value.
            protocol: Network protocol for network_host, "udp" (default) or "tcp"
                (e.g. RDC8445S). None reuses previous value.
            udp_host: Deprecated alias for network_host.

        Returns:
            True if transport opened immediately, False if it needs retry.
        """
        if udp_host is None and network_host is None:
            network_host = self._start_network_host
        else:
            network_host = _resolve_network_host(network_host, udp_host)
            if network_host is None:
                network_host = self._start_network_host
        if usb_device is None:
            usb_device = self._start_usb_device
        if magic is not None:
            self._start_magic = magic
        if protocol is None:
            protocol = self._start_protocol
        if protocol not in RdTransport.NETWORK_PROTOCOLS:
            raise ValueError(f"Unsupported network protocol: {protocol!r}")

        if self._session is not None:
            if (
                (network_host and network_host != self._start_network_host)
                or (usb_device and usb_device != self._start_usb_device)
                or protocol != self._start_protocol
            ):
                self.disconnect()
            else:
                return True

        self._session = RdSession()
        self._session.transport.configure(magic=self._start_magic, timeout=500, gross_timeout=15000)
        self._start_network_host = network_host
        self._start_usb_device = usb_device
        self._start_protocol = protocol
        opened = self._session.transport.open(
            network_host=network_host,
            usb_device=usb_device,
            protocol=protocol,
        )
        self._start_script_runner()
        return opened

    def start(
        self,
        network_host: str | None = None,
        usb_device: str | None = None,
        magic: int | None = None,
        protocol: str | None = None,
        udp_host: str | None = None,
    ) -> bool:
        """Deprecated alias for :meth:`connect`. Will be removed in a future release.

        Emits a ``DeprecationWarning`` and delegates to :meth:`connect`.
        """
        warnings.warn(
            "RdDriver.start() is deprecated; use connect()",
            DeprecationWarning,
            stacklevel=2,
        )
        return self.connect(
            network_host=network_host,
            usb_device=usb_device,
            magic=magic,
            protocol=protocol,
            udp_host=udp_host,
        )

    def disconnect(self) -> None:
        """Disconnect the driver: stop script runner, disconnect session, clean up.

        Idempotent — safe to call multiple times. Connection parameters
        persist for reuse on next connect() call.

        When a session is actually torn down, registered status listeners
        receive a terminal DISCONNECTED event. Listeners themselves persist
        on the driver and remain registered for later connect() cycles.
        """
        self._stop_script_runner()
        if self._session is not None:
            self._session.disconnect()
            self._session = None
            self._on_status_event(RdStatusEvent.DISCONNECTED)

    def stop(self) -> None:
        """Deprecated alias for :meth:`disconnect`. Will be removed in a future release.

        Emits a ``DeprecationWarning`` and delegates to :meth:`disconnect`.
        """
        warnings.warn(
            "RdDriver.stop() is deprecated; use disconnect()",
            DeprecationWarning,
            stacklevel=2,
        )
        self.disconnect()

    # ---- Listener Registration ----

    @staticmethod
    def _transport_event(session: RdSession) -> RdStatusEvent:
        """Return the RdStatusEvent transport identifier for an open session.

        USB takes precedence, then TCP; anything else is treated as UDP. This
        is the single source of the transport derivation, shared by the
        ``register_status_listener`` replay and ``current_status``.
        """
        if session.is_usb:
            return RdStatusEvent.TRANSPORT_USB
        if session.transport.is_tcp:
            return RdStatusEvent.TRANSPORT_TCP
        return RdStatusEvent.TRANSPORT_UDP

    def register_status_listener(
        self, listener: Callable[[RdStatusEvent | StatusDict, int], None]
    ) -> None:
        """Register a listener for RdStatusEvent notifications. Thread-safe.

        The listener is invoked as ``listener(event, seq)`` where *seq* is a
        per-kind monotonic status sequence number stamped by the driver at
        emission time (the counter starts at 0; the first stamped event
        carries 1). Status, error, and reply counters are independent of
        each other; gaps in an observed stream indicate dropped delivery
        (e.g. RPC callback-queue overflow).

        The driver's current connection state is replayed to the new
        listener so it is immediately informed of the state, whether the
        driver is registered before connecting, after disconnecting, or
        mid-session:
        - Connected: the current transport type and CONNECTED event are
          replayed.
        - Not connected (no session, or disconnected): DISCONNECTED is
          replayed.
        Replayed events carry sequence numbers like any other emission.

        Listeners persist on the driver across connect()/disconnect()
        cycles — they are never cleared by the lifecycle methods.
        """
        with self._lock:
            self._status_listeners.append(listener)
            session = self._session

        # Replay current connection state to late-joining listener. Each
        # replayed event is stamped with its own status sequence number so
        # the new listener's stream stays monotonic with live emissions.
        if session is not None and session.is_connected:
            transport_event = RdDriver._transport_event(session)
            replay_events = (transport_event, RdStatusEvent.CONNECTED)
        else:
            replay_events = (RdStatusEvent.DISCONNECTED,)
        for event in replay_events:
            with self._lock:
                self._status_seq += 1
                seq = self._status_seq
            try:
                listener(event, seq)
            except Exception:
                pass  # Isolate bad callbacks

    def register_error_listener(self, listener: Callable[[str, int], None]) -> None:
        """Register a listener for error message notifications. Thread-safe.

        The listener is invoked as ``listener(message, seq)`` with a per-kind
        monotonic error sequence number stamped at emission (independent of
        the status and reply counters).
        """
        with self._lock:
            self._error_listeners.append(listener)

    def register_reply_listener(
        self, listener: Callable[[list[str], int], None]
    ) -> None:
        """Register a listener for raw reply data notifications. Thread-safe.

        The listener is invoked as ``listener(replies, seq)`` with a per-kind
        monotonic reply sequence number stamped at emission (independent of
        the status and error counters).
        """
        with self._lock:
            self._reply_listeners.append(listener)

    def unregister_status_listener(
        self, listener: Callable[[RdStatusEvent | StatusDict, int], None]
    ) -> None:
        """Remove a previously registered status listener. Thread-safe."""
        with self._lock:
            try:
                self._status_listeners.remove(listener)
            except ValueError:
                pass

    def unregister_error_listener(self, listener: Callable[[str, int], None]) -> None:
        """Remove a previously registered error listener. Thread-safe."""
        with self._lock:
            try:
                self._error_listeners.remove(listener)
            except ValueError:
                pass

    def unregister_reply_listener(self, listener: Callable[[list[str], int], None]) -> None:
        """Remove a previously registered reply listener. Thread-safe."""
        with self._lock:
            try:
                self._reply_listeners.remove(listener)
            except ValueError:
                pass

    def list_listeners(self) -> dict[str, list[Callable]]:
        """Return a snapshot of all registered listeners. Thread-safe."""
        with self._lock:
            return {
                "status": list(self._status_listeners),
                "error": list(self._error_listeners),
                "reply": list(self._reply_listeners),
            }

    # ---- Internal Callbacks ----

    def _on_status_event(self, event: RdStatusEvent | StatusDict) -> None:
        """Forward RdStatus events to registered listeners.

        Entry point for session-monitor events (single-argument contract);
        delegates to :meth:`_emit_status`, which stamps the sequence number.
        Thread-safe via copy-on-iterate.
        """
        self._emit_status(event)

    def _emit_status(self, event: RdStatusEvent | StatusDict) -> None:
        """Stamp *event* with the next status sequence number and deliver it.

        The counter is per-kind (status/error/reply are independent) and
        starts at 0; it is incremented under ``self._lock`` together with
        the listener snapshot so numbering matches emission order, meaning
        the first stamped event carries seq 1. Listeners are invoked outside
        the lock; delivery across producer threads may still interleave —
        consumers that require strict ordering use the sequence number
        (e.g. via ``SequencedDispatcher``).
        """
        with self._lock:
            self._status_seq += 1
            seq = self._status_seq
            listeners = list(self._status_listeners)
        for listener in listeners:
            try:
                listener(event, seq)
            except Exception:
                pass  # Isolate bad callbacks

    def _emit_error(self, message: str) -> None:
        """Stamp *message* with the next error sequence number and deliver it.

        See :meth:`_emit_status` for the sequencing semantics; the error
        counter is independent of the status and reply counters.
        """
        with self._lock:
            self._error_seq += 1
            seq = self._error_seq
            listeners = list(self._error_listeners)
        for listener in listeners:
            try:
                listener(message, seq)
            except Exception:
                pass  # Isolate bad callbacks

    def _emit_replies(self, replies: list[str]) -> None:
        """Stamp *replies* with the next reply sequence number and deliver them.

        See :meth:`_emit_status` for the sequencing semantics; the reply
        counter is independent of the status and error counters.
        """
        with self._lock:
            self._reply_seq += 1
            seq = self._reply_seq
            listeners = list(self._reply_listeners)
        for listener in listeners:
            try:
                listener(replies, seq)
            except Exception:
                pass  # Isolate bad callbacks

    def inject_status_event(self, event: RdStatusEvent) -> None:
        """Inject a status event to all registered listeners.

        Useful for testing or simulating connection events without an
        actual controller session. The injected event is sequenced like any
        other status emission (delegates to :meth:`_emit_status`). Thread-safe
        via copy-on-iterate.
        """
        self._emit_status(event)

    @staticmethod
    def _machine_status_bits(
        address: int,
        prev: object,
        new_value: int,
        address_to_bit_keys: dict[int, list[tuple[str, int]]],
        machine_status_address: int,
    ) -> dict[str, bool]:
        """Extract machine status booleans from *new_value* when address matches.

        Returns a dict with all three status booleans computed directly from
        *new_value*.  The *prev* parameter is accepted for backward
        compatibility but ignored — callers always receive the full current
        state, not just transitions.  Returns an empty dict when *address*
        does not match *machine_status_address*.
        """
        if address != machine_status_address:
            return {}
        return {
            "MACHINE_STATUS_MOVING": bool(new_value & 0x01000000),
            "MACHINE_STATUS_PAUSED": bool(new_value & 0x00000002),
            "MACHINE_STATUS_JOB_RUNNING": bool(new_value & 0x00000001),
        }

    @staticmethod
    def _format_status_value(address: int, raw_reply: bytearray) -> str:
        """Format a decoded reply value using the MT table format spec.

        Legacy wrapper — delegates to format_reply_value.
        """
        _, formatted = RdDriver.format_reply_value(address, raw_reply)
        return formatted

    @staticmethod
    def _build_decoder(address: int) -> tuple[str | None, RdDecoder | None]:
        """Look up an MT entry and return (mnemonic, configured decoder).

        Returns (None, None) if the address is not in the MT table. The
        decoder's `decoder` attribute carries the rd_<fn> method name.
        """
        from ruida_pa.protocols.ruida.ruida_protocol import MT, RD_TYPES, RDT_BYTES
        msb = (address >> 8) & 0xFF
        lsb = address & 0xFF
        mt_entry = MT.get(msb, {}).get(lsb)
        if mt_entry is None:
            return (None, None)
        mnemonic = mt_entry[0]
        spec = mt_entry[1]  # (format_string, decoder_fn, raw_type)
        d = RdDecoder()
        d.format = spec[0]
        d.rd_type = spec[2]
        d.data = bytearray([])
        d.value = None
        d.cstring = d.rd_type == "cstring"
        d._length = RD_TYPES.get(d.rd_type, [0, 5])[RDT_BYTES]
        d.decoder = spec[1]
        return (mnemonic, d)

    @staticmethod
    def format_reply_value(
        address: int, raw_reply: bytearray
    ) -> tuple[str | None, str]:
        """Decode a reply bytearray using the MT table into (mnemonic, formatted_value).

        Args:
            address: The memory address extracted from the reply header.
            raw_reply: The full reply bytearray (including header bytes).

        Returns:
            Tuple of (mnemonic, formatted_value_string).
            mnemonic is None if the address is not in the MT table.
            formatted_value_string is always a string (fallback on decode failure).
        """
        mnemonic, d = RdDriver._build_decoder(address)
        if d is None:
            # Fallback: TBD format (binary, hex, decimal)
            from ruida_pa.protocols.ruida.ruida_protocol import TBDU35
            val = RdDecoder().decode_value(raw_reply)
            return (None, TBDU35[0].format(val))
        decoder_method = getattr(d, f"rd_{d.decoder}")
        try:
            # Pass the full value bytes: fixed-width decoders consume their
            # spec length, while variable-length decoders (e.g. cstring) use
            # the whole remainder up to their terminator.
            decoded = decoder_method(raw_reply[4:])
            return (mnemonic, str(decoded))
        except Exception:
            val = RdDecoder().decode_value(raw_reply)
            return (mnemonic, str(val))

    @staticmethod
    def decode_status_value(address: int, raw_reply: bytearray) -> Any:
        """Decode a reply into its typed value (RdDecoder.value).

        For MT-table addresses, invokes the rd_<decoder> method and returns
        the typed value (e.g. float mm for dim). Falls back to the raw
        unsigned value on non-MT addresses or decode failure.
        """
        _, d = RdDriver._build_decoder(address)
        if d is None:
            return RdDecoder().decode_value(raw_reply)
        decoder_method = getattr(d, f"rd_{d.decoder}")
        try:
            decoder_method(raw_reply[4:])
            return d.value
        except Exception:
            return RdDecoder().decode_value(raw_reply)

    @staticmethod
    def format_reply(reply: bytearray) -> str:
        """Format a GET_SETTING reply bytearray as a human-readable string.

        Extracts the address from the reply, looks up the MT table,
        decodes the value, and returns a formatted line like:
            "MEM_CARD_ID: 12345"
        or (if address not in MT table):
            "0x057E: 12345"

        Args:
            reply: Raw reply bytearray (min 9 bytes).

        Returns:
            Formatted string suitable for display.
        """
        addr = (reply[2] << 8) | reply[3]
        mnemonic, formatted = RdDriver.format_reply_value(addr, reply)
        if mnemonic:
            return f"{mnemonic}: {formatted}"
        return f"0x{addr:04X}: {formatted}"

    @staticmethod
    def format_reply_list(replies: list[bytearray]) -> list[str]:
        """Format a list of reply bytearrays into human-readable strings.

        Args:
            replies: List of raw reply bytearrays.

        Returns:
            List of formatted strings, one per reply.
        """
        return [RdDriver.format_reply(r) for r in replies]

    def _on_reply(self, replies: list[bytearray]) -> None:
        """Internal reply handler: decode for status tracking, filter handled replies.

        For handled addresses (from _PING_SCRIPT, _QUERY_SCRIPT, _FEATURES_SCRIPT):
        - Decode value, compare with previous, build changes dict if changed.
        - Dimension addresses (dim spec) emit mm float values; all others emit
          raw unsigned ints.
        - Machine status bits are split into individual bool keys.
        - Do NOT forward to reply listeners.

        For non-handled addresses:
        - Format via format_reply_list and forward formatted strings to reply listeners.
        """
        decoder = RdDecoder()
        changes: dict[str, Any] = {}
        forward_replies_raw: list[bytearray] = []

        for raw_reply in replies:
            address = decoder.decode_address(raw_reply)

            if address in self._handled_addresses:
                status_key = self._address_to_status_key[address]
                new_value = decoder.decode_value(raw_reply)
                prev = self._decoded_values.get(address, _UNSET)

                # Decode once per reply: dim addresses yield mm floats,
                # everything else keeps the raw unsigned value. The same
                # value feeds both the event tuple and the position sync.
                if self._address_to_spec[address][1] == "dim":
                    event_value = RdDriver.decode_status_value(address, raw_reply)
                else:
                    event_value = new_value

                formatted = self._format_status_value(address, raw_reply)

                # Maintain the full current-status snapshot: record the most
                # recent (value, formatted) tuple on EVERY reply, not just on
                # change — current_status is the complete latest controller
                # state, unlike the changes-only dict fired to listeners. The
                # machine-status bit fields are refreshed on every status reply.
                with self._lock:
                    self._current_status[status_key] = (event_value, formatted)
                    if address == self._machine_status_address:
                        self._current_status.update(
                            self._machine_status_bits(
                                address, prev, new_value,
                                self._address_to_bit_keys,
                                self._machine_status_address,
                            )
                        )

                if prev is _UNSET or prev != new_value:
                    changes[status_key] = (event_value, formatted)

                    changes.update(
                        self._machine_status_bits(
                            address, prev, new_value,
                            self._address_to_bit_keys,
                            self._machine_status_address,
                        )
                    )

                self._decoded_values[address] = new_value

                if status_key in self._POSITION_KEYS:
                    axis = status_key.rsplit("_", 1)[-1].lower()
                    self.update_position(**{axis: event_value})

                if status_key == "CARD_ID":
                    try:
                        self.run(self._FEATURES_SCRIPT)
                    except JobRunningError:
                        logging.debug("Skipping features query: job running")
                        pass  # Job running — skip features query; retried next CARD_ID
            else:
                forward_replies_raw.append(raw_reply)

        if changes:
            self._on_status_event(StatusDict(**changes))

        if forward_replies_raw:
            forward_replies = RdDriver.format_reply_list(forward_replies_raw)
            self._emit_replies(forward_replies)

    # ---- Script Runner Lifecycle ----

    def _start_script_runner(self) -> None:
        """Start the background script runner thread and register session listeners.

        Configures RdStatus with ping/query commands, then starts the status monitor.
        Idempotent — no-op if runner is already alive.

        Order is critical:
        1. Configure ping/query commands (harmless before status starts)
        2. Start the runner thread (so self.run() is safe when listeners fire)
        3. Register session listeners (runner is already running)
        4. Start the status monitor LAST (replies arrive to a fully-initialized driver)
        """
        if self._runner_thread and self._runner_thread.is_alive():
            return

        self._shutdown.clear()
        self._cancel_flag = False

        if self._session is None:
            raise RuntimeError("Session not created. Call connect() first.")

        # 1. Configure RdStatus with ping/query commands (before starting anything)
        parser = ScriptParser(warning_callback=lambda msg, syn: logging.warning(f"{msg}  |  Syntax: {syn}"))

        ping_parsed = parser.parse_lines(self._PING_SCRIPT)
        ping_binary = encode_command(
            ping_parsed[0], parser.mnemonic_map, parser.mt_map, RdEncoder()
        )
        self._session.status.set_ping_command(ping_binary)

        query_parsed = parser.parse_lines(self._QUERY_SCRIPT)
        query_binary = [
            encode_command(cmd, parser.mnemonic_map, parser.mt_map, RdEncoder())
            for cmd in query_parsed
        ]
        self._session.status.set_query_commands(query_binary)

        # 2. Start the runner thread BEFORE registering listeners,
        #    so self.run() is safe as soon as any listener fires.
        self._runner_thread = threading.Thread(target=self._run_loop, daemon=True)
        self._runner_thread.start()

        # 3. Register session listeners (runner is ready)
        self._session.status.register_status_listener(self._on_status_event)
        self._session.transport.register_reply_listener(self._on_reply)

        # 4. Start the status monitor LAST — from this point, replies can arrive
        #    and will be handled by a fully-initialized driver
        self._session.status.start()

    def _stop_script_runner(self) -> None:
        """Stop the background script runner thread and unregister session listeners.

        Sends shutdown sentinel, joins thread (2s timeout), and unregisters listeners.
        Idempotent — no-op if already stopped.
        """
        if self._runner_thread is None:
            return

        if self._session is None:
            self._runner_thread = None
            return

        self._shutdown.set()
        self._script_queue.put(None)  # Sentinel to unblock get()

        self._runner_thread.join(timeout=2.0)

        # Drain any accumulated scripts to free memory
        while not self._script_queue.empty():
            try:
                self._script_queue.get_nowait()
            except queue.Empty:
                break

        # Clean up listeners
        self._session.status.unregister_status_listener(self._on_status_event)
        self._session.transport.unregister_reply_listener(self._on_reply)

        self._runner_thread = None

    # ---- Background Script Runner ----

    def _run_loop(self) -> None:
        """Background script runner core loop.

        Waits for scripts on the queue, parses them, encodes commands,
        and sends via the session transport. Handles connection guard,
        error recovery, and shutdown.
        """
        encoder = RdEncoder()
        while not self._shutdown.is_set():
            try:
                item = self._script_queue.get()
                if item is None:
                    break  # Sentinel shutdown
                script, auto_checksum = item

                parser = ScriptParser(warning_callback=lambda msg, syn: logging.warning(f"{msg}  |  Syntax: {syn}"))
                parsed = parser.parse_lines(script)
                encoded = []
                file_checksum = 0
                end_job_idx: int | None = (
                    None  # index in `encoded` for the placeholder
                )
                end_job_value = None  # parsed value if present

                for cmd in parsed:
                    if cmd.get("type") == "new_packet":
                        continue
                    if self._protect and cmd.get("mnemonic") == "SET_SETTING":
                        logging.warning(
                            f"SET_SETTING blocked by protect mode "
                            f"(line {cmd.get('line_num', '?')}). "
                            f"Use /protect off to allow."
                        )
                        continue
                    raw = encode_command(
                        cmd, parser.mnemonic_map, parser.mt_map, encoder
                    )
                    if not raw:
                        continue

                    if is_end_job(cmd, parser.mnemonic_map):
                        if (
                            end_job_value is not None
                            or end_job_idx is not None
                        ):
                            raise ValueError(
                                "Duplicate END_JOB — at most one per file"
                            )
                        if cmd["params"]:
                            end_job_value = parse_value(
                                cmd["params"][0], "checksum", "uint_35"
                            )
                        else:
                            # Omitted: extend raw with placeholder bytes for later fill
                            raw.extend(b"\x00" * 5)
                        end_job_idx = len(encoded)
                        encoded.append(raw)
                        # DO NOT include END_JOB bytes in file_checksum
                    elif should_include_in_checksum(cmd, parser.mnemonic_map):
                        file_checksum += sum(raw)
                        encoded.append(raw)
                    else:
                        encoded.append(raw)

                # Post-loop: verify or fill END_JOB
                if end_job_value is not None:
                    if file_checksum != end_job_value:
                        logging.warning(
                            "END_JOB checksum mismatch: "
                            "expected %d, calculated %d — patching",
                            end_job_value,
                            file_checksum,
                        )
                        # Patch the encoded bytes with the correct checksum
                        encoded_sum = encoder.encode_uint35(file_checksum)
                        raw_ej = encoded[end_job_idx]
                        raw_ej[-5:] = encoded_sum
                        end_job_value = file_checksum
                elif end_job_idx is not None:
                    # Fill omitted checksum: encode value, patch the placeholder bytearray
                    encoded_sum = encoder.encode_uint35(file_checksum)
                    raw_ej = encoded[end_job_idx]
                    raw_ej[-5:] = (
                        encoded_sum  # last 5 bytes are the uint35 placeholder
                    )

                if encoded and self._session.is_connected:
                    with self._lock:
                        if self._cancel_flag:
                            self._cancel_flag = False  # Consume even on success
                    self._session.transport.write(encoded)
                elif encoded and not self._session.is_connected:
                    with self._lock:
                        if self._cancel_flag:
                            self._cancel_flag = False
                            continue  # Drop script, don't requeue
                    # Not connected: requeue script for retry, notify via status listener
                    self._script_queue.put((script, auto_checksum))
                    self._notify_script_skipped()
                    # Backoff to break tight cycle when machine is offline.
                    # Without this sleep, the immediately-available requeued item
                    # causes a 100% CPU tight loop allocating/discarding ScriptParser
                    # and encoder objects.  The 100ms yield allows Python's GC to
                    # run and reduces memory pressure.
                    self._shutdown.wait(0.1)
            except Exception as exc:
                # Log error, notify, continue to next script
                self._notify_script_error(str(exc))

    # ---- Script Execution API ----

    def _queue_script(self, script: list[str], auto_checksum: bool = False) -> None:
        """Queue a script for background execution without the job-running guard.

        Internal path used by _emit_live_lines so the job-control commands
        (pause/resume/stop_job/reset) can reach the controller while a job runs.

        Args:
            script: List of rpascript-formatted command lines.
            auto_checksum: If True, auto-calculate END_JOB on mismatch
                with a warning instead of raising.

        Raises:
            RuntimeError: If script runner is not started.
        """
        with self._lock:
            if self._runner_thread is None or not self._runner_thread.is_alive():
                raise RuntimeError(
                    "Script runner not started. Call connect() first."
                )
            if not script:
                return  # Empty script is a no-op
            self._script_queue.put((script, auto_checksum))

    def run(self, script: list[str], auto_checksum: bool = False) -> None:
        """Queue a script for background execution.

        Args:
            script: List of rpascript-formatted command lines.
            auto_checksum: If True, auto-calculate END_JOB on mismatch
                with a warning instead of raising.

        Raises:
            RuntimeError: If script runner is not started.
            JobRunningError: If the controller is running a job.
        """
        self._assert_job_not_running()
        self._queue_script(script, auto_checksum)

    def cancel_script(self) -> None:
        """Cancel all queued scripts and prevent current script from requeuing.

        Clears the script queue and sets a flag so the current _run_loop
        iteration skips requeuing the script on disconnect.
        """
        with self._lock:
            while not self._script_queue.empty():
                try:
                    self._script_queue.get_nowait()
                except queue.Empty:
                    break
            self._cancel_flag = True

    def set_protect(self, enabled: bool) -> None:
        """Enable or disable protect mode.

        When enabled, SET_SETTING commands are blocked from being sent
        to the controller to prevent accidental hardware bricking.
        Default: enabled (True).
        """
        self._protect = enabled

    @property
    def protect_enabled(self) -> bool:
        """Return True if protect mode is active (SET_SETTING blocked)."""
        return self._protect

    # ---- Error / Skip Notification ----

    def _notify_script_error(self, message: str) -> None:
        """Notify listeners that a script encountered an encoding/parsing error.

        Emits SCRIPT_ERROR to status listeners and the message to error
        listeners — two independent sequence streams, each stamped at its
        own emission.
        """
        self._emit_status(RdStatusEvent.SCRIPT_ERROR)
        self._emit_error(message)

    def _notify_script_skipped(self) -> None:
        """Notify listeners that a script was skipped due to disconnect.

        Uses existing DISCONNECTED event — no new RdStatusEvent member needed.
        """
        self._emit_status(RdStatusEvent.DISCONNECTED)

    def _job_running(self) -> bool:
        """Return True while the controller is running a job."""
        with self._lock:
            return bool(
                self._decoded_values.get(self._machine_status_address, 0)
                & rdap.MACHINE_STATUS_JOB_RUNNING[0]
            )

    def _assert_job_not_running(self) -> None:
        """Raise JobRunningError if the controller is running a job."""
        if self._job_running():
            allowed = ", ".join(sorted(GlueScript.JOB_CONTROL_COMMANDS))
            raise JobRunningError(
                f"Cannot run gluescript command while a job is running. "
                f"Only job-control commands are allowed: {allowed}"
            )

    # ---- Properties ----

    @property
    def is_connected(self) -> bool:
        """True if the session exists AND is connected to the controller."""
        return self._session is not None and self._session.is_connected

    def _emit_live_lines(self, lines: list[str]) -> list[str] | None:
        """Send generated live (jog/home) lines to the controller.

        Single-call live-command path: generates and sends in one call.
        Returns the sent lines, or None when nothing was sent.

        Args:
            lines: rpascript lines produced by a jog/home method.

        Returns:
            The sent lines, or None if lines were empty, no session is
            connected, or the script runner is not started.
        """
        if not lines:
            return None
        if not self.is_connected:
            logging.warning("live command ignored - no active session")
            return None
        try:
            self._queue_script(lines)
        except RuntimeError as exc:
            logging.warning("live command not sent - %s", exc)
            return None
        return lines

    @property
    def machine_status(self) -> dict[int, Any]:
        """Current machine status dict (address → decoded value). Read-only snapshot."""
        with self._lock:
            return dict(self._decoded_values)

    @property
    def current_status(self) -> StatusDict:
        """Most recent controller replies for all tracked status fields.

        A StatusDict with every tracked status key present (and refreshed on
        each corresponding reply), unlike the change-only StatusDict fired to
        status listeners. Non-bool values are ``(value, formatted_string)``
        tuples; dimension fields (POSITION_*, BED_SIZE_*) hold mm floats.
        Read-only snapshot copy.

        While the session is connected a ``TRANSPORT`` entry is derived live
        from the active interface as ``(event_name, label)`` — e.g.
        ``("TRANSPORT_UDP", "UDP")``. It is absent when there is no session or
        the session is not connected, so the snapshot reflects the transport
        at read time without any listener ordering.
        """
        with self._lock:
            snapshot = dict(self._current_status)
            session = self._session
        if session is not None and session.is_connected:
            event = RdDriver._transport_event(session)
            label = event.value.removeprefix("TRANSPORT_")
            snapshot["TRANSPORT"] = (event.value, label)
        return snapshot

    # ---- Head / Tail Script Management ----

    def set_head_script(self, script: list[str]) -> None:
        """Set the head script to prepend to every job execution. Thread-safe."""
        with self._lock:
            self._head_script = list(script)

    def set_tail_script(self, script: list[str]) -> None:
        """Set the tail script to append to every job execution. Thread-safe."""
        with self._lock:
            self._tail_script = list(script)

    def get_head_script(self) -> list[str]:
        """Return a copy of the current head script. Thread-safe."""
        with self._lock:
            return list(self._head_script)

    def get_tail_script(self) -> list[str]:
        """Return a copy of the current tail script. Thread-safe."""
        with self._lock:
            return list(self._tail_script)

    def run_job(self, job: list[str] | None = None, auto_checksum: bool = False) -> None:
        """Queue a job for execution, composing head + job + tail.

        Composes the final script by concatenating any configured head script,
        the job body, and any configured tail script, then queues the result
        via the existing ``run()`` method.

        When ``job`` is omitted (None), the rpascript most recently staged by
        ``stage_gluescript()`` is run instead.

        Args:
            job: List of rpascript-formatted command lines (the job body only).
                When None, the staged rpascript from ``stage_gluescript()``
                is run.
            auto_checksum: If True, auto-calculate END_JOB on mismatch
                with a warning instead of raising.

        Raises:
            RuntimeError: If ``job`` is None and no gluescript has been staged
                via ``stage_gluescript()``.
        """
        self._assert_job_not_running()
        with self._lock:
            if job is None and not self._gluescript._stage_complete:
                raise RuntimeError(
                    "No gluescript staged. Call stage_gluescript() first."
                )
            if job is None:
                # Snapshot the staged rpascript before composing so a later
                # re-stage cannot mutate the job mid-composition.
                job = list(self.rpascript)
            composed = list(self._head_script) + list(job) + list(self._tail_script)
        self.run(composed, auto_checksum=auto_checksum)


# ---- GlueScript composition delegation ---------------------------------- #
#
# RdDriver composes a GlueScript instance rather than inheriting from it.
# Every public GlueScript method is exposed on RdDriver by a delegating stub
# that forwards to ``self._gluescript``. The job-running guard is applied in
# the stub (not in GlueScript) so it reads the driver's live machine status
# via ``_job_running()``; the composed instance stays a pure generator.

# Every public GlueScript method is delegated, derived from the registry
# (REGISTRY_METHODS) plus the non-registry public methods below. The move_z_to /
# move_u_to / cut_z_to / cut_u_to stubs raise NotImplementedError (delegated
# verbatim, matching the inherited behavior).
_EXTRA_GLUESCRIPT_DELEGATES: tuple[str, ...] = (
    "move_z_to",
    "move_u_to",
    "cut_z_to",
    "cut_u_to",
    "update_position",
    "add_layer_action",
    "stage_gluescript",
    "stage_gluescript_delta",
    "set_max_cut_speed",
    "set_power_floor",
)

_GLUESCRIPT_DELEGATES: tuple[str, ...] = (
    tuple(REGISTRY_METHODS) + _EXTRA_GLUESCRIPT_DELEGATES
)

# Guarded commands — every registered command plus the staging entry points,
# minus the driver-native ``run``/``run_job`` (guarded explicitly above).
_GLUESCRIPT_GUARDED: frozenset[str] = GlueScript._GUARDED_COMMANDS - {
    "run",
    "run_job",
}


def _make_gluescript_delegate(name: str) -> Callable:
    """Build a delegating method that forwards to the composed instance."""
    guarded = name in _GLUESCRIPT_GUARDED

    def delegate(self: "RdDriver", *args: Any, **kwargs: Any) -> Any:
        if guarded:
            self._assert_job_not_running()
        return getattr(self._gluescript, name)(*args, **kwargs)

    delegate.__name__ = name
    delegate.__qualname__ = f"RdDriver.{name}"
    delegate.__doc__ = (
        f"Composition delegate — forwards to ``GlueScript.{name}()``."
    )
    return delegate


for _name in _GLUESCRIPT_DELEGATES:
    setattr(RdDriver, _name, _make_gluescript_delegate(_name))

del _name
