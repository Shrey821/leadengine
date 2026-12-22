# Lead Engine Blueprint: a B2B lead-generation and outreach agent

**For:** an engineer or another Claude instance who wants to understand this system, or build a similar one from scratch.
**Covers:** what the system does, its architecture, stack, every agent step, the exact prompts, data sources, integrations, the scoring and safety logic, the data model, the tests, and a build order.
**Not included:** API keys, OAuth secrets, tokens, mailbox addresses, personal names or any real prospect data. Wherever a value is private, this document uses a placeholder such as `<your-key>`.

The reference build sells for **Sprinto**, a compliance-automation company (SOC 2, ISO 27001, HIPAA, GDPR). Everything specific to Sprinto sits in two places: the ICP rubric (§6.10) and the approved product claims (§7.1). Section 17 explains how to re-target the system at another product.

---

## Contents

1. What the system does
2. Design principles
3. Tech stack
4. Repository layout
5. Architecture and data flow
6. Phase 1: discovery and qualification (steps 1–5)
7. Phase 2: drafting, guardrails and sending (step 6)
8. Phase 3: learning, shadow mode and autopilot
9. The prompts, verbatim
10. The LLM client
11. Data model
12. HTTP API and dashboard
13. Configuration reference
14. Safety, secrets and email compliance
15. Testing: unit tests, offline sandbox, learning simulation, datasets
16. Build plan: the order to implement it in
17. Adapting it to another product
18. Known limits and open items
19. Lessons learned while building it

---

## 1. What the system does

Every weekday at 08:00 the engine:

1. Reads **funding news** (TechCrunch RSS and Google News RSS) from the last 10 days.
2. Uses an LLM to pull out the **company, round, amount and B2B-ness** from each headline. It keeps **Series A–C B2B software** companies that are not competitors and have not been seen before.
3. **Shortlists 20** of them and finds each company's **website**.
4. Runs a **bounded scraping loop** per company. It reads the homepage, extracts evidence, and checks whether there is enough to judge. If not, it fetches the page that fills the biggest gap (trust/security, careers, a public job-board API, pricing, about). The loop stops at 5 pages, 15 attempts or 180 seconds. It also reads **job boards (Indeed, LinkedIn Jobs, Wellfound) and G2 through search-result snippets**.
5. **Scores** each company on a **100-point ICP rubric**, with a quote and source URL for every signal, and applies **disqualifiers**.
6. Ranks the ICP-fit companies and keeps a **top 10**. For those only, it finds a **point of contact (POC)** using a role hierarchy (compliance leader → security leader → CTO → CEO) and an email address (Hunter.io, then LinkedIn search, then team pages, then an email-pattern guess), and verifies it.
7. **Drafts a personalized cold email** for each top-10 lead with a POC email. Every factual claim must cite a stored evidence quote, and **code** (not the prompt) checks the citations and every number.
8. A human reviews, edits and sends from a **dashboard**. Guardrails apply to every send: suppression list, verified address, name match, daily cap and per-company cool-down.
9. Every send is **scored for disagreement** (0–100: how much the human changed the AI draft). The result is stored with the company's profile, and **hybrid retrieval** (metadata + BM25 + optional embeddings, fused with RRF) feeds similar past emails and corrections into the next draft. The aim is for disagreement to fall with every email. There is no fine-tuning.
10. An **autopilot** (off by default) can send drafts that pass a confidence gate. It only turns on once a readiness bar is met (or with an explicit override), holds 1 in 5 for review, pauses itself on bounce or complaint spikes, and has an instant kill switch.

Everything runs on one machine: a Python package, SQLite, and a FastAPI server with a single-page dashboard.

---

## 2. Design principles

These are the decisions that shape everything else. Keep them if you rebuild.

| Principle | What it means in code |
|---|---|
| **Evidence first** | Every signal is stored as `{value, evidence: [{text, url}]}`. Scores, reasons, email claims and the dashboard all trace back to a quote and a URL. |
| **Missing pages are evidence** | No trust page means "compliance: not mentioned". No careers page means "hiring: unknown". Without this, companies get flagged just because a page doesn't exist. |
| **Rules everywhere, LLM on top** | Every LLM step has a rule-based fallback (regexes, templates, diff heuristics), so the engine works with no key or with the gateway down. |
| **LLM output is never trusted for facts** | The drafter must return a claims list that cites evidence IDs. `grounding.check()` verifies each claim's words against its quote and checks that every number appears in the evidence. Failing drafts are *held*. |
| **Safe by default** | The provider defaults to `dryrun`, autopilot is OFF, and real sends are blocked until sender identity and footer are set. A demo redirect sends every email to the operator's own inbox. |
| **Human in the loop, then earned autonomy** | Autopilot needs a readiness score (volume, median disagreement, shadow gate-pass rate, no bounces) or an explicit override, and still samples 1 in 5 for review. |
| **No fine-tuning** | About 10 emails a day is too little data. The system learns through retrieval (few-shot examples and corrections from similar companies) and human-approved style rules. |
| **Budget-aware** | Paid or limited APIs (Hunter: 50 credits a month on the free plan; Serper: 2,500 free searches) are called only where needed, cached for 30 days, and switched off cleanly when credits run out. |
| **Bounded everything** | Each request has a 25 s deadline and a 3 MB cap. Each company has a 180 s budget and 5 pages. A run lock stops two runs overlapping. Runs stuck for more than 2 h are marked failed on startup. |
| **Datasets never mix** | Real (`leads.db`), dummy (`dummy.db`) and sandbox (`demo.db`) are separate files. A dummy DB refuses live runs and cannot email a prospect. |
| **Secrets outside the repo** | Keys live in `.env` (git-ignored). OAuth secrets and tokens live in `~/.leadengine/`. Neither is ever written to the DB, logs or error messages. |
| **Audit everything automatic** | Every draft, send, block, autopilot decision and learning step writes a row to `audit_log`. |

---

## 3. Tech stack

| Layer | Choice | Why |
|---|---|---|
| Language | Python 3.11+ (uses `X \| None`, walrus, f-string nesting) | One package, no build step |
| HTTP | `httpx` (sync client, streaming reads with time and size caps) | One client for scraping, APIs and the LLM. `MockTransport` makes the offline sandbox trivial |
| HTML | `beautifulsoup4` + `lxml` | Cleaning pages and parsing RSS |
| Config | `python-dotenv` | `.env` for secrets, `outreach.env` for non-secret settings |
| Server | `fastapi` + `uvicorn` | JSON API + one static HTML page |
| Storage | SQLite (stdlib `sqlite3`) | Zero-ops, one file per dataset |
| LLM | Any **OpenAI-compatible** `/chat/completions` endpoint. Reference build: an OpenAI-compatible gateway (Isoquant) serving `deepseek-v4.1-flash` with "thinking" disabled | Swappable by changing `LLM_BASE_URL` and `LLM_MODEL` |
| Search | Serper.dev (Google results API); DuckDuckGo HTML as a free fallback for website lookup only | Job boards, G2 and LinkedIn block scrapers but are indexed |
| Contacts | Hunter.io REST API (domain search, email finder, email verifier, account) | Names, emails, verification |
| Job boards | Public ATS APIs: Greenhouse, Lever, Ashby, Workable | Full job titles and descriptions, no key needed |
| Email | Gmail REST API via a hand-rolled OAuth loopback + PKCE flow (no Google SDK), or Resend HTTP API with Svix-signed webhooks | No new dependencies |
| Tests | stdlib `unittest` | Nothing extra to install |

`requirements.txt`:
```
httpx>=0.27
beautifulsoup4>=4.12
lxml>=5.0
python-dotenv>=1.0
fastapi>=0.110
uvicorn>=0.29
```

---

## 4. Repository layout

```
.env.example            every setting, documented (copy to .env; .env is git-ignored)
outreach.env            non-secret outreach settings (sender, footer, CTA, approved product facts, demo redirect)
README.md               user-facing guide
DECISIONS.md            numbered decision log (why things are the way they are)
CHANGES.md              placeholder defaults awaiting a business decision (C1..Cn)
requirements.txt
data/                   SQLite files (git-ignored): leads.db (real), dummy.db, demo.db, sim-*.db
leadengine/
  __main__.py           CLI: demo | run | serve [--dummy] | schedule | gmail-auth | check-replies | learn-sim
  config.py             env settings for phase 1; DEMO flag; llm_enabled()
  ai.py                 OpenAI-compatible JSON client + phase-1 prompts (STAGE1, PAGE, SUMMARY)
  fetch.py              capped HTTP reads, robots.txt, HTML cleaning, demo transport switch
  sources.py            Stage 1 inputs: TechCrunch + Google News RSS (+ Dealroom stub)
  discovery.py          headline -> candidates (LLM or regex), Stage 1 filter, website resolution
  search.py             Serper search (+ DuckDuckGo fallback), query counter, per-run cache
  signals.py            Indeed / LinkedIn Jobs / Wellfound / G2 evidence from search snippets
  scraper.py            the scraping loop (Investigation), ATS APIs, link harvesting, team pages
  evidence.py           the Evidence Map: structure, rule extractors, LLM merge, qualify()
  rubric.py             role regexes, regulated-data patterns, competitors, 100-pt RUBRIC, POC tiers, score()
  contacts.py           POC finder: Hunter + LinkedIn + website, ranking, email resolution, verification
  db.py                 phase-1 schema and helpers (runs, candidates, companies, contacts, pages, api_cache)
  pipeline.py           run_daily(): steps 1-6, stats, run log
  scheduler.py          weekday 08:00 loop (thread inside the server, or standalone)
  dataset.py            real vs dummy guards, snapshot export/import
  web.py                FastAPI app: phase-1 endpoints + outreach router + dashboard
  static/dashboard.html single-page dashboard (vanilla JS)
  demo.py               offline sandbox: fixtures + httpx MockTransport handler for every host
  demo_outreach.py      scripted "human" that plays the outreach loop in the sandbox
  sim_learning.py       learning simulation (60 dummy companies, 3 retrieval modes)
  outreach/
    __init__.py         pipeline_step(): step 6 of the daily run
    settings.py         phase 2/3 env settings
    store.py            phase 2/3 schema + helpers
    grounding.py        evidence index (stable IDs) + claim check
    drafter.py          DRAFT_PROMPT, STANDARD_TEMPLATE, template fallback, versions
    guardrails.py       check_send(), confidence gate, name match, quality checks
    sending.py          send_draft(), footer, redirect, outcomes, spike pause
    senders/            base.py, __init__.py (dryrun, fake, chooser), gmail.py, resend.py
    disagreement.py     diff metrics, rule judge, LLM judge, blended 0-100 score, trend
    retrieval.py        company profile, metadata score, BM25, embeddings, RRF, prompt blocks
    learner.py          edit capture, edit summaries, style-rule proposals
    shadow.py           shadow redrafts + readiness score
    autopilot.py        toggle, kill switch, review sample, automatic send loop
    api.py              FastAPI router for outreach, learning, progress, webhooks, CSV
tests/                  test_outreach, test_senders, test_learning, test_redirect, test_dataset
```

