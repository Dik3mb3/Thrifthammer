from django.apps import AppConfig


class GundamConfig(AppConfig):
    name = 'gundam'

    def ready(self):
        """Connect the price history signal when Django starts."""
        import gundam.signals  # noqa: F401 - imported for side effects (signal registration)
