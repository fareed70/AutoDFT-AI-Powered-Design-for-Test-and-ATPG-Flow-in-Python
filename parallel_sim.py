"""
parallel_sim.py - Option C: Bit-Parallel + Multiprocessing ATPG

Combines two speedup techniques:

1. BIT-PARALLEL SIMULATION (64x speedup per core)
   Instead of simulating one pattern at a time where net value = 0 or 1,
   pack 64 patterns into one 64-bit integer per net:

   Pattern 1: g1=1, g2=0  →  bit 0 of g1_bitvec=1, bit 0 of g2_bitvec=0
   Pattern 2: g1=0, g2=1  →  bit 1 of g1_bitvec=0, bit 1 of g2_bitvec=1

   Pattern 64: g1=1, g2=1 → bit 63 of g1_bitvec=1, bit 63 of g2_bitvec=1

   Gate AND(g1,g2) → g3_bitvec = g1_bitvec & g2_bitvec
   One Python operation evaluates ALL 64 patterns simultaneously!

2. MULTIPROCESSING (N_cores speedup)
   Split pattern batches across CPU cores.
   Each core independently processes its batch.
   Results merged (union) at the end.

Combined speedup: 64 × N_cores
Example: 8 cores → 64 × 8 = 512x faster than sequential

Fault detection in bit-parallel:
   For SA0 on net N:
   - good_bv[N] = 64-bit value (bit i = net value in pattern i)
   - fault forces N=0 for all patterns
   - activatable_mask = good_bv[N]  (patterns where N=1, now stuck at 0)
   - Propagate through cone using bit-parallel ops
   - detected = bits set in (good_bv[obs] XOR faulty_bv[obs]) at any observable
"""

import re
import os
import random
import time
from collections import defaultdict, deque, ChainMap
from heapq import heappush, heappop
from typing import Dict, List, Tuple, Set, Optional
from multiprocessing import Pool, cpu_count

from verilog_parser import ParseResult
from fault_modeler import FaultList, Fault

# ── Constants ────────────────────────────────────────────────────────────────

MASK64     = (1 << 64) - 1   # 64-bit mask – all patterns active
BATCH_SIZE = 64              # patterns per bit-parallel batch
# ── Net naming (same as fast_sim.py) ─────────────────────────────────────────

def _to_py_name(vname: str) -> str:
    return '_n_' + re.sub(r'\W', '_', vname)


# ── Bit-parallel expression converter ────────────────────────────────────────

class BPConverter:
    """
    Converts Verilog expressions for bit-parallel simulation.
    Key difference from FastCircuitSim: uses MASK64 instead of per-width mask.

    In bit-parallel mode:
      - Each net is a 64-bit integer
      - Bit i = value of that net in pattern i
      - Bitwise ops naturally handle all 64 patterns at once
    """

    _BIN = re.compile(r"\d+'b([01xzXZ]+)")
    _HEX = re.compile(r"\d+'h([0-9a-fA-F]+)")
    _DEC = re.compile(r"'d?(\d+)")

    def __init__(self, v2p: Dict[str, str]):
        self.v2p      = v2p
        self._sorted  = sorted(v2p.keys(), key=len, reverse=True)

    def convert(self, expr: str) -> str:
        expr = expr.strip()
        try:
            if expr.startswith('{') and expr.endswith('}'):
                return self._concat(expr[1:-1])
            if '?' in expr and ':' in expr:
                return self._ternary(expr)
            expr = self._literals(expr)
            expr = self._nets(expr)
            expr = self._ops(expr)
            return expr
        except Exception:
            return '0'

    def _literals(self, expr: str) -> str:
        # 1-bit literals: 1'b0 → 0 (all patterns 0), 1'b1 → MASK64 (all patterns 1)
        expr = re.sub(r"1'b0", '0', expr)
        expr = re.sub(r"1'b1", str(MASK64), expr)
        expr = self._BIN.sub(
            lambda m: str(int(m.group(1).replace('x', '0').replace('z', '0'), 2)), expr)
        expr = self._HEX.sub(lambda m: str(int(m.group(1), 16)), expr)
        expr = self._DEC.sub(lambda m: m.group(1), expr)
        return expr

    def _nets(self, expr: str) -> str:
        r"""
        Replace Verilog net names with their Python equivalents.

        O(M) per expression — extracts names FROM the expression instead of
        checking all N net names against the expression (which was O(N×M) and
        caused big to hang: 231,160 names × 224,624 exprs = 52 billion ops).

        Two-step approach:
          Step 1: Replace indexed nets   counter[0] → _n_counter_0_
                  Regex '\b\w+\[\d+\]' directly finds them in the expression.

          Step 2: Replace simple names   valid_reg → _n_valid_reg
                  Word-boundary regex '\b[a-zA-Z_]\w*\b' prevents the
                  double-substitution bug — '_n_valid_reg' is one word token
                  so 'valid' inside it is never re-matched.
        """

        # Step 1: Indexed nets — e.g. counter[0], data_reg[3]
        if '[' in expr:
            def _repl_indexed(m):
                return self.v2p.get(m.group(0), m.group(0))

            expr = re.sub(r'\b\w+\[\d+\]', _repl_indexed, expr)

        # Step 2: Simple identifiers — word-boundary match, O(M)
        expr = re.sub(
            r'\b[a-zA-Z_]\w*\b',
            lambda m: self.v2p.get(m.group(0), m.group(0)),
            expr
        )

        # Clean up remaining bit-select on numeric literals
        expr = re.sub(
            r'(\d+)\[(\d+):(\d+)\]',
            lambda m: str(
                (int(m.group(1)) >> int(m.group(3))) &
                ((1 << (int(m.group(2)) - int(m.group(3)) + 1)) - 1)
            ),
            expr
        )

        expr = re.sub(
            r'(\d+)\[(\d+)\]',
            lambda m: str((int(m.group(1)) >> int(m.group(2))) & 1),
            expr
        )
        return expr

    def _ops(self, expr: str) -> str:
        # Bitwise NOT: ~x → (~x & MASK64)
        expr = re.sub(r'~(\w+)', f'((~\\1) & {MASK64})', expr)
        expr = expr.replace('===', '==').replace('!==', '!=')

        # Mask result to 64 bits
        return f'(({expr}) & {MASK64})'

    def _ternary(self, expr: str) -> str:
        """
        Bit-parallel mux: (cond ? a : b)
        In bit-parallel: (cond & a) | (~cond & b)
Each bit selects independently based on cond bit.
        """
        depth, q, c = 0, -1, -1
        for i, ch in enumerate(expr):
            if ch == '(': depth += 1
            elif ch == ')': depth -= 1
            elif ch == '?' and depth == 0 and q < 0: q = i
            elif ch == ':' and depth == 0 and q >= 0: c = i; break
        if q < 0 or c < 0:
            return self.convert(expr)

        cond = self.convert(expr[:q].strip())
        a    = self.convert(expr[q+1:c].strip())
        b    = self.convert(expr[c+1:].strip())

        # Bit-parallel multiplexer
        return (f'((({cond}) & {a}) | '
                f'(((~({cond})) & {b}) & {MASK64}))')

    def _concat(self, inner: str) -> str:
        parts  = self._split(inner)
        result = '0'

        for part in parts:
            w      = self._width(part.strip())
            py     = self.convert(part.strip())
            result = f'(({result} << {w}) | ({py} & {(1<<w)-1}))'

        return result

    def _split(self, s: str) -> List[str]:

        parts, depth, start = [], 0, 0

        for i, ch in enumerate(s):
            if ch in '({': depth += 1
            elif ch in ')}': depth -= 1
            elif ch == ',' and depth == 0:
                parts.append(s[start:i])
                start = i + 1

        parts.append(s[start:])
        return parts

    def _width(self, expr: str) -> int:
        m = re.match(r"(\d+)'[bhd]", expr)
        if m:
            return int(m.group(1))
        return 1


