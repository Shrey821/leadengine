version: 1.0
Write the human part of a reply about a booked call that the lead wants to change.
Input: <outcome> (one of: ack_only | accepted | countered | cancel_ack | missed_call | join_help | holding), <lead_first_name_known>, <thread_tone> (formal or relaxed, from the lead's last message), <flow_state>.

Write:
- opening: one short, warm sentence suited to the outcome. For accepted: confirm the new time is fine, without stating any time (code will insert it). For countered: say you are sorry that time does not work, without giving a reason beyond "I have something right after" and without naming any meeting or person. For ack_only: say no problem, you will wait for them. For cancel_ack: say thanks for letting you know. For missed_call: say no worries. For join_help: say you are sending the link again. For holding: say you got their note and will confirm shortly.
- closing: one short sentence. For countered and missed_call: ask them to reply with the number that suits them. For accepted: say see you then. For cancel_ack: say you are happy to find another time whenever suits. Otherwise leave it empty.
Do not write dates, times, time zones, links, names of other people or details of my calendar. Under 40 words in total. Same language as the lead.
Return JSON: {"opening": "...", "closing": "...", "needs_human": false, "risk_flags": []}
