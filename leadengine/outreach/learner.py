"""Phase 3 learning: capture each human edit, retrieve good past emails, distil style rules.

No fine-tuning: at most ~10 emails a day is far too little. Instead the drafter gets
(1) the k most similar emails the human actually sent, as few-shot examples, and
(2) short style rules distilled from edit summaries, used only after the human approves them.
Every step works without an LLM (rule-based fallbacks)."""
from __future__ import annotations

import difflib
import json
import re

from .. import ai, db
from . import settings, store


# --- capture --------------------------------------------------------------------------
def _tokens(text: str) -> list[str]:
    return re.findall(r"\S+", text or "")


def edit_ratio(before: str, after: str) -> float:
    """0 = sent unchanged, 1 = completely rewritten (word-level)."""
    if not before and not after:
        return 0.0
    return round(1 - difflib.SequenceMatcher(None, _tokens(before), _tokens(after), autojunk=False).ratio(), 3)


def similarity(a: str, b: str) -> float:
    return round(1 - edit_ratio(a, b), 3)


def as_text(subject: str, body: str) -> str:
    return f"Subject: {subject}\n\n{body}".strip()


def _paragraphs(text: str) -> list[str]:
    return [p.strip() for p in re.split(r"\n\s*\n", text or "") if p.strip()]


OPENER = re.compile(r"^(hope|i hope|trust|happy|hi there,? hope|hey there,? hope)\b.*(well|great|good|week|day)", re.I)


def rule_summary(before: str, after: str) -> str:
    """One-line description of a human edit, without an LLM."""
    if edit_ratio(before, after) == 0:
        return "sent as drafted"
    notes = []
    b_lines = [l.strip() for l in before.splitlines() if l.strip()]
    a_lines = [l.strip() for l in after.splitlines() if l.strip()]
    if any(OPENER.search(l) for l in b_lines) and not any(OPENER.search(l) for l in a_lines):
        notes.append("removed small-talk opener")
    bp, ap = _paragraphs(before), _paragraphs(after)
    removed = [p for p in bp if p not in ap and not difflib.get_close_matches(p, ap, n=1, cutoff=0.6)]
    if any(re.search(r"\b(we work with|teams like|companies like|leading|trusted by)\b", p, re.I) for p in removed):
        notes.append("cut the generic Sprinto paragraph")
    sb = next((l for l in b_lines if l.lower().startswith("subject:")), "")
    sa = next((l for l in a_lines if l.lower().startswith("subject:")), "")
    if sb and sa and sb != sa:
        notes.append("rewrote the subject" + (" shorter" if len(sa) < len(sb) else ""))
    wb, wa = len(_tokens(before)), len(_tokens(after))
    if wa < wb * 0.85:
        notes.append(f"shorter ({wb} → {wa} words)")
    elif wa > wb * 1.15:
        notes.append(f"longer ({wb} → {wa} words)")
    if before.count("?") > 1 and after.count("?") <= 1:
        notes.append("one ask only")
    return "; ".join(notes) or "small wording changes"


EDIT_PROMPT = """TASK: edit_summary
A salesperson edited an AI-written cold email before sending it. Describe what they changed in ONE short line
(max 12 words, lowercase, semicolon-separated points), e.g. "removed flattery opener; shorter; one ask".
Describe style changes, not the specific company.

AI DRAFT:
{before}

WHAT THEY SENT:
{after}

Return JSON {{"summary": "..."}}"""


def summarize_edit(before: str, after: str, log=print) -> str:
    if edit_ratio(before, after) == 0:
        return "sent as drafted"
    res = ai.ask_json(EDIT_PROMPT.format(before=before[:3000], after=after[:3000]), log=log, retries=1)
    s = (res or {}).get("summary") if isinstance(res, dict) else None
    return (str(s).strip()[:160] if s else "") or rule_summary(before, after)


# --- style rules ----------------------------------------------------------------------
RULE_MAP = {
    "removed small-talk opener": "Skip small-talk openers; start with the reason for writing.",
    "flattery": "No flattery or compliments in the first line.",
    "cut the generic sprinto paragraph": "Drop the generic paragraph about Sprinto; one sentence on Sprinto is enough.",
    "shorter": "Keep the body under 90 words.",
    "one ask": "End with exactly one question.",
    "rewrote the subject shorter": "Keep subject lines under 6 words.",
}

