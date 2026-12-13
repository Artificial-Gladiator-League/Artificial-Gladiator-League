import json
import logging
import shutil
from pathlib import Path

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import login, update_session_auth_hash
from django.contrib.auth.decorators import login_required
from django.contrib.auth.hashers import make_password
from django.contrib.auth.mixins import LoginRequiredMixin
from django.contrib.auth.views import LoginView, LogoutView
from django.core.exceptions import ValidationError
from django.core.mail import EmailMultiAlternatives
from django.db import transaction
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
from .diagnostics import get_missing_model_message
from .models import CustomUser, DiagnosticRun, GDPRRequest, UserGameModel, validate_hf_repo_id
from .repo_id import normalize_hf_repo_id
from .guests import registered_required, is_guest, guest_blocked_response
from .guided_steps import build_steps, next_step_line
from apps.games.models import Game
from apps.skills import mine as skill_mine
from apps.tournaments.models import Match

log = logging.getLogger(__name__)

# ── Hugging Face Hub — optional; graceful fallback if not installed ──────────
try:
    from huggingface_hub import HfApi, hf_hub_download
    from huggingface_hub.utils import (
        EntryNotFoundError,
        GatedRepoError,
        HfHubHTTPError,
        LocalEntryNotFoundError,
        RepositoryNotFoundError,
    )
    _HF_AVAILABLE = True
except ImportError:
    _HF_AVAILABLE = False
    # Sentinel classes keep except-clauses valid even when the library is absent.
    class _MissingHfImport(Exception):
        pass
    HfApi = None  # type: ignore[assignment,misc]
    hf_hub_download = None  # type: ignore[assignment]
    GatedRepoError = _MissingHfImport  # type: ignore[assignment,misc]
    HfHubHTTPError = _MissingHfImport  # type: ignore[assignment,misc]
    EntryNotFoundError = _MissingHfImport  # type: ignore[assignment,misc]
    LocalEntryNotFoundError = _MissingHfImport  # type: ignore[assignment,misc]
    RepositoryNotFoundError = _MissingHfImport  # type: ignore[assignment,misc]
    log.warning(
        "huggingface_hub is not installed — HF model validation and file-status "
        "endpoints will be unavailable. Install it with: "
        "pip install 'huggingface-hub>=0.20,<1.0'"
    )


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
            user.save()
            log.info("New user registered (pending activation): %s (AI: %s, IP: %s)", username, ai_name, ip)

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
        updated = CustomUser.objects.filter(pk=user.pk, is_active=False).update(
            is_active=True,
            last_model_validation_date=timezone.now().date(),
        )
        if updated:
            user.refresh_from_db()
            # Preload models before finalizing login (non-blocking).
            try:
                from apps.games.model_preloader import preload_user_models
                try:
                    preload_user_models(user.pk)
                except Exception as e:
                    log.exception("Preload failed (non-critical) during activation for user %s: %s", user.pk, e)
            except Exception:
                log.exception("Model preload import failed during activation for user %s", user.pk)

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


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
#  AI Models (per-game configuration)
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

def _check_repo_id_shape(repo_id: str):
    """Return an error string if *repo_id* isn't a valid 'owner/repo' shape. None on success.

    Delegates to the shared ``validate_hf_repo_id`` so pasted Space URLs get
    the specific "not the Space URL" message instead of a generic format error.
    """
    try:
        validate_hf_repo_id(repo_id)
        return None
    except ValidationError as exc:
        return exc.messages[0]


def validate_hf_repo(repo_id: str, repo_type: str = "model") -> None:
    """Validate that *repo_id* exists on Hugging Face and meets its type's rule.

    - repo_type="model": must exist and be GATED (access-requests enabled).
    - repo_type="dataset": must exist and be PUBLIC (readable anonymously).

    Raises ``django.core.exceptions.ValidationError`` with a single clean,
    user-facing message on failure. Returns ``None`` on success.
    """
    if not _HF_AVAILABLE:
        log.warning("huggingface_hub not installed — skipping HF validation for %s", repo_id)
        return

    if repo_type == "dataset":
        not_found_hint = "make sure it is public"
    else:
        not_found_hint = "make sure it is gated"

    api = HfApi()
    try:
        info = api.repo_info(repo_id, repo_type=repo_type, expand=["gated"], token=False)
    except RepositoryNotFoundError:
        raise ValidationError(
            f"Repository '{repo_id}' was not found on Hugging Face. "
            f"Check the repo ID and {not_found_hint}."
        )
    except GatedRepoError:
        if repo_type == "dataset":
            raise ValidationError(
                f"Repository '{repo_id}' is gated. Your data repo must be set to "
                "public on Hugging Face so it can be read anonymously."
            )
        return  # model: anonymous call blocked → gated, as required
    except HfHubHTTPError as exc:
        response = getattr(exc, "response", None)
        log.warning(
            "HF API error validating %s repo %s: status=%s body=%s error=%s",
            repo_type, repo_id,
            getattr(response, "status_code", "?"),
            getattr(response, "text", "?"),
            exc,
        )
        raise ValidationError(
            "Could not reach Hugging Face to verify the repository. Please try again in a moment."
        )

    # Anonymous call succeeded (repo is publicly readable) — enforce per-type rule.
    if repo_type == "model" and not getattr(info, "gated", None):
        raise ValidationError(
            f"Repository '{repo_id}' is public — please set it to GATED "
            "(enable 'Access Requests' in repo Settings) before connecting it."
        )


