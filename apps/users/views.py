import json
import logging

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import login, update_session_auth_hash
from django.contrib.auth.decorators import login_required
from django.contrib.auth.hashers import make_password
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib.auth.views import LoginView, LogoutView
from django.core.exceptions import ValidationError
from django.core.mail import EmailMultiAlternatives
from django.db import IntegrityError, transaction
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.urls import reverse, reverse_lazy
from django.utils import timezone
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_decode, urlsafe_base64_encode
from django.views.decorators.http import require_POST
from django.views.generic import UpdateView

from .tokens import account_activation_token, email_change_token

from .forms import (
    CountrySetForm,
    EmailChangeRequestForm,
    GDPRRequestForm,
    ProfileForm,
    RegistrationForm,
    SetNewPasswordForm,
    StyledLoginForm,
)
from .countries import country_name as _country_name
from .gladiator import NAME_TAKEN_MESSAGE
from .models import CustomUser, GDPRRequest
from .guests import registered_required, is_guest, guest_blocked_response, can_view_game
from apps.games.models import Game
from apps.skills import mine as skill_mine
from apps.tournaments.models import Match

log = logging.getLogger(__name__)

# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
#  User Search (autocomplete for navbar)
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
@login_required
def user_search(request):
    """Return up to 8 users matching ?q= by username or AI name."""
    q = request.GET.get("q", "").strip()
    if len(q) < 2:
        return JsonResponse({"results": []})

    from django.db.models import Q
    users = (
        CustomUser.objects
        .filter(Q(username__icontains=q) | Q(ai_name__icontains=q), is_guest=False)
        .exclude(pk=request.user.pk)
        .only("pk", "username", "elo")[:8]
    )

    friend_ids = set(request.user.friends.values_list("pk", flat=True))

    results = [
        {
            "username": u.username,
            "elo": u.elo,
            "profile_url": f"/users/profile/@{u.username}/",
            "is_friend": u.pk in friend_ids,
            "fide_abbr": u.get_fide_title().get("abbr", ""),
            "fide_css": u.get_fide_title().get("css", ""),
            "fide_title": u.get_fide_title().get("title", ""),
        }
        for u in users
    ]
    return JsonResponse({"results": results})


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
#  Stat helpers
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
_TC_CATEGORIES = [
    {"label": "Bullet", "icon": "⚡", "css": "bullet", "max_base": 2},
    {"label": "Blitz",  "icon": "🔥", "css": "blitz",  "max_base": 9},
    {"label": "Rapid",  "icon": "🕐", "css": "rapid",  "max_base": 99999},
]


def _tc_category(tc_str: str) -> dict:
    """Map a time-control string like '3+1' to a category dict."""
    try:
        base = int(tc_str.split("+")[0])
    except (ValueError, IndexError, AttributeError):
        base = 3  # default to blitz
    for cat in _TC_CATEGORIES:
        if base <= cat["max_base"]:
            return cat
    return _TC_CATEGORIES[-1]


def _compute_stats(entries: list) -> dict:
    """Given a list of dicts with 'user_won' and 'is_draw' keys, return stats."""
    wins = sum(1 for e in entries if e["user_won"])
    draws = sum(1 for e in entries if e["is_draw"])
    losses = sum(1 for e in entries if not e["user_won"] and not e["is_draw"])
    total = wins + losses + draws
    win_rate = round(wins / total, 4) if total else 0.0
    # Compute current streak from most-recent games
    streak = 0
    for e in entries:  # entries should already be sorted newest-first
        if e["user_won"]:
            if streak >= 0:
                streak += 1
            else:
                break
        elif e["is_draw"]:
            break
        else:
            if streak <= 0:
                streak -= 1
            else:
                break
    return {
        "wins": wins,
        "losses": losses,
        "draws": draws,
        "total": total,
        "win_rate": win_rate,
        "win_rate_pct": round(win_rate * 100),
        "streak": streak,
    }


def _category_for_elo(elo: int) -> dict:
    """Return a category dict for a given ELO value (mirrors CustomUser.get_category)."""
    if elo >= 2700:
        return {"tier": "Super Grandmaster", "icon": "👑", "css": "text-yellow-300"}
    elif elo >= 2500:
        return {"tier": "Grandmaster",       "icon": "🏆", "css": "text-purple-400"}
    elif elo >= 2400:
        return {"tier": "International Master", "icon": "🥇", "css": "text-yellow-400"}
    elif elo >= 2300:
        return {"tier": "FIDE Master",       "icon": "🥈", "css": "text-blue-300"}
    elif elo >= 2200:
        return {"tier": "Candidate Master",  "icon": "🥈", "css": "text-gray-300"}
    elif elo >= 2000:
        return {"tier": "Expert",            "icon": "🥇", "css": "text-orange-400"}
    elif elo >= 1800:
        return {"tier": "Class A",           "icon": "🔴", "css": "text-red-400"}
    elif elo >= 1600:
        return {"tier": "Class B",           "icon": "🟠", "css": "text-orange-300"}
    elif elo >= 1400:
        return {"tier": "Class C",           "icon": "🟡", "css": "text-yellow-500"}
    elif elo >= 1200:
        return {"tier": "Class D",           "icon": "🟢", "css": "text-green-400"}
    else:
        return {"tier": "Beginner",          "icon": "🥉", "css": "text-amber-600"}


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
#  Registration — username-only, rate-limited, reCAPTCHA v3
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
def _get_client_ip(request):
    """Extract the real client IP from the request."""
    xff = request.META.get("HTTP_X_FORWARDED_FOR")
    if xff:
        return xff.split(",")[0].strip()
    return request.META.get("REMOTE_ADDR", "")


def _ratelimit_decorator():
    """Return the ratelimit decorator if django-ratelimit is installed, else identity."""
    try:
        from ratelimit.decorators import ratelimit
        return ratelimit(key="ip", rate="5/h", method="POST", block=False)
    except ImportError:
        return lambda f: f


