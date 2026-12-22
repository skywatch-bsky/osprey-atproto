"""Parser tests for ``udfs/classifiers/config.py`` — the parse tier of the
two-tier validation policy.

Each test names the policy it pins: entry-rejection (whole entry inert with
a ConfigError) for structural/identity failures, versus raw carriage of
tuning values (degraded field-by-field at backend construction, later
phases). Pure core: no I/O, no files, no mocking.
"""

from udfs.classifiers.config import (
    SYSTEMONE_MAX_KINDS,
    ClassifierSpec,
    ConfigError,
    HttpClassifierSpec,
    LlmClassifierSpec,
    PooledStudentSpec,
    SequenceClassificationSpec,
    SystemOneClassifierSpec,
    parse_classifiers_yaml,
)

VALID_SEQUENCE_CLASSIFICATION = {
    'backend': 'local',
    'family': 'sequence_classification',
    'model_dir': '/osprey/models/example-hate',
    'sha256': 'a' * 64,
    'primary_label': 'hate',
    'torch_threads': 2,
    'score_timeout': 30,
    'max_in_flight': 2,
}

VALID_POOLED_STUDENT = {
    'backend': 'local',
    'family': 'pooled_student',
    'checkpoint_dir': '/osprey/models/example-spam-title/student',
    'encoder_dir': '/osprey/models/example-spam-title/encoder',
    'sha256': 'b' * 64,
    'torch_threads': 4,
}

VALID_HTTP = {
    'backend': 'http',
    'url': '',
    'api_key_env': 'OSPREY_CLASSIFIER_PII_API_KEY',
    'timeout': 10,
    'primary': 'asking',
    'kinds': {'asking': 'asking_pii', 'giving': 'giving_pii', 'off_platform': 'off_platform'},
}

VALID_SYSTEMONE = {
    'backend': 'systemone',
    'base_url': '',
    'api_key_env': 'OSPREY_TYPESAFE_API_KEY',
    'model': 'jev-latest',
    'timeout': 10,
    'state_field': 'content',
    'kinds': {'intolerance': {'instructions': 'Does this post promote hate?'}},
}

VALID_LLM = {
    'backend': 'llm',
    'base_url': '',
    'api_key_env': 'OSPREY_LLM_API_KEY',
    'model': 'mistralai/Shieldstral-1.0-3B',
    'scoring': 'exact',
    'read_timeout': 10,
    'connect_timeout': 2,
    'instruct': 'You are a safety moderator reviewing posts.',
    'kinds': {'intolerance': {'query': 'Is this promoting hate?'}},
}


def _parse_one(entry) -> 'ClassifierSpec | ConfigError':
    return parse_classifiers_yaml({'classifiers': {'under-test': entry}})['under-test']


def _assert_error(entry, fragment: str | None = None) -> ConfigError:
    result = _parse_one(entry)
    assert isinstance(result, ConfigError)
    assert result.classifier_id == 'under-test'
    assert result.reason
    if fragment is not None:
        assert fragment in result.reason
    return result


# ---------------------------------------------------------------------------
# Valid entries parse into the right spec shapes
# ---------------------------------------------------------------------------


def test_sequence_classification_parses_fully():
    spec = _parse_one(VALID_SEQUENCE_CLASSIFICATION)
    assert isinstance(spec, SequenceClassificationSpec)
    assert spec.classifier_id == 'under-test'
    assert spec.backend == 'local'
    assert spec.family == 'sequence_classification'
    assert spec.model_dir == '/osprey/models/example-hate'
    assert spec.sha256 == 'a' * 64
    assert spec.primary_label == 'hate'
    assert spec.torch_threads == 2
    assert spec.score_timeout == 30
    assert spec.max_in_flight == 2


def test_sequence_classification_tuning_fields_default_to_none():
    entry = {
        k: v
        for k, v in VALID_SEQUENCE_CLASSIFICATION.items()
        if k not in ('torch_threads', 'score_timeout', 'max_in_flight')
    }
    spec = _parse_one(entry)
    assert spec.torch_threads is None
    assert spec.score_timeout is None
    assert spec.max_in_flight is None
    assert spec.truncation_max_length is None


