"""Turn simple multi-step requests into steps without the AI model.

"открой телеграм, потом включи lofi на ютубе и сделай громкость 30" → three steps. Used by Agent Mode and
Automation; the result is accepted only when EVERY part of the text is a recognised command, otherwise the
model plans the task.
"""

from __future__ import annotations

import re

from .actions import PlanError, validate_step
from ..tools.catalog import find_app
from .quick import match as quick_match

_STRONG = re.compile(r"\s*(?:[;,]|\.\s|\bзатем\b|\bпотом\b|\bпосле этого\b|\bа потом\b|\bthen\b|\bafter that\b)\s*",
                     re.IGNORECASE)
_WEAK = re.compile(r"\s+(?:и|а также|and)\s+", re.IGNORECASE)
_VERBS = {"открой", "запусти", "открыть", "запустить", "open", "launch"}
_WAIT = re.compile(r"^(?:подожди|жди|пауза|wait)\s+(\d{1,3})\s*(сек\w*|с|мин\w*|м|seconds?|minutes?|s|m)?$",
                   re.IGNORECASE)


def _parse_chunk(chunk: str, for_automation: bool) -> dict | None:
    chunk = chunk.strip(" .,")
    if not chunk:
        return None
    m = _WAIT.match(chunk)
    if m:
        n = int(m.group(1))
        unit = (m.group(2) or "с").lower()
        seconds = n * 60 if unit.startswith(("м", "m")) else n
        return validate_step({"action": "wait", "args": {"seconds": seconds}, "title": f"Подождать {seconds} с"}, for_automation)
    q = quick_match(chunk)
    if q is None or not q.tool:
        return None
    if q.tool == "launch_app" and find_app(str(q.args.get("name", ""))) is None:
        return None  # unknown program name: let the model (or the user) clarify
    args = {k: v for k, v in q.args.items() if k != "confirmed"}
    try:
        return validate_step({"action": q.tool, "args": args, "title": chunk[:1].upper() + chunk[1:]}, for_automation)
    except PlanError:
        return None


def offline_steps(text: str, for_automation: bool = False) -> list[dict] | None:
    text = " ".join((text or "").split())
    if not text:
        return None
    for fine in (True, False):  # first split on "и" too; if a part is not a command, keep "и" inside parts
        parts = [p for p in _STRONG.split(text) if p and p.strip(" .,")]
        if fine:
            parts = [w for p in parts for w in _WEAK.split(p) if w.strip(" .,")]
        steps = []
        verb = ""
        for part in parts:
            step = _parse_chunk(part, for_automation)
            if step is None and verb:
                # "открой телеграм и яндекс музыку": the second part reuses the previous verb.
                step = _parse_chunk(f"{verb} {part}", for_automation)
            words = part.split()
            if words and step is not None and part.split()[0].lower() in _VERBS:
                verb = words[0]
            steps.append(step)
        if steps and all(steps):
            return steps[:20]
    return None
