"""UDF-level suite for the generic ``ClassifierScore`` UDF (Phase 4).

Covers what the backend suites alone cannot: guard order at the UDF
boundary, primary-vs-explicit kind dispatch through REAL registry parsing,
fail-open on backend surprises, caller-cancellation propagation, exactly
once ``osprey_classifier_*`` publication owned by the UDF, bounded
``kind`` labels, secret-free logging, the backend factory contract, and an
engine-validated SML scenario.

I/O discipline: the registry is pointed at a tmp ``classifiers.yaml`` (or a
nonexistent path), backends are fakes injected at the
``udfs.classifier_score.get_backend`` module seam, and no live network or
torch import ever happens. The factory tests build real backend instances
from parsed specs — safe because construction performs no I/O beyond
cheap CONFIG reads and the local families' stat-only presence guard.
"""

import asyncio
import logging
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import udfs.classifier_score as classifier_score_mod
import udfs.classifiers.backends as backends_mod
import udfs.classifiers.registry as registry
import yaml
from prometheus_client import REGISTRY
from udfs.classifier_score import ClassifierScore, ClassifierScoreArguments
from udfs.classifiers.backends.http import HttpBackend
from udfs.classifiers.backends.llm import LlmBackend
from udfs.classifiers.backends.local import (
    LocalScoreResult,
    PooledStudentBackend,
    SequenceClassificationBackend,
)
from udfs.classifiers.backends.systemone import SystemOneBackend
from udfs.classifiers.config import (
    HttpClassifierSpec,
    LlmClassifierSpec,
    PooledStudentSpec,
    SequenceClassificationSpec,
    SystemOneClassifierSpec,
)

REPO_ROOT = Path(__file__).resolve().parents[4]
EXAMPLE_RULES_DIR = REPO_ROOT / 'example_rules'

# Legacy UDF names whose presence in example_rules means the phase 5 rule
# migration has not landed yet (the skip guard below).
_LEGACY_SCORER_UDFS = (
    'SkywatchHateScore',
    'SkywatchSpamTitleScore',
    'SkywatchPiiScore',
    'AnalyzeSentiment',
    'AnalyzeToxicity',
    'ShieldEvaluate',
)


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _isolated_registry_and_backends(monkeypatch):
    """Point the registry at a nonexistent tree, start every cache empty,
    clear the once-per-id unknown-id warning state, and drop every
    ``osprey_classifier_*`` series the prometheus REGISTRY may carry over
    from a previous test (the registry is global; assertions assert exact
    per-invocation counts). Restores clean state afterwards so other suites
    never see classifier backends."""
    from shared.metrics import prom_metrics

    for family in (
        prom_metrics.classifier_evaluations,
        prom_metrics.classifier_inference_outcomes,
        prom_metrics.classifier_score,
        prom_metrics.classifier_inference_duration_seconds,
        prom_metrics.classifier_in_flight,
        prom_metrics.classifier_in_flight_high_water,
        prom_metrics.classifier_model_loaded,
    ):
        family.clear()
    monkeypatch.setattr(registry, 'RULES_PATH', '/nonexistent-rules-path/')
    monkeypatch.setattr(classifier_score_mod, '_unknown_warned', set())
    classifier_score_mod._in_flight_current.clear()
    classifier_score_mod._in_flight_high_water.clear()
    registry.reset()
    backends_mod.reset()
    yield
    registry.reset()
    backends_mod.reset()


def _write_classifiers_yaml(tmp_path, monkeypatch, document) -> None:
    """Materialize a ``config/classifiers.yaml`` under ``tmp_path`` and aim
    the registry at it."""
    config_dir = tmp_path / 'config'
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / 'classifiers.yaml').write_text(yaml.safe_dump(document))
    monkeypatch.setattr(registry, 'RULES_PATH', f'{tmp_path}/')


HTTP_SPEC = {
    'backend': 'http',
    'url': '',
    'primary': 'asking',
    'kinds': {'asking': 'asking_pii', 'giving': 'giving_pii'},
}

LOCAL_SEQ_SPEC = {
    'backend': 'local',
    'family': 'sequence_classification',
    'model_dir': '/nonexistent-models/engine-probe-hate',
    'sha256': 'a' * 64,
    'primary_label': 'hate',
}

LLM_SPEC = {
    'backend': 'llm',
    'base_url': '',
    'model': 'probe-model',
    'instruct': 'probe instruct',
    'primary': 'k',
    'kinds': {'k': {'query': 'probe question?'}},
}


class _FakeBackend:
    """Scripted backend stand-in: records every (text, kind) call and
    answers with the next scripted result (an exception re-raises)."""

    def __init__(self, *results):
        self.calls: list[tuple[str, object]] = []
        self._results = list(results)

    async def evaluate(self, text, kind=None):
        self.calls.append((text, kind))
        result = self._results.pop(0)
        if isinstance(result, BaseException):
            # CancelledError is a BaseException (not Exception) since 3.8:
            # it must actually RAISE, never come back as a result value.
            raise result
        return result


def _install_backend(monkeypatch, backend) -> _FakeBackend:
    monkeypatch.setattr(classifier_score_mod, 'get_backend', lambda classifier_id, **kwargs: backend)
    return backend


def _make_udf(classifier_id='probe', text='some post text', score_kind=None, when_all=None):
    args = MagicMock(spec=ClassifierScoreArguments)
    args.classifier_id = classifier_id
    args.text = text
    args.score_kind = score_kind
    args.when_all = when_all if when_all is not None else [True]
    return ClassifierScore(MagicMock(), args)


def _sample(name, labels):
    return REGISTRY.get_sample_value(name, labels) or 0.0


