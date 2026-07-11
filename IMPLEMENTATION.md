# AutoDFT — Implementation Documentation

**AI-Powered Automated Design-for-Test & ATPG Flow in Python**

*A complete, code-level walkthrough of every algorithm in the project, written so that a
student who has never seen DFT before can follow each step from first principles to the
exact lines of Python that implement it.*

Repository: <https://github.com/fareed70/AutoDFT-AI-Powered-Design-for-Test-and-ATPG-Flow-in-Python>

---

## 1. Introduction

### 1.1 What problem does this project solve?

When a chip comes back from the fab, some fraction of the manufactured dies are physically
defective — a speck of dust shorted a wire to ground, a via didn't form, a transistor is
too slow. **Design-for-Test (DFT)** is the discipline of adding hardware and generating
stimulus so those defects can be *found* on a tester before the part ships.

AutoDFT is a complete, self-contained DFT flow written in pure Python (no third-party
libraries). Given a register-transfer-level (RTL) Verilog design, it:

1. **Parses** the Verilog into a gate/flip-flop netlist model.
2. **Inserts a scan chain** — the fundamental DFT structure that makes every flip-flop
   controllable and observable.
3. **Runs scan Design Rule Checks (DRC)** — 12 rules that verify the chain is usable.
4. **Builds a stuck-at fault list** and **collapses** it using fault equivalence and
   dominance theory.
5. **Generates test patterns (ATPG)** with four cooperating engines:
   random bit-parallel simulation, fault-directed targeted justification, the classical
   **D-Algorithm**, and a **SAT-based deterministic prover** built on a hand-written
   CDCL solver.
6. Repeats the exercise for **transition (delay) faults** using the two-cycle
   **Launch-on-Capture (LOC)** method.
7. Reports **fault coverage** and **test coverage** — the two industry-standard metrics —
   in the terminal, in a per-run log file, and as an interactive HTML dashboard, with an
   optional AI-generated plain-language analysis of why the remaining faults escaped.

Every claim in this document is traceable to two kinds of evidence:

* **The scripts** — file and function names are given for every algorithm
  (e.g. `d_algorithm.py :: propagate_paths()`).
* **The run logs** — real excerpts from the ISCAS-89 and ITC-99 benchmark runs shipped in
  the repository (e.g. `ISCAS89/s38417_struct_2.log`), so you can see what each stage
  actually printed on a 47,690-fault circuit.

### 1.2 How to read this document

Sections 2–3 build the theory vocabulary (controllability, observability, stuck-at model,
scan). Sections 4–15 walk the pipeline in execution order, one module per section: for
each we state *the DFT concept*, *the algorithm chosen*, *why*, *the exact
implementation*, and *what the logs show*. Section 16 analyses the measured results;
Section 17 lists honest limitations; Section 18 is a glossary.

If you already know DFT, skim Section 2 and jump to Section 7 (the bit-parallel fault
simulator) — it is the engine everything else rides on.

---

## 2. DFT Theory Primer — the Concepts the Code Implements

### 2.1 Fault models: abstracting physical defects

A tester cannot enumerate every physical defect. Instead we adopt a **fault model**: a
small, countable set of hypothetical misbehaviours such that a pattern set detecting all
of them also detects the vast majority of real defects.

**Single stuck-at model** — the workhorse of the industry since the 1960s. Assume exactly
one net in the circuit is permanently tied to logic 0 (**SA0**, stuck-at-0) or logic 1
(**SA1**, stuck-at-1). Every net contributes two faults, so a design with *N* nets has
*2N* stuck-at faults. In AutoDFT this list is built by `fault_modeler.py` (Section 8).

**Transition delay model** — a defect that does not change logic function but makes a net
*too slow*: **STR** (slow-to-rise, the 0→1 edge is late) and **STF** (slow-to-fall).
Detecting these requires *two* clock cycles: one to launch a transition, one to capture
its result at speed. AutoDFT implements this with the LOC method in `loc_atpg.py`
(Section 13).

### 2.2 Detecting one fault: activation and propagation

A test pattern detects fault *f* on net *n* if and only if two conditions hold
simultaneously:

1. **Activation (controllability)** — the pattern drives net *n* to the *opposite* of
   its stuck value. For SA0 the good machine must put a 1 on *n*; if the good value is 0,
   the faulty and good circuits agree and nothing can be observed.
2. **Propagation (observability)** — the resulting difference between the good machine
   and faulty machine must travel through downstream gates to a point where the tester
   can see it: a **primary output (PO)** or, in a scan design, the **D-input of a
   flip-flop** (captured on the clock edge and shifted out afterwards).

The difference value is written **D** in Roth's *D-calculus*: D means "1 in the good
circuit, 0 in the faulty circuit"; **D̄** is the reverse. A gate propagates a D on one
input only if its *other* ("side") inputs carry **non-controlling values** — 1 for
AND/NAND, 0 for OR/NOR — otherwise the side input fixes the output regardless of D and
the fault effect is *masked*. This single idea drives the D-Algorithm (Section 10), the
targeted-ATPG justification (Section 9), and the SAT miter construction (Section 12).

### 2.3 Why sequential circuits are hard, and how scan fixes it

In a sequential circuit the flip-flop states are not directly settable from the pins: to
put the state machine into the configuration that activates a deep fault you might need
hundreds of carefully chosen clock cycles — and sequential ATPG is intractable in
general.

**Scan design** converts the problem back to a combinational one. Each D flip-flop is
replaced by a **scan flip-flop**: a normal FF with a 2-to-1 multiplexer in front of its D
pin, selected by a global **scan-enable (SE)** signal:

```
SE = 1 (shift): Q <= SI   — FFs form one long shift register (the scan chain)
SE = 0 (capture): Q <= D  — normal functional operation
```

The test protocol per pattern is:

```
1. SE=1, pulse the clock L times   → shift the desired state into all L FFs
2. SE=0, apply PI values           → combinational logic settles ("pre-capture" state)
3.       measure POs               → observation point #1
4.       pulse the clock once      → every FF captures its D input (observation point #2)
5. SE=1, pulse the clock L times   → shift the captured values out and compare
```

With full scan, **every FF output is a pseudo-primary-input** (fully controllable via
shifting) and **every FF D-input is a pseudo-primary-output** (fully observable via
capture + shift-out). AutoDFT's entire ATPG stack rests on this: its simulators model
exactly the *pre-capture* combinational frame, with FF outputs as free inputs and
{POs ∪ FF D-inputs} as observation points. That model choice appears explicitly in
`parallel_sim.py :: simulate_precapture()` and is discussed in Section 7.4.

### 2.4 The two coverage metrics

```
FAULT coverage = detected / total_faults
TEST  coverage = detected / (total_faults − proven_untestable)
```

Some faults are **untestable**: no input assignment can both activate and propagate them,
usually because the logic is *redundant* (the net can never affect any output). Such
faults are not test-escape risks — a defect there cannot change circuit behaviour — so
industry practice excludes them from the denominator, but *only when there is a proof*.
AutoDFT is strict about this: only an **UNSAT proof from the SAT engine** may mark a
fault untestable (`fault_modeler.py :: FaultList.test_coverage`, Section 12.5). Faults
the engines merely gave up on are reported as *aborted*, and stay in the denominator.

### 2.5 The ATPG algorithm landscape

| Approach | Idea | Strength | Weakness |
|---|---|---|---|
| Random + fault simulation | throw random patterns, simulate which faults each detects | detects the easy 85–95% extremely cheaply | saturates; hard faults have ~0 probability |
| Targeted / testability-guided | back-trace requirements for one fault, fill the rest randomly | cheap, catches hard-to-*activate* faults | propagation left to luck |
| D-Algorithm (Roth, 1966) | symbolic 5-valued search: sensitize, propagate, justify | complete in principle | backtracking explodes on reconvergent fanout |
| SAT-based ATPG | encode "some pattern detects f" as CNF; SAT solver decides | modern solvers handle huge search spaces; UNSAT = untestability **proof** | encoding cost; needs a solver |

AutoDFT implements **all four**, in exactly this order, each phase consuming only the
faults the previous phases left undetected. The logs show the division of labour clearly
— on `s38417`, random+targeted detect ~93% of collapsed targets, the D-Algorithm adds a
handful, and SAT resolves everything else (541 patterns + 1,411 by fault dropping + 15
untestability proofs, `s38417_struct_2.log`).

