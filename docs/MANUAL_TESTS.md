# Manual tests for Skills

Follow these by hand. Each test has **Do this** and **You should see**. Tick the box when it passes.
If something does not match, write down the test number, the page address and what you saw.

## What you need

- A phone and a laptop with two browsers (for example Chrome and Firefox). The second browser is your second person.
- Two real accounts, **Ana** and **Ben**, both signed in on different browsers. Use two email addresses you can read.
- A stopwatch (the one on your phone).
- For tests marked **[PROD-LIKE]**: a staging copy of the site with MySQL, Redis and a real Celery worker
  (see "Production-like setup" at the end). On a laptop with `runserver` the fights run inside the web process,
  so these tests prove nothing there.
- The four games are: **Chess**, **Breakthrough**, **Israelis**, **Israelis Hold'em**. "Each enabled game" means
  all four, unless `SKILLS_ENABLED_GAMES` in `settings.py` was changed.

Page addresses (add them after the site name): `/skills/` My fighters, `/skills/new/` builder, `/skills/arena/` arena,
`/skills/challenges/` My challenges, `/profile/?tab=fighters` My fighters tab on the profile.

Tests that need a production-like setup: **T12 (part B), T13, T14 (part B), T16, T17, T18, T19, T20, T21.**
All the others can be done on a laptop.

---

## A. Visitors

### T1. New visitor on a phone: home page to a saved fighter (do it once per game)

Goal: **under 2 minutes**, no code. Use a private tab, signed out, on the phone. Repeat for
Chess, Breakthrough, Israelis and Israelis Hold'em.

- [ ] Chess  - [ ] Breakthrough  - [ ] Israelis  - [ ] Israelis Hold'em

1. **Do this:** Start the stopwatch. Open the home page.
   **You should see:** "No code: create skills" with a **Build your fighter** button, and "Already have a fighter file?" with **Upload a fighter file**.
2. **Do this:** Tap **Build your fighter**. Pick the game.
   **You should see:** The builder with skill cards. No code is asked. Saving asks you to sign in.
3. **Do this:** Sign in, pick skills, name the fighter and tap **Save fighter**.
   **You should see:** You land on your profile, on **My fighters**. A message says the fighter was saved. **No fight starts.**
4. **Do this:** Open the lobby and start a game against ShiRi with that fighter.
   **You should see:** The fighter plays the moves.
5. **Do this:** Stop the stopwatch.
   **You should see:** Under 2 minutes in total. Write the time here: ______
6. **Do this:** Look at every page you passed.
   **You should see:** No "JSON", "endpoint", "repo" or "hash" on the no-code pages.

### T2. Builder: sliders and change a skill

1. **Do this:** In the builder, turn on 1 skill. Move its slider to the far left and to the far right.
   **You should see:** The sentence next to it changes with the slider, from -10 to 10. You cannot pick more than 5 skills (a clear message tells you).
2. **Do this:** Turn off every skill and tap **Save fighter**.
   **You should see:** A plain message telling you to pick at least one skill. No error page.
3. **Do this:** Open a replay of a challenge. Tap **Change a skill**, change one thing and save.
   **You should see:** The builder keeps your choices. The save is a new version of the same fighter.

### T3. "Make it with your own AI"

1. **Do this:** In the builder, open the **Make it with your own AI** tab. Tap **Copy instructions**.
   **You should see:** The button says it copied. Paste somewhere (Notes): the text lists that game's rules and the exact format, and does not say "JSON".
2. **Do this:** Paste the text into any AI assistant. Add: "Make a fighter called Night Owl that attacks early and plays safe later." Copy its answer.
   **You should see:** An answer with a fighter in it.
3. **Do this:** Paste the whole answer into "Paste its answer here". Tap **Open in the builder**.
   **You should see:** The builder opens with the name and skills filled in, as plain sentences.
4. **Do this:** Paste an answer with extra text before and after it ("Sure! Here is your fighter: ... Hope that helps!"), and one wrapped in a code block (three backticks).
   **You should see:** Both open in the builder. The extra words are ignored.
