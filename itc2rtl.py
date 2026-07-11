#!/usr/bin/env python3
"""
itc2rtl.py — Convert ITC-99 Behavioral Verilog to AutoDFT-Compatible Structural RTL

ITC-99 circuits use behavioral coding style that AutoDFT cannot parse correctly:
  - Comma-separated sensitivity lists:   @(posedge clk, posedge rst)
  - Complex reset comparisons:           if(reset == 1'b1)
  - Blocking assignments (=) for regs:   MAR = reg3 % 2**20;
  - Named parameter constants:           parameter FETCH = 0;

AutoDFT's verilog_parser.py requires:
  - 'or'-separated sensitivity lists:    @(posedge clk or posedge rst)
  - Simple reset conditions:             if(reset) or if(!reset)
  - Non-blocking assignments (<=):       MAR <= reg3 % 2**20;
  - Numeric literals in case/if bodies

This script performs four targeted transformations:
  1. Flatten parameters — substitute numeric values for named constants
  2. Normalize sensitivity lists — comma → 'or'
  3. Normalize reset conditions — == 1'b1/1'b0 → bare signal / negation
  4. Convert blocking → non-blocking — reg = expr becomes reg <= expr
     (only inside clocked always blocks; combinational always blocks untouched)

Usage:
    python3 itc2rtl.py b14.v                     # output: b14_struct.v
    python3 itc2rtl.py b14.v b14_out.v          # explicit output path
    python3 itc2rtl.py b01.v b02.v b14.v        # batch: converts each to *_struct.v
"""

import re
import sys
import os

# ── Parameter extraction ────────────────────────────────────────────────────

def extract_params(text: str) -> dict:
    """
    Return {NAME: value_str} for all 'parameter NAME = integer;' declarations.
    Only simple integer literals are substituted (not expressions or hex).
    """

    params = {}

    pat = re.compile(
        r'\bparameter\s+(?:integer\s+)?(\w+)\s*=\s*(\d+)\s*[;,]',
        re.IGNORECASE
    )

    for m in pat.finditer(text):
        params[m.group(1)] = m.group(2)

    return params


def substitute_params(text: str, params: dict) -> str:
    """
    Replace parameter names with numeric values everywhere EXCEPT in
    parameter declaration lines (avoids 'parameter 0 = 0;').
"""

    if not params:
        return text

    for name, val in sorted(params.items(), key=lambda x: -len(x[0])):
        # Skip substitution if name is immediately followed by optional space + '='
        # (that is the declaration itself: 'parameter FETCH = 0')
        text = re.sub(
            r'\b' + re.escape(name) + r'\b(?!\s*=)',
            val,
            text
        )

    return text


# ── Reg name extraction ─────────────────────────────────────────────────────

def extract_reg_names(text: str) -> set:
    """
    Return the set of all declared reg variable base names in the module.
    Handles: reg name;  reg [w:0] name;  reg signed [w:0] a, b, c;
             output reg [w:0] name;
    """

    regs = set()

    # reg [signed] [width] name1, name2, ...;
    pat = re.compile(
        r'\breg\b\s*(?:signed\s+)?(?:\[\d+\s*:\s*\d+\]\s+)?'
        r'([\w,\s]+?)\s*;',
        re.IGNORECASE
    )

    for m in pat.finditer(text):
        for tok in m.group(1).split(','):
            name = tok.strip()

            if re.match(r'^\w+$', name):
                regs.add(name)

    # output reg [width] name;
    pat2 = re.compile(
        r'\boutput\s+reg\b\s*(?:\[\d+\s*:\s*\d+\]\s+)?(\w+)\s*;',
        re.IGNORECASE
    )

    for m in pat2.finditer(text):
        regs.add(m.group(1))

    return regs


# ── Sensitivity list normalization ──────────────────────────────────────────

def fix_sensitivity_lists(text: str) -> str:
    """
    In clocked always @(...) sensitivity lists, replace commas with ' or '.
    Only modifies sensitivity lists that contain posedge/negedge.
    Example: @(posedge clk, posedge rst)  →  @(posedge clk or posedge rst)
"""

    def replace_sens(m):
        inner = m.group(1)

        if 'posedge' in inner or 'negedge' in inner:
            inner = re.sub(r'\s*,\s*', ' or ', inner)

        return f'@({inner})'

    return re.sub(r'@\(([^)]+)\)', replace_sens, text)


# ── Reset condition normalization ───────────────────────────────────────────

