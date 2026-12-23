# Formal Verification

```bash
pip install nexhdl                # includes z3-solver; no external tools needed
```

```python
from nexhdl import *

class Counter(Module):
    clk: INPUT[Clock]
    rst: INPUT[Reset]
    out: OUTPUT[Logic[4]]

    def build(self, io):
        count = Reg[4](init=0)
        with io.clk.posedge, io.rst.negedge:
            count.next = Mux[4](count == 9, Logic[4](0), count + 1)
            Assert(count < 10, "in_range")
            Cover(count == 9, "reaches_top")
        io.out = count

result = Counter().verify()
print(result)
result.passed
```

## Statements

| Call | Meaning |
|---|---|
| `Assert(p, label)` | `p` must always hold |
| `Assume(p, label)` | only consider behaviour where `p` holds |
| `Cover(p, label)` | show that `p` can happen |
| `Past(x, n)` | value of `x`, `n` cycles ago |
| `Symbolic[T]()` | an arbitrary constant, to check "for every value" |

Inside a clock and reset context a statement is inactive during reset and before the
first reset (`after_reset=False` changes the latter).

## Temporal operators (1-bit signals)

| NexHDL | SVA |
|---|---|
| `a.implies(b)` | `a \|-> b` |
| `a.then(b, gap=n)` | `a \|-> ##n b` |
| `a.delay(lo, hi)`, `hi=...` | `##[lo:hi]`, `##[lo:$]` |
| `a.repeat(lo, hi)`, `hi=...` | `a[*lo:hi]`, `a[*lo:$]` |
| `a.followed_by(b, gap=n)` | `a ##n b` |
| `a.until(b)` | `a until b` |
| `a.eventually()` | `s_eventually a` |

## Results

| Status | Meaning | Passes |
|---|---|---|
| `proved` | holds for all time | yes |
| `bounded` | no bug within `bound`, not proven | only with `prove=False` |
| `falsified` | counterexample in `.trace` | no |
| `vacuous` | never active, or its condition can never occur | no |
| `covered` | witness in `.trace` | yes |
| `unreachable` / `not_reached` | cannot happen / not within `bound` | no |
| `unknown` | solver gave up or timed out | no |

`result["label"].write_vcd("cex.vcd")` writes the trace. Properties in submodules are
named `instance.label`. Contradictory assumptions raise `AssumptionError`.

`equivalent(a, b, reset="rst")` (from `nexhdl.formal`) checks that two modules give the
same outputs.

## What is modelled

The hardware as described by the generated Verilog. Registers without `init` and all
memories start arbitrary. A read that collides with a write returns the old data, and
with `read_latency >= 1` the read enable is ignored. The simulator differs on both.

## Limits

* Using both edges of one clock, derived clocks, `write_latency > 1` and external
  modules are rejected.
* `Assume` takes booleans, `a.implies(fixed sequence)`, and `eventually` for fairness.
* `not` applies to booleans and sequences; `eventually` must be the whole property or the
  whole consequent.
* Assumptions are checked for contradictions up to `bound` cycles only.
* The FIFO's built-in overflow/underflow assertions are not checked; write your own.
* No X-propagation, clock-domain-crossing analysis, coverage metrics or abstraction.
