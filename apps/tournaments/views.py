import re
from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required

from apps.users.guests import registered_required
from django.core.exceptions import PermissionDenied
from django.db.models import Q
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST
import logging

from apps.games.models import Game

from apps.core.utils import parse_thinking_seconds

from .models import Match, PayoutConfirmation, PrizeClaim, Tournament, TournamentParticipant, TournamentChatMessage
from . import payouts
from .terms import (
    accepted_terms_fields, build_terms_context, paypal_email_ok,
    posted_terms_match, required_confirmations, residency_field_name,
)

log = logging.getLogger(__name__)


def tournament_list(request):
    tournaments = Tournament.objects.all()

    # Auto-recover stuck tournaments (ongoing/full with 0 participants)
    for t in tournaments:
        if t.status in (Tournament.Status.ONGOING, Tournament.Status.FULL):
            if t.participant_count == 0:
                t.matches.all().delete()
                t.status = Tournament.Status.OPEN
                t.current_round = 0
                t.champion = None
                t.save(update_fields=["status", "current_round", "champion"])

    joined_tournament_ids = set()
    if request.user.is_authenticated:
        joined_tournament_ids = set(
            TournamentParticipant.objects.filter(user=request.user)
            .values_list("tournament_id", flat=True)
        )

    # Map each tournament to one active (ongoing) game for spectating
    active_game_map = {}
    active_games = Game.objects.filter(
        status=Game.Status.ONGOING,
        is_tournament_game=True,
        tournament_match__tournament__in=tournaments,
    ).select_related("tournament_match__tournament")
    for game in active_games:
        tid = game.tournament_match.tournament_id
        if tid not in active_game_map:
            active_game_map[tid] = game

    # Attach active game and eligibility info to each tournament for template access.
    # For authenticated users, run the eligibility check for every open tournament
    # they haven't joined yet so the list page can disable the Join button exactly
    # the same way the detail page does.
    tournament_list_items = list(tournaments)

    # Local eligibility check — uses rated_games_since_revalidation which resets
    # to 0 for brand-new users and after any repo change, so no HF API call is
    # needed here (keeping the list page fast with many open tournaments).
    from apps.users.integrity import REVALIDATION_GAMES_REQUIRED
    from apps.users.models import UserGameModel

    # Pre-fetch game types where the current user has been DQ'd for repo
    # change. One query for all game types; used per-tournament below.
    dq_game_types: set = set()
    if request.user.is_authenticated:
        dq_game_types = set(
            TournamentParticipant.objects
            .filter(user=request.user, disqualified_for_sha_mismatch=True)
            .values_list("tournament__game_type", flat=True)
            .distinct()
        )

    for t in tournament_list_items:
        t.active_game = active_game_map.get(t.pk)
        t.join_blocked = False
        t.join_blocked_reason = ""
        t.games_remaining = 0

        if (
            request.user.is_authenticated
            and t.pk not in joined_tournament_ids
            and t.status == Tournament.Status.OPEN
            and t.type != Tournament.Type.QA  # QA tournaments have no eligibility gate
        ):
            gm = UserGameModel.objects.filter(
                user=request.user, game_type=t.game_type,
            ).first()

            if not gm or not gm.hf_model_repo_id:
                t.join_blocked = True
                t.join_blocked_reason = (
                    f"No {t.game_type} model registered. "
                    "Upload a model before joining."
                )
            elif request.user.is_guest:
                t.join_blocked = True
                t.join_blocked_reason = "Create a permanent account to compete"
            elif not gm.is_verified or gm.verification_method != "file":
                t.join_blocked = True
                t.join_blocked_reason = "ownership_unverified"
            elif not gm.model_integrity_ok:
                # Integrity flag flipped by DQ or SHA change detection.
                t.join_blocked = True
                t.games_remaining = REVALIDATION_GAMES_REQUIRED - gm.rated_games_since_revalidation
                t.join_blocked_reason = (
                    f"Repo changed during a tournament: play "
                    f"{t.games_remaining} more rated "
                    f"{t.game_type} game{'s' if t.games_remaining != 1 else ''} "
                    f"to qualify again "
                    f"({gm.rated_games_since_revalidation}/{REVALIDATION_GAMES_REQUIRED} since update)."
                )
            elif (
                t.game_type in dq_game_types
                and gm.rated_games_since_revalidation < REVALIDATION_GAMES_REQUIRED
            ):
                # DQ history exists and cooldown not yet served.
                # Covers users whose model_integrity_ok was re-validated
                # to True but who still owe 30 post-change games.
                t.join_blocked = True
                remaining = REVALIDATION_GAMES_REQUIRED - gm.rated_games_since_revalidation
                t.games_remaining = remaining
                t.join_blocked_reason = (
                    f"Repo changed during a tournament: play {remaining} more rated "
                    f"{t.game_type} game{'s' if remaining != 1 else ''} "
                    f"to qualify again "
                    f"({gm.rated_games_since_revalidation}/{REVALIDATION_GAMES_REQUIRED} since update)."
                )
            elif gm.rated_games_since_revalidation < REVALIDATION_GAMES_REQUIRED:
                t.join_blocked = True
                remaining = REVALIDATION_GAMES_REQUIRED - gm.rated_games_since_revalidation
                t.games_remaining = remaining
                t.join_blocked_reason = (
                    f"New player: play {remaining} more rated "
                    f"{t.game_type} game{'s' if remaining != 1 else ''} to qualify "
                    f"({gm.rated_games_since_revalidation}/{REVALIDATION_GAMES_REQUIRED} played)."
                )

    return render(
        request, "tournaments/list.html", {
            "tournaments": tournament_list_items,
            "joined_tournament_ids": joined_tournament_ids,
        }
    )


