import os
import tempfile
import circt.ir
import pytest
from nexhdl import *


# =====================================================================
# A. VCD Array Layout Mismatch
# =====================================================================

def _parse_vcd_dumpvars(vcd_path: str) -> dict[str, int]:
    """Parse $var and $dumpvars from a VCD file into {full_hier_name: int_val}."""
    scope_stack = []
    abbrev_to_name = {}
    values = {}
    in_dumpvars = False

    with open(vcd_path, "r") as f:
        for raw_line in f:
            line = raw_line.strip()
            if not line:
                continue
            if line.startswith("$scope"):
                parts = line.split()
                scope_stack.append(parts[2])
            elif line.startswith("$upscope"):
                scope_stack.pop()
            elif line.startswith("$var"):
                parts = line.split()
                # $var wire <width> <abbrev> <name> [<msb>:0] $end
                abbrev = parts[3]
                name = parts[4]
                abbrev_to_name[abbrev] = ".".join(scope_stack + [name])
            elif line == "$dumpvars":
                in_dumpvars = True
            elif line == "$end" and in_dumpvars:
                in_dumpvars = False
            elif in_dumpvars:
                if line.startswith("b"):
                    bits, abbrev = line[1:].split()
                    values[abbrev_to_name[abbrev]] = int(bits, 2)
                elif line[0] in ("0", "1"):
                    val = int(line[0])
                    abbrev = line[1:]
                    values[abbrev_to_name[abbrev]] = val
    return values


def test_vcd_array_index_order_and_alignment_stride():
    """VCD should map logical index [0..N-1] and respect aligned element stride (e.g. Logic[24])."""
    class ArrayVCDMod(Module):
        inp8: INPUT[Array[4, Logic[8]]]
        out8: OUTPUT[Array[4, Logic[8]]]
        inp24: INPUT[Array[4, Logic[24]]]
        out24: OUTPUT[Array[4, Logic[24]]]

        def build(self, io):
            io.out8 = io.inp8
            io.out24 = io.inp24

    dut = ArrayVCDMod()
    with tempfile.TemporaryDirectory() as tmpdir:
        vcd_path = os.path.join(tmpdir, "arr.vcd")
        with dut.simulate() as sim:
            sim.io.inp8 = [0x11, 0x22, 0x33, 0x44]
            sim.io.inp24 = [0x112233, 0x445566, 0x778899, 0xAABBCC]
            sim.step()
            with sim.vcd(vcd_path):
                pass

        dump = _parse_vcd_dumpvars(vcd_path)

    for i, expected in enumerate([0x11, 0x22, 0x33, 0x44]):
        assert dump[f"ArrayVCDMod.out8.[{i}]"] == expected
    for i, expected in enumerate([0x112233, 0x445566, 0x778899, 0xAABBCC]):
        assert dump[f"ArrayVCDMod.out24.[{i}]"] == expected


# =====================================================================
# B. Simulator.run() Misses First Clock Edge After tick()
# =====================================================================

def test_simulator_run_after_tick_and_high_clock():
    """run() must not skip the first rising edge when clk is left at 1 by tick() or manual write."""
    class Counter(Module):
        clk: INPUT[Clock]
        rst: INPUT[Reset]
        out: OUTPUT[Logic[32]]

        def build(self, io):
            count = Reg[Logic[32]](init=0)
            with io.clk.posedge, io.rst.negedge:
                count.next = count + 1
            io.out = count

    dut = Counter()
    with dut.simulate() as sim:
        sim.io.rst = 0
        sim.tick()
        sim.io.rst = 1
        sim.tick()  # leaves clk = 1, count = 1
        assert sim.io.out == 1
        sim.run(10)
        assert sim.io.out == 11

    with dut.simulate() as sim:
        sim.io.rst = 0
        sim.step()
        sim.io.rst = 1
        sim.io.clk = 1
        sim.step()  # 0 -> 1 rising edge, clk is now 1 in Arcilator
        assert sim.io.out == 1
        sim.run(5)
        assert sim.io.out == 6


# =====================================================================
# C. Interface / Stream Submodule Wiring Gaps
# =====================================================================

