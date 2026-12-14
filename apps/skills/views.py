"""Pages for building, uploading, editing and deleting no-code fighters.

Only ``service`` (for the rule list, the AI instructions and, later, fights) and ``fighters`` (for
saving) are used here, so SKILLS_ENABLED_GAMES is always respected. Saving needs a signed-in user;
building, pasting and uploading are open so a visitor can try the builder first.
"""
from __future__ import annotations

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.auth.views import redirect_to_login
from django.core.paginator import Paginator
from django.http import Http404, HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render, resolve_url
from django.urls import reverse
from django.utils.html import format_html
from django.utils.http import urlencode
from django.views.decorators.gzip import gzip_page
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from apps.skills import (aiparse, builder, challenges, conf, fighters, guide as guide_page, mine, presets, ratelimit,
                         registry, replay, service)
from apps.skills.models import SkillFighter, SkillFighterVersion, SkillMatch
from apps.skills.validation import SkillValidationError, canonical_json, parse_loadout_text, validate_loadout
from apps.users.guests import guest_blocked_response, is_guest

NOT_OPEN = "This game is not open yet. Choose a game from the list."
TABS = ("build", "ai", "upload")

# A guest has no account, so an unsaved fight is tied to their browser session.
GUEST_MATCHES = "skills_guest_matches"
GUEST_FIGHTER = "skills_guest_fighter"
GUEST_KEEP_LAST = 20
# Games whose fight page has a board and a replay (chess, Breakthrough and the two Israelis games each draw their own).
REPLAY_GAMES = ("chess", "breakthrough", "israelis", "israelis_holdem")


def _is_visitor(user) -> bool:
    """Someone without a real account: a visitor, or a guest account."""
    return not user.is_authenticated or is_guest(user)


def _from_profile(request) -> bool:
    """True when the page was opened from the profile's My fighters tab (``?next=profile``)."""
    return (request.GET.get("next") or request.POST.get("next")) == "profile"


def _nxt(request) -> str:
    """The query string that keeps a person inside the profile tab from page to page."""
    return "?next=profile" if _from_profile(request) else ""


def _fighters_home(request, fighter=None, profile: bool = False) -> str:
    """Where My fighters lives for this person: the profile tab they came from, or /skills/.

    ``profile=True`` (a save from the builder) always goes to the profile."""
    if profile or _from_profile(request):
        return f"{reverse('users:profile')}?tab=fighters"
    return f"{reverse('skills:list')}#fighter-{fighter.pk}" if fighter else reverse("skills:list")


def _default_game() -> str:
    choices = registry.enabled_game_choices()
    if not choices:
        raise Http404("No games are open yet.")
    return choices[0][0]


def _size_label() -> str:
    limit = conf.max_file_bytes()
    return f"{limit // 1024} KB" if limit >= 1024 else f"{limit} bytes"


def _render_builder(request, *, game, draft=None, name="", errors=(), notice="", tab="build",
                    fighter=None, version=None, status=200):
    user = request.user
    gladiator_name = service.gladiator_name_of(user)
    can_save = user.is_authenticated and not is_guest(user)
    return render(request, "skills/builder.html", {
        "game": game,
        "game_label": registry.GAME_LABELS[game],
        "game_choices": registry.enabled_game_choices(),
        "ai_example": registry.AI_EXAMPLES[game],
        "cards": builder.card_views(game, draft or {}),
        "name": gladiator_name or name,
        "gladiator_name": gladiator_name,
        "needs_name": can_save and not gladiator_name,
        "errors": list(errors),
        "notice": notice,
        "tab": tab if tab in TABS else "build",
        "fighter": fighter,
        "version": version,
        "nxt": _nxt(request),
        "back_url": _fighters_home(request),
        "can_save": can_save,
        "can_try": fighter is None and _is_visitor(user),
        "guest_account": is_guest(user),
        "opponents": presets.opponent_choices(game),
        "max_skills": conf.MAX_SKILLS,
        "qualify_fights": conf.qualify_fights(),
        "name_max": conf.NAME_MAX,
        "max_size": _size_label(),
        "max_bytes": conf.max_file_bytes(),
        "login_url": f"{resolve_url(settings.LOGIN_URL)}?{urlencode({'next': request.get_full_path()})}",
    }, status=status)


