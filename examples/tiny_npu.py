"""
NexNPU — Parameterized Signed INT8 Weight-Stationary Systolic Tensor NPU
in NexHDL, with:
  * Double-buffered weight registers (load the next tile while computing)
  * Automatic triangular activation skew & output deskew pipelines
  * Vectorized INT32 bias + ReLU + arithmetic-shift requant + INT8 clamp
  * Built-in Z3 formal verification of post-processing invariants
  * End-to-end 2-layer quantized MLP inference demo + Verilog export

Run:
    python examples/tiny_npu.py             # Formal proof + GEMM + MLP demo
    python examples/tiny_npu.py --verilog   # Emit SystemVerilog for 4x4 NPU
"""

import sys
import random
from nexhdl import *


# ---------------------------------------------------------------------------
# Parameter Validators
# ---------------------------------------------------------------------------
DimParam = Param[int](
    lambda x: x >= 2 and x <= 32,
    "Systolic dimension N must be between 2 and 32",
)
InWidthParam = Param[int](
    lambda x: 4 <= x <= 16,
    "Input width IN_W must be between 4 and 16",
)
AccWidthParam = Param[int](
    lambda x: 16 <= x <= 64,
    "Accumulator width ACC_W must be between 16 and 64",
)


# ---------------------------------------------------------------------------
# 1. Double-Buffered Signed Weight-Stationary Processing Element (PE)
# ---------------------------------------------------------------------------
class SignedPE[IN_W: InWidthParam, ACC_W: AccWidthParam](Module):
    clk:      INPUT[Clock]
    rst:      INPUT[Reset]
    en:       INPUT[Logic[1]]

    # Weight double-buffer control
    w_we:     INPUT[Logic[1]]            # Write into shadow weight register
    w_in:     INPUT[Logic[IN_W]]         # Incoming signed weight
    swap_w:   INPUT[Logic[1]]            # Latch shadow -> active weight

    # Systolic datapath
    act_in:   INPUT[Logic[IN_W]]         # West -> East activation
    psum_in:  INPUT[Logic[ACC_W]]        # North -> South partial sum

    act_out:  OUTPUT[Logic[IN_W]]
    psum_out: OUTPUT[Logic[ACC_W]]

    def build(self, io):
        w_shadow = Reg[Logic[IN_W]](init=0)
        w_active = Reg[Logic[IN_W]](init=0)
        act_reg  = Reg[Logic[IN_W]](init=0)
        psum_reg = Reg[Logic[ACC_W]](init=0)

        # Signed multiply-accumulate in ACC_W bits
        a_sext = io.act_in.sext(ACC_W)
        w_sext = w_active.sext(ACC_W)
        prod   = a_sext * w_sext
        mac    = io.psum_in + prod

        with io.clk.posedge, io.rst.negedge:
            w_shadow.next = Mux[IN_W](io.w_we, io.w_in, w_shadow)
            w_active.next = Mux[IN_W](io.swap_w, w_shadow, w_active)
            act_reg.next  = Mux[IN_W](io.en, io.act_in, act_reg)
            psum_reg.next = Mux[ACC_W](io.en, mac, psum_reg)

        io.act_out  = act_reg
        io.psum_out = psum_reg


# ---------------------------------------------------------------------------
# 2. Programmable Delay Line (for triangular skew / deskew)
# ---------------------------------------------------------------------------
class DelayLine[W: int, STAGES: int](Module):
    clk: INPUT[Clock]
    rst: INPUT[Reset]
    en:  INPUT[Logic[1]]
    din: INPUT[Logic[W]]
    dout: OUTPUT[Logic[W]]

    def build(self, io):
        if STAGES == 0:
            io.dout = io.din
        else:
            cur = io.din
            with io.clk.posedge, io.rst.negedge:
                for _ in range(STAGES):
                    r = Reg[Logic[W]](init=0)
                    r.next = Mux[W](io.en, cur, r)
                    cur = r
            io.dout = cur


