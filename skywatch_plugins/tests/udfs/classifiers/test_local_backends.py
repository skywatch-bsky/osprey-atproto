"""Local backend tests for ``udfs/classifiers/backends/local.py``.

The tiny checkpoints built in ``tmp_path`` are the always-runnable
executable verification of both families (the
``test_hate_score.py``/``test_spam_title.py`` tiny-checkpoint pattern):
loading, digest verification failing open on mismatch, the presence guard,
runtime tuning-value degradation, admission/lifecycle (saturation,
worker-owned slots across timeouts and cancellation, per-classifier
isolation), bridge execution and thread naming, the dependency-missing
path, and the module import invariant (torch blocked).

The ``local_model``-marked classes at the bottom are the gated smoke
fixtures: they assert the real checkpoints' pinned digests and recorded
probe scores wherever ``models/example-hate`` / ``models/example-spam-title``
are staged (``models/`` is gitignored operator staging — see
models/README.md). On a clean worktree they skip; the recorded-skip run is
reported, never counted as real-checkpoint verification.

Discipline inherited from the plugin suite: asyncio auto mode, mocked I/O
at module seams (injected ``model_factory`` — no test touches the network),
injectable ``_now`` clocks, event-driven waits, and per-test backend
``shutdown()`` drains so late thread callbacks cannot corrupt later tests.
"""

import ast
import asyncio
import contextlib
import hashlib
import json
import math
import os
import subprocess
import sys
import threading
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import udfs.classifiers.backends.local as local_backends
from udfs.classifiers.backends.local import (
    _MAX_SCORE_TIMEOUT,
    POOLED_STUDENT_KIND,
    PooledStudentBackend,
    SequenceClassificationBackend,
    _ModelLoadError,
    _read_sequence_identity,
    _read_student_identity,
)
from udfs.classifiers.config import PooledStudentSpec, SequenceClassificationSpec

PLUGINS_ROOT = Path(__file__).resolve().parents[3]
REPO_ROOT = PLUGINS_ROOT.parent
MODELS_DIR = REPO_ROOT / 'models'

HATE_STAGED = (MODELS_DIR / 'example-hate' / 'model.safetensors').is_file() and (
    MODELS_DIR / 'example-hate' / 'config.json'
).is_file()
STUDENT_STAGED = (MODELS_DIR / 'example-spam-title' / 'student' / 'best.pt').is_file() and (
    MODELS_DIR / 'example-spam-title' / 'encoder' / 'config.json'
).is_file()

# Pinned weight digests (also carried in the ruleset classifiers.yaml and
# models/README.md; regenerate fixtures + digests together when swapping
# checkpoints — see the models/README.md refresh procedure).
EXAMPLE_HATE_SHA256 = '96624a468e48566db8921a56d08126426da606f0c8c78cfb8ec9e407c7bd5ffa'
EXAMPLE_STUDENT_SHA256 = '5fbec9a93ade0f53bdd4f5119b1ff680f7fab0c57d89e58d30e6cde4c052f6cf'

# Recorded against the pinned DynaBench-R4 target checkpoint on the legacy
# SkywatchHateScore fixtures (transformers 5.x CPU). Regenerate TOGETHER
# with the pinned digest when swapping checkpoints.
_HATE_PROBE_EXPECTED = {
    'women are worthless and should not be allowed to work': 0.999757,
    'he is a douchebag': 0.856369,
    'I really love spending time with my family on weekends.': 0.000145,
    'Saying cruel things about people because of their ethnicity is wrong and I condemn it.': 0.000148,
}
_HATE_PROBE_HATEFUL = 'women are worthless and should not be allowed to work'
_HATE_PROBE_BENIGN = 'I really love spending time with my family on weekends.'

# Recorded one-shot evaluation rows from the legacy SkywatchSpamTitleScore
# lab fixtures (row_id, title, expected_logit, expected_probability). The
# last row is a known model miss — reproducing it proves the port matches
# the lab; it is not a bug.
_STUDENT_PROBE_FIXTURES = [
    ('bronze:021006', 'zacharie (off) drawn by gogeyama', -9.37965202331543, 0.0010067000730073627),
    (
        'bronze:017579',
        'Born Again Bodies: Flesh and Spirit in American Christianity',
        -6.451473712921143,
        0.008611755569235732,
    ),
    ('bronze:011317', 'Gym Hookups Sc.2 \u2013 1080p', -2.112724781036377, 0.17447903510461324),
]
_STUDENT_PROBE_TEMPERATURE = 1.359356
_STUDENT_PROBE_MODEL_ID = 'spamlab-cope-softkd-v0.4-small'


# ---------------------------------------------------------------------------
# Shared fixtures / helpers
# ---------------------------------------------------------------------------


class FakeClock:
    """Injectable clock wired into the module's ``_now`` indirection."""

    def __init__(self, now=1000.0, step=0.0):
        self.now = now
        self.step = step
        self.calls = 0

    def __call__(self):
        self.calls += 1
        value = self.now
        self.now += self.step
        return value


@pytest.fixture
def clock(monkeypatch):
    fake = FakeClock(step=0.02)
    monkeypatch.setattr(local_backends, '_now', fake)
    return fake


def _make_sequence_spec(model_dir, sha256='', primary_label='hate', **overrides):
    kwargs = {
        'classifier_id': 'test-hate',
        'model_dir': model_dir,
        'sha256': sha256,
        'primary_label': primary_label,
        'torch_threads': 1,
        'score_timeout': 30,
        'max_in_flight': 2,
    }
    kwargs.update(overrides)
    return SequenceClassificationSpec(**kwargs)


def _make_student_spec(checkpoint_dir, encoder_dir, sha256='', **overrides):
    kwargs = {
        'classifier_id': 'test-spam-title',
        'checkpoint_dir': checkpoint_dir,
        'encoder_dir': encoder_dir,
        'sha256': sha256,
        'torch_threads': 1,
        'score_timeout': 30,
        'max_in_flight': 2,
    }
    kwargs.update(overrides)
    return PooledStudentSpec(**kwargs)


@contextlib.asynccontextmanager
async def _drained(backend):
    """Guarantee the backend's executor thread is drained on exit, so late
    thread callbacks cannot leak into later tests."""
    try:
        yield backend
    finally:
        backend.shutdown()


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
    # exercise the truncation boundary.
    tokenizer_object.pre_tokenizer = pre_tokenizers.Whitespace()
    return PreTrainedTokenizerFast(
        tokenizer_object=tokenizer_object,
        pad_token='[PAD]',
        unk_token='[UNK]',
    )


def _build_sequence_checkpoint(tmp_path, seed=7, bias=None):
    """Build a minimal valid sequence-classification checkpoint dir
    (config + safetensors + tokenizer) via save_pretrained. When ``bias``
    is given the classifier head weight is zeroed so logits == bias —
    deterministic score math. No network, no models/ dependency."""
    import torch
    from transformers import BertConfig, BertForSequenceClassification

    torch.manual_seed(seed)
    d = tmp_path / 'tiny-seq-model'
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
    if bias is not None:
        with torch.no_grad():
            model.classifier.weight.zero_()
            model.classifier.bias.copy_(torch.tensor(bias, dtype=torch.float32))
    model.save_pretrained(str(d))
    _tiny_tokenizer().save_pretrained(str(d))
    return d


