"""
ai_analyzer.py — AI Coverage Analysis using Claude via AMD Genie

Sends GROUNDED fault categorization data (computed by actual ATPG algorithms)
to Claude AI. Claude explains results already computed — it does NOT speculate
about the circuit independently.

Trustworthiness principle:
 - Coverage numbers:        computed by simulation → fully trusted
 - Fault categories:        computed by ATPG engine → fully trusted
 - LLM role:               explain computed categories in human language
 - LLM does NOT:           independently analyze circuit or hallucinate causes

Fault categories sent to LLM (grounded in actual algorithm output):
  1. No propagation path — BFS confirmed no path from fault net to any FF/PO
  2. Justification failed — Sensitize+propagate requirements conflict (reconvergent fanout)
  3. Simulation failed — D-algorithm generated pattern, simulation did not confirm
  4. Scan-detectable — FF output faults detected via scan shift test (Step A)
  5. Clock/reset nets — Structurally untestable (expected)
"""

import os
import base64
from collections import defaultdict
from typing import Optional, List, Dict, Tuple
from fault_modeler import FaultList, Fault
from verilog_parser import ParseResult
from scan_drc import DRCReport

GENIE_CREDENTIALS_FILE = "/proj/verif_release_ro/genie-credentials/current/lib/credentials"
MODEL = "claude-sonnet-4-6"


def load_genie_env() -> bool:
    if not os.path.isfile(GENIE_CREDENTIALS_FILE):
        return False

    creds = {}

    with open(GENIE_CREDENTIALS_FILE) as f:
        for line in f:
            line = line.strip()
            if "=" in line and not line.startswith("#"):
                k, _, v = line.partition("=")
                creds[k.strip()] = v.strip()

    api_key_b64 = creds.get("GENIE_AMD_LLM_API_KEY", "")

    if not api_key_b64:
        return False

    api_key = base64.b64decode(api_key_b64).decode()

    os.environ["ANTHROPIC_BASE_URL"] = "https://llm-api.amd.com/Anthropic"
    os.environ["ANTHROPIC_API_KEY"] = "dummy"
    os.environ["ANTHROPIC_CUSTOM_HEADERS"] = (
        f"Ocp-Apim-Subscription-Key: {api_key}, user: {os.environ.get('USER', '')}"
    )

    os.environ["ANTHROPIC_DEFAULT_SONNET_MODEL"] = MODEL
    return True


# ── Fault Categorization (computed by ATPG, not by LLM) ─────────────────────

def categorize_faults(fault_list: FaultList) -> Dict[str, List[Fault]]:
    """
    Categorize every fault by the ACTUAL reason recorded during ATPG.
    These reasons come from the algorithm — not LLM speculation.

    Categories:
      detected_random    — found by random bit-parallel ATPG
      detected_targeted  — found by targeted/D-algorithm ATPG
      detected_scan      — found by FF scan shift test (Step A)
      detected_collapse  — found via fault collapse propagation
      detected_clock     — clock/reset net (structurally testable)
      no_path            — BFS confirmed no path to any observable
      justify_fail       — sensitize+propagate requirements conflict
      sim_fail           — pattern generated but simulation failed
      other_undetected   — any other undetected reason
    """

    cats: Dict[str, List[Fault]] = defaultdict(list)

    for f in fault_list.faults:
        if f.detected:
            m = f.detection_method.lower()

            if 'clock/reset' in m:
                cats['detected_clock'].append(f)

            elif 'fault collapse' in m:
                cats['detected_collapse'].append(f)

            elif 'scan shift' in m or 'step a' in m:
                cats['detected_scan'].append(f)

            elif 'targeted' in m or 'd-algo' in m or 'sensitize' in m:
                cats['detected_targeted'].append(f)

            else:
                cats['detected_random'].append(f)

        else:
            r = f.redundant_reason.lower()

            if 'no forward propagation' in r or 'no path' in r or \
               'no bfs path' in r or 'truly redundant' in r:
                cats['no_path'].append(f)

            elif 'justification failed' in r or 'conflict' in r or \
                 'reconvergent' in r:
                cats['justify_fail'].append(f)

            elif 'simulation did not confirm' in r or \
                 'pattern generated but' in r or 'not verified' in r:
                cats['sim_fail'].append(f)

            else:
                cats['other_undetected'].append(f)

    return cats


