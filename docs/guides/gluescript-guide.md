# GlueScript Guide

**Format:** GlueScript (high-level) → rpascript (low-level)
**Source:** `ruida_pa/rpascript/gluescript.py` (GlueScript class)
**Consumed by:** `RdDriver.run_job()` via `RdDriver` which composes a `GlueScript` instance
**Status:** As-built (describes current implementation)

---

## 1. What is GlueScript?

GlueScript is a high-level scripting layer for Ruida laser controllers. It sits
between your application code and the low-level rpascript protocol, providing
a more expressive interface for defining laser jobs.

### Key Design

- **Three representations** are involved:
  - **gluescript** — the high-level commands (e.g., `move_xy_to(100.0, 50.0)`)
    that the user builds in the TUI.
  - **rpascript** — the low-level protocol commands (e.g.,
    `MOVE_FAR_XY X=100.000mm Y=50.000mm`) generated from gluescript.
  - **`.cglu`** — the on-disk persistence format for gluescript, used by
    `/gluescript save` and `/gluescript load`. The `.gs` extension was
    deliberately rejected (it conflicts with Google Apps Script).
- **Composition pattern** — `GlueScript` is a standalone scripting class that
  `RdDriver` composes (holds an instance of) rather than inherits from:
  `self._gluescript = GlueScript()` in `RdDriver.__init__`. `GlueScript`
  remains instantiable on its own as a pure transcript generator.
- **Command registry for re-staging** — gluescript lines can be re-processed
  through the command registry to regenerate rpascript, enabling iterative
  job editing.
- **Jogs, homing, and job-control are live-only** — Jog commands (`jog_*`),
  homing commands (`home`, `home_z`, `home_u`), and job-control commands
  (`pause`, `resume`, `stop_job`, `reset`) act on the live session and are
  never part of a saved job. Movement jogs, homing, and job-control actions
  execute immediately against the controller; `jog_set_*` config setters
  configure the live jog session (speeds and relative distances). None of
  these commands are ever persisted to `.cglu` files nor replayed from them.

### Why GlueScript?

Writing raw rpascript requires knowledge of coordinate system management,
near/far form selection, bounding box tracking, and protocol-specific mnemonics.
GlueScript handles all of this automatically:

- **Automatic bounding box tracking** — layer and document bounding boxes are
  expanded as you add moves and cuts.
- **Automatic near/far form selection** — the right move command (MOVE_NEAR_XY
  vs MOVE_FAR_XY) is chosen based on distance from the current position.
- **Current position tracking** — the script engine maintains the virtual head
  position so moves are always relative to the last known position.
- **Deferred variable expansion** — values like bounding box coordinates can be
  referenced as `{self.doc_tr_x}` and are filled in at finalization time.

Since rpascript represents the current understanding  of the Ruida controller protocol and is the result of the the combined efforts of several people who have contributed their discoveries over a period of several years. Little by little this understanding has grown but is by no means complete at this time. Because of this rpascript is subject to change as more discoveries are made. This can lead to revision hashing for applications needing to communicate with Ruida controllers of different types.  The goal of GlueScript is to insulate applications from as much of this thrashing and protocol idiosyncrasies as possible..

---

## 2. Architecture

```
┌──────────────────────────────────────────────────────────┐
│                     Your Application                      │
├──────────────────────────────────────────────────────────┤
│                     RdDriver (L6)                         │
│              (composes a GlueScript instance)             │
├──────────────────────────────────────────────────────────┤
│                      GlueScript                           │
│   ┌─────────────────┐  ┌───────────────────────────────────┐   │
│   │ gluescript      │  │ rpascript                         │   │
│   │ (high-level)    │  │ (low-level protocol lines)        │   │
│   ├─────────────────┤  ├───────────────────────────────────┤   │
│   │ declare_job()   │  │ REF_POINT_MACHINE                │   │
│   │ declare_layer() │  │ LAYER_COLOR Layer:0 ...           │   │
│   │ move_xy_to()    │  │ MOVE_NEAR_XY nearX=... nearY=...  │   │
│   │ cut_xy_to()     │  │ CUT_FAR_XY X=... Y=...            │   │
│   │ end_job()       │  │ END_JOB                           │   │
│   └─────────────────┘  └───────────────────────────────────┘   │
├──────────────────────────────────────────────────────────┤
│                   Ruida Controller                        │
└──────────────────────────────────────────────────────────┘
```

### File Layout

| Path | Role |
|------|------|
| `ruida_pa/rpascript/gluescript.py` | `GlueScript` class — high-level job scripting |
| `ruida_pa/ruidadriver/ruida_driver.py` | `RdDriver` — composes `GlueScript` to combine scripting with execution |
| `ruida_pa/rpascript/tui_adapter.py` | TUI adapter — `/gluescript` command implementation |

---

## 3. Workflow

A typical GlueScript session follows this sequence:

```
new_gluescript()
    ↓
declare_job(ref=point, ...)
    ↓
declare_layer(mode=..., ...)
    ↓
move_xy_to(...) / cut_xy_to(...) / power(...) / air_assist_on() / air_assist_off()
    ↓
declare_layer(mode=..., ...)
    ↓
move_xy_to(...) / cut_xy_to(...) / power(...) / scan_rows(...) / air_assist_on() / air_assist_off()
    ↓
end_job()
    ↓
stage_gluescript()
    ↓
run_job()   # no job argument — runs the rpascript most recently staged by stage_gluescript()
```

### Step-by-Step

1. **`new_gluescript()`** — Reset all script data for a fresh job. Clears both
   gluescript and rpascript lists, resets bounding boxes and the layer
   counter. Tracked position is preserved — only a fresh GlueScript instance
   starts at (0, 0, 0, 0); subsequent calls keep the tracked position, which
   during a live session follows the controller-reported machine position.

2. **`declare_job(ref=...)`** — Declare a new job with a reference point type.
   This resets all data (like `new_gluescript()`) and emits job header commands:
   reference point setup, `START_JOB`, job copies, and bounding box placeholders.

3. **`declare_layer(mode=...)`** — Declare a new layer with its configuration:
   mode, color, speed, power, overscan, etc. Increments the internal layer
   counter and emits layer setup rpascript commands.

4. **Add operations** — Within each layer, add moves, cuts, and power
   changes. Each of these operations generates both a gluescript line and
   corresponding rpascript lines. (Jog commands are live-only: movement
   jogs execute immediately and `jog_set_*` setters configure the live jog
   session — none of them are ever part of the saved job. Homing commands
   (`home`, `home_z`, `home_u`) are live-only too: `home()` jogs the XY
   axes to the current origin reference, while `home_z`/`home_u` home the
   machine immediately against the connected controller. See Section 5.)

5. **`end_job()`** — Complete the job definition. Emits `END_JOB` in the
   rpascript and marks the job ready for staging.

6. **`stage_gluescript()`** — Finalize the rpascript by expanding deferred
   variable references (like `{self.doc_tr_x}`). Returns the SHA-256
   signature of the staged gluescript transcript; the assembled rpascript
   is available via `driver.rpascript`.

7. **`run_job()`** — (Inherited from `RdDriver`) Composes head + job + tail
   scripts and queues them for background execution on the controller. Called
   with no `job` argument it runs the rpascript most recently staged by
   `stage_gluescript()`.

---

## 4. Python API Reference

### 4.1 Job Lifecycle

#### `new_gluescript()`

Reset all script data for a new job. Clears both gluescript (`self.gluescript`)
and rpascript (`self.rpascript`) lists, resets bounding boxes to their empty
(±inf) state, and the layer counter to 0. Tracked position is preserved — only
a fresh GlueScript instance starts at (0, 0, 0, 0); subsequent calls keep the
tracked position, which during a live session follows the controller-reported
machine position.

```python
driver = RdDriver()
driver.new_gluescript()
```

#### `declare_job(label: str, ref_point: str = "MACHINE", abs_xy: list[float] | None = None, columns: int = 1, rows: int = 1, xstep: float = 0.0, ystep: float = 0.0)`

Declare a new job. This resets all script data first (equivalent to calling
`new_gluescript()`), then emits the job header.

**Parameters:**

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `label` | `str` | (required) | Label to identify the job |
| `ref_point` | `str` | `"MACHINE"` | Reference point: `MACHINE`, `ABSOLUTE`, `CURRENT`, `SET_POINT` |
| `abs_xy` | `list[float] \| None` | `None` | Absolute XY coordinate (required only for `ABSOLUTE` ref_point) |
| `columns` | `int` | `1` | Number of columns for job copies |
| `rows` | `int` | `1` | Number of rows for job copies |
| `xstep` | `float` | `0.0` | X step distance in mm between job copies |
| `ystep` | `float` | `0.0` | Y step distance in mm between job copies |

**Reference point types:**

| Ref Point | Description |
|-----------|-------------|
| `MACHINE` | Use machine origin (absolute coordinate system) |
| `ABSOLUTE` | Jog to specified `abs_xy` first, then use current position |
| `CURRENT` | Use current head position as reference |
| `SET_POINT` | Use the anchor point (previously set by operator) |

