"""Tests for the SkywatchDetectLanguage UDF (udfs/lang_detect.py).

Covers the fail-open contract (guards, no-linguistic-content guard, loader,
dependency, saturation, internal deadline, cancellation), threshold
semantics, the raw-value LRU memo (including cross-threshold re-decision),
single-count caller-owned outcome publication, worker-owned admission slot
lifecycle, the module import invariant (lingua blocked), the executor
bridge, real-lingua detection on the motivating French COP31 strings, the
fresh-interpreter event-loop heartbeat gate, the engine-validated
rules-integration guide, and the docs contract.

The loader's factory is faked everywhere except the real-detection,
threshold-integration, guide, and heartbeat suites; no test touches the
network (lingua is fully offline). Admission tests construct their OWN
executor instance and drain it before asserting, so late thread callbacks
cannot corrupt later tests. lingua is a runtime dependency, so real-model
tests need no ``local_model`` marker (unlike the torch scorers).

Guide-contract discipline: every ``sml`` fenced block in
``skywatch_plugins/docs/language-detection.md`` is extracted and compiled
against the real engine (``validate_and_push``) here — the doc is the
single source of truth for its snippets. ``sml-partial`` blocks are
illustrative and deliberately not compiled.
"""

import ast
import asyncio
import contextlib
import re
import subprocess
import sys
import threading
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
import udfs.lang_detect as lang_detect
from prometheus_client import REGISTRY
from udfs.lang_detect import (
    _CLASS_TIMEOUT,
    _DEFAULT_LANG_TIMEOUT,
    _DEFAULT_MIN_CONFIDENCE,
    _LOCAL_MODEL_RETRY_SECONDS,
    _MAX_IN_FLIGHT,
    _MAX_TEXT_CHARS,
    _MEMO_MAX_ENTRIES,
    _MIN_ALPHA_CHARS,
    SkywatchDetectLanguage,
    SkywatchDetectLanguageArguments,
    _parse_lang_timeout,
    _parse_min_confidence,
)

# ---------------------------------------------------------------------------
# Shared fixtures / helpers
# ---------------------------------------------------------------------------

REPO_ROOT = Path(__file__).resolve().parents[3]
SRC_ROOT = Path(__file__).resolve().parents[2] / 'src'
PLUGINS_ROOT = REPO_ROOT / 'skywatch_plugins'
MODELS_README = REPO_ROOT / 'models' / 'README.md'
GUIDE_DOC = PLUGINS_ROOT / 'docs' / 'language-detection.md'

# The embed-card title of the motivating post (French COP31 news, labeled
# contains-slur because "retard" is French for "delay"). Recorded against
# lingua 2.2.0 on 2026-11-25: top confidence 0.899, reproduced in every run
# (deterministic FST models). Regenerate together with the heartbeat script's
# recorded anchors when upgrading lingua.
COP31_TITLE = 'La « pire de toutes les COP » touche à sa fin sans accord et avec un retard historique'
RECORDED_COP_CONFIDENCE = 0.899
ENGLISH_CONTROL = 'This is a plain English sentence about ordinary daily life and current events.'
NOISE_INPUT = '🚨🚨🚨 🔥 https://example.com/whatever'
EMOJI_ONLY = '🚨🚨🚨 🔥 💯 ✅'
MIXED_URL_FRENCH = (
    'La conférence sur le climat touche à sa fin sans aucun accord entre les pays participants '
    'https://example.com/cop31'
)

# ~640 chars: the longest realistic post-length input (Bluesky posts cap
# well below this, but embed-card titles/descriptions can run long).
LONG_TEXT_640 = ('SkyWatch processes every post on the public firehose and classifies language in place. ' * 8)[:640]


def _mock_args(text='Some post text', when_all=None):
    args = MagicMock(spec=SkywatchDetectLanguageArguments)
    args.text = text
    args.when_all = when_all if when_all is not None else [True]
    return args


def _make_udf(enabled=None, min_confidence=None, lang_timeout=None):
    with patch('udfs.lang_detect.CONFIG.instance') as mock_config:
        cfg = mock_config.return_value

        def get_bool(key, default=None):
            if key == 'OSPREY_LANG_DETECT_ENABLED':
                return enabled if enabled is not None else default
            return default

        def get_float(key, default=None):
            if key == 'OSPREY_LANG_MIN_CONFIDENCE':
                return min_confidence if min_confidence is not None else default
            if key == 'OSPREY_LANG_DETECT_TIMEOUT':
                return lang_timeout if lang_timeout is not None else default
            return default

        cfg.get_bool.side_effect = get_bool
        cfg.get_float.side_effect = get_float

        udf = SkywatchDetectLanguage(MagicMock(), _mock_args())
    return udf


def _count(sample: str, labels=None) -> float:
    value = REGISTRY.get_sample_value(sample, labels)
    return 0.0 if value is None else value


def _evaluations(outcome: str) -> float:
    return _count('osprey_lang_detect_evaluations_total', {'outcome': outcome})


def _confidence_histogram_count() -> float:
    return _count('osprey_lang_detect_confidence_count')


def _duration_histogram_count() -> float:
    return _count('osprey_lang_detect_inference_duration_seconds_count')


def _results(language: str) -> float:
    return _count('osprey_lang_detect_results_total', {'language': language})


def _gauge() -> float:
    value = REGISTRY.get_sample_value('osprey_lang_detect_model_loaded')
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

    The cached detector, the failed-load timestamp/outcome, the one-time
    dependency-warning flag, the memo, and the admission counter are
    module-level; without resetting them an earlier test's state would leak
    into later tests (lingua's natively-shared models stay warm across
    tests — that is fine, only the single-flight bookkeeping is reset).
    Admission tests own their executors and drain them themselves.
    """
    monkeypatch.setattr(lang_detect, '_DETECTOR', None)
    monkeypatch.setattr(lang_detect, '_DETECTOR_LOAD_FAILED_AT', None)
    monkeypatch.setattr(lang_detect, '_LAST_LOAD_OUTCOME', None)
    monkeypatch.setattr(lang_detect, '_DEPENDENCY_WARNED', False)
    with lang_detect._MEMO_LOCK:
        lang_detect._MEMO.clear()
    lang_detect._reset_admission()
    yield
    lang_detect._reset_admission()


@pytest.fixture
def clock(monkeypatch):
    """Injectable clock wired into the module's _now indirection."""
    fake = FakeClock(step=0.02)
    monkeypatch.setattr(lang_detect, '_now', fake)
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


# ---------------------------------------------------------------------------
# Fake lingua objects (the loader factory seam)
# ---------------------------------------------------------------------------


class _FakeIso:
    def __init__(self, name):
        self.name = name


class _FakeLang:
    """Language stand-in: a 639-1 enum-ish object (name 'FR' → 'fr'), with a
    639-3-only shape when iso1_name is None."""

    def __init__(self, iso1_name, iso3_name=None):
        self.iso_code_639_1 = _FakeIso(iso1_name) if iso1_name is not None else None
        self.iso_code_639_3 = _FakeIso(iso3_name) if iso3_name is not None else None


class _ConfidenceValue:
    def __init__(self, language, value):
        self.language = language
        self.value = value


class _FakeDetector:
    """Fast fake detector: fixed top code/confidence, records calls."""

    def __init__(self, code='FR', confidence=0.9):
        self.code = code
        self.confidence = confidence
        self.calls: list = []

    def compute_language_confidence_values(self, text):
        self.calls.append(text)
        return [_ConfidenceValue(_FakeLang(self.code), self.confidence)]


class _GatedDetector:
    """Fake detector whose detection blocks until released — the sequencing
    primitive for admission tests. The wait is bounded so a failed test
    cannot wedge an executor thread forever."""

    def __init__(self, code='FR', confidence=0.9):
        self.code = code
        self.confidence = confidence
        self.started = threading.Event()
        self.release = threading.Event()
        self.calls: list = []

    def compute_language_confidence_values(self, text):
        self.calls.append(text)
        self.started.set()
        self.release.wait(timeout=10)
        return [_ConfidenceValue(_FakeLang(self.code), self.confidence)]


@contextlib.contextmanager
def _own_executor(monkeypatch, name='lang-test'):
    """A test-owned single-worker executor patched in as _LANG_EXECUTOR,
    always drained on exit so late thread callbacks cannot leak."""
    from concurrent.futures import ThreadPoolExecutor

    executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix=name)
    monkeypatch.setattr(lang_detect, '_LANG_EXECUTOR', executor)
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
# Pure helpers: iso code, content guard, config parsing
# ---------------------------------------------------------------------------


