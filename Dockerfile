# syntax=docker/dockerfile:1

FROM python:3.15-slim AS base
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

FROM base AS deps
WORKDIR /build
RUN pip install --no-cache-dir uv
COPY pyproject.toml ./
# Resolve into a virtualenv the runtime stage copies wholesale, so the final
# image carries no build toolchain.
RUN uv venv /opt/venv && VIRTUAL_ENV=/opt/venv uv pip install -r pyproject.toml

FROM base AS runtime
ENV PATH="/opt/venv/bin:$PATH" \
    DJANGO_SETTINGS_MODULE=config.settings.prod

RUN apt-get update \
 && apt-get install -y --no-install-recommends curl \
 && rm -rf /var/lib/apt/lists/* \
 && useradd --create-home --uid 10001 app

COPY --from=deps /opt/venv /opt/venv

WORKDIR /app
COPY --chown=app:app backend/ /app/
# common.version reads this at runtime for /api/v1/health -- the image only
# ships backend/, not the repository root pyproject.toml lives at in a
# checkout, so it has to be copied in explicitly rather than found by
# relative path alone.
COPY --chown=app:app pyproject.toml /app/pyproject.toml
# Shipped to customer machines via the plugin marketplace, but kept in the image
# so the onboarding endpoint can serve the current version.
COPY --chown=app:app agent/ /opt/agent/
# ch_migrations resolves this as parents[2] of the analytics package, which is
# `/clickhouse` once backend/ lives at /app. Without it `ch_migrate` finds no
# migrations and the fact store is never created.
COPY --chown=app:app clickhouse/ /clickhouse/

# Whitenoise serves from STATIC_ROOT with a manifest, so the admin has no CSS
# unless this ran. Build time, not start time: it is the same for every replica.
RUN DJANGO_SECRET_KEY=build-only-not-used-at-runtime \
    DATABASE_URL=postgres://build:build@127.0.0.1:5432/build \
    REDIS_URL=redis://127.0.0.1:6379/0 \
    python manage.py collectstatic --noinput \
 && chown -R app:app /app/staticfiles

# `docker run tokenomics migrate` applies both stores and exits. It is a job, not a
# startup step: run from every web replica, N processes race on the same lock.
COPY --chmod=0755 <<'EOF' /usr/local/bin/tokenomics-entrypoint
#!/bin/sh
set -e
if [ "$1" = "migrate" ]; then
  python manage.py migrate --noinput
  python manage.py ch_migrate
  # The writer XREADGROUPs a group the receiver only creates on first export,
  # so on a fresh install it crash-loops on NOGROUP until someone sends data.
  python -c 'import asyncio, django; django.setup(); from otlp.queue import ensure_groups; asyncio.run(ensure_groups())'
  exit 0
fi
exec "$@"
EOF

USER app
EXPOSE 8000

# 127.0.0.1, not localhost: containers here have no IPv6, uvicorn binds 0.0.0.0,
# and `localhost` resolves to ::1 first.
# X-Forwarded-Proto so SECURE_SSL_REDIRECT does not turn the probe into a 301
# that curl reports as success without ever reaching the view.
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD curl -fsS -H 'X-Forwarded-Proto: https' http://127.0.0.1:8000/api/v1/health || exit 1

ENTRYPOINT ["/usr/local/bin/tokenomics-entrypoint"]
CMD ["uvicorn", "config.asgi:application", "--host", "0.0.0.0", "--port", "8000"]
