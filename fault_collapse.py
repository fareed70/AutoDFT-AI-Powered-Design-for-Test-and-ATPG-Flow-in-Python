"""
fault_collapse.py — Fault Collapsing

Reduces the fault list before ATPG using fault equivalence and fault dominance.

    Fault Equivalence  — two faults have IDENTICAL test sets; keep one representative.
    Fault Dominance    — T(A) ⊆ T(B): every test detecting A also detects B;
                         keep A (harder), drop B (automatically covered).

Gate rules derived from stuck-at fault theory:

    NOT  (z = ~a):
        z/SA0 ≡ a/SA1  ·  z/SA1 ≡ a/SA0
        → keep input faults, drop output faults

    BUF  (z = a):
        z/SA0 ≡ a/SA0  ·  z/SA1 ≡ a/SA1
        → keep input faults, drop output faults

    AND  (z = a & b & ...):
        {all-inputs/SA0, output/SA0} form one equivalence class
        → keep output/SA0, drop all input/SA0
        output/SA1 dominated by every input/SA1
        → keep input/SA1, drop output/SA1

    NAND (z = ~(a & b)):
        {all-inputs/SA0, output/SA1} form one equivalence class
        → keep output/SA1, drop all input/SA0
        output/SA0 dominated by every input/SA1
        → keep input/SA1, drop output/SA0

    OR   (z = a | b | ...):
        {all-inputs/SA1, output/SA1} form one equivalence class
        → keep output/SA1, drop all input/SA1
        output/SA0 dominated by every input/SA0
        → keep input/SA0, drop output/SA0

    NOR  (z = ~(a | b)):
        {all-inputs/SA1, output/SA0} form one equivalence class
        → keep output/SA0, drop all input/SA1
        output/SA1 dominated by every input/SA0
        → keep input/SA0, drop output/SA1

After collapsing ATPG targets the smaller set; when a representative is detected,
all its equivalents are automatically marked detected too. Final coverage is
always reported on the ORIGINAL (full) fault list.
"""

import re
import shutil
from dataclasses import dataclass, field
from typing import List, Dict, Set, Optional, Tuple

from fault_modeler import Fault, FaultList
from verilog_parser import ParseResult
# ── Data Structures ─────────────────────────────────────────────────────────

@dataclass
class CollapseRecord:
    kept: Fault
    dropped: List[Fault] = field(default_factory=list)
    rule: str = ''         # 'equivalence' | 'dominance'
    gate_type: str = ''    # 'NOT' | 'AND' | 'OR' | ...
    reason: str = ''


# ── Collapser ───────────────────────────────────────────────────────────────

