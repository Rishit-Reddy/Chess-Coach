"""FastAPI backend: owns the one GameManager; serves the web board, REST API and WebSocket.

The MCP server (mcp_server/) is a thin client of this API over localhost HTTP.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from engine.config import Config, load_config
from engine.db import DB
from engine.game_manager import GameError, GameManager
from engine.review import mistake_history, mistake_patterns, review_game
from engine.stockfish import EngineService, StockfishNotFound

WEB = Path(__file__).resolve().parent.parent / "web"


class NewGame(BaseModel):
    color: str = "white"
    level: int = 1
    opponent: str = "engine"


class UserMove(BaseModel):
    uci: str
    epoch: int | None = None
    ply: int | None = None


class OpponentMove(BaseModel):
    move: str
    comment: str = ""
    expected_ply: int | None = None


class Comment(BaseModel):
    text: str
    author: str = "claude"


class Action(BaseModel):
    action: str


class Undo(BaseModel):
    n: int | None = None


class Opponent(BaseModel):
    mode: str


class Position(BaseModel):
    fen: str
    title: str = "Custom position"
    user_color: str | None = None


class LessonStart(BaseModel):
    index: int = 0


class Hub:
    def __init__(self):
        self.clients: set[WebSocket] = set()

    async def send(self, ws: WebSocket, payload: dict):
        try:
            await ws.send_text(json.dumps(payload))
        except Exception:
            self.clients.discard(ws)


def create_app(cfg: Config | None = None) -> FastAPI:
    cfg = cfg or load_config()
    hub = Hub()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.cfg = cfg
        app.state.db = DB(cfg.db_file())
        app.state.engine_error = None
        app.state.gm = None
        try:
            engine = EngineService(cfg)
            await engine.start()
            app.state.engine = engine
            gm = GameManager(cfg, engine, app.state.db)
            app.state.gm = gm

            async def broadcast(ev: dict):
                state = gm.state()
                for ws in list(hub.clients):
                    await hub.send(ws, {"type": "event", "event": ev, "state": state})

            gm.listeners.append(broadcast)
        except StockfishNotFound as e:
            app.state.engine_error = str(e)
            print(e)
        yield
        if app.state.gm:
            app.state.gm._cancel_opponent()
            await app.state.engine.close()
        app.state.db.close()

    app = FastAPI(title="chess-coach", lifespan=lifespan)

    @app.exception_handler(GameError)
    async def game_error(_: Request, exc: GameError):
        return JSONResponse(exc.to_dict(), status_code=409 if exc.code == "stale" else 400)

    def gm() -> GameManager:
        m = app.state.gm
        if m is None:
            raise GameError("no_engine", app.state.engine_error or "Engine not ready.")
        return m

    # ---------------- pages ----------------
    @app.get("/")
    async def index():
        return FileResponse(WEB / "index.html", headers={"Cache-Control": "no-cache"})

    app.mount("/static", StaticFiles(directory=WEB), name="static")

    @app.get("/api/health")
    async def health():
        return {"ok": app.state.gm is not None, "pid": os.getpid(), "engine": getattr(app.state, "engine", None) and app.state.engine.path,
                "error": app.state.engine_error, "time": time.time()}

    # ---------------- game ----------------
    @app.get("/api/state")
    async def state():
        return gm().state()

    @app.get("/api/claude/state")
    async def claude_state():
        return gm().state_for_claude()

    @app.post("/api/new_game")
    async def new_game(body: NewGame):
        return await gm().new_game(body.color, body.level, body.opponent)

    @app.post("/api/move")
    async def move(body: UserMove):
        return await gm().user_move(body.uci, body.epoch, body.ply)

    @app.post("/api/opponent_move")
    async def opponent_move(body: OpponentMove):
        return await gm().opponent_move(body.move, body.comment, "claude", body.expected_ply)

    @app.post("/api/engine_reply")
    async def engine_reply():
        return await gm().force_engine_reply()

    @app.post("/api/retry")
    async def retry(body: Action):
        return await gm().retry_action(body.action)

    @app.post("/api/undo")
    async def undo(body: Undo):
        return await gm().undo(body.n)

    @app.post("/api/comment")
    async def comment(body: Comment):
        return await gm().add_comment(body.text, body.author if body.author in ("claude", "coach") else "claude")

    @app.post("/api/opponent")
    async def opponent(body: Opponent):
        return await gm().set_opponent(body.mode)

    @app.post("/api/set_position")
    async def set_position(body: Position):
        return await gm().set_position(body.fen, body.title, body.user_color)

    @app.get("/api/hint")
    async def hint(level: int = 1):
        return await gm().hint(level)

    @app.get("/api/analyze")
    async def analyze(fen: str | None = None, depth: int | None = None, multipv: int = 3):
        return await gm().analyze(fen, depth, multipv)

    @app.get("/api/engine_move")
    async def engine_move(level: int | None = None):
        return await gm().engine_suggestion(level)

    @app.get("/api/pgn", response_class=PlainTextResponse)
    async def pgn():
        return gm().pgn()

    @app.get("/api/wait")
    async def wait(since: int = 0, timeout: float = 45, types: str = "user_move,game_over,new_game,undo,takeback,lesson_started"):
        m = gm()
        m.last_claude_poll = time.time()
        await broadcast_presence(m)
        evs = await m.wait_events(since, max(0.0, min(timeout, 55.0)), set(types.split(",")) if types else None)
        m.last_claude_poll = time.time()
        return {"events": evs, "latest_seq": m.seq}

    @app.get("/api/seq")
    async def seq():
        return {"latest_seq": gm().seq}

    _presence = {"last": 0.0}

    async def broadcast_presence(m: GameManager):
        # tell browsers that Claude is connected (at most every 20 s)
        if time.time() - _presence["last"] > 20 and m.g is not None:
            _presence["last"] = time.time()
            state = m.state()
            for ws in list(hub.clients):
                await hub.send(ws, {"type": "state", "state": state})

    # ---------------- lessons / puzzles / review ----------------
    @app.get("/api/lessons")
    async def lessons():
        return gm().lesson_list()

    @app.post("/api/lessons/{name}/start")
    async def start_lesson(name: str, body: LessonStart | None = None):
        return await gm().start_lesson(name, body.index if body else 0)

    @app.post("/api/lessons/retry")
    async def lesson_retry():
        return await gm().lesson_retry()

    @app.post("/api/puzzles/next")
    async def next_puzzle():
        return await gm().start_puzzle()

    @app.get("/api/puzzles/stats")
    async def puzzle_stats():
        return app.state.db.puzzle_stats(time.time())

    @app.get("/api/review")
    async def review(game_id: int | None = None):
        r = review_game(app.state.db, game_id)
        if r.get("error"):
            raise GameError(r["error"], r["message"])
        return r

    @app.get("/api/mistakes")
    async def mistakes(limit: int = 10):
        return {"recent": mistake_history(app.state.db, limit), "patterns": mistake_patterns(app.state.db)}

    # ---------------- websocket ----------------
    @app.websocket("/ws")
    async def ws(socket: WebSocket):
        await socket.accept()
        hub.clients.add(socket)
        try:
            m = app.state.gm
            await hub.send(socket, {"type": "state", "state": m.state() if m else {"error": app.state.engine_error}})
            while True:
                msg = await socket.receive_text()
                if msg == "ping":
                    await socket.send_text(json.dumps({"type": "pong"}))
                elif msg == "state" and m:
                    await hub.send(socket, {"type": "state", "state": m.state()})
        except WebSocketDisconnect:
            pass
        finally:
            hub.clients.discard(socket)

    return app


app = create_app()
