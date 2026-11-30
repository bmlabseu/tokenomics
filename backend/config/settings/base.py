"""Shared Django settings.

Everything configurable is an environment variable with a safe default, so the
same image runs on a Hetzner VM under Compose and on AWS without code changes.
No cloud-specific SDKs anywhere in the application layer.
"""

from __future__ import annotations

import base64
import binascii
import logging
from pathlib import Path

import environ
from django.core.exceptions import ImproperlyConfigured

BASE_DIR = Path(__file__).resolve().parent.parent.parent

env = environ.Env(
    DEBUG=(bool, False),
    ALLOWED_HOSTS=(list, []),
    CSRF_TRUSTED_ORIGINS=(list, []),
    CORS_ALLOWED_ORIGINS=(list, []),
)

SECRET_KEY = env("DJANGO_SECRET_KEY")
DEBUG = env("DEBUG")
ALLOWED_HOSTS = env("ALLOWED_HOSTS")

# --------------------------------------------------------------------------
# Applications
# --------------------------------------------------------------------------

DJANGO_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "django.contrib.postgres",
]

THIRD_PARTY_APPS = [
    "rest_framework",
    "drf_spectacular",
    "django_celery_beat",
    "allauth",
    "allauth.account",
    "allauth.mfa",
    "allauth.socialaccount",
    "allauth.socialaccount.providers.google",
    "allauth.socialaccount.providers.microsoft",
]

LOCAL_APPS = [
    "accounts",
    # AppConfig path so tenants.apps.ready() runs and registers the signal that
    # guarantees every tenant has a DataPolicy.
    "tenants.apps.TenantsConfig",
    "ingest",
    "otlp",
    "vcs",
    "identity",
    "attribution",
    "analytics",
    "focus",
    "connectors",
    "pricing",
    "quota",
    "onboarding",
    "audit",
    "notifications",
    "recommendations",
    "billing",
]

INSTALLED_APPS = DJANGO_APPS + THIRD_PARTY_APPS + LOCAL_APPS

# --------------------------------------------------------------------------
# Plugins
# --------------------------------------------------------------------------
# Any installed distribution declaring an `tokenomics.plugin` entry point is added to
# INSTALLED_APPS. Nothing in this repository names a commercial plugin -- Tokenomics
# Cloud integrates by being pip-installed, and adds no files here.
#
# pretix's mechanism, which is the closest precedent to this situation: AGPL
# Django core, separate commercial hosted product, plugins as ordinary apps.
from plugins import discover_plugin_modules  # noqa: E402

TOKENOMICS_PLUGINS = discover_plugin_modules(
    exclude=set(filter(None, env.list("TOKENOMICS_PLUGINS_EXCLUDE", default=[])))
)
INSTALLED_APPS += TOKENOMICS_PLUGINS

# --------------------------------------------------------------------------
# Feature flags
# --------------------------------------------------------------------------
# Every flag core knows about, including ones only a commercial plugin
# implements. A flag declared here and left False is how the open build renders
# an honest "available on Tokenomics Cloud" affordance instead of hiding the feature.
#
# A plugin overrides these by installing a handler (see backend/features).
TOKENOMICS_FEATURES = {
    # --- organisation identity: Tokenomics Cloud ---
    "organizations:sso": False,
    "organizations:sso-enforce": False,
    "organizations:scim": False,
    "organizations:audit-log": False,
    "organizations:domain-capture": False,
    # --- operational: Tokenomics Cloud ---
    "organizations:extended-retention": False,
    "organizations:white-label": False,
    # --- open, on by default ---
    # The weekly digest and budget alerts (backend/notifications) are core,
    # not a cloud-only surface -- this only gates the beat *schedule*, so a
    # tenant that never configures a notification target still gets nothing
    # sent, and self-hosted operators do not need a plugin installed to use it.
    "organizations:scheduled-reports": True,
    # Cost recommendations (backend/recommendations) are core, like the
    # notifications above -- this only gates the weekly delivery *task*
    # (`recommendations.tasks.deliver_new_recommendations`), never the panel
    # itself. The attribution/measurement engine has to stay open and
    # inspectable per CLAUDE.md's open-core boundary; a tenant with the flag
    # off simply gets no email about findings it can already see in the app.
    "organizations:recommendations": True,
    "organizations:social-login": True,
    "organizations:api-keys": True,
    "organizations:multi-repo": True,
}

