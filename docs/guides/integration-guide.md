# Integration Guide

**Application:** `rpa` / `rpa-script`
**Source:** `ruida_pa/ruidadriver/ruida_driver.py` (RdDriver),
`ruida_pa/rpascript/gluescript.py` (GlueScript),
`ruida_pa/rpalib/rpyc_client.py` (RpcRdDriver)
**Audience:** Application adapters for applications EXTERNAL to this project
**Status:** As-built (describes current implementation)

---

## 1. Introduction

This guide targets application adapter developers — engineers building
applications external to this project that control Ruida laser controllers
programmatically through the RdDriver API, either directly or over RPyC.

| Audience | Path | Section |
|----------|------|---------|
| Application adapter developers | Direct RdDriver + GlueScript API | §2 |
| Application adapter developers | Remote control via RPC (`RpcRdDriver`) | §3 |
| Application adapter developers | Switching between direct and RPC | §4 |

Application adapters should build laser jobs with the high-level GlueScript API
(`declare_job`/`declare_layer`/move/cut/`stage_gluescript`) rather than hand-writing
low-level `rpascript`. GlueScript simultaneously generates a high-level transcript
(persisted to `.cglu` files) and the low-level `rpascript` that the controller executes.

### Prerequisites

- Python 3.10+
- Basic familiarity with the GlueScript API (see [GlueScript Guide](gluescript-guide.md)) and the underlying low-level rpascript format (see [rpascript Guide](rpascript-guide.md))
- A Ruida controller on the local network (UDP) or connected via USB serial

### Companion Documents

| Document | What It Covers |
|----------|----------------|
| [RdDriver Interface](../api/RdDriver-interface.md) | Full API reference for the RdDriver class |
| [GlueScript Guide](gluescript-guide.md) | High-level job scripting API — build jobs with declare_job/declare_layer/move/cut/stage_gluescript, .cglu persistence |
| [rpascript Guide](rpascript-guide.md) | Low-level script format, command reference, flow-control directives (the substrate GlueScript generates) |
| [TUI User Guide](tui-guide.md) | TUI usage (provides the RPC server) |

---

## 2. Direct RdDriver Integration

Jobs are assembled with the GlueScript API and staged to low-level rpascript for
execution. `run()` accepts rpascript lines directly for simple commands.

### 2.1 Minimal Integration

`RdDriver` composes a `GlueScript` instance (`self._gluescript = GlueScript()`),
so the full GlueScript API is part of the driver: `declare_job()`,
`declare_layer()`, `move_xy_to()`, `cut_xy_to()`, `end_job()`,
`stage_gluescript()`, and the jog/home commands are all directly callable as
exposed `RdDriver` methods. There is no separate `GlueScript` object to
construct — the `driver` instance holds both the scripting state (via its
composed `GlueScript`, holding the transcript lines and job/layer storage) and
the live connection.

```python
from ruida_pa.ruidadriver.ruida_driver import RdDriver

driver = RdDriver()
driver.register_status_listener(lambda e, seq: print(f"[STATUS] {e} (seq={seq})"))
driver.register_error_listener(lambda e, seq: print(f"[ERROR] {e} (seq={seq})"))

# Build a job — GlueScript methods, delegated by RdDriver and called
# directly on the driver instance.
driver.declare_job("Panel Cut", ref_point="MACHINE")

driver.declare_layer(
    "Engrave", "#000000",
    mode="VECTOR", speed=300.0,
    min_power_1=15.0, max_power_1=60.0
)

driver.move_xy_to(10.0, 10.0)
driver.cut_xy_to(210.0, 10.0)
driver.cut_xy_to(210.0, 110.0)
driver.cut_xy_to(10.0, 110.0)
driver.cut_xy_to(10.0, 10.0)

driver.end_job()

# Stage the job into low-level rpascript (assembled from job/layer storage)
driver.stage_gluescript()

if not driver.connect(network_host="192.168.1.100"):
    print("Connection will retry in background...")

# Compose head + job + tail and execute (no job argument — runs the
# rpascript most recently staged by stage_gluescript())
driver.run_job()
driver.disconnect()
```

**Note:** `run()` accepts raw rpascript lines for simple commands (e.g.
`GET_SETTING MEM_CARD_ID`) — see §2.4. Building jobs by hand-writing rpascript
is discouraged; use the GlueScript API instead.

### 2.2 Full Lifecycle

A driver instance must go through a strict lifecycle:

```
__init__() → connect() → [run() ... run()] → disconnect()
```

| Method | Signature | Returns | Description |
|--------|-----------|---------|-------------|
| `connect` | `(network_host=None, usb_device=None, magic=None, protocol=None, udp_host=None)` | `bool` | Create session, configure transport, open connection, start background runner. `True` if opened immediately, `False` if retry needed (retries in background). Reuses previous params when `None`. Idempotent on same params — no-op if already running. |
| `disconnect` | `()` | `None` | Stop runner thread (2s join timeout), disconnect session, fire `DISCONNECTED` to status listeners. Idempotent. Application listeners persist; connection params persist for next `connect()`. |

`start()` / `stop()` are deprecated aliases for `connect()` /
`disconnect()` and are scheduled for removal in a future release; they
emit a `DeprecationWarning`.

**`connect()` behavior notes:**
- If params are `None`, reuses values from the previous call.
- `network_host` is the network host (UDP or TCP). `udp_host` is a **deprecated
  alias** — passing it (without `network_host`) works but emits a
  `DeprecationWarning`; passing both raises `ValueError`.
- `magic` selects the transport swizzle magic (default `0x88`, see §2.10);
  `None` keeps the previous value.
- `protocol` selects the network protocol for `network_host`: `"udp"` (default)
  or `"tcp"` (`RdTransport.NETWORK_PROTOCOLS`) for controllers that take the
  Ruida command stream over TCP port 50200 (e.g. the RDC8445S); `None` keeps
  the previous value. An unsupported value raises `ValueError`.
- If a session exists with different params (different `network_host`/`usb_device`
  **or** `protocol`), calls `disconnect()` first, then creates a fresh session.
- If a session exists with the same params, returns `True` immediately (no-op).

**`disconnect()` behavior notes:**
- Sends a shutdown sentinel to the script queue, joins the runner thread with 2s timeout.
- Unregisters the session/transport listeners, disconnects the session, and fires a
  terminal `DISCONNECTED` to registered **status listeners**.
- Sets the internal session reference to `None`. Application listeners are NOT cleared —
  they persist on the driver and remain registered for the next `connect()` cycle.

### 2.3 Listener Registration

All three register methods are thread-safe and each has a matching
`unregister_*` method. Unregistering a listener that was never registered
is a silent no-op.

| Method                     | Callback Signature                                          | When Called                                                                                 |
| -------------------------- | ----------------------------------------------------------- | ------------------------------------------------------------------------------------------- |
| `register_status_listener` | `Callable[[RdStatusEvent \| StatusDict, int], None]`        | Session events (CONNECTED, DISCONNECTED) and machine status changes (position, status bits) |
| `register_error_listener`  | `Callable[[str, int], None]`                                | Script encoding/parsing/execution errors; VmRSS warnings                                    |
| `register_reply_listener`  | `Callable[[list[str], int], None]`                          | Formatted reply strings for non-handled GET_SETTING commands                                |

**Sequence numbers:** every callback receives a second argument, *seq* — a
monotonic per-kind sequence number stamped by the driver at emission time.
The status, error, and reply counters are independent of each other; each
counter starts at 0 and the first stamped event carries `1`. Gaps in an
observed stream (e.g. `2, 3, 6`) indicate dropped delivery — over RPC this
can happen when the server's callback queue overflows under backpressure.

**Ordering semantics:**
- **RPC mode (`RpcRdDriver`):** events are delivered to your callback in
  strict sequence order. The client wraps each registered callback in a
  built-in `SequencedDispatcher` that buffers out-of-order arrivals (rpyc
  dispatches callbacks concurrently) and flushes contiguous runs in order.
  See §3.5 for the gap policy and resync guidance.
- **Direct mode (`RdDriver`):** delivery across producer threads may
  interleave — each emission is stamped atomically, but two threads can
  reach your callback out of stamp order. Adapters that require strict
  ordering should wrap their callback with `SequencedDispatcher`:

```python
from ruida_pa.rpalib.sequenced_dispatch import SequencedDispatcher

def on_gap(missing: list[int]) -> None:
    # Events were abandoned after the gap policy expired — resync from
    # the driver's authoritative snapshot instead of trusting the stream.
    print(f"gap: skipped {missing}; resyncing")
    status = driver.current_status  # or machine_status / a fresh query

dispatcher = SequencedDispatcher(handle_event, on_gap=on_gap)
driver.register_status_listener(dispatcher)
# ... later, with the SAME callable object you registered:
driver.unregister_status_listener(dispatcher)
```

The dispatcher adopts the first sequence number it observes (it does not
assume streams start at 1), buffers up to `max_pending` payloads (default
256), and evicts a stalled gap after `gap_timeout` seconds per buffered
payload (default 5.0) — calling `on_gap` once per abandoned batch, then
continuing with the next contiguous run. Duplicate arrivals are dropped.

