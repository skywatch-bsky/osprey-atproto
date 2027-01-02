"""Scripted real-pipeline proofs for the shipped actor-link exemplar (AC.6).

Drives the actual ``example_rules`` sources through the real async engine —
Sources validation, the registered plugin UDFs, the shipped dispatch chain, and
``ListContainsHost`` — with fake edges only at the Kafka input (static stream)
and the external label-read service (stub). Every scripted action must execute
with zero rule errors; compile-only success is not asserted anywhere here.
"""

import asyncio
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from osprey.async_worker.adaptor import plugin_manager as pm
from osprey.async_worker.adaptor.interfaces import AsyncBaseOutputSink
from osprey.async_worker.engine import AsyncOspreyEngine
from osprey.async_worker.lib.external_service import AsyncExternalService
from osprey.async_worker.sinks.sink.input_stream import AsyncStaticInputStream
from osprey.async_worker.sinks.sink.rules_sink import AsyncRulesSink
from osprey.async_worker.stdlib_udfs.async_has_label import HasLabel as AsyncHasLabel
from osprey.engine.ast.sources import Sources
from osprey.engine.ast_validator import validate_sources
from osprey.engine.ast_validator.validator_registry import ValidatorRegistry
from osprey.engine.executor.execution_context import Action, ExecutionResult
from osprey.engine.executor.udf_execution_helpers import UDFHelpers
from osprey.worker._stdlibplugin.validator_regsiter import register_ast_validators
from osprey.worker.lib.config import Config
from osprey.worker.lib.osprey_shared.labels import EntityLabels
from osprey.worker.lib.singletons import CONFIG
from osprey.worker.lib.sources_config import get_config_registry
from osprey.worker.lib.sources_provider_base import StaticSourcesProvider
from osprey.worker.sinks.utils.acking_contexts_base import NoopAckingContext
from result import Ok
from udfs.list import ListCache

if TYPE_CHECKING:
    from collections.abc import Sequence

REPO_ROOT = Path(__file__).resolve().parents[3]
EXAMPLE_RULES = REPO_ROOT / 'example_rules'

ACTOR_LINK_COLLECTION = 'app.bsky.actor.link'
LABEL_FEATURE = '__atproto_label'
LINK_RULE_FEATURE = 'ActorLinkHostMatchedRule'
LINK_LABEL = 'example-link-domain'

EXPECTED_ACTION_IDS = set(range(990121, 990135))


class _StubLabelsService(AsyncExternalService[tuple, EntityLabels]):
    """Fake external edge for the label reads the exemplar's guard rules make."""

    async def get_from_service(self, key: tuple) -> EntityLabels:
        return EntityLabels()

    async def batch_get_from_service(self, keys: Sequence[tuple]) -> Sequence[Ok[EntityLabels]]:
        return [Ok(EntityLabels()) for _ in keys]

    def handle_read_error(self, key: tuple, error: Exception) -> EntityLabels:
        return EntityLabels()

    def labeler_is_trusted(self, labeler: str | None) -> bool:
        return labeler is None


class _CapturedExecutionSink(AsyncBaseOutputSink):
    def __init__(self) -> None:
        self.results: list[ExecutionResult] = []

    def will_do_work(self, result: ExecutionResult) -> bool:
        return True

    async def push(self, result: ExecutionResult) -> None:
        self.results.append(result)

    async def stop(self) -> None:
        return None


def _action(
    action_id: int, collection: str, record: dict[str, object], operation: str = 'create'
) -> Action:
    return Action(
        action_id=action_id,
        action_name=collection,
        data={
            'did': 'did:plc:fixturelinkauthor',
            'eventMetadata': {
                'handle': 'linkauthor.example.invalid',
                'pdsHost': 'https://pds.example.invalid',
                'profile': {},
            },
            'operation': {
                'action': operation,
                'collection': collection,
                'path': f'{collection}/3lkfixturerkey{action_id:06d}',
                'cid': f'bafyreifixture{action_id:06d}',
                'record': record,
            },
        },
        timestamp=datetime(2024, 1, 1, tzinfo=UTC),
    )


def _link_record(url: str) -> dict[str, object]:
    return {'url': url, 'createdAt': '2024-01-01T00:00:00.000Z'}


