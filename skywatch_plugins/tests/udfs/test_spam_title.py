"""Unit tests for the SkywatchSpamTitleScore UDF: fail-open integrity, lazy
single-flight model loading with retry suppression, checkpoint identity
validation, config parsing, and (when models/ is staged) real-checkpoint
smoke fixtures (AC.1-AC.3, AC.4 registration).

The loader's factory is faked everywhere except the gated real-model class;
no test touches the network. The only real-model tests load the local
checkpoint files and are skipped when ``models/`` is absent (CI, fresh
clones).
"""

import ast
import json
import logging
import math
import subprocess
import sys
from pathlib import Path
from typing import get_args, get_origin, get_type_hints
from unittest.mock import MagicMock, patch

import pytest
import udfs.spam_title as spam_title
from prometheus_client import REGISTRY
from udfs.spam_title import (
    _LOCAL_MODEL_RETRY_SECONDS,
    SkywatchSpamTitleScore,
    SkywatchSpamTitleScoreArguments,
    _CheckpointIdentity,
    _ModelLoadError,
    _parse_torch_threads,
    _read_checkpoint_identity,
    _temperature_sigmoid,
)

# ---------------------------------------------------------------------------
# Shared fixtures / helpers
# ---------------------------------------------------------------------------

CKPT_DIR = '/tmp/fake-checkpoint'
ENCODER_DIR = '/tmp/fake-encoder'
EXPECTED_SHA = '5fbec9a93ade0f53bdd4f5119b1ff680f7fab0c57d89e58d30e6cde4c052f6cf'

REPO_ROOT = Path(__file__).resolve().parents[3]
MODELS_DIR = REPO_ROOT / 'models'
MODEL_STAGED = (MODELS_DIR / 'skywatch-spam-v0.4-small' / 'best.pt').is_file() and (
    MODELS_DIR / 'mmBERT-small' / 'config.json'
).is_file()


def _mock_args(document='Some Title', when_all=None):
    args = MagicMock(spec=SkywatchSpamTitleScoreArguments)
    args.document = document
    args.when_all = when_all if when_all is not None else [True]
    return args


def _make_udf(checkpoint=CKPT_DIR, encoder=ENCODER_DIR, sha256=None, threads=None):
    with patch('udfs.spam_title.CONFIG.instance') as mock_config:
        cfg = mock_config.return_value

        def get_optional_str(key):
            if key == 'OSPREY_SPAM_LOCAL_CHECKPOINT_DIR':
                return checkpoint
            if key == 'OSPREY_SPAM_LOCAL_ENCODER_DIR':
                return encoder
            if key == 'OSPREY_SPAM_LOCAL_SHA256':
                return sha256
            return None

        def get_int(key, default=None):
            if key == 'OSPREY_SPAM_LOCAL_TORCH_THREADS':
                return threads if threads is not None else default
            return default

        cfg.get_optional_str.side_effect = get_optional_str
        cfg.get_int.side_effect = get_int

        udf = SkywatchSpamTitleScore(MagicMock(), _mock_args())
    return udf


def _count(sample: str, labels=None) -> float:
    value = REGISTRY.get_sample_value(sample, labels)
    return 0.0 if value is None else value


def _evaluations(outcome: str) -> float:
    return _count('osprey_spam_title_evaluations_total', {'outcome': outcome})


class _FakeModel:
    def __init__(self, score=0.5, exc=None, model_id='spamlab-cope-softkd-v0.4-small', temperature=1.359356):
        self.score_value = score
        self.exc = exc
        self.model_id = model_id
        self.temperature = temperature
        self.calls: list = []

    def score(self, title):
        self.calls.append(title)
        if self.exc is not None:
            raise self.exc
        return self.score_value


def _patch_factory(monkeypatch, model=None, build_exc=None):
    """Replace _build_model with a recording fake for loader tests."""
    calls = []

    def factory(checkpoint_dir, encoder_dir, threads, expected_sha256=None):
        calls.append(
            {
                'checkpoint_dir': checkpoint_dir,
                'encoder_dir': encoder_dir,
                'threads': threads,
                'expected_sha256': expected_sha256,
            }
        )
        if build_exc is not None:
            raise build_exc
        return model

    monkeypatch.setattr(spam_title, '_build_model', factory)
    return calls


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
    """Reset ALL process-global loader state the UDF owns for each test.

    The cached model, the failed-load timestamp/outcome, and the one-time
    dependency-warning flag are module-level; without resetting them an
    earlier test's load state would leak into later tests.
    """
    monkeypatch.setattr(spam_title, '_MODEL', None)
    monkeypatch.setattr(spam_title, '_MODEL_LOAD_FAILED_AT', None)
    monkeypatch.setattr(spam_title, '_LAST_LOAD_OUTCOME', None)
    monkeypatch.setattr(spam_title, '_DEPENDENCY_WARNED', False)
    yield


