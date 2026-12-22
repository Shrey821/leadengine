"""Email drafter: a personalized cold email built only from saved evidence.

The LLM (Isoquant via ai.py, model DRAFT_MODEL or LLM_MODEL, thinking off) gets a numbered list
of evidence quotes and must return a claims list that cites them. grounding.check() then verifies
every claim and every number in code. Without an LLM a rule-based template does the same job."""
from __future__ import annotations

import re

from .. import ai, config, db, rubric
from . import grounding, learner, retrieval, settings, store

# Which signal leads the email, strongest first (mirrors the rubric weights).
SIGNAL_ORDER = retrieval.SIGNAL_ORDER

# The standard B2B cold-email structure (trigger -> problem -> value -> proof -> one ask). The drafter starts
# from this; once the salesperson's own sent emails exist, their style (examples, corrections, rules) wins.
STANDARD_TEMPLATE = """Subject: short and specific, max 6 words (e.g. "<Company> + SOC 2")
Hi <first name>,
1. Trigger: one specific thing you noticed about them (from EVIDENCE, cited).
2. Problem: what that usually means for a team at their stage, in one sentence (general, no new facts).
3. Value: how Sprinto helps, using one APPROVED FACT (cited).
4. Proof: one more APPROVED FACT, such as how many companies use Sprinto (cited).
5. The call to action, exactly as given.
Best,
<sender name>
<sender title>"""
PROBLEM_LINE = ("At this stage, audit evidence work usually lands on one or two people just as larger customers "
                "start asking for security reports.")

DRAFT_PROMPT = """TASK: draft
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
- Do not add an unsubscribe line or postal address: they are added later.
- Do not put evidence ids like [funding#0] in the email itself: ids go only in "claims".
- End the email with exactly this sign-off, each part on its own line: "Best,", "{sender_name}", "{sender_title}".

Return JSON: {{"subject": "<max 7 words>", "body": "<the email, ending with the sign-off>",
"claims": [{{"text": "<the sentence or phrase from the email>", "evidence_id": "<id from the lists above>"}}]}}"""


def _first_name(contact: dict | None) -> str:
    name = (contact or {}).get("name") or ""
    return name.split()[0] if name.strip() else ""


lead_signal = retrieval.lead_signal


# An evidence id the model left in the text, e.g. " [sprinto#0]" or "[compliance_hiring#roles]".
CITATION_TAG = re.compile(r"[ \t]*\[[a-z_]+#(?:\d+|roles|status|areas)\]")
CLOSING = re.compile(r"(?i)^(best|best regards|regards|kind regards|warm regards|thanks|thank you|cheers)[,.!]?$")


def finish_body(body: str) -> str:
    """Enforced in code, whatever the model wrote: no evidence ids in the text, and the email ends
    with the sign-off "Best," / name / title (D111)."""
    lines = CITATION_TAG.sub("", body or "").rstrip().split("\n")
    name, title = settings.SENDER_NAME, settings.SENDER_TITLE
    tail = [l.strip() for l in lines[-3:]]
    if name in tail:                                   # the model signed: keep its closing word, fix what follows
        i = len(lines) - len(tail) + tail.index(name)
        lines = lines[:i + 1] + [title]
    elif CLOSING.match(lines[-1].strip()):            # "Cheers," with no name: keep it, add name and title
        lines += [name, title]
    else:
        lines += ["", "Best,", name, title]
    return "\n".join(lines).strip()


def _evidence_lines(index: dict, kinds=("prospect", "contact")) -> str:
    out = []
    for e in index.values():
        if e["kind"] in kinds:
            src = f" (source: {e['url']})" if e["url"] else ""
            out.append(f"[{e['id']}] {e['label']}: {e['text'][:300]}{src}")
    return "\n".join(out) or "(none)"


def _allowed_extra() -> str:
    return " ".join([settings.CALL_TO_ACTION, settings.SENDER_NAME, settings.SENDER_TITLE])


# --- template fallback ---------------------------------------------------------------------
FW = re.compile(r"SOC ?2(?: Type I{1,2})?|ISO ?27001|HIPAA|GDPR|PCI DSS|audit", re.I)


