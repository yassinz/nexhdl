import os
import sys
from nexhdl import *


# ---------------------------------------------------------------------------
# Parameter Validators
# ---------------------------------------------------------------------------
RamSizeParam = Param[int](
    lambda x: x >= 16 and (x & (x - 1)) == 0,
    "RAM_SIZE must be a power of two >= 16",
)
BtbSizeParam = Param[int](
    lambda x: x == 0 or (x >= 2 and (x & (x - 1)) == 0),
    "BTB_ENTRIES must be 0 or a power of two >= 2",
)


# ---------------------------------------------------------------------------
# Triple-Read / Single-Write 32-bit Word RAM
#   port 0: IF instruction fetch
#   port 1: MEM store read-modify-write & write
#   port 2: EX zero-stall load read
# ---------------------------------------------------------------------------
class RAM[SIZE: RamSizeParam](Module):
    clk:   INPUT[Clock]
    rst:   INPUT[Reset]
    we:    INPUT[Logic[1]]
    wdata: INPUT[Logic[32]]
    addr0: INPUT[Logic[32]]
    addr1: INPUT[Logic[32]]
    addr2: INPUT[Logic[32]]

    out0:  OUTPUT[Logic[32]]
    out1:  OUTPUT[Logic[32]]
    out2:  OUTPUT[Logic[32]]

    def build(self, io):
        mem = Mem[SIZE, Logic[32]](name="RAM")
        aw = clog2(SIZE)

        with io.clk.posedge, io.rst.negedge:
            mem.write(io.addr1[2 : aw + 2], io.wdata, io.we)
            io.out0 = mem[io.addr0[2 : aw + 2]]
            io.out1 = mem[io.addr1[2 : aw + 2]]
            io.out2 = mem[io.addr2[2 : aw + 2]]


# ---------------------------------------------------------------------------
# 32-bit RV32I ALU
# ---------------------------------------------------------------------------
class ALU32(Module):
    op1:        INPUT[Logic[32]]
    op2:        INPUT[Logic[32]]
    funct3:     INPUT[Logic[3]]
    is_sub:     INPUT[Logic[1]]
    is_sra:     INPUT[Logic[1]]
    force_add:  INPUT[Logic[1]]

    out:        OUTPUT[Logic[32]]

    def build(self, io):
        shamt = io.op2[0:5].zext(32)

        add_sub = Mux[32](io.is_sub, io.op1 - io.op2, io.op1 + io.op2)
        sll     = io.op1 << shamt
        slt     = (io.op1.si < io.op2.si).zext(32)
        sltu    = (io.op1 < io.op2).zext(32)
        xor_op  = io.op1 ^ io.op2
        srl_sra = Mux[32](io.is_sra, io.op1.si >> shamt, io.op1 >> shamt)
        or_op   = io.op1 | io.op2
        and_op  = io.op1 & io.op2

        alu_vec = Array[8, Logic[32]]([
            add_sub, sll, slt, sltu, xor_op, srl_sra, or_op, and_op
        ])
        io.out = Mux[32](io.force_add, add_sub, alu_vec[io.funct3])


