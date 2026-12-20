# NexHDL Agent Skills

Reference documentation and coding guidelines for AI agents generating, reviewing, or simulating hardware with **NexHDL**.

## Contents
- **[nexhdl_reference.md](./nexhdl_reference.md)** — Complete, up-to-date technical reference covering module structure, types, primitives, interfaces/streams, parameterization, clock/reset contexts, compilation, and simulation.

## Goals
Provide a compact, accurate specification so agents avoid common Python-vs-hardware pitfalls:
- Distinguishing elaboration-time Python from runtime hardware logic (`Mux`/`Map`/`&`/`|`/`~`).
- Matching bit-widths and respecting bit/field endianness.
- Using write-once semantics on `io` outputs, `Reg.next`, and `Wire.assign`.
- Connecting typed `Interface` / `Stream` ports and channels safely with direction checking.
- Writing valid PEP 695 generic modules and types with `Param` validators.
