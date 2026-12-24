from apps.shiri.constants import (
    GAME_BREAKTHROUGH, GAME_CHESS, GAME_ISHKUKA, GAME_ISRAELIS, GAME_ISRAELIS_HOLDEM, SUPPORTED_GAMES,
)
from apps.shiri.rules.base import GameRules, GameState
from apps.shiri.rules.breakthrough_rules import BreakthroughRules
from apps.shiri.rules.chess_rules import ChessRules
from apps.shiri.rules.ishkuka_rules import IshkukaRules
from apps.shiri.rules.israelis_holdem_rules import IsraelisHoldemRules
from apps.shiri.rules.israelis_rules import IsraelisRules


def make_rules(game: str) -> GameRules:
    g = (game or "").strip().lower()
    if g == GAME_CHESS:
        return ChessRules()
    if g == GAME_BREAKTHROUGH:
        return BreakthroughRules()
    if g == GAME_ISRAELIS:
        return IsraelisRules()
    if g == GAME_ISRAELIS_HOLDEM:
        return IsraelisHoldemRules()
    if g == GAME_ISHKUKA:
        return IshkukaRules()
    raise ValueError(f"Unsupported game {game!r}; expected one of {SUPPORTED_GAMES}")


__all__ = ["GameRules", "GameState", "ChessRules", "BreakthroughRules", "IsraelisRules",
           "IsraelisHoldemRules", "IshkukaRules", "make_rules"]
