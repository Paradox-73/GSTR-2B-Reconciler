"""Prometheus metrics (#66). Names and labels are what deploy/k8s-monitoring's dashboard queries.

The api serves them on GET /metrics, the worker on :9100 (api/worker.py). Both run one process,
so the default registry is enough. Labels stay low-cardinality: route templates, never raw paths.
"""
from prometheus_client import REGISTRY, Counter, Gauge, Histogram
from prometheus_client.core import GaugeMetricFamily

HTTP_REQUESTS = Counter("http_requests_total", "HTTP requests handled by the api",
                        ["method", "route", "status"])
HTTP_DURATION = Histogram("http_request_duration_seconds", "HTTP request duration", ["route"])

RUNS = Counter("reconcile_runs", "Reconciliation runs that finished", ["status"])
RUN_SECONDS = Histogram("reconcile_run_seconds", "Reconciliation run duration",
                        buckets=(0.25, 0.5, 1, 2, 5, 10, 30, 60, 120, 300, 600))
INVOICES = Counter("reconcile_invoices", "Reconciliation results by category", ["category"])
# Time from "run" being clicked to a worker starting it: the part of the wait CPU-based scaling
# doesn't see (#100)
QUEUE_WAIT = Histogram("reconcile_queue_wait_seconds", "Time a run waited for a worker",
                       buckets=(0.5, 1, 2, 5, 10, 30, 60, 120, 300, 600, 1800))

APP_INFO = Gauge("app_info", "Running app version (git sha baked into the image)", ["version"])
MODEL_VERSION = Gauge("model_version_info", "Model version this process scores with",
                      ["version"])


def set_model_version(version: str) -> None:
    # One series at a time, so count by (version) shows the swap instead of both versions
    MODEL_VERSION.clear()
    MODEL_VERSION.labels(version=version).set(1)


class QueueDepth:
    """reconcile_queue_depth, read from Redis on every scrape (one LLEN). Every api replica reports
    the same number, so the dashboard takes max(). Nothing is reported when Redis can't be
    reached: a failed scrape would hide every other metric too."""

    def __init__(self, queue: str, redis_url):
        self.queue, self.redis_url = queue, redis_url

    def collect(self):
        url = self.redis_url()
        if not url:
            return
        try:
            from redis import Redis
            from rq import Queue

            n = Queue(self.queue, connection=Redis.from_url(url, socket_timeout=1)).count
        except Exception:
            return
        g = GaugeMetricFamily("reconcile_queue_depth", "Runs waiting in Redis for a worker")
        g.add_metric([], n)
        yield g


_queue_depth = None


def register_queue_depth(queue: str, redis_url) -> None:
    global _queue_depth
    if _queue_depth is None:  # once per process, the app's lifespan can run more than once
        _queue_depth = QueueDepth(queue, redis_url)
        REGISTRY.register(_queue_depth)
