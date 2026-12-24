# pattern: Imperative Shell
import functools
from collections.abc import Callable
from typing import Any, TypeVar

import ddtrace
from ddtrace.trace import Span
from osprey.worker.lib.ddtrace_utils.internal.baggage import Baggage  # noqa: TC002  # annotation runtime-resolved (get_type_hints)
from osprey.worker.lib.ddtrace_utils.internal.globals import baggage_manager, baggage_propagator  # noqa: F401

F = TypeVar('F', bound=Callable[..., Any])


def trace(
    name: str,
    service: str | None = None,
    resource: str | None = None,
    span_type: str | None = None,
    tags: dict[str | bytes, str] | None = None,
) -> Span:
    span = ddtrace.tracer.trace(name, service, resource, span_type) or _noop_span()
    if tags:
        span.set_tags(tags)
    return span


def trace_wrap(*args, **kwargs) -> Callable[[F], F]:
    return ddtrace.tracer.wrap(*args, **kwargs)


def current_span() -> Span:
    return ddtrace.tracer.current_span() or _noop_span()


def get_baggage(span: Span) -> Baggage:
    return baggage_manager.get_baggage(span)


def noop_span() -> Span:
    return _noop_span()


def _noop_span() -> Span:
    return Span('no-op')


def with_tracing_context(ctx=None):
    """Decorator to wrap a function with a new tracing context (defaults to None)"""

    def tracing_context_wrapper(func):
        @functools.wraps(func)
        def wrapper_decorator(*args, **kwargs):
            old_ctx = ddtrace.tracer.context_provider.active()
            ddtrace.tracer.context_provider.activate(ctx)
            try:
                value = func(*args, **kwargs)
            finally:
                ddtrace.tracer.context_provider.activate(old_ctx)
            return value

        return wrapper_decorator

    return tracing_context_wrapper
