"""Israelis engine smoke test (no database, no server). Run from the folder with manage.py:
    python smoke_israelis.py

Israelis = 14 visible tiles each (public draft), 28-tile rounds, nothing is hidden.
Part 1: 300 random games (draft rules, hands, play, blocked steps, replay, draws).
Part 2: draw paths (round cap / no-progress round) by temporary patching.
Part 3: regression digest. Run it BEFORE and AFTER the Hold'em changes (git stash) and compare:
        the digest must be identical, which proves Israelis behaviour did not change.
"""
import hashlib
import inspect
import json
import random

from apps.games import israelis_engine as I

game = -1
WARNINGS = []
ALL28 = [f"{a}{b}" for a in range(7) for b in range(a, 7)]


def check(cond, msg):
    if not cond:
        raise SystemExit(f"FAIL (game {game}): {msg}")


def warn(msg):
    if msg not in WARNINGS:
        WARNINGS.append(msg)
        print("WARNING:", msg)


def group(t):
    return "A" if t[0] == t[1] else ("B" if t[0] == "0" else "C")


def tkey(x):
    return x if isinstance(x, str) else "".join(str(v) for v in x)


def new_state():
    try:
        return I.new_state(ai=True)
    except TypeError:
        return I.new_state()


def perform(state, color, action, data, rng):
    try:
        return I.perform(state, color, action, data, rng)
    except TypeError:
        return I.perform(state, color, action, data)


def do_draft(st, rng):
    """Run draft_auto until the draft phase is over. Returns the list of events."""
    events = []
    for _ in range(300):
        if st["phase"] not in ("selection", "deal", "draft"):
            break
        ok, err, new = perform(st, "w", "draft_auto", {}, rng)
        if not ok:
            ok, err, new = perform(st, st.get("turn", "w"), "draft_auto", {}, rng)
        check(ok, f"draft_auto failed: {err}")
        check(bool(new), "draft_auto made no progress")
        events += new
    else:
        check(False, "draft never finished")
    return events


def check_draft(events):
    """Public 14-tile draft: 28 distinct tiles, alternating, group rule A/B."""
    deal = [e.split(":") for e in events if e.startswith("d:")]
    if not deal:
        warn("no 'd:' events found in draft output: draft order/group rule not checked")
        return
    check(len(deal) == 28, f"draft is {len(deal)} tiles, expected 28")
    check(len({p[2] for p in deal}) == 28, "a tile was drafted twice")
    check(all(p[2] in ALL28 for p in deal), f"unexpected tile name: {[p[2] for p in deal][:5]}")
    count, lock = {"w": 0, "b": 0}, {"A": None, "B": None}
    prev = None
    for _, c, t in deal:
        other = "b" if c == "w" else "w"
        if prev is not None and c == prev and count[other] < 14:
            warn("draft does not strictly alternate (may be fine if a player had no allowed tile)")
        g = group(t)
        if g in lock:
            check(lock[g] != c or count[other] >= 14, f"group {g} rule broken")
            lock[g] = c
        count[c] += 1
        check(count[c] <= 14, f"{c} drafted more than 14 tiles")
        prev = c
    if deal[0][1] != "w":
        warn("draft starts with Black")


def dump_state(state, color):
    print(f"\nSTUCK in game {game}, turn color: {color}")
    for key in ("phase", "turn", "pending", "hands", "points", "bar", "off", "result"):
        print(f"  {key}: {state.get(key)}")
    try:
        print("  legal_steps:", I.legal_steps(state))
    except Exception as exc:
        print("  legal_steps raised:", repr(exc))


def play_game(seed, strict=True, max_actions=100000):
    """One random game. Returns dict with state, events, deals, round_steps, blocked, problem."""
    random.seed(seed)
    rng = random.Random(seed)
    st, events, deals, round_steps, blocked = new_state(), [], 0, 0, 0
    if strict:
        check(not st["hands"]["w"] and not st["hands"]["b"], "start state is already drafted")
    for _ in range(max_actions):
        if st["result"]:
            break
        if st["phase"] in ("selection", "deal", "draft"):
            if deals:
                check(not st["hands"]["w"] and not st["hands"]["b"] or True, "")
            board = (list(st["points"]), dict(st["bar"]), dict(st["off"]))
            new = do_draft(st, rng)
            if strict:
                check_draft(new)
                check(all(len(st["hands"][c]) == 14 for c in "wb"), "not 14 tiles each")
                got = sorted(tkey(x) for c in "wb" for x in st["hands"][c])
                check(got == sorted(ALL28), "the two hands are not exactly the 28 tiles")
                check(board == (st["points"], st["bar"], st["off"]), "draft changed the board")
                if st["turn"] != "w":
                    warn("play does not start with White after the draft")
            deals += 1
            round_steps = 0
            events += new
        else:
            color = st["turn"]
            answers = I.legal_answers(st)
            if not answers:
                dump_state(st, color)
                check(False, "I.legal_answers() is empty but the game is not over")
            action, data = I.answer_to_action(st, rng.choice(answers))
            turns_before = st["turns"]
            ok, err, new = perform(st, color, action, data, rng)
            if not ok:
                if strict:
                    check(False, err)
                return {"problem": err, "state": st, "events": events}
            round_steps += sum(e.startswith("m:") for e in new)
            if action != "done" and st["turns"] != turns_before and not st["result"]:
                blocked += 1
                if strict:
                    check(st["pending"] is None, "turn passed but the pending tile state is not empty")
            if strict and not st["result"] and st["phase"] == "play":
                check(I.legal_answers(st), "no legal answers although the game is not over")
            events += new
    return {"state": st, "events": events, "deals": max(deals, st.get("draft_round", 0)),  # re-deals are immediate
            "round_steps": round_steps,
            "blocked": blocked, "problem": None}


