# Ruleset Configuration

SML files define features, rules, and effects. A ruleset also includes YAML configuration for settings that live outside the SML execution graph, such as declaring valid labels and configuring classifier backends.

Configuration does not create SML variables and cannot replace rule logic. Engine validators and worker plugins read each registered section for their own purposes.

## File layout and discovery

A directory-backed ruleset needs at least one configuration source: `config.yaml` at the ruleset root or a lowercase `.yaml` file directly inside a directory named `config`. The loader (`osprey_worker/src/osprey/engine/ast/sources.py`) scans `config.yaml` at the root and every `config/*.yaml` recursively in the ruleset tree. Keep a single `config/` directory at the root so discovery stays predictable:

```text
example_rules/
├── main.sml
├── config/
│   ├── classifiers.yaml
│   └── labels.yaml
├── lists/
├── models/
└── rules/
```

Discovery sorts matching file paths before parsing and follows two strict rules:

- **Do not leave any discovered config file empty.** If any discovered config file has empty contents, `SourcesConfig` immediately initializes as an empty mapping and skips parsing the remaining files, which can cause validation or publishing to fail. Use `{}` when a ruleset has no settings: `{}` is nonempty YAML text that parses to an empty mapping.
- **Avoid duplicate scalar keys across files.** Each file must parse to a YAML mapping with string top-level keys. The loader combines files with `deepmerge.merge_or_raise.merge`: nested mappings combine and lists concatenate, while defining the same scalar key in more than one file fails loading even when the values match. Keeping each top-level section in its own file prevents merge conflicts.

## Configuration sections

Each top-level YAML key is a configuration section with a registered schema. `ConfigRegistry` (`osprey_worker/src/osprey/engine/config/config_registry.py`) validates the merged configuration alongside SML source validation and before execution graph compilation:

- Every unregistered top-level key and every extra field on a section model fails validation and blocks activation.
- An omitted registered section receives its schema default (`{}` or `[]`).

The worker registers `ui_config` (`osprey_worker/src/osprey/worker/lib/sources_config/subkeys/ui_config.py`) for engine compatibility, so rulesets that include a `ui_config` section still validate, but this fork has no consumer for it.

### Labels

The `labels` section (`osprey_worker/src/osprey/engine/stdlib/configs/labels_config.py`) declares every label name a ruleset references, along with the entity types it applies to (`valid_for`), its `connotation` (`positive`, `negative`, or `neutral`), and a human-readable `description`.

Here is an excerpt from `example_rules/config/labels.yaml`:

```yaml
# example_rules/config/labels.yaml (lines 1-9)
labels:
  example-bulk-following:
    valid_for: [UserId]
    connotation: negative
    description: Example label emitted by the follow velocity rule when an account follows 5 accounts in 5 minutes.
  example-french:
    valid_for: [AtUri]
    connotation: neutral
    description: Example label emitted by the language-detection rule on unambiguous French posts (detection is active by default).
```

Declaring labels in `config/labels.yaml` lets the engine reject rules that reference an undeclared label or apply a label to an incompatible entity type, and gives `HasLabel`, `LabelAdd`, `LabelRemove`, and `AtprotoLabel` a shared definition.

### Classifiers

The `classifiers` section is registered by SkyWatch's async plugin (`skywatch_plugins/src/register_async_plugins.py`) and parsed per entry by `skywatch_plugins/src/udfs/classifiers/config.py`. Each entry under `classifiers:` defines a backend that rules invoke via `ClassifierScore(classifier_id=...)`:

- **`local`** — PyTorch/transformers inference (`family: sequence_classification` or `family: pooled_student`) with checkpoints staged under `models/<classifier-id>/` (see [`models/README.md`](https://github.com/skywatch-bsky/osprey-atproto/blob/main/models/README.md)).
- **`http`**, **`systemone`**, **`llm`** — remote HTTP backends (`llm` speaks OpenAI-compatible chat completions). Set `url` (for `http`) or `base_url` (for `llm` and `systemone`) to activate them; leaving that field empty (`''`) keeps the entry inert. Supply credentials through `api_key_env`, which names the environment variable the worker reads at backend construction so secrets never live in ruleset YAML.

To keep a single misconfigured classifier from blocking the entire ruleset, the engine-facing `classifiers` schema accepts arbitrary entry mappings and leaves validation to the classifier registry: a structurally invalid or unconfigured entry is logged and marked inert (returning `None` from `ClassifierScore`) rather than failing ruleset activation.

Here are two entries from `example_rules/config/classifiers.yaml` (one local, one remote LLM):

```yaml
# example_rules/config/classifiers.yaml (lines 1, 11-20, 52-63)
classifiers:
  example-hate:
    backend: local
    family: sequence_classification
    model_dir: /osprey/models/example-hate
    sha256: 96624a468e48566db8921a56d08126426da606f0c8c78cfb8ec9e407c7bd5ffa
    primary_label: hate
    torch_threads: 2
    score_timeout: 30
    max_in_flight: 2

  example-shield-intolerance:
    backend: llm
    base_url: ''
    api_key_env: OSPREY_LLM_API_KEY
    model: mistralai/Shieldstral-1.0-3B
    scoring: exact
    read_timeout: 10
    connect_timeout: 2
    instruct: 'You are a safety moderator reviewing social media posts. Apply a strict tolerance threshold.'
    kinds:
      intolerance:
        query: 'Is this promoting hate or discrimination against a protected group, or using discriminatory language to describe a protected group?'
```

For the full schema, tuning knobs, and failure modes of each backend, see [`skywatch_plugins/docs/classifiers.md`](https://github.com/skywatch-bsky/osprey-atproto/blob/main/skywatch_plugins/docs/classifiers.md).

## Contrast: `lists/*.yaml` files

YAML files under `lists/` (such as `example_rules/lists/example_domains.yaml`) are **not** registered ruleset configuration sections. They are read directly by SkyWatch's list-matching UDFs (`ListCache` in `skywatch_plugins/src/udfs/list.py`), so they do not participate in `config/` discovery, schema validation, deep-merging, or the ruleset configuration hash. See [Writing Rules § List-backed matching](index.md#list-backed-matching).

## Applying updates

Configuration is versioned alongside SML sources and contributes to the ruleset hash whenever any configuration file has content. `AsyncOspreyEngine` (`osprey_worker/src/osprey/async_worker/engine.py`) validates both YAML and SML before compiling the execution graph; if validation or compilation fails, the update does not activate and any previously active graph remains in service.

In the public Docker Compose stack, the worker reads the directory at `OSPREY_RULES_PATH` (default `./example_rules/`) at startup and does not watch files for changes. Validate edits locally before restarting with:

```bash
uv run osprey-cli push-rules example_rules --dry-run
```

Deployments configured to accept pushed rulesets can publish updates with `osprey-cli push-rules <rules_path>`.

See [Examples](examples.md) for a complete ruleset combining `config/labels.yaml`, `config/classifiers.yaml`, and SML rules.
