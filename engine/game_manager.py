"""GameManager: the single owner of game state.

Every move, from the browser, from Claude (MCP) or from the engine, goes through
`_apply`, which validates it with python-chess before it touches the board.

Turn ownership is enforced with two counters sent by clients:
  epoch - bumped by new game / undo / take-back / lesson start; stale requests are rejected
  ply   - the board's ply count the client believes is current
A pending engine reply is cancelled when the epoch changes.
"""

from __future__ import annotations

import asyncio
import io
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Awaitable, Callable

import chess
import chess.pgn

from . import tactics
from .classify import SYMBOL, classify
from .config import Config, level_name
from .db import DB
from .lessons import Lesson, check_static_goal, find_lesson, load_lessons
from .stockfish import MATE_CP, EngineService, Eval, win_pct


class GameError(Exception):
    def __init__(self, code: str, message: str, **extra):
        super().__init__(message)
        self.code, self.message, self.extra = code, message, extra

    def to_dict(self) -> dict:
        return {"error": self.code, "message": self.message, **self.extra}


def fmt_eval(cp: int, mate: int | None) -> str:
    if mate is not None:
        return f"#{mate}" if mate > 0 else f"#-{abs(mate)}"
    if abs(cp) >= MATE_CP:
        return "#" if cp > 0 else "#-"
    return f"{cp / 100:+.2f}"


def color_name(c: chess.Color) -> str:
    return "white" if c == chess.WHITE else "black"


def parse_move(board: chess.Board, text: str) -> chess.Move:
    """Accept UCI ("e2e4", "e7e8q") or SAN ("Nf3", "O-O", "exd5"). Never returns an illegal move."""
    s = text.strip()
    if not s:
        raise GameError("illegal", "Empty move.")
    try:
        mv = chess.Move.from_uci(s.lower())
        if mv in board.legal_moves:
            return mv
        # auto-queen a bare pawn move to the last rank
        if mv.promotion is None:
            promo = chess.Move(mv.from_square, mv.to_square, promotion=chess.QUEEN)
            if promo in board.legal_moves:
                return promo
    except ValueError:
        pass
    try:
        return board.parse_san(s.replace("0-0-0", "O-O-O").replace("0-0", "O-O"))
    except ValueError:
        pass
    legal = sorted(board.san(m) for m in board.legal_moves)
    raise GameError("illegal", f"'{s}' is not a legal move in this position. Nothing was changed.",
                    legal_moves=legal)


@dataclass
class GameState:
    id: int
    mode: str                      # game | lesson | puzzle
    board: chess.Board
    start_fen: str
    user_color: chess.Color
    level: int
    opponent: str                  # engine | claude
    epoch: int
    status: str = "playing"        # playing | retry | over | lesson_done | lesson_failed | puzzle_done
    result: str | None = None
    termination: str | None = None
    records: list[dict] = field(default_factory=list)
    comments: list[dict] = field(default_factory=list)
    retries_used: int = 0
    retry: dict | None = None
    lesson: dict | None = None
    puzzle: dict | None = None
    waiting_since: float | None = None
    hints_used: int = 0
    eval: Eval | None = None
    title: str | None = None


Listener = Callable[[dict], Awaitable[None]]


