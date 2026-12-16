"""End-to-end: Claude's side through the real MCP stdio server -> HTTP backend -> Stockfish.
The MCP server starts the backend itself (auto-start), which this test also verifies."""
import json
import os
import signal
import socket
import sys
import urllib.request
from pathlib import Path

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from tests.conftest import needs_stockfish

ROOT = Path(__file__).resolve().parent.parent
pytestmark = needs_stockfish

TOOLS = {"new_game", "get_state", "legal_moves", "wait_for_my_move", "analyze", "engine_move", "make_move",
         "post_comment", "set_position", "start_lesson", "undo", "set_opponent", "get_mistake_history", "review_game"}


def http(url, path, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url + path, data=data, headers={"content-type": "application/json"})
    return json.load(urllib.request.urlopen(req))


def parse(result):
    if getattr(result, "structuredContent", None):
        sc = result.structuredContent
        return sc.get("result", sc) if isinstance(sc, dict) and set(sc) == {"result"} else sc
    return json.loads(result.content[0].text)


async def test_mcp_full_loop(tmp_path):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    env = dict(os.environ, CHESS_COACH_PORT=str(port), CHESS_COACH_DB=str(tmp_path / "mcp.sqlite3"))
    params = StdioServerParameters(command=sys.executable, args=["-m", "mcp_server"], env=env, cwd=str(ROOT))
    backend_pid = None
    try:
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                names = {t.name for t in (await session.list_tools()).tools}
                assert TOOLS <= names

                async def tool(_tool, **args):
                    return parse(await session.call_tool(_tool, args))

                g = await tool("new_game", my_color="white", skill_level=1, opponent="claude")
                assert g["ok"] and g["student_to_move"]
                backend_pid = http(url, "/api/health")["pid"]

                # nothing happened yet -> waiting
                w = await tool("wait_for_my_move", timeout_s=1)
                assert w["status"] == "waiting"

                # the student plays 1.f3 in the browser
                st = http(url, "/api/state")["game"]
                http(url, "/api/move", {"uci": "f2f3", "epoch": st["epoch"], "ply": st["ply"]})
                w = await tool("wait_for_my_move", timeout_s=5)
                assert w["status"] == "your_move" and w["student_move"]["san"] == "f3"
                assert w["student_move"]["classification"] in ("inaccuracy", "mistake", "good", "best")
                assert "e5" in w["legal_moves"]

                state = await tool("get_state")
                assert state["whose_turn"] == "claude" and "r n b q k b n r" in state["board"]
                assert (await tool("legal_moves"))["legal_moves"]

                bad = await tool("make_move", uci_or_san="e7e4", comment="x")
                assert bad["error"] == "illegal" and "e5" in bad["legal_moves"]
                assert http(url, "/api/state")["game"]["ply"] == 1  # never applied

                sug = await tool("engine_move", skill_level=2)
                assert sug["move"]
                ok = await tool("make_move", uci_or_san="e5", comment="I take the centre. f3 weakened your king's diagonal!")
                assert ok["ok"] and ok["student_to_move"]
                assert (await tool("post_comment", text="Your move!"))["ok"]

                # Claude can't move twice
                again = await tool("make_move", uci_or_san="d5")
                assert again["error"] == "not_your_turn"

                st = http(url, "/api/state")["game"]
                http(url, "/api/move", {"uci": "g2g4", "epoch": st["epoch"], "ply": st["ply"]})
                w = await tool("wait_for_my_move", timeout_s=5)
                if w["status"] == "student_deciding":  # the app offered a take-back; the student plays on
                    http(url, "/api/retry", {"action": "play_on"})
                    w = await tool("wait_for_my_move", timeout_s=5)
                assert w["status"] == "your_move"
                assert w["student_move"] is None or "allowed_mate" in w["student_move"].get("flags", [])

                a = await tool("analyze", multipv=2)
                assert a["lines"][0]["move"] == "Qh4#"
                await tool("make_move", uci_or_san="Qh4#", comment="Fool's mate.")
                over = await tool("wait_for_my_move", timeout_s=1)
                assert over["status"] == "game_over" and over["result"] == "0-1"

                r = await tool("review_game")
                assert r["worst_moves"][0]["move"] == "2.g4"
                h = await tool("get_mistake_history", limit=5)
                assert h["recent"]

                les = await tool("start_lesson", name="back-rank")
                assert les["ok"] and "1/3" == les["position"]
                pos = await tool("set_position", fen="6k1/5ppp/8/8/8/8/5PPP/3R2K1 w - - 0 1", lesson_title="mate")
                assert pos["ok"]
                assert (await tool("set_opponent", mode="engine"))["ok"]
                u = await tool("undo", n=1)
                assert u.get("error") == "nothing_to_undo"
    finally:
        if backend_pid:
            os.kill(backend_pid, signal.SIGTERM)
