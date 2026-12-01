from typing import Optional, Union

from osprey.engine.udf.arguments import ArgumentsBase, ConstExpr

StrConstExpr = ConstExpr[str]  # This being inside the below function is causing mypy to crash


def test_arguments_items() -> None:
    class Arguments(ArgumentsBase):
        foo: str
        bar: StrConstExpr

    items = Arguments.items()

    assert list(items) == ['foo', 'bar']
    assert items['foo'] is str
    assert items['bar'] is StrConstExpr


def test_arguments_can_be_none() -> None:
    class Arguments(ArgumentsBase):
        optional: Optional[str]
        union: Union[str, int, None]
        none: None
        obj: object
        string: str
        integer: int

    assert Arguments.kwarg_can_be_none('optional')
    assert Arguments.kwarg_can_be_none('union')
    assert Arguments.kwarg_can_be_none('none')
    assert Arguments.kwarg_can_be_none('obj')
    assert not Arguments.kwarg_can_be_none('string')
    assert not Arguments.kwarg_can_be_none('integer')


def test_ac8_1_arguments_base_items_uses_lru_cache_maxsize_128() -> None:
    """Verifies that ArgumentsBase.items() uses lru_cache(maxsize=128).

    This test confirms that the lru_cache on ArgumentsBase.items() has a maxsize of 128,
    which allows each subclass to have its own cached result instead of cache thrashing
    with maxsize=1.
    """
    cache_info = ArgumentsBase.items.cache_info()
    assert cache_info.maxsize == 128, f'Expected lru_cache maxsize=128 but got {cache_info.maxsize}'
