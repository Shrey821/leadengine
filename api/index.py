"""Vercel serverless entrypoint for Sprinto · Outbound Engine."""
from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

TMP_DB = Path("/tmp/leads.db")
SEED_DB = ROOT / "seed" / "demo.db"

if not TMP_DB.exists() and SEED_DB.exists():
    shutil.copyfile(SEED_DB, TMP_DB)

os.environ.setdefault("LEADENGINE_DB", str(TMP_DB))

SECRETS_DIR = Path("/tmp/.leadengine")
SECRETS_DIR.mkdir(parents=True, exist_ok=True)
os.environ.setdefault("LEADENGINE_SECRETS_DIR", str(SECRETS_DIR))

if os.getenv("GMAIL_CLIENT_SECRET_JSON"):
    (SECRETS_DIR / "gmail_client_secret.json").write_text(os.environ["GMAIL_CLIENT_SECRET_JSON"], encoding="utf-8")
if os.getenv("GMAIL_TOKEN_JSON"):
    (SECRETS_DIR / "gmail_token.json").write_text(os.environ["GMAIL_TOKEN_JSON"], encoding="utf-8")

from leadengine import config, db  # noqa: E402
from leadengine.web import create_app  # noqa: E402

config.DB_PATH = TMP_DB
db.init()
db.mark_stale_runs_failed()

app = create_app(with_scheduler=False, with_flow=False)