def _evaluations_total(classifier) -> float:
    """Sum of every outcome series of classifier_evaluations for one
    classifier — the exactly-once invariant is about the total."""
    total = 0.0
    for metric in REGISTRY.collect():
        if metric.name != 'osprey_classifier_evaluations':
            continue
        for sample in metric.samples:
            if sample.name.endswith('_total') and sample.labels.get('classifier') == classifier:
                total += sample.value
    return total


# ---------------------------------------------------------------------------
# Guard order (unknown id → empty text → when_all → unknown kind)
# ---------------------------------------------------------------------------


async def test_unknown_classifier_id_skips_and_warns_once_per_id(caplog):
    with caplog.at_level(logging.WARNING, logger='udfs.classifier_score'):
        assert await _make_udf('ghost').async_execute(None, _make_args('ghost')) is None
        assert await _make_udf('ghost').async_execute(None, _make_args('ghost')) is None

    assert (
        _sample('osprey_classifier_evaluations_total', {'classifier': 'ghost', 'outcome': 'skipped_unknown_classifier'})
        == 2
    )
    warnings = [r for r in caplog.records if 'ghost' in r.getMessage()]
    assert len(warnings) == 1, 'the unknown-id warning must fire once per id, not per invocation'

    # A different id warns again.
    with caplog.at_level(logging.WARNING, logger='udfs.classifier_score'):
        await _make_udf('other-ghost').async_execute(None, _make_args('other-ghost'))
    assert len([r for r in caplog.records if 'other-ghost' in r.getMessage()]) == 1


def _make_args(classifier_id, text='some post text', score_kind=None, when_all=None):
    args = MagicMock(spec=ClassifierScoreArguments)
    args.classifier_id = classifier_id
    args.text = text
    args.score_kind = score_kind
    args.when_all = when_all if when_all is not None else [True]
    return args


async def test_unknown_id_guard_precedes_empty_text():
    import udfs.classifier_score as mod

    backend = _FakeBackend()
    original = mod.get_backend
    mod.get_backend = lambda classifier_id, **kwargs: backend
    try:
        udf = _make_udf('probe')
        result = await udf.async_execute(None, _make_args('probe', text=''))
        assert result is None
        assert (
            _sample(
                'osprey_classifier_evaluations_total', {'classifier': 'probe', 'outcome': 'skipped_unknown_classifier'}
            )
            == 1
        )
        assert (
            _sample('osprey_classifier_evaluations_total', {'classifier': 'probe', 'outcome': 'skipped_empty_text'})
            == 0
        )
    finally:
        mod.get_backend = original


async def test_empty_text_skips_without_backend_dispatch(tmp_path, monkeypatch):
    _write_classifiers_yaml(tmp_path, monkeypatch, {'classifiers': {'probe': dict(HTTP_SPEC)}})
    backend = _FakeBackend()
    _install_backend(monkeypatch, backend)

    result = await _make_udf('probe', text='').async_execute(None, _make_args('probe', text=''))

    assert result is None
    assert backend.calls == []
    assert _sample('osprey_classifier_evaluations_total', {'classifier': 'probe', 'outcome': 'skipped_empty_text'}) == 1


async def test_when_all_false_skips_without_backend_dispatch(tmp_path, monkeypatch):
    _write_classifiers_yaml(tmp_path, monkeypatch, {'classifiers': {'probe': dict(HTTP_SPEC)}})
    backend = _FakeBackend()
    _install_backend(monkeypatch, backend)

    result = await _make_udf('probe').async_execute(None, _make_args('probe', when_all=[True, False]))

    assert result is None
    assert backend.calls == []
    assert (
        _sample('osprey_classifier_evaluations_total', {'classifier': 'probe', 'outcome': 'skipped_when_all_false'})
        == 1
    )


async def test_unknown_kind_outcome_is_skipped_invalid_kind(tmp_path, monkeypatch):
    """The UDF enforces nothing about kinds itself: the backend classifies
    against its configured (or loaded) kinds and the UDF publishes the
    result verbatim — which keeps the histogram labels bounded to kinds
    that can actually score."""
    _write_classifiers_yaml(tmp_path, monkeypatch, {'classifiers': {'probe': dict(HTTP_SPEC)}})
    backend = _install_backend(monkeypatch, _FakeBackend(LocalScoreResult('skipped_invalid_kind')))

    result = await _make_udf('probe', score_kind='nope').async_execute(None, _make_args('probe', score_kind='nope'))

    assert result is None
    assert backend.calls == [('some post text', 'nope')]
    assert (
        _sample('osprey_classifier_evaluations_total', {'classifier': 'probe', 'outcome': 'skipped_invalid_kind'}) == 1
    )
    assert _sample('osprey_classifier_score_count', {'classifier': 'probe', 'kind': 'nope'}) == 0


# ---------------------------------------------------------------------------
# Kind dispatch through REAL registry parsing
# ---------------------------------------------------------------------------


async def test_primary_kind_dispatch_via_real_registry_parsing(tmp_path, monkeypatch):
    _write_classifiers_yaml(tmp_path, monkeypatch, {'classifiers': {'http-c1': dict(HTTP_SPEC)}})
    backend = _install_backend(monkeypatch, _FakeBackend(LocalScoreResult('score', 0.7, 0.123)))

    result = await _make_udf('http-c1').async_execute(None, _make_args('http-c1'))

    assert result == 0.7
    # score_kind=None resolved to the parsed spec's primary ('asking').
    assert backend.calls == [('some post text', 'asking')]
    assert _sample('osprey_classifier_evaluations_total', {'classifier': 'http-c1', 'outcome': 'score'}) == 1
    assert _sample('osprey_classifier_score_count', {'classifier': 'http-c1', 'kind': 'asking'}) == 1
    assert _sample('osprey_classifier_inference_duration_seconds_count', {'classifier': 'http-c1'}) == 1


