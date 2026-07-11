"""
reporter.py — Terminal and HTML Report Generation

Generates:
    1. Terminal report — colored text summary
    2. HTML report     — full interactive dashboard 
"""

import datetime
import os
from verilog_parser import ParseResult
from scan_inserter import ScanChain
from scan_drc import DRCReport
from fault_modeler import FaultList


# ── Terminal Report ─────────────────────────────────────────────────────────

def print_terminal_report(parse_result: ParseResult,
                          chain: ScanChain,
                          drc_report: DRCReport,
                          fault_list: FaultList,
                          ai_analysis: str = "",
                          random_cov: float = 0.0,
                          dalgo_cov: float = 0.0):

    SEP = '=' * 65
    SEP2 = '-' * 65
    now = datetime.datetime.now().strftime('%Y-%m-%d %H:%M')

    print(f"\n{SEP}")
    print(f"  AutoDFT Report — {parse_result.module_name}")
    print(f"  Generated: {now}")
    print(SEP)

    # Design stats
    print(f"\n  DESIGN SUMMARY")
    print(SEP2)

    print(f"  Module        : {parse_result.module_name}")
    print(f"  Flip-Flops    : {len(parse_result.flip_flops)}")
    print(f"  Nets          : {len(parse_result.nets)}")
    print(f"  Clock(s)      : {', '.join(parse_result.clocks)}")
    print(f"  Reset(s)      : {', '.join(parse_result.resets)}")

    # Scan chain
    print(f"\n  SCAN INSERTION")
    print(SEP2)

    print(f"  Chain length  : {chain.length} FFs")
    print(f"  Scan-in       : {chain.scan_in}")
    print(f"  Scan-out      : {chain.scan_out}")
    print(f"  Scan-enable   : {chain.scan_en}")

    # DRC
    print(f"\n  SCAN DRC")
    print(SEP2)

    print(f"  Passed        : {drc_report.pass_count}")
    print(f"  Violations     : {drc_report.fail_count}")
    status = "CLEAN" if drc_report.clean else f"{drc_report.critical_count} CRITICAL"
    print(f"  Status         : {status}")

    # Coverage
    print(f"\n  FAULT COVERAGE")
    print(SEP2)

    print(f"  Total faults   : {fault_list.total}")
    print(f"  After random   : {random_cov:.1f}%")
    print(f"  After D-algo   : {dalgo_cov:.1f}%")
    print(f"  Fault coverage : {fault_list.coverage}%   (detected / total)")
    print(f"  Test coverage  : {fault_list.test_coverage}%   "
          f"(detected / (total - proven untestable))")
    print(f"  Detected       : {fault_list.detected}")
    print(f"  Undetected     : {fault_list.undetected}")
    print(f"  Untestable     : {fault_list.untestable}   (proven redundant)")

    # Coverage bar
    bar_len = int(fault_list.coverage / 5)
    bar_left = 20 - bar_len

    print(f"\n  [{'█' * bar_len}{'░' * bar_left}] {fault_list.coverage:.1f}%")

    # AI analysis
    if ai_analysis:
        print(f"\n  AI ANALYSIS")
        print(SEP2)

        for line in ai_analysis.split('\n'):
            print(f"  {line}")

    print(f"\n{SEP}\n")


# ── HTML Report ─────────────────────────────────────────────────────────────