RULES_PROMPT = """TASK: style_rules
These one-line notes describe how a salesperson edited AI-written cold emails before sending them:
{summaries}

Existing rules (do not repeat): {existing}

Propose at most 3 NEW short, general writing rules (max 14 words each) that would have made the AI draft
need fewer edits. Only propose a rule if at least two notes support it.
Return JSON {{"rules": [{{"rule": "...", "support": ["<note>", ...]}}]}}"""


def _rule_fallback(summaries: list[str]) -> list[dict]:
    out = []
    for key, rule in RULE_MAP.items():
        support = [s for s in summaries if key in s.lower()]
        if len(support) >= 2:
            out.append({"rule": rule, "support": support[:5]})
    return out


def propose_rules(log=print) -> list[int]:
    """Distil new style rules from recent edit summaries. They start as 'proposed':
    the human approves or rejects each on the dashboard before the drafter uses it."""
    sends = [s for s in store.list_sends(limit=50, mode="manual", ok_only=True)
             if s.get("edit_summary") and s["edit_summary"] != "sent as drafted"]
    summaries = [s["edit_summary"] for s in sends]
    if len(summaries) < 2:
        return []
    existing = [r["rule"] for r in store.list_rules()]
    res = ai.ask_json(RULES_PROMPT.format(summaries="\n".join(f"- {s}" for s in summaries[:30]),
                                          existing=json.dumps(existing)), log=log, retries=1)
    rules = res.get("rules") if isinstance(res, dict) else None
    if not isinstance(rules, list):
        rules = _rule_fallback(summaries)
    added = []
    for r in rules[:3]:
        text = str((r or {}).get("rule") or "").strip() if isinstance(r, dict) else str(r).strip()
        support = (r.get("support") if isinstance(r, dict) else None) or []
        if text and len(support) >= 2 or (text and not isinstance(r, dict)):
            rid = store.add_rule(text[:140], support[:5])
            if rid:
                added.append(rid)
                store.audit("system", "style rule proposed", rule_id=rid, rule=text, support=support[:5])
    return added


def approved_rules() -> list[dict]:
    return store.list_rules("approved")


# --- retrieval ------------------------------------------------------------------------
# Moved to retrieval.py (hybrid: company metadata + BM25 keywords [+ embeddings], fused with RRF).


# --- after every send ----------------------------------------------------------------
def capture(send_id: int, log=print) -> dict | None:
    """Runs whenever a human (or autopilot) sends, toggle on or off: score the disagreement between the
    AI draft and what was sent, store it with the company profile (the retrieval memory), then look for
    new style rules. Returns the disagreement record."""
    from . import disagreement, retrieval
    s = store.get_send(send_id)
    if not s:
        return None
    before, after = s["ai_text"] or "", s["final_text"] or ""
    d = disagreement.score(before, after, log=log)
    summary = d["summary"] if d["judge"] == "llm" and d["summary"] else summarize_edit(before, after, log=log)
    store.update_send(send_id, edit_summary=summary)
    company = db.get_company(s["company_id"]) or {"name": "", "evidence": {}}
    contact = next((c for c in company.get("contacts") or [] if c["id"] == s["contact_id"]), None) or company.get("poc")
    prof = retrieval.profile(company, contact)
    draft = store.get_draft(s["draft_id"]) or {}
    emb = retrieval.embed([prof["keywords"]]) if settings.EMBED_MODEL else None
    store.save_memory(send_id=send_id, company_id=s["company_id"], send_mode=s["send_mode"], profile=prof,
                      keywords=prof["keywords"], embedding=emb[0] if emb else None, ai_text=before, final_text=after,
                      **{k: d[k] for k in ("words_added", "words_removed", "lines_added", "lines_removed",
                                           "word_ratio", "line_ratio", "subject_changed", "structural", "llm_score",
                                           "categories", "reasons", "judge", "score", "severity")},
                      retrieved=[r["send_id"] for r in (draft.get("gate") or {}).get("retrieval") or []])
    store.audit("system", "edit captured", company_id=s["company_id"], send_id=send_id,
                edit_ratio=s["edit_ratio"], disagreement=d["score"], severity=d["severity"],
                categories=d["categories"], judge=d["judge"], summary=summary)
    if s["send_mode"] == "manual":
        propose_rules(log=log)
    return d


from .. import costs as _costs  # noqa: E402
summarize_edit = _costs.tagged("learning from edits")(summarize_edit)
propose_rules = _costs.tagged("learning from edits")(propose_rules)
