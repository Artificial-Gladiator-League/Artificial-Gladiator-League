"""Chess: rule cards and the adapter.

Legality and game endings come from the lobby's own ``chess_engine`` (python-chess underneath), so
a skill bot can never play a move, or end a game, in a way the lobby would not.
"""
from __future__ import annotations

import chess

from apps.games import chess_engine as lobby
from apps.skills.engine import Cand, Decision, Outcome
from apps.skills.registry import Option, RuleCard, register_game

VALUE = {chess.PAWN: 1, chess.KNIGHT: 3, chess.BISHOP: 3, chess.ROOK: 5, chess.QUEEN: 9, chess.KING: 0}
# Value of a piece as an attacker: the king may only capture something nobody defends.
ATTACKER = {**VALUE, chess.KING: 100}
SAFETY_TOLERANCE = 0.5   # a move may be this much worse than the best one before it counts as unsafe
REPEAT_NUDGE = 0.6       # built-in push away from a position that has already happened
CONVERT_LEAD = 3         # a side this many pawns ahead starts squeezing the enemy king
CONVERT_NUDGE = 8.0
TRADE_NUDGE = 2.0             # when clearly ahead, a push towards even trades
PROMOTE_NUDGE = 6.0           # ... and towards promoting a pawn to a queen
MATE_SEARCH_MAX_REPLIES = 12  # forced mate in two is only searched when the opponent has this few replies


def _bits(mask: int) -> int:
    return mask.bit_count()


def _rel_rank(square: int, color: bool) -> int:
    rank = chess.square_rank(square)
    return rank if color == chess.WHITE else 7 - rank


def _material(board: chess.Board, color: bool) -> int:
    return sum(VALUE[p.piece_type] for p in board.piece_map().values() if p.color == color)


def _min_attacker(board: chess.Board, square: int, color: bool):
    best = None
    for sq in board.attackers(color, square):
        value = ATTACKER[board.piece_type_at(sq)]
        if best is None or value < best:
            best = value
    return best


def exposed_loss(board: chess.Board, color: bool) -> int:
    """The most material the other side could win for free by capturing one of ``color``'s pieces
    (a rough one-exchange estimate: an undefended piece is lost, a defended one only if the
    attacker is worth less)."""
    worst = 0
    for sq, piece in board.piece_map().items():
        if piece.color != color or piece.piece_type == chess.KING:
            continue
        if not board.is_attacked_by(not color, sq):
            continue
        attacker = _min_attacker(board, sq, not color)
        loss = VALUE[piece.piece_type]
        if board.is_attacked_by(color, sq):
            loss = max(0, loss - attacker)
        worst = max(worst, loss)
    return worst


def _allows_mate_in_one(after: chess.Board) -> bool:
    for reply in list(after.legal_moves):
        if after.gives_check(reply):
            after.push(reply)
            mate = after.is_checkmate()
            after.pop()
            if mate:
                return True
    return False


class ChessCtx:
    __slots__ = ("board", "me", "opp", "material_diff", "defended_before")

    def __init__(self, board: chess.Board):
        self.board = board
        self.me = board.turn
        self.opp = not board.turn
        self.material_diff = _material(board, self.me) - _material(board, self.opp)
        self.defended_before = _defended(board, self.me)


def _defended(board: chess.Board, color: bool) -> int:
    count = 0
    for sq, piece in board.piece_map().items():
        if piece.color == color and piece.piece_type != chess.KING and board.is_attacked_by(color, sq):
            count += 1
    return count


class ChessCand(Cand):
    __slots__ = ("move", "piece", "piece_val", "captured_val", "is_cap", "gain", "_after", "net", "mated")

    def __init__(self, ctx: ChessCtx, move: chess.Move):
        board = ctx.board
        self.move = move
        self.piece = board.piece_type_at(move.from_square)
        self.piece_val = VALUE[self.piece]
        self.is_cap = board.is_capture(move)
        if board.is_en_passant(move):
            self.captured_val = 1
        else:
            target = board.piece_type_at(move.to_square)
            self.captured_val = VALUE[target] if target else 0
        self.gain = self.captured_val + (VALUE[move.promotion] - 1 if move.promotion else 0)
        self._after = None
        self.net = 0
        self.mated = False
        wins = False
        if board.gives_check(move):
            board.push(move)
            wins = board.is_checkmate()
            board.pop()
        super().__init__(move.uci(), "move", ctx, wins)

    @property
    def after(self) -> chess.Board:
        if self._after is None:
            after = self.ctx.board.copy(stack=False)
            after.push(self.move)
            self._after = after
        return self._after