# ---------------------------------------------------------------------------
# 5-Stage Pipelined RV32I Core
#   IF -> ID -> EX -> MEM -> WB
# ---------------------------------------------------------------------------
class RV32I5Stage[RAM_SIZE: RamSizeParam, BTB_ENTRIES: BtbSizeParam](Module):
    clk: INPUT[Clock]
    rst: INPUT[Reset]

    # MMIO Interface (compatible with examples/RV32I/core.py & console.py)
    write: OUTPUT[Logic[1]]
    read:  OUTPUT[Logic[1]]
    data:  INPUT[Logic[32]]
    rs2:   OUTPUT[Logic[32]]  # MEM-stage forwarded store data for MMIO writes

    # Debug / Observation Outputs
    pc:    OUTPUT[Logic[32]]
    inst:  OUTPUT[Logic[32]]
    taken: OUTPUT[Logic[1]]
    rs1:   OUTPUT[Logic[32]]
    alu:   OUTPUT[Logic[32]]
    mem:   OUTPUT[Logic[32]]
    csr:   OUTPUT[Logic[32]]

    # Hardware Performance Counters & Retire Trace
    cycles:   OUTPUT[Logic[64]]
    instret:  OUTPUT[Logic[64]]
    stalls:   OUTPUT[Logic[32]]
    flushes:  OUTPUT[Logic[32]]
    wb_valid: OUTPUT[Logic[1]]
    wb_pc:    OUTPUT[Logic[32]]

    def build(self, io):
        use_btb = BTB_ENTRIES > 0
        aw = clog2(RAM_SIZE)
        mem_write_limit = min(0x100000, RAM_SIZE * 4)

        GHR_BITS  = 10
        PHT_SIZE  = 1 << GHR_BITS
        RAS_DEPTH = 16
        RAS_BITS  = clog2(RAS_DEPTH)

        # -------------------------------------------------------------------
        # Architectural & Pipeline Registers (all reset to 0 on rst negedge)
        # -------------------------------------------------------------------
        pc = Reg[Logic[32]](init=0)

        # Performance Counters
        cycles_r  = Reg[Logic[64]](init=0)
        instret_r = Reg[Logic[64]](init=0)
        stalls_r  = Reg[Logic[32]](init=0)
        flushes_r = Reg[Logic[32]](init=0)

        # IF/ID Pipeline Register
        id_valid       = Reg[Logic[1]](init=0)
        id_pc          = Reg[Logic[32]](init=0)
        id_pc_plus4    = Reg[Logic[32]](init=0)
        id_inst        = Reg[Logic[32]](init=0)
        id_pred_taken  = Reg[Logic[1]](init=0)
        id_pred_target = Reg[Logic[32]](init=0)
        id_btb_hit     = Reg[Logic[1]](init=0)
        id_btb_ctr     = Reg[Logic[2]](init=0)
        id_bim_ctr     = Reg[Logic[2]](init=0)
        id_gsh_ctr     = Reg[Logic[2]](init=0)
        id_cho_ctr     = Reg[Logic[2]](init=0)
        id_ghr         = Reg[Logic[GHR_BITS]](init=0)
        id_ras_sp      = Reg[Logic[RAS_BITS]](init=0)

        # ID/EX Pipeline Register
        ex_valid       = Reg[Logic[1]](init=0)
        ex_pc          = Reg[Logic[32]](init=0)
        ex_pc_plus4    = Reg[Logic[32]](init=0)
        ex_rs1_val     = Reg[Logic[32]](init=0)
        ex_rs2_val     = Reg[Logic[32]](init=0)
        ex_imm         = Reg[Logic[32]](init=0)
        ex_rs1         = Reg[Logic[5]](init=0)
        ex_rs2         = Reg[Logic[5]](init=0)
        ex_rd          = Reg[Logic[5]](init=0)
        ex_funct3      = Reg[Logic[3]](init=0)
        ex_funct7_b5   = Reg[Logic[1]](init=0)
        ex_csr_addr    = Reg[Logic[12]](init=0)
        ex_uses_rs2    = Reg[Logic[1]](init=0)
        ex_is_op_reg   = Reg[Logic[1]](init=0)
        ex_is_op_imm   = Reg[Logic[1]](init=0)
        ex_is_lui      = Reg[Logic[1]](init=0)
        ex_is_auipc    = Reg[Logic[1]](init=0)
        ex_is_jal      = Reg[Logic[1]](init=0)
        ex_is_jalr     = Reg[Logic[1]](init=0)
        ex_is_branch   = Reg[Logic[1]](init=0)
        ex_is_load     = Reg[Logic[1]](init=0)
        ex_is_store    = Reg[Logic[1]](init=0)
        ex_is_csr      = Reg[Logic[1]](init=0)
        ex_is_fence_i  = Reg[Logic[1]](init=0)
        ex_reg_write   = Reg[Logic[1]](init=0)
        ex_pred_taken  = Reg[Logic[1]](init=0)
        ex_pred_target = Reg[Logic[32]](init=0)
        ex_btb_hit     = Reg[Logic[1]](init=0)
        ex_btb_ctr     = Reg[Logic[2]](init=0)
        ex_bim_ctr     = Reg[Logic[2]](init=0)
        ex_gsh_ctr     = Reg[Logic[2]](init=0)
        ex_cho_ctr     = Reg[Logic[2]](init=0)
        ex_ghr         = Reg[Logic[GHR_BITS]](init=0)
        ex_ras_sp      = Reg[Logic[RAS_BITS]](init=0)
        ex_ras_push    = Reg[Logic[1]](init=0)
        ex_ras_pop     = Reg[Logic[1]](init=0)
        ex_is_ret      = Reg[Logic[1]](init=0)
        ex_br_back     = Reg[Logic[1]](init=0)

        # EX/MEM Pipeline Register
        mem_valid           = Reg[Logic[1]](init=0)
        mem_pc              = Reg[Logic[32]](init=0)
        mem_alu_result      = Reg[Logic[32]](init=0)  # Effective address for LOAD/STORE
        mem_result          = Reg[Logic[32]](init=0)  # Ready-to-forward value (incl. RAM loads!)
        mem_rs2_val         = Reg[Logic[32]](init=0)
        mem_rs2_needs_wb    = Reg[Logic[1]](init=0)   # MEM/WB -> MEM store-data fwd tag (MMIO load)
        mem_rd              = Reg[Logic[5]](init=0)
        mem_funct3          = Reg[Logic[3]](init=0)
        mem_is_load         = Reg[Logic[1]](init=0)
        mem_is_mmio_load    = Reg[Logic[1]](init=0)
        mem_is_store        = Reg[Logic[1]](init=0)
        mem_reg_write       = Reg[Logic[1]](init=0)

        # MEM/WB Pipeline Register
        wb_valid_r       = Reg[Logic[1]](init=0)
        wb_pc_r          = Reg[Logic[32]](init=0)
        wb_result        = Reg[Logic[32]](init=0)
        wb_mem_data      = Reg[Logic[32]](init=0)
        wb_rd            = Reg[Logic[5]](init=0)
        wb_is_mmio_load  = Reg[Logic[1]](init=0)
        wb_reg_write     = Reg[Logic[1]](init=0)

        # -------------------------------------------------------------------
        # Memories & Combinational Wires for Inter-Stage Connections
        # -------------------------------------------------------------------
        rf = Mem[32, Logic[32]](name="RF")
        rf_raw1 = Wire[Logic[32]]()
        rf_raw2 = Wire[Logic[32]]()

        ram_we_w    = Wire[Logic[1]]()
        ram_wdata_w = Wire[Logic[32]]()
        ex_addr_w   = Wire[Logic[32]]()

        ram = RAM[RAM_SIZE](
            clk=io.clk,
            rst=io.rst,
            we=ram_we_w,
            wdata=ram_wdata_w,
            addr0=pc,
            addr1=mem_alu_result,
            addr2=ex_addr_w,
        )

        # -------------------------------------------------------------------
        # Stage 1: IF (Fetch + JAL + gshare PHT + RAS + Indirect BTB)
        # -------------------------------------------------------------------
        if_inst     = ram.out0
        if_pc_plus4 = pc + Logic[32](4)

        if_valid_op  = (if_inst[0:2] == 0b11)
        if_opcode    = if_inst[2:7]
        if_rd        = if_inst[7:12]
        if_rs1       = if_inst[15:20]
        if_is_jal    = if_valid_op & (if_opcode == 0b11011)
        if_is_jalr   = if_valid_op & (if_opcode == 0b11001)
        if_is_branch = if_valid_op & (if_opcode == 0b11000)

        if_rd_link   = (if_rd == 1) | (if_rd == 5)
        if_rs1_link  = (if_rs1 == 1) | (if_rs1 == 5)
        if_ras_push  = (if_is_jal | if_is_jalr) & if_rd_link
        if_ras_pop   = if_is_jalr & if_rs1_link & (~if_rd_link | (if_rd != if_rs1))
        if_is_ret    = if_ras_pop

        if_imm_j = (
            if_inst[31]
            @ if_inst[12:20]
            @ if_inst[20]
            @ if_inst[21:31]
            @ Logic[1](0)
        ).sext(32)
        if_imm_b = (
            if_inst[31]
            @ if_inst[7]
            @ if_inst[25:31]
            @ if_inst[8:12]
            @ Logic[1](0)
        ).sext(32)

        if_jal_target = pc + if_imm_j
        if_br_target  = pc + if_imm_b
        if_br_back    = if_inst[31]
        if_btfnt_take = if_is_branch & if_br_back

        # Branch predictor: bimodal + gshare tournament (conditional branches)
        # + RAS (returns) + tagged BTB (non-return indirect JALRs).
        if use_btb:
            BTB_BITS = clog2(BTB_ENTRIES)
            TAG_W    = 32 - 2 - BTB_BITS

            ghr     = Reg[Logic[GHR_BITS]](init=0)
            bim_pht = Mem[PHT_SIZE, Logic[2]](name="BIM")
            gsh_pht = Mem[PHT_SIZE, Logic[2]](name="GSH")
            cho_pht = Mem[PHT_SIZE, Logic[2]](name="CHO")

            if_bim_idx = pc[2 : 2 + GHR_BITS]
            ex_bim_idx = ex_pc[2 : 2 + GHR_BITS]
            if_gsh_idx = pc[2 : 2 + GHR_BITS] ^ ghr
            ex_gsh_idx = ex_pc[2 : 2 + GHR_BITS] ^ ex_ghr

            bim_rd     = Wire[Logic[2]]()
            gsh_rd     = Wire[Logic[2]]()
            cho_rd     = Wire[Logic[2]]()
            pht_we_w   = Wire[Logic[1]]()
            bim_wdat_w = Wire[Logic[2]]()
            gsh_wdat_w = Wire[Logic[2]]()
            cho_wdat_w = Wire[Logic[2]]()

            # Reset-safe BTFNT-relative agree counters:
            #   raw 0 -> ctr 01 (weakly agree with BTFNT)
            #   raw 1 -> ctr 10 (weakly disagree)
            #   raw 2 -> ctr 11 (strongly disagree)
            #   raw 3 -> ctr 00 (strongly agree)
            # Chooser starts at raw 0 -> ctr 00 (strongly favor bimodal so cold
            # gshare entries never hurt warmup!).
            if_bim_ctr_dec = bim_rd + Logic[2](1)
            if_gsh_ctr_dec = gsh_rd + Logic[2](1)
            if_bim_pred_tk = if_br_back ^ if_bim_ctr_dec[1]
            if_gsh_pred_tk = if_br_back ^ if_gsh_ctr_dec[1]
            if_use_gsh     = cho_rd[1]
            if_br_pred_tk  = Mux[1](if_use_gsh, if_gsh_pred_tk, if_bim_pred_tk)

            # Return Address Stack (speculative push/pop in IF, rollback on redirect)
            ras_sp     = Reg[Logic[RAS_BITS]](init=0)
            ras_mem    = Mem[RAS_DEPTH, Logic[31]](name="RAS")
            ras_rd     = Wire[Logic[31]]()
            ras_rd_idx = ras_sp - Logic[RAS_BITS](1)
            ras_we_w   = Wire[Logic[1]]()
            ras_widx_w = Wire[Logic[RAS_BITS]]()
            ras_wdat_w = Wire[Logic[31]]()
            if_ras_tgt = ras_rd @ Logic[1](0)

            # Tagged indirect BTB (for non-return JALRs only — zero branch aliasing!)
            btb_valid = Reg[Logic[BTB_ENTRIES]](init=0)
            btb_tag   = Mem[BTB_ENTRIES, Logic[TAG_W]](name="BTB_TAG")
            btb_tgt   = Mem[BTB_ENTRIES, Logic[31]](name="BTB_TGT")
            btb_ctr   = Mem[BTB_ENTRIES, Logic[2]](name="BTB_CTR")

            if_btb_idx = pc[2 : 2 + BTB_BITS]
            if_btb_tag = pc[2 + BTB_BITS : 32]
            ex_btb_idx = ex_pc[2 : 2 + BTB_BITS]
            ex_btb_tag = ex_pc[2 + BTB_BITS : 32]

            btb_tag_rd  = Wire[Logic[TAG_W]]()
            btb_tgt_rd  = Wire[Logic[31]]()
            btb_ctr_rd  = Wire[Logic[2]]()
            btb_we_w    = Wire[Logic[1]]()
            btb_w_tgt_w = Wire[Logic[31]]()
            btb_w_ctr_w = Wire[Logic[2]]()

            if_is_ind_jalr = if_is_jalr & ~if_is_ret
            if_btb_v   = (btb_valid >> if_btb_idx.zext(BTB_ENTRIES))[0]
            if_btb_hit = if_btb_v & (btb_tag_rd == if_btb_tag) & if_is_ind_jalr
            if_btb_tgt = btb_tgt_rd @ Logic[1](0)
            if_btb_tk  = if_btb_hit & btb_ctr_rd[1]

            # Prediction priority:
            #   1. Direct JAL -> PC + imm_j (0-cycle penalty)
            #   2. Return JALR -> RAS top (0-cycle penalty)
            #   3. Conditional Branch -> bimodal/gshare tournament to PC + imm_b
            #   4. Indirect JALR -> tagged BTB (0-cycle penalty on hit)
            if_pred_taken = (
                if_is_jal
                | if_is_ret
                | (if_is_branch & if_br_pred_tk)
                | if_btb_tk
            )
            if_pred_target = Mux[32](
                if_is_jal,
                if_jal_target,
                Mux[32](
                    if_is_ret,
                    if_ras_tgt,
                    Mux[32](
                        if_is_branch,
                        Mux[32](if_br_pred_tk, if_br_target, if_pc_plus4),
                        Mux[32](if_btb_tk, if_btb_tgt, if_pc_plus4),
                    ),
                ),
            )
            if_btb_ctr_out = btb_ctr_rd
            if_bim_ctr_out = if_bim_ctr_dec
            if_gsh_ctr_out = if_gsh_ctr_dec
            if_cho_ctr_out = cho_rd
            if_ghr_out     = ghr
            if_ras_sp_out  = ras_sp
        else:
            if_btb_hit     = Logic[1](0)
            if_btb_ctr_out = Logic[2](0)
            if_bim_ctr_out = Logic[2](0)
            if_gsh_ctr_out = Logic[2](0)
            if_cho_ctr_out = Logic[2](0)
            if_ghr_out     = Logic[GHR_BITS](0)
            if_ras_sp_out  = Logic[RAS_BITS](0)
            if_pred_taken  = if_is_jal | if_btfnt_take
            if_pred_target = Mux[32](
                if_is_jal,
                if_jal_target,
                Mux[32](if_btfnt_take, if_br_target, if_pc_plus4),
            )

        # -------------------------------------------------------------------
        # Stage 5 (early signals for WB->ID & MEM/WB->EX forwarding)
        # -------------------------------------------------------------------
        wb_data  = Mux[32](wb_is_mmio_load, wb_mem_data, wb_result)
        wb_wr_en = wb_valid_r & wb_reg_write & (wb_rd != 0)

        # -------------------------------------------------------------------
        # Stage 2: ID (Decode, Immediate Gen, RF Read w/ WB->ID Bypass)
        # -------------------------------------------------------------------
        id_opcode    = id_inst[2:7]
        id_rd        = id_inst[7:12]
        id_funct3    = id_inst[12:15]
        id_rs1       = id_inst[15:20]
        id_rs2       = id_inst[20:25]
        id_funct7_b5 = id_inst[30]
        id_csr_addr  = id_inst[20:32]

        id_is_load   = (id_opcode == 0b00000)
        id_is_fence  = (id_opcode == 0b00011)
        id_is_op_imm = (id_opcode == 0b00100)
        id_is_auipc  = (id_opcode == 0b00101)
        id_is_store  = (id_opcode == 0b01000)
        id_is_op_reg = (id_opcode == 0b01100)
        id_is_lui    = (id_opcode == 0b01101)
        id_is_branch = (id_opcode == 0b11000)
        id_is_jalr   = (id_opcode == 0b11001)
        id_is_jal    = (id_opcode == 0b11011)
        id_is_sys    = (id_opcode == 0b11100)

        id_rd_link   = (id_rd == 1) | (id_rd == 5)
        id_rs1_link  = (id_rs1 == 1) | (id_rs1 == 5)
        id_ras_push  = (id_is_jal | id_is_jalr) & id_rd_link
        id_ras_pop   = id_is_jalr & id_rs1_link & (~id_rd_link | (id_rd != id_rs1))
        id_is_ret    = id_ras_pop
        id_br_back   = id_inst[31]

        id_is_csr     = id_is_sys & (id_funct3 != 0)
        id_is_fence_i = id_is_fence & (id_funct3 == 0b001)
        id_reg_write  = (
            id_is_lui
            | id_is_auipc
            | id_is_jal
            | id_is_jalr
            | id_is_load
            | id_is_op_imm
            | id_is_op_reg
            | id_is_csr
        )

        # Gate operand usage to eliminate false stalls
        id_csr_uses_rs1 = id_is_csr & ~id_funct3[2]  # CSRRW/S/C (not immediate forms)
        id_uses_rs1 = (
            id_is_load
            | id_is_store
            | id_is_op_imm
            | id_is_op_reg
            | id_is_branch
            | id_is_jalr
            | id_csr_uses_rs1
        )
        id_uses_rs2 = id_is_op_reg | id_is_branch | id_is_store

        # Immediates
        id_imm_i = id_inst[20:32].sext(32)
        id_imm_s = (id_inst[25:32] @ id_inst[7:12]).sext(32)
        id_imm_u = id_inst[12:32] @ Logic[12](0)
        id_imm_b = (
            id_inst[31]
            @ id_inst[7]
            @ id_inst[25:31]
            @ id_inst[8:12]
            @ Logic[1](0)
        ).sext(32)
        id_imm_j = (
            id_inst[31]
            @ id_inst[12:20]
            @ id_inst[20]
            @ id_inst[21:31]
            @ Logic[1](0)
        ).sext(32)

        id_imm = Map[5, Logic[32]](
            (0b00000, id_imm_i),  # LOAD
            (0b00100, id_imm_i),  # OP-IMM
            (0b11001, id_imm_i),  # JALR
            (0b01000, id_imm_s),  # STORE
            (0b01101, id_imm_u),  # LUI
            (0b00101, id_imm_u),  # AUIPC
            (0b11000, id_imm_b),  # BRANCH
            (0b11011, id_imm_j),  # JAL
            default=Logic[32](0),
        )[id_opcode]

        # RF read with WB->ID write-through bypass (x0 hardwired to 0)
        id_rs1_val = Mux[32](
            id_rs1 == 0,
            Logic[32](0),
            Mux[32](wb_wr_en & (wb_rd == id_rs1), wb_data, rf_raw1),
        )
        id_rs2_val = Mux[32](
            id_rs2 == 0,
            Logic[32](0),
            Mux[32](wb_wr_en & (wb_rd == id_rs2), wb_data, rf_raw2),
        )

        # -------------------------------------------------------------------
        # Stage 3: EX (Forwarding, ALU, Zero-Stall RAM Load, Branch Resolution)
        # -------------------------------------------------------------------
        ex_mem_fwd_en = mem_valid & mem_reg_write & (mem_rd != 0) & ~mem_is_mmio_load
        mem_wb_fwd_en = wb_wr_en

        fwd_a_mem = ex_mem_fwd_en & (mem_rd == ex_rs1)
        fwd_a_wb  = mem_wb_fwd_en & (wb_rd == ex_rs1) & ~fwd_a_mem
        rs1_fwd = Mux[32](
            fwd_a_mem,
            mem_result,
            Mux[32](fwd_a_wb, wb_data, ex_rs1_val),
        )

        fwd_b_mem = ex_mem_fwd_en & (mem_rd == ex_rs2)
        fwd_b_wb  = mem_wb_fwd_en & (wb_rd == ex_rs2) & ~fwd_b_mem
        rs2_fwd = Mux[32](
            fwd_b_mem,
            mem_result,
            Mux[32](fwd_b_wb, wb_data, ex_rs2_val),
        )

        # Zero-stall MMIO load->store data forwarding flag (RAM loads forward in EX!)
        ex_store_needs_wb_fwd = (
            ex_is_store
            & ex_uses_rs2
            & mem_valid
            & mem_is_mmio_load
            & (mem_rd != 0)
            & (mem_rd == ex_rs2)
        )

        # ALU inputs
        alu_use_pc  = ex_is_auipc
        alu_use_imm = ex_is_op_imm | ex_is_auipc | ex_is_load | ex_is_store
        alu_op1 = Mux[32](alu_use_pc, ex_pc, rs1_fwd)
        alu_op2 = Mux[32](alu_use_imm, ex_imm, rs2_fwd)

        alu_is_sub    = ex_is_op_reg & (ex_funct3 == 0b000) & ex_funct7_b5
        alu_is_sra    = ex_funct7_b5
        alu_force_add = ~(ex_is_op_reg | ex_is_op_imm)

        alu = ALU32(
            op1=alu_op1,
            op2=alu_op2,
            funct3=ex_funct3,
            is_sub=alu_is_sub,
            is_sra=alu_is_sra,
            force_add=alu_force_add,
        )
        ex_addr_w.assign = alu.out
        ex_is_mmio_load  = ex_is_load & (alu.out == 0x110000)

        # Zero-stall load-use hazard only for MMIO loads!
        load_use_hazard = (
            id_valid
            & ex_valid
            & ex_is_mmio_load
            & (ex_rd != 0)
            & (
                (id_uses_rs1 & (ex_rd == id_rs1))
                | (id_uses_rs2 & ~id_is_store & (ex_rd == id_rs2))
            )
        )

        # Stage 4 (MEM) store-data & byte-mask signals (also feed S2L fwd!)
        store_wdata = Mux[32](
            mem_rs2_needs_wb & wb_valid_r & wb_is_mmio_load,
            wb_mem_data,
            mem_rs2_val,
        )
        mem_shift = mem_alu_result[0:2].zext(32) << 3
        base_mask = Array[4, Logic[32]]([0xFF, 0xFFFF, 0xFFFFFFFF, 0])[mem_funct3[0:2]]
        full_mask = base_mask << mem_shift
        ram_wdata_w.assign = (ram.out1 & ~full_mask) | ((store_wdata << mem_shift) & full_mask)

        mmio_hit   = (mem_alu_result == 0x110000)
        mmio_write = mem_valid & mem_is_store & mmio_hit
        mmio_read  = mem_valid & mem_is_load  & mmio_hit
        ram_we_w.assign = mem_valid & mem_is_store & (mem_alu_result < mem_write_limit)

        # EX-stage RAM load read with MEM->EX same-word store-to-load forwarding
        s2l_hit = (
            mem_valid
            & mem_is_store
            & (mem_alu_result < mem_write_limit)
            & (mem_alu_result[2 : aw + 2] == alu.out[2 : aw + 2])
        )
        ex_load_word = Mux[32](s2l_hit, ram_wdata_w, ram.out2)
        ex_mem_shift = alu.out[0:2].zext(32) << 3
        ex_aligned   = ex_load_word >> ex_mem_shift
        ex_ram_load_val = Array[8, Logic[32]]([
            ex_aligned[0:8].sext(32),   # LB
            ex_aligned[0:16].sext(32),  # LH
            ex_aligned,                 # LW
            Logic[32](0),
            ex_aligned[0:8].zext(32),   # LBU
            ex_aligned[0:16].zext(32),  # LHU
            Logic[32](0),
            Logic[32](0),
        ])[ex_funct3]

        # CSR Read (read-only standard counters; unknown CSRs read as 0)
        time_cnt = cycles_r >> 4
        ex_csr_val = Map[12, Logic[32]](
            (0xC00, cycles_r[0:32]),
            (0xC01, time_cnt[0:32]),
            (0xC02, instret_r[0:32]),
            (0xC80, cycles_r[32:64]),
            (0xC81, time_cnt[32:64]),
            (0xC82, instret_r[32:64]),
            default=Logic[32](0),
        )[ex_csr_addr]

        # Unified writeback/forwarding result (incl. RAM loads!)
        ex_result = Mux[32](
            ex_is_load,
            ex_ram_load_val,
            Mux[32](
                ex_is_lui,
                ex_imm,
                Mux[32](
                    ex_is_jal | ex_is_jalr,
                    ex_pc_plus4,
                    Mux[32](ex_is_csr, ex_csr_val, alu.out),
                ),
            ),
        )

        # Branch & Jump Resolution
        br_eq   = (rs1_fwd == rs2_fwd)
        br_lt   = (rs1_fwd.si < rs2_fwd.si)
        br_ltu  = (rs1_fwd < rs2_fwd)
        br_cond = Array[8, Logic[1]]([
            br_eq, ~br_eq, Logic[1](0), Logic[1](0), br_lt, ~br_lt, br_ltu, ~br_ltu
        ])[ex_funct3]

        ex_is_jump    = ex_is_jal | ex_is_jalr
        actual_taken  = ex_is_jump | (ex_is_branch & br_cond)
        jalr_raw      = rs1_fwd + ex_imm
        jalr_target   = jalr_raw[1:32] @ Logic[1](0)  # Clear bit 0 per RV32I spec
        br_jal_target = ex_pc + ex_imm
        actual_target = Mux[32](
            actual_taken,
            Mux[32](ex_is_jalr, jalr_target, br_jal_target),
            ex_pc_plus4,
        )

        branch_mispred = ex_valid & (
            (actual_taken != ex_pred_taken)
            | (actual_taken & (actual_target != ex_pred_target))
        )
        fence_i_flush   = ex_valid & ex_is_fence_i
        redirect        = branch_mispred | fence_i_flush
        redirect_target = Mux[32](fence_i_flush, ex_pc_plus4, actual_target)

        # Opportunistic ID-stage branch / JALR resolution (1-cycle flush penalty
        # whenever operands do not depend on the instruction in EX or a MEM MMIO load!)
        ex_writes_rd     = ex_valid & ex_reg_write & (ex_rd != 0)
        id_mem_fwd_en    = mem_valid & mem_reg_write & (mem_rd != 0) & ~mem_is_mmio_load
        mem_mmio_load_rd = mem_valid & mem_is_mmio_load & (mem_rd != 0)

        id_rs1_dep_ex   = ex_writes_rd & (ex_rd == id_rs1)
        id_rs2_dep_ex   = ex_writes_rd & (ex_rd == id_rs2)
        id_rs1_dep_mmio = mem_mmio_load_rd & (mem_rd == id_rs1)
        id_rs2_dep_mmio = mem_mmio_load_rd & (mem_rd == id_rs2)

        id_br_resolve_en = (
            id_valid
            & id_is_branch
            & ~id_rs1_dep_ex
            & ~id_rs2_dep_ex
            & ~id_rs1_dep_mmio
            & ~id_rs2_dep_mmio
        )
        id_jalr_resolve_en = (
            id_valid
            & id_is_jalr
            & ~id_rs1_dep_ex
            & ~id_rs1_dep_mmio
        )
        id_resolve_en = id_br_resolve_en | id_jalr_resolve_en

        id_rs1_fwd = Mux[32](id_mem_fwd_en & (mem_rd == id_rs1), mem_result, id_rs1_val)
        id_rs2_fwd = Mux[32](id_mem_fwd_en & (mem_rd == id_rs2), mem_result, id_rs2_val)

        id_br_eq   = (id_rs1_fwd == id_rs2_fwd)
        id_br_lt   = (id_rs1_fwd.si < id_rs2_fwd.si)
        id_br_ltu  = (id_rs1_fwd < id_rs2_fwd)
        id_br_cond = Array[8, Logic[1]]([
            id_br_eq, ~id_br_eq, Logic[1](0), Logic[1](0),
            id_br_lt, ~id_br_lt, id_br_ltu, ~id_br_ltu,
        ])[id_funct3]

        id_actual_taken  = id_is_jalr | (id_is_branch & id_br_cond)
        id_jalr_raw      = id_rs1_fwd + id_imm
        id_jalr_target   = id_jalr_raw[1:32] @ Logic[1](0)
        id_br_target_res = id_pc + id_imm
        id_actual_target = Mux[32](
            id_actual_taken,
            Mux[32](id_is_jalr, id_jalr_target, id_br_target_res),
            id_pc_plus4,
        )
        id_mispred = id_resolve_en & (
            (id_actual_taken != id_pred_taken)
            | (id_actual_taken & (id_actual_target != id_pred_target))
        )
        id_redirect = id_mispred & ~redirect

        # Pass resolved outcome into EX so EX never double-flushes an ID-resolved branch
        ex_pred_taken_next  = Mux[1](id_resolve_en, id_actual_taken, id_pred_taken)
        ex_pred_target_next = Mux[32](id_resolve_en, id_actual_target, id_pred_target)

        # Predictor update & recovery logic
        if use_btb:
            # Tournament PHT update on every resolved conditional branch in EX
            pht_we_w.assign = ex_valid & ex_is_branch
            pht_disagree_actual = (actual_taken != ex_br_back)

            bim_inc = Mux[2](ex_bim_ctr == 3, Logic[2](3), ex_bim_ctr + 1)
            bim_dec = Mux[2](ex_bim_ctr == 0, Logic[2](0), ex_bim_ctr - 1)
            bim_new = Mux[2](pht_disagree_actual, bim_inc, bim_dec)
            bim_wdat_w.assign = bim_new - Logic[2](1)

            gsh_inc = Mux[2](ex_gsh_ctr == 3, Logic[2](3), ex_gsh_ctr + 1)
            gsh_dec = Mux[2](ex_gsh_ctr == 0, Logic[2](0), ex_gsh_ctr - 1)
            gsh_new = Mux[2](pht_disagree_actual, gsh_inc, gsh_dec)
            gsh_wdat_w.assign = gsh_new - Logic[2](1)

            ex_bim_ok  = (ex_bim_ctr[1] == pht_disagree_actual)
            ex_gsh_ok  = (ex_gsh_ctr[1] == pht_disagree_actual)
            cho_inc    = Mux[2](ex_cho_ctr == 3, Logic[2](3), ex_cho_ctr + 1)
            cho_dec    = Mux[2](ex_cho_ctr == 0, Logic[2](0), ex_cho_ctr - 1)
            cho_wdat_w.assign = Mux[2](
                ex_gsh_ok & ~ex_bim_ok,
                cho_inc,
                Mux[2](ex_bim_ok & ~ex_gsh_ok, cho_dec, ex_cho_ctr),
            )

            # GHR recovery on EX redirect > ID redirect > speculative IF shift
            ex_ghr_resolved = Mux[GHR_BITS](
                ex_is_branch,
                (ex_ghr << 1) | actual_taken.zext(GHR_BITS),
                ex_ghr,
            )
            id_ghr_resolved = Mux[GHR_BITS](
                id_is_branch,
                (id_ghr << 1) | id_actual_taken.zext(GHR_BITS),
                id_ghr,
            )
            ghr_if_next = Mux[GHR_BITS](
                if_is_branch & ~load_use_hazard,
                (ghr << 1) | if_pred_taken.zext(GHR_BITS),
                ghr,
            )
            ghr_next = Mux[GHR_BITS](
                redirect,
                ex_ghr_resolved,
                Mux[GHR_BITS](id_redirect, id_ghr_resolved, ghr_if_next),
            )

            # RAS recovery on EX redirect > ID redirect > speculative push/pop in IF
            ex_ras_sp_after = Mux[RAS_BITS](
                ex_ras_pop & ~ex_ras_push,
                ex_ras_sp - Logic[RAS_BITS](1),
                Mux[RAS_BITS](
                    ex_ras_push & ~ex_ras_pop,
                    ex_ras_sp + Logic[RAS_BITS](1),
                    ex_ras_sp,
                ),
            )
            id_ras_sp_after = Mux[RAS_BITS](
                id_ras_pop & ~id_ras_push,
                id_ras_sp - Logic[RAS_BITS](1),
                Mux[RAS_BITS](
                    id_ras_push & ~id_ras_pop,
                    id_ras_sp + Logic[RAS_BITS](1),
                    id_ras_sp,
                ),
            )
            if_ras_sp_after = Mux[RAS_BITS](
                if_ras_pop & ~if_ras_push,
                ras_sp - Logic[RAS_BITS](1),
                Mux[RAS_BITS](
                    if_ras_push & ~if_ras_pop,
                    ras_sp + Logic[RAS_BITS](1),
                    ras_sp,
                ),
            )
            ras_sp_next = Mux[RAS_BITS](
                redirect,
                ex_ras_sp_after,
                Mux[RAS_BITS](
                    id_redirect,
                    id_ras_sp_after,
                    Mux[RAS_BITS](load_use_hazard, ras_sp, if_ras_sp_after),
                ),
            )

            ex_ras_do_write = redirect & ex_ras_push
            id_ras_do_write = ~redirect & id_redirect & id_ras_push
            if_ras_do_write = ~redirect & ~id_redirect & ~load_use_hazard & if_ras_push
            ex_ras_widx = Mux[RAS_BITS](
                ex_ras_pop,
                ex_ras_sp - Logic[RAS_BITS](1),
                ex_ras_sp,
            )
            id_ras_widx = Mux[RAS_BITS](
                id_ras_pop,
                id_ras_sp - Logic[RAS_BITS](1),
                id_ras_sp,
            )
            if_ras_widx = Mux[RAS_BITS](
                if_ras_pop,
                ras_sp - Logic[RAS_BITS](1),
                ras_sp,
            )
            ras_we_w.assign = ex_ras_do_write | id_ras_do_write | if_ras_do_write
            ras_widx_w.assign = Mux[RAS_BITS](
                ex_ras_do_write,
                ex_ras_widx,
                Mux[RAS_BITS](id_ras_do_write, id_ras_widx, if_ras_widx),
            )
            ras_wdat_w.assign = Mux[31](
                ex_ras_do_write,
                ex_pc_plus4[1:32],
                Mux[31](id_ras_do_write, id_pc_plus4[1:32], if_pc_plus4[1:32]),
            )

            # Tagged indirect BTB update (for non-return JALRs only)
            ex_is_ind_jalr = ex_is_jalr & ~ex_is_ret
            btb_alloc      = ex_valid & ex_is_ind_jalr & ~ex_btb_hit & actual_taken
            btb_update     = ex_valid & ex_is_ind_jalr & ex_btb_hit
            btb_evict      = ex_valid & ~ex_is_ind_jalr & ex_btb_hit

            ctr_inc = Mux[2](ex_btb_ctr == 3, Logic[2](3), ex_btb_ctr + 1)
            ctr_dec = Mux[2](ex_btb_ctr == 0, Logic[2](0), ex_btb_ctr - 1)
            btb_we_w.assign    = btb_alloc | btb_update
            btb_w_tgt_w.assign = actual_target[1:32]
            btb_w_ctr_w.assign = Mux[2](
                btb_update,
                Mux[2](actual_taken, ctr_inc, ctr_dec),
                Logic[2](3),
            )
            ex_btb_mask = Logic[BTB_ENTRIES](1) << ex_btb_idx.zext(BTB_ENTRIES)

        # -------------------------------------------------------------------
        # Stage 4: MEM (MMIO Read Output & RAM Store Commit)
        # -------------------------------------------------------------------
        mem_data = Mux[32](mmio_read, io.data, mem_result)

        # -------------------------------------------------------------------
        # Next-Cycle Control
        # -------------------------------------------------------------------
        any_redirect = redirect | id_redirect
        stall = load_use_hazard & ~redirect
        pc_next = Mux[32](
            redirect,
            redirect_target,
            Mux[32](
                id_redirect,
                id_actual_target,
                Mux[32](stall, pc, if_pred_target),
            ),
        )

        # -------------------------------------------------------------------
        # Sequential Updates
        # -------------------------------------------------------------------
        with io.clk.posedge, io.rst.negedge:
            # Register file write & reads
            rf.write(wb_rd, wb_data, wb_wr_en)
            rf_raw1.assign = rf[id_rs1]
            rf_raw2.assign = rf[id_rs2]

            # Predictor updates & reads
            if use_btb:
                bim_rd.assign = bim_pht[if_bim_idx]
                gsh_rd.assign = gsh_pht[if_gsh_idx]
                cho_rd.assign = cho_pht[if_bim_idx]
                bim_pht.write(ex_bim_idx, bim_wdat_w, pht_we_w)
                gsh_pht.write(ex_gsh_idx, gsh_wdat_w, pht_we_w)
                cho_pht.write(ex_bim_idx, cho_wdat_w, pht_we_w)
                ghr.next = ghr_next

                ras_rd.assign = ras_mem[ras_rd_idx]
                ras_mem.write(ras_widx_w, ras_wdat_w, ras_we_w)
                ras_sp.next = ras_sp_next

                btb_tag_rd.assign = btb_tag[if_btb_idx]
                btb_tgt_rd.assign = btb_tgt[if_btb_idx]
                btb_ctr_rd.assign = btb_ctr[if_btb_idx]

                btb_tag.write(ex_btb_idx, ex_btb_tag, btb_we_w)
                btb_tgt.write(ex_btb_idx, btb_w_tgt_w, btb_we_w)
                btb_ctr.write(ex_btb_idx, btb_w_ctr_w, btb_we_w)

                btb_valid.next = (
                    (btb_valid | Mux[BTB_ENTRIES](btb_alloc, ex_btb_mask, Logic[BTB_ENTRIES](0)))
                    & ~Mux[BTB_ENTRIES](btb_evict, ex_btb_mask, Logic[BTB_ENTRIES](0))
                )

            # PC
            pc.next = pc_next

            # Performance counters
            cycles_r.next  = cycles_r + Logic[64](1)
            instret_r.next = Mux[64](wb_valid_r, instret_r + Logic[64](1), instret_r)
            stalls_r.next  = Mux[32](stall, stalls_r + Logic[32](1), stalls_r)
            flushes_r.next = Mux[32](any_redirect, flushes_r + Logic[32](1), flushes_r)

            # IF/ID update (flush on EX or ID redirect, hold on stall)
            id_valid.next       = Mux[1](any_redirect, Logic[1](0), Mux[1](stall, id_valid, Logic[1](1)))
            id_pc.next          = Mux[32](stall, id_pc, pc)
            id_pc_plus4.next    = Mux[32](stall, id_pc_plus4, if_pc_plus4)
            id_inst.next        = Mux[32](stall, id_inst, if_inst)
            id_pred_taken.next  = Mux[1](stall, id_pred_taken, if_pred_taken)
            id_pred_target.next = Mux[32](stall, id_pred_target, if_pred_target)
            id_btb_hit.next     = Mux[1](stall, id_btb_hit, if_btb_hit)
            id_btb_ctr.next     = Mux[2](stall, id_btb_ctr, if_btb_ctr_out)
            id_bim_ctr.next     = Mux[2](stall, id_bim_ctr, if_bim_ctr_out)
            id_gsh_ctr.next     = Mux[2](stall, id_gsh_ctr, if_gsh_ctr_out)
            id_cho_ctr.next     = Mux[2](stall, id_cho_ctr, if_cho_ctr_out)
            id_ghr.next         = Mux[GHR_BITS](stall, id_ghr, if_ghr_out)
            id_ras_sp.next      = Mux[RAS_BITS](stall, id_ras_sp, if_ras_sp_out)

            # ID/EX update (bubble on EX redirect or stall; ID-resolved branch proceeds!)
            ex_valid.next       = Mux[1](redirect | stall, Logic[1](0), id_valid)
            ex_pc.next          = id_pc
            ex_pc_plus4.next    = id_pc_plus4
            ex_rs1_val.next     = id_rs1_val
            ex_rs2_val.next     = id_rs2_val
            ex_imm.next         = id_imm
            ex_rs1.next         = id_rs1
            ex_rs2.next         = id_rs2
            ex_rd.next          = id_rd
            ex_funct3.next      = id_funct3
            ex_funct7_b5.next   = id_funct7_b5
            ex_csr_addr.next    = id_csr_addr
            ex_uses_rs2.next    = id_uses_rs2
            ex_is_op_reg.next   = id_is_op_reg
            ex_is_op_imm.next   = id_is_op_imm
            ex_is_lui.next      = id_is_lui
            ex_is_auipc.next    = id_is_auipc
            ex_is_jal.next      = id_is_jal
            ex_is_jalr.next     = id_is_jalr
            ex_is_branch.next   = id_is_branch
            ex_is_load.next     = id_is_load
            ex_is_store.next    = id_is_store
            ex_is_csr.next      = id_is_csr
            ex_is_fence_i.next  = id_is_fence_i
            ex_reg_write.next   = id_reg_write
            ex_pred_taken.next  = ex_pred_taken_next
            ex_pred_target.next = ex_pred_target_next
            ex_btb_hit.next     = id_btb_hit
            ex_btb_ctr.next     = id_btb_ctr
            ex_bim_ctr.next     = id_bim_ctr
            ex_gsh_ctr.next     = id_gsh_ctr
            ex_cho_ctr.next     = id_cho_ctr
            ex_ghr.next         = id_ghr
            ex_ras_sp.next      = id_ras_sp
            ex_ras_push.next    = id_ras_push
            ex_ras_pop.next     = id_ras_pop
            ex_is_ret.next      = id_is_ret
            ex_br_back.next     = id_br_back

            # EX/MEM update (never stalls)
            mem_valid.next        = ex_valid
            mem_pc.next           = ex_pc
            mem_alu_result.next   = alu.out
            mem_result.next       = ex_result
            mem_rs2_val.next      = rs2_fwd
            mem_rs2_needs_wb.next = ex_store_needs_wb_fwd
            mem_rd.next           = ex_rd
            mem_funct3.next       = ex_funct3
            mem_is_load.next      = ex_is_load
            mem_is_mmio_load.next = ex_is_mmio_load
            mem_is_store.next     = ex_is_store
            mem_reg_write.next    = ex_reg_write

            # MEM/WB update (never stalls)
            wb_valid_r.next      = mem_valid
            wb_pc_r.next         = mem_pc
            wb_result.next       = mem_result
            wb_mem_data.next     = mem_data
            wb_rd.next           = mem_rd
            wb_is_mmio_load.next = mem_is_mmio_load
            wb_reg_write.next    = mem_reg_write

        # -------------------------------------------------------------------
        # Outputs
        # -------------------------------------------------------------------
        io.write    = mmio_write
        io.read     = mmio_read
        io.rs2      = store_wdata

        io.pc       = pc
        io.inst     = if_inst
        io.taken    = ex_valid & actual_taken
        io.rs1      = rs1_fwd
        io.alu      = ex_result
        io.mem      = mem_data
        io.csr      = ex_csr_val

        io.cycles   = cycles_r
        io.instret  = instret_r
        io.stalls   = stalls_r
        io.flushes  = flushes_r
        io.wb_valid = wb_valid_r
        io.wb_pc    = wb_pc_r


