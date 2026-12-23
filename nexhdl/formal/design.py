"""
Translate a compiled NexHDL module (CIRCT hw/comb/seq IR) into a transition system
over Z3 bit-vectors. No files and no external processes are involved.

One solver step is one rising edge. Hardware semantics follow the *generated Verilog*:

* registers are synchronous; a register without ``init`` starts with an arbitrary value
* memories start arbitrary; a read that collides with a write returns the old data;
  ``read_latency >= 1`` adds pipeline registers that ignore the read enable
* combinational reads that are disabled or out of range return an arbitrary value
* each independent clock input may tick, or not, on every step

Anything that cannot be modelled faithfully raises ``UnsupportedDesign``; it is never
silently approximated in a way that could turn a failing property into a passing one.
"""

import circt
import z3
from circt.ir import Block, BlockArgument, IntegerAttr, IntegerType, OpResult
from circt.dialects import hw

from ..simulation.transforms import hlmem_to_firmem


class UnsupportedDesign(NotImplementedError):
    pass


class State:
    """A state element: `var` now, `next` after the step, `init` at step 0 (None = free)."""

    def __init__(self, name, var, init=None):
        self.name, self.var, self.init, self.next = name, var, init, var


class Domain:
    def __init__(self, root, inverted):
        self.root, self.inverted = root, inverted
        self.tick = None   # z3 Bool


class TransitionSystem:
    def __init__(self):
        self.states = []
        self.inputs = []        # [(name, const)] free on every step
        self.outputs = []       # [(name, expr)]
        self.constraints = []   # Bool expressions that hold on every step (assumptions)
        self.justice = []       # Bool expressions that occur infinitely often (fairness)
        self.statements = []
        self.trace_signals = [] # [(name, expr)] shown in traces
        self._n = 0

    def fresh(self, sort, hint):
        self._n += 1
        return z3.Const(f"{hint}!{self._n}", sort)

    def state(self, name, sort, init=None):
        s = State(name, self.fresh(sort, name), init)
        self.states.append(s)
        return s

    def bit(self, name):
        return self.state(name, z3.BoolSort(), z3.BoolVal(False))


class Statement:
    def __init__(self, label, kind, scope, prop, enable, clock):
        self.label, self.kind, self.scope = label, kind, scope
        self.prop, self.enable, self.clock = prop, enable, clock
        self.domain = None


class Scope:
    """One instance of a hw.module in the flattened design."""

    def __init__(self, path, module_op, parent=None, inst=None):
        self.path, self.op, self.parent, self.inst = path, module_op, parent, inst
        self.body = module_op.regions[0].blocks[0]
        self.children = {}

    def name(self, leaf):
        return f"{self.path}{leaf}"


def _op(x):
    return getattr(x, "operation", x)


def _attr_int(op, name, default=None):
    return IntegerAttr(op.attributes[name]).value if name in op.attributes else default


def _str_attr(op, name):
    return str(op.attributes[name]).strip('"') if name in op.attributes else None


def width_of(t):
    w = hw.get_bitwidth(t)
    if w <= 0:
        raise UnsupportedDesign(f"Unsupported type {t}")
    return w


def _bit(b):
    return z3.If(b, z3.BitVecVal(1, 1), z3.BitVecVal(0, 1))


def as_bool(bv):
    return z3.simplify(bv == z3.BitVecVal(1, 1))


_ICMP = {
    0: lambda a, b: a == b, 1: lambda a, b: a != b,
    2: lambda a, b: a < b, 3: lambda a, b: a <= b, 4: lambda a, b: a > b, 5: lambda a, b: a >= b,
    6: z3.ULT, 7: z3.ULE, 8: z3.UGT, 9: z3.UGE,
}

_ASSOC = {
    "comb.add": lambda a, b: a + b, "comb.mul": lambda a, b: a * b,
    "comb.and": lambda a, b: a & b, "comb.or": lambda a, b: a | b,
    "comb.xor": lambda a, b: a ^ b,
}


def _divsafe(f):
    # Verilog yields X for a zero divisor: any value is possible.
    def g(tr, a, b):
        free = tr.arbitrary(a.sort(), "div_by_zero")
        return z3.If(b == 0, free, f(a, b))
    return g