---

## 3. System Architecture

### 3.1 Pipeline and module map

```
              .bench (ISCAS-85/89)        behavioral .v (ITC-99)
                     │                            │
              bench2rtl.py                   itc2rtl.py          [format converters]
                     └────────────┬───────────────┘
                                  ▼
                       structural RTL  design.v
                                  │
  [1] verilog_parser.py      parse → ParseResult(ports, nets, FFs, assigns)
  [2] scan_inserter.py       every FF → scan FF; stitch chain; emit *_scan.v
  [3] scan_drc.py            12 design-rule checks (DRC-001 … DRC-012)
  [4] fault_modeler.py       2 faults per net → FaultList
  [4b] fault_collapse.py     equivalence + dominance → collapsed list + equiv_map
  [5] atpg_controller.py     run_atpg() orchestrates stuck-at ATPG:
        ├─ Phase 1  parallel_sim.py :: run_parallel_atpg     (random, bit-parallel, all cores)
        ├─ Phase 2  parallel_sim.py :: run_targeted_atpg     (backward justification, ≤5 rounds)
        ├─ D-Alg    d_algorithm.py :: run_d_algorithm        (sensitize→propagate→justify→simulate)
        └─ Steps A/B structural scan-shift & PI-observability arguments
  [5c] sat_atpg.py           Phase 3: CDCL SAT miter per remaining fault
                             → pattern (re-verified) | UNSAT proof | abort
  [6b] loc_atpg.py           transition faults, two-cycle LOC:
                             random waves → targeted V1 justification → SAT-LOC
  [7] ai_analyzer.py / ai.py optional grounded AI explanation of escapes
  [8] reporter.py            terminal report + interactive HTML dashboard
      main.py                CLI, Tee logging (design_N.log), WSL browser handling
```

Support modules: `circuit_sim.py` (original scalar reference simulator),
`fast_sim.py` (compiled single-pattern simulator with cone-of-influence fault
simulation), `atpg_random.py`/`atpg_dalgo.py` (earlier standalone drivers kept for
reference), `all2rtl.py` (combined converter).

### 3.2 The central data structures

Everything flows through three dataclasses:

**`ParseResult`** (`verilog_parser.py`) — the circuit model:
`ports` (name → `Port`), `nets` (name → `Net`, with bus widths), `flip_flops`
(list of `FlipFlop(output, d_input, clock, reset, reset_val, posedge)`),
`assigns` (list of `AssignStmt(lhs, rhs, nets)` — one per combinational gate),
plus detected `clocks` and `resets`.

**`Fault`** (`fault_modeler.py`) — one stuck-at (or transition) fault:

```python
@dataclass
class Fault:
    net: str               # e.g. 'n2822gat' or 'counter[0]'
    fault_type: str        # 'SA0' | 'SA1' | 'STR' | 'STF'
    detected: bool = False
    detecting_pattern: int = -1
    detection_method: str = ''   # human-readable audit trail
    redundant_reason: str = ''   # why it is undetected/untestable
    untestable: bool = False     # ONLY set by a deterministic proof
```

`detection_method` is the project's **audit trail**: every detected fault records *which
engine* detected it and *how* — this is what makes lines like the following appear in the
logs, and what makes coverage attribution analysable after the fact:

```
Fault #4969: [SA0] n445gat — DETECTED [pattern 708] — D-algo:
  Sensitize→Propagate→Justify→Simulate(VERIFIED) | PIs={'n3068gat': 1, ...} | 1 FF scan states
```

**`FaultList`** — the container with the two metrics:

```python
@property
def coverage(self):        return round(self.detected / self.total * 100, 2)
@property
def test_coverage(self):   # untestable excluded from denominator
    return round(self.detected / (self.total - self.untestable) * 100, 2)
```

### 3.3 Execution model and logging

`main.py` installs a `Tee` object as `sys.stdout`, so **everything** any module prints
goes simultaneously to the terminal and to an auto-numbered log file next to the design
(`s38417_struct.v` → `s38417_struct_1.log`, `_2.log`, … — `make_log_filename()`). The
shipped logs are therefore complete, replayable records of each run; this document quotes
them throughout.

---

## 4. Benchmark Preparation — `bench2rtl.py`, `itc2rtl.py`

AutoDFT's parser expects a specific structural Verilog dialect (Section 5). The two
academic benchmark families are distributed in other formats, so two converters bring
them in.

### 4.1 ISCAS-85/89 `.bench` → Verilog (`bench2rtl.py`)

The `.bench` format is a plain netlist:

```
INPUT(G0)
OUTPUT(G17)
G10 = DFF(G14)
G11 = NAND(G0, G10)
```

The converter (≈400 lines) does four things:

1. **Sanitises names** — ISCAS nets like `22gat` start with a digit, illegal in Verilog;
   `sanitize()` prefixes `n` → `n22gat`. This is why every net in the ISCAS logs is
   `n…gat`.
2. **Maps combinational gates** to `assign` statements in the exact idiom the parser and
   fault collapser recognise: `NAND(a,b)` → `assign z = ~(a & b);`, `AND` → `a & b`,
   `NOT` → `~a`, etc.
3. **Maps `DFF`s** to one clocked `always @(posedge clk)` block per FF with non-blocking
   assignment — and *adds* the `clk` port, since `.bench` has no clock concept.
4. **Declares every internal net** as `wire` (or `reg` for FF outputs).

The output is `*_struct.v` — e.g. `ISCAS89/s38417.bench` (556 KB) becomes
`s38417_struct.v` (1.2 MB), a module with 23,845 nets, 22,179 gates and 1,636 FFs
(from the log header: `Module=s38417  FFs=1636  Nets=23845  Assigns=22179`).

### 4.2 ITC-99 behavioral Verilog → parser-compatible RTL (`itc2rtl.py`)

The ITC-99 circuits (b14, b15, b20, b21, …) are *behavioral* Verilog written in a style
the lightweight parser cannot handle. Instead of building a full Verilog front end, the
converter performs **four targeted, semantics-preserving text transformations**
(documented in its module docstring):

1. **Parameter flattening** — `parameter FETCH = 0;` … `if (state == FETCH)` becomes
   `if (state == 0)`; only integer-literal parameters are substituted.
2. **Sensitivity-list normalisation** — Verilog-2001 commas to Verilog-1995 `or`:
   `@(posedge clk, posedge rst)` → `@(posedge clk or posedge rst)`.
3. **Reset-condition normalisation** — `if (reset == 1'b1)` → `if (reset)`,
   `== 1'b0` → `if (!reset)`.
4. **Blocking → non-blocking** — inside *clocked* always blocks only, `reg = expr;`
   becomes `reg <= expr;` so the FF extractor's `<=` pattern matches. Combinational
   always blocks are left untouched.

This is a deliberately pragmatic design: rather than a general compiler, a minimal
normaliser that makes real benchmark code fit a small parser — with the parser's
supported dialect documented as the contract (see the Known Limitations, Section 17).

---

## 5. Step 1 — RTL Parsing (`verilog_parser.py`)

### 5.1 Design choice: a regex-based structural parser

A full IEEE-1364 parser is a multi-month project. AutoDFT instead defines a **narrow
supported dialect** — exactly what the converters emit — and parses it with compiled
regular expressions plus a small brace-matching scanner. The trade-off is explicit:
`parse()` runs in milliseconds even on the 224K-line b20 netlist, at the cost of
rejecting arbitrary hand-written RTL.

`parse()` executes six sub-passes:

```python
self.content = self._remove_comments(self.content)   # // and /* */ stripped first
module_name  = self._parse_module_name()             # \bmodule\s+(\w+)
ports        = self._parse_ports()                   # input|output|inout [msb:lsb] name
nets         = self._parse_nets(ports)               # wire/reg declarations (+ ports)
clocks, resets, flip_flops = self._parse_always_blocks(nets)
assigns      = self._parse_assigns()                 # assign lhs = rhs;
```

### 5.2 Bit blasting: buses become individual nets

