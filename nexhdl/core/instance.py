"""
InstanceHandle - Result of module instantiation
"""


class InstanceHandle:
    """
    Handle for a module instance.
    
    Provides attribute access to output ports.
    """
    
    def __init__(self, module_name, output_names, output_values, inputs=None, interfaces=None):
        """
        Initialize instance handle.
        
        Args:
            module_name: Name of the instantiated module
            output_names: List of output port names
            output_values: List of output NexValue objects
            inputs: Optional dict of input port kwargs passed at instantiation
            interfaces: Optional dict of {interface_name: InterfacePort}
        """
        self._module_name = module_name
        self._outputs = dict(zip(output_names, output_values))
        self._inputs = inputs or {}
        self._interfaces = interfaces or {}
        self._interface_handles = {}
    
    def __getattr__(self, name):
        """Get output port value or interface handle."""
        if name.startswith('_'):
            return object.__getattribute__(self, name)
        
        if name in self._interfaces:
            if name not in self._interface_handles:
                spec = self._interfaces[name]
                self._interface_handles[name] = spec.interface_cls.create_handle(name, spec, self)
            return self._interface_handles[name]

        if name in self._outputs:
            return self._outputs[name]
        
        available = list(self._outputs.keys()) + list(self._interfaces.keys())
        raise AttributeError(
            f"Instance of '{self._module_name}' has no output port or interface named '{name}'.\n"
            f"Available outputs: {', '.join(available)}"
        )
    
    def __setattr__(self, name, value):
        """Assign to bound Wire inputs; prevent assigning to read-only outputs."""
        if name.startswith('_'):
            object.__setattr__(self, name, value)
            return

        if name in self._inputs:
            target = self._inputs[name]
            if hasattr(target, '_wire_is_assigned'):
                target.assign = value
                return
            raise AttributeError(
                f"Cannot assign to input port '{name}' of module instance '{self._module_name}': "
                f"it was not bound to a Wire."
            )
        
        raise AttributeError(
            f"Cannot assign to output port '{name}' of module instance.\n"
            f"Module outputs are read-only."
        )
    
    @property
    def outputs(self):
        """Get dictionary of all outputs."""
        return self._outputs.copy()
    
    def __repr__(self):
        output_names = list(self._outputs.keys())
        return f"<{self._module_name} instance: outputs={output_names}>"