def generate_html_report(parse_result: ParseResult,
                         chain: ScanChain,
                         drc_report: DRCReport,
                         fault_list: FaultList,
                         ai_analysis: str = "",
                         random_cov: float = 0.0,
                         dalgo_cov: float = 0.0,
                         output_file: str = "autodft_report.html",
                         trans_fault_list: FaultList = None,
                         trans_ai_analysis: str = "") -> str:

    now = datetime.datetime.now().strftime('%Y-%m-%d %H:%M')

    cov = fault_list.coverage

    cov_color = (
        '#22c55e' if cov >= 90 else
        '#f59e0b' if cov >= 75 else
        '#ef4444'
    )

    # Fault table rows
    fault_rows = ""

    for i, f in enumerate(fault_list.faults, 1):

        status = "Detected" if f.detected else "Undetected"

        status_cls = "detected" if f.detected else "undetected"

        pat = (
            str(f.detecting_pattern)
            if f.detecting_pattern >= 0
            else 'clock/reset' if f.detecting_pattern == -2
            else '-'
        )

        fault_rows += f"""
<tr>
            <td class="td-sl">{i}</td>
            <td class="td-net">{f.net}</td>
            <td class="td-type">{f.fault_type}</td>
            <td><span class="badge {status_cls}">{status}</span></td>
            <td class="td-pat">{pat}</td>
        </tr>"""

    # ── Transition fault table rows + section (STR / STF) ─────────────────────
    trans_html = ""

    if trans_fault_list is not None:
        trans_cov = trans_fault_list.coverage

        trans_cov_color = (
            '#22c55e' if trans_cov >= 90 else
            '#f59e0b' if trans_cov >= 75 else
            '#ef4444'
        )

        trans_rows = ""

        for i, f in enumerate(trans_fault_list.faults, 1):

            status = "Detected" if f.detected else "Undetected"
            status_cls = "detected" if f.detected else "undetected"

            pat = (
                str(f.detecting_pattern)
                if f.detecting_pattern >= 0
                else 'clock/reset' if f.detecting_pattern == -2
                else '-'
            )

            trans_rows += f"""
<tr>
            <td class="td-sl">{i}</td>
            <td class="td-net">{f.net}</td>
            <td class="td-type">{f.fault_type}</td>
            <td><span class="badge {status_cls}">{status}</span></td>
            <td class="td-pat">{pat}</td>
        </tr>"""

        # Optional transition AI analysis box
        trans_ai_html = ""
        if trans_ai_analysis:
            trans_ai_lines = trans_ai_analysis.replace('\n', '<br>')
            trans_ai_html = f"""
<!-- Transition AI Analysis -->
<div class="section">
    <h2>AI Analysis — Transition Faults</h2>
    <div class="ai-box">{trans_ai_lines}</div>
</div>"""

        trans_html = f"""
<!-- Transition Fault Coverage -->
<div class="section">
    <h2>Transition Fault Coverage (LOC)</h2>

    <div style="display:flex;gap:40px;align-items:center;margin-bottom:8px">
        <div style="flex:1">
            <div style="display:flex;justify-content:space-between;font-size:11px;color:#888;margin-bottom:3px">
                <span>Transition Coverage (Launch-On-Capture)</span>
                <span>{trans_cov:.1f}%</span>
            </div>
            <div class="progress-bar">
                <div class="progress-fill"
                     style="width:{trans_cov}%;background:{trans_cov_color}"></div>
            </div>
        </div>

        <div style="text-align:center;min-width:120px">
            <div style="font-size:40px;font-weight:bold;color:{trans_cov_color}">
                {trans_cov:.1f}%
            </div>
            <div style="font-size:11px;color:#888">Transition Coverage</div>
            <div style="font-size:11px;color:#888">
                {trans_fault_list.detected}/{trans_fault_list.total} detected
            </div>
        </div>
    </div>
</div>
{trans_ai_html}

<!-- Transition Fault List -->
<div class="section">

    <h2>Transition Fault List ({trans_fault_list.total} faults — STR / STF)</h2>

    <table id="transFaultTable">

        <thead>
            <tr>
                <th>SL</th><th>Net</th><th>Type</th>
                <th>Status</th><th>Pattern</th>
            </tr>
        </thead>

        <tbody>{trans_rows}</tbody>

    </table>
</div>"""

    # DRC rows
    drc_rows = ""

    for p in drc_report.passed:
        drc_rows += f'<tr><td class="pass-icon">✓</td><td>{p}</td></tr>'

    for v in drc_report.violations:
        drc_rows += f'<tr><td class="fail-icon">✗</td><td>[{v.rule}] {v.message}</td></tr>'

    # Transition coverage summary card (added to top grid when available)
    trans_card = ""

    if trans_fault_list is not None:
        tc = trans_fault_list.coverage
        tc_color = (
            '#22c55e' if tc >= 90 else
            '#f59e0b' if tc >= 75 else
            '#ef4444'
        )
        trans_card = f"""
    <div class="card">
        <label>Transition Coverage</label>
        <div class="val" style="color:{tc_color}">{tc:.1f}%</div>
        <div class="sub">LOC — {trans_fault_list.detected}/{trans_fault_list.total} STR+STF</div>
    </div>"""

    # AI analysis
    ai_html = ""

    if ai_analysis:
        ai_lines = ai_analysis.replace('\n', '<br>')

        ai_html = f"""
        <div class="section">
            <h2>AI Analysis</h2>
            <div class="ai-box">{ai_lines}</div>
        </div>"""

    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>AutoDFT Report — {parse_result.module_name}</title>
