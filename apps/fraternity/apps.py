from django.apps import AppConfig


class FraternityConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.fraternity"
    verbose_name = "Fraternity portal"

    def ready(self):
        from apps.fraternity import checks  # noqa: F401  register the check
        from apps.fraternity import sms_recheck

        sms_recheck.register()  # asked before each bulk text of a fraternity site
