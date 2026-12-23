"""
Module.verify(): in-process model checking with the Z3 library.

    result = MyModule().verify()          # try to PROVE every assertion, reach every cover
    print(result)
    result.passed
    result["no_overflow"].trace           # list of {signal: value}, one entry per step
    result["no_overflow"].write_vcd("cex.vcd")

Engines: bounded model checking (finds the shortest bug), k-induction and PDR/IC3
(unbounded proofs), liveness through a liveness-to-safety reduction.

Statuses
    assert: proved | bounded (no bug within `bound`, no proof) | falsified | vacuous | unknown
    cover:  covered | unreachable (proven) | not_reached (within `bound`) | unknown
Only 'proved' and 'covered' pass when prove=True; 'bounded' also passes when prove=False.
A solver timeout or give-up is 'unknown' and never passes.
"""

import time
from dataclasses import dataclass, field
from typing import List, Optional

try:
    import z3
except ImportError as e:
    raise ImportError("Formal verification needs Z3: pip install z3-solver") from e

from .design import Translator, TransitionSystem, lower
from .monitors import attach


class AssumptionError(RuntimeError):
    """The assumptions cannot all hold, so every assertion would pass for free."""


@dataclass
class Check:
    label: str
    kind: str
    status: str
    depth: Optional[int] = None       # trace length, induction depth
    engine: Optional[str] = None
    trace: Optional[List[dict]] = None
    loop_start: Optional[int] = None  # liveness counterexamples repeat from this step
    ok: bool = False
    widths: dict = field(default_factory=dict, repr=False)

    def write_vcd(self, path):
        if self.trace is None:
            raise ValueError(f"'{self.label}' ({self.status}) has no trace")
        ids = {n: f"v{i}" for i, n in enumerate(self.widths)}
        with open(path, "w") as f:
            f.write("$timescale 1ns $end\n$scope module formal $end\n")
            for n, w in self.widths.items():
                f.write(f"$var wire {w} {ids[n]} {n.replace(' ', '_')} $end\n")
            f.write("$upscope $end\n$enddefinitions $end\n")
            for t, row in enumerate(self.trace):
                f.write(f"#{t * 10}\n")
                for n, val in row.items():
                    f.write(f"b{val:b} {ids[n]}\n")
            f.write(f"#{len(self.trace) * 10}\n")
        return path


@dataclass
class VerifyResult:
    module: str
    bound: int
    checks: List[Check]
    seconds: float = 0.0

    @property
    def passed(self):
        return all(c.ok for c in self.checks)

    @property
    def failed(self):
        return [c for c in self.checks if not c.ok]

    def __bool__(self):
        return self.passed

    def __getitem__(self, label):
        for c in self.checks:
            if c.label == label:
                return c
        raise KeyError(f"No assert/cover named '{label}'. Known: {[c.label for c in self.checks]}")

    def __str__(self):
        rows = [f"{self.module}: {'PASSED' if self.passed else 'FAILED'} "
                f"(bound {self.bound}, {self.seconds:.1f}s)"]
        for c in self.checks:
            where = f" at step {c.depth - 1}" if c.trace is not None else ""
            how = f" [{c.engine}]" if c.engine else ""
            rows.append(f"  {'ok  ' if c.ok else 'FAIL'} {c.kind:6} {c.label:28} {c.status}{where}{how}")
        return "\n".join(rows)

    __repr__ = __str__


# ------------------------------------------------------------------ unrolling

class Unrolling:
    def __init__(self, ts: TransitionSystem, constraints, from_init):
        self.ts, self.constraints = ts, constraints
        self.frames = []
        self.solver = z3.Solver()
        self.from_init = from_init

    def at(self, k, expr):
        return z3.substitute(expr, *self.frames[k]) if self.frames[k] else expr

    def extend(self):
        k = len(self.frames)
        frame = [(s.var, z3.Const(f"{s.var}@{k}", s.var.sort())) for s in self.ts.states]
        frame += [(c, z3.Const(f"{c}@{k}", c.sort())) for _, c in self.ts.inputs]
        frame += [(t, z3.Const(f"{t}@{k}", t.sort())) for t in self.ticks]
        self.frames.append(frame)
        for i, s in enumerate(self.ts.states):
            if k == 0:
                if self.from_init and s.init is not None:
                    self.solver.add(frame[i][1] == self.at(0, s.init))
            else:
                self.solver.add(frame[i][1] == self.at(k - 1, s.next))
        for c in self.constraints:
            self.solver.add(self.at(k, c))
        return k


