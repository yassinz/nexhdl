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


def _is_concrete_params(param_dict: dict) -> bool:
    """Return True when all parameter values are concrete (not proxies or TypeVars)."""
    return all(not isinstance(v, (ParameterProxy, TypeVar)) for v in param_dict.values())


def _cache_key(params: tuple):
    """Build a hashable specialization cache key, or None if unhashable."""
    try:
        key = tuple((type(p), p) for p in params)
        hash(key)
        return key
    except TypeError:
        return None


def normalize_and_validate_params(cls, params, *, kind: str = "Type") -> tuple[tuple, dict]:
    """Normalize indexing params to a tuple, validate arity/bounds, and return (params, param_dict)."""
    if not isinstance(params, tuple):
        params = (params,)

    type_params = getattr(cls, '__type_params__', ())
    if not type_params:
        raise TypeError(f"{kind} '{cls.__name__}' is not parameterized.")

    if len(params) != len(type_params):
        raise TypeError(
            f"{kind} '{cls.__name__}' expects {len(type_params)} type parameters, "
            f"but got {len(params)}."
        )

    for tp, val in zip(type_params, params):
        bound = getattr(tp, "__bound__", None)
        if isinstance(bound, Param):
            bound.validate(tp.__name__, val)

    param_dict = {p.__name__: v for p, v in zip(type_params, params)}
    return params, param_dict


def specialize_class_namespace(
    cls,
    param_dict: dict,
    *,
    skip: frozenset = frozenset(),
    skip_dunders: bool = False,
    base_namespace: dict | None = None,
) -> tuple[dict, dict]:
    """
    Build a specialized class namespace by rebinding methods/descriptors
    and resolving class attributes against concrete parameter values.
    Returns (new_namespace, extended_params).
    """
    extended_params = param_dict.copy()
    new_namespace = (base_namespace.copy() if base_namespace else {}) | extended_params

    for key, value in cls.__dict__.items():
        if key in param_dict or key in skip:
            continue
        if skip_dunders and key.startswith('__'):
            continue
        if isinstance(value, types.FunctionType):
            new_namespace[key] = specialize_function(value, extended_params)
        elif isinstance(value, (staticmethod, classmethod, property)):
            new_namespace[key] = specialize_descriptor(value, extended_params)
        else:
            new_namespace[key] = ParameterResolver.resolve(value, extended_params)
            extended_params[key] = new_namespace[key]

    return new_namespace, extended_params


def get_cached_specialization(cls, params: tuple, param_dict: dict):
    """Look up a memoized concrete specialization on cls."""
    if not _is_concrete_params(param_dict):
        return None
    cache = cls.__dict__.get('_specialization_cache')
    if not cache:
        return None
    key = _cache_key(params)
    return cache.get(key) if key is not None else None


def cache_specialization(cls, params: tuple, param_dict: dict, specialized_cls):
    """Store a concrete specialization in cls's own cache and return it."""
    if not _is_concrete_params(param_dict):
        return specialized_cls
    key = _cache_key(params)
    if key is None:
        return specialized_cls
    cache = cls.__dict__.get('_specialization_cache')
    if cache is None:
        cache = {}
        cls._specialization_cache = cache
    cache[key] = specialized_cls
    return specialized_cls


class ParameterizedMeta(ABCMeta):
    """
    Metaclass for parameterized types (Struct, Union, etc.).
    
    Handles:
    - Parameter injection via __getitem__: MyType[T, N]
    - Parameter resolution via __resolve_parameters__ protocol
    - Namespace preparation for type parameters
    """
    
    _SPECIALIZATION_SKIP = frozenset((
        '__dict__', '__weakref__', '__annotations__',
        '_cached_type', '_hw_type', '__type_params__', '_specialization_cache',
    ))

    @classmethod
    def __prepare__(mcs, name, bases, **kwargs):
        return ParameterizedNamespace()
    
    def __getitem__(cls, params):
        """Parameterization: MyType[T, N]"""
        params, param_dict = normalize_and_validate_params(cls, params, kind="Type")

        cached = get_cached_specialization(cls, params, param_dict)
        if cached is not None:
            return cached
        
        class_name = f'{cls.__name__}[{", ".join(str(p) for p in params)}]'
        base_namespace = {
            '__module__': cls.__module__,
            '__qualname__': class_name,
            '_generic_base': cls,
            '_type_args': params,
        }
        new_namespace, extended_params = specialize_class_namespace(
            cls,
            param_dict,
            skip=cls._SPECIALIZATION_SKIP,
            base_namespace=base_namespace,
        )

        # Resolve annotations across the full MRO (subclass wins) so inherited
        # fields from generic bases are resolved in one shot.
        # Skip when any param is still abstract (TypeVar / ParameterProxy) — that
        # happens at class-definition time (e.g. class Derived[W](Base[W])) and
        # the annotations cannot be resolved yet; concrete specialization will do it.
        if _is_concrete_params(extended_params):
            merged: dict = {}
            for klass in reversed(cls.__mro__):
                merged.update(klass.__dict__.get('__annotations__', {}))
            new_namespace['__annotations__'] = ParameterResolver.resolve_annotations(
                merged, extended_params
            )

        specialized = type(cls)(class_name, (cls,), new_namespace)
        return cache_specialization(cls, params, param_dict, specialized)
    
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
