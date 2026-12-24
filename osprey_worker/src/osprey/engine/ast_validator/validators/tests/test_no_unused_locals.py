import pytest
from osprey.engine.ast_validator.validators.no_unused_locals import NoUnusedLocals
from osprey.engine.conftest import (
    CheckFailureFunction,  # noqa: TC002  # annotation runtime-resolved (get_type_hints)
    RunValidationFunction,  # noqa: TC002  # annotation runtime-resolved (get_type_hints)
)

pytestmark = pytest.mark.use_validators([NoUnusedLocals])


def test_no_unused_locals_succeeds_if_locals_are_used(run_validation: RunValidationFunction) -> None:
    run_validation(
        """
        _Foo = 1
        _Bar = 2
        Baz = _Foo + _Bar
        """
    )


def test_ignores_undefined_locals(run_validation: RunValidationFunction) -> None:
    run_validation(
        """
        Baz = _Foo + _Bar
        """
    )


def test_multiple_defined_locals(run_validation: RunValidationFunction) -> None:
    run_validation(
        """
        _Foo = 1
        _Foo = 2
        Foo = _Foo
        """
    )


def test_multiple_defined_interspersed_store_and_load(run_validation: RunValidationFunction) -> None:
    run_validation(
        """
        _Foo = 1
        Foo = _Foo
        _Foo = 2
        """
    )


def test_no_unused_locals(
    run_validation: RunValidationFunction, check_failure: CheckFailureFunction
) -> None:
    with check_failure():
        run_validation(
            """
            _Foo = 1
            _Bar = 2
            _Baz = 3
            Baz = _Baz
            """
        )
