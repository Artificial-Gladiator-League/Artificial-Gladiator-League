"""The guest-game flag cannot be cleared once it is set."""
from django.contrib.auth import get_user_model
from django.test import TestCase

from apps.games.models import Game

User = get_user_model()


class GuestGameFlagTests(TestCase):
    def setUp(self):
        self.a = User.objects.create_user("ga", password="pw")
        self.b = User.objects.create_user("gb", password="pw")

    def test_flag_cannot_be_cleared_on_loaded_instance(self):
        game = Game.objects.create(white=self.a, black=self.b, is_guest_game=True)
        loaded = Game.objects.get(pk=game.pk)
        loaded.is_guest_game = False
        loaded.save()
        self.assertTrue(Game.objects.get(pk=game.pk).is_guest_game)

    def test_flag_cannot_be_cleared_with_update_fields(self):
        game = Game.objects.create(white=self.a, black=self.b, is_guest_game=True)
        loaded = Game.objects.get(pk=game.pk)
        loaded.is_guest_game = False
        loaded.save(update_fields=["is_guest_game"])
        self.assertTrue(Game.objects.get(pk=game.pk).is_guest_game)

    def test_flag_cannot_be_cleared_on_the_creating_instance(self):
        game = Game.objects.create(white=self.a, black=self.b, is_guest_game=True)
        game.is_guest_game = False
        game.save()
        self.assertTrue(Game.objects.get(pk=game.pk).is_guest_game)

    def test_regular_game_stays_false(self):
        game = Game.objects.create(white=self.a, black=self.b)
        self.assertFalse(Game.objects.get(pk=game.pk).is_guest_game)

