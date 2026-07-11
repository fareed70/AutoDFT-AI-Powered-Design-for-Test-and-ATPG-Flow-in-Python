"""
d_algorithm.py — D-Algorithm ATPG for Scan-Based Designs

For each undetected fault after random ATPG:

    STEP 1 — SENSITIZATION
    Take the fault net. If SA0 → put 1 on it (opposite of stuck value).
    If SA1 → put 0 on it.
    Put non-controlling values on all other inputs of the gate that
    drives the fault net (so the fault activates and isn't masked).

    STEP 2 — PROPAGATION
    Propagate the fault effect (D or D_bar) forward through the circuit
    until it reaches either:
      - A scan flip-flop D-input (captured by clock, read via scan shift-out)
      - A primary output          (directly observable)
    At each gate along the path, put non-controlling values on side inputs
    so the D value passes through.

    STEP 3 — JUSTIFICATION
    Collect all required values from Steps 1 and 2.
    Work backward through the circuit to determine:
      - Which PI values are needed
      - Which FF scan states are needed (loaded via scan chain)
    These PI values + FF scan states = the test pattern.

    STEP 4 — SIMULATE
    Apply the pattern (PI values + FF scan states) to the circuit.
    Verify that the fault is actually detected at the observable point.
    Only simulation-verified patterns count toward coverage.

Non-controlling values:
    AND / NAND  : 1  (1 does not mask the other input)
    OR  / NOR   : 0  (0 does not mask the other input)
    NOT / INV   : no side inputs
    XOR         : 0
    BUF         : no side inputs
"""

import re
import time
from collections import defaultdict, deque
from typing import Dict, List, Optional, Tuple, Set

from verilog_parser import ParseResult
from fault_modeler import FaultList, Fault

# ── Gate non-controlling values for propagation ────────────────────────────
# Maps (gate_type, incoming_D) → (output_D, required_value_on_all_side_inputs)
# None means no side inputs exist (NOT, BUF)

PROP_TABLE = {
    ('AND',  'D'):      ('D',      1),
    ('AND',  'D_bar'):  ('D_bar',  1),
    ('OR',   'D'):      ('D',      0),
('OR',   'D_bar'):  ('D_bar',  0),
    ('NAND', 'D'):      ('D_bar',  1),
    ('NAND', 'D_bar'):  ('D',      1),
    ('NOR',  'D'):      ('D_bar',  0),
    ('NOR',  'D_bar'):  ('D',      0),

    ('NOT',  'D'):      ('D_bar',  None),
    ('NOT',  'D_bar'):  ('D',      None),
    ('INV',  'D'):      ('D_bar',  None),
    ('INV',  'D_bar'):  ('D',      None),

    ('XOR',  'D'):      ('D',      0),
    ('XOR',  'D_bar'):  ('D_bar',  0),

    ('BUF',  'D'):      ('D',      None),
    ('BUF',  'D_bar'):  ('D_bar',  None),
}

# ── Keywords to exclude from net name extraction ───────────────────────────

_KW = {'if', 'else', 'begin', 'end', 'case', 'endcase', 'module', 'endmodule',
       'assign', 'always', 'posedge', 'negedge', 'or', 'and', 'not', 'wire', 'reg',
       'input', 'output'}


# ── Gate parser ─────────────────────────────────────────────────────────────

def _parse_gate(rhs: str) -> Tuple[str, List[str]]:
    """Return (gate_type, [input_net_names]) from a Verilog assign RHS."""
    rhs = rhs.strip()
    rhs = re.sub(r'&\s*\d+\s*', '', rhs).strip()

    if rhs.startswith('(') and rhs.endswith(')'):
        rhs = rhs[1:-1].strip()

    nets = [
        t for t in re.findall(r'\b([a-zA-Z_]\w*)\b', rhs)
        if t not in _KW and not t.isdigit()
    ]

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


# ── Circuit model ───────────────────────────────────────────────────────────

