"""Tests for ``udfs/hate_score.py`` (DynaBench R4 hate-speech scorer).

Covers the fail-open contract (guards, loader, dependency, saturation,
internal deadline, cancellation), score math and label semantics,
128-token truncation, single-count caller-owned outcome publication,
worker-owned admission slot lifecycle, the module import invariant
(torch blocked), the executor bridge, sibling-checkout rule/docs structure,
and — when ``models/`` is staged — real-checkpoint smoke fixtures.

The loader's factory is faked everywhere except the gated real-model class;
no test touches the network. Admission tests construct their OWN executor
instance and drain it before asserting, so late thread callbacks cannot
corrupt later tests.

Note on registration-surface tests: the sync ``register_plugins.py`` adaptor
was deleted (refactor: gevent sinks runtime + sync plugin adaptor removal);
``register_async_plugins.register_udfs()`` is the sole registration surface,
so the plan's "both lists" invariant is checked against that single list.
"""

import ast
import asyncio
import contextlib
import json
import math
import subprocess
import sys
import threading
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import udfs.hate_score as hate_score
from prometheus_client import REGISTRY
from udfs.hate_score import (
    _CLASS_TIMEOUT,
    _DEFAULT_SCORE_TIMEOUT,
    _DEFAULT_TORCH_THREADS,
    _LOCAL_MODEL_RETRY_SECONDS,
    _MAX_LENGTH_TOKENS,
    SkywatchHateScore,
    SkywatchHateScoreArguments,
    _ModelLoadError,
    _parse_score_timeout,
    _parse_torch_threads,
    _read_model_identity,
)

# ---------------------------------------------------------------------------
# Shared fixtures / helpers
# ---------------------------------------------------------------------------

FAKE_MODEL_DIR = '/tmp/fake-hate-model'

REPO_ROOT = Path(__file__).resolve().parents[3]
MODELS_DIR = REPO_ROOT / 'models'
MODEL_STAGED = (MODELS_DIR / 'dynabench-r4-target-v1' / 'model.safetensors').is_file() and (
    MODELS_DIR / 'dynabench-r4-target-v1' / 'config.json'
).is_file()
RULES_CHECKOUT = REPO_ROOT.parent / 'skywatch-osprey-rules'
POST_RULES_DIR = RULES_CHECKOUT / 'rules' / 'record' / 'post'

# Recorded against the pinned checkpoint (HF revision
# 391c99ab8b3f65beb77746a2cf6ddf1ddf9817e6) on 2026-11-16 with
# transformers 5.x CPU. Regenerate TOGETHER with the pinned digest when
# swapping checkpoints (see models/README.md refresh procedure). The
# 'he is a douchebag' value matches the canonical published `evaluate`
# toxicity example (0.8564).
_SMOKE_EXPECTED = {
    'women are worthless and should not be allowed to work': 0.999757,
    'he is a douchebag': 0.856369,
    'I really love spending time with my family on weekends.': 0.000145,
    'Saying cruel things about people because of their ethnicity is wrong and I condemn it.': 0.000148,
}
_SMOKE_HATEFUL = 'women are worthless and should not be allowed to work'
_SMOKE_BENIGN = 'I really love spending time with my family on weekends.'


def _mock_args(text='Some post text', when_all=None):
    args = MagicMock(spec=SkywatchHateScoreArguments)
    args.text = text
    args.when_all = when_all if when_all is not None else [True]
    return args


def _make_udf(model_dir=FAKE_MODEL_DIR, sha256=None, threads=None, positive_index=None, score_timeout=None):
    with patch('udfs.hate_score.CONFIG.instance') as mock_config:
        cfg = mock_config.return_value

        def get_optional_str(key):
            if key == 'OSPREY_HATE_LOCAL_MODEL_DIR':
                return model_dir
            if key == 'OSPREY_HATE_LOCAL_SHA256':
                return sha256
            return None

        def get_int(key, default=None):
            if key == 'OSPREY_HATE_LOCAL_TORCH_THREADS':
                return threads if threads is not None else default
            if key == 'OSPREY_HATE_POSITIVE_INDEX':
                return positive_index if positive_index is not None else default
            return default

        def get_float(key, default=None):
            if key == 'OSPREY_HATE_LOCAL_SCORE_TIMEOUT':
                return score_timeout if score_timeout is not None else default
            return default

        cfg.get_optional_str.side_effect = get_optional_str
        cfg.get_int.side_effect = get_int
        cfg.get_float.side_effect = get_float

        udf = SkywatchHateScore(MagicMock(), _mock_args())
    return udf


def _count(sample: str, labels=None) -> float:
    value = REGISTRY.get_sample_value(sample, labels)
    return 0.0 if value is None else value


def _evaluations(outcome: str) -> float:
    return _count('osprey_hate_score_evaluations_total', {'outcome': outcome})


def _score_histogram_count() -> float:
    return _count('osprey_hate_score_count')


def _duration_histogram_count() -> float:
    return _count('osprey_hate_score_inference_duration_seconds_count')


def _gauge() -> float:
    value = REGISTRY.get_sample_value('osprey_hate_score_model_loaded')
    return 0.0 if value is None else value


class FakeClock:
    def __init__(self, now=1000.0, step=0.0):
        self.now = now
        self.step = step

    def __call__(self):
        value = self.now
        self.now += self.step
        return value

    def advance(self, seconds):
        self.now += seconds


@pytest.fixture(autouse=True)
def _isolate_module_state(monkeypatch):
    """Reset ALL process-global state the UDF owns for each test.

    The cached model, the failed-load timestamp/outcome, the one-time
    dependency-warning flag, and the admission counter are module-level;
    without resetting them an earlier test's state would leak into later
    tests. Admission tests own their executors and drain them themselves.
    """
    monkeypatch.setattr(hate_score, '_MODEL', None)
    monkeypatch.setattr(hate_score, '_MODEL_LOAD_FAILED_AT', None)
    monkeypatch.setattr(hate_score, '_LAST_LOAD_OUTCOME', None)
    monkeypatch.setattr(hate_score, '_DEPENDENCY_WARNED', False)
    hate_score._reset_admission()
    yield
    hate_score._reset_admission()


@pytest.fixture
def clock(monkeypatch):
    """Injectable clock wired into the module's _now indirection."""
    fake = FakeClock(step=0.02)
    monkeypatch.setattr(hate_score, '_now', fake)
    return fake


async def _wait_until(predicate, timeout=5.0, interval=0.01):
    """Event-driven polling wait so admission tests never sleep fixed
    amounts. Must yield to the event loop (await asyncio.sleep), never
    block it — the coroutines under test are scheduled on this loop."""
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(interval)
    return False


class _GatedModel:
    """Fake model whose score() blocks until released — the sequencing
    primitive for admission tests. The wait is bounded so a failed test
    cannot wedge an executor thread forever."""

    def __init__(self):
        self.started = threading.Event()
        self.release = threading.Event()
        self.score_calls: list = []

    def score(self, text):
        self.score_calls.append(text)
        self.started.set()
        self.release.wait(timeout=10)
        return 0.42


class _FakeModel:
    def __init__(self, score=0.42):
        self.score_value = score
        self.calls: list = []

    def score(self, text):
        self.calls.append(text)
        return self.score_value


