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
import sys
import base64
import shutil
import subprocess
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


def categorize_transition_faults(fault_list: FaultList) -> Dict[str, List[Fault]]:
    """
    Categorize every TRANSITION fault (STR/STF) by the ACTUAL reason recorded
    during LOC (Launch-On-Capture) ATPG. Reasons come from the algorithm.

    Categories:
      detected_random    — found by random two-cycle LOC patterns
      detected_targeted  — found by targeted LOC (V1 justification + capture)
      no_init            — V1 initialization value could not be justified
      no_transition      — launch happened but transition did not complete (V2)
      not_observable     — transition completed but not visible at any FF/PO
      other_undetected   — any other undetected reason
    """

    cats: Dict[str, List[Fault]] = defaultdict(list)

    for f in fault_list.faults:
        if f.detected:
            m = f.detection_method.lower()

            if 'targeted' in m:
                cats['detected_targeted'].append(f)
            else:
                cats['detected_random'].append(f)

        else:
            r = f.redundant_reason.lower()

            if 'cannot justify' in r or 'v1 init failed' in r or \
               'init failed' in r:
                cats['no_init'].append(f)

            elif 'observable check failed' in r or 'not visible' in r or \
                 'no observable' in r:
                cats['not_observable'].append(f)

            elif 'transition incomplete' in r or 'transition did not' in r:
                cats['no_transition'].append(f)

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

    def __init__(self, prompt_for_key=False):
        self.available = False
        self.use_cli = False          # True → run analysis via the `claude` CLI (subscription)

        # ── Option 1: Genie credentials (AMD internal LLM) ────────────────────
        genie_ok = load_genie_env()

        if genie_ok:
            try:
                import anthropic
                self.anthropic = anthropic
                self.available = True
                print(
                    f"  [AI] Genie loaded – model: "
                    f"{os.environ.get('ANTHROPIC_DEFAULT_SONNET_MODEL', MODEL)}"
                )
                return
            except ImportError:
                print("  [AI] anthropic SDK not installed — trying claude CLI")

        # ── Option 2: Claude Code CLI using the user's subscription ────────────
        # No API key / credits needed — shells out to `claude -p`.
        # Preferred over a plain env key so a stale/invalid ANTHROPIC_API_KEY
        # in the shell can't hijack (and fail) the analysis.
        if self._claude_cli_available():
            self.use_cli = True
            self.available = True
            print("  [AI] Using Claude CLI (claude.ai subscription) — no API key needed")
            return

        # ── Option 3: A real API key in the environment ───────────────────────
        env_key = os.environ.get('ANTHROPIC_API_KEY', '').strip()

        if env_key and env_key != 'dummy':
            try:
                import anthropic
                self.anthropic = anthropic
                self.available = True
                print("  [AI] Using ANTHROPIC_API_KEY from environment")
                return
            except ImportError:
                print("  [AI] anthropic SDK not installed — trying claude CLI")

        # ── Option 4: Prompt for an API key as a last resort ──────────────────
        if prompt_for_key:
            print("  [AI] No credentials found, prompting for API key...")
            api_key = self._prompt_for_api_key()
            if api_key:
                try:
                    import anthropic
                    self.anthropic = anthropic
                    os.environ['ANTHROPIC_API_KEY'] = api_key
                    self.available = True
                    print("  [AI] Using provided API key")
                    return
                except ImportError:
                    print("  [AI] anthropic SDK not installed — run with python3.11")
            else:
                print("  [AI] No API key provided — AI analysis skipped")
        else:
            print("  [AI] No AI credentials available — AI analysis skipped")

    def _claude_cli_available(self) -> bool:
        """Return True if the `claude` CLI is installed and on PATH."""
        return shutil.which("claude") is not None

    def _analyze_via_claude_cli(self, prompt: str) -> str:
        """
        Run the analysis through the `claude` CLI in print mode (`claude -p`).
        This uses the user's claude.ai subscription — no API key or credits needed.

        The Genie/dummy API-key env vars are stripped from the subprocess so the
        CLI falls back to the subscription login instead of a bad key.
        """
        # Build a clean environment that forces subscription auth
        child_env = os.environ.copy()
        for var in (
            "ANTHROPIC_API_KEY",
            "ANTHROPIC_BASE_URL",
            "ANTHROPIC_CUSTOM_HEADERS",
            "ANTHROPIC_DEFAULT_SONNET_MODEL",
        ):
            child_env.pop(var, None)

        try:
            proc = subprocess.run(
                ["claude", "-p"],
                input=prompt,
                capture_output=True,
                text=True,
                env=child_env,
                timeout=180,
            )
        except FileNotFoundError:
            return "[AI] claude CLI not found"
        except subprocess.TimeoutExpired:
            return "[AI] claude CLI timed out after 180s"

        if proc.returncode != 0:
            err = (proc.stderr or "").strip() or "unknown error"
            return f"[AI] claude CLI failed: {err}"

        return proc.stdout.strip()

    def _prompt_for_api_key(self) -> Optional[str]:
        """Prompt user to enter API key (allows copy/paste)."""
        try:
            print("\n")
            print("  ╔════════════════════════════════════════════════════════╗")
            print("  ║  API Key Required for AI Analysis                       ║")
            print("  ║  Get your key from: https://console.anthropic.com      ║")
            print("  ║                                                        ║")
            print("  ║  You can copy/paste the key below                      ║")
            print("  ╚════════════════════════════════════════════════════════╝")
            print()

            # Use input() instead of getpass for copy/paste support
            api_key = input("  Enter Anthropic API key: ").strip()

            if api_key:
                print("  ✓ API key received")
                return api_key
            else:
                print("  ✗ No API key provided")
                return None

        except (EOFError, KeyboardInterrupt):
            print("\n  ✗ API key input cancelled")
            return None
        except Exception as e:
            print(f"\n  ✗ API key input failed: {e}")
            return None

    def _send_prompt(self, prompt: str) -> str:
        """
        Send a prompt to the model via whichever backend is active
        (Claude CLI subscription, or the anthropic SDK). Returns the model's
        text, or a string starting with "[AI]" on failure so callers can
        detect the error and fall back to offline analysis.
        """
        # ── Route via the Claude CLI (subscription) when no API key is used ────
        if self.use_cli:
            return self._analyze_via_claude_cli(prompt)

        # ── Otherwise use the anthropic SDK (Genie / API key) ─────────────────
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
                return "[AI] Authentication failed (invalid API key)"
            else:
                return f"[AI] Analysis failed: {e}"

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

        result = self._send_prompt(prompt)

        if result.startswith("[AI]"):
            # Backend failed — fall back to offline analysis
            return f"{result}\n\n{self._fallback_analysis(fault_list)}"

        return result

    def analyze_transition(
        self,
        parse_result: ParseResult,
        trans_fault_list: FaultList
    ) -> str:
        """AI coverage analysis for TRANSITION faults (STR/STF, LOC ATPG)."""

        if not self.available:
            return self._fallback_transition_analysis(trans_fault_list)

        prompt = self._build_transition_prompt(parse_result, trans_fault_list)

        result = self._send_prompt(prompt)

        if result.startswith("[AI]"):
            return f"{result}\n\n{self._fallback_transition_analysis(trans_fault_list)}"

        return result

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

    # ── Transition-fault analysis (STR/STF, LOC ATPG) ─────────────────────────

    def _build_transition_prompt(
        self,
        pr: ParseResult,
        fl: FaultList
    ) -> str:
        """
        Build a prompt grounded entirely in LOC ATPG-computed transition-fault
        categories. The LLM explains what the algorithm found — it does not
        speculate about the circuit.
        """

        cats = categorize_transition_faults(fl)

        det_random = len(cats['detected_random'])
        det_targeted = len(cats['detected_targeted'])

        n_no_init = len(cats['no_init'])
        n_no_trans = len(cats['no_transition'])
        n_not_obs = len(cats['not_observable'])
        n_other = len(cats['other_undetected'])

        # STR vs STF split in undetected
        all_undet = fl.get_undetected()
        str_undet = [f for f in all_undet if f.fault_type == 'STR']
        stf_undet = [f for f in all_undet if f.fault_type == 'STF']

        no_init_sample = format_fault_sample(cats['no_init'])
        no_trans_sample = format_fault_sample(cats['no_transition'])
        not_obs_sample = format_fault_sample(cats['not_observable'])

        return f"""You are a DFT (Design for Test) expert specializing in at-speed
transition-fault testing. Analyze the following LOC (Launch-On-Capture) ATPG
results and provide specific, grounded explanations.

IMPORTANT: All data below was computed by the LOC ATPG engine (not estimated).
Explain ONLY what the data shows. Do NOT add generic DFT advice unsupported by
the specific numbers below.

============================================================
DESIGN INFORMATION
============================================================

Module        : {pr.module_name}
Flip-Flops    : {len(pr.flip_flops)}
Combinational : {len(pr.assigns)} gates/assigns
Clocks        : {', '.join(pr.clocks) if pr.clocks else 'none detected'}
Resets        : {', '.join(pr.resets) if pr.resets else 'none detected'}

============================================================
TRANSITION FAULT MODEL — STR (Slow-to-Rise) / STF (Slow-to-Fall)
============================================================

Test method   : Two-cycle Launch-On-Capture (LOC)
  Cycle 1 — Initialize fault net to launch value, then functional clock LAUNCHES
  Cycle 2 — Capture; good circuit completes the transition, slow circuit misses

============================================================
TRANSITION FAULT COVERAGE SUMMARY
============================================================

Total transition faults : {fl.total}  (STR={fl.total//2}  STF={fl.total//2})
Detected                : {fl.detected} ({fl.coverage:.2f}%)
Undetected              : {fl.undetected}

============================================================
HOW EACH TRANSITION FAULT WAS DETECTED (algorithm-computed)
============================================================

Random LOC patterns (two-cycle bit-parallel) : {det_random}
Targeted LOC (V1 justification + capture)     : {det_targeted}

============================================================
WHY EACH UNDETECTED TRANSITION FAULT FAILED (algorithm-computed reasons)
============================================================

1. INITIALIZATION NOT JUSTIFIABLE  [{n_no_init} faults]
   Reason: The V1 launch value (STR needs net=0, STF needs net=1) could not be
   set via scan state + primary inputs (backward justification failed).
   Sample nets: {no_init_sample if no_init_sample else 'none'}

2. TRANSITION DID NOT COMPLETE  [{n_no_trans} faults]
   Reason: The launch clock fired, but in the good circuit the fault net did
   not reach its new value in cycle 2 — no launched transition to observe.
   Sample nets: {no_trans_sample if no_trans_sample else 'none'}

3. TRANSITION NOT OBSERVABLE  [{n_not_obs} faults]
   Reason: The transition launched and completed, but its effect never
   propagated to any observable FF/PO in the capture cycle.
   Sample nets: {not_obs_sample if not_obs_sample else 'none'}

4. OTHER UNDETECTED  [{n_other} faults]
   Various reasons not in above categories.

STR vs STF split in undetected:
   STR (slow-to-rise) undetected : {len(str_undet)}
   STF (slow-to-fall) undetected : {len(stf_undet)}

============================================================
YOUR TASK
============================================================

Based ONLY on the specific data above, provide:

**1. Transition Coverage Assessment**
[What does {fl.coverage:.1f}% transition coverage mean for at-speed / delay-defect
silicon quality? How does two-cycle LOC differ from stuck-at in difficulty?]

**2. Initialization-Limited Faults ({n_no_init} faults)**
[Why is justifying a specific launch value harder for LOC than for stuck-at?
Is {n_no_init} high or low for {len(pr.flip_flops)} FFs?]

**3. Non-Completing Transitions ({n_no_trans} faults)**
[Explain why a launched transition may not complete in one functional cycle
(constant nets, no controlling path). What does this say about the design?]

**4. Observability-Limited Faults ({n_not_obs} faults)**
[Why might a completed transition not reach an observable point within the
single capture cycle of LOC?]

**5. Specific Improvement Recommendation**
Based on the dominant failure category (category with most faults), suggest ONE
specific, actionable improvement for transition coverage. No generic advice.

Keep response under 400 words. Be technically precise.
Do NOT speculate about circuit functionality you cannot see.
"""

    def _fallback_transition_analysis(self, fl: FaultList) -> str:
        """Offline transition-fault analysis using only LOC-computed data."""

        cats = categorize_transition_faults(fl)

        n_no_init = len(cats['no_init'])
        n_no_trans = len(cats['no_transition'])
        n_not_obs = len(cats['not_observable'])

        lines = [
            "=== Transition Coverage Analysis (offline – no AI available) ===",
            "",
            f"Total transition faults : {fl.total}  (STR={fl.total//2} STF={fl.total//2})",
            f"Detected                : {fl.detected} ({fl.coverage:.2f}%)",
            f"Undetected              : {fl.undetected}",
            "",
            "Detection breakdown (LOC algorithm-computed):",
            f"  Random LOC patterns   : {len(cats['detected_random'])}",
            f"  Targeted LOC          : {len(cats['detected_targeted'])}",
            "",
            "Undetected breakdown (LOC algorithm-computed reasons):",
            f"  Initialization not justifiable : {n_no_init}",
            f"  Transition did not complete    : {n_no_trans}",
            f"  Transition not observable      : {n_not_obs}",
        ]

        if fl.coverage >= 98:
            lines.append("\nAssessment: Excellent transition coverage — at-speed quality is strong.")

        elif fl.coverage >= 90:
            lines.append("\nAssessment: Good transition coverage — review remaining launch/observe limits.")

        elif fl.coverage >= 75:
            lines.append("\nAssessment: Moderate — LOC justification/observability is limiting coverage.")

        else:
            lines.append("\nAssessment: Below target — transition ATPG needs deeper patterns / test points.")

        dominant = max(
            [('no_init', n_no_init),
             ('no_transition', n_no_trans),
             ('not_observable', n_not_obs)],
            key=lambda x: x[1]
        )

        if dominant[1] > 0:
            rec = {
                'no_init':
                    "Add scan controllability on launch nets so V1 init values can be justified.",
                'no_transition':
                    "Many nets are constant/unsensitized — add control points to enable transitions.",
                'not_observable':
                    "Add observation points; LOC's single capture cycle limits propagation depth.",
            }

            lines.append(f"\nRecommendation: {rec[dominant[0]]}")

        return "\n".join(lines)


