from django.conf import settings
from django.db import models


class FighterQuerySet(models.QuerySet):
    def delete(self):
        raise ValueError("Fighters are deleted softly (is_deleted). Only erasing the owner's account removes them.")


class SkillFighter(models.Model):
    """A saved fighter. The skills themselves live in its versions, which are never changed.

    Deleting is soft: the row stays (with ``is_deleted``) so versions and old matches stay intact.
    ``delete()`` and the queryset ``delete()`` raise, because a hard delete would take the versions with it.
    The one allowed hard delete is the database cascade when the owner's account is erased (``user.delete()``),
    which removes all of that user's fighters, including soft-deleted ones, and their versions.
    The record here is separate from the existing ratings.
    """

    objects = FighterQuerySet.as_manager()

    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="skill_fighters")
    game = models.CharField(max_length=20)
    name = models.CharField(max_length=40, help_text="Copy of the newest version's name.")
    is_published = models.BooleanField(default=False)
    accepts_challenges = models.BooleanField(default=False)
    share_skills = models.BooleanField(default=False)
    publish_blocked = models.BooleanField(
        default=False, help_text="Set when staff unpublish this fighter: its owner cannot publish it again.")
    wins = models.PositiveIntegerField(default=0)
    losses = models.PositiveIntegerField(default=0)
    draws = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    is_deleted = models.BooleanField(default=False)

    class Source(models.TextChoices):
        BUILT = "built", "Built fighter"
        FILE = "file", "Skill file"

    source = models.CharField(max_length=5, choices=Source.choices, default=Source.BUILT)
    # One active fighter per user, game and source. The key is set only while the fighter holds the slot;
    # a replaced, retired or deleted fighter has NULL, so it stays in history without blocking the slot.
    # (A plain unique column works on MySQL, which ignores conditional unique indexes.)
    slot_key = models.CharField(max_length=64, null=True, blank=True, unique=True, editable=False)

    class Meta:
        ordering = ["-updated_at"]
        indexes = [models.Index(fields=["owner", "game", "is_deleted"], name="skills_fighter_owner_game")]

    def __str__(self):
        return f"{self.name} ({self.game})"

    def delete(self, *args, **kwargs):
        raise ValueError("Fighters are deleted softly (is_deleted). Only erasing the owner's account removes them.")

    @staticmethod
    def make_slot_key(owner_id: int, game: str, source: str) -> str:
        return f"{owner_id}:{game}:{source}"

    @property
    def in_slot(self) -> bool:
        return self.slot_key is not None
    @property
    def games_counted(self) -> int:
        return self.wins + self.losses + self.draws


class VersionQuerySet(models.QuerySet):
    """Versions are permanent: no bulk delete, and the skills and the number never change."""

    LOCKED_FIELDS = ("loadout", "number")

    def delete(self):
        raise ValueError("Fighter versions are permanent and cannot be deleted.")

    def update(self, **kwargs):
        locked = [name for name in self.LOCKED_FIELDS if name in kwargs]
        if locked:
            raise ValueError(f"A saved fighter version cannot be changed ({', '.join(locked)}). "
                             "Save a new version instead.")
        return super().update(**kwargs)


class SkillFighterVersion(models.Model):
    """One saved version of a fighter. Never edited and never deleted by a user.

    ``delete()`` and the queryset ``delete()`` raise. The only way a version goes away is the database cascade
    when the owner's whole account is erased (GDPR); deleting a fighter is soft and keeps every version.
    """

    fighter = models.ForeignKey(SkillFighter, on_delete=models.CASCADE, related_name="versions")
    number = models.PositiveIntegerField()
    created_at = models.DateTimeField(auto_now_add=True)
    loadout = models.JSONField(help_text="The normalized fighter.")
    sha256 = models.CharField(max_length=64, help_text="SHA-256 of the normalized loadout, set by the server.")

    objects = VersionQuerySet.as_manager()

    class Meta:
        ordering = ["fighter_id", "number"]
        constraints = [
            models.UniqueConstraint(fields=["fighter", "number"], name="skills_version_unique_number"),
        ]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValueError("A saved fighter version cannot be changed. Save a new version instead.")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValueError("A fighter version is permanent and cannot be deleted.")

    def __str__(self):
        return f"{self.fighter.name} v{self.number}"


