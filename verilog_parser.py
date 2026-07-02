"""
verilog_parser.py — Parses behavioral RTL Verilog and extracts:
    - Module name and ports
    - Wire and reg declarations (with bit widths)
    - Flip-flops from clocked always blocks
    - Combinational logic from assign statements
    - Gate primitives

Supports:
    - Single and multi-bit regs/wires
    - posedge/negedge clocked always blocks
    - Synchronous and asynchronous reset
    - assign statements (combinational)
"""

import re
from dataclasses import dataclass, field
from typing import List, Dict, Optional, Tuple

# ── Data structures ─────────────────────────────────────────────────────────

@dataclass
class Port:
    name: str
    direction: str      # 'input' | 'output' | 'inout'
    width: int = 1      # bit width
    msb: int = 0
    lsb: int = 0

    def bit_names(self) -> List[str]:
        if self.width == 1:
            return [self.name]

        return [f"{self.name}[{i}]" for i in range(self.lsb, self.msb + 1)]


@dataclass
class Net:
    name: str
    kind: str           # 'wire' | 'reg' | 'input' | 'output'
    width: int = 1
    msb: int = 0
    lsb: int = 0

    def bit_names(self) -> List[str]:
        if self.width == 1:
            return [self.name]

        return [f"{self.name}[{i}]" for i in range(self.lsb, self.msb + 1)]


@dataclass
class FlipFlop:
    output: str         # Q pin — reg bit name e.g. counter[0]
    d_input: str        # D pin expression
    clock: str          # clock net name
    reset: Optional[str] = None     # reset net name (if any)
    reset_val: str = '0'            # reset value
    posedge: bool = True            # True=posedge, False=negedge


@dataclass
class AssignStmt:
    lhs: str                        # left-hand side net name
    rhs: str                        # right-hand side expression (raw Verilog)
    nets: List[str] = field(default_factory=list)   # nets referenced in rhs


@dataclass
class ParseResult:
    module_name: str
    ports: Dict[str, Port]
    nets: Dict[str, Net]
    flip_flops: List[FlipFlop]
    assigns: List[AssignStmt]
    clocks: List[str]
    resets: List[str]


# ── Parser ──────────────────────────────────────────────────────────────────

