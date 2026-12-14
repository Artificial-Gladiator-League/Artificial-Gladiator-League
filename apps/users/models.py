import logging
import os
import posixpath
import uuid
from pathlib import Path

from django.conf import settings
from django.contrib.auth.models import AbstractUser
from django.core.exceptions import ValidationError
from django.core.files.storage import FileSystemStorage
from django.db import models

from apps.users.gladiator import NAME_LOCKED_MESSAGE


def validate_hf_repo_id(value):
    """Legacy stub: old migrations (0002, 0010, 0012, 0018) still import this name."""


# ── Legacy stubs kept so existing migrations can still reference them ──
def ai_upload_path(instance, filename):
    return f"ai_bots/{instance.id}/{filename}"


def validate_ai_file_extension(value):
    pass


# ── Legacy stub kept so the 0001_initial migration can still reference it ──
def validate_min_age(value):
    pass


COUNTRY_LOCKED_MESSAGE = (
    "The country of residence cannot be changed once it is saved. "
    "To correct it, contact support."
)


class CustomUser(AbstractUser):
    """Extended user model with AI bot info, ELO, and aggregated stats.

    Email is inherited from AbstractUser (optional, blank=True).
    """

    # ── Pending email change ─────────────────────
    pending_email = models.EmailField(
        blank=True,
        null=True,
        help_text="Unconfirmed new email awaiting confirmation from the user.",
    )

    # ── Gladiator character sheet ───────────────
    class FightingStyle(models.TextChoices):
        UNHINGED_RAGE = "Unhinged Rage", "Unhinged Rage"
        SILENT_ASSASSIN = "Silent Assassin", "Silent Assassin"
        RAGE_PHILOSOPHER = "The Rage Philosopher", "The Rage Philosopher"
        CHAOTIC_GENIUS = "Chaotic Genius", "Chaotic Genius"

    MOODS = ("😈", "🔥", "🧠", "😎", "💀", "🤡")

    origin_story = models.TextField(max_length=1000, blank=True, default="")
    fighting_style = models.CharField(
        max_length=40,
        choices=FightingStyle.choices,
        default=FightingStyle.UNHINGED_RAGE,
    )
    current_mood = models.CharField(max_length=8, default="😈")

    # ── AI Bot ──────────────────────────────────
    # The gladiator name. Real accounts choose it once, at registration, and it never changes (see
    # apps/users/gladiator.py). A guest account has no gladiator name, so for a guest this is only a label.
    ai_name = models.CharField(
        max_length=120,
        blank=True,
        null=True,
        unique=True,
        help_text="The permanent gladiator name. Real accounts choose it once and cannot change it.",
    )
    gladiator_name_key = models.CharField(
        max_length=255,
        blank=True,
        null=True,
        unique=True,
        editable=False,
        help_text="Case-folded form of the gladiator name. Carries the case-insensitive unique index.",
    )

    class AiProvider(models.TextChoices):
        """Which AI the user uses. Only used to show the right 'how to get your skill file' help."""
        CLAUDE = "claude", "Claude"
        CHATGPT = "chatgpt", "ChatGPT"
        PERPLEXITY = "perplexity", "Perplexity"

    ai_provider = models.CharField(
        max_length=20,
        choices=AiProvider.choices,
        blank=True,
        default="",
        help_text="The AI the user works with. Chooses which help text is shown; it changes no validation.",
    )
    # ── Rating & Stats (aggregated) ─────────────
    elo = models.IntegerField(default=1200)
    # Per-game ELO ratings — tracked independently so Chess and Breakthrough
    # ratings do not interfere with each other.
    elo_chess = models.IntegerField(
        default=1200,
        db_default=1200,
        help_text="ELO rating for Chess games only.",
    )
    elo_breakthrough = models.IntegerField(
        default=1200,
        db_default=1200,
        help_text="ELO rating for Breakthrough games only.",
    )
    elo_israelis = models.IntegerField(
        default=1200,
        db_default=1200,
        help_text="ELO rating for Israelis games only.",
    )
    elo_israelis_holdem = models.IntegerField(
        default=1200,
        db_default=1200,
        help_text="ELO rating for Israelis Hold'em games only.",
    )
    wins = models.IntegerField(default=0)
    losses = models.IntegerField(default=0)
    draws = models.IntegerField(default=0)
    total_games = models.IntegerField(default=0)
    current_streak = models.IntegerField(
        default=0,
        help_text="Positive = win streak, negative = loss streak.",
    )

    # ── PayPal payout email ──────────────────────
    paypal_email = models.EmailField(
        max_length=254,
        blank=True,
        default="",
        help_text=(
            "PayPal email address for cash-tournament prize payouts. "
            "Set by the user in their profile. Never used as a login credential."
        ),
    )

    # ── Guest mode ─────────────────────────────────────────────
    # A guest is a real row that was created by "Play now" (see apps/users/instant.py).
    is_guest = models.BooleanField(default=False, db_index=True)
    guest_created_at = models.DateTimeField(null=True, blank=True)
    guest_last_seen = models.DateTimeField(null=True, blank=True)
    guest_expires_at = models.DateTimeField(null=True, blank=True, db_index=True)
    # ── Instant guest (no sign-up; Israelis games only) ──
    # Always combined with is_guest=True. Never has an e-mail.
    is_instant_guest = models.BooleanField(default=False)
    # Set when a guest logs out (cleared on the next login): their Israelis games are deleted
    # once every guest who played them has logged out.
    guest_logged_out_at = models.DateTimeField(null=True, blank=True)

    # ── Country of residence (convenience layer) ─────────────
    # Set once (registration, or once from profile settings for older accounts) and
    # then locked. It never replaces the IP geo gate, the per-tournament residency
    # declaration or winner verification; it only powers an early filter and the
    # profile flag. Changed only by staff, with a reason (see change_country_by_staff).
    country = models.CharField(
        max_length=2,
        blank=True,
        default="",
        help_text="ISO 3166-1 alpha-2 country of residence. Blank = not set yet.",
    )
    country_set_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text="When the country was saved (and locked).",
    )
    country_locked = models.BooleanField(
        default=False,
        help_text="True once the country has been saved; users cannot change it afterwards.",
    )
    show_flag = models.BooleanField(
        default=True,
        help_text="Show the country flag next to the username on the user's profile page.",
    )

    COUNTRY_FIELDS = ("country", "country_set_at", "country_locked")
    NAME_FIELDS = ("ai_name", "gladiator_name_key")

    class Meta:
        ordering = ["-elo"]
        db_table = "users_user"

    def __str__(self):
        return f"{self.username} (ELO {self.elo})"

    # ── Gladiator name ─────────────────────────────────────
    @property
    def gladiator_name(self) -> str:
        """The permanent gladiator name of a real account; "" for a guest or an account that has none yet."""
        return "" if self.is_guest else (self.ai_name or "")

    @property
    def has_gladiator_name(self) -> bool:
        return bool(self.gladiator_name)

    def _stored_ai_name(self) -> str:
        """The name as it is in the database (remembered when the row was loaded or saved)."""
        if not hasattr(self, "_ai_name_snapshot"):
            self._ai_name_snapshot = (
                type(self).objects.filter(pk=self.pk).values_list("ai_name", flat=True).first() or ""
            )
        return self._ai_name_snapshot

    # ── Country and name locks ─────────────────────────────
    @classmethod
    def from_db(cls, db, field_names, values):
        instance = super().from_db(db, field_names, values)
        if "country" in field_names:
            instance._country_snapshot = instance.country
        if "ai_name" in field_names:
            instance._ai_name_snapshot = instance.ai_name or ""
        return instance

    def save(self, *args, **kwargs):
        """Plain saves can never write the country fields or (for a real account) the gladiator name.

        * An explicit ``update_fields`` naming a country or name field raises.
        * A full save whose in-memory country or name differs from what was loaded raises.
        * Otherwise those fields are left out of the UPDATE, so a stale copy of the user can never
          overwrite a value saved in the meantime.
        Legitimate writers use ``claim_country``, ``change_country_by_staff``, ``gladiator.claim_name`` and
        ``gladiator.rename_gladiator`` (queryset updates), which do not go through this method.
        """
        name_locked = not self.is_guest
        if not self._state.adding and self.pk:
            fields = kwargs.get("update_fields")
            if fields is not None:
                if any(f in self.COUNTRY_FIELDS for f in fields):
                    raise ValidationError(COUNTRY_LOCKED_MESSAGE)
                if name_locked and any(f in self.NAME_FIELDS for f in fields):
                    raise ValidationError(NAME_LOCKED_MESSAGE)
            else:
                loaded = getattr(self, "_country_snapshot", None)
                if loaded is not None and loaded != self.country:
                    raise ValidationError(COUNTRY_LOCKED_MESSAGE)
                if name_locked and self._stored_ai_name() != (self.ai_name or ""):
                    raise ValidationError(NAME_LOCKED_MESSAGE)
                excluded = self.COUNTRY_FIELDS + (self.NAME_FIELDS if name_locked else ())
                deferred = self.get_deferred_fields()
                kwargs["update_fields"] = [
                    f.name for f in self._meta.concrete_fields
                    if not f.primary_key and f.name not in excluded
                    and f.attname not in deferred
                ]
        elif name_locked and self.ai_name and not self.gladiator_name_key:
            from apps.users.gladiator import name_key
            self.gladiator_name_key = name_key(self.ai_name) or None
        super().save(*args, **kwargs)
        if not kwargs.get("update_fields") or "ai_name" in kwargs["update_fields"]:
            self._ai_name_snapshot = self.ai_name or ""

    def claim_country(self, code: str) -> bool:
        """Set the country exactly once and lock it. True if this call set it.

        The conditional UPDATE is atomic, so two concurrent requests cannot both win.
        """
        from django.utils import timezone

        code = (code or "").upper()
        now = timezone.now()
        updated = type(self).objects.filter(pk=self.pk, country="").update(
            country=code, country_set_at=now, country_locked=True,
        )
        if updated:
            self.country, self.country_set_at, self.country_locked = code, now, True
            self._country_snapshot = code
        return bool(updated)

    def change_country_by_staff(self, new_code: str, by, reason: str):
        """The only way to change a saved country: needs a reason and is logged."""
        from django.db import transaction
        from django.utils import timezone

        reason = (reason or "").strip()
        if not reason:
            raise ValidationError("A reason is required to change a locked country.")
        new_code = (new_code or "").upper()
        with transaction.atomic():
            old = type(self).objects.select_for_update().get(pk=self.pk).country
            now = timezone.now()
            type(self).objects.filter(pk=self.pk).update(
                country=new_code, country_set_at=now, country_locked=bool(new_code),
            )
            log = CountryChangeLog.objects.create(
                user=self, changed_by=by, old_country=old, new_country=new_code, reason=reason,
            )
        self.country, self.country_set_at, self.country_locked = new_code, now, bool(new_code)
        self._country_snapshot = new_code
        return log

    # ── Computed properties ─────────────────────
    # game_type -> per-game ELO field. Every rated game type must be listed here.
    ELO_FIELDS = {
        "chess": "elo_chess",
        "breakthrough": "elo_breakthrough",
        "israelis": "elo_israelis",
        "israelis_holdem": "elo_israelis_holdem",
    }

    @classmethod
    def elo_field_for_game(cls, game_type: str) -> str:
        """Return the per-game ELO field name; unknown game types raise ValueError."""
        try:
            return cls.ELO_FIELDS[game_type]
        except KeyError:
            logging.getLogger(__name__).error("No per-game ELO field for game_type=%r", game_type)
            raise ValueError(f"No per-game ELO field for game type {game_type!r}") from None

    def get_elo_for_game(self, game_type: str) -> int:
        """Return the per-game ELO for the given game type."""
        return getattr(self, self.elo_field_for_game(game_type))

    def set_elo_for_game(self, game_type: str, value: int) -> None:
        """Set the per-game ELO field for the given game type (does NOT save)."""
        setattr(self, self.elo_field_for_game(game_type), value)
        # Keep the legacy elo field as the best of all games so category/title
        # calculations and any code still using user.elo stay meaningful.
        self.elo = max(getattr(self, f) for f in self.ELO_FIELDS.values())

    @property
    def country_flag(self) -> str:
        """Stub — country field was removed; returns empty string."""
        return ""

    # ── Friend helpers ─────────────────────────
    @property
    def friends(self):
        """Social features removed — return empty queryset."""
        return CustomUser.objects.none()

    @property
    def pending_sent_requests(self):
        return []

    @property
    def pending_received_requests(self):
        return []

    def is_friend(self, other_user) -> bool:
        return False

    @property
    def win_rate(self) -> float:
        """Win rate as a float between 0.0 and 1.0."""
        if self.total_games == 0:
            return 0.0
        return round(self.wins / self.total_games, 4)

    def get_category(self) -> dict:
        """Return a dict with category label, tier name, icon and CSS class.

        Ranges (FIDE-aligned):
            2700+      → Super Grandmaster (elite)
            2500–2699  → Grandmaster (GM)
            2400–2499  → International Master (IM)
            2300–2399  → FIDE Master (FM)
            2200–2299  → Candidate Master (CM)
            2000–2199  → Expert
            1800–1999  → Class A
            1600–1799  → Class B
            1400–1599  → Class C
            1200–1399  → Class D
            < 1200     → Beginner
        """
        elo = self.elo
        if elo >= 2700:
            return {"category": "super_gm",    "tier": "Super Grandmaster", "icon": "👑", "css": "text-yellow-300"}
        elif elo >= 2500:
            return {"category": "gm",          "tier": "Grandmaster",       "icon": "🏆", "css": "text-purple-400"}
        elif elo >= 2400:
            return {"category": "im",          "tier": "International Master", "icon": "🥇", "css": "text-yellow-400"}
        elif elo >= 2300:
            return {"category": "fm",          "tier": "FIDE Master",       "icon": "🥈", "css": "text-blue-300"}
        elif elo >= 2200:
            return {"category": "cm",          "tier": "Candidate Master",  "icon": "🥈", "css": "text-gray-300"}
        elif elo >= 2000:
            return {"category": "expert",      "tier": "Expert",            "icon": "🥇", "css": "text-orange-400"}
        elif elo >= 1800:
            return {"category": "class_a",     "tier": "Class A",           "icon": "🔴", "css": "text-red-400"}
        elif elo >= 1600:
            return {"category": "class_b",     "tier": "Class B",           "icon": "🟠", "css": "text-orange-300"}
        elif elo >= 1400:
            return {"category": "class_c",     "tier": "Class C",           "icon": "🟡", "css": "text-yellow-500"}
        elif elo >= 1200:
            return {"category": "class_d",     "tier": "Class D",           "icon": "🟢", "css": "text-green-400"}
        else:
            return {"category": "beginner",    "tier": "Beginner",          "icon": "🥉", "css": "text-amber-600"}

    def get_fide_title(self) -> dict:
        """Return FIDE-style title abbreviation based on ELO rating.

        Ranges (standard FIDE thresholds):
            2700+      → SGM (Super Grandmaster)
            2500–2699  → GM  (Grandmaster)
            2400–2499  → IM  (International Master)
            2300–2399  → FM  (FIDE Master)
            2200–2299  → CM  (Candidate Master)
            < 2200     → (none)
        """
        if self.elo >= 2700:
            return {"abbr": "SGM", "title": "Super Grandmaster", "css": "text-yellow-300"}
        elif self.elo >= 2500:
            return {"abbr": "GM",  "title": "Grandmaster",       "css": "text-purple-400"}
        elif self.elo >= 2400:
            return {"abbr": "IM",  "title": "International Master", "css": "text-yellow-400"}
        elif self.elo >= 2300:
            return {"abbr": "FM",  "title": "FIDE Master",       "css": "text-blue-300"}
        elif self.elo >= 2200:
            return {"abbr": "CM",  "title": "Candidate Master",  "css": "text-gray-300"}
        else:
            return {"abbr": "", "title": "", "css": ""}


