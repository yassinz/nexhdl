from nexhdl import Module, INPUT, OUTPUT, Logic, Clock, Reset, Reg, Mux, Param, Map


QuarterDivisible = Param[int](lambda x: x >= 4 and x % 4 == 0, "CLK_DIV must be a multiple of 4")


class I2cMaster[CLK_DIV: QuarterDivisible](Module):
    """
    Simplified I2C Master (single-byte write, no clock stretching or arbitration).
    Parameters:
        CLK_DIV: Cycles per SCL period. Must be a multiple of 4.

    Every bit lasts four quarter periods (phases):
        phase 0: SCL low   (SDA may change)
        phase 1: SCL high
        phase 2: SCL high  (ACK is sampled)
        phase 3: SCL low
    START and STOP are the only places where SDA moves while SCL is high.
    A NACK skips straight to STOP.
    """
    clk:    INPUT[Clock]
    rst:    INPUT[Reset]

    # User Interface
    addr:     INPUT[Logic[7]]
    data:     INPUT[Logic[8]]
    start:    INPUT[Logic[1]]
    ready:    OUTPUT[Logic[1]]
    busy:     OUTPUT[Logic[1]]
    ack_err:  OUTPUT[Logic[1]]

    # I2C Bus (Open-Drain Model)
    scl_o:    OUTPUT[Logic[1]]
    sda_o:    OUTPUT[Logic[1]]
    sda_i:    INPUT[Logic[1]]

    def build(self, io):
        Q_PERIOD = CLK_DIV // 4
        CNT_W = Q_PERIOD.bit_length()

        states = [Logic[3](i) for i in range(7)]
        (S_IDLE, S_START, S_ADDR, S_ACK1, S_DATA, S_ACK2, S_STOP) = states

        state      = Reg[Logic[3]](init=S_IDLE)
        shift_reg  = Reg[Logic[8]]()
        data_reg   = Reg[Logic[8]]()
        bit_idx    = Reg[Logic[3]]()
        counter    = Reg[Logic[CNT_W]]()
        phase      = Reg[Logic[2]](init=0)

        scl_o_reg  = Reg[Logic[1]](init=1)
        sda_o_reg  = Reg[Logic[1]](init=1)
        ack_error  = Reg[Logic[1]](init=0)

        idle    = state == S_IDLE
        q_tick  = counter == (Q_PERIOD - 1)
        p_done  = q_tick & (phase == 3)
        sending = (state == S_ADDR) | (state == S_DATA)
        byte_done = p_done & (bit_idx == 7)
        accept  = idle & io.start

        next_state = Map[3, Logic[3]](
            (S_IDLE,  Mux[Logic[3]](io.start, S_START, S_IDLE)),
            (S_START, Mux[Logic[3]](p_done, S_ADDR, S_START)),
            (S_ADDR,  Mux[Logic[3]](byte_done, S_ACK1, S_ADDR)),
            (S_ACK1,  Mux[Logic[3]](p_done, Mux[Logic[3]](ack_error, S_STOP, S_DATA), S_ACK1)),
            (S_DATA,  Mux[Logic[3]](byte_done, S_ACK2, S_DATA)),
            (S_ACK2,  Mux[Logic[3]](p_done, S_STOP, S_ACK2)),
            (S_STOP,  Mux[Logic[3]](p_done, S_IDLE, S_STOP)),
            default=S_IDLE
        )[state]

        # Bus levels for the current state and phase
        bit_clock = (phase == 1) | (phase == 2)
        scl = Map[3, Logic[1]](
            (S_IDLE,  Logic[1](1)),
            (S_START, phase != 3),
            (S_STOP,  phase != 0),
            default=bit_clock
        )[state]
        sda = Map[3, Logic[1]](
            (S_START, ~phase[1]),       # high, high, low, low
            (S_ADDR,  shift_reg[7]),
            (S_DATA,  shift_reg[7]),
            (S_STOP,  phase[1]),        # low, low, high, high
            default=Logic[1](1)         # idle, or released for ACK
        )[state]

        with io.clk.posedge, io.rst.negedge:
            state.next   = next_state
            counter.next = Mux[Logic[CNT_W]](q_tick | idle, Logic[CNT_W](0), counter + 1)
            phase.next   = Mux[Logic[2]](idle, Logic[2](0),
                           Mux[Logic[2]](q_tick, phase + 1, phase))

            data_reg.next  = Mux[Logic[8]](accept, io.data, data_reg)
            shift_reg.next = Mux[Logic[8]](accept, io.addr @ Logic[1](0),   # R/W = 0: write
                             Mux[Logic[8]]((state == S_ACK1) & p_done, data_reg,
                             Mux[Logic[8]](sending & p_done, shift_reg << 1, shift_reg)))
            bit_idx.next   = Mux[Logic[3]](accept, Logic[3](0),
                             Mux[Logic[3]](sending & p_done, bit_idx + 1, bit_idx))

            is_ack_sample = ((state == S_ACK1) | (state == S_ACK2)) & q_tick & (phase == 2)
            ack_error.next = Mux[Logic[1]](accept, Logic[1](0),
                             Mux[Logic[1]](is_ack_sample, ack_error | io.sda_i, ack_error))

            scl_o_reg.next = scl
            sda_o_reg.next = sda

        io.ready   = idle
        io.busy    = ~idle
        io.ack_err = ack_error
        io.scl_o   = scl_o_reg
        io.sda_o   = sda_o_reg


def transfer(sim, addr, data, ack):
    """Run one write, watching the bus like a slave would. Returns (bits, start/stop events)."""
    io = sim.io
    io.sda_i = 0 if ack else 1
    io.addr, io.data, io.start = addr, data, 1
    sim.tick()
    io.start = 0

    prev_scl, prev_sda = 1, 1
    bits, events = [], []
    for _ in range(1000):
        sim.tick()
        scl, sda = io.scl_o, io.sda_o
        if prev_scl and scl and sda != prev_sda:
            events.append("STOP" if sda else "START")
        if scl and not prev_scl:
            bits.append(sda)
        prev_scl, prev_sda = scl, sda
        if io.ready:
            return bits, events
    raise AssertionError("transfer did not finish")


def byte(bits):
    return int("".join(str(b) for b in bits), 2)


if __name__ == "__main__":
    print("--- Simulating I2C Master ---")
    # Low frequency for fast simulation
    CLK_DIV = 16
    i2c = I2cMaster[CLK_DIV]()
    print(i2c.verilog())
    
    with i2c.simulate() as sim:
        sim.vcd("i2c_master.vcd")
        sim.io.rst = 0; sim.tick(); sim.io.rst = 1

        # Write 0xC3 to address 0x55, slave acknowledges
        bits, events = transfer(sim, 0x55, 0xC3, ack=True)
        assert events == ["START", "STOP"], events
        # 8 address/RW bits, ACK, 8 data bits, ACK, and the SCL rise of STOP
        assert len(bits) == 19, bits
        assert byte(bits[0:8]) == 0x55 << 1
        assert byte(bits[9:17]) == 0xC3
        assert sim.io.ack_err == 0
        print(f"Sent address 0x{byte(bits[0:8]) >> 1:02x}, data 0x{byte(bits[9:17]):02x}")

        # No acknowledge: stop after the address byte
        bits, events = transfer(sim, 0x2A, 0xFF, ack=False)
        assert events == ["START", "STOP"], events
        assert len(bits) == 10, bits
        assert sim.io.ack_err == 1
        print("NACK reported and transfer aborted")

    print("\n✓ I2C Example Successful!")