class Problem:
    """One property over the design + assumptions."""

    def __init__(self, ts, ticks, timeout):
        self.ts, self.ticks, self.timeout = ts, ticks, timeout
        self.constraints = list(ts.constraints)
        if len(ticks) > 1:
            self.constraints.append(z3.Or(*ticks))

    def unrolling(self, from_init):
        u = Unrolling(self.ts, self.constraints, from_init)
        u.ticks = self.ticks
        u.solver.set("timeout", int(self.timeout * 1000))
        return u

    def trace(self, u, model, signals):
        rows = []
        for k in range(len(u.frames)):
            row = {}
            for name, expr in signals:
                v = model.eval(u.at(k, expr), model_completion=True)
                row[name] = int(z3.is_true(v)) if z3.is_bool(v) else v.as_long()
            rows.append(row)
        return rows

    def bmc_and_induction(self, bad, bound, induction):
        """Returns (status, depth, engine, solver data) with status cex | proved | open | unknown."""
        base = self.unrolling(True)
        step = self.unrolling(False) if induction else None
        if step:
            step.extend()
        for k in range(bound):
            base.extend()
            lit = base.at(k, bad)
            r = base.solver.check(lit)
            if r == z3.sat:
                return "cex", k + 1, "bmc", (base, base.solver.model())
            if r != z3.unsat:
                return "unknown", k, "bmc", None
            base.solver.add(z3.Not(lit))
            if step:
                # no violation in k+1 arbitrary consecutive good steps => none ever
                step.extend()
                step.solver.add(z3.Not(step.at(k, bad)))
                if step.solver.check(step.at(k + 1, bad)) == z3.unsat:
                    return "proved", k + 1, "k-induction", None
        return "open", bound, "bmc", None

    def pdr(self, bad):
        """Unbounded proof with Z3's Spacer (IC3/PDR). Returns 'proved', 'cex' or 'unknown'."""
        states = self.ts.states
        fp = z3.Fixedpoint()
        fp.set(engine="spacer")
        fp.set("timeout", int(self.timeout * 1000))
        sorts = [s.var.sort() for s in states] or [z3.BoolSort()]
        inv = z3.Function("Inv", *sorts, z3.BoolSort())
        err = z3.Function("Err", z3.BoolSort())
        fp.register_relation(inv, err)
        cur = [s.var for s in states] or [z3.BoolVal(True)]
        nxt = [z3.Const(f"{s.var}'", s.var.sort()) for s in states] or [z3.BoolVal(True)]
        variables = [s.var for s in states] + [c for _, c in self.ts.inputs] + self.ticks
        if states:
            variables += nxt
        for v in variables:
            fp.declare_var(v)
        init = [s.var == s.init for s in states if s.init is not None]
        fp.rule(inv(*cur), init + self.constraints)
        if states:
            trans = [n == s.next for n, s in zip(nxt, states)]
            fp.rule(inv(*nxt), [inv(*cur)] + self.constraints + trans)
        fp.rule(err(), [inv(*cur), bad] + self.constraints)
        try:
            r = fp.query(err())
        except z3.Z3Exception:
            return "unknown"
        return "proved" if r == z3.unsat else "cex" if r == z3.sat else "unknown"


def _liveness_to_safety(ts, ticks, pending, tick):
    """Extend `ts` so that reaching `bad` means: a fair loop exists with `pending` never cleared."""
    live = TransitionSystem()
    live.__dict__.update({k: (list(v) if isinstance(v, list) else v) for k, v in ts.__dict__.items()})
    base = list(live.states)
    save = live.fresh(z3.BoolSort(), "live.save")
    live.inputs.append((None, save))
    saved = live.bit("live.saved")
    start = z3.And(save, z3.Not(saved.var))
    saved.next = z3.Or(saved.var, save)
    active = z3.Or(saved.var, start)
    same = []
    for s in base:
        shadow = live.state(f"shadow.{s.var}", s.var.sort())
        shadow.next = z3.If(start, s.var, shadow.var)
        same.append(shadow.var == s.var)
    held = live.state("live.held", z3.BoolSort(), z3.BoolVal(True))
    held.next = z3.If(active, z3.And(held.var, z3.Implies(tick, pending)), z3.BoolVal(True))
    goals = [saved.var, held.var] + same
    # fairness: every justice condition and every clock occurs inside the loop
    for i, j in enumerate(live.justice + (ticks if len(ticks) > 1 else [])):
        seen = live.bit(f"live.fair{i}")
        seen.next = z3.And(active, z3.Or(seen.var, j))
        goals.append(seen.var)
    return live, z3.And(*goals), saved.var


