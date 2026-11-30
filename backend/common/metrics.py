"""Prometheus metrics for Tokenomics's own ingest pipeline.

The two failure modes that cost a paying tenant money -- the writer dropping
batches and the Redis queue backing up -- used to produce only log lines
nobody was tailing. Pull-based Prometheus text, not an OTel SDK: the product
terminates OTLP itself, and a second OTel SDK instrumenting Tokenomics's own
process would be one more thing to configure and reason about for a signal
this small.

Every counter/gauge/histogram here is a module-level singleton, imported by
name (`from common.metrics import OTLP_EXPORTS_TOTAL`) rather than through
this module's own name -- `otlp/views.py` already defines view functions
called `metrics` and `logs`, and importing this module as a bare `metrics`
would silently shadow them.
"""

from __future__ import annotations

import os
from pathlib import Path

from django.conf import settings
from django.http import HttpRequest, HttpResponse
from django.views.decorators.cache import never_cache
from prometheus_client import (
    REGISTRY,
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    multiprocess,
    start_http_server,
)
from prometheus_client.exposition import CONTENT_TYPE_LATEST, generate_latest


def _ensure_multiproc_dir() -> None:
    """Create PROMETHEUS_MULTIPROC_DIR before any metric is touched.

    Only `web` (uvicorn `--workers N`) sets this environment variable at
    container start -- prometheus_client picks multiprocess mode based on
    its presence the first time it is imported in a process, which is why
    this reads `os.environ` directly rather than a Django setting: the
    variable has to exist before Python even starts for that check to see
    it. Absent (writer, worker, beat, `manage.py runserver`), this is a
    no-op and every metric here uses the plain in-memory registry, which is
    exactly what `start_http_server` in the writer already reads correctly.

    Failing to create the directory must not fall back to single-process
    mode silently: that would make one worker's counters vanish from the
    scrape with no error anywhere, which is the "quietly incorrect numbers"
    class of bug this whole plan exists to prevent.
    """
    directory = os.environ.get("PROMETHEUS_MULTIPROC_DIR")
    if not directory:
        return
    try:
        Path(directory).mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise RuntimeError(
            f"PROMETHEUS_MULTIPROC_DIR={directory!r} is not writable by this "
            "process (see the Dockerfile's non-root `app` user, uid 10001). "
            "Refusing to silently fall back to single-process metrics, which "
            "would disagree with what the other worker processes report."
        ) from exc


_ensure_multiproc_dir()

# --- Receiver ----------------------------------------------------------------

OTLP_EXPORTS_TOTAL = Counter(
    "tokenomics_otlp_exports_total",
    "OTLP export requests handled by the receiver.",
    ["signal", "outcome"],
)
OTLP_RECORDS_TOTAL = Counter(
    "tokenomics_otlp_records_total",
    "Individual records (log events / metric points / spans) seen by the receiver.",
    ["signal", "outcome"],
)
OTLP_REQUEST_SECONDS = Histogram(
    "tokenomics_otlp_request_seconds",
    "Receiver wall time per export request.",
    ["signal"],
)

# --- Queue ---------------------------------------------------------------------

QUEUE_DEPTH = Gauge(
    "tokenomics_queue_depth",
    "Redis stream depth observed at the most recent publish.",
    ["stream"],
)

# --- Writer ----------------------------------------------------------------

WRITER_ROWS_TOTAL = Counter(
    "tokenomics_writer_rows_total",
    "Rows the writer has finished processing, by outcome.",
    ["stream", "outcome"],
)
WRITER_INSERT_SECONDS = Histogram(
    "tokenomics_writer_insert_seconds",
    "ClickHouse insert latency per attempt.",
    ["stream"],
)
WRITER_PENDING_ENTRIES = Gauge(
    "tokenomics_writer_pending_entries",
    "XPENDING summary count, sampled once per reclaim interval.",
    ["stream"],
)
WRITER_RECLAIMED_TOTAL = Counter(
    "tokenomics_writer_reclaimed_total",
    "Stream entries reclaimed from a dead consumer.",
    ["stream"],
)

# --- Celery ------------------------------------------------------------------

CELERY_TASK_FAILURES_TOTAL = Counter(
    "tokenomics_celery_task_failures_total",
    "Celery task failures, by task name.",
    ["task"],
)


@never_cache
def metrics_view(request: HttpRequest) -> HttpResponse:
    """Prometheus text exposition.

    Unauthenticated by design -- a Prometheus scraper does not carry a
    tenant's ingest key or a session cookie -- and mounted at `/metrics`,
    not under `/api/v1/`, so it is never in scope of nginx's `/api/` proxy
    (see `web/nginx.conf`). This must stay off the public ingress: scrape
    the container port directly, never the public origin.
    """
    if not settings.METRICS_ENABLED:
        return HttpResponse(status=404)

    if os.environ.get("PROMETHEUS_MULTIPROC_DIR"):
        registry = CollectorRegistry()
        multiprocess.MultiProcessCollector(registry)
    else:
        registry = REGISTRY
    return HttpResponse(generate_latest(registry), content_type=CONTENT_TYPE_LATEST)


def start_metrics_server(port: int) -> int:
    """Serve this process's own metrics on `port`. Returns the bound port.

    Each writer is a management command with no other HTTP surface. Pushing
    counters through Redis would make Redis a dependency of observability
    during exactly the outage where Redis is the thing under pressure, and a
    pushgateway is one more process to run; a per-container scrape port is
    what compose/Kubernetes already expect from a long-running worker.

    `port=0` binds an OS-assigned free port -- ordinary socket semantics,
    used by tests to avoid clashing on a fixed port. That is a different
    thing from `settings.WRITER_METRICS_PORT == 0`, which the caller treats
    as "do not call this at all" to disable the server entirely.
    """
    server, _thread = start_http_server(port)
    return server.server_port
