"""Wake word detection on transcribed text ("Сайфер", "Сайф", "Cypher" and common mis-hearings)."""

from __future__ import annotations

import re
from dataclasses import dataclass

TARGETS = ("сайфер", "сайф", "cypher", "cipher", "сайфир", "сифер")
# Real words that sound close to the names and must not wake the assistant.
NOT_NAMES = {"сайт", "сайта", "сайте", "сайты", "сайтов", "сайту", "сафари", "сифон", "сайдинг"}
PREFIXES = {"эй", "ей", "окей", "ok", "okay", "hey", "о", "слушай", "привет"}
# Phrases Whisper hallucinates on silence/noise; never treat them as commands.
HALLUCINATIONS = (
    "продолжение следует", "субтитры", "редактор субтитров", "спасибо за просмотр", "thank you for watching",
    "thanks for watching", "подписывайтесь на канал", "amara.org",
)
_WORD = re.compile(r"[\w'-]+", re.UNICODE)


def _levenshtein(a: str, b: str) -> int:
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return prev[-1]


def is_wake_token(token: str) -> bool:
    t = token.lower().replace("ё", "е").strip("-'")
    if len(t) < 4 or len(t) > 11:
        return False
    if t in NOT_NAMES:
        return False
    for target in TARGETS:
        # Inflected forms: "сайфера", "сайферу".
        if t.startswith(target):
            return True
        limit = 1 if len(target) <= 4 else 2
        if _levenshtein(t, target) <= limit and t[0] in "сcs" and target[0] in "сc":
            return True
    return False


def is_noise(text: str) -> bool:
    clean = text.strip().lower()
    if len(re.sub(r"[\W_]+", "", clean)) < 2:
        return True
    return any(h in clean for h in HALLUCINATIONS)


@dataclass
class WakeResult:
    woke: bool
    command: str


def detect(text: str, max_position: int = 3) -> WakeResult:
    """Finds the wake word among the first words; returns the rest of the phrase as the command."""
    matches = list(_WORD.finditer(text))
    position = 0
    for match in matches:
        word = match.group(0)
        if position >= max_position:
            break
        if is_wake_token(word):
            command = text[match.end():].lstrip(" ,.!?:;—-").strip()
            return WakeResult(True, command)
        if word.lower() not in PREFIXES:
            position += 1
    return WakeResult(False, text.strip())
