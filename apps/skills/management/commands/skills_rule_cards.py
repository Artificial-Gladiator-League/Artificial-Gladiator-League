"""Print one card per rule of a game: sentence, options, 0-to-1 value, when it fires, replay message.

    python manage.py skills_rule_cards --game chess
"""
from django.core.management.base import BaseCommand

from apps.skills import registry


class Command(BaseCommand):
    help = "Show every rule card of a game."

    def add_arguments(self, parser):
        parser.add_argument("--game", required=True, choices=registry.GAMES)

    def handle(self, *args, **opts):
        game = opts["game"]
        w = self.stdout.write
        w(self.style.MIGRATE_HEADING(f"{registry.GAME_LABELS[game]}: {len(registry.catalog(game))} rules"))
        for card in registry.catalog(game).values():
            w(f"\n[{card.name}]  scores: {', '.join(card.decisions)}")
            w(f"  Sentence : {card.sentence}")
            if card.options:
                for o in card.options:
                    w(f"  Option   : {o.key} ({o.kind}, default {o.default}): {o.sentence}")
            else:
                w("  Options  : none (besides from_turn / until_turn)")
            w(f"  Value    : {card.feature_doc}")
            w(f"  Fired    : {card.fired_doc}")
            w("  Replay   : " + registry.fired_message(14, "Queen Hunter", 5, card.sentence))
