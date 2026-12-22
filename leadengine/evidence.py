"""The Evidence Map: what we know about a company, where each fact came from, and the
qualify step ('is there enough evidence?')."""
from __future__ import annotations

import re

from . import rubric

FRAMEWORKS = {
    "SOC 2": r"soc\s?-?\s?2|soc\s?ii\b",
    "ISO 27001": r"iso[\s/-]*(?:iec[\s-]*)?27001",
    "ISO 27701": r"iso[\s/-]*(?:iec[\s-]*)?27701",
    "ISO 42001": r"iso[\s/-]*(?:iec[\s-]*)?42001",
    "HIPAA": r"\bhipaa\b",
    "GDPR": r"\bgdpr\b",
    "PCI DSS": r"pci[\s-]?dss",
    "FedRAMP": r"\bfedramp\b",
}
IN_PROGRESS = re.compile(r"(in progress|underway|working (towards?|on)|pursuing|currently undergoing|undergoing|"
                         r"coming soon|expected (by|in)|on track|in the process of|preparing for)", re.I)
CERTIFIED = re.compile(r"(certified|compliant|certification|attest|audited|audit report|type (ii|2|i|1) report|"
                       r"achieved|accredited|completed)", re.I)
ENTERPRISE = re.compile(r"\b(enterprise(?:-grade| plan| customers| security)?|single sign-on|\bsso\b|saml|scim|"
                        r"fortune 500|fortune 100|audit logs?|role-based access|dedicated (?:account|success) manager|"
                        r"\bsla\b|contact sales|talk to sales|book a demo|request a demo|security review)\b", re.I)
B2B = re.compile(r"\b(for teams|your team|platform|api|integrations?|workflows?|saas|b2b|dashboard|"
                 r"book a demo|request a demo|customers|businesses|enterprises|companies)\b", re.I)
CONSUMER = re.compile(r"\b(add to cart|shop now|download the app|free shipping|our menu|order now|subscribe & save|"
                      r"snack box|gift cards?)\b", re.I)
EMAIL = re.compile(r"\b([a-z0-9._%+-]+)@([a-z0-9.-]+\.[a-z]{2,})\b", re.I)
SIZE = re.compile(r"(\d[\d,]*)\s*(?:-|–|to)\s*(\d[\d,]*)\s+employees|(\d[\d,]*)\+?\s+employees", re.I)

BOOL_DIMS = ["b2b_software", "enterprise_focus", "compliance_hiring", "jd_compliance", "security_hiring",
             "enterprise_sales_hiring"]


def new_evidence(stage: str | None, amount: str | None, headline: str, source_url: str) -> dict:
    ev: dict = {d: {"value": None, "evidence": []} for d in BOOL_DIMS}
    for d in ("compliance_hiring", "security_hiring", "enterprise_sales_hiring"):
        ev[d]["roles"] = []
    ev["funding_stage"] = {"value": stage, "amount": amount,
                           "evidence": [{"text": headline, "url": source_url}] if stage else []}
    ev["compliance"] = {"value": None, "frameworks": [], "provider": None, "evidence": []}
    ev["regulated_data"] = {"value": None, "areas": [], "evidence": []}
    ev["company_size"] = {"value": None, "min": None, "evidence": []}
    ev["_checked"] = []      # page kinds visited: home, careers, ats, security, pricing, ...
    ev["_people"] = []       # leaders named on pages: {name, title, url}
    ev["_emails"] = []       # inboxes seen on the company's own pages
    ev["_open_roles"] = None
    ev["_competitor"] = None
    ev["_one_liner"] = None
    return ev


def add_quote(dim: dict, text: str | None, url: str) -> None:
    if text and len(dim["evidence"]) < 4 and not any(e["text"] == text[:300] for e in dim["evidence"]):
        dim["evidence"].append({"text": text[:300], "url": url})


def set_bool(dim: dict, value, text, url) -> None:
    if value is True and dim["value"] is not True:
        dim["value"] = True
        dim["evidence"] = []
        add_quote(dim, text, url)
    elif value is True:
        add_quote(dim, text, url)
    elif value is False and dim["value"] is None:
        dim["value"] = False
        add_quote(dim, text, url)


def merge_compliance(ev: dict, status: str | None, frameworks: list[str], text: str | None, url: str,
                     provider: str | None = None) -> None:
    c = ev["compliance"]
    rank = {None: 0, "not_mentioned": 1, "in_progress": 2, "certified": 3}
    for f in frameworks or []:
        if f not in c["frameworks"]:
            c["frameworks"].append(f)
    if provider and not c["provider"]:
        c["provider"] = provider
    if status and rank.get(status, 0) > rank[c["value"]]:
        c["value"] = status
    if status and status != "not_mentioned":
        add_quote(c, text, url)