def fix_reset_conditions(text: str) -> str:
    """
    Simplify reset comparisons so verilog_parser.py can split reset/functional blocks.

    Patterns handled:
        if(rst == 1'b1)   →  if (rst)
        if(1'b1 == rst)   →  if (rst)
        if(rst == 1'b0)   →  if (!rst)
        if(1'b0 == rst)   →  if (!rst)
        if(rst == 1)      →  if (rst)
        if(rst == 0)      →  if (!rst)
    """

    subs = [
        # if(sig == 1'b1) → if (sig)
        (r'if\s*\(\s*(\w+)\s*==\s*1\'b1\s*\)', r'if (\1)'),
        (r'if\s*\(\s*1\'b1\s*==\s*(\w+)\s*\)', r'if (\1)'),

        # if(sig == 1'b0) → if (!sig)
        (r'if\s*\(\s*(\w+)\s*==\s*1\'b0\s*\)', r'if (!\1)'),
        (r'if\s*\(\s*1\'b0\s*==\s*(\w+)\s*\)', r'if (!\1)'),

        # if(sig == 1) → if (sig)
        (r'if\s*\(\s*(\w+)\s*==\s*1\s*\)',     r'if (\1)'),

        # if(sig == 0) → if (!sig)
        (r'if\s*\(\s*(\w+)\s*==\s*0\s*\)',     r'if (!\1)'),
    ]

    for pattern, repl in subs:
        text = re.sub(pattern, repl, text)

    return text


# ── Clocked always block locator ────────────────────────────────────────────

def find_clocked_always_ranges(text: str) -> list:
    """
    Return list of (start, end) character index pairs for every clocked
    always block (those whose sensitivity list contains posedge or negedge).
    Combinational always @(*) blocks are intentionally excluded.
    """

    hdr_pat = re.compile(
        r'\balways\s*@\s*\([^)]*(?:posedge|negedge)[^)]*\)',
        re.IGNORECASE
    )

    ranges = []
    for hdr in hdr_pat.finditer(text):
        start = hdr.start()
        body_at = hdr.end()

        # Find 'begin' keyword after the @(...) header
        bm = re.search(r'\bbegin\b', text[body_at:body_at + 300])

        if not bm:
            # Single-statement always (no begin/end)
            semi = text.find(';', body_at)

            if semi != -1:
                ranges.append((start, semi + 1))

            continue

        # Track nested begin…end depth.
        # endcase / endmodule / endfunction do NOT decrement begin…end depth.
        scan_from = body_at + bm.end()

        depth = 1
        i = scan_from

        while i < len(text) and depth > 0:

            # Try to match 'end' compound keywords first to skip them cleanly
            comp = re.match(
                r'\b(endmodule|endcase|endfunction|endtask|endgenerate)\b',
                text[i:]
            )

            if comp:
                i += comp.end()
                continue

            # Plain 'begin'
            if re.match(r'\bbegin\b', text[i:]):
                depth += 1
                i += 5
                continue

            # Plain 'end' (word boundary check: next char not alphanumeric/_)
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


# ── Blocking → non-blocking converter ───────────────────────────────────────

def convert_blocking_in_range(
    text: str,
    blk_start: int,
    blk_end: int,
    reg_names: set
) -> str:
    """
Within text[blk_start:blk_end], replace every blocking assignment
    'reg_name [opt_index] = expr' with 'reg_name [opt_index] <= expr'
    for all known reg variable names.

    Safe against:
        ==  (comparison)      — negative lookahead (?! =)
        <=  (already NBA)     — pattern can't match (= preceded by <)
        >=  (comparison)      — pattern can't match (= preceded by >)
    """

    block = text[blk_start:blk_end]
    changed = block

    # Process longest names first to avoid partial-name substitution
    for reg in sorted(reg_names, key=len, reverse=True):
        r = re.escape(reg)

        pat = re.compile(
            r'(\b' + r + r'\b'          # reg name (word-bounded)
            r'(?:\s*\[[^\]]+\])*)'      # optional bit/range index
            r'(\s*)=(?!=)'              # = not preceded by < and not ==
        )

        # Only replace when the = is not already part of <=
        # (The pattern won't match '<=': after matching 'reg_name'
        # the next non-index char would be '<', then '=' — but our pattern
        # tries '=' after optional whitespace; '<' fails the '=' match.)
        changed = pat.sub(r'\1\2<=', changed)

    return text[:blk_start] + changed + text[blk_end:]


# ── Unsupported construct scanner ───────────────────────────────────────────

def scan_unsupported(text: str) -> list:
    """
    Return list of (line_number, description) for constructs that
    AutoDFT's simulator may not fully evaluate.
    """

    warnings = []

    checks = [
        (r'\*\*',                    'Power operator (**) — may not simulate in AutoDFT'),
        (r'\bmodule\s+\w+\s+\w+\s*\(', 'Module instantiation — structural hierarchy not supported'),
        (r'\$\w+',                   'System task/function ($...) — ignored by AutoDFT'),
        (r'\bfor\s*\(',              'For loop — not supported by AutoDFT parser'),
        (r'\bwhile\s*\(',            'While loop — not supported by AutoDFT parser'),
        (r'\bfunction\b',            'Function definition — not supported by AutoDFT parser'),
        (r'\btask\b',                'Task definition — not supported by AutoDFT parser'),
    ]

    for lineno, line in enumerate(text.splitlines(), 1):
        stripped = re.sub(r'//.*', '', line)    # strip inline comments

        for pattern, desc in checks:
            if re.search(pattern, stripped):
                warnings.append((lineno, desc))
                break

    return warnings
