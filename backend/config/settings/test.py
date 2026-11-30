"""Test settings."""

import os

os.environ.setdefault("DJANGO_SECRET_KEY", "test-only-not-a-real-secret")
os.environ.setdefault(
    "DATABASE_URL", "postgres://tokenomics:tokenomics@localhost:5432/tokenomics_test"
)
os.environ.setdefault("REDIS_URL", "redis://localhost:6379/1")

# The base default is the compose service name, which does not resolve on a
# host. `make test` exports localhost; a bare `pytest` did not, so the
# clickhouse-marked tests skipped in silence and the unmarked ones that reach
# ClickHouse failed on DNS rather than on what they test.
os.environ.setdefault("CLICKHOUSE_HOST", "localhost")
os.environ.setdefault("CLICKHOUSE_USER", "tokenomics")
os.environ.setdefault("CLICKHOUSE_PASSWORD", "tokenomics")

from .base import *

DEBUG = False
ALLOWED_HOSTS = ["*"]
SESSION_COOKIE_SECURE = False
CSRF_COOKIE_SECURE = False

# Fast and deterministic.
PASSWORD_HASHERS = ["django.contrib.auth.hashers.MD5PasswordHasher"]
CELERY_TASK_ALWAYS_EAGER = True
EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
ACCOUNT_EMAIL_VERIFICATION = "none"

CACHES = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}

# base.py's manifest storage needs `collectstatic` to have already run and
# produced staticfiles.json, which no test environment does. Every test suite
# ran fine without this until the first test rendered an admin template --
# `{% static %}` in admin/base.html raised ValueError: Missing staticfiles
# manifest entry, which is a test-environment gap, not a bug in what was being
# tested. Plain, unhashed storage needs nothing pre-built.
STORAGES = {
    **STORAGES,
    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
}

# Rates stay declared but effectively unlimited. Emptying the dict is not the
# same as disabling throttling: ScopedRateThrottle raises ImproperlyConfigured
# for a scope with no rate, so a view declaring `throttle_scope` would 500 in
# tests and pass in production.
REST_FRAMEWORK = {
    **REST_FRAMEWORK,
    "DEFAULT_THROTTLE_RATES": dict.fromkeys(REST_FRAMEWORK["DEFAULT_THROTTLE_RATES"], "100000/min"),
}

LOGGING["root"]["level"] = "ERROR"
