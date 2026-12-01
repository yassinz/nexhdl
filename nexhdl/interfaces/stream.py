"""
Stream Interface (Ready/Valid Protocol)
"""

from typing import Any
from ..core.ports import INPUT, OUTPUT
from ..types.logic import Logic
from ..types.base import NexValue
from .base import Interface, InterfacePort, InterfaceHandle, InterfaceRole


class StreamHandle(InterfaceHandle):
    """
    Handle for Stream interfaces in module build().

    From the module's perspective:
    - OUTPUT[Stream[T]]: this module is the producer  → drives valid/data, reads ready
    - INPUT[Stream[T]]:  this module is the consumer  → reads valid/data, drives ready

    From a submodule instance's perspective it is the opposite:
    - OUTPUT[Stream[T]] on the submodule → the parent reads valid/data, drives ready
    - INPUT[Stream[T]]  on the submodule → the parent drives valid/data, reads ready
    """

    @property
    def _is_data_source(self) -> bool:
        """
        True when valid/data are *readable* on this handle (i.e. we can read
        them to wire them somewhere else).

        Inside build() with an IO object:
          - INPUT[Stream]  → flipped → valid/data are input ports  → readable ✓
          - OUTPUT[Stream] → not flipped → valid/data are output ports → writable only

        For a submodule InstanceHandle the roles flip again:
          - OUTPUT[Stream] on submodule → parent reads its valid/data → readable ✓
          - INPUT[Stream]  on submodule → parent drives its valid/data → writable only
        """
        from ..core.instance import InstanceHandle
        from ..interfaces.channel import _WireProxy
        if isinstance(self._io, (InstanceHandle, _WireProxy)):
            return self._spec.is_output   # submodule/channel output → readable
        return self._spec.is_input        # own INPUT port   → data flows in, readable

    @property
    def fire(self) -> Logic:
        return self.valid & self.ready

    def push(self, data: Any, enable: Any = None):
        """Drive data onto the stream (producer side)."""
        valid_val = Logic[1](1) if enable is None else (
            Logic[1](enable) if isinstance(enable, int) else enable
        )
        self.valid = valid_val
        self.data = data

    def pop(self, enable: Any = None) -> NexValue:
        """Assert ready to accept data (consumer side). Returns data."""
        ready_val = Logic[1](1) if enable is None else (
            Logic[1](enable) if isinstance(enable, int) else enable
        )
        self.ready = ready_val
        return self.data

    def connect(self, other: 'StreamHandle'):
        """
        Connect self (source) to other (sink).
        self must be a data source; other must be a data sink.
        """
        if not isinstance(other, StreamHandle):
            return super().connect(other)

        if not self._is_data_source or other._is_data_source:
            raise TypeError(
                f"Cannot connect {self!r} >> {other!r}: "
                f"left side must be a stream source and right side must be a stream sink."
            )

        other.valid = self.valid
        other.data  = self.data
        self.ready  = other.ready

    def __rshift__(self, other: 'StreamHandle'):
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
    data:  OUTPUT[T]
