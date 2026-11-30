"""Local development settings."""

from .base import *
from .base import env

DEBUG = True
ALLOWED_HOSTS = ["*"]

# :8080 is where `make stack` serves the SPA through nginx. Without it every
# POST from the dockerised dashboard fails CSRF origin checking.
CSRF_TRUSTED_ORIGINS = env(
    "CSRF_TRUSTED_ORIGINS",
    default=[
        "http://localhost:5173",
        "http://localhost:8000",
        "http://127.0.0.1:8000",
        "http://localhost:8080",
        "http://127.0.0.1:8080",
    ],
)

# The Vite dev server runs on a different port, so the session cookie needs
# cross-origin credentials in dev only. In production the SPA is served from the
# same origin and none of this applies.
CORS_ALLOWED_ORIGINS = ["http://localhost:5173"]
CORS_ALLOW_CREDENTIALS = True

SESSION_COOKIE_SECURE = False
CSRF_COOKIE_SECURE = False

EMAIL_BACKEND = "django.core.mail.backends.console.EmailBackend"
ACCOUNT_EMAIL_VERIFICATION = "none"

SPECTACULAR_SETTINGS["SERVE_INCLUDE_SCHEMA"] = True