@contextlib.contextmanager
def _own_executor(monkeypatch, name='hate-test'):
    """A test-owned single-worker executor patched in as _HATE_EXECUTOR,
    always drained on exit so late thread callbacks cannot leak."""
    from concurrent.futures import ThreadPoolExecutor

    executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix=name)
    monkeypatch.setattr(hate_score, '_HATE_EXECUTOR', executor)
    try:
        yield executor
    finally:
        executor.shutdown(wait=True)


async def _through_runtime(udf, args):
    """Invoke the UDF the way the runtime does: wrapped in
    asyncio.timeout(type(udf).timeout) (executor.py converts outer timeout
    expiry into NodeErrorInfo/Err — the failure mode admission control
    exists to prevent)."""
    async with asyncio.timeout(type(udf).timeout):
        return await udf.async_execute(MagicMock(), args)


# ---------------------------------------------------------------------------
# Score math + label semantics (AC.3)
# ---------------------------------------------------------------------------


def _tiny_bert_classifier(seed=0, bias=None):
    """A deterministic-content tiny classifier: random seeded encoder, and
    when ``bias`` is given a zeroed classifier weight so logits == bias."""
    import torch
    from transformers import BertConfig, BertForSequenceClassification

    torch.manual_seed(seed)
    config = BertConfig(
        vocab_size=32,
        hidden_size=32,
        num_hidden_layers=2,
        num_attention_heads=4,
        intermediate_size=64,
        max_position_embeddings=512,
        num_labels=2,
        id2label={0: 'nothate', 1: 'hate'},
    )
    model = BertForSequenceClassification(config)
    if bias is not None:
        with torch.no_grad():
            model.classifier.weight.zero_()
            model.classifier.bias.copy_(torch.tensor(bias, dtype=torch.float32))
    model.eval()
    return model


def _tiny_tokenizer():
    from tokenizers import Tokenizer, pre_tokenizers
    from tokenizers import models as tokenizers_models
    from transformers import PreTrainedTokenizerFast

    word_level = tokenizers_models.WordLevel(
        vocab={'[PAD]': 0, '[UNK]': 1, 'spam': 2, 'nice': 3, 'title': 4}, unk_token='[UNK]'
    )
    tokenizer_object = Tokenizer(word_level)
    # Whitespace pre-tokenization is required: a raw WordLevel tokenizer
    # treats the whole string as one chunk (all [UNK]) and would never
    # exercise the 128-token truncation boundary.
    tokenizer_object.pre_tokenizer = pre_tokenizers.Whitespace()
    return PreTrainedTokenizerFast(
        tokenizer_object=tokenizer_object,
        pad_token='[PAD]',
        unk_token='[UNK]',
    )


class TestScoreMath:
    async def test_zero_bias_gives_half(self):
        import torch

        wrapped = hate_score._LocalHateModel(
            tokenizer=_tiny_tokenizer(), model=_tiny_bert_classifier(bias=[0.0, 0.0]), torch_mod=torch, positive_index=1
        )
        score = wrapped.score('spam nice title')
        assert score == pytest.approx(0.5)

    async def test_positive_bias_gives_near_one(self):
        import torch

        wrapped = hate_score._LocalHateModel(
            tokenizer=_tiny_tokenizer(), model=_tiny_bert_classifier(bias=[0.0, 6.0]), torch_mod=torch, positive_index=1
        )
        score = wrapped.score('spam nice title')
        # softmax([0, 6])[1] = e^6 / (1 + e^6)
        expected = math.exp(6.0) / (1.0 + math.exp(6.0))
        assert score == pytest.approx(expected, rel=1e-6)
        assert 0.0 <= score <= 1.0

    async def test_monotonicity_in_logit_gap(self):
        import torch

        low = hate_score._LocalHateModel(
            tokenizer=_tiny_tokenizer(), model=_tiny_bert_classifier(bias=[0.0, 2.0]), torch_mod=torch, positive_index=1
        )
        high = hate_score._LocalHateModel(
            tokenizer=_tiny_tokenizer(), model=_tiny_bert_classifier(bias=[0.0, 6.0]), torch_mod=torch, positive_index=1
        )
        text = 'spam nice title'
        assert high.score(text) > low.score(text) > 0.0

    async def test_positive_index_selects_the_right_column(self):
        import torch

        model = _tiny_bert_classifier(bias=[0.0, 6.0])
        hate_col = hate_score._LocalHateModel(
            tokenizer=_tiny_tokenizer(), model=model, torch_mod=torch, positive_index=1
        )
        other_col = hate_score._LocalHateModel(
            tokenizer=_tiny_tokenizer(), model=model, torch_mod=torch, positive_index=0
        )
        score = hate_col.score('spam nice title')
        assert other_col.score('spam nice title') == pytest.approx(1.0 - score, abs=1e-6)


def _make_model_dir(tmp_path, config=None, weight='model.safetensors', tokenizer_payload='fast'):
    """Fabricate a directory that satisfies (or deliberately violates) the
    checkpoint validator's file-shape contract."""
    d = tmp_path / 'model'
    d.mkdir(exist_ok=True)
    (d / 'config.json').write_text(json.dumps(config if config is not None else {}))
    (d / 'tokenizer_config.json').write_text('{}')
    if tokenizer_payload == 'fast':
        (d / 'tokenizer.json').write_text('{}')
    elif tokenizer_payload == 'legacy':
        (d / 'vocab.json').write_text('{}')
        (d / 'merges.txt').write_text('')
    elif tokenizer_payload == 'wordpiece':
        (d / 'vocab.txt').write_text('[PAD]\n[UNK]\n')
    if weight is not None:
        (d / weight).write_bytes(b'\x00\x01')
    return d