def tournament_detail(request, pk):
    tournament = get_object_or_404(Tournament, pk=pk)

    # ── Fallback registration-period SHA audit (no Celery Beat) ───
    # Runs the pre-start anti-cheat sweep on page load for OPEN/FULL
    # tournaments, throttled to once per 15s per tournament via the
    # cache so refreshes don't hammer the HF Hub API.
    if tournament.status in (Tournament.Status.OPEN, Tournament.Status.FULL):
        from django.core.cache import cache
        _audit_key = f"regperiod_sha_audit:{tournament.pk}"
        if cache.add(_audit_key, 1, timeout=15):
            try:
                from apps.tournaments.tasks import run_registration_period_sha_audit
                run_registration_period_sha_audit()
            except Exception:
                log.exception(
                    "tournament_detail: registration-period SHA audit failed "
                    "for tournament=%s", tournament.pk,
                )
        # If the sweep just disqualified the requesting user, redirect now
        # so the offender is bounced on the very same request.
        if request.user.is_authenticated and tournament.participants.filter(
            user=request.user, disqualified_for_sha_mismatch=True,
        ).exists():
            request.session["dq_tournament_id"] = tournament.pk
            request.session["dq_tournament_name"] = tournament.name
            return redirect("tournaments:disqualified")

    # ── Auto-recover stuck tournaments ────────────────────────────
    # If a tournament is ongoing/full but has zero participants
    # (e.g. all participants left, DB was cleaned up), reset it.
    if tournament.status in (Tournament.Status.ONGOING, Tournament.Status.FULL):
        if tournament.participant_count == 0:
            tournament.matches.all().delete()
            tournament.status = Tournament.Status.OPEN
            tournament.current_round = 0
            tournament.champion = None
            tournament.save(update_fields=["status", "current_round", "champion"])

    # ── Auto-sync QA status ─────────────────────────────────────
    # When participants are added / removed via admin the status
    # field can get out of sync with the actual participant count.
    if tournament.type == Tournament.Type.QA and tournament.status in (
        Tournament.Status.OPEN, Tournament.Status.FULL,
    ):
        if tournament.is_full and tournament.status == Tournament.Status.OPEN:
            tournament.status = Tournament.Status.FULL
            tournament.save(update_fields=["status"])
        elif not tournament.is_full and tournament.status == Tournament.Status.FULL:
            tournament.status = Tournament.Status.OPEN
            tournament.save(update_fields=["status"])
            TournamentParticipant.objects.filter(
                tournament=tournament,
            ).update(ready=False)

    # ── Auto-start QA when every participant is ready ──────────
    if (
        tournament.type == Tournament.Type.QA
        and tournament.status == Tournament.Status.FULL
        and tournament.participant_count >= 2
        and not tournament.participants.filter(ready=False).exists()
    ):
        from .engine import start_tournament

        first_matches = start_tournament(tournament)
        if tournament.status == Tournament.Status.ONGOING:
            from apps.tournaments.sha_audit import schedule_immediate_start_check
            schedule_immediate_start_check(
                tournament, round_num=tournament.current_round,
            )
        if first_matches:
            channel_layer = get_channel_layer()
            if channel_layer:
                async_to_sync(channel_layer.group_send)(
                    f"tournament_{tournament.pk}",
                    {
                        "type": "tournament_event",
                        "data": {
                            "type": "qa_game_start",
                            "tournament_id": tournament.pk,
                            "match_id": first_matches[0].pk,
                        },
                    },
                )
            if request.user.is_authenticated and tournament.participants.filter(
                user=request.user,
            ).exists():
                return redirect(
                    "tournaments:live_match",
                    pk=tournament.pk,
                    match_id=first_matches[0].pk,
                )

    matches = (
        tournament.matches
        .select_related("player1", "player2", "winner")
        .order_by("round_num", "bracket_position")
    )

    # Check if the current user is a participant
    is_participant = False
    user_ready = False
    if request.user.is_authenticated:
        participant = tournament.participants.filter(user=request.user).first()
        is_participant = participant is not None
        user_ready = participant.ready if participant else False

    # QA lobby data: list of participants with ready status
    # Disqualified players are unregistered from the roster, so exclude them.
    qa_participants = []
    if tournament.type == Tournament.Type.QA:
        for p in tournament.participants.select_related("user").exclude(
            disqualified_for_sha_mismatch=True,
        ):
            fide = p.user.get_fide_title()
            qa_participants.append({
                "username": p.user.username,
                "elo": p.user.get_elo_for_game(tournament.game_type),
                "flag": p.user.country_flag,
                "ready": p.ready,
                "fide_abbr": fide["abbr"],
                "fide_css": fide["css"],
                "fide_title": fide["title"],
            })

    # If the tournament is ongoing with a live match, get the match id
    # so we can auto-redirect QA participants to the game view.
    qa_live_match_id = None
    qa_match = None
    if tournament.type == Tournament.Type.QA:
        if tournament.status == Tournament.Status.ONGOING:
            live = tournament.matches.filter(
                match_status=Match.MatchStatus.LIVE, is_armageddon=False,
            ).first()
            if live:
                qa_live_match_id = live.pk
                qa_match = live
        elif tournament.status == Tournament.Status.COMPLETED:
            qa_match = tournament.matches.select_related(
                "player1", "player2", "winner",
            ).first()

    # Build bracket data grouped by round
    rounds = {}
    for m in matches:
        rounds.setdefault(m.round_num, []).append(m)

    bracket_rounds = []
    for r in range(1, tournament.rounds_total + 1):
        r_matches = rounds.get(r, [])
        bracket_rounds.append({
            "round_num": r,
            "label": _round_label(r, tournament.rounds_total),
            "matches": r_matches,
            "is_current": r == tournament.current_round,
            "is_completed": all(m.is_completed for m in r_matches) if r_matches else False,
            "is_future": r > tournament.current_round,
        })

    # Live matches (for "Watch" buttons)
    live_matches = matches.filter(match_status=Match.MatchStatus.LIVE)

    # For Gauntlet: find the participant's own live match so the template can
    # surface a direct "Resume Your Match" CTA without auto-redirecting.
    my_live_match = None
    if (
        request.user.is_authenticated
        and is_participant
        and tournament.type != Tournament.Type.QA
        and tournament.status == Tournament.Status.ONGOING
    ):
        my_live_match = tournament.matches.filter(
            Q(player1=request.user) | Q(player2=request.user),
            match_status=Match.MatchStatus.LIVE,
            is_armageddon=False,
        ).first()

    can_join = False
    join_blocked_reason = ""
    games_remaining = 0
    user_is_verified = True  # default: don't show the badge for non-applicable cases

    if (
        request.user.is_authenticated
        and not is_participant
        and tournament.status == Tournament.Status.OPEN
    ):
        if tournament.type == Tournament.Type.QA:
            can_join = True
        else:
            # Local eligibility pre-check — mirrors the list page logic so the
            # disabled button and progress bar are always consistent.
            from apps.users.integrity import REVALIDATION_GAMES_REQUIRED
            from apps.users.models import UserGameModel

            gm = UserGameModel.objects.filter(
                user=request.user, game_type=tournament.game_type,
            ).first()

            if not gm or not gm.hf_model_repo_id:
                can_join = False
                join_blocked_reason = (
                    f"No {tournament.game_type} model registered. "
                    "Upload a model before joining."
                )
            elif request.user.is_guest:
                can_join = False
                join_blocked_reason = "Create a permanent account to compete"
            elif not gm.is_verified or gm.verification_method != "file":
                can_join = False
                join_blocked_reason = "ownership_unverified"
                user_is_verified = False
            elif gm.rated_games_since_revalidation < REVALIDATION_GAMES_REQUIRED:
                can_join = False
                remaining = REVALIDATION_GAMES_REQUIRED - gm.rated_games_since_revalidation
                games_remaining = remaining
                if not gm.locked_commit_id:
                    join_blocked_reason = (
                        f"New player: play {remaining} more rated "
                        f"{tournament.game_type} game{'s' if remaining != 1 else ''} to qualify "
                        f"({gm.rated_games_since_revalidation}/{REVALIDATION_GAMES_REQUIRED} played)."
                    )
                else:
                    join_blocked_reason = (
                        f"Repo changed: play {remaining} more rated "
                        f"{tournament.game_type} game{'s' if remaining != 1 else ''} to qualify "
                        f"({gm.rated_games_since_revalidation}/{REVALIDATION_GAMES_REQUIRED} since update)."
                    )
            else:
                can_join = True

    # Tell a player from a non-allowed country before they click Register (join stays blocked server-side).
    country_notice = ""
    country_prompt = ""
    if (
        request.user.is_authenticated
        and not is_participant
        and tournament.status == Tournament.Status.OPEN
    ):
        from .profile_country import MISSING, NOT_ALLOWED, profile_country_verdict
        verdict = profile_country_verdict(request.user, tournament)
        if verdict is not None and verdict.kind == NOT_ALLOWED:
            country_notice = verdict.message
            can_join = False
            join_blocked_reason = ""
            games_remaining = 0
        elif verdict is not None and verdict.kind == MISSING:
            country_prompt = verdict.message

    return render(
        request,
        "tournaments/detail.html",
        {
            "tournament": tournament,
            "bracket_rounds": bracket_rounds,
            "live_matches": live_matches,
            "cat_meta": tournament.category_info,
            "is_participant": is_participant,
            "user_ready": user_ready,
            "qa_participants": qa_participants,
            "qa_live_match_id": qa_live_match_id,
            "qa_match": qa_match,
            "my_live_match": my_live_match,
            "can_join": can_join,
            "join_blocked_reason": join_blocked_reason,
            "games_remaining": games_remaining,
            "user_is_verified": user_is_verified,
            "country_notice": country_notice,
            "country_prompt": country_prompt,
            "REVALIDATION_GAMES_REQUIRED": 30,
        },
    )


