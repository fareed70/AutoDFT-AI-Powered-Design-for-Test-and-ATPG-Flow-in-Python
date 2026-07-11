"""
SAT-based deterministic ATPG — complete test generation with untestability
proofs.

For every hard (random/targeted-resistant) fault this module either:
  • finds a test pattern  — verified independently by the event-driven
    fault simulator before the fault is counted as detected, or
  • PROVES the fault untestable (UNSAT of the good-vs-faulty miter), or
  • reports it honestly as ABORTED when the conflict/size budget runs out.

This enables the two industry-standard metrics:
    FAULT coverage = detected / total
    TEST  coverage = detected / (total - proven untestable)

Encoding notes
--------------
Gate CNF is generated from the TRUTH TABLE of each gate's compiled
simulation expression (one bit-parallel eval yields all 2^k rows), so the
SAT model is faithful to the simulator semantics by construction — a SAT
pattern must re-verify in simulation, and an UNSAT proof means "no scan
pattern can detect this fault under the test-mode constraints
(clock=0, reset=1)".

Stuck-at miter (pre-capture, full scan):
    free vars   : primary inputs + FF scan states
    good frame  : support cone of the fault site + observables
    faulty frame: fanout cone of the fault site (site forced to stuck value)
    detect      : OR of XOR-differences at POs and FF D-inputs in the cone

Transition (LOC) miter — two time frames:
    frame 1 good (V1): PIs + scan FFs free; site must equal init value
    launch           : frame-2 FF state = frame-1 D-input values
    frame 2 good (V2): same PIs; site must equal final value
    frame 2 faulty   : site holds init value; fanout cone re-encoded
    detect           : OR of differences at frame-2 POs / FF D-inputs
"""

import re
import sys
import time
import random
from collections import defaultdict

# Support-cone encoding recurses through circuit depth
sys.setrecursionlimit(200000)
from heapq import heappush, heappop
from typing import Dict, List, Tuple, Set, Optional

from parallel_sim import (BitParallelSim, precompute_observability, MASK64,
                          BATCH_SIZE)

UNASSIGNED = -1


# ═════════════════════════════════════════════════════════════════════════════
#  Compact CDCL SAT solver (two-watched literals, 1UIP learning, restarts)
# ═════════════════════════════════════════════════════════════════════════════

