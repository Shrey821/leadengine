"""Sprinto's ICP rubric: role taxonomies, disqualifiers and the 100-point score.

Everything the engine judges a company on is defined here, and the dashboard's Rubric tab
renders RUBRIC directly, so what you read there is exactly what the code does."""
from __future__ import annotations

import re

from . import config

# --- Role taxonomies (job titles) --------------------------------------------------
# The strongest buying signal: someone is being hired to own compliance.
COMPLIANCE_ROLE = re.compile(
    r"(compliance|\bgrc\b|governance,? risk|risk (and|&) compliance|it audit|internal audit|"
    r"privacy (officer|manager|lead|counsel|analyst)|data protection|\bdpo\b|regulatory (affairs|compliance)|"
    r"security assurance|trust (and|&) assurance|third[- ]party risk|vendor risk)", re.I)
SECURITY_ROLE = re.compile(
    r"(\bciso\b|chief (information )?security|security (engineer|officer|manager|lead|analyst|architect|operations)|"
    r"head of security|director,? (of )?security|infosec|information security|appsec|application security|"
    r"devsecops|cloud security|\bsoc analyst|it (manager|administrator|admin|operations|support engineer)|"
    r"systems administrator)", re.I)
ENT_SALES_ROLE = re.compile(
    r"(enterprise (account|sales|ae|business)|account executive|strategic accounts?|sales director|"
    r"head of sales|vp,? (of )?sales|solutions? engineer|sales engineer|named accounts)", re.I)
# Things a job description says when the company is about to go through an audit.
JD_COMPLIANCE = re.compile(
    r"(soc ?2|iso[ /-]?27001|iso[ /-]?42001|hipaa|pci[- ]?dss|gdpr|fedramp|security questionnaires?|"
    r"vendor security reviews?|audit readiness|compliance (program|framework)s?|"
    r"(lead|own|drive|run) (our|the) (\w+ )?(audit|certification))", re.I)

# --- Regulated data: why a buyer's security team will ask hard questions ---------------
REGULATED = {
    "Healthcare (HIPAA)": r"\b(hipaa|phi\b|patient|clinical|healthcare|health system|ehr|emr|telehealth)",
    "Financial services": r"\b(payments?|banking|lending|fintech|pci|card ?holder|accounts payable|treasury|"
                          r"insurance|insurtech|claims|underwriting|wealth)",
    "HR & employee data": r"\b(payroll|hris|employee data|background checks?|recruiting data|benefits administration)",
    "Public sector": r"\b(government|public sector|fedramp|federal agencies|state and local)",
    "Personal data at scale": r"\b(personal data|pii\b|consumer data|customer data platform|identity verification|kyc)",
}

# --- Disqualifiers ----------------------------------------------------------------
COMPETITORS = ["vanta", "drata", "secureframe", "thoropass", "scytale", "hyperproof", "laika", "strike graph",
               "anecdotes", "scrut", "delve", "comp ai", "auditboard", "tugboat logic", "a-lign", "sprinto"]
COMPLIANCE_VENDOR_TEXT = re.compile(
    r"(compliance automation (platform|software)|automate (your )?(soc ?2|iso ?27001|compliance)|"
    r"get (soc ?2|iso ?27001) (compliant|certified) in (weeks|days))", re.I)
TRUST_PROVIDERS = {
    "Sprinto": r"sprinto", "Vanta": r"vanta", "Drata": r"drata", "Secureframe": r"secureframe",
    "SafeBase": r"safebase", "Whistic": r"whistic", "Conveyor": r"conveyor", "Thoropass": r"thoropass",
}

