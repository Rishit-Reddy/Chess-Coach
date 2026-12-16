"""MCP server (stdio) that lets Claude play and coach through the local backend.

Architecture: the FastAPI backend owns the game. This process is a thin HTTP client
of it on localhost. If the backend isn't running, the first tool call starts it in the
background, so the board keeps working even after Claude disconnects.
"""

from __future__ import annotations

import asyncio
import logging
import os
import subprocess
import sys
import time
from pathlib import Path

import httpx
from mcp.server.mcpserver import MCPServer

from engine.config import load_config

ROOT = Path(__file__).resolve().parent.parent
CFG = load_config()
BASE = os.environ.get("CHESS_COACH_URL", f"http://{CFG.server.host}:{CFG.server.port}")

INSTRUCTIONS = """You are a patient chess coach and opponent for a complete beginner, who plays on a web board.
Never describe the position from memory: read it with get_state / analyze / wait_for_my_move.
Loop: wait_for_my_move -> comment briefly on the student's move (post_comment, or the comment field of make_move)
-> if you play the opponent, choose a move (engine_move gives a level-appropriate move) -> make_move.
Keep in-game comments to 1-2 short sentences, name the concept (fork, pin, development...), and save long
explanations for review_game. Follow CLAUDE.md in the chess-coach project for the full coaching rules."""

mcp = MCPServer("chess-coach", instructions=INSTRUCTIONS, log_level="WARNING")
logging.getLogger("httpx").setLevel(logging.WARNING)

_client: httpx.AsyncClient | None = None
_cursor: dict = {"seq": None, "reported": {}}
_ready = {"ok": False}


async def client() -> httpx.AsyncClient:
    global _client
    if _client is None:
        _client = httpx.AsyncClient(base_url=BASE, timeout=httpx.Timeout(70.0, connect=3.0))
    if not _ready["ok"]:
        await ensure_backend()
        _ready["ok"] = True
    return _client


async def ensure_backend():
    """Start the backend in the background if nothing answers on the port."""
    async with httpx.AsyncClient(base_url=BASE, timeout=2.0) as c:
        try:
            if (await c.get("/api/health")).status_code == 200:
                return
        except httpx.HTTPError:
            pass
    log = ROOT / "data" / "backend.log"
    log.parent.mkdir(exist_ok=True)
    kwargs: dict = {"cwd": ROOT, "stdout": open(log, "a"), "stderr": subprocess.STDOUT, "stdin": subprocess.DEVNULL}
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    subprocess.Popen([sys.executable, "-m", "api"], **kwargs)
    async with httpx.AsyncClient(base_url=BASE, timeout=2.0) as c:
        for _ in range(60):
            await asyncio.sleep(0.25)
            try:
                if (await c.get("/api/health")).status_code == 200:
                    return
            except httpx.HTTPError:
                continue
    raise RuntimeError(f"Could not start the chess backend. See {log}")


async def call(method: str, path: str, **kw) -> dict:
    try:
        c = await client()
        try:
            r = await c.request(method, path, **kw)
        except httpx.ConnectError:  # backend was stopped: start it again once
            _ready["ok"] = False
            c = await client()
            r = await c.request(method, path, **kw)
    except Exception as e:  # backend down, Stockfish missing...
        return {"error": "backend_unavailable", "message": str(e)}
    try:
        data = r.json()
    except ValueError:
        data = {"text": r.text}
    if r.status_code >= 400 and isinstance(data, dict):
        data.setdefault("error", "request_failed")
    return data


def _short_state(res: dict) -> dict:
    """make_move / new_game etc. return the full UI snapshot; hand Claude only what matters."""
    if "error" in res:
        return res
    g = res.get("game") or {}
    return {"ok": True, "fen": g.get("fen"), "status": g.get("status"), "student_to_move": g.get("your_turn"),
            "result": g.get("result"), "last_move": g.get("moves", [{}])[-1].get("san") if g.get("moves") else None,
            "board_url": BASE}


# ---------------------------------------------------------------------------- tools
@mcp.tool()
async def new_game(my_color: str = "white", skill_level: int = 1, opponent: str = "claude") -> dict:
    """Start a new game. my_color is the STUDENT's colour (white/black/random).
    skill_level 0-20: 0 Newcomer, 1 Beginner, 2 Casual (human-like weak play); 3-20 Stockfish Skill Level.
    opponent: 'claude' (you choose every opponent move with make_move) or 'engine' (Stockfish replies instantly
    and you only coach with post_comment)."""
    res = await call("POST", "/api/new_game", json={"color": my_color, "level": skill_level, "opponent": opponent})
    _cursor["seq"] = None
    out = _short_state(res)
    if "error" not in out:
        out["tell_the_student"] = f"Open {BASE} in a browser to see the board."
    return out


