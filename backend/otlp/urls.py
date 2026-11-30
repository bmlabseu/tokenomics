"""OTLP routes.

The standard `/v1/{signal}` paths are what an OTLP exporter appends to
OTEL_EXPORTER_OTLP_ENDPOINT, so serving them means a customer can set one
endpoint variable and be done. The `/api/v1/otlp/...` aliases exist for
customers who front us with their own gateway and need a path prefix they can
route on.
"""

from django.urls import path

from otlp import views

urlpatterns = [
    path("v1/logs", views.logs, name="otlp-logs"),
    path("v1/metrics", views.metrics, name="otlp-metrics"),
    path("v1/traces", views.traces, name="otlp-traces"),
    path("api/v1/otlp/logs", views.logs),
    path("api/v1/otlp/metrics", views.metrics),
    path("api/v1/otlp/traces", views.traces),
]
