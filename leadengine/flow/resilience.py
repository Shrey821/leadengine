"""Resilience layer: failures (OAuth broken, Wi-Fi down, provider outage) must not raise token costs
or cause retry storms. Every external call in phases 4-5 goes through here.

* Circuit breakers per service, persisted in `service_health`, so they survive restarts.
* One shared offline state: a network error (DNS, connect, timeout) opens the `network` row, which
  blocks EVERY network service at once. After the cooldown exactly one caller gets a half-open probe;
  a failed probe doubles the cooldown (BREAKER_BASE_COOLDOWN_S ... BREAKER_MAX_COOLDOWN_S).
* Auth errors (401/403, invalid_grant, missing token) set `needs_reauth`: zero calls until
  `reset_auth(service)`, or until the Gmail token file changes (the user re-ran gmail-auth).
* 429 is honoured through Retry-After. 5xx counts toward BREAKER_FAILS_TO_OPEN. Other 4xx is our
  bug, not an outage: no breaker change, the error goes back to the caller.
* `llm_json`: cache first, then hourly/daily/per-flow budgets, then the breaker, then ONE call with
  `ai.ask_json(..., retries=0)` (ai's own retries sleep 8-20 s each), and at most ONE schema-repair call.
Nothing here logs or stores a key or token."""
from __future__ import annotations

import email.utils
import hashlib
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx

from .. import ai, db
from .. import config as core_config
from . import config

SERVICES = ("llm", "gmail_send", "gmail_read", "calendar", "hunter", "crm")
NETWORK = "network"                       # the shared offline state row
NETWORK_SERVICES = set(SERVICES)          # all of them need the internet
GOOGLE_SERVICES = ("gmail_send", "gmail_read", "calendar")   # share one OAuth token
PROBE_LEASE_S = 120                       # a half-open probe that never reports back frees up after this
MAX_RETRY_AFTER_S = 24 * 3600             # cap on a provider's Retry-After
REAUTH_HINT = {"gmail_send": "run `python -m leadengine gmail-auth`",
               "gmail_read": "run `python -m leadengine gmail-auth`",
               "calendar": "run `python -m leadengine gmail-auth`",
               "llm": "check LLM_API_KEY in .env", "hunter": "check HUNTER_API_KEY in .env",
               "crm": "check the CRM connector credentials"}

_OK, _OPEN, _HALF, _REAUTH = "ok", "open", "half_open", "needs_reauth"


class ServiceUnavailable(Exception):
    """The service can't be used right now. Callers defer the step (state unchanged, next_at = retry_at);
    it is not a failed attempt and nothing else should call out this tick."""

    def __init__(self, service: str, status: str, retry_at: str | None = None, reason: str = ""):
        self.service, self.status, self.retry_at, self.reason = service, status, retry_at, reason
        super().__init__(f"{service} unavailable ({status})" + (f" until {retry_at}" if retry_at else "")
                         + (f": {reason}" if reason else ""))


class ProviderHTTPError(Exception):
    """Raise this (or use `raise_for_status`) from code run by `call` so the status is classified."""

    def __init__(self, status_code: int, message: str = "", retry_after: str | None = None):
        self.status_code, self.retry_after = int(status_code), retry_after
        super().__init__(f"HTTP {status_code}" + (f": {redact(message)}" if message else ""))


def raise_for_status(resp: httpx.Response) -> httpx.Response:
    if resp.status_code >= 400:
        body = ""
        try:
            data = resp.json()
            err = data.get("error") if isinstance(data, dict) else None
            body = (err.get("message") or err.get("status") or "") if isinstance(err, dict) else str(err or "")
        except ValueError:
            pass
        raise ProviderHTTPError(resp.status_code, body, resp.headers.get("Retry-After"))
    return resp


# --- time --------------------------------------------------------------------------------------

def _now() -> datetime:
    try:
        from . import clock
        return clock.now()
    except (ImportError, AttributeError):
        return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse(s: str | None) -> datetime | None:
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


# --- secrets hygiene -----------------------------------------------------------------------------

_TOKENISH = re.compile(r"(ya29\.[\w\-.]+|1//[\w\-.]+|sk-[\w\-]{8,}|Bearer\s+\S+|[A-Za-z0-9_\-./+=]{32,})")


def redact(text) -> str:
    return _TOKENISH.sub("[redacted]", str(text or ""))[:300]


# --- error classification ----------------------------------------------------------------------

