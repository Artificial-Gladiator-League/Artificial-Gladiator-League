"""Guest account clean-up (delete-my-data, purge). Only instant guests exist now."""
from __future__ import annotations

import logging
from datetime import timedelta

from django.conf import settings
from django.db.models import Q
from django.utils import timezone

log = logging.getLogger(__name__)


def delete_abandoned_guest_israelis_games() -> int:
    """Delete finished (or aborted) guest Israelis / Israelis Hold'em / Ishkuka games once BOTH players have
    logged out of the site (only registered accounts keep their games). A game still running or
    waiting for the start is kept, and so is a game with a registered or never-logged-out player.
    Never raises; returns how many games were deleted."""
    try:
        from apps.games.models import Game

        deleted, _ = Game.objects.filter(
            is_guest_game=True,
            game_type__in=[Game.GameType.ISRAELIS, Game.GameType.ISRAELIS_HOLDEM, Game.GameType.ISHKUKA],
            status__in=list(Game.TERMINAL_STATUSES),
            white__guest_logged_out_at__isnull=False,
            black__guest_logged_out_at__isnull=False,
        ).delete()
        if deleted:
            log.info("Deleted %s guest Israelis games whose players both left", deleted)
        return deleted
    except Exception:
        log.exception("Could not delete the abandoned guest Israelis games")
        return 0


def user_ids_in_ongoing_games() -> set[int]:
    """Users seated in a game that is ONGOING, or WAITING with both seats filled."""
    from apps.games.models import Game

    games = Game.objects.filter(
        Q(status=Game.Status.ONGOING)
        | Q(status=Game.Status.WAITING, white__isnull=False, black__isnull=False)
    )
    ids: set[int] = set()
    for white_id, black_id in games.values_list("white_id", "black_id"):
        ids.update(i for i in (white_id, black_id) if i is not None)
    return ids


def delete_guest_account(user_id: int) -> bool:
    """Delete a guest account. Never raises; False when it was skipped."""
    from django.contrib.auth import get_user_model

    User = get_user_model()
    try:
        user = User.objects.filter(pk=user_id, is_guest=True).first()
        if user is None:
            return False
        if user_id in user_ids_in_ongoing_games():
            log.info("Guest account %s not deleted: ongoing game", user_id)
            return False
        # Guest games are unrated and go with the guest (a registered account's games are kept instead).
        from apps.games.models import Game
        Game.objects.filter(Q(white=user) | Q(black=user)).delete()
        user.delete()
        log.info("Guest account %s deleted", user_id)
        return True
    except Exception:
        log.exception("Could not delete guest account %s", user_id)
        return False


FORCE_AFTER = timedelta(days=1)


def expired_guest_ids(now=None) -> list[int]:
    """Guests whose last-activity expiry has passed. Platform accounts are never listed."""
    from django.contrib.auth import get_user_model

    now = now or timezone.now()
    created_cutoff = now - timedelta(days=settings.GUEST_TTL_DAYS)
    qs = get_user_model().objects.filter(
        Q(guest_expires_at__lt=now) | Q(guest_expires_at__isnull=True, guest_created_at__lt=created_cutoff),
        is_guest=True,
    )
    return list(qs.order_by("pk").values_list("pk", flat=True))


def purge_expired_guests(now=None, *, dry_run: bool = False) -> list[dict]:
    """Delete guests that were idle for GUEST_TTL_DAYS. Never raises.

    A guest in an ongoing game is skipped until a day past expiry; after that the stale
    games are aborted so the account cannot linger forever.
    """
    from django.contrib.auth import get_user_model

    from apps.games.models import Game

    now = now or timezone.now()
    User = get_user_model()
    report: list[dict] = []
    try:
        busy = user_ids_in_ongoing_games()
        for user_id in expired_guest_ids(now):
            user = User.objects.filter(pk=user_id).only("username", "guest_expires_at").first()
            if user is None:
                continue
            entry = {"id": user_id, "username": user.username, "expired": user.guest_expires_at, "action": "delete"}
            if user_id in busy:
                stale = user.guest_expires_at is not None and user.guest_expires_at < now - FORCE_AFTER
                if not stale:
                    entry["action"] = "skip (ongoing game)"
                    report.append(entry)
                    continue
                entry["action"] = "abort games and delete"
                if not dry_run:
                    stuck = Game.objects.filter(
                        Q(white_id=user_id) | Q(black_id=user_id),
                        status__in=[Game.Status.ONGOING, Game.Status.WAITING],
                    )
                    instant_ids = list(stuck.filter(is_instant_game=True).values_list("pk", flat=True))
                    stuck.update(status=Game.Status.ABORTED, result_reason="guest expired")
                    if instant_ids:
                        from apps.games.instant_lobby import broadcast_removed
                        for game_pk in instant_ids:
                            broadcast_removed(game_pk)
            if not dry_run and not delete_guest_account(user_id):
                entry["action"] = "failed"
            report.append(entry)
    except Exception:
        log.exception("Guest purge failed")
    return report
