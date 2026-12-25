"""
ECC memory: Hamming SECDED (single error correct, double error detect).

Simulation can only sample this design: a 32-bit word has 4 billion values, and
each codeword has 741 different two-bit faults. Z3 proves all of them at once.

What this shows:
  * Python as the hardware generator: the parity trees are built with loops
  * One generic design for any power-of-two width, from the same source
  * Formal proof over every data value and every fault position
  * A counterexample when the hardware is subtly wrong
  * Fault injection into a simulated memory
  * SystemVerilog export

Run:
    python examples/ecc_memory.py
"""

import random

from nexhdl import *


DataWidth = Param[int](lambda k: k >= 4 and k & (k - 1) == 0,
                       "K must be a power of two, at least 4")


# Codeword layout for K data bits (K + clog2(K) + 2 bits in total):
#   bit 0               overall parity
#   bits 1, 2, 4, 8...  Hamming parity bits
#   all other bits      data, in order
def data_positions(k):
    positions, p = [], 3
    while len(positions) < k:
        if p & (p - 1):          # not a power of two
            positions.append(p)
        p += 1
    return positions


def xor_all(bits):
    total = Logic[1](0)
    for b in bits:
        total = total ^ b
    return total


def pack(bits):
    """List of 1-bit signals (index 0 = LSB) to one word."""
    word = bits[0]
    for b in bits[1:]:
        word = b @ word
    return word


class Encoder[K: DataWidth](Module):
    data: INPUT[Logic[K]]
    code: OUTPUT[Logic[K + clog2(K) + 2]]

    def build(self, io):
        n = K + clog2(K) + 1                 # highest Hamming position
        word = [Logic[1](0)] * (n + 1)
        for i, p in enumerate(data_positions(K)):
            word[p] = io.data[i]
        for j in range(n.bit_length()):      # parity bit at position 2**j
            word[1 << j] = xor_all(word[p] for p in range(1, n + 1)
                                   if p & (1 << j) and p != 1 << j)
        word[0] = xor_all(word[1:])
        io.code = pack(word)


class Decoder[K: DataWidth](Module):
    code:          INPUT[Logic[K + clog2(K) + 2]]
    data:          OUTPUT[Logic[K]]
    corrected:     OUTPUT[Logic[1]]
    uncorrectable: OUTPUT[Logic[1]]

    def build(self, io):
        n = K + clog2(K) + 1
        r = n.bit_length()

        # The syndrome is the position of a single flipped bit
        syndrome = pack([xor_all(io.code[p] for p in range(1, n + 1) if p & (1 << j))
                         for j in range(r)])
        odd = xor_all(io.code[p] for p in range(n + 1))   # odd number of flips
        in_range = syndrome <= n

        io.corrected = odd & in_range
        io.uncorrectable = (~odd & (syndrome != 0)) | (odd & ~in_range)
        io.data = pack([io.code[p] ^ (odd & (syndrome == p)) for p in data_positions(K)])


class Proof[K: DataWidth](Module):
    """Harness: encode any word, damage it in any way, decode. All inputs are free."""
    data: INPUT[Logic[K]]
    i:    INPUT[Logic[clog2(K + clog2(K) + 2)]]    # first faulty bit
    j:    INPUT[Logic[clog2(K + clog2(K) + 2)]]    # second faulty bit
    ok:   OUTPUT[Logic[1]]

    def build(self, io):
        width = K + clog2(K) + 2
        code = Encoder[K](data=io.data).code

        hit_i = Logic[width](1) << io.i.zext(width)
        hit_j = Logic[width](1) << io.j.zext(width)
        Assume((io.i.zext(8) < width) & (io.j.zext(8) < width) & (io.i != io.j),
               "two_distinct_bits")

        clean  = Decoder[K](code=code)
        single = Decoder[K](code=code ^ hit_i)
        double = Decoder[K](code=code ^ hit_i ^ hit_j)

        Assert((clean.data == io.data) & ~clean.corrected & ~clean.uncorrectable,
               "clean_word_passes")
        Assert((single.data == io.data) & single.corrected & ~single.uncorrectable,
               "any_single_flip_corrected")
        Assert(double.uncorrectable & ~double.corrected, "any_double_flip_detected")

        io.ok = single.data == io.data


