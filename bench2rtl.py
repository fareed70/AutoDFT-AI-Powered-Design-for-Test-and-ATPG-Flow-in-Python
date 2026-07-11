#!/usr/bin/env python3
"""
bench2rtl.py — Convert ISCAS Standard Netlist (.bench) to RTL Verilog

Supports:
    ISCAS'85 combinational circuits: AND, OR, NOT, NAND, NOR, XOR, XNOR, BUFF, BUF
    ISCAS'89 sequential circuits  : all above + DFF (D flip-flop)

Input format (.bench):
    INPUT(net_name)
    OUTPUT(net_name)
    gate_out = GATE_TYPE(in1, in2, ...)
    dff_out  = DFF(d_input)       # sequential only

Output: Behavioral RTL Verilog compatible with AutoDFT tool

Usage:
    python3 bench2rtl.py c17.bench c17.v
    python3 bench2rtl.py s27.bench s27.v
    python3 bench2rtl.py circuit.bench      # auto-names output
"""

import re
import sys
import os


# ── Supported gate types ─────────────────────────────────────────────────────

COMBINATIONAL_GATES = {
    'AND', 'OR', 'NOT', 'NAND', 'NOR', 'XOR', 'XNOR',
    'BUFF', 'BUF', 'INV',
}


# ── Net name sanitizer ──────────────────────────────────────────────────────

def sanitize(name: str) -> str:
    """
    Convert ISCAS net names to valid Verilog identifiers.
    ISCAS uses names like '1gat', '22gat', '3' which start with digits.
    Verilog identifiers must start with a letter or underscore.
    """

    name = name.strip()

    # If starts with digit, prefix with 'n'
    if name and name[0].isdigit():
        name = 'n' + name

    # Replace any remaining non-alphanumeric chars with underscore
    name = re.sub(r'[^a-zA-Z0-9_]', '_', name)

    return name


# ── Parser ──────────────────────────────────────────────────────────────────

def parse_bench(filepath: str):
    """
    Parse ISCAS .bench file and extract circuit components.

    Returns:
        inputs  : list of primary input net names
        outputs : list of primary output net names
        gates   : list of (output, gate_type, [input_nets])
        dffs    : list of (output_net, d_input_net)
    """

    inputs = []
    outputs = []
    gates = []
    dffs = []

    print(f"\n  Parsing: {filepath}")

    with open(filepath, 'r') as f:
        raw_lines = f.readlines()

    for lineno, line in enumerate(raw_lines, 1):
        line = line.strip()

        # Skip blank lines and comments
        if not line or line.startswith('#'):
            continue

        # ── INPUT declaration ──────────────────────────────────────────────
        m = re.match(r'INPUT\s*\(\s*(\S+?)\s*\)', line, re.IGNORECASE)

        if m:
            net = sanitize(m.group(1))
            inputs.append(net)

            print(f"    Line {lineno:4d}: INPUT  → {net}")
            continue

        # ── OUTPUT declaration ─────────────────────────────────────────────
        m = re.match(r'OUTPUT\s*\(\s*(\S+?)\s*\)', line, re.IGNORECASE)

        if m:
            net = sanitize(m.group(1))
            outputs.append(net)

            print(f"    Line {lineno:4d}: OUTPUT → {net}")
            continue

        # ── DFF: DFF(out) = in   OR   out = DFF(in) ──────────────────────
        m = re.match(
            r'DFF\s*\(\s*(\S+?)\s*\)\s*=\s*(\S+)',
            line,
            re.IGNORECASE
        )

        if m:
            q = sanitize(m.group(1))
            d = sanitize(m.group(2))

            dffs.append((q, d))

            print(f"    Line {lineno:4d}: DFF    → Q={q}  D={d}")
            continue

        m = re.match(
            r'(\S+)\s*=\s*DFF\s*\(\s*(\S+?)\s*\)',
            line,
            re.IGNORECASE
        )

        if m:
            q = sanitize(m.group(1))
            d = sanitize(m.group(2))
            dffs.append((q, d))

            print(f"    Line {lineno:4d}: DFF    → Q={q}  D={d}")
            continue

        # ── Gate: out = GATE(in1, in2, ...) ───────────────────────────────
        m = re.match(
            r'(\S+)\s*=\s*(\w+)\s*\(\s*([^)]+)\s*\)',
            line
        )

        if m:
            out = sanitize(m.group(1))
            gtype = m.group(2).upper()
            ins = [sanitize(x.strip()) for x in m.group(3).split(',')]

            if gtype in COMBINATIONAL_GATES or \
               gtype.startswith('AND') or \
               gtype.startswith('OR'):

                gates.append((out, gtype, ins))

                print(
                    f"    Line {lineno:4d}: "
                    f"{gtype:<6} → {out} = "
                    f"{gtype}({', '.join(ins)})"
                )

            else:
                print(
                    f"    Line {lineno:4d}: "
                    f"UNKNOWN gate type '{gtype}' — skipped"
                )

            continue

        print(f"    Line {lineno:4d}: UNPARSED — '{line}'")

    print(f"\n  Parse summary:")
    print(f"    Primary inputs  : {len(inputs)}")
    print(f"    Primary outputs : {len(outputs)}")
    print(f"    Gate instances  : {len(gates)}")
    print(f"    DFF instances   : {len(dffs)}")

    return inputs, outputs, gates, dffs


