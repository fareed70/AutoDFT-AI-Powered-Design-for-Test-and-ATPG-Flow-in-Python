#!/usr/bin/env python3
"""
all2rtl.py — Universal Circuit Converter → AutoDFT-Compatible Structural Verilog

Accepts any mix of input formats and converts all to ISCAS-style structural
Verilog that AutoDFT handles with maximum fault coverage.

Supported input formats (auto-detected):
    *.bench  — ISCAS-85/89 bench netlists   (c17.bench, s38584.bench)
             — ITC-99 synthesized bench     (b01.bench, b14.bench)
    *.v      — ISCAS structural Verilog     (s38584.v)   — pass through
             — ITC-99 behavioral Verilog    (b14.v)      — apply itc2rtl transforms

Format is detected from file content:
    bench file      → INPUT(...)/OUTPUT(...)/gate assignments/DFF
    structural .v   → many 'assign' statements, simple always block
    behavioral .v   → complex always block with case/if, blocking '=' for regs

Conversion engines used:
    .bench          → bench2rtl engine   (full gate-level structural Verilog)
    behavioral .v   → itc2rtl engine     (non-blocking + sensitivity fix)
    structural .v   → pass-through       (already AutoDFT-compatible)

Gate types supported in bench files (ISCAS and ITC-99):
    AND, AND2..ANDn      NAND, NAND2..NANDn      OR, OR2..ORn
    NOR, NOR2..NORn      XOR, XOR2..XORn        XNOR, XNOR2..XNORn
    NOT, INV, BUFF, BUF, ONE, ZERO

Usage:
    python3 all2rtl.py b14.bench                     # ITC-99 bench → struct .v
    python3 all2rtl.py s38584.bench                 # ISCAS bench → struct .v
    python3 all2rtl.py b14.v                        # ITC-99 behavioral → struct .v
    python3 all2rtl.py b14.bench b01.bench b02.bench   # batch convert
    python3 all2rtl.py circuits/                    # entire directory
    python3 all2rtl.py *.bench *.v                  # mixed batch
"""

import re
import sys
import os
import glob

# =====================================================================
# FORMAT DETECTION
# =====================================================================

def detect_format(filepath: str) -> str:
    """
    Return one of: 'bench' | 'structural_v' | 'behavioral_v' | 'unknown'

    Detection rules:
        .bench extension                           → 'bench'
        .v with >= 10 'assign' statements          → 'structural_v' (ISCAS-style)
        .v with 'case(' or blocking regs           → 'behavioral_v' (ITC-99-style)
        anything else                              → 'unknown'
    """

    ext = os.path.splitext(filepath)[1].lower()

    if ext == '.bench':
        return 'bench'

    if ext != '.v':
        return 'unknown'

    try:
        with open(filepath, 'r', errors='replace') as f:
            content = f.read()
    except OSError:
        return 'unknown'

    n_assign = len(re.findall(r'\bassign\b', content))
    has_case = bool(re.search(r'\bcase\s*\(', content))
    has_clk_always = bool(re.search(
        r'always\s*@\s*\([^)]*(?:posedge|negedge)', content))

    # Count blocking assignments inside always blocks (rough heuristic)
    # Any 'reg_name = expr' that is NOT '==' signals behavioral style
    has_blocking = bool(re.search(
        r'always\s*@[^;]+begin[\s\S]{0,2000}?[^<!=]\s*\w+\s*=(?!=)',
        content))

    if n_assign >= 10 and not has_case:
        return 'structural_v'

    if has_case or (has_clk_always and has_blocking):
        return 'behavioral_v'

    if n_assign >= 1:
        return 'structural_v'

    return 'unknown'


# =====================================================================
# BENCH ENGINE  (ISCAS + ITC-99 synthesized netlists)
# =====================================================================

