"""Helpers for the no-code builder: turn a fighter into screen cards and a form post back into a fighter.

The page never shows rule keys or data text. Each rule is its plain sentence, and anything wrong with
a form field is reported against that sentence.
"""
from __future__ import annotations

import math

from apps.skills import conf, registry, service

DEFAULT_WEIGHT = 5
TURN_KEYS = ("from_turn", "until_turn")


def _num(value):
    value = float(value)
    return int(value) if value == int(value) else value


def strength_phrase(weight) -> str:
    """Plain wording for a strength. Mirrors the live summary in static/js/skills_builder.js."""
    w = float(weight)
    if w == 0:
        return "Ignore it (0)"
    a = abs(w)
    amount = "a little" if a <= 3 else "a fair amount" if a <= 6 else "a lot" if a <= 8 else "more than anything"
    return f"{'Do it' if w > 0 else 'Avoid it'} {amount} ({registry.format_value(w)})"


def describe_loadout(loadout: dict) -> list[dict]:
    """The fighter's skills as plain sentences, strongest first."""
    cards = {c["name"]: c for c in service.rule_summary_for_users(loadout["game"])}
    rows = []
    for skill in sorted(loadout["skills"], key=lambda s: -abs(s["weight"])):
        card = cards[skill["rule"]]
        parts = [card["sentence"]]
        for opt in card["options"]:
            value = skill.get(opt["key"])
            if opt["kind"] == "bool":
                if value:
                    parts.append(opt["sentence"])
            elif value is not None:
                parts.append(f'{opt["sentence"].rstrip(".")}: {value}.')
        rows.append({"rule": skill["rule"], "text": " ".join(parts), "strength": strength_phrase(skill["weight"])})
    return rows


# ── Fighter <-> screen ───────────────────────────────────────────────────────────────────────────
def draft_from_loadout(loadout: dict) -> dict:
    """What the builder shows for a saved or uploaded fighter: {rule: {"weight", "opts"}}."""
    return {s["rule"]: {"weight": s["weight"],
                        "opts": {k: v for k, v in s.items() if k not in ("rule", "weight")}}
            for s in loadout["skills"]}


def _slider_value(raw) -> float:
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return DEFAULT_WEIGHT
    if not math.isfinite(value):
        return DEFAULT_WEIGHT
    return _num(max(conf.MIN_WEIGHT, min(conf.MAX_WEIGHT, value)))


def card_views(game: str, draft: dict) -> list[dict]:
    """Every rule card of the game with its current choices, ready for the template."""
    views = []
    for card in service.rule_summary_for_users(game):
        name = card["name"]
        mine = draft.get(name)
        weight = _slider_value(mine["weight"]) if mine else DEFAULT_WEIGHT
        own, limits = [], []
        for opt in card["options"]:
            value = mine["opts"].get(opt["key"], opt["default"]) if mine else opt["default"]
            item = {**opt, "field": f"o__{name}__{opt['key']}",
                    "value": "" if value is None else value,
                    "checked": opt["kind"] == "bool" and bool(value)}
            (limits if opt["key"] in TURN_KEYS else own).append(item)
        views.append({
            "name": name, "sentence": card["sentence"], "chosen": mine is not None,
            "weight": weight, "weight_field": f"w__{name}",
            "step": "1" if float(weight) == int(weight) else "any",
            "options": own, "limits": limits,
            "limits_open": any(item["value"] != "" for item in limits),
        })
    return views


def _read_whole_number(raw: str, minimum: int, maximum: int):
    try:
        value = int(raw.strip())
    except ValueError:
        return None
    return value if minimum <= value <= maximum else None


def read_form(game: str, post) -> tuple[dict, list[str], dict]:
    """Read a builder form. Returns (fighter data, plain-English problems, draft to show again)."""
    problems: list[str] = []
    draft: dict = {}
    skills: list[dict] = []
    picked = set(post.getlist("skill"))
    for card in service.rule_summary_for_users(game):
        name, sentence = card["name"], card["sentence"]
        if name not in picked:
            continue
        raw_weight = post.get(f"w__{name}", "")
        entry = {"weight": raw_weight, "opts": {}}
        draft[name] = entry
        skill: dict = {"rule": name}
        try:
            weight = float(raw_weight)
            if not math.isfinite(weight) or not conf.MIN_WEIGHT <= weight <= conf.MAX_WEIGHT:
                raise ValueError
            skill["weight"] = entry["weight"] = _num(weight)
        except ValueError:
            problems.append(f'The strength for "{sentence}" must be a number from {conf.MIN_WEIGHT} to {conf.MAX_WEIGHT}.')
            skill["weight"] = 0
        for opt in card["options"]:
            field, key = f"o__{name}__{opt['key']}", opt["key"]
            if opt["kind"] == "bool":
                skill[key] = entry["opts"][key] = field in post
                continue
            raw = post.get(field, "").strip()
            entry["opts"][key] = raw
            if not raw:
                continue
            value = _read_whole_number(raw, opt["min"], opt["max"])
            if value is None:
                problems.append(f'"{opt["sentence"]}" needs a whole number from {opt["min"]} to {opt["max"]}.')
            else:
                skill[key] = entry["opts"][key] = value
        low, high = skill.get("from_turn"), skill.get("until_turn")
        if low and high and low > high:
            problems.append(f'On "{sentence}" the first turn ({low}) is after the last turn ({high}). Swap them.')
            skill.pop("until_turn")
        skills.append(skill)
    data = {"format_version": conf.FORMAT_VERSION, "game": game, "name": post.get("name", ""), "skills": skills}
    return data, problems, draft
