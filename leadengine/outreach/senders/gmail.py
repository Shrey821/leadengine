"""Gmail sender: OAuth "installed app" (loopback + PKCE) flow and the Gmail REST API, via httpx.

Secrets never enter the repo: the OAuth client secret JSON and the token file live in
settings.SECRETS_DIR (default ~/.leadengine/). Only the refresh token, the mailbox address,
the scopes and a timestamp are stored. Access tokens are kept in memory only.
Nothing in this module prints, logs or returns a key or token.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import secrets
import threading
import time
import urllib.parse
import webbrowser
from datetime import datetime, timezone
from email.message import EmailMessage
from email.utils import formataddr, make_msgid, parseaddr
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import httpx

from ... import fetch
from .. import settings
from .base import Outcome, Sender, SendError, SendResult

SCOPES = [
    "https://www.googleapis.com/auth/gmail.send",
    "https://www.googleapis.com/auth/gmail.readonly",   # reply / bounce detection
    "https://www.googleapis.com/auth/calendar.events",   # booking: create / move / cancel calls, holds
    "https://www.googleapis.com/auth/calendar.freebusy", # booking: read busy times
]
API = "https://gmail.googleapis.com/gmail/v1/users/me"
DEFAULT_AUTH_URI = "https://accounts.google.com/o/oauth2/auth"
DEFAULT_TOKEN_URI = "https://oauth2.googleapis.com/token"
REAUTH_HINT = "Gmail authorization expired or was revoked: run `python -m leadengine gmail-auth` again"
AUTH_TIMEOUT = 300

_BOUNCE_FROM = ("mailer-daemon", "postmaster")

# Access-token cache: sha256(refresh_token) -> (access_token, expires_at_epoch). Memory only.
_token_cache: dict[str, tuple[str, float]] = {}
_cache_lock = threading.Lock()


def _reset_cache() -> None:
    with _cache_lock:
        _token_cache.clear()


# --- helpers -----------------------------------------------------------------------------

_TOKENISH = re.compile(r"(ya29\.[\w\-.]+|1//[\w\-.]+|[A-Za-z0-9_\-./+=]{32,})")


def _clean(text: str) -> str:
    """Strip anything that looks like a token or key from provider text."""
    return _TOKENISH.sub("[redacted]", str(text or ""))[:300]


def _client() -> httpx.Client:
    return httpx.Client(timeout=httpx.Timeout(20.0, connect=10.0), transport=fetch.transport())


def _google_error(resp: httpx.Response) -> str:
    try:
        data = resp.json()
    except ValueError:
        return f"HTTP {resp.status_code}"
    err = data.get("error") if isinstance(data, dict) else None
    if isinstance(err, dict):
        msg = err.get("message") or err.get("status") or ""
    elif isinstance(err, str):     # OAuth endpoint style: {"error": "...", "error_description": "..."}
        msg = data.get("error_description") or err
    else:
        msg = ""
    return f"HTTP {resp.status_code}: {_clean(msg)}" if msg else f"HTTP {resp.status_code}"


def _load_client_secret() -> dict:
    path = Path(settings.GMAIL_CLIENT_SECRET_FILE)
    data = json.loads(path.read_text(encoding="utf-8"))
    info = data.get("installed") or data.get("web") or {}
    if not info.get("client_id") or not info.get("client_secret"):
        raise SendError(f"Gmail client secret file is not a valid OAuth client JSON: {path}")
    return info


def _load_token() -> dict:
    return json.loads(Path(settings.GMAIL_TOKEN_FILE).read_text(encoding="utf-8"))


def authorized_scopes() -> list[str]:
    """Scopes the saved token was granted ([] when there is no readable token). Never returns the token."""
    try:
        scopes = _load_token().get("scopes") or []
    except (OSError, ValueError, AttributeError):
        return []
    if isinstance(scopes, str):
        scopes = scopes.split()
    return [str(x) for x in scopes]


def _save_token(data: dict) -> None:
    path = Path(settings.GMAIL_TOKEN_FILE)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _missing_secret_instructions() -> str:
    return f"""Gmail OAuth client secret not found at:
    {settings.GMAIL_CLIENT_SECRET_FILE}

To create it:
  1. Go to https://console.cloud.google.com/ and create (or pick) a project.
  2. APIs & Services > Library: enable the "Gmail API".
  3. APIs & Services > OAuth consent screen: set it up and PUBLISH it ("In production"),
     or choose "Internal" if this is a Google Workspace account. While it is in
     "Testing", Google expires the refresh token after 7 days and sending stops.
  4. APIs & Services > Credentials > Create credentials > OAuth client ID,
     application type "Desktop app". Download the JSON.
  5. Save that JSON as the path above (or set GMAIL_CLIENT_SECRET_FILE in .env).
     Keep it outside the project folder; never commit it.
