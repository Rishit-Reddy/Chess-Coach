import chess

from engine.stockfish import MATE_CP, terminal_eval


async def test_analyse_multipv(engine):
    lines = await engine.analyse(chess.Board(), multipv=3)
    assert len(lines) == 3 and all(l.best for l in lines)
    assert len({l.best for l in lines}) == 3


async def test_mate_in_one_found(engine):
    ev = await engine.evaluate(chess.Board("6k1/5ppp/8/8/8/8/5PPP/3R2K1 w - - 0 1"))
    assert ev.mate == 1 and ev.best == "d1d8" and ev.cp > 0


async def test_terminal_positions():
    mated = chess.Board("3R2k1/5ppp/8/8/8/8/5PPP/6K1 b - - 1 1")
    assert terminal_eval(mated).terminal == "checkmate" and terminal_eval(mated).cp == MATE_CP
    stale = chess.Board("7k/5Q2/6K1/8/8/8/8/8 b - - 0 1")
    assert terminal_eval(stale).terminal == "stalemate"


async def test_pick_move_all_levels_legal(engine):
    b = chess.Board("r1bqkbnr/pppp1ppp/2n5/4p3/4P3/5N2/PPPP1PPP/RNBQKB1R w KQkq - 2 3")
    for lvl in (0, 1, 2, 5, 20):
        mv = await engine.pick_move(b, lvl)
        assert mv in b.legal_moves


async def test_beginner_level_is_weaker(engine):
    """Level 0 should not always play the engine's top move."""
    b = chess.Board("r1bqkbnr/pppp1ppp/2n5/4p3/4P3/5N2/PPPP1PPP/RNBQKB1R w KQkq - 2 3")
    best = (await engine.evaluate(b)).best
    picks = {(await engine.pick_move(b, 0)).uci() for _ in range(12)}
    assert len(picks) > 1 or best not in picks


async def test_engine_restarts_after_crash(engine):
    engine.analyst.engine.transport.kill()
    import asyncio
    await asyncio.sleep(0.3)
    ev = await engine.analyse(chess.Board(), multipv=1)
    assert ev and ev[0].best
