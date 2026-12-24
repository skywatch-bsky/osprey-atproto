# pattern: Imperative Shell
"""native async `HasLabel`"""

from typing import TYPE_CHECKING, Any, cast

from osprey.async_worker.adaptor.interfaces import AsyncBatchableUDFBase
from osprey.engine.stdlib.udfs.labels import (
    BatchableHasLabelArguments,
    HasLabelArguments,
)
from osprey.engine.stdlib.udfs.labels import (
    HasLabel as SyncHasLabel,
)
from result import Err, Ok, Result

if TYPE_CHECKING:
    from collections.abc import Sequence

    from osprey.async_worker.lib.external_service import AsyncExternalService
    from osprey.engine.executor.execution_context import ExecutionContext
    from osprey.engine.language_types.entities import EntityT
    from osprey.engine.udf.base import UDFBase
    from osprey.worker.lib.osprey_shared.labels import EntityLabels


class HasLabel(AsyncBatchableUDFBase[HasLabelArguments, bool, BatchableHasLabelArguments], SyncHasLabel):
    """await labels while reusing sync validation and evaluation"""

    category = SyncHasLabel.category

    @classmethod
    def _get_udf_base_args(cls) -> tuple[type, ...]:
        """resolve async-first mro type variables"""
        return (HasLabelArguments, bool, BatchableHasLabelArguments)

    async def _read_labels(
        self,
        execution_context: ExecutionContext,
        label_provider: AsyncExternalService[tuple[EntityT[Any], str | None], EntityLabels],
        entity: EntityT[Any],
        labeler: str | None,
    ) -> EntityLabels:
        accessor = execution_context.get_async_external_service_accessor(label_provider)
        key = (entity, labeler)
        try:
            return await accessor.get(key)
        except Exception as error:
            return label_provider.handle_read_error(key, error)

    async def async_execute(
        self, execution_context: ExecutionContext, arguments: HasLabelArguments
    ) -> bool:
        """look up labels for one entity and optional labeler"""
        label_provider = cast(
            'AsyncExternalService[tuple[EntityT[Any], str | None], EntityLabels]',
            execution_context.get_udf_helper(self),
        )
        labeler = arguments.labeler.value if arguments.labeler is not None else None
        is_trusted = getattr(label_provider, 'labeler_is_trusted', None)
        if labeler is not None and is_trusted is not None and not is_trusted(labeler):
            return False
        entity_labels = await self._read_labels(
            execution_context, label_provider, arguments.entity, labeler
        )
        return self._execute(execution_context, self.get_batchable_arguments(arguments), entity_labels)

    def get_batch_routing_key(self, arguments: BatchableHasLabelArguments) -> str:
        return arguments.entity.type + '/' + str(arguments.entity.id) + '/' + (arguments.labeler or '')

    async def async_execute_batch(
        self,
        execution_context: ExecutionContext,
        udfs: Sequence[UDFBase[Any, Any]],
        arguments: Sequence[BatchableHasLabelArguments],
    ) -> Sequence[Result[bool, Exception]]:
        """look up labels once for a same-entity, same-labeler batch"""
        unique_keys = {(arg.entity, arg.labeler) for arg in arguments}
        if len(unique_keys) != 1:
            raise NotImplementedError(
                f'batch received {len(unique_keys)} unique (entity, labeler) pairs; expected 1'
            )

        label_provider = cast(
            'AsyncExternalService[tuple[EntityT[Any], str | None], EntityLabels]',
            execution_context.get_udf_helper(self),
        )
        entity, labeler = unique_keys.pop()
        is_trusted = getattr(label_provider, 'labeler_is_trusted', None)
        if labeler is not None and is_trusted is not None and not is_trusted(labeler):
            return [Ok(False) for _ in arguments]
        entity_labels = await self._read_labels(execution_context, label_provider, entity, labeler)
        output: list[Result[bool, Exception]] = []
        for args in arguments:
            try:
                output.append(Ok(self._execute(execution_context, args, entity_labels)))
            except Exception as e:
                output.append(Err(e))
        return output