MIDDLEWARE = [
    # First, so even a request rejected by every middleware after it (a bad
    # CSRF token, a security redirect) is still correlatable in the logs.
    "common.request_id.RequestIdMiddleware",
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "allauth.account.middleware.AccountMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    # After AuthenticationMiddleware (needs request.user) and before the
    # tenant resolver: an idle-timed-out or over-14-days session should
    # already be flushed by the time anything downstream decides what the
    # caller may see.
    "accounts.middleware.SessionIdleTimeoutMiddleware",
    # Resolves {tenant_slug} from the URL against the caller's memberships and
    # attaches request.tenant / request.membership. 404s (never 403s) on a miss
    # so an unauthorised tenant slug is indistinguishable from a nonexistent one.
    "accounts.middleware.TenantMiddleware",
]

ROOT_URLCONF = "config.urls"
ASGI_APPLICATION = "config.asgi.application"
WSGI_APPLICATION = "config.wsgi.application"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

# --------------------------------------------------------------------------
# Data stores
# --------------------------------------------------------------------------

DATABASES = {"default": env.db("DATABASE_URL")}
DATABASES["default"]["CONN_MAX_AGE"] = env.int("DB_CONN_MAX_AGE", 60)
DATABASES["default"]["ATOMIC_REQUESTS"] = False

REDIS_URL = env("REDIS_URL")

CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.redis.RedisCache",
        "LOCATION": REDIS_URL,
        "KEY_PREFIX": "tokenomics",
    }
}

# ClickHouse is not a Django database -- it is queried through
# analytics.queries, never through the ORM.
CLICKHOUSE_HOST = env("CLICKHOUSE_HOST", default="clickhouse")
CLICKHOUSE_PORT = env.int("CLICKHOUSE_PORT", default=8123)
CLICKHOUSE_USER = env("CLICKHOUSE_USER", default="tokenomics")
CLICKHOUSE_PASSWORD = env("CLICKHOUSE_PASSWORD", default="")
CLICKHOUSE_DATABASE = env("CLICKHOUSE_DATABASE", default="tokenomics")
# A least-privilege user for the read path (analytics.guard.TenantQuery),
# distinct from the writer credential above. Both default to empty -- unset
# means "no separate read user provisioned", and analytics.guard falls back
# to the writer credential rather than refusing to serve reads, since a
# self-hosted deployment that has not run the docs/clickhouse-production.md
# provisioning step must still work. See that doc for the CREATE USER
# statement `deploy/clickhouse/prod-users.xml`'s `tokenomics_read` profile expects.
CLICKHOUSE_READ_USER = env("CLICKHOUSE_READ_USER", default="")
CLICKHOUSE_READ_PASSWORD = env("CLICKHOUSE_READ_PASSWORD", default="")

# --------------------------------------------------------------------------
# Auth
# --------------------------------------------------------------------------

# Declared before the first migration on purpose. Swapping AUTH_USER_MODEL
# afterwards is a multi-day migration.
AUTH_USER_MODEL = "accounts.User"

AUTHENTICATION_BACKENDS = [
    "django.contrib.auth.backends.ModelBackend",
    "allauth.account.auth_backends.AuthenticationBackend",
]

# Core's User has no username field; allauth's default of "username" makes
# every first-time social/SSO signup crash in perform_login. Found by the
# overlay's SAML work, but it bites plain Google/Microsoft logins too.
ACCOUNT_USER_MODEL_USERNAME_FIELD = None
ACCOUNT_LOGIN_METHODS = {"email"}
ACCOUNT_SIGNUP_FIELDS = ["email*", "password1*", "password2*"]
ACCOUNT_EMAIL_VERIFICATION = "mandatory"

# The address our own verification and invitation mail comes from. Real in
# every environment (not just prod): the console/locmem backends used in dev
# and test still read this, and Django's own fallback ("webmaster@localhost")
# is not a from-address anyone should see in a screenshot.
DEFAULT_FROM_EMAIL = env("DEFAULT_FROM_EMAIL", default="Tokenomics <no-reply@tokenomics.example>")
ACCOUNT_UNIQUE_EMAIL = True
SOCIALACCOUNT_EMAIL_AUTHENTICATION = True
SOCIALACCOUNT_EMAIL_AUTHENTICATION_AUTO_CONNECT = True

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {
        "NAME": "django.contrib.auth.password_validation.MinimumLengthValidator",
        "OPTIONS": {"min_length": 12},
    },
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

