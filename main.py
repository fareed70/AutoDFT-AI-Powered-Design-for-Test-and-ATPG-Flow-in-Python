#!/usr/bin/env python3.11
"""
AutoDFT — AI-Powered DFT Flow Automation

Usage:
    python3 main.py --input design.v
    python3 main.py --input design.v --patterns 500
    python3 main.py --input design.v --patterns 1000 --ai
    python3 main.py --input design.v --output report.html --ai

Steps:
    1. Parse RTL Verilog
    2. Scan Insertion
    3. Scan DRC
    4. Fault Modeling
    5. Random ATPG
    6. D-Algorithm ATPG
    7. AI Coverage Analysis (optional)
    8. Terminal + HTML Report
"""

import sys
import os
import argparse
import time
import datetime


class Tee:
    """Writes all output to both terminal and a log file simultaneously."""

    def __init__(self, filepath):
        self.terminal = sys.stdout
        try:
            self.log = open(filepath, 'w', encoding='utf-8')
        except IOError as e:
            print(f"[ERROR] Failed to open log file {filepath}: {e}", file=sys.stderr)
            raise

    def write(self, message):
        try:
            self.terminal.write(message)
            if self.log and not self.log.closed:
                self.log.write(message)
                self.log.flush()
        except Exception as e:
            self.terminal.write(f"\n[ERROR] Failed to write to log: {e}\n")

    def flush(self):
        self.terminal.flush()
        if self.log and not self.log.closed:
            self.log.flush()

    def close(self):
        if self.log and not self.log.closed:
            self.log.close()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()


sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from verilog_parser import parse_verilog
from scan_inserter import insert_scan, print_chain_summary
from scan_drc import run_scan_drc, print_drc_report
from fault_modeler import generate_faults, print_fault_summary
from fault_collapse import run_fault_collapsing, propagate_collapsed_detections
from atpg_random import run_random_atpg
from atpg_dalgo import run_d_algorithm, print_dalgo_report
from atpg_controller import run_atpg, print_structural_report
from loc_atpg import run_loc_atpg
from ai_analyzer import run_ai_analysis
from reporter import print_terminal_report, generate_html_report


def banner():
    print("""
┌──────────────────────────────────────────────────────┐
│        AutoDFT — AI-Powered DFT Flow                 │
│    Scan Insertion → DRC → ATPG → AI Analysis → Report│
└──────────────────────────────────────────────────────┘
""")


def make_log_filename(input_path: str) -> str:
    """
    Generate an incremental log filename based on the input design name.

    First run of d1.v  →  d1_1.log
    Second run of d1.v →  d1_2.log
    Third run of d1.v  →  d1_3.log

    Log files are placed in the same directory as the input file.
    """

    base = os.path.splitext(os.path.basename(input_path))[0]
    directory = os.path.dirname(os.path.abspath(input_path))

    run_num = 1

    while True:
        candidate = os.path.join(directory, f"{base}_{run_num}.log")

        if not os.path.exists(candidate):
            return candidate

        run_num += 1


