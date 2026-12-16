# ──────────────────────────────────────────────
# apps/tournaments/engine.py
#
# Tournament bracket logic: pairing generation,
# winner advancement, round completion, and
# tournament lifecycle management.
# ──────────────────────────────────────────────
from __future__ import annotations

import logging
import random
import threading
import time
from typing import TYPE_CHECKING

import chess
from django.conf import settings
from django.db import models, transaction
from django.utils import timezone

from apps.games.breakthrough_engine import STARTING_FEN as BT_STARTING_FEN
from apps.games.israelis_engine import AI_STARTING_FEN as ISR_STARTING_FEN
from apps.games.israelis_holdem_engine import AI_STARTING_FEN as ISH_STARTING_FEN  # undealt

if TYPE_CHECKING:
    from apps.users.models import CustomUser

from apps.games.models import Game
from .models import Match, Tournament, TournamentParticipant

log = logging.getLogger(__name__)

ARMAGEDDON_REDIRECT_DELAY_SECONDS = 5


def _fighter_for(user, game_type: str, participant):
    """The fighter version that plays a tournament game for ``user``: the version they registered with, so editing
    the fighter while the tournament runs changes nothing. Registrations from before that was kept use the newest
    version of the fighter they chose. None (the side forfeits) if they have no fighter any more."""
    from apps.skills import choice

    if participant is not None and participant.fighter_version_id:
        return participant.fighter_version
    source = (participant.fighter_source if participant is not None else "") or None
    try:
        return choice.pick(user, game_type, source)
    except choice.ChoiceError:
        return None


def _starting_fen(game_type: str) -> str:
    """Start position for a tournament game (Israelis tournament games are AI games)."""
    if game_type == "breakthrough":
        return BT_STARTING_FEN
    if game_type == "israelis":
        return ISR_STARTING_FEN
    if game_type == "israelis_holdem":
        return ISH_STARTING_FEN
    return chess.STARTING_FEN


def _start_bot_game_thread(game_id: int, start_delay: float = 0) -> None:
    """Launch a background thread to run the AI bot game loop.

    Uses transaction.on_commit so the thread only starts after the
    current DB transaction has committed (ensuring the Game row exists).
    The thread sleeps ``start_delay`` seconds before the first move.
    """
    from apps.games.bot_runner import run_bot_game

    def _run():
        if start_delay:
            time.sleep(start_delay)
        run_bot_game(game_id)

    def _launch():
        t = threading.Thread(target=_run, daemon=True)
        t.start()

    transaction.on_commit(_launch)