class TestIsoCode:
    def test_iso1_name_lowercased(self):
        assert lang_detect._iso_code(_FakeLang('FR')) == 'fr'

    def test_iso1_missing_falls_back_to_iso3(self):
        assert lang_detect._iso_code(_FakeLang(None, 'FRA')) == 'fra'

    def test_both_missing_returns_none(self):
        assert lang_detect._iso_code(_FakeLang(None, None)) is None


class TestContentGuardUnit:
    """The guard is a pure function — unit-test the strip/count directly."""

    @pytest.mark.parametrize(
        'text',
        [
            'https://example.com/whatever',
            'http://example.com/a/b?c=d',
            'HTTPS://example.com/whatever',
            'Http://example.com/x',
            'www.example.com/path',
            'WWW.EXAMPLE.COM/path',
            'example.com',
            'example.com?message=hello',
            'example.com#hello',
            'example.com:8080/x',
            'example.com.',
            'example.com./hello',
            'example.com./x/y?z=1',
            # Unicode-glued domains: the lookbehind is ASCII-only, so a
            # domain appended directly after a non-ASCII letter still strips.
            'àexample.com',
            '中文example.com',
            # Any RFC 3986 scheme with an authority strips, not just http(s)
            # — at:// URIs are idiomatic on this firehose.
            'ftp://example.com/file',
            'at://did:plc:abc123/app.bsky.feed.post/3kxyz',
            'sub.domain.example.co.uk/path?q=1',
            '@alice.bsky.social',
            '@handle',
            NOISE_INPUT,
            EMOJI_ONLY,
            '',
            '123 456 789',
            'ok',
        ],
    )
    def test_no_language_content_rejected(self, text):
        assert lang_detect._has_language_content(text) is False

    @pytest.mark.parametrize(
        'text',
        [
            'ca va',
            'LOL ok',
            MIXED_URL_FRENCH,
            COP31_TITLE,
            ENGLISH_CONTROL,
            '中国科学',
            # Prose with question marks, dotted abbreviations, and a domain
            # followed by sentence punctuation must not be over-stripped by
            # the query/fragment-aware URL pattern.
            'Who did it? U.S. policies matter',
            'really? yes',
            'see example.com. next sentence',
            'lisez ceci at://did:plc:abc123/app.bsky.feed.post/3kxyz',
        ],
    )
    def test_language_content_accepted(self, text):
        assert lang_detect._has_language_content(text) is True

    def test_min_alpha_threshold_is_three(self):
        assert _MIN_ALPHA_CHARS == 3
        # "ab" (2 letters) rejected, "abc" (3) accepted.
        assert lang_detect._has_language_content('ab') is False
        assert lang_detect._has_language_content('abc') is True

    def test_guard_linear_on_hostile_dotted_runs(self):
        """ReDoS regression: the bare-domain alternative
        must not backtrack quadratically. Pre-fix, 8000 dotted labels cost
        ~1 s of pure regex backtracking on the EVENT LOOP (measured);
        post-fix it is linear. The 100 ms ceiling is generous for loaded
        hosts yet 10x below the pre-fix measurement, so a regression cannot
        slip through. The verdict itself is True — dotted runs are
        alphabetic content, not URLs (no TLD is possible), so they pass the
        guard and the classifier decides; the finding was the cost."""
        import time

        hostile = 'a.' * 8000 + '1'
        started = time.perf_counter()
        assert lang_detect._has_language_content(hostile) is True
        elapsed_ms = (time.perf_counter() - started) * 1000.0
        assert elapsed_ms < 100.0, f'guard cost {elapsed_ms:.1f} ms on hostile input — quadratic backtracking is back'


class TestInputBound:
    """Inputs are truncated to _MAX_TEXT_CHARS: guard, memo, and
    classification all operate on the same bounded prefix (record text
    fields are attacker-controlled and unbounded at the record layer)."""

    async def test_prefix_sharing_memoizes_and_bounds_the_worker_input(self, monkeypatch):
        detector = _FakeDetector(code='FR', confidence=0.9)
        monkeypatch.setattr(lang_detect, '_build_detector', lambda: detector)
        udf = _make_udf()

        base = 'un texte français assez long pour dépasser la limite ' * 200
        assert len(base) > _MAX_TEXT_CHARS
        first = base + 'AAAA'
        second = base + 'BBBB'
        assert first[:_MAX_TEXT_CHARS] == second[:_MAX_TEXT_CHARS]

        assert await udf.async_execute(MagicMock(), _mock_args(text=first)) == 'fr'
        assert await udf.async_execute(MagicMock(), _mock_args(text=second)) == 'fr'

        assert detector.calls == [first[:_MAX_TEXT_CHARS]], 'the worker must only ever see the truncated prefix'
        assert list(lang_detect._MEMO.keys()) == [lang_detect._memo_key(first[:_MAX_TEXT_CHARS])], (
            'the memo must key on the bounded prefix (digest keys bound the memo footprint)'
        )

    async def test_guard_and_classification_see_bounded_input(self, monkeypatch):
        """A text whose tail past the cap is pure URL noise classifies from
        its French prose prefix — the tail never reaches the classifier."""
        udf = _make_udf()
        prose = 'La conférence sur le climat touche à sa fin sans aucun accord entre les pays. ' * 120
        assert len(prose) > _MAX_TEXT_CHARS
        result = await udf.async_execute(MagicMock(), _mock_args(text=prose + 'https://example.com/' * 500))
        assert result == 'fr'


class TestConfigParsing:
    @pytest.mark.parametrize(
        'value',
        [float('nan'), float('inf'), -0.1, 1.0, 1.5, True, False, '0.5', None],
    )
    def test_invalid_min_confidence_falls_back(self, value):
        assert _parse_min_confidence(value) == _DEFAULT_MIN_CONFIDENCE

    @pytest.mark.parametrize('value', [0.0, 0.25, 0.5, 0.9, 0.999, 0])
    def test_valid_min_confidence_passes_through(self, value):
        assert _parse_min_confidence(value) == float(value)

    @pytest.mark.parametrize(
        'value',
        [float('nan'), float('inf'), 0, -1, _CLASS_TIMEOUT, _CLASS_TIMEOUT + 1, True, '5', None],
    )
    def test_invalid_lang_timeout_falls_back(self, value):
        assert _parse_lang_timeout(value) == _DEFAULT_LANG_TIMEOUT

    @pytest.mark.parametrize('value', [0.5, 5, 59.9])
    def test_valid_lang_timeout_passes_through(self, value):
        assert _parse_lang_timeout(value) == float(value)

    def test_default_deadline_sits_below_class_timeout(self):
        assert 0 < _DEFAULT_LANG_TIMEOUT < SkywatchDetectLanguage.timeout

    async def test_udf_config_invalid_values_use_defaults(self):
        udf = _make_udf(min_confidence=float('nan'), lang_timeout=float('nan'))
        assert udf.min_confidence == _DEFAULT_MIN_CONFIDENCE
        assert udf.lang_timeout == _DEFAULT_LANG_TIMEOUT
        assert udf.enabled is True


class TestConfigIndependence:
    """Each optional config field parses independently (review finding): one
    getter conversion failure must fall back to that field's default only —
    never skip the remaining fields."""

    async def test_one_malformed_field_does_not_skip_others(self):
        with patch('udfs.lang_detect.CONFIG.instance') as mock_config:
            cfg = mock_config.return_value

            def get_bool(key, default=None):
                if key == 'OSPREY_LANG_DETECT_ENABLED':
                    return False
                return default

            def get_float(key, default=None):
                if key == 'OSPREY_LANG_MIN_CONFIDENCE':
                    # Matches the real Config accessor's conversion failure
                    # for a non-numeric string (raised BEFORE the parse
                    # helpers can apply their fallbacks).
                    raise TypeError('could not convert value')
                if key == 'OSPREY_LANG_DETECT_TIMEOUT':
                    return 45
                return default

            cfg.get_bool.side_effect = get_bool
            cfg.get_float.side_effect = get_float

            udf = SkywatchDetectLanguage(MagicMock(), _mock_args())

        assert udf.enabled is False, 'configured kill switch must survive the confidence failure'
        assert udf.min_confidence == _DEFAULT_MIN_CONFIDENCE, 'malformed confidence must fall back to the default'
        assert udf.lang_timeout == 45.0, 'configured timeout must survive the confidence failure'

    async def test_config_instance_failure_leaves_safe_defaults(self):
        with patch('udfs.lang_detect.CONFIG.instance', side_effect=RuntimeError('boom')):
            udf = SkywatchDetectLanguage(MagicMock(), _mock_args())
        assert udf.enabled is True
        assert udf.min_confidence == _DEFAULT_MIN_CONFIDENCE
        assert udf.lang_timeout == _DEFAULT_LANG_TIMEOUT


