"""GameManager + Stockfish: legality, turn ownership, retry flow, undo, game over."""
import chess
import pytest

from engine.game_manager import GameError, parse_move
from tests.conftest import settle


def test_parse_move_formats():
    b = chess.Board()
    assert parse_move(b, "e2e4") == chess.Move.from_uci("e2e4")
    assert parse_move(b, "Nf3") == chess.Move.from_uci("g1f3")
    b = chess.Board("r3k2r/8/8/8/8/8/8/R3K2R w KQkq - 0 1")
    assert parse_move(b, "0-0") == chess.Move.from_uci("e1g1")
    assert parse_move(b, "O-O-O") == chess.Move.from_uci("e1c1")


def test_parse_move_auto_queens():
    b = chess.Board("8/4P3/8/8/8/8/k7/4K3 w - - 0 1")
    assert parse_move(b, "e7e8").promotion == chess.QUEEN
    assert parse_move(b, "e7e8n").promotion == chess.KNIGHT


@pytest.mark.parametrize("bad", ["e2e5", "Ke3", "xyz", "", "e7e5", "Qh5"])
def test_parse_move_rejects_illegal(bad):
    with pytest.raises(GameError) as e:
        parse_move(chess.Board(), bad)
    assert e.value.code == "illegal"


async def test_user_move_and_engine_reply(gm):
    s = await gm.new_game("white", 1, "engine")
    g = s["game"]
    assert g["your_turn"] and len(g["dests"]["e2"]) == 2
    await gm.user_move("e2e4", g["epoch"], g["ply"])
    await settle(gm)
    s = gm.state()["game"]
    assert s["ply"] == 2 and s["your_turn"]
    assert s["moves"][0]["san"] == "e4" and s["moves"][0]["label"] in ("best", "good")


async def test_illegal_user_move_never_applied(gm):
    s = (await gm.new_game("white", 1, "engine"))["game"]
    fen = s["fen"]
    with pytest.raises(GameError) as e:
        await gm.user_move("e2e5", s["epoch"], s["ply"])
    assert e.value.code == "illegal" and "e4" in e.value.extra["legal_moves"]
    assert gm.state()["game"]["fen"] == fen


async def test_stale_epoch_rejected(gm):
    s = (await gm.new_game("white", 1, "engine"))["game"]
    with pytest.raises(GameError) as e:
        await gm.user_move("e2e4", s["epoch"] - 1, s["ply"])
    assert e.value.code == "stale"
    with pytest.raises(GameError):
        await gm.user_move("e2e4", s["epoch"], 5)


async def test_engine_moves_first_when_user_is_black(gm):
    await gm.new_game("black", 2, "engine")
    await settle(gm)
    g = gm.state()["game"]
    assert g["ply"] == 1 and g["your_turn"] and g["user_color"] == "black"


async def test_claude_turn_ownership(gm):
    s = (await gm.new_game("white", 1, "claude"))["game"]
    # Claude can't move on the student's turn
    with pytest.raises(GameError) as e:
        await gm.opponent_move("e7e5", "hi")
    assert e.value.code == "not_your_turn"
    await gm.user_move("e2e4", s["epoch"], s["ply"])
    assert gm.state()["game"]["waiting_for_claude"]
    # the student can't move twice
    s2 = gm.state()["game"]
    with pytest.raises(GameError) as e:
        await gm.user_move("d2d4", s2["epoch"], s2["ply"])
    assert e.value.code == "not_your_turn"
    # illegal Claude move is rejected with the legal list, board unchanged
    with pytest.raises(GameError) as e:
        await gm.opponent_move("e5e4")
    assert e.value.code == "illegal" and "e5" in e.value.extra["legal_moves"]
    assert gm.state()["game"]["ply"] == 1
    await gm.opponent_move("e5", "Mirroring you: grab the centre!")
    g = gm.state()["game"]
    assert g["ply"] == 2 and g["your_turn"] and not g["waiting_for_claude"]
    assert any(c["author"] == "claude" for c in g["comments"])


async def test_claude_cannot_move_when_engine_plays(gm):
    s = (await gm.new_game("white", 1, "engine"))["game"]
    gm.cfg.engine.reply_delay_ms = 5000  # keep the engine busy so it's still the opponent's turn
    await gm.user_move("e2e4", s["epoch"], s["ply"])
    with pytest.raises(GameError) as e:
        await gm.opponent_move("e5")
    assert e.value.code == "engine_plays"