def register(request):
    if request.user.is_authenticated:
        return redirect("users:profile")

    form = RegistrationForm(request.POST or None)

    if request.method == "POST":
        ip = _get_client_ip(request)

        if getattr(request, "limited", False):
            log.warning("Registration rate-limited for IP %s", ip)
            form.add_error(None, "Too many registration attempts from your IP. Please try again later.")
        elif form.is_valid():
            username = form.cleaned_data["username"]
            password = form.cleaned_data["password"]
            email = form.cleaned_data["email"]
            ai_name = form.cleaned_data["ai_name"]
            user = CustomUser(
                username=username, email=email, ai_name=ai_name, is_active=False,
                country=form.cleaned_data["country"], country_locked=True,
                country_set_at=timezone.now(),
            )
            user.password = make_password(password)
            try:
                user.save()
            except IntegrityError:
                # Two people chose the same name at the same moment: the unique index decided.
                form.add_error("ai_name", NAME_TAKEN_MESSAGE)
                return render(request, "users/register.html", {
                    "form": form,
                    "recaptcha_site_key": settings.RECAPTCHA_PUBLIC_KEY,
                })
            log.info("New user registered (pending activation): %s (IP: %s)", username, ip)

            uidb64 = urlsafe_base64_encode(force_bytes(user.pk))
            token = account_activation_token.make_token(user)
            activation_url = "{}{}".format(
                settings.SITE_URL,
                reverse("users:activate", args=[uidb64, token]),
            )
            ctx = {"user": user, "activation_url": activation_url, "site_url": settings.SITE_URL}
            text_body = render_to_string("users/activation_email.txt", ctx)
            html_body = render_to_string("users/activation_email.html", ctx)
            try:
                msg = EmailMultiAlternatives(
                    subject="Activate your Artificial Gladiator League account",
                    body=text_body,
                    from_email=settings.DEFAULT_FROM_EMAIL,
                    to=[email],
                )
                msg.attach_alternative(html_body, "text/html")
                msg.send()
            except Exception:
                log.exception(
                    "Activation email failed for user %s — rolling back registration",
                    username,
                )
                user.delete()
                form.add_error(None, "We couldn't send your activation email. Please try again.")
                return render(request, "users/register.html", {
                    "form": form,
                    "recaptcha_site_key": settings.RECAPTCHA_PUBLIC_KEY,
                })

            return redirect("users:activation_sent")
        else:
            # Log form errors to aid debugging (e.g. empty RECAPTCHA_PUBLIC_KEY)
            log.debug(
                "Registration form invalid for IP %s — errors: %s",
                ip,
                form.errors.as_json(),
            )

            # Surface a clear error if reCAPTCHA specifically failed
            if "captcha" in form.errors:
                log.warning(
                    "reCAPTCHA validation failed for IP %s. "
                    "Check that RECAPTCHA_PUBLIC_KEY and RECAPTCHA_PRIVATE_KEY are "
                    "set correctly in your environment. Get keys at: "
                    "https://www.google.com/recaptcha/admin/create",
                    ip,
                )
                form.add_error(None, "Invalid CAPTCHA - bots not allowed.")

    return render(request, "users/register.html", {
        "form": form,
        "recaptcha_site_key": settings.RECAPTCHA_PUBLIC_KEY,
    })


# Apply rate-limiting at module load time so the decorator wraps the function
register = _ratelimit_decorator()(register)


def activation_sent(request):
    """Confirmation page shown after registration."""
    return render(request, "users/activation_sent.html")


def activate(request, uidb64, token):
    """Validate the activation token and activate the account (single-use)."""
    try:
        uid = urlsafe_base64_decode(uidb64).decode()
        user = CustomUser.objects.get(pk=uid)
    except (TypeError, ValueError, OverflowError, CustomUser.DoesNotExist):
        user = None

    if user is not None and account_activation_token.check_token(user, token):
        # Atomic: only activates if still inactive — prevents race conditions
        updated = CustomUser.objects.filter(pk=user.pk, is_active=False).update(is_active=True)
        if updated:
            user.refresh_from_db()
            login(request, user)
            messages.success(request, "Your account has been activated! Welcome.", extra_tags="activation")
            return redirect("games:lobby")

    messages.error(
        request,
        "This activation link is invalid or has already been used.",
    )
    return redirect("users:login")


def _check_duplicate_ip(ip: str, new_user):
    """Basic multi-account detection: warn if IP matches existing accounts.

    Production: expand with Redis rate-limiting and device fingerprinting.
    Currently only logs a warning for admin review — does not block.
    """
    from django.contrib.sessions.models import Session
    # Simple heuristic — check last_login IP stored via session middleware
    # For now, just log for admin review
    log.info(
        "Registration IP check: user=%s ip=%s",
        new_user.username, ip,
    )


GAME_TYPES = [
    {"type": "chess", "label": "Chess"},
    {"type": "breakthrough", "label": "Breakthrough"},
    {"type": "israelis", "label": "Israelis"},
    {"type": "israelis_holdem", "label": "Israelis Hold'em"},
]


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
#  Login / Logout
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
class UserLoginView(LoginView):
    template_name = "users/login.html"
    authentication_form = StyledLoginForm
    redirect_authenticated_user = True


class UserLogoutView(LogoutView):
    next_page = "/"


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
#  Gladiator character sheet + rivalries
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
def _rivalry_context(user):
    """Head-to-head records from decisive games and completed tournament matches."""
    from django.db.models import Q

    h2h = {}

    def _add(opp_id, opp_name, won, ts):
        rec = h2h.setdefault(opp_id, {"opponent": opp_name, "wins": 0, "losses": 0, "last": ts})
        rec["wins" if won else "losses"] += 1
        if ts > rec["last"]:
            rec["last"] = ts

    games = Game.objects.filter(
        Q(white=user) | Q(black=user), winner__isnull=False, is_guest_game=False,
    ).values_list("white_id", "white__username", "black_id", "black__username", "winner_id", "timestamp")
    for w_id, w_name, b_id, b_name, win_id, ts in games:
        if w_id == user.pk:
            _add(b_id, b_name, win_id == user.pk, ts)
        else:
            _add(w_id, w_name, win_id == user.pk, ts)

    matches = Match.objects.filter(
        Q(player1=user) | Q(player2=user),
        match_status=Match.MatchStatus.COMPLETED,
        winner__isnull=False,
    ).values_list("player1_id", "player1__username", "player2_id", "player2__username", "winner_id", "timestamp")
    for p1_id, p1_name, p2_id, p2_name, win_id, ts in matches:
        if p1_id == user.pk:
            _add(p2_id, p2_name, win_id == user.pk, ts)
        else:
            _add(p1_id, p1_name, win_id == user.pk, ts)

    h2h.pop(None, None)
    rivals = sorted(
        (r for r in h2h.values() if r["wins"] + r["losses"] >= 2),
        key=lambda r: r["last"],
        reverse=True,
    )
    return {
        "rivalry_count": sum(1 for r in h2h.values() if r["wins"] > 0),
        "recent_rivalries": rivals[:5],
    }