def test_stream_submodule_piping_and_interface_kwarg():
    """Submodules expose InterfaceHandles for >> wiring and accept InterfaceHandles in kwargs."""
    class ProducerMod(Module):
        clk: INPUT[Clock]
        rst: INPUT[Reset]
        out: OUTPUT[Stream[Logic[32]]]

        def build(self, io):
            cnt = Reg[Logic[32]](init=10)
            io.out.push(cnt, enable=1)
            with io.clk.posedge, io.rst.negedge:
                cnt.next = Mux[Logic[32]](io.out.fire, cnt + 1, cnt)

    class ConsumerMod(Module):
        clk: INPUT[Clock]
        rst: INPUT[Reset]
        inp: INPUT[Stream[Logic[32]]]
        received: OUTPUT[Logic[32]]

        def build(self, io):
            reg_val = Reg[Logic[32]](init=0)
            io.inp.pop(enable=1)
            io.received = reg_val
            with io.clk.posedge, io.rst.negedge:
                reg_val.next = Mux[Logic[32]](io.inp.fire, io.inp.data, reg_val)

    class TopPiped(Module):
        clk: INPUT[Clock]
        rst: INPUT[Reset]
        result: OUTPUT[Logic[32]]

        def build(self, io):
            r_wire = Wire[Logic[1]]()
            v_wire = Wire[Logic[1]]()
            d_wire = Wire[Logic[32]]()
            prod = ProducerMod(clk=io.clk, rst=io.rst, out_ready=r_wire)
            cons = ConsumerMod(clk=io.clk, rst=io.rst, inp_valid=v_wire, inp_data=d_wire)
            prod.out >> cons.inp
            io.result = cons.received

    top = TopPiped()
    with top.simulate() as sim:
        sim.io.rst = 0
        sim.tick()
        sim.io.rst = 1
        sim.tick()
        assert sim.io.result == 10
        sim.tick()
        assert sim.io.result == 11

    class TopPassInput(Module):
        clk: INPUT[Clock]
        rst: INPUT[Reset]
        inp: INPUT[Stream[Logic[32]]]
        result: OUTPUT[Logic[32]]

        def build(self, io):
            cons = ConsumerMod(clk=io.clk, rst=io.rst, inp=io.inp)
            io.result = cons.received

    top2 = TopPassInput()
    with top2.simulate() as sim:
        sim.io.rst = 0
        sim.tick()
        sim.io.rst = 1
        sim.io.inp_valid = 1
        sim.io.inp_data = 77
        assert sim.io.inp_ready == 1
        sim.tick()
        assert sim.io.result == 77


def test_stream_connect_rejects_reversed_direction():
    """Reversed >> connections must raise TypeError."""
    class BadPipe(Module):
        inp: INPUT[Stream[Logic[8]]]
        out: OUTPUT[Stream[Logic[8]]]

        def build(self, io):
            io.out >> io.inp

    with pytest.raises(TypeError, match="left side must be a stream source"):
        BadPipe().compile()


# =====================================================================
# D. Logic Hashing, Signed/Unsigned Range Checks, Reverse Operators
# =====================================================================

def test_logic_hashable_in_set_and_dict():
    module = circt.ir.Module.create()
    with circt.ir.InsertionPoint(module.body):
        a = Logic[8](1)
        b = Logic[8](2)
        s = {a, b, a}
        assert len(s) == 2
        d = {a: "first", b: "second"}
        assert d[a] == "first"
        assert d[b] == "second"


def test_negative_integer_range_check_exact():
    """-128 is valid for 8-bit, but -129 and -255 must be rejected."""
    class Pt(Struct):
        x: Logic[8]

    class Un(Union):
        x: Logic[8]

    module = circt.ir.Module.create()
    with circt.ir.InsertionPoint(module.body):
        a = Logic[8](0)
        clk = Clock(Logic[1](0))
        # Valid boundary
        _ = a + (-128)
        _ = Array[1, Logic[8]]([-128])
        _ = Pt(x=-128)
        _ = Un(x=-128)
        r_ok = Reg[Logic[8]](init=0)
        with clk.posedge:
            r_ok.next = -128
        w_ok = Wire[Logic[8]]()
        w_ok.assign = -128

        # Out-of-range negatives (previously -255 slipped through)
        for bad in (-129, -255):
            with pytest.raises(ValueError, match="out of range"):
                _ = a + bad
            with pytest.raises(ValueError, match="out of range"):
                _ = Array[1, Logic[8]]([bad])
            with pytest.raises(ValueError, match="out of range"):
                _ = Pt(x=bad)
            with pytest.raises(ValueError, match="out of range"):
                _ = Un(x=bad)
            r_bad = Reg[Logic[8]](init=0)
            with pytest.raises(ValueError, match="out of range"):
                r_bad.next = bad
            w_bad = Wire[Logic[8]]()
            with pytest.raises(ValueError, match="out of range"):
                w_bad.assign = bad


def test_logic_reverse_operators():
    class RevOps(Module):
        shift: INPUT[Logic[8]]
        denom: INPUT[Logic[8]]
        out_lsh: OUTPUT[Logic[8]]
        out_rsh: OUTPUT[Logic[8]]
        out_fdiv: OUTPUT[Logic[8]]
        out_mod: OUTPUT[Logic[8]]

        def build(self, io):
            io.out_lsh = 1 << io.shift
            io.out_rsh = 64 >> io.shift
            io.out_fdiv = 100 // io.denom
            io.out_mod = 100 % io.denom

    dut = RevOps()
    with dut.simulate() as sim:
        sim.io.shift = 3
        sim.io.denom = 7
        sim.step()
        assert sim.io.out_lsh == 8
        assert sim.io.out_rsh == 8
        assert sim.io.out_fdiv == 14
        assert sim.io.out_mod == 2


# =====================================================================
# E. Top-level module name excluded from nested deduplication
# =====================================================================

