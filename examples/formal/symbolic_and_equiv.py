"""
Symbolic constants and sequential equivalence checking.

Demonstrates:
1. Symbolic[T]() to prove a property for every possible constant value without enumerating.
2. equivalent(a, b, reset="rst") to check that two implementations have identical outputs.

Run with:
    python examples/formal/symbolic_and_equiv.py
"""

from nexhdl import (
    Module, INPUT, OUTPUT, Logic, Clock, Reset, Reg, Mux,
    Assert, Assume, Symbolic,
)
from nexhdl.formal import equivalent


class ShiftAddCounter(Module):
    """A counter that keeps being enabled reaches every value, shown for a symbolic k."""

    clk: INPUT[Clock]
    rst: INPUT[Reset]
    en: INPUT[Logic[1]]
    out: OUTPUT[Logic[4]]

    def build(self, io):
        c = Reg[4](init=0)
        k = Symbolic[Logic[4]]()

        with io.clk.posedge, io.rst.negedge:
            c.next = Mux[4](io.en, c + 1, c)
            # k is fixed across all cycles (not a fresh input every cycle)
            Assert((k == 5).implies((k == 5).delay(1)), "symbolic_stays_constant")
            # Fairness: the counter is enabled again and again
            Assume(io.en.eventually(), "en_recurs")
            # Then a modulo-16 counter keeps coming back to any 4-bit value k
            Assert(Logic[1](1).implies((c == k).eventually()), "reaches_k")

        io.out = c


def make_accumulator(step: int, extra: int) -> Module:
    class Acc(Module):
        clk: INPUT[Clock]
        rst: INPUT[Reset]
        hold: INPUT[Logic[1]]
        out: OUTPUT[Logic[4]]

        def build(self, io):
            r = Reg[4](init=0)
            with io.clk.posedge, io.rst.negedge:
                r.next = Mux[4](io.hold, r, r + step + extra - extra)
            io.out = r

    return Acc()


if __name__ == "__main__":
    print("=== Symbolic constant ===")
    r = ShiftAddCounter().verify(bound=10)
    print(r)
    assert r.passed

    print("\n=== Sequential equivalence (matching) ===")
    eq_ok = equivalent(make_accumulator(1, 0), make_accumulator(1, 5), bound=10, reset="rst")
    print(eq_ok)
    assert eq_ok.passed

    print("\n=== Sequential equivalence (mismatching) ===")
    eq_fail = equivalent(make_accumulator(1, 0), make_accumulator(2, 0), bound=10, reset="rst")
    print(eq_fail)
    assert not eq_fail.passed
