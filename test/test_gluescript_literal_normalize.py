"""Tests for the ``_normalize_literal`` transcript-serialization helper.

The helper converts objects whose ``repr`` is not a Python literal
(e.g. numpy scalars) into plain literals parseable by ``ast.literal_eval``.
"""

import ast
import decimal
import fractions

import numpy as np
import pytest

from ruida_pa.rpascript.gluescript import GlueScript, _normalize_literal


# --------------------------------------------------------------------------- #
# Scalar normalization
# --------------------------------------------------------------------------- #

def test_normalize_float64_to_plain_float():
    v = np.float64(310.0)
    n = _normalize_literal(v)
    assert n == 310.0
    assert type(n) is float
    assert not isinstance(n, np.float64)


def test_normalize_int64_to_plain_int():
    v = np.int64(5)
    n = _normalize_literal(v)
    assert n == 5
    assert type(n) is int
    assert not isinstance(n, np.int64)


def test_normalize_float32_to_plain_float():
    v = np.float32(2.5)
    n = _normalize_literal(v)
    assert n == 2.5
    assert type(n) is float


def test_normalize_uint64_to_plain_int():
    v = np.uint64(7)
    n = _normalize_literal(v)
    assert n == 7
    assert type(n) is int


def test_normalize_decimal_to_float():
    n = _normalize_literal(decimal.Decimal("1.5"))
    assert n == 1.5
    assert type(n) is float


def test_normalize_fraction_to_float():
    n = _normalize_literal(fractions.Fraction(3, 4))
    assert n == 0.75
    assert type(n) is float


# --------------------------------------------------------------------------- #
# Passthrough
# --------------------------------------------------------------------------- #

def test_passthrough_none_bool_str_bytes():
    assert _normalize_literal(None) is None
    assert _normalize_literal(True) is True
    assert _normalize_literal(False) is False
    assert _normalize_literal("abc") == "abc"
    assert _normalize_literal(b"xyz") == b"xyz"


def test_passthrough_plain_int_float():
    assert _normalize_literal(5) == 5
    assert type(_normalize_literal(5)) is int
    assert _normalize_literal(3.5) == 3.5
    assert type(_normalize_literal(3.5)) is float


# --------------------------------------------------------------------------- #
# Containers recurse
# --------------------------------------------------------------------------- #

def test_normalize_nested_list():
    n = _normalize_literal([np.float64(1.0), 2.0])
    assert n == [1.0, 2.0]
    assert all(type(x) is float for x in n)


def test_normalize_nested_tuple():
    n = _normalize_literal((np.int64(3), 4))
    assert n == (3, 4)
    assert all(type(x) is int for x in n)


def test_normalize_nested_dict():
    n = _normalize_literal({"a": np.float64(1.0), "b": np.int64(2)})
    assert n == {"a": 1.0, "b": 2}
    assert type(n["a"]) is float
    assert type(n["b"]) is int


def test_normalize_deeply_nested():
    n = _normalize_literal([[np.float64(1.0)], (np.int64(2),)])
    assert n == [[1.0], (2,)]


# --------------------------------------------------------------------------- #
# Fail-fast
# --------------------------------------------------------------------------- #

def test_non_numeric_raises_value_error():
    with pytest.raises(ValueError, match="cannot be serialized"):
        _normalize_literal(object())


# --------------------------------------------------------------------------- #
# Round-trip invariant: repr is literal_eval-parseable
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("value", [
    np.float64(310.0),
    np.int64(5),
    np.float32(2.5),
    np.uint64(7),
    decimal.Decimal("1.5"),
    fractions.Fraction(3, 4),
    [np.float64(1.0), 2.0],
    (np.int64(3),),
    {"a": np.float64(1.0)},
])
def test_normalized_repr_is_literal_parseable(value):
    n = _normalize_literal(value)
    # Must not raise.
    ast.literal_eval(repr(n))


# --------------------------------------------------------------------------- #
# Integration: the wired `_record` path (Phase 2)
# --------------------------------------------------------------------------- #

def _np_job():
    """Build a completed GlueScript job authored with np.float64 coords."""
    g = GlueScript()
    g.declare_job("NpJob")
    g.declare_layer("Layer", "#000000", speed=200.0)
    g.cut_xy_to(np.float64(310.0), np.float64(195.0))
    g.cut_x_to(np.float64(100.0))
    g.cut_y_to(np.float64(50.0))
    g.move_xy_to(np.float64(10.0), np.float64(20.0))
    g.end_job()
    return g


def test_np_job_transcript_has_no_numpy_reprs():
    g = _np_job()
    bad = [ln for ln in g.gluescript if "np.float64(" in ln or "np.int64(" in ln]
    assert not bad, f"transcript leaked numpy reprs: {bad}"


def test_np_job_cut_line_uses_plain_literals():
    g = _np_job()
    cut_lines = [ln for ln in g.gluescript if ln.startswith("cut_xy_to")]
    assert cut_lines, "no cut_xy_to line found"
    assert "np.float64(" not in cut_lines[0]
    args = cut_lines[0][len("cut_xy_to("):-1]
    vals = ast.literal_eval(f"({args})")
    assert all(type(v) is float for v in vals)


def test_np_job_stage_gluescript_returns_signature():
    g = _np_job()
    sig = g.stage_gluescript()
    assert isinstance(sig, str) and sig


def test_np_job_full_restage_succeeds():
    g = _np_job()
    g.stage_gluescript()
    g2 = GlueScript()
    sig = g2.stage_gluescript(g.gluescript)
    assert isinstance(sig, str) and sig
    assert g2.gluescript == g.gluescript


def test_np_job_delta_restage_succeeds():
    g = _np_job()
    g2 = GlueScript()
    sig = g2.stage_gluescript_delta(0, g.gluescript, require_complete=True)
    assert isinstance(sig, str) and sig