"""
RV32I + Hardware GPU SoC
========================

A self-contained RV32I RISC-V System-on-Chip written in NexHDL featuring:

  * **Union-based instruction decoder** (`RVInst`) overlaying R/I/S/B/U/J formats
  * **Single-cycle RV32I core** wired with a `Wire[Datapath]()` feedback bus
  * **PEP 695 generics + `Param` validators** for RAM & framebuffer dimensions
  * **Custom Hardware 2D Pixel GPU** (`GpuBlitter`) with a real busy/ready
    state machine supporting `CLEAR`, `PLOT`, and `FILL_RECT` commands
  * **Hardware Console MMIO** (`0x110000`) for character output from firmware
  * **Built-in Python RV32I assembler** — no external RISC-V toolchain needed!
  * **Real-time ANSI half-block CRT renderer** displaying the hardware VRAM

Memory Map:
  0x000000 - 0x003FFF : 16 KiB Unified RAM (instructions + data/stack)
  0x110000            : Console UART TX (write byte -> prints character)
  0x200000            : GPU X register      (write)
  0x200004            : GPU Y register      (write)
  0x200008            : GPU W register      (write, for FILL_RECT)
  0x20000C            : GPU H register      (write, for FILL_RECT)
  0x200010            : GPU COLOR register  (write, 8-bit RRRGGGBB)
  0x200014            : GPU CMD register    (write: 1=PLOT, 2=FILL_RECT, 3=CLEAR)
                        GPU STATUS register (read: bit 0 = busy)
  0x210000            : Framebuffer VRAM (read/write directly via GPU)

Run from anywhere:
  python examples/RV32I/rv32i_gpu_soc.py
"""

from nexhdl import *


# =============================================================================
# 1. Parameter Validators
# =============================================================================

PowerOfTwo = Param[int](
    lambda x: x > 0 and (x & (x - 1)) == 0,
    "Must be a positive power of two",
)
PositiveInt = Param[int](
    lambda x: x > 0,
    "Must be a positive integer",
)


# =============================================================================
# 2. Types: Union Instruction Decoder & Composite Structs
# =============================================================================

class RType(Struct):
    funct7: Logic[7]
    rs2:    Logic[5]
    rs1:    Logic[5]
    funct3: Logic[3]
    rd:     Logic[5]
    opcode: Logic[7]


class IType(Struct):
    imm:    Logic[12]
    rs1:    Logic[5]
    funct3: Logic[3]
    rd:     Logic[5]
    opcode: Logic[7]


class UType(Struct):
    imm:    Logic[20]
    rd:     Logic[5]
    opcode: Logic[7]


class RVInst(Union):
    """Untagged union giving typed views over the same 32-bit instruction."""
    raw: Logic[32]
    r:   RType
    i:   IType
    u:   UType

    def op(self):
        return self.raw[2:7]

    def rd(self):
        return self.r.rd

    def rs1(self):
        return self.r.rs1

    def rs2(self):
        return self.r.rs2

    def funct3(self):
        return self.r.funct3

    def imm_i(self):
        return self.i.imm.sext(32)

    def imm_s(self):
        return (self.raw[25:32] @ self.raw[7:12]).sext(32)

    def imm_u(self):
        return self.u.imm @ Logic[12](0)

    def imm_b(self):
        return (
            self.raw[31] @ self.raw[7] @ self.raw[25:31] @ self.raw[8:12] @ Logic[1](0)
        ).sext(32)

    def imm_j(self):
        return (
            self.raw[31] @ self.raw[12:20] @ self.raw[20] @ self.raw[21:31] @ Logic[1](0)
        ).sext(32)


class GpuCmd(Struct):
    """Command packet sent from CPU MMIO decode to the hardware blitter."""
    valid: Logic[1]
    op:    Logic[2]   # 1=PLOT, 2=FILL_RECT, 3=CLEAR
    x:     Logic[8]
    y:     Logic[8]
    w:     Logic[8]
    h:     Logic[8]
    color: Logic[8]   # 3-3-2 RGB


# =============================================================================
# 3. RV32I Submodules
# =============================================================================

