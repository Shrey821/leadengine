"""Stage 1: turn news items into candidate companies, filter, shortlist, find websites."""
from __future__ import annotations

import re

from . import ai, config, db, rubric, search
from .fetch import domain_of, fetch_page
from .sources import NewsItem

VERBS = (r"raises|raised|lands|landed|secures|secured|bags|bagged|closes|closed|nabs|snags|gets|grabs|"
         r"scores|pulls in|picks up|announces|completes|attracts")
STAGE_RE = re.compile(r"\bseries\s+([a-h])\b", re.I)
AMOUNT_RE = re.compile(r"([$€£₹]\s?\d+(?:\.\d+)?\s?(?:[mbk]n?|million|billion|crore|cr)\b)", re.I)
B2B_WORDS = re.compile(r"\b(saas|b2b|enterprise|platform|software|api|developer|devops|infrastructure|security|"
                       r"compliance|cloud|workflow|automation|analytics|data|agents?|ai-powered|fintech infrastructure|"
                       r"hr tech|martech|observability|crm|erp|payments infrastructure)\b", re.I)
CONSUMER_WORDS = re.compile(r"\b(consumer|dating|gaming|game studio|restaurant|fashion|beauty|apparel|food delivery|"
                            r"d2c|dtc|grocery|snack|beverage|skincare|real estate developer|ev maker|biotech|drug|"
                            r"therapeutics|clinic)\b", re.I)
NOT_COMPANY_SITES = ("techcrunch.com", "google.com", "linkedin.com", "twitter.com", "x.com", "facebook.com",
                     "crunchbase.com", "youtube.com", "wikipedia.org", "bloomberg.com", "reuters.com",
                     "forbes.com", "prnewswire.com", "businesswire.com", "globenewswire.com", "instagram.com",
                     "venturebeat.com", "pitchbook.com", "tracxn.com", "dealroom.co", "medium.com", "github.com",
                     "apple.com", "duckduckgo.com", "yahoo.com", "inc42.com", "yourstory.com", "economictimes",
                     "sifted.eu", "axios.com", "wsj.com", "ft.com", "cnbc.com", "eu-startups.com")


def normalize_stage(raw: str | None) -> str | None:
    if not raw:
        return None
    m = STAGE_RE.search(raw)
    if m:
        letter = m.group(1).upper()
        return f"Series {letter}" if letter in "ABC" else "Series D+"
    return raw.strip() or None


# --- candidate extraction -----------------------------------------------------
def extract_candidates(items: list[NewsItem], log=print) -> list[dict]:
    if ai.enabled():
        cands = _extract_with_ai(items, log)
        if cands is not None:
            return cands
        log("  LLM extraction failed; falling back to headline rules")
    else:
        log("  LLM not configured (LLM_BASE_URL / ISOQUANT_API_KEY / LLM_MODEL): using headline rules for Stage 1 (less accurate)")
    return _extract_with_rules(items)


def _extract_with_ai(items: list[NewsItem], log) -> list[dict] | None:
    out: list[dict] = []
    for start in range(0, len(items), 30):
        chunk = items[start:start + 30]
        lines = "\n".join(f"{i}. {it.title} || {it.summary[:160]}" for i, it in enumerate(chunk))
        res = ai.ask_json(ai.STAGE1_PROMPT.format(headlines=lines), log)
        if res is None:
            return None if not out else out
        res = ai.unwrap_list(res)
        if not isinstance(res, list):
            res = []
        for r in res:
            try:
                it = chunk[int(r["i"])]
            except (KeyError, ValueError, IndexError, TypeError):
                continue
            if not r.get("company"):
                continue
            out.append(_cand(it, r["company"], normalize_stage(r.get("stage")) or _stage_from(it),
                             r.get("amount") or _amount_from(it), r.get("b2b_software"),
                             r.get("website"), r.get("one_liner")))
    return out


