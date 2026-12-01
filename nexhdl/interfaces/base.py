"""
Interface and Bundle Base Classes

Provides grouping of related hardware ports with direction flipping,
inheritance, nesting, parameterization, and capability-checked wiring:
- Master / Slave
- Producer / Consumer (Source / Sink)
- Flipped
"""

import inspect
from typing import Any, Callable, Dict, List, Optional, Tuple, TypeVar
from circt.dialects import hw

from ..core.ports import PortDirection, INPUT, OUTPUT
from ..parameters import ParameterizedMeta, ParameterResolver, ParameterProxy
from ..types.base import to_nex_type


class InterfaceRole:
    INPUT = "input"
    OUTPUT = "output"
    # Legacy aliases
    MASTER = "output"
    SLAVE = "input"

    _INPUT_ALIASES = frozenset(("input", "slave", "consumer"))
    _OUTPUT_ALIASES = frozenset(("output", "master", "producer"))

    @classmethod
    def is_flipped(cls, role: str) -> bool:
        if role in cls._INPUT_ALIASES:
            return True
        if role in cls._OUTPUT_ALIASES:
            return False
        raise ValueError(
            f"Unknown InterfaceRole '{role}'. Expected one of "
            f"{sorted(cls._INPUT_ALIASES | cls._OUTPUT_ALIASES)}."
        )


def _flip_direction(direction):
    if direction == hw.ModulePortDirection.INPUT:
        return hw.ModulePortDirection.OUTPUT
    if direction == hw.ModulePortDirection.OUTPUT:
        return hw.ModulePortDirection.INPUT
    return direction


class _ChannelWireTarget:
    """Marker wrapper exposing an InterfaceChannel's leaf wires to InterfaceHandle."""

    def __init__(self, wires: Dict[str, Any]):
        self.wires = wires


class _SignalEndpoint:
    """Capability-checked read/write endpoint for a single leaf interface signal."""

    __slots__ = ("name", "type_obj", "is_driver", "_read_fn", "_write_fn")

    def __init__(
        self,
        name: str,
        type_obj: Any,
        is_driver: bool,
        read_fn: Callable[[], Any],
        write_fn: Callable[[Any], None],
    ):
        self.name = name
        self.type_obj = type_obj
        self.is_driver = is_driver
        self._read_fn = read_fn
        self._write_fn = write_fn

    def read(self) -> Any:
        return self._read_fn()

    def write(self, value: Any) -> None:
        self._write_fn(value)


def _collect_field_defs(cls) -> Dict[str, Any]:
    """
    Collect port and sub-interface annotations across the MRO (subclass wins).
    Resolves generic base annotations when inspecting parameterized specializations.
    """
    fields: Dict[str, Any] = {}
    for klass in reversed(cls.__mro__):
        own_dict = klass.__dict__
        if "_generic_base" in own_dict and "_type_args" in own_dict:
            base = own_dict["_generic_base"]
            args = own_dict["_type_args"]
            type_params = getattr(base, "__type_params__", ())
            param_map = {
                tp.__name__: (ParameterProxy(arg.__name__) if isinstance(arg, TypeVar) else arg)
                for tp, arg in zip(type_params, args)
            }
            base_fields = _collect_field_defs(base)
            for k, v in base_fields.items():
                fields[k] = ParameterResolver.resolve(v, param_map)
        else:
            own_anns = own_dict.get("__annotations__", {})
            for port_name, annotation in own_anns.items():
                if isinstance(annotation, type) and issubclass(annotation, Interface):
                    annotation = InterfacePort(annotation, role=InterfaceRole.OUTPUT)
                if isinstance(annotation, (PortDirection, InterfacePort)):
                    fields[port_name] = annotation
    return fields


