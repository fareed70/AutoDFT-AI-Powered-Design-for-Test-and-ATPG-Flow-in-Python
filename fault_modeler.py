"""
fault_modeler.py — Fault List Generation

Generates stuck-at fault list for the design:
    - Stuck-At-0 (SA0) and Stuck-At-1 (SA1) on every net
    - Covers: primary inputs, primary outputs, internal wires, FF outputs

Fault models supported:
    SA0  — net permanently stuck at logic 0
    SA1  — net permanently stuck at logic 1

Each net generates 2 faults (SA0 + SA1).
For a 20-FF design with ~19 nets → ~38-80 faults depending on bit expansion.
"""

from dataclasses import dataclass, field
from typing import List, Dict, Set
from verilog_parser import ParseResult


# ── Data structures ───────────────────────────────────────────────────────────

@dataclass
class Fault:
    net:             str         # net name e.g. 'counter[0]', 'load_edge'
    fault_type:      str         # 'SA0' | 'SA1' | 'STR' | 'STF'
    detected:        bool = False
    detecting_pattern: int = -1   # pattern index that detected this fault
    detection_method:  str = ''    # how it was detected (human-readable)
    redundant_reason:  str = ''    # why it is redundant/undetected
    untestable:      bool = False  # PROVEN untestable (deterministic proof)

    @property
    def name(self) -> str:
        return f"{self.net}/{self.fault_type}"

    def detail(self) -> str:
        """Full human-readable status line."""
        if self.detected:
            pat = f" [pattern {self.detecting_pattern+1}]" \
                  if self.detecting_pattern >= 0 else ""
            return f"DETECTED{pat} — {self.detection_method}"

        if self.untestable:
            return f"UNTESTABLE (proven) — {self.redundant_reason}"

        reason = self.redundant_reason or "not activated by any pattern"
        return f"UNDETECTED — {reason}"

    def __hash__(self):
        return hash((self.net, self.fault_type))

    def __eq__(self, other):
        return self.net == other.net and self.fault_type == other.fault_type


@dataclass
class FaultList:
    faults:         List[Fault] = field(default_factory=list)
    total:          int = 0
    detected:       int = 0
    undetected:     int = 0
    redundant:      int = 0
    untestable:     int = 0

    @property
    def coverage(self) -> float:
        """FAULT coverage = detected / total faults."""
        if self.total == 0:
            return 0.0
        return round(self.detected / self.total * 100, 2)

    @property
    def test_coverage(self) -> float:
        """TEST coverage = detected / (total - proven untestable).

        Industry-standard metric: untestable (redundant) faults can never
        be detected by any pattern, so they are excluded from the
        denominator. Only faults with a deterministic untestability PROOF
        count as untestable."""
        testable = self.total - self.untestable
        if testable <= 0:
            return 0.0
        return round(self.detected / testable * 100, 2)

    def update_stats(self):
        self.total      = len(self.faults)
        self.detected   = sum(1 for f in self.faults if f.detected)
        self.undetected = self.total - self.detected
        self.untestable = sum(1 for f in self.faults
                              if f.untestable and not f.detected)
        self.redundant  = self.untestable   # legacy alias used by reports

    def get_undetected(self) -> List[Fault]:
        return [f for f in self.faults if not f.detected]

    def get_detected(self) -> List[Fault]:
        return [f for f in self.faults if f.detected]


# ── Fault Modeler ─────────────────────────────────────────────────────────────

class FaultModeler:

    def __init__(self, parse_result: ParseResult):
        self.pr = parse_result

    def generate(self) -> FaultList:
        fault_list = FaultList()
        nets       = self._collect_all_nets()

        for net in sorted(nets):
            fault_list.faults.append(Fault(net=net, fault_type='SA0'))
            fault_list.faults.append(Fault(net=net, fault_type='SA1'))

        fault_list.update_stats()
        return fault_list

    def _collect_all_nets(self) -> Set[str]:

        nets = set()
        pr   = self.pr

        # Primary inputs — bit level only (no bus-level duplicates)
        for name, port in pr.ports.items():
            if port.direction == 'input':
                for bit in port.bit_names():
                    nets.add(bit)

        # Primary outputs — bit level only
        for name, port in pr.ports.items():
            if port.direction == 'output':
                for bit in port.bit_names():
                    nets.add(bit)

        # Internal wires and regs — bit level only
        for name, net in pr.nets.items():
            if net.kind in ('wire', 'reg'):
                for bit in net.bit_names():
                    nets.add(bit)

        # Flip-flop Q outputs — explicitly add (already in regs, ensures coverage)
        for ff in pr.flip_flops:
            nets.add(ff.output)

        # Combinational assign outputs — single bit wires
        for a in pr.assigns:
            lhs_base = a.lhs.split('[')[0]

            # Only add if it's a single-bit net (not already expanded above)
            if lhs_base in pr.nets and pr.nets[lhs_base].width == 1:
                nets.add(a.lhs)

        return nets


# ── Helper ────────────────────────────────────────────────────────────────────

def generate_faults(parse_result: ParseResult) -> FaultList:
    return FaultModeler(parse_result).generate()


def print_fault_summary(fault_list: FaultList, show_all: bool = False):
    SEP = '=' * 65

    print(f"\n{SEP}")
    print(f"  FAULT MODELING — Stuck-At Fault Model (SA0 / SA1)")
    print(SEP)
    print(f"  Fault model     : Stuck-At-0 (SA0) + Stuck-At-1 (SA1)")
    print(f"  Total faults    : {fault_list.total}")
    print(f"  SA0 faults      : {fault_list.total // 2}  (net stuck permanently at logic 0)")
    print(f"  SA1 faults      : {fault_list.total // 2}  (net stuck permanently at logic 1)")
    print(f"  Detected        : {fault_list.detected}")
    print(f"  Undetected      : {fault_list.undetected}")
    print(f"  Fault Coverage  : {fault_list.coverage}%")

    print(f"\n  --- COMPLETE FAULT LIST ({fault_list.total} faults) ---")
    for i, f in enumerate(fault_list.faults, 1):
        print(f"   Fault #{i}: [{f.fault_type}] {f.net} — {f.detail()}")
    print(SEP)


# ── Entry point ───────────────────────────────────────────────────────────────

if __name__ == "__main__":
    import sys
    from verilog_parser import parse_verilog

    filepath  = sys.argv[1] if len(sys.argv) > 1 else "sample_design.v"
    show_all  = "--all" in sys.argv
    result    = parse_verilog(filepath)
    fault_list = generate_faults(result)
    print_fault_summary(fault_list, show_all)
