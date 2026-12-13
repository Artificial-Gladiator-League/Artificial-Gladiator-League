from django.conf import settings
from django.db import models


class SkillFighter(models.Model):
    """A saved fighter. The skills themselves live in its versions, which are never changed.

    Deleting is soft: the row stays (with ``is_deleted``) so versions and old matches stay intact.
    The record here is separate from the existing ratings.
    """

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

    class Meta:
        ordering = ["-updated_at"]
        indexes = [models.Index(fields=["owner", "game", "is_deleted"], name="skills_fighter_owner_game")]

    def __str__(self):
        return f"{self.name} ({self.game})"

    @property
    def games_counted(self) -> int:
        return self.wins + self.losses + self.draws


class SkillFighterVersion(models.Model):
    """One saved version of a fighter. Never edited after it is created."""

    fighter = models.ForeignKey(SkillFighter, on_delete=models.CASCADE, related_name="versions")
    number = models.PositiveIntegerField()
    created_at = models.DateTimeField(auto_now_add=True)
    loadout = models.JSONField(help_text="The normalized fighter.")
    sha256 = models.CharField(max_length=64, help_text="SHA-256 of the normalized loadout, set by the server.")

    class Meta:
        ordering = ["fighter_id", "number"]
        constraints = [
            models.UniqueConstraint(fields=["fighter", "number"], name="skills_version_unique_number"),
        ]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValueError("A saved fighter version cannot be changed. Save a new version instead.")
        super().save(*args, **kwargs)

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
