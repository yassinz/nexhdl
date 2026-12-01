"""
ModuleMeta - Metaclass for Module
"""

import types
from circt.dialects import hw

from .ports import PortDirection
from ..parameters import ParameterizedNamespace, ParameterResolver, Param, specialize_function, specialize_descriptor
from ..types.base import to_nex_type


_DIRECTION_MAP = {
    hw.ModulePortDirection.INPUT: 'input',
    hw.ModulePortDirection.OUTPUT: 'output',
}


def _collect_module_ports(annotations: dict):
    """Collect scalar and flattened interface ports from a module's annotations."""
    from ..interfaces.base import InterfacePort, Interface, InterfaceRole

    ports = {'input': [], 'output': []}
    port_types = {}
    interfaces = {}

    for port_name, annotation in annotations.items():
        if isinstance(annotation, type) and issubclass(annotation, Interface):
            annotation = InterfacePort(annotation, role=InterfaceRole.OUTPUT)

        if isinstance(annotation, InterfacePort):
            interfaces[port_name] = annotation
            flattened = annotation.get_flattened_ports(port_name)
            for full_name, direction, type_obj in flattened:
                if type_obj is None:
                    raise ValueError(f"Interface port '{full_name}' has no type specified.")
                try:
                    type_obj = to_nex_type(type_obj)
                except TypeError:
                    pass
                port_types[full_name] = type_obj
                key = _DIRECTION_MAP.get(direction)
                if key:
                    ports[key].append((full_name, direction))
            continue

        if not isinstance(annotation, PortDirection):
            continue

        if annotation.type_obj is None:
            raise ValueError(
                f"Port '{port_name}' must have an explicit type. "
                f"Use {annotation.__class__.__name__}[Type] syntax."
            )

        type_obj = annotation.type_obj
        try:
            type_obj = to_nex_type(type_obj)
        except TypeError:
            pass
        port_types[port_name] = type_obj

        key = _DIRECTION_MAP.get(annotation.direction)
        if key:
            ports[key].append((port_name, annotation.direction))

    return ports, port_types, interfaces


def _bind_interface_kwargs(cls, kwargs: dict):
    """
    Expand InterfaceHandle / InterfaceChannel kwargs into flattened input kwargs,
    validate compatibility/directions, and auto-create Wires for omitted interface ports.
    Returns (expanded_kwargs, post_connect_list).
    """
    from ..interfaces.base import InterfaceHandle
    from ..interfaces.channel import InterfaceChannel
    from ..primitives.wire import Wire

    interfaces = getattr(cls, '_interfaces', {})
    if not interfaces:
        return kwargs, []

    expanded_kwargs = {}
    post_connect = []

    for k, v in kwargs.items():
        if k in interfaces:
            iface_spec = interfaces[k]
            if isinstance(v, InterfaceChannel):
                v = v.inp if iface_spec.is_output else v.out

            if not isinstance(v, InterfaceHandle):
                raise TypeError(
                    f"Port '{k}' of module '{cls.__name__}' expects an InterfaceHandle "
                    f"or InterfaceChannel, got {type(v).__name__}."
                )

            flattened = iface_spec.get_flattened_ports(k)
            expected_rels = {full_name[len(k) + 1:] for full_name, _, _ in flattened}
            if set(v._leaves.keys()) != expected_rels:
                raise TypeError(
                    f"Incompatible interface passed to '{cls.__name__}.{k}': "
                    f"expected signals {sorted(expected_rels)}, got {sorted(v._leaves.keys())}."
                )

            for full_name, direction, type_obj in flattened:
                rel_name = full_name[len(k) + 1:]
                ep = v._leaves[rel_name]
                sub_expects_input = direction == hw.ModulePortDirection.INPUT
                if sub_expects_input == ep.is_driver:
                    expected = "readable (source)" if sub_expects_input else "writable (driver)"
                    raise TypeError(
                        f"Direction mismatch on signal '{rel_name}' when binding "
                        f"{v!r} to '{cls.__name__}.{k}': expected {expected} endpoint."
                    )
                if ep.type_obj is not None and type_obj is not None:
                    try:
                        if to_nex_type(ep.type_obj).type != to_nex_type(type_obj).type:
                            raise TypeError(
                                f"Type mismatch on signal '{rel_name}' when binding "
                                f"{v!r} to '{cls.__name__}.{k}': {ep.type_obj} vs {type_obj}."
                            )
                    except TypeError as exc:
                        if "Type mismatch on signal" in str(exc):
                            raise

                if sub_expects_input:
                    expanded_kwargs[full_name] = ep.read()

            post_connect.append((k, v))
        else:
            expanded_kwargs[k] = v

    # Auto-wire omitted interface ports with internal Wires so `sub_a.out >> sub_b.inp`
    # works directly without boilerplate manual Wire declarations.
    for k, iface_spec in interfaces.items():
        if k in kwargs:
            continue
        flattened = iface_spec.get_flattened_ports(k)
        input_ports = [
            (full_name, type_obj)
            for full_name, direction, type_obj in flattened
            if direction == hw.ModulePortDirection.INPUT
        ]
        if input_ports and not any(full_name in expanded_kwargs for full_name, _ in input_ports):
            for full_name, type_obj in input_ports:
                rel_name = full_name[len(k) + 1:]
                w = Wire[to_nex_type(type_obj)](name=f"_iface_{k}_{rel_name}")
                w._iface_port_hint = f"{cls.__name__}.{k}.{rel_name}"
                expanded_kwargs[full_name] = w

    return expanded_kwargs, post_connect


