"""LLM wrapper for any OpenAI-compatible chat-completions endpoint (Isoquant by default).

Every call asks for JSON and returns a parsed dict/list, or None on failure."""
from __future__ import annotations

import json
import re
import threading
import time

import httpx

from . import config, fetch

_client: httpx.Client | None = None
_client_lock = threading.Lock()
_thinking_ok = True   # set False if the endpoint rejects the 'thinking' parameter
SYSTEM_JSON = "You are a precise analyst. Reply with valid JSON only."


def enabled() -> bool:
    return config.llm_enabled()


def _get_client() -> httpx.Client:
    global _client
    with _client_lock:   # the dashboard calls the LLM from several threads
        if _client is None:
            _client = httpx.Client(
                base_url=config.LLM_BASE_URL.rstrip("/"),
                headers={"Authorization": f"Bearer {config.LLM_API_KEY}"},
                timeout=120,
                transport=fetch.transport(),   # demo mode answers from the offline sandbox
            )
        return _client


def reset() -> None:
    global _client
    _client = None


def _complete(prompt: str, json_mode: bool, model: str | None = None, system: str | None = None,
              temperature: float = 0.1) -> str:
    body = {
        "model": model or config.LLM_MODEL,
        "messages": [
            {"role": "system", "content": system or SYSTEM_JSON},
            {"role": "user", "content": prompt},
        ],
        "temperature": temperature,
    }
    if json_mode:
        body["response_format"] = {"type": "json_object"}
    global _thinking_ok
    if not config.LLM_THINKING and _thinking_ok:
        # Reasoning models (deepseek-v4.1-flash) otherwise spend thousands of hidden tokens per call,
        # which makes runs slow and can leave the visible answer empty. Extraction doesn't need it.
        body["thinking"] = {"type": "disabled"}
    r = _get_client().post("/chat/completions", json=body)
    if r.status_code >= 400:
        raise RuntimeError(f"HTTP {r.status_code}: {r.text[:300]}")
    # Report gateway hiccups as what they are. A bare r.json() on an empty/HTML body raises
    # "Expecting value: line 1 column 1", which looks like the model's fault when it isn't.
    try:
        data = r.json()
    except ValueError:
        raise RuntimeError(f"gateway returned a non-JSON body (HTTP {r.status_code}, "
                           f"{len(r.content)} bytes): {r.text[:120]!r}") from None
    choice = (data.get("choices") or [{}])[0]
    content = ((choice.get("message") or {}).get("content") or "").strip()
    finish = choice.get("finish_reason")
    if finish == "length":
        raise RuntimeError(f"answer cut off at max_tokens ({len(content)} chars); prompt chunk too large")
    if not content:
        raise RuntimeError(f"empty answer from model (finish_reason={finish}, usage={data.get('usage')})")
    return content


def ask_json(prompt: str, log=print, retries: int = 2, *, model: str | None = None,
             system: str | None = None, temperature: float = 0.1):
    """Parsed JSON answer, or None when no LLM is configured or every attempt failed
    (callers then fall back to rules). `model` overrides LLM_MODEL for this call only,
    e.g. the email drafter's DRAFT_MODEL."""
    global _thinking_ok
    if not enabled():
        return None
    json_mode = True
    for attempt in range(retries + 1):
        try:
            return _parse(_complete(prompt, json_mode, model=model, system=system, temperature=temperature))
        except Exception as e:  # network, quota, bad JSON
            msg = str(e)[:200]
            # Some models reject response_format: retry without it; the prompt already asks for JSON.
            if json_mode and "response_format" in msg:
                json_mode = False
            if _thinking_ok and "thinking" in msg:
                _thinking_ok = False
            if attempt < retries:
                # 429/5xx/gateway trouble needs a real pause; a bad-JSON answer can retry at once.
                transient = "429" in msg or "gateway" in msg or "HTTP 5" in msg or "empty answer" in msg
                wait = 20 if "429" in msg else 8 if transient else 3
                log(f"    LLM error ({msg}); retrying in {wait}s")
                time.sleep(wait)
            else:
                log(f"    LLM failed: {msg}")
    return None


def _parse(text: str):
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()  # reasoning models
    m = re.search(r"```(?:json)?\s*(.*?)```", text, re.S)
    if m:
        text = m.group(1)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        # json_object mode returns an object; the Stage 1 prompt wants a list, so the model
        # may wrap it ({"results": [...]}) or add stray text. Pull out the first JSON value.
        m = re.search(r"[\[{].*[\]}]", text, re.S)
        if not m:
            raise
        return json.loads(m.group(0))