def _template(company: dict, contact: dict | None, index: dict) -> dict:
    name = company["name"]
    sentences: list[tuple[str, str]] = []   # (sentence, evidence id)

    def has(i):
        return i in index

    if has("compliance_hiring#roles"):
        role = index["compliance_hiring#roles"]["text"].split(": ", 1)[-1].split(";")[0].strip()
        sentences.append((f"I saw {name} is hiring a {role}.", "compliance_hiring#roles"))
    if has("compliance#status") and len(sentences) < 2:
        st = index["compliance#status"]["text"].replace(f"{name} is ", "")
        sentences.append((f"Your site says {name} is {st}.", "compliance#status"))
    jd = next((e for e in index.values() if e["dim"] == "jd_compliance"), None)
    if jd and len(sentences) < 2 and (m := FW.search(jd["text"])):
        sentences.append((f"Your job posts mention {m.group(0)} work.", jd["id"]))
    if has("regulated_data#areas") and len(sentences) < 2:
        area = index["regulated_data#areas"]["text"].split(": ", 1)[-1].split(",")[0]
        sentences.append((f"{name} handles {area.lower()} data.", "regulated_data#areas"))
    if has("security_hiring#roles") and len(sentences) < 2:
        role = index["security_hiring#roles"]["text"].split(": ", 1)[-1].split(";")[0].strip()
        sentences.append((f"I noticed you're hiring a {role}.", "security_hiring#roles"))
    if has("funding#0") and len(sentences) < 2:
        stage = company.get("funding_stage") or "funding"
        amt = f" {company['funding_amount']}" if company.get("funding_amount") else ""
        sentences.append((f"Congrats on the{amt} {stage} for {name}.", "funding#0"))

    claims = [{"text": s, "evidence_id": i} for s, i in sentences]
    checked = grounding.check("", " ".join(s for s, _ in sentences), claims, index, "", name)
    keep = [(s, i) for (s, i), c in zip(sentences, checked["claims"]) if c.get("ok")]
    facts = settings.SPRINTO_FACTS
    value = facts[0] if facts else ""
    proof_i = next((n for n, f in enumerate(facts) if n and re.search(r"compan|customer|trusted", f, re.I)),
                   1 if len(facts) > 1 else None)
    proof = facts[proof_i] if proof_i is not None else ""
    first = _first_name(contact)
    lines = [f"Hi {first}," if first else f"Hi {name} team,", "", " ".join(s for s, _ in keep), "", PROBLEM_LINE]
    if value:
        lines += ["", value.rstrip(".") + ", so the audit work does not sit with one person."]
    if proof:
        lines += ["", proof.rstrip(".") + "."]
    lines += ["", settings.CALL_TO_ACTION, "", "Best,", settings.SENDER_NAME, settings.SENDER_TITLE]
    out_claims = [{"text": s, "evidence_id": i} for s, i in keep]
    if value:
        out_claims.append({"text": value.rstrip("."), "evidence_id": "sprinto#0"})
    if proof:
        out_claims.append({"text": proof.rstrip("."), "evidence_id": f"sprinto#{proof_i}"})
    subject = f"{name} + SOC 2" if "SOC" in " ".join(s for s, _ in keep) else f"Compliance at {name}"
    return {"subject": subject, "body": "\n".join(lines).strip(), "claims": out_claims}


# --- main entry points --------------------------------------------------------------------
def generate(company: dict, contact: dict | None, *, learning: bool = True, exclude_company: int | None = None,
             log=print) -> dict:
    """Returns {subject, body, claims (checked), check, source, signal, poc_tier, examples, rules, retrieval}.
    With learning on, the hybrid retriever finds past sends to similar companies: their final text is
    shown as examples, and what the human corrected in those AI drafts is shown as corrections."""
    index = grounding.build_index(company, contact)
    signal = lead_signal(index)
    tier = (contact or {}).get("tier")
    ret = retrieval.retrieve(company, contact, exclude_company=exclude_company) if learning else \
        {"examples": [], "corrections": []}
    examples = ret["examples"]
    rules = learner.approved_rules() if learning else []

    res = None
    if ai.enabled():
        rules_txt = ("\nSTYLE RULES the salesperson approved (follow them):\n" +
                     "\n".join(f"- {r['rule']}" for r in rules) + "\n") if rules else ""
        ex_txt, cor_txt = retrieval.for_prompt(ret)
        prompt = DRAFT_PROMPT.format(
            sender_name=settings.SENDER_NAME, sender_title=settings.SENDER_TITLE,
            to_name=(contact or {}).get("name") or f"the {company['name']} team",
            to_title=(contact or {}).get("title") or "", company=company["name"],
            evidence=_evidence_lines(index), facts=_evidence_lines(index, ("sprinto",)),
            lead_signal=grounding.LABELS.get(signal, signal), cta=settings.CALL_TO_ACTION,
            rules=rules_txt, examples=ex_txt, corrections=cor_txt, template=STANDARD_TEMPLATE)
        res = ai.ask_json(prompt, log=log, model=settings.DRAFT_MODEL or None, temperature=0.4)
    source = "llm"
    if not (isinstance(res, dict) and res.get("subject") and res.get("body")):
        res, source = _template(company, contact, index), "template"
    subject = CITATION_TAG.sub("", str(res["subject"])).strip()
    body = finish_body(str(res["body"]))
    claims = res.get("claims") if isinstance(res.get("claims"), list) else []
    claims = [{**c, "text": CITATION_TAG.sub("", str(c.get("text") or "")).strip()} for c in claims if isinstance(c, dict)]
    chk = grounding.check(subject, body, [c for c in claims if isinstance(c, dict)], index, _allowed_extra(),
                          company["name"])
    return {"subject": subject, "body": body, "claims": chk["claims"], "check": chk, "source": source,
            "signal": signal, "poc_tier": tier, "examples": [e["send_id"] for e in examples],
            "rules": [r["id"] for r in rules],
            "retrieval": [{"send_id": e["send_id"], "company_id": e["company_id"], "why": e["why"],
                           "rank_score": e["rank_score"], "meta": e["meta"], "bm25": e["bm25"],
                           "disagreement": e["disagreement"], "used_as": "example"} for e in examples] +
                         [{"send_id": e["send_id"], "company_id": e["company_id"], "why": e["why"],
                           "rank_score": e["rank_score"], "meta": e["meta"], "bm25": e["bm25"],
                           "disagreement": e["disagreement"], "used_as": "correction"}
                          for e in ret["corrections"] if e not in examples]}


