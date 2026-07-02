"""
circuit_sim.py — Gate-Level Circuit Simulator

Simulates the circuit for ATPG:
    - Evaluates combinational logic (assign statements)
    - Captures flip-flop next state
    - Injects stuck-at faults (SA0/SA1) on any net
    - Compares good vs faulty circuit outputs to detect faults

Simulation flow per ATPG pattern:
    1. Load PI values (primary inputs)
    2. Evaluate combinational logic
    3. Capture → clock once, update FF outputs
    4. Re-evaluate combinational
    5. Read PO values (primary outputs)
    6. Compare good vs faulty → fault detected if different
"""

import re
import random
from typing import Dict, Optional, Tuple, List
from verilog_parser import ParseResult, AssignStmt, FlipFlop


# ── Verilog Expression Evaluator ──────────────────────────────────────────────

class ExprEvaluator:
    """
    Converts and evaluates Verilog expressions given net values.
    Pre-sorts net names at construction for fast substitution.
    """

    _BIN_LIT  = re.compile(r"\d+'b([01xzXZ]+)")
    _HEX_LIT  = re.compile(r"\d+'h([0-9a-fA-F]+)")
    _DEC_LIT  = re.compile(r"\d+'d(\d+)")
    _SLICE_RE = re.compile(r'(\w+)\s*\[(\d+):(\d+)\]')
    _BIT_RE   = re.compile(r'(\w+)\s*\[(\d+)\]')

    def __init__(self, nets: Dict[str, int],
                 sorted_names: List = None):
        self.nets         = nets
        # Pre-sorted names: longest first to avoid partial replacement
        self._sorted_names = (sorted_names if sorted_names is not None
                              else sorted(nets.keys(), key=len, reverse=True))

    def eval(self, expr: str, width: int = 32) -> int:
        expr = expr.strip()
        try:
            if expr.startswith('{') and expr.endswith('}'):
                return self._eval_concat(expr[1:-1])

            if '?' in expr and ':' in expr:
                return self._eval_ternary(expr)

            expr = self._sub_literals(expr)
            expr = self._sub_nets(expr)
            expr = self._to_python(expr)

            result = eval(expr, {"__builtins__": {}})
            return int(result) & ((1 << width) - 1)
        except Exception:
            return 0

    def _sub_literals(self, expr: str) -> str:
        expr = self._BIN_LIT.sub(
            lambda m: str(int(m.group(1).replace('x', '0').replace('z', '0'), 2)), expr)

        expr = self._HEX_LIT.sub(lambda m: str(int(m.group(1), 16)), expr)
        expr = self._DEC_LIT.sub(lambda m: m.group(1), expr)

        return expr

    def _sub_nets(self, expr: str) -> str:
        # Use str.replace (faster than re.sub) with pre-sorted names
        for name in self._sorted_names:
            if name in expr:
                expr = expr.replace(name, str(self.nets.get(name, 0)))

        # Handle remaining bit-selects after substitution
        expr = self._SLICE_RE.sub(
            lambda m: str((int(m.group(1)) >> int(m.group(3))) &
                          ((1 << (int(m.group(2)) - int(m.group(3)) + 1)) - 1)), expr)

        expr = self._BIT_RE.sub(
            lambda m: str((int(m.group(1)) >> int(m.group(2))) & 1), expr)

        return expr

    def eval_slice(self, token: str) -> str:
        m = re.match(r'(\d+)\s*\[\s*(\d+)\s*:\s*(\d+)\s*\]', token)
        if not m:
            return token

        val, msb, lsb = int(m.group(1)), int(m.group(2)), int(m.group(3))
        width  = msb - lsb + 1
        mask   = (1 << width) - 1
        result = (val >> lsb) & mask
        return str(result)

    def _to_python(self, expr: str) -> str:
        # Verilog ~ → Python bitwise NOT (mask to 32-bit)
        expr = re.sub(r'~(\w+)', r'((~\1) & 0xFFFFFFFF)', expr)

        # Verilog == / != → Python == / !=
        expr = expr.replace('===', '==').replace('!==', '!=')

        return expr

    def _eval_ternary(self, expr: str) -> int:
# Find outermost ? and matching :
        depth  = 0
        q_pos  = -1
        c_pos  = -1

        for i, ch in enumerate(expr):
            if ch == '(':
                depth += 1
            elif ch == ')':
                depth -= 1
            elif ch == '?' and depth == 0 and q_pos == -1:
                q_pos = i
            elif ch == ':' and depth == 0 and q_pos != -1:
                c_pos = i
                break

        if q_pos == -1 or c_pos == -1:
            return 0

        cond = self.eval(expr[:q_pos].strip())
        a    = self.eval(expr[q_pos+1:c_pos].strip())
        b    = self.eval(expr[c_pos+1:].strip())

        return a if cond else b

    def _eval_concat(self, inner: str) -> int:
        # Split on comma (top-level only)
        parts = self._split_concat(inner)

        result = 0
        for part in parts:
            part = part.strip()

            # Detect width of each part
            width = self._guess_width(part)
            val   = self.eval(part, width)

            result = (result << width) | (val & ((1 << width) - 1))

        return result

    def _split_concat(self, s: str) -> List[str]:

        parts, depth, start = [], 0, 0

        for i, ch in enumerate(s):
            if ch in '({':
                depth += 1
            elif ch in ')}':
                depth -= 1
            elif ch == ',' and depth == 0:
                parts.append(s[start:i])
                start = i + 1

        parts.append(s[start:])
        return parts

    def _guess_width(self, expr: str) -> int:
        m = re.match(r"(\d+)'[bhd]", expr)
        if m:
            return int(m.group(1))

        m = re.match(r'\w+\[(\d+):(\d+)\]', expr)
        if m:
            return int(m.group(1)) - int(m.group(2)) + 1

        return 1


# ── Circuit Simulator ─────────────────────────────────────────────────────────

