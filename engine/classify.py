"""Move classification from the mover's point of view.

Two methods (config [classification] method):
  winprob - win-percentage points lost (default; a 300 cp drop at +9 hardly matters,
            an 80 cp drop at 0.00 can decide a game)
  cp      - raw centipawn loss with the classic thresholds
Mate scores are handled before either method:
  delivered_mate - you checkmated: always "best"
  allowed_mate   - after your move the opponent has a forced mate (and didn't before): "blunder"
  missed_mate    - you had a forced mate and lost it: at least "mistake", "blunder" if no longer winning
"""

from __future__ import annotations

from dataclasses import dataclass, field

import chess

from .config import ClassificationCfg
from .stockfish import MATE_CP, Eval, win_pct

LABELS = ["best", "good", "inaccuracy", "mistake", "blunder"]
SYMBOL = {"best": "!", "good": "", "inaccuracy": "?!", "mistake": "?", "blunder": "??"}


@dataclass
class Classification:
    label: str
    cp_loss: int
    wp_loss: float
    wp_before: float
    wp_after: float
    flags: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {"label": self.label, "symbol": SYMBOL[self.label], "cp_loss": self.cp_loss,
                "wp_loss": round(self.wp_loss, 1), "wp_before": round(self.wp_before, 1),
                "wp_after": round(self.wp_after, 1), "flags": self.flags}


def _worse(a: str, b: str) -> str:
    return a if LABELS.index(a) >= LABELS.index(b) else b


def label_from_cp(cp_loss: int, cfg: ClassificationCfg) -> str:
    if cp_loss <= cfg.cp_best:
        return "best"
    if cp_loss <= cfg.cp_good:
        return "good"
    if cp_loss <= cfg.cp_inaccuracy:
        return "inaccuracy"
    if cp_loss <= cfg.cp_mistake:
        return "mistake"
    return "blunder"


def label_from_wp(wp_loss: float, cfg: ClassificationCfg) -> str:
    if wp_loss <= cfg.wp_best:
        return "best"
    if wp_loss <= cfg.wp_good:
        return "good"
    if wp_loss <= cfg.wp_inaccuracy:
        return "inaccuracy"
    if wp_loss <= cfg.wp_mistake:
        return "mistake"
    return "blunder"


def classify(before: Eval, after: Eval, mover: chess.Color, played_uci: str,
             cfg: ClassificationCfg) -> Classification:
    """`before` = eval of the position the mover faced, `after` = eval after the move (both White POV)."""
    clamp = cfg.eval_clamp_cp
    b_cp, b_mate = before.pov(mover)
    a_cp, a_mate = after.pov(mover)
    b_c = max(-clamp, min(clamp, b_cp))
    a_c = max(-clamp, min(clamp, a_cp))
    cp_loss = max(0, b_c - a_c)
    wp_b, wp_a = win_pct(b_cp, clamp), win_pct(a_cp, clamp)
    wp_loss = max(0.0, wp_b - wp_a)
    flags: list[str] = []

    if after.terminal == "checkmate" and a_cp >= MATE_CP:
        return Classification("best", 0, 0.0, wp_b, 100.0, ["delivered_mate"])

    if before.best and played_uci == before.best:
        return Classification("best", 0, 0.0, wp_b, wp_b, flags)

    label = label_from_wp(wp_loss, cfg) if cfg.method == "winprob" else label_from_cp(cp_loss, cfg)

    had_mate = b_mate is not None and b_mate > 0
    still_mate = (a_mate is not None and a_mate > 0) or a_cp >= MATE_CP
    if had_mate and not still_mate:
        flags.append("missed_mate")
        label = _worse(label, "mistake" if wp_a >= 70 else "blunder")

    faced_mate = b_mate is not None and b_mate < 0
    opp_mates = (a_mate is not None and a_mate < 0) or a_cp <= -MATE_CP
    if opp_mates and not faced_mate:
        flags.append("allowed_mate")
        label = "blunder"

    return Classification(label, cp_loss, wp_loss, wp_b, wp_a, flags)