class CDCL:
    """Self-contained CDCL SAT solver.

    solve() returns ('SAT', model) | ('UNSAT', None) | ('UNKNOWN', None).
    model is a list indexed by variable (1-based) with 0/1 values.
    """

    def __init__(self):
        self.n_vars   = 0
        self.clauses  = []                 # list of lists of lits
        self.watches  = defaultdict(list)  # lit -> clause indices
        self.value    = [UNASSIGNED]       # var -> 0/1/UNASSIGNED
        self.level    = [0]
        self.reason   = [None]             # var -> clause (list) or None
        self.activity = [0.0]
        self.phase    = [0]
        self.trail    = []
        self.trail_lim = []
        self.qhead    = 0
        self.var_inc  = 1.0
        self.ok       = True
        self.heap     = []                 # lazy max-activity heap

    # ── Variables ────────────────────────────────────────────────────────────

    def new_var(self) -> int:
        self.n_vars += 1
        self.value.append(UNASSIGNED)
        self.level.append(0)
        self.reason.append(None)
        self.activity.append(0.0)
        self.phase.append(0)
        heappush(self.heap, (0.0, self.n_vars))
        return self.n_vars

    def lit_val(self, lit: int) -> int:
        v = self.value[abs(lit)]
        if v == UNASSIGNED:
            return UNASSIGNED
        return v if lit > 0 else 1 - v

    # ── Clause management ────────────────────────────────────────────────────

    def add_clause(self, lits: List[int]) -> bool:
        """Add a problem clause (call only before solve()). Returns ok."""
        if not self.ok:
            return False

        # Dedup + tautology check
        seen = {}
        out = []
        for l in lits:
            if -l in seen:
                return True   # tautology — trivially satisfied
            if l not in seen:
                seen[l] = True
                out.append(l)
        lits = out

        if not lits:
            self.ok = False
            return False

        if len(lits) == 1:
            if not self.enqueue(lits[0], None):
                self.ok = False
            return self.ok

        ci = len(self.clauses)
        self.clauses.append(lits)
        self.watches[lits[0]].append(ci)
        self.watches[lits[1]].append(ci)
        return True

    def _attach_learnt(self, lits: List[int]):
        # Watch invariant: position 1 must hold a literal from the highest
        # remaining decision level, so the clause wakes up correctly after
        # backjumping
        if len(lits) > 2:
            best = max(range(1, len(lits)),
                       key=lambda i: self.level[abs(lits[i])])
            lits[1], lits[best] = lits[best], lits[1]

        ci = len(self.clauses)
        self.clauses.append(lits)
        self.watches[lits[0]].append(ci)
        self.watches[lits[1]].append(ci)

    # ── Assignment / propagation ─────────────────────────────────────────────

    def enqueue(self, lit: int, reason) -> bool:
        v = abs(lit)
        if self.value[v] != UNASSIGNED:
            return self.lit_val(lit) == 1
        self.value[v]  = 1 if lit > 0 else 0
        self.level[v]  = len(self.trail_lim)
        self.reason[v] = reason
        self.trail.append(lit)
        return True

    def propagate(self):
        """Unit propagation. Returns a conflicting clause or None."""
        while self.qhead < len(self.trail):
            lit = self.trail[self.qhead]
            self.qhead += 1
            neg = -lit

            ws = self.watches[neg]
            self.watches[neg] = []
            j = 0

            while j < len(ws):
                ci = ws[j]
                j += 1
                c = self.clauses[ci]

                # Make sure the false literal is at position 1
                if c[0] == neg:
                    c[0], c[1] = c[1], c[0]

                if self.lit_val(c[0]) == 1:        # already satisfied
                    self.watches[neg].append(ci)
                    continue

                moved = False
                for k in range(2, len(c)):
                    if self.lit_val(c[k]) != 0:    # non-false → new watch
                        c[1], c[k] = c[k], c[1]
                        self.watches[c[1]].append(ci)
                        moved = True
                        break

                if moved:
                    continue

                # Clause is unit or conflicting
                self.watches[neg].append(ci)

                if self.lit_val(c[0]) == 0:        # conflict
                    self.watches[neg].extend(ws[j:])
                    return c

                self.enqueue(c[0], c)

        return None

    # ── Conflict analysis (1UIP) ─────────────────────────────────────────────

    def analyze(self, confl) -> Tuple[List[int], int]:
        learnt   = []
        seen     = set()
        counter  = 0
        p        = None
        idx      = len(self.trail) - 1
        cur_lvl  = len(self.trail_lim)
        c        = confl

        while True:
            for q in c:
                if q == p:
                    continue
                v = abs(q)
                if v not in seen and self.level[v] > 0:
                    seen.add(v)
                    self.bump(v)
                    if self.level[v] == cur_lvl:
                        counter += 1
                    else:
                        learnt.append(q)

            while abs(self.trail[idx]) not in seen:
                idx -= 1

            p = self.trail[idx]
            v = abs(p)
            seen.discard(v)
            idx -= 1
            counter -= 1

            if counter == 0:
                break

            c = self.reason[v]

        learnt = [-p] + learnt
        back_lvl = max((self.level[abs(q)] for q in learnt[1:]), default=0)
        return learnt, back_lvl

    def bump(self, v: int):
        self.activity[v] += self.var_inc
        heappush(self.heap, (-self.activity[v], v))
        if self.activity[v] > 1e100:
            for i in range(1, self.n_vars + 1):
                self.activity[i] *= 1e-100
            self.var_inc *= 1e-100

    # ── Backtracking ─────────────────────────────────────────────────────────

    def backjump(self, lvl: int):
        while len(self.trail_lim) > lvl:
            lim = self.trail_lim.pop()
            while len(self.trail) > lim:
                lit = self.trail.pop()
                v = abs(lit)
                self.phase[v] = self.value[v]
                self.value[v]  = UNASSIGNED
                self.reason[v] = None
                heappush(self.heap, (-self.activity[v], v))
        self.qhead = len(self.trail)

    def pick_branch(self) -> Optional[int]:
        while self.heap:
            _, v = heappop(self.heap)
            if self.value[v] == UNASSIGNED:
                return v
        for v in range(1, self.n_vars + 1):
            if self.value[v] == UNASSIGNED:
                return v
        return None

    # ── Main solve loop ──────────────────────────────────────────────────────

    def solve(self, max_conflicts: int = 20000, deadline: float = None):
        if not self.ok:
            return 'UNSAT', None

        confl = self.propagate()
        if confl is not None:
            return 'UNSAT', None

        conflicts     = 0
        decisions     = 0
        restart_limit = 100

        while True:
            confl = self.propagate()

            if confl is not None:
                conflicts += 1

                if len(self.trail_lim) == 0:
                    return 'UNSAT', None

                if conflicts >= max_conflicts:
                    return 'UNKNOWN', None

                if deadline and time.time() > deadline:
                    return 'UNKNOWN', None

                learnt, back_lvl = self.analyze(confl)
                self.backjump(back_lvl)

                if len(learnt) == 1:
                    if not self.enqueue(learnt[0], None):
                        return 'UNSAT', None
                else:
                    self._attach_learnt(learnt)
                    self.enqueue(learnt[0], learnt)

                self.var_inc *= 1.05

                if conflicts % restart_limit == 0:
                    restart_limit = int(restart_limit * 1.5)
                    self.backjump(0)

            else:
                v = self.pick_branch()

                if v is None:                       # all assigned → SAT
                    model = [0] * (self.n_vars + 1)
                    for i in range(1, self.n_vars + 1):
                        model[i] = self.value[i] if self.value[i] != UNASSIGNED else 0

                    # Soundness check: every clause must really be satisfied
                    for c in self.clauses:
                        if not any((model[abs(l)] == 1) == (l > 0) for l in c):
                            return 'UNKNOWN', None

                    return 'SAT', model

                decisions += 1
                if deadline and decisions % 512 == 0 and \
                        time.time() > deadline:
                    return 'UNKNOWN', None

                self.trail_lim.append(len(self.trail))
                lit = v if self.phase[v] == 1 else -v
                self.enqueue(lit, None)


