"""Hold'em engine smoke test (v2). No database or server. Run from the folder with manage.py:
    python smoke_holdem.py

Part 1: 300 random games (rules, deal, views, replay) + a per-turn hidden-information scan.
Part 2: draw paths (round cap and no-progress round) by temporarily patching the engine.
Part 3: deal randomness (SystemRandom, no seed / client input, 2/2/4 group quotas, uniformity, concurrent deal requests).
"""
import inspect
import json
import random
import re
import threading

from apps.games import israelis_engine as I
from apps.games import israelis_holdem_engine as H

game = -1
WARNINGS = []

ALL28 = [f"{a}{b}" for a in range(7) for b in range(a, 7)]
FORBIDDEN_KEYS = {"pool", "locks", "draft_log", "current_fen", "move_list", "fen"}


def check(cond, msg):
    if not cond:
        raise SystemExit(f"FAIL (game {game}): {msg}")


def warn(msg):
    WARNINGS.append(msg)
    print("WARNING:", msg)


def group(t):
    return "A" if t[0] == t[1] else ("B" if t[0] == "0" else "C")


def tkey(x):
    return x if isinstance(x, str) else "".join(str(v) for v in x)


def tile_forms(t):
    a, b = t[0], t[1]
    return [f'"{t}"', f'"{a}-{b}"', f'"{a},{b}"', f'"({a},{b})"', f"'{t}'"]


def walk_keys(obj):
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield k
            yield from walk_keys(v)
    elif isinstance(obj, (list, tuple)):
        for v in obj:
            yield from walk_keys(v)


QUOTA = {"A": 2, "B": 2, "C": 4}  # tiles per player per deal: 2 Doubles, 2 Zeros, 4 Standard
GROUP_SIZE = {"A": 7, "B": 6, "C": 15}


def check_quota(state, dealt):
    """Every deal gives each player exactly 2 Doubles, 2 Zeros and 4 Standard tiles, 12 stay undealt."""
    held = []
    for c in "wb":
        tiles = [tkey(x) for x in state["hands"][c]]
        got = {g: sum(group(t) == g for t in tiles) for g in QUOTA}
        check(got == QUOTA, f"player {c} was dealt {got}, expected {QUOTA}")
        held += tiles
    check(len(set(held)) == 16, "a tile is in both hands")
    check(set(held) == set(dealt), "hands differ from the dealt tiles")
    undealt = set(ALL28) - set(held)
    left = {g: sum(group(t) == g for t in undealt) for g in QUOTA}
    check(left == {"A": 3, "B": 2, "C": 7}, f"undealt tiles per group wrong: {left}")


def check_deal(events, first="w"):
    deal = [e.split(":") for e in events]
    check(len(deal) == 16 and all(p[0] == "d" for p in deal), "deal is not 16 tiles")
    check(len({p[2] for p in deal}) == 16, "a tile was dealt twice")
    check(all(p[2] in ALL28 for p in deal), f"unexpected tile name in deal events: {[p[2] for p in deal]}")
    got = {"w": {g: 0 for g in QUOTA}, "b": {g: 0 for g in QUOTA}}
    order = (first, "b" if first == "w" else "w")
    for i, (_, c, t) in enumerate(deal):
        check(c == order[i % 2], "deal does not alternate from the starter")
        got[c][group(t)] += 1
    check(got["w"] == QUOTA and got["b"] == QUOTA, f"deal events break the 2/2/4 quotas: {got}")


def check_view(view, viewer):
    for c in "wb":
        if c != viewer:
            check(not view["hands"][c], f"viewer {viewer} can see hand {c}")
    for key in ("pool", "locks", "draft_log"):
        check(key not in view, f"view contains {key}")


