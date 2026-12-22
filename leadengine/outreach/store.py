"""SQLite tables for drafts, sends, suppression, settings, style rules, shadow runs and the audit log.

All tables are created with CREATE TABLE IF NOT EXISTS, so they are added to an existing
database without touching its data. Same file as the leads (config.DB_PATH)."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

from .. import db

SCHEMA = """
CREATE TABLE IF NOT EXISTS email_drafts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    company_id INTEGER NOT NULL,
    contact_id INTEGER,
    version INTEGER NOT NULL,
    subject TEXT NOT NULL,
    body TEXT NOT NULL,
    claims_json TEXT NOT NULL DEFAULT '[]',   -- [{text, evidence_id, quote, url, ok, problem}]
    created_by TEXT NOT NULL,                 -- ai | human
    source TEXT,                              -- llm | template | human | shadow
    status TEXT NOT NULL DEFAULT 'draft',     -- draft | edited | approved | sent | failed | discarded
    held_reason TEXT,                         -- claim check failed: unbacked claims / numbers
    note TEXT,                                -- why autopilot left it for a human (sampled, gate failed...)
    gate_json TEXT DEFAULT '{}',              -- confidence-gate result at creation
    examples_json TEXT DEFAULT '[]',          -- send ids used as few-shot examples
    rules_json TEXT DEFAULT '[]',             -- style rule ids used
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_drafts_company ON email_drafts(company_id, version);
CREATE TABLE IF NOT EXISTS email_sends (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    draft_id INTEGER NOT NULL,
    company_id INTEGER NOT NULL,
    contact_id INTEGER,
    provider TEXT NOT NULL,                   -- dryrun | fake | gmail | resend
    provider_message_id TEXT,
    thread_id TEXT,
    to_email TEXT NOT NULL,
    to_email_status TEXT,                     -- verified | pattern_guess | unknown | invalid
    subject TEXT,
    ai_text TEXT,                             -- the first AI draft (subject + body)
    final_text TEXT,                          -- what was actually sent (subject + body, before footer)
    edit_ratio REAL,                          -- 0 = sent unchanged, 1 = fully rewritten
    edit_summary TEXT,                        -- one line: what the human changed
    sent_at TEXT NOT NULL,
    send_mode TEXT NOT NULL,                  -- manual | auto
    outcome TEXT NOT NULL DEFAULT 'sent',     -- sent | delivered | bounced | replied | complained
    outcome_at TEXT,
    error TEXT
);
CREATE INDEX IF NOT EXISTS ix_sends_company ON email_sends(company_id, sent_at);
CREATE TABLE IF NOT EXISTS suppression (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    value TEXT NOT NULL UNIQUE,               -- an email address or a bare domain
    kind TEXT NOT NULL,                       -- email | domain
    reason TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS style_rules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    rule TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'proposed',  -- proposed | approved | rejected
    evidence_json TEXT DEFAULT '[]',          -- the edit summaries it came from
    created_at TEXT NOT NULL,
    decided_at TEXT
);
CREATE TABLE IF NOT EXISTS shadow_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    send_id INTEGER NOT NULL,
    company_id INTEGER NOT NULL,
    subject TEXT,
    body TEXT,
    similarity REAL,                          -- 1 = identical to what the human sent
    edit_ratio REAL,                          -- the edit a human would have needed
    passed_gate INTEGER,
    gate_json TEXT DEFAULT '{}',
    examples_json TEXT DEFAULT '[]',
    rules_json TEXT DEFAULT '[]',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS email_memory (
    id INTEGER PRIMARY KEY AUTOINCREMENT,     -- one row per sent email: the retrieval store + its disagreement
    send_id INTEGER NOT NULL UNIQUE,
    company_id INTEGER NOT NULL,
    send_mode TEXT,
    profile_json TEXT DEFAULT '{}',           -- stage, size, industries, frameworks, signals, POC tier (retrieval keys)
    keywords TEXT,                            -- text for the BM25 keyword retriever
    embedding_json TEXT,                      -- optional dense vector (EMBED_MODEL)
    ai_text TEXT,
    final_text TEXT,
    words_added INTEGER, words_removed INTEGER, lines_added INTEGER, lines_removed INTEGER,
    word_ratio REAL, line_ratio REAL, subject_changed INTEGER,
    structural REAL,                          -- 0-100 from the diffs
    llm_score REAL,                           -- 0-100 from the LLM judge (NULL without a key)
    categories_json TEXT DEFAULT '[]',        -- what kind of disagreement: opener, length, claims, tone...
    reasons_json TEXT DEFAULT '[]',           -- one line per change, used as corrections for similar companies
    judge TEXT,                               -- llm | rules
    score REAL,                               -- final disagreement 0-100
    severity TEXT,                            -- none | low | medium | high
    retrieved_json TEXT DEFAULT '[]',         -- memory ids the draft was built from (closes the loop)
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    actor TEXT NOT NULL,                      -- human | autopilot | system
    action TEXT NOT NULL,
    company_id INTEGER,
    draft_id INTEGER,
    send_id INTEGER,
    detail_json TEXT DEFAULT '{}'
);
"""

TABLES = ("email_drafts", "email_sends", "suppression", "settings", "style_rules", "shadow_runs", "email_memory",
          "audit_log")


def init() -> None:
    with db.connect() as c:
        c.executescript(SCHEMA)
        cols = {r[1] for r in c.execute("PRAGMA table_info(email_drafts)")}
        if "note" not in cols:   # additive migration for databases created before the column existed
            c.execute("ALTER TABLE email_drafts ADD COLUMN note TEXT")
        cols = {r[1] for r in c.execute("PRAGMA table_info(email_sends)")}
        if "delivered_to" not in cols:   # demo redirect: the inbox it actually went to (to_email = the prospect)
            c.execute("ALTER TABLE email_sends ADD COLUMN delivered_to TEXT")
        cols = {r[1] for r in c.execute("PRAGMA table_info(shadow_runs)")}
        if "disagreement" not in cols:
            c.execute("ALTER TABLE shadow_runs ADD COLUMN disagreement REAL")


def _j(v) -> str:
    return json.dumps(v, ensure_ascii=False)


def _row(r, *json_keys) -> dict | None:
    if r is None:
        return None
    d = dict(r)
    for k in json_keys:
        if f"{k}_json" in d:
            d[k] = json.loads(d.pop(f"{k}_json") or ("{}" if k == "gate" else "[]"))
    return d


DRAFT_JSON = ("claims", "gate", "examples", "rules")


# --- settings -------------------------------------------------------------------------
def get_setting(key: str, default=None):
    with db.connect() as c:
        r = c.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return json.loads(r[0]) if r and r[0] is not None else default


def set_setting(key: str, value) -> None:
    with db._lock, db.connect() as c:
        c.execute("INSERT OR REPLACE INTO settings(key,value,updated_at) VALUES (?,?,?)", (key, _j(value), db.now()))


# --- drafts ---------------------------------------------------------------------------
def add_draft(company_id: int, contact_id: int | None, subject: str, body: str, claims: list, created_by: str,
              source: str, status: str = "draft", held_reason: str | None = None, gate: dict | None = None,
              examples: list | None = None, rules: list | None = None) -> int:
    with db._lock, db.connect() as c:
        v = c.execute("SELECT COALESCE(MAX(version),0)+1 FROM email_drafts WHERE company_id=?", (company_id,)).fetchone()[0]
        return c.execute(
            "INSERT INTO email_drafts(company_id,contact_id,version,subject,body,claims_json,created_by,source,status,"
            "held_reason,gate_json,examples_json,rules_json,created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (company_id, contact_id, v, subject, body, _j(claims), created_by, source, status, held_reason,
             _j(gate or {}), _j(examples or []), _j(rules or []), db.now())).lastrowid


def get_draft(draft_id: int) -> dict | None:
    with db.connect() as c:
        return _row(c.execute("SELECT * FROM email_drafts WHERE id=?", (draft_id,)).fetchone(), *DRAFT_JSON)


def drafts_for(company_id: int) -> list[dict]:
    with db.connect() as c:
        rows = c.execute("SELECT * FROM email_drafts WHERE company_id=? ORDER BY version DESC", (company_id,)).fetchall()
    return [_row(r, *DRAFT_JSON) for r in rows]


def current_draft(company_id: int) -> dict | None:
    with db.connect() as c:
        return _row(c.execute("SELECT * FROM email_drafts WHERE company_id=? ORDER BY version DESC LIMIT 1",
                              (company_id,)).fetchone(), *DRAFT_JSON)


def base_ai_draft(company_id: int, up_to_version: int) -> dict | None:
    """The AI draft a human version was edited from (the latest AI version at or before it)."""
    with db.connect() as c:
        return _row(c.execute("SELECT * FROM email_drafts WHERE company_id=? AND created_by='ai' AND version<=? "
                              "ORDER BY version DESC LIMIT 1", (company_id, up_to_version)).fetchone(), *DRAFT_JSON)


def set_draft_status(draft_id: int, status: str, note: str | None = ...) -> None:
    """note: why autopilot handed the draft back to a human (kept apart from held_reason)."""
    with db._lock, db.connect() as c:
        if note is ...:
            c.execute("UPDATE email_drafts SET status=? WHERE id=?", (status, draft_id))
        else:
            c.execute("UPDATE email_drafts SET status=?, note=? WHERE id=?", (status, note, draft_id))


def drafts_with_status(status: str) -> list[dict]:
    with db.connect() as c:
        rows = c.execute("SELECT * FROM email_drafts WHERE status=? ORDER BY id", (status,)).fetchall()
    return [_row(r, *DRAFT_JSON) for r in rows]


# --- sends ----------------------------------------------------------------------------
def add_send(**f) -> int:
    f.setdefault("sent_at", db.now())
    cols = ", ".join(f)
    with db._lock, db.connect() as c:
        return c.execute(f"INSERT INTO email_sends({cols}) VALUES ({', '.join('?' for _ in f)})",
                         tuple(f.values())).lastrowid


def update_send(send_id: int, **f) -> None:
    with db._lock, db.connect() as c:
        c.execute(f"UPDATE email_sends SET {', '.join(f'{k}=?' for k in f)} WHERE id=?", (*f.values(), send_id))


def get_send(send_id: int) -> dict | None:
    with db.connect() as c:
        r = c.execute("SELECT * FROM email_sends WHERE id=?", (send_id,)).fetchone()
    return dict(r) if r else None


def send_by_message_id(provider_message_id: str) -> dict | None:
    with db.connect() as c:
        r = c.execute("SELECT * FROM email_sends WHERE provider_message_id=?", (provider_message_id,)).fetchone()
    return dict(r) if r else None


def list_sends(limit: int = 500, mode: str | None = None, ok_only: bool = False) -> list[dict]:
    q, args = "SELECT * FROM email_sends WHERE 1=1", []
    if mode:
        q += " AND send_mode=?"
        args.append(mode)
    if ok_only:
        q += " AND error IS NULL"
    q += " ORDER BY id DESC LIMIT ?"
    args.append(limit)
    with db.connect() as c:
        return [dict(r) for r in c.execute(q, args)]


def sends_today() -> int:
    start = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0).isoformat(timespec="seconds")
    with db.connect() as c:
        # 'sim' rows are the learning simulation's history (learn-sim): never sent, so they don't use the cap.
        return c.execute("SELECT COUNT(*) FROM email_sends WHERE error IS NULL AND provider != 'sim' AND sent_at>=?",
                         (start,)).fetchone()[0]


def last_send_to_company(company_id: int, days: int) -> dict | None:
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")
    with db.connect() as c:
        r = c.execute("SELECT * FROM email_sends WHERE company_id=? AND error IS NULL AND sent_at>=? "
                      "ORDER BY id DESC LIMIT 1", (company_id, cutoff)).fetchone()
    return dict(r) if r else None


# --- suppression ----------------------------------------------------------------------
def suppress(value: str, reason: str) -> None:
    value = value.strip().lower()
    kind = "email" if "@" in value else "domain"
    with db._lock, db.connect() as c:
        c.execute("INSERT OR IGNORE INTO suppression(value,kind,reason,created_at) VALUES (?,?,?,?)",
                  (value, kind, reason, db.now()))


def unsuppress(value: str) -> None:
    with db._lock, db.connect() as c:
        c.execute("DELETE FROM suppression WHERE value=?", (value.strip().lower(),))


def is_suppressed(email: str) -> dict | None:
    email = (email or "").strip().lower()
    domain = email.rsplit("@", 1)[-1]
    with db.connect() as c:
        r = c.execute("SELECT * FROM suppression WHERE value=? OR value=?", (email, domain)).fetchone()
    return dict(r) if r else None


def list_suppression() -> list[dict]:
    with db.connect() as c:
        return [dict(r) for r in c.execute("SELECT * FROM suppression ORDER BY id DESC")]


# --- style rules ----------------------------------------------------------------------
def add_rule(rule: str, evidence: list) -> int | None:
    with db._lock, db.connect() as c:
        if c.execute("SELECT 1 FROM style_rules WHERE lower(rule)=lower(?)", (rule,)).fetchone():
            return None
        return c.execute("INSERT INTO style_rules(rule,status,evidence_json,created_at) VALUES (?,?,?,?)",
                         (rule, "proposed", _j(evidence), db.now())).lastrowid


def set_rule_status(rule_id: int, status: str) -> None:
    with db._lock, db.connect() as c:
        c.execute("UPDATE style_rules SET status=?, decided_at=? WHERE id=?", (status, db.now(), rule_id))


def list_rules(status: str | None = None) -> list[dict]:
    q = "SELECT * FROM style_rules" + (" WHERE status=?" if status else "") + " ORDER BY id"
    with db.connect() as c:
        return [_row(r, "evidence") for r in c.execute(q, (status,) if status else ())]


# --- shadow runs ----------------------------------------------------------------------
def add_shadow(**f) -> int:
    for k in ("gate", "examples", "rules"):
        if k in f:
            f[f"{k}_json"] = _j(f.pop(k))
    f.setdefault("created_at", db.now())
    with db._lock, db.connect() as c:
        return c.execute(f"INSERT INTO shadow_runs({', '.join(f)}) VALUES ({', '.join('?' for _ in f)})",
                         tuple(f.values())).lastrowid


def list_shadows(limit: int = 200) -> list[dict]:
    with db.connect() as c:
        return [_row(r, "gate", "examples", "rules")
                for r in c.execute("SELECT * FROM shadow_runs ORDER BY id DESC LIMIT ?", (limit,))]


# --- audit log ------------------------------------------------------------------------
def audit(actor: str, action: str, company_id: int | None = None, draft_id: int | None = None,
          send_id: int | None = None, **detail) -> None:
    with db._lock, db.connect() as c:
        c.execute("INSERT INTO audit_log(at,actor,action,company_id,draft_id,send_id,detail_json) VALUES (?,?,?,?,?,?,?)",
                  (db.now(), actor, action, company_id, draft_id, send_id, _j(detail)))


def list_audit(limit: int = 300) -> list[dict]:
    with db.connect() as c:
        return [_row(r, "detail") for r in c.execute("SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (limit,))]


def reset() -> None:
    with db._lock, db.connect() as c:
        for t in TABLES:
            c.execute(f"DELETE FROM {t}")


# --- email memory (retrieval store + disagreement) -------------------------------------------
MEMORY_JSON = ("profile", "categories", "reasons", "retrieved")


def save_memory(**f) -> int:
    for k in MEMORY_JSON:
        if k in f:
            f[f"{k}_json"] = _j(f.pop(k))
    if "embedding" in f:
        emb = f.pop("embedding")
        f["embedding_json"] = None if emb is None else _j(emb)
    f.setdefault("created_at", db.now())
    with db._lock, db.connect() as c:
        c.execute(f"INSERT OR REPLACE INTO email_memory({', '.join(f)}) VALUES ({', '.join('?' for _ in f)})",
                  tuple(f.values()))
        return c.execute("SELECT id FROM email_memory WHERE send_id=?", (f["send_id"],)).fetchone()[0]


def _memory(r) -> dict:
    d = _row(r, *MEMORY_JSON)
    d["embedding"] = json.loads(d.pop("embedding_json")) if d.get("embedding_json") else None
    return d


def list_memory(limit: int = 1000, usable_only: bool = False) -> list[dict]:
    """Newest first, joined with the send's current outcome. usable_only drops bounced/complained/failed sends."""
    q = ("SELECT m.*, s.outcome, s.error, s.subject AS sent_subject, s.sent_at FROM email_memory m "
         "JOIN email_sends s ON s.id = m.send_id")
    if usable_only:
        q += " WHERE s.error IS NULL AND s.outcome NOT IN ('bounced','complained')"
    q += " ORDER BY m.id DESC LIMIT ?"
    with db.connect() as c:
        return [_memory(r) for r in c.execute(q, (limit,))]


def get_memory_by_send(send_id: int) -> dict | None:
    with db.connect() as c:
        r = c.execute("SELECT * FROM email_memory WHERE send_id=?", (send_id,)).fetchone()
    return _memory(r) if r else None
