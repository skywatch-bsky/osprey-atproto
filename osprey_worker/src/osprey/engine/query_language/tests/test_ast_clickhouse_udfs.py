import pytest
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
from osprey.engine.query_language.tests.conftest import MakeRulesSourcesFunction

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