def live_match(request, pk, match_id):
    """Spectator view for a single ongoing (or completed) tournament match."""
    tournament = get_object_or_404(Tournament, pk=pk)
    match = get_object_or_404(
        Match.objects.select_related("player1", "player2", "winner", "tournament"),
        pk=match_id,
        tournament=tournament,
    )

    if request.user.is_authenticated:
        from .disqualification import find_active_dq_participant
        dq = find_active_dq_participant(request.user)
        if dq is not None:
            request.session["dq_participant_id"] = dq.pk
            request.session["dq_tournament_id"] = dq.tournament_id
            request.session["dq_tournament_name"] = dq.tournament.name
            return redirect("tournaments:disqualified")

    # Determine time per side based on time_control string
    parts = match.time_control.split("+")
    base_min = int(parts[0]) if len(parts) >= 1 else 3
    increment = int(parts[1]) if len(parts) >= 2 else 0

    # Player identity — used for board orientation and resign button
    is_white = request.user.is_authenticated and request.user == match.player1
    is_black = request.user.is_authenticated and request.user == match.player2
    is_match_participant = is_white or is_black

    # Final clock times for completed matches (so the page shows remaining time, not baseSec)
    final_game = match.games.order_by("-timestamp").first()
    base_sec = base_min * 60
    final_white_time = round(final_game.white_time, 1) if final_game else base_sec
    final_black_time = round(final_game.black_time, 1) if final_game else base_sec

    israelis_view = None
    if tournament.game_type in (Tournament.GameType.ISRAELIS, Tournament.GameType.ISRAELIS_HOLDEM):
        from apps.games import israelis_family as fam
        engine = fam.engine(tournament.game_type)
        state = engine.load(final_game) if final_game else engine.new_state(ai=True)
        # Tournament games are played by models: nobody (not even a match participant) gets a hand.
        israelis_view = fam.view_for(tournament.game_type, state, None)

    return render(
        request,
        "tournaments/game_view.html",
        {
            "tournament": tournament,
            "match": match,
            "base_seconds": base_sec,
            "increment": increment,
            "is_white": is_white,
            "is_black": is_black,
            "is_match_participant": is_match_participant,
            "game_type": tournament.game_type,
            "final_white_time": final_white_time,
            "final_black_time": final_black_time,
            "israelis_view": israelis_view,
            "final_game": final_game,
        },
    )


@login_required
@registered_required
def resign_match(request, pk, match_id):
    """Handle a player resigning from a live tournament match.

    Saves the linked Game with a resignation result which triggers
    the post_save signal chain (ELO update → handle_game_result →
    bracket advancement → tournament completion if final).
    """
    if request.method != "POST":
        return redirect("tournaments:live_match", pk=pk, match_id=match_id)

    tournament = get_object_or_404(Tournament, pk=pk)
    match = get_object_or_404(
        Match.objects.select_related("player1", "player2"),
        pk=match_id,
        tournament=tournament,
    )

    if match.match_status != Match.MatchStatus.LIVE:
        messages.error(request, "This match is not currently live.")
        return redirect("tournaments:live_match", pk=pk, match_id=match_id)

    user = request.user
    if user != match.player1 and user != match.player2:
        messages.error(request, "You are not a participant in this match.")
        return redirect("tournaments:live_match", pk=pk, match_id=match_id)

    # Find the active (non-terminal) Game linked to this match
    from apps.games.models import Game

    game = (
        match.games
        .exclude(status__in=Game.TERMINAL_STATUSES)
        .select_related("white", "black")
        .first()
    )
    if game is None:
        messages.error(request, "No active game found for this match.")
        return redirect("tournaments:live_match", pk=pk, match_id=match_id)

    # Set result based on who is resigning and their colour in the Game
    if user.pk == getattr(game.white, "pk", None):
        game.status = Game.Status.BLACK_WINS
        game.result = Game.Result.BLACK_WIN
        game.winner = game.black
        resign_result = "0-1"
        winner = game.black
    elif user.pk == getattr(game.black, "pk", None):
        game.status = Game.Status.WHITE_WINS
        game.result = Game.Result.WHITE_WIN
        game.winner = game.white
        resign_result = "1-0"
        winner = game.white
    else:
        messages.error(request, "You are not a player in the active game.")
        return redirect("tournaments:live_match", pk=pk, match_id=match_id)

    game.result_reason = "resignation"
    game.save()
    # post_save signal handles: ELO, match update, bracket advancement,
    # and tournament completion if this was the final match.

    # Broadcast game_over to spectators via WebSocket
    channel_layer = get_channel_layer()
    if channel_layer:
        async_to_sync(channel_layer.group_send)(
            f"match_{match_id}",
            {
                "type": "game_over",
                "data": {
                    "type": "game_over",
                    "result": resign_result,
                    "winner": winner.username if winner else "",
                    "reason": "resignation",
                },
            },
        )

    messages.success(request, "You resigned the game.")
    return redirect("tournaments:live_match", pk=pk, match_id=match_id)


def _profile_country_stop(request, tournament, return_path):
    """Early profile-country filter; returns a redirect response or None to carry on.

    Runs before every other join/terms check. Missing country on a restricted
    tournament -> profile settings (then back to *return_path*); a country that is
    not allowed -> blocked with the tournament page as the landing spot.
    """
    from urllib.parse import quote

    from django.urls import reverse

    from .profile_country import MISSING, profile_country_verdict

    verdict = profile_country_verdict(request.user, tournament)
    if verdict is None:
        return None
    log.info(
        "profile-country filter: user=%s t=%s verdict=%s profile=%r",
        request.user.username, tournament.pk, verdict.kind, request.user.country,
    )
    if verdict.kind == MISSING:
        messages.warning(request, verdict.message)
        return redirect(
            reverse("users:profile") + "?tab=edit&next=" + quote(return_path, safe="/") + "#countryCard"
        )
    messages.error(request, verdict.message)
    return redirect("tournaments:detail", pk=tournament.pk)