# ---------------------------------------------------------------------------
# Guard behavior — short-circuit before admission/executor
# ---------------------------------------------------------------------------


class TestGuards:
    async def test_disabled_returns_none(self, monkeypatch):
        calls = []
        monkeypatch.setattr(lang_detect, '_build_detector', lambda: calls.append(1))
        before = _evaluations('skipped_disabled')
        udf = _make_udf(enabled=False)
        result = await udf.async_execute(MagicMock(), _mock_args(text='hello'))
        assert result is None
        assert _evaluations('skipped_disabled') - before == 1
        assert not calls, 'factory must never be called when disabled'
        assert lang_detect._IN_FLIGHT == 0

    async def test_empty_text_returns_none(self, monkeypatch):
        calls = []
        monkeypatch.setattr(lang_detect, '_build_detector', lambda: calls.append(1))
        before = _evaluations('skipped_empty_text')
        udf = _make_udf()
        result = await udf.async_execute(MagicMock(), _mock_args(text=''))
        assert result is None
        assert _evaluations('skipped_empty_text') - before == 1
        assert not calls
        assert lang_detect._IN_FLIGHT == 0

    async def test_when_all_false_returns_none(self, monkeypatch):
        calls = []
        monkeypatch.setattr(lang_detect, '_build_detector', lambda: calls.append(1))
        before = _evaluations('skipped_when_all_false')
        udf = _make_udf()
        result = await udf.async_execute(MagicMock(), _mock_args(text='hello', when_all=[True, False]))
        assert result is None
        assert _evaluations('skipped_when_all_false') - before == 1
        assert not calls
        assert lang_detect._IN_FLIGHT == 0


class TestContentGuard:
    """The no-linguistic-content guard: deterministic None without a model
    call (AC.2)."""

    async def test_url_only_text_returns_none_without_model_call(self, monkeypatch):
        calls = []
        monkeypatch.setattr(lang_detect, '_build_detector', lambda: calls.append(1))
        before = _evaluations('skipped_no_language_content')
        udf = _make_udf()
        result = await udf.async_execute(MagicMock(), _mock_args(text=NOISE_INPUT))
        assert result is None
        assert _evaluations('skipped_no_language_content') - before == 1
        assert not calls, 'the guard must reject before any model work'
        assert lang_detect._IN_FLIGHT == 0
        assert not lang_detect._MEMO, 'guard-rejected text must never be memoized'

    async def test_bare_domain_and_mention_only_return_none(self, monkeypatch):
        calls = []
        monkeypatch.setattr(lang_detect, '_build_detector', lambda: calls.append(1))
        udf = _make_udf()
        for text in (
            'example.com',
            'www.example.com/x',
            '@alice.bsky.social',
            EMOJI_ONLY,
            # Reviewer regression cases: URL-only variants that must ALSO be
            # rejected deterministically — case-flipped schemes/www,
            # query/fragment-only suffixes on schemeless domains, and
            # trailing-dot hosts (a link before sentence punctuation: the
            # possessive label run must not swallow the terminal TLD).
            'HTTPS://example.com/whatever',
            'WWW.EXAMPLE.COM/path',
            'example.com?message=hello',
            'example.com#hello',
            'example.com.',
            'example.com./hello',
        ):
            assert await udf.async_execute(MagicMock(), _mock_args(text=text)) is None
        assert _evaluations('skipped_no_language_content') >= 10
        assert not calls
        assert not lang_detect._MEMO, 'URL-only variants must never reach the memo'

    async def test_mixed_url_and_french_text_still_detects(self):
        """Integration: the guard passes on the strength of the prose and
        the ORIGINAL text (URL included) is what gets classified."""
        udf = _make_udf()
        result = await udf.async_execute(MagicMock(), _mock_args(text=MIXED_URL_FRENCH))
        assert result == 'fr'

    async def test_short_but_real_text_passes_guard_and_classifies(self, monkeypatch):
        detector = _FakeDetector(code='FR', confidence=0.9)
        monkeypatch.setattr(lang_detect, '_build_detector', lambda: detector)
        before = _evaluations('skipped_no_language_content')
        udf = _make_udf()
        result = await udf.async_execute(MagicMock(), _mock_args(text='ca va'))
        assert result == 'fr', 'short-but-real text must reach the classifier'
        assert _evaluations('skipped_no_language_content') - before == 0
        assert detector.calls == ['ca va']
        result = await udf.async_execute(MagicMock(), _mock_args(text='LOL ok'))
        assert result == 'fr'
        assert detector.calls == ['ca va', 'LOL ok']


# ---------------------------------------------------------------------------
# Real detection (integration: lingua installed, real bridge, real loader)
# ---------------------------------------------------------------------------


class TestRealDetection:
    async def test_french_cop31_title_detects_french(self):
        """The motivating case: the embed-card title whose 'retard' hit the
        English slur list is confidently French (recorded 0.899)."""
        udf = _make_udf()
        result = await _through_runtime(udf, _mock_args(text=COP31_TITLE))
        assert result == 'fr'

    async def test_english_control_detects_english(self):
        udf = _make_udf()
        result = await _through_runtime(udf, _mock_args(text=ENGLISH_CONTROL))
        assert result == 'en'

    async def test_german_and_spanish_spot_checks(self):
        udf = _make_udf()
        result = await _through_runtime(
            udf, _mock_args(text='Die deutschen Forscher haben eine bemerkenswerte Entdeckung gemacht.')
        )
        assert result == 'de'
        result = await _through_runtime(
            udf, _mock_args(text='El equipo español ha logrado una victoria histórica en el campeonato.')
        )
        assert result == 'es'

    async def test_emoji_only_returns_none_via_guard(self):
        udf = _make_udf()
        before = _evaluations('skipped_no_language_content')
        result = await _through_runtime(udf, _mock_args(text=EMOJI_ONLY))
        assert result is None
        assert _evaluations('skipped_no_language_content') - before == 1

    async def test_confidence_metric_observed_on_real_detection(self):
        before = _confidence_histogram_count()
        udf = _make_udf()
        await _through_runtime(udf, _mock_args(text=COP31_TITLE))
        assert _confidence_histogram_count() - before == 1
        assert _results('fr') >= 1.0


# ---------------------------------------------------------------------------
# Threshold semantics (AC.5)
# ---------------------------------------------------------------------------


class TestThreshold:
    async def test_threshold_above_confidence_returns_none_low_confidence(self, monkeypatch):
        detector = _FakeDetector(code='FR', confidence=0.7)
        monkeypatch.setattr(lang_detect, '_build_detector', lambda: detector)
        udf = _make_udf(min_confidence=0.8)
        before = _evaluations('low_confidence')
        result = await udf.async_execute(MagicMock(), _mock_args(text='some French text'))
        assert result is None
        assert _evaluations('low_confidence') - before == 1
        assert _results('fr') >= 1.0, 'the threshold decision still publishes the language mix'

    async def test_threshold_below_confidence_returns_code(self, monkeypatch):
        detector = _FakeDetector(code='FR', confidence=0.7)
        monkeypatch.setattr(lang_detect, '_build_detector', lambda: detector)
        udf = _make_udf(min_confidence=0.6)
        result = await udf.async_execute(MagicMock(), _mock_args(text='some French text'))
        assert result == 'fr'

    async def test_threshold_boundary_equality_returns_code(self, monkeypatch):
        detector = _FakeDetector(code='FR', confidence=0.7)
        monkeypatch.setattr(lang_detect, '_build_detector', lambda: detector)
        udf = _make_udf(min_confidence=0.7)
        result = await udf.async_execute(MagicMock(), _mock_args(text='some French text'))
        assert result == 'fr', 'confidence == threshold accepts (>= semantics)'

    async def test_real_cop31_string_default_threshold(self):
        """Real-string integration: recorded confidence 0.899 clears the
        default 0.5 but not 0.95."""
        udf = _make_udf()
        result = await udf.async_execute(MagicMock(), _mock_args(text=COP31_TITLE))
        assert result == 'fr'

    async def test_real_cop31_string_high_threshold(self):
        udf = _make_udf(min_confidence=0.95)
        before = _evaluations('low_confidence')
        result = await udf.async_execute(MagicMock(), _mock_args(text=COP31_TITLE))
        assert result is None
        assert _evaluations('low_confidence') - before == 1


# ---------------------------------------------------------------------------
# Failure paths (AC.3)
# ---------------------------------------------------------------------------


class _RaisingDetector:
    def __init__(self, exc):
        self.exc = exc

    def compute_language_confidence_values(self, text):
        raise self.exc


