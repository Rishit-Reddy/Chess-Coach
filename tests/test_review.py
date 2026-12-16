from engine.review import mistake_history, mistake_patterns, review_game
from tests.conftest import settle


async def test_review_lists_worst_moves(gm):
    gm.cfg.coaching.retry_enabled = False
    await gm.set_position("4k3/ppp5/6p1/8/8/8/PPP5/3QK3 w - - 0 1", "review me", user_color="white")
    g = gm.state()["game"]
    await gm.user_move("d1h5", g["epoch"], g["ply"])
    await settle(gm)
    r = review_game(gm.db, gm.g.id)
    assert r["worst_moves"], r
    w = r["worst_moves"][0]
    assert w["move"] == "1.Qh5" and w["classification"] == "blunder" and w["better_move"]
    assert w["concept"] == "hanging piece" and "→" in w["eval_swing"]
    assert r["recurring_patterns"][0]["tag"] == "hung_piece"
    assert "taken for free" in r["focus_next_game"]


async def test_patterns_across_games(gm):
    gm.cfg.coaching.retry_enabled = False
    for _ in range(2):
        await gm.set_position("4k3/ppp5/6p1/8/8/8/PPP5/3QK3 w - - 0 1", "again", user_color="white")
        g = gm.state()["game"]
        await gm.user_move("d1h5", g["epoch"], g["ply"])
        await settle(gm)
    p = mistake_patterns(gm.db)
    assert p["patterns"][0]["tag"] == "hung_piece" and p["patterns"][0]["games"] == 2
    assert len(mistake_history(gm.db, 5)) == 2


def test_review_without_games(db):
    assert review_game(db)["error"] == "no_games"
