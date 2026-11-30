"""
Tests for HWModule.instance preserving Union and Struct types on submodule outputs.
Previously, Union outputs were wrapped as Logic[N] and Struct outputs as anonymous
DynamicStruct, losing field accessors and custom methods.
"""

import pytest
from nexhdl import *


class MyUnion(Union):
    byte: Logic[8]
    word: Logic[16]


class Point(Struct):
    x: Logic[16]
    y: Logic[16]

    def sum_xy(self):
        return self.x + self.y


class Sub(Module):
    u_in:  INPUT[MyUnion]
    p_in:  INPUT[Point]
    u_out: OUTPUT[MyUnion]
    p_out: OUTPUT[Point]

    def build(self, io):
        io.u_out = io.u_in
        io.p_out = io.p_in


# ── Union ──────────────────────────────────────────────────────────────────────

def test_union_submodule_output_preserves_type():
    """s.u_out must be a MyUnion instance, not a plain Logic."""
    class Top(Module):
        out: OUTPUT[Logic[8]]

        def build(self, io):
            s = Sub(u_in=MyUnion(byte=0x42), p_in=Point(x=Logic[16](0), y=Logic[16](0)))
            assert isinstance(s.u_out, MyUnion), (
                f"Expected MyUnion, got {type(s.u_out).__name__}"
            )
            io.out = s.u_out.byte

    with Top().simulate() as sim:
        sim.step()
        assert sim.io.out == 0x42


def test_union_submodule_output_field_access():
    """Both .byte and .word fields must be accessible on a submodule Union output."""
    class Top(Module):
        out_byte: OUTPUT[Logic[8]]
        out_word: OUTPUT[Logic[16]]

        def build(self, io):
            s = Sub(u_in=MyUnion(byte=0xAB), p_in=Point(x=Logic[16](0), y=Logic[16](0)))
            io.out_byte = s.u_out.byte
            io.out_word = s.u_out.word

    with Top().simulate() as sim:
        sim.step()
        assert sim.io.out_byte == 0xAB
        assert sim.io.out_word == 0xAB  # zero-extended


# ── Struct ─────────────────────────────────────────────────────────────────────

def test_struct_submodule_output_preserves_type():
    """s.p_out must be a Point instance, not an anonymous DynamicStruct."""
    class Top(Module):
        out: OUTPUT[Logic[16]]

        def build(self, io):
            s = Sub(u_in=MyUnion(byte=0), p_in=Point(x=Logic[16](3), y=Logic[16](4)))
            assert isinstance(s.p_out, Point), (
                f"Expected Point, got {type(s.p_out).__name__}"
            )
            io.out = s.p_out.x

    with Top().simulate() as sim:
        sim.step()
        assert sim.io.out == 3


def test_struct_submodule_output_custom_method():
    """Custom methods on Struct (sum_xy) must work on submodule outputs."""
    class Top(Module):
        out: OUTPUT[Logic[16]]

        def build(self, io):
            s = Sub(u_in=MyUnion(byte=0), p_in=Point(x=Logic[16](10), y=Logic[16](20)))
            io.out = s.p_out.sum_xy()

    with Top().simulate() as sim:
        sim.step()
        assert sim.io.out == 30


def test_struct_submodule_output_field_access():
    """Both .x and .y fields must be accessible on a submodule Struct output."""
    class Top(Module):
        out_x: OUTPUT[Logic[16]]
        out_y: OUTPUT[Logic[16]]

        def build(self, io):
            s = Sub(u_in=MyUnion(byte=0), p_in=Point(x=Logic[16](7), y=Logic[16](13)))
            io.out_x = s.p_out.x
            io.out_y = s.p_out.y

    with Top().simulate() as sim:
        sim.step()
        assert sim.io.out_x == 7
        assert sim.io.out_y == 13


# ── Parameterized ──────────────────────────────────────────────────────────────

class PPoint[W: int](Struct):
    x: Logic[W]
    y: Logic[W]

    def doubled_x(self):
        return self.x + self.x


class PSub[W: int](Module):
    p_in:  INPUT[PPoint[W]]
    p_out: OUTPUT[PPoint[W]]

    def build(self, io):
        io.p_out = io.p_in


def test_parameterized_struct_submodule_output_preserves_type():
    """Parameterized Struct outputs must preserve the concrete resolved class."""
    class Top(Module):
        out: OUTPUT[Logic[8]]

        def build(self, io):
            s = PSub[8](p_in=PPoint[8](x=Logic[8](5), y=Logic[8](6)))
            # PPoint[8] creates a new class each call, so check via issubclass + base
            assert issubclass(type(s.p_out), PPoint), (
                f"Expected PPoint subclass, got {type(s.p_out).__name__}"
            )
            assert hasattr(s.p_out, 'doubled_x'), "Custom method 'doubled_x' missing"
            io.out = s.p_out.doubled_x()

    with Top().simulate() as sim:
        sim.step()
        assert sim.io.out == 10


if __name__ == "__main__":
    test_union_submodule_output_preserves_type()
    test_union_submodule_output_field_access()
    test_struct_submodule_output_preserves_type()
    test_struct_submodule_output_custom_method()
    test_struct_submodule_output_field_access()
    test_parameterized_struct_submodule_output_preserves_type()
    print("All tests passed.")