def _owned_fighter(request, pk, allowed) -> SkillFighter:
    """The fighter if this user may do the action to it; otherwise a 404 that reveals nothing."""
    fighter = get_object_or_404(SkillFighter, pk=pk)
    if not conf.is_game_enabled(fighter.game) or not allowed(request.user, fighter):
        raise Http404
    return fighter


def _latest(fighter: SkillFighter) -> SkillFighterVersion:
    return fighter.versions.order_by("-number").first()


def _check_form(game, post, owner=None):
    """Read the builder form and check it. Returns (data, draft, problems).

    ``owner`` is the signed-in person who is saving: their fighter is always named with their gladiator name.
    """
    data, problems, draft = builder.read_form(game, post)
    if owner is not None:
        try:
            data = service.enforce_gladiator_name(data, owner)
        except SkillValidationError as exc:
            return data, draft, problems + exc.messages
    try:
        validate_loadout(data, game=game)
    except SkillValidationError as exc:
        problems.extend(exc.messages)
    return data, draft, problems


# ── The guide ────────────────────────────────────────────────────────────────────────────────────
@require_GET
def guide(request):
    """"How to build a fighter with skills (no code)": open to everyone, including guests."""
    return render(request, "skills/guide.html", {
        "limits": guide_page.limits(),
        "games_sentence": guide_page.games_sentence(),
        "examples": guide_page.examples_for_enabled_games(),
        "rule_lists": guide_page.rule_lists(),
        "errors": guide_page.error_rows(),
        "can_build": bool(registry.enabled_game_choices()),
        "is_visitor": _is_visitor(request.user),
    })


# ── My fighters ──────────────────────────────────────────────────────────────────────────────────
def _render_list(request, errors=(), status=200):
    rows = mine.fighter_rows(request.user)
    pending = request.session.get(GUEST_FIGHTER)
    if not (isinstance(pending, dict) and conf.is_game_enabled(pending.get("game"))):
        pending = None
    return render(request, "skills/list.html", {
        "rows": rows, "can_build": bool(registry.enabled_game_choices()), "errors": list(errors),
        "pending_name": pending["name"] if pending else "",
    }, status=status)


@login_required
@require_GET
def my_fighters(request):
    return _render_list(request)


# ── Build, edit ──────────────────────────────────────────────────────────────────────────────────
@require_http_methods(["GET", "POST"])
def new_fighter(request):
    posting = request.method == "POST"
    requested = (request.POST if posting else request.GET).get("game")
    if requested and not conf.is_game_enabled(requested):
        if not posting:
            messages.warning(request, NOT_OPEN)
            return redirect("skills:new")
        return _render_builder(request, game=_default_game(), errors=[NOT_OPEN], status=400)
    game = requested or _default_game()
    if not posting:
        if request.GET.get("from"):
            return _builder_from_match(request, _viewable_match(request, request.GET["from"]))
        return _render_builder(request, game=game, tab=request.GET.get("tab", "build"))

    if is_guest(request.user):
        return guest_blocked_response(request)
    if not request.user.is_authenticated:
        return redirect_to_login(request.get_full_path())
    data, draft, problems = _check_form(game, request.POST, request.user)
    name = request.POST.get("name", "")
    if not ratelimit.allowed(request, "save"):
        return _render_builder(request, game=game, draft=draft, name=name,
                               errors=[ratelimit.TOO_FAST["save"]], status=429)
    if problems:
        return _render_builder(request, game=game, draft=draft, name=name, errors=problems, status=400)
    try:
        fighter, version = fighters.save_to_slot(request.user, data, game=game)
    except SkillValidationError as exc:
        return _render_builder(request, game=game, draft=draft, name=name, errors=exc.messages, status=400)
    messages.success(request, format_html(
        "Saved {} as your {} fighter (version {}). Earlier versions stay in its history.",
        fighter.name, registry.GAME_LABELS[game], version.number))
    return redirect(_fighters_home(request, profile=True))