class Circuit:
    """Lightweight circuit model built from parse_result."""

    def __init__(self, parse_result: ParseResult):
        self.pr = parse_result
        self.gates = {}                 # net → (gate_type, [input_nets])
        self.fanout = defaultdict(list) # net → [driven_nets]
        self.pi_nets = set()
        self.ff_outputs = set()
        self.observable = set()         # scan FF D-inputs + POs

        self._build()

    def _build(self):
        pr = self.pr

        # Primary inputs
        for name, port in pr.ports.items():
            if port.direction == 'input':
                self.pi_nets.add(name)
                self.pi_nets.update(port.bit_names())

        # FF Q outputs
        for ff in pr.flip_flops:
            self.ff_outputs.add(ff.output)
            self.ff_outputs.add(ff.output.split('[')[0])

        # Primary outputs
        po = set()

        for name, port in pr.ports.items():
            if port.direction == 'output':
                po.add(name)
                po.update(port.bit_names())

        # Observable = scan FF Q outputs + POs
        # (With scan, any FF Q is readable via scan shift-out after capture)
        self.observable = self.ff_outputs | po

        # Build gate model from assign statements
        for a in pr.assigns:
            gtype, inputs = _parse_gate(a.rhs)
            self.gates[a.lhs] = (gtype, inputs)

            for inp in inputs:
                if inp not in _KW:
                    self.fanout[inp].append(a.lhs)

        # FF D-inputs are observable (fault captured → readable via scan)
        for ff in pr.flip_flops:
            gtype, inputs = _parse_gate(ff.d_input)
            self.gates[ff.output] = (gtype, inputs)

            for inp in inputs:
                if inp not in _KW:
                    self.fanout[inp].append(ff.output)


# ── STEP 1: Sensitization ───────────────────────────────────────────────────

def sensitize_choices(
    fault: Fault,
    circuit: Circuit
) -> List[Dict[str, int]]:
    """
    Return ALL valid sensitization choices for this fault.

    For gates where multiple inputs can cause the required output value,
    we try EACH one separately. Example: NAND output SA0 (need output=1).
    Any single input = 0 achieves this — so we try {input0=0}, {input1=0}, etc.
    This lets D-algorithm backtrack to a different choice if the first conflicts
    with propagation requirements during justification.
    """

    activate_val = 1 if fault.fault_type == 'SA0' else 0
    base = {fault.net: activate_val}

    net_base = fault.net.split('[')[0]
    gate_info = circuit.gates.get(fault.net) or circuit.gates.get(net_base)

    if not gate_info:
        return [base]   # PI or FF — no gate to sensitize

    gtype, inputs = gate_info
    choices = []

    if gtype in ('AND', 'NAND'):
        need_all_one = (
            (activate_val == 1 and gtype == 'AND') or
            (activate_val == 0 and gtype == 'NAND')
        )

        if need_all_one:
            # Exactly one choice: all inputs = 1
            choices.append({**base, **{inp: 1 for inp in inputs}})
        else:
            # Any one input = 0 works — try each separately (backtracking)
            for i, zero_inp in enumerate(inputs):
                c = {**base, zero_inp: 0}
                c.update({
                    inp: 1
                    for j, inp in enumerate(inputs)
                    if j != i
                })
                choices.append(c)

    elif gtype in ('OR', 'NOR'):
        need_all_zero = (
            (activate_val == 0 and gtype == 'OR') or
            (activate_val == 1 and gtype == 'NOR')
        )

        if need_all_zero:
            choices.append({**base, **{inp: 0 for inp in inputs}})
        else:
            # Any one input = 1 — try each separately
            for i, one_inp in enumerate(inputs):
                c = {**base, one_inp: 1}
                c.update({
                    inp: 0
                    for j, inp in enumerate(inputs)
                    if j != i
                })
                choices.append(c)

    elif gtype in ('NOT', 'INV'):
        choices.append({**base, inputs[0]: 1 - activate_val})

    elif gtype == 'BUF':
        choices.append({**base, inputs[0]: activate_val})

    else:
        choices.append(base)

    return choices if choices else [base]


def sensitize(fault: Fault, circuit: Circuit) -> Dict[str, int]:
    """
    Activate the fault by setting the fault net to the opposite of
    its stuck value, then set the driving gate's inputs to values that
    actually PRODUCE that activation value.
Key distinction:

      Non-controlling values (1 for AND/NAND, 0 for OR/NOR) are for
      PROPAGATION (letting D pass through side inputs).

      For SENSITIZATION we need the gate to OUTPUT the activation value.
      These are DIFFERENT:

          AND  SA0 (need output=1): all inputs=1        nc=1 → correct
          AND  SA1 (need output=0): first input=0      nc=1 → WRONG!
          NAND SA0 (need output=1): first input=0      nc=1 → WRONG!
          NAND SA1 (need output=0): all inputs=1       nc=1 → correct

          OR   SA0 (need output=1): first input=1      nc=0 → WRONG!
          OR   SA1 (need output=0): all inputs=0       nc=0 → correct
          NOR  SA0 (need output=1): all inputs=0       nc=0 → correct
          NOR  SA1 (need output=0): first input=1      nc=0 → WRONG!

    Using _gate_input_reqs() gives the correct values for each case.
    """

    activate_val = 1 if fault.fault_type == 'SA0' else 0
    required = {fault.net: activate_val}

    # Find the gate that drives the fault net
    net_base = fault.net.split('[')[0]
    gate_info = circuit.gates.get(fault.net) or circuit.gates.get(net_base)

    if gate_info:
        gtype, inputs = gate_info

        # Get the correct input values to produce activate_val at this gate
        input_reqs = _gate_input_reqs(
            gtype,
            inputs,
            activate_val
        )

        if input_reqs:
            required.update(input_reqs)

    return required


