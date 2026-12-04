"""Instant guests: sign-up-free accounts for Israelis / Israelis Hold'em .

An instant guest is a user with is_guest=True AND is_instant_guest=True. It has no e-mail,
no repos, no model folders and an unusable password; the existing guest purge removes it.
"""
from __future__ import annotations

import logging
import secrets
from datetime import timedelta

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model, login
from django.db import IntegrityError, transaction
from django.http import JsonResponse
from django.shortcuts import redirect
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_POST

from apps.users.guests import _wants_json, client_ip, rate_allowed

log = logging.getLogger(__name__)

_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"
INSTANT_REFUSED_MESSAGE = "You are already signed in."
INSTANT_RATE_MESSAGE = "Too many guest sessions from this network. Please try again later."
INSTANT_BUSY_MESSAGE = "Instant play is busy right now. Please try again in a few minutes."


def is_instant_guest(user) -> bool:
    return bool(
        getattr(user, "is_authenticated", False)
        and getattr(user, "is_guest", False)
        and getattr(user, "is_instant_guest", False)
    )


def _create_instant_guest():
    User = get_user_model()
    now = timezone.now()
    for _ in range(5):
        username = "guest_" + "".join(secrets.choice(_ALPHABET) for _ in range(10))
        user = User(
            username=username, email="", is_active=True, is_guest=True, is_instant_guest=True,
            guest_created_at=now, guest_last_seen=now,
            guest_expires_at=now + timedelta(days=settings.GUEST_TTL_DAYS),
        )
        user.set_unusable_password()
        try:
            with transaction.atomic():
                user.save()
        except IntegrityError:
            continue  # username collision: draw another
        return user
    raise RuntimeError("Could not allocate an instant guest username")


def _respond(request, user, created: bool):
    dest = request.POST.get("next", "")
    if not dest or not url_has_allowed_host_and_scheme(
        dest, allowed_hosts={request.get_host()}, require_https=request.is_secure(),
    ):
        dest = reverse("games:lobby")
    if _wants_json(request):
        return JsonResponse({"ok": True, "created": created, "serial": user.pk, "redirect": dest})
    return redirect(dest)


@require_POST
def instant_start(request):
    """CSRF-protected. Creates an instant guest and logs it in; reuses the session's own guest.

    A logged-in registered user or Hugging Face guest is never replaced.
    """
    user = request.user
    if user.is_authenticated:
        if not is_instant_guest(user):
            if _wants_json(request):
                return JsonResponse({"error": INSTANT_REFUSED_MESSAGE}, status=403)
            messages.info(request, INSTANT_REFUSED_MESSAGE)
            return redirect("games:lobby")
        return _respond(request, user, created=False)

    if not rate_allowed("instant-ip", client_ip(request), settings.INSTANT_RATE_CREATE_PER_IP):
        if _wants_json(request):
            return JsonResponse({"error": INSTANT_RATE_MESSAGE}, status=429)
        messages.error(request, INSTANT_RATE_MESSAGE)
        return redirect("games:lobby")

    if get_user_model().objects.filter(is_instant_guest=True).count() >= settings.INSTANT_MAX_ACTIVE:
        if _wants_json(request):
            return JsonResponse({"error": INSTANT_BUSY_MESSAGE, "busy": True}, status=503)
        messages.error(request, INSTANT_BUSY_MESSAGE)
        return redirect("games:lobby")

    user = _create_instant_guest()
    login(request, user)
    log.info("Instant guest created: user=%s", user.pk)
    return _respond(request, user, created=True)