@login_required
@require_http_methods(["GET", "POST"])
def edit_fighter(request, pk):
    fighter = _owned_fighter(request, pk, fighters.can_edit)
    latest = _latest(fighter)
    if request.method == "GET":
        return _render_builder(request, game=fighter.game, draft=builder.draft_from_loadout(latest.loadout),
                               name=latest.loadout["name"], fighter=fighter, version=latest)

    data, draft, problems = _check_form(fighter.game, request.POST, request.user)
    name = request.POST.get("name", "")
    show = dict(game=fighter.game, draft=draft, name=name, fighter=fighter, version=latest)
    if not ratelimit.allowed(request, "save"):
        return _render_builder(request, errors=[ratelimit.TOO_FAST["save"]], status=429, **show)
    if problems:
        return _render_builder(request, errors=problems, status=400, **show)
    try:
        saved = fighters.save_version(fighter, data, editor=request.user)
    except (SkillValidationError, fighters.NotAllowed) as exc:
        return _render_builder(request, errors=getattr(exc, "messages", [str(exc)]), status=400, **show)
    messages.success(request, format_html("Saved {} as version {}.", fighter.name, saved.number))
    return redirect(_fighters_home(request))


@login_required
@require_http_methods(["GET", "POST"])
def delete_fighter(request, pk):
    fighter = _owned_fighter(request, pk, fighters.can_delete)
    if request.method == "POST":
        fighters.delete_fighter(fighter, user=request.user)
        messages.success(request, format_html("Deleted {}.", fighter.name))
        return redirect(_fighters_home(request))
    return render(request, "skills/delete.html", {"fighter": fighter, "game_label": registry.GAME_LABELS[fighter.game],
                                                  "nxt": _nxt(request), "back_url": _fighters_home(request)})


# ── Version history ──────────────────────────────────────────────────────────────────────────────
@login_required
@require_GET
def fighter_history(request, pk):
    fighter = _owned_fighter(request, pk, fighters.can_edit)
    rows, older_left_out = mine.history(fighter)
    return render(request, "skills/history.html", {
        "fighter": fighter, "game_label": registry.GAME_LABELS[fighter.game], "rows": rows,
        "current": rows[0]["version"].number if rows else None, "older_left_out": older_left_out,
        "nxt": _nxt(request), "back_url": _fighters_home(request)})


def _owned_version(request, pk, number):
    fighter = _owned_fighter(request, pk, fighters.can_edit)
    return fighter, get_object_or_404(fighter.versions, number=number)


@login_required
@require_GET
def fighter_version(request, pk, number):
    fighter, version = _owned_version(request, pk, number)
    return render(request, "skills/version.html", {
        "fighter": fighter, "version": version, "name": version.loadout["name"],
        "game_label": registry.GAME_LABELS[fighter.game], "skills": builder.describe_loadout(version.loadout),
        "is_current": version.number == _latest(fighter).number, "nxt": _nxt(request)})


@login_required
@require_POST
def restore_fighter_version(request, pk, number):
    """Save a new version with the skills of an old one. Old versions stay as they are."""
    fighter, version = _owned_version(request, pk, number)
    history = f"{reverse('skills:history', args=[fighter.pk])}{_nxt(request)}"
    if not ratelimit.allowed(request, "save"):
        messages.error(request, ratelimit.TOO_FAST["save"])
        return redirect(history)
    try:
        saved = fighters.restore_version(fighter, version, user=request.user,
                                         name=_gladiator_name_or_raise(request.user))
    except (SkillValidationError, fighters.NotAllowed) as exc:
        messages.error(request, format_html("{}", " ".join(getattr(exc, "messages", [str(exc)]))))
    else:
        messages.success(request, format_html("Saved version {} of {} with the skills of version {}.",
                                              saved.number, fighter.name, version.number))
    return redirect(history)


