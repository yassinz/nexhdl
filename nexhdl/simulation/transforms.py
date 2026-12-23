"""CIRCT IR transformations and lowering passes"""

from circt.passmanager import PassManager
import circt
from circt.support import _walk_with_filter as walk_with_filter
from circt.ir import WalkResult, WalkOrder
from circt.dialects import hw, seq, llvm
from .states import get_states_info





def hlmem_to_firmem(module):
    """Convert seq.hlmem operations to seq.firmem"""
    hlmem_ops = []
    
    def callback(op):
        hlmem_ops.append(op)
        return WalkResult.ADVANCE
    
    walk_with_filter(module.operation, ["seq.hlmem"], callback, WalkOrder.POST_ORDER)
    
    for op in hlmem_ops:
        numWords, wordType = str(op.result.type)[11:-1].split('x')
        bitWidth = hw.get_bitwidth(circt.ir.Type.parse(wordType))
        mem_type = circt.ir.Type.parse(f"!seq.firmem<{numWords} x {bitWidth}>")
        
        hlmem = op.opview
        clk = hlmem.clk
        rst = hlmem.rst
        name = hlmem.name
        
        with circt.ir.InsertionPoint(op):
            ruw = circt.ir.Attribute.parse("0 : i32")
            wuw = circt.ir.Attribute.parse("0 : i32")
            firmem = seq.firmem(mem_type, 1, 1, ruw, wuw, name=name)

        # Collect uses first to avoid mutating the use-list during iteration
        uses = list(op.result.uses)
        max_read_latency = None
        for use in uses:
            user_op = use.owner
            if user_op.name == "seq.read":
                with circt.ir.InsertionPoint(user_op):
                    address = user_op.addresses[0]
                    read_op = seq.firmem_read_port(firmem, address, clk, enable=user_op.rdEn)
                # Track the maximum read latency across all read ports
                latency_val = user_op.latency.value
                if max_read_latency is None or latency_val > max_read_latency:
                    max_read_latency = latency_val
                user_op.result.replace_all_uses_with(read_op)
                user_op.erase()

            elif user_op.name == "seq.write":
                with circt.ir.InsertionPoint(user_op):
                    address = user_op.addresses[0]
                    write_op = seq.firmem_write_port(firmem, address, clk, user_op.inData, enable=user_op.wrEn)
                firmem.owner.opview.writeLatency = circt.ir.Attribute.parse(f"{user_op.latency.value} : i32")
                user_op.erase()

        # Set readLatency once, using the maximum latency seen across all read ports
        if max_read_latency is not None:
            firmem.owner.opview.readLatency = circt.ir.Attribute.parse(f"{max_read_latency} : i32")
        
        op.erase()


_VERIF_STATEMENTS = [
    "verif.assert", "verif.assume", "verif.cover",
    "verif.clocked_assert", "verif.clocked_assume", "verif.clocked_cover",
]


def _collect_ops(module, pred):
    ops = []

    def callback(op):
        if pred(op.operation.name):
            ops.append(op)
        return WalkResult.ADVANCE

    module.operation.walk(callback, WalkOrder.POST_ORDER)
    return ops


def strip_verif(module):
    """
    Remove every verification construct, keeping the hardware.

    Statements (assert/assume/cover, clocked or not) and the ltl ops that only fed them are
    erased. `verif.has_been_reset` and `verif.symbolic_value` have no simulation meaning and
    are replaced by zero.
    """
    for op in _collect_ops(module, lambda n: n in _VERIF_STATEMENTS):
        op.erase()

    for op in _collect_ops(module, lambda n: n in ("verif.has_been_reset", "verif.symbolic_value")):
        t = op.results[0].type
        with circt.ir.InsertionPoint(op):
            zero = hw.constant(circt.ir.IntegerAttr.get(circt.ir.IntegerType.get_signless(hw.get_bitwidth(t)), 0))
            if zero.type != t:
                zero = hw.bitcast(t, zero)
        op.results[0].replace_all_uses_with(zero)
        op.erase()

    ltl_ops = _collect_ops(module, lambda n: n.startswith("ltl."))
    while ltl_ops:                       # users before producers
        unused = [not any(True for r in op.results for _ in r.uses) for op in ltl_ops]
        if not any(unused):
            raise RuntimeError("ltl operations are still in use after removing all verif statements")
        survivors = [op for op, dead in zip(ltl_ops, unused) if not dead]
        for op, dead in zip(ltl_ops, unused):
            if dead:
                op.erase()
        ltl_ops = survivors


