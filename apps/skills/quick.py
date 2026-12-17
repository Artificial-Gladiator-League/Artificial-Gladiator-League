"""Quick Challenge: a friendly match against a friend who opens a link. No accounts, never rated.

The flow, and who owns each step
--------------------------------
1. The creator picks a game and presses Start: a ``QuickChallenge`` is saved (state BUILDING) and the creator
   has ``SKILLS_QUICK_BUILD_SECONDS`` to build a fighter.
2. The creator's fighter is saved and the link is shown (OPEN). The friend has ``SKILLS_QUICK_ACCEPT_SECONDS``,
   counted from that moment, to press Accept. Opening the link never claims it and never starts a clock.
3. Accept is a POST that claims the link once (ACCEPTED). The friend has ``SKILLS_QUICK_BUILD_SECONDS`` to build.
4. The friend's fighter starts the match at once (MATCHED). Both players watch the replay for at most
   ``SKILLS_QUICK_REPLAY_SECONDS`` (the engine computes the whole game at once, so this only limits the viewing).
5. A link nobody accepted in time is EXPIRED: the creator can make a new one or play ShiRi.

Players are known only by a hash of a random secret kept in their Django session. Every deadline is stored on the
row and judged by the server: ``settle`` applies every deadline that has passed, and runs inside the row lock on
each request or poll, so nothing depends on a browser staying open.
"""
from __future__ import annotations

import hashlib
import logging
import secrets
from datetime import timedelta

from django.db import transaction
from django.urls import reverse
from django.utils import timezone
from django.utils.http import urlencode

from apps.skills import builder, conf, registry, service, views
from apps.skills.models import QuickChallenge, SkillMatch
from apps.skills.service import TooManyQueued
from apps.skills.validation import SkillValidationError, validate_loadout
from apps.users.guests import is_guest

log = logging.getLogger(__name__)

State = QuickChallenge.State
SESSION_KEY = "quick_player"
DEFAULT_NAMES = {"creator": "Challenger", "friend": "Friend"}
DEFAULT_WEIGHTS = (6, 4, 2)
KEEP_DAYS = 2                      # finished and expired links are removed after this long
BUSY_PATIENCE = timedelta(seconds=60)   # how long a finished build waits for a free worker slot before giving up
MIN_STEP_MS, MAX_STEP_MS = 100, 1500
REPLAY_FILL = 0.94                 # the replay is paced to use this much of the viewing time at most

CREATOR, FRIEND = "creator", "friend"


# ── Games ────────────────────────────────────────────────────────────────────────────────────────
def playable_games() -> list[tuple[str, str]]:
    """(game, label) pairs a Quick Challenge may use: enabled in SKILLS_ENABLED_GAMES and with a replay page."""
    return [(game, label) for game, label in registry.enabled_game_choices() if game in views.REPLAY_GAMES]


def is_playable(game) -> bool:
    return any(game == code for code, _ in playable_games())


def default_loadout(game: str, name: str) -> dict:
    """A valid fighter for ``game`` made from the first rule cards of its own catalog."""
    cards = list(registry.catalog(game).values())
    skills = [{"rule": card.name, "weight": weight} for card, weight in zip(cards, DEFAULT_WEIGHTS)]
    return validate_loadout({"format_version": conf.FORMAT_VERSION, "game": game, "name": name, "skills": skills})


