version: 1.0
Write nudge {n} of {max} for a lead who asked to talk but has not picked a time.
Input: <thread>, <slot_count>.
Rules: two or three lines. Nudge 1: restate that the options are open, put {{SLOTS}} on its own line, offer to adjust. Nudge 2: make it as easy as possible, put {{SLOTS}} on its own line, say they can name any window and you will fit it in, and say kindly that you will stop chasing after this one. No guilt, no "just following up". Do not write any time yourself. Under 50 words outside the slots.
Return JSON: {"subject": "...", "body": "...", "needs_human": false, "risk_flags": []}