async def test_explicit_kind_dispatch(tmp_path, monkeypatch):
    _write_classifiers_yaml(tmp_path, monkeypatch, {'classifiers': {'http-c1': dict(HTTP_SPEC)}})
    backend = _install_backend(monkeypatch, _FakeBackend(LocalScoreResult('score', 0.3, None)))

    result = await _make_udf('http-c1', score_kind='giving').async_execute(
        None, _make_args('http-c1', score_kind='giving')
    )

    assert result == 0.3
    assert backend.calls == [('some post text', 'giving')]
    assert _sample('osprey_classifier_score_count', {'classifier': 'http-c1', 'kind': 'giving'}) == 1
    # A memo-hit style result (duration=None) must not observe a fake latency.
    assert _sample('osprey_classifier_inference_duration_seconds_count', {'classifier': 'http-c1'}) == 0


async def test_explicit_empty_score_kind_passes_through_and_skips_invalid_kind(tmp_path, monkeypatch):
    """Regression: ONLY an unset (``None``) ``score_kind`` resolves to the
    primary kind. An explicit empty string names no kind — the UDF hands it
    to the backend verbatim, whose invalid-kind guard then skips the
    invocation without any score or classified inference attempt."""
    _write_classifiers_yaml(tmp_path, monkeypatch, {'classifiers': {'http-c1': dict(HTTP_SPEC)}})
    backend = _install_backend(monkeypatch, _FakeBackend(LocalScoreResult('skipped_invalid_kind')))

    result = await _make_udf('http-c1', score_kind='').async_execute(None, _make_args('http-c1', score_kind=''))

    assert result is None
    # The empty string reached the backend verbatim — never substituted with
    # the primary 'asking' (that substitution is what dispatched an
    # inference under the old ``or`` fallback).
    assert backend.calls == [('some post text', '')]
    assert (
        _sample('osprey_classifier_evaluations_total', {'classifier': 'http-c1', 'outcome': 'skipped_invalid_kind'})
        == 1
    )
    # No score was returned or published under any kind label...
    assert _sample('osprey_classifier_score_count', {'classifier': 'http-c1', 'kind': 'asking'}) == 0
    assert _sample('osprey_classifier_score_count', {'classifier': 'http-c1', 'kind': ''}) == 0
    # ...and the skip is evaluations-only: no inference attempt classified.
    assert (
        _sample(
            'osprey_classifier_inference_outcomes_total',
            {'classifier': 'http-c1', 'outcome': 'skipped_invalid_kind'},
        )
        == 0
    )


async def test_empty_score_kind_real_http_backend_skips_without_any_request(tmp_path, monkeypatch):
    """End-to-end through the REAL ``http`` backend (real registry parsing,
    real factory — no fake): the declared endpoint is deliberately
    unroutable, so a dispatched request could only ever classify as a
    transport failure. The backend's invalid-kind guard fires first,
    proving '' never became a request: no inference, no latency, no score."""
    _write_classifiers_yaml(
        tmp_path,
        monkeypatch,
        {
            'classifiers': {
                'http-c1': {
                    'backend': 'http',
                    'url': 'http://127.0.0.1:1/score',
                    'primary': 'asking',
                    'kinds': {'asking': 'asking_pii', 'giving': 'giving_pii'},
                }
            }
        },
    )

    result = await _make_udf('http-c1', score_kind='').async_execute(None, _make_args('http-c1', score_kind=''))

    assert result is None
    assert (
        _sample('osprey_classifier_evaluations_total', {'classifier': 'http-c1', 'outcome': 'skipped_invalid_kind'})
        == 1
    )
    # The transport classifications a real dispatch would have produced on
    # this unroutable endpoint are absent...
    for outcome in ('connection_error', 'connect_timeout', 'read_timeout'):
        assert _sample('osprey_classifier_evaluations_total', {'classifier': 'http-c1', 'outcome': outcome}) == 0
    # ...along with any request latency, score, or classified inference.
    assert _sample('osprey_classifier_inference_duration_seconds_count', {'classifier': 'http-c1'}) == 0
    assert _sample('osprey_classifier_score_count', {'classifier': 'http-c1', 'kind': 'asking'}) == 0
    assert (
        _sample(
            'osprey_classifier_inference_outcomes_total',
            {'classifier': 'http-c1', 'outcome': 'connection_error'},
        )
        == 0
    )


async def test_explicit_empty_score_kind_on_local_classifier_passes_through_and_skips_invalid_kind(
    tmp_path, monkeypatch
):
    """The same None-only default against a declared local classifier: an
    explicit '' must reach the backend verbatim — never the spec's
    primary_label — so the loaded-model kind check skips without scoring."""
    _write_classifiers_yaml(tmp_path, monkeypatch, {'classifiers': {'local-c1': dict(LOCAL_SEQ_SPEC)}})
    backend = _install_backend(monkeypatch, _FakeBackend(LocalScoreResult('skipped_invalid_kind')))

    result = await _make_udf('local-c1', score_kind='').async_execute(None, _make_args('local-c1', score_kind=''))

    assert result is None
    assert backend.calls == [('some post text', '')]
    assert (
        _sample('osprey_classifier_evaluations_total', {'classifier': 'local-c1', 'outcome': 'skipped_invalid_kind'})
        == 1
    )
    assert _sample('osprey_classifier_score_count', {'classifier': 'local-c1', 'kind': 'hate'}) == 0
    assert (
        _sample(
            'osprey_classifier_inference_outcomes_total',
            {'classifier': 'local-c1', 'outcome': 'skipped_invalid_kind'},
        )
        == 0
    )


