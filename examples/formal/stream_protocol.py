"""
Stream valid/ready protocol verification with assume_protocol / assert_protocol.

Shows that a pass-through stage obeys valid/ready only when its upstream does,
and writes a counterexample VCD when the upstream assumption is omitted.

Run with:
    python examples/formal/stream_protocol.py
"""

from nexhdl import Module, INPUT, OUTPUT, Logic, Clock, Reset, Stream


def make_passthrough(assume_upstream: bool) -> Module:
    class StreamPassThrough(Module):
        clk: INPUT[Clock]
        rst: INPUT[Reset]
        inp: INPUT[Stream[Logic[8]]]
        out: OUTPUT[Stream[Logic[8]]]

        def build(self, io):
            io.out.valid = io.inp.valid
            io.out.data = io.inp.data
            io.inp.ready = io.out.ready

            with io.clk.posedge, io.rst.negedge:
                if assume_upstream:
                    io.inp.assume_protocol("upstream_valid_ready")
                io.out.assert_protocol("downstream_valid_ready")

    return StreamPassThrough()


if __name__ == "__main__":
    print("=== With upstream assumption (should pass) ===")
    ok = make_passthrough(assume_upstream=True).verify(bound=8)
    print(ok)
    assert ok.passed

    print("\n=== Without upstream assumption (should fail with counterexample) ===")
    fail = make_passthrough(assume_upstream=False).verify(bound=8)
    print(fail)
    assert not fail.passed
    cex = fail["downstream_valid_ready"]
    if cex.trace is not None:
        vcd_path = cex.write_vcd("stream_cex.vcd")
        print(f"Wrote counterexample trace to {vcd_path}")
