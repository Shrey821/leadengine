"""The scraping loop: scrape homepage -> extract -> qualify -> fetch another page ... until
there is enough evidence, the company is not a fit, or the page limit is hit."""
from __future__ import annotations

import html as htmllib
import re
import time
from dataclasses import dataclass

from bs4 import BeautifulSoup

from . import ai, config, evidence, rubric, signals
from .fetch import domain_of, fetch_page, get, same_site

LINK_KINDS = [
    ("security", re.compile(r"/(trust|security|compliance|trust-center|trustcenter)(/|$|\.)|//trust\.|//security\.", re.I),
     re.compile(r"^(trust|security|compliance|trust center|security & compliance)", re.I)),
    ("careers", re.compile(r"/(careers?|jobs|join-us|join|work-with-us|hiring|open-positions)(/|$)", re.I),
     re.compile(r"^(careers?|jobs|we'?re hiring|join (us|the team)|open (roles|positions))", re.I)),
    ("pricing", re.compile(r"/(pricing|plans)(/|$)", re.I), re.compile(r"^(pricing|plans)", re.I)),
    ("customers", re.compile(r"/(customers|case-studies|customer-stories)(/|$)", re.I),
     re.compile(r"^(customers|case studies|customer stories)", re.I)),
    ("about", re.compile(r"/(about|about-us|company|team|leadership)(/|$)", re.I),
     re.compile(r"^(about|company|our team|leadership)", re.I)),
]

ATS_PATTERNS = {
    "greenhouse": re.compile(r"(?:boards|job-boards)(?:\.eu)?\.greenhouse\.io/(?:embed/job_board\?for=)?([\w-]+)", re.I),
    "lever": re.compile(r"jobs\.(?:eu\.)?lever\.co/([\w-]+)", re.I),
    "ashby": re.compile(r"jobs\.ashbyhq\.com/([\w.-]+)", re.I),
    "workable": re.compile(r"apply\.workable\.com/([\w-]+)", re.I),
}


def _plain(html_text: str) -> str:
    return BeautifulSoup(htmllib.unescape(html_text or ""), "lxml").get_text(" ", strip=True)[:4000]


# (API url, parser -> [{title, text, url}], public board url)
ATS_API = {
    "greenhouse": ("https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true",
                   lambda d: [{"title": j["title"], "text": _plain(j.get("content", "")), "url": j.get("absolute_url")}
                              for j in d.get("jobs", [])],
                   "https://boards.greenhouse.io/{slug}"),
    "lever": ("https://api.lever.co/v0/postings/{slug}?mode=json",
              lambda d: [{"title": j["text"], "text": (j.get("descriptionPlain") or "")[:4000], "url": j.get("hostedUrl")}
                         for j in d] if isinstance(d, list) else [],
              "https://jobs.lever.co/{slug}"),
    "ashby": ("https://api.ashbyhq.com/posting-api/job-board/{slug}",
              lambda d: [{"title": j["title"], "text": (j.get("descriptionPlain") or "")[:4000], "url": j.get("jobUrl")}
                         for j in d.get("jobs", [])],
              "https://jobs.ashbyhq.com/{slug}"),
    "workable": ("https://apply.workable.com/api/v1/widget/accounts/{slug}",
                 lambda d: [{"title": j["title"], "text": "", "url": j.get("url")} for j in d.get("jobs", [])],
                 "https://apply.workable.com/{slug}"),
}
SKIP_SLUGS = {"embed", "jobs", "careers", "job_board"}
PERSON_LINE = re.compile(r"^([A-Z][a-zA-Z'’.-]+(?: [A-Z][a-zA-Z'’.-]+){1,2})\s*(?:[,–—|-]|\s{2,})\s*(.{2,70})$")
NAME_ONLY = re.compile(r"^[A-Z][a-zA-Z'’.-]+(?: [A-Z][a-zA-Z'’.-]+){1,2}$")


@dataclass
class Target:
    kind: str     # security | careers | pricing | customers | about | ats
    url: str
    ats: str | None = None
    slug: str | None = None
    guessed: bool = False