def run(args):
    total_start = time.time()

    # ── Set up incremental log file ───────────────────────────────────────
    # d1.v → d1_1.log on first run, d1_2.log on second run, etc.
    log_file = make_log_filename(args.input)

    tee = Tee(log_file)
    sys.stdout = tee

    print(f"AutoDFT Log — {datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}")
    print(f"Log file    : {log_file}")
    print(f"Input       : {args.input}")
    print(f"Output      : {args.output}")
    print()

    # ── Step 1: Parse RTL ────────────────────────────────────────────────
    print(f"\n[1/7] Parsing RTL: {args.input}")

    result = parse_verilog(args.input)

    print(
        f"      Module={result.module_name}  FFs={len(result.flip_flops)}  "
        f"Nets={len(result.nets)}  Assigns={len(result.assigns)}"
    )

    # ── Step 2: Scan Insertion ────────────────────────────────────────────
    print(f"\n[2/7] Scan Insertion ...")

    scan_out = args.input.replace('.v', '_scan.v')

    chain, inserter = insert_scan(result, scan_out)

    print_chain_summary(chain)

    # ── Step 3: Scan DRC ──────────────────────────────────────────────────
    print(f"\n[3/7] Scan DRC ...")

    drc_report = run_scan_drc(chain, result)

    print_drc_report(drc_report)

    if not drc_report.clean and not args.force:
        print("\n  [ERROR] Critical DRC violations found. Fix before ATPG.")
        print("           Use --force to run ATPG anyway.")
        sys.exit(1)

    # ── Step 4: Fault Modeling ────────────────────────────────────────────
    print(f"\n[4/7] Fault Modeling ...")

    fault_list = generate_faults(result)

    SEP = '=' * 65

    print(f"\n{SEP}")
    print("  FAULT MODELING — Stuck-At Fault Model (SA0 / SA1)")
    print(SEP)

    print(
        f"  Total faults : {fault_list.total}  "
        f"(SA0={fault_list.total//2}  SA1={fault_list.total//2})"
    )

    print("  All faults start as UNDETECTED — fault collapsing runs next")
    print(SEP)

    # ── Step 4b: Fault Collapsing ─────────────────────────────────────────
    print(f"\n[4b] Fault Collapsing (equivalence + dominance) ...")

    original_fl, collapsed_fl, collapse_log, equiv_map = run_fault_collapsing(
        fault_list,
        result
    )

    print(
        f"\n  Fault collapsing done — "
        f"{original_fl.total} → {collapsed_fl.total} faults "
        f"({original_fl.total - collapsed_fl.total} eliminated)"
    )

    # ── Step 5b: ATPG on collapsed fault list ─────────────────────────────
    n_ffs = len(result.flip_flops)

    print(
        f"\n[5/7] ATPG ({n_ffs} FFs, targeting {collapsed_fl.total} collapsed faults) ..."
    )

    collapsed_fl, random_coverage, dalgo_coverage, atpg_mode = run_atpg(
        result,
        collapsed_fl,
        args.patterns,
        args.seed,
        args.backtracks
    )

    # Propagate detections from representatives to their collapsed equivalents
    propagate_collapsed_detections(
        fault_list,
        collapsed_fl,
        equiv_map
    )

    if atpg_mode == 'structural':
        print_structural_report(fault_list)

    print(
        f"\n[6/7] ATPG complete — Final coverage: {fault_list.coverage:.1f}%"
        f" (on original fault_list.total-fault list)"
    )

    # ── Print full stuck-at fault list AFTER ATPG ─────────────────────────
    print_fault_summary(fault_list)

    # ── Step 6b: LOC ATPG — Transition Fault Coverage ─────────────────────
    print(f"\n[6b] LOC ATPG — Transition Fault Coverage ...")

    trans_fault_list = run_loc_atpg(
        result,
        num_patterns=args.patterns,
        seed=args.seed
    )

    print(
        f"\n  Stuck-at coverage     : {fault_list.coverage:.1f}% "
        f"(simulation-verified)"
    )

    print(
        f"  Transition coverage  : {trans_fault_list.coverage:.1f}% "
        f"(LOC simulation-verified)"
    )

    # ── Step 7: AI Analysis ────────────────────────────────────────────────
    ai_analysis = ""

    if args.ai:
        print(f"\n[7/7] AI Coverage Analysis ...")

        ai_analysis = run_ai_analysis(result, fault_list, drc_report)

        print(f"\n{ai_analysis}")

    else:
        print(f"\n[7/7] AI Analysis skipped (use --ai to enable)")

    print(f"\n ── FINAL COVERAGE SUMMARY ──")

    print(f"  Stuck-at fault coverage : {fault_list.coverage:.1f}%")
    print(f"  Transition fault coverage : {trans_fault_list.coverage:.1f}% (LOC)")

    # ── Report ────────────────────────────────────────────────────────────
    print(f"\n[Report] Generating reports ...")

    print_terminal_report(
        result, chain, drc_report, fault_list,
        ai_analysis, random_coverage, dalgo_coverage
    )

    html_file = generate_html_report(
        result, chain, drc_report, fault_list,
        ai_analysis, random_coverage, dalgo_coverage,
        args.output
    )

    print(f"  HTML report saved: {html_file}")

    elapsed = time.time() - total_start

    print(f"\n  Total runtime: {elapsed:.1f}s")
    print(f"  Final coverage: {fault_list.coverage:.1f}%")
    print(f"\n  Log saved to : {log_file}\n")

    try:
        # ── Close log file ────────────────────────────────────────────────────
        sys.stdout = tee.terminal
        tee.close()

        print(f"[Done] Log saved to: {log_file}")
    except Exception as e:
        print(f"[WARNING] Failed to close log file gracefully: {e}", file=sys.stderr)


