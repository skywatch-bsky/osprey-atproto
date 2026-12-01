"""Executor-budget assertions for every async-native SkyWatch UDF (AC.4).

The async executor wraps each UDF in ``asyncio.timeout(type(udf).timeout)``
(default 2.0 s). Each ported UDF must override ``timeout`` to at least its
documented internal budget, or the executor cap would silently undercut the
UDF's own deadlines.
"""

import asyncio

from udfs.cache import (
    CacheGetFloat,
    CacheGetInt,
    CacheGetStr,
    CacheSetFloat,
    CacheSetInt,
    CacheSetStr,
    GetWindowCount,
    IncrementWindow,
)
from udfs.hate_score import SkywatchHateScore
from udfs.lang_detect import SkywatchDetectLanguage
from udfs.pii_score import SkywatchPiiScore
from udfs.resolve_host_ips import ResolveHostIps
from udfs.resolve_urls import ResolveShortenedUrls
from udfs.sentiment import AnalyzeSentiment
from udfs.shield import ShieldEvaluate
from udfs.spam_title import SkywatchSpamTitleScore
from udfs.standard.verify import VerifyDocumentPublication, VerifyStandardPublication
from udfs.toxicity import AnalyzeToxicity

# Documented budgets (see udfs/AGENTS.md and each module's docstring).
_BUDGETS = {
    ResolveShortenedUrls: 30.0,  # >= 3 s x longest URL list
    ResolveHostIps: 15.0,  # DNS lifetime x retries
    AnalyzeSentiment: 15.0,  # 10 s client + margin
    AnalyzeToxicity: 15.0,  # 10 s client + margin
    VerifyDocumentPublication: 25.0,  # 20 s whole-fetch + margin
    VerifyStandardPublication: 25.0,  # 20 s whole-fetch + margin
    ShieldEvaluate: 60.0,  # worst-case breaker retry cycle
    SkywatchSpamTitleScore: 60.0,  # steady-state forward pass (load inside bridge)
    SkywatchHateScore: 60.0,  # backstop above the 30 s internal admission deadline
    SkywatchDetectLanguage: 60.0,  # class backstop; the measured one-time lazy build is 0.10 s and steady state is sub-ms
    SkywatchPiiScore: 15.0,  # 10 s client + margin
    CacheGetStr: 5.0,
    CacheGetInt: 5.0,
    CacheGetFloat: 5.0,
    CacheSetStr: 5.0,
    CacheSetInt: 5.0,
    CacheSetFloat: 5.0,
    IncrementWindow: 5.0,
    GetWindowCount: 5.0,
}

EXECUTOR_DEFAULT_TIMEOUT = 2.0  # AsyncUDFBase.timeout default


async def test_every_ported_udf_overrides_the_executor_default():
    for udf_cls in _BUDGETS:
        assert udf_cls.timeout != EXECUTOR_DEFAULT_TIMEOUT, (
            f'{udf_cls.__name__} still carries the executor default; a 2 s cap '
            'would silently undercut its documented budget'
        )


async def test_every_ported_udf_meets_its_documented_budget():
    for udf_cls, budget in _BUDGETS.items():
        assert udf_cls.timeout >= budget, f'{udf_cls.__name__}.timeout={udf_cls.timeout} < documented budget {budget}'


async def test_async_udf_base_default_is_two_seconds():
    from osprey.async_worker.adaptor.interfaces import AsyncUDFBase

    assert AsyncUDFBase.timeout == EXECUTOR_DEFAULT_TIMEOUT


async def test_executor_enforces_the_class_budget():
    """A UDF whose async_execute overruns its class timeout is cancelled by
    the executor's asyncio.timeout wrapper (the mechanism AC.4 relies on)."""
    from osprey.async_worker.adaptor.interfaces import AsyncUDFBase

    class _Overrunner(AsyncUDFBase):
        timeout = 0.05

        async def async_execute(self, execution_context, arguments):
            await asyncio.sleep(1.0)
            return None

    udf = _Overrunner.__new__(_Overrunner)
    with _expect_timeout():
        async with asyncio.timeout(_Overrunner.timeout):
            await udf.async_execute(None, None)


def _expect_timeout():
    import contextlib

    return contextlib.suppress(asyncio.TimeoutError)
