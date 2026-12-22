# Local model checkpoints

Stage local `ClassifierScore` checkpoints under `models/<classifier-id>/`.
Compose mounts `./models:/osprey/models:ro` read-only into the worker
([`docker-compose.yaml.example`](../docker-compose.yaml.example)), and
`.gitignore` ignores `models/*` while keeping `models/README.md` tracked.

A clean checkout stages no checkpoints, so the shipped local classifiers are
inert by default and return `None` without loading a model or importing torch.
For full backend configuration, rule wiring, and metrics
(`osprey_classifier_*`), see the
[classifiers guide](../skywatch_plugins/docs/classifiers.md).

## Checkpoint layout

| Family | Files under `models/<classifier-id>/` | What the local backend checks |
| --- | --- | --- |
| `sequence_classification` | `config.json`, `tokenizer_config.json`, a tokenizer payload (`tokenizer.json`, `vocab.json` + `merges.txt`, or `vocab.txt`), and exactly one weight file (`model.safetensors` or `pytorch_model.bin`) | `sha256` matches the staged weight file. `config.json` `id2label` maps contiguous `0..n-1` indices to unique non-empty label names, and `primary_label` appears in `id2label`. |
| `pooled_student` | `student/{best.pt,calibration.json,manifest.json}` and `encoder/{config.json,tokenizer_config.json,special_tokens_map.json,tokenizer.json}` plus an encoder weight file (`pytorch_model.bin` or `model.safetensors`) | `sha256` matches `student/best.pt`. `calibration.json` `temperature` is finite and positive and equals `manifest.json` `calibration.temperature`. |

## Shipped example classifiers

The [example classifier registry](../example_rules/config/classifiers.yaml)
declares two local classifiers and pins their weight digests:

| Classifier ID | Family | Staged path(s) | Pinned `sha256` | Identity files and smoke test |
| --- | --- | --- | --- | --- |
| `example-hate` | `sequence_classification` | `models/example-hate/` | `96624a468e48566db8921a56d08126426da606f0c8c78cfb8ec9e407c7bd5ffa` | `config.json` `id2label` (`primary_label: hate`); gated smoke fixtures in `TestLocalModelSmokeSequence` |
| `example-spam-title` | `pooled_student` | `models/example-spam-title/student/`, `models/example-spam-title/encoder/` | `5fbec9a93ade0f53bdd4f5119b1ff680f7fab0c57d89e58d30e6cde4c052f6cf` | `student/manifest.json` and `student/calibration.json`; gated smoke fixtures in `TestLocalModelSmokeStudent` |

Both gated smoke classes live in
[`skywatch_plugins/tests/udfs/classifiers/test_local_backends.py`](../skywatch_plugins/tests/udfs/classifiers/test_local_backends.py)
and carry the `local_model` pytest marker. They assert the pinned weight
digests, identity metadata (label mapping and truncation for `example-hate`;
calibration temperature and manifest identity for `example-spam-title`), and
recorded probe scores.

Staging the files for a configured classifier satisfies the presence guard and
activates it with no registry edit (restart workers so the bind mount is
visible and any cached state is fresh). If a staged weight file fails the
`sha256` check or identity validation, the worker fails open and returns `None`
until the staged files or registry pin are corrected.

## Provenance template

Use this template when recording provenance for a new local classifier:

| Field | What to record |
| --- | --- |
| Identity | Classifier ID, family, source repository, pinned revision, and license status for the weights and data. |
| Files | One row per artifact with its staged path and SHA-256 digest. |
| Inputs and scores | Input field, truncation length, label mapping or calibration temperature, and known limitations. |
| Verification | Smoke fixture path, recorded probe scores, tolerances, and benchmark conditions. |
| Refresh | Source files to copy, registry fields to update, and checks to run before restart. |

## Staging, verification, and refresh

1. Stage the checkpoint files under `models/<classifier-id>/` using the layout
   for its family.