# Session cookies, not JWT. The SPA is served from the same registrable domain,
# so a same-site cookie needs no CORS credentials dance -- and revocation,
# lapsed plans and erasure requests all become a row update rather than a
# token-revocation list.
SESSION_ENGINE = "django.contrib.sessions.backends.cached_db"
SESSION_COOKIE_NAME = "tokenomics_session"
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Lax"
SESSION_COOKIE_AGE = 60 * 60 * 24 * 14
# The cookie's own expiry keeps sliding on every request -- the real 2h-idle
# / 14d-absolute enforcement is accounts.middleware.SessionIdleTimeoutMiddleware,
# which flushes the session server-side the moment either clock runs out
# rather than waiting for the browser to notice a stale cookie.
SESSION_SAVE_EVERY_REQUEST = True

CSRF_COOKIE_SAMESITE = "Lax"
CSRF_COOKIE_HTTPONLY = False  # the SPA must read it to set X-CSRFToken
CSRF_TRUSTED_ORIGINS = env("CSRF_TRUSTED_ORIGINS")
CSRF_HEADER_NAME = "HTTP_X_CSRFTOKEN"

# --------------------------------------------------------------------------
# DRF
# --------------------------------------------------------------------------

REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": [
        "rest_framework.authentication.SessionAuthentication",
        "accounts.authentication.ReadApiKeyAuthentication",
    ],
    "DEFAULT_PERMISSION_CLASSES": ["rest_framework.permissions.IsAuthenticated"],
    "DEFAULT_SCHEMA_CLASS": "drf_spectacular.openapi.AutoSchema",
    "DEFAULT_THROTTLE_CLASSES": ["rest_framework.throttling.ScopedRateThrottle"],
    "DEFAULT_THROTTLE_RATES": {
        # A courtesy layer only -- DRF documents throttling as "not a security
        # measure". Real protection is the per-tenant ClickHouse concurrency
        # semaphore in analytics.guard.
        "analytics": "300/min",
        "settings_write": "30/min",
        "export": "5/min",
        "ingest": "600/min",
        "auth": "20/min",
    },
    "EXCEPTION_HANDLER": "common.exceptions.handler",
    "UNAUTHENTICATED_USER": "django.contrib.auth.models.AnonymousUser",
}

SPECTACULAR_SETTINGS = {
    "TITLE": "Tokenomics API",
    "VERSION": "1.0.0",
    "SERVE_INCLUDE_SCHEMA": False,
    # The SPA's types are generated from this schema and a CI job fails on diff,
    # so a backend change cannot silently break the frontend.
    "COMPONENT_SPLIT_REQUEST": True,
    "SCHEMA_PATH_PREFIX": "/api/v1",
}

# --------------------------------------------------------------------------
# Celery
# --------------------------------------------------------------------------

CELERY_BROKER_URL = REDIS_URL
CELERY_RESULT_BACKEND = None  # fire-and-forget; nothing polls task results
CELERY_TASK_ACKS_LATE = True
CELERY_TASK_REJECT_ON_WORKER_LOST = True
CELERY_WORKER_PREFETCH_MULTIPLIER = 1
CELERY_TASK_TIME_LIMIT = 600
CELERY_TASK_SOFT_TIME_LIMIT = 540
CELERY_BEAT_SCHEDULER = "django_celery_beat.schedulers:DatabaseScheduler"
CELERY_TASK_DEFAULT_QUEUE = "default"
# VCS work is serialised per installation elsewhere; these queues let us scale
# ingest-adjacent work separately from long backfills.
CELERY_TASK_ROUTES = {
    "vcs.tasks.backfill_*": {"queue": "backfill"},
    "vcs.tasks.*": {"queue": "vcs"},
    "identity.tasks.*": {"queue": "identity"},
}

# --------------------------------------------------------------------------
# Ingest
# --------------------------------------------------------------------------

