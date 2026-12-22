"""Hybrid retrieval over the emails already sent (RAG for the drafter).

For a new lead, find the past sends to the most similar companies and give the drafter
  (1) what the salesperson actually sent them (style to match), and
  (2) what they corrected in the AI drafts for them (mistakes not to repeat), with the disagreement score.

Retrievers, fused with reciprocal-rank fusion (RRF):
  metadata   funding stage, employee band, regulated-data industry, compliance frameworks, lead signal,
             other signals, POC tier: the "Series B, 51-200 employees, fintech" match
  keywords   BM25 over the company's description, industries, frameworks, open roles
  dense      cosine over embeddings, only when EMBED_MODEL is set (OpenAI-compatible /embeddings)
Then a feedback re-rank: replied emails up, bounced / complained never used.
RETRIEVAL_MODE=simple keeps the old behaviour (POC tier + lead signal only) for comparison."""
from __future__ import annotations

import math
import re
from collections import Counter

from .. import ai, config
from . import grounding, settings, store

SIGNAL_ORDER = ["compliance_hiring", "compliance", "jd_compliance", "security_hiring", "regulated_data",
                "enterprise_focus", "enterprise_sales_hiring", "funding"]
STAGES = {"pre-seed": 0, "seed": 0, "series a": 1, "series b": 2, "series c": 3, "series d": 4, "series e": 4}
NOT_SIGNALS = {"b2b_software", "funding_stage", "company_size"}
RRF_K = 60


# --- company profile ----------------------------------------------------------------------------
def lead_signal(index: dict) -> str:
    dims = {e["dim"] for e in index.values() if e["kind"] == "prospect"}
    return next((s for s in SIGNAL_ORDER if s in dims), "funding")


def stage_rank(stage: str | None) -> int | None:
    s = (stage or "").lower()
    return next((v for k, v in STAGES.items() if k in s), None)


def size_band(n: int | None) -> str | None:
    if not n:
        return None
    return "1–50" if n <= 50 else "51–200" if n <= 200 else "201–500" if n <= 500 else "500+"


def profile(company: dict, contact: dict | None = None) -> dict:
    ev = company.get("evidence") or {}
    pos = {k: v for k, v in ev.items() if not k.startswith("_") and isinstance(v, dict) and grounding._positive(v)}
    size = (ev.get("company_size") or {}).get("min")
    comp = ev.get("compliance") or {}
    roles = [r for v in pos.values() for r in (v.get("roles") or [])]
    index = grounding.build_index(company, contact)
    p = {
        "stage": company.get("funding_stage"), "stage_rank": stage_rank(company.get("funding_stage")),
        "employees": size, "size_band": size_band(size),
        "industries": sorted((ev.get("regulated_data") or {}).get("areas") or []) if "regulated_data" in pos else [],
        "frameworks": sorted(comp.get("frameworks") or []), "compliance": comp.get("value"),
        "signals": sorted(k for k in pos if k not in NOT_SIGNALS),
        "lead_signal": lead_signal(index), "poc_tier": (contact or {}).get("tier"),
    }
    text = " ".join(filter(None, [company.get("one_liner"), company.get("summary"), company.get("headline"),
                                  " ".join(p["industries"]), " ".join(p["frameworks"]), " ".join(roles),
                                  p["stage"] or "", f"{p['size_band']} employees" if p["size_band"] else ""]))
    name_words = grounding.words(company.get("name") or "")
    p["keywords"] = " ".join(sorted(w for w in grounding.words(text) if w not in name_words))
    return p


def describe(p: dict) -> str:
    bits = [p.get("stage"), f"{p['size_band']} employees" if p.get("size_band") else None,
            ", ".join(p.get("industries") or []) or None,
            grounding.LABELS.get(p.get("lead_signal"), p.get("lead_signal"))]
    return " · ".join(b for b in bits if b)


# --- retrievers -----------------------------------------------------------------------------------
def _jaccard(a, b) -> float | None:
    a, b = set(a or []), set(b or [])
    if not a and not b:
        return None
    return len(a & b) / len(a | b)


META_W = {"stage": 0.20, "size": 0.20, "industry": 0.20, "lead": 0.15, "signals": 0.10, "poc": 0.10,
          "frameworks": 0.05}


