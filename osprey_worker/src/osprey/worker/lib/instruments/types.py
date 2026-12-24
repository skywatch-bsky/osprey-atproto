from __future__ import annotations

from typing import Any, Protocol, TypeVar

T = TypeVar('T')


class SupportsDunderLT(Protocol):
    def __lt__(self, __other: Any) -> bool: ...


class SupportsDunderGT(Protocol):
    def __gt__(self, __other: Any) -> bool: ...


type SupportsRichComparison = SupportsDunderLT | SupportsDunderGT
SupportsRichComparisonT = TypeVar('SupportsRichComparisonT', bound=SupportsRichComparison)
