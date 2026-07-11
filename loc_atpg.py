"""
loc_atpg.py — LOC (Launch on Capture) ATPG for Transition Faults

Transition Fault Model:
    STR (Slow-to-Rise): net transitions 0→1 too slowly — misses capture edge
    STF (Slow-to-Fall): net transitions 1→0 too slowly — misses capture edge

LOC Two-Cycle Test Method:

    CYCLE 1 — Initialization + Launch

        1. Scan in V1 pattern (sets fault net to initialization
           value: 0 for STR, 1 for STF)
        2. Apply PI values
        3. Evaluate combinational logic (pre-launch state)
        4. Functional clock fires → FFs capture outputs
           ↑ THIS IS THE LAUNCH — transition begins on fault net

    CYCLE 2 — Capture

        5. From V1 captured FF state, evaluate combinational
        6. Good circuit: fault net completed transition ✓
           Faulty circuit: fault net still at old value ✗
        7. Compare at observable (scan FF or PO)
           good_V2 ≠ faulty_V2 → DETECTED

V1 Pattern Generation:
STR: backward justify to find PI + FF states that make fault net = 0
STF: backward justify to find PI + FF states that make fault net = 1
Same backward justification as D-Algorithm Step 3.

Detection Condition:
STR: V1[fault_net]=0 AND V2_good[fault_net]=1 AND observable differs
STF: V1[fault_net]=1 AND V2_good[fault_net]=0 AND observable differs
"""

import re
import time
import random
from collections import defaultdict, deque
from typing import Dict, List, Optional, Set, Tuple

from verilog_parser import ParseResult
from fault_modeler import FaultList, Fault
from d_algorithm import Circuit, justify, _gate_input_reqs
from parallel_sim import BitParallelSim, precompute_observability, MASK64, BATCH_SIZE
# ── Transition Fault List Generation ──────────────────────────────────────────

def generate_transition_faults(parse_result: ParseResult) -> FaultList:
    """
    Generate STR + STF transition faults for every net in the design.
    One STR + one STF per net = same count as stuck-at (SA0 + SA1).
    """

    from fault_modeler import FaultModeler

    modeler = FaultModeler(parse_result)
    nets    = modeler._collect_all_nets()

    fault_list = FaultList()

    for net in sorted(nets):
        fault_list.faults.append(Fault(net=net, fault_type='STR'))
        fault_list.faults.append(Fault(net=net, fault_type='STF'))

    fault_list.update_stats()
    return fault_list


# ── LOC Simulation ────────────────────────────────────────────────────────────

def simulate_loc(sim: BitParallelSim,
                 batch_pis: List[Dict],
                 batch_ffs: List[Dict],
                 n: int) -> Tuple[Dict, Dict]:
    """
    LOC Two-Cycle Simulation.

    Cycle 1 — Initialization + Launch:
        Load V1 scan state (batch_ffs) + PIs.
        Evaluate combinational → pre-launch state (V1_comb).
        Apply functional clock → FFs capture V1_comb → V1 captured FF state.
        ← THIS IS THE LAUNCH. Transitions begin on nets whose values changed.

    Cycle 2 — Capture:
        From V1 captured FF state, evaluate combinational again → V2_comb.
        This is what gets compared for fault detection.

    Returns:
        v1_comb : dict — combinational state BEFORE the launch clock
                  (used to check initialization value of fault net)
        v2_comb : dict — combinational state AFTER the launch clock
                  (used to check if transition completed in good circuit)
    """
    # Assigns are topologically ordered (BitParallelSim._build), so ONE pass
    # converges the combinational logic exactly; the second pass is a guard
    # for any combinational loops.
    n_passes = 2
