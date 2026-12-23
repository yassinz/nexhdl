"""
Cross-checks of the formal engine against independent implementations.

1. The IR -> solver translation against the Arc simulator, on random input traces.
2. The temporal monitors against a brute-force evaluator of the sequence semantics,
   on random properties and random traces.
"""
import random

import pytest

z3 = pytest.importorskip("z3")

from nexhdl import (Module, INPUT, OUTPUT, Logic, Array, Struct, Clock, Reset, Reg, Mux,
                    Mem, Assert)
from nexhdl.formal.design import Translator, lower
from nexhdl.formal.verify import Unrolling, build


# ------------------------------------------------------------------ 1. translation vs simulator

class Pair(Struct):
    hi: Logic[4]
    lo: Logic[4]


class Alu(Module):
    a: INPUT[Logic[8]]
    b: INPUT[Logic[8]]
    add: OUTPUT[Logic[8]]
    sub: OUTPUT[Logic[8]]
    mul: OUTPUT[Logic[8]]
    bits: OUTPUT[Logic[8]]
    shl: OUTPUT[Logic[8]]
    shr: OUTPUT[Logic[8]]
    sar: OUTPUT[Logic[8]]
    cmpu: OUTPUT[Logic[4]]
    cmps: OUTPUT[Logic[4]]
    misc: OUTPUT[Logic[16]]

    def build(self, io):
        a, b = io.a, io.b
        io.add, io.sub, io.mul = a + b, a - b, a * b
        io.bits = (a & b) ^ (a | ~b)
        n = b & 7
        io.shl, io.shr, io.sar = a << n, a >> n, a.si >> n
        io.cmpu = (a < b) @ (a <= b) @ (a == b) @ (a != b)
        io.cmps = (a.si < b) @ (a.si <= b) @ (a.si > b) @ (a.si >= b)
        io.misc = a[0:4].sext(8) @ a[2:6].replicate(2)


class Aggregates(Module):
    d: INPUT[Logic[8]]
    i: INPUT[Logic[2]]
    o: OUTPUT[Logic[8]]
    p: OUTPUT[Logic[8]]

    def build(self, io):
        arr = Array[4, Logic[8]]([io.d, io.d + 1, io.d + 2, io.d + 3])
        io.o = arr[io.i]
        s = Pair(hi=io.d[0:4], lo=io.d[4:8])
        io.p = s.lo @ s.hi


class Stage(Module):
    clk: INPUT[Clock]
    rst: INPUT[Reset]
    d: INPUT[Logic[8]]
    q: OUTPUT[Logic[8]]

    def build(self, io):
        r = Reg[8](init=3)
        with io.clk.posedge, io.rst.negedge:
            r.next = r + io.d
        io.q = r


class Sequential(Module):
    clk: INPUT[Clock]
    rst: INPUT[Reset]
    d: INPUT[Logic[8]]
    we: INPUT[Logic[1]]
    q: OUTPUT[Logic[8]]
    r: OUTPUT[Logic[8]]

    def build(self, io):
        a = Stage(clk=io.clk, rst=io.rst, d=io.d)
        b = Stage(clk=io.clk, rst=io.rst, d=a.q)
        mem = Mem[4, Logic[8]]()
        with io.clk.posedge, io.rst.negedge:
            mem.write(io.d[0:2], io.d, io.we)
            io.r = mem.read(io.d[2:4])
        io.q = b.q


def _co_simulate(cls, cycles=40, seed=0):
    rng = random.Random(seed)
    dut = cls()
    tr = Translator(lower(dut), dut.name)
    ts = tr.ts
    ticks = [(d.tick, z3.BoolVal(True)) for d in tr.domains.values()]
    for s in ts.states:
        s.next = z3.substitute(s.next, *ticks) if ticks else s.next
        if isinstance(s.var.sort(), z3.ArraySortRef):          # the simulator zeroes memories
            s.init = z3.K(s.var.sort().domain(), z3.BitVecVal(0, s.var.sort().range().size()))
        elif s.init is None:
            s.init = z3.BoolVal(False) if z3.is_bool(s.var) else z3.BitVecVal(0, s.var.size())
    u = Unrolling(ts, [], from_init=True)
    u.ticks = []
    inputs = [(n, c) for n, c in ts.inputs if n is not None]
    with cls().simulate() as sim:
        expected = []
        for k in range(cycles):
            values = {n: rng.getrandbits(c.size()) for n, c in inputs}
            if "rst" in values:
                values["rst"] = 0 if k == 0 or rng.random() < 0.08 else 1
            for n, v in values.items():
                setattr(sim.io, n, v)
            if tr.domains:
                sim.io.clk = 0
            sim.step()
            expected.append({n: int(getattr(sim.io, n)) for n, _ in ts.outputs})
            if tr.domains:
                sim.io.clk = 1
                sim.step()
            u.extend()
            for n, c in inputs:
                u.solver.add(u.at(k, c) == values[n])
    assert u.solver.check() == z3.sat
    model = u.solver.model()
    for k, row in enumerate(expected):
        got = {n: model.eval(u.at(k, e), model_completion=True).as_long() for n, e in ts.outputs}
        assert got == row, f"step {k}"


@pytest.mark.parametrize("cls", [Alu, Aggregates, Sequential])
def test_translation_matches_simulator(cls):
    for seed in range(4):
        _co_simulate(cls, seed=seed)


