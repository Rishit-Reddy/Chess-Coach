"""SQLite storage: games, moves (with evals and classification), comments, puzzles."""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS games (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at REAL NOT NULL,
    ended_at REAL,
    mode TEXT NOT NULL DEFAULT 'game',          -- game | lesson | puzzle
    user_color TEXT NOT NULL,
    level INTEGER NOT NULL,
    opponent TEXT NOT NULL,                     -- engine | claude
    start_fen TEXT NOT NULL,
    result TEXT,                                -- 1-0 | 0-1 | 1/2-1/2
    termination TEXT,
    pgn TEXT,
    lesson_id TEXT,
    hints_used INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS moves (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    game_id INTEGER NOT NULL REFERENCES games(id),
    ply INTEGER NOT NULL,
    epoch INTEGER NOT NULL,
    side TEXT NOT NULL,                          -- user | opponent
    mover TEXT NOT NULL,                         -- user | engine | claude | lesson
    uci TEXT NOT NULL,
    san TEXT NOT NULL,
    fen_before TEXT NOT NULL,
    fen_after TEXT NOT NULL,
    eval_before_cp INTEGER, eval_before_mate INTEGER,
    eval_after_cp INTEGER, eval_after_mate INTEGER,   -- White's point of view
    cp_loss INTEGER, wp_loss REAL,
    classification TEXT,
    best_uci TEXT, best_san TEXT, best_line TEXT,
    tags TEXT NOT NULL DEFAULT '[]',
    details TEXT NOT NULL DEFAULT '{}',
    comment TEXT,
    retracted INTEGER NOT NULL DEFAULT 0,        -- undone moves are kept for coaching
    created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS moves_game ON moves(game_id, ply);
CREATE TABLE IF NOT EXISTS comments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    game_id INTEGER NOT NULL,
    ply INTEGER NOT NULL,
    author TEXT NOT NULL,                        -- claude | coach | system
    text TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS puzzles (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    game_id INTEGER,
    fen TEXT NOT NULL UNIQUE,
    best_uci TEXT NOT NULL,
    played_uci TEXT,
    tags TEXT NOT NULL DEFAULT '[]',
    box INTEGER NOT NULL DEFAULT 0,
    due_at REAL NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    successes INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL
);
"""


class DB:
    def __init__(self, path: str | Path):
        path = Path(path)
        if str(path) != ":memory:":
            path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.executescript(SCHEMA)

    def close(self):
        self.conn.close()

    # ---- games ----
    def create_game(self, *, mode: str, user_color: str, level: int, opponent: str, start_fen: str,
                    lesson_id: str | None = None) -> int:
        cur = self.conn.execute(
            "INSERT INTO games(started_at, mode, user_color, level, opponent, start_fen, lesson_id) VALUES (?,?,?,?,?,?,?)",
            (time.time(), mode, user_color, level, opponent, start_fen, lesson_id))
        return int(cur.lastrowid)

    def update_game(self, game_id: int, **fields):
        if not fields:
            return
        cols = ", ".join(f"{k}=?" for k in fields)
        self.conn.execute(f"UPDATE games SET {cols} WHERE id=?", (*fields.values(), game_id))

    def add_hint(self, game_id: int):
        self.conn.execute("UPDATE games SET hints_used = hints_used + 1 WHERE id=?", (game_id,))

    def game(self, game_id: int) -> dict | None:
        row = self.conn.execute("SELECT * FROM games WHERE id=?", (game_id,)).fetchone()
        return dict(row) if row else None

    def latest_game_id(self, mode: str = "game") -> int | None:
        row = self.conn.execute("SELECT id FROM games WHERE mode=? ORDER BY id DESC LIMIT 1", (mode,)).fetchone()
        return int(row["id"]) if row else None

    # ---- moves ----
    def add_move(self, game_id: int, rec: dict) -> int:
        rec = dict(rec)
        rec["tags"] = json.dumps(rec.get("tags", []))
        rec["details"] = json.dumps(rec.get("details", {}))
        rec["created_at"] = time.time()
        rec["game_id"] = game_id
        cols = ", ".join(rec)
        cur = self.conn.execute(f"INSERT INTO moves({cols}) VALUES ({', '.join('?' for _ in rec)})", tuple(rec.values()))
        return int(cur.lastrowid)

    def set_move_comment(self, game_id: int, ply: int, comment: str):
        self.conn.execute("UPDATE moves SET comment=? WHERE game_id=? AND ply=? AND retracted=0",
                          (comment, game_id, ply))

    def retract_moves(self, game_id: int, from_ply: int):
        self.conn.execute("UPDATE moves SET retracted=1 WHERE game_id=? AND ply>=? AND retracted=0", (game_id, from_ply))

    def moves(self, game_id: int, include_retracted: bool = False) -> list[dict]:
        q = "SELECT * FROM moves WHERE game_id=?" + ("" if include_retracted else " AND retracted=0") + " ORDER BY ply, id"
        return [_decode(r) for r in self.conn.execute(q, (game_id,))]

    def user_moves(self, limit_games: int = 20, mode: str = "game") -> list[dict]:
        q = """SELECT m.* FROM moves m JOIN games g ON g.id = m.game_id
               WHERE m.side='user' AND g.mode=? AND g.id IN (SELECT id FROM games WHERE mode=? ORDER BY id DESC LIMIT ?)
               ORDER BY m.game_id, m.ply"""
        return [_decode(r) for r in self.conn.execute(q, (mode, mode, limit_games))]

    def recent_mistakes(self, limit: int = 10) -> list[dict]:
        q = """SELECT m.* FROM moves m JOIN games g ON g.id=m.game_id
               WHERE m.side='user' AND g.mode='game' AND m.classification IN ('inaccuracy','mistake','blunder')
               ORDER BY m.id DESC LIMIT ?"""
        return [_decode(r) for r in self.conn.execute(q, (limit,))]

    # ---- comments ----
    def add_comment(self, game_id: int, ply: int, author: str, text: str) -> int:
        cur = self.conn.execute("INSERT INTO comments(game_id, ply, author, text, created_at) VALUES (?,?,?,?,?)",
                                (game_id, ply, author, text, time.time()))
        return int(cur.lastrowid)

    def comments(self, game_id: int) -> list[dict]:
        return [dict(r) for r in self.conn.execute("SELECT * FROM comments WHERE game_id=? ORDER BY id", (game_id,))]

    # ---- puzzles ----
    def add_puzzle(self, game_id: int, fen: str, best_uci: str, played_uci: str, tags: list[str], due_at: float):
        self.conn.execute(
            """INSERT INTO puzzles(game_id, fen, best_uci, played_uci, tags, box, due_at, created_at)
               VALUES (?,?,?,?,?,0,?,?) ON CONFLICT(fen) DO NOTHING""",
            (game_id, fen, best_uci, played_uci, json.dumps(tags), due_at, time.time()))

    def next_puzzle(self, now: float) -> dict | None:
        row = self.conn.execute("SELECT * FROM puzzles WHERE due_at<=? ORDER BY due_at LIMIT 1", (now,)).fetchone()
        return _decode(row) if row else None

    def puzzle(self, pid: int) -> dict | None:
        row = self.conn.execute("SELECT * FROM puzzles WHERE id=?", (pid,)).fetchone()
        return _decode(row) if row else None

    def puzzle_stats(self, now: float) -> dict:
        r = self.conn.execute("SELECT COUNT(*) n, SUM(due_at<=?) due, MIN(due_at) next FROM puzzles", (now,)).fetchone()
        return {"total": r["n"] or 0, "due": r["due"] or 0, "next_due_at": r["next"]}

    def update_puzzle(self, pid: int, **fields):
        cols = ", ".join(f"{k}=?" for k in fields)
        self.conn.execute(f"UPDATE puzzles SET {cols} WHERE id=?", (*fields.values(), pid))


def _decode(row: sqlite3.Row) -> dict:
    d = dict(row)
    for k in ("tags", "details"):
        if k in d and isinstance(d[k], str):
            d[k] = json.loads(d[k])
    return d