def metadata_score(q: dict, d: dict) -> tuple[float, list[str]]:
    """0-1 similarity of two company profiles, and the matching features in words."""
    parts, why = {}, []
    if q.get("stage_rank") is not None and d.get("stage_rank") is not None:
        gap = abs(q["stage_rank"] - d["stage_rank"])
        parts["stage"] = 1.0 if gap == 0 else 0.5 if gap == 1 else 0.0
        if gap == 0:
            why.append(d.get("stage") or "same stage")
    if q.get("employees") and d.get("employees"):
        parts["size"] = max(0.0, 1 - abs(math.log10(q["employees"]) - math.log10(d["employees"])))
        if q.get("size_band") == d.get("size_band"):
            why.append(f"{d['size_band']} employees")
    j = _jaccard(q.get("industries"), d.get("industries"))
    if j is not None:
        parts["industry"] = j
        if j > 0:
            why.append(", ".join(sorted(set(q["industries"]) & set(d["industries"]))))
    parts["lead"] = 1.0 if q.get("lead_signal") and q.get("lead_signal") == d.get("lead_signal") else 0.0
    if parts["lead"]:
        why.append("same lead signal")
    j = _jaccard(q.get("signals"), d.get("signals"))
    if j is not None:
        parts["signals"] = j
    if q.get("poc_tier") and d.get("poc_tier"):
        gap = abs(q["poc_tier"] - d["poc_tier"])
        parts["poc"] = 1.0 if gap == 0 else 0.5 if gap == 1 else 0.0
        if gap == 0:
            why.append("same POC role")
    j = _jaccard(q.get("frameworks"), d.get("frameworks"))
    if j is not None:
        parts["frameworks"] = j
    # Unknown features count as half a match, so a sparse profile is not ranked above a full one.
    total = sum(META_W[k] * parts.get(k, 0.25) for k in META_W)
    return round(total, 4), why


def _tok(text: str) -> list[str]:
    return [t for t in re.findall(r"[a-z0-9]+", (text or "").lower()) if len(t) > 1]


def bm25_scores(query: str, docs: list[str], k1: float = 1.5, b: float = 0.75) -> list[float]:
    toks = [_tok(d) for d in docs]
    if not toks:
        return []
    avg = sum(len(t) for t in toks) / len(toks) or 1
    df = Counter(w for t in toks for w in set(t))
    n = len(toks)
    q = set(_tok(query))
    out = []
    for t in toks:
        tf = Counter(t)
        s = 0.0
        for w in q:
            if w in tf:
                idf = math.log(1 + (n - df[w] + 0.5) / (df[w] + 0.5))
                s += idf * tf[w] * (k1 + 1) / (tf[w] + k1 * (1 - b + b * len(t) / avg))
        out.append(round(s, 4))
    return out


_embed_ok = True


def embed(texts: list[str]) -> list[list[float]] | None:
    """Optional dense vectors from an OpenAI-compatible /embeddings endpoint. None when not configured
    or when the endpoint fails (then the other two retrievers carry on)."""
    global _embed_ok
    if not (settings.EMBED_MODEL and _embed_ok and ai.enabled()) or config.DEMO:
        return None
    try:
        r = ai._get_client().post("/embeddings", json={"model": settings.EMBED_MODEL, "input": texts})
        r.raise_for_status()
        return [d["embedding"] for d in sorted(r.json()["data"], key=lambda d: d["index"])]
    except Exception:
        _embed_ok = False
        return None


def _cos(a, b) -> float:
    na, nb = math.sqrt(sum(x * x for x in a)), math.sqrt(sum(x * x for x in b))
    return sum(x * y for x, y in zip(a, b)) / (na * nb) if na and nb else 0.0


def _rrf(rankings: list[list[int]], n: int) -> list[float]:
    fused = [0.0] * n
    for ranking in rankings:
        for pos, i in enumerate(ranking):
            fused[i] += 1 / (RRF_K + pos + 1)
    return fused


