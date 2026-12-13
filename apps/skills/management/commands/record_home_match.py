"""Play the match shown on the home page and save it as data.

    python manage.py record_home_match                 # Berserker vs Fortress, chess, default seed
    python manage.py record_home_match --seed 7        # a different game
    python manage.py record_home_match --out some.json # write somewhere else

Run it once and commit apps/core/data/home_match.json. The home page only reads that file.
"""
from django.core.management.base import BaseCommand, CommandError

from apps.core import home_recording
from apps.skills import presets, recorded


class Command(BaseCommand):
    help = "Play one match between two ready-made chess fighters and save it for the home page."

    def add_arguments(self, parser):
        names = [loadout["name"] for loadout in presets.ready_fighters(recorded.GAME)]
        parser.add_argument("--white", default="Berserker", choices=names, help="The fighter that plays White.")
        parser.add_argument("--black", default="Fortress", choices=names, help="The fighter that plays Black.")
        parser.add_argument("--seed", default="home-1", help="The same seed always gives the same match.")
        parser.add_argument("--out", help="Where to write the file (default: the file the home page reads).")

    def handle(self, *args, **opts):
        if opts["white"] == opts["black"]:
            raise CommandError("Choose two different fighters.")
        recording = recorded.build_recording(opts["white"], opts["black"], seed=opts["seed"])
        path = home_recording.save(recording, opts["out"])
        names = [f["name"] for f in recording["fighters"]]
        self.stdout.write(self.style.SUCCESS(
            f"Saved {names[0]} vs {names[1]}: {len(recording['moves'])} moves, "
            f"{len(recording['messages'])} skill messages. {recording['outcome']['detail']}\n{path}"))
