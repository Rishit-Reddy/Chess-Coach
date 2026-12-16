import chess

from engine import tactics


def test_fork_detected():
    b = chess.Board("r3k3/8/8/1N6/8/8/8/4K3 w - - 0 1")
    targets = tactics.is_fork(b, "b5c7")
    assert {chess.square_name(t) for t in targets} == {"a8", "e8"}
    assert tactics.is_fork(b, "b5d6") == []


def test_pawn_fork():
    b = chess.Board("4k3/8/8/2n1r3/8/3P4/8/6K1 w - - 0 1")
    assert len(tactics.is_fork(b, "d3d4")) == 2


def test_pin_and_skewer():
    assert tactics.creates_pin(chess.Board("4k3/6pp/4q3/8/8/8/6PP/2BR1K2 w - - 0 1"), "d1e1")
    assert tactics.is_skewer(chess.Board("8/8/2k3r1/8/8/8/8/R4K2 w - - 0 1"), "a1a6")
    assert tactics.is_skewer(chess.Board("q7/8/8/3k4/8/8/7K/3B4 w - - 0 1"), "d1f3")
    assert not tactics.is_skewer(chess.Board(), "e2e4")


def test_back_rank():
    assert tactics.is_back_rank_mate(chess.Board("6k1/5ppp/8/8/8/8/5PPP/3R2K1 w - - 0 1"), "d1d8")


def test_hung_piece_tag():
    b = chess.Board("4k3/8/6p1/8/8/8/8/3QK3 w - - 0 1")
    tags, details = tactics.tag_move(b, "d1h5", before_pv=["d1d7"], after_pv=["g6h5"], label="blunder", flags=[])
    assert "hung_piece" in tags and "queen on h5" in details["hung_piece"]


def test_san_line_numbering():
    assert tactics.san_line(chess.Board(), ["e2e4", "e7e5", "g1f3"]) == "1.e4 e5 2.Nf3"
    b = chess.Board("rnbqkbnr/pppppppp/8/8/4P3/8/PPPP1PPP/RNBQKBNR b KQkq - 0 1")
    assert tactics.san_line(b, ["e7e5", "g1f3"]) == "1...e5 2.Nf3"