# ------------------------------------------------------------------ entry point

def build(module):
    """Translate the design and attach all monitors."""
    tr = Translator(lower(module), module.name)
    targets = []
    for st in tr.ts.statements:
        t = attach(tr, st)
        if t:
            targets.append(t)
    return tr, targets


def verify(module, bound: int = 20, *, prove: bool = True, timeout: float = 60,
           labels=None) -> VerifyResult:
    """
    Check every Assert and Cover of `module` and its submodules under every Assume.

    bound    search depth for counterexamples, cover witnesses and induction
    prove    also attempt unbounded proofs (k-induction, then PDR)
    timeout  seconds per solver call
    labels   check only these properties (submodule ones are 'instance.label')
    """
    if bound < 1:
        raise ValueError("bound must be >= 1")
    started = time.time()
    tr, targets = build(module)
    ts = tr.ts
    ticks = [d.tick for d in tr.domains.values()]
    if len(ticks) <= 1:                       # single clock: every step is an edge
        sub = [(t, z3.BoolVal(True)) for t in ticks]
        _replace(ts, targets, sub)
        ticks = []
    if labels is not None:
        unknown = set(labels) - {t["label"] for t in targets}
        if unknown:
            raise KeyError(f"Unknown properties: {sorted(unknown)}")
        targets = [t for t in targets if t["label"] in labels]
    if not targets:
        raise ValueError(f"'{module.name}' has no Assert or Cover to check")

    problem = Problem(ts, ticks, timeout)
    _check_assumptions(problem, bound)

    signals = [(n, c) for n, c in ts.inputs if n is not None] + ts.outputs + ts.trace_signals
    signals += [(f"tick.{d.root}", d.tick) for d in tr.domains.values() if ticks]
    widths = {n: (1 if z3.is_bool(e) else e.size()) for n, e in signals}

    checks = [_check(problem, t, bound, prove, signals) for t in targets]
    if prove:
        _reuse_lemmas(problem, targets, checks, bound, signals)
    for c in checks:
        c.widths = widths
    return VerifyResult(module.name, bound, checks, time.time() - started)


def _reuse_lemmas(problem, targets, checks, bound, signals):
    """
    A proven single-bit invariant holds in every reachable state, so it may strengthen the
    proofs still open. Repeat while that closes something new.
    """
    used = set()
    while True:
        new = [i for i, (t, c) in enumerate(zip(targets, checks))
               if i not in used and c.status == "proved" and t.get("invariant")]
        todo = [i for i, c in enumerate(checks) if c.status == "bounded"]
        if not new or not todo:
            return
        used.update(new)
        problem.constraints += [z3.Not(targets[i]["bad"]) for i in new]
        for i in todo:
            again = _check(problem, targets[i], bound, True, signals)
            if again.status == "proved":
                again.engine += " + lemmas"
                again.widths = checks[i].widths
                checks[i] = again


def _replace(ts, targets, sub):
    if not sub:
        return
    f = lambda e: z3.substitute(e, *sub) if e is not None else None
    for s in ts.states:
        s.next = f(s.next)
    ts.constraints = [f(c) for c in ts.constraints]
    ts.justice = [f(j) for j in ts.justice]
    for t in targets:
        for key in ("bad", "vacuity", "pending", "tick"):
            if key in t:
                t[key] = f(t[key])


def _check_assumptions(problem, bound):
    if not problem.constraints:
        return
    u = problem.unrolling(True)
    for k in range(bound):
        u.extend()
        r = u.solver.check()
        if r == z3.unsat:
            raise AssumptionError(f"The assumptions contradict each other at step {k}; "
                                  f"no behaviour satisfies them, so nothing can be verified.")
        if r != z3.sat:
            raise AssumptionError(f"Could not show that the assumptions are satisfiable (step {k})")


def _reach(problem, bad, bound, prove, signals):
    status, depth, engine, data = problem.bmc_and_induction(bad, bound, prove)
    if status == "open" and prove:
        r = problem.pdr(bad)
        if r == "proved":
            return "proved", None, "pdr", None
        if r == "cex":          # deeper than `bound`
            return "deep_cex", bound, "pdr", None
    if status == "cex":
        return status, depth, engine, problem.trace(data[0], data[1], signals)
    return status, depth, engine, None