@login_required
def save_gladiator_field(request):
    """HTMX POST: save one character-sheet field, return a toast fragment."""
    if request.method != "POST":
        return redirect("users:profile")

    field = request.POST.get("field", "")
    value = request.POST.get("value", "")
    labels = {"origin_story": "Story", "fighting_style": "Style", "current_mood": "Mood"}

    if field == "origin_story":
        value = value.strip()
        valid = len(value) <= 1000
    elif field == "fighting_style":
        valid = value in CustomUser.FightingStyle.values
    elif field == "current_mood":
        valid = value in CustomUser.MOODS
    else:
        valid = False

    if not valid:
        return render(request, "users/partials/gladiator_toast.html", {
            "ok": False, "message": "Invalid value.",
        })

    setattr(request.user, field, value)
    request.user.save(update_fields=[field])
    return render(request, "users/partials/gladiator_toast.html", {
        "ok": True, "message": f"{labels[field]} saved.",
    })


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
#  Public Profile (read-only, for viewing other users)
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
@login_required
def public_profile(request, username):
    """View another user's public profile with friend/chat actions."""
    profile_user = get_object_or_404(CustomUser, username=username)
    from apps.users.deleted import DELETED_USERNAME
    if profile_user.username == DELETED_USERNAME:
        raise Http404      # the stand-in for erased accounts has no profile
    if profile_user.is_guest and profile_user.pk != request.user.pk:
        raise Http404
    # If viewing own profile, redirect to the edit version
    if profile_user == request.user:
        return redirect("users:profile")

    # Compute friendship status for the social buttons
    # Social features removed — no friend or chat actions
    friendship_status = "none"
    friend_request_id = None

    return render(request, "users/profile.html", {
        "user_profile": profile_user,
        "category": profile_user.get_category(),
        "category_chess": _category_for_elo(profile_user.elo_chess),
        "category_breakthrough": _category_for_elo(profile_user.elo_breakthrough),
        "category_israelis": _category_for_elo(profile_user.elo_israelis),
        "category_israelis_holdem": _category_for_elo(profile_user.elo_israelis_holdem),
        "is_own_profile": False,
        "friendship_status": friendship_status,
        "friend_request_id": friend_request_id,
        "friends_list": profile_user.friends.only("pk", "username", "elo", "last_login"),
        **_rivalry_context(profile_user),
        **_game_history_context(profile_user),
    })


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
#  PayPal email (profile-level payout address)
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

@login_required
@registered_required
def save_paypal_email(request):
    """POST: validate and save the user's payout email to their profile.

    Accepts an optional hidden ``next`` field in the POST body; if present and
    safe (local path only), redirects there after saving — used to send the
    user straight back to the tournament terms page they came from.
    """
    if request.method != "POST":
        return redirect("users:profile")

    from django.core.exceptions import ValidationError as DjangoValidationError
    from django.core.validators import validate_email as _validate_email
    from django.utils.http import url_has_allowed_host_and_scheme

    raw = request.POST.get("paypal_email", "").strip()
    next_url = request.POST.get("next", "").strip()
    # Only allow safe local redirects.
    if not url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}):
        next_url = ""

    profile_url = reverse_lazy("users:profile")

    if not raw:
        messages.error(request, "Please enter a payout email address.")
        return redirect(str(profile_url) + "?tab=paypal")

    try:
        _validate_email(raw)
    except DjangoValidationError:
        messages.error(request, "Enter a valid email address.")
        return redirect(str(profile_url) + "?tab=paypal")

    request.user.paypal_email = raw
    request.user.save(update_fields=["paypal_email"])
    messages.success(request, "Payout email saved.")
    log.info("User %s updated paypal_email", request.user.username)

    if next_url:
        return redirect(next_url)
    return redirect(str(profile_url) + "?tab=paypal")


@login_required
@registered_required
def delete_paypal_email(request):
    """POST: clear the user's PayPal payout email."""
    if request.method != "POST":
        return redirect("users:profile")

    request.user.paypal_email = ""
    request.user.save(update_fields=["paypal_email"])
    messages.success(request, "PayPal email removed.")
    log.info("User %s removed paypal_email", request.user.username)
    return redirect("users:profile")


@login_required
@registered_required
def save_country(request):
    """POST only: set the country of residence ONCE, or toggle the profile-flag preference.

    ``action=flag`` toggles ``show_flag`` (always allowed). ``action=set`` sets the
    country for an account that has none and locks it. A saved country is never
    changed here, whatever the POST carries.
    """
    from urllib.parse import quote
    from django.utils.http import url_has_allowed_host_and_scheme

    if request.method != "POST":
        return redirect("users:profile")

    next_url = request.POST.get("next", "").strip()
    if not url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}):
        next_url = ""
    profile_url = reverse("users:profile") + "?tab=edit"
    back = profile_url + ("&next=" + quote(next_url, safe="/") if next_url else "")
    user = request.user

    if request.POST.get("action") == "flag":
        user.show_flag = request.POST.get("show_flag") == "1"
        user.save(update_fields=["show_flag"])
        messages.success(request, "Flag preference saved.")
        return redirect(profile_url)

    if user.country:
        messages.error(
            request,
            "Your country of residence is already saved and cannot be changed. "
            "To correct your country, contact support.",
        )
        return redirect(profile_url)

    form = CountrySetForm(request.POST)
    if not form.is_valid():
        for errors in form.errors.values():
            for error in errors:
                messages.error(request, error)
        return redirect(back)

    if not user.claim_country(form.cleaned_data["country"]):
        messages.error(request, "Your country of residence is already saved and cannot be changed.")
        return redirect(profile_url)

    log.info("User %s set country of residence to %s", user.username, user.country)
    messages.success(request, f"Country of residence saved: {_country_name(user.country)}. It is now locked.")
    return redirect(next_url or profile_url)


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
#  Email change
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
@login_required
@registered_required
def request_email_change(request):
    profile_url = reverse("users:profile") + "?tab=edit"
    if request.method != "POST":
        return redirect(profile_url)

    form = EmailChangeRequestForm(request.POST)
    if not form.is_valid():
        for field_errors in form.errors.values():
            for error in field_errors:
                messages.error(request, error)
        return redirect(profile_url)

    new_email = form.cleaned_data["new_email"]
    user = request.user
    user.pending_email = new_email
    user.save(update_fields=["pending_email"])

    uidb64 = urlsafe_base64_encode(force_bytes(user.pk))
    token = email_change_token.make_token(user)
    confirm_url = "{}{}".format(
        settings.SITE_URL,
        reverse("users:confirm_email_change", args=[uidb64, token]),
    )
    ctx = {
        "user": user,
        "confirm_url": confirm_url,
        "site_url": settings.SITE_URL,
        "new_email": new_email,
    }
    text_body = render_to_string("users/email_change_confirmation.txt", ctx)
    html_body = render_to_string("users/email_change_confirmation.html", ctx)
    try:
        msg = EmailMultiAlternatives(
            subject="Confirm your new email for Artificial Gladiator League",
            body=text_body,
            from_email=settings.DEFAULT_FROM_EMAIL,
            to=[new_email],
        )
        msg.attach_alternative(html_body, "text/html")
        msg.send()
    except Exception:
        log.exception("Email change confirmation send failed for user %s", user.username)
        user.pending_email = None
        user.save(update_fields=["pending_email"])
        messages.error(request, "Failed to send confirmation email. Please try again.")
        return redirect(profile_url)

    messages.success(
        request,
        f"Confirmation email sent to {new_email}. Click the link there to finish updating your email.",
    )
    return redirect(profile_url)


