"""Browser tests: start the real backend and drive the page with Playwright (Chromium)."""
import json
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest

from tests.conftest import needs_stockfish

pw = pytest.importorskip("playwright.sync_api")
ROOT = Path(__file__).resolve().parent.parent
pytestmark = [needs_stockfish, pytest.mark.gui]


def _chromium() -> str | None:
    for c in (os.environ.get("CHESS_COACH_CHROMIUM"), "/opt/pw-browsers/chromium"):
        if c and Path(c).exists():
            return c
    return None


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    env = dict(os.environ, CHESS_COACH_PORT=str(port),
               CHESS_COACH_DB=str(tmp_path_factory.mktemp("db") / "gui.sqlite3"))
    proc = subprocess.Popen([sys.executable, "-m", "api"], cwd=ROOT, env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    url = f"http://127.0.0.1:{port}"
    for _ in range(100):
        try:
            urllib.request.urlopen(url + "/api/health")
            break
        except Exception:
            time.sleep(0.1)
    yield url
    proc.terminate()
    proc.wait(5)


def post(url, path, body):
    req = urllib.request.Request(url + path, data=json.dumps(body).encode(), headers={"content-type": "application/json"})
    return json.load(urllib.request.urlopen(req))


def get(url, path):
    return json.load(urllib.request.urlopen(url + path))


@pytest.fixture(scope="module")
def browser():
    with pw.sync_playwright() as p:
        exe = _chromium()
        try:
            b = p.chromium.launch(executable_path=exe) if exe else p.chromium.launch()
        except Exception as e:  # no browser installed
            pytest.skip(f"Chromium not available: {e}")
        yield p, b
        b.close()


@pytest.fixture
def page(browser, server):
    _, b = browser
    pg = b.new_page(viewport={"width": 1280, "height": 860})
    errors = []
    pg.on("pageerror", lambda e: errors.append(str(e)))
    pg.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
    pg.errors = errors
    yield pg
    assert not errors, errors
    pg.close()


def square(pg, name, orient="white"):
    box = pg.locator("#board").bounding_box()
    f, r = ord(name[0]) - 97, int(name[1]) - 1
    if orient == "black":
        f, r = 7 - f, 7 - r
    s = box["width"] / 8
    return box["x"] + s * f + s / 2, box["y"] + s * (7 - r) + s / 2


def click_move(pg, a, b, orient="white"):
    for n in (a, b):
        pg.mouse.click(*square(pg, n, orient))
        pg.wait_for_timeout(80)


def drag_move(pg, a, b):
    pg.mouse.move(*square(pg, a))
    pg.mouse.down()
    pg.mouse.move(*square(pg, b), steps=8)
    pg.mouse.up()


def test_board_renders(page, server):
    post(server, "/api/new_game", {"color": "white", "level": 1})
    page.goto(server)
    page.wait_for_selector("cg-board piece")
    assert page.locator("cg-board piece").count() == 32
    assert page.locator("#statusPill").inner_text() == "Your move"
    assert "Welcome" in page.locator("#comments").inner_text()


def test_tap_to_move_and_engine_reply(page, server):
    post(server, "/api/new_game", {"color": "white", "level": 1})
    page.goto(server)
    page.wait_for_selector("cg-board piece")
    page.mouse.click(*square(page, "e2"))
    assert page.locator("cg-board square.move-dest").count() == 2  # legal-move dots
    page.mouse.click(*square(page, "e4"))
    page.wait_for_function("window.__cc.state && window.__cc.state.ply === 2", timeout=10000)
    assert page.locator("cg-board square.last-move").count() == 2
    page.click(".tab[data-tab=moves]")
    assert "e4" in page.locator("#moveRows").inner_text()


def test_drag_to_move(page, server):
    post(server, "/api/new_game", {"color": "white", "level": 1})
    page.goto(server)
    page.wait_for_selector("cg-board piece")
    drag_move(page, "g1", "f3")
    page.wait_for_function("window.__cc.state && window.__cc.state.ply >= 1", timeout=10000)
    assert get(server, "/api/state")["game"]["moves"][0]["san"] == "Nf3"


def test_illegal_drop_snaps_back(page, server):
    post(server, "/api/new_game", {"color": "white", "level": 1})
    page.goto(server)
    page.wait_for_selector("cg-board piece")
    drag_move(page, "e2", "e5")
    page.wait_for_timeout(400)
    assert get(server, "/api/state")["game"]["ply"] == 0


def test_play_as_black_flips_board(page, server):
    post(server, "/api/new_game", {"color": "black", "level": 0})
    page.goto(server)
    page.wait_for_function("window.__cc.state && window.__cc.state.ply === 1 && window.__cc.state.your_turn", timeout=10000)
    assert page.locator(".cg-wrap.orientation-black").count() == 1


def test_hint_levels_and_arrow(page, server):
    post(server, "/api/set_position", {"fen": "6k1/5ppp/8/8/8/8/5PPP/3R2K1 w - - 0 1", "title": "hint", "user_color": "white"})
    page.goto(server)
    page.wait_for_selector("cg-board piece")
    for _ in range(3):
        page.click("#btnHint")
        page.wait_for_timeout(250)
    assert "Rd8#" in page.locator("#comments").inner_text()
    assert page.locator("svg.cg-shapes line, svg.cg-shapes g").count() >= 1  # arrow drawn
    assert page.locator("#hintDots i.on").count() == 3


def test_retry_flow_takeback(page, server):
    post(server, "/api/set_position", {"fen": "r1bqkb1r/pppp1ppp/2n2n2/4p3/4P3/3P1N2/PPP2PPP/RNBQKB1R w KQkq - 2 4",
                                       "title": "retry", "user_color": "white"})
    page.goto(server)
    page.wait_for_selector("cg-board piece")
    click_move(page, "f3", "e5")
    page.wait_for_selector("#banner.warn", timeout=10000)
    page.click("[data-act=threat]")
    assert "knight" in page.locator("#banner").inner_text().lower()
    page.click("[data-act=takeback]")
    page.wait_for_function("window.__cc.state.status === 'playing' && window.__cc.state.moves.length === 0", timeout=5000)


def test_promotion_chooser(page, server):
    page.goto(server)
    page.evaluate("localStorage.setItem('cc.settings', JSON.stringify({autoQueen: false, sound: false}))")
    post(server, "/api/set_position", {"fen": "8/4P1k1/8/8/8/8/8/4K3 w - - 0 1", "title": "promo", "user_color": "white"})
    page.reload()
    page.wait_for_selector("cg-board piece")
    click_move(page, "e7", "e8")
    page.wait_for_selector("#promo:not(.hidden)")
    page.click("#promo button[data-r=knight]")
    page.wait_for_function("window.__cc.state && window.__cc.state.ply >= 1", timeout=10000)
    assert get(server, "/api/state")["game"]["moves"][0]["san"].startswith("e8=N")


def test_undo_and_flip(page, server):
    post(server, "/api/new_game", {"color": "white", "level": 1})
    page.goto(server)
    page.wait_for_selector("cg-board piece")
    click_move(page, "d2", "d4")
    page.wait_for_function("window.__cc.state.ply === 2", timeout=10000)
    page.click("#btnUndo")
    page.wait_for_function("window.__cc.state.ply === 0", timeout=5000)
    page.click("#btnFlip")
    assert page.locator(".cg-wrap.orientation-black").count() == 1


def test_lesson_from_menu(page, server):
    page.goto(server)
    page.wait_for_selector("cg-board piece")
    page.click("#btnLessons")
    page.click("#lessonMenu button[data-id=pieces]")
    page.wait_for_selector("#banner.lesson")
    assert "rook" in page.locator("#banner").inner_text().lower()
    click_move(page, "d2", "d5")
    page.wait_for_selector("#banner.good", timeout=5000)
    page.click("[data-act=next]")
    page.wait_for_function("window.__cc.state.lesson && window.__cc.state.lesson.index === 1", timeout=5000)


def test_new_game_dialog(page, server):
    page.goto(server)
    page.wait_for_selector("cg-board piece")
    page.click("#btnNew")
    page.click("#colorSeg label:has(input[value=black])")
    page.fill("#levelRange", "0")
    page.click("#startGame")
    page.wait_for_function("window.__cc.state.user_color === 'black' && window.__cc.state.level === 0", timeout=5000)


def test_claude_comment_appears_live(page, server):
    post(server, "/api/new_game", {"color": "white", "opponent": "claude"})
    page.goto(server)
    page.wait_for_selector("cg-board piece")
    click_move(page, "e2", "e4")
    page.wait_for_function("window.__cc.state.waiting_for_claude", timeout=5000)
    post(server, "/api/opponent_move", {"move": "e5", "comment": "I mirror you. Both of us now fight for the centre."})
    page.wait_for_selector(".c.claude", timeout=5000)
    assert "fight for the centre" in page.locator(".c.claude").inner_text()


def test_game_over_and_review(page, server):
    post(server, "/api/new_game", {"color": "white", "opponent": "claude"})
    page.goto(server)
    page.wait_for_selector("cg-board piece")
    for u, c in (("f2f3", "e5"), ("g2g4", None)):
        st = get(server, "/api/state")["game"]
        post(server, "/api/move", {"uci": u, "epoch": st["epoch"], "ply": st["ply"]})
        if get(server, "/api/state")["game"]["status"] == "retry":
            post(server, "/api/retry", {"action": "play_on"})
        if c:
            post(server, "/api/opponent_move", {"move": c})
    post(server, "/api/opponent_move", {"move": "Qh4#"})
    page.wait_for_selector("[data-act=review]", timeout=5000)
    assert page.locator("#statusPill").inner_text() == "You lost"
    page.click("[data-act=review]")
    page.wait_for_selector("#reviewBody .card", timeout=8000)
    assert "g4" in page.locator("#reviewBody").inner_text()
    page.click("#reviewBody .card")
    assert "Back to game" in page.locator("#banner").inner_text()


def test_mobile_layout(browser, server):
    p, b = browser
    ctx = b.new_context(**p.devices["iPhone 13"])
    pg = ctx.new_page()
    post(server, "/api/new_game", {"color": "white", "level": 1})
    pg.goto(server)
    pg.wait_for_selector("cg-board piece")
    board = pg.locator("#board").bounding_box()
    vw = pg.viewport_size["width"]
    assert board["width"] <= vw and board["width"] > vw * 0.85  # board fills the phone width
    tb = pg.locator(".toolbar").bounding_box()
    assert tb["y"] + tb["height"] <= pg.viewport_size["height"] + 1  # toolbar pinned to the bottom
    x, y = square(pg, "e2")
    pg.touchscreen.tap(x, y)
    x, y = square(pg, "e4")
    pg.touchscreen.tap(x, y)
    pg.wait_for_function("window.__cc.state && window.__cc.state.ply >= 1", timeout=10000)
    ctx.close()