@login_required
@registered_required
@require_POST
def join_tournament(request, pk):
    """Register the current user for *pk* tournament.

    Hard Block (all tournament types): every eligibility check runs
    before any participant logic. Failures redirect the user back to
    the games lobby with a Django ``messages`` notification — never
    HTTP 403 — so the user always lands somewhere actionable.

    Special case: QA tournaments allow a user whose ONLY problem is a
    recent repo change to join, but still surface a warning message.
    Every other failure (no model, unverified, < 30 rated games for a
    new player, ELO range) blocks for ALL tournament types including QA.
    """
    print(f"DEBUG: join_tournament check for {request.user.username}, tournament={pk}")

    from apps.users.integrity import (
        can_join_tournament,
        live_sha_check,
        REVALIDATION_GAMES_REQUIRED,
    )
    from apps.users.models import UserGameModel

    tournament = get_object_or_404(Tournament, pk=pk, status=Tournament.Status.OPEN)

    # ── Gate 0: early profile-country filter (convenience layer, runs first) ─────
    _stop = _profile_country_stop(
        request, tournament,
        reverse("tournaments:money_terms", args=[pk]) if tournament.is_money_tournament
        else reverse("tournaments:detail", args=[pk]),
    )
    if _stop is not None:
        return _stop

    # ── Gate P: password-protected tournament ─────────────────────────────
    if tournament.join_password:
        submitted_pw = request.POST.get("join_password", "").strip()
        if not submitted_pw:
            # No password submitted — silently redirect to the page that
            # shows the password field (no error yet).
            if tournament.is_money_tournament:
                return redirect("tournaments:money_terms", pk=pk)
            return redirect("tournaments:detail", pk=pk)
        if submitted_pw != tournament.join_password:
            messages.error(request, "Incorrect tournament password.")
            if tournament.is_money_tournament:
                return redirect("tournaments:money_terms", pk=pk)
            return redirect("tournaments:detail", pk=pk)

    log.info(
        "join_tournament: user=%s tournament=%s game_type=%s type=%s",
        request.user.username, tournament.pk, tournament.game_type, tournament.type,
    )

    # ══════════════════════════════════════════════════════════════
    # ELIGIBILITY WALL — ALL tournament types (QA included).
    # Failures redirect to the games lobby with a Django messages
    # notification (NOT HTTP 403). This keeps the user on a usable
    # page where the alert renders inline.
    # ══════════════════════════════════════════════════════════════

    # Standard message for any "repo changed / unverified / cooldown"
    # failure — the user always needs the same recovery path.
    REVERIFY_MSG = (
        "Your AI model repo was changed since approval. Re-verify at "
        f"/users/aimodels/ and complete {REVALIDATION_GAMES_REQUIRED} rated games before joining tournaments."
    )

    # ── Gate A: model record exists ───────────────────────────────
    game_model = UserGameModel.objects.filter(
        user=request.user, game_type=tournament.game_type,
    ).first()
    if game_model is None:
        log.warning(
            "join_tournament BLOCKED (no game model): user=%s t=%s",
            request.user.username, tournament.pk,
        )
        messages.error(
            request,
            "You must register a model for this game type before joining tournaments.",
        )
        return redirect("games:lobby")

    # ── Gate B: ownership verified ────────────────────────────────
    if not game_model.is_verified or game_model.verification_method != "file":
        log.warning(
            "join_tournament BLOCKED (unverified): user=%s t=%s",
            request.user.username, tournament.pk,
        )
        messages.error(request, REVERIFY_MSG)
        return redirect("games:lobby")

    # ── Gate B.5: live HF SHA check ──────────────────────────────
    # Hits the HF Hub API to compare the approved SHA stored on
    # UserGameModel against the latest commit on the user's repo.
    # We always run the check so the operator sees the result line
    # in the terminal, but the BLOCK behaviour differs by type:
    #
    #   * Non-QA tournaments  → mismatch redirects to /games/lobby/.
    #   * QA tournaments      → mismatch is informational only. The
    #     mid-tournament audit (running every round) is the real test
    #     bench for the anti-cheat pipeline; gating join would lock
    #     out testers like yuval whose stored approved_full_sha may
    #     simply be stale, even though they never edited their repo.
    sha_check_ctx = "join-qa" if tournament.type == Tournament.Type.QA else "join"
    sha_ok, db_sha, latest_sha = live_sha_check(game_model, context=sha_check_ctx)
    is_qa = tournament.type == Tournament.Type.QA

    # ── Extend the integrity check to the data repo ──
    # Mirror live_sha_check's comparison: resolve the live SHA and compare
    # it against the approved baseline stored on the game model. Fail open
    # on a missing baseline/repo or a network error so honest users aren't
    # punished by transient outages.
    from apps.users.integrity import _resolve_ref_sha, _get_stored_token
    _extra_token = _get_stored_token(game_model.user) or ""
    _extra_ref = (game_model.submitted_ref or "main").strip() or "main"

    def _extra_repo_sha_ok(repo_id, repo_type, approved_sha, label):
        repo_id = (repo_id or "").strip()
        approved_sha = (approved_sha or "").strip() or None
        if not repo_id or not approved_sha:
            return True
        try:
            live = _resolve_ref_sha(
                repo_id, _extra_token, ref=_extra_ref, repo_type=repo_type,
            )
        except Exception:
            live = None
        if live is None:
            return True  # fail open on network error
        if live == approved_sha:
            return True
        log.warning(
            "join_tournament SHA mismatch: user=%s t=%s type=%s "
            "db_sha=%s hf_sha=%s qa_allow=%s repo=%s(%s)",
            request.user.username, tournament.pk, tournament.type,
            approved_sha[:12], live[:12], is_qa, repo_id, label,
        )
        return False

    data_sha_ok = _extra_repo_sha_ok(
        game_model.hf_data_repo_id, "dataset",
        game_model.approved_data_repo_sha, "data-repo",
    )
    sha_ok = sha_ok and data_sha_ok

    if not sha_ok:
        # Highly visible terminal banner so the operator sees the
        # integrity test fire in real time, regardless of outcome.
        verdict = "WARNING (QA: allowed to join)" if is_qa else "BLOCKED → /games/lobby/"
        banner_lines = [
            "",
            "!" * 78,
            "!!  JOIN-TIME SHA MISMATCH",
            "!!  Tournament : #{} {!r} (type={})".format(
                tournament.pk, tournament.name, tournament.type,
            ),
            "!!  User       : {} (id={})".format(
                request.user.username, request.user.pk,
            ),
            "!!  Repo       : {}".format(game_model.hf_model_repo_id or "<no-repo>"),
            "!!  DB SHA     : {}".format(db_sha or "<none>"),
            "!!  HF SHA     : {}".format(latest_sha or "<none>"),
            "!!  Action     : {}".format(verdict),
            "!" * 78,
            "",
        ]
        banner = "\n".join(banner_lines)
        try:
            print(banner, flush=True)
        except UnicodeEncodeError:
            print(banner.encode("ascii", "replace").decode("ascii"), flush=True)
        log.warning(
            "join_tournament SHA mismatch: user=%s t=%s type=%s "
            "db_sha=%s hf_sha=%s qa_allow=%s",
            request.user.username, tournament.pk, tournament.type,
            (db_sha or "")[:12], (latest_sha or "")[:12], is_qa,
        )

        if not is_qa:
            messages.error(
                request,
                "Integrity check failed: your Hugging Face repository "
                "changed since it was approved. You have been redirected "
                "to the lobby.",
            )
            return redirect("games:lobby")

        # QA: surface a soft warning and continue. The mid-round
        # audit will still catch any change that happens DURING the
        # tournament and disqualify the user with the standard banner.
        messages.warning(
            request,
            "[QA] Your stored model SHA differs from the live Hugging "
            "Face SHA. You may join this QA tournament, but the live "
            "audit will fire during play.",
        )

    # ── Gate C: rated-game / repo-change eligibility ──────────────
    allowed, reason = can_join_tournament(
        request.user, tournament.game_type,
        tournament_type=tournament.type,
    )
    if not allowed:
        # Identify whether this is specifically a "repo changed" failure
        # vs a "new player has not played 30 games" failure.
        # locked_commit_id is set the FIRST time integrity is locked, so
        # a user who has it set + low cooldown counter = repo-changed user.
        is_repo_change = bool(
            game_model.locked_commit_id
            and game_model.rated_games_since_revalidation < REVALIDATION_GAMES_REQUIRED
        )

        if tournament.type == Tournament.Type.QA and is_repo_change:
            # QA-only soft branch: warn the user but allow the join.
            log.warning(
                "join_tournament QA WARNING (repo changed): user=%s t=%s reason=%r",
                request.user.username, tournament.pk, reason,
            )
            messages.warning(
                request,
                "⚠️ Your model repository was changed recently. You may join this "
                "QA practice match, but you cannot join ranked tournaments until "
                f"you have played {REVALIDATION_GAMES_REQUIRED} rated games "
                f"({game_model.rated_games_since_revalidation}/{REVALIDATION_GAMES_REQUIRED} so far).",
            )
        else:
            # All other failures (and all non-QA failures) → soft block:
            # use the standard re-verify message when this is a repo
            # change, otherwise surface the underlying reason.
            log.warning(
                "join_tournament BLOCKED (eligibility): user=%s t=%s type=%s reason=%r",
                request.user.username, tournament.pk, tournament.type, reason,
            )
            messages.error(request, REVERIFY_MSG if is_repo_change else reason)
            return redirect("games:lobby")

    # ── Gate C.5: repo changed → 30 rated games since revalidation ──
    # A user who changed their model repo must complete 30 rated games
    # before they may register again. QA tournaments log the condition
    # instead of blocking so the anti-cheat flow can be exercised.
    if game_model.repo_changed and game_model.rated_games_since_revalidation < REVALIDATION_GAMES_REQUIRED:
        remaining = REVALIDATION_GAMES_REQUIRED - game_model.rated_games_since_revalidation
        if tournament.type == Tournament.Type.QA:
            log.debug(
                "[QA DEBUG] User %s has changed their repo and only has %s rated "
                "games since revalidation (needs %s). Allowing registration because "
                "this is a QA tournament — this would be BLOCKED in a real tournament.",
                request.user.username, game_model.rated_games_since_revalidation,
                REVALIDATION_GAMES_REQUIRED,
            )
        else:
            log.warning(
                "join_tournament BLOCKED (repo changed cooldown): user=%s t=%s remaining=%s",
                request.user.username, tournament.pk, remaining,
            )
            messages.error(
                request,
                f"Your model repository was changed. Play {remaining} more rated "
                f"{tournament.game_type} game{'s' if remaining != 1 else ''} before "
                f"joining tournaments "
                f"({game_model.rated_games_since_revalidation}/{REVALIDATION_GAMES_REQUIRED} since update).",
            )
            return redirect("games:lobby")

    # ── Gate D: ELO category range (skip for QA — has no category) ──
    if tournament.category and tournament.type != Tournament.Type.QA:
        elo_min, elo_max = Tournament.CATEGORY_ELO_RANGE.get(
            tournament.category, (0, 99999)
        )
        user_elo = request.user.get_elo_for_game(tournament.game_type)
        if not (elo_min <= user_elo <= elo_max):
            log.warning(
                "join_tournament BLOCKED (ELO range): user=%s t=%s elo=%s range=(%s,%s)",
                request.user.username, tournament.pk, user_elo, elo_min, elo_max,
            )
            messages.error(
                request,
                f"Your {tournament.game_type.title()} ELO ({user_elo}) is outside the "
                f"{tournament.get_category_display()} range ({elo_min}–{elo_max}).",
            )
            return redirect("games:lobby")

    # ── Gate M‑geo: allowed-countries check (money tournaments) ──
    _join_ip: str = ""
    _join_country: str | None = None
    _geo_eligible: bool | None = None
    if tournament.is_money_tournament:
        from .eligibility import check_geo_eligibility, geo_block_message
        _join_ip, _join_country, _geo_eligible = check_geo_eligibility(
            request, tournament.allowed_countries,
        )
        if _geo_eligible is False:
            log.warning(
                "join_tournament BLOCKED (geo): user=%s t=%s ip=%s country=%s",
                request.user.username, tournament.pk, _join_ip, _join_country,
            )
            messages.error(
                request, geo_block_message(tournament.allowed_country_codes, _join_country),
            )
            return redirect("tournaments:detail", pk=pk)

    # ── Gate M‑terms/paypal: profile PayPal email + terms acceptance (money tournaments) ─
    _age_declared = request.POST.get("confirmed_age_18_plus") == "1"
    _residency_declared = request.POST.get(residency_field_name(tournament)) == "1"
    if tournament.is_money_tournament:
        # The form must carry the terms the player was actually shown.
        if not posted_terms_match(tournament, request.POST):
            log.warning(
                "join_tournament REJECTED (terms changed): user=%s t=%s posted=%r/%r",
                request.user.username, tournament.pk,
                request.POST.get("terms_slug", ""), request.POST.get("terms_version", ""),
            )
            messages.error(
                request,
                "The terms for this tournament changed since you opened the page. "
                "Please read the current terms and accept them again.",
            )
            return redirect("tournaments:money_terms", pk=pk)

        required = required_confirmations(tournament)
        _paypal_ok = paypal_email_ok(request.user, tournament)
        _terms_ok = (not required["terms"]) or request.POST.get("terms_accepted") == "1"
        _age_ok = (not required["age"]) or _age_declared
        _residency_ok = (not required["residency"]) or _residency_declared
        if not _paypal_ok or not _terms_ok or not _age_ok or not _residency_ok:
            log.info(
                "join_tournament PAYPAL/TERMS: user=%s t=%s — redirecting to terms page",
                request.user.username, tournament.pk,
            )
            if not _paypal_ok:
                # Message will be shown by money_tournament_terms when it redirects to profile.
                pass
            else:
                messages.info(request, "Please read and accept the tournament terms before joining.")
            return redirect("tournaments:money_terms", pk=pk)

    # ── Already-joined guard ──────────────────────────────────────
    if tournament.participants.filter(user=request.user).exists():
        log.info("join_tournament: user=%s already registered in t=%s",
                 request.user.username, tournament.pk)
        messages.info(request, "You are already registered in this tournament.")
        return redirect("tournaments:detail", pk=pk)

    # ── Snapshot repo commit time at registration (non-fatal) ─────
    if game_model:
        try:
            from apps.users.ownership_verification import snapshot_repo_commit_time
            snapshot_repo_commit_time(game_model)
        except Exception:
            pass

    if not tournament.is_full:
        tournament.players.add(request.user)
        log.info(
            "join_tournament SUCCESS: user=%s registered for t=%s",
            request.user.username, tournament.pk,
        )

        # ── Store the participant's chosen AI thinking-time budget ──
        participant_thinking = parse_thinking_seconds(request)
        TournamentParticipant.objects.filter(
            tournament=tournament, user=request.user,
        ).update(
            ai_thinking_seconds=participant_thinking,
            profile_country_code=(request.user.country or "").upper(),
        )

        # ── Pin registration-time SHA baseline for anti-cheat ────────────
        # Capture the participant's current repo SHA immediately at registration
        # so any change between registration and tournament start is auditable.
        try:
            from apps.tournaments.sha_audit import capture_round_baseline
            _new_participant = TournamentParticipant.objects.filter(
                tournament=tournament, user=request.user,
            ).first()
            if _new_participant:
                capture_round_baseline(tournament, round_num=0)
        except Exception:
            log.exception(
                "join_tournament: failed to capture registration-time SHA baseline "
                "for user=%s tournament=%s", request.user.username, tournament.pk,
            )

        # ── Continuous registration-period SHA poll (inline; no Beat required) ──
        # Sweeps every pre-start participant so cheating between registration
        # and tournament start is caught even without Celery Beat.
        try:
            from apps.tournaments.tasks import run_registration_period_sha_audit
            run_registration_period_sha_audit()
        except Exception:
            log.exception(
                "join_tournament: inline registration-period SHA audit failed "
                "for user=%s tournament=%s", request.user.username, tournament.pk,
            )

        # ── Store money-tournament audit fields ─────────────────────
        # Before the confirmation email so its PDF can use the accepted terms.
        if tournament.is_money_tournament:
            _paypal_email = request.user.paypal_email
            _accepted_slug, _accepted_version = accepted_terms_fields(tournament)
            TournamentParticipant.objects.filter(
                tournament=tournament, user=request.user,
            ).update(
                join_ip=_join_ip or None,
                join_country_code=_join_country or "",
                geo_eligible=_geo_eligible,
                terms_accepted_at=timezone.now(),
                terms_version_accepted=_accepted_version,
                accepted_terms_slug=_accepted_slug,
                paypal_email=_paypal_email,
                confirmed_age_18_plus=_age_declared,
                confirmed_israeli_resident=_residency_declared and tournament.is_israel_only,
                declared_residency_countries=(
                    ",".join(tournament.allowed_country_codes) if _residency_declared else ""
                ),
                eligibility_confirmed_at=timezone.now(),
            )

        # ── Send T&C confirmation email (every registration) ───────────────
        # Called inline — no Celery worker in this deployment.
        try:
            from apps.tournaments.tasks import send_registration_confirmation
            send_registration_confirmation(
                tournament.pk,
                request.user.pk,
                int(request.POST.get("ai_thinking_seconds", 5)),
            )
        except Exception:
            log.exception(
                "join_tournament: T&C email failed entirely for "
                "user=%s tournament=%s", request.user.username, tournament.pk,
            )

        # Auto‑close registration and start when full
        if tournament.is_full:
            tournament.status = Tournament.Status.FULL
            tournament.save(update_fields=["status"])

            from .engine import start_tournament
            start_tournament(tournament)
            if tournament.status == Tournament.Status.ONGOING:
                from apps.tournaments.sha_audit import schedule_immediate_start_check
                schedule_immediate_start_check(
                    tournament, round_num=tournament.current_round,
                )

        # Also auto-start if the scheduled start_time has passed and
        # we have at least 2 players (mirrors check_stale_tournaments).
        elif (tournament.type != Tournament.Type.QA
              and tournament.start_time <= timezone.now()
              and tournament.participant_count >= 2):
            from .engine import start_tournament
            start_tournament(tournament)

        # Broadcast updated count to lobby WS group
        channel_layer = get_channel_layer()
        if channel_layer:
            async_to_sync(channel_layer.group_send)(
                "lobby",
                {
                    "type": "tournament.count",
                    "data": {
                        "type": "tournament_count",
                        "tournament_id": tournament.pk,
                        "count": tournament.participant_count,
                        "capacity": tournament.capacity,
                        "status": tournament.status,
                    },
                },
            )

            # If tournament just started, broadcast to tournament group
            if tournament.status == Tournament.Status.ONGOING:
                async_to_sync(channel_layer.group_send)(
                    f"tournament_{tournament.pk}",
                    {
                        "type": "round_started",
                        "data": {
                            "type": "round_started",
                            "tournament_id": tournament.pk,
                            "round": tournament.current_round,
                        },
                    },
                )

            # Notify QA tournament detail page of new participant
            if tournament.type == Tournament.Type.QA:
                _broadcast_qa_ready_state(tournament)

    return redirect("tournaments:detail", pk=pk)


