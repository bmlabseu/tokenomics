"""App config for billing. Core: see the package docstring."""

from django.apps import AppConfig


class BillingConfig(AppConfig):
    name = "billing"

    def ready(self) -> None:
        import features

        from billing.features import BillingFeatureHandler

        features.add_handler(BillingFeatureHandler())
