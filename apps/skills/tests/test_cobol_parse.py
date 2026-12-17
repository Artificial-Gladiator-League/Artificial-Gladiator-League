"""SYLBOL: the COBOL-style script compiler, the fighter <-> script round trip, and the COBOL Code tab."""
import re

from django.core.cache import cache
from django.test import Client, SimpleTestCase, override_settings
from django.urls import reverse

from apps.skills import cobol_parse, conf, engine, registry
from apps.skills.cobol_parse import loadout_to_cobol, parse_cobol_script
from apps.skills.models import SkillFighter
from apps.skills.tests import samples
from apps.skills.tests.test_fighters import SkillsTestCase
from apps.skills.tests.test_views import visible_text
from apps.skills.validation import SkillValidationError, validate_loadout

CHESS = """
IDENTIFICATION DIVISION.
    FIGHTER-NAME. "Night Owl".
    GAME-TYPE. CHESS.

STRATEGY DIVISION.

IN OPENING:
    DEVELOP KNIGHTS AND BISHOPS WITH HIGH PRIORITY.
    CONTROL THE CENTER WITH MEDIUM PRIORITY.

IN ALL-TURNS:
    TAKE VALUABLE PIECES SAFELY WITH MAX PRIORITY.

IN ENDGAME:
    PUSH PASSED PAWNS WITH HIGH PRIORITY.
"""

BREAKTHROUGH = """
IDENTIFICATION DIVISION.
    FIGHTER-NAME. "Wall Builder".
    GAME-TYPE. BREAKTHROUGH.
STRATEGY DIVISION.
IN ALL-TURNS:
    KEEP PIECES SIDE BY SIDE WITH HIGH PRIORITY.
    CAPTURE ENEMY PIECES SAFELY WITH MAX PRIORITY.
    HOLD THE HOME ROW KEEPING 3 GUARDS WITH MEDIUM PRIORITY.
IN ENDGAME:
    PUSH MOST ADVANCED PIECE WITH HIGH PRIORITY.
"""

ISRAELIS = """
IDENTIFICATION DIVISION.
    FIGHTER-NAME. "Careful Runner".
    GAME-TYPE. ISRAELIS.
STRATEGY DIVISION.
IN ALL-TURNS:
    AVOID LEAVING LONE CHECKERS WITH HIGH PRIORITY.
    BEAR OFF CHECKERS WITH MAX PRIORITY.
    SAVE DOUBLES WITH WEIGHT -3.5.
FROM TURN 1 UNTIL TURN 15:
    MAKE SAFE POINTS WITH MEDIUM PRIORITY.
"""


def header(game="CHESS", name='"Night Owl"'):
    return f"IDENTIFICATION DIVISION.\n    FIGHTER-NAME. {name}.\n    GAME-TYPE. {game}.\nSTRATEGY DIVISION.\n"


def problems(script, **kwargs):
    with_error = None
    try:
        parse_cobol_script(script, **kwargs)
    except SkillValidationError as exc:
        with_error = exc.messages
    assert with_error is not None, "the script was accepted"
    return with_error


