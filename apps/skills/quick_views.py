"""Pages of the Quick Challenge: a friendly match against a friend who opens a link. No accounts needed.

Every view asks ``quick.current`` first, which applies any deadline that has passed, and checks that the game
can still be played. A page opened by a stranger can only ever show the Accept page of an open link: viewing
changes nothing, and only the POST in ``quick_accept`` claims the link. Everything a player may see is chosen
from the session's role (creator or friend), never from anything in the request.
"""
from __future__ import annotations

from django.conf import settings
from django.http import Http404, JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.gzip import gzip_page
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from apps.skills import builder, conf, quick, ratelimit, registry, replay, service
from apps.skills.models import QuickChallenge, SkillMatch

State = QuickChallenge.State
NOT_OPEN = "This game is not open yet. Choose a game from the list."
DEV_WORKER_WAIT_SECONDS = 4


def _span(seconds: int) -> str:
    """"2 minutes", "1 minute", "90 seconds": a time limit in words."""
    if seconds >= 60 and seconds % 60 == 0:
        minutes = seconds // 60
        return f"{minutes} minute{'s' if minutes != 1 else ''}"
    return f"{seconds} second{'s' if seconds != 1 else ''}"


def _limits() -> dict:
    return {"build_span": _span(conf.quick_build_seconds()), "accept_span": _span(conf.quick_accept_seconds()),
            "replay_span": _span(conf.quick_replay_seconds())}


def _page(request, template, context=None, status=200):
    """A page about one link: never cached or indexed, because the address is a secret."""
    context = {"new_url": reverse("skills:quick_home"), **_limits(), **(context or {})}
    response = render(request, template, context, status=status)
    response["Cache-Control"] = "no-store"
    response["X-Robots-Tag"] = "noindex, nofollow"
    return response


def _home(request, errors=(), status=200):
    return _page(request, "skills/quick_home.html", {"games": quick.playable_games(), "errors": list(errors)},
                 status=status)


def _closed(request, challenge, title, detail, status=410, *, offer_new=True):
    game = challenge.game if challenge is not None and quick.is_playable(challenge.game) else None
    return _page(request, "skills/quick_closed.html", {
        "title": title, "detail": detail, "offer_new": offer_new, "game": game,
        "game_label": registry.GAME_LABELS.get(game, "") if game else "",
        "shiri_url": quick.shiri_url(request.user, game) if game else None,
    }, status=status)


@require_GET
def quick_home(request):
    return _home(request)


@require_POST
def quick_start(request):
    game = request.POST.get("game", "")
    if not quick.is_playable(game):
        return _home(request, [NOT_OPEN], status=400)
    if not ratelimit.allowed_by_ip(request, "quick_create"):
        return _home(request, [ratelimit.TOO_FAST["quick_create"]], status=429)
    challenge = quick.create(game, quick.player_hash(request, create=True))
    return redirect("skills:quick_challenge", token=challenge.token)


def _builder(request, challenge, role, *, draft=None, name="", errors=(), status=200):
    return _page(request, "skills/quick_build.html", {
        "game": challenge.game, "game_label": registry.GAME_LABELS[challenge.game],
        "cards": builder.card_views(challenge.game, draft or {}),
        "name": name, "errors": list(errors), "role": role,
        "seconds_left": quick.seconds_left(challenge), "grace": conf.quick_grace_seconds(),
        "action": reverse("skills:quick_build", args=[challenge.token]),
        "max_skills": conf.MAX_SKILLS, "name_max": conf.NAME_MAX,
        "default_name": quick.DEFAULT_NAMES[role],
    }, status=status)


def _match_page(request, challenge, role):
    match = challenge.match
    return _page(request, "skills/match.html", {
        "quick": True, "match": match, "names": [side["name"] for side in match.fighters],
        "status_url": reverse("skills:quick_status", args=[challenge.token]),
        "game_label": registry.GAME_LABELS[match.game], "errors": [],
    })


def _waiting(request, challenge):
    return _page(request, "skills/quick_wait.html", {
        "challenge": challenge, "game_label": registry.GAME_LABELS[challenge.game],
        "link": request.build_absolute_uri(reverse("skills:quick_challenge", args=[challenge.token])),
        "seconds_left": quick.seconds_left(challenge),
        "status_url": reverse("skills:quick_status", args=[challenge.token]),
    })