5. **Do this:** Paste an answer with a made-up skill name, then one with a weight of 50, then plain text with no fighter in it.
   **You should see:** Each time a plain message says what is wrong and how to fix it. The paste box keeps your text.
6. **Do this:** Paste the answer for a different game than the one you are on.
   **You should see:** A message about the game. No crash.

### T4. Upload a .json file

Make four small files on your computer (any text editor): **good.json** (use a fighter file from T3), **big.json**
(the same, with extra text added until it is over 4 KB), **broken.json** (delete the last bracket of good.json), and
**other-game.json** (good.json with the game changed to a game that is switched off, or to a name that does not exist).

1. **Do this:** On the **Upload** tab, drop **good.json** (try both drag-and-drop and the file picker).
   **You should see:** The builder opens with the fighter filled in.
2. **Do this:** Upload **big.json**.
   **You should see:** "That file is too large. A fighter file is under 4 KB. Make sure you picked the fighter file."
3. **Do this:** Upload **broken.json**.
   **You should see:** A message that says the text is not valid and where the problem is (line and column).
4. **Do this:** Upload **other-game.json**.
   **You should see:** A message that the game is not open yet and which games you can choose. Only enabled games are suggested.
5. **Do this:** Upload a picture or a .zip.
   **You should see:** A plain message. No error page.

### T5. Guests

1. **Do this:** Use "Play now" as a guest. Try to open `/skills/new/`, `/skills/` and `/skills/arena/`.
   **You should see:** Guests can read the guide and play Israelis games, but cannot build, save, upload, publish or challenge.

---

## B. Signed in

### T6. Edit, versions, restore, delete

Sign in as Ana. Use any game.

1. **Do this:** Build and save a fighter with 2 skills.
   **You should see:** You land on your profile and a message says it was saved. No fight starts.
2. **Do this:** In My fighters tap **Edit**, change one slider, tap **Save changes**.
   **You should see:** "Saved Alpha as version 2."
3. **Do this:** Tap **Version history**.
   **You should see:** Version 2 marked **Current**, and version 1, each with a date. Open **Read version 1**: it shows the old skills.
4. **Do this:** Tap **Restore this version** on version 1.
   **You should see:** A new version 3 with the skills of version 1. Versions 1 and 2 are unchanged.
5. **Do this:** Open a fight from step 1 (from the match address you noted), then delete the fighter: **Delete**, then **Delete fighter**.
   **You should see:** "Deleted Alpha." Alpha is gone from the list.
6. **Do this:** Open the old fight pages again.
   **You should see:** The old replays still open and play, with Alpha's name.
7. **Do this:** Make a fighter with a name like `<script>alert(1)</script>` or `"><b>x</b>`.
   **You should see:** The name is shown as plain text on every page. No pop-up, no bold.
8. **Do this:** While signed in as Ben, open Ana's edit, delete and history addresses (`/skills/<number>/edit/` and so on).
   **You should see:** "Not found" or "not allowed". Ben cannot see or change Ana's fighter.

---

## C. Two accounts: publish, challenge, share (do it for each enabled game)

Ana uses browser 1, Ben uses browser 2. Repeat T7 for: - [ ] Chess  - [ ] Breakthrough  - [ ] Israelis  - [ ] Israelis Hold'em

### T7. Publish, challenge, results and privacy

1. **Do this:** Ana saves a fighter "Ana-Fighter". Ben saves "Ben-Fighter". Both for the same game.
   **You should see:** Both are **Private. Only you can see it.**
2. **Do this:** Ben taps **Publish to the arena**, then turns **Accepts challenges** on. Leave **Share my skills** off.
   **You should see:** "Published. Everyone can see its name, game and record."
3. **Do this:** Ana opens `/skills/arena/`.
   **You should see:** Ben-Fighter with its name, game and record ("New: no record yet" until it has 3 counted games). **No skills are listed.** The card says the owner keeps the skills private.
4. **Do this:** Ana picks "Ana-Fighter" under "Your fighter" and taps **Challenge**.
   **You should see:** A message that the fight is on its way. Then the replay.