@login_required
@registered_required
def leave_tournament(request, pk):
    """Allow a player to leave a tournament before it starts."""
    if request.method != "POST":
        return redirect("tournaments:detail", pk=pk)

    tournament = get_object_or_404(Tournament, pk=pk)

    if tournament.status not in (Tournament.Status.OPEN, Tournament.Status.FULL):
        messages.error(request, "You cannot leave a tournament that has already started.")
        return redirect("tournaments:detail", pk=pk)

    deleted, _ = TournamentParticipant.objects.filter(
        tournament=tournament, user=request.user,
    ).delete()

    if deleted:
        # If the tournament was full, reopen registration
        if tournament.status == Tournament.Status.FULL:
            tournament.status = Tournament.Status.OPEN
            tournament.save(update_fields=["status"])

        # Reset all remaining participants' ready state when someone leaves
        if tournament.type == Tournament.Type.QA:
            TournamentParticipant.objects.filter(
                tournament=tournament,
            ).update(ready=False)

        messages.success(request, "You have left the tournament.")

        # Broadcast updated count
        channel_layer = get_channel_layer()
        if channel_layer:
            async_to_sync(channel_layer.group_send)(
                "lobby",
                {
                    "type": "tournament.count",
                    "data": {
                        "type": "tournament_count",
                        "tournament_id": tournament.pk,
                        "count": tournament.participant_count,
                        "capacity": tournament.capacity,
                        "status": tournament.status,
                    },
                },
            )
            # Notify the tournament detail page
            if tournament.type == Tournament.Type.QA:
                _broadcast_qa_ready_state(tournament)
    else:
        messages.info(request, "You are not registered in this tournament.")

    return redirect("tournaments:detail", pk=pk)


