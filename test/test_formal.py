"""Formal verification: each property is paired with a known verdict."""
import pytest
from nexhdl import (Module, INPUT, OUTPUT, Logic, Clock, Reset, Reg, Mux, Fifo, Stream,
                    Assert, Assume, Cover, Past, HasBeenReset, Symbolic)


def check(module, expected_ok, bound=12, **kw):
    result = module.verify(bound=bound, **kw)
    got = {c.label: c.ok for c in result.checks}
    assert got == {l: (l in expected_ok) for l in got}, str(result)
    return result


class Delay2(Module):
    """ack(t+2) == req(t)"""
    clk: INPUT[Clock]
    rst: INPUT[Reset]
    req: INPUT[Logic[1]]
    o: OUTPUT[Logic[1]]

    def build(self, io):
        d1, ack = Reg[1](init=0), Reg[1](init=0)
        with io.clk.posedge, io.rst.negedge:
            d1.next, ack.next = io.req, d1
            Assert(io.req.then(ack, gap=2), "t_then2")
            Assert(io.req.then(ack, gap=1), "f_then1")
            Assert(io.req.implies(ack.within(1, 3)), "t_window")
            Assert(io.req.implies(ack.within(3, 5)), "f_window")
            Assert(io.req.repeat(2).then(ack, gap=2), "t_rep")
            Assert(io.req.repeat(2).then(ack, gap=3), "f_rep")
            Assert(io.req.followed_by(io.req).implies(ack.delay(2)), "t_seq")
            Assert(io.req.followed_by(io.req).implies(ack.delay(3)), "f_seq")
            Assert(io.req.implies(ack.delay(3)) | io.req.implies(ack.delay(2)), "t_or")
            Cover(io.req.repeat(3), "t_cover")
            Cover(io.req & ack & ~ack, "f_cover")
        io.o = ack


def test_temporal_operators():
    check(Delay2(), {"t_then2", "t_window", "t_rep", "t_seq", "t_or", "t_cover"})


class Counter(Module):
    clk: INPUT[Clock]
    rst: INPUT[Reset]
    push: INPUT[Logic[1]]
    pop: INPUT[Logic[1]]
    full: OUTPUT[Logic[1]]

    def build(self, io):
        count = Reg[4](init=0)
        full, empty = count == 8, count == 0
        with io.clk.posedge, io.rst.negedge:
            count.next = Mux[4](io.push & ~full, count + 1, Mux[4](io.pop & ~empty, count - 1, count))
            Assume(~(io.push & full), "env")
            Assert(count <= 8, "t_bound")
            Assert((io.push & ~full & ~io.pop).then(count == Past(count) + 1), "t_inc")
            Assert((io.push & ~full & ~io.pop).implies(Past(count) != 8), "f_past")
            Cover(full, "t_full")
            Cover(full & empty, "f_both")
        io.full = full


def test_counter_and_induction():
    r = check(Counter(), {"t_bound", "t_inc", "t_full"}, bound=20)
    assert r["t_bound"].status == "proved" and r["f_past"].trace


class Sym(Module):
    clk: INPUT[Clock]
    rst: INPUT[Reset]
    o: OUTPUT[Logic[4]]

    def build(self, io):
        c, k = Reg[4](init=0), Symbolic[Logic[4]]()
        with io.clk.posedge, io.rst.negedge:
            c.next = c + 1
            Assert(c != k, "f_hit")
            Assert((k == 5).implies((k == 5).delay(1)), "t_constant")   # fails if k varies per cycle
            Assert(HasBeenReset(), "t_hbr")
        io.o = c


def test_symbolic_is_constant():
    check(Sym(), {"t_constant", "t_hbr"}, bound=18)


def test_verilog_modes_and_simulation():
    f = Counter()
    assert "assert" not in f.verilog()
    assert "assert property" in f.verilog(formal=True)
    assert "cover property" in f.verilog(formal=True)
    f.simulate()


def test_liveness_and_sva():
    class Live(Module):
        clk: INPUT[Clock]
        rst: INPUT[Reset]
        a: INPUT[Logic[1]]
        o: OUTPUT[Logic[1]]

        def build(self, io):
            with io.clk.posedge, io.rst.negedge:
                Assert(io.a.implies(io.a.eventually()), "live")
            io.o = io.a

    assert "s_eventually" in Live().verilog(formal=True)
    assert Live().verify(bound=8)["live"].status == "proved"   # a |-> eventually a


def test_duplicate_label():
    class Dup(Module):
        clk: INPUT[Clock]
        a: INPUT[Logic[1]]
        o: OUTPUT[Logic[1]]

        def build(self, io):
            with io.clk.posedge:
                Assert(io.a, "x")
                Assert(io.a, "x")
            io.o = io.a

    with pytest.raises(ValueError, match="Duplicate"):
        Dup().mlir()


def _pipe(upstream_assumed):
    class Pipe(Module):
        clk: INPUT[Clock]
        rst: INPUT[Reset]
        inp: INPUT[Stream[Logic[4]]]
        out: OUTPUT[Stream[Logic[4]]]

        def build(self, io):
            io.out.valid, io.out.data, io.inp.ready = io.inp.valid, io.inp.data, io.out.ready
            with io.clk.posedge, io.rst.negedge:
                if upstream_assumed:
                    io.inp.assume_protocol()
                io.out.assert_protocol()
    return Pipe()


