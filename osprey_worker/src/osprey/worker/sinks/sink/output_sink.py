import abc
from collections import defaultdict
from collections.abc import Mapping  # noqa: TC003  # annotation runtime-resolved (get_type_hints)
from datetime import datetime  # noqa: TC003  # annotation runtime-resolved (get_type_hints)
from typing import Any

from osprey.engine.executor.execution_context import ExecutionResult  # noqa: TC002  # annotation runtime-resolved (get_type_hints)
from osprey.engine.language_types.entities import EntityT  # noqa: TC002  # annotation runtime-resolved (get_type_hints)
from osprey.engine.language_types.labels import LabelEffect
from osprey.engine.stdlib.udfs.rules import RuleT  # noqa: TC002  # annotation runtime-resolved (get_type_hints)
from osprey.worker.lib.osprey_shared.labels import EntityLabelMutation
from osprey.worker.lib.osprey_shared.logging import DynamicLogSampler, get_logger

DEFAULT_SINK_TIMEOUT = 5


class BaseOutputSink(abc.ABC):
    timeout: float = DEFAULT_SINK_TIMEOUT

    @abc.abstractmethod
    def will_do_work(self, result: ExecutionResult) -> bool:
        """A quick way to determine if this sink needs to do anything for this result."""
        raise NotImplementedError

    @abc.abstractmethod
    def push(self, result: ExecutionResult) -> None:
        """
        A sink is responsible for handling its own exceptions.
        """
        raise NotImplementedError

    @abc.abstractmethod
    def stop(self) -> None:
        raise NotImplementedError


class StdoutOutputSink(BaseOutputSink):
    """An output sink that prints to standard out!"""

    def __init__(self, log_sampler: DynamicLogSampler | None = None):
        self.logger = get_logger('StdoutOutputSink', log_sampler)

    def will_do_work(self, result: ExecutionResult) -> bool:
        return True

    def push(self, result: ExecutionResult) -> None:
        self.logger.info(f'result: {result.extracted_features_json} {result.verdicts}')

    def stop(self) -> None:
        pass


def _create_entity_mutation(
    label_effect: LabelEffect, rule: RuleT, expires_at: datetime | None
) -> EntityLabelMutation:
    return EntityLabelMutation(
        label_name=label_effect.name,
        reason_name=rule.name,
        status=label_effect.status,
        description=rule.description,
        features=rule.features,
        expires_at=expires_at,
    )


def _get_label_effects_from_result(
    result: ExecutionResult,
) -> Mapping[EntityT[Any], list[EntityLabelMutation]]:
    effects: defaultdict[EntityT[Any], list[EntityLabelMutation]] = defaultdict(list)

    for label_effect in result.effects.get(LabelEffect, []):
        assert isinstance(label_effect, LabelEffect), (
            'impossible D: effect in label effect mapping is not a label effect'
        )

        if label_effect.suppressed:
            continue

        dependent_rule = label_effect.dependent_rule
        if dependent_rule and not dependent_rule.value:
            continue

        expires_after = label_effect.expires_after
        expires_at = None if expires_after is None else result.action.timestamp + expires_after
        entity_mutations = effects[label_effect.entity]

        if dependent_rule:
            entity_mutations.append(
                _create_entity_mutation(
                    label_effect=label_effect, rule=dependent_rule, expires_at=expires_at
                )
            )

        entity_mutations += [
            _create_entity_mutation(label_effect=label_effect, rule=rule, expires_at=expires_at)
            for rule in label_effect.rules
        ]

    return dict(effects)