@login_required
@registered_required
def ready_tournament(request, pk):
    """Mark the current player as ready in a QA tournament.

    When both players are ready the tournament starts automatically
    and the user is redirected to the live match view.
    """
    if request.method != "POST":
        return redirect("tournaments:detail", pk=pk)

    tournament = get_object_or_404(
        Tournament, pk=pk, type=Tournament.Type.QA, status=Tournament.Status.FULL,
    )

    participant = get_object_or_404(
        TournamentParticipant, tournament=tournament, user=request.user,
    )

    if not participant.ready:
        participant.ready = True
        participant.save(update_fields=["ready"])

    # Check if all participants are ready
    all_ready = not TournamentParticipant.objects.filter(
        tournament=tournament, ready=False,
    ).exists()

    channel_layer = get_channel_layer()

    if all_ready:
        # Start the tournament
        from .engine import start_tournament
        first_matches = start_tournament(tournament)

        # Broadcast game-start to tournament WS group
        if channel_layer and first_matches:
            match = first_matches[0]
            async_to_sync(channel_layer.group_send)(
                f"tournament_{tournament.pk}",
                {
                    "type": "tournament_event",
                    "data": {
                        "type": "qa_game_start",
                        "tournament_id": tournament.pk,
                        "match_id": match.pk,
                    },
                },
            )
            async_to_sync(channel_layer.group_send)(
                "lobby",
                {
                    "type": "tournament.count",
                    "data": {
                        "type": "tournament_count",
                        "tournament_id": tournament.pk,
                        "count": tournament.participant_count,
                        "capacity": tournament.capacity,
                        "status": tournament.status,
                    },
                },
            )

        # Redirect the player who pressed Ready last to the game
        if first_matches:
            return redirect(
                "tournaments:live_match",
                pk=tournament.pk,
                match_id=first_matches[0].pk,
            )
    else:
        # Broadcast updated ready state to everyone watching
        if channel_layer:
            _broadcast_qa_ready_state(tournament)

    return redirect("tournaments:detail", pk=pk)


def _broadcast_qa_ready_state(tournament):
    """Push current QA participant ready states to the tournament WS group."""
    channel_layer = get_channel_layer()
    if not channel_layer:
        return

    participants = []
    for p in TournamentParticipant.objects.filter(
        tournament=tournament,
    ).exclude(disqualified_for_sha_mismatch=True).select_related("user"):
        participants.append({
            "username": p.user.username,
            "elo": p.user.get_elo_for_game(tournament.game_type),
            "flag": p.user.country_flag,
            "ready": p.ready,
        })

    async_to_sync(channel_layer.group_send)(
        f"tournament_{tournament.pk}",
        {
            "type": "tournament_event",
            "data": {
                "type": "qa_ready_update",
                "tournament_id": tournament.pk,
                "participants": participants,
                "count": tournament.participant_count,
                "status": tournament.status,
            },
        },
    )


def _round_label(round_num, total_rounds):
    """Human label for bracket round (e.g. 'Final', 'Semi‑final')."""
    remaining = total_rounds - round_num
    if remaining == 0:
        return "Final"
    elif remaining == 1:
        return "Semi‑final"
    elif remaining == 2:
        return "Quarter‑final"
    else:
        return f"Round {round_num}"


@login_required
@registered_required
def money_tournament_terms(request, pk):
    """Show money-tournament terms of participation.

    Requires the user to have a PayPal email on their profile (set via
    the profile page). If missing, redirects them there with an explanatory
    message.

    GET  — renders the terms page.
    POST — validates the terms acceptance checkbox (required when the
           tournament has a terms_version). On success stores the flag in
           the session and redirects to the normal join URL.
    """
    tournament = get_object_or_404(
        Tournament,
        pk=pk,
        status=Tournament.Status.OPEN,
        is_money_tournament=True,
    )

    # ── Early profile-country filter (convenience layer, before every other check) ──
    _stop = _profile_country_stop(request, tournament, request.path)
    if _stop is not None:
        return _stop

    # ── Guard: profile-level PayPal email required (only when the terms carry a prize) ──
    if not paypal_email_ok(request.user, tournament):
        messages.warning(
            request,
            "Please add your PayPal email to your profile before registering "
            "for a cash tournament. You can do this in the PayPal tab of your profile.",
        )
        from django.urls import reverse
        from urllib.parse import quote
        next_path = request.path          # e.g. /tournaments/76/terms/
        return redirect(
            reverse("users:profile") + "?tab=paypal&next=" + quote(next_path, safe="/")
        )

    if request.method == "POST":
        terms_accepted = request.POST.get("terms_accepted") == "1"

        # Password pre-check: validate here so we can show a nice error on
        # the terms page before the user reaches join_tournament.
        if tournament.join_password:
            submitted_pw = request.POST.get("join_password", "").strip()
            if submitted_pw != tournament.join_password:
                messages.error(request, "Incorrect tournament password.")
                return render(request, "tournaments/money_terms.html", {
                    "tournament": tournament, **build_terms_context(tournament),
                })

        if required_confirmations(tournament)["terms"] and not terms_accepted:
            messages.error(request, "You must tick the checkbox to accept the terms.")
        else:
            if required_confirmations(tournament)["terms"] and terms_accepted:
                log.info(
                    "money_tournament_terms: user=%s accepted terms v=%s for t=%s",
                    request.user.username, accepted_terms_fields(tournament)[1], tournament.pk,
                )
            # Redirect to detail — the form POSTs directly to join, so this
            # branch is only reached if someone POSTs to /terms/ directly.
            return redirect("tournaments:detail", pk=pk)

    return render(request, "tournaments/money_terms.html", {
        "tournament": tournament, **build_terms_context(tournament),
    })


# ──────────────────────────────────────────────
# Gladiator Gauntlet views
# ──────────────────────────────────────────────