class InterfaceMeta(ParameterizedMeta):
    """Metaclass for Interface and Bundle definitions."""

    def __new__(mcs, name, bases, namespace):
        cls = super().__new__(mcs, name, bases, namespace)
        cls._port_defs = _collect_field_defs(cls)
        return cls

    def __getitem__(cls, params):
        if isinstance(params, tuple):
            norm = tuple(
                ParameterProxy(p.__name__) if isinstance(p, TypeVar) else p
                for p in params
            )
        else:
            norm = ParameterProxy(params.__name__) if isinstance(params, TypeVar) else params
        return super().__getitem__(norm)

    @property
    def flipped(cls) -> "InterfacePort":
        """Flipped interface port (INPUT role)."""
        return InterfacePort(cls, role=InterfaceRole.INPUT)

    def _as_port(cls, role: str) -> "InterfacePort":
        return InterfacePort(cls, role=role)


class InterfacePort:
    """Represents an Interface used as a module or nested interface port annotation."""

    def __init__(self, interface_cls, role: str = InterfaceRole.OUTPUT):
        if not (isinstance(interface_cls, type) and issubclass(interface_cls, Interface)):
            raise TypeError(
                f"InterfacePort requires an Interface subclass, got {interface_cls!r}"
            )
        self.interface_cls = interface_cls
        self._flipped = InterfaceRole.is_flipped(role)
        self.role = InterfaceRole.INPUT if self._flipped else InterfaceRole.OUTPUT

    @property
    def is_flipped(self) -> bool:
        return self._flipped

    @property
    def is_input(self) -> bool:
        return self._flipped

    @property
    def is_output(self) -> bool:
        return not self._flipped

    @property
    def flipped(self) -> "InterfacePort":
        new_role = InterfaceRole.OUTPUT if self._flipped else InterfaceRole.INPUT
        return InterfacePort(self.interface_cls, role=new_role)

    def iter_leaves(
        self, prefix: str = "", _seen: Optional[frozenset] = None
    ) -> List[Tuple[str, Any, Any]]:
        """
        Recursively flatten the interface into (relative_name, direction, type_obj) tuples.
        """
        seen = _seen or frozenset()
        if self.interface_cls in seen:
            raise ValueError(
                f"Cyclic interface definition detected involving '{self.interface_cls.__name__}'."
            )
        next_seen = seen | {self.interface_cls}

        flattened: List[Tuple[str, Any, Any]] = []
        port_defs = _collect_field_defs(self.interface_cls)

        for name, spec in port_defs.items():
            full_name = f"{prefix}_{name}" if prefix else name
            if isinstance(spec, InterfacePort):
                effective_role = (
                    InterfaceRole.INPUT
                    if (spec.is_flipped ^ self.is_flipped)
                    else InterfaceRole.OUTPUT
                )
                sub_port = InterfacePort(spec.interface_cls, role=effective_role)
                flattened.extend(sub_port.iter_leaves(full_name, _seen=next_seen))
            else:
                direction = spec.direction
                if self.is_flipped:
                    direction = _flip_direction(direction)
                flattened.append((full_name, direction, spec.type_obj))

        return flattened

    def get_flattened_ports(self, prefix: str) -> List[Tuple[str, Any, Any]]:
        """
        Flatten the interface into concrete (port_name, direction, type_obj) tuples.
        """
        return self.iter_leaves(prefix=prefix)

    def __resolve_parameters__(self, param_dict: Dict[str, Any]):
        resolved_cls = ParameterResolver.resolve(self.interface_cls, param_dict)
        if resolved_cls is not self.interface_cls:
            return InterfacePort(resolved_cls, self.role)
        return self

    def __eq__(self, other):
        if not isinstance(other, InterfacePort):
            return NotImplemented
        return self.interface_cls == other.interface_cls and self._flipped == other._flipped

    def __repr__(self):
        dir_name = "INPUT" if self.is_flipped else "OUTPUT"
        return f"{dir_name}[{self.interface_cls.__name__}]"


