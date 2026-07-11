# AutoDFT — AI-Powered Automated Design-for-Test & ATPG Flow in Python

AutoDFT is a pure-Python Design-for-Test (DFT) automation tool. It takes an RTL
Verilog design (or an ISCAS-89 / ITC-99 `.bench` netlist), inserts a full scan
chain, runs scan design-rule checks, builds a collapsed stuck-at fault list,
and runs a multi-engine ATPG pipeline — bit-parallel random, fault-directed
targeted, D-algorithm, and SAT-based deterministic ATPG — plus
Launch-on-Capture (LOC) transition-fault ATPG. Results are reported in the
terminal and as an interactive HTML dashboard, optionally with an AI-generated
coverage analysis.

**No third-party dependencies** — everything runs on the Python standard
library (Python 3.10+).

---

## Highlights

- **Scan insertion** — converts every flip-flop to a scan FF and stitches a
  full scan chain (`scan_inserter.py`), with scan DRC checks (`scan_drc.py`).
- **Fault modeling with equivalence collapsing** — single stuck-at fault list,
  collapsed via gate-level fault equivalence (`fault_modeler.py`,
  `fault_collapse.py`).
- **Multi-engine stuck-at ATPG** (`main.py` orchestrates):
  1. *Phase 1* — bit-parallel (64 patterns/word) random ATPG with
     multiprocessing (`parallel_sim.py`)
  2. *Phase 2* — fault-directed targeted ATPG (activation justified, detection
     simulation-verified)
  3. *D-Algorithm* — Sensitize → Propagate → Justify → Simulate with
     backtracking (`d_algorithm.py`)
  4. *Phase 3* — SAT-based deterministic ATPG with fault dropping and
     redundancy (untestable) proofs (`sat_atpg.py`)
- **Transition-fault ATPG** — Launch-on-Capture (LOC) flow with random,
  targeted, and SAT phases (`loc_atpg.py`).
- **Simulation-verified coverage** — every detection is confirmed by fault
  simulation before it is counted; separate fault-coverage and test-coverage
  metrics with proven-untestable exclusion.
- **Reporting** — interactive HTML dashboard per design (`reporter.py`) and
  optional AI coverage analysis (`ai.py`, `ai_analyzer.py`).
- **Benchmark format converters** — ISCAS-89 (`bench2rtl.py`), ITC-99
  (`itc2rtl.py`), and a combined converter (`all2rtl.py`).

## Quick Start

```bash
# 1. Convert a benchmark netlist to structural RTL (or bring your own .v)
python3 bench2rtl.py ISCAS89/s1488.bench          # -> s1488_struct.v

# 2. Run the full DFT + ATPG flow
python3 main.py --input ISCAS89/s1488_struct.v --patterns 500 --open

# Multiple designs (batch mode)
python3 main.py --input d1.v d2.v d3.v --patterns 500

# Batch from a file (one design path per line)
python3 main.py --batch designs.txt --patterns 500
```

### Command-Line Options

| Option | Default | Description |
|---|---|---|
| `--input` | — | Input RTL Verilog file(s) — one or more designs |
| `--batch` | — | Text file with one design path per line |
| `--output` | auto | Output HTML report (auto-named per design in batch mode) |
| `--patterns` | 200 | Number of random ATPG patterns |
| `--backtracks` | 50 | D-algorithm backtracks per fault |
| `--seed` | 42 | Random seed |
| `--ai` | off | Enable AI coverage analysis |
| `--force` | off | Run ATPG even if DRC has critical violations |
| `--open` | off | Open the HTML report in the default browser |

## Benchmark Results

Measured on ISCAS-89 and ITC-99 benchmarks (simulation-verified coverage):

| Design | Faults | Stuck-at fault cov. | Stuck-at test cov. | Transition cov. (LOC) |
|---|---|---|---|---|
| s5378  | 5,990  | 97.7%  | —       | 75.1% |
| s38417 | 47,690 | 99.97% | 100.00% | 97.96% |
| s38584 | 41,438 | 98.51% | 100.00% | 74.78% |
| b20    | 40,412 | 94.94% | 95.03%  | 78.46% |
| b21    | 41,102 | 95.74% | 95.86%  | 76.54% |

*Test coverage excludes faults proven untestable (redundant) by the SAT
engine.*

## Pipeline

```
RTL Verilog ──► Parse (verilog_parser.py)
            ──► Scan insertion (scan_inserter.py) + DRC (scan_drc.py)
            ──► Fault list + collapsing (fault_modeler.py, fault_collapse.py)
            ──► Stuck-at ATPG:
                  Phase 1  random bit-parallel   (parallel_sim.py)
                  Phase 2  fault-directed target (parallel_sim.py)
                  D-Alg    sensitize/prop/justify (d_algorithm.py)
                  Phase 3  SAT deterministic      (sat_atpg.py)
            ──► Transition ATPG (LOC)             (loc_atpg.py)
            ──► HTML report (reporter.py) [+ AI analysis (ai.py)]
```