class _NaNConfidenceDetector:
    def compute_language_confidence_values(self, text):
        return [_ConfidenceValue(_FakeLang('FR'), float('nan'))]


class _EmptyRankingDetector:
    def compute_language_confidence_values(self, text):
        return []


class TestFailurePaths:
    async def test_score_path_raising_fails_open_type_only(self, monkeypatch, caplog):
        monkeypatch.setattr(
            lang_detect, '_build_detector', lambda: _RaisingDetector(RuntimeError('secret post content boom'))
        )
        before = _evaluations('inference_error')
        udf = _make_udf()
        with caplog.at_level('WARNING', logger='udfs.lang_detect'):
            result = await udf.async_execute(MagicMock(), _mock_args(text='hello world'))
        assert result is None
        assert _evaluations('inference_error') - before == 1
        messages = [r.message for r in caplog.records]
        assert any('exception=RuntimeError' in m for m in messages)
        assert all('secret' not in m and 'boom' not in m for m in messages), 'exception text must not reach logs'

    async def test_non_finite_confidence_fails_open(self, monkeypatch):
        monkeypatch.setattr(lang_detect, '_build_detector', lambda: _NaNConfidenceDetector())
        before = _evaluations('inference_error')
        udf = _make_udf()
        result = await udf.async_execute(MagicMock(), _mock_args(text='hello world'))
        assert result is None
        assert _evaluations('inference_error') - before == 1

    async def test_empty_confidence_ranking_fails_open(self, monkeypatch):
        monkeypatch.setattr(lang_detect, '_build_detector', lambda: _EmptyRankingDetector())
        before = _evaluations('inference_error')
        udf = _make_udf()
        result = await udf.async_execute(MagicMock(), _mock_args(text='hello world'))
        assert result is None
        assert _evaluations('inference_error') - before == 1

    async def test_guard_raising_fails_open_type_only(self, monkeypatch, caplog):
        """The content guard runs on the loop before any executor try/except
        could catch a failure — a guard exception must fail open through the
        never-raises contract, with the exception type only in logs."""

        def exploding_guard(text):
            raise RuntimeError('secret guard content boom')

        monkeypatch.setattr(lang_detect, '_has_language_content', exploding_guard)
        detector = _FakeDetector(code='FR', confidence=0.9)
        monkeypatch.setattr(lang_detect, '_build_detector', lambda: detector)
        before = _evaluations('inference_error')
        udf = _make_udf()
        with caplog.at_level('WARNING', logger='udfs.lang_detect'):
            result = await udf.async_execute(MagicMock(), _mock_args(text='hello world'))
        assert result is None
        assert _evaluations('inference_error') - before == 1
        assert not detector.calls, 'a guard failure must never reach the classifier'
        messages = [r.message for r in caplog.records]
        assert any('exception=RuntimeError' in m for m in messages)
        assert all('secret' not in m and 'boom' not in m for m in messages), 'exception text must not reach logs'

    async def test_non_str_text_fails_open(self, monkeypatch):
        """Reviewer finding: the truncating subscript is the first operation
        on the argument and sits before any executor try/except — a non-str
        (the record layer is JSON, where a numeric description is
        representable) must fail open, not escape async_execute."""
        detector = _FakeDetector(code='FR', confidence=0.9)
        monkeypatch.setattr(lang_detect, '_build_detector', lambda: detector)
        before = _evaluations('inference_error')
        udf = _make_udf()
        for bad_text in (5, 3.5, ['not', 'a', 'string'], {'a': 1}):
            result = await udf.async_execute(MagicMock(), _mock_args(text=bad_text))
            assert result is None, f'non-str text {bad_text!r} must fail open'
        assert _evaluations('inference_error') - before == 4
        assert not detector.calls

    async def test_lone_surrogate_text_fails_open(self, monkeypatch):
        """Reviewer finding: a JSON-decodable lone surrogate passes the guard
        but text.encode('utf-8') in the digest key raises — the memo lookup
        must sit inside the fail-open boundary, publishing exactly one
        inference_error and never reaching the classifier."""
        import json

        detector = _FakeDetector(code='FR', confidence=0.9)
        monkeypatch.setattr(lang_detect, '_build_detector', lambda: detector)
        before = _evaluations('inference_error')
        udf = _make_udf()
        text = json.loads('"hello \\ud800 world"')
        assert '\ud800' in text, 'fixture must carry a lone surrogate'
        result = await udf.async_execute(MagicMock(), _mock_args(text=text))
        assert result is None
        assert _evaluations('inference_error') - before == 1
        assert not detector.calls, 'a memo-encoding failure must never reach the classifier'
        assert lang_detect._IN_FLIGHT == 0

    async def test_executor_submission_failure_releases_slot_and_re_admits(self, monkeypatch):
        """Submission failure (no worker wrapper exists to release the
        slot): release inline, fail open, and a subsequent call must
        re-admit successfully (AC.3)."""
        from concurrent.futures import ThreadPoolExecutor

        lang_detect._reset_admission()
        broken = ThreadPoolExecutor(max_workers=1, thread_name_prefix='lang-broken')
        broken.shutdown(wait=True)
        detector = _FakeDetector(code='FR', confidence=0.9)
        monkeypatch.setattr(lang_detect, '_build_detector', lambda: detector)

        with patch.object(lang_detect, '_LANG_EXECUTOR', broken):
            udf = _make_udf()
            before = _evaluations('inference_error')
            result = await udf.async_execute(MagicMock(), _mock_args(text='hello world'))
        assert result is None
        assert _evaluations('inference_error') - before == 1
        assert lang_detect._IN_FLIGHT == 0, 'submission failure must release the slot inline'

        # A subsequent call re-admits and succeeds through the real executor.
        result = await udf.async_execute(MagicMock(), _mock_args(text='hello world'))
        assert result == 'fr'
        assert lang_detect._IN_FLIGHT == 0

    async def test_throwing_prom_metrics_cannot_change_outcome(self, monkeypatch):
        detector = _FakeDetector(code='FR', confidence=0.9)
        monkeypatch.setattr(lang_detect, '_build_detector', lambda: detector)
        broken_metrics = MagicMock()
        broken_metrics.lang_detect_evaluations.labels.side_effect = RuntimeError('metrics endpoint down')
        broken_metrics.lang_detect_confidence.observe.side_effect = RuntimeError('metrics endpoint down')
        broken_metrics.lang_detect_results.labels.side_effect = RuntimeError('metrics endpoint down')
        broken_metrics.lang_detect_inference_duration_seconds.observe.side_effect = RuntimeError('metrics down')
        monkeypatch.setattr(lang_detect, 'prom_metrics', broken_metrics)

        udf = _make_udf()
        result = await udf.async_execute(MagicMock(), _mock_args(text='hello world'))
        assert result == 'fr', 'observability failures must never change the outcome'

    async def test_throwing_logging_seam_cannot_change_outcome(self, monkeypatch):
        detector = _FakeDetector(code='FR', confidence=0.9)
        monkeypatch.setattr(lang_detect, '_build_detector', lambda: detector)

        def exploding_log(*args, **kwargs):
            raise RuntimeError('handler exploded')

        monkeypatch.setattr(lang_detect.logger, 'log', exploding_log)
        udf = _make_udf()
        result = await udf.async_execute(MagicMock(), _mock_args(text='hello world'))
        assert result == 'fr', 'a broken logging handler must never change the outcome'


# ---------------------------------------------------------------------------
# Memoization (AC.6)
# ---------------------------------------------------------------------------