class ALU[WIDTH: PositiveInt](Module):
    rs1:   INPUT[Logic[WIDTH]]
    rs2:   INPUT[Logic[WIDTH]]
    inst:  INPUT[Logic[32]]
    out:   OUTPUT[Logic[WIDTH]]
    taken: OUTPUT[Logic[1]]

    def build(self, io):
        sel = io.inst[30]
        func = io.inst[12:15]
        imm_i = io.inst[20:32]

        rs1 = io.rs1
        rs2_imm = Mux[WIDTH](io.inst[5], io.rs2, imm_i.sext(WIDTH))
        shamt_bits = (WIDTH - 1).bit_length()
        shamt = rs2_imm[0:shamt_bits].zext(WIDTH)

        add_sub = Mux[WIDTH](sel & io.inst[5], rs1 - rs2_imm, rs1 + rs2_imm)
        sll = rs1 << shamt
        slt = (rs1.si < rs2_imm.si).zext(WIDTH)
        sltu = (rs1 < rs2_imm).zext(WIDTH)
        xor = rs1 ^ rs2_imm
        sra_srl = Mux[WIDTH](sel, rs1.si >> shamt, rs1 >> shamt)
        or_ = rs1 | rs2_imm
        and_ = rs1 & rs2_imm

        io.out = Array[8, WIDTH]([add_sub, sll, slt, sltu, xor, sra_srl, or_, and_])[func]

        beq = rs1 == rs2_imm
        blt = slt[0]
        bltu = sltu[0]
        io.taken = Array[8, 1]([beq, ~beq, 0, 0, blt, ~blt, bltu, ~bltu])[func]


class PC(Module):
    clk:   INPUT[Clock]
    rst:   INPUT[Reset]
    rs1:   INPUT[Logic[32]]
    inst:  INPUT[Logic[32]]
    taken: INPUT[Logic[1]]
    out:   OUTPUT[Logic[32]]

    def build(self, io):
        inst = RVInst(raw=io.inst)
        pc = Reg[Logic[32]](init=0)

        branch = pc + inst.imm_b()
        target = io.rs1 + inst.imm_i()
        jalr = target[1:32] @ Logic[1](0)
        jal = pc + inst.imm_j()
        nxt = pc + 4

        b_next = Mux[Logic[32]](io.taken, branch, nxt)
        pc_map = Map[5, Logic[32]](
            (0b11000, b_next),
            (0b11001, jalr),
            (0b11011, jal),
            default=nxt,
        )

        with io.clk.posedge, io.rst.negedge:
            pc.next = pc_map[inst.op()]

        io.out = pc


class RegFile(Module):
    clk:  INPUT[Clock]
    rst:  INPUT[Reset]
    inst: INPUT[Logic[32]]
    mem:  INPUT[Logic[32]]
    alu:  INPUT[Logic[32]]
    csr:  INPUT[Logic[32]]
    pc:   INPUT[Logic[32]]
    rs1:  OUTPUT[Logic[32]]
    rs2:  OUTPUT[Logic[32]]

    def build(self, io):
        inst = RVInst(raw=io.inst)
        opcode = inst.op()
        rd = inst.rd()
        imm_u = inst.imm_u()

        we = (opcode != 0b11000) & (opcode != 0b01000) & (opcode != 0b00011) & (rd != 0)

        data_map = Map[5, Logic[32]](
            (0b00000, io.mem),
            (0b01100, io.alu),
            (0b00100, io.alu),
            (0b01101, imm_u),
            (0b00101, io.pc + imm_u),
            (0b11011, io.pc + 4),
            (0b11001, io.pc + 4),
            (0b11100, io.csr),
            default=0,
        )

        regs = Mem[32, Logic[32]](name="REGS")
        with io.clk.posedge, io.rst.negedge:
            regs.write(rd, data_map[opcode], we)

        io.rs1 = Mux[Logic[32]](inst.rs1() == 0, Logic[32](0), regs[inst.rs1()])
        io.rs2 = Mux[Logic[32]](inst.rs2() == 0, Logic[32](0), regs[inst.rs2()])