# ── Open a fighter in the builder from the AI tab or a file ──────────────────────────────────────
def _review_in_builder(request, loadout: dict, notice: str):
    return _render_builder(request, game=loadout["game"], draft=builder.draft_from_loadout(loadout),
                           name=loadout["name"], notice=notice)


def _gladiator_name_or_raise(user) -> str:
    name = service.gladiator_name_of(user)
    if not name:
        raise service.GladiatorNameMissing()
    return name


def _enforce_for_review(request, loadout: dict) -> dict:
    """Pasted or uploaded fighters are reviewed in the builder first. A signed-in person who has a gladiator
    name always gets that name (a different one is refused); anyone else keeps the name in the file."""
    if service.gladiator_name_of(request.user):
        return service.enforce_gladiator_name(loadout, request.user)
    return loadout


@require_POST
def read_ai_answer(request):
    game = request.POST.get("game") or _default_game()
    if not conf.is_game_enabled(game):
        return _render_builder(request, game=_default_game(), errors=[NOT_OPEN], tab="ai", status=400)
    if not ratelimit.allowed(request, "paste"):
        return _render_builder(request, game=game, errors=[ratelimit.TOO_FAST["paste"]], tab="ai", status=429)
    try:
        loadout = aiparse.read_pasted_answer(request.POST.get("answer", ""), validate=False)
        loadout = validate_loadout(_enforce_for_review(request, loadout))
        service.require_enabled(loadout["game"])
    except SkillValidationError as exc:
        return _render_builder(request, game=game, errors=exc.messages, tab="ai", status=400)
    return _review_in_builder(request, loadout, "Your assistant's fighter is ready. Check it, change anything you like, then save.")


@require_POST
def read_upload(request):
    game = _default_game()
    if not ratelimit.allowed(request, "upload"):
        return _render_builder(request, game=game, errors=[ratelimit.TOO_FAST["upload"]], tab="upload", status=429)
    upload = request.FILES.get("file")
    try:
        if upload is None:
            raise SkillValidationError("Choose a fighter file to open. It is a small text file that ends in .json.")
        if not upload.name.lower().endswith(".json"):
            raise SkillValidationError("Choose a file that ends in .json. That is the small text file a fighter is saved in.")
        if upload.size > conf.max_file_bytes():
            raise SkillValidationError(
                f"That file is too large. A fighter file is under {_size_label()}. Make sure you picked the fighter file.")
        loadout = parse_loadout_text(upload.read(conf.max_file_bytes() + 1), validate=False)
        loadout = validate_loadout(_enforce_for_review(request, loadout))
        service.require_enabled(loadout["game"])
    except SkillValidationError as exc:
        return _render_builder(request, game=game, errors=exc.messages, tab="upload", status=400)
    return _review_in_builder(request, loadout, "Your file is open. Check it, change anything you like, then save.")


def _read_fighter_file(request, upload, game: str) -> dict:
    """The checked loadout of an uploaded fighter file for ``game``. Raises SkillValidationError."""
    if upload is None:
        raise SkillValidationError("Choose a fighter file to upload. It is a small text file that ends in .json.")
    if not upload.name.lower().endswith(".json"):
        raise SkillValidationError("Choose a file that ends in .json. That is the small text file a fighter is saved in.")
    if upload.size > conf.max_file_bytes():
        raise SkillValidationError(
            f"That file is too large. A fighter file is under {_size_label()}. Make sure you picked the fighter file.")
    loadout = parse_loadout_text(upload.read(conf.max_file_bytes() + 1), validate=False)
    loadout = validate_loadout(service.enforce_gladiator_name(loadout, request.user))
    if loadout["game"] != game:
        raise SkillValidationError(
            f"This file is for {registry.GAME_LABELS.get(loadout['game'], loadout['game'])}, "
            f"not {registry.GAME_LABELS[game]}. Upload it in the {registry.GAME_LABELS.get(loadout['game'], 'right')} "
            "box, or change the game in the file.")
    return loadout