class SkillMatch(models.Model):
    """One match between two skill fighters (or a fighter and the sparring bot).

    Skill matches never create a ``games.Game`` row, so they cannot touch ratings, the lobby or
    tournaments. Each side's fighter is stored as a snapshot (name, loadout, SHA-256), so a replay
    never depends on a fighter that has since been edited or deleted.
    """

    class Status(models.TextChoices):
        QUEUED = "queued", "Waiting"
        RUNNING = "running", "Fighting"
        FINISHED = "finished", "Finished"
        FAILED = "failed", "Failed"
        TIMED_OUT = "timed_out", "Took too long"

    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name="skill_matches",
    )
    challenged_owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name="skill_challenges_received",
        help_text="Set only for a challenge: the owner of the fighter that was challenged (``owner`` is the challenger).",
    )
    record_applied = models.BooleanField(
        default=False, help_text="The win/loss/draw record was updated for this match. Set once, never unset.")
    record_counted = models.BooleanField(
        default=False, help_text="This match really changed the records. A match past the daily limit for "
                                 "its pair of fighters is handled (record_applied) but not counted.")
    pair_key = models.CharField(
        max_length=40, blank=True, default="", db_index=True,
        help_text="Challenges only: the two fighter ids, smallest first. Limits record updates per pair per day.")
    game = models.CharField(max_length=20)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.QUEUED)
    seed = models.CharField(max_length=40)
    fighters = models.JSONField(
        default=list,
        help_text='[{"name", "kind", "loadout", "sha256", "fighter_id", "version_id", ...}, {...}]: '
                  'fighter 0 moves first.',
    )
    result = models.JSONField(null=True, blank=True)
    moves = models.JSONField(default=list, help_text="Public move strings only.")
    decisions = models.JSONField(default=list, help_text="Which skill fired on each move.")
    private_events = models.JSONField(
        default=list, blank=True,
        help_text="Full event log. Hold'em hidden tiles live here: never send to a browser.",
    )
    error = models.CharField(max_length=300, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["owner", "status"], name="skills_match_owner_status"),
                   models.Index(fields=["challenged_owner", "status"], name="skills_match_chal_status")]

    def __str__(self):
        return f"Skill match #{self.pk} ({self.game}, {self.status})"


class QuickChallenge(models.Model):
    """A Quick Challenge link: one friendly, never-rated match between two browser sessions.

    No accounts, ``SkillFighter`` rows or ``games.Game`` rows are involved. Both players are known only by a
    hash of a random secret kept in their Django session. Every deadline is stored here and judged by the
    server's clock (``apps.skills.quick.settle``); the browser's countdown is only a display.
    """

    class State(models.TextChoices):
        BUILDING = "building", "Creator is building"
        OPEN = "open", "Waiting for a friend"
        ACCEPTED = "accepted", "Friend is building"
        MATCHED = "matched", "Match made"
        EXPIRED = "expired", "Ended without a match"

    token = models.CharField(max_length=64, unique=True)
    game = models.CharField(max_length=20)
    state = models.CharField(max_length=10, choices=State.choices, default=State.BUILDING)
    creator_hash = models.CharField(max_length=64)
    friend_hash = models.CharField(max_length=64, blank=True, default="")
    creator_loadout = models.JSONField(null=True, blank=True)
    friend_loadout = models.JSONField(null=True, blank=True)
    creator_side = models.PositiveSmallIntegerField(
        null=True, blank=True, help_text="0 or 1: the side of the match the creator plays (side 0 moves first).")
    build_deadline = models.DateTimeField(help_text="The creator's time to build.")
    open_deadline = models.DateTimeField(null=True, blank=True, help_text="The friend's time to accept.")
    friend_deadline = models.DateTimeField(null=True, blank=True, help_text="The friend's time to build.")
    match = models.OneToOneField(SkillMatch, null=True, blank=True, on_delete=models.SET_NULL,
                                 related_name="quick_challenge")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        indexes = [models.Index(fields=["state", "created_at"], name="skills_quick_state_created")]

    def __str__(self):
        return f"Quick challenge #{self.pk} ({self.game}, {self.state})"