class CSR(Module):
    clk:  INPUT[Clock]
    rst:  INPUT[Reset]
    inst: INPUT[Logic[32]]
    out:  OUTPUT[Logic[32]]

    def build(self, io):
        cycles = Reg[Logic[64]](init=0)
        with io.clk.posedge, io.rst.negedge:
            cycles.next = cycles + 1

        csr_map = Map[12, Logic[32]](
            (0xC00, cycles[0:32]),
            (0xC02, cycles[0:32]),
            (0xC80, cycles[32:64]),
            (0xC82, cycles[32:64]),
            default=0,
        )
        io.out = csr_map[io.inst[20:32]]


class DualPortRAM[WORDS: PowerOfTwo](Module):
    clk:   INPUT[Clock]
    rst:   INPUT[Reset]
    we:    INPUT[Logic[1]]
    wdata: INPUT[Logic[32]]
    addr0: INPUT[Logic[32]]
    addr1: INPUT[Logic[32]]
    out0:  OUTPUT[Logic[32]]
    out1:  OUTPUT[Logic[32]]

    def build(self, io):
        aw = clog2(WORDS)
        mem = Mem[WORDS, Logic[32]](name="RAM")
        with io.clk.posedge, io.rst.negedge:
            mem.write(io.addr1[2 : aw + 2], io.wdata, io.we)

        io.out0 = mem[io.addr0[2 : aw + 2]]
        io.out1 = mem[io.addr1[2 : aw + 2]]


class LSU(Module):
    rs1:       INPUT[Logic[32]]
    rs2:       INPUT[Logic[32]]
    inst:      INPUT[Logic[32]]
    mem_rdata: INPUT[Logic[32]]
    out:       OUTPUT[Logic[32]]
    mem_addr:  OUTPUT[Logic[32]]
    mem_wdata: OUTPUT[Logic[32]]
    mem_we:    OUTPUT[Logic[1]]

    def build(self, io):
        inst = RVInst(raw=io.inst)
        op = inst.funct3()
        is_store = inst.op() == 0b01000

        addr = io.rs1 + Mux[Logic[32]](is_store, inst.imm_s(), inst.imm_i())
        shift = addr[0:2].zext(32) << 3

        base_mask = Array[4, Logic[32]]([0xFF, 0xFFFF, 0xFFFFFFFF, 0])[op[0:2]]
        full_mask = base_mask << shift

        io.mem_wdata = (io.mem_rdata & ~full_mask) | ((io.rs2 << shift) & full_mask)
        io.mem_addr = addr
        io.mem_we = is_store

        aligned = io.mem_rdata >> shift
        io.out = Array[8, Logic[32]]([
            aligned[0:8].sext(32),   # LB
            aligned[0:16].sext(32),  # LH
            aligned,                 # LW
            0,
            aligned[0:8].zext(32),   # LBU
            aligned[0:16].zext(32),  # LHU
            0,
            0,
        ])[op]


# =============================================================================
# 4. Custom Hardware 2D Pixel GPU (Blitter + VRAM)
# =============================================================================

