"""Postgres backend (Neon) behind the same `db.connect()` API the rest of the engine already uses.

The codebase talks SQLite-flavoured SQL (`?` placeholders, INSERT OR IGNORE/REPLACE, cursor.lastrowid,
PRAGMA table_info, BEGIN IMMEDIATE). Rather than rewrite ~300 statements, this module wraps a psycopg
connection in an object with the sqlite3 surface the code uses and translates each statement on the way
through. SQLite stays the default (tests, the dummy dataset, the offline demo); Postgres is used only when
LEADENGINE_DATABASE_URL is set and the database path was not overridden (see db.using_postgres).

Semantics kept on purpose:
  * BEGIN IMMEDIATE (single writer) -> BEGIN + a transaction-level advisory lock, so every "claim" or
    revision check still serializes exactly like SQLite's write lock did.
  * `with connect() as c:` commits (or rolls back) AND returns the connection to the pool.
  * Rows answer to row[0], row["name"], dict(row) and row.keys() like sqlite3.Row.
  * Python bools are stored as 0/1 and SUM() results come back as int/float, as SQLite did.
Nothing here logs or prints a connection string.
"""
from __future__ import annotations

import re
import threading
from decimal import Decimal

import psycopg
from psycopg.adapt import Loader
from psycopg_pool import ConnectionPool

_ADVISORY_KEY = 7265001            # one global writer lock, shared by every BEGIN IMMEDIATE transaction
Error = psycopg.Error              # what callers catch instead of sqlite3.Error


# --- rows ------------------------------------------------------------------------------------------------
class Row(tuple):
    """A tuple that also answers to column names (the part of sqlite3.Row the engine uses)."""

    def __new__(cls, names, index, values):
        obj = super().__new__(cls, values)
        obj._names = names
        obj._index = index
        return obj

    def keys(self):
        return list(self._names)

    def __getitem__(self, key):
        if isinstance(key, str):
            try:
                return tuple.__getitem__(self, self._index[key])
            except KeyError:
                raise IndexError(f"No item with that key: {key}") from None
        return tuple.__getitem__(self, key)


def _row_factory(cursor):
    names = [c.name for c in (cursor.description or [])]
    index = {n: i for i, n in enumerate(names)}
    return lambda values: Row(names, index, values)


class _NumLoader(Loader):
    """numeric (SUM/AVG of integers) -> int when whole, else float; SQLite never returned Decimal."""

    def load(self, data):
        d = Decimal(bytes(data).decode())
        return int(d) if d == d.to_integral_value() else float(d)


def _configure(conn) -> None:
    conn.adapters.register_loader("numeric", _NumLoader)


# --- pool ------------------------------------------------------------------------------------------------
_pools: dict[tuple[str, str | None], ConnectionPool] = {}
_pool_lock = threading.Lock()


def _get_pool(url: str, schema: str | None = None) -> ConnectionPool:
    """One pool per (url, schema). `schema` exists for the test runner (one schema per throwaway database);
    production uses the default search path."""
    key = (url, schema)
    with _pool_lock:
        pool = _pools.get(key)
        if pool is None:
            kwargs = {"cursor_factory": psycopg.ClientCursor, "row_factory": _row_factory,
                      "prepare_threshold": None, "autocommit": False}
            if schema:
                kwargs["options"] = f"-c search_path={schema}"
            pool = ConnectionPool(url, min_size=1, max_size=8, open=False, timeout=30, max_idle=120,
                                  kwargs=kwargs, configure=_configure, check=ConnectionPool.check_connection)
            pool.open(wait=False)
            _pools[key] = pool
        return pool


def close_pool() -> None:
    with _pool_lock:
        for pool in _pools.values():
            pool.close()
        _pools.clear()