_NET_TXT = re.compile(r"getaddrinfo|name or service not known|nodename nor servname|temporary failure in name"
                      r"|connection (?:refused|reset|aborted|error)|connecterror|connecttimeout|all connection attempts"
                      r"|network (?:error|is unreachable)|unreachable|timed out|timeout|winerror 100\d\d|errno 1100\d"
                      r"|no route to host|remoteprotocolerror|server disconnected|ssl", re.I)
_AUTH_TXT = re.compile(r"invalid_grant|unauthori[sz]ed|invalid api key|invalid_api_key|incorrect api key|"
                       r"authorization expired|revoked|not authorized|token (?:file )?(?:is )?(?:unreadable|missing|expired)"
                       r"|client secret missing|gmail-auth|forbidden", re.I)
_HTTP_TXT = re.compile(r"HTTP (\d{3})")
_BAD_JSON_TXT = re.compile(r"expecting value|extra data|unterminated string|jsondecodeerror|expecting ',' |"
                           r"expecting property name|invalid control character|not valid json", re.I)
TOKEN_WIDE = re.compile(r"invalid_grant|revoked|expired|token|not authorized|gmail-auth|client secret", re.I)


def _status_kind(code: int) -> str | None:
    if code in (401, 403):
        return "auth"
    if code == 429:
        return "quota"
    if code == 408:
        return "network"
    if code >= 500:
        return "server"
    if code >= 400:
        return "client"
    return None


def classify_error(exc_or_status) -> str:
    """network | auth | quota | server | client (also accepts an int status, a Response, or an error text)."""
    e = exc_or_status
    if isinstance(e, bool):
        return "client"
    if isinstance(e, int):
        return _status_kind(e) or "client"
    if isinstance(e, httpx.Response):
        return _status_kind(e.status_code) or "client"
    if isinstance(e, ProviderHTTPError):
        return _status_kind(e.status_code) or "client"
    if isinstance(e, httpx.HTTPStatusError):
        return _status_kind(e.response.status_code) or "client"
    if isinstance(e, (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError, httpx.ProxyError,
                      ConnectionError, TimeoutError)):
        return "network"
    code = getattr(e, "status_code", None) or getattr(getattr(e, "response", None), "status_code", None)
    if isinstance(code, int) and _status_kind(code):
        return _status_kind(code)
    if isinstance(e, FileNotFoundError):
        return "auth"          # missing OAuth secret / token file: a person has to act, never retry
    text = str(e)
    m = _HTTP_TXT.search(text)
    if m:
        return _status_kind(int(m.group(1))) or "client"
    if _AUTH_TXT.search(text):
        return "auth"
    if isinstance(e, str) and _BAD_JSON_TXT.search(text):
        return "client"
    if _NET_TXT.search(text):
        return "network"
    if isinstance(e, (ValueError, KeyError, TypeError, AttributeError, IndexError)):
        return "client"        # our bug, not an outage
    return "server"


def _retry_after_s(e) -> int | None:
    raw = getattr(e, "retry_after", None)
    resp = e if isinstance(e, httpx.Response) else getattr(e, "response", None)
    if raw is None and isinstance(resp, httpx.Response):
        raw = resp.headers.get("Retry-After")
    if raw is None:
        return None
    raw = str(raw).strip()
    if raw.isdigit():
        return min(int(raw), MAX_RETRY_AFTER_S)
    try:
        dt = email.utils.parsedate_to_datetime(raw)
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return max(0, min(int((dt - _now()).total_seconds()), MAX_RETRY_AFTER_S))


# --- breaker storage ---------------------------------------------------------------------------

def _ensure(c, service: str) -> None:
    c.execute("INSERT OR IGNORE INTO service_health(service, status, updated_at) VALUES (?, 'ok', ?)",
              (service, _iso(_now())))


def _row(service: str) -> dict:
    with db.connect() as c:
        _ensure(c, service)
        return dict(c.execute("SELECT * FROM service_health WHERE service=?", (service,)).fetchone())


def _write(service: str, **cols) -> None:
    cols["updated_at"] = _iso(_now())
    sets = ", ".join(f"{k}=?" for k in cols)
    with db.connect() as c:
        _ensure(c, service)
        c.execute(f"UPDATE service_health SET {sets} WHERE service=?", (*cols.values(), service))


def _token_mtime() -> float:
    try:
        from ..outreach import settings
        return Path(settings.GMAIL_TOKEN_FILE).stat().st_mtime
    except (OSError, ImportError, AttributeError):
        return 0.0


_MTIME_RE = re.compile(r"\[token_mtime=([\d.]+)\]")


