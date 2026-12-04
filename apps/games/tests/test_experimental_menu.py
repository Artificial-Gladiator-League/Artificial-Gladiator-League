"""Experimental games menu: shown only to logged-out visitors and instant guests."""
from django.contrib.auth import get_user_model
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

User = get_user_model()
PLAIN_STATIC = override_settings(
    STORAGES={
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    },
)


@PLAIN_STATIC
class ExperimentalMenuTests(TestCase):
    def _lobby(self, user=None):
        client = Client()
        if user:
            client.force_login(user)
        return client.get(reverse("games:lobby") + "?quick=israelis").content.decode()

    def test_logged_out_visitor_sees_menu_and_quick_handler_without_card(self):
        html = self._lobby()
        self.assertIn("Experimental games", html)
        self.assertIn('id="mobilePlayBtn"', html)
        self.assertIn("?quick=israelis_holdem", html)
        self.assertIn("instantWait", html)
        self.assertIn("startQuick(quick)", html)
        self.assertNotIn("playNowCard", html)

    def test_instant_guest_has_play_item_and_no_blocked_bottom_items(self):
        user = User.objects.create_user(
            "guest_abc", password=None, is_guest=True, is_instant_guest=True,
            guest_expires_at=timezone.now() + timezone.timedelta(days=3),
        )
        html = self._lobby(user)
        self.assertIn('id="mobilePlayBtn"', html)
        bar = html.split('class="mobile-bottom-nav"')[1].split("</nav>")[0]
        for blocked in ("Arenas", "Ranks", "Profile"):
            self.assertNotIn(blocked, bar)

    def test_registered_user_and_hf_guest_see_no_menu_and_full_bar(self):
        registered = User.objects.create_user("reg", password="x")
        hf_guest = User.objects.create_user(
            "hfg", password=None, is_guest=True, hf_sub="sub-hfg",
            guest_expires_at=timezone.now() + timezone.timedelta(days=3),
        )
        for user in (registered, hf_guest):
            html = self._lobby(user)
            self.assertNotIn("Experimental games", html)
            self.assertNotIn('id="mobilePlayBtn"', html)
            bar = html.split('class="mobile-bottom-nav"')[1].split("</nav>")[0]
            for item in ("Arenas", "Ranks", "Profile"):
                self.assertIn(item, bar)

    def test_plain_logged_out_lobby_has_no_instant_parts(self):
        html = Client().get(reverse("games:lobby")).content.decode()
        self.assertNotIn("instantWait", html)
        self.assertNotIn("instant-screen", html)


@PLAIN_STATIC
class InstantGamesArePublicTests(TestCase):
    def setUp(self):
        from apps.games.models import Game

        expires = timezone.now() + timezone.timedelta(days=3)
        self.a = User.objects.create_user("guest_a", password=None, is_guest=True, is_instant_guest=True, guest_expires_at=expires)
        self.b = User.objects.create_user("guest_b", password=None, is_guest=True, is_instant_guest=True, guest_expires_at=expires)
        self.game = Game.objects.create(
            white=self.a, black=self.b, status=Game.Status.ONGOING, game_type="israelis",
            is_guest_game=True, is_instant_game=True,
        )

    def test_ongoing_lists_show_instant_games_to_everyone(self):
        from apps.games.views import _build_ongoing_games

        for hf_guest in (False, True):  # registered / logged-out / instant guests, and Hugging Face guests
            items = _build_ongoing_games(hf_guest)
            self.assertEqual([g["pk"] for g in items], [self.game.pk])
            self.assertEqual((items[0]["white_name"], items[0]["black_name"]), (f"Guest #{self.a.pk}", f"Guest #{self.b.pk}"))

    def test_open_tables_show_queued_guests_and_matched_games_to_everyone(self):
        from unittest import mock

        from apps.games.models import Game

        Game.objects.filter(pk=self.game.pk).update(status=Game.Status.WAITING)
        queued = [{"uid": 999, "game_type": "israelis_holdem", "at": 1.0}]
        registered = User.objects.create_user("reg_ot", password="x")
        with mock.patch("apps.games.instant_queue.waiting_entries", return_value=queued):
            for user in (None, registered, self.a):
                client = Client()
                if user:
                    client.force_login(user)
                html = client.get(reverse("games:lobby")).content.decode()
                self.assertIn('data-game-pk="q999"', html)
                self.assertIn("Guest #999", html)
                self.assertIn('data-game-pk="%d"' % self.game.pk, html)  # matched, not started yet
                self.assertNotIn(self.a.username, html.split('id="waitingGamesList"')[1].split("Ongoing Games")[0])

    def test_live_and_recent_cards_include_instant_games_for_everyone(self):
        from apps.games.models import Game

        for status in (Game.Status.ONGOING, Game.Status.WHITE_WINS):
            Game.objects.filter(pk=self.game.pk).update(status=status)
            for user in (None, User.objects.create_user("reg_%s" % status, password="x"), self.b):
                client = Client()
                if user:
                    client.force_login(user)
                html = client.get(reverse("games:lobby")).content.decode()
                cards = html.split("Live &amp; Recent Games")[1] if "Live &amp; Recent Games" in html else html.split("Live & Recent Games")[1]
                self.assertIn(f"Guest #{self.a.pk}", cards)
                self.assertIn("Unrated", cards)

    def test_removal_is_broadcast_to_every_lobby_that_lists_instant_games(self):
        from unittest import mock

        from apps.games import instant_lobby

        layer = mock.Mock()
        layer.group_send = mock.AsyncMock()
        with mock.patch("channels.layers.get_channel_layer", return_value=layer):
            instant_lobby.broadcast_removed(self.game.pk)
        sent = [(c.args[0], c.args[1]["data"]["type"]) for c in layer.group_send.call_args_list]
        self.assertEqual(sorted(sent), sorted([
            ("lobby", "remove_waiting_game"), ("lobby_guest", "remove_waiting_game"),
            ("lobby", "ongoing_game_removed"), ("lobby_guest", "ongoing_game_removed"),
        ]))

    def test_nav_still_shows_the_live_game_indicator(self):
        client = Client()
        client.force_login(self.a)
        html = client.get(reverse("games:experimental")).content.decode()
        self.assertIn("Live: vs Guest #%d" % self.b.pk, html)

        from apps.games.models import Game
        Game.objects.filter(pk=self.game.pk).update(status=Game.Status.WHITE_WINS)  # the game stopped
        html = client.get(reverse("games:experimental")).content.decode()
        self.assertNotIn("Live: vs", html)

    def test_nav_shows_a_matched_game_that_has_not_started_and_a_running_shiri_game(self):
        from unittest import mock

        from apps.games.models import Game

        Game.objects.filter(pk=self.game.pk).update(status=Game.Status.WAITING)
        client = Client()
        client.force_login(self.a)
        html = client.get(reverse("games:experimental")).content.decode()
        self.assertIn("Live: vs Guest #%d" % self.b.pk, html)
        self.assertIn('id="activePlayMobile"', html)  # the same link below the xl breakpoint

        Game.objects.filter(pk=self.game.pk).update(status=Game.Status.ABORTED)
        self.assertNotIn("Live: vs", client.get(reverse("games:experimental")).content.decode())
        with mock.patch("apps.games.shiri_consumer.running_instant_shiri_game", return_value="israelis_holdem"):
            html = client.get(reverse("games:experimental")).content.decode()
        self.assertIn("Live: vs ShiRi", html)
        self.assertIn("%s?game=israelis_holdem" % reverse("games:shiri"), html)

    def test_other_users_get_no_shiri_link(self):
        from unittest import mock

        user = User.objects.create_user("reg3", password="x")
        client = Client()
        client.force_login(user)
        with mock.patch("apps.games.shiri_consumer.running_instant_shiri_game", return_value="israelis"):
            html = client.get(reverse("games:lobby")).content.decode()
        self.assertNotIn("Live: vs", html)


