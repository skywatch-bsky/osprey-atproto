"""The executable zero-I/O guarantee for the shipped default classifier
config (ticket #10 AC.6).

Loads the REAL ``example_rules/config/classifiers.yaml`` (repo-root-relative,
the ``test_deployment_contract.py`` pattern), builds the REAL backend for
every declared classifier, and evaluates it once. On a clean checkout every
example is inert, so every evaluation must return ``skipped_unconfigured``
with:

- zero HTTP requests: every remote backend's session factory is replaced by
  a poison mock — a single ``get_shared_session()`` call fails the test;
- zero heavyweight loader invocations: the local families are built with a
  poison ``model_factory`` (the real torch builder is never even referenced)
  — a single factory call fails the test. The only I/O the local examples
  may perform is the presence guard's cheap ``os.path.isfile`` stats, which
  is exactly the documented stage-to-activate contract (staging
  ``models/<classifier-id>/`` flips the guard without a config edit).

Parse-tier check included: no entry in the shipped file may come back as a
``ConfigError`` — a rejected entry would leave a rule's classifier silently
inert forever.

No I/O discipline beyond that: this test never touches the process-wide
registry/backend caches (backends are built from parsed specs directly), so
no reset choreography is needed and other suites cannot observe it.
"""

import asyncio
from pathlib import Path
from unittest.mock import MagicMock

import pytest
import yaml

from udfs.classifiers.backends import build_backend, primary_kind
from udfs.classifiers.config import ConfigError, parse_classifiers_yaml

REPO_ROOT = Path(__file__).resolve().parents[4]
EXAMPLE_CLASSIFIERS_YAML = REPO_ROOT / 'example_rules' / 'config' / 'classifiers.yaml'

# The shipped exemplar must cover every backend, pinned by id so a rename
# here is a deliberate, review-visible event.
EXAMPLE_CLASSIFIER_IDS = frozenset(
    {
        'example-hate',
        'example-spam-title',
        'example-pii',
        'example-shield-intolerance',
        'example-jev-intolerance',
    }
)


def _load_real_specs() -> dict:
    assert EXAMPLE_CLASSIFIERS_YAML.is_file(), (
        f'the shipped classifier config is missing: {EXAMPLE_CLASSIFIERS_YAML}'
    )
    document = yaml.safe_load(EXAMPLE_CLASSIFIERS_YAML.read_text(encoding='utf-8'))
    parsed = parse_classifiers_yaml(document)
    rejected = {cid: result.reason for cid, result in parsed.items() if isinstance(result, ConfigError)}
    assert not rejected, f'the shipped classifier config has rejected entries: {rejected}'
    assert set(parsed) == EXAMPLE_CLASSIFIER_IDS, (
        f'shipped classifier ids drifted; expected {sorted(EXAMPLE_CLASSIFIER_IDS)}, got {sorted(parsed)}'
    )
    return parsed


@pytest.fixture()
def poison_transports(monkeypatch) -> MagicMock:
    """Replace the shared-session factory inside every remote backend
    module. The fixture's mock is ASSERTED not called; any session request,
    DNS lookup, or socket use anywhere in an evaluation fails the test.
    CONFIG is mocked at the same seam the backend suites use (a stub with
    no configured keys), so credential resolution degrades to "no header"
    exactly as it does in an unconfigured deployment."""
    poison = MagicMock(name='get_shared_session')
    poison.return_value.post.side_effect = AssertionError('network call attempted on an inert classifier')
    poison.return_value.get.side_effect = AssertionError('network call attempted on an inert classifier')
    stub_config = MagicMock(name='CONFIG')
    stub_config.return_value.get_optional_str.return_value = None

    import udfs.classifiers.backends.http as http_module
    import udfs.classifiers.backends.llm as llm_module
    import udfs.classifiers.backends.systemone as systemone_module

    for module in (http_module, llm_module, systemone_module):
        monkeypatch.setattr(module, 'get_shared_session', poison)
        monkeypatch.setattr(module, 'CONFIG', stub_config)
    return poison


@pytest.mark.parametrize('classifier_id', sorted(EXAMPLE_CLASSIFIER_IDS))
def test_shipped_classifier_is_inert_on_a_clean_checkout(classifier_id, poison_transports) -> None:
    """Every declared classifier evaluates inertly: skipped_unconfigured,
    no session requested, no model factory invoked."""
    specs = _load_real_specs()
    spec = specs[classifier_id]

    model_factory = MagicMock(name='model_factory')
    model_factory.side_effect = AssertionError('heavyweight model factory invoked on an inert classifier')

    backend = build_backend(spec, model_factory=model_factory)
    result = asyncio.run(backend.evaluate('probe text', None))

    assert result.outcome == 'skipped_unconfigured', (
        f'{classifier_id} did not evaluate inert on the shipped config (outcome={result.outcome!r}); '
        'a clean public boot must do no classifier I/O'
    )
    assert result.score is None
    model_factory.assert_not_called()
    poison_transports.assert_not_called()


@pytest.mark.parametrize('classifier_id', sorted(EXAMPLE_CLASSIFIER_IDS))
def test_shipped_classifier_primary_kind_is_declared(classifier_id, poison_transports) -> None:
    """The primary kind the UDF resolves for ``score_kind=None`` exists in
    the backend's known kinds — a misdeclared primary would publish a
    histogram label no rule can ever select."""
    spec = _load_real_specs()[classifier_id]
    backend = build_backend(spec)
    primary = primary_kind(spec)
    known = getattr(backend, 'kinds', None)
    if known is None:
        # sequence_classification derives kinds from id2label at load time;
        # unstaged, they are legitimately unknown-until-loaded.
        pytest.skip('kinds unknown until the checkpoint is staged')
    assert primary in known
