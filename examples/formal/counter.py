"""
Formal verification basics: Assert, Assume, Cover, Past, and unbounded proofs.

Run with:
    python examples/formal/counter.py
"""

from nexhdl import (
    Module, INPUT, OUTPUT, Logic, Clock, Reset, Reg, Mux,
    Assert, Assume, Cover, Past,
)


class BoundedCounter(Module):
    """A counter kept within [0, 8] under an environment assumption."""

    clk: INPUT[Clock]
    rst: INPUT[Reset]
    push: INPUT[Logic[1]]
    pop: INPUT[Logic[1]]
    count: OUTPUT[Logic[4]]
    full: OUTPUT[Logic[1]]

    def build(self, io):
        count = Reg[4](init=0)
        full = count == 8
        empty = count == 0

        with io.clk.posedge, io.rst.negedge:
            count.next = Mux[4](
                io.push & ~full,
                count + 1,
                Mux[4](io.pop & ~empty, count - 1, count),
            )

            # Environment contract: do not push when full
            Assume(~(io.push & full), "no_push_when_full")

            # Safety properties (checked for all reachable cycles after reset)
            Assert(count <= 8, "in_range")
            Assert((io.push & ~full & ~io.pop).then(count == Past(count) + 1), "increments_on_push")

            # Reachability check: make sure the counter can actually fill up
            Cover(full, "reaches_full")

        io.count = count
        io.full = full


if __name__ == "__main__":
    dut = BoundedCounter()

    # Synthesis-clean Verilog omits all verification statements by default;
    # pass formal=True to emit SystemVerilog assertions.
    print("=== Formal SystemVerilog ===")
    print(dut.verilog(formal=True))

    print("=== Running formal verification ===")
    result = dut.verify(bound=20)
    print(result)
    assert result.passed