class GpuBlitter[FB_W: PositiveInt, FB_H: PositiveInt](Module):
    """
    A tiny hardware 2D graphics accelerator with a real FSM.

    Commands (cmd.op):
      1 = PLOT      : write pixel (x, y) = color   (1 cycle)
      2 = FILL_RECT : fill [x..x+w-1, y..y+h-1]    (w * h cycles)
      3 = CLEAR     : clear entire FB to color     (FB_W * FB_H cycles)
    """
    clk:  INPUT[Clock]
    rst:  INPUT[Reset]
    cmd:  INPUT[GpuCmd]
    busy: OUTPUT[Logic[1]]

    def build(self, io):
        fb_size = FB_W * FB_H
        aw = max(1, clog2(fb_size))

        # Active command state machine
        active = Reg[Logic[1]](init=0)
        cur_x = Reg[Logic[8]](init=0)
        cur_y = Reg[Logic[8]](init=0)
        min_x = Reg[Logic[8]](init=0)
        max_x = Reg[Logic[8]](init=0)
        max_y = Reg[Logic[8]](init=0)
        color = Reg[Logic[8]](init=0)

        # Compute write address: y * FB_W + x
        y_ext = cur_y.zext(16)
        x_ext = cur_x.zext(16)
        pix_addr = y_ext * Logic[16](FB_W) + x_ext

        in_bounds = (cur_x < FB_W) & (cur_y < FB_H)
        do_write = active & in_bounds

        vram = Mem[fb_size, Logic[8]](name="VRAM")
        with io.clk.posedge, io.rst.negedge:
            vram.write(pix_addr[0:aw], color, do_write)

        # Advance FSM cursor
        at_end_x = cur_x >= max_x
        at_end_y = cur_y >= max_y
        done = at_end_x & at_end_y

        next_x = Mux[Logic[8]](at_end_x, min_x, cur_x + 1)
        next_y = Mux[Logic[8]](at_end_x, cur_y + 1, cur_y)

        # Accept a new command when idle and cmd.valid == 1
        start = (~active) & io.cmd.valid & (io.cmd.op != 0)
        is_plot = io.cmd.op == 1
        is_clear = io.cmd.op == 3

        s_x = Mux[Logic[8]](is_clear, Logic[8](0), io.cmd.x)
        s_y = Mux[Logic[8]](is_clear, Logic[8](0), io.cmd.y)

        rect_w = Mux[Logic[8]](io.cmd.w == 0, Logic[8](1), io.cmd.w)
        rect_h = Mux[Logic[8]](io.cmd.h == 0, Logic[8](1), io.cmd.h)

        s_max_x = Mux[Logic[8]](
            is_clear,
            Logic[8](FB_W - 1),
            Mux[Logic[8]](is_plot, io.cmd.x, io.cmd.x + rect_w - 1),
        )
        s_max_y = Mux[Logic[8]](
            is_clear,
            Logic[8](FB_H - 1),
            Mux[Logic[8]](is_plot, io.cmd.y, io.cmd.y + rect_h - 1),
        )

        with io.clk.posedge, io.rst.negedge:
            active.next = Mux[Logic[1]](
                active,
                ~done,
                start,
            )
            cur_x.next = Mux[Logic[8]](active, next_x, Mux[Logic[8]](start, s_x, cur_x))
            cur_y.next = Mux[Logic[8]](active, next_y, Mux[Logic[8]](start, s_y, cur_y))
            min_x.next = Mux[Logic[8]](start, s_x, min_x)
            max_x.next = Mux[Logic[8]](start, s_max_x, max_x)
            max_y.next = Mux[Logic[8]](start, s_max_y, max_y)
            color.next = Mux[Logic[8]](start, io.cmd.color, color)

        io.busy = active


# =============================================================================
# 5. Top-Level SoC: RV32I Core + Console MMIO + Hardware GPU
# =============================================================================

