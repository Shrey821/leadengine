"""Learning simulation on dummy data: does the feedback loop bring the disagreement score down?

  python -m leadengine learn-sim [--n 60] [--seed 7]

What it does, entirely offline, in its own database (data/sim.db, rebuilt every time):
  * Generates N fictional companies across 12 segments: Series A / B / C x healthcare / fintech /
    HR (employee data) / developer tools, with employee counts, open roles, frameworks and a POC.
  * A simulated salesperson has a hidden preferred email per segment (greeting, length, which fact
    leads, sign-off, subject, call to action, whether to keep the Sprinto line) and rewrites every
    AI draft into it, with a little random noise.
  * A stand-in LLM drafts each email. It copies style from the EXAMPLES and CORRECTIONS it is given
    (greeting, sign-off, subject pattern, length, fact order...), the way a real LLM follows few-shot
    examples. With nothing retrieved it writes a generic draft.
  * The real code does the rest: drafter.generate -> claim check -> disagreement score -> email memory
    -> retrieval for the next lead. Companies are processed one by one, in the same order, three times:
        none     no learning (every draft is generic)
        simple   the old retrieval (same POC tier + same lead signal)
        hybrid   the new retrieval (stage, size, industry, signals, POC + BM25 keywords, RRF)
Reported: mean disagreement per block of 10 emails, first vs last block, and retrieval precision
(the share of retrieved examples that come from the lead's own segment).

What it proves and what it does not: it checks the mechanics end to end and shows that retrieving the
right neighbours is what lowers disagreement. The salesperson and the LLM are simulated, so the size
of the drop says nothing about real salespeople or a real model."""
from __future__ import annotations

import random
import re
import statistics
from pathlib import Path

from . import ai, config, db

STAGES = {"Series A": (15, 50), "Series B": (60, 200), "Series C": (220, 600)}
INDUSTRIES = {
    "Healthcare": {"area": "Health data (PHI)", "fw": "HIPAA", "products": ["patient intake", "clinic scheduling",
                   "care coordination", "remote monitoring", "lab results"], "words": "clinics patients health systems"},
    "Financial services": {"area": "Financial services", "fw": "PCI DSS", "products": ["accounts payable",
                           "card issuing", "lending", "treasury", "expense management"], "words": "finance teams banks payments"},
    "Employee data": {"area": "Employee data", "fw": None, "products": ["payroll", "HRIS", "benefits",
                      "recruiting", "performance reviews"], "words": "HR teams employees people ops"},
    "Developer tools": {"area": None, "fw": None, "products": ["observability", "feature flags", "CI pipelines",
                        "API gateways", "code review"], "words": "engineering teams developers infrastructure"},
}
PREFIX = ["Nova", "Brook", "Cedar", "Atlas", "Lumen", "Harbor", "Quartz", "Pine", "Vela", "Orchid", "Summit", "Fable",
          "Ridge", "Kepler", "Marble", "Juniper", "Tidal", "Ember", "Willow", "Cobalt"]
SUFFIX = ["ly", "stack", "base", "works", "grid", "path", "loop", "wise", "hub", "ware"]
FIRST = ["Asha", "Ben", "Chloe", "Dev", "Elif", "Farah", "Gabe", "Hana", "Ivan", "Jia", "Kofi", "Lena", "Mateo",
         "Nina", "Omar", "Priya", "Quinn", "Rosa", "Sami", "Tara"]
LAST = ["Shah", "Ortiz", "Klein", "Mensah", "Novak", "Rao", "Silva", "Tan", "Weber", "Young"]
TITLES = {1: "Head of Compliance", 3: "CTO", 4: "CEO & Co-founder"}
ROLES = {"Healthcare": "Privacy & Compliance Lead", "Financial services": "Compliance Manager",
         "Employee data": "GRC Analyst", "Developer tools": "Security Engineer"}

# The salesperson's hidden style per stage (tone/length) ...
STYLE = {
    "Series A": {"greet": "Hey", "n": 1, "signoff": "Cheers,", "subject": "{name} x SOC 2", "sprinto": True, "extra": None},
    "Series B": {"greet": "Hi", "n": 2, "signoff": "Best,", "subject": "Compliance at {name}", "sprinto": True, "extra": None},
    "Series C": {"greet": "Hello", "n": 2, "signoff": "Kind regards,", "subject": "{name}: audit timeline",
                 "sprinto": True, "extra": "Happy to share how teams your size plan the audit timeline."},
}
# ... and per industry (which fact leads).
DATA_FIRST = {"Healthcare", "Financial services"}