# ---------------------------------------------------------------------------
# 3. NxN Signed Weight-Stationary Systolic Array (with Auto Skew & Deskew)
# ---------------------------------------------------------------------------
class SystolicArray[N: DimParam, IN_W: InWidthParam, ACC_W: AccWidthParam](Module):
    clk:      INPUT[Clock]
    rst:      INPUT[Reset]
    en:       INPUT[Logic[1]]

    # Background weight loading (row-addressed, independent of compute!)
    w_we:     INPUT[Logic[1]]
    w_row:    INPUT[Logic[clog2(N)]]
    w_data:   INPUT[Array[N, Logic[IN_W]]]
    # swap_w switches every PE in the same cycle: assert it only once the array
    # has drained (after the last out_valid), or rows in flight get mixed weights.
    swap_w:   INPUT[Logic[1]]

    # Unskewed input activation vector (one row of X per cycle)
    act_in:   INPUT[Array[N, Logic[IN_W]]]
    # Unskewed aligned output accumulator vector (one row of X @ W per cycle)
    psum_out: OUTPUT[Array[N, Logic[ACC_W]]]

    def build(self, io):
        # Triangular input skew: row r delayed by r cycles
        skewed_a = []
        for r in range(N):
            dl = DelayLine[IN_W, r](
                clk=io.clk, rst=io.rst, en=io.en, din=io.act_in[r]
            )
            skewed_a.append(dl.dout)

        # 2D grid of double-buffered signed PEs
        # Weight matrix W[r][c]: row r = input channel, col c = output channel
        pe_grid = [[None for _ in range(N)] for _ in range(N)]
        for r in range(N):
            row_we = io.w_we & (io.w_row == r)
            for c in range(N):
                sig_a = skewed_a[r] if c == 0 else pe_grid[r][c - 1].act_out
                sig_p = Logic[ACC_W](0) if r == 0 else pe_grid[r - 1][c].psum_out
                pe_grid[r][c] = SignedPE[IN_W, ACC_W](
                    clk=io.clk,
                    rst=io.rst,
                    en=io.en,
                    w_we=row_we,
                    w_in=io.w_data[c],
                    swap_w=io.swap_w,
                    act_in=sig_a,
                    psum_in=sig_p,
                )

        # Triangular output deskew: column c delayed by (N - 1 - c) cycles
        deskewed = []
        for c in range(N):
            dl = DelayLine[ACC_W, N - 1 - c](
                clk=io.clk,
                rst=io.rst,
                en=io.en,
                din=pe_grid[N - 1][c].psum_out,
            )
            deskewed.append(dl.dout)

        io.psum_out = Array[N, Logic[ACC_W]](deskewed)


# ---------------------------------------------------------------------------
# 4. Formally-Verified Post-Processing Lane: Bias + ReLU + Shift + INT8 Clamp
# ---------------------------------------------------------------------------
class PostProcLane[ACC_W: AccWidthParam, OUT_W: InWidthParam](Module):
    clk:     INPUT[Clock]
    rst:     INPUT[Reset]
    x:       INPUT[Logic[ACC_W]]
    bias:    INPUT[Logic[ACC_W]]
    shift:   INPUT[Logic[5]]
    relu_en: INPUT[Logic[1]]
    y:       OUTPUT[Logic[OUT_W]]

    def build(self, io):
        max_val = (1 << (OUT_W - 1)) - 1      # +127 for INT8
        min_val = -(1 << (OUT_W - 1))         # -128 for INT8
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
        out_val = clamped[0:OUT_W]

        out_r = Reg[Logic[OUT_W]](init=0)
        with io.clk.posedge, io.rst.negedge:
            out_r.next = out_val
            # Formal properties checked exhaustively by Z3 over all inputs!
            # Compare against the unclamped value. (A range check on out_r alone
            # could never fail, because every OUT_W-bit number is in range.)
            high = shifted.si > max_acc.si
            low  = shifted.si < min_acc.si
            Assert(~Past(high) | (out_r.si == max_val), "sat_high")
            Assert(~Past(low) | (out_r.si == min_val), "sat_low")
            Assert(Past(high | low) | (out_r == Past(shifted[0:OUT_W])), "passthrough")
            Assert(
                (~Past(io.relu_en) | (out_r.si >= 0)),
                "relu_nonneg",
            )
            Cover(out_r.si == max_val, "hits_pos_sat")
            Cover(out_r.si == min_val, "hits_neg_sat")
            Cover(Past(io.relu_en) & (out_r == 0), "hits_relu_zero")

        io.y = out_r