def scripted_actions() -> list[Action]:
    return [
        _action(990121, ACTOR_LINK_COLLECTION, _link_record('https://airdrop.example.invalid/claim')),
        _action(
            990122, ACTOR_LINK_COLLECTION, _link_record('https://sub.promo.example.invalid/profile')
        ),
        _action(990123, ACTOR_LINK_COLLECTION, _link_record('hxxps://giveaway.example[.]invalid/start')),
        _action(990124, ACTOR_LINK_COLLECTION, _link_record('https://notairdrop.example.invalid/')),
        _action(
            990125, ACTOR_LINK_COLLECTION, _link_record('https://airdrop.example.invalid.evil.invalid/')
        ),
        _action(
            990126,
            ACTOR_LINK_COLLECTION,
            _link_record('https://attacker.example.invalid/airdrop.example.invalid'),
        ),
        _action(
            990127,
            ACTOR_LINK_COLLECTION,
            _link_record('https://attacker.example.invalid?url=airdrop.example.invalid'),
        ),
        _action(
            990132,
            ACTOR_LINK_COLLECTION,
            _link_record('https://attacker.example.invalid#airdrop.example.invalid'),
        ),
        _action(
            990133,
            ACTOR_LINK_COLLECTION,
            _link_record('https://airdrop.example.invalid@attacker.example.invalid/'),
        ),
        _action(
            990134,
            ACTOR_LINK_COLLECTION,
            _link_record('https://airdrop.example.invalid%2F@attacker.example.invalid/'),
        ),
        _action(990128, ACTOR_LINK_COLLECTION, {'createdAt': '2024-01-01T00:00:00.000Z'}),
        _action(
            990129,
            ACTOR_LINK_COLLECTION,
            _link_record('https://airdrop.example.invalid/'),
            operation='delete',
        ),
        _action(
            990130,
            ACTOR_LINK_COLLECTION,
            _link_record('https://airdrop.example.invalid/'),
            operation='update',
        ),
        _action(
            990131,
            'app.bsky.feed.post',
            {'text': 'plain post about https://unlisted.example.invalid/page', 'langs': ['en']},
        ),
    ]


@pytest.fixture()
async def actor_link_pipeline(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr('udfs.list.RULES_PATH', f'{EXAMPLE_RULES}/')
    monkeypatch.setattr('udfs.list.list_cache', ListCache())
    monkeypatch.setattr(CONFIG, '_instance', Config())
    monkeypatch.setattr(ValidatorRegistry, '_instance', None)

    CONFIG.instance().configure_from_env()

    for validator in register_ast_validators():
        ValidatorRegistry.register_to_instance(validator)

    engine: AsyncOspreyEngine | None = None
    try:
        udf_registry, _bootstrap_helpers = pm.bootstrap_async_udfs(config=None)
        config_validator = get_config_registry().get_validator()
        validator_registry = ValidatorRegistry.instance_with_additional_validators(config_validator)
        sources = Sources.from_path(EXAMPLE_RULES)
        validate_sources(sources, udf_registry, validator_registry)

        engine = AsyncOspreyEngine(
            sources_provider=StaticSourcesProvider(sources=sources),
            udf_registry=udf_registry,
        )
        captured = _CapturedExecutionSink()
        udf_helpers = UDFHelpers().set_udf_helper(AsyncHasLabel, _StubLabelsService())
        sink = AsyncRulesSink(
            engine=engine,
            input_stream=AsyncStaticInputStream(
                [NoopAckingContext(action) for action in scripted_actions()]
            ),
            output_sink=captured,
            udf_helpers=udf_helpers,
            max_concurrent_udfs=4,
        )

        yield sink, captured
    finally:
        if engine is not None:
            engine.shutdown()


async def test_actor_link_host_rules_execute(actor_link_pipeline) -> None:
    """AC.6: the shipped exemplar labels genuine listed destinations on
    create/update and never on adversarial destinations, absent URLs, deletes,
    or non-link events; every action executes with zero rule errors."""
    sink, captured = actor_link_pipeline

    await asyncio.wait_for(sink.run(), timeout=120)

    results = {result.action.action_id: result for result in captured.results}
    assert set(results) == EXPECTED_ACTION_IDS, (
        f'not every scripted action was processed: missing {sorted(EXPECTED_ACTION_IDS - set(results))}'
    )

    for action_id, result in results.items():
        assert result.error_infos == [], f'action {action_id} produced rule errors: {result.error_infos}'
        assert result.extracted_features.get('__error_count', 0) == 0, (
            f'action {action_id} recorded evaluation errors'
        )

    def labels_of(action_id: int) -> list[str]:
        feature = results[action_id].extracted_features.get(LABEL_FEATURE) or []
        return [effect.split('|')[1] for effect in feature]

    def comments_of(action_id: int) -> list[str]:
        feature = results[action_id].extracted_features.get(LABEL_FEATURE) or []
        return ['|'.join(effect.split('|')[2:-1]) for effect in feature]

    expected_matched_entry = {
        990121: 'airdrop.example.invalid',
        990122: 'promo.example.invalid',
        990123: 'giveaway.example.invalid',
        990130: 'airdrop.example.invalid',
    }
    for action_id, matched_entry in expected_matched_entry.items():
        assert results[action_id].extracted_features.get(LINK_RULE_FEATURE), (
            f'action {action_id} did not fire {LINK_RULE_FEATURE}'
        )
        assert labels_of(action_id) == [LINK_LABEL], (
            f'action {action_id} planned {labels_of(action_id)} instead of [{LINK_LABEL}]'
        )
        assert any(matched_entry in comment for comment in comments_of(action_id)), (
            f'action {action_id} label comment does not name the matched entry {matched_entry}'
        )

    for action_id in (990124, 990125, 990126, 990127, 990128, 990129, 990131, 990132, 990133, 990134):
        assert not results[action_id].extracted_features.get(LINK_RULE_FEATURE), (
            f'adversarial action {action_id} unexpectedly fired {LINK_RULE_FEATURE}'
        )
        assert LINK_LABEL not in labels_of(action_id), (
            f'adversarial action {action_id} unexpectedly planned {LINK_LABEL}'
        )
