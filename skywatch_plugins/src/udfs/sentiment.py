"""Sentiment UDF: POSTs ``{"text": ...}`` to ``OSPREY_SENTIMENT_ENDPOINT`` and
expects JSON with ``very_negative``/``negative``/``neutral``/``positive``/
``very_positive`` floats. Each score is recorded as a custom extracted
feature; the UDF returns the weighted polarity (very_positive x2 ...
very_negative x-2) divided by 2.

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


class AnalyzeSentimentArguments(ArgumentsBase):
    text: str
    """The text to perform sentiment analysis on"""

    when_all: List[bool]
    """Sentiment will only be analyzed when all of the boolean values in this list are True"""


@dataclass
class VeryNegativeSentimentScoreCAF(CustomExtractedFeature[float]):
    score: float

    @classmethod
    def feature_name(cls) -> str:
        return 'very_negative_sentiment_score'

    def get_serializable_feature(self) -> float | None:
        return self.score


@dataclass
class NegativeSentimentScoreCAF(CustomExtractedFeature[float]):
    score: float

    @classmethod
    def feature_name(cls) -> str:
        return 'negative_sentiment_score'

    def get_serializable_feature(self) -> float | None:
        return self.score


@dataclass
class NeutralSentimentScoreCAF(CustomExtractedFeature[float]):
    score: float

    @classmethod
    def feature_name(cls) -> str:
        return 'neutral_sentiment_score'

    def get_serializable_feature(self) -> float | None:
        return self.score


@dataclass
class PositiveSentimentScoreCAF(CustomExtractedFeature[float]):
    score: float

    @classmethod
    def feature_name(cls) -> str:
        return 'positive_sentiment_score'

    def get_serializable_feature(self) -> float | None:
        return self.score


@dataclass
class VeryPositiveSentimentScoreCAF(CustomExtractedFeature[float]):
    score: float

    @classmethod
    def feature_name(cls) -> str:
        return 'very_positive_sentiment_score'

    def get_serializable_feature(self) -> float | None:
        return self.score


class AnalyzeSentiment(AsyncUDFBase[AnalyzeSentimentArguments, Optional[float]]):
    # 10 s client budget plus margin.
    timeout = 15.0

    def __init__(self, validation_context: 'ValidationContext', arguments: AnalyzeSentimentArguments):
        super().__init__(validation_context, arguments)

        try:
            config = CONFIG.instance()
            self.analyze_endpoint = config.get_optional_str('OSPREY_SENTIMENT_ENDPOINT')
        except Exception:
            pass

    async def async_execute(
        self, execution_context: ExecutionContext, arguments: AnalyzeSentimentArguments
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
                VeryNegativeSentimentScoreCAF(score=json['very_negative']),
                NegativeSentimentScoreCAF(score=json['negative']),
                NeutralSentimentScoreCAF(score=json['neutral']),
                PositiveSentimentScoreCAF(score=json['positive']),
                VeryPositiveSentimentScoreCAF(score=json['very_positive']),
            ]
        )

        polarity = (
            json['very_positive'] * 2.0
            + json['positive'] * 1.0
            + json['neutral'] * 0.0
            + json['negative'] * -1.0
            + json['very_negative'] * -2.0
        )

        return polarity / 2.0