# ---------------------------------------------------------------------------
# 5. Top-Level NexNPU: Systolic Array + Vectorized Post-Proc + Perf Counters
# ---------------------------------------------------------------------------
class NexNPU[N: DimParam, IN_W: InWidthParam, ACC_W: AccWidthParam](Module):
    clk:       INPUT[Clock]
    rst:       INPUT[Reset]

    # Compute / stream control
    in_valid:  INPUT[Logic[1]]
    act_in:    INPUT[Array[N, Logic[IN_W]]]

    # Double-buffered weight load (can overlap with compute!)
    w_we:      INPUT[Logic[1]]
    w_row:     INPUT[Logic[clog2(N)]]
    w_data:    INPUT[Array[N, Logic[IN_W]]]
    swap_w:    INPUT[Logic[1]]

    # Layer post-processing configuration
    bias:      INPUT[Array[N, Logic[ACC_W]]]
    shift:     INPUT[Logic[5]]
    relu_en:   INPUT[Logic[1]]

    # Aligned quantized output stream
    out_valid: OUTPUT[Logic[1]]
    out_data:  OUTPUT[Array[N, Logic[IN_W]]]

    # Hardware performance counters
    cycles:    OUTPUT[Logic[64]]
    macs:      OUTPUT[Logic[64]]
    out_rows:  OUTPUT[Logic[64]]

    def build(self, io):
        # Systolic latency from unskewed input row -> unskewed psum_out:
        #   N (array rows) + (N - 1) (deskew/skew) = 2*N - 1 cycles
        # PostProcLane adds 1 registered stage -> total latency = 2*N cycles
        sys_lat = 2 * N - 1

        # A sum of N signed IN_W x IN_W products needs this many bits
        if ACC_W < 2 * IN_W + clog2(N):
            raise ValueError(f"ACC_W={ACC_W} can overflow: need at least {2 * IN_W + clog2(N)}")

        array = SystolicArray[N, IN_W, ACC_W](
            clk=io.clk,
            rst=io.rst,
            en=Logic[1](1),
            w_we=io.w_we,
            w_row=io.w_row,
            w_data=io.w_data,
            swap_w=io.swap_w,
            act_in=io.act_in,
        )

        # Vectorized post-processing across all N output channels
        lanes_out = []
        for c in range(N):
            lane = PostProcLane[ACC_W, IN_W](
                clk=io.clk,
                rst=io.rst,
                x=array.psum_out[c],
                bias=io.bias[c],
                shift=io.shift,
                relu_en=io.relu_en,
            )
            lanes_out.append(lane.y)

        # Pipeline valid shift register matching total datapath latency (2*N)
        v_dl = DelayLine[1, sys_lat + 1](
            clk=io.clk,
            rst=io.rst,
            en=Logic[1](1),
            din=io.in_valid,
        )

        # Performance counters
        cycles_r   = Reg[Logic[64]](init=0)
        macs_r     = Reg[Logic[64]](init=0)
        out_rows_r = Reg[Logic[64]](init=0)
        macs_per_row = Logic[64](N * N)

        with io.clk.posedge, io.rst.negedge:
            cycles_r.next   = cycles_r + Logic[64](1)
            macs_r.next     = Mux[64](io.in_valid, macs_r + macs_per_row, macs_r)
            out_rows_r.next = Mux[64](v_dl.dout, out_rows_r + Logic[64](1), out_rows_r)

        io.out_valid = v_dl.dout
        io.out_data  = Array[N, Logic[IN_W]](lanes_out)
        io.cycles    = cycles_r
        io.macs      = macs_r
        io.out_rows  = out_rows_r


# ---------------------------------------------------------------------------
# Golden Reference Helpers (bit-exact signed INT8 arithmetic)
# ---------------------------------------------------------------------------
def to_s(val: int, bits: int) -> int:
    val &= (1 << bits) - 1
    if val >= (1 << (bits - 1)):
        val -= 1 << bits
    return val


def to_u(val: int, bits: int) -> int:
    return val & ((1 << bits) - 1)


def golden_layer(X, W, bias, shift, relu_en, out_w=8):
    M = len(X)
    K = len(W)
    N = len(W[0])
    max_v = (1 << (out_w - 1)) - 1
    min_v = -(1 << (out_w - 1))
    Y = []
    for i in range(M):
        row = []
        for j in range(N):
            acc = bias[j]
            for k in range(K):
                acc += X[i][k] * W[k][j]
            if relu_en and acc < 0:
                acc = 0
            acc = acc >> shift
            if acc > max_v:
                acc = max_v
            elif acc < min_v:
                acc = min_v
            row.append(acc)
        Y.append(row)
    return Y


# ---------------------------------------------------------------------------
# Verification & Demos
# ---------------------------------------------------------------------------
def run_formal_proof():
    print("[1/3] Running Z3 formal verification on PostProcLane[32, 8]...")
    result = PostProcLane[32, 8]().verify(bound=6)
    print(f"      Status: {'PASSED' if result.passed else 'FAILED'}")
    for line in str(result).splitlines():
        print(f"      {line}")
    assert result.passed, "Formal verification failed!"
    print()