# ── STEP 2: Propagation ─────────────────────────────────────────────────────

def propagate_paths(
    fault_net: str,
    fault_type: str,
    circuit: Circuit,
    max_paths: int = 10
) -> List[Dict[str, int]]:
    """
    Find up to max_paths propagation paths from fault_net to any observable.

    At each gate, set non-controlling values on side inputs so the D value
    passes through. Returns a list of requirement dicts (one per path found).
    Multiple paths allow D-algorithm to backtrack when one path conflicts
    with sensitization requirements during justification.
    """

    d_val = 'D' if fault_type == 'SA0' else 'D_bar'
    found = []

    queue = deque([(fault_net, d_val, {})])
    visited = set()

    while queue and len(found) < max_paths:
        net, curr_d, reqs = queue.popleft()

        state = (net, curr_d, frozenset(reqs.items()))
        if state in visited:
            continue

        visited.add(state)

        # Reached observable — record this path
        if net in circuit.observable and net != fault_net:
            found.append(dict(reqs))
            continue

        for driven_net in circuit.fanout.get(net, []):
            gate_info = circuit.gates.get(driven_net)

            if gate_info is None:
                continue

            gtype, inputs = gate_info

            key = (gtype, curr_d)

            if key not in PROP_TABLE:
                continue

            out_d, side_val = PROP_TABLE[key]

            new_reqs = dict(reqs)

            conflict = False

            if side_val is not None:
                for inp in inputs:
                    if inp == net:
                        continue

                    if inp in new_reqs and new_reqs[inp] != side_val:
                        conflict = True
                        break

                    new_reqs[inp] = side_val

            if not conflict:
                queue.append((driven_net, out_d, new_reqs))

    return found


def propagate(
    fault_net: str,
    fault_type: str,
    circuit: Circuit
) -> Optional[Dict[str, int]]:
    """Single-path wrapper — returns first path or None."""
    paths = propagate_paths(
        fault_net,
        fault_type,
        circuit,
        max_paths=1
    )
    return paths[0] if paths else None


# ── STEP 3: Justification ───────────────────────────────────────────────────

def justify(
    required: Dict[str, int],
    circuit: Circuit
) -> Optional[Tuple[Dict, Dict]]:
    """
    Work backward through the circuit from all required values
    (collected from sensitization + propagation) to find:
- pi_vals : required primary input values
        - ff_vals : required FF scan states (loaded via scan chain)

    These together form the test pattern.

    For each required gate output value, trace back to what the
    gate inputs need to be, then recurse.
    """

    pi_vals = {}
    ff_vals = {}

    # BFS backward from all required values
    queue = deque(required.items())
    assigned = dict(required)
    visited = set()

    while queue:

        net, val = queue.popleft()

        if net in visited:
            continue

        visited.add(net)

        net_base = net.split('[')[0]

        # Primary input — record required value
        if net_base in circuit.pi_nets or net in circuit.pi_nets:
            pi_vals[net_base] = val
            continue

        # FF Q output — record required scan state
        if net in circuit.ff_outputs or net_base in circuit.ff_outputs:
            ff_vals[net] = val
            continue

        # Internal gate — determine what inputs are needed
        gate_info = circuit.gates.get(net) or circuit.gates.get(net_base)

        if gate_info is None:
            continue

        gtype, inputs = gate_info

        if not inputs:
            continue

        # Determine required input values based on gate type and required output
        input_reqs = _gate_input_reqs(gtype, inputs, val)

        if input_reqs is None:
            continue      # Can't justify — skip

        for inp, req_val in input_reqs.items():

            if inp in assigned and assigned[inp] != req_val:
                return None      # Conflict — justification failed

            if inp not in assigned:
                assigned[inp] = req_val
                queue.append((inp, req_val))

    return pi_vals, ff_vals


