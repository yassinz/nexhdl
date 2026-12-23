"""
Thin constructors for CIRCT's ``verif`` and ``ltl`` dialects.

This is the only file that touches ``circt.dialects.verif`` / ``circt.dialects.ltl``.
Everything else in NexHDL goes through these helpers, so a CIRCT upgrade that
renames a builder (or changes an attribute encoding) is a one-file fix.
"""

import circt
from circt.ir import IntegerAttr, IntegerType, Value
from circt.dialects import hw, comb, seq, verif, ltl

POSEDGE, NEGEDGE = 0, 1   # ltl.ClockEdge encoding (the attr builder is not exposed in Python)

_LTL_TYPES = ("!ltl.sequence", "!ltl.property")


# ---------------------------------------------------------------- type predicates

def is_i1(v: Value) -> bool:
    return isinstance(v.type, IntegerType) and IntegerType(v.type).width == 1


def is_ltl(v: Value) -> bool:
    return str(v.type) in _LTL_TYPES


def is_property_like(v: Value) -> bool:
    """True for anything a verif statement can check: i1, !ltl.sequence, !ltl.property."""
    return is_i1(v) or is_ltl(v)


def bool_const(value: bool) -> Value:
    return hw.constant(IntegerAttr.get(IntegerType.get_signless(1), int(value)))


# ---------------------------------------------------------------- clocks

def clock_to_i1(clock: Value) -> Value:
    """verif/ltl clocks are plain i1 signals, NexHDL clocks are !seq.clock."""
    return seq.from_clock(clock)


def edge_attr(edge: int) -> IntegerAttr:
    return IntegerAttr.get(IntegerType.get_signless(32), edge)


# ---------------------------------------------------------------- verif statements

_STATEMENTS = {
    "assert": (verif.assert_, verif.clocked_assert),
    "assume": (verif.assume, verif.clocked_assume),
    "cover":  (verif.cover, verif.clocked_cover),
}


def statement(kind: str, prop: Value, label: str, enable=None, clock_i1=None, edge=POSEDGE):
    """Emit verif.{assert,assume,cover} (or the clocked variant when `clock_i1` is given)."""
    plain, clocked = _STATEMENTS[kind]
    if clock_i1 is None:
        return plain(prop, enable=enable, label=label)
    return clocked(prop, edge_attr(edge), clock_i1, enable=enable, label=label)


def has_been_reset(clock_i1: Value, active_high_reset: Value) -> Value:
    return verif.has_been_reset(clock_i1, active_high_reset, False)


def symbolic_value(ir_type, name=None) -> Value:
    return verif.symbolic_value(ir_type, name=name)


# ---------------------------------------------------------------- ltl

def implication(antecedent, consequent):
    return ltl.implication(antecedent, consequent)


def delay(x, lo: int, hi=None):
    """``##lo x`` (hi is None), ``##[lo:hi] x``, or ``##[lo:$] x`` (hi is ...)."""
    if hi is Ellipsis:
        return ltl.delay(x, lo)
    return ltl.delay(x, lo, length=0 if hi is None else hi - lo)


def concat(*xs):
    return ltl.concat(list(xs))


def repeat(x, lo: int, hi=None):
    """``x[*lo]`` or ``x[*lo:hi]`` (consecutive repetition)."""
    if hi is Ellipsis:
        return ltl.repeat(x, lo)
    return ltl.repeat(x, lo, more=0 if hi is None else hi - lo)


def and_(*xs):
    return ltl.and_(list(xs))


def or_(*xs):
    return ltl.or_(list(xs))


def not_(x):
    return ltl.not_(x)


def eventually(x):
    return ltl.eventually(x)


def until(x, cond):
    return ltl.until(x, cond)
