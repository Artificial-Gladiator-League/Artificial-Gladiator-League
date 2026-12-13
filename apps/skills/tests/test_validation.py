import json

from django.test import SimpleTestCase

from apps.skills import registry
from apps.skills.validation import (
    SkillValidationError, canonical_json, loadout_sha256, parse_loadout_text, validate_loadout,
)

EXAMPLE = {
    "format_version": 1,
    "game": "chess",
    "name": "Queen Hunter",
    "skills": [
        {"rule": "capture_value", "weight": 5, "safe_only": True},
        {"rule": "castle", "weight": 7, "until_turn": 12},
        {"rule": "give_check", "weight": 3, "from_turn": 15},
    ],
}


def problems(data) -> str:
    with SimpleTestCase().assertRaises(SkillValidationError) as ctx:
        validate_loadout(data)
    return " | ".join(ctx.exception.messages)


def mutated(**changes):
    data = json.loads(json.dumps(EXAMPLE))
    data.update(changes)
    return data


class ValidLoadoutTests(SimpleTestCase):
    def test_example_is_valid_and_defaults_are_filled_in(self):
        out = validate_loadout(EXAMPLE)
        self.assertEqual(out["name"], "Queen Hunter")
        self.assertEqual([s["rule"] for s in out["skills"]], ["capture_value", "castle", "give_check"])
        self.assertEqual(out["skills"][1], {"rule": "castle", "weight": 7, "until_turn": 12})

    def test_decimals_are_allowed_and_tidied(self):
        out = validate_loadout(mutated(skills=[{"rule": "give_check", "weight": 2.456}]))
        self.assertEqual(out["skills"][0]["weight"], 2.46)

    def test_hash_is_stable_across_key_order_and_number_spelling(self):
        a = validate_loadout(EXAMPLE)
        shuffled = {"skills": [dict(reversed(list(s.items()))) for s in EXAMPLE["skills"]],
                    "name": "Queen Hunter", "game": "chess", "format_version": 1}
        shuffled["skills"][0]["weight"] = 5.0
        b = validate_loadout(shuffled)
        self.assertEqual(canonical_json(a), canonical_json(b))
        self.assertEqual(loadout_sha256(a), loadout_sha256(b))
        self.assertEqual(len(loadout_sha256(a)), 64)

    def test_changing_a_weight_changes_the_hash(self):
        changed = mutated(skills=[{"rule": "capture_value", "weight": 6}])
        self.assertNotEqual(loadout_sha256(validate_loadout(EXAMPLE)), loadout_sha256(validate_loadout(changed)))

    def test_hebrew_and_accented_names_are_fine(self):
        for name in ("לוחם הכסף", "Café Ünïcode", "Rook-n-Roll 2"):
            self.assertEqual(validate_loadout(mutated(name=name))["name"], name)