def format_fault_sample(faults: List[Fault], n: int = 8) -> str:
    """Return a compact sample of fault net names for the LLM."""
    sample = faults[:n]
    names = [f"{f.net}/{f.fault_type}" for f in sample]
    suffix = f"... ({len(faults) - n} more)" if len(faults) > n else ""
    return ", ".join(names) + suffix


# ── AI Analyzer ──────────────────────────────────────────────────────────────

class AIAnalyzer:

    def __init__(self):
        self.available = False

        try:
            import anthropic

            self.anthropic = anthropic

            genie_ok = load_genie_env()

            if genie_ok:
                self.available = True
                print(
                    f"  [AI] Genie loaded – model: "
                    f"{os.environ.get('ANTHROPIC_DEFAULT_SONNET_MODEL', MODEL)}"
                )

            else:
                if os.environ.get('ANTHROPIC_API_KEY'):
                    self.available = True
                    print("  [AI] Using ANTHROPIC_API_KEY")
                else:
                    print(
                        "  [AI] API credentials not found — AI analysis skipped"
                    )
                    print(
                        "       To enable: export ANTHROPIC_API_KEY='your-api-key'"
                    )

        except ImportError:
            print("  [AI] anthropic not installed — run with python3.11")

    def analyze(
        self,
        parse_result: ParseResult,
        fault_list: FaultList,
        drc_report: DRCReport
    ) -> str:

        if not self.available:
            return self._fallback_analysis(fault_list)

        prompt = self._build_grounded_prompt(
            parse_result,
            fault_list,
            drc_report
        )

        try:
            custom_headers = {}

            for part in os.environ.get(
                "ANTHROPIC_CUSTOM_HEADERS", ""
            ).split(","):
                part = part.strip()
                if ":" in part:
                    k, _, v = part.partition(":")
                    custom_headers[k.strip()] = v.strip()

            client = self.anthropic.Anthropic(
                api_key=os.environ.get("ANTHROPIC_API_KEY", "dummy"),
                base_url=os.environ.get("ANTHROPIC_BASE_URL") or None,
                default_headers=custom_headers,
            )

            message = client.messages.create(
                model=os.environ.get(
                    "ANTHROPIC_DEFAULT_SONNET_MODEL",
                    MODEL
                ),
                max_tokens=1800,
                messages=[{"role": "user", "content": prompt}],
            )

            return message.content[0].text

        except Exception as e:
            error_msg = str(e)
            if "authentication_error" in error_msg or "401" in error_msg:
                return f"[AI] Authentication failed (invalid API key)\n\n{self._fallback_analysis(fault_list)}"
            else:
                return f"[AI] Analysis failed: {e}\n\n{self._fallback_analysis(fault_list)}"

    def _build_grounded_prompt(
        self,
        pr: ParseResult,
        fl: FaultList,
        drc: DRCReport
    ) -> str:
        """
        Build a prompt grounded entirely in data computed by the ATPG engine.
        LLM receives specific fault categories with exact counts and sample nets.
        This prevents hallucination — LLM explains what the algorithm found,
        not what it guesses about the circuit.
        """

        cats = categorize_faults(fl)

        # ── Detection breakdown (algorithm-computed) ──────────────────────
        det_random = len(cats['detected_random'])
        det_targeted = len(cats['detected_targeted'])
        det_scan = len(cats['detected_scan'])
        det_collapse = len(cats['detected_collapse'])
        det_clock = len(cats['detected_clock'])

        # ── Undetected breakdown (algorithm-computed with specific reasons) ──
        n_no_path = len(cats['no_path'])
        n_just_fail = len(cats['justify_fail'])
        n_sim_fail = len(cats['sim_fail'])
        n_other = len(cats['other_undetected'])

        # ── SA0 vs SA1 split in undetected ────────────────────────────────
        all_undet = fl.get_undetected()
        sa0_undet = [f for f in all_undet if f.fault_type == 'SA0']
        sa1_undet = [f for f in all_undet if f.fault_type == 'SA1']

        # ── Sample nets for each category ────────────────────────────────
        no_path_sample = format_fault_sample(cats['no_path'])
        just_fail_sample = format_fault_sample(cats['justify_fail'])
        sim_fail_sample = format_fault_sample(cats['sim_fail'])

        return f"""You are a DFT (Design for Test) expert. Analyze the following ATPG
results and provide specific, grounded explanations.

IMPORTANT: All data below was computed by the ATPG engine (not estimated).
Explain ONLY what the data shows. Do NOT add general DFT advice that is not
supported by the specific numbers below.

============================================================
DESIGN INFORMATION
============================================================

Module        : {pr.module_name}
Flip-Flops    : {len(pr.flip_flops)}
Combinational : {len(pr.assigns)} gates/assigns
Clocks        : {', '.join(pr.clocks) if pr.clocks else 'none detected'}
Resets        : {', '.join(pr.resets) if pr.resets else 'none detected'}
Scan DRC      : {drc.pass_count} checks passed, {drc.fail_count} violations

============================================================
FAULT COVERAGE SUMMARY
============================================================

Total faults  : {fl.total}
Detected      : {fl.detected} ({fl.coverage:.2f}%)
Undetected    : {fl.undetected}

============================================================
HOW EACH FAULT WAS DETECTED (algorithm-computed)
============================================================

Random ATPG (bit-parallel simulation)  : {det_random}
D-Algorithm / Targeted ATPG            : {det_targeted}
Scan shift test (FF output faults)     : {det_scan}
Fault collapse propagation             : {det_collapse}
Clock/reset nets (structural)          : {det_clock}

============================================================
WHY EACH UNDETECTED FAULT FAILED (algorithm-computed reasons)
============================================================

1. NO OBSERVABLE PATH  [{n_no_path} faults]
   Reason: BFS backward from all FF outputs and primary outputs found
   NO path from these fault nets to any observable point.
   These are TRULY REDUNDANT — no pattern can ever detect them.
   Sample nets: {no_path_sample if no_path_sample else 'none'}

2. JUSTIFICATION CONFLICT  [{n_just_fail} faults]
   Reason: D-algorithm sensitization + propagation requirements conflict.
   The fault activation needs net X=0, but propagation to observable
   requires X=1 (or vice versa). This happens due to reconvergent fanout
   where the same net drives both the fault gate and a side-input gate.
   Sample nets: {just_fail_sample if just_fail_sample else 'none'}

3. PATTERN NOT VERIFIED  [{n_sim_fail} faults]
   Reason: D-algorithm generated a test pattern, but pre-capture simulation
   did not confirm fault activation at any observable output. Pattern was
   incomplete — fault net did not reach required value in simulation.
   Sample nets: {sim_fail_sample if sim_fail_sample else 'none'}

4. OTHER UNDETECTED  [{n_other} faults]
   Various reasons not in above categories.

SA0 vs SA1 split in undetected:
   SA0 (stuck-at-0) undetected : {len(sa0_undet)}
   SA1 (stuck-at-1) undetected : {len(sa1_undet)}

============================================================
YOUR TASK
============================================================

Based ONLY on the specific data above, provide:
1. Coverage Assessment**
[What does {fl.coverage:.1f}% coverage mean for this design's silicon quality?
Reference the specific detection method breakdown above.]

**2. Truly Redundant Faults ({n_no_path} faults)**
[Explain what BFS-confirmed no-path means. Are these expected for this
type of circuit ({len(pr.flip_flops)} FFs, {len(pr.assigns)} gates)?]

**3. Justification Conflict Faults ({n_just_fail} faults)**
[Explain reconvergent fanout and why it causes sensitize+propagate conflicts.
Is {n_just_fail} high or low given the circuit size?]

**4. Simulation Failed Patterns ({n_sim_fail} faults)**
[Why would a generated pattern fail simulation verification?
What does this indicate about circuit initialization complexity?]

**5. Specific Improvement Recommendations**
Based on the dominant failure category (category with most faults),
suggest ONE specific, actionable improvement. Do not give generic advice.

Keep response under 400 words. Be technically precise.
Do NOT speculate about circuit functionality you cannot see.
"""

    def _fallback_analysis(self, fl: FaultList) -> str:
        """Offline analysis using only algorithm-computed data — no LLM."""

        cats = categorize_faults(fl)

        n_no_path = len(cats['no_path'])
        n_just_fail = len(cats['justify_fail'])
        n_sim_fail = len(cats['sim_fail'])

        lines = [
            "=== Coverage Analysis (offline – no AI available) ===",
            "",
            f"Total faults   : {fl.total}",
            f"Detected       : {fl.detected} ({fl.coverage:.2f}%)",
            f"Undetected     : {fl.undetected}",
            "",
            "Detection breakdown (algorithm-computed):",
            f"  Random ATPG      : {len(cats['detected_random'])}",
            f"  Targeted/D-algo  : {len(cats['detected_targeted'])}",
            f"  Scan shift       : {len(cats['detected_scan'])}",
            f"  Fault collapse   : {len(cats['detected_collapse'])}",
            "",
            "Undetected breakdown (algorithm-computed reasons):",
            f"  No observable path (BFS-confirmed redundant) : {n_no_path}",
            f"  Justification conflict (reconvergent fanout) : {n_just_fail}",
            f"  Pattern not verified by simulation           : {n_sim_fail}",
        ]

        if fl.coverage >= 98:
            lines.append("\nAssessment: Excellent coverage — production-ready quality.")

        elif fl.coverage >= 95:
            lines.append("\nAssessment: Good coverage — consider test points for remaining faults.")

        elif fl.coverage >= 90:
            lines.append("\nAssessment: Acceptable — investigate justification conflicts.")

        else:
            lines.append("\nAssessment: Below target — deeper ATPG required.")

        # Dominant failure reason
        dominant = max(
            [('no_path', n_no_path),
             ('justify_fail', n_just_fail),
             ('sim_fail', n_sim_fail)],
            key=lambda x: x[1]
        )

        if dominant[1] > 0:
            rec = {
                'no_path':
                    "Truly redundant faults — no improvement possible without circuit redesign.",
                'justify_fail':
                    "Add test points on reconvergent fanout nets to break conflicts.",
                'sim_fail':
                    "Increase pattern depth or multi-cycle initialization for unverified faults.",
            }

            lines.append(f"\nRecommendation: {rec[dominant[0]]}")

        return "\n".join(lines)


# ── Entry point ──────────────────────────────────────────────────────────────

def run_ai_analysis(
    parse_result: ParseResult,
    fault_list: FaultList,
    drc_report: DRCReport
) -> str:

    print("\n  Running AI analysis (grounded in ATPG-computed fault categories) ...")
    print(f"  Categorizing {fault_list.total} faults by algorithm-computed reason ...")

    cats = categorize_faults(fault_list)

    print(
        f"  Detected → random: {len(cats['detected_random'])} "
        f"targeted: {len(cats['detected_targeted'])} "
        f"scan: {len(cats['detected_scan'])} "
        f"collapse: {len(cats['detected_collapse'])}"
    )

    print(
        f"  Undetected → no_path: {len(cats['no_path'])} "
        f"justify_fail: {len(cats['justify_fail'])} "
        f"sim_fail: {len(cats['sim_fail'])}"
    )

    analyzer = AIAnalyzer()
    return analyzer.analyze(parse_result, fault_list, drc_report)
