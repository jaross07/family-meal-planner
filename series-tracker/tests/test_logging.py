"""The container log shows the tracker's own INFO lines and never httpx's request URLs."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

SCRIPT = """
import logging, logging.config
from uvicorn.config import LOGGING_CONFIG
logging.config.dictConfig(LOGGING_CONFIG)
from backend.main import configure_logging
configure_logging(); configure_logging()
logging.getLogger("backend.jobs").info("sweep line")
logging.getLogger("httpx").info("GET https://prowlarr/?apikey=secret")
"""


def test_own_info_lines_show_and_request_urls_do_not(tmp_path: Path) -> None:
    root = Path(__file__).resolve().parents[1]
    env = {**os.environ, "PYTHONPATH": str(root), "SQLITE_DB_PATH": str(tmp_path / "t.db")}
    done = subprocess.run([sys.executable, "-c", SCRIPT], cwd=root, env=env, capture_output=True, text=True, check=True)
    out = done.stdout + done.stderr
    assert out.count("sweep line") == 1  # also when configured twice
    assert "INFO backend.jobs" in out and "apikey" not in out
