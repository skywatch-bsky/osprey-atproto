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

        self.shield_evaluations = Counter(
            name='shield_evaluations',
            namespace=NAMESPACE,
            documentation='ShieldEvaluate executions by outcome (score or skip reason)',
            labelnames=['outcome'],
        )

        self.shield_inference_outcomes = Counter(
            name='shield_inference_outcomes',
            namespace=NAMESPACE,
            documentation='Shield inference HTTP round-trip outcomes by category',
            labelnames=['outcome'],
        )

        self.shield_inference_in_flight = Gauge(
            name='shield_inference_in_flight',
            namespace=NAMESPACE,
            documentation='Shield inference requests currently in flight',
        )

        self.shield_inference_in_flight_high_water = Gauge(
            name='shield_inference_in_flight_high_water',
            namespace=NAMESPACE,
            documentation='Maximum concurrent shield inference requests observed',
        )

        self.shield_document_chars = Histogram(
            name='shield_document_chars',
            namespace=NAMESPACE,
            buckets=(
                64,
                128,
                256,
                512,
                1024,
                2048,
                4096,
                8192,
            ),
            documentation='Character count of documents sent to shield inference',
        )

        self.shield_inference_duration = Histogram(
            name='shield_inference_duration_seconds',
            namespace=NAMESPACE,
            buckets=(
                0.01,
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
            documentation='Shield inference HTTP round-trip duration (seconds)',
        )

        self.shield_score = Histogram(
            name='shield_score',
            namespace=NAMESPACE,
            buckets=(0.05, 0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.85, 0.9, 0.95),
            documentation='Shield scores returned by ShieldEvaluate (exact yes-probability in exact mode, approximate in topk mode)',
        )

        self.spam_title_evaluations = Counter(
            name='spam_title_evaluations',
            namespace=NAMESPACE,
            documentation='SkywatchSpamTitleScore executions by outcome (score or skip/failure reason)',
            labelnames=['outcome'],
        )

        self.spam_title_score = Histogram(
            name='spam_title_score',
            namespace=NAMESPACE,
            buckets=(0.05, 0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.85, 0.9, 0.95),
            documentation='Spam probabilities returned by SkywatchSpamTitleScore (same buckets as shield_score for comparable dashboards)',
        )

        self.spam_title_inference_duration_seconds = Histogram(
            name='spam_title_inference_duration_seconds',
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
            ),
            documentation='Local spam title CPU inference duration (seconds)',
        )

        self.spam_title_model_loaded = Gauge(
            name='spam_title_model_loaded',
            namespace=NAMESPACE,
            documentation='Whether the local spam title model is loaded in this worker process (1) or not (0)',
        )

        self.hate_score_evaluations = Counter(
            name='hate_score_evaluations',
            namespace=NAMESPACE,
            documentation='SkywatchHateScore executions by outcome (score or skip/failure reason)',
            labelnames=['outcome'],
        )

        self.hate_score = Histogram(
            name='hate_score',
            namespace=NAMESPACE,
            buckets=(0.05, 0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.85, 0.9, 0.95),
            documentation='P(hate) returned by SkywatchHateScore (same buckets as shield_score for comparable dashboards)',
        )

        self.hate_score_inference_duration_seconds = Histogram(
            name='hate_score_inference_duration_seconds',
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
            ),
            documentation='Local hate speech CPU inference duration (seconds)',
        )

        self.hate_score_model_loaded = Gauge(
            name='hate_score_model_loaded',
            namespace=NAMESPACE,
            documentation='Whether the local hate model is loaded in this worker process (1) or not (0)',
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

        self.pii_score_evaluations = Counter(
            name='pii_score_evaluations',
            namespace=NAMESPACE,
            documentation='SkywatchPiiScore executions by outcome (score or skip/failure reason)',
            labelnames=['outcome'],
        )

        self.pii_score = Histogram(
            name='pii_score',
            namespace=NAMESPACE,
            buckets=(0.05, 0.1, 0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 0.85, 0.9, 0.95),
            documentation='PII sigmoid score returned by SkywatchPiiScore, by score kind (asking/giving/off_platform; same buckets as hate_score for comparable dashboards)',
            labelnames=['kind'],
        )

        self.pii_score_inference_duration_seconds = Histogram(
            name='pii_score_inference_duration_seconds',
            namespace=NAMESPACE,
            buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0),
            documentation='Remote PII classifier HTTP round-trip duration (seconds)',
        )

        self._initialized = True

    def start_http(self, port: int, addr: str = '0.0.0.0'):
        logger.info(f'Starting Prometheus client on {addr}:{port}')
        start_http_server(port=port, addr=addr)
        logger.info(f'Prometheus client running on {addr}:{port}')


prom_metrics = PromMetrics()
