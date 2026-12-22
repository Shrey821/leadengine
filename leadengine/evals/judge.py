"""LLM-as-judge: a different model (EVAL_JUDGE_MODEL, default glm-5.3-flash) grades what the writer model made.

The judge is called directly on ai.py's HTTP client (metered by costs.py like every other call) because the
judge model rejects the `thinking` field ai.ask_json adds for the writer. Several items go into one call to
keep inside the eval's call budget."""
from __future__ import annotations

import json
from pathlib import Path

from .. import ai
from . import budget

PROMPT_FILE = Path(__file__).parent / "prompts" / "judge.md"


def _prompt() -> tuple[str, str]:
    raw = PROMPT_FILE.read_text(encoding="utf-8")
    head, _, body = raw.partition("\n")
    return head.split(":", 1)[1].strip(), body


VERSION = _prompt()[0]


def _ask(prompt: str, tries: int = 2) -> dict | None:
    """One judge call; a timeout is retried once (it counts against the budget again)."""
    if not budget.take("judge"):
        return None
    try:
        r = ai._get_client().post("/chat/completions", timeout=240, json={
            "model": budget.JUDGE_MODEL, "temperature": 0, "response_format": {"type": "json_object"},
            "messages": [{"role": "system", "content": ai.SYSTEM_JSON}, {"role": "user", "content": prompt}]})
        if r.status_code >= 400:
            budget.note_error(f"judge HTTP {r.status_code}")
            return None
        content = ((r.json().get("choices") or [{}])[0].get("message") or {}).get("content") or ""
        return ai._parse(content)
    except Exception as e:  # noqa: BLE001 - a judge failure is reported, never raised
        budget.note_error(f"judge: {str(e)[:120]}")
        if tries > 1 and "timed out" in str(e).lower():
            return _ask(prompt, tries - 1)
        return None


def grade(task: str, criteria: list[str], items: list[dict]) -> dict[str, dict]:
    """items: [{id, source, output}] -> {id: verdict}. Missing verdicts come back as judge_unavailable."""
    _, tmpl = _prompt()
    blocks = "\n\n".join(f"### ITEM {it['id']}\nSOURCE:\n{str(it['source'])[:6000]}\n\nOUTPUT:\n{str(it['output'])[:7000]}"
                         for it in items)
    prompt = tmpl.format(task=task, criteria="\n".join(f"- {c}" for c in criteria), items=blocks)
    res = _ask(prompt)
    out: dict[str, dict] = {}
    verdicts = (res or {}).get("verdicts") if isinstance(res, dict) else None
    for v in verdicts or []:
        if isinstance(v, dict) and v.get("id") is not None:
            out[str(v["id"])] = {"pass": v.get("pass") is True, "score": v.get("score"),
                                 "hallucinations": [str(h) for h in v.get("hallucinations") or []],
                                 "problems": [str(p) for p in v.get("problems") or []],
                                 "reason": str(v.get("reason") or ""), "judge": budget.JUDGE_MODEL}
    for it in items:
        out.setdefault(str(it["id"]), {"pass": None, "score": None, "hallucinations": [], "problems": [],
                                       "reason": "judge unavailable (no verdict returned)", "judge": budget.JUDGE_MODEL})
    return out


def dumps(x) -> str:
    return json.dumps(x, ensure_ascii=False, default=str, indent=1)