# Canonical gate type from any suffix variant: AND2 → AND, NAND3 → NAND, etc.
_GATE_CANON = {
    'AND': 'AND', 'NAND': 'NAND', 'OR': 'OR', 'NOR': 'NOR',
    'XOR': 'XOR', 'XNOR': 'XNOR', 'NOT': 'NOT', 'INV': 'NOT',
    'BUFF': 'BUFF', 'BUF': 'BUFF', 'ONE': 'ONE', 'ZERO': 'ZERO',
}

def canonicalize_gate(gtype: str) -> str:
    """
    Map any gate type name to a canonical name.
    AND2 → AND, NAND3 → NAND, NOR2 → NOR, BUFF1 → BUFF, etc.
    Returns None if the gate type is unrecognized.
    """

    g = gtype.upper().rstrip('0123456789')     # strip trailing digits
    return _GATE_CANON.get(g)

def _gate_expression(canon: str, ins: list) -> str:
    """Build a Verilog expression for a canonical gate type."""
    if canon == 'NOT':
        return f'~{ins[0]}'
    if canon == 'BUFF':
        return ins[0]
    if canon == 'AND':
        return ' & '.join(ins)
    if canon == 'OR':
        return ' | '.join(ins)
    if canon == 'NAND':
        return f"~({' & '.join(ins)})"
    if canon == 'NOR':
        return f"~({' | '.join(ins)})"
    if canon == 'XOR':
        return ' ^ '.join(ins)
    if canon == 'XNOR':
        return f"~({' ^ '.join(ins)})"
    if canon == 'ONE':
        return "1'b1"
    if canon == 'ZERO':
        return "1'b0"
    return ins[0]      # fallback: wire passthrough

def _sanitize(name: str) -> str:
    """Make ISCAS/ITC-99 net names valid Verilog identifiers."""
    name = name.strip()

    if name and name[0].isdigit():
        name = 'n' + name

    name = re.sub(r'[^a-zA-Z0-9_]', '_', name)

    return name

def _parse_bench(filepath: str, verbose: bool = True):
    """
    Parse an ISCAS or ITC-99 synthesized .bench file.

    Returns (inputs, outputs, gates, dffs, skipped_lines).
        gates : list of (output_net, canon_gate_type, [input_nets])
        dffs  : list of (q_net, d_net)
    """

    inputs, outputs, gates, dffs = [], [], [], []
    skipped = []

    try:
        with open(filepath, 'r', errors='replace', encoding='utf-8') as f:
            lines = f.readlines()
    except (OSError, IOError) as e:
        raise IOError(f"Failed to read bench file {filepath}: {e}")

    for lineno, raw in enumerate(lines, 1):

        line = raw.strip()

        if not line or line.startswith('#'):
            continue

        # INPUT(net)
        m = re.match(r'INPUT\s*\(\s*(.+?)\s*\)', line, re.IGNORECASE)
        if m:
            inputs.append(_sanitize(m.group(1)))
            continue

        # OUTPUT(net)
        m = re.match(r'OUTPUT\s*\(\s*(.+?)\s*\)', line, re.IGNORECASE)
        if m:
            outputs.append(_sanitize(m.group(1)))
            continue

        # DFF(out) = in   OR   out = DFF(in)
        m = re.match(r'DFF\s*\(\s*(.+?)\s*\)\s*=\s*(\S+)', line, re.IGNORECASE)
        if m:
            dffs.append((_sanitize(m.group(1)), _sanitize(m.group(2))))
            continue

        m = re.match(r'(\S+)\s*=\s*DFF\s*\(\s*(.+?)\s*\)', line, re.IGNORECASE)
        if m:
            dffs.append((_sanitize(m.group(1)), _sanitize(m.group(2))))
            continue

        # out = GATE(in1, in2, ...)
        m = re.match(r'(\S+)\s*=\s*(\w+)\s*\(\s*([^)]+)\s*\)', line)
        if m:
            out = _sanitize(m.group(1))
            raw = m.group(2)
            ins = [_sanitize(x.strip()) for x in m.group(3).split(',')]

            canon = canonicalize_gate(raw)

            if canon:
                gates.append((out, canon, ins))
            else:
                skipped.append((lineno, f"Unknown gate '{raw}'"))

            continue

        # Not matched
        if line and not line.startswith('//'):
            skipped.append((lineno, f"Unparsed: {line[:60]}"))

    return inputs, outputs, gates, dffs, skipped


