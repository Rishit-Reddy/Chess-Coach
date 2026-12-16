"""Lesson loading and goal checking.

A lesson file (lessons/*.json):
{
  "id": "fork", "title": "The fork", "concept": "fork", "order": 4,
  "intro": "...",
  "positions": [
    {"fen": "...", "task": "Win material with a fork",
     "goal": {"type": "eval", "min_cp": 250},
     "solution": ["b5c7"],             # the model answer (UCI); for multi-move goals, both sides' moves
     "hint": "...", "explain": "..."}
  ]
}

Goal types (any correct move is accepted, not only the solution):
  any            - any legal move (e.g. "get out of check")
  accept         - one of goal.moves (UCI)
  capture        - capture on goal.target, optionally with goal.piece ("n","b","r","q","k","p")
  mate           - deliver checkmate (multi-move: follow `solution`, opponent replies are scripted)
  eval           - after your move Stockfish rates the position >= goal.min_cp for you
  checkmate_game - play it out against best defence until you checkmate (draw = try again)
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

import chess

LESSON_DIR = Path(__file__).resolve().parent.parent / "lessons"
PIECES = {"p": chess.PAWN, "n": chess.KNIGHT, "b": chess.BISHOP, "r": chess.ROOK, "q": chess.QUEEN, "k": chess.KING}


@dataclass
class Lesson:
    id: str
    title: str
    concept: str
    intro: str
    order: int
    positions: list[dict]

    def summary(self) -> dict:
        return {"id": self.id, "title": self.title, "concept": self.concept, "positions": len(self.positions),
                "intro": self.intro}


def load_lessons(directory: Path = LESSON_DIR) -> dict[str, Lesson]:
    lessons = {}
    for f in sorted(directory.glob("*.json")):
        d = json.loads(f.read_text())
        lessons[d["id"]] = Lesson(d["id"], d["title"], d.get("concept", ""), d.get("intro", ""),
                                  d.get("order", 99), d["positions"])
    return dict(sorted(lessons.items(), key=lambda kv: (kv[1].order, kv[0])))


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


def find_lesson(lessons: dict[str, Lesson], name: str) -> Lesson | None:
    """Match by id, title or concept, ignoring case and punctuation ("Back-rank", "K+Q", "fork")."""
    key = _norm(name)
    if not key:
        return None
    for exact in (True, False):
        for lesson in lessons.values():
            names = [_norm(lesson.id), _norm(lesson.title), _norm(lesson.concept)]
            if exact and key in names:
                return lesson
            if not exact and any(key in n for n in names):
                return lesson
    return None


def check_static_goal(goal: dict, board: chess.Board, move: chess.Move) -> bool | None:
    """True/False for goals decidable without the engine; None if the engine must decide."""
    t = goal["type"]
    if t == "any":
        return True
    if t == "accept":
        return move.uci() in goal["moves"]
    if t == "capture":
        if move.to_square != chess.parse_square(goal["target"]) or not board.is_capture(move):
            return False
        if goal.get("piece"):
            p = board.piece_at(move.from_square)
            return p is not None and p.piece_type == PIECES[goal["piece"].lower()]
        return True
    if t == "mate":
        b = board.copy(stack=False)
        b.push(move)
        return True if b.is_checkmate() else None
    return None