5. **Do this:** Open the replay as Ana.
   **You should see:** Ana's fighter shows its own skill messages. Ben's side says "This fighter keeps its skills private." The result shows.
6. **Do this:** Ben opens `/skills/challenges/` while Ana is **not** online (close her browser).
   **You should see:** The challenge with the result, and **Watch the replay**. Ben sees skill messages for his own moves. Ana's side says "This fighter keeps its skills private."
7. **Do this:** On both replay pages, look for the **other** fighter's skill list, version number or hash (also "View page source" and the Network tab).
   **You should see:** None of them. Your own fighter's details may show; the other fighter's never do.
8. **Do this:** Ben turns **Share my skills** on. Ana reloads the arena and the replay.
   **You should see:** Ben-Fighter's skills are now listed in the arena, and Ana now sees skill messages for Ben's moves.
9. **Do this:** Ben turns **Share my skills** off again.
   **You should see:** Skills hidden again in the arena.
10. **Do this:** Ben taps **Unpublish**. Ana reloads the arena.
    **You should see:** Ben-Fighter is gone from the arena. Ana's old replay still opens. Ana cannot challenge it any more (try an old challenge page: a plain message, no crash).
11. **Do this:** Ben publishes again but turns **Accepts challenges** off.
    **You should see:** It is in the arena but has no **Challenge** button.
12. **Do this:** Ana publishes Ana-Fighter and looks for it in the arena as Ana.
    **You should see:** No **Challenge** button for her own fighter. To check the server too, ask a developer to send a challenge from Ana to Ana's fighter: "You can't challenge your own fighters. Pick someone else's fighter."

### T8. Israelis Hold'em: hidden tiles never leave the server

Do this on top of T7 for Israelis Hold'em. Open the browser's developer tools (F12) **before** you open the page, go to **Network**, tick "Preserve log".

1. **Do this:** Open the fight page for a finished Hold'em challenge as Ana, and play the replay to the end.
   **You should see:** Only the board, the played tiles, and **how many** tiles each side has left. Never the tiles in a hand.
2. **Do this:** In Network, open the request ending in `/status/`. Read the Response. Then use the Network search (Ctrl+Shift+F) for: `private_events`, `draft_log`, `pool`, `locks`, `seed`, `loadout`.
   **You should see:** None of them is found. In the frames, "hands" has numbers (counts), not tile names.
3. **Do this:** On the page, choose "View page source" and search for the same words. Also open each .js file loaded by the page (Sources tab) and search.
   **You should see:** No hidden tiles, deal events or skill lists of the other fighter.
4. **Do this:** Repeat as Ben, and once signed out (the match address is for owners only).
   **You should see:** Same result. Signed out you get a sign-in or "not found" page.

---

## D. Limits

### T9. Rate limits

Defaults: 30 saves/hour, 20 uploads/hour, 30 pastes/hour, 10 challenges/hour, 10 challenges per target fighter/hour, 10 reports/hour. Also: at most 3 fights waiting at once per user. (Ask a developer to lower `SKILLS_RATE_LIMITS` on staging to make this quick.)

1. **Do this:** As Ana, send challenges quickly one after another.
   **You should see:** At most 3 waiting at once: "You already have 3 fights waiting. Wait for one to finish, then try again." (This one is fully proven only in T19.) Later, the "too quickly" message.
3. **Do this:** Save many fighters in a row (change the name each time).
   **You should see:** After about 30 saves: "You are saving too quickly. Wait a few minutes, then save again."
4. **Do this:** Upload files and paste answers many times.
   **You should see:** "You have uploaded a lot of files..." and "You have pasted a lot of answers..." Wrong files count too.
5. **Do this:** Send many challenges to published fighters.
   **You should see:** After about 10: a plain "too fast" message. Challenging one fighter many times stops sooner.
6. **Do this:** After the limits, wait an hour (or ask a developer to clear the cache), then try again.
   **You should see:** It works again.

### T10. A disabled game is offered nowhere

Ask a developer to remove one game (say `chess`) from `SKILLS_ENABLED_GAMES` on staging and restart.

