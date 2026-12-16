"""Pure classification tests: thresholds and mate handling (no engine needed)."""
import chess
import pytest

from engine.classify import classify, label_from_cp
from engine.config import ClassificationCfg
from engine.stockfish import MATE_CP, Eval, win_pct

CP = ClassificationCfg(method="cp")
WP = ClassificationCfg(method="winprob")


@pytest.mark.parametrize("loss,label", [(0, "best"), (10, "best"), (11, "good"), (50, "good"), (51, "inaccuracy"),
                                        (100, "inaccuracy"), (101, "mistake"), (250, "mistake"), (251, "blunder")])
def test_cp_thresholds(loss, label):
    assert label_from_cp(loss, CP) == label


def test_cp_method_from_evals():
    # White to move at +0.50, plays a move leaving -2.50: 300 cp lost -> blunder
    c = classify(Eval(cp=50, best="e2e4"), Eval(cp=-250), chess.WHITE, "a2a3", CP)
    assert c.cp_loss == 300 and c.label == "blunder"


def test_black_perspective():
    # Black to move; White POV +0.20 -> +3.20 means Black lost 300 cp
    c = classify(Eval(cp=20, best="e7e5"), Eval(cp=320), chess.BLACK, "a7a6", CP)
    assert c.cp_loss == 300 and c.label == "blunder"
    # the same swing in Black's favour is no loss at all
    c2 = classify(Eval(cp=320, best="x"), Eval(cp=20), chess.BLACK, "a7a6", CP)
    assert c2.cp_loss == 0


def test_playing_engine_best_is_best():
    c = classify(Eval(cp=30, best="g1f3"), Eval(cp=-40), chess.WHITE, "g1f3", CP)
    assert c.label == "best"


def test_winprob_ignores_losses_when_already_crushing():
    # +9.00 -> +6.00 is 300 cp, but the game is still totally won
    c = classify(Eval(cp=900, best="x"), Eval(cp=600), chess.WHITE, "a2a3", WP)
    assert c.label in ("best", "good", "inaccuracy")
    assert classify(Eval(cp=900, best="x"), Eval(cp=600), chess.WHITE, "a2a3", CP).label == "blunder"
    # 0.00 -> -2.50 decides the game
    c2 = classify(Eval(cp=0, best="x"), Eval(cp=-250), chess.WHITE, "a2a3", WP)
    assert c2.label in ("mistake", "blunder")


def test_win_pct_symmetry():
    assert win_pct(0) == pytest.approx(50)
    assert win_pct(300) + win_pct(-300) == pytest.approx(100)
    assert win_pct(5000) == win_pct(1000)  # clamped


def test_delivered_mate_is_best():
    after = Eval(cp=MATE_CP, terminal="checkmate")  # Black to move and mated
    c = classify(Eval(cp=MATE_CP - 1, mate=1, best="d1d8"), after, chess.WHITE, "a1a8", WP)
    assert c.label == "best" and "delivered_mate" in c.flags


def test_walked_into_mate():
    c = classify(Eval(cp=40, best="x"), Eval(cp=-MATE_CP + 2, mate=-2), chess.WHITE, "f2f3", WP)
    assert c.label == "blunder" and "allowed_mate" in c.flags


def test_walked_into_mate_cp_method_too():
    c = classify(Eval(cp=40, best="x"), Eval(cp=-MATE_CP + 2, mate=-2), chess.WHITE, "f2f3", CP)
    assert c.label == "blunder" and "allowed_mate" in c.flags


def test_missed_mate_still_winning_is_mistake():
    c = classify(Eval(cp=MATE_CP - 3, mate=3, best="x"), Eval(cp=900), chess.WHITE, "a2a3", WP)
    assert "missed_mate" in c.flags and c.label == "mistake"


def test_missed_mate_into_equal_is_blunder():
    c = classify(Eval(cp=MATE_CP - 3, mate=3, best="x"), Eval(cp=0), chess.WHITE, "a2a3", WP)
    assert "missed_mate" in c.flags and c.label == "blunder"


def test_longer_mate_is_not_missed():
    c = classify(Eval(cp=MATE_CP - 2, mate=2, best="x"), Eval(cp=MATE_CP - 4, mate=4), chess.WHITE, "a2a3", WP)
    assert "missed_mate" not in c.flags and c.label in ("best", "good")


def test_already_getting_mated_is_not_flagged():
    c = classify(Eval(cp=-MATE_CP + 3, mate=-3, best="x"), Eval(cp=-MATE_CP + 2, mate=-2), chess.WHITE, "a2a3", WP)
    assert "allowed_mate" not in c.flags
