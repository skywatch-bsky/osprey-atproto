"""Base sources-provider classes, upstream-aligned.

Upstream's async engine imports these from this module so the async startup
path stays free of dynamic-provider machinery. Base classes only.
"""

import abc
from collections.abc import Callable
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from osprey.engine.ast.sources import Sources

SourcesWatcherCallback = Callable[[], None]


class BaseSourcesProvider(abc.ABC):
    """Provides an interface to get the current sources of rules which the rules engine should evaluate, and to
    be informed when they change"""

    @abc.abstractmethod
    def get_current_sources(self) -> Sources:
        raise NotImplementedError

    @abc.abstractmethod
    def set_sources_watcher(self, callback: SourcesWatcherCallback) -> None:
        raise NotImplementedError

    def mark_sources_applied(self, sources_hash: str) -> None:
        """Confirm to the provider that the given sources hash is now live.

        Called by the engine after a graph compiled from the provider's
        sources has been swapped in, so providers can dedup no-op
        re-deliveries against what was applied. Default: stateless no-op
        (static providers have nothing to dedup).
        """
        return None


class StaticSourcesProvider(BaseSourcesProvider):
    """Provides a static sources that won't change for the lifetime of the provider."""

    def __init__(self, sources: Sources):
        self._sources = sources

    def get_current_sources(self) -> Sources:
        return self._sources

    def set_sources_watcher(self, callback: SourcesWatcherCallback) -> None:
        return None


__all__ = ['BaseSourcesProvider', 'SourcesWatcherCallback', 'StaticSourcesProvider']