class FaultCollapser:

    def __init__(self, fault_list: FaultList, parse_result: ParseResult):
        self.fault_list = fault_list
        self.pr = parse_result
        self.collapse_log: List[CollapseRecord] = []
        self._fault_map: Dict[Tuple[str, str], Fault] = {}

    def collapse(self) -> Tuple[FaultList, Dict]:
        """
        Returns:
            collapsed_fl — reduced FaultList (ATPG targets)
            equiv_map    — {(rep_net, rep_type): [(eq_net, eq_type), ...]}
        """

        for f in self.fault_list.faults:
            self._fault_map[(f.net, f.fault_type)] = f

        dropped: Set[Tuple[str, str]] = set()

        for gate in self._extract_gates():
            self._apply_rules(gate, dropped)

        kept = [
            f for f in self.fault_list.faults
            if (f.net, f.fault_type) not in dropped
        ]

        collapsed_fl = FaultList(faults=kept)
        collapsed_fl.update_stats()

        equiv_map: Dict[Tuple[str, str], List[Tuple[str, str]]] = {}

        for rec in self.collapse_log:
            key = (rec.kept.net, rec.kept.fault_type)

            equiv_map.setdefault(key, [])

            for d in rec.dropped:
                equiv_map[key].append((d.net, d.fault_type))

        return collapsed_fl, equiv_map


    # ── Gate extraction ────────────────────────────────────────────────────

    def _extract_gates(self) -> List[Dict]:

        gates = []

        for assign in self.pr.assigns:
            g = self._classify(assign.lhs.strip(), assign.rhs.strip())

            if g:
                gates.append(g)

        return gates

    def _classify(self, lhs: str, rhs: str) -> Optional[Dict]:
        # NOT or BUF: single operand (with or without leading ~ / !)
        m = re.match(r'^(~|!)\s*([\w\[\]]+)\s*$', rhs)

        if m:
            return {
                'type': 'NOT',
                'output': lhs,
                'inputs': [m.group(2)]
            }

        m = re.match(r'^([\w\[\]]+)\s*$', rhs)

        if m:
            return {
                'type': 'BUF',
                'output': lhs,
                'inputs': [m.group(1)]
            }

        # NAND / NOR: ~(a OP b OP ...)
        m = re.match(r'^[~!]\s*\(\s*(.+?)\s*\)\s*$', rhs)

        if m:
            inner = m.group(1).strip()

            if '&' in inner and '|' not in inner and '^' not in inner:
                parts = [p.strip() for p in inner.split('&')]

                if all(re.match(r'^[\w\[\]]+$', p) for p in parts) and len(parts) >= 2:
                    return {
                        'type': 'NAND',
                        'output': lhs,
                        'inputs': parts
                    }

            if '|' in inner and '&' not in inner and '^' not in inner:
                parts = [p.strip() for p in inner.split('|')]

                if all(re.match(r'^[\w\[\]]+$', p) for p in parts) and len(parts) >= 2:
                    return {
                        'type': 'NOR',
                        'output': lhs,
                        'inputs': parts
                    }

        # AND: a & b & c (no !, ~, ^, |)
        if '&' in rhs and '|' not in rhs and '^' not in rhs \
                and '~' not in rhs and '!' not in rhs:

            parts = [p.strip() for p in rhs.split('&')]

            if all(re.match(r'^[\w\[\]]+$', p) for p in parts) and len(parts) >= 2:
                return {
                    'type': 'AND',
                    'output': lhs,
                    'inputs': parts
                }

        # OR: a | b | c (no &, ^, ~, !)
        if '|' in rhs and '&' not in rhs and '^' not in rhs \
                and '~' not in rhs and '!' not in rhs:

            parts = [p.strip() for p in rhs.split('|')]

            if all(re.match(r'^[\w\[\]]+$', p) for p in parts) and len(parts) >= 2:
                return {
                    'type': 'OR',
                    'output': lhs,
                    'inputs': parts
                }

        # XOR — no collapsing (complex equivalences, skip)
        return None


    # ── Collapsing rules ───────────────────────────────────────────────────

    def _apply_rules(
        self,
        gate: dict,
        dropped: Set[Tuple[str, str]]
    ):
        gt = gate['type']
        out = gate['output']
        ins = gate['inputs']

        def get(net: str, t: str) -> Optional[Fault]:
            return self._fault_map.get((net, t))

        def _record(kept_f: Fault, drop_f: Fault, rule: str, reason: str):
            if not kept_f or not drop_f:
                return

            key_d = (drop_f.net, drop_f.fault_type)

            if key_d in dropped:
                return

            dropped.add(key_d)

            existing = next(
                (
                    r for r in self.collapse_log
                    if r.kept is kept_f and r.rule == rule
                ),
                None
            )

            if existing:
                existing.dropped.append(drop_f)

            else:
                self.collapse_log.append(
                    CollapseRecord(
                        kept=kept_f,
                        dropped=[drop_f],
                        rule=rule,
                        gate_type=gt,
                        reason=reason
                    )
                )

        def equiv(kept_f, drop_f, reason):
            _record(kept_f, drop_f, 'equivalence', reason)

        def dom(kept_f, drop_f, reason):
            _record(kept_f, drop_f, 'dominance', reason)

        if gt == 'NOT':

            a = ins[0]

            # z/SA0 ≡ a/SA1 → keep a/SA1, drop z/SA0
            equiv(
                get(a, 'SA1'),
                get(out, 'SA0'),
                f"NOT gate: {out}/SA0 ≡ {a}/SA1 — both require {a}=1 to activate; "
                f"NOT inverts value so observing {out}=0 (stuck) is same effect as "
                f"observing the input stuck-at-1; identical test set"
            )

            # z/SA1 ≡ a/SA0 → keep a/SA0, drop z/SA1
            equiv(
                get(a, 'SA0'),
                get(out, 'SA1'),
                f"NOT gate: {out}/SA1 ≡ {a}/SA0 — both require {a}=0 to activate; "
                f"complementary to the SA0 case above"
            )

        elif gt == 'BUF':

            a = ins[0]

            equiv(
                get(a, 'SA0'),
                get(out, 'SA0'),
                f"BUF gate: {out}/SA0 ≡ {a}/SA0 — buffer is a wire copy; "
                f"fault on output is indistinguishable from fault on input; "
                f"same test detects both"
            )

            equiv(
                get(a, 'SA1'),
                get(out, 'SA1'),
                f"BUF gate: {out}/SA1 ≡ {a}/SA1 — same argument for SA1"
            )

        elif gt == 'AND':

            # SA0: all inputs + output form one equivalence class
            # To detect input_i/SA0: need input_i=1 AND all others=1 → AND output=1
            # normally; fault makes input_i=0 → AND output=0.
            # That is IDENTICAL to the test for output/SA0
            # (all inputs=1, observe out=0).
            # Keep output/SA0 as representative, drop all input/SA0.

            out_sa0 = get(out, 'SA0')

            if out_sa0:
                for a in ins:
                    in_sa0 = get(a, 'SA0')

                    if in_sa0:
                        equiv(
                            out_sa0,
                            in_sa0,
                            f"AND gate: {a}/SA0 ≡ {out}/SA0\n"
                            f"            Detection test for {a}/SA0: set {a}=1, all other "
                            f"inputs=1 → AND output should be 1; fault makes {a}=0 → output=0\n"
                            f"            Detection test for {out}/SA0: set ALL inputs=1 → "
                            f"output should be 1; stuck-at-0 keeps output=0\n"
                            f"            Both faults require the SAME pattern and same observation "
                            f"point → equivalent; keep {out}/SA0 as single representative"
                        )

            # --- SA1: output/SA1 dominated by every input/SA1 ---
            # Test for input_i/SA1: set input_i=0, all others=1 → AND output=0 normally;
            # fault makes input_i=1 → all inputs=1 → AND output=1 (stuck fault effect detected).
            # This SAME pattern also detects output/SA1 (out should be 0 but stuck 1 → out=1).
            # T(input/SA1) ⊆ T(output/SA1); output/SA1 is the EASIER fault;
            # detecting any input/SA1 guarantees output/SA1 is detected → drop output/SA1.

            out_sa1 = get(out, 'SA1')

            if out_sa1:
                rep_sa1 = next((get(a, 'SA1') for a in ins if get(a, 'SA1')), None)

                if rep_sa1:
                    dom(
                        rep_sa1,
                        out_sa1,
                        f"AND gate: {rep_sa1.net}/SA1 DOMINATES {out}/SA1\n"
                        f"            Test for any input/SA1 (e.g. {rep_sa1.net}=0, others=1): "
                        f"AND output=0 normally; fault makes input=1 → output=1\n"
                        f"            This SAME pattern detects {out}/SA1 (output stuck-at-1 "
                        f"when it should be 0)\n"
                        f"            T(input/SA1) ⊆ T({out}/SA1) → {out}/SA1 is easier; "
                        f"drop it, any input/SA1 detection covers it automatically"
                    )

        elif gt == 'NAND':

            # NAND = ~AND. By duality:
            # SA0: all inputs/SA0 ≡ output/SA1

            out_sa1 = get(out, 'SA1')

            if out_sa1:
                for a in ins:
                    in_sa0 = get(a, 'SA0')

                    if in_sa0:
                        equiv(
                            out_sa1,
                            in_sa0,
                            f"NAND gate: {a}/SA0 ≡ {out}/SA1\n"
                            f"            Test: set all inputs=1 → NAND output=0 normally; "
                            f"fault on {a}/SA0 makes AND=0 → NAND=1 (same as {out}/SA1 effect)\n"
                            f"            Both observed as {out}=1 when expected 0 → equivalent"
                        )

            # SA1: output/SA0 dominated by every input/SA1
            # Test for input_i/SA1: set input_i=0, others=1 → NAND=1 normally;
            # fault makes input_i=1 → all=1 → NAND=0 (output/SA0 behavior detected).
            # Drop output/SA0.

            out_sa0 = get(out, 'SA0')

            if out_sa0:
                rep_sa1 = next((get(a, 'SA1') for a in ins if get(a, 'SA1')), None)

                if rep_sa1:
                    dom(
                        rep_sa1,
                        out_sa0,
                        f"NAND gate: {rep_sa1.net}/SA1 DOMINATES {out}/SA0\n"
                        f"            Test for {rep_sa1.net}/SA1: input=0, others=1 → NAND=1 normally; "
                        f"fault makes input=1 → AND=1 → NAND=0\n"
                        f"            This SAME pattern detects {out}/SA0 (output stuck-at-0 when=1)\n"
                        f"            Drop {out}/SA0; any input/SA1 detection covers it"
                    )

        elif gt == 'OR':

            # --- SA1: all inputs/SA1 + output/SA1 form one equivalence class ---
            # To detect input_i/SA1: need input_i=0 AND all others=0 → OR output=0 normally;
            # fault makes input_i=1 → output=1.
            # That is IDENTICAL to the test for output/SA1 (all inputs=0, observe out=1).
            # Keep output/SA1, drop all input/SA1.

            out_sa1 = get(out, 'SA1')

            if out_sa1:
                for a in ins:
                    in_sa1 = get(a, 'SA1')

                    if in_sa1:
                        equiv(
                            out_sa1,
                            in_sa1,
                            f"OR gate: {a}/SA1 ≡ {out}/SA1\n"
                            f"            Detection test for {a}/SA1: set {a}=0, all other "
                            f"inputs=0 → OR output should be 0; fault makes {a}=1 → output=1\n"
                            f"            Detection test for {out}/SA1: set ALL inputs=0 → "
                            f"output should be 0; stuck-at-1 keeps output=1\n"
                            f"            Both require the SAME pattern → equivalent; "
                            f"keep {out}/SA1 as representative"
                        )

            # --- SA0: output/SA0 dominated by every input/SA0 ---
            # Test for input_i/SA0: set input_i=1, others=0 → OR output=1 normally;
            # fault makes input_i=0 → all inputs=0 → output=0 (detected as output/SA0 too).
            # Drop output/SA0.

            out_sa0 = get(out, 'SA0')

            if out_sa0:
                rep_sa0 = next((get(a, 'SA0') for a in ins if get(a, 'SA0')), None)

                if rep_sa0:
                    dom(
                        rep_sa0,
                        out_sa0,
                        f"OR gate: {rep_sa0.net}/SA0 DOMINATES {out}/SA0\n"
                        f"            Test for any input/SA0 (e.g. {rep_sa0.net}=1, others=0): "
                        f"OR output=1 normally; fault makes input=0 → output=0\n"
                        f"            This SAME pattern detects {out}/SA0 (output stuck-at-0 "
                        f"when it should be 1)\n"
                        f"            T(input/SA0) ⊆ T({out}/SA0) → {out}/SA0 easier; "
                        f"drop it, any input/SA0 detection covers it automatically"
                    )

        elif gt == 'NOR':

            # NOR = ~OR. By duality:
            # --- SA1: all inputs/SA1 ≡ output/SA0 ---

            out_sa0 = get(out, 'SA0')

            if out_sa0:
                for a in ins:
                    in_sa1 = get(a, 'SA1')

                    if in_sa1:
                        equiv(
                            out_sa0,
                            in_sa1,
                            f"NOR gate: {a}/SA1 ≡ {out}/SA0\n"
f"            Test: all inputs=0 → NOR output=1 normally; "
                            f"fault on {a}/SA1 makes OR=1 → NOR=0 (same as {out}/SA0 effect)\n"
                            f"            Both observed as {out}=0 when expected 1 → equivalent"
                        )

            # --- SA0: output/SA1 dominated by every input/SA0 ---

            out_sa1 = get(out, 'SA1')

            if out_sa1:
                rep_sa0 = next((get(a, 'SA0') for a in ins if get(a, 'SA0')), None)

                if rep_sa0:
                    dom(
                        rep_sa0,
                        out_sa1,
                        f"NOR gate: {rep_sa0.net}/SA0 DOMINATES {out}/SA1\n"
                        f"            Test for {rep_sa0.net}/SA0: input=1, others=0 → NOR=0 normally; "
                        f"fault makes input=0 → OR=0 → NOR=1\n"
                        f"            This SAME pattern detects {out}/SA1 (output stuck-at-1 when=0)\n"
                        f"            Drop {out}/SA1; any input/SA0 detection covers it"
                    )