class SkillQualification(models.Model):
    """One user's counter for one game: how many real games the skills they play with have been through.

    ONE counter per user and game, shared by both of their fighters (built and file). It counts rated games and
    counted skill fights. It follows the content (``skills_key``: the game and the normalized skills, never the
    name) of the version that actually plays: a different content starts it over at 0, the same content (a new
    save with identical skills, a rename, a restore) keeps it. Only the server changes this.

    While a row is the user's live counter, ``counter_key`` holds "owner:game" (unique), so a second counter for
    the same user and game cannot exist. Rows from before the merge (one per fighter and set of skills) are kept
    as history with ``counter_key`` empty.
    """

    owner = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.CASCADE,
                              related_name="skill_counters")
    game = models.CharField(max_length=20, blank=True, default="")
    fighter = models.ForeignKey(SkillFighter, null=True, blank=True, on_delete=models.SET_NULL,
                                related_name="qualifications",
                                help_text="The fighter whose content the count follows now.")
    source = models.CharField(max_length=8, blank=True, default="", help_text="built or file: the slot that content is in.")
    skills_key = models.CharField(max_length=64, help_text="SHA-256 of the game and the normalized skills, without the name.")
    fights = models.PositiveIntegerField(default=0, help_text="Counted games since the last content change or staff reset.")
    counter_key = models.CharField(max_length=64, null=True, blank=True, unique=True, editable=False,
                                   help_text="owner:game while this is the user's live counter, empty for old rows.")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    @staticmethod
    def make_counter_key(owner_id: int, game: str) -> str:
        return f"{owner_id}:{game}"

    def __str__(self):
        return f"{self.owner_id}/{self.game}: {self.fights} counted games"


class SkillQualifiedFight(models.Model):
    """One game counted for one counter: a rated game (``live_game_id``) or a skill fight (``match``).

    Unique per counter and match, and per counter and live game, so a game is never counted twice."""

    class Kind(models.TextChoices):
        SKILL = "skill", "Skill fight"
        RATED = "rated", "Rated game"

    qualification = models.ForeignKey(SkillQualification, on_delete=models.CASCADE, related_name="fight_log")
    kind = models.CharField(max_length=5, choices=Kind.choices, default=Kind.SKILL)
    match = models.ForeignKey(SkillMatch, null=True, blank=True, on_delete=models.SET_NULL,
                              related_name="qualified_fights")
    live_game_id = models.PositiveIntegerField(null=True, blank=True, help_text="The rated game this counted for.")
    opponent_owner_id = models.PositiveIntegerField(
        null=True, blank=True,
        help_text="The opponent's owner, stored here so the check still works if that fighter is deleted later.")
    counted_at = models.DateTimeField()
    voided = models.BooleanField(
        default=False, help_text="Set by a staff reset or a content change. Voided games no longer count.")

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["qualification", "match"], name="skills_qualified_once"),
            models.UniqueConstraint(fields=["qualification", "live_game_id"], name="skills_qualified_game_once"),
        ]
        indexes = [models.Index(fields=["qualification", "counted_at"], name="skills_qfight_when")]


class SkillQualificationReset(models.Model):
    """A staff reset of one count: who, when and why."""

    qualification = models.ForeignKey(SkillQualification, on_delete=models.CASCADE, related_name="resets")
    staff = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.SET_NULL, related_name="+")
    staff_name = models.CharField(max_length=150)
    reason = models.CharField(max_length=300)
    fights_before = models.PositiveIntegerField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]


class SkillReport(models.Model):
    """A signed-in user's report about a published fighter's name. Staff read these in the Django admin."""

    fighter = models.ForeignKey(SkillFighter, on_delete=models.CASCADE, related_name="reports")
    reporter = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="skill_reports")
    fighter_name = models.CharField(max_length=40, help_text="The name as it was when it was reported.")
    reason = models.CharField(max_length=200, blank=True)
    handled = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["handled", "-created_at"]
        constraints = [models.UniqueConstraint(fields=["fighter", "reporter"], name="skills_report_once_each")]

    def __str__(self):
        return f"Report about {self.fighter_name}"
