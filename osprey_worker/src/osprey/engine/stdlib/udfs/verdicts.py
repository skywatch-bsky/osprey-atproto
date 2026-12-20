from osprey.engine.language_types.effects import EffectBase
from osprey.engine.language_types.verdicts import VerdictEffect

from ._prelude import ArgumentsBase, ExecutionContext, UDFBase
from .categories import UdfCategories


class VerdictArguments(ArgumentsBase):
    verdict: str
    """The verdict value."""


class DeclareVerdict(UDFBase[VerdictArguments, EffectBase]):
    """Add a verdict to the current action.

    If the action is processed synchronously, return the verdict to the synchronous caller."""

    category = UdfCategories.ENGINE

    def execute(self, execution_context: ExecutionContext, arguments: VerdictArguments) -> EffectBase:
        return VerdictEffect(verdict=arguments.verdict)