@pytest.fixture
def clock(monkeypatch):
    """Injectable clock wired into the module's _now indirection."""
    fake = FakeClock(step=0.02)
    monkeypatch.setattr(spam_title, '_now', fake)
    return fake


# ---------------------------------------------------------------------------
# AC.1 — Pure helpers / score math
# ---------------------------------------------------------------------------


class TestScoreMath:
    async def test_score_math(self):
        assert _temperature_sigmoid(0.0, 1.359356) == 0.5
        # Recorded lab fixtures: sigmoid(logit / 1.359356).
        assert _temperature_sigmoid(10.802688598632812, 1.359356) == pytest.approx(0.9996463738119665)
        assert _temperature_sigmoid(-2.112724781036377, 1.359356) == pytest.approx(0.17447903510461324, abs=1e-12)
        # Monotone in the logit; bounded in [0, 1].
        assert _temperature_sigmoid(-100.0, 1.0) < _temperature_sigmoid(0.0, 1.0) < _temperature_sigmoid(100.0, 1.0)
        assert 0.0 < _temperature_sigmoid(-50.0, 2.0) < 1.0

    async def test_score_math_overflow_safe_both_branches(self):
        # The two-branch form must never exp() a large negative directly.
        assert _temperature_sigmoid(1e308, 1e-3) == 1.0
        assert _temperature_sigmoid(-1e308, 1e-3) == 0.0

    async def test_score_math_rejects_nonfinite_and_bad_temperature(self):
        assert _temperature_sigmoid(float('nan'), 1.0) is None
        assert _temperature_sigmoid(float('inf'), 1.0) is None
        # Huge JSON ints must fail open, not raise OverflowError.
        assert _temperature_sigmoid(10**1000, 1.0) is None
        assert _temperature_sigmoid(1.0, 0) is None
        assert _temperature_sigmoid(1.0, -1.0) is None
        assert _temperature_sigmoid(1.0, float('nan')) is None
        assert _temperature_sigmoid(1.0, 10**1000) is None
        assert _temperature_sigmoid('not a number', 1.0) is None


class TestConfigParsing:
    async def test_threads_valid_passthrough_and_clamp(self):
        assert _parse_torch_threads(2) == 2
        assert _parse_torch_threads(4, default=4) == 4
        cpu = __import__('os').cpu_count() or 4
        assert _parse_torch_threads(9999) == cpu

    async def test_threads_invalid_uses_default(self):
        assert _parse_torch_threads(0) == 4
        assert _parse_torch_threads(-5) == 4
        assert _parse_torch_threads(None) == 4
        assert _parse_torch_threads(True) == 4  # bool is not a valid thread count
        assert _parse_torch_threads(2.5) == 4
        assert _parse_torch_threads('8') == 4


# ---------------------------------------------------------------------------
# AC.2 — Guard behavior (fail-open, no model load)
# ---------------------------------------------------------------------------


class TestGuardBehavior:
    async def test_unconfigured_returns_none(self, monkeypatch):
        udf = _make_udf(checkpoint=None)
        calls = _patch_factory(monkeypatch, model=_FakeModel())
        result = await udf.async_execute(MagicMock(), _mock_args())
        assert result is None
        assert calls == []
        assert _evaluations('skipped_unconfigured') == 1.0

    async def test_encoder_unconfigured_returns_none(self, monkeypatch):
        udf = _make_udf(encoder=None)
        calls = _patch_factory(monkeypatch, model=_FakeModel())
        assert await udf.async_execute(MagicMock(), _mock_args()) is None
        assert calls == []

    async def test_empty_document_returns_none(self, monkeypatch):
        udf = _make_udf()
        calls = _patch_factory(monkeypatch, model=_FakeModel())
        assert await udf.async_execute(MagicMock(), _mock_args(document='')) is None
        assert calls == []
        assert _evaluations('skipped_empty_document') == 1.0

    async def test_when_all_false_returns_none(self, monkeypatch):
        udf = _make_udf()
        calls = _patch_factory(monkeypatch, model=_FakeModel())
        assert await udf.async_execute(MagicMock(), _mock_args(when_all=[True, False])) is None
        assert calls == []
        assert _evaluations('skipped_when_all_false') == 1.0


# ---------------------------------------------------------------------------
# AC.2 — torch-absent invariants
# ---------------------------------------------------------------------------