async def test_two_kinds_populate_distinct_series(tmp_path, monkeypatch):
    """AC.5 cardinality contract: differently-kind'd invocations populate
    distinct labeled series (and an unknown kind never creates one)."""
    _write_classifiers_yaml(tmp_path, monkeypatch, {'classifiers': {'http-c1': dict(HTTP_SPEC)}})
    _install_backend(
        monkeypatch,
        _FakeBackend(LocalScoreResult('score', 0.4, None), LocalScoreResult('score', 0.8, None)),
    )
    udf = _make_udf('http-c1')

    await udf.async_execute(None, _make_args('http-c1', score_kind='asking'))
    await udf.async_execute(None, _make_args('http-c1', score_kind='giving'))

    assert _sample('osprey_classifier_score_count', {'classifier': 'http-c1', 'kind': 'asking'}) == 1
    assert _sample('osprey_classifier_score_count', {'classifier': 'http-c1', 'kind': 'giving'}) == 1


# ---------------------------------------------------------------------------
# Fail-open on backend surprises (and secret-free logging)
# ---------------------------------------------------------------------------


async def test_backend_exception_fails_open_and_logs_type_only(tmp_path, monkeypatch, caplog):
    _write_classifiers_yaml(tmp_path, monkeypatch, {'classifiers': {'probe': dict(HTTP_SPEC)}})
    bomb = RuntimeError('POST http://secret-pii-endpoint:8080/score failed for <post text>')
    _install_backend(monkeypatch, _FakeBackend(bomb))

    with caplog.at_level(logging.WARNING, logger='udfs.classifier_score'):
        result = await _make_udf('probe').async_execute(None, _make_args('probe'))

    assert result is None
    assert _sample('osprey_classifier_evaluations_total', {'classifier': 'probe', 'outcome': 'inference_error'}) == 1
    assert any('RuntimeError' in r.getMessage() for r in caplog.records)
    assert 'secret-pii-endpoint' not in caplog.text
    assert '<post text>' not in caplog.text


@pytest.mark.parametrize('bad_score', [None, float('nan'), float('inf'), 10**1000, '0.5', True])
async def test_nonfinite_or_malformed_backend_score_fails_open(tmp_path, monkeypatch, bad_score):
    _write_classifiers_yaml(tmp_path, monkeypatch, {'classifiers': {'probe': dict(HTTP_SPEC)}})
    _install_backend(monkeypatch, _FakeBackend(LocalScoreResult('score', bad_score, 0.1)))

    result = await _make_udf('probe').async_execute(None, _make_args('probe'))

    assert result is None
    assert _sample('osprey_classifier_evaluations_total', {'classifier': 'probe', 'outcome': 'inference_error'}) == 1
    assert _sample('osprey_classifier_score_count', {'classifier': 'probe', 'kind': 'asking'}) == 0


async def test_registry_read_failure_fails_open(monkeypatch):
    def exploding_registry(classifier_id):
        raise OSError('disk exploded')

    monkeypatch.setattr(classifier_score_mod, 'get_spec', exploding_registry)

    result = await _make_udf('probe').async_execute(None, _make_args('probe'))

    assert result is None
    # Pre-inference construction failure: evaluations-only, never counted as
    # an attempted inference.
    assert (
        _sample('osprey_classifier_evaluations_total', {'classifier': 'probe', 'outcome': 'construction_failed'}) == 1
    )
    assert _sample('osprey_classifier_evaluations_total', {'classifier': 'probe', 'outcome': 'inference_error'}) == 0
    assert (
        _sample('osprey_classifier_inference_outcomes_total', {'classifier': 'probe', 'outcome': 'inference_error'})
        == 0
    )


async def test_backend_construction_failure_fails_open(tmp_path, monkeypatch):
    _write_classifiers_yaml(tmp_path, monkeypatch, {'classifiers': {'probe': dict(HTTP_SPEC)}})
    monkeypatch.setattr(classifier_score_mod, 'get_backend', lambda classifier_id, **kwargs: None)

    result = await _make_udf('probe').async_execute(None, _make_args('probe'))

    assert result is None
    # Pre-inference construction failure: evaluations-only, never counted as
    # an attempted inference.
    assert (
        _sample('osprey_classifier_evaluations_total', {'classifier': 'probe', 'outcome': 'construction_failed'}) == 1
    )
    assert _sample('osprey_classifier_evaluations_total', {'classifier': 'probe', 'outcome': 'inference_error'}) == 0
    assert (
        _sample('osprey_classifier_inference_outcomes_total', {'classifier': 'probe', 'outcome': 'inference_error'})
        == 0
    )


# ---------------------------------------------------------------------------
# Outcome → metric mapping (evaluations vs inference_outcomes vs gauges)
# ---------------------------------------------------------------------------

# (outcome, also_in_inference_outcomes, drives_model_loaded_to_zero)
_OUTCOME_MATRIX = [
    # Remote granular classifications: attempted inference, published twice.
    ('read_timeout', True, False),
    ('connect_timeout', True, False),
    ('connection_error', True, False),
    ('http_429', True, False),
    ('http_5xx', True, False),
    ('http_4xx', True, False),
    ('invalid_json', True, False),
    ('malformed_response', True, False),
    ('unsupported_feature', True, False),
    # Local/bridge inference failures: attempted, published twice.
    ('inference_timeout', True, False),
    ('inference_error', True, False),
    # Guard skips, breaker fast-fail, unclassified llm fallback: evaluations
    # only — no inference was attempted (shield publication split).
    ('skipped_unconfigured', False, False),
    ('skipped_invalid_kind', False, False),
    ('skipped_when_all_false', False, False),
    ('skipped_empty_text', False, False),
    ('skipped_unknown_classifier', False, False),
    ('skipped_breaker_open', False, False),
    ('score_unavailable', False, False),
    ('skipped_overloaded', False, False),
    # Load failures: evaluations only, but they zero the model_loaded gauge.
    ('model_load_failed', False, True),
    ('dependency_missing', False, True),
]


