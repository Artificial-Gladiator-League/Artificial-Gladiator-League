"""Skill settings. Every value can be overridden in Django settings; these are the defaults.

SKILLS_MOVE_LIMITS            a match is stopped (and counts as a draw) after this many plies
                              (chess, Breakthrough) or rounds (Israelis, Israelis Hold'em)
SKILLS_MATCH_TIMEOUT_SECONDS  wall-clock limit for one match in the worker
SKILLS_MAX_QUEUED_PER_USER    fights a user may have waiting or running at once
SKILLS_MAX_QUEUED_CHALLENGES  challenges waiting or running on the whole site at once
SKILLS_QUEUE_EXPIRY_SECONDS   a fight stuck waiting or running this long is marked failed
SKILLS_MAX_FILE_BYTES         largest fighter file / pasted answer accepted
SKILLS_ENABLED_GAMES          games users can see, save fighters for and fight in (default: all four).
                              The engine and tests can still use all four games.
SKILLS_RATE_LIMITS            how often one person may save, upload or paste, as {"save": "30/h", ...}.
                              "challenge" is per account, "challenge_target" per challenged fighter, "report" per account.
                              Signed-in users are counted per account, everyone else per IP address.
SKILLS_QUICK_BUILD_SECONDS    time to build a fighter in a Quick Challenge, for the creator and for the friend (default 120)
SKILLS_QUICK_ACCEPT_SECONDS   time a friend has to accept, counted from when the link is shown (default 300)
SKILLS_QUICK_GRACE_SECONDS    extra server time for an auto-submitted builder to arrive (default 5)
SKILLS_QUICK_REPLAY_SECONDS   how long both players watch a Quick Challenge replay before the result is shown (default 180)
SKILLS_MAX_QUEUED_QUICK       Quick Challenge matches waiting or running on the whole site at once (default 20)
SKILLS_RECORD_PAIR_DAILY_LIMIT  how many challenges between the same two fighters may change their records in
                              24 hours (default 3). Later matches are still played and shown, but not counted.
SKILLS_RECORD_MIN_GAMES       the arena shows a fighter's record only after this many counted games (default 3);
                              before that it says "New". The owner always sees the real record on My fighters.
SKILLS_QUALIFY_FIGHTS         counted games one set of skills needs before it is qualified for competitions
                              (default 30, the same number as TOURNAMENT_MIN_RATED_GAMES)
SKILLS_QUALIFY_DAILY_CAP      skill fights that may count for one user's counter in any rolling 24 hours (default 5)
"""
from django.conf import settings

DEFAULT_RATE_LIMITS = {"save": "30/h", "upload": "20/h", "paste": "30/h",
                       "challenge": "10/h", "challenge_target": "10/h", "report": "10/h",
                       "quick_create": "20/h", "quick_accept": "30/h"}

DEFAULT_MOVE_LIMITS = {
    "chess": 200,
    "breakthrough": 150,
    "israelis": 100,
    "israelis_holdem": 100,
}

MAX_SKILLS = 5
MIN_SKILLS = 1
MAX_WEIGHT = 10
MIN_WEIGHT = -10
MAX_TURN = 500
NAME_MIN = 2
NAME_MAX = 40
FORMAT_VERSION = 1

# On by default: a game that passed every check (match report, safety tests, hidden-information tests) AND
# that the fight page can replay (``views.REPLAY_GAMES``). A test checks that every default game has a replay.
DEFAULT_ENABLED_GAMES = ["chess", "breakthrough", "israelis", "israelis_holdem"]


def enabled_games() -> list[str]:
    """Games users may see and use, in the order they are listed in the setting."""
    chosen = getattr(settings, "SKILLS_ENABLED_GAMES", DEFAULT_ENABLED_GAMES)
    return [game for game in chosen if game in DEFAULT_MOVE_LIMITS]


def is_game_enabled(game) -> bool:
    return game in enabled_games()


def move_limit(game: str) -> int:
    limits = dict(DEFAULT_MOVE_LIMITS)
    limits.update(getattr(settings, "SKILLS_MOVE_LIMITS", {}) or {})
    return int(limits[game])


def match_timeout_seconds() -> float:
    return float(getattr(settings, "SKILLS_MATCH_TIMEOUT_SECONDS", 20))


def max_queued_per_user() -> int:
    return int(getattr(settings, "SKILLS_MAX_QUEUED_PER_USER", 3))


def max_queued_challenges() -> int:
    """Challenges waiting or running across the whole site at once."""
    return int(getattr(settings, "SKILLS_MAX_QUEUED_CHALLENGES", 20))


def quick_build_seconds() -> int:
    return int(getattr(settings, "SKILLS_QUICK_BUILD_SECONDS", 120))


def quick_accept_seconds() -> int:
    return int(getattr(settings, "SKILLS_QUICK_ACCEPT_SECONDS", 300))


def quick_grace_seconds() -> int:
    return int(getattr(settings, "SKILLS_QUICK_GRACE_SECONDS", 5))


def quick_replay_seconds() -> int:
    return int(getattr(settings, "SKILLS_QUICK_REPLAY_SECONDS", 180))


def max_queued_quick() -> int:
    """Quick Challenge matches waiting or running across the whole site at once."""
    return int(getattr(settings, "SKILLS_MAX_QUEUED_QUICK", 20))


def record_pair_daily_limit() -> int:
    """Challenges between the same two fighters that may change their records per 24 hours."""
    return int(getattr(settings, "SKILLS_RECORD_PAIR_DAILY_LIMIT", 3))


def record_min_games() -> int:
    """Counted games a fighter needs before the arena shows its record."""
    return int(getattr(settings, "SKILLS_RECORD_MIN_GAMES", 3))


def qualify_fights() -> int:
    """Counted games a user needs for the skills they play with before a tournament ("30 games required").

    One number for the whole site: SKILLS_QUALIFY_FIGHTS if set, otherwise TOURNAMENT_MIN_RATED_GAMES (30)."""
    default = getattr(settings, "TOURNAMENT_MIN_RATED_GAMES", 30)
    return max(1, int(getattr(settings, "SKILLS_QUALIFY_FIGHTS", default)))


def qualify_daily_cap() -> int:
    """Skill fights that may count for one user's counter in a rolling 24 hours."""
    return max(1, int(getattr(settings, "SKILLS_QUALIFY_DAILY_CAP", 5)))


def stuck_after_seconds() -> float:
    """A fight still waiting or running this long after it was started is shown as failed."""
    return match_timeout_seconds() + float(getattr(settings, "SKILLS_FIGHT_GRACE_SECONDS", 40))


def max_file_bytes() -> int:
    return int(getattr(settings, "SKILLS_MAX_FILE_BYTES", 4096))


def queue_expiry_seconds() -> float:
    """A waiting or running fight older than this is treated as lost (the worker went away)."""
    return float(getattr(settings, "SKILLS_QUEUE_EXPIRY_SECONDS", 600))


def rate_limit(action: str) -> str:
    limits = dict(DEFAULT_RATE_LIMITS)
    limits.update(getattr(settings, "SKILLS_RATE_LIMITS", {}) or {})
    return limits[action]