def add_regulated(ev: dict, areas: list[str], text: str | None, url: str) -> None:
    r = ev["regulated_data"]
    new = [a for a in areas if a not in r["areas"]]
    if new:
        r["areas"].extend(new)
        r["value"] = True
        add_quote(r, text, url)


def set_size(ev: dict, lo: int, label: str, text: str, url: str) -> None:
    s = ev["company_size"]
    if s["min"] is None:
        s.update(value=label, min=lo)
        add_quote(s, text, url)


def parse_size(text: str) -> tuple[int, str] | None:
    m = SIZE.search(text or "")
    if not m:
        return None
    if m.group(1):
        lo, hi = int(m.group(1).replace(",", "")), int(m.group(2).replace(",", ""))
        return lo, f"{lo}–{hi} employees"
    lo = int(m.group(3).replace(",", ""))
    return lo, f"{lo}+ employees"


def snippet(text: str, m: re.Match, width: int = 110) -> str:
    s, e = max(0, m.start() - width), min(len(text), m.end() + width)
    return re.sub(r"\s+", " ", text[s:e]).strip()


# --- rule-based extraction (always runs; the only extractor when no LLM is set) ----------
def extract_rules(ev: dict, text: str, url: str, kind: str, domain: str = "") -> None:
    low = text.lower()

    # compliance claims
    found = False
    for name, pat in FRAMEWORKS.items():
        m = re.search(pat, text, re.I)
        if not m:
            continue
        ctx = snippet(text, m, 90)
        if name == "GDPR" and not CERTIFIED.search(ctx):
            continue  # GDPR shows up in every cookie banner; only count real claims
        found = True
        if IN_PROGRESS.search(ctx):
            merge_compliance(ev, "in_progress", [name], ctx, url)
        elif CERTIFIED.search(ctx) or kind == "security":
            merge_compliance(ev, "certified", [name], ctx, url)
    if kind in ("security", "home") and not found:
        merge_compliance(ev, "not_mentioned", [], None, url)
    if kind == "security" or "trust" in url:
        for prov, pat in rubric.TRUST_PROVIDERS.items():
            m = re.search(rf"(powered by|hosted by|trust center by|built with)\s+{pat}", low)
            if m:
                merge_compliance(ev, None, [], None, url, provider=prov)
                add_quote(ev["compliance"], f"Trust center {snippet(text, m, 30)}", url)
                break

    # competitor check (homepage copy that sells compliance automation)
    if kind == "home":
        m = rubric.COMPLIANCE_VENDOR_TEXT.search(text)
        if m:
            ev["_competitor"] = "sells compliance automation"
            add_quote(ev["b2b_software"], snippet(text, m), url)

    # enterprise focus
    hits = list(ENTERPRISE.finditer(text))
    if len(hits) >= 2:
        set_bool(ev["enterprise_focus"], True, snippet(text, hits[0]), url)
    elif kind == "pricing" and not hits:
        set_bool(ev["enterprise_focus"], False, "Pricing page has no enterprise tier or sales-led plan", url)

    # b2b vs consumer
    if kind in ("home", "about"):
        b2b_hits, cons_hits = len(B2B.findall(text)), len(CONSUMER.findall(text))
        if b2b_hits >= 3 and b2b_hits > cons_hits * 2:
            set_bool(ev["b2b_software"], True, snippet(text, B2B.search(text)), url)
        elif cons_hits >= 2 and b2b_hits < cons_hits * 3:
            set_bool(ev["b2b_software"], False, snippet(text, CONSUMER.search(text)), url)

    # regulated data
    if kind in ("home", "about", "customers", "security", "pricing"):
        for area, pat in rubric.REGULATED.items():
            if len(re.findall(pat, text, re.I)) >= 2:
                add_regulated(ev, [area], snippet(text, re.search(pat, text, re.I)), url)
        if kind == "home" and ev["regulated_data"]["value"] is None:
            ev["regulated_data"]["value"] = False

    # size, inboxes
    if kind in ("about", "careers", "home") and (s := parse_size(text)):
        set_size(ev, s[0], s[1], f"Site says: {s[1]}", url)
    for local, dom in EMAIL.findall(text):
        email = f"{local}@{dom}".lower()
        if domain and dom.lower().endswith(domain) and email not in ev["_emails"]:
            ev["_emails"].append(email)

    if kind == "careers":
        apply_jobs(ev, [{"title": t, "text": ""} for t in _job_like_lines(text)], url, authoritative=False)
        m = JD_COMPLIANCE_IN_TEXT(text)
        if m:
            set_bool(ev["jd_compliance"], True, snippet(text, m), url)


def JD_COMPLIANCE_IN_TEXT(text: str):
    return rubric.JD_COMPLIANCE.search(text)