class CompileTests(SimpleTestCase):
    def test_the_chess_script_becomes_the_expected_fighter(self):
        self.assertEqual(parse_cobol_script(CHESS), {
            "format_version": conf.FORMAT_VERSION, "game": "chess", "name": "Night Owl", "skills": [
                {"rule": "develop_pieces", "weight": 8, "from_turn": 1, "until_turn": 10},
                {"rule": "control_center", "weight": 5, "from_turn": 1, "until_turn": 10},
                {"rule": "capture_value", "weight": 10, "safe_only": True},
                {"rule": "push_passed_pawn", "weight": 8, "from_turn": 26}]})

    def test_the_phases_priorities_and_options_map_as_documented(self):
        script = (header() + "IN MIDDLEGAME:\n    LIMIT OPPONENT MOVES WITH LOW PRIORITY.\n"
                  "    GIVE CHECK WITH AVOID PRIORITY.\n    TRADE WHEN AHEAD BY 4 WITH WEIGHT 2.5.\n"
                  "FROM TURN 5 UNTIL TURN 20:\n    CASTLE WITH WEIGHT -10.\n"
                  "UNTIL TURN 8:\n    PUSH PAWNS WITH MEDIUM PRIORITY.\n")
        skills = {s["rule"]: s for s in parse_cobol_script(script)["skills"]}
        self.assertEqual(skills["limit_opponent_moves"], {"rule": "limit_opponent_moves", "weight": 2, "from_turn": 11, "until_turn": 25})
        self.assertEqual(skills["give_check"]["weight"], -6)
        self.assertEqual((skills["trade_when_ahead"]["weight"], skills["trade_when_ahead"]["margin"]), (2.5, 4))
        self.assertEqual((skills["castle"]["from_turn"], skills["castle"]["until_turn"], skills["castle"]["weight"]), (5, 20, -10))
        self.assertEqual(skills["push_pawn"], {"rule": "push_pawn", "weight": 5, "until_turn": 8})

    def test_unsafely_and_case_spacing_comments_and_code_fences_are_fine(self):
        script = ("```sylbol\n* a comment\n" + header().lower() + "\n   in   all-turns:\n"
                  "  take valuable pieces   unsafely with high priority.\n\n```\n")
        script = script.replace('"night owl"', '"Night Owl"')
        fighter = parse_cobol_script(script)
        self.assertEqual(fighter["name"], "Night Owl")
        self.assertEqual(fighter["skills"], [{"rule": "capture_value", "weight": 8, "safe_only": False}])

    def test_breakthrough_and_israelis_scripts_compile(self):
        walls = parse_cobol_script(BREAKTHROUGH)
        self.assertEqual({s["rule"] for s in walls["skills"]}, {"keep_wall", "capture", "hold_home_row", "rush_runner"})
        self.assertEqual(next(s for s in walls["skills"] if s["rule"] == "hold_home_row")["keep"], 3)
        runner = parse_cobol_script(ISRAELIS)
        self.assertEqual(next(s for s in runner["skills"] if s["rule"] == "save_doubles")["weight"], -3.5)
        # the same wording is a different rule in Breakthrough and Israelis
        self.assertEqual(next(s for s in runner["skills"] if s["rule"] == "make_points")["until_turn"], 15)

    def test_holdem_has_its_own_phrase(self):
        script = header("ISRAELIS_HOLDEM") + "IN ALL-TURNS:\n    SPEND WEAK TILES FIRST WITH HIGH PRIORITY.\n"
        self.assertEqual(parse_cobol_script(script)["skills"][0]["rule"], "spend_weak_tiles_first")
        self.assertEqual(parse_cobol_script(script.replace("ISRAELIS_HOLDEM", "Israelis Hold'em"))["game"], "israelis_holdem")
        self.assertTrue(problems(script.replace("ISRAELIS_HOLDEM", "ISRAELIS"))[0].startswith("Line 6:"))

    def test_every_rule_card_of_every_game_has_exactly_one_phrase_and_is_in_skills_md(self):
        spec = cobol_parse.__file__.replace("cobol_parse.py", "skills.md")
        with open(spec, encoding="utf-8") as handle:
            spec_text = handle.read()
        for game in registry.GAMES:
            catalog = registry.catalog(game)
            listed = [phrase.rule for phrase in cobol_parse.PHRASES[game]]
            self.assertEqual(sorted(listed), sorted(catalog), game)
            self.assertEqual(len({p.text for p in cobol_parse.phrases_for(game)}), len(catalog), game)
            for phrase in cobol_parse.PHRASES[game]:
                self.assertIn(f"`{phrase.text}`", spec_text, (game, phrase.text))

    def test_every_phrase_compiles_and_validates_in_its_game(self):
        for game in registry.GAMES:
            for phrase in cobol_parse.phrases_for(game):
                script = header(game.upper()) + f"IN ALL-TURNS:\n    {phrase.text} WITH MEDIUM PRIORITY.\n"
                self.assertEqual(parse_cobol_script(script)["skills"][0]["rule"], phrase.rule, (game, phrase.text))

    def test_validate_false_leaves_the_name_out_and_skips_validation(self):
        script = "IDENTIFICATION DIVISION.\n GAME-TYPE. CHESS.\nSTRATEGY DIVISION.\nIN ALL-TURNS:\n CASTLE WITH HIGH PRIORITY.\n"
        self.assertNotIn("name", parse_cobol_script(script, validate=False))
        self.assertIn("FIGHTER-NAME", problems(script)[0])
        self.assertEqual(parse_cobol_script(script, game="chess", validate=False)["game"], "chess")

    def test_validation_is_applied_to_the_name(self):
        self.assertTrue(any("name" in m for m in problems(CHESS.replace("Night Owl", "X"))))