def _broadcast_armageddon_countdown(game: Game, arm: Game) -> None:
    """Tell every client on the match page and the drawn game's page to count down."""
    try:
        from asgiref.sync import async_to_sync
        from channels.layers import get_channel_layer
        from django.urls import reverse

        channel_layer = get_channel_layer()
        if channel_layer is None:
            return
        payload = {
            "type": "armageddon",
            "game_id": arm.pk,
            "white": arm.white.username,
            "black": arm.black.username,
            "white_time": 120,
            "black_time": 60,
            "game_type": arm.game_type,
            "delay_seconds": ARMAGEDDON_REDIRECT_DELAY_SECONDS,
            "message": "Draw! Armageddon tiebreak starting.",
            "redirect_url": reverse("games:game_detail", kwargs={"game_id": arm.pk}),
        }
        match_group = f"match_{game.tournament_match_id}"
        game_group = f"game_{game.pk}"
        async_to_sync(channel_layer.group_send)(
            match_group, {"type": "armageddon_start", "data": payload},
        )
        async_to_sync(channel_layer.group_send)(
            game_group, {"type": "broadcast_armageddon", "data": payload},
        )
        log.info(
            "[armageddon] game=%s -> arm=%s broadcast to match_%s and game_%s (delay=%ss).",
            game.pk, arm.pk, game.tournament_match_id, game.pk,
            ARMAGEDDON_REDIRECT_DELAY_SECONDS,
        )
    except Exception:
        log.exception("[armageddon] broadcast failed for game=%s", game.pk)


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
#  Pairing generation
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
def generate_pairings(tournament: Tournament, round_num: int) -> list[Match]:
    """Create Match objects for a given round of a single-elimination bracket.

    For round 1, seeds are taken from TournamentParticipant.
    For later rounds, winners of the previous round are paired.
    Players who were disqualified between rounds (eliminated=True) are
    excluded from subsequent pairings; a bye is awarded to their would-be
    opponent if needed.
    Colours are assigned randomly for each match.

    Returns the list of newly created Match instances.
    """
    if round_num == 1:
        participants = list(
            tournament.participants
            .filter(eliminated=False)
            .select_related("user")
            .order_by("seed")
        )
        players = [p.user for p in participants]
    else:
        # Keep every winner in the slot of the match they won, so a winner who was disqualified between rounds
        # leaves an empty slot (the opponent gets a bye) and nobody else moves to another pairing.
        eliminated_ids = set(
            tournament.participants
            .filter(eliminated=True)
            .values_list("user_id", flat=True)
        )
        prev_matches = list(
            tournament.matches
            .filter(round_num=round_num - 1, is_armageddon=False)
            .select_related("winner")
        )
        slots = {m.bracket_position: m.winner for m in prev_matches}
        players = [
            (slots.get(pos) if slots.get(pos) and slots[pos].pk not in eliminated_ids else None)
            for pos in range(max(slots) + 1 if slots else 0)
        ]

    # Pad to even count with byes (should not happen with power-of-2 brackets)
    if len(players) % 2 != 0:
        players.append(None)

    matches = []
    for pos in range(0, len(players), 2):
        p1 = players[pos]
        p2 = players[pos + 1]

        # Handle byes: if one side is None, the other auto-advances
        if p1 is None and p2 is None:
            continue
        if p1 is None or p2 is None:
            winner = p1 or p2
            match = Match.objects.create(
                tournament=tournament,
                round_num=round_num,
                bracket_position=pos // 2,
                player1=winner,
                player2=winner,  # placeholder — bye
                winner=winner,
                result="bye",
                match_status=Match.MatchStatus.COMPLETED,
            )
            matches.append(match)
            continue

        # Random colour assignment
        if random.random() < 0.5:
            white, black = p1, p2
        else:
            white, black = p2, p1

        tc = tournament.time_control or "3+1"
        parts = tc.split("+")
        base_sec = int(parts[0]) * 60 if parts else 180
        inc = int(parts[1]) if len(parts) > 1 else 0

        match = Match.objects.create(
            tournament=tournament,
            round_num=round_num,
            bracket_position=pos // 2,
            player1=white,
            player2=black,
            match_status=Match.MatchStatus.LIVE,
            time_control=tc,
        )

        # Create the linked Game with full board state
        gt = tournament.game_type
        starting_fen = _starting_fen(gt)
        white_participant = TournamentParticipant.objects.filter(tournament=tournament, user=white).first()
        black_participant = TournamentParticipant.objects.filter(tournament=tournament, user=black).first()
        white_thinking = white_participant.ai_thinking_seconds if white_participant else 1.0
        black_thinking = black_participant.ai_thinking_seconds if black_participant else 1.0
        game = Game.objects.create(
            white=white,
            black=black,
            white_fighter=_fighter_for(white, gt, white_participant),
            black_fighter=_fighter_for(black, gt, black_participant),
            time_control=tc,
            white_time=float(base_sec),
            black_time=float(base_sec),
            increment=inc,
            status=Game.Status.ONGOING,
            is_tournament_game=True,
            tournament_match=match,
            game_type=gt,
            current_fen=starting_fen,
            white_thinking_seconds=white_thinking,
            black_thinking_seconds=black_thinking,
        )

        # Launch the AI bot game in a background thread
        _start_bot_game_thread(game.pk)

        matches.append(match)

    tournament.current_round = round_num
    tournament.save(update_fields=["current_round"])

    return matches


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
#  Winner advancement
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
@transaction.atomic
def advance_winners(tournament: Tournament, round_num: int) -> None:
    """Mark losers as eliminated and update participant records."""
    matches = tournament.matches.filter(
        round_num=round_num, is_armageddon=False,
    ).select_related("player1", "player2", "winner")

    for match in matches:
        if not match.winner:
            continue
        loser = match.player2 if match.winner == match.player1 else match.player1
        if loser == match.winner:
            continue  # bye

        TournamentParticipant.objects.filter(
            tournament=tournament, user=loser,
        ).update(
            eliminated=True,
            eliminated_in_round=round_num,
            current_round=round_num,
        )

        TournamentParticipant.objects.filter(
            tournament=tournament, user=match.winner,
        ).update(current_round=round_num)