# Depth at which the OTLP receiver starts shedding with 503 + Retry-After.
# The exporter retries, so laptops hold their own buffer rather than us
# losing data silently.
OTLP_QUEUE_MAX_DEPTH = env.int("OTLP_QUEUE_MAX_DEPTH", default=2_000_000)
OTLP_MAX_BODY_BYTES = env.int("OTLP_MAX_BODY_BYTES", default=4 * 1024 * 1024)
OTLP_MAX_DECOMPRESSED_BYTES = env.int("OTLP_MAX_DECOMPRESSED_BYTES", default=32 * 1024 * 1024)

# Fraction of accepted exports that get one INFO line on the `otlp.ingest`
# logger (not `otlp.views`, which stays at WARNING -- see LOGGING below).
# 1.0 would drown everything else on the highest-traffic surface in the app;
# 0 turns the sample off entirely without touching call sites.
OTLP_LOG_SAMPLE_RATE = env.float("OTLP_LOG_SAMPLE_RATE", default=0.01)

# --------------------------------------------------------------------------
# Metrics
# --------------------------------------------------------------------------

# Serves Prometheus text at /metrics (common.metrics.metrics_view). False
# hides the endpoint entirely (404) rather than emptying it -- an operator
# who deliberately disabled it should see that clearly rather than an
# always-empty scrape that looks like a misconfigured Prometheus job.
METRICS_ENABLED = env.bool("METRICS_ENABLED", default=True)

# The writer is a management command with no other HTTP surface; each one
# serves its own metrics on this port via common.metrics.start_metrics_server.
# 0 disables it -- a deployment that scrapes some other way should not be
# forced to open a port nothing reads.
WRITER_METRICS_PORT = env.int("WRITER_METRICS_PORT", default=9101)

# Django only enforces this on form parsing, not raw body reads, but it is the
# one framework-level ceiling that exists for a bare-Django deployment. The
# OTLP receiver has its own 4 MB cap above, and nginx caps proxied bodies at
# 32 MB (web/nginx.conf) -- but only when traffic goes through nginx, which
# publishing the API port directly lets a caller skip.
DATA_UPLOAD_MAX_MEMORY_SIZE = env.int("DATA_UPLOAD_MAX_MEMORY_SIZE", default=8 * 1024 * 1024)

# Max in-flight analytical queries per tenant. Guards against one customer with
# a 400-day dashboard on auto-refresh starving everyone else's ClickHouse.
ANALYTICS_MAX_CONCURRENT_PER_TENANT = env.int("ANALYTICS_MAX_CONCURRENT_PER_TENANT", default=4)

# --------------------------------------------------------------------------
# Attribution
# --------------------------------------------------------------------------

# Days after a period ends before the monthly close stops treating a recently
# active session as a sign that more data is still arriving (attribution/close.py).
# Days, not hours: a laptop can sit asleep over a weekend and only phone home
# once it wakes.
ATTRIBUTION_CLOSE_GRACE_DAYS = env.int("ATTRIBUTION_CLOSE_GRACE_DAYS", default=5)

# --------------------------------------------------------------------------
# Integrations
# --------------------------------------------------------------------------

GITHUB_APP_ID = env("GITHUB_APP_ID", default="")
GITHUB_APP_SLUG = env("GITHUB_APP_SLUG", default="")

# The App's private key is a multi-line PEM, which does not survive a `.env`
# file or a compose `environment:` block intact -- both flatten real newlines,
# and an operator is left with either literal "\n" sequences (which
# `vcs.github_app` already undoes) or a value they cannot express at all in a
# single env var without escaping errors that only surface as an
# unparseable-key crash at first use. GITHUB_APP_PRIVATE_KEY_B64 -- the whole
# PEM, base64-encoded, one line, no escaping -- sidesteps that; the bare
# unencoded var stays for anyone who prefers a Docker secret or a mounted file
# read into it by their own entrypoint. Setting both is refused rather than
# silently preferring one: two different keys configured at once is exactly
# the kind of thing that authenticates against the wrong App for months.
GITHUB_APP_PRIVATE_KEY = env("GITHUB_APP_PRIVATE_KEY", default="")
GITHUB_APP_PRIVATE_KEY_B64 = env("GITHUB_APP_PRIVATE_KEY_B64", default="")
if GITHUB_APP_PRIVATE_KEY and GITHUB_APP_PRIVATE_KEY_B64:
    raise ImproperlyConfigured(
        "Set only one of GITHUB_APP_PRIVATE_KEY or GITHUB_APP_PRIVATE_KEY_B64, not both."
    )
