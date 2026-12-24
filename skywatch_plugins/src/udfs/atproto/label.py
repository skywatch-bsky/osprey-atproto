# pattern: Functional Core
from dataclasses import dataclass
from typing import TYPE_CHECKING, Self, cast

from ddtrace.internal.logger import get_logger
from osprey.engine.executor.custom_extracted_features import CustomExtractedFeature
from osprey.engine.language_types.effects import EffectToCustomExtractedFeatureBase
from osprey.engine.language_types.rules import RuleT
from osprey.engine.udf.arguments import ArgumentsBase
from osprey.engine.udf.base import UDFBase
from osprey.engine.utils.types import add_slots

if TYPE_CHECKING:
    from osprey.engine.executor.execution_context import ExecutionContext

logger = get_logger('atproto_labels')


class AtprotoLabelArguments(ArgumentsBase):
    entity: str
    cid: str | None = ''
    label: str
    comment: str
    expiration_in_hours: int | None
    neg: bool | None = False
    """If true, remove the label instead of adding it."""
    apply_if: RuleT | None = None


@dataclass
class AtprotoLabelEffect(EffectToCustomExtractedFeatureBase[list[str]]):
    """Effect emitted by WhenRules(...) to apply a label mutation after classification."""

    entity: str
    """The entity that the effect will be applied on."""

    cid: str | None
    """The cid of the entity that is being labeled, if it is a record"""

    label: str
    """The label that will be applied to the entity."""

    comment: str
    """The comment to add to the label event."""

    expiration_in_hours: int | None = None
    """Optional: Hours until the label expires."""

    dependent_rule: RuleT | None = None
    """If set, the effect will only be applied if the dependent rule evaluates to true."""

    suppressed: bool = False
    """If set to true, the effect should not be applied."""

    neg: bool = False
    """If true, remove the label instead of adding it."""

    def to_str(self) -> str:
        return f'{self.entity}|{self.label}|{self.comment}|{self.expiration_in_hours}'

    @classmethod
    def build_custom_extracted_feature_from_list(
        cls, values: list[Self]
    ) -> CustomExtractedFeature[list[str]]:
        return AtprotoLabelEffectsExtractedFeature(effects=cast('list[AtprotoLabelEffect]', values))


@add_slots
@dataclass
class AtprotoLabelEffectsExtractedFeature(CustomExtractedFeature[list[str]]):
    effects: list[AtprotoLabelEffect]

    @classmethod
    def feature_name(cls) -> str:
        return 'atproto_label'

    def get_serializable_feature(self) -> list[str] | None:
        return [effect.to_str() for effect in self.effects]


def synthesize_effect(arguments: AtprotoLabelArguments) -> AtprotoLabelEffect:
    return AtprotoLabelEffect(
        entity=arguments.entity,
        cid=arguments.cid,
        label=arguments.label,
        comment=arguments.comment,
        expiration_in_hours=arguments.expiration_in_hours,
        neg=arguments.neg or False,
        dependent_rule=arguments.apply_if,
        suppressed=arguments.has_argument_ast('apply_if') and arguments.apply_if is None,
    )


class AtprotoLabel(UDFBase[AtprotoLabelArguments, AtprotoLabelEffect]):
    def execute(
        self, execution_context: ExecutionContext, arguments: AtprotoLabelArguments
    ) -> AtprotoLabelEffect:
        return synthesize_effect(arguments)
