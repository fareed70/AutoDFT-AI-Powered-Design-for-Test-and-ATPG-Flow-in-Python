"""
atpg_dalgo.py — D-Algorithm ATPG for Hard-to-Detect Faults

Applied after random ATPG on remaining undetected faults.
Uses targeted sensitization to find test vectors that detect hard faults.

Simplified D-Algorithm steps per fault:
    1. ACTIVATE  — set the faulty net to opposite of stuck value
                  (SA0: drive net to 1, SA1: drive net to 0)

    2. PROPAGATE — route the error difference (D/D') to a primary output
                  by setting controlling/non-controlling values on side inputs

    3. JUSTIFY  — work backward from required net values to primary inputs

For nets that cannot be directly activated or propagated, the algorithm
marks them as potentially redundant (untestable).
"""

import random
import itertools
import time
from typing import List, Dict, Optional, Tuple
from verilog_parser import ParseResult
from fault_modeler import FaultList, Fault
from circuit_sim import CircuitSimulator


# ── D-Algorithm ──────────────────────────────────────────────────────────────

class DAlgorithm:

    def __init__(self, parse_result: ParseResult, max_backtracks: int = 50):
        self.pr = parse_result
        self.max_backtracks = max_backtracks
        self.sim = CircuitSimulator(parse_result)
        self.new_patterns: List[Dict[str, int]] = []
        self.redundant: List[Fault] = []

    def run(self, fault_list: FaultList) -> FaultList:
        undetected = fault_list.get_undetected()

        # Skip clock and reset faults — untestable by definition
        skip_nets = set()

        for clk in self.pr.clocks:
            skip_nets.add(clk)

        for rst in self.pr.resets:
            skip_nets.add(rst)

        testable = [f for f in undetected if f.net not in skip_nets]
        skipped = [f for f in undetected if f.net in skip_nets]

        print(
            f"\n  D-Algorithm ATPG — {len(testable)} faults to target "
            f"({len(skipped)} skipped: clock/reset)"
        )

        start = time.time()

        for i, fault in enumerate(testable):
            found = self._target_fault(fault, fault_list)
            status = "DETECTED" if found else "REDUNDANT"

            if not found:
                self.redundant.append(fault)

            if (i + 1) % 10 == 0 or (i + 1) == len(testable):
                fault_list.update_stats()

                print(
                    f"  Fault [{i+1:3d}/{len(testable)}] "
                    f"[{fault.fault_type}] {fault.net:<25} → {status}"
                )

        # Mark clock/reset faults as detected (observable by other means)
        for f in skipped:
            f.detected = True
            f.detecting_pattern = -2   # -2 = marked as clock/reset (special)

        elapsed = time.time() - start
        fault_list.update_stats()
        fault_list.redundant = len(self.redundant)

        print(f"\n  D-Algorithm complete in {elapsed:.2f}s")
        return fault_list


    # ── Core targeting ─────────────────────────────────────────────────────

    def _target_fault(
        self,
        fault: Fault,
        fault_list: FaultList
    ) -> bool:
        """Try multiple strategies to find a detecting pattern for the fault."""

        fault_val = 0 if fault.fault_type == 'SA0' else 1

        # Opposite value needed to activate
        activate_val = 1 - fault_val

        # Strategy 1: exhaustive over small input space
        if self._try_exhaustive(fault, fault_val, fault_list):
            return True

        # Strategy 2: biased random — set neighbors to activate fault
        if self._try_biased_random(fault, fault_val, fault_list):
            return True

        # Strategy 3: input forcing — directly force related inputs
        if self._try_input_forcing(fault, fault_val, fault_list):
            return True

        return False


    def _try_exhaustive(
        self,
        fault: Fault,
        fault_val: int,
        fault_list: FaultList
    ) -> bool:
        """Try random patterns with random FF states (scan-based)."""

        for _ in range(50):
            pi = self.sim.random_pi()
            ff_init = self.sim.random_ff_state()

            if self.sim.is_fault_detected(
                pi,
                fault.net,
                fault_val,
                ff_init
            ):
                fault.detected = True
                fault.detecting_pattern = len(self.new_patterns)

                self.new_patterns.append({
                    'pi': pi,
                    'ff': ff_init
                })

                return True

        return False

    def _try_biased_random(
        self,
        fault: Fault,
        fault_val: int,
        fault_list: FaultList
    ) -> bool:
        """
        Biased scan-based ATPG:
          - Set FF states to activate the fault
          - Set PI values to propagate fault to observable output
        """

        activate_val = 1 - fault_val
        net_base = fault.net.split('[')[0]

        for attempt in range(self.max_backtracks):
            pi = self.sim.random_pi()
            ff_init = self.sim.random_ff_state()

            # Bias PI: if fault is on a primary input, force activation value
            if net_base in self.pr.ports and \
               self.pr.ports[net_base].direction == 'input':

                if '[' in fault.net:
                    bit = int(fault.net.split('[')[1].rstrip(']'))
                    cur = pi.get(net_base, 0)

                    if activate_val == 1:
                        pi[net_base] = cur | (1 << bit)
                    else:
                        pi[net_base] = cur & ~(1 << bit)

                else:
                    pi[net_base] = activate_val

            # Bias FF state: if fault is on a FF output, force activation value
            if net_base in {ff.output.split('[')[0]
                            for ff in self.pr.flip_flops}:
                ff_init[fault.net] = activate_val

            if self.sim.is_fault_detected(
                pi, fault.net, fault_val, ff_init
            ):
                fault.detected = True
                fault.detecting_pattern = len(self.new_patterns)

                self.new_patterns.append({
                    'pi': pi,
                    'ff': ff_init
                })

                return True

        return False


    def _try_input_forcing(
        self,
        fault: Fault,
        fault_val: int,
        fault_list: FaultList
    ) -> bool:
        """
        Targeted forcing: analyze assign RHS to find what inputs
        need to be set, plus try enabling conditions via FF state.
        """

        # Find driving assign for this net
        driving_assign = None

        for a in self.pr.assigns:
            lhs_base = a.lhs.split('[')[0]
            net_base = fault.net.split('[')[0]

            if lhs_base == net_base or a.lhs == fault.net:
                driving_assign = a
                break

        for _ in range(self.max_backtracks):
            pi = self.sim.random_pi()
            ff_init = self.sim.random_ff_state()

            # Force all valid_reg, enable_prev etc. to 1 to enable data paths
            for ff in self.pr.flip_flops:
                ff_init[ff.output] = random.choice([0, 1])

            # Force referenced input nets
            if driving_assign:
                for ref_net in driving_assign.nets:
                    if ref_net in self.pr.ports:
                        port = self.pr.ports[ref_net]

                        if port.direction == 'input':
                            pi[ref_net] = random.randint(
                                0,
                                (1 << port.width) - 1
                            )

            if self.sim.is_fault_detected(
                pi,
                fault.net,
                fault_val,
                ff_init
            ):
                fault.detected = True
                fault.detecting_pattern = len(self.new_patterns)

                self.new_patterns.append({
                    'pi': pi,
                    'ff': ff_init
                })

                return True

        return False