class TestMemo:
    async def test_identical_text_does_not_re_run_detection(self, monkeypatch):
        detector = _FakeDetector(code='FR', confidence=0.9)
        monkeypatch.setattr(lang_detect, '_build_detector', lambda: detector)
        udf = _make_udf()
        first = await udf.async_execute(MagicMock(), _mock_args(text='bonjour le monde'))
        second = await udf.async_execute(MagicMock(), _mock_args(text='bonjour le monde'))
        assert first == second == 'fr'
        assert detector.calls == ['bonjour le monde'], 'the memo must absorb the repeat inference'

    async def test_memo_hit_publishes_outcome_but_not_duration(self, monkeypatch):
        """A memo hit still publishes exactly one outcome (and the decision
        histograms) but observes no inference duration — no thread work
        ran."""
        detector = _FakeDetector(code='FR', confidence=0.9)
        monkeypatch.setattr(lang_detect, '_build_detector', lambda: detector)
        udf = _make_udf()
        detected_before = _evaluations('detected')
        duration_before = _duration_histogram_count()
        await udf.async_execute(MagicMock(), _mock_args(text='bonjour le monde'))
        await udf.async_execute(MagicMock(), _mock_args(text='bonjour le monde'))
        assert _evaluations('detected') - detected_before == 2, 'one outcome per call, memo hit included'
        assert _duration_histogram_count() - duration_before == 1, 'only the fresh inference observes duration'

    async def test_differently_configured_instance_re_decides_from_raw_values(self, monkeypatch):
        """The memo stores RAW (code, confidence): a differently-configured
        instance sharing the process-wide memo re-applies its own threshold
        without re-running detection (AC.6)."""
        detector = _FakeDetector(code='FR', confidence=RECORDED_COP_CONFIDENCE)
        monkeypatch.setattr(lang_detect, '_build_detector', lambda: detector)

        permissive = _make_udf(min_confidence=0.5)
        strict = _make_udf(min_confidence=0.95)
        permissive_again = _make_udf(min_confidence=0.5)

        text = 'un texte français quelconque pour le test'
        assert await permissive.async_execute(MagicMock(), _mock_args(text=text)) == 'fr'

        before_low = _evaluations('low_confidence')
        assert await strict.async_execute(MagicMock(), _mock_args(text=text)) is None
        assert _evaluations('low_confidence') - before_low == 1

        assert await permissive_again.async_execute(MagicMock(), _mock_args(text=text)) == 'fr'
        assert detector.calls == [text], 'threshold re-decision must not re-run the classifier'

    async def test_memo_bounded_oldest_evicted(self):
        cap = _MEMO_MAX_ENTRIES
        for i in range(cap + 5):
            lang_detect._memo_put(f'key-{i}', 'fr', 0.9)
        assert len(lang_detect._MEMO) == cap
        for i in range(5):
            assert lang_detect._memo_get(f'key-{i}') is None, 'oldest entries must be evicted at cap'
        assert lang_detect._memo_get(f'key-{cap + 4}') == ('fr', 0.9)

    async def test_memo_keys_are_bounded_digests(self):
        """Reviewer finding: raw text keys could pin entry-count x
        input-bound characters of RSS (measured up to ~128 MiB at the
        caps). Keys must be fixed-size digests so the memo's footprint is
        bounded by the entry count, not the input sizes."""
        long_text = ('a very long distinct text number ' * 300)[:_MAX_TEXT_CHARS]
        lang_detect._memo_put(long_text, 'fr', 0.9)
        lang_detect._memo_put('short', 'en', 0.99)
        assert all(isinstance(key, bytes) and len(key) == 16 for key in lang_detect._MEMO), (
            'memo keys must be 16-byte digests, not raw text'
        )
        assert lang_detect._memo_get(long_text) == ('fr', 0.9)

    async def test_memo_hit_is_lru_not_fifo(self):
        cap = _MEMO_MAX_ENTRIES
        for i in range(cap):
            lang_detect._memo_put(f'key-{i}', 'fr', 0.9)
        # A hit refreshes key-0's recency; the next insert evicts key-1.
        assert lang_detect._memo_get('key-0') == ('fr', 0.9)
        lang_detect._memo_put('key-new', 'fr', 0.9)
        assert lang_detect._memo_get('key-0') == ('fr', 0.9), 'a hit must protect the entry from eviction'
        assert lang_detect._memo_get('key-1') is None, 'the front (LRU) entry must be evicted instead'
        assert lang_detect._memo_get('key-new') == ('fr', 0.9)
        assert len(lang_detect._MEMO) == cap


# ---------------------------------------------------------------------------
# Loader contract (AC.3)
# ---------------------------------------------------------------------------


class TestLoader:
    async def test_success_caches_detector(self, monkeypatch):
        calls = []
        detector = _FakeDetector(code='FR', confidence=0.9)

        def factory():
            calls.append(1)
            return detector

        monkeypatch.setattr(lang_detect, '_build_detector', factory)
        first = lang_detect._get_loaded_detector()
        second = lang_detect._get_loaded_detector()
        assert first == (detector, None)
        assert second == (detector, None)
        assert len(calls) == 1, 'detector must be cached after first load'
        assert _gauge() == 1.0

    async def test_load_failure_fails_open_with_retry_suppression(self, monkeypatch, clock):
        calls = []

        def factory():
            calls.append(1)
            raise RuntimeError('secret /filesystem/path boom')

        monkeypatch.setattr(lang_detect, '_build_detector', factory)
        first = lang_detect._get_loaded_detector()
        assert first == (None, 'model_load_failed')
        assert _gauge() == 0.0

        # Within the suppression window: cached failure, no retry.
        second = lang_detect._get_loaded_detector()
        assert second == (None, 'model_load_failed')
        assert len(calls) == 1

        # After the window: retried exactly once.
        clock.advance(_LOCAL_MODEL_RETRY_SECONDS + 1)
        third = lang_detect._get_loaded_detector()
        assert third == (None, 'model_load_failed')
        assert len(calls) == 2

    async def test_success_after_prior_failure_rearms(self, monkeypatch, clock):
        calls = []
        detector = _FakeDetector(code='FR', confidence=0.9)

        def factory():
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError('boom')
            return detector

        monkeypatch.setattr(lang_detect, '_build_detector', factory)
        assert lang_detect._get_loaded_detector() == (None, 'model_load_failed')
        clock.advance(_LOCAL_MODEL_RETRY_SECONDS + 1)
        assert lang_detect._get_loaded_detector() == (detector, None)
        assert lang_detect._get_loaded_detector() == (detector, None)
        assert len(calls) == 2
        assert _gauge() == 1.0

    async def test_lingua_missing_dependency_missing(self, monkeypatch, caplog):
        def factory():
            raise ImportError('lingua blocked for test')

        monkeypatch.setattr(lang_detect, '_build_detector', factory)
        with caplog.at_level('WARNING', logger='udfs.lang_detect'):
            outcome = lang_detect._get_loaded_detector()
            assert outcome == (None, 'dependency_missing')
            assert _gauge() == 0.0

            messages = [r.message for r in caplog.records]
            assert sum('lingua unavailable' in m for m in messages) == 1, 'dependency warning must fire exactly once'
            assert all('blocked for test' not in m for m in messages), 'log must not quote exception text'

            # Second failing call: suppressed retry AND no new warning.
            caplog.clear()
            assert lang_detect._get_loaded_detector() == (None, 'dependency_missing')
            messages = [r.message for r in caplog.records]
            assert sum('lingua unavailable' in m for m in messages) == 0

    async def test_unexpected_load_exception_fails_open_type_only(self, monkeypatch, caplog):
        def factory():
            raise RuntimeError('secret /filesystem/path content boom')

        monkeypatch.setattr(lang_detect, '_build_detector', factory)
        with caplog.at_level('WARNING', logger='udfs.lang_detect'):
            assert lang_detect._get_loaded_detector() == (None, 'model_load_failed')
            messages = [r.message for r in caplog.records]
            assert any('exception=RuntimeError' in m for m in messages)
            assert all('secret' not in m and 'boom' not in m for m in messages)

    async def test_dependency_missing_fails_open_through_execute(self, monkeypatch):
        monkeypatch.setattr(
            lang_detect,
            '_build_detector',
            lambda: (_ for _ in ()).throw(ImportError('lingua blocked for test')),
        )
        before = _evaluations('dependency_missing')
        udf = _make_udf()
        result = await udf.async_execute(MagicMock(), _mock_args(text='hello world'))
        assert result is None
        assert _evaluations('dependency_missing') - before == 1


# ---------------------------------------------------------------------------
# Admission control: worker-owned slot lifecycle (AC.3)
# ---------------------------------------------------------------------------