def gauntlet_detail(request, pk=None):
    """Show the current (or specific) Gladiator Gauntlet tournament page.

    URL: /tournaments/gauntlet/       → latest gauntlet
         /tournaments/gauntlet/<pk>/  → specific gauntlet
    """
    from apps.games.models import Comment

    if pk:
        tournament = get_object_or_404(
            Tournament, pk=pk, type__in=Tournament.MONEY_LIKE_TYPES,
        )
    else:
        tournament = (
            Tournament.objects
            .filter(type__in=Tournament.MONEY_LIKE_TYPES)
            .order_by("-start_time")
            .first()
        )
        if tournament is None:
            return render(request, "tournaments/gauntlet.html", {
                "tournament": None,
            })

    # Standings table
    standings = list(
        tournament.standings
        .select_related("user")
        .order_by("rank")
    )

    # Matches grouped by round
    matches = (
        tournament.matches
        .filter(is_armageddon=False)
        .select_related("player1", "player2", "winner")
        .order_by("round_num", "bracket_position")
    )
    rounds = {}
    for m in matches:
        rounds.setdefault(m.round_num, []).append(m)

    round_list = []
    for r in range(1, tournament.rounds_total + 1):
        round_list.append({
            "num": r,
            "matches": rounds.get(r, []),
            "is_current": r == tournament.current_round,
            "is_future": r > tournament.current_round,
        })

    # Live matches (for watch buttons)
    live_matches = matches.filter(match_status=Match.MatchStatus.LIVE)

    # Map matches to their linked Game IDs for replay links
    from apps.games.models import Game
    game_map = {}
    match_ids = [m.pk for m in matches]
    if match_ids:
        games = Game.objects.filter(tournament_match_id__in=match_ids).values(
            "tournament_match_id", "pk",
        )
        for g in games:
            game_map[g["tournament_match_id"]] = g["pk"]

    # Comments (reuse Comment model from games app attached to a Game,
    # or we show tournament-level discussion via the first game)
    # For simplicity: show standalone comments section
    comment_count = 0
    page_obj = None

    # Past gauntlets (for archive navigation)
    past_gauntlets = (
        Tournament.objects
        .filter(type__in=Tournament.MONEY_LIKE_TYPES, status=Tournament.Status.COMPLETED)
        .exclude(pk=tournament.pk)
        .order_by("-week_number")[:10]
    )

    # Countdown: seconds until start_time (for upcoming gauntlets)
    countdown_seconds = 0
    if tournament.status in (Tournament.Status.UPCOMING, Tournament.Status.OPEN):
        delta = tournament.start_time - timezone.now()
        countdown_seconds = max(0, int(delta.total_seconds()))

    return render(request, "tournaments/gauntlet.html", {
        "tournament": tournament,
        "standings": standings,
        "round_list": round_list,
        "live_matches": live_matches,
        "game_map": game_map,
        "past_gauntlets": past_gauntlets,
        "countdown_seconds": countdown_seconds,
    })


def gauntlet_standings_partial(request, pk):
    """HTMX partial: return just the <tbody> rows for the standings table."""
    from .models import GauntletStanding

    tournament = get_object_or_404(
        Tournament, pk=pk, type__in=Tournament.MONEY_LIKE_TYPES,
    )
    standings = list(
        tournament.standings
        .select_related("user")
        .order_by("rank")
    )
    html = render_to_string(
        "tournaments/partials/standings_rows.html",
        {"standings": standings, "tournament": tournament},
        request=request,
    )
    return HttpResponse(html)


# ── Tournament Live Chat (REMOVED) ───────────────────────────
# Chat/comment functionality on tournaments has been removed.

# def chat_messages(request, pk):
#     """Return the latest 50 chat messages as an HTML partial."""
#     tournament = get_object_or_404(Tournament, pk=pk)
#     msgs = (
#         tournament.chat_messages
#         .select_related("user")
#         .order_by("-created_at")[:50]
#     )
#     msgs = list(reversed(msgs))
#     return render(request, "tournaments/partials/chat_messages.html", {
#         "messages": msgs,
#         "tournament": tournament,
#     })


# @login_required
# def chat_send(request, pk):
#     """Post a new chat message, return the refreshed partial."""
#     tournament = get_object_or_404(Tournament, pk=pk)
#     if request.method == "POST" and tournament.status == Tournament.Status.ONGOING:
#         content = request.POST.get("content", "").strip()
#         if content:
#             TournamentChatMessage.objects.create(
#                 tournament=tournament,
#                 user=request.user,
#                 content=content[:500],
#             )
#     msgs = (
#         tournament.chat_messages
#         .select_related("user")
#         .order_by("-created_at")[:50]
#     )
#     msgs = list(reversed(msgs))
#     return render(request, "tournaments/partials/chat_messages.html", {
#         "messages": msgs,
#         "tournament": tournament,
#     })


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
#  Fair Play / Integrity Policy page
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

def fair_play(request):
    """Static page explaining the tournament integrity policy to users."""
    return render(request, "tournaments/fair_play.html", {})


def how_it_works(request):
    """Informational page explaining how tournaments work and the anti-cheat system."""
    return render(request, "tournaments/how_it_works.html", {})


@login_required
def disqualified(request):
    """Trap page shown to users disqualified for an SHA mismatch.

    The actual interception happens in
    ``apps.tournaments.middleware.DisqualificationInterceptMiddleware`` —
    this view just renders the page. Context is pulled from the
    session keys the middleware sets, with a graceful fallback so a
    direct visit (e.g. via bookmark) still produces a coherent page.

    The raw ``disqualified_reason`` string (baseline/live SHA prefixes,
    round details) is for admins and logs only — it is never passed to
    the template.
    """
    from .disqualification import find_active_dq_participant

    # ── "Return to Lobby" button ─────────────────────────────────
    # Acknowledging the disqualification unregisters the player from any
    # pre-start (OPEN/FULL) tournament they were disqualified from, freeing
    # the slot. ONGOING tournaments are left intact (bracket integrity).
    if request.method == "POST":
        if request.user.is_authenticated:
            dq_parts = list(
                TournamentParticipant.objects.filter(
                    user=request.user,
                    disqualified_for_sha_mismatch=True,
                    tournament__status__in=[
                        Tournament.Status.OPEN, Tournament.Status.FULL,
                    ],
                ).select_related("tournament")
            )
            for part in dq_parts:
                _t = part.tournament
                _was_full = _t.status == Tournament.Status.FULL
                part.delete()
                if _was_full:
                    _t.status = Tournament.Status.OPEN
                    _t.save(update_fields=["status"])
                log.warning(
                    "disqualified: unregistered user=%s from tournament=%s "
                    "after acknowledging disqualification",
                    request.user.username, _t.pk,
                )
        for _k in ("dq_participant_id", "dq_tournament_id", "dq_tournament_name"):
            request.session.pop(_k, None)
        return redirect("/games/lobby/")

    tournament_name = request.session.get("dq_tournament_name") or ""
    round_num = None

    participant = find_active_dq_participant(request.user)
    if participant is not None:
        tournament_name = participant.tournament.name
        raw_reason = getattr(participant, "disqualified_reason", "") or ""
        m = re.search(r"round\s+(\d+)", raw_reason, re.IGNORECASE)
        if m:
            round_num = int(m.group(1))

    return render(request, "tournaments/disqualified.html", {
        "tournament_name": tournament_name,
        "round_num": round_num,
        "redirect_url": "/games/lobby/",
    })


def preview_disqualified(request):
    """DEV ONLY — preview disqualified.html with fake context. Returns 404 in production."""
    if not settings.DEBUG:
        raise Http404
    return render(request, "tournaments/disqualified.html", {
        "tournament_name": "Test Tournament",
        "round_num": 3,
        "redirect_url": "/tournaments/",
    })