@pytest.mark.parametrize('outcome,in_inference,loaded_zero', _OUTCOME_MATRIX)
async def test_outcome_metric_mapping(tmp_path, monkeypatch, outcome, in_inference, loaded_zero):
    _write_classifiers_yaml(tmp_path, monkeypatch, {'classifiers': {'probe': dict(HTTP_SPEC)}})
    _install_backend(monkeypatch, _FakeBackend(LocalScoreResult(outcome)))

    result = await _make_udf('probe').async_execute(None, _make_args('probe'))

    assert result is None
    assert _sample('osprey_classifier_evaluations_total', {'classifier': 'probe', 'outcome': outcome}) == 1
    expected_inference = 1 if in_inference else 0
    assert _sample('osprey_classifier_inference_outcomes_total', {'classifier': 'probe', 'outcome': outcome}) == (
        expected_inference
    )
    expected_loaded = 0 if loaded_zero else None
    assert REGISTRY.get_sample_value('osprey_classifier_model_loaded', {'classifier': 'probe'}) == expected_loaded


async def test_local_score_sets_model_loaded_remote_score_does_not(tmp_path, monkeypatch):
    _write_classifiers_yaml(
        tmp_path,
        monkeypatch,
        {'classifiers': {'local-c1': dict(LOCAL_SEQ_SPEC), 'http-c1': dict(HTTP_SPEC)}},
    )
    monkeypatch.setattr(
        classifier_score_mod,
        'get_backend',
        lambda classifier_id, **kwargs: _FakeBackend(LocalScoreResult('score', 0.9, 0.5)),
    )

    assert await _make_udf('local-c1').async_execute(None, _make_args('local-c1')) == 0.9
    assert REGISTRY.get_sample_value('osprey_classifier_model_loaded', {'classifier': 'local-c1'}) == 1

    assert await _make_udf('http-c1').async_execute(None, _make_args('http-c1')) == 0.9
    # Remote classifiers have no model: the gauge series must not exist.
    assert REGISTRY.get_sample_value('osprey_classifier_model_loaded', {'classifier': 'http-c1'}) is None


# ---------------------------------------------------------------------------
# In-flight gauges (UDF-level accounting for the tracker-less remote
# backends: http/systemone; llm is request-level via the factory wiring)
# ---------------------------------------------------------------------------


class _CoordinatedBackend:
    """Fake backend that holds each evaluate() open until released, so the
    test can observe the gauge mid-flight."""

    def __init__(self):
        self.started = 0
        self.release = asyncio.Event()

    async def evaluate(self, text, kind=None):
        self.started += 1
        await self.release.wait()
        return LocalScoreResult('score', 0.5, None)


async def _wait_until(condition, timeout=2.0):
    import time

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if condition():
            return
        await asyncio.sleep(0)
    raise AssertionError('condition not reached before timeout')


async def test_http_dispatch_publishes_in_flight_gauges_with_high_water(tmp_path, monkeypatch):
    _write_classifiers_yaml(tmp_path, monkeypatch, {'classifiers': {'probe': dict(HTTP_SPEC)}})
    backend = _CoordinatedBackend()
    _install_backend(monkeypatch, backend)
    udf = _make_udf('probe')

    first = asyncio.create_task(udf.async_execute(None, _make_args('probe')))
    await _wait_until(lambda: backend.started == 1)
    assert _sample('osprey_classifier_in_flight', {'classifier': 'probe'}) == 1

    second = asyncio.create_task(udf.async_execute(None, _make_args('probe')))
    await _wait_until(lambda: backend.started == 2)
    assert _sample('osprey_classifier_in_flight', {'classifier': 'probe'}) == 2
    assert _sample('osprey_classifier_in_flight_high_water', {'classifier': 'probe'}) == 2

    backend.release.set()
    assert await first == 0.5
    assert await second == 0.5
    assert _sample('osprey_classifier_in_flight', {'classifier': 'probe'}) == 0
    assert _sample('osprey_classifier_in_flight_high_water', {'classifier': 'probe'}) == 2


async def test_cancellation_returns_in_flight_to_zero(tmp_path, monkeypatch):
    _write_classifiers_yaml(tmp_path, monkeypatch, {'classifiers': {'probe': dict(HTTP_SPEC)}})
    _install_backend(monkeypatch, _FakeBackend(asyncio.CancelledError()))

    with pytest.raises(asyncio.CancelledError):
        await _make_udf('probe').async_execute(None, _make_args('probe'))

    assert _sample('osprey_classifier_in_flight', {'classifier': 'probe'}) == 0
    assert _evaluations_total('probe') == 0


async def test_llm_and_local_dispatch_are_not_udf_counted(tmp_path, monkeypatch):
    _write_classifiers_yaml(
        tmp_path,
        monkeypatch,
        {'classifiers': {'llm-c1': dict(LLM_SPEC), 'local-c1': dict(LOCAL_SEQ_SPEC)}},
    )
    monkeypatch.setattr(
        classifier_score_mod,
        'get_backend',
        lambda classifier_id, **kwargs: _FakeBackend(LocalScoreResult('score', 0.5, None)),
    )

    assert await _make_udf('llm-c1').async_execute(None, _make_args('llm-c1')) == 0.5
    assert await _make_udf('local-c1').async_execute(None, _make_args('local-c1')) == 0.5

    # llm publishes through its own request-level tracker (factory test
    # covers that wiring); the UDF must not double-count. Local families
    # are admission-bounded and never counted.
    assert REGISTRY.get_sample_value('osprey_classifier_in_flight', {'classifier': 'llm-c1'}) is None
    assert REGISTRY.get_sample_value('osprey_classifier_in_flight', {'classifier': 'local-c1'}) is None


