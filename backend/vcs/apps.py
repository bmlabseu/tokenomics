from django.apps import AppConfig


class VcsConfig(AppConfig):
    name = "vcs"

    def ready(self) -> None:
        # Staging models live outside models.py; without this import they are
        # absent from the app registry and makemigrations would drop the table.
        from vcs import staging  # noqa: F401
