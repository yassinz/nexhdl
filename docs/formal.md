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

## Complete Example: Proving Signed Post-Processing Bounds

This pattern checks an output register against the previous cycle's inputs using `Past()` and proves both safety bounds (`k-induction`) and reachability (`Cover`):

```python
class PostProcLane[ACC_W: int, OUT_W: int](Module):
    clk:     INPUT[Clock]
    rst:     INPUT[Reset]
    x:       INPUT[Logic[ACC_W]]
    bias:    INPUT[Logic[ACC_W]]
    shift:   INPUT[Logic[5]]
    relu_en: INPUT[Logic[1]]
    y:       OUTPUT[Logic[OUT_W]]

    def build(self, io):
        max_val = (1 << (OUT_W - 1)) - 1
        min_val = -(1 << (OUT_W - 1))
        max_acc = Logic[ACC_W](max_val)
        min_acc = Logic[ACC_W](min_val & ((1 << ACC_W) - 1))

        biased  = io.x + io.bias
        after_r = Mux[ACC_W](io.relu_en & (biased.si < 0), Logic[ACC_W](0), biased)
        shifted = after_r.si >> io.shift.zext(ACC_W)
        clamped = Mux[ACC_W](
            shifted.si > max_acc.si,
            max_acc,
            Mux[ACC_W](shifted.si < min_acc.si, min_acc, shifted),
        )

        out_r = Reg[Logic[OUT_W]](init=0)
        with io.clk.posedge, io.rst.negedge:
            out_r.next = clamped[0:OUT_W]
            Assert((out_r.si >= min_val) & (out_r.si <= max_val), "int8_bounds")
            Assert(~Past(io.relu_en) | (out_r.si >= 0), "relu_nonneg")
            Cover(out_r.si == max_val, "hits_pos_sat")
            Cover(out_r.si == min_val, "hits_neg_sat")
            Cover(Past(io.relu_en) & (out_r == 0), "hits_relu_zero")
        io.y = out_r

result = PostProcLane[32, 8]().verify(bound=6)
assert result.passed
```

## API Reference

```python
verify(module, bound=20, *, prove=True, timeout=60, labels=None) -> VerifyResult
equivalent(a, b, bound=20, *, reset=None, reset_active_low=True, prove=True, timeout=60) -> VerifyResult
```

- `bound` — search depth for counterexamples, cover witnesses, and induction.
- `prove` — attempt unbounded proofs (`k-induction`, then `PDR`).
- `timeout` — seconds per Z3 solver call.
- `labels` — check only the specified property labels (submodule properties are `"instance.label"`).

### Sequential Equivalence Checking

Use `equivalent()` to prove that a refactored or optimized module produces the exact same outputs as a reference module for all input sequences:

```python
from nexhdl.formal import equivalent

res = equivalent(ref_alu, fast_alu, bound=20, reset="rst", reset_active_low=True)
assert res.passed
```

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