# ── Rule features: each returns a value from 0 to 1 ─────────────────────────
def f_capture_value(c: ChessCand, opts) -> float:
    if not c.is_cap:
        return 0.0
    if opts.get("safe_only", True):
        after = c.after
        if after.is_attacked_by(c.ctx.opp, c.move.to_square) and c.captured_val < c.piece_val:
            return 0.0
    return min(1.0, c.captured_val / 9)


def f_safe_move(c: ChessCand, opts) -> float:
    after, to = c.after, c.move.to_square
    attacker = _min_attacker(after, to, c.ctx.opp)
    if attacker is None:
        return 1.0
    piece_val = VALUE[after.piece_type_at(to)]
    return 1.0 if after.is_attacked_by(c.ctx.me, to) and attacker >= piece_val else 0.0


def f_give_check(c: ChessCand, opts) -> float:
    return 1.0 if c.ctx.board.gives_check(c.move) else 0.0


def f_control_center(c: ChessCand, opts) -> float:
    after, to = c.after, c.move.to_square
    count = _bits(after.attacks_mask(to) & chess.BB_CENTER) + (1 if chess.BB_SQUARES[to] & chess.BB_CENTER else 0)
    return min(1.0, count / 3)


def f_castle(c: ChessCand, opts) -> float:
    return 1.0 if c.ctx.board.is_castling(c.move) else 0.0


def f_push_pawn(c: ChessCand, opts) -> float:
    if c.piece != chess.PAWN:
        return 0.0
    return _rel_rank(c.move.to_square, c.ctx.me) / 7


def f_limit_opponent_moves(c: ChessCand, opts) -> float:
    return max(0.0, 1 - c.after.legal_moves.count() / 30)


def f_threaten_queen(c: ChessCand, opts) -> float:
    if c.piece == chess.QUEEN:
        return 0.0
    after = c.after
    return 1.0 if after.attacks_mask(c.move.to_square) & int(after.pieces(chess.QUEEN, c.ctx.opp)) else 0.0


def _passed(board: chess.Board, square: int, color: bool) -> bool:
    file, rank = chess.square_file(square), chess.square_rank(square)
    for enemy in board.pieces(chess.PAWN, not color):
        if abs(chess.square_file(enemy) - file) <= 1:
            er = chess.square_rank(enemy)
            if (er > rank) if color == chess.WHITE else (er < rank):
                return False
    return True


def f_push_passed_pawn(c: ChessCand, opts) -> float:
    if c.piece != chess.PAWN or c.move.promotion:
        return 0.0
    if not _passed(c.ctx.board, c.move.from_square, c.ctx.me):
        return 0.0
    return _rel_rank(c.move.to_square, c.ctx.me) / 7


def f_protect_pieces(c: ChessCand, opts) -> float:
    gained = _defended(c.after, c.ctx.me) - c.ctx.defended_before
    return min(1.0, max(0.0, gained / 2))


def f_trade_when_ahead(c: ChessCand, opts) -> float:
    if c.ctx.material_diff < opts.get("margin", 2) or not c.is_cap or c.piece == chess.KING:
        return 0.0
    if c.captured_val < c.piece_val:
        return 0.0
    return min(1.0, c.captured_val / 5)


def f_develop_pieces(c: ChessCand, opts) -> float:
    if c.piece in (chess.KNIGHT, chess.BISHOP) and _rel_rank(c.move.from_square, c.ctx.me) == 0:
        return 1.0
    return 0.0


def f_promote_pawn(c: ChessCand, opts) -> float:
    if not c.move.promotion:
        return 0.0
    return 1.0 if c.move.promotion == chess.QUEEN else 0.3