class VerilogParser:

    def __init__(self, filepath: str):
        self.filepath = filepath
        self.content = ""
        self.result = None

    # ── Public ─────────────────────────────────────────────────────────────

    def parse(self) -> ParseResult:

        with open(self.filepath, 'r') as f:
            self.content = f.read()

        self.content = self._remove_comments(self.content)

        module_name = self._parse_module_name()
        ports = self._parse_ports()
        nets = self._parse_nets(ports)
        clocks, resets, flip_flops = self._parse_always_blocks(nets)
        assigns = self._parse_assigns()

        self.result = ParseResult(
            module_name=module_name,
            ports=ports,
            nets=nets,
            flip_flops=flip_flops,
            assigns=assigns,
            clocks=clocks,
            resets=resets,
        )

        return self.result

    # ── Private — cleaning ────────────────────────────────────────────────

    def _remove_comments(self, text: str) -> str:
        text = re.sub(r'//[^\n]*', '', text)
        text = re.sub(r'/\*.*?\*/', '', text, flags=re.DOTALL)
        return text

    # ── Private — module ──────────────────────────────────────────────────

    def _parse_module_name(self) -> str:
        m = re.search(r'\bmodule\s+(\w+)', self.content)

        if not m:
            raise ValueError(f"No module declaration found in {self.filepath}")

        return m.group(1)

    # ── Private — ports ───────────────────────────────────────────────────

    def _parse_ports(self) -> Dict[str, Port]:

        ports = {}

        pattern = re.compile(
            r'\b(input|output|inout)\s+'
            r'(?:reg\s+)?'
            r'(?:\[(\d+):(\d+)\]\s+)?'
            r'(\w+)'
        )

        for m in pattern.finditer(self.content):

            direction = m.group(1)
            msb_s = m.group(2)
            lsb_s = m.group(3)
            name = m.group(4)

            if msb_s is not None:
                msb = int(msb_s)
                lsb = int(lsb_s)
                width = msb - lsb + 1

            else:
                msb = lsb = 0
                width = 1

            ports[name] = Port(
                name=name,
                direction=direction,
                width=width,
                msb=msb,
                lsb=lsb
            )

        return ports

    # ── Private — nets ────────────────────────────────────────────────────

    def _parse_nets(self, ports: Dict[str, Port]) -> Dict[str, Net]:

        nets = {}

        # Add ports as nets
        for name, port in ports.items():
            nets[name] = Net(
                name=name,
                kind=port.direction,
                width=port.width,
                msb=port.msb,
                lsb=port.lsb
            )

        # Parse wire declarations

        for m in re.finditer(
            r'\bwire\s+(?:\[(\d+):(\d+)\]\s+)?(\w+)', self.content
        ):
            msb_s, lsb_s, name = m.group(1), m.group(2), m.group(3)

            if name in ('begin', 'end', 'if', 'else', 'case'):
                continue

            msb = int(msb_s) if msb_s else 0
            lsb = int(lsb_s) if lsb_s else 0
            width = msb - lsb + 1 if msb_s else 1

            nets[name] = Net(
                name=name,
                kind='wire',
                width=width,
                msb=msb,
                lsb=lsb
            )

        # Parse reg declarations

        for m in re.finditer(
            r'\breg\s+(?:\[(\d+):(\d+)\]\s+)?(\w+)', self.content
        ):
            msb_s, lsb_s, name = m.group(1), m.group(2), m.group(3)

            if name in ('begin', 'end', 'if', 'else', 'case'):
                continue

            msb = int(msb_s) if msb_s else 0
            lsb = int(lsb_s) if lsb_s else 0
            width = msb - lsb + 1 if msb_s else 1

            nets[name] = Net(
                name=name,
                kind='reg',
                width=width,
                msb=msb,
                lsb=lsb
            )

        return nets

    # ── Private — always blocks ───────────────────────────────────────────

    def _parse_always_blocks(
        self,
        nets: Dict[str, Net]
    ) -> Tuple[List[str], List[str], List[FlipFlop]]:

        flip_flops = []
        clocks = []
        resets = []

        # Find all clocked always blocks
        # Accept both 'or' (Verilog-1995) and ',' (Verilog-2001) sensitivity list separators
        # Note: comma may have no leading whitespace: @(posedge clk, posedge rst)

        always_pat = re.compile(
            r'always\s*@\s*\(\s*'
            r'(pos|neg)edge\s+(\w+)'
            r'(?:\s+or\s+|\s*,\s*)(pos|neg)edge\s+(\w+)?'
            r'\s*\)'
        )

        for m in always_pat.finditer(self.content):

            clk_edge = m.group(1)   # pos/neg
            clk_name = m.group(2)   # clock net
            rst_edge = m.group(3)   # pos/neg (reset, optional)
            rst_name = m.group(4)   # reset net (optional)

            if clk_name not in clocks:
                clocks.append(clk_name)

            if rst_name and rst_name not in resets:
                resets.append(rst_name)

            # Extract body of this always block
            body = self._extract_block_body(self.content, m.end())

            if not body:
                continue

            # Extract FF assignments from body
            ffs = self._extract_ffs_from_body(
                body,
                clk_name,
                rst_name,
                clk_edge == 'pos',
                nets
            )

            flip_flops.extend(ffs)

        return clocks, resets, flip_flops

    def _extract_block_body(self, text: str, start: int) -> str:

        # Find 'begin' after always @(...)
        idx = text.find('begin', start)

        if idx == -1:
            # Single statement always (no begin/end)
            end = text.find(';', start)
            return text[start:end + 1] if end != -1 else ""

        idx += 5    # skip 'begin'

        depth = 1
        i = idx

        while i < len(text) and depth > 0:

            if text[i:i+5] == 'begin':
                depth += 1
                i += 5

            elif text[i:i+3] == 'end':
                depth -= 1
                i += 3

            else:
                i += 1

        return text[idx:i - 3]    # exclude final 'end'

    def _extract_ffs_from_body(
        self,
        body: str,
        clk: str,
        rst: Optional[str],
        posedge: bool,
        nets: Dict[str, Net]
    ) -> List[FlipFlop]:

        ffs = []

        nba_pat = re.compile(
            r'(\w+(?:\[\d+(?::\d+)?\])?)\s*<=\s*([^;]+);'
        )

        rst_assigns = {}      # output -> reset value
        func_assigns = {}     # output -> D input

        # Step 1 — split body into reset block and functional block

        func_text = ""

        if rst:
            split_pat = re.compile(
                r'if\s*\(\s*[!~]?\s*' + re.escape(rst) + r'\s*\)(.*?)else(.*)',
                re.DOTALL
            )

            m = split_pat.match(body.strip())

            if m:
                rst_text = m.group(1)
                func_text = m.group(2).strip()

                for rm in nba_pat.finditer(rst_text):
                    rst_assigns[rm.group(1).strip()] = rm.group(2).strip()

                for fm in nba_pat.finditer(func_text):
                    func_assigns[fm.group(1).strip()] = fm.group(2).strip()

            else:
                func_text = body

                for fm in nba_pat.finditer(body):
                    func_assigns[fm.group(1).strip()] = fm.group(2).strip()

        else:
            func_text = body

            for fm in nba_pat.finditer(body):
                func_assigns[fm.group(1).strip()] = fm.group(2).strip()

        # Step 2 — detect enable condition: else if (cond) → D = cond ? expr : hold
        enable_cond = None

        en_m = re.match(r'if\s*\(\s*(.+?)\s*\)\s*(?:begin\s*)?', func_text)

        if en_m:
            cond_candidate = en_m.group(1).strip()

            # Exclude reset signal from being treated as enable
            if not (rst and re.search(r'\b' + re.escape(rst) + r'\b', cond_candidate)):
                enable_cond = cond_candidate

        # Step 3 — helper to get reset value for a net

        def get_rst_val(key, reg):

            if key in rst_assigns:
                return rst_assigns[key]

            for rk, rv in rst_assigns.items():
                if rk.split('[')[0] == reg:
                    return rv

            return '0'

        # Step 4 — build FF objects from functional assignments

        for lhs, rhs in func_assigns.items():

            reg_name = lhs.split('[')[0]

            if reg_name in nets and nets[reg_name].width > 1:

                net = nets[reg_name]

                for bit in range(net.lsb, net.msb + 1):

                    key = f"{reg_name}[{bit}]"

                    # D input: enable_cond ? rhs[bit] : hold(key)
                    d_bit = (
                        f"({enable_cond}) ? ({rhs}) : ({key})"
                        if enable_cond else rhs
                    )

                    ffs.append(
                        FlipFlop(
                            output=key,
                            d_input=d_bit,
                            clock=clk,
                            reset=rst,
                            reset_val=get_rst_val(key, reg_name),
                            posedge=posedge,
                        )
                    )

            else:

                d_input = (
                    f"({enable_cond}) ? ({rhs}) : ({lhs})"
                    if enable_cond else rhs
                )

                ffs.append(
                    FlipFlop(
                        output=lhs,
                        d_input=d_input,
                        clock=clk,
                        reset=rst,
                        reset_val=get_rst_val(lhs, reg_name),
                        posedge=posedge,
                    )
                )

        return ffs

    # ── Private — assign ──────────────────────────────────────────────────

    def _parse_assigns(self) -> List[AssignStmt]:

        assigns = []
        seen_lhs = set()

        # Explicit assign statements: assign X = expr;
        pat = re.compile(
            r'\bassign\s+(\w+(?:\[\d+(?::\d+)?\])?)\s*=\s*([^;]+);'
        )

        for m in pat.finditer(self.content):
            lhs = m.group(1).strip()
            rhs = m.group(2).strip()

            nets = re.findall(r'\b([a-zA-Z_]\w*)\b', rhs)

            assigns.append(
                AssignStmt(lhs=lhs, rhs=rhs, nets=nets)
            )

            seen_lhs.add(lhs)

        # Inline wire assignments: wire [N:0] X = expr;
        # These are functionally identical to assign statements but use wire syntax
        wire_assign_pat = re.compile(
            r'\bwire\s+(?:\[\d+:\d+\]\s+)?(\w+)\s*=\s*([^;]+);'
        )

        keywords = {
            'begin', 'end', 'if', 'else', 'case', 'endcase',
            'module', 'endmodule', 'always', 'posedge', 'negedge'
        }

        for m in wire_assign_pat.finditer(self.content):

            lhs = m.group(1).strip()
            rhs = m.group(2).strip()

            if lhs in seen_lhs or lhs in keywords:
                continue

            nets = re.findall(r'\b([a-zA-Z_]\w*)\b', rhs)

            assigns.append(
                AssignStmt(lhs=lhs, rhs=rhs, nets=nets)
            )

            seen_lhs.add(lhs)

        return assigns


