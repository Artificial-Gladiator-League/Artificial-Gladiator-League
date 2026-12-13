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

### T1. New visitor on a phone: home page to a finished match (do it once per game)

Goal: **under 2 minutes**, no code, no Hugging Face. Use a private tab, signed out, on the phone. Repeat for
Chess, Breakthrough, Israelis and Israelis Hold'em.

- [ ] Chess  - [ ] Breakthrough  - [ ] Israelis  - [ ] Israelis Hold'em

1. **Do this:** Start the stopwatch. Open the home page.
   **You should see:** "No code: create skills" with a **Build your fighter** button, and "For coders: upload a model" with **Upload a Hugging Face model**.
2. **Do this:** Tap **Build your fighter**. Pick the game.
   **You should see:** The builder with ready-made fighters and skill cards. No code and no sign-in is asked yet.
3. **Do this:** Pick a ready-made fighter (or tick a skill and move its slider). Tap **Fight now**.
   **You should see:** "Getting ready...", then the replay page with a board.
4. **Do this:** Tap **Play**. Watch until the end.
   **You should see:** Moves on the board, messages like "Turn 14: Queen Hunter +5", and a result at the end. After the last move, **Rematch** and **Change a skill** appear.
5. **Do this:** Stop the stopwatch.
   **You should see:** Under 2 minutes in total. Write the time here: ______
6. **Do this:** Look at every page you passed.
   **You should see:** No "JSON", "endpoint", "repo" or "hash". Nothing asks for a Hugging Face account.

### T2. Builder: sliders, rematch and change a skill

1. **Do this:** In the builder, turn on 1 skill. Move its slider to the far left and to the far right.
   **You should see:** The sentence next to it changes with the slider, from -10 to 10. You cannot pick more than 5 skills (a clear message tells you).
2. **Do this:** Turn off every skill and tap **Fight now**.
   **You should see:** A plain message telling you to pick at least one skill. No error page.
3. **Do this:** Finish a fight. Tap **Change a skill**, change one thing, fight again. Then tap **Rematch**.
   **You should see:** The builder keeps your choices. The rematch starts a new fight with the same fighters.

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

### T5. Guest: try a fight, then sign up and keep the fighter

Use a private tab on the laptop, signed out. Use an email address you can read.

1. **Do this:** Open `/skills/new/`. Build a fighter. Tap **Fight now**.
   **You should see:** The fight and the replay work without signing in.
2. **Do this:** Tap **Save fighter** (or **Sign in to save**) before signing up.
   **You should see:** You are asked to sign in or sign up. Nothing is saved yet.
3. **Do this:** On the fight page, tap **Sign up free**. Fill in the form.
   **You should see:** A page saying an email was sent.
4. **Do this:** Open the email. Click the activation link **in the same browser**.
   **You should see:** The account is active.
5. **Do this:** Sign in. Open `/skills/`.
   **You should see:** A button **Save <your fighter's name>**. Tap it.
6. **Do this:** Check My fighters.
   **You should see:** The fighter is listed with its skills.
7. **Do this:** Repeat steps 1 to 5, but open the activation link in a **different browser** than the one where you built the fighter.
   **You should see:** The account works, but the fighter may not be offered (it waited in the first browser). Write down what you see.
7. **Do this:** As a guest, try to open `/skills/` and `/skills/arena/`.
   **You should see:** Guests can build and fight, but cannot save, edit, delete, publish or challenge.

---

## B. Signed in

### T6. Edit, versions, restore, delete

Sign in as Ana. Use any game.

1. **Do this:** Build and save a fighter named "Alpha" with 2 skills. Tap **Fight now** and let it finish.
   **You should see:** "Saved Alpha. Here is its first fight."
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

