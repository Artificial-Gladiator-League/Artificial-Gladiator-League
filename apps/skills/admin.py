from django.contrib import admin, messages
from django.db.models import Count

from apps.skills import fighters
from apps.skills.models import SkillFighter, SkillReport


@admin.register(SkillFighter)
class SkillFighterAdmin(admin.ModelAdmin):
    list_display = ("name", "game", "owner", "is_published", "accepts_challenges", "share_skills",
                    "publish_blocked", "wins", "losses", "draws", "open_reports", "is_deleted")
    list_filter = ("is_published", "publish_blocked", "game", "is_deleted")
    search_fields = ("name", "owner__username")
    readonly_fields = ("owner", "game", "name", "wins", "losses", "draws", "created_at", "updated_at")
    actions = ("unpublish_selected", "allow_publishing_again")

    def get_queryset(self, request):
        return super().get_queryset(request).annotate(_open_reports=Count("reports", distinct=True))

    def has_add_permission(self, request):
        return False

    @admin.display(description="Reports", ordering="_open_reports")
    def open_reports(self, obj):
        return obj._open_reports

    @admin.action(description="Unpublish selected fighters (owners cannot publish them again)")
    def unpublish_selected(self, request, queryset):
        count = fighters.staff_unpublish(queryset)
        self.message_user(request, f"Unpublished {count} fighter(s).", messages.SUCCESS)

    @admin.action(description="Let the owners publish the selected fighters again")
    def allow_publishing_again(self, request, queryset):
        count = queryset.update(publish_blocked=False)
        self.message_user(request, f"{count} fighter(s) can be published again by their owners.", messages.SUCCESS)


@admin.register(SkillReport)
class SkillReportAdmin(admin.ModelAdmin):
    list_display = ("fighter_name", "fighter", "reporter", "reason", "handled", "created_at")
    list_filter = ("handled",)
    search_fields = ("fighter_name", "reporter__username", "reason")
    readonly_fields = ("fighter", "reporter", "fighter_name", "reason", "created_at")
    actions = ("unpublish_reported_fighters", "mark_handled")

    def has_add_permission(self, request):
        return False

    @admin.action(description="Unpublish the reported fighters and mark handled")
    def unpublish_reported_fighters(self, request, queryset):
        count = fighters.staff_unpublish(SkillFighter.objects.filter(pk__in=queryset.values("fighter_id")))
        queryset.update(handled=True)
        self.message_user(request, f"Unpublished {count} fighter(s).", messages.SUCCESS)

    @admin.action(description="Mark selected reports as handled")
    def mark_handled(self, request, queryset):
        self.message_user(request, f"{queryset.update(handled=True)} report(s) marked as handled.", messages.SUCCESS)