2. Check each staged weight file with `sha256sum` against the `sha256` pin in
   your ruleset's `config/classifiers.yaml`.
3. When swapping in new weights, update the `sha256` in
   `config/classifiers.yaml` and the recorded fixtures in
   `skywatch_plugins/tests/udfs/classifiers/test_local_backends.py` together.
   For `sequence_classification` checkpoints, also verify `primary_label`
   against the new `config.json` `id2label`.
4. From the repository root, run the gated smoke suite:

   ```sh
   uv run pytest -m local_model skywatch_plugins/tests/udfs/classifiers/test_local_backends.py -rs
   ```

   A skipped test does not verify a checkpoint. `TestLocalModelSmokeSequence`
   verifies `example-hate`; `TestLocalModelSmokeStudent` verifies
   `example-spam-title`.
5. Restart workers after staging or replacing a checkpoint. Loaded models are
   cached for the process lifetime.

## Language detection

**Not staged under `models/`.** `SkywatchDetectLanguage` uses
`lingua-language-detector` (Rust/PyO3, FST models for 75 languages embedded in
the wheel, no runtime dependencies, fully offline). Provenance is pinned in
[`skywatch_plugins/pyproject.toml`](../skywatch_plugins/pyproject.toml)
(`lingua-language-detector>=2.2,<3`) and locked in [`uv.lock`](../uv.lock)
(version 2.2.0, `cp314` manylinux wheels).

There is no model directory or digest pin: the UDF is enabled by default and
configured via `OSPREY_LANG_DETECT_ENABLED` (kill switch, default `true`),
`OSPREY_LANG_MIN_CONFIDENCE` (default `0.5`), and `OSPREY_LANG_DETECT_TIMEOUT`
(default `5`) in
[`docker-compose.yaml.example`](../docker-compose.yaml.example). Runtime memory
is a few dozen MB across all models (loaded lazily, once per process); the
worker image grows by ~170 MB for the platform wheel with embedded models. For
SML rule recipes and threshold guidance, see the
[language-detection guide](../skywatch_plugins/docs/language-detection.md).

### Event-loop heartbeat measurement

Dev host measurement (2026-11-25, Python 3.14, Linux x86_64, 32 CPUs). The
bridge design — **single-worker `ThreadPoolExecutor` thread bridge with LAZY
model loading** — was settled by a per-scenario fresh-process measurement.
Because lingua shares its models at the native level and loads them once per
process, scenarios must never share an interpreter (an initial single-process
run ordered eager→lazy was discarded because its lazy numbers measured a warm
native model cache):

| Phase (each in its own fresh process) | Wall time | Per-call latency | Max event-loop stall |
| --- | --- | --- | --- |
| baseline (5 ms heartbeat) | — | — | 5.52–5.69 ms |
| eager cold build (`with_preloaded_language_models`) | 0.10 s | — | 5.80 ms |
| warm, n=450 (9 languages, incl. 640-char) | — | p50 0.91 / p90 1.43 / p99 2.10 / max 11.33 ms | 22.52 ms |
| lazy build (no preload) | 0.10 s | — | 6.09 ms |
| genuinely-cold lazy first-encounter (9 languages, Latin/CJK/Cyrillic; no prior load in the process) | — | p50 2.11 / p90 4.13 / max 12.12 ms | 15.32 ms |
| warm after first encounters, n=450 | — | p50 0.91 / p90 1.41 / p99 2.03 / max 3.46 ms | 18.63 ms |

Re-verified on 2026-11-25 after install via the committed deployment-host gate
[`scripts/smoke_lang_detect_gil_heartbeat.py`](../scripts/smoke_lang_detect_gil_heartbeat.py):

```sh
uv run scripts/smoke_lang_detect_gil_heartbeat.py
```

The script runs per-scenario fresh subprocesses with an armed heartbeat before
dispatch, monotonic timestamps, and a trailing post-completion sample, exiting
non-zero above a 50 ms event-loop stall budget. Sanity anchors reproduced
exactly (`FRENCH 0.899`, `ENGLISH 0.281` — the FST models are deterministic):