class RV32IGpuSoC[RAM_WORDS: PowerOfTwo, FB_W: PositiveInt, FB_H: PositiveInt](Module):
    clk:       INPUT[Clock]
    rst:       INPUT[Reset]

    # Console TX output
    tx_valid:  OUTPUT[Logic[1]]
    tx_data:   OUTPUT[Logic[8]]

    # Debug / Telemetry
    pc:        OUTPUT[Logic[32]]
    gpu_busy:  OUTPUT[Logic[1]]
    cycles:    OUTPUT[Logic[32]]

    def build(self, io):
        class Datapath(Struct):
            pc:        Logic[32]
            inst:      Logic[32]
            taken:     Logic[1]
            rs1:       Logic[32]
            rs2:       Logic[32]
            alu:       Logic[32]
            csr:       Logic[32]
            mem_load:  Logic[32]
            lsu_addr:  Logic[32]
            lsu_wdata: Logic[32]
            lsu_we:    Logic[1]
            ram_rdata: Logic[32]
            gpu_busy:  Logic[1]

        dp = Wire[Datapath]()

        pc = PC(clk=io.clk, rst=io.rst, rs1=dp.rs1, inst=dp.inst, taken=dp.taken)
        ram = DualPortRAM[RAM_WORDS](
            clk=io.clk, rst=io.rst,
            addr0=pc.out, addr1=dp.lsu_addr,
            wdata=dp.lsu_wdata, we=dp.lsu_we,
        )
        rf = RegFile(
            clk=io.clk, rst=io.rst,
            inst=dp.inst, mem=dp.mem_load, alu=dp.alu, csr=dp.csr, pc=dp.pc,
        )
        alu = ALU[32](rs1=dp.rs1, rs2=dp.rs2, inst=dp.inst)
        lsu = LSU(rs1=dp.rs1, rs2=dp.rs2, inst=dp.inst, mem_rdata=dp.ram_rdata)
        csr = CSR(clk=io.clk, rst=io.rst, inst=dp.inst)

        # Decode MMIO accesses
        inst = RVInst(raw=dp.inst)
        is_store = inst.op() == 0b01000
        is_load = inst.op() == 0b00000
        addr = dp.lsu_addr

        # Console TX MMIO (0x110000)
        tx_we = is_store & (addr == 0x110000)
        io.tx_valid = tx_we
        io.tx_data = dp.rs2[0:8]

        # GPU MMIO registers (0x200000 - 0x200014)
        gpu_x = Reg[Logic[8]](init=0)
        gpu_y = Reg[Logic[8]](init=0)
        gpu_w = Reg[Logic[8]](init=1)
        gpu_h = Reg[Logic[8]](init=1)
        gpu_col = Reg[Logic[8]](init=0)

        with io.clk.posedge, io.rst.negedge:
            gpu_x.next = Mux[Logic[8]](is_store & (addr == 0x200000), dp.rs2[0:8], gpu_x)
            gpu_y.next = Mux[Logic[8]](is_store & (addr == 0x200004), dp.rs2[0:8], gpu_y)
            gpu_w.next = Mux[Logic[8]](is_store & (addr == 0x200008), dp.rs2[0:8], gpu_w)
            gpu_h.next = Mux[Logic[8]](is_store & (addr == 0x20000C), dp.rs2[0:8], gpu_h)
            gpu_col.next = Mux[Logic[8]](is_store & (addr == 0x200010), dp.rs2[0:8], gpu_col)

        cmd_strobe = is_store & (addr == 0x200014)
        status_rd = is_load & (addr == 0x200014)

        gpu = GpuBlitter[FB_W, FB_H](
            clk=io.clk,
            rst=io.rst,
            cmd=GpuCmd(
                valid=cmd_strobe,
                op=dp.rs2[0:2],
                x=gpu_x,
                y=gpu_y,
                w=gpu_w,
                h=gpu_h,
                color=gpu_col,
            ),
        )

        # Close the datapath loop
        dp.assign = Datapath(
            pc=pc.out,
            inst=ram.out0,
            taken=alu.taken,
            rs1=rf.rs1,
            rs2=rf.rs2,
            alu=alu.out,
            csr=csr.out,
            mem_load=Mux[Logic[32]](status_rd, gpu.busy.zext(32), lsu.out),
            lsu_addr=lsu.mem_addr,
            lsu_wdata=lsu.mem_wdata,
            lsu_we=lsu.mem_we & (lsu.mem_addr < 0x100000),
            ram_rdata=ram.out1,
            gpu_busy=gpu.busy,
        )

        io.pc = dp.pc
        io.gpu_busy = dp.gpu_busy
        io.cycles = dp.csr


# =============================================================================
# 6. Tiny Self-Contained RV32I Assembler
# =============================================================================

