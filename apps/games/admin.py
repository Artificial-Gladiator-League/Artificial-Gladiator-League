from django.contrib import admin
from .models import Comment, Game


@admin.register(Game)
class GameAdmin(admin.ModelAdmin):
    list_display = (
        "id", "white", "black", "result", "status", "winner",
        "time_control", "is_tournament_game", "timestamp",
    )
    list_filter = ("result", "status", "time_control", "is_tournament_game")
    search_fields = ("white__username", "black__username")
    readonly_fields = (
        "elo_change_white", "elo_change_black",
        "current_fen", "move_list", "pgn",
    )
    _HOLDEM_HIDDEN = ("current_fen", "move_list")  # the hands and the deal live here

    def get_readonly_fields(self, request, obj=None):
        fields = super().get_readonly_fields(request, obj)
        if obj is not None and obj.game_type == "israelis_holdem":
            return tuple(f for f in fields if f not in self._HOLDEM_HIDDEN)
        return fields

    def get_exclude(self, request, obj=None):
        exclude = list(super().get_exclude(request, obj) or [])
        if obj is not None and obj.game_type == "israelis_holdem":
            exclude += list(self._HOLDEM_HIDDEN)
        return exclude or None


@admin.register(Comment)
class CommentAdmin(admin.ModelAdmin):
    list_display = ("id", "user", "game", "parent", "short_content", "created_at")
    list_filter = ("created_at",)
    search_fields = ("user__username", "content")
    raw_id_fields = ("user", "game", "parent")

    @admin.display(description="Content")
    def short_content(self, obj):
        return obj.content[:80] + "…" if len(obj.content) > 80 else obj.content
