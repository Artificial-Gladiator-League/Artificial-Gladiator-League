# ──────────────────────────────────────────────
# apps/users/rating_lock.py
#
# The "30 games required" rule, for fighters.
#
# What it does (the same effect a model change had before, for fighters)
# ─────────────────────────────────────────────────────────────────────
# 1. Every user has ONE counter per game (apps.skills.qualify). It counts their rated lobby games and their
#    counted skill fights, with the fighter version that played.
# 2. The counter follows the content (the skills, never the name) of the fighter that plays. A different content
#    starts it over at 0; the same content (identical save, rename, restore) keeps it.
# 3. A user must have 30 counted games for the content they play before they can join a tournament.
#    Casual play is never blocked. Rated games stay open, because they are what fills the counter.
# 4. Tournament games never count.
# ──────────────────────────────────────────────
from __future__ import annotations

from apps.skills import choice, qualify
from apps.skills.models import SkillQualifiedFight


def games_required() -> int:
    """The number of counted games a user needs (settings.SKILLS_QUALIFY_FIGHTS, default 30)."""
    return qualify.needed()


def progress(user, game_type: str) -> qualify.Standing:
    """How many counted games the user has for this game ("12/30 rated games")."""
    return qualify.standing_for(user, game_type)


def has_played_before(user, game_type: str) -> bool:
    """True if the counter ever counted a game (even if a content change voided it later)."""
    counter = qualify.counter_for(user, game_type)
    return bool(counter and counter.fight_log.exists())


def can_join_tournament(user, game_type: str, *, version=None, tournament_type: str | None = None) -> tuple[bool, str]:
    """Is ``user`` eligible to join a tournament for ``game_type`` with the fighter ``version`` (the one they chose)?

    Returns ``(allowed, reason)``. Without a ``version`` the user is eligible if any fighter they have is.
    QA tournaments skip the counter so testers can try the whole flow without playing 30 games first.
    """
    if getattr(user, "is_guest", False):
        return False, "Create a permanent account to compete"
    options = choice.options(user, game_type)
    if not options:
        return False, choice.missing_message(game_type)
    if tournament_type == "qa":
        return True, "OK"

    candidates = [version] if version is not None else [o.version for o in options]
    standings = [qualify.standing_of_version(user, v) for v in candidates]
    if any(s.ok for s in standings):
        return True, "OK"
    best = max(standings, key=lambda s: s.done)
    remaining = best.needed - best.done
    if not has_played_before(user, game_type):
        return False, (f"Welcome! As a new player you must complete {best.needed} rated {game_type} games "
                       f"before you can join tournaments. You have played {best.done} so far, {remaining} to go.")
    return False, (f"Your fighter's skills changed. You must play {best.needed} rated {game_type} games with them "
                   f"before you can join tournaments again. You have played {best.done} so far, {remaining} to go.")


def record_rated_game(game) -> list[int]:
    """Count a finished lobby game for both players. Call it once per finished game (the unique log row means a
    second call adds nothing)."""
    return qualify.count_rated_game(game)


KIND_LABELS = {SkillQualifiedFight.Kind.RATED: "Rated game", SkillQualifiedFight.Kind.SKILL: "Skill fight"}
