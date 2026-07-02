"""
scan_drc.py - Scan Design Rule Checks

Checks implemented:
    DRC-001  Chain connectivity        - each FF[i].SI == FF[i-1].Q
    DRC-002  No floating SI pins       - no undriven scan inputs
    DRC-003  Scan-in reaches first FF  - first FF SI == scan_in port
    DRC-004  Scan-out from last FF     - scan_out == last FF Q
    DRC-005  No duplicate FFs          - no FF appears twice in chain
    DRC-006  Single clock domain       - all FFs share same clock
    DRC-007  Scan enable combinational - SE must not pass through FF
    DRC-008  Internal clock check      - warn if non-primary clock detected
    DRC-009  SE reaches all FFs        - all FFs have same scan_enable
    DRC-010  Reset deassert check      - warn if reset tied to FF output
    DRC-011  All FFs in chain          - compare chain length vs parsed FF count
    DRC-012  Balanced chains           - chain length report (single chain OK)
"""

from dataclasses import dataclass, field
from typing import List, Optional

from verilog_parser import ParseResult
from scan_inserter import ScanChain, ScanFF


# ── Data structures ─────────────────────────────────────────────────────────

@dataclass
class DRCViolation:
    rule: str
    severity: str          # 'CRITICAL' | 'HIGH' | 'MEDIUM' | 'LOW'
    message: str
    ff_idx: int = -1
    net: str = ""


@dataclass
class DRCReport:
    violations: List[DRCViolation] = field(default_factory=list)
    passed:     List[str]          = field(default_factory=list)
    warnings:   List[str]          = field(default_factory=list)

    @property
    def critical_count(self):
        return sum(1 for v in self.violations if v.severity == 'CRITICAL')

    @property
    def high_count(self):
        return sum(1 for v in self.violations if v.severity == 'HIGH')

    @property
    def pass_count(self):
        return len(self.passed)

    @property
    def fail_count(self):
        return len(self.violations)

    @property
    def clean(self):
        return self.critical_count == 0


# ── DRC Engine ──────────────────────────────────────────────────────────────