def test_pooled_student_parses_without_kinds():
    spec = _parse_one(VALID_POOLED_STUDENT)
    assert isinstance(spec, PooledStudentSpec)
    assert spec.checkpoint_dir == '/osprey/models/example-spam-title/student'
    assert spec.encoder_dir == '/osprey/models/example-spam-title/encoder'
    assert spec.sha256 == 'b' * 64
    assert spec.torch_threads == 4


def test_http_parses_with_explicit_primary():
    spec = _parse_one(VALID_HTTP)
    assert isinstance(spec, HttpClassifierSpec)
    assert spec.url == ''  # empty url parses fine: inert at runtime, not a parse error
    assert spec.api_key_env == 'OSPREY_CLASSIFIER_PII_API_KEY'
    assert spec.kinds['asking'] == 'asking_pii'
    assert spec.primary == 'asking'
    assert spec.timeout == 10


def test_http_primary_defaults_to_first_declared_kind():
    entry = dict(VALID_HTTP)
    entry.pop('primary')
    spec = _parse_one(entry)
    assert spec.primary == 'asking'


def test_systemone_parses_with_state_field():
    spec = _parse_one(VALID_SYSTEMONE)
    assert isinstance(spec, SystemOneClassifierSpec)
    assert spec.model == 'jev-latest'
    assert spec.state_field == 'content'
    assert spec.kinds['intolerance'] == 'Does this post promote hate?'
    assert spec.primary == 'intolerance'


def test_systemone_absent_state_field_carries_none():
    entry = dict(VALID_SYSTEMONE)
    entry.pop('state_field')
    spec = _parse_one(entry)
    assert spec.state_field is None


def test_llm_parses_with_scoring_carried():
    spec = _parse_one(VALID_LLM)
    assert isinstance(spec, LlmClassifierSpec)
    assert spec.model == 'mistralai/Shieldstral-1.0-3B'
    assert spec.instruct == 'You are a safety moderator reviewing posts.'
    assert spec.scoring == 'exact'
    assert spec.kinds['intolerance'] == 'Is this promoting hate?'
    assert spec.primary == 'intolerance'


def test_llm_absent_scoring_carries_none_construction_applies_default():
    entry = dict(VALID_LLM)
    entry.pop('scoring')
    spec = _parse_one(entry)
    assert spec.scoring is None  # raw None; backend construction applies the 'exact' default


def test_unknown_keys_are_ignored_forward_compatibility():
    entry = dict(VALID_HTTP, some_future_field={'nested': True})
    spec = _parse_one(entry)
    assert isinstance(spec, HttpClassifierSpec)


# ---------------------------------------------------------------------------
# Entry-rejection: structural/identity failures
# ---------------------------------------------------------------------------


def test_unknown_backend_rejects_entry():
    _assert_error(dict(VALID_HTTP, backend='grpc'), 'unknown backend')


def test_backend_must_be_a_string():
    _assert_error(dict(VALID_HTTP, backend=3), 'unknown backend')


def test_unknown_local_family_rejects_entry():
    _assert_error(dict(VALID_SEQUENCE_CLASSIFICATION, family='diffusion'), 'unknown family')


def test_local_requires_family():
    entry = {k: v for k, v in VALID_SEQUENCE_CLASSIFICATION.items() if k != 'family'}
    _assert_error(entry, 'unknown family')


def test_sequence_classification_requires_model_dir():
    entry = {k: v for k, v in VALID_SEQUENCE_CLASSIFICATION.items() if k != 'model_dir'}
    _assert_error(entry, 'model_dir')


def test_sequence_classification_requires_sha256():
    entry = {k: v for k, v in VALID_SEQUENCE_CLASSIFICATION.items() if k != 'sha256'}
    _assert_error(entry, 'sha256')


