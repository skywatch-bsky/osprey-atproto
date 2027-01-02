# Integrations

You can extend the Osprey asyncio worker without modifying `osprey_worker/`. Plugin packages register custom detection functions, side-effect outputs, and service helpers, and Osprey discovers and loads them at startup.

Use [`skywatch_plugins/`](https://github.com/skywatch-bsky/osprey-atproto/blob/main/skywatch_plugins/README.md) as the working reference package for every hook described below; its registrations live in [`skywatch_plugins/src/register_async_plugins.py`](https://github.com/skywatch-bsky/osprey-atproto/blob/main/skywatch_plugins/src/register_async_plugins.py). To test a plugin from a development checkout, see [Development setup](../DEVELOPMENT.md).

## How Osprey loads plugins

The async worker discovers plugins through [pluggy](https://pluggy.readthedocs.io/) under a single entry-point group, `osprey_async_plugin` ([`osprey_worker/src/osprey/async_worker/adaptor/plugin_manager.py`](https://github.com/skywatch-bsky/osprey-atproto/blob/main/osprey_worker/src/osprey/async_worker/adaptor/plugin_manager.py)). A plugin package declares its registration module in `pyproject.toml`, as [`skywatch_plugins/pyproject.toml`](https://github.com/skywatch-bsky/osprey-atproto/blob/main/skywatch_plugins/pyproject.toml) does:

```toml
[project.entry-points."osprey_async_plugin"]
register_async_plugins = "register_async_plugins"
```

Hook functions inside that module carry the `@hookimpl_osprey_async` decorator (`from osprey.async_worker.adaptor.plugin_manager import hookimpl_osprey_async`). The async hook specification ([`osprey_worker/src/osprey/async_worker/adaptor/hookspecs.py`](https://github.com/skywatch-bsky/osprey-atproto/blob/main/osprey_worker/src/osprey/async_worker/adaptor/hookspecs.py)) defines five hooks:

| Hook | Purpose |
| --- | --- |
| `register_udfs()` | Return UDF classes (`UDFBase` or `AsyncUDFBase`) callable from SML rules. |
| `register_async_output_sinks(config)` | Return `AsyncBaseOutputSink` instances that process every `ExecutionResult`. |
| `register_udf_helpers(config)` | Return `(udf_class, helper)` bindings for UDFs that depend on config-backed services. |
| `register_ast_validators()` | Return custom `BaseValidator` classes run during rule validation. |
| `register_action_proto_deserializer()` | Return an `ActionProtoDeserializer` for protobuf action payloads. |

The async plugin surface has no custom input-stream hook and no separate execution-result-store hook. Kafka is the deployed input transport, and execution-result persistence runs through async output sinks.

## Writing UDFs

A user-defined function (UDF) exposes reusable Python logic as a named function in SML rules. For how rules call UDFs, see [Rule Development](../rules/index.md).

### Anatomy of a pure UDF

A synchronous, pure-computation UDF needs two classes:

1. An arguments class subclassing `ArgumentsBase` with type annotations (and optional attribute docstrings for stub generation).
2. A UDF class subclassing `UDFBase[Arguments, ReturnType]` implementing `execute(self, execution_context, arguments)`.

For example, `StringContains` in [`skywatch_plugins/src/udfs/string.py`](https://github.com/skywatch-bsky/osprey-atproto/blob/main/skywatch_plugins/src/udfs/string.py):

```python
import re

from osprey.engine.executor.execution_context import ExecutionContext
from osprey.engine.udf.arguments import ArgumentsBase
from osprey.engine.udf.base import UDFBase


class StringContainsArguments(ArgumentsBase):
    s: str
    phrase: str
    case_sensitive: bool = False
    substrings: bool = False


class StringContains(UDFBase[StringContainsArguments, bool]):
    def execute(self, execution_context: ExecutionContext, arguments: StringContainsArguments) -> bool:
        escaped = re.escape(arguments.phrase)

        if arguments.substrings:
            pattern = rf'{escaped}'
        else:
            pattern = rf'\b{escaped}\b'

        flags = 0 if arguments.case_sensitive else re.IGNORECASE
        regex = re.compile(pattern, flags)

        return bool(regex.search(arguments.s))
```

Once registered, rules call it as:

```python
StringContains(s=PostText, phrase='spam')
```

Pure-computation `UDFBase` subclasses run in the async worker without changes.

### Async UDFs (I/O)

UDFs that perform network, DNS, Redis, or database I/O must subclass `AsyncUDFBase[Arguments, ReturnType]` from `osprey.async_worker.adaptor.interfaces` and implement `async def async_execute(...)`. For batched I/O, subclass `AsyncBatchableUDFBase` and implement both `async def async_execute(...)` and `async def async_execute_batch(...)`. See `MXLookup` in `osprey_worker/src/osprey/async_worker/stdlib_udfs/async_mx_lookup.py` and `ResolveShortenedUrls` in `skywatch_plugins/src/udfs/resolve_urls.py` for working examples.

Native async UDFs enforce an execution timeout (`asyncio.timeout(type(udf).timeout)`):

- The built-in default is **2.0 seconds** (`DEFAULT_ASYNC_UDF_TIMEOUT`).
- Set `OSPREY_ASYNC_UDF_DEFAULT_TIMEOUT` to change the process-wide default.
- Set a numeric `timeout` class attribute, in seconds, on a UDF subclass to override the process default for that UDF (for example, `MXLookup` sets `31.0` and `ClassifierScore` sets `60.0`).
- Timeout values must be finite numbers greater than zero: Osprey rejects booleans, zero, negative values, `NaN`, and infinity at startup.
- `async_execute()` must never suppress `asyncio.CancelledError`: catch it only for cleanup, then re-raise it.

### Registering UDFs

Return your UDF classes from `register_udfs`:

```python
from osprey.async_worker.adaptor.plugin_manager import hookimpl_osprey_async


@hookimpl_osprey_async
def register_udfs():
    return [StringContains]
```

Plugin UDFs shadow standard-library UDFs that share the same class name. `UDFBase.category` defaults to `None` and is optional; registration does not require a category.

## Effect UDFs

Rules trigger downstream moderation actions by emitting **effects** inside `WhenRules(..., then=[...])`. An effect UDF returns a subclass of `EffectBase` (typically `EffectToCustomExtractedFeatureBase`, which also serializes the effect into the execution result's extracted features).

In `skywatch_plugins/`, `AtprotoLabel` ([`skywatch_plugins/src/udfs/atproto/label.py`](https://github.com/skywatch-bsky/osprey-atproto/blob/main/skywatch_plugins/src/udfs/atproto/label.py)) synthesizes an `AtprotoLabelEffect`:

```python
class AtprotoLabelArguments(ArgumentsBase):
    entity: str
    cid: Optional[str] = ''
    label: str
    comment: str
    expiration_in_hours: Optional[int]
    neg: Optional[bool] = False
    apply_if: Optional[RuleT] = None


class AtprotoLabel(UDFBase[AtprotoLabelArguments, AtprotoLabelEffect]):
    def execute(
        self, execution_context: ExecutionContext, arguments: AtprotoLabelArguments
    ) -> AtprotoLabelEffect:
        return synthesize_effect(arguments)
```

`synthesize_effect` records `dependent_rule=arguments.apply_if` and sets `suppressed=True` when the SML source supplies `apply_if` but the referenced rule errored, so the engine resolves the argument to `None`. The UDF only declares intent; `AsyncOzoneLabelSink` enforces `suppressed` and `dependent_rule` fail-closed after rule evaluation. Sibling effect UDFs in `skywatch_plugins/src/udfs/atproto/` follow the same pattern: `AtprotoList` (`list.py`) and `AtprotoTag` (`tag.py`).

## Async output sinks

An async output sink receives every `ExecutionResult` after rule evaluation. Subclass `AsyncBaseOutputSink` (`osprey.async_worker.adaptor.interfaces`), implement `will_do_work` and `async def push`, and override `async def stop` when the sink holds resources to release (the base implementation is a no-op):

<!-- fmt: off -->

```python
from osprey.async_worker.adaptor.interfaces import AsyncBaseOutputSink
from osprey.async_worker.adaptor.plugin_manager import hookimpl_osprey_async
from osprey.engine.executor.execution_context import ExecutionResult


class CustomAsyncOutputSink(AsyncBaseOutputSink):
    timeout = 30.0

    def will_do_work(self, result: ExecutionResult) -> bool:
        return bool(result.verdicts)

    async def push(self, result: ExecutionResult) -> None:
        ...

    async def stop(self) -> None:
        ...


@hookimpl_osprey_async
def register_async_output_sinks(config):
    return [CustomAsyncOutputSink()]
```

<!-- fmt: on -->

`AsyncBaseOutputSink.timeout` defaults to `2.0` seconds; override it when network I/O needs a larger budget.

[`skywatch_plugins/src/register_async_plugins.py`](https://github.com/skywatch-bsky/osprey-atproto/blob/main/skywatch_plugins/src/register_async_plugins.py) registers three sinks:

- **`AsyncClickhouseExecutionResultsSink` (always registered):** Batches execution results into ClickHouse (`osprey_execution_results`, `timeout = 30.0`). This is the shipped execution-result store.
- **`KafkaOutputToThreadSink` (conditional):** Wraps `KafkaOutputSink` and runs only when `OSPREY_KAFKA_OUTPUT_SINK` is true (`docker-compose.yaml.example` enables it; `timeout = 10.0`).
- **`AsyncOzoneLabelSink` (always registered):** Applies `AtprotoLabel`, `AtprotoList`, and `AtprotoTag` effects to Ozone (`timeout = 30.0`).

To forward execution results into an external review queue, webhook, or datastore, register an additional `AsyncBaseOutputSink` from `register_async_output_sinks`.

## Labels service and UDF helpers

UDFs that need a config-backed external service bind their helper through `register_udf_helpers(config)` instead of constructing clients inside the UDF class. Return `(udf_class, helper)` pairs; the plugin manager attaches each helper before rules execute.

In [`skywatch_plugins/src/register_async_plugins.py`](https://github.com/skywatch-bsky/osprey-atproto/blob/main/skywatch_plugins/src/register_async_plugins.py), `register_udf_helpers` builds `AsyncLocalDbLabelsService` (an `AsyncExternalService` backed by PostgreSQL and a shared Redis read cache with generation-guarded fills and post-commit invalidation) and binds it to `osprey.async_worker.stdlib_udfs.async_has_label.HasLabel`:

```python
@hookimpl_osprey_async
def register_udf_helpers(config):
    labels_service = AsyncLocalDbLabelsService(config=config)
    try:
        labels_service.initialize_from_config(config)
    except Exception as exc:
        logger.warning(
            f'AsyncLocalDbLabelsService: engine not initialized ({exc}); label reads will fail open'
        )
    AsyncLocalDbLabelsService.set_async_instance(labels_service)
    from osprey.async_worker.stdlib_udfs.async_has_label import HasLabel as AsyncHasLabel

    return [(AsyncHasLabel, labels_service)]
```

Ozone API transport and session helpers (`AsyncOzoneClient`, `AsyncOzoneSession`) also live under `skywatch_plugins/src/services/`. For label read-trust semantics (`LABEL_VALUE_SOURCE_DIDS` and `OSPREY_BLUESKY_LABELER_DID`), see [Rule Development](../rules/index.md); for Redis cache guarantees and failure modes, see [Async Runtime](async-runtime.md).

## Classifiers and language detection

Osprey ships two built-in ML/NLP integration paths, so a new model does not require a new UDF:

- **`ClassifierScore`:** A generic async scorer configured per ruleset in `config/classifiers.yaml` (top-level `classifiers:` key), supporting `local` (PyTorch/transformers checkpoints staged under `models/<classifier-id>/`, see [`models/README.md`](https://github.com/skywatch-bsky/osprey-atproto/blob/main/models/README.md)), `http`, `systemone`, and `llm` (OpenAI-compatible chat completions) backends. See [`skywatch_plugins/docs/classifiers.md`](https://github.com/skywatch-bsky/osprey-atproto/blob/main/skywatch_plugins/docs/classifiers.md) for backend configuration, fail-open behavior, and metrics.
- **`SkywatchDetectLanguage`:** In-process language detection backed by `lingua-language-detector` (models ship inside the wheel). See [`skywatch_plugins/docs/language-detection.md`](https://github.com/skywatch-bsky/osprey-atproto/blob/main/skywatch_plugins/docs/language-detection.md) for configuration and rule gating.

`ClassifierScore` caches one lazily-built backend instance per `classifier_id` across the worker process ([`skywatch_plugins/src/udfs/classifiers/backends/__init__.py`](https://github.com/skywatch-bsky/osprey-atproto/blob/main/skywatch_plugins/src/udfs/classifiers/backends/__init__.py)). The engine constructs one UDF instance **per call site** at rule compilation time. If you write a custom ML UDF that loads weights inside `__init__`, share the weights through a module-level cache or call the UDF from a single rule, so the process does not load duplicate copies of the model.

## Hash and list lookups

- **Hashing:** The engine standard library provides `HashMd5`, `HashSha1`, `HashSha256`, and `HashSha512` without plugin registration. Compose them with SML's `in` operator for small inline sets, or with `HasLabel` for entity-level state maintained by external processes.
- **List lookups:** [`skywatch_plugins/src/udfs/list.py`](https://github.com/skywatch-bsky/osprey-atproto/blob/main/skywatch_plugins/src/udfs/list.py) provides file-backed matching (`ListContains`, `ListContainsCount`, `RegexListContains`, and `CensorizedListContains` over ruleset YAML files under `lists/<name>.yaml`), whole-label hostname matching (`ListContainsHost`), inline list matching (`SimpleListContains`), and list combining (`ConcatStringLists`); see [Rule Development](../rules/index.md) and [Ruleset Configuration](../rules/configuration.md).
- **Large external datasets:** For very large or frequently changing lookup tables that do not fit in ruleset YAML files, write a custom `AsyncUDFBase` that queries your store directly.

## Packaging your plugin

Package your plugin with a `pyproject.toml` that targets Python 3.14+ and declares the `osprey_async_plugin` entry point:

```toml
[project]
name = "my-osprey-plugins"
version = "0.1.0"
requires-python = ">=3.14"
dependencies = ["pluggy==1.5.0"]

[tool.setuptools]
package-dir = {"" = "src"}

[tool.setuptools.packages.find]
where = ["src"]

[project.entry-points."osprey_async_plugin"]
register_async_plugins = "register_async_plugins"
```

Install the package into the same Python environment as `osprey_worker` (for example, as a uv workspace member or wheel). Running `osprey-async-cli run --with-plugins` discovers and loads it at startup.