@require_http_methods(["GET", "HEAD"])      # chat apps may preview a link with HEAD
def quick_challenge(request, token):
    """The one address of a challenge. What it shows depends on who is looking and how far the challenge is."""
    challenge = quick.current(token)
    if challenge is None:
        raise Http404
    role = quick.role_of(challenge, quick.player_hash(request))
    if challenge.state == State.EXPIRED or not quick.is_playable(challenge.game):
        if role == quick.CREATOR and quick.is_playable(challenge.game):
            return _closed(request, challenge, "Nobody accepted in time",
                           "The link has expired. Make a new link, or play ShiRi instead.", status=200)
        return _closed(request, None, "This challenge has ended", "Start a new challenge to play a friend.")
    if role is None:
        if challenge.state == State.OPEN:
            # Only shows the game. Opening the link claims nothing and starts no clock.
            return _page(request, "skills/quick_accept.html", {
                "challenge": challenge, "game_label": registry.GAME_LABELS[challenge.game],
                "accept_url": reverse("skills:quick_accept", args=[challenge.token]),
                "build_seconds": conf.quick_build_seconds()})
        taken = challenge.state in (State.ACCEPTED, State.MATCHED)
        return _closed(request, None, "Someone already took this challenge" if taken else "This challenge is not open",
                       "Start a new challenge to play a friend.")
    if challenge.state == State.MATCHED:
        return _match_page(request, challenge, role)
    if challenge.state == State.BUILDING and role == quick.CREATOR:
        return _builder(request, challenge, role)
    if challenge.state == State.ACCEPTED and role == quick.FRIEND:
        return _builder(request, challenge, role)
    return _waiting(request, challenge)


@require_POST
def quick_accept(request, token):
    if not ratelimit.allowed_by_ip(request, "quick_accept"):
        return _page(request, "skills/quick_closed.html",
                     {"title": "Slow down", "detail": ratelimit.TOO_FAST["quick_accept"], "offer_new": False},
                     status=429)
    challenge, outcome = quick.accept(token, quick.player_hash(request, create=True))
    if challenge is None:
        raise Http404
    if outcome == "ok":
        return redirect("skills:quick_challenge", token=token)
    if outcome == "own":
        return _closed(request, challenge, "This is your own link",
                       "This browser made the challenge, so it can't accept it. Send the link to a friend, or open it "
                       "in a private window or another browser.", status=403, offer_new=False)
    if outcome == "taken":
        return _closed(request, None, "Someone already took this challenge",
                       "Start a new challenge to play a friend.", status=409)
    return _closed(request, None, "This challenge is not open", "Start a new challenge to play a friend.")


@require_POST
def quick_build(request, token):
    """The builder form of the creator or the friend. The server decides whether it is still in time."""
    auto = request.POST.get("auto") == "1"
    challenge, role, problems, draft = quick.submit(token, quick.player_hash(request), request.POST, auto=auto)
    if challenge is None or role is None:
        raise Http404
    if problems:
        return _builder(request, challenge, role, draft=draft, name=request.POST.get("name", ""),
                        errors=problems, status=400)
    return redirect("skills:quick_challenge", token=token)


def _run_if_no_worker(match: SkillMatch) -> SkillMatch:
    """Local development only: with Redis running but no Celery worker, a queued match would wait for ever.
    After a few seconds the status poll plays it itself (``run_match_now`` is safe to call from two polls at once).
    Production (DEBUG off) always leaves matches to the worker."""
    waited = (timezone.now() - match.created_at).total_seconds()
    if settings.DEBUG and match.status == SkillMatch.Status.QUEUED and waited > DEV_WORKER_WAIT_SECONDS:
        service.run_match_now(match.pk)
        match.refresh_from_db()
    return match


@require_GET
@gzip_page    # an Israelis replay carries a board for every move
def quick_status(request, token):
    """What the pages ask every second or two. Only the two players get an answer."""
    challenge = quick.current(token)
    role = quick.role_of(challenge, quick.player_hash(request)) if challenge is not None else None
    if role is None:
        raise Http404
    body = {"phase": challenge.state, "state": "pending", "seconds_left": quick.seconds_left(challenge)}
    if not quick.is_playable(challenge.game):
        body.update(phase=State.EXPIRED, state="failed")
    elif challenge.state == State.MATCHED:
        match = _run_if_no_worker(challenge.match)
        match = service.fail_if_stuck(match)
        if match.status == SkillMatch.Status.FINISHED:
            body.update(state="done", replay=replay.seat_payload(match, quick.side_of(challenge, role)),
                        watch=quick.watch_clock(match))
        elif match.status in service.ACTIVE:
            body["state"] = "waiting" if match.status == SkillMatch.Status.QUEUED else "running"
        else:
            body["state"] = "failed"
    response = JsonResponse(body)
    response["Cache-Control"] = "no-store"
    return response