# ── Who is who ───────────────────────────────────────────────────────────────────────────────────
def _hash(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def player_hash(request, *, create: bool = False) -> str:
    """This session's player id ("" if it has none yet). ``create`` gives the session one.

    A plain visit (for example a chat app fetching a link preview) never creates a session."""
    secret = request.session.get(SESSION_KEY)
    if not secret:
        if not create:
            return ""
        secret = request.session[SESSION_KEY] = secrets.token_urlsafe(24)
    return _hash(secret)


def role_of(challenge: QuickChallenge, player: str) -> str | None:
    if not player:
        return None
    if secrets.compare_digest(player, challenge.creator_hash):
        return CREATOR
    if challenge.friend_hash and secrets.compare_digest(player, challenge.friend_hash):
        return FRIEND
    return None


def side_of(challenge: QuickChallenge, role: str) -> int | None:
    if challenge.creator_side is None:
        return None
    return challenge.creator_side if role == CREATOR else 1 - challenge.creator_side


# ── Creating ─────────────────────────────────────────────────────────────────────────────────────
def prune_old(now) -> None:
    """Remove links (and their matches) that ended long ago, so the table does not grow for ever."""
    old = list(QuickChallenge.objects.filter(created_at__lt=now - timedelta(days=KEEP_DAYS))
               .values_list("pk", "match_id"))
    if old:
        SkillMatch.objects.filter(pk__in=[m for _, m in old if m]).delete()
        QuickChallenge.objects.filter(pk__in=[pk for pk, _ in old]).delete()


def create(game: str, player: str, now=None) -> QuickChallenge:
    """Start a challenge for ``player``. Raises GameNotEnabled if the game cannot be played."""
    if not is_playable(game):
        raise service.GameNotEnabled("This game is not open yet. Choose a game from the list.")
    now = now or timezone.now()
    prune_old(now)
    return QuickChallenge.objects.create(
        token=secrets.token_urlsafe(24), game=game, creator_hash=player,
        build_deadline=now + timedelta(seconds=conf.quick_build_seconds()))


# ── Deadlines ────────────────────────────────────────────────────────────────────────────────────
def lock(token: str) -> QuickChallenge | None:
    return QuickChallenge.objects.select_for_update().select_related("match").filter(token=token).first()


def current(token: str, now=None) -> QuickChallenge | None:
    """The challenge with every passed deadline applied, or None. Call this on every request and poll."""
    with transaction.atomic():
        challenge = lock(token)
        if challenge is not None:
            settle(challenge, now or timezone.now())
    return challenge


def _grace() -> timedelta:
    return timedelta(seconds=conf.quick_grace_seconds())


def _open_link(challenge: QuickChallenge, now) -> None:
    challenge.state = State.OPEN
    challenge.open_deadline = now + timedelta(seconds=conf.quick_accept_seconds())


def settle(challenge: QuickChallenge, now) -> QuickChallenge:
    """Apply every deadline that has passed. The row must be locked (``lock``); saves only when something changed."""
    changed = False
    if challenge.state in (State.BUILDING, State.OPEN, State.ACCEPTED) and not is_playable(challenge.game):
        challenge.state = State.EXPIRED
        changed = True
    if challenge.state == State.BUILDING and now > challenge.build_deadline + _grace():
        # Nothing valid arrived in time: play with the default fighter. The link is shown from now on.
        challenge.creator_loadout = challenge.creator_loadout or default_loadout(challenge.game, DEFAULT_NAMES[CREATOR])
        _open_link(challenge, now)
        changed = True
    if challenge.state == State.OPEN and now > challenge.open_deadline:
        challenge.state = State.EXPIRED
        changed = True
    if challenge.state == State.ACCEPTED and now > challenge.friend_deadline + _grace():
        try:
            start_match(challenge, challenge.friend_loadout or default_loadout(challenge.game, DEFAULT_NAMES[FRIEND]))
            changed = True
        except TooManyQueued:
            # The site is full: try again on the next poll, but do not keep the players waiting for ever.
            if now > challenge.friend_deadline + _grace() + BUSY_PATIENCE:
                challenge.state = State.EXPIRED
                changed = True
    if changed:
        challenge.save()
    return challenge


def seconds_left(challenge: QuickChallenge, now=None) -> int | None:
    """Seconds left on the clock that is running now, for the countdown on the page."""
    now = now or timezone.now()
    deadline = {State.BUILDING: challenge.build_deadline, State.OPEN: challenge.open_deadline,
                State.ACCEPTED: challenge.friend_deadline}.get(challenge.state)
    if deadline is None:
        return None
    return max(0, int((deadline - now).total_seconds()))


# ── Building ─────────────────────────────────────────────────────────────────────────────────────
def check_submission(game: str, post, default_name: str):
    """Read a builder form. Returns (checked loadout or None, draft to show again, problems).

    The name is whatever was typed, checked like any fighter name; an empty name becomes ``default_name``."""
    data, problems, draft = builder.read_form(game, post)
    if not data["name"].strip():
        data["name"] = default_name
    try:
        loadout = validate_loadout(data, game=game)
    except SkillValidationError as exc:
        problems.extend(exc.messages)
        loadout = None
    return (None if problems else loadout), draft, problems


def submit(token: str, player: str, post, *, auto: bool = False, now=None):
    """The creator's or the friend's builder form. Returns (challenge, role, problems, draft).

    Before the deadline a form with mistakes is sent back (``problems``). From the deadline on, and for the
    browser's automatic submit at 0, nothing can be fixed, so a form that is not valid means the default fighter.
    More than a few seconds after the deadline the form is ignored altogether (``settle`` already did that)."""
    now = now or timezone.now()
    with transaction.atomic():
        challenge = lock(token)
        if challenge is None:
            return None, None, [], {}
        settle(challenge, now)
        role = role_of(challenge, player)
        if role == CREATOR and challenge.state == State.BUILDING:
            deadline = challenge.build_deadline
        elif role == FRIEND and challenge.state == State.ACCEPTED:
            deadline = challenge.friend_deadline
        else:
            return challenge, role, [], {}
        loadout, draft, problems = check_submission(challenge.game, post, DEFAULT_NAMES[role])
        if loadout is None:
            if not (auto or now > deadline):
                return challenge, role, problems, draft
            loadout = default_loadout(challenge.game, DEFAULT_NAMES[role])
        if role == CREATOR:
            challenge.creator_loadout = loadout
            _open_link(challenge, now)
            challenge.save()
            return challenge, role, [], {}
        challenge.friend_loadout = loadout
        challenge.save()
        try:
            start_match(challenge, loadout)
        except TooManyQueued as exc:
            return challenge, role, [str(exc)], draft
        challenge.save()
        return challenge, role, [], {}


def start_match(challenge: QuickChallenge, friend_loadout: dict) -> SkillMatch:
    """Make the match: both fighters are copied into it, the first mover is chosen at random, nothing is counted."""
    mine = dict(challenge.creator_loadout)
    theirs = dict(friend_loadout)
    if mine["name"].casefold() == theirs["name"].casefold():
        theirs["name"] = f"{theirs['name'][:conf.NAME_MAX - 2]} 2"
    snapshots = [{**service.fighter_snapshot(mine), "role": CREATOR},
                 {**service.fighter_snapshot(theirs), "role": FRIEND}]
    match = service.enqueue_open_match(challenge.game, snapshots)
    challenge.match = match
    challenge.friend_loadout = friend_loadout
    challenge.creator_side = next(i for i, side in enumerate(match.fighters) if side["role"] == CREATOR)
    challenge.state = State.MATCHED
    return match


# ── Accepting ────────────────────────────────────────────────────────────────────────────────────
def accept(token: str, player: str, now=None):
    """Claim the link for ``player``. Returns (challenge, outcome): "ok", "own", "taken" or "closed".

    The row is locked, so two people pressing Accept together cannot both win; the second one finds it taken."""
    now = now or timezone.now()
    with transaction.atomic():
        challenge = lock(token)
        if challenge is None:
            return None, "closed"
        settle(challenge, now)
        role = role_of(challenge, player)
        if role == CREATOR:
            return challenge, "own"
        if role == FRIEND:
            return challenge, "ok"
        if challenge.state in (State.ACCEPTED, State.MATCHED):
            return challenge, "taken"
        if challenge.state != State.OPEN:
            return challenge, "closed"
        challenge.friend_hash = player
        challenge.state = State.ACCEPTED
        challenge.friend_deadline = now + timedelta(seconds=conf.quick_build_seconds())
        challenge.save()
        return challenge, "ok"


# ── The replay clock ─────────────────────────────────────────────────────────────────────────────
def watch_clock(match: SkillMatch, now=None) -> dict:
    """The same clock for both players: the replay starts when the match finished and ends at the time limit.

    ``step_ms`` is how long each move stays on the board; it depends only on the match, so both players see
    the same move at the same moment. Times are sent as elapsed milliseconds, so a wrong clock in a browser
    cannot shift the replay."""
    now = now or timezone.now()
    limit_ms = conf.quick_replay_seconds() * 1000
    elapsed_ms = max(0, int((now - (match.finished_at or now)).total_seconds() * 1000))
    moves = max(1, len(match.moves))
    step_ms = max(MIN_STEP_MS, min(MAX_STEP_MS, int(limit_ms * REPLAY_FILL / moves)))
    return {"elapsed_ms": min(elapsed_ms, limit_ms), "limit_ms": limit_ms, "step_ms": step_ms}


# ── ShiRi ────────────────────────────────────────────────────────────────────────────────────────
ISRAELIS_GAMES = ("israelis", "israelis_holdem")


def shiri_url(user, game: str) -> str | None:
    """Where this visitor can play ShiRi at ``game``, or None if the ShiRi page cannot offer it to them.

    A signed-in account can play every game. A visitor or an instant guest can only play Israelis and Israelis
    Hold'em against ShiRi (the page changes any other game to Israelis), so no link is offered for those."""
    from apps.shiri.constants import SUPPORTED_GAMES
    if game not in SUPPORTED_GAMES:
        return None
    base = reverse("games:shiri")
    if user.is_authenticated and not is_guest(user):
        return f"{base}?{urlencode({'game': game})}"
    if game in ISRAELIS_GAMES:
        return f"{base}?{urlencode({'game': game, 'start': 1})}"
    return None
