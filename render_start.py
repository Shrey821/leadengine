"""Render startup entrypoint: seeds DB, loads Gmail OAuth from env, and starts FastAPI + scheduler + flow ticker."""
from __future__ import annotations

import os
import shutil
from pathlib import Path

import uvicorn

ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)

DB_FILE = Path(os.getenv("LEADENGINE_DB", str(DATA_DIR / "leads.db")))
SEED_DB = ROOT / "seed" / "demo.db"
if not DB_FILE.exists() and SEED_DB.exists():
    DB_FILE.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(SEED_DB, DB_FILE)

SECRETS_DIR = Path(os.getenv("LEADENGINE_SECRETS_DIR", str(Path.home() / ".leadengine")))
SECRETS_DIR.mkdir(parents=True, exist_ok=True)
os.environ.setdefault("LEADENGINE_SECRETS_DIR", str(SECRETS_DIR))

if os.getenv("GMAIL_CLIENT_SECRET_JSON"):
    (SECRETS_DIR / "gmail_client_secret.json").write_text(os.environ["GMAIL_CLIENT_SECRET_JSON"], encoding="utf-8")
if os.getenv("GMAIL_TOKEN_JSON"):
    (SECRETS_DIR / "gmail_token.json").write_text(os.environ["GMAIL_TOKEN_JSON"], encoding="utf-8")

from leadengine.web import create_app  # noqa: E402

app = create_app(with_scheduler=True, with_flow=True)

if __name__ == "__main__":
    port = int(os.getenv("PORT", "8000"))
    uvicorn.run(app, host="0.0.0.0", port=port, log_level="warning")
