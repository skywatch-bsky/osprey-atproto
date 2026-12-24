from collections.abc import Callable  # noqa: TC003  # annotation runtime-resolved (get_type_hints)
from typing import Any

import pytest
from osprey.engine.ast_validator.validators.validate_call_kwargs import ValidateCallKwargs
from osprey.engine.conftest import ExecuteFunction  # noqa: TC002  # annotation runtime-resolved (get_type_hints)
from osprey.engine.stdlib.udfs.get_action_name import GetActionName
from osprey.engine.udf.registry import UDFRegistry

pytestmark: list[Callable[[Any], Any]] = [
    pytest.mark.use_validators([ValidateCallKwargs]),
    pytest.mark.use_udf_registry(UDFRegistry.with_udfs(GetActionName)),
]


def test_execute(execute: ExecuteFunction) -> None:
    data = execute('ActionName = GetActionName()', data={})

    assert data == {'ActionName': 'test'}