**Raises:** `ValueError` if `ref_point` is invalid.

```python
driver.declare_job("My Job", ref_point="MACHINE")
driver.declare_job("Panel Cut", ref_point="ABSOLUTE", abs_xy=[100.0, 50.0])
driver.declare_job("Array Job", ref_point="MACHINE", columns=2, rows=3, xstep=100.0, ystep=100.0)
```

#### `end_job()`

Complete the job definition. Marks the job as ready for staging and emits
`END_JOB` in the `rpascript`.

**Raises:** `RuntimeError` if called twice or before `declare_job()`.

```python
driver.end_job()
```

### 4.2 Layer Management

#### `declare_layer(label: str, color: str, mode: str = "VECTOR", overscan: str = "NONE", speed: float = 100.0, frequency: float = 20.0, min_power_1: float = 8.0, max_power_1: float = 70.0)`

Declare a new layer. Increments the internal layer counter and emits layer
configuration rpascript commands.

**Parameters:**

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `label` | `str` | (required) | Label for the layer |
| `color` | `str` | (required) | Color formatted as `#rrggbb` |
| `mode` | `str` | `"VECTOR"` | Layer mode: `VECTOR`, `RASTER`, `DITHER`, `IMAGE`, `DEPTHMAP` |
| `overscan` | `str` | `"NONE"` | Overscan mode: `NONE`, `X`, `X_BI`, `Y`, `Y_BI`, `XY` |
| `speed` | `float` | `100.0` | Layer speed in mm/s |
| `frequency` | `float` | `20.0` | Laser PWM frequency in KHz |
| `min_power_1` | `float` | `8.0` | Minimum layer power percent for head 1 |
| `max_power_1` | `float` | `70.0` | Maximum layer power percent for head 1 |

**Power validation:**

- `min_power_1` below the power floor (default 8%) emits a `# warning:`
  comment into the layer's rpascript attributes (and logs a warning) — CO2
  lasers will not reliably fire below this threshold.
- `max_power_1` above 70% emits a `# warning:` comment into the layer's
  rpascript attributes (and logs a warning) — CO2 laser tube life is reduced
  at higher power settings.

The `frequency` parameter is emitted as a `LAYER_FREQUENCY` line in the
layer's rpascript attributes, e.g.
`LAYER_FREQUENCY Laser:0 Layer:0 Freq:20.000KHz` for the default value.

**Speed tracking:** `declare_layer()` records its `speed` argument as the
current layer's cut speed. The next `power_range()` call scales its emitted
minimum from this value (see §4.4) until `cut_speed()` overrides it. The
layer's declared `min_power_1` is emitted unchanged — only the
`power_range()` emission is scaled.

**Raises:** `ValueError` if mode or overscan is invalid.

```python
driver.declare_layer("Engrave", "#000000", mode="VECTOR", speed=300.0, min_power_1=15.0, max_power_1=60.0)
driver.declare_layer("Cut", "#FF0000", mode="VECTOR", speed=50.0, min_power_1=20.0, max_power_1=85.0)
driver.declare_layer("Grayscale", "#808080", mode="IMAGE", overscan="X")
```

### 4.3 Layer Actions

#### `move_xy_to(x: float, y: float)`

Move the laser head to absolute XY coordinates relative to the job reference
point, without firing the laser. Automatically selects near or far form based
on distance from the current position. The move is routed to the currently
active layer (the last declared layer); there is no layer argument.

**Parameters:**

| Parameter | Type | Description |
|-----------|------|-------------|
| `x` | `float` | Absolute X coordinate in mm |
| `y` | `float` | Absolute Y coordinate in mm |

```python
# Near form — target within -8.192..+8.191 mm of current position
driver.move_xy_to(3.5, 2.0)
# Produces: MOVE_NEAR_XY nearX=3.500mm nearY=2.000mm

# Far form — target beyond the near range
driver.move_xy_to(100.0, 50.0)
# Produces: MOVE_FAR_XY X=100.000mm Y=50.000mm
```

#### `cut_xy_to(x: float, y: float)`

Move the laser head to absolute XY coordinates while cutting (laser enabled).
Same near/far form selection as `move_xy_to`. The cut is routed to the
currently active layer.

```python
# Near form — target within -8.192..+8.191 mm of current position
driver.cut_xy_to(3.5, 2.0)
# Produces: CUT_NEAR_XY nearX=3.500mm nearY=2.000mm

# Far form — target beyond the near range
driver.cut_xy_to(200.0, 100.0)
# Produces: CUT_FAR_XY X=200.000mm Y=100.000mm
```

#### `power(percent: float | None = None)`

Set the immediate laser power percentage for the currently active layer. Only
valid for `IMAGE` and `DEPTHMAP` layer modes. In other modes, a warning is
logged and the call is ignored.

`set_mode()` can switch the current layer to `IMAGE`/`DEPTHMAP` mid-stream, so
`power()` becomes usable within a layer that was declared in another mode.

**Parameters:**

| Parameter | Type | Description |
|-----------|------|-------------|
| `percent` | `float` | Power percentage (0–100) |

```python
driver.power(45.0)
# Produces: IMD_POWER_1 Power:45.0%
```

#### `power_range(min_power: float | None = None, max_power: float | None = None)`

Set the min/max power range percentages used to ramp laser power during
accel/decel for the currently active layer. The settings are **deferred**:
`power_range()` saves the resolved range (with a dirty flag) and the next
`cut_*` action flushes it — the rpascript lines are emitted immediately
before the `CUT_*` line, in this order: `CUT_SPEED_LASER_1` (only when
`cut_speed()` was called since the last flush), `LAYER_FREQUENCY` (only
when the frequency changed since the last `power_range()` call, then the
change flag is cleared), `SELECT_LAYER`, `MIN_POWER_1`, `MAX_POWER_1`:

```python
driver.frequency(30.0)                    # saves 30.0 and sets the change flag
driver.power_range(min_power=15.0, max_power=80.0)  # saves the range (pending)
driver.cut_xy_to(10.0, 10.0)              # flushes the pending settings, then cuts
# Produces (immediately before the CUT_* line):
#   LAYER_FREQUENCY Laser:0 Layer:0 Freq:30.000KHz
#   SELECT_LAYER Layer:0
#   MIN_POWER_1 Power:63.75%
#   MAX_POWER_1 Power:80.0%
#   # warning: max_power_1 80.0% exceeds the recommended maximum of 70%
#   CUT_FAR_XY X=10.000mm Y=10.000mm
```

Values are formatted with Python's default float formatting (e.g.
`MIN_POWER_1 Power:10.0%`); a scaled minimum may carry more decimals (e.g.
`MIN_POWER_1 Power:63.75%`).
Omitted arguments fall back to the current layer's declared
`min_power_1`/`max_power_1` from `declare_layer()` (defaults 8.0/70.0), so
`power_range()`, `power_range(max_power=85)`, and `power_range(10)` are all
valid.

`power_range()` is a **saved-job command** — it is persisted to, and replayed
from, `.cglu` files (unlike jog/home commands, which are live-only). It may
be used in `IMAGE`/`DEPTHMAP` layers as well.

**Emission timing (flush at cut):** pending settings are emitted only by a
following `cut_*` action. Pending settings with no following cut are
dropped at the `declare_layer()` boundary or at end-of-job — they never
reach the `rpascript`. When both `cut_speed()` and `power_range()` are
pending, the flush emits `CUT_SPEED_LASER_1` first, then the power block,
so the power minimum is scaled against the speed that is about to be cut.

**Effective-min power scaling:** when `power_scaling_enabled` is True (the
default), the emitted minimum rises as the layer's cut speed decreases. The
speed is tracked from `declare_layer()`'s `speed` argument and overridden by
each `cut_speed()` call. At `max_cut_speed` (default 400 mm/s) or above the
resolved minimum is emitted unchanged; at zero speed the emitted minimum
equals the maximum. The emitted minimum is clamped to at most the maximum.
When scaling is disabled the resolved minimum is emitted unchanged (no clamp
— `power_range(70, 50)` still emits `[70, 50]` with a warning). The layer's
declared minimum is never scaled; only the `power_range()` emission is. The
scaling is computed at flush time from the pending range and the current
layer speed.

**Sticky scaling:** a mid-layer `cut_speed()` change WITHOUT a subsequent
`power_range()` does not re-scale already-emitted power. The power lines
were flushed (and scaled) at the previous cut; only a new `power_range()`
re-emits them, scaled against the speed at that flush.

**Configuration** (per-instance, never reset by `new_gluescript()` or
re-staging; setters are exposed over RPC and via the `/power_scale` TUI
command):

- `max_cut_speed` (default `400.0` mm/s) — the maximum cut speed supported
  by the hardware; `set_max_cut_speed(speed)` raises `ValueError` unless
  `speed > 0`. Live-only config: it sets the flag but records no transcript
  line.
- `power_floor` (default `8.0`%) — the minimum power at which the laser
  fires; biases the scaling calculation and replaces the hard-coded 8%
  warning threshold; `set_power_floor(floor)` raises `ValueError` unless
  `0 <= floor <= 100`. Live-only config: it sets the flag but records no
  transcript line.
