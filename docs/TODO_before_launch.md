# To do before launch (Skills)

Most items need a real production-like setup (MySQL, Redis, a Celery worker). The step-by-step hand tests are
in `docs/MANUAL_TESTS.md`; the items below say which test covers them.

- [ ] **Queue limit on real MySQL.** (Hand test: T17 step 3, T19.) Queue two fights for the same user at the same moment and check
  that the per-user limit (`select_for_update` in `apps/skills/service.py`) still holds. SQLite ignores
  that lock, so the tests cannot prove it.
- [ ] **Match columns on MySQL.** (Hand test: T17 step 2.) Check the `JSONField` columns of `SkillMatch` (`fighters`, `result`,
  `moves`, `decisions`, `private_events`): key order after a save and reload, and large replays
  (a long chess match with many decisions).
- [ ] **Celery and Redis in production.** (Hand test: T16.) Confirm a real Celery worker and Redis are running, and that
  fights are always run by the worker and never inside the web request.
- [ ] **Static files.** Run `python manage.py collectstatic` on deploy, **before** the new code serves pages:
  `templates/base.html` and the home page load the new files. New files: `static/css/skills.css`,
  `static/css/arena.css`, `static/js/skills_boards.js`, `skills_builder.js`, `skills_match.js` and
  `skills_replay_core.js`. Check: `docs/MANUAL_TESTS.md` T21.
- [ ] **Email-activation signup keeps the guest fighter.** (Hand test: T5.) Test by hand that a visitor who builds a
  fighter, fights, and then signs up with the real email-activation flow still gets "Save <name>" on
  My fighters after activating (the fighter waits in the browser session; check that the session
  survives the trip to the email link and back).
- [ ] **Desktop layout check.** (Hand test: T15.) Look at the builder, My fighters, Arena, My challenges and the fight
  page on a desktop-width screen (about 1280 px). Only phone width has been checked so far.
- [ ] **Keyboard and reduced-motion check.** (Hand test: T15.) Tab through the builder, the fight page (replay buttons,
  arrow keys), the publish switches and the Challenge form: focus must always be visible. Turn on
  "reduce motion" in the operating system and check that the replay does not autoplay and the
  switches do not animate.
- [ ] **Worker-down check.** (Hand test: T18.) Stop the Celery worker, start a fight and a challenge, and check that the
  page shows the "did not finish" message after the wait time and that the user's queue limit frees up
  again. Then start the worker and check that a new fight works.
- [ ] **Challenge limits on real Redis/MySQL.** (Hand test: T9, T19, T20.) The per-user, per-fighter and site-wide challenge
  limits use the cache (`SKILLS_RATE_LIMITS`) and a count of waiting matches
  (`SKILLS_MAX_QUEUED_CHALLENGES`). Check them with two workers and two web processes.
- [x] **Chess ready fighters tuned.** Berserker 42%, Fortress 38%, Squeezer 43% against the sparring bot
  (300 matches, 100 each). `castle` and `promote_pawn` now have position tests
  (`apps/skills/tests/test_verification.py`).
- [x] **Verified Breakthrough, Israelis and Hold'em** with the same report (300 matches each; see
  "Decisions and status" in `copilot_prompt_skills.md` for the numbers). All three pass every gate.
  - [x] Replay page for Breakthrough (board, moves, skill messages): `static/js/skills_boards.js`.
  - [x] Replay page for Israelis: the site's own `IsraelisUI` fed with a board per move (`replay.israelis_replay`).
  - [x] Replay page for Israelis Hold'em: `IsraelisHoldemUI`; only the public move list and the redacted
    frames are used, and `test_holdem_leaks.py` passes on the real fight page.
  - [x] All four games are in `DEFAULT_ENABLED_GAMES` and in `SKILLS_ENABLED_GAMES` (`settings.py`).
  - [ ] **Look at the four fight pages by hand** on a real phone and a desktop, with the real CDN for chess
    (done only in a desktop browser resized to phone width).
  - [ ] **Replay size.** An Israelis replay carries a board per move: about 0.5 MB as text (15 KB compressed) for a
    typical match, more for a match that runs to the round limit. `match_status` is compressed with
    `gzip_page`; check that the production proxy does not strip it.
- [x] **Hold'em replays never show hidden tiles.** `apps/skills/tests/test_holdem_leaks.py` scans every
  replay payload, status response, page and skills script. It was shown to fail when the code was broken
  on purpose (then restored).
