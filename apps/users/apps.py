from django.apps import AppConfig


class UsersConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.users"
    verbose_name = "Users & Auth"

    def ready(self):
        import apps.users.signals  # noqa: F401  (registers the signal handlers)