Then run:  python -m leadengine gmail-auth"""


# --- OAuth: one-time interactive authorization -----------------------------------------

def authorize(open_browser: bool = True, log=print) -> str:
    """Run the loopback OAuth flow in the browser, save the refresh token, return the mailbox address."""
    if not Path(settings.GMAIL_CLIENT_SECRET_FILE).exists():
        log(_missing_secret_instructions())
        raise FileNotFoundError("Gmail client secret file missing")
    info = _load_client_secret()
    auth_uri = info.get("auth_uri") or DEFAULT_AUTH_URI
    token_uri = info.get("token_uri") or DEFAULT_TOKEN_URI

    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    state = secrets.token_urlsafe(24)
    result: dict = {}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            if "code" in q or "error" in q:
                result.update({k: v[0] for k, v in q.items()})
                ok = "code" in q
                body = ("Authorization received. You can close this tab and return to the terminal."
                        if ok else "Authorization was not granted. You can close this tab.")
                self.send_response(200)
            else:
                body = "Waiting for Google authorization..."
                self.send_response(404)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            self.wfile.write(body.encode())

        def log_message(self, *args):   # keep the auth code out of the console
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    server.timeout = 1
    redirect_uri = f"http://127.0.0.1:{server.server_address[1]}/"
    url = auth_uri + "?" + urllib.parse.urlencode({
        "client_id": info["client_id"],
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": " ".join(SCOPES),
        "access_type": "offline",
        "prompt": "consent",
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    })
    log("Open this URL in your browser to authorize Gmail sending (it should open by itself):")
    log(url)
    if open_browser:
        try:
            webbrowser.open(url)
        except Exception:
            pass

    deadline = time.monotonic() + AUTH_TIMEOUT
    try:
        while not result and time.monotonic() < deadline:
            server.handle_request()
    finally:
        server.server_close()

    if not result:
        raise SendError(f"Gmail authorization timed out after {AUTH_TIMEOUT}s")
    if result.get("error"):
        raise SendError(f"Gmail authorization was refused: {_clean(result['error'])}")
    if not secrets.compare_digest(result.get("state", ""), state):
        raise SendError("Gmail authorization failed: state mismatch (possible CSRF); try again")

    with _client() as c:
        resp = c.post(token_uri, data={
            "code": result["code"],
            "client_id": info["client_id"],
            "client_secret": info["client_secret"],
            "redirect_uri": redirect_uri,
            "grant_type": "authorization_code",
            "code_verifier": verifier,
        })
        if resp.status_code != 200:
            raise SendError(f"Gmail token exchange failed: {_google_error(resp)}")
        tok = resp.json()
        refresh = tok.get("refresh_token")
        access = tok.get("access_token")
        if not refresh:
            raise SendError("Google did not return a refresh token. Remove this app's access at "
                            "https://myaccount.google.com/permissions and run gmail-auth again.")
        prof = c.get(f"{API}/profile", headers={"Authorization": f"Bearer {access}"})
        if prof.status_code != 200:
            raise SendError(f"Could not read the Gmail profile: {_google_error(prof)}")
        email = prof.json().get("emailAddress", "")

    _save_token({
        "refresh_token": refresh,
        "email": email,
        "scopes": tok.get("scope", " ".join(SCOPES)).split(),
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    })
    with _cache_lock:
        _token_cache[hashlib.sha256(refresh.encode()).hexdigest()] = (
            access, time.time() + int(tok.get("expires_in", 3600)) - 60)
    log(f"Gmail authorized for {email}. Token saved to {settings.GMAIL_TOKEN_FILE}")
    return email


# --- sender ---------------------------------------------------------------------------------

class GmailSender(Sender):
    name = "gmail"
    real = True

    def ready(self) -> tuple[bool, str]:
        if not Path(settings.GMAIL_CLIENT_SECRET_FILE).exists():
            return False, (f"Gmail OAuth client secret missing ({settings.GMAIL_CLIENT_SECRET_FILE}): "
                           "create a Desktop OAuth client in Google Cloud, then run `python -m leadengine gmail-auth`")
        if not Path(settings.GMAIL_TOKEN_FILE).exists():
            return False, "Gmail not authorized yet: run `python -m leadengine gmail-auth`"
        return True, ""

    # tokens
    def _own_email(self) -> str:
        try:
            return (_load_token().get("email") or settings.SENDER_EMAIL or "").strip()
        except (OSError, ValueError):
            return (settings.SENDER_EMAIL or "").strip()

    def _access_token(self, c: httpx.Client) -> str:
        ok, why = self.ready()
        if not ok:
            raise SendError(why)
        try:
            refresh = _load_token()["refresh_token"]
        except (OSError, ValueError, KeyError):
            raise SendError(f"Gmail token file is unreadable: {REAUTH_HINT}") from None
        key = hashlib.sha256(refresh.encode()).hexdigest()
        with _cache_lock:
            hit = _token_cache.get(key)
        if hit and hit[1] > time.time():
            return hit[0]
        info = _load_client_secret()
        resp = c.post(info.get("token_uri") or DEFAULT_TOKEN_URI, data={
            "client_id": info["client_id"],
            "client_secret": info["client_secret"],
            "refresh_token": refresh,
            "grant_type": "refresh_token",
        })
        if resp.status_code != 200:
            try:
                err = resp.json().get("error")
            except ValueError:
                err = None
            if err == "invalid_grant":
                raise SendError(REAUTH_HINT)
            raise SendError(f"Gmail token refresh failed: {_google_error(resp)}")
        tok = resp.json()
        access = tok["access_token"]
        with _cache_lock:
            _token_cache[key] = (access, time.time() + int(tok.get("expires_in", 3600)) - 60)
        return access

    # sending
    def send(self, to, subject, body, reply_to=None, headers=None) -> SendResult:
        sender_email = self._own_email()
        msg = EmailMessage()
        msg["From"] = formataddr((settings.SENDER_NAME, sender_email)) if sender_email else settings.SENDER_NAME
        msg["To"] = to
        msg["Subject"] = subject
        if reply_to:
            msg["Reply-To"] = reply_to
        domain = sender_email.split("@")[-1] if "@" in sender_email else None
        msg["Message-ID"] = make_msgid(domain=domain)
        for k, v in (headers or {}).items():
            if k.lower() in ("from", "to", "subject", "reply-to", "message-id"):
                continue
            msg[k] = v
        msg.set_content(body, charset="utf-8")
        raw = base64.urlsafe_b64encode(msg.as_bytes()).decode().rstrip("=")

        try:
            with _client() as c:
                access = self._access_token(c)
                resp = c.post(f"{API}/messages/send", json={"raw": raw},
                              headers={"Authorization": f"Bearer {access}"})
        except httpx.HTTPError as e:
            raise SendError(f"Gmail send failed: network error ({type(e).__name__})") from None
        if resp.status_code not in (200, 201):
            raise SendError(f"Gmail send failed: {_google_error(resp)}")
        data = resp.json()
        return SendResult(message_id=data["id"], thread_id=data.get("threadId"), real=True)

    # outcomes
    def check_outcomes(self, sends: list[dict]) -> list[Outcome]:
        live = [s for s in sends if s.get("outcome") in ("sent", "delivered") and s.get("provider_message_id")]
        if not live:
            return []
        out: list[Outcome] = []
        own = self._own_email().lower()
        try:
            with _client() as c:
                auth = {"Authorization": f"Bearer {self._access_token(c)}"}
                replied: set[str] = set()
                for s in live:
                    tid = s.get("thread_id")
                    if not tid:
                        continue
                    try:
                        r = c.get(f"{API}/threads/{tid}",
                                  params={"format": "metadata", "metadataHeaders": "From"}, headers=auth)
                        if r.status_code != 200:
                            continue
                        for m in r.json().get("messages", []):
                            frm = _header(m, "From")
                            addr = parseaddr(frm)[1].lower()
                            if not addr or addr == own or any(b in addr for b in _BOUNCE_FROM):
                                continue
                            out.append(Outcome(s["provider_message_id"], "replied",
                                               at=_internal_date(m), detail={"from": addr}))
                            replied.add(s["provider_message_id"])
                            break
                    except (httpx.HTTPError, ValueError):
                        continue

                pending = [s for s in live if s["provider_message_id"] not in replied and s.get("to_email")]
                if pending:
                    out.extend(self._bounces(c, auth, pending))
        except (SendError, httpx.HTTPError, OSError, ValueError):
            return out
        return out

    def _bounces(self, c: httpx.Client, auth: dict, pending: list[dict]) -> list[Outcome]:
        found: list[Outcome] = []
        try:
            r = c.get(f"{API}/messages", headers=auth, params={
                "q": "from:(mailer-daemon OR postmaster) newer_than:14d", "maxResults": 50})
            if r.status_code != 200:
                return found
            ids = [m["id"] for m in r.json().get("messages", []) if m.get("id")]
        except (httpx.HTTPError, ValueError):
            return found
        remaining = {s["to_email"].lower(): s for s in pending}
        for mid in ids:
            if not remaining:
                break
            try:
                m = c.get(f"{API}/messages/{mid}", headers=auth, params={
                    "format": "metadata", "metadataHeaders": ["X-Failed-Recipients", "Subject", "To"]})
                if m.status_code != 200:
                    continue
                msg = m.json()
            except (httpx.HTTPError, ValueError):
                continue
            hay = " ".join([msg.get("snippet", ""), _header(msg, "X-Failed-Recipients"),
                            _header(msg, "Subject")]).lower()
            for addr in list(remaining):
                if addr in hay:
                    s = remaining.pop(addr)
                    found.append(Outcome(s["provider_message_id"], "bounced", at=_internal_date(msg),
                                         detail={"bounce_message_id": mid}))
        return found


def _header(msg: dict, name: str) -> str:
    for h in (msg.get("payload") or {}).get("headers", []) or []:
        if h.get("name", "").lower() == name.lower():
            return h.get("value", "")
    return ""


def _internal_date(msg: dict) -> str | None:
    try:
        ms = int(msg.get("internalDate"))
    except (TypeError, ValueError):
        return None
    return datetime.fromtimestamp(ms / 1000, timezone.utc).isoformat(timespec="seconds")