@mcp.tool()
async def get_state() -> dict:
    """Current position: FEN, ASCII board, side to move, whose turn (student/claude/engine), move history (SAN),
    status, evaluation, material, legal moves, and the analysis of the student's last move."""
    return await call("GET", "/api/claude/state")


@mcp.tool()
async def legal_moves() -> dict:
    """Legal moves (SAN) in the current position."""
    st = await call("GET", "/api/claude/state")
    if "error" in st:
        return st
    return {"side_to_move": st["side_to_move"], "legal_moves": st["legal_moves"]}


@mcp.tool()
async def wait_for_my_move(timeout_s: int = 45) -> dict:
    """Block until the student moves (or timeout_s, max 50). Returns the student's move with eval before/after,
    centipawn loss, win-% loss, classification (best/good/inaccuracy/mistake/blunder), mate flags, Stockfish's best
    move and line, the opponent's threat now, detected concepts (fork, pin, hanging piece...) and whose turn it is.
    status 'waiting' means nothing happened yet: just call it again."""
    timeout_s = max(1, min(int(timeout_s), 50))
    st = await call("GET", "/api/claude/state")
    if "error" in st:
        return st
    gid = st["game_id"]
    if st["status"] == "over":
        return {"status": "game_over", "result": st["result"], "moves": st["moves"],
                "next": "Congratulate or console briefly, then offer review_game."}
    if _cursor["seq"] is None:
        _cursor["seq"] = (await call("GET", "/api/seq")).get("latest_seq", 0)
    if st["whose_turn"] == "claude" and st.get("retry_pending"):
        # the app paused the game for the student; block until they take back or play on
        res = await call("GET", "/api/wait", params={"since": _cursor["seq"], "timeout": timeout_s,
                                                     "types": "play_on,takeback,new_game,undo,lesson_started"},
                         timeout=timeout_s + 15)
        if "error" in res:
            return res
        _cursor["seq"] = res["latest_seq"]
        if not res["events"]:
            return {"status": "student_deciding",
                    "note": "The student is deciding whether to take back their mistake. Call wait_for_my_move again."}
        st = await call("GET", "/api/claude/state")
        gid = st["game_id"]
    last = st.get("last_student_move")
    reported = _cursor["reported"].get(gid, 0)
    if st["whose_turn"] == "claude":
        out = {"status": "your_move", "student_move": last if last and last["ply"] > reported else None,
               "fen": st["fen"], "legal_moves": st["legal_moves"], "moves": st["moves"]}
        if last:
            _cursor["reported"][gid] = max(reported, last["ply"])
        return out
    res = await call("GET", "/api/wait", params={"since": _cursor["seq"], "timeout": timeout_s},
                     timeout=timeout_s + 15)
    if "error" in res:
        return res
    _cursor["seq"] = res["latest_seq"]
    evs = res["events"]
    if not evs:
        return {"status": "waiting", "note": "No move yet. Call wait_for_my_move again."}
    kinds = [e["type"] for e in evs]
    if any(k in kinds for k in ("new_game", "undo", "takeback", "lesson_started")):
        st = await call("GET", "/api/claude/state")
        return {"status": "position_changed", "why": [k for k in kinds if k != "user_move"],
                "note": "The board changed (new game / undo / take-back). Re-read get_state before commenting.",
                "fen": st.get("fen"), "whose_turn": st.get("whose_turn")}
    user_moves = [e["data"] for e in evs if e["type"] == "user_move"]
    out: dict = {"status": "student_moved", "student_moves": user_moves}
    if user_moves:
        _cursor["reported"][gid] = max(_cursor["reported"].get(gid, 0), user_moves[-1].get("ply", 0))
    st = await call("GET", "/api/claude/state")
    if st.get("opponent") == "engine" and st.get("whose_turn") != "student" and st.get("status") == "playing":
        # Stockfish replies on its own in a moment; include it so the comment can mention it.
        r2 = await call("GET", "/api/wait", params={"since": _cursor["seq"], "timeout": 3, "types": "opponent_move"})
        if r2.get("events"):
            out["engine_replied"] = r2["events"][-1]["data"].get("san")
        st = await call("GET", "/api/claude/state")
    if "game_over" in kinds or st.get("status") == "over":
        out["game_over"] = {"result": st.get("result")}
    out.update({"whose_turn": st.get("whose_turn"), "fen": st.get("fen"), "status_now": st.get("status")})
    if st.get("retry_pending"):
        out["retry_pending"] = True
        out["note"] = ("The app paused the game and asked the student to find the problem (take back or play on). "
                       "Encourage them to look for the threat; don't give the answer immediately.")
    if st.get("whose_turn") == "claude":
        out["legal_moves"] = st.get("legal_moves")
    return out