def _make_endpoint(
    rel_name: str,
    full_name: str,
    direction: Any,
    type_obj: Any,
    io_ref: Any,
) -> _SignalEndpoint:
    """Create a capability-checked _SignalEndpoint for IO, InstanceHandle, or _ChannelWireTarget."""
    from ..core.instance import InstanceHandle

    if isinstance(io_ref, _ChannelWireTarget):
        is_driver = direction == hw.ModulePortDirection.OUTPUT
        wire = io_ref.wires[rel_name]

        def _read():
            return wire

        def _write(val):
            wire.assign = val

        return _SignalEndpoint(rel_name, type_obj, is_driver, _read, _write)

    if isinstance(io_ref, InstanceHandle):
        is_driver = direction == hw.ModulePortDirection.INPUT

        def _read():
            if direction == hw.ModulePortDirection.OUTPUT:
                return io_ref._outputs[full_name]
            if full_name in io_ref._inputs:
                return io_ref._inputs[full_name]
            raise AttributeError(
                f"Input signal '{full_name}' on instance '{io_ref._module_name}' is not readable."
            )

        def _write(val):
            setattr(io_ref, full_name, val)

        return _SignalEndpoint(rel_name, type_obj, is_driver, _read, _write)

    # Module IO backend
    is_driver = direction == hw.ModulePortDirection.OUTPUT

    def _read():
        return getattr(io_ref, full_name)

    def _write(val):
        setattr(io_ref, full_name, val)

    return _SignalEndpoint(rel_name, type_obj, is_driver, _read, _write)


class InterfaceHandle:
    """
    Runtime handle provided inside build(self, io), on submodule InstanceHandles,
    and on InterfaceChannels to interact with an interface.
    """

    def __init__(self, name: str, port_spec: InterfacePort, io_ref: Any, _rel_prefix: str = ""):
        self._name = name
        self._spec = port_spec
        self._io = io_ref
        self._rel_prefix = _rel_prefix
        self._fields: Dict[str, Any] = {}
        self._leaves: Dict[str, _SignalEndpoint] = {}

        field_defs = _collect_field_defs(port_spec.interface_cls)
        for field_name, spec in field_defs.items():
            full_name = f"{name}_{field_name}"
            rel_name = f"{_rel_prefix}_{field_name}" if _rel_prefix else field_name
            if isinstance(spec, InterfacePort):
                effective_role = (
                    InterfaceRole.INPUT
                    if (spec.is_flipped ^ port_spec.is_flipped)
                    else InterfaceRole.OUTPUT
                )
                sub_spec = InterfacePort(spec.interface_cls, role=effective_role)
                sub_handle = spec.interface_cls.create_handle(
                    full_name, sub_spec, io_ref, _rel_prefix=rel_name
                )
                self._fields[field_name] = sub_handle
                for sub_rel, ep in sub_handle._leaves.items():
                    self._leaves[f"{field_name}_{sub_rel}"] = ep
            else:
                direction = spec.direction
                if port_spec.is_flipped:
                    direction = _flip_direction(direction)
                ep = _make_endpoint(rel_name, full_name, direction, spec.type_obj, io_ref)
                self._fields[field_name] = ep
                self._leaves[field_name] = ep

    def __getattr__(self, name: str):
        if name.startswith("_"):
            return object.__getattribute__(self, name)

        fields = object.__getattribute__(self, "_fields")
        if name in fields:
            entry = fields[name]
            if isinstance(entry, _SignalEndpoint):
                return entry.read()
            return entry

        # Fall back to descriptors / methods / attributes defined on the interface class
        interface_cls = object.__getattribute__(self, "_spec").interface_cls
        try:
            attr = inspect.getattr_static(interface_cls, name)
        except AttributeError:
            raise AttributeError(f"Interface '{self._name}' has no signal '{name}'") from None

        if hasattr(attr, "__get__"):
            return attr.__get__(self, type(self))
        return attr

    def __setattr__(self, name: str, value: Any):
        if name.startswith("_"):
            object.__setattr__(self, name, value)
            return

        fields = object.__getattribute__(self, "_fields")
        if name in fields:
            entry = fields[name]
            if isinstance(entry, InterfaceHandle):
                raise AttributeError(
                    f"Cannot assign directly to nested interface '{name}' on '{self._name}'. "
                    f"Use '{name}.connect(...)' or '>>'."
                )
            if not entry.is_driver:
                raise AttributeError(
                    f"Cannot assign to read-only signal '{name}' on interface '{self._name}'."
                )
            entry.write(value)
            return

        raise AttributeError(f"Interface '{self._name}' has no signal '{name}'")

    def _validate_compatible(self, other: "InterfaceHandle") -> None:
        if not isinstance(other, InterfaceHandle):
            raise TypeError(f"Cannot connect {type(other).__name__} to InterfaceHandle")

        if set(self._leaves.keys()) != set(other._leaves.keys()):
            raise TypeError(
                f"Cannot connect incompatible interfaces {self!r} and {other!r}: "
                f"signal mismatch ({sorted(self._leaves.keys())} vs {sorted(other._leaves.keys())})."
            )

        for sig, self_ep in self._leaves.items():
            other_ep = other._leaves[sig]
            if self_ep.type_obj is not None and other_ep.type_obj is not None:
                try:
                    t1 = to_nex_type(self_ep.type_obj)
                    t2 = to_nex_type(other_ep.type_obj)
                    if t1.type != t2.type:
                        raise TypeError(
                            f"Type mismatch on signal '{sig}' when connecting "
                            f"{self!r} and {other!r}: {t1} vs {t2}."
                        )
                except TypeError as exc:
                    if "Type mismatch on signal" in str(exc):
                        raise
                    if self_ep.type_obj != other_ep.type_obj:
                        raise TypeError(
                            f"Type mismatch on signal '{sig}' when connecting "
                            f"{self!r} and {other!r}: {self_ep.type_obj} vs {other_ep.type_obj}."
                        ) from None

    def connect(self, other: "InterfaceHandle"):
        """
        Connect this interface to another complementary interface handle.
        """
        self._validate_compatible(other)

        for sig, self_ep in self._leaves.items():
            other_ep = other._leaves[sig]
            if self_ep.is_driver == other_ep.is_driver:
                role_err = "both sides drive" if self_ep.is_driver else "neither side drives"
                raise TypeError(
                    f"Cannot connect {self!r} and {other!r}: {role_err} signal '{sig}'."
                )

        for sig, self_ep in self._leaves.items():
            other_ep = other._leaves[sig]
            if self_ep.is_driver:
                self_ep.write(other_ep.read())
            else:
                other_ep.write(self_ep.read())

    def __rshift__(self, other: "InterfaceHandle"):
        """Pipe operator: self >> other."""
        self.connect(other)
        return other

    def __repr__(self):
        return f"<InterfaceHandle '{self._name}' ({self._spec})>"


