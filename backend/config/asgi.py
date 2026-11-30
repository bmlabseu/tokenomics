"""ASGI entrypoint.

Production must run ASGI: the OTLP receiver views are async, and under WSGI each
export would occupy a worker for the duration of a Redis round trip. DRF's
synchronous stack coexists fine under ASGI.
"""

import os

from django.core.asgi import get_asgi_application

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings.prod")

application = get_asgi_application()