class TestModuleImportWithoutTorch:
    async def test_module_importable_without_torch(self):
        """AC.2: no top-level torch/transformers import in the UDF module —
        register_plugins.py imports every UDF module at registration time and
        the worker/UI images share the plugin code."""
        source = Path(spam_title.__file__).read_text(encoding='utf-8')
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

    async def test_register_async_plugins_imports_without_torch(self):
        """Subprocess check: import register_async_plugins with torch/transformers
        hard-blocked (meta_path finder raising ImportError). The spam UDF
        registers under the async group as of #45; the sync registration was
        deleted in #46."""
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
            "assert any(u.__name__ == 'SkywatchSpamTitleScore' for u in udfs)\n"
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


# ---------------------------------------------------------------------------
# AC.3 — Loader: single-flight caching, retry suppression, outcomes
# ---------------------------------------------------------------------------


class TestLoader:
    async def test_success_caches_model(self, monkeypatch, clock):
        model = _FakeModel()
        calls = _patch_factory(monkeypatch, model=model)
        first, outcome = spam_title._get_loaded_model(CKPT_DIR, ENCODER_DIR, 4, None)
        second, outcome2 = spam_title._get_loaded_model(CKPT_DIR, ENCODER_DIR, 4, None)
        assert first is model and second is model
        assert outcome is None and outcome2 is None
        assert len(calls) == 1
        assert _count('osprey_spam_title_model_loaded') == 1.0

    async def test_factory_receives_config(self, monkeypatch, clock):
        calls = _patch_factory(monkeypatch, model=_FakeModel())
        spam_title._get_loaded_model(CKPT_DIR, ENCODER_DIR, 7, EXPECTED_SHA)
        assert calls == [
            {
                'checkpoint_dir': CKPT_DIR,
                'encoder_dir': ENCODER_DIR,
                'threads': 7,
                'expected_sha256': EXPECTED_SHA,
            }
        ]

    async def test_load_failure_fails_open(self, monkeypatch, clock):
        calls = _patch_factory(monkeypatch, build_exc=_ModelLoadError('checkpoint file missing: best.pt'))
        model, outcome = spam_title._get_loaded_model(CKPT_DIR, ENCODER_DIR, 4, None)
        assert model is None
        assert outcome == 'model_load_failed'
        assert len(calls) == 1
        assert _count('osprey_spam_title_model_loaded') == 0.0

    async def test_load_retry_suppressed(self, monkeypatch):
        """AC.3: a failed load is retried at most once per 60 s (injectable clock)."""
        clock = FakeClock(now=1000.0)
        monkeypatch.setattr(spam_title, '_now', clock)
        calls = _patch_factory(monkeypatch, build_exc=_ModelLoadError('calibration.json is not valid JSON'))

        first_model, first_outcome = spam_title._get_loaded_model(CKPT_DIR, ENCODER_DIR, 4, None)
        assert first_model is None and first_outcome == 'model_load_failed'

        clock.advance(_LOCAL_MODEL_RETRY_SECONDS - 1)
        second_model, second_outcome = spam_title._get_loaded_model(CKPT_DIR, ENCODER_DIR, 4, None)
        assert second_model is None
        assert second_outcome == 'model_load_failed'  # cached failure, same outcome label
        assert len(calls) == 1  # exactly one factory call within the window

        clock.advance(2)  # past the window
        third_model, third_outcome = spam_title._get_loaded_model(CKPT_DIR, ENCODER_DIR, 4, None)
        assert third_model is None and third_outcome == 'model_load_failed'
        assert len(calls) == 2  # retried exactly once after the window

    async def test_success_after_prior_failure_rearms(self, monkeypatch):
        clock = FakeClock(now=1000.0)
        monkeypatch.setattr(spam_title, '_now', clock)
        model = _FakeModel()
        state = {'fail': True}
        calls = []

        def factory(checkpoint_dir, encoder_dir, threads, expected_sha256=None):
            calls.append(1)
            if state['fail']:
                raise _ModelLoadError('checkpoint file missing: best.pt')
            return model

        monkeypatch.setattr(spam_title, '_build_model', factory)

        assert spam_title._get_loaded_model(CKPT_DIR, ENCODER_DIR, 4, None) == (None, 'model_load_failed')
        clock.advance(_LOCAL_MODEL_RETRY_SECONDS + 1)
        state['fail'] = False  # the retry (past the window) now succeeds
        loaded, outcome = spam_title._get_loaded_model(CKPT_DIR, ENCODER_DIR, 4, None)
        assert loaded is model and outcome is None
        assert len(calls) == 2

        # must never be consulted again: success is cached for process lifetime
        loaded2, outcome2 = spam_title._get_loaded_model(CKPT_DIR, ENCODER_DIR, 4, None)
        assert loaded2 is model and outcome2 is None
        assert len(calls) == 2
        assert spam_title._MODEL_LOAD_FAILED_AT is None

    async def test_torch_missing_dependency_missing(self, monkeypatch, caplog):
        """AC.3: torch/transformers import error → dependency_missing + one-time
        static warning (no exception text — it could carry paths)."""
        _patch_factory(monkeypatch, build_exc=ImportError("No module named 'torch' (leaked path /opt/secret)"))
        with caplog.at_level(logging.WARNING, logger='udfs.spam_title'):
            model, outcome = spam_title._get_loaded_model(CKPT_DIR, ENCODER_DIR, 4, None)
        assert model is None
        assert outcome == 'dependency_missing'
        assert spam_title._DEPENDENCY_WARNED is True
        warning_texts = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert any('torch/transformers unavailable' in t for t in warning_texts)
        # Static message only: the leaked exception text must never be logged.
        assert all('/opt/secret' not in t for t in warning_texts)

        # The warning fires exactly once per process.
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger='udfs.spam_title'):
            spam_title._get_loaded_model(CKPT_DIR, ENCODER_DIR, 4, None)
        warning_texts = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert not any('torch/transformers unavailable' in t for t in warning_texts)

    async def test_unexpected_load_exception_fails_open_type_only(self, monkeypatch, caplog):
        _patch_factory(monkeypatch, build_exc=RuntimeError('unexpected /home/user content'))
        with caplog.at_level(logging.WARNING, logger='udfs.spam_title'):
            model, outcome = spam_title._get_loaded_model(CKPT_DIR, ENCODER_DIR, 4, None)
        assert model is None and outcome == 'model_load_failed'
        warning_texts = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert any('exception=RuntimeError' in t for t in warning_texts)
        assert all('/home/user' not in t for t in warning_texts)


