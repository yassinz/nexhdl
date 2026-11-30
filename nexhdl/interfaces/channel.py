"""
StreamChannel - Internal point-to-point handshaked channel
"""

from ..primitives.wire import Wire
from ..types.logic import Logic
from ..types.base import to_nex_type
from .stream import Stream, StreamHandle
from .base import InterfacePort, InterfaceRole


class _WireProxy:
    """Exposes wires as attributes by name for InterfaceHandle lookup."""

    def __init__(self, wires: dict):
        object.__setattr__(self, '_wires', wires)

    def __getattr__(self, name: str):
        wires = object.__getattribute__(self, '_wires')
        if name in wires:
            return wires[name]
        raise AttributeError(f"No signal '{name}'")

    def __setattr__(self, name: str, value):
        wires = object.__getattribute__(self, '_wires')
        if name in wires:
            wires[name].assign = value
            return
        raise AttributeError(f"No signal '{name}'")


class StreamChannelInstance:
    """
    An instantiated internal channel.

    Usage::

        chan = StreamChannel[Logic[32]]()
        # producer side: drive valid/data, read ready
        chan.producer.push(data, enable=valid)
        # consumer side: read valid/data, drive ready
        chan.consumer.pop(enable=ready)
        # or pipe
        submod_out >> chan.consumer
        chan.producer >> submod_inp
    """

    def __init__(self, producer: StreamHandle, consumer: StreamHandle):
        self.producer = producer
        self.consumer = consumer

    def __repr__(self):
        return f"<StreamChannel producer={self.producer} consumer={self.consumer}>"


class StreamChannelType:
    def __init__(self, data_type):
        self._data_type = to_nex_type(data_type)

    def __call__(self, name: str = "chan") -> StreamChannelInstance:
        dt = self._data_type
        data_wire  = Wire[dt]()
        valid_wire = Wire[Logic[1]]()
        ready_wire = Wire[Logic[1]]()

        # InterfaceHandle builds full_name as f"{handle_name}_{port_name}"
        # producer handle name = f"{name}_prod"  → keys: {name}_prod_data, _valid, _ready
        # consumer handle name = f"{name}_cons"  → keys: {name}_cons_data, _valid, _ready
        prod_name = f"{name}_prod"
        cons_name = f"{name}_cons"

        prod_proxy = _WireProxy({
            f"{prod_name}_data":  data_wire,
            f"{prod_name}_valid": valid_wire,
            f"{prod_name}_ready": ready_wire,
        })
        cons_proxy = _WireProxy({
            f"{cons_name}_data":  data_wire,
            f"{cons_name}_valid": valid_wire,
            f"{cons_name}_ready": ready_wire,
        })

        stream_cls = Stream[dt]
        prod_spec = InterfacePort(stream_cls, role=InterfaceRole.OUTPUT)
        cons_spec = InterfacePort(stream_cls, role=InterfaceRole.INPUT)

        producer = StreamHandle(prod_name, prod_spec, prod_proxy)
        consumer = StreamHandle(cons_name, cons_spec, cons_proxy)

        return StreamChannelInstance(producer, consumer)


class StreamChannel:
    """
    Internal point-to-point streaming channel.

    Usage::

        chan = StreamChannel[Logic[32]]()
        submod_a.out >> chan.consumer   # submod_a drives the channel
        chan.producer >> submod_b.inp   # channel drives submod_b
    """

    def __init__(self):
        raise TypeError("Use StreamChannel[T]() to create a channel.")

    def __class_getitem__(cls, data_type) -> StreamChannelType:
        return StreamChannelType(data_type)
