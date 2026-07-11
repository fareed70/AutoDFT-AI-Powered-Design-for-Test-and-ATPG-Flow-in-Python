# AutoDFT — AI-Powered DFT Flow Automation

AutoDFT is a Python-based Design-for-Test (DFT) automation tool. It takes an RTL
Verilog design, inserts a scan chain, runs design rule checks, generates a
stuck-at fault list, and performs multi-stage ATPG (random, D-algorithm, and
SAT-based) plus LOC transition-fault ATPG. Results are reported in the terminal
and as an interactive HTML dashboard, optionally with an AI-generated coverage
analysis.

Repository: <https://github.com/fareed70/AutoDFT-AI-Powered-Design-for-Test-and-ATPG-Flow-in-Python>

---

## 1. Quick Start

```bash
# Single design
python3 main.py --input design.v

# More random patterns + AI analysis + open the HTML report
python3 main.py --input design.v --patterns 1000 --ai --open

# Multiple designs (batch mode)
python3 main.py --input d1.v d2.v d3.v --patterns 500

# Batch from a file (one design path per line)
python3 main.py --batch designs.txt --patterns 500
```

### Command-Line Options

| Option | Default | Description |
|---|---|---|
| `--input` | — | Input RTL Verilog file(s) — one or more designs |
| `--batch` | — | Text file containing one design path per line |
| `--output` | auto | Output HTML report (auto-named per design in batch mode) |
| `--patterns` | 200 | Number of random ATPG patterns |
| `--backtracks` | 50 | D-algorithm backtracks per fault |
| `--seed` | 42 | Random seed |
| `--ai` | off | Enable AI coverage analysis via AMD Genie |
| `--force` | off | Run ATPG even if DRC has critical violations |
| `--open` | off | Automatically open the HTML report in the default browser |

---

## 2. Flow Overview

The `main.py` pipeline executes these steps per design:

1. **Parse RTL** — `verilog_parser.py` extracts ports, wires/regs, flip-flops
   from clocked always blocks, combinational logic from assign statements, and
   gate primitives.
2. **Scan Insertion** — `scan_inserter.py` converts every D flip-flop to a scan
   flip-flop (SI pin + SE mux), chains them
   `scan_in → FF[0] → … → FF[N] → scan_out`, adds `scan_in`/`scan_enable`
   ports, and writes the scan-inserted Verilog.
3. **Scan DRC** — `scan_drc.py` validates the scan chain (connectivity,
   floating SI pins, scan-in reaches the first FF, scan-out from the last FF,
   and more). Critical violations stop the flow unless `--force` is given.
4. **Fault Modeling** — `fault_modeler.py` generates SA0/SA1 stuck-at faults on
   every net: primary inputs, primary outputs, internal wires, and FF outputs.
5. **Fault Collapsing** — `fault_collapse.py` shrinks the fault list using
   fault equivalence (identical test sets → keep one representative) and fault
   dominance before ATPG.
6. **ATPG** — staged test generation on the collapsed fault list:
   - *Random ATPG* (`atpg_random.py`) — fast, typically detects 60–80 % of
     stuck-at faults.
   - *D-Algorithm* (`d_algorithm.py` / `atpg_dalgo.py`) — targeted
     sensitization → propagation → justification for hard-to-detect faults.
   - *SAT-based ATPG* (`sat_atpg.py`) — deterministic generation for the
     remaining hard faults; every pattern is re-verified by the event-driven
     fault simulator, and faults with no test are **proven untestable**.
7. **LOC Transition ATPG** — `loc_atpg.py` runs Launch-on-Capture two-cycle
   tests for slow-to-rise (STR) and slow-to-fall (STF) transition faults.
8. **AI Analysis (optional)** — `ai_analyzer.py` sends the grounded fault
   categorization (already computed by the ATPG algorithms) to Claude via AMD
   Genie. The AI explains results; it never invents coverage numbers.
9. **Reporting** — `reporter.py` prints a colored terminal summary and writes a
   full interactive HTML dashboard.

---

## 3. Module Reference

### Flow driver

| Module | Purpose |
|---|---|
| `main.py` | CLI entry point; orchestrates the full DFT flow per design and supports batch mode. |

### Front-end / format converters