# ═════════════════════════════════════════════════════════════════════════════
#  Circuit → CNF encoder (truth tables derived from the compiled simulator)
# ═════════════════════════════════════════════════════════════════════════════

class AbortEncoding(Exception):
    pass


class CircuitEncoder:
    """
    Builds CNF miters over the SAME compiled expressions the bit-parallel
    simulator evaluates, so the SAT model matches simulation semantics
    exactly.

    Variable space: (frame, py_net_name) → SAT var.
      frame 'g'  — good pre-capture      (stuck-at)
      frame 'f'  — faulty pre-capture    (stuck-at)
      frame 'a'  — cycle-1 good V1       (LOC)
      frame 'b'  — cycle-2 good V2       (LOC)
      frame 'c'  — cycle-2 faulty        (LOC)
    """

    TT_MAX_INPUTS = 12    # gates with more inputs abort the fault

    def __init__(self, parse_result, sim: BitParallelSim):
        self.pr  = parse_result
        self.sim = sim

        # Producer map: py lhs -> assign index
        self.producer = {py: i for i, (_, py, _)
                         in enumerate(sim._assign_codes)}

        # Gate input names (py) per assign / per FF (from compiled code)
        self.assign_inputs = []
        for _, _, code in sim._assign_codes:
            try:
                names = [n for n in code.co_names if n in sim.p2v]
            except Exception:
                names = []
            self.assign_inputs.append(names)

        self.ff_inputs = []
        for _, _, code in sim._ff_codes:
            try:
                names = [n for n in code.co_names if n in sim.p2v]
            except Exception:
                names = []
            self.ff_inputs.append(names)

        # Free (fully controllable) nets: PIs + FF outputs (scan)
        self.pi_pyset = set()
        self.clk_pyset = set()
        self.rst_pyset = set()

        clocks = set(parse_result.clocks)
        resets = set(parse_result.resets)

        for name, port in parse_result.ports.items():
            if port.direction != 'input':
                continue
            for n in [name] + list(port.bit_names()):
                py = sim.v2p.get(n)
                if not py:
                    continue
                self.pi_pyset.add(py)
                if name in clocks:
                    self.clk_pyset.add(py)
                if name in resets:
                    self.rst_pyset.add(py)

        self.ffout_pyset = {sim.v2p.get(ff.output) for ff in
                            parse_result.flip_flops}
        self.ffout_pyset.discard(None)

        self.po_pyset = sim._po_pyset

        # Truth-table cache: assign/ff index -> (input names, table int)
        self._tt_cache_assign = {}
        self._tt_cache_ff = {}

        self.reset_state()

    def reset_state(self):
        self.solver  = CDCL()
        self.vars: Dict[Tuple[str, str], int] = {}
        self.encoded: Set[Tuple[str, str]] = set()
        self.n_clauses = 0
        self.max_clauses = 400000
        self.deadline = None

    # ── Variable handling ────────────────────────────────────────────────────

    def var(self, frame: str, net: str) -> int:
        # PIs are constant across the two LOC cycles → cycle-2 good frame
        # shares the cycle-1 variable
        if frame == 'b' and net in self.pi_pyset:
            frame = 'a'

        key = (frame, net)
        v = self.vars.get(key)
        if v is None:
            v = self.solver.new_var()
            self.vars[key] = v
        return v

    def add(self, lits: List[int]):
        self.n_clauses += 1
        if self.n_clauses > self.max_clauses:
            raise AbortEncoding("CNF size budget exceeded")
        # Deadline is enforced during ENCODING too — huge support cones can
        # take minutes to encode, which is what let a per-fault 60s cap
        # overrun the phase time budget
        if self.deadline and (self.n_clauses & 2047) == 0 \
                and time.time() > self.deadline:
            raise AbortEncoding("per-fault deadline exceeded while encoding")
        self.solver.add_clause(lits)

    # ── Truth tables from compiled expressions ───────────────────────────────

    def _truth_table(self, code, input_names: List[str]) -> int:
        """Return the truth table of the compiled expression as an integer
        bit-mask: bit r = output for input row r (input j = bit j of r).
        Uses bit-parallel evaluation — exact simulator semantics."""
        k = len(input_names)

        if k > self.TT_MAX_INPUTS:
            raise AbortEncoding(f"gate with {k} inputs exceeds TT limit")

        rows = 1 << k
        table = 0

        # Bit-parallel: row r of the table lives in bit r — exactly how the
        # simulator packs 64 patterns into one integer, so the resulting
        # CNF is faithful to simulation semantics by construction
        for base in range(0, rows, 64):
            n = min(64, rows - base)
            ns = {}
            for j, name in enumerate(input_names):
                bv = 0
                for r in range(n):
                    if (base + r) >> j & 1:
                        bv |= (1 << r)
                ns[name] = bv
            try:
                out = eval(code, {"__builtins__": {}}, ns) & MASK64
            except Exception:
                out = 0
            for r in range(n):
                if (out >> r) & 1:
                    table |= 1 << (base + r)

        return table

    def _encode_tt(self, out_var: int, in_vars: List[int], table: int,
                   k: int):
        """CNF for out ↔ TT(inputs): one clause per input row."""
        rows = 1 << k
        for r in range(rows):
            out_bit = (table >> r) & 1
            clause = [out_var if out_bit else -out_var]
            for j in range(k):
                clause.append(-in_vars[j] if (r >> j) & 1 else in_vars[j])
            self.add(clause)

    def tt_assign(self, idx: int):
        if idx not in self._tt_cache_assign:
            _, _, code = self.sim._assign_codes[idx]
            names = self.assign_inputs[idx]
            self._tt_cache_assign[idx] = (names, self._truth_table(code, names))
        return self._tt_cache_assign[idx]

    def tt_ff(self, idx: int):
        if idx not in self._tt_cache_ff:
            _, _, code = self.sim._ff_codes[idx]
            names = self.ff_inputs[idx]
            self._tt_cache_ff[idx] = (names, self._truth_table(code, names))
        return self._tt_cache_ff[idx]

    # ── Good-frame encoding (recursive support closure) ──────────────────────

    def encode_good(self, frame: str, net: str) -> int:
        """Encode net's good value in `frame`, recursing through its fanin.
        frame 'g' (stuck-at) / 'a' (LOC cycle 1) / 'b' (LOC cycle 2)."""
        v = self.var(frame, net)
        key = (frame, net)

        if key in self.encoded:
            return v
        self.encoded.add(key)

        # Test-mode constraints
        if net in self.clk_pyset:
            self.add([-v])          # clock held 0
            return v
        if net in self.rst_pyset:
            self.add([v])           # reset held 1 (inactive)
            return v

        if net in self.pi_pyset:
            return v                # free primary input

        if net in self.ffout_pyset:
            if frame in ('g', 'a'):
                return v            # free scan state
            # frame 'b': cycle-2 FF value = cycle-1 D-input value
            ffi = self.sim._ff_idx.get(self.sim.p2v.get(net, ''), None)
            if ffi is None:
                return v
            names, table = self.tt_ff(ffi)
            in_vars = [self.encode_good('a', n) for n in names]
            self._encode_tt(v, in_vars, table, len(names))
            return v

        idx = self.producer.get(net)
        if idx is None:
            self.add([-v])          # undriven net = constant 0 (as simulator)
            return v

        names, table = self.tt_assign(idx)
        in_vars = [self.encode_good(frame, n) for n in names]
        self._encode_tt(v, in_vars, table, len(names))
        return v

    # ── Fanout cone ──────────────────────────────────────────────────────────

    def fanout_cone(self, pn: str):
        cone_nets    = {pn}
        cone_assigns = []
        cone_ffs     = set()
        stack        = [pn]
        seen_assign  = set()

        while stack:
            x = stack.pop()
            for i in self.sim._net_consumers.get(x, ()):
                if i in seen_assign:
                    continue
                seen_assign.add(i)
                cone_assigns.append(i)
                lhs_py = self.sim._assign_codes[i][1]
                if lhs_py != pn and lhs_py not in cone_nets:
                    cone_nets.add(lhs_py)
                    stack.append(lhs_py)
            for fi in self.sim._net_ff_consumers.get(x, ()):
                cone_ffs.add(fi)

        cone_assigns.sort(key=self.sim._topo_rank.__getitem__)
        return cone_nets, cone_assigns, cone_ffs

    def encode_faulty_cone(self, good_frame: str, faulty_frame: str,
                           pn: str, stuck_val: int):
        """Encode the faulty version of pn's fanout cone. Inputs outside the
        cone reference the good frame. Returns (cone_nets, cone_ffs)."""
        cone_nets, cone_assigns, cone_ffs = self.fanout_cone(pn)

        fv = self.var(faulty_frame, pn)
        self.add([fv] if stuck_val else [-fv])

        for i in cone_assigns:
            lhs_py = self.sim._assign_codes[i][1]
            if lhs_py == pn:
                continue            # never overwrite the fault site
            names, table = self.tt_assign(i)
            in_vars = []
            for n in names:
                if n in cone_nets:
                    in_vars.append(self.var(faulty_frame, n))
                else:
                    in_vars.append(self.encode_good(good_frame, n))
            self._encode_tt(self.var(faulty_frame, lhs_py),
                            in_vars, table, len(names))

        return cone_nets, cone_ffs

    def xor_var(self, a: int, b: int) -> int:
        d = self.solver.new_var()
        self.add([-d,  a,  b])
        self.add([-d, -a, -b])
        self.add([ d, -a,  b])
        self.add([ d,  a, -b])
        return d

    def diff_at_observables(self, good_frame: str, faulty_frame: str,
                            cone_nets: Set[str], cone_ffs: Set[int]) -> List[int]:
        """Difference vars at every observation point of the cone."""
        diffs = []

        for net in cone_nets:
            if net in self.po_pyset:
                g = self.encode_good(good_frame, net)
                f = self.var(faulty_frame, net)
                diffs.append(self.xor_var(g, f))

        for fi in cone_ffs:
            names, table = self.tt_ff(fi)

            g_in = [self.encode_good(good_frame, n) for n in names]
            gd = self.solver.new_var()
            self._encode_tt(gd, g_in, table, len(names))

            f_in = []
            for n in names:
                if n in cone_nets:
                    f_in.append(self.var(faulty_frame, n))
                else:
                    f_in.append(self.encode_good(good_frame, n))
            fd = self.solver.new_var()
            self._encode_tt(fd, f_in, table, len(names))

            diffs.append(self.xor_var(gd, fd))

        return diffs

    # ── Pattern extraction ───────────────────────────────────────────────────

    def extract_pattern(self, model, frame: str):
        """Read PI + FF scan assignments out of a SAT model."""
        pi_vals, ff_vals = {}, {}

        for name, port in self.pr.ports.items():
            if port.direction != 'input':
                continue
            py = self.sim.v2p.get(name)
            v  = self.vars.get((frame, py))
            if name in set(self.pr.clocks):
                pi_vals[name] = 0
            elif name in set(self.pr.resets):
                pi_vals[name] = 1
            elif v is not None:
                pi_vals[name] = model[v]
            else:
                pi_vals[name] = 0

        for ff in self.pr.flip_flops:
            py = self.sim.v2p.get(ff.output)
            v  = self.vars.get((frame, py))
            ff_vals[ff.output] = model[v] if v is not None else 0

        return pi_vals, ff_vals