class RV32IAsm:
    """Minimal two-pass RV32I assembler so this example needs no toolchain."""

    def __init__(self):
        self.ops = []
        self.labels = {}

    def _pc(self):
        return len(self.ops) * 4

    def label(self, name):
        self.labels[name] = self._pc()

    @staticmethod
    def _r(funct7, rs2, rs1, funct3, rd, op=0x33):
        return ((funct7 & 0x7F) << 25) | ((rs2 & 0x1F) << 20) | ((rs1 & 0x1F) << 15) | \
               ((funct3 & 0x7) << 12) | ((rd & 0x1F) << 7) | (op & 0x7F)

    @staticmethod
    def _i(imm, rs1, funct3, rd, op=0x13):
        return ((imm & 0xFFF) << 20) | ((rs1 & 0x1F) << 15) | ((funct3 & 0x7) << 12) | \
               ((rd & 0x1F) << 7) | (op & 0x7F)

    @staticmethod
    def _s(imm, rs2, rs1, funct3, op=0x23):
        imm &= 0xFFF
        return (((imm >> 5) & 0x7F) << 25) | ((rs2 & 0x1F) << 20) | ((rs1 & 0x1F) << 15) | \
               ((funct3 & 0x7) << 12) | ((imm & 0x1F) << 7) | (op & 0x7F)

    @staticmethod
    def _u(imm, rd, op):
        return (imm & 0xFFFFF000) | ((rd & 0x1F) << 7) | (op & 0x7F)

    @staticmethod
    def _b(off, rs2, rs1, funct3):
        o = off & 0x1FFF
        return (((o >> 12) & 1) << 31) | (((o >> 5) & 0x3F) << 25) | \
               ((rs2 & 0x1F) << 20) | ((rs1 & 0x1F) << 15) | ((funct3 & 0x7) << 12) | \
               (((o >> 1) & 0xF) << 8) | (((o >> 11) & 1) << 7) | 0x63

    @staticmethod
    def _j(off, rd):
        o = off & 0x1FFFFF
        return (((o >> 20) & 1) << 31) | (((o >> 1) & 0x3FF) << 21) | \
               (((o >> 11) & 1) << 20) | (((o >> 12) & 0xFF) << 12) | \
               ((rd & 0x1F) << 7) | 0x6F

    # Integer ALU
    def addi(self, rd, rs1, imm): self.ops.append(self._i(imm, rs1, 0, rd))
    def xori(self, rd, rs1, imm): self.ops.append(self._i(imm, rs1, 4, rd))
    def ori(self, rd, rs1, imm):  self.ops.append(self._i(imm, rs1, 6, rd))
    def andi(self, rd, rs1, imm): self.ops.append(self._i(imm, rs1, 7, rd))
    def slli(self, rd, rs1, sh):  self.ops.append(self._i(sh, rs1, 1, rd))
    def srli(self, rd, rs1, sh):  self.ops.append(self._i(sh, rs1, 5, rd))
    def add(self, rd, rs1, rs2):  self.ops.append(self._r(0, rs2, rs1, 0, rd))
    def sub(self, rd, rs1, rs2):  self.ops.append(self._r(0x20, rs2, rs1, 0, rd))
    def xor(self, rd, rs1, rs2):  self.ops.append(self._r(0, rs2, rs1, 4, rd))
    def or_(self, rd, rs1, rs2):  self.ops.append(self._r(0, rs2, rs1, 6, rd))
    def and_(self, rd, rs1, rs2): self.ops.append(self._r(0, rs2, rs1, 7, rd))
    def lui(self, rd, imm20):     self.ops.append(self._u(imm20, rd, 0x37))
    def lw(self, rd, rs1, imm=0): self.ops.append(self._i(imm, rs1, 2, rd, 0x03))
    def sw(self, rs2, rs1, imm=0): self.ops.append(self._s(imm, rs2, rs1, 2, 0x23))

    def li(self, rd, val):
        val &= 0xFFFFFFFF
        hi = (val + 0x800) & 0xFFFFF000
        lo = val - hi
        if hi == 0:
            self.addi(rd, 0, lo)
        else:
            self.lui(rd, hi)
            if lo != 0:
                self.addi(rd, rd, lo)

    # Control flow (resolved in build())
    def beq(self, rs1, rs2, lbl): self.ops.append(("B", 0, rs1, rs2, lbl))
    def bne(self, rs1, rs2, lbl): self.ops.append(("_B", 1, rs1, rs2, lbl))
    def blt(self, rs1, rs2, lbl): self.ops.append(("B", 4, rs1, rs2, lbl))
    def bge(self, rs1, rs2, lbl): self.ops.append(("B", 5, rs1, rs2, lbl))
    def jal(self, rd, lbl):       self.ops.append(("J", rd, lbl))
    def j(self, lbl):             self.jal(0, lbl)

    def build(self):
        out = []
        for idx, op in enumerate(self.ops):
            pc = idx * 4
            if isinstance(op, int):
                out.append(op)
            elif op[0] in ("B", "_B"):
                _, f3, rs1, rs2, lbl = op
                out.append(self._b(self.labels[lbl] - pc, rs2, rs1, f3))
            elif op[0] == "J":
                _, rd, lbl = op
                out.append(self._j(self.labels[lbl] - pc, rd))
        return out