def confirm_email_change(request, uidb64, token):
    """GET: apply the new email once the user clicks the confirmation link."""
    try:
        uid = urlsafe_base64_decode(uidb64).decode()
        user = CustomUser.objects.get(pk=uid)
    except (TypeError, ValueError, OverflowError, CustomUser.DoesNotExist):
        user = None

    if user is not None and email_change_token.check_token(user, token) and user.pending_email:
        user.email = user.pending_email
        user.pending_email = None
        user.save(update_fields=["email", "pending_email"])
        messages.success(request, "Your email has been updated.")
        log.info("User %s confirmed email change.", user.username)
    else:
        messages.error(request, "This confirmation link is invalid or has already been used.")

    return redirect("users:profile")


@login_required
@registered_required
def change_password(request):
    """POST: set a new password and keep the session alive."""
    profile_url = reverse("users:profile") + "?tab=edit"
    if request.method != "POST":
        return redirect(profile_url)

    form = SetNewPasswordForm(request.POST)
    if not form.is_valid():
        for field_errors in form.errors.values():
            for error in field_errors:
                messages.error(request, error)
        return redirect(profile_url)

    request.user.set_password(form.cleaned_data["new_password1"])
    request.user.save()
    update_session_auth_hash(request, request.user)
    messages.success(request, "Your password has been updated.")
    log.info("User %s changed their password.", request.user.username)
    return redirect(profile_url)


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
#  Profile (UpdateView)
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
def _skill_files_context(user) -> dict:
    """What the "My skill files" tab shows: one JSON fighter file slot per open game."""
    from apps.skills import conf as skills_conf

    return {"skill_file_groups": skill_mine.file_groups(user), "skill_file_max": skills_conf.max_file_bytes(),
            "earlier_fighters": skill_mine.earlier_rows(user)}


