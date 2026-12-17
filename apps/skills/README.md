# apps/skills: no-code Skills

A fighter is **data only** (a short JSON list of skills). Nothing in it is ever executed. A bot picks
only legal moves from the existing engines and never touches ratings, `games.Game`, the lobby or
tournaments.

| File | What it does |
|---|---|
| `registry.py` | One catalog of rule cards per game (`register_game`). The builder screens, the validator and the "Copy instructions" prompt (`ai_prompt`) all come from it. |
| `games/chess.py`, `breakthrough.py`, `israelis.py` | The rule cards and the adapter for each game. `israelis.py` holds both Israelis and Israelis Hold'em. |
| `validation.py` | Strict validation, plain-English errors, canonical JSON and its SHA-256. |
| `engine.py` | The bot and `play_match` (pure Python, seeded, repeatable). |
| `service.py`, `tasks.py` | Queue a fight (per-user limit), play it in a Celery worker, store it. |
| `replay.py` | The only thing a browser is sent about a match (never hidden tiles, never skills). |
| `fighters.py` | Saved fighters and their versions, `can_edit`, save to a slot, restore. There is no delete: fighters and versions are only removed when the owner's whole account is erased (`apps/users/erasure.py`). |
| `challenges.py`, `admin.py` | `challenges.side_of` reads the sides of challenge matches played before challenges were removed. The Django admin lists fighters and name reports, read-only for versions. |
| `cobol_parse.py`, `skills.md` | SYLBOL, the COBOL-style English script behind the builder's "COBOL Code" tab (`cobol/`, `sylbol.md`). `parse_cobol_script` compiles a script into the same loadout the other tabs make and `loadout_to_cobol` writes one back; saving goes through the same `fighters.save_to_slot` path, rate limit and confirm page as the builder. Every rule card needs a phrase in `cobol_parse.PHRASES` and a row in `skills.md` (a test checks both). |
| `urls.py`, `views.py`, `builder.py`, `aiparse.py`, `ratelimit.py` | The `/skills/` pages: My fighters, the builder (with its AI and upload tabs), edit, version history, the skill-file upload (`files/upload/`), and the replay page for older fights and challenges (`match/<id>/`, polled at `match/<id>/status/`). Saving a fighter redirects to the profile; it starts no fight. `builder.py` turns a fighter into screen cards and a form post back into a fighter; `aiparse.py` finds the fighter inside a pasted AI answer. |
| `templates/skills/`, `static/css/skills.css`, `static/js/skills_builder.js`, `static/js/skills_match.js`, `static/js/skills_boards.js` | The no-code pages. Run `collectstatic` after deploying so the static files get their hashed names. See "Replay boards" below. |

## Replay boards
`views.REPLAY_GAMES` lists the games whose fight page has a board; every game in `SKILLS_ENABLED_GAMES` must be in it (a test checks the defaults). `skills_match.js` has one driver per game that turns the replay data into move-list rows and a `draw(position)`:

| Game | Board | Where the positions come from |
|---|---|---|
| Chess | Chessground + chess.js (loaded by `base.html`, as in the lobby and ShiRi) | worked out in the browser from the moves |
| Breakthrough | `skills_boards.js` (the lobby's colours and pieces) | worked out in the browser from the moves |
| Israelis | `IsraelisUI` from `templates/games/partials/israelis_board.html` (game, spectate and ShiRi pages) | `frames` in the payload: a board after every move (`replay.israelis_replay`; each deal is one `n:<k>` marker) |
| Israelis Hold'em | `IsraelisHoldemUI` from `israelis_holdem_board.html` | `frames` from `israelis_holdem_engine.replay_views` (viewer `None`: no hand, only hand counts) |

The status response is compressed (`gzip_page`) because an Israelis replay carries a board per move.
A "turn" (`from_turn`, `until_turn`, "Turn 14" in a message) is one move in chess and Breakthrough, and one tile with all its checker steps in Israelis (`IsraelisAdapter.starts_turn`).

## Quick Challenge
`/skills/quick/` (button on the home page): a friendly match against a friend who opens a link. No accounts, no `SkillFighter`, `games.Game` or record/qualification rows, never rated. Code: `quick.py` (rules and deadlines), `quick_views.py`, the `QuickChallenge` model, `templates/skills/quick_*.html` and `static/js/skills_quick.js`. The fight page is `match.html` (with `quick` set, it shows "New challenge" instead of the My fighters links) driven by `skills_match.js`.

* **Flow:** the creator picks a game and presses Start (POST) and has 2 minutes to build; the link is shown and the friend has 5 minutes from then to press Accept (POST, CSRF-protected, claimed once under `select_for_update`); the friend has 2 minutes to build and the match starts when they send; both watch the replay for at most 3 minutes. A link nobody accepts expires: the creator is offered a new link or ShiRi (`quick.shiri_url` only returns a link the visitor can use: visitors and instant guests can only play Israelis types against ShiRi).
* **Games:** `quick.playable_games()` = `SKILLS_ENABLED_GAMES` that are also in `views.REPLAY_GAMES`; every step checks it again. The default fighter (`quick.default_loadout`) is the first rule cards of the game's own catalog.
* **Identity:** a random secret in the Django session; only its SHA-256 is stored. A GET (a chat app's link preview) never claims the link, starts a clock or creates a session. A third visitor and the status poll get a 404/410 that reveals nothing.
* **Deadlines** live on the row and are applied by `quick.settle` on every request and poll. The builder auto-submits at 0; the server accepts it for `SKILLS_QUICK_GRACE_SECONDS` more and uses the default fighter when nothing valid arrived in time.
* **Match:** `service.enqueue_open_match` saves a `SkillMatch` with no owners (so `_finish` never counts it), picks the first mover at random and dispatches on commit. At most `SKILLS_MAX_QUEUED_QUICK` quick matches wait at once; link creation and Accept are limited per IP (`ratelimit.allowed_by_ip`, `quick_create` / `quick_accept`).
* **Replay:** `replay.seat_payload(match, side)` gives a player only their own skills and hash (never the opponent's, never Hold'em tiles or `private_events`). The status response (gzip) adds `watch = {elapsed_ms, limit_ms, step_ms}` from the match's finish time, so both players see the same move at the same time, and everyone jumps to the result at the time limit.
* The new views are the only ones added to `INSTANT_ALLOWED_VIEWS` for this feature.
* **Needs a Celery worker** like every skill fight (`celery -A agladiator worker -l info`, add `-P solo` on Windows). Without one the match stays queued and the page shows "Getting ready..." until it fails. Only with `DEBUG` on, `quick_status` plays a match that has waited more than 4 seconds itself (`quick_views._run_if_no_worker`); production never does.

## Fights
A fight is queued through `service.queue_match` / `service.enqueue_snapshots` and played by the Celery worker; the replay page polls `match_status` every 1.5 s and never shows internal error text. Skill matches live in `SkillMatch` only, so they never touch ratings, `games.Game` or tournaments. The site has no fighters of its own: people play ShiRi or another player from the lobby with their own fighter. Publishing, the arena and challenges were removed; their matches and columns are kept as data.
Guests (no account, or a guest account) can read the guide (`skills:guide`) and play a Quick Challenge. Building, saving and other fighting need a real account.
A replay opens only for the two owners of a challenge, or for the person who started an older fight. Fights saved before the ready-made fighters were removed still open: their `sparring` and `ready` sides stay readable.

## Versions and old challenges
* **No publishing, arena, challenges or delete.** Their pages, routes (404 now), switches and admin actions are gone. The `is_published`, `accepts_challenges`, `share_skills`, `publish_blocked` and `is_deleted` columns and the `SkillReport` rows stay as data.
* **Old challenge replays** still open for both owners. `replay.visible_sides` shows only the viewer's own skills; an opponent's skills are always private, whatever the old `share_skills` flag says.
* **Versions are permanent:** `SkillFighterVersion.delete()` and the queryset `delete()` raise, `update()` refuses `loadout` and `number`, the admin shows versions read-only with no delete, and there is no route that deletes a fighter. Every change, including a restore, saves a new version. The only thing that removes versions is erasing the owner's whole account (`apps/users/erasure.erase_account`, the database cascade). That erasure keeps every game and match the account played: the player fields use `on_delete=SET(get_deleted_user)` and show as "Deleted user" (`apps/users/deleted.py`), and a skill match keeps its replay with the erased side's name and skills removed.
* **Version history card:** the profile's My fighters tab shows a calendar (one square per day, darker for more versions) and, right below it in the same section, the card that lists the versions of the picked day, or all of them. It reads `GET /skills/<pk>/versions.json` (owner only, never cached).
* **Record:** `SkillFighter.wins/losses/draws`, separate from ratings. `service.apply_record` adds a finished challenge once, guarded by `SkillMatch.record_applied` (a conditional UPDATE).

## The counter (the 30-game rule)
One live counter per user and game (`SkillQualification`, `counter_key = "owner:game"`). It decides tournament eligibility and shows on the profile as "12/30 rated games". `rating_lock.can_join_tournament` and `apps/skills/gate.py` ask it; a user with no fighter, a guest, or fewer than 30 counted games cannot join. QA tournaments skip it.

* **What adds one:** a rated lobby game (`qualify.count_rated_game`, from the game signal) and a counted skill fight (`qualify.count_match`, a finished challenge between two different owners that changed the records). Tournament games and guest games never count. Each game or match counts once per side.
* **What resets it:** a different skills key (`qualify.skills_key`: the game and the normalized skills, without the name and without the order of the skills). A rename, saving the same skills again or restoring a version with the same skills keeps it. The reset happens when the fighter that the counter follows is saved (`qualify.on_save`) or when a version with another key plays (`qualify.note_play`). Switching between the built fighter and the skill file cannot avoid it: the counter follows the version that actually plays.
* **Farming:** at most `SKILLS_QUALIFY_DAILY_CAP` (5) skill fights count in a rolling 24 hours (voided fights still use up the cap). `SKILLS_QUALIFY_FIGHTS` defaults to `TOURNAMENT_MIN_RATED_GAMES` (30).
* **Older rows:** counters from before the merge stay as history (`counter_key` empty). `SkillQualifiedFight.kind` is `skill` or `rated`.
* **Staff:** Django admin, Skill qualifications: owner, game, source, live or history, the fight log and resets. "Reset this count to zero" needs a reason and is logged (`SkillQualificationReset`).
* **Live play:** `choice.pick(user, game, requested)` picks the fighter (error codes missing, choose, invalid), `live.py` plays its moves, and the game stores the version that played (`Game.white_fighter` / `black_fighter`; tournament entries pin `fighter_version`).

## User-facing entry points
Views never call `queue_match`, `registry.ai_prompt` or `registry.rule_summary` directly. They use
`service.ai_prompt_for_users` and `service.rule_summary_for_users`, which refuse any
game that is not in `SKILLS_ENABLED_GAMES`. The unguarded versions stay for the engine and tests.

## The gladiator name
Every real account has one permanent gladiator name (`CustomUser.ai_name`, see `apps/users/gladiator.py`).
The service layer, not `validation.py` or the engine, makes every saved fighter carry it:

* `service.enforce_gladiator_name(loadout, user, adopt=False)` fills in a missing name, keeps the same name and
  refuses a different one with a friendly message. It runs before `validate_loadout` on every save path: the
  builder post, edit, pasting an AI answer, uploading a file, restoring a version (`adopt=True`).
* An account that has not chosen a name yet cannot save a fighter (`service.GladiatorNameMissing`); it is sent to
  the one-time "Choose your gladiator name" page.
* `registry.ai_prompt(game, fighter_name=None)` shows the exact name and says "Use exactly this name" when a name is
  given; `service.ai_prompt_for_users(game, user)` passes it. Guests keep the generic prompt.
* Fighters saved earlier keep their names, versions and hashes. New versions use the gladiator name.

## Rules for a rule card
Each rule has a plain sentence, options, a feature value from 0 to 1 per move, and a "fired" rule:
the skill with the biggest `abs(weight x feature)` on the chosen move. A move scores the sum of
`weight x feature` over the fighter's skills. See the cards themselves for each rule's exact feature.

## Adding a game
Write `games/<game>.py` with its `RuleCard`s and an adapter (`start`, `advance`, `safe`, `nudge`,
`apply`, `length`, `position_key`; optionally `starts_turn`) and call `register_game(...)`. Add the module to
`games.load_all` and the game to `registry.GAME_LABELS`, give it a board driver in `skills_match.js` and add it
to `views.REPLAY_GAMES` before putting it in `SKILLS_ENABLED_GAMES`.

## Settings (all optional, defaults in `conf.py`)
`SKILLS_MOVE_LIMITS`, `SKILLS_MATCH_TIMEOUT_SECONDS`, `SKILLS_FIGHT_GRACE_SECONDS` (how long past the match timeout a fight page keeps waiting for a worker, default 40), `SKILLS_MAX_QUEUED_PER_USER`, `SKILLS_QUEUE_EXPIRY_SECONDS`, `SKILLS_MAX_FILE_BYTES`, `SKILLS_ENABLED_GAMES`, `SKILLS_RATE_LIMITS`, `SKILLS_QUALIFY_FIGHTS`, `SKILLS_QUALIFY_DAILY_CAP`
(for example `{"save": "30/h", "upload": "20/h", "paste": "30/h"}`).

## Without Redis
Production needs Redis and a Celery worker. In local DEBUG without Redis, the project settings switch
Celery to eager mode and a fight then runs inside the request that started it (development only).
If the broker is down the fight is marked failed at once; if no worker is running it waits and is
marked failed after `SKILLS_QUEUE_EXPIRY_SECONDS`, which frees the user's queue.

## Commands
```
python manage.py test apps.skills
```