# =============================================================================
# 7. Firmware Written in RV32I Assembly!
#    Draws an animated RGB plasma + Sierpinski accent + bouncing hardware
#    FILL_RECT box by issuing commands to the custom GPU MMIO accelerator.
# =============================================================================

def build_demo_firmware(fb_w: int, fb_h: int):
    """
    Register conventions:
      x1  = UART TX addr (0x110000)
      x2  = GPU base addr (0x200000)
      x3  = frame counter (t)
      x4  = x cursor
      x5  = y cursor
      x6  = temp / color
      x7  = temp2
      x8  = FB_W
      x9  = FB_H
      x10 = CMD constant
      x11 = box_x
      x12 = box_y
      x13 = box_dx
      x14 = box_dy
      x15 = status / temp
    """
    a = RV32IAsm()
    a.li(1, 0x110000)
    a.li(2, 0x200000)
    a.addi(8, 0, fb_w)
    a.addi(9, 0, fb_h)

    # Print boot banner over UART MMIO
    for ch in "RV32I+GPU OK\n":
        a.addi(6, 0, ord(ch))
        a.sw(6, 1, 0)

    # Clear screen to deep navy (RGB 3-3-2: 0b000_000_01 = 0x01)
    a.addi(6, 0, 0x01)
    a.sw(6, 2, 0x10)      # COLOR
    a.addi(10, 0, 3)      # CMD = CLEAR
    a.sw(10, 2, 0x14)
    a.label("wait_clear")
    a.lw(15, 2, 0x14)
    a.bne(15, 0, "wait_clear")

    # Initialize bouncing box
    a.addi(11, 0, 4)      # box_x = 4
    a.addi(12, 0, 3)      # box_y = 3
    a.addi(13, 0, 1)      # box_dx = +1
    a.addi(14, 0, 1)      # box_dy = +1

    # --- Render Loop: draw one full frame of (Sierpinski XOR + plasma) + box ---
    a.label("frame_loop")
    a.addi(5, 0, 0)       # y = 0

    a.label("y_loop")
    a.addi(4, 0, 0)       # x = 0

    a.label("x_loop")
    # Classic retro XOR + shift color synthesis in pure RV32I ALU ops!
    # r = ((x + t) ^ y) >> 2  & 0x7
    # g = ((x ^ (y + t)) >> 1) & 0x7
    # b = ((x + y + t) >> 3)   & 0x3
    a.add(6, 4, 3)        # x + t
    a.xor(6, 6, 5)        # (x + t) ^ y
    a.srli(6, 6, 2)
    a.andi(6, 6, 0x7)
    a.slli(6, 6, 5)       # R << 5

    a.add(7, 5, 3)        # y + t
    a.xor(7, 4, 7)        # x ^ (y + t)
    a.srli(7, 7, 1)
    a.andi(7, 7, 0x7)
    a.slli(7, 7, 2)       # G << 2
    a.or_(6, 6, 7)

    a.add(7, 4, 5)
    a.add(7, 7, 3)
    a.srli(7, 7, 3)
    a.andi(7, 7, 0x3)     # B
    a.or_(6, 6, 7)

    # Highlight Sierpinski pixels (x & y == 0) in bright amber!
    a.and_(7, 4, 5)
    a.bne(7, 0, "not_sierp")
    a.addi(6, 0, 0xFC)    # bright yellow/gold
    a.label("not_sierp")

    # Wait for GPU idle, then PLOT(x, y, color)
    a.label("wait_plot")
    a.lw(15, 2, 0x14)
    a.bne(15, 0, "wait_plot")

    a.sw(4, 2, 0x00)      # X
    a.sw(5, 2, 0x04)      # Y
    a.sw(6, 2, 0x10)      # COLOR
    a.addi(10, 0, 1)      # CMD = PLOT
    a.sw(10, 2, 0x14)

    a.addi(4, 4, 1)       # x++
    a.blt(4, 8, "x_loop")

    a.addi(5, 5, 1)       # y++
    a.blt(5, 9, "y_loop")

    # Draw a bright 4x3 bouncing rectangle using hardware FILL_RECT!
    a.label("wait_rect")
    a.lw(15, 2, 0x14)
    a.bne(15, 0, "wait_rect")

    a.sw(11, 2, 0x00)     # X = box_x
    a.sw(12, 2, 0x04)     # Y = box_y
    a.addi(6, 0, 4)
    a.sw(6, 2, 0x08)      # W = 4
    a.addi(6, 0, 3)
    a.sw(6, 2, 0x0C)      # H = 3
    a.addi(6, 0, 0xFF)    # White
    a.sw(6, 2, 0x10)      # COLOR
    a.addi(10, 0, 2)      # CMD = FILL_RECT
    a.sw(10, 2, 0x14)

    a.label("wait_rect_done")
    a.lw(15, 2, 0x14)
    a.bne(15, 0, "wait_rect_done")

    # Print '.' to UART to signal frame complete
    a.addi(6, 0, ord("."))
    a.sw(6, 1, 0)

    # Update bouncing box position & bounce off edges
    a.add(11, 11, 13)     # box_x += dx
    a.add(12, 12, 14)     # box_y += dy

    a.addi(6, 0, fb_w - 4)
    a.blt(11, 6, "chk_x0")
    a.sub(13, 0, 13)
    a.label("chk_x0")
    a.bge(11, 0, "chk_yhi")
    a.sub(13, 0, 13)
    a.addi(11, 0, 0)

    a.label("chk_yhi")
    a.addi(6, 0, fb_h - 3)
    a.blt(12, 6, "chk_y0")
    a.sub(14, 0, 14)
    a.label("chk_y0")
    a.bge(12, 0, "next_frame")
    a.sub(14, 0, 14)
    a.addi(12, 0, 0)

    a.label("next_frame")
    a.addi(3, 3, 2)       # t += 2
    a.j("frame_loop")

    return a.build()


