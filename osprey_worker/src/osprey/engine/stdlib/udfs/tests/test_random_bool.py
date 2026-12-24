from collections.abc import Callable  # noqa: TC003  # annotation runtime-resolved (get_type_hints)
from typing import Any

import pytest
from osprey.engine.ast_validator.validators.unique_stored_names import UniqueStoredNames
from osprey.engine.ast_validator.validators.validate_call_kwargs import ValidateCallKwargs
from osprey.engine.conftest import (  # noqa: TC002  # annotation runtime-resolved (get_type_hints)
    CheckFailureFunction,
    ExecuteFunction,  # annotation runtime-resolved (get_type_hints)
    RunValidationFunction,
)
from osprey.engine.stdlib.udfs.random_bool import RandomBool
from osprey.engine.udf.registry import UDFRegistry

pytestmark: list[Callable[[Any], Any]] = [
    pytest.mark.use_validators([ValidateCallKwargs, UniqueStoredNames]),
    pytest.mark.use_udf_registry(UDFRegistry.with_udfs(RandomBool)),
]


def test_random_bool(execute: ExecuteFunction) -> None:
    """These assertions rely on random outcomes with very low failure probabilities.

    A failure can be a flake."""
    assert execute('r = RandomBool(percentage=0.00000000000001)') == {'r': False}
    assert execute('r = RandomBool(percentage=0.99999999999999)') == {'r': True}


def test_random_bool_validation(
    run_validation: RunValidationFunction, check_failure: CheckFailureFunction
) -> None:
    with check_failure():
        run_validation('r = RandomBool(percentage=1.1)')


def test_random_bool_validation_1(
    run_validation: RunValidationFunction, check_failure: CheckFailureFunction
) -> None:
    with check_failure():
        run_validation('r = RandomBool(percentage=1.0)')


def test_random_bool_validation_0(
    run_validation: RunValidationFunction, check_failure: CheckFailureFunction
) -> None:
    with check_failure():
        run_validation('r = RandomBool(percentage=0.0)')
