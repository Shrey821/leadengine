"""Offline sandbox for testing the whole pipeline end to end with no keys and no internet.

`python -m leadengine demo` swaps the HTTP transport for `handle()` below, so every request
the engine makes is answered from the fixtures in this file:

  TechCrunch + Google News RSS · company websites · Greenhouse / Lever / Ashby / Workable job
  APIs · Serper search (Indeed, LinkedIn, Wellfound, G2) · Hunter.io · the LLM endpoint

The companies are fictional (.example domains) and each one exercises a different path
through the components map: hot leads, a competitor, an existing Sprinto customer, a consumer
brand, a JavaScript-only site, a website that can't be found, Series D / Seed rounds that
Stage 1 filters out, and a duplicate article.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from urllib.parse import parse_qs, urlparse

import httpx

LLM_HOST = "llm.demo.local"
NOW = datetime.now(timezone.utc)


def _page(title: str, body: str, links: list[tuple[str, str]] = ()) -> str:
    nav = "".join(f'<a href="{h}">{t}</a> ' for h, t in links)
    paras = "".join(f"<p>{p.strip()}</p>" for p in body.strip().split("\n") if p.strip())
    return (f"<!DOCTYPE html><html><head><title>{title}</title></head>"
            f"<body><nav>{nav}</nav><main>{paras}</main><footer>© 2026 {title.split(' ')[0]}</footer></body></html>")


NAV = [("/pricing", "Pricing"), ("/security", "Security"), ("/careers", "Careers"), ("/about", "About")]

# ------------------------------------------------------------------------------------------
# Fixture companies
# ------------------------------------------------------------------------------------------
COMPANIES: list[dict] = [
    {
        "name": "Ledgerlane", "domain": "ledgerlane.example", "stage": "Series B", "amount": "$40M",
        "source": "TechCrunch", "days_ago": 1, "b2b": True,
        "headline": "Ledgerlane raises $40M Series B to automate accounts payable for mid-market finance teams",
        "one_liner": "Accounts-payable automation for mid-market finance teams",
        "brief": "Ledgerlane automates accounts payable for mid-market finance teams and is moving upmarket. "
                 "Its SOC 2 Type II audit is underway and it is hiring a Compliance Manager to run it.",
        "angle": "Saw you're hiring a Compliance Manager to get SOC 2 Type II over the line; Sprinto can cut that audit to weeks.",
        "pages": {
            "/": ("Ledgerlane | Accounts payable automation",
                  """Ledgerlane is the accounts payable automation platform for finance teams.
                  Automate invoice capture, approvals and payments with integrations for NetSuite, Sage Intacct and QuickBooks.
                  Trusted by 400+ mid-market and enterprise companies to move $9B in payments every year.
                  Enterprise plan includes SSO with SAML, audit logs, role-based access and a 99.9% SLA.
                  Book a demo with our team or talk to sales about global payments and treasury workflows.""", NAV),
            "/pricing": ("Pricing | Ledgerlane", """Growth plan for teams starting with AP automation.
                  Enterprise plan: SSO/SAML, SCIM, custom approval workflows, dedicated success manager. Contact sales.""", NAV),
            "/security": ("Security | Ledgerlane",
                          """Security and compliance at Ledgerlane. Customer payment data is encrypted at rest and in transit.
                          Our SOC 2 Type II audit is underway, with the report expected in Q2 2027.
                          We follow PCI DSS requirements for card payments. Request our security packet from your account team.""", NAV),
            "/careers": ("Careers | Ledgerlane", """Join Ledgerlane. We're a team of 140 people across New York and London.
                         See all open roles on our job board.""",
                         NAV + [("https://boards.greenhouse.io/ledgerlane", "Open roles")]),
            "/about": ("About | Ledgerlane", """Ledgerlane was founded in 2021 to fix accounts payable for finance teams.
                       Leadership
                       Ana Ortiz — CEO & Co-founder
                       Marcus Hale — CTO & Co-founder""", NAV),
        },
        "ats": ("greenhouse", "ledgerlane", [
            ("Compliance Manager (SOC 2 & ISO 27001)",
             "You will own our SOC 2 Type II audit end to end, build our ISO 27001 program and answer enterprise security questionnaires."),
            ("GRC Analyst", "Maintain our control library, collect audit evidence and manage vendor risk reviews."),
            ("Enterprise Account Executive", "Close six-figure deals with mid-market and enterprise finance teams."),
            ("Senior Backend Engineer", "Build our payments ledger in Go and Postgres."),
        ]),
        "search": {
            "size": [("Ledgerlane | LinkedIn", "https://www.linkedin.com/company/ledgerlane",
                      "Ledgerlane | 140 followers on LinkedIn. Accounts payable automation. Company size: 51-200 employees.")],
            "g2": [("Ledgerlane Reviews 2026: Details, Pricing, & Features | G2", "https://www.g2.com/products/ledgerlane/reviews",
                    "Ledgerlane is rated 4.7 out of 5 stars. Popular with mid-market and enterprise finance teams.")],
            "leaders": [("Priya Raman - Head of Compliance - Ledgerlane | LinkedIn", "https://www.linkedin.com/in/priya-raman-demo",
                         "Head of Compliance at Ledgerlane. Previously risk & compliance at a payments company.")],
        },
        "hunter": {"pattern": "{first}.{last}", "emails": [
            ("Priya", "Raman", "Head of Compliance", "priya.raman@ledgerlane.example", 96, "valid"),
            ("Marcus", "Hale", "Chief Technology Officer", "marcus.hale@ledgerlane.example", 94, "valid"),
        ]},
    },
    {
        "name": "Carebridge Health", "domain": "carebridgehealth.example", "stage": "Series A", "amount": "$18M",
        "source": "Google News · Fierce Healthcare", "days_ago": 2, "b2b": True,
        "headline": "Carebridge Health lands $18M Series A for HIPAA-compliant patient intake software",
        "one_liner": "Patient intake and scheduling software for clinics and health systems",
        "brief": "Carebridge Health sells patient-intake software to clinics and health systems, so it handles PHI. "
                 "It claims HIPAA compliance but no SOC 2, and is hiring a Privacy & Compliance Lead for SOC 2 readiness.",
        "angle": "Health systems will ask for SOC 2 on top of HIPAA; your new Privacy & Compliance Lead could get there fast with Sprinto.",
        "pages": {
            "/": ("Carebridge Health | Patient intake for clinics",
                  """Carebridge is the HIPAA-compliant patient intake platform for clinics and health systems.
                  Digital forms, insurance capture and scheduling that write straight into your EHR.
                  Used by 900 clinics. Enterprise plan for health systems with SSO and SAML, custom integrations and an SLA.
                  Patient data and PHI never leave our encrypted US data centers. Book a demo.""",
                  [("/pricing", "Pricing"), ("/careers", "Careers"), ("/about", "About")]),
            "/pricing": ("Pricing | Carebridge", """Clinic plan per provider per month. Health system plan: contact sales for enterprise pricing,
                         SSO and dedicated onboarding.""", NAV),
            "/careers": ("Careers | Carebridge", "We're hiring across product, security and customer success. All roles are on Lever.",
                         [("https://jobs.lever.co/carebridgehealth", "View open roles")]),
            "/about": ("About | Carebridge", """Carebridge Health was founded by clinicians. We are 35 people in Boston.
                       Dana Whitfield, CEO""", NAV),
        },
        "ats": ("lever", "carebridgehealth", [
            ("Privacy & Compliance Lead", "Own HIPAA compliance and lead SOC 2 readiness as we sell to larger health systems."),
            ("Security Engineer", "Harden our AWS infrastructure and run vulnerability management."),
            ("Customer Success Manager", "Onboard new clinics."),
        ]),
        "search": {
            "size": [("Carebridge Health | Wellfound", "https://wellfound.com/company/carebridge-health",
                      "Carebridge Health. Patient intake software. 11-50 employees. Boston.")],
            "leaders": [("Omar Siddiqui - Head of Security - Carebridge Health | LinkedIn",
                         "https://www.linkedin.com/in/omar-siddiqui-demo", "Head of Security at Carebridge Health.")],
        },
        "hunter": {"pattern": "{first}", "emails": [
            ("Dana", "Whitfield", "CEO", "dana@carebridgehealth.example", 91, "valid"),
        ], "finder": {("omar", "siddiqui"): ("omar@carebridgehealth.example", 88)}},
    },
    {
        "name": "Stackpilot", "domain": "stackpilot.example", "stage": "Series A", "amount": "$12M",
        "source": "TechCrunch", "days_ago": 3, "b2b": True,
        "headline": "Stackpilot raises $12M Series A for its developer observability platform",
        "one_liner": "Observability platform for engineering teams",
        "brief": "Stackpilot sells observability tooling to engineering teams. No compliance claims yet and no "
                 "compliance hiring, so it is early for Sprinto.",
        "angle": "As Stackpilot starts selling to larger engineering orgs, SOC 2 will come up in every security review.",
        "pages": {
            "/": ("Stackpilot | Observability for engineering teams",
                  """Stackpilot is the observability platform for engineering teams. Traces, logs and metrics in one place.
                  Integrations with Kubernetes, AWS and every major language. Free for small teams.
                  Platform features include alerting, dashboards and an open API for your workflows.""",
                  [("/pricing", "Pricing"), ("/careers", "Careers"), ("/about", "About")]),
            "/pricing": ("Pricing | Stackpilot", """Free: up to 5 users. Team: $29 per user per month with unlimited dashboards.
                         Billed monthly, cancel anytime.""", NAV),
            "/careers": ("Careers | Stackpilot", """Open roles
                         Senior Go Engineer
                         Developer Advocate
                         Product Designer""", NAV),
            "/about": ("About | Stackpilot", """Stackpilot is a team of 18 engineers who love debugging.
                       Hannah Cho — CEO & Co-founder
                       Ravi Menon — CTO & Co-founder""", NAV),
        },
        "search": {"size": [("Stackpilot | Wellfound", "https://wellfound.com/company/stackpilot",
                             "Stackpilot. Developer observability. 11-50 employees.")]},
        "hunter": {"pattern": "{first}", "emails": [],
                   "finder": {("ravi", "menon"): ("ravi@stackpilot.example", 82)}},
    },
    {
        "name": "Peoplegrid", "domain": "peoplegrid.example", "stage": "Series C", "amount": "$85M",
        "source": "Google News · HR Dive", "days_ago": 2, "b2b": True,
        "headline": "Payroll platform Peoplegrid raises $85M Series C",
        "one_liner": "Global payroll and HRIS for mid-size companies",
        "brief": "Peoplegrid runs payroll and HR data for mid-size companies. It already holds SOC 2 and ISO 27001 "
                 "through Vanta, but is hiring a Senior GRC Analyst, so this is a competitive-displacement play.",
        "angle": "You're adding GRC headcount on top of Vanta; Sprinto's done-with-you audits could do more with the same team.",
        "pages": {
            "/": ("Peoplegrid | Payroll and HR for global teams",
                  """Peoplegrid is the payroll and HRIS platform for companies with 100 to 5,000 employees.
                  Run payroll in 40 countries, manage benefits administration and keep employee data in one place.
                  Enterprise customers get SSO, SCIM provisioning, audit logs and a dedicated account manager.
                  Security reviews are easy: visit our trust center.""",
                  [("https://trust.peoplegrid.example/", "Trust center"), ("/careers", "Careers"), ("/about", "About")]),
            "/careers": ("Careers | Peoplegrid", "We're 320 people and growing. Our roles are listed on Ashby.",
                         [("https://jobs.ashbyhq.com/peoplegrid", "See open roles")]),
            "/about": ("About | Peoplegrid", "Peoplegrid has 320 employees across 12 countries. Founded 2018.", NAV),
        },
        "trust": ("Peoplegrid Trust Center",
                  """Peoplegrid Trust Center. Trust center powered by Vanta.
                  Certifications: SOC 2 Type II report available, ISO 27001 certified, GDPR compliant.
                  Request access to our security documentation."""),
        "ats": ("ashby", "peoplegrid", [
            ("Senior GRC Analyst", "Run our ISO 27001 surveillance audits and SOC 2 Type II evidence collection."),
            ("Enterprise Account Executive", "Sell to companies with 1,000+ employees."),
            ("Security Engineer", "Detection and response."),
            ("Payroll Specialist, UK", "Process payroll for UK customers."),
        ]),
        "search": {"size": [("Peoplegrid | LinkedIn", "https://www.linkedin.com/company/peoplegrid",
                             "Peoplegrid | Payroll and HR. Company size: 201-500 employees.")],
                   "g2": [("Peoplegrid Reviews | G2", "https://www.g2.com/products/peoplegrid/reviews",
                           "Peoplegrid is rated 4.5 out of 5 stars by HR teams.")]},
        "hunter": {"pattern": "{first}.{last}", "emails": [
            ("Elena", "Park", "Chief Information Security Officer", "elena.park@peoplegrid.example", 97, "valid"),
            ("Tom", "Becker", "CEO", "tom.becker@peoplegrid.example", 95, "valid"),
        ]},
    },
    {
        "name": "Quillstack", "domain": "quillstack.example", "stage": "Series A", "amount": "$9M",
        "source": "TechCrunch", "days_ago": 1, "b2b": True,
        "headline": "Quillstack raises $9M Series A to bring AI document processing to insurers and banks",
        "one_liner": "AI document processing for insurers and banks",
        "brief": "Quillstack sells AI document processing to insurers and banks, so it processes customer financial "
                 "data. SOC 2 is 'coming soon' and the first security & compliance hire is open.",
        "angle": "Your Head of Security & Compliance role says 'own our first SOC 2 audit'; Sprinto can make that hire's first 90 days.",
        "pages": {
            "/": ("Quillstack | AI document processing",
                  """Quillstack turns insurance claims, loan files and KYC documents into structured data.
                  Built for insurers, banks and lending teams. API-first platform with integrations for Guidewire and Salesforce.
                  Enterprise-grade: SSO, SAML, audit logs. SOC 2 Type II coming soon.
                  Request a demo to see underwriting and claims workflows.""",
                  [("/careers", "Careers"), ("/pricing", "Pricing")]),
            "/pricing": ("Pricing | Quillstack", "Usage-based pricing. Enterprise: contact sales for volume pricing and SLA.", NAV),
            "/careers": ("Careers | Quillstack", "We're hiring. See our Greenhouse board.",
                         [("https://boards.greenhouse.io/quillstack", "Open roles")]),
        },
        "ats": ("greenhouse", "quillstack", [
            ("Head of Security & Compliance",
             "Own our first SOC 2 Type II audit and respond to enterprise security questionnaires from banks."),
            ("Founding Account Executive, Enterprise", "Sell to insurers and banks."),
            ("Machine Learning Engineer", "Document understanding models."),
        ]),
        "search": {"size": [("Quillstack | Wellfound", "https://wellfound.com/company/quillstack",
                             "Quillstack. AI document processing. 11-50 employees.")],
                   "execs": [("Maya Brooks - CEO & Co-founder - Quillstack | LinkedIn",
                              "https://www.linkedin.com/in/maya-brooks-demo", "CEO at Quillstack.")]},
        "hunter": {"pattern": "{first}", "emails": [],
                   "finder": {("maya", "brooks"): ("maya@quillstack.example", 90)}},
    },
    {
        "name": "Orbitdesk", "domain": "orbitdesk.example", "stage": "Series A", "amount": "$14M",
        "source": "Google News · SaaStr", "days_ago": 4, "b2b": True,
        "headline": "Orbitdesk secures $14M Series A for AI customer support software",
        "one_liner": "AI customer support platform for B2B SaaS companies",
        "brief": "Orbitdesk sells AI customer support software to B2B SaaS companies. Its site says nothing about "
                 "compliance, but an Indeed listing shows it hiring an IT Compliance Specialist for SOC 2.",
        "angle": "Your IT Compliance Specialist listing mentions SOC 2 Type II; Sprinto gets most teams audit-ready in weeks.",
        "pages": {
            "/": ("Orbitdesk | AI customer support",
                  """Orbitdesk is the AI customer support platform for B2B SaaS companies.
                  Resolve tickets automatically with integrations for Zendesk, Intercom and Salesforce.
                  Enterprise plan: SSO, SAML, data residency and a 99.95% SLA. Talk to sales.
                  Customer data is processed in the EU and US.""", [("/pricing", "Pricing")]),
            "/pricing": ("Pricing | Orbitdesk", "Starter, Growth and Enterprise plans. Enterprise includes SSO and audit logs. Contact sales.", []),
        },
        "search": {
            "jobs": [("IT Compliance Specialist - Orbitdesk - Austin, TX - Indeed.com", "https://www.indeed.com/viewjob?jk=demo-orbitdesk",
                      "Orbitdesk is hiring an IT Compliance Specialist to help us achieve SOC 2 Type II and manage access reviews."),
                     ("Enterprise Account Executive - Orbitdesk | LinkedIn", "https://www.linkedin.com/jobs/view/demo-orbitdesk-ae",
                      "Orbitdesk is hiring an Enterprise Account Executive.")],
            "size": [("Orbitdesk | LinkedIn", "https://www.linkedin.com/company/orbitdesk",
                      "Orbitdesk. AI support. Company size: 51-200 employees.")],
            "execs": [("Sofia Alvarez - CTO - Orbitdesk | LinkedIn", "https://www.linkedin.com/in/sofia-alvarez-demo",
                       "CTO at Orbitdesk.")],
        },
        "hunter": {"pattern": "{f}{last}", "emails": [
            ("Liam", "Foster", "VP of Engineering", "lfoster@orbitdesk.example", 87, "accept_all"),
        ], "finder": {("sofia", "alvarez"): ("salvarez@orbitdesk.example", 92)}},
    },
    {
        "name": "Meridian Claims", "domain": "meridianclaims.example", "stage": "Series B", "amount": "$32M",
        "source": "Google News · Insurance Journal", "days_ago": 3, "b2b": True,
        "headline": "Insurtech Meridian Claims raises $32M Series B for claims automation software",
        "one_liner": "Claims automation software for property and casualty insurers",
        "brief": "Meridian Claims sells claims automation to P&C insurers. It finished SOC 2 Type I, Type II is "
                 "underway, and it is hiring a Risk & Compliance Manager.",
        "angle": "Congrats on SOC 2 Type I. Sprinto can run Type II and the ISO 27001 your insurer customers will ask for next.",
        "pages": {
            "/": ("Meridian Claims | Claims automation for insurers",
                  """Meridian automates first notice of loss, triage and payouts for property and casualty insurers.
                  Platform with integrations for Guidewire and Duck Creek. Enterprise insurers trust Meridian with policyholder data.
                  Enterprise plan with SSO, SAML and dedicated account manager. Request a demo.""",
                  [("/security", "Security"), ("/careers", "Careers")]),
            "/security": ("Security | Meridian Claims",
                          """Security at Meridian. Our SOC 2 Type I report is completed and available on request, and our SOC 2 Type II audit is underway.
                          Claims data and insurance policyholder information are encrypted in transit and at rest.""", []),
            "/careers": ("Careers | Meridian", "Join us. Open roles are on Workable.",
                         [("https://apply.workable.com/meridianclaims", "Open roles")]),
        },
        "ats": ("workable", "meridianclaims", [
            ("Risk & Compliance Manager", ""), ("Enterprise Sales Director", ""), ("Claims Data Engineer", ""),
        ]),
        "search": {"size": [("Meridian Claims | LinkedIn", "https://www.linkedin.com/company/meridian-claims",
                             "Meridian Claims. Insurtech. Company size: 51-200 employees.")],
                   "g2": [("Meridian Claims Reviews | G2", "https://www.g2.com/products/meridian-claims/reviews",
                           "Meridian Claims is rated 4.6 out of 5 stars. Enterprise claims automation.")]},
        "hunter": {"pattern": "{first}.{last}", "emails": [
            ("Grace", "Lin", "Chief Compliance Officer", "grace.lin@meridianclaims.example", 95, "valid"),
        ]},
    },
    {   # consumer: dropped in the scraping loop
        "name": "Snackbox", "domain": "snackbox.example", "stage": "Series A", "amount": "$15M",
        "source": "Google News · Food Dive", "days_ago": 2, "b2b": None,
        "headline": "Snackbox raises $15M Series A to grow its subscription platform",
        "one_liner": "Monthly snack subscription boxes",
        "pages": {"/": ("Snackbox | Better snacks, delivered",
                        """Snackbox delivers a snack box of healthy treats to your door every month.
                        Shop now and get free shipping on your first box. Add to cart, skip a month anytime.
                        Gift cards available. Download the app to customise your box.""", [])},
    },
    {   # competitor: dropped
        "name": "Auditly", "domain": "auditly.example", "stage": "Series A", "amount": "$11M",
        "source": "TechCrunch", "days_ago": 2, "b2b": True, "competitor": True,
        "headline": "Auditly raises $11M Series A for its compliance automation platform",
        "one_liner": "Compliance automation platform",
        "pages": {"/": ("Auditly | Compliance automation",
                        """Auditly is the compliance automation platform for startups.
                        Get SOC 2 compliant in weeks, not months. Automate your SOC 2, ISO 27001 and HIPAA evidence collection.
                        Integrations with AWS, GitHub and Google Workspace. Book a demo.""", [])},
    },
    {   # existing Sprinto customer: dropped
        "name": "Tallyroute", "domain": "tallyroute.example", "stage": "Series B", "amount": "$27M",
        "source": "Google News · FreightWaves", "days_ago": 5, "b2b": True,
        "headline": "Tallyroute raises $27M Series B for freight logistics software",
        "one_liner": "Freight logistics software for shippers",
        "pages": {"/": ("Tallyroute | Freight software",
                        """Tallyroute is the freight logistics platform for shippers and 3PLs. Integrations with every major carrier.
                        Enterprise customers get SSO and a dedicated account manager. Book a demo.""",
                        [("/security", "Security")]),
                  "/security": ("Security | Tallyroute",
                                """Tallyroute Trust Center. Trust center powered by Sprinto. SOC 2 Type II and ISO 27001 certified.""", [])},
    },
    {   # JavaScript-only site: error
        "name": "Vectorhaus", "domain": "vectorhaus.example", "stage": "Series A", "amount": "$20M",
        "source": "TechCrunch", "days_ago": 1, "b2b": True,
        "headline": "Vectorhaus raises $20M Series A for its vector database",
        "one_liner": "Managed vector database",
        "raw_home": '<!DOCTYPE html><html><head><title>Vectorhaus</title></head><body><div id="root"></div>'
                    '<script src="/app.js"></script></body></html>',
    },
    {   # website can't be found: flagged for human
        "name": "Kitebrook", "domain": None, "stage": "Series A", "amount": "$6M",
        "source": "Google News · Tech.eu", "days_ago": 6, "b2b": True,
        "headline": "Kitebrook raises $6M Series A for procurement software",
        "one_liner": None,
    },
]

# Stage 1 filters these out (or they are duplicates / not funding news)
OTHER_NEWS = [
    ("TechCrunch", "Fernway raises $200M Series D to expand its fleet software globally", 2),
    ("Google News · VentureBeat", "Brightpixel raises $3M seed round for AI design tools", 1),
    ("Google News · Business Insider", "Ledgerlane, accounts payable startup, raises $40M Series B", 1),  # duplicate
    ("TechCrunch", "The best tech gadgets of the year", 1),                                              # not funding
]

BY_NAME = {c["name"].lower(): c for c in COMPANIES}
BY_DOMAIN = {c["domain"]: c for c in COMPANIES if c["domain"]}


def _slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")[:60]


# ------------------------------------------------------------------------------------------
# HTTP handler
# ------------------------------------------------------------------------------------------
def handle(request: httpx.Request) -> httpx.Response:
    host = request.url.host
    path = request.url.path
    try:
        if host == "techcrunch.com":
            return _techcrunch(path)
        if host == "news.google.com":
            return _xml(_rss("Google News", [n for n in _news() if not n[0].startswith("TechCrunch")]))
        if host == "google.serper.dev":
            return _json(_serper(json.loads(request.content or b"{}").get("q", "")))
        if host == "api.hunter.io":
            return _hunter(path, parse_qs(urlparse(str(request.url)).query))
        if host == LLM_HOST:
            return _json(_llm(json.loads(request.content)))
        if host in ("boards-api.greenhouse.io", "api.lever.co", "api.ashbyhq.com", "apply.workable.com"):
            return _ats(host, path)
        if host == "html.duckduckgo.com":
            return _html("<html><body>No results</body></html>")
        return _site(host, path)
    except Exception as e:  # a bug in the sandbox should look like a server error, not crash the run
        return httpx.Response(500, text=f"demo sandbox error: {e}")


def _json(data, status: int = 200) -> httpx.Response:
    return httpx.Response(status, json=data)


def _html(body: str, status: int = 200) -> httpx.Response:
    return httpx.Response(status, text=body, headers={"content-type": "text/html; charset=utf-8"})


def _xml(body: str) -> httpx.Response:
    return httpx.Response(200, text=body, headers={"content-type": "application/rss+xml; charset=utf-8"})


def _not_found() -> httpx.Response:
    return _html("<html><body>Not found</body></html>", 404)


# --- news ------------------------------------------------------------------------------
def _news() -> list[tuple[str, str, int, str, str]]:
    """(source, title, days_ago, link, summary)"""
    out = []
    for c in COMPANIES:
        link = (f"https://techcrunch.com/2026/12/{_slug(c['name'])}/" if c["source"] == "TechCrunch"
                else f"https://news.google.com/rss/articles/{_slug(c['headline'])}")
        out.append((c["source"], c["headline"], c["days_ago"], link, c.get("one_liner") or ""))
    for source, title, days in OTHER_NEWS:
        link = (f"https://techcrunch.com/2026/12/{_slug(title)}/" if source == "TechCrunch"
                else f"https://news.google.com/rss/articles/{_slug(title)}")
        out.append((source, title, days, link, ""))
    return out


def _rss(kind: str, items) -> str:
    parts = []
    for source, title, days, link, summary in items:
        pub = format_datetime(NOW - timedelta(days=days, hours=3))
        t = title if kind == "TechCrunch" else f"{title} - {source.split('· ')[-1]}"
        src = "" if kind == "TechCrunch" else f'<source url="https://example.com">{source.split("· ")[-1]}</source>'
        parts.append(f"<item><title><![CDATA[{t}]]></title><link>{link}</link><pubDate>{pub}</pubDate>"
                     f"<description><![CDATA[{summary}]]></description>{src}</item>")
    return f'<?xml version="1.0"?><rss version="2.0"><channel><title>{kind}</title>{"".join(parts)}</channel></rss>'


def _techcrunch(path: str) -> httpx.Response:
    if path.endswith("/feed/"):
        return _xml(_rss("TechCrunch", [n for n in _news() if n[0] == "TechCrunch"]))
    for c in COMPANIES:   # article pages link to the company's site
        if c["domain"] and path.strip("/").endswith(_slug(c["name"])):
            return _html(_page(c["headline"], f"{c['headline']}. Read more about {c['name']}.",
                               [(f"https://{c['domain']}/", c["name"])]))
    return _not_found()


# --- company websites --------------------------------------------------------------------
def _site(host: str, path: str) -> httpx.Response:
    if host.startswith("trust."):
        c = BY_DOMAIN.get(host[6:])
        if c and c.get("trust"):
            return _html(_page(c["trust"][0], c["trust"][1]))
        return _not_found()
    c = BY_DOMAIN.get(host[4:] if host.startswith("www.") else host)
    if not c:
        return _not_found()
    if c.get("raw_home"):
        return _html(c["raw_home"]) if path in ("", "/") else _not_found()
    page = c["pages"].get(path.rstrip("/") or "/")
    if not page:
        return _not_found()
    title, body, links = page
    return _html(_page(title, body, links))


# --- job boards ----------------------------------------------------------------------------
def _ats(host: str, path: str) -> httpx.Response:
    kind = {"boards-api.greenhouse.io": "greenhouse", "api.lever.co": "lever",
            "api.ashbyhq.com": "ashby", "apply.workable.com": "workable"}[host]
    slug = path.rstrip("/").split("/")[-1] if kind != "greenhouse" else path.split("/boards/")[-1].split("/")[0]
    for c in COMPANIES:
        ats = c.get("ats")
        if ats and ats[0] == kind and ats[1] == slug:
            jobs = ats[2]
            if kind == "greenhouse":
                return _json({"jobs": [{"title": t, "content": f"&lt;p&gt;{d}&lt;/p&gt;",
                                        "absolute_url": f"https://boards.greenhouse.io/{slug}/jobs/{i}"}
                                       for i, (t, d) in enumerate(jobs)]})
            if kind == "lever":
                return _json([{"text": t, "descriptionPlain": d, "hostedUrl": f"https://jobs.lever.co/{slug}/{i}"}
                              for i, (t, d) in enumerate(jobs)])
            if kind == "ashby":
                return _json({"jobs": [{"title": t, "descriptionPlain": d, "jobUrl": f"https://jobs.ashbyhq.com/{slug}/{i}"}
                                       for i, (t, d) in enumerate(jobs)]})
            return _json({"jobs": [{"title": t, "url": f"https://apply.workable.com/{slug}/j/{i}"}
                                   for i, (t, _) in enumerate(jobs)]})
    return _json({"error": "not found"}, 404)


# --- search (Serper) --------------------------------------------------------------------------
def _serper(q: str) -> dict:
    m = re.search(r'"([^"]+)"', q)
    c = BY_NAME.get(m.group(1).lower()) if m else None
    if not c:
        return {"organic": []}
    s = c.get("search", {})
    if "site:indeed.com" in q:
        rows = s.get("jobs", [])
    elif "site:wellfound.com/company" in q:
        rows = s.get("size", [])
    elif "site:g2.com" in q:
        rows = s.get("g2", [])
    elif "site:linkedin.com/in" in q:
        rows = s.get("leaders", []) if "Compliance" in q else s.get("execs", [])
    elif "official site" in q:
        rows = [(f"{c['name']} | Home", f"https://{c['domain']}/", c.get("one_liner") or "")] if c["domain"] else []
    else:
        rows = []
    return {"organic": [{"title": t, "link": l, "snippet": sn} for t, l, sn in rows]}


# --- Hunter.io --------------------------------------------------------------------------------
def _hunter(path: str, qs: dict) -> httpx.Response:
    g = lambda k: (qs.get(k) or [""])[0]
    if path.endswith("/domain-search"):
        c = BY_DOMAIN.get(g("domain"))
        h = (c or {}).get("hunter") or {"pattern": None, "emails": []}
        return _json({"data": {"domain": g("domain"), "pattern": h["pattern"], "emails": [
            {"value": e, "type": "personal", "confidence": conf, "first_name": f, "last_name": l, "position": pos,
             "linkedin": None, "verification": {"status": st}} for f, l, pos, e, conf, st in h["emails"]]}})
    if path.endswith("/email-finder"):
        c = BY_DOMAIN.get(g("domain"))
        found = ((c or {}).get("hunter") or {}).get("finder", {}).get((g("first_name").lower(), g("last_name").lower()))
        if not found:
            return _json({"data": {"email": None, "score": None}})
        return _json({"data": {"email": found[0], "score": found[1], "verification": {"status": None}}})
    if path.endswith("/account"):
        return _json({"data": {"plan_name": "Demo sandbox", "reset_date": "2027-01-16",
                               "requests": {"credits": {"used": 0, "available": 50}}}})
    if path.endswith("/email-verifier"):
        email = g("email")
        dom = email.split("@")[-1]
        known = any(e[3] == email and e[5] == "valid" for e in ((BY_DOMAIN.get(dom) or {}).get("hunter") or {}).get("emails", []))
        finder = any(v[0] == email for v in ((BY_DOMAIN.get(dom) or {}).get("hunter") or {}).get("finder", {}).values())
        return _json({"data": {"email": email, "status": "valid" if known or finder else "accept_all"}})
    return _json({"errors": [{"details": "not found"}]}, 404)


# --- LLM (OpenAI-compatible) ----------------------------------------------------------------
def _llm(body: dict) -> dict:
    prompt = body["messages"][-1]["content"]
    task = re.match(r"TASK: (\w+)", prompt)
    task = task.group(1) if task else ""
    if task == "stage1":
        out = _llm_stage1(prompt)
    elif task == "page":
        out = _llm_page(prompt)
    elif task == "summary":
        out = _llm_summary(prompt)
    elif task == "draft":
        out = _llm_draft(prompt)
    elif task == "edit_summary":
        out = _llm_edit_summary(prompt)
    elif task == "style_rules":
        out = _llm_style_rules(prompt)
    elif task == "disagreement":
        out = _llm_disagreement(prompt)
    else:
        out = {}
    return {"id": "demo", "object": "chat.completion", "model": body.get("model"),
            "choices": [{"index": 0, "message": {"role": "assistant", "content": json.dumps(out)},
                         "finish_reason": "stop"}]}


def _llm_stage1(prompt: str) -> dict:
    results = []
    block = prompt.split("Headlines:", 1)[-1]
    for line in block.strip().splitlines():
        m = re.match(r"(\d+)\. (.*?) \|\|", line)
        if not m:
            continue
        i, title = int(m.group(1)), m.group(2)
        c = next((c for c in COMPANIES if title.lower().startswith(c["name"].lower())
                  or f" {c['name'].lower()} " in f" {title.lower()} "), None)
        if c:
            results.append({"i": i, "company": c["name"], "stage": c["stage"], "amount": c["amount"],
                            "b2b_software": c["b2b"], "website": f"https://{c['domain']}/" if c["domain"] else None,
                            "one_liner": c.get("one_liner")})
            continue
        stage = re.search(r"Series ([A-H])|seed", title, re.I)
        name = re.match(r"([A-Z]\w+)", title)
        if stage and name and re.search(r"raises", title):
            st = "Seed" if stage.group(0).lower() == "seed" else ("Series D+" if stage.group(1) > "C" else f"Series {stage.group(1)}")
            results.append({"i": i, "company": name.group(1), "stage": st, "amount": None, "b2b_software": True,
                            "website": None, "one_liner": None})
    return {"results": results}


def _llm_page(prompt: str) -> dict:
    from . import evidence, rubric   # local import: demo is imported by fetch
    m = re.search(r"page \(([^:]+): (\S+)\) and extract", prompt)
    kind, url = (m.group(1), m.group(2)) if m else ("home", "")
    text = prompt.split("PAGE TEXT:", 1)[-1]
    host = urlparse(url).netloc
    c = BY_DOMAIN.get(host[6:] if host.startswith("trust.") else host) or {}
    ev = evidence.new_evidence(None, None, "", "")
    evidence.extract_rules(ev, text, url, kind, c.get("domain") or "")
    pick = lambda d: {"value": ev[d]["value"], "evidence": (ev[d]["evidence"] or [{}])[0].get("text"),
                      "roles": ev[d].get("roles", [])}
    people = []
    for ln in text.splitlines():
        pm = re.match(r"^\s*([A-Z][a-z]+ [A-Z][a-z]+)\s*[—,-]\s*(.+)$", ln.strip())
        if pm and rubric.poc_tier(pm.group(2)):
            people.append({"name": pm.group(1), "title": pm.group(2).strip()})
    comp = ev["compliance"]
    return {
        "one_liner": c.get("one_liner"),
        "b2b_software": {"value": c.get("b2b") if kind == "home" and c.get("b2b") is not None else ev["b2b_software"]["value"],
                         "evidence": (ev["b2b_software"]["evidence"] or [{}])[0].get("text") or c.get("one_liner")},
        "is_compliance_vendor": bool(c.get("competitor")),
        "enterprise_focus": pick("enterprise_focus"),
        "compliance": {"status": comp["value"] or "not_mentioned", "frameworks": comp["frameworks"],
                       "trust_center_provider": comp["provider"], "evidence": (comp["evidence"] or [{}])[0].get("text")},
        "regulated_data": {"areas": ev["regulated_data"]["areas"],
                           "evidence": (ev["regulated_data"]["evidence"] or [{}])[0].get("text")},
        "compliance_hiring": pick("compliance_hiring"), "jd_compliance": pick("jd_compliance"),
        "security_hiring": pick("security_hiring"), "enterprise_sales_hiring": pick("enterprise_sales_hiring"),
        "people": people,
    }


def _llm_summary(prompt: str) -> dict:
    m = re.search(r"about (.+?) \(", prompt)
    c = BY_NAME.get(m.group(1).lower(), {}) if m else {}
    return {"summary": c.get("brief") or f"{m.group(1) if m else 'This company'} raised a round recently.",
            "angle": c.get("angle")}


# --- fake drafting LLM (phase 2/3) -----------------------------------------------------------
# Behaves like an untrained model at first (small-talk opener, generic Sprinto paragraph) and
# learns the way the real one should: examples in the prompt drop the opener, an approved rule
# about the generic paragraph drops that. Meridian Claims always gets one invented fact, so the
# demo shows the claim check holding a draft.
DRAFT_PREF = ["compliance_hiring#roles", "compliance#status", "jd_compliance#0", "security_hiring#roles",
              "regulated_data#areas", "enterprise_focus#0", "funding#0"]


def _llm_draft(prompt: str) -> dict:
    ev = dict(re.findall(r"^\[([\w#]+)\] [^:]+: (.+?)(?: \(source: [^)]*\))?$", prompt, re.M))
    company = re.search(r" at (.+?)\.\n", prompt).group(1)
    to = re.search(r" to (.+?), ", prompt).group(1)
    first = to.split()[0] if not to.startswith("the ") else company
    sender = re.search(r"ending with the sign-off '(.+?)'", prompt).group(1)
    cta = re.search(r'Call to action to end with: "(.+?)"', prompt).group(1)
    learned_examples = "EXAMPLES of emails" in prompt
    rules = prompt.split("STYLE RULES", 1)[1].split("Hard rules", 1)[0].lower() if "STYLE RULES" in prompt else ""
    claims, sentences = [], []
    for i in DRAFT_PREF:
        if i in ev and len(sentences) < 2:
            t = ev[i]
            if i.endswith("#roles"):
                s = f"I saw {company} is hiring for {t.split(': ', 1)[-1].split(';')[0].strip()}."
            elif i == "compliance#status":
                s = f"Your site says {t}."
            elif i == "regulated_data#areas":
                s = f"{company} handles sensitive data ({t.split(': ', 1)[-1]})."
            else:
                s = f"I read that \"{t[:90].strip()}\"."
            sentences.append(s)
            claims.append({"text": s, "evidence_id": i})
    if company == "Meridian Claims":
        s = "I also read that Meridian Claims recently expanded into 12 new countries."
        sentences.append(s)
        claims.append({"text": s, "evidence_id": "about#0"})
    fact = ev.get("sprinto#0", "Sprinto automates compliance")
    claims.append({"text": fact, "evidence_id": "sprinto#0"})
    parts = [f"Hi {first},"]
    if not learned_examples:
        parts.append("Hope your week is off to a great start!")
    parts.append(" ".join(sentences))
    parts.append(f"{fact}, so the audit work does not land on one person.")
    if "generic" not in rules:
        parts.append("We work with hundreds of fast-growing teams like yours, and we would love to show you "
                     "how a modern compliance program can become a growth lever instead of a cost centre.")
    parts += [cta, sender]
    subject = f"{company} and your audit" if "short" not in rules else f"{company} audit"
    return {"subject": subject, "body": "\n\n".join(parts), "claims": claims}


def _llm_edit_summary(prompt: str) -> dict:
    from .outreach import learner
    before = prompt.split("AI DRAFT:", 1)[1].split("WHAT THEY SENT:", 1)[0].strip()
    after = prompt.split("WHAT THEY SENT:", 1)[1].rsplit("Return JSON", 1)[0].strip()
    return {"summary": learner.rule_summary(before, after)}


def _llm_disagreement(prompt: str) -> dict:
    """Sandbox judge: the rule-based categories, and a score that weighs each kind of change."""
    from .outreach import disagreement
    before = prompt.split("AI DRAFT:", 1)[1].split("WHAT THEY SENT:", 1)[0].strip()
    after = prompt.split("WHAT THEY SENT:", 1)[1].rsplit("Return JSON", 1)[0].strip()
    j = disagreement.rule_judge(before, after)
    weight = {"opener": 8, "sprinto_pitch": 15, "subject": 6, "length": 8, "signoff": 4, "cta": 8,
              "structure": 10, "personalization": 15, "claims": 20, "tone": 10, "other": 3}
    return {"score": min(100, sum(weight.get(c, 5) for c in j["categories"])), "categories": j["categories"],
            "reasons": j["reasons"], "summary": j["summary"]}


def _llm_style_rules(prompt: str) -> dict:
    from .outreach import learner
    notes = re.findall(r"^- (.+)$", prompt.split("Existing rules", 1)[0], re.M)
    existing = prompt.split("Existing rules (do not repeat):", 1)[1].split("\n", 1)[0].lower()
    return {"rules": [r for r in learner._rule_fallback(notes) if r["rule"].lower() not in existing]}


def enable() -> None:
    """Point the whole engine at this sandbox: its own database, fake keys, intercepted HTTP."""
    from . import ai, config, contacts, fetch
    config.DEMO = True
    config.DB_PATH = config.ROOT / "data" / "demo.db"
    config.LLM_BASE_URL, config.LLM_API_KEY, config.LLM_MODEL = f"https://{LLM_HOST}/v1", "demo", "demo-sandbox"
    config.SERPER_API_KEY = "demo"
    config.HUNTER_API_KEY = "demo"
    config.HUNTER_VERIFY = True
    contacts._account_cache = (0.0, None)
    fetch.reset()
    ai.reset()
