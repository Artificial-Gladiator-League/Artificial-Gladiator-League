"""Breakthrough: rule cards and the adapter.

Legal moves, applying a move and the winning conditions all come from the lobby's
``breakthrough_engine`` (``make_move`` is called on a small stand-in for the Game row).
"""
from __future__ import annotations

from apps.games import breakthrough_engine as bt
from apps.skills.engine import Cand, Decision, Outcome
from apps.skills.registry import Option, RuleCard, register_game


class _Table:
    """Stands in for the Game row the engine's make_move expects. Nothing is saved."""

    def __init__(self):
        self.current_fen = bt.STARTING_FEN
        self.move_list = []
        self.is_finished = False
        self.status = ""
        self.result = ""
        self.result_reason = ""
        self.winner = None
        self.white, self.black = 0, 1


def _grid_after(grid, fr, fc, tr, tc):
    after = [row[:] for row in grid]
    after[tr][tc] = after[fr][fc]
    after[fr][fc] = bt.EMPTY
    return after


def _at(grid, r, c):
    return grid[r][c] if 0 <= r < 8 and 0 <= c < 8 else None


class BtCtx:
    __slots__ = ("grid", "me", "mine", "theirs", "dme", "home_row", "goal_row", "home_count")

    def __init__(self, grid, me: str):
        self.grid = grid
        self.me = me
        self.mine = bt.WHITE_PIECE if me == bt.WHITE else bt.BLACK_PIECE
        self.theirs = bt.BLACK_PIECE if me == bt.WHITE else bt.WHITE_PIECE
        self.dme = -1 if me == bt.WHITE else 1            # row change of one step forward
        self.home_row = 7 if me == bt.WHITE else 0
        self.goal_row = 0 if me == bt.WHITE else 7
        self.home_count = sum(1 for cell in grid[self.home_row] if cell == self.mine)


def _attackable(grid, ctx: BtCtx, r: int, c: int) -> bool:
    """Can an opponent piece capture the piece standing on (r, c)?"""
    return any(_at(grid, r + ctx.dme, c + dc) == ctx.theirs for dc in (-1, 1))


def _defended(grid, ctx: BtCtx, r: int, c: int) -> bool:
    return any(_at(grid, r - ctx.dme, c + dc) == ctx.mine for dc in (-1, 1))


def _undefended_attacked(grid, ctx: BtCtx) -> int:
    count = 0
    for r in range(8):
        for c in range(8):
            if grid[r][c] == ctx.mine and _attackable(grid, ctx, r, c) and not _defended(grid, ctx, r, c):
                count += 1
    return count


def _opponent_wins_next(grid, ctx: BtCtx) -> bool:
    """Can the opponent step onto my home row next move?"""
    row = ctx.home_row + ctx.dme          # the row just in front of my home row = their last step
    for c in range(8):
        if grid[row][c] != ctx.theirs:
            continue
        if grid[ctx.home_row][c] == bt.EMPTY:
            return True
        for dc in (-1, 1):
            target = _at(grid, ctx.home_row, c + dc)
            if target is not None and target != ctx.theirs:
                return True
    return False


class BtCand(Cand):
    __slots__ = ("fr", "fc", "tr", "tc", "is_cap", "rel_dest", "_after", "net", "mated")

    def __init__(self, ctx: BtCtx, uci: str):
        (self.fr, self.fc), (self.tr, self.tc) = bt._sq_to_coords(uci[:2]), bt._sq_to_coords(uci[2:])
        self.is_cap = ctx.grid[self.tr][self.tc] == ctx.theirs
        self.rel_dest = 8 - self.tr if ctx.me == bt.WHITE else self.tr + 1
        self._after = None
        self.net = 0
        self.mated = False
        wins = self.tr == ctx.goal_row or (
            self.is_cap and sum(row.count(ctx.theirs) for row in ctx.grid) == 1)
        super().__init__(uci, "move", ctx, wins)

    @property
    def after(self):
        if self._after is None:
            self._after = _grid_after(self.ctx.grid, self.fr, self.fc, self.tr, self.tc)
        return self._after


def f_advance(c: BtCand, opts) -> float:
    return (c.rel_dest - 1) / 7


def f_capture(c: BtCand, opts) -> float:
    if not c.is_cap:
        return 0.0
    if opts.get("safe_only", False) and _attackable(c.after, c.ctx, c.tr, c.tc):
        return 0.0
    return 1.0


def f_stay_protected(c: BtCand, opts) -> float:
    return 1.0 if _defended(c.after, c.ctx, c.tr, c.tc) else 0.0


