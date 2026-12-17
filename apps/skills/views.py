"""Pages for building, uploading and editing no-code fighters, their version history, and fight replays.

Only ``service`` (for the rule list and the AI instructions) and ``fighters`` (for saving) are used here, so
SKILLS_ENABLED_GAMES is always respected. Saving needs a signed-in user; building and pasting are open so a
visitor can try the builder first. Fights happen in the lobby (for example against ShiRi). Versions are never
deleted, so there is no delete page.
"""
from __future__ import annotations

from pathlib import Path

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

from apps.skills import (aiparse, builder, cobol_parse, conf, fighters, guide as guide_page, mine, ratelimit,
                         registry, replay, service)
from apps.skills.models import SkillFighter, SkillFighterVersion, SkillMatch
from apps.skills.validation import SkillValidationError, canonical_json, parse_loadout_text, validate_loadout
from apps.tournaments import disqualify
from apps.users.guests import guest_blocked_response, is_guest

NOT_OPEN = "This game is not open yet. Choose a game from the list."
TABS = ("build", "ai", "upload", "cobol")
PENDING_CHANGE = "skills_pending_change"
SPEC_PATH = Path(__file__).resolve().parent / "skills.md"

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
                    fighter=None, version=None, status=200, cobol_text=None, cobol_preview=None):
    user = request.user
    gladiator_name = service.gladiator_name_of(user)
    can_save = user.is_authenticated and not is_guest(user)
    if cobol_text is None:
        cobol_text = cobol_parse.starter_script(game, gladiator_name or name)
    return render(request, "skills/builder.html", {
        "game": game,
        "game_label": registry.GAME_LABELS[game],
        "game_choices": registry.enabled_game_choices(),
        "ai_example": registry.AI_EXAMPLES[game],
        "cards": builder.card_views(game, draft or {}),
        "cobol_text": cobol_text,
        "cobol_preview": cobol_preview,
        "cobol_vocabulary": cobol_parse.vocabulary(game),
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
        "guest_account": is_guest(user),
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


# ── A save that changes the skills while a tournament is on ─────────────────────────────────────
def _confirm_first(request, *, kind, game, source, loadout, back, fighter=None, from_version=None):
    """If this save changes the skills and would end the player's tournament entries, keep the change in the session
    and show the confirm page instead of saving. Returns that response, or None when the save can go on."""
    if fighter is not None and fighter.slot_key is None:
        return None
    try:
        clean = validate_loadout(loadout, game=game)
    except SkillValidationError:
        return None
    if not fighters.is_skill_change(request.user, game, source, clean):
        return None
    entries = disqualify.at_risk(request.user, game)
    if not entries:
        return None
    request.session[PENDING_CHANGE] = {
        "user": request.user.pk, "kind": kind, "game": game, "source": source, "loadout": clean, "back": back,
        "fighter": fighter.pk if fighter is not None else None, "from_version": from_version}
    return render(request, "skills/confirm_change.html", {
        "game_label": registry.GAME_LABELS[game], "entries": entries, "back_url": back,
        "ongoing": [e for e in entries if e.tournament.status == e.tournament.Status.ONGOING]})


def _finish_save(request, *, kind, fighter, version, back, from_version=None):
    """The messages and the redirect after a save. A player disqualified by it goes to the explanation page."""
    effect = version.effect
    label = registry.GAME_LABELS[fighter.game]
    for tournament in effect.removed:
        messages.info(request, format_html(
            "You left {} because you changed your skills before it started.", tournament.name))
    if effect.disqualified:
        return redirect("tournaments:skill_disqualified", pk=effect.disqualified[0].pk)
    if kind == "new":
        messages.success(request, format_html(
            "Saved {} as your {} fighter (version {}). Earlier versions stay in its history.",
            fighter.name, label, version.number))
    elif kind == "upload":
        messages.success(request, format_html(
            "Uploaded {} as your {} skill file (version {}). Earlier versions stay in its history.",
            fighter.name, label, version.number))
    elif kind == "restore":
        messages.success(request, format_html("Saved version {} of {} with the skills of version {}.",
                                              version.number, fighter.name, from_version))
    else:
        messages.success(request, format_html("Saved {} as version {}.", fighter.name, version.number))
    return redirect(back)


@login_required
@require_http_methods(["GET", "POST"])
def confirm_change(request):
    """The player confirmed (or cancelled) a save that ends their tournament entries."""
    pending = request.session.get(PENDING_CHANGE)
    if not pending or pending.get("user") != request.user.pk:
        return redirect("skills:list")
    if request.method == "GET":
        return redirect(pending["back"])
    request.session.pop(PENDING_CHANGE, None)
    back = pending["back"]
    if "cancel" in request.POST:
        messages.info(request, "Nothing was saved. Your skills and your tournament entries are unchanged.")
        return redirect(back)
    try:
        if pending["kind"] in ("new", "upload"):
            fighter, version = fighters.save_to_slot(
                request.user, pending["loadout"], game=pending["game"], source=pending["source"])
        else:
            fighter = _owned_fighter(request, pending["fighter"], fighters.can_edit)
            version = fighters.save_version(fighter, pending["loadout"], editor=request.user)
    except (SkillValidationError, fighters.NotAllowed) as exc:
        for line in getattr(exc, "messages", [str(exc)]):
            messages.error(request, line)
        return redirect(back)
    return _finish_save(request, kind=pending["kind"], fighter=fighter, version=version, back=back,
                        from_version=pending.get("from_version"))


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
    return render(request, "skills/list.html", {
        "rows": rows, "can_build": bool(registry.enabled_game_choices()), "errors": list(errors),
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
    back = _fighters_home(request, profile=True)
    blocked = _confirm_first(request, kind="new", game=game, source=SkillFighter.Source.BUILT, loadout=data, back=back)
    if blocked is not None:
        return blocked
    try:
        fighter, version = fighters.save_to_slot(request.user, data, game=game)
    except SkillValidationError as exc:
        return _render_builder(request, game=game, draft=draft, name=name, errors=exc.messages, status=400)
    return _finish_save(request, kind="new", fighter=fighter, version=version, back=back)


def _compile_cobol(request, code: str, game: str, *, saving: bool) -> dict:
    """Compile a SYLBOL script for ``game`` into a checked loadout. Raises SkillValidationError.

    Anyone with a gladiator name gets that name whatever the script says (like a pasted answer); saving needs one.
    A visitor previewing a script keeps the name written in it.
    """
    if saving or service.gladiator_name_of(request.user):
        loadout = cobol_parse.parse_cobol_script(code, game=game, validate=False)
        loadout = service.enforce_gladiator_name(loadout, request.user, adopt=True)
        return validate_loadout(loadout, game=game)
    return cobol_parse.parse_cobol_script(code, game=game, validate=True)


@require_POST
def save_cobol(request):
    """The COBOL Code tab: "Check code" shows what the script does, "Compile and save" saves it as a new version."""
    game = request.POST.get("game") or _default_game()
    code = request.POST.get("code", "")
    if not conf.is_game_enabled(game):
        return _render_builder(request, game=_default_game(), errors=[NOT_OPEN], tab="cobol", status=400)
    show = dict(game=game, tab="cobol", cobol_text=code)
    if request.POST.get("action") == "check":
        if not ratelimit.allowed(request, "paste"):
            return _render_builder(request, errors=[ratelimit.TOO_FAST["paste"]], status=429, **show)
        try:
            loadout = _compile_cobol(request, code, game, saving=False)
        except SkillValidationError as exc:
            return _render_builder(request, errors=exc.messages, status=400, **show)
        return _render_builder(request, notice="The script is valid. This is what your fighter does.",
                               cobol_preview=builder.describe_loadout(loadout), **show)

    if is_guest(request.user):
        return guest_blocked_response(request)
    if not request.user.is_authenticated:
        return redirect_to_login(request.get_full_path())
    if not ratelimit.allowed(request, "save"):
        return _render_builder(request, errors=[ratelimit.TOO_FAST["save"]], status=429, **show)
    try:
        data = _compile_cobol(request, code, game, saving=True)
    except SkillValidationError as exc:
        return _render_builder(request, errors=exc.messages, status=400, **show)
    back = _fighters_home(request, profile=True)
    blocked = _confirm_first(request, kind="new", game=game, source=SkillFighter.Source.BUILT, loadout=data, back=back)
    if blocked is not None:
        return blocked
    try:
        fighter, version = fighters.save_to_slot(request.user, data, game=game)
    except SkillValidationError as exc:
        return _render_builder(request, errors=exc.messages, status=400, **show)
    return _finish_save(request, kind="new", fighter=fighter, version=version, back=back)


@require_GET
def sylbol_spec(request):
    """skills.md as plain text, for the Copy skills.md button and for pasting into an AI assistant."""
    return HttpResponse(SPEC_PATH.read_text(encoding="utf-8"), content_type="text/plain; charset=utf-8")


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
    back = _fighters_home(request)
    blocked = _confirm_first(request, kind="edit", game=fighter.game, source=fighter.source, loadout=data,
                             back=back, fighter=fighter)
    if blocked is not None:
        return blocked
    try:
        saved = fighters.save_version(fighter, data, editor=request.user)
    except (SkillValidationError, fighters.NotAllowed) as exc:
        return _render_builder(request, errors=getattr(exc, "messages", [str(exc)]), status=400, **show)
    return _finish_save(request, kind="edit", fighter=fighter, version=saved, back=back)


# ── Version history ──────────────────────────────────────────────────────────────────────────────
HISTORY_PAGE_SIZE = 100


@login_required
@require_GET
def fighter_history(request, pk):
    fighter = _owned_fighter(request, pk, fighters.can_edit)
    page = Paginator(fighter.versions.order_by("-number"), HISTORY_PAGE_SIZE).get_page(request.GET.get("page"))
    return render(request, "skills/history.html", {
        "fighter": fighter, "game_label": registry.GAME_LABELS[fighter.game], "rows": mine.history(fighter, page),
        "page": page, "current": _latest(fighter).number,
        "nxt": _nxt(request), "back_url": _fighters_home(request)})


@login_required
@require_GET
def fighter_versions_json(request, pk):
    """Every version of one of the owner's fighters, oldest first, for the profile's version history card."""
    fighter = _owned_fighter(request, pk, fighters.can_edit)
    versions = mine.version_timeline(fighter)
    current = versions[-1]["number"] if versions else None
    for row in versions:
        row["view_url"] = reverse("skills:version", args=[fighter.pk, row["number"]]) + "?next=profile"
        row["url"] = row["view_url"]
        row["restore_url"] = reverse("skills:restore", args=[fighter.pk, row["number"]])
        row["is_current"] = row["number"] == current
    response = JsonResponse({"fighter": fighter.name, "current": current, "versions": versions})
    response["Cache-Control"] = "no-store"
    return response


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
    if request.POST.get("return_to") == "profile":
        history = f"{_fighters_home(request, profile=True)}#fighter-{fighter.pk}"
    else:
        history = f"{reverse('skills:history', args=[fighter.pk])}{_nxt(request)}"
    if not ratelimit.allowed(request, "save"):
        messages.error(request, ratelimit.TOO_FAST["save"])
        return redirect(history)
    try:
        name = _gladiator_name_or_raise(request.user)
        blocked = _confirm_first(request, kind="restore", game=fighter.game, source=fighter.source,
                                 loadout={**version.loadout, "name": name}, back=history, fighter=fighter,
                                 from_version=version.number)
        if blocked is not None:
            return blocked
        saved = fighters.restore_version(fighter, version, user=request.user, name=name)
    except (SkillValidationError, fighters.NotAllowed) as exc:
        messages.error(request, format_html("{}", " ".join(getattr(exc, "messages", [str(exc)]))))
        return redirect(history)
    return _finish_save(request, kind="restore", fighter=fighter, version=saved, back=history,
                        from_version=version.number)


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
    name always gets that name, whatever name the file or answer carries; anyone else keeps the name in the file."""
    if service.gladiator_name_of(request.user):
        return service.enforce_gladiator_name(loadout, request.user, adopt=True)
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
    loadout = validate_loadout(service.enforce_gladiator_name(loadout, request.user, adopt=True))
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
        blocked = _confirm_first(request, kind="upload", game=game, source=SkillFighter.Source.FILE,
                                 loadout=loadout, back=back)
        if blocked is not None:
            return blocked
        fighter, version = fighters.save_to_slot(request.user, loadout, game=game, source=SkillFighter.Source.FILE)
    except (SkillValidationError, fighters.NotAllowed) as exc:
        for line in getattr(exc, "messages", [str(exc)]):
            messages.error(request, line)
        return redirect(back)
    return _finish_save(request, kind="upload", fighter=fighter, version=version, back=back)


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


def _viewable_match(request, pk) -> SkillMatch:
    """The match if this person fought it; otherwise a 404 that reveals nothing.

    Both owners of a challenge may open it; an older fight is only for the person who started it.
    """
    try:
        match = get_object_or_404(SkillMatch, pk=int(pk))
    except (TypeError, ValueError):
        raise Http404
    user = request.user
    owner = user.is_authenticated and not is_guest(user) and user.pk in (match.owner_id, match.challenged_owner_id)
    if not owner or not conf.is_game_enabled(match.game) or match.game not in REPLAY_GAMES:
        raise Http404
    return match


def _my_side(request, match: SkillMatch) -> dict:
    return match.fighters[replay.your_side(match, request.user) or 0]


def _change_url(request, match: SkillMatch) -> str:
    """Where "Change a skill" goes: the saved fighter if it still exists, else the builder."""
    fighter_id = _my_side(request, match).get("fighter_id")
    if fighter_id:
        fighter = SkillFighter.objects.filter(pk=fighter_id).first()
        if fighter and fighters.can_edit(request.user, fighter):
            return reverse("skills:edit", args=[fighter.pk])
    return reverse("skills:new")


def _elsewhere_url(request, match: SkillMatch) -> str:
    """Where "Back to My fighters" goes: the fighter's card if it still exists."""
    fighter_id = _my_side(request, match).get("fighter_id")
    if fighter_id:
        fighter = SkillFighter.objects.filter(pk=fighter_id, is_deleted=False).first()
        if fighter and fighters.can_edit(request.user, fighter):
            return f"{reverse('skills:list')}#fighter-{fighter.pk}"
    return reverse("skills:list")


def _render_match(request, match: SkillMatch, errors=(), status=200):
    return render(request, "skills/match.html", {
        "match": match,
        "names": [side["name"] for side in match.fighters],
        "status_url": reverse("skills:match_status", args=[match.pk]),
        "change_url": _change_url(request, match),
        "elsewhere_url": _elsewhere_url(request, match),
        "game_label": registry.GAME_LABELS[match.game],
        "errors": list(errors),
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
