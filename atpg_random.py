"""
atpg_random.py — Random Pattern ATPG

Generates random test patterns and simulates them against the fault list.
Random ATPG is fast and typically detects 60-80% of stuck-at faults.
Remaining faults are passed to D-algorithm for targeted detection.

Algorithm:
    1. Generate N random primary input (PI) vectors
    2. For each pattern:
       a. Simulate good circuit → get outputs + FF states
       b. For each undetected fault:
          - Simulate faulty circuit (inject SA0/SA1)
          - If any output differs → fault detected, mark pattern
    3. Report coverage after all patterns
"""

import random
import time
from typing import List, Dict, Tuple
from verilog_parser import ParseResult
from fault_modeler import FaultList, Fault
from circuit_sim import CircuitSimulator


# ── Random ATPG ───────────────────────────────────────────────────────────────

class RandomATPG:

    def __init__(self, parse_result: ParseResult,
                 num_patterns: int = 1000,
                 seed: int = 42):
        self.pr           = parse_result
        self.num_patterns = num_patterns
        self.seed         = seed
        self.sim          = CircuitSimulator(parse_result)
        self.patterns: List[Dict[str, int]] = []
        self.coverage_progress: List[Tuple[int, float]] = []

    def run(self, fault_list: FaultList) -> FaultList:
        random.seed(self.seed)

        print(f"\n  Running Random ATPG – {self.num_patterns} patterns ...")
        start = time.time()

        for p_idx in range(self.num_patterns):
            pi      = self.sim.random_pi()
            ff_init = self.sim.random_ff_state()
            self.patterns.append({'pi': pi, 'ff': ff_init})
# Simulate good circuit ONCE per pattern
            good_out, good_ff = self.sim.simulate_good(pi, ff_init)
            all_good = {**good_out, **good_ff}

            # Check each undetected fault — skip detected ones
            for fault in fault_list.faults:
                if fault.detected:
                    continue

                fault_val = 0 if fault.fault_type == 'SA0' else 1

                # Quick activation check — avoids full simulation when not needed
                if not self.sim.can_activate(all_good, fault.net, fault_val):
                    continue

                faulty_out, faulty_ff = self.sim.simulate_faulty(
                    pi, fault.net, fault_val, ff_init
                )

                if self._outputs_differ(good_out, faulty_out) or \
                   self._outputs_differ(good_ff, faulty_ff):
                    fault.detected = True
                    fault.detecting_pattern = p_idx

            # Progress with ETA every 50 patterns
            if (p_idx + 1) % 50 == 0 or p_idx == self.num_patterns - 1:
                fault_list.update_stats()
                self.coverage_progress.append(
                    (p_idx + 1, fault_list.coverage)
                )
                elapsed = time.time() - start
                per_pat = elapsed / (p_idx + 1)
                remaining = (self.num_patterns - p_idx - 1) * per_pat
                eta_str = f"ETA {remaining:.0f}s" if remaining > 0 else "done"
                print(f"    Pattern {p_idx+1:4d}/{self.num_patterns} — "
                      f"Coverage: {fault_list.coverage:5.1f}%   "
                      f"Detected: {fault_list.detected}/{fault_list.total}   "
                      f"({eta_str})")

        elapsed = time.time() - start
        fault_list.update_stats()
        print(f"\n  Random ATPG complete in {elapsed:.2f}s")
        return fault_list

    def _outputs_differ(self, good: Dict, faulty: Dict) -> bool:
        for net, val in good.items():
            if faulty.get(net, val) != val:
                return True
        return False


# ── Helper ────────────────────────────────────────────────────────────────────

def run_random_atpg(parse_result: ParseResult,
                    fault_list: FaultList,
                    num_patterns: int = 1000,
                    seed: int = 42) -> Tuple[FaultList, RandomATPG]:
    atpg = RandomATPG(parse_result, num_patterns, seed)
    atpg.run(fault_list)
    return fault_list, atpg


def print_random_atpg_report(fault_list: FaultList, atpg: RandomATPG):
    SEP = "=" * 62
    print(f"\n{SEP}")
    print("  Random ATPG Report")
    print(SEP)
    print(f"  Patterns applied : {len(atpg.patterns)}")
    print(f"  Total faults     : {fault_list.total}")
    print(f"  Detected         : {fault_list.detected}")
    print(f"  Undetected       : {fault_list.undetected}")
    print(f"  Fault Coverage   : {fault_list.coverage}%")
    print()

    if fault_list.undetected > 0:
        print("  Undetected faults (to be handled by D-algorithm):")
        for f in fault_list.get_undetected()[:15]:
            print(f"     [{f.fault_type}] {f.net}")
        if fault_list.undetected > 15:
            print(f"     ... ({fault_list.undetected - 15} more)")

    print()
    print("  Coverage progress:")
    for pnum, cov in atpg.coverage_progress:
        bar = '█' * int(cov / 5)
        print(f"     {pnum:5d} patterns: {bar:<20} {cov:.1f}%")
    print(SEP)


# ── Entry point ───────────────────────────────────────────────────────────────

if __name__ == "__main__":
    import sys
    from verilog_parser import parse_verilog
    from fault_modeler import generate_faults

    filepath = sys.argv[1] if len(sys.argv) > 1 else "sample_design.v"
    num_pat     = int(sys.argv[2]) if len(sys.argv) > 2 else 500

    result      = parse_verilog(filepath)
    fault_list  = generate_faults(result)
    fault_list, atpg = run_random_atpg(result, fault_list, num_pat)
    print_random_atpg_report(fault_list, atpg)
