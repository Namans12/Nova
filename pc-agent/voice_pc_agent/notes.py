"""NOVA's notes, on top of cogmem's database.

Saving never waits for Ollama. A note is stored at once, and a background
thread adds its vector when Ollama can make one. Until then the note is found
by matching words. The same thread replaces the stand-in vectors that earlier
versions stored while Ollama was down."""
from __future__ import annotations

import json
import logging
import sqlite3
import sys
import threading
import time
import unicodedata
from collections import Counter
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "cogmem-llm"))

from cogmem import CognitiveAgent, MemoryStore  # noqa: E402
from cogmem.loops.consolidation import consolidate as consolidate_episodes  # noqa: E402
from cogmem.loops.maintenance import DecayConfig, apply_decay  # noqa: E402
from cogmem.memory.retrieval import RetrievalWeights, score  # noqa: E402
from cogmem.memory.store import Memory  # noqa: E402

ACTION_NOTE_DAYS = 90
_QUESTION_TIMEOUT_SEC = 1.0  # the dispatcher gives the whole lookup 1.5 s
_VECTOR_TIMEOUT_SEC = 60.0  # the first request loads the model
_RETRY_SEC = 60.0
_TIDY_SEC = 3600.0
_STAND_IN_WIDTH = 256
_FAILURES_IN_A_ROW = 5
DEFAULT_MODEL = "nomic-embed-text"
_WORDS_NEEDED = 0.5  # share of the question's words a note must contain
_WORDS_NEEDED_TO_FORGET = 0.75
_FILLER = frozenset(
    "a about all am an and any are as at be been but by can could did do does for from had has have how i if in is it "
    "its just like me my mine need of on or our please s should so some t tell that the their them then there these "
    "they this to up us want was we were what whats when where which who why will with would you your".split()
)


class EmbedRefused(Exception):
    """Ollama is running but will not make a vector for this text."""


class EmbedFailed(Exception):
    """Ollama is running but failed on this text; another may still work."""


def _words(text: str) -> frozenset[str]:
    found = set()
    # Vowel signs in Hindi and other scripts are marks, which \w leaves out.
    kept = "".join(char if unicodedata.category(char)[0] in "LMN" else " " for char in text.casefold())
    for word in kept.split():
        if word in _FILLER:
            continue
        for ending in ("ing", "ed", "es", "s", "e"):  # park, parked, parking
            if word.endswith(ending) and len(word) - len(ending) >= 3:
                word = word[: -len(ending)]
                break
        found.add(word)
    return frozenset(found)


def _same(text: str) -> str:
    """Equal for notes that differ only in capitals, spaces or a final stop.
    Not in other punctuation: 1.5 mg is not 15 mg."""
    return " ".join(text.casefold().split()).rstrip(" .!?")


def _kind(note: Memory) -> str:
    """"unconfirmed" is for notes from before the owner alone could save: the
    model wrote those, perhaps from a web page."""
    return note.meta.get("kind") or ("fact" if note.source == "owner" else "unconfirmed")


def _unit(vector) -> np.ndarray:
    vector = np.asarray(vector, dtype=np.float32)
    length = float(np.linalg.norm(vector))
    if not np.isfinite(length) or length == 0:
        raise EmbedRefused("empty vector")
    return vector / length