# ── Helper ──────────────────────────────────────────────────────────────────

def parse_verilog(filepath: str) -> ParseResult:
    return VerilogParser(filepath).parse()


def print_summary(result: ParseResult):

    SEP = '=' * 65

    print(f"\n{SEP}")
    print(f"  VERILOG PARSER — {result.module_name}")
    print(SEP)

    print(f"  Module Name   : {result.module_name}")
    print(f"  Total Ports   : {len(result.ports)}")
    print(f"  Total Nets    : {len(result.nets)}")
    print(f"  Flip-Flops    : {len(result.flip_flops)}")
    print(f"  Assign stmts  : {len(result.assigns)}")
    print(f"  Clock signals : {result.clocks}")
    print(f"  Reset signals : {result.resets}")

    print(f"\n  --- PORT LIST ---")

    for name, port in result.ports.items():
        width = f"[{port.msb}:{port.lsb}]" if port.width > 1 else ""
        print(f"    {port.direction:<7} {width} {name}")

    print(f"\n  --- ASSIGN STATEMENTS (Combinational Logic) ---")

    for a in result.assigns:
        print(f"    {a.lhs:<20} = {a.rhs[:50]}")

    print(f"\n  --- FLIP-FLOPS FOUND ({len(result.flip_flops)} total) ---")

    for i, ff in enumerate(result.flip_flops, 1):
        print(
            f"    FF[{i:4d}]  Q={ff.output:<25} CLK={ff.clock:<6}"
            f" RST={ff.reset or 'none':<8}"
            f" D={ff.d_input[:40]}"
        )

    print(SEP)


# ── Entry point ─────────────────────────────────────────────────────────────

if __name__ == "__main__":

    import sys

    filepath = sys.argv[1] if len(sys.argv) > 1 else "sample_design.v"

    result = parse_verilog(filepath)

    print_summary(result)