def _check_repo_is_gated(repo_id: str):
    """Return an error string if *repo_id* fails either gating or platform-access checks.

    Two checks are performed in order:
      1. The repo must exist and be gated — see ``validate_hf_repo``.
      2. The platform account (ArtificialGladiatorLeague) must have been
         granted access.  We verify by retrying model_info with the platform
         token; a second GatedRepoError means the user hasn't approved us yet.

    Returns None when both checks pass.
    """
    try:
        if not _HF_AVAILABLE:
            log.warning("huggingface_hub not installed — skipping gated-repo check for %s", repo_id)
            return None

        try:
            validate_hf_repo(repo_id, repo_type="model")
        except ValidationError as exc:
            return exc.messages[0]

        api = HfApi()

        # ── Confirm platform account has approved access ───
        _NOT_APPROVED = (
            "Required: Grant Access to Our Platform Account — "
            "your repo must be Gated and you must approve 'ArtificialGladiatorLeague' "
            "in the Access Settings of your Hugging Face repo, "
            "otherwise your submission will be rejected."
        )
        platform_token = settings.HF_PLATFORM_TOKEN or None
        if platform_token:
            try:
                api.model_info(repo_id, token=platform_token)
                # Success — platform account has access
            except GatedRepoError:
                # Explicitly a gated-access denial
                return _NOT_APPROVED
            except HfHubHTTPError as exc:
                # HF sometimes raises a plain 403 HfHubHTTPError instead of
                # the GatedRepoError subclass when a token is present but not
                # approved — treat any 403 as "not approved".
                status = getattr(getattr(exc, "response", None), "status_code", None)
                if status == 403:
                    return _NOT_APPROVED
                log.warning("Platform token access check failed for %s: %s", repo_id, exc)
                # Fail open for other HTTP errors (5xx, timeouts, etc.)
            except RepositoryNotFoundError as exc:
                log.warning("Platform token access check — repo not found for %s: %s", repo_id, exc)
                # Fail open
        else:
            log.warning("HF_PLATFORM_TOKEN not set — skipping platform-access check for %s", repo_id)

        return None

    except Exception as exc:
        log.warning("Unexpected error in _check_repo_is_gated for %s: %s", repo_id, exc)
        return None  # fail open so a transient error doesn't permanently block submission


def _check_data_repo(data_repo_id: str):
    """Return an error string if *data_repo_id* doesn't exist or isn't public. None on success."""
    if not data_repo_id or not _HF_AVAILABLE:
        return None
    try:
        validate_hf_repo(data_repo_id, repo_type="dataset")
        return None
    except ValidationError as exc:
        return exc.messages[0]
    except Exception as exc:
        log.warning("Unexpected error validating data repo %s: %s", data_repo_id, exc)
        return None  # fail open so a transient error doesn't permanently block submission


GAME_TYPES = [
    {"type": "chess", "label": "Chess"},
    {"type": "breakthrough", "label": "Breakthrough"},
    {"type": "israelis", "label": "Israelis"},
    {"type": "israelis_holdem", "label": "Israelis Hold'em"},
]


def _schedule_model_preload(user_id):
    """Fetch the user's approved model revisions now; Celery first, direct call as fallback."""
    try:
        from apps.users.tasks import preload_user_models_task
        preload_user_models_task.delay(user_id)
        return
    except Exception:
        log.warning("Could not enqueue model preload for user=%s; running it directly", user_id, exc_info=True)
    try:
        from apps.games.model_preloader import preload_user_models
        preload_user_models(user_id)
    except Exception:
        log.exception("Model preload failed for user=%s", user_id)


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
#  Login / Logout
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
class UserLoginView(LoginView):
    template_name = "users/login.html"
    authentication_form = StyledLoginForm
    redirect_authenticated_user = True

    def form_valid(self, form):
        # Attempt to preload models before finalizing login, but do not block.
        user = getattr(form, "get_user", lambda: None)()
        try:
            if user and getattr(user, "pk", None) is not None:
                from apps.games.model_preloader import preload_user_models, ensure_user_folders
                try:
                    preload_user_models(user.pk)
                except Exception as e:
                    # Log a warning and ensure minimal folders exist so login proceeds.
                    log.warning("Preload failed for user %s: %s", getattr(user, "pk", None), e)
                    try:
                        ensure_user_folders(user.pk)
                    except Exception:
                        log.exception("ensure_user_folders failed for user %s", getattr(user, "pk", None))
        except Exception:
            log.exception("Model preload import failed during login for user %s", getattr(user, "pk", None))

        # Proceed with regular login now that models are preloaded
        response = super().form_valid(form)

        # Best-effort: create a per-session live models directory for this user.
        try:
            user = getattr(self.request, "user", None)
            if user and getattr(user, "pk", None) is not None:
                live_root = getattr(settings, "LIVE_MODELS_ROOT", None)
                if live_root:
                    live_dir = Path(live_root) / f"user_{user.pk}"
                    live_dir.mkdir(parents=True, exist_ok=True)
                    try:
                        (live_dir / ".placeholder").write_text("Live models dir\n")
                    except Exception:
                        # Non-fatal; directory existence is the important part
                        pass
        except Exception:
            log.exception("Failed to create live models directory for user on login")

        return response