def is_round_complete(tournament: Tournament, round_num: int) -> bool:
    """Check whether all non-Armageddon matches in a round have a winner."""
    matches = tournament.matches.filter(
        round_num=round_num, is_armageddon=False,
    )
    return matches.exists() and not matches.filter(winner__isnull=True).exists()


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
#  Tournament lifecycle
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

def _disqualify_ineligible_participants(tournament: Tournament) -> list:
    """Remove participants who can no longer play before the tournament starts.

    A participant is removed if they no longer have a fighter for the game or are not eligible any more
    (``apps.skills.gate``). QA tournaments skip the eligibility check.
    Returns a list of (username, reason) tuples for logging.
    """
    if tournament.type == Tournament.Type.QA:
        return []

    from apps.skills import gate as fighter_gate
    from django.core.mail import mail_admins

    game_type = tournament.game_type
    disqualified = []

    for participant in tournament.participants.select_related("user").all():
        user = participant.user
        verdict = fighter_gate.tournament_gate(
            user, game_type, version=participant.fighter_version, tournament_type=tournament.type)
        reason = None if verdict.ok else verdict.reason
        if reason:
            disqualified.append((user.username, reason))
            participant.eliminated = True
            participant.eliminated_in_round = 0
            participant.save(update_fields=["eliminated", "eliminated_in_round"])
            tournament.players.remove(user)
            log.warning(
                "🚫 Disqualified %s from tournament %s: %s",
                user.username, tournament.name, reason,
            )

    # Notify admins about disqualifications
    if disqualified:
        body = (
            f"Tournament: {tournament.name} (pk={tournament.pk})\n"
            f"Game type: {game_type}\n\n"
            "Disqualified players:\n"
        )
        for username, reason in disqualified:
            body += f"  • {username}: {reason}\n"

        try:
            mail_admins(
                subject=f"[AGL] {len(disqualified)} player(s) disqualified — {tournament.name}",
                message=body,
            )
        except Exception:
            log.debug("Could not send admin notification", exc_info=True)

    return disqualified


@transaction.atomic
def start_tournament(tournament: Tournament) -> list[Match]:
    """Kick off a tournament: shuffle seeds and generate round‑1 pairings.

    Before starting, every participant is checked for an eligible fighter
    in the tournament's game_type.  Players who fail are removed.

    Precondition: tournament.is_full or start_time has passed with ≥ 2 players.
    """
    # ── Pre-start gate: check ALL participants ──
    disqualified = _disqualify_ineligible_participants(tournament)
    if disqualified:
        log.info(
            "Tournament %s: %d player(s) disqualified before start: %s",
            tournament.name, len(disqualified),
            ", ".join(f"{u} ({r})" for u, r in disqualified),
        )

    # Abort if fewer than 2 eligible players remain
    if tournament.participant_count < 2:
        tournament.status = Tournament.Status.COMPLETED
        tournament.save(update_fields=["status"])
        log.warning(
            "Tournament %s aborted — only %d eligible player(s) after integrity check.",
            tournament.name, tournament.participant_count,
        )
        return []

    participants = list(tournament.participants.filter(eliminated=False))
    random.shuffle(participants)

    # Assign random seeds
    for i, p in enumerate(participants):
        p.seed = i
    TournamentParticipant.objects.bulk_update(participants, ["seed"])

    tournament.status = Tournament.Status.ONGOING
    tournament.save(update_fields=["status"])

    return generate_pairings(tournament, round_num=1)


