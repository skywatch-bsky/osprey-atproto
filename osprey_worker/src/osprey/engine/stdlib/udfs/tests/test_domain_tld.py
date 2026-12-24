from collections.abc import Callable  # noqa: TC003  # annotation runtime-resolved (get_type_hints)
from typing import Any

import pytest
from osprey.engine.ast_validator.validators.validate_call_kwargs import ValidateCallKwargs
from osprey.engine.conftest import ExecuteFunction  # noqa: TC002  # annotation runtime-resolved (get_type_hints)
from osprey.engine.stdlib.udfs.domain_tld import DomainTld
from osprey.engine.udf.registry import UDFRegistry

pytestmark: list[Callable[[Any], Any]] = [
    pytest.mark.use_validators([ValidateCallKwargs]),
    pytest.mark.use_udf_registry(UDFRegistry.with_udfs(DomainTld)),
]


@pytest.mark.parametrize(
    'domain,expected_result',
    [
        ('example.com', 'com'),
        ('http://www.google.co.uk', 'co.uk'),
        ('http://some.subdomain.google.co.uk', 'co.uk'),
        ('http://some.subdomain.google.us.to', 'to'),
        ('http://some.subdomain.google.us', 'us'),
        ('http://some.subdomain.google.com', 'com'),
        ('http://some.subdomain.google.tk', 'tk'),
        ('some.subdomain.notreal.co.uk', 'co.uk'),
        ('www.google.com.fake123741', None),
        ('www.google.notreal.com.commmmmm', None),
    ],
)
def test_domain_tld(execute: ExecuteFunction, domain: str, expected_result: str) -> None:
    assert execute(f'UserDomainTld = DomainTld(domain=f"{domain}")') == {
        'UserDomainTld': expected_result
    }