# ── Cycle 1a: Load V1 scan state + PIs, evaluate combinational ───────────
    ns = sim._reset_ns()
    sim._load_ff_batch(ns, batch_ffs, n)
    sim._set_inputs_batch(ns, batch_pis, n)

    for _ in range(n_passes):
        sim._eval_assigns_bp(ns)

    v1_comb = dict(ns)           # pre-launch combinational state

    # ── Cycle 1b: Launch — apply functional clock ────────────────────────────
    # FFs capture the combinational values → V1 captured FF state
    sim._eval_ffs_bp(ns)         # ← LAUNCH: clock fires here

    # ── Cycle 2: Capture — evaluate combinational from V1 FF state ───────────
    for _ in range(n_passes):
        sim._eval_assigns_bp(ns)

    v2_comb = dict(ns)           # post-launch combinational state

    return v1_comb, v2_comb


def detect_transition_fault(sim: BitParallelSim,
                            fault_net:      str,
                            fault_type:     str,
                            v1_comb:        Dict,
                            v2_comb:        Dict,
                            active_mask:    int,
                            observable_set: Set[str]) -> int:
    """
    Check if a transition fault is detected in the two-cycle LOC simulation.

    STR (Slow-to-Rise):
        Need V1[fault_net]=0 (initialized) AND V2[fault_net]=1 (transition done).
        Fault makes V2[fault_net]=0 (stayed slow) → observable sees difference.

    STF (Slow-to-Fall):
        Need V1[fault_net]=1 AND V2[fault_net]=0.
        Fault makes V2[fault_net]=1 → observable sees difference.

    Returns: bitmask of patterns where fault is detected (0 = not detected).
    """

    pn = sim.v2p.get(fault_net)

    if not pn:
        return 0

    v1_val = v1_comb.get(pn, 0)
    v2_val = v2_comb.get(pn, 0)

    if fault_type == 'STR':
# Initialization: V1 must be 0 (so 0→1 transition can occur)
        initialized = (~v1_val) & active_mask      # patterns where V1=0

        # Transition: V2 must be 1 (good circuit completed transition)
        transitioned = v2_val & active_mask        # patterns where V2=1

        # Detectable: fault net changed 0→1; faulty stuck at 0 → diff
        detectable = initialized & transitioned

    else:  # STF
        # Initialization: V1 must be 1
        initialized = v1_val & active_mask         # patterns where V1=1

        # Transition: V2 must be 0
        transitioned = (~v2_val) & active_mask     # patterns where V2=0

        detectable = initialized & transitioned

    if not detectable:
        return 0

    # TRUE propagation check in Cycle 2: the faulty circuit holds the OLD
    # value (init_val) at the fault net while the good circuit shows new_val.
    # Inject that stuck value into the V2 state and require the difference
    # to actually reach a PO or FF capture value (event-driven fault
    # simulation — same engine as stuck-at ATPG).
    #   STR faulty V2 = 0 while good V2 = 1  → behaves as SA0 in cycle 2
    #   STF faulty V2 = 1 while good V2 = 0  → behaves as SA1 in cycle 2
    stuck = 'SA0' if fault_type == 'STR' else 'SA1'

    try:
        return sim.detect_fault_precapture(
            fault_net, stuck, v2_comb, detectable, observable_set
        )
    except Exception:
        return 0


# ── V1 Pattern Generation (Targeted) ──────────────────────────────────────────

def generate_v1_pattern(fault: Fault,
                        circuit: Circuit,
                        parse_result: ParseResult) -> Optional[Tuple[Dict, Dict]]:
    """
    Generate V1 (initialization) pattern for a specific transition fault.

    STR: backward justify to find PI + FF values that make fault net = 0
    STF: backward justify to find PI + FF values that make fault net = 1

    Uses the same backward justification as D-Algorithm Step 3.
    Returns (pi_vals, ff_vals) or None if justification fails.
    """

    init_val = 0 if fault.fault_type == 'STR' else 1
    required = {fault.net: init_val}

    # Also require the driving gate's inputs to produce init_val
    net_base = fault.net.split('[')[0]
    gate_info = circuit.gates.get(fault.net) or circuit.gates.get(net_base)

    if gate_info:
        gtype, inputs = gate_info
        input_reqs = _gate_input_reqs(gtype, inputs, init_val)

        if input_reqs:
            required.update(input_reqs)

    return justify(required, circuit)


