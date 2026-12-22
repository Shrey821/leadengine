"""What running the engine costs: a ledger of every paid API call, plus the savings from caching and filtering.

Metered here (one row per real network call, in `api_usage`):
  * LLM (Isoquant / any OpenAI-compatible endpoint): prompt + completion tokens from the response's `usage`,
    priced per million tokens. Hooked onto ai.py's HTTP client from outside (ai.py itself is not edited).
  * Serper: one row per search actually sent (the in-process cache never reaches the network).
  * Hunter.io: one row per call, in credits (domain search 1, email finder 1, verifier 0.5). A 90-day cache hit
    is recorded as cached, with the money it saved.
Free services (Gmail, Google Calendar, Zoho CRM free tier, DuckDuckGo) are counted from their own tables.

Prices are list-price estimates and can be overridden in costs.env (see that file). Nothing here sends data
anywhere; a failure to record never affects the call being recorded."""
from __future__ import annotations

import json
import os
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from functools import wraps

from dotenv import load_dotenv

from . import config, db

load_dotenv(config.ROOT / "costs.env", override=False)


def _f(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, "").strip() or default)
    except ValueError:
        return default


# --- prices (USD) ---------------------------------------------------------------------------------------
LLM_IN_PER_M = _f("COST_LLM_INPUT_PER_M", 0.15)          # per 1M prompt tokens
LLM_OUT_PER_M = _f("COST_LLM_OUTPUT_PER_M", 0.60)        # per 1M completion tokens
SERPER_PER_QUERY = _f("COST_SERPER_PER_QUERY", 0.001)    # $50 for 50k queries (2,500 free once)
SERPER_FREE = int(_f("COST_SERPER_FREE_QUERIES", 2500))
HUNTER_PER_CREDIT = _f("COST_HUNTER_PER_CREDIT", 0.0245)  # Starter: $49 / 2,000 credits a month
HUNTER_FREE_MONTH = int(_f("COST_HUNTER_FREE_CREDITS", 50))
HOSTING_MONTH = _f("COST_HOSTING_MONTHLY", 5.0)          # Railway Hobby
DATABASE_MONTH = _f("COST_DATABASE_MONTHLY", 0.0)        # Neon free tier
HUNTER_CREDITS = {"domain-search": 1.0, "email-finder": 1.0, "email-verifier": 0.5}

SCHEMA = """
CREATE TABLE IF NOT EXISTS api_usage (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    service TEXT NOT NULL,
    op TEXT,
    stage TEXT,
    units REAL NOT NULL DEFAULT 0,
    unit TEXT,
    tokens_in INTEGER NOT NULL DEFAULT 0,
    tokens_out INTEGER NOT NULL DEFAULT 0,
    cost_usd REAL NOT NULL DEFAULT 0,
    saved_usd REAL NOT NULL DEFAULT 0,
    cached INTEGER NOT NULL DEFAULT 0,
    run_id INTEGER,
    flow_id TEXT
);
CREATE INDEX IF NOT EXISTS ix_api_usage_at ON api_usage(at);
"""

_ready: set = set()
_ready_lock = threading.Lock()
_local = threading.local()
current_run: int | None = None          # set by the pipeline while a run is going (one run at a time)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _db_key():
    return ("pg", config.DATABASE_URL) if db.using_postgres() else ("sqlite", str(config.DB_PATH))


def ensure() -> None:
    key = _db_key()
    if key in _ready:
        return
    with _ready_lock:
        if key in _ready:
            return
        with db.connect() as c:
            c.executescript(SCHEMA)
        _ready.add(key)


# --- who is spending: a per-thread tag ----------------------------------------------------------------------
@contextmanager
def tag(stage: str, op: str | None = None, flow_id: str | None = None):
    prev = getattr(_local, "tag", None)
    _local.tag = {"stage": stage, "op": op, "flow_id": flow_id}
    try:
        yield
    finally:
        _local.tag = prev


def tagged(stage: str):
    """Decorator: every metered call made inside `fn` is attributed to `stage`."""
    def deco(fn):
        @wraps(fn)
        def inner(*a, **kw):
            with tag(stage, op=fn.__name__):
                return fn(*a, **kw)
        return inner
    return deco


def _context() -> dict:
    t = getattr(_local, "tag", None) or {}
    stage = t.get("stage") or ("discovery" if current_run else "other")
    return {"stage": stage, "op": t.get("op"), "flow_id": t.get("flow_id"), "run_id": current_run}


def record(service: str, *, op: str | None = None, units: float = 1, unit: str = "call", cost: float = 0.0,
           saved: float = 0.0, cached: bool = False, tokens_in: int = 0, tokens_out: int = 0) -> None:
    if config.DEMO:
        return                               # the offline sandbox costs nothing and must not look like it does
    try:
        ensure()
        ctx = _context()
        with db.connect() as c:
            c.execute("INSERT INTO api_usage(at,service,op,stage,units,unit,tokens_in,tokens_out,cost_usd,saved_usd,"
                      "cached,run_id,flow_id) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                      (_now(), service, op or ctx["op"], ctx["stage"], units, unit, int(tokens_in), int(tokens_out),
                       round(cost, 6), round(saved, 6), int(cached), ctx["run_id"], ctx["flow_id"]))
    except Exception:  # noqa: BLE001 - metering must never break the call it meters
        pass