# ── Entry point ──────────────────────────────────────────────────────────────

def run_ai_analysis(
    parse_result: ParseResult,
    fault_list: FaultList,
    drc_report: DRCReport,
    analyzer: "AIAnalyzer" = None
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

    if analyzer is None:
        analyzer = AIAnalyzer(prompt_for_key=True)

    return analyzer.analyze(parse_result, fault_list, drc_report)


def run_transition_ai_analysis(
    parse_result: ParseResult,
    trans_fault_list: FaultList,
    analyzer: "AIAnalyzer" = None
) -> str:
    """
    AI coverage analysis for TRANSITION faults (STR/STF, LOC ATPG).

    Pass an existing `analyzer` to reuse the same credentials/backend that the
    stuck-at analysis already set up (avoids re-detecting or re-prompting).
    """

    print("\n  Running AI transition-fault analysis (grounded in LOC-computed categories) ...")
    print(f"  Categorizing {trans_fault_list.total} transition faults by LOC reason ...")

    cats = categorize_transition_faults(trans_fault_list)

    print(
        f"  Detected → random: {len(cats['detected_random'])} "
        f"targeted: {len(cats['detected_targeted'])}"
    )

    print(
        f"  Undetected → no_init: {len(cats['no_init'])} "
        f"no_transition: {len(cats['no_transition'])} "
        f"not_observable: {len(cats['not_observable'])}"
    )

    if analyzer is None:
        analyzer = AIAnalyzer(prompt_for_key=True)

    return analyzer.analyze_transition(parse_result, trans_fault_list)
