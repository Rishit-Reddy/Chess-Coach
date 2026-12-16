# Chess Coach

A local chess trainer for complete beginners. You play on a real board in your browser.
**Claude** (in Claude Code or Claude Desktop, connected through MCP) is your opponent and coach.
**Stockfish** keeps everyone honest: every move is validated by python-chess, and every judgement
comes from the engine, not from Claude's memory.

![Game with Claude coaching](docs/screenshots/game.png)

| Mistake? The game pauses so you can find it | Lessons with checked answers | Post-game review |
|---|---|---|
| ![](docs/screenshots/retry.png) | ![](docs/screenshots/lesson.png) | ![](docs/screenshots/review.png) |

## What it does

- **Play** as white or black against Stockfish (instant replies) or against Claude (Claude picks every move).
  Drag or tap to move, with legal-move dots, last-move and check highlights, and a promotion chooser
  (auto-queen by default). Works on phones.
- **Coaching that makes you think.** When you make a mistake, the game pauses: *"What does your opponent want?"*
  You can reveal the threat, take the move back, or play on.
- **Hints in three steps**: the idea, then the piece, then the move (arrow). Hints are counted in your review.
- **Honest move labels.** Moves are judged by how much they change your chance of winning, so dropping a
  pawn at +9 isn't a "blunder" but at 0.00 it is. Mate is handled separately (missed mate, walking into mate).
- **Concepts by name**: hanging piece, fork, pin, skewer, back-rank mate, development, king safety.
- **Lessons**: how the pieces move, check vs checkmate, opening principles, fork, pin, skewer, back-rank mate,
  K+Q vs K, K+R vs K. Any correct move is accepted, not just the model answer.
- **Practice from your own mistakes**: every mistake becomes a puzzle, repeated on a 1/3/7/14/30-day schedule.
- **Review**: accuracy, your 3 worst moves with the better move and the concept, and patterns across games.

## Setup

