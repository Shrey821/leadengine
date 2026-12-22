"""Disagreement score: how much the human disagreed with an AI draft, 0 (sent as drafted) to 100 (rewrote it).

Two parts, combined with the weights in settings (DISAGREE_W_*):
  structural  from the diffs: share of words changed, share of lines changed, subject changed
  judged      an LLM reads the AI draft and the sent email and rates the disagreement in substance
              (tone, claims, structure...), with categories and one reason per change.
              Without an LLM key (or DISAGREE_LLM=off) a rule-based judge gives categories and reasons
              and the score uses the structural part only.

Every sent email gets a score (stored in email_memory with the company profile), and so does every
shadow draft. The goal of the learning loop is to bring this number down over time."""
from __future__ import annotations

import difflib
import re
import statistics

from .. import ai
from . import settings

CATEGORIES = ("opener", "length", "subject", "sprinto_pitch", "claims", "personalization", "tone", "structure",
              "cta", "signoff", "other")

JUDGE_PROMPT = """TASK: disagreement
A salesperson edited an AI-written cold email before sending it. Rate how much they DISAGREED with the AI draft,
in substance, from 0 (sent as drafted, or only typo fixes) to 100 (threw it away and wrote a different email).
Diff stats for reference: {stats}.

Categories you may use: {cats}.

AI DRAFT:
{before}

WHAT THEY SENT:
{after}

Return JSON {{"score": <0-100>, "categories": ["<category>", ...],
"reasons": ["<one short line per change, general enough to apply to other companies>", ...],
"summary": "<max 12 words, lowercase, semicolon-separated>"}}"""


# --- diffs ------------------------------------------------------------------------------------
def _split(text: str) -> tuple[str, str]:
    text = (text or "").strip()
    if text.lower().startswith("subject:"):
        first, _, rest = text.partition("\n")
        return first[8:].strip(), rest.strip()
    return "", text


def _lines(text: str) -> list[str]:
    return [re.sub(r"\s+", " ", l).strip() for l in (text or "").splitlines() if l.strip()]


def _diff_counts(a: list[str], b: list[str]) -> tuple[int, int, float]:
    """(added, removed, change ratio 0-1) between two token lists."""
    if not a and not b:
        return 0, 0, 0.0
    sm = difflib.SequenceMatcher(None, a, b, autojunk=False)
    added = removed = 0
    for op, i1, i2, j1, j2 in sm.get_opcodes():
        if op in ("replace", "delete"):
            removed += i2 - i1
        if op in ("replace", "insert"):
            added += j2 - j1
    return added, removed, round(1 - sm.ratio(), 3)


def measure(before: str, after: str) -> dict:
    """Word and line diff stats between the AI draft and what was sent ('Subject: ...' + body)."""
    sb, bb = _split(before)
    sa, ba = _split(after)
    wa, wr, w_ratio = _diff_counts(re.findall(r"\S+", before or ""), re.findall(r"\S+", after or ""))
    la, lr, l_ratio = _diff_counts(_lines(bb), _lines(ba))
    return {"words_before": len(re.findall(r"\S+", bb)), "words_after": len(re.findall(r"\S+", ba)),
            "words_added": wa, "words_removed": wr, "word_ratio": w_ratio,
            "lines_before": len(_lines(bb)), "lines_after": len(_lines(ba)),
            "lines_added": la, "lines_removed": lr, "line_ratio": l_ratio,
            "subject_changed": int(sb.strip().lower() != sa.strip().lower())}


def structural(m: dict) -> float:
    w = (settings.DISAGREE_W_WORDS, settings.DISAGREE_W_LINES, settings.DISAGREE_W_SUBJECT)
    v = (m["word_ratio"], m["line_ratio"], m["subject_changed"])
    return round(100 * sum(a * b for a, b in zip(w, v)) / max(sum(w), 1e-9), 1)


def severity(score: float | None) -> str:
    if score is None:
        return "unknown"
    return "none" if score < 5 else "low" if score < 20 else "medium" if score < 45 else "high"


# --- judges -----------------------------------------------------------------------------------
OPENER = re.compile(r"^(hope|i hope|trust|happy|hi there,? hope|hey there,? hope)\b.*(well|great|good|week|day)", re.I)
PITCH = re.compile(r"\b(we work with|teams like|companies like|trusted by|leading|hundreds of)\b", re.I)


