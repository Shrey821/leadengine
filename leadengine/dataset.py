"""Real data vs dummy data: kept in separate files, never mixed.

  real   data/leads.db   python -m leadengine run / serve      live runs, real sends (once a provider is set)
  dummy  data/dummy.db   python -m leadengine serve --dummy    built by learn-sim, for testing only
  demo   data/demo.db    python -m leadengine demo             the offline sandbox (fictional companies)

A dummy database carries the setting dataset=dummy. On it, live runs (Run now, the CLI, the scheduler)
are refused. Sends are dry runs unless DEMO_REDIRECT_TO is set, in which case they go through the real
provider to that inbox only (for demos). No prospect can be emailed from dummy data.

Companies scraped live by mistake into the dummy file on 2026-12-18 are kept as a snapshot
(data/dummy_scraped.json) and re-imported every time learn-sim rebuilds the dummy dataset."""
from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from . import config, db

DUMMY_DB = config.ROOT / "data" / "dummy.db"
REAL_DB = config.ROOT / "data" / "leads.db"
SNAPSHOT = config.ROOT / "data" / "dummy_scraped.json"


class DummyDataError(RuntimeError):
    pass


def is_dummy() -> bool:
    try:
        with db.connect() as c:
            r = c.execute("SELECT value FROM settings WHERE key='dataset'").fetchone()
        return bool(r) and json.loads(r[0]) == "dummy"
    except db.DatabaseError:
        return False


def name() -> str:
    return "demo" if config.DEMO else "dummy" if is_dummy() else "real"


def is_real_db() -> bool:
    """The real dataset: Postgres (when configured) or data/leads.db."""
    return db.using_postgres() or Path(config.DB_PATH).resolve() == REAL_DB.resolve()


def mark_dummy() -> None:
    if is_real_db():
        raise DummyDataError("refusing to mark the real database (data/leads.db) as dummy")
    from .outreach import store
    store.set_setting("dataset", "dummy")


def guard_live_run() -> None:
    if is_dummy() and not config.DEMO:
        raise DummyDataError("This is the dummy dataset: live runs are off here, so test data and real data never "
                             "mix. For a real run use the real data: python -m leadengine serve (or run).")


# --- the snapshot of live-scraped companies kept in the dummy dataset ----------------------------
TABLES = ("runs", "candidates", "companies", "contacts", "pages", "email_drafts")


def export_snapshot(src: Path, out: Path = SNAPSHOT) -> dict:
    """Copy the live runs (not learn-sim's) and their companies, contacts, pages and drafts out of a database."""
    c = sqlite3.connect(src)
    c.row_factory = sqlite3.Row
    try:
        runs = [dict(r) for r in c.execute("SELECT * FROM runs WHERE trigger NOT IN ('learn-sim','demo')")]
        ids = [r["id"] for r in runs]
        q = ",".join("?" * len(ids)) or "NULL"
        snap = {"runs": runs,
                "candidates": [dict(r) for r in c.execute(f"SELECT * FROM candidates WHERE run_id IN ({q})", ids)],
                "companies": [dict(r) for r in c.execute(f"SELECT * FROM companies WHERE run_id IN ({q})", ids)]}
        cids = [x["id"] for x in snap["companies"]]
        cq = ",".join("?" * len(cids)) or "NULL"
        for t in ("contacts", "pages", "email_drafts"):
            snap[t] = [dict(r) for r in c.execute(f"SELECT * FROM {t} WHERE company_id IN ({cq})", cids)]
    finally:
        c.close()
    out.write_text(json.dumps(snap, ensure_ascii=False, indent=1), encoding="utf-8")
    return {t: len(snap[t]) for t in TABLES}


def _insert(c, table: str, row: dict) -> int:
    row = {k: v for k, v in row.items() if k != "id"}
    return c.execute(f"INSERT INTO {table}({', '.join(row)}) VALUES ({', '.join('?' * len(row))})",
                     tuple(row.values())).lastrowid


def import_snapshot(path: Path = SNAPSHOT) -> dict:
    """Add the snapshot to the current database, which must be a dummy one. Ids are remapped."""
    if not path.exists():
        return {}
    if not is_dummy():
        raise DummyDataError("the scraped snapshot only goes into the dummy dataset")
    snap = json.loads(path.read_text(encoding="utf-8"))
    run_map, co_map, ct_map = {}, {}, {}
    with db._lock, db.connect() as c:
        for r in snap["runs"]:
            run_map[r["id"]] = _insert(c, "runs", {**r, "trigger": f"{r['trigger']} (live, kept as dummy data)"})
        for r in snap["candidates"]:
            _insert(c, "candidates", {**r, "run_id": run_map.get(r["run_id"])})
        for r in snap["companies"]:
            co_map[r["id"]] = _insert(c, "companies", {**r, "run_id": run_map.get(r["run_id"])})
        for r in snap["contacts"]:
            ct_map[r["id"]] = _insert(c, "contacts", {**r, "company_id": co_map[r["company_id"]],
                                                     "run_id": run_map.get(r["run_id"])})
        for r in snap["pages"]:
            _insert(c, "pages", {**r, "company_id": co_map[r["company_id"]], "run_id": run_map.get(r["run_id"])})
        for r in snap["email_drafts"]:
            _insert(c, "email_drafts", {**r, "company_id": co_map[r["company_id"]],
                                        "contact_id": ct_map.get(r["contact_id"])})
    return {t: len(snap[t]) for t in TABLES}