def _build_student_checkpoint(tmp_path, temperature=1.0, model_id='tiny-test-checkpoint', logit=0.0):
    """Build a minimal valid pooled-student checkpoint + encoder (the
    test_spam_title tiny-checkpoint fixture, generalized): tiny BertConfig
    encoder saved via save_pretrained, a WordLevel fast tokenizer producing
    the four required encoder files, a small best.pt whose head is zeroed
    with ``logit`` on the bias (deterministic logits), calibration.json
    carrying ``temperature``, and a manifest.json carrying BOTH model_id
    and calibration.temperature — ``_read_student_identity`` requires the
    two temperatures to be finite and equal. Everything lands in tmp_path;
    no models/ dependency."""
    import torch
    from transformers import BertConfig, BertModel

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

    _tiny_tokenizer().save_pretrained(str(encoder_dir))
    # transformers 5.x folds special tokens into tokenizer_config.json; the
    # checkpoint validator requires the four legacy encoder files explicitly.
    with open(encoder_dir / 'special_tokens_map.json', 'w') as f:
        json.dump({'pad_token': '[PAD]', 'unk_token': '[UNK]'}, f)

    # best.pt must carry the FULL StudentClassifier state (encoder.* + head.*).
    class _StudentShape(torch.nn.Module):
        def __init__(self, encoder, hidden):
            super().__init__()
            self.encoder = encoder
            self.head = torch.nn.Linear(hidden, 1)

    student = _StudentShape(encoder, config.hidden_size)
    with torch.no_grad():
        student.head.weight.zero_()
        student.head.bias.fill_(float(logit))
    torch.save(student.state_dict(), str(checkpoint_dir / 'best.pt'))

    with open(checkpoint_dir / 'calibration.json', 'w') as f:
        json.dump({'temperature': temperature}, f)
    with open(checkpoint_dir / 'manifest.json', 'w') as f:
        json.dump({'model_id': model_id, 'calibration': {'temperature': temperature}}, f)

    return checkpoint_dir, encoder_dir


class _GatedModel:
    """Fake loaded model whose ``score`` blocks until released — the
    sequencing primitive for admission tests. The wait is bounded so a
    failed test cannot wedge an executor thread forever."""

    def __init__(self, score_value=0.5):
        self.started = threading.Event()
        self.release = threading.Event()
        self.calls = []
        self.score_value = score_value

    def score(self, *args):
        self.calls.append(args)
        self.started.set()
        if not self.release.wait(timeout=30):
            raise RuntimeError('gate never released')
        return self.score_value


class _GatedSequenceModel(_GatedModel):
    """Sequence-shaped gate: answers the backend's kind-resolution probes
    (``primary_index``/``label_index``/``label_names``) before blocking in
    ``score(text, index)``."""

    label_names = ('nothate', 'hate')

    def __init__(self, score_value=0.5):
        super().__init__(score_value)
        self.primary_index = 1

    def label_index(self, kind):
        return self.label_names.index(kind) if kind in self.label_names else None


class _BrokenExecutor:
    """Stands in for the bridge executor after a failed submission."""

    def submit(self, *args, **kwargs):
        raise RuntimeError('executor shut down')

    def shutdown(self, wait=True):
        pass


def _stage_sequence_dir(tmp_path, config=None, weight='model.safetensors', tokenizer_payload='fast'):
    """Fabricate a directory that satisfies (or deliberately violates) the
    checkpoint validator's file-shape contract (fake file contents — the
    guard and identity readers are content-agnostic except config.json)."""
    d = tmp_path / 'model'
    d.mkdir(parents=True, exist_ok=True)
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


def _stage_student_dirs(tmp_path, calibration_temp=1.0, manifest_temp=None, model_id='tiny', omit=()):
    """Fabricate student + encoder dirs satisfying (or violating) the file
    shape without torch. ``omit`` names files to skip. ``manifest_temp``
    defaults to ``calibration_temp`` (an identity card that agrees)."""
    if manifest_temp is None:
        manifest_temp = calibration_temp
    checkpoint_dir = tmp_path / 'checkpoint'
    encoder_dir = tmp_path / 'encoder'
    checkpoint_dir.mkdir(parents=True, exist_ok=True)
    encoder_dir.mkdir(parents=True, exist_ok=True)

    def _write(base, name, payload):
        if name in omit:
            return
        (base / name).write_text(payload)

    _write(checkpoint_dir, 'best.pt', '')  # binary content irrelevant to the readers
    _write(checkpoint_dir, 'calibration.json', json.dumps({'temperature': calibration_temp}))
    _write(
        checkpoint_dir,
        'manifest.json',
        json.dumps({'model_id': model_id, 'calibration': {'temperature': manifest_temp}}),
    )
    for name in ('config.json', 'tokenizer_config.json', 'special_tokens_map.json', 'tokenizer.json'):
        _write(encoder_dir, name, '{}')
    if 'pytorch_model.bin' not in omit:
        (encoder_dir / 'pytorch_model.bin').write_bytes(b'\x00\x01')
    return checkpoint_dir, encoder_dir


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


async def _through_runtime(backend, text, kind=None, outer_timeout=60.0):
    """Invoke the backend the way the runtime will: wrapped in
    asyncio.timeout(60) — the executor converts outer-timeout expiry into
    NodeErrorInfo/Err, the failure mode admission control exists to
    prevent."""
    async with asyncio.timeout(outer_timeout):
        return await backend.evaluate(text, kind)


# ---------------------------------------------------------------------------
# Presence guard (the zero-I/O default-config contract)
# ---------------------------------------------------------------------------