def _check(problem, t, bound, prove, signals):
    label, kind = t["label"], t["kind"]
    loop = None
    if kind == "cover":
        status, depth, engine, trace = _reach(problem, t["bad"], bound, prove, signals)
        name = {"cex": "covered", "proved": "unreachable", "open": "not_reached",
                "deep_cex": "not_reached", "unknown": "unknown"}[status]
        return Check(label, kind, name, depth, engine, trace, ok=name == "covered")

    if t["bad"] is None:                                    # liveness
        live, bad, saved = _liveness_to_safety(problem.ts, problem.ticks, t["pending"], t["tick"])
        lp = Problem(live, problem.ticks, problem.timeout)
        status, depth, engine, trace = _reach(lp, bad, bound, prove,
                                              signals + [("loop", saved)])
        engine = "liveness/" + engine
        if trace:
            loop = next((i - 1 for i, row in enumerate(trace) if row["loop"]), len(trace) - 1)
            loop = max(loop, 0)
            for row in trace:
                del row["loop"]
    else:
        status, depth, engine, trace = _reach(problem, t["bad"], bound, prove, signals)

    name = {"cex": "falsified", "deep_cex": "falsified", "proved": "proved",
            "open": "bounded", "unknown": "unknown"}[status]
    ok = name == "proved" or (name == "bounded" and not prove)
    check = Check(label, kind, name, depth, engine, trace, loop, ok)

    if ok and t["vacuity"] is not None:
        v, _, vengine, _ = _reach(problem, t["vacuity"], bound, prove, signals)
        if v in ("proved", "open"):
            check.status, check.ok, check.engine = "vacuous", False, vengine
        elif v == "unknown":
            check.status, check.ok = "unknown", False
    return check


def equivalent(a, b, bound: int = 20, *, reset: Optional[str] = None, reset_active_low: bool = True,
               prove: bool = True, timeout: float = 60) -> VerifyResult:
    """
    Sequential equivalence: do `a` and `b` give the same outputs for the same inputs?

    With `reset`, that input is asserted on the first step and the comparison starts after it.
    Single-clock designs only.
    """
    started = time.time()
    trs = [Translator(lower(m), m.name) for m in (a, b)]
    for tr in trs:
        if len(tr.domains) > 1:
            raise NotImplementedError("Equivalence checking supports a single clock")
        _replace(tr.ts, [], [(d.tick, z3.BoolVal(True)) for d in tr.domains.values()])
    ta, tb = trs[0].ts, trs[1].ts
    ia = {n: c for n, c in ta.inputs if n}
    ib = {n: c for n, c in tb.inputs if n}
    shape = lambda pairs: {n: e.size() for n, e in pairs}
    if shape(ia.items()) != shape(ib.items()) or shape(ta.outputs) != shape(tb.outputs):
        raise ValueError("The two modules have different ports")
    if reset is not None and reset not in ia:
        raise ValueError(f"No input named '{reset}'")

    # give b's private symbols their own names, and share the inputs
    ren = [(ib[n], ia[n]) for n in ib]
    private = [s.var for s in tb.states] + [c for n, c in tb.inputs if n is None]
    ren += [(v, z3.Const(f"b.{v}", v.sort())) for v in private]
    f = lambda e: z3.substitute(e, *ren) if ren else e

    ts = TransitionSystem()
    ts.states = list(ta.states)
    for s in tb.states:
        s2 = type(s)(f"b.{s.name}", f(s.var), None if s.init is None else f(s.init))
        s2.next = f(s.next)
        ts.states.append(s2)
    ts.inputs = list(ta.inputs) + [(None, f(c)) for n, c in tb.inputs if n is None]

    compare = z3.BoolVal(True)
    if reset is not None:
        asserted = ia[reset] == (0 if reset_active_low else 1)
        first = ts.state("equiv.first", z3.BoolSort(), z3.BoolVal(True))
        first.next = z3.BoolVal(False)
        ts.constraints.append(z3.Implies(first.var, asserted))
        compare = z3.And(z3.Not(first.var), z3.Not(asserted))
    other = dict(tb.outputs)
    diff = z3.Or(*[e != f(other[n]) for n, e in ta.outputs])
    signals = list(ia.items()) + [(f"a.{n}", e) for n, e in ta.outputs]
    signals += [(f"b.{n}", f(e)) for n, e in tb.outputs]

    problem = Problem(ts, [], timeout)
    check = _check(problem, {"label": "equivalent", "kind": "assert", "vacuity": None,
                             "bad": z3.And(compare, diff)}, bound, prove, signals)
    check.widths = {n: e.size() for n, e in signals}
    return VerifyResult(f"{a.name} == {b.name}", bound, [check], time.time() - started)
