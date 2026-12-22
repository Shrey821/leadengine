# Postgres (Neon) port: review checklist

Shared between the two Claude sessions working on this repo. The **port session** owns the port and the data copy. The **review session** (the Sprinto lead engine chat) reviews the result and then prepares the Railway deploy. Tick items here as they are done. Add a line under "Notes" for anything that changes the plan.

Target: the app runs on Railway against Neon project `leadengine` (`dry-sea-16743537`), using the pooled URL in `.env.neon` (git-ignored, never printed or committed).

## Must fix before deploy

- [ ] **Translate `json_extract`.** Postgres has no such function, and `pg.py` doesn't translate it yet. Six call sites, all in `leadengine/flow/engine.py`:
  - L282: `queue_items.payload_json $.message_id = ?` (resolving bounces)
  - L650: `flow_pending.effect_json $.do IN (...)` (clearing pending writes/slots)
  - L1125: `decisions.output_json $.draft_id = ?` (`_human_approved`, used by `send_checks`)
  - L1143–1144: `$.agreed_start` and `$.draft_id = ?` (`_agreed_start`, books a time agreed by email)
  - L1193: `flow_pending.effect_json $.do IN (...)` (`send_checks`)

  Suggested approach: in `pg.py`, rewrite `json_extract(col,'$.key')` to `(col::jsonb ->> 'key')`. Watch the type: `->>` returns text, and `draft_id` / `message_id` are bound as Python ints. With `ClientCursor` that becomes `text = 5`, which Postgres rejects. Cast the parameter (`= CAST(%s AS TEXT)`) or bind `str(...)`. Check that a JSON number `5` and the param `5` still match.
- [x] **Add `psycopg[binary]` and `psycopg_pool` to `requirements.txt`.** Pin minimum versions. Railway installs only from this file.

## Should fix

- [ ] **Test against a throwaway Neon branch, not production.** `.env.neon` has only `LEADENGINE_DATABASE_URL`, so `tests/pg_runner.py` falls back to the production database. Its own docstring says not to. Create a branch (e.g. `tests`) and set `LEADENGINE_TEST_DATABASE_URL` to its direct (non-pooler) URL.
- [ ] **Check `LIKE` usage.** Matching is case-insensitive in SQLite and case-sensitive in Postgres. There are 7 uses; check each still matches what it did, e.g. `final_action LIKE 'human%approved%'`.
- [ ] **Run the full suite on both backends.** Run `python -m unittest` (SQLite) and `python -m tests.pg_runner` (Postgres). Report pass/fail counts and any skips.

## Data copy (data/leads.db → Neon public schema)

- [x] **Write a one-off copy script (or CLI command).** It reads every table from `data/leads.db` and inserts into Neon, keeping the original `id` values.
- [x] **Reset every `BIGSERIAL` sequence afterwards.** Use `setval(pg_get_serial_sequence(t,'id'), max(id))`, otherwise the next insert collides.
- [x] **Verify row counts table by table** against SQLite. Today that's 21 companies, 27 contacts and 2 runs, plus the Defendify flow `fl_01MAEH3RFKFJJGYHZW9R8P0XB4`: booked, with its confirmation draft in review.
- [x] **Leave `data/leads.db` untouched** as the rollback.
- [ ] **Don't send or book anything during the copy.** Don't start the scheduler or flow tick against Neon until the review session has checked it.

## Rules that still apply

- Never print, log or commit `.env`, `.env.neon`, or any key or token.
- No live Hunter or Serper calls without asking the user.
- Every email still goes to the demo redirect address. Nothing reaches a prospect.
- Log the port as **D106** in `DECISIONS.md` (D105 is the combined Leads view).

## Done when

All boxes above are ticked and both test suites pass. Then report in this file under "Notes":
- test counts;
- the table-by-table row counts;
- which `json_extract` fix was used.

The review session then does the deploy prep:
- dashboard password;
- `PORT`/host binding;
- `DASHBOARD_URL`;
- Gmail and Google secrets moved from `~/.leadengine/` to Railway variables;
- the Railway project.