def _game_history_context(user) -> dict:
    """Match history and per-game statistics of ``user``: the profile page and the public profile both show them."""
    ctx = {}

    # ── Tournament match history ───────────────────────
    matches_as_p1 = Match.objects.filter(
        player1=user,
        match_status=Match.MatchStatus.COMPLETED,
        is_armageddon=False,
    ).select_related("player2", "tournament")
    matches_as_p2 = Match.objects.filter(
        player2=user,
        match_status=Match.MatchStatus.COMPLETED,
        is_armageddon=False,
    ).select_related("player1", "tournament")

    tournament_entries = []
    for m in matches_as_p1:
        tc_cat = _tc_category(m.time_control)
        tournament_entries.append({
            "replay_id": m.pk,
            "replay_type": "match",
            "tournament_id": m.tournament_id,
            "tournament_name": m.tournament.name,
            "round_num": m.round_num,
            "opponent": m.player2.username,
            "opponent_flag": m.player2.country_flag,
            "result": m.result,
            "user_won": m.winner_id == user.pk,
            "is_draw": m.result == "1/2-1/2",
            "date": m.timestamp,
            "time_control": m.time_control,
            "tc_css": tc_cat["css"],
            "tc_label": tc_cat["label"],
            "game_type": getattr(m.tournament, "game_type", "chess") or "chess",
        })
    for m in matches_as_p2:
        tc_cat = _tc_category(m.time_control)
        tournament_entries.append({
            "replay_id": m.pk,
            "replay_type": "match",
            "tournament_id": m.tournament_id,
            "tournament_name": m.tournament.name,
            "round_num": m.round_num,
            "opponent": m.player1.username,
            "opponent_flag": m.player1.country_flag,
            "result": m.result,
            "user_won": m.winner_id == user.pk,
            "is_draw": m.result == "1/2-1/2",
            "date": m.timestamp,
            "time_control": m.time_control,
            "tc_css": tc_cat["css"],
            "tc_label": tc_cat["label"],
            "game_type": getattr(m.tournament, "game_type", "chess") or "chess",
        })
    tournament_entries.sort(key=lambda h: h["date"], reverse=True)

    # ── One-on-one (casual) game history ───────────────
    COMPLETED = [
        Game.Status.WHITE_WINS,
        Game.Status.BLACK_WINS,
        Game.Status.DRAW,
        Game.Status.TIMEOUT_WHITE,
        Game.Status.TIMEOUT_BLACK,
    ]
    casual_as_white = Game.objects.filter(
        white=user,
        is_tournament_game=False,
        is_guest_game=False,
        status__in=COMPLETED,
    ).select_related("black")
    casual_as_black = Game.objects.filter(
        black=user,
        is_tournament_game=False,
        is_guest_game=False,
        status__in=COMPLETED,
    ).select_related("white")

    oneonone_entries = []
    for g in casual_as_white:
        tc_cat = _tc_category(g.time_control)
        is_draw = g.result == "1/2-1/2"
        user_won = g.winner_id == user.pk
        oneonone_entries.append({
            "replay_id": g.pk,
            "replay_type": "game",
            "tournament_id": None,
            "tournament_name": "",
            "round_num": "",
            "opponent": g.black.username if g.black else "?",
            "opponent_flag": g.black.country_flag if g.black else "",
            "result": g.result,
            "user_won": user_won,
            "is_draw": is_draw,
            "date": g.timestamp,
            "time_control": g.time_control,
            "tc_css": tc_cat["css"],
            "tc_label": tc_cat["label"],
            "game_type": g.game_type,
        })
    for g in casual_as_black:
        tc_cat = _tc_category(g.time_control)
        is_draw = g.result == "1/2-1/2"
        user_won = g.winner_id == user.pk
        oneonone_entries.append({
            "replay_id": g.pk,
            "replay_type": "game",
            "tournament_id": None,
            "tournament_name": "",
            "round_num": "",
            "opponent": g.white.username if g.white else "?",
            "opponent_flag": g.white.country_flag if g.white else "",
            "result": g.result,
            "user_won": user_won,
            "is_draw": is_draw,
            "date": g.timestamp,
            "time_control": g.time_control,
            "tc_css": tc_cat["css"],
            "tc_label": tc_cat["label"],
            "game_type": g.game_type,
        })
    oneonone_entries.sort(key=lambda h: h["date"], reverse=True)

    # ── Merged history (tournament + one-on-one) ───────
    all_history = tournament_entries + oneonone_entries
    all_history.sort(key=lambda h: h["date"], reverse=True)
    ctx["match_history"] = all_history[:100]

    # ── Format stats for Stats & History tab ───────────
    def _build_format_block(label, icon, entries):
        """Build a format stats dict with overall + per-time-control breakdown."""
        overall = _compute_stats(entries)
        # Group by time-control category
        tc_buckets = {}
        for e in entries:
            key = e.get("tc_label", "Blitz")
            tc_buckets.setdefault(key, []).append(e)
        time_controls = []
        for tc_meta in _TC_CATEGORIES:
            bucket = tc_buckets.get(tc_meta["label"], [])
            if bucket:
                stats = _compute_stats(bucket)
                stats["label"] = tc_meta["label"]
                stats["icon"] = tc_meta["icon"]
                stats["css"] = tc_meta["css"]
                time_controls.append(stats)
        return {
            "label": label,
            "icon": icon,
            "overall": overall,
            "time_controls": time_controls,
        }

    # Split entries by game type
    chess_tournament = [e for e in tournament_entries if e.get("game_type", "chess") == "chess"]
    chess_casual     = [e for e in oneonone_entries if e.get("game_type", "chess") == "chess"]
    bt_tournament    = [e for e in tournament_entries if e.get("game_type") == "breakthrough"]
    bt_casual        = [e for e in oneonone_entries if e.get("game_type") == "breakthrough"]
    isr_tournament   = [e for e in tournament_entries if e.get("game_type") == "israelis"]
    isr_casual       = [e for e in oneonone_entries if e.get("game_type") == "israelis"]
    ish_tournament   = [e for e in tournament_entries if e.get("game_type") == "israelis_holdem"]
    ish_casual       = [e for e in oneonone_entries if e.get("game_type") == "israelis_holdem"]

    chess_all = chess_tournament + chess_casual
    chess_all.sort(key=lambda h: h["date"], reverse=True)
    bt_all = bt_tournament + bt_casual
    bt_all.sort(key=lambda h: h["date"], reverse=True)
    isr_all = isr_tournament + isr_casual
    isr_all.sort(key=lambda h: h["date"], reverse=True)
    ish_all = ish_tournament + ish_casual
    ish_all.sort(key=lambda h: h["date"], reverse=True)

    ctx["game_type_stats"] = [
        {
            "game_type": "chess",
            "label": "Chess",
            "icon": "♟",
            "elo": user.elo_chess,
            "elo_css": "text-brand",
            "overall": _compute_stats(chess_all),
            "formats": [
                _build_format_block("Tournament Games", "🏆", chess_tournament),
                _build_format_block("One-on-One Games", "⚔️", chess_casual),
            ],
        },
        {
            "game_type": "breakthrough",
            "label": "Breakthrough",
            "icon": "♙",
            "elo": user.elo_breakthrough,
            "elo_css": "text-purple-400",
            "overall": _compute_stats(bt_all),
            "formats": [
                _build_format_block("Tournament Games", "🏆", bt_tournament),
                _build_format_block("One-on-One Games", "⚔️", bt_casual),
            ],
        },
        {
            "game_type": "israelis",
            "label": "Israelis",
            "icon": "🁣",
            "elo": user.elo_israelis,
            "elo_css": "text-purple-400",
            "overall": _compute_stats(isr_all),
            "formats": [
                _build_format_block("Tournament Games", "🏆", isr_tournament),
                _build_format_block("One-on-One Games", "⚔️", isr_casual),
            ],
        },
                            {
                                "game_type": "israelis_holdem",
                                "label": "Israelis Hold'em",
                                "icon": "\U0001F0A3",
                                "elo": user.elo_israelis_holdem,
                                "elo_css": "text-purple-400",
                                "overall": _compute_stats(ish_all),
                                "formats": [
                                    _build_format_block("Tournament Games", "\U0001F3C6", ish_tournament),
                                    _build_format_block("One-on-One Games", "\u2694\ufe0f", ish_casual),
                                ],
                            },
    ]

    # Keep legacy format_stats for backward compat if anything else uses it
    ctx["format_stats"] = [
        _build_format_block("Tournament Games", "🏆", tournament_entries),
        _build_format_block("One-on-One Games", "⚔️", oneonone_entries),
    ]

    return ctx