class TestAdmission:
    async def test_overload_sequence_admits_eight_and_fails_open_beyond(self, monkeypatch):
        """Explicit capacity-8 sequence: A runs, B..H queue, the 9th call
        overloads immediately; draining recovers full capacity (a lighter
        version of hate_score's sequence test)."""
        lang_detect._reset_admission()
        udf = _make_udf()
        udf.lang_timeout = 10.0

        gate = _GatedDetector()
        monkeypatch.setattr(lang_detect, '_get_loaded_detector', lambda: (gate, None))

        async def call(text):
            return await udf.async_execute(MagicMock(), _mock_args(text=text))

        with _own_executor(monkeypatch, 'lang-adm') as executor:
            try:
                tasks = [asyncio.create_task(call(f'text-{i}')) for i in range(_MAX_IN_FLIGHT)]
                assert await _wait_until(lambda: lang_detect._IN_FLIGHT == _MAX_IN_FLIGHT and gate.started.is_set()), (
                    'never reached full admission'
                )

                # The 9th call overloads immediately — no ninth executor work.
                before_overload = _evaluations('skipped_overloaded')
                assert await call('overflow') is None
                assert _evaluations('skipped_overloaded') - before_overload == 1
                assert lang_detect._IN_FLIGHT == _MAX_IN_FLIGHT
                assert len(gate.calls) == 1, 'only A has actually run'

                # Drain: every queued wrapper runs through the shared gate.
                gate.release.set()
                results = await asyncio.wait_for(asyncio.gather(*tasks), timeout=15)
                assert results == ['fr'] * _MAX_IN_FLIGHT
                assert await _wait_until(lambda: lang_detect._IN_FLIGHT == 0), 'capacity never recovered'
                assert len(gate.calls) == _MAX_IN_FLIGHT

                # Recovery: a further submission detects normally.
                fast = _FakeDetector(code='FR', confidence=0.9)
                monkeypatch.setattr(lang_detect, '_get_loaded_detector', lambda: (fast, None))
                assert await asyncio.wait_for(call('recovered'), timeout=10) == 'fr'
            finally:
                gate.release.set()
                executor.shutdown(wait=True)


class TestAdmissionLifecycle:
    """Cancellation/timeout slot semantics at capacity 8 (every overload
    probe requires ALL slots occupied: A running + B..H queued)."""

    def _fill_slots(self, udf, monkeypatch):
        """A running (gated) + 7 queued, via a SHARED gate. Returns
        (tasks, gate, call)."""
        gate = _GatedDetector()
        monkeypatch.setattr(lang_detect, '_get_loaded_detector', lambda: (gate, None))

        async def call(text):
            return await udf.async_execute(MagicMock(), _mock_args(text=text))

        async def run():
            tasks = [asyncio.create_task(call(f'text-{i}')) for i in range(_MAX_IN_FLIGHT)]
            assert await _wait_until(lambda: lang_detect._IN_FLIGHT == _MAX_IN_FLIGHT and gate.started.is_set()), (
                'never reached full admission'
            )
            return tasks, gate, call

        return run()

    async def test_timed_out_callers_keep_slots_until_threads_finish(self, monkeypatch):
        """All 8 callers time out while their wrappers stay gated: the slots
        stay occupied, exactly one inference_timeout per caller, and the
        late results are never published."""
        lang_detect._reset_admission()
        udf = _make_udf()
        udf.lang_timeout = 0.25
        detected_before = _evaluations('detected')
        timeout_before = _evaluations('inference_timeout')
        confidence_before = _confidence_histogram_count()
        duration_before = _duration_histogram_count()

        with _own_executor(monkeypatch, 'lang-lifecycle-a') as executor:
            try:
                tasks, gate, call = await self._fill_slots(udf, monkeypatch)

                results = await asyncio.wait_for(asyncio.gather(*tasks), timeout=15)
                assert results == [None] * _MAX_IN_FLIGHT
                assert _evaluations('inference_timeout') - timeout_before == _MAX_IN_FLIGHT

                # Slots still held (threads not done).
                before = _evaluations('skipped_overloaded')
                assert await call('probe') is None
                assert _evaluations('skipped_overloaded') - before == 1
                assert lang_detect._IN_FLIGHT == _MAX_IN_FLIGHT

                # Drain everything: late results are discarded, not published.
                gate.release.set()
                assert await _wait_until(lambda: lang_detect._IN_FLIGHT == 0), 'slots never drained'
                assert _evaluations('detected') - detected_before == 0
                assert _confidence_histogram_count() == confidence_before
                assert _duration_histogram_count() == duration_before

                fast = _FakeDetector(code='FR', confidence=0.9)
                monkeypatch.setattr(lang_detect, '_get_loaded_detector', lambda: (fast, None))
                assert await asyncio.wait_for(call('recovered'), timeout=10) == 'fr'
                assert _evaluations('inference_timeout') - timeout_before == _MAX_IN_FLIGHT
                assert _evaluations('detected') - detected_before == 1
            finally:
                gate.release.set()
                executor.shutdown(wait=True)

    async def test_cancelled_running_caller_keeps_slot_until_thread_finishes(self, monkeypatch):
        """Cancelling the RUNNING caller leaves its slot held until the
        thread finishes; the cancelled call publishes NO outcome."""
        lang_detect._reset_admission()
        udf = _make_udf()
        udf.lang_timeout = 10.0
        outcomes = (
            'detected',
            'low_confidence',
            'skipped_disabled',
            'skipped_empty_text',
            'skipped_no_language_content',
            'skipped_when_all_false',
            'skipped_overloaded',
            'inference_timeout',
            'model_load_failed',
            'dependency_missing',
            'inference_error',
        )
        total_before = sum(_evaluations(o) for o in outcomes)

        with _own_executor(monkeypatch, 'lang-lifecycle-b') as executor:
            try:
                tasks, gate, call = await self._fill_slots(udf, monkeypatch)

                tasks[0].cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await tasks[0]
                assert tasks[0].cancelled()

                # Slot still held: probe overloads.
                before = _evaluations('skipped_overloaded')
                assert await call('probe') is None
                assert _evaluations('skipped_overloaded') - before == 1
                assert lang_detect._IN_FLIGHT == _MAX_IN_FLIGHT

                # Drain: cancelled A's slot frees only when its thread
                # finishes; the 7 live callers each get their result.
                gate.release.set()
                results = await asyncio.wait_for(asyncio.gather(*tasks[1:]), timeout=15)
                assert results == ['fr'] * (_MAX_IN_FLIGHT - 1)
                assert await _wait_until(lambda: lang_detect._IN_FLIGHT == 0), 'slots never drained'

                # The cancelled call published nothing: 7 live scores + 1
                # overload probe + 0 for the cancelled caller.
                total_after = sum(_evaluations(o) for o in outcomes)
                assert total_after - total_before == _MAX_IN_FLIGHT
            finally:
                gate.release.set()
                executor.shutdown(wait=True)

    async def test_cancelled_queued_caller_keeps_slot_until_queued_work_runs(self, monkeypatch):
        """Cancelling a QUEUED caller leaves its slot held until the queued
        work runs to completion after the earlier wrappers drain."""
        lang_detect._reset_admission()
        udf = _make_udf()
        udf.lang_timeout = 10.0
        detected_before = _evaluations('detected')

        with _own_executor(monkeypatch, 'lang-lifecycle-c') as executor:
            try:
                tasks, gate, call = await self._fill_slots(udf, monkeypatch)

                tasks[3].cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await tasks[3]
                assert tasks[3].cancelled()

                # All slots still held (A running, B..H queued incl. D).
                before = _evaluations('skipped_overloaded')
                assert await call('probe') is None
                assert _evaluations('skipped_overloaded') - before == 1
                assert lang_detect._IN_FLIGHT == _MAX_IN_FLIGHT

                # Drain: D's queued wrapper still RUNS to completion and only
                # then frees its slot (a cancelled caller's wrapper runs).
                gate.release.set()
                live = [t for i, t in enumerate(tasks) if i != 3]
                results = await asyncio.wait_for(asyncio.gather(*live), timeout=15)
                assert results == ['fr'] * (_MAX_IN_FLIGHT - 1)
                assert await _wait_until(lambda: lang_detect._IN_FLIGHT == 0), 'queued work never drained'
                assert len(gate.calls) == _MAX_IN_FLIGHT, 'the cancelled wrapper must still have run'

                # The cancelled caller's late wrapper result was discarded.
                assert _evaluations('detected') - detected_before == _MAX_IN_FLIGHT - 1
            finally:
                gate.release.set()
                executor.shutdown(wait=True)


async def test_release_slot_underflow_is_visible_not_silent(monkeypatch, caplog):
    """Over-release must not be silently absorbed by the
    max(0, ...) clamp — a double release or reset-vs-live-worker race logs
    a warning while keeping the counter floored at zero."""
    lang_detect._reset_admission()
    assert lang_detect._IN_FLIGHT == 0
    with caplog.at_level('WARNING', logger='udfs.lang_detect'):
        lang_detect._release_slot()
    assert lang_detect._IN_FLIGHT == 0, 'release must never take the counter negative'
    assert any('underflow' in r.message for r in caplog.records), 'over-release must be logged, not absorbed'