class EccRam[DEPTH: int, K: DataWidth](Module):
    """RAM that stores codewords and repairs single-bit upsets on read."""
    clk:           INPUT[Clock]
    rst:           INPUT[Reset]
    we:            INPUT[Logic[1]]
    addr:          INPUT[Logic[clog2(DEPTH)]]
    din:           INPUT[Logic[K]]
    dout:          OUTPUT[Logic[K]]
    corrected:     OUTPUT[Logic[1]]
    uncorrectable: OUTPUT[Logic[1]]
    fixes:         OUTPUT[Logic[16]]     # repaired reads so far

    def build(self, io):
        mem = Mem[DEPTH, Logic[K + clog2(K) + 2]](name="store")
        fixes = Reg[Logic[16]](init=0)
        code = Encoder[K](data=io.din).code

        with io.clk.posedge, io.rst.negedge:
            word = mem[io.addr]
            mem.write(io.addr, code, io.we)
            dec = Decoder[K](code=word)
            fixes.next = Mux[16](dec.corrected & ~io.we, fixes + 1, fixes)

        io.dout = dec.data
        io.corrected = dec.corrected
        io.uncorrectable = dec.uncorrectable
        io.fixes = fixes


class Limit[K: DataWidth](Module):
    """A claim that is too strong: three flips are never mistaken for one."""
    data:  INPUT[Logic[K]]
    fault: INPUT[Logic[K + clog2(K) + 2]]      # any error pattern
    ok:    OUTPUT[Logic[1]]

    def build(self, io):
        code = Encoder[K](data=io.data).code
        dec = Decoder[K](code=code ^ io.fault)

        flips = Logic[8](0)
        for b in range(K + clog2(K) + 2):
            flips = flips + io.fault[b].zext(8)
        Assume(flips == 3, "three_flips")

        Assert(dec.uncorrectable, "triple_flip_detected")
        io.ok = dec.uncorrectable


def prove():
    print("[1/3] Proving for every data word and every fault position")
    for k in (8, 16, 32):
        result = Proof[k]().verify(bound=1)
        print(result)
        assert result.passed

    print("\nAnd the limit of the code, found by the solver:")
    result = Limit[8]().verify(bound=1)
    print(result)
    assert result["triple_flip_detected"].status == "falsified"
    result["triple_flip_detected"].write_vcd("ecc_triple_flip.vcd")
    print("      Three flips can be miscorrected. Trace: ecc_triple_flip.vcd")


def bombard(words=64):
    print(f"\n[2/3] Fault injection into a {words}-word ECC RAM")
    rng = random.Random(2026)
    values = [rng.getrandbits(32) for _ in range(words)]

    with EccRam[words, 32]().simulate() as sim:
        io, store = sim.io, sim.memories["store"]
        io.rst = 0; io.we = 0; io.addr = 0; io.din = 0
        sim.tick()
        io.rst = 1

        io.we = 1
        for a, v in enumerate(values):
            io.addr, io.din = a, v
            sim.tick()
        io.we = 0

        # One cosmic ray per word, and a second one in every eighth word
        doubles = set(range(0, words, 8))
        for a in range(words):
            for bit in rng.sample(range(39), 2 if a in doubles else 1):
                store[a] = store[a] ^ (1 << bit)

        repaired = lost = 0
        for a, v in enumerate(values):
            io.addr = a
            sim.step()
            if io.uncorrectable:
                assert a in doubles
                lost += 1
            else:
                assert io.corrected and io.dout == v
                repaired += 1
            sim.tick()

        assert (repaired, lost, io.fixes) == (words - len(doubles), len(doubles), repaired)
        print(f"      {repaired} words repaired, {lost} double faults flagged, 0 silent errors")


if __name__ == "__main__":
    prove()
    bombard()

    print("\n[3/3] SystemVerilog")
    sv = EccRam[64, 32]().verilog()
    print(f"      Generated {sv.count(chr(10))} lines")