def test_sha256_must_be_non_empty_string():
    _assert_error(dict(VALID_SEQUENCE_CLASSIFICATION, sha256=''), 'sha256')
    _assert_error(dict(VALID_SEQUENCE_CLASSIFICATION, sha256=12345), 'sha256')


def test_sequence_classification_requires_primary_label():
    entry = {k: v for k, v in VALID_SEQUENCE_CLASSIFICATION.items() if k != 'primary_label'}
    _assert_error(entry, 'primary_label')


def test_pooled_student_requires_both_directories():
    _assert_error(
        {k: v for k, v in VALID_POOLED_STUDENT.items() if k != 'checkpoint_dir'},
        'checkpoint_dir',
    )
    _assert_error(
        {k: v for k, v in VALID_POOLED_STUDENT.items() if k != 'encoder_dir'},
        'encoder_dir',
    )


def test_http_url_must_be_a_string():
    _assert_error(dict(VALID_HTTP, url=5), 'url')


def test_http_requires_kinds():
    entry = {k: v for k, v in VALID_HTTP.items() if k != 'kinds'}
    _assert_error(entry, 'kinds')


def test_http_empty_kinds_rejects_entry():
    _assert_error(dict(VALID_HTTP, kinds={}), 'kinds')


def test_http_kinds_values_must_be_non_empty_strings():
    _assert_error(dict(VALID_HTTP, kinds={'asking': 3}), 'kinds.asking')
    _assert_error(dict(VALID_HTTP, kinds={'asking': ''}), 'kinds.asking')


def test_http_kind_names_must_be_non_empty_strings():
    _assert_error(dict(VALID_HTTP, kinds={'': 'asking_pii'}), 'kind names')


def test_http_primary_must_be_a_declared_kind():
    _assert_error(dict(VALID_HTTP, primary='nonexistent'), 'primary')


def test_http_primary_must_be_a_string():
    _assert_error(dict(VALID_HTTP, primary=7), 'primary')


def test_api_key_env_must_be_a_string():
    _assert_error(dict(VALID_HTTP, api_key_env=['nope']), 'api_key_env')


def test_systemone_requires_model():
    entry = {k: v for k, v in VALID_SYSTEMONE.items() if k != 'model'}
    _assert_error(entry, 'model')


def test_systemone_kinds_need_instructions():
    _assert_error(dict(VALID_SYSTEMONE, kinds={'intolerance': {'query': 'wrong key'}}), 'instructions')
    _assert_error(dict(VALID_SYSTEMONE, kinds={'intolerance': {'instructions': ''}}), 'instructions')
    _assert_error(dict(VALID_SYSTEMONE, kinds={'intolerance': 'plain string'}), 'instructions')


def test_systemone_state_field_empty_string_rejects():
    _assert_error(dict(VALID_SYSTEMONE, state_field=''), 'state_field')


def test_systemone_more_than_26_kinds_rejects():
    kinds = {f'kind_{i:02d}': {'instructions': f'question {i}'} for i in range(SYSTEMONE_MAX_KINDS + 1)}
    _assert_error(dict(VALID_SYSTEMONE, kinds=kinds), 'at most 26 kinds')


def test_systemone_exactly_26_kinds_parses():
    kinds = {f'kind_{i:02d}': {'instructions': f'question {i}'} for i in range(SYSTEMONE_MAX_KINDS)}
    spec = _parse_one(dict(VALID_SYSTEMONE, kinds=kinds))
    assert len(spec.kinds) == SYSTEMONE_MAX_KINDS


def test_llm_requires_model_and_instruct():
    _assert_error({k: v for k, v in VALID_LLM.items() if k != 'model'}, 'model')
    _assert_error({k: v for k, v in VALID_LLM.items() if k != 'instruct'}, 'instruct')


def test_llm_kinds_need_query():
    _assert_error(dict(VALID_LLM, kinds={'intolerance': {'instructions': 'wrong key'}}), 'query')
    _assert_error(dict(VALID_LLM, kinds={'intolerance': {'query': ''}}), 'query')