class TestCheckpointLabelSemantics:
    """The validator derives the label count from ``id2label`` — this config
    family carries no literal ``num_labels`` (the real R4 config ships
    ``_num_labels``/``id2label``)."""

    async def test_real_r4_config_shape(self, tmp_path):
        d = _make_model_dir(
            tmp_path,
            config={'architectures': ['RobertaForSequenceClassification'], 'id2label': {'0': 'nothate', '1': 'hate'}},
        )
        identity = _read_model_identity(str(d), positive_index=1)
        assert identity.label_count == 2
        assert identity.positive_index == 1

    async def test_generic_label_n_shape(self, tmp_path):
        d = _make_model_dir(tmp_path, config={'id2label': {'0': 'LABEL_0', '1': 'LABEL_1'}})
        identity = _read_model_identity(str(d), positive_index=0)
        assert identity.label_count == 2

    async def test_three_labels_accepts_index_two(self, tmp_path):
        d = _make_model_dir(tmp_path, config={'id2label': {'0': 'a', '1': 'b', '2': 'c'}})
        identity = _read_model_identity(str(d), positive_index=2)
        assert identity.label_count == 3

    async def test_invalid_positive_index_fails_open(self, tmp_path):
        d = _make_model_dir(tmp_path, config={'id2label': {'0': 'nothate', '1': 'hate'}})
        with pytest.raises(_ModelLoadError):
            _read_model_identity(str(d), positive_index=2)
        with pytest.raises(_ModelLoadError):
            _read_model_identity(str(d), positive_index=-1)

    async def test_boolean_positive_index_fails_open(self, tmp_path):
        d = _make_model_dir(tmp_path, config={'id2label': {'0': 'nothate', '1': 'hate'}})
        with pytest.raises(_ModelLoadError):
            _read_model_identity(str(d), positive_index=True)

    async def test_missing_id2label_fails_open(self, tmp_path):
        d = _make_model_dir(tmp_path, config={'_num_labels': 2})
        with pytest.raises(_ModelLoadError):
            _read_model_identity(str(d), positive_index=1)

    async def test_missing_file_fails_open(self, tmp_path):
        d = _make_model_dir(tmp_path, config={'id2label': {'0': 'a', '1': 'b'}})
        (d / 'config.json').unlink()
        with pytest.raises(_ModelLoadError):
            _read_model_identity(str(d), positive_index=1)

    async def test_missing_tokenizer_payload_fails_open(self, tmp_path):
        d = _make_model_dir(
            tmp_path,
            config={'id2label': {'0': 'a', '1': 'b'}},
            tokenizer_payload=None,
        )
        with pytest.raises(_ModelLoadError):
            _read_model_identity(str(d), positive_index=1)

    async def test_legacy_tokenizer_payload_accepted(self, tmp_path):
        d = _make_model_dir(
            tmp_path,
            config={'id2label': {'0': 'a', '1': 'b'}},
            tokenizer_payload='legacy',
        )
        identity = _read_model_identity(str(d), positive_index=1)
        assert identity.label_count == 2

    async def test_zero_weight_files_fail_open(self, tmp_path):
        d = _make_model_dir(
            tmp_path,
            config={'id2label': {'0': 'a', '1': 'b'}},
            weight=None,
        )
        with pytest.raises(_ModelLoadError):
            _read_model_identity(str(d), positive_index=1)

    async def test_two_weight_files_fail_open(self, tmp_path):
        d = _make_model_dir(
            tmp_path,
            config={'id2label': {'0': 'a', '1': 'b'}},
            weight='model.safetensors',
        )
        (d / 'pytorch_model.bin').write_bytes(b'\x00')
        with pytest.raises(_ModelLoadError):
            _read_model_identity(str(d), positive_index=1)

    async def test_bad_json_fails_open(self, tmp_path):
        d = _make_model_dir(tmp_path, config={'id2label': {'0': 'a', '1': 'b'}})
        (d / 'config.json').write_text('{not json')
        with pytest.raises(_ModelLoadError):
            _read_model_identity(str(d), positive_index=1)

    async def test_sha256_mismatch_and_match(self, tmp_path):
        import hashlib

        d = _make_model_dir(tmp_path, config={'id2label': {'0': 'a', '1': 'b'}})
        actual = hashlib.sha256((d / 'model.safetensors').read_bytes()).hexdigest()
        with pytest.raises(_ModelLoadError):
            _read_model_identity(str(d), expected_sha256='0' * 64, positive_index=1)
        identity = _read_model_identity(str(d), expected_sha256=actual, positive_index=1)
        assert identity.label_count == 2


# ---------------------------------------------------------------------------
# Config parsing
# ---------------------------------------------------------------------------


class TestConfigParsing:
    async def test_threads_valid_passthrough_and_clamp(self):
        assert _parse_torch_threads(1) == 1
        assert _parse_torch_threads(64) >= 1

    async def test_threads_invalid_uses_default(self):
        assert _parse_torch_threads(None) == 4
        assert _parse_torch_threads(0) == 4
        assert _parse_torch_threads(True) == 4


class TestScoreTimeoutValidation:
    @pytest.mark.parametrize(
        'value',
        [float('nan'), float('inf'), float('-inf'), 0, -1, -0.5, 60, 61, 10**6, True, '30'],
    )
    async def test_invalid_values_fall_back_to_default(self, value, caplog):
        with caplog.at_level('WARNING', logger='udfs.hate_score'):
            assert _parse_score_timeout(value) == _DEFAULT_SCORE_TIMEOUT
        assert any('OSPREY_HATE_LOCAL_SCORE_TIMEOUT' in r.message for r in caplog.records)

    @pytest.mark.parametrize('value', [45, 45.5, 0.5, 59.9])
    async def test_valid_values_pass_through(self, value):
        assert _parse_score_timeout(value) == float(value)

    async def test_default_constant_sits_below_class_timeout(self):
        assert 0 < _DEFAULT_SCORE_TIMEOUT < _CLASS_TIMEOUT

    async def test_udf_config_invalid_timeout_uses_default(self):
        udf = _make_udf(score_timeout=float('nan'))
        assert udf.score_timeout == _DEFAULT_SCORE_TIMEOUT

    async def test_udf_config_valid_timeout_used(self):
        udf = _make_udf(score_timeout=45)
        assert udf.score_timeout == 45.0


class TestConfigIndependence:
    """Each optional config field parses independently (review finding): one
    getter conversion failure must fall back to that field's default only —
    never skip the remaining fields. The positive index is
    label-semantics-critical: a malformed TORCH_THREADS value must not
    silently drop a configured POSITIVE_INDEX (label-inversion hazard on a
    swapped checkpoint)."""

    async def test_one_malformed_field_does_not_skip_others(self):
        with patch('udfs.hate_score.CONFIG.instance') as mock_config:
            cfg = mock_config.return_value

            def get_optional_str(key):
                if key == 'OSPREY_HATE_LOCAL_MODEL_DIR':
                    return FAKE_MODEL_DIR
                return None

            def get_int(key, default=None):
                if key == 'OSPREY_HATE_LOCAL_TORCH_THREADS':
                    # Matches the real Config accessor's conversion failure
                    # for a non-numeric string (raised BEFORE the parse
                    # helpers can apply their fallbacks).
                    raise TypeError('could not convert value')
                if key == 'OSPREY_HATE_POSITIVE_INDEX':
                    return 0
                return default

            def get_float(key, default=None):
                if key == 'OSPREY_HATE_LOCAL_SCORE_TIMEOUT':
                    return 45
                return default

            cfg.get_optional_str.side_effect = get_optional_str
            cfg.get_int.side_effect = get_int
            cfg.get_float.side_effect = get_float

            udf = SkywatchHateScore(MagicMock(), _mock_args())

        assert udf.model_dir == FAKE_MODEL_DIR
        assert udf.torch_threads == _DEFAULT_TORCH_THREADS, 'malformed threads must fall back to the default'
        assert udf.positive_index == 0, 'configured positive index must survive the threads failure'
        assert udf.score_timeout == 45.0, 'configured score timeout must survive the threads failure'

    async def test_config_instance_failure_leaves_safe_defaults(self):
        with patch('udfs.hate_score.CONFIG.instance', side_effect=RuntimeError('boom')):
            udf = SkywatchHateScore(MagicMock(), _mock_args())
        assert udf.model_dir is None, 'unreadable config must leave the UDF a no-op'
        assert udf.positive_index == 1
        assert udf.score_timeout == _DEFAULT_SCORE_TIMEOUT


# ---------------------------------------------------------------------------
# Guard behavior (AC.2) — short-circuit before admission/executor
# ---------------------------------------------------------------------------


def test_worker_execute_fails_open_when_model_dir_unconfigured(monkeypatch: pytest.MonkeyPatch) -> None:
    load_model = MagicMock()
    monkeypatch.setattr(hate_score, '_get_loaded_model', load_model)

    result = hate_score._worker_execute(_make_udf(model_dir=None), 'hello')

    assert result == (hate_score.OUTCOME_SKIPPED_UNCONFIGURED, None, None)
    load_model.assert_not_called()


