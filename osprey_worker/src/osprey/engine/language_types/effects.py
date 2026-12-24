from abc import abstractmethod
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Generic, Self

from osprey.engine.executor.custom_extracted_features import (
    CustomExtractedFeature,
    SerializableT,
)
from osprey.engine.language_types.rules import RuleT  # noqa: TC002  # annotation runtime-resolved (get_type_hints)

if TYPE_CHECKING:
    from collections.abc import Iterable


@dataclass(kw_only=True)
class EffectBase:
    """
    This is the base class for all effects (`ExecutionResult.effects`). All effects should inherit from this class.

    Effects are outcomes of `WhenRules` blocks, and are appended to the `ExecutionResult.effects`.
    They can also be automatically serialized into a custom extracted feature (`ExecutionResult.extracted_features`)
    if they implement the `ListToCustomExtractedFeature[SerializableT]` protocol, i.e. implement a class method with spec:
    ```python
    @classmethod
    def build_custom_extracted_feature_from_list(cls, values: List[Self]) -> CustomExtractedFeature[SerializableT]:
        ...
    ```

    Examples:
    - :class:`osprey.engine.language_types.verdicts.VerdictEffect`
      - Used in :class:`osprey.engine.stdlib.udfs.verdicts.DeclareVerdict`
    - :class:`osprey.engine.language_types.labels.LabelEffect`
      - Used in :class:`osprey.engine.stdlib.udfs.labels.LabelAdd` and :class:`osprey.engine.stdlib.udfs.labels.LabelRemove`
    """

    rules: list[RuleT] = field(default_factory=list)
    """
    The rules that caused this effect to be emitted.
    These are appended automatically during WhenRules execution.
    """

    def add_rule(self, rule: RuleT) -> Self:
        self.rules.append(rule)
        return self

    def add_rules(self, rules: Iterable[RuleT]) -> Self:
        self.rules.extend(rules)
        return self


@dataclass
class EffectToCustomExtractedFeatureBase(EffectBase, Generic[SerializableT]):  # noqa: UP046  # engine generic introspection (registry, rvalue checks) relies on typing.Generic
    """
    This is the base class for all effects that can be automatically serialized into a custom extracted feature.
    """

    @classmethod
    @abstractmethod
    def build_custom_extracted_feature_from_list(
        cls, values: list[Self]
    ) -> CustomExtractedFeature[SerializableT]:
        """
        This method should return a custom extracted feature from a list of its own type.
        It will be called by the executor to build the custom extracted feature to represent the effect
        and appended to the `ExecutionResult.extracted_features`~
        """
        ...
