import typing
from collections.abc import Sequence  # noqa: TC003  # annotation runtime-resolved (get_type_hints)
from dataclasses import dataclass
from typing import Any, List, TypeVar  # noqa: UP035  # List pinned by normalization canonical

from osprey.engine.language_types.osprey_invariant_generic import OspreyInvariantGeneric
from osprey.engine.language_types.post_execution_convertible import PostExecutionConvertible
from osprey.engine.utils.types import add_slots
from result import Err, Ok, Result
from typing_inspect import (
    get_args,
    get_parameters,
    is_callable_type,
    is_classvar,
    is_generic_type,
    is_tuple_type,
    is_union_type,
)

from .arguments import ConstExpr
from .type_helpers import (
    UnsupportedTypeError,
    get_normalized_origin,
    get_single_inner_type,
    to_display_str,
)


@add_slots
@dataclass
class CompatibleTypeInfo:
    unwrapped_to_type: type | None
    """If non-None, the given type had to be unwrapped (to this type) in order to be considered compatible."""


def is_compatible_type(
    type_t: type, accepted_by_t: type, allow_unwrap: bool = True
) -> Result[CompatibleTypeInfo | None, UnsupportedTypeError]:
    """Determines whether the given `type_t` is compatible with `accepted_by_t`.

    This assumes that the given type relationship is *covariant*, aka type_t is allowed to be a subtype of
    accepted_by_t. For more on different types of variance see:
        https://mypy.readthedocs.io/en/stable/generics.html#variance-of-generic-types

    This will normally return a Result with an optional CompatibleTypeInfo in the Ok value. If that info is None,
    then the types aren't compatible. Otherwise, if the info is non-None, then the types *are* compatible. In this
    case, there's additional information (such as whether we needed to unwrap the type to make it compatible) on the
    object. However, if either of the types is not supported by our limited type system, this will return an Err with
    an UnsupportedTypeError.
    """
    try:
        if _is_compatible_type(type_t, accepted_by_t):
            return Ok(CompatibleTypeInfo(unwrapped_to_type=None))

        if allow_unwrap:
            unwrapped_type_t = PostExecutionConvertible.maybe_post_execution_type(type_t)
            if unwrapped_type_t is not None and _is_compatible_type(unwrapped_type_t, accepted_by_t):
                return Ok(CompatibleTypeInfo(unwrapped_to_type=unwrapped_type_t))

        return Ok(None)
    except UnsupportedTypeError as e:
        return Err(e)


def _is_compatible_type(type_t: type, accepted_by_t: type) -> bool:
    if type_t is Any or accepted_by_t is Any:
        return True

    if get_normalized_origin(type_t) == ConstExpr:
        type_t = get_single_inner_type(type_t)
    if get_normalized_origin(accepted_by_t) == ConstExpr:
        accepted_by_t = get_single_inner_type(accepted_by_t)

    if _is_single_arg_invariant_generic(type_t) or _is_single_arg_invariant_generic(accepted_by_t):
        if get_normalized_origin(type_t) != get_normalized_origin(accepted_by_t):
            return False

        if len(get_parameters(type_t)) != 0:
            raise UnsupportedTypeError(
                message='generics must be specified',
                hint=f'got {to_display_str(type_t)}, which has a type variable in it',
            )
        if len(get_parameters(accepted_by_t)) != 0:
            raise UnsupportedTypeError(
                message='generics must be specified',
                hint=f'got {to_display_str(accepted_by_t)}, which has a type variable in it',
            )

        type_t_item = get_single_inner_type(type_t)
        accepted_by_t_item = get_single_inner_type(accepted_by_t)
        return _is_compatible_type(type_t_item, accepted_by_t_item)

    type_t_candidates = _get_type_candidates(type_t)
    accepted_by_t_candidates = _get_type_candidates(accepted_by_t)

    return all(
        _is_acceptable_candidate(candidate_t, accepted_by_t_candidates)
        for candidate_t in type_t_candidates
    )


_typevar_type: type = TypeVar


def _is_parameterized_generic(t: type) -> bool:
    if not is_generic_type(t):
        return False

    t = get_normalized_origin(t) or t

    if isinstance(t, typing._SpecialGenericAlias):  # type: ignore
        return t._nparams > 0

    return len(get_parameters(t)) > 0


def _is_simple_type(t: type) -> bool:
    return (
        not _is_parameterized_generic(t)
        and not is_union_type(t)
        and not is_tuple_type(t)
        and not is_classvar(t)
        and not is_callable_type(t)
    )


def _is_single_arg_invariant_generic(t: type) -> bool:
    origin = get_normalized_origin(t)
    return origin == List or (isinstance(origin, type) and issubclass(origin, OspreyInvariantGeneric))  # noqa: UP006  # normalization canonical is typing.List


def _get_type_candidates(type_t: type) -> Sequence[type]:
    if _is_simple_type(type_t):
        return [_coerce_none_type(type_t)]

    elif is_union_type(type_t):
        type_t_candidates = []
        for arg in get_args(type_t):
            if get_normalized_origin(arg) == ConstExpr:
                arg = get_single_inner_type(arg)
            if not _is_simple_type(arg):
                raise UnsupportedTypeError(
                    f'cannot get type candidates for {to_display_str(type_t)},'
                    f' arg {to_display_str(arg)} is not a simple type'
                )

            type_t_candidates.append(_coerce_none_type(arg))
        return type_t_candidates

    else:
        raise UnsupportedTypeError(
            f'cannot get type candidates for {to_display_str(type_t)}, is an unknown generic'
        )


def _coerce_none_type(type_t: type) -> type:
    if type_t is None:
        type_t = type(type_t)

    return type_t


def _is_acceptable_candidate(candidate_t: type, accepted_by_t_candidates: Sequence[type]) -> bool:
    return any(
        (
            (candidate_t is Any or accepted_t is Any)
            or (
                (issubclass(candidate_t, accepted_t) and not (accepted_t is int and candidate_t is bool))
                or (accepted_t is float and candidate_t is int)
            )
        )
        for accepted_t in accepted_by_t_candidates
    )
