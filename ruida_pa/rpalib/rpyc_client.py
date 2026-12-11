"""Client-side batching wrapper around the RPyC service root,
mirroring the RdDriver surface.

``RpcRdDriver`` wraps an RPyC service root and exposes the same
job-scripting and lifecycle-execution surface as the direct RdDriver,
but with local batching so a whole job reaches the server in a few
round trips instead of one per command. It composes a ``GlueScript``
instance (``self._gluescript``), exactly mirroring how the direct driver
does (``class RdDriver``), so the buffered authoring methods, validation,
and live-command surface are shared with the direct driver; the
RPC-specific batching, drift guard, and close semantics are layered on top
via the ``_on_action_boundary`` hook, while the job-control commands
(``pause``, ``resume``, ``stop_job``, ``reset``) are overridden to forward
directly to the server. The constructor opens
its own TCP connection (via the module-level
``connect_rpc()`` helper) when no ``svc`` is supplied; a caller-provided
connected root (``connect_stream(...).root``, as in
tests/rpyc_poc/test_auth.py) is still accepted as the first positional
argument, exactly as before.

Token handshake
---------------
``connect_rpc()`` speaks the length-prefixed token protocol implemented
by the server authenticator (ruida_pa/rpalib/rpyc_service.py):
- ``token=None``: send NOTHING. This pairs with the default token-less
  server (``start_rpyc_server(token=None)``), which installs no
  authenticator and never reads a handshake.
- ``token`` a non-empty str: send a 1-byte length prefix followed by
  the UTF-8 token bytes. A token longer than 255 UTF-8 bytes raises
  ``ValueError`` — the length prefix is a single byte.
- ``token=""``: send the documented empty-token prefix ``b"\\x00"``,
  accepted as the localhost path by authenticator-enabled servers.
  tests/rpyc_poc/test_auth.py's ``_client_connect`` sends ``b"\\x00"``
  for ``token=None`` — a convention predating this one, deliberately
  unchanged because that file tests the authenticator itself.

Timeout semantics
-----------------
The socket timeout set by ``connect_rpc()`` bounds the TCP connect and
the handshake send; every RPC afterward is bounded by rpyc's
``sync_request_timeout`` config, which the helper merges in as
``timeout``. A socket ``settimeout`` is never consulted by rpyc's poll
path, so it would not bound RPCs.

Close semantics
---------------
``close()`` is idempotent and closes only connections the driver opened
itself (``_owns_connection``); caller-provided roots are left to their
owner. After ``close()`` the ``_svc`` reference is swapped for a
closed-sentinel whose attribute access and calls raise
``RuntimeError("driver closed")``, and ``is_connected`` reads False.
``RuntimeError`` (not ``AttributeError``) is deliberate: ``_flush()``
treats ``AttributeError`` as "old server without the delta method", so
a closed driver must never be mistaken for an old server.

Batching semantics
------------------
- Structural calls are buffered locally and mirrored into ``_transcript``:
  ``declare_job``, ``declare_layer``, ``comment``, ``inline``
  (until ``end_job()``), ``set_power_scaling_enabled``, and the layer
  actions (``move_*_to``,
  ``cut_*_to``, ``power``, ``power_range``, ``set_mode``, ``set_overscan``,
  ``air_assist_*``). Each flush — at
  ``declare_layer`` or ``end_job`` — sends ONLY the newly appended lines
  (the delta) to ``stage_gluescript_delta()``, which replays the suffix
  onto the server's existing state WITHOUT reset (O(Δ) per flush instead
  of O(L·N)).
- ``new_gluescript`` and post-``end_job()`` ``comment``/``inline``
  are forwarded immediately: ``new_gluescript`` resets
  the server so its transcript length returns to 0 (matching
  ``_flushed_count``), and the post-``end_job`` epilogue is the only way
  lines reach the server after the last flush boundary (forwarded
  epilogue lines break ``len(server) == _flushed_count``; ``sync()`` or a
  new ``declare_job()`` restores the invariant). ``set_power_scaling_enabled``
  follows the same pattern: mirrored locally, forwarded immediately once
  ``end_job()`` has run.
- ``add_layer_action``, ``update_position``, jogs, and homing stay
  forwarded-only as today.
- Validation now happens at call time, exactly as on the direct driver:
  ``declare_layer`` (mode/overscan/min_power) and ``power_range``
  (layer/min>max/min<8%) raise ``ValueError`` immediately; ``power``
  warns and drops on a wrong layer mode or a ``None`` percentage. The
  ``_job_complete`` fail-fast guards on ``declare_layer`` and
  ``power_range`` (post-``end_job``) are preserved.

Drift guard
-----------
Every flush compares the SHA-256 signature returned by the server with a
locally computed digest of the full transcript; ``get_gluescript()`` is
read back via the getters ONLY when the signatures differ, to identify
the point of drift. A match proves the server's state equals the
client's belief without transferring the transcript back over the wire.
Any mismatch raises ``RuntimeError`` naming the first differing index —
fail fast, fail loud.

Delta contiguity
----------------
``stage_gluescript_delta()`` requires the server transcript length to
equal the client's ``_flushed_count``. When contiguity is broken (e.g.
an external ``stage_gluescript()`` call or mid-job driver recreation on
the server, or a post-``end_job()`` epilogue followed by another flush),
the server raises ``GlueScriptDeltaMismatchError`` and the client falls
back to a full ``stage_gluescript()`` re-stage, which re-baselines
``_flushed_count`` on success. A server without the delta method (older
version) triggers the same full-stage fallback via ``AttributeError``.

Public ``stage_gluescript()`` passthrough
-----------------------------------------
``stage_gluescript()`` forwards the call unchanged (including
``gluescript=None`` for finalizing the current job), returns the SHA-256
signature string from the server, and does not touch the local transcript
or run the drift check.

Getter semantics
----------------
``gluescript`` and ``job_complete`` are now LIVE LOCAL state, consistent
with the direct driver: ``gluescript`` returns the client's buffered
transcript (``_transcript``, including unflushed lines) and
``job_complete`` reads the local ``_job_complete`` flag set by
``end_job()``. ``rpascript`` remains a server snapshot of the last-flushed
assembled rpascript. The retained method aliases ``get_gluescript()`` and
``get_rpascript()`` return the server's last-flushed state (so the
``gluescript`` property and ``get_gluescript()`` diverge: the property is
live local, the method is the server snapshot). ``sync()`` re-baselines
the transcript, ``_flushed_count``, ``_current_layer_mode`` and
``_job_complete`` from that last-flushed state.

The attribute forms (``gluescript``, ``rpascript``, ``job_complete``,
``machine_status``, ``current_status``, ``protect_enabled``, ``is_connected``), the
lifecycle/execution passthroughs (``start``, ``stop``, ``run``,
``run_job``, ``cancel_script``, ``set_protect``, and the head/tail
script setters and getters), the listener registration surface
(``register_status_listener``, ``register_error_listener``,
``register_reply_listener`` and their ``unregister_*`` counterparts),
the format utilities (``format_reply_value``, ``format_reply``,
``format_reply_list``, ``decode_status_value``), and the staging
passthroughs (``stage_gluescript``, ``stage_gluescript_delta``) mirror
the direct RdDriver surface, so an app adapter needs no separate
direct-vs-RPC path. The z/u move and cut stubs (``move_z_to``,
``move_u_to``, ``cut_z_to``, ``cut_u_to``) raise ``NotImplementedError``
exactly as the direct driver does.

Sequenced listener delivery
---------------------------
``register_status_listener`` / ``register_error_listener`` /
``register_reply_listener`` wrap the user callback in a
``SequencedDispatcher`` and register that dispatcher with the server, so
events reach the callback as ``(payload, seq)`` in strict sequence order
despite rpyc's unordered asynchronous dispatch. The server-side driver
stamps every emission with a monotonic per-kind sequence number (the first
stamped event carries 1); each dispatcher adopts the first seq it observes
and buffers out-of-order arrivals until the gap fills. Lost events are
skipped past once the gap policy expires (defaults: 5 s per buffered
payload, 256-payload cap) and reported as a warning through this module's
logger; adapters needing custom resynchronization should use
``SequencedDispatcher`` directly (see ``rpalib.sequenced_dispatch``).
``unregister_*_listener`` maps the user callback back to its dispatcher
and forwards the identical instance — netref equality requires the same
object that was registered. The internal job-running cache listener
applies a staleness guard on seq so out-of-order arrivals cannot roll the
cache backwards.

Version reporting
-----------------
``get_version()`` returns the ruida-pa version of the server process, and
the ``version_mismatch`` property compares it with this client's local
``rpalib.version.__version__``. An app adapter uses the latter to detect
a client/server version mismatch over RPC. There is no direct-driver
counterpart: a direct adapter already runs in the same process as its
driver, so its local ``__version__`` is authoritative.
"""