def _token_changed(service: str, row: dict) -> bool:
    if service not in GOOGLE_SERVICES:
        return False
    m = _MTIME_RE.search(row.get("last_error") or "")
    if not m:
        return False
    return abs(_token_mtime() - float(m.group(1))) > 1e-6


def _blocked(service: str, row: dict, now: datetime) -> tuple[bool, str, str | None]:
    """(blocked, reason, retry_at) without claiming anything. An expired open row is not blocked: a probe is due."""
    st = row["status"]
    if st == _REAUTH:
        return True, f"needs re-authorization: {REAUTH_HINT.get(service, 'fix credentials')}", None
    if st in (_OPEN, _HALF):
        until = _parse(row.get("open_until"))
        if until and until > now:
            what = "offline" if row["service"] == NETWORK else ("probe in progress" if st == _HALF else "paused")
            return True, f"{what} until {row['open_until']}", row["open_until"]
    return False, "", None


def available(service: str) -> tuple[bool, str]:
    """Cheap check, claims nothing. (False, reason) while the service or the network is paused or needs re-auth."""
    now = _now()
    row = _row(service)
    if row["status"] == _REAUTH and _token_changed(service, row):
        reset_auth(service)
        row = _row(service)
    for r in (row, _row(NETWORK) if service in NETWORK_SERVICES else None):
        if r is None:
            continue
        blocked, why, _ = _blocked(service, r, now)
        if blocked:
            return False, why
    if row["status"] in (_OPEN, _HALF) or (service in NETWORK_SERVICES and _row(NETWORK)["status"] != _OK):
        return True, "probe due"
    return True, ""


def _claim(service: str, now: datetime) -> bool:
    with db.connect() as c:
        _ensure(c, service)
        cur = c.execute("UPDATE service_health SET status=?, open_until=?, updated_at=? WHERE service=? "
                        "AND status IN (?, ?) AND (open_until IS NULL OR open_until<=?)",
                        (_HALF, _iso(now + timedelta(seconds=PROBE_LEASE_S)), _iso(now), service,
                         _OPEN, _HALF, _iso(now)))
        return cur.rowcount == 1


def probe_due(service: str) -> bool:
    """Half-open: True for exactly ONE caller once the cooldown has passed (that caller makes the probe call)."""
    now = _now()
    keys = [service] + ([NETWORK] if service in NETWORK_SERVICES and service != NETWORK else [])
    rows = {k: _row(k) for k in keys}
    if any(_blocked(service, rows[k], now)[0] for k in keys):
        return False
    due = [k for k in keys if rows[k]["status"] in (_OPEN, _HALF)]
    return bool(due) and all(_claim(k, now) for k in due)


def _gate(service: str) -> None:
    """Raise ServiceUnavailable when blocked; otherwise let the call through (claiming the probe if one is due)."""
    now = _now()
    row = _row(service)
    if row["status"] == _REAUTH and _token_changed(service, row):
        reset_auth(service)
        row = _row(service)
    keys = [service] + ([NETWORK] if service in NETWORK_SERVICES else [])
    rows = {service: row, **({NETWORK: _row(NETWORK)} if service in NETWORK_SERVICES else {})}
    for k in keys:
        blocked, why, retry_at = _blocked(service, rows[k], now)
        if blocked:
            status = rows[k]["status"] if k == service else "offline"
            raise ServiceUnavailable(service, status, retry_at, why)
    for k in keys:
        if rows[k]["status"] in (_OPEN, _HALF) and not _claim(k, now):
            fresh = _row(k)
            raise ServiceUnavailable(service, "offline" if k == NETWORK else fresh["status"],
                                     fresh.get("open_until"), "another caller is probing")


def _next_cooldown(row: dict) -> int:
    base, cap = config.BREAKER_BASE_COOLDOWN_S, config.BREAKER_MAX_COOLDOWN_S
    prev = int(row.get("cooldown_s") or 0)
    if row["status"] == _HALF and prev > 0:          # a failed probe: double
        return min(prev * 2, cap)
    if row["status"] == _OPEN and prev > 0:          # already open (a concurrent caller): keep
        return prev
    return min(base, cap)


def _record_ok(service: str) -> None:
    now = _iso(_now())
    for k in (service, NETWORK) if service in NETWORK_SERVICES else (service,):
        r = _row(k)
        if r["status"] != _OK or r["consecutive_failures"] or r["cooldown_s"] or k == service:
            _write(k, status=_OK, consecutive_failures=0, open_until=None, cooldown_s=0, last_ok_at=now)