---

## 5. Architecture and data flow

```
                    ┌────────────── Trigger: weekdays 08:00 (scheduler thread) or "Run now" ──────────────┐
                    v                                                                                      │
 [1] INPUT     TechCrunch RSS (4 feeds) + Google News RSS (6 queries, when:10d)  ──dedupe, funding-word filter
                    v
 [2] STAGE 1   LLM: headline -> {company, stage, amount, b2b, website?, one_liner}   (regex fallback)
               filter: Series A–C · B2B != false · not competitor · not already in DB · dedupe
                    v
 [3] SHORTLIST top 20 (confident B2B first, newest first). All candidates stored with skip reasons.
                    v
 [4] PER COMPANY
      website:  LLM hint -> link in TechCrunch article -> web search (+context check) -> domain guesses
      search signals (3 Serper queries): job boards, company size, G2
      SCRAPING LOOP (max 5 OK pages / 15 attempts / 180 s):
         fetch -> clean -> rule extract + LLM extract -> merge into Evidence Map -> qualify()
           not_a_fit -> DROPPED      enough -> QUALIFIED      limits hit -> FLAGGED      homepage fails -> ERROR
           needs_more -> pick next target for the first missing signal: compliance > hiring > enterprise > b2b
      SCORE: 100-pt rubric + disqualifiers -> icp_fit = (qualified|flagged) & no DQ & score >= 50
      LLM brief: summary + opening angle
                    v
 [5] TOP 10 by (score, confidence) -> POC: Hunter domain search + LinkedIn (Serper) + team pages
      -> rank by role tier -> email: Hunter value -> Hunter finder -> pattern guess -> Hunter verify
                    v
 [6] OUTREACH  draft per top lead (LLM + evidence index + retrieved examples/corrections + approved rules)
               -> grounding.check() (claims + numbers) -> HELD if it fails
               -> poll replies/bounces -> if autopilot ON: gate -> sample 1/5 -> send
                    v
 DASHBOARD     review/edit (versioned) -> Send… (guardrail preview) -> provider (dryrun|gmail|resend)
                    v
 LEARNING      disagreement score (diff + LLM judge) -> email_memory (profile + texts + reasons)
               -> style-rule proposals (human approves) -> shadow redraft + gate -> readiness score
               -> next draft retrieves similar past sends (metadata + BM25 [+ embeddings], RRF)
```

Every box writes to SQLite. The dashboard reads the same file.

---

## 6. Phase 1: discovery and qualification (steps 1–5)

### 6.1 Trigger and run control (`scheduler.py`, `pipeline.py`)

- `next_run()` returns the next weekday at `SCHEDULE_HOUR:SCHEDULE_MINUTE` local time. The loop waits in sleeps of at most 60 s, so laptop sleep or clock changes don't cause a missed slot, and it sleeps 61 s after a run so it never fires twice in the same minute.
- The scheduler runs as a daemon thread inside `serve`, or standalone with `schedule`.
- `run_daily(trigger)` refuses on a dummy dataset, takes a non-blocking `threading.Lock` (it returns `None` if a run is already going), creates a `runs` row, and logs each line to stdout and to `runs.log` with a timestamp. It collects these stats: `news_items, candidates, stage1_passed, shortlisted, qualified, flagged, dropped, error, icp_fit, with_email, search_queries, drafted, auto_sent`. Any exception marks the run `failed`, with the traceback in the log.
- On server start, runs still `running` after 2 h are marked failed. A run in another window is left alone.

### 6.2 Inputs (`sources.py`)

- TechCrunch category feeds: `venture`, `enterprise`, `startups`, `security`.
- Google News RSS search, `https://news.google.com/rss/search?q=<query> when:10d&hl=en-US&gl=US&ceid=US:en`, with these queries:
  `"Series A" SaaS raises`, `"Series A" B2B software funding`, `"Series B" SaaS raises`, `"Series B" B2B startup funding`, `"Series C" SaaS raises`, `"Series A" enterprise AI startup raises`.
- Parsing: BeautifulSoup in XML mode. Google titles look like `"Acme raises $20M - Publisher"`, so the ` - Publisher` suffix is stripped and the source is recorded as `Google News · Publisher`.
- Post-processing: dedupe on the normalized title (first 80 alphanumerics), drop items older than `NEWS_LOOKBACK_DAYS`, keep only items matching the funding regex `raises?|raised|funding|series [a-h]|secures?|lands|bags|closes|nabs|snags|investment|round`, and sort newest first.
- Dealroom: a stub (`dealroom_items()`) that needs a paid API. It logs a skip.

### 6.3 Stage 1: candidate extraction and filter (`discovery.py`)

**LLM path.** Headlines are sent in **chunks of 30** (60 made replies long and unreliable) as `"<i>. <title> || <summary[:160]>"`, using `STAGE1_PROMPT` (§9.1). The reply is unwrapped from `{"results": [...]}` or any single-list dict. Each result maps back to its news item by index.

**Rule fallback.** `company_from_headline()` strips prefixes like "Exclusive:" and takes the text before a funding verb (`raises|lands|secures|bags|closes|nabs|...`). It then cuts at the first comma, strips possessives ("Hong Kong's Innox AI" → "Innox AI"), drops descriptors ("AI startup Acme Labs" → "Acme Labs") and keeps the trailing run of capitalized words. B2B is judged by counting B2B words against consumer words. Stage comes from `series ([a-h])`, normalized to `Series A/B/C` or `Series D+`. Amount comes from a currency regex.

**Filter (`stage1_filter`).** In order:
1. Dedupe within the day on `norm_name`. This lowercases the name, strips `inc|ltd|llc|corp|technologies|labs|ai|hq|co` and keeps alphanumerics only.
2. Reject a company already in the DB ("seen on an earlier day").
3. Reject competitors (list in §6.10).
4. Reject a stage outside A–C ("not stated" counts as outside).
5. Reject when `b2b_software is False` (`None` passes).

Passed candidates are sorted with confident B2B first, then newest. Every candidate, kept or rejected, is stored in `candidates` with its `skip_reason`.

### 6.4 Shortlist

`SHORTLIST_SIZE=20` (the original diagram said 10, but some always drop during research). Companies that passed Stage 1 but fall outside the 20 are stored with the reason `"passed Stage 1, outside today's 20"`.

### 6.5 Website resolution (`discovery.resolve_website`)

Candidate URLs are tried in order. Each must serve HTTP 200, not be a news or social site (a blocklist of about 35 domains), not be parked ("domain for sale"), and contain the company name. The name match is a whole word in the title or first 3,000 characters, or a compact form of 6+ characters, or a first word of 5+ characters.

1. The LLM's `website` hint (no context check).
2. Links inside the TechCrunch article whose anchor text equals the name, or whose domain contains the first 6 characters of the compact name.
3. A web search for `"<name>" <one_liner or context words> official site` (Serper, with DuckDuckGo as fallback), top 5 results.
4. Domain guesses: `{name}.com/.ai/.io/.co`, `get{name}.com`.

Steps 3 and 4 also need a **context match**: at least one 4+-letter word from the headline or one-liner (excluding stop-words and the name itself) must appear on the page. This stops namesakes ("Hercules"). If nothing matches, the company is **flagged** with "website not found; add it by hand".

### 6.6 The scraping loop (`scraper.Investigation`)

```
home = fetch(homepage)        -> ERROR if unreadable (blocked, down, JS-only: <= 80 chars of text)
signals.collect()             -> 3 Serper queries (6.8)
loop:
  decision = evidence.qualify(ev)
  not_a_fit  -> DROPPED (reason = disqualifier)
  enough     -> QUALIFIED
  fetched_ok >= 5 or attempts >= 15   -> FLAGGED "page limit reached; still missing: ..."
  > 180 s                             -> FLAGGED "time budget used up; ..."
  target = next_target(missing_signals(ev)); none left -> re-qualify, else FLAGGED "no more pages to try"
  fetch(target)
```

**Fetching a page.** `fetch_page()` respects robots.txt for company pages. It records every non-guessed attempt to `pages` with its status, size and note. A page only counts if it stays on the same site (security pages may live on a `trust.` subdomain). After a fetch:
- harvest links: ATS board URLs, plus internal links classified as `security | careers | pricing | customers | about` by URL pattern or anchor text;
- run `evidence.extract_rules()` (always);
- on `about | home | customers` pages, extract people with the `"Name — Title"` or name-line-then-title-line patterns, kept only if the title is in a POC tier;
- if the LLM is on, run `PAGE_PROMPT` (§9.2) on the first 12,000 characters and merge the result with `merge_ai()`.

**Choosing the next page** (`_next_target`), by the first missing signal:

| Missing signal | Candidates, in order |
|---|---|
| `compliance` | harvested security links → `trust.<domain>/` → `/security` → `/trust` |
| `hiring` | harvested ATS boards → harvested careers links → `/careers` → guessed ATS slugs (name and domain label × greenhouse/lever/ashby) → `/jobs` |
| `enterprise_focus` | harvested pricing → customers → `/pricing` |
| `b2b_software` | harvested about → customers |

When every candidate for a signal has been tried, `_mark_absent()` records that as evidence: compliance becomes `not_mentioned` (with a `security_absent` marker), enterprise becomes `False` ("no enterprise signals on the N pages read"), and hiring gets a `careers_absent` marker so the signal counts as assessed but stays unknown.

**ATS APIs** (public, no key):

| ATS | API | Fields used |
|---|---|---|
| Greenhouse | `https://boards-api.greenhouse.io/v1/boards/{slug}/jobs?content=true` | `title`, `content` (HTML → text), `absolute_url` |
| Lever | `https://api.lever.co/v0/postings/{slug}?mode=json` | `text`, `descriptionPlain`, `hostedUrl` |
| Ashby | `https://api.ashbyhq.com/posting-api/job-board/{slug}` | `title`, `descriptionPlain`, `jobUrl` |
| Workable | `https://apply.workable.com/api/v1/widget/accounts/{slug}` | `title`, `url` |

