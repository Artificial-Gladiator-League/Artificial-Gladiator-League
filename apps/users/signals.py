# ──────────────────────────────────────────────
# apps/users/signals.py
# Post‑save handler for Game that updates
# CustomUser aggregated stats and ELO, then
# pushes a real‑time leaderboard refresh.
#
# NOTE: Only the Game signal updates stats.
# The Match signal was removed to prevent
# double-counting — every tournament Match
# result always originates from a Game save,
# so the Game handler is the single source of
# truth for stat/ELO updates.
# ──────────────────────────────────────────────
import logging

from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from django.contrib.auth.signals import user_logged_in, user_logged_out
from django.db.models.signals import post_save
from django.dispatch import receiver
from django.utils import timezone

from apps.games.chess_engine import compute_elo_deltas
from apps.games.models import Game
from apps.users.models import CustomUser
from apps.games.israelis_holdem_engine import uses_models  # dispatches by game_type

log = logging.getLogger(__name__)


# ── Stat updater ───────────────────────────────

def _update_player_stats(player, is_winner, is_draw):
    """Increment aggregated counters and streak on a CustomUser instance."""
    player.total_games += 1
    if is_draw:
        player.draws += 1
        player.current_streak = 0
    elif is_winner:
        player.wins += 1
        player.current_streak = max(player.current_streak, 0) + 1
    else:
        player.losses += 1
        player.current_streak = min(player.current_streak, 0) - 1


# ── Leaderboard broadcast ─────────────────────

def _broadcast_leaderboard_refresh(p1, p2):
    """Push a lightweight update to all leaderboard WS clients."""
    try:
        channel_layer = get_channel_layer()
        if channel_layer is None:
            return
        payload = {
            "type": "leaderboard_update",
            "data": {
                "type": "refresh",
                "players": [
                    {
                        "username": p1.username,
                        "elo": p1.elo,
                        "wins": p1.wins,
                        "losses": p1.losses,
                        "draws": p1.draws,
                        "streak": p1.current_streak,
                    },
                    {
                        "username": p2.username,
                        "elo": p2.elo,
                        "wins": p2.wins,
                        "losses": p2.losses,
                        "draws": p2.draws,
                        "streak": p2.current_streak,
                    },
                ],
            },
        }
        async_to_sync(channel_layer.group_send)("leaderboard", payload)
    except Exception:
        log.exception("Failed to broadcast leaderboard update")


# ── Game signal (casual + tournament games) ────