def _extract_with_rules(items: list[NewsItem]) -> list[dict]:
    out = []
    for it in items:
        name = company_from_headline(it.title)
        if not name:
            continue
        text = f"{it.title} {it.summary}"
        b2b_hits, cons_hits = len(B2B_WORDS.findall(text)), len(CONSUMER_WORDS.findall(text))
        b2b = None if not (b2b_hits or cons_hits) else (b2b_hits > cons_hits)
        out.append(_cand(it, name, _stage_from(it), _amount_from(it), b2b, None, None))
    return out


def company_from_headline(title: str) -> str | None:
    t = re.sub(r"^(exclusive|breaking|scoop|funding|report)\s*[:|-]\s*", "", title.strip(), flags=re.I)
    m = re.match(rf"^(?P<pre>.+?)\s+(?:{VERBS})\b", t, re.I)
    if not m:
        return None
    pre = m.group("pre").strip()
    pre = re.split(r",\s", pre)[0]                   # "Acme, the X platform," -> "Acme"
    pre = re.sub(r"[’']s$", "", pre)
    pre = re.split(r"[’']s\s+", pre)[-1]           # "Hong Kong's Innox AI" -> "Innox AI"
    # drop descriptors: "Ship Automation Startup JJ&Companies" -> "JJ&Companies"
    parts = re.split(r"\b(?:start-?up|firm|company|unicorn|platform|maker|provider|developer|scaleup)\s+",
                     pre, flags=re.I)
    pre = parts[-1] if parts[-1].strip() else pre
    words = pre.split()
    # keep the trailing run of capitalised words: "AI startup Acme Labs" -> "Acme Labs"
    name_words: list[str] = []
    for w in reversed(words):
        if w[:1].isupper() or w[:1].isdigit() or re.search(r"[A-Z]", w[1:]):
            name_words.insert(0, w)
        else:
            break
    name = " ".join(name_words).strip(" '\"“”‘’")
    if not name or len(name) > 40 or name.lower() in {"startup", "the", "this", "it"}:
        return None
    return name


def _stage_from(it: NewsItem) -> str | None:
    m = STAGE_RE.search(it.title) or STAGE_RE.search(it.summary)
    return normalize_stage(m.group(0)) if m else None


def _amount_from(it: NewsItem) -> str | None:
    m = AMOUNT_RE.search(it.title) or AMOUNT_RE.search(it.summary)
    return m.group(1) if m else None


def _cand(it: NewsItem, name, stage, amount, b2b, website, one_liner) -> dict:
    return {"name": name.strip(), "stage": stage, "amount": amount, "b2b_software": b2b,
            "website_hint": website, "one_liner": one_liner, "source": it.source, "url": it.url,
            "headline": it.title, "published": it.published.isoformat() if it.published else None}


# --- Stage 1 filter + shortlist -------------------------------------------------
def stage1_filter(cands: list[dict]) -> tuple[list[dict], list[tuple[dict, str]]]:
    """Returns (passed, [(candidate, reason)...] for rejects). Also removes duplicates."""
    known = db.known_names()
    passed, rejected, seen = [], [], set()
    for c in cands:
        key = db.norm_name(c["name"])
        if key in seen:
            continue  # same company in several articles today: keep the first
        seen.add(key)
        if key in known:
            rejected.append((c, "already in database (seen on an earlier day)"))
        elif any(db.norm_name(x) == key for x in rubric.COMPETITORS):
            rejected.append((c, "compliance-automation vendor (competitor)"))
        elif c["stage"] not in config.TARGET_STAGES:
            rejected.append((c, f"stage not A-C ({c['stage'] or 'not stated'})"))
        elif c["b2b_software"] is False:
            rejected.append((c, "not B2B software"))
        else:
            passed.append(c)
    # confident B2B first, then newest
    passed.sort(key=lambda c: (c["b2b_software"] is not True, -(_ts(c["published"]))))
    return passed, rejected


def _ts(iso: str | None) -> float:
    from datetime import datetime
    try:
        return datetime.fromisoformat(iso).timestamp() if iso else 0
    except ValueError:
        return 0


