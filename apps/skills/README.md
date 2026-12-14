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
| `presets.py` | The sparring bot and the 3 ready fighters per game. |
| `reporting.py`, `management/commands/skills_report.py` | The fun report. |
| `fighters.py` | Saved fighters, versions, soft delete, `can_edit` / `can_delete`, and the publish / accept-challenges / share-skills switches (`set_sharing`), `staff_unpublish`, `report_fighter`. |
| `challenges.py`, `admin.py` | Challenge a published fighter (`challenge`): the rules, the limits, and a match whose two sides each store fighter id, version id, version number, hash and a copy of the skills. The Django admin lists fighters and name reports and can unpublish. |
| `urls.py`, `views.py`, `builder.py`, `aiparse.py`, `ratelimit.py` | The `/skills/` pages: My fighters, the builder (with its AI and upload tabs), edit and delete, plus **Fight now** (`fight/`), the fight and replay page (`match/<id>/`, polled at `match/<id>/status/`), rematch and retry (`match/<id>/again/`) and saving the fighter a guest fought with (`keep/`). `builder.py` turns a fighter into screen cards and a form post back into a fighter; `aiparse.py` finds the fighter inside a pasted AI answer. |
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

## Fights and guests
A fight is started only through `service.start_fight` and is played by the Celery worker; the fight page polls `match_status` every 1.5 s and never shows internal error text. Skill matches live in `SkillMatch` only, so they never touch ratings, `games.Game` or tournaments.
Guests (no account, or a guest account) may use the builder and fight an unsaved fighter. Their fights have no owner and are tied to the browser session; they are limited per IP address (`fight_guest`) and by `SKILLS_MAX_QUEUED_PER_USER`. Saving, editing and deleting need a real account. Guest accounts reach only `skills:new` (GET), `fight`, `match`, `match_status` and `match_again` (see `apps/users/guest_middleware.py`).
A replay opens only for the owner, or for the session that fought it.

## Publishing and challenges
A fighter is private until its owner presses Publish. Published fighters appear on `/skills/arena/` with name, game, owner display name and record (wins, losses, draws). "Accepts challenges" (default off, needs Publish) lets other signed-in users challenge it; `POST /skills/challenge/` queues one match that the worker plays, so the other owner need not be online. Both owners see it under `/skills/challenges/`. Guests cannot publish, challenge or report.

* **Skills stay private unless the owner turns on "Share my skills"** (and the fighter is published). `replay.visible_sides` decides this when a replay is opened, not when the match was played: a side whose skills are private gets no skill cards, no "Turn 14: ... +5 (Take valuable pieces)" lines and no hash in the browser payload; only its winning line shows. Turning sharing off, unpublishing or deleting hides the skills in old replays too.
* **Versions:** each side of a challenge stores `fighter_id`, `version_id`, `version_number`, `sha256`, `owner_id` and a copy of the skills, so a later edit or delete changes nothing. A challenge uses the newest version at the moment it is sent.
* **Record:** `SkillFighter.wins/losses/draws`, separate from ratings. `service.apply_record` adds a finished challenge once, guarded by `SkillMatch.record_applied` (a conditional UPDATE), so a refresh or a task that runs twice adds nothing.
* **Limits:** `challenge` (per user), `challenge_target` (per challenged fighter), `SKILLS_MAX_QUEUED_CHALLENGES` (waiting on the whole site), plus the per-user `SKILLS_MAX_QUEUED_PER_USER`. A challenge is not rematched from the fight page; it is sent again from the arena so every rule and limit applies.
* **Staff:** Django admin, Skill fighters and Skill reports: "Unpublish selected fighters" also sets `publish_blocked`, so the owner cannot publish again until staff allow it.

## Qualification
The skills version of the Hugging Face repo-change cooldown (same idea, separate code). `qualify.is_qualified(version)` returns `(ok, fights done, fights needed, reason)`. **No competition calls it yet.** Locking a version stays in `locks.py`; `qualify.is_qualified_for_entry(lock)` checks the lock first, then the count.

* **Per set of skills:** counts belong to a fighter and `qualify.skills_key` (the game and the normalized skills, without the name). A name-only edit or a restore with the same skills keeps its count; new skills start at 0; an older set keeps its own count. The key normalizes numbers (5 = 5.0), options (left out = default) and skill order (the bot adds up every skill, so order does not change the moves it plays).
* **What counts:** a finished challenge between two different owners that also changed the records (so the pair limit applies). Not guest fights, sparring-bot fights, failed fights or fights between one owner's fighters. Each side is counted on its own, once: `SkillQualifiedFight` is unique per side and match, and `service.apply_record` calls `qualify.count_match` only after it flips `record_applied`.
* **Farming:** at most `SKILLS_QUALIFY_DAILY_CAP` (5) counted fights per fighter and skills in a rolling 24 hours (per side), and the counted fights must be against `SKILLS_QUALIFY_MIN_OPPONENTS` (3) different owners. Owner ids are stored with each fight, so deleting the opponent's fighter changes nothing. `SKILLS_QUALIFY_FIGHTS` is 30, the Hugging Face number copied as a setting.
* **Staff:** Django admin, Skill qualifications: counts, the fight log and past resets. "Reset this count to zero" needs a reason; the staff user and time are stored (`SkillQualificationReset`) and logged. Voided fights still use up the daily cap.
* **Owner:** the builder and edit pages say what saving does, My fighters shows "Qualified" or "7 of 30 fights", version history shows counts.

## User-facing entry points
Views never call `queue_match`, `registry.ai_prompt` or `registry.rule_summary` directly. They use
`service.start_fight`, `service.ai_prompt_for_users` and `service.rule_summary_for_users`, which refuse any
game that is not in `SKILLS_ENABLED_GAMES`. The unguarded versions stay for the engine and tests.

## The gladiator name
Every real account has one permanent gladiator name (`CustomUser.ai_name`, see `apps/users/gladiator.py`).
The service layer, not `validation.py` or the engine, makes every saved fighter carry it:

* `service.enforce_gladiator_name(loadout, user, adopt=False)` fills in a missing name, keeps the same name and
  refuses a different one with a friendly message. It runs before `validate_loadout` on every save path: the
  builder post, edit, pasting an AI answer, uploading a file, restoring a version (`adopt=True`) and keeping a
  guest's fighter (`adopt=True`).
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
`SKILLS_MOVE_LIMITS`, `SKILLS_MATCH_TIMEOUT_SECONDS`, `SKILLS_FIGHT_GRACE_SECONDS` (how long past the match timeout a fight page keeps waiting for a worker, default 40), `SKILLS_MAX_QUEUED_PER_USER`, `SKILLS_QUEUE_EXPIRY_SECONDS`, `SKILLS_MAX_FILE_BYTES`, `SKILLS_ENABLED_GAMES`, `SKILLS_RATE_LIMITS`, `SKILLS_QUALIFY_FIGHTS`, `SKILLS_QUALIFY_DAILY_CAP`, `SKILLS_QUALIFY_MIN_OPPONENTS`
(for example `{"save": "30/h", "upload": "20/h", "paste": "30/h", "fight": "30/h", "fight_guest": "10/h"}`).

## Without Redis
Production needs Redis and a Celery worker. In local DEBUG without Redis, the project settings switch
Celery to eager mode and a fight then runs inside the request that started it (development only).
If the broker is down the fight is marked failed at once; if no worker is running it waits and is
marked failed after `SKILLS_QUEUE_EXPIRY_SECONDS`, which frees the user's queue.

## Commands
```
python manage.py test apps.skills
python manage.py skills_report --sensitivity        # the Phase 1 fun report
```
