"""platform_limits context processor and the single TOURNAMENT_MIN_RATED_GAMES setting."""
from django.conf import settings
from django.test import RequestFactory, TestCase, override_settings

from apps.core.context_processors import platform_limits

PLAIN_STATIC = override_settings(
    STORAGES={
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    },
)

CUSTOM = dict(GUEST_TTL_DAYS=1, TOURNAMENT_MIN_RATED_GAMES=25)


def _limits():
    return platform_limits(RequestFactory().get("/"))


class PlatformLimitsTests(TestCase):
    def test_registered_in_template_settings(self):
        processors = settings.TEMPLATES[0]["OPTIONS"]["context_processors"]
        self.assertIn("apps.core.context_processors.platform_limits", processors)

    def test_default_settings_values(self):
        ctx = _limits()
        self.assertEqual(ctx, {"guest_ttl_days": 3, "tournament_min_rated_games": 30})

    @override_settings(**CUSTOM)
    def test_values_follow_settings(self):
        ctx = _limits()
        self.assertEqual(ctx, {"guest_ttl_days": 1, "tournament_min_rated_games": 25})


class TournamentGameCountSettingTests(TestCase):
    def test_the_requirement_follows_the_one_setting(self):
        from apps.users import rating_lock

        self.assertEqual(rating_lock.games_required(), settings.TOURNAMENT_MIN_RATED_GAMES)

    @override_settings(TOURNAMENT_MIN_RATED_GAMES=25)
    def test_changing_the_setting_changes_the_requirement(self):
        from apps.users import rating_lock

        self.assertEqual(rating_lock.games_required(), 25)