# ---------------------------------------------------------------------------
# AC.3 — Checkpoint identity validation (fake files in tmp_path)
# ---------------------------------------------------------------------------


class TestLoadValidation:
    @staticmethod
    def _make_checkpoint_dir(
        tmp_path: Path,
        temperature=1.359356,
        manifest_temperature=None,
        model_id='spamlab-cope-softkd-v0.4-small',
        manifest_calibration=True,
        calibration_raw=None,
        include_best=True,
        include_manifest=True,
    ):
        checkpoint_dir = tmp_path / 'checkpoint'
        checkpoint_dir.mkdir(exist_ok=True)
        (checkpoint_dir / 'best.pt').write_bytes(b'fake checkpoint bytes')
        if calibration_raw is not None:
            (checkpoint_dir / 'calibration.json').write_text(calibration_raw, encoding='utf-8')
        else:
            (checkpoint_dir / 'calibration.json').write_text(json.dumps({'temperature': temperature}), encoding='utf-8')
        if include_manifest:
            manifest: dict = {'model_id': model_id}
            if manifest_calibration:
                manifest['calibration'] = {
                    'temperature': temperature if manifest_temperature is None else manifest_temperature
                }
            (checkpoint_dir / 'manifest.json').write_text(json.dumps(manifest), encoding='utf-8')
        if not include_best:
            (checkpoint_dir / 'best.pt').unlink()
        return checkpoint_dir

    @staticmethod
    def _make_encoder_dir(tmp_path: Path, missing=None):
        encoder_dir = tmp_path / 'encoder'
        encoder_dir.mkdir(exist_ok=True)
        for name in ('config.json', 'tokenizer_config.json', 'special_tokens_map.json', 'tokenizer.json'):
            (encoder_dir / name).write_text('{}', encoding='utf-8')
        (encoder_dir / 'pytorch_model.bin').write_bytes(b'fake weights')
        if missing:
            (encoder_dir / missing).unlink()
        return encoder_dir

    async def test_happy_path_identity(self, tmp_path):
        checkpoint_dir = self._make_checkpoint_dir(tmp_path)
        identity = _read_checkpoint_identity(str(checkpoint_dir), expected_sha256=None)
        assert isinstance(identity, _CheckpointIdentity)
        assert identity.temperature == 1.359356
        assert identity.model_id == 'spamlab-cope-softkd-v0.4-small'

    async def test_missing_file_fails_open(self, tmp_path, monkeypatch):
        checkpoint_dir = self._make_checkpoint_dir(tmp_path, include_manifest=False)
        with pytest.raises(_ModelLoadError, match='manifest.json'):
            _read_checkpoint_identity(str(checkpoint_dir))

        # Via the real factory: missing files fail before any torch import.
        self._make_encoder_dir(tmp_path)
        model, outcome = spam_title._get_loaded_model(str(checkpoint_dir), str(tmp_path / 'encoder'), 4, None)
        assert model is None and outcome == 'model_load_failed'

    async def test_missing_checkpoint_weight_fails_open(self, tmp_path):
        checkpoint_dir = self._make_checkpoint_dir(tmp_path, include_best=False)
        with pytest.raises(_ModelLoadError, match='best.pt'):
            _read_checkpoint_identity(str(checkpoint_dir))

    async def test_missing_encoder_file_fails_open(self, tmp_path, monkeypatch):
        checkpoint_dir = self._make_checkpoint_dir(tmp_path)
        encoder_dir = self._make_encoder_dir(tmp_path, missing='tokenizer.json')
        # _build_model validates the encoder after the identity card but
        # before the torch import, so this exercises the real factory safely.
        model, outcome = spam_title._get_loaded_model(str(checkpoint_dir), str(encoder_dir), 4, None)
        assert model is None and outcome == 'model_load_failed'

    async def test_temperature_mismatch_fails_open(self, tmp_path):
        checkpoint_dir = self._make_checkpoint_dir(tmp_path, manifest_temperature=1.0)
        with pytest.raises(_ModelLoadError, match='temperature mismatch'):
            _read_checkpoint_identity(str(checkpoint_dir))

    async def test_invalid_calibrations_fail_open(self, tmp_path):
        # Missing / non-finite / non-positive temperature in calibration.json.
        cases = [
            {'temperature': None},
            {'temperature': 'high'},
            {'temperature': 0},
            {'temperature': -1.0},
            {'temperature': 10**1000},  # huge JSON int: must fail open, not raise OverflowError
        ]
        for calibration in cases:
            checkpoint_dir = self._make_checkpoint_dir(tmp_path, calibration_raw=json.dumps(calibration))
            with pytest.raises(_ModelLoadError):
                _read_checkpoint_identity(str(checkpoint_dir))

        # Malformed JSON.
        checkpoint_dir = self._make_checkpoint_dir(tmp_path, calibration_raw='{not json')
        with pytest.raises(_ModelLoadError, match='calibration.json'):
            _read_checkpoint_identity(str(checkpoint_dir))

    async def test_manifest_temperature_missing_fails_open(self, tmp_path):
        checkpoint_dir = self._make_checkpoint_dir(tmp_path, manifest_calibration=False)
        with pytest.raises(_ModelLoadError, match='manifest.json'):
            _read_checkpoint_identity(str(checkpoint_dir))

    async def test_sha256_mismatch_fails_open(self, tmp_path, monkeypatch):
        checkpoint_dir = self._make_checkpoint_dir(tmp_path)
        encoder_dir = self._make_encoder_dir(tmp_path)
        with pytest.raises(_ModelLoadError, match='sha256 mismatch'):
            _read_checkpoint_identity(str(checkpoint_dir), expected_sha256='deadbeef')

        model, outcome = spam_title._get_loaded_model(str(checkpoint_dir), str(encoder_dir), 4, 'deadbeef')
        assert model is None and outcome == 'model_load_failed'

    async def test_sha256_match_passes_validation(self, tmp_path):
        import hashlib

        checkpoint_dir = self._make_checkpoint_dir(tmp_path)
        expected = hashlib.sha256((checkpoint_dir / 'best.pt').read_bytes()).hexdigest()
        identity = _read_checkpoint_identity(str(checkpoint_dir), expected_sha256=expected)
        assert identity.temperature == 1.359356


