import os
import sys

# Route legacy and modular startup through a single per-server SQLite store.
os.environ.setdefault("DATABASE_PATH", "database/bot.db")

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
