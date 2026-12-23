"""
Temporal values: Property

A ``Property`` wraps an ``!ltl.sequence`` / ``!ltl.property`` SSA value. Properties are
ordinary ``NexValue`` s, so they get TraceVars naming, can be stored in variables and be
composed freely. A ``Logic[1]`` is promoted to a property automatically wherever one is
expected, and ``Logic[1]`` shares the same fluent methods:

    req.implies(ack.within(1, 8))        #  req |-> ##[1:8] ack
    valid.then(ready)                    #  valid |=> ready
    a.followed_by(b, gap=2)              #  a ##2 b
    a.repeat(3).then(b)                  #  a[*3] |=> b

No operators are overloaded on ``Logic`` (``>>`` and friends already mean something there);
``Property`` itself supports ``&``, ``|`` and ``~``.
"""

import circt
from circt.ir import Type

from .. import _verif_ir as ir
from .base import NexType, NexValue


class PropertyType(NexType):
    """Type of ``!ltl.sequence`` / ``!ltl.property`` values."""

    def __init__(self, kind: str = "property"):
        if kind not in ("sequence", "property"):
            raise ValueError(f"Unknown temporal kind '{kind}'")
        self.kind = kind

    @property
    def type(self) -> circt.ir.Type:
        return Type.parse(f"!ltl.{self.kind}")

    def __call__(self, value=None, **kwargs) -> "Property":
        if value is None:
            raise TypeError("A Property has no default value")
        return Property(value)

    def zero(self):
        raise TypeError("A Property has no zero value")

    def __repr__(self):
        return self.kind.capitalize()


def _operand(x):
    """Lower a Logic[1] / Property / bool / 0-1 int to an i1 or ltl IR value."""
    if isinstance(x, (bool, int)) and x in (0, 1):
        return ir.bool_const(bool(x))
    if isinstance(x, NexValue):
        v = x.value
        if ir.is_property_like(v):
            return v
    raise TypeError(
        f"Expected Logic[1] or a temporal Property, got {x!r}. "
        f"Temporal operators only apply to single-bit signals."
    )


class TemporalMixin:
    """Fluent LTL combinators, shared by ``Logic`` (1-bit) and ``Property``."""

    def _ltl(self):
        return _operand(self)

    def implies(self, consequent) -> "Property":
        """Overlapping implication: ``self |-> consequent``."""
        return Property(ir.implication(self._ltl(), _operand(consequent)))

    def then(self, consequent, gap: int = 1) -> "Property":
        """Non-overlapping implication: ``self |=> consequent`` (``|-> ##gap`` in general)."""
        return Property(ir.implication(self._ltl(), ir.delay(_operand(consequent), gap)))

    def delay(self, lo: int, hi: int = None) -> "Property":
        """``##lo self``, ``##[lo:hi] self``, or ``##[lo:$] self`` with ``hi=...``."""
        return Property(ir.delay(self._ltl(), lo, hi))

    def within(self, lo: int, hi: int) -> "Property":
        """Holds somewhere in the window: ``##[lo:hi] self``."""
        return self.delay(lo, hi)

    def repeat(self, lo: int, hi: int = None) -> "Property":
        """Consecutive repetition ``self[*lo]``, ``self[*lo:hi]``, or ``self[*lo:$]`` with ``hi=...``."""
        return Property(ir.repeat(self._ltl(), lo, hi))

    def followed_by(self, other, gap: int = 1) -> "Property":
        """Sequence ``self ##gap other`` (``gap=0`` fuses on the same cycle)."""
        tail = _operand(other)
        return Property(ir.concat(self._ltl(), ir.delay(tail, gap) if gap else tail))

    def eventually(self) -> "Property":
        """``s_eventually self`` (unbounded: SVA export only, not solver checking)."""
        return Property(ir.eventually(self._ltl()))

    def until(self, cond) -> "Property":
        """``self until cond`` (unbounded: SVA export only, not solver checking)."""
        return Property(ir.until(self._ltl(), _operand(cond)))


class Property(TemporalMixin, NexValue):
    """A sequence or property value (``!ltl.sequence`` / ``!ltl.property``)."""

    def __init__(self, value):
        if isinstance(value, NexValue):
            value = value.value
        if not isinstance(value, circt.ir.Value) or not ir.is_ltl(value):
            raise TypeError(f"Property wraps an ltl value, got {value!r}")
        self._value = value

    @property
    def value(self) -> circt.ir.Value:
        return self._value

    @property
    def is_sequence(self) -> bool:
        return str(self._value.type) == "!ltl.sequence"

    def type_like(self) -> PropertyType:
        return PropertyType("sequence" if self.is_sequence else "property")

    def __and__(self, other):
        return Property(ir.and_(self._value, _operand(other)))

    def __or__(self, other):
        return Property(ir.or_(self._value, _operand(other)))

    def __invert__(self):
        return Property(ir.not_(self._value))

    def __repr__(self):
        return f"<{'Sequence' if self.is_sequence else 'Property'}>"
