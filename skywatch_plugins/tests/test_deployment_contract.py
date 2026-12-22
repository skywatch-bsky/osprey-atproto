import json
from pathlib import Path

import yaml

_REPO_ROOT = Path(__file__).resolve().parents[2]
_LABELER_DIDS = {'did:plc:e4elbtctnfqocyfcml6h2lf7', 'did:plc:6ebfnuunfngxfw3rth3ewojw'}


def test_label_consumer_ingests_configured_labelers() -> None:
    compose = yaml.safe_load((_REPO_ROOT / 'docker-compose.yaml.example').read_text())
    consumer = compose['services']['label-consumer']
    labelers = yaml.safe_load((_REPO_ROOT / 'labelers.yaml').read_text())

    assert isinstance(labelers, list)
    assert len(labelers) == len(_LABELER_DIDS)
    assert set(labelers) == _LABELER_DIDS
    assert consumer['image'] == 'ghcr.io/skywatch-bsky/labeler-tail:latest'
    assert consumer['volumes'] == ['./labelers.yaml:/etc/label-consumer/labelers.yaml:ro']
    assert consumer['environment']['LABEL_CONSUMER_CONFIG'] == '/etc/label-consumer/labelers.yaml'
    assert 'LABEL_CONSUMER_LABELERS' not in consumer['environment']
    assert 'LABEL_CONSUMER_RELAY' not in consumer['environment']
    assert consumer['environment']['LABEL_CONSUMER_POSTGRES_DSN'].endswith('@postgresosprey:5432/osprey')
    assert consumer['depends_on'] == {'postgresosprey': {'condition': 'service_healthy'}}
    assert consumer['dns'] == ['8.8.8.8', '1.1.1.1']
    assert consumer['restart'] == 'unless-stopped'


def test_worker_read_trust_matches_ingestion_without_changing_emission_identity() -> None:
    compose = yaml.safe_load((_REPO_ROOT / 'docker-compose.yaml.example').read_text())
    environment = dict(entry.split('=', 1) for entry in compose['services']['osprey-worker']['environment'])
    labelers = yaml.safe_load((_REPO_ROOT / 'labelers.yaml').read_text())

    # The worker's read-trust list and emission identity are env-driven
    # (interpolated from .env / .env.example); the compose file carries the
    # variable references, and the shipped default values live in
    # .env.example, where LABEL_VALUE_SOURCE_DIDS must stay in sync with
    # labelers.yaml (the ingestion list).
    assert environment['LABEL_VALUE_SOURCE_DIDS'] == '${LABEL_VALUE_SOURCE_DIDS}'
    assert environment['OSPREY_BLUESKY_LABELER_DID'] == '${OSPREY_BLUESKY_LABELER_DID}'
    assert 'OSPREY_LABELER_DIDS' not in environment

    env_example: dict[str, str] = {}
    for line in (_REPO_ROOT / '.env.example').read_text().splitlines():
        line = line.strip()
        if line and not line.startswith('#') and '=' in line:
            key, value = line.split('=', 1)
            env_example[key.strip()] = value.strip()

    assert set(json.loads(env_example['LABEL_VALUE_SOURCE_DIDS'])) == set(labelers)
    assert env_example['OSPREY_BLUESKY_LABELER_DID'] == 'did:plc:e4elbtctnfqocyfcml6h2lf7'


# ---------------------------------------------------------------------------
# Legacy scorer env surface (ticket #10 AC.2 regression test)
# ---------------------------------------------------------------------------

# The six legacy purpose/model/tuning env families of the removed
# purpose-built scorer UDFs. Classifier configuration moved to the ruleset's
# config/classifiers.yaml; api_key_env values there are operator-chosen
# credential variable names in RULESET config, not legacy env surface, and
# are deliberately NOT covered here (the shipped examples use non-legacy
# names: OSPREY_CLASSIFIER_PII_API_KEY, OSPREY_LLM_API_KEY,
# OSPREY_TYPESAFE_API_KEY).
_LEGACY_SCORER_ENV_PREFIXES = (
    'OSPREY_SHIELD_',
    'OSPREY_PII_',
    'OSPREY_SENTIMENT_',
    'OSPREY_TOXICITY_',
    'OSPREY_HATE_',
    'OSPREY_SPAM_',
)

# Migration-mapping docs may name the legacy variables for old→new mapping
# tables; they are never part of the scanned surface below (kept explicit so
# widening the scan later cannot silently start failing on docs).
_MIGRATION_DOC_ALLOWLIST = (
    'skywatch_plugins/docs/classifiers.md',
    'models/README.md',
)


def _legacy_env_offenders(rel_path: str, text: str) -> list[str]:
    offenders: list[str] = []
    for line_no, line in enumerate(text.splitlines(), start=1):
        for prefix in _LEGACY_SCORER_ENV_PREFIXES:
            if prefix in line:
                offenders.append(f'{rel_path}:{line_no}: legacy env prefix {prefix}*')
    return offenders


def test_legacy_scorer_env_absent() -> None:
    """The six legacy scorer env families appear nowhere in the shipped
    surface: the compose files, .env.example, and any plugin module. This is
    the executable AC.2 regression: classifier backend selection lives in the
    ruleset's config/classifiers.yaml, never in environment variables."""
    offenders: list[str] = []

    for rel in (
        'docker-compose.yaml.example',
        'docker-compose.test.yaml',
        '.env.example',
    ):
        path = _REPO_ROOT / rel
        assert path.is_file(), f'expected contract file is missing: {path}'
        offenders.extend(_legacy_env_offenders(rel, path.read_text(encoding='utf-8')))

    src_root = _REPO_ROOT / 'skywatch_plugins' / 'src'
    for path in sorted(src_root.rglob('*.py')):
        rel = path.relative_to(_REPO_ROOT).as_posix()
        assert rel not in _MIGRATION_DOC_ALLOWLIST, 'doc files must not live under src/'
        offenders.extend(_legacy_env_offenders(rel, path.read_text(encoding='utf-8')))

    assert not offenders, (
        'legacy scorer env surface found (migration mapping belongs in the '
        'allowlisted docs only):\n' + '\n'.join(offenders)
    )
