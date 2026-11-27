#!/usr/bin/env python3
"""
check_my_model.py — standalone, no-Django, no-Docker local checker (Israelis Hold'em).

Run this on your own machine BEFORE uploading, to catch problems early:

    python check_my_model.py /path/to/your/model_dir [--data-dir /path/to/data]

It mirrors (a subset of) apps.games.model_check.check_model():
  1. UTF-8/syntax check of your entrypoint file(s) (compiled, not executed,
     for this first pass).
  2. config_model.json field validation.
  3. Imports your model IN THIS PROCESS (unlike the platform, which always
     runs your code in an isolated Docker sandbox) and calls load() +
     get_move() for 3 sample positions (one per decision: tile, move, done),
     checking every returned answer is one of the position's legal answers.

The sample positions have exactly the format the platform sends in a real game:
only YOUR hand is in "hands" (the opponent's list is empty, only "hand_counts"
says how many tiles they hold) and nothing about the undealt tiles.

This script intentionally has NO Django/platform dependencies so you can
run it standalone. It is NOT a substitute for the platform's own sandboxed
check — it's a fast, local way to catch mistakes before you upload.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from pathlib import Path

_ENCODINGS = ("utf-8-sig", "cp1255", "cp1252", "latin-1")


def _decode_bytes(data: bytes) -> str:
    for enc in _ENCODINGS:
        try:
            return data.decode(enc)
        except UnicodeDecodeError:
            continue
    return data.decode("latin-1", errors="replace")


def _load_manifest(model_dir: Path) -> tuple[dict, list[str]]:
    cfg_path = model_dir / "config_model.json"
    if not cfg_path.exists():
        return {}, []
    try:
        manifest = json.loads(_decode_bytes(cfg_path.read_bytes()))
    except Exception as exc:
        return {}, [f"config_model.json is not valid JSON: {exc}"]
    if not isinstance(manifest, dict):
        return {}, ["config_model.json must contain a JSON object"]
    return manifest, []


def _check_manifest_fields(manifest: dict, model_dir: Path, data_dir: Path | None) -> list[str]:
    problems = []
    if "schema_version" in manifest and not isinstance(manifest["schema_version"], int):
        problems.append("manifest field 'schema_version' must be an integer")
    for field in ("modules", "data_files", "requirements"):
        if field in manifest and not isinstance(manifest[field], list):
            problems.append(f"manifest field '{field}' must be a list of strings")
    entrypoint = manifest.get("entrypoint")
    if entrypoint is not None:
        if not isinstance(entrypoint, str):
            problems.append("manifest field 'entrypoint' must be a string")
        elif not (model_dir / entrypoint).exists():
            problems.append(f"entrypoint '{entrypoint}' does not exist")
    for fname in manifest.get("data_files") or []:
        if not isinstance(fname, str):
            continue
        if data_dir is None or not (data_dir / fname).exists():
            problems.append(f"data file '{fname}' listed in config_model.json was not found")
    return problems


def _entrypoint_files(manifest: dict, model_dir: Path, game_type: str) -> list[Path]:
    modules = manifest.get("modules")
    if modules:
        names = [m for m in modules if isinstance(m, str)]
    else:
        entrypoint = manifest.get("entrypoint")
        if isinstance(entrypoint, str):
            names = [entrypoint]
        else:
            default = f"{game_type or 'israelis_holdem'}_mcvs.py"
            names = [default] if (model_dir / default).exists() else [
                p.name for p in sorted(model_dir.glob("*.py")) if not p.name.startswith("_agl_")
            ]
    return [model_dir / n for n in names]


def _check_syntax(files: list[Path]) -> list[str]:
    problems = []
    existing = [f for f in files if f.exists()]
    if not existing:
        problems.append("no .py model file found")
        return problems
    for f in existing:
        text = _decode_bytes(f.read_bytes())
        try:
            compile(text, f.name, "exec", dont_inherit=True)
        except SyntaxError as exc:
            problems.append(f"'{f.name}' has a syntax error: {exc}")
    return problems


def _import_module(files: list[Path]):
    module = None
    for f in files:
        if not f.exists():
            continue
        mod_name = f.stem
        spec = importlib.util.spec_from_file_location(mod_name, str(f))
        mod = importlib.util.module_from_spec(spec)
        sys.modules[mod_name] = mod
        spec.loader.exec_module(mod)
        module = mod
    return module


class _Context:
    def __init__(self, model_dir, data_dir, game_type):
        self.model_dir = model_dir
        self.data_dir = data_dir
        self.game_type = game_type


def _israelis_holdem_sample_positions():
    # One position per decision type ("tile", "move", "done"), generated by the platform's
    # rules engine in the real redacted format - the same positions the platform's sandboxed
    # model check uses.
    return list(_SAMPLES)


def _israelis_holdem_is_legal(fen, answer):
    # The position string carries its own legal answers: "israelis_holdem <w|b> <json>".
    try:
        data = json.loads(fen.split(" ", 2)[2])
    except Exception:
        return False
    return isinstance(answer, str) and answer.strip() in data.get("legal", [])


def _sample_positions(game_type):
    return _israelis_holdem_sample_positions()


def _is_legal(game_type, fen, uci):
    return _israelis_holdem_is_legal(fen, uci)


_SAMPLES = [
    (
        "israelis_holdem w {\"v\":1,\"game\":\"israelis_holdem\",\"ai\":true,\"phase\":\"play\",\"turn\":\"w\",\"points\":[0,-2,0,0,0,0,5,0,3,0,0,0,-5,5,0,0,0,-3,0,-5,0,0,0,0,2],\"bar\":{\"w\":0,\"b\":0},\"off\":{\"w\":0,\"b\":0},\"hands\":{\"w\":[\"04\",\"06\",\"22\",\"24\",\"36\",\"55\",\"56\",\"66\"],\"b\":[]},\"hand_counts\":{\"w\":8,\"b\":8},\"deal\":1,\"deal_size\":16,\"played\":[],\"pending\":null,\"legal_steps\":[],\"can_done\":false,\"pips\":{\"w\":167,\"b\":167},\"turns\":0,\"result\":null,\"decision\":\"tile\",\"legal\":[\"04\",\"06\",\"22\",\"24\",\"36\",\"55\",\"56\",\"66\"]}",
        "w"
    ),
    (
        "israelis_holdem w {\"v\":1,\"game\":\"israelis_holdem\",\"ai\":true,\"phase\":\"play\",\"turn\":\"w\",\"points\":[0,-2,0,0,0,0,5,0,3,0,0,0,-5,5,0,0,0,-3,0,-5,0,0,0,0,2],\"bar\":{\"w\":0,\"b\":0},\"off\":{\"w\":0,\"b\":0},\"hands\":{\"w\":[\"04\",\"06\",\"22\",\"36\",\"55\",\"56\",\"66\"],\"b\":[]},\"hand_counts\":{\"w\":7,\"b\":8},\"deal\":1,\"deal_size\":16,\"played\":[{\"player\":\"w\",\"tile\":\"24\"}],\"pending\":{\"tile\":\"24\",\"dice\":[2,4],\"steps\":[]},\"legal_steps\":[{\"from\":6,\"to\":4,\"die\":2},{\"from\":8,\"to\":6,\"die\":2},{\"from\":13,\"to\":11,\"die\":2},{\"from\":24,\"to\":22,\"die\":2},{\"from\":6,\"to\":2,\"die\":4},{\"from\":8,\"to\":4,\"die\":4},{\"from\":13,\"to\":9,\"die\":4},{\"from\":24,\"to\":20,\"die\":4}],\"can_done\":false,\"pips\":{\"w\":167,\"b\":167},\"turns\":0,\"result\":null,\"decision\":\"move\",\"legal\":[\"6/4\",\"8/6\",\"13/11\",\"24/22\",\"6/2\",\"8/4\",\"13/9\",\"24/20\"]}",
        "w"
    ),
    (
        "israelis_holdem w {\"v\":1,\"game\":\"israelis_holdem\",\"ai\":true,\"phase\":\"play\",\"turn\":\"w\",\"points\":[0,-2,1,0,1,0,3,0,3,0,0,0,-5,5,0,0,0,-3,0,-5,0,0,0,0,2],\"bar\":{\"w\":0,\"b\":0},\"off\":{\"w\":0,\"b\":0},\"hands\":{\"w\":[\"04\",\"06\",\"22\",\"36\",\"55\",\"56\",\"66\"],\"b\":[]},\"hand_counts\":{\"w\":7,\"b\":8},\"deal\":1,\"deal_size\":16,\"played\":[{\"player\":\"w\",\"tile\":\"24\"}],\"pending\":{\"tile\":\"24\",\"dice\":[],\"steps\":[{\"from\":6,\"to\":4,\"die\":2,\"hit\":false},{\"from\":6,\"to\":2,\"die\":4,\"hit\":false}]},\"legal_steps\":[],\"can_done\":true,\"pips\":{\"w\":161,\"b\":167},\"turns\":0,\"result\":null,\"decision\":\"done\",\"legal\":[\"done\"]}",
        "w"
    )
]


def check_model(model_dir: Path, data_dir: Path | None, game_type: str) -> list[str]:
    manifest, problems = _load_manifest(model_dir)
    problems += _check_manifest_fields(manifest, model_dir, data_dir)

    files = _entrypoint_files(manifest, model_dir, game_type)
    problems += _check_syntax(files)
    if problems:
        return problems

    try:
        module = _import_module(files)
    except Exception as exc:
        return [f"module import failed: {exc}"]
    if module is None:
        return ["no model module found"]

    is_new_style = hasattr(module, "load")
    state = None
    if is_new_style:
        try:
            state = module.load(_Context(model_dir, data_dir, game_type))
        except Exception as exc:
            return [f"load(ctx) raised an exception: {exc}"]
    elif not (hasattr(module, "get_move") or hasattr(module, "UCTSearcher") or hasattr(module, "predict")):
        return ["module has no load/get_move, get_move, UCTSearcher, or predict entrypoint"]

    for i, (fen, player) in enumerate(_sample_positions(game_type), start=1):
        try:
            if is_new_style:
                move = module.get_move(state, fen, player)
            elif hasattr(module, "get_move"):
                move = module.get_move(fen, player, zone_db=None)
            elif hasattr(module, "UCTSearcher"):
                move = module.UCTSearcher().search(fen, player)
            else:
                move = module.predict(fen, player)
        except Exception as exc:
            problems.append(f"sample position {i} raised an exception: {exc}")
            continue
        if not move or not isinstance(move, str):
            problems.append(f"sample position {i}: model returned no move")
            continue
        if not _is_legal(game_type, fen, move):
            problems.append(f"sample position {i}: '{move}' is not a legal move for this position")

    return problems


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("model_dir", type=Path, help="Path to your model directory")
    parser.add_argument("--data-dir", type=Path, default=None, help="Path to your data directory (optional)")
    parser.add_argument("--game-type", type=str, default=None, help="Override game_type (default: read from config_model.json, else 'israelis_holdem')")
    args = parser.parse_args()

    model_dir = args.model_dir.resolve()
    data_dir = args.data_dir.resolve() if args.data_dir else None

    manifest, _ = _load_manifest(model_dir)
    game_type = args.game_type or manifest.get("game_type") or "israelis_holdem"

    problems = check_model(model_dir, data_dir, game_type)

    if not problems:
        print("OK — no problems found.")
        return 0

    print(f"{len(problems)} problem(s) found:")
    for p in problems:
        print(f"  - {p}")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
