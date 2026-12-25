import os
import sys
from nexhdl import (
    Module,
    INPUT,
    OUTPUT,
    Logic,
    Clock,
    Reset,
    Reg,
    Wire,
    Mux,
    Map,
    Mem,
    Array,
    clog2,
)

# ---------------------------------------------------------------------------
# Changes vs. the original (see comments tagged [OPT]):
#   1. Branches no longer need a second 8-cycle pass (S_PC_BR removed).
#      pc+4 and the branch target are computed in parallel during S_EXEC
#      (two tiny serial adders); the target is collected in addr_sr, which
#      is idle for branches, and swapped into pc on the last nibble if the
#      branch is taken.            Branch: 17 -> 9 cycles.
#   2. S_SHIFT exits as soon as the *next* remaining count is zero
#      (saves one cycle per shift).
#   3. instret now counts retired instructions (was off by one).
#   4. Self-test extended: all 6 branch types (taken/not taken), backward
#      branch, AUIPC/JALR, SRA/SRL/SLL with long and short shift amounts,
#      SLT/SLTU, LB/LH/LBU/LHU, and sub-word store. Cycle count is printed.
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# 4-bit Nibble Immediate Generator (I, S, U, B, J)
# ---------------------------------------------------------------------------
class ImmGen4(Module):
    inst: INPUT[Logic[32]]
    nib:  INPUT[Logic[3]]
    fmt:  INPUT[Logic[3]]  # 0=I, 1=S, 2=U, 3=B, 4=J

    out:  OUTPUT[Logic[4]]

    def build(self, io):
        sign = io.inst[31].replicate(4)

        imm_i = Map[3, Logic[4]](
            (0, io.inst[20:24]),
            (1, io.inst[24:28]),
            (2, io.inst[28:32]),
            default=sign,
        )[io.nib]

        imm_s = Map[3, Logic[4]](
            (0, io.inst[7:11]),
            (1, io.inst[25:28] @ io.inst[11]),
            (2, io.inst[28:32]),
            default=sign,
        )[io.nib]

        imm_u = Map[3, Logic[4]](
            (3, io.inst[12:16]),
            (4, io.inst[16:20]),
            (5, io.inst[20:24]),
            (6, io.inst[24:28]),
            (7, io.inst[28:32]),
            default=Logic[4](0),
        )[io.nib]

        imm_b = Map[3, Logic[4]](
            (0, io.inst[8:11] @ Logic[1](0)),
            (1, io.inst[25:28] @ io.inst[11]),
            (2, io.inst[7] @ io.inst[28:31]),
            default=sign,
        )[io.nib]

        imm_j = Map[3, Logic[4]](
            (0, io.inst[21:24] @ Logic[1](0)),
            (1, io.inst[24:28]),
            (2, io.inst[20] @ io.inst[28:31]),
            (3, io.inst[12:16]),
            (4, io.inst[16:20]),
            default=sign,
        )[io.nib]

        io.out = Map[3, Logic[4]](
            (0, imm_i),
            (1, imm_s),
            (2, imm_u),
            (3, imm_b),
            (4, imm_j),
            default=Logic[4](0),
        )[io.fmt]


# ---------------------------------------------------------------------------
# 4-bit Nibble ALU
# ---------------------------------------------------------------------------
class ALU4(Module):
    a:        INPUT[Logic[4]]
    b:        INPUT[Logic[4]]
    carry_in: INPUT[Logic[1]]
    eq_in:    INPUT[Logic[1]]
    funct3:   INPUT[Logic[3]]
    is_sub:   INPUT[Logic[1]]

    res:         OUTPUT[Logic[4]]
    carry_out:   OUTPUT[Logic[1]]
    eq_out:      OUTPUT[Logic[1]]
    lt_signed:   OUTPUT[Logic[1]]
    lt_unsigned: OUTPUT[Logic[1]]

    def build(self, io):
        b_eff = Mux[4](io.is_sub, ~io.b, io.b)
        sum5 = io.a.zext(5) + b_eff.zext(5) + io.carry_in.zext(5)
        sum4 = sum5[0:4]
        cout = sum5[4]

        # Valid on nibble 7 (MSB nibble) after 8-nibble subtraction
        sign_a = io.a[3]
        sign_b = io.b[3]
        sign_d = sum4[3]
        ovf = (sign_a ^ sign_b) & (sign_a ^ sign_d)

        io.carry_out = cout
        io.eq_out = io.eq_in & (io.a == io.b)
        io.lt_signed = sign_d ^ ovf
        io.lt_unsigned = ~cout

        io.res = Map[3, Logic[4]](
            (0b000, sum4),
            (0b010, Logic[4](0)),  # SLT: LSB written in S_SLT_WB
            (0b011, Logic[4](0)),  # SLTU: LSB written in S_SLT_WB
            (0b100, io.a ^ io.b),
            (0b110, io.a | io.b),
            (0b111, io.a & io.b),
            default=sum4,
        )[io.funct3]