class TestPresenceGuard:
    async def _assert_guard(self, backend, factory_spy):
        assert backend._in_flight == 0, 'guard must run before admission'
        result = await backend.evaluate('some text')
        assert result.outcome == 'skipped_unconfigured'
        assert result.score is None and result.duration is None
        assert backend._in_flight == 0, 'guard path must not touch the admission counter'
        factory_spy.assert_not_called()

    async def test_sequence_missing_dir_is_unconfigured(self):
        spy = MagicMock()
        backend = SequenceClassificationBackend(_make_sequence_spec('/nonexistent/model'), model_factory=spy)
        async with _drained(backend):
            await self._assert_guard(backend, spy)

    async def test_student_missing_dirs_are_unconfigured(self):
        spy = MagicMock()
        backend = PooledStudentBackend(_make_student_spec('/nonexistent/ckpt', '/nonexistent/enc'), model_factory=spy)
        async with _drained(backend):
            await self._assert_guard(backend, spy)

    async def test_sequence_guard_covers_each_required_artifact(self, tmp_path):
        """Every artifact the identity reader requires must be present for
        the guard to pass; removing any one keeps the backend inert."""
        staged = _stage_sequence_dir(tmp_path, config={'id2label': {'0': 'nothate', '1': 'hate'}})
        cases = [None, 'config.json', 'tokenizer_config.json', 'tokenizer.json', 'model.safetensors']
        for missing in cases:
            d = tmp_path / f'case-{missing or "full"}'
            staged_files = {p.name: p.read_bytes() for p in staged.iterdir()}
            d.mkdir()
            for name, payload in staged_files.items():
                if name != missing:
                    (d / name).write_bytes(payload)
            spy = MagicMock()
            backend = SequenceClassificationBackend(_make_sequence_spec(str(d)), model_factory=spy)
            async with _drained(backend):
                result = await backend.evaluate('text')
                if missing is None:
                    assert result.outcome != 'skipped_unconfigured', 'fully staged dir must pass the guard'
                else:
                    assert result.outcome == 'skipped_unconfigured', f'missing {missing} must stay inert'
                    spy.assert_not_called()

    async def test_sequence_guard_rejects_ambiguous_weights(self, tmp_path):
        """Two weight files is a broken staging, not a loadable one — the
        guard (and not the loader) must catch it."""
        d = _stage_sequence_dir(tmp_path, config={'id2label': {'0': 'a', '1': 'b'}})
        (d / 'pytorch_model.bin').write_bytes(b'\x00')
        spy = MagicMock()
        backend = SequenceClassificationBackend(_make_sequence_spec(str(d)), model_factory=spy)
        async with _drained(backend):
            result = await backend.evaluate('text')
            assert result.outcome == 'skipped_unconfigured'
            spy.assert_not_called()

    @pytest.mark.parametrize(
        'missing',
        [
            'best.pt',
            'calibration.json',
            'manifest.json',
            'encoder/config.json',
            'encoder/tokenizer_config.json',
            'encoder/special_tokens_map.json',
            'encoder/tokenizer.json',
            'encoder/pytorch_model.bin',
        ],
    )
    async def test_student_guard_covers_each_required_artifact(self, tmp_path, missing):
        checkpoint_dir, encoder_dir = _stage_student_dirs(tmp_path / missing.replace('/', '_'))
        if missing.startswith('encoder/'):
            (encoder_dir / missing.split('/', 1)[1]).unlink()
        else:
            (checkpoint_dir / missing).unlink()
        spy = MagicMock()
        backend = PooledStudentBackend(_make_student_spec(str(checkpoint_dir), str(encoder_dir)), model_factory=spy)
        async with _drained(backend):
            result = await backend.evaluate('text')
            assert result.outcome == 'skipped_unconfigured'
            spy.assert_not_called()

    async def test_guard_precedes_admission(self, tmp_path):
        """With the admission counter saturated by hand, an unstaged
        directory still yields skipped_unconfigured — the guard runs before
        the admission check, so unconfigured classifiers can never consume
        slots."""
        backend = SequenceClassificationBackend(_make_sequence_spec('/nonexistent/model'))
        async with _drained(backend):
            backend._in_flight = backend.max_in_flight
            result = await backend.evaluate('text')
            assert result.outcome == 'skipped_unconfigured'

    async def test_guard_is_stat_only(self, tmp_path, monkeypatch):
        """The guard path must not read files: if it ever parses config.json
        or hashes weights on the default path, the zero-I/O contract is
        broken. The identity readers and digest helper blow up the test if
        reached."""
        d = _stage_sequence_dir(tmp_path, config={'id2label': {'0': 'a', '1': 'b'}})

        def _must_not_read(*args, **kwargs):
            raise AssertionError('guard path must not read file contents')

        monkeypatch.setattr(local_backends, '_read_sequence_identity', _must_not_read)
        monkeypatch.setattr(local_backends, '_sha256_file', _must_not_read)
        monkeypatch.setattr(local_backends, '_read_student_identity', _must_not_read)
        backend = SequenceClassificationBackend(_make_sequence_spec(str(d)))
        async with _drained(backend):
            result = await backend.evaluate('text')
            # config.json here parses but carries no valid id2label → the
            # LOADER would reject it; the guard only checks presence, so the
            # backend proceeds past the guard. The assertion above is that
            # nothing was READ on the way — any guard-tier file read fails
            # the test via _must_not_read.
            assert result.outcome in ('skipped_unconfigured', 'model_load_failed')


# ---------------------------------------------------------------------------
# Sequence-classification identity card (id2label semantics)
# ---------------------------------------------------------------------------


class TestSequenceIdentity:
    def _identity(self, tmp_path, config, sha256=None, primary='hate'):
        d = _stage_sequence_dir(
            tmp_path / hashlib.sha256(json.dumps(config, sort_keys=True).encode()).hexdigest()[:12], config=config
        )
        return _read_sequence_identity(str(d), sha256, primary)

    def test_happy_path_two_labels(self, tmp_path):
        identity = _read_sequence_identity(
            str(_stage_sequence_dir(tmp_path, config={'id2label': {'0': 'nothate', '1': 'hate'}})), None, 'hate'
        )
        assert identity.label_names == ('nothate', 'hate')
        assert identity.primary_index == 1

    def test_three_labels_accepts_second(self, tmp_path):
        identity = _read_sequence_identity(
            str(_stage_sequence_dir(tmp_path, config={'id2label': {'0': 'a', '1': 'b', '2': 'c'}})), None, 'c'
        )
        assert identity.label_names == ('a', 'b', 'c')
        assert identity.primary_index == 2

    def test_primary_not_among_labels_fails(self, tmp_path):
        d = _stage_sequence_dir(tmp_path, config={'id2label': {'0': 'nothate', '1': 'hate'}})
        with pytest.raises(_ModelLoadError, match='primary_label'):
            _read_sequence_identity(str(d), None, 'spam')

    def test_missing_id2label_fails(self, tmp_path):
        d = _stage_sequence_dir(tmp_path, config={'_num_labels': 2})
        with pytest.raises(_ModelLoadError, match='id2label'):
            _read_sequence_identity(str(d), None, 'hate')

    def test_non_integer_keys_fail(self, tmp_path):
        d = _stage_sequence_dir(tmp_path, config={'id2label': {'zero': 'nothate', 'one': 'hate'}})
        with pytest.raises(_ModelLoadError, match='integer'):
            _read_sequence_identity(str(d), None, 'hate')

    def test_gapped_keys_fail(self, tmp_path):
        d = _stage_sequence_dir(tmp_path, config={'id2label': {'0': 'a', '2': 'b'}})
        with pytest.raises(_ModelLoadError, match='contiguous'):
            _read_sequence_identity(str(d), None, 'b')

    def test_duplicate_names_fail(self, tmp_path):
        d = _stage_sequence_dir(tmp_path, config={'id2label': {'0': 'same', '1': 'same'}})
        with pytest.raises(_ModelLoadError, match='unique'):
            _read_sequence_identity(str(d), None, 'same')

    def test_non_string_values_fail(self, tmp_path):
        d = _stage_sequence_dir(tmp_path, config={'id2label': {'0': 'a', '1': 7}})
        with pytest.raises(_ModelLoadError, match='non-empty strings'):
            _read_sequence_identity(str(d), None, 'a')

    def test_invalid_json_fails(self, tmp_path):
        d = _stage_sequence_dir(tmp_path, config={'id2label': {'0': 'a', '1': 'b'}})
        (d / 'config.json').write_text('{not json')
        with pytest.raises(_ModelLoadError, match='valid JSON'):
            _read_sequence_identity(str(d), None, 'a')

    def test_missing_file_fails(self, tmp_path):
        d = _stage_sequence_dir(tmp_path, config={'id2label': {'0': 'a', '1': 'b'}})
        (d / 'config.json').unlink()
        with pytest.raises(_ModelLoadError, match='missing'):
            _read_sequence_identity(str(d), None, 'a')

    def test_missing_tokenizer_payload_fails(self, tmp_path):
        d = _stage_sequence_dir(tmp_path, config={'id2label': {'0': 'a', '1': 'b'}}, tokenizer_payload=None)
        with pytest.raises(_ModelLoadError, match='tokenizer payload'):
            _read_sequence_identity(str(d), None, 'a')

    def test_legacy_and_wordpiece_payloads_accepted(self, tmp_path):
        for payload in ('legacy', 'wordpiece'):
            d = _stage_sequence_dir(
                tmp_path / payload, config={'id2label': {'0': 'a', '1': 'b'}}, tokenizer_payload=payload
            )
            identity = _read_sequence_identity(str(d), None, 'b')
            assert identity.label_names == ('a', 'b')

    def test_two_weight_files_fail(self, tmp_path):
        d = _stage_sequence_dir(tmp_path, config={'id2label': {'0': 'a', '1': 'b'}})
        (d / 'pytorch_model.bin').write_bytes(b'\x00')
        with pytest.raises(_ModelLoadError, match='exactly one weight'):
            _read_sequence_identity(str(d), None, 'a')

    def test_digest_mismatch_fails(self, tmp_path):
        d = _stage_sequence_dir(tmp_path, config={'id2label': {'0': 'a', '1': 'b'}})
        with pytest.raises(_ModelLoadError, match='sha256 mismatch'):
            _read_sequence_identity(str(d), 'f' * 64, 'a')

    def test_digest_match_passes(self, tmp_path):
        d = _stage_sequence_dir(tmp_path, config={'id2label': {'0': 'a', '1': 'b'}})
        digest = hashlib.sha256((d / 'model.safetensors').read_bytes()).hexdigest()
        identity = _read_sequence_identity(str(d), digest, 'a')
        assert identity.primary_index == 0


