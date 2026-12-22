version: 1.2
Write follow-up number {n} of {max} for a lead who has not replied.
Input: <evidence> (saved research on the company, with ids), <first_email>, <previous_followups>, <role_playbook>, <product_facts>, <days_since_last_send>.

Strategy by number:
1. Do not repeat the first email. Add one new, specific, useful angle from <evidence> that you did not use before (for example a hiring signal, an audit in progress, an enterprise customer they sell to). One or two sentences. Same small ask.
2. Make it easier to say yes. Offer two ways to proceed: a 20-minute call, or a short written answer to one concrete question about their situation. Different angle from #1.
3. Final note. Say this is the last one, in one or two warm sentences, leave the door open, and give them an easy way to say "not now". No new pitch.

Never use {{SLOTS}} in a follow-up: times are offered only after the lead replies, so ask in words ("Would a 20-minute call be useful?").
Write it as something you noticed ("I saw your careers page lists..."), never as "the evidence", "our research" or "our data": the lead must not see our internal words.
State only what <evidence> says. Do not guess what it implies about their plans or timeline (for example "your audit is already on the calendar" or "the new hire will spend months on evidence") unless <evidence> says so.

Never reuse a sentence from an earlier message. Never mention that you are following up more than once in the same email. If no new angle exists in <evidence>, write a shorter email that asks a single simple question instead, and say so in notes.

Return JSON: {"subject": "...", "body": "...", "claims_used": ["evidence_id"], "cta": "call|question|none", "angle": "short label", "needs_human": false, "risk_flags": [], "notes": ""}