# --- per-service helpers ----------------------------------------------------------------------------------
def llm_cost(tokens_in: int, tokens_out: int) -> float:
    return tokens_in / 1e6 * LLM_IN_PER_M + tokens_out / 1e6 * LLM_OUT_PER_M


def serper_query() -> None:
    record("serper", op="search", units=1, unit="query", cost=SERPER_PER_QUERY)


def hunter_call(path: str, cached: bool) -> None:
    credits = HUNTER_CREDITS.get(path, 0.0)
    price = credits * HUNTER_PER_CREDIT
    if cached:
        record("hunter", op=path, units=credits, unit="credit", cost=0.0, saved=price, cached=True)
    else:
        record("hunter", op=path, units=credits, unit="credit", cost=price)


def _llm_response_hook(response) -> None:
    try:
        if response.status_code >= 400 or not response.request.url.path.endswith("/chat/completions"):
            return
        response.read()
        usage = (response.json() or {}).get("usage") or {}
        t_in, t_out = int(usage.get("prompt_tokens") or 0), int(usage.get("completion_tokens") or 0)
        try:
            model = json.loads(response.request.content or b"{}").get("model")
        except ValueError:
            model = None
        cost = usage.get("cost")                 # some gateways report the real charge; prefer it
        cost = float(cost) if isinstance(cost, (int, float)) else llm_cost(t_in, t_out)
        record("llm", op=_context()["op"] or model, units=1, unit="call", cost=cost,
               tokens_in=t_in, tokens_out=t_out)
    except Exception:  # noqa: BLE001
        pass


def install() -> None:
    """Meter ai.py's HTTP client without editing ai.py: wrap its client factory once."""
    from . import ai
    if getattr(ai._get_client, "_metered", False):
        return
    orig = ai._get_client

    def metered_client():
        client = orig()
        if not getattr(client, "_leadengine_metered", False):
            client.event_hooks["response"] = [*client.event_hooks.get("response", []), _llm_response_hook]
            client._leadengine_metered = True
        return client
    metered_client._metered = True
    ai._get_client = metered_client


install()


# --- the report -------------------------------------------------------------------------------------------
def _month_start() -> str:
    n = datetime.now(timezone.utc)
    return n.replace(day=1, hour=0, minute=0, second=0, microsecond=0).isoformat(timespec="seconds")


def _q(c, sql, params=()):
    return [dict(r) for r in c.execute(sql, params).fetchall()]


