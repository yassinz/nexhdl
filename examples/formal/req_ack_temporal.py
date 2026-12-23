"""
Temporal properties and liveness with fairness assumptions.

Demonstrates: implies, then, delay/within, repeat, followed_by, eventually.

Run with:
    python examples/formal/req_ack_temporal.py
"""

from nexhdl import (
    Module, INPUT, OUTPUT, Logic, Clock, Reset, Reg,
    Assert, Assume, Cover,
)


class HandshakeDelay2(Module):
    """Produces ack exactly two cycles after req."""

    clk: INPUT[Clock]
    rst: INPUT[Reset]
    req: INPUT[Logic[1]]
    ack: OUTPUT[Logic[1]]

    def build(self, io):
        d1 = Reg[1](init=0)
        ack = Reg[1](init=0)

        with io.clk.posedge, io.rst.negedge:
            d1.next = io.req
            ack.next = d1

            # Fixed delay: req |-> ##2 ack
            Assert(io.req.then(ack, gap=2), "ack_after_2")

            # Window delay: req |-> ##[1:3] ack
            Assert(io.req.implies(ack.within(1, 3)), "ack_in_window")

            # Consecutive repetition: req[*2] |-> ##2 ack
            Assert(io.req.repeat(2).then(ack, gap=2), "burst_ack")

            # Sequence concatenation: req ##1 req |-> ##2 ack
            Assert(io.req.followed_by(io.req).implies(ack.delay(2)), "seq_ack")

            # Confirm a 3-cycle burst is reachable
            Cover(io.req.repeat(3), "three_cycle_burst")

        io.ack = ack


class FairArbiter(Module):
    """Low-priority client g1 is always served if high-priority r0 eventually releases."""

    clk: INPUT[Clock]
    rst: INPUT[Reset]
    r0: INPUT[Logic[1]]
    g1: OUTPUT[Logic[1]]

    def build(self, io):
        g1 = ~io.r0
        with io.clk.posedge, io.rst.negedge:
            # Fairness assumption: r0 does not hold the bus forever
            Assume((~io.r0).eventually(), "r0_eventually_releases")
            # Liveness assertion: g1 is eventually granted
            Assert(Logic[1](1).implies(g1.eventually()), "g1_served")
        io.g1 = g1


if __name__ == "__main__":
    print("=== Temporal safety properties ===")
    r1 = HandshakeDelay2().verify(bound=12)
    print(r1)
    assert r1.passed

    print("\n=== Liveness with fairness ===")
    r2 = FairArbiter().verify(bound=10)
    print(r2)
    assert r2.passed
