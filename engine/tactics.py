"""Cheap, explainable pattern detection used to tag moves with a teaching concept.

All detection works on real positions with python-chess plus Stockfish's principal
variations. It never guesses: every tag comes with a short factual detail string
that the coach (Claude) can rephrase.
"""

from __future__ import annotations

import chess

VALUES = {chess.PAWN: 1, chess.KNIGHT: 3, chess.BISHOP: 3, chess.ROOK: 5, chess.QUEEN: 9, chess.KING: 0}
NAMES = {chess.PAWN: "pawn", chess.KNIGHT: "knight", chess.BISHOP: "bishop", chess.ROOK: "rook",
         chess.QUEEN: "queen", chess.KING: "king"}

CONCEPTS = {
    "allowed_mate": "king safety",
    "back_rank": "back-rank mate",
    "missed_mate": "checkmate pattern",
    "hung_piece": "hanging piece",
    "missed_capture": "free material",
    "fork": "fork",
    "pin": "pin",
    "skewer": "skewer",
    "development": "development",
    "king_safety": "king safety",
}
CONCEPT_ORDER = ["back_rank", "allowed_mate", "missed_mate", "fork", "skewer", "pin",
                 "hung_piece", "missed_capture", "king_safety", "development"]


def material(board: chess.Board, color: chess.Color) -> int:
    return sum(VALUES[p.piece_type] for p in board.piece_map().values() if p.color == color)


def balance(board: chess.Board, color: chess.Color) -> int:
    return material(board, color) - material(board, not color)


def play_line(board: chess.Board, pv: list[str], plies: int) -> chess.Board:
    b = board.copy(stack=False)
    for uci in pv[:plies]:
        mv = chess.Move.from_uci(uci)
        if mv not in b.legal_moves:
            break
        b.push(mv)
    return b


def line_gain(board: chess.Board, pv: list[str], color: chess.Color, plies: int = 4) -> int:
    """Material change for `color` along the first `plies` of a line (keeps going while captures continue)."""
    start = balance(board, color)
    b = board.copy(stack=False)
    for i, uci in enumerate(pv[:plies + 2]):
        mv = chess.Move.from_uci(uci)
        if mv not in b.legal_moves:
            break
        if i >= plies and not b.is_capture(mv):
            break
        b.push(mv)
    return balance(b, color) - start


def san_line(board: chess.Board, pv: list[str], n: int = 5) -> str:
    b = board.copy(stack=False)
    out = []
    for uci in pv[:n]:
        mv = chess.Move.from_uci(uci)
        if mv not in b.legal_moves:
            break
        prefix = f"{b.fullmove_number}." if b.turn == chess.WHITE else (f"{b.fullmove_number}..." if not out else "")
        out.append(prefix + b.san(mv))
        b.push(mv)
    return " ".join(out)


def to_san(board: chess.Board, uci: str | None) -> str | None:
    if not uci:
        return None
    mv = chess.Move.from_uci(uci)
    return board.san(mv) if mv in board.legal_moves else None


def fork_targets(board_after: chess.Board, square: chess.Square) -> list[chess.Square]:
    """Enemy pieces attacked by the piece on `square` that are worth more than it, undefended, or the king."""
    piece = board_after.piece_at(square)
    if piece is None:
        return []
    hits = []
    for sq in board_after.attacks(square):
        target = board_after.piece_at(sq)
        if target is None or target.color == piece.color:
            continue
        if (target.piece_type == chess.KING or VALUES[target.piece_type] > VALUES[piece.piece_type]
                or not board_after.is_attacked_by(target.color, sq)):
            hits.append(sq)
    return hits


def is_fork(board: chess.Board, uci: str) -> list[chess.Square]:
    mv = chess.Move.from_uci(uci)
    if mv not in board.legal_moves:
        return []
    b = board.copy(stack=False)
    b.push(mv)
    if b.is_attacked_by(b.turn, mv.to_square) and not b.is_attacked_by(not b.turn, mv.to_square):
        return []  # the forking piece just gets taken
    targets = fork_targets(b, mv.to_square)
    return targets if len(targets) >= 2 else []


def pinned_count(board: chess.Board, color: chess.Color) -> int:
    king = board.king(color)
    if king is None:
        return 0
    return sum(1 for sq, p in board.piece_map().items()
               if p.color == color and p.piece_type != chess.KING and board.is_pinned(color, sq))


def creates_pin(board: chess.Board, uci: str) -> bool:
    mv = chess.Move.from_uci(uci)
    if mv not in board.legal_moves:
        return False
    them = not board.turn
    before = pinned_count(board, them)
    b = board.copy(stack=False)
    b.push(mv)
    return pinned_count(b, them) > before