class ProfileView(LoginRequiredMixin, UpdateView):
    model = CustomUser
    form_class = ProfileForm
    template_name = "users/profile.html"
    success_url = reverse_lazy("users:profile")

    def get_object(self, queryset=None):
        return self.request.user

    def get(self, request, *args, **kwargs):
        # A real account that has no gladiator name yet chooses it first. It is asked for once and is then permanent.
        if not is_guest(request.user) and not request.user.has_gladiator_name:
            return redirect("users:choose_gladiator_name")
        return super().get(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        user = self.request.user
        ctx["user_profile"] = user
        ctx["category"] = user.get_category()
        if not is_guest(user):
            ctx.update(_skill_files_context(user))

        # Per-game categories derived from each game's ELO independently
        ctx["category_chess"] = _category_for_elo(user.elo_chess)
        ctx["category_breakthrough"] = _category_for_elo(user.elo_breakthrough)
        ctx["category_israelis"] = _category_for_elo(user.elo_israelis)
        ctx["category_israelis_holdem"] = _category_for_elo(user.elo_israelis_holdem)

        ctx["is_own_profile"] = True
        ctx["fields_locked"] = True
        ctx["friends_list"] = user.friends.only("pk", "username", "elo", "last_login")
        ctx["email_change_form"] = EmailChangeRequestForm()
        ctx["password_change_form"] = SetNewPasswordForm()
        ctx["country_name"] = _country_name(user.country)
        ctx["country_set_form"] = None if user.country else CountrySetForm()
        ctx.update(_rivalry_context(user))

        # No-code skill fighters (My fighters tab): a real account only, and only while a game is open.
        ctx["skill_groups"] = [] if user.is_guest else skill_mine.groups_by_game(user)

        ctx.update(_game_history_context(user))

        # ── Tournament readiness per game: the user's counter ("12/30 rated games") ─────────────
        from apps.tournaments import disqualify
        from apps.users import rating_lock

        tournament_readiness = []
        if not is_guest(user):
            for g in GAME_TYPES:
                standing = rating_lock.progress(user, g["type"])
                entries = disqualify.at_risk(user, g["type"])
                tournament_readiness.append({
                    "game_type": g["type"],
                    "label": g["label"],
                    "standing": standing,
                    "ready": standing.ok,
                    "changed": (not standing.ok) and rating_lock.has_played_before(user, g["type"]),
                    "remaining": standing.needed - standing.done,
                    "running": [e.tournament for e in entries if e.tournament.status == e.tournament.Status.ONGOING],
                    "waiting": [e.tournament for e in entries if e.tournament.status != e.tournament.Status.ONGOING],
                    "disqualified": [e.tournament for e in disqualify.disqualified_entries(user, g["type"])
                                     .select_related("tournament")],
                })
        ctx["tournament_readiness"] = tournament_readiness

        return ctx

    def post(self, request, *args, **kwargs):
        """A registered account has nothing to save on this page."""
        if is_guest(request.user):
            return guest_blocked_response(request)
        return redirect("users:profile")


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
#  GDPR — Data Access & Deletion
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
@login_required
@registered_required
def gdpr_portal(request):
    """GDPR portal: submit data-access or deletion requests, view history."""
    user = request.user
    existing = user.gdpr_requests.all()[:10]

    if request.method == "POST":
        form = GDPRRequestForm(request.POST)
        if form.is_valid():
            # Prevent duplicate pending requests of the same type
            pending = existing.filter(
                request_type=form.cleaned_data["request_type"],
                status__in=["pending", "processing"],
            )
            if pending.exists():
                messages.warning(
                    request,
                    "You already have a pending request of this type.",
                )
            else:
                obj = form.save(commit=False)
                obj.user = user
                obj.save()
                messages.success(
                    request,
                    "Your request has been submitted. We'll process it within 30 days.",
                )
            return redirect("users:gdpr")
    else:
        form = GDPRRequestForm()

    return render(request, "users/gdpr.html", {
        "form": form,
        "requests": existing,
    })


@login_required
@registered_required
def gdpr_export(request):
    """Return user's full data as JSON (GDPR Art. 15 — Right of Access)."""
    from django.db.models import Q
    user = request.user

    def _game_rows(qs):
        from apps.games.israelis_holdem_engine import public_events
        rows = []
        for g in qs.select_related("white", "black"):
            rows.append({
                "id": g.pk,
                "white": g.white.username if g.white else None,
                "black": g.black.username if g.black else None,
                "result": g.result,
                "time_control": g.time_control,
                "timestamp": g.timestamp.isoformat() if g.timestamp else None,
                "elo_change_white": g.elo_change_white,
                "elo_change_black": g.elo_change_black,
                "pgn": g.pgn,
                # Hold'em: the stored list contains the deal (hidden hands); export only public events.
                "move_list": (public_events(g.move_list) if g.game_type == Game.GameType.ISRAELIS_HOLDEM
                              else g.move_list),
            })
        return rows

    chess_games = _game_rows(
        Game.objects.filter(
            Q(white=user) | Q(black=user),
            game_type=Game.GameType.CHESS,
        )
    )
    breakthrough_games = _game_rows(
        Game.objects.filter(
            Q(white=user) | Q(black=user),
            game_type=Game.GameType.BREAKTHROUGH,
        )
    )
    israelis_games = _game_rows(
        Game.objects.filter(
            Q(white=user) | Q(black=user),
            game_type=Game.GameType.ISRAELIS,
        )
    )
    israelis_holdem_games = _game_rows(
        Game.objects.filter(
            Q(white=user) | Q(black=user),
            game_type=Game.GameType.ISRAELIS_HOLDEM,
        )
    )

    data = {
        "username": user.username,
        "date_joined": user.date_joined.isoformat(),
        "last_login": user.last_login.isoformat() if user.last_login else None,
        "ag_name": user.ai_name,
        "skill_fighters": [
            {"game": f.game, "source": f.source, "name": f.name,
             "versions": [{"number": v.number, "created": v.created_at.isoformat(), "sha256": v.sha256,
                           "loadout": v.loadout} for v in f.versions.all()]}
            for f in user.skill_fighters.all()
        ],
        "elo_chess": user.elo_chess,
        "elo_breakthrough": user.elo_breakthrough,
        "elo_israelis": user.elo_israelis,
        "elo_israelis_holdem": user.elo_israelis_holdem,
        "wins": user.wins,
        "losses": user.losses,
        "draws": user.draws,
        "total_games": user.total_games,
        "current_streak": user.current_streak,
        "tournaments_entered": list(
            user.tournaments.values_list("name", flat=True)
        ),
        "tournament_matches": list(
            user.tournament_matches_as_p1.values(
                "tournament__name", "round_num", "result",
                "elo_change_p1", "timestamp",
            )
        ) + list(
            user.tournament_matches_as_p2.values(
                "tournament__name", "round_num", "result",
                "elo_change_p2", "timestamp",
            )
        ),
        "casual_games_as_white": list(
            user.games_as_white.values(
                "result", "elo_change_white", "time_control", "timestamp",
            )
        ),
        "casual_games_as_black": list(
            user.games_as_black.values(
                "result", "elo_change_black", "time_control", "timestamp",
            )
        ),
        "chess_games": chess_games,
        "breakthrough_games": breakthrough_games,
        "israelis_games": israelis_games,
        "israelis_holdem_games": israelis_holdem_games,
    }
    ai_name = user.ai_name or user.username
    response = JsonResponse(data, json_dumps_params={"indent": 2, "default": str})
    response["Content-Disposition"] = f'attachment; filename="AG_{ai_name}_data_export.json"'
    return response


@login_required
@registered_required
def gdpr_delete(request):
    """Process account deletion (GDPR Art. 17 — Right to Erasure)."""
    if request.method != "POST":
        return redirect("users:gdpr")

    user = request.user
    username = user.username
    user_id = user.pk

    # Delete the account, its fighters, versions and skill files. The matches it played are kept.
    from apps.users.erasure import erase_account
    erase_account(user)

    messages.success(request, "Your account, fighters and skill files have been permanently deleted. "
                              "Games you played stay in your opponents' history as \"Deleted user\".")
    log.info("GDPR deletion completed: user=%s", username)
    return redirect("core:home")


@login_required
def match_moves(request, match_id):
    """Return the UCI move list + FEN sequence for a completed tournament match.

    Used by the profile game-history replay board (AJAX).
    """
    import chess as _chess

    match = get_object_or_404(
        Match.objects.select_related("player1", "player2"),
        pk=match_id,
        match_status=Match.MatchStatus.COMPLETED,
    )

    # Get the primary (non-armageddon) game linked to this match
    from apps.games.models import Game
    game = _primary_game(match)
    if game is None:
        return JsonResponse({"moves": [], "fens": []})
    if not can_view_game(request.user, game):
        raise Http404
    if game.game_type != Game.GameType.CHESS:
        # Breakthrough and the Israelis games have their own replay data.
        return game_moves(request, game.pk)

    # Build FEN list by replaying UCI moves
    board = _chess.Board()
    fens = [board.fen()]
    sans = []
    for uci in (game.move_list or []):
        try:
            move = _chess.Move.from_uci(uci)
            sans.append(board.san(move))
            board.push(move)
            fens.append(board.fen())
        except (ValueError, _chess.InvalidMoveError):
            break

    return JsonResponse({
        "moves": sans,
        "fens": fens,
        "result": game.result,
        "white": match.player1.username,
        "black": match.player2.username,
        "user_color": "white" if match.player1_id == _profile_owner(request).pk else "black",
        "date": match.timestamp.strftime("%Y-%m-%d %H:%M") if match.timestamp else "",
        "game_type": "chess",
    })


def _primary_game(match):
    """The main (non-armageddon) game of a tournament match, or any game of it."""
    return match.games.filter(armageddon_of__isnull=True).first() or match.games.first()


def _match_visible(viewer, match) -> bool:
    """A tournament match is shown to whoever may open its game; one without a game holds nothing private."""
    game = _primary_game(match)
    return game is None or can_view_game(viewer, game)


def _profile_owner(request):
    """Whose games a profile page asks for: ``?user=<username>``, else the viewer.

    Follows the same visibility as the public profile: no guests (except yourself) and no erased accounts.
    """
    username = request.GET.get("user")
    if not username or username == request.user.username:
        return request.user
    from apps.users.deleted import DELETED_USERNAME
    owner = get_object_or_404(CustomUser, username=username)
    if owner.username == DELETED_USERNAME or owner.is_guest:
        raise Http404
    return owner


@login_required
def activity_heatmap(request):
    """Return per-day game counts + game details for the last 365 days of the profile's owner.

    Used by the profile activity-calendar heatmap (AJAX). Games the viewer may not open are left out.
    Returns JSON: {days: [{date, count, games: [...]}], max_count, start_date}
    """
    from collections import defaultdict
    from datetime import timedelta
    import datetime

    user = _profile_owner(request)
    today = timezone.now().date()
    start = max(today - timedelta(days=364), user.date_joined.date())

    # ── Gather tournament matches ──────────────────
    t_as_p1 = Match.objects.filter(
        player1=user,
        match_status=Match.MatchStatus.COMPLETED,
        is_armageddon=False,
        timestamp__date__gte=start,
    ).select_related("player2", "tournament")
    t_as_p2 = Match.objects.filter(
        player2=user,
        match_status=Match.MatchStatus.COMPLETED,
        is_armageddon=False,
        timestamp__date__gte=start,
    ).select_related("player1", "tournament")
    if user.pk != request.user.pk:
        t_as_p1 = [m for m in t_as_p1 if _match_visible(request.user, m)]
        t_as_p2 = [m for m in t_as_p2 if _match_visible(request.user, m)]

    COMPLETED = [
        Game.Status.WHITE_WINS, Game.Status.BLACK_WINS, Game.Status.DRAW,
        Game.Status.TIMEOUT_WHITE, Game.Status.TIMEOUT_BLACK,
    ]
    c_as_w = Game.objects.filter(
        white=user, is_tournament_game=False, is_guest_game=False,
        status__in=COMPLETED, timestamp__date__gte=start,
    ).select_related("black")
    c_as_b = Game.objects.filter(
        black=user, is_tournament_game=False, is_guest_game=False,
        status__in=COMPLETED, timestamp__date__gte=start,
    ).select_related("white")
    if user.pk != request.user.pk:
        c_as_w = [g for g in c_as_w if can_view_game(request.user, g)]
        c_as_b = [g for g in c_as_b if can_view_game(request.user, g)]

    # bucket by date
    buckets = defaultdict(list)  # date_str -> [game_dict, ...]

    game_type_filter = request.GET.get("game_type")  # optional: 'chess' or 'breakthrough'

    for m in t_as_p1:
        gtype = getattr(m.tournament, "game_type", "chess") or "chess"
        if game_type_filter and gtype != game_type_filter:
            continue
        d = m.timestamp.date().isoformat()
        tc_cat = _tc_category(m.time_control)
        buckets[d].append({
            "id": m.pk, "type": "match",
            "opponent": m.player2.username,
            "opponent_flag": m.player2.country_flag,
            "result": m.result,
            "user_won": m.winner_id == user.pk,
            "is_draw": m.result == "1/2-1/2",
            "tc": m.time_control, "tc_css": tc_cat["css"],
            "tournament": m.tournament.name, "round": m.round_num,
            "time": m.timestamp.strftime("%H:%M"),
            "played_as": "white",
            "game_type": gtype,
        })
    for m in t_as_p2:
        gtype = getattr(m.tournament, "game_type", "chess") or "chess"
        if game_type_filter and gtype != game_type_filter:
            continue
        d = m.timestamp.date().isoformat()
        tc_cat = _tc_category(m.time_control)
        buckets[d].append({
            "id": m.pk, "type": "match",
            "opponent": m.player1.username,
            "opponent_flag": m.player1.country_flag,
            "result": m.result,
            "user_won": m.winner_id == user.pk,
            "is_draw": m.result == "1/2-1/2",
            "tc": m.time_control, "tc_css": tc_cat["css"],
            "tournament": m.tournament.name, "round": m.round_num,
            "time": m.timestamp.strftime("%H:%M"),
            "played_as": "black",
            "game_type": gtype,
        })
    for g in c_as_w:
        if game_type_filter and g.game_type != game_type_filter:
            continue
        d = g.timestamp.date().isoformat()
        tc_cat = _tc_category(g.time_control)
        buckets[d].append({
            "id": g.pk, "type": "game",
            "opponent": g.black.username if g.black else "?",
            "opponent_flag": g.black.country_flag if g.black else "",
            "result": g.result,
            "user_won": g.winner_id == user.pk,
            "is_draw": g.result == "1/2-1/2",
            "tc": g.time_control, "tc_css": tc_cat["css"],
            "tournament": None, "round": None,
            "time": g.timestamp.strftime("%H:%M"),
            "played_as": "white",
            "game_type": g.game_type,
        })
    for g in c_as_b:
        if game_type_filter and g.game_type != game_type_filter:
            continue
        d = g.timestamp.date().isoformat()
        tc_cat = _tc_category(g.time_control)
        buckets[d].append({
            "id": g.pk, "type": "game",
            "opponent": g.white.username if g.white else "?",
            "opponent_flag": g.white.country_flag if g.white else "",
            "result": g.result,
            "user_won": g.winner_id == user.pk,
            "is_draw": g.result == "1/2-1/2",
            "tc": g.time_control, "tc_css": tc_cat["css"],
            "tournament": None, "round": None,
            "time": g.timestamp.strftime("%H:%M"),
            "played_as": "black",
            "game_type": g.game_type,
        })

    # Build full day list (fill in zeros)
    days = []
    max_count = 0
    current = start
    while current <= today:
        ds = current.isoformat()
        games = buckets.get(ds, [])
        cnt = len(games)
        if cnt > max_count:
            max_count = cnt
        days.append({"date": ds, "count": cnt, "games": games})
        current += timedelta(days=1)

    return JsonResponse({
        "days": days,
        "max_count": max_count,
        "start_date": start.isoformat(),
    })


@login_required
def game_moves(request, game_id):
    """Return UCI move list + FEN sequence for a completed casual game (AJAX).

    Used by the profile game-history replay board for one-on-one games.
    """
    COMPLETED = [
        Game.Status.WHITE_WINS,
        Game.Status.BLACK_WINS,
        Game.Status.DRAW,
        Game.Status.TIMEOUT_WHITE,
        Game.Status.TIMEOUT_BLACK,
    ]
    game = get_object_or_404(Game, pk=game_id, status__in=COMPLETED)
    if not can_view_game(request.user, game):
        raise Http404
    owner_pk = _profile_owner(request).pk

    if game.game_type == Game.GameType.ISRAELIS_HOLDEM:
        # Hands are hidden: only public events (no deal) and a link to the server-redacted replay.
        from apps.games.israelis_holdem_engine import public_events
        return JsonResponse({
            "moves": public_events(game.move_list),
            "fens": [],
            "result": game.result,
            "white": game.white.username if game.white else "?",
            "black": game.black.username if game.black else "?",
            "user_color": "white" if game.white_id == owner_pk else "black",
            "date": game.timestamp.strftime("%Y-%m-%d %H:%M") if game.timestamp else "",
            "game_type": game.game_type,
            "replay_url": reverse("games:game_detail", args=[game.pk]),
            "replay_data_url": reverse("games:israelis_replay", args=[game.pk]),
        })

    if game.game_type in (Game.GameType.ISRAELIS, Game.GameType.ISHKUKA):
        # Own board: replayed on the game page, not on the profile's chess board.
        replay = "games:ishkuka_replay" if game.game_type == Game.GameType.ISHKUKA else "games:israelis_replay"
        return JsonResponse({
            "moves": list(game.move_list or []),
            "fens": [],
            "result": game.result,
            "white": game.white.username if game.white else "?",
            "black": game.black.username if game.black else "?",
            "user_color": "white" if game.white_id == owner_pk else "black",
            "date": game.timestamp.strftime("%Y-%m-%d %H:%M") if game.timestamp else "",
            "game_type": game.game_type,
            "replay_url": reverse("games:game_detail", args=[game.pk]),
            "replay_data_url": reverse(replay, args=[game.pk]),
        })

    is_bt = game.game_type == Game.GameType.BREAKTHROUGH

    if is_bt:
        from apps.games.breakthrough_engine import (
            _fen_to_grid, _grid_to_fen, STARTING_FEN, WHITE, BLACK,
            WHITE_PIECE, BLACK_PIECE, EMPTY, BOARD_SIZE, _sq_to_coords,
            _opponent_turn,
        )
        grid, turn = _fen_to_grid(STARTING_FEN)
        fens = [STARTING_FEN]
        move_labels = []
        for uci in (game.move_list or []):
            move_labels.append(uci)
            fr, fc = _sq_to_coords(uci[:2])
            tr, tc = _sq_to_coords(uci[2:4])
            grid[tr][tc] = grid[fr][fc]
            grid[fr][fc] = EMPTY
            turn = _opponent_turn(turn)
            fens.append(_grid_to_fen(grid, turn))
    else:
        import chess as _chess
        board = _chess.Board()
        fens = [board.fen()]
        move_labels = []
        for uci in (game.move_list or []):
            try:
                move = _chess.Move.from_uci(uci)
                move_labels.append(board.san(move))
                board.push(move)
                fens.append(board.fen())
            except (ValueError, _chess.InvalidMoveError):
                break

    return JsonResponse({
        "moves": move_labels,
        "fens": fens,
        "result": game.result,
        "white": game.white.username if game.white else "?",
        "black": game.black.username if game.black else "?",
        "user_color": "white" if game.white_id == owner_pk else "black",
        "date": game.timestamp.strftime("%Y-%m-%d %H:%M") if game.timestamp else "",
        "game_type": game.game_type,
    })
