"""Evidence index and the claim check.

Every fact in a draft must trace to a stored evidence quote. The index gives each usable
quote a stable id built from the stored evidence_json, so no migration is needed:

  funding#0                  the funding headline (news article)
  about#0                    the company one-liner (website / LLM)
  <dimension>#<n>            the n-th quote for a signal, e.g. compliance_hiring#0
  <dimension>#roles          the matching job titles for a hiring signal
  compliance#status          the compliance status + frameworks
  regulated_data#areas       the regulated-data areas
  contact#0                  the POC's name and title
  sprinto#<n>                an approved fact about Sprinto (settings.SPRINTO_FACTS)

Only signals that came out positive are indexed: a quote proving a negative
("4 open roles checked, none matching") must never become a claim."""
from __future__ import annotations

import re

from . import settings

STOP = set("""a an and are as at be been by for from has have i in is it its of on or our that the their this to was
we were will with you your yours they them he she his her not no yes can could would should just more most very
about into over than then so if but also any all each per via""".split())

LABELS = {
    "funding": "Funding news", "about": "What they do", "contact": "Point of contact", "sprinto": "Sprinto fact",
    "compliance_hiring": "Hiring for compliance / GRC", "jd_compliance": "Job post mentions an audit",
    "compliance": "Compliance status", "security_hiring": "Hiring security / IT",
    "enterprise_focus": "Sells to enterprise", "enterprise_sales_hiring": "Hiring enterprise sales",
    "regulated_data": "Handles regulated data", "funding_stage": "Funding stage", "b2b_software": "B2B software",
    "company_size": "Company size",
}


# Connective words that carry no checkable fact ("as you scale your platform").
GENERIC = set("""scale scaling grow growing growth team teams customer customers client clients platform product
products roles role work working help company business new now today recently noticed saw read see looks like
seems hiring after since following serve serves serving offer offers offering provide provides providing support
supports supporting""".split()) - {"hiring"}   # D112: connectives the evals showed failing true claims


# Money amounts are written many ways ("$25M", "$25 mn", "25 million"). Spell the unit out
# so a claim and its quote compare as the same words. Needs a digit right before the unit,
# and a number that is not glued to a letter, so "Series B" and "B2B" are left alone.
_AMOUNT = re.compile(r"(?<![a-z])(\d[\d,.]*?)\s*(mn|mln|million|m|bn|billion|b|k|thousand)\b")
_UNIT = {"mn": "million", "mln": "million", "m": "million", "million": "million",
         "bn": "billion", "b": "billion", "billion": "billion", "k": "thousand", "thousand": "thousand"}


def normalize_amounts(text: str) -> str:
    return _AMOUNT.sub(lambda m: f"{m.group(1)} {_UNIT[m.group(2)]}", (text or "").lower())


def words(text: str) -> set[str]:
    toks = re.findall(r"[a-z0-9]+", normalize_amounts(text))
    return {t for t in toks if (len(t) > 1 or t.isdigit()) and t not in STOP}


def _same_stem(w: str, pool: set[str]) -> bool:
    """'extension' ~ 'extends', 'raised' ~ 'raises' (D112): a light stem match on the first 5 letters of
    words of 5+ letters. Numbers never stem-match; they are checked on their own below."""
    if len(w) < 5 or w.isdigit():
        return False
    return any(len(q) >= 5 and not q.isdigit() and q[:5] == w[:5] for q in pool)


def _positive(v: dict) -> bool:
    val = v.get("value")
    if val in (None, False, "", "none", "not_mentioned", "unknown"):
        return False
    return True


def build_index(company: dict, contact: dict | None = None) -> dict[str, dict]:
    idx: dict[str, dict] = {}

    def add(i, kind, dim, text, url):
        if text and str(text).strip():
            idx[i] = {"id": i, "kind": kind, "dim": dim, "label": LABELS.get(dim, dim),
                      "text": str(text).strip(), "url": url or ""}

    add("funding#0", "prospect", "funding", company.get("headline"), company.get("source_url"))
    add("about#0", "prospect", "about", company.get("one_liner"), company.get("website"))
    for dim, v in (company.get("evidence") or {}).items():
        if dim.startswith("_") or not isinstance(v, dict) or not _positive(v):
            continue
        quotes = v.get("evidence") or []
        first_url = next((q.get("url") for q in quotes if q.get("url")), company.get("website"))
        for n, q in enumerate(quotes):
            add(f"{dim}#{n}", "prospect", dim, q.get("text"), q.get("url"))
        if v.get("roles"):
            add(f"{dim}#roles", "prospect", dim, "Open roles: " + "; ".join(v["roles"]), first_url)
        if dim == "compliance" and v.get("frameworks"):
            state = {"in_progress": "working toward", "certified": "certified for"}.get(v.get("value"), str(v.get("value")))
            add("compliance#status", "prospect", dim, f"{company.get('name')} is {state} {', '.join(v['frameworks'])}",
                first_url)
        if dim == "regulated_data" and v.get("areas"):
            add("regulated_data#areas", "prospect", dim, "Handles: " + ", ".join(v["areas"]), first_url)
    if contact and contact.get("name"):
        add("contact#0", "contact", "contact", f"{contact['name']}, {contact.get('title') or ''}".strip(", "),
            contact.get("source_url") or contact.get("linkedin"))
    for n, fact in enumerate(settings.SPRINTO_FACTS):
        add(f"sprinto#{n}", "sprinto", "sprinto", fact, "")
    return idx


NUMBER = re.compile(r"\d[\d,.]*")


def _numbers(text: str) -> set[str]:
    return {n.rstrip(".,").replace(",", "") for n in NUMBER.findall(text or "")}


def check(subject: str, body: str, claims: list[dict], index: dict[str, dict], extra_allowed: str = "",
          company_name: str = "") -> dict:
    """Returns {"ok", "claims": annotated claims, "problems": [...]}. Enforced in code, not in the prompt."""
    problems, out = [], []
    for c in claims or []:
        c = {"text": str(c.get("text") or "").strip(), "evidence_id": str(c.get("evidence_id") or "").strip()}
        ev = index.get(c["evidence_id"])
        if not ev:
            c.update(ok=False, problem="cites evidence that does not exist")
        else:
            # The claim's content words must come from its quote, or restate the signal it belongs to
            # (its label, e.g. "Hiring for compliance / GRC") about this company. Anything else
            # (a new fact) fails. Numbers are checked separately below.
            cw = words(c["text"]) - GENERIC
            qw = words(ev["text"])
            topic = words(ev["label"]) | words(company_name)
            covered = {w for w in cw if w in qw or w in topic or _same_stem(w, qw)}
            ok = bool(cw) and len(covered) / len(cw) >= 0.6 and (bool(cw & qw) or covered == cw)
            c.update(ok=ok, quote=ev["text"], url=ev["url"], label=ev["label"], kind=ev["kind"],
                     problem=None if ok else "claim does not match its quote")
        if not c["ok"]:
            problems.append(f"Claim not backed by evidence: “{c['text'][:80]}” ({c['problem']})")
        out.append(c)
    if not any(c.get("ok") and c.get("kind") == "prospect" for c in out):
        problems.append("No claim about the prospect is backed by saved evidence")
    # Numbers are the riskiest invented facts: every number in the email must appear in the evidence.
    haystack = " ".join(e["text"] for e in index.values()) + " " + extra_allowed
    allowed = _numbers(haystack)
    for n in sorted(_numbers(subject + "\n" + body) - allowed):
        problems.append(f"The number “{n}” does not appear in any saved evidence")
    return {"ok": not problems, "claims": out, "problems": problems}