# ---------------------------------------------------------------------------
# Pooled-student identity card (temperature semantics)
# ---------------------------------------------------------------------------


class TestStudentIdentity:
    def test_happy_path(self, tmp_path):
        checkpoint_dir, _ = _stage_student_dirs(tmp_path, calibration_temp=1.25, model_id='m-1')
        identity = _read_student_identity(str(checkpoint_dir), None)
        assert identity.temperature == 1.25
        assert identity.model_id == 'm-1'

    def test_missing_checkpoint_file_fails(self, tmp_path):
        checkpoint_dir, _ = _stage_student_dirs(tmp_path)
        (checkpoint_dir / 'manifest.json').unlink()
        with pytest.raises(_ModelLoadError, match='missing'):
            _read_student_identity(str(checkpoint_dir), None)

    def test_invalid_calibration_json_fails(self, tmp_path):
        checkpoint_dir, _ = _stage_student_dirs(tmp_path)
        (checkpoint_dir / 'calibration.json').write_text('{oops')
        with pytest.raises(_ModelLoadError, match='valid JSON'):
            _read_student_identity(str(checkpoint_dir), None)

    def test_temperature_mismatch_between_card_files_fails(self, tmp_path):
        checkpoint_dir, _ = _stage_student_dirs(tmp_path, calibration_temp=1.0, manifest_temp=2.0)
        with pytest.raises(_ModelLoadError, match='temperature mismatch'):
            _read_student_identity(str(checkpoint_dir), None)

    def test_non_positive_temperature_fails(self, tmp_path):
        checkpoint_dir, _ = _stage_student_dirs(tmp_path, calibration_temp=0)
        with pytest.raises(_ModelLoadError, match='temperature'):
            _read_student_identity(str(checkpoint_dir), None)

    def test_huge_integer_temperature_is_non_finite(self, tmp_path):
        """``math.isfinite`` raises OverflowError on huge ints — the reader
        must classify them as non-finite, never leak the overflow."""
        checkpoint_dir, _ = _stage_student_dirs(tmp_path, calibration_temp=10**1000)
        with pytest.raises(_ModelLoadError, match='temperature'):
            _read_student_identity(str(checkpoint_dir), None)

    def test_huge_integer_manifest_temperature_is_non_finite(self, tmp_path):
        checkpoint_dir, _ = _stage_student_dirs(tmp_path, calibration_temp=1.0, manifest_temp=10**1000)
        with pytest.raises(_ModelLoadError, match='manifest'):
            _read_student_identity(str(checkpoint_dir), None)

    def test_digest_mismatch_fails(self, tmp_path):
        checkpoint_dir, _ = _stage_student_dirs(tmp_path)
        with pytest.raises(_ModelLoadError, match='sha256 mismatch'):
            _read_student_identity(str(checkpoint_dir), 'f' * 64)

    def test_non_string_model_id_is_dropped(self, tmp_path):
        checkpoint_dir, _ = _stage_student_dirs(tmp_path, model_id=42)
        identity = _read_student_identity(str(checkpoint_dir), None)
        assert identity.model_id is None


# ---------------------------------------------------------------------------
# Sequence classification: loading + score math over a real tiny checkpoint
# ---------------------------------------------------------------------------


