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