# --- dummy companies ---------------------------------------------------------------------------
def make_companies(n: int, rng: random.Random) -> list[dict]:
    segs = [(s, i) for s in STAGES for i in INDUSTRIES]
    out, used = [], set()
    for k in range(n):
        stage, ind = segs[k % len(segs)]
        info = INDUSTRIES[ind]
        while True:
            name = rng.choice(PREFIX) + rng.choice(SUFFIX)
            if name not in used:
                used.add(name)
                break
        lo, hi = STAGES[stage]
        emp = rng.randint(lo, hi)
        product = rng.choice(info["products"])
        tier = rng.choice({"Series A": [4, 4, 3], "Series B": [3, 1], "Series C": [1, 1, 3]}[stage])
        dom = name.lower() + ".example"
        ev = {
            "company_size": {"value": f"{emp} employees", "min": emp,
                             "evidence": [{"text": f"LinkedIn: {name}. {emp} employees.", "url": f"https://www.linkedin.com/company/{name.lower()}"}]},
            "compliance_hiring": {"value": True, "roles": [ROLES[ind]],
                                  "evidence": [{"text": f"Open roles: {ROLES[ind]}", "url": f"https://{dom}/careers"}]},
        }
        if info["area"]:
            ev["regulated_data"] = {"value": True, "areas": [info["area"]],
                                    "evidence": [{"text": f"{name} handles {info['area'].lower()} for {info['words']}",
                                                  "url": f"https://{dom}/"}]}
        fws = ["SOC 2"] + ([info["fw"]] if info["fw"] else [])
        ev["compliance"] = {"value": "in_progress", "frameworks": fws,
                            "evidence": [{"text": f"We are working toward {' and '.join(fws)}", "url": f"https://{dom}/security"}]}
        _vary_signals(ev, name, dom, stage)
        out.append({"name": name, "domain": dom, "stage": stage, "industry": ind, "employees": emp, "tier": tier,
                    "one_liner": f"{product.capitalize()} software for {info['words']}", "evidence": ev,
                    "contact": {"name": f"{rng.choice(FIRST)} {rng.choice(LAST)}", "title": TITLES[tier], "tier": tier}})
    rng.shuffle(out)
    return out


# Optional signals, so dummy leads differ in score like real ones (later stages sell upmarket more often).
# Drawn from a generator seeded by the company name, so the simulation's own random sequence is unchanged.
OPTIONAL = {
    "enterprise_focus": (0.15, 0.4, 0.6, "Enterprise plan with SSO/SAML, SLAs and audit logs", "/pricing"),
    "jd_compliance": (0.2, 0.3, 0.35, "Job post: 'help us get SOC 2 audit-ready and answer security questionnaires'", "/careers"),
    "security_hiring": (0.1, 0.3, 0.5, "Open roles: Security Engineer", "/careers"),
    "enterprise_sales_hiring": (0.05, 0.25, 0.5, "Open roles: Enterprise Account Executive", "/careers"),
}


def _vary_signals(ev: dict, name: str, dom: str, stage: str) -> None:
    r = random.Random(f"signals:{name}")
    col = {"Series A": 0, "Series B": 1, "Series C": 2}[stage]
    for key, (*p, text, path) in OPTIONAL.items():
        hit = r.random() < p[col]
        ev[key] = {"value": hit, "evidence": [{"text": text, "url": f"https://{dom}{path}"}] if hit else []}
        if hit and key.endswith("_hiring"):
            ev[key]["roles"] = [text.split(": ", 1)[1]]


def rubric_score(c: dict) -> dict:
    """The real 100-point ICP rubric applied to the dummy evidence."""
    from . import rubric
    ev = {"funding_stage": {"value": c["stage"]}, "b2b_software": {"value": True},
          "regulated_data": {"value": False, "areas": []}, **c["evidence"]}
    for key in OPTIONAL:
        ev.setdefault(key, {"value": False})
    return rubric.score(ev)