# ═════════════════════════════════════════════════════════════════════════════
#  Deterministic stuck-at ATPG
# ═════════════════════════════════════════════════════════════════════════════

def sat_prove_stuck_fault(enc: CircuitEncoder, fault_net: str,
                          fault_type: str, max_conflicts: int,
                          deadline: float = None):
    """Returns ('SAT', pi_vals, ff_vals) | ('UNSAT', None, None)
    | ('UNKNOWN', None, None)."""
    sim = enc.sim
    pn  = sim.v2p.get(fault_net)

    if not pn:
        return 'UNKNOWN', None, None

    stuck_val = 0 if fault_type == 'SA0' else 1

    enc.reset_state()
    enc.deadline = deadline

    try:
        # Activation: good value must be the opposite of the stuck value
        gv = enc.encode_good('g', pn)
        enc.add([gv] if stuck_val == 0 else [-gv])

        # Fault site directly observable → activation alone is detection
        if pn in enc.po_pyset:
            status, model = enc.solver.solve(max_conflicts, deadline)
            if status == 'SAT':
                pi, ff = enc.extract_pattern(model, 'g')
                return 'SAT', pi, ff
            return status, None, None

        cone_nets, cone_ffs = enc.encode_faulty_cone('g', 'f', pn, stuck_val)

        diffs = enc.diff_at_observables('g', 'f', cone_nets, cone_ffs)

        if not diffs:
            return 'UNSAT', None, None   # no observation point at all

        enc.add(diffs)                    # at least one difference observed

    except AbortEncoding:
        return 'UNKNOWN', None, None

    status, model = enc.solver.solve(max_conflicts, deadline)

    if status == 'SAT':
        pi, ff = enc.extract_pattern(model, 'g')
        return 'SAT', pi, ff

    return status, None, None


