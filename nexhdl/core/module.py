"""
Module - Base class for hardware modules
"""

from circt.dialects import hw
from circt.passmanager import PassManager
import circt
import io

from ..types.clock import Clock, Reset
from ..types.base import to_nex_type, NexType
from ..simulation import Simulator
from ..simulation.transforms import strip_verif
from .meta import ModuleMeta
from .hwmodule import HWModule
from .trace import TraceVars
from .io import IO
from .context import (
    CompilationContextManager, 
    get_current_context, 
    CompilationContext, 
    ScopeContext
)


class Module(metaclass=ModuleMeta):
    """
    Base class for hardware modules.
    
    Define modules by subclassing and adding port annotations:
    
        class Adder(Module):
            a: INPUT[Logic[32]]
            b: INPUT[Logic[32]]
            out: OUTPUT[Logic[32]]
            
            def build(self, io):
                io.out = io.a + io.b
    """
    
    def __init__(self):
        """Initialize module."""
        self.is_compiled = False
        self.hw_module = None
        self.model = None
        self._context = None
    
    def compile(self, context=None):
        """Compile the module to CIRCT IR."""
        if self.is_compiled:
            return
        
        try:
            # Check if we're compiling within another module
            is_nested = context is not None
            
            if is_nested:
                # Nested compilation - reuse existing context
                # Unwrap potentially nested scopes to get the true global context
                global_ctx = getattr(context, 'global_context', context)
                self._context = ScopeContext(global_ctx)
                
                self.model = context.model
                cls_id = id(type(self))
                if cls_id in context.instances:
                    self.hw_module = context.instances[cls_id]
                    self.is_compiled = True
                    return
                # Deduplicate CIRCT module name against all already-claimed names
                used_names = {hw_mod.name for hw_mod in context.instances.values()} | getattr(global_ctx, '_used_names', set())
                circt_name = self.name
                suffix = 1
                while circt_name in used_names:
                    circt_name = f"{self.name}_{suffix}"
                    suffix += 1
                global_ctx._used_names.add(circt_name)
                insertion_point = circt.ir.InsertionPoint.at_block_begin(self.model.body)
            else:
                # Top-level compilation - create new context
                global_ctx = CompilationContext()
                self._context = ScopeContext(global_ctx)
                
                self.model = circt.ir.Module.create()
                self._context.model = self.model
                circt_name = self.name
                global_ctx._used_names = {circt_name}
                insertion_point = circt.ir.InsertionPoint(self.model.body)
            
            with insertion_point:
                # Create HW module
                ports = [(name, direction, NexType.to_circt(self._port_type_objs[name])) 
                         for name, direction in self.ports]
                
                has_build = hasattr(self, 'build')
                self.hw_module = HWModule(circt_name, ports, is_nested, external=not has_build)
                self.hw_module._output_nex_types = [
                    to_nex_type(self._port_type_objs[name]) for name, _ in self.outputs
                ]
                
                if is_nested:
                    self._context.instances[cls_id] = self.hw_module
                
                # Build module body if build method exists
                if has_build:
                    self._build_body()
            
            self.is_compiled = True
            
            # Clean up if top-level
            if not is_nested:
                self.model.operation.verify()
                
        except Exception as e:
            self.is_compiled = False
            raise e
    
    def _build_body(self):
        """Build the module body with proper error handling."""
        # Create IO interface
        io_inputs = []
        for name, arg in zip(self.hw_module.input_names, self.hw_module.arguments):
            type_obj = self._port_type_objs[name]
            nex_type = to_nex_type(type_obj)
            io_inputs.append((name, nex_type(arg)))
        
        io_outputs = [(name, to_nex_type(self._port_type_objs[name])) 
                      for name, _ in self.outputs]
        interfaces = getattr(self, '_interfaces', {})
        io = IO(self.name, io_inputs, io_outputs, interfaces=interfaces)
        
        # Build with proper insertion point and tracing
        # Pass context to nested module instantiations
        insertion_point = circt.ir.InsertionPoint(self.hw_module.entry_block)
        with insertion_point, CompilationContextManager(self._context):
            # Run build with TraceVars to capture names
            # Isolate this module's build from any parent clock/reset contexts
            saved_clocks, Clock.ACTIVE_CLOCKS = Clock.ACTIVE_CLOCKS, []
            saved_resets, Reset.ACTIVE_RESETS = Reset.ACTIVE_RESETS, []
            try:
                with TraceVars():
                    self.build(io)
            finally:
                Clock.ACTIVE_CLOCKS = saved_clocks
                Reset.ACTIVE_RESETS = saved_resets
            
            # Flush deferred array element assignments (Wire/Reg __setitem__)
            for reg in self._context.regs:
                if hasattr(reg, '_flush_setitem'):
                    reg._flush_setitem()
            for wire in self._context.wires:
                if hasattr(wire, '_flush_setitem'):
                    wire._flush_setitem()

            io.check_complete()
            
            # Verify primitives
            for reg in self._context.regs:
                if not reg._reg_is_wired:
                    name = getattr(reg, '_nex_name', None) or 'unnamed'
                    raise RuntimeError(
                        f"Reg '{name}' inside module '{self.name}' was created but never assigned. "
                        f"Use '{name}.next = ...' to assign a value."
                    )
            
            for wire in self._context.wires:
                if not wire._wire_is_assigned:
                    hint = getattr(wire, '_iface_port_hint', None)
                    if hint:
                        raise RuntimeError(
                            f"Interface input '{hint}' inside module '{self.name}' was never connected. "
                            f"Connect the interface using '>>' or pass it when instantiating the submodule."
                        )
                    name = getattr(wire, '_nex_name', None) or 'unnamed'
                    raise RuntimeError(
                        f"Wire '{name}' inside module '{self.name}' was created but never assigned. "
                        f"Use '{name}.assign = ...' to assign a value."
                    )
            
            # Generate output
            results = [io.outputs[name].value for name, _ in self.outputs]
            hw.output(results)
    
    @property
    def module(self):
        """Return the compiled module."""
        if not self.is_compiled:
            self.compile()
        return self.model
    
    # Lowering to the point where only hw/comb/seq(+verif) remain.
    _TO_HW_PASSES = [
        "builtin.module(lower-esi-to-physical, lower-esi-ports, lower-esi-to-hw)",
        "builtin.module(hw.module(lower-seq-fifo))",
        "builtin.module(hw.module(lower-seq-hlmem))",
    ]
    # Emission to Verilog. `lower-verif-to-sv` (formal only) must precede `lower-seq-to-sv`,
    # because it introduces registers of its own (verif.has_been_reset).
    _TO_SV_PASSES = [
        "builtin.module(lower-seq-to-sv)",
        #"builtin.module(hw-flatten-modules)",
        "builtin.module(hw.module(hw-cleanup{merge-always-blocks}))",
        "builtin.module(cse, canonicalize)",
    ]
    _VERIF_TO_SV_PASSES = [
        "builtin.module(hw.module(lower-ltl-to-core))",
        "builtin.module(hw.module(lower-verif-to-sv))",
    ]

    def _lower_to_verilog(self, formal=False):
        """Lower to HW and emit Verilog text."""
        m = circt.ir.Module.parse(str(self.module))
        self._run(m, self._TO_HW_PASSES)
        if not formal:
            strip_verif(m)
        self._run(m, self._VERIF_TO_SV_PASSES if formal else [])
        self._run(m, self._TO_SV_PASSES)
        return self._export(m)

    @staticmethod
    def _run(m, passes):
        for ps in passes:
            PassManager.parse(ps).run(m.operation)

    @staticmethod
    def _export(m):
        buffer = io.StringIO()
        circt.export_verilog(m, buffer)
        return buffer.getvalue()

    def verilog(self, passes=None, debug=False, formal=False):
        """
        Generate Verilog from the compiled module.

        formal=False (default) leaves out every Assert/Assume/Cover, so the output is
        synthesis-clean. formal=True emits them as SystemVerilog assertions
        (``assert property`` / ``assume property`` / ``cover property``).
        """
        if passes is None:
            verilog = self._lower_to_verilog(formal=formal)
        else:
            m = circt.ir.Module.parse(str(self.module))
            self._run(m, passes)
            verilog = self._export(m)

        # Remove comments
        if not debug:
            verilog = verilog.splitlines()
            verilog = '\n'.join([v.split("//")[0] for v in verilog])
        
        return verilog
    
    def verify(self, bound=20, **kwargs):
        """
        Formally check every Assert/Cover of this module and its submodules under every Assume.

            result = MyModule().verify()
            result.passed       # every assertion PROVED and every cover reached
            print(result)

        See nexhdl.formal.verify.verify for the options (bound, prove, timeout, labels).
        """
        from ..formal.verify import verify
        return verify(self, bound=bound, **kwargs)

    def simulate(self):
        """Create a simulator for the module."""
        return Simulator(self.module, self.name)
    
    def mlir(self):
        """Return the MLIR representation."""
        return str(self.module)
    
    def __repr__(self):
        return f"<Module {self.name}>"