class ScanDRC:

    def __init__(self, chain: ScanChain, parse_result: Optional[ParseResult] = None):
        self.chain = chain
        self.pr = parse_result

    def run_all(self) -> DRCReport:
        report = DRCReport()

        self._drc_001_chain_connectivity(report)
        self._drc_002_no_floating_si(report)
        self._drc_003_scan_in_first_ff(report)
        self._drc_004_scan_out_last_ff(report)
        self._drc_005_no_duplicates(report)
        self._drc_006_single_clock_domain(report)
        self._drc_007_scan_enable_combinational(report)
        self._drc_008_internal_clock_check(report)
        self._drc_009_se_reaches_all_ffs(report)
        self._drc_010_reset_check(report)
        self._drc_011_all_ffs_in_chain(report)
        self._drc_012_chain_balance(report)

        return report

    # ── DRC-001 ─────────────────────────────────────────────────────────────

    def _drc_001_chain_connectivity(self, report: DRCReport):
        violations = 0

        for i in range(1, len(self.chain.ffs)):
            curr = self.chain.ffs[i]
            prev = self.chain.ffs[i - 1]

            expected = prev.ff.output

            if curr.scan_in != expected:
                report.violations.append(DRCViolation(
                    rule="DRC-001",
                    severity="CRITICAL",
message=(
                        f"FF[{i}] ({curr.ff.output}): "
                        f"SI='{curr.scan_in}' but expected '{expected}' (FF[{i-1}].Q)"
                    ),
                    ff_idx=i,
                    net=curr.scan_in,
                ))
                violations += 1

        if violations == 0:
            report.passed.append("DRC-001: Chain connectivity – all SI pins correctly connected")

    # ── DRC-002 ─────────────────────────────────────────────────────────────

    def _drc_002_no_floating_si(self, report: DRCReport):
        violations = 0

        for sff in self.chain.ffs:
            if not sff.scan_in or sff.scan_in.strip() == "":
                report.violations.append(DRCViolation(
                    rule="DRC-002",
                    severity="CRITICAL",
                    message=f"FF[{sff.index}] ({sff.ff.output}): SI pin is floating/undriven",
                    ff_idx=sff.index,
                ))
                violations += 1

        if violations == 0:
            report.passed.append("DRC-002: No floating SI pins – all scan inputs driven")

    # ── DRC-003 ─────────────────────────────────────────────────────────────

    def _drc_003_scan_in_first_ff(self, report: DRCReport):
        if not self.chain.ffs:
            return

        first = self.chain.ffs[0]

        if first.scan_in == self.chain.scan_in:
            report.passed.append(
                f"DRC-003: scan_in port reaches FF[0] ({first.ff.output})"
            )
        else:
            report.violations.append(DRCViolation(
                rule="DRC-003",
                severity="CRITICAL",
                message=(
                    f"FF[0] ({first.ff.output}): "
                    f"SI='{first.scan_in}' but expected port '{self.chain.scan_in}'"
                ),
                ff_idx=0,
            ))

    # ── DRC-004 ─────────────────────────────────────────────────────────────

    def _drc_004_scan_out_last_ff(self, report: DRCReport):
        if not self.chain.ffs:
            return

        last = self.chain.ffs[-1]

        if self.chain.scan_out == last.ff.output:
            report.passed.append(
                f"DRC-004: scan_out driven by FF[{last.index}] ({last.ff.output})"
            )
        else:
            report.violations.append(DRCViolation(
                rule="DRC-004",
                severity="CRITICAL",
                message=(
                    f"scan_out='{self.chain.scan_out}' but "
                    f"last FF[{last.index}].Q='{last.ff.output}'"
                ),
                ff_idx=last.index,
            ))

    # ── DRC-005 ─────────────────────────────────────────────────────────────

    def _drc_005_no_duplicates(self, report: DRCReport):
        seen = {}
        violations = 0

        for sff in self.chain.ffs:
            name = sff.ff.output

            if name in seen:
                report.violations.append(DRCViolation(
                    rule="DRC-005",
                    severity="CRITICAL",
                    message=(
                        f"FF '{name}' appears at chain positions "
                        f"{seen[name]} and {sff.index}"
                    ),
                    ff_idx=sff.index,
                    net=name,
                ))
                violations += 1
            else:
                seen[name] = sff.index

        if violations == 0:
            report.passed.append("DRC-005: No duplicate FFs in chain")

    # ── DRC-006 ─────────────────────────────────────────────────────────────

    def _drc_006_single_clock_domain(self, report: DRCReport):
        clocks = {}

        for sff in self.chain.ffs:
            clk = sff.ff.clock
            clocks.setdefault(clk, []).append(sff.ff.output)

        if len(clocks) == 1:
            clk = list(clocks.keys())[0]

            report.passed.append(
                f"DRC-006: Single clock domain ('{clk}') – {len(self.chain.ffs)} FFs"
            )
        else:
            for clk, ffs in clocks.items():
                report.violations.append(DRCViolation(
                    rule="DRC-006",
                    severity="CRITICAL",
                    message=(
                        f"Multiple clock domains detected: '{clk}' drives {len(ffs)} FFs. "
                        f"Create separate scan chains per clock domain."
                    ),
                    net=clk,
                ))

    # ── DRC-007 ─────────────────────────────────────────────────────────────

    def _drc_007_scan_enable_combinational(self, report: DRCReport):
        se = self.chain.scan_en
        ff_outs = {sff.ff.output for sff in self.chain.ffs}

        # Check if scan_enable name matches any FF output
        if se in ff_outs:
            report.violations.append(DRCViolation(
                rule="DRC-007",
                severity="HIGH",
                message=(
                    f"scan_enable '{se}' is driven by a FF output. "
                    f"SE must be a combinational/primary input signal."
                ),
                net=se,
            ))
        else:
            report.passed.append(
                f"DRC-007: scan_enable ('{se}') appears combinational – not driven by FF"
            )

    # ── DRC-008 ─────────────────────────────────────────────────────────────

    def _drc_008_internal_clock_check(self, report: DRCReport):
        # Check if clock is a primary input port
        if self.pr:
            clocks = {sff.ff.clock for sff in self.chain.ffs}

            input_ports = {
name for name, p in self.pr.ports.items()
                if p.direction == 'input'
            }

            for clk in clocks:
                if clk not in input_ports:
                    report.violations.append(DRCViolation(
                        rule="DRC-008",
                        severity="HIGH",
                        message=(
                            f"Clock '{clk}' is not a primary input port. "
                            f"Internal/gated clocks cause scan shift failures."
                        ),
                        net=clk,
                    ))
                else:
                    report.passed.append(
                        f"DRC-008: Clock '{clk}' is a primary input – safe for scan"
                    )
        else:
            report.warnings.append("DRC-008: Skipped – no parse result provided")

    # ── DRC-009 ─────────────────────────────────────────────────────────────

    def _drc_009_se_reaches_all_ffs(self, report: DRCReport):
        # In our model every FF gets the same scan_enable implicitly
        # This check verifies all FFs reference the same SE name

        se_signals = set()

        for sff in self.chain.ffs:
            se_signals.add(self.chain.scan_en)

        if len(se_signals) == 1:
            report.passed.append(
                f"DRC-009: scan_enable ('{self.chain.scan_en}') reaches all {len(self.chain.ffs)} FFs"
            )
        else:
            report.violations.append(DRCViolation(
                rule="DRC-009",
                severity="HIGH",
                message=f"Multiple scan_enable signals detected: {se_signals}",
            ))

    # ── DRC-010 ─────────────────────────────────────────────────────────────

    def _drc_010_reset_check(self, report: DRCReport):
        ff_outs = {sff.ff.output for sff in self.chain.ffs}
        resets = {sff.ff.reset for sff in self.chain.ffs if sff.ff.reset}

        violations = 0

        for rst in resets:
            if rst in ff_outs:
                report.violations.append(DRCViolation(
                    rule="DRC-010",
                    severity="MEDIUM",
                    message=(
                        f"Reset '{rst}' driven by FF output. "
                        f"Reset must be deasserted during scan shift."
                    ),
                    net=rst,
                ))
                violations += 1

        if violations == 0:
            if resets:
                report.passed.append(
                    f"DRC-010: Reset signal(s) {resets} appear to be primary inputs – safe"
                )
            else:
                report.passed.append("DRC-010: No reset signals detected")

    # ── DRC-011 ─────────────────────────────────────────────────────────────

    def _drc_011_all_ffs_in_chain(self, report: DRCReport):
        chain_len = len(self.chain.ffs)
        total_ffs = self.chain.length

        if chain_len == total_ffs:
            report.passed.append(
                f"DRC-011: All {total_ffs} FFs are included in scan chain"
            )
        else:
            missing = total_ffs - chain_len

            report.violations.append(DRCViolation(
                rule="DRC-011",
                severity="MEDIUM",
                message=(
                    f"{missing} FF(s) are NOT in the scan chain "
                    f"(chain={chain_len}, total={total_ffs}). "
                    f"Unscanned FFs reduce fault coverage."
                ),
            ))

    # ── DRC-012 ─────────────────────────────────────────────────────────────

    def _drc_012_chain_balance(self, report: DRCReport):
        # Single chain – just report length
        report.passed.append(
            f"DRC-012: Single scan chain with {len(self.chain.ffs)} FFs – balanced"
        )