_BINARY = {
    "comb.sub": lambda tr, a, b: a - b,
    "comb.shl": lambda tr, a, b: a << b,
    "comb.shru": lambda tr, a, b: z3.LShR(a, b),
    "comb.shrs": lambda tr, a, b: a >> b,
    "comb.divu": _divsafe(z3.UDiv), "comb.divs": _divsafe(lambda a, b: a / b),
    "comb.modu": _divsafe(z3.URem), "comb.mods": _divsafe(z3.SRem),
}


class Translator:
    def __init__(self, model, top_name):
        self.model = model
        self.ts = TransitionSystem()
        self.modules = {
            _str_attr(op.operation, "sym_name"): op.operation
            for op in model.body.operations if op.operation.name == "hw.module"
        }
        self.values = {}        # (scope, value) -> z3 bit-vector
        self.domains = {}       # root clock name -> Domain
        self.registers = []     # (scope, op)
        self.memories = {}      # (scope, firmem value) -> State
        self.writes = []        # (scope, op)
        self.sync_reads = []    # (scope, op, latency)
        self.verif = []         # (scope, op)
        self.top = Scope("", self.modules[top_name])

        self._top_ports()
        self._declare(self.top)
        self._finish_clocks()
        self._connect_state()
        self._connect_memories()
        self._collect_statements()
        for name, value in zip(self._port_names(self.top, "out"), self._output_operands(self.top)):
            self.ts.outputs.append((name, self.value(self.top, value)))

    def arbitrary(self, sort, hint):
        """A value the solver picks independently on every step."""
        c = self.ts.fresh(sort, hint)
        self.ts.inputs.append((None, c))
        return c

    # ------------------------------------------------------------ ports

    def _module_ports(self, scope):
        ports = hw.ModuleType(circt.ir.TypeAttr(scope.op.attributes["module_type"]).value)
        ins = list(zip(ports.input_names, ports.input_types))
        outs = list(zip(ports.output_names, ports.output_types))
        return ins, outs

    def _port_names(self, scope, direction):
        ins, outs = self._module_ports(scope)
        return [n for n, _ in (ins if direction == "in" else outs)]

    def _output_operands(self, scope):
        term = [o for o in scope.body.operations if o.operation.name == "hw.output"][0]
        return list(term.operation.operands)

    def _top_ports(self):
        ins, _ = self._module_ports(self.top)
        for arg, (name, t) in zip(self.top.body.arguments, ins):
            if str(t) == "!seq.clock":
                continue
            const = z3.BitVec(f"in.{name}", width_of(t))
            self.ts.inputs.append((name, const))
            self.values[(self.top, arg)] = const

    # ------------------------------------------------------------ first walk: state elements

    def _declare(self, scope):
        for wrapper in scope.body.operations:
            op = wrapper.operation
            n = op.name
            if n == "hw.instance":
                target = _str_attr(op, "moduleName").lstrip("@")
                if target not in self.modules:
                    raise UnsupportedDesign(f"External module '{target}' has no body to verify")
                inst = _str_attr(op, "instanceName")
                child = Scope(f"{scope.path}{inst}.", self.modules[target], scope, op)
                scope.children[op.results[0] if len(op.results) else len(scope.children)] = child
                for i in range(len(op.results)):
                    scope.children[op.results[i]] = child
                self._declare(child)
            elif n in ("seq.compreg", "seq.compreg.ce"):
                res = op.results[0]
                leaf = _str_attr(op, "name") or _str_attr(op, "sym_name") or "reg"
                st = self.ts.state(scope.name(leaf), z3.BitVecSort(width_of(res.type)))
                self.values[(scope, res)] = st.var
                self.registers.append((scope, op, st))
                self.ts.trace_signals.append((st.name, st.var))
            elif n == "seq.firmem":
                t = str(op.results[0].type)                 # !seq.firmem<4 x 8>
                body = t[t.index("<") + 1:-1].split(",")[0]
                depth, width = (int(x) for x in body.split(" x "))
                aw = max(1, (depth - 1).bit_length())
                leaf = _str_attr(op, "name") or "mem"
                st = self.ts.state(scope.name(leaf), z3.ArraySort(z3.BitVecSort(aw), z3.BitVecSort(width)))
                self.memories[(scope, op.results[0])] = (st, depth, _attr_int(op, "readLatency"),
                                                         _attr_int(op, "writeLatency"))
            elif n == "seq.firmem.read_port":
                self.sync_reads.append((scope, op))
            elif n == "seq.firmem.write_port":
                self.writes.append((scope, op))
            elif n.startswith("verif.") and ("assert" in n or "assume" in n or "cover" in n):
                self.verif.append((scope, op))
            elif n in ("seq.firmem.read_write_port", "seq.firreg", "seq.shiftreg", "seq.clock_div"):
                raise UnsupportedDesign(f"'{n}' is not supported by the formal engine")
        # read ports need their memory and their state before anything is evaluated
        for sc, op in [r for r in self.sync_reads if r[0] is scope]:
            mem_st, depth, latency, _ = self.memories[(sc, op.operands[0])]
            if latency:
                sort = z3.BitVecSort(width_of(op.results[0].type))
                data = self.ts.state(mem_st.name + ".rdata", sort)
                self.values[(sc, op.results[0])] = data.var

    # ------------------------------------------------------------ clocks

    def clock(self, scope, v):
        """Trace a clock back to a top-level input: (root, inverted, [(scope, enable)])."""
        owner = v.owner
        if isinstance(owner, Block):
            i = BlockArgument(v).arg_number
            if scope.parent is None:
                return self._port_names(scope, "in")[i], False, []
            return self.clock(scope.parent, scope.inst.operands[i])
        op = _op(owner)
        if op.name == "seq.to_clock":
            src = op.operands[0]
            if not isinstance(src.owner, Block) and _op(src.owner).name == "seq.from_clock":
                return self.clock(scope, _op(src.owner).operands[0])
            return self.clock(scope, src)
        if op.name == "seq.from_clock":
            return self.clock(scope, op.operands[0])
        if op.name == "seq.clock_inv":
            root, inv, gates = self.clock(scope, op.operands[0])
            return root, not inv, gates
        if op.name == "seq.clock_gate":
            root, inv, gates = self.clock(scope, op.operands[0])
            return root, inv, gates + [(scope, x) for x in list(op.operands)[1:]]
        if op.name == "hw.instance":
            child = scope.children[v]
            return self.clock(child, self._output_operands(child)[OpResult(v).result_number])
        raise UnsupportedDesign(f"Clock derived from '{op.name}' is not supported")

    def tick(self, scope, v):
        """(Bool: does this clock edge happen on this step, its Domain)."""
        root, inverted, gates = self.clock(scope, v)
        dom = self.domains.get(root)
        if dom is None:
            dom = self.domains[root] = Domain(root, inverted)
            dom.tick = self.ts.fresh(z3.BoolSort(), f"tick.{root}")
        elif dom.inverted != inverted:
            raise UnsupportedDesign(f"Both edges of clock '{root}' are used; this is not supported yet")
        cond = [as_bool(self.value(s, g)) for s, g in gates]
        return (z3.And(dom.tick, *cond) if cond else dom.tick), dom

    def _finish_clocks(self):
        for scope, op, _ in self.registers:
            self.clock(scope, op.operands[1])

    # ------------------------------------------------------------ values (demand driven, iterative)

    def value(self, scope, v):
        stack = [(scope, v)]
        active = set()
        while stack:
            key = stack[-1]
            if key in self.values:
                stack.pop()
                continue
            deps, build = self._expand(*key)
            missing = [d for d in deps if d not in self.values]
            if not missing:
                self.values[key] = build([self.values[d] for d in deps])
                active.discard(key)
                stack.pop()
                continue
            if key in active:
                raise UnsupportedDesign("Combinational loop in the design")
            active.add(key)
            stack.extend(missing)
        return self.values[(scope, v)]

    def _expand(self, scope, v):
        """Dependencies of a value and a function that builds it from them."""
        owner = v.owner
        if isinstance(owner, Block):
            if owner == scope.body:
                if scope.parent is None:
                    raise UnsupportedDesign("A clock is used as a data signal")
                i = BlockArgument(v).arg_number
                return [(scope.parent, scope.inst.operands[i])], lambda a: a[0]
            raise UnsupportedDesign("Unexpected block argument")
        op = _op(owner)
        n = op.name
        idx = OpResult(v).result_number
        ops = list(op.operands)
        deps = [(scope, x) for x in ops]

        if n == "hw.constant":
            w = width_of(v.type)
            val = IntegerAttr(op.attributes["value"]).value
            return [], lambda a: z3.BitVecVal(val, w)
        if n == "hw.instance":
            child = scope.children[v]
            return [(child, self._output_operands(child)[idx])], lambda a: a[0]
        if n == "seq.initial":
            block = op.regions[0].blocks[0]
            term = list(block.operations)[-1]
            return [(scope, _op(term).operands[idx])], lambda a: a[0]
        if n == "seq.from_immutable":
            return deps, lambda a: a[0]
        if n in _ASSOC:
            f = _ASSOC[n]

            def fold(a):
                out = a[0]
                for x in a[1:]:
                    out = f(out, x)
                return out
            return deps, fold
        if n in _BINARY:
            return deps, lambda a: _BINARY[n](self, a[0], a[1])
        if n == "comb.icmp":
            pred = _attr_int(op, "predicate")
            if pred not in _ICMP:
                raise UnsupportedDesign(f"icmp predicate {pred}")
            return deps, lambda a: _bit(_ICMP[pred](a[0], a[1]))
        if n == "comb.mux":
            return deps, lambda a: z3.If(a[0] == 1, a[1], a[2])
        if n == "comb.concat" or n in ("hw.struct_create", "hw.array_create", "hw.array_concat"):
            return deps, lambda a: a[0] if len(a) == 1 else z3.Concat(*a)
        if n == "comb.extract":
            lo, w = _attr_int(op, "lowBit"), width_of(v.type)
            return deps, lambda a: z3.Extract(lo + w - 1, lo, a[0])
        if n == "comb.replicate":
            times = width_of(v.type) // width_of(ops[0].type)
            return deps, lambda a: a[0] if times == 1 else z3.Concat(*([a[0]] * times))
        if n == "comb.parity":
            w = width_of(ops[0].type)

            def parity(a):
                out = z3.Extract(0, 0, a[0])
                for i in range(1, w):
                    out = out ^ z3.Extract(i, i, a[0])
                return out
            return deps, parity
        if n == "comb.reverse":
            w = width_of(ops[0].type)
            return deps, lambda a: a[0] if w == 1 else z3.Concat(*[z3.Extract(i, i, a[0]) for i in range(w)])
        if n == "hw.bitcast":
            return deps, lambda a: a[0]
        if n in ("hw.struct_extract", "hw.struct_inject"):
            fields = hw.StructType(ops[0].type).get_fields()
            index = _attr_int(op, "fieldIndex")
            widths = [width_of(t) for _, t in fields]
            lo = sum(widths[index + 1:])
            hi = lo + widths[index] - 1
            total = sum(widths)
            if n == "hw.struct_extract":
                return deps, lambda a: z3.Extract(hi, lo, a[0])
            return deps, lambda a: self._splice(a[0], a[1], lo, hi, total)
        if n in ("hw.array_get", "hw.array_slice", "hw.array_inject"):
            total = width_of(ops[0].type)
            size = hw.ArrayType(ops[0].type).size
            ew = total // size
            if n == "hw.array_get":
                out_w = ew
            elif n == "hw.array_slice":
                out_w = width_of(v.type)
            else:
                out_w = None

            def element(a):
                arr, i = a[0], a[1]
                if n == "hw.array_inject":
                    out = arr
                    for k in range(size):
                        out = z3.If(i == k, self._splice(arr, a[2], k * ew, (k + 1) * ew - 1, total), out)
                    return out
                out = self.arbitrary(z3.BitVecSort(out_w), "out_of_range")
                for k in range(0, (total - out_w) // ew + 1):
                    out = z3.If(i == k, z3.Extract(k * ew + out_w - 1, k * ew, arr), out)
                return out
            return deps, element
        if n == "seq.firmem.read_port":
            mem_st, depth, latency, _ = self.memories[(scope, ops[0])]
            assert not latency, "registered reads are declared up front"
            addr, en = (scope, ops[1]), (scope, ops[3]) if len(ops) > 3 else None
            need = [addr] + ([en] if en else [])

            def read(a):
                free = self.arbitrary(mem_st.var.sort().range(), "mem_read")
                ok = self._in_range(a[0], depth)
                if en:
                    ok = z3.And(ok, a[1] == 1)
                return z3.If(ok, z3.Select(mem_st.var, a[0]), free)
            return need, read
        if n == "verif.has_been_reset":
            def has_been_reset(a):
                st = self.ts.bit(scope.name("has_been_reset"))
                tick, _ = self.tick(scope, ops[0])
                st.next = z3.If(tick, z3.Or(st.var, a[0] == 1), st.var)
                return _bit(z3.And(st.var, a[0] == 0))
            return [(scope, ops[1])], has_been_reset
        if n == "verif.symbolic_value":
            # arbitrary at step 0, frozen afterwards: a state that never changes
            st = self.ts.state(f"symbolic.{scope.name(_str_attr(op, 'name') or str(len(self.values)))}",
                               z3.BitVecSort(width_of(v.type)))
            self.ts.trace_signals.append((st.name, st.var))
            return [], lambda a: st.var
        raise UnsupportedDesign(f"'{n}' is not supported by the formal engine")

    @staticmethod
    def _splice(base, part, lo, hi, total):
        pieces = []
        if hi < total - 1:
            pieces.append(z3.Extract(total - 1, hi + 1, base))
        pieces.append(part)
        if lo > 0:
            pieces.append(z3.Extract(lo - 1, 0, base))
        return pieces[0] if len(pieces) == 1 else z3.Concat(*pieces)

    @staticmethod
    def _in_range(addr, depth):
        return z3.BoolVal(True) if depth == 1 << addr.size() else z3.ULT(addr, depth)

    # ------------------------------------------------------------ next-state functions

    def _connect_state(self):
        for scope, op, st in self.registers:
            view = op.opview
            ops = list(op.operands)
            tick, _ = self.tick(scope, ops[1])
            nxt = self.value(scope, ops[0])
            if op.name == "seq.compreg.ce":
                nxt = z3.If(self.value(scope, view.clockEnable) == 1, nxt, st.var)
            if view.reset is not None:
                nxt = z3.If(self.value(scope, view.reset) == 1, self.value(scope, view.resetValue), nxt)
            st.next = z3.If(tick, nxt, st.var)
            if view.initialValue is not None:
                st.init = self.value(scope, view.initialValue)

    def _connect_memories(self):
        by_mem = {}
        for scope, op in self.writes:
            ops = list(op.operands)          # mem, address, clock, [enable], data, [mask]
            view = op.opview
            if view.mask is not None:
                raise UnsupportedDesign("Masked memory writes are not supported")
            mem_st, depth, _, wlat = self.memories[(scope, ops[0])]
            if wlat != 1:
                raise UnsupportedDesign(f"Memory write_latency={wlat} is not supported")
            tick, _ = self.tick(scope, view.clk)
            addr = self.value(scope, view.address)
            en = self.value(scope, view.enable) == 1 if view.enable is not None else z3.BoolVal(True)
            guard = z3.And(tick, en, self._in_range(addr, depth))
            by_mem.setdefault(mem_st, []).append((guard, addr, self.value(scope, view.data)))
        for mem_st, writes in by_mem.items():
            nxt = mem_st.var
            for guard, addr, data in writes:
                nxt = z3.If(guard, z3.Store(nxt, addr, data), nxt)
            mem_st.next = nxt

        for scope, op in self.sync_reads:
            view = op.opview
            mem_st, depth, latency, _ = self.memories[(scope, op.operands[0])]
            if not latency:
                continue
            tick, _ = self.tick(scope, view.clk)
            addr = self.value(scope, view.address)
            data = next(s for s in self.ts.states if s.var.eq(self.values[(scope, op.results[0])]))
            for i in range(latency - 1):
                stage = self.ts.state(f"{mem_st.name}.raddr{i}", addr.sort())
                stage.next = z3.If(tick, addr, stage.var)
                addr = stage.var
            free = self.arbitrary(mem_st.var.sort().range(), "mem_read")
            read = z3.If(self._in_range(addr, depth), z3.Select(mem_st.var, addr), free)
            data.next = z3.If(tick, read, data.var)

    def _collect_statements(self):
        for scope, op in self.verif:
            label = _str_attr(op, "label") or ""
            if " " in label:     # internal checks emitted by CIRCT's own lowerings
                continue
            kind = "assume" if "assume" in op.name else "cover" if "cover" in op.name else "assert"
            view = op.opview
            clock = view.clock if "clocked" in op.name else None
            st = Statement(scope.name(label or f"{kind}_{len(self.ts.statements)}"), kind, scope,
                           view.property, view.enable, clock)
            self.ts.statements.append(st)


def lower(module):
    """NexHDL module -> CIRCT IR containing only hw/comb/seq/ltl/verif."""
    from circt.passmanager import PassManager
    m = circt.ir.Module.parse(str(module.module))
    for ps in ("builtin.module(lower-esi-to-physical, lower-esi-ports, lower-esi-to-hw)",
               "builtin.module(hw.module(lower-seq-fifo))"):
        PassManager.parse(ps).run(m.operation)
    hlmem_to_firmem(m)
    return m
