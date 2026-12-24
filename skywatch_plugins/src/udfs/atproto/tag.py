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

logger = get_logger('atproto_tags')


class AtprotoTagArguments(ArgumentsBase):
    entity: str
    cid: str | None = ''
    tag: str
    comment: str
    neg: bool | None = False
    apply_if: RuleT | None = None


@dataclass
class AtprotoTagEffect(EffectToCustomExtractedFeatureBase[list[str]]):
    """Effect emitted by WhenRules(...) to apply a tag mutation after classification."""

    entity: str
    """The entity that the effect will be applied on."""

    cid: str | None
    """The cid of the record that is being tagged, if the subject is a record."""

    tag: str
    """The tag that will be applied to or removed from the entity."""

    comment: str
    """The comment to add to the tag event."""

    neg: bool = False
    """If True, the tag will be removed instead of added."""

    dependent_rule: RuleT | None = None
    """If set, the effect will only be applied if the dependent rule evaluates to true."""

    suppressed: bool = False
    """If set to true, the effect should not be applied."""

    def to_str(self) -> str:
        prefix = '-' if self.neg else '+'
        return f'{self.entity}|{prefix}{self.tag}|{self.comment}'

    @classmethod
    def build_custom_extracted_feature_from_list(
        cls, values: list[Self]
    ) -> CustomExtractedFeature[list[str]]:
        return AtprotoTagEffectsExtractedFeature(effects=cast('list[AtprotoTagEffect]', values))


@add_slots
@dataclass
class AtprotoTagEffectsExtractedFeature(CustomExtractedFeature[list[str]]):
    effects: list[AtprotoTagEffect]

    @classmethod
    def feature_name(cls) -> str:
        return 'atproto_tag'

    def get_serializable_feature(self) -> list[str] | None:
        return [effect.to_str() for effect in self.effects]


def synthesize_effect(arguments: AtprotoTagArguments) -> AtprotoTagEffect:
    return AtprotoTagEffect(
        entity=arguments.entity,
        cid=arguments.cid,
        tag=arguments.tag,
        comment=arguments.comment,
        neg=arguments.neg or False,
        dependent_rule=arguments.apply_if,
        suppressed=arguments.has_argument_ast('apply_if') and arguments.apply_if is None,
    )


class AtprotoTag(UDFBase[AtprotoTagArguments, AtprotoTagEffect]):
    def execute(
        self, execution_context: ExecutionContext, arguments: AtprotoTagArguments
    ) -> AtprotoTagEffect:
        return synthesize_effect(arguments)