class ErrorTests(SimpleTestCase):
    def test_errors_name_the_line_and_say_how_to_fix_it(self):
        script = header() + "IN OPENING:\n    CASTLE WITH HIGH PRIORITY\n"      # line 6: no period
        self.assertEqual(problems(script), ["Line 6: End every statement with a period."])

    def test_a_statement_without_a_priority(self):
        message = problems(header() + "IN OPENING:\n    CASTLE.\n")[0]
        self.assertTrue(message.startswith("Line 6: Finish the statement with WITH"), message)
        self.assertTrue(problems(header() + "IN OPENING:\n    CASTLE WITH HIGH.\n")[0].startswith("Line 6:"))

    def test_an_unknown_phrase_gets_a_suggestion(self):
        message = problems(header() + "IN OPENING:\n    GIVE CHEKC WITH HIGH PRIORITY.\n")[0]
        self.assertTrue(message.startswith("Line 6:"), message)
        self.assertIn('Did you mean "GIVE CHECK"?', message)

    def test_a_phrase_from_another_game_says_so(self):
        message = problems(header("BREAKTHROUGH") + "IN OPENING:\n    CASTLE WITH HIGH PRIORITY.\n")[0]
        self.assertEqual(message[:7], "Line 6:")
        self.assertIn("is a Chess skill, not a Breakthrough skill", message)

    def test_a_script_for_another_game_than_the_one_being_built(self):
        message = problems(CHESS, game="breakthrough")[0]
        self.assertTrue(message.startswith("Line 4: This script is for Chess"), message)
        self.assertIn("Change GAME-TYPE to BREAKTHROUGH", message)

    def test_bad_options_and_priorities(self):
        body = header() + "IN ALL-TURNS:\n"
        self.assertIn("takes no extra words", problems(body + "    CASTLE SAFELY WITH HIGH PRIORITY.\n")[0])
        self.assertIn("needs a whole number from 1 to 20", problems(body + "    TRADE WHEN AHEAD BY 99 WITH HIGH PRIORITY.\n")[0])
        self.assertIn("needs a whole number", problems(body + "    TRADE WHEN AHEAD BY WITH HIGH PRIORITY.\n")[0])
        self.assertIn("is not a priority", problems(body + "    CASTLE WITH HUGE PRIORITY.\n")[0])
        self.assertIn("from -10 to 10", problems(body + "    CASTLE WITH WEIGHT 11.\n")[0])
        self.assertIn("is not a number", problems(body + "    CASTLE WITH WEIGHT ABC.\n")[0])

    def test_a_skill_used_twice_names_both_lines(self):
        script = header() + "IN OPENING:\n    CASTLE WITH HIGH PRIORITY.\nIN ENDGAME:\n    CASTLE WITH LOW PRIORITY.\n"
        self.assertEqual(len(problems(script)), 1)
        self.assertIn("Line 8: CASTLE was already used on line 6", problems(script)[0])

    def test_more_than_five_skills(self):
        phrases = [p.text for p in cobol_parse.phrases_for("chess")][:6]
        script = header() + "IN ALL-TURNS:\n" + "".join(f"    {p} WITH LOW PRIORITY.\n" for p in phrases)
        self.assertEqual(problems(script), [f"Line 11: A fighter has at most {conf.MAX_SKILLS} skills. Remove a statement."])

    def test_headings(self):
        body = header()
        self.assertIn("colon", problems(body + "IN OPENING\n    CASTLE WITH LOW PRIORITY.\n")[0])
        self.assertIn("is not a phase", problems(body + "IN OPENNG:\n    CASTLE WITH LOW PRIORITY.\n")[0])
        self.assertIn("is after the last turn", problems(body + "FROM TURN 30 UNTIL TURN 10:\n    CASTLE WITH LOW PRIORITY.\n")[0])
        self.assertIn("from 1 to", problems(body + "FROM TURN 0 UNTIL TURN 10:\n    CASTLE WITH LOW PRIORITY.\n")[0])
        self.assertTrue(problems(body + "    CASTLE WITH LOW PRIORITY.\n")[0].startswith("Line 5: Put every skill under a phase"))

    def test_structure_problems(self):
        self.assertIn("IDENTIFICATION DIVISION", problems("CASTLE WITH HIGH PRIORITY.\n")[0])
        self.assertIn("Nothing was written", problems("  \n\n")[0])
        self.assertIn("Say which game", problems("IDENTIFICATION DIVISION.\nSTRATEGY DIVISION.\n")[0])
        self.assertIn("no skills", problems(header())[0])
        self.assertIn("no STRATEGY DIVISION", problems("IDENTIFICATION DIVISION.\n FIGHTER-NAME. \"Ab\".\n GAME-TYPE. CHESS.\n")[0])
        self.assertIn('"Chesz" is not a game', problems("IDENTIFICATION DIVISION.\n GAME-TYPE. CHESZ.\n")[0].replace("CHESZ", "Chesz"))

    def test_every_problem_is_reported_in_one_go(self):
        script = header() + "IN OPENING:\n    GIVE CHEKC WITH HIGH PRIORITY.\n    CASTLE WITH HUGE PRIORITY.\n    PUSH PAWNS.\n"
        self.assertEqual([m[:7] for m in problems(script)], ["Line 6:", "Line 7:", "Line 8:"])

    def test_the_size_limit_applies(self):
        with self.assertRaises(SkillValidationError) as caught:
            parse_cobol_script("* x\n" * (conf.max_file_bytes() // 4 + 10))
        self.assertIn("too large", caught.exception.messages[0])
        self.assertIn("unreadable", problems(CHESS + "\x00")[0])

    def test_non_text_is_refused(self):
        with self.assertRaises(SkillValidationError):
            parse_cobol_script(None)


def by_rule(loadout):
    """The fighter with its skills in a fixed order: a script groups skills by phase, and order never matters."""
    return {**loadout, "skills": sorted(loadout["skills"], key=lambda s: s["rule"])}


class RoundTripTests(SimpleTestCase):
    def test_every_sample_fighter_round_trips(self):
        for game in registry.GAMES:
            for index in range(3):
                loadout = samples.fighters(game)[index]
                self.assertEqual(by_rule(parse_cobol_script(loadout_to_cobol(loadout))), by_rule(loadout), (game, index))

    def test_scripts_round_trip_back_to_the_same_text(self):
        for script in (CHESS, BREAKTHROUGH, ISRAELIS):
            loadout = parse_cobol_script(script)
            text = loadout_to_cobol(loadout)
            self.assertEqual(by_rule(parse_cobol_script(text)), by_rule(loadout))

    def test_odd_weights_and_turn_limits_survive(self):
        loadout = validate_loadout({"format_version": 1, "game": "chess", "name": "Odd Ball", "skills": [
            {"rule": "castle", "weight": 3.25, "from_turn": 1},
            {"rule": "give_check", "weight": 0, "until_turn": 7},
            {"rule": "push_pawn", "weight": -2, "from_turn": 4, "until_turn": 9},
            {"rule": "trade_when_ahead", "weight": 8, "margin": 5}]})
        text = loadout_to_cobol(loadout)
        self.assertIn("FROM TURN 1:", text)
        self.assertIn("UNTIL TURN 7:", text)
        self.assertIn("WITH WEIGHT 3.25.", text)
        self.assertEqual(by_rule(parse_cobol_script(text)), by_rule(loadout))

    def test_the_starter_script_is_valid_for_every_game_and_uses_the_name(self):
        for game in registry.GAMES:
            fighter = parse_cobol_script(cobol_parse.starter_script(game, "Night Owl"), game=game)
            self.assertEqual((fighter["game"], fighter["name"]), (game, "Night Owl"))
        self.assertEqual(parse_cobol_script(cobol_parse.starter_script("chess"))["name"], "My Gladiator")


class MatchTests(SimpleTestCase):
    def test_compiled_scripts_play_a_seeded_match(self):
        for game, script in (("chess", CHESS), ("breakthrough", BREAKTHROUGH), ("israelis", ISRAELIS)):
            mine = parse_cobol_script(script)
            other = samples.opponent(game)
            first = engine.play_match(game, [mine, other], seed="sylbol", limit=40)
            again = engine.play_match(game, [mine, other], seed="sylbol", limit=40)
            self.assertTrue(first.moves, game)
            self.assertEqual(first.moves, again.moves, game)


class CobolTabTests(SkillsTestCase):
    URL = "/skills/cobol/"

    def setUp(self):
        cache.clear()
        self.give_name(self.owner, "Gladiator Owl")
        self.client = Client()
        self.client.force_login(self.owner)

    def script(self, name="Gladiator Owl", game="CHESS"):
        return (f'IDENTIFICATION DIVISION.\n    FIGHTER-NAME. "{name}".\n    GAME-TYPE. {game}.\n'
                "STRATEGY DIVISION.\nIN ALL-TURNS:\n    CASTLE WITH HIGH PRIORITY.\n"
                "    TAKE VALUABLE PIECES UNSAFELY WITH MEDIUM PRIORITY.\n")

    def test_the_tab_is_prefilled_with_the_gladiator_name_and_game(self):
        html = self.client.get("/skills/new/?game=breakthrough&tab=cobol").content.decode()
        self.assertIn('id="tab-cobol"', html)
        textarea = re.search(r'<textarea[^>]*id="sk-code"[^>]*>(.*?)</textarea>', html, flags=re.S).group(1)
        self.assertIn('FIGHTER-NAME. &quot;Gladiator Owl&quot;.', textarea)
        self.assertIn("GAME-TYPE. BREAKTHROUGH.", textarea)
        self.assertIn("Syntax &amp; Vocabulary (skills.md)", html)
        self.assertIn("KEEP PIECES SIDE BY SIDE", html)
        self.assertIn(reverse("skills:sylbol_spec"), html)
        self.assertNotIn("CASTLE", re.sub(r"<textarea.*?</textarea>", "", html, flags=re.S))      # no other game's words

    def test_the_spec_is_served_as_text(self):
        response = Client().get(reverse("skills:sylbol_spec"))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response["Content-Type"].startswith("text/plain"))
        self.assertIn("IDENTIFICATION DIVISION.", response.content.decode())

    def test_compile_and_save_makes_a_fighter_and_a_new_version_each_time(self):
        response = self.client.post(self.URL, {"game": "chess", "code": self.script(), "action": "save"})
        self.assertEqual(response.status_code, 302)
        fighter = SkillFighter.objects.get()
        self.assertEqual((fighter.name, fighter.game, fighter.source), ("Gladiator Owl", "chess", SkillFighter.Source.BUILT))
        self.assertEqual(fighter.versions.get().loadout["skills"][0]["rule"], "castle")
        self.assertEqual([s["rule"] for s in fighter.versions.get().loadout["skills"]], ["castle", "capture_value"])
        again = self.script().replace("CASTLE WITH HIGH", "CASTLE WITH LOW")
        self.assertEqual(self.client.post(self.URL, {"game": "chess", "code": again, "action": "save"}).status_code, 302)
        self.assertEqual(SkillFighter.objects.count(), 1)
        self.assertEqual(fighter.versions.count(), 2)

    def test_the_gladiator_name_is_always_used(self):
        self.client.post(self.URL, {"game": "chess", "code": self.script(name="Queen Hunter"), "action": "save"})
        no_name = self.script().replace('    FIGHTER-NAME. "Gladiator Owl".\n', "").replace("HIGH", "LOW")
        self.client.post(self.URL, {"game": "chess", "code": no_name, "action": "save"})
        fighter = SkillFighter.objects.get()
        self.assertEqual(fighter.name, "Gladiator Owl")
        self.assertEqual([v.loadout["name"] for v in fighter.versions.all()], ["Gladiator Owl", "Gladiator Owl"])

    def test_a_bad_script_shows_line_numbered_errors_and_keeps_the_text(self):
        bad = self.script().replace("CASTLE", "CASTEL")
        response = self.client.post(self.URL, {"game": "chess", "code": bad, "action": "save"})
        self.assertContains(response, "Line 6:", status_code=400)
        self.assertContains(response, "CASTEL WITH HIGH PRIORITY.", status_code=400)
        self.assertFalse(SkillFighter.objects.exists())

    def test_a_script_for_another_game_is_refused(self):
        response = self.client.post(self.URL, {"game": "chess", "code": self.script(game="BREAKTHROUGH"), "action": "save"})
        self.assertContains(response, "is for Breakthrough", status_code=400)
        self.assertFalse(SkillFighter.objects.exists())

    def test_check_code_shows_what_the_fighter_does_without_saving(self):
        response = self.client.post(self.URL, {"game": "chess", "code": self.script(), "action": "check"})
        self.assertContains(response, "What this fighter does")
        self.assertContains(response, "Castle.")
        self.assertFalse(SkillFighter.objects.exists())

    def test_visitors_may_check_but_not_save_and_guests_and_unnamed_accounts_cannot_save(self):
        visitor = Client()
        self.assertContains(visitor.post(self.URL, {"game": "chess", "code": self.script(), "action": "check"}),
                            "What this fighter does")
        self.assertEqual(visitor.post(self.URL, {"game": "chess", "code": self.script(), "action": "save"}).status_code, 302)
        unnamed = Client()
        unnamed.force_login(self.other)
        refused = unnamed.post(self.URL, {"game": "chess", "code": self.script(), "action": "save"})
        self.assertContains(refused, "Choose your gladiator name", status_code=400)
        self.assertFalse(SkillFighter.objects.exists())

    @override_settings(SKILLS_RATE_LIMITS={"save": "2/h", "paste": "2/h"})
    def test_saving_and_checking_are_rate_limited_like_the_other_tabs(self):
        for _ in range(2):
            self.assertEqual(self.client.post(self.URL, {"game": "chess", "code": self.script(), "action": "save"}).status_code, 302)
        self.assertContains(self.client.post(self.URL, {"game": "chess", "code": self.script(), "action": "save"}),
                            "You are saving too quickly", status_code=429)
        junk = {"game": "chess", "code": "junk", "action": "check"}
        self.assertEqual([self.client.post(self.URL, junk).status_code for _ in range(2)], [400, 400])
        self.assertEqual(self.client.post(self.URL, junk).status_code, 429)

    def test_a_game_that_is_switched_off_is_refused(self):
        response = self.client.post(self.URL, {"game": "not_a_game", "code": self.script(), "action": "save"})
        self.assertEqual(response.status_code, 400)

    def test_the_tab_uses_plain_words(self):
        from apps.skills.tests.test_home import BANNED
        for game in registry.GAMES:
            text = visible_text(self.client.get(f"/skills/new/?game={game}&tab=cobol"), skip_drop_zone=True)
            self.assertIsNone(BANNED.search(text), (game, BANNED.search(text)))
