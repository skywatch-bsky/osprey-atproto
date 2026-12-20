# Local model checkpoints

Stage local `ClassifierScore` checkpoints under `models/<classifier-id>/`. Compose mounts `models/` read-only at `/osprey/models` in the worker. Git ignores the checkpoint files. Without them, the example classifiers return `None` without loading a model.

## Choose the layout

| Family | Files under `models/<classifier-id>/` | What the registry checks |
| --- | --- | --- |
| `sequence_classification` | `config.json`, `tokenizer_config.json`, tokenizer files, and exactly one of `model.safetensors` or `pytorch_model.bin` | `sha256` identifies the weights. `primary_label` names the default score in `id2label`. |
| `pooled_student` | `student/{best.pt,calibration.json,manifest.json}` and `encoder/` with the encoder configuration, tokenizer, and weights | `sha256` identifies `student/best.pt`. The calibration temperature must match the manifest. |

The [example registry](../example_rules/config/classifiers.yaml) already names both directories and pins both digests. To reuse existing files, copy the **contents** of each old directory to its destination:

| Existing directory under `models/` | Destination under `models/` |
| --- | --- |
| `dynabench-r4-target-v1/` | `example-hate/` |
| `skywatch-spam-v0.4-small/` | `example-spam-title/student/` |
| `mmBERT-small/` | `example-spam-title/encoder/` |

## Record provenance and refresh a checkpoint

Use this template for each new classifier:

| Field | What to record |
| --- | --- |
| Identity | Classifier ID, family, source repository, pinned revision, and license status for the weights and data. |
| Files | One row per artifact with its staged path and SHA-256 digest. |
| Inputs and scores | Input field, truncation length, label mapping or calibration temperature, and known limitations. |
| Verification | Smoke fixture path, recorded probe scores, tolerances, and benchmark conditions. |
| Refresh | Source files to copy, registry fields to update, and checks to run before restart. |

1. Stage the pinned files in the layout for the classifier family.
2. Compare `sha256sum` for each file with the source record.
3. For new weights, update the registry digest and the recorded fixtures together. Check `primary_label` against the sequence checkpoint’s `id2label`.
4. From the repository root, run the gated checks:

   ```sh
   uv run pytest -m local_model skywatch_plugins/tests/udfs/classifiers/test_local_backends.py -rs
   ```

   A skip does not verify a checkpoint. `TestLocalModelSmokeSequence` checks the hate model. `TestLocalModelSmokeStudent` checks the title model.

5. Restart workers after replacing a loaded checkpoint.

## Historical model records

The following two records preserve the original digests, probe results, benchmark conditions, and refresh procedures. Their UDF names, environment settings, test paths, and staging paths describe the old deployment. Use the registry, destinations, and smoke command above for current deployments.

## dynabench-r4-target-v1 (used by `SkywatchHateScore`)

Binary hate-speech probability for post text: the DynaBench R4 "target model"
(`facebook/roberta-hate-speech-dynabench-r4-target`, Vidgen et al., "Learning
from the Worst", ACL 2021 — the M4 target model from the fourth DynaBench
round). Architecture: `RobertaForSequenceClassification` (RoBERTa-base,
~125M params); score = `softmax(logits)[1]` = **P(hate)**. The declared
`id2label` is authoritative: `{"0": "nothate", "1": "hate"}` —
`OSPREY_HATE_POSITIVE_INDEX=1`. Trained on DynaHate, a human-annotated,
adversarially collected dataset (dynamically generated against the model);
the model card reports ~95% accuracy on HATECHECK and macro-F1 76 on the R4
test set (paper Table 4). **Not Bluesky-specific** — DynaHate is
synthetic-but-human-annotated adversarial text, so scores are indicative,
not calibrated for this platform; softmax is used raw (no temperature
calibration available).

Input contract: raw or CleanString-normalized post text; the tokenizer
truncates at 128 tokens (RoBERTa's maximum is 512; posts are short and 128
keeps CPU latency low).