# ---------------------------------------------------------------------------
# execute() scoring path (fake factory)
# ---------------------------------------------------------------------------


class TestExecuteScoring:
    async def test_execute_returns_score_and_records_metrics(self, monkeypatch, clock):
        udf = _make_udf()
        model = _FakeModel(score=0.87)
        _patch_factory(monkeypatch, model=model)

        before = _evaluations('score')
        result = await udf.async_execute(MagicMock(), _mock_args())
        assert result == 0.87
        assert model.calls == ['Some Title']
        assert _evaluations('score') == before + 1.0
        assert _count('osprey_spam_title_score_bucket', {'le': '0.9'}) >= before + 1.0
        assert _count('osprey_spam_title_inference_duration_seconds_count') >= 1.0
        assert _count('osprey_spam_title_model_loaded') == 1.0

    async def test_load_failure_counter_via_execute(self, monkeypatch, clock):
        """AC.3: the load outcome counter is set through execute(); within the
        retry window executions keep failing open against the cached failure."""
        udf = _make_udf()
        calls = _patch_factory(monkeypatch, build_exc=_ModelLoadError('checkpoint file missing: best.pt'))

        assert await udf.async_execute(MagicMock(), _mock_args()) is None
        assert _evaluations('model_load_failed') == 1.0
        clock.advance(_LOCAL_MODEL_RETRY_SECONDS - 1)
        assert await udf.async_execute(MagicMock(), _mock_args()) is None
        assert _evaluations('model_load_failed') == 2.0
        assert len(calls) == 1

    async def test_dependency_missing_counter_via_execute(self, monkeypatch, clock):
        udf = _make_udf()
        _patch_factory(monkeypatch, build_exc=ImportError('blocked'))
        assert await udf.async_execute(MagicMock(), _mock_args()) is None
        assert _evaluations('dependency_missing') == 1.0

    async def test_nonfinite_output_is_inference_error(self, monkeypatch, clock):
        udf = _make_udf()
        _patch_factory(monkeypatch, model=_FakeModel(score=None))
        inference_before = _evaluations('inference_error')
        score_before = _evaluations('score')
        assert await udf.async_execute(MagicMock(), _mock_args()) is None
        assert _evaluations('inference_error') == inference_before + 1.0
        assert _evaluations('score') == score_before

    async def test_inference_exception_fails_open_type_only(self, monkeypatch, caplog, clock):
        udf = _make_udf()
        model = _FakeModel(exc=RuntimeError('leaked title content XYZ'))
        _patch_factory(monkeypatch, model=model)
        inference_before = _evaluations('inference_error')
        with caplog.at_level(logging.WARNING, logger='udfs.spam_title'):
            assert await udf.async_execute(MagicMock(), _mock_args()) is None
        assert _evaluations('inference_error') == inference_before + 1.0
        warning_texts = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert any('exception=RuntimeError' in t for t in warning_texts)
        assert all('XYZ' not in t for t in warning_texts)

    async def test_metric_failure_does_not_discard_score(self, monkeypatch, clock):
        udf = _make_udf()
        _patch_factory(monkeypatch, model=_FakeModel(score=0.42))
        score_before = _evaluations('score')
        with patch.object(spam_title.prom_metrics.spam_title_score, 'observe', side_effect=RuntimeError('boom')):
            result = await udf.async_execute(MagicMock(), _mock_args())
        assert result == 0.42
        assert _evaluations('score') == score_before + 1.0

    async def test_unexpected_boundary_exception_fails_open(self, monkeypatch, clock):
        """The universal boundary: nothing escapes execute()."""
        udf = _make_udf()
        udf.checkpoint_dir = None
        udf._safe_evaluations_inc = MagicMock(side_effect=RuntimeError('metrics exploded'))
        # Even a failing counter increment on the unconfigured guard must not raise.
        assert await udf.async_execute(MagicMock(), _mock_args()) is None


