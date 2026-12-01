"""Stdlib plugin hooks. Hookimpls load lazily (PEP 562).

Module-level imports here would drag heavy chains into every importer,
including the async worker, which only needs `udf_register` and
`validator_regsiter`. pluggy resolves hookimpls with getattr at
registration time, so lazy attributes work for direct imports too.
"""

from typing import List

__all__ = ['register_udfs', 'register_ast_validators']


def __getattr__(name: str):
    if name == 'register_udfs':
        from osprey.worker._stdlibplugin.udf_register import register_udfs

        return register_udfs
    if name == 'register_ast_validators':
        from osprey.worker._stdlibplugin.validator_regsiter import register_ast_validators

        return register_ast_validators
    raise AttributeError(f'module {__name__!r} has no attribute {name!r}')


def __dir__() -> List[str]:
    return sorted(__all__)
