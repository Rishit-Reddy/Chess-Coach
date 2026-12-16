import random

import pytest
import pytest_asyncio

from engine.config import load_config
from engine.db import DB
from engine.game_manager import GameManager
from engine.stockfish import EngineService, StockfishNotFound, find_stockfish


def _have_stockfish() -> bool:
    try:
        find_stockfish()
        return True
    except StockfishNotFound:
        return False


needs_stockfish = pytest.mark.skipif(not _have_stockfish(), reason="Stockfish not installed")


@pytest.fixture
def cfg(tmp_path):
    c = load_config()
    c.server.db_path = str(tmp_path / "test.sqlite3")
    c.engine.reply_delay_ms = 0
    return c


@pytest.fixture
def db(cfg):
    d = DB(cfg.db_file())
    yield d
    d.close()


@pytest_asyncio.fixture
async def engine(cfg):
    if not _have_stockfish():
        pytest.skip("Stockfish not installed")
    e = EngineService(cfg, rng=random.Random(1))
    await e.start()
    yield e
    await e.close()


@pytest_asyncio.fixture
async def gm(cfg, engine, db):
    m = GameManager(cfg, engine, db)
    yield m
    m._cancel_opponent()


async def settle(gm, timeout=10.0):
    """Wait until any pending engine reply has been played."""
    import asyncio
    if gm._opp_task:
        await asyncio.wait_for(asyncio.shield(gm._opp_task), timeout)