def test_nested_module_name_collision_with_toplevel():
    """A nested class with the same name as the top-level must get a unique CIRCT symbol."""
    def make_sub():
        class Foo(Module):
            a: INPUT[Logic[8]]
            out: OUTPUT[Logic[8]]
            def build(self, io):
                io.out = io.a + 1
        return Foo

    SubFoo = make_sub()

    class Foo(Module):
        a: INPUT[Logic[8]]
        out: OUTPUT[Logic[8]]
        def build(self, io):
            io.out = SubFoo(a=io.a).out

    # Must not raise a CIRCT verification error due to duplicate '@Foo' symbol
    Foo().compile()


# =====================================================================
# F. NexType Equality & Array.concat on Nested Arrays
# =====================================================================

def test_nextype_equality_and_nested_array_concat():
    t1 = Array[3, Logic[8]]
    t2 = Array[3, Logic[8]]
    assert t1 == t2
    assert hash(t1) == hash(t2)

    class Pair(Struct):
        a: Logic[8]
        b: Logic[8]

    assert Pair._nex_type == Array[2, Pair]._elem_type

    class NestedConcat(Module):
        a: INPUT[Array[2, Array[3, Logic[8]]]]
        b: INPUT[Array[2, Array[3, Logic[8]]]]
        out: OUTPUT[Array[4, Array[3, Logic[8]]]]

        def build(self, io):
            io.out = Array.concat(io.a, io.b)

    dut = NestedConcat()
    with dut.simulate() as sim:
        sim.io.a = [[1, 2, 3], [4, 5, 6]]
        sim.io.b = [[7, 8, 9], [10, 11, 12]]
        sim.step()
        assert sim.io.out == [[1, 2, 3], [4, 5, 6], [7, 8, 9], [10, 11, 12]]



# =====================================================================
# G. get_storage_layout struct field-order mismatch
# =====================================================================

def test_struct_unaligned_field_layout():
    """get_storage_layout must iterate struct fields in reverse (MSB-first) order,
    matching read_value/write_value, so array stride equals actual field footprint."""
    class Pair24_8(Struct):
        a: Logic[24]  # size=3, align=4 → needs padding when not first
        b: Logic[8]

    class ArrOfStructs(Module):
        inp: INPUT[Array[2, Pair24_8]]
        out: OUTPUT[Array[2, Pair24_8]]
        def build(self, io):
            io.out = io.inp

    with ArrOfStructs().simulate() as sim:
        sim.io.inp = [{'a': 0x123456, 'b': 0x78}, {'a': 0xABCDEF, 'b': 0x11}]
        sim.step()
        result = sim.io.out

    assert result[0] == {'a': 0x123456, 'b': 0x78}
    assert result[1] == {'a': 0xABCDEF, 'b': 0x11}


# =====================================================================
# H. Struct.get_hw_type() dropping inherited fields on non-parameterized subclasses
# =====================================================================

def test_non_parameterized_struct_inheritance_get_hw_type():
    """Non-parameterized Struct subclasses must include inherited fields in get_hw_type()."""
    class BasePoint(Struct):
        x: Logic[32]

    class Point3D(BasePoint):
        y: Logic[32]
        z: Logic[32]

    class Point4D(Point3D):
        w: Logic[16]

    class NarrowXPoint(BasePoint):
        x: Logic[8]
        y: Logic[8]

    class BaseGeneric[W](Struct):
        x: Logic[W]

    class ConcreteFromGeneric(BaseGeneric[16]):
        y: Logic[8]

    class TestStructInherit(Module):
        out: OUTPUT[Point3D]
        out4: OUTPUT[Point4D]
        narrow: OUTPUT[NarrowXPoint]
        from_gen: OUTPUT[ConcreteFromGeneric]

        def build(self, io):
            io.out = Point3D(x=1, y=2, z=3)
            io.out4 = Point4D(x=10, y=20, z=30, w=40)
            io.narrow = NarrowXPoint(x=5, y=6)
            io.from_gen = ConcreteFromGeneric(x=100, y=7)

    TestStructInherit().compile()
    assert Point3D.get_hw_type() == Point3D._nex_type.type
    assert Point4D.get_hw_type() == Point4D._nex_type.type
    assert NarrowXPoint.get_hw_type() == NarrowXPoint._nex_type.type
    assert ConcreteFromGeneric.get_hw_type() == ConcreteFromGeneric._nex_type.type

    with TestStructInherit().simulate() as sim:
        sim.step()
        assert sim.io.out == {'x': 1, 'y': 2, 'z': 3}
        assert sim.io.out4 == {'x': 10, 'y': 20, 'z': 30, 'w': 40}
        assert sim.io.narrow == {'x': 5, 'y': 6}
        assert sim.io.from_gen == {'x': 100, 'y': 7}


if __name__ == "__main__":
    test_vcd_array_index_order_and_alignment_stride()
    test_simulator_run_after_tick_and_high_clock()
    test_stream_submodule_piping_and_interface_kwarg()
    test_stream_connect_rejects_reversed_direction()
    test_logic_hashable_in_set_and_dict()
    test_negative_integer_range_check_exact()
    test_logic_reverse_operators()
    test_nested_module_name_collision_with_toplevel()
    test_nextype_equality_and_nested_array_concat()
    test_struct_unaligned_field_layout()
    test_non_parameterized_struct_inheritance_get_hw_type()


    