"""
scan_inserter.py — Scan chain insertion

Takes parsed RTL result and:
    - Converts every D flip-flop to a scan flip-flop (adds SI, SE mux)
    - Chains all scan FFs: scan_in → FF[0] → FF[1] → ... → FF[N] → scan_out
    - Adds scan_in and scan_enable ports to module
    - Generates scan-inserted Verilog netlist

Scan FF model:
    always @(posedge clk or negedge rst_n)
        Q <= SE ? SI : D;      // SE=1: shift mode, SE=0: capture mode
"""

from dataclasses import dataclass
from typing import List
from verilog_parser import ParseResult, FlipFlop


# ── Data structures ─────────────────────────────────────────────────────────

@dataclass
class ScanFF:
    index: int          # position in scan chain
    ff: FlipFlop        # original flip-flop
    scan_in: str        # SI source — prev FF output or scan_in port
    scan_out: str       # SO — this FF's Q output


@dataclass
class ScanChain:
    ffs: List[ScanFF]

    scan_in: str = "scan_in"
    scan_out: str = "scan_out"
    scan_en: str = "scan_enable"

    length: int = 0


# ── Scan Inserter ───────────────────────────────────────────────────────────

class ScanInserter:

    def __init__(self, parse_result: ParseResult):
        self.pr = parse_result
        self.chain = None

    def insert(self) -> ScanChain:

        ffs = self.pr.flip_flops

        chain = ScanChain(ffs=[], length=len(ffs))

        for i, ff in enumerate(ffs):

            # SI source: first FF gets scan_in port, rest get prev FF Q
            if i == 0:
                si_source = "scan_in"

            else:
                si_source = ffs[i - 1].output    # prev FF Q pin

            scan_ff = ScanFF(
                index=i,
                ff=ff,
                scan_in=si_source,
                scan_out=ff.output,
            )

            chain.ffs.append(scan_ff)

        # scan_out of chain = last FF Q
        chain.scan_out = ffs[-1].output if ffs else "scan_out"

        self.chain = chain

        return chain

    def generate_verilog(self, chain: ScanChain) -> str:

        pr = self.pr

        lines = []

        # Module header
        lines.append(f"// Scan-Inserted Netlist — {pr.module_name}")
        lines.append(f"// Scan chain length: {chain.length} flip-flops")
        lines.append(f"// Scan-in port : {chain.scan_in}")
        lines.append(f"// Scan-out port: {chain.scan_out}")
        lines.append(f"// Scan-enable  : {chain.scan_en}")
        lines.append("")

        # Module declaration with scan ports added
        port_list = list(pr.ports.keys())
        port_list += [chain.scan_in, chain.scan_en, chain.scan_out]

        ports_str = ",\n    ".join(port_list)

        lines.append(f"module {pr.module_name}_scan (")
        lines.append(f"    {ports_str}")
        lines.append(");")
        lines.append("")

        # Original port declarations
        for name, port in pr.ports.items():

            if port.width > 1:
                lines.append(
                    f"    {port.direction} [{port.msb}:{port.lsb}] {name};"
                )

            else:
                lines.append(f"    {port.direction} {name};")

        # Scan port declarations
        lines.append(f"    input  {chain.scan_in};")
        lines.append(f"    input  {chain.scan_en};")
        lines.append(f"    output {chain.scan_out};")

        lines.append("")

        # Wire/Reg declarations
        for name, net in pr.nets.items():
            if net.kind == 'reg':
                if net.width > 1:
                    lines.append(
                        f"    reg [{net.msb}:{net.lsb}] {name};"
                    )
                else:
                    lines.append(f"    reg {name};")

            elif net.kind == 'wire':
                if net.width > 1:
                    lines.append(
                        f"    wire [{net.msb}:{net.lsb}] {name};"
                    )
                else:
                    lines.append(f"    wire {name};")

        lines.append("")

        # Assign statements (combinational — unchanged)
        for a in pr.assigns:
            lines.append(f"    assign {a.lhs} = {a.rhs};")

        lines.append("")

        # Scan flip-flops — grouped by clock/reset
        lines.append("    // Scan Flip-Flops")
        lines.append("    // SE=1: scan shift mode (test data loads via SI)")
        lines.append("    // SE=0: capture mode (functional data loads via D)")
        lines.append("")

        for sff in chain.ffs:

            ff = sff.ff
            rst = ff.reset

            lines.append(f"    // FF[{sff.index}]: {ff.output}")

            if rst:
                lines.append(
                    f"    always @({'posedge' if ff.posedge else 'negedge'} "
                    f"{ff.clock} or negedge {rst}) begin"
                )

                lines.append(f"        if (!{rst})")
                lines.append(f"            {ff.output} <= {ff.reset_val};")
                lines.append(f"        else")

                lines.append(
                    f"            {ff.output} <= "
                    f"({chain.scan_en}) ? {sff.scan_in} : ({ff.d_input});"
                )

            else:
                lines.append(
                    f"    always @({'posedge' if ff.posedge else 'negedge'} "
                    f"{ff.clock}) begin"
                )

                lines.append(
                    f"        {ff.output} <= "
                    f"({chain.scan_en}) ? {sff.scan_in} : ({ff.d_input});"
                )

            lines.append("    end")

        lines.append("")
        lines.append("endmodule")

        return "\n".join(lines)


# ── Helper ──────────────────────────────────────────────────────────────────

def insert_scan(parse_result: ParseResult,
                output_file: str = None) -> ScanChain:

    inserter = ScanInserter(parse_result)
    chain = inserter.insert()

    if output_file:
        verilog = inserter.generate_verilog(chain)

        with open(output_file, 'w') as f:
            f.write(verilog)

        print(f"  Scan-inserted netlist saved: {output_file}")

    return chain, inserter


def print_chain_summary(chain: ScanChain):

    print(f"\n{'='*60}")
    print(f"  Scan Insertion Summary")
    print(f"{'='*60}")

    print(f"  Chain length  : {chain.length} flip-flops")
    print(f"  Scan-in port  : {chain.scan_in}")
    print(f"  Scan-out port : {chain.scan_out}")
    print(f"  Scan-enable   : {chain.scan_en}")

    print(f"\n  Chain order:")

    for sff in chain.ffs[:5]:
        print(f"    [{sff.index:3d}] SI={sff.scan_in:<25} → Q={sff.scan_out}")

    if len(chain.ffs) > 5:
        print(f"    ... ({len(chain.ffs) - 5} more FFs)")

    print(
        f"    [{chain.ffs[-1].index:3d}] (last) → "
        f"scan_out = {chain.scan_out}"
    )

    print(f"{'='*60}")


# ── Entry point ─────────────────────────────────────────────────────────────

if __name__ == "__main__":

    import sys
    from verilog_parser import parse_verilog

    filepath = sys.argv[1] if len(sys.argv) > 1 else "sample_design.v"

    result = parse_verilog(filepath)

    chain, inserter = insert_scan(
        result,
        "sample_design_scan.v"
    )

    print_chain_summary(chain)