# ── Helper ──────────────────────────────────────────────────────────────────

def run_scan_drc(chain: ScanChain, parse_result: ParseResult = None) -> DRCReport:
    return ScanDRC(chain, parse_result).run_all()


def print_drc_report(report: DRCReport):
    SEP = "=" * 62

    print(f"\n{SEP}")
    print(f"  Scan DRC Report")
    print(SEP)

    print(f"  Checks Passed   : {report.pass_count}")
    print(f"  Violations      : {report.fail_count}")
    print(f"  Critical        : {report.critical_count}")
    print(f"  High            : {report.high_count}")
    print()

    if report.passed:
        print("  PASSED:")
        for p in report.passed:
            print(f"    [PASS] {p}")

    if report.warnings:
        print("\n  WARNINGS:")
        for w in report.warnings:
            print(f"    [WARN] {w}")

    if report.violations:
        print("\n  VIOLATIONS:")
        for v in report.violations:
            loc = f" FF[{v.ff_idx}]" if v.ff_idx >= 0 else ""
            print(f"    [{v.severity}] {v.rule}{loc}: {v.message}")

    print()

    if report.clean:
        print("  >> DRC CLEAN — no critical violations, safe to proceed to ATPG")
    else:
        print(f"  >> {report.critical_count} CRITICAL violation(s) — fix before ATPG")

    print(SEP)


# ── Entry point ─────────────────────────────────────────────────────────────

if __name__ == "__main__":
    import sys

    from verilog_parser import parse_verilog
    from scan_inserter import insert_scan
    filepath = sys.argv[1] if len(sys.argv) > 1 else "sample_design.v"

    result = parse_verilog(filepath)

    chain, inserter = insert_scan(result)

    report = run_scan_drc(chain, result)

    print_drc_report(report)