| Module | Purpose |
|---|---|
| `verilog_parser.py` | Parses behavioral RTL Verilog: module/ports, wire & reg declarations (with bit widths), flip-flops from clocked always blocks, assigns, gate primitives. |
| `bench2rtl.py` | Converts ISCAS `.bench` netlists (ISCAS'85 combinational and ISCAS'89 sequential incl. DFF) to RTL Verilog. |
| `itc2rtl.py` | Converts ITC-99 behavioral Verilog (comma sensitivity lists, complex resets, etc.) to AutoDFT-compatible structural RTL. |
| `all2rtl.py` | Universal converter — auto-detects any supported input format and produces ISCAS-style structural Verilog. |

### Scan infrastructure

| Module | Purpose |
|---|---|
| `scan_inserter.py` | Scan chain insertion: DFF → scan-FF conversion, chaining, new ports, scan-inserted Verilog generation. |
| `scan_drc.py` | Scan design rule checks (DRC-001 chain connectivity, DRC-002 floating SI pins, DRC-003 scan-in reaches first FF, DRC-004 scan-out from last FF, …). |

### Fault modeling

| Module | Purpose |
|---|---|
| `fault_modeler.py` | Generates the SA0/SA1 stuck-at fault list over all nets. |
| `fault_collapse.py` | Fault collapsing via equivalence and dominance to reduce ATPG workload. |

### Simulation engines

| Module | Purpose |
|---|---|
| `circuit_sim.py` | Reference gate-level simulator: evaluates combinational logic, captures FF next state, injects SA0/SA1 faults, compares good vs. faulty outputs. |
| `fast_sim.py` | High-performance simulator: pre-compiles Verilog expressions to Python bytecode and renames nets to valid identifiers for direct evaluation. |
| `parallel_sim.py` | Bit-parallel (64 patterns per machine word) + multiprocessing fault simulation for large designs. |

### ATPG engines

| Module | Purpose |
|---|---|
| `atpg_random.py` | Random-pattern ATPG; first-pass detection of the easy faults. |
| `atpg_dalgo.py` | Simplified D-algorithm applied to faults left after random ATPG (activate → propagate → justify). |
| `d_algorithm.py` | D-algorithm ATPG for scan-based designs (sensitization, propagation, justification with backtracking). |
| `sat_atpg.py` | SAT-based deterministic ATPG; finds a verified pattern or proves the fault untestable. |
| `loc_atpg.py` | Launch-on-Capture ATPG for STR/STF transition faults using two-cycle tests. |
| `atpg_controller.py` | Fast structural fault analysis for very large designs (> 200 flip-flops) where full simulation is too slow. |

### Analysis & reporting

| Module | Purpose |
|---|---|
| `ai_analyzer.py` / `ai.py` | AI coverage analysis via Claude (AMD Genie). Only explains grounded, tool-computed results. |
| `reporter.py` | Colored terminal summary + interactive HTML dashboard. |

---

## 4. Supported Benchmarks & Input Formats

- **ISCAS'85** — combinational `.bench` netlists (AND, OR, NOT, NAND, NOR,
  XOR, XNOR, BUF/BUFF).
- **ISCAS'89** — sequential `.bench` netlists (adds DFF). The `ISCAS89/`
  directory contains converted structural Verilog, scan-inserted netlists, and
  per-design run logs / HTML reports (s5378, s9234, s35932, s38417, s38584, …).
- **ITC-99** — behavioral Verilog benchmarks, converted via `itc2rtl.py`
  (see the `ITC-99/` directory).
- **Plain RTL Verilog** — parsed directly by `verilog_parser.py`.

Use `all2rtl.py` to convert any mix of these formats automatically.

---

## 5. Fault Models

| Model | Meaning | Test method |
|---|---|---|
| SA0 | Net permanently stuck at logic 0 | Stuck-at ATPG (random → D-alg → SAT) |
| SA1 | Net permanently stuck at logic 1 | Stuck-at ATPG (random → D-alg → SAT) |
| STR | Slow-to-rise: 0→1 transition misses the capture edge | LOC two-cycle test |
| STF | Slow-to-fall: 1→0 transition misses the capture edge | LOC two-cycle test |

Coverage is only counted for faults **detected by true fault simulation** (or,
for SAT ATPG, patterns independently re-verified by the event-driven fault
simulator). Untestable faults are proven, not assumed.

---

## 6. Outputs

For each design `<name>.v` the flow produces:

- `<name>_scan.v` — scan-inserted structural Verilog.
- `<name>_report.html` — interactive dashboard: coverage summary, fault
  categories, pattern statistics, DRC results, and (with `--ai`) the AI
  coverage analysis.
- Terminal report — colored per-step summary.
- Run logs (`<name>_N.log`) when runs are captured.