if GITHUB_APP_PRIVATE_KEY_B64:
    try:
        GITHUB_APP_PRIVATE_KEY = base64.b64decode(GITHUB_APP_PRIVATE_KEY_B64).decode()
    except (binascii.Error, UnicodeDecodeError) as exc:
        raise ImproperlyConfigured(
            "GITHUB_APP_PRIVATE_KEY_B64 is not valid base64-encoded UTF-8."
        ) from exc

GITHUB_WEBHOOK_SECRET = env("GITHUB_WEBHOOK_SECRET", default="")

GITLAB_OAUTH_CLIENT_ID = env("GITLAB_OAUTH_CLIENT_ID", default="")
GITLAB_OAUTH_CLIENT_SECRET = env("GITLAB_OAUTH_CLIENT_SECRET", default="")

# Envelope key for AnthropicConnection.admin_key_encrypted and friends.
# Rotation is designed in from the start: keys are a list, the first encrypts,
# all of them decrypt.
CRYPTOGRAPHY_KEYS = env.list("CRYPTOGRAPHY_KEYS", default=[])

PUBLIC_BASE_URL = env("PUBLIC_BASE_URL", default="http://localhost:8000")

# What "Connect GitHub" in the SPA opens, and what an operator pastes into the
# GitHub App's own "Setup URL" field. Derived, not configured separately: the
# slug already has to match the App GITHUB_APP_ID names, so a second,
# independent URL setting would be one more place the two can drift apart.
GITHUB_APP_INSTALL_URL = (
    f"https://github.com/apps/{GITHUB_APP_SLUG}/installations/new" if GITHUB_APP_SLUG else ""
)

# --------------------------------------------------------------------------
# i18n / static
# --------------------------------------------------------------------------

LANGUAGE_CODE = "en-gb"
TIME_ZONE = "UTC"  # storage is always UTC; display timezone is per tenant
USE_I18N = True
USE_TZ = True

STATIC_URL = "/static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage"},
}

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# --------------------------------------------------------------------------
# Logging
# --------------------------------------------------------------------------

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "filters": {
        # The OTLP decoder strips prompt and command content before storage, but
        # an exception traceback carrying a request body would put it straight
        # into the logs. Scrub on the way out too.
        "scrub_pii": {"()": "common.logging.PiiScrubFilter"},
    },
    "formatters": {
        "json": {"()": "common.logging.JsonFormatter"},
    },
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "formatter": "json",
            "filters": ["scrub_pii"],
        },
    },
    "root": {"handlers": ["console"], "level": env("LOG_LEVEL", default="INFO")},
    "loggers": {
        "django.db.backends": {"level": "WARNING", "propagate": True},
        # The receiver is the highest-traffic surface; per-request logs would
        # drown everything else.
        "otlp.views": {"level": "WARNING", "propagate": True},
    },
}

# --------------------------------------------------------------------------
# Error reporting (optional)
# --------------------------------------------------------------------------

# Unset by default -- self-hosters may not want a third-party error sink, and
# the metrics above already carry the failure counts either way. Setting this
# turns ERROR-level log records and unhandled exceptions into Sentry events.
SENTRY_DSN = env("SENTRY_DSN", default="")
if SENTRY_DSN:
    import sentry_sdk
    from sentry_sdk.integrations.celery import CeleryIntegration
    from sentry_sdk.integrations.django import DjangoIntegration
    from sentry_sdk.integrations.logging import LoggingIntegration

    import common.logging

    sentry_sdk.init(
        dsn=SENTRY_DSN,
        integrations=[
            DjangoIntegration(),
            CeleryIntegration(),
            LoggingIntegration(level=None, event_level=logging.ERROR),
        ],
        send_default_pii=False,  # invariant 9: no prompt/code content, and no emails
        traces_sample_rate=0.0,
        environment=env("SENTRY_ENVIRONMENT", default="self-hosted"),
        # Reuse the PII scrubber on message/exception strings.
        before_send=common.logging.scrub_event,
    )
