"""
Interface Channels - Internal point-to-point bidirectional wires for any Interface
"""

from typing import Any, Dict

from ..parameters import ParameterResolver
from ..types.base import to_nex_type
from .base import Interface, InterfaceHandle, InterfacePort, InterfaceRole, _ChannelWireTarget
from .stream import Stream


class InterfaceChannel:
    """
    Instantiated bidirectional bundle of Wires for any Interface.

    Provides two strictly direction-checked handles:
      - ``inp`` (alias ``sink``): driver side into the channel
        (drives Interface OUTPUT signals, reads Interface INPUT signals).
      - ``out`` (alias ``source``): receiver side out of the channel
        (reads Interface OUTPUT signals, drives Interface INPUT signals).

    Usage::

        chan = StreamChannel[Logic[32]]()      # or Wire[Stream[Logic[32]]]()
        prod.out >> chan.inp
        chan.out >> cons.inp

        # Or pass directly when instantiating submodules:
        prod = ProducerMod(clk=io.clk, rst=io.rst, out=chan)
        cons = ConsumerMod(clk=io.clk, rst=io.rst, inp=chan)
    """

    def __init__(self, interface_cls: type, name: str = "chan"):
        from ..primitives.wire import Wire

        if not (isinstance(interface_cls, type) and issubclass(interface_cls, Interface)):
            raise TypeError(f"Expected Interface subclass, got {interface_cls!r}")
        if interface_cls.__dict__.get("__type_params__"):
            raise TypeError(f"Generic interface '{interface_cls.__name__}' needs parameters")

        self._interface_cls = interface_cls
        self._name = name

        base_spec = InterfacePort(interface_cls, role=InterfaceRole.OUTPUT)
        self._wires: Dict[str, Any] = {}
        for rel_name, _dir, type_obj in base_spec.iter_leaves():
            if type_obj is None:
                raise ValueError(f"Interface signal '{rel_name}' has no type specified.")
            nex_t = to_nex_type(type_obj)
            self._wires[rel_name] = Wire[nex_t](name=f"{name}_{rel_name}")

        target = _ChannelWireTarget(self._wires)
        inp_spec = InterfacePort(interface_cls, role=InterfaceRole.OUTPUT)
        out_spec = InterfacePort(interface_cls, role=InterfaceRole.INPUT)

        self.inp: InterfaceHandle = interface_cls.create_handle(f"{name}_inp", inp_spec, target)
        self.out: InterfaceHandle = interface_cls.create_handle(f"{name}_out", out_spec, target)

    @property
    def sink(self) -> InterfaceHandle:
        return self.inp

    @property
    def source(self) -> InterfaceHandle:
        return self.out

    def set_name(self, name: str) -> None:
        self._name = name
        self.inp._name = f"{name}_inp"
        self.out._name = f"{name}_out"
        for rel_name, wire in self._wires.items():
            wire.set_name(f"{name}_{rel_name}")

    def __repr__(self) -> str:
        return f"<{self._interface_cls.__name__}Channel '{self._name}'>"


# Backward-compatible alias
StreamChannelInstance = InterfaceChannel


class StreamChannelType:
    """Parameterized StreamChannel[T] factory."""

    def __init__(self, data_type: Any):
        self._raw_type = data_type
        try:
            self._data_type = to_nex_type(data_type)
        except TypeError:
            # Allow unresolved ParameterProxy until specialization
            self._data_type = data_type

    def __resolve_parameters__(self, param_dict: Dict[str, Any]) -> "StreamChannelType":
        resolved = ParameterResolver.resolve(self._data_type, param_dict)
        if resolved is not self._data_type:
            return StreamChannelType(resolved)
        return self

    def __call__(self, name: str = "chan") -> InterfaceChannel:
        dt = to_nex_type(self._data_type)
        return InterfaceChannel(Stream[dt], name=name)

    def __repr__(self) -> str:
        return f"StreamChannel[{self._data_type}]"


class StreamChannel:
    """
    Internal point-to-point streaming channel factory.

    Usage::

        chan = StreamChannel[Logic[32]]()
        submod_a.out >> chan.inp
        chan.out >> submod_b.inp
    """

    def __init__(self):
        raise TypeError("Use StreamChannel[T]() to create a channel.")

    def __class_getitem__(cls, data_type: Any) -> StreamChannelType:
        return StreamChannelType(data_type)