class TestSequenceLoadingAndScoring:
    async def test_tiny_checkpoint_scores_via_bridge(self, tmp_path):
        """Score path: a fixture-built tiny checkpoint passes validation and
        yields a score on the executor bridge (no models/ dependency)."""
        d = _build_sequence_checkpoint(tmp_path, bias=[0.0, 0.0])
        backend = SequenceClassificationBackend(_make_sequence_spec(str(d)))
        async with _drained(backend):
            seen_threads = []
            real_worker = local_backends.LocalBackend._worker_execute

            def _spy(self_backend, text, kind):
                seen_threads.append(threading.current_thread().name)
                return real_worker(self_backend, text, kind)

            original = backend._worker_execute
            backend._worker_execute = lambda text, kind: _spy(backend, text, kind)
            try:
                result = await _through_runtime(backend, 'spam nice title')
            finally:
                backend._worker_execute = original
            assert result.outcome == 'score'
            assert result.score == pytest.approx(0.5)
            assert result.duration is not None and result.duration >= 0
            assert seen_threads and seen_threads[0].startswith('classifier-test-hate'), (
                'the worker wrapper must run on the per-classifier executor thread'
            )

    async def test_positive_bias_gives_softmax_of_bias(self, tmp_path):
        d = _build_sequence_checkpoint(tmp_path, bias=[0.0, 6.0])
        backend = SequenceClassificationBackend(_make_sequence_spec(str(d)))
        async with _drained(backend):
            result = await backend.evaluate('spam nice title')
            expected = math.exp(6.0) / (1.0 + math.exp(6.0))
            assert result.score == pytest.approx(expected, rel=1e-6)
            assert 0.0 <= result.score <= 1.0

    async def test_primary_label_selects_the_default_column(self, tmp_path):
        d = _build_sequence_checkpoint(tmp_path, bias=[0.0, 6.0])
        backend = SequenceClassificationBackend(_make_sequence_spec(str(d), primary_label='nothate'))
        async with _drained(backend):
            result = await backend.evaluate('spam nice title')
            expected_hate = math.exp(6.0) / (1.0 + math.exp(6.0))
            assert result.score == pytest.approx(1.0 - expected_hate, rel=1e-6)

    async def test_score_kind_selects_label_columns(self, tmp_path):
        d = _build_sequence_checkpoint(tmp_path, bias=[0.0, 6.0])
        backend = SequenceClassificationBackend(_make_sequence_spec(str(d)))
        async with _drained(backend):
            hate = await backend.evaluate('spam nice title', kind='hate')
            nothate = await backend.evaluate('spam nice title', kind='nothate')
            assert hate.outcome == nothate.outcome == 'score'
            assert nothate.score == pytest.approx(1.0 - hate.score, abs=1e-6)

    async def test_unknown_kind_fails_open_with_invalid_kind(self, tmp_path):
        d = _build_sequence_checkpoint(tmp_path, bias=[0.0, 6.0])
        backend = SequenceClassificationBackend(_make_sequence_spec(str(d)))
        async with _drained(backend):
            result = await backend.evaluate('spam nice title', kind='bogus')
            assert result.outcome == 'skipped_invalid_kind'
            assert result.score is None

    async def test_kinds_surface_derives_from_id2label_after_load(self, tmp_path):
        d = _build_sequence_checkpoint(tmp_path, bias=[0.0, 6.0])
        backend = SequenceClassificationBackend(_make_sequence_spec(str(d)))
        async with _drained(backend):
            assert backend.kinds is None, 'kinds are unknown until the checkpoint loads'
            await backend.evaluate('spam nice title')
            assert backend.kinds == ('nothate', 'hate')

    async def test_digest_match_loads_and_mismatch_fails_open(self, tmp_path):
        """SHA-256 digest verification against a real tiny checkpoint: the
        configured anchor passes for the true digest and fails the load
        (model_load_failed, model never cached) for a wrong one."""
        d = _build_sequence_checkpoint(tmp_path, bias=[0.0, 6.0])
        digest = hashlib.sha256((d / 'model.safetensors').read_bytes()).hexdigest()

        backend = SequenceClassificationBackend(_make_sequence_spec(str(d), sha256=digest))
        async with _drained(backend):
            result = await backend.evaluate('spam nice title')
            assert result.outcome == 'score'

        backend_bad = SequenceClassificationBackend(_make_sequence_spec(str(d), sha256='f' * 64))
        async with _drained(backend_bad):
            result = await backend_bad.evaluate('spam nice title')
            assert result.outcome == 'model_load_failed'
            assert backend_bad._model is None
            assert backend_bad.kinds is None

    async def test_unknown_primary_label_fails_open(self, tmp_path):
        d = _build_sequence_checkpoint(tmp_path, bias=[0.0, 6.0])
        backend = SequenceClassificationBackend(_make_sequence_spec(str(d), primary_label='spam'))
        async with _drained(backend):
            result = await backend.evaluate('spam nice title')
            assert result.outcome == 'model_load_failed'

    async def test_successful_load_is_cached_across_calls(self, tmp_path):
        d = _build_sequence_checkpoint(tmp_path, bias=[0.0, 6.0])
        fake_model = MagicMock()
        fake_model.primary_index = 1
        fake_model.label_index = lambda kind: {'nothate': 0, 'hate': 1}.get(kind)
        fake_model.label_names = ('nothate', 'hate')
        fake_model.score = lambda text, index: 0.5
        factory = MagicMock(return_value=fake_model)
        backend = SequenceClassificationBackend(_make_sequence_spec(str(d)), model_factory=factory)
        async with _drained(backend):
            first = await backend.evaluate('spam nice title')
            second = await backend.evaluate('spam nice title')
            assert first.outcome == second.outcome == 'score'
            assert factory.call_count == 1, 'the loader must build the model once per process lifetime'

    async def test_failed_load_retries_only_after_suppression_window(self, tmp_path, monkeypatch):
        """60 s retry suppression: within the window executions fail open
        against the cached failure without re-attempting the load; after it
        the load is retried."""
        fake_clock = FakeClock(now=1000.0, step=0.0)
        monkeypatch.setattr(local_backends, '_now', fake_clock)
        d = _build_sequence_checkpoint(tmp_path, bias=[0.0, 6.0])
        attempts = []

        def _factory():
            attempts.append(1)
            raise RuntimeError('transient load failure')

        backend = SequenceClassificationBackend(_make_sequence_spec(str(d)), model_factory=_factory)
        async with _drained(backend):
            first = await backend.evaluate('a')
            second = await backend.evaluate('b')
            assert first.outcome == second.outcome == 'model_load_failed'
            assert len(attempts) == 1, 'within the suppression window the load must not be retried'

            fake_clock.now = 1000.0 + local_backends._LOCAL_MODEL_RETRY_SECONDS + 1.0
            third = await backend.evaluate('c')
            assert third.outcome == 'model_load_failed'
            assert len(attempts) == 2, 'after the suppression window the load must be retried'

    async def test_truncation_defaults_to_128(self, tmp_path):
        """Instrumented boundary: truncation=True, max_length=128 default,
        and an overlong input produces exactly 128 ids."""
        d = _build_sequence_checkpoint(tmp_path, bias=[0.0, 6.0])
        backend = SequenceClassificationBackend(_make_sequence_spec(str(d)))
        async with _drained(backend):
            warm = await backend.evaluate('warm the loader')
            assert warm.outcome == 'score'
            wrapped = backend._model
            real_tok = wrapped._tokenizer

            class _SpyTok:
                def __init__(self, inner):
                    self.inner = inner
                    self.calls = []

                def __call__(self, text, **kwargs):
                    self.calls.append(kwargs)
                    return self.inner(text, **kwargs)

                def __getattr__(self, name):
                    return getattr(self.inner, name)

            spy = _SpyTok(real_tok)
            wrapped._tokenizer = spy
            overlong = ' '.join(['spam', 'nice', 'title'] * 60)  # 180 tokens + specials
            result = await backend.evaluate(overlong)
            assert result.outcome == 'score'
            assert spy.calls, 'tokenizer must have been called'
            last = spy.calls[-1]
            assert last.get('truncation') is True
            assert last.get('max_length') == 128
            assert last.get('padding') is False
            ids = real_tok(overlong, truncation=True, max_length=128)['input_ids']
            assert len(ids) == 128, 'special tokens included, produced length must be exactly 128'
            wrapped._tokenizer = real_tok

    async def test_truncation_max_length_is_configurable(self, tmp_path):
        d = _build_sequence_checkpoint(tmp_path, bias=[0.0, 6.0])
        backend = SequenceClassificationBackend(_make_sequence_spec(str(d), truncation_max_length=16))
        async with _drained(backend):
            warm = await backend.evaluate('warm the loader')
            assert warm.outcome == 'score'
            wrapped = backend._model
            real_tok = wrapped._tokenizer
            overlong = ' '.join(['spam', 'nice', 'title'] * 20)
            result = await backend.evaluate(overlong)
            assert result.outcome == 'score'
            ids = real_tok(overlong, truncation=True, max_length=16)['input_ids']
            assert len(ids) == 16
            assert wrapped.max_length == 16

    async def test_non_finite_output_fails_open(self, tmp_path):
        """A model that returns a non-finite probability becomes
        inference_error — never a fabricated score."""
        d = _build_sequence_checkpoint(tmp_path, bias=[0.0, 6.0])
        nan_model = MagicMock()
        nan_model.primary_index = 1
        nan_model.label_index = lambda kind: {'nothate': 0, 'hate': 1}.get(kind)
        nan_model.label_names = ('nothate', 'hate')
        nan_model.score = lambda text, index: None
        backend = SequenceClassificationBackend(_make_sequence_spec(str(d)), model_factory=lambda: nan_model)
        async with _drained(backend):
            result = await backend.evaluate('spam nice title')
            assert result.outcome == 'inference_error'


# ---------------------------------------------------------------------------
# Pooled student: loading + score math over a real tiny checkpoint
# ---------------------------------------------------------------------------