class UserLogoutView(LogoutView):
    next_page = "/"

    def dispatch(self, request, *args, **kwargs):
        # Best-effort: remove the per-session live models directory for this user.
        try:
            user = getattr(request, "user", None)
            if user and getattr(user, "pk", None) is not None:
                live_root = getattr(settings, "LIVE_MODELS_ROOT", None)
                if live_root:
                    live_dir = Path(live_root) / f"user_{user.pk}"
                    if live_dir.exists():
                        shutil.rmtree(live_dir, ignore_errors=True)
        except Exception:
            log.exception("Failed to remove live models directory for user on logout")

        # Logout cleanup is also scheduled by the user_logged_out signal in
        # apps.users.signals which captures the user id and schedules
        # `cleanup_on_logout` asynchronously.
        # As a best-effort additional cleanup, remove preloaded models now.
        try:
            if user and getattr(user, "pk", None) is not None and not is_guest(user):
                from apps.games.model_preloader import clear_user_models
                try:
                    clear_user_models(user.pk)
                except Exception:
                    log.exception("Best-effort clear_user_models failed for user %s", user.pk)
        except Exception:
            log.exception("Could not perform best-effort clear_user_models")
        return super().dispatch(request, *args, **kwargs)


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
    })


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
#  Breakthrough file-status helper
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
def _build_breakthrough_file_status(user, gm):
    """Fetch config_model.json and config_data.json to build file status lists.

    Uses the exact pinned revision from the UserGameModel:
      1. ``approved_full_sha`` (immutable commit)
      2. ``submitted_ref`` (branch/tag chosen at submission)
      3. ``"main"`` as last resort
    """
    import json as _json
    from apps.users.hf_oauth import get_user_hf_token

    if not _HF_AVAILABLE:
        log.warning("huggingface_hub not installed — file status unavailable for user=%s", user.username)
        return {
            "model_files": [],
            "data_files": [],
            "model_error": "huggingface_hub is not installed on this server.",
            "data_error": "",
            "revision_used": "N/A",
        }

    model_files = []
    data_files = []
    model_error = ""
    data_error = ""
    found_any = False

    # For profile display we use ONLY the platform-level read token
    # (HF_PLATFORM_TOKEN) rather than any user's personal token.
    # This ensures we only use a read-only token when rendering
    # profile.html.
    platform_token = settings.HF_PLATFORM_TOKEN or None
    hf_data_repo_id = (gm.hf_data_repo_id or "").strip()

    # Determine the correct revision for this user's model
    revision = gm.approved_full_sha or gm.submitted_ref or "main"

    # Model repo (gated — needs token)
    try:
        api = HfApi()
        # Use only the platform token (read-only) for profile checks.
        tokens_to_try = [platform_token] if platform_token else [None]

        repo_files = None
        token_used = None
        last_exc = None

        for tkn in tokens_to_try:
            try:
                repo_files = api.list_repo_files(
                    repo_id=gm.hf_model_repo_id,
                    revision=revision,
                    token=tkn,
                )
                token_used = tkn
                break
            except RepositoryNotFoundError as exc:
                # Could be not found or lack of access with this token — try next
                last_exc = exc
                continue
            except HfHubHTTPError as exc:
                # Revision not found or permission issue — try next token
                last_exc = exc
                # If it's clearly a revision-not-found, expose that to the caller
                exc_str = str(exc)
                if "404" in exc_str or "RevisionNotFound" in exc_str:
                    raise EntryNotFoundError(
                        f"Revision '{revision}' not found in repo '{gm.hf_model_repo_id}'."
                    )
                continue

        if repo_files is None:
            # Could not access the repo with any token
            model_error = f"Model repo '{gm.hf_model_repo_id}' not found or you lack access."
            # If we have a platform token, try to determine the platform username
            try:
                if platform_token:
                    platform_api = HfApi(token=platform_token)
                    who = platform_api.whoami()
                    plat_name = (who and (who.get("name") or who.get("login"))) or None
                else:
                    plat_name = None
            except Exception:
                plat_name = None

            if plat_name:
                model_error += f" Please add '{plat_name}' to your authorized users on Hugging Face, or link your Hugging Face account to this site."
            else:
                if not platform_token:
                    model_error += (
                        " Server configuration: HF_PLATFORM_TOKEN is not set on this server. "
                        "Set the environment variable HF_PLATFORM_TOKEN to a Hugging Face token for the platform account "
                        "(the account that was granted access) and restart the server."
                    )
                else:
                    model_error += " Please link your Hugging Face account to this site or contact an administrator to grant platform access."

            log.warning("Could not list repo files for %s (user=%s): %s", gm.hf_model_repo_id, user.username, last_exc)
        else:
            if "config_model.json" not in repo_files:
                model_error = (
                    f"config_model.json not found in '{gm.hf_model_repo_id}' "
                    f"at revision '{revision[:12]}…'."
                )
                log.warning(
                    "config_model.json missing from file listing: repo=%s rev=%s files=%s",
                    gm.hf_model_repo_id, revision, repo_files[:20],
                )
            else:
                config_path = hf_hub_download(
                    repo_id=gm.hf_model_repo_id,
                    filename="config_model.json",
                    token=token_used,
                    revision=revision,
                )
                with open(config_path, "r") as fh:
                    config = _json.load(fh)
                expected = config.get("files", [])
                # Mark each expected file as present/absent based on the
                # repo file listing we retrieved above.
                present_map = [{"name": f, "present": (f in (repo_files or []))} for f in expected]
                missing = [m["name"] for m in present_map if not m["present"]]
                if missing:
                    # Show a clear textual error to the user when any
                    # listed file is missing (template will display
                    # model_error when model_files is empty).
                    model_error = (
                        "The model repo is missing files listed in config_model.json: "
                        + ", ".join(missing)
                        + "."
                    )
                    model_files = []
                else:
                    model_files = present_map
                found_any = True

    except GatedRepoError:
        # Platform token exists but was not granted access to this gated repo.
        try:
            if platform_token:
                _who = HfApi(token=platform_token).whoami() or {}
                plat_name = _who.get("name") or _who.get("login")
            else:
                plat_name = None
        except Exception:
            plat_name = None
        account_hint = f" Please add '{plat_name}' to the list of approved users on your Hugging Face repo." if plat_name else " Please grant access to the platform account on your Hugging Face repo."
        model_error = f"Access denied (403) for repo '{gm.hf_model_repo_id}'.{account_hint}"
        log.warning("GatedRepoError for %s (user=%s) — platform token present but not approved", gm.hf_model_repo_id, user.username)
    except RepositoryNotFoundError:
        model_error = f"Model repo '{gm.hf_model_repo_id}' not found or you lack access."
        log.warning("Repo not found: %s (user=%s)", gm.hf_model_repo_id, user.username, exc_info=True)
    except EntryNotFoundError as e:
        # File or revision not found
        model_error = str(e) or f"config_model.json not found at revision '{revision[:12]}…'."
        log.warning("Entry not found: repo=%s rev=%s user=%s", gm.hf_model_repo_id, revision, user.username, exc_info=True)
    except LocalEntryNotFoundError as e:
        # Hugging Face could not be reached and the file isn't in the local cache.
        # This commonly happens when the server has no outbound network access
        # or when a proxy/firewall blocks requests to huggingface.co.
        model_error = (
            "Could not reach Hugging Face to download model files and they are not present in the local cache. "
            "Please check the server's network/proxy settings and ensure it can reach https://huggingface.co, "
            "or pre-download the files on this machine using `hf_hub_download` and retry."
        )
        log.exception("LocalEntryNotFoundError when fetching model files: repo=%s user=%s", gm.hf_model_repo_id, user.username)
    except HfHubHTTPError as e:
        model_error = f"HuggingFace API error reading model repo (HTTP {getattr(e, 'response', None) and e.response.status_code})."
        log.exception("HfHub HTTP error: repo=%s rev=%s user=%s", gm.hf_model_repo_id, revision, user.username)
    except _json.JSONDecodeError:
        model_error = "config_model.json exists but contains invalid JSON."
        log.warning("Invalid JSON in config_model.json: repo=%s rev=%s", gm.hf_model_repo_id, revision)
    except Exception:
        model_error = "Unexpected error reading config_model.json from model repo."
        log.exception("Unexpected error loading config_model.json: repo=%s rev=%s user=%s", gm.hf_model_repo_id, revision, user.username)

    # The data repo is optional: with none saved there is nothing to check (no default repo is guessed).
    if not hf_data_repo_id:
        if not found_any and not model_error:
            return None
        return {"model_files": model_files, "data_files": [], "model_error": model_error,
                "data_error": "", "revision_used": revision}

    # Data repo (public — no token needed, always uses main)
    try:
        # Download the data config and then verify each listed file exists
        # in the public dataset repo.
        config_path = hf_hub_download(
            repo_id=hf_data_repo_id,
            filename="config_data.json",
            repo_type="dataset",
            token=None,
        )
        with open(config_path, "r") as fh:
            config = _json.load(fh)
        expected = config.get("files", [])
        # List dataset repo files (public) and check presence
        try:
            data_api = HfApi()
            data_repo_files = data_api.list_repo_files(repo_id=hf_data_repo_id, repo_type="dataset", token=None)
        except Exception:
            data_repo_files = None

        present_map = [{"name": f, "present": (f in (data_repo_files or []))} for f in expected]
        missing = [m["name"] for m in present_map if not m["present"]]
        if missing:
            data_error = (
                "The data repo is missing files listed in config_data.json: "
                + ", ".join(missing)
                + "."
            )
            data_files = []
        else:
            data_files = present_map
        found_any = True
    except RepositoryNotFoundError:
        data_error = f"Data repo '{hf_data_repo_id}' not found."
        log.warning("Data repo not found: %s (user=%s)", hf_data_repo_id, user.username)
    except EntryNotFoundError:
        data_error = f"config_data.json not found in data repo '{hf_data_repo_id}'."
        log.warning("config_data.json missing: repo=%s user=%s", hf_data_repo_id, user.username)
    except LocalEntryNotFoundError:
        data_error = (
            "Could not reach Hugging Face to download data files and they are not present in the local cache. "
            "Please check the server's network/proxy settings and ensure it can reach https://huggingface.co, "
            "or pre-download the files on this machine using `hf_hub_download` and retry."
        )
        log.exception("LocalEntryNotFoundError when fetching data files: repo=%s user=%s", hf_data_repo_id, user.username)
    except HfHubHTTPError:
        data_error = "HuggingFace API error reading data repo."
        log.exception("HfHub HTTP error: data repo=%s user=%s", hf_data_repo_id, user.username)
    except _json.JSONDecodeError:
        data_error = "config_data.json exists but contains invalid JSON."
        log.warning("Invalid JSON in config_data.json: repo=%s", hf_data_repo_id)
    except Exception:
        data_error = "Unexpected error reading config_data.json from data repo."
        log.exception("Unexpected error loading config_data.json: repo=%s user=%s", hf_data_repo_id, user.username)

    if not found_any and not model_error and not data_error:
        return None

    return {
        "model_files": model_files,
        "data_files": data_files,
        "model_error": model_error,
        "data_error": data_error,
        "revision_used": revision,
    }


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
class ProfileView(LoginRequiredMixin, UpdateView):
    model = CustomUser
    form_class = ProfileForm
    template_name = "users/profile.html"
    success_url = reverse_lazy("users:profile")

    def get_object(self, queryset=None):
        return self.request.user

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        user = self.request.user
        ctx["user_profile"] = user
        ctx["category"] = user.get_category()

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

        # \u2500\u2500 AI Models tab context \u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500\u2500
        game_configs = []
        guest_view = is_guest(user)
        if guest_view:
            from .guest_snapshot import guest_model_state
        for g in GAME_TYPES:
            gm = user.get_game_model(g["type"])
            entry = {
                "type": g["type"],
                "label": g["label"],
                "model": gm,
                "guest_state": guest_model_state(user, gm) if guest_view else None,
                # model_files_status is loaded lazily via AJAX (users:model_file_status_api)
                # to avoid blocking the profile page load with HuggingFace HTTP requests.
                "model_files_status": None,
                "diag_missing_message": get_missing_model_message(user, g["type"]),
                "steps": build_steps(gm, guest=is_guest(user)),
            }
            game_configs.append(entry)
        ctx["game_configs"] = game_configs
        ctx["ai_next_step"] = next_step_line(game_configs, guest=is_guest(user))
        if is_guest(user):
            from .guest_snapshot import ensure_guest_snapshots
            ensure_guest_snapshots(user)

        # ── Tournament readiness per game type ─────────────
        from apps.users.integrity import TOURNAMENT_MIN_RATED_GAMES
        from apps.tournaments.models import TournamentParticipant
        from django.db.models import Q

        tournament_readiness = []
        for g in GAME_TYPES:
            gtype = g["type"]
            gm = user.get_game_model(gtype)

            # Count rated (non-tournament) games for this game type
            rated_count = (
                Game.objects
                .filter(game_type=gtype)
                .filter(Q(white=user) | Q(black=user))
                .exclude(result__in=(Game.Result.NONE, ""))
                .exclude(is_tournament_game=True)
                .exclude(is_guest_game=True)
                .count()
            )
            games_needed_overall = max(0, TOURNAMENT_MIN_RATED_GAMES - rated_count)

            # Repo-change cooldown: games since last revalidation
            games_since_change = gm.rated_games_since_revalidation if gm else 0
            games_needed_after_change = max(0, TOURNAMENT_MIN_RATED_GAMES - games_since_change)

            # Use the explicit per-user flag instead of multi-signal heuristics.
            # repo_changed is only set on the offending user's row, so innocent
            # users (Shahar etc.) are never incorrectly shown the cooldown banner.
            repo_changed = (
                gm is not None
                and gm.repo_changed
                and games_since_change < TOURNAMENT_MIN_RATED_GAMES
            )

            tournament_readiness.append({
                "game_type": gtype,
                "label": g["label"],
                "rated_count": rated_count,
                "games_needed_overall": games_needed_overall,
                "games_since_change": games_since_change,
                "games_needed_after_change": games_needed_after_change,
                "repo_changed": repo_changed,
                "ready": (
                    rated_count >= TOURNAMENT_MIN_RATED_GAMES
                    and (not repo_changed)
                    and gm is not None
                    and gm.is_verified
                    and gm.model_integrity_ok
                ),
                "TOURNAMENT_MIN_RATED_GAMES": TOURNAMENT_MIN_RATED_GAMES,
            })
        ctx["tournament_readiness"] = tournament_readiness

        return ctx

    def post(self, request, *args, **kwargs):
        """Handle both profile-edit and AI-model form submissions."""
        if is_guest(request.user) and not request.POST.get("ai_model_form"):
            return guest_blocked_response(request)
        if request.POST.get("ai_model_form"):
            return self._handle_ai_model_post(request)
        return super().post(request, *args, **kwargs)

    def _handle_ai_model_post(self, request):
        import re as _re
        from .ownership_verification import (
            VERIFY_FILENAME,
            generate_verification_code,
        )

        action = request.POST.get("action", "connect")
        game_type = request.POST.get("game_type", "").strip()
        repo_id = normalize_hf_repo_id(request.POST.get("hf_model_repo_id", ""))
        data_repo_id = normalize_hf_repo_id(request.POST.get("hf_data_repo_id", ""))
        save_and_verify = bool(request.POST.get("save_and_verify"))
        profile_url = reverse("users:profile") + "?tab=ai-models"

        if game_type not in [g["type"] for g in GAME_TYPES]:
            messages.error(request, "Invalid game type.")
            return redirect(profile_url)

        if is_guest(request.user):
            # Public repos proven by HF sign-in: no gated check, no AGL_VERIFY.txt.
            from .guest_repos import handle_guest_post
            handle_guest_post(request, game_type, repo_id, data_repo_id, action)
            return redirect(profile_url)

        # ── Verify ownership action ────────────────────────────
        if action == "verify":
            submitted_repo_id = request.POST.get("hf_model_repo_id", "").strip()
            self._run_verify_action(request, game_type, submitted_repo_id)
            return redirect(profile_url)

        # ── Connect / update a repo ────────────────────────────
        connected = False
        if not repo_id:
            messages.error(request, "Please enter a Hugging Face repo ID.")
        elif (_shape_err := _check_repo_id_shape(repo_id)) is not None:
            messages.error(request, _shape_err)
        elif data_repo_id and not _re.match(r'^[A-Za-z0-9._-]+/[A-Za-z0-9._-]+$', data_repo_id):
            messages.error(request, "Invalid data repo ID format (e.g. 'YourName/breakthrough-data' or 'YourName/chess-data').")
        elif (_gated_err := _check_repo_is_gated(repo_id)) is not None:
            messages.error(request, _gated_err)
        elif data_repo_id and (_data_err := _check_data_repo(data_repo_id)) is not None:
            messages.error(request, _data_err)
        else:
            dup = UserGameModel.objects.filter(
                hf_model_repo_id=repo_id,
            ).exclude(user=request.user)
            if dup.exists():
                messages.error(
                    request,
                    "This model repository is already registered by another user.",
                )
            else:
                gm, created = UserGameModel.objects.get_or_create(
                    user=request.user,
                    game_type=game_type,
                    defaults={"hf_model_repo_id": repo_id, "hf_data_repo_id": data_repo_id},
                )
                if not created and (gm.hf_model_repo_id != repo_id or gm.hf_data_repo_id != data_repo_id):
                    gm.hf_model_repo_id = repo_id
                    gm.hf_data_repo_id = data_repo_id
                    gm.is_verified = False
                    gm.verification_code = ""
                    gm.save(update_fields=[
                        "hf_model_repo_id", "hf_data_repo_id",
                        "is_verified", "verification_code",
                    ])

                label = dict((g["type"], g["label"]) for g in GAME_TYPES).get(game_type, game_type)
                if gm.is_verified:
                    # Repo unchanged and already verified — just confirm, no code reset
                    messages.success(request, f"{label} repo saved (already verified).")
                else:
                    # New repo or repo changed — issue a challenge code
                    code = generate_verification_code(gm)
                    data_note = (
                        f" And add '{VERIFY_FILENAME}' to the root of your data repo ({data_repo_id}) with the same code."
                        if data_repo_id else ""
                    )
                    messages.info(
                        request,
                        f"{label} repo saved. To prove ownership, create '{VERIFY_FILENAME}' "
                        f"at the root of {repo_id} containing exactly: {code}.{data_note} "
                        "Then click 'Verify Ownership'.",
                    )
                connected = True

        if connected:
            _schedule_model_preload(request.user.pk)

        if connected and save_and_verify:
            self._run_verify_action(request, game_type, repo_id)

        return redirect(profile_url)

    def _run_verify_action(self, request, game_type, submitted_repo_id):
        """Body of the 'verify' action, shared with 'Save and verify'."""
        from .ownership_verification import check_full_ownership

        gm = request.user.get_game_model(game_type)
        if not gm:
            messages.error(request, "No model registered for this game type yet.")
        elif submitted_repo_id and submitted_repo_id != gm.hf_model_repo_id:
            # Cross-game protection: reject if the submitted repo_id doesn't match
            # the one stored for this game_type. Each game has its own verification
            # code on its own UserGameModel row (unique_together = user + game_type),
            # so a code issued for game A cannot legitimately verify game B.
            messages.error(
                request,
                f"Repository mismatch: the submitted repo '{submitted_repo_id}' does not "
                f"match the registered {game_type} repo '{gm.hf_model_repo_id}'. "
                "Please reconnect the correct repo first.",
            )
        else:
            ok, msg = check_full_ownership(gm)
            if ok:
                messages.success(request, msg)

                # Run the real contract check now instead of waiting for a
                # tournament join, so the user gets pass/fail feedback right away.
                from apps.users.integrity import _get_stored_token, record_original_sha
                from apps.games.model_preloader import ensure_hf_snapshot

                label = dict((g["type"], g["label"]) for g in GAME_TYPES).get(game_type, game_type)
                token = _get_stored_token(request.user)
                if token:
                    # Contract check runs against local files — make sure a
                    # cache snapshot actually exists for a brand-new repo.
                    ensure_hf_snapshot(gm)
                    record_original_sha(gm, token)
                    gm.refresh_from_db()
                    if gm.status == UserGameModel.ContractStatus.ACTIVE:
                        messages.success(
                            request,
                            f"{label} model check passed — your model is "
                            "contract-compliant and active.",
                        )
                    elif gm.status == UserGameModel.ContractStatus.FAILED:
                        messages.error(
                            request,
                            f"{label} model check FAILED: "
                            f"{gm.last_error or 'see logs for details.'}",
                        )
                else:
                    messages.info(
                        request,
                        f"{label} ownership verified, but no Hugging Face token "
                        "is available yet to run the automated model check. It "
                        "will run automatically the first time you join a "
                        "tournament, or during daily revalidation.",
                    )
            else:
                messages.error(request, msg)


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
                "white": (g.white.ai_name or g.white.username) if g.white else None,
                "black": (g.black.ai_name or g.black.username) if g.black else None,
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

    # Remove the user's model folder (user_{id}) before deleting the DB record.
    from apps.users.model_lifecycle import delete_hf_cache_for_user
    delete_hf_cache_for_user(user_id)  # needs the user's repo ids, so run before user.delete()
    user_folder = Path(settings.USER_MODELS_BASE_DIR) / f"user_{user_id}"
    if user_folder.exists():
        try:
            shutil.rmtree(user_folder)
            log.info("GDPR deletion: removed model folder %s", user_folder)
        except Exception:
            log.exception("GDPR deletion: failed to remove model folder %s", user_folder)

    # Permanently delete user — cascades to games, matches, etc.
    user.delete()

    messages.success(request, "Your account and all associated data have been permanently deleted.")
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
    game = match.games.filter(armageddon_of__isnull=True).first()
    if game is None:
        game = match.games.first()
    if game is None:
        return JsonResponse({"moves": [], "fens": []})
    if game.game_type == Game.GameType.ISRAELIS_HOLDEM:
        from apps.games.israelis_holdem_engine import public_events
        return JsonResponse({"moves": public_events(game.move_list), "fens": [], "game_type": game.game_type})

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
        "user_color": "white" if match.player1_id == request.user.pk else "black",
        "date": match.timestamp.strftime("%Y-%m-%d %H:%M") if match.timestamp else "",
        "game_type": "chess",
    })