from __future__ import annotations

import logging
import socket
import struct
import warnings
from typing import Any, Callable

from rpyc.core.stream import SocketStream
from rpyc.utils.classic import obtain
from rpyc.utils.factory import connect_stream

from ruida_pa.rpalib.gluescript_signature import (
    GlueScriptDeltaMismatchError,
    gluescript_signature,
)
from ruida_pa.rpalib.sequenced_dispatch import SequencedDispatcher
from ruida_pa.rpalib.version import __version__
from ruida_pa.rpascript.gluescript import (
    GlueScript,
    JobRunningError,
    _join_continuation_lines,
)
from ruida_pa.ruidadriver.rd_transport import _resolve_network_host

logger = logging.getLogger(__name__)


def _make_gap_logger(kind: str) -> Callable[[list[int]], None]:
    """Build the default ``on_gap`` hook for a listener kind.

    Logs the abandoned sequence numbers as a warning through this module's
    logger — the recommended resync trigger is re-reading
    ``current_status``/``machine_status`` from the server.
    """

    def _on_gap(missing: list[int]) -> None:
        logger.warning(
            "RPC %s stream gap — skipped sequence numbers: %s", kind, missing
        )

    return _on_gap


def connect_rpc(
    host: str = "127.0.0.1",
    port: int = 18812,
    token: str | None = None,
    config: dict[str, Any] | None = None,
    timeout: float = 5,
) -> Any:
    """Open a TCP connection to an RPyC server and return the connection.

    The caller owns the returned connection and must close it;
    ``RpcRdDriver`` does so when constructed without an explicit
    ``svc``.

    Args:
        host: Server hostname.
        port: Server TCP port.
        token: Authentication token. ``None`` sends no handshake (the
            token-less server default); a non-empty str sends a 1-byte
            length prefix plus the UTF-8 bytes; ``""`` sends the
            documented empty-token ``b"\\x00"`` prefix accepted on
            localhost by authenticator-enabled servers. Tokens longer
            than 255 UTF-8 bytes raise ``ValueError`` (single-byte
            prefix).
        config: Extra rpyc client config merged over the defaults
            (``import_custom_exceptions`` and
            ``instantiate_custom_exceptions`` so a server-raised
            ``GlueScriptDeltaMismatchError`` round-trips instead of
            degrading to ``GenericException``). The
            ``sync_request_timeout`` key is always forced to
            ``timeout``.
        timeout: Bounds the TCP connect and the handshake send (the
            socket timeout), and is merged into rpyc's
            ``sync_request_timeout`` — the only real bound on every
            RPC, since rpyc's poll path never consults a socket
            ``settimeout``.

    Returns:
        The connected ``rpyc.core.protocol.Connection``; its ``.root``
        is the service root netref.

    Raises:
        ValueError: If ``token`` is longer than 255 UTF-8 bytes.
        The connect/handshake/GETROOT error otherwise, with the socket
        closed before re-raising.
    """
    sock = socket.create_connection((host, port), timeout=timeout)
    try:
        if token is not None:
            token_bytes = token.encode()
            if len(token_bytes) > 255:
                raise ValueError("token longer than 255 UTF-8 bytes")
            sock.sendall(struct.pack("B", len(token_bytes)) + token_bytes)
        # RPyC's poll path ignores socket timeouts, so the stream needs
        # a fully blocking socket.
        sock.setblocking(True)
        cfg = {
            "import_custom_exceptions": True,
            "instantiate_custom_exceptions": True,
            "allow_pickle": True,
        }
        if config is not None:
            cfg.update(config)
        cfg["sync_request_timeout"] = timeout
        conn = connect_stream(SocketStream(sock), config=cfg)
        # Force GETROOT inside the guard so any failure closes the
        # socket explicitly instead of relying on refcount cleanup.
        conn.root
        return conn
    except BaseException:
        sock.close()
        raise