1. **Do this:** Look at: the builder game list, My fighters, the profile **My fighters** tab, the arena, the home page buttons, the "Make it with your own AI" instructions, and the error messages in T4.
   **You should see:** The game is not offered anywhere. The other three still work.
2. **Do this:** Type the address by hand: `/skills/new/?game=chess`, `/skills/chess/instructions.txt`, and open an old fight of that game.
   **You should see:** "This game is not open yet. Choose a game from the list." No crash. (Old replays may stay readable by their owners; write down what you see.)
3. **Do this:** Put the game back and restart.
   **You should see:** Everything is back. Fighters made earlier are still there.

### T11. Record farming

Use Ana and Ben, one published fighter each, both accepting challenges.

1. **Do this:** Ana challenges Ben-Fighter 5 times in a row (wait for each to finish).
   **You should see:** All 5 fights are played and have replays.
2. **Do this:** Look at Ben-Fighter's record in the arena and on Ben's My fighters.
   **You should see:** The record counts only the **first 3** fights between these two fighters in 24 hours. The 4th and 5th do not change it.
3. **Do this:** Look at the arena for a fighter with fewer than 3 counted games.
   **You should see:** "New: no record yet" for others; the owner sees the real record.
4. **Do this:** Ana challenges with a different fighter of hers.
   **You should see:** That pair counts separately. (Known gap: many fighters on two accounts can still add up. It is written in `docs/TODO_before_launch.md`.)

---

## E. Existing parts must work as before

### T12. Skill file upload and choosing a fighter

Part A (laptop) - [ ] Part B **[PROD-LIKE]** (real worker) - [ ]

1. **Do this:** Open your profile, tab **My skill files**. Upload a fighter file for one game (see `static/skills/examples/`).
   **You should see:** The file is accepted and shown as the current file for that game. A file for another game, or a broken file, is refused with a clear message.
2. **Do this:** With both a built fighter and a file for the same game, start a lobby game and a game against ShiRi.
   **You should see:** You choose which fighter plays before the game starts. With only one, it is selected for you. With none, the game cannot start and links to the builder and the upload page.
3. **Do this:** Change the file's skills (upload a new one) and look at your profile.
   **You should see:** The counter for that game starts again at 0. A new name alone does not reset it.

### T13. Ratings, money tournaments and the lobby **[PROD-LIKE]**

1. **Do this:** Play a rated game from the lobby with a fighter. Open the leaderboard.
   **You should see:** Ratings change as before. **Skill fights never change a rating** and never show on the leaderboard.
2. **Do this:** Open `/tournaments/`. Read a money tournament page, the money terms, the prize and payout pages.
   **You should see:** Same rules, text, prizes, payouts and eligibility checks as before. No skill fighter can join.
3. **Do this:** Open `/lobby/` and watch a live game.
   **You should see:** The lobby and live boards work.
4. **Do this:** Ask a developer to run `python manage.py test apps.tournaments --settings=agladiator.settings_test` on the staging code.
   **You should see:** The same failures as before the skills work, and no new ones (the lists are in `docs/TODO_before_launch.md`).

### T14. Report form and Django admin

Part A - [ ]  Part B **[PROD-LIKE]**: the same on the real admin site - [ ]

1. **Do this:** As Ana, open the arena. On Ben-Fighter, open the report form, type a reason, tap **Send report**.
   **You should see:** "Thanks. Staff will look at this name." Reporting the same fighter again: "You already reported this name."
2. **Do this:** Sign in to `/admin/` as staff. Open the skill reports list.
   **You should see:** The report, with the fighter and reason.
3. **Do this:** Select the report. Use **Mark selected reports as handled**.
   **You should see:** It shows as handled.
4. **Do this:** Report again, then use **Unpublish the reported fighters and mark handled**.
   **You should see:** Ben-Fighter leaves the arena.
5. **Do this:** As Ben, open Ben-Fighter's sharing.
   **You should see:** "Staff turned off publishing for this fighter." Ben cannot publish it again.
6. **Do this:** In the admin, select the fighter and use **Let the owners publish the selected fighters again**.
   **You should see:** Ben can publish again.

---

## F. Home page and comfort