def main():
    banner()

    parser = argparse.ArgumentParser(
        description="AutoDFT — AI-Powered DFT Flow",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  Single design:
    python3.11 main.py --input d1.v --patterns 500

  Multiple designs (batch mode):
    python3.11 main.py --input d1.v d2.v d3.v --patterns 500

  Batch from file (one design path per line):
    python3.11 main.py --batch designs.txt --patterns 500
        """
    )

    parser.add_argument(
        '--input',
        nargs='+',
        help='Input RTL Verilog file(s) — one or more designs'
    )

    parser.add_argument(
        '--batch',
        help='Text file containing one design path per line'
    )

    parser.add_argument(
        '--output',
        default='',
        help='Output HTML report (auto-named per design in batch mode)'
    )

    parser.add_argument(
        '--patterns',
        type=int,
        default=200,
        help='Number of random ATPG patterns (default: 200)'
    )

    parser.add_argument(
        '--backtracks',
        type=int,
        default=50,
        help='D-algorithm backtracks per fault (default: 50)'
    )

    parser.add_argument(
        '--seed',
        type=int,
        default=42,
        help='Random seed (default: 42)'
    )

    parser.add_argument(
        '--ai',
        action='store_true',
        help='Enable AI coverage analysis via AMD Genie'
    )

    parser.add_argument(
        '--force',
        action='store_true',
        help='Run ATPG even if DRC has critical violations'
    )

    args = parser.parse_args()

    # ── Build design list ─────────────────────────────────────────────────

    designs = []

    if args.batch:

        if not os.path.isfile(args.batch):
            print(f"[ERROR] Batch file not found: {args.batch}", file=sys.stderr)
            sys.exit(1)

        try:
            with open(args.batch, 'r', encoding='utf-8') as f:
                for line in f:
                    line = line.strip()

                    if line and not line.startswith('#'):
                        designs.append(line)
        except IOError as e:
            print(f"[ERROR] Failed to read batch file {args.batch}: {e}", file=sys.stderr)
            sys.exit(1)

    if args.input:
        designs.extend(args.input)

    if not designs:
        parser.print_help()
        sys.exit(1)

    # Validate all files exist before starting
    for d in designs:
        if not os.path.isfile(d):
            print(f"[ERROR] File not found: {d}")
            sys.exit(1)

    # ── Single design (existing behaviour) ────────────────────────────────
    if len(designs) == 1:
        args.input = designs[0]

        if not args.output:
            base = os.path.splitext(os.path.basename(designs[0]))[0]
            args.output = f"{base}_report.html"

        run(args)
        return

    # ── Batch mode — run each design sequentially ─────────────────────────
    print(f"\n  BATCH MODE — {len(designs)} design(s) queued")
    print(f"{'-'*55}")

    for i, d in enumerate(designs, 1):
        print(f"  [{i}] {d}")

    print(f"{'-'*55}\n")

    summary = []      # [(design, stuck_cov, trans_cov, runtime, log_file)]
    batch_start = time.time()

    for idx, design in enumerate(designs, 1):

        base = os.path.splitext(os.path.basename(design))[0]
        out_html = f"{base}_report.html"

        print(f"\n{'='*60}")
        print(f"  BATCH [{idx}/{len(designs)}] — {design}")
        print(f"{'='*60}")

        # Build per-design args
        design_args = argparse.Namespace(
            input=design,
            output=out_html,
            patterns=args.patterns,
            backtracks=args.backtracks,
            seed=args.seed,
            ai=args.ai,
            force=args.force,
        )

        t0 = time.time()

        try:
            run(design_args)

            elapsed = time.time() - t0

            # Read coverage from the last written log (run() sets stdout back)
            # Coverage is printed at end of run() — capture from fault objects
            # via the log file written

            summary.append((design, "—", "—", f"{elapsed:.0f}s", out_html))

        except Exception as e:
            elapsed = time.time() - t0

            print(f"\n  [ERROR] {design} failed: {e}")

            summary.append((design, 'ERROR', 'ERROR', f"{elapsed:.0f}s", '-'))

    # ── Batch summary table ───────────────────────────────────────────────
    total_elapsed = time.time() - batch_start

    SEP = '=' * 72

    print(f"\n\n{SEP}")
    print(f"  BATCH COMPLETE — {len(designs)} design(s) in {total_elapsed:.0f}s")
    print(SEP)

    print(f"  {'Design':<30} {'Report':<30} {'Runtime'}")
    print(f"  {'-'*30} {'-'*30} {'-'*10}")

    for design, sa_cov, tr_cov, runtime, report in summary:
        name = os.path.basename(design)

        print(f"  {name:<30} {report:<30} {runtime}")

    print(SEP)

    print(f"\n  Individual logs: <design>_N.log in each design's directory")
    print(f"  HTML reports:   <design>_report.html\n")


if __name__ == "__main__":
    main()