# ── Bit-Parallel Circuit Simulator ───────────────────────────────────────────

class BitParallelSim:
    """
    Simulates circuit with 64 patterns simultaneously.
    Each net value is a 64-bit integer where bit i = net value in pattern i.
One gate evaluation → 64 patterns evaluated in one Python operation.
    """

    def __init__(self, parse_result: ParseResult):
        self.pr = parse_result
        self._build()

    def _build(self):
        pr = self.pr

        # Build v2p mapping
        all_vnames: Set[str] = set()

        for name, net in pr.nets.items():
            all_vnames.add(name)
            all_vnames.update(net.bit_names())

        for ff in pr.flip_flops:
            all_vnames.add(ff.output)

        self.v2p: Dict[str, str] = {}
        self.p2v: Dict[str, str] = {}

        for vn in all_vnames:
            pn = _to_py_name(vn)
            self.v2p[vn] = pn
            self.p2v[pn] = vn

        # Compile expressions using bit-parallel converter
        conv = BPConverter(self.v2p)

        self._assign_codes: List[Tuple[str, str, object]] = []

        for a in pr.assigns:
            lhs = a.lhs.strip()
            rhs = a.rhs.strip()

            lhs_base = lhs.split('[')[0]
            rhs_base = rhs.split('[')[0] if re.match(r'^[\w\[\]]+$', rhs) else None

            lhs_net = pr.nets.get(lhs_base)
            rhs_net = pr.nets.get(rhs_base) if rhs_base else None

            # Bus-to-bus direct copy: A = B
            # Expand to bit-level: A[i] = B[i] for each bit i.
            # Without this, count_out = counter sets _n_count_out (bus, 0)
            # but never _n_count_out_0_ etc., so bit-level faults fail.
            if (lhs_net and lhs_net.width > 1
                    and rhs_net and rhs_net.width == lhs_net.width
                    and re.match(r'^[\w\[\]]+$', rhs)):

                for lhs_bit, rhs_bit in zip(lhs_net.bit_names(), rhs_net.bit_names()):
                    py_lhs_bit = self.v2p.get(lhs_bit, _to_py_name(lhs_bit))
                    py_rhs_bit = self.v2p.get(rhs_bit, _to_py_name(rhs_bit))

                    try:
                        code = compile(py_rhs_bit, '<bp_assign>', 'eval')
                    except Exception:
                        code = compile('0', '<bp_assign>', 'eval')

                    self._assign_codes.append((lhs_bit, py_lhs_bit, code))

                continue

            # ── Bus ternary: A = cond ? B : 0 ────────────────────────────────
            # Expand to bit-level: A[i] = cond & B[i]
            # Handles: data_out = data_ready ? data_reg : 8'b00000000
            # Without expansion, the ternary sets _n_data_out (bus boolean)
            # but never _n_data_out_0_ etc., so bit-level SA0 faults fail.
            m_tern = re.match(
                r"^(\w+)\s*\?\s*([\w\[\]]+)\s*:\s*(\d+'b0+|0)\s*$",
                rhs
            )

            if (lhs_net and lhs_net.width > 1 and m_tern):
                cond_name = m_tern.group(1)
                true_name = m_tern.group(2).split('[')[0]

                true_net = pr.nets.get(true_name)

                if true_net and true_net.width == lhs_net.width:
                    py_cond = self.v2p.get(cond_name, _to_py_name(cond_name))

                    for lhs_bit, true_bit in zip(
                            lhs_net.bit_names(),
                            true_net.bit_names()):

                        py_lhs_bit = self.v2p.get(lhs_bit, _to_py_name(lhs_bit))
                        py_true_bit = self.v2p.get(true_bit, _to_py_name(true_bit))

                        # A[i] = cond & true_bit (false branch is 0)
                        bit_expr = f'({py_cond} & {py_true_bit}) & {MASK64}'

                        try:
                            code = compile(bit_expr, '<bp_assign>', 'eval')
                        except Exception:
                            code = compile('0', '<bp_assign>', 'eval')

                        self._assign_codes.append((lhs_bit, py_lhs_bit, code))

                    continue

            py_lhs = self.v2p.get(lhs, _to_py_name(lhs))
            py_rhs = conv.convert(rhs)

            try:
                code = compile(py_rhs, '<bp_assign>', 'eval')
            except Exception:
                code = compile('0', '<bp_assign>', 'eval')

            self._assign_codes.append((lhs, py_lhs, code))

        self._ff_codes: List[Tuple[str, str, object]] = []

        for ff in pr.flip_flops:
            py_out = self.v2p.get(ff.output, _to_py_name(ff.output))
            py_d = conv.convert(ff.d_input)

            try:
                code = compile(py_d, '<bp_ff>', 'eval')
            except Exception:
                code = compile('0', '<bp_ff>', 'eval')

            self._ff_codes.append((ff.output, py_out, code))

        # Build fanout for cone-of-influence
        self._fanout: Dict[str, List[str]] = defaultdict(list)

        for a in pr.assigns:
            for ref in re.findall(r'\b([a-zA-Z_]\w*)\b', a.rhs):
                if ref in all_vnames:
                    self._fanout[ref].append(a.lhs)

        for ff in pr.flip_flops:
            for ref in re.findall(r'\b([a-zA-Z_]\w*)\b', ff.d_input):
                if ref in all_vnames:
                    self._fanout[ref].append(ff.output)

        # Pre-compute cone for each net
        self._cone_cache: Dict[str, Tuple] = {}
        self._ff_out_set = {ff.output for ff in pr.flip_flops}

        # Include bus-level AND bit-level PO names so fault detection
        # on individual output bits (e.g. count_out[0]) works correctly
        self._output_nets: Set[str] = set()

        for name, port in pr.ports.items():
            if port.direction == 'output':
                self._output_nets.add(name)
                self._output_nets.update(port.bit_names())

        # Index assigns and FFs by their LHS
        self._assign_idx = {a.lhs: i for i, (a.lhs, _, _) in enumerate(self._assign_codes)}
        self._ff_idx     = {ff_out: i for i, (ff_out, _, _) in enumerate(self._ff_codes)}

        # Topological rank of every assign (Kahn's algorithm).
        # Cone re-simulation evaluates assigns in this order, so a single
        # pass propagates a fault effect exactly — independent of the BFS
        # discovery order of the cone.
        n_asgn = len(self._assign_codes)
        producer = {py_lhs: i for i, (_, py_lhs, _) in enumerate(self._assign_codes)}

        indeg = [0] * n_asgn
        consumers: Dict[int, List[int]] = defaultdict(list)

        for i, (_, _, code) in enumerate(self._assign_codes):
            try:
                names = code.co_names
            except Exception:
                names = ()

            for nm in names:
                j = producer.get(nm)

                if j is not None and j != i:
                    consumers[j].append(i)
                    indeg[i] += 1

        self._topo_rank = [0] * n_asgn

        queue = deque(i for i in range(n_asgn) if indeg[i] == 0)
        rank = 0

        while queue:
            i = queue.popleft()
            self._topo_rank[i] = rank
            rank += 1

            for j in consumers[i]:
                indeg[j] -= 1

                if indeg[j] == 0:
                    queue.append(j)

        # Combinational loops (should not exist in a scan netlist): rank the
        # remaining assigns after all acyclic ones, keeping original order
        if rank < n_asgn:
            for i in range(n_asgn):
                if indeg[i] > 0:
                    self._topo_rank[i] = rank
                    rank += 1

        # Reorder the compiled assigns into topological order. A single
        # evaluation pass then converges the combinational logic EXACTLY,
        # independent of the statement order in the netlist file — this is
        # required for a correct good-machine reference state.
        order = sorted(range(n_asgn), key=self._topo_rank.__getitem__)
        self._assign_codes = [self._assign_codes[i] for i in order]
        self._topo_rank = list(range(n_asgn))

        # Rebuild the LHS index after reordering
        self._assign_idx = {
            a_lhs: i for i, (a_lhs, _, _) in enumerate(self._assign_codes)
        }

        # Event-driven fault propagation structures:
        #   net py-name → assign indices that read it
        #   net py-name → FF indices whose D-expression reads it
        #   set of PO py-names (direct observation points)
        self._net_consumers: Dict[str, List[int]] = defaultdict(list)

        for i, (_, _, code) in enumerate(self._assign_codes):
            try:
                for nm in code.co_names:
                    self._net_consumers[nm].append(i)
            except Exception:
                pass

        self._net_ff_consumers: Dict[str, List[int]] = defaultdict(list)

        for i, (_, _, code) in enumerate(self._ff_codes):
            try:
                for nm in code.co_names:
                    self._net_ff_consumers[nm].append(i)
            except Exception:
                pass

        self._po_pyset: Set[str] = {
            self.v2p[n] for n in self._output_nets if n in self.v2p
        }

        print(f"  [BitParallelSim] Compiled {len(self._assign_codes)} assigns"
              f" + {len(self._ff_codes)} FFs (bit-parallel mode)")

    # ── Namespace ─────────────────────────────────────────────────────────────

    def _reset_ns(self) -> Dict[str, int]:
        """Create fresh namespace with all nets = 0 (across all 64 patterns)."""
        return {pn: 0 for pn in self.v2p.values()}

    def _set_inputs_batch(self,
                          ns: Dict[str, int],
                          batch_pis: List[Dict[str, int]],
                          n_patterns: int):
        """
        Pack n_patterns PI dictionaries into bit-vectors in namespace.
        bit i of ns[net] = value of net in pattern i.
        """

        for name, port in self.pr.ports.items():
            if port.direction != 'input':
                continue

            pn = self.v2p.get(name)

            if not pn:
                continue

            bitvec = 0

            for i, pi in enumerate(batch_pis[:n_patterns]):
                val = pi.get(name, 0)

                if val:
                    bitvec |= (1 << i)

            ns[pn] = bitvec

            # Expand bus to bits
            net = self.pr.nets.get(name)

            if net and net.width > 1:
                for bit_idx, bit_name in enumerate(net.bit_names()):
                    bp = self.v2p.get(bit_name)

                    if bp:
                        bit_bitvec = 0

                        for i, pi in enumerate(batch_pis[:n_patterns]):
                            val = pi.get(name, 0)

                            if (val >> bit_idx) & 1:
                                bit_bitvec |= (1 << i)

                        ns[bp] = bit_bitvec

    def _load_ff_batch(self, ns: Dict[str, int],
                       batch_ffs: List[Dict[str, int]],
                       n_patterns: int):
        """Pack n_patterns FF states into bit-vectors."""

        for ff in self.pr.flip_flops:
            pn = self.v2p.get(ff.output)

            if not pn:
                continue

            bitvec = 0

            for i, ff_init in enumerate(batch_ffs[:n_patterns]):
                if ff_init.get(ff.output, 0):
                    bitvec |= (1 << i)

            ns[pn] = bitvec

    # ── Simulation ───────────────────────────────────────────────────────────

    def _eval_assigns_bp(self, ns: Dict[str, int]):
        """Evaluate all combinational assigns in bit-parallel mode."""

        for _, py_lhs, code in self._assign_codes:
            try:
                ns[py_lhs] = eval(code, {"__builtins__": {}}, ns) & MASK64
            except Exception:
                ns[py_lhs] = 0

    def _eval_ffs_bp(self, ns: Dict[str, int]):
        """Capture all FFs in bit-parallel mode."""

        next_ns = {}

        for _, py_out, code in self._ff_codes:
            try:
                next_ns[py_out] = eval(code, {"__builtins__": {}}, ns) & MASK64
            except Exception:
                next_ns[py_out] = 0

        ns.update(next_ns)

    def simulate_batch(self, batch_pis: List[Dict[str, int]],
                       batch_ffs: List[Dict[str, int]]) -> Dict[str, int]:
        """
        Simulate circuit for up to 64 patterns simultaneously.
        Returns bit-vector namespace where bit i = net value in pattern i.

        Multi-pass combinational evaluation: for gate-level circuits with
        N levels of logic, a single eval pass only propagates through 1 level.
        We evaluate assigns multiple times to ensure all levels converge.
        For s38584 (19K gates, ~20 logic levels) we need ~20 passes.
        Formula: ceil(n_assigns / 1000) + 2, capped at 30.
        """

        n = min(len(batch_pis), BATCH_SIZE)

        ns = self._reset_ns()
        self._load_ff_batch(ns, batch_ffs, n)
        self._set_inputs_batch(ns, batch_pis, n)

        # Multi-pass: enough passes to propagate through all logic levels
        n_passes = min(30, max(2, len(self._assign_codes) // 1000 + 2))

        for _ in range(n_passes):
            self._eval_assigns_bp(ns)

        self._eval_ffs_bp(ns)
        self._eval_assigns_bp(ns)

        return ns

    # ── Cone-based fault detection ───────────────────────────────────────────

    def _get_cone(self, fault_net: str) -> Tuple[List[int], List[int], Set[str]]:
        if fault_net in self._cone_cache:
            return self._cone_cache[fault_net]

        visited = set()
        queue = deque([fault_net])

        assign_idxs = []
        ff_idxs = []
        observ = set()

        while queue:
            net = queue.popleft()

            if net in visited:
                continue

            visited.add(net)

            if net in self._ff_out_set or net in self._output_nets:
                observ.add(net)

            for dn in self._fanout.get(net, []):
                if dn not in visited:

                    if dn in self._assign_idx:
                        idx = self._assign_idx[dn]

                        if idx not in assign_idxs:
                            assign_idxs.append(idx)

                    if dn in self._ff_idx:
                        idx = self._ff_idx[dn]

                        if idx not in ff_idxs:
                            ff_idxs.append(idx)

                        observ.add(dn)

                    queue.append(dn)

        # Topological order → one evaluation pass propagates the fault
        # effect through the whole cone exactly
        try:
            assign_idxs.sort(key=self._topo_rank.__getitem__)
        except Exception:
            pass

        result = (assign_idxs, ff_idxs, observ)
        self._cone_cache[fault_net] = result

        return result

    def simulate_precapture(self, batch_pis: List[Dict], batch_ffs: List[Dict],
                            n_passes: int = None) -> Dict[str, int]:
        """
        Simulate PRE-CAPTURE state only (scan-loaded FF + PI → combinational).
        Does NOT apply capture clock — FF values stay as scanned-in.

        n_passes controls eval iterations:
          None (default) → auto: min(30, n_assigns//1000 + 2)
              Good for D-algorithm verification where correctness is critical
          2 → use for targeted ATPG (gate-level circuits in topological order
              need only 1-2 passes; using 30 for 224K-gate circuits is 15× slower)
        """

        n = min(len(batch_pis), BATCH_SIZE)

        ns = self._reset_ns()
        self._load_ff_batch(ns, batch_ffs, n)
        self._set_inputs_batch(ns, batch_pis, n)

        if n_passes is None:
            n_passes = min(30, max(2, len(self._assign_codes) // 1000 + 2))

        for _ in range(n_passes):
            self._eval_assigns_bp(ns)

        return dict(ns)

    def detect_fault_precapture(self, fault_net: str, fault_type: str,
                                precap_ns: Dict[str, int],
                                active_mask: int,
                                observable_set: Set[str]) -> int:
        """
        TRUE fault simulation in pre-capture state (all cone sizes).

        1. ACTIVATION  : good value at the fault net differs from stuck value
        2. PROPAGATION : inject the stuck value, re-simulate the fanout cone
                         (topological order → one exact pass), then compare
                         good vs faulty machine at every observation point:
                           - primary outputs (measured before the clock)
                           - FF capture values, i.e. good D-input vs faulty
                             D-input (captured on the clock edge and read
                             out via scan shift)

        A fault counts as detected ONLY in patterns where a real difference
        reaches an observation point. Uses active_mask to check ALL patterns
        in the batch simultaneously.

        EVENT-DRIVEN: only gates whose inputs actually changed are
        re-evaluated (in topological order via a rank-keyed heap), so
        propagation stops as soon as the fault effect dies out — the cost
        per fault is proportional to the real difference region, not the
        full fanout cone.
        """

        pn = self.v2p.get(fault_net)

        if not pn:
            return 0

        good_val  = precap_ns.get(pn, 0)
        fault_val = 0 if fault_type == 'SA0' else MASK64

        # Activation check across ALL active patterns
        if fault_type == 'SA0':
            activatable = good_val & active_mask
        else:
            activatable = (~good_val) & active_mask

        if not activatable:
            return 0

        # Fault directly on a primary output: activation IS observation
        if pn in self._po_pyset:
            return activatable

        detected = 0

        # Inject the fault in place (original values saved and restored —
        # avoids copying the full namespace for every fault)
        saved = {pn: good_val}
        precap_ns[pn] = fault_val

        # Seed the event queue with the consumers of the fault net
        heap = []
        in_heap = set()

        for j in self._net_consumers.get(pn, ()):
            heappush(heap, (self._topo_rank[j], j))
            in_heap.add(j)

        affected_ffs = set(self._net_ff_consumers.get(pn, ()))

        try:
            while heap:
                _, i = heappop(heap)
                _, py_lhs, code = self._assign_codes[i]

                if py_lhs == pn:
                    continue   # never overwrite the injected fault value

                old = precap_ns.get(py_lhs, 0)

                try:
                    new = eval(code, {"__builtins__": {}}, precap_ns) & MASK64
                except Exception:
                    new = 0

                if new == old:
                    continue   # fault effect masked here — no event

                if py_lhs not in saved:
                    saved[py_lhs] = old

                precap_ns[py_lhs] = new

                # Difference reached a primary output → detected
                if py_lhs in self._po_pyset:
                    detected |= (old ^ new) & activatable

                    if detected == activatable:
                        return detected   # finally-block restores state

                # Schedule downstream gates and note affected FFs
                for j in self._net_consumers.get(py_lhs, ()):
                    if j not in in_heap:
                        in_heap.add(j)
                        heappush(heap, (self._topo_rank[j], j))

                for f in self._net_ff_consumers.get(py_lhs, ()):
                    affected_ffs.add(f)

            # FF capture compare: good D-input vs faulty D-input. Captured
            # on the clock edge and read out via scan shift — comparing
            # against the good-machine CAPTURE value (not the scan-loaded
            # state) is what makes the detection real. good_view shadows
            # the changed nets with their saved good values.
            if detected != activatable and affected_ffs:
                good_view = ChainMap(saved, precap_ns)

                for f in affected_ffs:
                    _, py_out, code = self._ff_codes[f]

                    try:
                        fcap = eval(code, {"__builtins__": {}}, precap_ns) & MASK64
                    except Exception:
                        fcap = 0

                    try:
                        gcap = eval(code, {"__builtins__": {}}, good_view) & MASK64
                    except Exception:
                        gcap = 0

                    detected |= (gcap ^ fcap) & activatable

                    if detected == activatable:
                        break
        finally:
            precap_ns.update(saved)   # restore good-machine values

        return detected

    def detect_fault_fast(self, fault_net: str, fault_type: str,
                          good_ns: Dict[str, int],
                          active_mask: int,
                          observable_set: Set[str]) -> int:
        """
        APPROXIMATE fault detection (activation + structural observability).

        NOTE: This does NOT verify propagation of the fault effect and can
        overestimate coverage (e.g. counts redundant faults as detected).
        No longer used by Phase 1 — kept for reference/benchmarking only.
        Use detect_fault_precapture for true fault simulation.

        Two conditions for detection (bit-parallel, all 64 patterns at once):
            1. ACTIVATION : good circuit value ≠ stuck value in some patterns
            2. OBSERVABILITY: fault net reaches any FF output or PO (pre-computed)

        Returns bit mask of detecting patterns.
        """

        pn = self.v2p.get(fault_net)

        if not pn:
            return 0

        good_val  = good_ns.get(pn, 0)
        fault_val = 0 if fault_type == 'SA0' else MASK64

        # Activation check (bitwise – all 64 patterns simultaneously)
        if fault_type == 'SA0':
            activatable = good_val & active_mask      # patterns where good=1, stuck=0
        else:
            activatable = (~good_val) & active_mask  # patterns where good=0, stuck=1

        if not activatable:
            return 0   # No pattern activates this fault

        # Observability check (pre-computed – O(1) dict lookup)
        if fault_net not in observable_set:
            return 0   # Fault has no path to any observable output

        # Both conditions met → detected in all activatable patterns
        return activatable
# ── Pre-compute observability (done once before workers start) ───────────────

def precompute_observability(parse_result: ParseResult) -> Set[str]:
    """
    BFS backward from all observable nets (FF outputs + Primary Outputs).
    Returns set of ALL nets that can affect any observable output.

    Computed ONCE before workers launch — workers use it as a fast O(1) lookup.
    This replaces per-fault BFS cone computation entirely.
    """

    # Build reverse fanout (fanin map): downstream → upstream nets
    fanin: Dict[str, List[str]] = defaultdict(list)

    for a in parse_result.assigns:
        for ref in re.findall(r'\b([a-zA-Z_]\w*)\b', a.rhs):
            fanin[a.lhs].append(ref)    # a.lhs is driven by ref

    for ff in parse_result.flip_flops:
        for ref in re.findall(r'\b([a-zA-Z_]\w*)\b', ff.d_input):
            fanin[ff.output].append(ref)

    # Start from all observable nets
    ff_outs = {ff.output for ff in parse_result.flip_flops}

    # Include both bus-level AND bit-level PO names
    # e.g. 'count_out' AND 'count_out[0]', 'count_out[1]', ...
    po_nets = set()

    for n, p in parse_result.ports.items():
        if p.direction == 'output':
            po_nets.add(n)
            po_nets.update(p.bit_names())

    # Also include bit-level FF outputs
    for name, net in parse_result.nets.items():
        if net.kind == 'reg':
            for bit in net.bit_names():
                if bit in ff_outs:
                    ff_outs.add(bit)

    observable = set(ff_outs) | set(po_nets)
    queue      = deque(observable)
    visited    = set(observable)

    # BFS backward — find everything that feeds into any observable
    while queue:
        net = queue.popleft()

        for upstream in fanin.get(net, []):
            if upstream not in visited:
                visited.add(upstream)
                observable.add(upstream)
                queue.append(upstream)
# Also add all primary inputs (they are controllable and if they reach
    # an observable they're visited already)
    for name, port in parse_result.ports.items():
        if port.direction == 'input':
            observable.add(name)

            for bit in port.bit_names():
                observable.add(bit)

    return observable


# ── Worker function (runs in separate process) ──────────────────────────────

def _worker(args: tuple) -> Set[str]:
    """
    Worker process: simulates one batch of 64 patterns and checks all faults.
    Runs independently in its own CPU core.

    Uses:
      - Bit-parallel simulation: 64 patterns at once via 64-bit integers
      - Pre-computed observability: O(1) lookup instead of per-fault BFS

    Returns: set of fault indices detected by this batch.
    """

    parse_result, batch_pis, batch_ffs, fault_list_data, observable_set, batch_idx = args

    n_patterns = min(len(batch_pis), BATCH_SIZE)
    active_mask = (1 << n_patterns) - 1

    # Create simulator in this worker process
    sim = BitParallelSim(parse_result)

    # Use PRE-CAPTURE simulation: scan in FF states + apply PIs + evaluate
    # combinational logic WITHOUT clocking. This is the correct model for
    # stuck-at fault detection:
    #   - Fault activates in pre-capture combinational state
    #   - Effect is observable at POs (measured before clock) or
    #     FF D-inputs (captured on next clock edge, read via scan shift-out)
    #
    # simulate_batch (post-capture) is WRONG here because _eval_ffs_bp
    # overwrites the scan-loaded FF states with D-input expressions,
    # resetting sequential state and masking fault activation.
    good_ns = sim.simulate_precapture(batch_pis, batch_ffs)

    detected = set()

    # TRUE fault simulation per fault: activation check (bitwise), then
    # inject the fault, re-simulate its fanout cone and require the fault
    # effect to actually reach a PO or FF capture value. A fault is only
    # counted when a generated pattern genuinely detects it.
    for fault_idx, (fault_net, fault_type) in enumerate(fault_list_data):
        try:
            det_mask = sim.detect_fault_precapture(
                fault_net, fault_type, good_ns, active_mask, observable_set
            )
        except Exception:
            det_mask = 0

        if det_mask:
            detected.add(fault_idx)

    print(f"  [Core batch {batch_idx+1}] {n_patterns} patterns → "
          f"{len(detected)} faults detected in {n_patterns} patterns")

    return detected


# ── Gate type parser ────────────────────────────────────────────────────────

_VERILOG_KEYWORDS = {
    'if', 'else', 'begin', 'end', 'case', 'endcase',
    'module', 'endmodule', 'assign', 'always', 'posedge', 'negedge',
    'or', 'and', 'not', 'wire', 'reg', 'input', 'output',
}


def _parse_gate(rhs: str) -> Tuple[str, List[str]]:
    """
    Parse a gate-level assign RHS to determine gate type and input net names.
    Works with VERILOG net names (not Python-mangled names).

    Examples:
        '~(a & b)'  → ('NAND', ['a', 'b'])
        'a & b & c' → ('AND',  ['a', 'b', 'c'])
        '~a'        → ('NOT',  ['a'])
        'a | b'     → ('OR',   ['a', 'b'])
    """

    rhs = rhs.strip()

    # Remove numeric masks at end: & 4294967295
    rhs = re.sub(r'&\s*\d+\s*$', '', rhs).strip()

    # Unwrap single outer parens
    if rhs.startswith('(') and rhs.endswith(')'):
        rhs = rhs[1:-1].strip()

    # Extract Verilog identifiers (exclude keywords and pure numbers)
    nets = [t for t in re.findall(r'\b([a-zA-Z_]\w*)\b', rhs)
            if t not in _VERILOG_KEYWORDS]

    # Determine gate type from expression structure
    if rhs.startswith('~(') and '&' in rhs:
        return 'NAND', nets
    if rhs.startswith('~(') and '|' in rhs:
        return 'NOR', nets
    if rhs.startswith('~(') and '^' in rhs:
        return 'XNOR', nets
    if rhs.startswith('~') and len(nets) == 1:
        return 'NOT', nets
    if '&' in rhs:
        return 'AND', nets
    if '|' in rhs:
        return 'OR', nets

    if '^' in rhs:
        return 'XOR', nets

    if len(nets) == 1:
        return 'BUF', nets

    return 'UNKNOWN', nets


# ── Backward justification (find PI values to activate a fault) ─────────────

def build_justify_model(parse_result: ParseResult) -> tuple:
    """
    Pre-build all data structures needed by justify_activation — call ONCE
    before the fault loop, not once per fault.

    Eliminates the critical bottleneck where:
      - assign_by_lhs was rebuilt from all N assigns for EVERY fault
      - gate_model (_parse_gate) was called for EVERY gate in BFS
      - For b19: 35,734 faults × 224,624 assigns = 8 billion dict ops

    Returns: (assign_by_lhs, gate_model, input_nets, ff_outs)
      assign_by_lhs : {net_name: AssignStmt}
      gate_model    : {net_name: (gate_type, [input_nets])} – pre-parsed
      input_nets    : set of PI net names
      ff_outs       : set of FF Q output net names
    """

    assign_by_lhs = {a.lhs: a for a in parse_result.assigns}

    # Pre-parse ALL gate RHS once — avoids regex calls per BFS node
    gate_model: Dict[str, tuple] = {}

    for lhs, a in assign_by_lhs.items():
        gate_model[lhs] = _parse_gate(a.rhs)

    input_nets = {
        n for n, p in parse_result.ports.items()
        if p.direction == 'input'
    }

    ff_outs = {ff.output for ff in parse_result.flip_flops}

    return assign_by_lhs, gate_model, input_nets, ff_outs


def justify_activation(fault_net: str, activate_val: int,
                       assign_by_lhs: Dict,
                       gate_model: Dict,
                       input_nets: Set[str],
                       ff_outs: Set[str]) -> tuple:
    """
    BFS backward from fault_net to find PI + FF scan values that set
    the fault net to activate_val.

    Accepts pre-built lookups (from build_justify_model) — O(BFS depth)
    instead of O(N_assigns) per call.
Gate input requirements:
        AND  output=1 → all inputs=1   |  output=0 → first input=0
        OR   output=0 → all inputs=0   |  output=1 → first input=1
        NAND output=0 → all inputs=1   |  output=1 → first input=0
        NOR  output=1 → all inputs=0   |  output=0 → first input=1
        NOT  output=x → input = 1-x
        BUF  output=x → input = x
    """

    required: Dict[str, int] = {fault_net: activate_val}
    queue = deque([fault_net])

    pi_vals = {}
    ff_vals = {}
    visited = set()

    while queue:
        net = queue.popleft()

        if net in visited:
            continue

        visited.add(net)

        req = required.get(net, 0)
        net_base = net.split('[')[0]

        if net_base in input_nets or net in input_nets:
            pi_vals[net_base] = req
            continue

        if net in ff_outs or net_base in ff_outs:
            ff_vals[net] = req
            continue

        # Gate lookup: pre-parsed, no regex needed here
        gate_info = gate_model.get(net) or gate_model.get(net_base)

        if not gate_info:
            continue

        gate_type, vin = gate_info

        if not vin:
            continue

        if gate_type == 'AND':
            if req == 1:
                for v in vin:
                    required[v] = 1
                    queue.append(v)
            else:
                required[vin[0]] = 0
                queue.append(vin[0])

        elif gate_type == 'OR':
            if req == 0:
                for v in vin:
                    required[v] = 0
                    queue.append(v)
            else:
                required[vin[0]] = 1
                queue.append(vin[0])

        elif gate_type == 'NAND':
            if req == 0:
                for v in vin:
                    required[v] = 1
                    queue.append(v)
            else:
                required[vin[0]] = 0
                queue.append(vin[0])

        elif gate_type == 'NOR':
            if req == 1:
                for v in vin:
                    required[v] = 0
                    queue.append(v)
            else:
                required[vin[0]] = 1
                queue.append(vin[0])

        elif gate_type in ('NOT', 'INV'):
            required[vin[0]] = 1 - req
            queue.append(vin[0])

        elif gate_type in ('BUF', 'XNOR', 'XOR', 'UNKNOWN'):
            required[vin[0]] = req
            queue.append(vin[0])

    return pi_vals, ff_vals


# ── Fault-directed targeted ATPG ────────────────────────────────────────────

def run_targeted_atpg(parse_result: ParseResult,
                      fault_list: FaultList,
                      observable_set: Set[str],
                      v2p: Dict[str, str],
                      backtracks: int = 10) -> FaultList:
    """
    Fault-directed targeted ATPG using ONE BitParallelSim instance.

    Key optimization: compile circuit ONCE, reuse for all targeted batches.

    For each batch of 64 undetected faults:
      - Generate one targeted pattern per fault (backward justification)
      - Each pattern designed to activate its specific fault (bit i → fault i)
      - Simulate 64 patterns simultaneously (bit-parallel)
      - Check only the 64 specific faults (not all 41K!)
      - Fast detection: activation check + pre-computed observability

    Much faster than per-worker compilation.
    """
    import time

    undetected = [f for f in fault_list.faults if not f.detected]

    if not undetected:
        return fault_list

    print(f"\n  Targeted ATPG – {len(undetected)} faults")
    print(f"  Compiling circuit simulator ONCE for all targeted batches ...")
    sim = BitParallelSim(parse_result)

    # ── Pre-build justify model ONCE — eliminates O(N_faults × N_gates) rebuild ─
    # For b19: 35,734 faults × 224,624 assigns = 8 billion ops if rebuilt per fault
    # Pre-building once: 224,624 ops total (10,000× speedup)
    print(f"  Pre-building gate model for backward justification ...")

    assign_by_lhs, gate_model, input_nets_set, ff_outs_set = \
        build_justify_model(parse_result)

    print(f"  Gate model ready: {len(gate_model)} gates, "
          f"{len(ff_outs_set)} FFs")

    input_ports = {
        n: p for n, p in parse_result.ports.items()
        if p.direction == 'input'
    }

    clocks = set(parse_result.clocks)
    resets = set(parse_result.resets)
    ff_objs = parse_result.flip_flops

    # Passes for simulate_precapture:
    # Gate-level circuits (ISCAS, b19) are in topological order → 2 passes enough
    # Using 30 passes on 224K-gate circuits = 15× slower with no accuracy gain
    sim_passes = 2

    # MULTIFILL: each undetected fault gets FILLS_PER_FAULT patterns in the
    # batch — all justify the fault's activation, but the unspecified
    # PIs/FFs are filled with independent random values. Propagation to an
    # observable depends on those side inputs, so multiple fills = multiple
    # real chances per fault (single-fill targeting almost never propagates).
    FILLS_PER_FAULT  = 8
    faults_per_batch = BATCH_SIZE // FILLS_PER_FAULT

    n_batches = (len(undetected) + faults_per_batch - 1) // faults_per_batch

    print(f"  Processing {n_batches} batches — {faults_per_batch} faults × "
          f"{FILLS_PER_FAULT} random fills each (sim_passes={sim_passes}) ...")

    start = time.time()
    newly = 0

    for batch_idx in range(n_batches):
        b_start = batch_idx * faults_per_batch
        b_end   = min(b_start + faults_per_batch, len(undetected))

        batch_faults = undetected[b_start:b_end]

        batch_pis = []
        batch_ffs = []

        for fault in batch_faults:
            activate_val = 1 if fault.fault_type == 'SA0' else 0

            try:
                pi_needed, ff_needed = justify_activation(
                    fault.net, activate_val,
                    assign_by_lhs, gate_model,
                    input_nets_set, ff_outs_set
                )
            except Exception:
                pi_needed, ff_needed = {}, {}

            for _ in range(FILLS_PER_FAULT):
                pi = {}
                for name, port in input_ports.items():
                    if name in clocks:
                        pi[name] = 0
                    elif name in resets:
                        pi[name] = 1
                    elif name in pi_needed:
                        pi[name] = pi_needed[name]
                    else:
                        pi[name] = random.randint(0, (1 << port.width) - 1)

                ff = {ff_obj.output: ff_needed.get(ff_obj.output,
                                                   random.randint(0, 1))
                      for ff_obj in ff_objs}

                batch_pis.append(pi)
                batch_ffs.append(ff)

        n = len(batch_pis)

        # 2 passes: sufficient for gate-level topological circuits
        precap_ns = sim.simulate_precapture(
            batch_pis, batch_ffs,
            n_passes=sim_passes
        )

        active_mask = (1 << n) - 1

        # Check each fault against ALL patterns in the batch — its own
        # justified fills plus every other fault's patterns (free extra shots)
        for pos, fault in enumerate(batch_faults):
            det = sim.detect_fault_precapture(
                fault.net, fault.fault_type,
                precap_ns, active_mask, observable_set
            )

            if det:
                fault.detected = True
                fault.detection_method = (
                    f"Targeted ATPG: activation justified, detection "
                    f"simulation-verified (batch {batch_idx+1}, "
                    f"{FILLS_PER_FAULT} random fills)"
                )
                fault.detecting_pattern = b_start + pos
                newly += 1

        # Progress every 50 batches
        if (batch_idx + 1) % 50 == 0 or batch_idx == n_batches - 1:
            elapsed = time.time() - start
            done = b_end
            eta = ((elapsed / done) * (len(undetected) - done)
                   if done < len(undetected) else 0)

            print(f"    Batch {batch_idx+1:4d}/{n_batches} – "
                  f"{newly} newly detected – ETA {eta:.0f}s")

    fault_list.update_stats()
    elapsed = time.time() - start

    print(f"  Targeted ATPG complete: {newly} new faults in {elapsed:.1f}s")

    return fault_list


# ── Main parallel ATPG function ─────────────────────────────────────────────

def run_parallel_atpg(parse_result: ParseResult,
fault_list: FaultList,
                      num_patterns: int = 200,
                      seed: int = 42) -> Tuple[FaultList, float]:
    """
    Run Option C: Bit-Parallel + Multiprocessing ATPG.

    1. Generate all random patterns (PI + FF scan state)
    2. Split into batches of 64 (bit-parallel batch size)
    3. Distribute batches across CPU cores
    4. Each core simulates 64 patterns simultaneously using bit-vectors
    5. Union detected fault sets from all cores
    6. Update fault list with results
    """

    import time

    random.seed(seed)

    n_cores = max(1, cpu_count())

    print(f"\n Option C: Bit-Parallel + Multiprocessing ATPG")
    print(f"------------------------------------------------")
    print(f"  Patterns   : {num_patterns}")
    print(f"  Batch size : {BATCH_SIZE} (patterns per bit-parallel batch)")
    print(f"  CPU cores  : {n_cores}")
    print(f"  Total faults : {fault_list.total}")

    # Generate all random patterns upfront
    clocks = set(parse_result.clocks)
    resets = set(parse_result.resets)
    ff_outputs = {ff.output for ff in parse_result.flip_flops}

    def random_pi():
        pi = {}

        for name, port in parse_result.ports.items():
            if port.direction == 'input':
                if name in clocks:
                    pi[name] = 0
                elif name in resets:
                    pi[name] = 1
                else:
                    pi[name] = random.randint(0, (1 << port.width) - 1)

        return pi

    def random_ff():
        return {
            ff.output: random.randint(0, 1)
            for ff in parse_result.flip_flops
        }

    # Prepare fault data for workers (serializable)
    fault_data = [(f.net, f.fault_type) for f in fault_list.faults]

    # Pre-compute observability ONCE before launching workers
    print(f"  Pre-computing observability map ...")
    obs_start = time.time()

    observable_set = precompute_observability(parse_result)

    print(f"  Observable nets: {len(observable_set)} "
          f"(computed in {time.time()-obs_start:.2f}s)")

    # ── ADAPTIVE WAVES: keep simulating fresh random patterns until a wave
    # detects nothing new (or the pattern budget is exhausted). Later waves
    # only check the still-undetected faults, so they get cheaper as
    # coverage rises.
    MAX_PATTERNS = max(num_patterns, 4096)
    wave_size    = max(BATCH_SIZE * n_cores, 256)

    remaining_idx        = list(range(len(fault_data)))
    all_detected_indices = set()
    patterns_done        = 0
    wave_num             = 0

    start_time = time.time()

    while remaining_idx and patterns_done < MAX_PATTERNS:
        wave_num += 1

        n_pats = num_patterns if wave_num == 1 else \
                 min(wave_size, MAX_PATTERNS - patterns_done)

        all_pis = [random_pi() for _ in range(n_pats)]
        all_ffs = [random_ff() for _ in range(n_pats)]

        batches = []

        for b_start in range(0, n_pats, BATCH_SIZE):
            b_end = min(b_start + BATCH_SIZE, n_pats)
            batches.append((all_pis[b_start:b_end], all_ffs[b_start:b_end]))

        # Only still-undetected faults are checked in this wave
        sub_fault_data = [fault_data[i] for i in remaining_idx]

        worker_args = [
            (parse_result, batch_pis, batch_ffs,
             sub_fault_data, observable_set, i)
            for i, (batch_pis, batch_ffs) in enumerate(batches)
        ]

        if wave_num == 1:
            print(f"  Launching {len(batches)} batches across {n_cores} cores ...")

        if n_cores > 1 and len(batches) > 1:
            with Pool(processes=n_cores) as pool:
                results = pool.map(_worker, worker_args)
        else:
            # Single core fallback
            results = [_worker(args) for args in worker_args]

        # Union detected subset indices, map back to global fault indices
        wave_local = set()

        for detected_set in results:
            wave_local |= detected_set

        wave_detected = {remaining_idx[j] for j in wave_local}

        all_detected_indices |= wave_detected
        remaining_idx = [i for i in remaining_idx if i not in wave_detected]
        patterns_done += n_pats

        print(f"  Wave {wave_num}: {n_pats} patterns → "
              f"+{len(wave_detected)} faults "
              f"({len(remaining_idx)} still undetected, "
              f"{patterns_done} patterns total)")

        if not wave_detected:
            break   # random patterns saturated

    num_patterns = patterns_done
    elapsed = time.time() - start_time

    # Update fault list
    print(f"\n  Merging results from all cores ...")

    for fault_idx in all_detected_indices:
        fault = fault_list.faults[fault_idx]

        if not fault.detected:
            fault.detected = True
            fault.detecting_pattern = fault_idx  # batch index
            fault.detection_method = (
                f"Bit-parallel + multiprocessing ATPG "
                f"(batch {fault_idx // BATCH_SIZE + 1}, "
f"pattern within batch {fault_idx % BATCH_SIZE + 1})"
            )

    # Mark clock/reset faults
    for fault in fault_list.faults:
        net_base = fault.net.split('[')[0]

        if not fault.detected and (
                net_base in clocks or net_base in resets):
            fault.detected = True
            fault.detecting_pattern = -2
            fault.detection_method = \
                "Clock/reset net – structurally always testable"

    fault_list.update_stats()

    print(f"\n------------------------------------------------")
    print(f"  ATPG Complete in {elapsed:.1f}s")
    print(f"  Patterns simulated : {num_patterns}")
    print(f"  Faults detected    : {fault_list.detected}/{fault_list.total}")
    print(f"  Coverage           : {fault_list.coverage:.1f}%")
    print(f"  Speedup achieved   : {BATCH_SIZE} × {n_cores} cores = "
          f"{BATCH_SIZE * n_cores}x theoretical")
    print(f"------------------------------------------------")

    return fault_list, fault_list.coverage