CARDS = [
    RuleCard("chess", "capture_value", "Take valuable pieces.",
             "0 if the move is not a capture. Otherwise the captured piece's value divided by 9 "
             "(pawn 1, knight 3, bishop 3, rook 5, queen 9). With safe_only on, 0 when the capturing "
             "piece can be taken back and the exchange loses material.",
             "The move captures a piece.",
             (Option("safe_only", "bool", True, "Only when I will not lose the piece back."),),
             f_capture_value),
    RuleCard("chess", "safe_move", "Move to squares where my piece is safe.",
             "1 if the moved piece is not attacked on its new square, or is protected and every attacker "
             "is worth at least as much as it. Otherwise 0.",
             "The moved piece lands somewhere safe.", (), f_safe_move),
    RuleCard("chess", "give_check", "Give check.",
             "1 if the move gives check, otherwise 0.", "The move gives check.", (), f_give_check),
    RuleCard("chess", "control_center", "Control the center.",
             "How many of the four center squares (d4, e4, d5, e5) the moved piece stands on or "
             "attacks, divided by 3 (at most 1).",
             "The moved piece stands on or attacks center squares.", (), f_control_center),
    RuleCard("chess", "castle", "Castle.",
             "1 if the move is castling, otherwise 0.", "The move is castling.", (), f_castle),
    RuleCard("chess", "push_pawn", "Push pawns forward.",
             "0 if the move is not a pawn move. Otherwise the row the pawn lands on, counted from its own "
             "side (0 to 7), divided by 7: a pawn that reaches the last row scores 1.",
             "A pawn moves forward.", (), f_push_pawn),
    RuleCard("chess", "limit_opponent_moves", "Leave my opponent few moves.",
             "1 minus (the number of moves my opponent would have afterwards divided by 30). Never below 0.",
             "The move leaves my opponent few choices.", (), f_limit_opponent_moves),
    RuleCard("chess", "threaten_queen", "Attack the opponent's queen.",
             "1 if the moved piece (not my queen) attacks the opponent's queen afterwards, otherwise 0.",
             "The moved piece attacks the queen.", (), f_threaten_queen),
    RuleCard("chess", "push_passed_pawn", "Push passed pawns.",
             "0 unless the moved piece is a pawn with no enemy pawn able to stop it. Then how far up "
             "the board it lands, from 0 to 1.",
             "A passed pawn moves forward.", (), f_push_passed_pawn),
    RuleCard("chess", "protect_pieces", "Keep my pieces protected.",
             "How many more of my pieces are protected by another piece after the move, divided by 2 "
             "(between 0 and 1).",
             "The move protects pieces that were not protected.", (), f_protect_pieces),
    RuleCard("chess", "trade_when_ahead", "Trade pieces when I am ahead.",
             "0 unless I lead in material by at least the margin and the move captures a piece worth "
             "as much or more than the capturing piece. Then the captured value divided by 5 (at most 1).",
             "The move trades pieces while I am ahead.",
             (Option("margin", "int", 2, "I count as ahead when I lead by this many pawns.", 1, 20),),
             f_trade_when_ahead),
    RuleCard("chess", "develop_pieces", "Bring out knights and bishops.",
             "1 if a knight or bishop leaves its starting rank, otherwise 0.",
             "A knight or bishop leaves its home rank.", (), f_develop_pieces),
    RuleCard("chess", "promote_pawn", "Promote pawns.",
             "1 for promoting to a queen, 0.3 for any other promotion, 0 for other moves.",
             "A pawn promotes.", (), f_promote_pawn),
]