@transaction.atomic
def handle_game_result(game: Game) -> None:
    """Called when a tournament Game finishes.

    Updates the linked Match, advances the bracket if the round is
    complete, and handles Armageddon creation for draws.
    """
    match = game.tournament_match
    if match is None:
        return

    tournament = match.tournament

    # If the game drew, create an Armageddon game
    if game.result == Game.Result.DRAW and game.armageddon_of is None:
        from apps.games.chess_engine import create_armageddon
        arm = create_armageddon(game)
        # Propagate game_type and correct starting FEN
        arm.game_type = game.game_type
        if game.game_type != "chess":
            arm.current_fen = _starting_fen(game.game_type)
        arm.save()

        # Create a corresponding Armageddon Match record
        Match.objects.create(
            tournament=tournament,
            round_num=match.round_num,
            bracket_position=match.bracket_position,
            player1=arm.white,
            player2=arm.black,
            match_status=Match.MatchStatus.LIVE,
            is_armageddon=True,
            time_control="2+0",
        )

        # Launch AI bots for the Armageddon game after the client countdown
        transaction.on_commit(lambda: _broadcast_armageddon_countdown(game, arm))
        _start_bot_game_thread(arm.pk, ARMAGEDDON_REDIRECT_DELAY_SECONDS + 1)

        return  # wait for Armageddon to finish

    # Decisive result — update the match
    match.result = game.result
    match.winner = game.winner
    match.match_status = Match.MatchStatus.COMPLETED
    # Read ELO deltas from the DB row — the Game signal uses .update()
    # which does not modify the in-memory instance.
    db_deltas = Game.objects.filter(pk=game.pk).values_list(
        "elo_change_white", "elo_change_black",
    ).first()
    match.elo_change_p1 = db_deltas[0] if db_deltas else 0
    match.elo_change_p2 = db_deltas[1] if db_deltas else 0
    match.save(update_fields=[
        "result", "winner", "match_status",
        "elo_change_p1", "elo_change_p2",
    ])

    # If this was an Armageddon, also close the parent match
    if game.armageddon_of is not None:
        parent_game = game.armageddon_of
        parent_match = parent_game.tournament_match
        if parent_match and not parent_match.winner:
            parent_match.winner = game.winner
            parent_match.match_status = Match.MatchStatus.COMPLETED
            parent_match.save(update_fields=["winner", "match_status"])
        Match.objects.filter(
            tournament=tournament,
            round_num=match.round_num,
            bracket_position=match.bracket_position,
            is_armageddon=True,
        ).update(
            result=game.result,
            winner=game.winner,
            match_status=Match.MatchStatus.COMPLETED,
        )

    # Check if the round is complete
    _advance_if_round_complete(tournament, match.round_num)


def _advance_if_round_complete(tournament: Tournament, round_num: int) -> None:
    """Advance the bracket while the round is complete. A round made only of byes (opponents who were
    disqualified) is complete as soon as it is created, so it is advanced here too."""
    while is_round_complete(tournament, round_num):
        advance_winners(tournament, round_num)

        # Is this the final round?
        active_players = tournament.participants.filter(eliminated=False).count()
        if active_players <= 1:
            _complete_tournament(tournament)
            return
        generate_pairings(tournament, round_num + 1)
        round_num += 1


