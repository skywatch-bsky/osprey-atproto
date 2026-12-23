# pattern: Imperative Shell
import logging

from prometheus_client import Counter, Gauge, Histogram, start_http_server

NAMESPACE = 'osprey'

logger = logging.getLogger(__name__)


class PromMetrics:
    _instance = None

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super().__new__(cls)
            cls._instance._initialized = False
        return cls._instance

    def __init__(self):
        if self._initialized:
            return

        self.events_processed = Counter(
            name='events_received',
            namespace=NAMESPACE,
            documentation='Number of requests received',
            labelnames=['action_name', 'status'],
        )

        self.labels_emitted = Counter(
            name='labels_emitted',
            namespace=NAMESPACE,
            documentation='Number of labels emitted to Ozone',
            labelnames=['label', 'status'],
        )

        self.tags_emitted = Counter(
            name='tags_emitted',
            namespace=NAMESPACE,
            documentation='Number of tags emitted to Ozone',
            labelnames=['tag', 'status'],
        )

        self.event_process_duration = Histogram(
            name='event_process_duration_seconds',
            namespace=NAMESPACE,
            buckets=(
                0.001,
                0.005,
                0.01,
                0.025,
                0.05,
                0.1,
                0.25,
                0.5,
                1.0,
                2.5,
                5.0,
                10.0,
            ),
            labelnames=['action_name', 'status'],
            documentation='Time taken to process an event',
        )

        self.clickhouse_inserts = Counter(
            name='clickhouse_inserts',
            namespace=NAMESPACE,
            documentation='Number of items inserted into Clickhouse',
            labelnames=['status'],
        )

        self.clickhouse_insert_duration = Histogram(
            name='clickhouse_insert_duration_seconds',
            namespace=NAMESPACE,
            buckets=(
                0.001,
                0.005,
                0.01,
                0.025,
                0.05,
                0.1,
                0.25,
                0.5,
                1.0,
                2.5,
                5.0,
                10.0,
            ),
            labelnames=['status'],
            documentation='Time taken to insert to Clickhouse',
        )

        self.classifier_evaluations = Counter(
            name='classifier_evaluations',
            namespace=NAMESPACE,
            documentation='ClassifierScore executions by classifier and outcome (score or skip/failure reason)',
            labelnames=['classifier', 'outcome'],
        )

        self.classifier_inference_outcomes = Counter(
            name='classifier_inference_outcomes',
            namespace=NAMESPACE,
            documentation='Classifier inference attempts by classified outcome (transport/HTTP/parse failures, breaker-state skips, internal timeouts)',
            labelnames=['classifier', 'outcome'],
        )

        self.classifier_score = Histogram(
            name='classifier_score',
            namespace=NAMESPACE,
            buckets=(0.05, 0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.85, 0.9, 0.95),
            documentation='Scores returned by ClassifierScore, by classifier and score kind (same buckets as the legacy hate_score/shield_score for comparable dashboards)',
            labelnames=['classifier', 'kind'],
        )

        self.classifier_inference_duration_seconds = Histogram(
            name='classifier_inference_duration_seconds',
            namespace=NAMESPACE,
            buckets=(
                0.005,
                0.01,
                0.025,
                0.05,
                0.1,
                0.25,
                0.5,
                1.0,
                2.5,
                5.0,
                10.0,
                30.0,
            ),
            documentation='Classifier inference duration (seconds): local CPU forward passes and remote round trips alike (bucket union of the legacy hate/spam and shield/pii families)',
            labelnames=['classifier'],
        )

        self.classifier_in_flight = Gauge(
            name='classifier_in_flight',
            namespace=NAMESPACE,
            documentation='Classifier inference requests currently in flight: request-level counts from the LLM backend tracker, dispatch-level counts around http/systemone evaluate() calls (approximates concurrent requests)',
            labelnames=['classifier'],
        )

        self.classifier_in_flight_high_water = Gauge(
            name='classifier_in_flight_high_water',
            namespace=NAMESPACE,
            documentation='Maximum concurrent classifier inference requests observed per classifier (LLM: request-level; http/systemone: dispatch-level)',
            labelnames=['classifier'],
        )

        self.classifier_model_loaded = Gauge(
            name='classifier_model_loaded',
            namespace=NAMESPACE,
            documentation='Whether a local classifier model is loaded in this worker process (1) or not (0), per classifier',
            labelnames=['classifier'],
        )

        self.lang_detect_evaluations = Counter(
            name='lang_detect_evaluations',
            namespace=NAMESPACE,
            documentation='SkywatchDetectLanguage executions by outcome (detected code or skip/failure reason)',
            labelnames=['outcome'],
        )

        self.lang_detect_inference_duration_seconds = Histogram(
            name='lang_detect_inference_duration_seconds',
            namespace=NAMESPACE,
            buckets=(0.0005, 0.001, 0.0025, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0),
            documentation='Local lingua language-detection CPU inference duration (seconds)',
        )

        self.lang_detect_confidence = Histogram(
            name='lang_detect_confidence',
            namespace=NAMESPACE,
            buckets=(0.05, 0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.85, 0.9, 0.95),
            documentation='Top-language confidence behind each threshold decision, hit or miss (same buckets as hate_score for comparable dashboards)',
        )

        self.lang_detect_model_loaded = Gauge(
            name='lang_detect_model_loaded',
            namespace=NAMESPACE,
            documentation='Whether the lingua language detector is loaded in this worker process (1) or not (0)',
        )

        self.lang_detect_results = Counter(
            name='lang_detect_results',
            namespace=NAMESPACE,
            documentation='Threshold decisions by detected ISO 639-1/639-3 language code (drift and threshold-tuning signal)',
            labelnames=['language'],
        )

        self._initialized = True

    def start_http(self, port: int, addr: str = '0.0.0.0'):
        logger.info(f'Starting Prometheus client on {addr}:{port}')
        start_http_server(port=port, addr=addr)
        logger.info(f'Prometheus client running on {addr}:{port}')


prom_metrics = PromMetrics()