class GameManager:
    def __init__(self, cfg: Config, engine: EngineService, db: DB, lessons: dict[str, Lesson] | None = None):
        self.cfg, self.engine, self.db = cfg, engine, db
        self.lessons = lessons if lessons is not None else load_lessons()
        self.lock = asyncio.Lock()
        self.cond = asyncio.Condition()
        self.events: deque[dict] = deque(maxlen=2000)
        self.seq = 0
        self.epoch_counter = 0
        self.listeners: list[Listener] = []
        self.g: GameState | None = None
        self._opp_task: asyncio.Task | None = None
        self.last_claude_poll: float = 0.0

    # ------------------------------------------------------------------ events
    async def emit(self, type_: str, data: dict | None = None):
        g = self.g
        async with self.cond:
            self.seq += 1
            ev = {"seq": self.seq, "type": type_, "ts": time.time(), "game_id": g.id if g else None,
                  "epoch": g.epoch if g else None, "data": data or {}}
            self.events.append(ev)
            self.cond.notify_all()
        for fn in list(self.listeners):
            try:
                await fn(ev)
            except Exception:
                pass
        return ev

    async def wait_events(self, since: int, timeout: float, types: set[str] | None = None) -> list[dict]:
        def ready():
            return [e for e in self.events if e["seq"] > since and (types is None or e["type"] in types)]

        async with self.cond:
            try:
                await asyncio.wait_for(self.cond.wait_for(lambda: bool(ready())), timeout)
            except asyncio.TimeoutError:
                pass
            return ready()

    def _next_epoch(self) -> int:
        self.epoch_counter += 1
        return self.epoch_counter

    def _require(self) -> GameState:
        if self.g is None:
            raise GameError("no_game", "No game in progress. Start one with new_game.")
        return self.g

    def _cancel_opponent(self):
        if self._opp_task and not self._opp_task.done():
            self._opp_task.cancel()
        self._opp_task = None

    # ------------------------------------------------------------------ lifecycle
    async def new_game(self, color: str = "white", level: int = 1, opponent: str = "engine") -> dict:
        color = color.lower()
        if color == "random":
            import random
            color = random.choice(["white", "black"])
        if color not in ("white", "black"):
            raise GameError("bad_request", "color must be white, black or random")
        if opponent not in ("engine", "claude"):
            raise GameError("bad_request", "opponent must be 'engine' or 'claude'")
        level = max(0, min(20, int(level)))
        async with self.lock:
            self._cancel_opponent()
            board = chess.Board()
            gid = self.db.create_game(mode="game", user_color=color, level=level, opponent=opponent,
                                      start_fen=board.fen())
            self.g = GameState(id=gid, mode="game", board=board, start_fen=board.fen(),
                               user_color=chess.WHITE if color == "white" else chess.BLACK,
                               level=level, opponent=opponent, epoch=self._next_epoch())
            self.g.eval = await self.engine.evaluate(board)
            await self.emit("new_game", {"user_color": color, "level": level, "opponent": opponent})
            self._after_turn_change()
        return self.state()

    async def set_position(self, fen: str, title: str = "Custom position", user_color: str | None = None) -> dict:
        try:
            board = chess.Board(fen)
        except ValueError as e:
            raise GameError("bad_fen", f"Invalid FEN: {e}")
        if not board.is_valid():
            raise GameError("bad_fen", f"Position is not legal: {board.status()!r}")
        async with self.lock:
            self._cancel_opponent()
            uc = board.turn if user_color is None else (chess.WHITE if user_color == "white" else chess.BLACK)
            prev = self.g
            gid = self.db.create_game(mode="game", user_color=color_name(uc), level=prev.level if prev else 1,
                                      opponent=prev.opponent if prev else "engine", start_fen=board.fen(),
                                      lesson_id=title)
            self.g = GameState(id=gid, mode="game", board=board, start_fen=board.fen(), user_color=uc,
                               level=prev.level if prev else 1, opponent=prev.opponent if prev else "engine",
                               epoch=self._next_epoch(), title=title)
            self.g.eval = await self.engine.evaluate(board)
            await self.emit("new_game", {"title": title, "fen": board.fen()})
            await self._comment("system", f"Position set: {title}")
            self._after_turn_change()
        return self.state()

    # ------------------------------------------------------------------ core move application
    async def _apply(self, move: chess.Move, mover: str, comment: str | None = None, analyse: bool = True) -> dict:
        g = self._require()
        board = g.board
        if move not in board.legal_moves:  # the one gate every move passes through
            raise GameError("illegal", f"{move.uci()} is not legal here.")
        side = "user" if board.turn == g.user_color else "opponent"
        before_board = board.copy(stack=False)
        fen_before = board.fen()
        san = board.san(move)
        move_no = f"{board.fullmove_number}." if board.turn == chess.WHITE else f"{board.fullmove_number}..."
        before = await self.engine.evaluate(before_board) if analyse else None
        board.push(move)
        after = await self.engine.evaluate(board) if analyse else None
        g.eval = after
        rec: dict = {"ply": board.ply(), "move_no": move_no, "san": san, "uci": move.uci(), "side": side,
                     "mover": mover, "fen_before": fen_before, "fen_after": board.fen(), "comment": comment}
        if analyse and before is not None and after is not None:
            mover_color = not board.turn
            cls = classify(before, after, mover_color, move.uci(), self.cfg.classification)
            b_cp, b_mate = before.pov(mover_color)
            a_cp, a_mate = after.pov(mover_color)
            tags, details = ([], {})
            if side == "user":
                tags, details = tactics.tag_move(before_board, move.uci(), before.pv, after.pv, cls.label, cls.flags)
            rec.update({
                "classification": cls.label, "symbol": SYMBOL[cls.label], "cp_loss": cls.cp_loss,
                "wp_loss": round(cls.wp_loss, 1), "flags": cls.flags,
                "eval_before": fmt_eval(b_cp, b_mate), "eval_after": fmt_eval(a_cp, a_mate),
                "eval_before_white": before.to_dict(), "eval_after_white": after.to_dict(),
                "best_uci": before.best, "best_san": tactics.to_san(before_board, before.best),
                "best_line": tactics.san_line(before_board, before.pv),
                "threat_uci": after.best, "threat_san": tactics.to_san(board, after.best),
                "threat_line": tactics.san_line(board, after.pv),
                "tags": tags, "details": details, "concept": tactics.primary_concept(tags),
            })
        g.records.append(rec)
        if g.mode == "game":
            self.db.add_move(g.id, {
                "ply": rec["ply"], "epoch": g.epoch, "side": side, "mover": mover, "uci": rec["uci"], "san": san,
                "fen_before": fen_before, "fen_after": rec["fen_after"],
                "eval_before_cp": before.cp if before else None, "eval_before_mate": before.mate if before else None,
                "eval_after_cp": after.cp if after else None, "eval_after_mate": after.mate if after else None,
                "cp_loss": rec.get("cp_loss"), "wp_loss": rec.get("wp_loss"),
                "classification": rec.get("classification"), "best_uci": rec.get("best_uci"),
                "best_san": rec.get("best_san"), "best_line": rec.get("best_line"),
                "tags": rec.get("tags", []), "details": rec.get("details", {}), "comment": comment})
            if (side == "user" and rec.get("classification") in self.cfg.puzzles.from_classes
                    and rec.get("best_uci") and rec["best_uci"] != move.uci()):
                self.db.add_puzzle(g.id, fen_before, rec["best_uci"], move.uci(), rec.get("tags", []), time.time())
        return rec

    async def _check_over(self) -> bool:
        g = self._require()
        b = g.board
        if not b.is_game_over(claim_draw=True):
            return False
        outcome = b.outcome(claim_draw=True)
        g.status = "over"
        g.result = outcome.result()
        g.termination = outcome.termination.name.lower().replace("_", " ")
        g.waiting_since = None
        self.db.update_game(g.id, result=g.result, termination=g.termination, ended_at=time.time(), pgn=self.pgn())
        if outcome.winner is None:
            msg = f"Game over: draw by {g.termination}."
        elif outcome.winner == g.user_color:
            msg = f"Checkmate. You win! ({g.result})"
        else:
            msg = f"Checkmate. You lost this one ({g.result}). Open the Review tab to see the turning points."
        await self._comment("system", msg)
        await self.emit("game_over", {"result": g.result, "termination": g.termination,
                                      "winner": color_name(outcome.winner) if outcome.winner is not None else None})
        return True

    def _after_turn_change(self):
        """Hand the move to whoever owns the opponent side, if it's their turn."""
        g = self.g
        if g is None or g.mode != "game" or g.status != "playing" or g.board.turn == g.user_color:
            if g:
                g.waiting_since = None
            return
        if g.opponent == "engine":
            g.waiting_since = None
            self._cancel_opponent()
            self._opp_task = asyncio.create_task(self._engine_reply(g.epoch, g.board.ply()))
        else:
            g.waiting_since = time.time()

    async def _engine_reply(self, epoch: int, ply: int, delay: bool = True):
        try:
            if delay:
                await asyncio.sleep(self.cfg.engine.reply_delay_ms / 1000)
            async with self.lock:
                g = self.g
                if (g is None or g.epoch != epoch or g.board.ply() != ply or g.status != "playing"
                        or g.board.turn == g.user_color):
                    return
                move = await self.engine.pick_move(g.board, g.level)
                if g.epoch != epoch:
                    return
                rec = await self._apply(move, "engine")
                g.waiting_since = None
                await self.emit("opponent_move", self.report(rec))
                if not await self._check_over() and rec.get("classification") in ("mistake", "blunder"):
                    await self._comment("coach", "Your opponent just made a mistake. Look for checks, captures "
                                                 "and threats: can you punish it?")
        except asyncio.CancelledError:
            pass

    # ------------------------------------------------------------------ user actions
    async def user_move(self, uci: str, epoch: int | None = None, ply: int | None = None) -> dict:
        async with self.lock:
            g = self._require()
            if epoch is not None and epoch != g.epoch or ply is not None and ply != g.board.ply():
                raise GameError("stale", "The position changed. Refreshing the board.")
            if g.status == "retry":
                raise GameError("retry_pending", "Choose 'Take back' or 'Play on' first.")
            if g.status not in ("playing",):
                raise GameError("not_playing", "This game/exercise is finished. Start a new one.")
            if g.board.turn != g.user_color:
                raise GameError("not_your_turn", "Wait for your opponent's move.")
            move = parse_move(g.board, uci)
            if g.mode == "lesson":
                await self._lesson_move(move)
            elif g.mode == "puzzle":
                await self._puzzle_move(move)
            else:
                rec = await self._apply(move, "user")
                await self.emit("user_move", self.report(rec))
                if await self._check_over():
                    pass
                elif self._should_offer_retry(rec):
                    g.status = "retry"
                    g.retry = {"ply": rec["ply"], "san": rec["san"], "label": rec["classification"],
                               "threat_uci": rec.get("threat_uci"), "threat_san": rec.get("threat_san"),
                               "best_uci": rec.get("best_uci"), "best_san": rec.get("best_san"),
                               "details": rec.get("details", {}), "concept": rec.get("concept")}
                    await self.emit("retry_offered", g.retry)
                else:
                    if rec.get("classification") in ("inaccuracy", "mistake", "blunder"):
                        await self._auto_note(rec)
                    self._after_turn_change()
        return self.state()

    def _should_offer_retry(self, rec: dict) -> bool:
        g = self.g
        c = self.cfg.coaching
        return (c.retry_enabled and rec.get("classification") in c.retry_on
                and g.retries_used < c.max_retries_per_game and len(g.board.move_stack) > 0)

    async def _auto_note(self, rec: dict):
        label = rec["classification"]
        text = f"{rec['move_no']}{rec['san']}{rec['symbol']}: {label}."
        if rec.get("best_san"):
            text += f" {rec['best_san']} was better."
        first = next(iter(rec.get("details", {}).values()), None)
        if first:
            text += f" {first}"
        await self._comment("coach", text)

    async def retry_action(self, action: str) -> dict:
        async with self.lock:
            g = self._require()
            if g.status != "retry":
                raise GameError("no_retry", "There is nothing to retry right now.")
            if action == "takeback":
                g.board.pop()
                g.records.pop()
                self.db.retract_moves(g.id, g.board.ply() + 1)
                g.retries_used += 1
                g.status, g.retry = "playing", None
                g.epoch = self._next_epoch()
                g.eval = await self.engine.evaluate(g.board)
                await self._comment("system", "Move taken back. Find a safer move!")
                await self.emit("takeback", {"ply": g.board.ply()})
            elif action == "play_on":
                rec = g.records[-1]
                g.status, g.retry = "playing", None
                await self._auto_note(rec)
                await self.emit("play_on", {"ply": g.board.ply()})
                self._after_turn_change()
            else:
                raise GameError("bad_request", "action must be 'takeback' or 'play_on'")
        return self.state()

    async def undo(self, n: int | None = None) -> dict:
        """n=None: undo back to your previous turn (the browser button). n=k: undo exactly k plies (MCP)."""
        async with self.lock:
            g = self._require()
            if g.mode != "game":
                raise GameError("bad_request", "Undo is for games; use 'Try again' in lessons and practice.")
            self._cancel_opponent()
            stack = len(g.board.move_stack)
            if n is None:
                n = 2 if g.board.turn == g.user_color and g.status != "retry" else 1
            n = max(0, min(int(n), stack))
            if n == 0:
                raise GameError("nothing_to_undo", "There are no moves to undo.")
            for _ in range(n):
                g.board.pop()
                if g.records:
                    g.records.pop()
            self.db.retract_moves(g.id, g.board.ply() + 1)
            if g.status == "over":
                self.db.update_game(g.id, result=None, termination=None, ended_at=None)
            g.status, g.retry, g.result, g.termination = "playing", None, None, None
            g.epoch = self._next_epoch()
            g.eval = await self.engine.evaluate(g.board)
            await self.emit("undo", {"plies": n, "ply": g.board.ply()})
            self._after_turn_change()
        return self.state()

    async def opponent_move(self, text: str, comment: str = "", by: str = "claude",
                            expected_ply: int | None = None) -> dict:
        async with self.lock:
            g = self._require()
            if g.mode != "game":
                raise GameError("bad_request", "Lessons and practice play the opponent's moves automatically.")
            if g.status == "retry":
                raise GameError("retry_pending", "The student is deciding whether to take back their mistake. Wait.")
            if g.status != "playing":
                raise GameError("not_playing", f"The game is {g.status}.")
            if g.board.turn == g.user_color:
                raise GameError("not_your_turn", "It is the student's turn, not yours. Call wait_for_my_move.")
            if g.opponent != "claude":
                raise GameError("engine_plays", "Stockfish plays the opponent in this game. "
                                                "Call set_opponent('claude') to take over, or just post comments.")
            if expected_ply is not None and expected_ply != g.board.ply():
                raise GameError("stale", "The position changed. Call get_state.")
            move = parse_move(g.board, text)
            rec = await self._apply(move, by, comment=comment or None)
            g.waiting_since = None
            if comment:
                await self._comment(by, comment, ply=rec["ply"])
            await self.emit("opponent_move", self.report(rec))
            await self._check_over()
        return self.state()

    async def force_engine_reply(self) -> dict:
        """Browser fallback when Claude is slow: Stockfish moves for the opponent once."""
        async with self.lock:
            g = self._require()
            if g.mode != "game" or g.status != "playing" or g.board.turn == g.user_color:
                raise GameError("bad_request", "It's not the opponent's turn.")
            epoch, ply = g.epoch, g.board.ply()
        await self._engine_reply(epoch, ply, delay=False)
        return self.state()

    async def set_opponent(self, mode: str) -> dict:
        if mode not in ("engine", "claude"):
            raise GameError("bad_request", "mode must be 'engine' or 'claude'")
        async with self.lock:
            g = self._require()
            g.opponent = mode
            self.db.update_game(g.id, opponent=mode)
            self._cancel_opponent()
            await self.emit("opponent_changed", {"opponent": mode})
            self._after_turn_change()
        return self.state()

    async def _comment(self, author: str, text: str, ply: int | None = None):
        g = self._require()
        ply = g.board.ply() if ply is None else ply
        c = {"author": author, "text": text, "ply": ply, "ts": time.time()}
        g.comments.append(c)
        if g.mode == "game":
            self.db.add_comment(g.id, ply, author, text)
            if author == "claude":
                self.db.set_move_comment(g.id, ply, text)
        await self.emit("comment", c)

    async def add_comment(self, text: str, author: str = "claude") -> dict:
        text = text.strip()
        if not text:
            raise GameError("bad_request", "Empty comment.")
        async with self.lock:
            await self._comment(author, text[:2000])
        return {"ok": True}

    # ------------------------------------------------------------------ hints and analysis
    async def hint(self, level: int = 1) -> dict:
        level = max(1, min(3, int(level)))
        async with self.lock:
            g = self._require()
            if g.status != "playing" or g.board.turn != g.user_color:
                raise GameError("bad_request", "Hints are available on your turn.")
            board = g.board.copy(stack=False)
            if g.mode == "lesson":
                return self._lesson_hint(level)
            ev = await self.engine.evaluate(board)
            g.hints_used += 1
            if g.mode == "game":
                self.db.add_hint(g.id)
        if not ev.best:
            return {"level": level, "text": "No moves available."}
        mv = chess.Move.from_uci(ev.best)
        piece = board.piece_at(mv.from_square)
        out = {"level": level, "text": tactics.hint_idea(board, ev.best, ev.pv)}
        if level >= 2:
            out["square"] = chess.square_name(mv.from_square)
            out["text"] += f" Look at your {tactics.NAMES[piece.piece_type]} on {chess.square_name(mv.from_square)}."
        if level >= 3:
            out["arrow"] = [chess.square_name(mv.from_square), chess.square_name(mv.to_square)]
            out["san"] = board.san(mv)
            out["text"] = f"Stockfish suggests {board.san(mv)}."
        return out

    async def analyze(self, fen: str | None = None, depth: int | None = None, multipv: int = 3) -> dict:
        if fen:
            try:
                board = chess.Board(fen)
            except ValueError as e:
                raise GameError("bad_fen", f"Invalid FEN: {e}")
        else:
            board = self._require().board.copy(stack=False)
        depth = max(1, min(int(depth or self.cfg.engine.analysis_depth), 22))
        multipv = max(1, min(int(multipv), 8))
        lines = await self.engine.analyse(board, depth=depth, multipv=multipv)
        mover = board.turn
        return {
            "fen": board.fen(), "side_to_move": color_name(mover), "depth": depth,
            "lines": [{"rank": i + 1, "move": tactics.to_san(board, ln.best), "uci": ln.best,
                       "eval_white": fmt_eval(ln.cp, ln.mate),
                       "eval_for_side_to_move": fmt_eval(*ln.pov(mover)),
                       "line": tactics.san_line(board, ln.pv, 8)} for i, ln in enumerate(lines)],
            "status": "game over" if board.is_game_over() else "ok",
        }

    async def engine_suggestion(self, level: int | None = None) -> dict:
        g = self._require()
        board = g.board.copy()
        if board.is_game_over():
            raise GameError("not_playing", "The game is over.")
        lvl = g.level if level is None else max(0, min(20, int(level)))
        mv = await self.engine.pick_move(board, lvl)
        ev = await self.engine.evaluate(board)
        return {"move": board.san(mv), "uci": mv.uci(), "level": lvl, "level_name": level_name(self.cfg, lvl),
                "is_engine_best": mv.uci() == ev.best, "engine_best": tactics.to_san(board, ev.best)}

    # ------------------------------------------------------------------ lessons
    def lesson_list(self) -> list[dict]:
        return [l.summary() for l in self.lessons.values()]

    async def start_lesson(self, name: str, index: int = 0) -> dict:
        lesson = find_lesson(self.lessons, name)
        if lesson is None:
            raise GameError("not_found", f"No lesson called '{name}'.", lessons=[l.id for l in self.lessons.values()])
        index = max(0, min(int(index), len(lesson.positions) - 1))
        pos = lesson.positions[index]
        async with self.lock:
            self._cancel_opponent()
            board = chess.Board(pos["fen"])
            gid = self.db.create_game(mode="lesson", user_color=color_name(board.turn), level=20, opponent="engine",
                                      start_fen=board.fen(), lesson_id=lesson.id)
            self.g = GameState(id=gid, mode="lesson", board=board, start_fen=board.fen(), user_color=board.turn,
                               level=20, opponent="engine", epoch=self._next_epoch(), title=lesson.title)
            self.g.lesson = {"id": lesson.id, "title": lesson.title, "concept": lesson.concept,
                             "intro": lesson.intro, "index": index, "total": len(lesson.positions),
                             "task": pos["task"], "goal": pos["goal"], "solution": pos.get("solution", []),
                             "hint": pos.get("hint", ""), "explain": pos.get("explain", ""), "step": 0,
                             "message": None, "arrow": None}
            self.g.eval = await self.engine.evaluate(board)
            await self.emit("lesson_started", {"id": lesson.id, "index": index, "task": pos["task"]})
        return self.state()

    def _lesson_hint(self, level: int) -> dict:
        les = self.g.lesson
        out = {"level": level, "text": les["hint"] or "Look at every check, capture and threat."}
        sol = les["solution"]
        step = les["step"]
        if level >= 2 and step < len(sol):
            mv = chess.Move.from_uci(sol[step])
            out["square"] = chess.square_name(mv.from_square)
        if level >= 3 and step < len(sol):
            mv = chess.Move.from_uci(sol[step])
            out["arrow"] = [chess.square_name(mv.from_square), chess.square_name(mv.to_square)]
            out["san"] = self.g.board.san(mv)
            out["text"] = f"Try {out['san']}."
        return out

    async def _lesson_move(self, move: chess.Move):
        g = self.g
        les = g.lesson
        goal = les["goal"]
        gtype = goal["type"]
        sol = les["solution"]
        step = les["step"]
        board_before = g.board.copy(stack=False)
        verdict = check_static_goal(goal, g.board, move)
        on_script = step < len(sol) and move.uci() == sol[step]
        rec = await self._apply(move, "user", analyse=False)
        await self.emit("user_move", {"san": rec["san"], "uci": rec["uci"], "ply": rec["ply"]})

        async def fail(reason: str):
            # arrow = a good move for the student in the position they faced (model answer first)
            good = sol[step] if step < len(sol) else (await self.engine.evaluate(board_before)).best
            les["arrow"] = None
            if good:
                b = chess.Move.from_uci(good)
                les["arrow"] = [chess.square_name(b.from_square), chess.square_name(b.to_square)]
            g.status = "lesson_failed"
            les["message"] = reason
            await self.emit("lesson_result", {"success": False, "message": reason})

        async def succeed(extra: str = ""):
            g.status = "lesson_done"
            les["message"] = (extra + " " + les["explain"]).strip()
            les["arrow"] = None
            await self.emit("lesson_result", {"success": True, "message": les["message"]})

        if gtype in ("any", "accept", "capture"):
            if verdict:
                alt = "" if on_script or not sol else f"Also correct! (The model answer was {board_before.san(chess.Move.from_uci(sol[0]))}.)"
                await succeed(alt)
            else:
                await fail(self._lesson_fail_text(goal, board_before, move))
            return
        if gtype == "eval":
            ev = await self.engine.evaluate(g.board)
            cp, _ = ev.pov(g.user_color)
            if cp >= goal["min_cp"] or (ev.terminal == "checkmate" and cp > 0):
                await succeed("" if on_script else "Also wins!")
            else:
                await fail(f"Not quite: after {rec['san']} the position is about {fmt_eval(cp, None)} for you. "
                           f"Look for a move that wins material.")
            return
        if gtype == "mate":
            if verdict:
                await succeed()
                return
            if on_script and step + 1 < len(sol):
                reply = chess.Move.from_uci(sol[step + 1])
                await self._lesson_reply(reply)
                les["step"] = step + 2
                return
            await fail(f"{rec['san']} doesn't force checkmate. Look for checks first!")
            return
        if gtype == "checkmate_game":
            if g.board.is_checkmate():
                await succeed(f"Checkmate in {len([r for r in g.records if r['side'] == 'user'])} moves!")
                return
            if g.board.is_game_over(claim_draw=True):
                why = "stalemate (the king had no moves but was not in check)" if g.board.is_stalemate() else "a draw"
                await fail(f"Oops: {why}. Try again, and always leave the king a square until you can give check.")
                return
            ev = await self.engine.evaluate(g.board)
            if ev.best:
                await self._lesson_reply(chess.Move.from_uci(ev.best))
            return
        await fail("Unknown lesson goal.")

    async def _lesson_reply(self, move: chess.Move):
        rec = await self._apply(move, "lesson", analyse=False)
        await self.emit("opponent_move", {"san": rec["san"], "uci": rec["uci"], "ply": rec["ply"]})

    @staticmethod
    def _lesson_fail_text(goal: dict, board: chess.Board, move: chess.Move) -> str:
        t = goal["type"]
        if t == "capture":
            return f"{board.san(move)} doesn't capture on {goal['target']}. Find the piece that can reach it."
        if t == "accept":
            return f"{board.san(move)} is legal, but it isn't what this lesson is about. Re-read the task."
        return "Not quite. Try again."

    async def lesson_retry(self) -> dict:
        g = self._require()
        if g.mode != "lesson":
            raise GameError("bad_request", "Not in a lesson.")
        return await self.start_lesson(g.lesson["id"], g.lesson["index"])

    # ------------------------------------------------------------------ puzzles (spaced repetition)
    async def start_puzzle(self) -> dict:
        p = self.db.next_puzzle(time.time())
        if p is None:
            return {"puzzle": None, "stats": self.db.puzzle_stats(time.time()),
                    "message": "No practice positions are due. Play a game; your mistakes become puzzles."}
        async with self.lock:
            self._cancel_opponent()
            board = chess.Board(p["fen"])
            gid = self.db.create_game(mode="puzzle", user_color=color_name(board.turn), level=20, opponent="engine",
                                      start_fen=board.fen())
            self.g = GameState(id=gid, mode="puzzle", board=board, start_fen=board.fen(), user_color=board.turn,
                               level=20, opponent="engine", epoch=self._next_epoch(), title="Practice")
            played = chess.Move.from_uci(p["played_uci"]) if p.get("played_uci") else None
            self.g.puzzle = {"id": p["id"], "best_uci": p["best_uci"], "tags": p["tags"], "box": p["box"],
                             "played_san": board.san(played) if played and played in board.legal_moves else None,
                             "message": None, "arrow": None, "success": None}
            self.g.eval = await self.engine.evaluate(board)
            await self.emit("puzzle_started", {"id": p["id"]})
        return self.state()

    async def _puzzle_move(self, move: chess.Move):
        g = self.g
        pz = g.puzzle
        board_before = g.board.copy(stack=False)
        before = await self.engine.evaluate(board_before)
        rec = await self._apply(move, "user", analyse=False)
        ok = move.uci() == pz["best_uci"]
        if not ok:
            after = await self.engine.evaluate(g.board)
            cls = classify(before, after, g.user_color, move.uci(), self.cfg.classification)
            ok = cls.label in ("best", "good")
        best = chess.Move.from_uci(pz["best_uci"])
        intervals = self.cfg.puzzles.intervals_days
        p = self.db.puzzle(pz["id"])
        if ok:
            box = min(p["box"] + 1, len(intervals) - 1)
            msg = "Correct! " + ("That's the move." if move.uci() == pz["best_uci"]
                                 else f"Also good. The engine's first choice was {board_before.san(best)}.")
        else:
            box = 0
            msg = f"Not this time. The answer was {board_before.san(best)}. You'll see this position again soon."
            pz["arrow"] = [chess.square_name(best.from_square), chess.square_name(best.to_square)]
        self.db.update_puzzle(pz["id"], box=box, due_at=time.time() + intervals[box] * 86400,
                              attempts=p["attempts"] + 1, successes=p["successes"] + (1 if ok else 0))
        pz["success"], pz["message"] = ok, msg
        g.status = "puzzle_done"
        await self.emit("puzzle_result", {"success": ok, "message": msg, "san": rec["san"]})

    # ------------------------------------------------------------------ reporting
    def report(self, rec: dict) -> dict:
        """Compact description of one move for Claude (small, so it doesn't eat the context window)."""
        keys = ["ply", "move_no", "san", "uci", "side", "mover", "classification", "symbol", "cp_loss", "wp_loss",
                "eval_before", "eval_after", "best_san", "best_line", "threat_san", "threat_line", "tags",
                "details", "concept", "flags"]
        return {k: rec[k] for k in keys if rec.get(k) not in (None, [], {}, "")}

    def pgn(self) -> str:
        g = self._require()
        game = chess.pgn.Game()
        game.headers["Event"] = g.title or ("Lesson" if g.mode == "lesson" else "Training game")
        game.headers["Site"] = "chess-coach (local)"
        game.headers["Date"] = time.strftime("%Y.%m.%d")
        you, opp = "You", ("Claude" if g.opponent == "claude" else f"Stockfish ({level_name(self.cfg, g.level)})")
        game.headers["White"], game.headers["Black"] = (you, opp) if g.user_color == chess.WHITE else (opp, you)
        game.headers["Result"] = g.result or "*"
        if g.start_fen != chess.STARTING_FEN:
            game.setup(chess.Board(g.start_fen))
        node = game
        for mv, rec in zip(g.board.move_stack, g.records):
            node = node.add_variation(mv)
            notes = []
            if rec.get("symbol"):
                notes.append(f"{rec['classification']}; better was {rec.get('best_san')}" if rec["side"] == "user"
                             and rec.get("classification") in ("inaccuracy", "mistake", "blunder") else "")
            if rec.get("comment"):
                notes.append(rec["comment"])
            text = " ".join(n for n in notes if n)
            if text:
                node.comment = text
        out = io.StringIO()
        print(game, file=out, end="\n")
        return out.getvalue()

    def material(self) -> dict:
        g = self._require()
        b = g.board
        start = {chess.PAWN: 8, chess.KNIGHT: 2, chess.BISHOP: 2, chess.ROOK: 2, chess.QUEEN: 1}
        captured = {"white": [], "black": []}  # pieces of that colour that are missing
        for color in (chess.WHITE, chess.BLACK):
            for pt, n in start.items():
                missing = n - len(b.pieces(pt, color))
                captured[color_name(color)] += [chess.piece_symbol(pt)] * max(0, missing)
        return {"balance_for_you": tactics.balance(b, g.user_color), "missing": captured}

    def dests(self) -> dict[str, list[str]]:
        g = self.g
        if g is None or g.status != "playing" or g.board.turn != g.user_color:
            return {}
        out: dict[str, list[str]] = {}
        for m in g.board.legal_moves:
            out.setdefault(chess.square_name(m.from_square), []).append(chess.square_name(m.to_square))
        return out

    def state(self, compact: bool = False) -> dict:
        g = self.g
        if g is None:
            return {"game": None, "lessons": self.lesson_list()}
        b = g.board
        last = b.move_stack[-1] if b.move_stack else None
        check_sq = b.king(b.turn) if b.is_check() else None
        ev = g.eval
        moves = [{"ply": r["ply"], "no": r["move_no"], "san": r["san"], "side": r["side"], "label": r.get("classification"),
                  "symbol": r.get("symbol", ""), "mover": r["mover"]} for r in g.records]
        claude_connected = time.time() - self.last_claude_poll < 75
        s = {
            "game": {
                "id": g.id, "mode": g.mode, "title": g.title, "epoch": g.epoch, "ply": b.ply(),
                "fen": b.fen(), "turn": color_name(b.turn), "user_color": color_name(g.user_color),
                "your_turn": b.turn == g.user_color and g.status == "playing",
                "level": g.level, "level_name": level_name(self.cfg, g.level), "opponent": g.opponent,
                "status": g.status, "result": g.result, "termination": g.termination,
                "in_check": b.is_check(), "check_square": chess.square_name(check_sq) if check_sq is not None else None,
                "last_move": [chess.square_name(last.from_square), chess.square_name(last.to_square)] if last else None,
                "moves": moves,
                "eval": {"white": fmt_eval(ev.cp, ev.mate), "cp": ev.cp, "mate": ev.mate,
                         "win_pct_white": round(win_pct(ev.cp), 1), "terminal": ev.terminal} if ev else None,
                "retry": g.retry, "lesson": g.lesson, "puzzle": g.puzzle,
                "waiting_for_claude": g.waiting_since is not None,
                "waiting_seconds": round(time.time() - g.waiting_since, 1) if g.waiting_since else None,
                "claude_connected": claude_connected, "hints_used": g.hints_used,
                "material": self.material(),
            },
        }
        if not compact:
            s["game"]["dests"] = self.dests()
            s["game"]["comments"] = g.comments[-200:]
            s["game"]["can_undo"] = g.mode == "game" and len(b.move_stack) > 0
        return s

    def state_for_claude(self) -> dict:
        """What get_state returns to Claude: the facts, plus legal moves, in compact form."""
        g = self._require()
        b = g.board
        history = chess.Board(g.start_fen).variation_san(b.move_stack) if b.move_stack else ""
        out = {
            "game_id": g.id, "mode": g.mode, "fen": b.fen(), "board": str(b),
            "you_play": color_name(not g.user_color), "student_plays": color_name(g.user_color),
            "side_to_move": color_name(b.turn), "status": g.status,
            "whose_turn": "student" if b.turn == g.user_color else ("claude" if g.opponent == "claude" else "engine"),
            "opponent": g.opponent, "level": g.level, "level_name": level_name(self.cfg, g.level),
            "moves": history or "(none)", "in_check": b.is_check(),
            "eval_white": fmt_eval(g.eval.cp, g.eval.mate) if g.eval else None,
            "material_for_student": tactics.balance(b, g.user_color),
            "legal_moves": sorted(b.san(m) for m in b.legal_moves),
            "result": g.result, "retry_pending": g.retry is not None,
        }
        if g.lesson:
            out["lesson"] = {k: g.lesson[k] for k in ("id", "title", "task", "index", "total", "message")}
        if g.records and g.records[-1]["side"] == "user":
            out["last_student_move"] = self.report(g.records[-1])
        return out