def _create_prize_claim(tournament: Tournament, champion) -> None:
    """Create a PrizeClaim row and email the winner their claim code."""
    import secrets
    from datetime import timedelta
    from django.core.mail import send_mail
    from django.utils import timezone

    from apps.tournaments.models import PrizeClaim

    if tournament.prize_on_hold:
        log.warning(
            "Prize on hold for tournament %s (pk=%s): no PrizeClaim created. Release the hold "
            "and run backfill_prize_claim.", tournament.name, tournament.pk,
        )
        return

    # Israel-only tournaments keep the historical "ILS" fallback; others must name a currency.
    currency = tournament.prize_currency
    if tournament.is_israel_only:
        currency = currency or "ILS"
    elif not currency or currency == "ILS":
        log.error(
            "Tournament %s (pk=%s) is open to other countries but has prize_currency=%r — "
            "no PrizeClaim created.", tournament.name, tournament.pk, currency,
        )
        try:
            from django.core.mail import mail_admins
            mail_admins(
                subject=f"[AGL] Prize currency missing \u2014 {tournament.name}",
                message=(
                    f"Tournament {tournament.name} (pk={tournament.pk}) has no explicit non-ILS "
                    f"prize currency. Fix it in the admin, then run:\n"
                    f"  python manage.py backfill_prize_claim {tournament.pk}"
                ),
                fail_silently=True,
            )
        except Exception:
            log.debug("mail_admins failed for missing prize currency", exc_info=True)
        return

    now = timezone.now()
    try:
        participant = tournament.participants.filter(user=champion).first()
        paypal_email = (participant.paypal_email or "") if participant else ""
        if not tournament.uses_paypal:
            paypal_email = ""

        claim, created = PrizeClaim.objects.get_or_create(
            tournament=tournament,
            defaults=dict(
                winner=champion,
                amount=tournament.prize_amount,
                currency=currency,
                payout_method=tournament.payout_method,
                paypal_email=paypal_email,
                claim_code=secrets.token_urlsafe(24),
                expires_at=now + timedelta(days=tournament.claim_deadline_days or 30),
            ),
        )
        if not created:
            log.info(
                "PrizeClaim already exists for tournament %s (pk=%s) — skipping duplicate",
                tournament.name, tournament.pk,
            )
            return
        tournament.payout_status = Tournament.PayoutStatus.PROCESSING
        tournament.save(update_fields=["payout_status"])

        if champion.email:
            try:
                from django.conf import settings as _cfg
                claim_url = f"{_cfg.SITE_URL}/tournaments/{tournament.pk}/claim/"
                send_mail(
                    subject=f"\U0001f3c6 You won {tournament.name} \u2014 claim your prize",
                    message=(
                        f"Congratulations {champion.username},\n\n"
                        f"You are the champion of {tournament.name}!\n\n"
                        f"Your prize of {claim.amount} {claim.currency} is waiting for you.\n"
                        + (
                            "Click the link below to submit your payout details:\n\n"
                            if tournament.uses_paypal else
                            "Click the link below to claim your prize:\n\n"
                        )
                        + f"{claim_url}\n\n"
                        f"This link expires on {claim.expires_at.strftime('%B %d, %Y')}.\n\n"
                        f"\u2014 Artificial Gladiator League"
                    ),
                    from_email=_cfg.DEFAULT_FROM_EMAIL,
                    recipient_list=[champion.email],
                    fail_silently=False,
                )
            except Exception as e:
                log.error("Failed to send prize claim email to %s: %s", champion.email, e)

        log.info(
            "PrizeClaim created for tournament %s (pk=%s), winner=%s, expires=%s",
            tournament.name, tournament.pk, champion.username, claim.expires_at,
        )
    except Exception:
        log.exception(
            "Failed to create PrizeClaim for tournament %s (pk=%s)",
            tournament.name, tournament.pk,
        )