- `power_scaling_enabled` (default `True`) — master switch;
  `set_power_scaling_enabled(enabled)` coerces to `bool`. Unlike the other
  two setters it **is** a storable transcript command: each call appends
  `set_power_scaling_enabled(<bool>)` to the gluescript transcript, so a
  persisted `.cglu` replays it and the flag is restored before the next
  `power_range()` flush. Emit the line **after** `declare_job()` —
  `declare_job()` resets the transcript, silently dropping any line that
  precedes it. It is also exempt from the job-running guard (togglable
  while a job runs).

**Frequency gating:** `frequency()` only saves the value and sets a change
flag; the `LAYER_FREQUENCY` line is emitted by the flush (before
`SELECT_LAYER`) only when the frequency changed. A frequency change
therefore only takes effect when followed by a power change, and a power
change requires a preceding layer selection.

**Constraints** (a layer must be declared first — that raises `ValueError`
on the direct path, surfacing as `RuntimeError` when re-staging a persisted
transcript; the power constraints below emit `# warning:` comments instead
of raising):

- A layer must be declared first.
- `min_power` exceeding `max_power` emits a `# warning:` comment into the
  layer's action block.
- `min_power` below the power floor emits a `# warning:` comment into the
  layer's action block (mirroring `declare_layer`); `max_power` above 70%
  logs a warning and emits a `# warning:` comment.

`power_range()` may be called **multiple times per layer**, including between
`jog_*`/`move_*`/`cut_*` actions: each call replaces the pending range, so
only the LAST call before a cut is flushed (emitting `SELECT_LAYER`,
`MIN_POWER_1`/`MAX_POWER_1` into the layer's action block at the cut
position, overriding the ramp range from that point onward). Omitted args
always resolve from the layer's declared powers (not the previous
`power_range()` call). Ordering is not constrained against raw injection via
`inline()`/`add_layer_action()` either.

#### `set_mode(mode: str)`

Switch the current layer to another layer mode mid-stream. Changes the mode
used by downstream gating (e.g. `power()` only fires in `IMAGE`/`DEPTHMAP`
layers) and forces the mode's overscan override when the effective overscan
differs.

**Parameters:**

| Parameter | Type | Description |
|-----------|------|-------------|
| `mode` | `str` | Layer mode: `VECTOR`, `RASTER`, `DITHER`, `IMAGE`, `DEPTHMAP` |

The rpascript is **change-gated**: a switch to the layer's current mode emits
only the transcript line and no rpascript at all. A mid-stream mode switch has
**no direct rpascript line** beyond overscan-forcing: switching to `VECTOR`
re-emits `OVERSCAN_OFF` (when the effective overscan differs), and switching
to a non-override mode (`RASTER`/`DITHER`/`IMAGE`/`DEPTHMAP`) emits nothing —
an explicitly set overscan persists across the switch and must be cancelled
with `set_overscan("NONE")`. A declared overscan is **not** restored when
returning to a non-override mode; the caller restores it via `set_overscan`.

```python
driver.set_mode('RASTER')   # no rpascript (RASTER has no overscan override)
driver.set_mode('VECTOR')   # Produces: OVERSCAN_OFF (VECTOR forces NONE)
```

**Constraints** (a layer must be declared first — that raises `ValueError` on
the direct path, surfacing as `RuntimeError` when re-staging a persisted
transcript):

- A layer must be declared first.
- `mode` must be one of `VECTOR`, `RASTER`, `DITHER`, `IMAGE`, `DEPTHMAP`.

`set_mode()` is a **saved-job command** — it is persisted to, and replayed
from, `.cglu` files.

#### `set_overscan(overscan: str)`

Set the overscan mode for the current layer at the call position. Unlike
`declare_layer()`, this method does **not** consult the `VECTOR` mode override:
the caller has opted into explicit per-section overscan, so the requested mode
is emitted verbatim into the current layer's action block at the call position.
This allows per-section overscan within a single layer.

**Parameters:**

| Parameter | Type | Description |
|-----------|------|-------------|
| `overscan` | `str` | Overscan mode: `NONE`, `X`, `X_BI`, `Y`, `Y_BI`, `XY` |

The rpascript is **change-gated**: setting the effective overscan to its
current value emits only the transcript line.

```python
driver.set_overscan('X')   # Produces: OVERSCAN_H_UNI
driver.set_overscan('NONE')  # Produces: OVERSCAN_OFF
```

**Constraints** (a layer must be declared first — that raises `ValueError` on
the direct path, surfacing as `RuntimeError` when re-staging a persisted
transcript):

- A layer must be declared first.
- `overscan` must be one of `NONE`, `X`, `X_BI`, `Y`, `Y_BI`, `XY`.

`set_overscan()` is a **saved-job command** — it is persisted to, and replayed
from, `.cglu` files.

#### `air_assist_on()`

Enable air assist for the current layer. Expands to `AIR_ASSIST_ON` in the
layer's action block.

```python
driver.air_assist_on()
# Produces: AIR_ASSIST_ON
```

#### `air_assist_off()`

Disable air assist for the current layer. Expands to `AIR_ASSIST_OFF` in the
layer's action block.

```python
driver.air_assist_off()
# Produces: AIR_ASSIST_OFF
```

#### `cut_speed(speed: float)`

Set the cut speed for the currently active layer, in mm/s, dynamically
varying the cut speed between cuts. The speed is **deferred**: `cut_speed()`
saves the value (with a dirty flag) and the next `cut_*` action flushes it —
the `CUT_SPEED_LASER_1` action is emitted immediately before the `CUT_*`
line:

```python
driver.cut_speed(80.0)
driver.cut_xy_to(10.0, 10.0)   # flushes the pending speed, then cuts
# Produces (immediately before the CUT_* line):
#   CUT_SPEED_LASER_1 Layer:0 Speed=80.0
#   CUT_NEAR_XY nearX=10.000mm nearY=10.000mm
```

The layer index is emitted 0-based (matching the controller and the layer
attributes), and the speed is emitted with an `=` separator and no unit. The
staging warning (`GlueScript used move_speed/pwm - these expand to
comments only; move speed/pulse width will not change`) informs the user when
any of the two remaining comment-only actions are used; it fires once per
stage (once per delta over RPC). `cut_speed()` is a **saved-job command** — it
is persisted to, and replayed from, `.cglu` files (unlike jog/home commands,
which are live-only).

**Emission timing (flush at cut):** pending settings are emitted only by a
following `cut_*` action. Pending settings with no following cut are dropped
at the `declare_layer()` boundary or at end-of-job — they never reach the
`rpascript`. When both `cut_speed()` and `power_range()` are pending, the
flush emits `CUT_SPEED_LASER_1` first, then the power block, so the power
minimum is scaled against the speed that is about to be cut.

**Speed tracking:** `cut_speed()` records its value as the current layer's
cut speed, overriding the speed declared by `declare_layer()`. The flush
scales the pending power minimum from this value (see §4.4).
`move_speed()` does NOT update the tracked cut speed — only `declare_layer()`
and `cut_speed()` do.

#### `move_speed(speed: float)`

Set the move speed for the currently active layer, in mm/s. Expands to a `#`
comment placeholder in the layer's action block:

```python
driver.move_speed(300.0)
# Produces: # move_speed(300.0)
```

As with `move_speed`, the expansion is a `#` comment because the correct Ruida
speed command is not yet verified/supported in rpascript — the job's actual
move speed will NOT change, and the same staging warning applies (once per
stage, i.e. once per delta over RPC).

#### `frequency(frequency: float)`

Set the laser pulse frequency for the following cuts in the currently active
layer. `frequency()` only saves the value and sets a change flag; it does NOT
emit a `LAYER_FREQUENCY` action directly. The next `cut_*` action flushes it —
the `LAYER_FREQUENCY` line is emitted (before `SELECT_LAYER`) only when the
frequency changed, and only when a `power_range()` is also pending — a
frequency change only takes effect when followed by a power change:

```python
driver.frequency(30.0)                    # saves 30.0 and sets the change flag
driver.power_range(15.0, 80.0)            # saves the range (pending)
driver.cut_xy_to(10.0, 10.0)              # flushes the pending settings, then cuts
# Produces (immediately before the CUT_* line):
#   LAYER_FREQUENCY Laser:0 Layer:0 Freq:30.000KHz
#   SELECT_LAYER Layer:0
#   MIN_POWER_1 Power:63.75%
#   MAX_POWER_1 Power:80.0%
#   # warning: max_power_1 80.0% exceeds the recommended maximum of 70%
#   CUT_FAR_XY X=10.000mm Y=10.000mm
```

Calling `frequency()` with the layer's current frequency (the value declared
in `declare_layer()`, or the last saved value) does not set the change flag,
so no `LAYER_FREQUENCY` line is emitted by the flush. The layer index is
emitted 0-based (matching the controller and the layer attributes), and the
frequency is emitted in KHz with three decimal places. `frequency()` is a
**saved-job command** — it is persisted to, and replayed from, `.cglu` files
(unlike jog/home commands, which are live-only).