def run_sat_atpg(parse_result, fault_list,
                 max_conflicts: int = 20000,
                 time_budget: float = 3600.0,
                 verbose: bool = True):
    """
    PHASE 3 — SAT-based deterministic ATPG on every remaining undetected
    stuck-at fault of `fault_list` (the ORIGINAL, uncollapsed list).

    Marks faults detected (simulation-verified) or untestable (proven).
    Returns (n_detected, n_untestable, n_aborted).
    """
    undetected = [f for f in fault_list.faults
                  if not f.detected and not f.untestable]

    print(f"\n{'='*65}")
    print(f"  PHASE 3 — SAT-BASED DETERMINISTIC ATPG (stuck-at)")
    print(f"{'='*65}")
    print(f"  Faults to resolve : {len(undetected)}")
    print(f"  Method  : good-vs-faulty CNF miter, CDCL SAT")
    print(f"            SAT   → pattern (re-verified by fault simulation)")
    print(f"            UNSAT → fault PROVEN untestable")
    print(f"  Budget  : {max_conflicts} conflicts per fault"
          + (f", {time_budget:.0f}s total" if time_budget else ""))

    if not undetected:
        print(f"  Nothing to do.")
        return 0, 0, 0

    sim = BitParallelSim(parse_result)
    obs = precompute_observability(parse_result)
    enc = CircuitEncoder(parse_result, sim)

    # Cheap faults first: sort by topological rank of the fault site's
    # driving assign — a proxy for support-cone size — so the time budget
    # is spent on many small miters before the deep expensive ones
    site_rank = {py: i for i, (_, py, _) in enumerate(sim._assign_codes)}
    undetected.sort(
        key=lambda f: site_rank.get(sim.v2p.get(f.net), 0))

    n_det = n_unt = n_drop = n_abort = 0
    start = time.time()

    # FAULT DROPPING: every verified SAT pattern is collected here; each
    # full batch is fault-simulated against ALL remaining undetected
    # faults, so one deterministic pattern can retire many faults
    drop_pis: List[Dict] = []
    drop_ffs: List[Dict] = []

    def flush_drops():
        nonlocal n_drop
        if not drop_pis:
            return
        ns   = sim.simulate_precapture(drop_pis, drop_ffs, n_passes=2)
        mask = (1 << len(drop_pis)) - 1
        for f in undetected:
            if f.detected or f.untestable:
                continue
            try:
                det = sim.detect_fault_precapture(
                    f.net, f.fault_type, ns, mask, obs)
            except Exception:
                det = 0
            if det:
                f.redundant_reason = None    # clear any stale abort note
                f.detected = True
                f.detection_method = (
                    "SAT ATPG: fault dropping (pattern generated for "
                    "another fault)")
                n_drop += 1
        drop_pis.clear()
        drop_ffs.clear()

    attempted = 0

    for i, fault in enumerate(undetected):
        if fault.detected or fault.untestable:
            continue    # retired by fault dropping — no SAT call needed

        if time_budget and time.time() - start > time_budget:
            print(f"  Time budget exhausted after {attempted} SAT calls.")
            break

        # Per-fault wall-clock cap: no single miter may stall the run
        fault_deadline = time.time() + 60.0
        if time_budget:
            fault_deadline = min(fault_deadline, start + time_budget)

        attempted += 1
        status, pi, ff = sat_prove_stuck_fault(
            enc, fault.net, fault.fault_type, max_conflicts,
            deadline=fault_deadline
        )

        if status == 'SAT':
            # Independent verification by true fault simulation
            ns  = sim.simulate_precapture([pi], [ff])
            det = 0
            try:
                det = sim.detect_fault_precapture(
                    fault.net, fault.fault_type, ns, 1, obs)
            except Exception:
                det = 0

            if det:
                fault.detected = True
                fault.detection_method = (
                    "SAT ATPG: deterministic pattern, "
                    "simulation-verified")
                n_det += 1
                drop_pis.append(pi)
                drop_ffs.append(ff)
                if len(drop_pis) >= BATCH_SIZE:
                    flush_drops()
            else:
                n_abort += 1
                fault.redundant_reason = (
                    "SAT ATPG: pattern found but simulation did not "
                    "confirm — encoding mismatch")

        elif status == 'UNSAT':
            fault.untestable = True
            fault.redundant_reason = (
                "SAT-proven untestable: no scan pattern can both activate "
                "this fault and propagate it to any PO/FF under test-mode "
                "constraints (redundant logic)")
            n_unt += 1

        else:
            n_abort += 1
            fault.redundant_reason = (
                f"SAT ATPG: aborted ({max_conflicts} conflicts exceeded)")

        done = i + 1
        if verbose and (done % 100 == 0 or done == len(undetected)):
            el = time.time() - start
            print(f"  SAT: {done}/{len(undetected)} | "
                  f"detected {n_det} (+{n_drop} dropped) | "
                  f"untestable {n_unt} | "
                  f"aborted {n_abort} | {el:.0f}s")

    # Final partial batch may still retire faults — including ones past
    # the time-budget break
    flush_drops()

    # Aborts are whatever is left unresolved — recomputed by a final scan
    # so the tally can never disagree with the fault list (dropping may
    # retire faults that were provisionally counted aborted)
    n_abort = 0
    for f in undetected:
        if not f.detected and not f.untestable:
            if not f.redundant_reason:
                f.redundant_reason = "SAT ATPG: time budget exhausted"
            n_abort += 1

    fault_list.update_stats()

    print(f"\n  SAT ATPG done in {time.time()-start:.1f}s — "
          f"{n_det} detected by SAT, {n_drop} by fault dropping, "
          f"{n_unt} proven untestable, {n_abort} aborted")
    print(f"  FAULT coverage : {fault_list.coverage:.2f}%  "
          f"(detected {fault_list.detected} / {fault_list.total})")
    print(f"  TEST  coverage : {fault_list.test_coverage:.2f}%  "
          f"(untestable excluded: {fault_list.untestable})")

    return n_det + n_drop, n_unt, n_abort


