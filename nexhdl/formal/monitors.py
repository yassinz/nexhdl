"""
Temporal properties -> small state machines added to the transition system.

Sequences become NFAs (one transition per clock cycle). An assertion fails if the solver
can find *one* attempt that goes wrong, so it picks the attempt and the antecedent match
nondeterministically, while the consequent is tracked deterministically (subset of NFA
states). That handles bounded and unbounded delays/repetitions with a few state bits.

Liveness (``eventually``) yields a "pending" signal; the engine looks for a loop in which
the obligation stays pending while all fairness conditions keep occurring.
"""

import z3
from circt.ir import Block, IntegerAttr

from .design import UnsupportedDesign, as_bool, _attr_int, _op


class UnsupportedTemporal(UnsupportedDesign):
    pass


TRUE, FALSE = z3.BoolVal(True), z3.BoolVal(False)


def _or(xs):
    xs = list(xs)
    return FALSE if not xs else xs[0] if len(xs) == 1 else z3.Or(*xs)


# ------------------------------------------------------------------ property syntax tree

def parse(tr, scope, v):
    """CIRCT i1 / !ltl value -> nested tuples; booleans are z3 expressions."""
    if str(v.type) not in ("!ltl.sequence", "!ltl.property"):
        return ("bool", as_bool(tr.value(scope, v)))
    if isinstance(v.owner, Block):
        raise UnsupportedTemporal("Temporal values cannot cross module ports")
    op = _op(v.owner)
    n = op.name[len("ltl."):]
    kids = [parse(tr, scope, x) for x in op.operands] if n != "clock" else []
    if n == "delay":
        return ("delay", kids[0], _attr_int(op, "delay"), _attr_int(op, "length"))
    if n == "repeat":
        return ("repeat", kids[0], _attr_int(op, "base"), _attr_int(op, "more"))
    if n in ("concat", "or", "and"):
        return (n, kids)
    if n == "not":
        return ("not", kids[0])
    if n == "implication":
        return ("impl", kids[0], kids[1])
    if n == "until":
        return ("until", kids[0], kids[1])
    if n == "eventually":
        return ("eventually", kids[0])
    if n == "boolean_constant":
        return ("bool", z3.BoolVal(bool(IntegerAttr(op.attributes["value"]).value)))
    raise UnsupportedTemporal(f"'ltl.{n}' is not supported")


def is_sequence(p):
    if p[0] == "bool":
        return True
    if p[0] in ("delay", "repeat"):
        return is_sequence(p[1])
    if p[0] in ("concat", "or"):
        return all(is_sequence(x) for x in p[1])
    return False


def flatten(p):
    """Collapse properties without any temporal operator into one boolean (stronger induction)."""
    if p[0] in ("impl", "not", "and", "or"):
        kids = [p[1], p[2]] if p[0] == "impl" else [p[1]] if p[0] == "not" else p[1]
        kids = [flatten(x) for x in kids]
        if all(x[0] == "bool" for x in kids):
            b = [x[1] for x in kids]
            f = {"impl": lambda: z3.Implies(b[0], b[1]), "not": lambda: z3.Not(b[0]),
                 "and": lambda: z3.And(*b), "or": lambda: z3.Or(*b)}[p[0]]
            return ("bool", f())
    return p


# ------------------------------------------------------------------ NFA

class NFA:
    def __init__(self, edges, start, accept):
        self.edges, self.start, self.accept = edges, start, accept   # edges: (src, guard, dst)

    @property
    def first(self):
        return [(g, d) for s, g, d in self.edges if s == self.start]