def _generate_bench_verilog(module_name: str, inputs: list, outputs: list,
                            gates: list, dffs: list) -> str:
    """Generate ISCAS-style structural Verilog from parsed bench components."""

    has_seq = bool(dffs)

    gate_outs = {g[0] for g in gates}
    dff_outs = {d[0] for d in dffs}
    all_out = set(outputs)

    # Internal wires: gate outputs not exposed as primary outputs or DFF outputs
    int_wires = gate_outs - all_out - dff_outs

    seq_ports = ['clk', 'rst_n'] if has_seq else []
    port_list = inputs + seq_ports + outputs
    L = []

    L += [
        f'// {"=" * 58}',
        f'// {module_name}.v — Generated by all2rtl.py',
        f'//',
        f'// Primary Inputs  : {len(inputs)}',
        f'// Primary Outputs : {len(outputs)}',
        f'// Gate instances  : {len(gates)}',
        f'// DFF instances   : {len(dffs)}',
        f'// Circuit type    : {"Sequential" if has_seq else "Combinational"}',
        f'// {"=" * 58}',
        '',
        f'module {module_name} (',
        f'    {", ".join(port_list)}',
        f');',
        '',
    ]

    # Port declarations
    L.append('    // Primary inputs')

    for p in inputs:
        L.append(f'    input  {p};')

    if has_seq:
        L += ['', '    // Clock and reset']
        L.append('    input  clk;')
        L.append('    input  rst_n;')

    L += ['', '    // Primary outputs']

    for p in outputs:
        if p in dff_outs:
            L.append(f'    output reg {p};')
        else:
            L.append(f'    output     {p};')

    if int_wires:
        L += ['', '    // Internal wires']

        for w in sorted(int_wires):
            L.append(f'    wire {w};')

    if dff_outs:
        L += ['', '    // Sequential registers (DFF outputs)']

        for d in sorted(dff_outs):
            if d not in all_out:
                L.append(f'    reg  {d};')

    # Combinational logic
    if gates:
        L += ['', '    // ── Combinational Logic ' + '─' * 36]

        for out, canon, ins in gates:
            expr = _gate_expression(canon, ins)
            L.append(f'    assign {out} = {expr};')

    # Sequential always block
    if dffs:
        L += [
            '',
            '    // ── Sequential Logic (D Flip-Flops) ' + '─' * 24,
            '    always @(posedge clk or negedge rst_n) begin',
            '        if (!rst_n) begin',
        ]

        for q, _ in dffs:
            L.append(f"            {q} <= 1'b0;")

        L += ['        end else begin']

        for q, d in dffs:
            L.append(f'            {q} <= {d};')

        L += ['        end', '    end']

    L += ['', 'endmodule']

    return '\n'.join(L)


def convert_bench(src: str, dst: str, verbose: bool = True) -> dict:
    """Convert ISCAS or ITC-99 .bench file to structural Verilog. Returns stats dict."""

    module_name = re.sub(
        r'[^a-zA-Z0-9_]',
        '_',
        os.path.splitext(os.path.basename(src))[0]
    )

    if module_name[0].isdigit():
        module_name = 'm' + module_name

    inputs, outputs, gates, dffs, skipped = _parse_bench(src, verbose)

    verilog = _generate_bench_verilog(
        module_name,
        inputs,
        outputs,
        gates,
        dffs
    )

    try:
        with open(dst, 'w') as f:
            f.write(verilog)
    except (OSError, IOError) as e:
        raise IOError(f"Failed to write Verilog to {dst}: {e}")

    return {
        'inputs': len(inputs),
        'outputs': len(outputs),
        'gates': len(gates),
        'dffs': len(dffs),
        'skipped': len(skipped),
        'lines': len(verilog.splitlines()),
    }