Defaults: 30 saves/hour, 20 uploads/hour, 30 pastes/hour, 30 fights/hour for an account, 10 fights/hour for a guest on one internet address, 10 challenges/hour, 10 challenges per target fighter/hour, 10 reports/hour. Also: at most 3 fights waiting at once per user. (Ask a developer to lower `SKILLS_RATE_LIMITS` on staging to make this quick.)

1. **Do this:** As a guest (private tab), tap **Fight now** again and again, until it stops.
   **You should see:** After about 10 fights: "You are starting fights too quickly. Wait a few minutes, then try again." No error page.
2. **Do this:** As Ana, start fights quickly one after another.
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

### T12. Hugging Face upload

Part A (laptop) - [ ] Part B **[PROD-LIKE]** (real download, real worker) - [ ]

1. **Do this:** Open `/how-to-upload/`, then your profile, tab **Gladiator**. Pick a game. Enter your Hugging Face model name and data name. Tap **Save and check**.
   **You should see:** The same steps and messages as before the skills work. The model is checked and shown as ready.
2. **Do this:** Join a game or tournament with that model.
   **You should see:** It plays as before.
3. **Do this:** Check the home page link **Upload a Hugging Face model**.
   **You should see:** It opens the how-to-upload page.

### T13. Ratings, money tournaments and the lobby **[PROD-LIKE]**

1. **Do this:** Play a rated game from the lobby with a model. Open the leaderboard.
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

### T15. Home page: desktop, phone, light, dark, keyboard, reduced motion, recorded match

Do each on desktop (about 1280 px wide) **and** on the phone, in light and dark mode.

- [ ] Desktop light  - [ ] Desktop dark  - [ ] Phone light  - [ ] Phone dark

1. **Do this:** Open the home page.
   **You should see:** Nothing overlaps or is cut off. Text is easy to read. Both main buttons are visible without hunting.
2. **Do this:** Look at the game board.
   **You should see:** A recorded chess match, Berserker vs Fortress. The note says it was played once and saved, not live.
3. **Do this:** Tap **Play**, then pause, then loop.
   **You should see:** The board moves, skill cards light up when they fire, and the controls work.
4. **Do this:** Keyboard only: press Tab through the whole home page, builder, fight page, My fighters, arena, and the publish switches. Use arrow keys on the replay. Press Enter or Space on switches and buttons.
   **You should see:** A visible focus mark on every control, in a sensible order. Nothing traps you.
5. **Do this:** Turn on "reduce motion" in the operating system. Reload the home page and a fight page.
   **You should see:** Nothing plays by itself. The replay starts only when you press **Play**. The switches do not animate.
6. **Do this:** Delete or rename `apps/core/data/home_match.json` on a test copy and reload.
   **You should see:** The older board shows. No error. Put the file back.
7. **Do this:** Open the builder, My fighters, Arena, My challenges and a fight page at desktop width, and at phone width, in dark mode too.
   **You should see:** The same colours, fonts and buttons as the rest of the site.

---

## G. Production-like checks

### T16. Fights finish with a real worker **[PROD-LIKE]**

Part A: **Fight now** with your own fighter. Part B: a challenge between two accounts. - [ ] A  - [ ] B

1. **Do this:** On staging with Redis and a running Celery worker, start a fight, then a challenge (Ana to Ben).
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

## Production-like setup

- Staging copy of the site with **MySQL** (same version as live), **Redis**, **Celery worker** (`celery -A agladiator worker -l info -c 2`), Nginx and Gunicorn/Daphne as in `DEPLOY.md`.
- Real email sending (for T5), so the activation mail arrives.
- Settings: `DEBUG` off. No eager Celery. Ask a developer to confirm that fights run in the worker (T16).
- Do not point staging at the live database.

## Notes for the developer

- Automated tests: `python manage.py test apps.skills --settings=agladiator.settings_test` takes more than 2 minutes in one process on this laptop. Run it in parts (for example `apps.skills.tests.test_arena apps.skills.tests.test_engine` apart from the others).
- Status of every item here is also in `docs/TODO_before_launch.md`.