# ---------------------------------------------------------------------------
# Dual-Port 32-bit Word RAM (matching examples/RV32I/lsu.py)
# ---------------------------------------------------------------------------
class RAM[SIZE: int](Module):
    clk:   INPUT[Clock]
    rst:   INPUT[Reset]
    we:    INPUT[Logic[1]]
    wdata: INPUT[Logic[32]]
    addr0: INPUT[Logic[32]]
    addr1: INPUT[Logic[32]]

    out0:  OUTPUT[Logic[32]]
    out1:  OUTPUT[Logic[32]]

    def build(self, io):
        mem = Mem[SIZE, Logic[32]](name="RAM")
        aw = clog2(SIZE)

        with io.clk.posedge, io.rst.negedge:
            mem.write(io.addr1[2 : aw + 2], io.wdata, io.we)

        io.out0 = mem[io.addr0[2 : aw + 2]]
        io.out1 = mem[io.addr1[2 : aw + 2]]


# ---------------------------------------------------------------------------
# 4-bit Nibble-Serial RV32I Core
# ---------------------------------------------------------------------------
class SerialRV32I(Module):
    clk:   INPUT[Clock]
    rst:   INPUT[Reset]

    # MMIO / Debug Interface (compatible with examples/RV32I/core.py)
    write: OUTPUT[Logic[1]]
    read:  OUTPUT[Logic[1]]
    data:  INPUT[Logic[32]]
    rs2:   OUTPUT[Logic[32]]

    pc:    OUTPUT[Logic[32]]
    inst:  OUTPUT[Logic[32]]
    state: OUTPUT[Logic[3]]

    def build(self, io):
        # FSM States  [OPT] S_PC_BR removed
        S_FETCH  = Logic[3](0)
        S_EXEC   = Logic[3](1)
        S_SHIFT  = Logic[3](2)
        S_SLT_WB = Logic[3](3)
        S_MEM    = Logic[3](4)
        S_WB_SR  = Logic[3](5)

        # Control / State Registers  [OPT] taken_reg removed, 2nd carry added
        state     = Reg[Logic[3]](init=0)
        nib       = Reg[Logic[3]](init=0)
        carry     = Reg[Logic[1]](init=0)
        inc_carry = Reg[Logic[1]](init=0)   # pc + 4 adder
        tgt_carry = Reg[Logic[1]](init=0)   # branch / jump target adder
        eq_acc    = Reg[Logic[1]](init=1)
        slt_bit   = Reg[Logic[1]](init=0)
        shamt_rem = Reg[Logic[5]](init=0)

        # Architectural & Serial Shift Registers
        pc       = Reg[Logic[32]](init=0)
        inst_reg = Reg[Logic[32]](init=0)
        addr_sr  = Reg[Logic[32]](init=0)
        data_sr  = Reg[Logic[32]](init=0)
        cycles   = Reg[Logic[64]](init=0)
        instret  = Reg[Logic[64]](init=0)

        # 4-bit Serial Register File: 32 registers x 8 nibbles = 256 x 4-bit
        rf = Mem[256, Logic[4]](name="RF")

        # Instruction Decode (from latched instruction)
        opcode = inst_reg[2:7]
        rd     = inst_reg[7:12]
        funct3 = inst_reg[12:15]
        rs1    = inst_reg[15:20]
        rs2    = inst_reg[20:25]
        csr_id = inst_reg[20:32]

        is_load   = (opcode == 0b00000)
        is_op_imm = (opcode == 0b00100)
        is_auipc  = (opcode == 0b00101)
        is_store  = (opcode == 0b01000)
        is_op_reg = (opcode == 0b01100)
        is_lui    = (opcode == 0b01101)
        is_branch = (opcode == 0b11000)
        is_jalr   = (opcode == 0b11001)
        is_jal    = (opcode == 0b11011)
        is_sys    = (opcode == 0b11100)

        is_shift  = (is_op_imm | is_op_reg) & ((funct3 == 0b001) | (funct3 == 0b101))
        is_slt    = (is_op_imm | is_op_reg) & ((funct3 == 0b010) | (funct3 == 0b011))
        is_sub_op = (
            is_branch
            | is_slt
            | (is_op_reg & (funct3 == 0b000) & inst_reg[30])
        )
        is_csr    = is_sys & (funct3 != 0)
        is_jump   = is_jal | is_jalr

        # Wires to tie RAM and RF inside clock context cleanly
        ram_we_w    = Wire[Logic[1]]()
        ram_wdata_w = Wire[Logic[32]]()
        rf_we_w     = Wire[Logic[1]]()
        rf_waddr_w  = Wire[Logic[8]]()
        rf_wdata_w  = Wire[Logic[4]]()

        ram = RAM[0x80000](
            clk=io.clk,
            rst=io.rst,
            we=ram_we_w,
            wdata=ram_wdata_w,
            addr0=pc,
            addr1=addr_sr,
        )

        # Register file reads (4-bit nibble per cycle; x0 hardwired to 0)
        rf_raw1 = Wire[Logic[4]]()
        rf_raw2 = Wire[Logic[4]]()
        rs1_nib = Mux[4](rs1 == 0, Logic[4](0), rf_raw1)
        rs2_nib = Mux[4](rs2 == 0, Logic[4](0), rf_raw2)

        # Immediate generator (4-bit nibble per cycle)
        FMT_I, FMT_S, FMT_U, FMT_B, FMT_J = (
            Logic[3](0),
            Logic[3](1),
            Logic[3](2),
            Logic[3](3),
            Logic[3](4),
        )
        imm_fmt = Map[5, Logic[3]](
            (0b00000, FMT_I),
            (0b00100, FMT_I),
            (0b11001, FMT_I),
            (0b01000, FMT_S),
            (0b01101, FMT_U),
            (0b00101, FMT_U),
            (0b11000, FMT_B),
            (0b11011, FMT_J),
            default=FMT_I,
        )[opcode]

        imm_gen = ImmGen4(inst=inst_reg, nib=nib, fmt=imm_fmt)
        imm_nib = imm_gen.out

        # ALU4 operand routing (4 bits wide)
        use_imm_b = is_op_imm | is_auipc | is_lui | is_load | is_store
        op2_nib = Mux[4](use_imm_b, imm_nib, rs2_nib)
        nib0_4 = Mux[4](nib == 0, Logic[4](4), Logic[4](0))

        alu_a = Mux[4](
            is_auipc | is_jal | is_jalr,
            pc[0:4],
            Mux[4](is_lui, Logic[4](0), rs1_nib),
        )
        alu_b = Mux[4](
            is_jal | is_jalr,
            nib0_4,
            op2_nib,
        )
        alu_funct3 = Mux[3](
            is_op_imm | is_op_reg,
            funct3,
            Logic[3](0),  # ADD/SUB mode for AUIPC/LUI/LOAD/STORE/BRANCH/JAL/JALR
        )

        alu = ALU4(
            a=alu_a,
            b=alu_b,
            carry_in=carry,
            eq_in=eq_acc,
            funct3=alu_funct3,
            is_sub=is_sub_op,
        )

        # [OPT] Two serial PC adders, both running during S_EXEC:
        #   inc: pc + 4                       (fall-through)
        #   tgt: (jalr ? rs1 : pc) + imm      (jal / jalr / branch target)
        inc_sum5 = pc[0:4].zext(5) + nib0_4.zext(5) + inc_carry.zext(5)
        inc_nib = inc_sum5[0:4]

        tgt_a_nib = Mux[4](is_jalr, rs1_nib, pc[0:4])
        tgt_sum5 = tgt_a_nib.zext(5) + imm_nib.zext(5) + tgt_carry.zext(5)
        tgt_nib = Mux[4](
            is_jalr & (nib == 0),
            tgt_sum5[1:4] @ Logic[1](0),  # Clear LSB on JALR
            tgt_sum5[0:4],
        )

        # Branch condition evaluation (valid on nibble 7)
        branch_taken = Map[3, Logic[1]](
            (0b000, alu.eq_out),
            (0b001, ~alu.eq_out),
            (0b100, alu.lt_signed),
            (0b101, ~alu.lt_signed),
            (0b110, alu.lt_unsigned),
            (0b111, ~alu.lt_unsigned),
            default=Logic[1](0),
        )[funct3]

        nib_done = (nib == 7)
        take_br = is_branch & branch_taken & nib_done

        # CSR Counter Read
        time_cnt = cycles >> 4
        csr_val = Map[12, Logic[32]](
            (0xC00, cycles[0:32]),
            (0xC01, time_cnt[0:32]),
            (0xC02, instret[0:32]),
            (0xC80, cycles[32:64]),
            (0xC81, time_cnt[32:64]),
            (0xC82, instret[32:64]),
            default=0,
        )[csr_id]

        # Load / Store Alignment (in S_MEM)
        mem_shift = addr_sr[0:2].zext(32) << 3
        base_mask = Array[4, Logic[32]]([0xFF, 0xFFFF, 0xFFFFFFFF, 0])[funct3[0:2]]
        full_mask = base_mask << mem_shift
        ram_wdata_w.assign = (ram.out1 & ~full_mask) | ((data_sr << mem_shift) & full_mask)

        mmio_hit = (addr_sr == 0x110000)
        mmio_write = (state == S_MEM) & is_store & mmio_hit
        mmio_read  = (state == S_MEM) & is_load  & mmio_hit
        ram_we_w.assign = (state == S_MEM) & is_store & (addr_sr < 0x100000)

        aligned = ram.out1 >> mem_shift
        ram_load_val = Array[8, Logic[32]]([
            aligned[0:8].sext(32),   # LB
            aligned[0:16].sext(32),  # LH
            aligned,                 # LW
            0,
            aligned[0:8].zext(32),   # LBU
            aligned[0:16].zext(32),  # LHU
            0,
            0,
        ])[funct3]
        load_val = Mux[32](mmio_read, io.data, ram_load_val)

        # Register File Write Logic
        is_exec_wb = (
            is_lui
            | is_auipc
            | is_jal
            | is_jalr
            | is_csr
            | ((is_op_imm | is_op_reg) & ~is_shift)
        )
        rf_we_w.assign = (rd != 0) & (
            ((state == S_EXEC) & is_exec_wb)
            | (state == S_SLT_WB)
            | (state == S_WB_SR)
        )
        rf_waddr_w.assign = rd @ Mux[3](state == S_SLT_WB, Logic[3](0), nib)

        exec_wdata = Mux[4](
            is_lui,
            imm_nib,
            Mux[4](
                is_csr,
                Mux[4](nib == 0, csr_val[0:4], data_sr[0:4]),
                alu.res,
            ),
        )
        rf_wdata_w.assign = Mux[4](
            state == S_SLT_WB,
            slt_bit.zext(4),
            Mux[4](state == S_WB_SR, data_sr[0:4], exec_wdata),
        )

        # Shift-unit next value (4 bits/cycle while >= 4, then 1 bit/cycle)
        sh_ge4 = (shamt_rem >= 4)
        sh_nz  = (shamt_rem != 0)
        is_sll = ~funct3[2]
        is_sra = funct3[2] & inst_reg[30]

        shifted_4 = Mux[32](
            is_sll,
            data_sr[0:28] @ Logic[4](0),
            Mux[32](
                is_sra,
                data_sr[31].replicate(4) @ data_sr[4:32],
                Logic[4](0) @ data_sr[4:32],
            ),
        )
        shifted_1 = Mux[32](
            is_sll,
            data_sr[0:31] @ Logic[1](0),
            Mux[32](
                is_sra,
                data_sr[31] @ data_sr[1:32],
                Logic[1](0) @ data_sr[1:32],
            ),
        )
        shift_step_data = Mux[32](sh_ge4, shifted_4, Mux[32](sh_nz, shifted_1, data_sr))
        shift_step_rem  = Mux[5](sh_ge4, shamt_rem - 4, Mux[5](sh_nz, shamt_rem - 1, Logic[5](0)))

        # Next State Logic
        exec_next_state = Mux[3](
            is_shift,
            S_SHIFT,
            Mux[3](
                is_slt,
                S_SLT_WB,
                Mux[3](is_load | is_store, S_MEM, S_FETCH),
            ),
        )

        next_state = Map[3, Logic[3]](
            (S_FETCH,  S_EXEC),
            (S_EXEC,   Mux[3](nib_done, exec_next_state, S_EXEC)),
            # [OPT] leave when the *updated* count is zero (saves 1 cycle)
            (S_SHIFT,  Mux[3](shift_step_rem == 0, S_WB_SR, S_SHIFT)),
            (S_SLT_WB, S_FETCH),
            (S_MEM,    Mux[3](is_load, S_WB_SR, S_FETCH)),
            (S_WB_SR,  Mux[3](nib_done, S_FETCH, S_WB_SR)),
            default=S_FETCH,
        )[state]

        # Initial carry for subtraction/comparison on fetched instruction
        f_op = ram.out0[2:7]
        f_f3 = ram.out0[12:15]
        f_is_sub_cmp = (
            (f_op == 0b11000)
            | ((f_op == 0b00100) & ((f_f3 == 0b010) | (f_f3 == 0b011)))
            | ((f_op == 0b01100) & ((f_f3 == 0b010) | (f_f3 == 0b011) | ((f_f3 == 0b000) & ram.out0[30])))
        )

        # [OPT] PC update: rotate in the next nibble every S_EXEC cycle; on
        # the last nibble of a taken branch, load the complete target instead.
        pc_nib_next = Mux[4](is_jump, tgt_nib, inc_nib)
        pc_rot = pc_nib_next @ pc[4:32]
        pc_br  = tgt_nib @ addr_sr[4:32]

        # Sequential State Updates
        with io.clk.posedge, io.rst.negedge:
            rf.write(rf_waddr_w, rf_wdata_w, rf_we_w)
            rf_raw1.assign = rf[rs1 @ nib]
            rf_raw2.assign = rf[rs2 @ nib]

            cycles.next = cycles + 1
            # [OPT] count retirements (entry to S_FETCH from another state)
            instret.next = Mux[64](next_state == S_FETCH, instret + 1, instret)

            state.next = next_state
            inst_reg.next = Mux[32](state == S_FETCH, ram.out0, inst_reg)

            # Nibble counter runs during S_EXEC and S_WB_SR, wrapping 7 -> 0
            nib.next = Mux[3](
                (state == S_EXEC) | (state == S_WB_SR),
                nib + 1,
                Logic[3](0),
            )

            carry.next = Mux[1](
                state == S_FETCH,
                f_is_sub_cmp,
                Mux[1](state == S_EXEC, alu.carry_out, Logic[1](0)),
            )

            # Both PC carries are only live in S_EXEC and clear after nibble 7
            pc_adders_live = (state == S_EXEC) & ~nib_done
            inc_carry.next = Mux[1](pc_adders_live, inc_sum5[4], Logic[1](0))
            tgt_carry.next = Mux[1](pc_adders_live, tgt_sum5[4], Logic[1](0))

            eq_acc.next = Mux[1](
                state == S_FETCH,
                Logic[1](1),
                Mux[1](state == S_EXEC, alu.eq_out, eq_acc),
            )

            slt_bit.next = Mux[1](
                (state == S_EXEC) & nib_done,
                Mux[1](funct3[0], alu.lt_unsigned, alu.lt_signed),
                slt_bit,
            )

            pc.next = Mux[32](
                state == S_EXEC,
                Mux[32](take_br, pc_br, pc_rot),
                pc,
            )

            # Address shift register: ALU sum for LOAD/STORE, branch target
            # for branches (idle otherwise).
            addr_sr.next = Mux[32](
                state == S_EXEC,
                Mux[4](is_branch, tgt_nib, alu.res) @ addr_sr[4:32],
                addr_sr,
            )

            # Shift amount capture & countdown
            shamt_rem.next = Mux[5](
                (state == S_EXEC) & (nib == 0),
                Logic[1](0) @ op2_nib,
                Mux[5](
                    (state == S_EXEC) & (nib == 1),
                    op2_nib[0] @ shamt_rem[0:4],
                    Mux[5](state == S_SHIFT, shift_step_rem, shamt_rem),
                ),
            )

            # Data shift register (shared by STORE, SHIFT, CSR, LOAD, WB_SR)
            exec_data_next = Mux[32](
                is_csr,
                Mux[32](nib == 0, Logic[4](0) @ csr_val[4:32], Logic[4](0) @ data_sr[4:32]),
                Mux[32](is_store, rs2_nib @ data_sr[4:32], rs1_nib @ data_sr[4:32]),
            )
            data_sr.next = Mux[32](
                state == S_EXEC,
                exec_data_next,
                Mux[32](
                    state == S_SHIFT,
                    shift_step_data,
                    Mux[32](
                        (state == S_MEM) & is_load,
                        load_val,
                        Mux[32](
                            state == S_WB_SR,
                            Logic[4](0) @ data_sr[4:32],
                            data_sr,
                        ),
                    ),
                ),
            )

        # Outputs
        io.write = mmio_write
        io.read  = mmio_read
        io.rs2   = data_sr
        io.pc    = pc
        io.inst  = inst_reg
        io.state = state