| Phase | Max event-loop stall | Per-call p50 / p90 / p99 / max |
| --- | --- | --- |
| eager build (warm page cache) | 5.81 ms | — |
| eager warm n=450 | 15.39 ms | 1.54 / 1.79 / 3.00 / 14.08 ms |
| lazy build | 5.63 ms | — |
| lazy genuinely-cold first encounters (9) | 16.54 ms | 2.96 / 3.83 / 14.33 / 14.33 ms |
| lazy warm n=450 | 7.39 ms | 1.52 / 1.77 / 2.85 / 3.91 ms |

Known measurement artifact: the first run after a fresh install (cold page
cache) showed the eager preload stalling the loop 51.75 ms by preloading 75
models in one GIL-held span. That path is not the deployed design (lazy load
is); re-running after the cache warms restores ~5.8 ms. Re-run once before
concluding a host failure from a single cold-cache run.

**Decision: lazy load, single-worker thread bridge.** Lazy loading measured a
15.32 ms worst stall at genuinely-cold first encounters and 18.63 ms under
sustained warm load versus the 50 ms budget; eager preloading buys nothing (the
one-time build is equally fast either way). The measurement demonstrates
**bounded observed stalls**, not GIL release — upstream lingua-rs does not
expose an explicit PyO3 `allow_threads`. The regression gates are
`scripts/smoke_lang_detect_gil_heartbeat.py` (deployment host) and
`skywatch_plugins/tests/udfs/test_lang_detect.py::TestHeartbeat`
(fresh-interpreter, CI). If a deployment host ever fails the recorded budget,
the escalation — a single-child process bridge with parent-owned slot release
on future completion — is future work, deliberately not part of the current
design.

### Benchmark through the UDF scoring path

Dev host measurement (2026-11-25, single thread): 217 representative inputs (50
distinct English, 50 French, 25 German, 25 Spanish, 10 Italian, 10 Portuguese,
10 Dutch, 8 Russian, 8 Chinese, 12 URL-heavy, 6 emoji-heavy French, the COP31
title and description, one 640-char text), driven through
`udfs.lang_detect._score_text` (the exact function the worker thread calls),
warm models: **p50 1.11 ms / p90 1.43 ms / p99 3.41 ms / max 12.96 ms / mean
1.19 ms ⇒ ~842 passes/sec single-threaded**; one-time lazy build 0.001–0.01 s
in a warm process (planning recorded 0.10 s including cold-start effects). All
217 inputs classified to their intended language code. The in-process LRU memo
(4096 entries, raw `(code, confidence)`) absorbs repeats at zero thread cost.

**Scope limit:** local numbers do not demonstrate deployment headroom. The
deployment-host CPU and the observed eligible-event rate per replica are the
deciding inputs — re-run `scripts/smoke_lang_detect_gil_heartbeat.py` on
deployment-class hardware before enabling high-volume rule wiring, and watch
`lang_detect_evaluations{outcome="skipped_overloaded"}` after wiring.

### Refreshing `lingua-language-detector`

1. Upgrade the lockfile pin (there is no staged directory or digest to update):

   ```sh
   uv lock --upgrade-package lingua-language-detector
   ```

2. Re-run `uv run scripts/smoke_lang_detect_gil_heartbeat.py` and confirm the
   max stall stays under 50 ms. Update the sanity anchors (French COP31 string
   → `FRENCH 0.899`, emoji+URL noise → `ENGLISH 0.281`) if the version changed.
3. Re-run the benchmark above (or the recorded-value assertions in
   [`skywatch_plugins/tests/udfs/test_lang_detect.py`](../skywatch_plugins/tests/udfs/test_lang_detect.py))
   and update this section's numbers.
4. Restart workers — the detector is cached for the process lifetime.
