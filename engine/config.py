"""Load config.toml into plain dataclasses."""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG = ROOT / "config.toml"


@dataclass
class ServerCfg:
    host: str = "127.0.0.1"
    port: int = 8765
    db_path: str = "data/chess_coach.sqlite3"


@dataclass
class EngineCfg:
    path: str = ""
    threads: int = 1
    hash_mb: int = 32
    analysis_depth: int = 12
    analysis_time_cap: float = 1.0
    move_time: float = 0.3
    reply_delay_ms: int = 350


@dataclass
class ClassificationCfg:
    method: str = "winprob"
    cp_best: int = 10
    cp_good: int = 50
    cp_inaccuracy: int = 100
    cp_mistake: int = 250
    wp_best: float = 2.0
    wp_good: float = 6.0
    wp_inaccuracy: float = 12.0
    wp_mistake: float = 22.0
    eval_clamp_cp: int = 1000


@dataclass
class CoachingCfg:
    retry_on: list[str] = field(default_factory=lambda: ["mistake", "blunder"])
    retry_enabled: bool = True
    max_retries_per_game: int = 99


@dataclass
class LevelCfg:
    name: str
    multipv: int
    temperature_cp: float
    blunder_rate: float


@dataclass
class PuzzleCfg:
    intervals_days: list[int] = field(default_factory=lambda: [1, 3, 7, 14, 30])
    from_classes: list[str] = field(default_factory=lambda: ["mistake", "blunder"])


@dataclass
class Config:
    server: ServerCfg = field(default_factory=ServerCfg)
    engine: EngineCfg = field(default_factory=EngineCfg)
    classification: ClassificationCfg = field(default_factory=ClassificationCfg)
    coaching: CoachingCfg = field(default_factory=CoachingCfg)
    levels: dict[int, LevelCfg] = field(default_factory=dict)
    puzzles: PuzzleCfg = field(default_factory=PuzzleCfg)

    def db_file(self) -> Path:
        p = Path(self.server.db_path)
        return p if p.is_absolute() else ROOT / p


def _pick(cls, data: dict):
    names = cls.__dataclass_fields__.keys()
    return cls(**{k: v for k, v in data.items() if k in names})


def load_config(path: str | Path | None = None) -> Config:
    path = Path(path or os.environ.get("CHESS_COACH_CONFIG") or DEFAULT_CONFIG)
    data = tomllib.loads(path.read_text()) if path.exists() else {}
    cfg = Config(
        server=_pick(ServerCfg, data.get("server", {})),
        engine=_pick(EngineCfg, data.get("engine", {})),
        classification=_pick(ClassificationCfg, data.get("classification", {})),
        coaching=_pick(CoachingCfg, data.get("coaching", {})),
        puzzles=_pick(PuzzleCfg, data.get("puzzles", {})),
        levels={int(k): _pick(LevelCfg, v) for k, v in data.get("levels", {}).items()},
    )
    if not cfg.levels:
        cfg.levels = {
            0: LevelCfg("Newcomer", 8, 160, 0.22),
            1: LevelCfg("Beginner", 6, 90, 0.10),
            2: LevelCfg("Casual", 4, 40, 0.04),
        }
    if os.environ.get("CHESS_COACH_PORT"):
        cfg.server.port = int(os.environ["CHESS_COACH_PORT"])
    if os.environ.get("CHESS_COACH_DB"):
        cfg.server.db_path = os.environ["CHESS_COACH_DB"]
    return cfg


def level_name(cfg: Config, skill: int) -> str:
    if skill in cfg.levels:
        return cfg.levels[skill].name
    return f"Stockfish skill {skill}"
