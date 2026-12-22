# Phase 4–5 contracts (read this before writing code)

Everything after the first email: replies, follow-ups, conversation, booking, booked-call changes, CRM.
Spec: the phase 4–5 build prompt (sections referenced as §). Tables: `flow/schema.py` (do not change
column names; you MAY add a table or column in your own module's `init()` if truly needed, and say so in
your report). Settings: `flow/config.py` (read-only for agents; if you need a new setting, define it as a
module constant in your own file, reading `os.getenv`, and report it).

**Principle: the model proposes, code decides.** The model returns JSON; code validates and acts.
Anything unclear → hold for a person. Never "send anyway".

## Hard rules for every agent
- Don't edit `.env`, `leadengine/ai.py`, or any file owned by another agent (see ownership).
- No secrets in repo/DB/logs. Tests and demo never send real email, create real calendar events or call a real CRM.
- Every external call goes through `flow.resilience` (LLM via `resilience.llm_json`, others via `resilience.call`).
- Times: store UTC ISO strings `YYYY-MM-DDTHH:MM:SSZ`. Use `flow.clock.now()` — never `datetime.now()` — so the fake clock works.
- Python 3.14, stdlib + httpx only (zoneinfo for zones; `tzdata` is fine if needed — add to requirements.txt in your report, don't edit it).
- Tests: `unittest`, under `tests/`, file names given below. Each test uses a temp DB:
  `config.DB_PATH = Path(tmp)/"t.db"; db.init()` (see tests/test_outreach.py Base for the pattern).
- Run the full suite before finishing: `python -m unittest discover -s tests`. Don't break existing tests.

## File ownership
| Agent | Owns (create/edit only these) |
|---|---|
| A core | `flow/ids.py`, `flow/clock.py`, `flow/state.py`, `flow/flowstore.py`, `flow/outbox.py`, `flow/watchdog.py`, `tests/test_flow_core.py`, `tests/test_flow_property.py` |
| B inbound | `flow/resilience.py`, `flow/inbound.py`, `flow/classifier.py`, `flow/prompts/classifier.md`, `flow/prompts/slot_reply.md`, `tests/test_resilience.py`, `tests/test_inbound.py`, `tests/prompts/classifier_cases.json`, `tests/prompts/slot_reply_cases.json` |
| C writers | `flow/prompts/__init__.py` (prompt loader), `flow/prompts/{shared,follow_up,conversation,slot_offer,slot_nudge,handoff,verifier,booked_change}.md`, `flow/writers.py`, `flow/validators.py`, `knowledge/*`, `tests/test_writers.py`, `tests/test_validators.py`, `tests/prompts/<name>_cases.json` for its prompts |
| D calendar | `flow/calendar/` (`__init__.py`, `base.py`, `google.py`, `fake.py`), `flow/slots.py`, `flow/booking.py`, `flow/booked_change.py`, `tests/test_slots.py`, `tests/test_booking.py`, `tests/test_booked_change.py`; may add the calendar scope to `outreach/senders/gmail.py` `SCOPES` (only that line + an `authorized_scopes()` helper) |
| E crm+ui | `flow/crm/` (`__init__.py`, `base.py`, `local.py`, `hubspot.py`, `pipedrive.py`, `sync.py`), `flow/api.py` (FastAPI router), `static/flow.js` + `static/flow.css` (dashboard tabs, loaded by dashboard.html), `tests/test_crm.py`, `tests/test_flow_api.py` |
| Wave 2 | `flow/engine.py`, `flow/demo_flow.py`, wiring in `web.py`, `__main__.py`, `dashboard.html`, `outreach/*`, docs |

If you need something from another agent's module that doesn't exist yet, code against the signature
below; if it's missing at test time, stub it inside your test with `unittest.mock`.

## States (§2, §7A)
`drafted, sent, awaiting_reply, follow_up_due, conversing, interested, slots_offered, slot_nudge_due,
booked, change_pending, reschedule_offered, call_held, no_show, handed_to_human, paused,
closed_not_interested, closed_no_response, closed_wrong_person, closed_cancelled, suppressed`
Terminal: `call_held, closed_*, suppressed`. `booked` is a goal state but still accepts change events.
`handed_to_human` and `paused`: owner=human, no automation until a human event.

## Flow state object (§2A) — `flow/state.py` (A)
Shape exactly as §2A (keys `id, rev, v, who, st, n, slots, book, msgs, facts, obj, risk, crm`).
`n` counters are `[used, cap]` with keys `fu, rep, nudge, resch, chg`. `st` has `state, stage, owner,
goal, since, next_at, next_act, urgent`. `msgs` is `{"cols": ["i","dir","at","intent","conf","sum"], "rows": [...]}` (last `FLOW_MSGS_KEPT`).
```
new_state(flow_id, company: dict, contact: dict, *, tz=None, tz_src=None, at: str) -> dict
apply(state: dict, event: dict) -> tuple[dict, list[dict]]   # PURE: no I/O, no clock; uses event["at"]
TRANSITIONS: dict[(state, event_kind), {"to": [...], "actions": [...]}]   # 10.1 allowed moves
allowed_actions(state_name) -> set[str]
context_for(state: dict, purpose: str) -> dict   # projections per §2A rule 5 (classifier, follow_up, conversation, slots, booked_change, handoff)
validate_patch(patch: dict) -> dict              # model state_patch limited to facts/obj/msgs[].sum
size_bytes(state) -> int; compact(state) -> state  # keep under FLOW_STATE_MAX_BYTES
```
### Events (`event = {"type": ..., "at": iso, "actor": "system|agent|human", "data": {...}}`)
| type | data |
|---|---|
| `first_drafted` | `{}` |
| `sent` | `{"kind": first_touch\|follow_up\|reply\|slot_offer\|slot_nudge\|closing\|booked_change\|confirmation\|clarify\|courtesy, "msg_id", "rfc_message_id", "provider_thread_id"}` |
| `inbound` | `{"msg_id", "intent", "confidence", "sentiment", "extracted": {...}, "risk_flags": [...], "summary", "auto": bool, "stop_rule": bool}` — intent already post-processed by classifier code rules |
| `timer` | `{"kind": follow_up\|slot_nudge\|resume\|hold_expired\|no_show_check}` |
| `agent_reply` | `{"next_action": wait_for_reply\|offer_slots\|park_with_date\|ask_referral\|hand_to_human, "park_until", "needs_human", "state_patch"}` (after the conversation agent drafted) |
| `slots_offered` | `{"slots": [{"n","start","end","hold"}], "round": int}` |
| `slot_reply` | `{"intent": confirm_slot\|reschedule\|question\|unclear, "chosen_n", "alternative_windows"}` |
| `booked` | `{"ev","start","end","link","att","invite_uid"}` |
| `booking_change` | `{"decision": accepted\|countered\|escalated\|ack_only\|cancel\|missed\|join_help, "new_start","new_end"}` |
| `human` | `{"action": pause\|resume\|take_over\|close\|park\|convince\|mark_held\|mark_no_show\|add_sender, "until", "note"}` |
| `handoff` | `{"reason"}` ; `bounce` / `complaint` `{}` ; `watchdog` `{"reason"}` ; `step_failed` `{"step_key","error"}` |
### Effects (returned by `apply`, executed by the engine through the outbox — never by `apply`)
```
{"do": "write",   "msg": <kind>, "step_key": "<flow_id>:<kind>:<n>", "purpose": <context_for purpose>}
{"do": "slots",   "purpose": "offer|counter|nudge|reoffer"}          # code picks slots, then a write
{"do": "queue",   "kind": "handoff|urgent|unmatched|step_failed|no_show_check|watchdog", "reason": str, "urgent": bool}
{"do": "suppress","reason": str}
{"do": "crm",     "stage": <CRM stage>}
{"do": "calendar","op": "release_holds|create_event|patch_event|delete_event", ...}
{"do": "contact", "name","title","email"}                          # wrong_person referral (Hunter, credit-protected)
{"do": "notify",  "urgent": True, "reason": str}
{"do": "cancel_outbox"}                                            # discard queued drafts for this flow
```
Timers are not effects: `apply` sets `st.next_at` / `st.next_act`; the engine runs due flows.
CRM stages (§8): `New lead, Emailed, Replied, Conversing, Interested, Call booked, Qualified, needs a person,
Closed, not interested, Closed, no response, Suppressed`.

## Persistence — `flow/flowstore.py` (A)
```
create_flow(company_id, contact_id, *, at, tz=None, tz_src=None) -> dict   # flow id 'fl_' + ULID (ids.new_flow_id)
load(flow_id) -> dict | None ; get_active(company_id, contact_id) -> dict | None
commit(flow_id, expected_rev, event, new_state, *, outbox_rows=(), keys=()) -> int
   # ONE transaction: check rev (raise StaleRevision), append thread_events(seq=new rev), write flow_state
   # + threads copy, insert outbox rows (INSERT OR IGNORE on UNIQUE(flow_id, step_key)), insert flow_keys.
step(flow_id, event) -> (state, effects)   # load → apply → commit, retries on StaleRevision (max 3)
add_key(flow_id, key_type, value); resolve_key(key_type, value) -> flow_id | None
lease(flow_id, owner, seconds) -> bool ; release(flow_id, owner)
rebuild(flow_id) -> dict   # replay thread_events through apply from new_state; used by `flow rebuild`
open_flows() -> list[dict] ; due_flows(now_iso) -> list[str]
add_message(flow_id, direction, **cols) -> int ; messages_for(flow_id, limit) -> list[dict]
add_queue_item(kind, reason, flow_id=None, payload=None, urgent=False, due_at=None) -> int ; resolve_queue_item(id, resolution)
```
## Outbox — `flow/outbox.py` (A)
```
enqueue(flow_id, step_key, kind, draft_id, not_before=None) -> int | None   # None if step_key exists
send_due(sender, *, checks) -> list[dict]   # claims queued rows with a lease; runs send-time checks (10.4)
   # via the `checks(row) -> (ok, reason)` callback the engine supplies; marks sending → sent | failed |
   # send_unknown. A timeout/unknown result is send_unknown and is NEVER resent automatically.
reconcile_unknown(sender) -> int            # checks provider sent mail by rfc_message_id
```
## Clock — `flow/clock.py` (A)
```
now() -> datetime (UTC, tz-aware) ; now_iso() -> str ; set_fake(dt|None) ; advance(**timedelta_kwargs)
iso(dt) -> str ; parse(iso) -> datetime
is_business_day(d: date, holidays=()) ; add_business_days(dt, n, tz, holidays=()) -> datetime
next_send_time(after: datetime, tz: str, window="09:30-16:30", jitter_min=0, seed=None) -> datetime
```
## Resilience — `flow/resilience.py` (B) — the user's explicit requirement
Failures (OAuth broken, Wi-Fi down, provider outage) must not raise token costs or cause retry storms.
```
class ServiceUnavailable(Exception): service, status, retry_at
available(service) -> (bool, reason)       # services: llm, gmail_send, gmail_read, calendar, hunter, crm
call(service, fn, *args, **kw)             # runs fn; classifies errors; updates the breaker; raises ServiceUnavailable when open
classify_error(exc_or_status) -> "network|auth|quota|server|client"
   network: connect errors, DNS, timeouts → marks ALL network services open (one offline state, one probe)
   auth: 401/403 invalid_grant/expired token/missing token → status needs_reauth; NO retries until reset_auth(service)
   quota: 429 → open until Retry-After (or cooldown)
   server: 5xx → counts toward BREAKER_FAILS_TO_OPEN
   client: 4xx other → no breaker change, error returned to caller (it's our bug, not an outage)
reset_auth(service) ; health() -> list[dict] (for the dashboard) ; probe_due(service) -> bool (half-open, one caller)
llm_json(prompt_name, version, prompt, *, flow_id=None, schema_check=None, temperature=0.0, model=None) -> dict | None
   - cache hit (sha256 of model+name+version+prompt, younger than LLM_CACHE_DAYS) → no tokens
   - budget: per hour / per day / per flow per day (llm_calls table) → None when exceeded (outcome budget_blocked)
   - breaker open → None (breaker_blocked), no network call at all
   - calls ai.ask_json(prompt, retries=0, model=..., temperature=...)  ← NEVER ai's default retries
   - schema_check(result) -> error str | None: on error ONE repair call showing the error, then None
   - writes a `decisions` row (prompt name+version, model, input hash, output, cached flag)
```
Callers treat `None` as "no model answer": rules fallback if one exists, else hold for a person. A step
that couldn't run because a service is unavailable is **deferred** (state unchanged, next_at = retry_at),
not counted as a failed attempt, and makes no further calls this tick.

## Inbound — `flow/inbound.py` + `flow/classifier.py` (B)
```
InboundMessage dataclass: provider_message_id, rfc_message_id, in_reply_to, references (list), provider_thread_id,
   from_addr, to_addr, subject, body_text, body_html, at, headers (dict), invite_uid=None, calendar_event_id=None
class InboundSource: poll(since_iso) -> list[InboundMessage]
GmailInbound(InboundSource)   # threads API via resilience.call("gmail_read", ...); same OAuth token as sending
FakeInbox(InboundSource)      # scripted: push(msg), used by demo and tests
resolve(msg) -> flow_id | None   # §2A order: Message-ID chain, provider thread, calendar event/invite UID, sender w/ exactly one open flow
clean_body(text, html) -> str    # strip quotes, signatures, HTML, hidden text, tracking links
is_auto_mail(msg) -> bool        # Auto-Submitted, Precedence bulk/list/junk, X-Autoreply, noreply senders
ingest(source, since) -> list[(msg_id, flow_id|None)]   # dedupe by provider_message_id; unmatched → queue_items kind=unmatched
stop_rule(text) -> str | None    # unsubscribe/hostile/legal patterns, checked BEFORE any model call
classify(flow_state, thread_msgs, msg_clean, lead_context) -> dict   # prompt 5.2 + code rules (<0.7 → unclear, risk flags → human, hostile → unsubscribe); rules fallback when the model is unavailable → unclear
parse_slot_reply(slots_offered, reply, lead_tz_known) -> dict     # prompt 5.7, code-validated
```
## Writers + validators — `flow/writers.py`, `flow/validators.py` (C)
```
prompts.load(name) -> (version, text)   # files flow/prompts/<name>.md with a first line `version: X`
write(kind, ctx: dict) -> Draft dict | None
   kinds: follow_up(n), conversation, slot_offer, slot_nudge(n), closing, handoff_summary, booked_change(outcome), courtesy_close
   ctx = context_for projection + evidence + product facts + playbook + thread + style examples
   returns {"subject","body","claims_used","cta","next_action","needs_human","risk_flags","model_json","prompt_name","prompt_version"}
   Rule-based fallback template for every kind when the model returns None (never invents facts).
render(draft, *, first_name, slots=None, lead_tz=None, my_tz, signature, optout) -> (subject, body)   # fills {{FIRST_NAME}} {{SLOTS}} {{SIGNATURE}} {{OPTOUT}}
validate(draft, ctx) -> list[{"check","passed","detail"}]   # all §10.2 checks except the verifier
verify(draft, ctx) -> list[...]                              # §5.10 second model call; can only block
knowledge files: knowledge/sprinto.md (DRAFT from outreach.env SPRINTO_FACTS, marked for Shreyansh), role_playbook.md (every claim "check with Shreyansh"), allowed_claims.md, forbidden_phrases.txt, link_allowlist.txt
```
## Calendar + booking — (D)
```
calendar.base.CalendarProvider: busy(start, end, calendars) -> list[{"start","end","title","attendees","kind"}]
   get_event(id), create_event(start,end,title,attendee,description) -> {"id","link","invite_uid"},
   patch_event(id, start, end), delete_event(id), create_hold(start,end,title) -> id, delete_hold(id)
   Errors raise; the provider wraps calls in resilience.call("calendar", ...). Unreadable calendar → fail closed.
calendar.get_provider() -> Google (real) or Fake (demo/tests/dummy DB)
slots.valid_slots(busy, *, now, lead_tz, ...) ; slots.choose(valid, n=3) ; slots.render(slots, lead_tz, my_tz) -> numbered text
slots.check_times_in_text(text, offered) -> list[str] problems   # the "write times from data" validator
booking.offer(flow_id) -> slot list | None (→ person) ; booking.confirm(flow_id, n) ; booking.release(flow_id) ; booking.prep_brief(flow_id)
booked_change.handle(flow_id, classified) -> decision dict  # §7A steps 1–6, deterministic, records booking_changes
```
## CRM + UI — (E)
```
crm.base.CRMProvider: upsert_company, upsert_contact, set_stage, add_note, link_thread
crm.get_provider() -> LocalCRM (default) | HubSpotCRM / PipedriveCRM (code only, NOT wired, no network in tests)
crm.sync.sync_flow(flow_id) -> bool   # idempotent (payload hash in crm_links), backoff on failure, never blocks email
flow.api.router: /api/flow/... endpoints (inbox, thread view, flow card JSON, review queue actions, handoff actions, queue, health, today, crm export CSV)
static/flow.js + flow.css: Inbox, Review queue, Handoffs, Flow card, Urgent banner, Today, Service health
```