# --- SQL translation -------------------------------------------------------------------------------------
def _scan(sql: str, has_params: bool) -> str:
    """Drop `--` comments, turn `?` into `%s`, and double a literal `%` when parameters are bound."""
    out: list[str] = []
    i, n = 0, len(sql)
    while i < n:
        ch = sql[i]
        if ch == "'":
            j = i + 1
            while j < n:
                if sql[j] == "'":
                    if j + 1 < n and sql[j + 1] == "'":
                        j += 2
                        continue
                    break
                j += 1
            lit = sql[i:j + 1]
            out.append(lit.replace("%", "%%") if has_params else lit)
            i = j + 1
        elif ch == "-" and sql.startswith("--", i):
            j = sql.find("\n", i)
            i = n if j < 0 else j
        elif ch == "?":
            out.append("%s")
            i += 1
        elif ch == "%" and has_params:
            out.append("%%")
            i += 1
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def split_statements(script: str) -> list[str]:
    stmts, cur, i, n = [], [], 0, len(script)
    while i < n:
        ch = script[i]
        if ch == "'":
            j = i + 1
            while j < n:
                if script[j] == "'":
                    if j + 1 < n and script[j + 1] == "'":
                        j += 2
                        continue
                    break
                j += 1
            cur.append(script[i:j + 1])
            i = j + 1
        elif ch == "-" and script.startswith("--", i):
            j = script.find("\n", i)
            i = n if j < 0 else j
        elif ch == ";":
            s = "".join(cur).strip()
            if s:
                stmts.append(s)
            cur = []
            i += 1
        else:
            cur.append(ch)
            i += 1
    s = "".join(cur).strip()
    if s:
        stmts.append(s)
    return stmts


_RE_AUTOINC = re.compile(r"\bINTEGER\s+PRIMARY\s+KEY\s+AUTOINCREMENT\b", re.I)
_RE_INTEGER = re.compile(r"\bINTEGER\b", re.I)
_RE_REAL = re.compile(r"\bREAL\b", re.I)
_RE_INSERT = re.compile(r"^\s*INSERT\s+(OR\s+(IGNORE|REPLACE)\s+)?INTO\s+(\w+)\s*(\(([^)]*)\))?", re.I)
_RE_PRAGMA = re.compile(r"^\s*PRAGMA\s+table_info\(\s*(\w+)\s*\)\s*;?\s*$", re.I)
_RE_IS_NOT_PARAM = re.compile(r"\bIS\s+NOT\s+%s", re.I)
_RE_IS_PARAM = re.compile(r"\bIS\s+%s", re.I)      # SQLite's null-safe `x IS ?`
# json_extract(col, '$.key') -> (col::json->>'key'): always text; compared to a bound value it is cast to text
_RE_JSON_EQ = re.compile(r"json_extract\(\s*([\w.]+)\s*,\s*'\$\.(\w+)'\s*\)\s*=\s*%s", re.I)
_RE_JSON = re.compile(r"json_extract\(\s*([\w.]+)\s*,\s*'\$\.(\w+)'\s*\)", re.I)
_RE_BEGIN = re.compile(r"^\s*BEGIN(\s+(IMMEDIATE|EXCLUSIVE|DEFERRED))?\s*;?\s*$", re.I)


def _ddl(sql: str) -> str:
    sql = _RE_AUTOINC.sub("BIGSERIAL PRIMARY KEY", sql)
    sql = _RE_INTEGER.sub("BIGINT", sql)
    return _RE_REAL.sub("DOUBLE PRECISION", sql)


