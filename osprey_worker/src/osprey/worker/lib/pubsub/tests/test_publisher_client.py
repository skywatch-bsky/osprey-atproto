import pytest
from google.cloud import pubsub_v1
from osprey.worker.lib.pubsub.publisher_client import BatchPubsubPublisherClient


@pytest.fixture(scope='function')
def batch_pubsub_publisher() -> BatchPubsubPublisherClient:
    batch_settings = pubsub_v1.types.BatchSettings(
        max_bytes=2000000,  # default 1MB
        max_messages=20,  # default 100 messages
        max_latency=1,
    )
    return BatchPubsubPublisherClient(batch_settings=batch_settings)