class RejectedLoadoutTests(SimpleTestCase):
    def test_unknown_game_and_rule_say_what_is_allowed(self):
        self.assertIn("Choose one of", problems(mutated(game="checkers")))
        message = problems(mutated(skills=[{"rule": "capture_valu", "weight": 5}]))
        self.assertIn("unknown rule", message)
        self.assertIn("Did you mean 'capture_value'?", message)

    def test_rule_from_another_game_is_rejected(self):
        self.assertIn("unknown rule", problems(mutated(skills=[{"rule": "advance", "weight": 5}])))

    def test_unknown_fields_are_rejected(self):
        self.assertIn("Unknown field 'colour'", problems(mutated(colour="red")))
        self.assertIn("unknown field 'untill_turn'",
                      problems(mutated(skills=[{"rule": "castle", "weight": 5, "untill_turn": 3}])))

    def test_skill_count_must_be_1_to_5(self):
        self.assertIn("between 1 and 5", problems(mutated(skills=[])))
        six = [{"rule": r, "weight": 1} for r in list(registry.catalog("chess"))[:6]]
        self.assertIn("between 1 and 5", problems(mutated(skills=six)))

    def test_duplicate_rules_are_rejected(self):
        message = problems(mutated(skills=[{"rule": "castle", "weight": 5}, {"rule": "castle", "weight": 2}]))
        self.assertIn("appears twice", message)

    def test_weight_must_be_a_number_in_range_with_a_plain_message(self):
        for bad in ("high", None, True, 11, -10.5, [5], {"a": 1}):
            message = problems(mutated(skills=[{"rule": "castle", "weight": bad}]))
            self.assertIn("must be a number between -10 and 10", message)
            self.assertIn("Try 5.", message)
        self.assertIn('You wrote "high"', problems(mutated(skills=[{"rule": "castle", "weight": "high"}])))

    def test_nan_and_infinity_are_rejected(self):
        for bad in (float("nan"), float("inf"), float("-inf")):
            self.assertIn("must be a number", problems(mutated(skills=[{"rule": "castle", "weight": bad}])))

    def test_weight_limits_are_inclusive(self):
        for edge in (-10, 10, -10.0, 10.0, 0, 0.5):
            self.assertEqual(
                validate_loadout(mutated(skills=[{"rule": "castle", "weight": edge}]))["skills"][0]["weight"],
                int(edge) if edge == int(edge) else edge)

    def test_huge_whole_numbers_are_rejected_not_crashed(self):
        huge = 10 ** 400
        self.assertIn("must be a number between", problems(mutated(skills=[{"rule": "castle", "weight": huge}])))
        self.assertIn("must be a number between", problems(mutated(skills=[{"rule": "castle", "weight": -huge}])))
        self.assertIn("whole number", problems(mutated(skills=[{"rule": "castle", "weight": 1, "until_turn": huge}])))
        text = json.dumps(mutated(skills=[{"rule": "castle", "weight": huge}]))
        with self.assertRaises(SkillValidationError):
            parse_loadout_text(text.replace(str(huge), "1" + "0" * 400))

    def test_option_types_and_turn_windows(self):
        self.assertIn("true or false",
                      problems(mutated(skills=[{"rule": "capture_value", "weight": 1, "safe_only": "yes"}])))
        self.assertIn("whole number",
                      problems(mutated(skills=[{"rule": "castle", "weight": 1, "until_turn": 2.5}])))
        self.assertIn("is after", problems(mutated(
            skills=[{"rule": "castle", "weight": 1, "from_turn": 9, "until_turn": 3}])))

    def test_format_version_is_required_and_exact(self):
        data = mutated()
        del data["format_version"]
        self.assertIn("format_version", problems(data))
        self.assertIn("must be 1", problems(mutated(format_version=2)))

    def test_game_mismatch_with_the_screen_is_explained(self):
        with self.assertRaises(SkillValidationError) as ctx:
            validate_loadout(EXAMPLE, game="breakthrough")
        self.assertIn("Breakthrough", " ".join(ctx.exception.messages))

    def test_not_an_object(self):
        for bad in ([], "x", 5, None):
            with self.assertRaises(SkillValidationError):
                validate_loadout(bad)

    def test_all_problems_are_reported_together(self):
        message = problems({"format_version": 1, "game": "chess", "name": "x", "skills": [
            {"rule": "castle", "weight": "no"}, {"rule": "nope", "weight": 1}]})
        self.assertIn("between", message)
        self.assertIn("unknown rule", message)
        self.assertIn("characters", message)


class NameTests(SimpleTestCase):
    def test_bad_names(self):
        cases = {
            "x": "2 to 40",
            "a" * 41: "2 to 40",
            "Fighter \U0001F525": "not allowed",            # emoji
            "Zero\u200bWidth": "not allowed",               # invisible character
            "Right\u200fTo\u200fLeft": "not allowed",       # direction mark
            "Tab\tName": "not allowed",
            "Non\u00a0Breaking": "unusual characters",
            "\ufb01ghter": "unusual characters",            # ligature
            "Ｆｕｌｌ": "unusual characters",                 # full-width letters
            "Za\u0300\u0301\u0302\u0303lgo": "too many accent marks",
            "!!!": "at least one letter",
            "<b>bold</b>": "not allowed",
            "a\x00b": "not allowed",
        }
        for name, expected in cases.items():
            self.assertIn(expected, problems(mutated(name=name)), repr(name))

    def test_name_must_be_text(self):
        self.assertIn("must be text", problems(mutated(name=5)))

    def test_spaces_are_tidied(self):
        self.assertEqual(validate_loadout(mutated(name="  Queen   Hunter "))["name"], "Queen Hunter")


