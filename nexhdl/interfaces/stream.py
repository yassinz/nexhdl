"""
Stream Interface (Ready/Valid Protocol)

A standard handshaked streaming channel with data, valid, and ready signals.
"""

from typing import Any
from ..core.ports import INPUT, OUTPUT
from ..types.logic import Logic
from ..types.base import NexValue
from .base import Interface, InterfacePort, InterfaceHandle, InterfaceRole


class StreamHandle(InterfaceHandle):
    """
    Handle for Stream interfaces in module build().

    Provides:
    - stream.data, stream.valid, stream.ready
    - stream.fire: handshake occurred (valid & ready)
    - stream.push(data, enable)
    - stream.pop(enable)
    - stream.connect(other) / stream >> other
    """

    @property
    def is_output(self) -> bool:
        return self._spec.is_output

    @property
    def is_input(self) -> bool:
        return self._spec.is_input

    @property
    def is_source(self) -> bool:
        """Whether this handle acts as a stream data source (valid/data readable, ready writable)."""
        from ..core.instance import InstanceHandle
        if isinstance(self._io, InstanceHandle):
            return self.is_output
        return self.is_input

    @property
    def is_sink(self) -> bool:
        """Whether this handle acts as a stream data sink (valid/data writable, ready readable)."""
        from ..core.instance import InstanceHandle
        if isinstance(self._io, InstanceHandle):
            return self.is_input
        return self.is_output

    @property
    def is_producer(self) -> bool:
        return self.is_output

    @property
    def is_consumer(self) -> bool:
        return self.is_input

    @property
    def fire(self) -> Logic:
        """Handshake complete (valid and ready both high)."""
        return self.valid & self.ready

    def push(self, data: Any, enable: Any = None):
        """
        Drive data onto the stream.

        Args:
            data: Payload to send
            enable: Condition when data is valid (default 1)
        """
        valid_val = Logic[1](1) if enable is None else (
            Logic[1](enable) if isinstance(enable, int) else enable
        )
        self.valid = valid_val
        self.data = data

    def pop(self, enable: Any = None) -> NexValue:
        """
        Signal ready to receive data from the stream.

        Args:
            enable: Condition when ready to accept (default 1)

        Returns:
            The data payload
        """
        ready_val = Logic[1](1) if enable is None else (
            Logic[1](enable) if isinstance(enable, int) else enable
        )
        self.ready = ready_val
        return self.data

    def connect(self, other: 'StreamHandle'):
        """
        Connect a stream source to a stream sink.

        Data and valid flow from source to sink.
        Ready flows from sink to source.
        """
        if not isinstance(other, StreamHandle):
            return super().connect(other)

        # Data and valid flow from source (self) to sink (other);
        # ready flows from sink (other) to source (self).
        if self.is_source and other.is_sink:
            other.valid = self.valid
            other.data = self.data
            self.ready = other.ready
        else:
            raise TypeError(
                f"Cannot connect {self!r} >> {other!r}: "
                f"left side must be a stream source and right side must be a stream sink."
            )

    def __repr__(self):
        dir_str = "OUTPUT" if self.is_output else "INPUT"
        return f"<StreamHandle '{self._name}' direction={dir_str}>"


class Stream[T](Interface):
    """
    Ready/Valid streaming interface.

    Default directions (Producer / Source):
    - valid: OUTPUT (Sender indicates data is valid)
    - ready: INPUT  (Receiver indicates ready for data)
    - data:  OUTPUT (Payload of type T)

    Flipped directions (Consumer / Sink):
    - valid: INPUT
    - ready: OUTPUT
    - data:  INPUT
    """
    _handle_class = StreamHandle

    valid: OUTPUT[Logic[1]]
    ready: INPUT[Logic[1]]
    data:  OUTPUT[T]