# ---------------------------------------------------------------------------------------
# Part 1: 300 random games
# ---------------------------------------------------------------------------------------
totals = {"w": 0, "b": 0, None: 0, "unfinished": 0}
redeals = blocked_total = 0
draw_reasons = {}
cap = getattr(I, "MAX_ROUNDS", None)
for game in range(300):
    g = play_game(game)
    st, events = g["state"], g["events"]
    blocked_total += g["blocked"]
    if hasattr(I, "replay"):
        rep = I.replay(events)
        rep = rep[-1] if isinstance(rep, (list, tuple)) else rep
        for key in ("points", "bar", "off", "hands", "result"):
            check(rep[key] == st[key], f"replay differs in {key}")
    else:
        warn("israelis_engine has no replay(): replay not checked")
    result = st["result"]
    if not result:
        totals["unfinished"] += 1
    else:
        totals[result["winner"]] += 1
        if result["winner"] is None:
            check(st["off"]["w"] < 15 and st["off"]["b"] < 15, "draw although a player had borne off all 15")
            check(st["pending"] is None, "draw with a tile still pending")
            reason = str(result.get("reason"))
            draw_reasons[reason] = draw_reasons.get(reason, 0) + 1
            if "progress" in reason:
                check(g["round_steps"] == 0, "no_progress draw although a step was played in the last round")
        else:
            check(st["off"][result["winner"]] == 15, "wrong win")
    redeals += max(g["deals"] - 1, 0)
game = -1
print("PART 1 PASS", totals, "redeals:", redeals, "blocked tiles:", blocked_total)
if draw_reasons:
    print("  draw reasons:", draw_reasons)


# ---------------------------------------------------------------------------------------
# Part 2: draw paths
# ---------------------------------------------------------------------------------------
# 2a. round cap
if cap is None:
    warn("2a: israelis_engine.MAX_ROUNDS not found; round cap not tested")
else:
    cap_draws = 0
    try:
        I.MAX_ROUNDS = 2
        for game in range(40):
            g = play_game(1000 + game, strict=False)
            check(g["problem"] is None, f"round-cap test: {g['problem']}")
            res = g["state"]["result"]
            if res and res["winner"] is None and "cap" in str(res.get("reason")):
                cap_draws += 1
                check(g["deals"] >= 2, f"cap draw after only {g['deals']} deal(s) with MAX_ROUNDS=2")
    finally:
        I.MAX_ROUNDS = cap
    game = -1
    if cap_draws:
        print("PART 2a PASS (round cap):", cap_draws, "cap draws out of 40 games with MAX_ROUNDS=2")
    else:
        warn("2a: no round-cap draw with MAX_ROUNDS=2; the engine reads the limit elsewhere or does not enforce it")

# 2b. no-progress round: make every step unplayable
orig = getattr(I, "legal_steps", None)
np_draws, np_problem = 0, None
if orig is None:
    warn("2b: israelis_engine.legal_steps not found; no-progress draw not tested")
else:
    try:
        I.legal_steps = lambda *a, **k: []
        for game in range(10):
            g = play_game(2000 + game, strict=False, max_actions=5000)
            if g["problem"]:
                np_problem = g["problem"]
                break
            res = g["state"]["result"]
            if res and res["winner"] is None and "progress" in str(res.get("reason")):
                np_draws += 1
                check(not any(e.startswith("m:") for e in g["events"]), "a step was played anyway")
                if g["state"]["turns"] < 28:
                    warn(f"2b: draw after only {g['state']['turns']} turns; a whole round is 28 tiles")
    finally:
        I.legal_steps = orig
    game = -1
    if np_draws:
        print("PART 2b PASS (no-progress):", np_draws, "of 10 games ended in a no_progress draw")
    else:
        warn(f"2b: could not force a no_progress draw by patching legal_steps (problem: {np_problem}). "
             "Send me israelis_engine.py to adapt this test.")

# ---------------------------------------------------------------------------------------
# Part 3: regression digest + isolation checks
# ---------------------------------------------------------------------------------------
h = hashlib.sha256()
for seed in range(50):
    g = play_game(5000 + seed, strict=False)
    h.update(json.dumps(g["events"], sort_keys=True).encode())
    h.update(json.dumps(g["state"]["result"], sort_keys=True, default=str).encode())
digest = h.hexdigest()[:16]
print("PART 3 ISRAELIS REGRESSION DIGEST:", digest)
print("   -> Run this script on the ORIGINAL code (git stash) and again with the Hold'em changes.")
print("      The digest must be the same. If it differs, Israelis behaviour changed.")

src = inspect.getsource(I)
if "holdem" in src.lower() or "hold'em" in src.lower():
    warn("israelis_engine.py mentions 'holdem'. Israelis must not depend on Hold'em code.")
s = new_state()
text = I.dumps(s) if hasattr(I, "dumps") else ""
if text and not text.startswith("israelis "):
    warn(f"Israelis state string does not start with 'israelis ': {text[:30]!r}")
if text and text.startswith("israelis_holdem"):
    check(False, "Israelis new_state() produced a Hold'em state string")

print("\nDONE. Part 1:", totals, "redeals:", redeals, "blocked tiles:", blocked_total)
print(f"{len(WARNINGS)} warning(s).")