def _network_up() -> None:
    if _row(NETWORK)["status"] != _OK:
        _write(NETWORK, status=_OK, consecutive_failures=0, open_until=None, cooldown_s=0, last_ok_at=_iso(_now()))


def _reachable(service: str) -> None:
    """The service answered (even with an error): the network is up; a probing service is reachable again."""
    if service in NETWORK_SERVICES:
        _network_up()
    if _row(service)["status"] == _HALF:
        _write(service, status=_OK, consecutive_failures=0, open_until=None, cooldown_s=0)


def _record_failure(service: str, kind: str, err, retry_after_s: int | None = None) -> ServiceUnavailable | None:
    """Update the breakers for one failure. Returns the ServiceUnavailable to raise, or None for a client error."""
    now = _now()
    nowi = _iso(now)
    msg = redact(f"{kind}: {err}")
    if kind == "client":
        _reachable(service)
        return None
    if kind == "network":
        r = _row(NETWORK)
        cd = _next_cooldown(r)
        until = _iso(now + timedelta(seconds=cd))
        _write(NETWORK, status=_OPEN, open_until=until, cooldown_s=cd, last_error=msg, last_fail_at=nowi,
               consecutive_failures=int(r["consecutive_failures"] or 0) + 1)
        return ServiceUnavailable(service, "offline", until, "network unreachable")
    if service in NETWORK_SERVICES:
        _network_up()                # the provider answered, so the network is up
    if kind == "auth":
        targets = GOOGLE_SERVICES if service in GOOGLE_SERVICES and TOKEN_WIDE.search(str(err)) else (service,)
        tag = f" [token_mtime={_token_mtime()}]" if service in GOOGLE_SERVICES else ""
        for t in targets:
            _write(t, status=_REAUTH, open_until=None, last_error=msg[:250] + tag, last_fail_at=nowi)
        return ServiceUnavailable(service, _REAUTH, None, REAUTH_HINT.get(service, "fix credentials"))
    r = _row(service)
    fails = int(r["consecutive_failures"] or 0) + 1
    if kind == "quota":
        cd = _next_cooldown(r)
        wait = retry_after_s if retry_after_s is not None else cd
        until = _iso(now + timedelta(seconds=wait))
        _write(service, status=_OPEN, open_until=until, cooldown_s=cd, consecutive_failures=fails,
               last_error=msg, last_fail_at=nowi)
        return ServiceUnavailable(service, "quota", until, "rate limited")
    # server
    if r["status"] == _HALF or fails >= config.BREAKER_FAILS_TO_OPEN:
        cd = _next_cooldown(r)
        until = _iso(now + timedelta(seconds=cd))
        _write(service, status=_OPEN, open_until=until, cooldown_s=cd, consecutive_failures=fails,
               last_error=msg, last_fail_at=nowi)
        return ServiceUnavailable(service, _OPEN, until, "provider error")
    _write(service, consecutive_failures=fails, last_error=msg, last_fail_at=nowi)
    return ServiceUnavailable(service, "error", None, "provider error")


def call(service: str, fn, *args, **kw):
    """Run fn through the breaker. Outage-type failures (network/auth/quota/server) raise ServiceUnavailable;
    a client error (4xx, our bug) re-raises the original exception without touching the breaker.
    If fn returns an httpx.Response with status >= 400 it is classified the same way."""
    _gate(service)
    try:
        result = fn(*args, **kw)
        if isinstance(result, httpx.Response) and result.status_code >= 400:
            raise_for_status(result)
    except ServiceUnavailable:
        raise
    except Exception as e:  # noqa: BLE001 - classified below
        kind = classify_error(e)
        su = _record_failure(service, kind, e, _retry_after_s(e) if kind == "quota" else None)
        if su is None:
            raise
        raise su from None
    _record_ok(service)
    return result


def reset_auth(service: str | None = None) -> None:
    """After the user fixed credentials. Google services share a token, so they are reset together."""
    targets = SERVICES if service is None else (GOOGLE_SERVICES if service in GOOGLE_SERVICES else (service,))
    for t in targets:
        if _row(t)["status"] == _REAUTH or t == service:
            _write(t, status=_OK, consecutive_failures=0, open_until=None, cooldown_s=0, last_error=None)


def reset(service: str | None = None) -> None:
    """Manual 'try again now' from the dashboard (also clears the offline state)."""
    for t in (SERVICES + (NETWORK,)) if service is None else (service, NETWORK):
        _write(t, status=_OK, consecutive_failures=0, open_until=None, cooldown_s=0)


