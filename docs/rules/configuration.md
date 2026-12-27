# Ruleset Configuration

SML files define features, rules, and effects. A ruleset also includes YAML configuration for settings that live outside the SML execution graph, such as declaring valid labels and configuring classifier backends.

Configuration does not create SML variables and cannot replace rule logic. Each configuration section feeds one part of Osprey, such as rule validation or the classifier backends.

## File layout and discovery

A directory-backed ruleset needs at least one configuration source: `config.yaml` at the ruleset root, or lowercase `.yaml` files directly inside a directory named `config`. Osprey scans `config.yaml` at the root and every `config/*.yaml` recursively in the ruleset tree. Keep a single `config/` directory at the root so discovery stays predictable:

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

- **Do not leave any discovered config file empty.** If any discovered config file has empty contents, Osprey treats the whole configuration as empty and skips parsing the remaining files, which can cause validation or publishing to fail. Use `{}` when a ruleset has no settings: `{}` is nonempty YAML text that parses to an empty mapping.
- **Avoid duplicate scalar keys across files.** Each file must parse to a YAML mapping with string top-level keys. Osprey combines the files by deep merge: nested mappings combine and lists concatenate, while defining the same scalar key in more than one file fails loading even when the values match. Keeping each top-level section in its own file prevents merge conflicts.

## Configuration sections

Each top-level YAML key is a configuration section with a registered schema. Osprey validates the merged configuration alongside SML source validation, before it compiles the rules for execution:

- Every unregistered top-level key and every extra field on a section fails validation and blocks activation.
- An omitted registered section receives its schema default (`{}` or `[]`).

Osprey accepts a `ui_config` section for compatibility with rulesets that include one; Osprey does not read the section.

### Labels

The `labels` section declares every label name a ruleset references, along with the entity types it applies to (`valid_for`), its `connotation` (`positive`, `negative`, or `neutral`), and a human-readable `description`.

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

Declaring labels in `config/labels.yaml` lets Osprey reject rules that reference an undeclared label or apply a label to an incompatible entity type, and gives `HasLabel`, `LabelAdd`, `LabelRemove`, and `AtprotoLabel` a shared definition.

### Classifiers

The `classifiers` section defines a backend for each entry that rules invoke via `ClassifierScore(classifier_id=...)`:

- **`local`**: PyTorch/transformers inference (`family: sequence_classification` or `family: pooled_student`) with checkpoints staged under `models/<classifier-id>/` (see [`models/README.md`](https://github.com/skywatch-bsky/osprey-atproto/blob/main/models/README.md)).
- **`http`**, **`systemone`**, **`llm`**: remote HTTP backends (`llm` speaks OpenAI-compatible chat completions). Set `url` (for `http`) or `base_url` (for `llm` and `systemone`) to activate the backend; leaving that field empty (`''`) keeps the entry inert. Supply credentials through `api_key_env`, which names the environment variable Osprey reads when it builds the backend, so credentials never live in ruleset YAML.

A misconfigured classifier does not block the rest of the ruleset: Osprey logs a structurally invalid or unconfigured entry and marks it inert (`ClassifierScore` returns `None`) rather than failing ruleset activation.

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

## List files under `lists/`

YAML files under `lists/` (such as `example_rules/lists/example_domains.yaml`) are not configuration sections. The list-matching UDFs read them directly, so they do not participate in `config/` discovery, schema validation, or deep merging, and they do not affect the ruleset configuration hash. See [List-backed matching](index.md#list-backed-matching).

## Applying updates

Osprey versions configuration alongside SML sources, and any configuration file with content contributes to the ruleset hash. Osprey validates both YAML and SML before it activates a ruleset; if validation fails, the update does not activate and the previously active ruleset stays in service.

In the public Docker Compose stack, Osprey reads the directory at `OSPREY_RULES_PATH` (default `./example_rules/`) at startup and does not watch files for changes. Validate edits locally before restarting with:

```bash
uv run osprey-cli push-rules example_rules --dry-run
```

Deployments configured to accept pushed rulesets can publish updates with `osprey-cli push-rules <rules_path>`.

See [Examples](examples.md) for a complete ruleset combining `config/labels.yaml`, `config/classifiers.yaml`, and SML rules.