async def test_inference_timeout_fails_open(monkeypatch):
    """Fake inference exceeding OSPREY_LANG_DETECT_TIMEOUT ⇒ None +
    inference_timeout, no exception to the runtime; the late result is
    discarded and the slot recovers."""
    lang_detect._reset_admission()
    udf = _make_udf()
    udf.lang_timeout = 0.15

    gate = _GatedDetector()
    monkeypatch.setattr(lang_detect, '_get_loaded_detector', lambda: (gate, None))
    detected_before = _evaluations('detected')
    timeout_before = _evaluations('inference_timeout')

    with _own_executor(monkeypatch, 'lang-timeout') as executor:
        try:
            result = await udf.async_execute(MagicMock(), _mock_args(text='blocked text'))
            assert result is None
            assert _evaluations('inference_timeout') - timeout_before == 1

            gate.release.set()
            assert await _wait_until(lambda: lang_detect._IN_FLIGHT == 0), 'slot never recovered'
            assert _evaluations('detected') - detected_before == 0, 'late result must be discarded'

            fast = _FakeDetector(code='FR', confidence=0.9)
            monkeypatch.setattr(lang_detect, '_get_loaded_detector', lambda: (fast, None))
            assert await udf.async_execute(MagicMock(), _mock_args(text='after timeout')) == 'fr'
        finally:
            gate.release.set()
            executor.shutdown(wait=True)


# ---------------------------------------------------------------------------
# Module import invariant + registration + contract (AC.1, AC.4)
# ---------------------------------------------------------------------------