- [x] **Full project test suite (run 13 Dec 2026, one app at a time, each under 2 minutes).**
  Settings: `--settings=agladiator.settings_test`. HEAD (commit 0574720, no skills work) was run the same way
  for comparison.

  | App | Tests | Failures + errors now | At HEAD | New? |
  |---|---|---|---|---|
  | core | 18 | 1 | 1 | no |
  | news | 32 | 0 | 0 | no |
  | shiri | 16 | 0 | 0 | no |
  | games | 190 | 3 | 3 | no |
  | users | 367 | 8 | 8 | no |
  | tournaments | 336 | 44 | 45 | no |
  | skills | 308 | 0 | (new app) | - |

  Time: core 17 s, news 17 s, shiri 6 s, games 46 s, users 47 s, tournaments 101 s. Skills needs more than
  2 minutes in one process (and `--parallel` fails with "cannot pickle traceback" when a test fails), so it was
  run as 4 processes: `test_arena test_engine` (105 s), `test_fighters test_fights`, `test_games
  test_hidden_info test_holdem_leaks test_home test_my_fighters`, and `test_presets_and_report test_service
  test_validation test_verification test_views`.
  - The failures that remain are the same tests that fail at HEAD, so none come from the skills work. They are
    not fixed here. Main causes: SQLite "database table is locked: users_usergamemodel" in the tournaments,
    users and games tests, `AttributeError: SMALL` (43 tournaments tests), a core test that expects text the
    old how-to-upload page had ("25 rated games before you can join"), and Windows temp-folder errors.
    A few guest-preload and PDF tests change from run to run.
  - **One new failure was caused by the skills work and is fixed:** the new static files (`css/skills.css`,
    `js/skills_replay_core.js`, and the rest) were not in the `staticfiles/` manifest, so any page that loads
    them raised "Missing staticfiles manifest entry" in the tests (over 100 errors across users, tournaments
    and skills). `settings_test.py` now uses plain static storage plus a default file storage. This also fixed
    one news test that failed at HEAD because `STORAGES` had no `default`. **On a real server the same error
    appears until `collectstatic` is run** (see the Static files item).
- [ ] **Hugging Face upload.** Code check: nothing outside skills touches the upload flow. The only edits to
  `apps/users/views.py` are one import and one `skill_groups` value in `ProfileView`; `apps/games`,
  `apps/tournaments`, `apps/shiri`, models and migrations of other apps are unchanged; the tournament, terms,
  upload and verify templates differ from HEAD by one `body_theme` line (the earlier UI work). The existing
  tests for these pass as at HEAD. Still to do by hand: `docs/MANUAL_TESTS.md` T12.
- [ ] **Hand checks.** Follow `docs/MANUAL_TESTS.md` (T1 to T21). Tests that need MySQL, Redis and a real worker
  are marked there: T12 part B, T13, T14 part B, T16 to T21.
- [ ] **Request size cap at the web server.** `DEPLOY.md` sets `client_max_body_size 60M` for the whole site.
  Add a small cap for `/skills/` (for example 64k), because a fighter file is under 4 KB. Test: T21 step 5.
- [ ] **Report form and admin screens by hand.** (Hand test: T14.) Report a published fighter from the Arena, then open
  the Django admin: check the report list, marking a report handled, and the "unpublish" action
  (the owner must then be unable to publish that fighter again).
- [ ] **Challenges with a real worker.** (Hand test: T16 part B, T7.) Send challenges with a real Celery worker and Redis running
  (not the test shortcut): both owners must see the result and the replay, and the records must
  change once per match.
- [x] **Record farming limit.** Only the first 3 challenges between the same two fighters in 24 hours
  change their records (`SKILLS_RECORD_PAIR_DAILY_LIMIT`); the arena shows "New" until a fighter has 3
  counted games (`SKILLS_RECORD_MIN_GAMES`). Needs `python manage.py migrate` (skills 0004).
  - [ ] **Pair limit on real MySQL.** `apply_record` locks the two fighter rows with `select_for_update`
    so two matches of one pair finishing together are counted one after the other. SQLite ignores that
    lock: test it with two workers finishing the same pair at the same moment.
  - [ ] **Known gap.** The limit is per pair of fighters. One person with many fighters on two accounts
    still gets 3 counted games per pair per day. If that matters, limit per pair of owners as well.
- [x] **Qualification (the skills version of the Hugging Face repo-change cooldown).** A set of skills
  (the name is left out) needs `SKILLS_QUALIFY_FIGHTS` (30) counted fights, at most
  `SKILLS_QUALIFY_DAILY_CAP` (5) per rolling 24 hours, against `SKILLS_QUALIFY_MIN_OPPONENTS` (3)
  different owners. `qualify.is_qualified(version)` answers. **No competition uses it yet**, and skill
  tournaments are not built. Needs `python manage.py migrate` (skills 0005).
  - [ ] **Cold start.** Only challenges count, and few fighters accept challenges. With a cap of 5 a day,
    qualifying takes at least 6 days. Revisit the numbers, and how a fighter can get counted fights,
    before skill tournaments are built.
  - [ ] **Qualification on real MySQL.** `qualify.count_match` locks the fighter rows with
    `select_for_update`; SQLite ignores that. Test two fights of one fighter finishing together.
- [ ] **Fix `_get_client_ip` in `apps/users/views.py`.** It trusts the first `X-Forwarded-For` value,
  which a visitor can set to anything. Not part of skills: fix it in a separate commit. Check: T21 step 6.
  (The skills limits use `apps.users.guests.client_ip`, which only trusts `TRUSTED_PROXY_HEADER`; set that
  variable on the server.)
