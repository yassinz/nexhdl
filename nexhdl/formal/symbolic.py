"""
Symbolic[T]() - an arbitrary but fixed value (``verif.symbolic_value``).

Same factory shape as ``Wire[T]()`` / ``Reg[T]()``; it returns a real T, so all of T's
operators and fields work. Lets a property quantify over *every* value without enumerating:

    addr = Symbolic[Logic[4]]()
    with io.clk.posedge, io.rst.negedge:
        Assert(mem[addr] == shadow[addr])
"""

from .. import _verif_ir as ir
from ..types.base import to_nex_type


class SymbolicType:
    def __init__(self, data_type):
        self._data_type = to_nex_type(data_type)

    @property
    def data_type(self):
        return self._data_type

    def __call__(self, name=None):
        value = self._data_type(ir.symbolic_value(self._data_type.type, name=name))
        if name:
            value.set_name(name)
        return value

    def __repr__(self):
        return f"Symbolic[{self._data_type}]"


class Symbolic:
    """**Symbolic factory: Symbolic[T]()**"""

    def __init__(self):
        raise TypeError("Symbolic is not instantiable. Use Symbolic[T]() instead.")

    def __class_getitem__(cls, data_type) -> SymbolicType:
        return SymbolicType(data_type)
