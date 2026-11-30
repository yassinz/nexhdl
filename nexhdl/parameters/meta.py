"""
Parameterized Metaclass - For generic types
"""

from abc import ABCMeta
from typing import Any, Dict, TypeVar
import functools
import types

from .proxy import ParameterProxy
from .resolver import ParameterResolver


def specialize_descriptor(value, param_dict: dict):
    """Specialize a @staticmethod, @classmethod, or @property descriptor."""
    if isinstance(value, staticmethod):
        return staticmethod(specialize_function(value.__func__, param_dict))
    if isinstance(value, classmethod):
        return classmethod(specialize_function(value.__func__, param_dict))
    if isinstance(value, property):
        return property(
            specialize_function(value.fget, param_dict) if value.fget else None,
            specialize_function(value.fset, param_dict) if value.fset else None,
            specialize_function(value.fdel, param_dict) if value.fdel else None,
            value.__doc__,
        )
    return None


def specialize_function(func: types.FunctionType, param_dict: dict) -> types.FunctionType:
    """
    Rebind a function's free variables to concrete parameter values.

    PEP 695 `class Foo[T]` wraps the class body in an implicit generic
    scope, so methods referencing T close over T's TypeVar cell rather
    than reading it from the class namespace. To specialize Foo[32], we
    must construct a new function object whose closure cells hold the
    resolved values instead of the TypeVars.
    """
    new_globals = func.__globals__ | param_dict  # harmless fallback path
    new_closure = func.__closure__

    if func.__code__.co_freevars and func.__closure__:
        cells = list(func.__closure__)
        for i, name in enumerate(func.__code__.co_freevars):
            if name in param_dict:
                cells[i] = types.CellType(param_dict[name])
        new_closure = tuple(cells)

    new_func = types.FunctionType(
        func.__code__, new_globals, func.__name__, func.__defaults__, new_closure
    )
    new_func.__kwdefaults__ = func.__kwdefaults__
    return functools.update_wrapper(new_func, func)


class Param:
    """
    Parameter validator for PEP 695 generics.
    
    Usage:
        PositiveInt = Param[int](lambda x: x > 0, "Must be positive")
        
        class Buffer[DEPTH: PositiveInt](Module):
            ...
    """
    def __init__(self, base_type, predicate, error_msg):
        self.base_type = base_type
        self.predicate = predicate
        self.error_msg = error_msg

    def validate(self, name, value):
        if isinstance(value, ParameterProxy):
            return 

        if not isinstance(value, self.base_type):
            raise TypeError(
                f"Parameter '{name}' must be {self.base_type.__name__}, "
                f"got {type(value).__name__}"
            )

        if not self.predicate(value):
            raise ValueError(
                f"Validation failed for parameter '{name}': "
                f"{self.error_msg} (value: {value})"
            )

    @classmethod
    def __class_getitem__(cls, base_type):
        def factory(predicate, error_msg):
            return cls(base_type, predicate, error_msg)
        return factory


class ParameterizedNamespace(dict):
    """
    Custom namespace that intercepts type parameter injection.
    
    When Python processes a generic class like `class Foo[T, N](Base)`,
    it sets __type_params__ in the namespace. We intercept this and
    inject ParameterProxy objects for each parameter.
    """
    
    def __setitem__(self, key, value):
        if key == '__type_params__':
            for param in value:
                # Inject proxy for each type parameter
                name = param.__name__
                self[name] = ParameterProxy(name)
        
        super().__setitem__(key, value)


class ParameterizedMeta(ABCMeta):
    """
    Metaclass for parameterized types (Struct, Union, etc.).
    
    Handles:
    - Parameter injection via __getitem__: MyType[T, N]
    - Parameter resolution via __resolve_parameters__ protocol
    - Namespace preparation for type parameters
    """
    
    @classmethod
    def __prepare__(mcs, name, bases, **kwargs):
        return ParameterizedNamespace()
    
    def __getitem__(cls, params):
        """Parameterization: MyType[T, N]"""
        
        if not isinstance(params, tuple):
            params = (params,)
        
        if not hasattr(cls, '__type_params__'):
            raise TypeError(f"{cls.__name__} is not a parameterized type")
        
        type_params = cls.__type_params__
        
        if len(params) != len(type_params):
            raise TypeError(
                f"{cls.__name__} expects {len(type_params)} parameters, "
                f"got {len(params)}"
            )
        
        # Validate parameters against bounds
        for tp, val in zip(type_params, params):
            bound = getattr(tp, "__bound__", None)
            if isinstance(bound, Param):
                bound.validate(tp.__name__, val)
        
        # Map parameter names to values
        extended_params = {p.__name__: v for p, v in zip(type_params, params)}
        
        # Create resolved class namespace
        class_name = f'{cls.__name__}[{", ".join(str(p) for p in params)}]'
        new_namespace = {
            '__module__': cls.__module__,
            '__qualname__': class_name,
            '_generic_base': cls,
            '_type_args': params,
            **extended_params,
        }
        
        _SKIP = frozenset(('__dict__', '__weakref__', '__annotations__',
                           '_cached_type', '_hw_type', '__type_params__'))

        for key, value in cls.__dict__.items():
            if key in _SKIP or key in extended_params:
                continue
            if isinstance(value, types.FunctionType):
                new_namespace[key] = specialize_function(value, extended_params)
            elif isinstance(value, (staticmethod, classmethod, property)):
                new_namespace[key] = specialize_descriptor(value, extended_params)
            else:
                new_namespace[key] = ParameterResolver.resolve(value, extended_params)
                extended_params[key] = new_namespace[key]

        # Resolve annotations across the full MRO (subclass wins) so inherited
        # fields from generic bases are resolved in one shot.
        # Skip when any param is still abstract (TypeVar / ParameterProxy) — that
        # happens at class-definition time (e.g. class Derived[W](Base[W])) and
        # the annotations cannot be resolved yet; concrete specialization will do it.
        if all(not isinstance(v, (ParameterProxy, TypeVar))
               for v in extended_params.values()):
            merged: dict = {}
            for klass in reversed(cls.__mro__):
                merged.update(klass.__dict__.get('__annotations__', {}))
            new_namespace['__annotations__'] = ParameterResolver.resolve_annotations(
                merged, extended_params
            )

        return type(cls)(class_name, (cls,), new_namespace)
    
    def __resolve_parameters__(cls, param_dict: Dict[str, Any]):
        """Protocol method for parameter resolution."""
        if not hasattr(cls, '__annotations__'):
            return cls
        
        new_annotations = ParameterResolver.resolve_annotations(cls.__annotations__, param_dict)
        if new_annotations == cls.__annotations__:
            return cls
        
        # Create new class with resolved annotations
        new_namespace = {k: v for k, v in cls.__dict__.items()
                        if k not in ('__dict__', '__weakref__', '__annotations__', 
                                    '_cached_type', '_hw_type')}
        new_namespace['__annotations__'] = new_annotations
        
        return type(cls)(cls.__name__, cls.__bases__, new_namespace)

    def __repr__(cls):
        return cls.__name__
