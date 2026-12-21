"""
GlueScript — High-level job scripting for Ruida laser controllers.

Provides a command-registry-based method for generating rpascript
and gluescript representations of laser jobs. Designed as a standalone
class that can be composed with a driver (e.g., RdDriver) or used
independently as a pure transcript generator.
"""

import ast
import functools
import logging
import math
import numbers
import re
import shlex
from typing import Any, Callable, Iterable

from ruida_pa.rpalib.gluescript_signature import (
    GlueScriptDeltaMismatchError,
    gluescript_signature,
)
from ruida_pa.rpalib.version import __version__

logger = logging.getLogger(__name__)


class JobRunningError(RuntimeError):
    """Raised when a gluescript command is invoked while the controller
    is running a job.

    Only the job-control commands (pause, resume, stop_job, reset) are
    permitted while a job runs; every other gluescript command raises
    this error via the _job_guard wrapper.
    """


# Registry method names, in registration order. _build_command_registry()
# maps each name to the bound method for re-staging; the job-running guard
# (_GUARDED_COMMANDS) derives its guarded set from this list.
REGISTRY_METHODS = [
    "new_gluescript",
    "comment",
    "inline",
    "declare_job",
    "end_job",
    "declare_layer",
    "move_xy_to",
    "move_x_to",
    "move_y_to",
    "cut_xy_to",
    "cut_x_to",
    "cut_y_to",
    "power",
    "power_range",
    "scan_rows",
    "set_power_scaling_enabled",
    "set_mode",
    "set_overscan",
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
    "jog_set_xy_speed",
    "jog_set_z_speed",
    "jog_set_u_speed",
    "jog_set_xy_rel",
    "jog_set_z_rel",
    "jog_set_u_rel",
    "jog_xy_to",
    "jog_x_to",
    "jog_y_to",
    "jog_z_to",
    "jog_u_to",
    "jog_xy_rel",
    "jog_x_rel",
    "jog_y_rel",
    "jog_z_rel",
    "jog_u_rel",
    "home",
    "home_z",
    "focus_z",
    "home_u",
    "pause",
    "resume",
    "stop_job",
    "reset",
]


def _job_guard(fn):
    """Wrap a gluescript command so it raises JobRunningError while a job runs."""
    @functools.wraps(fn)
    def wrapper(self, *args, **kwargs):
        self._assert_job_not_running()
        return fn(self, *args, **kwargs)
    return wrapper


def _strip_inline_comment(line: str) -> str:
    """Remove inline # comments, respecting quoted strings and \\# escapes."""
    in_quote = False
    quote_char = None
    i = 0
    while i < len(line):
        ch = line[i]
        if in_quote:
            if ch == "\\":
                i += 2  # skip escaped char (e.g. \", \\, \#)
                continue
            if ch == quote_char:
                in_quote = False
        else:
            # Track escaped hash: \# — skip it as a literal hash
            if ch == "\\" and i + 1 < len(line) and line[i + 1] == "#":
                i += 2  # skip both \ and #
                continue
            if ch in ('"', "'"):
                in_quote = True
                quote_char = ch
            elif ch == "#":
                return line[:i].rstrip()
        i += 1
    return line


def _bracket_depth_delta(line: str) -> int:
    """Return the net bracket depth change of a line, ignoring quoted strings."""
    depth = 0
    in_quote = False
    quote_char: str | None = None
    i = 0
    while i < len(line):
        ch = line[i]
        if in_quote:
            if ch == "\\":
                i += 2
                continue
            if ch == quote_char:
                in_quote = False
        else:
            if ch in ('"', "'"):
                in_quote = True
                quote_char = ch
            elif ch in "([{":
                depth += 1
            elif ch in ")]}":
                depth -= 1
        i += 1
    return depth


def _join_continuation_lines(lines: Iterable[str]) -> list[str]:
    """Join physical lines into logical gluescript lines.

    Inline comments are stripped per physical line first (via
    ``_strip_inline_comment``). Physical lines are then joined with a
    single space until bracket depth returns to zero, so multi-line
    parameter spans become one logical line. Blank and comment-only
    lines at depth zero are emitted as separate logical lines; inside
    a span they are included in the join.
    """
    logical_lines: list[str] = []
    parts: list[str] = []
    depth = 0
    for line in lines:
        stripped = _strip_inline_comment(line)
        if depth == 0 and not stripped.strip():
            logical_lines.append(stripped)
            continue
        parts.append(stripped)
        depth += _bracket_depth_delta(stripped)
        if depth == 0:
            logical_lines.append(" ".join(parts))
            parts = []
    if parts:
        logical_lines.append(" ".join(parts))
    return logical_lines


def _normalize_literal(value: Any) -> Any:
    """Normalize a transcript argument so ``repr(value)`` is parseable by
    ``ast.literal_eval``.

    Consuming apps may pass objects whose ``repr`` is not a Python
    literal (e.g. numpy scalars, whose ``repr`` is ``np.float64(...)``).
    This converts them to plain Python literals via the stdlib ``numbers``
    ABCs — no numpy import needed. Containers recurse so nested values
    are normalized too. ``bool`` is checked before ``numbers.Integral``
    because ``bool`` is an ``int`` subclass and ``int(True)`` would
    destroy ``True``.
    """
    if value is None or isinstance(value, (bool, str, bytes)):
        return value
    if isinstance(value, list):
        return [_normalize_literal(x) for x in value]
    if isinstance(value, tuple):
        return tuple(_normalize_literal(x) for x in value)
    if isinstance(value, dict):
        return {k: _normalize_literal(x) for k, x in value.items()}
    if isinstance(value, numbers.Integral):
        return int(value)
    if isinstance(value, numbers.Real):
        return float(value)
    try:
        return float(value)
    except (TypeError, ValueError):
        raise ValueError(
            f"gluescript argument cannot be serialized as a literal: {value!r}"
        ) from None


