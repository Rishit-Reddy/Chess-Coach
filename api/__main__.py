"""Run the backend: uv run python -m api"""
import uvicorn

from engine.config import load_config

if __name__ == "__main__":
    cfg = load_config()
    print(f"Chess Coach: open http://{cfg.server.host}:{cfg.server.port}")
    uvicorn.run("api.app:app", host=cfg.server.host, port=cfg.server.port, log_level="warning")