def save(c: dict, run_id: int) -> int:
    sc = rubric_score(c)
    cid = db.save_company({"name": c["name"], "website": f"https://{c['domain']}/", "domain": c["domain"],
                           "run_id": run_id, "source": "sim", "source_url": "https://news.example/x",
                           "headline": f"{c['name']} raises {c['stage']}", "funding_stage": c["stage"],
                           "status": "qualified", "score": sc["score"], "tier": sc["tier"],
                           "confidence": sc["confidence"], "breakdown": sc["breakdown"], "reasons": sc["reasons"],
                           "icp_fit": int(sc["score"] >= config.MIN_ICP_SCORE),
                           "one_liner": c["one_liner"], "evidence": c["evidence"]})
    first, last = c["contact"]["name"].split()
    db.save_contacts(cid, run_id, [{**c["contact"], "role": "POC", "email": f"{first.lower()}@{c['domain']}",
                                    "email_source": "sim", "email_status": "valid", "is_primary": True}])
    return cid


# --- sentences both the 'LLM' and the 'human' use ------------------------------------------------
def facts(name: str, ev_lines: dict[str, str]) -> dict[str, tuple[str, str]]:
    """Evidence id -> (sentence, id) from the [id] lines of the draft prompt."""
    out = {}
    if "compliance_hiring#roles" in ev_lines:
        role = ev_lines["compliance_hiring#roles"].split(": ", 1)[-1].split(";")[0].strip()
        out["hire"] = (f"I saw {name} is hiring a {role}.", "compliance_hiring#roles")
    if "regulated_data#areas" in ev_lines:
        area = ev_lines["regulated_data#areas"].split(": ", 1)[-1].split(",")[0].strip().lower()
        out["data"] = (f"{name} handles {area if 'data' in area else area + ' data'}.", "regulated_data#areas")
    if "compliance#status" in ev_lines:
        out["status"] = (f"Your site says {ev_lines['compliance#status'].replace(name + ' is ', 'you are ')}.",
                         "compliance#status")
    return out


def ordered(f: dict, data_first: bool) -> list[tuple[str, str]]:
    order = ["data", "hire", "status"] if data_first else ["hire", "data", "status"]
    return [f[k] for k in order if k in f]


def human_version(c: dict, sender: str, fact_text: str, rng: random.Random) -> tuple[str, str]:
    st = STYLE[c["stage"]]
    ev_lines = {"compliance_hiring#roles": "Open roles: " + c["evidence"]["compliance_hiring"]["roles"][0]}
    if "regulated_data" in c["evidence"]:
        ev_lines["regulated_data#areas"] = "Handles: " + c["evidence"]["regulated_data"]["areas"][0]
    ev_lines["compliance#status"] = f"{c['name']} is working toward " + ", ".join(c["evidence"]["compliance"]["frameworks"])
    sents = [s for s, _ in ordered(facts(c["name"], ev_lines), c["industry"] in DATA_FIRST)][:st["n"]]
    para = " ".join(sents)
    if rng.random() < 0.3:   # people never write the same email twice
        para = para.replace("I saw", rng.choice(["I noticed", "Looks like"]), 1)
    first = c["contact"]["name"].split()[0]
    parts = [f"{st['greet']} {first},", para]
    if st["sprinto"]:
        parts.append(f"{fact_text}, so the audit work does not land on one person.")
    if st["extra"]:
        parts.append(st["extra"])
    from .outreach import settings   # every style ends with the configured call to action (booking link)
    parts += [settings.CALL_TO_ACTION, f"{st['signoff']}\n{sender}"]
    return st["subject"].format(name=c["name"]), "\n\n".join(parts)


# --- the stand-in LLM ------------------------------------------------------------------------------
def _majority(values, default):
    values = [v for v in values if v is not None]
    return statistics.mode(values) if values else default