def test_stream_protocol():
    assert _pipe(True).verify(bound=8).passed
    assert not _pipe(False).verify(bound=8).passed


def test_fifo_primitive_verilog_is_clean():
    class F(Module):
        clk: INPUT[Clock]
        rst: INPUT[Reset]
        d: INPUT[Logic[8]]
        we: INPUT[Logic[1]]
        re: INPUT[Logic[1]]
        q: OUTPUT[Logic[8]]

        def build(self, io):
            f = Fifo[4, Logic[8]]()
            with io.clk.posedge, io.rst.negedge:
                f.push(io.d, io.we)
                io.q = f.pop(io.re)

    assert "unknown MLIR" not in F().verilog()


class FifoOrder(Module):
    """A value marked on the way in comes out of the FIFO unchanged (one element in flight)."""
    clk: INPUT[Clock]
    rst: INPUT[Reset]
    d: INPUT[Logic[4]]
    go: INPUT[Logic[1]]
    q: OUTPUT[Logic[4]]

    def build(self, io):
        fifo = Fifo[4, Logic[4]]()
        phase, saved = Reg[2](init=0), Reg[4](init=0)
        push, pop = (phase == 0) & io.go, phase == 2
        with io.clk.posedge, io.rst.negedge:
            fifo.push(io.d, push)
            io.q = fifo.pop(pop)
            phase.next = Mux[2](push, Logic[2](1), Mux[2](phase != 0, phase + 1, phase))
            saved.next = Mux[4](push, io.d, saved)
            Assert((phase == 3).implies(io.q == saved), "t_data")
            Assert((phase == 3).implies(io.q != saved), "f_data")
            Cover(phase == 3, "t_reached")


def test_fifo_data():
    check(FifoOrder(), {"t_data", "t_reached"}, bound=10, prove=False)


class Starve(Module):
    clk: INPUT[Clock]
    rst: INPUT[Reset]
    r0: INPUT[Logic[1]]
    r1: INPUT[Logic[1]]
    g1: OUTPUT[Logic[1]]

    def build(self, io):
        g1 = io.r1 & ~io.r0                      # fixed priority
        with io.clk.posedge, io.rst.negedge:
            Assume(io.r1.eventually(), "r1_keeps_asking")
            Assert(io.r1.implies(g1.eventually()), "f_starves")
        io.g1 = g1


class FairPriority(Module):
    clk: INPUT[Clock]
    rst: INPUT[Reset]
    r0: INPUT[Logic[1]]
    g1: OUTPUT[Logic[1]]

    def build(self, io):
        g1 = ~io.r0
        with io.clk.posedge, io.rst.negedge:
            Assume((~io.r0).eventually(), "r0_releases")
            Assert(Logic[1](1).implies(g1.eventually()), "t_served")
        io.g1 = g1


def test_liveness_and_fairness():
    r = Starve().verify(bound=10)
    assert r["f_starves"].status == "falsified" and r["f_starves"].loop_start is not None
    assert FairPriority().verify(bound=10)["t_served"].status == "proved"


def test_equivalence():
    from nexhdl.formal import equivalent

    def make(step, extra):
        class C(Module):
            clk: INPUT[Clock]
            rst: INPUT[Reset]
            en: INPUT[Logic[1]]
            o: OUTPUT[Logic[4]]

            def build(self, io):
                r = Reg[4](init=0)
                with io.clk.posedge, io.rst.negedge:
                    r.next = Mux[4](io.en, r, r + step + extra - extra)
                io.o = r
        return C()

    assert equivalent(make(1, 0), make(1, 5), bound=10, reset="rst").passed
    assert not equivalent(make(1, 0), make(2, 0), bound=10, reset="rst").passed


def test_unsatisfiable_assumptions_and_dead_assertions():
    from nexhdl.formal.verify import AssumptionError

    def make(*envs):
        class M(Module):
            clk: INPUT[Clock]
            a: INPUT[Logic[1]]
            o: OUTPUT[Logic[1]]

            def build(self, io):
                with io.clk.posedge:
                    for i, env in enumerate(envs):
                        Assume(env(io.a), f"env{i}")
                    Assert(Logic[1](0), "bogus", enable=io.a & ~io.a)
                io.o = io.a
        return M()

    assert make().verify(bound=4)["bogus"].status == "vacuous"
    with pytest.raises(AssumptionError):
        make(lambda a: a, lambda a: ~a).verify(bound=4)


def test_proven_invariants_are_reused():
    class Wrap(Module):
        clk: INPUT[Clock]
        rst: INPUT[Reset]
        o: OUTPUT[Logic[16]]

        def build(self, io):
            c = Reg[16](init=0)
            with io.clk.posedge, io.rst.negedge:
                c.next = Mux[16](c == 999, Logic[16](0), c + 1)
                Assert(c != 2000, "needs_lemma")
                Assert(c < 1000, "range")
            io.o = c

    r = Wrap().verify(bound=5, timeout=10)
    assert r.passed, str(r)


if __name__ == "__main__":
    test_temporal_operators()
    test_counter_and_induction()
    test_symbolic_is_constant()
    test_verilog_modes_and_simulation()
    test_liveness_and_sva()
    test_duplicate_label()
    test_stream_protocol()
    test_fifo_primitive_verilog_is_clean()
    test_fifo_data()
    test_liveness_and_fairness()
    test_equivalence()
    test_unsatisfiable_assumptions_and_dead_assertions()
    test_proven_invariants_are_reused()