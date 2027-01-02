from django.apps import AppConfig


class ActivationCardsConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.activation_cards"
    verbose_name = "Santé activation cards"

    def ready(self):
        from apps.activation_cards import checks, retention  # noqa: F401  register the check and the rule