def test_llm_scoring_must_be_a_string():
    _assert_error(dict(VALID_LLM, scoring=5), 'scoring')


def test_llm_primary_must_be_declared():
    _assert_error(dict(VALID_LLM, primary='other'), 'primary')


def test_base_url_must_be_a_string():
    _assert_error(dict(VALID_SYSTEMONE, base_url=[]), 'base_url')
    _assert_error(dict(VALID_LLM, base_url=[]), 'base_url')


def test_non_mapping_entry_rejects():
    _assert_error('not-a-mapping', 'entry must be a mapping')


# ---------------------------------------------------------------------------
# Deliberate non-errors: inert posture and credential-name carriage
# ---------------------------------------------------------------------------


def test_absent_url_and_base_url_parse_as_inert_empty_strings():
    entry = {k: v for k, v in VALID_HTTP.items() if k != 'url'}
    assert _parse_one(entry).url == ''
    entry = {k: v for k, v in VALID_SYSTEMONE.items() if k != 'base_url'}
    assert _parse_one(entry).base_url == ''
    entry = {k: v for k, v in VALID_LLM.items() if k != 'base_url'}
    assert _parse_one(entry).base_url == ''


def test_empty_api_key_env_means_no_credential_not_an_error():
    spec = _parse_one(dict(VALID_HTTP, api_key_env=''))
    assert spec.api_key_env is None
    entry = {k: v for k, v in VALID_HTTP.items() if k != 'api_key_env'}
    assert _parse_one(entry).api_key_env is None


def test_tuning_values_are_carried_raw_not_validated_at_parse():
    """The field-degrading half of the policy: malformed tuning values must
    NOT reject the entry — construction degrades each field independently."""
    entry = dict(
        VALID_SEQUENCE_CLASSIFICATION,
        torch_threads='fast',
        score_timeout='whenever',
        max_in_flight=-3,
        truncation_max_length=[128],
    )
    spec = _parse_one(entry)
    assert spec.torch_threads == 'fast'
    assert spec.score_timeout == 'whenever'
    assert spec.max_in_flight == -3
    assert spec.truncation_max_length == [128]

    spec = _parse_one(dict(VALID_HTTP, timeout=None))
    assert spec.timeout is None
    spec = _parse_one(dict(VALID_LLM, read_timeout='soon', connect_timeout=object()))
    assert spec.read_timeout == 'soon'


# ---------------------------------------------------------------------------
# Document-level shape
# ---------------------------------------------------------------------------


def test_document_without_classifiers_mapping_yields_empty():
    assert parse_classifiers_yaml({}) == {}
    assert parse_classifiers_yaml({'not_classifiers': {}}) == {}
    assert parse_classifiers_yaml({'classifiers': 'nope'}) == {}


def test_non_mapping_documents_yield_empty():
    assert parse_classifiers_yaml(None) == {}
    assert parse_classifiers_yaml([]) == {}
    assert parse_classifiers_yaml('str') == {}


def test_valid_entries_and_errors_coexist_in_one_document():
    doc = {'classifiers': {'good': VALID_HTTP, 'bad': {'backend': 'wat'}}}
    parsed = parse_classifiers_yaml(doc)
    assert isinstance(parsed['good'], HttpClassifierSpec)
    assert isinstance(parsed['bad'], ConfigError)
    assert parsed['bad'].classifier_id == 'bad'


def test_non_string_entry_id_reports_config_error():
    parsed = parse_classifiers_yaml({'classifiers': {7: VALID_HTTP}})
    (result,) = parsed.values()
    assert isinstance(result, ConfigError)
    assert result.classifier_id == '7'


def test_kinds_mapping_is_read_only():
    spec = _parse_one(VALID_HTTP)
    try:
        spec.kinds['rogue'] = 'field'
    except TypeError:
        pass
    else:
        raise AssertionError('kinds mapping must be read-only (MappingProxyType)')