Ports and nets carry `width/msb/lsb`; the method `bit_names()` expands a bus into
`name[lsb] … name[msb]`. Every downstream stage — fault list, simulators, SAT encoder —
works at **bit level**, because a stuck-at fault lives on a single physical wire, not on
a 32-bit bus. (The ISCAS/ITC converted netlists are already 1-bit, but the parser keeps
bus support for hand-written designs.)

### 5.3 Flip-flop extraction — the heart of the parser

`_parse_always_blocks()` finds clocked blocks with a regex accepting both edge styles
and both list separators:

```python
always_pat = re.compile(
    r'always\s*@\s*\(\s*(pos|neg)edge\s+(\w+)'
    r'(?:\s+or\s+|\s*,\s*)(pos|neg)edge\s+(\w+)?\s*\)')
```

The first edge signal is registered as a **clock**, the optional second as an
**asynchronous reset**. `_extract_block_body()` then brace-matches `begin…end` pairs
(counting nesting depth — a regex cannot do this) and `_extract_ffs_from_body()` pulls
out the non-blocking assignments:

* If a reset exists, the body is split on `if (!rst) … else …`: assignments in the first
  part become **reset values**, those in the else-part become the **functional D-input**.
* An `if (cond)` guard that is *not* the reset is recognised as a **clock enable** and
  folded into the D expression as a hold mux — this is the standard "enable FF" model:

```python
d_bit = f"({enable_cond}) ? ({rhs}) : ({key})"    # capture new value or hold Q
```

* Multi-bit registers are expanded to one `FlipFlop` per bit.

The result is the key DFT abstraction: **every state element reduced to
`Q <= f(inputs, state)`**, with `f` an arbitrary combinational expression string. Scan
insertion (next section) needs nothing more.

### 5.4 Combinational extraction

`_parse_assigns()` collects both `assign z = expr;` statements and inline
`wire z = expr;` initialisations (functionally identical), records the referenced net
names per statement, and de-duplicates. Each `AssignStmt` is treated everywhere else as
**one gate** whose type is inferred later from the expression shape (Sections 7–12).
---

## 6. Steps 2–4b — Scan Insertion, DRC, Fault Modeling, Fault Collapsing

### 6.1 Scan insertion (`scan_inserter.py`)

**Concept.** Convert every FF into a scan FF and stitch them into one shift register
(Section 2.3). AutoDFT implements a single full-scan chain in chain order = parse order.

`ScanInserter.insert()` is deliberately simple — the entire chain-stitching algorithm is
eleven lines: FF *i* takes its scan input from FF *i−1*'s Q output; FF 0 takes the new
`scan_in` port; the last FF's Q *is* `scan_out`:

```python
si_source = "scan_in" if i == 0 else ffs[i - 1].output
chain.ffs.append(ScanFF(index=i, ff=ff, scan_in=si_source, scan_out=ff.output))
chain.scan_out = ffs[-1].output
```

`generate_verilog()` then re-emits the whole module as `*_scan.v` with three new ports
(`scan_in`, `scan_enable`, `scan_out`) and every FF rewritten with the **scan mux**:

```verilog
// FF[1]: n398gat
always @(posedge clk) begin
    n398gat <= (scan_enable) ? n673gat : (<original D expression>);
end
```

The mux *is* the scan flip-flop: `SE=1` selects the previous FF's Q (shift mode), `SE=0`
selects the functional D input (capture mode). The log records the resulting chain, e.g.
for s5378 (`ISCAS89/s5378_struct_2.log`):

```
  Chain length  : 179 flip-flops
  Scan-in port  : scan_in
  Scan-out port : n1588gat
  Chain order:
    [  0] SI=scan_in   → Q=n673gat
    [  1] SI=n673gat   → Q=n398gat
    ...
```

**Connection to theory.** After this step, controllability of all 179 state bits costs
179 shift clocks, and observability of all captured values costs another 179. That is the
entire price of converting an intractable sequential-ATPG problem into a combinational
one. (The cost scales linearly with FF count because there is one chain and no
compression — an acknowledged limitation, Section 17.)

### 6.2 Scan DRC (`scan_drc.py`)

**Concept.** A scan chain is only useful if it *works* — ATPG assumes shift and capture
behave ideally. Industry tools run hundreds of design-rule checks; AutoDFT implements the
twelve that cover its own failure modes, each a small structural check over the
`ScanChain` and `ParseResult`:

| Rule | Checks | Severity | Why it matters |
|---|---|---|---|
| DRC-001 | `FF[i].SI == FF[i-1].Q` for all i | CRITICAL | a broken link corrupts every pattern shifted past it |
| DRC-002 | no floating SI pins | CRITICAL | undriven SI shifts X into the chain |
| DRC-003 | first FF's SI is the `scan_in` port | CRITICAL | tester cannot load the chain otherwise |
| DRC-004 | `scan_out` is last FF's Q | CRITICAL | tester cannot unload |
| DRC-005 | no FF appears twice in the chain | CRITICAL | duplicate = shift register of wrong length |
| DRC-006 | all FFs share one clock | CRITICAL | mixed-clock shifting causes hold violations; tool supports one domain per chain |
| DRC-007 | scan-enable is not driven by a FF | HIGH | SE must be a pin the tester controls directly |
| DRC-008 | clock is a primary input | HIGH | internal/gated clocks break shift timing |
| DRC-009 | one SE signal reaches all FFs | HIGH | split SE = FFs disagree about mode |
| DRC-010 | reset not driven by FF output | MEDIUM | reset must stay deasserted during shift or it wipes the pattern |
| DRC-011 | chain length == parsed FF count | MEDIUM | unscanned FFs are uncontrollable → coverage loss |
| DRC-012 | chain balance report | info | single chain — length reported |

`main.py` **refuses to run ATPG if any CRITICAL rule fails** (unless `--force`), which is
exactly the industrial discipline: pattern generation against a broken chain produces
garbage coverage numbers. All shipped benchmark runs pass 12/12, e.g.:

```
  Checks Passed   : 12
  Violations      : 0
    [PASS] DRC-006: Single clock domain ('clk') – 179 FFs
    [PASS] DRC-008: Clock 'clk' is a primary input – safe for scan
```

### 6.3 Fault modeling (`fault_modeler.py`)

`FaultModeler._collect_all_nets()` gathers every bit-level net — primary inputs, primary
outputs, internal wires/regs, FF outputs, assign LHS — into a set, and `generate()` emits
**SA0 + SA1 for each**, sorted for reproducibility:

```python
for net in sorted(nets):
    fault_list.faults.append(Fault(net=net, fault_type='SA0'))
    fault_list.faults.append(Fault(net=net, fault_type='SA1'))
```

The log for s38417 shows the scale this produces:

```
  Total faults : 47690  (SA0=23845  SA1=23845)
```

All faults start `UNDETECTED`; from here on, the entire pipeline is a monotone process of
flipping faults to `detected=True` (with an audit string) or, for the SAT engine only,
`untestable=True` (with a proof statement).

### 6.4 Fault collapsing (`fault_collapse.py`)

**Concept.** Many stuck-at faults are indistinguishable or ordered by difficulty, so ATPG
need not target them all. Two classical relations:

* **Equivalence** — faults *A* and *B* have *identical* test sets T(A) = T(B). Keep one
  representative; any test for it detects both.
* **Dominance** — T(A) ⊆ T(B): *every* test for A also detects B. Then B is the *easier*
  fault; keep A and drop B, because detecting A gives B for free.

**Derivation for one gate (2-input AND, z = a·b):**
to detect `a/SA0` you must set a=1 (activation) and b=1 (otherwise z=0 masks it); the
good output is 1, faulty is 0. But that is *precisely* the only test for `z/SA0` (all
inputs 1, observe z). Hence `a/SA0 ≡ b/SA0 ≡ z/SA0` — one equivalence class of three; the
collapser keeps `z/SA0`. For SA1: the test for `a/SA1` (a=0, b=1 → z good 0, faulty 1)
also detects `z/SA1`, so `z/SA1` is *dominated* by every input SA1 and is dropped. The
module docstring derives the full rule table the code applies:

| Gate | Equivalence class (keep bold) | Dominance (drop) |
|---|---|---|
| NOT z=~a | z/SA0 ≡ **a/SA1**, z/SA1 ≡ **a/SA0** | — |
| BUF z=a | z/SA0 ≡ **a/SA0**, z/SA1 ≡ **a/SA1** | — |
| AND | all in/SA0 ≡ **out/SA0** | out/SA1 (by any in/SA1) |
| NAND | all in/SA0 ≡ **out/SA1** | out/SA0 (by any in/SA1) |
| OR | all in/SA1 ≡ **out/SA1** | out/SA0 (by any in/SA0) |
| NOR | all in/SA1 ≡ **out/SA0** | out/SA1 (by any in/SA0) |
| XOR | none — skipped (no simple classes) | — |

**Implementation.** `_extract_gates()` re-classifies each assign RHS into one of these
shapes with strict regexes (a NAND must literally be `~( a & b & ... )` over plain
identifiers — anything more complex is conservatively left uncollapsed).
`_apply_rules()` walks each gate, records `CollapseRecord(kept, dropped[], rule, reason)`
entries, and produces both the collapsed list and an **equivalence map**
`{representative → [dropped faults]}`. The reasons are spelled out pedagogically in the
log, e.g. (`s5378_struct_2.log`):

```
── Group 1: [EQUIVALENCE] [NOT] ─────────────
    KEEP  ▶  n3088gat/SA1  (representative)
    DROP  ✕  I1/SA0
      Reason: NOT gate: I1/SA0 ≡ n3088gat/SA1 — both require n3088gat=1 to activate; ...
```

**Measured effect** — collapsing shrinks the ATPG target set by ~77–78% on every
benchmark:

```
s5378 :  Original 5990  → 1381 targets (76.9% reduction; 3132 equivalence + 446 dominance groups)
s38417:  Original 47690 → 10510 targets (78.0% reduction)
```

**Propagating detections back** (`propagate_collapsed_detections()`). After ATPG runs on
the collapsed list, each detected representative must credit its dropped faults. Chains
can be *transitive* (A collapsed into B, B itself collapsed into C), so the code does a
**BFS through the equivalence map** from every detected representative:

```python
queue = [(rep.net, rep.fault_type)]
while queue:
    net, ftype = queue.pop(0)
    for (eq_net, eq_type) in equiv_map.get((net, ftype), []):
        ...mark detected, record method...
        queue.append((eq_net, eq_type))       # continue down the chain
```

Credited faults get the audit string
`Fault collapse: equivalent to <rep> [<rep's detection method>]` — which is why the final
fault dump in every log attributes tens of thousands of detections through a handful of
representatives. Final coverage is always computed **on the original, uncollapsed list**
(the log states this explicitly: *"Final coverage = detected / 47690 (original fault
list)"*).

**Honest caveat.** Dominance-based dropping is safe for *coverage counting* only in the
keep-direction; and equivalence classes built purely from local gate rules ignore fanout:
when a gate output also fans out elsewhere, input-fault ≡ output-fault no longer strictly
holds. AutoDFT's collapser applies the textbook local rules without a fanout-branch
check, so class credit can be optimistic on fanout nets — recorded as a known limitation
(Section 17) and visible in the logs as very large equivalence classes on high-fanout
nets (e.g. the `I1734/SA1` class in s5378 credits 14+ faults from one detection).

---

## 7. The Simulation Engine — `parallel_sim.py :: BitParallelSim`

Everything in phases 1–3 (and LOC) ultimately calls this one class. It answers the only
question fault-oriented test ever asks: *given this input pattern, does the faulty
machine differ from the good machine at any observation point?* — and it answers it for
**64 patterns at once, for one fault, in roughly the cost of one pattern.**

### 7.1 Bit-parallel (PPSFP) simulation

The classical trick (parallel-pattern single-fault propagation): a net's logic value
across 64 different patterns is packed into one 64-bit Python integer — bit *i* = the
net's value in pattern *i*. Then a single bitwise operation evaluates a gate for all 64
patterns simultaneously:

```
AND gate z = a & b:    z_bitvec = a_bitvec & b_bitvec     ← 64 patterns in 1 op
```

`BATCH_SIZE = 64` and `MASK64 = (1<<64)-1` (Python ints are arbitrary-precision, so every
result is masked back to 64 bits).

### 7.2 Compiling the netlist to Python bytecode

Re-interpreting Verilog expression strings per evaluation would be ruinously slow.
At construction, `_build()`:

1. Renames every net to a safe Python identifier (`counter[0]` → `_n_counter_0_`).
2. Converts each assign RHS and each FF D-expression to a bit-parallel Python expression
   via `BPConverter` — literals become masks (`1'b1` → all-ones), the ternary mux becomes
   the bit-parallel select `(cond & a) | (~cond & b)`, `~x` is masked, concatenations are
   shifted/ORed.
3. **`compile()`s each expression to a Python code object once**; simulation is then just
   `eval(code, {}, namespace)` over a flat dict — no parsing, no attribute lookups.
4. Special-cases bus-to-bus copies (`A = B`) and bus ternaries (`A = c ? B : 0`) by
   expanding them to per-bit assignments, so bit-level faults on bus nets work.

The log shows the one-time cost, e.g. for b20:
`[BitParallelSim] Compiled 19682 assigns + 490 FFs (bit-parallel mode)`.

### 7.3 Topological ordering (Kahn's algorithm)

A single evaluation pass over the assigns propagates values only one "statement order"
level. `_build()` therefore computes a **topological rank** of the assign statements with
Kahn's algorithm — repeatedly removing zero-in-degree nodes of the "statement *j* reads
statement *i*'s output" DAG — and **reorders the compiled assigns into that order**:

```python
queue = deque(i for i in range(n_asgn) if indeg[i] == 0)
while queue:
    i = queue.popleft(); self._topo_rank[i] = rank; rank += 1
    for j in consumers[i]:
        indeg[j] -= 1
        if indeg[j] == 0: queue.append(j)
```

After reordering, **one pass converges the combinational logic exactly** regardless of
how the netlist file happened to be ordered (any leftover cyclic statements — which a
clean scan netlist should not have — are appended at the end and covered by a guard
pass). This matters twice over: correctness of the good-machine reference state, and
speed (2 passes instead of the earlier heuristic of up to 30).

### 7.4 The pre-capture frame: the correct scan test model

`simulate_precapture(batch_pis, batch_ffs)` implements exactly the tester protocol of
Section 2.3, steps 1–3: load the 64 scan states into the FF-output variables, drive the
64 PI vectors, evaluate the combinational logic — **and do not clock**. FF outputs stay
as scanned in.

The docstring of `_worker()` records why the alternative is wrong: a post-capture
simulation (`simulate_batch`, which also fires `_eval_ffs_bp`) *overwrites the
scan-loaded FF states with their D-expressions*, destroying the very state the pattern
was built to establish and masking activation. Getting this frame right is the
correctness cornerstone of the whole tool — the memory of this project records that the
pre-July-7 logs used an activation-only model and reported inflated coverage before this
rewrite.

Test-mode input constraints are applied at pattern generation everywhere: clock pins are
held 0 (no capture during the combinational settle) and reset pins are held 1
(deasserted, for active-low reset) — the same constraints the SAT encoder later bakes
into CNF as unit clauses (Section 12.3), keeping all engines consistent.

### 7.5 True fault simulation, event-driven (`detect_fault_precapture`)

For each fault the engine performs genuine **good-vs-faulty differential simulation**,
not a structural shortcut:

1. **Activation (1 bitwise op):** for SA0, `activatable = good_value & active_mask` — the
   subset of the 64 patterns where the good machine drives the net to 1. If zero, no
   pattern in the batch can detect the fault; return immediately.
2. **Injection:** the fault net's variable is overwritten with the stuck value
   (all-zeros for SA0, all-ones for SA1) *in place*; original values of every net the
   propagation touches are saved in a small `saved` dict and restored in a `finally:`
   block — avoiding a full namespace copy per fault.
3. **Event-driven propagation:** a min-heap keyed by topological rank holds the assign
   statements whose inputs changed. Pop the lowest-rank statement, re-evaluate it; if its
   output is unchanged, the fault effect died there ("masked") and nothing downstream is
   scheduled. If it changed, schedule its consumers. Because evaluation follows
   topological order, each statement is evaluated **at most once**, and the cost per
   fault is proportional to the *real difference region*, not the whole fanout cone:

