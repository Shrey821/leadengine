"""Versioned prompt files (section 10.8).

Each prompt lives in `leadengine/flow/prompts/<name>.md`. The first line is `version: X`; the rest is the
prompt text. The version string is stored with every model decision, so changing a prompt means bumping
its version (and rolling back means switching it back)."""
from __future__ import annotations

from pathlib import Path

DIR = Path(__file__).resolve().parent


class PromptError(ValueError):
    pass


def path(name: str) -> Path:
    if not name or "/" in name or "\\" in name or name.startswith("."):
        raise PromptError(f"bad prompt name: {name!r}")
    return DIR / f"{name}.md"


def load(name: str) -> tuple[str, str]:
    """(version, text) for flow/prompts/<name>.md. Raises PromptError if the file or its version line is missing."""
    p = path(name)
    if not p.exists():
        raise PromptError(f"prompt file not found: {p.name}")
    raw = p.read_text(encoding="utf-8").lstrip("\ufeff")
    first, _, rest = raw.partition("\n")
    key, sep, version = first.partition(":")
    if key.strip().lower() != "version" or not sep or not version.strip():
        raise PromptError(f"{p.name}: first line must be 'version: X'")
    return version.strip(), rest.strip("\n")


def all_prompts() -> dict[str, str]:
    """{name: version} for every prompt file (including other agents' prompts in this folder)."""
    out = {}
    for p in sorted(DIR.glob("*.md")):
        try:
            out[p.stem] = load(p.stem)[0]
        except PromptError:
            out[p.stem] = "invalid"
    return out