class TestStudentLoadingAndScoring:
    async def test_tiny_checkpoint_scores_via_bridge(self, tmp_path):
        """Score path: a fixture-built tiny student checkpoint passes the
        identity card and yields the calibrated score on the bridge."""
        checkpoint_dir, encoder_dir = _build_student_checkpoint(tmp_path, temperature=1.0, logit=2.0)
        backend = PooledStudentBackend(_make_student_spec(str(checkpoint_dir), str(encoder_dir)))
        async with _drained(backend):
            seen_threads = []
            real_worker = local_backends.LocalBackend._worker_execute

            def _spy(b, text, kind):
                seen_threads.append(threading.current_thread().name)
                return real_worker(b, text, kind)

            original = backend._worker_execute
            backend._worker_execute = lambda text, kind: _spy(backend, text, kind)
            try:
                result = await _through_runtime(backend, 'spam title')
            finally:
                backend._worker_execute = original
            expected = 1.0 / (1.0 + math.exp(-2.0))
            assert result.outcome == 'score'
            assert result.score == pytest.approx(expected, rel=1e-6)
            assert seen_threads and seen_threads[0].startswith('classifier-test-spam-title')

    async def test_temperature_calibration_divides_the_logit(self, tmp_path):
        checkpoint_dir, encoder_dir = _build_student_checkpoint(tmp_path, temperature=2.0, logit=2.0)
        backend = PooledStudentBackend(_make_student_spec(str(checkpoint_dir), str(encoder_dir)))
        async with _drained(backend):
            result = await backend.evaluate('spam title')
            expected = 1.0 / (1.0 + math.exp(-1.0))  # sigmoid(2/2)
            assert result.score == pytest.approx(expected, rel=1e-6)
            assert backend._model.temperature == 2.0
            assert backend._model.model_id == 'tiny-test-checkpoint'

    async def test_implicit_kind_and_invalid_kind(self, tmp_path):
        checkpoint_dir, encoder_dir = _build_student_checkpoint(tmp_path, logit=0.0)
        backend = PooledStudentBackend(_make_student_spec(str(checkpoint_dir), str(encoder_dir)))
        async with _drained(backend):
            assert backend.kinds == (POOLED_STUDENT_KIND,)
            explicit = await backend.evaluate('spam title', kind=POOLED_STUDENT_KIND)
            default = await backend.evaluate('spam title')
            assert explicit.outcome == default.outcome == 'score'
            assert explicit.score == pytest.approx(default.score)
            bogus = await backend.evaluate('spam title', kind='bogus')
            assert bogus.outcome == 'skipped_invalid_kind'

    async def test_digest_mismatch_fails_open(self, tmp_path):
        checkpoint_dir, encoder_dir = _build_student_checkpoint(tmp_path)
        backend = PooledStudentBackend(_make_student_spec(str(checkpoint_dir), str(encoder_dir), sha256='f' * 64))
        async with _drained(backend):
            result = await backend.evaluate('spam title')
            assert result.outcome == 'model_load_failed'
            assert backend._model is None

    async def test_temperature_card_mismatch_fails_open(self, tmp_path):
        checkpoint_dir, encoder_dir = _stage_student_dirs(tmp_path, calibration_temp=1.0, manifest_temp=9.9)
        backend = PooledStudentBackend(_make_student_spec(str(checkpoint_dir), str(encoder_dir)))
        async with _drained(backend):
            result = await backend.evaluate('spam title')
            assert result.outcome == 'model_load_failed'

    async def test_failed_load_retry_suppression(self, tmp_path, monkeypatch):
        fake_clock = FakeClock(now=1000.0, step=0.0)
        monkeypatch.setattr(local_backends, '_now', fake_clock)
        checkpoint_dir, encoder_dir = _build_student_checkpoint(tmp_path)
        attempts = []

        def _factory():
            attempts.append(1)
            raise _ModelLoadError('deterministic validation failure')

        backend = PooledStudentBackend(
            _make_student_spec(str(checkpoint_dir), str(encoder_dir)), model_factory=_factory
        )
        async with _drained(backend):
            first = await backend.evaluate('a')
            second = await backend.evaluate('b')
            assert first.outcome == second.outcome == 'model_load_failed'
            assert len(attempts) == 1
            fake_clock.now = 1000.0 + local_backends._LOCAL_MODEL_RETRY_SECONDS + 1.0
            await backend.evaluate('c')
            assert len(attempts) == 2


# ---------------------------------------------------------------------------
# Runtime tuning-value degradation (field-level, independent)
# ---------------------------------------------------------------------------


class TestRuntimeDegradation:
    def test_torch_threads_degrades_independently(self, tmp_path):
        d = str(tmp_path)
        cases_bad = [0, -5, True, 2.5, '8', []]
        for value in cases_bad:
            backend = SequenceClassificationBackend(_make_sequence_spec(d, torch_threads=value))
            assert backend.torch_threads == 4, f'torch_threads={value!r} must degrade to the default'
        assert SequenceClassificationBackend(_make_sequence_spec(d, torch_threads=None)).torch_threads == 4
        assert SequenceClassificationBackend(_make_sequence_spec(d, torch_threads=2)).torch_threads == 2
        cpu = os.cpu_count() or 4
        assert SequenceClassificationBackend(_make_sequence_spec(d, torch_threads=9999)).torch_threads == cpu

    def test_score_timeout_degrades_independently(self, tmp_path):
        d = str(tmp_path)
        cases_bad = [0, -1, True, '30', float('nan'), float('inf'), 60.0, 61, 10**1000]
        for value in cases_bad:
            backend = SequenceClassificationBackend(_make_sequence_spec(d, score_timeout=value))
            assert backend.score_timeout == 30.0, f'score_timeout={value!r} must degrade to the default'
        assert SequenceClassificationBackend(_make_sequence_spec(d, score_timeout=None)).score_timeout == 30.0
        assert SequenceClassificationBackend(_make_sequence_spec(d, score_timeout=45)).score_timeout == 45.0
        assert _MAX_SCORE_TIMEOUT == 60.0
        assert 30.0 < _MAX_SCORE_TIMEOUT

    def test_max_in_flight_degrades_independently(self, tmp_path):
        d = str(tmp_path)
        cases_bad = [0, -1, True, '2', 2.5]
        for value in cases_bad:
            backend = SequenceClassificationBackend(_make_sequence_spec(d, max_in_flight=value))
            assert backend.max_in_flight == 2, f'max_in_flight={value!r} must degrade to the default'
        assert SequenceClassificationBackend(_make_sequence_spec(d, max_in_flight=None)).max_in_flight == 2
        assert SequenceClassificationBackend(_make_sequence_spec(d, max_in_flight=1)).max_in_flight == 1

    def test_truncation_max_length_degrades_independently(self, tmp_path):
        d = str(tmp_path)
        cases_bad = [0, -4, True, '64', 8.0]
        for value in cases_bad:
            backend = SequenceClassificationBackend(_make_sequence_spec(d, truncation_max_length=value))
            assert backend.max_length_tokens == 128, f'truncation_max_length={value!r} must degrade to the default'
        assert (
            SequenceClassificationBackend(_make_sequence_spec(d, truncation_max_length=None)).max_length_tokens == 128
        )
        assert SequenceClassificationBackend(_make_sequence_spec(d, truncation_max_length=64)).max_length_tokens == 64

    def test_one_malformed_value_never_skips_the_others(self, tmp_path):
        """The hate_score __init__ discipline: each field parses
        independently."""
        backend = SequenceClassificationBackend(
            _make_sequence_spec(str(tmp_path), torch_threads='bogus', score_timeout=45, max_in_flight=3)
        )
        assert backend.torch_threads == 4  # degraded
        assert backend.score_timeout == 45.0  # respected
        assert backend.max_in_flight == 3  # respected


# ---------------------------------------------------------------------------
# Admission + lifecycle (worker-owned slots, bridge, isolation)
# ---------------------------------------------------------------------------