def check_leaks(state, dealt):
    """Stricter hidden-information scan, run at the start of every tile turn (nothing selected)."""
    hands = {c: [tkey(x) for x in state["hands"][c]] for c in "wb"}
    undealt = set(ALL28) - dealt
    mover = state["turn"]
    for viewer in ("w", "b", None):
        view = H.view_for(state, viewer)
        blob = json.dumps(view, sort_keys=True, default=str)
        hidden = set(undealt)
        for c in "wb":
            if c != viewer:
                hidden |= set(hands[c])
        for t in sorted(hidden):
            check(not any(f in blob for f in tile_forms(t)), f"viewer {viewer} view contains hidden tile {t}")
        bad = FORBIDDEN_KEYS & set(map(str, walk_keys(view)))
        check(not bad, f"viewer {viewer} view contains forbidden keys {bad}")
        if viewer:
            check(sorted(tkey(x) for x in view["hands"][viewer]) == sorted(hands[viewer]),
                  f"viewer {viewer} does not see exactly their own hand")
        hc = view.get("hand_counts")
        check(hc is not None, "view has no hand_counts")
        check({k: int(v) for k, v in dict(hc).items()} == {"w": len(hands["w"]), "b": len(hands["b"])},
              f"hand_counts wrong: {hc}")
        if viewer != mover:
            check(not view.get("selected"), f"viewer {viewer} (not on turn) gets 'selected'")
            check(not view.get("legal_steps"), f"viewer {viewer} (not on turn) gets legal_steps")
            check(not view.get("can_done"), f"viewer {viewer} (not on turn) gets can_done")
    # model position for the mover
    raw = H.model_position(state)
    text = raw if isinstance(raw, str) else json.dumps(raw, default=str)
    other = "b" if mover == "w" else "w"
    for t in sorted(set(hands[other]) | undealt):
        check(not any(f in text for f in tile_forms(t)), f"model position contains hidden tile {t}")
    check(not re.search(r"\bd:[wb]:", text), "model position contains d: events")
    for word in ('"pool"', '"locks"', '"draft_log"', '"move_list"', "current_fen"):
        check(word not in text, f"model position contains {word}")


def dump_state(state, color):
    print(f"\nSTUCK in game {game}, turn color: {color}")
    for key in ("phase", "turn", "pending", "hands", "points", "bar", "off", "result"):
        print(f"  {key}: {state.get(key)}")
    try:
        print("  legal_steps:", I.legal_steps(state))
    except Exception as exc:  # diagnostic only
        print("  legal_steps raised:", repr(exc))


# ------------------------------------------------------------------------------------------
# Part 1: 300 random games
# ------------------------------------------------------------------------------------------
totals = {"w": 0, "b": 0, None: 0, "unfinished": 0}
redeals = 0
blocked_tiles = 0
draw_reasons = {}
leak_scans = 0
for game in range(300):
    random.seed(game)
    rng = random.Random(game)
    state, events, deals = H.new_state(ai=True), [], 0
    round_steps = 0
    dealt = set()
    check(not state["hands"]["w"] and not state["hands"]["b"], "start state is already dealt")
    for _ in range(100000):
        if state["result"]:
            break
        if state["phase"] in ("selection", "deal"):
            board = (list(state["points"]), dict(state["bar"]), dict(state["off"]))
            ok, err, new = H.perform(state, "w", "draft_auto", {}, rng)
            check(ok, err)
            check_deal(new)
            dealt = {e.split(":")[2] for e in new}
            check_quota(state, dealt)
            check(all(len(state["hands"][c]) == 8 for c in "wb"), "not 8 tiles each")
            check(state["turn"] == "w", "White does not start")
            check(board == (state["points"], state["bar"], state["off"]), "deal changed the board")
            _, _, again = H.perform(state, "w", "draft_auto", {}, rng)
            check(not again, "second deal request dealt again")
            deals += 1
            round_steps = 0
        else:
            color = state["turn"]
            for viewer in ("w", "b", None):
                check_view(H.view_for(state, viewer), viewer)
            check_view(H.loads(H.model_position(state)), color)
            if state["pending"] is None:
                check_leaks(state, dealt)
                leak_scans += 1
            answers = I.legal_answers(state)
            if not answers:
                dump_state(state, color)
                check(False, "I.legal_answers() is empty but the game is not over")
            answer = rng.choice(answers)
            action, data = I.answer_to_action(state, answer)
            turns_before = state["turns"]
            ok, err, new = H.perform(state, color, action, data, rng)
            check(ok, err)
            round_steps += sum(e.startswith("m:") for e in new)
            redeal = [e for e in new if e.startswith("d:")]
            if redeal:  # the next deal follows the last tile at once; the alternate starter is on move
                check_deal(redeal, state["starter"])
                dealt = {e.split(":")[2] for e in redeal}
                check_quota(state, dealt)
                deals += 1
                round_steps = 0
                check(state["turn"] == state["starter"] == "wb"[(deals - 1) % 2], "the alternate side does not start")
            if action != "done" and state["turns"] != turns_before and not state["result"]:
                blocked_tiles += 1
                check(state["pending"] is None, "turn passed but the pending tile state is not empty")
                check(state["turn"] != color or state["phase"] != "play"
                      or any(e.startswith("d:") for e in new),  # a re-deal hands the move to the alternate starter
                      "blocked tile did not pass the turn")
            if not state["result"] and state["phase"] == "play":
                check(I.legal_answers(state), "no legal answers although the game is not over")
        events += new

    replayed = H.replay(events)[-1]
    for key in ("points", "bar", "off", "hands", "result"):
        check(replayed[key] == state[key], f"replay differs in {key}")
    # a replay with viewer=None must show no hands
    check_view(H.view_for(replayed, None), None)
    result = state["result"]
    if not result:
        totals["unfinished"] += 1
    else:
        totals[result["winner"]] += 1
        if result["winner"] is None:
            check(state["off"]["w"] < 15 and state["off"]["b"] < 15,
                  "draw declared although a player had borne off all 15")
            check(state["pending"] is None, "draw with a tile still pending")
            if result["reason"] == "no_progress":
                check(round_steps == 0, "no_progress draw although a step was played in the last round")
            else:
                check(result["reason"] == "round_cap" and deals >= H.E.MAX_ROUNDS, "wrong draw")
            draw_reasons[result["reason"]] = draw_reasons.get(result["reason"], 0) + 1
        else:
            check(state["off"][result["winner"]] == 15, "wrong win")
    redeals += max(deals - 1, 0)