def _examples(prompt: str) -> list[dict]:
    if "EXAMPLES of emails" not in prompt:
        return []
    block = prompt.split("EXAMPLES of emails", 1)[1].split("\n", 1)[1]
    block = re.split(r"\nCORRECTIONS |\nHard rules:", block)[0]
    out = []
    for chunk in block.split("\n---\n"):
        text = re.sub(r"^\[similar:[^\]]*\]\n", "", chunk.strip())
        subj = re.match(r"Subject: (.*)", text)
        body = text.split("\n\n", 1)[1] if "\n\n" in text else text
        paras = [p.strip() for p in body.split("\n\n") if p.strip()]
        if not paras:
            continue
        lines = body.strip().splitlines()
        out.append({"subject": subj.group(1).strip() if subj else "", "paras": paras,
                    "greet": paras[0].split()[0], "signoff": lines[-2].strip() if len(lines) >= 2 else None})
    return out


def _subject_template(s: str) -> str | None:
    if s.endswith(" x SOC 2"):
        return "{name} x SOC 2"
    if s.startswith("Compliance at "):
        return "Compliance at {name}"
    if s.endswith(": audit timeline"):
        return "{name}: audit timeline"
    return None


def llm_draft(prompt: str) -> dict:
    ev = dict(re.findall(r"^\[([\w#]+)\] [^:]+: (.+?)(?: \(source: [^)]*\))?$", prompt, re.M))
    name = re.search(r" at (.+?)\.\n", prompt).group(1)
    to = re.search(r" to (.+?), ", prompt).group(1)
    first = to.split()[0] if not to.startswith("the ") else name
    sender = re.search(r'sign-off, each part on its own line: "[^"]*", "(.+?)"', prompt).group(1)   # D111 prompt
    cta = re.search(r'Call to action to end with: "(.+?)"', prompt).group(1)
    fact = ev.get("sprinto#0", "Sprinto automates compliance")
    exs = _examples(prompt)
    corrections = prompt.split("CORRECTIONS", 1)[1].split("Hard rules", 1)[0].lower() if "CORRECTIONS" in prompt else ""
    f = facts(name, ev)
    # Style learnt from the examples (majority vote), else generic defaults.
    greet = _majority([e["greet"] for e in exs], "Hi")
    from .outreach.drafter import PROBLEM_LINE
    proof_id = next((k for k, v in ev.items() if k.startswith("sprinto#") and re.search(r"compan|trusted", v, re.I)), None)
    proof = ev.get(proof_id) if proof_id else None
    # With nothing retrieved the draft follows the standard template (trigger, problem, value, proof, ask, "Best,").
    signoff = _majority([e["signoff"] for e in exs], "Best,")
    subject_t = _majority([_subject_template(e["subject"]) for e in exs], "{name} + SOC 2")
    data_first = _majority([e["paras"][1].split(" ", 2)[1] == "handles" if len(e["paras"]) > 1 else None
                            for e in exs], False)
    n_sent = _majority([len(re.findall(r"[.!?](?:\s|$)", e["paras"][1])) if len(e["paras"]) > 1 else None
                        for e in exs], 2)
    keep_fact = _majority([any(p.startswith(fact[:20]) for p in e["paras"]) for e in exs], True)
    extra = _majority([next((p for p in e["paras"] if "audit timeline" in p), None) for e in exs], None)
    ask = _majority([next((p for p in e["paras"] if p.endswith("?")), None) for e in exs], cta)
    keep_problem = _majority([PROBLEM_LINE in e["paras"] for e in exs], True)
    keep_proof = bool(proof) and _majority([any(p.startswith(proof[:25]) for p in e["paras"]) for e in exs], True)
    chosen = ordered(f, data_first)[:max(1, n_sent)]
    parts = [f"{greet} {first},", " ".join(s for s, _ in chosen)]
    if keep_problem:
        parts.append(PROBLEM_LINE)
    if keep_fact:
        parts.append(f"{fact}, so the audit work does not land on one person.")
    if keep_proof:
        parts.append(proof.rstrip(".") + ".")
    if extra:
        parts.append(extra)
    parts.append(ask)
    parts.append(f"{signoff}\n{sender}" if signoff else sender)
    claims = [{"text": s, "evidence_id": i} for s, i in chosen]
    if keep_fact:
        claims.append({"text": fact, "evidence_id": "sprinto#0"})
    if keep_proof:
        claims.append({"text": proof.rstrip("."), "evidence_id": proof_id})
    return {"subject": subject_t.format(name=name), "body": "\n\n".join(parts), "claims": claims}