# --- The 100-point score ---------------------------------------------------------------
RUBRIC = [
    {"group": "Compliance trigger", "items": [
        {"key": "compliance_hiring", "points": 20, "label": "Hiring for compliance / GRC",
         "how": "Open roles like Compliance Manager, GRC Analyst, Risk & Compliance, Security Assurance, "
                "Privacy Officer, IT Audit. Found on the careers page, Greenhouse/Lever/Ashby/Workable, "
                "and Indeed / LinkedIn Jobs / Wellfound via search."},
        {"key": "jd_compliance", "points": 8, "label": "Job posts mention an audit",
         "how": "Any job description mentions SOC 2, ISO 27001, HIPAA, PCI DSS, security questionnaires "
                "or 'lead our audit'."},
        {"key": "compliance_gap", "points": 12, "label": "Compliance gap",
         "how": "Certification in progress = 12 · none shown while selling to enterprise = 11 · none shown = 7 · "
                "one framework = 5 (room to add more) · several frameworks = 2. Uses a competitor = 2."},
    ]},
    {"group": "Security maturity", "items": [
        {"key": "security_hiring", "points": 8, "label": "Hiring security / IT roles",
         "how": "CISO, security engineer, IT manager, DevSecOps and similar roles are open."},
    ]},
    {"group": "Enterprise pull", "items": [
        {"key": "enterprise_focus", "points": 12, "label": "Sells to enterprise",
         "how": "Enterprise plan, SSO/SAML, SLAs, audit logs, 'contact sales', security reviews, big-name logos."},
        {"key": "enterprise_sales_hiring", "points": 8, "label": "Hiring enterprise sales",
         "how": "Enterprise AEs, strategic account managers, solutions engineers. Enterprise deals bring "
                "security questionnaires."},
    ]},
    {"group": "Regulated data", "items": [
        {"key": "regulated_data", "points": 10, "label": "Handles regulated data",
         "how": "Health, financial, HR/payroll, public-sector or large-scale personal data. 10 for one area, "
                "or for HIPAA/PCI wording."},
    ]},
    {"group": "Firmographics", "items": [
        {"key": "funding_stage", "points": 10, "label": "Series A–C",
         "how": "From the funding news. Rounds outside A–C never reach scoring."},
        {"key": "b2b_software", "points": 6, "label": "B2B software",
         "how": "Sells software/SaaS/APIs to businesses (site copy, G2 listing)."},
        {"key": "company_size", "points": 6, "label": "20–500 employees",
         "how": "From Wellfound/LinkedIn. 20–500 = 6 · 501–1,000 = 3 · under 20 = 2 · unknown but 5+ open roles = 4."},
    ]},
]
WEIGHTS = {i["key"]: i["points"] for g in RUBRIC for i in g["items"]}
assert sum(WEIGHTS.values()) == 100, "rubric must add up to 100"

TIERS = [(70, "Hot"), (50, "Warm"), (0, "Cold")]

DISQUALIFIERS = [
    "Not B2B software (consumer product, marketplace, hardware)",
    "Is a compliance-automation vendor (competitor)",
    "Already a Sprinto customer (trust center powered by Sprinto)",
    "Funding stage outside Series A–C (filtered at Stage 1)",
]

# --- POC rubric (role hierarchy) -----------------------------------------------------
POC_TIERS = [
    (1, "Compliance leader", re.compile(
        r"(chief compliance officer|\bcco\b|head of (compliance|grc|risk)|(vp|vice president|director)\b.{0,20}"
        r"(compliance|grc|risk)|compliance (lead|manager|officer)|grc (lead|manager)|privacy officer|\bdpo\b)", re.I)),
    (2, "Security leader", re.compile(
        r"(chief information security officer|\bciso\b|chief security officer|security officer|"
        r"head of (information )?security|(vp|vice president|director)\b.{0,20}security|security (lead|manager))", re.I)),
    (3, "CTO", re.compile(r"(chief technology officer|\bcto\b|(vp|vice president|head) of engineering)", re.I)),
    (4, "CEO", re.compile(r"(chief executive officer|\bceo\b|co-?founder|\bfounder\b)", re.I)),
]
POC_RUBRIC_TEXT = ("Chief Compliance Officer / Head of Compliance → Security Officer / Head of Security / CISO "
                   "→ CTO → CEO")


def poc_tier(title: str) -> tuple[int, str] | None:
    for tier, label, pat in POC_TIERS:
        if title and pat.search(title):
            return tier, label
    return None