def _gate_input_reqs(
    gtype: str,
    inputs: List[str],
    output_val: int
) -> Optional[Dict[str, int]]:
    """
    Given a gate type and required output value,
    return the simplest required input values.
    """

    if gtype == 'NOT' or gtype == 'INV':
        return {inputs[0]: 1 - output_val}

    if gtype == 'BUF':
        return {inputs[0]: output_val}

    if gtype == 'AND':
        if output_val == 1:
            return {inp: 1 for inp in inputs}    # all must be 1
        else:
            return {inputs[0]: 0}               # first input = 0

    if gtype == 'NAND':
        if output_val == 0:
            return {inp: 1 for inp in inputs}    # all must be 1
        else:
            return {inputs[0]: 0}               # first input = 0

    if gtype == 'OR':
        if output_val == 0:
            return {inp: 0 for inp in inputs}    # all must be 0
        else:
            return {inputs[0]: 1}               # first input = 1

    if gtype == 'NOR':
        if output_val == 1:
            return {inp: 0 for inp in inputs}    # all must be 0
        else:
            return {inputs[0]: 1}               # first input = 1

    if gtype == 'XOR':
        if len(inputs) >= 2:
            return {inputs[0]: 0, inputs[1]: output_val}
        return {inputs[0]: output_val}

    return None      # UNKNOWN gate


# ── STEP 4: Simulation Verification ─────────────────────────────────────────

def _simulate_verify(
    fault: Fault,
    pi_vals: Dict[str, int],
    ff_vals: Dict[str, int],
    parse_result: ParseResult,
sim,
    obs_set: Set[str]
) -> bool:
    """
    Apply the test pattern (PI values + FF scan states) to the circuit.
    Verify the fault is actually detected at an observable output.
    Only simulation-confirmed detections count toward coverage.
    """

    try:
        # Build complete PI dict — fill unspecified PIs with safe defaults
        pi_complete = {}

        clocks = set(parse_result.clocks)
        resets = set(parse_result.resets)

        for name, port in parse_result.ports.items():

            if port.direction != 'input':
                continue

            if name in clocks:
                pi_complete[name] = 0

            elif name in resets:
                pi_complete[name] = 1

            elif name in pi_vals:
                pi_complete[name] = pi_vals[name]

            else:
                pi_complete[name] = 0

        # Build complete FF scan state — unspecified FFs default to 0
        ff_complete = {
            ff.output: ff_vals.get(ff.output, 0)
            for ff in parse_result.flip_flops
        }

        # Simulate pre-capture: scan-in FF states + apply PIs + eval combinational
        good_ns = sim.simulate_precapture(
            [pi_complete],
            [ff_complete]
        )

        active_mask = 1     # single pattern — only bit 0

        # Check activation + observability
        det = sim.detect_fault_precapture(
            fault.net,
            fault.fault_type,
            good_ns,
            active_mask,
            obs_set
        )

        return bool(det)

    except Exception:
        return False


# ── Main D-Algorithm ────────────────────────────────────────────────────────