class Builder:
    def __init__(self):
        self.n = 0

    def node(self):
        self.n += 1
        return self.n

    def copy(self, a):
        m = {}

        def f(q):
            if q not in m:
                m[q] = self.node()
            return m[q]
        return NFA([(f(s), g, f(d)) for s, g, d in a.edges], f(a.start), {f(q) for q in a.accept})

    def build(self, p):
        kind = p[0]
        if kind == "bool":
            s, t = self.node(), self.node()
            return NFA([(s, p[1], t)], s, {t})
        if kind == "delay":
            _, x, lo, length = p
            a = self.build(x)
            chain = [self.node() for _ in range(lo + (length or 0) + 1)]
            edges = [(chain[i], TRUE, chain[i + 1]) for i in range(len(chain) - 1)]
            edges += a.edges
            if length is None:
                edges.append((chain[lo], TRUE, chain[lo]))
            for c in chain[lo:]:
                edges += [(c, g, d) for g, d in a.first]
            return NFA(edges, chain[0], a.accept)
        if kind == "concat":                       # fusion (##0); '##n' comes from delay
            a = self.build(p[1][0])
            for x in p[1][1:]:
                b = self.build(x)
                fused = [(s, z3.And(g, h), q) for s, g, f in a.edges if f in a.accept for h, q in b.first]
                a = NFA(a.edges + b.edges + fused, a.start, b.accept)
            return a
        if kind == "or":
            parts = [self.build(x) for x in p[1]]
            start = self.node()
            edges = [e for a in parts for e in a.edges]
            edges += [(start, g, d) for a in parts for g, d in a.first]
            return NFA(edges, start, set().union(*(a.accept for a in parts)))
        if kind == "repeat":
            _, x, base, more = p
            if base < 1:
                raise UnsupportedTemporal("Empty repetition [*0] is not supported")
            unit = self.build(x)
            count = base + (more or 0)
            copies = [self.copy(unit) for _ in range(count)]
            edges = [e for c in copies for e in c.edges]
            for a, b in zip(copies, copies[1:]):     # a ##1 b
                edges += [(s, g, b.start) for s, g, f in a.edges if f in a.accept]
            if more is None:
                last = copies[-1]
                edges += [(s, g, last.start) for s, g, f in last.edges if f in last.accept]
            accept = set().union(*(c.accept for c in copies[base - 1:]))
            return NFA(edges, copies[0].start, accept)
        raise UnsupportedTemporal(f"'{kind}' is not allowed inside a sequence")

    def sequence(self, p):
        if not is_sequence(p):
            raise UnsupportedTemporal(f"Expected a sequence, got '{p[0]}'")
        a = self.build(p)
        live = set(a.accept)                        # drop states that can never accept
        while True:
            more = {s for s, _, d in a.edges if d in live} - live
            if not more:
                break
            live |= more
        return NFA([e for e in a.edges if e[2] in live], a.start, a.accept)


# ------------------------------------------------------------------ monitors