@login_required
@require_POST
def upload_skill_file(request):
    """My skill files: one JSON fighter file per game. A new upload replaces the old one (kept as a version)."""
    if is_guest(request.user):
        return guest_blocked_response(request)
    back = f"{reverse('users:profile')}?tab=skill-files"
    game = request.POST.get("game", "")
    if not conf.is_game_enabled(game):
        messages.error(request, NOT_OPEN)
        return redirect(back)
    if not ratelimit.allowed(request, "upload"):
        messages.error(request, ratelimit.TOO_FAST["upload"])
        return redirect(back)
    try:
        loadout = _read_fighter_file(request, request.FILES.get("file"), game)
        fighter, version = fighters.save_to_slot(request.user, loadout, game=game, source=SkillFighter.Source.FILE)
    except (SkillValidationError, fighters.NotAllowed) as exc:
        for line in getattr(exc, "messages", [str(exc)]):
            messages.error(request, line)
        return redirect(back)
    messages.success(request, format_html(
        "Uploaded {} as your {} skill file (version {}). Earlier versions stay in its history.",
        fighter.name, registry.GAME_LABELS[game], version.number))
    return redirect(back)


@login_required
@require_GET
def download_skill_file(request, pk):
    """The owner's current fighter as a .json file, in the same format the builder saves."""
    fighter = _owned_fighter(request, pk, fighters.can_edit)
    text = canonical_json(_latest(fighter).loadout)
    response = HttpResponse(text, content_type="application/json; charset=utf-8")
    safe = "".join(ch if ch.isalnum() or ch in "-_" else "-" for ch in fighter.name).strip("-") or "fighter"
    response["Content-Disposition"] = f'attachment; filename="{safe}-{fighter.game}.json"'
    response["X-Content-Type-Options"] = "nosniff"
    return response


@require_GET
def instructions(request, game):
    """The ready-made text for the Copy instructions button."""
    if not conf.is_game_enabled(game):
        raise Http404
    return HttpResponse(service.ai_prompt_for_users(game, request.user), content_type="text/plain; charset=utf-8")


def _remember_guest_match(request, match: SkillMatch) -> None:
    kept = [i for i in request.session.get(GUEST_MATCHES, []) if isinstance(i, int)]
    request.session[GUEST_MATCHES] = (kept + [match.pk])[-GUEST_KEEP_LAST:]
    # Kept so a visitor who signs up straight after a fight can still save the fighter.
    request.session[GUEST_FIGHTER] = next(
        (s["loadout"] for s in match.fighters if s["kind"] not in replay.PUBLIC_KINDS), None)


def _viewable_match(request, pk) -> SkillMatch:
    """The match if this person fought it; otherwise a 404 that reveals nothing.

    A signed-in user fought the matches they own. A guest fought the matches kept in their session.
    """
    try:
        match = get_object_or_404(SkillMatch, pk=int(pk))
    except (TypeError, ValueError):
        raise Http404
    user = request.user
    signed_in = user.is_authenticated and not is_guest(user)
    # Both owners of a challenge may open it; a fight is otherwise only for the person who started it.
    owner = signed_in and user.pk in (match.owner_id, match.challenged_owner_id)
    kept = match.owner_id is None and match.pk in request.session.get(GUEST_MATCHES, [])
    if not (owner or kept) or not conf.is_game_enabled(match.game) or match.game not in REPLAY_GAMES:
        raise Http404
    return match


def _begin_fight(request, game, loadouts, kinds, fighter_ids):
    """Start a fight through ``service.start_fight``. Returns (match, problems, http status)."""
    if not ratelimit.allowed(request, "fight"):
        return None, [ratelimit.TOO_FAST["fight"]], 429
    visitor = _is_visitor(request.user)
    try:
        match = service.start_fight(
            None if visitor else request.user, game, loadouts, kinds=kinds, fighter_ids=fighter_ids,
            guest_match_ids=request.session.get(GUEST_MATCHES, []) if visitor else ())
    except service.TooManyQueued as exc:
        return None, [str(exc)], 429
    except SkillValidationError as exc:
        return None, exc.messages, 400
    if visitor:
        _remember_guest_match(request, match)
    return match, [], 200


