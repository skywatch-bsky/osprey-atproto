"""Deterministic regressions for DidFromUri absence semantics.

SML models resolve absent optional embed URIs to empty strings
(`ResolveOptional(..., default_value='')`) and rules invoke `DidFromUri` on
those values unconditionally, so an empty URI means "absent", not
"malformed": the UDF must return `None` instead of raising
`InvalidAtUriError`. Malformed non-empty URIs still raise, per the
documented contract in `skywatch_plugins/src/udfs/AGENTS.md`.

Both identical implementations are pinned because `facets.py` duplicates the
`diduri.py` definition.
"""

from typing import Any, Tuple, Type

import pytest
from osprey.engine.ast import grammar
from osprey.engine.udf.arguments import ArgumentsBase
from udfs.atproto.diduri import DidFromUri as DidFromUriRegistered
from udfs.atproto.diduri import DidFromUriArguments as DidFromUriRegisteredArguments
from udfs.atproto.facets import DidFromUri as DidFromUriFacets
from udfs.atproto.facets import DidFromUriArguments as DidFromUriFacetsArguments
from udfs.atproto.lib.exceptions import InvalidAtUriError

TEST_SPAN = grammar.Span(source=grammar.Source(path='<test>', contents=''), start_line=1, start_pos=0)

Implementations = Tuple[Type[Any], Type[ArgumentsBase]]

IMPLEMENTATIONS = [
    pytest.param((DidFromUriRegistered, DidFromUriRegisteredArguments), id='diduri'),
    pytest.param((DidFromUriFacets, DidFromUriFacetsArguments), id='facets'),
]


def _resolved_arguments(arguments_class: Type[ArgumentsBase], uri: str | None) -> ArgumentsBase:
    call_node = grammar.Call(
        span=TEST_SPAN,
        func=grammar.Name(span=TEST_SPAN, identifier='DidFromUri', context=grammar.Load()),
        arguments=[],
    )
    return arguments_class(call_node=call_node, arguments={'uri': uri}, resolved=True)


def _execute(implementation: Implementations, uri: str | None) -> str | None:
    udf_class, arguments_class = implementation
    udf = object.__new__(udf_class)
    return udf.execute(execution_context=None, arguments=_resolved_arguments(arguments_class, uri))


@pytest.mark.parametrize('implementation', IMPLEMENTATIONS)
def test_absent_uris_return_none(implementation: Implementations) -> None:
    assert _execute(implementation, None) is None
    assert _execute(implementation, '') is None


@pytest.mark.parametrize('implementation', IMPLEMENTATIONS)
def test_valid_uri_returns_authority_did(implementation: Implementations) -> None:
    assert _execute(implementation, 'at://did:plc:example/app.bsky.feed.post/abc') == 'did:plc:example'


@pytest.mark.parametrize('implementation', IMPLEMENTATIONS)
def test_malformed_non_empty_uri_still_raises(implementation: Implementations) -> None:
    with pytest.raises(InvalidAtUriError):
        _execute(implementation, 'at://alice.test/a b')