async def test_blunder_offers_retry_and_takeback(gm):
    # White to move; Qxd5?? is answered by ...Rxd5? No: simplest hanging queen: Qh5 attacked by the g6 pawn
    await gm.set_position("4k3/8/6p1/8/8/8/8/3QK3 w - - 0 1", "hang the queen", user_color="white")
    g = gm.state()["game"]
    await gm.user_move("d1h5", g["epoch"], g["ply"])
    g = gm.state()["game"]
    assert g["status"] == "retry"
    assert g["retry"]["label"] == "blunder" and g["retry"]["threat_san"] == "gxh5"
    rec = gm.g.records[-1]
    assert "hung_piece" in rec["tags"] and rec["concept"] == "hanging piece"
    await gm.retry_action("takeback")
    g = gm.state()["game"]
    assert g["status"] == "playing" and g["ply"] == 0 and g["your_turn"]
    # the retracted move is kept in the DB for coaching
    all_moves = gm.db.moves(gm.g.id, include_retracted=True)
    assert all_moves and all_moves[0]["retracted"] == 1


async def test_retry_play_on(gm):
    await gm.set_position("4k3/8/6p1/8/8/8/8/3QK3 w - - 0 1", "hang the queen", user_color="white")
    g = gm.state()["game"]
    await gm.user_move("d1h5", g["epoch"], g["ply"])
    await gm.retry_action("play_on")
    await settle(gm)
    g = gm.state()["game"]
    assert g["ply"] == 2  # the engine took the queen (or at least replied)
    assert any(c["author"] == "coach" for c in g["comments"])


async def test_undo_to_previous_turn(gm):
    s = (await gm.new_game("white", 1, "engine"))["game"]
    await gm.user_move("e2e4", s["epoch"], s["ply"])
    await settle(gm)
    assert gm.state()["game"]["ply"] == 2
    await gm.undo()
    g = gm.state()["game"]
    assert g["ply"] == 0 and g["your_turn"]
    with pytest.raises(GameError):
        await gm.undo()


async def test_checkmate_ends_game(gm):
    gm.cfg.coaching.retry_enabled = False
    s = (await gm.new_game("white", 1, "claude"))["game"]
    for user, claude in [("f2f3", "e5"), ("g2g4", None)]:
        g = gm.state()["game"]
        await gm.user_move(user, g["epoch"], g["ply"])
        if claude:
            await gm.opponent_move(claude)
    await gm.opponent_move("Qh4#", "Fool's mate: f3 and g4 opened the diagonal to your king.")
    g = gm.state()["game"]
    assert g["status"] == "over" and g["result"] == "0-1"
    assert gm.db.game(g["id"])["result"] == "0-1"
    assert "[Result \"0-1\"]" in gm.pgn()
    # walking into mate was flagged
    g4 = gm.g.records[2]
    assert g4["classification"] == "blunder" and "allowed_mate" in g4["flags"]


async def test_user_delivers_mate_is_best(gm):
    await gm.set_position("6k1/5ppp/8/8/8/8/5PPP/3R2K1 w - - 0 1", "back rank", user_color="white")
    g = gm.state()["game"]
    await gm.user_move("d1d8", g["epoch"], g["ply"])
    g = gm.state()["game"]
    assert g["status"] == "over" and g["result"] == "1-0"
    assert gm.g.records[-1]["classification"] == "best"


async def test_hints_graded(gm):
    await gm.set_position("6k1/5ppp/8/8/8/8/5PPP/3R2K1 w - - 0 1", "hint", user_color="white")
    h1 = await gm.hint(1)
    assert "checkmate" in h1["text"].lower() and "arrow" not in h1
    h2 = await gm.hint(2)
    assert h2["square"] == "d1" and "arrow" not in h2
    h3 = await gm.hint(3)
    assert h3["arrow"] == ["d1", "d8"] and h3["san"] == "Rd8#"
    assert gm.state()["game"]["hints_used"] == 3


async def test_wait_events(gm):
    s = (await gm.new_game("white", 1, "claude"))["game"]
    since = gm.seq
    await gm.user_move("e2e4", s["epoch"], s["ply"])
    evs = await gm.wait_events(since, 1, {"user_move"})
    assert evs and evs[0]["data"]["san"] == "e4"
    assert await gm.wait_events(gm.seq, 0.1, {"user_move"}) == []


async def test_puzzle_from_mistake(gm):
    import time
    await gm.set_position("4k3/8/6p1/8/8/8/8/3QK3 w - - 0 1", "hang", user_color="white")
    g = gm.state()["game"]
    await gm.user_move("d1h5", g["epoch"], g["ply"])
    s = await gm.start_puzzle()
    g = s["game"]
    assert g["mode"] == "puzzle" and g["fen"].startswith("4k3/8/6p1")
    await gm.user_move("d1h5", g["epoch"], g["ply"])
    g = gm.state()["game"]
    assert g["status"] == "puzzle_done" and g["puzzle"]["success"] is False
    assert gm.db.puzzle_stats(time.time())["due"] == 0  # rescheduled