def _job_like_lines(text: str) -> list[str]:
    lines = []
    for ln in text.splitlines():
        if 8 <= len(ln) <= 90 and re.search(r"(engineer|manager|executive|lead|head|director|analyst|"
                                            r"specialist|officer|designer|developer|scientist|representative|"
                                            r"counsel|auditor)", ln, re.I):
            lines.append(ln)
    return lines[:200]


def apply_jobs(ev: dict, jobs: list[dict], url: str, authoritative: bool) -> None:
    """jobs: [{title, text, url?}]. authoritative=True when the list is a complete ATS feed."""
    if authoritative:
        ev["_open_roles"] = (ev["_open_roles"] or 0) + len(jobs)
    titles = [j["title"] for j in jobs]
    for dim_name, pat in (("compliance_hiring", rubric.COMPLIANCE_ROLE), ("security_hiring", rubric.SECURITY_ROLE),
                          ("enterprise_sales_hiring", rubric.ENT_SALES_ROLE)):
        matches = [t for t in titles if pat.search(t)]
        if dim_name == "security_hiring":   # don't double count compliance roles as security roles
            matches = [t for t in matches if not rubric.COMPLIANCE_ROLE.search(t)]
        dim = ev[dim_name]
        if matches:
            dim["roles"] = sorted(set(dim["roles"]) | set(matches))[:10]
            set_bool(dim, True, "Open roles: " + "; ".join(matches[:4]), url)
        elif titles and (authoritative or len(titles) >= 3):
            set_bool(dim, False, f"{len(titles)} open roles checked, none matching", url)
    for j in jobs:
        m = rubric.JD_COMPLIANCE.search(j.get("text") or "")
        if m:
            set_bool(ev["jd_compliance"], True, f"{j['title']}: “{snippet(j['text'], m, 90)}”", j.get("url") or url)
            return
    if authoritative and any(j.get("text") for j in jobs):
        set_bool(ev["jd_compliance"], False, f"{len(jobs)} job descriptions read, no audit mentioned", url)


def merge_ai(ev: dict, res: dict, url: str) -> None:
    if not isinstance(res, dict):
        return
    for dim in ("b2b_software", "enterprise_focus"):
        r = res.get(dim) or {}
        set_bool(ev[dim], r.get("value"), r.get("evidence"), url)
    for dim in ("compliance_hiring", "security_hiring", "enterprise_sales_hiring"):
        r = res.get(dim) or {}
        if r.get("value") is True and r.get("roles"):
            ev[dim]["roles"] = sorted(set(ev[dim]["roles"]) | set(r["roles"]))[:10]
        set_bool(ev[dim], r.get("value"), r.get("evidence"), url)
    r = res.get("jd_compliance") or {}
    if r.get("value") is True:
        set_bool(ev["jd_compliance"], True, r.get("evidence"), url)
    c = res.get("compliance") or {}
    if c.get("status") in ("certified", "in_progress", "not_mentioned"):
        merge_compliance(ev, c["status"], c.get("frameworks") or [], c.get("evidence"), url,
                         provider=c.get("trust_center_provider"))
    r = res.get("regulated_data") or {}
    if r.get("areas"):
        add_regulated(ev, [a for a in r["areas"] if a in rubric.REGULATED], r.get("evidence"), url)
    if res.get("is_compliance_vendor") is True:
        ev["_competitor"] = "sells compliance automation"
    if res.get("one_liner") and not ev["_one_liner"]:
        ev["_one_liner"] = str(res["one_liner"])[:140]
    for p in res.get("people") or []:
        if isinstance(p, dict) and p.get("name") and not any(x["name"] == p["name"] for x in ev["_people"]):
            ev["_people"].append({"name": p["name"], "title": p.get("title", ""), "url": url})


# --- qualify ------------------------------------------------------------------
def qualify(ev: dict) -> tuple[str, str]:
    """Returns (decision, detail). decision: not_a_fit | enough | needs_more."""
    dq = rubric.disqualifier(ev)
    if dq:
        return "not_a_fit", dq
    missing = missing_signals(ev)
    if not missing:
        return "enough", "all signals assessed"
    return "needs_more", ", ".join(missing)


def missing_signals(ev: dict) -> list[str]:
    checked = set(ev["_checked"])
    missing = []
    if ev["b2b_software"]["value"] is None:
        missing.append("b2b_software")
    if ev["enterprise_focus"]["value"] is None:
        missing.append("enterprise_focus")
    if ev["compliance"]["value"] in (None, "not_mentioned") and not ({"security", "security_absent"} & checked):
        missing.append("compliance")
    hiring_known = ev["compliance_hiring"]["value"] is True or ({"careers", "ats", "careers_absent"} & checked)
    if not hiring_known:
        missing.append("hiring")
    return missing