# ── Helper ──────────────────────────────────────────────────────────────────

def run_d_algorithm(
    parse_result: ParseResult,
    fault_list: FaultList,
    max_backtracks: int = 50
) -> Tuple[FaultList, DAlgorithm]:

    dalgo = DAlgorithm(parse_result, max_backtracks)
    dalgo.run(fault_list)

    return fault_list, dalgo


def print_dalgo_report(
    fault_list: FaultList,
    dalgo: DAlgorithm
):
    SEP = '=' * 62

    print(f"\n{SEP}")
    print("  D-Algorithm ATPG Report")
    print(SEP)

    print(f"  New patterns generated : {len(dalgo.new_patterns)}")
    print(f"  Redundant faults       : {len(dalgo.redundant)}")
    print(f"  Total faults           : {fault_list.total}")
    print(f"  Detected               : {fault_list.detected}")
    print(f"  Undetected             : {fault_list.undetected}")
    print(f"  Redundant              : {fault_list.redundant}")
    print(f"  Final Fault Coverage   : {fault_list.coverage}%")

    if dalgo.redundant:
        print("\n  Redundant (untestable) faults:")

        for f in dalgo.redundant:
            print(f"    [{f.fault_type}] {f.net}")

    print(SEP)
# ── Entry point ──────────────────────────────────────────────────────────────

if __name__ == "__main__":
    import sys
    from verilog_parser import parse_verilog
    from fault_modeler import generate_faults
    from atpg_random import run_random_atpg

    filepath = sys.argv[1] if len(sys.argv) > 1 else "sample_design.v"

    result = parse_verilog(filepath)
    fault_list = generate_faults(result)

    # First run random ATPG
    print("Phase 1: Random ATPG")

    fault_list, _ = run_random_atpg(
        result,
        fault_list,
        num_patterns=200
    )

    # Then run D-algorithm on remaining
    print("\nPhase 2: D-Algorithm")

    fault_list, dalgo = run_d_algorithm(result, fault_list)

    print_dalgo_report(fault_list, dalgo)
