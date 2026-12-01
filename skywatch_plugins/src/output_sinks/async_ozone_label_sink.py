# pattern: Imperative Shell
"""Async Ozone label sink for the async runtime (issue #45).

Async port of ``OzoneLabelSink`` over ``AsyncOzoneClient``. apply_if gating
(``suppressed`` hard-blocks before ``dependent_rule``) is identical.

Write-through divergence from the sync sink: it routes through
``AsyncLocalDbLabelsService.write_through_label`` instead of importing
``osprey.worker.lib.storage.postgres`` (the sync sink imports ``scoped_session``
from there; that module's sync-driver session machinery must stay off the
async path — guarded by the import-closure test).
"""

from datetime import datetime, timedelta, timezone

from osprey.async_worker.adaptor.interfaces import AsyncBaseOutputSink
from osprey.engine.executor.execution_context import ExecutionResult
from osprey.engine.language_types.rules import RuleT
from osprey.worker.lib.config import Config
from osprey.worker.lib.osprey_shared.logging import get_logger
from services.async_local_db_labels_service import AsyncLocalDbLabelsService
from services.ozone_client import AsyncOzoneClient
from shared.metrics import prom_metrics
from udfs.atproto.label import AtprotoLabelEffect
from udfs.atproto.list import AtprotoListEffect
from udfs.atproto.tag import AtprotoTagEffect

logger = get_logger('async_ozone_label_sink')


