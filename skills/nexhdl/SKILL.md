---
name: nexhdl
description: Use when writing, reviewing, simulating or formally verifying hardware with NexHDL, the Python HDL (Module, Logic, Reg, Stream, Assert, verify, equivalent).
---

# NexHDL Technical Reference

Concise, authoritative guide for designing, compiling, simulating, and formally verifying hardware with **NexHDL** (Python 3.13+ / PEP 695 generics, CIRCT + Arcilator backend, Z3 solver).

---

## 1. Core Module Architecture

Every hardware module subclasses `Module` and declares ports as class annotations.

```python
from nexhdl import *

class Adder[WIDTH: int](Module):
    a:   INPUT[Logic[WIDTH]]
    b:   INPUT[Logic[WIDTH]]
    out: OUTPUT[Logic[WIDTH]]

    def build(self, io):
        io.out = io.a + io.b
```

### Rules
- **Ports:** Use `INPUT[Type]` and `OUTPUT[Type]` class annotations. Port inheritance from a concrete `Module` base that already defines ports is forbidden — redeclare all ports on the subclass.
- **Logic lives in `build(self, io)`:** Do not construct hardware inside `__init__`.
- **IO access:**
  - Inputs are read-only (`io.a`).
  - Outputs are **write-once** (`io.out = expr`). Reading an output before assigning raises `AttributeError`. All outputs must be assigned by the end of `build()`.
- **External modules:** Omit `build()` to emit an `hw.module.extern`.
- **Instantiation inside `build()`:**
  - Pass inputs as keyword args: `sub = SubMod[32](a=io.a, b=io.b)`.
  - Read outputs from the returned handle: `io.out = sub.out`.
  - If an input was bound to a `Wire`, it can be driven later via `sub.in_port = val`.
- **Codegen / IR methods:**
  - `dut.mlir()` — returns CIRCT MLIR string.
  - `dut.verilog(passes=None, debug=False, formal=False)` — lowers and exports SystemVerilog (`debug=True` keeps comments; `formal=True` emits `Assert`/`Assume`/`Cover` as SVA, otherwise they are left out).
  - `dut.simulate()` — compiles via CIRCT Arc dialect + LLVM JIT and returns a `Simulator`.
  - `dut.verify(bound=20)` — checks every `Assert`/`Cover` with Z3 (see section 9).

---

## 2. Type System

All hardware types follow the `NexType` / `NexValue` contract and compose freely (e.g., `Array[8, Point[16]]`). Generic types must be specialized before use.

### `Logic[N]` (Bit Vectors)
- Index `0` is the **LSB**.
- Slicing `[low:high]` extracts bits `[low, high)`.
- Python `int` literals auto-convert in expressions when they fit in the target bit-width (`check_int_range`).
- Binary arithmetic/bitwise operations require **matching bit-widths**.

### `Array[SIZE, TYPE]`
- Fixed-size homogeneous collection.
- **Layout:** **MSB-first (big-endian)** — element `0` occupies the most significant bits.
- Supports static int indexing (`arr[0]`), dynamic `Logic` indexing (`arr[idx]`), and slicing (`arr[0:2]`).

### `Struct`
- Named fields declared via class annotations; supports PEP 695 generics and inheritance from generic `Struct` bases.
- **Layout:** **MSB-first (big-endian)** — the **first** declared field occupies the most significant bits.
- Supports operator overloading and descriptors (`@staticmethod`, `@classmethod`, `@property`):
  ```python
  class Point[W: int](Struct):
      x: Logic[W]
      y: Logic[W]

      def __add__(self, other):
          return Point[W](x=self.x + other.x, y=self.y + other.y)
  ```

### `Union`
- Multiple typed views over shared storage; width is `max(field_widths)`.

### `Clock` & `Reset`
- `Clock`: supports `.posedge`, `.negedge`, `~clk`, and power-of-two division (`clk / 2`, `clk / 4`).
- `Reset`: 1-bit reset signal; `.posedge` is active-high, `.negedge` (or `~rst`) is active-low. Reset is **synchronous**: these select polarity, not an edge, and take effect on the next clock edge.

### Casting
Any two types with identical total bit-width can be bit-cast to each other:
```python
bits   = Logic[32](my_struct)        # flatten Struct/Array -> Logic
point  = Point[16](io.bits)          # unflatten Logic -> Struct
arr    = Array[4, Logic[8]](io.bits) # unflatten Logic -> Array
header = IPv4Header(io.payload)      # Array[N, Logic[8]] -> Struct (both MSB-first)
```