You need **Python 3.11+**, **[uv](https://docs.astral.sh/uv/)** and **Stockfish**.

### 1. Install Stockfish

| OS | Command |
|---|---|
| macOS | `brew install stockfish` |
| Ubuntu / Debian | `sudo apt install stockfish` (it goes to `/usr/games/stockfish`; that's found automatically) |
| Fedora | `sudo dnf install stockfish` |
| Windows | `winget install --id Stockfish.Stockfish`, or download from [stockfishchess.org](https://stockfishchess.org/download/) |

If it's somewhere unusual, set `STOCKFISH_PATH=/full/path/to/stockfish` or put the path in `config.toml`.
The app tells you on the page if it can't find Stockfish.

### 2. Install the Python dependencies

```bash
git clone <your repo url> chess-coach
cd chess-coach
uv sync
```

## Run the board

```bash
uv run python -m api
```

Open **http://127.0.0.1:8765**. You can play against Stockfish right away, no Claude needed.
The server only listens on your own machine (127.0.0.1).

## Connect Claude

The MCP server starts the board backend by itself if it isn't running, so with Claude connected
you don't need step "Run the board" at all.

### Claude Code

Open Claude Code **in this folder**:

```bash
cd chess-coach
claude
```

`.mcp.json` registers the `chess-coach` server. Approve it when Claude Code asks.
`.claude/settings.json` pre-approves the chess tools, so a game doesn't stop for a permission prompt on
every move. Delete that file if you'd rather approve each call. `CLAUDE.md` holds Claude's coaching rules.

To use it from any folder: `uv run python scripts/mcp_config.py` prints a `claude mcp add ...` command.

### Claude Desktop

```bash
uv run python scripts/mcp_config.py
```

This prints a JSON block with the absolute paths for your machine. Merge it into `claude_desktop_config.json`:

- macOS: `~/Library/Application Support/Claude/claude_desktop_config.json`
- Windows: `%APPDATA%\Claude\claude_desktop_config.json`

Then restart Claude Desktop. It looks like this:

```json
{
  "mcpServers": {
    "chess-coach": {
      "command": "/Users/you/.local/bin/uv",
      "args": ["run", "--directory", "/Users/you/chess-coach", "python", "-m", "mcp_server"]
    }
  }
}
```

Claude Desktop doesn't read `CLAUDE.md`. The server sends Claude a short version of the coaching rules.
For the full rules, paste `CLAUDE.md` into a Claude Desktop project's instructions.

## Start a game

Say to Claude:

> **Let's play, I'm white, skill 2**

Claude calls `new_game`, tells you to open the board, then waits for your move, comments on it and replies.
More things to try:

- *"Let's play, I'm black, skill 0, and let Stockfish move so it's fast. You just coach me."*
- *"Teach me forks."*, *"Start the back-rank lesson."*
- *"Review my last game."*, *"What mistakes do I keep making?"*

Skill levels: **0 Newcomer**, **1 Beginner**, **2 Casual**. These make human-like mistakes: Stockfish picks
from its top moves with some randomness and sometimes blunders on purpose. **3–20** use Stockfish's own Skill Level.
Note that Stockfish at skill 0 alone is already far too strong for a beginner, which is why levels 0–2 exist.

## How it fits together

```
 browser (web/)  ⇄ WebSocket/HTTP ⇄  FastAPI backend (api/)  ⇄ HTTP ⇄  MCP server (mcp_server/) ⇄ stdio ⇄ Claude
                                         │
                                   GameManager (engine/)  ── python-chess (rules)
                                         │                └─ Stockfish: "analyst" (full strength) + "player" (your level)
                                       SQLite (data/)
```

- **One owner of the game state**: the backend's `GameManager`. The MCP server is a thin HTTP client of it
  (option **a**). This keeps the board alive even if Claude disconnects, lets you restart either side on its
  own, and means Claude and the browser can never disagree about the position.
- **Two Stockfish processes**: UCI is one serial stream and "Skill Level" is a global setting, so analysis and
  play each get their own engine. Calls are async, locked, time-limited, and the engine restarts if it crashes.
- **Turn ownership**: every move carries the board's ply count and a game *epoch* (bumped by undo/new game).
  Stale or out-of-turn moves are rejected, so there are no double moves or moves on an old position.
- **Claude doesn't burn its context**: `wait_for_my_move` long-polls with compact results (about 30 tokens
  while waiting), and in Stockfish mode Claude only coaches, so the board never waits on Claude.

### MCP tools

`new_game`, `get_state`, `legal_moves`, `wait_for_my_move`, `analyze`, `engine_move`, `make_move`,
`post_comment`, `set_position`, `start_lesson`, `undo`, `set_opponent`, `get_mistake_history`, `review_game`.

### Configuration

`config.toml` holds the classification thresholds (both the win-% and the classic centipawn sets:
best ≤10, good ≤50, inaccuracy ≤100, mistake ≤250, blunder >250), engine depth and time, the opponent
levels, the pause-on-mistake rule and the practice schedule. Set `method = "cp"` to use raw centipawn loss.

### Layout

```
engine/       GameManager, Stockfish wrapper, classification, tactic detection, SQLite, lessons, review
api/          FastAPI app + WebSocket  (uv run python -m api)
mcp_server/   MCP stdio server         (uv run python -m mcp_server)
web/          the static page (chessground is vendored, so no build step and no CDN needed)
lessons/      lesson JSON files: title, FEN, goal, solution moves, hint, explanation
tests/        pytest: engine, classification, lessons, API, MCP end-to-end, browser (Playwright)
```

## Tests

```bash
uv run pytest            # 117 tests
uv run pytest -m "not gui"   # skip browser tests
```

The browser tests drive the real page in Chromium: tap and drag moves, promotion, hints, the mistake pause,
lessons, review and the mobile layout. They need a Playwright Chromium (`uv run playwright install chromium`),
or point `CHESS_COACH_CHROMIUM` at a Chrome/Chromium binary. Tests that need Stockfish are skipped without it.

## Adding a lesson

Drop a JSON file in `lessons/`. Goal types: `any`, `accept` (list of UCI moves), `capture` (target square,
optional piece), `mate` (multi-move lines script the opponent's replies), `eval` (Stockfish must rate the result
≥ `min_cp`), `checkmate_game` (play it out against best defence). `tests/test_lessons.py` checks every
position is legal and that the solution actually works.

## Licence

Chess Coach is free software, licensed under the **GNU General Public License v3.0 or later** (see [`LICENSE`](LICENSE)).
You can use, study, change and share it; anything you distribute that's based on it must also be GPL-3.0
with its source available.

Third-party parts:
- [chessground](https://github.com/lichess-org/chessground) (vendored in `web/vendor/`): GPL-3.0, see
  `web/vendor/CHESSGROUND_LICENSE`.
- [Stockfish](https://stockfishchess.org/): GPL-3.0, installed separately, not included in this repo.
