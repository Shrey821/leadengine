"""Stage 2 inputs from job boards and review sites (Indeed, LinkedIn Jobs, Wellfound, G2),
read from search results. Three search queries per company."""
from __future__ import annotations

import re

from . import evidence, rubric, search

HIRING_QUERY = ('(site:indeed.com OR site:linkedin.com/jobs OR site:wellfound.com) "{name}" '
                '(compliance OR GRC OR "SOC 2" OR "ISO 27001" OR security OR risk OR privacy)')
COMPANY_QUERY = '(site:wellfound.com/company OR site:linkedin.com/company) "{name}"'
G2_QUERY = 'site:g2.com/products "{name}"'
TITLE_SPLIT = re.compile(r"\s+[-–|·]\s+")


def collect(ev: dict, name: str, domain: str, log=print) -> list[dict]:
    """Adds search-based evidence to ev. Returns log entries for the 'pages read' list."""
    if not search.enabled():
        return []
    entries = []
    entries.append(_hiring(ev, name, log, domain))
    entries.append(_company(ev, name, domain, log))
    entries.append(_g2(ev, name, log, domain))
    return [e for e in entries if e]


def _hiring(ev: dict, name: str, log, domain: str = "") -> dict | None:
    results = search.search(HIRING_QUERY.format(name=name))
    if results is None:
        return None
    jobs = []
    for r in results:
        if not search.mentions(r, name):
            continue
        if search.namesake(f"{r['title']} {r['snippet']}", name, domain):
            continue   # "... at Converge Resources": another company with the same first word (D113)
        if not re.search(r"indeed\.|linkedin\.com/jobs|wellfound\.com", r["link"]):
            continue
        title = TITLE_SPLIT.split(r["title"])[0].strip()
        if re.search(r"jobs?,? employment|careers at|is hiring|jobs at", title, re.I):
            continue   # listing pages, not a single role
        jobs.append({"title": title, "text": r["snippet"], "url": r["link"]})
    board = "Indeed / LinkedIn Jobs / Wellfound"
    hits = [j for j in jobs if rubric.COMPLIANCE_ROLE.search(j["title"])]
    if hits:
        evidence.set_bool(ev["compliance_hiring"], True,
                          f"{hits[0]['title']} (job board listing)", hits[0]["url"])
        ev["compliance_hiring"]["roles"] = sorted(set(ev["compliance_hiring"]["roles"]) | {j["title"] for j in hits})[:10]
    sec = [j for j in jobs if rubric.SECURITY_ROLE.search(j["title"]) and not rubric.COMPLIANCE_ROLE.search(j["title"])]
    if sec:
        evidence.set_bool(ev["security_hiring"], True, f"{sec[0]['title']} (job board listing)", sec[0]["url"])
        ev["security_hiring"]["roles"] = sorted(set(ev["security_hiring"]["roles"]) | {j["title"] for j in sec})[:10]
    for j in jobs:
        m = rubric.JD_COMPLIANCE.search(j["text"])
        if m:
            evidence.set_bool(ev["jd_compliance"], True, f"{j['title']}: “{j['text'][:200]}”", j["url"])
            break
    note = f"{len(jobs)} matching job listings" + (f", {len(hits)} compliance/GRC" if hits else "")
    log(f"    [search] job boards: {note}")
    return {"url": f"search: {board}", "kind": "jobs search", "status_code": 200, "chars": 0, "note": note}


def _company(ev: dict, name: str, domain: str, log) -> dict | None:
    results = search.search(COMPANY_QUERY.format(name=name))
    if results is None:
        return None
    note = "no profile found"
    for r in results:
        if not search.mentions(r, name) or search.namesake(f"{r['title']} {r['snippet']}", name, domain):
            continue
        size = evidence.parse_size(r["snippet"]) or evidence.parse_size(r["title"])
        if size:
            site = "LinkedIn" if "linkedin" in r["link"] else "Wellfound"
            evidence.set_size(ev, size[0], size[1], f"{site}: {r['snippet'][:160]}", r["link"])
            note = f"{size[1]} ({site})"
            break
    log(f"    [search] company size: {note}")
    return {"url": "search: Wellfound / LinkedIn company", "kind": "size search", "status_code": 200, "chars": 0,
            "note": note}


def _g2(ev: dict, name: str, log, domain: str = "") -> dict | None:
    results = search.search(G2_QUERY.format(name=name))
    if results is None:
        return None
    note = "not listed"
    for r in results:
        slug = r["link"].split("g2.com/products/", 1)[-1].split("/", 1)[0].replace("-", " ").title()
        if search.namesake(f"{r['title']} {slug}", name, domain):
            continue   # "Converge Marketing Intelligence Platform" is not Converge the insurtech (D113)
        if "g2.com/products/" in r["link"] and search.mentions(r, name):
            text = f"{r['title']} {r['snippet']}"
            evidence.set_bool(ev["b2b_software"], True, f"Listed on G2: {r['title']}", r["link"])
            if evidence.ENTERPRISE.search(text):
                evidence.set_bool(ev["enterprise_focus"], True, f"G2: {r['snippet'][:160]}", r["link"])
            rating = re.search(r"(\d\.\d)\s*(?:out of 5|/5|stars?)", text)
            note = "listed" + (f", rated {rating.group(1)}/5" if rating else "")
            break
    log(f"    [search] G2: {note}")
    return {"url": "search: G2", "kind": "G2 search", "status_code": 200, "chars": 0, "note": note}