def unwrap_list(res):
    """Stage 1 expects a list; json_object mode can return {"<anything>": [...]}."""
    if isinstance(res, dict):
        lists = [v for v in res.values() if isinstance(v, list)]
        if len(lists) == 1:
            return lists[0]
    return res


# --- prompts ------------------------------------------------------------------
# Each prompt starts with a TASK line; the demo sandbox uses it to know which answer to fake.

STAGE1_PROMPT = """TASK: stage1
You screen startup funding news for Sprinto, which sells compliance automation
(SOC 2, ISO 27001, GDPR, HIPAA) to B2B software companies.

For each headline below, find the company that RAISED money (not the investor).
Return JSON {{"results": [...]}} with one object per headline that announces a funding round:
{{"i": <headline number>,
  "company": "<company name only, without descriptors like 'AI startup'>",
  "stage": "Series A" | "Series B" | "Series C" | "Series D+" | "Seed" | "Other" | null,
  "amount": "<e.g. $25M, or null>",
  "b2b_software": true | false | null,   // true = sells software/SaaS/APIs/platforms to businesses
  "website": "<company's official website if you are confident, else null>",
  "one_liner": "<what they do, max 15 words>"}}
Skip headlines that are not about a specific company raising a round. Do not guess stage if it is not stated.

Headlines:
{headlines}
"""

PAGE_PROMPT = """TASK: page
You are qualifying {company} ({website}) as a lead for Sprinto, a compliance automation
platform (SOC 2, ISO 27001, GDPR, HIPAA). Read this page ({kind}: {url}) and extract evidence.

Return JSON:
{{
 "one_liner": "<what the company sells and to whom, max 15 words, or null>",
 "b2b_software": {{"value": true|false|null, "evidence": "<short exact quote or null>"}},
 "is_compliance_vendor": true|false,   // true only if their PRODUCT is compliance automation (a Sprinto competitor)
 "enterprise_focus": {{"value": true|false|null, "evidence": "..."}},
    // true if they sell to enterprises/mid-market: enterprise plan, SSO/SAML, SLAs, "contact sales",
    // large-company customer logos, security reviews/procurement mentioned
 "compliance": {{"status": "certified"|"in_progress"|"not_mentioned", "frameworks": ["SOC 2", ...],
                "trust_center_provider": "Vanta"|"Drata"|"Secureframe"|"SafeBase"|"Sprinto"|null, "evidence": "..."}},
    // certified = they claim a certification/attestation now; in_progress = working toward one
 "regulated_data": {{"areas": [<any of: "Healthcare (HIPAA)", "Financial services", "HR & employee data",
                     "Public sector", "Personal data at scale">], "evidence": "..."}},
 "compliance_hiring": {{"value": true|false|null, "roles": ["<job titles>"], "evidence": "..."}},
    // true if hiring compliance, GRC, risk, audit, privacy or security-assurance roles. null if no jobs shown.
 "jd_compliance": {{"value": true|null, "evidence": "..."}},
    // true if a job description mentions SOC 2 / ISO 27001 / HIPAA / audits / security questionnaires
 "security_hiring": {{"value": true|false|null, "roles": ["<job titles>"], "evidence": "..."}},
    // true if hiring security or IT roles (CISO, security engineer, IT manager). null if no jobs shown.
 "enterprise_sales_hiring": {{"value": true|false|null, "roles": ["<job titles>"], "evidence": "..."}},
    // true if hiring enterprise account executives / enterprise sales. null if no jobs shown.
 "people": [{{"name": "...", "title": "..."}}]
    // leaders who WORK AT {company}: compliance, security, CTO, CEO, founders.
    // Never include customers, investors or people quoted in testimonials or case studies.
}}
Use null when the page says nothing about a signal. Quotes must come from the page.

PAGE TEXT:
{text}
"""

SUMMARY_PROMPT = """TASK: summary
Write a lead brief for a Sprinto sales rep about {company} ({website}).
Sprinto sells compliance automation (SOC 2, ISO 27001, GDPR, HIPAA) to B2B software companies.
Funding news: {headline}
Evidence gathered (JSON): {evidence}
Score: {score}/100. Point of contact: {poc}.

Return JSON: {{"summary": "<2-3 sentences: what they do, why they need compliance now>",
              "angle": "<one sentence opening line for the outreach email>"}}
Only use facts present above.
"""
