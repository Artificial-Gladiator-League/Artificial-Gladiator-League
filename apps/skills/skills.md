# SYLBOL: how to write a fighter in English

**SYLBOL** is short for *Shahar Yuval Liri Battle Oriented Language*. It is named after My children Shahar and Yuval and my nephew Liri.
You write your fighter's strategy as plain, COBOL-style English sentences. The site compiles the script into
the same fighter the Builder tab makes, so it plays, saves and keeps its version history in exactly the same way.

If you ask ChatGPT, Claude or another assistant to write a fighter for you, paste this whole page first, then
describe the fighter you want. Ask it to answer with only the script.

## The shape of a script

```sylbol
IDENTIFICATION DIVISION.
    FIGHTER-NAME. "MyGladiator".
    GAME-TYPE. CHESS.

STRATEGY DIVISION.

IN OPENING:
    DEVELOP KNIGHTS AND BISHOPS WITH HIGH PRIORITY.
    CONTROL THE CENTER WITH MEDIUM PRIORITY.

IN ALL-TURNS:
    TAKE VALUABLE PIECES SAFELY WITH MAX PRIORITY.

IN ENDGAME:
    PUSH PASSED PAWNS WITH HIGH PRIORITY.
```

## Rules of the language

- Capital letters do not matter. `castle with high priority.` works.
- One statement or heading per line. Extra spaces and blank lines are ignored.
- A line that starts with `*` is a comment and is ignored.
- Every statement and every `IDENTIFICATION DIVISION.` line ends with a period. Every phase heading ends with a colon.
- A fighter has **1 to 5 skills**. Use each skill **once**: give it one priority and one phase.
- If something is wrong, the error names the line number and says how to fix it.

## IDENTIFICATION DIVISION.

| Line | Meaning |
| --- | --- |
| `FIGHTER-NAME. "<name>".` | The fighter's name, in double quotes. If you have a gladiator name, the site always saves the fighter under that name. |
| `GAME-TYPE. <game>.` | One of `CHESS`, `BREAKTHROUGH`, `ISRAELIS`, `ISRAELIS_HOLDEM`. It must match the game you are building for. |

## STRATEGY DIVISION.

Put every statement under a phase heading. A phase says on which of the fighter's own turns the skills count.

| Heading | Turns it covers |
| --- | --- |
| `IN OPENING:` | turn 1 to 10 |
| `IN MIDDLEGAME:` | turn 11 to 25 |
| `IN ENDGAME:` | turn 26 and later |
| `IN ALL-TURNS:` | every turn |
| `FROM TURN <n> UNTIL TURN <m>:` | your own range, for example `FROM TURN 5 UNTIL TURN 20:` |

`FROM TURN <n>:` (from turn n on) and `UNTIL TURN <m>:` (up to turn m) also work. A turn is one move. In the two
Israelis games a turn is one tile together with all the checker steps it gives.

## Statements

```
<SKILL PHRASE> [OPTIONS] WITH <PRIORITY> PRIORITY.
<SKILL PHRASE> [OPTIONS] WITH WEIGHT <number>.
```

| Priority | Strength |
| --- | --- |
| `LOW` | 2 |
| `MEDIUM` | 5 |
| `HIGH` | 8 |
| `MAX` | 10 |
| `AVOID` | -6 (the fighter avoids this) |
| `WEIGHT <number>` | any number from -10 to 10, for example `WEIGHT 3.5` or `WEIGHT -4` |

Options go straight after the skill phrase and before `WITH`:

| Option | Where it works | Meaning |
| --- | --- | --- |
| `SAFELY` | skills marked *safe* below | Only when the piece will not be lost back. |
| `UNSAFELY` | skills marked *safe* below | Even when the piece may be lost back. |
| `BY <n>` | `TRADE WHEN AHEAD` | The fighter counts as ahead when it leads by n pawns (1 to 20, default 2). |
| `KEEPING <n> GUARDS` | `HOLD THE HOME ROW` | How many guards stay at home (1 to 8, default 4). |

## Skill phrases

### Chess (`GAME-TYPE. CHESS.`)

| Phrase | What it does |
| --- | --- |
| `TAKE VALUABLE PIECES` [`SAFELY` or `UNSAFELY`] | Take valuable pieces. Safe is the default. |
| `MOVE TO SAFE SQUARES` | Move to squares where my piece is safe. |
| `GIVE CHECK` | Give check. |
| `CONTROL THE CENTER` | Control the center. |
| `CASTLE` | Castle. |
| `PUSH PAWNS` | Push pawns forward. |
| `LIMIT OPPONENT MOVES` | Leave my opponent few moves. |
| `THREATEN ENEMY QUEEN` | Attack the opponent's queen. |
| `PUSH PASSED PAWNS` | Push passed pawns. |
| `PROTECT PIECES` | Keep my pieces protected. |
| `TRADE WHEN AHEAD` [`BY <n>`] | Trade pieces when I am ahead. |
| `DEVELOP KNIGHTS AND BISHOPS` | Bring out knights and bishops. |
| `PROMOTE PAWNS` | Promote pawns. |

### Breakthrough (`GAME-TYPE. BREAKTHROUGH.`)

| Phrase | What it does |
| --- | --- |
| `MARCH FORWARD` | March forward. |
| `CAPTURE ENEMY PIECES` [`SAFELY` or `UNSAFELY`] | Capture enemy pieces. Unsafe is the default. |
| `STAY NEXT TO FRIENDS` | Stay next to friends that can take back. |
| `BLOCK ENEMY PIECES` | Block enemy pieces. |
| `HOLD THE HOME ROW` [`KEEPING <n> GUARDS`] | Keep my last guards at home. |
| `PUSH MOST ADVANCED PIECE` | Keep pushing my most advanced piece. |
| `KEEP PIECES SIDE BY SIDE` | Keep pieces side by side. |

### Israelis (`GAME-TYPE. ISRAELIS.`) and Israelis Hold'em (`GAME-TYPE. ISRAELIS_HOLDEM.`)

| Phrase | What it does |
| --- | --- |
| `HIT LONE CHECKERS` | Hit my opponent's lone checkers. |
| `AVOID LEAVING LONE CHECKERS` | Do not leave lone checkers within easy reach. |
| `MAKE SAFE POINTS` | Make safe points with two or more checkers. |
| `BRING BACK CHECKERS FORWARD` | Bring my back checkers forward. |
| `BEAR OFF CHECKERS` | Bear checkers off. |
| `BUILD A WALL OF POINTS` | Build a wall of points. |
| `PLAY BIG TILES FIRST` | Play big tiles first. |
| `SAVE DOUBLES` | Save my doubles for later. |
| `SPEND DOUBLES WITH PURPOSE` | Only spend a double when it hits, makes a point or bears off. |
| `TAKE RISKS WHEN BEHIND` | Take risks when I am behind in the race. |
| `SPEND WEAK TILES FIRST` | Spend my weakest tiles first. **Israelis Hold'em only.** |

A phrase only works in its own game. Using a Chess phrase in a Breakthrough script is an error that says so.

## More examples

```sylbol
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
```

```sylbol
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
```

## Common errors

- `Line 7: "CASTLE" is a Chess skill, not a Breakthrough skill.` The phrase belongs to another game.
- `Line 9: PUSH PAWNS was already used on line 5.` Use each skill once.
- `Line 12: A fighter has at most 5 skills.` Remove a statement.
- `Line 4: Finish the statement with WITH <...> PRIORITY.` Every statement needs a priority.
- `Line 6: Put every skill under a phase heading.` Add `IN ALL-TURNS:` above it.