class CircuitSimulator:

    def __init__(self, parse_result: ParseResult):
        self.pr   = parse_result
        self.nets: Dict[str, int] = {}
        self._build_net_widths()
        self._build_topo_order()

    # ── Setup ─────────────────────────────────────────────────────────────────

    def _build_net_widths(self):
        self.net_widths: Dict[str, int] = {}
        self._multi_bit_nets = []      # [(name, net)] for width > 1
        self._net_bit_names  = {}      # name -> [bit_name, ...]

        for name, net in self.pr.nets.items():
            bits = net.bit_names()
            self._net_bit_names[name] = bits

            for bit in bits:
                self.net_widths[bit] = 1

            self.net_widths[name] = net.width

            if net.width > 1:
                self._multi_bit_nets.append((name, net))

        # Pre-build FF output set for fast lookup
        self._ff_outputs = {ff.output for ff in self.pr.flip_flops}

        # Pre-build output port names
        self._output_ports = {
            name for name, p in self.pr.ports.items()
            if p.direction == 'output'
        }

    def _build_topo_order(self):
        self.assign_order = list(self.pr.assigns)

        # Pre-build sorted net name list (longest first) — reused across all evals
        all_names = set()

        for name, net in self.pr.nets.items():
            all_names.add(name)
            all_names.update(net.bit_names())

        self._sorted_net_names = sorted(all_names, key=len, reverse=True)

    # ── Initialization ────────────────────────────────────────────────────────

    def reset(self):
        """Initialize all nets to 0."""
        self.nets = {}

        for name, net in self.pr.nets.items():
            if net.width == 1:
                self.nets[name] = 0
            else:
                for bit in net.bit_names():
                    self.nets[bit] = 0
                self.nets[name] = 0

        for ff in self.pr.flip_flops:
            self.nets[ff.output] = 0

    def set_inputs(self, pi_values: Dict[str, int]):
        """Set primary input values."""
        for name, val in pi_values.items():
            port = self.pr.ports.get(name)

            if port and port.width > 1:
                # Expand bus to bits
                for i, bit in enumerate(port.bit_names()):
                    self.nets[bit] = (val >> i) & 1

                self.nets[name] = val
            else:
                self.nets[name] = val

    # ── Simulation ────────────────────────────────────────────────────────────

    def eval_combinational(self, fault_net: str = None, fault_val: int = None):
        """Evaluate all combinational logic. Optionally inject a stuck-at fault."""
        ev = ExprEvaluator(self.nets, self._sorted_net_names)

        for assign in self.assign_order:
            lhs   = assign.lhs
            width = self.net_widths.get(lhs, 1)
            val   = ev.eval(assign.rhs, width)

            # Inject fault before storing
            if fault_net and lhs == fault_net:
                val = fault_val

            self.nets[lhs] = val

            # Expand to bits if multi-bit
            port_net = self.pr.nets.get(lhs)

            if port_net and port_net.width > 1:
                for i, bit in enumerate(port_net.bit_names()):
                    bval = (val >> i) & 1

                    if fault_net and bit == fault_net:
                        bval = fault_val

                    self.nets[bit] = bval

        # Apply fault on any remaining net
        if fault_net and fault_net in self.nets:
            self.nets[fault_net] = fault_val

    def capture(self, fault_net: str = None, fault_val: int = None):
        """Clock one cycle: compute next FF state, update outputs."""
        ev = ExprEvaluator(self.nets, self._sorted_net_names)
        next_vals = {}

        for ff in self.pr.flip_flops:
            val = ev.eval(ff.d_input, 1)

            if fault_net and ff.output == fault_net:
                val = fault_val

            next_vals[ff.output] = val

        # Apply fault on FF output if specified
        for name, val in next_vals.items():
            if fault_net and name == fault_net:
                val = fault_val
            self.nets[name] = val

        # Re-evaluate combinational after FF update
        self.eval_combinational(fault_net, fault_val)

    def get_outputs(self) -> Dict[str, int]:
        """Return primary output values."""
        outputs = {}

        for name, port in self.pr.ports.items():
            if port.direction == 'output':
                if port.width > 1:
                    outputs[name] = self.nets.get(name, 0)

                    for bit in port.bit_names():
                        outputs[bit] = self.nets.get(bit, 0)
                else:
                    outputs[name] = self.nets.get(name, 0)

        return outputs

    def get_ff_states(self) -> Dict[str, int]:
        """Return all FF output values (for scan compare)."""
        return {ff.output: self.nets.get(ff.output, 0)
                for ff in self.pr.flip_flops}

    # ── Fault simulation ──────────────────────────────────────────────────────

    def _sync_bus_from_bits(self):
        """Recompute bus-level values from individual bit values."""
        for name, net in self._multi_bit_nets:
            val = 0
            bits = self._net_bit_names[name]

            for i, bit_name in enumerate(bits):
                val |= (self.nets.get(bit_name, 0) & 1) << i

            self.nets[name] = val

    def _sync_bits_from_bus(self, name: str, val: int):
        """Expand bus value to individual bits."""
        net = self.pr.nets.get(name)

        if net and net.width > 1:
            bits = self._net_bit_names.get(name, [])

            for i, bit_name in enumerate(bits):
                self.nets[bit_name] = (val >> i) & 1

        self.nets[name] = val

    def load_ff_state(self, ff_states: Dict[str, int]):
        """Load specific FF states - simulates scan shift-in."""
        for ff in self.pr.flip_flops:
            if ff.output in ff_states:
                self.nets[ff.output] = ff_states[ff.output]

        self._sync_bus_from_bits()

    def random_ff_state(self) -> Dict[str, int]:
        """Generate random FF state for scan initialization."""
        return {ff.output: random.randint(0, 1) for ff in self.pr.flip_flops}

    def simulate_good(self, pi_values: Dict[str, int],
                      ff_init: Dict[str, int] = None) -> Tuple[Dict, Dict]:
        """Simulate good circuit. ff_init sets FF state before capture."""
        self.reset()

        if ff_init:
            self.load_ff_state(ff_init)

        self.set_inputs(pi_values)
        self._sync_bus_from_bits()
        self.eval_combinational()
        self._sync_bus_from_bits()
        self.capture()
        self._sync_bus_from_bits()

        return self.get_outputs(), self.get_ff_states()

    def simulate_faulty(self, pi_values: Dict[str, int],
                        fault_net: str, fault_val: int,
                        ff_init: Dict[str, int] = None) -> Tuple[Dict, Dict]:
        """Simulate faulty circuit with optional scan-loaded FF state."""
        self.reset()

        if ff_init:
            self.load_ff_state(ff_init)

        self.set_inputs(pi_values)

        # Inject fault on net and sync bus
        if fault_net in self.nets:
            self.nets[fault_net] = fault_val
            net_base = fault_net.split('[')[0]
            self._sync_bus_from_bits()

            if net_base in self.nets:
                # Also force bus value if fault is on a bit
                if '[' in fault_net:
                    self._sync_bus_from_bits()
                else:
                    self._sync_bits_from_bus(fault_net, fault_val)

        self.eval_combinational(fault_net, fault_val)
        self.capture(fault_net, fault_val)
        self._sync_bus_from_bits()

        return self.get_outputs(), self.get_ff_states()

    def can_activate(self, good_nets: Dict[str, int],
                     fault_net: str, fault_val: int) -> bool:
        """
        Quick pre-check: can this fault be activated by current pattern?
        SA0 needs good circuit to have non-zero value on net.
        SA1 needs good circuit to have zero value on net.
        Avoids expensive full fault simulation when fault clearly not activatable.
        """
        good_val = good_nets.get(fault_net)

        if good_val is None:
            return True      # Unknown net — simulate to be safe

        if fault_val == 0:
            return good_val != 0   # SA0: need net=1 in good circuit
        else:
            return good_val == 0   # SA1: need net=0 in good circuit

    def is_fault_detected(self, pi_values: Dict[str, int],
                          fault_net: str, fault_val: int,
                          ff_init: Dict[str, int] = None,
                          good_out: Dict = None,
                          good_ff: Dict = None) -> bool:
        """
        Return True if pattern+FF_state detects the fault.
        Pass good_out and good_ff if already simulated to avoid re-simulation.
        """
        if good_out is None or good_ff is None:
            good_out, good_ff = self.simulate_good(pi_values, ff_init)

        # Quick activation check — skip expensive simulation if not activatable
        all_good = {**good_out, **good_ff}

        if not self.can_activate(all_good, fault_net, fault_val):
            return False

        fault_out, fault_ff = self.simulate_faulty(pi_values, fault_net,
fault_val, ff_init)

        for net, val in good_out.items():
            if fault_out.get(net, val) != val:
                return True

        for net, val in good_ff.items():
            if fault_ff.get(net, val) != val:
                return True

        return False


