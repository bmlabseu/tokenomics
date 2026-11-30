"""WSGI entrypoint.

Kept for management tooling and for running the product API separately from the
receiver. The OTLP views require ASGI -- do not serve them from here.
"""

import os

from django.core.wsgi import get_wsgi_application

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings.prod")

application = get_wsgi_application()