class _Meta:
    """Cached catalogue lookups: which tables have an `id`, and each table's unique keys."""

    def __init__(self):
        self._lock = threading.Lock()
        self.has_id: dict[str, bool] = {}
        self.unique: dict[str, list[list[str]]] = {}

    def table_has_id(self, cur, table: str) -> bool:
        with self._lock:
            if table in self.has_id:
                return self.has_id[table]
        cur.execute("SELECT 1 FROM information_schema.columns WHERE table_schema=current_schema() "
                    "AND table_name=%s AND column_name='id'", (table.lower(),))
        found = cur.fetchone() is not None
        with self._lock:
            self.has_id[table] = found
        return found

    def unique_keys(self, cur, table: str) -> list[list[str]]:
        with self._lock:
            if table in self.unique:
                return self.unique[table]
        cur.execute(
            "SELECT i.indisprimary, array_agg(a.attname ORDER BY k.ord) FROM pg_index i "
            "JOIN pg_class t ON t.oid=i.indrelid JOIN pg_namespace ns ON ns.oid=t.relnamespace "
            "JOIN LATERAL unnest(i.indkey) WITH ORDINALITY AS k(attnum, ord) ON true "
            "JOIN pg_attribute a ON a.attrelid=t.oid AND a.attnum=k.attnum "
            "WHERE t.relname=%s AND ns.nspname=current_schema() AND i.indisunique AND i.indpred IS NULL "
            "GROUP BY i.indexrelid, i.indisprimary ORDER BY i.indisprimary DESC", (table.lower(),))
        keys = [list(r[1]) for r in cur.fetchall()]
        with self._lock:
            self.unique[table] = keys
        return keys

    def forget(self) -> None:
        with self._lock:
            self.has_id.clear()
            self.unique.clear()


_meta = _Meta()


def _clean_param(v):
    if isinstance(v, bool):
        return int(v)
    if isinstance(v, str) and "\x00" in v:
        return v.replace("\x00", "")
    return v


def _params(params):
    if params is None:
        return None
    if isinstance(params, dict):
        return {k: _clean_param(v) for k, v in params.items()}
    return tuple(_clean_param(v) for v in params)


# --- cursor / connection wrappers ------------------------------------------------------------------------
class Cursor:
    """The slice of sqlite3.Cursor the engine uses: fetch*, iteration, lastrowid, rowcount."""

    def __init__(self, cur, lastrowid=None):
        self._cur = cur
        self.lastrowid = lastrowid

    @property
    def rowcount(self) -> int:
        return self._cur.rowcount

    @property
    def description(self):
        return self._cur.description

    def fetchone(self):
        return self._cur.fetchone() if self._cur.description else None

    def fetchall(self):
        return self._cur.fetchall() if self._cur.description else []

    def fetchmany(self, size=1):
        return self._cur.fetchmany(size) if self._cur.description else []

    def __iter__(self):
        return iter(self.fetchall())

    def close(self) -> None:
        self._cur.close()


