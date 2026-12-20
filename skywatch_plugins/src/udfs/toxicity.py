"""Toxicity UDF: POSTs ``{"text": ...}`` to ``OSPREY_TOXICITY_ENDPOINT`` and
expects JSON with ``toxic``/``neutral`` floats. Each score is recorded as a
custom extracted feature; the UDF returns ``neutral - toxic``.

Returns None when the endpoint is unset, the text is empty, any ``when_all``
value is False, or the body is not a JSON object. Non-2xx responses raise
(``raise_for_status``).
"""

from dataclasses import dataclass
from typing import List, Optional

import aiohttp
from osprey.async_worker.adaptor.interfaces import AsyncUDFBase
from osprey.engine.ast_validator.validation_context import ValidationContext
from osprey.engine.executor.custom_extracted_features import CustomExtractedFeature
from osprey.engine.executor.execution_context import ExecutionContext
from osprey.engine.udf.arguments import ArgumentsBase
from osprey.worker.lib.singletons import CONFIG
from shared.async_http import get_shared_session

_HTTP_TIMEOUT_SECONDS = 10.0


class ToxicityScoreArguments(ArgumentsBase):
    text: str
    """The text to perform toxicity analysis on"""

    when_all: List[bool]
    """Toxicity will only be analyzed when all of the boolean values in this list are True"""


@dataclass
class ToxicityToxicScoreCAF(CustomExtractedFeature[float]):
    score: float

    @classmethod
    def feature_name(cls) -> str:
        return 'toxicity_toxic_score'

    def get_serializable_feature(self) -> float | None:
        return self.score


@dataclass
class ToxicityNeutralScoreCAF(CustomExtractedFeature[float]):
    score: float

    @classmethod
    def feature_name(cls) -> str:
        return 'toxicity_neutral_score'

    def get_serializable_feature(self) -> float | None:
        return self.score


class AnalyzeToxicity(AsyncUDFBase[ToxicityScoreArguments, Optional[float]]):
    # 10 s client budget plus margin.
    timeout = 15.0

    def __init__(self, validation_context: 'ValidationContext', arguments: ToxicityScoreArguments):
        super().__init__(validation_context, arguments)

        try:
            config = CONFIG.instance()
            self.analyze_endpoint = config.get_optional_str('OSPREY_TOXICITY_ENDPOINT')
        except Exception:
            pass

    async def async_execute(
        self, execution_context: ExecutionContext, arguments: ToxicityScoreArguments
    ) -> Optional[float]:
        if not self.analyze_endpoint:
            return None

        if not arguments.text:
            return None

        for v in arguments.when_all:
            if not v:
                return None

        # Previously unbounded (sync requests.post had no timeout); a hang now
        # surfaces as a transport failure instead of blocking forever.
        session = await get_shared_session()
        async with session.post(
            self.analyze_endpoint,
            json={'text': arguments.text},
            timeout=aiohttp.ClientTimeout(total=_HTTP_TIMEOUT_SECONDS),
        ) as response:
            response.raise_for_status()
            json = await response.json()

        if not isinstance(json, dict):
            return None

        execution_context.add_custom_extracted_features(
            custom_extracted_features=[
                ToxicityToxicScoreCAF(score=json['toxic']),
                ToxicityNeutralScoreCAF(score=json['neutral']),
            ]
        )

        polarity = json['neutral'] * 1.0 + json['toxic'] * -1.0

        return polarity
