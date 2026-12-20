# NexHDL Technical Reference

Concise, authoritative guide for designing, compiling, and simulating hardware with **NexHDL** (version `0.1.7`, Python 3.12+ / PEP 695 generics, CIRCT + Arcilator backend).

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
  - `dut.verilog(passes=None, debug=False)` — lowers and exports SystemVerilog (`debug=True` keeps comments).
  - `dut.simulate()` — compiles via CIRCT Arc dialect + LLVM JIT and returns a `Simulator`.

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
- `Reset`: 1-bit reset signal; `.posedge` is active-high, `.negedge` (or `~rst`) is active-low.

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

    # Or connect handles explicitly inside build():
    prod.out >> chan.inp
    chan.out >> cons.inp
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

## 8. Simulation & Verification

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

## 9. Complete Template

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

## 10. Agent Checklist
- [ ] All ports declared with `INPUT[Type]` / `OUTPUT[Type]` (no port inheritance from concrete `Module`).
- [ ] All hardware logic inside `def build(self, io):`.
- [ ] Every output, `Reg.next`, and `Wire.assign` assigned exactly once.
- [ ] Used `&`, `|`, `~`, `Mux`, and `Map` on signals — never Python `if`/`and`/`or`/`not`.
- [ ] Binary operand widths aligned with `.zext(W)`, `.sext(W)`, or `.trunc(W)`.
- [ ] Sequential updates (`Reg.next`, `Mem`, `Fifo`) wrapped in `with io.clk.posedge` (and optional `io.rst.negedge` / `io.rst.posedge`).
- [ ] Interfaces/streams connected via `>>` or channel constructor args with matching roles.
- [ ] Memory address widths computed with `max(1, clog2(SIZE))`.
