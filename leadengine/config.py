"""Settings. Keys come from .env; the demo command overrides some of these at runtime.

Other modules read these as `config.X` at call time, so the overrides take effect everywhere."""
from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")


def _flag(name: str, default: str = "0") -> bool:
    return os.getenv(name, default).strip().lower() in ("1", "true", "yes", "on")


# --- Mode -------------------------------------------------------------------
DEMO = False  # set by `python -m leadengine demo`: all traffic goes to the offline sandbox

# --- AI: any OpenAI-compatible chat-completions endpoint (Isoquant, OpenAI, Gemini, ...) ----
LLM_BASE_URL = os.getenv("LLM_BASE_URL", "https://api.isoquant.ai/v1").strip()
LLM_API_KEY = (os.getenv("LLM_API_KEY") or os.getenv("ISOQUANT_API_KEY") or "").strip()
LLM_MODEL = os.getenv("LLM_MODEL", "deepseek-v4.1-flash").strip()
LLM_THINKING = _flag("LLM_THINKING", "0")   # off: no hidden reasoning tokens (much faster, same answers here)

# --- Search (Indeed / Wellfound / G2 / LinkedIn signals, website lookup, POC names) -------
SERPER_API_KEY = os.getenv("SERPER_API_KEY", "").strip()       # serper.dev, 2,500 free queries

# --- Contacts -----------------------------------------------------------------
HUNTER_API_KEY = os.getenv("HUNTER_API_KEY", "").strip()
HUNTER_VERIFY = _flag("HUNTER_VERIFY", "1")   # verify the chosen POC email (1 extra credit)

DEALROOM_API_KEY = os.getenv("DEALROOM_API_KEY", "").strip()   # optional, see sources.py

# --- Run settings -----------------------------------------------------------
DEFAULT_DB_PATH = ROOT / "data" / "leads.db"
DB_PATH = Path(os.getenv("LEADENGINE_DB", DEFAULT_DB_PATH))
# Postgres (Neon) for the REAL dataset, used only while DB_PATH is still the default real path, so the dummy
# dataset, the offline demo, simulations and tests (which all point DB_PATH at a SQLite file) never touch it.
DATABASE_URL = os.getenv("LEADENGINE_DATABASE_URL", "").strip()
# The diagram shortlists 10, but some of those get dropped in the loop. Researching 20 leaves
# enough ICP-fit companies to fill a top 10. Set SHORTLIST_SIZE=10 to match the diagram exactly.
SHORTLIST_SIZE = int(os.getenv("SHORTLIST_SIZE", "20"))        # companies researched per run
TOP_N = int(os.getenv("TOP_N", "10"))                          # size of the daily outreach list
MIN_ICP_SCORE = int(os.getenv("MIN_ICP_SCORE", "40"))          # below this a company is not ICP-fit
MAX_PAGES_PER_COMPANY = int(os.getenv("MAX_PAGES_PER_COMPANY", "5"))  # homepage + 4 extra
NEWS_LOOKBACK_DAYS = int(os.getenv("NEWS_LOOKBACK_DAYS", "25"))
SCHEDULE_HOUR = int(os.getenv("SCHEDULE_HOUR", "8"))
SCHEDULE_MINUTE = int(os.getenv("SCHEDULE_MINUTE", "0"))
SCHEDULE_WEEKDAYS = {0, 1, 2, 3, 4}  # Mon-Fri

TARGET_STAGES = {"Series A", "Series B", "Series C"}


def llm_enabled() -> bool:
    return bool(LLM_BASE_URL and LLM_API_KEY and LLM_MODEL)


def mode_summary() -> dict:
    return {
        "demo": DEMO,
        "llm": llm_enabled(), "llm_model": LLM_MODEL or None,
        "search": bool(SERPER_API_KEY), "hunter": bool(HUNTER_API_KEY),
    }
