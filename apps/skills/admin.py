from django import forms
from django.contrib import admin, messages
from django.db.models import Count

from apps.skills import qualify
from apps.skills.models import (SkillFighter, SkillFighterVersion, SkillQualification, SkillQualificationReset,
                                SkillQualifiedFight, SkillReport)


@admin.register(SkillFighter)
class SkillFighterAdmin(admin.ModelAdmin):
    list_display = ("name", "game", "owner", "wins", "losses", "draws", "open_reports", "is_deleted")
    list_filter = ("game", "is_deleted")
    search_fields = ("name", "owner__username")
    readonly_fields = ("owner", "game", "name", "wins", "losses", "draws", "created_at", "updated_at")

    def get_queryset(self, request):
        return super().get_queryset(request).annotate(_open_reports=Count("reports", distinct=True))

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        # A hard delete would take every version with it. Fighters are only ever deleted softly (is_deleted).
        return False

    def get_actions(self, request):
        actions = super().get_actions(request)
        actions.pop("delete_selected", None)
        return actions

    @admin.display(description="Reports", ordering="_open_reports")
    def open_reports(self, obj):
        return obj._open_reports


@admin.register(SkillFighterVersion)
class SkillFighterVersionAdmin(admin.ModelAdmin):
    """Versions are permanent records: staff can read them, never add, change or delete them."""

    list_display = ("fighter", "number", "created_at", "sha256")
    list_filter = ("fighter__game",)
    search_fields = ("fighter__name", "fighter__owner__username", "sha256")
    list_select_related = ("fighter",)
    readonly_fields = ("fighter", "number", "created_at", "loadout", "sha256")

    def get_actions(self, request):
        actions = super().get_actions(request)
        actions.pop("delete_selected", None)
        return actions

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(SkillReport)
class SkillReportAdmin(admin.ModelAdmin):
    list_display = ("fighter_name", "fighter", "reporter", "reason", "handled", "created_at")
    list_filter = ("handled",)
    search_fields = ("fighter_name", "reporter__username", "reason")
    readonly_fields = ("fighter", "reporter", "fighter_name", "reason", "created_at")
    actions = ("mark_handled",)

    def has_add_permission(self, request):
        return False

    @admin.action(description="Mark selected reports as handled")
    def mark_handled(self, request, queryset):
        self.message_user(request, f"{queryset.update(handled=True)} report(s) marked as handled.", messages.SUCCESS)


class ResetForm(forms.ModelForm):
    reset = forms.BooleanField(required=False, label="Reset this count to zero",
                               help_text="Starts this set of skills over. The reason below is then required.")
    reason = forms.CharField(required=False, max_length=300, label="Reason for the reset",
                             widget=forms.Textarea(attrs={"rows": 2}))

    def clean(self):
        data = super().clean()
        if data.get("reset") and not (data.get("reason") or "").strip():
            self.add_error("reason", "Give a reason to reset this count.")
        return data


class ResetInline(admin.TabularInline):
    model = SkillQualificationReset
    extra = 0
    can_delete = False
    fields = readonly_fields = ("created_at", "staff_name", "fights_before", "reason")

    def has_add_permission(self, request, obj=None):
        return False


class QualifiedFightInline(admin.TabularInline):
    model = SkillQualifiedFight
    extra = 0
    can_delete = False
    fields = readonly_fields = ("kind", "match", "live_game_id", "opponent_owner_id", "counted_at", "voided")
    ordering = ("-counted_at",)

    def has_add_permission(self, request, obj=None):
        return False


@admin.register(SkillQualification)
class SkillQualificationAdmin(admin.ModelAdmin):
    """The counter of one user for one game. Only the server changes the numbers; staff can reset one."""

    form = ResetForm
    list_display = ("owner", "game", "source", "fights", "is_live", "updated_at")
    list_filter = ("game",)
    search_fields = ("owner__username", "fighter__name")
    readonly_fields = ("owner", "game", "source", "fighter", "skills_key", "fights", "counter_key", "created_at",
                       "updated_at")
    fields = ("owner", "game", "source", "fighter", "fights", "skills_key", "counter_key", "created_at", "updated_at",
              "reset", "reason")
    inlines = (ResetInline, QualifiedFightInline)

    def get_queryset(self, request):
        return super().get_queryset(request).select_related("fighter", "owner")

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    @admin.display(boolean=True, description="Live counter")
    def is_live(self, obj):
        return obj.counter_key is not None

    def save_model(self, request, obj, form, change):
        if form.cleaned_data.get("reset"):
            qualify.reset(obj, staff=request.user, reason=form.cleaned_data["reason"])
            self.message_user(request, "The count was reset and the reset was logged.", messages.SUCCESS)
