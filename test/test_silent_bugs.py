"""Regressions for bugs that produced wrong results without an error."""

import pytest
from nexhdl import *


class Point(Struct):
    x: Logic[8]
    y: Logic[8]


class RegArrayWrite(Module):
    clk: INPUT[Clock]
    i: INPUT[Logic[2]]
    d: INPUT[Logic[8]]
    o: OUTPUT[Array[4, 8]]

    def build(self, io):
        r = Reg[Array[4, 8]]()
        with io.clk.posedge:
            r[io.i] = io.d
        io.o = r


def test_reg_array_write_keeps_other_elements():
    with RegArrayWrite().simulate() as sim:
        for i in range(4):
            sim.io.i = i
            sim.io.d = 10 + i
            sim.tick()
        assert sim.io.o == [10, 11, 12, 13]


class MixedAssign(Module):
    clk: INPUT[Clock]
    d: INPUT[Array[4, 8]]
    o: OUTPUT[Array[4, 8]]

    def build(self, io):
        r = Reg[Array[4, 8]]()
        with io.clk.posedge:
            r.next = io.d
            r[0] = Logic[8](1)
        io.o = r


def test_mixing_next_and_setitem_is_an_error():
    with pytest.raises(RuntimeError, match="Cannot mix"):
        MixedAssign().compile()


class InitSub(Module):
    clk: INPUT[Clock]
    o: OUTPUT[Logic[8]]

    def build(self, io):
        r = Reg[Logic[8]](init=42)
        with io.clk.posedge:
            r.next = r + 1
        io.o = r


class InitTop(Module):
    clk: INPUT[Clock]
    o: OUTPUT[Logic[8]]
    point: OUTPUT[Point]
    array: OUTPUT[Array[2, 8]]

    def build(self, io):
        p = Reg[Point](init=Point(x=5, y=6))
        a = Reg[Array[2, 8]](init=Array[2, 8]([7, 8]))
        with io.clk.posedge:
            p.next = p
            a.next = a
        io.o = InitSub(clk=io.clk).o
        io.point = p
        io.array = a


def test_reg_init_without_reset():
    top = InitTop()
    with top.simulate() as sim:
        sim.step()
        assert sim.io.o == 42
        assert sim.io.point == {'x': 5, 'y': 6}
        assert sim.io.array == [7, 8]
        sim.tick()
        assert sim.io.o == 43
    assert "= 8'h2A" in top.verilog()


class Narrow(Module):
    a: INPUT[Logic[3]]
    o: OUTPUT[Logic[3]]

    def build(self, io):
        io.o = io.a


def test_sim_rejects_out_of_range_values():
    with Narrow().simulate() as sim:
        for bad in (8, 9, -5):
            with pytest.raises(ValueError, match="out of range"):
                sim.io.a = bad
        sim.io.a = -1
        sim.step()
        assert sim.io.o == 7


class Wide(Module):
    a: INPUT[Logic[64]]
    top: OUTPUT[Logic[64]]
    ones: OUTPUT[Logic[64]]
    masked: OUTPUT[Logic[64]]
    wide: OUTPUT[Logic[128]]

    def build(self, io):
        io.top = Logic[64](2**63)
        io.ones = Logic[64](2**64 - 1)
        io.masked = io.a & (2**64 - 2)
        io.wide = Logic[128](2**128 - 1)


def test_large_constants():
    wide = Wide()
    wide.verilog()
    with wide.simulate() as sim:
        sim.io.a = 2**64 - 1
        sim.step()
        assert sim.io.top == 2**63
        assert sim.io.ones == 2**64 - 1
        assert sim.io.masked == 2**64 - 2
        assert sim.io.wide == 2**128 - 1


class TwoMems(Module):
    clk: INPUT[Clock]
    a: INPUT[Logic[2]]
    x: OUTPUT[Logic[8]]
    y: OUTPUT[Logic[8]]

    def build(self, io):
        p = Mem[4, Logic[8]]()
        q = Mem[4, Logic[8]]()
        with io.clk.posedge:
            p.write(io.a, 1)
            q.write(io.a, 2)
        io.x = p[io.a]
        io.y = q[io.a]


class TwoInstances(Module):
    clk: INPUT[Clock]
    a: INPUT[Logic[2]]
    x: OUTPUT[Logic[8]]
    y: OUTPUT[Logic[8]]

    def build(self, io):
        io.x = TwoMems(clk=io.clk, a=io.a).x
        io.y = TwoMems(clk=io.clk, a=io.a).y


def test_memory_names():
    with TwoMems().simulate() as sim:
        assert len(sim.memories.keys()) == 2
    with TwoInstances().simulate() as sim:
        with pytest.raises(KeyError, match="ambiguous"):
            sim.memories['mem']




if __name__ == "__main__":
    test_reg_array_write_keeps_other_elements()
    test_mixing_next_and_setitem_is_an_error()
    test_reg_init_without_reset()
    test_sim_rejects_out_of_range_values()
    test_large_constants()
    test_memory_names()
    