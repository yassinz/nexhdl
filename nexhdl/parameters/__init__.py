"""
Parameter system for generic types
"""

from .proxy import ParameterProxy, clog2, is_parameter
from .resolver import ParameterResolver
from .meta import ParameterizedMeta, ParameterizedNamespace, Param, specialize_function, specialize_descriptor

__all__ = [
    'ParameterProxy',
    'clog2',
    'is_parameter',
    'ParameterResolver',
    'ParameterizedMeta',
    'ParameterizedNamespace',
    'Param',
    'specialize_function',
    'specialize_descriptor',
]