### T15. Home page: desktop, phone, light, dark, keyboard, reduced motion, history board

Do each on desktop (about 1280 px wide) **and** on the phone, in light and dark mode.

- [ ] Desktop light  - [ ] Desktop dark  - [ ] Phone light  - [ ] Phone dark

1. **Do this:** Open the home page.
   **You should see:** Nothing overlaps or is cut off. Text is easy to read. Both main buttons are visible without hunting.
2. **Do this:** Look at the game board.
   **You should see:** A replay of a famous chess game. The note says it is a historic game, not a match on this site.
3. **Do this:** Pause and resume the replay.
   **You should see:** The board moves and the pause control works.
4. **Do this:** Keyboard only: press Tab through the whole home page, builder, fight page, My fighters, arena, and the publish switches. Use arrow keys on the replay. Press Enter or Space on switches and buttons.
   **You should see:** A visible focus mark on every control, in a sensible order. Nothing traps you.
5. **Do this:** Turn on "reduce motion" in the operating system. Reload the home page and a fight page.
   **You should see:** Nothing plays by itself. The replay starts only when you press **Play**. The switches do not animate.
7. **Do this:** Open the builder, My fighters, Arena, My challenges and a fight page at desktop width, and at phone width, in dark mode too.
   **You should see:** The same colours, fonts and buttons as the rest of the site.

---

## G. Production-like checks

### T16. Fights finish with a real worker **[PROD-LIKE]**

Part A: a challenge between two accounts. Part B: a game against ShiRi with your own fighter. - [ ] A  - [ ] B

1. **Do this:** On staging with Redis and a running Celery worker, send a challenge (Ana to Ben).
   **You should see:** The fight page shows "Getting ready...", then the replay. The challenge result is visible to both owners.
2. **Do this:** Watch the worker log while you do this.
   **You should see:** The match runs in the worker, not in the web process.
3. **Do this:** Refresh the match page many times, and open it in two tabs while it finishes.
   **You should see:** The record changes **once** per match, not once per refresh.
4. **Do this:** Look at the longest replay you can make (a long chess match). Check it opens fast and the proxy did not break it (open the status request in the Network tab).
   **You should see:** The response is compressed (a `Content-Encoding` header) and the page works.

### T17. Real MySQL: saved data and limits **[PROD-LIKE]**

1. **Do this:** Run `python manage.py migrate` on the staging copy.
   **You should see:** All skills migrations (0001 to 0004) apply with no error.
2. **Do this:** Save a fighter, make a long chess fight, then reload the replay and the history.
   **You should see:** The moves, skill messages and result are all there and in order. Old versions are unchanged.
3. **Do this:** Have Ana start 2 fights at the very same moment (two phones or two tabs, tap together). Her limit is 3, so lower `SKILLS_MAX_QUEUED_PER_USER` to 1 on staging first.
   **You should see:** Only one is accepted. The other says "You already have 1 fights waiting...".
4. **Do this:** With two workers running, have two challenges between the same two fighters finish at the same time (queue them with the worker stopped, then start two workers).
   **You should see:** The record counts them one after the other and respects the limit of 3 per day.

### T18. Worker stopped **[PROD-LIKE]**

1. **Do this:** Stop the Celery worker. Start a fight and a challenge.
   **You should see:** "Getting ready..." first. After the wait time (about a minute) the page says: "The fight didn't finish. Try again." with **Retry** (a challenge shows **Back to the arena**).
2. **Do this:** Start 3 fights while the worker is stopped, wait, then start another.
   **You should see:** After the wait time the stuck fights are marked failed and stop counting against the limit of 3.
3. **Do this:** Start the worker. Start a new fight.
   **You should see:** It finishes normally.

### T19. Two fights at once and the queue limit **[PROD-LIKE]**

1. **Do this:** With the worker running, start 4 fights quickly as one signed-in user.
   **You should see:** At most 3 are accepted at once. The 4th says "You already have 3 fights waiting. Wait for one to finish, then try again." After one finishes, a new one is accepted.
