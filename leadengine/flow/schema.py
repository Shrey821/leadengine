"""Phase 4-5 tables. Added with CREATE TABLE IF NOT EXISTS: existing data is never touched.

Single source of truth for the schema; every phase 4-5 module reads and writes these tables.
Times are ISO-8601 UTC strings ending in 'Z' unless the column name says otherwise."""
from __future__ import annotations

from .. import db

SCHEMA = """
-- The flow state object (section 2A). state_json is the source of truth; threads holds indexed copies.
CREATE TABLE IF NOT EXISTS flow_state (
    flow_id TEXT PRIMARY KEY,
    company_id INTEGER NOT NULL,
    contact_id INTEGER,
    rev INTEGER NOT NULL DEFAULT 0,
    state_json TEXT NOT NULL,
    state_hash TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    lease_owner TEXT,
    lease_until TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_flow_active ON flow_state(company_id, contact_id) WHERE active = 1;

CREATE TABLE IF NOT EXISTS flow_keys (
    key_type TEXT NOT NULL,            -- message_id | provider_thread | calendar_event | invite_uid
    key_value TEXT NOT NULL,
    flow_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY (key_type, key_value)
);
CREATE INDEX IF NOT EXISTS ix_flow_keys_flow ON flow_keys(flow_id);

CREATE TABLE IF NOT EXISTS threads (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    flow_id TEXT UNIQUE NOT NULL,
    company_id INTEGER, contact_id INTEGER,
    provider_thread_id TEXT,
    state TEXT, owner TEXT DEFAULT 'agent',
    followups_sent INTEGER DEFAULT 0, agent_replies INTEGER DEFAULT 0,
    slot_nudges INTEGER DEFAULT 0, reschedule_rounds INTEGER DEFAULT 0, booked_changes INTEGER DEFAULT 0,
    next_action_at TEXT, next_action TEXT,
    last_inbound_at TEXT, last_outbound_at TEXT,
    intent_last TEXT, urgent INTEGER DEFAULT 0,
    created_at TEXT, updated_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_threads_next ON threads(next_action_at);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    flow_id TEXT NOT NULL,
    direction TEXT NOT NULL,           -- out | in
    kind TEXT,                         -- first_touch | follow_up | reply | slot_offer | slot_nudge | closing | booked_change | confirmation | clarify | inbound
    provider_message_id TEXT,          -- provider id (Gmail message id)
    rfc_message_id TEXT,               -- the Message-ID header
    in_reply_to TEXT, references_hdr TEXT,
    provider_thread_id TEXT,
    from_addr TEXT, to_addr TEXT,
    subject TEXT, body TEXT, body_clean TEXT,
    at TEXT NOT NULL,
    draft_id INTEGER,
    classified_intent TEXT, confidence REAL, model TEXT,
    raw_headers_json TEXT DEFAULT '{}',
    created_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_messages_provider ON messages(provider_message_id) WHERE provider_message_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS ix_messages_flow ON messages(flow_id, at);

-- Append-only event log; the flow state is a snapshot that can be rebuilt from it.
CREATE TABLE IF NOT EXISTS thread_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    flow_id TEXT NOT NULL,
    seq INTEGER NOT NULL,              -- = the revision this event produced
    at TEXT NOT NULL,
    event_type TEXT NOT NULL,
    from_state TEXT, to_state TEXT,
    reason TEXT,
    actor TEXT NOT NULL,               -- system | agent | human
    payload_json TEXT NOT NULL DEFAULT '{}',
    UNIQUE(flow_id, seq)
);

-- Drafted messages for a flow (follow-ups, replies, slot emails, nudges, ...): the review queue.
CREATE TABLE IF NOT EXISTS flow_drafts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    flow_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    step_key TEXT NOT NULL,
    based_on_rev INTEGER NOT NULL,     -- flow rev when drafted (send-time check 10.4)
    last_inbound_id INTEGER,           -- newest inbound message id when drafted
    subject TEXT, body TEXT,           -- final text after code inserted placeholders
    ai_subject TEXT, ai_body TEXT,     -- what the model wrote (for edit capture)
    model_json TEXT DEFAULT '{}',      -- the model's full JSON answer
    claims_json TEXT DEFAULT '[]',
    slots_json TEXT DEFAULT '[]',
    status TEXT NOT NULL DEFAULT 'review',  -- review | approved | queued | sent | held | discarded | expired
    hold_reason TEXT,
    prompt_name TEXT, prompt_version TEXT,
    created_at TEXT NOT NULL, updated_at TEXT
);
CREATE INDEX IF NOT EXISTS ix_flow_drafts_status ON flow_drafts(status);

CREATE TABLE IF NOT EXISTS validation_results (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    draft_id INTEGER NOT NULL,
    check_name TEXT NOT NULL,
    passed INTEGER NOT NULL,
    detail TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS decisions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    flow_id TEXT,
    prompt_name TEXT, prompt_version TEXT, model TEXT,
    input_hash TEXT, output_json TEXT,
    validators_passed INTEGER,
    final_action TEXT,
    cached INTEGER DEFAULT 0,
    created_at TEXT NOT NULL
);

-- Exactly-once sending (10.4).
CREATE TABLE IF NOT EXISTS outbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    flow_id TEXT NOT NULL,
    step_key TEXT NOT NULL,
    kind TEXT NOT NULL,
    draft_id INTEGER,
    status TEXT NOT NULL DEFAULT 'queued',   -- queued | sending | sent | failed | send_unknown
    provider_message_id TEXT, rfc_message_id TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    not_before TEXT,
    lease_until TEXT,
    created_at TEXT NOT NULL, updated_at TEXT,
    UNIQUE(flow_id, step_key)
);

CREATE TABLE IF NOT EXISTS slot_offers (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    flow_id TEXT NOT NULL,
    slots_json TEXT NOT NULL,          -- [{"n":1,"start":iso,"end":iso,"hold_id":..}]
    lead_tz TEXT, lead_tz_src TEXT,
    expires_at TEXT,
    chosen_n INTEGER,
    status TEXT DEFAULT 'open',        -- open | chosen | expired | released
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS calendar_holds (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    flow_id TEXT NOT NULL,
    calendar_id TEXT NOT NULL,
    start_utc TEXT NOT NULL, end_utc TEXT NOT NULL,
    event_id TEXT,
    expires_at TEXT,
    status TEXT NOT NULL DEFAULT 'held',     -- held | released | converted
    created_at TEXT NOT NULL,
    UNIQUE(calendar_id, start_utc)
);

CREATE TABLE IF NOT EXISTS bookings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    flow_id TEXT NOT NULL,
    calendar_event_id TEXT, invite_uid TEXT,
    start_utc TEXT, end_utc TEXT,
    meeting_link TEXT, attendee_email TEXT,
    status TEXT DEFAULT 'booked',            -- booked | moved | cancelled | held | no_show
    prep_brief_json TEXT DEFAULT '{}',
    created_at TEXT NOT NULL, updated_at TEXT
);

CREATE TABLE IF NOT EXISTS booking_changes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    flow_id TEXT NOT NULL,
    kind TEXT, requested_json TEXT,
    original_start TEXT, new_start TEXT,
    decision TEXT,                            -- accepted | countered | escalated | ack_only
    checks_json TEXT DEFAULT '{}',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS handoffs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    flow_id TEXT NOT NULL,
    reason TEXT,
    summary_json TEXT DEFAULT '{}',
    created_at TEXT NOT NULL,
    resolved_at TEXT,
    resolution TEXT                           -- convince | park | close | booked
);

-- Everything waiting on a person (human queue, unmatched replies, urgent items).
CREATE TABLE IF NOT EXISTS queue_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    flow_id TEXT,                             -- NULL for unmatched replies
    kind TEXT NOT NULL,                       -- handoff | review | unmatched | urgent | step_failed | no_show_check | watchdog | service
    reason TEXT,
    payload_json TEXT DEFAULT '{}',
    urgent INTEGER DEFAULT 0,
    due_at TEXT,
    created_at TEXT NOT NULL,
    resolved_at TEXT, resolution TEXT
);

CREATE TABLE IF NOT EXISTS crm_records (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    company_id INTEGER UNIQUE,
    flow_id TEXT,
    stage TEXT,
    payload_json TEXT DEFAULT '{}',
    notes_json TEXT DEFAULT '[]',
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS crm_links (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    company_id INTEGER NOT NULL,
    crm_system TEXT NOT NULL,
    crm_record_id TEXT,
    last_synced_at TEXT,
    last_payload_hash TEXT,
    last_error TEXT,
    attempts INTEGER DEFAULT 0,
    next_retry_at TEXT,
    UNIQUE(company_id, crm_system)
);

-- Resilience: service health (circuit breakers), LLM cache and call ledger.
CREATE TABLE IF NOT EXISTS service_health (
    service TEXT PRIMARY KEY,                 -- llm | gmail_send | gmail_read | calendar | hunter | crm | network
    status TEXT NOT NULL DEFAULT 'ok',        -- ok | open | needs_reauth | half_open
    consecutive_failures INTEGER DEFAULT 0,
    open_until TEXT,
    cooldown_s INTEGER DEFAULT 0,
    last_error TEXT,
    last_ok_at TEXT, last_fail_at TEXT,
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS llm_cache (
    input_hash TEXT PRIMARY KEY,
    prompt_name TEXT, prompt_version TEXT, model TEXT,
    output_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS llm_calls (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    flow_id TEXT,
    prompt_name TEXT,
    outcome TEXT NOT NULL                     -- ok | failed | cached | budget_blocked | breaker_blocked
);
CREATE INDEX IF NOT EXISTS ix_llm_calls_at ON llm_calls(at);
"""

TABLES = ["flow_state", "flow_keys", "threads", "messages", "thread_events", "flow_drafts", "validation_results",
          "decisions", "outbox", "slot_offers", "calendar_holds", "bookings", "booking_changes", "handoffs",
          "queue_items", "crm_records", "crm_links", "service_health", "llm_cache", "llm_calls"]


def init() -> None:
    with db.connect() as c:
        c.executescript(SCHEMA)
