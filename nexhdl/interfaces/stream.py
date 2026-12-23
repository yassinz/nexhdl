"""
Stream Interface (Ready/Valid Protocol)
"""

from typing import Any
from ..core.ports import INPUT, OUTPUT
from ..types.logic import Logic
from ..types.base import NexValue
from .base import Interface, InterfaceHandle


def _as_bits(x):
    """View any NexValue as a flat Logic so it can be compared (stable-data checks)."""
    from circt.ir import IntegerType
    from circt.dialects import hw
    if isinstance(x, Logic):
        return x
    return Logic(hw.bitcast(IntegerType.get_signless(hw.get_bitwidth(x.value.type)), x.value))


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

    # ---- formal protocol checks (use inside a clock/reset context) ----------------------

    def _stable_until_ready(self):
        """valid & ~ready  |=>  valid & data unchanged: a producer may not withdraw or change an offer."""
        from ..formal import Past
        data = _as_bits(self.data)
        return (self.valid & ~self.ready).then(self.valid & (data == Past(data)))

    def assume_protocol(self, label: str = None):
        """Constrain the upstream of this stream *source* to obey valid/ready (an environment Assume)."""
        from ..formal import Assume
        if not self._is_data_source:
            raise TypeError(f"assume_protocol() constrains what this module receives; "
                            f"{self!r} is a sink. Use assert_protocol() to check what it sends.")
        Assume(self._stable_until_ready(), label or f"{self._name}_protocol")

    def assert_protocol(self, label: str = None):
        """Check that this module obeys valid/ready on this stream *sink* (what it sends)."""
        from ..formal import Assert
        if self._is_data_source:
            raise TypeError(f"assert_protocol() checks what this module sends; "
                            f"{self!r} is a source. Use assume_protocol() to constrain its upstream.")
        Assert(self._stable_until_ready(), label or f"{self._name}_protocol")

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