# ── Detailed Pattern Printer ──────────────────────────────────────────────────

def print_detected_fault_compact(fault: Fault, pattern_num: int,
                                 phase: str, v1_val: int, v2_val: int):
    """
    One-line pattern summary for large circuits.
    Printed for every detected fault regardless of circuit size.
    """
    init_val = 0 if fault.fault_type == 'STR' else 1
    new_val  = 1 if fault.fault_type == 'STR' else 0

    print(f"[{fault.fault_type}] {fault.net:<30} "
          f"Pat#{pattern_num:<6} "
          f"V1={v1_val}{'✓' if v1_val == init_val else '✗'}  "
          f"V2_good={v2_val}{'✓' if v2_val == new_val else '✗'}  "
          f"V2_faulty={init_val}✗  "
          f"→ {init_val}->{new_val} DETECTED")


def print_detected_fault_detail(fault:         Fault,
                                pattern_num:   int,
                                phase:         str,
                                pi_vals:       Dict,
                                ff_vals:       Dict,
                                v1_fault_val:  int,
                                v2_fault_val:  int,
                                parse_result:  ParseResult):
    """
    Print full detail for every detected transition fault:
      - Exact V1 pattern (PI values + FF scan states)
      - Cycle 1: pre-launch state, launch event
      - Cycle 2: good circuit vs faulty circuit capture values
      - Observable difference confirmation
    """
    SEP  = '=' * 62
    sep  = '-' * 62

    init_val = 0 if fault.fault_type == 'STR' else 1
    new_val  = 1 if fault.fault_type == 'STR' else 0
    ttype    = "0→1 Slow-to-Rise" if fault.fault_type == 'STR' else "1→0 Slow-to-Fall"

    print(f"\n{SEP}")
    print(f"  DETECTED [{fault.fault_type}] {fault.net}   ({ttype})")
    print(f"  Phase: {phase} — Pattern #{pattern_num}")
    print(f"  {SEP}")

    # ── V1 Pattern ────────────────────────────────────────────────────────────

    print(f"\n  ── V1 PATTERN  (loaded via scan chain before test) ──")

    print(f"\n    Primary Inputs:")
    for name, port in parse_result.ports.items():
        if port.direction == 'input':
            val = pi_vals.get(name, 0)
            tag = '← clock' if name in parse_result.clocks else \
                  '← reset' if name in parse_result.resets else ''
            print(f"      {name:<20} : {val}   {tag}")

    print(f"\n    FF Scan States (loaded via scan chain):")
    for ff in parse_result.flip_flops:
        val = ff_vals.get(ff.output, 0)
        tag = f"← fault net init={init_val} ✓" \
              if ff.output == fault.net else ''
        print(f"      {ff.output:<25} : {val}   {tag}")

    # ── Cycle 1: Launch ───────────────────────────────────────────────────────
    print(f"\n  ── CYCLE 1 — LAUNCH ──")
    print(f"      1. Load V1 scan state into FFs")
    print(f"      2. Apply PI values")
    print(f"      3. Evaluate combinational logic (pre-launch state):")
    print(f"           {fault.net} = {v1_fault_val}   "
          f"{'← init correct ✓' if v1_fault_val == init_val else '← init wrong ✗'}")
    print(f"      4. Functional clock fires")
    print(f"           FFs capture combinational values  ← LAUNCH")
    print(f"           Transition begins:")
    print(f"           {fault.net} starts {init_val}->{new_val}")

    # ── Cycle 2: Capture ──────────────────────────────────────────────────────
    print(f"\n  ── CYCLE 2 — CAPTURE ──")
    print(f"      Evaluate combinational from V1 captured FF state:")
    print(f"           Good circuit : {fault.net} = {v2_fault_val} "
          f"← transition {init_val}->{new_val}")
    print(f"           {'completed ✓' if v2_fault_val == new_val else 'NOT completed'}")
    print(f"           Faulty circuit : {fault.net} = {init_val} "
          f"← slow transition, stayed at {init_val} ✗")

    # ── Detection ─────────────────────────────────────────────────────────────
    print(f"\n  ── DETECTION ──")
    print(f"      good_V2[{fault.net}] = {v2_fault_val}  ≠  "
          f"faulty_V2[{fault.net}] = {init_val}")
    print(f"      Observable difference confirmed at scan FF or PO")
    print(f"      → DETECTED ✓")
    print(f"  {sep}")