class TestImportInvariants:
    async def test_module_importable_without_lingua(self):
        """No top-level lingua import in the UDF module — registration
        imports every UDF module at startup and the worker/UI images share
        the plugin code."""
        source = Path(lang_detect.__file__).read_text(encoding='utf-8')
        tree = ast.parse(source)
        for node in tree.body:
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or '']
            else:
                continue
            for name in names:
                assert name.split('.')[0] != 'lingua', f'top-level import of {name!r} breaks the registration invariant'

    async def test_udf_module_imports_with_lingua_blocked(self):
        """Subprocess check: import udfs.lang_detect with lingua
        hard-blocked via a meta-path finder."""
        code = (
            'import sys, importlib.abc\n'
            'class _Blocker(importlib.abc.MetaPathFinder):\n'
            '    def find_spec(self, fullname, path=None, target=None):\n'
            "        if fullname.split('.')[0] == 'lingua':\n"
            "            raise ImportError(fullname + ' blocked for test')\n"
            '        return None\n'
            'sys.meta_path.insert(0, _Blocker())\n'
            "sys.path.insert(0, 'src')\n"
            'import udfs.lang_detect\n'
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

    async def test_register_async_plugins_imports_with_lingua_blocked(self):
        """Subprocess check: the registration module imports (and the UDF
        list builds) with lingua hard-blocked."""
        code = (
            'import sys, importlib.abc\n'
            'class _Blocker(importlib.abc.MetaPathFinder):\n'
            '    def find_spec(self, fullname, path=None, target=None):\n'
            "        if fullname.split('.')[0] == 'lingua':\n"
            "            raise ImportError(fullname + ' blocked for test')\n"
            '        return None\n'
            'sys.meta_path.insert(0, _Blocker())\n'
            "sys.path.insert(0, 'src')\n"
            'import register_async_plugins\n'
            'udfs = register_async_plugins.register_udfs()\n'
            "assert any(u.__name__ == 'SkywatchDetectLanguage' for u in udfs)\n"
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

    async def test_registered_in_registration_list(self):
        """The registration list contains SkywatchDetectLanguage exactly
        once, adjacent to the other in-process scorer per convention."""
        import register_async_plugins

        names = [u.__name__ for u in register_async_plugins.register_udfs()]
        assert names.count('SkywatchDetectLanguage') == 1
        assert abs(names.index('SkywatchDetectLanguage') - names.index('SkywatchHateScore')) == 1

    async def test_arguments_fields_and_docstrings(self):
        """AST-extracted docstrings must be plain string literals directly
        under the annotated attributes (the generated SML stubs rely on
        them)."""
        from typing import get_args, get_origin, get_type_hints

        hints = get_type_hints(SkywatchDetectLanguageArguments)
        assert hints.get('text') is str
        when_all_hint = hints.get('when_all')
        assert get_origin(when_all_hint) is list
        assert get_args(when_all_hint) == (bool,)

        source = Path(lang_detect.__file__).read_text(encoding='utf-8')
        tree = ast.parse(source)
        class_node = next(
            node
            for node in tree.body
            if isinstance(node, ast.ClassDef) and node.name == 'SkywatchDetectLanguageArguments'
        )
        documented = set()
        body = class_node.body
        for index, stmt in enumerate(body):
            # Attribute declaration (`text: str`); the NEXT statement may be
            # its docstring — a plain string literal directly underneath.
            if isinstance(stmt, ast.AnnAssign) and stmt.value is None:
                if index + 1 < len(body):
                    nxt = body[index + 1]
                    if (
                        isinstance(nxt, ast.Expr)
                        and isinstance(nxt.value, ast.Constant)
                        and isinstance(nxt.value.value, str)
                    ):
                        documented.add(stmt.target.id)
        assert {'text', 'when_all'} <= documented, 'both argument docstrings must be AST-extractable'

    async def test_result_type_optional_str_and_class_timeout(self):
        import typing

        base = SkywatchDetectLanguage.__orig_bases__[0]
        result_type = typing.get_args(base)[1]
        assert result_type == typing.Optional[str]
        assert SkywatchDetectLanguage.timeout == _CLASS_TIMEOUT == 60.0
        assert _DEFAULT_LANG_TIMEOUT < SkywatchDetectLanguage.timeout


# ---------------------------------------------------------------------------
# Event-loop responsiveness: fresh-interpreter heartbeat (AC.10)
# ---------------------------------------------------------------------------

_HEARTBEAT_CHILD_TEMPLATE = """
import asyncio, sys, time

sys.path.insert(0, __SRC__)

import udfs.lang_detect as lang_detect


class _Cfg:
    def get_bool(self, key, default=None):
        return default

    def get_float(self, key, default=None):
        return default


class _ConfigSingleton:
    def instance(self):
        return _Cfg()


# Default config seam (mirrors the test _make_udf builder).
lang_detect.CONFIG = _ConfigSingleton()


class _Args:
    def __init__(self, text):
        self.text = text
        self.when_all = [True]


class _Anything:
    pass


LONG_TEXT = __LONG__


async def main():
    udf = lang_detect.SkywatchDetectLanguage(_Anything(), _Anything())

    # Heartbeat armed BEFORE the first dispatch; monotonic timestamps; the
    # trailing 0.25s after the last call is the post-completion sample.
    samples = []
    stop = asyncio.Event()

    async def heartbeat():
        while not stop.is_set():
            samples.append(time.monotonic())
            await asyncio.sleep(0.005)

    hb = asyncio.create_task(heartbeat())
    await asyncio.sleep(0.25)

    # ~50 DISTINCT texts so memo hits do not mask inference, including a
    # 640-char text. The first call pays the cold lazy build.
    texts = [
        'Distinct English sentence number {} about ordinary topics and current events for language detection.'.format(i)
        for i in range(49)
    ]
    texts.append(LONG_TEXT)
    texts.append('Le gouvernement francais a annonce une nouvelle politique climatique pour les prochaines annees.')
    # Adversarial input: a hostile dotted-run embed
    # description exercises the synchronous pre-dispatch guard phase — the
    # gate must cover the guard, not only the thread bridge. Dotted runs
    # are alphabetic content (no TLD), so this passes the guard and reaches
    # the classifier: its guard cost must stay linear and its inference
    # bounded. Whether lingua assigns it a confident code is incidental.
    texts.append('a.' * 1500)

    detected = 0
    for text in texts:
        result = await udf.async_execute(_Anything(), _Args(text))
        if isinstance(result, str):
            detected += 1

    await asyncio.sleep(0.25)
    stop.set()
    await hb

    max_gap_ms = max(b - a for a, b in zip(samples, samples[1:])) * 1000.0
    print('HEARTBEAT_MAX_GAP_MS {:.2f}'.format(max_gap_ms))
    print('HEARTBEAT_DETECTED {}'.format(detected))
    print('HEARTBEAT_SAMPLES {}'.format(len(samples)))


asyncio.run(main())
"""


class TestHeartbeat:
    def test_event_loop_heartbeat_under_load(self):
        """AC.10: in a FRESH interpreter (genuinely cold at the native-model
        level — lingua shares models per process), the max event-loop
        heartbeat gap stays under 50 ms across a cold build plus ~50 warm
        detections with distinct texts, including a 640-char text. This is
        the automated regression gate for the measured bridge design: it
        demonstrates bounded observed stalls, not GIL release."""
        script = _HEARTBEAT_CHILD_TEMPLATE.replace('__SRC__', repr(str(SRC_ROOT))).replace(
            '__LONG__', repr(LONG_TEXT_640)
        )
        assert len(LONG_TEXT_640) == 640
        result = subprocess.run(
            [sys.executable, '-c', script],
            cwd=str(PLUGINS_ROOT),
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert result.returncode == 0, f'stdout={result.stdout}\nstderr={result.stderr}'

        max_gap_ms = None
        detected = None
        for line in result.stdout.splitlines():
            if line.startswith('HEARTBEAT_MAX_GAP_MS'):
                max_gap_ms = float(line.split()[1])
            elif line.startswith('HEARTBEAT_DETECTED'):
                detected = int(line.split()[1])
        assert max_gap_ms is not None, f'child printed no heartbeat result: {result.stdout}'
        assert max_gap_ms < 50.0, f'event-loop heartbeat gap {max_gap_ms:.2f} ms exceeds the 50 ms budget'
        assert detected is not None and detected >= 40, (
            f'only {detected} detections ran — inference was masked (memo or guard); distinct texts are required'
        )


# ---------------------------------------------------------------------------
# Rules-integration guide: engine-validated examples (AC.7)
# ---------------------------------------------------------------------------

# The minimal fixture tree mirrors the ruleset shape of `example_rules/`
# (the tracked public exemplar): main.sml → rules/index.sml → rule file +
# models/ stubs + config/. Nothing in example_rules/ is written; the
# exemplar is shape reference only.
_FIXTURE_MAIN_SML = "Import(rules=['models/base.sml'])\n\nRequire(rule='rules/index.sml')\n"

_FIXTURE_RULES_INDEX_SML = """Import(
  rules=[
    'models/base.sml',
    'models/record/base.sml',
    'models/record/post.sml',
    'models/record/profile.sml',
  ],
)

Require(rule='rules/record/post/lang_detect_guide.sml')
"""

_FIXTURE_MODELS = {
    'models/base.sml': """Handle: Entity[str] = EntityJson(
  type='Handle',
  path='$.eventMetadata.handle',
  required=False,
)

OperationKind: Optional[str] = JsonData(
  path='$.operation.action',
  required=False,
)

UserId: Entity[str] = EntityJson(
  type='UserId',
  path='$.did',
  required=False,
)
""",
    'models/record/base.sml': """Import(
  rules=['models/base.sml'],
)

IsCreate = OperationKind == 'create'

Path: str = JsonData(
  path='$.operation.path',
)

Cid: str = JsonData(
  path='$.operation.cid',
)

_UserIdResolved: str = ResolveOptional(optional_value=UserId)
AtUri: Entity[str] = Entity(
  type='AtUri',
  id=f'at://{_UserIdResolved}/{Path}',
)
""",
    'models/record/post.sml': """Import(
  rules=['models/record/base.sml'],
)

PostText: str = JsonData(
  path='$.operation.record.text',
  required=False,
  coerce_type=True,
)

PostTextCleaned: str = CleanString(s=PostText)

_PostEmbedType: Optional[str] = JsonData(
  path="$.operation.record.embed.['$type']",
  required=False,
)

PostHasExternal = _PostEmbedType == 'app.bsky.embed.external'

PostExternalTitle: Optional[str] = JsonData(
  path='$.operation.record.embed.external.title',
  required=False,
)

PostExternalDescription: Optional[str] = JsonData(
  path='$.operation.record.embed.external.description',
  required=False,
)
""",
    'models/record/profile.sml': """Import(
  rules=['models/record/base.sml'],
)

ProfileDescription: str = JsonData(
  path='$.operation.record.description',
  required=False,
  coerce_type=True,
)

ProfileDescriptionCleaned: str = CleanString(s=ProfileDescription)
""",
}

_FIXTURE_RULE_HEADER = """Import(
  rules=[
    'models/base.sml',
    'models/record/base.sml',
    'models/record/post.sml',
    'models/record/profile.sml',
  ],
)
"""

_SML_BLOCK_PATTERN = re.compile(r'```sml\n(.*?)\n```', re.DOTALL)


def _extract_guide_sml_blocks() -> list:
    content = GUIDE_DOC.read_text(encoding='utf-8')
    blocks = _SML_BLOCK_PATTERN.findall(content)
    # The sml-partial blocks (illustrative ruleset edits) must never leak
    # into the compiled set: the pattern anchors on ```sml followed by a
    # newline, so ```sml-partial cannot match.
    assert '```sml-partial' not in ''.join(blocks)
    return blocks


def _write_guide_fixture(tmp_path: Path, rule_content: str) -> Path:
    root = tmp_path / 'ruleset'
    (root / 'rules/record/post').mkdir(parents=True)
    (root / 'models/record').mkdir(parents=True)
    (root / 'config').mkdir(parents=True)

    (root / 'main.sml').write_text(_FIXTURE_MAIN_SML, encoding='utf-8')
    (root / 'rules/index.sml').write_text(_FIXTURE_RULES_INDEX_SML, encoding='utf-8')
    for rel_path, content in _FIXTURE_MODELS.items():
        (root / rel_path).write_text(content, encoding='utf-8')
    (root / 'config/config.yaml').write_text('ui_config:\n  default_summary_features: []\n', encoding='utf-8')
    (root / 'rules/record/post/lang_detect_guide.sml').write_text(rule_content, encoding='utf-8')
    return root


def _validate_fixture(root: Path) -> bool:
    from osprey.engine.ast.sources import Sources
    from osprey.worker.lib.sources_publisher import validate_and_push

    return validate_and_push(Sources.from_path(root), dry_run=True, suppress_warnings=True, quiet=True)


class TestGuideExamplesCompile:
    def test_guide_content_markers(self):
        """The guide documents the UDF name, the ResolveOptional fail-open
        unwrap, and the not-English footgun (AC.7)."""
        content = GUIDE_DOC.read_text(encoding='utf-8')
        assert 'SkywatchDetectLanguage' in content
        assert 'ResolveOptional' in content
        assert 'fail-open' in content
        assert 'footgun' in content.lower()

    def test_guide_sml_blocks_compile_against_the_real_engine(self, tmp_path):
        """The guide's ```sml blocks are extracted from the doc (single
        source of truth), materialized into a minimal example_rules-shaped
        fixture, and validated by the real engine: the production
        ``validate_and_push`` bootstraps the real async plugin UDF registry,
        so argument names/types, Optional[str]/ResolveOptional usage, and
        the gate expressions must all typecheck and compile."""
        blocks = _extract_guide_sml_blocks()
        assert len(blocks) >= 4, 'expected post/embed/profile/wiring pattern blocks in the guide'

        rule_content = _FIXTURE_RULE_HEADER + '\n\n' + '\n\n'.join(block.rstrip() + '\n' for block in blocks)
        root = _write_guide_fixture(tmp_path, rule_content)
        assert _validate_fixture(root) is True, 'guide snippets must compile against the real engine'

    def test_negative_control_misspelled_argument_fails_validation(self, tmp_path):
        """A deliberately-invalid variant of the extracted snippet must
        FAIL validation, proving the compile check has teeth (AC.7)."""
        blocks = _extract_guide_sml_blocks()
        joined = '\n\n'.join(block.rstrip() + '\n' for block in blocks)
        assert 'text=PostTextCleaned' in joined, 'the post snippet anchor is missing from the guide'
        bad = joined.replace('text=PostTextCleaned', 'textt=PostTextCleaned', 1)

        rule_content = _FIXTURE_RULE_HEADER + '\n\n' + bad
        root = _write_guide_fixture(tmp_path, rule_content)
        assert _validate_fixture(root) is False, 'an unknown keyword argument must fail validation'


# ---------------------------------------------------------------------------
# Docs contract (AC.8): models/README.md provenance + benchmark
# ---------------------------------------------------------------------------


class TestDocsContract:
    def test_models_readme_records_lingua_provenance_and_benchmark(self):
        """models/README.md gains the lingua section: wheel-embedded
        provenance (uv.lock pin), the thread-bridge/lazy-load decision, the
        planning heartbeat table, and the UDF-path benchmark with p50
        numbers (AC.8)."""
        content = MODELS_README.read_text(encoding='utf-8')
        assert 'lingua' in content.lower()
        assert 'SkywatchDetectLanguage' in content
        assert 'uv.lock' in content
        # The bridge decision and the lazy-load choice are recorded.
        assert 'thread bridge' in content
        assert re.search(r'lazy', content, re.IGNORECASE)
        # The heartbeat measurement is recorded.
        assert 'heartbeat' in content.lower()
        # The Phase 7 benchmark table exists with at least one p50 number.
        assert re.search(r'p50\s*[0-9.]+', content)
        # The refresh procedure is documented.
        assert 'lingua-language-detector' in content