class ChessAdapter:
    game = "chess"

    def start(self, rng) -> None:
        self.board = chess.Board()
        self.public: list[str] = []
        self.private: list[str] = []
        self.seen = {self._key(self.board): 1}

    @staticmethod
    def _key(board: chess.Board):
        return (board.board_fen(), board.turn, board.castling_rights, board.ep_square)

    def length(self) -> int:
        return len(self.board.move_stack)

    def position_key(self, side: int):
        return self._key(self.board)

    def advance(self, rng, limit: int):
        reason = lobby.get_game_outcome(self.board)
        if reason == "checkmate":
            return Outcome(0 if self.board.turn == chess.BLACK else 1, reason)
        if reason:
            return Outcome(None, reason)
        if len(self.board.move_stack) >= limit:
            return Outcome(None, "move_limit")
        ctx = ChessCtx(self.board)
        cands = [ChessCand(ctx, m) for m in self.board.legal_moves]
        return Decision(0 if self.board.turn == chess.WHITE else 1, cands)

    @staticmethod
    def _forces_mate(after: chess.Board) -> bool:
        """After this move (opponent to move), is checkmate forced on my next move whatever they reply?
        Only looked for when the opponent has few replies, which keeps matches fast."""
        replies = list(after.legal_moves)
        if not replies or len(replies) > MATE_SEARCH_MAX_REPLIES:
            return False
        for reply in replies:
            after.push(reply)
            found = False
            for move in after.legal_moves:
                if after.gives_check(move):
                    after.push(move)
                    found = after.is_checkmate()
                    after.pop()
                    if found:
                        break
            after.pop()
            if not found:
                return False
        return True

    def safe(self, cands: list) -> list:
        """Built-in safety: never give a piece away for free, never allow mate in one, and do
        not throw away a won game by stalemate or repetition. Skips a move only if another is safer."""
        ctx = cands[0].ctx
        for c in cands:
            after = c.after
            c.net = c.gain - exposed_loss(after, ctx.me)
            c.mated = _allows_mate_in_one(after)
        pool = [c for c in cands if not c.mated] or cands
        best = max(c.net for c in pool)
        # Only moves that lose material are removed. A free capture may be declined: that is the
        # fighter's choice, not a blunder. If every move loses something, keep the least bad ones.
        floor = min(0, best) - SAFETY_TOLERANCE
        pool = [c for c in pool if c.net >= floor]
        if ctx.material_diff >= CONVERT_LEAD:
            # clearly ahead: play a forced mate in two when one exists
            forced = [c for c in pool if self._forces_mate(c.after)]
            pool = forced or pool
        if ctx.material_diff > -3:
            # not losing: do not walk into a draw by repetition when another move avoids it
            fresh = [c for c in pool if self.seen.get(self._key(c.after), 0) < 2]
            pool = fresh or pool
        if ctx.material_diff >= 3:
            board = ctx.board
            keep = []
            for c in pool:
                board.push(c.move)
                drawn = lobby.get_game_outcome(board) not in (None, "checkmate")
                board.pop()
                if not drawn:
                    keep.append(c)
            pool = keep or pool
        return pool

    def nudge(self, cand) -> float:
        """Built-in: a small push away from positions that already happened, and, once a side is
        clearly ahead, a push toward squeezing the enemy king (so won games get finished)."""
        total = -REPEAT_NUDGE * self.seen.get(self._key(cand.after), 0)
        ctx = cand.ctx
        if ctx.material_diff >= CONVERT_LEAD:
            after = cand.after
            king = after.king(ctx.opp)
            replies = list(after.legal_moves)
            king_moves = sum(1 for m in replies if m.from_square == king)
            closeness = 1 - chess.square_distance(after.king(ctx.me), king) / 7
            edge = (max(abs(chess.square_file(king) - 3.5), abs(chess.square_rank(king) - 3.5)) - 0.5) / 3
            total += CONVERT_NUDGE * (0.3 * (1 - min(1.0, len(replies) / 20))
                                      + 0.2 * (1 - king_moves / 8) + 0.2 * closeness + 0.3 * edge)
            if cand.is_cap and cand.piece != chess.KING and cand.captured_val >= cand.piece_val:
                total += TRADE_NUDGE              # simplify towards an easy win
            if cand.move.promotion == chess.QUEEN:
                total += PROMOTE_NUDGE
        return total

    def apply(self, cand: ChessCand, rng) -> None:
        if not lobby.is_legal_move(self.board, cand.key):
            raise RuntimeError(f"Skill bot chose an illegal move: {cand.key}")
        self.board.push(cand.move)
        key = self._key(self.board)
        self.seen[key] = self.seen.get(key, 0) + 1
        self.public.append(cand.key)


register_game("chess", CARDS, ChessAdapter)