# ── Random LOC ATPG ───────────────────────────────────────────────────────────
def run_random_loc(sim: BitParallelSim,
                   fault_list: FaultList,
                   observable_set: Set[str],
                   parse_result: ParseResult,
                   num_patterns: int,
                   seed: int,
                   verbose: bool = True) -> Tuple[FaultList, float]:
    """
    Phase 1 Random LOC: generate random V1 patterns, run two-cycle simulation,
    check all transition faults simultaneously (bit-parallel).

    For every detected fault, prints the exact V1 pattern (PI values +
    FF scan states), Cycle 1 launch details, and Cycle 2 capture comparison.
    """
    import time
    random.seed(seed)
    start = time.time()

    clocks = set(parse_result.clocks)
    resets = set(parse_result.resets)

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
        return {ff.output: random.randint(0, 1) for ff in parse_result.flip_flops}

    fault_data = [(f.net, f.fault_type) for f in fault_list.faults]

    # detecting_info: fault_idx → (pattern_num, pi_dict, ff_dict,
    #                              v1_fault_val, v2_fault_val)
    detecting_info: Dict[int, tuple] = {}

    # ── ADAPTIVE WAVES: keep simulating fresh random pattern pairs until a
    # wave detects nothing new (or the budget is exhausted)
    MAX_PATTERNS  = max(num_patterns, 4096)
    WAVE_SIZE     = 256
    patterns_done = 0
    wave_num      = 0

    while patterns_done < MAX_PATTERNS:
        wave_num += 1

        n_pats = num_patterns if wave_num == 1 else \
                 min(WAVE_SIZE, MAX_PATTERNS - patterns_done)

        all_pis = [random_pi() for _ in range(n_pats)]
        all_ffs = [random_ff() for _ in range(n_pats)]

        wave_new = 0

        # ── Process batches ──────────────────────────────────────────────────
        for batch_start in range(0, n_pats, BATCH_SIZE):
            batch_end   = min(batch_start + BATCH_SIZE, n_pats)
            n           = batch_end - batch_start
            active_mask = (1 << n) - 1
            batch_pis = all_pis[batch_start:batch_end]
            batch_ffs = all_ffs[batch_start:batch_end]

            v1_comb, v2_comb = simulate_loc(sim, batch_pis, batch_ffs, n)

            for idx, (fault_net, fault_type) in enumerate(fault_data):
                if idx in detecting_info:
                    continue

                det = detect_transition_fault(
                    sim, fault_net, fault_type,
                    v1_comb, v2_comb, active_mask, observable_set
                )

                if not det:
                    continue

                wave_new += 1

                # Find the first pattern bit that detected this fault
                bit_pos = (det & -det).bit_length() - 1
                pat_num = patterns_done + batch_start + bit_pos + 1   # 1-indexed

                # Extract scalar values from bit-parallel namespace at bit_pos
                pn = sim.v2p.get(fault_net)

                v1_val = (v1_comb.get(pn, 0) >> bit_pos) & 1 if pn else 0
                v2_val = (v2_comb.get(pn, 0) >> bit_pos) & 1 if pn else 0

                # Extract scalar PI and FF values for this specific pattern
                pi_scalar = {name: batch_pis[bit_pos].get(name, 0)
                             for name, port in parse_result.ports.items()
                             if port.direction == 'input'}

                ff_scalar = {ff.output: batch_ffs[bit_pos].get(ff.output, 0)
                             for ff in parse_result.flip_flops}

                detecting_info[idx] = (pat_num, pi_scalar, ff_scalar,
                                       v1_val, v2_val)

        patterns_done += n_pats

        print(f"  LOC wave {wave_num}: {n_pats} pattern pairs → "
              f"+{wave_new} faults ({patterns_done} pairs total)")

        if not wave_new:
            break   # random pattern pairs saturated

    # ── Mark detected and print detail ────────────────────────────────────────
    for idx, info in detecting_info.items():
        f = fault_list.faults[idx]

        if f.detected:
            continue

        pat_num, pi_sc, ff_sc, v1_val, v2_val = info

        f.detected = True
        f.detecting_pattern = pat_num

        f.detection_method = (
            f"LOC Random Pattern #{pat_num}: "
            f"V1 set {f.net}={0 if f.fault_type=='STR' else 1}, "
            f"V2 saw {f.net}={1 if f.fault_type=='STR' else 0} "
            f"→ {1 if f.fault_type=='STR' else 0} transition"
        )

        if verbose:
            # Full detail for small circuits
            print_detected_fault_detail(
                f, pat_num, "LOC Random",
                pi_sc, ff_sc, v1_val, v2_val, parse_result
            )
        else:
            # Compact one-line for large circuits — every detected fault shown
            print_detected_fault_compact(
                f, pat_num, "LOC Random",
                v1_val, v2_val
            )

    fault_list.update_stats()
    elapsed = time.time() - start
    return fault_list, elapsed


