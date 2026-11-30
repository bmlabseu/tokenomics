from django.apps import AppConfig


class ConnectorsConfig(AppConfig):
    name = "connectors"

    def ready(self) -> None:
        # The LiteLLM and generic connectors keep their models next to their
        # code, so nothing else imports them early enough for the app registry
        # to see them.
        # `providers` is imported for its side effect too: a provider registers
        # itself in `BaseProvider.__init_subclass__`, so a process that never
        # imports the package -- the web tier, a Celery worker -- would report
        # no providers at all. The tests never noticed because each provider's
        # test module imports the module it tests.
        from connectors import agent_spend, generic, litellm, providers  # noqa: F401