def rule_judge(before: str, after: str, m: dict | None = None) -> dict:
    """Categories and reasons without an LLM. No score of its own: the structural score stands."""
    m = m or measure(before, after)
    if m["word_ratio"] == 0:
        return {"score": None, "categories": [], "reasons": [], "summary": "sent as drafted", "judge": "rules"}
    sb, bb = _split(before)
    sa, ba = _split(after)
    lb, la = _lines(bb), _lines(ba)
    cats, reasons = [], []

    def add(cat, reason):
        if cat not in cats:
            cats.append(cat)
        reasons.append(reason)

    if any(OPENER.search(l) for l in lb) and not any(OPENER.search(l) for l in la):
        add("opener", "removed small-talk opener")
    removed = [l for l in lb if l not in la and not difflib.get_close_matches(l, la, n=1, cutoff=0.6)]
    added = [l for l in la if l not in lb and not difflib.get_close_matches(l, lb, n=1, cutoff=0.6)]
    if any(PITCH.search(l) for l in removed):
        add("sprinto_pitch", "cut the generic Sprinto paragraph")
    if m["subject_changed"]:
        add("subject", "rewrote the subject" + (" shorter" if len(sa) < len(sb) else ""))
    if m["words_after"] < m["words_before"] * 0.85:
        add("length", f"shorter ({m['words_before']} → {m['words_after']} words)")
    elif m["words_after"] > m["words_before"] * 1.15:
        add("length", f"longer ({m['words_before']} → {m['words_after']} words)")
    if lb and la and lb[-1] != la[-1] and len(la[-1].split()) <= 4:
        add("signoff", f"changed the sign-off to “{la[-1][:30]}”")
    if before.count("?") > 1 and after.count("?") <= 1:
        add("cta", "one ask only")
    kept_b = [l for l in lb if l in la]
    kept_a = [l for l in la if l in lb]
    if len(kept_b) > 1 and kept_b != kept_a:
        add("structure", "reordered the paragraphs")
    if added and not any(PITCH.search(l) for l in added):
        new_lines = [l for l in added if len(l.split()) > 4 and l != (la[-1] if la else "")]
        if new_lines:
            add("personalization", "added or rewrote a line about the prospect")
    if not cats:
        add("other", "small wording changes")
    return {"score": None, "categories": cats, "reasons": reasons, "summary": "; ".join(reasons[:4]),
            "judge": "rules"}


def llm_judge(before: str, after: str, m: dict, log=print) -> dict | None:
    stats = (f"{m['words_added']} words added, {m['words_removed']} removed, {m['lines_added']} lines added, "
             f"{m['lines_removed']} removed, subject {'changed' if m['subject_changed'] else 'kept'}")
    res = ai.ask_json(JUDGE_PROMPT.format(stats=stats, cats=", ".join(CATEGORIES), before=before[:3000],
                                          after=after[:3000]), log=log, retries=1)
    if not isinstance(res, dict):
        return None
    try:
        score = max(0.0, min(100.0, float(res.get("score"))))
    except (TypeError, ValueError):
        return None
    cats = [c for c in (res.get("categories") or []) if isinstance(c, str) and c in CATEGORIES]
    reasons = [str(r).strip()[:140] for r in (res.get("reasons") or []) if str(r).strip()][:6]
    return {"score": score, "categories": cats, "reasons": reasons,
            "summary": str(res.get("summary") or "").strip()[:160] or "; ".join(reasons[:3]), "judge": "llm"}


def score(before: str, after: str, *, use_llm: bool | None = None, log=print) -> dict:
    """The full disagreement record for one edit."""
    m = measure(before, after)
    s_struct = structural(m)
    use_llm = settings.DISAGREE_LLM if use_llm is None else use_llm
    j = None
    if m["word_ratio"] > 0 and use_llm and ai.enabled():
        j = llm_judge(before, after, m, log=log)
    if j is None:
        j = rule_judge(before, after, m)
    if m["word_ratio"] == 0:
        final = 0.0
    elif j["score"] is None:
        final = s_struct
    else:
        ws = settings.DISAGREE_W_WORDS + settings.DISAGREE_W_LINES + settings.DISAGREE_W_SUBJECT
        wl = settings.DISAGREE_W_LLM
        final = round((s_struct * ws + j["score"] * wl) / max(ws + wl, 1e-9), 1)
    return {**m, "structural": s_struct, "llm_score": j["score"], "categories": j["categories"],
            "reasons": j["reasons"], "summary": j["summary"], "judge": j["judge"], "score": final,
            "severity": severity(final)}


# --- trend --------------------------------------------------------------------------------------
def trend(rows: list[dict], window: int = 5) -> dict:
    """rows oldest first, each with 'score'. Rolling mean, first vs last third, and the direction."""
    scores = [r["score"] for r in rows if r.get("score") is not None]
    rolling = [round(statistics.mean(scores[max(0, i - window + 1):i + 1]), 1) for i in range(len(scores))]
    if len(scores) < 6:
        return {"n": len(scores), "rolling": rolling, "first": None, "last": None, "direction": "not enough data"}
    third = len(scores) // 3
    first, last = statistics.mean(scores[:third]), statistics.mean(scores[-third:])
    direction = "falling" if last < first - 2 else "rising" if last > first + 2 else "flat"
    return {"n": len(scores), "rolling": rolling, "first": round(first, 1), "last": round(last, 1),
            "direction": direction}


from .. import costs as _costs  # noqa: E402
llm_judge = _costs.tagged("learning from edits")(llm_judge)