#### `pwm(duration: float)`

Set the laser pulse width in microseconds for the currently active layer. The
maximum pulse width is 1mS (1000µs); a duration above 1000 logs a warning
(`pwm(1500.0) duration exceeds the 1000us (1mS) maximum laser pulse width`)
but the value is still recorded. Expands to a `#` comment placeholder in the
layer's action block:

```python
driver.pwm(200.0)
# Produces: # pwm(200.0)
```

With a Ruida controller this setting requires a `SET_SETTING` command, which
is not yet verified/supported in rpascript — so, as with `move_speed`, the
expansion is a `#` comment placeholder and the job's actual pulse width will
NOT change; the same staging warning applies (once per stage, i.e. once per
delta over RPC).

#### `select_laser(laser: int)`

Select the laser head used by the following actions in the currently active
layer. The argument is 1-based. Unlike the two comment-only methods above,
this one has a real expansion: `select_laser(1)` emits `LASER_DEVICE_1` in the
layer's action block:

```python
driver.select_laser(1)
# Produces: LASER_DEVICE_1
```

Only laser head 1 is currently wired in `rpascript`. Selecting any other head
logs a warning
(`select_laser(2) ignored - only laser head 1 is currently wired in
rpascript`) and emits nothing, so the job keeps a single-head transcript.

#### `pierce(duration: float)`

Pierce the laser **in place** at the current position for `duration`
milliseconds, then continue with the next action — the "pierce on move"
pattern. The head does not move while the laser fires: position it first with
`move_xy_to()`/`cut_xy_to()`, pierce, then move on. Expands to `CUT_PIERCE`
using the rpascript `TIME` format:

```python
driver.move_xy_to(365.0, 225.0)
driver.pierce(100.0)
driver.move_x_to(360.0)
# Produces:
#   MOVE_FAR_XY X=365.000mm Y=225.000mm
#   CUT_PIERCE 100.000mS
#   MOVE_NEAR_X nearX=-5.000mm
```

This is the GlueScript equivalent of a MeerK40t `DwellCut` or the RDWorks
"dots" processing mode. `duration` must be finite and `>= 0`, otherwise a
`ValueError` is raised.

#### `add_delay(duration: float)`

Add `duration` milliseconds of delay to **each cut segment** in the current
layer (the Ruida per-segment delay). Mirrors a MeerK40t `WaitCut`-style
non-laser pause. Expands to `ADD_CUT_DELAY`:

```python
driver.add_delay(5.0)
# Produces: ADD_CUT_DELAY 5.000mS
```

`duration` must be finite and `>= 0`, otherwise a `ValueError` is raised.

#### `laser_on_delay(duration: float)`

Set the current layer's **delay before the laser fires** to `duration`
milliseconds. Expands to `LASER_ON_DELAY` at the call position:

```python
driver.laser_on_delay(2.0)
# Produces: LASER_ON_DELAY 2.000mS
```

`duration` must be finite and `>= 0`, otherwise a `ValueError` is raised.

#### `laser_off_delay(duration: float)`

Set the current layer's **delay after the laser stops** to `duration`
milliseconds. Expands to `LASER_OFF_DELAY` at the call position:

```python
driver.laser_off_delay(3.0)
# Produces: LASER_OFF_DELAY 3.000mS
```

`duration` must be finite and `>= 0`, otherwise a `ValueError` is raised.

All four delay methods are **saved-job commands** — persisted to, and replayed
from, `.cglu` files alongside the other authoring actions. Unlike the
deferred settings emitted by `cut_speed()`/`power_range()`, each is a plain
action appended at the call position (like `air_assist_on()`/`select_laser()`):
pending `cut_speed`/`power` settings stay pending until the next `cut_*`
action. None of the four is comment-only — contrast with `pwm()`, which emits
no real command.

#### `scan_rows(rows, origin, step, bidirectional=True, horizontal=True)`

Raster-fill the current `IMAGE`/`DEPTHMAP` layer using **run-chunked scan
rows** — roughly one line per power-run instead of three lines per pixel (the
per-pixel `power()` + `move`/`cut` equivalent). It is intended for hosts (e.g.
MeerK40t) that convert a raster to a row-major power matrix before sending.

- **`rows`** — row-major power percentages; `rows[r][c]` is the power (0-100)
  at pixel `(c, r)`; `0.0` = laser off.
- **`origin`** — `(x, y)` of pixel `(0, 0)`, in mm absolute job-reference
  coords.
- **`step`** — `(step_x, step_y)` pixel pitch in mm.
- **`bidirectional`** — alternate scan direction between rows (a cross-axis
  move only); `False` returns along the scan axis.
- **`horizontal`** — scan axis: `True` scans along X (rows advance in Y),
  `False` scans along Y (rows advance in X).

Consecutive pixels whose power matches (within 0.5%) collapse into one run: a
single `CUT_NEAR_X`/`CUT_FAR_X` (`_Y` for a vertical scan) spans the run, and a
`0.0` run emits a `MOVE_*` instead. `IMD_POWER_1` and `IMD_POWER_3` are
emitted only when the run's power differs from the last emitted value —
`_current_imd_power` is shared with `power()`, so the two styles interleave
cleanly in one layer.

Raises `ValueError` when no layer is declared, when the layer mode is not
`IMAGE`/`DEPTHMAP`, or when `rows`/`origin`/`step` are malformed (ragged or
empty rows, non-finite or zero step).

```python
driver.scan_rows(
    [
        [0.0, 50.0, 50.0, 0.0],
        [0.0, 50.0, 50.0, 0.0],
    ],
    (10.0, 10.0),
    (0.1, 0.1),
    True,
    True,
)
# Row 0: MOVE to (10,10), IMD_POWER 50, CUT along X; row 1: cross-axis move,
# IMD_POWER 0, MOVE along X; etc. - one rpascript line per power run.
```

Note the transcript records the call as **one logical command** that may be
serialized across multiple physical lines (see §6.2); the positional form
above is the canonical `.cglu` representation.

#### `jog_xy_to(x: float, y: float)`

Jog the laser head to an absolute XY coordinate. Generates a speed command
followed by a `JOG_XY` command relative to the machine origin.

```python
driver.jog_xy_to(x=50.0, y=50.0)
# Produces:
#   SPEED_LASER_1 100
#   JOG_XY Rel:MACHINE X=50.0mm Y=50.0mm
```

### 4.4 Single-Axis Operations

GlueScript also provides single-axis variants for each operation:

| Method | Description |
|--------|-------------|
| `move_x_to(x)` | Move on X axis only |
| `move_y_to(y)` | Move on Y axis only |
| `cut_x_to(x)` | Cut on X axis only |
| `cut_y_to(y)` | Cut on Y axis only |
| `jog_x_to(x)` | Jog on X axis only |
| `jog_y_to(y)` | Jog on Y axis only |

`move_x_to`, `move_y_to`, `cut_x_to`, and `cut_y_to` are **layer actions**:
each emitted command is recorded in the current layer's action list (like
`move_xy_to`/`cut_xy_to`). The `jog_*` variants are live-only actions and are
never persisted.

### 4.5 Jog Configuration

Configure jog speeds and relative distances:

```python
driver.jog_set_xy_speed(150.0)    # XY jog speed in mm/s
driver.jog_set_z_speed(50.0)      # Z jog speed in mm/s
driver.jog_set_u_speed(50.0)      # U jog speed in mm/s
driver.jog_set_xy_rel(25.0)       # Relative XY jog distance
driver.jog_set_z_rel(10.0)        # Relative Z jog distance
driver.jog_set_u_rel(10.0)        # Relative U jog distance
```

The setters configure the live jog session only — they never produce
gluescript lines (they are live-only, see Section 5).

Relative jog methods use the configured distances as defaults when called
without arguments:

```python
driver.jog_xy_rel()               # Uses x_rel and y_rel (default 10.0 mm)
driver.jog_xy_rel(x=20.0, y=15.0)  # Override for this call
driver.jog_z_rel(z=5.0)
```

### 4.5.1 Homing

Home the machine axes. Homing commands are bare no-parameter mnemonics:
`home()` expands to two rpascript lines (jogging the X and Y axes to the
origin reference), while `home_z`/`home_u` expand to a single line each:

```python
driver.home()     # Produces: SPEED_LASER_1 <jog_xy_speed>, JOG_XY Rel:MACHINE X=0mm Y=0mm
driver.home_z()   # Produces: HOME_Z
driver.home_u()   # Produces: HOME_U
```

| Method | Expands to | Description |
|--------|------------|-------------|
| `home()` | `SPEED_LASER_1 <jog_xy_speed>`, `JOG_XY Rel:MACHINE X=0mm Y=0mm` | Jog X and Y axes to the current origin reference |
| `home_z()` | `HOME_Z` | Home Z axis |
| `home_u()` | `HOME_U` | Home U axis (rotary) |

Homing commands are **live-only**, like movement jogs: they execute
immediately against a connected controller, are never appended to the
gluescript, and their lines in a `.cglu` file are ignored with a warning
on load (see Section 5).