def run_d_algorithm(
    parse_result: ParseResult,
    fault_list: FaultList,
    num_patterns: int = 0
) -> FaultList:
    """
    Apply D-Algorithm to every fault left undetected after random ATPG.

    For each undetected fault:
      1. Sensitize  — set opposite value on fault net + non-controlling on side inputs
      2. Propagate  — forward trace to scan FF D-input or PO
      3. Justify    — backward trace to PI values + FF scan states = test pattern
      4. Simulate   — verify pattern actually detects the fault
Only simulation-verified patterns count toward coverage.
    """

    import time
    from parallel_sim import BitParallelSim, precompute_observability

    undetected = fault_list.get_undetected()

    if not undetected:
        return fault_list

    print(f"\n{'='*62}")
    print(f"  D-ALGORITHM ATPG")
    print(f"{'='*62}")
    print(f"  Step 1: Sensitize  – set opposite value + non-controlling inputs")
    print(f"  Step 2: Propagate  – forward to scan FF D-input or primary output")
    print(f"  Step 3: Justify    – backward to PI values + FF scan states = pattern")
    print(f"  Step 4: Simulate   – verify pattern detects fault")
    print(f"  Processing {len(undetected)} undetected faults ...")
    print(f"{'='*62}")

    # Build circuit model and compile simulator ONCE for all faults
    circuit = Circuit(parse_result)

    print(f"\n  Compiling circuit simulator (once for all faults) ...")

    sim = BitParallelSim(parse_result)
    obs_set = precompute_observability(parse_result)

    print(f"  Observable nets: {len(obs_set)}")

    start = time.time()

    detected = 0
    no_path = 0
    no_just = 0
    not_verif = 0

    verbose = len(undetected) <= 200

    for fault in undetected:

        if verbose:
            act = 1 if fault.fault_type == 'SA0' else 0
            print(f"\n  Fault [{fault.fault_type}] {fault.net}")

        # ── Step 1: Sensitize — get ALL valid choices ──────────────────
        # Multiple choices exist when any single input can cause the activation.
        # e.g. NAND SA0: {input0=0} OR {input1=0} OR ... — try each.
        s_choices = sensitize_choices(fault, circuit)

        if verbose:
            print(f"    Step 1 Sensitize: {len(s_choices)} choice(s) to try")

        # ── Step 2: Propagate — get multiple paths ─────────────────────
        prop_list = propagate_paths(
            fault.net,
            fault.fault_type,
            circuit,
            max_paths=10
        )

        if not prop_list:
            if verbose:
                print(f"    Step 2 Propagate: FAILED — no path to scan FF or PO")

            fault.redundant_reason = (
                "D-algo: No forward propagation path from fault net "
                "to any scan FF D-input or primary output"
            )

            no_path += 1
            continue

        if verbose:
            print(f"    Step 2 Propagate: {len(prop_list)} path(s) found")

        # ── Step 3: Justify — try each sensitizexpath combination ───────
        # Backtrack: if sensitization choice S1 + propagation path P1 conflict,
        # try S1+P2, then S2+P1, S2+P2, etc. until one combination works.
        pattern_found = None

        for s_reqs in s_choices:
            for p_reqs in prop_list:

                all_reqs = {**s_reqs, **p_reqs}

                result = justify(all_reqs, circuit)

                if result is not None:
                    pattern_found = result
                    break

            if pattern_found is not None:
                break

        if pattern_found is None:

            if verbose:
                print(
                    f"    Step 3 Justify: FAILED after trying all "
                    f"{len(s_choices)} × {len(prop_list)} combinations"
                )

            fault.redundant_reason = (
                "D-algo: Justification failed for all sensitize+propagate "
                "combinations — circuit has reconvergent fanout conflicts"
            )

            no_just += 1
            continue

        pi_vals, ff_vals = pattern_found

        if verbose:
            print(
                f"    Step 3 Justify: pattern = "
                f"PIs={pi_vals} | {len(ff_vals)} FF scan states"
            )

        # ── Step 4: Simulate — verify pattern detects the fault ──────────
        verified = _simulate_verify(
            fault,
            pi_vals,
            ff_vals,
            parse_result,
            sim,
            obs_set
        )

        if verified:

            if verbose:
                print(f"    Step 4 Simulate: VERIFIED ✓ — DETECTED")

            fault.detected = True
            fault.detecting_pattern = num_patterns + 500 + detected

            fault.detection_method = (
                f"D-algo: Sensitize→Propagate→Justify→Simulate(VERIFIED) "
                f"| PIs={pi_vals} | {len(ff_vals)} FF scan states"
            )

            detected += 1

        else:

            if verbose:
                print(f"    Step 4 Simulate: NOT VERIFIED — pattern incomplete")

            fault.redundant_reason = (
                "D-algo: Pattern generated but simulation did not "
                "confirm detection — fault may need deeper initialization"
            )

            not_verif += 1

        # Progress for large circuits
        if not verbose:

            done = detected + no_path + no_just + not_verif

            if done % 500 == 0 or done == len(undetected):

                elapsed = time.time() - start
                rate = done / elapsed if elapsed > 0 else 1
                eta = (len(undetected) - done) / rate

                print(
                    f"  D-algo: {done}/{len(undetected)} | "
                    f"{detected} detected | {elapsed:.0f}s | ETA {eta:.0f}s"
                )

    fault_list.update_stats()
    elapsed = time.time() - start

    print(f"\n{'='*62}")
    print(f"  D-Algorithm Results:")
    print(f"    Processed     : {len(undetected)}")
    print(f"    Detected      : {detected} (simulation-verified)")
    print(f"    No path found : {no_path} (truly redundant)")
    print(f"    Justify fail  : {no_just} (conflicting requirements)")
    print(f"    Not verified  : {not_verif} (pattern incomplete)")
    print(f"    Coverage      : {fault_list.coverage:.1f}%")
    print(f"    Time          : {elapsed:.1f}s")
    print(f"{'='*62}")

    return fault_list