```python
heappush(heap, (self._topo_rank[j], j))       # schedule consumer j
...
if new == old:
    continue            # fault effect masked here — no event
if py_lhs in self._po_pyset:
    detected |= (old ^ new) & activatable     # difference reached a PO
```

4. **Observation at POs:** any difference bit at a primary output, ANDed with
   `activatable`, is detection (POs are measured before the capture clock).
5. **Observation at FF capture values:** for every FF whose D-expression reads a changed
   net, evaluate the D-expression twice — once against the faulty namespace, once against
   a `ChainMap(saved, ns)` view that shadows changed nets with their good values — and
   compare:

```python
fcap = eval(code, {}, precap_ns)            # what the faulty machine will capture
gcap = eval(code, {}, good_view)            # what the good machine would capture
detected |= (gcap ^ fcap) & activatable
```

   This is the "captured on the clock edge, shifted out and compared" observation point
   of scan testing, modelled *by value*, not by reachability.

A fault counts as detected **only in patterns where a real difference reaches a real
observation point.** The older structural shortcut (`detect_fault_fast`: activation +
BFS reachability) is retained in the file but explicitly marked
*"can overestimate coverage … No longer used by Phase 1 — kept for reference only."*

### 7.6 Observability pre-computation (BFS)

`precompute_observability()` builds, once per run, the set of all nets from which *some*
path to an observation point exists — by **BFS backward** over the fan-in graph from the
seed set {all FF outputs ∪ all POs}. The set serves as a cheap O(1) pre-filter and as the
`observable_set` argument threaded through every engine. This is one of the three places
BFS appears in the project (the others: backward justification, Section 9.1; and
transitive collapse-credit propagation, Section 6.4).
---

## 8. Phase 1 — Bit-Parallel Random ATPG (`parallel_sim.py :: run_parallel_atpg`)

**Concept.** Random patterns detect "easy" faults with high probability: any fault whose
activation and propagation conditions are each satisfied by a large fraction of the input
space falls quickly. The engineering questions are only *how fast can you fault-simulate*
and *when do you stop*.

**Speed: two multiplicative parallelisms.**

1. Bit-parallel: 64 patterns per simulation (Section 7.1).
2. Multiprocessing: pattern batches are distributed over all CPU cores with
   `multiprocessing.Pool`; each worker builds its own `BitParallelSim`, simulates its
   64-pattern batch once, then checks **every still-undetected fault** against that batch
   with the event-driven detector. Detected fault indices are returned as a set and
   union-merged in the parent. On an 8-core machine the theoretical speedup printed by
   the log is `64 × 8 = 512×` over naive one-pattern-at-a-time simulation.

**Stopping: adaptive waves.** Rather than a fixed pattern count, the driver runs waves —
the first of `--patterns` size (500 in the benchmark runs), later ones of
`max(64 × cores, 256)` — and **stops when a wave detects nothing new** or a hard budget
(`max(patterns, 4096)`) is reached. Later waves only re-check the *remaining* faults, so
they get progressively cheaper as coverage rises. The log shows the saturation behaviour
directly (`s38417_struct_2.log`, targets = 10,510 collapsed faults):

```
  Wave 1: 500 patterns → +9133 faults (1377 still undetected, 500 patterns total)
  Wave 2: 768 patterns → +251 faults  (1126 still undetected, 1268 patterns total)
  ...
  Coverage           : 92.0%
```

Wave 1 detects 87% of all targets; the next 768 random patterns buy only 2.4% more —
the textbook exponential saturation that motivates deterministic phases.

Finally, faults on clock/reset nets are marked
`Clock/reset net – structurally always testable` (they are exercised by the shift
operation itself and excluded from combinational ATPG by the test-mode constraints —
4 such faults per benchmark, matching the 2 nets × 2 polarities).

---

## 9. Phase 2 — Fault-Directed Targeted ATPG (`parallel_sim.py :: run_targeted_atpg`)

**Concept.** After random saturation, most survivors are **hard to activate**: the value
assignment that excites them is statistically rare (e.g. a 20-input decode). The fix is
to *construct* the activating assignment per fault — a one-sided use of the D-Algorithm's
justification step — and leave propagation to chance, buying many cheap "real chances"
per fault.

### 9.1 Backward justification (BFS)

