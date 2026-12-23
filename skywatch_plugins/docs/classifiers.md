# Classifiers: the `ClassifierScore` UDF

`ClassifierScore` scores text with any classifier that the ruleset declares in
`config/classifiers.yaml`. One UDF replaces the six purpose-built scorers it
succeeded: hate speech, spam title, PII, sentiment, toxicity, and the Shield
LLM scorer. Language detection (`SkywatchDetectLanguage`) is separate and
unchanged.

A rule names a classifier by id. The ruleset config decides everything else:
which backend runs it, where its model or endpoint lives, which score kinds it
answers, and which environment variable NAME carries its credential. You can
register any number of classifiers without code changes.

```sml
ExampleHateScore: Optional[float] = ClassifierScore(
  classifier_id='example-hate',
  text=PostTextCleaned,
  when_all=[IsCreate, PostText != ''],
)
```

The return value is `Optional[float]`, a score in 0.0–1.0. `None` means "no
score": the classifier skipped, failed, or is not active. Rules treat `None`
as "no evidence" (see [Writing rules](#writing-rules)).

## Where the config lives

The worker reads `config/classifiers.yaml` under the ruleset path
(`OSPREY_RULES_PATH`, default `example_rules/`). The file loads once per
process, on first use, under a lock. An absent file, an unparseable document,
or a document with no `classifiers` mapping yields an empty registry and a
one-time log line. The worker never crashes on classifier config.

- A structurally invalid entry is rejected at load with a one-time ERROR log
  (the classifier id and the reason). The entry stays inert. Identity,
  security, and label-semantic fields are never silently defaulted.
- Tuning values (`torch_threads`, `score_timeout`, `max_in_flight`,
  `truncation_max_length`, `timeout`, `read_timeout`/`connect_timeout`,
  `scoring`) degrade field by field at backend construction: one malformed
  value draws a warning and falls back to its default, and the rest of the
  entry stays valid.
- A backend whose construction fails despite those checks is marked inert for
  the process. Dispatches for it report `construction_failed`, an
  evaluation-only outcome that never counts as an inference attempt.
- Unknown keys inside an entry are ignored (forward compatibility).
- YAML anchors (`&x` / `*x`) are the documented way to share one endpoint
  block across several classifier entries.

The public exemplar of every backend is `example_rules/config/classifiers.yaml`.
Every entry in it ships inert (see [Inert by default](#inert-by-default)).

## The config schema

Four backends exist:

| backend | runs | generalizes |
| --- | --- | --- |
| `local` | an in-process torch checkpoint (two families) | the hate and spam-title scorers |
| `http` | a JSON scorer service, one `POST {"text": ...}` per text | the PII, sentiment, and toxicity scorers |
| `systemone` | a System One decision model (Jev cloud or self-hosted) | new capability |
| `llm` | an OpenAI-compatible chat-completions endpoint, P(yes) from label-token logprobs | the Shield scorer |

### `local`, family `sequence_classification`

An operator-staged Hugging Face sequence-classification checkpoint. Score
kinds derive from the checkpoint's `id2label` mapping at load time.

```yaml
classifiers:
  example-hate:
    backend: local
    family: sequence_classification
    model_dir: /osprey/models/example-hate     # checkpoint directory
    sha256: <digest of the staged weight file> # model.safetensors or pytorch_model.bin
    primary_label: hate                        # default score kind; must appear in id2label
    torch_threads: 2                           # default 4, clamped to the CPU count; process-global at load
    score_timeout: 30                          # default 30 s, must stay below 60
    max_in_flight: 2                           # default 2 (one running + one queued)
    truncation_max_length: 128                 # default 128 tokens
```

`primary_label` is validated against `id2label` when the model loads. A label
that is not in the checkpoint fails the load, and the classifier stays inert
(`model_load_failed`). The checkpoint must contain exactly one weight file,
and the `sha256` must match it: a mismatch fails the load (see
[Fail-open](#fail-open)). `id2label` is authoritative for the kind names. A
rule selects a non-primary kind with `score_kind='<label name>'`.

### `local`, family `pooled_student`

An encoder plus student head plus temperature calibration (the spam-title
checkpoint shape). One implicit kind, `score`, so rules need no `score_kind`.

```yaml
classifiers:
  example-spam-title:
    backend: local
    family: pooled_student
    checkpoint_dir: /osprey/models/example-spam-title/student  # best.pt, calibration.json, manifest.json
    encoder_dir: /osprey/models/example-spam-title/encoder     # HF encoder files
    sha256: <digest of student best.pt>
    torch_threads: 4
```

### `http`

A raw JSON scorer service. One `POST {"text": ...}` per text. Every declared
kind is answered from named float fields of the same response. Every field is
validated as a finite number in [0.0, 1.0].

```yaml
classifiers:
  example-pii:
    backend: http
    url: ''                                    # empty keeps it inert; set it to activate
    api_key_env: OSPREY_CLASSIFIER_PII_API_KEY # env var NAME; the key never lives here
    timeout: 10                                # default 10 s, must stay below 60
    primary: asking                            # defaults to the first declared kind
    kinds:
      asking: asking_pii                       # kind → JSON response field name
      giving: giving_pii
      off_platform: off_platform
```

Sibling `score_kind` invocations of one text share a single request (see
[Memo and single-flight](#memo-and-single-flight)).

### `systemone`

A System One decision model. One `POST {base_url}/v1/systemone` request
carries every configured kind as Noul questions, and the response carries
every answer (`answers.<kind>.noul` = P(yes)). CoPE-B-S1 answers up to 26
typed questions per pass, so an entry accepts at most 26 kinds. The Jev cloud
runs the questions in parallel.

```yaml
classifiers:
  example-jev-intolerance:
    backend: systemone
    base_url: ''                   # server ROOT; empty keeps it inert
    api_key_env: OSPREY_TYPESAFE_API_KEY
    model: jev-latest
    timeout: 10
    state_field: content           # sends state = {content: text}; omit to send the raw string
    kinds:
      intolerance:
        instructions: 'Does this post promote hate or discrimination against a protected group?'
```

`base_url` is the server root, not the full endpoint: the Jev cloud
(`https://api.typesafe.ai`) or a self-hosted System One-spec server root (for
example an SGLang container serving `zentropi-ai/cope-b-s1`). See
[System One models](#system-one-models).

### `llm`

An OpenAI-compatible chat-completions endpoint. The model answers each kind
as a separate yes/no question, and the score is P(yes) derived from
label-token logprobs (see [LLM scoring modes](#llm-scoring-modes)).

```yaml
classifiers:
  example-shield-intolerance:
    backend: llm
    base_url: ''                   # e.g. http://vllm-host:8000/v1; empty keeps it inert
    api_key_env: OSPREY_LLM_API_KEY
    model: mistralai/Shieldstral-1.0-3B
    scoring: exact                 # 'exact' (default) or 'topk'; unknown values fall back to exact
    read_timeout: 10               # default 10 s, the total budget per POST, must stay below 60
    connect_timeout: 2             # default 2 s, clamped to read_timeout
    instruct: 'You are a safety moderator reviewing social media posts. Apply a strict tolerance threshold.'
    kinds:
      intolerance:
        query: 'Is this promoting hate or discrimination against a protected group?'
```

`instruct` is the evaluation context (the system-side instruction) and each
kind's `query` is one policy question. The post text rides as the document.
Every kind is its own request: sibling kinds deliberately do not share one.

## Kinds and the primary kind

A kind is one named score column of a classifier. A rule calls with
`score_kind=None` (unset) or `score_kind='<kind>'`. The unset case resolves
to the primary kind:

- `sequence_classification`: kinds come from the checkpoint `id2label` at
  load. The primary kind is `primary_label`.
- `pooled_student`: one implicit kind, `score`.
- `http`, `systemone`, `llm`: kinds are declared in config. `primary`
  defaults to the first declared kind when absent, and a `primary` that is
  not among the declared kinds rejects the entry at load.

The `kind` label on `osprey_classifier_score` only ever carries validated
configured kinds, so its cardinality stays bounded by your config.

## Contracts

### Inert by default

An inert classifier does nothing: no requests, no DNS, no sockets, no model
loads. Every shipped example entry is inert, so a clean public boot performs
zero classifier I/O. This is executable contract
(`skywatch_plugins/tests/udfs/classifiers/test_default_config_inert.py`).

Activation, per backend:

- `local`: stage the checkpoint under the configured path. A lightweight
  file-presence guard runs before any admission, loader work, or torch
  import. With artifacts absent it returns `skipped_unconfigured`. As soon as
  the artifacts exist, the classifier activates. No config edit, no code
  change. The usual worker restart applies when the container needs to see
  the bind mount.
- `http`, `systemone`, `llm`: fill in `url` / `base_url` (and point
  `api_key_env` at a real credential, see [Credentials](#credentials)). An
  empty or absent `url`/`base_url` is the inert state — empty is not a
  misconfiguration.

An unknown `classifier_id` in a rule also stays inert:
`skipped_unknown_classifier`, with a once-per-id warning.

### Fail-open

Every skip, misconfiguration, unstaged model, overload, timeout, breaker
trip, transport failure, or inference error returns `None`. No exception
escapes the UDF except caller cancellation, and no fabricated 0.0 / 0.5 / 1.0
is ever returned in place of a real score. Log lines carry classifier ids,
outcome labels, and exception types — never post text, endpoint URLs, or
credential values.

Guard order in the UDF (the first firing wins, each cheaper than the next):

1. unknown `classifier_id` → `skipped_unknown_classifier`
2. empty text → `skipped_empty_text`
3. a false `when_all` value → `skipped_when_all_false`
4. unknown `score_kind` → `skipped_invalid_kind` (enforced by the backend
   against its configured or loaded kinds)

One deliberate change from the legacy scorers: the sentiment and toxicity
UDFs used to raise on non-2xx responses. The `http` backend is uniformly
fail-open instead.

### Local execution

Each `local` classifier owns a single-worker thread bridge (one
`ThreadPoolExecutor`, prefix `classifier-<id>`) so torch inference never
blocks the event loop. Admission is bounded by `max_in_flight`: one slot per
running or queued execution, released in a `finally` block. The bridge drops
a timed-out thread's result instead of publishing it twice. Timeouts cancel
the wait, not the admitted work.

The model loads lazily on the first invocation, under a per-classifier
single-flight guard with a 60-second retry suppression after a failed load.
The load verifies the configured `sha256` against the staged weight file
(mismatch fails the load) and rejects checkpoints with missing keys, because
transformers would silently re-initialize them.

One caveat on `torch_threads`: it maps to `torch.set_num_threads`, and that
setting is process-wide, not per model. Torch keeps one global intra-op
thread pool for the worker process. Local models load lazily, so the last
local classifier to finish loading sets the pool size. Its value then
governs every torch forward pass in the process, whatever the other entries
declare. Keep the same value on every `local` entry unless you deliberately
rely on load order.

### Memo and single-flight

Remote backends memoize scores for 30 seconds per text (256-entry cap,
front eviction). Failures are never memoized. Concurrent invocations share
one in-flight request through a per-key single-flight map:

- `http` and `systemone` answer every kind in one request, so their key is
  `(classifier_id, sha256(text))` and sibling `score_kind` invocations share
  the request.
- `llm` asks each kind its own question, so its key is
  `(classifier_id, kind, sha256(text))`: only same-kind siblings share.

Each invocation reports exactly what it did. Only the invocation whose
request produced a score observes a duration: memo hits and sibling joins
observe none, so the duration histogram counts real requests, never a
replayed latency. A sibling that joins a flight whose owner failed resolves
to `score_unavailable` (evaluation-only) instead of inheriting the owner's
transport label.

### Circuit breaker

Each remote classifier carries a circuit breaker. After 5 breaker-worthy
failures in a row (connection errors, timeouts, 429, 5xx, malformed
responses), it fast-returns `None` (`skipped_breaker_open`) for a 60-second
cooldown instead of issuing real requests, then admits a probe to test
recovery. Redirects are refused. Failures classify as
`connection_error`, `connect_timeout`, `read_timeout`, `http_429`,
`http_5xx`, `http_4xx`, `invalid_json`, or `malformed_response`.

## LLM scoring modes

`scoring` selects how P(yes) is derived from the logprobs:

- `exact` (default): the canonical `yes`/`no` token ids are resolved through
  the server's `/tokenize` endpoint and requested explicitly with
  `logprob_token_ids`. The score is `sigmoid(logprob(yes) - logprob(no))`:
  the exact binary-normalized yes-probability. This needs vLLM-style
  `/tokenize` plus `logprob_token_ids` support. The tokenize URL is derived
  from `base_url` by stripping the `/chat/completions` and/or `/v1` path
  suffixes while preserving any reverse-proxy prefix — do not point it at
  `<base_url>/tokenize` on vLLM.
- `topk`: generic compatibility mode for other OpenAI-compatible servers.
  The score comes from the `top_logprobs` list as
  `sigmoid(lse(yes_variants) - lse(no_variants))`. It is approximate and
  fails open when only one class appears in the top-k.

Resolved label tokens are cached per `(tokenize_url, model)` with a
re-validation TTL. An unknown `scoring` value falls back to `exact` with a
warning.

Coverage: the OpenAI-compatible surface covers OpenAI, vLLM, Groq, Together,
Mistral, OpenRouter, Ollama, LiteLLM proxies, and Gemini's OpenAI-compatible
endpoint. Use `scoring: topk` on servers without vLLM's tokenize behavior.
An Anthropic-native adapter is not built (no logprobs, weaker scoring
semantics).

## System One models

The `systemone` backend speaks the System One primitive: one request carries
typed Noul questions, and each answer is P(yes).

- **Jev** (`model: jev-latest`) is the TypeSafe flagship System One model,
  served at `https://api.typesafe.ai`. Bearer auth via `api_key_env`.
  API costs and rate limits are the operator's concern.
- **CoPE-B-S1** (`zentropi-ai/cope-b-s1`, Apache-2.0) is a System One-spec
  decision model tuned for safety and moderation. Self-host it with the
  SGLang container `zentropiai/cope-s1-sglang`, which exposes
  `/v1/systemone`. Point `base_url` at the server root. It answers up to 26
  questions per request at near-constant cost, and it is text-only.

## Model staging

`local` checkpoints are operator-staged artifacts under `models/<classifier-id>/`
(gitignored):

- `sequence_classification`: the HF checkpoint sits directly in
  `models/<id>/` (`config.json`, tokenizer files, exactly one of
  `model.safetensors` / `pytorch_model.bin`).
- `pooled_student`: `models/<id>/student/` (`best.pt`, `calibration.json`,
  `manifest.json`) plus `models/<id>/encoder/` (HF encoder files).

The layout, the provenance template (source repo, pinned revision, sha256
table, license status, refresh procedure), and the shipped classifier ids
with their pinned digests live in `models/README.md`. Staging the artifacts is
the whole activation step for `local` classifiers. Set the `sha256` in
`config/classifiers.yaml` to the digest of the staged weight file.

## Credentials

`api_key_env` names the environment variable that carries the key. The key
itself never lives in the ruleset, the compose files, or the repo: the
backend resolves the named variable through the worker config at construction
time, and the Authorization header is omitted when the variable is unset.
An empty `api_key_env` value means "no credential".

As an operator, pass the named variable to the workers through your
`docker-compose.override.yaml` environment passthrough.
`docker-compose.override.yaml.example` shows the commented shape. The public
compose stays keyless because every shipped example is inert.

## Metrics

All classifier metrics carry a `classifier` label (your config ids), so one
family serves every backend. `lang_detect_*` metrics are unchanged.

| metric | labels | meaning |
| --- | --- | --- |
| `osprey_classifier_evaluations` | `classifier`, `outcome` | one increment per completed invocation (`score` or the skip/failure reason) |
| `osprey_classifier_inference_outcomes` | `classifier`, `outcome` | attempted inferences that produced a classified failure (transport/HTTP/parse labels, internal timeouts, inference errors). Guard skips, breaker fast-fails, construction failures, and sibling joins are evaluations-only |
| `osprey_classifier_score` | `classifier`, `kind` | histogram of returned scores (same buckets as the legacy hate/shield histograms) |
| `osprey_classifier_inference_duration_seconds` | `classifier` | local CPU forward passes and remote round trips alike (real requests only: memo hits and sibling joins observe none) |
| `osprey_classifier_in_flight` | `classifier` | current concurrency: request-level for `llm`, dispatch-level for `http`/`systemone`, admission-bounded locals are not counted |
| `osprey_classifier_in_flight_high_water` | `classifier` | maximum concurrency observed per classifier |
| `osprey_classifier_model_loaded` | `classifier` | 1 when a local family produced its first score, 0 after a load failure |

Outcome label values include `score`, `skipped_unknown_classifier`,
`skipped_empty_text`, `skipped_when_all_false`, `skipped_invalid_kind`,
`skipped_unconfigured`, `skipped_breaker_open`, `skipped_overloaded`,
`model_load_failed`, `dependency_missing`, `construction_failed`,
`score_unavailable`, `inference_error`,
`inference_timeout`, and the transport/HTTP/parse labels listed under
[Circuit breaker](#circuit-breaker).

Dashboard migration mapping (old family → new family):

| legacy family | replacement |
| --- | --- |
| `hate_score_evaluations` / `spam_title_evaluations` / `pii_score_evaluations` / `shield_evaluations` | `osprey_classifier_evaluations{classifier=...}` |
| `hate_score` / `spam_title_score` / `pii_score` / `shield_score` | `osprey_classifier_score{classifier=..., kind=...}` |
| `hate_score_inference_duration_seconds` / `spam_title_inference_duration_seconds` / `pii_score_inference_duration_seconds` / `shield_inference_duration_seconds` | `osprey_classifier_inference_duration_seconds{classifier=...}` |
| `hate_score_model_loaded` / `spam_title_model_loaded` | `osprey_classifier_model_loaded{classifier=...}` |
| `shield_inference_outcomes` | `osprey_classifier_inference_outcomes{classifier=...}` |
| `shield_inference_in_flight` / `shield_inference_in_flight_high_water` | `osprey_classifier_in_flight{classifier=...}` / `osprey_classifier_in_flight_high_water{classifier=...}` |
| `shield_document_chars` | dropped (no replacement) |

The sentiment and toxicity UDFs had no bespoke metric families. Their scores
now appear under the same families through `http` classifier entries.

## Writing rules

The shipped examples (validated by `tests/test_example_rules.py`) show the
whole pattern: score, unwrap, gate the rule on a real score, label.

```sml-partial
# example_rules/rules/record/post/hate_score_rule.sml
ExampleHateScore: Optional[float] = ClassifierScore(
  classifier_id='example-hate',
  text=PostTextCleaned,
  when_all=[IsCreate, PostText != ''],
)
ExampleHateScoreUnwrapped: float = ResolveOptional(
  optional_value=ExampleHateScore,
  default_value=0.0,
)
HateScoredPostRule = Rule(
  when_all=[
    IsCreate,
    PostText != '',
    ExampleHateScore != None,          # liveness gate: only a real score counts
    ExampleHateScoreUnwrapped > 0.9,
  ],
  description=f'Post by {Handle} scored {ExampleHateScoreUnwrapped} by the example hate-speech classifier',
)
```

Rules to follow:

- Keep the `!= None` liveness conjunct. Without it, an inert or failing
  classifier unwraps to the default (usually 0.0) and the threshold decides
  with no evidence.
- Use `score_kind` for a non-primary kind: for an `http` classifier with
  kinds `positive`/`negative`/`neutral`, one text yields one shared request
  and three independent `ClassifierScore` calls.
- Compose polarity-style combinations (for example `1 - negative`) with
  rule-side arithmetic over per-kind invocations. The memo makes sibling
  invocations share one request.
- The `text` argument takes the text to score. There is no `document`
  argument (the legacy spam-title scorer used `document` — see
  [Migrating](#migrating-from-the-six-scorer-udfs)).

## Migrating from the six scorer UDFs

The six purpose-built UDFs (`SkywatchHateScore`, `SkywatchSpamTitleScore`,
`SkywatchPiiScore`, `AnalyzeSentiment`, `AnalyzeToxicity`, `ShieldEvaluate`)
are removed, with no deprecated aliases. Migrating a ruleset that referenced
them is the operator's responsibility. This mapping is the complete guide.

UDF name → replacement:

| removed UDF | replacement |
| --- | --- |
| `SkywatchHateScore` | `ClassifierScore` over a `local` / `sequence_classification` entry |
| `SkywatchSpamTitleScore` | `ClassifierScore` over a `local` / `pooled_student` entry (argument is `text`, was `document`) |
| `SkywatchPiiScore` | `ClassifierScore` over an `http` entry, `score_kind` per PII kind |
| `AnalyzeSentiment` | `ClassifierScore` over an `http` entry with per-polarity kinds |
| `AnalyzeToxicity` | `ClassifierScore` over an `http` entry with per-toxicity kinds |
| `ShieldEvaluate` | `ClassifierScore` over an `llm` entry (`instruct` and each kind's `query` move into config) |

Environment variables → config fields:

| legacy env var | classifiers.yaml field |
| --- | --- |
| `OSPREY_HATE_LOCAL_MODEL_DIR` | `model_dir` (entry-scoped) |
| `OSPREY_HATE_LOCAL_SHA` | `sha256` |
| `OSPREY_HATE_LOCAL_TORCH_THREADS` | `torch_threads` |
| `OSPREY_HATE_LOCAL_SCORE_TIMEOUT` | `score_timeout` |
| `OSPREY_HATE_POSITIVE_INDEX` | `primary_label` (a label name now, not an index) |
| `OSPREY_SPAM_LOCAL_CHECKPOINT_DIR` | `checkpoint_dir` |
| `OSPREY_SPAM_LOCAL_ENCODER_DIR` | `encoder_dir` |
| `OSPREY_SPAM_LOCAL_SHA` | `sha256` |
| `OSPREY_SPAM_LOCAL_TORCH_THREADS` | `torch_threads` |
| `OSPREY_PII_ENDPOINT` | `url` |
| `OSPREY_PII_API_KEY` | `api_key_env` (name a new env var and move the key to your override environment) |
| `OSPREY_SENTIMENT_ENDPOINT` | `url` of a new `http` entry |
| `OSPREY_TOXICITY_ENDPOINT` | `url` of a new `http` entry |
| `OSPREY_SHIELD_ENDPOINT` | `base_url` |
| `OSPREY_SHIELD_MODEL` | `model` |
| `OSPREY_SHIELD_API_KEY` | `api_key_env` |
| `OSPREY_SHIELD_SCORING` | `scoring` (`exact` / `topk`) |
| `OSPREY_SHIELD_TIMEOUT` | `read_timeout` |
| `OSPREY_SHIELD_CONNECT_TIMEOUT` | `connect_timeout` |

The Shield rule's `instruct` and `query` UDF arguments become the entry's
`instruct` and per-kind `query` config fields.

Behavior changes to plan for:

- Sentiment and toxicity failures now return `None` (fail-open) instead of
  raising on non-2xx responses.
- Their custom extracted features (`*_sentiment_score`, `toxicity_*`) are
  dropped. Per-kind scores remain available through `score_kind`.
- All six legacy metric families are gone (see the mapping above). Update
  dashboards before you deploy.

## Known limits

- **Inert is normal, not an error.** `skipped_unconfigured` and empty
  `url`/`base_url` values are the designed default state. Watch
  `osprey_classifier_evaluations{outcome="skipped_unconfigured"}` to notice a
  classifier that never activated.
- **The 60-second class backstop bounds every backend budget.** Internal
  deadlines and client timeouts must stay strictly below it
  (`score_timeout`, `timeout`, `read_timeout`, and `connect_timeout` all < 60,
  while the UDF class timeout is 60.0). The config validators degrade an
  over-budget value to its default, and the timeout-budget test asserts the
  backstop ordering.
- **`kind` label cardinality follows your config**, and classifier ids are
  operator-written rule text: keep ids stable, because dashboards and the
  once-per-id warnings key on them.
- **System One accepts at most 26 kinds per entry**, and CoPE-B-S1 is
  text-only.
- **LLM `exact` mode needs vLLM-style tokenize support**. Other servers must
  use `scoring: topk` (see [LLM scoring modes](#llm-scoring-modes)).
- **Not a moderation decision by itself.** A score is an input to a rule.
  Keep the policy in the rules, and gate on score liveness.

## Related documents

- `models/README.md` — the `models/<classifier-id>/` layout, the provenance
  template, and the shipped classifier ids with their pinned digests.
- `example_rules/config/classifiers.yaml` — the public exemplar of every
  backend, all entries inert.
- `skywatch_plugins/src/udfs/AGENTS.md` — the UDF-layer contract: guard
  order, outcome publication, executor strategies, timeout budget.
- `../../docs/rules/index.md` — rule authoring. The wiring patterns here compose with
  the effects (`WhenRules`) described there.
- `skywatch_plugins/docs/language-detection.md` — the sibling guide for
  `SkywatchDetectLanguage`, which stays bespoke by design.
