"""Long-term memory (0.4): facts the user asked JARVIS to remember.

Stored locally in SQLite (%APPDATA%\\JARVIS\\memory.db). Search works offline: every note is turned into a
vector of word stems and character trigrams, so different word forms ("кошка", "кошке", "кошек") and small
typos still match. When a local Ollama has an embedding model (nomic-embed-text, bge-m3, ...), notes are also
compared by meaning ("котик" finds "кот Барсик"). Relevant notes are added to the model's context automatically.
"""

from __future__ import annotations

import json
import logging
import math
import re
import sqlite3
import threading
import time
import uuid
from collections import Counter
from collections.abc import Callable
from pathlib import Path

log = logging.getLogger("jarvis.memory")

MAX_TEXT = 2000
MAX_ITEMS = 5000

_WORD = re.compile(r"[a-zа-я0-9]+", re.IGNORECASE)
_STOP = {
    "и", "в", "во", "на", "с", "со", "к", "ко", "по", "о", "об", "у", "за", "из", "от", "до", "для", "что", "это",
    "как", "а", "но", "или", "же", "ли", "бы", "не", "ни", "то", "мой", "моя", "мое", "мои", "меня", "мне", "я",
    "ты", "он", "она", "мы", "вы", "они", "его", "ее", "их", "так", "вот", "уже", "еще", "очень", "есть", "был",
    "была", "были", "будет", "the", "a", "an", "of", "to", "in", "on", "is", "are", "my", "me", "i", "and", "or",
    "что-то", "пожалуйста", "запомни", "помни", "remember",
}
_RU_ENDINGS = sorted((
    "иями", "ями", "ами", "ией", "ием", "иям", "иях", "ого", "его", "ому", "ему", "ыми", "ими", "ешь", "ишь", "ете",
    "ите", "ают", "яют", "ует", "уют", "ала", "ила", "ыла", "ела", "ать", "ять", "ить", "еть", "уть", "ова", "ева",
    "ах", "ях", "ам", "ям", "ой", "ей", "ом", "ем", "ую", "юю", "ая", "яя", "ое", "ее", "ые", "ие", "ый", "ий", "ых",
    "их", "ов", "ев", "ет", "ут", "ют", "ит", "ат", "ят", "ал", "ил", "ыл", "ел", "ла", "ли", "ло", "ть",
    "а", "я", "о", "е", "ы", "и", "у", "ю", "ь", "й",
), key=len, reverse=True)


def _stem(word: str) -> str:
    w = word.lower().replace("ё", "е")
    if len(w) <= 3 or not re.match(r"[а-я]", w):
        return w[:-1] if w.endswith("s") and len(w) > 4 else w
    for end in _RU_ENDINGS:
        if w.endswith(end) and len(w) - len(end) >= 3:
            return w[: -len(end)]
    return w


def _features(text: str) -> Counter:
    words = [w.lower().replace("ё", "е") for w in _WORD.findall(text)]
    feats: Counter = Counter()
    for w in words:
        if w in _STOP:
            continue
        s = _stem(w)
        feats["w:" + s] += 2.0
        padded = f" {s} "
        for i in range(len(padded) - 2):
            feats["t:" + padded[i:i + 3]] += 0.5
    return feats


def _cosine(a: Counter, b: Counter) -> float:
    if not a or not b:
        return 0.0
    dot = sum(v * b.get(k, 0.0) for k, v in a.items())
    if not dot:
        return 0.0
    na = math.sqrt(sum(v * v for v in a.values()))
    nb = math.sqrt(sum(v * v for v in b.values()))
    return dot / (na * nb)


class OllamaEmbedder:
    """Sentence embeddings from a local Ollama server; silently unavailable when Ollama or the model is missing."""

    HINTS = ("embed", "bge", "e5", "minilm", "arctic", "gte", "nomic")

    def __init__(self, base_url_getter: Callable[[], str], model_getter: Callable[[], str]):
        self._base_url = base_url_getter
        self._model_pref = model_getter
        self._model: str | None = None
        self._checked = 0.0
        self._lock = threading.Lock()

    def model(self) -> str | None:
        with self._lock:
            if time.monotonic() - self._checked < (300 if self._model else 60):
                return self._model
            self._checked = time.monotonic()
            self._model = self._detect()
            return self._model

    def _detect(self) -> str | None:
        import httpx

        from .providers.base import is_local_url
        base = self._base_url().rstrip("/")
        if not base or not is_local_url(base):
            return None  # never send memory to a remote server
        try:
            tags = httpx.get(f"{base}/api/tags", timeout=2.0).json().get("models", [])
        except Exception:  # noqa: BLE001 - Ollama not running
            return None
        names = [str(m.get("name", "")) for m in tags if isinstance(m, dict)]
        pref = self._model_pref().strip()
        if pref:
            return pref if any(n == pref or n.split(":")[0] == pref.split(":")[0] for n in names) else None
        for n in names:
            if any(h in n.lower() for h in self.HINTS):
                return n
        return None

    def embed(self, texts: list[str]) -> list[list[float]] | None:
        model = self.model()
        if not model or not texts:
            return None
        import httpx
        try:
            r = httpx.post(f"{self._base_url().rstrip('/')}/api/embed", json={"model": model, "input": texts},
                           timeout=30.0)
            r.raise_for_status()
            vecs = r.json().get("embeddings")
            if isinstance(vecs, list) and len(vecs) == len(texts):
                return [[float(x) for x in v] for v in vecs]
        except Exception as exc:  # noqa: BLE001
            log.info("embedding failed: %s", exc)
            with self._lock:
                self._model, self._checked = None, time.monotonic()
        return None


