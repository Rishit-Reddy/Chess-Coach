"""HTTP + WebSocket API (FastAPI TestClient runs the real app with Stockfish)."""
import time

import pytest
from fastapi.testclient import TestClient

from api.app import create_app
from tests.conftest import needs_stockfish

pytestmark = needs_stockfish


@pytest.fixture
def client(cfg):
    with TestClient(create_app(cfg)) as c:
        yield c


def wait_state(client, pred, timeout=10):
    end = time.time() + timeout
    while time.time() < end:
        s = client.get("/api/state").json()["game"]
        if pred(s):
            return s
        time.sleep(0.05)
    raise AssertionError("state never reached")


def test_health_and_page(client):
    assert client.get("/api/health").json()["ok"]
    r = client.get("/")
    assert r.status_code == 200 and "Chess Coach" in r.text
    assert client.get("/static/app.js").status_code == 200
    assert client.get("/static/vendor/chessground.min.js").status_code == 200


def test_play_flow(client):
    g = client.post("/api/new_game", json={"color": "white", "level": 1}).json()["game"]
    r = client.post("/api/move", json={"uci": "e2e4", "epoch": g["epoch"], "ply": g["ply"]})
    assert r.status_code == 200
    s = wait_state(client, lambda s: s["ply"] == 2)
    assert s["your_turn"] and s["moves"][0]["san"] == "e4"
    assert "[Event" in client.get("/api/pgn").text


def test_illegal_and_stale(client):
    g = client.post("/api/new_game", json={"color": "white"}).json()["game"]
    r = client.post("/api/move", json={"uci": "e2e5", "epoch": g["epoch"], "ply": 0})
    assert r.status_code == 400 and r.json()["error"] == "illegal" and "Nf3" in r.json()["legal_moves"]
    r = client.post("/api/move", json={"uci": "e2e4", "epoch": g["epoch"] + 5, "ply": 0})
    assert r.status_code == 409


def test_claude_endpoints(client):
    g = client.post("/api/new_game", json={"color": "white", "opponent": "claude"}).json()["game"]
    since = client.get("/api/seq").json()["latest_seq"]
    client.post("/api/move", json={"uci": "d2d4", "epoch": g["epoch"], "ply": 0})
    w = client.get(f"/api/wait?since={since}&timeout=2").json()
    assert w["events"][0]["type"] == "user_move" and w["events"][0]["data"]["san"] == "d4"
    st = client.get("/api/claude/state").json()
    assert st["whose_turn"] == "claude" and "d5" in st["legal_moves"] and st["last_student_move"]["san"] == "d4"
    bad = client.post("/api/opponent_move", json={"move": "Qxd4"})
    assert bad.status_code == 400
    ok = client.post("/api/opponent_move", json={"move": "d5", "comment": "Symmetry!"})
    assert ok.status_code == 200 and ok.json()["game"]["your_turn"]
    assert client.post("/api/comment", json={"text": "Nice centre."}).json()["ok"]
    assert client.get("/api/claude/state").json()  # state readable
    a = client.get("/api/analyze?multipv=2").json()
    assert len(a["lines"]) == 2 and a["lines"][0]["move"]
    e = client.get("/api/engine_move?level=2").json()
    assert e["move"]


def test_websocket_pushes_updates(client):
    g = client.post("/api/new_game", json={"color": "white", "opponent": "claude"}).json()["game"]
    with client.websocket_connect("/ws") as ws:
        first = ws.receive_json()
        assert first["type"] == "state" and first["state"]["game"]["ply"] == 0
        client.post("/api/move", json={"uci": "e2e4", "epoch": g["epoch"], "ply": 0})
        for _ in range(5):
            msg = ws.receive_json()
            if msg.get("event", {}).get("type") == "user_move":
                assert msg["state"]["game"]["ply"] == 1
                break
        else:
            raise AssertionError("no user_move event over websocket")


def test_lessons_review_puzzles(client):
    lessons = client.get("/api/lessons").json()
    assert len(lessons) >= 9
    s = client.post("/api/lessons/fork/start", json={"index": 0}).json()["game"]
    assert s["mode"] == "lesson"
    assert client.get("/api/review").status_code == 400  # no finished game yet
    r = client.post("/api/puzzles/next").json()
    assert r["puzzle"] is None