**Important threading rules:**
- Listener callbacks fire from **background threads** (runner thread or handshake thread). UI applications must use thread-safe dispatch (e.g., `call_from_thread()` in Textual, `invokeLater()` in Qt).
- All listener lists are copied under `RLock` before iteration. Each callback is individually guarded — one faulty callback cannot block other listeners.
- Listeners can be registered **before** `connect()` (directly on `RdDriver`, and via the TUI/RPC adapter which buffers registrations until a driver exists) and **persist across** `connect()`/`disconnect()` cycles. A newly registered status listener immediately receives the driver's current state: `TRANSPORT_*` + `CONNECTED` when connected, or `DISCONNECTED` when not. No past *event history* is replayed — only the current connection state. Replayed events carry sequence numbers like any other emission.

**UI-framework bridge pattern:**

```python
def on_status_event(self, event: RdStatusEvent | StatusDict, seq: int) -> None:
    self.call_from_thread(self._handle_status, event, seq)

def _handle_status(self, event, seq):
    # Runs on the asyncio thread — safe to update widgets
    self.status_log.write(f"[STATUS] {event} (seq={seq})")
```

### 2.4 Script Execution

| Method | Signature | Returns | Description |
|--------|-----------|---------|-------------|
| `run` | `(script: list[str], auto_checksum: bool = False)` | `None` | Queue low-level rpascript lines for background execution (as staged by GlueScript's `stage_gluescript()`, or hand-written for simple commands). Raises `RuntimeError` if runner not started. Empty scripts are silent no-op. |
| `cancel_script` | `()` | `None` | Clear all queued scripts and prevent current script from requeuing on disconnect. Thread-safe. |

After `stage_gluescript()` returns the SHA-256 signature of the staged
transcript, the staged rpascript is available
via `driver.rpascript` (or `get_rpascript()` over RPC).

### 2.5 Properties

| Property | Type | Description |
|----------|------|-------------|
| `is_connected` | `bool` | `True` if session exists AND controller is responding to pings. |
| `machine_status` | `dict[int, Any]` | Read-only snapshot of decoded memory values, keyed by memory address. Contains position coordinates, status bits, card ID, bed dimensions. |
| `current_status` | `StatusDict` | Read-only snapshot of the most recent controller replies for every tracked status field (see the API reference §5.2). Unlike the change-only `StatusDict` sent to status listeners, every tracked key holds its latest received value, refreshed on every reply. While connected it also carries a live-derived `TRANSPORT` entry — `("TRANSPORT_UDP", "UDP")`, `_TCP`, or `_USB` — so the active interface can be read at any time (both directly and over RPC) without a connect-time listener probe. |

### 2.6 Static Format Utilities

These pure formatting functions can be called without a driver instance:

- `format_reply_value(address, raw_reply) -> tuple[str | None, str]` — Decode a reply bytearray using the MT table.
- `format_reply(reply) -> str` — Format a GET_SETTING reply as a human-readable string (e.g., `"MEM_CARD_ID: 12345"`).
- `format_reply_list(replies) -> list[str]` — Map `format_reply` over a list of reply bytearrays.

### 2.7 Threading Model

```
┌──────────────────────────────────┐
│        Application Thread        │
│  connect(), run(), disconnect()  │
│  register_*_listener()           │
├──────────────────────────────────┤
│   Background Script Runner (L6)  │  ← daemon thread
│  - dequeues scripts from queue   │
│  - encodes to binary             │
│  - calls transport.write()       │
├──────────────────────────────────┤
│    Handshake Thread (L4)         │  ← daemon thread, inside RdTransport
│  - ACK/REPLY state machine       │
│  - unswizzles + validates data   │
│  - fires TransportEvent          │
├──────────────────────────────────┤
│   Status Monitor Thread (L5)     │  ← daemon thread, inside RdStatus
│  - ping/query scheduling         │
│  - auto-reconnect on failure     │
│  - fires RdStatusEvent           │
└──────────────────────────────────┘
```

Key threading rules:
1. **`connect()` and `disconnect()` are blocking** — `disconnect()` joins the runner thread with 2s timeout and disconnects synchronously.
2. **`run()` is non-blocking** — appends to a `queue.Queue`; the runner thread processes asynchronously.
3. **Listener callbacks fire from background threads** — applications must use thread-safe dispatch for UI updates.

### 2.8 Error Handling

| Condition | Behavior |
|-----------|----------|
| `connect()` with empty/unreachable host | Returns `False`; status monitor retries in background |
| `connect()` with different params than prior call | Calls `disconnect()` first, then creates fresh session |
| `run()` before `connect()` | Raises `RuntimeError("Script runner not started. Call connect() first.")` |
| `run([])` (empty script) | Silent no-op |
| Script encoding error | Fires `SCRIPT_ERROR` + error listener; continues to next script |
| Transport disconnect mid-script | Re-queues full script; fires `DISCONNECTED` |
| `cancel_script()` during execution | Clears queue; current script iteration won't requeue |
| `END_JOB` mismatch + `auto_checksum=False` | Raises `ValueError` with expected/actual values |
| `END_JOB` mismatch + `auto_checksum=True` | Auto-recalculates checksum; logs warning; continues |
| Duplicate `END_JOB` | Raises `ValueError("Duplicate END_JOB")` |
| Guarded gluescript command while a job runs | Raises `JobRunningError` (a `RuntimeError` subclass) — see §2.12 |
| Listener callback raises exception | Caught by `except Exception: pass`; other listeners unaffected |

### 2.9 Head/Tail Script Management

The driver supports automatic preamble/postamble composition for
every job execution. This is useful for commands that must execute
before and after every job (e.g., home positioning, laser
configuration, returning to origin).

**Accessors:**

| Method          | Signature                                     | Returns   | Description                                               |
| --------------- | --------------------------------------------- | --------- | --------------------------------------------------------- |
| `set_head_script` | `(script: list[str])`                           | `None`      | Set the head script to prepend to every job. Thread-safe. |
| `set_tail_script` | `(script: list[str])`                           | `None`      | Set the tail script to append to every job. Thread-safe.  |
| `get_head_script` | `()`                                            | `list[str]` | Return a copy of the current head script. Thread-safe.    |
| `get_tail_script` | `()`                                            | `list[str]` | Return a copy of the current tail script. Thread-safe.    |
| `run_job`         | `(job: list[str] | None = None, auto_checksum: bool = False)` | `None`      | Queue head + job + tail for background execution.         |

**Composition model:**

```
head_script + job + tail_script → composed script → run()
```

`run_job()` composes the final script by concatenating head, job
body, and tail, then delegates to `run()` for background execution.
The composition happens atomically at queue time under the driver's
lock. Subsequent changes to head or tail do not affect already-queued
jobs.

When `job` is omitted, `run_job()` runs the rpascript most recently
staged by `stage_gluescript()` — the head/tail scripts wrap the entire
staged job. `run_job()` raises `RuntimeError` if no gluescript has
been staged.

**Typical usage:**

```python
driver = RdDriver()
driver.connect(network_host="192.168.1.100")

# Configure head (runs before every job)
driver.set_head_script([
    "SET_ABSOLUTE",
    "MOVE_FAR_XY X=0mm Y=0mm",
])

# Configure tail (runs after every job)
driver.set_tail_script([
    "MOVE_FAR_XY X=0mm Y=0mm",
    "END_JOB",
])

# Run a job — head and tail are prepended/appended automatically
driver.run_job([
    "MOVE_FAR_XY X=100mm Y=100mm",
    "LASER_ON Power=80%",
    "MOVE_FAR_XY X=200mm Y=200mm",
    "LASER_OFF",
], auto_checksum=True)

driver.disconnect()
```

**Thread safety:** All five methods are guarded by `self._lock`.
Accessors return copies to prevent callers from mutating internal
state. `run_job()` captures head/tail snapshots under the lock so
the composed script is consistent even if head/tail are modified
concurrently. When `job` is omitted, `run_job()` runs the rpascript
most recently staged by `stage_gluescript()` — that staged snapshot
is also captured under the lock.

### 2.10 File Structure Composition

The [rpascript Guide](rpascript-guide.md) defines an `.rd` file as a sequence of
logical sections (§10 File Structure). The GlueScript API generates these
sections for you when you build a job and call `stage_gluescript()`. The mapping
below shows which section each GlueScript call produces:

| rpascript Guide Section | Generated by GlueScript | via |
|-------------------------|-------------------------|-----|
| Header (§10.3) | Yes | `declare_job()` |
| Job Settings (§10.4) | Yes | `declare_job()` (except ARRAY_DIRECTION) |
| Layer Settings (§10.5) | Yes | `declare_layer()` (+ `LAST_LAYER` from `stage_gluescript`) |
| Offset Settings (§10.6) | No | `set_head_script` raw rpascript if needed |
| Array Settings (§10.7) | No | `set_head_script` raw rpascript if needed |
| Layer Actions (§10.8) | Yes | `move_xy_to()`/`move_x_to()`/`move_y_to()`/`cut_xy_to()`/`cut_x_to()`/`cut_y_to()`/`power()`/`power_range()`/`set_mode()`/`set_overscan()`/`air_assist_on()`/`air_assist_off()`/`cut_speed()`/`move_speed()`/`frequency()`/`pwm()`/`select_laser()` |
| Tail (§10.9) | Yes | `stage_gluescript()` emits `END_JOB`/`EOF` (extra tail via `set_tail_script`) |

The staged output is structured as: job header (Section 1) → inline prelude →
layer attributes sorted (Section 2) → `LAST_LAYER` → per-layer `SELECT_LAYER` +
actions (Section 3) → inline epilogue → `END_JOB` → `EOF` (Section 4). Note that
GlueScript does **not** generate the Offset Settings (§10.6) or Array Settings
(§10.7) rpascript sections — those would have to come from a raw head script
(`set_head_script`) or `inline()`.

**Constructing a job with GlueScript:**

```python
from ruida_pa.ruidadriver.ruida_driver import RdDriver

driver = RdDriver()

# Phase 1: Define the job (Header §10.3 + Job Settings §10.4)
driver.declare_job("Panel Cut", ref_point="MACHINE")

# Phase 2: Add layers (Layer Settings §10.5)
driver.declare_layer(
    "Engrave", "#000000",
    mode="VECTOR", speed=300.0,
    min_power_1=15.0, max_power_1=60.0
)

# Phase 3: Add operations to the current layer (Layer Actions §10.8)
driver.move_xy_to(10.0, 10.0)
driver.cut_xy_to(210.0, 10.0)
driver.cut_xy_to(210.0, 110.0)
driver.cut_xy_to(10.0, 110.0)
driver.cut_xy_to(10.0, 10.0)

# Phase 4: Complete the job
driver.end_job()

# Phase 5: Stage — emits header, layer attributes, actions,
# LAST_LAYER, END_JOB and EOF (Tail §10.9)
driver.stage_gluescript()
rpa = driver.rpascript
```

Head/tail (`set_head_script`/`set_tail_script`, see §2.9) remain available for
optional pre/postamble — e.g., home positioning or a return to origin.

**Constructing an optional tail script:**

```python
# Return to origin after the job. END_JOB and EOF are already
# emitted by stage_gluescript() — do not add them to the tail.
driver.set_tail_script([
    "MOVE_FAR_XY X=0mm Y=0mm",
])
```

The checksum value in `END_JOB` must match the running sum of all preceding
commands that participate in checksum calculation (see `should_include_in_checksum`
in `ruida_pa/rpascript/encoding.py` for the exclusion rules). When using `auto_checksum=True`,
the driver recalculates and patches `END_JOB` automatically.

**Composing and executing:**

```python
driver.stage_gluescript()   # staged GlueScript output
driver.run_job(auto_checksum=True)
```

**Generating an .rd binary file programmatically:**

To export the composed script as a binary `.rd` file (compatible with RDWorks),
use the `ScriptParser` + `encode_command` pipeline:

```python
from ruida_pa.rpascript.interpreter import ScriptParser
from ruida_pa.rpascript.encoding import encode_command
from ruida_pa.rpalib.ruida_transcoder import RdEncoder
from ruida_pa.rpalib.rpa_swizzler import RpaSwizzler

# Compose full script — this is the staged GlueScript output
# (optionally wrapped with head/tail as composed by run_job)
full_script = driver.rpascript

# Parse to command dicts
parser = ScriptParser()
commands = parser.parse_lines(full_script)

# Encode to raw bytes
enc = RdEncoder()
raw = bytearray()
for cmd in commands:
    cmd_type = cmd.get("type")
    if cmd_type in ("new_packet", "SESSION_START", "SESSION_END"):
        continue
    mnemonic = cmd.get("mnemonic")
    if not mnemonic or mnemonic.startswith("GET_"):
        continue
    cmd_bytes = encode_command(cmd, parser.mnemonic_map, parser.mt_map, enc)
    raw.extend(cmd_bytes)

# Swizzle and write .rd file (magic=0x88 for RDWorks import compatibility)
swizzler = RpaSwizzler(magic=0x88)
swizzled = swizzler.swizzle(raw)

with open("output.rd", "wb") as f:
    f.write(b"RDWORKV" + b"\x00" * 3)  # 10-byte header
    f.write(swizzled)

print(f"Wrote {len(raw)} bytes ({len(swizzled)} swizzled)")
```

The same pipeline is used internally by `rpa --generate-rd`. The `magic`
byte (`0x88` for RDWorks) selects the swizzle
pattern; capture-from-controller files typically use `0x88`, while
capture-from-software may use `0x89`.

**Verification round-trip:**

1. Stage a job with GlueScript (`declare_job` → `declare_layer` → operations → `end_job` → `stage_gluescript`)
2. Generate `.rd` via the encoding pipeline
3. Run `rpa output.rd` to decode and verify all sections
4. Compare command sequence against `rpascript-guide.md §10.10`

The decoded output should preserve the original section order, parameter
values, and command count. Discrepancies usually indicate incorrect
parameter encoding or omitted sections.

### 2.11 Live Jog, Home & Job-Control Commands (single-call)

The jog, home, and job-control commands are **live-only**: `jog_*`, `home`,
`home_z`, `home_u`, `pause`, `resume`, `stop_job`, and `reset` generate AND
send in a single call when the driver is started and a session is connected.
They return the rpascript lines sent, or `None` when nothing was sent — no
active session, script runner not started, or the command produced no lines
(e.g. `jog_z_to` above 2000mm).

> **CRITICAL:** do NOT pass the returned lines to `run()` — the lines are
> already sent; doing so double-sends the command.

The `jog_set_*` config setters return `None` and configure the live jog
session without a session. These commands are live-only and never persisted
to `.cglu`.

### 2.12 Job-Running Guard

While the controller is running a job, every GlueScript command except the
job-control commands (`pause`, `resume`, `stop_job`, `reset`) and the
guard-exempt config setter `set_power_scaling_enabled` raises
`JobRunningError` — a `RuntimeError` subclass — instead of executing. The
guarded set (52 commands) covers authoring (`declare_job`, `declare_layer`,
move/cut, `power`, `scan_rows`, `pierce`/`add_delay`, ...), staging
(`stage_gluescript`,
`stage_gluescript_delta`), execution (`run`, `run_job`), jogs, and homing.

Adapters should catch `JobRunningError` around guarded calls and either
surface it to the user or retry after the job finishes. Letting it propagate
is also safe — it is a `RuntimeError`, so existing `except RuntimeError`
handlers already cover it (fail loud). The job-control commands always work
and are the sanctioned way to interrupt a running job.

Detection is not instantaneous: the direct driver reads the last status
query reply, so a job that starts between polls is not seen until the next
poll (up to 0.5s later). Over RPC the same poll-driven freshness applies via
the server-side status events. A guarded call issued in that window is
accepted and queued; the guard only rejects calls made after the running
state is observed.

---

## 3. Remote Control via RPyC (RpcRdDriver)

This section covers the RPyC (Remote Python Call) integration path, which makes the full driver surface remotely callable. Beyond the lifecycle methods (`connect`/`disconnect`/`run`), head/tail script management, status listeners, and format utilities, every functional GlueScript job-authoring and live-command method (except the Z/U move/cut stubs, see the Authoring & Live Commands subsection below) is exposed over RPC. This enables headless control of Ruida laser controllers from external applications, CI/CD pipelines, or distributed systems.

### 3.1 Architecture

```
┌─────────────────────────────────────────────────────┐
│                   Client Process                     │
│  ┌──────────────────────────────────────────────┐   │
│  │  RPyC Client Connection                       │   │
│  │  • Connects via TCP + optional TLS            │   │
│  │  • Sends auth token (optional)                │   │
│  │  • Calls exposed_* methods via netref         │   │
│  └────────────┬─────────────────────────────────┘   │
└───────────────┼─────────────────────────────────────┘
                │  TCP (encrypted if TLS)
┌───────────────┼─────────────────────────────────────┐
│  ┌────────────┴─────────────────────────────────┐   │
│  │  RPyC Server (ThreadedServer)                 │   │
│  │  • Binds to host:port (default 127.0.0.1:18812)│   │
│  │  • Validates auth token (optional)             │   │
│  │  • Dispatches to RpycTuiService               │   │
│  └────────────┬─────────────────────────────────┘   │
│  ┌────────────┴─────────────────────────────────┐   │
│  │  RpycTuiService                               │   │
│  │  • Wraps TuiAdapter instance                  │   │
│  │  • Delegates the full TuiAdapter surface      │   │
│  │  • Wraps netref callbacks in error handlers   │   │
│  └────────────┬─────────────────────────────────┘   │
│  ┌────────────┴─────────────────────────────────┐   │
│  │  TUI RPC server                                │   │
│  │  • RpycTuiService over TuiAdapter-backed       │   │
│  │      RdDriver                                  │   │
│  └────────────┬─────────────────────────────────┘   │
│  ┌────────────┴─────────────────────────────────┐   │
│  │  RdDriver                                     │   │
│  │  • Actual controller communication            │   │
│  └──────────────────────────────────────────────┘   │
│                   Server Process                     │
└─────────────────────────────────────────────────────┘
```

The RPC server is provided by the TUI process and is started by the TUI
operator; an application adapter only connects to it. RpcRdDriver also
forwards connect()/disconnect() to the server-side driver, so a client that must manage
the server-side session lifecycle (e.g. a test harness) can do so; the
connect-only pattern above remains the recommended adapter contract. An RPC
`connect()` with a different `network_host`/`usb_device` than the active
server-side session stops that session and starts a fresh one — the TUI
adapter resets its connection state so the TUI treats it as a clean
re-connect. Same params, a magic-only change, or an empty-string param
keep the session (no-op). An RPC `connect()` executes on the RPyC handler
thread; avoid issuing it while a TUI-side `/connect` is still in progress.

### 3.2 Connecting

`RpcRdDriver` (`ruida_pa/rpalib/rpyc_client.py`)
mirrors the full `RdDriver` surface and self-connects when constructed with
no arguments. The `token` argument selects the connect handshake; the module
docstring in `ruida_pa/rpalib/rpyc_client.py` is the authoritative wording, summarized
here:

- `RpcRdDriver()` (`token=None`, the default) — the PRIMARY self-connect
  for the default token-less server: NO token byte is sent, so the RPyC
  stream is never corrupted.
- `RpcRdDriver(token="...")` — pairs with a token-configured server
  (configured by the server operator); sends a 1-byte length prefix
  plus the UTF-8 token bytes (tokens longer than 255 bytes raise
  `ValueError`).
- `RpcRdDriver(token="")` — sends the empty-token prefix `b"\x00"`, the
  localhost path accepted by authenticator-enabled servers.
- For callers that already hold a connected RPyC root, `RpcRdDriver` still
  accepts it as the first positional argument; the self-connecting form
  above is the recommended entry point.

The old `test_auth.py` convention — send `b"\x00"` for `token=None` —
applies ONLY to authenticator-enabled servers (that file tests the
authenticator itself). With `token=None` no authenticator is installed: the
server never reads a token byte, and a stray `b"\x00"` corrupts the RPyC
stream (zlib error). The new convention — `token=None` sends NOTHING — is
for the default token-less server. For an authenticator-enabled server, an
empty token is still allowed for localhost connections, but the
*authenticator* must be installed even for localhost — the server operator
must configure the server with `token=...` (any value); the empty-token
prefix then passes for localhost.

```python
from ruida_pa.rpalib.rpyc_client import RpcRdDriver

# PRIMARY: self-connect to the default token-less server
rpc_driver = RpcRdDriver()

# Register listeners — netref callbacks (see §3.5). Can be registered at any
# time; the current connection state is replayed to late-joining listeners.
# Callbacks receive (payload, seq) and are delivered in strict sequence order
# via a built-in client-side dispatcher.
rpc_driver.register_status_listener(lambda e, seq: print(f"[STATUS] {e} (seq={seq})"))
rpc_driver.register_error_listener(lambda e, seq: print(f"[ERROR] {e} (seq={seq})"))

# For a token-configured server, pass the token the server operator configured:
#     rpc_driver = RpcRdDriver(token="s3cret!t0k3n")
# For an authenticator-enabled server over localhost, the empty-token path:
#     rpc_driver = RpcRdDriver(token="")

# Author a job before any session exists — no controller required yet.
# Moves and cuts are buffered locally, not round-tripped per action.
rpc_driver.new_gluescript()
rpc_driver.declare_job("plate", ref_point="MACHINE", abs_xy=[0, 0])
rpc_driver.declare_layer("outline", "black", mode="VECTOR", speed=80.0)
rpc_driver.move_xy_to(0, 0)
rpc_driver.cut_xy_to(100, 0)
rpc_driver.cut_xy_to(100, 100)
rpc_driver.cut_xy_to(0, 100)
rpc_driver.cut_xy_to(0, 0)
rpc_driver.declare_layer("fill", "red", mode="IMAGE", speed=60.0)
rpc_driver.power(50)
rpc_driver.move_xy_to(10, 10)
rpc_driver.cut_xy_to(90, 10)
rpc_driver.cut_xy_to(90, 90)
rpc_driver.cut_xy_to(10, 90)
rpc_driver.cut_xy_to(10, 10)

# Each declare_layer flushed the buffer; end_job() does the final flush.
rpc_driver.end_job()
staged = rpc_driver.get_gluescript()   # gluescript transcript (DSL), not rpascript
print(f"Staged {len(rpc_driver.get_rpascript())} rpascript lines")

# Later, once a controller is reachable, run it — run_job composes head +
# staged + tail scripts around the job; with no job argument it runs the
# rpascript most recently staged by stage_gluescript().
rpc_driver.connect(network_host="192.168.1.100")
rpc_driver.run_job()
```

**Listener registration over RPC:** `register_status_listener`, `register_error_listener`, and `register_reply_listener` work identically over RPC — the callback is a netref proxy that the server invokes on the client side (see §3.5 for threading and serialization caveats). Callbacks receive `(payload, seq)` and are delivered in **strict sequence order**: each registration is wrapped client-side in a `SequencedDispatcher` that buffers out-of-order rpyc arrivals and flushes contiguous runs in order. Listeners can be registered before or after `connect()`; a newly registered status listener immediately receives the driver's current connection state (`CONNECTED`/transport or `DISCONNECTED`). Listeners persist across `connect()`/`disconnect()` cycles.

### 3.3 Authentication Details

The token authentication protocol uses a simple length-prefixed exchange:

1. Client connects TCP socket
2. Client sends 1 byte (token length N) + N bytes (token UTF-8)
3. Server validates with constant-time comparison (`hmac.compare_digest`)
4. If valid, RPyC handshake proceeds normally

**Localhost exception:** Send `token=""` to use the localhost path of an
authenticator-enabled server: the empty-token prefix (`b"\x00"`) is accepted
from `127.0.0.1`, `::1`, or `localhost`. Use it for local testing without a
secret; remote connections still require a real token.

**Auth failure behavior:** Invalid tokens cause the server to immediately close the connection. The client receives an `EOFError` or `ConnectionRefusedError` on the first RPyC call.

### 3.4 TLS Configuration

TLS is configured server-side by the server operator. The `RpcRdDriver`
self-connect path — `connect_rpc()` and `RpcRdDriver.__init__` — does
not accept an `ssl.SSLContext`, so to connect to a TLS-enabled server the
app adapter must establish the connection itself with rpyc's SSL-capable
connect: an `ssl.SSLContext` via rpyc's SSL stream/factory helpers
(`rpyc.utils.factory.ssl_connect`, or `SocketStream.ssl_connect` with
`connect_stream`). Trust the server's CA certificate by passing
`ca_certs`, and present a client certificate via `certfile`/`keyfile` if
the server requires one. Once the connection is established, pass its
root to `RpcRdDriver(svc)` — the caller-provided root form.

### 3.5 Netref Callback Caveats

Listener callbacks (`register_status_listener`, `register_error_listener`, `register_reply_listener`) are implemented as RPyC netrefs — the callback function is defined on the client side but invoked by the server.

**What works:**
- Plain functions, lambdas, and instance methods all work as callbacks
- Multiple callbacks can be registered simultaneously
- Callbacks execute on the client side in the client's RPyC connection thread
- **Sequenced delivery is transparent:** every callback receives `(payload, seq)` — a monotonic per-kind sequence number stamped by the server-side driver (status, error, and reply counters are independent; the first stamped event carries `1`). Although rpyc dispatches callbacks concurrently with no ordering guarantee, `RpcRdDriver` wraps each registration in a client-side `SequencedDispatcher`: out-of-order arrivals are buffered and flushed to your callback in strict sequence order. You never need to reorder events yourself.

**What to watch for:**
- **Threading:** Callbacks fire from the server's dispatch thread. Long-running callbacks block the server for that connection. Keep callbacks fast or use your own thread pool.
- **Exceptions:** Exceptions raised in callbacks are caught and logged by `RpycTuiService` with a warning — they don't crash the server. Your callback should handle its own errors.
- **Serialization:** Arguments passed to callbacks must be serializable by RPyC. Basic types (`str`, `int`, `list`, `dict`), `bytearray`, and netrefs work. Custom objects may need explicit serialization.
- **Current state is replayed, history is not:** A status listener registered at any time (before connect, mid-session, or after disconnect) immediately receives the driver's current connection state (`CONNECTED`/transport or `DISCONNECTED`). Past events that occurred before registration are not replayed. Replayed events carry sequence numbers like live emissions.
- **Gap policy:** if events are genuinely lost (e.g. server callback-queue overflow under backpressure), the dispatcher waits up to `gap_timeout` seconds per buffered payload (default 5.0) and at most `max_pending` payloads (default 256) before abandoning the stalled prefix — your callback then resumes at the next contiguous run, and a warning naming the skipped sequence numbers is logged through the `ruida_pa.rpalib.rpyc_client` logger. Treat a gap as "state may be stale": re-read `current_status` / `machine_status` from the server to resync rather than trusting the stream. Adapters that need custom resync behavior (instead of the default warning) can register their own `SequencedDispatcher` with an `on_gap` hook directly on the service root — see §2.3 for the usage pattern.
- **Re-registration resets ordering state:** each `register_*_listener` call creates a fresh dispatcher that adopts the first sequence number it observes. This matters after a server-side driver recreation (which restarts its counters): unregister and re-register your listeners so the new stream is adopted from its true start instead of being judged against stale high-water marks.

### 3.6 Head/Tail Script Management via RPC

All five head/tail methods are exposed as RPC methods:

| RPC Method              | Signature                                             | Description                                         |
| ----------------------- | ----------------------------------------------------- | --------------------------------------------------- |
| `exposed_set_head_script` | `(script: list[str]) -> None`                           | Set head script on the server's driver              |
| `exposed_set_tail_script` | `(script: list[str]) -> None`                           | Set tail script on the server's driver              |
| `exposed_get_head_script` | `() -> list[str]`                                       | Retrieve current head script from server            |
| `exposed_get_tail_script` | `() -> list[str]`                                       | Retrieve current tail script from server            |
| `exposed_run_job`         | `(job: list[str] | None = None, auto_checksum: bool = False) -> None` | Queue head + job + tail for execution on the server; `job=None` runs the staged rpascript |

**Example:**

```python
# Configure head/tail remotely
rpc_driver.set_head_script([
    "SET_ABSOLUTE",
    "MOVE_FAR_XY X=0mm Y=0mm",
])
rpc_driver.set_tail_script([
    "MOVE_FAR_XY X=0mm Y=0mm",
    "END_JOB",
])

# Verify
head = rpc_driver.get_head_script()
tail = rpc_driver.get_tail_script()
print(f"Head: {len(head)} lines, Tail: {len(tail)} lines")

# Run job with head/tail composition
rpc_driver.run_job([
    "MOVE_FAR_XY X=100mm Y=100mm",
    "LASER_ON Power=80%",
    "LASER_OFF",
], auto_checksum=True)
```

**Thread safety:** The server-side ``RpycTuiService`` logs each call
and delegates to the server's driver. All underlying accessors are
thread-safe.

**Configuration before connection:** Head and tail scripts can be set
via RPC before ``connect()`` is called — the server stores them and
pushes them to the driver once the session is active.

### 3.7 GlueScript Job Authoring & Live Commands via RPC

All GlueScript methods are directly callable as exposed `RdDriver` methods:
`RdDriver` composes a `GlueScript` instance (`self._gluescript = GlueScript()`),
so the RPC-exposed GlueScript job-authoring and live-command methods are
delegated by the driver itself — there is no separate `GlueScript` object; the
`get_gluescript`/`get_rpascript` methods are adapter-level getters returning
copies of the driver's gluescript/rpascript state. The same state is also
available as attributes: `driver.gluescript`, `driver.rpascript`, and
`driver.job_complete` on the direct driver, and `rpc_driver.gluescript`,
`rpc_driver.rpascript`, and `rpc_driver.job_complete` on the RPC wrapper
(`gluescript` and `job_complete` are live local state on the wrapper,
consistent with the direct driver; `rpascript` reports the server's
last-flushed state; `get_gluescript()`/`get_rpascript()` remain as method
aliases on the wrapper returning the server's last-flushed state).
Developers call these methods
directly on the `RdDriver` instance, which delegates them to `GlueScript`, and
the RPC service exposes them through the same **unprefixed** names on that
instance: `rpc_driver.declare_job(...)`, `rpc_driver.jog_xy_to(...)`,
`rpc_driver.stage_gluescript()`.
Each server-side `exposed_*` method delegates to the matching driver method
on the server — delegated to `GlueScript` for all but the
`get_gluescript`/`get_rpascript` getters; the `exposed_` prefix is a
server-side detail.
Head/tail composition and the five head/tail RPC
methods are covered separately in [§3.6](#36-headtail-script-management-via-rpc).

The methods fall into six groups — authoring (session-less), config setters,
movement jogs, homing, job control, and getters. The table lists each
client-facing name, its signature, return type, and whether a connected
session is required.

| RPC method | Signature | Returns | Session required |
| ---------- | --------- | ------- | ---------------- |
| **Authoring (session-less)** | | | |
| `new_gluescript` | `()` | `None` | No |
| `comment` | `(comments: list[str])` | `None` | No |
| `inline` | `(commands: list[str])` | `None` | No |
| `declare_job` | `(label, ref_point="MACHINE", abs_xy=None, columns=1, rows=1, xstep=0.0, ystep=0.0)` | `None` | No |
| `end_job` | `()` | `None` | No |
| `declare_layer` | `(label, color, mode="VECTOR", overscan="NONE", speed=100.0, frequency=20.0, min_power_1=8.0, max_power_1=70.0)` | `None` | No |
| `move_xy_to` | `(x, y)` | `None` | No |
| `move_x_to` | `(x)` | `None` | No |
| `move_y_to` | `(y)` | `None` | No |
| `cut_xy_to` | `(x, y)` | `None` | No |
| `cut_x_to` | `(x)` | `None` | No |
| `cut_y_to` | `(y)` | `None` | No |
| `power` | `(percent=None)` | `None` | No |
| `power_range` | `(min_power=None, max_power=None)` | `None` | No |
| `set_mode` | `(mode)` | `None` | No |
| `set_overscan` | `(overscan)` | `None` | No |
| `air_assist_on` | `()` | `None` | No |
| `air_assist_off` | `()` | `None` | No |
| `cut_speed` | `(speed)` | `None` | No |
| `move_speed` | `(speed)` | `None` | No |
| `frequency` | `(frequency)` | `None` | No |
| `pwm` | `(duration)` | `None` | No |
| `select_laser` | `(laser)` | `None` | No |
| `add_layer_action` | `(layer, lines: list[str])` | `None` | No |
| `update_position` | `(x=None, y=None, z=None, u=None)` | `None` | No |
| `stage_gluescript` | `(gluescript=None, require_complete=True)` | `str` | No |
| `stage_gluescript_delta` | `(flushed_count: int, delta_lines: list[str], require_complete=True)` | `str` | No |
| **Config setters (session-less)** | | | |
| `jog_set_xy_speed` | `(speed)` | `None` | No |
| `jog_set_z_speed` | `(speed)` | `None` | No |
| `jog_set_u_speed` | `(speed)` | `None` | No |
| `jog_set_xy_rel` | `(delta)` | `None` | No |
| `jog_set_z_rel` | `(delta)` | `None` | No |
| `jog_set_u_rel` | `(delta)` | `None` | No |
| `set_max_cut_speed` | `(speed)` | `None` | No |
| `set_power_floor` | `(floor)` | `None` | No |
| `set_power_scaling_enabled` | `(enabled)` | `None` | No |
| `power_scale_config` | `(property)` | `dict` | No |

Note: unlike `set_max_cut_speed` and `set_power_floor`, `set_power_scaling_enabled` is a
storable transcript command — each call appends `set_power_scaling_enabled(<bool>)` to the
gluescript transcript so a persisted `.cglu` replays it. Emit it after `declare_job()`
(`declare_job()` resets the transcript), and note it is exempt from the job-running guard.

| **Movement jogs (live)** | | | |
| `jog_xy_to` | `(x, y)` | `list[str] \| None` | Yes |
| `jog_x_to` | `(x)` | `list[str] \| None` | Yes |
| `jog_y_to` | `(y)` | `list[str] \| None` | Yes |
| `jog_z_to` | `(z)` | `list[str] \| None` | Yes |
| `jog_u_to` | `(u)` | `list[str] \| None` | Yes |
| `jog_xy_rel` | `(x=None, y=None)` | `list[str] \| None` | Yes |
| `jog_x_rel` | `(x=None)` | `list[str] \| None` | Yes |
| `jog_y_rel` | `(y=None)` | `list[str] \| None` | Yes |
| `jog_z_rel` | `(z=None)` | `list[str] \| None` | Yes |
| `jog_u_rel` | `(u=None)` | `list[str] \| None` | Yes |
| **Homing (live)** | | | |
| `home` | `()` | `list[str] \| None` | Yes |
| `home_z` | `()` | `list[str] \| None` | Yes |
| `home_u` | `()` | `list[str] \| None` | Yes |
| **Job control (live)** | | | |
| `pause` | `()` | `list[str] \| None` | Yes |
| `resume` | `()` | `list[str] \| None` | Yes |
| `stop_job` | `()` | `list[str] \| None` | Yes |
| `reset` | `()` | `list[str] \| None` | Yes |
| **Getters** | | | |
| `get_gluescript` | `()` | `list[str]` | No |
| `get_rpascript` | `()` | `list[str]` | No |
| `job_complete` | `(property)` | `bool` | No |
| **Introspection** | | | |
| `get_version` | `()` | `str` | No |
| `version_mismatch` | `(property)` | `bool` | No |

**Returns for live commands:** Movement jogs, homing, and job-control commands
generate AND send in a single call on both transports — direct `RdDriver` and
over RPC — returning the rpascript lines sent to the controller, or `None`
when disconnected, or when the command produces no lines. The returned lines
are for inspection only: do NOT pass them to `run()` — they are already sent;
doing so double-sends the command.

**Session-less authoring:** The authoring methods work with no connected
session — they build a job in the driver's GlueScript state. `stage_gluescript()`
finalizes it and returns the SHA-256 signature of the staged transcript;
the staged rpascript is available via `get_rpascript()` (or `driver.rpascript`)
and the staged gluescript via `get_gluescript()`. `run_job` (see §3.6) later
composes head + staged + tail scripts around the job — when `job` is omitted
it runs the rpascript most recently staged by `stage_gluescript()`. A job
authored over RPC is retained in the driver and can be executed after
`rpc_driver.connect()`.

**Version introspection:** `get_version()` returns the ruida-pa version of
the server process; the `version_mismatch` property compares it with the
client's local `ruida_pa.rpalib.version.__version__`. An app adapter should check
this after connecting and warn (or refuse) on a mismatch, since the RPC
surface can differ between versions. A raw service root from a server
older than this feature raises `AttributeError` on `get_version()` — treat
that as an unknown/incompatible server.

**Speed tracking:** `declare_layer()` records its `speed` argument as the
current layer's cut speed; each `cut_speed()` call overrides it. The flush
scales the pending power minimum from this value (see §3.8/§4.4) until
overridden. `move_speed()` does NOT update the tracked cut speed.

**Loaded-script slot stays in sync:** staging through the RPC path —
`stage_gluescript()` or `stage_gluescript_delta()` on the TUI's `gluescript_*`
delegate methods — keeps the loaded-script slot (`_loaded_script`) in sync,
as with the interactive `/gluescript stage`/`run`/`load` subcommands: the
generated rpascript becomes the loaded script, viewable with `/list script`.
`new_gluescript` mirrors `/gluescript new` in resetting that slot and the
preserved transcript.

**Live jogs, homing, and job control require a connected session.** Movement
jogs (`jog_xy_to`, `jog_x_to`, `jog_y_to`, `jog_z_to`, `jog_u_to` and the
`jog_*_rel` relative moves), homing (`home`, `home_z`, `home_u`), and
job-control commands (`pause`, `resume`, `stop_job`, `reset`) execute
immediately against the live session. When disconnected, these calls warn and
return `None`. The `jog_set_*` config setters configure the live jog session's
speed and relative distance and work without a session.

```python
# Movement jogs and homing require a connected session.
if rpc_driver.is_connected:
    rpc_driver.jog_xy_to(50, 50)
    rpc_driver.home()
else:
    print("Disconnected — jog/home/job-control will warn and return None")

# Config setters configure the live jog session and work without one.
rpc_driver.jog_set_xy_speed(120.0)
rpc_driver.jog_set_xy_rel(5.0)
```

**Netref list arguments:** `comment`, `inline`, `declare_job(abs_xy)`, and
`stage_gluescript(gluescript)` take list arguments. Over RPyC these arrive as
netrefs and are converted to plain Python lists on the server side, so
clients can pass ordinary Python lists, e.g.
`rpc_driver.inline(["LASER_ON Power=80%"])`.

**Not exposed:** `move_z_to`, `move_u_to`, `cut_z_to`, and `cut_u_to` are
not exposed over RPC; the z/u move stubs raise `NotImplementedError` on
both the direct driver and the `RpcRdDriver` wrapper (a raw service root
without the wrapper would instead surface `AttributeError`, since no
`exposed_*` method exists).

### 3.8 Batching layer actions over RPC

Calling the service root directly sends one RPC per command: every
`move_*_to`/`cut_*_to` call round-trips individually, so a large job is chatty
on the wire. `ruida_pa/rpalib/rpyc_client.RpcRdDriver` is a thin client-side wrapper
around the same service root that buffers the high-volume layer actions —
`move_xy_to`/`move_x_to`/`move_y_to`, `cut_xy_to`/`cut_x_to`/`cut_y_to`,
`power`, `power_range`, `set_mode`, `set_overscan`,
`air_assist_on`/`air_assist_off`, `cut_speed`, `move_speed`,
`frequency`, `pwm`, `select_laser` — locally and flushes them to the
server at each `declare_layer`/`end_job` boundary. A job with thousands of
moves and cuts reaches the server in a handful of round trips instead of one
per action.

**Comment-only actions over RPC:** `move_speed` and `pwm`
are buffered and mirrored like any other layer action; on the server
they expand to `#` comment lines, so a staging warning is logged there once
per stage (once per delta over RPC; move speed/pulse width will not
change). `select_laser` with a head
other than 1 warns twice over RPC — once locally in the wrapper and once when
the server replays the mirrored line — which is intentional: the client always
appends the line so the SHA-256 drift check stays in sync.

**Incremental delta staging:** structural calls are buffered too, not
forwarded: `declare_job`, `declare_layer`, `comment`, and `inline` (until
`end_job()`) are mirrored into the local transcript and reach the server with
the boundary flush. Each flush calls the new
`stage_gluescript_delta(flushed_count, delta_lines, require_complete)` RPC,
which replays ONLY the newly appended transcript lines onto the server's
existing staged state WITHOUT reset — O(Δ) per flush for the replay instead
of the old O(L·N) full-transcript re-stage at every boundary (signature
hashing and rpascript assembly remain O(L) per flush). `flushed_count`
must equal the server transcript length; when it does not (contiguity
broken — e.g. an external `stage_gluescript()` call or mid-job driver
recreation on the server, or a post-`end_job()` epilogue followed by
another flush — defensive: the client's own guards raise before any
flush can occur after `end_job()`, so this last trigger is reachable
only via external actors), the server raises
`GlueScriptDeltaMismatchError` and the client falls back to a full
`stage_gluescript()` re-stage that re-baselines the count. A server without
the delta method (older version) triggers the same full-stage fallback via
`AttributeError`.

**RPyC protocol configuration:** any client that connects to this service and
uses the delta-staging path MUST create the RPyC connection with protocol
config `{"import_custom_exceptions": True, "instantiate_custom_exceptions":
True}`. With the rpyc 6.0.2 defaults (both `False`), a server-raised
`GlueScriptDeltaMismatchError` arrives client-side as
`rpyc.core.vinegar.GenericException`, so the client's graceful full re-stage
fallback (`except GlueScriptDeltaMismatchError` in `RpcRdDriver._flush`)
cannot trigger and the flush instead fails with a generic remote exception.
The old-server `AttributeError` fallback (no `stage_gluescript_delta` method)
is NOT affected by this config — it is a client-side netref lookup and works
with the defaults. Omitting the config degrades the fallback to a loud
`GenericException`, never silent corruption: the delta guard raises before any
replay, so the transcript is never partially staged. The REAL RPYC ROUND TRIP
section of `tmp/smoke_stage_delta.py` proves the with-config behaviors
(exception reconstruction, fallback re-baseline, and wrapped-error
propagation) across a genuine connection created with this config.

**Forwarded immediately (not buffered):** `new_gluescript` (its server reset
returns the transcript length to 0, matching the client's flushed count) and
post-`end_job()` `comment`/`inline` (the epilogue — the only way lines reach
the server after the last flush boundary; forwarded epilogue lines break
`len(server) == flushed_count`, restored by `sync()` or a new
`declare_job()`). `add_layer_action`, `update_position`, the getters
(`get_gluescript`, `get_rpascript`, `job_complete`), and the live
jog/home/job-control commands (`jog_*`, `home`, `home_z`, `home_u`, `pause`,
`resume`, `stop_job`, `reset`) plus the `jog_set_*` config setters are
forwarded immediately as today. `power` is buffered only when the
current layer mode is `IMAGE`/`DEPTHMAP` and `percent` is not `None`;
otherwise the call is dropped locally with the driver's guard warning — it
never reaches the server.

**Call-time validation:** because `RpcRdDriver` composes the authoring
methods from `GlueScript` (as the direct driver does), validation now
happens at call time, exactly as on the direct driver. `declare_layer`
raises `ValueError` for an invalid mode/overscan only — out-of-range power
(`min_power_1 < floor`, `max_power_1 > 70`) emits a `# warning:` comment into
the emitted rpascript instead of raising; `power_range` raises `ValueError`
only for no declared layer — `min_power > max_power` or `min_power` below the
power floor emit `# warning:` comments instead; `power()` itself only warns
(on a wrong layer mode or a `None` percentage). `declare_layer` and
`power_range` also keep their `_job_complete` fail-fast guards, raising
`RuntimeError` when called after `end_job()`.

**Deferred power/speed emission (flush at cut):** `power_range()` and
`cut_speed()` save their settings (with dirty flags) instead of emitting
rpascript; the server emits them at the next `cut_*` action, immediately
before the `CUT_*` line. Pending settings with no following cut are dropped
at the `declare_layer()` boundary or at end-of-job. When both are pending,
`CUT_SPEED_LASER_1` is emitted first, then the power block, so the power
minimum is scaled against the speed that is about to be cut. A corrupted
`max_cut_speed` (non-finite or <= 0 via direct assignment) therefore raises
`ValueError("max_cut_speed must be > 0")` at the cut, not at
`power_range()` — and only when a cut follows.

**Drift guard:** after each flush the wrapper compares the SHA-256 signature
returned by the staging call with a locally computed signature of its
transcript; `rpc_driver.get_gluescript()` is read back ONLY when the signatures
differ. Any mismatch raises
`RuntimeError` naming the first differing line — fail fast, fail loud — which
catches client/server format drift (for example, a server upgraded to a
different line format).

**Fallback lossiness:** a full re-stage resets the server and replays the
transcript through the command registry, which wipes state that is not part
of the transcript — notably `add_layer_action` lines (raw rpascript injected
into a layer action list). Delta flushes preserve that state; a fallback
re-stage loses it. Clients that inject `add_layer_action` lines should
re-inject them after any fallback (detected by the client when the delta
guard rejects the suffix).

**Getters:** `gluescript` and `job_complete` are live local state,
consistent with the direct driver: `gluescript` returns the client's
buffered transcript (including unflushed lines) and `job_complete` reads
the local flag set by `end_job()`. `rpascript` remains a server snapshot
of the last-flushed assembled `rpascript`. The method aliases
`get_gluescript()`/`get_rpascript()` return the server's last-flushed
state (so `gluescript` and `get_gluescript()` diverge: the property is
live local, the method is the server snapshot).

**Public `stage_gluescript()` passthrough:** `RpcRdDriver.stage_gluescript()`
forwards the call unchanged (including `gluescript=None`), returns the
signature, and performs no local flush and no drift check — mirroring the
direct-client flow when you want to stage explicitly.

### 3.9 Troubleshooting

| Symptom | Likely Cause | Fix |
|---------|-------------|-----|
| `ConnectionRefusedError` | Server not running | Verify `host` and `port` with the server operator |
| `EOFError: connection closed by peer` | Auth token wrong or missing | Ask the server operator to confirm the configured `token` matches client code |
| `ssl.SSLError: certificate verify failed` | CA cert not trusted | Pass correct CA cert path to client |
| Callback not firing | Listener registered after an event occurred | Register before the event; the current connection state is still replayed at registration |
| `RuntimeError: Script runner not started` | `run()` called before `connect()` | Call `rpc_driver.connect()` before `rpc_driver.run()` |
| Slow RPC calls | Netref latency over network | Keep scripts small, use batch operations |

---

## 4. Switching Between RdDriver and RpcRdDriver

Because `RdDriver` and `RpcRdDriver` expose the same surface, an app adapter
can select the transport once and then use identical code for the rest of its
lifetime. This section shows the single-reference pattern, summarizes the
common surface, lists the behavioral differences that matter, and ends with a
worked adapter example.

### 4.1 Single-Reference Pattern

The transport decision belongs at construction time only:

```python
self._driver = RpcRdDriver() if use_rpc else RdDriver()
```

`use_rpc` is a transport decision made once (from config, env, or a CLI
flag); `RpcRdDriver()` self-connects to the RPC server provided by the TUI
process (see §3.1 Architecture), while `RdDriver()` constructs the direct
driver and opens the controller session later when the adapter calls
`connect()`. After this line, the rest of the adapter never branches on
transport — it calls the same methods on `self._driver` whether direct or
RPC. Both constructors take no required arguments, which is what makes the
single-reference swap possible.

```python
def make_driver(use_rpc: bool):
    if use_rpc:
        # Connects to the TUI's RPC server (see §3.1).
        return RpcRdDriver()
    # Direct driver; connect() opens the controller session later.
    return RdDriver()
```

### 4.2 Common Surface

Both classes implement the same surface; the table summarizes the groups.

| Surface area | Methods | Notes |
| ------------ | ------- | ----- |
| Job authoring | `new_gluescript`, `comment`, `inline`, `declare_job`, `declare_layer`, `end_job` | Buffered locally over RPC; flushed at layer/job boundaries (see §3.8) |
| Layer actions | `move_xy_to`, `move_x_to`, `move_y_to`, `cut_xy_to`, `cut_x_to`, `cut_y_to`, `power`, `power_range`, `set_mode`, `set_overscan`, `air_assist_on`, `air_assist_off`, `cut_speed`, `move_speed`, `frequency`, `pwm`, `select_laser` | Same buffering note; `power_range`/`cut_speed` save their settings and the next `cut_*` action flushes them (emitting `CUT_SPEED_LASER_1`-if-changed, then `LAYER_FREQUENCY`-if-changed, `SELECT_LAYER`, `MIN_POWER_1`/`MAX_POWER_1` immediately before the `CUT_*` line); `set_mode`/`set_overscan` switch the layer mode / overscan mid-stream (change-gated); `frequency` only saves the value and defers its `LAYER_FREQUENCY` to the next power flush (emitted only when the frequency changed); `move_speed`/`pwm` expand to comments only; `select_laser(1)` emits `LASER_DEVICE_1` |
| Staging & getters | `stage_gluescript`, `stage_gluescript_delta`, `gluescript`/`rpascript` attributes — plus RPC-only getters `get_gluescript()`/`get_rpascript()` on the wrapper | `stage_gluescript` returns a SHA-256 signature; the direct driver exposes the attributes directly |
| Lifecycle & execution | `connect`, `disconnect`, `run`, `run_job`, `cancel_script` | `connect` returns bool; `start`/`stop` remain as deprecated aliases |
| Head/tail scripts | `set_head_script`, `set_tail_script`, `get_head_script`, `get_tail_script` | Configured before connection over RPC (see §3.6) |
| Listeners | `register_status_listener`, `register_error_listener`, `register_reply_listener`, and the `unregister_*` counterparts | Over RPC matched by equality, not identity (see §3.5) |
| Properties | `gluescript`, `rpascript`, `job_complete`, `is_connected`, `machine_status`, `current_status`, `protect_enabled` | `gluescript`/`job_complete` are live local on both; `rpascript` and the status snapshots are server-side over RPC (see §4.3) |
| Version | `get_version`, `version_mismatch` | RPC-only on the wrapper; the direct driver shares the process version (`ruida_pa.rpalib.version.__version__`) |
| Protection | `set_protect` | Blocks settings writes when enabled |
| Format utilities | `format_reply_value`, `format_reply`, `format_reply_list`, `decode_status_value` | Static on direct driver, instance methods over RPC |
| Jog & home | `jog_set_xy_speed`, `jog_set_z_speed`, `jog_set_u_speed`, `jog_set_xy_rel`, `jog_set_z_rel`, `jog_set_u_rel`, `jog_xy_to`, `jog_x_to`, `jog_y_to`, `jog_z_to`, `jog_u_to`, `jog_xy_rel`, `jog_x_rel`, `jog_y_rel`, `jog_z_rel`, `jog_u_rel`, `home`, `home_z`, `home_u` | Live-only commands, forwarded immediately |
| Z/U move stubs | `move_z_to`, `move_u_to`, `cut_z_to`, `cut_u_to` | Both raise `NotImplementedError` |

Identical call sites mean a job authored against one transport runs unchanged
against the other — except the wrapper-only getters `get_gluescript()` and
`get_rpascript()`, which have no direct counterpart (use the
`gluescript`/`rpascript` attributes instead), and the wrapper-only version
accessors `get_version()`/`version_mismatch` (a direct adapter is in the same
process as its driver, so its local `__version__` is authoritative). The same
testing patterns in §5 apply to both.

### 4.3 Behavioral Differences

Same surface, but a few behaviors differ by transport — know these
before switching.

| Aspect | Direct RdDriver | RpcRdDriver |
| ------ | --------------- | ----------- |
| Connection model | Constructor opens nothing; `connect()` opens the controller session later | Constructor opens an RPyC TCP connection to a running server immediately; requires the TUI process to be hosting it (see §3.1) |
| Constructor | `RdDriver()` — no required arguments | `RpcRdDriver()` — no required arguments; optional `host`/`port`/`token`/`config`/`timeout`; `RpcRdDriver(svc)` accepts a pre-connected root (backward-compat, see §3.2) |
| `gluescript` / `rpascript` visibility | Live mutable list attributes; the adapter can read them at any time | `gluescript` is the client's live local transcript (including unflushed lines); `rpascript` is a read-only snapshot of the server's last-flushed state |
| `job_complete` | Local property | Local property (set by `end_job()`), consistent with the direct driver |
| Listener delivery | Local callables invoked synchronously from the session thread | Callbacks cross the wire via RPyC netref proxies (see §3.5); identity matching is by equality, not identity — pass the SAME listener object to unregister |
| Error timing | Authoring errors raise at call time | Authoring errors raise at call time too — `ValueError` for `declare_layer` mode/overscan only; out-of-range power and `power_range` constraints (`min_power > max_power`, `min_power` below the power floor) emit `# warning:` comments instead of raising, consistent with the direct driver; `power_range` keeps its `_job_complete` fail-fast guard; a corrupted `max_cut_speed` surfaces as `ValueError` at the next `cut_*` action (flush), not at `power_range()` |
| `connect()` session location | Opens the controller session on THIS machine | Opens the session on the SERVER machine (wherever the TUI runs); an RPC `connect()` with a different `network_host`/`usb_device`/`protocol` replaces the active server-side session |
| Version reporting | Shares the process version (`ruida_pa.rpalib.version.__version__`) | `get_version()` reports the SERVER process version; `version_mismatch` compares it with the client's, so a client/server version mismatch is detectable (see §3.7) |
| Shutdown | `disconnect()` ends the controller session | `close()` ends the RPC connection (idempotent; closes only self-opened connections; post-close calls raise `RuntimeError("driver closed")` and `is_connected` reads False) |

`power_range` constraint violations (no declared layer) raise `ValueError`
at call time over RPC, exactly as on the direct driver; `min_power > max_power`
and `min_power` below the power floor emit `# warning:` comments into the
emitted rpascript instead of raising. `power_range` also keeps its
`_job_complete` fail-fast guard: a post-`end_job()` call raises
`RuntimeError` immediately rather than silently dropping the action. The
settings themselves are deferred: `power_range()`/`cut_speed()` save them
and the next `cut_*` action flushes the rpascript (see §3.8), so a corrupted
`max_cut_speed` surfaces as `ValueError` at the cut, not at `power_range()`.

RpcRdDriver buffers structural calls and flushes deltas at
`declare_layer`/`end_job` boundaries — see §3.8 — reducing round trips;
the direct driver builds the transcript in memory with no network at all.
RPC state visibility is server-side: status events, `machine_status`,
`current_status`, and positions all reflect the server's session. Over RPC the driver must
exist before `connect()` is meaningful — call `connect()` before authoring
live commands. The z/u stubs (`move_z_to`, `move_u_to`, `cut_z_to`,
`cut_u_to`) raise `NotImplementedError` on BOTH transports.

### 4.4 Worked Adapter Example

A minimal adapter that keeps the transport decision in ONE place:

```python
class ControllerAdapter:
    """Thin adapter over RdDriver or RpcRdDriver (single-reference switch)."""

    def __init__(self, use_rpc: bool = False):
        self._driver = RpcRdDriver() if use_rpc else RdDriver()
        self._rpc = use_rpc
        self._driver.register_status_listener(self._on_status)
        self._driver.register_error_listener(self._on_error)

    def _on_status(self, event) -> None:
        print(f"[STATUS] {event}")

    def _on_error(self, message: str) -> None:
        print(f"[ERROR] {message}")

    def ready(self) -> bool:
        return bool(self._driver.is_connected)

    def build_and_run(self, label: str = "adapter-job") -> None:
        d = self._driver
        d.new_gluescript()
        d.declare_job(label)
        d.declare_layer("cut", color="#000000", mode="VECTOR",
                        overscan="NONE", speed=100.0, frequency=20.0,
                        min_power_1=8.0, max_power_1=70.0)
        d.move_xy_to(0.0, 0.0)
        d.cut_xy_to(50.0, 0.0)
        d.cut_xy_to(50.0, 50.0)
        d.cut_xy_to(0.0, 50.0)
        d.cut_xy_to(0.0, 0.0)
        d.end_job()
        d.stage_gluescript()
        # a started session is required before run_job() executes the job
        d.run_job()

    def shutdown(self) -> None:
        if self._rpc:
            self._driver.close()   # ends the RPC connection
        else:
            self._driver.disconnect()    # ends the controller session


if __name__ == "__main__":
    adapter = ControllerAdapter(use_rpc="--rpc" in __import__("sys").argv)
    if adapter.ready():
        adapter.build_and_run()
    adapter.shutdown()
```

The transport decision lives in exactly one place — `__init__`; everything
after is transport-agnostic: the same methods, the same staging, the same
job flow. The §5 testing patterns run identically against either
transport. A robust adapter polls `is_connected` briefly (e.g. every
0.25s for up to 2s) after `connect()` before issuing live commands, since
the controller must confirm connection (respond to pings and status
messages) first.

---

## 5. Integration Testing Patterns

### Pattern 1 — Offline Script Validation

Validate script syntax and structure before sending to hardware:

```python
from ruida_pa.rpascript.interpreter import ScriptParser

parser = ScriptParser()
try:
    parsed = parser.parse_lines([
        "MOVE_FAR_XY X=100mm Y=200mm",
        "LASER_ON Power=80%",
        "END_JOB",
    ])
    print(f"Parsed {len(parsed)} commands successfully")
except ValueError as e:
    print(f"Script validation error: {e}")
```

To validate a gluescript transcript instead, re-stage it —
`stage_gluescript(lines)` raises `RuntimeError` on unknown commands or a missing
`end_job()`.

### Pattern 2 — Checksum Verification

Test checksum mismatch handling with `auto_checksum`:

```python
from ruida_pa.ruidadriver.ruida_driver import RdDriver

driver = RdDriver()
# With auto_checksum=False (default), mismatch raises ValueError
try:
    driver.run(["MOVE_FAR_XY X=100mm Y=200mm", "END_JOB = 99999"])
except ValueError as e:
    print(f"Expected checksum mismatch: {e}")

# With auto_checksum=True, it auto-fixes and continues
driver.run(["MOVE_FAR_XY X=100mm Y=200mm", "END_JOB = 99999"],
           auto_checksum=True)  # no error
```

### Pattern 3 — Workflow Composition

Test job assembly via GlueScript, staged without a connection:

```python
from ruida_pa.ruidadriver.ruida_driver import RdDriver

driver = RdDriver()

# Assemble a job with the high-level GlueScript API
driver.declare_job("Panel Cut", ref_point="MACHINE")

driver.declare_layer(
    "Engrave", "#000000",
    mode="VECTOR", speed=300.0,
    min_power_1=15.0, max_power_1=60.0
)

driver.move_xy_to(10.0, 10.0)
driver.cut_xy_to(210.0, 10.0)
driver.cut_xy_to(210.0, 110.0)
driver.cut_xy_to(10.0, 110.0)
driver.cut_xy_to(10.0, 10.0)

driver.end_job()

# Stage — validates structure without a connection
driver.stage_gluescript()
rpa = driver.rpascript
# Compose the staged job programmatically — run_job() when connected
```

Head/tail composition via `set_head_script`/`set_tail_script` remains available
for optional pre/postamble around the staged job.

### Pattern 5 — Re-queue on Disconnect

Test that `cancel_script()` correctly prevents re-queue on disconnect:

```python
from ruida_pa.ruidadriver.ruida_driver import RdDriver
import time

driver = RdDriver()
driver.connect(network_host="192.168.1.100")
driver.run(["MOVE_FAR_XY X=100mm Y=200mm" for _ in range(100)])

# Cancel mid-execution — current iteration won't requeue
driver.cancel_script()
# On disconnect: script is NOT re-queued (cancel flag is set)
```

---

## 6. Configuration Notes

- **Transport:** UDP (Ethernet) is default. TCP is available for controllers
  that take the command stream over port 50200 (e.g. RDC8445S) — pass
  `protocol="tcp"` on `connect()` (the `"udp"`/`"tcp"` values are
  `RdTransport.NETWORK_PROTOCOLS`). USB (serial via pyserial) is optional —
  pass `usb_device=` instead of or in addition to `network_host=` (`udp_host=` remains a deprecated alias).
- **Ping interval:** 5000ms default. Queries every 1000ms.
- **Timeouts:** Per-command timeout 250ms, gross timeout 15s for long operations (home sequences, etc.).
- **Connection retry:** Every 1000ms when not connected.

---

## 7. AI Agent Integration Guidelines

This section is for AI agents (e.g., OpenCode) that are tasked with
integrating RdDriver into an application.

### 7.1 Prerequisite Reading Chain

Before writing any integration code, read in this order:

1. **[AGENTS.md](../../AGENTS.md)** — Project overview, commands, architecture, key conventions
2. **[This guide](#1-introduction)** — Integration paths, patterns, pitfalls
3. **Relevant source files** (see below)

### 7.2 Key Source Files

| File | What It Contains |
|------|-----------------|
| `ruida_pa/ruidadriver/ruida_driver.py` | RdDriver class (full lifecycle, listeners, flow control) — composes a GlueScript instance (self._gluescript = GlueScript()) |
| `ruida_pa/rpascript/gluescript.py` | GlueScript — high-level job scripting (declare_job, declare_layer, move/cut, stage_gluescript); RdDriver composes it (self._gluescript = GlueScript()) |
| `ruida_pa/rpalib/rpyc_client.py` | RpcRdDriver: buffers layer actions, delta staging |
| `ruida_pa/rpascript/interpreter.py` | ScriptParser for offline validation |

### 7.3 What to Give an Agent

For best results, include in your prompt:
- **Specific source file paths** (use the table above)
- **Concrete integration goal** (e.g., "Write a class that connects to the controller, runs these 3 commands, and reports the response")
- **Acceptance criteria** (e.g., "Must compile, must handle RuntimeError when start() is not called first")
- **Target framework/tech stack** (e.g., "FastAPI background task", "Qt application", "CLI script")
- Use the GlueScript API (`gluescript.py`) to build jobs; reserve raw rpascript for simple commands (`GET_SETTING`) or workarounds (`inline()`).

### 7.4 Agent-Friendly Patterns

These patterns from §5 require no hardware or minimal hardware:

| Pattern | Why Agent-Friendly |
|---------|-------------------|
| **Pattern 1 (Offline Validation)** | Pure logic — no hardware needed. Tests script parsing only. |
| **Pattern 3 (Workflow Composition)** | Tests script assembly logic without connection. Validates structure only. |

### 7.5 Common Pitfalls

- **`run()` requires `connect()` first** — calling `run()` before `connect()` raises `RuntimeError("Script runner not started...")`. Always confirm the lifecycle order.
- **Only the current state is replayed, not history** — a status listener registered at any time (before `connect()`, mid-session, or after `disconnect()`) immediately receives the driver's current connection state (`CONNECTED`/transport or `DISCONNECTED`); events that occurred before registration are not replayed. Listeners persist across `connect()`/`disconnect()` cycles.
- **Checksum discrepancy** — `auto_checksum=True` may not match LightBurn captures. If comparing against LightBurn output, verify checksums independently.
- **No mock layer** — `RdDriver` talks to real hardware. It cannot simulate
  controller responses or inject fake status values. Unit tests requiring
  simulated hardware must implement their own mock layer.
- **`connect()` returns `False` on failure** — this is not an exception.
  The driver retries in background; poll the `is_connected` property for
  up to ~2s (e.g. every 0.25s) for the controller to confirm connection
  before sending commands.
- **`end_job()` is required before `stage_gluescript()`** — otherwise `RuntimeError`. Re-staging a transcript missing `end_job()` also raises (unless `require_complete=False`).
- **Jog, home, and job-control commands are live-only** — `jog_*` (incl. `jog_set_*`), `home`, `home_z`, `home_u`, `pause`, `resume`, `stop_job`, `reset` act on the live session, are never persisted to `.cglu`, and are skipped with a warning when re-staging.
- **`power()` is only valid for IMAGE/DEPTHMAP layers** — calling it on a VECTOR layer logs a warning and is ignored.

### 7.6 Verification Workflow

Since this project has no automated test infrastructure, agents should:

1. **Write a minimal smoke test** — instantiate `RdDriver`, register a listener, call `run` with an empty script, verify no crash.
2. **Run `python -m py_compile`** on all changed files to verify syntax.
3. **For cross-file changes**, also compile the files that import from changed modules.