def _dense_cos(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0


class MemoryError_(Exception):  # noqa: N801 - avoid clashing with builtin MemoryError
    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


class MemoryStore:
    def __init__(self, path: Path, embedder: OllamaEmbedder | None = None):
        self._path = path
        self.embedder = embedder
        self._lock = threading.Lock()
        self._db = sqlite3.connect(str(path), check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._db.execute(
            "CREATE TABLE IF NOT EXISTS memories (id TEXT PRIMARY KEY, text TEXT NOT NULL, source TEXT NOT NULL "
            "DEFAULT 'user', created_at REAL NOT NULL, updated_at REAL NOT NULL)")
        cols = {r[1] for r in self._db.execute("PRAGMA table_info(memories)").fetchall()}
        if "embedding" not in cols:
            self._db.execute("ALTER TABLE memories ADD COLUMN embedding TEXT")
            self._db.execute("ALTER TABLE memories ADD COLUMN embed_model TEXT")
        # 1.0.7: shared memory with Cipherion. remote_id is the record in the messenger, synced_text the text
        # both sides agreed on at the last sync; deleted synced records leave a tombstone until the next sync.
        if "remote_id" not in cols:
            self._db.execute("ALTER TABLE memories ADD COLUMN remote_id TEXT")
            self._db.execute("ALTER TABLE memories ADD COLUMN synced_text TEXT")
        self._db.execute("CREATE TABLE IF NOT EXISTS memory_tombstones (remote_id TEXT PRIMARY KEY)")
        self._db.commit()
        self._cache: dict[str, Counter] = {}

    def close(self) -> None:
        with self._lock:
            self._db.close()

    # CRUD -------------------------------------------------------------------------------

    @staticmethod
    def _clean(text: str) -> str:
        text = re.sub(r"\s+", " ", (text or "")).strip()
        if not text:
            raise MemoryError_("empty", "Пустая запись")
        if len(text) > MAX_TEXT:
            raise MemoryError_("too_long", f"Запись длиннее {MAX_TEXT} символов")
        return text

    _PUBLIC = "id, text, source, created_at, updated_at"

    def list(self) -> list[dict]:
        with self._lock:
            rows = self._db.execute(f"SELECT {self._PUBLIC} FROM memories ORDER BY updated_at DESC").fetchall()
        return [dict(r) for r in rows]

    def search_mode(self) -> dict:
        model = self.embedder.model() if self.embedder else None
        return {"semantic": bool(model), "model": model}

    def count(self) -> int:
        with self._lock:
            return int(self._db.execute("SELECT COUNT(*) FROM memories").fetchone()[0])

    def get(self, memory_id: str) -> dict | None:
        with self._lock:
            row = self._db.execute(f"SELECT {self._PUBLIC} FROM memories WHERE id = ?", (memory_id,)).fetchone()
        return dict(row) if row else None

    def add(self, text: str, source: str = "user") -> dict:
        text = self._clean(text)
        # Same fact again → refresh instead of duplicating.
        for hit in self.search(text, limit=1, min_score=0.93, semantic=False):
            return self.update(hit["id"], text)
        if self.count() >= MAX_ITEMS:
            raise MemoryError_("full", "Память заполнена: удалите ненужные записи")
        now = time.time()
        item = {"id": uuid.uuid4().hex, "text": text, "source": source, "created_at": now, "updated_at": now}
        with self._lock:
            self._db.execute("INSERT INTO memories (id, text, source, created_at, updated_at) VALUES "
                             "(:id, :text, :source, :created_at, :updated_at)", item)
            self._db.commit()
        return item

    def update(self, memory_id: str, text: str) -> dict:
        text = self._clean(text)
        with self._lock:
            cur = self._db.execute("UPDATE memories SET text = ?, updated_at = ?, embedding = NULL WHERE id = ?",
                                   (text, time.time(), memory_id))
            self._db.commit()
        if cur.rowcount == 0:
            raise MemoryError_("not_found", "Запись не найдена", 404)
        self._cache.pop(memory_id, None)
        return self.get(memory_id) or {}

    def delete(self, memory_id: str, tombstone: bool = True) -> bool:
        with self._lock:
            if tombstone:
                self._db.execute("INSERT OR IGNORE INTO memory_tombstones (remote_id) SELECT remote_id FROM memories "
                                 "WHERE id = ? AND remote_id IS NOT NULL", (memory_id,))
            cur = self._db.execute("DELETE FROM memories WHERE id = ?", (memory_id,))
            self._db.commit()
        self._cache.pop(memory_id, None)
        return cur.rowcount > 0

    def clear(self) -> int:
        with self._lock:
            self._db.execute("INSERT OR IGNORE INTO memory_tombstones (remote_id) SELECT remote_id FROM memories "
                             "WHERE remote_id IS NOT NULL")
            cur = self._db.execute("DELETE FROM memories")
            self._db.commit()
        self._cache.clear()
        return cur.rowcount

    # Sync with Cipherion (cipherion.py) -----------------------------------------------------

    def sync_rows(self) -> list[dict]:
        with self._lock:
            rows = self._db.execute("SELECT id, text, remote_id, synced_text FROM memories ORDER BY created_at").fetchall()
        return [dict(r) for r in rows]

    def set_remote(self, memory_id: str, remote_id: str | None, synced_text: str | None) -> None:
        with self._lock:
            self._db.execute("UPDATE memories SET remote_id = ?, synced_text = ? WHERE id = ?",
                             (remote_id, synced_text, memory_id))
            self._db.commit()

    def tombstones(self) -> list[str]:
        with self._lock:
            return [r[0] for r in self._db.execute("SELECT remote_id FROM memory_tombstones").fetchall()]

    def drop_tombstone(self, remote_id: str) -> None:
        with self._lock:
            self._db.execute("DELETE FROM memory_tombstones WHERE remote_id = ?", (remote_id,))
            self._db.commit()

    def unlink_remote(self) -> None:
        """Cypher was disconnected from Cipherion: keep the records, forget their messenger ids."""
        with self._lock:
            self._db.execute("UPDATE memories SET remote_id = NULL, synced_text = NULL")
            self._db.execute("DELETE FROM memory_tombstones")
            self._db.commit()

    # Search --------------------------------------------------------------------------------

    def _vec(self, item: dict) -> Counter:
        key = item["id"]
        cached = self._cache.get(key)
        if cached is None:
            cached = self._cache[key] = _features(item["text"])
        return cached

    def _embeddings(self, items: list[dict], model: str) -> dict[str, list[float]]:
        """Stored embeddings for the items, computing missing ones (in small batches)."""
        with self._lock:
            rows = self._db.execute("SELECT id, embedding, embed_model FROM memories").fetchall()
        have = {r["id"]: json.loads(r["embedding"]) for r in rows if r["embedding"] and r["embed_model"] == model}
        missing = [i for i in items if i["id"] not in have]
        for start in range(0, len(missing), 32):
            batch = missing[start:start + 32]
            vecs = self.embedder.embed([i["text"] for i in batch]) if self.embedder else None
            if vecs is None:
                break
            with self._lock:
                for item, vec in zip(batch, vecs):
                    have[item["id"]] = vec
                    self._db.execute("UPDATE memories SET embedding = ?, embed_model = ? WHERE id = ?",
                                     (json.dumps(vec), model, item["id"]))
                self._db.commit()
        return have

    def search(self, query: str, limit: int = 10, min_score: float = 0.08, semantic: bool = True) -> list[dict]:
        q = _features(query or "")
        if not q and not (query or "").strip():
            return []
        items = self.list()
        dense: dict[str, list[float]] = {}
        qvec: list[float] | None = None
        model = self.embedder.model() if (semantic and self.embedder and items) else None
        if model:
            got = self.embedder.embed([query])
            if got:
                qvec = got[0]
                dense = self._embeddings(items, model)
        scored = []
        for item in items:
            lexical = _cosine(q, self._vec(item))
            score = lexical
            if qvec is not None and item["id"] in dense:
                meaning = _dense_cos(qvec, dense[item["id"]])
                # Embedding similarity of unrelated sentences is ~0.3-0.5; rescale so only real matches count.
                score = max(lexical, (meaning - 0.5) / 0.4)
            if score >= min_score:
                scored.append({**item, "score": round(min(score, 1.0), 3)})
        scored.sort(key=lambda x: x["score"], reverse=True)
        return scored[:limit]

    def context_for(self, query: str, limit: int = 8) -> list[str]:
        """Notes to show the model: everything when memory is small, otherwise the most relevant ones."""
        items = self.list()
        if len(items) <= limit:
            return [i["text"] for i in items]
        hits = self.search(query, limit=limit, min_score=0.1)
        if len(hits) < 3:  # keep the newest facts in view as well
            seen = {h["id"] for h in hits}
            hits += [i for i in items if i["id"] not in seen][: 3 - len(hits)]
        return [h["text"] for h in hits]

    def forget(self, query: str) -> dict | None:
        hits = self.search(query, limit=1, min_score=0.3)
        if not hits:
            return None
        self.delete(hits[0]["id"])
        return hits[0]
