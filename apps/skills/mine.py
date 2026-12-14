"""What the owner sees about their own fighters, shared by My fighters (/skills/) and the profile tab."""
from __future__ import annotations

from django.db.models import Prefetch

from apps.skills import builder, conf, fighters, presets, qualify, registry
from apps.skills.models import SkillFighter, SkillFighterVersion

SUMMARY_SKILLS = 3


def fighter_rows(user) -> list[dict]:
    """One row per fighter the user has not deleted: the newest version, its skills in plain words, and opponents."""
    newest = Prefetch("versions", queryset=SkillFighterVersion.objects.order_by("-number"), to_attr="newest_first")
    rows = []
    for fighter in fighters.list_fighters(user).prefetch_related(newest):
        latest = fighter.newest_first[0]
        rows.append({"fighter": fighter, "version": latest, "skills": builder.describe_loadout(latest.loadout),
                     "version_count": len(fighter.newest_first),
                     "qualification": qualify.standings(fighter.pk, [latest])[latest.pk],
                     "game_label": registry.GAME_LABELS[fighter.game],
                     "opponents": presets.opponent_choices(fighter.game) if conf.is_game_enabled(fighter.game) else []})
    return rows


def groups_by_game(user) -> list[dict]:
    """The user's built fighters grouped by game. Every open game is listed, even with no fighters yet."""
    rows = [r for r in fighter_rows(user) if r["fighter"].source == SkillFighter.Source.BUILT]
    return [{"game": code, "label": label, "rows": [r for r in rows if r["fighter"].game == code]}
            for code, label in registry.enabled_game_choices()]


def file_groups(user) -> list[dict]:
    """My skill files: one slot per open game, with the uploaded file's current content when there is one."""
    rows = [r for r in fighter_rows(user) if r["fighter"].source == SkillFighter.Source.FILE]
    return [{"game": code, "label": label, "row": next((r for r in rows if r["fighter"].game == code), None)}
            for code, label in registry.enabled_game_choices()]


def earlier_rows(user) -> list[dict]:
    """Fighters that were replaced in their slot: still readable as history."""
    return [{"fighter": f, "game_label": registry.GAME_LABELS[f.game], "versions": f.versions.count()}
            for f in fighters.earlier_fighters(user)]


def version_summary(loadout: dict) -> dict:
    """A short readable line list for a version: its strongest skills, then how many more there are."""
    skills = builder.describe_loadout(loadout)
    return {"lines": skills[:SUMMARY_SKILLS], "more": max(0, len(skills) - SUMMARY_SKILLS), "total": len(skills)}


def history(fighter: SkillFighter, limit: int = 100) -> tuple[list[dict], bool]:
    """The newest ``limit`` versions, newest first, and whether older ones were left out."""
    versions = list(fighter.versions.order_by("-number")[:limit + 1])
    standing = qualify.standings(fighter.pk, versions[:limit])
    rows = [{"version": v, "summary": version_summary(v.loadout), "name": v.loadout["name"],
             "qualification": standing[v.pk]} for v in versions[:limit]]
    return rows, len(versions) > limit