# Backwards-compatible name (lower-seq-fifo emits verif.clocked_assert)
remove_verif_clocked_assert = strip_verif


def translate_to_llvm(hw_module: circt.ir.Module):
    """
    Lower hardware module through Arc dialect to LLVM IR.
    Follows the official arcilator lowering pipeline.
    """
    def run_pass(m, ps):
        PassManager.parse(ps).run(m.operation)

    m = circt.ir.Module.parse(str(hw_module))

    # ESI lowering pipeline (lowers !esi.channel, esi.wrap/unwrap, esi.stage to HW)
    run_pass(m, "builtin.module(lower-esi-to-physical, lower-esi-ports, lower-esi-to-hw)")

    # Arc preprocessing
    run_pass(m, "builtin.module(hw.module(lower-seq-fifo))")
    strip_verif(m)
    hlmem_to_firmem(m)
    run_pass(m, "builtin.module(lower-seq-firmem)")
    run_pass(m, "builtin.module(arc-add-taps)")
    run_pass(m, "builtin.module(arc-strip-sv)")
    run_pass(m, "builtin.module(arc-infer-memories)")
    run_pass(m, "builtin.module(arc-canonicalizer)")
    run_pass(m, "builtin.module(cse)")
    
    # Arc conversion
    run_pass(m, "builtin.module(convert-to-arcs)")
    run_pass(m, "builtin.module(arc-dedup)")
    run_pass(m, "builtin.module(hw-flatten-modules)")
    run_pass(m, "builtin.module(cse)")
    run_pass(m, "builtin.module(arc-canonicalizer)")

    # Arc optimization
    run_pass(m, "builtin.module(arc-split-loops)")
    run_pass(m, "builtin.module(arc-dedup)")
    run_pass(m, "builtin.module(arc-infer-state-properties)")
    run_pass(m, "builtin.module(cse)")
    run_pass(m, "builtin.module(arc-canonicalizer)")
    run_pass(m, "builtin.module(hw.module(arc-merge-taps))")
    run_pass(m, "builtin.module(arc-make-tables)")
    run_pass(m, "builtin.module(cse)")
    run_pass(m, "builtin.module(arc-canonicalizer)")

    # Arc state lowering
    run_pass(m, "builtin.module(arc-inline)")
    run_pass(m, "builtin.module(arc-lower-state)")
    run_pass(m, "builtin.module(arc-merge-ifs)")
    run_pass(m, "builtin.module(cse)")
    run_pass(m, "builtin.module(arc-canonicalizer)")

    # Arc state allocation
    run_pass(m, "builtin.module(arc-lower-arcs-to-funcs)")
    run_pass(m, "builtin.module(arc.model(arc-allocate-state))")
    states = get_states_info(m)
    run_pass(m, "builtin.module(arc-extract-model-functions)")
    run_pass(m, "builtin.module(arc-split-funcs)")
    run_pass(m, "builtin.module(cse)")
    run_pass(m, "builtin.module(arc-canonicalizer)")

    # Final lowering to LLVM
    run_pass(m, "builtin.module(convert-comb-to-arith)")
    run_pass(m, "builtin.module(hw-convert-bitcasts)")
    run_pass(m, "builtin.module(lower-arc-to-llvm)")
    run_pass(m, "builtin.module(cse)")
    run_pass(m, "builtin.module(arc-canonicalizer)")

    return m, states