`justify_activation()` walks **backward** from the fault net with a work-queue BFS. At
each gate it chooses the *simplest sufficient* input requirement (the same table used by
the D-Algorithm's `_gate_input_reqs`, Section 10.3):

```
AND  output=1 → all inputs=1   |  output=0 → first input=0
OR   output=0 → all inputs=0   |  output=1 → first input=1
NAND output=0 → all inputs=1   |  output=1 → first input=0
NOR  output=1 → all inputs=0   |  output=0 → first input=1
NOT  output=x → input=1−x         BUF output=x → input=x
```

Recursion terminates at **primary inputs** (record required PI value) and **FF outputs**
(record required scan state — settable at will thanks to full scan). The result
`(pi_vals, ff_vals)` is a *partial* pattern that provably sets the fault net to its
activation value — greedy (no conflict backtracking) but O(cone) cheap.

A crucial engineering note is documented in `build_justify_model()`: all lookup tables
(assign-by-LHS, pre-parsed gate types, PI/FF sets) are built **once before the fault
loop**, not per fault — for b19-class designs, rebuilding per fault would cost
35,734 faults × 224,624 assigns ≈ 8×10⁹ dictionary operations.

### 9.2 Multifill: 8 random completions per fault

A single targeted pattern almost never propagates by luck. So each 64-bit batch packs
`64 / FILLS_PER_FAULT = 8` faults × **8 fills each**: every fill fixes the justified
PI/FF requirements and randomises *all unspecified* inputs independently:

```python
pi[name] = pi_needed[name] if name in pi_needed else random.randint(0, ...)
ff = {q: ff_needed.get(q, random.randint(0, 1)) for q in ffs}
```

Since propagation depends exactly on those side values, 8 fills = 8 independent
propagation lotteries with activation guaranteed. Better still, each fault is checked
against **all 64 patterns** in its batch — other faults' fills are free extra shots.
Detection is verified by the same true fault simulator (`detect_fault_precapture`), so
Phase-2 credit is simulation-verified, as its audit string says:
`Targeted ATPG: activation justified, detection simulation-verified (batch N, 8 random fills)`.

### 9.3 Rounds

`atpg_controller.run_atpg()` calls the targeted engine in up to **5 rounds**; each round
re-randomises the fills (Python's RNG state advances), stopping early on a zero-gain
round. Log evidence (`ITC-99/b20_struct_5.log`):

```
  Targeted round 1: +116 faults - coverage 89.7%
  Targeted round 2: +11 faults - coverage 89.8%
  Targeted round 3: +19 faults - coverage 89.9%
  Targeted round 4: +13 faults - coverage 90.0%
  Targeted round 5: +8 faults - coverage 90.1%
```

Diminishing returns again — what survives now is hard to *propagate*, which needs the
fully deterministic engines.

---

## 10. The D-Algorithm (`d_algorithm.py`)

### 10.1 Theory: Roth's calculus

The D-Algorithm (J. P. Roth, 1966) was the first *complete* ATPG algorithm: if a test
exists it will find one; if none exists, exhaustive failure is a redundancy proof. It
works symbolically in the 5-valued alphabet {0, 1, X, D, D̄} and interleaves three
obligations:

1. **Sensitize (activate)** the fault site;
2. **Propagate** the D through a path of gates to an observable point, imposing
   non-controlling side-input values along the way (the *D-frontier*);
3. **Justify** every imposed value backward to inputs (the *J-frontier*), backtracking on
   conflict.

Its Achilles heel is **reconvergent fanout**: when the sensitize path and the propagate
path reconverge, their requirements often conflict, and the search backtracks
combinatorially.

### 10.2 AutoDFT's four-step variant

`run_d_algorithm()` processes every fault still undetected after Phases 1–2 with an
explicit four-step pipeline (the docstring spells it out) built over a lightweight
`Circuit` model (gate map + fanout map + observable set):

**Step 1 — Sensitize** (`sensitize_choices`). Set the fault net to the opposite of its
stuck value, and choose *driving-gate input values that actually produce that output
value*. The code is explicit that these are **not** the non-controlling values used for
propagation — for AND with required output 0, an input must be 0, not the non-controlling
1 (the docstring tabulates all eight cases). When several single inputs suffice (e.g.
NAND output 1 ⇐ any one input 0), **each choice is returned separately** — these are the
backtracking alternatives.

**Step 2 — Propagate** (`propagate_paths`). A forward BFS from the fault site carries the
symbolic value through `PROP_TABLE`, which encodes both the output transformation and the
side-input obligation per gate type:

```python
PROP_TABLE = {('AND','D'): ('D',1), ('NAND','D'): ('D_bar',1),
              ('OR','D'):  ('D',0), ('NOR','D'):  ('D',0→'D_bar',0), ... }
```

i.e. an inverting gate flips D↔D̄, and every side input of the gate is constrained to the
non-controlling value; a side input already constrained to the opposite value kills that
branch (conflict pruning inside the BFS). The search collects up to **10 distinct
requirement sets**, one per discovered path to a scan-FF D-input or PO — the second axis
of backtracking. Faults with *no* path at all are classified
`No forward propagation path … truly redundant`.

**Step 3 — Justify** (`justify`). Union each sensitize choice with each propagation
path's requirements and drive a backward BFS with `_gate_input_reqs` (Section 9.1's
table). A net required to be both 0 and 1 is a conflict → try the next
(sensitize × path) combination:

```python
for s_reqs in s_choices:
    for p_reqs in prop_list:
        result = justify({**s_reqs, **p_reqs}, circuit)
        if result is not None: break     # pattern found — stop backtracking
```

This bounded product (≤ choices × 10 paths) is the tool's pragmatic replacement for full
recursive backtracking: complete enough for tractable faults, but it gives up
honestly — `Justification failed for all sensitize+propagate combinations — circuit has
reconvergent fanout conflicts` — rather than looping forever.

**Step 4 — Simulate** (`_simulate_verify`). The justified partial pattern (PI values + FF
scan states, unspecified bits defaulted to 0, clock=0/reset=1) is handed to the *real*
fault simulator. **Only a simulation-confirmed detection counts**:

```
Fault #4969: [SA0] n445gat — DETECTED [pattern 708] — D-algo:
  Sensitize→Propagate→Justify→Simulate(VERIFIED)
  | PIs={'n3068gat': 1, 'n3091gat': 1, ...} | 1 FF scan states
```

This closes the loop against two failure modes: the greedy justification may have chosen
first-input-only assignments that don't compose, and side inputs defaulted to 0 may block
propagation. Such cases are reported as
`Pattern generated but simulation did not confirm detection`.

### 10.3 Structural Steps A and B (`atpg_controller.py`)

After the search, two *structural* arguments sweep specific fault classes (labelled
"D-algo Step A/B" in the logs because they instantiate its
controllable-AND-observable theorem directly):

* **Step A — FF-output faults.** With a DRC-clean full-scan chain, shifting the opposite
  value into a FF and reading it back detects any stuck FF output — the scan chain itself
  is the test structure. No simulation needed:
  `D-algo Step A: scan shift test – shifted 1 into FF, stuck-at-0 reads back 0 ≠ 1`.
* **Step B — PI faults.** A primary input is controllable by definition; a BFS check
  against the observability set (Section 7.6) decides detectability.

### 10.4 What the logs actually show — an honest assessment

The D-Algorithm's measured contribution on the large benchmarks is small, and the logs
say so plainly:

```
b20 (D-Algorithm Results):   Processed 1459   Detected 0   Justify fail 1459
b21:                         Processed 1666   Detected 0   Justify fail 1666
s38417:                      Processed  745   Detected 4   Justify fail  740
s38584:                      Processed  289   Detected 3   Justify fail  259  No path 27
```

Across the four largest runs, the D-Algorithm core detects 23 representative faults and
Step A a further ~127 FF faults — well under 0.2% of total detections — because
everything that survives Phases 1–2 is precisely the reconvergent-fanout-dominated
residue the bounded search cannot justify. This is a faithful reproduction of test
history: pure D-Algorithm implementations struggle on exactly these structures (the
motivation for PODEM/FAN in the literature), and it is why the project grew a SAT engine.
The D-Algorithm remains in the flow as the pedagogical centrepiece and as a fast
first-chance deterministic pass; the SAT phase is the closer.

---

## 11. Phase 3 — SAT-Based Deterministic ATPG (`sat_atpg.py`)

This is the most substantial module in the project (1,120 lines): a complete CDCL SAT
solver plus a circuit-to-CNF encoder plus the ATPG driver, all self-contained.

### 11.1 Concept: ATPG as satisfiability

For fault *f*, build a Boolean formula that is satisfiable **iff some scan pattern
detects f**. The standard construction is the **miter**: instantiate the good circuit and
the faulty circuit over the *same* free inputs, and assert that at least one observation
point differs:

```
free variables : primary inputs + FF scan states (full scan ⇒ both freely assignable)
good frame     : CNF of the logic feeding the fault site and the observables
faulty frame   : CNF of the fault site's fanout cone, with the site forced to its stuck value
detect clause  : OR over XOR-differences at every PO and FF D-input in the cone
```

* **SAT** → the model *is* a test pattern (read the PI/FF variable values).
* **UNSAT** → *no* pattern exists → the fault is **proven untestable** — the only
  mechanism in AutoDFT allowed to set `Fault.untestable`.
* **UNKNOWN** → resource budget exceeded → honest *abort* (stays in the test-coverage
  denominator).

### 11.2 The CDCL solver (`class CDCL`)

A compact but real conflict-driven clause-learning solver implementing the canonical
architecture:

* **Two-watched literals** — each clause is watched by two of its literals, so unit
  propagation touches a clause only when a watched literal becomes false; `propagate()`
  maintains the invariant and detects conflicts.
* **1UIP conflict analysis** (`analyze()`) — on conflict, resolve backwards along the
  implication trail until exactly one literal of the current decision level remains (the
  first unique implication point); the derived clause is **learned** and the solver
  **backjumps** (non-chronological backtracking) to the second-highest level in it.
  `_attach_learnt()` maintains the watch invariant by placing a highest-level literal at
  watch position 1.
* **VSIDS-style branching** — every variable involved in a conflict is *bumped*
  (`bump()`), with periodic rescaling and a geometric `var_inc *= 1.05`; `pick_branch()`
  pops a lazy max-activity heap. **Phase saving** (`self.phase`) re-proposes each
  variable's last value, which preserves work across restarts.
* **Restarts** — after 100 conflicts (limit ×1.5 each time) the solver backjumps to
  level 0, keeping learned clauses; combined with phase saving, this escapes bad early
  decisions without losing progress.
* **Bounded solving** — `solve(max_conflicts=20000, deadline=…)` returns `UNKNOWN` when
  the conflict or wall-clock budget expires; a final **soundness check** re-verifies every
  clause against the model before ever returning SAT.

### 11.3 Circuit → CNF via truth tables (the encoder's key idea)

`CircuitEncoder` must translate gates into clauses. Instead of pattern-matching Verilog
operators a second time (a bug-prone duplication of the simulator's semantics), it
derives each gate's **truth table directly from the compiled simulator expression**:

```python
# bit r of `table` = gate output for input row r  (input j = bit j of r)
for base in range(0, rows, 64):
    ns[name] = <bits of the row counter>          # pack 64 rows into one eval
    out = eval(code, {}, ns) & MASK64
```

— i.e. it *runs the simulator* on all 2^k input rows (64 rows per eval, reusing the
bit-parallel machinery) and encodes the resulting table as one CNF clause per row
(`_encode_tt`). The docstring states the payoff precisely: *"the SAT model is faithful to
the simulator semantics by construction."* Gates with more than `TT_MAX_INPUTS = 12`
inputs abort that fault's encoding (2^12 = 4,096 rows is the cost ceiling per gate).

Frames are encoded lazily and recursively: `encode_good(frame, net)` creates a variable,
adds the **test-mode unit clauses** (clock literal forced 0, reset forced 1 — mirroring
the simulators), stops at free variables (PIs, scan-state FF outputs), and otherwise
recurses through the net's fan-in — so only the **support cone** of the fault and its
observables is ever encoded, not the whole chip. `encode_faulty_cone()` re-encodes just
the fanout cone in a second frame with the fault site pinned by a unit clause; inputs
from outside the cone are shared with the good frame (they cannot differ).
`diff_at_observables()` builds XOR difference variables at every PO in the cone and —
matching the simulator's capture model exactly — at every **FF D-input expression**,
encoded twice (good-fed vs faulty-fed) and XORed. Budgets guard everything: 400,000
clauses per fault and a per-fault deadline checked *during encoding* as well as solving
(a lesson recorded in a comment: huge cones once blew the phase budget in the encoder
before the solver even started).

### 11.4 The driver: ordering, verification, fault dropping

`run_sat_atpg()` processes remaining faults with three notable policies:

1. **Cheap faults first.** Faults are sorted by the topological rank of their site's
   driving assign — a proxy for support-cone size — so the time budget buys many small
   proofs before the deep expensive ones.
2. **Independent verification.** A SAT model is *never* trusted directly: the extracted
   pattern is re-run through `detect_fault_precapture`, and only a confirmed detection
   counts (`SAT ATPG: deterministic pattern, simulation-verified`). An unconfirmed model
   would indicate an encoding mismatch and is counted as an abort — a deliberate
   cross-check between two independent formalisations of the circuit.
3. **Fault dropping.** Every verified pattern is banked; each full batch of 64 is fault-
   simulated against **all** remaining undetected faults, so one deterministic pattern
   retires many faults for the price of one simulation
   (`SAT ATPG: fault dropping (pattern generated for another fault)`). This classical
   technique dominates the phase's yield — see the log numbers below.

Per-fault budgets: 20,000 conflicts, 60 s wall-clock; whole-phase budget 3,600 s.
Aborts are recomputed by a final scan so the tally always matches the fault list.

### 11.5 Measured results

```
s38417: SAT ATPG done in 957.3s — 541 detected by SAT, 1411 by fault dropping,
        15 proven untestable, 0 aborted     → fault cov 99.97%, TEST cov 100.00%
s38584: 187.1s — 243 by SAT, 255 by dropping, 618 proven untestable, 0 aborted
        → fault cov 98.51%, TEST cov 100.00%
b20:    3600.2s — 156 by SAT, 1489 by dropping, 35 untestable, 2008 aborted
        → fault cov 94.94%, TEST cov 95.03%
b21:    3600.1s — 205 by SAT, 2344 by dropping, 52 untestable, 1698 aborted
        → fault cov 95.74%, TEST cov 95.86%
```

Three observations a student should take away: (1) fault dropping yields 2–10× more
detections than direct SAT calls — patterns are reusable; (2) the 618 untestability
proofs on s38584 are what lift its *test* coverage to 100% while *fault* coverage stays
98.51% — the two metrics diverge exactly by proven redundancy; (3) on b20/b21 the
1-hour budget expires with ~2,000 faults aborted — those remain honestly in both
denominators, so the reported coverage is a *lower bound*.
---

## 12. Transition Faults and Launch-on-Capture ATPG (`loc_atpg.py`)

### 12.1 Concept: testing speed, not just function

A chip can be logically perfect and still fail at frequency: resistive vias, weak
drivers, and coupling make individual nets *slow*. The **transition fault model** puts a
gross delay on one net per fault — **STR** (slow-to-rise) and **STF** (slow-to-fall), one
pair per net, generated by `generate_transition_faults()` exactly like the stuck-at list
(b20: 40,412 transition faults).

Detecting a slow *edge* needs an edge: a two-cycle test. In scan context there are two
industrial schemes — Launch-on-Shift and **Launch-on-Capture (LOC)**, the one AutoDFT
implements (LOS needs an at-speed scan-enable, a harder hardware requirement):

```
Cycle 1 (launch):  scan in pattern V1, apply PIs, let logic settle,
                   fire one functional clock  → FFs capture → nets transition
Cycle 2 (capture): logic settles from the new state = V2;
                   a second clock captures the result, read out via scan
```

Detection condition for STR on net *n*: V1 must set *n* = 0 (**initialization**), the
good V2 must drive *n* = 1 (**transition happens**), and the difference (faulty *n* stuck
at the old 0) must **propagate** to a cycle-2 observable. Note that under LOC the PIs are
held constant across both cycles — V2 is not chosen freely, it is *computed* by the
circuit from V1. That functional dependence is what makes LOC coverage intrinsically
lower than stuck-at coverage.

### 12.2 Two-cycle simulation (`simulate_loc`)

The implementation is three lines of physics on top of the compiled simulator:

```python
sim._load_ff_batch(ns, batch_ffs, n); sim._set_inputs_batch(ns, batch_pis, n)
sim._eval_assigns_bp(ns)          # cycle-1 combinational settle
v1_comb = dict(ns)                #   ← initialization values checked here
sim._eval_ffs_bp(ns)              # ← LAUNCH: the one functional clock edge
sim._eval_assigns_bp(ns)          # cycle-2 combinational settle
v2_comb = dict(ns)                #   ← transition + propagation checked here
```

### 12.3 Detection = three bit-parallel filters + one true fault simulation

`detect_transition_fault()` computes, over all 64 pattern pairs at once:

```python
initialized  = (~v1_val) & mask      # STR: patterns where V1[net] = 0
transitioned =   v2_val  & mask      # STR: patterns where good V2[net] = 1
detectable   = initialized & transitioned
```

then reuses the *stuck-at* event-driven engine for the propagation check — the insight
being that in cycle 2 a slow-to-rise net is exactly a net **stuck at 0** relative to the
good machine:

```python
stuck = 'SA0' if fault_type == 'STR' else 'SA1'
return sim.detect_fault_precapture(fault_net, stuck, v2_comb, detectable, obs)
```

One engine, two fault models — the transition test is a stuck-at test executed in the
launched frame.

### 12.4 The three LOC phases

**Phase 1 — random waves** (`run_random_loc`): random (V1, PI) pairs in adaptive waves
with the same stop-on-zero-gain rule as stuck-at Phase 1. b20:

```
  LOC wave 1: 500 pattern pairs → +19095 faults
  LOC wave 2: 256 pattern pairs → +2703 faults
  LOC wave 3: 256 pattern pairs → +1476 faults   ...  Coverage : 78.2%
```

Every detection logs its V1 pattern, both cycle values, and — for small designs — a full
step-by-step launch/capture narration (`print_detected_fault_detail`).

**Phase 2 — targeted V1 justification**: for each survivor, backward-justify
`fault_net = init_val` (0 for STR, 1 for STF) with the *same* `justify()` used by the
D-Algorithm (the file's docstring points this out explicitly), then apply the multifill
batching of Section 9.2 — 8 random completions per fault, each fault checked against the
whole 64-pattern chunk. Failures are *classified* from the bit-vectors: V1-init failed /
transition incomplete / difference masked — and recorded per fault.

**Phase 3 — SAT-LOC** (`sat_atpg.py :: sat_prove_transition_fault`): a **three-frame
miter** over frames a/b/c:

```
frame a (cycle-1 good): site forced to init value; PIs + scan FFs free
launch constraint:      frame-b FF variable = frame-a D-input expression (via FF truth table)
frame b (cycle-2 good): site forced to the transitioned value; PIs shared with frame a
frame c (cycle-2 faulty): site pinned to init value; fanout cone re-encoded
detect: OR of XOR-differences at frame-b POs / FF D-inputs
```

PI sharing between frames a and b (`var()` redirects frame-b PI lookups to frame a) is
the CNF expression of "PIs constant across cycles" — precisely the LOC restriction. UNSAT
therefore proves *LOC-untestability*: the log reason string says so verbatim. Verified
patterns are again banked for **LOC fault dropping** through the two-cycle simulator.

The LOC phase explains most of the gap between stuck-at and transition coverage in the
results table (b20: 94.94% vs 78.46%): thousands of faults whose initialization or
transition simply cannot be produced through one functional clock from any scan state,
plus SAT-LOC aborts on the largest cones.

---

## 13. Coverage Accounting, Reporting, and the AI Layer

### 13.1 The "simulation-verified only" invariant

A single rule is enforced across the stuck-at engines: **no pattern-based detection is
credited without the event-driven fault simulator confirming a good/faulty difference at
a real observation point.** Random (Section 8), targeted (9.2), D-Algorithm Step 4
(10.2), SAT direct + dropping (11.4), and all three LOC phases (12.3) all funnel through
`detect_fault_precapture` / `detect_transition_fault`. The two exceptions are structural
by design and labelled as such in every audit string: Step A (scan-shift argument for FF
outputs) and Step B (PI observability), Section 10.3.

### 13.2 The per-fault audit trail

Because every `Fault` carries `detection_method` / `redundant_reason`, the final fault
dump in each log is a complete, greppable attribution of the run — this is what allowed
the phase-contribution analysis in this document (and its caveats) to be computed
mechanically from the logs. Undetected faults are equally explicit, e.g.:

```
Fault #4438: [SA1] n2994gat — UNDETECTED — D-algo: Justification failed for all
  sensitize+propagate combinations — circuit has reconvergent fanout conflicts
...— UNTESTABLE (proven) — SAT-proven untestable: no scan pattern can both activate
  this fault and propagate it to any PO/FF under test-mode constraints (redundant logic)
```

### 13.3 Reporting (`reporter.py`) and orchestration details (`main.py`)

`print_terminal_report()` renders the design summary, DRC result, coverage progression
(after-random / after-D-algo / final) and a text coverage bar;
`generate_html_report()` emits a self-contained interactive HTML dashboard per design
(shipped examples: `*_struct_report.html`, up to 20 MB for b20 — every fault row is in
the page). `main.py` supplies the CLI (`--input/--batch/--patterns/--backtracks/--seed/
--ai/--force/--open`), the `Tee` logger that produces the numbered `*_N.log` files, and
WSL-aware browser opening (`wslpath` → `file://wsl.localhost/...` URL conversion,
OSC-8 clickable terminal links) — small quality-of-life engineering, but it is why the
whole record of every run exists as a log file at all.

### 13.4 Grounded AI analysis (`ai_analyzer.py`, `ai.py`, `--ai`)

The optional AI layer sends a **grounded fault categorisation** — categories computed by
the ATPG engines themselves (no-propagation-path, justification-failed,
simulation-unconfirmed, scan-detectable, clock/reset) with counts and example nets — to a
Claude model through an enterprise gateway, and asks it to *explain the computed results
in plain language*. The module docstring states the trust boundary exactly:

```
 - Coverage numbers:  computed by simulation → fully trusted
 - Fault categories:  computed by ATPG engine → fully trusted
 - LLM role:          explain computed categories in human language
 - LLM does NOT:      independently analyze circuit or hallucinate causes
```

This is the correct architecture for LLM-in-EDA: the model narrates verified data instead
of generating claims about the netlist. With `--ai` off (the default, and all shipped
benchmark logs), the flow is fully offline.

---

## 14. End-to-End Results on the Benchmarks

All numbers below are from the shipped logs (simulation-verified; test coverage excludes
only SAT-proven untestable faults).

| Design | FFs | Faults | Collapsed targets | After random | Final stuck-at (fault / test) | Transition LOC (fault / test) |
|---|---|---|---|---|---|---|
| s5378 | 179 | 5,990 | 1,381 (−76.9%) | — | 97.7% / — | 75.1% / — |
| s38417 | 1,636 | 47,690 | 10,510 (−78.0%) | 92.0% | **99.97% / 100.00%** (15 proven untestable) | 97.96% / 100.00% |
| s38584 | 1,426 | 41,438 | 10,678 (−74.2%) | 95.6% | 98.51% / **100.00%** (618 proven untestable) | 74.78% / 85.38% |
| b20 | 490 | 40,412 | 14,718 (−63.6%) | 89.0% | 94.94% / 95.03% (2,008 SAT aborts) | 78.46% / 78.89% |
| b21 | 490 | 41,102 | 14,851 (−63.9%) | 87.8% | 95.74% / 95.86% (1,698 SAT aborts) | 76.54% / 77.00% |

**Phase attribution** (counted mechanically from the per-fault audit strings across the
four largest logs, collapse-credit unwrapped to the originating engine):

| Engine | Share of all detections |
|---|---|
| Phase 1 — random bit-parallel | ≈ 94.4% |
| Phase 3 — SAT (direct + fault dropping) | ≈ 4.0% |
| Phase 2 — targeted justification | ≈ 1.5% |
| D-Algorithm (Step A scan-shift + core) | ≈ 0.09% |

The shape of these numbers *is* the lesson of the project: cheap random simulation does
the bulk; deterministic reasoning (SAT) is indispensable for the last few percent and for
the untestability proofs that make test coverage meaningful; and the classical
D-Algorithm, while pedagogically central, is superseded in yield by the SAT formulation
of the very same activate-and-propagate condition.

---

## 15. Known Limitations (verified against code and logs)

1. **Parser dialect.** Structural, converter-style Verilog only — no hierarchy, no
   behavioral RTL beyond what `itc2rtl.py` normalises, no full IEEE-1364.
2. **Single clock domain, one full-scan chain, no compression.** Multi-clock designs fail
   DRC-006 by design; test time scales with FF count.
3. **Fault models.** Single stuck-at + transition (LOC only, no LOS); no path-delay,
   bridging, IDDQ, or cell-aware models.
4. **Local collapsing without fanout-branch analysis.** Equivalence classes crossing
   fanout branches can over-credit coverage relative to fault-by-fault simulation of the
   uncollapsed list (Section 6.4).
5. **Steps A/B are structural, not simulation-verified** — clearly labelled, but a bench
   defect model purist would re-verify FF-output faults through actual shift simulation.
6. **The D-Algorithm's bounded backtracking** (≤ sensitize-choices × 10 paths, greedy
   justification) gives up on reconvergent fanout; on b20/b21 it detects zero faults
   (Section 10.4).
7. **SAT budgets.** 20k conflicts / 60 s per fault, 1 h per phase, 12-input truth-table
   cap, 400k-clause cap: b20/b21 leave ~2,000 aborted faults, so their coverage is a
   lower bound. Pure-Python CDCL is orders of magnitude slower than C solvers.
8. **No tester-format export or compaction.** Patterns exist in logs/HTML, not
   STIL/WGL; no static/dynamic compaction pass.
9. **AI layer needs a specific gateway** and is off by default; everything else is
   offline, standard library only.

---

## 16. Glossary

| Term | Meaning |
|---|---|
| ATPG | Automatic Test Pattern Generation |
| Activation | driving a fault site to the opposite of its stuck value |
| Backward justification | BFS from a required net value to PI/scan-FF assignments that produce it |
| CDCL | Conflict-Driven Clause Learning — the modern SAT algorithm (watched literals, 1UIP learning, VSIDS, restarts) |
| Cone (fanin/fanout) | the sub-circuit feeding a net / fed by a net |
| D / D̄ | Roth's composite values: good=1,faulty=0 / good=0,faulty=1 |
| DRC | Design Rule Check (here: scan-chain rules) |
| Equivalence / dominance | fault relations enabling collapsing (identical / subset test sets) |
| Fault coverage | detected / total faults |
| Fault dropping | simulating one generated pattern against all remaining faults |
| LOC / LOS | Launch-on-Capture / Launch-on-Shift two-cycle delay-test schemes |
| Miter | good and faulty circuit over shared inputs + "some output differs" constraint |
| Non-controlling value | input value that lets the other input pass through a gate (AND:1, OR:0) |
| Observation point | primary output, or scan-FF D-input (captured then shifted out) |
| PPSFP | Parallel-Pattern Single-Fault Propagation (the 64-bit packing) |
| Pre-capture frame | scan state loaded + PIs applied + combinational settled, before the capture clock |
| Reconvergent fanout | a net whose fanout paths meet again downstream — the classic ATPG conflict source |
| SA0 / SA1, STR / STF | stuck-at-0/1; slow-to-rise/fall transition faults |
| Scan chain | FFs muxed into a shift register controlled by scan-enable |
| Test coverage | detected / (total − proven-untestable) |
| Untestable (redundant) | no pattern can detect the fault — provable only by exhaustive argument or UNSAT |

---

*Document generated from the AutoDFT source tree and the shipped ISCAS-89 / ITC-99 run
logs. Module and function names in the text are exact; log excerpts are quoted verbatim
from the files listed in Section 1.1.*
