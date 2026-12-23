"""
Compilation context manager for nested module compilation.
"""

import threading

_context_stack = threading.local()


class CompilationContext:
    """Thread-safe global compilation context."""
    def __init__(self):
        self.model = None
        self.instances = {}
        self.instance_idx = 0


class ScopeContext:
    """
    Module-local scope for tracking primitives.
    Wraps the global CompilationContext.
    """
    def __init__(self, global_context):
        self.global_context = global_context
        self.regs = []
        self.wires = []
        self.mem_names = set()
        self.properties = {}   # label -> kind ('assert' | 'assume' | 'cover')
        self.gates = {}        # (clock, reset, after_reset) -> shared enable for verif statements

    def unique_mem_name(self, name):
        """Return `name`, suffixed if this module already has such a memory."""
        unique, i = name, 1
        while unique in self.mem_names:
            unique, i = f"{name}_{i}", i + 1
        self.mem_names.add(unique)
        return unique

    
    def add_reg(self, reg):
        self.regs.append(reg)
        
    def add_wire(self, wire):
        self.wires.append(wire)

    def add_property(self, kind, label=None):
        """Register a verification statement; returns its (unique) label."""
        if label is None:
            label = f"{kind}_{len(self.properties)}"
        if label in self.properties:
            raise ValueError(
                f"Duplicate {kind} label '{label}' in this module "
                f"(already used by an {self.properties[label]}). Labels must be unique."
            )
        self.properties[label] = kind
        return label
    
    def __getattr__(self, name):
        """Proxy attributes to global context."""
        return getattr(self.global_context, name)
    
    def __setattr__(self, name, value):
        """Proxy attribute setting to global context."""
        if name in ('global_context', 'regs', 'wires', 'mem_names', 'properties', 'gates'):
            object.__setattr__(self, name, value)
        else:
            setattr(self.global_context, name, value)


class CompilationContextManager:
    """Context manager to track current compilation context."""
    
    def __init__(self, context):
        self.context = context
    
    def __enter__(self):
        if not hasattr(_context_stack, 'stack'):
            _context_stack.stack = []
        _context_stack.stack.append(self.context)
        return self.context
    
    def __exit__(self, *args):
        _context_stack.stack.pop()


def get_current_context():
    """Get the current compilation context, if any."""
    if not hasattr(_context_stack, 'stack') or not _context_stack.stack:
        return None
    return _context_stack.stack[-1]
