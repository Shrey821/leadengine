"""Find the point of contact: 'Find contacts via Hunter.io API using role hierarchy'.

Role hierarchy (POC rubric): compliance leader → security leader → CTO → CEO.

1. Collect named people from three places:
   - Hunter.io domain search (executive / IT / legal / management departments), with emails
   - LinkedIn profiles found by search ("<company>" "Head of Compliance" ...), names only
   - leaders named on the company's own team/about pages, names only
2. Rank them by the role hierarchy and pick the best one (plus one backup).
3. Get an email for each: Hunter's own result → Hunter email finder → the company's email
   pattern (from Hunter, else the most common format), marked 'unverified guess'.
4. Verify the primary email with Hunter's email verifier (HUNTER_VERIFY=1).

Hunter credits per company: 1 domain search + up to 2 finder calls + 1 verification."""
from __future__ import annotations

import re
import unicodedata

from . import config, rubric, search
from .fetch import get

HUNTER = "https://api.hunter.io/v2"
HUNTER_DEPARTMENTS = "executive,it,legal,management"
LINKEDIN_LEADER_QUERY = ('site:linkedin.com/in "{name}" ("Chief Compliance Officer" OR "Head of Compliance" OR '
                         '"Compliance Manager" OR "GRC" OR "CISO" OR "Head of Security" OR "Security Officer")')
LINKEDIN_EXEC_QUERY = 'site:linkedin.com/in "{name}" ("CTO" OR "Chief Technology Officer" OR "CEO" OR "Founder")'
DEFAULT_PATTERN = "{first}"
EXACT_TITLE = re.compile(r"(chief compliance officer|head of compliance|\bciso\b|chief information security|"
                         r"security officer|head of security|\bcto\b|chief technology|\bceo\b|chief executive)", re.I)   # most common at startups; marked as a guess


def find_poc(company: str, domain: str, ev: dict, log=print) -> dict:
    people: list[dict] = []
    pattern = None
    notes = []

    if hunter_available():
        found, pattern, note = _hunter_domain_search(domain, log)
        people += found
        notes.append(note)
    else:
        notes.append("Hunter.io skipped: " + (_hunter_off or "key not set"))

    if search.enabled():
        found = _linkedin(company, LINKEDIN_LEADER_QUERY)
        if not any(_tier(p) and _tier(p)[0] <= 2 for p in people + found):
            found += _linkedin(company, LINKEDIN_EXEC_QUERY)
        others = [p for p in found if search.namesake(p.get("title") or "", company, domain)]
        found = [p for p in found if p not in others]   # "CTO at Converge Technologies" is someone else (D113)
        people += found
        notes.append(f"LinkedIn search: {len(found)} people" + (f" ({len(others)} at a same-name company skipped)" if others else ""))

    site_people = [{"name": p["name"], "title": p["title"], "source": "Company website", "source_url": p["url"]}
                   for p in ev.get("_people", []) if works_here(p.get("title", ""), company)]
    people += site_people
    notes.append(f"website: {len(site_people)} people")

    ranked = _rank(_dedupe(people))
    chosen = ranked[:2]
    for i, p in enumerate(chosen):
        _resolve_email(p, domain, pattern, verify=(i == 0), log=log)
        p["is_primary"] = i == 0
    contacts = chosen + [dict(p, is_primary=False) for p in ranked[2:6]]

    inboxes = [e for e in ev.get("_emails", []) if re.match(r"(security|compliance|privacy|trust|legal|dpo)@", e)]
    if not chosen and inboxes:
        contacts.append({"name": None, "title": "Security / compliance inbox", "tier": 5, "role": "Inbox",
                         "email": inboxes[0], "email_source": "Published on website", "email_status": "published",
                         "source": "Company website", "is_primary": True})
    primary = next((c for c in contacts if c.get("is_primary")), None)
    if primary:
        log(f"    POC: {primary.get('name') or primary['title']} · {primary.get('title')} · "
            f"{primary.get('email') or 'no email'} ({primary.get('email_status') or '-'})")
    else:
        log("    POC: nobody in the role hierarchy found")
    return {"contacts": contacts, "primary": primary, "pattern": pattern, "notes": "; ".join(notes)}


