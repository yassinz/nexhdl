"""
Stream Interface (Ready/Valid Protocol)
"""

from typing import Any
from ..core.ports import INPUT, OUTPUT
from ..types.logic import Logic
from ..types.base import NexValue
from .base import Interface, InterfaceHandle


class StreamHandle(InterfaceHandle):
    """
    Handle for Stream interfaces in module build(), on submodule instances,
    and on channels.

    Data source (reads valid/data, drives ready):
      - INPUT[Stream[T]] on IO (inside module build)
      - OUTPUT[Stream[T]] on a submodule InstanceHandle
      - channel.out / channel.source

    Data sink (drives valid/data, reads ready):
      - OUTPUT[Stream[T]] on IO (inside module build)
      - INPUT[Stream[T]] on a submodule InstanceHandle
      - channel.inp / channel.sink
    """

    @property
    def _is_data_source(self) -> bool:
        """
        True when valid/data are received (readable) and ready is driven by this handle.
        """
        return not self._leaves["valid"].is_driver

    @property
    def fire(self) -> Logic:
        return self.valid & self.ready

    def push(self, data: Any, enable: Any = None):
        """Drive data onto the stream (sink/producer-port side)."""
        if self._is_data_source:
            raise TypeError(
                f"Cannot call push() on stream source {self!r}: "
                f"valid/data are read-only on this side."
            )
        valid_val = (
            Logic[1](1)
            if enable is None
            else (Logic[1](enable) if isinstance(enable, int) else enable)
        )
        self.valid = valid_val
        self.data = data

    def pop(self, enable: Any = None) -> NexValue:
        """Assert ready to accept data (source/consumer-port side). Returns data."""
        if not self._is_data_source:
            raise TypeError(
                f"Cannot call pop() on stream sink {self!r}: "
                f"ready is read-only on this side."
            )
        ready_val = (
            Logic[1](1)
            if enable is None
            else (Logic[1](enable) if isinstance(enable, int) else enable)
        )
        self.ready = ready_val
        return self.data

    def connect(self, other: "StreamHandle"):
        """
        Connect self (stream source) to other (stream sink).
        """
        if not isinstance(other, StreamHandle):
            return super().connect(other)

        if not self._is_data_source or other._is_data_source:
            raise TypeError(
                f"Cannot connect {self!r} >> {other!r}: "
                f"left side must be a stream source and right side must be a stream sink."
            )

        super().connect(other)

    def __rshift__(self, other: "StreamHandle"):
        self.connect(other)
        return other

    def __repr__(self):
        role = "source" if self._is_data_source else "sink"
        return f"<StreamHandle '{self._name}' {role}>"


class Stream[T](Interface):
    """
    Ready/Valid streaming interface.

    Producer (OUTPUT[Stream[T]]):
      valid: OUTPUT  data: OUTPUT  ready: INPUT

    Consumer (INPUT[Stream[T]]):
      valid: INPUT   data: INPUT   ready: OUTPUT
    """

    _handle_class = StreamHandle

    valid: OUTPUT[Logic[1]]
    ready: INPUT[Logic[1]]
    data: OUTPUT[T]
