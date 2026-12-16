"""Post-game review and cross-game mistake patterns (all from SQLite)."""

from __future__ import annotations

import math
from collections import Counter

import chess

from .db import DB
from .tactics import CONCEPTS

ADVICE = {
    "hung_piece": "Before every move, ask: 'After this, can any of my pieces be taken for free?'",
    "missed_capture": "Before every move, look at every capture you can make. Free material is the easiest win.",
    "allowed_mate": "Before every move, look at your opponent's checks. Your king's safety comes first.",
    "back_rank": "Give your king an escape square (a pawn move like h3) once the back rank gets busy.",
    "missed_mate": "When the enemy king looks weak, look at every check you have. One of them may be mate.",
    "fork": "Knights love forks. Watch squares where one piece could attack two of yours at once.",
    "pin": "Keep your king and queen off the same line as an enemy bishop or rook.",
    "skewer": "Keep your king and a valuable piece off the same open line.",
    "development": "In the first 10 moves, bring out knights and bishops, control the centre, and castle.",
    "king_safety": "Castle early, and don't walk the king out in the opening.",
}
BAD = ("inaccuracy", "mistake", "blunder")


def _accuracy(wp_loss: float) -> float:
    # Lichess per-move accuracy formula
    return max(0.0, min(100.0, 103.1668 * math.exp(-0.04354 * wp_loss) - 3.1669))


def _swing(m: dict, user_white: bool) -> str:
    def f(cp, mate):
        if cp is None:
            return "?"
        sign = 1 if user_white else -1
        if mate is not None:
            mate *= sign
            return f"#{mate}" if mate > 0 else f"#-{abs(mate)}"
        return f"{cp * sign / 100:+.1f}"
    return f"{f(m['eval_before_cp'], m['eval_before_mate'])} → {f(m['eval_after_cp'], m['eval_after_mate'])}"


def _phase(fen: str, ply: int) -> str:
    if ply <= 20:
        return "opening"
    b = chess.Board(fen)
    heavy = sum(1 for p in b.piece_map().values() if p.piece_type not in (chess.PAWN, chess.KING))
    return "endgame" if heavy <= 6 else "middlegame"


def review_game(db: DB, game_id: int | None = None) -> dict:
    game_id = game_id or db.latest_game_id("game")
    if game_id is None:
        return {"error": "no_games", "message": "No games played yet."}
    game = db.game(game_id)
    if game is None:
        return {"error": "not_found", "message": f"No game with id {game_id}."}
    moves = db.moves(game_id)
    user_white = game["user_color"] == "white"
    mine = [m for m in moves if m["side"] == "user" and m["classification"]]
    counts = Counter(m["classification"] for m in mine)
    worst = sorted((m for m in mine if m["classification"] in BAD),
                   key=lambda m: (m["wp_loss"] or 0, m["cp_loss"] or 0), reverse=True)[:3]
    retracted = [m for m in db.moves(game_id, include_retracted=True) if m["retracted"] and m["side"] == "user"]
    acc = round(sum(_accuracy(m["wp_loss"] or 0) for m in mine) / len(mine), 1) if mine else None
    worst_out = []
    for m in worst:
        b = chess.Board(m["fen_before"])
        move_no = f"{b.fullmove_number}{'.' if b.turn == chess.WHITE else '...'}"
        concept = next((CONCEPTS[t] for t in m["tags"] if t in CONCEPTS), None)
        worst_out.append({
            "ply": m["ply"], "move": f"{move_no}{m['san']}", "played_uci": m["uci"], "better_uci": m["best_uci"],
            "classification": m["classification"],
            "better_move": m["best_san"], "better_line": m["best_line"], "eval_swing": _swing(m, user_white),
            "win_pct_lost": m["wp_loss"], "concept": concept or "move choice", "tags": m["tags"],
            "explanation": " ".join(m["details"].values()) or None, "fen": m["fen_before"],
        })
    pats = mistake_patterns(db)
    return {
        "game_id": game_id, "result": game["result"], "termination": game["termination"],
        "you_played": game["user_color"], "opponent": game["opponent"], "level": game["level"],
        "your_moves": len(mine), "accuracy": acc, "counts": dict(counts), "hints_used": game["hints_used"],
        "takebacks": len(retracted), "worst_moves": worst_out,
        "recurring_patterns": pats["patterns"][:3], "focus_next_game": pats["focus_next_game"],
        "pgn": game["pgn"],
    }


def mistake_patterns(db: DB, limit_games: int = 20) -> dict:
    moves = db.user_moves(limit_games)
    bad = [m for m in moves if m["classification"] in BAD]
    tags = Counter(t for m in bad for t in m["tags"])
    phases = Counter(_phase(m["fen_before"], m["ply"]) for m in bad)
    games = {m["game_id"] for m in moves}
    patterns = [{"tag": t, "concept": CONCEPTS.get(t, t), "count": n,
                 "games": len({m["game_id"] for m in bad if t in m["tags"]}), "advice": ADVICE.get(t, "")}
                for t, n in tags.most_common()]
    focus = patterns[0]["advice"] if patterns else (
        "Keep playing! Patterns show up after a few games." if not bad else ADVICE["hung_piece"])
    return {"games_analysed": len(games), "mistakes": len(bad), "patterns": patterns,
            "mistakes_by_phase": dict(phases), "focus_next_game": focus}


def mistake_history(db: DB, limit: int = 10) -> list[dict]:
    out = []
    for m in db.recent_mistakes(limit):
        out.append({"game_id": m["game_id"], "ply": m["ply"], "move": m["san"], "classification": m["classification"],
                    "better": m["best_san"], "tags": m["tags"], "explanation": " ".join(m["details"].values()) or None})
    return out