@require_POST
def fight(request):
    """Fight now: a saved fighter (``fighter``) or, for a guest, the builder's unsaved fighter."""
    user = request.user
    visitor = _is_visitor(user)
    saved = request.POST.get("fighter")
    if saved:
        try:
            pk = int(saved)
        except ValueError:
            raise Http404
        if visitor:
            raise Http404
        fighter = _owned_fighter(request, pk, fighters.can_edit)
        game, data, fighter_id = fighter.game, _latest(fighter).loadout, fighter.pk
        fail = lambda errors, status: _render_list(request, errors, status)  # noqa: E731
    else:
        game = request.POST.get("game") or _default_game()
        if not conf.is_game_enabled(game):
            return _render_builder(request, game=_default_game(), errors=[NOT_OPEN], status=400)
        data, draft, problems = _check_form(game, request.POST)
        fail = lambda errors, status: _render_builder(  # noqa: E731
            request, game=game, draft=draft, name=request.POST.get("name", ""), errors=errors, status=status)
        if not visitor:
            return fail(["Save your fighter first, then start the fight from My fighters."], 400)
        if problems:
            return fail(problems, 400)
        fighter_id = None
    try:
        foe, foe_kind = presets.opponent(game, request.POST.get("opponent", ""))
    except KeyError:
        return fail(["Pick who your fighter will face."], 400)
    match, problems, status = _begin_fight(request, game, [data, foe], ("fighter", foe_kind), (fighter_id, None))
    if problems:
        return fail(problems, status)
    return redirect("skills:match", pk=match.pk)


def _my_side(request, match: SkillMatch) -> dict:
    return match.fighters[replay.your_side(match, request.user) or 0]


def _builder_from_match(request, match: SkillMatch):
    """Open the builder with the fighter the viewer sent into this match."""
    loadout = _my_side(request, match)["loadout"]
    return _render_builder(request, game=loadout["game"], draft=builder.draft_from_loadout(loadout),
                           name=loadout["name"])


def _change_url(request, match: SkillMatch) -> str:
    """Where "Change a skill" goes: the saved fighter if it still exists, else the builder with its skills."""
    fighter_id = _my_side(request, match).get("fighter_id")
    if fighter_id and not _is_visitor(request.user):
        fighter = SkillFighter.objects.filter(pk=fighter_id).first()
        if fighter and fighters.can_edit(request.user, fighter):
            return reverse("skills:edit", args=[fighter.pk])
    return f"{reverse('skills:new')}?{urlencode({'from': match.pk})}"


def _elsewhere_url(request, match: SkillMatch) -> str:
    """Where "Fight someone else" goes: the fighter's card on My fighters, or the builder for a guest."""
    fighter_id = _my_side(request, match).get("fighter_id")
    if fighter_id and not _is_visitor(request.user):
        fighter = SkillFighter.objects.filter(pk=fighter_id, is_deleted=False).first()
        if fighter and fighters.can_edit(request.user, fighter):
            return f"{reverse('skills:list')}#fighter-{fighter.pk}"
    return f"{reverse('skills:new')}?{urlencode({'from': match.pk})}"


def _render_match(request, match: SkillMatch, errors=(), status=200):
    user = request.user
    return render(request, "skills/match.html", {
        "match": match,
        "is_challenge": bool(match.challenged_owner_id),
        "names": [side["name"] for side in match.fighters],
        "your_name": _my_side(request, match)["name"],
        "status_url": reverse("skills:match_status", args=[match.pk]),
        "again_url": reverse("skills:match_again", args=[match.pk]),
        "change_url": _change_url(request, match),
        "elsewhere_url": _elsewhere_url(request, match),
        "game_label": registry.GAME_LABELS[match.game],
        "errors": list(errors),
        "visitor": _is_visitor(user),
        "anonymous": not user.is_authenticated,
    }, status=status)