class ModuleMeta(type):
    """Metaclass that processes module port annotations and parameters."""
    
    @classmethod
    def __prepare__(mcs, name, bases, **kwargs):
        return ParameterizedNamespace()
    
    def __new__(cls, name, bases, namespace):
        hw_name = name.replace('[', '_').replace(']', '').replace(',', 'x').replace(' ', '')
        hw_name = hw_name.replace('<', '').replace('>', '')
        
        # If it's a parameterized module (already has _port_type_objs), just set the name and return
        if '_port_type_objs' in namespace:
            namespace['name'] = hw_name
            return super().__new__(cls, name, bases, namespace)

        # Forbid inheriting ports from a concrete Module base.
        # Ports must be declared on the class itself; silent inheritance
        # causes hard-to-debug mismatches between the declared ports and
        # the build() body.
        for base in bases:
            if hasattr(base, '_port_type_objs') and base._port_type_objs:
                raise TypeError(
                    f"Module '{name}' inherits from '{base.__name__}' which already defines ports. "
                    f"Port inheritance is not supported; redeclare all ports on '{name}'."
                )

        ports, port_types, interfaces = _collect_module_ports(namespace.get('__annotations__', {}))
        
        namespace['name'] = hw_name
        namespace['inputs'] = ports['input']
        namespace['outputs'] = ports['output']
        namespace['ports'] = ports['input'] + ports['output']
        namespace['_port_type_objs'] = port_types
        namespace['_interfaces'] = interfaces
        
        return super().__new__(cls, name, bases, namespace)
    
    def __getitem__(cls, params):
        """Parameterization: MyModule[T, N]"""
        if not isinstance(params, tuple):
            params = (params,)
        
        type_params = getattr(cls, '__type_params__', ())
        if not type_params:
            raise TypeError(f"Module '{cls.__name__}' is not parameterized.")
        
        if len(params) != len(type_params):
            raise TypeError(
                f"Module '{cls.__name__}' expects {len(type_params)} type parameters, "
                f"but got {len(params)}."
            )
        
        # Validate parameters against bounds
        for tp, val in zip(type_params, params):
            bound = getattr(tp, "__bound__", None)
            if isinstance(bound, Param):
                bound.validate(tp.__name__, val)
        
        param_dict = {p.__name__: v for p, v in zip(type_params, params)}
        new_namespace = cls._build_parameterized_namespace(param_dict)
        class_name = f'{cls.__name__}[{",".join(map(str, params))}]'
        
        return type(class_name, (cls,), new_namespace)

    
    def _build_parameterized_namespace(cls, param_dict):
        """Build namespace for parameterized class."""
        extended_params = param_dict.copy()
        new_namespace = extended_params.copy()
        
        _SKIP = frozenset(('inputs', 'outputs', 'ports', '_port_type_objs', '_interfaces'))

        for key, value in cls.__dict__.items():
            if key.startswith('__') or key in param_dict or key in _SKIP:
                continue
            if isinstance(value, types.FunctionType):
                new_namespace[key] = specialize_function(value, extended_params)
            elif isinstance(value, (staticmethod, classmethod, property)):
                new_namespace[key] = specialize_descriptor(value, extended_params)
            else:
                new_namespace[key] = ParameterResolver.resolve(value, extended_params)
                extended_params[key] = new_namespace[key]
        
        # Resolve annotations and rebuild flattened ports + interfaces cleanly
        resolved_annotations = {}
        if hasattr(cls, '__annotations__'):
            resolved_annotations = ParameterResolver.resolve_annotations(
                cls.__annotations__, extended_params
            )
            new_namespace['__annotations__'] = resolved_annotations

        ports, port_types, interfaces = _collect_module_ports(resolved_annotations)
        new_namespace['inputs'] = ports['input']
        new_namespace['outputs'] = ports['output']
        new_namespace['ports'] = ports['input'] + ports['output']
        new_namespace['_port_type_objs'] = port_types
        new_namespace['_interfaces'] = interfaces
        
        return new_namespace
    
    def __call__(cls, **kwargs):
        """Handle module instantiation with parameter validation."""
        from .context import get_current_context
        
        # Check for unresolved type parameters
        if hasattr(cls, '__type_params__') and cls.__type_params__:
            param_names = [p.__name__ for p in cls.__type_params__]
            raise TypeError(
                f"Cannot instantiate parameterized module {cls.__name__} without type parameters.\n"
                f"Use {cls.__name__}[{', '.join(param_names)}](...) syntax."
            )
        
        context = get_current_context()
        if context is not None:
            kwargs, post_connect = _bind_interface_kwargs(cls, kwargs)

            if kwargs and hasattr(cls, '_port_type_objs'):
                for port_name in kwargs:
                    if port_name not in cls._port_type_objs:
                        available = list(cls._port_type_objs.keys())
                        raise ValueError(
                            f"Unknown port '{port_name}' for module {cls.__name__}. "
                            f"Available ports: {available}"
                        )

            temp = super().__call__()
            temp.compile(context)
            handle = temp.hw_module.instance(**kwargs)
            handle._interfaces = getattr(cls, '_interfaces', {})

            for iface_name, target_handle in post_connect:
                sub_handle = getattr(handle, iface_name)
                for rel_name, sub_ep in sub_handle._leaves.items():
                    if not sub_ep.is_driver:
                        target_handle._leaves[rel_name].write(sub_ep.read())

            return handle

        # Validate port values if provided outside context
        if kwargs and hasattr(cls, '_port_type_objs'):
            for port_name in kwargs:
                if port_name not in cls._port_type_objs:
                    available = list(cls._port_type_objs.keys())
                    raise ValueError(
                        f"Unknown port '{port_name}' for module {cls.__name__}. "
                        f"Available ports: {available}"
                    )
        
        return super().__call__(**kwargs)
    
    @staticmethod
    def _inject_params_to_func(func, param_dict):
        """Inject parameters into function globals and closures."""
        return specialize_function(func, param_dict)