def run_mlp_demo(N: int = 8, batch: int = 16):
    """Run a real 2-layer INT8 MLP with overlapped double-buffered weight loading."""
    rng = random.Random(42)
    X  = [[rng.randint(-16, 15) for _ in range(N)] for _ in range(batch)]
    W1 = [[rng.randint(-8, 7) for _ in range(N)] for _ in range(N)]
    B1 = [rng.randint(-200, 200) for _ in range(N)]
    W2 = [[rng.randint(-8, 7) for _ in range(N)] for _ in range(N)]
    B2 = [rng.randint(-200, 200) for _ in range(N)]
    shift1, relu1 = 4, 1
    shift2, relu2 = 5, 0

    H_ref = golden_layer(X, W1, B1, shift1, relu1)
    Y_ref = golden_layer(H_ref, W2, B2, shift2, relu2)

    npu = NexNPU[N, 8, 32]()
    with npu.simulate() as sim:
        io = sim.io
        io.rst = 0
        io.in_valid = 0
        io.w_we = 0
        io.swap_w = 0
        io.act_in = [0] * N
        io.w_data = [0] * N
        io.bias = [0] * N
        io.shift = 0
        io.relu_en = 0
        sim.tick()
        io.rst = 1

        # Preload Layer 1 weights into shadow buffer
        for r in range(N):
            io.w_we = 1
            io.w_row = r
            io.w_data = [to_u(x, 8) for x in W1[r]]
            sim.tick()
        io.w_we = 0
        # Latch Layer 1 shadow -> active
        io.swap_w = 1
        sim.tick()
        io.swap_w = 0

        # Execute Layer 1 while OVERLAPPING Layer 2 weight preload into shadow buffer!
        start_l1 = io.cycles
        io.bias = [to_u(b, 32) for b in B1]
        io.shift = shift1
        io.relu_en = relu1

        H_hw = []
        total_drain = 2 * N + 2
        for t in range(batch + total_drain):
            # Feed activations
            if t < batch:
                io.in_valid = 1
                io.act_in = [to_u(x, 8) for x in X[t]]
            else:
                io.in_valid = 0
                io.act_in = [0] * N

            # Background-load Layer 2 weights during Layer 1 compute!
            if t < N:
                io.w_we = 1
                io.w_row = t
                io.w_data = [to_u(x, 8) for x in W2[t]]
            else:
                io.w_we = 0

            sim.tick()
            if io.out_valid:
                H_hw.append([to_s(v, 8) for v in io.out_data])

        assert H_hw == H_ref, f"Layer 1 mismatch!\nHW: {H_hw[0]}\nRF: {H_ref[0]}"
        l1_cycles = io.cycles - start_l1

        # Instant 1-cycle weight swap to Layer 2!
        io.swap_w = 1
        sim.tick()
        io.swap_w = 0

        start_l2 = io.cycles
        io.bias = [to_u(b, 32) for b in B2]
        io.shift = shift2
        io.relu_en = relu2

        Y_hw = []
        for t in range(batch + total_drain):
            if t < batch:
                io.in_valid = 1
                io.act_in = [to_u(x, 8) for x in H_hw[t]]
            else:
                io.in_valid = 0
                io.act_in = [0] * N

            sim.tick()
            if io.out_valid:
                Y_hw.append([to_s(v, 8) for v in io.out_data])

        assert Y_hw == Y_ref, f"Layer 2 mismatch!\nHW: {Y_hw[0]}\nRF: {Y_ref[0]}"
        l2_cycles = io.cycles - start_l2

        total_macs = int(io.macs)
        compute_cycles = l1_cycles + l2_cycles
        eff_mops = total_macs / compute_cycles
        peak_mops = N * N
        util = 100.0 * eff_mops / peak_mops

        print(f"[2/3] {N}x{N} 2-Layer Signed INT8 MLP (batch={batch}, ReLU + Bias + Requant)")
        print(f"      Bit-exact match: YES ({len(H_hw)} + {len(Y_hw)} output vectors)")
        print(f"      Layer 1 cycles : {l1_cycles}  (Layer 2 weights loaded in background!)")
        print(f"      Layer 2 cycles : {l2_cycles}  (1-cycle shadow->active swap)")
        print(f"      Total MACs     : {total_macs:,} ({peak_mops} MACs/cyc peak)")
        print(f"      Throughput     : {eff_mops:.1f} MACs/cyc ({util:.1f}% systolic util incl. drain)")
        print()


def check_verilog():
    print("[3/3] Exporting SystemVerilog for NexNPU[4, 8, 32]...")
    sv = NexNPU[4, 8, 32]().verilog()
    print(f"      Generated {len(sv):,} chars ({sv.count(chr(10)):,} lines) of SystemVerilog OK")


if __name__ == "__main__":
    if "--verilog" in sys.argv:
        print(NexNPU[4, 8, 32]().verilog())
        sys.exit(0)

    run_formal_proof()
    run_mlp_demo(N=4, batch=16)
    run_mlp_demo(N=8, batch=16)
    check_verilog()