License status: the model repo carries **no license tag** (verified via the
HF API, 2026-11-16). The operator explicitly deprioritized this ("not
applicable", 2026-11-16) — recorded here factually, not treated as a
deployment blocker. The underlying DynaHate dataset
(`bvidgen/Dynamically-Generated-Hate-Speech-Dataset`, v0.2.x) is CC-BY 4.0.

| file | sha256 |
| --- | --- |
| `dynabench-r4-target-v1/model.safetensors` | `96624a468e48566db8921a56d08126426da606f0c8c78cfb8ec9e407c7bd5ffa` |
| `dynabench-r4-target-v1/config.json` | `e3a502e6b8623dc154675878e906be31b7c0b4a5bfc71c3b657145bf358d15c3` |
| `dynabench-r4-target-v1/vocab.json` | `06b4d46c8e752d410213d9548eb27a54db70fda0319b6271fb8d59dead5e1cab` |
| `dynabench-r4-target-v1/merges.txt` | `1ce1664773c50f3e0cc8842619a93edc4624525b728b188a9e0be33b7726adc5` |
| `dynabench-r4-target-v1/tokenizer_config.json` | `ab7c8ea1c6c05afd1ee723c80d7460e71c04d88ae0880c06fbca0ef23a8d4fe9` |
| `dynabench-r4-target-v1/special_tokens_map.json` | `378eb3bf733eb16e65792d7e3fda5b8a4631387ca04d2015199c4d4f22ae554d` |

Checkpoint snapshot: `facebook/roberta-hate-speech-dynabench-r4-target` @
`391c99ab8b3f65beb77746a2cf6ddf1ddf9817e6` (the safetensors-variant commit;
`model.safetensors` is staged, the duplicate `pytorch_model.bin` is not).
The `pytorch_model.bin`/`.bin`-side digests above therefore do not cover it
by design.

Load-path verification (2026-11-16, transformers 5.x, torch CPU): the
canonical published probe string scores P(hate)=0.856369 (matches the
`evaluate` toxicity measurement's documented 0.8564 for "he is a
douchebag"); "women are worthless and should not be allowed to work" →
0.9998; benign strings → ~0.0001. The smoke test in
`skywatch_plugins/tests/udfs/test_hate_score.py::TestLocalModelSmoke::test_local_model_smoke_fixtures`
asserts these values plus the digest and the `id2label` mapping (runs
automatically when this directory is populated). Note the model's hate
notion is DynaHate-specific ("abusive speech targeting specific group
characteristics"): generic profanity-free hostility without a targeted group
can score low — do not hand-roll probe fixtures from intuition; use the
recorded strings.

In-house upgrade path (documented, not built): a fine-tune of
`GroNLP/hateBERT` on the CC-BY-4.0 DynaHate data in the
`spam-classifier-lab` pattern would combine the HateBERT encoder with
R4-grade data. The UDF is checkpoint-agnostic — any directory with a
`*ForSequenceClassification` safetensors/pytorch checkpoint plus a
tokenizer works — so swapping checkpoints touches only the staged files,
the pinned digest, and `OSPREY_HATE_POSITIVE_INDEX`.

### Benchmark (local venv, 2026-11-16)

RoBERTa-base @ 128-token truncation, `OSPREY_HATE_LOCAL_TORCH_THREADS=2`
(the compose value), single worker thread, 200 representative-length inputs
(5–300 words, mean ~64 tokens after truncation): **p50 61 ms / p90 106 ms /
p99 108 ms / mean 63 ms ⇒ ~15.8 passes/sec per replica.** Well under the
rollback criterion (p99 < 1 s; projected utilization < 50% of one core).

**Scope limit, stated explicitly:** local numbers do NOT demonstrate
deployment headroom. The deployment-host CPU and the observed eligible
(English, non-empty, create) post rate per replica are the deciding inputs
and must be measured at deployment time — the 12 replicas divide network
volume but are contention, not capacity. Rule of thumb: a replica scoring
more than ~8 eligible posts/sec sustained would saturate the single worker
(at ~15.8 passes/sec, one running + one queued); sustained
`hate_score_evaluations{outcome="skipped_overloaded"}` or
`inference_timeout` rates after enablement mean the SML gate is too wide.

### Refresh procedure (dynabench-r4-target-v1)

1. Re-pin: download the new revision with `huggingface_hub.snapshot_download`
   (pin `revision=<COMMIT_SHA>`; stage `model.safetensors`, never the
   duplicate `pytorch_model.bin`) into `models/dynabench-r4-target-v1/`.
2. Re-hash with `sha256sum` and update `OSPREY_HATE_LOCAL_SHA256` in
   `docker-compose.yaml` (the worker fails open on mismatch).
3. Derive the positive index from the authoritative `config.json`
   `id2label` and update `OSPREY_HATE_POSITIVE_INDEX` — then regenerate the
   smoke fixtures in `test_hate_score.py::TestLocalModelSmoke::test_local_model_smoke_fixtures`
   (digest + recorded scores + the assertion that the higher-scoring index
   maps to the label string `'hate'`) TOGETHER; the fixtures are the guard
   against silent label inversion on a swapped checkpoint.
4. Restart workers — changing checkpoints requires a worker restart.

## skywatch-spam-v0.4-small (used by `SkywatchSpamTitleScore`)

Distilled student classifier for `site.standard.document` title spam
(`spamlab-cope-softkd-v0.4-small`). Architecture: `jhu-clsp/mmBERT-small`
encoder + masked mean pooling + single-logit linear head; score =
`sigmoid(logit / 1.359356)`. Input contract: **the raw title string only**
(tokenizer truncates at 64 tokens) — never post text or body content.

| file | sha256 |
| --- | --- |
| `skywatch-spam-v0.4-small/best.pt` | `5fbec9a93ade0f53bdd4f5119b1ff680f7fab0c57d89e58d30e6cde4c052f6cf` |
| `mmBERT-small/pytorch_model.bin` | `be7c9ce2af947fb5bb17a3bc919552f898c5ef4164bf0a7190cf25a0f98f85b6` |

Encoder snapshot: `jhu-clsp/mmBERT-small` @ `abc32620dd4f6ab06f5fbe905dc25f310618e09f`.

Provenance and the reference inference recipe live in the lab repo:
`../spam-classifier-lab/docs/skywatch-spam-integration.md` (code shape) and
`../spam-classifier-lab/data/models/student_v0.4_small/manifest.json` /
`calibration.json` (identity card for THIS checkpoint).

**Caution:** the lab integration guide documents the v0.4-**base** checkpoint
(`mmBERT-base`, 1.2 GB, different sha256 anchor, encoder fetch command, and
smoke table). Follow it only for code shape — every identity number for the
small port comes from `student_v0.4_small/`. Never run the guide's base
verification checklist or smoke table against the small checkpoint.

**Never re-run `spamlab evaluate-student` as a port check** — the gold set is
one-shot by lab contract. The port check is the gated real-model smoke test in
`skywatch_plugins/tests/udfs/test_spam_title.py::TestLocalModelSmoke::test_local_model_smoke_fixtures`
(runs automatically when this directory is populated).

## Refresh procedure

1. Copy from the lab repo (do not copy `predictions.jsonl` or
   `student_eval_manifest*` into `skywatch-spam-v0.4-small/`):

   ```sh
   cp ../spam-classifier-lab/data/models/student_v0.4_small/{best.pt,calibration.json,manifest.json} models/skywatch-spam-v0.4-small/
   cp ../spam-classifier-lab/vendor/mmBERT-small/{config.json,pytorch_model.bin,tokenizer.json,tokenizer_config.json,special_tokens_map.json,README.md} models/mmBERT-small/
   ```

2. Verify digests with `sha256sum` against the new checkpoint's
   `manifest.json`/lab report (the anchors above bind to v0.4-small only).

3. Update `OSPREY_SPAM_LOCAL_SHA256` in `docker-compose.yaml` to the new
   `best.pt` digest (the worker refuses — fails open — on mismatch), and
   update the smoke fixtures in `test_spam_title.py` from the new
   `predictions.jsonl`. Changing checkpoints requires a worker restart.

## lingua-language-detector (used by `SkywatchDetectLanguage`)

**Not staged under `models/`.** The FST language models for all 75 supported
languages are embedded in the `lingua-language-detector` wheel itself
(Rust/PyO3, no runtime dependencies, fully offline); provenance is pinned by
`uv.lock` (`lingua-language-detector>=2.2,<3`, wheel version 2.2.0 — cp314
manylinux wheels, Apache-2.0). There is no `OSPREY_*_MODEL_DIR` and no
digest anchor: the UDF is enabled by default with the
`OSPREY_LANG_DETECT_ENABLED` kill switch. Runtime memory is a few dozen MB
across all models (loaded lazily, once per process); the worker image grows
by ~170 MB (platform wheel with embedded models) — acceptable next to
torch.

### Event-loop heartbeat measurement (2026-11-25, dev host, Python 3.14, Linux x86_64, 32 CPUs)

The bridge design — **single-worker `ThreadPoolExecutor` thread bridge with
LAZY model loading** — was settled by a per-scenario fresh-process
measurement (lingua shares its models at the native level and loads them
once per process, so scenarios must never share an interpreter; an initial
single-process run ordered eager→lazy was discarded as contaminated because
its "lazy" numbers measured a warm native model cache):

| phase (each in its own fresh process) | wall time | per-call latency | max event-loop stall |
| --- | --- | --- | --- |
| baseline (5 ms heartbeat) | — | — | 5.52–5.69 ms |
| eager cold build (`with_preloaded_language_models`) | 0.10 s | — | 5.80 ms |
| warm, n=450 (9 languages, incl. 640-char) | — | p50 0.91 / p90 1.43 / p99 2.10 / max 11.33 ms | 22.52 ms |
| lazy build (no preload) | 0.10 s | — | 6.09 ms |
| genuinely-cold lazy first-encounter (9 languages, Latin/CJK/Cyrillic; no prior load in the process) | — | p50 2.11 / p90 4.13 / max 12.12 ms | 15.32 ms |
| warm after first encounters, n=450 | — | p50 0.91 / p90 1.41 / p99 2.03 / max 3.46 ms | 18.63 ms |

Re-verified on 2026-11-25 after install via
`uv run scripts/smoke_lang_detect_gil_heartbeat.py` (the committed
deployment-host gate: per-scenario fresh subprocesses, armed heartbeat
before dispatch, monotonic timestamps, trailing post-completion sample,
non-zero exit above the 50 ms budget; sanity anchors FRENCH 0.899 /
ENGLISH 0.281 reproduced exactly — the FST models are deterministic):

| phase | max event-loop stall | per-call p50 / p90 / p99 / max |
| --- | --- | --- |
| eager build (warm page cache) | 5.81 ms | — |
| eager warm n=450 | 15.39 ms | 1.54 / 1.79 / 3.00 / 14.08 ms |
| lazy build | 5.63 ms | — |
| lazy genuinely-cold first encounters (9) | 16.54 ms | 2.96 / 3.83 / 14.33 / 14.33 ms |
| lazy warm n=450 | 7.39 ms | 1.52 / 1.77 / 2.85 / 3.91 ms |

Known measurement artifact: the FIRST run after a fresh install (cold page
cache) showed the eager preload stalling the loop 51.75 ms — preloading 75
models in one GIL-held span. That path is not the deployed design (lazy
load is); re-running after the cache warms restores ~5.8 ms. Do not
conclude a host failure from a single cold-cache run — re-run first.

**Decision: lazy load, single-worker thread bridge.** Lazy loading measured
a 15.32 ms worst stall at genuinely-cold first encounters and 18.63 ms
under sustained warm load versus the 50 ms budget; eager preloading buys
nothing (the one-time build is equally fast either way). The measurement
demonstrates **bounded observed stalls**, not GIL release — upstream
lingua-rs does not expose an explicit PyO3 `allow_threads`. The regression
gates are the committed heartbeat script above (deployment host) and
`skywatch_plugins/tests/udfs/test_lang_detect.py::TestHeartbeat`
(fresh-interpreter, CI). If a deployment host ever fails the recorded
budget, the escalation — a single-child process bridge with parent-owned
slot release on future completion — is future work, deliberately not part
of the current design.

### Benchmark through the UDF's own scoring path (2026-11-25, dev host, single thread)

217 representative inputs (50 distinct English, 50 French, 25 German, 25
Spanish, 10 Italian, 10 Portuguese, 10 Dutch, 8 Russian, 8 Chinese, 12
URL-heavy, 6 emoji-heavy French, the COP31 title and description, one
640-char text), driven through `udfs.lang_detect._score_text` (the exact
function the worker thread calls), warm models: **p50 1.11 ms / p90
1.43 ms / p99 3.41 ms / max 12.96 ms / mean 1.19 ms ⇒ ~842 passes/sec
single-threaded**; one-time lazy build 0.001–0.01 s in a warm process
(planning recorded 0.10 s including cold-start effects). Expected ≈ the
isolated planning measurement (warm p50 ~1 ms / p99 ~2 ms; cold
first-encounter max ~12–16 ms). All 217 inputs classified to their intended
language code. The in-process LRU memo (4096 entries, raw
`(code, confidence)`) absorbs repeats at zero thread cost.

**Scope limit, stated explicitly (same discipline as the hate benchmark):**
local numbers do NOT demonstrate deployment headroom. The deployment-host
CPU and the observed eligible-event rate per replica are the deciding
inputs — re-run `scripts/smoke_lang_detect_gil_heartbeat.py` on
deployment-class hardware before enabling high-volume rule wiring, and
watch `lang_detect_evaluations{outcome="skipped_overloaded"}` after wiring.

### Refresh procedure (lingua-language-detector)

1. `uv lock --upgrade-package lingua-language-detector` (the uv.lock pin is
   the provenance — there is no staged directory or digest to update).
2. Re-run `uv run scripts/smoke_lang_detect_gil_heartbeat.py` and confirm
   the max stall stays under 50 ms; regenerate the sanity anchors (French
   COP31 string → FRENCH 0.899, emoji+URL noise → ENGLISH 0.281) if the
   version changed.
3. Re-run the benchmark above (or the recorded-value assertions in
   `test_lang_detect.py`) and update this section's numbers.
4. Restart workers — the detector is cached for the process lifetime.