@require_GET
def match_page(request, pk):
    return _render_match(request, _viewable_match(request, pk))


@require_GET
@gzip_page    # an Israelis replay carries a board for every move: large as text, small when compressed
def match_status(request, pk):
    """What the fight page asks every second or two. Never includes internal error text."""
    match = service.fail_if_stuck(_viewable_match(request, pk))
    if match.status == SkillMatch.Status.FINISHED:
        body = {"state": "done", "replay": replay.fight_payload(match, request.user)}
    elif match.status in service.ACTIVE:
        body = {"state": "waiting" if match.status == SkillMatch.Status.QUEUED else "running"}
    else:
        body = {"state": "failed"}
    response = JsonResponse(body)
    response["Cache-Control"] = "no-store"
    return response


@require_POST
def match_again(request, pk):
    """Rematch (same fighters, new seed, other colours) or, with ``same_colours``, retry a failed fight."""
    match = _viewable_match(request, pk)
    if match.challenged_owner_id:
        raise Http404  # a challenge is sent again from the arena, so it goes through every rule and limit
    sides = list(match.fighters)
    if request.POST.get("same_colours") != "1":
        sides.reverse()
    again, problems, status = _begin_fight(
        request, match.game, [s["loadout"] for s in sides], tuple(s["kind"] for s in sides),
        tuple(s.get("fighter_id") for s in sides))
    if problems:
        return _render_match(request, match, problems, status)
    return redirect("skills:match", pk=again.pk)


@login_required
@require_POST
def keep_guest_fighter(request):
    """Save the fighter a visitor fought with before signing up."""
    if is_guest(request.user):
        return guest_blocked_response(request)
    loadout = request.session.get(GUEST_FIGHTER)
    if not isinstance(loadout, dict):
        return redirect("skills:list")
    if not ratelimit.allowed(request, "save"):
        return _render_list(request, [ratelimit.TOO_FAST["save"]], 429)
    try:
        # The fighter was built before the account existed, so it takes the new gladiator name.
        loadout = service.enforce_gladiator_name(loadout, request.user, adopt=True)
        fighter, _ = fighters.create_fighter(request.user, loadout, game=loadout.get("game"))
    except service.GladiatorNameMissing:
        messages.warning(request, "Choose your gladiator name first. Then keep your fighter.")
        return redirect(f"{reverse('users:choose_gladiator_name')}?{urlencode({'next': reverse('skills:list')})}")
    except (SkillValidationError, fighters.NotAllowed) as exc:
        return _render_list(request, getattr(exc, "messages", [str(exc)]), 400)
    request.session.pop(GUEST_FIGHTER, None)
    messages.success(request, format_html("Saved {}.", fighter.name))
    return redirect("skills:list")


# ── Publish, accept challenges, share skills ─────────────────────────────────────────────────────
@login_required
@require_POST
def fighter_sharing(request, pk):
    """One switch on one of the owner's fighters: publish, accept challenges or share skills."""
    if is_guest(request.user):
        return guest_blocked_response(request)
    fighter = _owned_fighter(request, pk, fighters.can_edit)
    try:
        note = fighters.set_sharing(fighter, request.POST.get("action", ""), user=request.user)
    except fighters.NotAllowed as exc:
        messages.error(request, str(exc))
    else:
        messages.success(request, note)
    return redirect(_fighters_home(request, fighter))


# ── The arena: published fighters, and challenges ────────────────────────────────────────────────
ARENA_PAGE_SIZE = 24