class TestGuardBehavior:
    async def test_unconfigured_returns_none(self, monkeypatch):
        calls = []
        monkeypatch.setattr(hate_score, '_build_model', lambda *a, **k: calls.append(1))
        before = _evaluations('skipped_unconfigured')
        udf = _make_udf(model_dir=None)
        result = await udf.async_execute(MagicMock(), _mock_args(text='hello'))
        assert result is None
        assert _evaluations('skipped_unconfigured') - before == 1
        assert not calls, 'factory must never be called when unconfigured'
        assert hate_score._IN_FLIGHT == 0

    async def test_empty_text_returns_none(self, monkeypatch):
        calls = []
        monkeypatch.setattr(hate_score, '_build_model', lambda *a, **k: calls.append(1))
        before = _evaluations('skipped_empty_text')
        udf = _make_udf()
        result = await udf.async_execute(MagicMock(), _mock_args(text=''))
        assert result is None
        assert _evaluations('skipped_empty_text') - before == 1
        assert not calls
        assert hate_score._IN_FLIGHT == 0

    async def test_when_all_false_returns_none(self, monkeypatch):
        calls = []
        monkeypatch.setattr(hate_score, '_build_model', lambda *a, **k: calls.append(1))
        before = _evaluations('skipped_when_all_false')
        udf = _make_udf()
        result = await udf.async_execute(MagicMock(), _mock_args(text='hello', when_all=[True, False]))
        assert result is None
        assert _evaluations('skipped_when_all_false') - before == 1
        assert not calls
        assert hate_score._IN_FLIGHT == 0


# ---------------------------------------------------------------------------
# Admission control: worker-owned slot lifecycle (AC.2)
# ---------------------------------------------------------------------------


class TestAdmission:
    async def test_overload_sequence_admits_two_and_fails_open_beyond(self, monkeypatch):
        """Explicit capacity-2 sequence: A runs, B queues, C overloads
        immediately; releasing A frees one slot so D is admitted while B is
        still running; draining recovers full capacity."""
        hate_score._reset_admission()
        udf = _make_udf()
        udf.score_timeout = 10.0

        gates: list = []
        loader_mode = {'mode': 'gated'}

        def fake_loader(model_dir, threads, positive_index, expected_sha256):
            if loader_mode['mode'] == 'fast':
                return _FakeModel(0.42), None
            gate = _GatedModel()
            gates.append(gate)
            return gate, None

        monkeypatch.setattr(hate_score, '_get_loaded_model', fake_loader)

        async def call(text):
            return await udf.async_execute(MagicMock(), _mock_args(text=text))

        with _own_executor(monkeypatch, 'hate-adm') as executor:
            try:
                # (1) A admitted: runs (slot 1 occupied)
                asyncio.create_task(call('a'))
                assert await _wait_until(lambda: gates and gates[0].started.is_set()), 'A never started'

                # (2) B admitted: queued (slot 2 occupied)
                task_b = asyncio.create_task(call('b'))
                assert await _wait_until(lambda: hate_score._IN_FLIGHT == 2), 'B never acquired slot 2'
                assert not task_b.done(), 'B must be queued behind A, not finished'

                # (3) C overloads immediately — no third slot, no executor work
                before_overload = _evaluations('skipped_overloaded')
                result_c = await call('c')
                assert result_c is None
                assert _evaluations('skipped_overloaded') - before_overload == 1
                assert hate_score._IN_FLIGHT == 2
                # gates only grows when a wrapper RUNS: A has run (1); B is
                # queued so its wrapper hasn't run; C must never run.
                assert len(gates) == 1, 'B must still be queued and C must never reach the executor'

                # (4) release A: its wrapper completes (slot frees, B's queued
                # wrapper starts running), so D is admitted and queues while
                # B is still running
                gates[0].release.set()
                assert await _wait_until(
                    lambda: hate_score._IN_FLIGHT == 1 and len(gates) >= 2 and gates[1].started.is_set()
                ), 'A slot never freed / B wrapper never started'
                task_d = asyncio.create_task(call('d'))
                assert await _wait_until(lambda: hate_score._IN_FLIGHT == 2), 'D never admitted'
                assert not task_d.done(), 'D must be queued while B runs'
                assert len(gates) == 2, 'D wrapper must not run before B drains'

                # (5) drain B: D runs, full capacity returns
                gates[1].release.set()
                result_b = await asyncio.wait_for(task_b, timeout=10)
                assert result_b == pytest.approx(0.42)
                assert await _wait_until(lambda: len(gates) >= 3 and gates[2].started.is_set()), 'D wrapper never ran'
                gates[2].release.set()
                result_d = await asyncio.wait_for(task_d, timeout=10)
                assert result_d == pytest.approx(0.42)

                # recovery: a further submission scores normally
                loader_mode['mode'] = 'fast'
                result_e = await asyncio.wait_for(call('e'), timeout=10)
                assert result_e == pytest.approx(0.42)
                assert hate_score._IN_FLIGHT == 0
            finally:
                for gate in gates:
                    gate.release.set()
            executor.shutdown(wait=True)