An ATS list is **authoritative**: it sets `_open_roles`, and "N roles checked, none matching" becomes a `False` value. A *guessed* slug with zero jobs is ignored, because it may be another company's empty board. A careers page that only links out to a board is marked `careers_link`, not `careers`, so the loop goes on to read the board.

### 6.7 The Evidence Map (`evidence.py`)

One dict per company. It is the single source of truth for scoring, the brief, POC hints and email claims.

```python
{
  "b2b_software":            {"value": True|False|None, "evidence": [{"text", "url"}...]},   # max 4 quotes, 300 chars
  "enterprise_focus":        {...same...},
  "compliance_hiring":       {"value", "evidence", "roles": [titles]},
  "security_hiring":         {"value", "evidence", "roles"},
  "enterprise_sales_hiring": {"value", "evidence", "roles"},
  "jd_compliance":           {"value", "evidence"},
  "funding_stage":           {"value": "Series B", "amount": "$40M", "evidence": [headline]},
  "compliance":              {"value": "certified"|"in_progress"|"not_mentioned"|None,
                              "frameworks": ["SOC 2", ...], "provider": "Vanta"|...|None, "evidence"},
  "regulated_data":          {"value", "areas": [...], "evidence"},
  "company_size":            {"value": "51–200 employees", "min": 51, "evidence"},
  "_checked": ["home","ats","security",...],  "_people": [{name,title,url}],  "_emails": [inboxes],
  "_open_roles": int|None, "_competitor": str|None, "_one_liner": str|None
}
```

**Merge rules.**
- `set_bool`: `True` overrides anything and resets the quotes to the new proof. `False` only fills `None`. `None` never overwrites.
- `merge_compliance`: the status only moves up the ladder `None < not_mentioned < in_progress < certified`. Frameworks and provider accumulate.
- Hiring roles from several sources are unioned, up to 10.