@receiver(post_save, sender=Game)
def update_stats_after_game(sender, instance, **kwargs):
    """Recalculate ELO and stats whenever a Game is saved with a final result.

    This is the **only** signal that touches player stats.  Tournament
    bracket advancement is delegated to ``handle_game_result()`` which
    updates the Match row but does NOT re-count stats (the old Match
    signal that did so has been removed to prevent double-counting).
    """
    if instance.result in ("*", ""):
        return  # game not finished yet
    if getattr(instance, "is_guest_game", False):
        return  # guest games are unrated: no ELO, stats or counters
    if instance.white is None or instance.black is None:
        return  # no opponent paired yet

    # Guard: check the DB row to see if ELO deltas were already recorded.
    # This prevents double-counting if the game is saved again after finishing.
    db_vals = Game.objects.filter(pk=instance.pk).values_list(
        "elo_change_white", "elo_change_black",
    ).first()
    if db_vals and (db_vals[0] != 0 or db_vals[1] != 0):
        return

    white = instance.white
    black = instance.black

    # Compute ELO deltas using the per-game ELO fields so Chess and
    # Breakthrough ratings never bleed into each other.
    game_type = getattr(instance, "game_type", "chess") or "chess"
    white_game_elo = white.get_elo_for_game(game_type)
    black_game_elo = black.get_elo_for_game(game_type)

    delta_w, delta_b = compute_elo_deltas(
        winner=instance.winner, loser=None,
        white=white, black=black,
        result=instance.result,
        white_elo=white_game_elo,
        black_elo=black_game_elo,
    )

    # Persist deltas on the game row (use update to avoid re‑triggering)
    Game.objects.filter(pk=instance.pk).update(
        elo_change_white=delta_w, elo_change_black=delta_b,
    )

    # Determine outcome per player
    is_draw = instance.result == "1/2-1/2"

    # Guard: if the game has a decisive result but no winner set,
    # refuse to update stats — this prevents double-loss corruption.
    if not is_draw and instance.winner is None:
        log.error(
            "Game %s has result=%r but winner is None — skipping stat update. "
            "Fix the game-ending code to always set game.winner.",
            instance.pk, instance.result,
        )
        return

    w_won = (instance.winner_id == white.pk) if not is_draw else False
    b_won = (instance.winner_id == black.pk) if not is_draw else False

    _update_player_stats(white, w_won, is_draw)
    _update_player_stats(black, b_won, is_draw)

    # Apply per-game ELO deltas; set_elo_for_game also keeps the legacy
    # user.elo as the max of all per-game ratings for backward compat.
    white.set_elo_for_game(game_type, white_game_elo + delta_w)
    black.set_elo_for_game(game_type, black_game_elo + delta_b)

    elo_fields = ["elo", *CustomUser.ELO_FIELDS.values()]
    stat_fields = ["wins", "losses", "draws", "total_games", "current_streak"]
    white.save(update_fields=elo_fields + stat_fields)
    black.save(update_fields=elo_fields + stat_fields)

    # Israelis human tables (Human vs Human) are played by people: they never touch the fighter counter.
    if not uses_models(instance):
        _broadcast_leaderboard_refresh(white, black)
        return

    # ── The user's counter for this game ───────────
    # A lobby (non-tournament) game counts for both players, with the fighter version each of them played.
    # A tournament game never counts. See apps.users.rating_lock and apps.skills.qualify.
    if not instance.is_tournament_game:
        from apps.users.rating_lock import record_rated_game
        try:
            record_rated_game(instance)
        except Exception:
            log.exception("Could not count game %s for the players' counters", instance.pk)

    _broadcast_leaderboard_refresh(white, black)

    # If this is a tournament game, trigger bracket advancement
    if instance.is_tournament_game and instance.tournament_match:
        from apps.tournaments.engine import handle_game_result
        handle_game_result(instance)


@receiver(user_logged_in)
def clear_guest_logged_out_on_login(sender, request, user, **kwargs):
    """A guest who signs in again is back on the site: their games are no longer abandoned."""
    if getattr(user, "is_guest", False) and getattr(user, "guest_logged_out_at", None) is not None:
        CustomUser.objects.filter(pk=user.pk).update(guest_logged_out_at=None)


# ── Logout handlers ──

@receiver(user_logged_out)
def on_user_logged_out_presence(sender, request, user, **kwargs):
    """Deterministically remove the user from the online counter on logout."""
    if user is None or not user.pk:
        return
    try:
        from apps.core.consumers import remove_user_presence
        async_to_sync(remove_user_presence)(user.pk)
    except Exception:
        log.exception("[presence] Failed to remove presence for user %s on logout", user.pk)


@receiver(user_logged_out)
def mark_guest_logged_out(sender, request, user, **kwargs):
    """A guest who logs out leaves their games behind: they are deleted once every guest who played them has left."""
    if user is None or not getattr(user, "is_guest", False) or getattr(user, "pk", None) is None:
        return
    try:
        from apps.users.guest_lifecycle import delete_abandoned_guest_israelis_games
        CustomUser.objects.filter(pk=user.pk).update(guest_logged_out_at=timezone.now())
        delete_abandoned_guest_israelis_games()
    except Exception:
        log.exception("Failed to record the logout of guest %s", getattr(user, "username", "?"))
