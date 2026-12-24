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

logger = get_logger('atproto_list')


class AtprotoListArguments(ArgumentsBase):
    did: str
    list_uri: str
    apply_if: RuleT | None = None


@dataclass
class AtprotoListEffect(EffectToCustomExtractedFeatureBase[list[str]]):
    """Effect emitted by WhenRules(...) to add a DID to a list after classification."""

    did: str
    """The DID to add to the list."""

    list_uri: str
    """The AT-URI of the list to which this DID is added."""

    dependent_rule: RuleT | None = None
    """If set, the effect will only be applied if the dependent rule evaluates to true."""

    suppressed: bool = False
    """If set to true, the effect should not be applied."""

    def to_str(self) -> str:
        return f'{self.did}|{self.list_uri}'

    @classmethod
    def build_custom_extracted_feature_from_list(
        cls, values: list[Self]
    ) -> CustomExtractedFeature[list[str]]:
        return AtprotoListEffectsExtractedFeature(effects=cast('list[AtprotoListEffect]', values))


@add_slots
@dataclass
class AtprotoListEffectsExtractedFeature(CustomExtractedFeature[list[str]]):
    effects: list[AtprotoListEffect]

    @classmethod
    def feature_name(cls) -> str:
        return 'atproto_list'

    def get_serializable_feature(self) -> list[str] | None:
        return [effect.to_str() for effect in self.effects]


def synthesize_effect(arguments: AtprotoListArguments) -> AtprotoListEffect:
    return AtprotoListEffect(
        did=arguments.did,
        list_uri=arguments.list_uri,
        dependent_rule=arguments.apply_if,
        suppressed=arguments.has_argument_ast('apply_if') and arguments.apply_if is None,
    )


class AtprotoList(UDFBase[AtprotoListArguments, AtprotoListEffect]):
    def execute(
        self, execution_context: ExecutionContext, arguments: AtprotoListArguments
    ) -> AtprotoListEffect:
        return synthesize_effect(arguments)