class Monitor:
    """State for one statement: advances on `tick`, is aborted while `enable` is false."""

    def __init__(self, ts, name, tick, enable):
        self.ts, self.name, self.tick, self.enable = ts, name, tick, enable
        self.nfa = Builder()

    def register(self, what, set_to, sticky_over_disable=False):
        st = self.ts.bit(f"{self.name}.{what}")
        nxt = set_to(st.var)
        if not sticky_over_disable:
            nxt = z3.And(self.enable, nxt)
        st.next = z3.If(self.tick, nxt, st.var)
        return st.var

    def track(self, a, inject):
        """Run NFA `a`, entering at `inject`. Returns (matched now, {state: active}, next active)."""
        inject = z3.And(self.enable, inject)
        nodes = sorted({s for s, _, _ in a.edges} | {d for _, _, d in a.edges} | {a.start})
        incoming = {d for _, _, d in a.edges}
        regs = {q: self.ts.bit(f"{self.name}.s{q}") for q in nodes if q in incoming}
        cur = {q: z3.And(regs[q].var, self.enable) if q in regs else FALSE for q in nodes}
        cur[a.start] = z3.Or(cur[a.start], inject)
        nxt = {q: _or(z3.And(cur[s], g) for s, g, d in a.edges if d == q) for q in regs}
        for q, st in regs.items():
            st.next = z3.If(self.tick, z3.And(self.enable, nxt[q]), st.var)
        match = _or(z3.And(cur[s], g) for s, g, d in a.edges if d in a.accept)
        return match, cur, _or(nxt.values())

    def choice(self, what):
        c = self.ts.fresh(z3.BoolSort(), f"{self.name}.{what}")
        self.ts.inputs.append((None, c))
        return c

    def once(self, when, what="attempt"):
        """A one-shot: true on at most one tick, chosen by the solver among those where `when`."""
        pick = self.choice(what)
        used = self.ts.bit(f"{self.name}.{what}_used")
        fire = z3.And(self.enable, when, pick, z3.Not(used.var))
        used.next = z3.If(self.tick, z3.Or(used.var, fire), used.var)
        return fire

    # -- assertion: (failure signal, pending-obligation signal) for the attempt starting at `start`

    def violate(self, p, start):
        kind = p[0]
        if is_sequence(p):
            a = self.nfa.sequence(p)
            matched_before = self.ts.bit(f"{self.name}.matched{a.start}")
            alive = self.ts.bit(f"{self.name}.alive{a.start}")
            match, _, alive_next = self.track(a, start)
            active = z3.Or(start, z3.And(alive.var, self.enable))
            done = z3.Or(matched_before.var, match)
            alive.next = z3.If(self.tick, z3.And(self.enable, active, z3.Not(done), alive_next), alive.var)
            matched_before.next = z3.If(self.tick, z3.And(self.enable, done), matched_before.var)
            return z3.And(active, z3.Not(done), z3.Not(alive_next)), FALSE
        if kind == "impl":
            a = self.nfa.sequence(p[1])
            match, _, _ = self.track(a, start)
            return self.violate(p[2], self.once(match, f"match{a.start}"))
        if kind == "and":
            left = self.ts.bit(f"{self.name}.and{self.nfa.node()}")
            pick = self.choice("and")
            side = z3.If(start, pick, left.var)
            left.next = z3.If(self.tick, side, left.var)
            fail, pend = FALSE, FALSE
            for i, part in enumerate(p[1]):
                if i > 0 and len(p[1]) > 2:
                    raise UnsupportedTemporal("'and' of more than two properties")
                f, q = self.violate(part, z3.And(start, side if i == 0 else z3.Not(side)))
                fail, pend = z3.Or(fail, f), z3.Or(pend, q)
            return fail, pend
        if kind == "or":
            fails, sticky = [], []
            for part in p[1]:
                f, pend = self.violate(part, start)
                if not z3.is_false(pend):
                    raise UnsupportedTemporal("'eventually' inside 'or' is not supported")
                fails.append(f)
                sticky.append(self.register(f"or{self.nfa.node()}", lambda v, f=f: z3.Or(v, f)))
            so_far = [z3.Or(z3.And(s, self.enable), f) for s, f in zip(sticky, fails)]
            return z3.And(_or(fails), *so_far), FALSE
        if kind == "not":
            a = self.nfa.sequence(p[1])
            match, _, _ = self.track(a, start)
            return match, FALSE
        if kind == "until":
            (hold, release) = (self._boolean(p[1], "until"), self._boolean(p[2], "until"))
            waiting = self.ts.bit(f"{self.name}.until{self.nfa.node()}")
            now = z3.Or(start, z3.And(waiting.var, self.enable))
            waiting.next = z3.If(self.tick, z3.And(self.enable, now, z3.Not(release), hold), waiting.var)
            return z3.And(now, z3.Not(release), z3.Not(hold)), FALSE
        if kind == "eventually":
            goal = self._boolean(p[1], "eventually")
            owed = self.ts.bit(f"{self.name}.owed{self.nfa.node()}")
            now = z3.And(self.enable, z3.Or(start, owed.var), z3.Not(goal))
            owed.next = z3.If(self.tick, now, owed.var)
            return FALSE, now
        raise UnsupportedTemporal(f"'{kind}' is not supported in this position")

    @staticmethod
    def _boolean(p, where):
        if p[0] != "bool":
            raise UnsupportedTemporal(f"'{where}' takes single-bit signals, not sequences")
        return p[1]

    # -- assumption: constrain every attempt

    def assume(self, p):
        """Returns (constraint expressions, justice expressions)."""
        if p[0] == "bool":
            return [z3.Implies(z3.And(self.tick, self.enable), p[1])], []
        if p[0] == "and":
            out = [self.assume(x) for x in p[1]]
            return sum((c for c, _ in out), []), sum((j for _, j in out), [])
        if p[0] == "impl":
            match, _, _ = self.track(self.nfa.sequence(p[1]), TRUE)
            then = p[2]
        else:
            match, then = self.enable, p
        if then[0] == "eventually":
            goal = self._boolean(then[1], "eventually")
            owed = self.ts.bit(f"{self.name}.fair{self.nfa.node()}")
            now = z3.And(self.enable, z3.Or(match, owed.var), z3.Not(goal))
            owed.next = z3.If(self.tick, now, owed.var)
            return [], [z3.And(self.tick, z3.Not(now))]
        a = self.nfa.sequence(then)
        sources = [s for s, _, _ in a.edges]
        if len(sources) != len(set(sources)):
            raise UnsupportedTemporal(
                "Assume() supports fixed-length sequences (##n) as consequents, not windows, "
                "repetition ranges or 'or'. Split it into several assumptions.")
        _, cur, _ = self.track(a, match)
        return [z3.Implies(z3.And(self.tick, cur[s]), g) for s, g, _ in a.edges], []


