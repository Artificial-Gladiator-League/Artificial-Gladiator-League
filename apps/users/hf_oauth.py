# ──────────────────────────────────────────────
# apps/users/hf_oauth.py
#
# Hugging Face OAuth 2.0 / OIDC — kept ONLY for the guest sign-in
# (see guest_oauth.py) and for the token helpers other modules import.
#
# Registered accounts no longer sign up or log in with Hugging Face:
# registration and login use a username and password only.
#
# The guest flow
# ──────────────
# 1. guest_oauth.guest_hf_start redirects to HF's authorize endpoint
#    with a PKCE code_verifier + state stored in the session
# 2. HF redirects back to ``hf_oauth_callback`` with a code
# 3. We exchange the code for an access token and read /oauth/userinfo
# 4. The profile (never the token) is handed to guest_oauth
# ──────────────────────────────────────────────
from __future__ import annotations

import base64
import hashlib
import logging
import secrets

import requests
from cryptography.fernet import Fernet

from django.conf import settings
from django.contrib import messages
from django.shortcuts import redirect
from django.urls import reverse

from .models import CustomUser

log = logging.getLogger(__name__)


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
#  Token encryption helpers
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
def _get_fernet() -> Fernet:
    """Derive a Fernet key from Django's SECRET_KEY.

    This keeps the OAuth token encrypted at rest. The raw token
    is only decrypted in memory when an API call is needed.
    """
    key_bytes = hashlib.sha256(settings.SECRET_KEY.encode()).digest()
    return Fernet(base64.urlsafe_b64encode(key_bytes))


def encrypt_token(token: str) -> str:
    return _get_fernet().encrypt(token.encode()).decode()


def decrypt_token(encrypted: str) -> str:
    return _get_fernet().decrypt(encrypted.encode()).decode()


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
#  PKCE helpers
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
def _generate_pkce() -> tuple[str, str]:
    """Generate a PKCE code_verifier and code_challenge (S256)."""
    verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
#  Handle the callback from HF (guest sign-in only)
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
def hf_oauth_callback(request):
    """Exchange the authorization code for an access token, then sign in the guest."""
    # ── Validate state ───────────────────────────────────────
    state = request.GET.get("state", "")
    saved_state = request.session.pop("hf_oauth_state", "")
    verifier = request.session.pop("hf_oauth_verifier", "")
    guest_state = request.session.pop("hf_oauth_guest_state", "")

    if not state or not secrets.compare_digest(state, saved_state):
        messages.error(request, "OAuth state mismatch. Please try again.")
        return redirect("users:login")

    # The guest sign-in is bound to the exact state value issued by guest_hf_start.
    is_guest_flow = bool(guest_state) and secrets.compare_digest(state, guest_state)
    if not is_guest_flow:
        messages.error(request, "Hugging Face sign-in is only for guests now. To use your account, log in with your username and password.")
        return redirect("users:login")

    code = request.GET.get("code", "")
    error = request.GET.get("error", "")
    if error or not code:
        messages.error(request, f"Hugging Face denied the request: {error or 'no code returned'}")
        return redirect("users:login")

    # ── Exchange code for token ──────────────────────────────
    callback_url = request.build_absolute_uri(reverse("users:hf_oauth_callback"))
    token_resp = requests.post(
        settings.HF_OAUTH_TOKEN_URL,
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": callback_url,
            "client_id": settings.HF_OAUTH_CLIENT_ID,
            "client_secret": settings.HF_OAUTH_CLIENT_SECRET,
            "code_verifier": verifier,
        },
        timeout=15,
    )
    if token_resp.status_code != 200:
        log.warning("HF token exchange failed: %s %s", token_resp.status_code, token_resp.text)
        messages.error(request, "Could not complete Hugging Face sign-in. Please try again.")
        return redirect("users:login")

    token_data = token_resp.json()
    access_token = token_data.get("access_token", "")
    if not access_token:
        messages.error(request, "No access token received from Hugging Face.")
        return redirect("users:login")

    # ── Fetch userinfo ───────────────────────────────────────
    userinfo_resp = requests.get(
        settings.HF_OAUTH_USERINFO_URL,
        headers={"Authorization": f"Bearer {access_token}"},
        timeout=10,
    )
    if userinfo_resp.status_code != 200:
        log.warning("HF userinfo failed: %s", userinfo_resp.status_code)
        messages.error(request, "Could not retrieve your Hugging Face profile.")
        return redirect("users:login")

    userinfo = userinfo_resp.json()
    hf_username = userinfo.get("preferred_username") or userinfo.get("name", "")
    if not hf_username:
        messages.error(request, "Could not determine your Hugging Face username.")
        return redirect("users:login")

    log.info("HF OAuth: userinfo for %s retrieved successfully", hf_username)

    # Hand over the profile only: the access token is never stored or logged.
    from apps.users.guest_oauth import complete_guest_sign_in
    return complete_guest_sign_in(request, userinfo)


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
#  Helper: get a user's decrypted HF token
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
def get_user_hf_token(user: CustomUser) -> str | None:
    """Return the decrypted HF OAuth token, or None if not linked."""
    if not user.hf_oauth_token_encrypted:
        return None
    try:
        return decrypt_token(user.hf_oauth_token_encrypted)
    except Exception:
        log.warning("Could not decrypt HF token for %s", user.username)
        return None