class AsyncOzoneLabelSink(AsyncBaseOutputSink):
    # The async runtime defaults to 2s; the sync sink's budget is preserved.
    timeout = 30.0

    def __init__(self, config: Config):
        try:
            self._client = AsyncOzoneClient.get_instance(config=config)
        except Exception as e:
            self._client = None
            logger.error(f'Failed to create async Ozone client: {e}')

        self._labeler_did = config.get_str('OSPREY_BLUESKY_LABELER_DID', '')
        # Reuse the registered process-wide instance (shares the engine with
        # HasLabel reads); fall back to a private engine when registration
        # hasn't run (unit tests, sink-only construction).
        self._labels_service = AsyncLocalDbLabelsService.get_async_instance()
        if self._labels_service is None and self._labeler_did:
            self._labels_service = AsyncLocalDbLabelsService(config=config)
            self._labels_service.initialize_from_config(config)

        logger.info('Initialized async Ozone labels sink')

    def will_do_work(self, result: ExecutionResult) -> bool:
        return len(result.effects) > 0

    async def push(self, result: ExecutionResult) -> None:
        action_id = result.action.action_id

        for effects in result.effects.values():
            for effect in effects:
                if isinstance(effect, AtprotoLabelEffect):
                    if effect.suppressed:
                        continue
                    if effect.dependent_rule and not effect.dependent_rule.value:
                        continue
                    await self._apply_label(action_id, effect)
                elif isinstance(effect, AtprotoListEffect):
                    if effect.suppressed:
                        continue
                    if effect.dependent_rule and not effect.dependent_rule.value:
                        continue
                    await self._add_to_list(effect)
                elif isinstance(effect, AtprotoTagEffect):
                    if effect.suppressed:
                        continue
                    if effect.dependent_rule and not effect.dependent_rule.value:
                        continue
                    await self._apply_tag(action_id, effect)

    @staticmethod
    def _interpolate_description(rule: RuleT) -> str:
        description = rule.description
        for name, value in rule.features.items():
            description = description.replace(f'{{{name}}}', value)
        return description

    @classmethod
    def _build_comment(cls, effect: AtprotoLabelEffect) -> str:
        comment = effect.comment
        matched_descriptions = [cls._interpolate_description(r) for r in effect.rules if r.value and r.description]
        if matched_descriptions:
            comment += '\n\n[Matched: ' + '; '.join(matched_descriptions) + ']'
        return comment

    async def _apply_label(self, action_id: int, effect: AtprotoLabelEffect) -> None:
        if self._client is None:
            logger.error('Ozone client not initialized; cannot apply label')
            prom_metrics.labels_emitted.labels(label=effect.label, status='error').inc()
            return

        status = 'error'
        try:
            await self._client.add_or_remove_label(
                action_id=action_id,
                entity_id=effect.entity,
                label=effect.label,
                neg=effect.neg,
                comment=self._build_comment(effect),
                expiration_in_hours=effect.expiration_in_hours,
                cid=effect.cid,
            )
            status = 'ok'
        except Exception as e:
            logger.error(f'Failed to emit label event: entity={effect.entity} label={effect.label}: {e}')
            return
        finally:
            prom_metrics.labels_emitted.labels(label=effect.label, status=status).inc()

        if effect.neg:
            await self._delete_through_label(effect)
        else:
            await self._write_through_label(effect)

        logger.info(f'Successfully emitted label event for {effect.entity}: {effect.label}')

    async def _add_to_list(self, effect: AtprotoListEffect) -> None:
        if self._client is None:
            logger.error('Ozone client not initialized; cannot add to list')
            return

        try:
            await self._client.add_did_to_list(did=effect.did, list_uri=effect.list_uri)
        except Exception as e:
            logger.error(f'Failed to create list record: {e}')
            return

        logger.info(f'Successfully added {effect.did} to {effect.list_uri}')

    async def _apply_tag(self, action_id: int, effect: AtprotoTagEffect) -> None:
        if self._client is None:
            logger.error('Ozone client not initialized; cannot apply tag')
            prom_metrics.tags_emitted.labels(tag=effect.tag, status='error').inc()
            return

        status = 'error'
        try:
            comment = self._build_tag_comment(effect)
            await self._client.add_or_remove_tag(
                entity_id=effect.entity,
                tag=effect.tag,
                neg=effect.neg,
                comment=comment,
                cid=effect.cid,
            )
            status = 'ok'
        except Exception as e:
            logger.error(f'Failed to emit tag event: entity={effect.entity} tag={effect.tag}: {e}')
            return
        finally:
            prom_metrics.tags_emitted.labels(tag=effect.tag, status=status).inc()

        action = 'removed' if effect.neg else 'applied'
        logger.info(f'Successfully {action} tag for {effect.entity}: {effect.tag}')

    @classmethod
    def _build_tag_comment(cls, effect: AtprotoTagEffect) -> str:
        comment = effect.comment
        matched_descriptions = [cls._interpolate_description(r) for r in effect.rules if r.value and r.description]
        if matched_descriptions:
            comment += '\n\n[Matched: ' + '; '.join(matched_descriptions) + ']'
        return comment

    async def _write_through_label(self, effect: AtprotoLabelEffect) -> None:
        """Best-effort write-through to the local labels table via the async
        labels service (failure only logs; the firehose delivers eventually)."""
        if self._labels_service is None:
            return

        try:
            exp = None
            if effect.expiration_in_hours is not None:
                exp = datetime.now(timezone.utc) + timedelta(hours=effect.expiration_in_hours)

            await self._labels_service.write_through_label(
                src=self._labeler_did,
                uri=effect.entity,
                val=effect.label,
                cid=effect.cid,
                cts=datetime.now(timezone.utc),
                exp=exp,
            )
        except Exception as e:
            logger.warning(f'Write-through failed for {effect.entity}/{effect.label} (will arrive via firehose): {e}')

    async def _delete_through_label(self, effect: AtprotoLabelEffect) -> None:
        if self._labels_service is None:
            return

        try:
            await self._labels_service.delete_label(
                src=self._labeler_did,
                uri=effect.entity,
                val=effect.label,
            )
        except Exception as e:
            logger.warning(
                f'Delete-through failed for {effect.entity}/{effect.label} (firehose will deliver the negation): {e}'
            )

    async def stop(self) -> None:
        return None