# --- main entry point -------------------------------------------------------------------------------
def retrieve(company: dict, contact: dict | None, *, exclude_company: int | None = None, k: int | None = None,
             mode: str | None = None) -> dict:
    """Returns {profile, mode, examples: [...], corrections: [...]} where each item is an email_memory row plus
    rank_score, meta, bm25, dense and 'why' ('disagreement' = the human's disagreement with that AI draft). Examples = what was sent; corrections = what the human changed."""
    k = settings.FEW_SHOT_K if k is None else k
    mode = (mode or settings.RETRIEVAL_MODE).lower()
    q = profile(company, contact)
    pool = [m for m in store.list_memory(limit=2000, usable_only=True)
            if not (exclude_company and m["company_id"] == exclude_company)]
    if not pool or k <= 0:
        return {"profile": q, "mode": mode, "examples": [], "corrections": []}

    if mode == "simple":   # the phase-3 baseline: same POC tier +2, same lead signal +2, replied +1
        scored = []
        for i, m in enumerate(pool):
            p = m["profile"]
            s = (2 if q["poc_tier"] and p.get("poc_tier") == q["poc_tier"] else 0) + \
                (2 if p.get("lead_signal") == q["lead_signal"] else 0) + (1 if m["outcome"] == "replied" else 0)
            scored.append({**m, "disagreement": m["score"], "rank_score": s, "meta": None, "bm25": None,
                           "dense": None, "why": "same POC role / signal"})
        scored.sort(key=lambda x: -x["rank_score"])   # stable: newest first within a tie
        top = scored[:k]
        return {"profile": q, "mode": mode, "examples": top,
                "corrections": [m for m in top if m.get("severity") in ("low", "medium", "high")]
                [:settings.RETRIEVAL_CORRECTIONS]}

    n = len(pool)
    meta = [metadata_score(q, m["profile"]) for m in pool]
    bm = bm25_scores(q["keywords"], [m["keywords"] or "" for m in pool])
    rankings = [sorted(range(n), key=lambda i: -meta[i][0]),
                sorted((i for i in range(n) if bm[i] > 0), key=lambda i: -bm[i])]
    dense = [None] * n
    if settings.EMBED_MODEL and any(m.get("embedding") for m in pool):
        qv = embed([q["keywords"]])
        if qv:
            dense = [round(_cos(qv[0], m["embedding"]), 4) if m.get("embedding") else None for m in pool]
            rankings.append(sorted((i for i in range(n) if dense[i] is not None), key=lambda i: -dense[i]))
    fused = _rrf(rankings, n)
    items = []
    for i, m in enumerate(pool):
        boost = 1.15 if m["outcome"] == "replied" else 1.0
        items.append({**m, "disagreement": m["score"], "rank_score": round(fused[i] * boost * 1000, 2),
                      "meta": meta[i][0], "bm25": bm[i],
                      "dense": dense[i], "why": " · ".join(meta[i][1]) or "keyword match"})
    items.sort(key=lambda x: -x["rank_score"])
    # A neighbour must actually resemble the lead: weak matches would teach the wrong style.
    good = [x for x in items if x["meta"] >= 0.35 or x["bm25"] > 0] or items
    examples = good[:k]
    corrections = [x for x in good[:max(k * 2, settings.RETRIEVAL_CORRECTIONS)]
                   if x.get("severity") in ("low", "medium", "high") and x.get("reasons")]
    return {"profile": q, "mode": mode, "examples": examples, "corrections": corrections[:settings.RETRIEVAL_CORRECTIONS]}


def for_prompt(ret: dict) -> tuple[str, str]:
    """(examples block, corrections block) for the draft prompt."""
    ex = ret["examples"]
    ex_txt = ""
    if ex:
        ex_txt = ("\nEXAMPLES of emails the salesperson actually sent to SIMILAR companies "
                  "(match this style, not these facts):\n" +
                  "\n---\n".join(f"[similar: {e['why']}]\n{(e['final_text'] or '')[:1200]}" for e in ex) + "\n")
    cor = ret["corrections"]
    cor_txt = ""
    if cor:
        cor_txt = ("\nCORRECTIONS the salesperson made to AI drafts for similar companies "
                   "(do not repeat these mistakes):\n" +
                   "\n".join(f"- [{c['why']} · disagreement {round(c['disagreement'] or 0)}/100] "
                             + "; ".join(c["reasons"][:4]) for c in cor) + "\n")
    return ex_txt, cor_txt