@PLAIN_STATIC
class ExperimentalPageTests(TestCase):
    def test_hatzar_dropdown_has_experimental_link_and_lobby_game_item(self):
        html = Client().get(reverse("games:lobby")).content.decode()
        menu = html.split('id="playDropdownMenu"')[1].split("</nav>")[0].split("Leaderboards")[0]
        self.assertIn(reverse("games:experimental"), menu)
        self.assertIn("Experimental Games", menu)
        self.assertIn("Gladiate in Lobby Game", menu)
        self.assertIn('id="navCreateLobbyBtn"', menu)

    def test_instant_guest_keeps_lobby_game_and_arena_items_and_the_full_lobby(self):
        user = User.objects.create_user(
            "guest_dd", password=None, is_guest=True, is_instant_guest=True,
            guest_expires_at=timezone.now() + timezone.timedelta(days=3),
        )
        client = Client()
        client.force_login(user)
        html = client.get(reverse("games:lobby")).content.decode()
        menu = html.split('id="playDropdownMenu"')[1].split("Leaderboards")[0]
        self.assertIn('id="navCreateLobbyBtn"', menu)
        self.assertIn(reverse("tournaments:list"), menu)
        for section in ("Open Tables", "Ongoing Games", "Live &amp; Recent Games"):
            self.assertTrue(section in html or section.replace("&amp;", "&") in html, section)
        self.assertEqual(client.get(reverse("tournaments:list")).status_code, 200)

    def test_instant_guest_keeps_blog_forum_and_leaderboard_links_and_can_open_them(self):
        user = User.objects.create_user(
            "guest_nav", password=None, is_guest=True, is_instant_guest=True,
            guest_expires_at=timezone.now() + timezone.timedelta(days=3),
        )
        client = Client()
        client.force_login(user)
        html = client.get(reverse("games:lobby")).content.decode()
        names = ("news:list", "core:leaderboard", "forum:category_list")
        for name in names:
            self.assertIn('href="%s"' % reverse(name), html)
            self.assertEqual(client.get(reverse(name)).status_code, 200)

    def test_registered_user_has_no_experimental_link_but_keeps_lobby_game_item(self):
        user = User.objects.create_user("reg2", password="x")
        client = Client()
        client.force_login(user)
        html = client.get(reverse("games:lobby")).content.decode()
        self.assertNotIn(reverse("games:experimental"), html)
        self.assertIn('id="navCreateLobbyBtn"', html)
        self.assertIn("Arena Tournament", html)
        self.assertRedirects(client.get(reverse("games:experimental")), reverse("games:lobby"))

    def test_page_lists_shiri_and_quick_pairing_for_both_games(self):
        html = Client().get(reverse("games:experimental")).content.decode()
        self.assertIn("Gladiating with ShiRi", html)
        self.assertIn("Quick Pairing", html)
        for game_type in ("israelis", "israelis_holdem"):
            self.assertIn("?quick=%s" % game_type, html)
            self.assertIn("?game=%s&amp;start=1" % game_type, html)
