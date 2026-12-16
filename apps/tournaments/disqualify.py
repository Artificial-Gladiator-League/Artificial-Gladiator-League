"""What a change of skills does to a player's tournaments.

The rule (every game, built fighter or skill file): when the SKILLS of either fighter change, the player's tournaments
for that game are affected. The fighters module calls ``apply_skill_change`` from the one place every save goes
through, so no builder or upload path can skip it.

* A tournament that is ONGOING (same game, QA included, player not eliminated): the player is disqualified
  (``eliminated=True``, ``eliminated_in_round`` = the current round, ``disqualified_reason``). A live match, an
  Armageddon game included, is forfeited: the opponent wins and the bracket advances. Between rounds the bracket
  continues without the player (the opponent gets a bye).
* A tournament that has not started (OPEN or FULL): the player leaves it, because the counter starts over at 0.
  QA tournaments that have not started are left alone (they skip the counter).
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field

from django.db import transaction
from django.db.models import Q

from apps.tournaments.models import Match, Tournament, TournamentParticipant

log = logging.getLogger(__name__)

REASON = "Changed skills during the tournament"
NOT_STARTED = (Tournament.Status.OPEN, Tournament.Status.FULL)


@dataclass
class Effect:
    disqualified: list = field(default_factory=list)     # tournaments the player was disqualified from
    removed: list = field(default_factory=list)          # tournaments that had not started and the player left

    def __bool__(self) -> bool:
        return bool(self.disqualified or self.removed)


def _entries(user, game: str, statuses):
    """The player's entries that a skill change ends. QA tournaments only count once they are running: a QA player
    may wait in a QA lobby with any skills, but not change them during the games."""
    if user is None or not getattr(user, "is_authenticated", False):
        return TournamentParticipant.objects.none()
    started = Q(tournament__status=Tournament.Status.ONGOING)
    not_started = Q(tournament__status__in=NOT_STARTED) & ~Q(tournament__type=Tournament.Type.QA)
    return (TournamentParticipant.objects
            .filter(user=user, eliminated=False, tournament__game_type=game, tournament__status__in=statuses)
            .filter(started | not_started))


def at_risk(user, game: str) -> list[TournamentParticipant]:
    """The player's entries a change of skills would end (ongoing: disqualified; not started: removed)."""
    return list(_entries(user, game, (Tournament.Status.ONGOING, *NOT_STARTED)).select_related("tournament"))


def disqualified_entries(user, game: str | None = None):
    """Entries of tournaments that are still running where this player was disqualified for changing skills."""
    rows = TournamentParticipant.objects.filter(
        user=user, eliminated=True, disqualified_reason=REASON, tournament__status=Tournament.Status.ONGOING)
    return rows.filter(tournament__game_type=game) if game else rows


def apply_skill_change(user, game: str) -> Effect:
    """The player's skills for ``game`` changed: end their tournament entries as the rule says."""
    effect = Effect()
    with transaction.atomic():
        for pk in list(_entries(user, game, (Tournament.Status.ONGOING,)).order_by("pk").values_list("pk", flat=True)):
            entry = _disqualify(pk)
            if entry is not None:
                effect.disqualified.append(entry.tournament)
        for pk in list(_entries(user, game, NOT_STARTED).order_by("pk").values_list("pk", flat=True)):
            tournament = _leave_before_start(pk)
            if tournament is not None:
                effect.removed.append(tournament)
    return effect


def _leave_before_start(pk: int):
    entry = TournamentParticipant.objects.select_for_update().select_related("tournament").filter(pk=pk).first()
    if entry is None or entry.eliminated or entry.tournament.status not in NOT_STARTED:
        return None
    tournament = entry.tournament
    entry.delete()
    if tournament.status == Tournament.Status.FULL:
        tournament.status = Tournament.Status.OPEN
        tournament.save(update_fields=["status"])
    log.info("SKILL_CHANGE_LEFT_TOURNAMENT | User: %s | Tournament: %s", entry.user_id, tournament.pk)
    return tournament


def _disqualify(pk: int):
    entry = TournamentParticipant.objects.select_for_update().select_related("tournament", "user").filter(pk=pk).first()
    if entry is None or entry.eliminated or entry.tournament.status != Tournament.Status.ONGOING:
        return None
    tournament = entry.tournament
    entry.eliminated = True
    entry.eliminated_in_round = tournament.current_round
    entry.disqualified_reason = REASON
    entry.save(update_fields=["eliminated", "eliminated_in_round", "disqualified_reason"])
    log.warning("SKILL_CHANGE_DISQUALIFIED | User: %s | Tournament: %s | Round: %s",
                entry.user_id, tournament.pk, tournament.current_round)
    _forfeit_live_match(tournament, entry.user)
    return entry


def _forfeit_live_match(tournament: Tournament, user) -> None:
    """The opponent wins the live match (the Armageddon game too) and the bracket advances."""
    from apps.games.models import Game

    match = (Match.objects.select_for_update()
             .filter(tournament=tournament, match_status=Match.MatchStatus.LIVE, is_armageddon=False)
             .filter(Q(player1=user) | Q(player2=user)).first())
    if match is None:
        return          # between rounds: the pairing of the next round already skips this player

    game = (Game.objects.select_for_update().select_related("white", "black")
            .filter(tournament_match=match).exclude(status__in=Game.TERMINAL_STATUSES)
            .order_by("-timestamp").first())
    if game is None:
        _forfeit_without_game(tournament, match, user)
        return

    if user.pk == game.white_id:
        game.status, game.result, game.winner = Game.Status.BLACK_WINS, Game.Result.BLACK_WIN, game.black
    else:
        game.status, game.result, game.winner = Game.Status.WHITE_WINS, Game.Result.WHITE_WIN, game.white
    game.result_reason = "disqualified"
    game.save()         # the post_save signal updates the match and advances the bracket

    match.refresh_from_db()
    if match.match_status != Match.MatchStatus.COMPLETED:
        from apps.tournaments.engine import handle_game_result
        handle_game_result(game)

    def _announce():
        from apps.games.bot_runner import _broadcast_game_over
        _broadcast_game_over(f"game_{game.pk}", game)

    transaction.on_commit(_announce)


def _forfeit_without_game(tournament: Tournament, match: Match, user) -> None:
    """A live match whose game is gone: close it for the opponent and advance."""
    from apps.tournaments.engine import _advance_if_round_complete

    opponent = match.player2 if match.player1_id == user.pk else match.player1
    match.winner = opponent
    match.result = "1-0" if match.player1_id == opponent.pk else "0-1"
    match.match_status = Match.MatchStatus.COMPLETED
    match.save(update_fields=["winner", "result", "match_status"])
    Match.objects.filter(
        tournament=tournament, round_num=match.round_num, bracket_position=match.bracket_position,
        is_armageddon=True,
    ).update(winner=opponent, result=match.result, match_status=Match.MatchStatus.COMPLETED)
    _advance_if_round_complete(tournament, match.round_num)