# ── Main converter ───────────────────────────────────────────────────────────

def convert(src: str, dst: str = None) -> str:
    """
    Convert ITC-99 behavioral Verilog at 'src' to AutoDFT-compatible RTL.
    Returns path to the output file written.
    """

    if not os.path.isfile(src):
        print(f'[ERROR] File not found: {src}')
        sys.exit(1)

    # Auto-name output
    if dst is None:
        base = os.path.splitext(os.path.basename(src))[0]
        dst = base + '_struct.v'

    SEP = '=' * 60

    print(f'\n{SEP}')
    print(f'  itc2rtl — ITC-99 Behavioral Verilog → AutoDFT RTL')
    print(SEP)
    print(f'  Input  : {src}')
    print(f'  Output : {dst}')

    with open(src, 'r') as f:
        text = f.read()

    # ── Step 1: Extract parameters & reg names ────────────────────────────
    params = extract_params(text)
    reg_names = extract_reg_names(text)

    print(f'\n  [1/5] Parameters found  : {len(params)}')

    for k, v in sorted(params.items()):
        print(f'        {k} = {v}')

    print(f'\n  [2/5] Reg variables found: {len(reg_names)}')
    print(f'        {", ".join(sorted(reg_names))}')

    # ── Step 2: Sensitivity list normalization ────────────────────────────
    text = fix_sensitivity_lists(text)
    print(f'\n  [3/5] Sensitivity lists  : normalized (comma → or)')

    # ── Step 3: Reset condition normalization ─────────────────────────────
    text = fix_reset_conditions(text)
    print(f'  [4/5] Reset conditions   : normalized (== 1\'b1 → bare, == 1\'b0 → negated)')

    # ── Step 4: Blocking → non-blocking in clocked always blocks ──────────
    ranges = find_clocked_always_ranges(text)

    print(f'\n  [5/5] Clocked always blocks found: {len(ranges)}')

    # Apply in reverse order so character positions remain valid after each edit
    for blk_start, blk_end in reversed(ranges):
        text = convert_blocking_in_range(text, blk_start, blk_end, reg_names)

        print(
            f'          Converted blocking→NBA in block [{blk_start}:{blk_end}]'
        )

    # ── Step 5: Parameter substitution ────────────────────────────────────
    text = substitute_params(text, params)

    # ── Step 6: Prepend conversion header ─────────────────────────────────
    module_name = re.search(r'\bmodule\s+(\w+)', text)
    mname = module_name.group(1) if module_name else os.path.splitext(os.path.basename(src))[0]

    header = '\n'.join([
        '//' + '=' * 58,
        f'// {mname}_struct.v — Generated by itc2rtl.py',
        f'// Source: {os.path.basename(src)}',
        '//',
        '// Transformations applied for AutoDFT compatibility:',
        '//   1. Parameter constants substituted with numeric values',
        '//   2. Sensitivity list commas replaced with "or"',
        '//   3. Reset conditions normalized (== 1\'b1 → bare signal)',
        '//   4. Blocking (=) → non-blocking (<=) in clocked always blocks',
        '//',
        f'// Reg variables converted to flip-flops ({len(reg_names)} total):',
        '//   ' + ', '.join(sorted(reg_names)),
        '//' + '=' * 58,
        '',
    ])

    text = header + text

    # ── Step 7: Warn about unsupported constructs ──────────────────────────
    warns = scan_unsupported(text)

    if warns:
        print(f'\n  [WARNINGS] {len(warns)} potentially unsupported construct(s):')

        seen = set()

        for lineno, desc in warns:
            if desc not in seen:
                print(f'        Line {lineno:4d}: {desc}')
                seen.add(desc)

    else:
        print('\n  No unsupported constructs detected.')

    # ── Write output ───────────────────────────────────────────────────────
    with open(dst, 'w') as f:
        f.write(text)

    line_count = len(text.splitlines())

    print(f'\n{SEP}')
    print(f'  Conversion complete!')
    print(f'  Output saved : {dst}')
    print(f'  Lines        : {line_count}')
    print(f'  Regs→FFs     : {len(reg_names)} variable(s)')
    print(SEP)

    return dst


# ── Entry point ─────────────────────────────────────────────────────────────

if __name__ == '__main__':
    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(0)

    args = sys.argv[1:]

    if len(args) == 1:
        # Single file → auto-name output
        convert(args[0])

    elif len(args) == 2 and args[1].endswith('.v') and not os.path.isdir(args[1]):
        # Two args: src.v dst.v
        convert(args[0], args[1])

    else:
        # Batch: convert each .v file to *_struct.v
        for src in args:
            if src.endswith('.v'):
                convert(src)
            else:
                print(f'[SKIP] Not a .v file: {src}')
