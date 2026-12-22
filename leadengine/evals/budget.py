"""The eval's hard call budget and cost tally.

Every model HTTP call made during an eval goes through here: the writer's (ai._complete is wrapped while
the eval runs) and the judge's (judge._ask). Once EVAL_MAX_CALLS is reached every further call is refused
without touching the network, so a run can never spend more than that. Settings: evals.env."""
from __future__ import annotations

import os
import threading
from contextlib import contextmanager

from dotenv import load_dotenv

from .. import ai, config, costs

load_dotenv(config.ROOT / "evals.env", override=False)
JUDGE_MODEL = os.getenv("EVAL_JUDGE_MODEL", "glm-5.3-flash").strip() or "glm-5.3-flash"
MAX_CALLS = int(os.getenv("EVAL_MAX_CALLS", "50") or 50)

_lock = threading.Lock()
state: dict = {}


def reset() -> None:
    state.clear()
    state.update(calls=0, refused=0, by_section={}, by_model={}, tokens_in=0, tokens_out=0, cost=0.0, errors=[],
                 section="setup")


reset()


class BudgetExhausted(RuntimeError):
    pass


def take(kind: str) -> bool:
    with _lock:
        if state["calls"] >= MAX_CALLS:
            state["refused"] += 1
            return False
        state["calls"] += 1
        sec = state["section"]
        state["by_section"][sec] = state["by_section"].get(sec, 0) + 1
        model = JUDGE_MODEL if kind == "judge" else config.LLM_MODEL
        state["by_model"][model] = state["by_model"].get(model, 0) + 1
        return True


def left() -> int:
    return MAX_CALLS - state["calls"]


def note_error(msg: str) -> None:
    state["errors"].append(f"[{state['section']}] {msg}")


@contextmanager
def section(name: str):
    prev, state["section"] = state["section"], name
    try:
        yield
    finally:
        state["section"] = prev


@contextmanager
def metered():
    """While active: the writer's calls count against the budget, and every LLM call's tokens and cost are
    tallied here as well (costs.record skips demo-mode databases, which the end-to-end check uses)."""
    real_complete, real_record = ai._complete, costs.record

    def complete(*a, **kw):
        if not take("writer"):
            raise BudgetExhausted("eval call budget used up")
        return real_complete(*a, **kw)

    def record(service, **kw):
        if service == "llm":
            with _lock:
                state["tokens_in"] += int(kw.get("tokens_in") or 0)
                state["tokens_out"] += int(kw.get("tokens_out") or 0)
                state["cost"] += float(kw.get("cost") or 0)
        return real_record(service, **kw)

    ai._complete, costs.record = complete, record
    try:
        yield
    finally:
        ai._complete, costs.record = real_complete, real_record
