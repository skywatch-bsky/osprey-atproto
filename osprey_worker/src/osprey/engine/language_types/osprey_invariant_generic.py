from typing import Any, Generic, TypeVar

_T = TypeVar('_T')


class OspreyInvariantGeneric(Generic[_T]):  # noqa: UP046  # engine generic introspection (registry) relies on typing.Generic
    """A special Generic that is allowed within Osprey Rules.

    This generic has a single inner type and that type is invariant, meaning it has to be exactly the same on two
    variants of this class in order for those two variants to be compatible, or one of the two variants has to have
    Any as its inner type.
    """

    def __class_getitem__(cls, args: type | tuple[type, ...]) -> type:
        generic_alias: Any = super().__class_getitem__(args)
        params: tuple[Any, ...] = generic_alias.__parameters__
        if len(params) > 0:
            if len(params) != 1:
                raise TypeError(f'Expected one or zero parameters, got ({params})')
            typevar = params[0]
            if typevar.__bound__ is not None:
                raise TypeError('Cannot provide bound for parameter to OspreyInvariantGeneric')
            if typevar.__constraints__ != ():
                raise TypeError('Cannot provide constraints for parameter to OspreyInvariantGeneric')
            if typevar.__covariant__ is not False:
                raise TypeError(
                    'Parameter to OspreyInvariantGeneric must be invariant, cannot be covariant'
                )
            if typevar.__contravariant__ is not False:
                raise TypeError(
                    'Parameter to OspreyInvariantGeneric must be invariant, cannot be contravariant'
                )
        return generic_alias
