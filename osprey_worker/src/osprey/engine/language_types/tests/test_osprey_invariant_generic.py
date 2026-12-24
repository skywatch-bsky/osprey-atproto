from collections.abc import (
    Mapping,  # noqa: TC003  # annotation runtime-resolved (get_type_hints)
    Sequence,  # noqa: TC003  # annotation runtime-resolved (get_type_hints)
)
from typing import Any, TypeVar

import pytest
from osprey.engine.language_types.osprey_invariant_generic import OspreyInvariantGeneric


@pytest.mark.parametrize(
    'args, kwargs',
    (
        ((), {'bound': object}),
        ((int, float), {}),
        ((), {'covariant': True}),
        ((), {'contravariant': True}),
    ),
)
def test_type_var_must_be_unbounded_invariant(args: Sequence[Any], kwargs: Mapping[str, Any]) -> None:
    # noinspection PyTypeHints
    t = TypeVar('t', *args, **kwargs)  # type: ignore
    with pytest.raises(TypeError):
        _ = OspreyInvariantGeneric[t]  # type: ignore


def test_must_have_one_parameter() -> None:
    a = TypeVar('a')
    b = TypeVar('b')
    with pytest.raises(TypeError):
        _ = OspreyInvariantGeneric[a, b]  # type: ignore