class TestAdmissionLifecycle:
    """Cancellation/timeout slot semantics at capacity 2: every overload
    probe requires BOTH slots occupied (A running + B queued)."""

    def _fill_two_slots(self, udf, monkeypatch):
        """A running (gated) + B queued (gated). Returns (task_a, task_b, gates)."""
        gates: list = []

        def fake_loader(model_dir, threads, positive_index, expected_sha256):
            gate = _GatedModel()
            gates.append(gate)
            return gate, None

        monkeypatch.setattr(hate_score, '_get_loaded_model', fake_loader)

        async def call(text):
            return await udf.async_execute(MagicMock(), _mock_args(text=text))

        async def run():
            task_a = asyncio.create_task(call('a'))
            assert await _wait_until(lambda: gates and gates[0].started.is_set()), 'A never started'
            task_b = asyncio.create_task(call('b'))
            assert await _wait_until(lambda: hate_score._IN_FLIGHT == 2), 'B never queued'
            return task_a, task_b, gates, call

        return run()

    async def test_timed_out_caller_keeps_slot_until_thread_finishes(self, monkeypatch):
        """(a) A's await times out (shield fires) but A's slot stays occupied
        until A's thread callable finishes; capacity returns only after the
        drain. (d/e) exactly one inference_timeout per timed-out call and the
        late score never enters the histogram."""
        hate_score._reset_admission()
        udf = _make_udf()
        udf.score_timeout = 0.25
        histogram_before = _score_histogram_count()
        duration_before = _duration_histogram_count()
        timeout_before = _evaluations('inference_timeout')
        score_before = _evaluations('score')

        with _own_executor(monkeypatch, 'hate-lifecycle-a') as executor:
            gates: list = []
            try:
                task_a, task_b, gates, call = await self._fill_two_slots(udf, monkeypatch)

                # Both internal deadlines expire while the threads are gated.
                assert await task_a is None
                assert await task_b is None
                assert _evaluations('inference_timeout') - timeout_before == 2

                # Overload probe: both slots STILL held (threads not done).
                before = _evaluations('skipped_overloaded')
                assert await call('c') is None
                assert _evaluations('skipped_overloaded') - before == 1
                assert hate_score._IN_FLIGHT == 2

                # Release A only: its wrapper finishes late (result
                # discarded), the slot frees, and B's queued wrapper starts.
                gates[0].release.set()
                assert await _wait_until(lambda: len(gates) >= 2 and gates[1].started.is_set()), (
                    'late A never freed its slot / B wrapper never started'
                )
                assert hate_score._IN_FLIGHT == 1, 'B must hold the only remaining slot'

                # Drain B (its caller already timed out; the wrapper result is
                # discarded), then full capacity returns.
                gates[1].release.set()
                assert await _wait_until(lambda: hate_score._IN_FLIGHT == 0), 'B wrapper never drained'

                # (e) A and B's late results were discarded: no score outcome
                # and no histogram observations before D runs.
                assert _evaluations('score') - score_before == 0
                assert _score_histogram_count() == histogram_before
                assert _duration_histogram_count() == duration_before

                fast_model = _FakeModel(0.42)
                monkeypatch.setattr(hate_score, '_get_loaded_model', lambda *a, **k: (fast_model, None))
                assert await asyncio.wait_for(call('d'), timeout=10) == pytest.approx(0.42)

                # (d) totals: exactly one published outcome per non-cancelled
                # execution (A: inference_timeout, B: inference_timeout,
                # C: skipped_overloaded, D: score); the two late threads
                # added none.
                gates[1].release.set()
                executor.shutdown(wait=True)
                assert hate_score._IN_FLIGHT == 0
                assert _evaluations('inference_timeout') - timeout_before == 2
                assert _evaluations('score') - score_before == 1
            finally:
                for gate in gates:
                    gate.release.set()

    async def test_cancelled_running_caller_keeps_slot_until_thread_finishes(self, monkeypatch):
        """(b) cancelling a RUNNING caller leaves its slot held until the
        thread finishes; the cancelled call publishes NO outcome."""
        hate_score._reset_admission()
        udf = _make_udf()
        udf.score_timeout = 10.0
        total_before = sum(
            _evaluations(o)
            for o in (
                'score',
                'skipped_unconfigured',
                'skipped_empty_text',
                'skipped_when_all_false',
                'skipped_overloaded',
                'inference_timeout',
                'model_load_failed',
                'dependency_missing',
                'inference_error',
            )
        )
        histogram_before = _score_histogram_count()

        with _own_executor(monkeypatch, 'hate-lifecycle-b') as executor:
            gates: list = []
            try:
                task_a, _task_b, gates, call = await self._fill_two_slots(udf, monkeypatch)

                task_a.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task_a
                assert task_a.cancelled()

                # Slot still held: probe overloads.
                before = _evaluations('skipped_overloaded')
                assert await call('c') is None
                assert _evaluations('skipped_overloaded') - before == 1
                assert hate_score._IN_FLIGHT == 2

                # Drain both gated wrappers: cancelled A's slot frees only
                # when its thread finishes; B (queued) then runs and returns
                # its score to its own still-live caller.
                gates[0].release.set()
                assert await _wait_until(lambda: len(gates) >= 2 and gates[1].started.is_set()), 'A never drained'
                gates[1].release.set()
                result_b = await asyncio.wait_for(_task_b, timeout=10)
                assert result_b == pytest.approx(0.42)
                assert await _wait_until(lambda: hate_score._IN_FLIGHT == 0), 'slots never drained'

                fast_model = _FakeModel(0.42)
                monkeypatch.setattr(hate_score, '_get_loaded_model', lambda *a, **k: (fast_model, None))
                assert await asyncio.wait_for(call('d'), timeout=10) == pytest.approx(0.42)

                # The cancelled call published nothing; the late thread result
                # was discarded (D's score is the only published score).
                total_after = sum(
                    _evaluations(o)
                    for o in (
                        'score',
                        'skipped_unconfigured',
                        'skipped_empty_text',
                        'skipped_when_all_false',
                        'skipped_overloaded',
                        'inference_timeout',
                        'model_load_failed',
                        'dependency_missing',
                        'inference_error',
                    )
                )
                # C contributed skipped_overloaded (1); B's live caller
                # scored (1); D scored (1); cancelled A contributed 0.
                assert total_after - total_before == 3
                assert _score_histogram_count() - histogram_before == 2

                executor.shutdown(wait=True)
            finally:
                for gate in gates:
                    gate.release.set()

    async def test_cancelled_queued_caller_keeps_slot_until_queued_work_runs(self, monkeypatch):
        """(c) cancelling a QUEUED caller leaves its slot held until the
        queued work runs to completion after A drains."""
        hate_score._reset_admission()
        udf = _make_udf()
        udf.score_timeout = 10.0
        overload_before = _evaluations('skipped_overloaded')
        histogram_before = _score_histogram_count()

        with _own_executor(monkeypatch, 'hate-lifecycle-c') as executor:
            gates: list = []
            try:
                task_a, task_b, gates, call = await self._fill_two_slots(udf, monkeypatch)

                task_b.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task_b
                assert task_b.cancelled()

                # Both slots still held (A running, B's queued work pending).
                assert await call('c') is None
                assert _evaluations('skipped_overloaded') - overload_before == 1
                assert hate_score._IN_FLIGHT == 2

                # Release A: B's queued work now RUNS to completion and only
                # then frees its slot (a cancelled caller's wrapper still runs).
                gates[0].release.set()
                assert await _wait_until(lambda: len(gates) >= 2 and gates[1].started.is_set()), (
                    'B wrapper never started'
                )
                gates[1].release.set()
                assert await _wait_until(lambda: hate_score._IN_FLIGHT == 0), 'B queued work never drained'

                fast_model = _FakeModel(0.42)
                monkeypatch.setattr(hate_score, '_get_loaded_model', lambda *a, **k: (fast_model, None))
                assert await asyncio.wait_for(call('d'), timeout=10) == pytest.approx(0.42)
                # A (live caller) and D each published a score; cancelled B's
                # late wrapper result was discarded.
                assert _score_histogram_count() - histogram_before == 2

                executor.shutdown(wait=True)
            finally:
                for gate in gates:
                    gate.release.set()


async def test_inference_timeout_fails_open(monkeypatch):
    """Fake inference exceeding OSPREY_HATE_LOCAL_SCORE_TIMEOUT ⇒ None +
    inference_timeout, no exception to the runtime."""
    hate_score._reset_admission()
    udf = _make_udf()
    udf.score_timeout = 0.15
    before = _evaluations('inference_timeout')

    slow_model = _GatedModel()  # release.wait(10) >> deadline
    monkeypatch.setattr(hate_score, '_get_loaded_model', lambda *a, **k: (slow_model, None))

    with _own_executor(monkeypatch, 'hate-timeout'):
        try:
            task = asyncio.create_task(udf.async_execute(MagicMock(), _mock_args(text='hello')))
            result = await asyncio.wait_for(task, timeout=5)
            assert result is None
            assert _evaluations('inference_timeout') - before == 1
            assert slow_model.started.is_set(), 'thread work must have started before timeout'
        finally:
            slow_model.release.set()


# ---------------------------------------------------------------------------
# Loader contract (AC.2/AC.6)
# ---------------------------------------------------------------------------