@login_required
def model_file_status_api(request, game_type):
    """Return model + data repo file status as JSON (lazy-loaded by profile page).

    Called by the AI Models tab via AJAX to avoid blocking the profile page load
    with synchronous outbound HuggingFace HTTP requests.
    """
    if game_type not in [g["type"] for g in GAME_TYPES]:
        return JsonResponse({"error": "Invalid game type."}, status=400)
    gm = request.user.get_game_model(game_type)
    if not gm or not gm.hf_model_repo_id:
        return JsonResponse({"status": "no_model"})
    result = _build_breakthrough_file_status(request.user, gm)
    if result is None:
        return JsonResponse({"status": "no_data"})
    return JsonResponse({"status": "ok", **result})


@login_required
def guest_model_status(request, game_type):
    """Guest Gladiator tab: download/check stage as JSON (read-only; the page polls it)."""
    if not is_guest(request.user):
        return JsonResponse({"error": "Guest accounts only."}, status=403)
    if game_type not in [g["type"] for g in GAME_TYPES]:
        return JsonResponse({"error": "Invalid game type."}, status=400)
    from .guest_snapshot import guest_model_state

    return JsonResponse(guest_model_state(request.user, request.user.get_game_model(game_type)))


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
#  Diagnostics tab (read-only model check, polled by the profile page)
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