---

## 3. Operators & Width Management

### Logic Operators
| Category | Operators / Methods |
| :--- | :--- |
| Arithmetic | `+`, `-`, `*`, `/`, `//`, `%`, unary `-`, `+` |
| Bitwise | `&`, `|`, `^`, `~`, `<<`, `>>` |
| Comparison | `==`, `!=`, `<`, `<=`, `>`, `>=` |
| Concatenation | `@` (e.g., `high @ low`) |
| Signed view | `.si` (e.g., `a.si + b.si`) |
| Width change | `.zext(W)`, `.sext(W)`, `.trunc(W)` |
| Utilities | `.replicate(N)`, `.parity()`, `.reverse()`, `.width` |

### Elaboration vs. Hardware Logic
Python truthiness is **disabled** on hardware values (`NexValue.__bool__` raises `TypeError`).

| Task | Elaboration-time (Python) | Runtime (Hardware) |
| :--- | :--- | :--- |
| Conditional | `if PARAM:` | `Mux[Type](cond, t_val, f_val)` or `Map[...]` |
| Boolean logic | `and`, `or`, `not` (on params) | `&`, `|`, `~` (on signals) |
| Loops | `for i in range(N):` (spatial hardware replication) | `Reg` + clock context (temporal state) |

---

## 4. Primitives

### Stateful Primitives
1. **`Reg[Type](init=None)`**
   - `init` is the power-on value and the reset value, in hardware as well as simulation. Without `init`, reset loads zero and formal verification starts the register arbitrary.
   - With no reset context, `init` must be a constant.
   - Inherits the API of its held value type (IS-A relationship, e.g., `reg + 1`, `reg.field`).
   - Write-once assignment: `reg.next = val` inside a clock context. Use `Mux()` for conditional updates.
   - Cannot be composed inside types (e.g., `Array[4, Reg[8]]` is invalid).
   - Every created `Reg` must be assigned before `build()` returns.
2. **`Wire[Type](name=None)`**
   - Forward declaration / indirection for combinational signals.
   - Write-once assignment: `wire.assign = val`. Self-assignments and cycles are rejected.
   - `Wire[Interface]()` creates an `InterfaceChannel`.
   - Every created `Wire` must be assigned before `build()` returns.
3. **`Mem[SIZE, Type](read_latency=0, write_latency=1, name="mem")`**
   - Backed by `seq.hlmem` (requires active clock context on first access).
   - Read: `mem[addr]` or `mem.read(addr, enable=en)`.
   - Write: `mem.write(addr, data, enable=en)`.
   - Address width is `max(1, clog2(SIZE))` (with `write_latency >= 1`).
4. **`Fifo[DEPTH, Type](almost_full=None, almost_empty=0, rd_latency=1)`**
   - Backed by `seq.fifo` (requires active clock context on first access).
   - `fifo.push(data, enable=en)` and `fifo.pop(enable=en)` (each callable at most once).
   - Read-only flags/output: `fifo.output`, `fifo.full`, `fifo.empty`, `fifo.almost_full`, `fifo.almost_empty`.

### Combinational Primitives
5. **`Mux[Type](sel, true_val, false_val)`** — 2:1 type-safe mux (`sel` must be `Logic[1]`).
6. **`Map[K_WIDTH, V_Type]((k1, v1), (k2, v2), ..., default=d)`** — exact-match priority lookup table. Lookup via `lut[key]`; cannot be assigned directly to a port.

---

## 5. Clock & Reset Contexts

Sequential elements (`Reg.next`, `Mem`, `Fifo`) require an active clock context via `with`:

```python
with io.clk.posedge, io.rst.negedge:
    counter.next = Mux[Logic[32]](io.en, counter + 1, counter)
    fifo.push(io.data, io.valid)
```

Each module's `build()` is isolated from any parent module's active clock/reset stack.

---

## 6. Interfaces, Bundles & Streams

Interfaces group related directional signals and flatten automatically into module ports.

```python
class AxiLiteAddr[W: int](Interface): # or Bundle
    valid: OUTPUT[Logic[1]]
    ready: INPUT[Logic[1]]
    addr:  OUTPUT[Logic[W]]
```

- **Roles on module ports:**
  - `OUTPUT[MyIface]` (or bare `MyIface`): normal directions (producer/master).
  - `INPUT[MyIface]` (or `MyIface.flipped`): flipped directions (consumer/slave).