class GlueScript:
    """High-level job scripting methods for Ruida laser controllers.

    Generates gluescript (high-level) and rpascript (low-level)
    representations simultaneously. The rpascript can be passed to
    RdDriver.run_job() for encoding and execution.

    Attributes:
        gluescript: list[str] — The generated high-level script commands.
        rpascript: list[str] — The generated low-level rpascript commands.
        jog_xy_speed: float — Jog speed for XY axes in mm/s.
        jog_z_speed: float — Jog speed for Z axis in mm/s.
        jog_u_speed: float — Jog speed for U axis in mm/s.
        _current_layer_overscan: str — Effective overscan of the current
            layer; updated by declare_layer()/set_mode()/set_overscan().
    """

    _version = __version__

    # Canonical transcript serialization. A logical gluescript command is
    # emitted on a single physical line when it fits within
    # _TRANSCRIPT_WRAP_WIDTH; otherwise it is wrapped across physical lines
    # (see _format_gluescript_call / _render_literal). Wrapped lines rely on
    # the bracket-continuation rule in _join_continuation_lines for reload and
    # re-staging, and the wrapping is deterministic so the client and the RPC
    # server rebuild byte-identical transcripts.
    _TRANSCRIPT_WRAP_WIDTH: int = 100
    _TRANSCRIPT_INDENT: int = 4

    # Jog commands are live-only: movement jogs execute live on the
    # controller and are never part of a saved job (they also mutate
    # _current_x/_current_y/_current_z/_current_u as a side effect, so they
    # must not be invoked during re-stage); jog_set_* methods configure the
    # live jog session (speeds + relative defaults) without producing script
    # lines. Tracked position (X/Y/Z/U) is also synced from controller
    # replies during a live session between jobs.
    JOG_COMMANDS: frozenset[str] = frozenset({
        "jog_xy_to",
        "jog_x_to",
        "jog_y_to",
        "jog_z_to",
        "jog_u_to",
        "jog_xy_rel",
        "jog_x_rel",
        "jog_y_rel",
        "jog_z_rel",
        "jog_u_rel",
        "jog_set_xy_speed",
        "jog_set_z_speed",
        "jog_set_u_speed",
        "jog_set_xy_rel",
        "jog_set_z_rel",
        "jog_set_u_rel",
    })
    # Home commands are live-only machine actions: they home the axes on the
    # live session and are never part of a saved job. They require a
    # connected session (unlike jog_set_* setters).
    HOME_COMMANDS: frozenset[str] = frozenset({
        "home",
        "home_z",
        "focus_z",
        "home_u",
    })
    # Job-control commands act immediately on the controller regardless
    # of job-running state.
    JOB_CONTROL_COMMANDS: frozenset[str] = frozenset({
        "pause",
        "resume",
        "stop_job",
        "reset",
    })
    # Registered commands exempt from the job-running guard. These are
    # config setters with a storable transcript line (persisted and
    # replayed like any other command) but live, session-less semantics:
    # they may be toggled at any time, including while a job runs.
    GUARD_EXEMPT_COMMANDS: frozenset[str] = frozenset({
        "set_power_scaling_enabled",
    })
    # Jog, home, and job-control commands form the three live-only command
    # groups. Any FUTURE live-only command that belongs to none of these
    # three groups must be added to LIVE_ONLY_COMMANDS separately (e.g.
    # LIVE_ONLY_COMMANDS = JOG_COMMANDS | {...}). Every live-only command —
    # including the job-control commands — must be registered in
    # registry_methods as well: the re-stage check consults the registry
    # first, so a missing registry entry would surface as "Unknown
    # gluescript command" instead of the live-only skip.
    LIVE_ONLY_COMMANDS: frozenset[str] = (
        JOG_COMMANDS | HOME_COMMANDS | JOB_CONTROL_COMMANDS
    )
    # Every registry command except the job-control and guard-exempt
    # commands, plus the staging/run entry points — 52 commands total
    # (53 registry methods − 4 JOB_CONTROL − 1 GUARD_EXEMPT + 4 extra).
    # The move_z_to/move_u_to/cut_z_to/cut_u_to stubs are unguarded but
    # moot: they raise NotImplementedError before any guard could matter.
    _GUARDED_COMMANDS: frozenset[str] = (
        frozenset(REGISTRY_METHODS)
        - JOB_CONTROL_COMMANDS
        - GUARD_EXEMPT_COMMANDS
    ) | frozenset(
        {"stage_gluescript", "stage_gluescript_delta", "run", "run_job"}
    )

    def __init_subclass__(cls, **kwargs):
        """Wrap every guarded command so the job-running guard applies
        to all subclasses.

        The guard must wrap the subclass's own override, not the base
        method: RpcRdDriver overrides forward to the server BEFORE calling
        super(), so a guard inside the base method would fire too late to
        prevent the RPC call. Wrapping at the subclass level catches the
        override itself. Re-wrapping on a future subclass is functionally
        harmless (the guard runs twice).
        """
        super().__init_subclass__(**kwargs)
        for name in cls._GUARDED_COMMANDS:
            fn = getattr(cls, name, None)
            if callable(fn):
                setattr(cls, name, _job_guard(fn))

    def __init__(self) -> None:
        """Initialize GlueScript with empty scripts and default state."""
        # Composition hook: when a driver composes this instance, it assigns
        # itself here so jog/home methods route their live lines through the
        # driver's transport. Standalone instances leave it None.
        self._live_sender: Any = None

        # Script storage
        self.gluescript: list[str] = []

        # Job management state
        self._job_complete: bool = False
        self._job_header: list[str] = []    # Lines from declare_job()
        self._layer_attributes: dict[int, list[str]] = {}  # Attributes per layer
        self._layer_actions: dict[int, list[str]] = {}     # Actions per layer
        self._layer_overscan: dict[int, list[str]] = {}   # Overscan lines per layer (emitted after SELECT_LAYER)
        self._job_declared: bool = False
        # True while a job is being assembled or re-staged — position sync
        # from controller replies is suspended.
        self._assembling: bool = False

        # Bounding boxes (doc-level)
        self.doc_tr_x: float = float('inf')
        self.doc_tr_y: float = float('inf')
        self.doc_bl_x: float = -float('inf')
        self.doc_bl_y: float = -float('inf')

        # Current position tracking
        self._current_x: float = 0.0
        self._current_y: float = 0.0
        self._current_z: float = 0.0
        self._current_u: float = 0.0
        self._abs_xy: list[float] = [0.0, 0.0]

        # Layer counter and current mode
        self._layer: int = 0
        self._current_layer_mode: str = "VECTOR"
        # Effective overscan of the current layer (mirrors the overscan
        # lines emitted for the current layer; reset per declare_layer).
        self._current_layer_overscan: str = "NONE"
        # Last immediate (IMD) power emitted for the current layer, shared
        # by power() and scan_rows() so consecutive equal-power runs collapse
        # into a single IMD_POWER emission. None means nothing has been
        # emitted yet in the layer. Reset per layer and per job.
        self._current_imd_power: float | None = None

        # Per-layer bounding box (reset each declare_layer)
        self._layer_trx: float = float('inf')
        self._layer_try: float = float('inf')
        self._layer_blx: float = -float('inf')
        self._layer_bly: float = -float('inf')
        self._last_layer_has_content: bool = False
        # Per-layer power fallbacks: power_range() resolves omitted args
        # from these declared powers. Defaults mirror the declare_layer()
        # arguments and are reset per layer.
        self._current_layer_min_power: float = 8.0
        self._current_layer_max_power: float = 70.0
        # Per-layer frequency: frequency() saves the value here and sets
        # _frequency_changed; the LAYER_FREQUENCY line is emitted by the
        # next flush (before SELECT_LAYER) only when the flag is set.
        # Default mirrors the declare_layer() argument and is reset per
        # layer.
        self._current_layer_frequency: float = 20.0
        self._frequency_changed: bool = False
        # Effective-min power scaling configuration (per-instance, never
        # reset by new_gluescript() or the re-stage reset block — mirrors
        # the _warn_inline/_warn_comment_only pattern). power_range()
        # raises the emitted minimum as the layer's cut speed decreases.
        self.max_cut_speed: float = 400.0
        self.power_floor: float = 8.0
        self.power_scaling_enabled: bool = True
        # Per-layer cut speed snapshot: declare_layer() and cut_speed()
        # record the current layer's speed here; the flush uses it to
        # scale the effective minimum. Per-job state — reset by
        # new_gluescript() and the re-stage reset block.
        self._current_layer_speed: float = 100.0
        # Deferred power/speed settings: power_range() and cut_speed()
        # save their settings here (with dirty flags) instead of emitting
        # rpascript; the next cut_* action flushes them via
        # _flush_layer_settings(). Per-layer state — reset by
        # new_gluescript(), the re-stage reset block, and declare_layer().
        self._pending_min_power: float = 8.0
        self._pending_max_power: float = 70.0
        self._pending_warnings: list[str] = []
        self._speed_dirty: bool = False
        self._power_dirty: bool = False

        # Script output (assembled by stage_gluescript)
        self.rpascript: list[str] = []
        self._inline_used: bool = False
        # Caller-set toggle (per-instance): when False, the staging warning
        # for inline() use is suppressed (the TUI validates a throwaway
        # instance before applying to the real driver). Never reset by
        # new_gluescript() or the re-stage reset block — re-stage replays
        # declare_job(), which calls new_gluescript(); resetting here would
        # re-arm the flag mid-replay and defeat the suppression.
        self._warn_inline: bool = True
        # Per-job flag: set when a comment-only layer action
        # (move_speed/pwm) is used; cleared by
        # new_gluescript() and the re-stage reset block.
        self._comment_only_used: bool = False
        # Caller-set toggle (per-instance): when False, the staging warning
        # for comment-only layer actions is suppressed (the TUI validates a
        # throwaway instance before applying to the real driver). Never
        # reset by new_gluescript() or the re-stage reset block — re-stage
        # replays declare_job(), which calls new_gluescript(); resetting
        # here would re-arm the flag mid-replay and defeat the suppression.
        self._warn_comment_only: bool = True
        self._inline_prelude: list[str] = []    # inline() before first layer
        self._inline_epilogue: list[str] = []   # inline() after end_job()
        self._stage_complete: bool = False

        # Jog speed defaults (mm/s)
        self.jog_xy_speed: float = 100.0
        self.jog_z_speed: float = 100.0
        self.jog_u_speed: float = 100.0

        # Relative jog distance defaults (mm)
        self.x_rel: float = 10.0
        self.y_rel: float = 10.0
        self.z_rel: float = 10.0
        self.u_rel: float = 10.0

        # Reference point and overscan dictionaries
        self._ref_points: dict[str, list[str]] = {
            "MACHINE": [
                "REF_POINT_MACHINE",
                "SET_ABSOLUTE",
            ],
            "ABSOLUTE": [
                "JOG_XY Rel=MACHINE X={self._abs_xy[0]} Y={self._abs_xy[1]}",
                "REF_POINT_CURRENT",
            ],
            "CURRENT": [
                "REF_POINT_CURRENT",
            ],
            "SET_POINT": [
                "REF_POINT_ORIGIN",
            ],
        }

        self._layer_modes: dict[str, str] = {
            "VECTOR": "NONE",
            "RASTER": "",
            "DITHER": "",
            "IMAGE": "",
            "DEPTHMAP": "",
        }

        self._overscan_modes: dict[str, list[str]] = {
            "NONE": ["OVERSCAN_OFF"],
            "X": ["OVERSCAN_H_UNI"],
            "X_BI": ["OVERSCAN_H_BI"],
            "Y": ["OVERSCAN_V_UNI"],
            "Y_BI": ["OVERSCAN_V_BI"],
            "XY": [
                "# Diagonal overscan is not supported.",
                "OVERSCAN_OFF",
            ],
        }

        # Command registry for re-staging
        self._command_registry: dict[str, Callable[..., None]] = {}
        self._build_command_registry()

    # ------------------------------------------------------------------ #
    #  Registry
    # ------------------------------------------------------------------ #

    def _build_command_registry(self) -> None:
        """Build the command registry mapping method names to bound methods.

        This registry is used during re-staging to call the appropriate
        method for each gluescript command line.
        """
        for name in REGISTRY_METHODS:
            self._command_registry[name] = getattr(self, name)

        # Contract: subclasses may override the job-control commands
        # (pause, resume, stop_job, reset) — e.g. to forward them over
        # RPC — but any override must preserve interrupt semantics: it
        # must forward to the controller/server so a running job can
        # still be paused, resumed, stopped, or reset.

    # ------------------------------------------------------------------ #
    #  Internal helpers
    # ------------------------------------------------------------------ #

    def _job_running(self) -> bool:
        """Return True while the controller is running a job.

        Base implementation returns False (session-less authoring drivers
        have no status). RdDriver overrides this to read live machine
        status; RpcRdDriver overrides it to read a status-event cache.
        """
        return False

    def _assert_job_not_running(self) -> None:
        """Raise JobRunningError if the controller is running a job."""
        if self._job_running():
            allowed = ", ".join(sorted(self.JOB_CONTROL_COMMANDS))
            raise JobRunningError(
                f"Cannot run gluescript command while a job is running. "
                f"Only job-control commands are allowed: {allowed}"
            )

    def _parse_gluescript_line(
        self, line: str
    ) -> tuple[str, list[Any], dict[str, Any]]:
        """Parse a gluescript line into method name, positional args, and kwargs.

        Format: method_name(arg1, arg2, ..., kw1=val1, kw2=val2)
        Each arg is a Python literal parsed by ast.literal_eval.
        """
        line = line.strip()
        line = _strip_inline_comment(line)
        try:
            tree = ast.parse(line, mode="eval")
        except SyntaxError as exc:
            raise ValueError(
                f"Malformed gluescript line: {line!r}: {exc}"
            ) from exc
        expr = tree.body
        if not isinstance(expr, ast.Call) or not isinstance(expr.func, ast.Name):
            raise ValueError(
                f"Gluescript line must call a bare command name, got: {line!r}"
            )
        name = expr.func.id
        args: list[Any] = []
        kwargs: dict[str, Any] = {}
        for node in expr.args:
            if isinstance(node, ast.Starred):
                raise ValueError(
                    f"*args expansion is not supported in gluescript line: {line!r}"
                )
            args.append(ast.literal_eval(node))
        for keyword in expr.keywords:
            if keyword.arg is None:
                raise ValueError(
                    f"**kwargs expansion is not supported in gluescript line: {line!r}"
                )
            kwargs[keyword.arg] = ast.literal_eval(keyword.value)
        return name, args, kwargs

    def _expand_deferred(self, rpascript: list[str]) -> list[str]:
        """Expand deferred {self.<var>} references in rpascript lines."""
        expanded: list[str] = []
        for line in rpascript:
            if "{self." in line:

                def _replace_var(m: re.Match) -> str:
                    var_path = m.group(1)
                    parts = var_path.split(".")
                    obj: Any = self
                    for part in parts:
                        if "[" in part and part.endswith("]"):
                            attr, rest = part.split("[", 1)
                            idx_str = rest.rstrip("]")
                            try:
                                idx = ast.literal_eval(idx_str)
                            except (ValueError, SyntaxError) as exc:
                                raise RuntimeError(
                                    f"Invalid index in deferred variable: {var_path}"
                                ) from exc
                            obj = getattr(obj, attr)
                            obj = obj[idx]
                        else:
                            try:
                                obj = getattr(obj, part)
                            except AttributeError as exc:
                                raise RuntimeError(
                                    f"Unknown deferred variable: self.{var_path}"
                                ) from exc
                    # Format with appropriate precision
                    if isinstance(obj, float):
                        return f"{obj:.3f}"
                    return str(obj)

                line = re.sub(r"\{self\.([^}]+)\}", _replace_var, line)
            expanded.append(line)
        return expanded

    # ------------------------------------------------------------------ #
    #  Canonical transcript serialization
    # ------------------------------------------------------------------ #

    def _render_literal(
        self, value: Any, indent: int, width: int
    ) -> list[str]:
        """Render a Python literal, wrapping containers across lines.

        Returns physical lines. The first line carries no leading indent;
        any continuation lines carry their own absolute indentation (>= the
        given ``indent``). Scalars use ``repr`` so the literal round-trips
        through ``ast.literal_eval``. Lists and tuples are kept inline when
        they fit within ``width``; otherwise one element is emitted per
        line, indented, with a trailing comma, keeping brackets balanced so
        ``_join_continuation_lines`` reconstructs the exact value.
        """
        if not isinstance(value, (list, tuple)):
            return [repr(value)]
        inline = repr(value)
        if "\n" not in inline and indent + len(inline) <= width:
            return [inline]
        opener, closer = ("[", "]") if isinstance(value, list) else ("(", ")")
        if not value:
            return [opener + closer]
        child = indent + self._TRANSCRIPT_INDENT
        lines = [opener]
        for item in value:
            item_lines = self._render_literal(item, child, width)
            item_lines = [
                (" " * child) + ln if index == 0 else ln
                for index, ln in enumerate(item_lines)
            ]
            item_lines[-1] += ","
            lines.extend(item_lines)
        lines.append((" " * indent) + closer)
        return lines

    def _format_gluescript_call(self, name: str, *args: Any) -> list[str]:
        """Serialize a command call to one or more physical transcript lines.

        Emits a single physical line when the rendered call fits within
        ``_TRANSCRIPT_WRAP_WIDTH``; otherwise wraps with one argument per
        line. The output is deterministic (a pure function of ``name`` and
        the argument ``repr``s) so the client and the RPC server produce
        byte-identical transcripts, and it stays parseable by
        ``ast.literal_eval`` after ``_join_continuation_lines``.
        """
        single = f"{name}({', '.join(repr(a) for a in args)})"
        if "\n" not in single and len(single) <= self._TRANSCRIPT_WRAP_WIDTH:
            return [single]
        child = self._TRANSCRIPT_INDENT
        lines = [f"{name}("]
        for arg in args:
            arg_lines = self._render_literal(arg, child, self._TRANSCRIPT_WRAP_WIDTH)
            arg_lines = [
                (" " * child) + ln if index == 0 else ln
                for index, ln in enumerate(arg_lines)
            ]
            arg_lines[-1] += ","
            lines.extend(arg_lines)
        lines.append(")")
        return lines

    def _record(self, name: str, *args: Any) -> None:
        """Append a canonical command call to the gluescript transcript.

        All authoring methods route their transcript writes through this
        helper so the multi-line wrapping policy is applied uniformly (see
        ``_format_gluescript_call``). Arguments are normalized so their
        ``repr`` is parseable by ``ast.literal_eval`` (see
        ``_normalize_literal``).
        """
        normalized = tuple(_normalize_literal(a) for a in args)
        self.gluescript.extend(self._format_gluescript_call(name, *normalized))

    # ------------------------------------------------------------------ #
    #  Phase 1: Foundation
    # ------------------------------------------------------------------ #

    def new_gluescript(self) -> None:
        """Reset all script data for a new job."""
        self.gluescript = []
        self._job_header = []
        self._layer_attributes = {}
        self._layer_actions = {}
        self._layer_overscan = {}
        self._job_complete = False
        self._job_declared = False
        self._assembling = False
        self._inline_used = False
        self._comment_only_used = False
        self._inline_prelude = []
        self._inline_epilogue = []
        self._stage_complete = False
        self.doc_tr_x = float('inf')
        self.doc_tr_y = float('inf')
        self.doc_bl_x = -float('inf')
        self.doc_bl_y = -float('inf')
        self._layer = 0
        self._current_layer_mode = "VECTOR"
        self._current_layer_overscan = "NONE"
        self._current_imd_power = None
        self._layer_trx = float('inf')
        self._layer_try = float('inf')
        self._layer_blx = -float('inf')
        self._layer_bly = -float('inf')
        self._last_layer_has_content = False
        # Power-range fallbacks — defaults mirror the declare_layer() args.
        self._current_layer_min_power = 8.0
        self._current_layer_max_power = 70.0
        # Per-layer cut speed snapshot — defaults mirror the declare_layer() args.
        self._current_layer_speed = 100.0
        # Frequency change flag — defaults mirror the declare_layer() args.
        self._current_layer_frequency = 20.0
        self._frequency_changed = False
        # Deferred power/speed settings — defaults mirror the
        # declare_layer() args.
        self._pending_min_power = 8.0
        self._pending_max_power = 70.0
        self._pending_warnings = []
        self._speed_dirty = False
        self._power_dirty = False
        # rpascript is assembled by stage_gluescript() — clear to empty
        self.rpascript = []

    def comment(self, comments: list[str]) -> None:
        """Append comment lines to the generated rpascript.

        Args:
            comments: List of comment lines to append.
        """
        if not comments:
            return
        for line in comments:
            self._record("comment", [line])
            if not line.startswith("#"):
                line = "# " + line
            self._job_header.append(line)

    def _route_positional(self, line: str) -> None:
        """Route a generated line to the position-aware buffer.

        Matches inline(): after end_job() the line lands just before
        END_JOB; inside a declared layer it lands in that layer's action
        block at the call position; otherwise it lands right after the
        job header.
        """
        if self._job_complete:
            # After end_job() — lands just before END_JOB.
            self._inline_epilogue.append(line)
        elif self._layer >= 1:
            # Inside a declared layer — lands in that layer's action
            # block at the call position. Never route to layer 0.
            self._layer_actions.setdefault(self._layer, []).append(line)
        else:
            # Job declared but no layer yet — lands right after the
            # job header.
            self._inline_prelude.append(line)

    def inline(self, commands: list[str]) -> None:
        """Append raw rpascript commands at the call point.

        Commands are inserted positionally into the assembled rpascript,
        exactly where they are called:
          - before any layer is declared: right after the job header
          - inside a declared layer: in that layer's action block, between
            the surrounding actions
          - after end_job(): just before the closing END_JOB line

        Note: inline() called before declare_job() is discarded by the job
        reset — declare_job() calls new_gluescript(), which wipes both the
        transcript and the prelude buffer.

        This method should only be used for working around issues or
        experimentation. A need to use inline() suggests a new GlueScript
        method may be needed.

        Args:
            commands: List of raw rpascript command lines.

        Raises:
            TypeError: If any command entry is not a string.
        """
        if not commands:
            return
        self._inline_used = True
        for cmd in commands:
            if not isinstance(cmd, str):
                raise TypeError(
                    f"inline() commands must be strings, got {type(cmd).__name__}: {cmd!r}"
                )
            self._record("inline", [cmd])
            self._route_positional(cmd)

    # ------------------------------------------------------------------ #
    #  Phase 2: Reference Points & Job Management
    # ------------------------------------------------------------------ #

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
        """Declare a new job.

        Resets all script data, validates the reference point, and appends
        job header rpascript lines.

        Args:
            label: Label to identify the job.
            ref_point: Reference point type (MACHINE, ABSOLUTE, CURRENT, SET_POINT).
            abs_xy: Absolute XY coordinate (required only for ABSOLUTE ref_point).
            columns: Number of columns for job copies.
            rows: Number of rows for job copies.
            xstep: X step distance in mm between job copies.
            ystep: Y step distance in mm between job copies.

        Raises:
            ValueError: If ref_point is invalid.
        """
        if abs_xy is None:
            abs_xy = [0.0, 0.0]

        # Always reset
        self.new_gluescript()

        # Validate ref_point
        if ref_point not in self._ref_points:
            raise ValueError(
                f"Invalid reference point: {ref_point!r}. "
                f"Valid options: {', '.join(self._ref_points)}"
            )

        # Warn if abs_xy provided but ref_point is not ABSOLUTE
        if ref_point != "ABSOLUTE" and (abs_xy[0] != 0.0 or abs_xy[1] != 0.0):
            logger.warning(
                "abs_xy=%s provided but ref_point=%r; value will be ignored",
                abs_xy, ref_point,
            )

        # Update state
        self._job_declared = True
        # _assembling window: new_gluescript reset it, so a reply-driven
        # update_position may reflect the live head position — harmless.
        self._assembling = True
        self._abs_xy = abs_xy

        # gluescript
        self._record(
            "declare_job", label, ref_point, abs_xy, columns, rows, xstep, ystep
        )

        # rpascript — job header (assembled later by stage_gluescript)
        self._job_header.append(f"# Job: {label}")
        self._job_header.append(f"# Generated by: GlueScript {self._version}")
        self._job_header.extend(self._ref_points[ref_point])
        self._job_header.append("REF_POINT_SET")
        self._job_header.append("START_JOB")
        self._job_header.append("FEED_REPEAT 0 0")
        self._job_header.append("SET_FEED_AUTO_PAUSE State:OFF")
        self._job_header.append("# Job settings")
        self._job_header.append("JOB_TOP_RIGHT X={self.doc_tr_x}mm Y={self.doc_tr_y}mm")
        self._job_header.append("JOB_BOTTOM_LEFT X={self.doc_bl_x}mm Y={self.doc_bl_y}mm")
        self._job_header.append("DOCUMENT_TOP_RIGHT X={self.doc_tr_x}mm Y={self.doc_tr_y}mm")
        self._job_header.append("DOCUMENT_BOTTOM_LEFT X={self.doc_bl_x}mm Y={self.doc_bl_y}mm")
        self._job_header.append(f"JOB_COPIES Columns={columns} Rows={rows} XStep={xstep}mm YStep={ystep}mm")

    def end_job(self) -> None:
        """End the job and prepare it for staging.

        Raises:
            RuntimeError: If end_job() is called twice.
        """
        if self._job_complete:
            raise RuntimeError("end_job() called twice")
        if not self._job_declared:
            raise RuntimeError("declare_job() must be called before end_job()")

        # Write final layer's bbox with concrete values
        # (emitted layer numbers are 0-based; internal gluescript is 1-based)
        if self._layer > 0 and self._last_layer_has_content:
            self._layer_attributes[self._layer].append(
                f"LAYER_TOP_RIGHT Layer:{self._layer - 1} X={self._layer_trx:.3f}mm Y={self._layer_try:.3f}mm"
            )
            self._layer_attributes[self._layer].append(
                f"LAYER_BOTTOM_LEFT Layer:{self._layer - 1} X={self._layer_blx:.3f}mm Y={self._layer_bly:.3f}mm"
            )

        self._job_complete = True
        self._assembling = False
        self._record("end_job")
        self._on_action_boundary()

    @property
    def job_complete(self) -> bool:
        """True once end_job() has finalized the current job."""
        return self._job_complete

    # ------------------------------------------------------------------ #
    #  Phase 3: Layer Management
    # ------------------------------------------------------------------ #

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
        """Declare a new layer.

        Args:
            label: Label for the layer.
            color: Color formatted as #rrggbb.
            mode: Layer mode (VECTOR, RASTER, DITHER, IMAGE, DEPTHMAP).
            overscan: Overscan mode (NONE, X, X_BI, Y, Y_BI, XY).
            speed: Layer speed in mm/s.
            frequency: Laser PWM frequency in KHz; emitted as a
                ``LAYER_FREQUENCY`` line in the layer's rpascript attributes.
            min_power_1: Minimum layer power percent for head 1.
            max_power_1: Maximum layer power percent for head 1.

        Raises:
            ValueError: If mode or overscan is invalid.

        Out-of-range power settings do not raise; they emit a ``# warning:``
        comment into the layer's rpascript attributes (and log a warning).
        """
        if mode not in self._layer_modes:
            raise ValueError(
                f"Invalid layer mode: {mode!r}. "
                f"Valid options: {', '.join(self._layer_modes)}"
            )
        if overscan not in self._overscan_modes:
            raise ValueError(
                f"Invalid overscan mode: {overscan!r}. "
                f"Valid options: {', '.join(self._overscan_modes)}"
            )

        # Validate power range — out-of-range values emit warning comments
        # into the rpascript output rather than raising.
        power_warnings: list[str] = []
        if min_power_1 < self.power_floor:
            logger.warning(
                "Minimum power %s%% is below %s%% — CO2 laser will not "
                "reliably fire below this threshold", min_power_1, self.power_floor
            )
            power_warnings.append(
                f"# warning: min_power_1 {min_power_1}% is below the "
                f"recommended minimum of {self.power_floor}%"
            )
        if max_power_1 > 70.0:
            logger.warning(
                "Maximum power %s%% exceeds 70%% — CO2 laser tube life "
                "is reduced at higher power settings", max_power_1
            )
            power_warnings.append(
                f"# warning: max_power_1 {max_power_1}% exceeds the "
                f"recommended maximum of 70%"
            )

        # Resolve overscan from mode override
        resolved_overscan = overscan
        mode_override = self._layer_modes[mode]
        if mode_override:
            resolved_overscan = mode_override

        # Snapshot previous layer's bbox with concrete values. This runs
        # BEFORE self._layer += 1 and refers to the just-closed layer, which
        # is emitted 0-based (internal gluescript numbering is 1-based).
        if self._layer > 0 and self._last_layer_has_content:
            self._layer_attributes.setdefault(self._layer, []).append(
                f"LAYER_TOP_RIGHT Layer:{self._layer - 1} X={self._layer_trx:.3f}mm Y={self._layer_try:.3f}mm"
            )
            self._layer_attributes[self._layer].append(
                f"LAYER_BOTTOM_LEFT Layer:{self._layer - 1} X={self._layer_blx:.3f}mm Y={self._layer_bly:.3f}mm"
            )

        # Increment layer counter and set mode
        self._layer += 1
        self._current_layer_mode = mode
        self._current_layer_overscan = resolved_overscan
        # The IMD power tracking is per-layer: a new layer must always
        # emit power for its first pixel/run.
        self._current_imd_power = None
        # Snapshot the declared speed: power_range() scales the effective
        # minimum from this value until cut_speed() overrides it.
        self._current_layer_speed = speed

        # Reset per-layer bounding box
        self._layer_trx = float('inf')
        self._layer_try = float('inf')
        self._layer_blx = -float('inf')
        self._layer_bly = -float('inf')
        self._last_layer_has_content = False
        # Snapshot the declared power range for this layer: power_range()
        # resolves omitted args from these snapshots.
        self._current_layer_min_power = min_power_1
        self._current_layer_max_power = max_power_1
        # Snapshot the declared frequency for this layer: frequency()
        # saves into this snapshot and sets _frequency_changed; the
        # LAYER_FREQUENCY line is emitted by the next flush.
        # Each layer starts with a clean (unchanged) frequency state.
        self._current_layer_frequency = frequency
        self._frequency_changed = False
        # Deferred power/speed settings are dropped at the layer boundary:
        # pending power_range()/cut_speed() settings only flush when a
        # cut_* action follows within the same layer.
        self._pending_min_power = 8.0
        self._pending_max_power = 70.0
        self._pending_warnings = []
        self._speed_dirty = False
        self._power_dirty = False

        # gluescript (positional args only — matches _parse_gluescript_line)
        self._record(
            "declare_layer", label, color, mode, overscan, speed, frequency,
            min_power_1, max_power_1,
        )

        # rpascript — store in _layer_attributes (assembled later by
        # stage_gluescript); overscan lines go in _layer_overscan (emitted
        # after SELECT_LAYER). The controller is 0-based, so the emitted
        # layer numbers are self._layer - 1; internal gluescript numbering
        # stays 1-based (layer routing and _route_command rely on it).
        attrs: list[str] = []
        attrs.append(f"# Layer {self._layer - 1}: {label}")
        # Escape '#' so the rpascript interpreter's inline-comment stripping
        # does not eat the color value (matches ruida_pa/rpascript/generator.py).
        attrs.append(f"LAYER_COLOR Layer:{self._layer - 1} Color:{color.replace('#', '\\#')}")
        attrs.append(
            f"CUT_SPEED_LASER_1 Layer:{self._layer - 1} Speed:{speed}mm/S"
        )
        attrs.append(
            f"LAYER_MIN_POWER_1 Layer:{self._layer - 1} Power:{min_power_1}%"
        )
        attrs.append(
            f"LAYER_MAX_POWER_1 Layer:{self._layer - 1} Power:{max_power_1}%"
        )
        attrs.extend(power_warnings)
        attrs.append(
            f"LAYER_FREQUENCY Laser:0 Layer:{self._layer - 1} Freq:{frequency:.3f}KHz"
        )
        attrs.append(f"LAYER_ATTRIBUTES Layer:{self._layer - 1} 0")
        self._layer_attributes[self._layer] = attrs
        self._layer_overscan[self._layer] = list(self._overscan_modes[resolved_overscan])

        # Action boundary signal (for RPC batch sending)
        self._on_action_boundary()

    # ------------------------------------------------------------------ #
    #  Phase 4: Jogging & Homing Methods
    # ------------------------------------------------------------------ #

    def _emit_live_lines(self, lines: list[str]) -> list[str] | None:
        """Send generated live (jog/home) lines.

        Default (pure) implementation: returns the lines unchanged so a
        standalone GlueScript instance stays a pure generator. When composed
        with a driver, ``_live_sender`` is set to the driver and this method
        forwards to the driver's ``_emit_live_lines`` so the lines are sent
        live (see ruida_driver.py).
        """
        sender = getattr(self, "_live_sender", None)
        if sender is not None:
            return sender._emit_live_lines(lines)
        return lines

    def jog_set_xy_speed(self, speed: float) -> None:
        """Set XY jog speed in mm/s."""
        self.jog_xy_speed = speed

    def jog_set_z_speed(self, speed: float) -> None:
        """Set Z jog speed in mm/s."""
        self.jog_z_speed = speed

    def jog_set_u_speed(self, speed: float) -> None:
        """Set U jog speed in mm/s."""
        self.jog_u_speed = speed

    def jog_set_xy_rel(self, delta: float) -> None:
        """Set relative XY jog distance in mm."""
        self.x_rel = delta
        self.y_rel = delta

    def jog_set_z_rel(self, delta: float) -> None:
        """Set relative Z jog distance in mm."""
        self.z_rel = delta

    def jog_set_u_rel(self, delta: float) -> None:
        """Set relative U jog distance in mm."""
        self.u_rel = delta

    def jog_xy_to(self, x: float, y: float) -> list[str] | None:
        """Generate jog rpascript to move XY to absolute coordinate.

        On RdDriver, sends the lines immediately via _emit_live_lines;
        on a standalone GlueScript (default hook), returns the generated
        lines unchanged. Returns the sent lines, or None if nothing was
        sent.

        Returns:
            list[str] | None: rpascript lines for the jog command, or
            None if nothing was sent.
        """
        lines = [
            f"SPEED_LASER_1 {self.jog_xy_speed}",
            f"JOG_XY Rel:MACHINE X={x}mm Y={y}mm",
        ]
        sent = self._emit_live_lines(lines)
        if sent is not None:
            self._current_x = x
            self._current_y = y
        return sent

    def jog_x_to(self, x: float) -> list[str] | None:
        """Generate jog rpascript to move X to absolute coordinate.

        On RdDriver, sends the lines immediately via _emit_live_lines;
        on a standalone GlueScript (default hook), returns the generated
        lines unchanged. Returns the sent lines, or None if nothing was
        sent.
        """
        lines = [
            f"SPEED_LASER_1 {self.jog_xy_speed}",
            f"JOG_X Rel:MACHINE X={x}mm",
        ]
        sent = self._emit_live_lines(lines)
        if sent is not None:
            self._current_x = x
        return sent

    def jog_y_to(self, y: float) -> list[str] | None:
        """Generate jog rpascript to move Y to absolute coordinate.

        On RdDriver, sends the lines immediately via _emit_live_lines;
        on a standalone GlueScript (default hook), returns the generated
        lines unchanged. Returns the sent lines, or None if nothing was
        sent.
        """
        lines = [
            f"SPEED_LASER_1 {self.jog_xy_speed}",
            f"JOG_Y Rel:MACHINE Y={y}mm",
        ]
        sent = self._emit_live_lines(lines)
        if sent is not None:
            self._current_y = y
        return sent

    def jog_z_to(self, z: float) -> list[str] | None:
        """Generate jog rpascript to move Z to absolute coordinate.

        On RdDriver, sends the lines immediately via _emit_live_lines;
        on a standalone GlueScript (default hook), returns the generated
        lines unchanged. Returns the sent lines, or None if nothing was
        sent. Warns if current Z is above 2000mm (suggesting Z home
        needed).
        """
        if z > 2000.0:
            logger.warning(
                "Requested Z position %.3fmm is above 2000mm. "
                "A Z home may be required to establish the correct home position.",
                z,
            )
            return self._emit_live_lines([])
        lines = [
            f"SPEED_LASER_1 {self.jog_z_speed}",
            f"JOG_Z Rel:MACHINE Z={z}mm",
        ]
        sent = self._emit_live_lines(lines)
        if sent is not None:
            self._current_z = z
        return sent

    def jog_u_to(self, u: float) -> list[str] | None:
        """Generate jog rpascript to move U to absolute coordinate.

        On RdDriver, sends the lines immediately via _emit_live_lines;
        on a standalone GlueScript (default hook), returns the generated
        lines unchanged. Returns the sent lines, or None if nothing was
        sent.
        """
        lines = [
            f"SPEED_LASER_1 {self.jog_u_speed}",
            f"JOG_U Rel:MACHINE U={u}mm",
        ]
        sent = self._emit_live_lines(lines)
        if sent is not None:
            self._current_u = u
        return sent

    def jog_xy_rel(self, x: float | None = None, y: float | None = None) -> list[str] | None:
        """Generate jog rpascript to move XY relative to current position.

        When x or y is None, the configured jog distance (x_rel / y_rel)
        is used. On RdDriver, sends the lines immediately via
        _emit_live_lines; on a standalone GlueScript (default hook),
        returns the generated lines unchanged. Returns the sent lines, or
        None if nothing was sent.
        """
        if x is None:
            x = self.x_rel
        if y is None:
            y = self.y_rel
        lines = [
            f"SPEED_LASER_1 {self.jog_xy_speed}",
            f"JOG_XY Rel:CURRENT X={x}mm Y={y}mm",
        ]
        sent = self._emit_live_lines(lines)
        if sent is not None:
            self._current_x += x
            self._current_y += y
        return sent

    def jog_x_rel(self, x: float | None = None) -> list[str] | None:
        """Generate jog rpascript to move X relative to current position.

        On RdDriver, sends the lines immediately via _emit_live_lines;
        on a standalone GlueScript (default hook), returns the generated
        lines unchanged. Returns the sent lines, or None if nothing was
        sent.
        """
        if x is None:
            x = self.x_rel
        lines = [
            f"SPEED_LASER_1 {self.jog_xy_speed}",
            f"JOG_X Rel:CURRENT X={x}mm",
        ]
        sent = self._emit_live_lines(lines)
        if sent is not None:
            self._current_x += x
        return sent

    def jog_y_rel(self, y: float | None = None) -> list[str] | None:
        """Generate jog rpascript to move Y relative to current position.

        On RdDriver, sends the lines immediately via _emit_live_lines;
        on a standalone GlueScript (default hook), returns the generated
        lines unchanged. Returns the sent lines, or None if nothing was
        sent.
        """
        if y is None:
            y = self.y_rel
        lines = [
            f"SPEED_LASER_1 {self.jog_xy_speed}",
            f"JOG_Y Rel:CURRENT Y={y}mm",
        ]
        sent = self._emit_live_lines(lines)
        if sent is not None:
            self._current_y += y
        return sent

    def jog_z_rel(self, z: float | None = None) -> list[str] | None:
        """Generate jog rpascript to move Z relative to current position.

        A positive distance moves the table down. On RdDriver, sends the
        lines immediately via _emit_live_lines; on a standalone
        GlueScript (default hook), returns the generated lines unchanged.
        Returns the sent lines, or None if nothing was sent.
        """
        if z is None:
            z = self.z_rel
        lines = [
            f"SPEED_LASER_1 {self.jog_z_speed}",
            f"JOG_Z Rel:CURRENT Z={z}mm",
        ]
        sent = self._emit_live_lines(lines)
        if sent is not None:
            self._current_z += z
        return sent

    def jog_u_rel(self, u: float | None = None) -> list[str] | None:
        """Generate jog rpascript to move U relative to current position.

        On RdDriver, sends the lines immediately via _emit_live_lines;
        on a standalone GlueScript (default hook), returns the generated
        lines unchanged. Returns the sent lines, or None if nothing was
        sent.
        """
        if u is None:
            u = self.u_rel
        lines = [
            f"SPEED_LASER_1 {self.jog_u_speed}",
            f"JOG_U Rel:CURRENT U={u}mm",
        ]
        sent = self._emit_live_lines(lines)
        if sent is not None:
            self._current_u += u
        return sent

    def update_position(
        self,
        x: float | None = None,
        y: float | None = None,
        z: float | None = None,
        u: float | None = None,
    ) -> None:
        """Sync tracked position from controller-reported coordinates.

        Called when a live session receives position replies.
        While a job is being assembled or re-staged (_assembling), the
        position model is the trajectory cursor and must not be overwritten
        by replies — the update is then ignored.

        Args:
            x/y/z/u: New axis position in mm; None leaves that axis unchanged.
        """
        if self._assembling:
            return
        if x is not None:
            self._current_x = float(x)
        if y is not None:
            self._current_y = float(y)
        if z is not None:
            self._current_z = float(z)
        if u is not None:
            self._current_u = float(u)

    def home(self) -> list[str] | None:
        """Move the X and Y axes to the current origin reference.

        This jogs the XY axes to the controller's current (0, 0)
        reference point rather than performing a true machine home
        (which would establish the origin via limit switches). It
        deliberately avoids the controller reset that the HOME_XY
        command triggers. Note this intentionally differs from
        home_z()/home_u() (true homing) and from reset() (which still
        emits HOME_XY).

        On RdDriver, sends the lines immediately via _emit_live_lines;
        on a standalone GlueScript (default hook), returns the generated
        lines unchanged. Returns the sent lines, or None if nothing was
        sent.

        Returns:
            list[str] | None: rpascript lines for the home command.
        """
        return self.jog_xy_to(0, 0)

    def home_z(self) -> list[str] | None:
        """Generate rpascript to home the Z axis.

        On machines whose Z reference is an auto-focus probe the behaviour
        depends on the controller: an RDC6442S probes and backs off to the
        focus distance, while an RDC8445S stops at the probe with the work
        against it. Use focus_z() to probe and finish at focus height.

        On RdDriver, sends the lines immediately via _emit_live_lines;
        on a standalone GlueScript (default hook), returns the generated
        lines unchanged. Returns the sent lines, or None if nothing was
        sent.

        Returns:
            list[str] | None: ["HOME_Z"] as rpascript to home the Z axis.
        """
        lines = ["HOME_Z"]
        return self._emit_live_lines(lines)

    def focus_z(self) -> list[str] | None:
        """Generate rpascript to run the controller's Z auto-focus.

        Raises the table until the focus probe triggers, then moves to the
        configured focus distance and sets Z to it (the same routine as the
        controller panel's Focus key). On an RDC8445S, HOME_Z also probes
        but stops at the probe-contact point with Z set to 0, leaving the
        work against the probe; FOCUS_Z references Z and leaves the work at
        focus height. Both need material under the probe.

        On RdDriver, sends the lines immediately via _emit_live_lines;
        on a standalone GlueScript (default hook), returns the generated
        lines unchanged. Returns the sent lines, or None if nothing was
        sent.

        Returns:
            list[str] | None: ["FOCUS_Z"] as rpascript to auto-focus Z.
        """
        lines = ["FOCUS_Z"]
        return self._emit_live_lines(lines)

    def home_u(self) -> list[str] | None:
        """Generate rpascript to home the U axis (rotary).

        On RdDriver, sends the lines immediately via _emit_live_lines;
        on a standalone GlueScript (default hook), returns the generated
        lines unchanged. Returns the sent lines, or None if nothing was
        sent.

        Returns:
            list[str] | None: ["HOME_U"] as rpascript to home the U axis
            (rotary).
        """
        lines = ["HOME_U"]
        return self._emit_live_lines(lines)

    def pause(self) -> list[str] | None:
        """Generate rpascript to pause the current job.

        On RdDriver, sends the lines immediately via _emit_live_lines;
        on a standalone GlueScript (default hook), returns the generated
        lines unchanged. Returns the sent lines, or None if nothing was
        sent.

        Returns:
            list[str] | None: ["PAUSE_JOB"] as rpascript to pause the job.
        """
        lines = ["PAUSE_JOB"]
        return self._emit_live_lines(lines)

    def resume(self) -> list[str] | None:
        """Generate rpascript to resume the current job.

        On RdDriver, sends the lines immediately via _emit_live_lines;
        on a standalone GlueScript (default hook), returns the generated
        lines unchanged. Returns the sent lines, or None if nothing was
        sent.

        Returns:
            list[str] | None: ["RESUME_JOB"] as rpascript to resume the
            job.
        """
        lines = ["RESUME_JOB"]
        return self._emit_live_lines(lines)

    def stop_job(self) -> list[str] | None:
        """Generate rpascript to stop the current job.

        Named stop_job (never stop) so this job-control command cannot
        shadow the RdDriver lifecycle disconnect() teardown. On RdDriver, sends
        the lines immediately via _emit_live_lines; on a standalone
        GlueScript (default hook), returns the generated lines unchanged.
        Returns the sent lines, or None if nothing was sent.

        Returns:
            list[str] | None: ["STOP_JOB"] as rpascript to stop the job.
        """
        lines = ["STOP_JOB"]
        return self._emit_live_lines(lines)

    def reset(self) -> list[str] | None:
        """Generate rpascript to reset the controller.

        Stops the current job and homes the X and Y axes. On RdDriver,
        sends the lines immediately via _emit_live_lines; on a standalone
        GlueScript (default hook), returns the generated lines unchanged.
        Returns the sent lines, or None if nothing was sent.

        Returns:
            list[str] | None: ["STOP_JOB", "HOME_XY"] as rpascript to
            reset the controller.
        """
        lines = ["STOP_JOB", "HOME_XY"]
        return self._emit_live_lines(lines)

    # ------------------------------------------------------------------ #
    #  Phase 5: Layer Actions — Moves, Cuts & Power
    # ------------------------------------------------------------------ #

    def _choose_move_form(self, delta: float) -> str:
        """Choose near or far form based on delta distance.

        Near form: fits in signed 14-bit / 1000 (range -8.192mm to 8.191mm).
        Far form: delta exceeds near range.
        """
        if -8.192 <= delta <= 8.191:
            return "NEAR"
        return "FAR"

    @staticmethod
    def _format_coord(
        form: str, axis: str, absolute: float, delta: float
    ) -> str:
        """Format one coordinate param for a move/cut layer action.

        NEAR commands are relative to the current position (nearX=/nearY=);
        FAR commands are absolute (X=/Y=).
        """
        if form == "NEAR":
            return f"near{axis}={delta:.3f}mm"
        return f"{axis}={absolute:.3f}mm"

    def _expand_bounding_boxes(self, x: float, y: float) -> None:
        """Expand layer and document bounding boxes to include (x, y)."""
        self._last_layer_has_content = True
        # Coerce to float so _expand_deferred applies .3f formatting
        fx, fy = float(x), float(y)
        # Layer — Ruida origin at top-right: TR = min(X,Y), BL = max(X,Y)
        self._layer_trx = min(self._layer_trx, fx)
        self._layer_try = min(self._layer_try, fy)
        self._layer_blx = max(self._layer_blx, fx)
        self._layer_bly = max(self._layer_bly, fy)
        # Document
        self.doc_tr_x = min(self.doc_tr_x, fx)
        self.doc_tr_y = min(self.doc_tr_y, fy)
        self.doc_bl_x = max(self.doc_bl_x, fx)
        self.doc_bl_y = max(self.doc_bl_y, fy)

    def power(self, percent: float | None = None) -> None:
        """Set laser power percentage. Valid only for IMAGE/DEPTHMAP layers.

        Args:
            percent: Power percentage.
        """
        if self._current_layer_mode not in ("IMAGE", "DEPTHMAP"):
            logger.warning(
                "power() called in %s mode layer — only valid for IMAGE/DEPTHMAP layers",
                self._current_layer_mode,
            )
            return
        if percent is None:
            logger.warning("power() called without a percentage value")
            return
        self._record("power", percent)
        self._emit_imd_power(percent)

    def _emit_imd_power(self, percent: float) -> None:
        """Emit immediate-power rpascript for head 1 and head 3.

        Shared by ``power()`` and ``scan_rows()`` so the two styles
        interleave through a single ``_current_imd_power`` tracking value.
        """
        self._layer_actions.setdefault(self._layer, []).append(
            f"IMD_POWER_1 Power:{percent:.1f}%"
        )
        self._layer_actions.setdefault(self._layer, []).append(
            f"IMD_POWER_3 Power:{percent:.1f}%"
        )
        self._current_imd_power = percent

    def scan_rows(
        self,
        rows: list[list[float]],
        origin: tuple[float, float],
        step: tuple[float, float],
        bidirectional: bool = True,
        horizontal: bool = True,
    ) -> None:
        """Raster-fill the current IMAGE/DEPTHMAP layer using run-chunked
        scan rows (compact — roughly one line per power-run, not three lines
        per pixel).

        Consecutive same-power pixels collapse into a single ``CUT_*`` (or
        ``MOVE_*`` for a zero-power run) spanning the run; ``IMD_POWER_1``
        and ``IMD_POWER_3`` are emitted only when the run's power differs
        from the last emitted value. ``_current_imd_power`` is shared with
        ``power()`` so the two styles interleave cleanly in one layer.

        Args:
            rows: row-major power percentages. ``rows[r][c]`` is the power
                (0-100) at pixel (c, r); 0.0 = laser off.
            origin: (x, y) of pixel (0, 0), in mm absolute job-reference
                coords.
            step: (step_x, step_y) pixel pitch in mm.
            bidirectional: alternate scan direction between rows (with a
                cross-axis-only move; otherwise rows return along the scan
                axis).
            horizontal: scan axis — True scans along X (rows advance in Y),
                False scans along Y (rows advance in X).

        Raises:
            ValueError: If no layer is declared, the layer mode is not
                IMAGE/DEPTHMAP, or rows/origin/step are invalid.
        """
        if self._layer < 1:
            raise ValueError(
                "scan_rows() requires a declared layer — call "
                "declare_layer() first"
            )
        if self._current_layer_mode not in ("IMAGE", "DEPTHMAP"):
            raise ValueError(
                f"scan_rows() requires an IMAGE/DEPTHMAP layer, "
                f"not {self._current_layer_mode!r}"
            )
        try:
            ox, oy = (float(v) for v in origin)
            sx, sy = (float(v) for v in step)
        except (TypeError, ValueError) as exc:
            raise ValueError(
                f"scan_rows() origin/step must be (x, y) number pairs, "
                f"got {origin!r} / {step!r}"
            ) from exc
        if (
            not math.isfinite(ox) or not math.isfinite(oy)
            or not math.isfinite(sx) or not math.isfinite(sy)
        ):
            raise ValueError(
                f"scan_rows() origin/step must be finite, got "
                f"{origin!r} / {step!r}"
            )
        if sx == 0.0 or sy == 0.0:
            raise ValueError(f"scan_rows() step must be non-zero, got {step!r}")
        if not rows or not all(isinstance(row, (list, tuple)) and row for row in rows):
            raise ValueError(
                "scan_rows() requires a non-empty rectangular rows matrix"
            )
        ncols = len(rows[0])
        if any(len(row) != ncols for row in rows):
            raise ValueError(
                "scan_rows() rows must be rectangular (equal column counts)"
            )
        rows = [[float(value) for value in row] for row in rows]
        nrows = len(rows)
        self._record(
            "scan_rows", rows, (ox, oy), (sx, sy),
            bool(bidirectional), bool(horizontal),
        )
        self._flush_layer_settings()
        # The scan axis follows column index c; the cross axis follows row
        # index r. Row r's scan direction alternates when bidirectional.
        scan_step, scan_origin = (sx, ox) if horizontal else (sy, oy)
        cross_step, cross_origin = (sy, oy) if horizontal else (sx, ox)

        def to_xy(scan_val: float, cross_val: float) -> tuple[float, float]:
            if horizontal:
                return scan_val, cross_val
            return cross_val, scan_val

        for r in range(nrows):
            row = rows[r]
            cross_val = cross_origin + cross_step * r
            forward = (not bidirectional) or (r % 2 == 0)
            cols_list = (
                list(range(ncols)) if forward else list(range(ncols - 1, -1, -1))
            )
            # Move (laser off) to the start of this row.
            if r == 0 or not bidirectional:
                start_col = 0 if forward else ncols - 1
                scan_start = scan_origin + scan_step * start_col
                x, y = to_xy(scan_start, cross_val)
                self._emit_move_xy(x, y)
            else:
                # Bidirectional: the head already rests at this row's start
                # scan position (the previous row ended there); advance the
                # cross axis only.
                if horizontal:
                    self._emit_move_y(cross_val)
                else:
                    self._emit_move_x(cross_val)
            # Walk runs within this row in scan order.
            idx = 0
            while idx < ncols:
                power = row[cols_list[idx]]
                end = idx
                while (
                    end + 1 < ncols
                    and math.isclose(
                        row[cols_list[end + 1]], power,
                        rel_tol=0.0, abs_tol=0.5,
                    )
                ):
                    end += 1
                if self._current_imd_power is None or not math.isclose(
                    power, self._current_imd_power, rel_tol=0.0, abs_tol=0.5
                ):
                    self._emit_imd_power(power)
                end_col = cols_list[end]
                scan_val = scan_origin + scan_step * end_col
                if math.isclose(power, 0.0, rel_tol=0.0, abs_tol=1e-9):
                    if horizontal:
                        self._emit_move_x(scan_val)
                    else:
                        self._emit_move_y(scan_val)
                else:
                    if horizontal:
                        self._emit_cut_x(scan_val)
                    else:
                        self._emit_cut_y(scan_val)
                idx = end + 1

    def set_max_cut_speed(self, speed: float) -> None:
        """Set the maximum cut speed (mm/s) used by effective-min power scaling.

        Args:
            speed: Maximum cut speed in mm/s.

        Raises:
            ValueError: If speed is not positive.
        """
        if not math.isfinite(speed) or speed <= 0:
            raise ValueError(f"max_cut_speed must be > 0, got {speed}")
        self.max_cut_speed = speed

    def set_power_floor(self, floor: float) -> None:
        """Set the minimum power percentage at which the laser fires.

        The floor biases the effective-min power calculation and replaces
        the hard-coded 8% warning threshold.

        Args:
            floor: Minimum firing power percentage (0-100).

        Raises:
            ValueError: If floor is outside 0-100.
        """
        if not 0 <= floor <= 100:
            raise ValueError(f"power_floor must be between 0 and 100, got {floor}")
        self.power_floor = floor

    def set_power_scaling_enabled(self, enabled: bool) -> None:
        """Enable or disable effective-min power scaling.

        When enabled, ``power_range()`` raises the emitted minimum as the
        current layer's cut speed decreases. When disabled, the resolved
        minimum is emitted unchanged.

        The call is recorded in the gluescript transcript (the coerced
        ``bool``), so a persisted ``.cglu`` replays it and the flag is
        restored before the next ``power_range()`` flush. The line must be
        placed after ``declare_job()``: ``declare_job()`` resets the
        transcript, dropping any line emitted before it. The flag itself is
        per-instance config — never reset by ``new_gluescript()`` or the
        re-stage reset block.
        """
        self.power_scaling_enabled = bool(enabled)
        self._record("set_power_scaling_enabled", bool(enabled))

    def _effective_min_power(
        self, min_power: float, max_power: float, cut_speed: float
    ) -> float:
        """Compute the effective minimum power for a given cut speed.

        As speed decreases toward zero the effective minimum rises toward
        the maximum; at or above ``max_cut_speed`` the resolved minimum is
        returned unchanged. The ``power_floor`` biases the calculation so
        the laser's non-firing band is excluded from the ramp span.

        Args:
            min_power: Resolved minimum power percentage.
            max_power: Resolved maximum power percentage.
            cut_speed: Current layer cut speed in mm/s.

        Returns:
            float: The effective minimum power percentage.

        Raises:
            ValueError: If ``max_cut_speed`` is not positive.
        """
        if not math.isfinite(self.max_cut_speed) or self.max_cut_speed <= 0:
            raise ValueError("max_cut_speed must be > 0")
        max_cut_speed = self.max_cut_speed
        power_floor = self.power_floor
        eff_cut_speed = max(0.0, min(cut_speed, max_cut_speed))
        unbiased_min_power = max(min_power - power_floor, 0)
        unbiased_max_power = min(max_power, 100) - power_floor
        span = unbiased_max_power - unbiased_min_power
        return (unbiased_max_power - ((eff_cut_speed / max_cut_speed) * span)) + power_floor

    def power_range(
        self, min_power: float | None = None, max_power: float | None = None
    ) -> None:
        """Save the min/max power ramp range for the current layer.

        The settings are NOT emitted here: they are saved as pending state
        (with a dirty flag) and flushed by the next ``cut_*`` action —
        ``_flush_layer_settings()`` emits the rpascript immediately before
        the ``CUT_*`` line. Pending settings with no following cut are
        dropped (``declare_layer()`` boundary or end-of-job).

        The flush emits, in this order: ``CUT_SPEED_LASER_1`` (only when
        ``cut_speed()`` was called since the last flush),
        ``LAYER_FREQUENCY`` (only when the frequency changed since the
        last flush, then the change flag is cleared),
        ``SELECT_LAYER``, ``MIN_POWER_1 Power:{emitted_min}%`` and
        ``MAX_POWER_1 Power:{max_power}%``, overriding the previously
        active ramp range from that point onward.

        Args:
            min_power: Minimum power percentage, or None to use the layer's
                declared min_power_1 (default 8.0).
            max_power: Maximum power percentage, or None to use the layer's
                declared max_power_1 (default 70.0).

        Effective-min scaling: when ``power_scaling_enabled`` is True (the
        default), the emitted minimum rises as the layer's cut speed
        decreases — at ``max_cut_speed`` or above the resolved minimum is
        emitted unchanged, and at zero speed the emitted minimum equals the
        maximum. The emitted minimum is clamped to at most the maximum.
        When scaling is disabled the resolved minimum is emitted unchanged
        (no clamp — ``power_range(70, 50)`` still emits ``[70, 50]`` with a
        warning). The layer's declared minimum is never scaled; only the
        ``power_range()`` emission is.

        Constraints:
            - A layer must be declared first (raises ValueError).
            - min_power exceeding max_power emits a ``# warning:`` comment
              into the layer's action block (no longer raises).
            - min_power below the power floor emits a ``# warning:``
              comment into the layer's action block (no longer raises).
            - max_power above 70% logs a warning and emits a ``# warning:``
              comment, mirroring declare_layer().

        May be called multiple times per layer, including between jog,
        move, or cut actions: each call replaces the pending range, so only
        the LAST call before a cut is flushed. Omitted args always resolve
        from the layer's declared powers (not the previous power_range()
        call).

        Frequency gating: ``frequency()`` only saves the value and sets a
        change flag; the flush emits the ``LAYER_FREQUENCY`` line (before
        ``SELECT_LAYER``) only when that flag is set, then clears it. A
        frequency change therefore only takes effect when followed by a
        power change, and a power change requires a preceding layer
        selection.

        Error surfaces: this method raises ValueError when no layer has
        been declared; when re-staging wraps a replay of a persisted
        transcript, that violation surfaces as RuntimeError ("Error
        re-staging command ...") wrapping the ValueError. When power
        scaling is enabled, a corrupted ``max_cut_speed`` (non-finite or
        <= 0, e.g. via direct attribute assignment) raises
        ValueError("max_cut_speed must be > 0") at the flush — i.e. at the
        next ``cut_*`` action, only when a cut follows.
        """
        if self._layer < 1:
            raise ValueError(
                "power_range() requires a declared layer — call "
                "declare_layer() first"
            )
        # Transcript must preserve the caller's own args (None falls back
        # to the declared layer powers on replay), while the rpascript
        # lines carry the resolved values.
        orig_min_power, orig_max_power = min_power, max_power
        resolved_min_power = (
            self._current_layer_min_power if min_power is None else min_power
        )
        resolved_max_power = (
            self._current_layer_max_power if max_power is None else max_power
        )
        # Out-of-range values log immediately and are saved as pending
        # warning comments, emitted with the flush. Each call REPLACES the
        # pending warnings (never extends) so only the last range's
        # warnings reach the rpascript.
        power_warnings: list[str] = []
        if resolved_min_power > resolved_max_power:
            logger.warning(
                "Minimum power %s%% exceeds maximum power %s%%",
                resolved_min_power, resolved_max_power,
            )
            power_warnings.append(
                f"# warning: min_power_1 {resolved_min_power}% exceeds "
                f"max_power_1 {resolved_max_power}%"
            )
        if resolved_min_power < self.power_floor:
            logger.warning(
                "Minimum power %s%% is below %s%% — CO2 laser will not "
                "reliably fire below this threshold",
                resolved_min_power, self.power_floor,
            )
            power_warnings.append(
                f"# warning: min_power_1 {resolved_min_power}% is below the "
                f"recommended minimum of {self.power_floor}%"
            )
        if resolved_max_power > 70.0:
            logger.warning(
                "Maximum power %s%% exceeds 70%% — CO2 laser tube life "
                "is reduced at higher power settings", resolved_max_power
            )
            power_warnings.append(
                f"# warning: max_power_1 {resolved_max_power}% exceeds the "
                f"recommended maximum of 70%"
            )
        self._record("power_range", orig_min_power, orig_max_power)
        # Save the resolved settings as pending state; the next cut_*
        # action flushes them, scaling the minimum against the current
        # layer speed at flush time.
        self._pending_min_power = resolved_min_power
        self._pending_max_power = resolved_max_power
        self._pending_warnings = power_warnings
        self._power_dirty = True

    def set_mode(self, mode: str) -> None:
        """Switch the current layer to another layer mode mid-stream.

        Changes the mode used by downstream gating (e.g. ``power()`` only
        fires in IMAGE/DEPTHMAP layers) and forces the mode's overscan
        override when the effective overscan differs. The rpascript is
        change-gated: a switch to the layer's current mode emits only the
        transcript line and emits no rpascript at all.

        A mid-stream mode switch has NO direct rpascript line beyond the
        overscan-forcing: switching to VECTOR re-emits OVERSCAN_OFF (when
        the effective overscan differs), and switching to a non-override
        mode emits nothing — an explicitly set overscan persists across
        the switch and must be cancelled with ``set_overscan("NONE")``.
        A declared overscan is not restored when returning to a
        non-override mode; the caller restores it via ``set_overscan``.

        Args:
            mode: Layer mode (VECTOR, RASTER, DITHER, IMAGE, DEPTHMAP).

        Raises:
            ValueError: If no layer is declared, or mode is invalid.
        """
        if self._layer < 1:
            raise ValueError(
                "set_mode() requires a declared layer — call "
                "declare_layer() first"
            )
        if mode not in self._layer_modes:
            raise ValueError(
                f"Invalid layer mode: {mode!r}. "
                f"Valid options: {', '.join(self._layer_modes)}"
            )
        self._record("set_mode", mode)
        if mode == self._current_layer_mode:
            return
        self._current_layer_mode = mode
        override = self._layer_modes[mode]
        if override and self._current_layer_overscan != override:
            self._layer_actions.setdefault(self._layer, []).extend(
                list(self._overscan_modes[override])
            )
            self._current_layer_overscan = override

    def set_overscan(self, overscan: str) -> None:
        """Set the overscan mode for the current layer at the call position.

        Unlike ``declare_layer()``, this method does NOT consult the
        VECTOR mode override: the caller has opted into explicit
        per-section overscan, so the requested mode is emitted verbatim
        into the current layer's action block at the call position. This
        allows per-section overscan within a single layer.

        The rpascript is change-gated: setting the effective overscan to
        its current value emits only the transcript line.

        Args:
            overscan: Overscan mode (NONE, X, X_BI, Y, Y_BI, XY).

        Raises:
            ValueError: If no layer is declared, or overscan is invalid.
        """
        if self._layer < 1:
            raise ValueError(
                "set_overscan() requires a declared layer — call "
                "declare_layer() first"
            )
        if overscan not in self._overscan_modes:
            raise ValueError(
                f"Invalid overscan mode: {overscan!r}. "
                f"Valid options: {', '.join(self._overscan_modes)}"
            )
        self._record("set_overscan", overscan)
        if overscan == self._current_layer_overscan:
            return
        self._layer_actions.setdefault(self._layer, []).extend(
            list(self._overscan_modes[overscan])
        )
        self._current_layer_overscan = overscan

    def air_assist_on(self) -> None:
        """Enable air assist for the current layer.

        Expands to AIR_ASSIST_ON in the rpascript layer actions.
        """
        self._record("air_assist_on")
        self._layer_actions.setdefault(self._layer, []).append("AIR_ASSIST_ON")

    def air_assist_off(self) -> None:
        """Disable air assist for the current layer.

        Expands to AIR_ASSIST_OFF in the rpascript layer actions.
        """
        self._record("air_assist_off")
        self._layer_actions.setdefault(self._layer, []).append("AIR_ASSIST_OFF")

    def cut_speed(self, speed: float) -> None:
        """Set cut speed for the current layer.

        The speed is NOT emitted here: it is saved as pending state (with
        a dirty flag) and flushed by the next ``cut_*`` action —
        ``_flush_layer_settings()`` emits ``CUT_SPEED_LASER_1`` immediately
        before the ``CUT_*`` line. Pending settings with no following cut
        are dropped (``declare_layer()`` boundary or end-of-job). Also
        records the speed for effective-min power scaling: the flush scales
        the pending power minimum from this value.
        """
        self._record("cut_speed", speed)
        self._current_layer_speed = speed
        self._speed_dirty = True

    def move_speed(self, speed: float) -> None:
        """Set move speed for the current layer (comment-only for now).

        Expands to a ``# move_speed(...)`` comment in the rpascript layer
        actions — the speed command is not yet wired into rpascript, so
        the value is preserved in the transcript only.
        """
        self._record("move_speed", speed)
        self._layer_actions.setdefault(self._layer, []).append(f"# move_speed({speed!r})")
        self._comment_only_used = True

    def frequency(self, frequency: float) -> None:
        """Set laser frequency for the current layer.

        Saves the frequency value and marks it as changed; the
        ``LAYER_FREQUENCY`` rpascript line is NOT emitted here. The flush
        emits it (before ``SELECT_LAYER``) only when the frequency differs
        from the layer's declared frequency — a frequency change only
        takes effect when followed by a power change.
        """
        self._record("frequency", frequency)
        if frequency != self._current_layer_frequency:
            self._frequency_changed = True
        self._current_layer_frequency = frequency

    def pwm(self, duration: float) -> None:
        """Set laser pulse width in microseconds (comment-only for now).

        Expands to a ``# pwm(...)`` comment in the rpascript layer actions.
        Durations above 1000us (1mS) exceed the maximum laser pulse width
        and log a warning.
        """
        if duration > 1000:
            logger.warning(
                "pwm(%s) duration exceeds the 1000us (1mS) maximum laser pulse width",
                duration,
            )
        self._record("pwm", duration)
        self._layer_actions.setdefault(self._layer, []).append(f"# pwm({duration!r})")
        self._comment_only_used = True

    def select_laser(self, laser: int) -> None:
        """Select a laser head for the current layer.

        Only laser head 1 is currently wired into rpascript; selecting any
        other head logs a warning and emits nothing, so the job keeps a
        single-head transcript.
        """
        self._record("select_laser", laser)
        if laser == 1:
            self._layer_actions.setdefault(self._layer, []).append("LASER_DEVICE_1")
        else:
            logger.warning(
                "select_laser(%s) ignored - only laser head 1 is currently wired in rpascript",
                laser,
            )

    def pierce(self, duration: float) -> None:
        """Pierce at the current position for ``duration`` milliseconds, then
        continue with the next action ("pierce on move").

        The head does not move while the laser fires: position it first with
        ``move_xy_to()``/``cut_xy_to()``, then pierce, then move on — the
        GlueScript equivalent of a MeerK40t ``DwellCut`` / RDWorks "dot"
        pause.

        Args:
            duration: Pierce time in milliseconds (>= 0).

        Raises:
            ValueError: If ``duration`` is not finite or is negative.
        """
        self._emit_delay_action("pierce", "CUT_PIERCE", duration)

    def add_delay(self, duration: float) -> None:
        """Add ``duration`` milliseconds of delay to each cut segment in the
        current layer (Ruida per-segment delay). Mirrors a MeerK40t
        WaitCut-style non-laser pause.

        Args:
            duration: Delay in milliseconds (>= 0).

        Raises:
            ValueError: If ``duration`` is not finite or is negative.
        """
        self._emit_delay_action("add_delay", "ADD_CUT_DELAY", duration)

    def laser_on_delay(self, duration: float) -> None:
        """Set the current layer's delay-before-laser-fires to ``duration``
        milliseconds.

        Args:
            duration: Delay in milliseconds (>= 0).

        Raises:
            ValueError: If ``duration`` is not finite or is negative.
        """
        self._emit_delay_action("laser_on_delay", "LASER_ON_DELAY", duration)

    def laser_off_delay(self, duration: float) -> None:
        """Set the current layer's delay-after-laser-stops to ``duration``
        milliseconds.

        Args:
            duration: Delay in milliseconds (>= 0).

        Raises:
            ValueError: If ``duration`` is not finite or is negative.
        """
        self._emit_delay_action("laser_off_delay", "LASER_OFF_DELAY", duration)

    def _emit_delay_action(
        self, method: str, mnemonic: str, duration: float
    ) -> None:
        """Append one delay-family action to the current layer's action block.

        ``method`` is the transcript method name (for re-staging/RPC replay);
        ``mnemonic`` is the rpascript command. Like ``air_assist_on()`` /
        ``select_laser()`` this is a plain action append — it does NOT trigger
        a deferred-settings flush, so pending ``cut_speed()``/``power()``
        settings stay deferred until the next ``cut_*`` action.
        """
        if not math.isfinite(duration) or duration < 0:
            raise ValueError(f"{method} duration must be >= 0, got {duration}")
        self._record(method, duration)
        self._layer_actions.setdefault(self._layer, []).append(
            f"{mnemonic} {duration:.3f}mS"
        )

    def move_xy_to(self, x: float, y: float) -> None:
        """Move to absolute XY coordinate relative to job reference point."""
        self._record("move_xy_to", x, y)
        self._emit_move_xy(x, y)

    def _emit_move_xy(self, x: float, y: float) -> None:
        """Emit a move action (no transcript line); see move_xy_to()."""
        delta_x = x - self._current_x
        delta_y = y - self._current_y
        form_x = self._choose_move_form(delta_x)
        form_y = self._choose_move_form(delta_y)
        # Use the more restrictive form
        form = "NEAR" if form_x == "NEAR" and form_y == "NEAR" else "FAR"
        self._layer_actions.setdefault(self._layer, []).append(
            f"MOVE_{form}_XY {self._format_coord(form, 'X', x, delta_x)} "
            f"{self._format_coord(form, 'Y', y, delta_y)}"
        )
        self._current_x = x
        self._current_y = y
        self._expand_bounding_boxes(x, y)

    def move_x_to(self, x: float) -> None:
        """Move to absolute X coordinate relative to job reference point.

        This is a layer action: the emitted command is recorded in the
        current layer's action list.
        """
        self._record("move_x_to", x)
        self._emit_move_x(x)

    def _emit_move_x(self, x: float) -> None:
        """Emit a move-along-X action (no transcript line); see move_x_to()."""
        delta_x = x - self._current_x
        form = self._choose_move_form(delta_x)
        if form == "NEAR":
            line = f"MOVE_NEAR_X {self._format_coord(form, 'X', x, delta_x)}"
        else:
            # MOVE_FAR_X does not function as expected — move along X using
            # the two-axis FAR form, holding Y at its current position.
            line = f"MOVE_FAR_XY X={x:.3f}mm Y={self._current_y:.3f}mm"
        self._layer_actions.setdefault(self._layer, []).append(line)
        self._current_x = x
        self._expand_bounding_boxes(x, self._current_y)

    def move_y_to(self, y: float) -> None:
        """Move to absolute Y coordinate relative to job reference point.

        This is a layer action: the emitted command is recorded in the
        current layer's action list.
        """
        self._record("move_y_to", y)
        self._emit_move_y(y)

    def _emit_move_y(self, y: float) -> None:
        """Emit a move-along-Y action (no transcript line); see move_y_to()."""
        delta_y = y - self._current_y
        form = self._choose_move_form(delta_y)
        if form == "NEAR":
            line = f"MOVE_NEAR_Y {self._format_coord(form, 'Y', y, delta_y)}"
        else:
            # MOVE_FAR_Y does not function as expected — move along Y using
            # the two-axis FAR form, holding X at its current position.
            line = f"MOVE_FAR_XY X={self._current_x:.3f}mm Y={y:.3f}mm"
        self._layer_actions.setdefault(self._layer, []).append(line)
        self._current_y = y
        self._expand_bounding_boxes(self._current_x, y)

    def move_z_to(self, z: float) -> None:
        """Z-axis moves are not implemented in the initial release."""
        raise NotImplementedError("Z-axis moves not yet implemented")

    def move_u_to(self, u: float) -> None:
        """U-axis moves are not implemented in the initial release."""
        raise NotImplementedError("U-axis moves not yet implemented")

    def _flush_layer_settings(self) -> None:
        """Emit deferred power/speed settings before a cut action.

        ``power_range()`` and ``cut_speed()`` only save their settings and
        mark them dirty; this helper emits the pending rpascript into the
        current layer's action block immediately before the next ``cut_*``
        action and clears the dirty flags. Emits only what changed:
        ``CUT_SPEED_LASER_1`` when ``cut_speed()`` was called, and the
        power block (``LAYER_FREQUENCY``-if-changed, ``SELECT_LAYER``,
        ``LAYER_MIN_POWER_1``, ``LAYER_MAX_POWER_1``, pending warnings)
        when ``power_range()`` was called. Pending settings with no
        following cut are dropped (``declare_layer()`` boundary or
        end-of-job).

        Raises:
            ValueError: When power scaling is enabled and ``max_cut_speed``
                is corrupted (non-finite or <= 0) — the corrupted-config
                error surfaces here, at the cut, not at ``power_range()``.
        """
        if not (self._speed_dirty or self._power_dirty):
            return
        layer = self._layer
        speed_dirty = self._speed_dirty
        power_dirty = self._power_dirty
        emitted: list[str] = []
        if speed_dirty:
            emitted.append(
                f"CUT_SPEED_LASER_1 Layer:{layer - 1} "
                f"Speed={self._current_layer_speed}"
            )
        if power_dirty:
            if self._frequency_changed:
                emitted.append(
                    f"LAYER_FREQUENCY Laser:0 Layer:{layer - 1} "
                    f"Freq:{self._current_layer_frequency:.3f}KHz"
                )
            emitted.append(f"SELECT_LAYER Layer:{layer - 1}")
            if self.power_scaling_enabled:
                effective = self._effective_min_power(
                    self._pending_min_power,
                    self._pending_max_power,
                    self._current_layer_speed,
                )
                emitted_min = min(effective, self._pending_max_power)
            else:
                emitted_min = self._pending_min_power
            emitted.append(
                f"LAYER_MIN_POWER_1 Layer:{layer - 1} Power:{emitted_min}%"
            )
            emitted.append(
                f"LAYER_MAX_POWER_1 Layer:{layer - 1} "
                f"Power:{self._pending_max_power}%"
            )
            emitted.extend(self._pending_warnings)
        # declare_layer() does NOT pre-create _layer_actions[self._layer] —
        # use setdefault, never direct indexing. Commit the assembled block
        # and clear the dirty flags only after the append succeeds: a
        # corrupted-config ValueError from _effective_min_power() must leave
        # every pending flag intact, so a later (fixed) cut still emits the
        # complete block instead of silently dropping the speed/frequency.
        self._layer_actions.setdefault(layer, []).extend(emitted)
        if speed_dirty:
            self._speed_dirty = False
        if power_dirty:
            self._frequency_changed = False
            self._power_dirty = False
            self._pending_warnings = []

    def cut_xy_to(self, x: float, y: float) -> None:
        """Cut to absolute XY coordinate relative to job reference point."""
        self._record("cut_xy_to", x, y)
        self._emit_cut_xy(x, y)

    def _emit_cut_xy(self, x: float, y: float) -> None:
        """Emit a cut action (no transcript line); see cut_xy_to()."""
        self._flush_layer_settings()
        delta_x = x - self._current_x
        delta_y = y - self._current_y
        form_x = self._choose_move_form(delta_x)
        form_y = self._choose_move_form(delta_y)
        form = "NEAR" if form_x == "NEAR" and form_y == "NEAR" else "FAR"
        self._layer_actions.setdefault(self._layer, []).append(
            f"CUT_{form}_XY {self._format_coord(form, 'X', x, delta_x)} "
            f"{self._format_coord(form, 'Y', y, delta_y)}"
        )
        self._current_x = x
        self._current_y = y
        self._expand_bounding_boxes(x, y)

    def cut_x_to(self, x: float) -> None:
        """Cut to absolute X coordinate relative to job reference point.

        This is a layer action: the emitted command is recorded in the
        current layer's action list.
        """
        self._record("cut_x_to", x)
        self._emit_cut_x(x)

    def _emit_cut_x(self, x: float) -> None:
        """Emit a cut-along-X action (no transcript line); see cut_x_to()."""
        self._flush_layer_settings()
        delta_x = x - self._current_x
        form = self._choose_move_form(delta_x)
        if form == "NEAR":
            line = f"CUT_NEAR_X {self._format_coord(form, 'X', x, delta_x)}"
        else:
            # CUT_FAR_X is not yet discovered — cut along X using the
            # two-axis FAR form, holding Y at its current position.
            line = f"CUT_FAR_XY X={x:.3f}mm Y={self._current_y:.3f}mm"
        self._layer_actions.setdefault(self._layer, []).append(line)
        self._current_x = x
        self._expand_bounding_boxes(x, self._current_y)

    def cut_y_to(self, y: float) -> None:
        """Cut to absolute Y coordinate relative to job reference point.

        This is a layer action: the emitted command is recorded in the
        current layer's action list.
        """
        self._record("cut_y_to", y)
        self._emit_cut_y(y)

    def _emit_cut_y(self, y: float) -> None:
        """Emit a cut-along-Y action (no transcript line); see cut_y_to()."""
        self._flush_layer_settings()
        delta_y = y - self._current_y
        form = self._choose_move_form(delta_y)
        if form == "NEAR":
            line = f"CUT_NEAR_Y {self._format_coord(form, 'Y', y, delta_y)}"
        else:
            # CUT_FAR_Y is not yet discovered — cut along Y using the
            # two-axis FAR form, holding X at its current position.
            line = f"CUT_FAR_XY X={self._current_x:.3f}mm Y={y:.3f}mm"
        self._layer_actions.setdefault(self._layer, []).append(line)
        self._current_y = y
        self._expand_bounding_boxes(self._current_x, y)

    def cut_z_to(self, z: float) -> None:
        """Z-axis cuts are not implemented in the initial release."""
        raise NotImplementedError("Z-axis cuts not yet implemented")

    def cut_u_to(self, u: float) -> None:
        """U-axis cuts are not implemented in the initial release."""
        raise NotImplementedError("U-axis cuts not yet implemented")

    # ------------------------------------------------------------------ #
    #  Phase 6: Script Staging & Finalization
    # ------------------------------------------------------------------ #

    def _on_action_boundary(self) -> None:
        """Callback for RPC batch sending optimization.

        Called when declare_layer or end_job signals a boundary.
        Subclasses can override to send accumulated actions to a
        connected RPC client.
        """
        pass

    def add_layer_action(self, layer: int, lines: list[str]) -> None:
        """Add raw rpascript lines to a specific layer's action list.

        Used by external callers (e.g., TUI) to add jog commands or
        other actions to a layer. The lines will be assembled into
        the final rpascript by stage_gluescript(). `layer` is the internal
        1-based layer key (TUI/gluescript numbering, starting at 1);
        rpascript emission converts it to the controller's 0-based index
        (`layer_num - 1` at the SELECT_LAYER emission).
        """
        self._layer_actions.setdefault(layer, []).extend(lines)

    def _replay_lines(self, lines: list[str]) -> None:
        """Replay transcript lines through the command registry.

        Input lines are first joined via ``_join_continuation_lines``,
        so multi-line parameter spans become single logical lines.
        Shared by the full re-stage path (``stage_gluescript``) and the
        incremental delta path (``stage_gluescript_delta``): after
        joining, blank lines and ``#``-comment lines are skipped,
        live-only commands are skipped with a warning, unknown commands
        and registry call errors raise ``RuntimeError``. Behavior is
        identical for both callers.
        """
        for line in _join_continuation_lines(lines):
            if not line.strip():
                continue
            try:
                name, args, kwargs = self._parse_gluescript_line(line)
            except (ValueError, SyntaxError) as exc:
                raise RuntimeError(
                    f"Failed to parse gluescript line: {line!r}: {exc}"
                ) from exc
            if name not in self._command_registry:
                raise RuntimeError(
                    f"Unknown gluescript command: {name!r} in line {line!r}"
                )
            if name in self.LIVE_ONLY_COMMANDS:
                logger.warning(
                    "Skipping live-only command %r during re-stage "
                    "(live-only commands act on the live session and are not part of a saved job)",
                    name,
                )
                continue
            try:
                self._command_registry[name](*args, **kwargs)
            except Exception as exc:
                raise RuntimeError(
                    f"Error re-staging command {name!r} with args {args!r} "
                    f"and kwargs {kwargs!r}: {exc}"
                ) from exc

    def _assemble_rpascript(self) -> None:
        """Assemble rpascript from structured storage.

        Shared by ``stage_gluescript()`` and ``stage_gluescript_delta()``:
        job header, inline prelude, all layer attributes, LAST_LAYER, all
        layer actions with SELECT_LAYER prefix, inline epilogue, END_JOB,
        EOF, then deferred-variable expansion. Sets ``_stage_complete``
        and fires the inline() staging warning when inline was used and
        the comment-only warning when move_speed/pwm
        were used.
        """
        self.rpascript = []

        # Section 1: Job header (reference point, start_job, settings)
        self.rpascript.extend(self._job_header)

        # Inline commands issued before the first layer land right after
        # the job header, preserving their call position.
        self.rpascript.extend(self._inline_prelude)

        # Section 2: All layer attributes (sorted by layer number)
        for layer_num in sorted(self._layer_attributes):
            self.rpascript.extend(self._layer_attributes[layer_num])

        # Between the layer attributes (Section 2) and the layer actions
        # (Section 3), tell the controller which layer is the last one in
        # the job. Layer keys are sequential 1-based ints, so the max key is
        # the number of layers; subtracting 1 yields the 0-based last index.
        # A job with no declared layers gets no LAST_LAYER.
        if self._layer_attributes:
            self.rpascript.append(
                f"LAST_LAYER Layer:{max(self._layer_attributes) - 1}"
            )

        # Section 3: All layer actions with SELECT_LAYER prefix
        # (SELECT_LAYER carries the same 0-based layer index as the attrs).
        # Overscan lines are emitted immediately after each SELECT_LAYER,
        # before the layer's actions.
        for layer_num in sorted(set(self._layer_actions) | set(self._layer_overscan)):
            self.rpascript.append(f"SELECT_LAYER Layer:{layer_num - 1}")
            self.rpascript.extend(self._layer_overscan.get(layer_num, []))
            self.rpascript.extend(self._layer_actions.get(layer_num, []))

        # Section 4: End of job
        # Inline commands issued after end_job() land just before END_JOB.
        self.rpascript.extend(self._inline_epilogue)
        self.rpascript.append("END_JOB")
        self.rpascript.append("EOF")

        # Expand deferred variables
        finalized = self._expand_deferred(self.rpascript)
        self.rpascript = finalized

        self._stage_complete = True
        if self._inline_used and self._warn_inline:
            logger.warning(
                "GlueScript used inline() while staging this job — inline "
                "commands are for experimentation and workarounds; a "
                "GlueScript method may be needed instead"
            )
        if self._comment_only_used and self._warn_comment_only:
            logger.warning(
                "GlueScript used move_speed/pwm - these "
                "expand to comments only; move speed/pulse width will not change"
            )

    def stage_gluescript(
        self, gluescript: list[str] | None = None, require_complete: bool = True
    ) -> str:
        """Finalize the rpascript or re-stage a gluescript.

        Assembles rpascript from structured storage (see
        ``_assemble_rpascript``): job header first, then all layer
        attributes, then all layer actions with SELECT_LAYER prefix, then
        END_JOB.

        Args:
            gluescript: When provided, resets all state and replays the
                transcript through the command registry (re-staging path).
            require_complete: On the re-staging path, raises when the
                replayed transcript never called end_job(). Pass False to
                tolerate an in-progress job (used when restoring a
                preserved transcript across session teardown, where the
                user may still be editing).

        Returns:
            str: The SHA-256 signature (hex) of the staged gluescript
                transcript. Failures raise RuntimeError instead of
                returning.
        """
        # Re-staging path — skip _job_complete check; gluescript will set it
        if gluescript is not None:
            # Reset everything and replay gluescript through registry
            self._job_header = []
            self._layer_attributes = {}
            self._layer_actions = {}
            self._layer_overscan = {}
            self._job_complete = False
            self._job_declared = False
            self._layer = 0
            self._inline_used = False
            self._comment_only_used = False
            self._inline_prelude = []
            self._inline_epilogue = []
            self._current_imd_power = None
            self._layer_trx = float('inf')
            self._layer_try = float('inf')
            self._layer_blx = -float('inf')
            self._layer_bly = -float('inf')
            self._last_layer_has_content = False
            # Power-range fallbacks — defaults mirror the declare_layer() args.
            self._current_layer_min_power = 8.0
            self._current_layer_max_power = 70.0
            # Per-layer cut speed snapshot — defaults mirror the declare_layer() args.
            self._current_layer_speed = 100.0
            # Frequency change flag — defaults mirror the declare_layer() args.
            self._current_layer_frequency = 20.0
            self._frequency_changed = False
            # Deferred power/speed settings — defaults mirror the
            # declare_layer() args.
            self._pending_min_power = 8.0
            self._pending_max_power = 70.0
            self._pending_warnings = []
            self._speed_dirty = False
            self._power_dirty = True
            self._assembling = True

            try:
                self._replay_lines(gluescript)
                if require_complete and not self._job_complete:
                    raise RuntimeError(
                        "Re-staged gluescript is missing end_job() — job was not completed"
                    )
            finally:
                self._assembling = False

        # Finalization — require end_job() for non-re-staging path
        if gluescript is None and not self._job_complete:
            raise RuntimeError("end_job() must be called before stage_gluescript()")

        self._assemble_rpascript()
        return gluescript_signature(self.gluescript)

    def stage_gluescript_delta(
        self,
        flushed_count: int,
        delta_lines: list[str],
        require_complete: bool = True,
    ) -> str:
        """Replay only the newly appended transcript lines onto staged state.

        Incremental sibling of ``stage_gluescript()``: the server
        transcript already holds the first ``flushed_count`` lines
        (replayed by earlier deltas or a full stage), so only the appended
        suffix is replayed — O(Δ) per flush instead of O(L·N) over the
        whole job. No reset is performed; contiguity with the client's
        transcript is enforced by the ``flushed_count`` guard, which
        raises ``GlueScriptDeltaMismatchError`` when the server length
        differs (the client then falls back to a full
        ``stage_gluescript()`` re-stage).

        Args:
            flushed_count: The number of transcript lines the server
                already holds; must equal ``len(self.gluescript)``.
            delta_lines: The appended transcript lines to replay.
            require_complete: Raises when the replayed suffix never
                reached ``end_job()`` (mirrors the full re-stage path).

        Returns:
            str: The SHA-256 signature (hex) of the staged gluescript
                transcript. Failures raise RuntimeError instead of
                returning.
        """
        # Guard first (Law of Early Exit) — the delta is only contiguous
        # when the server already holds exactly the flushed prefix.
        if len(self.gluescript) != flushed_count:
            raise GlueScriptDeltaMismatchError(
                f"Server gluescript has {len(self.gluescript)} lines but "
                f"flushed_count is {flushed_count} — transcript out of "
                f"sync; full re-stage required"
            )
        # Re-arm the inline warning before the suffix replay: inline() in
        # the delta re-arms it, so the first delta containing inline
        # warns and later deltas do not.
        self._inline_used = False
        # Parallel to the _inline_used re-arm above: comment-only actions
        # warn once per delta over RPC.
        self._comment_only_used = False
        self._assembling = True
        try:
            self._replay_lines(delta_lines)
            if require_complete and not self._job_complete:
                raise RuntimeError(
                    "Re-staged gluescript is missing end_job() — job was not completed"
                )
        finally:
            self._assembling = False

        self._assemble_rpascript()
        return gluescript_signature(self.gluescript)