# --- sources -------------------------------------------------------------------------
_hunter_off: str | None = None   # set when credits run out / key rejected; skips Hunter for the rest of the run
_account_cache: tuple[float, dict | None] = (0.0, None)


def start_run() -> None:
    global _hunter_off
    _hunter_off = None


def hunter_available() -> bool:
    return bool(config.HUNTER_API_KEY) and _hunter_off is None


def _hunter(path: str, log=print, **params) -> dict | None:
    global _hunter_off
    if not hunter_available():
        return None
    from . import db
    cache_key = f"hunter:{path}:" + "&".join(f"{k}={v}" for k, v in sorted(params.items()))
    from . import costs
    if (hit := db.cache_get(cache_key, max_age_days=90)) is not None:
        costs.hunter_call(path, cached=True)
        return hit   # looked up before (verifier included, D102): costs no credit and no wait
    r = get(f"{HUNTER}/{path}", params={**params, "api_key": config.HUNTER_API_KEY})
    if r is None:
        return None
    if r.status_code in (401, 403, 429):
        try:
            detail = "; ".join(e.get("details", "") for e in r.json().get("errors", []))
        except ValueError:
            detail = ""
        _hunter_off = f"HTTP {r.status_code}: {detail or 'rejected'}"
        log(f"    Hunter.io stopped for this run ({_hunter_off}). Falling back to LinkedIn names + email pattern.")
        return None
    if r.status_code != 200:
        return None
    try:
        data = r.json().get("data")
    except ValueError:
        return None
    if data is not None:
        db.cache_put(cache_key, data)
        costs.hunter_call(path, cached=False)
    return data


def hunter_account() -> dict | None:
    """Remaining Hunter credits (the /account call itself is free). Cached for 10 minutes."""
    global _account_cache
    import time
    if not config.HUNTER_API_KEY:
        return None
    if time.time() - _account_cache[0] < 600:
        return _account_cache[1]
    r = get(f"{HUNTER}/account", params={"api_key": config.HUNTER_API_KEY}, retries=0)
    info = None
    if r is not None and r.status_code == 200:
        d = r.json().get("data", {})
        req = d.get("requests", {})
        cr = req.get("credits") or {}
        info = {"plan": d.get("plan_name"), "reset_date": d.get("reset_date"),
                "credits_used": cr.get("used"), "credits_available": cr.get("available")}
    _account_cache = (time.time(), info)
    return info


def _hunter_domain_search(domain: str, log) -> tuple[list[dict], str | None, str]:
    data = _hunter("domain-search", log, domain=domain, limit=10, type="personal", department=HUNTER_DEPARTMENTS)
    if data is None:
        return [], None, "Hunter domain search failed (check key / credits)"
    out = []
    for e in data.get("emails", []):
        name = " ".join(x for x in (e.get("first_name"), e.get("last_name")) if x)
        if not name:
            continue
        status = (e.get("verification") or {}).get("status")
        out.append({"name": name, "title": e.get("position") or "", "email": e.get("value"),
                    "email_source": "Hunter domain search", "email_status": status or f"confidence {e.get('confidence')}%",
                    "confidence": e.get("confidence"), "linkedin": e.get("linkedin"),
                    "source": "Hunter.io", "source_url": f"https://hunter.io/search/{domain}"})
    pattern = data.get("pattern")
    return out, pattern, f"Hunter: {len(out)} people, pattern {pattern or 'unknown'}"


def _linkedin(company: str, query: str) -> list[dict]:
    results = search.search(query.format(name=company)) or []
    out = []
    for r in results:
        if "linkedin.com/in/" not in r["link"] or not search.mentions(r, company):
            continue
        parts = [p.strip() for p in re.split(r"\s+[-–|]\s+", r["title"].replace(" | LinkedIn", "")) if p.strip()]
        if len(parts) < 2:
            continue
        name, title = parts[0], parts[1]
        if title.lower() == company.lower():   # "Jane Doe - Acme | LinkedIn": title is in the snippet
            m = re.search(r"([A-Z][\w&/ ,-]{2,60}?)\s+(?:at|@)\s+" + re.escape(company), r["snippet"])
            title = m.group(1).strip() if m else ""
        out.append({"name": name, "title": title, "linkedin": r["link"], "source": "LinkedIn (search)",
                    "source_url": r["link"]})
    return out