# --- LLM ---------------------------------------------------------------------------------------

def _count(c, since: str, flow_id: str | None = None) -> int:
    q = "SELECT COUNT(*) FROM llm_calls WHERE at>=? AND outcome IN ('ok','failed')"
    args: list = [since]
    if flow_id:
        q += " AND flow_id=?"
        args.append(flow_id)
    return c.execute(q, args).fetchone()[0]


def budget_left(flow_id: str | None = None) -> tuple[bool, str]:
    now = _now()
    h, d = _iso(now - timedelta(hours=1)), _iso(now - timedelta(days=1))
    with db.connect() as c:
        if _count(c, h) >= config.LLM_MAX_CALLS_PER_HOUR:
            return False, f"hourly LLM budget reached ({config.LLM_MAX_CALLS_PER_HOUR})"
        if _count(c, d) >= config.LLM_MAX_CALLS_PER_DAY:
            return False, f"daily LLM budget reached ({config.LLM_MAX_CALLS_PER_DAY})"
        if flow_id and _count(c, d, flow_id) >= config.LLM_MAX_CALLS_PER_FLOW_PER_DAY:
            return False, f"per-flow LLM budget reached ({config.LLM_MAX_CALLS_PER_FLOW_PER_DAY})"
    return True, ""


def _ledger(flow_id, prompt_name, outcome) -> None:
    with db.connect() as c:
        c.execute("INSERT INTO llm_calls(at, flow_id, prompt_name, outcome) VALUES (?,?,?,?)",
                  (_iso(_now()), flow_id, prompt_name, outcome))


def _decision(flow_id, name, version, model, h, output, *, passed, action, cached=False) -> None:
    with db.connect() as c:
        c.execute("INSERT INTO decisions(flow_id, prompt_name, prompt_version, model, input_hash, output_json,"
                  " validators_passed, final_action, cached, created_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                  (flow_id, name, str(version), model, h,
                   json.dumps(output, ensure_ascii=False) if output is not None else None,
                   None if passed is None else int(bool(passed)), action, int(cached), _iso(_now())))


def input_hash(model: str, name: str, version, prompt: str) -> str:
    return hashlib.sha256("\x1f".join([model or "", name, str(version), prompt]).encode("utf-8")).hexdigest()


def _ask(prompt: str, model: str, temperature: float):
    """One model call, no retries. Returns (result | None, failure text | None)."""
    seen: list[str] = []
    try:
        res = ai.ask_json(prompt, log=lambda m: seen.append(str(m)), retries=0, model=model,
                          temperature=temperature)
    except Exception as e:  # noqa: BLE001 - a mocked/changed ai.ask_json that raises
        return None, e
    if res is None:
        text = next((s for s in reversed(seen) if "LLM" in s), seen[-1] if seen else "")
        return None, text.replace("LLM failed:", "").strip() or "no answer"
    return res, None


def _failure_kind(err) -> str:
    if isinstance(err, str) and _BAD_JSON_TXT.search(err):
        return "bad_json"
    if isinstance(err, str) and err == "no answer":
        return "server"
    return classify_error(err)