def summary() -> dict:
    ensure()
    month = _month_start()
    with db.connect() as c:
        by_service = _q(c, "SELECT service, COUNT(*) AS calls, SUM(cached) AS cached_calls, SUM(units) AS units, "
                           "SUM(tokens_in) AS tokens_in, SUM(tokens_out) AS tokens_out, SUM(cost_usd) AS cost, "
                           "SUM(saved_usd) AS saved FROM api_usage GROUP BY service")
        by_stage = _q(c, "SELECT stage, service, COUNT(*) AS calls, SUM(cost_usd) AS cost FROM api_usage "
                         "WHERE cached=0 GROUP BY stage, service")
        month_rows = _q(c, "SELECT service, SUM(cost_usd) AS cost, SUM(units) AS units FROM api_usage WHERE at>=? "
                           "GROUP BY service", (month,))
        per_run = _q(c, "SELECT run_id, service, COUNT(*) AS calls, SUM(cost_usd) AS cost FROM api_usage "
                        "WHERE run_id IS NOT NULL GROUP BY run_id, service")
        first = c.execute("SELECT MIN(at) FROM api_usage").fetchone()[0]
        runs = _q(c, "SELECT id, started_at, status, stats_json FROM runs ORDER BY id")
        llm_avg = c.execute("SELECT AVG(cost_usd) FROM api_usage WHERE service='llm' AND stage='reply agent' "
                            "AND cached=0").fetchone()[0]
        llm_avg_any = c.execute("SELECT AVG(cost_usd) FROM api_usage WHERE service='llm' AND cached=0").fetchone()[0]
        flow_calls = _q(c, "SELECT outcome, COUNT(*) AS n FROM llm_calls GROUP BY outcome") if _has(c, "llm_calls") else []
        counts = {
            "companies": _one(c, "SELECT COUNT(*) FROM companies"),
            "icp_fit": _one(c, "SELECT COUNT(*) FROM companies WHERE icp_fit=1"),
            "with_email": _one(c, "SELECT COUNT(DISTINCT company_id) FROM contacts WHERE is_primary=1 AND email IS NOT NULL"),
            "emails_sent": (_one(c, "SELECT COUNT(*) FROM outbox WHERE status='sent'") if _has(c, "outbox") else 0)
                           + (_one(c, "SELECT COUNT(*) FROM email_sends") if _has(c, "email_sends") else 0),
            "replies": _one(c, "SELECT COUNT(*) FROM messages WHERE direction='in'") if _has(c, "messages") else 0,
            "booked": _one(c, "SELECT COUNT(DISTINCT flow_id) FROM bookings") if _has(c, "bookings") else 0,
            "calendar_events": _one(c, "SELECT COUNT(*) FROM bookings") if _has(c, "bookings") else 0,
            "crm_records": _one(c, "SELECT COUNT(*) FROM crm_records") if _has(c, "crm_records") else 0,
        }

    # Runs from before metering existed: Serper count is in the run stats; LLM tokens were not recorded.
    metered_runs = {r["run_id"] for r in per_run}
    unmetered = []
    for r in runs:
        st = json.loads(r["stats_json"] or "{}")
        if r["id"] in metered_runs:
            continue
        q = int(st.get("search_queries") or 0)
        unmetered.append({"run_id": r["id"], "started_at": r["started_at"], "serper_queries": q,
                          "serper_cost": round(q * SERPER_PER_QUERY, 4), "researched": st.get("shortlisted", 0)})

    # Savings
    svc = {r["service"]: r for r in by_service}
    cache_saved_hunter = float((svc.get("hunter") or {}).get("saved") or 0)
    cached_llm = sum(r["n"] for r in flow_calls if r["outcome"] == "cached")
    blocked_llm = sum(r["n"] for r in flow_calls if r["outcome"] in ("budget_blocked", "breaker_blocked"))
    avg = llm_avg or llm_avg_any or 0.0
    cache_saved_llm = cached_llm * avg

    # Funnel: paid research is only spent on companies that pass the free Stage 1 filter.
    cand = sum(int(json.loads(r["stats_json"] or "{}").get("candidates") or 0) for r in runs)
    researched = sum(int(json.loads(r["stats_json"] or "{}").get("shortlisted") or 0) for r in runs)
    research_cost = sum(float(r["cost"] or 0) for r in by_stage if r["stage"] == "discovery")
    research_cost += sum(u["serper_cost"] for u in unmetered)
    per_company = research_cost / researched if researched else 0.0
    funnel_saved = max(0, cand - researched) * per_company

    variable = sum(float(r["cost"] or 0) for r in by_service) + sum(u["serper_cost"] for u in unmetered)
    month_variable = sum(float(r["cost"] or 0) for r in month_rows)
    fixed_month = HOSTING_MONTH + DATABASE_MONTH

    def per(n):
        return round(variable / n, 4) if n else None

    return {
        "metered_since": first,
        "prices": {"llm_input_per_m": LLM_IN_PER_M, "llm_output_per_m": LLM_OUT_PER_M,
                   "serper_per_query": SERPER_PER_QUERY, "serper_free": SERPER_FREE,
                   "hunter_per_credit": HUNTER_PER_CREDIT, "hunter_free_month": HUNTER_FREE_MONTH,
                   "hosting_month": HOSTING_MONTH, "database_month": DATABASE_MONTH, "llm_model": config.LLM_MODEL},
        "totals": {"variable": round(variable, 4), "month_variable": round(month_variable, 4),
                   "fixed_month": fixed_month, "month_total": round(month_variable + fixed_month, 4)},
        "by_service": by_service, "by_stage": by_stage, "month": month_rows, "per_run": per_run,
        "unmetered_runs": unmetered, "counts": counts,
        "unit_costs": {"per_company_researched": round(per_company, 4), "per_icp_lead": per(counts["icp_fit"]),
                       "per_email_sent": per(counts["emails_sent"]), "per_booked_call": per(counts["booked"])},
        "savings": {"hunter_cache": round(cache_saved_hunter, 4), "llm_cache": round(cache_saved_llm, 4),
                    "llm_cache_hits": cached_llm, "llm_blocked_by_budget": blocked_llm,
                    "funnel": round(funnel_saved, 4), "candidates": cand, "researched": researched,
                    "total": round(cache_saved_hunter + cache_saved_llm + funnel_saved, 4)},
        "free": [
            {"service": "Gmail API", "use": "send, read replies", "count": counts["emails_sent"], "unit": "emails sent"},
            {"service": "Google Calendar API", "use": "free/busy, holds, invites", "count": counts["calendar_events"], "unit": "bookings"},
            {"service": "Zoho CRM (free plan)", "use": "lead and deal records", "count": counts["crm_records"], "unit": "records"},
            {"service": "News RSS (TechCrunch, Google News)", "use": "funding news", "count": None, "unit": None},
            {"service": "DuckDuckGo", "use": "website lookup fallback", "count": None, "unit": None},
        ],
    }


def _has(c, table: str) -> bool:
    try:
        c.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchall()
        return True
    except Exception:  # noqa: BLE001
        if hasattr(c, "rollback"):
            try:
                c.rollback()
            except Exception:  # noqa: BLE001
                pass
        return False


def _one(c, sql):
    try:
        return c.execute(sql).fetchone()[0] or 0
    except Exception:  # noqa: BLE001
        return 0