- **Nesting & inheritance:** Interfaces can contain sub-interfaces and inherit from generic `Interface` bases.
- **Built-in `Stream[T]`:**
  - Fields: `valid: OUTPUT[Logic[1]]`, `ready: INPUT[Logic[1]]`, `data: OUTPUT[T]`.
  - `StreamHandle` helpers:
    - `.fire` (`valid & ready`)
    - `.push(data, enable=None)` (sink / producer-port side)
    - `.pop(enable=None) -> data` (source / consumer-port side)
- **Channels & piping (`>>`):**
  - Create internal point-to-point channels with `StreamChannel[T]()` or `Wire[MyIface]()`.
  - Pipe direction-checked handles with `>>`:
    ```python
    chan = StreamChannel[Logic[32]]()
    prod = Producer(clk=io.clk, rst=io.rst, out=chan)
    cons = Consumer(clk=io.clk, rst=io.rst, inp=chan)

    # Or omit the channel arguments and connect handles instead (never both):
    # prod = Producer(clk=io.clk, rst=io.rst)
    # cons = Consumer(clk=io.clk, rst=io.rst)
    # prod.out >> chan.inp
    # chan.out >> cons.inp
    ```
  - Omitted submodule interface inputs are auto-wired with internal `Wire`s so `sub_a.out >> sub_b.inp` works directly. If left unconnected, `build()` raises a clear `RuntimeError`.

---

## 7. Parameterization & Validators

Use PEP 695 type parameters with optional `Param` bounds and `clog2` expressions. Concrete specializations of generic `Module`, `Struct`, `Union`, and `Interface` classes are memoized per class so repeated references like `Adder[32]` share the same class identity and CIRCT `hw.module`.

```python
PowerOf2 = Param[int](
    lambda x: x > 0 and (x & (x - 1)) == 0,
    "Must be a power of 2",
)

class Buffer[DEPTH: PowerOf2, WIDTH: int](Module):
    addr: INPUT[Logic[clog2(DEPTH)]]
    data: INPUT[Array[DEPTH, Logic[WIDTH]]]
    out:  OUTPUT[Logic[WIDTH]]

    def build(self, io):
        io.out = io.data[io.addr]
```

---

## 8. Simulation

`dut.simulate()` lowers the module through CIRCT's Arc dialect and LLVM JIT.

- **Python value mapping:** `Logic` → `int`, `Array` → `list`, `Struct` → `dict`.
- **Execution:**
  - `sim.step()` — evaluates one step.
  - `sim.tick(clk_name=None)` — drives one clock cycle (`0 → 1`).
  - `sim.run(n, clk_name=None)` — executes `n` cycles in the JIT-compiled LLVM loop.
- **Inspection:**
  - `sim.io.<port>` — read/write ports (outputs are read-only).
  - `sim.states['mod/reg']` — read/write internal state elements.
  - `sim.memories['mem']` — `MemoryView` supporting indexing, slicing, and typed `memoryview` fast paths.
- **Tracing:** `sim.vcd("trace.vcd", timescale="1ns")` records hierarchical ports, states, arrays, and structs.
- **Code inspection:** `sim.mlir()`, `sim.llvm_ir()`, `sim.machine_asm()`, `sim.get_object()`.

---

## 9. Formal Verification

Built in, powered by `z3-solver`; no external tools needed.

```python
from nexhdl import *

class Counter(Module):
    clk: INPUT[Clock]
    rst: INPUT[Reset]
    out: OUTPUT[Logic[4]]

    def build(self, io):
        count = Reg[Logic[4]](init=0)
        with io.clk.posedge, io.rst.negedge:
            count.next = Mux[4](count == 9, Logic[4](0), count + 1)
            Assert(count < 10, "in_range")
            Cover(count == 9, "reaches_top")
        io.out = count

result = Counter().verify()
print(result)
assert result.passed
```

### Statements
- `Assert(p, label)` — `p` must always hold.
- `Assume(p, label)` — only consider behaviour where `p` holds. Contradictory assumptions raise `AssumptionError`.
- `Cover(p, label)` — show that `p` can happen.
- All three accept `enable=` and `after_reset=`. Inside a clock + reset context they are inactive during reset and before the first reset (`after_reset=False` checks before the first reset too). Outside a clock context they are combinational.
- `Past(x, n=1)` — value of `x` `n` cycles ago (needs a clock context; reads zero, or `init=`, before that).
- `Symbolic[T]()` — an arbitrary constant, for "holds for every value" properties.