# Drop-in alias matching examples/RV32I/core.py's Core()
Core = RV32I5Stage[0x80000, 64]


# ---------------------------------------------------------------------------
# Helpers: Binary Loader & Comprehensive RV32I Pipeline Self-Test
# ---------------------------------------------------------------------------
def load_binary(sim, path: str):
    with open(path, "rb") as f:
        raw = f.read()
    rem = len(raw) % 4
    if rem:
        raw += b"\x00" * (4 - rem)
    ram = sim.memories["RAM"]
    words = [int.from_bytes(raw[i : i + 4], "little") for i in range(0, len(raw), 4)]
    ram[: len(words)] = words


def build_selftest_program() -> list[int]:
    """Comprehensive RV32I + hazard + forwarding + predictor self-test.

    Prints "OK\\n" to MMIO 0x110000 and hangs on `done`. Any failed check
    jumps to `fail` (infinite loop without printing "OK\\n").
    """
    R = lambda f7, rs2, rs1, f3, rd: (f7 << 25) | (rs2 << 20) | (rs1 << 15) | (f3 << 12) | (rd << 7) | 0x33
    I = lambda imm, rs1, f3, rd, op=0x13: ((imm & 0xFFF) << 20) | (rs1 << 15) | (f3 << 12) | (rd << 7) | op
    S = lambda imm, rs2, rs1, f3: (((imm >> 5) & 0x7F) << 25) | (rs2 << 20) | (rs1 << 15) | (f3 << 12) | ((imm & 0x1F) << 7) | 0x23
    U = lambda imm20, rd, op=0x37: ((imm20 & 0xFFFFF) << 12) | (rd << 7) | op
    B = lambda off, rs2, rs1, f3: (((off >> 12) & 1) << 31) | (((off >> 5) & 0x3F) << 25) | (rs2 << 20) | (rs1 << 15) | (f3 << 12) | (((off >> 1) & 0xF) << 8) | (((off >> 11) & 1) << 7) | 0x63
    J = lambda off, rd: (((off >> 20) & 1) << 31) | (((off >> 1) & 0x3FF) << 21) | (((off >> 11) & 1) << 20) | (((off >> 12) & 0xFF) << 12) | (rd << 7) | 0x6F
    CSR = lambda csr, rs1, f3, rd: ((csr & 0xFFF) << 20) | (rs1 << 15) | (f3 << 12) | (rd << 7) | 0x73
    FENCE_I = 0x0000100F

    x0, ra, sp = 0, 1, 2
    t0, t1, t2, t3, t4, t5 = 5, 6, 7, 28, 29, 30
    a0, a1, a2, a3 = 10, 11, 12, 13
    NOP = I(0, x0, 0, x0)

    def li(rd, val):
        val &= 0xFFFFFFFF
        lo = val & 0xFFF
        hi = (val >> 12) & 0xFFFFF
        if lo >= 0x800:
            hi = (hi + 1) & 0xFFFFF
            lo = lo - 0x1000
        if hi == 0:
            return [I(lo, x0, 0, rd)]
        if lo == 0:
            return [U(hi, rd)]
        return [U(hi, rd), I(lo, rd, 0, rd)]

    # Tiny two-pass assembler with symbolic labels
    ops = []
    labels = {}

    def label(name):
        labels[name] = len(ops) * 4

    def emit(word):
        ops.append(word)

    def emit_list(words):
        ops.extend(words)

    def emit_b(f3, rs1, rs2, target):
        ops.append(("B", f3, rs1, rs2, target))

    def emit_j(rd, target):
        ops.append(("J", rd, target))

    def assert_eq(reg, expected):
        emit_list(li(t5, expected))
        emit_b(1, reg, t5, "fail")  # bne reg, t5, fail

    # Setup MMIO base and scratch RAM
    emit_list(li(t0, 0x110000))
    emit_list(li(sp, 0x400))

    # 1. Back-to-back EX->EX & MEM->EX & WB->ID forwarding + ALU ops
    emit(I(10, x0, 0, t1))        # t1 = 10
    emit(I(-3, t1, 0, t2))        # t2 = 7   (EX->EX on t1, negative ADDI imm!)
    emit(R(0x20, t1, t2, 0, t3))  # t3 = -3  (SUB, EX->EX on t2, MEM->EX on t1)
    emit(I(2, t3, 1, t4))         # t4 = -12 (SLLI)
    emit(R(0x00, t2, t4, 0, t4))  # t4 = -5
    emit(NOP)
    emit(NOP)
    emit(I(0, t4, 0, t4))         # WB->ID check (3 cycles after)
    assert_eq(t4, -5)

    # Full ALU sanity
    emit_list(li(a0, -51))
    emit_list(li(a1, 13))
    emit(R(0x00, a1, a0, 0, a2)); assert_eq(a2, -38)        # ADD
    emit(R(0x20, a1, a0, 0, a2)); assert_eq(a2, -64)        # SUB
    emit(R(0x00, a1, a0, 1, a2)); assert_eq(a2, (-51 << 13) & 0xFFFFFFFF)  # SLL
    emit(R(0x00, a1, a0, 2, a2)); assert_eq(a2, 1)          # SLT
    emit(R(0x00, a1, a0, 3, a2)); assert_eq(a2, 0)          # SLTU
    emit(R(0x00, a1, a0, 4, a2)); assert_eq(a2, (-51 ^ 13) & 0xFFFFFFFF)   # XOR
    emit(R(0x00, a1, a0, 5, a2)); assert_eq(a2, ((-51 & 0xFFFFFFFF) >> 13))  # SRL
    emit(R(0x20, a1, a0, 5, a2)); assert_eq(a2, (-51 >> 13) & 0xFFFFFFFF)  # SRA
    emit(R(0x00, a1, a0, 6, a2)); assert_eq(a2, (-51 | 13) & 0xFFFFFFFF)   # OR
    emit(R(0x00, a1, a0, 7, a2)); assert_eq(a2, (-51 & 13) & 0xFFFFFFFF)   # AND
    emit(I(0x402, a0, 5, a2));    assert_eq(a2, (-51 >> 2) & 0xFFFFFFFF)   # SRAI
    emit(I(-1, a0, 2, a2));       assert_eq(a2, 1)          # SLTI
    emit(I(1, a0, 3, a2));        assert_eq(a2, 0)          # SLTIU
    emit(I(0xFF, a0, 7, a2));     assert_eq(a2, (-51 & 0xFF))  # ANDI
    emit(I(0x0F, a1, 6, a2));     assert_eq(a2, 15)         # ORI
    emit(I(0x0F, a1, 4, a2));     assert_eq(a2, 2)          # XORI

    # 2. x0 hardwired to zero (attempted write to x0 MUST NOT forward!)
    emit(I(123, x0, 0, x0))
    emit(I(0, x0, 0, a0))         # immediate consumer of x0
    assert_eq(a0, 0)

    # 3. All 6 branch types (taken & not taken, incl. equal operands)
    emit_list(li(t1, 10))
    emit_list(li(t2, -3))
    emit_b(0, t1, t2, "fail")     # beq NT
    emit_b(1, t1, t1, "fail")     # bne NT
    emit_b(4, t1, t2, "fail")     # blt NT
    emit_b(4, t1, t1, "fail")     # blt equal NT
    emit_b(5, t2, t1, "fail")     # bge NT
    emit_b(6, t2, t1, "fail")     # bltu NT
    emit_b(7, t1, t2, "fail")     # bgeu NT
    emit_b(0, t1, t1, "br1"); emit_j(x0, "fail"); label("br1")
    emit_b(1, t1, t2, "br2"); emit_j(x0, "fail"); label("br2")
    emit_b(4, t2, t1, "br3"); emit_j(x0, "fail"); label("br3")
    emit_b(5, t1, t2, "br4"); emit_j(x0, "fail"); label("br4")
    emit_b(5, t1, t1, "br5"); emit_j(x0, "fail"); label("br5")
    emit_b(6, t1, t2, "br6"); emit_j(x0, "fail"); label("br6")
    emit_b(7, t2, t1, "br7"); emit_j(x0, "fail"); label("br7")
    emit_b(7, t1, t1, "br8"); emit_j(x0, "fail"); label("br8")

    # 4. Flush verification: wrong-path instructions after taken branch MUST NOT commit
    emit(I(42, x0, 0, a3))
    emit_b(0, t1, t1, "flush_ok")
    emit(I(99, x0, 0, a3))        # MUST be flushed
    emit(S(8, a3, sp, 2))         # MUST be flushed
    label("flush_ok")
    assert_eq(a3, 42)

    # 5. Loads/Stores (LB, LH, LW, LBU, LHU, SB, SH, SW) & sub-word offsets
    emit_list(li(a1, 0x112233FE))
    emit(S(0, a1, sp, 2))                     # sw 0x112233FE -> sp[0]
    emit(I(0, sp, 0, a2, 0x03)); assert_eq(a2, -2)          # lb off 0
    emit(I(0, sp, 4, a2, 0x03)); assert_eq(a2, 0xFE)        # lbu off 0
    emit(I(0, sp, 1, a2, 0x03)); assert_eq(a2, 0x33FE)      # lh off 0
    emit(I(0, sp, 5, a2, 0x03)); assert_eq(a2, 0x33FE)      # lhu off 0
    emit(I(2, sp, 0, a2, 0x03)); assert_eq(a2, 0x22)        # lb off 2
    emit(I(3, sp, 0, a2, 0x03)); assert_eq(a2, 0x11)        # lb off 3
    emit_list(li(a1, 0xAB))
    emit(S(1, a1, sp, 0))                     # sb 0xAB -> sp[1] => 0x1122ABFE
    emit(I(0, sp, 2, a2, 0x03)); assert_eq(a2, 0x1122ABFE)
    emit_list(li(a1, 0xCDEF))
    emit(S(2, a1, sp, 1))                     # sh 0xCDEF -> sp[2..3] => 0xCDEFABFE
    emit(I(0, sp, 2, a2, 0x03)); assert_eq(a2, 0xCDEFABFE)

    # 6. Hazard torture tests
    # 6a. Load-use stall on rs1
    emit_list(li(a0, 77))
    emit(S(4, a0, sp, 2))
    emit(I(4, sp, 2, a1, 0x03))
    emit(I(3, a1, 0, a2))         # immediate consumer on rs1 -> stall 1 cycle
    assert_eq(a2, 80)

    # 6b. Load-use stall on rs2
    emit(I(4, sp, 2, a1, 0x03))
    emit(R(0x00, a1, a2, 0, a3))  # 80 + 77 = 157 (rs2 stall!)
    assert_eq(a3, 157)

    # 6c. Zero-stall load->store data forwarding (lw x; sw x)
    emit(I(4, sp, 2, a1, 0x03))   # a1 = 77
    emit(S(8, a1, sp, 2))         # sw a1 -> sp[8] (MEM/WB -> MEM forward!)
    emit(I(8, sp, 2, a2, 0x03))
    assert_eq(a2, 77)

    # 6d. Subtle overwrite test: lw a1; addi a1, x0, 99; sw a1
    emit(I(4, sp, 2, a1, 0x03))   # a1 = 77 (in-flight load)
    emit(I(99, x0, 0, a1))        # a1 = 99 (supersedes load!)
    emit(S(12, a1, sp, 2))        # must store 99, NOT 77!
    emit(I(12, sp, 2, a2, 0x03))
    assert_eq(a2, 99)

    # 6e. Load->store ADDRESS dependency (must stall!)
    emit(S(16, sp, sp, 2))        # store pointer `sp` at sp[16]
    emit_list(li(a2, 0x5A5A))
    emit(I(16, sp, 2, a1, 0x03))  # a1 = sp
    emit(S(20, a2, a1, 2))        # sw 0x5A5A -> 20(a1)
    emit(I(20, sp, 2, a3, 0x03))
    assert_eq(a3, 0x5A5A)

    # 6f. Load->branch dependency (must stall & forward!)
    emit(I(4, sp, 2, a1, 0x03))   # a1 = 77
    emit_list(li(a2, 77))
    emit_b(0, a1, a2, "ld_br_ok")
    emit_j(x0, "fail")
    label("ld_br_ok")

    # 6g. AUIPC / JAL / JALR immediate forwarding & odd-target LSB clearing
    label("auipc_here")
    emit(U(0, a0, 0x17))          # (+0)  auipc a0, 0        -> a0 = P
    emit(I(17, a0, 0, a1))        # (+4)  a1 = P + 17 (odd!)
    emit(I(0, a1, 0, ra, 0x67))   # (+8)  jalr ra, 0(a1)     -> ra = P+12, PC = P+16
    emit_j(x0, "fail")            # (+12) skipped
    emit(I(4, ra, 0, a2))         # (+16) a2 = ra + 4 = P+16 (forwards ra immediately)
    emit(U(0, a3, 0x17))          # (+20) a3 = P + 20
    emit(I(4, a2, 0, a2))         # (+24) a2 = P + 20
    emit_b(1, a2, a3, "fail")     # (+28) bne a2, a3, fail

    # 6h. Indirect JALR target-change test (forces BTB target mispredict & recovery!)
    emit_list(li(a0, 0))
    label("jalr_loop")
    emit(U(0, a1, 0x17))          # (+0)  auipc a1, 0
    emit_b(1, a0, x0, "use_t2")   # (+4)
    emit(I(28, a1, 0, a2))        # (+8)  first pass  -> +28 (tgt1)
    emit_j(x0, "do_jalr")         # (+12)
    label("use_t2")
    emit(I(36, a1, 0, a2))        # (+16) second pass -> +36 (tgt2)
    label("do_jalr")
    emit(I(0, a2, 0, x0, 0x67))   # (+20)
    emit_j(x0, "fail")            # (+24) skipped
    emit_j(x0, "tgt1")            # (+28)
    emit_j(x0, "fail")            # (+32) skipped
    emit_j(x0, "tgt2")            # (+36)
    label("tgt1")
    emit(I(1, x0, 0, a0))
    emit_j(x0, "jalr_loop")
    label("tgt2")

    # 7. FENCE.I self-modifying code test (write `addi a0, x0, 55` at patch_slot)
    emit_list(li(a1, I(55, x0, 0, a0)))
    emit(U(0, a2, 0x17))          # a2 = PC
    emit(S(12, a1, a2, 2))        # patch 3 instructions ahead
    emit(FENCE_I)                 # flush IF/ID & ID/EX so patched insn fetches cleanly
    emit(I(0, x0, 0, a0))         # patch_slot (overwritten to `addi a0, x0, 55`)
    assert_eq(a0, 55)

    # 8. CSR counters (rdcycle & rdinstret must advance and cycle >= instret)
    emit(CSR(0xC00, x0, 2, a0))   # rdcycle a0
    emit(CSR(0xC02, x0, 2, a1))   # rdinstret a1
    emit_b(0, a0, x0, "fail")     # cycle != 0
    emit_b(0, a1, x0, "fail")     # instret != 0
    emit_b(6, a0, a1, "fail")     # fail if cycle <u instret

    # 9. Tight loop (exercises BTB + BTFNT; should run at ~1.0 CPI)
    emit(I(32, x0, 0, a0))
    emit(I(0, x0, 0, a1))
    label("tight_loop")
    emit(I(1, a1, 0, a1))
    emit(I(-1, a0, 0, a0))
    emit_b(1, a0, x0, "tight_loop")
    assert_eq(a1, 32)

    # 10. MMIO output: "OK\n"
    emit(I(ord("O"), x0, 0, a0)); emit(S(0, a0, t0, 0))
    emit(I(ord("K"), x0, 0, a0)); emit(S(0, a0, t0, 0))
    emit(I(ord("\n"), x0, 0, a0)); emit(S(0, a0, t0, 0))
    label("done")
    emit_j(x0, "done")

    label("fail")
    emit_j(x0, "fail")

    # Pass 2: resolve labels
    prog = []
    for idx, item in enumerate(ops):
        if isinstance(item, int):
            prog.append(item)
        elif item[0] == "B":
            _, f3, rs1, rs2, target = item
            off = labels[target] - idx * 4
            prog.append(B(off, rs2, rs1, f3))
        elif item[0] == "J":
            _, rd, target = item
            off = labels[target] - idx * 4
            prog.append(J(off, rd))
    return prog


