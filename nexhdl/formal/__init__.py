"""
Formal verification: assertions, assumptions, cover points, temporal properties.

    from nexhdl.formal import Assert, Assume, Cover, Past, HasBeenReset, Symbolic

    Module().verify(bound=20)
"""

from .statements import Assert, Assume, Cover, HasBeenReset, Past
from .symbolic import Symbolic
from ..types.temporal import Property



def equivalent(a, b, bound=20, **kwargs):
    """Sequential equivalence check of two modules; see nexhdl.formal.verify.equivalent."""
    from .verify import equivalent as run       # imported late: needs z3
    return run(a, b, bound, **kwargs)


__all__ = ['equivalent', 'Assert', 'Assume', 'Cover', 'HasBeenReset', 'Past', 'Symbolic', 'Property']