### 4.5.2 Job Control

Control the running job. Job-control commands are bare no-parameter mnemonics
expanding to rpascript lines:

```python
driver.pause()        # Produces: PAUSE_JOB
driver.resume()       # Produces: RESUME_JOB
driver.stop_job()     # Produces: STOP_JOB
driver.reset()        # Produces: STOP_JOB then HOME_XY
```

| Method | Expands to | Description |
|--------|------------|-------------|
| `pause()` | `PAUSE_JOB` | Pause the current job |
| `resume()` | `RESUME_JOB` | Resume the paused job |
| `stop_job()` | `STOP_JOB` | Stop the current job |
| `reset()` | `STOP_JOB` then `HOME_XY` | Stop the current job and home X and Y axes |

Job-control commands are **live-only**, like homing: they execute immediately
against a connected controller, are never appended to the gluescript, and
their lines in a `.cglu` file are ignored with a warning on load (see
Section 5).

### 4.5.3 Job-Running Guard

While the controller is running a job, every GlueScript command except the
job-control commands and the guard-exempt `set_power_scaling_enabled`
(config setter, togglable at any time) raises `JobRunningError` (a
`RuntimeError` subclass) instead of executing. The guard covers all 46
guarded commands — every registry command except
`pause`/`resume`/`stop_job`/`reset` and the exempt config setter, plus
`stage_gluescript`, `stage_gluescript_delta`, `run`, and `run_job` — so
authoring, staging, jog, home, and run calls are all rejected while a job
runs.

The job-control commands (`pause`, `resume`, `stop_job`, `reset`) remain
available at all times: they are the only way to pause, resume, stop, or
reset a running job, so they bypass the guard and reach the controller
immediately.

Detection is not instantaneous: the direct driver's `_job_running()` reads
the last status query reply, so a job that starts between status polls is
not seen until the next poll (up to 0.5s later). Over RPC, `RpcRdDriver`
reads a status-event cache with the same poll-driven freshness.

### 4.6 Utilities

#### `comment(comments: list[str])`

Append comment lines to the ruida_pa.rpascript. Each comment is prefixed with `# `.

```python
driver.comment(["Setup complete", "Starting engrave pass"])
```

#### `inline(commands: list[str])`

Insert raw rpascript commands directly into the assembled output at the call
point. Intended for working around issues or experimentation — a need for
`inline()` suggests a new GlueScript method may be needed.

Inline commands land positionally, exactly where they were called:

- **Before the first layer is declared** — right after the job header (after
  the `JOB_COPIES ...` line), before the first layer's attribute lines.
- **Inside a declared layer** — in that layer's action block, between the
  surrounding actions at the call position.
- **After `end_job()`** — just before the closing `END_JOB` line.

For example, an `inline()` call between two actions keeps that position in
the assembled rpascript:

```python
driver.declare_job("Plate", "MACHINE")
driver.declare_layer("Outline", "#0000FF", mode="VECTOR", overscan="NONE", speed=120.0)
driver.move_xy_to(50.0, 50.0)
driver.inline(["AIR_ASSIST_ON", "LASER_ON"])   # inserted between the two actions
driver.cut_xy_to(150.0, 50.0)
driver.end_job()
```

stages to:

```
MOVE_FAR_XY X=50.000mm Y=50.000mm
AIR_ASSIST_ON
LASER_ON
CUT_FAR_XY X=150.000mm Y=50.000mm
```

A warning is logged during staging if `inline()` was used.

#### VSCode extension support

The repo ships a workspace extension at
`.vscode/extensions/local.gluescript-rpascript/` providing syntax
highlighting, language configuration, and snippets for `.cglu`
(GlueScript) and `.rds` (rpascript) files. Opening the repo as the VSCode
workspace root prompts a one-time install, after which the extension
auto-loads for this workspace. The extension ships 22 GlueScript snippets
for the persisted methods (23 persisted methods in total); rpascript gets
structural command highlighting plus lowercase-directive
keywords.

### 4.7 Staging and Execution

#### `stage_gluescript(gluescript: list[str] | None = None) -> str`

Finalize the rpascript, expanding deferred variable references.

- When `gluescript` is `None`: finalizes the currently generated `rpascript`.
- When `gluescript` is provided: re-generates rpascript by processing each
  gluescript command line through the command registry, then finalizes.

**Returns:** `str` — the SHA-256 signature (hex) of the staged gluescript
transcript (the finalized rpascript is available via `driver.rpascript`).

**Raises:** `RuntimeError` if `end_job()` has not been called.