**Rule extractors** (always run; the only extractor when there's no LLM):
- Frameworks: regexes for SOC 2, ISO 27001/27701/42001, HIPAA, GDPR, PCI DSS and FedRAMP. The 90 characters around each match decide `in_progress` (underway, working towards, pursuing, expected by…) or `certified` (certified, compliant, attest, audited, Type II report…). On a security page, a match counts as certified. GDPR only counts with certification wording, because every cookie banner mentions it.
- Trust-center provider: `(powered by|hosted by|trust center by|built with) <Sprinto|Vanta|Drata|Secureframe|SafeBase|Whistic|Conveyor|Thoropass>` on trust pages.
- Competitor: homepage copy like "compliance automation platform", "automate your SOC 2", "get SOC 2 compliant in weeks".
- Enterprise: 2+ hits of `enterprise plan, SSO, SAML, SCIM, Fortune 500, audit logs, RBAC, dedicated account manager, SLA, contact/talk to sales, book/request a demo, security review`. A pricing page with no hits means `False`.
- B2B vs consumer: on home or about pages, `B2B` word count ≥ 3 and > 2× consumer words means True. Consumer words ≥ 2 (`add to cart, shop now, download the app, free shipping…`) mean False.
- Regulated data: 2+ hits of an area pattern (healthcare, financial services, HR & employee data, public sector, personal data at scale).
- Size: `"51-200 employees"` or `"200+ employees"`.
- Inboxes on the company's domain are saved to `_emails`.
- Careers pages: job-like lines (8–90 characters containing engineer/manager/lead/…) go through `apply_jobs(authoritative=False)`, which only sets `False` when there are 3+ titles.

**`qualify(ev)`** returns `not_a_fit` if any disqualifier applies, `enough` if nothing is missing, and `needs_more` otherwise. The missing signals are:
- `b2b_software` is `None`;
- `enterprise_focus` is `None`;
- `compliance` is `None` or `not_mentioned`, and no security page (or `security_absent`) was checked;
- hiring is not known: no positive compliance hiring, and none of `careers`, `ats`, `careers_absent` checked.

### 6.8 Search-based signals (`signals.py`, `search.py`)

Three Serper queries per company. Results only count if the company name appears as a whole word in the title or snippet (`search.mentions`).

| Signal | Query | Use |
|---|---|---|
| Hiring | `(site:indeed.com OR site:linkedin.com/jobs OR site:wellfound.com) "<name>" (compliance OR GRC OR "SOC 2" OR "ISO 27001" OR security OR risk OR privacy)` | The first part of the result title (split on ` - | · `) is the job title. Listing pages ("jobs at…") are skipped. Titles go through the compliance and security regexes; snippets go through the JD regex. |
| Size | `(site:wellfound.com/company OR site:linkedin.com/company) "<name>"` | `parse_size()` on the snippet or title |
| G2 | `site:g2.com/products "<name>"` | Listed means B2B is True. Enterprise wording in the snippet means enterprise is True. A rating is noted if present. |

`search.search()` returns `[{title, link, snippet}]`, `[]` for no results, or `None` when search is unavailable. It caches per process and counts queries (logged as `search_queries` per run). A run uses about 3–6 queries per company: 3 signals, plus website lookup, plus 1–2 LinkedIn POC queries.

### 6.9 Signal role taxonomies (`rubric.py`)

```
COMPLIANCE_ROLE  compliance | GRC | governance, risk | risk & compliance | IT audit | internal audit |
                 privacy (officer|manager|lead|counsel|analyst) | data protection | DPO | regulatory affairs/compliance |
                 security assurance | trust & assurance | third-party risk | vendor risk
SECURITY_ROLE    CISO | chief (information) security | security engineer/officer/manager/lead/analyst/architect/operations |
                 head/director of security | infosec | appsec | devsecops | cloud security | SOC analyst |
                 IT manager/admin/operations/support engineer | systems administrator      (compliance titles excluded)
ENT_SALES_ROLE   enterprise account/sales/AE | account executive | strategic accounts | sales director | head/VP of sales |
                 solutions/sales engineer | named accounts
JD_COMPLIANCE    SOC 2 | ISO 27001 | ISO 42001 | HIPAA | PCI DSS | GDPR | FedRAMP | security questionnaires |
                 vendor security reviews | audit readiness | compliance program/framework | "(lead|own|drive|run) our … audit/certification"
```

### 6.10 The ICP rubric and disqualifiers (`rubric.py`)

`RUBRIC` is the one definition. `WEIGHTS` is derived from it and asserted to total 100. The dashboard's Rubric tab renders it from `/api/rubric`, so the documentation can't drift from the code.

| Group | Key | Pts | Scoring |
|---|---|---|---|
| Compliance trigger | `compliance_hiring` | **20** | Open compliance/GRC role (the strongest buying signal) |
| | `jd_compliance` | 8 | A job description mentions SOC 2 / ISO 27001 / HIPAA / audits / security questionnaires |
| | `compliance_gap` | 12 | in progress 12 · none shown + sells to enterprise 11 · none shown 7 · one framework 5 · several 2 · certified via a competitor's trust center 2 · unknown 0 |
| Security maturity | `security_hiring` | 8 | Security/IT roles open |
| Enterprise pull | `enterprise_focus` | 12 | Sells to enterprise |
| | `enterprise_sales_hiring` | 8 | Hiring enterprise AEs, SEs |
| Regulated data | `regulated_data` | 10 | Any regulated area |
| Firmographics | `funding_stage` | 10 | Series A–C |
| | `b2b_software` | 6 | B2B software |
| | `company_size` | 6 | 20–500: 6 · 501–1,000: 3 · <20: 2 · unknown but ≥5 open roles: 4 |

- **Tiers:** Hot ≥ 70, Warm ≥ 50, Cold below that.
- **Confidence** = share of rubric rows whose value is known.
- **Reasons** = the top 3 non-firmographic rows by `points/max*100 + max`, as short phrases.
- **ICP-fit** = status `qualified` or `flagged`, no disqualifier, and score ≥ `MIN_ICP_SCORE` (50).
- **Disqualifiers:** not B2B software · `_competitor` set (a compliance-automation vendor) · trust-center provider is Sprinto (already a customer) · stage outside A–C (filtered at Stage 1).
- **Competitor list:** vanta, drata, secureframe, thoropass, scytale, hyperproof, laika, strike graph, anecdotes, scrut, delve, comp ai, auditboard, tugboat logic, a-lign, sprinto.

After scoring, the company gets a brief from `SUMMARY_PROMPT` (§9.3), which returns a 2–3 sentence `summary` and an opening-line `angle`. If the LLM isn't available, a rule-based summary is built from the evidence.

**Ranking:** ICP-fit companies are sorted by `(-score, -confidence)`. The top `TOP_N` (10) get `rank` 1..10 within their run.

### 6.11 Point of contact (`contacts.py`)

Only the top 10 get a POC lookup, which keeps Hunter spend low (about 1–2.5 credits per company).

**POC tiers** (`rubric.POC_TIERS`, matched by regex on the title):
1. Compliance leader: Chief Compliance Officer, CCO, Head/VP/Director of Compliance/GRC/Risk, Compliance Lead/Manager/Officer, Privacy Officer, DPO
2. Security leader: CISO, CSO, Security Officer, Head/VP/Director of Security, Security Lead/Manager
3. CTO: CTO, VP/Head of Engineering
4. CEO: CEO, Founder, Co-founder
5. (fallback) a published `security@ / compliance@ / privacy@ / trust@ / legal@ / dpo@` inbox

**Collection:**
1. **Hunter domain search**: `GET /v2/domain-search?domain=&limit=10&type=personal&department=executive,it,legal,management`. This gives names, positions, emails, a verification status, a confidence score and the company's email `pattern`.
2. **LinkedIn via Serper**: `site:linkedin.com/in "<company>" ("Chief Compliance Officer" OR "Head of Compliance" OR "Compliance Manager" OR "GRC" OR "CISO" OR "Head of Security" OR "Security Officer")`. Only if no tier ≤ 2 person has turned up, a second query: `… ("CTO" OR "Chief Technology Officer" OR "CEO" OR "Founder")`. The name and title are parsed from `"Name - Title - Company | LinkedIn"`. When the second part is just the company name, the title is taken from the snippet (`"<Title> at <Company>"`).
3. **Website people** from the Evidence Map, filtered by `works_here()`. This rejects titles ending in another company's name ("Head of Compliance, OtherCo"), which are customer testimonials. A live test once picked a customer quoted on a homepage as the POC.

**Ranking:** people are deduped by ASCII-folded name, merging their fields and sources. They are kept only if their title matches a tier, then sorted by `(tier, not exact rubric title, no email, -confidence)`. An exact title (CTO) beats a near one (VP Engineering). The top 2 are primary and backup; the next 4 are stored as extras.

**Email resolution** for primary and backup:
1. An email Hunter already returned.
2. `GET /v2/email-finder?domain=&first_name=&last_name=`.
3. A pattern guess: render Hunter's `pattern` (or the default `{first}`) using `{first} {last} {f} {l}`. This is labelled `email_status="unverified guess"` and `email_source="Pattern …"`.
4. Primary only, when `HUNTER_VERIFY=1` and the status isn't already valid or invalid: `GET /v2/email-verifier?email=`. The status becomes one of `valid | invalid | accept_all | webmail | disposable | unknown`.

**Credit protection:**
- Every Hunter response except the verifier is cached in `api_cache` for 30 days under `hunter:<path>:<sorted params>`.
- HTTP 401, 403 or 429 sets `_hunter_off`, which stops Hunter for the rest of the run, and the lookup falls back to LinkedIn plus the pattern.
- `GET /v2/account` (free) feeds the "credits left" display in the dashboard footer and is cached for 10 minutes.

The contacts are saved, and `companies.poc_role / email_pattern / contact_notes` are updated.

---

## 7. Phase 2: drafting, guardrails and sending (step 6)

### 7.1 Step 6 (`outreach.pipeline_step`)

After step 5:
- `drafter.draft_for_top(run_id)` writes one draft for each ranked company in this run that has a POC email, has no open draft (`draft|edited|approved|sent`), and hasn't been emailed within the cool-down.
- `sending.poll_outcomes()` asks the provider about replies and bounces.
- If autopilot is ON, `autopilot.run()` runs.

A failure in step 6 is logged and never fails the discovery run. **Drafting never sends.**

**Approved product facts** (`SPRINTO_FACTS`, separated by ` | ` in `outreach.env`) are the *only* claims the email may make about the seller. In the reference build they were copied from the seller's public website: framework coverage, number of integrations, share of manual work automated, number of customers. Leave out any figure the site states inconsistently.

### 7.2 Evidence index and claim check (`grounding.py`)

`build_index(company, contact)` gives every usable quote a **stable ID**, derived from the stored evidence, so no migration is needed:

```
funding#0               the funding headline (source: news URL)
about#0                 the one-liner
<dim>#<n>               the n-th quote of a POSITIVE signal (e.g. compliance_hiring#0)
<dim>#roles             "Open roles: …" for hiring signals
compliance#status       "<Company> is working toward|certified for SOC 2, …"
regulated_data#areas    "Handles: …"
contact#0               "<POC name>, <title>"
sprinto#<n>             an approved product fact
```

Only **positive** signals are indexed. A quote proving a negative ("4 open roles checked, none matching") must never become a claim.

`check(subject, body, claims, index, extra_allowed, company_name)` works like this. **It is enforced in code.**
- For each claim `{text, evidence_id}`, the ID must exist. The claim's content words are its tokens minus stop-words minus generic connective words ("scale, team, platform, noticed, saw…"). At least 60% of them must be covered by the quote's words or the signal's *topic* (its label words plus the company name), and at least one must come from the quote itself unless every word is covered by the topic. A paraphrase like "AI radiology platform" passes; "expanded into 12 countries" or "fined by regulators" fails.
- At least one claim about the prospect must pass.
- **Every number** in the subject and body must appear somewhere in the indexed evidence or in the allowed extras (CTA, sender name and title).
- The result is `{ok, claims (annotated with quote, url, label, kind, ok, problem), problems}`. If `problems` is non-empty, the draft is **held** (`held_reason`).

### 7.3 The drafter (`drafter.py`)

`generate(company, contact, learning=True, exclude_company=id)`:
1. Builds the index and picks the **lead signal**: the first positive signal in `compliance_hiring → compliance → jd_compliance → security_hiring → regulated_data → enterprise_focus → enterprise_sales_hiring → funding`.
2. If learning is on, gets retrieval results (§8.3) and the **approved** style rules.
3. Calls the LLM with `DRAFT_PROMPT` (§9.4) at temperature 0.4, using `DRAFT_MODEL` or `LLM_MODEL`.
4. Falls back to the **template** when the LLM is off or returns no subject or body. The template:
   - picks up to 2 sentences from the strongest evidence ("I saw X is hiring a Compliance Manager.", "Your site says X is working toward SOC 2.", "Your job posts mention SOC 2 work.", "X handles financial services data.", "Congrats on the $40M Series B…");
   - keeps only sentences that pass the claim check;
   - adds the standard problem line, a value fact (`sprinto#0`), a proof fact (the first fact mentioning companies, customers or trust), the CTA and the sign-off.
5. Runs `grounding.check`.

It returns the subject, body, checked claims, source (`llm|template`), lead signal, POC tier, the example send IDs and rule IDs used, and the retrieval trace (which past companies were used, why, and their scores).

**The standard template (C7)**, used until the user's own sends teach a different style: trigger (evidence, cited) → problem (general, no new facts) → value (approved fact) → proof (approved fact) → CTA exactly as configured → "Best," and the sender name. The subject is at most 6 words (e.g. `"<Company> + SOC 2"`). The body is plain text, under 120 words, with one ask.

**Versions.** Every draft is a new row in `email_drafts` (`version` increments per company):
- `create_draft()` writes `created_by=ai`;
- `save_human_edit()` writes `created_by=human, status=edited`, keeps the claims whose first 40 characters still appear in the body, and re-runs the check.

The edit and disagreement scores are always measured against the **base AI draft** that the version came from.

### 7.4 Guardrails (`guardrails.check_send`)

The same function serves the manual preview, manual send, autopilot, and shadow grading (with `shadow=True`, which skips volume and provider checks).

| Check | Manual | Autopilot |
|---|---|---|
| No POC email | Block | Block |
| Address on the suppression list (email or domain) | Block | Block |
| Verification `invalid`/`disposable` | Block | Block |
| Pattern-guessed address | Block unless the override is ticked | Block, always |
| Unverified (`unknown`, `accept_all`, published inbox) | Warning | Block |
| Name match: email domain ≠ company domain · title names another company · website domain doesn't contain the company name | Warning | Block |
| Draft held for unbacked claims or numbers | Block unless the override is ticked | Block |
| Quality gate: body 30–170 words · no spammy words (guarantee, act now, risk-free, urgent, !!) · ≥1 grounded prospect claim · ≤2 question marks | n/a | Block |
| Daily cap (`DAILY_SEND_CAP`=10, real sends only, UTC day) | Block | Block |
| Company emailed within `COMPANY_COOLDOWN_DAYS` (30) | Block | Block |
| Provider not ready (e.g. Gmail token missing) | Block | Block |
| Real provider, no `DEMO_REDIRECT_TO`, and `ALLOW_REAL_RECIPIENTS` not `yes` | Block | Block |
| Real provider, no redirect, and no `POSTAL_ADDRESS` | Block | Block |
| Real provider and `SENDER_NAME` or `OUTREACH_FOOTER` still a placeholder | Block | Block |
| A newer version of the draft exists, or it is already sent or discarded | Block | Block |

`gate()` = `check_send(mode="auto")`. It passes only with zero blocks, and its score is `(8 - blocks) / 8`.

Email status mapping (`email_status`): `valid` → verified; status starting "unverified" or a source containing "pattern" → pattern_guess; `invalid`/`disposable` → invalid; anything else → unknown. Published inboxes count as unknown, so autopilot never sends to them (C14).

### 7.5 Sending (`sending.py`, `senders/`)

- **Composition:** body + `\n\n--\n<sender name>\n<sender title>\n\n<opt-out line>\n<footer>\n<postal address>`. A `List-Unsubscribe: <mailto:<reply-to>?subject=unsubscribe>` header is added when a reply address is known.
- **Demo redirect:** when `DEMO_REDIRECT_TO` is set, the email goes to that inbox. The subject is prefixed with `[Demo] ` and the body starts with `[DEMO REDIRECT] Written for <POC name, title> <prospect email> at <Company>. Delivered to this inbox instead…`. `to_email` keeps the prospect's address and `delivered_to` records the inbox. Guardrails still run against the real prospect.
- **Record:** an `email_sends` row with `provider`, `provider_message_id`, `thread_id`, `to_email`, `delivered_to`, `to_email_status`, `ai_text` (base AI draft as `Subject: …\n\n<body>`), `final_text`, `edit_ratio` (word-level `1 - SequenceMatcher.ratio()`) and `send_mode`. The draft becomes `sent`, and an audit row lists the checks passed, the warnings, and the examples and rules used.
- **After send** (a background thread on the dashboard, synchronous in the demo and tests): `learner.capture()`, then for manual sends `shadow.compare()`. Learning errors are audited and never break sending.

**Providers** (`senders/__init__.get_sender`):
- `demo` mode → `FakeSender` always (scripted outcomes, no network).
- A dummy dataset without a redirect → `DryRunSender`.
- `EMAIL_PROVIDER`:
  - `dryrun` (default): message ID `dryrun-<sha1>`, `real=False`.
  - `gmail`: OAuth "installed app" loopback flow with **PKCE** and `state`, on an ephemeral `127.0.0.1` port. Scopes are `gmail.send` and `gmail.readonly`, with `access_type=offline` and `prompt=consent`. Only the refresh token, mailbox, scopes and a timestamp are stored, in `~/.leadengine/gmail_token.json`; access tokens stay in memory. Send uses `POST users/me/messages/send` with base64url RFC 822 and a generated `Message-ID`. **Outcomes:** for each open send, `GET threads/{id}?format=metadata` looks for a message from anyone other than the sender and bounce daemons, which means *replied*. Then `messages?q=from:(mailer-daemon OR postmaster) newer_than:14d` is searched for the recipient address in the snippet, `X-Failed-Recipients` or the subject, which means *bounced*. Gmail cannot report "delivered". An `invalid_grant` error tells the user to run `gmail-auth` again. The consent screen must be *In production* or *Internal*: in *Testing*, refresh tokens expire after 7 days.
  - `resend`: `POST https://api.resend.com/emails`. It needs a domain verified in Resend (SPF and DKIM). Outcomes arrive at `POST /webhooks/resend` and are verified as **Svix** signatures: `HMAC-SHA256(base64decode(secret after "whsec_"), "<svix-id>.<svix-timestamp>.<raw body>")`, compared against each `v1,<sig>` with a 300 s timestamp tolerance. Unsigned or stale requests are refused. `email.delivered|bounced|complained` map to outcomes.
- Every `SendError` message is scrubbed: it never contains a key or token.

**Outcomes** (`record_outcome`) only move forward: `sent < delivered < replied < bounced < complained`. A bounce adds the address to suppression as `bounced`, and a complaint as `spam complaint`, except on redirected sends, where the redirect inbox bounced rather than the prospect. After each outcome, `check_spike()` counts bounces and complaints in the last `OUTCOME_WINDOW` (20) sends. Reaching `BOUNCE_PAUSE_COUNT` (2) or `COMPLAINT_PAUSE_COUNT` (1) turns autopilot off and sets a red dashboard notice.

---

## 8. Phase 3: learning, shadow mode and autopilot

### 8.1 Disagreement score (`disagreement.py`)

The score measures how much the human disagreed with the AI draft, from 0 (sent as drafted) to 100 (rewrote it). **The goal of the whole loop is to drive it down.**

- **Measure:** word-level diff over whitespace tokens of the full `Subject: …` + body, and line-level diff over the body's non-empty lines, both with `difflib.SequenceMatcher(autojunk=False)`. This gives words and lines added and removed, `word_ratio`, `line_ratio` and `subject_changed`.
- **Structural score** = `100 × (0.45·word_ratio + 0.20·line_ratio + 0.05·subject_changed) / 0.70`.
- **Judged score:** an LLM reads both texts (`JUDGE_PROMPT`, §9.5) and returns `score`, categories from `opener, length, subject, sprinto_pitch, claims, personalization, tone, structure, cta, signoff, other`, general reasons (one per change), and a summary of at most 12 words.
- **Final** = `(structural × 0.70 + llm × 0.30) / 1.0`. Without an LLM, or with `DISAGREE_LLM=off`, the final score is the structural score and a **rule judge** supplies the categories and reasons: removed small-talk opener, cut generic pitch paragraph, rewrote subject (shorter), shorter or longer by more than 15%, changed sign-off, one ask only, reordered paragraphs, added a personalization line. Unchanged text scores exactly 0.
- **Severity:** none < 5 · low < 20 · medium < 45 · high ≥ 45.
- **Trend:** a rolling mean over 5, and the mean of the first third against the last third. The direction is falling, rising or flat (±2), and needs at least 6 points.

The judge's summary replaces a separate edit-summary call, so a send costs **one** LLM call. `EDIT_PROMPT` (§9.6) is used only when the judge didn't run.

### 8.2 Email memory (`email_memory` table)

There is one row per send, and it is the retrieval store. It holds:
- the company **profile** at send time: stage and stage rank, employees and size band, regulated industries, frameworks, compliance status, positive signals, lead signal, POC tier;
- **keywords**: one-liner, summary, headline, industries, frameworks, role titles, stage and size band, minus the company's own name;
- an optional **embedding**;
- `ai_text` and `final_text`;
- the full disagreement breakdown;
- `retrieved`: the past send IDs this draft was built from, which closes the loop.

Rows with bounced or complained outcomes are never retrieved (`usable_only`).

### 8.3 Hybrid retrieval (`retrieval.py`)

For a new lead, three retrievers each produce a ranking, and the rankings are fused with **Reciprocal Rank Fusion** (`k=60`):

1. **Metadata** (`metadata_score`, 0–1), with weights (`META_W`, C21):

   | Feature | Weight | Similarity |
   |---|---|---|
   | stage | 0.20 | same 1.0 · one apart 0.5 · otherwise 0 |
   | size | 0.20 | `1 − |log10(a) − log10(b)|` |
   | industry | 0.20 | Jaccard of regulated areas |
   | lead signal | 0.15 | equal 1/0 |
   | signals | 0.10 | Jaccard |
   | POC tier | 0.10 | same 1.0 · adjacent 0.5 |
   | frameworks | 0.05 | Jaccard |

   An unknown feature counts as 0.25, so sparse profiles don't outrank full ones. It also returns a human-readable "why" ("Series B · 51–200 employees · Financial services · same lead signal").
2. **BM25** (`k1=1.5, b=0.75`) between the lead's keywords and each memory row's keywords. Only rows scoring above 0 are ranked.
3. **Dense** cosine similarity when `EMBED_MODEL` is set, via `POST <LLM_BASE_URL>/embeddings`. If it fails, it switches itself off for the process.

After fusion, rows with a `replied` outcome get a ×1.15 boost. **Weak neighbours are dropped**: a row is kept only if its metadata score is ≥ 0.35 or its BM25 score is above 0 (if none qualify, all rows are kept). The results are:
- **examples**: the top `FEW_SHOT_K` (3) final texts, labelled "match this style, not these facts";
- **corrections**: up to `RETRIEVAL_CORRECTIONS` (3) rows of low, medium or high severity with reasons, labelled "do not repeat these mistakes".

`RETRIEVAL_MODE=simple` keeps the old baseline for comparison: +2 for the same POC tier, +2 for the same lead signal, +1 if replied.

The claim check is unchanged, so retrieved text can shape style but **cannot** introduce facts about the new lead.

### 8.4 Style rules (`learner.py`)

After each manual send, `propose_rules()` reads up to 30 recent non-trivial edit summaries and asks `RULES_PROMPT` (§9.7) for at most 3 new general rules, each supported by at least 2 notes. Without an LLM, a keyword map is used. For example, "removed small-talk opener" maps to "Skip small-talk openers; start with the reason for writing", and "shorter" maps to "Keep the body under 90 words".

New rules are **proposed**. The drafter uses a rule only after the human **approves** it on the Learning tab.

### 8.5 Shadow mode and readiness (`shadow.py`)

After every **manual** send, the learner redrafts the same lead with learning on, excluding that company's own memory so it can't see the answer. It records:
- similarity to what was sent;
- disagreement (structural plus the rule judge, so there is no extra LLM call);
- whether the shadow draft passes the gate (shadow mode).

Nothing from shadow mode is ever sent.

**Readiness** is computed over real and manual sends:

| Measure | Bar (C6/C18) |
|---|---|
| Emails sent | ≥ `READY_MIN_SENT` (20) |
| Median disagreement over the last `READY_WINDOW` (10) manual sends | ≤ `READY_MAX_DISAGREEMENT` (15). Falls back to median edit ratio ≤ 0.15 for older data |
| Share of the last 10 shadow drafts passing the gate | ≥ `READY_MIN_GATE_PASS` (0.80) |
| Bounces or complaints in the last 20 sends | 0 |

`score` (0–100) is the mean of each measure's closeness to its bar, each capped at 1. `ready` is true only when nothing fails, and the card lists the reasons why not. Also reported: the edit trend, the disagreement trend, shadow disagreement and similarity, and the reply rate (real sends only; simulated `provider='sim'` rows are excluded from the cap and the reply rate).

### 8.6 Autopilot (`autopilot.py`)

- **State** lives in the `settings` table (`autopilot: {on, since, override, readiness_at_switch}`). It is OFF by default.
- **Turning on** computes readiness. Below the bar it returns `needs_override`, and the dashboard needs an explicit override before it switches on. The switch is audited.
- **Turning off** (the kill switch) is immediate. Drafts queued as `approved` go back to `draft` with the note "Autopilot was turned off before this was sent".
- **`run()`**, for each ranked company in the run:
  1. Skip if the draft is `sent`, `discarded` or `edited` (a human is working on it).
  2. Untouched AI drafts, and failed ones, are **redrafted**, so they use the latest examples and rules.
  3. Run `gate()`. A failing draft goes back to review with the reasons.
  4. **Review sample:** a persistent counter holds the 1st, 6th, 11th… gate-passing draft for human review (`AUTO_REVIEW_EVERY=5`).
  5. Otherwise the draft is marked `approved` and queued.
- **The send loop re-reads the switch before every single send** and re-checks that the draft is still `approved`. Sends go through `send_draft(mode="auto")`, so every guardrail runs again.

---

## 9. The prompts, verbatim

All prompts are Python `str.format` templates: `{{` and `}}` are literal braces, and `{name}` is a slot. Every prompt **starts with a `TASK: <name>` line**, which the offline sandbox uses to decide which fake answer to return. The system message is always `"You are a precise analyst. Reply with valid JSON only."`. Calls ask for `response_format: {"type": "json_object"}`, at temperature 0.1 unless noted otherwise.

### 9.1 Stage 1: headline extraction (`ai.STAGE1_PROMPT`)

```text
TASK: stage1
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
```

### 9.2 Page evidence extraction (`ai.PAGE_PROMPT`)

```text
TASK: page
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
```
`{text}` is the first 12,000 characters of the cleaned page. The result goes through `evidence.merge_ai()`, which only accepts regulated areas from the known list and keeps the monotonic merge rules.

### 9.3 Lead brief (`ai.SUMMARY_PROMPT`)

```text
TASK: summary
Write a lead brief for a Sprinto sales rep about {company} ({website}).
Sprinto sells compliance automation (SOC 2, ISO 27001, GDPR, HIPAA) to B2B software companies.
Funding news: {headline}
Evidence gathered (JSON): {evidence}
Score: {score}/100. Point of contact: {poc}.

Return JSON: {{"summary": "<2-3 sentences: what they do, why they need compliance now>",
              "angle": "<one sentence opening line for the outreach email>"}}
Only use facts present above.
```
`{evidence}` is the Evidence Map without `_` keys, truncated to 6,000 characters.

### 9.4 Email draft (`drafter.DRAFT_PROMPT`), temperature 0.4, `DRAFT_MODEL`

```text
TASK: draft
Write a short cold email from {sender_name} ({sender_title}) to {to_name}, {to_title} at {company}.
Sprinto sells compliance automation (SOC 2, ISO 27001, GDPR, HIPAA). The goal is a reply, not a sale.

EVIDENCE about {company} (the ONLY facts you may state about them; cite the id):
{evidence}

APPROVED FACTS about Sprinto (the ONLY claims you may make about Sprinto; cite the id):
{facts}

Lead with the strongest signal: {lead_signal}.

STANDARD TEMPLATE (follow it, unless the salesperson's examples, corrections or style rules below show
a different style: then their style wins):
{template}
Call to action to end with: "{cta}"
{rules}{examples}{corrections}
Hard rules:
- Plain text. Greeting with the first name. Body under 120 words. One ask.
- Every factual statement about {company} or Sprinto must appear in "claims" with the evidence id it comes from.
- Never invent numbers, customers, names, funding details or certifications. No flattery. No fake urgency.
- Do not add a signature footer, unsubscribe line or postal address: they are added later.

Return JSON: {{"subject": "<max 7 words>", "body": "<the email, ending with the sign-off '{sender_name}'>",
"claims": [{{"text": "<the sentence or phrase from the email>", "evidence_id": "<id from the lists above>"}}]}}
```

Slot contents:
- `{evidence}` / `{facts}`: one line per index entry, `[<id>] <label>: <text[:300]> (source: <url>)`.
- `{template}`:
  ```text
  Subject: short and specific, max 6 words (e.g. "<Company> + SOC 2")
  Hi <first name>,
  1. Trigger: one specific thing you noticed about them (from EVIDENCE, cited).
  2. Problem: what that usually means for a team at their stage, in one sentence (general, no new facts).
  3. Value: how Sprinto helps, using one APPROVED FACT (cited).
  4. Proof: one more APPROVED FACT, such as how many companies use Sprinto (cited).
  5. The call to action, exactly as given.
  Best,
  <sender name>
  ```
- `{rules}`: `\nSTYLE RULES the salesperson approved (follow them):\n- <rule>…`, or empty.
- `{examples}`: `\nEXAMPLES of emails the salesperson actually sent to SIMILAR companies (match this style, not these facts):\n[similar: <why>]\n<final_text[:1200]>\n---\n…`
- `{corrections}`: `\nCORRECTIONS the salesperson made to AI drafts for similar companies (do not repeat these mistakes):\n- [<why> · disagreement <n>/100] <reason>; <reason>…`

### 9.5 Disagreement judge (`disagreement.JUDGE_PROMPT`), 1 retry

```text
TASK: disagreement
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
"summary": "<max 12 words, lowercase, semicolon-separated>"}}
```
`{stats}` reads like `"12 words added, 30 removed, 2 lines added, 4 removed, subject changed"`. Each text is capped at 3,000 characters. The score is clamped to 0–100, categories are filtered to the allowed list, and at most 6 reasons of 140 characters are kept.

### 9.6 Edit summary (`learner.EDIT_PROMPT`), used only when the judge didn't run

```text
TASK: edit_summary
A salesperson edited an AI-written cold email before sending it. Describe what they changed in ONE short line
(max 12 words, lowercase, semicolon-separated points), e.g. "removed flattery opener; shorter; one ask".
Describe style changes, not the specific company.

AI DRAFT:
{before}

WHAT THEY SENT:
{after}

Return JSON {{"summary": "..."}}
```

### 9.7 Style rules (`learner.RULES_PROMPT`)

```text
TASK: style_rules
These one-line notes describe how a salesperson edited AI-written cold emails before sending them:
{summaries}

Existing rules (do not repeat): {existing}

Propose at most 3 NEW short, general writing rules (max 14 words each) that would have made the AI draft
need fewer edits. Only propose a rule if at least two notes support it.
Return JSON {{"rules": [{{"rule": "...", "support": ["<note>", ...]}}]}}
```

### 9.8 Prompt-writing conventions used throughout

- The model is told the **only** facts it may use and must **cite IDs**. Code then checks the citations.
- "Use null when the page says nothing" plus a monotonic merge means a silent page never erases a known fact.
- An explicit exclusion stops a known failure: "Never include customers, investors or people quoted in testimonials".
- Outputs are small JSON objects with fixed keys, which are easy to validate and to fake in the sandbox.

---

## 10. The LLM client (`ai.py`)

- One shared `httpx.Client` (behind a lock, since the dashboard calls the LLM from several threads), with `base_url=LLM_BASE_URL`, `Authorization: Bearer <key>` and a 120 s timeout. In demo mode its transport is the sandbox.
- The request body is `{model, messages: [system, user], temperature, response_format: json_object, thinking: {type: "disabled"}}`.
  - **Thinking off** (`LLM_THINKING=0`): the reasoning model was spending thousands of hidden tokens per call and sometimes returned empty answers. Turning it off cut the news step from about 6 minutes to under 1. If the endpoint rejects the `thinking` parameter, it is dropped for the rest of the process.
  - If the endpoint rejects `response_format`, the call is retried without it (the prompt already asks for JSON).
- Errors are explicit: HTTP ≥ 400, a non-JSON gateway body, `finish_reason == "length"` ("prompt chunk too large") and an empty answer each produce a descriptive message.
- Retries (2 by default): wait 20 s on 429, 8 s on 5xx, gateway errors or an empty answer, and 3 s on bad JSON.
- Parsing strips `<think>…</think>` and code fences, then tries `json.loads`. If that fails, it extracts the first `[...]` or `{...}`. `unwrap_list()` handles `{"results": [...]}`.
- `ask_json()` returns **`None`** when no LLM is configured or every attempt failed, and each caller then falls back to rules. `model=` and `system=` override the defaults per call.
- `config.llm_enabled()` = base URL, key and model are all set. The key is read from `LLM_API_KEY` or `ISOQUANT_API_KEY`.

---

## 11. Data model

SQLite, one file per dataset. Tables are created with `CREATE TABLE IF NOT EXISTS`. New columns are added by additive `ALTER TABLE` after a `PRAGMA table_info` check, so existing data is never touched. Connections use a `sqlite3.Connection` subclass whose `__exit__` commits **and closes**: plain sqlite3 leaves the file open, which locked it on Windows. A module lock serializes writes, `check_same_thread=False`, and the busy timeout is 30 s. JSON columns are suffixed `_json`. Timestamps are UTC ISO strings.

### Phase 1 (`db.py`)

| Table | Key columns |
|---|---|
| `runs` | id, trigger (schedule/manual/cli/demo/learn-sim), started_at, finished_at, status (running/done/failed), stats_json, log |
| `candidates` | id, run_id, name, stage, amount, b2b, source, url, headline, published, selected, skip_reason |
| `companies` | id, **norm_name UNIQUE**, name, website, domain, run_id, source, source_url, headline, funding_stage, funding_amount, status (qualified/flagged/dropped/error), status_reason, score, tier, confidence, breakdown_json, evidence_json, summary, angle, one_liner, icp_fit, rank, disqualifier, reasons_json, poc_role, email_pattern, contact_notes, people_json, pages_fetched, created_at, updated_at |
| `contacts` | id, company_id, run_id, name, title, tier (1–5), role, email, email_source, email_status, confidence, linkedin, source, source_url, is_primary, created_at |
| `pages` | id, company_id, run_id, url, kind, status_code, chars, note, fetched_at |
| `api_cache` | key PK (e.g. `hunter:domain-search:domain=acme.com&…`), response_json, fetched_at (30-day TTL) |

`save_company` upserts on `norm_name`. `get_company` returns the parsed JSON fields, plus `contacts` and `poc` (the primary contact).

### Phases 2 and 3 (`outreach/store.py`)

| Table | Key columns |
|---|---|
| `email_drafts` | id, company_id, contact_id, version, subject, body, claims_json, created_by (ai/human), source (llm/template/human/shadow), status (draft/edited/approved/sent/failed/discarded), held_reason, note, gate_json (signal, poc_tier, grounded, retrieval trace, poc_works_here), examples_json, rules_json, created_at |
| `email_sends` | id, draft_id, company_id, contact_id, provider (dryrun/fake/gmail/resend/sim), provider_message_id, thread_id, to_email, **delivered_to**, to_email_status, subject, ai_text, final_text, edit_ratio, edit_summary, sent_at, send_mode (manual/auto), outcome (sent/delivered/replied/bounced/complained), outcome_at, error |
| `suppression` | id, value UNIQUE (email or bare domain), kind, reason, created_at |
| `settings` | key PK, value (JSON), updated_at. Keys: `autopilot`, `auto_counter`, `notice`, `dataset` |
| `style_rules` | id, rule, status (proposed/approved/rejected), evidence_json (supporting summaries), created_at, decided_at |
| `shadow_runs` | id, send_id, company_id, subject, body, similarity, edit_ratio, **disagreement**, passed_gate, gate_json, examples_json, rules_json, created_at |
| `email_memory` | id, send_id UNIQUE, company_id, send_mode, profile_json, keywords, embedding_json, ai_text, final_text, words_added/removed, lines_added/removed, word_ratio, line_ratio, subject_changed, structural, llm_score, categories_json, reasons_json, judge (llm/rules), score, severity, retrieved_json, created_at |
| `audit_log` | id, at, actor (human/autopilot/system), action, company_id, draft_id, send_id, detail_json |

---

## 12. HTTP API and dashboard

`web.create_app(with_scheduler)` builds a FastAPI app with a lifespan hook. On startup it initializes the DB, marks stale runs failed and starts the scheduler thread. It includes the outreach router and serves `static/dashboard.html` at `/`.

**Phase 1 endpoints:** `GET /api/status` (running, last run, dataset name, next run, LLM/search/Hunter on-off, Hunter credits, tuning values) · `GET /api/rubric` · `GET /api/companies` · `GET /api/companies/{id}` · `GET /api/runs` · `GET /api/runs/{id}` (with candidates) · `POST /api/runs` (409 if running, 400 on a dummy dataset; starts a background thread).

**Outreach endpoints** (`outreach/api.py`): `GET /api/companies/{id}/outreach` (current draft, versions, sends, claims with quotes, guardrail preview) · `POST /api/companies/{id}/draft` (draft or regenerate) · `PUT /api/drafts/{id}` (save a human edit as a new version) · `POST /api/drafts/{id}/preview` · `POST /api/drafts/{id}/send` (with `override_pattern`, `override_facts`) · `POST /api/drafts/{id}/discard` · `GET /api/progress` · `POST /api/sends/{id}/outcome` (mark by hand) · `POST /api/outcomes/check` · `POST /webhooks/resend` · `GET /api/learning` (readiness, rules, shadows, memory, chart data) · `POST /api/style-rules/{id}` (approve or reject) · `GET|POST /api/autopilot` (with override) · `GET /api/audit` · `GET|POST /api/suppression` · `DELETE /api/suppression/{value}` · `GET /api/outreach/status` (provider, ready, sent today and cap, autopilot, notice, placeholders, redirect) · `GET /api/sources` · `GET /api/export/companies.csv` · `GET /api/export/progress.csv`.

**Dashboard** (one HTML file, vanilla JS, polls the API):
- **Header:** a dataset badge ("Live · real data" / "Dummy data" / "Demo sandbox"), the autopilot switch (with readiness modal and override), and Run now.
- **Tabs:**
  - **Top 10**: score, tier, reasons, POC name, title and email, copy button, verified dot.
  - **Progress**: status per company; outcomes can be marked by hand; Check for replies; CSV export.
  - **All companies**: status, score and a Sources column; CSV export.
  - **Learning**: readiness card; disagreement chart (one dot per email, a rolling-5 line and the bar); edits table with score, word and line changes and reasons; style rules with approve and reject; shadow comparisons; do-not-email list; audit log.
  - **Runs**: history with the full log and candidates with skip reasons.
  - **Rubric**: rendered from `/api/rubric`.
- **Detail drawer:** evidence per rubric row with quotes and links, brief and angle, pages read, contacts, and the **draft panel**. The draft panel has an editable subject and body, a claims list showing each claim next to its quote and link, the POC's email status, Save / Regenerate / Send…, a live diff-based disagreement figure while editing, and "learned from" (the retrieved companies and why). **Send…** opens a confirmation modal showing the recipient (and the redirect), subject, provider, every block and warning, and the two override ticks.
- **Footer:** Hunter credits left.

---

## 13. Configuration reference

**Secrets (`.env`, git-ignored; every key is optional, and a missing one switches that feature off).** These hold credentials and must never be written to logs, the DB or the repo: `ISOQUANT_API_KEY` (or `LLM_API_KEY`), `SERPER_API_KEY`, `HUNTER_API_KEY`, `RESEND_API_KEY`, `RESEND_WEBHOOK_SECRET`, `DEALROOM_API_KEY`. The Gmail OAuth client secret and token are files in `~/.leadengine/`, with paths overridable by `GMAIL_CLIENT_SECRET_FILE`, `GMAIL_TOKEN_FILE` and `LEADENGINE_SECRETS_DIR`.

**Phase 1:**

| Var | Default | Meaning |
|---|---|---|
| `LLM_BASE_URL` | `https://api.isoquant.ai/v1` | Any OpenAI-compatible base URL |
| `LLM_MODEL` | `deepseek-v4.1-flash` | Model for every LLM step |
| `LLM_THINKING` | `0` | Hidden reasoning off |
| `HUNTER_VERIFY` | `1` | Verify the primary email |
| `LEADENGINE_DB` | `data/leads.db` | Database file |
| `SHORTLIST_SIZE` | 20 | Companies researched per run |
| `TOP_N` | 10 | Daily outreach list |
| `MIN_ICP_SCORE` | 50 | ICP threshold |
| `MAX_PAGES_PER_COMPANY` | 5 | Homepage + 4 |
| `NEWS_LOOKBACK_DAYS` | 10 | News window |
| `SCHEDULE_HOUR` / `SCHEDULE_MINUTE` | 8 / 0 | Weekdays, local time |

**Phases 2 and 3** (`outreach.env` for non-secret values, loaded after `.env` without overriding it):

| Var | Default | Meaning |
|---|---|---|
| `DRAFT_MODEL` | (empty = `LLM_MODEL`) | Drafting model |
| `EMAIL_PROVIDER` | `dryrun` | `dryrun` \| `gmail` \| `resend` |
| `SENDER_NAME`, `SENDER_TITLE`, `SENDER_EMAIL`, `REPLY_TO` | placeholders | Identity. Real sends are blocked while the name is a placeholder |
| `OUTREACH_FOOTER`, `POSTAL_ADDRESS`, `OPT_OUT_LINE` | placeholder / empty / default line | Footer. A postal address is required for real prospects |
| `CALL_TO_ACTION` | "Worth a 15-minute call next week?" | Exact closing ask |
| `SPRINTO_FACTS` | two generic facts | Approved claims, separated by ` \| ` |
| `DEMO_REDIRECT_TO`, `DEMO_SUBJECT_PREFIX` | empty, `[Demo] ` | Redirect every email to your own inbox |
| `ALLOW_REAL_RECIPIENTS` | `no` | Must be `yes` (plus a postal address) to email prospects |
| `DAILY_SEND_CAP` / `COMPANY_COOLDOWN_DAYS` | 10 / 30 | Volume limits |
| `RESEND_FROM` | empty | Sender on a verified domain |
| `AUTO_REVIEW_EVERY` | 5 | 1 in N auto emails held |
| `BOUNCE_PAUSE_COUNT` / `COMPLAINT_PAUSE_COUNT` / `OUTCOME_WINDOW` | 2 / 1 / 20 | Spike pause |
| `READY_MIN_SENT` / `READY_MAX_MEDIAN_EDIT` / `READY_MIN_GATE_PASS` / `READY_WINDOW` | 20 / 0.15 / 0.80 / 10 | Readiness bar |
| `READY_MAX_DISAGREEMENT` | 15 | Readiness on median disagreement |
| `FEW_SHOT_K` / `RETRIEVAL_CORRECTIONS` | 3 / 3 | Retrieval sizes |
| `DISAGREE_LLM` | `on` | LLM judge on or off |
| `DISAGREE_W_WORDS/LINES/SUBJECT/LLM` | 0.45 / 0.20 / 0.05 / 0.30 | Score weights |
| `RETRIEVAL_MODE` | `hybrid` | `hybrid` \| `simple` |
| `EMBED_MODEL` | (empty) | Enables the dense retriever |

**Open business decisions** go in `CHANGES.md` as `C1…Cn` (value, default, where to change it, status), so the owner can say "apply C3: …". In the reference build these were: sender identity, mailbox, footer and postal address, approved claims, CTA, readiness bar, template, Gmail account type, provider, caps, sample rate, spike thresholds, drafting model, published-inbox policy, unsubscribe handling, pause notification, disagreement weights, readiness on disagreement, severity bands, embeddings, retrieval feature weights, and the demo redirect.

---

## 14. Safety, secrets and email compliance

- **Keys:** read only from the environment or files outside the repo. `.env` and `data/` are in `.gitignore`. Error messages from senders are scrubbed, and a test asserts that a provider error never contains the key. The Gmail module never prints, logs or returns a token, and the loopback HTTP handler silences request logging so the auth code stays out of the console.
- **OAuth:** PKCE (S256) with a random `state` compared in constant time. The redirect goes to `127.0.0.1` on an ephemeral port, and there is a timeout.
- **Webhooks:** Svix HMAC verification with timestamp tolerance. Unsigned requests are refused.
- **Email law basics** (CAN-SPAM / GDPR-style hygiene): sender identity, postal address, an opt-out line and `List-Unsubscribe` header, a suppression list that is checked on every send and filled automatically from bounces and complaints, a low daily volume, and one email per company per 30 days.
- **Truthfulness:** claims must cite evidence and numbers must exist in the evidence. Both are enforced in code, and any failure holds the draft.
- **No accidental sends:**
  - the default provider is `dryrun`;
  - the sandbox and tests always use the fake sender;
  - a dummy dataset dry-runs unless a redirect is set;
  - a real provider is blocked without a redirect unless `ALLOW_REAL_RECIPIENTS=yes` and a postal address are set;
  - placeholder identity blocks real sends;
  - autopilot is off, gated, sampled, auto-paused and has a kill switch.
- **Scraping etiquette:** robots.txt is respected for company pages, plus a browser-like UA with an identifying suffix, per-request time and size caps, and few pages per company. Job boards, LinkedIn and G2 are read only through a search API, never scraped.
- **Respect paid quotas:** cache API responses, stop on 401/403/429, and call Hunter only for the final top N.

---

## 15. Testing

### 15.1 Unit tests (`python -m unittest discover -s tests -t .`, about 47 tests)

- **`test_outreach`:** pattern guess blocked · suppression honoured · daily cap · one email per company per 30 days · claim without evidence held · template draft is grounded · kill switch · turning on needs an override below the bar · review sample · bounce spike pauses autopilot · not ready, then ready.
- **`test_senders`:** Resend builds the request and returns an ID · Resend errors don't leak the key · `ready()` · Svix webhook accepts signed requests, maps delivered and unknown types, and rejects a bad signature, a stale timestamp or a missing secret · Gmail `ready()` is false without files · Gmail builds the raw RFC 822 message · `invalid_grant` gives a re-auth hint · HTTP errors carry no token · reply and bounce detection · a network error never raises.
- **`test_learning`:** unchanged text scores 0 · word and line counts · severity grows with the edit · the rule judge names the changes · the LLM judge is blended and falls back · trend · metadata prefers the same segment · BM25 · a send is captured with profile and disagreement · readiness uses disagreement · hybrid lowers disagreement (a mini simulation).
- **`test_redirect`:** a real provider without a redirect is blocked · real recipients need a postal address · the redirect delivers to your own inbox · a bounce on a redirected send doesn't suppress the prospect.
- **`test_dataset`:** a new DB is real · no live run on dummy · dummy never sends for real · dummy sends only through the redirect · the real DB can't be marked dummy · the snapshot goes only into dummy.

Tests point `config.DB_PATH` at a temporary file, force the fake sender, and patch `ai.ask_json` where they need LLM behaviour.

### 15.2 Offline end-to-end sandbox (`python -m leadengine demo`)

`config.DEMO=True` makes `fetch.transport()` return `httpx.MockTransport(demo.handle)` for **every** client: the scraper, search, Hunter and the LLM (whose base URL becomes `llm.demo.local`). `handle()` routes by host:
- TechCrunch and Google News → generated RSS;
- `google.serper.dev` → canned results per query type;
- `api.hunter.io` → people, finder and verifier responses;
- the ATS hosts → job lists;
- the LLM host → `_llm()`, which reads the `TASK:` line and returns a plausible JSON answer built from the fixture or the prompt;
- anything else → the fixture company's pages, or a 404.

15 fictional companies on `.example` domains each exercise one path:

| Company | What it tests | Expected result |
|---|---|---|
| 5 companies | Compliance hiring on Greenhouse, Ashby, Lever or Workable; SOC 2 in progress; regulated data; a competitor's trust center | Hot, verified POC |
| 1 | Hiring seen only on Indeed via search; POC from LinkedIn | Hot, CTO as POC |
| 1 | Devtools with no compliance signals | Below threshold |
| 1 | Sells compliance automation | Dropped (competitor) |
| 1 | Trust center "powered by Sprinto" | Dropped (existing customer) |
| 1 | Consumer snack boxes | Dropped (not B2B) |
| 1 | JavaScript-only site | Error |
| 1 | No website anywhere | Flagged |
| 4 items | Series D, Seed, a duplicate article, non-funding news | Filtered at Stage 1 |

After discovery, `demo_outreach.run()` plays a scripted human, with checks at each step:
1. Edit and send 3 emails.
2. Script outcomes (a reply and deliveries).
3. The learner proposes rules, which the sandbox approves.
4. Turn autopilot on with the override. Expected: one draft held as the 1-in-5 sample, one held for an invented fact ("12 new countries"), one sent.
5. Turn autopilot off with the kill switch.

"Run demo again" on the dashboard resets the sandbox and replays everything.

### 15.3 Learning simulation (`python -m leadengine learn-sim [--n 60 --seed 7]`)

60 fictional companies in 12 segments (Series A/B/C × healthcare, fintech, HR and devtools), scored with the real rubric. A simulated salesperson has a hidden preferred email per segment (greeting, length, fact order, sign-off, subject, CTA, whether to keep the product line) and rewrites each draft into it, with some noise. A stand-in LLM copies style from the examples and corrections it is given. The real code does the rest: draft, claim check, disagreement, memory and retrieval. Three modes run in separate DBs:

| Mode | Mean disagreement, emails 1–10 | Emails 51–60 | Examples from the lead's own segment |
|---|---|---|---|
| No learning | 63 | 58 | n/a |
| Old retrieval (simple) | 36 | 13 | 10% |
| Hybrid | 33 | **1** | **60%** |

This proves the *mechanics* work. It says nothing about the size of the gain with a real salesperson and a real model. The report goes to `data/sim_report.md`, and the run also builds the **dummy dataset** (`data/dummy.db`): the 60 history emails plus 10 fresh leads with drafts waiting.

### 15.4 Dataset separation (`dataset.py`)

| Dataset | File | Opened with | Rules |
|---|---|---|---|
| Real | `data/leads.db` | `run`, `serve` | Live runs and real sends. Can never be marked dummy |
| Dummy | `data/dummy.db` | `serve --dummy` | `settings.dataset="dummy"`. Live runs refused (button, CLI, scheduler). Sends are dry runs unless the redirect is set. The scheduler is off |
| Sandbox | `data/demo.db` | `demo` | Recreated on every demo run. Fake sender |

This separation was added after "Run now" was clicked on the simulation DB and a live run landed among dummy data. Those companies were kept as a JSON snapshot and are re-imported only into dummy.

---

## 16. Build plan: the order to implement it in

Each step ends with a check you can run. Build the sandbox early: it makes every later step testable with no keys or network.

1. **Skeleton and config.** Package, `config.py` (dotenv, defaults, `llm_enabled()`), CLI with subcommands, `db.py` with the phase-1 schema, a connection that closes on exit, and `norm_name`. *Check:* `python -m leadengine run` creates the DB and an empty run.
2. **Fetch layer.** A capped streaming GET/POST (25 s, 3 MB, retries on 429/502/503), `fetch_page` (robots.txt, content-type, the JS-shell check), `clean_html` (strip script, style, nav duplicates; keep links and meta description), `domain_of`, `same_site`, and the `transport()` hook. *Check:* fetch a few real homepages and inspect the text.
3. **Offline sandbox skeleton.** `demo.py` with a `MockTransport` handler and 2–3 fixture companies. Grow it as you build each step. *Check:* `demo --no-serve` runs end to end.
4. **LLM client.** `ask_json` with JSON mode, thinking off, retries, parsing and `None` on failure. *Check:* a trivial prompt against your endpoint and against the sandbox.
5. **News sources and Stage 1.** RSS collection, dedupe, the funding filter, the LLM extraction in chunks of 30, the regex fallback, and `stage1_filter` with stored skip reasons. *Check:* the Stage 1 counts look sensible, and duplicates, Seed and Series D are rejected.
6. **Evidence Map and rubric.** `new_evidence`, the merge rules, rule extractors, `qualify`, `missing_signals`, `RUBRIC` (asserting a total of 100), `score`, `disqualifier`. *Check:* unit-test the score on handmade evidence dicts.
7. **Search and signals.** Serper client with counter and cache, the three signal queries, `mentions()`. *Check:* the sandbox company that hires only on Indeed comes out Hot.
8. **Website resolution.** The four-step resolver with the name and context checks. *Check:* the no-website company is flagged, and a namesake is skipped.
9. **The scraping loop.** `Investigation` with link harvesting, the ATS APIs, target planning, `_mark_absent`, limits and page records. Then `PAGE_PROMPT` and `merge_ai`. *Check:* every sandbox path ends in the expected status.
10. **Pipeline and ranking.** `run_daily` with the lock, stats, logging, SUMMARY_PROMPT with fallback, and `set_ranks`. *Check:* top 10 and stats in the run log.
11. **Contacts.** Hunter client with cache and stop-on-quota, domain search, LinkedIn search parsing, `works_here`, tiers, ranking, email resolution, verifier, account credits. *Check:* the sandbox POCs are right and a customer quote is never picked.
12. **Scheduler and dashboard (phase 1).** FastAPI, status, companies, runs, rubric, the HTML page with tabs and drawer. *Check:* browse the sandbox results.
13. **Outreach store and grounding.** The phase 2/3 schema, the evidence index with stable IDs (positives only), `check()`. *Check:* invented facts and numbers fail; real paraphrases pass.
14. **Drafter.** DRAFT_PROMPT, the template fallback, versioning, human edits, `draft_for_top` as pipeline step 6. *Check:* each top lead gets a draft, and unbacked drafts are held.
15. **Guardrails and senders.** `check_send`, the quality gate, dryrun and fake senders, `send_draft`, footer, `List-Unsubscribe`, redirect, outcomes, suppression, spike pause. Then Gmail (OAuth PKCE, send, replies and bounces) and Resend (send, Svix webhook). *Check:* the guardrail and sender unit tests.
16. **Learning.** Disagreement (measure, structural, rule judge, LLM judge, blend, severity, trend), `email_memory` capture, retrieval (profile, metadata, BM25, optional embeddings, RRF, weak-neighbour filter, prompt blocks), style rules with approval. *Check:* learning unit tests plus `learn-sim` showing hybrid < simple < none.
17. **Shadow, readiness, autopilot.** Shadow compare, readiness score and reasons, toggle with override, review sample, kill switch re-read before every send, audit log. *Check:* autopilot unit tests and the sandbox autopilot scene.
18. **Dashboard (phases 2 and 3).** Draft panel, send modal, Progress, Learning (chart, edits, rules, suppression, audit), autopilot switch, dataset badge, CSV export. *Check:* a full manual loop in the browser.
19. **Dataset guards and demo redirect.** Dummy marking, live-run refusal, redirect behaviour, `ALLOW_REAL_RECIPIENTS` and postal-address gate. *Check:* dataset and redirect tests.
20. **Docs.** README (how to run), DECISIONS (why), CHANGES (open defaults), `.env.example` (every variable, documented).

---

## 17. Adapting it to another product

Only a few places know about the seller:

| Change | Where |
|---|---|
| What counts as a buying signal, and the points | `rubric.RUBRIC`, role regexes, `JD_COMPLIANCE`, `REGULATED`. Keep the total at 100 |
| Competitors and existing-customer detection | `rubric.COMPETITORS`, `COMPLIANCE_VENDOR_TEXT`, `TRUST_PROVIDERS`, `disqualifier()` |
| Who to email | `rubric.POC_TIERS`, contacts' LinkedIn queries and Hunter departments |
| Evidence fields | `evidence.new_evidence` / `BOOL_DIMS`, `PAGE_PROMPT` keys, `merge_ai`, `missing_signals`, the scraper's target plans |
| Which pages to read for each signal | `scraper.LINK_KINDS`, `_next_target` plans |
| News queries and target stages | `sources.GOOGLE_NEWS_QUERIES`, `config.TARGET_STAGES` |
| Seller description in prompts | The first lines of STAGE1, PAGE, SUMMARY and DRAFT prompts |
| What the email may claim | `SPRINTO_FACTS` (rename it), `CALL_TO_ACTION`, `STANDARD_TEMPLATE`, `PROBLEM_LINE` |
| Retrieval features | `retrieval.profile()`, `META_W` |

Everything else stays as it is: the loop, evidence model, grounding, guardrails, senders, learning, autopilot and datasets.

---

## 18. Known limits and open items

- Indeed, G2, Wellfound and LinkedIn are seen only through search snippets, so a role that isn't indexed yet is missed.
- JavaScript-only sites end as `error`. Adding a headless browser (e.g. Playwright) for the homepage would fix most of them.
- Common company names can still resolve to the wrong website. The name-match guardrail warns, and autopilot blocks.
- Flagged and failed companies are never retried, because Stage 1 drops names already in the DB.
- Gmail can't report "delivered". Unsubscribe replies are marked by hand; reply bodies aren't parsed.
- Pattern-guessed emails need a manual override, and autopilot never sends to them.
- Dealroom is a stub (it needs a paid API). No embedding model was configured, so dense retrieval was untested live.
- The LLM disagreement judge and hybrid retrieval were validated only on dummy data and the sandbox.
- The learning simulation proves the mechanics, not the size of real-world gains.
- A full live run with search and Hunter both on was pending the owner's go-ahead, because it spends Hunter credits.

---

## 19. Lessons learned while building it

1. **Hard network limits from day one.** The first live test hung for 90 minutes on one slow site. Streaming reads with a wall-clock deadline and a byte cap fixed it, together with a per-company time budget.
2. **Turn off hidden reasoning for extraction.** It was slower, sometimes returned empty answers, and gave no better results. Small batches (30 headlines) kept JSON replies reliable.
3. **Absence is a signal.** Treating "no trust page" or "no careers page" as evidence stopped pointless flags.
4. **Guard the POC against testimonials.** A customer quoted on a homepage was once chosen as the POC. Both the prompt and a title check now exclude other companies' people.
5. **Namesakes are real.** Websites found by search or guessing must match the news context, not just the name.
6. **Never trust the model with facts. Verify in code.** A claims list with evidence IDs, plus a word-coverage check and a number check, catches invented facts while allowing natural paraphrase.
7. **Learning needs the right neighbours, not more of them.** Hybrid retrieval with a similarity floor beat "same role and same signal" by a wide margin in simulation.
8. **One score to drive the loop.** A single 0–100 disagreement number, with categories and reasons, makes progress visible and doubles as the readiness bar.
9. **Keep test data physically separate.** A misclick mixed live and simulated data once. Dataset markers plus hard refusals made it impossible to repeat.
10. **Exclude simulated rows from real metrics.** Simulated history once filled the daily cap and distorted the reply rate.
11. **Close SQLite connections explicitly** in a long-running server, especially on Windows.
12. **Write decisions and open defaults down as you go.** A numbered decision log and a "pending changes" list let the owner review and change one item at a time ("apply C3").