game = -1
print("PART 1 PASS", totals, "redeals:", redeals, "blocked tiles:", blocked_tiles, "leak scans:", leak_scans)


# ------------------------------------------------------------------------------------------
# Part 2: draw paths (engine patched temporarily; everything is restored afterwards)
# ------------------------------------------------------------------------------------------
def run_game(seed, max_actions=200000):
    rng = random.Random(seed)
    st, evs, ndeals, rsteps = H.new_state(ai=True), [], 0, 0
    for _ in range(max_actions):
        if st["result"]:
            break
        if st["phase"] in ("selection", "deal"):
            ok, err, new = H.perform(st, "w", "draft_auto", {}, rng)
            check(ok, err)
            ndeals += 1
            rsteps = 0
        else:
            color = st["turn"]
            answers = I.legal_answers(st)
            if answers:
                action, data = I.answer_to_action(st, rng.choice(answers))
            else:
                action, data = "done", {}
            ok, err, new = H.perform(st, color, action, data, rng)
            if not ok:
                return None, evs, ndeals, rsteps, f"stuck: {err}"
            rsteps += sum(e.startswith("m:") for e in new)
            if any(e.startswith("d:") for e in new):  # the re-deal follows the last tile at once
                ndeals += 1
                rsteps = 0
        evs += new
    return st, evs, ndeals, rsteps, None


# 2a. Round cap: lower MAX_ROUNDS to 2 so that games hit the cap quickly.
orig_cap = H.E.MAX_ROUNDS
cap_draws = 0
try:
    H.E.MAX_ROUNDS = 2
    for game in range(40):
        st, evs, nd, rs, problem = run_game(1000 + game)
        check(problem is None and st is not None, f"round-cap test: {problem}")
        res = st["result"]
        if res and res["winner"] is None and res["reason"] == "round_cap":
            cap_draws += 1
            check(nd >= 2, f"round cap draw after only {nd} deal(s) with MAX_ROUNDS=2")
            check(st["off"]["w"] < 15 and st["off"]["b"] < 15, "cap draw although someone had borne off all 15")
finally:
    H.E.MAX_ROUNDS = orig_cap
game = -1
if cap_draws:
    print("PART 2a PASS (round cap):", cap_draws, "cap draws out of 40 games with MAX_ROUNDS=2")