# ---------------------------------------------------------------------------
# AC.4 — Registration & typing
# ---------------------------------------------------------------------------


class TestRegistration:
    async def test_udf_registered(self):
        # I/O UDFs are async-native as of #45 and register under the async group.
        import register_async_plugins

        udfs = register_async_plugins.register_udfs()
        assert SkywatchSpamTitleScore in udfs

    async def test_arguments_fields(self):
        """SkywatchSpamTitleScoreArguments declares document + when_all (no
        instruct/query: the policy is baked into the distilled checkpoint)."""
        hints = get_type_hints(SkywatchSpamTitleScoreArguments)
        assert hints.get('document') is str
        when_all_hint = hints.get('when_all')
        assert get_origin(when_all_hint) is list
        assert get_args(when_all_hint) == (bool,)
        assert 'instruct' not in hints
        assert 'query' not in hints

    async def test_result_type_optional_float(self):
        import typing

        base = SkywatchSpamTitleScore.__orig_bases__[0]
        result_type = typing.get_args(base)[1]
        assert result_type == typing.Optional[float]

    async def test_execute_async_flag(self):
        assert SkywatchSpamTitleScore.execute_async is True


# ---------------------------------------------------------------------------
# AC.1 — Gated real-model smoke fixtures (runs only when models/ is staged)
# ---------------------------------------------------------------------------


def _logit_from_probability(probability: float, temperature: float) -> float:
    """Invert the calibrated score to recover the raw logit (the smoke test's
    binding constraint: near sigmoid saturation a probability tolerance is
    nearly free, so logit drift is what actually catches a wrong pooling /
    temperature / tokenizer port)."""
    return temperature * math.log(probability / (1.0 - probability))