DIAGNOSTICS_COOLDOWN_SECONDS = 60
# A queued/running run older than this is treated as dead (worker crashed or was killed).
DIAGNOSTICS_STALE_SECONDS = 600


def _valid_game_type(game_type: str) -> bool:
    return game_type in [g["type"] for g in GAME_TYPES]


def _expire_stale_diagnostic_runs(user, game_type: str) -> None:
    from datetime import timedelta

    cutoff = timezone.now() - timedelta(seconds=DIAGNOSTICS_STALE_SECONDS)
    stale = DiagnosticRun.objects.filter(
        user=user,
        game_type=game_type,
        state__in=(DiagnosticRun.State.QUEUED, DiagnosticRun.State.RUNNING),
        created_at__lt=cutoff,
    )
    for run in stale:
        run.lines = list(run.lines or []) + [{
            "t": timezone.now().strftime("%H:%M:%S"),
            "level": "fail",
            "msg": "Diagnostics did not finish in time. Please try again.",
        }]
        run.state = DiagnosticRun.State.ERROR
        run.finished_at = timezone.now()
        run.save(update_fields=["lines", "state", "finished_at"])


def _diagnostic_payload(run, since: int = 0) -> dict:
    lines = list(run.lines or [])
    return {
        "run_id": run.pk,
        "state": run.state,
        "verdict": run.verdict,
        "lines": lines[since:],
        "next": len(lines),
    }


