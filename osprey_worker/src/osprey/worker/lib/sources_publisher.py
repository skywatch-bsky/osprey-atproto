import logging

from osprey.engine.ast.sources import Sources  # noqa: TC002  # annotation runtime-resolved (get_type_hints)
from osprey.engine.ast_validator import validate_sources
from osprey.engine.ast_validator.validation_context import (
    ValidationFailed,
)
from osprey.engine.ast_validator.validator_registry import ValidatorRegistry
from osprey.engine.executor.execution_graph import compile_execution_graph
from osprey.worker.lib.sources_config import get_config_registry

logging.getLogger('ddtrace').setLevel(logging.CRITICAL)


class PushUnsupportedError(NotImplementedError):
    """Raised when a non-dry-run push is requested.

    The fork deploys rules from a path on disk; the CLI only supports
    validation.
    """


def validate_and_push(
    sources: Sources,
    dry_run: bool = False,
    suppress_warnings: bool = False,
    quiet: bool = False,
) -> bool:
    """Validate osprey rules. Pushing to a remote source is unsupported.

    Returns False if rules failed validation, True otherwise.
    """
    if not dry_run:
        raise PushUnsupportedError(
            'pushing rules to etcd is no longer supported; use --dry-run to validate rules from a local path'
        )

    # bootstrap validators before instance_with_additional_validators copies the validator registry
    from osprey.async_worker.adaptor.plugin_manager import (
        bootstrap_async_ast_validators,
        bootstrap_async_udfs,
    )

    bootstrap_async_ast_validators()
    udf_registry, _ = bootstrap_async_udfs()

    lib_validator_registry = ValidatorRegistry.instance_with_additional_validators(
        get_config_registry().get_validator()
    )

    try:
        validated_sources = validate_sources(
            sources=sources, udf_registry=udf_registry, validator_registry=lib_validator_registry
        )
    except ValidationFailed as e:
        print(e.rendered())
        return False
    else:
        if validated_sources.warnings and not suppress_warnings:
            print(ValidationFailed([], validated_sources.warnings).rendered())

    compile_execution_graph(validated_sources)

    if not quiet:
        print('OK! Rules validated.')

    return True