# ═════════════════════════════════════════════════════════════════════════════
#  Deterministic transition-fault (LOC) ATPG
# ═════════════════════════════════════════════════════════════════════════════

def sat_prove_transition_fault(enc: CircuitEncoder, fault_net: str,
                               fault_type: str, max_conflicts: int,
                               deadline: float = None):
    """Two-time-frame LOC miter.
    Returns ('SAT', pi, ff) | ('UNSAT', None, None) | ('UNKNOWN', ...)."""
    sim = enc.sim
    pn  = sim.v2p.get(fault_net)

    if not pn:
        return 'UNKNOWN', None, None

    init_val = 0 if fault_type == 'STR' else 1

    enc.reset_state()
    enc.deadline = deadline

    try:
        # Cycle 1: site must be at the initialization value
        a = enc.encode_good('a', pn)
        enc.add([a] if init_val else [-a])

        # Cycle 2 good: site must have completed the transition
        b = enc.encode_good('b', pn)
        enc.add([-b] if init_val else [b])

        # Faulty cycle 2: site stays at the initialization value.
        # Fault effect must reach a cycle-2 observation point.
        if pn in enc.po_pyset:
            status, model = enc.solver.solve(max_conflicts, deadline)
            if status == 'SAT':
                pi, ff = enc.extract_pattern(model, 'a')
                return 'SAT', pi, ff
            return status, None, None

        cone_nets, cone_ffs = enc.encode_faulty_cone('b', 'c', pn, init_val)

        diffs = enc.diff_at_observables('b', 'c', cone_nets, cone_ffs)

        if not diffs:
            return 'UNSAT', None, None

        enc.add(diffs)

    except AbortEncoding:
        return 'UNKNOWN', None, None

    status, model = enc.solver.solve(max_conflicts, deadline)

    if status == 'SAT':
        pi, ff = enc.extract_pattern(model, 'a')
        return 'SAT', pi, ff

    return status, None, None


