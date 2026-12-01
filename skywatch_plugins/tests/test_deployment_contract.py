import json
from pathlib import Path

import yaml

_REPO_ROOT = Path(__file__).resolve().parents[2]
_LABELER_DIDS = {'did:plc:e4elbtctnfqocyfcml6h2lf7', 'did:plc:6ebfnuunfngxfw3rth3ewojw'}


def test_label_consumer_ingests_configured_labelers() -> None:
    compose = yaml.safe_load((_REPO_ROOT / 'docker-compose.yaml').read_text())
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
    compose = yaml.safe_load((_REPO_ROOT / 'docker-compose.yaml').read_text())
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