# ── Display ────────────────────────────────────────────────────────────────

def print_faults_tabular(fault_list: FaultList, title: str = "FAULT LIST"):
    """Print all faults in columns that fill the terminal width."""

    faults = fault_list.faults

    SEP = "=" * 65

    print(f"\n{SEP}")
    print(f"  {title}  ({len(faults)} faults)")
    print(SEP)

    if not faults:
        print("  (no faults)")
        print(SEP)
        return

    term_w = shutil.get_terminal_size((120, 40)).columns

    n = len(faults)
    max_idx = len(str(n))
    max_net = max(len(f.net) for f in faults)

    # Cell format: "# NNN [SAX] net_name"
    cell_w = 1 + max_idx + 1 + 5 + 1 + max_net
    col_gap = 3

    n_cols = max(1, (term_w - 4 + col_gap) // (cell_w + col_gap))
    n_cols = min(n_cols, 8)

    print(
        f"  [terminal {term_w}px → {n_cols} column(s), {cell_w} chars/cell]"
    )
    print()

    for i, f in enumerate(faults):
        cell = f"#{i+1:>{max_idx}} [{f.fault_type}] {f.net}"

        print(f"  {cell:<{cell_w}}", end='')

        if (i + 1) % n_cols == 0:
            print()

    if n % n_cols != 0:
        print()

    print(SEP)
def print_collapse_report(
    original_fl: FaultList,
    collapsed_fl: FaultList,
    collapse_log: List[CollapseRecord],
):

    n_orig = original_fl.total
    n_coll = collapsed_fl.total
    n_drop = n_orig - n_coll
    pct = n_drop / n_orig * 100 if n_orig > 0 else 0

    n_equiv = sum(1 for r in collapse_log if r.rule == 'equivalence')
    n_dom = sum(1 for r in collapse_log if r.rule == 'dominance')

    SEP = '=' * 65

    print(f"\n{SEP}")
    print(f"  FAULT COLLAPSING SUMMARY")
    print(SEP)

    print(f"  Original fault list  : {n_orig} faults")
    print(f"  After collapsing     : {n_coll} faults  ({pct:.1f}% reduction)")
    print(f"  Faults eliminated    : {n_drop}")
    print(f"  Equivalence rules    : {n_equiv} groups applied")
    print(f"  Dominance rules      : {n_dom} groups applied")

    print()
    print(f"  How this works:")
    print(f"    ATPG targets the collapsed set ({n_coll} faults).")
    print(f"    When a representative is detected, ALL its equivalents")
    print(f"    are automatically marked detected in the original list.")
    print(f"    Final coverage = detected / {n_orig} (original fault list).")
    print(SEP)

    # Collapsed list tabular
    print_faults_tabular(
        collapsed_fl,
        "COLLAPSED FAULT LIST (ATPG targets)"
    )

    # Detailed collapse log
    print(f"\n{SEP}")
    print(f"  DETAILED COLLAPSE DECISIONS ({len(collapse_log)} groups)")
    print(SEP)

    for i, rec in enumerate(collapse_log, 1):

        tag = "EQUIVALENCE" if rec.rule == 'equivalence' else "DOMINANCE"
        n_d = len(rec.dropped)

        print(f"\n  ── Group {i}: [{tag}] [{rec.gate_type}] ─────────────")
        print(
            f"      KEEP  ▶  {rec.kept.net}/{rec.kept.fault_type}  (representative)"
        )

        for d in rec.dropped:
            print(f"      DROP  ✕  {d.net}/{d.fault_type}")

        # Indent the reason lines
        for line in rec.reason.split('\n'):
            print(f"        Reason: {line}")

        print()

    print(SEP)


# ── Entry points ────────────────────────────────────────────────────────────

def run_fault_collapsing(
    fault_list: FaultList,
    parse_result: ParseResult,
) -> Tuple[FaultList, FaultList, List[CollapseRecord], Dict]:
    """
    Print all faults, apply collapsing, print results.

    Returns:
        original_fl   — the original FaultList (unmodified)
        collapsed_fl  — reduced FaultList for ATPG
        collapse_log  — list of CollapseRecord
        equiv_map     — {(rep_net, rep_type): [(eq_net, eq_type), ...]}
    """

    print_faults_tabular(
        fault_list,
        "COMPLETE FAULT LIST — before collapsing"
    )

    collapser = FaultCollapser(fault_list, parse_result)

    collapsed_fl, equiv_map = collapser.collapse()
    collapse_log = collapser.collapse_log

    print_collapse_report(
        fault_list,
        collapsed_fl,
        collapse_log
    )

    return fault_list, collapsed_fl, collapse_log, equiv_map


def propagate_collapsed_detections(
    original_fl: FaultList,
    collapsed_fl: FaultList,
    equiv_map: Dict[Tuple[str, str], List[Tuple[str, str]]],
):
    """
    After ATPG runs on collapsed_fl, propagate detections back to original_fl.

    Uses BFS for TRANSITIVE propagation — handles multi-level collapse chains
    like A→B→C where B was itself dropped as an intermediate representative.
    Without BFS, only direct equivalents (one level) get propagated; C is missed.

    Example chain:
        Gate1 NAND: input_a/SA0 collapses into out1/SA1
        Gate2 BUF:  out1/SA0 collapses into out2/SA0

        equiv_map[(out1,SA1)] = [(input_a,SA0)]
        equiv_map[(out2,SA0)] = [(out1,SA0)]      # out1 is DROPPED

        Without BFS: detecting out2/SA0 propagates to out1/SA0 but NOT input_a/SA0.
        With BFS:    detecting out2/SA0 → out1/SA0 → input_a/SA0 (all marked detected).
    """

    fault_lookup = {
        (f.net, f.fault_type): f
        for f in original_fl.faults
    }

    for rep_f in collapsed_fl.faults:

        if not rep_f.detected:
            continue

        # BFS from this representative — propagate transitively through all levels
        queue = [(rep_f.net, rep_f.fault_type)]
        visited = {(rep_f.net, rep_f.fault_type)}

        while queue:

            net, ftype = queue.pop(0)

            for (eq_net, eq_type) in equiv_map.get((net, ftype), []):

                if (eq_net, eq_type) in visited:
                    continue

                visited.add((eq_net, eq_type))

                eq_f = fault_lookup.get((eq_net, eq_type))

                if eq_f and not eq_f.detected:
                    eq_f.detected = True
                    eq_f.detecting_pattern = rep_f.detecting_pattern

                    eq_f.detection_method = (
                        f"Fault collapse: equivalent to "
                        f"{rep_f.net}/{rep_f.fault_type} "
                        f"[{rep_f.detection_method}]"
                    )

                # Continue BFS — this equivalent may itself have been a dropped
                # intermediate with its own equivalents in the chain
                queue.append((eq_net, eq_type))

    original_fl.update_stats()