# ── Random PI generation ──────────────────────────────────────────────────────

    def random_pi(self) -> Dict[str, int]:
        """Generate random primary input values."""
        pi = {}

        for name, port in self.pr.ports.items():
            if port.direction == 'input':
                if name in ('clk', 'scan_clk', 'scan_enable'):
                    pi[name] = 0

                elif name in ('rst_n',):
                    pi[name] = 1   # keep reset deasserted during test

                else:
                    pi[name] = random.randint(0, (1 << port.width) - 1)

        return pi


# ── Entry point ───────────────────────────────────────────────────────────────

if __name__ == "__main__":
    from verilog_parser import parse_verilog
    from fault_modeler import generate_faults

    result = parse_verilog("sample_design.v")
    sim    = CircuitSimulator(result)
    faults = generate_faults(result)

    print("\nRunning 5 simulation cycles on sample_design.v")
    print(f"{'='*50}")

    for i in range(5):
        pi = sim.random_pi()
        out, ff = sim.simulate_good(pi)

        print(f"\nCycle {i+1}:")
        print(f"  Inputs : data_in={pi.get('data_in',0):08b} "
              f"load={pi.get('load',0)} enable={pi.get('enable',0)}")
        print(f"  Outputs: count_out={out.get('count_out',0):04b} "
              f"overflow={out.get('overflow',0)} valid={out.get('valid',0)}")
