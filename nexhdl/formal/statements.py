"""
Verification statements: Assert, Assume, Cover, plus HasBeenReset and Past.

They follow the same ambient-context rule as ``Reg``:

    with io.clk.posedge, io.rst.negedge:
        Assert(count <= 8, "no overflow")        # clocked on clk, disabled while in reset

Outside a clock context the statement is immediate (combinational). Properties never take
a clock or reset argument.

Inside a clock *and* reset context a statement is also gated by ``HasBeenReset()`` by default:
before the first reset the registers hold arbitrary values, and a property about reachable
states says nothing about them. Pass ``after_reset=False`` to check from cycle 0 instead.
"""

import re

from .. import _verif_ir as ir
from ..types.base import NexValue
from ..types.logic import Logic
from ..types.clock import Clock, Reset
from ..types.temporal import _operand
from ..core.context import get_current_context


def _clock_i1(clk: Clock):
    return ir.clock_to_i1(clk.value)


def HasBeenReset() -> Logic:
    """1 once the ambient reset has been asserted at least once (``verif.has_been_reset``)."""
    clk, rst = _active_clock(), Reset.get_active()
    if clk is None or rst is None:
        raise RuntimeError("HasBeenReset() needs both a clock and a reset context: "
                           "use it inside 'with io.clk.posedge, io.rst.negedge:'.")
    return Logic(ir.has_been_reset(_clock_i1(clk), rst.value))


def Past(x, n: int = 1, init=None):
    """
    ``x`` delayed by ``n`` clock cycles (the value it had n cycles ago).

    Built from ordinary ``Reg`` s on the ambient clock/reset, so it works in simulation,
    in Verilog and in the solver alike. During reset (and before the first cycle) it
    reads ``init`` (default zero).
    """
    from ..primitives.reg import Reg
    if not isinstance(x, NexValue):
        raise TypeError(f"Past() expects a NexValue, got {type(x).__name__}")
    if n < 1:
        raise ValueError("Past() needs n >= 1")
    if _active_clock() is None:
        raise RuntimeError("Past() needs a clock context: use it inside 'with io.clk.posedge:'.")
    cur = x
    for _ in range(n):
        r = Reg[x.type_like()](init=init)
        r.next = cur
        cur = r
    return cur


def Assert(prop, label=None, *, enable=None, after_reset=True):
    """The property must hold on every (enabled) cycle."""
    _emit("assert", prop, label, enable, after_reset)


def Assume(prop, label=None, *, enable=None, after_reset=True):
    """Constrain the environment: the solver only considers behaviours where this holds."""
    _emit("assume", prop, label, enable, after_reset)


def Cover(prop, label=None, *, enable=None, after_reset=True):
    """Ask the solver to find a behaviour in which the property occurs."""
    _emit("cover", prop, label, enable, after_reset)


# --------------------------------------------------------------------------------------

def _active_clock():
    return Clock.ACTIVE_CLOCKS[-1] if Clock.ACTIVE_CLOCKS else None


def _reset_gate(ctx, clk, rst, after_reset):
    """
    Enable shared by every statement under one clock/reset context.

    Reset.value is active-high (negedge already inverted it) and verif enables are
    active-high too, so "not in reset" is simply ~rst, mirroring SVA's `disable iff (rst)`.
    """
    key = (hash(rst.value), None if clk is None else hash(clk.value), after_reset)
    if key not in ctx.gates:
        gate = ~Logic(rst.value)
        if clk is not None and after_reset:
            gate = gate & HasBeenReset()
        ctx.gates[key] = gate
    return ctx.gates[key]


def _emit(kind, prop, label, enable, after_reset):
    ctx = get_current_context()
    if ctx is None:
        raise RuntimeError(f"{kind.capitalize()}() can only be used inside Module.build().")

    prop_ir = _operand(prop)
    clk, rst = _active_clock(), Reset.get_active()

    gate = None if enable is None else Logic(_operand(enable))
    if rst is not None:
        base = _reset_gate(ctx, clk, rst, after_reset)
        gate = base if gate is None else gate & base

    label = ctx.add_property(kind, re.sub(r"\W", "_", label) if label else None)
    ir.statement(kind, prop_ir, label,
                 enable=None if gate is None else gate.value,
                 clock_i1=None if clk is None else _clock_i1(clk))