# ---------------------------------------------------------------------------
# Cancellation + exactly-once publication
# ---------------------------------------------------------------------------


async def test_cancellation_propagates_and_publishes_nothing(tmp_path, monkeypatch):
    _write_classifiers_yaml(tmp_path, monkeypatch, {'classifiers': {'probe': dict(HTTP_SPEC)}})
    _install_backend(monkeypatch, _FakeBackend(asyncio.CancelledError()))

    with pytest.raises(asyncio.CancelledError):
        await _make_udf('probe').async_execute(None, _make_args('probe'))

    assert _evaluations_total('probe') == 0
    assert (
        _sample('osprey_classifier_inference_outcomes_total', {'classifier': 'probe', 'outcome': 'inference_error'})
        == 0
    )


async def test_single_invocation_publishes_exactly_one_evaluation(tmp_path, monkeypatch):
    _write_classifiers_yaml(tmp_path, monkeypatch, {'classifiers': {'probe': dict(HTTP_SPEC)}})
    _install_backend(monkeypatch, _FakeBackend(LocalScoreResult('score', 0.5, 0.2)))

    await _make_udf('probe').async_execute(None, _make_args('probe'))

    assert _evaluations_total('probe') == 1
    assert _sample('osprey_classifier_score_count', {'classifier': 'probe', 'kind': 'asking'}) == 1


async def test_metric_publication_failure_does_not_alter_outcome(tmp_path, monkeypatch):
    """A broken prometheus registry must not flip a valid score to None
    (observability never alters an execution's outcome)."""
    _write_classifiers_yaml(tmp_path, monkeypatch, {'classifiers': {'probe': dict(HTTP_SPEC)}})
    _install_backend(monkeypatch, _FakeBackend(LocalScoreResult('score', 0.5, 0.2)))
    exploding = MagicMock()
    exploding.labels.side_effect = RuntimeError('gauge down')
    monkeypatch.setattr(classifier_score_mod.prom_metrics, 'classifier_evaluations', exploding)

    result = await _make_udf('probe').async_execute(None, _make_args('probe'))

    assert result == 0.5


# ---------------------------------------------------------------------------
# Backend factory (udfs/classifiers/backends/__init__.py)
# ---------------------------------------------------------------------------


def _spec_of(spec_dataclass, **kwargs):
    return spec_dataclass(classifier_id='factory-probe', **kwargs)


def test_build_backend_dispatches_by_spec_type():
    assert isinstance(
        backends_mod.build_backend(
            SequenceClassificationSpec(classifier_id='s', model_dir='/m', sha256='a' * 64, primary_label='hate')
        ),
        SequenceClassificationBackend,
    )
    assert isinstance(
        backends_mod.build_backend(
            PooledStudentSpec(classifier_id='p', checkpoint_dir='/c', encoder_dir='/e', sha256='a' * 64)
        ),
        PooledStudentBackend,
    )
    assert isinstance(
        backends_mod.build_backend(HttpClassifierSpec(classifier_id='h', url='', kinds={'k': 'f'}, primary='k')),
        HttpBackend,
    )
    assert isinstance(
        backends_mod.build_backend(
            SystemOneClassifierSpec(
                classifier_id='sy', base_url='', model='m', kinds={'k': {'instructions': 'i'}}, primary='k'
            )
        ),
        SystemOneBackend,
    )
    assert isinstance(
        backends_mod.build_backend(
            LlmClassifierSpec(
                classifier_id='l', base_url='', model='m', instruct='i', kinds={'k': {'query': 'q?'}}, primary='k'
            )
        ),
        LlmBackend,
    )


def test_primary_kind_resolution_per_spec():
    seq = SequenceClassificationSpec(classifier_id='s', model_dir='/m', sha256='a' * 64, primary_label='hate')
    pooled = PooledStudentSpec(classifier_id='p', checkpoint_dir='/c', encoder_dir='/e', sha256='a' * 64)
    http = HttpClassifierSpec(classifier_id='h', url='', kinds={'b': 'f', 'a': 'g'}, primary='b')
    assert backends_mod.primary_kind(seq) == 'hate'
    assert backends_mod.primary_kind(pooled) == 'score'
    assert backends_mod.primary_kind(http) == 'b'


def test_get_backend_caches_and_returns_none_for_unknown(tmp_path, monkeypatch):
    _write_classifiers_yaml(tmp_path, monkeypatch, {'classifiers': {'http-c1': dict(HTTP_SPEC)}})

    first = backends_mod.get_backend('http-c1')
    assert isinstance(first, HttpBackend)
    assert backends_mod.get_backend('http-c1') is first, 'one process, one backend instance per classifier'
    assert backends_mod.get_backend('never-declared') is None


def test_get_backend_marks_failed_construction_inert(tmp_path, monkeypatch, caplog):
    _write_classifiers_yaml(tmp_path, monkeypatch, {'classifiers': {'probe': dict(HTTP_SPEC)}})
    calls = []

    def exploding_build(spec, **kwargs):
        calls.append(spec.classifier_id)
        raise RuntimeError('construction bomb')

    monkeypatch.setattr(backends_mod, 'build_backend', exploding_build)

    with caplog.at_level(logging.ERROR, logger='udfs.classifiers.backends'):
        assert backends_mod.get_backend('probe') is None
        assert backends_mod.get_backend('probe') is None  # served from the failed set

    assert calls == ['probe'], 'a failed construction must not retry per invocation'
    assert len([r for r in caplog.records if 'construction failed' in r.getMessage()]) == 1
    assert 'construction bomb' not in caplog.text  # exception type only