def is_skewer(board: chess.Board, uci: str) -> bool:
    """A sliding check where, behind the king on the same line, sits another enemy piece."""
    mv = chess.Move.from_uci(uci)
    if mv not in board.legal_moves:
        return False
    b = board.copy(stack=False)
    b.push(mv)
    piece = b.piece_at(mv.to_square)
    if not b.is_check() or piece is None or piece.piece_type not in (chess.BISHOP, chess.ROOK, chess.QUEEN):
        return False
    king = b.king(b.turn)
    if king is None or king not in b.attacks(mv.to_square):
        return False
    df = chess.square_file(king) - chess.square_file(mv.to_square)
    dr = chess.square_rank(king) - chess.square_rank(mv.to_square)
    step_f = (df > 0) - (df < 0)
    step_r = (dr > 0) - (dr < 0)
    f, r = chess.square_file(king) + step_f, chess.square_rank(king) + step_r
    while 0 <= f < 8 and 0 <= r < 8:
        p = b.piece_at(chess.square(f, r))
        if p is not None:
            return p.color == b.turn and p.piece_type != chess.PAWN
        f, r = f + step_f, r + step_r
    return False


def is_back_rank_mate(board: chess.Board, uci: str) -> bool:
    mv = chess.Move.from_uci(uci)
    if mv not in board.legal_moves:
        return False
    b = board.copy(stack=False)
    b.push(mv)
    if not b.is_checkmate():
        return False
    king = b.king(b.turn)
    piece = b.piece_at(mv.to_square)
    back = 0 if b.turn == chess.WHITE else 7
    return (piece is not None and piece.piece_type in (chess.ROOK, chess.QUEEN)
            and chess.square_rank(king) == back and chess.square_rank(mv.to_square) == back)


def mate_line_is_back_rank(board: chess.Board, pv: list[str]) -> bool:
    b = board.copy(stack=False)
    for uci in pv:
        mv = chess.Move.from_uci(uci)
        if mv not in b.legal_moves:
            return False
        if is_back_rank_mate(b, uci):
            return True
        b.push(mv)
        if b.is_checkmate():
            return False
    return False


def undeveloped_minors(board: chess.Board, color: chess.Color) -> int:
    home = [chess.B1, chess.C1, chess.F1, chess.G1] if color == chess.WHITE else [chess.B8, chess.C8, chess.F8, chess.G8]
    return sum(1 for sq in home if (p := board.piece_at(sq)) and p.color == color
               and p.piece_type in (chess.KNIGHT, chess.BISHOP))