@pytest.mark.local_model
@pytest.mark.skipif(not MODEL_STAGED, reason='local model checkpoints not staged (see models/README.md)')
class TestLocalModelSmoke:
    # Recorded one-shot evaluation rows (lab: data/models/student_v0.4_small/
    # predictions.jsonl joined with exports/cope_silver_tiers.jsonl on row_id).
    # bronze:011302's title is double-encoded text; the escapes reproduce the
    # stored bytes exactly. The last two rows are known model misses —
    # reproducing them proves the port matches the lab; they are not bugs.
    FIXTURES = [
        (
            'bronze:011302',
            '\xe3\u20ac\u0152\xe5\xa4\xa7\xe6\u02c6\xa6\xe7\u2022\xa5SSB2\xe3\u20ac\x8d\xef\xbc\u0152\xe4\xb8\xad\xe6\u0153\x9d\xe9\u0178\u201cvs\xe3\u201a\xa2\xe3\u0192\xa1\xe3\u0192\xaa\xe3\u201a\xab\xe3\x81\xae\xe3\u0192\u2022\xe3\u0192\xaa\xe3\u0192\xbc\xe3\u0192\u017e\xe3\u0192\u0192\xe3\u0192\u2014\xe3\u20ac\u0152\xe4\xb8\u2030\xe6\u0153\xac\xe3\x81\xae\xe7\u0178\xa2\xe3\u20ac\x8d\xe3\x81\xa8\xef\xbc\u0152\xe3\u0192\u02c6\xe3\u0192\xab\xe3\u201a\xb3\xe8\xbb\x8dvs\xe3\u201a\xa4\xe3\u201a\xb9\xe3\u0192\xa9\xe3\u0192\xa0\xe9\x81\u017d\xe6\xbf\u20ac\xe6\xb4\xbe\xe7\xb5\u201e\xe7\xb9\u201d\xe3\x81\xae\xe3\u201a\xb7\xe3\u0192\u0160\xe3\u0192\xaa\xe3\u201a\xaa\xe3\u201a\u2019\xe7\u201e\xa1\xe6\u2013\u2122\xe8\xbf\xbd\xe5\u0160',
            10.802688598632812,
            0.9996463738119665,
        ),
        ('bronze:021006', 'zacharie (off) drawn by gogeyama', -9.37965202331543, 0.0010067000730073627),
        (
            'bronze:017579',
            'Born Again Bodies: Flesh and Spirit in American Christianity',
            -6.451473712921143,
            0.008611755569235732,
        ),
        ('bronze:011317', 'Gym Hookups Sc.2 \u2013 1080p', -2.112724781036377, 0.17447903510461324),
    ]

    async def test_local_model_smoke_fixtures(self, clock):
        """AC.1: the production loader reproduces the four recorded lab
        fixtures on both logit (±0.10) and probability (±0.01)."""
        checkpoint_dir = str(MODELS_DIR / 'skywatch-spam-v0.4-small')
        encoder_dir = str(MODELS_DIR / 'mmBERT-small')

        model, outcome = spam_title._get_loaded_model(checkpoint_dir, encoder_dir, 2, None)
        assert model is not None, f'model failed to load (outcome={outcome})'
        assert _count('osprey_spam_title_model_loaded') == 1.0
        assert model.temperature == pytest.approx(1.359356)
        assert model.model_id == 'spamlab-cope-softkd-v0.4-small'

        for row_id, title, expected_logit, expected_probability in self.FIXTURES:
            probability = model.score(title)
            assert probability is not None, row_id
            assert probability == pytest.approx(expected_probability, abs=0.01), (
                f'{row_id}: probability {probability} vs recorded {expected_probability}'
            )
            recovered_logit = _logit_from_probability(probability, model.temperature)
            assert recovered_logit == pytest.approx(expected_logit, abs=0.10), (
                f'{row_id}: logit {recovered_logit} vs recorded {expected_logit}'
            )

    async def test_local_model_sha256_anchor(self):
        """The staged checkpoint matches the lab's recorded digest (mirrored
        into docker-compose as OSPREY_SPAM_LOCAL_SHA256)."""
        assert spam_title._sha256_file(str(MODELS_DIR / 'skywatch-spam-v0.4-small' / 'best.pt')) == EXPECTED_SHA


async def test_async_execute_offloads_to_single_worker_executor(tmp_path):
    """AC.8: async_execute hops to the dedicated single-worker executor —
    the UDF body runs on the 'spam-title' thread, never the loop thread."""
    import threading
    from unittest.mock import patch as _patch

    udf = SkywatchSpamTitleScore(MagicMock(), _mock_args())
    udf.checkpoint_dir = str(tmp_path / 'missing-checkpoint')
    udf.encoder_dir = str(tmp_path / 'missing-encoder')
    args = _mock_args(document='some title', when_all=[True])

    loop_thread_name = threading.current_thread().name
    seen_threads = []
    real_sync = spam_title.SkywatchSpamTitleScore._execute_sync

    def _spy(self, ctx, arguments):
        seen_threads.append(threading.current_thread().name)
        return real_sync(self, ctx, arguments)

    with _patch.object(spam_title.SkywatchSpamTitleScore, '_execute_sync', _spy):
        result = await udf.async_execute(MagicMock(), args)

    assert result is None  # missing checkpoint fails open
    assert seen_threads and seen_threads[0].startswith('spam-title'), 'the UDF body must run on the executor thread'
    assert loop_thread_name == 'MainThread'