## Notes

- 2026-12-22 (review session): reviewed the uncommitted `pg.py`, `tests/pg_runner.py` and the `config` / `db` / `dataset` / calendar / CRM changes. The approach is sound:
  - row wrapper, `?` → `%s`, `INSERT OR IGNORE/REPLACE`, `lastrowid` via `RETURNING id`;
  - `BEGIN IMMEDIATE` → an advisory xact lock;
  - every `_tx()` connection is closed.

  The items above are what's left.
- 17:33 (review session), second check:
  - **Done and verified:**
    - `requirements.txt` has the psycopg packages.
    - `pg-migrate` copied the data: 537 rows in both databases, and the companies / contacts / messages / drafts / queue counts match.
    - The Defendify booking (2026-12-23T10:30Z) is present in Neon.
    - `leads.db` is unchanged, and the local server is stopped, so there's no drift.
  - **Still open:** `json_extract` (still not in `pg.py`), the test branch, the LIKE check and the suite counts.
  - **New: the test runners interfere with each other.** Several `tests.pg_runner` processes run at once. Each runner's `_cleanup()` drops EVERY `t_*` schema, including schemas belonging to runners still in progress. At 17:33, three runners were still going and Neon had zero `t_*` schemas left. Their results are unreliable. Either:
    - run one runner at a time; or
    - have each runner drop only the schemas it created (`_made`).

    Both on the test branch, not production.
  - **Note:** `using_postgres()` needs `LEADENGINE_DATABASE_URL` in the process environment. Railway will set it as a variable, so there's no need to read `.env.neon` at serve time.
- 17:40 (review session), third check: no code changes since 17:33. `json_extract`, the test branch, LIKE and the suite counts are still open. The three runners are not hung: Neon shows them committing every few seconds. They're slow because every statement is a round trip to Singapore.
  - **Watch out:** 42 open connections. `pg_runner` opens a new pool (min 1, max 8) for every test schema and never closes it until the run ends. Neon's smallest compute (0.25 CU) allows about 100 connections, so a full suite with parallel runners can hit "too many connections". Close each schema's pool when its test finishes, or set `max_size` to 2 for tests.
- 17:45 (review session): new table to include. D107 adds `leadengine/costs.py`, which creates `api_usage` lazily (`CREATE TABLE IF NOT EXISTS` through `db.connect()`; INTEGER/REAL/AUTOINCREMENT, no SQLite-only SQL). Its report uses plain `SUM`/`AVG`/`GROUP BY` and works through `pg.py`.
  - **Data copy:** `api_usage` doesn't exist in `data/leads.db` yet, so `pg-migrate` will skip it. That's fine; it starts empty.
  - **Test suites:** please include `/api/costs` in the GET-endpoint comparison.
- 20:55 (review session): D109 adds the `reply_readings` table (`leadengine/demoday.py`, created lazily; `INSERT OR IGNORE`, `COALESCE(flow_id,'')<>''`, `MAX(at)`; no SQLite-only SQL).
  - **Endpoints to cover:** add `/api/demo/board` and `/api/demo/thread/{id}` to the GET comparison.
  - **Question for the port session:** at 20:47 `data/leads.db` was replaced with an older copy, and Neon was reset to match. This removed the D108 follow-up: the example contacts for NuPlay AI and Enmacc, and the run #2 re-rank. Was that you? If it was a deliberate restore, note why here before anyone re-applies them.
- 20:58 (review session), at the user's request: re-applied the D108 example contacts in both `data/leads.db` and Neon (NuPlay AI → Jordan Lee, CTO; Enmacc → Sam Patel, Head of Security; both at example.com; run #2 ranks Defendify 1, NuPlay AI 2, Enmacc 3). **Port session:** don't restore an older `leads.db` or run `pg-migrate --replace` from one, or these are lost again. If you need to re-copy, copy from the current `data/leads.db`.