@transaction.atomic
def _complete_tournament(tournament: Tournament) -> None:
    """Mark the tournament as completed, set the champion, and distribute prizes."""
    champion_entry = (
        tournament.participants
        .filter(eliminated=False)
        .select_related("user")
        .first()
    )
    champion = champion_entry.user if champion_entry else None

    tournament.champion = champion
    tournament.status = Tournament.Status.COMPLETED
    tournament.save(update_fields=["champion", "status"])

    # ── PayPal email cleanup (cash tournaments only) ──────────────
    # Non-winners' PayPal emails are auto-cleared here.
    # The champion's PayPal email is retained for admin payout confirmation;
    # an admin must manually clear it after the payout has been processed.
    if tournament.is_money_tournament:
        try:
            if champion:
                cleared = tournament.participants.exclude(user=champion).update(
                    paypal_email=""
                )
            else:
                cleared = tournament.participants.update(paypal_email="")
            log.info(
                "Cleared paypal_email for %d non-winner participant(s) "
                "of tournament %s (pk=%s)",
                cleared, tournament.name, tournament.pk,
            )
        except Exception:
            log.exception(
                "Failed to clear paypal_email for tournament %s", tournament.pk
            )

    # ── Prize claim ───────────────────────────────────────────────────────────
    if tournament.is_money_tournament and champion:
        if tournament.prize_amount:
            _create_prize_claim(tournament, champion)
        else:
            log.error(
                "Money tournament %s (pk=%s) completed with champion=%s but prize_amount=%r "
                "\u2014 no PrizeClaim created.",
                tournament.name, tournament.pk, champion.username, tournament.prize_amount,
            )
            try:
                from django.core.mail import mail_admins
                mail_admins(
                    subject=f"[AGL] Money tournament missing prize_amount \u2014 {tournament.name}",
                    message=(
                        f"Tournament: {tournament.name} (pk={tournament.pk})\n"
                        f"Champion: {champion.username}\n\n"
                        f"is_money_tournament=True but prize_amount={tournament.prize_amount!r}.\n"
                        f"No PrizeClaim was created. Fix the tournament configuration and run:\n"
                        f"  python manage.py backfill_prize_claim {tournament.pk}"
                    ),
                    fail_silently=True,
                )
            except Exception:
                log.debug("mail_admins failed for missing prize_amount alert", exc_info=True)

    # ── Eligibility verification (money tournaments — winners only) ───────────
    if tournament.is_money_tournament and champion_entry:
        try:
            from apps.tournaments.models import EligibilityVerification
            EligibilityVerification.objects.get_or_create(tournament_entry=champion_entry)
            log.info(
                "EligibilityVerification created for tournament %s (pk=%s), winner=%s",
                tournament.name, tournament.pk, champion.username,
            )
        except Exception:
            log.exception(
                "Failed to create EligibilityVerification for tournament %s", tournament.pk
            )

    log.info(
        "Tournament %s completed — Champion: %s",
        tournament.name,
        champion.username if champion else "N/A",
    )


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
#  Simulation helper (for management command)
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
def simulate_game(p1: CustomUser, p2: CustomUser) -> tuple[str, CustomUser | None]:
    """Play a full game with random legal moves using python-chess.

    Returns (result_string, winner_or_None).
    """
    board = chess.Board()
    for _ in range(200):
        if board.is_game_over():
            break
        move = random.choice(list(board.legal_moves))
        board.push(move)

    outcome = board.outcome()
    if outcome is None or outcome.winner is None:
        return "1/2-1/2", None
    if outcome.winner == chess.WHITE:
        return "1-0", p1
    return "0-1", p2


def simulate_armageddon(p1: CustomUser, p2: CustomUser) -> tuple[str, CustomUser]:
    """Simulate an Armageddon tiebreak (random colours, draw = Black wins)."""
    players = [p1, p2]
    random.shuffle(players)
    arm_white, arm_black = players

    result, winner = simulate_game(arm_white, arm_black)
    if result == "1/2-1/2":
        # Draw odds: Black wins
        return "0-1", arm_black
    return result, winner