class TestLoader:
    async def test_success_caches_model(self, monkeypatch):
        calls = []
        model = _FakeModel(0.42)

        def factory(model_dir, threads, positive_index, expected_sha256=None):
            calls.append({'model_dir': model_dir, 'threads': threads, 'positive_index': positive_index})
            return model

        monkeypatch.setattr(hate_score, '_build_model', factory)
        first = hate_score._get_loaded_model(FAKE_MODEL_DIR, 2, 1, None)
        second = hate_score._get_loaded_model(FAKE_MODEL_DIR, 2, 1, None)
        assert first == (model, None)
        assert second == (model, None)
        assert len(calls) == 1, 'model must be cached after first load'
        assert _gauge() == 1.0
        assert calls[0] == {'model_dir': FAKE_MODEL_DIR, 'threads': 2, 'positive_index': 1}

    async def test_load_failure_fails_open_with_retry_suppression(self, monkeypatch, clock):
        calls = []

        def factory(*a, **k):
            calls.append(1)
            raise _ModelLoadError('checkpoint file missing: config.json')

        monkeypatch.setattr(hate_score, '_build_model', factory)
        first = hate_score._get_loaded_model(FAKE_MODEL_DIR, 2, 1, None)
        assert first == (None, 'model_load_failed')
        assert _gauge() == 0.0

        # Within the suppression window: cached failure, no retry.
        second = hate_score._get_loaded_model(FAKE_MODEL_DIR, 2, 1, None)
        assert second == (None, 'model_load_failed')
        assert len(calls) == 1

        # After the window: retried exactly once.
        clock.advance(_LOCAL_MODEL_RETRY_SECONDS + 1)
        third = hate_score._get_loaded_model(FAKE_MODEL_DIR, 2, 1, None)
        assert third == (None, 'model_load_failed')
        assert len(calls) == 2

    async def test_success_after_prior_failure_rearms(self, monkeypatch, clock):
        calls = []
        model = _FakeModel(0.42)

        def factory(*a, **k):
            calls.append(1)
            if len(calls) == 1:
                raise _ModelLoadError('bad')
            return model

        monkeypatch.setattr(hate_score, '_build_model', factory)
        assert hate_score._get_loaded_model(FAKE_MODEL_DIR, 2, 1, None) == (None, 'model_load_failed')
        clock.advance(_LOCAL_MODEL_RETRY_SECONDS + 1)
        assert hate_score._get_loaded_model(FAKE_MODEL_DIR, 2, 1, None) == (model, None)
        assert hate_score._get_loaded_model(FAKE_MODEL_DIR, 2, 1, None) == (model, None)
        assert len(calls) == 2
        assert _gauge() == 1.0

    async def test_torch_missing_dependency_missing(self, monkeypatch, caplog):
        def factory(*a, **k):
            raise ImportError('torch blocked for test')

        monkeypatch.setattr(hate_score, '_build_model', factory)
        with caplog.at_level('WARNING', logger='udfs.hate_score'):
            outcome = hate_score._get_loaded_model(FAKE_MODEL_DIR, 2, 1, None)
            assert outcome == (None, 'dependency_missing')
            assert _gauge() == 0.0

            messages = [r.message for r in caplog.records]
            assert sum('torch/transformers unavailable' in m for m in messages) == 1, (
                'dependency warning must fire exactly once'
            )
            assert all('blocked for test' not in m for m in messages), 'log must not quote exception text'

            # Second failing call: suppressed retry AND no new warning.
            caplog.clear()
            assert hate_score._get_loaded_model(FAKE_MODEL_DIR, 2, 1, None) == (None, 'dependency_missing')
            messages = [r.message for r in caplog.records]
            assert sum('torch/transformers unavailable' in m for m in messages) == 0

    async def test_unexpected_load_exception_fails_open_type_only(self, monkeypatch, caplog):
        def factory(*a, **k):
            raise RuntimeError('secret /filesystem/path content boom')

        monkeypatch.setattr(hate_score, '_build_model', factory)
        with caplog.at_level('WARNING', logger='udfs.hate_score'):
            assert hate_score._get_loaded_model(FAKE_MODEL_DIR, 2, 1, None) == (None, 'model_load_failed')
            messages = [r.message for r in caplog.records]
            assert any('exception=RuntimeError' in m for m in messages)
            assert all('secret' not in m and 'boom' not in m for m in messages)

    async def test_sha256_mismatch_fails_open_via_loader(self, monkeypatch, tmp_path):
        """End-to-end loader path over a real (tiny) checkpoint dir with a
        wrong configured digest."""
        d = _make_model_dir(tmp_path, config={'id2label': {'0': 'nothate', '1': 'hate'}})
        # _build_model runs for real; the validator rejects the digest first.
        outcome = hate_score._get_loaded_model(str(d), 1, 1, 'f' * 64)
        assert outcome == (None, 'model_load_failed')
        assert _gauge() == 0.0

    async def test_incomplete_checkpoint_fails_open(self, tmp_path):
        """Review finding: transformers silently RE-INITIALIZES missing
        weight keys, so a structurally valid but incomplete checkpoint would
        otherwise load and fabricate random scores. The loader must reject
        it (model_load_failed, gauge 0) instead of caching it."""
        from transformers import BertForSequenceClassification

        hate_score._reset_admission()
        d = _build_tiny_checkpoint(tmp_path)
        # Strip the classifier head from the safetensors file: the file stays
        # loadable, but trained tensors are absent.
        model = BertForSequenceClassification.from_pretrained(str(d))
        stripped = {k: v for k, v in model.state_dict().items() if not k.startswith('classifier.')}
        assert any(k.startswith('classifier.') for k in model.state_dict()), 'fixture must have a head to strip'
        model.save_pretrained(str(d), state_dict=stripped)

        with pytest.raises(_ModelLoadError):
            hate_score._build_model(str(d), threads=1, positive_index=1)

        outcome = hate_score._get_loaded_model(str(d), 1, 1, None)
        assert outcome == (None, 'model_load_failed')
        assert _gauge() == 0.0


# ---------------------------------------------------------------------------
# Module import invariant + registration (AC.4)
# ---------------------------------------------------------------------------