# =============================================================================
# 8. ANSI Half-Block CRT Renderer
# =============================================================================

def rgb332_to_rgb(c: int):
    r = ((c >> 5) & 0x7) * 255 // 7
    g = ((c >> 2) & 0x7) * 255 // 7
    b = (c & 0x3) * 255 // 3
    return r, g, b


def render_vram_ansi(vram, w: int, h: int) -> str:
    """Render 2 vertical pixels per terminal row using '▀' and 24-bit ANSI."""
    lines = ["+" + "─" * w + "+"]
    for y in range(0, h, 2):
        row = ["│"]
        for x in range(w):
            tr, tg, tb = rgb332_to_rgb(vram[y * w + x])
            if y + 1 < h:
                br, bg, bb = rgb332_to_rgb(vram[(y + 1) * w + x])
            else:
                br, bg, bb = 0, 0, 0
            row.append(f"\x1b[38;2;{tr};{tg};{tb}m\x1b[48;2;{br};{bg};{bb}m▀")
        row.append("\x1b[0m│")
        lines.append("".join(row))
    lines.append("+" + "─" * w + "+")
    return "\n".join(lines)


# =============================================================================
# 9. Main: Compile, Simulate, and Display!
# =============================================================================

def main():
    FB_W, FB_H = 32, 16
    RAM_WORDS = 4096

    soc = RV32IGpuSoC[RAM_WORDS, FB_W, FB_H]()
    program = build_demo_firmware(FB_W, FB_H)
    print(f"Assembled {len(program)} RV32I instructions ({len(program) * 4} bytes).")

    with soc.simulate() as sim:
        sim.memories["RAM"][: len(program)] = program

        io = sim.io
        io.rst = 0
        sim.tick()
        io.rst = 1

        uart_buf = []
        frames_rendered = 0
        target_frames = 3
        total_cycles = 0

        for _ in range(120_000):
            if io.tx_valid:
                ch = chr(io.tx_data)
                uart_buf.append(ch)
                if ch == ".":
                    frames_rendered += 1
                    print(f"\nFrame {frames_rendered}  (cycle {total_cycles}):")
                    print(render_vram_ansi(sim.memories["VRAM"][: FB_W * FB_H], FB_W, FB_H))
                    if frames_rendered >= target_frames:
                        break
            sim.tick()
            total_cycles += 1

        print("\nUART output:", repr("".join(uart_buf)))
        print(f"Completed {frames_rendered} frames in {total_cycles} clock cycles.")
        assert frames_rendered == target_frames, "Expected firmware to render all frames!"


if __name__ == "__main__":
    main()