class _ClosedService:
    """Sentinel swapped into ``RpcRdDriver._svc`` by ``close()``.

    Attribute access and calls raise ``RuntimeError("driver closed")``.
    ``RuntimeError``, not ``AttributeError``, is deliberate: the
    ``_flush()`` fallback treats ``AttributeError`` as "old server
    without the delta method", so a closed driver must never look like
    an old server.
    """

    def __getattr__(self, name: str) -> Any:
        raise RuntimeError("driver closed")

    def __call__(self, *args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("driver closed")


class RpcRdDriver:
    """Client-side batching wrapper for the RPyC service root,
    mirroring the RdDriver surface.

    Composes a ``GlueScript`` instance (``self._gluescript``) as the
    client-side transcript mirror, mirroring how the direct driver does.
    The buffered authoring methods, validation, and live-command surface
    are delegated to it; the RPC-specific batching, drift guard, and close
    semantics are layered on via the ``_on_action_boundary`` hook (wired
    onto the composed instance), with the job-control commands (``pause``,
    ``resume``, ``stop_job``, ``reset``) overridden to forward directly to
    the server; see the module docstring for details.
    """

    _svc: Any
    _conn: Any
    _owns_connection: bool
    _closed: bool
    _flushed_count: int
    _gluescript: GlueScript

    def __init__(
        self,
        svc: Any = None,
        *,
        host: str = "127.0.0.1",
        port: int = 18812,
        token: str | None = None,
        config: dict[str, Any] | None = None,
        timeout: float = 5,
    ) -> None:
        """Wrap a service root, connecting to the server when none is given.

        Args:
            svc: The already-connected service root (``conn.root``)
                exposing the GlueScript methods without the ``exposed_``
                prefix. When omitted, the driver opens and owns its own
                connection via ``connect_rpc()``.
            host: Server host for the self-connecting path.
            port: Server port for the self-connecting path.
            token: Auth token for the self-connecting path; see
                ``connect_rpc()`` for the None vs str vs "" modes.
            config: Extra rpyc client config for the self-connecting
                path, merged over the ``connect_rpc()`` defaults.
            timeout: Connect timeout and rpyc ``sync_request_timeout``
                for the self-connecting path.
        """
        # Initialize the RPC attribute surface BEFORE any connect work
        # so a connect failure leaves close()/__del__ safe.
        self._svc: Any = None
        self._conn: Any = None
        self._owns_connection: bool = False
        self._closed: bool = False
        self._flushed_count: int = 0
        if svc is not None:
            self._svc = svc
        else:
            conn = connect_rpc(
                host=host, port=port, token=token, config=config,
                timeout=timeout,
            )
            self._conn = conn
            self._svc = conn.root
            self._owns_connection = True
        # Compose the GlueScript instance AFTER _svc is assigned. It holds the
        # client-side transcript mirror (its ``gluescript`` list); its
        # ``_on_action_boundary`` hook is wired to this driver so the
        # declare_layer/end_job boundaries flush the delta to the server.
        self._gluescript = GlueScript()
        self._gluescript._on_action_boundary = self._on_action_boundary
        # Job-running cache, updated from status events. The attribute is
        # deliberately named _job_running_cache, NOT _job_running, so it
        # never shadows the _job_running() method.
        self._job_running_cache: bool = False
        self._job_running_cache_registered: bool = False
        # Staleness guard for the cache listener (D9): highest status seq
        # applied to the cache; events with seq <= this are out-of-order or
        # duplicate arrivals and are skipped. -1 admits every real event
        # (the driver stamps its first event with 1).
        self._last_status_seq: int = -1
        # Per-kind (user_cb, dispatcher) pairs for listeners registered
        # through this driver's public API. unregister_* maps the user
        # callback back to the exact dispatcher instance that was registered
        # with the server (netref equality requires the identical object).
        self._status_dispatchers: list[tuple[Callable, SequencedDispatcher]] = []
        self._error_dispatchers: list[tuple[Callable, SequencedDispatcher]] = []
        self._reply_dispatchers: list[tuple[Callable, SequencedDispatcher]] = []

    def close(self) -> None:
        """Close the owned connection and mark the driver closed.

        Idempotent: a second call is a no-op. Only a connection the
        driver opened itself (``_owns_connection``) is closed; a
        caller-provided ``svc`` is left to its owner. Afterwards
        ``_svc`` is the ``_ClosedService`` sentinel, so any member
        access raises ``RuntimeError("driver closed")`` and
        ``is_connected`` reads False. The buffered authoring methods
        (``comment``, ``inline``, the ``move_*_to``
        and ``cut_*_to`` actions, ``power``, ``air_assist_*``) carry
        the same guard, so post-close buffered calls fail fast instead
        of silently buffering lines that never reach a server.
        """
        if self._closed:
            return
        self._closed = True
        if self._owns_connection and self._conn is not None:
            try:
                # Connection.close() performs a synchronous HANDLE_CLOSE
                # bounded by sync_request_timeout; swallow any teardown
                # error — the socket is released regardless.
                self._conn.close()
            except Exception:
                pass
            self._conn = None
        self._svc = _ClosedService()

    def __del__(self) -> None:
        """Best-effort cleanup at interpreter shutdown.

        close() is safe here because all failure modes are swallowed;
        rpyc modules may already be partially torn down (mirrors
        rpyc's own netref __del__ pattern).
        """
        try:
            self.close()
        except Exception:
            pass

    def __getattr__(self, name: str) -> Any:
        """Forward attribute reads to the composed GlueScript instance.

        Handles GlueScript state not explicitly mirrored on RpcRdDriver
        (e.g. ``_job_complete``, ``_current_layer_mode``). Only called for
        attributes missing from the driver's own namespace.
        """
        gluescript = self.__dict__.get("_gluescript")
        if gluescript is not None:
            return getattr(gluescript, name)
        raise AttributeError(
            f"{type(self).__name__!r} object has no attribute {name!r}"
        )

    def _require_open(self) -> None:
        """Raise once the driver is closed, so buffered calls fail fast."""
        if self._closed:
            raise RuntimeError("driver closed")

    def _assert_job_not_running(self) -> None:
        """Raise JobRunningError while the server-side job is running."""
        if self._job_running():
            allowed = ", ".join(sorted(GlueScript.JOB_CONTROL_COMMANDS))
            raise JobRunningError(
                f"Cannot run gluescript command while a job is running. "
                f"Only job-control commands are allowed: {allowed}"
            )

    # ------------------------------------------------------------------ #
    #  Internal helpers
    # ------------------------------------------------------------------ #

    def _flush(self, require_complete: bool) -> None:
        """Stage the buffered transcript and verify server parity by signature.

        Sends only the delta — the transcript lines appended since the
        last flush — to ``stage_gluescript_delta()``, which replays the
        suffix onto the server's existing state without reset. Falls back
        to a full ``stage_gluescript()`` re-stage when the server lacks
        the delta method (``AttributeError``, older server) or the delta
        guard rejects the suffix (``GlueScriptDeltaMismatchError``,
        contiguity broken); the fallback re-baselines ``_flushed_count``
        on success. Compares the server's SHA-256 signature with a
        locally computed one; only when the signatures differ is the
        server transcript read back via ``get_gluescript()`` to locate
        the drift; any difference raises a descriptive ``RuntimeError``.

        Args:
            require_complete: Passed through to the staging call.

        Returns:
            None: The staged rpascript is available via the server's
            ``get_rpascript()`` getter; the staged gluescript via
            ``get_gluescript()``.

        Raises:
            RuntimeError: If the server transcript drifts from the local
                one, or the replayed delta fails validation.
        """
        delta = self._gluescript.gluescript[self._flushed_count:]
        try:
            server_sig = self._svc.stage_gluescript_delta(
                self._flushed_count, delta, require_complete=require_complete
            )
        except AttributeError:
            # Old server without the delta method — full-stage fallback.
            server_sig = self._svc.stage_gluescript(
                list(self._gluescript.gluescript), require_complete=require_complete
            )
        except GlueScriptDeltaMismatchError:
            # Contiguity broken (e.g. mid-job driver recreation, external
            # stage_gluescript call, sync) — full re-stage re-baselines.
            server_sig = self._svc.stage_gluescript(
                list(self._gluescript.gluescript), require_complete=require_complete
            )
        local_sig = gluescript_signature(self._gluescript.gluescript)
        if server_sig == local_sig:
            self._flushed_count = len(self._gluescript.gluescript)
            return
        server_gs = list(self._svc.get_gluescript())
        if server_gs != self._gluescript.gluescript:
            for index, (client_line, server_line) in enumerate(
                zip(self._gluescript.gluescript, server_gs)
            ):
                if client_line != server_line:
                    raise RuntimeError(
                        f"Client/server transcript drift at index {index}: "
                        f"client {client_line!r} != server {server_line!r}"
                    )
            raise RuntimeError(
                f"Client/server transcript drift: client has "
                f"{len(self._gluescript.gluescript)} lines but server has "
                f"{len(server_gs)} lines"
            )
        # Signatures disagreed but the read-back transcript equals the
        # local one (non-conforming server, e.g. an old bool-returning
        # one) — the server state is provably in sync, so re-baseline
        # here instead of falling through with a stale count.
        self._flushed_count = len(self._gluescript.gluescript)

    def sync(self) -> None:
        """Re-baseline local state from the server's last-flushed state.

        Re-baselines the transcript, ``_flushed_count``,
        ``_current_layer_mode``, ``_current_layer_overscan`` and
        ``_job_complete`` from server state. The layer mode and effective
        overscan are derived by replaying the transcript's
        ``declare_layer``/``set_mode``/``set_overscan`` lines through the
        same argument parser the driver uses (``_parse_gluescript_line``),
        applying exactly the state transitions the authoring methods
        perform (mode override resolution on declare_layer, change-gated
        overscan forcing on set_mode, verbatim overscan on set_overscan).
        ``_job_declared`` is NOT refreshed because it cannot be reliably
        derived from the server transcript (and the buffered value is
        client-authoritative for unflushed state).
        """
        self._gluescript.gluescript = list(self._svc.get_gluescript())
        self._flushed_count = len(self._gluescript.gluescript)
        mode = "VECTOR"
        overscan = "NONE"
        # The transcript is canonical positional: authoring methods emit
        # repr()-based positional calls, optionally wrapped across multiple
        # physical lines (see GlueScript._format_gluescript_call), and the
        # server transcript is rebuilt canonically by ``_replay_lines``.
        # Join continuation lines first so a wrapped declare_layer/set_mode/
        # set_overscan is parsed as one logical command. kwargs are
        # therefore intentionally ignored and ``len(args) >= 4`` is safe.
        for line in _join_continuation_lines(self._gluescript.gluescript):
            try:
                name, args, _kwargs = self._gluescript._parse_gluescript_line(line)
            except (ValueError, SyntaxError):
                continue
            if name == "declare_layer" and len(args) >= 4:
                mode = args[2]
                requested = args[3]
                overscan = self._gluescript._layer_modes[mode] or requested
            elif name == "set_mode" and len(args) >= 1:
                if args[0] != mode:
                    mode = args[0]
                    ovr = self._gluescript._layer_modes[args[0]]
                    if ovr and overscan != ovr:
                        overscan = ovr
            elif name == "set_overscan" and len(args) >= 1:
                if args[0] != overscan:
                    overscan = args[0]
        self._gluescript._current_layer_mode = mode
        self._gluescript._current_layer_overscan = overscan
        self._gluescript._job_complete = bool(self._svc.job_complete())

    def _on_status_event_for_cache(self, event: object, seq: int) -> None:
        """Update the job-running cache from status events.

        Staleness guard: rpyc may dispatch callbacks out of order, so an
        event whose sequence number is not newer than the last one applied
        (out-of-order arrival or duplicate) is skipped — the cache must
        never roll backwards on stale data.
        """
        if seq <= self._last_status_seq:
            return  # Stale or duplicate arrival — a newer event already applied
        self._last_status_seq = seq
        if isinstance(event, dict):
            if "MACHINE_STATUS_JOB_RUNNING" in event:
                self._job_running_cache = bool(
                    event["MACHINE_STATUS_JOB_RUNNING"]
                )
        elif event in ("DISCONNECTED", "TERMINATED"):
            self._job_running_cache = False
            self._job_running_cache_registered = False

    def _job_running(self) -> bool:
        """Return the cached job-running state from status events."""
        if not self._job_running_cache_registered:
            try:
                # Reset the staleness guard on (re-)registration: a recreated
                # server-side driver restarts its sequence counter, so an old
                # high-water mark would skip every fresh event.
                self._last_status_seq = -1
                self._svc.register_status_listener(
                    self._on_status_event_for_cache
                )
                self._job_running_cache_registered = True
            except RuntimeError:
                pass  # Server driver not ready — retry on next call
        return self._job_running_cache

    # ------------------------------------------------------------------ #
    #  Job authoring — forwarded, mirrored into the local transcript
    # ------------------------------------------------------------------ #

    def new_gluescript(self) -> None:
        """Reset all script data for a new job (forwarded immediately).

        Resets the local GlueScript mirror via ``self._gluescript`` (which
        clears the transcript, ``_job_declared`` and ``_job_complete``),
        re-zeros ``_flushed_count``, then forwards the reset to the server
        so its transcript length returns to 0 (matching ``_flushed_count``).
        Note the failure ordering: the local reset happens BEFORE the
        forwarded server reset, so a server-side failure leaves the local
        state already cleared (the previous job's lines are gone).
        """
        self._gluescript.new_gluescript()
        self._flushed_count = 0
        self._svc.new_gluescript()

    def declare_job(
        self,
        label: str,
        ref_point: str = "MACHINE",
        abs_xy: list[float] | None = None,
        columns: int = 1,
        rows: int = 1,
        xstep: float = 0.0,
        ystep: float = 0.0,
    ) -> None:
        """Declare a new job (mirrored; server reset at the boundary).

        The composed GlueScript's ``declare_job()`` resets the local mirror
        internally (via ``new_gluescript()``), so this override forwards the
        reset to the server and re-zeros ``_flushed_count`` first — via the
        overridden ``new_gluescript()``, which also resets the local mirror —
        then mirrors the declare_job header into the local transcript.
        """
        self._require_open()
        self._assert_job_not_running()
        self.new_gluescript()
        self._gluescript.declare_job(
            label, ref_point, abs_xy, columns, rows, xstep, ystep
        )

    def comment(self, comments: list[str]) -> None:
        """Append comment lines (mirrored; forwarded only after end_job).

        Before ``end_job()`` the line is mirrored into the local
        transcript (via the base method) and reaches the server with the
        next boundary flush. After ``end_job()`` no flush boundary exists,
        so the epilogue is forwarded immediately — the only way
        post-``end_job`` lines reach the server.

        An empty list is a no-op, mirroring the driver.
        """
        if not comments:
            return
        self._require_open()
        if self._gluescript._job_complete:
            self._svc.comment(comments)
        self._gluescript.comment(comments)

    def inline(self, commands: list[str]) -> None:
        """Append raw rpascript commands (mirrored; forwarded after end_job).

        Before ``end_job()`` each command is mirrored into the local
        transcript (via the base method) and replayed on the server with
        the next boundary flush. After ``end_job()`` no flush boundary
        exists, so the epilogue is forwarded immediately — the only way
        post-``end_job`` lines reach the server.

        An empty list is a no-op, mirroring the driver.
        """
        if not commands:
            return
        self._require_open()
        if self._gluescript._job_complete:
            self._svc.inline(commands)
        self._gluescript.inline(commands)

    def declare_layer(
        self,
        label: str,
        color: str,
        mode: str = "VECTOR",
        overscan: str = "NONE",
        speed: float = 100.0,
        frequency: float = 20.0,
        min_power_1: float = 8.0,
        max_power_1: float = 70.0,
    ) -> None:
        """Declare a new layer (mirrored; applied at the boundary flush).

        Delegates to the base method, which validates mode/overscan and
        the power range at call time (``ValueError``), sets
        ``_current_layer_mode``, mirrors the line into the local
        transcript, then fires ``_on_action_boundary()`` — which flushes
        the accumulated delta with ``require_complete=False`` (the job may
        still be in progress).

        Raises:
            RuntimeError: If declare_layer() is called after end_job().
            ValueError: If mode or overscan is invalid, or min_power_1 < 8.
        """
        self._require_open()
        if self._gluescript._job_complete:
            raise RuntimeError("declare_layer() called after end_job()")
        self._gluescript.declare_layer(
            label, color, mode, overscan, speed, frequency,
            min_power_1, max_power_1,
        )

    # ------------------------------------------------------------------ #
    #  Forwarded only — the driver appends no gluescript line
    # ------------------------------------------------------------------ #

    def add_layer_action(self, layer: int, lines: list[str]) -> None:
        """Add raw rpascript lines to a layer action list (forwarded only)."""
        self._svc.add_layer_action(layer, lines)

    def update_position(
        self,
        x: float | None = None,
        y: float | None = None,
        z: float | None = None,
        u: float | None = None,
    ) -> None:
        """Sync tracked position from controller replies (forwarded only)."""
        self._svc.update_position(x, y, z, u)

    # ------------------------------------------------------------------ #
    #  Buffered layer actions — flushed at declare_layer/end_job
    #
    #  The move/cut methods (move_xy_to/x_to/y_to, cut_xy_to/x_to/y_to),
    #  power, air_assist_on/off, cut_speed, move_speed, frequency, pwm and
    #  select_laser are INHERITED from GlueScript: they append the plain
    #  absolute-form transcript line via the ``gluescript`` property (the
    #  client mirror) and are flushed at the next boundary. The z/u stubs
    #  (move_z_to/move_u_to/cut_z_to/cut_u_to) inherit NotImplementedError.
    # ------------------------------------------------------------------ #

    def power_range(
        self, min_power: float | None = None, max_power: float | None = None
    ) -> None:
        """Buffer a min/max power ramp range (flushed at next boundary).

        Delegates to the base method, which validates at call time
        (``ValueError`` for no declared layer; min > max or min below the
        power floor emit ``# warning:`` comments; a warning for max > 70%)
        and mirrors the line into the local transcript, preserving ``None``
        defaults verbatim (the server resolves them from the layer's
        declared powers when the delta is staged).

        The base method now SAVES the settings (with a dirty flag) instead
        of emitting rpascript: the server emits them at the next ``cut_*``
        action (flush-at-cut), immediately before the ``CUT_*`` line.
        Pending settings with no following cut are dropped
        (``declare_layer()`` boundary or end-of-job). Note the
        ``cut_speed()`` asymmetry: it inherits the same save-and-dirty
        model but has no flush boundary after ``end_job()``, so a
        post-``end_job`` ``cut_speed()`` silently sets ``_speed_dirty``
        with no cut left to flush it — inherited behavior, unchanged.

        Raises:
            RuntimeError: If the job is complete — after end_job() no
                flush boundary remains, so fail fast instead of silently
                dropping the action.
            ValueError: If no layer is declared. When power scaling is
                enabled, a corrupted ``max_cut_speed`` (non-finite or
                <= 0, e.g. via direct attribute assignment) raises
                ValueError("max_cut_speed must be > 0") at the flush —
                i.e. at the next ``cut_*`` action, only when a cut follows.
        """
        # Deliberate fail-fast asymmetry: the sibling buffered actions
        # (move_xy_to / cut_xy_to / air_assist_on) silently buffer forever
        # after end_job() with no flush boundary left to deliver them.
        # power_range() guards _job_complete so a post-end_job call cannot
        # be dropped silently — do not "fix" this by removing the guard.
        self._require_open()
        if self._gluescript._job_complete:
            raise RuntimeError(
                "power_range() called after end_job() — no flush boundary "
                "remains to stage it"
            )
        self._gluescript.power_range(min_power, max_power)

    def set_mode(self, mode: str) -> None:
        """Buffer a layer mode switch (flushed at next boundary).

        Delegates to the base method, which validates at call time
        (``ValueError`` for no declared layer or invalid mode) and mirrors
        the line into the local transcript. The rpascript is change-gated:
        only an actual mode change (with overscan forcing) reaches the
        server.

        Raises:
            RuntimeError: If the job is complete — after end_job() no
                flush boundary remains, so fail fast instead of silently
                dropping the action.
            ValueError: If no layer is declared or the mode is invalid.
        """
        self._require_open()
        if self._gluescript._job_complete:
            raise RuntimeError(
                "set_mode() called after end_job() — no flush boundary "
                "remains to stage it"
            )
        self._gluescript.set_mode(mode)

    def set_overscan(self, overscan: str) -> None:
        """Buffer an overscan mode change (flushed at next boundary).

        Delegates to the base method, which validates at call time
        (``ValueError`` for no declared layer or invalid overscan) and
        mirrors the line into the local transcript. The rpascript is
        change-gated: only an actual overscan change reaches the server.

        Raises:
            RuntimeError: If the job is complete — after end_job() no
                flush boundary remains, so fail fast instead of silently
                dropping the action.
            ValueError: If no layer is declared or the overscan mode is
                invalid.
        """
        self._require_open()
        if self._gluescript._job_complete:
            raise RuntimeError(
                "set_overscan() called after end_job() — no flush boundary "
                "remains to stage it"
            )
        self._gluescript.set_overscan(overscan)

    # ------------------------------------------------------------------ #
    #  Staging passthrough and getters — last-flushed server state only
    # ------------------------------------------------------------------ #

    def stage_gluescript(
        self,
        gluescript: list[str] | None = None,
        require_complete: bool = True,
    ) -> str:
        """Public passthrough to the server's stage_gluescript().

        Forwarded unchanged (including ``gluescript=None``); no local flush
        and no drift check.

        Returns:
            str: The SHA-256 signature (hex) of the staged gluescript
                transcript, as returned by the server.
        """
        self._assert_job_not_running()
        return self._svc.stage_gluescript(gluescript, require_complete)

    def stage_gluescript_delta(
        self,
        flushed_count: int,
        delta_lines: list[str],
        require_complete: bool = True,
    ) -> str:
        """Forward a delta-stage to the server's stage_gluescript_delta().

        Mirrors the direct driver's ``stage_gluescript_delta()``; the
        client's internal ``_flush()`` is the usual caller.

        Returns:
            str: The SHA-256 signature (hex) of the staged gluescript
                transcript, as returned by the server.
        """
        self._assert_job_not_running()
        return self._svc.stage_gluescript_delta(
            flushed_count, delta_lines, require_complete=require_complete
        )

    def get_gluescript(self) -> list[str]:
        """Return the server's gluescript transcript (last-flushed state).

        Unlike the ``gluescript`` property (which is the client's live
        local transcript), this method returns the server's last-flushed
        snapshot. Mirrors the direct driver's ``gluescript`` attribute.
        """
        return list(self._svc.get_gluescript())

    def get_rpascript(self) -> list[str]:
        """Return the server's assembled rpascript (last-flushed state).

        Method alias for the ``rpascript`` property; both return the
        server's last-flushed snapshot. Mirrors the direct driver's
        ``rpascript`` attribute.
        """
        return list(self._svc.get_rpascript())

    @property
    def gluescript(self) -> list[str]:
        """The client's live local gluescript transcript.

        Returns the composed GlueScript instance's transcript — the buffered
        transcript including unflushed lines — consistent with the direct
        driver's live list. Raises ``RuntimeError("driver closed")`` once
        the driver is closed. The setter forwards to the composed instance
        (external callers may replace the transcript directly).
        """
        if self._closed:
            raise RuntimeError("driver closed")
        return self._gluescript.gluescript

    @gluescript.setter
    def gluescript(self, value: list[str]) -> None:
        self._gluescript.gluescript = value

    @property
    def rpascript(self) -> list[str]:
        """Server-side assembled rpascript (last-flushed state).

        Returns a snapshot of the server's assembled rpascript.
        """
        return list(self._svc.get_rpascript())

    @property
    def machine_status(self) -> dict[int, Any]:
        """Server-side decoded machine-status dict (read-only snapshot).

        Returns a local dict copy so the netref never leaks to callers.
        Mirrors the direct driver's ``machine_status`` attribute.
        """
        return obtain(self._svc.machine_status())

    @property
    def current_status(self) -> dict[str, Any]:
        """Server-side most-recent replies for all tracked status fields.

        Returns a local dict copy so the netref never leaks to callers.
        Mirrors the direct driver's ``current_status`` attribute.
        """
        return obtain(self._svc.current_status())

    @property
    def is_connected(self) -> bool:
        """True when the server-side session is connected.

        Reads False once the driver is closed, without hitting the
        closed sentinel. Mirrors the direct driver's ``is_connected``
        attribute.
        """
        if self._closed:
            return False
        return bool(self._svc.is_connected())

    def get_version(self) -> str:
        """Return the ruida-pa version of the server process.

        Forwarded passthrough to the server's ``get_version()``. An app
        adapter compares this with its own local
        ``rpalib.version.__version__`` (or reads ``version_mismatch``)
        to detect a client/server version mismatch.
        """
        return str(self._svc.get_version())

    @property
    def version_mismatch(self) -> bool:
        """True when the server's ruida-pa version differs from this client's.

        Convenience wrapper around ``get_version()`` and this process's
        ``rpalib.version.__version__``. Reads False once the driver is
        closed, without hitting the closed sentinel.
        """
        if self._closed:
            return False
        return self.get_version() != __version__

    # ------------------------------------------------------------------ #
    #  Lifecycle and execution — forwarded passthroughs
    # ------------------------------------------------------------------ #

    def connect(
        self,
        network_host: str | None = None,
        usb_device: str | None = None,
        magic: int | None = None,
        protocol: str | None = None,
        udp_host: str | None = None,
    ) -> bool:
        """Connect the server-side driver/session. Mirrors RdDriver.connect()."""
        return bool(
            self._svc.connect(
                network_host=_resolve_network_host(network_host, udp_host),
                usb_device=usb_device,
                magic=magic,
                protocol=protocol,
            )
        )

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
            "RpcRdDriver.start() is deprecated; use connect()",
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
        """Disconnect the server-side session. Mirrors RdDriver.disconnect()."""
        self._svc.disconnect()

    def stop(self) -> None:
        """Deprecated alias for :meth:`disconnect`. Will be removed in a future release.

        Emits a ``DeprecationWarning`` and delegates to :meth:`disconnect`.
        """
        warnings.warn(
            "RpcRdDriver.stop() is deprecated; use disconnect()",
            DeprecationWarning,
            stacklevel=2,
        )
        self.disconnect()

    def run(self, script: list[str], auto_checksum: bool = False) -> None:
        """Queue an rpascript script on the server-side driver."""
        self._assert_job_not_running()
        self._svc.run(script, auto_checksum=auto_checksum)

    def run_job(
        self, job: list[str] | None = None, auto_checksum: bool = False
    ) -> None:
        """Run a job on the server, composing head + job + tail."""
        self._assert_job_not_running()
        self._svc.run_job(job, auto_checksum=auto_checksum)

    def set_head_script(self, script: list[str]) -> None:
        """Set the server-side head script. Mirrors RdDriver."""
        self._svc.set_head_script(script)

    def get_head_script(self) -> list[str]:
        """Return the server-side head script. Mirrors RdDriver."""
        return list(self._svc.get_head_script())

    def set_tail_script(self, script: list[str]) -> None:
        """Set the server-side tail script. Mirrors RdDriver."""
        self._svc.set_tail_script(script)

    def get_tail_script(self) -> list[str]:
        """Return the server-side tail script. Mirrors RdDriver."""
        return list(self._svc.get_tail_script())

    # ------------------------------------------------------------------ #
    #  Listeners, cancel, protect — forwarded passthroughs
    # ------------------------------------------------------------------ #

    def register_status_listener(self, listener: Callable) -> None:
        """Register a status listener on the server-side driver.

        The user callback is wrapped in a ``SequencedDispatcher`` that
        travels to the server as the netref callback; events arrive as
        ``(payload, seq)`` and are delivered to *listener* in strict
        sequence order despite rpyc's unordered asynchronous dispatch.
        Gaps (lost events) are skipped past per the dispatcher's gap policy
        and logged as a warning through this module's logger.

        The pair ``(listener, dispatcher)`` is tracked so
        ``unregister_status_listener`` can forward the identical dispatcher
        instance back to the server (netref equality requires it).
        """
        dispatcher = SequencedDispatcher(
            listener, on_gap=_make_gap_logger("status")
        )
        self._svc.register_status_listener(dispatcher)
        self._status_dispatchers.append((listener, dispatcher))

    def unregister_status_listener(self, listener: Callable) -> None:
        """Remove a previously registered status listener.

        Maps the user callback back to the dispatcher instance registered
        for it (first match wins, mirroring the server's pair-removal
        semantics) and forwards that identical instance over RPC. A silent
        no-op when the callback was never registered through this driver —
        only dispatchers travel to the server, so a raw callback could not
        match anything there anyway.
        """
        for index, (registered_cb, dispatcher) in enumerate(
            self._status_dispatchers
        ):
            if registered_cb == listener:
                del self._status_dispatchers[index]
                self._svc.unregister_status_listener(dispatcher)
                return

    def register_error_listener(self, listener: Callable) -> None:
        """Register an error listener on the server-side driver.

        Wraps *listener* in a ``SequencedDispatcher`` (see
        :meth:`register_status_listener` for the ordering and gap semantics);
        errors arrive as ``(message, seq)``.
        """
        dispatcher = SequencedDispatcher(
            listener, on_gap=_make_gap_logger("error")
        )
        self._svc.register_error_listener(dispatcher)
        self._error_dispatchers.append((listener, dispatcher))

    def unregister_error_listener(self, listener: Callable) -> None:
        """Remove a previously registered error listener.

        Maps the user callback back to its dispatcher (first match wins) and
        forwards the identical instance; silent no-op when unregistered here.
        """
        for index, (registered_cb, dispatcher) in enumerate(
            self._error_dispatchers
        ):
            if registered_cb == listener:
                del self._error_dispatchers[index]
                self._svc.unregister_error_listener(dispatcher)
                return

    def register_reply_listener(self, listener: Callable) -> None:
        """Register a raw-reply listener on the server-side driver.

        Wraps *listener* in a ``SequencedDispatcher`` (see
        :meth:`register_status_listener` for the ordering and gap semantics);
        replies arrive as ``(replies, seq)`` where ``replies`` is a tuple of
        formatted strings (brine-dumpable form chosen by the server).
        """
        dispatcher = SequencedDispatcher(
            listener, on_gap=_make_gap_logger("reply")
        )
        self._svc.register_reply_listener(dispatcher)
        self._reply_dispatchers.append((listener, dispatcher))

    def unregister_reply_listener(self, listener: Callable) -> None:
        """Remove a previously registered reply listener.

        Maps the user callback back to its dispatcher (first match wins) and
        forwards the identical instance; silent no-op when unregistered here.
        """
        for index, (registered_cb, dispatcher) in enumerate(
            self._reply_dispatchers
        ):
            if registered_cb == listener:
                del self._reply_dispatchers[index]
                self._svc.unregister_reply_listener(dispatcher)
                return

    def cancel_script(self) -> None:
        """Cancel queued scripts on the server-side driver.

        Mirrors RdDriver.cancel_script().
        """
        self._svc.cancel_script()

    def set_protect(self, enabled: bool) -> None:
        """Enable or disable protect mode on the server-side driver.

        Mirrors RdDriver.set_protect().
        """
        self._svc.set_protect(enabled)

    @property
    def protect_enabled(self) -> bool:
        """True when protect mode is active on the server-side driver.

        Mirrors the direct driver's ``protect_enabled`` attribute.
        """
        return bool(self._svc.protect_enabled())

    def set_max_cut_speed(self, speed: float) -> None:
        """Set the GlueScript max cut speed (mm/s) on the server-side driver.

        Forwarded only — the server is authoritative for effective-min
        power scaling configuration.
        """
        self._svc.set_max_cut_speed(speed)

    def set_power_floor(self, floor: float) -> None:
        """Set the GlueScript power floor (%) on the server-side driver.

        Forwarded only — the server is authoritative for effective-min
        power scaling configuration.
        """
        self._svc.set_power_floor(floor)

    def set_power_scaling_enabled(self, enabled: bool) -> None:
        """Enable or disable GlueScript effective-min power scaling
        (mirrored; forwarded after end_job).

        The base method records the toggle as a transcript line (the
        coerced ``bool``), so a persisted ``.cglu`` replays it and the
        flag is restored on re-stage. Before ``end_job()`` the line is
        mirrored into the local transcript (via the base method) and
        reaches the server with the next boundary flush. After
        ``end_job()`` no flush boundary exists, so the toggle is
        forwarded immediately — the only way a post-``end_job`` line
        reaches the server.

        The flag is per-instance config; the server remains authoritative
        for the live backend (``power_scale_config`` reads server state).
        Unlike other authoring commands this is exempt from the
        job-running guard: it may be toggled while a job runs.
        """
        self._require_open()
        if self._gluescript._job_complete:
            self._svc.set_power_scaling_enabled(enabled)
        self._gluescript.set_power_scaling_enabled(enabled)

    @property
    def power_scale_config(self) -> dict[str, Any]:
        """Return the server-side GlueScript power scaling configuration.

        Mirrors the direct driver's ``max_cut_speed``/``power_floor``/
        ``power_scaling_enabled`` attributes. The client keeps no local
        mirror — the server is authoritative. Uses ``obtain`` to
        recursively materialize the server-side netref dict locally.
        """
        return obtain(self._svc.power_scale_config())

    # ------------------------------------------------------------------ #
    #  GlueScript hooks — batching boundary
    # ------------------------------------------------------------------ #

    def _on_action_boundary(self) -> None:
        """Flush the buffered transcript at a declare_layer/end_job boundary.

        Wired onto the composed GlueScript instance's ``_on_action_boundary``
        hook, so the base ``declare_layer()`` and ``end_job()`` call it at
        the end of each. ``end_job()`` sets ``_job_complete`` True BEFORE
        this callback, so ``require_complete`` is True on the final flush
        and False on each layer boundary.
        """
        self._flush(require_complete=self._gluescript._job_complete)

    # ------------------------------------------------------------------ #
    #  Live-only commands — jogs, homing, job control, config setters (forwarded)
    # ------------------------------------------------------------------ #

    def jog_set_xy_speed(self, speed: float) -> None:
        """Set XY jog speed in mm/s (forwarded immediately)."""
        self._svc.jog_set_xy_speed(speed)

    def jog_set_z_speed(self, speed: float) -> None:
        """Set Z jog speed in mm/s (forwarded immediately)."""
        self._svc.jog_set_z_speed(speed)

    def jog_set_u_speed(self, speed: float) -> None:
        """Set U jog speed in mm/s (forwarded immediately)."""
        self._svc.jog_set_u_speed(speed)

    def jog_set_xy_rel(self, delta: float) -> None:
        """Set relative XY jog distance in mm (forwarded immediately)."""
        self._svc.jog_set_xy_rel(delta)

    def jog_set_z_rel(self, delta: float) -> None:
        """Set relative Z jog distance in mm (forwarded immediately)."""
        self._svc.jog_set_z_rel(delta)

    def jog_set_u_rel(self, delta: float) -> None:
        """Set relative U jog distance in mm (forwarded immediately)."""
        self._svc.jog_set_u_rel(delta)

    def jog_xy_to(self, x: float, y: float) -> list[str] | None:
        """Jog XY to absolute coordinates (forwarded immediately)."""
        return self._svc.jog_xy_to(x, y)

    def jog_x_to(self, x: float) -> list[str] | None:
        """Jog X to absolute coordinate (forwarded immediately)."""
        return self._svc.jog_x_to(x)

    def jog_y_to(self, y: float) -> list[str] | None:
        """Jog Y to absolute coordinate (forwarded immediately)."""
        return self._svc.jog_y_to(y)

    def jog_z_to(self, z: float) -> list[str] | None:
        """Jog Z to absolute coordinate (forwarded immediately)."""
        return self._svc.jog_z_to(z)

    def jog_u_to(self, u: float) -> list[str] | None:
        """Jog U to absolute coordinate (forwarded immediately)."""
        return self._svc.jog_u_to(u)

    def jog_xy_rel(
        self, x: float | None = None, y: float | None = None
    ) -> list[str] | None:
        """Jog XY relative to the current position (forwarded immediately)."""
        return self._svc.jog_xy_rel(x, y)

    def jog_x_rel(self, x: float | None = None) -> list[str] | None:
        """Jog X relative to the current position (forwarded immediately)."""
        return self._svc.jog_x_rel(x)

    def jog_y_rel(self, y: float | None = None) -> list[str] | None:
        """Jog Y relative to the current position (forwarded immediately)."""
        return self._svc.jog_y_rel(y)

    def jog_z_rel(self, z: float | None = None) -> list[str] | None:
        """Jog Z relative to the current position (forwarded immediately)."""
        return self._svc.jog_z_rel(z)

    def jog_u_rel(self, u: float | None = None) -> list[str] | None:
        """Jog U relative to the current position (forwarded immediately)."""
        return self._svc.jog_u_rel(u)

    def home(self) -> list[str] | None:
        """Jog X and Y axes to the origin reference (forwarded immediately)."""
        return self._svc.home()

    def home_z(self) -> list[str] | None:
        """Home Z axis (forwarded immediately)."""
        return self._svc.home_z()

    def focus_z(self) -> list[str] | None:
        """Auto-focus Z with the focus probe (forwarded immediately)."""
        return self._svc.focus_z()

    def home_u(self) -> list[str] | None:
        """Home U axis / rotary (forwarded immediately)."""
        return self._svc.home_u()

    def pause(self) -> list[str] | None:
        """Pause the current job (forwarded immediately)."""
        return self._svc.pause()

    def resume(self) -> list[str] | None:
        """Resume the current job (forwarded immediately)."""
        return self._svc.resume()

    def stop_job(self) -> list[str] | None:
        """Stop the current job (forwarded immediately)."""
        return self._svc.stop_job()

    def reset(self) -> list[str] | None:
        """Reset the controller (forwarded immediately)."""
        return self._svc.reset()

    # ------------------------------------------------------------------ #
    #  Format utilities — forwarded passthroughs
    # ------------------------------------------------------------------ #

    def format_reply_value(
        self, address: int, raw_reply: bytearray
    ) -> tuple[str | None, str]:
        """Decode a reply bytearray into (mnemonic, formatted_value).

        Mirrors RdDriver.format_reply_value().
        """
        return self._svc.format_reply_value(address, raw_reply)

    def format_reply(self, reply: bytearray) -> str:
        """Format a GET_SETTING reply bytearray as a readable string.

        Mirrors RdDriver.format_reply().
        """
        return self._svc.format_reply(reply)

    def format_reply_list(self, replies: list[bytearray]) -> list[str]:
        """Format a list of reply bytearrays into readable strings.

        Mirrors RdDriver.format_reply_list().
        """
        return self._svc.format_reply_list(replies)

    def decode_status_value(self, address: int, raw_reply: bytearray) -> Any:
        """Decode a reply into its typed value (RdDecoder.value).

        Mirrors RdDriver.decode_status_value().
        """
        return self._svc.decode_status_value(address, raw_reply)


# ---- GlueScript composition delegation ---------------------------------- #
#
# RpcRdDriver composes a GlueScript instance (the client-side transcript
# mirror) rather than inheriting from it. The buffered authoring methods that
# were previously inherited are now delegating stubs that (1) fail fast on a
# closed driver, (2) apply the job-running guard, and (3) forward to
# ``self._gluescript``. The z/u move/cut stubs raise NotImplementedError via
# the delegated GlueScript methods, matching the inherited behavior.

_RPC_BUFFERED_DELEGATES: tuple[str, ...] = (
    "end_job",
    "move_xy_to",
    "move_x_to",
    "move_y_to",
    "move_z_to",
    "move_u_to",
    "cut_xy_to",
    "cut_x_to",
    "cut_y_to",
    "cut_z_to",
    "cut_u_to",
    "power",
    "scan_rows",
    "air_assist_on",
    "air_assist_off",
    "cut_speed",
    "move_speed",
    "frequency",
    "pwm",
    "select_laser",
    "pierce",
    "add_delay",
    "laser_on_delay",
    "laser_off_delay",
)


def _make_rpc_delegate(name: str) -> Callable:
    """Build a delegating method that forwards to the composed instance."""
    guarded = name in GlueScript._GUARDED_COMMANDS

    def delegate(self: "RpcRdDriver", *args: Any, **kwargs: Any) -> Any:
        self._require_open()
        if guarded:
            self._assert_job_not_running()
        return getattr(self._gluescript, name)(*args, **kwargs)

    delegate.__name__ = name
    delegate.__qualname__ = f"RpcRdDriver.{name}"
    delegate.__doc__ = (
        f"Composition delegate — forwards to ``GlueScript.{name}()``."
    )
    return delegate


for _name in _RPC_BUFFERED_DELEGATES:
    setattr(RpcRdDriver, _name, _make_rpc_delegate(_name))

del _name