def llm_json(prompt_name: str, version, prompt: str, *, flow_id: str | None = None, schema_check=None,
             temperature: float = 0.0, model: str | None = None) -> dict | None:
    """Model JSON answer or None ("no model answer": caller uses its rules fallback or holds for a person)."""
    model = model or core_config.LLM_MODEL
    h = input_hash(model, prompt_name, version, prompt)
    cutoff = _iso(_now() - timedelta(days=config.LLM_CACHE_DAYS))
    with db.connect() as c:
        hit = c.execute("SELECT output_json FROM llm_cache WHERE input_hash=? AND created_at>=?", (h, cutoff)).fetchone()
    if hit:
        out = json.loads(hit[0])
        _ledger(flow_id, prompt_name, "cached")
        _decision(flow_id, prompt_name, version, model, h, out, passed=True, action="cached", cached=True)
        return out
    if not ai.enabled():
        return None
    ok, why = budget_left(flow_id)
    if not ok:
        _ledger(flow_id, prompt_name, "budget_blocked")
        _decision(flow_id, prompt_name, version, model, h, {"blocked": why}, passed=None, action="budget_blocked")
        return None
    try:
        _gate("llm")
    except ServiceUnavailable as su:
        _ledger(flow_id, prompt_name, "breaker_blocked")
        _decision(flow_id, prompt_name, version, model, h, {"blocked": su.reason}, passed=None, action="breaker_blocked")
        return None

    res, err = _ask(prompt, model, temperature)
    _ledger(flow_id, prompt_name, "ok" if res is not None else "failed")
    problem = None
    if res is None:
        kind = _failure_kind(err)
        if kind != "bad_json":
            _record_failure("llm", kind, err)
            _decision(flow_id, prompt_name, version, model, h, {"error": redact(err)}, passed=False, action="failed")
            return None
        _reachable("llm")
        problem = "the answer was not valid JSON"
    else:
        _record_ok("llm")
        problem = schema_check(res) if schema_check else None
        if problem is None and not isinstance(res, (dict, list)):
            problem = "the answer must be a JSON object"

    if problem:                                         # exactly ONE repair call, then give up
        ok, why = budget_left(flow_id)
        avail, _ = available("llm")
        if not ok or not avail:
            _decision(flow_id, prompt_name, version, model, h, res, passed=False, action="invalid_no_repair")
            return None
        repair = (f"{prompt}\n\nYour previous answer was rejected: {problem}.\n"
                  f"Previous answer: {json.dumps(res, ensure_ascii=False)[:2000] if res is not None else '(unparseable)'}\n"
                  "Return the corrected JSON only, in the exact schema asked for.")
        res2, err2 = _ask(repair, model, temperature)
        _ledger(flow_id, prompt_name, "ok" if res2 is not None else "failed")
        if res2 is None:
            kind = _failure_kind(err2)
            if kind not in ("bad_json",):
                _record_failure("llm", kind, err2)
            _decision(flow_id, prompt_name, version, model, h, {"error": redact(err2)}, passed=False,
                      action="invalid_after_repair")
            return None
        problem2 = schema_check(res2) if schema_check else None
        if problem2 is None and not isinstance(res2, (dict, list)):
            problem2 = "not a JSON object"
        if problem2:
            _decision(flow_id, prompt_name, version, model, h, res2, passed=False, action="invalid_after_repair")
            return None
        res = res2

    with db.connect() as c:
        c.execute("INSERT OR REPLACE INTO llm_cache(input_hash, prompt_name, prompt_version, model, output_json,"
                  " created_at) VALUES (?,?,?,?,?,?)",
                  (h, prompt_name, str(version), model, json.dumps(res, ensure_ascii=False), _iso(_now())))
    _decision(flow_id, prompt_name, version, model, h, res, passed=True, action="ok")
    return res


# --- dashboard ---------------------------------------------------------------------------------

def health() -> list[dict]:
    now = _now()
    out = []
    net = _row(NETWORK)
    for s in (NETWORK,) + SERVICES:
        r = net if s == NETWORK else _row(s)
        ok, why = (not _blocked(s, r, now)[0], _blocked(s, r, now)[1]) if s == NETWORK else available(s)
        item = {"service": s, "status": r["status"], "available": ok, "reason": why,
                "open_until": r.get("open_until"), "cooldown_s": r.get("cooldown_s") or 0,
                "consecutive_failures": r.get("consecutive_failures") or 0,
                "last_error": r.get("last_error") and _MTIME_RE.sub("", r["last_error"]).strip(),
                "last_ok_at": r.get("last_ok_at"), "last_fail_at": r.get("last_fail_at")}
        if r["status"] == _REAUTH:
            item["hint"] = REAUTH_HINT.get(s, "")
        if s == "llm":
            with db.connect() as c:
                item.update(calls_last_hour=_count(c, _iso(now - timedelta(hours=1))),
                            cap_hour=config.LLM_MAX_CALLS_PER_HOUR,
                            calls_last_day=_count(c, _iso(now - timedelta(days=1))),
                            cap_day=config.LLM_MAX_CALLS_PER_DAY,
                            cached_last_day=c.execute("SELECT COUNT(*) FROM llm_calls WHERE at>=? AND outcome='cached'",
                                                      (_iso(now - timedelta(days=1)),)).fetchone()[0])
        out.append(item)
    return out


def _metered(fn):
    """Attribute the tokens of every model call made for a flow to that flow (costs.py)."""
    from functools import wraps

    from .. import costs

    @wraps(fn)
    def inner(prompt_name, *a, flow_id=None, **kw):
        with costs.tag("reply agent", op=prompt_name, flow_id=flow_id):
            return fn(prompt_name, *a, flow_id=flow_id, **kw)
    return inner


llm_json = _metered(llm_json)