# ---------------------------------------------------------------------------
# Helpers: Binary Loader & Self-Test RV32I Program
# ---------------------------------------------------------------------------
def load_binary(sim, path: str):
    with open(path, "rb") as f:
        raw = f.read()
    rem = len(raw) % 4
    if rem:
        raw += b"\x00" * (4 - rem)
    ram = sim.memories["RAM"]
    for i in range(0, len(raw), 4):
        ram[i // 4] = int.from_bytes(raw[i : i + 4], "little")


def build_selftest_program() -> list[int]:
    """RV32I self-test: ALU, shifts, all branches, AUIPC/JALR, loads/stores, MMIO.

    Every check either falls through (pass) or lands on `jal x0, 0` (hang),
    in which case the program never prints "OK\\n" and the test fails.
    """
    R = lambda f7, rs2, rs1, f3, rd: (f7 << 25) | (rs2 << 20) | (rs1 << 15) | (f3 << 12) | (rd << 7) | 0x33
    I = lambda imm, rs1, f3, rd, op=0x13: ((imm & 0xFFF) << 20) | (rs1 << 15) | (f3 << 12) | (rd << 7) | op
    S = lambda imm, rs2, rs1, f3: (((imm >> 5) & 0x7F) << 25) | (rs2 << 20) | (rs1 << 15) | (f3 << 12) | ((imm & 0x1F) << 7) | 0x23
    U = lambda imm20, rd, op=0x37: ((imm20 & 0xFFFFF) << 12) | (rd << 7) | op
    B = lambda off, rs2, rs1, f3: (((off >> 12) & 1) << 31) | (((off >> 5) & 0x3F) << 25) | (rs2 << 20) | (rs1 << 15) | (f3 << 12) | (((off >> 1) & 0xF) << 8) | (((off >> 11) & 1) << 7) | 0x63
    J = lambda off, rd: (((off >> 20) & 1) << 31) | (((off >> 1) & 0x3FF) << 21) | (((off >> 11) & 1) << 20) | (((off >> 12) & 0xFF) << 12) | (rd << 7) | 0x6F

    x0, ra, sp = 0, 1, 2
    t0, t1, t2, t3, a0, a1, a2 = 5, 6, 7, 28, 10, 11, 12

    def taken(f3, rs1, rs2):
        """Branch must be taken; otherwise fall into a hang."""
        return [B(8, rs2, rs1, f3), J(0, x0)]

    def not_taken(f3, rs1, rs2):
        """Branch must NOT be taken; if it is, it lands on the hang."""
        return [B(8, rs2, rs1, f3), J(8, x0), J(0, x0)]

    head = [
        U(0x110, t0),              # lui  t0, 0x110       -> t0 = 0x110000 (MMIO)
        I(0x200, x0, 0, sp),       # addi sp, x0, 0x200   -> scratch RAM
        I(10, x0, 0, t1),          # addi t1, x0, 10
        I(-3, x0, 0, t2),          # addi t2, x0, -3
        R(0x00, t2, t1, 0, t3),    # add  t3, t1, t2      -> 7
        R(0x20, t2, t1, 0, t3),    # sub  t3, t1, t2      -> 13
        I(2, t3, 1, t3),           # slli t3, t3, 2       -> 52
        I(1, t3, 5, t3),           # srli t3, t3, 1       -> 26
        R(0x00, t1, t2, 2, a0),    # slt  a0, t2, t1      -> 1
        B(8, x0, a0, 1),           # bne  a0, x0, +8
        J(0, x0),                  # fail
    ]

    # t1 = 10, t2 = -3 (0xFFFFFFFD) for all of these.
    checks = []

    # All six branch types, taken and not taken (incl. equal operands)
    checks += taken(0, t1, t1) + not_taken(0, t1, t2)                      # beq
    checks += taken(1, t1, t2) + not_taken(1, t1, t1)                      # bne
    checks += taken(4, t2, t1) + not_taken(4, t1, t2) + not_taken(4, t1, t1)  # blt
    checks += taken(5, t1, t2) + not_taken(5, t2, t1) + taken(5, t1, t1)   # bge
    checks += taken(6, t1, t2) + not_taken(6, t2, t1)                      # bltu
    checks += taken(7, t2, t1) + not_taken(7, t1, t2) + taken(7, t1, t1)   # bgeu

    # Backward branch (negative B-immediate): count a1 from 3 down to 0
    checks += [
        I(3, x0, 0, a1),           # addi a1, x0, 3
        I(-1, a1, 0, a1),          # loop: addi a1, a1, -1
        B(-4, x0, a1, 1),          # bne  a1, x0, loop
    ] + taken(0, a1, x0)           # a1 must be 0

    # AUIPC + JALR (target and link register)
    checks += [
        U(0, a2, 0x17),            # auipc a2, 0            a2 = &this
        I(12, a2, 0, ra, 0x67),    # jalr  ra, 12(a2)       -> 3 insns ahead
        J(0, x0),                  # (skipped) fail
        U(0, a1, 0x17),            # auipc a1, 0            a1 = &here
        I(4, ra, 0, a2),           # addi  a2, ra, 4        ra == a1 - 4
    ] + taken(0, a2, a1)

    # Shifts: arithmetic, long (>=4 steps) and short (<4) amounts
    checks += [I(-16, x0, 0, a1), I(0x402, a1, 5, a2), I(-4, x0, 0, a1)] + taken(0, a2, a1)  # srai 2
    checks += [I(-1, x0, 0, a1), I(28, a1, 5, a2), I(15, x0, 0, a1)] + taken(0, a2, a1)      # srli 28
    checks += [I(3, x0, 0, a1), I(5, a1, 1, a2), I(96, x0, 0, a1)] + taken(0, a2, a1)        # slli 5

    # SLT / SLTU
    checks += [R(0, t2, t1, 3, a2), I(1, x0, 0, a1)] + taken(0, a2, a1)   # sltu: 10 <u -3
    checks += [R(0, t2, t1, 2, a2)] + taken(0, a2, x0)                    # slt : 10 <  -3 -> 0

    # Loads with sign/zero extension and a sub-word store on a non-zero lane
    checks += [I(-2, x0, 0, a1), S(4, a1, sp, 2), I(4, sp, 0, a2, 0x03)] + taken(0, a2, a1)   # lb
    checks += [I(4, sp, 1, a2, 0x03)] + taken(0, a2, a1)                                      # lh
    checks += [I(4, sp, 4, a2, 0x03), I(254, x0, 0, a1)] + taken(0, a2, a1)                   # lbu
    checks += [I(4, sp, 5, a2, 0x03), U(0x10, a1), I(-2, a1, 0, a1)] + taken(0, a2, a1)       # lhu
    checks += [
        I(0x55, x0, 0, a1),        # addi a1, x0, 0x55
        S(5, a1, sp, 0),           # sb   a1, 5(sp)         -> word 0xFFFF55FE
        U(0xFFFF5, a1),            # lui  a1, 0xFFFF5
        I(0x5FE, a1, 0, a1),       # addi a1, a1, 0x5FE
        I(4, sp, 2, a2, 0x03),     # lw   a2, 4(sp)
    ] + taken(0, a2, a1)

    tail = [
        S(0, t3, sp, 2),           # sw   t3, 0(sp)
        I(0, sp, 2, a0, op=0x03),  # lw   a0, 0(sp)       -> 26
        I(ord("O") - 26, a0, 0, a0),  # addi a0, a0, 'O'-26 -> 'O'
        S(0, a0, t0, 0),           # sb   a0, 0(t0)       -> print 'O'
        I(ord("K"), x0, 0, a0),    # addi a0, x0, 'K'
        S(0, a0, t0, 0),           # sb   a0, 0(t0)       -> print 'K'
        I(ord("\n"), x0, 0, a0),   # addi a0, x0, '\n'
        S(0, a0, t0, 0),           # sb   a0, 0(t0)       -> print '\n'
        J(0, x0),                  # done loop
    ]
    return head + checks + tail


def run_selftest(max_ticks: int = 8000):
    print("[Self-Test] Compiling 4-bit SerialRV32I...")
    cpu = SerialRV32I()

    with cpu.simulate() as sim:
        ram = sim.memories["RAM"]
        prog = build_selftest_program()
        for idx, word in enumerate(prog):
            ram[idx] = word

        io = sim.io
        io.rst = 0
        sim.tick()
        io.rst = 1

        output = []
        ticks = 0
        for ticks in range(max_ticks):
            if io.write:
                output.append(chr(io.rs2 & 0xFF))
            sim.tick()
            if "".join(output) == "OK\n":
                break

        result = "".join(output)
        print(f"[Self-Test] Output: {result!r}  ({len(prog)} instructions, {ticks} cycles)")
        assert result == "OK\n", f"Self-test failed, got {result!r}"
        print("[Self-Test] Passed!")


def run_micropython(firmware_path: str, commands: str = "[i for i in range(10)]\r\n", max_ticks: int = 10_000_000):
    print(f"[Sim] Compiling 4-bit SerialRV32I for {firmware_path}...")
    cpu = SerialRV32I()

    with cpu.simulate() as sim:
        load_binary(sim, firmware_path)
        read_queue = list(commands)

        io = sim.io
        io.rst = 0
        sim.tick()
        io.rst = 1

        print("[Sim] Running MicroPython...")
        for _ in range(max_ticks):
            if io.write:
                sys.stdout.write(chr(io.rs2 & 0xFF))
                sys.stdout.flush()
            if io.read:
                if read_queue:
                    io.data = ord(read_queue.pop(0))
                else:
                    # Wait for interactive keyboard input once queued commands finish
                    ch = sys.stdin.read(1)
                    if not ch:
                        break
                    io.data = ord(ch)
            sim.tick()


if __name__ == "__main__":
    if "--verilog" in sys.argv:
        print(SerialRV32I().verilog())
        sys.exit(0)

    if "--selftest" in sys.argv:
        run_selftest()
        sys.exit(0)

    # Search common locations for micropython.bin, or pass path as argv[1]
    candidates = [a for a in sys.argv[1:] if not a.startswith("-")] + [
        "examples/RV32I/micropython.bin",
        "micropython.bin",
    ]
    fw = next((p for p in candidates if os.path.isfile(p)), None)

    run_selftest()
    if fw:
        run_micropython(fw)
    else:
        print("\n[Info] micropython.bin not found; pass path as argument: python serial_rv32i.py path/to/micropython.bin")

