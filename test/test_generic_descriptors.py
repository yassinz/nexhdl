"""
Tests for generic Module/Struct descriptor specialization and inherited Struct fields.

Covers two bugs:
1. @staticmethod / @classmethod / @property inside a generic class were not
   specialized, leaving TypeVar free-variables unbound at call time.
2. Inherited fields from a generic Struct base were not resolved when the
   subclass was concretely parameterized.
"""

import pytest
from nexhdl import Module, INPUT, OUTPUT, Logic, Struct


# ---------------------------------------------------------------------------
# Bug 1 – descriptors in generic Module
# ---------------------------------------------------------------------------

class MaskMod[W](Module):
    a: INPUT[Logic[W]]
    out: OUTPUT[Logic[W]]

    @staticmethod
    def mask():
        return Logic[W](-1)

    @classmethod
    def width(cls):
        return W

    def build(self, io):
        io.out = io.a & self.mask()


def test_staticmethod_specialized():
    m = MaskMod[8]()
    assert MaskMod[8].mask().value is not None


def test_classmethod_specialized():
    assert MaskMod[8].width() == 8
    assert MaskMod[16].width() == 16


def test_module_with_staticmethod_compiles():
    MaskMod[8]().compile()


# ---------------------------------------------------------------------------
# Bug 2 – inherited fields in generic Struct
# ---------------------------------------------------------------------------

class Base[W](Struct):
    x: Logic[W]


class Derived[W](Base[W]):
    y: Logic[W]


def test_derived_struct_has_both_fields():
    hw_type = Derived[8].get_hw_type()
    import circt.dialects.hw as hw_mod
    fields = dict(hw_mod.StructType(hw_type).get_fields())
    assert set(fields) == {'x', 'y'}


def test_derived_struct_field_widths():
    from nexhdl.types.logic import LogicType
    from nexhdl.types.struct import _collect_annotations
    anns = _collect_annotations(Derived[8])
    assert all(isinstance(t, LogicType) and t.bit_width == 8 for t in anns.values())


def test_derived_struct_instantiation():
    import circt.ir

    module = circt.ir.Module.create()
    with circt.ir.InsertionPoint(module.body):
        d = Derived[8](x=Logic[8](1), y=Logic[8](2))
        assert d.x.value is not None
        assert d.y.value is not None




if __name__ == '__main__':
    test_staticmethod_specialized()
    test_classmethod_specialized()
    test_module_with_staticmethod_compiles()
    test_derived_struct_has_both_fields()
    test_derived_struct_field_widths()
    test_derived_struct_instantiation()