# ── Main LOC ATPG ─────────────────────────────────────────────────────────────

def run_loc_atpg(parse_result: ParseResult,
                 num_patterns: int = 500,
                 seed:         int = 42) -> FaultList:
    """
    Full LOC (Launch on Capture) ATPG for Transition Faults.

        TRANSITION FAULT MODEL
        STR = Slow-to-Rise: net too slow on 0→1 transition
        STF = Slow-to-Fall: net too slow on 1→0 transition

        LOC TEST FLOW
        Step 1 — Identify initialization condition
                 STR: need fault net = 0 before launch
                 STF: need fault net = 1 before launch

        Step 2 — Generate V1 pattern
                 Find PI + FF scan states that set fault net
                 to initialization value (backward justification)

        Step 3 — Launch (Cycle 1)
                 Load V1 via scan chain
                 Apply PIs
                 Functional clock fires → FFs capture
                 ← Transition BEGINS on fault net

        Step 4 — Capture (Cycle 2)
                 Evaluate combinational from V1 captured FF state
                 Good circuit:   transition COMPLETED ✓
                 Faulty circuit: transition MISSED   ✗
Step 5 — Compare at observable
                          good_V2 ≠ faulty_V2 → DETECTED
    """
    SEP = '=' * 65
    sep = '-' * 65

    print(f"\n{SEP}")
    print(f"  TRANSITION FAULT MODEL — LOC (Launch on Capture) ATPG")
    print(SEP)
    print(f"  Fault model : STR (Slow-to-Rise) | STF (Slow-to-Fall)")
    print(f"  Test method : Two-cycle LOC")
    print(f"                Cycle 1 — Initialize + Launch (functional clock)")
    print(f"                Cycle 2 — Capture (evaluate from launched state)")
    print(f"  Detection   : V1[net]=init_val AND V2_good[net]=new_val")
    print(f"                Faulty circuit keeps old value → observable differs")
    print(SEP)

    # ── Generate transition fault list ───────────────────────────────────────
    print(f"\n  Generating transition fault list ...")
    trans_fault_list = generate_transition_faults(parse_result)
    print(f"  STR faults : {trans_fault_list.total // 2}")
    print(f"  STF faults : {trans_fault_list.total // 2}")
    print(f"  Total      : {trans_fault_list.total} transition faults")

    # ── Build circuit model and simulator ────────────────────────────────────
    circuit = Circuit(parse_result)

    print(f"\n  Compiling circuit simulator (once for all LOC patterns) ...")
    sim     = BitParallelSim(parse_result)
    obs_set = precompute_observability(parse_result)
    print(f"  Observable nets : {len(obs_set)}")

    # ========================================================================
    # PHASE 1: Random LOC ATPG
    # ========================================================================

    print(f"\n  {sep}")
    print(f"  PHASE 1 — Random LOC ATPG ({num_patterns} two-cycle pattern pairs)")
    print(f"  {sep}")
    print(f"  Each pattern pair: (V1 random, V2 = after one functional clock)")
    print(f"  64 pairs simulated simultaneously per batch (bit-parallel)")
    print()

    verbose = trans_fault_list.total <= 200

    if not verbose:
        print(f"  {'-'*62}")
        print(f"  Pattern details — format:")
        print(f"  [STR/STF] net  Pat#N  V1=x✓  V2_good=x✓  V2_faulty=x✗  → transition")
        print(f"  {'-'*62}")

    trans_fault_list, elapsed_r = run_random_loc(
        sim, trans_fault_list, obs_set, parse_result, num_patterns, seed,
        verbose=verbose
    )

    random_cov = trans_fault_list.coverage

    print(f"  Phase 1 complete in {elapsed_r:.1f}s")
    print(f"  Detected : {trans_fault_list.detected} / {trans_fault_list.total}")
    print(f"  Coverage : {random_cov:.1f}%")

    # ========================================================================
    # PHASE 2: Targeted LOC ATPG (D-Algorithm based V1 generation)
    # ========================================================================

    undetected = trans_fault_list.get_undetected()

    print(f"\n  {sep}")
    print(f"  PHASE 2 — Targeted LOC ATPG ({len(undetected)} undetected faults)")
    print(f"  {sep}")
    print(f"  For each undetected fault: backward justify V1 pattern,")
    print(f"  then run two-cycle LOC simulation to verify detection.")
    print()

    verbose = len(undetected) <= 200

    start_t = time.time()
    newly   = 0
    no_v1   = 0
    not_ver = 0

    clocks_set = set(parse_result.clocks)
    resets_set = set(parse_result.resets)

    # ── Steps 1+2 for ALL faults: justify V1 patterns, collect for batching ──
    pending = []   # (fault, pi_complete, ff_complete)

    for fault in undetected:

        init_val = 0 if fault.fault_type == 'STR' else 1
        new_val  = 1 if fault.fault_type == 'STR' else 0
        ttype_str = "0→1 (Slow-to-Rise)" if fault.fault_type == 'STR' else "1→0 (Slow-to-Fall)"

        if verbose:
            print(f"\n  Fault [{fault.fault_type}] {fault.net}  ({ttype_str})")

        # ── Step 1: Identify initialization condition ────────────────────────
        if verbose:
            print(f"    Step 1 — Init condition : need {fault.net} = {init_val} "
                  f"before launch so {init_val}->{new_val} transition occurs")

        # ── Step 2: Generate V1 pattern via backward justification ───────────
        v1_result = generate_v1_pattern(fault, circuit, parse_result)

        if v1_result is None:
            if verbose:
                print(f"    Step 2 — V1 pattern      : FAILED — cannot justify "
                      f"{fault.net}={init_val}")

            fault.redundant_reason = (
                f"LOC: Cannot justify initialization value "
                f"{fault.net}={init_val} for {fault.fault_type}"
            )

            no_v1 += 1
            continue

        pi_vals, ff_vals = v1_result

        if verbose:
            print(f"    Step 2 — V1 pattern      : {len(ff_vals)} FF scan states "
                  f"| PIs={pi_vals}")
            print(f"                 Scan in: set {fault.net}={init_val} "
                  f"via scan chain + justification")

        pending.append((fault, pi_vals, ff_vals))

    # ── Steps 3-5: two-cycle LOC simulation — MULTIFILL batching ─────────────
    # Each fault gets FILLS_PER_FAULT patterns in the batch: all justify the
    # fault's V1 initialization, but unspecified PIs/FFs get independent
    # random values. Whether the launch produces a transition AND whether
    # the difference propagates depends on those side values, so multiple
    # fills = multiple real chances per fault. Each fault is then checked
    # against ALL patterns in its batch (other faults' fills included).
    FILLS_PER_FAULT  = 8
    faults_per_chunk = BATCH_SIZE // FILLS_PER_FAULT

    for chunk_start in range(0, len(pending), faults_per_chunk):
        chunk = pending[chunk_start:chunk_start + faults_per_chunk]

        batch_pis = []
        batch_ffs = []

        for fault, pi_vals, ff_vals in chunk:
            for _ in range(FILLS_PER_FAULT):
                pi_complete = {}

                for name, port in parse_result.ports.items():
                    if port.direction != 'input':
                        continue

                    if name in clocks_set:
                        pi_complete[name] = 0
                    elif name in resets_set:
                        pi_complete[name] = 1
                    elif name in pi_vals:
                        pi_complete[name] = pi_vals[name]
                    else:
                        pi_complete[name] = random.randint(
                            0, (1 << port.width) - 1)

                ff_complete = {
                    ff.output: ff_vals.get(ff.output, random.randint(0, 1))
                    for ff in parse_result.flip_flops
                }

                batch_pis.append(pi_complete)
                batch_ffs.append(ff_complete)

        n           = len(batch_pis)
        chunk_mask  = (1 << n) - 1

        v1_comb, v2_comb = simulate_loc(sim, batch_pis, batch_ffs, n)

        for pos, (fault, pi_vals, ff_vals) in enumerate(chunk):

            init_val = 0 if fault.fault_type == 'STR' else 1
            new_val  = 1 if fault.fault_type == 'STR' else 0

            bit = pos * FILLS_PER_FAULT   # first dedicated fill bit

            pn = sim.v2p.get(fault.net)

            v1_val = (v1_comb.get(pn, 0) >> bit) & 1
            v2_val = (v2_comb.get(pn, 0) >> bit) & 1

            if verbose:
                print(f"\n  Fault [{fault.fault_type}] {fault.net}")
                print(f"    Step 3 — Launch (Cycle 1):")
                print(f"                 Load V1 via scan chain → apply PIs")
                print(f"                 Evaluate combinational (pre-launch state)")
                print(f"                 Functional clock fires → FFs capture → LAUNCH")
                print(f"                 Before launch: {fault.net} = {v1_val} "
                      f"{'✓ (correct init)' if v1_val == init_val else '✗ (wrong init)'}")
                print(f"    Step 4 — Capture (Cycle 2):")
                print(f"                 Evaluate combinational from V1 captured FF state")
                print(f"                 Good circuit : {fault.net} = {v2_val} "
                      f"{'← transition completed ✓' if v2_val == new_val else '← transition NOT completed'}")
                print(f"                 Faulty circuit: {fault.net} = {init_val} "
                      f"← stayed slow ✗")

            # ── Step 5: Detect — all patterns in the chunk (own fills + free
            # shots from the other faults' fills) ─────────────────────────────
            det = detect_transition_fault(
                sim, fault.net, fault.fault_type,
                v1_comb, v2_comb, chunk_mask, obs_set
            )

            if verbose:
                print(f"    Step 5 — Detection      :")

            if det:
                fault.detected = True
                fault.detecting_pattern = newly

                fault.detection_method = (
                    f"LOC Targeted: V1 justified {fault.net}={init_val} "
                    f"(scan state + PIs), V2 confirmed {init_val}->{new_val} "
                    f"transition at observable"
                )

                newly += 1

                # Report the actual detecting pattern's values
                det_bit = (det & -det).bit_length() - 1

                v1_det = (v1_comb.get(pn, 0) >> det_bit) & 1
                v2_det = (v2_comb.get(pn, 0) >> det_bit) & 1

                if verbose:
                    print_detected_fault_detail(
                        fault, newly, "LOC Targeted",
                        batch_pis[det_bit], batch_ffs[det_bit],
                        v1_det, v2_det, parse_result
                    )
                else:
                    print_detected_fault_compact(
                        fault, newly, "LOC Targeted",
                        v1_det, v2_det
                    )

            else:
                # Classify the failure across the fault's own fills
                fills_mask = ((1 << FILLS_PER_FAULT) - 1) << bit

                v1_bits = v1_comb.get(pn, 0)
                v2_bits = v2_comb.get(pn, 0)

                if fault.fault_type == 'STR':
                    init_ok  = (~v1_bits) & fills_mask
                    trans_ok = v2_bits & fills_mask
                else:
                    init_ok  = v1_bits & fills_mask
                    trans_ok = (~v2_bits) & fills_mask

                if not init_ok:
                    reason = (f"V1 init failed: {fault.net}={v1_val} "
                              f"(need {init_val})")
                elif not (init_ok & trans_ok):
                    reason = (f"Transition incomplete: V2[{fault.net}]"
                              f"={v2_val} (need {new_val})")
                else:
                    reason = ("Fault effect not propagated — difference "
                              "masked before any FF/PO")

                if verbose:
                    print(f"                 {reason}")
                    print(f"      → NOT VERIFIED — {reason}")

                fault.redundant_reason = f"LOC: {reason}"
                not_ver += 1

        # Progress for large circuits — once per batch
        if not verbose:
            done = newly + no_v1 + not_ver

            elapsed_so_far = time.time() - start_t
            rate = done / elapsed_so_far if elapsed_so_far > 0 else 1
            eta  = (len(undetected) - done) / rate

            print(f"  LOC: {done}/{len(undetected)} | "
                  f"{newly} detected | {elapsed_so_far:.0f}s | ETA {eta:.0f}s")

    trans_fault_list.update_stats()
    elapsed_t = time.time() - start_t

    # ========================================================================
    # PHASE 3: SAT-based deterministic LOC ATPG + untestability proofs
    # ========================================================================
    from sat_atpg import run_sat_loc

    sat_det, sat_unt, sat_abort = run_sat_loc(
        parse_result, trans_fault_list, sim, obs_set
    )

    # ── Summary ──────────────────────────────────────────────────────────────
    print(f"\n  {SEP}")
    print(f"  LOC ATPG RESULTS — Transition Fault Coverage")
    print(SEP)
    print(f"  Total transition faults : {trans_fault_list.total}")
    print(f"    STR (Slow-to-Rise)    : {trans_fault_list.total // 2}")
    print(f"    STF (Slow-to-Fall)    : {trans_fault_list.total // 2}")
    print()

    print(f"  Phase 1 — Random LOC    : "
          f"{trans_fault_list.detected - newly - sat_det} detected")
    print(f"  Phase 2 — Targeted LOC  : {newly} detected")
    print(f"  Phase 3 — SAT LOC       : {sat_det} detected, "
          f"{sat_unt} proven untestable, {sat_abort} aborted")
    print(f"  V1 justification fail   : {no_v1}")
    print(f"  Transition not verified : {not_ver}")
    print()

    print(f"  TRANSITION FAULT COVERAGE : {trans_fault_list.coverage:.2f}%")
    print(f"  TRANSITION TEST COVERAGE  : "
          f"{trans_fault_list.test_coverage:.2f}%  "
          f"(untestable excluded: {trans_fault_list.untestable})")
    print(f"  Time                      : {elapsed_r + elapsed_t:.1f}s")
    print(SEP)

    return trans_fault_list