# --- ranking ------------------------------------------------------------------------
def works_here(title: str, company: str) -> bool:
    """'Head of Compliance, Keyrock' or 'CTO at Keyrock' on Acme's site is a customer quote, not Acme staff."""
    m = re.search(r"(?:,|\bat\b|@|\|)\s*([A-Z][\w&.' -]{1,40})\s*$", title or "")
    if not m:
        return True
    other = re.sub(r"[^a-z0-9]", "", m.group(1).lower())
    mine = re.sub(r"[^a-z0-9]", "", company.lower())
    # "CEO & Co-founder" style suffixes are fine; another company's name is not
    if rubric.poc_tier(m.group(1)) or other in ("cofounder", "founder", "cofounderceo"):
        return True
    return other.startswith(mine[:5]) or mine.startswith(other[:5])


def _tier(p: dict):
    return rubric.poc_tier(p.get("title") or "")


def _key(name: str) -> str:
    return re.sub(r"[^a-z]", "", _ascii(name).lower())


def _dedupe(people: list[dict]) -> list[dict]:
    merged: dict[str, dict] = {}
    for p in people:
        k = _key(p["name"])
        if not k:
            continue
        if k not in merged:
            merged[k] = dict(p)
        else:
            m = merged[k]
            for f in ("email", "email_source", "email_status", "confidence", "linkedin", "title"):
                if not m.get(f) and p.get(f):
                    m[f] = p[f]
            m["source"] = m["source"] if p["source"] in m["source"] else f"{m['source']} + {p['source']}"
    return list(merged.values())


def _rank(people: list[dict]) -> list[dict]:
    out = []
    for p in people:
        t = _tier(p)
        if t:
            p["tier"], p["role"] = t
            out.append(p)
    # within a tier, the exact rubric titles (CTO, not VP Engineering) come first, then who has an email
    out.sort(key=lambda p: (p["tier"], not EXACT_TITLE.search(p.get("title") or ""), not p.get("email"),
                            -(p.get("confidence") or 0)))
    return out


# --- emails ------------------------------------------------------------------------
def _ascii(s: str) -> str:
    return unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode()


def _resolve_email(p: dict, domain: str, pattern: str | None, verify: bool, log=print) -> None:
    first, last = _split(p["name"])
    if not p.get("email") and hunter_available() and first and last:
        data = _hunter("email-finder", log, domain=domain, first_name=first, last_name=last)
        if data and data.get("email"):
            p["email"] = data["email"]
            p["email_source"] = "Hunter email finder"
            p["confidence"] = data.get("score")
            p["email_status"] = (data.get("verification") or {}).get("status") or f"confidence {data.get('score')}%"
    if not p.get("email") and first:
        p["email"] = render_pattern(pattern or DEFAULT_PATTERN, first, last, domain)
        p["email_source"] = f"Pattern {pattern or DEFAULT_PATTERN}" + ("" if pattern else " (common default)")
        p["email_status"] = "unverified guess"
    if verify and p.get("email") and hunter_available() and config.HUNTER_VERIFY \
            and p.get("email_status") not in ("valid", "invalid"):
        data = _hunter("email-verifier", log, email=p["email"])
        if data and data.get("status"):
            p["email_status"] = data["status"]   # valid | invalid | accept_all | webmail | disposable | unknown


def _split(name: str) -> tuple[str, str]:
    parts = [re.sub(r"[^a-z]", "", _ascii(w).lower()) for w in re.sub(r"\(.*?\)|,.*$", "", name).split()]
    parts = [w for w in parts if w and w not in ("dr", "mr", "ms", "mrs", "jr", "phd")]
    if not parts:
        return "", ""
    return parts[0], parts[-1] if len(parts) > 1 else ""


def render_pattern(pattern: str, first: str, last: str, domain: str) -> str:
    local = (pattern.replace("{first}", first).replace("{last}", last)
             .replace("{f}", first[:1]).replace("{l}", last[:1]))
    local = re.sub(r"[^a-z0-9._-]", "", local) or first
    return f"{local}@{domain}"
