"""Async-worker plugin glue for the skywatch plugin set.

Registers SkyWatch UDFs, async output sinks, and the async labels service
through the `osprey_async_plugin` entry-point group. Imports only clean
chains: UDF and sink classes directly.

Native async ports landed in #45; the stdlib Kafka output sink still runs
through the #44 ToThreadOutputSink bridge (its native port is a recorded
follow-up).
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from typing import TYPE_CHECKING, Any, Dict, Sequence, Type

from osprey.async_worker.adaptor.interfaces import AsyncBaseOutputSink
from osprey.async_worker.adaptor.plugin_manager import hookimpl_osprey_async
from osprey.engine.executor.execution_context import ExecutionResult
from osprey.engine.udf.base import UDFBase
from osprey.worker.lib.config import Config
from osprey.worker.lib.instruments import metrics
from osprey.worker.lib.sources_config import register_config_subkey
from output_sinks.async_clickhouse_execution_results_sink import AsyncClickhouseExecutionResultsSink
from output_sinks.async_ozone_label_sink import AsyncOzoneLabelSink
from pydantic import BaseModel as _ClassifierConfigBase
from services.async_local_db_labels_service import AsyncLocalDbLabelsService
from shared.metrics import prom_metrics

if TYPE_CHECKING:
    # Type-only: the runtime module pulls the legacy patched stack through
    # its import chain, which must stay off the async module's closure (the
    # closure audit is the gate).
    from osprey.worker.sinks.sink.output_sink import BaseOutputSink
from shared.cache import async_cache_client
from udfs.atproto.diduri import DidFromUri
from udfs.atproto.facets import LinksFromFacets, MentionsFromFacets, TagsFromFacets
from udfs.atproto.label import AtprotoLabel
from udfs.atproto.list import AtprotoList
from udfs.atproto.tag import AtprotoTag
from udfs.atproto.tid import TidCreatedAtDriftSeconds, TidTimestampSeconds
from udfs.cache import (
    CacheGetFloat,
    CacheGetInt,
    CacheGetStr,
    CacheSetFloat,
    CacheSetInt,
    CacheSetStr,
    GetWindowCount,
    IncrementWindow,
)
from udfs.censorize import CheckCensorized, CleanString
from udfs.classifier_score import ClassifierScore
from udfs.domain import RootDomain
from udfs.lang_detect import SkywatchDetectLanguage
from udfs.list import (
    CensorizedListContains,
    ConcatStringLists,
    ListContains,
    ListContainsCount,
    RegexListContains,
    SimpleListContains,
)
from udfs.query_udfs.regex import Regex
from udfs.resolve_host_ips import ResolveHostIps
from udfs.resolve_urls import ResolveShortenedUrls
from udfs.standard.verify import VerifyDocumentPublication, VerifyStandardPublication
from udfs.string import (
    ExtractDomains,
    ExtractEmoji,
    ExtractListDomains,
    ExtractUrls,
    ForceString,
    StringContains,
    SubstrCount,
)
from udfs.tokenize import Tokenize

# --- Ruleset config surface -------------------------------------------------
#
# The engine validates every ruleset ``config/*.yaml`` against registered
# config subkeys, so ``config/classifiers.yaml`` (the ClassifierScore
# registry that ``udfs.classifiers.registry`` reads directly) needs the
# top-level key admitted here, on the plugin side. This model is a
# DELIBERATE passthrough: the classifier framework owns the schema
# (``udfs/classifiers/config.py`` — two-tier validation, entries degrade to
# inert at load with one-time logs, the worker never crashes on classifier
# config), so duplicating field-level validation here would only drift.
# Registering at import time is what makes ``osprey-cli push-rules
# --dry-run`` and the worker agree: both bootstrap this plugin module before
# they fetch the config registry (osprey.worker.lib.sources_config).


@register_config_subkey('classifiers')
class ClassifiersSourcesConfig(_ClassifierConfigBase):
    """Permissive engine-side shape of ``config/classifiers.yaml``.

    The engine hands the subkey's CONTENT (the classifier-id → entry
    mapping) to ``parse_obj``, so this is a pydantic custom-root model:
    every entry passes through verbatim for the classifier framework's own
    parser (``udfs/classifiers/config.py``) to judge at load time.

    Entry values are deliberately ``Any``: the classifier parser is the
    two-tier policy's judge — a scalar, null, or list entry it rejects
    becomes a single inert classifier with a one-time log while the rest of
    the file loads. Typing the values stricter here would let the ENGINE
    reject the whole config first, turning one malformed entry into a
    ruleset-wide boot/push failure.
    """

    __root__: Dict[str, Any]


# Sync sink default is 5s; the async runtime defaults to 2s. The native sinks
# pin explicit budgets (matching their sync counterparts); Kafka keeps the
# #44 to_thread bridge because kafka-python's producer is blocking-sync with
# no async client available — it leaves with the legacy stack in #46.
_KAFKA_OUTPUT_TIMEOUT_SECONDS = 10.0

logger = logging.getLogger(__name__)

_metrics_started = False
_liveliness_thread: threading.Thread | None = None


class ToThreadOutputSink(AsyncBaseOutputSink):
    """Run a sync BaseOutputSink's methods on executor threads.

    Transitional bridge, now used only by the Kafka output sink whose producer
    client is blocking-sync; the ClickHouse and Ozone sinks have native async
    ports (AsyncClickhouseExecutionResultsSink / AsyncOzoneLabelSink).
    """

    def __init__(self, inner: BaseOutputSink) -> None:
        self._inner = inner

    def will_do_work(self, result: ExecutionResult) -> bool:
        return self._inner.will_do_work(result)

    async def push(self, result: ExecutionResult) -> None:
        await asyncio.to_thread(self._inner.push, result)

    async def stop(self) -> None:
        await asyncio.to_thread(self._inner.stop)


class KafkaOutputToThreadSink(ToThreadOutputSink):
    timeout = _KAFKA_OUTPUT_TIMEOUT_SECONDS


def _ensure_metrics(config: Config) -> None:
    """Start the prometheus listener and the liveliness tick once.

    The sync path starts metrics inside register_input_stream; the async CLI
    has no input-stream hook, so the first plugin hook invocation does it.
    Hooks run before the CLI's asyncio loop starts, so the tick — a port of
    the sync runtime's liveliness watcher — lives on a daemon thread
    instead of a loop task.
    """
    global _metrics_started, _liveliness_thread
    if _metrics_started:
        return
    _metrics_started = True

    prom_metrics.start_http(
        port=config.get_int('OSPREY_PROM_METRICS_PORT', 9090),
        addr=config.get_str('OSPREY_PROM_METRICS_ADDR', '127.0.0.1'),
    )

    def _tick() -> None:
        while True:
            with metrics.timed('liveliness_tick_duration', use_ms=True, sample_rate=0.1):
                time.sleep(1 / 60.0)

    _liveliness_thread = threading.Thread(target=_tick, name='osprey-liveliness-tick', daemon=True)
    _liveliness_thread.start()


@hookimpl_osprey_async
def register_udfs() -> Sequence[Type[UDFBase[Any, Any]]]:
    # Sole registration surface: the sync register_plugins adaptor was
    # deleted (refactor: gevent sinks runtime + sync plugin adaptor removal),
    # so new UDFs are added here only.
    return [
        StringContains,
        Tokenize,
        CleanString,
        ExtractDomains,
        Tokenize,
        CleanString,
        ExtractDomains,
        ExtractEmoji,
        ListContains,
        ListContainsCount,
        SimpleListContains,
        RegexListContains,
        CensorizedListContains,
        ForceString,
        ExtractUrls,
        CacheGetStr,
        CacheGetInt,
        CacheGetFloat,
        CacheSetStr,
        CacheSetInt,
        CacheSetFloat,
        IncrementWindow,
        GetWindowCount,
        CheckCensorized,
        RootDomain,
        SubstrCount,
        ExtractListDomains,
        MentionsFromFacets,
        LinksFromFacets,
        TagsFromFacets,
        DidFromUri,
        ConcatStringLists,
        AtprotoLabel,
        AtprotoList,
        AtprotoTag,
        TidTimestampSeconds,
        TidCreatedAtDriftSeconds,
        ClassifierScore,
        SkywatchDetectLanguage,
        ResolveHostIps,
        ResolveShortenedUrls,
        VerifyDocumentPublication,
        VerifyStandardPublication,
        # Query UDFs
        Regex,
    ]


@hookimpl_osprey_async
def register_async_output_sinks(config: Config) -> Sequence[AsyncBaseOutputSink]:
    _ensure_metrics(config)
    # The cache UDFs require an initialized client (see skywatch_plugins/src/udfs/AGENTS.md).
    # The async runtime reads Redis only through the async client; the sync
    # client stays for the transitional sync path.
    async_cache_client.initialize(config)

    sinks: list[AsyncBaseOutputSink] = [AsyncClickhouseExecutionResultsSink(config=config)]
    if config.get_bool('OSPREY_KAFKA_OUTPUT_SINK', False):
        # Imported inside the branch: kafka_output_sink's import chain pulls
        # patched clients and the sync storage module, which must stay
        # off the async module's import closure (the closure audit is the gate).
        from kafka import KafkaProducer
        from osprey.worker.sinks.sink.kafka_output_sink import KafkaOutputSink

        sinks.append(
            KafkaOutputToThreadSink(
                KafkaOutputSink(
                    kafka_topic=config.expect_str('OSPREY_KAFKA_OUTPUT_TOPIC'),
                    kafka_producer=KafkaProducer(
                        bootstrap_servers=config.expect_str_list('OSPREY_KAFKA_BOOTSTRAP_SERVERS'),
                        client_id=config.expect_str('OSPREY_KAFKA_OUTPUT_CLIENT_ID'),
                    ),
                )
            )
        )
    sinks.append(AsyncOzoneLabelSink(config=config))
    return sinks


@hookimpl_osprey_async
def register_udf_helpers(config: Config) -> Sequence[tuple[Type[UDFBase[Any, Any]], Any]]:
    # Supply the plugin-provided database helper for the async HasLabel.
    labels_service = AsyncLocalDbLabelsService(config=config)
    try:
        labels_service.initialize_from_config(config)
    except Exception as exc:
        # The framework's bootstrap contract (vendored plugin-manager tests)
        # invokes this hook with minimal configs; an unconfigured POSTGRES_HOSTS
        # must not break bootstrap. Reads fail open per handle_read_error.
        logger.warning(f'AsyncLocalDbLabelsService: engine not initialized ({exc}); label reads will fail open')
    AsyncLocalDbLabelsService.set_async_instance(labels_service)
    from osprey.async_worker.stdlib_udfs.async_has_label import HasLabel as AsyncHasLabel

    return [(AsyncHasLabel, labels_service)]
