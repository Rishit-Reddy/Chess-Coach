"""Async Stockfish wrapper.

Two separate engine processes:
  * analyst - always full strength, fixed depth; used for evals, hints, classification.
  * player  - plays the opponent's moves at the requested strength.
UCI is a single serial stream and "Skill Level" is a global option, so sharing one
process between the two jobs would corrupt analysis. Each process has its own lock.
"""

from __future__ import annotations

import asyncio
import math
import os
import platform
import random
import shutil
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path

import chess
import chess.engine

from .config import Config, EngineCfg

MATE_CP = 100_000

INSTALL_HELP = """Stockfish was not found.

Install it, then restart the backend:
  macOS:    brew install stockfish
  Linux:    sudo apt install stockfish      (Debian/Ubuntu; installs to /usr/games/stockfish)
            sudo dnf install stockfish      (Fedora)
  Windows:  winget install --id Stockfish.Stockfish
            or download from https://stockfishchess.org/download/ and unzip

If it is installed somewhere unusual, set STOCKFISH_PATH=/full/path/to/stockfish
or put the path in config.toml under [engine] path = "...".
"""


class StockfishNotFound(RuntimeError):
    pass


COMMON_PATHS = [
    "/usr/games/stockfish",
    "/usr/local/bin/stockfish",
    "/usr/bin/stockfish",
    "/opt/homebrew/bin/stockfish",
    "/opt/local/bin/stockfish",
    r"C:\Program Files\Stockfish\stockfish.exe",
    r"C:\Program Files\stockfish\stockfish-windows-x86-64-avx2.exe",
]


def find_stockfish(configured: str = "") -> str:
    candidates = [os.environ.get("STOCKFISH_PATH", ""), configured]
    for c in candidates:
        if c and Path(c).is_file():
            return c
    for name in ("stockfish", "stockfish.exe"):
        found = shutil.which(name)
        if found:
            return found
    for c in COMMON_PATHS:
        if Path(c).is_file():
            return c
    if platform.system() == "Windows":
        local = Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "WinGet" / "Links" / "stockfish.exe"
        if local.is_file():
            return str(local)
    raise StockfishNotFound(INSTALL_HELP)


@dataclass
class Eval:
    """An evaluation from White's point of view."""

    cp: int                       # centipawns, mate mapped to +/-MATE_CP
    mate: int | None = None       # moves to mate (+ White mates, - Black mates)
    best: str | None = None       # best move (UCI) for the side to move
    pv: list[str] = field(default_factory=list)
    depth: int = 0
    terminal: str | None = None   # "checkmate" / "stalemate" / "draw" when the game is over

    def pov(self, color: chess.Color) -> tuple[int, int | None]:
        sign = 1 if color == chess.WHITE else -1
        return self.cp * sign, (self.mate * sign if self.mate is not None else None)

    def to_dict(self) -> dict:
        return {"cp": self.cp, "mate": self.mate, "best": self.best, "pv": self.pv,
                "depth": self.depth, "terminal": self.terminal}


def score_to_eval(pov_score: chess.engine.PovScore) -> tuple[int, int | None]:
    white = pov_score.white()
    mate = white.mate()
    cp = white.score(mate_score=MATE_CP)
    return int(cp), mate


def terminal_eval(board: chess.Board) -> Eval | None:
    if board.is_checkmate():
        # the side to move has been mated
        cp = -MATE_CP if board.turn == chess.WHITE else MATE_CP
        return Eval(cp=cp, mate=None, terminal="checkmate")
    if board.is_stalemate():
        return Eval(cp=0, terminal="stalemate")
    if board.is_insufficient_material() or board.is_fifty_moves() or board.is_repetition(3):
        return Eval(cp=0, terminal="draw")
    return None


def win_pct(cp: int, clamp: int = 1000) -> float:
    """Lichess-style win percentage (0-100) for a centipawn score."""
    cp = max(-clamp, min(clamp, cp))
    return 50 + 50 * (2 / (1 + math.exp(-0.00368208 * cp)) - 1)


class _Proc:
    def __init__(self, path: str, cfg: EngineCfg, name: str):
        self.path, self.cfg, self.name = path, cfg, name
        self.engine: chess.engine.UciProtocol | None = None
        self.lock = asyncio.Lock()

    async def start(self):
        _, self.engine = await chess.engine.popen_uci(self.path)
        opts = {"Threads": self.cfg.threads, "Hash": self.cfg.hash_mb}
        await self.engine.configure({k: v for k, v in opts.items() if k in self.engine.options})

    async def ensure(self):
        if self.engine is None or self.engine.returncode.done():
            await self.start()
        return self.engine

    async def close(self):
        if self.engine is not None:
            try:
                await asyncio.wait_for(self.engine.quit(), 2)
            except Exception:
                pass
            self.engine = None