2. **Do this:** Start 21 challenges across several accounts while the worker is stopped (or ask a developer to lower `SKILLS_MAX_QUEUED_CHALLENGES`).
   **You should see:** "A lot of challenges are waiting right now. Try again in a few minutes."

### T20. Rate limits with two web processes **[PROD-LIKE]**

1. **Do this:** Run two web processes. Send fights alternately to each until the guest limit (10 per hour) is hit.
   **You should see:** The limit is shared. It does not reset when the other process answers.

---

## H. Deploy steps

### T21. Before and after each deploy **[PROD-LIKE]**

- [ ] 1. **Do this:** `python manage.py migrate`. **You should see:** skills 0001 to 0004 applied, nothing else changes.
- [ ] 2. **Do this:** `python manage.py collectstatic --no-input`. **You should see:** `css/skills.css`, `css/arena.css` and `js/skills_boards.js`, `skills_builder.js`, `skills_match.js`, `skills_replay_core.js` are copied. **Without this step every page can fail** with "Missing staticfiles manifest entry", because the base page now loads the new files.
- [ ] 3. **Do this:** Restart the web processes and the Celery worker. **You should see:** `celery -A agladiator inspect ping` answers.
- [ ] 4. **Do this:** Open the home page, the builder, a fight page. **You should see:** Styles and scripts load (no 404 or 500 in the Network tab).
- [ ] 5. **Request size cap at the web server.** In Nginx, add a small cap for the skills pages. The site-wide cap is 60 MB (for model uploads), which is far too big for a 4 KB fighter file:
  `location /skills/ { client_max_body_size 64k; ... }` (keep the same proxy settings as the main location).
  **Do this:** Send a 1 MB file to `/skills/upload/` (for example `curl -F file=@big.bin https://staging/skills/upload/`). **You should see:** The server answers "413 Request Entity Too Large" before Django reads it. A normal 4 KB file still works.
- [ ] 6. **The separate `_get_client_ip` fix.** This is **not part of skills** and needs its own change (`apps/users/views.py`, function `_get_client_ip`). It trusts the first `X-Forwarded-For` value, which a visitor can set. After the fix: **Do this:** send a request with `X-Forwarded-For: 1.2.3.4` straight to the site (`curl -H "X-Forwarded-For: 1.2.3.4"`). **You should see:** The address saved or rate-limited is your real address, not `1.2.3.4`. (Skills limits already use `apps.users.guests.client_ip`; set `TRUSTED_PROXY_HEADER` there and check the guest fight limit cannot be dodged by changing that header.)

---

## I. Experimental games: quick pairing and Ishkuka (two browsers)

No accounts needed. Use two browsers that are **logged out** (one on a phone if you can). Before testing a new
deploy, run `python manage.py migrate` and `python manage.py collectstatic`.

### E1. Quick pairing for each game (do it for Israelis, Israelis Hold'em and Ishkuka)

1. **Do this:** In browser 1 open `/games/experimental/` and press **Quick Pairing** under the game.
   **You should see:** A waiting screen with the game name, "10+0 · unrated" and **Cancel**.
2. **Do this:** Press **Cancel**. Then in browser 2 press **Quick Pairing** for the same game.
   **You should see:** Browser 2 waits; nobody is paired with the player who cancelled.
3. **Do this:** In browser 1 press **Quick Pairing** for the same game.
   **You should see:** Both browsers go to the same game, one as White and one as Black, and it starts by itself.
4. **Do this:** Start again, but open the waiting screen in **two tabs** of browser 1.
   **You should see:** The tabs are never paired with each other. When browser 2 joins, one game is made.
5. **Do this:** Wait in browser 1 for one game and in browser 2 for a different game.
   **You should see:** They are never paired.
6. **Do this:** While waiting in browser 1, close the tab. Then queue in browser 2.
   **You should see:** Browser 2 keeps waiting.
