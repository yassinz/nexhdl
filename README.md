# NexHDL

A modern, Python-based Hardware Description Language (HDL) that compiles to **SystemVerilog** via **CIRCT**, simulates at native speed via **Arcilator + LLVM JIT**, and proves correctness with built-in **Z3 formal verification** — all from a single Python file with zero external EDA tools.

[![Python 3.13+](https://img.shields.io/badge/python-3.13+-blue.svg)](https://www.python.org/downloads/)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)

## Why NexHDL?

One `pip install nexhdl` gives you the entire hardware engineering loop in pure Python:

```
Design (PEP 695 generics)  ──►  Prove (Z3 k-induction / PDR)
          │                                  │
          ▼                                  ▼
   Simulate & Benchmark             Emit SystemVerilog
  (CIRCT Arc + LLVM JIT)            (clean hw.module SV)
```

- **🎯 Type-Safe & Composable**: Strong typing with `Logic`, `Array`, `Struct`, and `Union` — compose arbitrarily (`Reg[Array[4, Struct]]`) with deterministic bit-level packing and zero-cost bit-casting.
- **🐍 Modern Pythonic Generics**: PEP 695 generics (`class Adder[WIDTH: int](Module)`) with memoized specialization and `Param` validators checked at specialization time.
- **⚡ Native-Speed JIT Simulation**: Built-in CIRCT Arcilator + LLVM JIT simulator with `sim.run(n)` tight LLVM loops, zero-copy `MemoryView`, and hierarchical VCD tracing.
- **✅ Built-In Formal Verification**: Inline `Assert`, `Assume`, `Cover`, `Past`, `Symbolic[T]()`, SVA-style temporal operators, unbounded **k-induction / PDR proofs**, and sequential **`equivalent(a, b)`** checking powered by `z3-solver` — no SymbiYosys, Yosys, or Verilator required.
- **🔌 Interfaces & Streams**: Direction-checked `Interface` / `Bundle` / `Stream[T]` ports with automatic polarity flipping and `>>` piping.
- **📦 Clean SystemVerilog**: Predictable, readable lowering via CIRCT (`dut.mlir()`, `dut.verilog()`).

## Quick Start

### Installation

```bash
pip install nexhdl
```

### Design, Prove, Simulate & Emit Verilog in One File

```python
from nexhdl import *

class Counter[WIDTH: int](Module):
    clk: INPUT[Clock]
    rst: INPUT[Reset]
    out: OUTPUT[Logic[WIDTH]]

    def build(self, io):
        count = Reg[Logic[WIDTH]](init=0)

        with io.clk.posedge, io.rst.negedge:
            count.next = Mux[WIDTH](count == 9, Logic[WIDTH](0), count + 1)
            Assert(count < 10, "in_range")
            Cover(count == 9, "reaches_top")

        io.out = count

dut = Counter[4]()

# 1. Prove formally with Z3 (no external tools!)
result = dut.verify()
print(result)          # proved [k-induction] + covered [bmc]

# 2. Simulate at native speed via CIRCT Arc + LLVM JIT
with dut.simulate() as sim:
    sim.io.rst = 0
    sim.tick()
    sim.io.rst = 1
    sim.run(10)        # Executes 10 cycles in a JIT-compiled LLVM loop
    print(f"count = {sim.io.out}")

# 3. Inspect IR & emit SystemVerilog
print(dut.verilog())
```

### Parameterized Design with Validation

```python
PowerOfTwo = Param[int](
    lambda x: x > 0 and (x & (x - 1)) == 0,
    "SIZE must be a power of two",
)

class Buffer[SIZE: PowerOfTwo, WIDTH: int](Module):
    addr: INPUT[Logic[clog2(SIZE)]]
    data: INPUT[Array[SIZE, Logic[WIDTH]]]
    out:  OUTPUT[Logic[WIDTH]]

    def build(self, io):
        io.out = io.data[io.addr]

buf = Buffer[16, 32]()   # Valid
# Buffer[15, 32]()       # Raises ValueError at specialization time
```

### Composable Structs & Operator Overloading

```python
class Point[WIDTH: int](Struct):
    x: Logic[WIDTH]
    y: Logic[WIDTH]

    def __add__(self, other):
        return Point[WIDTH](x=self.x + other.x, y=self.y + other.y)

class PointAdder[WIDTH: int](Module):
    a:   INPUT[Point[WIDTH]]
    b:   INPUT[Point[WIDTH]]
    out: OUTPUT[Point[WIDTH]]

    def build(self, io):
        io.out = io.a + io.b

print(PointAdder[8]().verilog())
```

### Interfaces & Streams

```python
class StreamProcessor[WIDTH: int](Module):
    clk: INPUT[Clock]
    rst: INPUT[Reset]
    inp: INPUT[Stream[Logic[WIDTH]]]
    out: OUTPUT[Stream[Logic[WIDTH]]]

    def build(self, io):
        io.inp.ready = io.out.ready
        io.out.push(io.inp.data * 2, enable=io.inp.valid)
```

Connect internal modules with `StreamChannel[T]()` or auto-wired `>>` piping:

```python
prod = Producer(clk=io.clk, rst=io.rst)
cons = Consumer(clk=io.clk, rst=io.rst)
prod.out >> cons.inp
cons.out >> io.out
```

## Core Concepts

### Types
- **`Logic[N]`** — N-bit vectors (LSB-first) with full arithmetic, bitwise, comparison, signed (`.si`), extension (`.zext`, `.sext`, `.trunc`), and utility operators
- **`Array[N, T]`** — Fixed-size MSB-first collections with static/dynamic indexing, slicing, and concatenation
- **`Struct`** — MSB-first named records with PEP 695 generics, inheritance, and operator overloading
- **`Union`** — Untagged shared-storage views (ideal for instruction decoding)
- **`Clock` & `Reset`** — Edge contexts (`.posedge`, `.negedge`), inversion (`~clk`), and power-of-two clock division (`clk / 2`). Resets are synchronous: `rst.negedge` means active-low, not an asynchronous edge

### Primitives
- **`Reg[T](init=...)`** — Registers with write-once `.next` assignment
- **`Wire[T]`** — Forward-declared combinational wires with write-once `.assign`
- **`Mux[T]`** — Type-safe 2:1 multiplexers (shorthand `Mux[32](...)` supported)
- **`Map[W, T]`** — Exact-match priority lookup tables
- **`Mem[SIZE, T]`** — Multi-port memories (`read_latency=0` combinational or `>= 1` registered, `write_latency >= 1`)
- **`Fifo[DEPTH, T]`** — Hardware FIFOs with `.push`, `.pop`, `.full`, `.empty`, and configurable thresholds

### Formal Verification
- **`Assert(p, label)`**, **`Assume(p, label)`**, **`Cover(p, label)`** — checked inside `with io.clk.posedge, io.rst.negedge:`
- **Temporal operators** — `.implies()`, `.then()`, `.delay()`, `.repeat()`, `.followed_by()`, `.until()`, `.eventually()`, and `Past(x, n)`
- **`Symbolic[T]()`** — arbitrary symbolic constants to prove properties over all values
- **`dut.verify(bound=20, prove=True, timeout=60)`** — BMC + k-induction + PDR via Z3, with `.write_vcd()` counterexample traces
- **`equivalent(a, b, reset="rst")`** — sequential equivalence checking between two hardware implementations

## What Can You Build With NexHDL?

Real designs built and verified right in this repository:

- **Three RV32I Cores booting MicroPython** ([`examples/RV32I/`](examples/RV32I/)): Single-cycle ([`core.py`](examples/RV32I/core.py)), **5-stage pipelined** ([`rv32i_5stages.py`](examples/RV32I/rv32i_5stages.py)) running MicroPython REPL boot + `[i for i in range(10)]` at **1.0318 CPI** (0 stalls, zero-stall RAM loads, speculative RAS, bimodal/gshare tournament predictor, ID-stage branch resolution), and an area-optimized **4-bit nibble-serial** core ([`nibble_serial/serial_rv32i.py`](examples/RV32I/nibble_serial/serial_rv32i.py)).
- **Formally-Proved Signed INT8 Systolic Tensor NPU** ([`examples/tiny_npu.py`](examples/tiny_npu.py)): Parameterized `N×N` weight-stationary systolic array with double-buffered weight loading, automatic triangular skew/deskew pipelines, vectorized bias/ReLU/requantization, **Z3 k-induction proofs** (`sat_high`, `sat_low`, `passthrough`, `relu_nonneg`) in **0.2s**, and bit-exact 2-layer INT8 MLP inference.
- **And much more** — DSP pipelines, packet processors, peripheral controllers, vector & geometry processors, formal protocol proofs, and interactive simulations.

## Examples

Explore the `examples/` directory:
- **CPUs & Accelerators**: [RV32I](examples/RV32I/) (single-cycle [`core.py`](examples/RV32I/core.py), 5-stage [`rv32i_5stages.py`](examples/RV32I/rv32i_5stages.py), 4-bit [`nibble_serial/`](examples/RV32I/nibble_serial/serial_rv32i.py)), [`tiny_npu.py`](examples/tiny_npu.py) (signed INT8 NPU), [`systolic_array.py`](examples/systolic_array.py), [`vector_processor.py`](examples/vector_processor.py), [`geometry_processor.py`](examples/geometry_processor.py)
- **Formal Verification**: [`examples/formal/`](examples/formal/) — counters, `req`/`ack` temporal protocols, streaming assertions, symbolic proofs, and equivalence checks
- **Reliability**: [`ecc_memory.py`](examples/ecc_memory.py) — SECDED ECC RAM, proven for every data word and fault position, with fault injection
- **Streaming & Handshakes**: [`stream_pipeline.py`](examples/stream_pipeline.py), [`stream_arbiter.py`](examples/stream_arbiter.py), [`handshake.py`](examples/handshake.py)
- **DSP & Math**: [`dsp.py`](examples/dsp.py), [`fir_filter.py`](examples/fir_filter.py), [`moving_average.py`](examples/moving_average.py)
- **Networking & Peripherals**: [`crc32.py`](examples/crc32.py), [`packet_buffer.py`](examples/packet_buffer.py), [`packet_inspector.py`](examples/packet_inspector.py), [`uart.py`](examples/uart.py), [`spi.py`](examples/spi.py), [`i2c.py`](examples/i2c.py)
- **Core Building Blocks**: [`alu.py`](examples/alu.py), [`counter.py`](examples/counter.py), [`memory.py`](examples/memory.py), [`shift_register.py`](examples/shift_register.py), [`state_machine.py`](examples/state_machine.py), [`mixed_hierarchy.py`](examples/mixed_hierarchy.py), [`parameter_validation.py`](examples/parameter_validation.py)
- **Fun Demos**: [`examples/fun/`](examples/fun/) — Game of Life, Rule 30, bouncing sprites, lucky 7

## Documentation

- [Types](docs/types.md) — `Logic`, `Array`, `Struct`, `Union`, signed math, and bit-casting
- [Primitives](docs/primitives.md) — `Reg`, `Wire`, `Mux`, `Map`, `Mem` (multi-port), and `Fifo`
- [Interfaces & Streams](docs/interfaces.md) — `Interface`, `Bundle`, `Stream`, channels, and `>>` piping
- [Modules](docs/modules.md) — Module definition, external modules, and hierarchy
- [Parameterization](docs/parameterization.md) — PEP 695 generics, `ParameterProxy`, and `Param` validators
- [Simulation](docs/simulation.md) — Arcilator LLVM JIT simulation, `sim.run()`, `MemoryView`, and VCD tracing
- [Formal Verification](docs/formal.md) — `Assert`/`Assume`/`Cover`, temporal operators, `verify()`, and `equivalent()`

For AI coding agents, see **[skills/nexhdl/SKILL.md](skills/nexhdl/SKILL.md)** for a compact, authoritative single-file reference.

## Project Structure

```
nexhdl/
├── nexhdl/
│   ├── core/           # Module system, IO, context, tracing
│   ├── types/          # Type system (Logic, Array, Struct, Union, Clock, temporal)
│   ├── primitives/     # Reg, Wire, Mux, Map, Mem, Fifo
│   ├── interfaces/     # Interface, Bundle, Stream, channels
│   ├── simulation/     # CIRCT Arc + LLVM JIT simulator & VCD writer
│   ├── formal/         # Built-in Z3 formal verification & equivalence checking
│   └── parameters/     # PEP 695 generics & parameter resolvers
├── examples/           # Example designs (incl. RV32I & formal/)
├── skills/             # Compact agent reference guide
├── test/               # Test suite
├── docs/               # Documentation
└── README.md
```

## Requirements

- Python 3.13+
- CIRCT (installed via pip)
- `llvmlite`
- `z3-solver >= 4.13`

## Development

```bash
# Install in development mode
pip install -e ".[dev]"

# Run tests
python -m pytest test/

# Run specific test
python test/test_reg.py
```

## Design Philosophy

1. **Types compose infinitely** — Any type can contain any other type.
2. **Python-first** — Use modern Python (PEP 695 generics, descriptors, operators), don't fight it.
3. **One tool, full loop** — Design, prove, simulate, benchmark, and export Verilog in one file.
4. **Fail loudly at elaboration** — No Python truthiness on signals, explicit widths, single-assignment checks, cycle detection.
5. **Predictable output** — Clean, readable mapping to SystemVerilog via CIRCT.

## Status

⚠️ **Alpha** — Work in progress. API may change.

- Core type system (`Logic`, `Array`, `Struct`, `Union`) ✅
- Module system & external modules ✅
- Primitives (`Reg`, `Wire`, `Mux`, `Map`, `Mem`, `Fifo`) ✅
- Interfaces & Streams ✅
- CIRCT Arc + LLVM JIT simulation & VCD tracing ✅
- Built-in Z3 formal verification & equivalence checking ✅
- Documentation 🚧
- FSM & Pipeline helpers 🚧
- Standard library 🚧

## License

MIT License — see [LICENSE](LICENSE) file for details.

## Acknowledgments

- Built on [CIRCT](https://circt.llvm.org/) — Circuit IR Compilers and Tools
- Powered by [llvmlite](https://llvmlite.readthedocs.io/) and [Z3](https://github.com/Z3Prover/z3)
- Inspired by [Chisel](https://www.chisel-lang.org/), [Amaranth](https://amaranth-lang.org/), and [MyHDL](http://www.myhdl.org/)

---

**Note**: This is a research/educational project. For production use, consider mature alternatives.
