from django.apps import AppConfig


class OnboardingConfig(AppConfig):
    name = "onboarding"

    def ready(self) -> None:
        # accounts.invites carries a model but is not accounts/models.py, so
        # nothing else imports it early enough for the app registry to see it.
        from accounts import invites  # noqa: F401
