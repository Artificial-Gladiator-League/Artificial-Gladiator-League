"""Reading the answer a person pastes back from their own AI assistant.

Assistants wrap the fighter in friendly text and code fences. This finds the fighter inside the
text, then hands only that part to the same strict reader and validator used for uploaded files.
"""
from __future__ import annotations

import json

from apps.skills import conf
from apps.skills.validation import TOP_FIELDS, SkillValidationError, parse_loadout_text

# A long chatty answer is fine; the fighter itself still has to fit the normal size limit.
PASTE_SIZE_FACTOR = 8
MAX_STARTS_TRIED = 50


def _find_fighter_text(text: str) -> str | None:
    decoder = json.JSONDecoder()
    start = -1
    for _ in range(MAX_STARTS_TRIED):
        start = text.find("{", start + 1)
        if start == -1:
            break
        try:
            value, end = decoder.raw_decode(text, start)
        except (ValueError, RecursionError):
            continue
        if isinstance(value, dict) and set(TOP_FIELDS) & set(value):
            return text[start:end]
    # Nothing readable: give the widest { ... } to the strict reader so the error says what is wrong.
    first, last = text.find("{"), text.rfind("}")
    return text[first:last + 1] if first != -1 and last > first else None


def read_pasted_answer(text, *, validate: bool = True) -> dict:
    """Return the fighter from a pasted answer, validated unless ``validate`` is False.

    Raises SkillValidationError. ``validate=False`` lets the caller fix up the name (the gladiator name) first and
    then call ``validate_loadout`` itself.
    """
    if not isinstance(text, str) or not text.strip():
        raise SkillValidationError("Nothing was pasted. Paste your AI assistant's whole answer into the box.")
    if len(text.encode("utf-8")) > conf.max_file_bytes() * PASTE_SIZE_FACTOR:
        raise SkillValidationError(
            "That answer is too long. Paste only the part of the answer that contains the fighter.")
    candidate = _find_fighter_text(text)
    if candidate is None:
        raise SkillValidationError(
            "We could not find a fighter in that text. Ask your assistant to answer with only the "
            "fighter, using the instructions you copied, then paste its whole answer again.")
    return parse_loadout_text(candidate, validate=validate)