def sim_llm(prompt: str, log=print, retries: int = 2, **_) -> dict | None:
    from . import demo
    task = (re.match(r"TASK: (\w+)", prompt) or [None, ""])[1]
    if task == "draft":
        return llm_draft(prompt)
    if task == "disagreement":
        return demo._llm_disagreement(prompt)
    if task == "edit_summary":
        return demo._llm_edit_summary(prompt)
    if task == "style_rules":
        return demo._llm_style_rules(prompt)
    return None


# --- the experiment ----------------------------------------------------------------------------------
def segment(c: dict) -> tuple[str, str]:
    return c.get("funding_stage") or c.get("stage"), ((c.get("evidence") or {}).get("regulated_data") or {}).get(
        "areas", ["none"])[0] if "regulated_data" in (c.get("evidence") or {}) else "none"


FRESH = 10   # extra dummy leads, left unsent with AI drafts, for the live demo of review -> send -> learn


def add_fresh_leads(fresh: list[dict], log=print) -> None:
    """Today's dummy leads: ranked, each with an AI draft built from the learned history, nothing sent."""
    from .outreach import drafter
    rid = db.start_run("dummy leads")
    fresh = sorted(fresh, key=lambda c: -rubric_score(c)["score"])   # ranked like a real run
    ids = [save(c, rid) for c in fresh]
    db.set_ranks(rid, ids)
    for cid in ids:
        drafter.create_draft(cid, log=lambda *_: None)
    db.finish_run(rid, "done", {"dummy_leads": len(ids), "drafted": len(ids), "icp_fit": len(ids),
                                "with_email": len(ids)})
    log(f"Dummy dataset: {len(ids)} fresh leads with drafts waiting for review (Top 10).")


def run_mode(mode: str, companies: list[dict], seed: int, log=print, db_dir: Path | None = None,
             fresh: list[dict] | None = None) -> dict:
    from .outreach import drafter, learner, settings, store
    from . import dataset
    folder = Path(db_dir or config.ROOT / "data")
    # The hybrid run becomes the dummy dataset (dashboard: serve --dummy); the other two are for comparison.
    path = folder / ("dummy.db" if mode == "hybrid" else f"sim-{mode}.db")
    if path.resolve() == dataset.REAL_DB.resolve():
        raise dataset.DummyDataError("learn-sim never writes to the real database")
    for p in (path, Path(str(path) + "-wal"), Path(str(path) + "-shm")):
        p.unlink(missing_ok=True)
    config.DB_PATH = path
    db.init()
    dataset.mark_dummy()
    rid = db.start_run("learn-sim")
    settings.RETRIEVAL_MODE = "simple" if mode == "simple" else "hybrid"
    rng = random.Random(seed)
    fact_text = settings.SPRINTO_FACTS[0] if settings.SPRINTO_FACTS else "Sprinto automates compliance"
    seg_of: dict[int, tuple] = {}
    scores, precision, rows = [], [], []
    for i, c in enumerate(companies):
        cid = save(c, rid)
        company = db.get_company(cid)
        seg_of[cid] = (c["stage"], c["industry"])
        g = drafter.generate(company, company["poc"], learning=(mode != "none"), exclude_company=cid,
                             log=lambda *_: None)
        if g["retrieval"]:
            ex = [r for r in g["retrieval"] if r["used_as"] == "example"]
            precision.append(sum(seg_of[r["company_id"]] == seg_of[cid] for r in ex) / len(ex))
        gate = {"signal": g["signal"], "poc_tier": g["poc_tier"], "retrieval": g["retrieval"]}
        did = store.add_draft(cid, company["poc"]["id"], g["subject"], g["body"], g["claims"], created_by="ai",
                              source=g["source"], gate=gate, examples=g["examples"], rules=g["rules"])
        hs, hb = human_version(c, settings.SENDER_NAME, fact_text, rng)
        hid = store.add_draft(cid, company["poc"]["id"], hs, hb, g["claims"], created_by="human", source="human",
                              status="sent", gate=gate, examples=g["examples"], rules=g["rules"])
        ai_text, final = learner.as_text(g["subject"], g["body"]), learner.as_text(hs, hb)
        sid = store.add_send(draft_id=hid, company_id=cid, contact_id=company["poc"]["id"], provider="sim",
                             to_email=company["poc"]["email"], to_email_status="verified", subject=hs,
                             ai_text=ai_text, final_text=final, edit_ratio=learner.edit_ratio(ai_text, final),
                             send_mode="manual", outcome="delivered")
        store.set_draft_status(did, "sent")
        d = learner.capture(sid, log=lambda *_: None)
        scores.append(d["score"])
        rows.append({"n": i + 1, "company": c["name"], "segment": f"{c['stage']} · {c['industry']}",
                     "score": d["score"], "examples": len([r for r in g["retrieval"] if r["used_as"] == "example"])})
    db.finish_run(rid, "done", {"sim_mode": mode, "emails": len(scores)})
    if mode == "hybrid" and db_dir is None:   # keep the companies scraped live into the dummy data on 2026-12-18
        dataset.import_snapshot()
    if mode == "hybrid" and fresh:
        add_fresh_leads(fresh, log)
    blocks = [round(statistics.mean(scores[j:j + 10]), 1) for j in range(0, len(scores), 10)]
    return {"mode": mode, "scores": scores, "blocks": blocks, "mean": round(statistics.mean(scores), 1),
            "first10": blocks[0], "last10": round(statistics.mean(scores[-10:]), 1),
            "precision": round(statistics.mean(precision), 2) if precision else None, "rows": rows}


