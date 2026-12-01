# /// script
# requires-python = ">=3.12"
# dependencies = ["lingua-language-detector>=2.2,<3"]
# ///
"""GIL-heartbeat gate for the SkywatchDetectLanguage thread bridge (deployment-host re-verification).

Measures the worst event-loop stall while lingua language detection runs through the
UDF's bridge shape: a single-worker ``ThreadPoolExecutor`` with a 5 ms heartbeat task
on the loop. lingua's native compute is not known to release the GIL, so the
event-loop stall is the quantity that matters — this script measures it, it does not
assume it.

Process isolation is mandatory: lingua shares its models at the native level and
loads them once per process, so scenarios must never share an interpreter. This
script therefore runs one fresh subprocess per scenario:

* ``eager``  — baseline heartbeat → eager build
  (``LanguageDetectorBuilder.from_all_languages().with_preloaded_language_models()
  .build()`` in the bridge thread) → warm batch (n=450 detections).
* ``lazy``   — baseline heartbeat → lazy build (``from_all_languages().build()``,
  the UDF's choice) → genuinely-cold first-encounter detections (9 languages,
  Latin/CJK/Cyrillic, before any model load in that child) → warm batch (n=450).

Invoked with no ``--scenario``, the script is the orchestrator: it spawns both
children, prints the summary table, and exits non-zero if any max stall exceeds the
budget (default 50 ms) or any sanity check fails. Reference numbers recorded on the
dev host (2026-11-25, Python 3.14, Linux x86_64, 32 CPUs, isolated per-scenario
processes):

  baseline 5.52-5.69 ms | eager build stall 5.80 ms | lazy build stall 6.09 ms
  genuinely-cold first encounters: per-call p50 2.11 / p90 4.13 / max 12.12 ms,
  max stall 15.32 ms | warm n=450: p50 0.91 / p90 1.41 / p99 2.03 / max 3.46 ms,
  max stall 18.63-22.52 ms | sanity: French COP31 string -> FRENCH 0.899,
  emoji+URL noise -> ENGLISH 0.281.

Measurement discipline: the heartbeat is armed before the first dispatch, all
timestamps are ``time.monotonic()``, each phase takes a trailing post-completion
sample (0.25 s) so stalls that surface after the awaited work completes are
counted, and each phase row prints the child's baseline alongside it.

The UDF design this gate protects (see skywatch_plugins/docs/language-detection.md
and models/README.md): single-worker thread bridge with LAZY model loading. If a
deployment host fails this budget, the documented escalation is a single-child
process bridge — future work, not part of the current design.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable, Dict, List, Optional

# The UDF bridge shape: one worker thread, detection dispatched per call.
HEARTBEAT_INTERVAL_SECONDS = 0.005
TRAILING_SAMPLE_SECONDS = 0.25
BASELINE_SECONDS = 1.0
WARM_ROUNDS = 50  # x 9 texts = 450 detections, matching the planning run
DEFAULT_BUDGET_MS = 50.0

# Recorded sanity anchors (lingua 2.2.0, deterministic FST models — reproduced in
# both planning runs). The assertion is on language identity; confidences are
# printed for comparison and flagged when they drift from the recording.
COP31_TITLE = 'La « pire de toutes les COP » touche à sa fin sans accord et avec un retard historique'
NOISE_INPUT = '🚨🚨🚨 🔥 https://example.com/whatever'
RECORDED_COP_CONFIDENCE = 0.899
RECORDED_NOISE_CONFIDENCE = 0.281
CONFIDENCE_DRIFT = 0.05

_BASE_SENTENCE = (
    'SkyWatch processes every post on the public firehose and classifies '
    'language in place; the detector reads the raw text and returns a code '
    'together with a confidence value. '
)
# ~640 chars: a long-input latency case (embed-card title/description
# scale; post text caps lower), included so the warm batch covers the
# worst per-call latency shape.
LONG_ENGLISH_640 = _BASE_SENTENCE * 4

WARM_TEXTS = [
    LONG_ENGLISH_640,
    'Le gouvernement français a annoncé une nouvelle politique climatique pour les prochaines années.',
    'Die deutschen Forscher haben eine bemerkenswerte Entdeckung in der Antarktis gemacht.',
    'El equipo español ha logrado una victoria histórica en el campeonato mundial de baloncesto.',
    'La squadra italiana ha vinto il campionato europeo di calcio dopo una finale emozionante.',
    'O mercado português de energia renovável cresceu significativamente no último trimestre.',
    'De Nederlandse economie groeide vorig jaar sterker dan verwacht volgens nieuwe cijfers.',
    'Российские учёные разработали новый метод очистки воды с использованием наноматериалов.',
    '中国科学家宣布在量子通信领域取得重大突破，这将改变未来的信息安全技术。',
]


class Heartbeat:
    """A 5 ms heartbeat task whose wake timestamps record event-loop stalls.

    The loop is stalled whenever a wake is late; the gap between consecutive
    wakes is the stall measurement. Armed once, before the first dispatch, and
    kept running through the trailing sample of every phase.
    """

    def __init__(self) -> None:
        self.samples: List[float] = []
        self._stop = asyncio.Event()
        self._task: Optional[asyncio.Task] = None

    async def start(self) -> None:
        self._task = asyncio.create_task(self._run())

    async def _run(self) -> None:
        while not self._stop.is_set():
            self.samples.append(time.monotonic())
            await asyncio.sleep(HEARTBEAT_INTERVAL_SECONDS)

    async def stop(self) -> None:
        self._stop.set()
        if self._task is not None:
            await self._task

    def mark(self) -> int:
        return len(self.samples)

    def max_gap_seconds(self, start_index: int, end_index: int) -> float:
        """Worst gap between consecutive wakes inside [start_index, end_index].

        The wake immediately BEFORE ``start_index`` is included so a stall that
        begins with the dispatch itself (before the first in-window wake) is
        still counted.
        """
        low = max(0, start_index - 1)
        window = self.samples[low : end_index + 1]
        if len(window) < 2:
            return 0.0
        return max(b - a for a, b in zip(window, window[1:]))


async def _phase(hb: Heartbeat, label: str, work: Callable[[], Any]) -> Dict[str, Any]:
    """Run ``work`` as one measured phase: dispatch → await → trailing sample."""
    start = hb.mark()
    wall_start = time.monotonic()
    outcome = await work()
    await asyncio.sleep(TRAILING_SAMPLE_SECONDS)
    end = hb.mark()
    return {
        'phase': label,
        'wall_seconds': round(time.monotonic() - wall_start - TRAILING_SAMPLE_SECONDS, 3),
        'max_stall_ms': round(hb.max_gap_seconds(start, end) * 1000.0, 2),
        'outcome': outcome,
    }


def _percentiles(latencies: List[float]) -> Dict[str, Any]:
    if not latencies:
        return {'n': 0}
    ordered = sorted(latencies)

    def at(fraction: float) -> float:
        index = min(len(ordered) - 1, max(0, round(fraction * (len(ordered) - 1))))
        return ordered[index]

    return {
        'n': len(ordered),
        'p50_ms': round(at(0.50) * 1000.0, 2),
        'p90_ms': round(at(0.90) * 1000.0, 2),
        'p99_ms': round(at(0.99) * 1000.0, 2),
        'max_ms': round(ordered[-1] * 1000.0, 2),
        'mean_ms': round(statistics.fmean(ordered) * 1000.0, 2),
    }


def _detect_one(detector: Any, text: str, latencies: List[float]) -> Any:
    """Thread-side detection with per-call latency, mirroring the UDF worker."""
    started = time.monotonic()
    values = detector.compute_language_confidence_values(text)
    latencies.append(time.monotonic() - started)
    return values[0]


async def run_scenario(scenario: str, budget_ms: float) -> int:
    """One fresh-process scenario. Returns a process exit code."""
    from lingua import Language, LanguageDetectorBuilder

    loop = asyncio.get_running_loop()
    executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix='lang-detect-smoke')
    hb = Heartbeat()
    await hb.start()
    phases: List[Dict[str, Any]] = []
    warm_latencies: List[float] = []
    cold_latencies: List[float] = []
    sanity: List[Dict[str, Any]] = []
    exit_code = 0

    try:
        # --- baseline: heartbeat alone, before any dispatch ---
        start = hb.mark()
        await asyncio.sleep(BASELINE_SECONDS)
        baseline_ms = round(hb.max_gap_seconds(start, hb.mark()) * 1000.0, 2)
        phases.append(
            {'phase': 'baseline_5ms_heartbeat', 'wall_seconds': BASELINE_SECONDS, 'max_stall_ms': baseline_ms}
        )

        # --- detector build, inside the bridge thread like the UDF loader ---
        if scenario == 'eager':

            def build_eager() -> Any:
                return LanguageDetectorBuilder.from_all_languages().with_preloaded_language_models().build()

            phase = await _phase(
                hb, 'eager_cold_build_with_preloaded_models', lambda: loop.run_in_executor(executor, build_eager)
            )
        else:

            def build_lazy() -> Any:
                return LanguageDetectorBuilder.from_all_languages().build()

            phase = await _phase(hb, 'lazy_build_no_preload', lambda: loop.run_in_executor(executor, build_lazy))
        detector = phase.pop('outcome')
        phases.append(phase)

        # --- detection phases, one executor dispatch per call (UDF bridge shape) ---
        if scenario == 'lazy':
            # Genuinely cold: these 9 texts trigger the per-language model loads
            # because nothing has loaded a model in this child yet.
            async def first_encounters() -> None:
                for text in WARM_TEXTS:
                    await loop.run_in_executor(executor, _detect_one, detector, text, cold_latencies)

            phase = await _phase(hb, 'genuinely_cold_first_encounters_9', first_encounters)
            phase['per_call'] = _percentiles(cold_latencies)
            phases.append(phase)

        async def warm_batch() -> None:
            for _ in range(WARM_ROUNDS):
                for text in WARM_TEXTS:
                    await loop.run_in_executor(executor, _detect_one, detector, text, warm_latencies)

        phase = await _phase(hb, f'warm_n{len(warm_latencies)}', warm_batch)
        # warm_batch appends into warm_latencies before the phase returns; the
        # label needs the final n, fixed up after the fact.
        phase['phase'] = f'warm_n{len(warm_latencies)}'
        phase['per_call'] = _percentiles(warm_latencies)
        phases.append(phase)

        # --- sanity checks (after all measured phases; not measured themselves) ---
        for label, text, expected, recorded in (
            ('french_cop31_title', COP31_TITLE, Language.FRENCH, RECORDED_COP_CONFIDENCE),
            ('emoji_url_noise', NOISE_INPUT, Language.ENGLISH, RECORDED_NOISE_CONFIDENCE),
        ):
            top = await loop.run_in_executor(executor, _detect_one, detector, text, [])
            confidence = round(float(top.value), 3)
            # PyO3 hands back a fresh wrapper object per access, so identity
            # never holds; compare the enum variant names as strings.
            ok = top.language.name == expected.name
            drifted = abs(float(top.value) - recorded) > CONFIDENCE_DRIFT
            if not ok or drifted:
                exit_code = 1
            sanity.append(
                {
                    'input': label,
                    'language': str(top.language),
                    'expected': str(expected),
                    'confidence': confidence,
                    'recorded_confidence': recorded,
                    'language_ok': ok,
                    'confidence_drifted': drifted,
                }
            )
    finally:
        await hb.stop()
        executor.shutdown(wait=True)

    max_stall_ms = max(p['max_stall_ms'] for p in phases)
    budget_exceeded = max_stall_ms > budget_ms
    if budget_exceeded:
        exit_code = 1

    result = {
        'scenario': scenario,
        'phases': phases,
        'sanity': sanity,
        'max_stall_ms': max_stall_ms,
        'budget_ms': budget_ms,
        'budget_exceeded': budget_exceeded,
    }
    for phase in phases:
        per_call = phase.get('per_call')
        extra = ''
        if per_call and per_call.get('n'):
            extra = (
                f' | per-call p50 {per_call["p50_ms"]} / p90 {per_call["p90_ms"]} / '
                f'p99 {per_call["p99_ms"]} / max {per_call["max_ms"]} ms (n={per_call["n"]})'
            )
        print(
            f'[{scenario}] {phase["phase"]:<40} wall {phase["wall_seconds"]:>6}s | '
            f'max stall {phase["max_stall_ms"]:>7.2f} ms (baseline {baseline_ms:.2f}){extra}'
        )
    for check in sanity:
        status = 'ok' if check['language_ok'] and not check['confidence_drifted'] else 'FAILED'
        print(
            f'[{scenario}] sanity {check["input"]:<20} {check["language"]:<8} '
            f'conf {check["confidence"]} (recorded {check["recorded_confidence"]}) {status}'
        )
    print(f'[{scenario}] max stall across phases: {max_stall_ms:.2f} ms (budget {budget_ms:.0f} ms)')
    print('RESULT ' + json.dumps(result))
    return exit_code


def run_orchestrator(budget_ms: float) -> int:
    """Parent mode: one fresh subprocess per scenario, then aggregate."""
    overall = 0
    for scenario in ('eager', 'lazy'):
        proc = subprocess.run(
            [sys.executable, __file__, '--scenario', scenario, '--budget-ms', str(budget_ms)],
            capture_output=False,
            text=True,
        )
        if proc.returncode != 0:
            overall = 1
            print(f'[orchestrator] scenario {scenario} exited {proc.returncode}')
    print(
        f'[orchestrator] scenarios complete; exit {overall} '
        f'({"all stalls within budget" if overall == 0 else "BUDGET OR SANITY FAILURE"})'
    )
    return overall


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--scenario', choices=('eager', 'lazy'), default=None, help=argparse.SUPPRESS)
    parser.add_argument(
        '--budget-ms', type=float, default=DEFAULT_BUDGET_MS, help='max allowed event-loop stall (default 50)'
    )
    args = parser.parse_args()
    if args.scenario is None:
        return run_orchestrator(args.budget_ms)
    return asyncio.run(run_scenario(args.scenario, args.budget_ms))


if __name__ == '__main__':
    sys.exit(main())