# =====================================================================
# BEHAVIORAL VERILOG ENGINE  (ITC-99 .v files)
# =====================================================================

def _extract_params(text: str) -> dict:
    params = {}

    for m in re.finditer(
        r'\bparameter\s+(?:integer\s+)?(\w+)\s*=\s*(\d+)\s*[,;]',
        text,
        re.IGNORECASE
    ):
        params[m.group(1)] = m.group(2)

    return params


def _substitute_params(text: str, params: dict) -> str:
    for name, val in sorted(params.items(), key=lambda x: -len(x[0])):
        text = re.sub(r'\b' + re.escape(name) + r'\b(?!\s*=)', val, text)

    return text


def _extract_reg_names(text: str) -> set:
    regs = set()

    for m in re.finditer(
        r'\breg\b\s*(?:signed\s+)?(?:\[\d+\s*:\s*\d+\]\s+)?'
        r'([\w,\s]+?)\s*;',
        text,
        re.IGNORECASE
    ):
        for tok in m.group(1).split(','):
            t = tok.strip()
            if re.match(r'^\w+$', t):
                regs.add(t)

    for m in re.finditer(
        r'\boutput\s+reg\b\s*(?:\[\d+\s*:\s*\d+\]\s+)?(\w+)\s*;',
        text,
        re.IGNORECASE
    ):
        regs.add(m.group(1))

    return regs


def _fix_sensitivity_lists(text: str) -> str:
    def replace(m):
        inner = m.group(1)

        if 'posedge' in inner or 'negedge' in inner:
            inner = re.sub(r'\s*,\s*', ' or ', inner)

        return f'@({inner})'

    return re.sub(r'@\(([^)]+)\)', replace, text)


def _fix_reset_conditions(text: str) -> str:
    subs = [
        (r'if\s*\(\s*(\w+)\s*==\s*1\'b1\s*\)', r'if (\1)'),
        (r'if\s*\(\s*1\'b1\s*==\s*(\w+)\s*\)', r'if (\1)'),
        (r'if\s*\(\s*(\w+)\s*==\s*1\'b0\s*\)', r'if (!\1)'),
        (r'if\s*\(\s*1\'b0\s*==\s*(\w+)\s*\)', r'if (!\1)'),
        (r'if\s*\(\s*(\w+)\s*==\s*1\s*\)',     r'if (\1)'),
        (r'if\s*\(\s*(\w+)\s*==\s*0\s*\)',     r'if (!\1)'),
    ]

    for pat, repl in subs:
        text = re.sub(pat, repl, text)

    return text


def _find_clocked_ranges(text: str) -> list:
    hdr_pat = re.compile(
        r'\balways\s*@\s*\([^)]*(?:posedge|negedge)[^)]*\)',
        re.IGNORECASE
    )

    ranges = []

    for hdr in hdr_pat.finditer(text):

        start, body_at = hdr.start(), hdr.end()

        bm = re.search(r'\bbegin\b', text[body_at:body_at + 300])

        if not bm:
            semi = text.find(';', body_at)

            if semi != -1:
                ranges.append((start, semi + 1))

            continue

        scan_from = body_at + bm.end()

        depth, i = 1, scan_from
        while i < len(text) and depth > 0:

            comp = re.match(
                r'\b(endmodule|endcase|endfunction|endtask|endgenerate)\b',
                text[i:]
            )

            if comp:
                i += comp.end()
                continue

            if re.match(r'\bbegin\b', text[i:]):
                depth += 1
                i += 5
                continue

            em = re.match(r'\bend\b', text[i:])

            if em:
                depth -= 1
                i += em.end()

                if depth == 0:
                    ranges.append((start, i))
                    break

                continue

            i += 1

    return ranges