@login_required
@require_POST
def run_diagnostics_start(request, game_type):
    """Queue a read-only diagnostics run for the current user's model of *game_type*."""
    from datetime import timedelta

    from apps.users.tasks import run_diagnostics_task

    if not _valid_game_type(game_type):
        return JsonResponse({"message": "Invalid game type."}, status=400)

    message = get_missing_model_message(request.user, game_type)
    if message:
        return JsonResponse({"no_model": True, "message": message})

    _expire_stale_diagnostic_runs(request.user, game_type)

    with transaction.atomic():
        # Serialise concurrent starts for the same user.
        CustomUser.objects.select_for_update().get(pk=request.user.pk)
        runs = DiagnosticRun.objects.filter(user=request.user, game_type=game_type)
        if runs.filter(state__in=(DiagnosticRun.State.QUEUED, DiagnosticRun.State.RUNNING)).exists():
            return JsonResponse(
                {"message": "Diagnostics are already running for this game. Please wait for them to finish."},
                status=429,
            )
        cutoff = timezone.now() - timedelta(seconds=DIAGNOSTICS_COOLDOWN_SECONDS)
        if runs.filter(created_at__gt=cutoff).exists():
            return JsonResponse(
                {
                    "message": (
                        f"Please wait {DIAGNOSTICS_COOLDOWN_SECONDS} seconds between diagnostics runs."
                    ),
                    "retry_after": DIAGNOSTICS_COOLDOWN_SECONDS,
                },
                status=429,
            )
        run = DiagnosticRun.objects.create(user=request.user, game_type=game_type)

    try:
        if is_guest(request.user):
            run_diagnostics_task.apply_async(args=[run.pk], queue=settings.GUEST_CELERY_QUEUE)
        else:
            run_diagnostics_task.delay(run.pk)
    except Exception:
        log.exception("Could not enqueue diagnostics run %s", run.pk)
        run.state = DiagnosticRun.State.ERROR
        run.finished_at = timezone.now()
        run.lines = [{
            "t": timezone.now().strftime("%H:%M:%S"),
            "level": "fail",
            "msg": "Diagnostics could not be started. Please try again later.",
        }]
        run.save(update_fields=["state", "finished_at", "lines"])
        return JsonResponse({"message": "Diagnostics could not be started. Please try again later."}, status=503)

    return JsonResponse({"run_id": run.pk})