### Temporal operators (1-bit signals)
| NexHDL | SVA |
| :--- | :--- |
| `a.implies(b)` | `a \|-> b` |
| `a.then(b, gap=n)` | `a \|-> ##n b` |
| `a.delay(lo, hi)` | `##[lo:hi]` (`hi=...` means `$`) |
| `a.repeat(lo, hi)` | `a[*lo:hi]` |
| `a.followed_by(b, gap=n)` | `a ##n b` |
| `a.until(b)` | `a until b` |
| `a.eventually()` | `s_eventually a` |

### `verify()` and `equivalent()`
```python
dut.verify(bound=20, prove=True, timeout=60, labels=None)   # -> VerifyResult

from nexhdl.formal import equivalent
equivalent(a, b, bound=20, reset="rst", reset_active_low=True, prove=True, timeout=60)
```
- `bound` — search depth; `prove` — attempt unbounded proofs (k-induction, then PDR); `timeout` — seconds per solver call.
- Submodule properties are labelled `"instance.label"`.
- `equivalent()` needs identical ports and supports a single clock.
- `result.passed`, `result.failed`, `result["label"].status`, and `result["label"].write_vcd("cex.vcd")` for counterexamples and cover witnesses.

| Status | Meaning | Passes |
| :--- | :--- | :--- |
| `proved` | holds for all time | yes |
| `covered` | witness found | yes |
| `bounded` | no bug within `bound`, not proven | only with `prove=False` |
| `falsified` | counterexample found | no |
| `vacuous` | never active, or its condition can never occur | no |
| `unreachable` / `not_reached` | cannot happen / not within `bound` | no |
| `unknown` | solver gave up or timed out | no |

### Model and limits
- The model is the generated Verilog. Registers without `init` and all memories start arbitrary.
- A read colliding with a write returns old data, and with `read_latency >= 1` the read enable is ignored. The simulator differs on both.
- Rejected: both edges of one clock, derived clocks, `write_latency > 1`, external modules.
- `Assume` takes booleans, `a.implies(fixed sequence)`, and `eventually` (fairness). `not` applies to booleans and sequences; `eventually` must be the whole property or the whole consequent.
- The FIFO's built-in overflow/underflow assertions are not checked; write your own.
- No X-propagation, clock-domain-crossing analysis, or coverage metrics.

---

## 10. Complete Template

```python
from nexhdl import *

class VecMAC[WIDTH: int](Module):
    clk:    INPUT[Clock]
    rst:    INPUT[Reset]
    en:     INPUT[Logic[1]]
    data_a: INPUT[Array[4, Logic[WIDTH]]]
    data_b: INPUT[Array[4, Logic[WIDTH]]]
    out:    OUTPUT[Array[4, Logic[WIDTH]]]

    def build(self, io):
        storage = Reg[Array[4, Logic[WIDTH]]](init=0)

        comp = [
            Mux[Logic[WIDTH]](io.en, io.data_a[i] + io.data_b[i], io.data_a[i])
            for i in range(4)
        ]

        with io.clk.posedge, io.rst.negedge:
            storage.next = Array[4, Logic[WIDTH]](comp)

        io.out = storage

if __name__ == "__main__":
    dut = VecMAC[16]()
    with dut.simulate() as sim:
        sim.io.rst = 0; sim.tick()
        sim.io.rst = 1
        sim.io.en = 1
        sim.io.data_a = [10, 20, 30, 40]
        sim.io.data_b = [1, 2, 3, 4]
        sim.tick()
        assert sim.io.out == [11, 22, 33, 44]
```

---

## 11. Agent Checklist
- [ ] All ports declared with `INPUT[Type]` / `OUTPUT[Type]` (no port inheritance from concrete `Module`).
- [ ] All hardware logic inside `def build(self, io):`.
- [ ] Every output, `Reg.next`, and `Wire.assign` assigned exactly once.
- [ ] Used `&`, `|`, `~`, `Mux`, and `Map` on signals — never Python `if`/`and`/`or`/`not`.
- [ ] Binary operand widths aligned with `.zext(W)`, `.sext(W)`, or `.trunc(W)`.
- [ ] Sequential updates (`Reg.next`, `Mem`, `Fifo`) wrapped in `with io.clk.posedge` (and optional `io.rst.negedge` / `io.rst.posedge`).
- [ ] Interfaces/streams connected via `>>` or channel constructor args with matching roles.
- [ ] Memory address widths computed with `max(1, clog2(SIZE))`.
- [ ] Key invariants stated with `Assert`/`Cover`, and `verify()` passes.