class Investigation:
    def __init__(self, cand: dict, website: str, log=print):
        self.cand = cand
        self.website = website
        self.domain = domain_of(website)
        self.log = log
        self.ev = evidence.new_evidence(cand.get("stage"), cand.get("amount"), cand.get("headline", ""), cand.get("url", ""))
        if cand.get("one_liner"):
            self.ev["_one_liner"] = cand["one_liner"]
        self.pages: list[dict] = []            # every attempt, for the dashboard
        self.links: dict[str, list[Target]] = {k: [] for k, _, _ in LINK_KINDS}
        self.ats: list[Target] = []
        self.tried: set[str] = set()
        self.fetched_ok = 0

    # -- main loop ---------------------------------------------------------------
    def run(self) -> dict:
        home = self._fetch(Target("home", self.website))
        if home is None:
            return self._result("error", "homepage could not be read (blocked, down or JavaScript-only)")

        # Stage 2 inputs that aren't pages: Indeed / LinkedIn Jobs / Wellfound / G2 via search
        self.pages += signals.collect(self.ev, self.cand["name"], self.domain, self.log)

        attempts = 1
        deadline = time.monotonic() + 180   # time budget per company
        while True:
            decision, detail = evidence.qualify(self.ev)
            if decision == "not_a_fit":
                self.log(f"    qualify: not a fit ({detail})")
                return self._result("dropped", detail)
            if decision == "enough":
                self.log("    qualify: enough evidence")
                return self._result("qualified", "enough evidence")
            if self.fetched_ok >= config.MAX_PAGES_PER_COMPANY or attempts >= config.MAX_PAGES_PER_COMPANY * 3:
                return self._result("flagged", f"page limit reached; still missing: {detail}")
            if time.monotonic() > deadline:
                return self._result("flagged", f"time budget used up; still missing: {detail}")
            target = self._next_target(evidence.missing_signals(self.ev))
            if target is None:
                decision, detail = evidence.qualify(self.ev)
                if decision == "enough":
                    self.log("    qualify: enough evidence")
                    return self._result("qualified", "enough evidence (some pages do not exist)")
                return self._result("flagged", f"no more pages to try; still missing: {detail}")
            attempts += 1
            self._fetch(target)

    def _result(self, status: str, reason: str) -> dict:
        return {"status": status, "reason": reason, "evidence": self.ev, "pages": self.pages,
                "pages_fetched": self.fetched_ok}

    # -- page selection ----------------------------------------------------------
    def _next_target(self, missing: list[str]) -> Target | None:
        dom = self.domain
        base = f"https://{dom}"
        plans = {
            "compliance": [*self.links["security"], Target("security", f"https://trust.{dom}/", guessed=True),
                           Target("security", f"{base}/security", guessed=True),
                           Target("security", f"{base}/trust", guessed=True)],
            "hiring": [*self.ats, *self.links["careers"],
                       Target("careers", f"{base}/careers", guessed=True),
                       *self._guess_ats(),
                       Target("careers", f"{base}/jobs", guessed=True)],
            "enterprise_focus": [*self.links["pricing"], *self.links["customers"],
                                 Target("pricing", f"{base}/pricing", guessed=True)],
            "b2b_software": [*self.links["about"], *self.links["customers"]],
        }
        for signal in ["compliance", "hiring", "enterprise_focus", "b2b_software"]:
            if signal not in missing:
                continue
            for t in plans[signal]:
                if t.url not in self.tried:
                    return t
            self._mark_absent(signal)
        return None

    def _mark_absent(self, signal: str) -> None:
        """Every candidate page for this signal was tried and none exists. That is evidence too."""
        checked = self.ev["_checked"]
        if signal == "compliance" and "security_absent" not in checked:
            checked.append("security_absent")
            evidence.merge_compliance(self.ev, "not_mentioned", [], None, self.website)
            self.log("    no trust/security page exists -> compliance: none shown")
        elif signal == "enterprise_focus" and self.ev["enterprise_focus"]["value"] is None:
            evidence.set_bool(self.ev["enterprise_focus"], False,
                              f"No enterprise signals (enterprise plan, SSO/SAML, contact sales, SLAs) on the "
                              f"{self.fetched_ok} pages read", self.website)
            self.log("    no enterprise signals on any page read -> enterprise: no")
        elif signal == "hiring" and "careers_absent" not in checked:
            checked.append("careers_absent")
            self.log("    no careers page or public job board found -> hiring: unknown")

    def _guess_ats(self) -> list[Target]:
        if self.ats:
            return []
        name = re.sub(r"[^a-z0-9]", "", self.cand["name"].lower())
        label = self.domain.split(".")[0]
        out = []
        for slug in dict.fromkeys([name, label]):
            for ats in ("greenhouse", "lever", "ashby"):
                out.append(Target("ats", ATS_API[ats][0].format(slug=slug), ats=ats, slug=slug, guessed=True))
        return out

    # -- fetching ------------------------------------------------------------------
    def _fetch(self, t: Target):
        self.tried.add(t.url)
        if t.kind == "ats":
            return self._fetch_ats(t)
        page = fetch_page(t.url)
        ok = page.ok and (t.kind == "home" or same_site(page.final_url, self.domain)
                          or (t.kind == "security" and "trust" in domain_of(page.final_url)))
        note = page.error or ("redirected off-site" if not ok and page.status == 200 else "")
        if not ok and t.guessed and page.status == 404:
            note = "not found (guessed URL)"
        self._record(t, page.final_url or t.url, page.status, len(page.text) if ok else 0, note, ok)
        if not ok:
            return None
        self.log(f"    [{t.kind}] {page.final_url} ({len(page.text)} chars)")
        ats_before = len(self.ats)
        self._harvest_links(page)
        # a careers page that just links out to a job board isn't hiring evidence yet: read the board next
        self.ev["_checked"].append("careers_link" if t.kind == "careers" and len(self.ats) > ats_before else t.kind)
        evidence.extract_rules(self.ev, page.text, page.final_url, t.kind, self.domain)
        if t.kind in ("about", "home", "customers"):
            self._people_from_text(page.text, page.final_url)
        if ai.enabled():
            res = ai.ask_json(ai.PAGE_PROMPT.format(company=self.cand["name"], website=self.website, kind=t.kind,
                                                    url=page.final_url, text=page.text[:12000]), self.log)
            if res:
                evidence.merge_ai(self.ev, res, page.final_url)
        return page

    def _fetch_ats(self, t: Target):
        r = get(t.url)
        ok = r is not None and r.status_code == 200
        jobs: list[dict] = []
        if ok:
            try:
                jobs = ATS_API[t.ats][1](r.json())
            except (ValueError, KeyError, TypeError):
                ok = False
        board = ATS_API[t.ats][2].format(slug=t.slug)
        note = f"{t.ats} job board: {len(jobs)} open roles" if ok else (
            f"no {t.ats} board" if t.guessed else f"{t.ats} API error")
        # a guessed slug can hit another company's board; only trust it if it has roles
        if ok and t.guessed and not jobs:
            ok = False
        self._record(t, board, None if r is None else r.status_code, len(jobs), note, ok)
        if not ok:
            return None
        self.log(f"    [ats] {board}: {len(jobs)} open roles")
        self.ev["_checked"].append("ats")
        evidence.apply_jobs(self.ev, jobs, board, authoritative=True)
        self.ats = [a for a in self.ats if a.url != t.url]
        return jobs

    def _record(self, t: Target, url: str, status, chars: int, note: str, ok: bool) -> None:
        if ok:
            self.fetched_ok += 1
        if ok or not t.guessed:   # don't clutter the log with guessed URLs that 404
            self.pages.append({"url": url, "kind": t.kind, "status_code": status, "chars": chars, "note": note})

    def _harvest_links(self, page) -> None:
        for url, text in page.links:
            for ats, pat in ATS_PATTERNS.items():
                m = pat.search(url)
                if m and m.group(1).lower() not in SKIP_SLUGS:
                    api = ATS_API[ats][0].format(slug=m.group(1))
                    if api not in self.tried and all(a.url != api for a in self.ats):
                        self.ats.append(Target("ats", api, ats=ats, slug=m.group(1)))
            internal = same_site(url, self.domain)
            for kind, url_pat, text_pat in LINK_KINDS:
                if (internal or kind == "security") and (url_pat.search(url) or (internal and text_pat.search(text))):
                    if kind == "security" and not internal and "trust" not in domain_of(url):
                        continue
                    if url not in self.tried and all(x.url != url for x in self.links[kind]):
                        self.links[kind].append(Target(kind, url))
                    break

    def _people_from_text(self, text: str, url: str) -> None:
        """Leaders on team pages, written as 'Jane Doe — Head of Security' or as a name line
        followed by a title line. (The LLM does this better; this keeps rules-only mode useful.)"""
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        found = []
        for i, ln in enumerate(lines):
            m = PERSON_LINE.match(ln)
            if m and rubric.poc_tier(m.group(2)):
                found.append((m.group(1), m.group(2)))
            elif NAME_ONLY.match(ln) and i + 1 < len(lines) and rubric.poc_tier(lines[i + 1]) and len(lines[i + 1]) < 70:
                found.append((ln, lines[i + 1]))
        for name, title in found[:12]:
            if not any(p["name"] == name for p in self.ev["_people"]):
                self.ev["_people"].append({"name": name, "title": title, "url": url})


def investigate(cand: dict, website: str, log=print) -> dict:
    return Investigation(cand, website, log).run()