# --- Scoring ---------------------------------------------------------------------------
def score(ev: dict) -> dict:
    W = WEIGHTS
    b: dict[str, dict] = {}

    def yes(key: str, value_label: str | None = None):
        v = ev[key]["value"]
        b[key] = _row(W[key] if v is True else 0, W[key],
                      value_label or {True: "yes", False: "no", None: "unknown"}[v], v is not None)

    stage = ev["funding_stage"]["value"]
    b["funding_stage"] = _row(W["funding_stage"] if stage in config.TARGET_STAGES else 0, W["funding_stage"],
                              stage or "unknown", stage is not None)
    yes("b2b_software")
    yes("enterprise_focus")
    roles = ev["compliance_hiring"].get("roles") or []
    yes("compliance_hiring", ("yes: " + "; ".join(roles[:2])) if roles and ev["compliance_hiring"]["value"] else None)
    yes("jd_compliance")
    yes("security_hiring")
    yes("enterprise_sales_hiring")

    c = ev["compliance"]
    status, fw, provider = c["value"], c["frameworks"], c.get("provider")
    full = W["compliance_gap"]
    if provider and provider != "Sprinto" and status == "certified":
        pts, why = 2, f"certified, uses {provider}"
    elif status == "in_progress":
        pts, why = full, f"working toward {', '.join(fw) or 'a certification'}"
    elif status == "not_mentioned":
        pts, why = (11, "none shown, sells to enterprise") if ev["enterprise_focus"]["value"] else (7, "none shown")
    elif status == "certified":
        pts, why = (5, f"has {fw[0]}; room for more") if len(fw) <= 1 else (2, f"has {', '.join(fw[:3])}")
    else:
        pts, why = 0, "unknown"
    b["compliance_gap"] = _row(pts, full, why, status is not None)

    reg = ev["regulated_data"]
    areas = reg.get("areas") or []
    b["regulated_data"] = _row(W["regulated_data"] if areas else 0, W["regulated_data"],
                               ", ".join(areas) if areas else ("none" if reg["value"] is False else "unknown"),
                               reg["value"] is not None)

    size = ev["company_size"]
    lo = size.get("min")
    if lo is not None:
        pts = 6 if 20 <= lo <= 500 else (3 if lo <= 1000 else 0) if lo >= 20 else 2
        b["company_size"] = _row(pts, W["company_size"], size.get("value") or f"{lo}+", True)
    elif (ev.get("_open_roles") or 0) >= 5:
        b["company_size"] = _row(4, W["company_size"], f"unknown; {ev['_open_roles']} open roles", True)
    else:
        b["company_size"] = _row(0, W["company_size"], "unknown", False)

    total = sum(r["points"] for r in b.values())
    known = sum(1 for r in b.values() if r["known"])
    tier = next(name for cutoff, name in TIERS if total >= cutoff)
    return {"score": total, "tier": tier, "confidence": round(known / len(b), 2), "breakdown": b,
            "reasons": top_reasons(b)}


def _row(points: int, max_points: int, value: str, known: bool) -> dict:
    return {"points": points, "max": max_points, "value": value, "known": known}


LABELS = {i["key"]: i["label"] for g in RUBRIC for i in g["items"]}


def top_reasons(b: dict, n: int = 3) -> list[str]:
    """The strongest signals, as short phrases for the dashboard."""
    ranked = sorted((r for r in b.items() if r[1]["points"] > 0 and r[0] not in ("funding_stage", "b2b_software")),
                    key=lambda kv: kv[1]["points"] / kv[1]["max"] * 100 + kv[1]["max"], reverse=True)
    out = []
    for key, r in ranked[:n]:
        v = r["value"] or ""
        if v.startswith("yes: "):
            v = v[5:]
        if len(v) > 48:
            v = v[:46].rstrip(" ;,(") + "…"
        out.append(LABELS[key] if v in ("yes", "") else f"{LABELS[key]}: {v}")
    return out


def disqualifier(ev: dict) -> str | None:
    if ev["b2b_software"]["value"] is False:
        return "Not B2B software"
    if ev.get("_competitor"):
        return f"Compliance-automation vendor ({ev['_competitor']})"
    if ev["compliance"].get("provider") == "Sprinto":
        return "Already a Sprinto customer"
    return None