@login_required
@registered_required
def prize_claim(request, pk):
    """Congratulations page where the winner submits their claim code."""
    tournament = get_object_or_404(Tournament, pk=pk)
    if tournament.champion_id != request.user.pk:
        raise PermissionDenied
    claim = get_object_or_404(PrizeClaim, tournament=tournament)

    non_paypal = claim.payout_method != Tournament.PayoutMethod.PAYPAL
    context = {
        "tournament": tournament,
        "claim": claim,
        "non_paypal": non_paypal,
        "hold_notice": (
            payouts.HOLD_MESSAGE
            if tournament.prize_on_hold or claim.status == PrizeClaim.Status.BLOCKED else ""
        ),
        "needs_email": non_paypal and not request.user.email,
    }
    if claim.status == PrizeClaim.Status.CLAIMED and not context["hold_notice"] and (
        non_paypal or tournament.requires_legal_check
    ):
        context["progress_notice"] = payouts.winner_notice(tournament, claim)
        context["show_confirm_link"] = (
            not context["progress_notice"] and not payouts.winner_confirmed(claim)
        )

    if request.method == "POST":
        paypal_email = request.POST.get("paypal_email", "").strip()
        now = timezone.now()

        if context["hold_notice"] or context["needs_email"]:
            return render(request, "tournaments/prize_claim.html", context)

        if (
            claim.status == PrizeClaim.Status.PENDING
            and claim.expires_at > now
        ):
            if non_paypal:
                claim.status = PrizeClaim.Status.CLAIMED
                claim.claimed_at = now
                claim.save(update_fields=["status", "claimed_at"])
            else:
                if paypal_email and paypal_email != claim.paypal_email:
                    claim.admin_notes += (
                        f"\n[{now.isoformat()}] PayPal email updated: "
                        f"{claim.paypal_email!r} → {paypal_email!r}"
                    )
                    claim.paypal_email = paypal_email
                claim.status = PrizeClaim.Status.CLAIMED
                claim.claimed_at = now
                claim.save(update_fields=["status", "claimed_at", "paypal_email", "admin_notes"])
            payouts.sync_expiry_clock(claim)

            # Email the winner a confirmation and alert admins to process the payout.
            try:
                from django.core.mail import send_mail, mail_admins
                recipient = (claim.paypal_email or request.user.email) if not non_paypal else request.user.email
                tournament_url = f"{settings.SITE_URL}/tournaments/{tournament.pk}/"
                if non_paypal:
                    winner_payout_text = (
                        f"Payout method: {claim.get_payout_method_display()}\n\n"
                        f"We will contact you at this email address after your eligibility has "
                        f"been verified. Never send bank or UPI details through this site.\n\n"
                    )
                    admin_payout_line = (
                        f"Method     : {claim.get_payout_method_display()}\n"
                        f"Winner mail: {request.user.email}\n"
                    )
                else:
                    winner_payout_text = (
                        f"PayPal address on file: {claim.paypal_email}\n\n"
                        f"Payouts are processed manually and typically take a few business days. "
                        f"No further action is needed from you — we will send payment directly to "
                        f"the PayPal address above.\n\n"
                    )
                    admin_payout_line = f"PayPal     : {claim.paypal_email}\n"
                if recipient:
                    send_mail(
                        subject=f"\U0001f3c6 Prize claim received — {tournament.name}",
                        message=(
                            f"Hi {request.user.username},\n\n"
                            f"We have received your prize claim for {tournament.name}.\n\n"
                            f"Amount: {claim.amount} {claim.currency}\n"
                            f"{winner_payout_text}"
                            f"If you have any questions, please visit:\n{tournament_url}\n\n"
                            f"— Artificial Gladiator League"
                        ),
                        from_email=settings.DEFAULT_FROM_EMAIL,
                        recipient_list=[recipient],
                        fail_silently=False,
                    )
                mail_admins(
                    subject=f"[Payout needed] {tournament.name} — {request.user.username}",
                    message=(
                        f"A prize claim has been submitted and requires processing.\n\n"
                        f"Tournament : {tournament.name}\n"
                        f"Winner     : {request.user.username}\n"
                        f"Amount     : {claim.amount} {claim.currency}\n"
                        f"{admin_payout_line}"
                        f"Claimed at : {claim.claimed_at.isoformat()}\n\n"
                        f"Admin link : {settings.SITE_URL}/admin/tournaments/prizeclaim/{claim.pk}/change/"
                    ),
                )
            except Exception:
                log.error(
                    "prize_claim: failed to send email for claim pk=%s tournament=%s",
                    claim.pk, tournament.pk, exc_info=True,
                )

            return render(request, "tournaments/prize_claim.html", {
                **context,
                "submitted": True,
                **_post_claim_progress(tournament, claim, non_paypal),
            })

        return render(request, "tournaments/prize_claim.html", {
            **context,
            "error": True,
        })

    return render(request, "tournaments/prize_claim.html", context)


@login_required
@registered_required
def payout_confirm(request, pk):
    """Winner confirms how their prize is paid before it can be paid out.

    PayPal: a PayoutConfirmation row is created/updated with a snapshot of the user's
    current PayPal email and confirmed_by_user=True. Other methods: the winner confirms
    the prize terms and the account email AGL will use; no bank or UPI details are stored.
    The admin mark_as_paid action is blocked unless this confirmation exists.
    """
    tournament = get_object_or_404(Tournament, pk=pk)
    if tournament.champion_id != request.user.pk:
        raise PermissionDenied

    entry = get_object_or_404(TournamentParticipant, tournament=tournament, user=request.user)
    claim = PrizeClaim.objects.filter(tournament=tournament).first()
    non_paypal = (
        claim.payout_method if claim else tournament.payout_method
    ) != Tournament.PayoutMethod.PAYPAL

    try:
        confirmation = entry.payout_confirmation
    except PayoutConfirmation.DoesNotExist:
        confirmation = None

    notice = payouts.winner_notice(tournament, claim)
    if notice:
        return render(request, "tournaments/payout_confirm.html", {
            "tournament": tournament, "entry": entry, "confirmation": confirmation,
            "claim": claim, "non_paypal": non_paypal, "notice": notice,
        })

    if request.method == "POST" and non_paypal:
        if not request.user.email:
            messages.error(
                request,
                "You have no confirmed email on file. Please add and confirm one before confirming.",
            )
            from django.urls import reverse
            from urllib.parse import quote
            return redirect(
                reverse("users:profile") + "?tab=edit&next=" + quote(request.path, safe="/")
            )
        if confirmation is None:
            confirmation = PayoutConfirmation(tournament_entry=entry)
        if not confirmation.confirmed_by_user:
            confirmation.paypal_email_snapshot = ""
            confirmation.payout_method = claim.payout_method if claim else tournament.payout_method
            confirmation.contact_email_snapshot = request.user.email
            confirmation.terms_slug = entry.accepted_terms_slug or ""
            confirmation.terms_version = entry.terms_version_accepted or ""
            confirmation.confirmed_at = timezone.now()
            confirmation.confirmed_by_user = True
            confirmation.save()
            if claim:
                payouts.sync_expiry_clock(claim)
            log.info(
                "payout_confirm: user=%s confirmed prize terms (%s) for tournament=%s",
                request.user.username, confirmation.payout_method, tournament.pk,
            )
            messages.success(request, "Prize terms confirmed.")
        return redirect("tournaments:prize_claim", pk=pk)

    if request.method == "POST":
        paypal_email = request.user.paypal_email
        if not paypal_email:
            messages.error(
                request,
                "You have no PayPal email on file. Please add one before confirming.",
            )
            from django.urls import reverse
            from urllib.parse import quote
            next_path = request.path
            return redirect(
                reverse("users:profile") + "?tab=paypal&next=" + quote(next_path, safe="/")
            )

        if confirmation is None:
            confirmation = PayoutConfirmation(tournament_entry=entry)

        confirmation.paypal_email_snapshot = paypal_email
        confirmation.confirmed_at = timezone.now()
        confirmation.confirmed_by_user = True
        confirmation.save()
        if claim:
            payouts.sync_expiry_clock(claim)

        log.info(
            "payout_confirm: user=%s confirmed payout email for tournament=%s",
            request.user.username, tournament.pk,
        )
        messages.success(request, "Payout address confirmed.")
        return redirect("tournaments:prize_claim", pk=pk)

    return render(request, "tournaments/payout_confirm.html", {
        "tournament": tournament,
        "entry": entry,
        "confirmation": confirmation,
        "claim": claim,
        "non_paypal": non_paypal,
    })


def _post_claim_progress(tournament, claim, non_paypal):
    """What the winner sees right after claiming, for flows with extra steps (neutral text only)."""
    if not (non_paypal or tournament.requires_legal_check):
        return {}
    notice = payouts.winner_notice(tournament, claim)
    return {"progress_notice": notice, "show_confirm_link": not notice and not payouts.winner_confirmed(claim)}


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
#  Private helpers
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

import logging as _log_module
_log = _log_module.getLogger(__name__)