else:
    warn("2a: no round_cap draw with MAX_ROUNDS=2. Either the engine reads the limit from somewhere else "
         "than H.E.MAX_ROUNDS at run time, or the cap is not enforced. Check this by hand.")

# 2b. No-progress round: make every step unplayable, so every tile is used up without a move.
patched = []
for mod in (I, H, getattr(H, "E", None)):
    if mod is not None and hasattr(mod, "legal_steps") and callable(mod.legal_steps):
        patched.append((mod, mod.legal_steps))
np_draws, np_problem = 0, None
try:
    for mod, _ in patched:
        mod.legal_steps = lambda *a, **k: []
    for game in range(10):
        st, evs, nd, rs, problem = run_game(2000 + game, max_actions=5000)
        if problem:
            np_problem = problem
            break
        res = st["result"] if st else None
        if res and res["winner"] is None and res["reason"] == "no_progress":
            np_draws += 1
            check(not any(e.startswith("m:") for e in evs), "no_progress test: a step was played anyway")
            check(rs == 0, "no_progress draw although steps were played in the last round")
            if st["turns"] < 16:
                warn(f"2b: draw after only {st['turns']} turns; a whole round should be 16 tiles")
finally:
    for mod, fn in patched:
        mod.legal_steps = fn
game = -1
if np_draws:
    print("PART 2b PASS (no-progress):", np_draws, "of 10 games ended in a no_progress draw")
else:
    warn("2b: could not force a no_progress draw by patching legal_steps "
         f"(patched in {len(patched)} module(s); problem: {np_problem}). "
         "The engine probably decides 'no playable step' in another function. Send me the engine to adapt it.")

# ------------------------------------------------------------------------------------------
# Part 3: deal randomness
# ------------------------------------------------------------------------------------------
def deal_no_rng(state, data=None):
    data = data or {}
    try:
        return H.perform(state, "w", "draft_auto", data)
    except TypeError:
        return H.perform(state, "w", "draft_auto", data, None)


src = inspect.getsource(H)
if "SystemRandom" not in src:
    warn("3: 'SystemRandom' not found in israelis_holdem_engine.py. If the live deal is done in another "
         "module, check that one; the spec requires SystemRandom.")
if re.search(r"random\.seed\(", src):
    warn("3: random.seed( found in israelis_holdem_engine.py. A seeded generator is predictable.")

# 3a. Fresh states are undealt and do not share a deal.
a, b = H.new_state(ai=True), H.new_state(ai=True)
check(not a["hands"]["w"] and not b["hands"]["w"], "new_state() is already dealt")

# 3b. With NO rng passed and the global random seeded identically, deals must still differ.
seen = set()
for i in range(400):
    random.seed(0)
    st = H.new_state(ai=True)
    ok, err, new = deal_no_rng(st)
    check(ok, f"deal without rng failed: {err}")
    seen.add(tuple(tkey(x) for x in st["hands"]["w"]) + ("|",) + tuple(tkey(x) for x in st["hands"]["b"]))
check(len(seen) >= 399,
      f"only {len(seen)} different deals out of 400 with an identical global seed: the deal is NOT using SystemRandom")
print("PART 3b PASS: 400 unseeded deals,", len(seen), "different")

# 3c. A client cannot steer the deal (tiles, seed, events in data are ignored or rejected).
seen = set()
for i in range(50):
    random.seed(0)
    st = H.new_state(ai=True)
    ok, err, new = deal_no_rng(st, {"seed": 1, "rng": 1, "tiles": ["00", "11"], "events": ["d:w:00"],
                                    "hands": {"w": ["00"], "b": ["11"]}})
    if ok:
        check(len(new) == 16, "deal with client data did not produce 16 tiles")
        seen.add(tuple(tkey(x) for x in st["hands"]["w"]))
check(len(seen) != 1, "client data seems to control the deal (identical hands every time)")
print("PART 3c PASS: client-supplied seed/tiles/events do not control the deal")

