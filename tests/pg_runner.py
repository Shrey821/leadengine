"""Run the whole unittest suite against Postgres instead of SQLite.

    python -m tests.pg_runner [unittest args / dotted test names]

Every test builds a throwaway database by pointing config.DB_PATH at a temp file. Here that path is mapped
to its own Postgres SCHEMA (t<pid>_<hash>) in the database named by LEADENGINE_TEST_DATABASE_URL (in .env.neon or the
environment), so tests stay isolated exactly as the temp files did. Use a throwaway Neon branch, never the
real data: this run's schemas are dropped at the end.

Uses the DIRECT endpoint (the host without "-pooler"), because the pooler refuses the search_path startup option."""
from __future__ import annotations

import hashlib
import os
import sys
import unittest
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env.neon")

URL = (os.getenv("LEADENGINE_TEST_DATABASE_URL") or os.getenv("LEADENGINE_DATABASE_URL", "")).replace("-pooler", "")
if not URL:
    sys.exit("set LEADENGINE_TEST_DATABASE_URL (a throwaway Neon branch)")
os.environ.pop("LEADENGINE_DATABASE_URL", None)   # keep config.DATABASE_URL empty: only db.connect is redirected

import psycopg  # noqa: E402

from leadengine import config, db, pg  # noqa: E402

_made: set[str] = set()
PREFIX = f"t{os.getpid()}_"      # per process, so several runners can share one database


def _schema_for(path) -> str:
    return PREFIX + hashlib.md5(str(path).encode()).hexdigest()[:14]


def _connect():
    schema = _schema_for(config.DB_PATH)
    if schema not in _made:
        pg.close_pool()                   # tests run one at a time: drop the previous schema's connections
        with psycopg.connect(URL, autocommit=True) as c:
            c.execute(f"CREATE SCHEMA IF NOT EXISTS {schema}")
        _made.add(schema)
    return pg.connect(URL, schema)


def _cleanup() -> None:
    pg.close_pool()
    with psycopg.connect(URL, autocommit=True) as c:
        for (s,) in c.execute("SELECT nspname FROM pg_namespace WHERE nspname LIKE %s", (PREFIX + "%",)).fetchall():
            c.execute(f"DROP SCHEMA IF EXISTS {s} CASCADE")


db.connect = _connect


if __name__ == "__main__":
    args = sys.argv[1:]
    try:
        unittest.main(module=None, argv=["pg_runner", *(args or ["discover", "-s", "tests", "-t", "."])])
    finally:
        _cleanup()