class CountryChangeLog(models.Model):
    """Audit trail of staff changes to a user's locked country."""

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="country_changes",
    )
    changed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="+",
    )
    changed_at = models.DateTimeField(auto_now_add=True)
    old_country = models.CharField(max_length=2, blank=True)
    new_country = models.CharField(max_length=2, blank=True)
    reason = models.TextField()

    class Meta:
        ordering = ["-changed_at"]

    def __str__(self):
        return f"{self.user_id}: {self.old_country or '-'} -> {self.new_country or '-'} ({self.changed_at:%Y-%m-%d})"


class GladiatorNameChange(models.Model):
    """Audit trail of the only way a gladiator name ever changes: the ``rename_gladiator`` management command."""

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="gladiator_name_changes",
    )
    changed_by_label = models.CharField(
        max_length=150, blank=True, help_text="Who ran the command (the operating system user).",
    )
    changed_at = models.DateTimeField(auto_now_add=True)
    old_name = models.CharField(max_length=120, blank=True)
    new_name = models.CharField(max_length=120)
    reason = models.TextField()

    class Meta:
        ordering = ["-changed_at"]

    def __str__(self):
        return f"{self.user_id}: {self.old_name or '-'} -> {self.new_name} ({self.changed_at:%Y-%m-%d})"


# ── Legacy stubs kept so migration 0049 (which created the removed UserSkillFile table) can still be imported ──
def skill_file_storage():
    return FileSystemStorage()


def skill_file_upload_path(instance, filename):
    return f"{instance.user_id}/{uuid.uuid4().hex}{posixpath.splitext(filename)[1].lower()}"


class GDPRRequest(models.Model):
    """User request for data access (export) or account deletion (GDPR Art. 15 / 17)."""

    class RequestType(models.TextChoices):
        ACCESS = "access", "Data Access (Export)"
        DELETION = "deletion", "Account Deletion"

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        PROCESSING = "processing", "Processing"
        COMPLETED = "completed", "Completed"
        DENIED = "denied", "Denied"

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="gdpr_requests",
    )
    request_type = models.CharField(
        max_length=10,
        choices=RequestType.choices,
    )
    status = models.CharField(
        max_length=12,
        choices=Status.choices,
        default=Status.PENDING,
    )
    reason = models.TextField(
        blank=True,
        help_text="Optional reason or notes.",
    )
    admin_notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    resolved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "GDPR Request"
        verbose_name_plural = "GDPR Requests"

    def __str__(self):
        return f"{self.get_request_type_display()} — {self.user.username} ({self.status})"