def tag_move(board_before: chess.Board, played_uci: str, before_pv: list[str], after_pv: list[str],
             label: str, flags: list[str]) -> tuple[list[str], dict[str, str]]:
    """Return (tags, details) for a move. `board_before` is the position the mover faced."""
    me = board_before.turn
    them = not me
    tags: list[str] = []
    details: dict[str, str] = {}
    played = chess.Move.from_uci(played_uci)
    board_after = board_before.copy(stack=False)
    board_after.push(played)
    best = before_pv[0] if before_pv else None
    threat = after_pv[0] if after_pv else None
    threat_san = to_san(board_after, threat)
    best_san = to_san(board_before, best)
    serious = label in ("inaccuracy", "mistake", "blunder")

    if "allowed_mate" in flags:
        tags.append("allowed_mate")
        details["allowed_mate"] = f"After this move the opponent has a forced mate starting with {threat_san}: {san_line(board_after, after_pv)}."
        if mate_line_is_back_rank(board_after, after_pv):
            tags.append("back_rank")
            details["back_rank"] = "The mate comes on your back rank: your king is trapped behind its own pawns."
    if "missed_mate" in flags:
        tags.append("missed_mate")
        details["missed_mate"] = f"You had a forced checkmate: {san_line(board_before, before_pv)}."
    if serious and threat and board_after.is_capture(chess.Move.from_uci(threat)):
        loss = -line_gain(board_after, after_pv, me)
        if loss >= 1:
            cap_sq = chess.Move.from_uci(threat).to_square
            victim = board_after.piece_at(cap_sq)
            name = NAMES[victim.piece_type] if victim else "piece"
            tags.append("hung_piece")
            details["hung_piece"] = (f"Your {name} on {chess.square_name(cap_sq)} can be taken: "
                                     f"{threat_san} wins about {loss} point{'s' if loss != 1 else ''} of material.")
    if serious and best and best != played_uci and board_before.is_capture(chess.Move.from_uci(best)):
        gain = line_gain(board_before, before_pv, me)
        if gain >= 2:
            tags.append("missed_capture")
            details["missed_capture"] = f"{best_san} would have won about {gain} points of material."
    if serious and best and best != played_uci:
        if (targets := is_fork(board_before, best)):
            tags.append("fork")
            names = ", ".join(f"{NAMES[board_before.piece_at(t).piece_type]} on {chess.square_name(t)}" for t in targets)
            details["fork"] = f"{best_san} was a fork: it attacks the {names} at the same time."
        elif creates_pin(board_before, best):
            tags.append("pin")
            details["pin"] = f"{best_san} pins an enemy piece: it can't move without exposing something more valuable."
        elif is_skewer(board_before, best):
            tags.append("skewer")
            details["skewer"] = f"{best_san} is a skewer: it attacks the king, and the piece behind it falls next."
        if is_back_rank_mate(board_before, best):
            tags.append("back_rank")
            details["back_rank"] = f"{best_san} was a back-rank checkmate."
    if serious and threat and threat != played_uci:
        if (targets := is_fork(board_after, threat)) and "fork" not in tags:
            tags.append("fork")
            names = ", ".join(f"{NAMES[board_after.piece_at(t).piece_type]} on {chess.square_name(t)}" for t in targets)
            details["fork"] = f"Your move allows {threat_san}, a fork attacking your {names}."
        elif is_skewer(board_after, threat) and "skewer" not in tags:
            tags.append("skewer")
            details["skewer"] = f"Your move allows {threat_san}, a skewer through your king."
    ply = board_before.ply()
    if serious and ply < 24:
        piece = board_before.piece_at(played.from_square)
        if piece and piece.piece_type == chess.KING and not board_before.is_castling(played) and board_before.has_castling_rights(me):
            tags.append("king_safety")
            details["king_safety"] = "Moving your king early gives up castling; castle to keep the king safe."
        elif (piece and piece.piece_type == chess.PAWN and chess.square_file(played.from_square) in (5, 6)
              and board_before.has_castling_rights(me) and board_before.king(me) in (chess.E1, chess.E8)):
            tags.append("king_safety")
            details["king_safety"] = "Moving the f- or g-pawn in front of your uncastled king opens a diagonal toward it."
        elif piece and undeveloped_minors(board_before, me) >= 2 and (
                piece.piece_type == chess.QUEEN or piece.piece_type == chess.PAWN and chess.square_file(played.from_square) in (0, 7)):
            tags.append("development")
            details["development"] = "In the opening, bring out knights and bishops before queen adventures or edge pawns."
    return tags, details


def primary_concept(tags: list[str]) -> str | None:
    for t in CONCEPT_ORDER:
        if t in tags:
            return CONCEPTS[t]
    return None


def hint_idea(board: chess.Board, best_uci: str | None, pv: list[str]) -> str:
    """Level-1 hint: the idea, not the move."""
    if not best_uci:
        return "No hint here: the game is over."
    mv = chess.Move.from_uci(best_uci)
    b = board.copy(stack=False)
    b.push(mv)
    if b.is_checkmate():
        return "There's a checkmate in one move. Look at every check!"
    if is_fork(board, best_uci):
        return "One of your pieces can attack two things at once (a fork)."
    if is_skewer(board, best_uci):
        return "Look for a check along a line: something valuable is hiding behind the king."
    if creates_pin(board, best_uci):
        return "You can pin a piece to something more valuable behind it."
    if board.is_capture(mv) and line_gain(board, pv, board.turn) >= 1:
        return "Something can be captured for free (or for a good trade). Check every capture."
    me = board.turn
    piece = board.piece_at(mv.from_square)
    # the piece the engine wants to move is under attack and not safely defended
    if piece and piece.piece_type != chess.KING and board.is_attacked_by(not me, mv.from_square):
        attackers = [board.piece_at(a) for a in board.attackers(not me, mv.from_square)]
        cheapest = min(VALUES[a.piece_type] for a in attackers if a)
        if not board.is_attacked_by(me, mv.from_square) or cheapest < VALUES[piece.piece_type]:
            return f"Your {NAMES[piece.piece_type]} on {chess.square_name(mv.from_square)} is in danger. Keep it safe."
    if b.is_check():
        return "A check is strong here. Look at all your checks."
    if board.is_castling(mv):
        return "Think about king safety: this is a good moment to castle."
    if board.ply() < 20 and piece:
        if piece.piece_type in (chess.KNIGHT, chess.BISHOP) and undeveloped_minors(board, me) >= 1:
            return "Develop: bring a knight or bishop toward the centre."
        if piece.piece_type == chess.PAWN and chess.square_file(mv.to_square) in (2, 3, 4, 5):
            return "Claim the centre with a pawn."
    return "Ask yourself: what does my opponent want to do next, and how can I improve my worst piece?"