def run(n: int = 60, seed: int = 7, log=print, write_report: bool = True, db_dir: Path | None = None) -> dict:
    saved = (config.DEMO, config.DB_PATH, ai.enabled, ai.ask_json)
    from .outreach import settings
    saved_mode = settings.RETRIEVAL_MODE
    config.DEMO = True                       # no network, fake sender: nothing can leave this machine
    ai.enabled, ai.ask_json = (lambda: True), sim_llm
    try:
        everything = make_companies(n + (FRESH if db_dir is None else 0), random.Random(seed))
        companies, fresh = everything[:n], everything[n:]
        results = {m: run_mode(m, companies, seed, log, db_dir, fresh) for m in ("none", "simple", "hybrid")}
    finally:
        config.DEMO, config.DB_PATH, ai.enabled, ai.ask_json = saved
        settings.RETRIEVAL_MODE = saved_mode
    lines = [f"Learning simulation · {n} dummy companies, 12 segments, seed {seed}",
             "Mean disagreement (0-100, lower is better) per block of 10 emails:", ""]
    head = "                 " + " ".join(f"{f'#{j * 10 + 1}-{min(n, j * 10 + 10)}':>8}" for j in range(len(results['none']['blocks'])))
    lines.append(head + "    all  retrieval precision")
    for m, r in results.items():
        label = {"none": "no learning", "simple": "old retrieval", "hybrid": "hybrid RAG"}[m]
        prec = "—" if r["precision"] is None else f"{round(r['precision'] * 100)}% same segment"
        lines.append(f"{label:<16} " + " ".join(f"{b:>8}" for b in r["blocks"]) + f" {r['mean']:>6}  {prec}")
    h, s0 = results["hybrid"], results["none"]
    lines += ["", f"Hybrid RAG: {h['first10']} → {h['last10']} (first vs last 10 emails); "
                  f"no learning stays at {s0['last10']}; old retrieval ends at {results['simple']['last10']}."]
    for l in lines:
        log(l)
    if write_report:
        out = config.ROOT / "data" / "sim_report.md"
        body = "\n".join(["# " + lines[0], "", "```", *lines[1:], "```", "",
                          "Per email (hybrid RAG):", "", "| # | company | segment | disagreement | examples |",
                          "|---|---|---|---|---|"] +
                         [f"| {r['n']} | {r['company']} | {r['segment']} | {r['score']} | {r['examples']} |"
                          for r in h["rows"]] +
                         ["", "Simulated salesperson and stand-in LLM: this checks the mechanics, not real-world gains.",
                          "Dummy dataset (hybrid run): data/dummy.db, open with `python -m leadengine serve --dummy`. "
                          "Comparison runs: data/sim-none.db, data/sim-simple.db."])
        out.write_text(body, encoding="utf-8")
        log(f"\nReport: {out}")
    return results