def _convert_blocking_in_range(text: str, s: int, e: int,
                               reg_names: set) -> str:

    block = text[s:e]

    for reg in sorted(reg_names, key=len, reverse=True):
        r = re.escape(reg)

        pat = re.compile(
            r'(\b' + r + r'\b(?:\s*\[[^\]]*\])*)(\s*)=(?!=)'
        )

        block = pat.sub(r'\1\2<=', block)

    return text[:s] + block + text[e:]


def convert_behavioral_v(src: str, dst: str, verbose: bool = True) -> dict:
    """Apply itc2rtl transformations to ITC-99 behavioral Verilog."""

    try:
        with open(src, 'r', errors='replace') as f:
            text = f.read()
    except (OSError, IOError) as e:
        raise IOError(f"Failed to read behavioral Verilog {src}: {e}")

    params = _extract_params(text)
    reg_names = _extract_reg_names(text)

    text = _fix_sensitivity_lists(text)
    text = _fix_reset_conditions(text)

    ranges = _find_clocked_ranges(text)

    for s, e in reversed(ranges):
        text = _convert_blocking_in_range(text, s, e, reg_names)

    text = _substitute_params(text, params)

    header = (
        f'// {"=" * 58}\n'
        f'// Generated by all2rtl.py (itc2rtl engine)\n'
        f'// Source: {os.path.basename(src)}\n'
        f'// Transformations: sensitivity list, reset conditions,\n'
        f'// blocking→non-blocking, parameter substitution\n'
        f'// {"=" * 58}\n'
    )

    try:
        with open(dst, 'w') as f:
            f.write(header + text)
    except (OSError, IOError) as e:
        raise IOError(f"Failed to write to {dst}: {e}")

    return {
        'params': len(params),
        'regs': len(reg_names),
        'blocks': len(ranges),
        'lines': len(text.splitlines()),
    }


# =====================================================================
# PASS-THROUGH  (already structural Verilog)
# =====================================================================

def passthrough_v(src: str, dst: str) -> dict:
    """Copy structural Verilog with a header note."""

    try:
        with open(src, 'r', errors='replace') as f:
            text = f.read()
    except (OSError, IOError) as e:
        raise IOError(f"Failed to read {src}: {e}")

    n_assign = len(re.findall(r'\bassign\b', text))
    n_dff = len(re.findall(r'<=', text))

    if src != dst:
        try:
            with open(dst, 'w') as f:
                f.write(text)
        except (OSError, IOError) as e:
            raise IOError(f"Failed to write to {dst}: {e}")

    return {'assigns': n_assign, 'nbas': n_dff, 'lines': len(text.splitlines())}


# =====================================================================
# UNIVERSAL DRIVER
# =====================================================================

def convert_file(src: str, out_dir: str = None) -> tuple:
    """
    Auto-detect format and convert src to ISCAS-style structural Verilog.
    Returns (dst_path, format_detected, stats_dict).
    """

    base = os.path.splitext(os.path.basename(src))[0]

    # Output directory: same as source unless overridden
    d = out_dir if out_dir else os.path.dirname(os.path.abspath(src))
    dst = os.path.join(d, base + '_struct.v')

    fmt = detect_format(src)

    if fmt == 'bench':
        stats = convert_bench(src, dst, verbose=False)

    elif fmt == 'behavioral_v':
        stats = convert_behavioral_v(src, dst, verbose=False)

    elif fmt == 'structural_v':
        stats = passthrough_v(src, dst)
        dst = src          # already good, no new file needed

    else:
        stats = {}
        dst = None

    return dst, fmt, stats


def collect_files(args: list) -> list:
    """Expand directories and globs from argv into a flat list of file paths."""
    files = []

    for arg in args:

        if os.path.isdir(arg):
            for ext in ('*.bench', '*.v'):
                files.extend(glob.glob(os.path.join(arg, ext)))

        elif '*' in arg or '?' in arg:
            files.extend(glob.glob(arg))

        elif os.path.isfile(arg):
            files.append(arg)

        else:
            print(f'  [WARN] Not found: {arg}')

    return files