def f_block_opponent(c: BtCand, opts) -> float:
    row = c.tr + c.ctx.dme
    return 1.0 if 0 <= row < 8 and c.after[row][c.tc] == c.ctx.theirs else 0.0


def f_hold_home_row(c: BtCand, opts) -> float:
    ctx = c.ctx
    if c.fr != ctx.home_row and ctx.home_count <= opts.get("keep", 4):
        return 1.0
    return 0.0


def f_rush_runner(c: BtCand, opts) -> float:
    """1 when the moved piece is one of my most advanced pieces (so a lone runner keeps running)."""
    grid, me, dme = c.ctx.grid, c.ctx.mine, c.ctx.dme
    best = None
    for r in range(8):
        if me in grid[r]:
            best = r if best is None or (r < best if dme < 0 else r > best) else best
    return 1.0 if best is not None and c.fr == best else 0.0


def f_keep_wall(c: BtCand, opts) -> float:
    after = c.after
    side = sum(1 for dc in (-1, 1) if _at(after, c.tr, c.tc + dc) == c.ctx.mine)
    return min(1.0, side / 2)


CARDS = [
    RuleCard("breakthrough", "advance", "March forward.",
             "How far up the board the piece lands: 0 on my own back row, 1 on the last row.",
             "A piece moves up the board.", (), f_advance),
    RuleCard("breakthrough", "capture", "Capture enemy pieces.",
             "1 if the move captures, otherwise 0. With safe_only on, 0 when the capturing piece can "
             "be captured back.",
             "The move captures a piece.",
             (Option("safe_only", "bool", False, "Only when I will not lose the piece back."),),
             f_capture),
    RuleCard("breakthrough", "stay_protected", "Stay next to friends that can take back.",
             "1 if a friendly piece could recapture on the square the piece lands on, otherwise 0.",
             "The moved piece lands protected.", (), f_stay_protected),
    RuleCard("breakthrough", "block_opponent", "Block enemy pieces.",
             "1 if the piece lands directly in front of an enemy piece, otherwise 0.",
             "The moved piece blocks an enemy piece.", (), f_block_opponent),
    RuleCard("breakthrough", "hold_home_row", "Keep my last guards at home.",
             "1 when my back row has no more guards than the number to keep and a piece that is not a "
             "back-row guard moves, otherwise 0. So the guards stay home while the others move.",
             "A piece other than a back-row guard moves while few guards are left.",
             (Option("keep", "int", 4, "How many guards to keep at home.", 1, 8),), f_hold_home_row),
    RuleCard("breakthrough", "rush_runner", "Keep pushing my most advanced piece.",
             "1 if the moved piece is one of my most advanced pieces, otherwise 0.",
             "My most advanced piece moves.", (), f_rush_runner),
    RuleCard("breakthrough", "keep_wall", "Keep pieces side by side.",
             "How many friendly pieces stand left and right of the landing square, divided by 2.",
             "The moved piece joins a wall.", (), f_keep_wall),
]


class BreakthroughAdapter:
    game = "breakthrough"

    def start(self, rng) -> None:
        self.table = _Table()
        self.public: list[str] = []
        self.private: list[str] = []

    def length(self) -> int:
        return len(self.table.move_list)

    def position_key(self, side: int):
        return self.table.current_fen

    def advance(self, rng, limit: int):
        table = self.table
        if table.result_reason:
            return Outcome(0 if table.winner == 0 else 1, table.result_reason)
        if len(table.move_list) >= limit:
            return Outcome(None, "move_limit")
        grid, turn = bt._fen_to_grid(table.current_fen)
        ctx = BtCtx(grid, turn)
        cands = [BtCand(ctx, uci) for uci in bt.legal_moves(table.current_fen)]
        return Decision(0 if turn == bt.WHITE else 1, cands)

    def safe(self, cands: list) -> list:
        """Built-in safety: never allow the opponent to reach my home row next move when another
        move stops it, and do not leave pieces to be captured for nothing."""
        ctx = cands[0].ctx
        for c in cands:
            after = c.after
            c.mated = _opponent_wins_next(after, ctx)
            c.net = (1 if c.is_cap else 0) - _undefended_attacked(after, ctx)
        pool = [c for c in cands if not c.mated] or cands
        best = max(c.net for c in pool)
        return [c for c in pool if c.net >= min(0, best)]    # only moves that lose a piece are removed

    def nudge(self, cand) -> float:
        return 0.0

    def apply(self, cand: BtCand, rng) -> None:
        ok, err = bt.make_move(self.table, cand.key)
        if not ok:
            raise RuntimeError(f"Skill bot chose an illegal move: {err}")
        self.public.append(cand.key)


register_game("breakthrough", CARDS, BreakthroughAdapter)