# ------------------------------------------------------------------ 2. monitors vs brute force

NAMES = "abc"


def rand_seq(rng, depth):
    kind = rng.choice(["atom", "delay", "concat", "repeat", "or"] if depth else ["atom"])
    if kind == "atom":
        return ("atom", rng.choice(NAMES), rng.random() < 0.25)
    if kind == "delay":
        lo = rng.randint(0, 2)
        return ("delay", rand_seq(rng, depth - 1), lo, rng.choice([lo, lo + 1, lo + 2, None]))
    if kind == "concat":
        return ("concat", rand_seq(rng, depth - 1), rand_seq(rng, depth - 1), rng.randint(0, 2))
    if kind == "repeat":
        lo = rng.randint(1, 2)
        return ("repeat", rand_seq(rng, depth - 1), lo, rng.choice([lo, lo + 1, None]))
    return ("or", rand_seq(rng, depth - 1), rand_seq(rng, depth - 1))


def to_hw(p, io):
    k = p[0]
    if k == "atom":
        v = getattr(io, p[1])
        return ~v if p[2] else v
    if k == "delay":
        return to_hw(p[1], io).delay(p[2], ... if p[3] is None else p[3])
    if k == "concat":
        return to_hw(p[1], io).followed_by(to_hw(p[2], io), gap=p[3])
    if k == "repeat":
        return to_hw(p[1], io).repeat(p[2], ... if p[3] is None else p[3])
    from nexhdl.types.temporal import Property
    left, right = to_hw(p[1], io), to_hw(p[2], io)
    if isinstance(left, Property):
        return left | right
    if isinstance(right, Property):
        return right | left
    return left | right


def ends(p, t, s, n):
    """End cycles of matches of `p` started at `s`. Cycles >= len(t) are unknown (match anything)."""
    if s >= n:
        return set()
    k = p[0]
    if k == "atom":
        ok = s >= len(t) or t[s][p[1]] != p[2]
        return {s} if ok else set()
    if k == "delay":
        hi = n if p[3] is None else p[3]
        return {e for d in range(p[2], hi + 1) for e in ends(p[1], t, s + d, n)}
    if k == "concat":
        return {e2 for e1 in ends(p[1], t, s, n) for e2 in ends(p[2], t, e1 + p[3], n)}
    if k == "or":
        return ends(p[1], t, s, n) | ends(p[2], t, s, n)
    lo, hi = p[2], n if p[3] is None else p[3]
    out, frontier = set(), ends(p[1], t, s, n)
    for count in range(1, hi + 1):
        if count >= lo:
            out |= frontier
        frontier = {e2 for e1 in frontier for e2 in ends(p[1], t, e1 + 1, n)}
        if not frontier:
            break
    return out


def seq_fails(p, trace, s):
    """Is there a prefix of the trace after which `p`, started at s, can no longer match?"""
    horizon = len(trace) + 12
    for t in range(s, len(trace)):
        if not ends(p, trace[:t + 1], s, horizon):
            return True
    return False


def oracle(prop, trace):
    kind, ante, cons = prop
    for s in range(len(trace)):
        if kind == "seq":
            if seq_fails(cons, trace, s):
                return True
        else:
            for e in ends(ante, trace, s, len(trace)):
                if seq_fails(cons, trace, e):
                    return True
    return False


def monitor_fails(prop, traces):
    """Build one module holding the property, then ask about each concrete trace."""
    kind, ante, cons = prop

    class P(Module):
        clk: INPUT[Clock]
        a: INPUT[Logic[1]]
        b: INPUT[Logic[1]]
        c: INPUT[Logic[1]]
        o: OUTPUT[Logic[1]]

        def build(self, io):
            with io.clk.posedge:
                rhs = to_hw(cons, io)
                Assert(rhs if kind == "seq" else to_hw(ante, io).implies(rhs), "p")
            io.o = io.a

    tr, targets = build(P())
    ticks = [(d.tick, z3.BoolVal(True)) for d in tr.domains.values()]
    for s in tr.ts.states:
        s.next = z3.substitute(s.next, *ticks)
    bad = z3.substitute(targets[0]["bad"], *ticks)
    u = Unrolling(tr.ts, [], from_init=True)
    u.ticks = []
    for _ in range(len(traces[0])):
        u.extend()
    u.solver.add(z3.Or(*[u.at(k, bad) for k in range(len(traces[0]))]))
    inputs = dict((n, c) for n, c in tr.ts.inputs if n is not None)
    out = []
    for trace in traces:
        fixed = [u.at(k, inputs[n]) == int(row[n]) for k, row in enumerate(trace) for n in NAMES]
        r = u.solver.check(*fixed)
        assert r != z3.unknown
        out.append(r == z3.sat)
    return out


@pytest.mark.parametrize("seed", range(150))
def test_monitor_matches_brute_force(seed):
    rng = random.Random(seed)
    kind = rng.choice(["seq", "impl", "impl"])
    prop = (kind, rand_seq(rng, 2), rand_seq(rng, 2))
    traces = [[{n: rng.random() < rng.choice([0.5, 0.8]) for n in NAMES} for _ in range(7)]
              for _ in range(30)]
    expected = [oracle(prop, t) for t in traces]
    assert monitor_fails(prop, traces) == expected, prop