# ── Gate expression builder ─────────────────────────────────────────────────

def gate_expression(gtype: str, ins: list) -> str:
    """Convert gate type + inputs to Verilog expression."""

    if gtype in ('NOT', 'INV'):
        return f"~{ins[0]}"
    elif gtype in ('BUFF', 'BUF'):
        return ins[0]
    elif gtype == 'AND':
        return ' & '.join(ins)
    elif gtype == 'OR':
        return ' | '.join(ins)
    elif gtype == 'NAND':
        return f"~({' & '.join(ins)})"
    elif gtype == 'NOR':
        return f"~({' | '.join(ins)})"
    elif gtype == 'XOR':
        return ' ^ '.join(ins)
    elif gtype == 'XNOR':
        return f"~({' ^ '.join(ins)})"
    else:
        # Unknown gate — treat as wire passthrough of first input
        return ins[0]
# ── Verilog generator ───────────────────────────────────────────────────────

def generate_verilog(
    module_name: str,
    inputs: list,
    outputs: list,
    gates: list,
    dffs: list
) -> str:
    """Generate RTL Verilog from parsed bench components."""

    has_seq = len(dffs) > 0

    gate_outs = {g[0] for g in gates}
    dff_outs = {d[0] for d in dffs}
    all_inputs = set(inputs)
    all_outputs = set(outputs)

    # Internal wires: gate outputs that are not primary outputs
    internal_wires = gate_outs - all_outputs - dff_outs

    # Determine port list
    extra_ports = ['clk', 'rst_n'] if has_seq else []
    port_list = inputs + extra_ports + outputs

    lines = []

    # ── File header ────────────────────────────────────────────────────────
    lines += [
        f"// ===============================================================",
        f"// {module_name}.v — Generated by bench2rtl.py",
        f"// Converted from ISCAS .bench netlist to RTL Verilog",
        f"// Compatible with AutoDFT tool",
        f"//",
        f"// Primary Inputs  : {len(inputs)}",
        f"// Primary Outputs : {len(outputs)}",
        f"// Gate instances  : {len(gates)}",
        f"// DFF instances   : {len(dffs)}",
        f"// Circuit type    : {'Sequential (ISCAS-89)' if has_seq else 'Combinational (ISCAS-85)'}",
        f"// ===============================================================",
        "",
        f"module {module_name} (",
        f"    {', '.join(port_list)}",
        f");",
        "",
    ]

    # ── Port declarations ─────────────────────────────────────────────────
    lines.append("    // Primary inputs")

    for inp in inputs:
        lines.append(f"    input  {inp};")

    if has_seq:
        lines.append("")
        lines.append("    // Clock and reset (added for sequential design)")
        lines.append("    input  clk;")
        lines.append("    input  rst_n;")

    lines.append("")
    lines.append("    // Primary outputs")

    for out in outputs:
# Output driven by DFF is a reg, others are wire
        if out in dff_outs:
            lines.append(f"    output reg {out};")
        else:
            lines.append(f"    output     {out};")

    # ── Internal wire declarations ─────────────────────────────────────────
    if internal_wires:
        lines += ["", "    // Internal wires (intermediate gate outputs)"]

        for w in sorted(internal_wires):
            lines.append(f"    wire {w};")

    # ── DFF register declarations ──────────────────────────────────────────
    if dff_outs:
        lines += ["", "    // Sequential registers (DFF outputs)"]

        for d in sorted(dff_outs):
            if d not in all_outputs:      # not already declared as output reg
                lines.append(f"    reg  {d};")

    # ── Combinational assign statements ────────────────────────────────────
    if gates:
        lines += ["", "    // ── Combinational Logic ─────────────────────"]

        for out, gtype, ins in gates:
            expr = gate_expression(gtype, ins)
            lines.append(f"    assign {out} = {expr};")

    # ── Sequential always block ────────────────────────────────────────────
    if dffs:
        lines += [
            "",
            "    // ── Sequential Logic (D Flip-Flops) ───────────────",
            "    // Single always block – all DFFs share one clock domain",
            "    always @(posedge clk or negedge rst_n) begin",
            "        if (!rst_n) begin",
            "            // Asynchronous reset – all FFs go to 0",
        ]

        for dout, _ in dffs:
            lines.append(f"            {dout} <= 1'b0;")

        lines += [
            "        end else begin",
            "            // Capture D inputs on rising clock edge",
        ]

        for dout, din in dffs:
            lines.append(f"            {dout} <= {din};")

        lines += [
            "        end",
            "    end"
        ]

    lines += ["", "endmodule"]

    return '\n'.join(lines)


# ── Main converter ──────────────────────────────────────────────────────────

def convert(bench_file: str, verilog_file: str = None) -> str:
    """
    Convert ISCAS .bench file to RTL Verilog.
Returns path to generated Verilog file.
    """

    if not os.path.isfile(bench_file):
        print(f"[ERROR] File not found: {bench_file}")
        sys.exit(1)

    module_name = os.path.splitext(
        os.path.basename(bench_file)
    )[0]

    # Sanitize module name (ISCAS names like 'c17' are already valid)
    module_name = re.sub(r'[^a-zA-Z0-9_]', '_', module_name)

    if module_name[0].isdigit():
        module_name = 'm' + module_name

    if verilog_file is None:
        verilog_file = module_name + '.v'

    SEP = '=' * 60

    print(f"\n{SEP}")
    print("  bench2rtl — ISCAS Netlist to RTL Verilog Converter")
    print(SEP)
    print(f"  Input  : {bench_file}")
    print(f"  Output : {verilog_file}")
    print(f"  Module : {module_name}")

    # Parse
    inputs, outputs, gates, dffs = parse_bench(bench_file)

    # Generate Verilog
    print("\n  Generating Verilog ...")

    verilog = generate_verilog(
        module_name,
        inputs,
        outputs,
        gates,
        dffs
    )

    # Write output
    with open(verilog_file, 'w') as f:
        f.write(verilog)

    print(f"\n{SEP}")
    print("  Conversion complete!")
    print(f"  Output saved: {verilog_file}")
    print(f"  Lines       : {len(verilog.splitlines())}")
    print(SEP)

    return verilog_file


# ── Entry point ──────────────────────────────────────────────────────────────

if __name__ == "__main__":

    if len(sys.argv) < 2:
        print(__doc__)
        sys.exit(0)

    bench_file = sys.argv[1]
    verilog_file = sys.argv[2] if len(sys.argv) > 2 else None

    convert(bench_file, verilog_file)