class EngineService:
    def __init__(self, cfg: Config, rng: random.Random | None = None):
        self.cfg = cfg
        self.path = find_stockfish(cfg.engine.path)
        self.analyst = _Proc(self.path, cfg.engine, "analyst")
        self.player = _Proc(self.path, cfg.engine, "player")
        self.rng = rng or random.Random()
        self._cache: OrderedDict[str, Eval] = OrderedDict()

    async def start(self):
        await self.analyst.start()
        await self.player.start()

    async def close(self):
        await self.analyst.close()
        await self.player.close()

    async def _call(self, proc: _Proc, fn):
        """Run fn(engine) under the process lock, restarting the engine once if it died."""
        async with proc.lock:
            for attempt in (1, 2):
                engine = await proc.ensure()
                try:
                    # hard timeout: a hung or dying engine process must never freeze the game
                    return await asyncio.wait_for(fn(engine), self.cfg.engine.analysis_time_cap + 8)
                except (chess.engine.EngineTerminatedError, chess.engine.EngineError, asyncio.TimeoutError):
                    try:
                        engine.transport.kill()
                    except Exception:
                        pass
                    proc.engine = None
                    if attempt == 2:
                        raise

    def _limit(self, depth: int | None = None) -> chess.engine.Limit:
        return chess.engine.Limit(depth=depth or self.cfg.engine.analysis_depth,
                                  time=self.cfg.engine.analysis_time_cap)

    # ---------- analysis ----------
    async def analyse(self, board: chess.Board, depth: int | None = None, multipv: int = 1) -> list[Eval]:
        """Top `multipv` lines (each an Eval from White's POV). Empty if the game is over."""
        if board.is_game_over(claim_draw=False):
            return []
        multipv = max(1, min(multipv, board.legal_moves.count()))
        limit = self._limit(depth)

        async def run(engine):  # the analyst is never weakened, so no option changes here
            return await engine.analyse(board, limit, multipv=multipv)

        infos = await self._call(self.analyst, run)
        out = []
        for info in infos:
            if "score" not in info:
                continue
            cp, mate = score_to_eval(info["score"])
            pv = [m.uci() for m in info.get("pv", [])]
            out.append(Eval(cp=cp, mate=mate, best=pv[0] if pv else None, pv=pv, depth=info.get("depth", 0)))
        return out

    async def evaluate(self, board: chess.Board) -> Eval:
        """Single best-line eval with caching (the 'after' of one move is the 'before' of the next)."""
        term = terminal_eval(board)
        if term:
            return term
        key = board.fen()
        if key in self._cache:
            self._cache.move_to_end(key)
            return self._cache[key]
        lines = await self.analyse(board)
        ev = lines[0] if lines else Eval(cp=0)
        self._cache[key] = ev
        if len(self._cache) > 2048:
            self._cache.popitem(last=False)
        return ev

    # ---------- playing ----------
    async def pick_move(self, board: chess.Board, skill: int) -> chess.Move:
        """Choose the opponent's move at a given strength (0-20)."""
        skill = max(0, min(20, int(skill)))
        level = self.cfg.levels.get(skill)
        if level is None:
            async def play(engine):
                if "Skill Level" in engine.options:
                    await engine.configure({"Skill Level": skill})
                return await engine.play(board, chess.engine.Limit(time=self.cfg.engine.move_time))
            return (await self._call(self.player, play)).move

        # Beginner levels: weighted random among the top lines + occasional human-like blunder.
        if self.rng.random() < level.blunder_rate:
            safe = [m for m in board.legal_moves if not _allows_mate_in_one(board, m)]
            if safe:
                return self.rng.choice(safe)

        async def lines(engine):
            if "Skill Level" in engine.options:
                await engine.configure({"Skill Level": 20})
            n = max(1, min(level.multipv, board.legal_moves.count()))
            return await engine.analyse(board, chess.engine.Limit(depth=8, time=self.cfg.engine.move_time), multipv=n)

        infos = await self._call(self.player, lines)
        cands: list[tuple[chess.Move, int]] = []
        for info in infos:
            if info.get("pv") and "score" in info:
                cands.append((info["pv"][0], info["score"].pov(board.turn).score(mate_score=MATE_CP)))
        if not cands:
            return next(iter(board.legal_moves))
        return weighted_choice(cands, level.temperature_cp, self.rng)


def weighted_choice(cands: list[tuple[chess.Move, int]], temperature: float, rng: random.Random) -> chess.Move:
    best = max(s for _, s in cands)
    weights = [math.exp(max(-50.0, (s - best) / max(1.0, temperature))) for _, s in cands]
    return rng.choices([m for m, _ in cands], weights=weights, k=1)[0]


def _allows_mate_in_one(board: chess.Board, move: chess.Move) -> bool:
    board.push(move)
    try:
        for reply in board.legal_moves:
            board.push(reply)
            mate = board.is_checkmate()
            board.pop()
            if mate:
                return True
        return False
    finally:
        board.pop()