def test_llm_factory_wires_in_flight_gauges(tmp_path, monkeypatch):
    _write_classifiers_yaml(
        tmp_path,
        monkeypatch,
        {
            'classifiers': {
                'llm-c1': {
                    'backend': 'llm',
                    'base_url': '',
                    'model': 'm',
                    'instruct': 'i',
                    'primary': 'k',
                    'kinds': {'k': {'query': 'q?'}},
                }
            }
        },
    )
    backend = backends_mod.get_backend('llm-c1')
    assert isinstance(backend, LlmBackend)

    # The factory handed the tracker a publisher bound to this classifier's
    # gauge series; exercise it through the tracker's no-throw publish path.
    backend._in_flight._publish_safe(2.0, 5.0)
    assert _sample('osprey_classifier_in_flight', {'classifier': 'llm-c1'}) == 2
    assert _sample('osprey_classifier_in_flight_high_water', {'classifier': 'llm-c1'}) == 5


def test_reset_clears_cache_and_shuts_down_local_executors(tmp_path, monkeypatch):
    _write_classifiers_yaml(tmp_path, monkeypatch, {'classifiers': {'local-c1': dict(LOCAL_SEQ_SPEC)}})
    old = backends_mod.get_backend('local-c1', model_factory=lambda: object())
    assert isinstance(old, SequenceClassificationBackend)
    old._executor()  # force the lazy bridge into existence so reset has work to tear down

    backends_mod.reset()

    assert old._executor_instance is None
    fresh = backends_mod.get_backend('local-c1', model_factory=lambda: object())
    assert fresh is not old


# ---------------------------------------------------------------------------
# Engine-validated SML scenario
# ---------------------------------------------------------------------------


def test_sml_classifier_score_rule_validates_against_the_engine():
    """A minimal ClassifierScore rule compiles under the real engine
    validators with the real registered UDF surface — the AST-extracted
    argument contract is engine-checked, not mocked."""
    import register_async_plugins
    from osprey.engine.ast.sources import Sources
    from osprey.engine.ast_validator import validate_sources
    from osprey.engine.ast_validator.validator_registry import ValidatorRegistry
    from osprey.engine.udf.registry import UDFRegistry
    from osprey.worker._stdlibplugin.udf_register import register_udfs as register_stdlib_udfs
    from osprey.worker._stdlibplugin.validator_regsiter import register_ast_validators
    from osprey.worker.lib.sources_config import get_config_registry

    sml = '\n'.join(
        [
            '# ClassifierScore engine probe (stand-alone, inert by construction).',
            'ProbeScore: Optional[float] = ClassifierScore(',
            "  classifier_id='engine-probe',",
            "  text='example post text',",
            '  when_all=[True],',
            ')',
            '',
        ]
    )
    sources = Sources.from_dict({'main.sml': sml})
    # Production-shaped surfaces WITHOUT bootstrap's runtime side effects
    # (sinks, helper construction, global timeout mutation): the stdlib
    # validator set plus the merged stdlib+plugin UDF registry, so the
    # argument contract below is engine-checked in every process — including
    # a bare plugin-suite run where the global ValidatorRegistry would
    # otherwise be empty and the validation vacuous. The config validator
    # comes from the worker registry, which this plugin module's import
    # populated with the `classifiers` subkey.
    validator_registry = ValidatorRegistry.from_validator_classes(
        {*register_ast_validators(), get_config_registry().get_validator()}
    )
    udf_registry = UDFRegistry.with_udfs(*register_stdlib_udfs(), *register_async_plugins.register_udfs())

    validated = validate_sources(sources, udf_registry=udf_registry, validator_registry=validator_registry)
    assert validated is not None


def test_migrated_example_rules_validate_inert():
    """Engine validation of the MIGRATED example ruleset: every
    ``classifier_id=`` a rule references is declared in
    ``config/classifiers.yaml``, and the whole reachable ruleset validates
    against the registered UDF surface.

    The ONLY skip is the pre-migration phase boundary (no
    ``config/classifiers.yaml`` at all). Once that file exists the migration
    has started and this test HARD-FAILS on any incomplete state — legacy
    scorer UDFs still referenced, no ClassifierScore usage, undeclared ids —
    so a half-migrated ruleset can never pass silently."""
    classifiers_yaml = EXAMPLE_RULES_DIR / 'config' / 'classifiers.yaml'
    rule_texts = {
        str(path.relative_to(EXAMPLE_RULES_DIR)): path.read_text(encoding='utf-8')
        for path in sorted(EXAMPLE_RULES_DIR.rglob('*.sml'))
    }
    joined = '\n'.join(rule_texts.values())
    if not classifiers_yaml.is_file():
        pytest.skip('phase 5 rule migration has not landed yet (no example_rules/config/classifiers.yaml)')

    import re

    import register_async_plugins
    from osprey.engine.ast.sources import Sources
    from osprey.engine.ast_validator import validate_sources
    from osprey.engine.ast_validator.validator_registry import ValidatorRegistry
    from osprey.engine.udf.registry import UDFRegistry
    from osprey.worker._stdlibplugin.udf_register import register_udfs as register_stdlib_udfs
    from osprey.worker._stdlibplugin.validator_regsiter import register_ast_validators
    from osprey.worker.lib.sources_config import get_config_registry

    legacy = sorted(name for name in _LEGACY_SCORER_UDFS if name in joined)
    assert not legacy, f'legacy scorer UDFs still referenced by example rules: {legacy}'
    assert 'ClassifierScore(' in joined, 'the migrated ruleset must reference ClassifierScore'

    declared = _declared_example_classifier_ids(classifiers_yaml)
    referenced = set(re.findall(r"ClassifierScore\((?:[^()]|\n)*?classifier_id='([^']+)'", joined, re.DOTALL))
    assert referenced, 'the migrated ruleset must reference ClassifierScore with a classifier_id'
    undeclared = referenced - declared
    assert not undeclared, f'rules reference undeclared classifier ids: {sorted(undeclared)}'

    sources = Sources.from_path(EXAMPLE_RULES_DIR)
    # Production-shaped surfaces (see the sibling probe test): strict stdlib
    # validators plus the merged stdlib+plugin registry, so this stays a real
    # engine validation whether or not an osprey_worker test module has
    # already populated the process-global ValidatorRegistry. The config
    # validator comes from the worker registry, whose `classifiers` subkey
    # this plugin module registered at import — engine-admissibility of
    # config/classifiers.yaml is part of what this test proves.
    validator_registry = ValidatorRegistry.from_validator_classes(
        {*register_ast_validators(), get_config_registry().get_validator()}
    )
    udf_registry = UDFRegistry.with_udfs(*register_stdlib_udfs(), *register_async_plugins.register_udfs())
    validated = validate_sources(sources, udf_registry=udf_registry, validator_registry=validator_registry)
    assert validated is not None