def primary_contact(company_id: int) -> dict | None:
    c = db.get_company(company_id)
    return (c or {}).get("poc")


def create_draft(company_id: int, *, learning: bool = True, log=print, actor: str = "system") -> int | None:
    """Draft (or redraft) the email for a company and save it as a new version created_by=ai."""
    company = db.get_company(company_id)
    if not company:
        return None
    contact = company.get("poc")
    g = generate(company, contact, learning=learning, exclude_company=company_id, log=log)
    held = "; ".join(g["check"]["problems"]) or None
    did = store.add_draft(company_id, (contact or {}).get("id"), g["subject"], g["body"], g["claims"],
                          created_by="ai", source=g["source"], held_reason=held,
                          gate={"signal": g["signal"], "poc_tier": g["poc_tier"], "grounded": g["check"]["ok"],
                                "retrieval": g["retrieval"],
                                "poc_works_here": rubric.poc_tier(contact.get("title")) is not None if contact else None},
                          examples=g["examples"], rules=g["rules"])
    store.audit(actor, "draft created", company_id=company_id, draft_id=did, source=g["source"],
                grounded=g["check"]["ok"], problems=g["check"]["problems"], examples=g["examples"], rules=g["rules"])
    return did


def save_human_edit(draft_id: int, subject: str, body: str) -> int:
    """Every Save is a new version created_by=human. Claims carry over and are re-checked."""
    d = store.get_draft(draft_id)
    if not d:
        raise ValueError("draft not found")
    company = db.get_company(d["company_id"])
    contact = company.get("poc") if company else None
    index = grounding.build_index(company, contact)
    # Keep the claims whose sentence is still in the email; the human owns any new wording.
    kept = [c for c in d["claims"] if c.get("text") and c["text"][:40].lower() in body.lower()]
    chk = grounding.check(subject, body, kept, index, _allowed_extra(), company["name"])
    held = "; ".join(chk["problems"]) or None
    did = store.add_draft(d["company_id"], d["contact_id"], subject.strip(), body.strip(), chk["claims"],
                          created_by="human", source="human", status="edited", held_reason=held,
                          gate={**d["gate"], "grounded": chk["ok"]}, examples=d["examples"], rules=d["rules"])
    store.audit("human", "draft edited", company_id=d["company_id"], draft_id=did, previous=draft_id)
    return did


def draft_for_top(run_id: int | None, log=print) -> list[int]:
    """Pipeline step 6: a draft for each of today's top companies that has a POC email and no
    open draft. Drafting never sends anything."""
    created = []
    for c in db.list_companies():
        if c.get("run_id") != run_id or not c.get("rank") or not (c.get("poc") or {}).get("email"):
            continue
        cur = store.current_draft(c["id"])
        if cur and cur["status"] in ("draft", "edited", "approved", "sent"):
            continue
        if store.last_send_to_company(c["id"], settings.COMPANY_COOLDOWN_DAYS):
            continue
        try:
            did = create_draft(c["id"], log=log)
        except Exception as e:   # one bad draft must not stop the others
            log(f"    draft error for {c['name']}: {e}")
            continue
        d = store.get_draft(did)
        log(f"  #{c['rank']} {c['name']}: drafted ({d['source']})" +
            (f" · HELD: {d['held_reason'][:90]}" if d["held_reason"] else " · all claims backed by evidence"))
        created.append(did)
    return created


from .. import costs as _costs  # noqa: E402
generate = _costs.tagged("first-email drafting")(generate)
