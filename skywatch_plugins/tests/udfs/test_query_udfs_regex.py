"""Baseline for the plugin `Regex` query UDF's ClickHouse rendering.

The plugin Regex renders `match(<feature>, '<regex>')` with ONLY single quotes escaped
in the pattern. This is deliberately different from the std `RegexMatch` UDF, which
backtick-quotes the feature and escapes via `format_str` (backslashes doubled). These
tests pin the current plugin output so any change to the escaping asymmetry is a
visible, deliberate decision.
"""

import pytest
import udfs.query_udfs.regex  # noqa: F401 - importing registers the plugin Regex via @register
from osprey.engine.ast.sources import Sources
from osprey.engine.ast_validator.validation_context import ValidationContext
from osprey.engine.ast_validator.validator_registry import ValidatorRegistry
from osprey.engine.ast_validator.validators.imports_must_not_have_cycles import ImportsMustNotHaveCycles
from osprey.engine.ast_validator.validators.unique_stored_names import UniqueStoredNames
from osprey.engine.ast_validator.validators.validate_call_kwargs import ValidateCallKwargs
from osprey.engine.ast_validator.validators.validate_dynamic_calls_have_annotated_rvalue import (
    ValidateDynamicCallsHaveAnnotatedRValue,
)
from osprey.engine.ast_validator.validators.validate_static_types import ValidateStaticTypes
from osprey.engine.ast_validator.validators.variables_must_be_defined import VariablesMustBeDefined
from osprey.engine.query_language import parse_query_to_validated_ast
from osprey.engine.query_language.ast_clickhouse_translator import ClickhouseTranslator
from osprey.engine.query_language.udfs.registry import UDF_REGISTRY
from register_async_plugins import register_udfs
from udfs.query_udfs.regex import Regex

_QUERY_VALIDATORS = ValidatorRegistry.from_validator_classes(
    [
        UniqueStoredNames,
        ValidateStaticTypes,
        ValidateCallKwargs,
        ImportsMustNotHaveCycles,
        ValidateDynamicCallsHaveAnnotatedRValue,
        VariablesMustBeDefined,
    ]
)


def _translate(query: str) -> dict:
    rules = Sources.from_dict({'main.sml': "UserName = 'alice'\n"})
    rules_sources = ValidationContext(
        sources=rules, udf_registry=UDF_REGISTRY, validator_registry=_QUERY_VALIDATORS
    ).run()
    validated = parse_query_to_validated_ast(query, rules_sources)
    return ClickhouseTranslator(validated).transform()


def test_plugin_regex_is_registered_for_the_query_language() -> None:
    """The registration path: `register_async_plugins.register_udfs()` must keep exposing the plugin Regex."""

    assert Regex in register_udfs()


@pytest.mark.parametrize(
    ('query', 'sql'),
    [
        pytest.param("Regex(f=UserName, r='^foo$')", "match(UserName, '^foo$')", id='ordinary-pattern'),
        pytest.param('Regex(f=UserName, r="a\'b")', "match(UserName, 'a\\'b')", id='quote-in-pattern'),
        pytest.param(
            "Regex(f=UserName, r='a\\\\b')", "match(UserName, 'a\\b')", id='backslash-in-pattern'
        ),
        pytest.param(
            'Regex(f=UserName, r="a\'b\\\\d")',
            "match(UserName, 'a\\'b\\d')",
            id='quote-and-backslash-in-pattern',
        ),
    ],
)
def test_plugin_regex_clickhouse_sql(query: str, sql: str) -> None:
    assert _translate(query) == {'sql': sql, 'params': {}}