def _declared_example_classifier_ids(classifiers_yaml) -> set[str]:
    document = yaml.safe_load(classifiers_yaml.read_text(encoding='utf-8'))
    classifiers = document.get('classifiers') if isinstance(document, dict) else None
    return set(classifiers) if isinstance(classifiers, dict) else set()


# ---------------------------------------------------------------------------
# Engine config admission: malformed entries stay parser-judged, not engine-judged
# ---------------------------------------------------------------------------


def test_engine_admits_malformed_classifier_entries_and_parser_makes_them_inert(tmp_path, monkeypatch, caplog):
    """Production-shaped engine validation of a ``config/classifiers.yaml``
    that mixes a healthy entry with malformed ones (null, scalar, list).

    The two-tier policy, both tiers under real production surfaces:

    - Engine tier: ``ClassifiersSourcesConfig`` (registered for the
      ``classifiers`` subkey by ``register_async_plugins``) admits ANY
      classifier-id → entry mapping — its values are ``Any`` — so the whole
      ruleset, including the classifier config with its malformed entries,
      passes ``validate_sources``. A stricter engine-side shape would fail
      the whole config (worker boot and ``push-rules``) over entries the
      classifier framework is designed to fail open.
    - Parser tier: pointing the classifier registry at the same rules tree
      loads the healthy entry as a real spec and leaves every malformed
      entry inert with a one-time ERROR log — the worker never crashes on
      classifier config.
    """
    import re

    import register_async_plugins
    from osprey.engine.ast.sources import Sources
    from osprey.engine.ast_validator import validate_sources
    from osprey.engine.ast_validator.validator_registry import ValidatorRegistry
    from osprey.engine.udf.registry import UDFRegistry
    from osprey.worker._stdlibplugin.udf_register import register_udfs as register_stdlib_udfs
    from osprey.worker._stdlibplugin.validator_regsiter import register_ast_validators
    from osprey.worker.lib.sources_config import get_config_registry

    _write_classifiers_yaml(
        tmp_path,
        monkeypatch,
        {
            'classifiers': {
                # Healthy production-shaped http entry (inert by empty url).
                'engine-probe': dict(HTTP_SPEC),
                # Malformed shapes the parser — not the engine — must judge.
                'engine-null-entry': None,
                'engine-scalar-entry': 'not-a-mapping',
                'engine-list-entry': ['not', 'a', 'mapping'],
            }
        },
    )
    (tmp_path / 'main.sml').write_text(
        '\n'.join(
            [
                '# ClassifierScore engine probe (stand-alone, inert by construction).',
                'ProbeScore: Optional[float] = ClassifierScore(',
                "  classifier_id='engine-probe',",
                "  text='example post text',",
                '  when_all=[True],',
                ')',
                '',
            ]
        ),
        encoding='utf-8',
    )

    # Production-shaped surfaces (see the sibling probe test): stdlib
    # validators plus the config validator from the worker registry, whose
    # `classifiers` subkey this plugin module registered at import, and the
    # merged stdlib+plugin UDF registry. Sources.from_path loads the tmp
    # rules tree the same way worker boot does: main.sml + config/*.yaml.
    sources = Sources.from_path(tmp_path)
    validator_registry = ValidatorRegistry.from_validator_classes(
        {*register_ast_validators(), get_config_registry().get_validator()}
    )
    udf_registry = UDFRegistry.with_udfs(*register_stdlib_udfs(), *register_async_plugins.register_udfs())

    validated = validate_sources(sources, udf_registry=udf_registry, validator_registry=validator_registry)
    assert validated is not None

    with caplog.at_level(logging.ERROR, logger='udfs.classifiers.registry'):
        specs = registry.all_specs()
    assert set(specs) == {'engine-probe'}
    assert isinstance(specs['engine-probe'], HttpClassifierSpec)

    rejected_ids = set()
    for record in caplog.records:
        match = re.search(r"classifiers\.yaml entry '([^']+)' rejected and left inert", record.getMessage())
        if match:
            rejected_ids.add(match.group(1))
    assert rejected_ids == {'engine-null-entry', 'engine-scalar-entry', 'engine-list-entry'}