# =====================================================================
# ENTRY POINT
# =====================================================================

def main():

    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(0)

    files = collect_files(sys.argv[1:])

    if not files:
        print('[ERROR] No input files found.')
        sys.exit(1)

    SEP = '=' * 70

    print(f'\n{SEP}')
    print(f'  all2rtl — Universal Circuit Converter → AutoDFT Structural Verilog')
    print(SEP)
    print(f'  Files to process: {len(files)}\n')

    results = []

    for src in sorted(files):

        name = os.path.basename(src)
        fmt = detect_format(src)

        tag = {
            'bench': 'ISCAS/ITC-99 bench',
            'behavioral_v': 'ITC-99 behavioral .v',
            'structural_v': 'ISCAS structural .v [pass-through]',
            'unknown': 'UNKNOWN FORMAT',
        }.get(fmt, fmt)

        print(f'  {name:<30} → {tag}')

        if fmt == 'unknown':
            print(f'      [SKIP] Cannot determine format.')

            results.append((name, fmt, None, {}))
            continue

        try:
            dst, fmt_used, stats = convert_file(src)
            dst_name = os.path.basename(dst) if dst else '-'

            results.append((name, fmt, dst_name, stats))

            if fmt == 'bench':
                print(f'      Output : {dst_name}')
                print(f'      IOs    : {stats["inputs"]} in / {stats["outputs"]} out')
                print(f'      Gates  : {stats["gates"]}   DFFs: {stats["dffs"]}')

                if stats['skipped']:
                    print(f'      [WARN] {stats["skipped"]} unrecognized gate lines skipped')

            elif fmt == 'behavioral_v':
                print(f'      Output : {dst_name}')
                print(
                    f'      Regs→FFs: {stats["regs"]}   '
                    f'Params: {stats["params"]}   '
                    f'Blocks: {stats["blocks"]}'
                )

            elif fmt == 'structural_v':
                print(
                    f'      [OK] Already structural '
                    f'({stats["assigns"]} assigns) — no conversion needed'
                )

        except Exception as ex:
            print(f'      [ERROR] {ex}')
            results.append((name, fmt, None, {}))

        print()

    # ── Summary table ───────────────────────────────────────────────
    print(SEP)
    print('  CONVERSION SUMMARY')
    print(SEP)

    print(f'  {"Source":<30} {"Format":<25} {"Output":<30}')
    print(f'  {"-"*30} {"-"*25} {"-"*30}')

    for name, fmt, dst_name, stats in results:

        tag = {
            'bench': 'bench→structural',
            'behavioral_v': 'behavioral→struct',
            'structural_v': 'pass-through',
            'unknown': 'SKIPPED',
        }.get(fmt, fmt)

        out = dst_name if dst_name else '-'

        print(f'  {name:<30} {tag:<25} {out:<30}')

    converted = sum(1 for _, f, d, _ in results if d and f != 'structural_v')
    passed    = sum(1 for _, f, d, _ in results if f == 'structural_v')
    skipped   = sum(1 for _, f, d, _ in results if not d)

    print(f'\n  Converted : {converted}')
    print(f'  Passed    : {passed} (already structural)')
    print(f'  Skipped   : {skipped}')

    print(SEP)

    # ── AutoDFT next steps ─────────────────────────────────────────
    struct_files = [
        dst for _, f, dst, _ in results
        if dst and f != 'structural_v' and dst.endswith('_struct.v')
    ]

    if struct_files:

        print('\n  Run AutoDFT on converted files:')

        for sf in struct_files:
            base = os.path.splitext(sf)[0]
            print(f'      python3 main.py --input {sf} --output {base}_report')

    print()


if __name__ == '__main__':
    main()