# 3d. Quotas and uniformity: every deal gives each player 2 Doubles, 2 Zeros and 4 Standard tiles,
# and within a group every tile is equally likely to land in White's hand (2/7, 2/6, 4/15).
N = 5600
white_counts = {t: 0 for t in ALL28}
for i in range(N):
    st = H.new_state(ai=True)
    ok, err, new = deal_no_rng(st)
    check(ok, f"deal without rng failed: {err}")
    check_quota(st, {e.split(":")[2] for e in new})
    for t in st["hands"]["w"]:
        white_counts[tkey(t)] += 1
chi2 = 0.0
for t, c in white_counts.items():
    p = QUOTA[group(t)] / GROUP_SIZE[group(t)]
    chi2 += (c - N * p) ** 2 / (N * p * (1 - p))
check(chi2 < 60, f"White's hand is not uniform within the groups (chi2={chi2:.1f}, limit 60, 28 dof)")
print(f"PART 3d PASS: {N} deals all 2/2/4, per-group uniform (chi2={chi2:.1f})")

# 3e. Concurrent draft_auto on the same state object (engine level; the real lock is in the view/consumer).
bad_trials = 0
for trial in range(60):
    st = H.new_state(ai=True)
    out, errors = [], []
    barrier = threading.Barrier(8)

    def worker():
        try:
            barrier.wait()
            out.append(deal_no_rng(st))
        except Exception as exc:  # noqa
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    total_d = sum(len(o[2]) for o in out if o and o[0] and o[2])
    if errors or total_d != 16 or any(len(st["hands"][c]) != 8 for c in "wb"):
        bad_trials += 1
if bad_trials:
    warn(f"3e: {bad_trials}/60 concurrent-deal trials were not exactly one clean deal. The engine function "
         "itself is not thread-safe; make sure the caller holds a lock (select_for_update / game lock) "
         "around draft_auto, and test it with two browser tabs.")
else:
    print("PART 3e PASS: 8 simultaneous draft_auto calls produced exactly one deal (60 trials)")

# ------------------------------------------------------------------------------------------
# Part 4: ShiRi samples the opponent's hidden hand with the same 2/2/4 quotas
# ------------------------------------------------------------------------------------------
from apps.shiri.rules.israelis_holdem_rules import IsraelisHoldemRules  # noqa: E402

rules, rng4, worlds = IsraelisHoldemRules(), random.Random(4), 0
for game in range(60):
    st = H.new_state(ai=True)
    H.draft_auto(st, rng4)
    for _ in range(rng4.randrange(0, 15)):  # play a few tiles so some opponent tiles are already played
        if st["result"] or st["phase"] != "play":
            break
        action, data = I.answer_to_action(st, rng4.choice(I.legal_answers(st)))
        H.perform(st, st["turn"], action, data, rng4)
    if st["phase"] != "play" or st["pending"] or st["result"]:
        continue
    me, opp = st["turn"], "b" if st["turn"] == "w" else "w"
    hidden = rules.state_from(H.view_for(st, me))
    played_opp = [p["tile"] for p in st["played"] if p["player"] == opp]
    for _ in range(20):
        hand = [tkey(t) for t in hidden.sample_world(rng4).s["hands"][opp]]
        check(len(hand) == len(st["hands"][opp]), "sampled hand has the wrong size")
        check(not set(hand) & (set(tkey(t) for t in st["hands"][me]) | {p["tile"] for p in st["played"]}),
              "sampled hand holds a tile that is seen")
        got = {g: sum(group(t) == g for t in hand + played_opp) for g in QUOTA}
        check(got == QUOTA, f"sampled opponent hand breaks the 2/2/4 quotas: {got}")
        worlds += 1
game = -1
print(f"PART 4 PASS: {worlds} sampled worlds respect the 2/2/4 quotas")

# ------------------------------------------------------------------------------------------
print("\nDONE. Part 1:", totals, "redeals:", redeals, "blocked tiles:", blocked_tiles)
if draw_reasons:
    print("Draw reasons in part 1:", draw_reasons)
games_done = 300 - totals["unfinished"]
if games_done and totals[None] / games_done > 0.5:
    warn(f"{totals[None]} of {games_done} games ended in a draw. Draws should be rare.")
if not redeals:
    warn("no game reached a second deal, so reshuffle was not tested.")
if not blocked_tiles:
    warn("no tile was blocked mid-way, so the dropped-steps rule was not tested.")
print(f"{len(WARNINGS)} warning(s).")