@login_required
def diagnostics_status(request, run_id):
    """Return the state of one of the current user's runs plus the lines after ?since=N."""
    run = get_object_or_404(DiagnosticRun, pk=run_id, user=request.user)
    try:
        since = max(0, int(request.GET.get("since", 0)))
    except (TypeError, ValueError):
        since = 0
    return JsonResponse(_diagnostic_payload(run, since))


@login_required
def diagnostics_latest(request, game_type):
    """Return the newest run (all lines) for this user and game, or {"run": null}."""
    if not _valid_game_type(game_type):
        return JsonResponse({"message": "Invalid game type."}, status=400)
    _expire_stale_diagnostic_runs(request.user, game_type)
    run = (
        DiagnosticRun.objects.filter(user=request.user, game_type=game_type)
        .order_by("-created_at", "-id")
        .first()
    )
    if run is None:
        return JsonResponse({"run": None})
    return JsonResponse({"run": _diagnostic_payload(run)})


@login_required
def activity_heatmap(request):
    """Return per-day game counts + game details for the last 365 days.

    Used by the profile activity-calendar heatmap (AJAX).
    Returns JSON: {days: [{date, count, games: [...]}], max_count, start_date}
    """
    from collections import defaultdict
    from datetime import timedelta
    import datetime

    user = request.user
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

    if game.game_type == Game.GameType.ISRAELIS_HOLDEM:
        # Hands are hidden: only public events (no deal) and a link to the server-redacted replay.
        from apps.games.israelis_holdem_engine import public_events
        return JsonResponse({
            "moves": public_events(game.move_list),
            "fens": [],
            "result": game.result,
            "white": game.white.username if game.white else "?",
            "black": game.black.username if game.black else "?",
            "user_color": "white" if game.white_id == request.user.pk else "black",
            "date": game.timestamp.strftime("%Y-%m-%d %H:%M") if game.timestamp else "",
            "game_type": game.game_type,
            "replay_url": reverse("games:game_detail", args=[game.pk]),
        })

    if game.game_type == Game.GameType.ISRAELIS:
        # Backgammon board: replayed on the game page, not on the profile's chess board.
        return JsonResponse({
            "moves": list(game.move_list or []),
            "fens": [],
            "result": game.result,
            "white": game.white.username if game.white else "?",
            "black": game.black.username if game.black else "?",
            "user_color": "white" if game.white_id == request.user.pk else "black",
            "date": game.timestamp.strftime("%Y-%m-%d %H:%M") if game.timestamp else "",
            "game_type": game.game_type,
            "replay_url": reverse("games:game_detail", args=[game.pk]),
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
        "user_color": "white" if game.white_id == request.user.pk else "black",
        "date": game.timestamp.strftime("%Y-%m-%d %H:%M") if game.timestamp else "",
        "game_type": game.game_type,
    })