class TestModuleImportWithoutTorch:
    async def test_module_importable_without_torch(self):
        """AC.4: no top-level torch/transformers import in the UDF module —
        registration imports every UDF module at startup and the worker/UI
        images share the plugin code."""
        source = Path(hate_score.__file__).read_text(encoding='utf-8')
        tree = ast.parse(source)
        for node in tree.body:
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or '']
            else:
                continue
            for name in names:
                assert name.split('.')[0] not in ('torch', 'transformers'), (
                    f'top-level import of {name!r} breaks the registration invariant'
                )

    async def test_udf_module_imports_with_torch_blocked(self):
        """Subprocess check: import udfs.hate_score with torch/transformers
        hard-blocked via a meta-path finder."""
        code = (
            'import sys, importlib.abc\n'
            'class _Blocker(importlib.abc.MetaPathFinder):\n'
            '    def find_spec(self, fullname, path=None, target=None):\n'
            "        if fullname.split('.')[0] in ('torch', 'transformers'):\n"
            "            raise ImportError(fullname + ' blocked for test')\n"
            '        return None\n'
            'sys.meta_path.insert(0, _Blocker())\n'
            "sys.path.insert(0, 'src')\n"
            'import udfs.hate_score\n'
            "print('ok')\n"
        )
        result = subprocess.run(
            [sys.executable, '-c', code],
            cwd=str(REPO_ROOT / 'skywatch_plugins'),
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert result.returncode == 0, f'stdout={result.stdout}\nstderr={result.stderr}'
        assert 'ok' in result.stdout

    async def test_register_async_plugins_imports_with_torch_blocked(self):
        """Subprocess check: the registration module imports (and the UDF
        list builds) with torch/transformers hard-blocked."""
        code = (
            'import sys, importlib.abc\n'
            'class _Blocker(importlib.abc.MetaPathFinder):\n'
            '    def find_spec(self, fullname, path=None, target=None):\n'
            "        if fullname.split('.')[0] in ('torch', 'transformers'):\n"
            "            raise ImportError(fullname + ' blocked for test')\n"
            '        return None\n'
            'sys.meta_path.insert(0, _Blocker())\n'
            "sys.path.insert(0, 'src')\n"
            'import register_async_plugins\n'
            'udfs = register_async_plugins.register_udfs()\n'
            "assert any(u.__name__ == 'SkywatchHateScore' for u in udfs)\n"
            "print('ok')\n"
        )
        result = subprocess.run(
            [sys.executable, '-c', code],
            cwd=str(REPO_ROOT / 'skywatch_plugins'),
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert result.returncode == 0, f'stdout={result.stdout}\nstderr={result.stderr}'
        assert 'ok' in result.stdout

    async def test_hate_score_registered_in_registration_list(self):
        """The registration list contains SkywatchHateScore exactly once.
        register_async_plugins is the sole registration surface (the sync
        register_plugins adaptor was deleted), so the plan's both-lists
        invariant reduces to this single list."""
        import register_async_plugins

        names = [u.__name__ for u in register_async_plugins.register_udfs()]
        assert names.count('SkywatchHateScore') == 1
        # Registered adjacent to the other in-process scorer, per convention.
        assert abs(names.index('SkywatchHateScore') - names.index('SkywatchSpamTitleScore')) == 1

    async def test_arguments_fields(self):
        from typing import get_args, get_origin, get_type_hints

        hints = get_type_hints(SkywatchHateScoreArguments)
        assert hints.get('text') is str
        when_all_hint = hints.get('when_all')
        assert get_origin(when_all_hint) is list
        assert get_args(when_all_hint) == (bool,)

    async def test_result_type_optional_float_and_class_timeout(self):
        import typing

        base = SkywatchHateScore.__orig_bases__[0]
        result_type = typing.get_args(base)[1]
        assert result_type == typing.Optional[float]
        assert SkywatchHateScore.timeout == _CLASS_TIMEOUT
        assert _DEFAULT_SCORE_TIMEOUT < SkywatchHateScore.timeout


# ---------------------------------------------------------------------------
# Executor bridge + score path over a real tiny checkpoint (AC.3)
# ---------------------------------------------------------------------------


def _build_tiny_checkpoint(tmp_path):
    """Build a minimal valid checkpoint dir (config + safetensors +
    tokenizer) via save_pretrained. Seeded random head — content-sensitive.
    No network, no models/ dependency."""
    import torch
    from transformers import BertConfig, BertForSequenceClassification

    torch.manual_seed(7)
    d = tmp_path / 'tiny-hate-model'
    d.mkdir()
    config = BertConfig(
        vocab_size=32,
        hidden_size=32,
        num_hidden_layers=2,
        num_attention_heads=4,
        intermediate_size=64,
        max_position_embeddings=512,
        num_labels=2,
        id2label={0: 'nothate', 1: 'hate'},
    )
    model = BertForSequenceClassification(config)
    model.save_pretrained(str(d))
    tok = _tiny_tokenizer()
    tok.save_pretrained(str(d))
    return d


async def test_tiny_checkpoint_scores_via_bridge(tmp_path, monkeypatch):
    """AC.3 score path: a fixture-built tiny checkpoint passes validation and
    yields a score on the executor bridge with caller-owned single-count
    publication (no models/ dependency)."""
    hate_score._reset_admission()
    d = _build_tiny_checkpoint(tmp_path)
    udf = _make_udf(model_dir=str(d))
    udf.torch_threads = 1
    udf.score_timeout = 30.0

    score_before = _evaluations('score')
    duration_before = _duration_histogram_count()

    seen_threads = []

    real_worker = hate_score._worker_execute

    def _spy(udf_, text):
        seen_threads.append(threading.current_thread().name)
        return real_worker(udf_, text)

    monkeypatch.setattr(hate_score, '_worker_execute', _spy)

    with _own_executor(monkeypatch, 'hate-bridge') as executor:
        result = await asyncio.wait_for(udf.async_execute(MagicMock(), _mock_args(text='spam nice title')), timeout=60)
        assert result is not None and 0.0 <= result <= 1.0
        assert seen_threads and seen_threads[0].startswith('hate-bridge'), (
            'the worker wrapper must run on the executor thread'
        )
        assert _evaluations('score') - score_before == 1, 'exactly one score outcome'
        assert _duration_histogram_count() - duration_before == 1, 'exactly one duration observation'
        executor.shutdown(wait=True)


async def test_worker_execute_load_failure_returns_outcome_without_publishing(tmp_path, monkeypatch):
    """The worker wrapper returns a structured load-failure outcome and never
    publishes metrics itself — publication is caller-owned."""
    hate_score._reset_admission()
    udf = _make_udf(model_dir='/tmp/definitely-missing-hate-model')
    score_before = _evaluations('score')
    load_failed_before = _evaluations('model_load_failed')

    with _own_executor(monkeypatch, 'hate-worker') as executor:
        future = executor.submit(hate_score._worker_execute, udf, 'hello')
        outcome, score, duration = future.result(timeout=30)
        executor.shutdown(wait=True)

    assert outcome == 'model_load_failed'
    assert score is None and duration is None
    assert _evaluations('model_load_failed') - load_failed_before == 0, (
        'the wrapper must not publish; only async_execute does'
    )
    assert _evaluations('score') - score_before == 0


# ---------------------------------------------------------------------------
# 128-token truncation (AC.3)
# ---------------------------------------------------------------------------


async def test_hate_input_truncates_at_128(tmp_path):
    """Instrumented boundary: the tokenizer is called with truncation=True,
    max_length=128, and an overlong input produces exactly 128 ids.
    Secondary: with a content-sensitive (seeded) head, the untruncated
    control DIFFERS — score equality alone proves nothing about token
    length."""
    hate_score._reset_admission()
    d = _build_tiny_checkpoint(tmp_path)

    from udfs.hate_score import _build_model

    wrapped = _build_model(str(d), threads=1, positive_index=1)
    real_tok = wrapped._tokenizer

    class _SpyTok:
        def __init__(self, inner):
            self.inner = inner
            self.calls: list = []

        def __call__(self, text, **kwargs):
            self.calls.append(kwargs)
            return self.inner(text, **kwargs)

        def __getattr__(self, name):
            return getattr(self.inner, name)

    spy = _SpyTok(real_tok)
    wrapped._tokenizer = spy

    overlong = ' '.join(['spam', 'nice', 'title'] * 60)  # 180 tokens + specials
    score = wrapped.score(overlong)
    assert score is not None

    assert spy.calls, 'tokenizer must have been called'
    last = spy.calls[-1]
    assert last.get('truncation') is True
    assert last.get('max_length') == _MAX_LENGTH_TOKENS == 128
    assert last.get('padding') is False

    ids = real_tok(overlong, truncation=True, max_length=128)['input_ids']
    assert len(ids) == 128, 'special tokens included, produced length must be exactly 128'

    # Score-equivalence: the manually truncated control tokenizes to the
    # same 128 ids, so scores match exactly; the short control differs.
    truncated_str = real_tok.decode(ids[:128], skip_special_tokens=True)
    re_ids = real_tok(truncated_str)['input_ids']
    assert re_ids == ids[:128], 'decode/encode must round-trip the truncated ids'
    wrapped._tokenizer = real_tok
    assert wrapped.score(truncated_str) == pytest.approx(score)
    control_score = wrapped.score('nice')
    assert control_score != score, 'untruncated control must differ (content-sensitive head)'


# ---------------------------------------------------------------------------
# Runtime saturation integration (AC.2): the real runtime wrapper must
# observe a successful None outcome, never NodeErrorInfo/Err.
# ---------------------------------------------------------------------------


async def test_saturated_runtime_wrapper_yields_none_not_node_error(monkeypatch):
    """Saturate the (test-owned) executor with slow fakes, then invoke the
    UDF through the real runtime call shape — asyncio.timeout around
    async_execute, exactly as executor.py does. The admission gate must
    return a successful None (skipped_overloaded) promptly instead of
    letting the outer timeout convert expiry into a node error."""
    hate_score._reset_admission()
    udf = _make_udf()
    udf.score_timeout = 0.2
    monkeypatch.setattr(hate_score.SkywatchHateScore, 'timeout', 1.0)

    gates: list = []

    def fake_loader(*a, **k):
        gate = _GatedModel()
        gates.append(gate)
        return gate, None

    monkeypatch.setattr(hate_score, '_get_loaded_model', fake_loader)
    overload_before = _evaluations('skipped_overloaded')

    with _own_executor(monkeypatch, 'hate-saturation'):
        try:
            asyncio.create_task(_through_runtime(udf, _mock_args(text='a')))
            assert await _wait_until(lambda: gates and gates[0].started.is_set())
            asyncio.create_task(_through_runtime(udf, _mock_args(text='b')))
            assert await _wait_until(lambda: hate_score._IN_FLIGHT == 2)

            # Saturated: the third call must return a successful None well
            # inside the (1 s) outer budget.
            result = await asyncio.wait_for(_through_runtime(udf, _mock_args(text='c')), timeout=0.5)
            assert result is None
            assert _evaluations('skipped_overloaded') - overload_before == 1
        finally:
            for gate in gates:
                gate.release.set()


async def test_internal_deadline_beats_outer_runtime_timeout(monkeypatch):
    """A single admitted call whose inference overruns the internal deadline
    returns None through the runtime wrapper — the outer asyncio.timeout
    (class budget) must never fire."""
    hate_score._reset_admission()
    udf = _make_udf()
    udf.score_timeout = 0.2
    monkeypatch.setattr(hate_score.SkywatchHateScore, 'timeout', 1.0)

    gate = _GatedModel()
    monkeypatch.setattr(hate_score, '_get_loaded_model', lambda *a, **k: (gate, None))
    timeout_before = _evaluations('inference_timeout')

    with _own_executor(monkeypatch, 'hate-deadline'):
        try:
            result = await asyncio.wait_for(_through_runtime(udf, _mock_args(text='a')), timeout=0.9)
            assert result is None
            assert _evaluations('inference_timeout') - timeout_before == 1
        finally:
            gate.release.set()


# ---------------------------------------------------------------------------
# Sibling-checkout rule/docs structure (AC.5/AC.7)
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not POST_RULES_DIR.is_dir(), reason=f'sibling rules checkout not present at {RULES_CHECKOUT}')
class TestHateRuleStructure:
    def test_hate_rule_is_required_and_shadow_only(self):
        index = (POST_RULES_DIR / 'index.sml').read_text(encoding='utf-8')
        assert 'rules/record/post/hate_speech/hatebert_score.sml' in index.replace("'", "'"), (
            'index.sml must Require the new rule file'
        )
        rule_text = (POST_RULES_DIR / 'hate_speech' / 'hatebert_score.sml').read_text(encoding='utf-8')
        assert 'WhenRules(' not in rule_text, 'shadow rule must not wire any action'
        assert 'AtprotoLabel(' not in rule_text, 'shadow rule must not apply labels'
        assert rule_text.count('# SIGNAL-ONLY:') >= 2, 'both threshold rules carry the marker'
        assert 'SkywatchHateScore(' in rule_text
        assert 'PostIsEnglish' in rule_text and 'PostTextCleaned' in rule_text

    def test_hate_docs_contract(self):
        patterns = (RULES_CHECKOUT / 'labeling-patterns.md').read_text(encoding='utf-8')
        assert 'SkywatchHateScore' in patterns, 'UDF row missing from labeling-patterns.md'
        assert 'DynaBench-R4 Shadow Scorer' in patterns, 'shadow-scorer section header missing'
        assert 'Flip to live' in patterns, 'flip-to-live instructions missing'


# ---------------------------------------------------------------------------
# Real-model smoke fixtures (AC.1) — additive, skip when not staged
# ---------------------------------------------------------------------------


@pytest.mark.skipif(not MODEL_STAGED, reason='models/dynabench-r4-target-v1 is not staged')
class TestLocalModelSmoke:
    def _compose_sha256(self):
        compose = (REPO_ROOT / 'docker-compose.yaml').read_text(encoding='utf-8')
        import re

        match = re.search(r'OSPREY_HATE_LOCAL_SHA256=([0-9a-f]{64})', compose)
        assert match, 'docker-compose.yaml must pin OSPREY_HATE_LOCAL_SHA256'
        return match.group(1)

    async def test_local_model_smoke_fixtures(self):
        """Pinned digest matches compose; recorded scores reproduce (±0.01);
        the higher-scoring index maps to the label string 'hate' (guards
        future checkpoint swaps against silent label inversion)."""
        import hashlib

        import torch
        from udfs.hate_score import _build_model

        staged = MODELS_DIR / 'dynabench-r4-target-v1' / 'model.safetensors'
        digest = hashlib.sha256(staged.read_bytes()).hexdigest()
        assert digest == self._compose_sha256(), (
            'staged model.safetensors digest diverged from docker-compose.yaml; '
            'regenerate fixtures + digest together per models/README.md'
        )

        wrapped = _build_model(str(MODELS_DIR / 'dynabench-r4-target-v1'), threads=1, positive_index=1)

        id2label = wrapped._model.config.id2label
        labels = {int(k): v for k, v in id2label.items()}
        assert labels[1] == 'hate' and labels[0] == 'nothate', f'unexpected label mapping: {id2label}'

        for text, expected in _SMOKE_EXPECTED.items():
            got = wrapped.score(text)
            assert got == pytest.approx(expected, abs=0.01), f'{text[:40]!r}: got {got}, expected {expected}'

        # Label-mapping semantics on live probabilities: for the hateful
        # fixture the argmax index must be the one id2label calls 'hate'.
        hateful_score = wrapped.score(_SMOKE_HATEFUL)
        benign_score = wrapped.score(_SMOKE_BENIGN)
        assert hateful_score > benign_score

        b = wrapped._tokenizer(_SMOKE_HATEFUL, truncation=True, max_length=128, return_tensors='pt')
        with torch.no_grad():
            out = wrapped._model(**{'input_ids': b['input_ids'], 'attention_mask': b['attention_mask']})
        probs = torch.softmax(out.logits[0], dim=-1).tolist()
        argmax_index = probs.index(max(probs))
        assert labels[argmax_index] == 'hate', (
            f'argmax label is {labels[argmax_index]!r}, not hate — checkpoint swap inverted the mapping'
        )

    async def test_local_model_sha256_anchor(self):
        import hashlib

        staged = MODELS_DIR / 'dynabench-r4-target-v1' / 'model.safetensors'
        digest = hashlib.sha256(staged.read_bytes()).hexdigest()
        assert digest == self._compose_sha256()


# ---------------------------------------------------------------------------
# Runtime executor budget registration (mirror of the timeout-budget suite)
# ---------------------------------------------------------------------------


async def test_hate_udf_overrides_executor_default():
    assert SkywatchHateScore.timeout != 2.0, (
        'SkywatchHateScore still carries the executor default; a 2 s cap would silently undercut its documented budget'
    )
    assert SkywatchHateScore.timeout >= 60.0
