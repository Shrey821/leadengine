"""Storage: runs, discovery candidates, companies, fetched pages. SQLite by default; Postgres (Neon) for the
real dataset when LEADENGINE_DATABASE_URL is set (see pg.py)."""
from __future__ import annotations

import json
import re
import sqlite3
import threading
from datetime import datetime, timezone

from . import config

_lock = threading.Lock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    trigger TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT NOT NULL DEFAULT 'running',     -- running | done | failed
    stats_json TEXT DEFAULT '{}',
    log TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS candidates (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL,
    name TEXT NOT NULL,
    stage TEXT,
    amount TEXT,
    b2b_software INTEGER,
    source TEXT,
    url TEXT,
    headline TEXT,
    published TEXT,
    selected INTEGER NOT NULL DEFAULT 0,
    skip_reason TEXT
);
CREATE TABLE IF NOT EXISTS companies (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    norm_name TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    website TEXT,
    domain TEXT,
    run_id INTEGER,
    source TEXT,
    source_url TEXT,
    headline TEXT,
    funding_stage TEXT,
    funding_amount TEXT,
    status TEXT NOT NULL,          -- qualified | flagged | dropped | error
    status_reason TEXT,
    score INTEGER,
    tier TEXT,
    confidence REAL,
    breakdown_json TEXT DEFAULT '{}',
    evidence_json TEXT DEFAULT '{}',
    summary TEXT,
    angle TEXT,
    one_liner TEXT,
    icp_fit INTEGER NOT NULL DEFAULT 0,  -- 1 = passes the ICP rubric (score >= MIN_ICP_SCORE, no disqualifier)
    rank INTEGER,                        -- 1..TOP_N within its run = today's outreach list
    disqualifier TEXT,
    reasons_json TEXT DEFAULT '[]',
    poc_role TEXT,
    email_pattern TEXT,
    contact_notes TEXT,
    people_json TEXT DEFAULT '[]',
    pages_fetched INTEGER DEFAULT 0,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS contacts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    company_id INTEGER NOT NULL,
    run_id INTEGER,
    name TEXT,
    title TEXT,
    tier INTEGER,                -- 1 compliance leader, 2 security leader, 3 CTO, 4 CEO, 5 inbox
    role TEXT,
    email TEXT,
    email_source TEXT,           -- Hunter domain search | Hunter email finder | Pattern ... | Published on website
    email_status TEXT,           -- valid | invalid | accept_all | unknown | unverified guess | ...
    confidence INTEGER,
    linkedin TEXT,
    source TEXT,
    source_url TEXT,
    is_primary INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS api_cache (
    key TEXT PRIMARY KEY,        -- e.g. hunter:domain-search:domain=acme.com
    response_json TEXT NOT NULL,
    fetched_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS pages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    company_id INTEGER NOT NULL,
    run_id INTEGER,
    url TEXT NOT NULL,
    kind TEXT,
    status_code INTEGER,
    chars INTEGER,
    note TEXT,
    fetched_at TEXT NOT NULL
);
"""


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def norm_name(name: str) -> str:
    n = name.lower()
    n = re.sub(r"\b(inc|ltd|llc|corp|corporation|technologies|labs|ai|hq|co)\b\.?", " ", n)
    return re.sub(r"[^a-z0-9]", "", n) or re.sub(r"[^a-z0-9]", "", name.lower())


class _Conn(sqlite3.Connection):
    """`with connect() as c:` commits (or rolls back) AND closes. Plain sqlite3 only commits,
    leaving the file open until garbage collection (a leak in the server, a lock on Windows)."""
    def __exit__(self, exc_type, exc, tb):
        try:
            return super().__exit__(exc_type, exc, tb)
        finally:
            self.close()


def using_postgres() -> bool:
    """True only for the real dataset: a database URL is configured and nobody redirected DB_PATH to a
    SQLite file (dummy, demo, simulations, tests)."""
    return bool(config.DATABASE_URL) and config.DB_PATH == config.DEFAULT_DB_PATH


# What callers catch for "the database is unavailable/unreadable", on either backend.
from . import pg as _pg  # noqa: E402
DatabaseError = (sqlite3.Error, _pg.Error)


def connect():
    if using_postgres():
        return _pg.connect(config.DATABASE_URL)
    config.DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(config.DB_PATH, check_same_thread=False, timeout=30, factory=_Conn)
    conn.row_factory = sqlite3.Row
    return conn


def init() -> None:
    with connect() as c:
        c.executescript(SCHEMA)
    from .outreach import store   # phase 2/3 tables (drafts, sends, ...): added, never altered
    store.init()
    from .flow import schema      # phase 4/5 tables (flows, messages, outbox, calendar, CRM, ...)
    schema.init()


# --- runs -------------------------------------------------------------------
def start_run(trigger: str) -> int:
    with _lock, connect() as c:
        cur = c.execute("INSERT INTO runs(trigger, started_at) VALUES (?, ?)", (trigger, now()))
        return cur.lastrowid


def append_log(run_id: int, line: str) -> None:
    with _lock, connect() as c:
        c.execute("UPDATE runs SET log = log || ? WHERE id = ?", (line + "\n", run_id))


def finish_run(run_id: int, status: str, stats: dict) -> None:
    with _lock, connect() as c:
        c.execute("UPDATE runs SET finished_at=?, status=?, stats_json=? WHERE id=?",
                  (now(), status, json.dumps(stats), run_id))


def mark_stale_runs_failed() -> None:
    """A run still 'running' after 2 hours was interrupted (a normal run takes minutes).
    Younger ones may be live in another process (e.g. the CLI while the dashboard runs)."""
    from datetime import timedelta
    cutoff = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat(timespec="seconds")
    with _lock, connect() as c:
        c.execute("UPDATE runs SET status='failed', finished_at=?, log = log || ? "
                  "WHERE status='running' AND started_at < ?",
                  (now(), "Interrupted (process stopped before the run finished)\n", cutoff))


def list_runs(limit: int = 30) -> list[dict]:
    with connect() as c:
        rows = c.execute("SELECT * FROM runs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return [_run(r) for r in rows]


def get_run(run_id: int) -> dict | None:
    with connect() as c:
        r = c.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
    return _run(r) if r else None


def _run(r: sqlite3.Row) -> dict:
    d = dict(r)
    d["stats"] = json.loads(d.pop("stats_json") or "{}")
    return d


# --- candidates -------------------------------------------------------------
def add_candidate(run_id: int, cand: dict, selected: bool, skip_reason: str | None) -> None:
    b2b = cand.get("b2b_software")
    with _lock, connect() as c:
        c.execute(
            "INSERT INTO candidates(run_id,name,stage,amount,b2b_software,source,url,headline,published,selected,skip_reason)"
            " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (run_id, cand["name"], cand.get("stage"), cand.get("amount"),
             None if b2b is None else int(bool(b2b)), cand.get("source"), cand.get("url"),
             cand.get("headline"), cand.get("published"), int(selected), skip_reason))


def list_candidates(run_id: int) -> list[dict]:
    with connect() as c:
        rows = c.execute("SELECT * FROM candidates WHERE run_id=? ORDER BY selected DESC, id", (run_id,)).fetchall()
    return [dict(r) for r in rows]


def known_names() -> set[str]:
    with connect() as c:
        return {r[0] for r in c.execute("SELECT norm_name FROM companies")}


# --- companies --------------------------------------------------------------
def save_company(data: dict) -> int:
    data = dict(data)
    for key in ("breakdown", "evidence", "people", "reasons"):
        if key in data:
            data[f"{key}_json"] = json.dumps(data.pop(key))
    data["norm_name"] = norm_name(data["name"])
    data["updated_at"] = now()
    with _lock, connect() as c:
        row = c.execute("SELECT id FROM companies WHERE norm_name=?", (data["norm_name"],)).fetchone()
        if row:
            sets = ", ".join(f"{k}=?" for k in data)
            c.execute(f"UPDATE companies SET {sets} WHERE id=?", (*data.values(), row["id"]))
            return row["id"]
        data["created_at"] = data["updated_at"]
        cols = ", ".join(data)
        marks = ", ".join("?" for _ in data)
        return c.execute(f"INSERT INTO companies({cols}) VALUES ({marks})", tuple(data.values())).lastrowid


def add_page(company_id: int, run_id: int, url: str, kind: str, status_code: int | None,
             chars: int, note: str = "") -> None:
    with _lock, connect() as c:
        c.execute("INSERT INTO pages(company_id,run_id,url,kind,status_code,chars,note,fetched_at) VALUES (?,?,?,?,?,?,?,?)",
                  (company_id, run_id, url, kind, status_code, chars, note, now()))


def save_contacts(company_id: int, run_id: int, contacts: list[dict]) -> None:
    cols = ("name", "title", "tier", "role", "email", "email_source", "email_status", "confidence", "linkedin",
            "source", "source_url")
    with _lock, connect() as c:
        c.execute("DELETE FROM contacts WHERE company_id=?", (company_id,))
        for ct in contacts:
            c.execute(f"INSERT INTO contacts(company_id,run_id,{','.join(cols)},is_primary,created_at) "
                      f"VALUES (?,?,{','.join('?' * len(cols))},?,?)",
                      (company_id, run_id, *[ct.get(k) for k in cols], int(bool(ct.get("is_primary"))), now()))


def set_ranks(run_id: int, ranked_ids: list[int]) -> None:
    with _lock, connect() as c:
        c.execute("UPDATE companies SET rank=NULL WHERE run_id=?", (run_id,))
        for i, cid in enumerate(ranked_ids, 1):
            c.execute("UPDATE companies SET rank=? WHERE id=?", (i, cid))


def list_companies() -> list[dict]:
    with connect() as c:
        rows = c.execute("SELECT * FROM companies ORDER BY run_id DESC, (rank IS NULL), rank, "
                         "(score IS NULL), score DESC, id").fetchall()
        prim = {r["company_id"]: dict(r) for r in c.execute("SELECT * FROM contacts WHERE is_primary=1")}
    out = []
    for r in rows:
        d = _company(r)
        d["poc"] = prim.get(d["id"])
        out.append(d)
    return out


def get_company(company_id: int) -> dict | None:
    with connect() as c:
        r = c.execute("SELECT * FROM companies WHERE id=?", (company_id,)).fetchone()
        if not r:
            return None
        d = _company(r)
        d["pages"] = [dict(p) for p in c.execute(
            "SELECT * FROM pages WHERE company_id=? AND run_id=? ORDER BY id", (company_id, d["run_id"]))]
        d["contacts"] = [dict(p) for p in c.execute(
            "SELECT * FROM contacts WHERE company_id=? ORDER BY is_primary DESC, tier, id", (company_id,))]
        d["poc"] = next((x for x in d["contacts"] if x["is_primary"]), None)
    return d


def _company(r: sqlite3.Row) -> dict:
    d = dict(r)
    for key in ("breakdown", "evidence", "people", "reasons"):
        d[key] = json.loads(d.pop(f"{key}_json") or ("[]" if key in ("people", "reasons") else "{}"))
    return d


# --- paid-API cache (Hunter credits) ---------------------------------------------------
def cache_get(key: str, max_age_days: int = 30):
    from datetime import timedelta
    cutoff = (datetime.now(timezone.utc) - timedelta(days=max_age_days)).isoformat(timespec="seconds")
    with connect() as c:
        r = c.execute("SELECT response_json FROM api_cache WHERE key=? AND fetched_at>=?", (key, cutoff)).fetchone()
    return json.loads(r[0]) if r else None


def cache_put(key: str, value) -> None:
    with _lock, connect() as c:
        c.execute("INSERT OR REPLACE INTO api_cache(key,response_json,fetched_at) VALUES (?,?,?)",
                  (key, json.dumps(value), now()))


def hunter_cache_for(domain: str) -> list[dict]:
    """Every stored Hunter.io answer for a domain (domain search, email finder, verifier),
    newest first, so the dashboard can show exactly what Hunter returned (D102)."""
    domain = (domain or "").lower().strip()
    if not domain:
        return []
    with connect() as c:
        rows = c.execute("SELECT key, response_json, fetched_at FROM api_cache WHERE key LIKE 'hunter:%' "
                         "AND (key LIKE ? OR key LIKE ?) ORDER BY fetched_at DESC",
                         (f"%domain={domain}%", f"%@{domain}%")).fetchall()
    out = []
    for key, js, at in rows:
        _, path, params = key.split(":", 2)
        out.append({"call": path, "params": dict(kv.split("=", 1) for kv in params.split("&") if "=" in kv),
                    "fetched_at": at, "data": json.loads(js)})
    return out


def reset_data() -> None:
    """Empty every table (used by the demo sandbox so 'Run now' starts fresh)."""
    with _lock, connect() as c:
        for t in ("runs", "candidates", "companies", "contacts", "pages", "api_cache"):
            c.execute(f"DELETE FROM {t}")
    from .outreach import store
    store.reset()
