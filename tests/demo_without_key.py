"""Runs the app locally with stand-in agents, to look at the screens without a Gemini key.  python tests/demo_without_key.py"""
import sys
from pathlib import Path

sys.path[:0] = [str(Path(__file__).parent), str(Path(__file__).parent.parent)]
import stand_in_agents  # noqa: E402
import uvicorn  # noqa: E402

from app.main import app  # noqa: E402

stand_in_agents.install(setattr)
uvicorn.run(app, port=8011, log_level="warning")
