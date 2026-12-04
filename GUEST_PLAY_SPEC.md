# Task: instant guest play for Israelis and Israelis Hold'em

A logged-out visitor can, with no sign-up, e-mail or Hugging Face account:
1. Press "Quick Pairing" and play another guest (Human vs Human).
2. Play against ShiRi in person.
Only for `israelis` and `israelis_holdem`. Paths are relative to the folder that contains `manage.py`.

## Most important rule
**Do not change any existing behavior.** Registered users, existing Hugging Face guests (`is_guest` with GUEST_MODE_ENABLED), existing quick pairing (`LobbyConsumer` `queue`), lobby tables, ratings, tournaments, chess and Breakthrough must work exactly as before.
- Add new code in new files where possible. In existing files, only add branches that apply to instant guests or instant games.
- Instant guest play is always on (no setting).
- No refactoring and no unrelated fixes. If you find a bug, report it and leave it.

## Working rules
- Do ONLY the stage I name, then stop.
- Read only the files that stage needs. Never open `user_models/`, `staticfiles/`, virtualenvs or caches.
- Do not write or run tests, servers or `migrate`. I test myself. You may run `makemigrations`. Never edit old migrations.
- End each stage with at most 8 lines: files changed, open problems.

## Names
- Instant guest: a user with `is_guest=True` AND a new field `is_instant_guest=True`.
- Instant game: a `Game` with `is_guest_game=True` AND a new field `is_instant_game=True`.
- Shown to people as `Guest #<serial>`. The username is unique and starts with `guest_`.

## Stage 0: read and report (change no code)
Read `apps/users/{models,signals,guests,guest_middleware,guest_ws,guest_lifecycle,guest_oauth}.py`, `apps/games/{models,views,consumers,shiri_consumer,israelis_family,routing,urls}.py`, the settings, `asgi.py`, `Procfile` and `templates/base.html`.
Report:
- What runs when a user is created or deleted (signals, folders, model rows, e-mails, Hugging Face calls).
- Which user fields are required or unique.
- Every place that updates ratings or stats, and whether `is_guest_game` already excludes it.
- Every place that lists users or games where instant ones would wrongly appear.
- How many server processes run.

## Stage 1: accounts and access
- Add `is_instant_guest` and `is_instant_game`, with new migrations.
- New POST endpoint (CSRF protected): creates an instant guest with an unusable password and logs it in. Reuse the current session's guest if there is one. Never replace a logged-in user.
- Rate limit creation by IP with `rate_allowed` and `client_ip`.
- No model folders, `UserGameModel` rows, downloads, e-mails or Hugging Face calls for instant guests.
- `GuestAccessMiddleware`: instant guests get their OWN allowlist and do not depend on `GUEST_MODE_ENABLED`. Allow only: public information pages, `games:lobby`, `games:game_detail`, `games:spectate`, `games:shiri`, `games:israelis_replay`, `games:game_comments` (GET), `users:logout` and the new endpoints. No profile, upgrade, create, join or cancel.
- `GuestWebSocketGate`: the same split. Instant guests: lobby, game, spectate, shiri, presence and the new pairing socket only.
- Expiry: instant guests are purged by the existing guest purge. Check that it works for an account with no repositories.
- Offer "Leave guest mode" (logout) so the visitor can register or log in.

## Stage 2: who sees what
- `can_view_game`: an instant game is viewable by EVERYONE (anonymous, registered, any guest). An instant guest can view no other games. All other cases stay as they are.
- Ongoing instant games appear in the lobby's Ongoing Games for everyone, including logged-out visitors, with a Spectate button. An instant guest sees only instant games.
- Live lobby updates for instant games go to BOTH groups, `lobby` and `lobby_guest` (added, and removed on every way a game can end).
- Instant games are never rated, and never appear in Open Tables, history, featured boards, leaderboards or existing counters. They cannot be joined through `join_game`.

## Stage 3: quick pairing (guests only)
- New consumer on `ws/instant/`. Do not change `LobbyConsumer._handle_queue`.
- Only instant guests may queue. Refuse registered users and Hugging Face guests on the server, not just in the UI.
- One queue per game type. Fixed time control 10+5.
- A guest can be in one queue or one unfinished instant game at a time. Pairing must be atomic and must never pair a guest with themselves. If more than one process runs, keep the queue in the shared cache, not in memory.
- Remove a guest from the queue on cancel or disconnect.
- On match, create a HUMAN table: `current_fen` = `israelis_engine.STARTING_FEN` or `israelis_holdem_engine.STARTING_FEN` (never `AI_STARTING_FEN`), random colors, `host=None`, `is_guest_game=True`, `is_instant_game=True`.
- Send both players to the game page.
- Instant games start automatically once both players are connected (no "Start Match" button), then appear in the lobby. The existing `draft_auto` flow deals.
- If a matched player never connects within 60 seconds, abort the game.
- The clock is only checked when a client asks, so add a periodic task that finishes instant games where a clock has run out and both players are gone.
- After 30 seconds with no opponent, offer a "Play ShiRi instead" button.

## Stage 4: ShiRi for instant guests
- In `ShiRiConsumer`, for instant guests only, enforce on the server: game type is `israelis` or `israelis_holdem`, and the player is the human (reject `player: "model"`).
- ShiRi thinking time for instant guests is at most 5 seconds.
- Limit concurrent instant-guest ShiRi games with a new setting (default 2) so registered users are not starved. Over the limit, send `start_refused` with a friendly message.
- One ShiRi game per instant guest, even with several tabs.
- ShiRi games stay unsaved and out of the lobby, as today.

## Stage 5: app-like screens
- Lobby, logged-out visitors and instant guests only: a "Play now" card with two games, each with "Quick Pairing" and "Play ShiRi". One tap creates the guest (if needed) and continues. No forms.
- Show a waiting screen with a Cancel button.
- ShiRi page for these visitors: show only the two Israelis games and "You" as player. Hide model options and the "Log in" blocker.
- Game and spectate pages of instant games: show `Guest #<serial>`, "Unrated", no ELO, rank or title badges. After the game: "Play again" and "Back to lobby".
- Works on a phone: no horizontal page scroll, board and tiles usable by touch. Style changes apply only to these screens.
- Do not add an installable app, service worker or app store package.

## Hidden information (Hold'em)
Follow `HOLDEM_SPEC.md`. Spectators and non-players get `viewer=None`. Never send `current_fen`, `move_list`, `d:` events or another player's hand, including through the new socket.

## Final check (when I ask)
By reading code, confirm for each: registered users and Hugging Face guests behave as before; an instant guest cannot reach anything outside the allowlists; no Hold'em hand leaks. List the migrations I need to run.
