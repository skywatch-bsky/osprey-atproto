from typing import Any

import pytest
from osprey.engine.ast import grammar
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
from osprey.engine.query_language.ast_comparison import ClickhouseTransformException
from osprey.engine.query_language.tests.conftest import MakeRulesSourcesFunction  # noqa: TC002  # annotation runtime-resolved (get_type_hints)

pytestmark = [
    pytest.mark.use_standard_rules_validators(),
    pytest.mark.use_validators(
        [
            UniqueStoredNames,
            ValidateStaticTypes,
            ValidateCallKwargs,
            ImportsMustNotHaveCycles,
            ValidateDynamicCallsHaveAnnotatedRValue,
            VariablesMustBeDefined,
        ]
    ),
    pytest.mark.use_osprey_stdlib(),
]


@pytest.mark.parametrize(
    ('query', 'sql'),
    [
        ("RegexMatch(item=UserName, regex='^foo$')", "match(`UserName`, '^foo$')"),
        ("DidDeclareVerdict(verdict='reject')", "has(__verdicts, 'reject')"),
        (
            "DidAddLabel(entity_type='User', label_name='spam')",
            "has(__entity_label_mutations, 'User/spam/1')",
        ),
        (
            "DidRemoveLabel(entity_type='User', label_name='spam')",
            "has(__entity_label_mutations, 'User/spam/0')",
        ),
        (
            'DidDeclareVerdict(verdict="a\'b\\\\c")',
            "has(__verdicts, 'a\\'b\\\\c')",
        ),
        (
            'RegexMatch(item=UserName, regex="a\'b\\\\d")',
            "match(`UserName`, 'a\\'b\\\\d')",
        ),
    ],
)
def test_query_udfs_compile_without_clickhouse_connection(
    make_rules_sources: MakeRulesSourcesFunction, query: str, sql: str
) -> None:
    rules = make_rules_sources([('UserName', "'alice'")])
    validated = parse_query_to_validated_ast(query, rules)
    assert ClickhouseTranslator(validated).transform() == {'sql': sql, 'params': {}}


_TRANSLATION_RULES = [
    ('UserName', "'alice'"),
    ('NumPaws', '4'),
    ('NumEars', '2'),
    ('Ratio', '1.5'),
    ('Enabled', 'True'),
    ('Tags', "['a', 'b']"),
    ('UserEmail', '"some email"'),
]


@pytest.mark.parametrize(
    ('query', 'sql', 'params'),
    [
        pytest.param(
            "UserName == 'kitten'",
            'UserName = {param_0: String}',
            {'param_0': 'kitten'},
            id='string-equals',
        ),
        pytest.param(
            "UserName != 'bunny'",
            'UserName != {param_0: String}',
            {'param_0': 'bunny'},
            id='string-not-equals',
        ),
        pytest.param('NumPaws == 4', 'NumPaws = {param_0: Int64}', {'param_0': 4}, id='int-equals'),
        pytest.param(
            'NumPaws == -1', 'NumPaws = {param_0: Int64}', {'param_0': -1}, id='negated-int-equals'
        ),
        pytest.param(
            'Ratio >= 1.5',
            'Ratio >= {param_0: Float64}',
            {'param_0': 1.5},
            id='float-greater-than-equals',
        ),
        pytest.param(
            '-10.0 > Ratio',
            'Ratio > {param_0: Float64}',
            {'param_0': -10.0},
            id='reversed-negated-float-greater-than',
        ),
        pytest.param(
            'Enabled == True', 'Enabled = {param_0: Int64}', {'param_0': 1}, id='boolean-casts-to-int64'
        ),
        pytest.param('NumPaws == None', 'NumPaws IS NULL', {}, id='null-equals'),
        pytest.param('NumPaws != None', 'NumPaws IS NOT NULL', {}, id='null-not-equals'),
        pytest.param('NumPaws == NumEars', 'NumPaws = NumEars', {}, id='feature-equals-feature'),
        pytest.param('NumPaws != NumEars', 'NumPaws != NumEars', {}, id='feature-not-equals-feature'),
        pytest.param(
            "'gmail' in UserEmail",
            'LOWER(UserEmail) LIKE LOWER({param_0: String})',
            {'param_0': '%gmail%'},
            id='string-in-feature',
        ),
        pytest.param(
            "'spam' in Tags",
            'has(Tags, {param_0: String})',
            {'param_0': 'spam'},
            id='string-in-array-feature',
        ),
        pytest.param(
            'NumPaws in [1, 2, 3]', 'NumPaws IN {param_0}', {'param_0': [1, 2, 3]}, id='feature-in-list'
        ),
        pytest.param(
            'NumPaws in [-1, -2]',
            'NumPaws IN {param_0}',
            {'param_0': [-1, -2]},
            id='unary-values-inside-list',
        ),
        pytest.param(
            "Tags in [['a'], ['b']]",
            'Tags IN {param_0}',
            {'param_0': [['a'], ['b']]},
            id='nested-list-values',
        ),
        pytest.param(
            'NumPaws not in [1]',
            'NOT (NumPaws IN {param_0})',
            {'param_0': [1]},
            id='feature-not-in-list',
        ),
        pytest.param(
            "not UserName == 'kitten'",
            'NOT (UserName = {param_0: String})',
            {'param_0': 'kitten'},
            id='unary-not-comparison',
        ),
        pytest.param(
            "(UserName == 'a' or NumPaws == 4) and not Ratio >= 9.5",
            '((UserName = {param_0: String} OR NumPaws = {param_1: Int64}) AND NOT (Ratio >= {param_2: Float64}))',
            {'param_0': 'a', 'param_1': 4, 'param_2': 9.5},
            id='nested-boolean-operations',
        ),
    ],
)
def test_clickhouse_comparison_translation(
    make_rules_sources: MakeRulesSourcesFunction, query: str, sql: str, params: dict[str, Any]
) -> None:
    rules = make_rules_sources(_TRANSLATION_RULES)
    validated = parse_query_to_validated_ast(query, rules)
    assert ClickhouseTranslator(validated).transform() == {'sql': sql, 'params': params}


@pytest.mark.parametrize(
    ('query', 'message', 'node_type'),
    [
        pytest.param(
            'NumPaws < NumEars',
            'When comparing two features, only the `==` and `!=` operators are supported',
            grammar.LessThan,
            id='ordering-between-two-features',
        ),
        pytest.param(
            'UserName in UserEmail',
            'When comparing two features, only the `==` and `!=` operators are supported',
            grammar.In,
            id='in-between-two-features',
        ),
    ],
)
def test_clickhouse_comparison_translation_rejects_invalid_input(
    make_rules_sources: MakeRulesSourcesFunction,
    query: str,
    message: str,
    node_type: type[grammar.ASTNode],
) -> None:
    rules = make_rules_sources(_TRANSLATION_RULES)
    validated = parse_query_to_validated_ast(query, rules)
    with pytest.raises(ClickhouseTransformException, match=message) as excinfo:
        ClickhouseTranslator(validated).transform()
    assert isinstance(excinfo.value.node, node_type)