def _build_tiny_checkpoint(tmp_path):
    """Build a minimal valid checkpoint + encoder (AC.8 fixture).

    Tiny BertConfig encoder (hidden 8, 1 layer, 1 head, small vocab) saved via
    save_pretrained, a WordLevel fast tokenizer producing the four required
    encoder files, a small best.pt state_dict, calibration.json
    (temperature 1.0), and a manifest.json carrying BOTH model_id and
    calibration.temperature=1.0 — `_read_checkpoint_identity` requires the two
    temperatures to be finite and equal. Everything lands in tmp_path; no
    models/ dependency.
    """
    import json

    import torch
    from tokenizers import Tokenizer
    from tokenizers import models as tokenizers_models
    from transformers import BertConfig, BertModel, PreTrainedTokenizerFast

    checkpoint_dir = tmp_path / 'checkpoint'
    encoder_dir = tmp_path / 'encoder'
    checkpoint_dir.mkdir()
    encoder_dir.mkdir()

    config = BertConfig(
        vocab_size=32,
        hidden_size=8,
        num_hidden_layers=1,
        num_attention_heads=1,
        intermediate_size=16,
        max_position_embeddings=32,
    )
    encoder = BertModel(config)
    encoder.save_pretrained(str(encoder_dir))

    word_level = tokenizers_models.WordLevel(
        vocab={'[PAD]': 0, '[UNK]': 1, 'spam': 2, 'nice': 3, 'title': 4}, unk_token='[UNK]'
    )
    tokenizer = PreTrainedTokenizerFast(
        tokenizer_object=Tokenizer(word_level),
        pad_token='[PAD]',
        unk_token='[UNK]',
    )
    tokenizer.save_pretrained(str(encoder_dir))
    # transformers 5.x folds special tokens into tokenizer_config.json; the
    # checkpoint validator requires the four legacy encoder files explicitly.
    with open(encoder_dir / 'special_tokens_map.json', 'w') as f:
        json.dump({'pad_token': '[PAD]', 'unk_token': '[UNK]'}, f)

    # best.pt must carry the FULL StudentClassifier state (encoder.* + head.*).
    class _Student(torch.nn.Module):
        def __init__(self, encoder, hidden):
            super().__init__()
            self.encoder = encoder
            self.head = torch.nn.Linear(hidden, 1)

    student = _Student(encoder, config.hidden_size)
    torch.save(student.state_dict(), str(checkpoint_dir / 'best.pt'))

    with open(checkpoint_dir / 'calibration.json', 'w') as f:
        json.dump({'temperature': 1.0}, f)
    with open(checkpoint_dir / 'manifest.json', 'w') as f:
        json.dump({'model_id': 'tiny-test-checkpoint', 'calibration': {'temperature': 1.0}}, f)

    return checkpoint_dir, encoder_dir


def _reset_model_state():
    import udfs.spam_title as spam

    spam._MODEL = None
    spam._MODEL_LOAD_FAILED_AT = None
    spam._LAST_LOAD_OUTCOME = None


async def test_tiny_checkpoint_scores_via_bridge(tmp_path, monkeypatch):
    """AC.8 score path: a fixture-built tiny checkpoint passes identity
    validation and yields OUTCOME_SCORE on the executor bridge (no models/)."""
    from unittest.mock import patch as _patch

    import udfs.spam_title as spam

    _reset_model_state()
    checkpoint_dir, encoder_dir = _build_tiny_checkpoint(tmp_path)
    udf = SkywatchSpamTitleScore(MagicMock(), _mock_args())
    udf.checkpoint_dir = str(checkpoint_dir)
    udf.encoder_dir = str(encoder_dir)
    udf.expected_sha256 = None
    udf.torch_threads = 1
    args = _mock_args(document='spam title', when_all=[True])

    seen_threads = []
    real_sync = spam.SkywatchSpamTitleScore._execute_sync

    def _spy(self, ctx, arguments):
        import threading

        seen_threads.append(threading.current_thread().name)
        return real_sync(self, ctx, arguments)

    try:
        with _patch.object(spam.SkywatchSpamTitleScore, '_execute_sync', _spy):
            result = await udf.async_execute(MagicMock(), args)
        assert result is not None and 0.0 <= result <= 1.0
        assert seen_threads and seen_threads[0].startswith('spam-title')
    finally:
        _reset_model_state()