# --- website resolution ----------------------------------------------------------
STOP = set("""a an the and or of for to in on with by from its their our raises raised raise lands secures
funding round series seed million billion led investment startup company platform new inc ai backed
announces closes bags nabs gets this that as at is be driven expand expands expansion grow growth global
help helps leading based""".split())


def _context_words(cand: dict) -> set[str]:
    name_words = set(re.findall(r"[a-z]+", cand["name"].lower()))
    text = f"{cand.get('headline', '')} {cand.get('one_liner') or ''}".lower()
    return {w for w in re.findall(r"[a-z]{4,}", text) if w not in STOP and w not in name_words}


def resolve_website(cand: dict, log=print) -> str | None:
    tried: set[str] = set()
    context = _context_words(cand)

    def check(url: str | None, how: str, need_context: bool) -> str | None:
        if not url:
            return None
        if not url.startswith("http"):
            url = "https://" + url
        dom = domain_of(url)
        if not dom or dom in tried or any(bad in dom for bad in NOT_COMPANY_SITES):
            return None
        tried.add(dom)
        page = fetch_page(f"https://{dom}/", respect_robots=False)
        if page.status != 200 or not _looks_like(cand["name"], page):
            return None
        if need_context and context:
            blob = (page.title + " " + page.text[:6000]).lower()
            hits = [w for w in context if w in blob]
            if len(hits) < min(2, len(context)):   # D113: one shared word ("driven") is not enough
                log(f"    skipped {dom}: same name, but nothing on it matches the news ({', '.join(sorted(context)[:5])})")
                return None
        log(f"    website: {page.final_url} (via {how})")
        return page.final_url

    # D113: the model's guess must match the news too. It suggested converge.com (an electronics distributor)
    # for Converge the cyber insurtech, and every signal after that came from the wrong company.
    if url := check(cand.get("website_hint"), "LLM", need_context=True):
        return url
    if "techcrunch.com" in (cand.get("url") or ""):
        for link in _links_in_article(cand):
            if url := check(link, "TechCrunch article link", need_context=False):
                return url
    hint = cand.get("one_liner") or " ".join(sorted(context)[:4])
    for r in (search.search(f'"{cand['name']}" {hint} official site', allow_fallback=True) or [])[:5]:
        if url := check(r["link"], "web search", need_context=True):
            return url
    for guess in _domain_guesses(cand["name"]):
        if url := check(guess, "domain guess", need_context=True):
            return url
    return None


def _looks_like(name: str, page) -> bool:
    blob = (page.title + " " + page.text[:3000]).lower()
    if re.search(r"domain (is )?for sale|buy this domain|parked free|this domain may be for sale", blob):
        return False
    # the name must appear as a whole word in the title or top of the page
    if re.search(rf"(?<![a-z0-9]){re.escape(name.lower())}(?![a-z0-9])", blob):
        return True
    compact = re.sub(r"[^a-z0-9]", "", name.lower())
    first = re.sub(r"[^a-z0-9]", "", name.split()[0].lower())
    if len(compact) >= 6 and compact in re.sub(r"[^a-z0-9]", "", blob):
        return True
    return len(first) >= 5 and re.search(rf"(?<![a-z0-9]){re.escape(first)}(?![a-z0-9])", blob) is not None


def _domain_guesses(name: str) -> list[str]:
    base = re.sub(r"[^a-z0-9]", "", name.lower())
    stripped = db.norm_name(name)
    out = []
    for b in dict.fromkeys([base, stripped]):
        if b:
            out += [f"{b}.com", f"{b}.ai", f"{b}.io", f"get{b}.com", f"{b}.co"]
    return out


def _links_in_article(cand: dict) -> list[str]:
    page = fetch_page(cand["url"], respect_robots=False)
    if not page.links:
        return []
    name = cand["name"].lower()
    compact = re.sub(r"[^a-z0-9]", "", name)
    hits = []
    for url, text in page.links:
        d = domain_of(url)
        if any(bad in d for bad in NOT_COMPANY_SITES):
            continue
        if text.lower().strip() == name or compact[:6] in d.replace("-", ""):
            hits.append(url)
    return hits[:3]