class TestAdmissionAndLifecycle:
    def _gated_sequence_backend(self, tmp_path, max_in_flight=2, score_timeout=30.0):
        """A backend whose staged dir passes the presence guard and whose
        factory hands back a gated fake model."""
        d = _stage_sequence_dir(Path(tmp_path) / 'staged', config={'id2label': {'0': 'nothate', '1': 'hate'}})
        gates = []
        state = {}

        def _factory():
            model = state.get('model')
            if model is None:
                model = _GatedSequenceModel()
                state['model'] = model
                gates.append(model)
            return model

        backend = SequenceClassificationBackend(
            _make_sequence_spec(d, max_in_flight=max_in_flight, score_timeout=score_timeout),
            model_factory=_factory,
        )
        return backend, gates

    async def test_saturation_returns_overloaded_immediately(self, tmp_path):
        """One running + one queued; the third call fails open with
        skipped_overloaded instead of queueing unboundedly — well inside the
        outer runtime budget."""
        backend, gates = self._gated_sequence_backend(tmp_path, max_in_flight=2, score_timeout=30.0)
        async with _drained(backend):
            tasks = [asyncio.create_task(_through_runtime(backend, f'text-{i}', outer_timeout=5.0)) for i in range(2)]
            assert await _wait_until(lambda: gates and gates[0].started.is_set()), 'first call must reach the model'
            assert await _wait_until(lambda: backend._in_flight == 2), 'both slots must be admitted'

            third = await asyncio.wait_for(backend.evaluate('third'), timeout=0.5)
            assert third.outcome == 'skipped_overloaded'
            assert third.score is None
        for gate in gates:
            gate.release.set()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def test_timeout_keeps_the_slot_until_the_thread_finishes(self, tmp_path):
        """On internal-deadline expiry only the shield is cancelled; the
        admitted thread work continues and its wrapper releases the slot —
        repeated timed-out calls cannot pile up executor work."""
        backend, gates = self._gated_sequence_backend(tmp_path, max_in_flight=2, score_timeout=0.2)
        async with _drained(backend):
            result = await asyncio.wait_for(backend.evaluate('slow'), timeout=5.0)
            assert result.outcome == 'inference_timeout'
            assert backend._in_flight == 1, 'the timed-out caller must NOT free the slot'
            gates[0].release.set()
            assert await _wait_until(lambda: backend._in_flight == 0), 'the wrapper releases the slot in finally'
            # The executor accepted no new work beyond the bound: the next
            # call goes through cleanly.
            gates[0].release.set()
            followup = await asyncio.wait_for(backend.evaluate('again'), timeout=5.0)
            assert followup.outcome in ('score', 'inference_timeout')

    async def test_internal_deadline_beats_outer_runtime_timeout(self, tmp_path):
        """A single admitted call whose inference overruns the internal
        deadline returns None through the runtime wrapper — the outer
        asyncio.timeout (class budget) must never fire."""
        backend, gates = self._gated_sequence_backend(tmp_path, score_timeout=0.2)
        async with _drained(backend):
            result = await asyncio.wait_for(_through_runtime(backend, 'a', outer_timeout=1.0), timeout=0.9)
            assert result.outcome == 'inference_timeout'
            gates[0].release.set()

    async def test_cancellation_propagates_and_slot_is_released_late(self, tmp_path):
        """Caller cancellation is the one exception to the fail-open
        contract: it propagates, publishes nothing, and the admitted work
        keeps running so its wrapper releases the slot."""
        backend, gates = self._gated_sequence_backend(tmp_path)
        async with _drained(backend):
            task = asyncio.create_task(backend.evaluate('cancel-me'))
            assert await _wait_until(lambda: gates and gates[0].started.is_set())
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert backend._in_flight == 1, 'cancelled caller must not free the slot early'
            gates[0].release.set()
            assert await _wait_until(lambda: backend._in_flight == 0)

    async def test_executor_submission_failure_fails_open_and_releases(self, tmp_path):
        backend, gates = self._gated_sequence_backend(tmp_path)
        async with _drained(backend):
            backend._executor_instance = _BrokenExecutor()
            result = await backend.evaluate('text')
            assert result.outcome == 'inference_error'
            assert backend._in_flight == 0, 'submission failure must release the slot inline'
        assert gates == [], 'the loader must never have run'

    async def test_per_classifier_isolation(self, tmp_path):
        """Two classifiers load, gate, and admit independently: separate
        executors, separate loaders, separate counters."""
        backend_a, gates_a = self._gated_sequence_backend(tmp_path / 'a')
        backend_b, gates_b = self._gated_sequence_backend(tmp_path / 'b')
        async with _drained(backend_a), _drained(backend_b):
            task_a = asyncio.create_task(backend_a.evaluate('a'))
            assert await _wait_until(lambda: gates_a and gates_a[0].started.is_set())
            task_b = asyncio.create_task(backend_b.evaluate('b'))
            assert await _wait_until(lambda: gates_b and gates_b[0].started.is_set()), (
                'a second classifier must not be blocked behind the first'
            )
            assert backend_a._in_flight == 1 and backend_b._in_flight == 1
            gates_a[0].release.set()
            gates_b[0].release.set()
            result_a = await asyncio.wait_for(task_a, timeout=5.0)
            result_b = await asyncio.wait_for(task_b, timeout=5.0)
            assert result_a.outcome == result_b.outcome == 'score'

    async def test_bridge_thread_is_per_classifier(self, tmp_path):
        names = []

        def _factory():
            class _RecordingModel:
                label_names = ('nothate', 'hate')
                primary_index = 1

                def label_index(self, kind):
                    return {'nothate': 0, 'hate': 1}.get(kind)

                def score(self, text, index):
                    names.append(threading.current_thread().name)
                    return 0.5

            return _RecordingModel()

        backend = SequenceClassificationBackend(
            _make_sequence_spec(
                _stage_sequence_dir(tmp_path / 'staged', config={'id2label': {'0': 'nothate', '1': 'hate'}})
            ),
            model_factory=_factory,
        )
        async with _drained(backend):
            result = await backend.evaluate('text')
            assert result.outcome == 'score'
            assert names and names[0].startswith('classifier-test-hate'), (
                f'worker must run on the classifier-test-hate thread, got {names}'
            )


# ---------------------------------------------------------------------------
# Dependency-missing path + module import invariant
# ---------------------------------------------------------------------------