@mcp.tool()
async def analyze(fen: str | None = None, depth: int = 12, multipv: int = 3) -> dict:
    """Stockfish's top `multipv` lines (max 8) with evals for the current position or a given FEN."""
    params = {"depth": depth, "multipv": multipv}
    if fen:
        params["fen"] = fen
    return await call("GET", "/api/analyze", params=params)


@mcp.tool()
async def engine_move(skill_level: int | None = None) -> dict:
    """Stockfish's suggested move for the side to move at a given strength (default: the game's level).
    Use it to pick your move as the opponent; it says whether that's also the engine's best move."""
    params = {} if skill_level is None else {"level": skill_level}
    return await call("GET", "/api/engine_move", params=params)


@mcp.tool()
async def make_move(uci_or_san: str, comment: str = "") -> dict:
    """Play your (the opponent's) move, e.g. 'e7e5' or 'Nf6'. The move is validated by python-chess;
    an illegal move returns an error with the legal moves and is never applied. `comment` appears in the
    student's coach panel (1-2 sentences)."""
    res = await call("POST", "/api/opponent_move", json={"move": uci_or_san, "comment": comment})
    return _short_state(res) if "error" not in res else res


@mcp.tool()
async def post_comment(text: str) -> dict:
    """Send a short coaching message to the side panel without moving."""
    return await call("POST", "/api/comment", json={"text": text, "author": "claude"})


@mcp.tool()
async def set_position(fen: str, lesson_title: str = "Custom position", student_color: str | None = None) -> dict:
    """Set up any legal position (e.g. a custom lesson). The student plays the side to move unless
    student_color is given."""
    res = await call("POST", "/api/set_position",
                     json={"fen": fen, "title": lesson_title, "user_color": student_color})
    return _short_state(res)


@mcp.tool()
async def start_lesson(name: str, position: int = 0) -> dict:
    """Start a built-in lesson: pieces, check_vs_checkmate, opening_principles, fork, pin, skewer, back_rank,
    kq_vs_k, kr_vs_k (fuzzy names like 'back-rank' or 'K+Q' work). The app checks the student's answers."""
    res = await call("POST", f"/api/lessons/{name}/start", json={"index": position})
    if "error" in res:
        return res
    les = res["game"]["lesson"]
    return {"ok": True, "lesson": les["title"], "position": f"{les['index'] + 1}/{les['total']}",
            "task": les["task"], "intro": les["intro"], "fen": res["game"]["fen"]}


@mcp.tool()
async def undo(n: int = 1) -> dict:
    """Take back the last n half-moves (plies)."""
    return _short_state(await call("POST", "/api/undo", json={"n": n}))


@mcp.tool()
async def set_opponent(mode: str) -> dict:
    """Switch who plays the opponent mid-game: 'claude' (you) or 'engine' (Stockfish, instant)."""
    return _short_state(await call("POST", "/api/opponent", json={"mode": mode}))


@mcp.tool()
async def get_mistake_history(limit: int = 10) -> dict:
    """The student's recent inaccuracies/mistakes/blunders across games, plus recurring patterns."""
    return await call("GET", "/api/mistakes", params={"limit": limit})


@mcp.tool()
async def review_game(game_id: int | None = None) -> dict:
    """Post-game review: the student's 3 worst moves (better move, eval swing, concept, explanation),
    accuracy, counts, and recurring mistake patterns from all games. Defaults to the latest game."""
    res = await call("GET", "/api/review", params={} if game_id is None else {"game_id": game_id})
    res.pop("pgn", None)
    return res


def main():
    mcp.run("stdio")


if __name__ == "__main__":
    main()