def run_selftest(btb_entries: int = 64, max_ticks: int = 5000):
    print(f"[Self-Test] Compiling RV32I5Stage (BTB_ENTRIES={btb_entries})...")
    cpu = RV32I5Stage[0x80000, btb_entries]()

    with cpu.simulate() as sim:
        ram = sim.memories["RAM"]
        prog = build_selftest_program()
        ram[: len(prog)] = prog

        io = sim.io
        io.rst = 0
        sim.tick()
        io.rst = 1

        output = []
        for ticks in range(max_ticks):
            if io.write:
                output.append(chr(io.rs2 & 0xFF))
            sim.tick()
            if "".join(output) == "OK\n":
                break

        result = "".join(output)
        cpi = io.cycles / io.instret if io.instret else 0.0
        print(
            f"[Self-Test] Output: {result!r} | cycles={io.cycles} "
            f"instret={io.instret} CPI={cpi:.2f} stalls={io.stalls} flushes={io.flushes}"
        )
        assert result == "OK\n", f"Self-test failed (pc=0x{io.pc:x}), got {result!r}"
        print("[Self-Test] Passed!")


def run_firmware(firmware_path: str, commands: str = "[i for i in range(10)]\r\n", max_ticks: int = 5_000_000):
    print(f"[Sim] Compiling RV32I5Stage for {firmware_path}...")
    cpu = Core()

    with cpu.simulate() as sim:
        load_binary(sim, firmware_path)
        read_queue = list(commands)

        io = sim.io
        io.rst = 0
        sim.tick()
        io.rst = 1

        print("[Sim] Running firmware...")
        for _ in range(max_ticks):
            if io.write:
                sys.stdout.write(chr(io.rs2 & 0xFF))
                sys.stdout.flush()
            if io.read:
                if read_queue:
                    io.data = ord(read_queue.pop(0))
                else:
                    ch = sys.stdin.read(1)
                    if not ch:
                        break
                    io.data = ord(ch)
            sim.tick()

        cpi = io.cycles / io.instret if io.instret else 0.0
        print(
            f"\n[Sim] Done | cycles={io.cycles} instret={io.instret} "
            f"CPI={cpi:.2f} stalls={io.stalls} flushes={io.flushes}"
        )


if __name__ == "__main__":
    if "--verilog" in sys.argv:
        print(Core().verilog())
        sys.exit(0)

    if "--selftest" in sys.argv:
        run_selftest(btb_entries=64)
        run_selftest(btb_entries=0)
        sys.exit(0)

    run_selftest(btb_entries=64)
    run_selftest(btb_entries=0)

    candidates = [a for a in sys.argv[1:] if not a.startswith("-")] + [
        "examples/RV32I/program/progr11am.bin",
        "examples/RV32I/micropython.bin",
    ]
    fw = next((p for p in candidates if os.path.isfile(p)), None)
    if fw:
        run_firmware(fw)