def _render_arena(request, errors=(), status=200):
    user = request.user
    real_user = user.is_authenticated and not is_guest(user)
    page = Paginator(fighters.published_fighters().order_by("-wins", "-updated_at", "pk"),
                     ARENA_PAGE_SIZE).get_page(request.GET.get("page"))
    mine = list(fighters.list_fighters(user)) if real_user else []
    rows = []
    for fighter in page.object_list:
        # Skills are read only for a fighter whose owner chose to share them.
        skills = builder.describe_loadout(_latest(fighter).loadout) if fighter.share_skills else []
        rows.append({
            "fighter": fighter, "owner_name": challenges.display_name(fighter.owner),
            "show_record": fighter.games_counted >= conf.record_min_games(),
            "game_label": registry.GAME_LABELS[fighter.game], "skills": skills,
            "is_mine": real_user and fighter.owner_id == user.pk,
            "can_challenge": real_user and fighter.accepts_challenges and fighter.owner_id != user.pk,
            "my_options": [f for f in mine if f.game == fighter.game],
        })
    return render(request, "skills/arena.html", {
        "rows": rows, "page": page, "errors": list(errors), "real_user": real_user,
        "login_url": f"{resolve_url(settings.LOGIN_URL)}?{urlencode({'next': request.get_full_path()})}",
    }, status=status)


@require_GET
def arena(request):
    return _render_arena(request)


@login_required
@require_POST
def challenge(request):
    """Challenge a published fighter with one of your own. The worker plays both sides."""
    if is_guest(request.user):
        return guest_blocked_response(request)
    try:
        mine = get_object_or_404(SkillFighter, pk=int(request.POST.get("mine", "")))
        target = get_object_or_404(SkillFighter, pk=int(request.POST.get("target", "")))
    except ValueError:
        raise Http404
    try:
        match = challenges.challenge(request.user, mine, target)
    except challenges.ChallengeRefused as exc:
        return _render_arena(request, [str(exc)], exc.status)
    except service.TooManyQueued as exc:
        return _render_arena(request, [str(exc)], 429)
    except SkillValidationError as exc:
        return _render_arena(request, exc.messages, 400)
    messages.success(request, format_html("{} is on its way to fight {}. The other owner can watch the replay too.",
                                          mine.name, target.name))
    return redirect("skills:match", pk=match.pk)


@login_required
@require_GET
def my_challenges(request):
    user = request.user
    if is_guest(user):
        return guest_blocked_response(request)
    rows = []
    matches = list(challenges.my_challenges(user)[:100])
    side_ids = {s.get("fighter_id") for m in matches for s in m.fighters if s.get("fighter_id")}
    deleted = set(SkillFighter.objects.filter(pk__in=side_ids, is_deleted=True).values_list("pk", flat=True))
    for match in matches:
        you = replay.your_side(match, user)
        if you is None:
            continue
        mine, theirs = match.fighters[you], match.fighters[1 - you]
        sent = match.owner_id == user.pk
        other = match.challenged_owner if sent else match.owner
        done = match.status == SkillMatch.Status.FINISHED
        rows.append({
            "match": match, "sent": sent, "mine": mine["name"], "theirs": theirs["name"],
            "mine_deleted": mine.get("fighter_id") in deleted, "theirs_deleted": theirs.get("fighter_id") in deleted,
            "other_name": challenges.display_name(other),
            "outcome": replay.outcome_text(match, user) if done else None,
            "waiting": match.status in service.ACTIVE,
            "failed": not done and match.status not in service.ACTIVE,
        })
    return render(request, "skills/challenges.html", {"rows": rows})


@login_required
@require_POST
def report_fighter(request, pk):
    """Tell staff a published fighter's name is not OK."""
    if is_guest(request.user):
        return guest_blocked_response(request)
    fighter = get_object_or_404(SkillFighter, pk=pk, is_published=True, is_deleted=False)
    if not ratelimit.allowed(request, "report"):
        return _render_arena(request, [ratelimit.TOO_FAST["report"]], 429)
    try:
        fresh = fighters.report_fighter(fighter, reporter=request.user, reason=request.POST.get("reason", ""))
    except fighters.NotAllowed as exc:
        return _render_arena(request, [str(exc)], 400)
    messages.success(request, "Thanks. Staff will look at this name." if fresh else "You already reported this name.")
    return redirect("skills:arena")