**Incremental staging over RPC:** the `RpcRdDriver` client does not call
`stage_gluescript()` at every boundary. Instead it buffers structural and
layer-action calls locally and, at each `declare_layer`/`end_job` boundary,
calls `stage_gluescript_delta(flushed_count, delta_lines, require_complete)`,
which replays ONLY the newly appended transcript lines onto the driver's
existing staged state without reset. The same `_assemble_rpascript` assembly
runs, so the staged rpascript is identical to a full re-stage; only the replay
cost differs (O(Δ) per flush instead of O(L·N)). When the `flushed_count`
guard fails (transcript out of sync), the client falls back to a full
`stage_gluescript()` re-stage. Clients using this path must connect with RPyC
protocol config `{"import_custom_exceptions": True, "instantiate_custom_exceptions":
True}` so server-raised `GlueScriptDeltaMismatchError` is reconstructed
client-side and the fallback can trigger (see "RPyC protocol configuration"
in the [integration guide §3.8 batching section](integration-guide.md#38-batching-layer-actions-over-rpc)).

```python
driver.stage_gluescript()
rpa_lines = driver.rpascript
print(f"Generated {len(rpa_lines)} rpascript lines")
```

#### `run_job(job: list[str] | None = None, auto_checksum: bool = False)`

(Inherited from `RdDriver`) Queue a job for execution, composing head + job +
tail scripts, then sending the result to the controller. When `job` is
omitted, the rpascript most recently staged by `stage_gluescript()` is run.

```python
# Stage then execute
driver.stage_gluescript()
driver.run_job()
# Or use the combined approach via the TUI
```

### 4.7.1 Getters

These getters return **copies** of the driver's scripting state — never
aliases — so mutating the returned list cannot corrupt the driver.

#### `get_gluescript() -> list[str]`

Return a copy of the gluescript transcript (the DSL lines, e.g.
`declare_job(...)`, `move_xy_to(...)`). Adapter-level getter exposed over
RPC (also accessible as the `driver.gluescript` attribute on the driver);
returns `[]` when no driver.

#### `get_rpascript() -> list[str]`

Return a copy of the assembled `rpascript`. Adapter-level getter exposed over
RPC (also accessible as the `driver.rpascript` attribute); returns `[]` when
no driver.

> **Note:** Over RPC the `get_gluescript()`/`get_rpascript()` methods and the
> `driver.rpascript` attribute report the server's last-flushed state (see the
> integration guide §3.8 batching section). The `driver.gluescript` attribute,
> by contrast, is the driver's live local transcript of what has been authored
> in the current session.

---

## 5. TUI Usage (`/gluescript`)

The TUI provides interactive access to GlueScript via the `/gluescript` command
(`/gs` is a shorthand alias).

Every GlueScript method documented below is also callable over RPyC — the
server exposes all the authoring, config-setter, live-jog, homing, and getter
methods, so a remote client can build and stage a job and drive live commands
without the TUI. See the [integration guide §3.7](integration-guide.md#37-gluescript-job-authoring--live-commands-via-rpc)
for the full method table, session-less authoring example, and the `exposed_`-prefix note.

### Available Subcommands

| Subcommand | Description |
|------------|-------------|
| `new [label]` | Reset and declare a new job (MACHINE ref, optional label) |
| `show` | Display current state summary (line counts, layer, position) |
| `stage` | Finalize (if needed) and generate rpascript from gluescript (re-stage if already staged); the generated rpascript becomes the loaded script (`.rds` view) |
| `run` | Finalize (if needed), stage, and execute the job |
| `save <path>` | Persist the current gluescript to a `.cglu` file |
| `load <path>` | Load a `.cglu` file, validate it, and stage it |
| `edit` | Open the gluescript in a full-screen editor; on save, validate and re-stage it |
| `list` | Display high-level gluescript commands |

### Working Without an Active Session

The `/gluescript` subcommands `new`, `show`, `list`, `stage`,
`save`, `load`, and `edit` work with **no active session** — the GlueScript
transcript is held in-memory on the `RdDriver`, so a job can be built, edited,
and staged without any controller connection. Only `/gluescript run` requires a
live session and fails with `No active session to run gluescript.` when the
driver is absent or the controller is not connected. (Jog and home commands
remain live-only, as described above.)

- `stage`, `run`, `load`, and `edit` (on save) make the generated rpascript
  the loaded script — the same `.rds` slot `/load` fills — so it can be
  viewed with `/list script` and edited with `/edit`. The same applies when a
  gluescript is staged through the RPC/delegate path (`stage_gluescript` /
  `stage_gluescript_delta`); a remote `new_gluescript` resets the loaded-script
  slot and the preserved transcript, mirroring `/gluescript new`.

- The transcript survives session end/disconnect — it is preserved on teardown
  and restored automatically the next time a session-less subcommand (re)creates
  the driver. An incomplete transcript (e.g. saved mid-job without `end_job()`)
  also restores fine.
- If a preserved transcript cannot be restored, it is dumped to
  `tmp/gluescript-recovery-<timestamp>.cglu` with an error log line pointing to
  the file.

### Persistence: `save` and `load`

The current gluescript — the DSL lines built up with `new` and
edited through the editor — can be persisted to disk and reloaded:

- **`/gluescript save <path>`** writes the gluescript to `<path>`. If the path's
  basename contains no `.`, the tool auto-appends `.cglu`; an explicit path
  (e.g. `myfile.custom`) is used as-is. Logs
  `GlueScript saved to <path> (N lines)`.
- **`/gluescript load <path>`** reads a `.cglu` file (same auto-append rule for
  the extension), validates it on a throwaway `GlueScript` instance, and — only
  if validation passes — applies it via `driver.stage_gluescript(lines)`. Logs
  `Loaded N gluescript lines from <path>, staged M rpascript lines`.

After a successful load the TUI **watches** the `.cglu` file and polls it every
2 seconds; if the file changes on disk (e.g. edited in an external editor), it
is automatically re-read and re-staged — the external-editor workflow. An
auto-reload skips the `.cglu` autosave write (the watched file is the source of
truth) but still writes the derived `.rds`/`.rd`/`-plot.html` autosave files.
The watch stops when the file is deleted, on `/gluescript new`, `/clear`,
session teardown, or app exit.

Load **auto-stages** the file: after a successful load the rpascript is ready,
but finalization still requires `end_job()` in the file (the job is only marked
complete when `end_job()` is replayed). Load errors fail loud without corrupting
live state and cover: file not found, permission denied, non-text file,
empty/blank-only file, "no stageable commands" (all-live-only or comments-only
files), and a validation failure reported as `Load failed: ...`.

> **Caution — two accepted footguns.** After `stage`, `run`, `load`, or
> `edit`, a bare `/save` still opens the file browser preselected on the last
> `/load`-ed `.rds` path (`_loaded_script_path`), so saving there could
> overwrite that `.rds` file with gluescript output — pick a new path. And
> until a file is loaded, `/plot`'s title and `/export`'s default path may
> show the last `/load`-ed basename (stale `_plot_source` label).

### Editing: `edit`

`/gluescript edit` opens the current gluescript transcript in the TUI's
full-screen editor (Ctrl+S saves, Esc cancels). The editor shows the same
lines that `/gluescript list` displays — the canonical `.cglu` format that
`save` writes.

On save the edited lines go through the same pipeline as `load`: live-only
jog/home/job-control lines are ignored with a warning (`ignoring live-only
command line after edit`), the result is validated on a throwaway
`GlueScript` instance,
and only then applied via `driver.stage_gluescript(lines)` — which rebuilds
both the rpascript and the transcript. A failed validation reports
`Edit failed: ...` and leaves the live state untouched. Success logs
`GlueScript: Edited — N gluescript lines, staged M rpascript lines`.
Cancelling logs `GlueScript: Edit cancelled.` With nothing to edit the
command reports `Nothing to edit (gluescript is empty). Use /gluescript new
or /gluescript load first.`

### Jog, Home & Job-Control Commands Are Live-Only

All 16 jog commands (`jog_xy_to`, `jog_x_to`, `jog_y_to`, `jog_z_to`,
`jog_u_to`, `jog_xy_rel`, `jog_x_rel`, `jog_y_rel`, `jog_z_rel`, `jog_u_rel`,
plus the `jog_set_*` config setters: `jog_set_xy_speed`, `jog_set_z_speed`,
`jog_set_u_speed`, `jog_set_xy_rel`, `jog_set_z_rel`, `jog_set_u_rel`), the
3 homing commands (`home`, `home_z`, `home_u`), and the 4 job-control commands
(`pause`, `resume`, `stop_job`, `reset`) are live-only:

- **In the TUI**, there is no `/gluescript layer` wrapper anymore — jog commands
  are used as bare TUI commands only (see next paragraph). A bare jog never
  appends to the gluescript. It immediately runs the returned rpascript lines
  against the controller when there is an active session (`driver.is_connected`).
  With no active session it warns and ignores the jog; if the background script
  runner is dead it warns `not sent — <reason>`. Homing behaves the same way:
  `home`/`home_z`/`home_u` run immediately against a connected controller.
  Job-control commands behave the same way: `pause`/`resume`/`stop_job`/`reset`
  run immediately against a connected controller.
- **In a `.cglu` file**, jog, home, and job-control lines are ignored with a
  warning on load
  (`ignoring live-only command line on load`) and are never used for position
  tracking — the re-stage loop skips all `LIVE_ONLY_COMMANDS`.
- **`jog_set_*` config setters** (speed / relative distance) are live-only too —
  they configure defaults for the live jog session, are never appended to the
  gluescript, and lines in a `.cglu` file are ignored with a warning on load.

### Bare Jog, Home & Job-Control Commands

All 16 jog commands, the 3 homing commands, and the 4 job-control commands are
also available in the TUI as **bare commands**, alongside `session`/`server`:

```
home                         # Jog X and Y axes to the origin reference
home_z                       # Home Z axis
home_u                       # Home U axis (rotary)
jog_xy_to 10 20            # Jog XY to absolute position (mm)
jog_z_to 5                 # Jog Z to absolute position (mm, max 2000)
jog_xy_rel                 # Jog XY relative, using configured defaults
jog_set_xy_speed 150       # Set XY jog speed (mm/s) — applies live
jog_set_xy_rel 25          # Set relative XY jog distance (mm) — applies live
```

- Bare jog, home, and job-control commands are live-only: movement jogs,
  homing, and job-control actions run immediately against a connected
  controller; `jog_set_*` setters configure the live jog session and never
  produce gluescript lines.
- Programmatically (direct RdDriver or over RPC), jog, home, and job-control
  calls generate AND send in a single call; the returned lines are
  informational and must not be passed to `run()`.
- Typing a `jog` or `home` prefix brings up autocomplete with usage text;
  `/help` lists all 23 under "Jog, Home & Job-Control commands (live-only)".
- Movement jogs without an active session warn-and-ignore; `jog_z_to` with
  `z > 2000` is refused (no rpascript lines are produced).

### Example Session

```
> /gluescript new My Job
GlueScript: New job started (label='My Job', ref=MACHINE).

> /gluescript edit
(opens the full-screen editor with the transcript; add the `declare_layer`, move/cut, and `end_job` lines, Ctrl+S saves)

> /gluescript stage
GlueScript: Staged 28 rpascript lines.
(`/gluescript stage` logs `Job finalized.` only when it auto-finalizes a transcript that has no `end_job()` line yet.)

> /gluescript list
   0: declare_job('My Job', 'MACHINE', [0.0, 0.0], 1, 1, 0.0, 0.0)
   1: declare_layer('Layer 1', '#000000', 'VECTOR', 'NONE', 300.0, 20.0, 15.0, 60.0)
   2: move_xy_to(100.0, 50.0)
   3: cut_xy_to(200.0, 100.0)
   4: end_job()

> /gluescript stage
GlueScript: Staged 28 rpascript lines.
(The staged rpascript is now the loaded script — the same slot /load fills.)

> /list script
   0: # Job: My Job
   1: # Generated by: GlueScript 0.23.0
   2: REF_POINT_MACHINE
   3: SET_ABSOLUTE
   4: REF_POINT_SET
   5: START_JOB
   ...

> /edit
(opens the staged rpascript in the full-screen editor; Ctrl+S saves, Esc cancels)
```

---

## 6. Authoring GlueScript Files

Sections 1–5 describe GlueScript from the Python API's perspective — the
methods a program calls to build a job. This section covers the **author's
perspective**: writing a gluescript by hand in a text editor and loading it
through the TUI.

### Author Workflow

The `.cglu` file is the on-disk GlueScript format (the `.gs` extension was
deliberately rejected — it conflicts with Google Apps Script). Authoring
revolves around the external-editor loop:

```
write/edit a .cglu file in a text editor
    ↓
/gluescript load <file>
    ↓
TUI validates and stages it
    ↓
file is watched and auto-reloads on external edit (2s poll)
```

After a successful load the TUI **watches** the `.cglu` file and polls it
every 2 seconds; an edit made in an external editor is automatically re-read,
re-validated, and re-staged, so you can iterate on the file without
re-issuing the load. (The watch stops when the file is deleted, on
`/gluescript new`, `/clear`, session teardown, or app exit.)

### What the Load Pipeline Does

`/gluescript load <path>` reads the file, then runs the lines through the
same pipeline as `edit` and re-staging: each line is parsed into a method
name and arguments, looked up in the command registry, and replayed onto a
throwaway `GlueScript` instance. Only if validation passes is the file applied
via `driver.stage_gluescript(lines)` and the derived `.rds`/`.rd`/`-plot.html`
autosave files written. Load errors fail loud without corrupting live state.

**`end_job()` is required** to finalize the job. Load auto-stages the file —
the rpascript is ready after a successful load — but the job is only marked
complete when the replayed `end_job()` line is reached. A file saved mid-job
without `end_job()` loads and restores fine but is not yet finalized.

**Live-only commands are ignored with a warning.** Jog commands (`jog_*`,
including the `jog_set_*` config setters), homing commands (`home`, `home_z`,
`home_u`), and job-control commands (`pause`, `resume`, `stop_job`, `reset`)
are live-only — they act immediately on the live session and are never part
of a saved job. Lines naming them in a `.cglu` file are ignored with a
warning on load (`ignoring live-only command line on load`) and are never
used for position tracking.

### Multi-Line Parameter Spans

Parameters may span multiple physical lines. The parser joins physical lines
until the brackets balance, so a call's argument list can be laid out across
several lines:

```
inline([
  "AIR_ASSIST_ON",
  "LASER_ON"
  ])
```

The bracket depth is tracked across lines; once all open brackets have closed
and the argument list is complete, the joined span is parsed as a single call.

**Mid-span rule:** blank lines and full-line `#` comments *inside* a
multi-line span are allowed and included in the join — they are part of the
span and do not terminate it. At depth zero (outside any open bracket), a
blank line or full-line comment acts as a separator between calls.

### Keyword Arguments

Calls may use Python-style keyword arguments, which the parser maps to the
method's named parameters:

```
declare_layer(
  "Name",
  "#000000",
  mode="VECTOR",
  overscan="NONE",
  speed=120.0
  )
```

Keyword arguments can be freely mixed with positional ones and combined with
multi-line spans, as above.

### Comments

`#` starts a comment. Comment stripping is quote-aware — a `#` inside a
quoted argument (e.g. a `'#00FF00'` color) is left intact — and `\#` escapes
a literal `#`. Comments are stripped per physical line, before lines are
joined into spans, so an inline comment always ends its line:

```
declare_layer("Cut", "#FF0000", speed=50.0)  # cut fast
move_xy_to(100.0, 50.0)                      # position head
```

### Canonical Normalization

After loading, the transcript is normalized to **canonical positional
form** — one logical command per line (`declare_layer`, `move_xy_to`, ...).
A command is emitted on a **single physical line when it fits** within the
wrap width (100 chars) and on **multiple physical lines otherwise**; nested
containers (notably `scan_rows(...)`'s `rows` matrix) are expanded one element
per line, indented. Both forms are valid `.cglu` — the load pipeline's
multi-line span rule reconstructs the logical call — so the normalization
simply means the wrapped form is produced deterministically and is identical
whenever the same call is staged or re-staged. Regardless of how the authored
file is laid out — multi-line spans, keyword arguments, whitespace —
`/gluescript list` and the autosave show the canonical lines, not the authored
formatting:

```
0: declare_job('My Job', 'MACHINE', [0.0, 0.0], 1, 1, 0.0, 0.0)
1: declare_layer('Layer 1', '#000000', 'VECTOR', 'NONE', 300.0, 20.0, 15.0, 60.0)
2: scan_rows(
      [
          [0.0, 50.0, 50.0, 0.0],
          [0.0, 50.0, 50.0, 0.0],
      ],
      (10.0, 10.0),
      (0.1, 0.1),
      True,
      True,
   )
3: end_job()
```

A direct consequence: two differently-formatted files with the same semantics
produce the same SHA-256 signature when staged. The signature is computed over
the canonical transcript, so formatting differences do not change it.

### Unsupported Constructs

Two constructs are rejected with descriptive errors:

- **`**kwargs` and `*args` expansion** — the parser does not unpack splat
  operators; a call using them is rejected.
- **Dotted command names** — e.g. `foo.bar(1)` is not a valid command name and
  is rejected.

---

## 7. Status Bar Indicators

In the TUI, the status bar displays GlueScript state when rpascript has been
staged:

```
Connected | UDP 192.168.1.100:50200  |  ...  |  GS:5 RPA:28 S
```

| Indicator | Meaning |
|-----------|---------|
| `GS:N` | Number of gluescript (high-level) lines |
| `RPA:N` | Number of rpascript (low-level) lines |
| `S` (yellow) | Rpascript has been staged but not yet executed |
| `R` (green) | Rpascript has been executed (via `/gluescript run`) |

The indicators only appear when rpascript lines exist. They are hidden when
no rpascript has been generated.

---

## 8. Near/Far Form Selection

GlueScript automatically chooses between near and far movement forms based on
the distance from the current head position.

### The Threshold

The Ruida protocol encodes near-form coordinates as signed 14-bit integers
divided by 1000, giving a range of approximately ±8.192mm:

| Form | Command | Encoding | Range |
|------|---------|----------|-------|
| Near | `MOVE_NEAR_XY` | Signed 14-bit / 1000 | −8.192…+8.191mm relative |
| Far | `MOVE_FAR_XY` | Absolute position (full bed) | Full bed coordinates |

### Selection Logic

```
delta = target_position - current_position

if -8.192 <= delta_x <= 8.191 and -8.192 <= delta_y <= 8.191:
    use NEAR form (MOVE_NEAR_XY / CUT_NEAR_XY)
else:
    use FAR form (MOVE_FAR_XY / CUT_FAR_XY)
```

For single-axis operations (`move_x_to`, `move_y_to`, `cut_x_to`, `cut_y_to`),
the check is performed on the single axis delta.

The boundary is the signed range -8.192 mm to +8.191 mm — a signed 14-bit
value divided by 1000, so it is asymmetric by 0.001 mm (near-form fits values
from -8.192 inclusive through +8.191 inclusive).

### Single-Axis Far Cuts and Moves

A far single-axis operation — a `cut_x_to`/`cut_y_to` or `move_x_to`/
`move_y_to` whose single-axis delta falls outside the near range — currently
emits the two-axis FAR command (`CUT_FAR_XY`/`MOVE_FAR_XY`) with the other axis
held at its current position. This is a work-around: the protocol has no
single-axis FAR cut opcodes (`CUT_FAR_X`/`CUT_FAR_Y` have not yet been
discovered), and the single-axis FAR move opcodes (`MOVE_FAR_X`/`MOVE_FAR_Y`)
do not function as expected on the controller, so the operation is encoded as
the two-axis FAR form. For example, `cut_x_to(200.0)` from the origin emits
`CUT_FAR_XY X=200.000mm Y=0.000mm`, and `cut_y_to(150.0)` after
`move_xy_to(10.0, 0.0)` emits `CUT_FAR_XY X=10.000mm Y=150.000mm`. Likewise,
`move_x_to(200.0)` from the origin emits `MOVE_FAR_XY X=200.000mm Y=0.000mm`,
and `move_y_to(150.0)` after `move_xy_to(10.0, 0.0)` emits
`MOVE_FAR_XY X=10.000mm Y=150.000mm`.

Because the work-around reuses the two-axis command, such operations appear in
decode output as two-axis `CUT_FAR_XY`/`MOVE_FAR_XY` segments — straight
horizontal or vertical — byte-indistinguishable from an explicit
`cut_xy_to(x, current_y)`/`move_xy_to(x, current_y)`. Near single-axis
operations are unaffected: they still emit `CUT_NEAR_X nearX=...` /
`CUT_NEAR_Y nearY=...` and `MOVE_NEAR_X nearX=...` / `MOVE_NEAR_Y nearY=...`.

### Why Two Forms?

Near-form commands use relative offsets from the current position, which
requires fewer bytes on the wire and is more efficient for closely-spaced
operations. Far-form commands use absolute coordinates and can address any
point on the bed.

GlueScript selects the appropriate form automatically — you always use
absolute target coordinates in your code.

### Position Tracking During a Live Session

During an active live session, GlueScript's tracked position (X/Y/Z/U) is
updated from the controller's `MEM_CURRENT_POSITION` replies received by the
reply listener — but **only between jobs**. While a job is being assembled
(`declare_job` → `end_job`) or re-staged, the tracked position is the
trajectory cursor and replies are ignored.

Tracked position is preserved across `new_gluescript()` and re-stage; only a
fresh GlueScript instance starts at (0, 0, 0, 0). A consequence of this is
that near/far form selection for the first move of a new job is computed from
the machine's actual position — a jog to (100, 50) followed by
`move_xy_to(1, 0)` selects **FAR**, not a wrong NEAR.

After homing (`home`/`home_z`/`home_u`), replies resync the tracked position
to the controller-reported home position (0, 0, 0, 0 after homing).

---

## 9. Limitations

### Z and U Axis Movement/Cut

Z-axis (table height) and U-axis (rotary) moves and cuts are not implemented
in the initial release. Calling `move_z_to()`, `move_u_to()`, `cut_z_to()`,
or `cut_u_to()` raises `NotImplementedError`.

Z and U jog operations (`jog_z_to`, `jog_u_to`, `jog_z_rel`, `jog_u_rel`)
**are** implemented and functional.

### Ruida Coordinate System

The Ruida controller uses a coordinate system where the origin (0,0) is at the
**top-right** of the work area. The X axis increases to the **left** and the Y
axis increases **downward**. This is the opposite of the conventional
bottom-left Cartesian origin.

This means:
- **Top-right corner** = smallest X and Y values
- **Bottom-left corner** = largest X and Y values

Bounding box methods (`LAYER_TOP_RIGHT`, `LAYER_BOTTOM_LEFT`) emit the
geometrically smallest X and Y values for top-right and the largest for
bottom-left.

Per-layer bounding boxes are emitted as concrete values at layer boundaries
(next `declare_layer()` call or `end_job()`), only for layers that contain
at least one move or cut operation. Empty layers (no content) skip bounding
box emission entirely.

### Re-Staging

Re-staging (calling `stage_gluescript()` with a gluescript list) parses each
gluescript command line and replays it through the command registry:

- Standard commands are replayed via their corresponding methods
- Jog commands (`jog_*`, including `jog_set_*` config setters), homing
  commands (`home`, `home_z`, `home_u`), and job-control commands (`pause`,
  `resume`, `stop_job`, `reset`) are skipped — they are live-only and are
  never replayed or used for position tracking during re-staging
- `inline()` commands are passed through verbatim — they are stored as-is and
  not re-parsed, and land positionally in the output, exactly where they were
  called
- The command registry maps method names to bound methods; if a gluescript line
  references an unknown command, a `RuntimeError` is raised

**Comment lines:** Raw `#` full-line comments are tolerated as no-ops during
re-staging — they are skipped and generate nothing in the rpascript output.
Inline comments (`move_xy_to(285, 175) # note`) are stripped before parsing,
with `#` characters inside quoted arguments (e.g., a `'#00FF00'` color) left
intact. To emit comments into the generated rpascript, use the `comment()`
method instead.

### Power Command Validity

`power()` is only valid for `IMAGE` and `DEPTHMAP` layer modes. Calling it in
`VECTOR`, `RASTER`, `DITHER`, or other modes logs a warning and the call is
ignored. This matches the Ruida protocol where immediate power commands are
only meaningful when processing raster image data between moves.

### Power Range Warnings

- Minimum power below the power floor (default 8%) emits a `# warning:`
  comment into the emitted rpascript (and logs a warning) — CO2 lasers will
  not reliably fire below this threshold.
- Maximum power above 70% emits a `# warning:` comment into the emitted
  rpascript (and logs a warning) — operating above 70% reduces CO2 laser
  tube life.

The same rules apply to `power_range()`: a `min_power` below the power floor
or a `min_power` that exceeds `max_power` emits a `# warning:` comment, and a
`max_power` above 70% logs a warning and emits a `# warning:` comment.
Out-of-range power settings never raise — they are surfaced as warnings in
the output.

---

## 10. Dual Representation Example

Each GlueScript method generates a corresponding line in both `gluescript`
and `rpascript`. Here is a complete example showing both representations:

### GlueScript (high-level)

```
declare_job('Demo', 'MACHINE', [0.0, 0.0], 1, 1, 0.0, 0.0)
declare_layer('Outline', '#0000FF', mode='VECTOR', overscan='NONE', speed=120.0, frequency=20.0, min_power_1=20.0, max_power_1=80.0)
move_xy_to(50.0, 50.0)
cut_xy_to(150.0, 50.0)
cut_xy_to(150.0, 150.0)
cut_xy_to(50.0, 150.0)
cut_xy_to(50.0, 50.0)
end_job()
```

### Generated rpascript (low-level)

```
# Job: Demo
# Generated by: GlueScript 0.23.0
REF_POINT_MACHINE
SET_ABSOLUTE
REF_POINT_SET
START_JOB
FEED_REPEAT 0 0
SET_FEED_AUTO_PAUSE State:OFF
# Job settings
JOB_TOP_RIGHT X=150.000mm Y=150.000mm
JOB_BOTTOM_LEFT X=50.000mm Y=50.000mm
DOCUMENT_TOP_RIGHT X=150.000mm Y=150.000mm
DOCUMENT_BOTTOM_LEFT X=50.000mm Y=50.000mm
JOB_COPIES Columns=1 Rows=1 XStep=0.000mm YStep=0.000mm
# Layer 0: Outline
LAYER_COLOR Layer:0 Color:\#0000FF
CUT_SPEED_LASER_1 Layer:0 Speed:120.000mm/S
LAYER_MIN_POWER_1 Layer:0 Power:20.0%
LAYER_MAX_POWER_1 Layer:0 Power:80.0%
LAYER_ATTRIBUTES Layer:0 0
LAYER_TOP_RIGHT Layer:0 X=150.000mm Y=150.000mm
LAYER_BOTTOM_LEFT Layer:0 X=50.000mm Y=50.000mm
LAST_LAYER Layer:0
SELECT_LAYER Layer:0
OVERSCAN_OFF
MOVE_FAR_XY X=50.000mm Y=50.000mm
CUT_FAR_XY X=150.000mm Y=50.000mm
CUT_FAR_XY X=150.000mm Y=150.000mm
CUT_FAR_XY X=50.000mm Y=150.000mm
CUT_FAR_XY X=50.000mm Y=50.000mm
END_JOB
```

The rpascript has three sections: (1) job header with reference point setup and
document settings, (2) all layer attributes sorted by layer number, and (3) layer
actions where each layer's block is prefixed with `SELECT_LAYER Layer:{n}` and is
immediately followed by that layer's overscan line(s), then the actions.
Emitted layer indices are 0-based — the Ruida controller numbers layers from 0
(gluescript's internal numbering stays 1-based). `LAST_LAYER Layer:{n}` is
emitted between the attributes and the actions, reporting the 0-based index of
the last layer in the job.

---

## 11. Complete Python Example

```python
from ruida_pa.ruidadriver.ruida_driver import RdDriver

driver = RdDriver()

# Phase 1: Define the job
driver.declare_job("Panel Cut", ref_point="MACHINE")

# Phase 2: Add layers
driver.declare_layer(
    "Engrave", "#000000",
    mode="VECTOR", speed=300.0,
    min_power_1=15.0, max_power_1=60.0
)

# Phase 3: Add operations to the current layer
driver.move_xy_to(10.0, 10.0)
driver.cut_xy_to(210.0, 10.0)
driver.cut_xy_to(210.0, 110.0)
driver.cut_xy_to(10.0, 110.0)
driver.cut_xy_to(10.0, 10.0)

# Phase 4: Complete the job
driver.end_job()

# Phase 5: Stage and execute
driver.stage_gluescript()
rpa = driver.rpascript
print(f"Generated {len(rpa)} rpascript lines")

# Phase 6: Connect and run (requires RdDriver session)
# driver.connect(network_host="192.168.1.100")
# driver.run_job()
```

---

## 12. Deferred Variable Expansion

GlueScript uses deferred variable references in rpascript lines. These are
expanded at stage time (when `stage_gluescript()` is called), not at generation
time. This allows bounding box coordinates to be collected incrementally and
filled in at the end.

### Syntax

Deferred references use the format `{self.<attribute>}` where `<attribute>`
is a Python attribute path on the GlueScript instance:

```
JOB_TOP_RIGHT X={self.doc_tr_x}mm Y={self.doc_tr_y}mm
```

### Supported Attributes

| Reference | Description |
|-----------|-------------|
| `{self.doc_tr_x}` | Document top-right X (expanded from `doc_tr_x`) |
| `{self.doc_tr_y}` | Document top-right Y (expanded from `doc_tr_y`) |
| `{self.doc_bl_x}` | Document bottom-left X (expanded from `doc_bl_x`) |
| `{self.doc_bl_y}` | Document bottom-left Y (expanded from `doc_bl_y`) |

Floating point values are formatted with 3 decimal places. Other types use
`str()` conversion.

---

## 13. Command Registry

GlueScript maintains an internal command registry that maps method names to
bound methods. This registry is used during re-staging to replay gluescript
commands.

### Registered Commands

```
new_gluescript
comment
inline
declare_job
end_job
declare_layer
move_xy_to, move_x_to, move_y_to
cut_xy_to, cut_x_to, cut_y_to
power
power_range
set_power_scaling_enabled
set_mode, set_overscan
air_assist_on, air_assist_off
cut_speed, move_speed, frequency, pwm, select_laser
jog_set_xy_speed, jog_set_z_speed, jog_set_u_speed
jog_set_xy_rel, jog_set_z_rel, jog_set_u_rel
jog_xy_to, jog_x_to, jog_y_to, jog_z_to, jog_u_to
jog_xy_rel, jog_x_rel, jog_y_rel, jog_z_rel, jog_u_rel
home, home_z, home_u
```

### Re-Staging Flow

```
gluescript commands (list of strings)
    ↓
parse each line into (method_name, args)
    ↓
look up method_name in command registry
    ↓
call method(*args)
    ↓
method regenerates rpascript lines
    ↓
expand deferred variables
    ↓
finalized rpascript
```