class Connection:
    """sqlite3.Connection look-alike over a pooled psycopg connection."""

    row_factory = None             # accepted for compatibility; rows are always Row objects

    def __init__(self, pool: ConnectionPool):
        self._pool = pool
        self._conn = pool.getconn()
        self._closed = False

    # -- transaction mode: isolation_level=None means "I manage BEGIN/COMMIT myself" (autocommit) ----------
    @property
    def isolation_level(self):
        return None if self._conn.autocommit else ""

    @isolation_level.setter
    def isolation_level(self, value) -> None:
        self._conn.autocommit = value is None

    # -- execution ------------------------------------------------------------------------------------------
    def _translate(self, sql: str, has_params: bool, want_id: bool) -> tuple[str, bool]:
        """Returns (postgres sql, returns_id)."""
        m = _RE_PRAGMA.match(sql)
        if m:
            tbl = m.group(1).lower()
            return ("SELECT ordinal_position-1 AS cid, column_name AS name, data_type AS type, "
                    "CASE WHEN is_nullable='NO' THEN 1 ELSE 0 END AS notnull, column_default AS dflt_value, 0 AS pk "
                    "FROM information_schema.columns WHERE table_schema=current_schema() "
                    f"AND table_name='{tbl}' ORDER BY ordinal_position"), False
        head = sql.lstrip()[:12].upper()
        if head.startswith(("CREATE", "ALTER")):
            return _ddl(_scan(sql, has_params)), False
        text = _scan(sql, has_params).strip().rstrip(";")
        text = _RE_JSON_EQ.sub(r"(\1::json->>'\2') = %s::text", text)
        text = _RE_JSON.sub(r"(\1::json->>'\2')", text)
        text = _RE_IS_NOT_PARAM.sub("IS DISTINCT FROM %s", text)
        text = _RE_IS_PARAM.sub("IS NOT DISTINCT FROM %s", text)
        ins = _RE_INSERT.match(text)
        if not ins:
            return text, False
        mode, table, cols = (ins.group(2) or "").upper(), ins.group(3), ins.group(5)
        if mode:
            text = re.sub(r"^\s*INSERT\s+OR\s+\w+\s+INTO", "INSERT INTO", text, count=1, flags=re.I)
        tail = ""
        if mode == "IGNORE":
            tail = " ON CONFLICT DO NOTHING"
        elif mode == "REPLACE":
            names = [c.strip() for c in (cols or "").split(",") if c.strip()]
            with self._conn.cursor(row_factory=psycopg.rows.tuple_row) as mc:
                keys = _meta.unique_keys(mc, table)
            target = next((k for k in keys if set(k) <= set(names)), None)
            if target is None:
                raise psycopg.ProgrammingError(f"INSERT OR REPLACE into {table}: no unique key among {names}")
            sets = ", ".join(f"{c}=EXCLUDED.{c}" for c in names if c not in target)
            tail = f" ON CONFLICT ({', '.join(target)}) DO " + (f"UPDATE SET {sets}" if sets else "NOTHING")
        returns_id = False
        if want_id and " RETURNING " not in text.upper():
            with self._conn.cursor(row_factory=psycopg.rows.tuple_row) as mc:
                returns_id = _meta.table_has_id(mc, table)
            if returns_id:
                tail += " RETURNING id"
        return text + tail, returns_id

    def execute(self, sql: str, params=None) -> Cursor:
        params = _params(params)
        if _RE_BEGIN.match(sql):
            return self._begin(sql)
        pg_sql, returns_id = self._translate(sql, bool(params), want_id=True)
        cur = self._conn.cursor()
        cur.execute(pg_sql, params if params else None)
        lastrowid = None
        if returns_id:
            row = cur.fetchone()
            lastrowid = row[0] if row else None
        return Cursor(cur, lastrowid)

    def _begin(self, sql: str) -> Cursor:
        """BEGIN IMMEDIATE = take the global writer lock for this transaction (released on COMMIT/ROLLBACK)."""
        cur = self._conn.cursor()
        if self._conn.autocommit:
            cur.execute("BEGIN")                      # manual-transaction mode: really open it
        if "IMMEDIATE" in sql.upper() or "EXCLUSIVE" in sql.upper():
            cur.execute(f"SELECT pg_advisory_xact_lock({_ADVISORY_KEY})")
        return Cursor(cur)

    def executemany(self, sql: str, seq) -> Cursor:
        pg_sql, _ = self._translate(sql, True, want_id=False)
        cur = self._conn.cursor()
        cur.executemany(pg_sql, [_params(p) for p in seq])
        return Cursor(cur)

    def executescript(self, script: str) -> None:
        """Run a whole script in ONE round trip (simple-query protocol allows several statements)."""
        stmts = [self._translate(stmt, False, want_id=False)[0] for stmt in split_statements(script)]
        if stmts:
            with self._conn.cursor() as cur:
                cur.execute(";\n".join(stmts))
        _meta.forget()

    # -- lifecycle ------------------------------------------------------------------------------------------
    def commit(self) -> None:
        if not self._conn.autocommit:
            self._conn.commit()

    def rollback(self) -> None:
        if not self._conn.autocommit:
            self._conn.rollback()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        conn = self._conn
        try:
            if conn.autocommit:
                if conn.info.transaction_status != psycopg.pq.TransactionStatus.IDLE:
                    conn.execute("ROLLBACK")
                conn.autocommit = False
            elif conn.info.transaction_status != psycopg.pq.TransactionStatus.IDLE:
                conn.rollback()
        except psycopg.Error:
            pass
        self._pool.putconn(conn)

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        try:
            if not self._conn.autocommit:
                if exc_type is None:
                    self._conn.commit()
                else:
                    self._conn.rollback()
        finally:
            self.close()
        return False


def connect(url: str, schema: str | None = None) -> Connection:
    return Connection(_get_pool(url, schema))
