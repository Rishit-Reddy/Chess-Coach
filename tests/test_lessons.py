"""Every lesson position must be legal, and its model solution must actually achieve the goal."""
import chess
import pytest

from engine.lessons import check_static_goal, load_lessons

LESSONS = load_lessons()
POSITIONS = [(lid, i, p) for lid, l in LESSONS.items() for i, p in enumerate(l.positions)]
REQUIRED = {"pieces", "check_vs_checkmate", "opening_principles", "fork", "pin", "skewer", "back_rank", "kq_vs_k", "kr_vs_k"}


def test_required_lessons_exist():
    assert REQUIRED <= set(LESSONS)


@pytest.mark.parametrize("lid,i,pos", POSITIONS, ids=[f"{l}-{i}" for l, i, _ in POSITIONS])
def test_position_valid(lid, i, pos):
    b = chess.Board(pos["fen"])
    assert b.is_valid(), b.status()
    assert not b.is_game_over()
    for key in ("task", "goal", "hint", "explain"):
        assert pos.get(key) is not None
    for uci in pos["solution"]:
        mv = chess.Move.from_uci(uci)
        assert mv in b.legal_moves, f"{uci} illegal in {b.fen()}"
        b.push(mv)
    gtype = pos["goal"]["type"]
    if gtype == "mate":
        assert b.is_checkmate()
    elif gtype in ("any", "accept", "capture"):
        first = chess.Move.from_uci(pos["solution"][0])
        assert check_static_goal(pos["goal"], chess.Board(pos["fen"]), first) is True


EVAL_POSITIONS = [(l, i, p) for l, i, p in POSITIONS if p["goal"]["type"] == "eval"]


@pytest.mark.parametrize("lid,i,pos", EVAL_POSITIONS, ids=[f"{l}-{i}" for l, i, _ in EVAL_POSITIONS])
async def test_eval_solutions_win(engine, lid, i, pos):
    b = chess.Board(pos["fen"])
    me = b.turn
    b.push(chess.Move.from_uci(pos["solution"][0]))
    ev = await engine.evaluate(b)
    assert ev.pov(me)[0] >= pos["goal"]["min_cp"]
    # and the task is a real test: at least one plausible move fails it
    start = await engine.analyse(chess.Board(pos["fen"]), multipv=4)
    assert any(l.pov(me)[0] < pos["goal"]["min_cp"] for l in start)


async def test_lesson_flow_static(gm):
    s = (await gm.start_lesson("pieces", 2))["game"]
    assert s["mode"] == "lesson" and "knight" in s["lesson"]["task"].lower()
    await gm.user_move("f3e5", s["epoch"], s["ply"])
    assert gm.state()["game"]["status"] == "lesson_done"


async def test_lesson_wrong_then_retry(gm):
    s = (await gm.start_lesson("pieces", 0))["game"]
    await gm.user_move("d2d3", s["epoch"], s["ply"])
    g = gm.state()["game"]
    assert g["status"] == "lesson_failed" and g["lesson"]["message"]
    s = (await gm.lesson_retry())["game"]
    assert s["status"] == "playing" and s["ply"] == 0


async def test_lesson_mate_in_two_scripted(gm):
    s = (await gm.start_lesson("back_rank", 2))["game"]
    await gm.user_move("e2e8", s["epoch"], s["ply"])
    g = gm.state()["game"]
    assert g["status"] == "playing" and g["ply"] == 2  # scripted reply Rxe8
    await gm.user_move("e1e8", g["epoch"], g["ply"])
    assert gm.state()["game"]["status"] == "lesson_done"


async def test_lesson_eval_goal_accepts_any_winning_move(gm):
    s = (await gm.start_lesson("fork", 0))["game"]
    await gm.user_move("d5e7", s["epoch"], s["ply"])
    assert gm.state()["game"]["status"] == "lesson_done"


async def test_lesson_checkmate_game_engine_defends(gm):
    s = (await gm.start_lesson("kq_vs_k", 0))["game"]
    await gm.user_move("d1d4", s["epoch"], s["ply"])
    g = gm.state()["game"]
    assert g["status"] == "playing" and g["ply"] == 2  # engine defended


async def test_start_lesson_by_fuzzy_name(gm):
    assert (await gm.start_lesson("Back-rank"))["game"]["lesson"]["id"] == "back_rank"
    assert (await gm.start_lesson("K+Q"))["game"]["lesson"]["id"] == "kq_vs_k"


async def test_failed_lesson_arrow_is_students_good_move(gm):
    s = (await gm.start_lesson("fork", 0))["game"]
    await gm.user_move("h2h3", s["epoch"], s["ply"])
    les = gm.state()["game"]["lesson"]
    assert gm.state()["game"]["status"] == "lesson_failed" and les["arrow"] == ["d5", "e7"]
