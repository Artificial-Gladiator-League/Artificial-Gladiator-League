"""What the owner sees about their own fighters, shared by My fighters (/skills/) and the profile tab."""
from __future__ import annotations

from django.db.models import Prefetch

from apps.skills import builder, fighters, qualify, registry
from apps.skills.models import SkillFighter, SkillFighterVersion

SUMMARY_SKILLS = 3


def fighter_rows(user) -> list[dict]:
    """One row per fighter the user has not deleted: the newest version and its skills in plain words."""
    newest = Prefetch("versions", queryset=SkillFighterVersion.objects.order_by("-number"), to_attr="newest_first")
    rows = []
    for fighter in fighters.list_fighters(user).prefetch_related(newest):
        latest = fighter.newest_first[0]
        rows.append({"fighter": fighter, "version": latest, "skills": builder.describe_loadout(latest.loadout),
                     "version_count": len(fighter.newest_first),
                     "qualification": qualify.standing_of_version(user, latest),
                     "game_label": registry.GAME_LABELS[fighter.game]})
    return rows


def groups_by_game(user) -> list[dict]:
    """The user's fighters grouped by game, built ones first, then the uploaded skill file. Every open game is
    listed, even with no fighters yet."""
    rows = sorted(fighter_rows(user), key=lambda r: r["fighter"].source == SkillFighter.Source.FILE)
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


def history(fighter: SkillFighter, versions=None) -> list[dict]:
    """Every version of the fighter, newest first (or just ``versions``, one page of them).

    A row's ``qualification`` is the owner's count if that version is the one that plays (the counter only counts
    for its own content), so an older version with other skills shows 0."""
    if versions is None:
        versions = fighter.versions.order_by("-number")
    return [{"version": v, "summary": version_summary(v.loadout), "name": v.loadout["name"],
             "qualification": qualify.standing_of_version(fighter.owner, v), "source": fighter.source}
            for v in versions]


def version_timeline(fighter: SkillFighter) -> list[dict]:
    """Every version, oldest first, for the profile's version history card.

    ``source`` is "builder" or "file" (where the fighter comes from), or "restore" when the skills match an
    earlier version: ``restored_from`` is the first version that had them."""
    own = "file" if fighter.source == SkillFighter.Source.FILE else "builder"
    first_seen: dict[str, int] = {}
    rows = []
    for v in fighter.versions.order_by("number"):
        key = qualify.skills_key(v.loadout)
        earlier = first_seen.setdefault(key, v.number)
        rows.append({"number": v.number, "version_number": v.number, "skill_id": v.pk,
                     "created_at": v.created_at.isoformat(), "name": v.loadout["name"],
                     "source": "restore" if earlier != v.number else own,
                     "restored_from": earlier if earlier != v.number else None,
                     "skills_id": key[:12],
                     "skills": builder.describe_loadout(v.loadout)})
    return rows


def progress_rows(user) -> list[dict]:
    """One row per open game: the user's counter ("12/30 rated games") and which fighter it is following."""
    rows = []
    for code, label in registry.enabled_game_choices():
        counter = qualify.counter_for(user, code)
        standing = qualify.standing_for(user, code)
        rows.append({"game": code, "label": label, "standing": standing,
                     "source": counter.source if counter else "", "has_fighter": bool(fighters.list_fighters(user, code))})
    return rows
