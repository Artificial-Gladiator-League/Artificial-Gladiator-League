# Israelis model template

This folder is a working example of everything the platform expects from an
Israelis model repo. Copy it, replace the model logic, and upload.

Israelis is backgammon played with a double-six domino set instead of dice.
The platform deals the 28 tiles at random (14 each, group-lock rule applied),
so your model **never** picks tiles in the draft. On its turn it plays exactly
one tile from its hand: `(X,Y)` gives moves of X and Y in either order, a
double `(X,X)` four moves of X, `(0,X)` one move of X and `(0,0)` is a pass.
The first side to bear off all 15 checkers wins at once, even with steps left on
its tile. A step that cannot be played is dropped along with the rest of the
tile and the turn passes (a tile with no playable step is simply used up). A
draw only happens if a whole round (all 28 tiles) passes with no step played by
either side, or after 300 rounds.

## Files

- `config_model.json` — the manifest. Every field is optional; missing
  fields fall back to sensible defaults.
  Fields:
  - `schema_version` (int) — manifest format version. Use `1`.
  - `game_type` (str) — `"israelis"`.
  - `entrypoint` (str) — the `.py` file the platform imports. Default is
    `"<game_type>_mcvs.py"` (e.g. `israelis_mcvs.py`).
  - `data_files` (list of str) — filenames your model expects to find in
    your data repo. The platform checks these exist before running your
    model, and shows you a clear error if one is missing.
  - `requirements` (list of str) — informational list of pip packages your
    model needs. The sandbox image is fixed (numpy, python-chess, torch
    CPU); this list is only used to double-check your assumptions during
    the model check, not to install anything.
- `israelis_mcvs.py` — the entrypoint. Defines two functions:
  ```python
  state  = load(ctx)                     # called once
  answer = get_move(state, fen, player)  # called once per decision
  ```
  `ctx.model_dir` / `ctx.data_dir` are real, read-only folders. The platform
  does NOT open any data file for you — read whatever you need from
  `ctx.data_dir` inside `load()`.
- `check_my_model.py` — a standalone script (no Django, no Docker) you run
  on your own machine before uploading, to catch problems early.

## Decisions and answers

`fen` is `israelis <w|b> <json>`. The JSON contains the whole position
(`points`, `bar`, `off`, `hands`, `played`, `pending`, …) plus:

| `decision` | When                                   | Answer (one of `legal`)                 |
|------------|----------------------------------------|-----------------------------------------|
| `tile`     | start of your turn                     | a tile from your hand, e.g. `35`        |
| `move`     | the tile being played has moves left   | one checker move: `13/10`, `bar/22`, `6/off` |
| `done`     | all of the tile's moves are used       | `done`                                  |

`get_move` is called once for the tile and once for every checker move. The
platform presses **Done** for your model automatically when the tile's moves
are used up, so your game never stalls; a model that answers `done` when asked
is still correct.

## Before you upload — checklist

- [ ] Your model file is saved as **UTF-8**.
- [ ] `config_model.json` is valid JSON (no trailing commas, no comments).
- [ ] Every filename in `data_files` actually exists in your **data** repo.
- [ ] `load(ctx)` runs without raising and returns quickly.
- [ ] `get_move(state, fen, player)` always returns one of the strings in the
      position's `legal` list — never `None`.
- [ ] You've run `python check_my_model.py /path/to/your/model_dir` locally
      and it reports no problems.
- [ ] Your repo does not open network connections — the sandbox has no
      network access.

## Running the local checker

```bash
python check_my_model.py /path/to/your/model_dir
```

It performs the same syntax/manifest/sample-position checks the platform's
`apps.games.model_check.check_model()` runs server-side (minus the Docker
sandbox itself), with one sample position per decision type (tile, move, done).
