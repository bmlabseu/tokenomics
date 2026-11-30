from django.apps import AppConfig


class AnalyticsConfig(AppConfig):
    name = "analytics"

    def ready(self) -> None:
        # Importing registers the drf-spectacular authentication extensions.
        from common import schema  # noqa: F401