class NoteStore:
    """`embed(text, timeout)` returns a vector, or raises: EmbedRefused for a
    text that will never work, EmbedFailed for one that failed this time, and
    anything else when Ollama can't be used now. `model` is what it uses."""

    def __init__(
        self, db_path: Path | str, embed: Callable[[str, float], list[float]], *, model: str = DEFAULT_MODEL,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._path = Path(db_path)
        self._embed = embed
        self._model = model
        self._clock = clock
        self.agent = CognitiveAgent(
            store=MemoryStore(str(db_path), clock=clock, check_same_thread=False), clock=clock,
        )
        # cogmem's own default is the hashed stand-in, which must never be stored again.
        self.agent.llm.embed = lambda text: _unit(self._embed(text, _VECTOR_TIMEOUT_SEC)).tolist()
        self.lock = threading.RLock()  # one connection shared by all threads
        self._wake = threading.Event()
        self._refused: set[str] = set()
        self._failures: Counter[str] = Counter()
        self._repaired = False
        self._repair_tried = float("-inf")
        self._load_model = False

    @property
    def _db(self) -> sqlite3.Connection:
        return self.agent.store.conn

    def close(self) -> None:
        with self.lock:
            self._db.close()

    # --- saving ---

    def remember(self, text: str, kind: str = "fact") -> str:
        """`kind` "action" is for notes NOVA makes by itself; those expire."""
        text = " ".join(text.split())
        now = self._clock()
        meta = {"kind": kind}
        if kind == "action":
            meta["expires_at"] = now + ACTION_NOTE_DAYS * 86400
        with self.lock:
            for note in self._active():
                if _same(note.text) == _same(text) and (_kind(note) == kind or (kind, _kind(note)) == ("fact", "unconfirmed")):
                    self.agent.store.update(
                        note.id, text=text, created_at=now, last_access=now, meta={**note.meta, **meta},
                        **({"source": "owner", "importance": 8.0} if kind == "fact" else {}),
                    )
                    return note.id
            note_id = self.agent.store.add(Memory(
                text=text, mtype="semantic" if kind == "fact" else "action", source="owner" if kind == "fact" else "nova",
                importance=8.0 if kind == "fact" else 3.0,  # cogmem never lets 7 and above fade
                created_at=now, last_access=now, meta=meta, project=self.agent.active_project if kind == "fact" else None,
            ))
            if kind == "fact":
                try:
                    self.agent.controller.ingest_graph(text, source_memory=note_id)
                except Exception:
                    logging.warning("Could not add a note to the graph; the note itself is saved", exc_info=True)
        self._wake.set()
        return note_id

    def save_steps(self, request: str, steps: list[str]) -> str:
        with self.lock:
            steps_id = self.agent.controller.learn_skill(" ".join(request.split()), "Steps the owner asked NOVA to keep", steps)
        self._wake.set()
        return steps_id

    # --- finding ---

    def _active(self) -> list[Memory]:
        now = self._clock()
        return [note for note in self.agent.store.all() if note.meta.get("expires_at", now + 1) > now]

    def _saved_steps(self) -> list[sqlite3.Row]:
        rows = self._db.execute("SELECT id, name, steps, tags, updated_at FROM skills").fetchall()
        return [row for row in rows if "forgotten" not in json.loads(row["tags"] or "[]")]

    def _vector_of(self, text: str) -> np.ndarray | None:
        try:
            return _unit(self._embed(text, _QUESTION_TIMEOUT_SEC))
        except Exception as error:
            logging.info("Searching notes by words, because Ollama did not answer: %s", error)
            self._load_model = True
            self._wake.set()
            return None

    def _compare(self, text: str, vector: np.ndarray | None, items: list[tuple[str, str]]) -> dict[str, tuple[float | None, float]]:
        """For each (id, text): similarity, or None without two comparable
        vectors, and the share of the question's words it contains."""
        stored = {}
        if vector is not None:
            for item_id, other, comparable in self._vectors():
                if comparable and len(other) == len(vector):
                    stored[item_id] = other
        asked = _words(text)
        return {
            item_id: (
                float(vector @ _unit(stored[item_id])) if item_id in stored else None,
                len(asked & _words(item_text)) / len(asked) if asked else 0.0,
            )
            for item_id, item_text in items
        }

    def find(
        self, text: str, min_similarity: float, limit: int = 5, *, owner_asks: bool = False, notes: bool = True,
        steps: bool = False,
    ) -> dict:
        """Notes and saved steps close to `text`, best first. No text at all
        gives the latest facts. When the owner asks, matching words are enough
        even if the meaning isn't close, and unconfirmed notes are included."""
        with self.lock:
            candidates = [note for note in self._active() if owner_asks or _kind(note) != "unconfirmed"] if notes else []
            saved = self._saved_steps() if steps else []
        if not text.strip():
            facts = [note for note in candidates if _kind(note) != "action"]
            facts.sort(key=lambda note: (_kind(note) != "fact", -note.created_at))
            return {"notes": [self._shown(note) for note in facts[:limit]], "steps": None}
        if not candidates and not saved:
            return {"notes": [], "steps": None}

        vector = self._vector_of(text)  # outside the lock: it can take a second
        with self.lock:
            matches = self._compare(
                text, vector, [(note.id, note.text) for note in candidates] + [(row["id"], row["name"]) for row in saved],
            )

        def closeness(item_id: str, words_needed: float, words_count: bool) -> float | None:
            similarity, share = matches[item_id]
            by_words = share if (words_count or similarity is None) and share >= words_needed else None
            by_meaning = similarity if similarity is not None and similarity >= min_similarity else None
            return max((value for value in (by_words, by_meaning) if value is not None), default=None)

        close = [(closeness(note.id, _WORDS_NEEDED, owner_asks), note) for note in candidates]
        close = sorted(((value, note) for value, note in close if value is not None), key=lambda pair: -pair[0])
        best = max(
            ((value, row) for row in saved if (value := closeness(row["id"], _WORDS_NEEDED_TO_FORGET, False)) is not None),
            key=lambda pair: pair[0], default=None,
        )
        return {
            "notes": [self._shown(note) for _, note in close[:limit]],
            "steps": None if best is None else {
                "request": best[1]["name"], "steps": json.loads(best[1]["steps"]), "date": _day(best[1]["updated_at"]),
            },
        }

    @staticmethod
    def _shown(note: Memory) -> dict:
        return {"text": note.text, "date": _day(note.created_at), "kind": _kind(note)}

    def recall(self, query: str, k: int, project: str | None = None) -> list[dict]:
        """For the model: cogmem's own ranking, which mixes in age and
        importance, plus the plain similarity."""
        vector = self._vector_of(query)
        with self.lock:
            notes = [note for note in self._active() if project is None or note.project in {None, project}]
            matches = self._compare(query, vector, [(note.id, note.text) for note in notes])
            now, weights = self._clock(), RetrievalWeights()
            ranked = []
            for note in notes:
                similarity, share = matches[note.id]
                ranked.append((score(note, similarity if similarity is not None else share, now, weights), similarity, note))
            ranked.sort(key=lambda item: -item[0])
            for _, _, note in ranked[:k]:
                self.agent.store.touch(note.id)
        return [
            {
                **self._shown(note), "score": round(mixed, 3),
                "similarity": None if similarity is None else round(similarity, 3),
                "importance": note.importance, "project": note.project or "global",
            }
            for mixed, similarity, note in ranked[:k]
        ]

    def graph(self, limit: int) -> dict:
        """Leaves out what is only known from notes that were forgotten."""
        with self.lock:
            notes = {note.id: note.text.casefold() for note in self._active()}
            edges = [
                {"src": row["src"], "rel": row["rel"], "dst": row["dst"]}
                for row in self._db.execute(
                    "SELECT e.rel, e.source_memory, s.name src, d.name dst FROM edges e "
                    "JOIN entities s ON e.src = s.id JOIN entities d ON e.dst = d.id",
                )
                if row["source_memory"] is None or row["source_memory"] in notes
            ]
            linked = {name for edge in edges for name in (edge["src"], edge["dst"])}
            entities = [
                {"name": row["name"], "etype": row["etype"]}
                for row in self._db.execute("SELECT name, etype FROM entities")
                if row["name"] in linked or any(row["name"].casefold() in text for text in notes.values())
            ]
        return {"entities": entities[:limit], "relations": edges[:limit]}

    # --- forgetting ---

    def forget(self, text: str, min_similarity: float, *, steps: bool = False) -> dict | None:
        """Hide the closest note, or the closest saved steps, and say which.
        Changes nothing if none is close enough."""
        vector = self._vector_of(text)
        with self.lock:
            if steps:
                items = {row["id"]: (row["name"], "steps", row["updated_at"]) for row in self._saved_steps()}
            else:
                items = {note.id: (note.text, _kind(note), note.created_at) for note in self._active()}
            matches = self._compare(text, vector, [(item_id, item[0]) for item_id, item in items.items()])
            asked, close = _words(text), []
            for item_id, (similarity, share) in matches.items():
                shown, kind, when = items[item_id]
                exact = _same(shown) == _same(text)
                if exact or share >= _WORDS_NEEDED_TO_FORGET or (similarity is not None and similarity >= min_similarity):
                    in_common = len(asked & _words(shown)) / max(1, len(asked | _words(shown)))
                    # What NOVA noted by itself comes last, and a note without
                    # one of the words comes after those that have them all.
                    close.append(((not exact, kind == "action", share < 1), similarity, in_common, when, item_id))
            if not close:
                return None
            first = min(group for group, *_ in close)
            close = [item[1:] for item in close if item[0] == first]
            if any(similarity is None for similarity, *_ in close):  # similarity and shared words are not one scale
                close = [(0.0, *rest) for _, *rest in close]
            item_id = max(close)[-1]
            shown, kind, when = items[item_id]
            if steps:
                self._db.execute("UPDATE skills SET tags = '[\"forgotten\"]' WHERE id = ?", (item_id,))
                self._db.commit()
            else:
                # Its links go, so that saving it again can add them again.
                self._db.execute("DELETE FROM edges WHERE source_memory = ?", (item_id,))
                self.agent.store.update(item_id, status="forgotten")
            return {"text": shown, "date": _day(when), "kind": kind}

    def expire(self) -> int:
        """Delete NOVA's own notes that are past their date."""
        now = self._clock()
        with self.lock:
            old = [note.id for note in self.agent.store.all(status="") if note.meta.get("expires_at", now + 1) <= now]
            for note_id in old:
                self._db.execute("DELETE FROM memories WHERE id = ?", (note_id,))
                self._db.execute("DELETE FROM vectors WHERE id = ?", (note_id,))
            self._db.commit()
        return len(old)

    # --- vectors ---

    def has_vectors(self) -> bool:
        with self.lock:
            return self._db.execute("SELECT 1 FROM vectors LIMIT 1").fetchone() is not None

    def _vectors(self) -> list[tuple[str, np.ndarray, bool]]:
        """Every vector, and whether it can be compared with a new one. Those
        without a model were stored by older code: cogmem's hashed stand-ins,
        bare or padded with zeros, or real ones from the default model."""
        known = self._db.execute("SELECT 1 FROM sqlite_master WHERE name = 'nova_vector_models'").fetchone()
        models = dict(self._db.execute("SELECT id, model FROM nova_vector_models").fetchall()) if known else {}
        found = []
        for row in self._db.execute("SELECT id, vec FROM vectors"):
            vector = np.frombuffer(row["vec"], dtype=np.float32)
            if row["id"] in models:
                comparable = models[row["id"]] == self._model
            else:
                comparable = self._model == DEFAULT_MODEL and bool(vector[_STAND_IN_WIDTH:].any())
            found.append((row["id"], vector, comparable))
        return found

    def repair(self) -> int:
        """Remove vectors that can't be compared with new ones, so those notes
        get new ones."""
        with self.lock:
            self._repair_tried = time.monotonic()
            useless = [(item_id,) for item_id, _, comparable in self._vectors() if not comparable]
            if useless:
                backup = self._back_up()
                try:
                    self._db.executemany("DELETE FROM vectors WHERE id = ?", useless)
                    self._db.commit()
                except sqlite3.Error:
                    self._db.rollback()
                    backup.unlink(missing_ok=True)  # nothing changed, and the next try makes another
                    raise
                logging.info("Replacing %d old vectors; the old database is kept as %s", len(useless), backup)
            self._repaired = True
        return len(useless)

    def _back_up(self) -> Path:
        number, target = 1, self._path.with_name(f"{self._path.stem}.before-repair{self._path.suffix}")
        while target.exists():
            number += 1
            target = self._path.with_name(f"{self._path.stem}.before-repair-{number}{self._path.suffix}")
        copy = sqlite3.connect(target)
        try:
            self._db.backup(copy)
        except sqlite3.Error:
            copy.close()
            target.unlink(missing_ok=True)
            raise
        copy.close()
        return target

    def fill_vectors(self) -> bool:
        """Make the missing vectors. False if some have to wait."""
        with self.lock:
            have = {row["id"] for row in self._db.execute("SELECT id FROM vectors")} | self._refused
            missing = [(note.id, note.text) for note in self._active() if note.id not in have]
            missing += [(row["id"], row["name"]) for row in self._saved_steps() if row["id"] not in have]
        if not missing and self._load_model:
            missing = [("", "warm up")]
        missing.sort(key=lambda item: self._failures[item[0]])  # a note that keeps failing goes last
        failed_in_a_row, all_done = 0, True
        for item_id, text in missing:
            try:
                vector = _unit(self._embed(text, _VECTOR_TIMEOUT_SEC))
            except EmbedRefused as error:
                logging.warning("Ollama refused a note, which stays searchable by words: %s", error)
                self._refused.add(item_id)
                continue
            except Exception as error:
                self._failures[item_id] += 1
                failed_in_a_row, all_done = failed_in_a_row + 1, False
                if isinstance(error, EmbedFailed) and failed_in_a_row < _FAILURES_IN_A_ROW:
                    continue
                logging.info("Ollama is not available, so notes are searched by words for now: %s", error)
                return False
            failed_in_a_row = 0
            self._load_model = False
            if item_id:
                with self.lock:
                    self._db.execute("CREATE TABLE IF NOT EXISTS nova_vector_models (id TEXT PRIMARY KEY, model TEXT)")
                    self._db.execute("INSERT OR REPLACE INTO vectors (id, vec) VALUES (?, ?)", (item_id, vector.tobytes()))
                    self._db.execute("INSERT OR REPLACE INTO nova_vector_models VALUES (?, ?)", (item_id, self._model))
                    self._db.commit()
        return all_done

    def run_worker(self) -> None:
        while True:
            self._wake.clear()
            try:
                # It can fail at the start, for example because the file is locked.
                if not self._repaired and time.monotonic() - self._repair_tried >= _RETRY_SEC:
                    self.repair()
                self.expire()
                done = self.fill_vectors() and self._repaired
            except Exception:
                logging.exception("Looking after the notes failed; trying again later")
                done = False
            self._wake.wait(_TIDY_SEC if done else _RETRY_SEC)

    # --- cogmem's own maintenance ---

    def fade(self) -> int:
        with self.lock:
            return len(apply_decay(self.agent.store, DecayConfig(), clock=self._clock))

    def wipe(self) -> None:
        with self.lock:
            for table in ("memories", "vectors", "entities", "edges", "skills"):
                self._db.execute(f"DELETE FROM {table}")
            self._db.commit()

    def consolidate(self) -> int:
        with self.lock:
            return len(consolidate_episodes(self.agent.controller, min_cluster=2, sim_threshold=0.35))


def _day(when: float) -> str:
    return datetime.fromtimestamp(when).date().isoformat()