7. **Do this:** Wait 30 seconds on the Ishkuka waiting screen.
   **You should see:** No "Play ShiRi instead" button (Israelis and Hold'em do offer it).
8. **Do this:** In Hold'em, open the same game in a third browser through **Spectate**.
   **You should see:** No hand tiles for either player.

- [ ] Passed

### E2. An Ishkuka game

1. **Do this:** Pair two browsers. On White's side press a pawn on e4 to h4.
   **You should see:** Dots on the squares it may go to. After the move, both boards highlight it and the line
   above the board says "Jokers move like a Pawn".
2. **Do this:** Press a few pieces and the icons under the board.
   **You should see:** The piece's name (and, under the board, how it moves). **Rules** opens the rules.
3. **Do this:** Before any of your pieces is captured, look for **Transform Oracle**. After the opponent captures a pawn of yours, press it, then **Cancel**. Press it again.
   **You should see:** No button at first. Then a single choice, Pawn (with two kinds of piece lost, both are offered). The Oracle changes for both players and it is the other side's turn.
4. **Do this:** Get a pawn to the last rank.
   **You should see:** A choice of pieces. A choice that would leave your Queen or Oracle attacked is missing.
5. **Do this:** Reload the page on your turn.
   **You should see:** The same position, the same legal moves and the running clock.
6. **Do this:** Press **Resign** (or close one browser and wait 20 seconds).
   **You should see:** The result, **Experimental games** and **Back to lobby** buttons, and a working replay.
7. **Do this:** Repeat step 1 on a phone.
   **You should see:** The whole 12×12 board without sideways scrolling, and every piece recognisable.

- [ ] Passed

### E3. Challenge a friend (do it for Israelis, Israelis Hold'em and Ishkuka)

Use two logged-out browsers that do not share cookies (for example Chrome and Firefox, or a normal and a private window).

1. **Do this:** In browser 1 open `/games/experimental/`, press **Challenge a friend**, pick **5+1** and press **Create invite link**.
   **You should see:** The link, **Copy link**, **Cancel** and a 10 minute countdown. No board and no tiles. No new row in the lobby.
2. **Do this:** In browser 1 open the link yourself (paste it in the same tab).
   **You should see:** "This is your own link" and the same waiting screen.
3. **Do this:** Open the link in browser 2.
   **You should see:** Both browsers go to the same 5+1 game, one as White and one as Black. In Hold'em each sees only their own tiles.
4. **Do this:** Open the same link in a third browser.
   **You should see:** "This invite link was already used".
5. **Do this:** Make another link, press **Cancel**, then open it in browser 2.
   **You should see:** "This invite was cancelled".
6. **Do this:** Make another link, close browser 1's tab, then open the link in browser 2.
   **You should see:** "Your friend isn't on the waiting page". Open the link again in browser 1, then press **Try again** in browser 2: the game starts.
7. **Do this:** Make another link and wait 10 minutes. Open it in browser 2.
   **You should see:** "This invite link has expired".
8. **Do this:** Open a fresh link while signed in to an account.
   **You should see:** "You're signed in". The link still works for a guest afterwards.

- [ ] Passed

### E4. Ishkuka against ShiRi

1. **Do this:** Logged out, press **Gladiating with ShiRi** under Ishkuka, then **Start Game**.
   **You should see:** The 12×12 board, and ShiRi answering each of your moves within about 5 seconds.
2. **Do this:** Reload the page during the game.
   **You should see:** The same game continues.
3. **Do this:** Sign in and open `/games/shiri/?game=ishkuka`.
   **You should see:** No Ishkuka button. The page offers the usual games.

- [ ] Passed

---

## Production-like setup

- Staging copy of the site with **MySQL** (same version as live), **Redis**, **Celery worker** (`celery -A agladiator worker -l info -c 2`), Nginx and Gunicorn/Daphne as in `DEPLOY.md`.
- Real email sending (for T5), so the activation mail arrives.
- Settings: `DEBUG` off. No eager Celery. Ask a developer to confirm that fights run in the worker (T16).
- Do not point staging at the live database.

## Notes for the developer

- Automated tests: `python manage.py test apps.skills --settings=agladiator.settings_test` takes more than 2 minutes in one process on this laptop. Run it in parts (for example `apps.skills.tests.test_arena apps.skills.tests.test_engine` apart from the others).
- Status of every item here is also in `docs/TODO_before_launch.md`.