## Repository Layout

| Path | Purpose |
|---|---|
| `main.py` | Flow orchestrator / CLI entry point |
| `verilog_parser.py` | Structural Verilog parser |
| `scan_inserter.py`, `scan_drc.py` | Scan chain insertion and design-rule checks |
| `fault_modeler.py`, `fault_collapse.py` | Stuck-at fault list and equivalence collapsing |
| `parallel_sim.py`, `fast_sim.py`, `circuit_sim.py` | Bit-parallel / event-driven fault simulators |
| `d_algorithm.py`, `atpg_controller.py` | D-algorithm ATPG and structural steps |
| `sat_atpg.py` | SAT-based deterministic ATPG (stuck-at + LOC) |
| `loc_atpg.py` | Launch-on-Capture transition-fault ATPG |
| `reporter.py` | Interactive HTML dashboard |
| `ai.py`, `ai_analyzer.py` | Optional AI coverage analysis |
| `bench2rtl.py`, `itc2rtl.py`, `all2rtl.py` | ISCAS-89 / ITC-99 `.bench` → structural Verilog converters |
| `ISCAS89/`, `ITC-99/` | Benchmark netlists (`.bench`) |
| `DOCUMENTATION.md` | Full documentation (flow details, algorithms, metrics) |

Run artifacts (`*_struct.v`, `*_scan.v`, `*.log`, `*_report.html`) are
generated per design next to the input file. This repository includes the
artifacts from full ISCAS-89 / ITC-99 benchmark runs as reference results.

## Known Limitations

AutoDFT is an educational / research tool, not a replacement for commercial
ATPG. Its honest limitations:

- **Structural netlists only.** The parser handles gate-level structural
  Verilog of the style produced by the included converters (`assign`
  expressions + simple flip-flop `always` blocks). Behavioral RTL, module
  hierarchy, and the full IEEE-1364 language are not supported.
- **Single clock domain, single scan chain, full scan.** Multi-clock designs
  fail DRC (DRC-006) and would need separate chains per domain. There is no
  partial scan and no test compression (EDT) — scan test time scales with FF
  count.
- **Limited fault models.** Single stuck-at and transition faults only.
  Transition ATPG is Launch-on-Capture only (no Launch-on-Shift); there are
  no path-delay, bridging, IDDQ, or cell-aware models.
- **Optimistic equivalence crediting.** When a representative fault is
  detected, every fault in its equivalence class is credited via fault
  collapsing. Equivalence chains that cross fanout branches can over-credit
  coverage relative to fault-by-fault simulation of the original
  (uncollapsed) list.
- **Structural detection steps are not simulation-verified.** The FF
  scan-shift test (Step A) and PI observability check (Step B) mark faults
  detected by structural argument, unlike the pattern-based phases which are
  confirmed by fault simulation.
- **The D-algorithm contributes little on large sequential circuits.** Its
  backward justification frequently fails on reconvergent fanout (zero
  detections on b20/b21); the SAT engine does the deterministic heavy
  lifting in practice.
- **Pure-Python performance.** Large benchmarks take substantial runtime
  (the SAT phase is capped at 1 hour and aborted faults are counted as
  undetected — b20/b21 each had ~2,000 aborts, so their reported coverage is
  a lower bound). Commercial tools are orders of magnitude faster.
- **No tester-format pattern export or compaction.** Patterns are reported
  in logs and the HTML dashboard but are not written out as STIL/WGL, and no
  static/dynamic pattern compaction is performed.
- **AI analysis needs a specific endpoint.** `--ai` targets a Claude API
  service and is off by default; the rest of the flow runs fully offline.

## Documentation

- **[IMPLEMENTATION.md](IMPLEMENTATION.md)** — in-depth implementation guide
  ([PDF](AutoDFT_Implementation.pdf)): DFT theory from first principles connected
  to the exact code — scan insertion, DRC, fault collapsing (equivalence/dominance),
  the bit-parallel event-driven fault simulator, backward justification (BFS),
  the D-Algorithm, the CDCL SAT solver and CNF miter encoding, LOC transition
  ATPG, and coverage accounting — with verbatim evidence from the benchmark logs.
  Written so a student new to DFT can follow every step.
- **[DOCUMENTATION.md](DOCUMENTATION.md)** — user-level flow description,
  CLI usage, coverage definitions, and report walkthrough
  (also available as [AutoDFT_Documentation.pdf](AutoDFT_Documentation.pdf)).

## License

MIT — see [LICENSE](LICENSE).