def run_sat_loc(parse_result, trans_fault_list, sim: BitParallelSim,
                obs_set, max_conflicts: int = 20000,
                time_budget: float = 3600.0,
                verbose: bool = True):
    """
    PHASE 3 — SAT-based deterministic LOC ATPG on remaining undetected
    transition faults. Marks detected (simulation-verified via two-cycle
    LOC) or untestable (proven). Returns (n_detected, n_untestable,
    n_aborted).
    """
    from loc_atpg import simulate_loc, detect_transition_fault

    undetected = [f for f in trans_fault_list.faults
                  if not f.detected and not f.untestable]

    print(f"\n  {'-'*63}")
    print(f"  PHASE 3 — SAT-BASED DETERMINISTIC LOC ATPG "
          f"({len(undetected)} faults)")
    print(f"  {'-'*63}")
    print(f"  Two-time-frame miter: V1 init + launch + V2 transition +")
    print(f"  faulty-cone propagation to a cycle-2 PO/FF. UNSAT = proven")
    print(f"  untestable under LOC (PIs constant across cycles).")

    if not undetected:
        print(f"  Nothing to do.")
        return 0, 0, 0

    enc = CircuitEncoder(parse_result, sim)

    # Cheap faults first: sort by topological rank of the fault site's
    # driving assign (proxy for support-cone size)
    site_rank = {py: i for i, (_, py, _) in enumerate(sim._assign_codes)}
    undetected.sort(
        key=lambda f: site_rank.get(sim.v2p.get(f.net), 0))

    n_det = n_unt = n_drop = n_abort = 0
    start = time.time()

    # FAULT DROPPING: verified two-cycle SAT patterns are batched and
    # LOC-fault-simulated against ALL remaining undetected faults
    drop_pis: List[Dict] = []
    drop_ffs: List[Dict] = []

    def flush_drops():
        nonlocal n_drop
        if not drop_pis:
            return
        v1c, v2c = simulate_loc(sim, drop_pis, drop_ffs, len(drop_pis))
        mask = (1 << len(drop_pis)) - 1
        for f in undetected:
            if f.detected or f.untestable:
                continue
            try:
                det = detect_transition_fault(
                    sim, f.net, f.fault_type, v1c, v2c, mask, obs_set)
            except Exception:
                det = 0
            if det:
                f.redundant_reason = None    # clear any stale abort note
                f.detected = True
                f.detection_method = (
                    "SAT LOC ATPG: fault dropping (pattern generated "
                    "for another fault)")
                n_drop += 1
        drop_pis.clear()
        drop_ffs.clear()

    attempted = 0

    for i, fault in enumerate(undetected):
        if fault.detected or fault.untestable:
            continue    # retired by fault dropping — no SAT call needed

        if time_budget and time.time() - start > time_budget:
            print(f"  Time budget exhausted after {attempted} SAT calls.")
            break

        # Per-fault wall-clock cap: no single miter may stall the run
        fault_deadline = time.time() + 60.0
        if time_budget:
            fault_deadline = min(fault_deadline, start + time_budget)

        attempted += 1
        status, pi, ff = sat_prove_transition_fault(
            enc, fault.net, fault.fault_type, max_conflicts,
            deadline=fault_deadline
        )

        if status == 'SAT':
            # Independent verification: two-cycle LOC fault simulation
            v1c, v2c = simulate_loc(sim, [pi], [ff], 1)
            det = detect_transition_fault(
                sim, fault.net, fault.fault_type, v1c, v2c, 1, obs_set)

            if det:
                fault.detected = True
                fault.detection_method = (
                    "SAT LOC ATPG: deterministic two-cycle pattern, "
                    "simulation-verified")
                n_det += 1
                drop_pis.append(pi)
                drop_ffs.append(ff)
                if len(drop_pis) >= BATCH_SIZE:
                    flush_drops()
            else:
                n_abort += 1
                fault.redundant_reason = (
                    "SAT LOC: pattern found but simulation did not "
                    "confirm — encoding mismatch")

        elif status == 'UNSAT':
            fault.untestable = True
            fault.redundant_reason = (
                "SAT-proven LOC-untestable: no scan-load + launch can "
                "initialize, transition AND propagate this fault "
                "(PIs constant across the two cycles)")
            n_unt += 1

        else:
            n_abort += 1
            fault.redundant_reason = (
                f"SAT LOC: aborted ({max_conflicts} conflicts exceeded)")

        done = i + 1
        if verbose and (done % 100 == 0 or done == len(undetected)):
            el = time.time() - start
            print(f"  SAT-LOC: {done}/{len(undetected)} | "
                  f"detected {n_det} (+{n_drop} dropped) | "
                  f"untestable {n_unt} | "
                  f"aborted {n_abort} | {el:.0f}s")

    # Final partial batch may still retire faults — including ones past
    # the time-budget break
    flush_drops()

    # Aborts are whatever is left unresolved — recomputed by a final scan
    # so the tally can never disagree with the fault list
    n_abort = 0
    for f in undetected:
        if not f.detected and not f.untestable:
            if not f.redundant_reason:
                f.redundant_reason = "SAT LOC: time budget exhausted"
            n_abort += 1

    trans_fault_list.update_stats()

    print(f"\n  SAT LOC done in {time.time()-start:.1f}s — "
          f"{n_det} detected by SAT, {n_drop} by fault dropping, "
          f"{n_unt} proven untestable, {n_abort} aborted")

    return n_det + n_drop, n_unt, n_abort