def attach(tr, st):
    """Build the monitor for a statement. Returns a dict describing what to check."""
    ts = tr.ts
    tick, st.domain = tr.tick(st.scope, st.clock) if st.clock is not None else (TRUE, None)
    enable = as_bool(tr.value(st.scope, st.enable)) if st.enable is not None else TRUE
    raw = parse(tr, st.scope, st.prop)
    prop = flatten(raw)
    if st.clock is None and prop[0] != "bool":
        raise UnsupportedTemporal(f"Temporal property '{st.label}' needs a clock context")
    mon = Monitor(ts, st.label, tick, enable)

    if st.kind == "assume":
        constraints, justice = mon.assume(prop)
        ts.constraints += constraints
        ts.justice += justice
        return None

    out = {"label": st.label, "kind": st.kind, "vacuity": None}
    if st.kind == "assert":
        # an assertion that is never active would pass for free
        out["vacuity"] = z3.And(tick, enable)
    if st.kind == "cover":
        match, _, _ = mon.track(mon.nfa.sequence(prop), TRUE)
        out["bad"] = z3.And(tick, match)
        return out

    if prop[0] == "bool":
        out["bad"] = z3.And(tick, enable, z3.Not(prop[1]))
        out["invariant"] = True
        if raw[0] == "impl":        # still report a condition that can never be true
            out["vacuity"] = z3.And(tick, enable, raw[1][1])
        return out
    if is_sequence(prop) or prop[0] != "impl":
        start = mon.once(TRUE)
    else:
        # vacuity: can the antecedent ever match at all?
        probe = Monitor(ts, st.label + ".vacuity", tick, enable)
        matched, _, _ = probe.track(probe.nfa.sequence(prop[1]), TRUE)
        out["vacuity"] = z3.And(tick, enable, matched)
        start = mon.once(TRUE)
    fail, pend = mon.violate(prop, start)
    if z3.is_false(pend):
        out["bad"] = z3.And(tick, fail)
    elif prop[0] == "eventually" or (prop[0] == "impl" and prop[2][0] == "eventually"):
        out["pending"], out["tick"], out["bad"] = pend, tick, None
    else:
        raise UnsupportedTemporal("'eventually' must be the whole property or the whole consequent")
    return out
