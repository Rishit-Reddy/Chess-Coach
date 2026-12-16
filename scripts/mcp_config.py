"""Print ready-to-paste MCP configs with this machine's absolute paths.

    uv run python scripts/mcp_config.py
"""
import json
import platform
import shutil
from pathlib import Path

root = Path(__file__).resolve().parent.parent
uv = shutil.which("uv") or "uv"
server = {"command": uv, "args": ["run", "--directory", str(root), "python", "-m", "mcp_server"]}

if platform.system() == "Darwin":
    desktop = "~/Library/Application Support/Claude/claude_desktop_config.json"
elif platform.system() == "Windows":
    desktop = r"%APPDATA%\Claude\claude_desktop_config.json"
else:
    desktop = "~/.config/Claude/claude_desktop_config.json"

print("Claude Desktop: merge this into", desktop, "and restart Claude Desktop:\n")
print(json.dumps({"mcpServers": {"chess-coach": server}}, indent=2))
print("\nClaude Code (any folder): run this once:\n")
print(f"claude mcp add chess-coach -- {uv} run --directory \"{root}\" python -m mcp_server")
print("\nClaude Code inside this folder needs nothing: .mcp.json is already here.")
