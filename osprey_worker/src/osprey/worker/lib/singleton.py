# pattern: Imperative Shell
from contextlib import contextmanager
from threading import RLock
from typing import TYPE_CHECKING, TypeVar

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

T = TypeVar('T')


class Singleton[T]:
    """A generic singleton.

    Factory dependencies must be acyclic. Cross-holder cycles can deadlock during
    concurrent initialization because each factory holds its own holder's lock.
    A factory must not call another holder's instance() when that dependency can be
    declared the other way around (the other holder depending on this one).

    Example usage:
    ```
        class Foo:
            def bar(self):
                return "hi"

        foo_singleton = Singleton(Foo)
        foo_singleton.instance().bar()
        assert foo_singleton.instance() is foo_singleton.instance()
    ```
    """

    def __init__(self, factory: Callable[[], T]) -> None:
        self._factory = factory
        self._instance: T | None = None
        self._lock = RLock()

    def instance(self) -> T:
        """Create and publish at most one instance across threads."""
        with self._lock:
            if self._instance is None:
                self._instance = self._factory()
            return self._instance

    def set_instance(self, instance: T) -> Singleton[T]:
        with self._lock:
            if self._instance is not None:
                raise RuntimeError('Singleton already has an initialized instance.')
            self._instance = instance
        return self

    @contextmanager
    def override_instance_for_test(self, instance: T) -> Iterator[None]:
        """A context manager that will temporarily override the value of the singleton for the purpose of a test.

        Use only in serial tests. Other threads can observe the override.
        """
        with self._lock:
            prev_instance = self._instance
            self._instance = instance
        try:
            yield
        finally:
            with self._lock:
                self._instance = prev_instance