class PastedTextTests(SimpleTestCase):
    def parse_error(self, text):
        with self.assertRaises(SkillValidationError) as ctx:
            parse_loadout_text(text)
        return " ".join(ctx.exception.messages)

    def test_plain_json_is_accepted(self):
        self.assertEqual(parse_loadout_text(json.dumps(EXAMPLE))["name"], "Queen Hunter")
        self.assertEqual(parse_loadout_text("\ufeff" + json.dumps(EXAMPLE) + "\n")["game"], "chess")
        self.assertEqual(parse_loadout_text(json.dumps(EXAMPLE).encode("utf-8"))["game"], "chess")

    def test_markdown_fences_give_a_clear_error(self):
        self.assertIn("code fence", self.parse_error("```json\n" + json.dumps(EXAMPLE) + "\n```"))

    def test_extra_text_gives_a_clear_error(self):
        self.assertIn("extra words", self.parse_error("Here is your fighter:\n" + json.dumps(EXAMPLE)))
        self.assertIn("extra words", self.parse_error(json.dumps(EXAMPLE) + "\nHope that helps!"))

    def test_broken_json_says_where(self):
        message = self.parse_error('{"format_version": 1,, "game": "chess"}')
        self.assertIn("line 1", message)
        self.assertIn("missing comma", message)

    def test_curly_quotes_are_explained(self):
        self.assertIn("curly quotes", self.parse_error('{\u201cformat_version\u201d: 1}'))

    def test_duplicate_keys_nan_and_huge_numbers(self):
        self.assertIn("appears twice", self.parse_error('{"name": "a", "name": "b"}'))
        for text in ('{"x": NaN}', '{"x": Infinity}', '{"x": -Infinity}'):
            self.assertIn("could not be read", self.parse_error(text))
        self.assertIn("number between", self.parse_error(json.dumps(EXAMPLE).replace('"weight": 5', '"weight": 1e999')))

    def test_nothing_crashes_on_hostile_input(self):
        hostile = [
            "", "   ", "\x00", "{" * 3000 + "}" * 3000, '{"a":' * 500 + "1" + "}" * 500,
            "{" + '"a": 1,' * 100 + '"b": 2}', b"\xff\xfe\x00", '{"skills": ' + "9" * 5000 + "}", "[" * 100,
            "null", "{}",
        ]
        for text in hostile:
            with self.assertRaises(SkillValidationError):
                parse_loadout_text(text)

    def test_size_limit(self):
        big = json.dumps(mutated(name="x" * 5000))
        self.assertIn("too large", self.parse_error(big))
        self.assertIn("too large", self.parse_error(big.encode()))


class NoCodeExecutionTests(SimpleTestCase):
    """Fighter files are data. Nothing in apps/skills may run or import anything chosen by a user."""
    BANNED_CALLS = {"eval", "exec", "compile", "__import__", "import_module", "loads", "load", "system", "popen"}
    BANNED_MODULES = {"importlib", "pickle", "marshal", "subprocess", "runpy", "shelve", "yaml"}

    def test_no_dynamic_code_or_imports_in_the_app(self):
        import ast
        from pathlib import Path
        root = Path(registry.__file__).parent
        files = [p for p in root.rglob("*.py") if "tests" not in p.parts and "migrations" not in p.parts]
        self.assertTrue(files)
        found = []
        for path in files:
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(node, ast.Call):
                    func = node.func
                    name = func.id if isinstance(func, ast.Name) else getattr(func, "attr", "")
                    owner = getattr(getattr(func, "value", None), "id", "")
                    # json.loads reads data only; everything else on the list is code execution
                    if name in self.BANNED_CALLS and not (owner == "json" and name in ("loads", "load")):
                        found.append(f"{path.name}:{node.lineno} {name}()")
                if isinstance(node, (ast.Import, ast.ImportFrom)):
                    modules = [a.name for a in node.names] if isinstance(node, ast.Import) else [node.module or ""]
                    for module in modules:
                        if module.split(".")[0] in self.BANNED_MODULES:
                            found.append(f"{path.name}:{node.lineno} import {module}")
        self.assertEqual(found, [])


class RegistryTests(SimpleTestCase):
    def test_every_game_has_a_catalog_of_cards_with_all_the_data(self):
        for game in registry.GAMES:
            cards = registry.catalog(game)
            self.assertGreaterEqual(len(cards), 5, game)
            for name, card in cards.items():
                self.assertTrue(card.sentence.endswith("."), (game, name))
                self.assertTrue(card.feature_doc and card.fired_doc, (game, name))
                self.assertTrue(callable(card.feature))
                self.assertTrue(set(card.decisions) <= {"move", "tile", "step"})

    def test_the_prompt_lists_every_rule_of_the_game_and_only_that_game(self):
        for game in registry.GAMES:
            prompt = registry.ai_prompt(game)
            for name in registry.catalog(game):
                self.assertIn(f'"{name}"', prompt)
            self.assertIn(f'"game": "{game}"', prompt)
        self.assertNotIn('"advance"', registry.ai_prompt("chess"))

    def test_replay_message_pattern(self):
        self.assertEqual(registry.fired_message(14, "Queen Hunter", 5.0, "Take valuable pieces."),
                         "Turn 14: Queen Hunter +5 (Take valuable pieces)")
        self.assertEqual(registry.fired_message(3, "Bo", -2.5, "Castle."), "Turn 3: Bo -2.5 (Castle)")