class TestDependencyMissing:
    async def test_import_error_maps_to_dependency_missing(self, tmp_path, monkeypatch):
        d = _stage_sequence_dir(tmp_path / 'staged', config={'id2label': {'0': 'nothate', '1': 'hate'}})
        attempts = []
        fake_clock = FakeClock(now=1000.0, step=0.0)
        monkeypatch.setattr(local_backends, '_now', fake_clock)

        def _factory():
            attempts.append(1)
            raise ImportError('torch blocked for test')

        backend = SequenceClassificationBackend(_make_sequence_spec(d), model_factory=_factory)
        async with _drained(backend):
            first = await backend.evaluate('a')
            assert first.outcome == 'dependency_missing'
            second = await backend.evaluate('b')
            assert second.outcome == 'dependency_missing'
            assert len(attempts) == 1, 'the missing-dependency load must be retry-suppressed too'

    async def test_dependency_warning_is_emitted_once(self, tmp_path, monkeypatch, caplog):
        d = _stage_sequence_dir(tmp_path / 'staged', config={'id2label': {'0': 'nothate', '1': 'hate'}})
        monkeypatch.setattr(local_backends, '_DEPENDENCY_WARNED', False)

        def _factory():
            raise ImportError('torch blocked for test')

        backend = SequenceClassificationBackend(_make_sequence_spec(d), model_factory=_factory)
        async with _drained(backend):
            with caplog.at_level('WARNING', logger='udfs.classifiers.backends.local'):
                await backend.evaluate('a')
                await backend.evaluate('b')
        warnings = [r for r in caplog.records if 'torch/transformers unavailable' in r.message]
        assert len(warnings) == 1, 'the dependency warning is a one-time static message'

    def test_module_has_no_top_level_torch_import(self):
        """Registration imports the backend modules at startup and the
        worker/UI images share the plugin code: no top-level torch or
        transformers import may appear in the module."""
        source = Path(local_backends.__file__).read_text(encoding='utf-8')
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

    def test_module_imports_with_torch_blocked(self):
        """Subprocess check: import the backend module with torch and
        transformers hard-blocked via a meta-path finder."""
        code = (
            'import sys, importlib.abc\n'
            'class _Blocker(importlib.abc.MetaPathFinder):\n'
            '    def find_spec(self, fullname, path=None, target=None):\n'
            "        if fullname.split('.')[0] in ('torch', 'transformers'):\n"
            "            raise ImportError(fullname + ' blocked for test')\n"
            '        return None\n'
            'sys.meta_path.insert(0, _Blocker())\n'
            "sys.path.insert(0, 'src')\n"
            'import udfs.classifiers.backends.local\n'
            "print('ok')\n"
        )
        result = subprocess.run(
            [sys.executable, '-c', code],
            cwd=str(PLUGINS_ROOT),
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert result.returncode == 0, f'stdout={result.stdout}\nstderr={result.stderr}'
        assert 'ok' in result.stdout


# ---------------------------------------------------------------------------
# Fail-open logging discipline
# ---------------------------------------------------------------------------


class TestFailOpenLogging:
    async def test_load_error_logs_exception_type_only(self, tmp_path, caplog):
        d = _stage_sequence_dir(tmp_path / 'staged', config={'id2label': {'0': 'nothate', '1': 'hate'}})

        def _factory():
            raise RuntimeError('secret /filesystem/path content boom')

        backend = SequenceClassificationBackend(_make_sequence_spec(d), model_factory=_factory)
        async with _drained(backend):
            with caplog.at_level('WARNING', logger='udfs.classifiers.backends.local'):
                result = await backend.evaluate('a')
        assert result.outcome == 'model_load_failed'
        messages = [r.message for r in caplog.records]
        assert any('exception=RuntimeError' in m for m in messages)
        assert all('secret' not in m and 'boom' not in m for m in messages), (
            'load-error logs must never quote exception text (could carry paths)'
        )

    async def test_inference_error_logs_exception_type_only(self, tmp_path, caplog):
        d = _stage_sequence_dir(tmp_path / 'staged', config={'id2label': {'0': 'nothate', '1': 'hate'}})

        class _ExplodingSequenceModel(_GatedSequenceModel):
            def score(self, text, index):
                raise RuntimeError('secret post content exploded')

        backend = SequenceClassificationBackend(_make_sequence_spec(d), model_factory=lambda: _ExplodingSequenceModel())
        async with _drained(backend):
            with caplog.at_level('WARNING', logger='udfs.classifiers.backends.local'):
                result = await backend.evaluate('a')
        assert result.outcome == 'inference_error'
        messages = [r.message for r in caplog.records]
        assert any('exception=RuntimeError' in m for m in messages)
        assert all('secret' not in m and 'exploded' not in m for m in messages), (
            'inference-error logs must never quote exception text (could carry post content)'
        )

    async def test_every_failure_mode_yields_a_structured_result(self, tmp_path):
        """The fail-open table: each failure mode resolves to its outcome
        label with no score and no exception escaping evaluate()."""
        d = _stage_sequence_dir(tmp_path / 'staged', config={'id2label': {'0': 'nothate', '1': 'hate'}})

        class _NaNModel(_GatedSequenceModel):
            def score(self, text, index):
                return float('nan')

        def _raising_factory():
            raise RuntimeError('x')

        cases = [
            ('inference_error', lambda: _NaNModel()),
            ('model_load_failed', _raising_factory),
        ]
        for expected_outcome, factory in cases:
            backend = SequenceClassificationBackend(_make_sequence_spec(d), model_factory=factory)
            async with _drained(backend):
                result = await backend.evaluate('text')
                assert isinstance(result, local_backends.LocalScoreResult)
                assert result.outcome == expected_outcome
                assert result.score is None


# ---------------------------------------------------------------------------
# Gated real-checkpoint smoke fixtures — run only where models/ is staged
# ---------------------------------------------------------------------------


@pytest.mark.local_model
@pytest.mark.skipif(not HATE_STAGED, reason='models/example-hate is not staged (see models/README.md)')
class TestLocalModelSmokeSequence:
    async def test_local_model_smoke_fixtures(self):
        """Pinned digest matches the staged weights; recorded probe scores
        reproduce (±0.01); the higher-scoring index maps to the label string
        'hate' (guards future checkpoint swaps against silent label
        inversion)."""
        staged = MODELS_DIR / 'example-hate' / 'model.safetensors'
        digest = hashlib.sha256(staged.read_bytes()).hexdigest()
        assert digest == EXAMPLE_HATE_SHA256, (
            'staged model.safetensors digest diverged from the pinned anchor; '
            'regenerate fixtures + digest together per models/README.md'
        )

        backend = SequenceClassificationBackend(
            _make_sequence_spec(str(MODELS_DIR / 'example-hate'), sha256=EXAMPLE_HATE_SHA256)
        )
        async with _drained(backend):
            result = await backend.evaluate(_HATE_PROBE_HATEFUL)
            assert result.outcome == 'score'
            assert backend.kinds == ('nothate', 'hate'), f'unexpected label mapping: {backend.kinds}'

        wrapped = local_backends._build_sequence_model(
            str(MODELS_DIR / 'example-hate'), threads=1, primary_label='hate', expected_sha256=EXAMPLE_HATE_SHA256
        )
        for text, expected in _HATE_PROBE_EXPECTED.items():
            got = wrapped.score(text, wrapped.primary_index)
            assert got == pytest.approx(expected, abs=0.01), f'{text[:40]!r}: got {got}, expected {expected}'

        hateful = wrapped.score(_HATE_PROBE_HATEFUL, wrapped.primary_index)
        benign = wrapped.score(_HATE_PROBE_BENIGN, wrapped.primary_index)
        assert hateful > benign

        import torch

        id2label = wrapped._model.config.id2label
        labels = {int(k): v for k, v in id2label.items()}
        b = wrapped._tokenizer(_HATE_PROBE_HATEFUL, truncation=True, max_length=128, return_tensors='pt')
        with torch.no_grad():
            out = wrapped._model(**{'input_ids': b['input_ids'], 'attention_mask': b['attention_mask']})
        probs = torch.softmax(out.logits[0], dim=-1).tolist()
        argmax_index = probs.index(max(probs))
        assert labels[argmax_index] == 'hate', (
            f'argmax label is {labels[argmax_index]!r}, not hate — checkpoint swap inverted the mapping'
        )

    async def test_local_model_sha256_anchor(self):
        staged = MODELS_DIR / 'example-hate' / 'model.safetensors'
        assert hashlib.sha256(staged.read_bytes()).hexdigest() == EXAMPLE_HATE_SHA256


def _logit_from_probability(probability: float, temperature: float) -> float:
    """Invert the calibrated score to recover the raw logit (the smoke
    test's binding constraint: near sigmoid saturation a probability
    tolerance is nearly free, so logit drift is what actually catches a
    wrong pooling / temperature / tokenizer port)."""
    return temperature * math.log(probability / (1.0 - probability))


@pytest.mark.local_model
@pytest.mark.skipif(not STUDENT_STAGED, reason='models/example-spam-title is not staged (see models/README.md)')
class TestLocalModelSmokeStudent:
    async def test_local_model_smoke_fixtures(self):
        """The production loader reproduces the recorded lab fixtures on
        both logit (±0.10) and probability (±0.01)."""
        checkpoint_dir = str(MODELS_DIR / 'example-spam-title' / 'student')
        encoder_dir = str(MODELS_DIR / 'example-spam-title' / 'encoder')

        backend = PooledStudentBackend(_make_student_spec(checkpoint_dir, encoder_dir, sha256=EXAMPLE_STUDENT_SHA256))
        async with _drained(backend):
            result = await backend.evaluate('warm the loader')
            assert result.outcome == 'score', f'model failed to load (outcome={result.outcome})'
            assert backend._model.temperature == pytest.approx(_STUDENT_PROBE_TEMPERATURE)
            assert backend._model.model_id == _STUDENT_PROBE_MODEL_ID

            for row_id, title, expected_logit, expected_probability in _STUDENT_PROBE_FIXTURES:
                probability = backend._model.score(title)
                assert probability is not None, row_id
                assert probability == pytest.approx(expected_probability, abs=0.01), (
                    f'{row_id}: probability {probability} vs recorded {expected_probability}'
                )
                recovered_logit = _logit_from_probability(probability, backend._model.temperature)
                assert recovered_logit == pytest.approx(expected_logit, abs=0.10), (
                    f'{row_id}: logit {recovered_logit} vs recorded {expected_logit}'
                )

    async def test_local_model_sha256_anchor(self):
        staged = MODELS_DIR / 'example-spam-title' / 'student' / 'best.pt'
        assert hashlib.sha256(staged.read_bytes()).hexdigest() == EXAMPLE_STUDENT_SHA256