class Interface(metaclass=InterfaceMeta):
    """
    Base class for defining hardware interfaces and bundles.

    Example:
    ```python
    class Stream[T](Interface):
        valid: OUTPUT[Logic[1]]
        ready: INPUT[Logic[1]]
        data:  OUTPUT[T]
    ```
    """

    _handle_class = InterfaceHandle

    @classmethod
    def __resolve_parameters__(cls, param_dict):
        own_dict = cls.__dict__
        if "_generic_base" in own_dict and "_type_args" in own_dict:
            new_args = [
                param_dict.get(arg.__name__, arg)
                if isinstance(arg, TypeVar)
                else ParameterResolver.resolve(arg, param_dict)
                for arg in own_dict["_type_args"]
            ]
            if new_args != list(own_dict["_type_args"]):
                base = own_dict["_generic_base"]
                return base[tuple(new_args)] if len(new_args) > 1 else base[new_args[0]]
            return cls

        type_params = own_dict.get("__type_params__")
        if type_params:
            param_values = [param_dict.get(tp.__name__) for tp in type_params]
            if all(v is not None for v in param_values):
                return cls[tuple(param_values)] if len(param_values) > 1 else cls[param_values[0]]
        return cls

    @classmethod
    def create_handle(
        cls, name: str, port_spec: InterfacePort, io_ref: Any, _rel_prefix: str = ""
    ) -> InterfaceHandle:
        return cls._handle_class(name, port_spec, io_ref, _rel_prefix=_rel_prefix)


# Alias
Bundle = Interface