<style>
* {{ box-sizing: border-box; margin: 0; padding: 0; }}

body {{
    font-family: Arial, sans-serif;
    background: #eef0f3;
    color: #222;
    font-size: 13px;
    zoom: 125%;
}}

.header {{
    background: #1a2438;
    color: #fff;
    padding: 18px 28px;
}}

.header h1 {{ font-size: 22px; }}
.header p  {{ font-size: 12px; color: #8fa0bb; margin-top: 4px; }}

.content {{ padding: 20px 28px; }}

.grid {{
    display: grid;
    grid-template-columns: repeat(4,1fr);
    gap: 14px;
    margin-bottom: 20px;
}}

.card {{
    background: #fff;
    border-radius: 6px;
    padding: 14px 18px;
    border: 1px solid #d0d5dd;
    box-shadow: 0 1px 3px rgba(0,0,0,.07);
}}

.card label {{
    font-size: 10px;
    font-weight: bold;
    color: #888;
    text-transform: uppercase;
    display: block;
    margin-bottom: 4px;
}}

.card .val {{
    font-size: 22px;
    font-weight: bold;
    color: #1a2438;
}}

.card .sub {{
    font-size: 11px;
    color: #888;
    margin-top: 2px;
}}

.cov-val {{ color: {cov_color} !important; }}

.section {{
    background: #fff;
    border-radius: 6px;
    padding: 16px 20px;
    border: 1px solid #d0d5dd;
    margin-bottom: 16px;
    box-shadow: 0 1px 3px rgba(0,0,0,.07);
}}

.section h2 {{
    font-size: 14px;
    font-weight: bold;
    color: #1a2438;
    margin-bottom: 12px;
    padding-bottom: 8px;
    border-bottom: 2px solid #eef0f3;
}}

.progress-bar {{
    background: #e5e7eb;
    border-radius: 8px;
    height: 14px;
    margin: 8px 0;
    overflow: hidden;
}}
.progress-fill {{
    height: 100%;
    border-radius: 8px;
    background: {cov_color};
    width: {cov}%;
    transition: width 1s;
}}

table {{
    width: 100%;
    border-collapse: collapse;
}}

thead th {{
    background: #1a2438;
    color: #fff;
    padding: 8px 10px;
    font-size: 11px;
    text-align: left;
}}

tbody tr:nth-child(odd)  {{ background: #fff; }}
tbody tr:nth-child(even) {{ background: #f5f7fa; }}
tbody tr:hover {{ background: #eaf1fb; }}

td {{
    padding: 6px 10px;
    border-bottom: 1px solid #e4e7ec;
    font-size: 12px;
}}

.td-sl {{ text-align: center; width: 40px; color: #888; }}
.td-net {{ font-family: monospace; color: #1a2438; }}
.td-type {{ font-weight: bold; width: 60px; }}
.td-pat {{ color: #666; width: 80px; }}

.badge {{
    display: inline-block;
    padding: 2px 8px;
    border-radius: 12px;
    font-size: 11px;
    font-weight: 600;
}}

.detected {{
    background: #dcfce7;
    color: #166534;
}}

.undetected {{
    background: #fee2e2;
    color: #991b1b;
}}

.pass-icon {{ color: #22c55e; font-weight: bold; width: 30px; }}
.fail-icon {{ color: #ef4444; font-weight: bold; width: 30px; }}

.ai-box {{
    background: #f8faff;
    border: 1px solid #d0d5dd;
    border-radius: 4px;
    padding: 14px;
    line-height: 1.7;
    white-space: pre-wrap;
    font-size: 12px;
}}

.footer {{
    text-align: center;
    padding: 16px;
    color: #999;
    font-size: 11px;
}}
</style>
</head>

<body>

<div class="header">
    <h1>AutoDFT Report — {parse_result.module_name}</h1>
    <p>Generated: {now} &nbsp;|&nbsp; AutoDFT AI-Powered DFT Analysis Tool</p>
</div>

<div class="content">

<!-- Summary Cards -->
<div class="grid">

    <div class="card">
        <label>Flip-Flops</label>
        <div class="val">{len(parse_result.flip_flops)}</div>
        <div class="sub">Scan chain: {chain.length} FFs</div>
    </div>

    <div class="card">
        <label>Total Faults</label>
        <div class="val">{fault_list.total}</div>
        <div class="sub">SA0 + SA1 stuck-at model</div>
    </div>

    <div class="card">
        <label>Fault Coverage</label>
        <div class="val cov-val">{cov:.1f}%</div>
        <div class="sub">
            Random: {random_cov:.1f}% → D-algo: {dalgo_cov:.1f}%
        </div>
    </div>

    <div class="card">
        <label>DRC Status</label>
        <div class="val"
             style="color:{'#22c55e' if drc_report.clean else '#ef4444'}">
            {'CLEAN' if drc_report.clean else 'FAIL'}
        </div>
        <div class="sub">{drc_report.pass_count} passed, {drc_report.fail_count} violations</div>
    </div>
    {trans_card}
</div>

<!-- Coverage progress -->
<div class="section">
    <h2>Coverage Progress</h2>

    <div style="display:flex;gap:40px;align-items:center">

        <div style="flex:1">

            <div style="display:flex;justify-content:space-between;font-size:11px;color:#888;margin-bottom:3px">
                <span>Random ATPG</span>
                <span>{random_cov:.1f}%</span>
            </div>

            <div class="progress-bar">
                <div class="progress-fill"
                     style="width:{random_cov}%;background:#3b82f6"></div>
            </div>

            <div style="display:flex;justify-content:space-between;font-size:11px;color:#888;margin:8px 0 3px">
                <span>After D-Algorithm</span>
                <span>{dalgo_cov:.1f}%</span>
            </div>

            <div class="progress-bar">
                <div class="progress-fill"
                     style="width:{dalgo_cov}%;background:{cov_color}"></div>
            </div>

        </div>

        <div style="text-align:center;min-width:120px">
            <div style="font-size:40px;font-weight:bold;color:{cov_color}">
                {cov:.1f}%
            </div>

            <div style="font-size:11px;color:#888">Final Coverage</div>

            <div style="font-size:11px;color:#888">
                {fault_list.detected}/{fault_list.total} detected
            </div>
        </div>

    </div>
</div>

<!-- Scan DRC -->
<div class="section">
    <h2>Scan DRC Results</h2>

    <table>
        <thead>
            <tr><th></th><th>Check</th></tr>
        </thead>

        <tbody>{drc_rows}</tbody>
    </table>
</div>

<!-- AI Analysis -->
{ai_html}

<!-- Fault List -->
<div class="section">

    <h2>Stuck-At Fault List ({fault_list.total} faults)</h2>

    <table id="faultTable">

        <thead>
            <tr>
                <th>SL</th><th>Net</th><th>Type</th>
                <th>Status</th><th>Pattern</th>
            </tr>
        </thead>

        <tbody>{fault_rows}</tbody>

    </table>
</div>

<!-- Transition Fault Section -->
{trans_html}

</div>

<div class="footer">
    AutoDFT — AI-Powered DFT Analysis Tool &nbsp;|&nbsp; {now}
</div>

</body>
</html>"""

    with open(output_file, 'w') as f:
        f.write(html)

    return output_file
