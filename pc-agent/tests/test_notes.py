from __future__ import annotations

import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import zlib
from pathlib import Path
from unittest.mock import patch

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from voice_pc_agent.notes import EmbedFailed, EmbedRefused, NoteStore  # noqa: E402

DAY = 86400.0
CUTOFF = 0.6
# Words in one group mean much the same to the fake Ollama below.
_MEANINGS = (
    "home live delhi weather flat address", "car park level vehicle", "book library due read",
    "message whatsapp text late chat", "spotify music song play", "aisle seat flight plane",
)


class FakeOllama:
    """Vectors in which texts about the same thing are close."""

    def __init__(self) -> None:
        self.up = True
        self.delay = 0.0
        self.refuses = ""
        self.width = 768
        self.asked: list[tuple[str, float]] = []

    def __call__(self, text: str, timeout: float) -> list[float]:
        self.asked.append((text, timeout))
        if self.delay:
            time.sleep(min(self.delay, timeout))
            if self.delay > timeout:
                raise TimeoutError
        if not self.up:
            raise ConnectionError("Ollama is not running")
        if self.refuses and self.refuses in text:
            raise EmbedRefused("too long")
        vector = np.zeros(self.width)
        vector[-1] = 0.2  # no text is exactly unrelated
        for word in text.lower().replace("?", " ").replace(".", " ").split():
            groups = [i for i, group in enumerate(_MEANINGS) if any(word.startswith(known) for known in group.split())]
            for index in groups or [10 + zlib.crc32(word.encode()) % 50]:
                vector[(300 if self.width > 400 else 100) + index] += 1 if groups else 0.3
        return list(vector * 3)  # not of length 1, like Ollama's older endpoint


class StoreCase(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "memory.sqlite"
        self.now = 1_800_000_000.0
        self.ollama = FakeOllama()
        self.store = self.open()

    def open(self) -> NoteStore:
        store = NoteStore(self.path, self.ollama, clock=lambda: self.now)
        self.addCleanup(store.close)
        return store

    def found(self, text: str, **kwargs) -> list[str]:
        return [note["text"] for note in self.store.find(text, CUTOFF, **kwargs)["notes"]]

    def vectors(self) -> dict[str, np.ndarray]:
        rows = self.store.agent.store.conn.execute(
            "SELECT m.text, v.vec FROM memories m JOIN vectors v ON v.id = m.id"
        )
        return {row["text"]: np.frombuffer(row["vec"], dtype=np.float32) for row in rows}


class SavingTests(StoreCase):
    def test_everything_asked_for_is_stored(self) -> None:
        # The first three were dropped by cogmem's scorer.
        texts = (
            "I live in Delhi now", "My book is due on Friday", "my car is parked on level 3", "ok", "hi mum",
            "what I like is tea?", "the weather app is broken",
        )
        for text in texts:
            self.store.remember(text)
        self.assertEqual({note["text"] for note in self.store.find("", CUTOFF, limit=20)["notes"]}, set(texts))

    def test_saving_never_waits_for_ollama(self) -> None:
        self.ollama.delay = 5
        started = time.monotonic()
        self.store.remember("I live in Delhi")
        self.store.save_steps("message Sam", ["a", "b"])
        self.assertLess(time.monotonic() - started, 0.5)
        self.assertEqual(self.ollama.asked, [])

    def test_the_same_note_twice_is_one_note_with_the_new_date(self) -> None:
        self.store.remember("I live in Delhi")
        self.now += 3 * DAY
        self.store.remember("i live in delhi.")
        notes = self.store.find("", CUTOFF)["notes"]
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes[0]["date"], time.strftime("%Y-%m-%d", time.localtime(self.now)))

    def test_notes_that_differ_in_punctuation_are_different_notes(self) -> None:
        texts = ["my dose is 15 mg", "my dose is 1.5 mg", "flat 123", "flat 12/3", "I write C", "I write C++", "मेरा घर", "मेरी घर"]
        for text in texts:
            self.store.remember(text)
        self.assertCountEqual([note["text"] for note in self.store.find("", CUTOFF, 20)["notes"]], texts)

    def test_saying_it_again_keeps_the_latest_wording(self) -> None:
        self.store.remember("sam likes tea.")
        self.store.remember("Sam likes  tea")
        self.assertEqual([note["text"] for note in self.store.find("", CUTOFF)["notes"]], ["Sam likes tea"])

    def test_words_with_vowel_signs_stay_whole(self) -> None:
        self.ollama.up = False
        self.store.remember("मेरा घर दिल्ली में है")
        self.assertEqual(len(self.found("दिल्ली")), 1)
        self.assertEqual(self.found("दाल"), [])

    def test_survives_a_restart(self) -> None:
        self.store.remember("I live in Delhi")
        self.store = self.open()
        self.assertEqual(self.found("where do I live"), ["I live in Delhi"])


class FindingTests(StoreCase):
    def setUp(self) -> None:
        super().setUp()
        for text in ("I live in Delhi", "my car is on level 3", "I like aisle seats"):
            self.now += 60
            self.store.remember(text)
        self.store.fill_vectors()

    def test_finds_by_meaning_and_leaves_out_the_rest(self) -> None:
        self.assertEqual(self.found("what's the weather at home?"), ["I live in Delhi"])
        self.assertEqual(self.found("which vehicle did I park"), ["my car is on level 3"])
        self.assertEqual(self.found("tell me a joke"), [])

    def test_finds_by_words_when_ollama_is_down(self) -> None:
        self.ollama.up = False
        self.assertEqual(self.found("where did I leave my car"), ["my car is on level 3"])
        self.assertEqual(self.found("do I live in Delhi"), ["I live in Delhi"])
        self.assertEqual(self.found("what is it that I do"), [])  # only filler words

    def test_a_note_without_a_vector_is_found_by_words_while_ollama_is_up(self) -> None:
        self.store.remember("The spare key is under the blue pot")
        self.assertEqual(self.found("where is the spare key"), ["The spare key is under the blue pot"])

    def test_words_only_help_when_asked_for_once_there_is_a_vector(self) -> None:
        self.store.remember("The spare key is under the blue pot")
        self.store.fill_vectors()
        self.assertEqual(self.found("open spare tabs"), [])
        self.assertEqual(self.found("spare key", owner_asks=True), ["The spare key is under the blue pot"])

    def test_a_slow_ollama_costs_about_a_second(self) -> None:
        self.ollama.delay = 30
        started = time.monotonic()
        self.assertEqual(self.found("do I live in Delhi"), ["I live in Delhi"])
        self.assertLess(time.monotonic() - started, 1.4)

    def test_limit_and_order(self) -> None:
        for n in range(8):
            self.store.remember(f"parked car number {n}")
        self.store.fill_vectors()
        self.assertEqual(len(self.found("car", limit=5)), 5)

    def test_empty_question_gives_the_latest_facts(self) -> None:
        self.store.remember('Asked: "play a song". Did: opened spotify.', kind="action")
        self.assertEqual(self.found("", limit=2), ["I like aisle seats", "my car is on level 3"])

    def test_vectors_of_another_width_do_not_break_the_search(self) -> None:
        self.ollama.width = 384
        self.assertEqual(self.found("do I live in Delhi"), ["I live in Delhi"])
        self.store.recall("Delhi", 5)

    def test_recall_reports_plain_similarity(self) -> None:
        results = self.store.recall("weather at home", 5)
        self.assertEqual(results[0]["text"], "I live in Delhi")
        self.assertGreater(results[0]["similarity"], 0.9)
        self.assertLess(results[-1]["similarity"], 0.3)
        self.assertGreater(results[0]["score"], results[0]["similarity"])  # still cogmem's mixed ranking

    def test_only_recall_counts_as_use(self) -> None:
        self.found("do I live in Delhi")
        count = "SELECT access_count FROM memories WHERE text = 'I live in Delhi'"
        self.assertEqual(self.store.agent.store.conn.execute(count).fetchone()[0], 0)

    def test_searching_from_several_threads(self) -> None:
        problems = []

        def work(n: int) -> None:
            try:
                for i in range(10):
                    self.store.remember(f"thread {n} note {i}")
                    self.found("do I live in Delhi")
                    self.store.fill_vectors()
            except Exception as error:
                problems.append(error)

        threads = [threading.Thread(target=work, args=(n,)) for n in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(problems, [])


class VectorTests(StoreCase):
    def test_vectors_arrive_once_ollama_is_back(self) -> None:
        self.ollama.up = False
        self.store.remember("I live in Delhi")
        self.assertFalse(self.store.fill_vectors())
        self.assertEqual(self.vectors(), {})
        self.ollama.up = True
        self.assertTrue(self.store.fill_vectors())
        self.assertAlmostEqual(float(np.linalg.norm(self.vectors()["I live in Delhi"])), 1.0, places=5)
        self.assertEqual(self.found("what's the weather at home?"), ["I live in Delhi"])

    def test_a_note_ollama_refuses_does_not_hold_up_the_others(self) -> None:
        self.ollama.refuses = "endless"
        self.store.remember("endless text")
        self.store.remember("I live in Delhi")
        self.assertTrue(self.store.fill_vectors())
        self.assertEqual(set(self.vectors()), {"I live in Delhi"})
        asked = len(self.ollama.asked)
        self.assertTrue(self.store.fill_vectors())
        self.assertEqual(len(self.ollama.asked), asked)  # not asked again and again

    def test_a_note_that_keeps_failing_does_not_hold_up_the_others(self) -> None:
        for error in (EmbedFailed, TimeoutError):  # Ollama's own error, and one that takes too long
            with self.subTest(error=error):
                self.store.wipe()
                for text in ("odd one", "I live in Delhi", "my car is red"):
                    self.store.remember(text)

                def embed(text: str, timeout: float) -> list[float]:
                    if text == "odd one":
                        raise error("no")
                    return self.ollama(text, timeout)

                self.store._embed = embed
                self.assertFalse(self.store.fill_vectors())  # so it is tried again
                self.store.fill_vectors()
                self.assertEqual(set(self.vectors()), {"I live in Delhi", "my car is red"})

    def test_gives_up_for_now_when_everything_fails(self) -> None:
        for number in range(20):
            self.store.remember(f"note {number}")
        tried = []

        def embed(text: str, timeout: float) -> list[float]:
            tried.append(text)
            raise EmbedFailed("no")

        self.store._embed = embed
        self.assertFalse(self.store.fill_vectors())
        self.assertEqual(len(tried), 5)

    def test_the_worker_fills_in_new_notes_by_itself(self) -> None:
        threading.Thread(target=self.store.run_worker, daemon=True).start()
        self.store.remember("I live in Delhi")
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline and not self.store.has_vectors():
            time.sleep(0.01)
        self.assertTrue(self.store.has_vectors())

    def test_a_note_forgotten_while_its_vector_is_made(self) -> None:
        self.store.remember("I live in Delhi")
        embed = self.store._embed

        def forget_first(text, timeout):
            self.store._embed = embed
            self.store.forget("I live in Delhi", CUTOFF)
            return embed(text, timeout)

        self.store._embed = forget_first
        self.store.fill_vectors()
        self.assertEqual(self.found("where do I live"), [])


class RepairTests(StoreCase):
    def old_note(self, text: str, vector) -> None:
        from voice_pc_agent.notes import Memory

        self.store.agent.store.add(Memory(text=text), vector=vector)

    def test_stand_ins_are_replaced_after_a_backup(self) -> None:
        stand_in = [0.5] * 4 + [0.0] * 764
        real = self.ollama("car park", 1)
        self.old_note("I live in Delhi", stand_in)
        self.old_note("old short vector about a book", [0.1] * 256)
        self.old_note("my car is on level 3", real)
        self.assertEqual(self.store.repair(), 2)
        self.assertEqual(set(self.vectors()), {"my car is on level 3"})
        with sqlite3.connect(self.path.with_name("memory.before-repair.sqlite")) as backup:
            self.assertEqual(backup.execute("SELECT COUNT(*) FROM vectors").fetchone()[0], 3)
        backup.close()
        self.assertEqual(self.found("do I live in Delhi", owner_asks=True), ["I live in Delhi"])
        self.store.fill_vectors()
        self.assertEqual(self.found("weather at home", owner_asks=True), ["I live in Delhi"])

    def test_vectors_of_another_model_are_replaced_once(self) -> None:
        self.store.remember("I live in Delhi")
        self.store.fill_vectors()
        self.store.repair()
        self.store.close()
        for width in (768, 200):  # a small model's vectors are not stand-ins
            self.ollama.width = width + 1 if width == 768 else width
            other = NoteStore(self.path, self.ollama, model=f"other-{width}", clock=lambda: self.now)
            self.addCleanup(other.close)
            self.assertEqual(other.repair(), 1)
            other.fill_vectors()
            self.assertEqual(len(other.find("weather at home", CUTOFF)["notes"]), 1)
            self.assertEqual(other.repair(), 0)
            other.close()
        again = NoteStore(self.path, self.ollama, model="other-200", clock=lambda: self.now)
        self.addCleanup(again.close)
        self.assertEqual(again.repair(), 0)
        self.assertEqual(len(again.find("weather at home", CUTOFF)["notes"]), 1)

    def test_vectors_older_code_adds_later_are_replaced_too(self) -> None:
        self.store.remember("I live in Delhi")
        self.store.fill_vectors()
        self.store.close()
        store = NoteStore(self.path, self.ollama, model="other", clock=lambda: self.now)
        self.addCleanup(store.close)
        store.repair()
        store.fill_vectors()
        self.store = store
        self.old_note("my car is red", self.ollama("car", 1))  # what the code before this change does
        self.assertEqual(store.repair(), 1)
        self.assertEqual(set(self.vectors()), {"I live in Delhi"})

    def test_opens_an_old_database_it_cannot_write_to(self) -> None:
        self.old_note("I live in Delhi", self.ollama("home", 1))
        self.store.close()
        self.path.chmod(0o444)
        self.addCleanup(self.path.chmod, 0o644)
        self.store = self.open()
        self.assertEqual(self.found("weather at home", owner_asks=True), ["I live in Delhi"])

    def test_nothing_to_repair_makes_no_backup(self) -> None:
        self.store.remember("I live in Delhi")
        self.store.fill_vectors()
        self.assertEqual(self.store.repair(), 0)
        self.assertEqual(sorted(p.name for p in self.path.parent.glob("*repair*")), [])

    def test_an_earlier_backup_is_kept(self) -> None:
        earlier = self.path.with_name("memory.before-repair.sqlite")
        earlier.write_text("precious")
        self.old_note("I live in Delhi", [0.1] * 256)
        self.store.repair()
        self.assertEqual(earlier.read_text(), "precious")
        self.assertEqual(len(list(self.path.parent.glob("*repair*"))), 2)

    def test_without_a_backup_nothing_is_removed_and_stand_ins_are_ignored(self) -> None:
        self.old_note("I live in Delhi", [1.0] + [0.0] * 767)
        self.store._back_up = lambda: (_ for _ in ()).throw(OSError("disk full"))
        with self.assertRaises(OSError):
            self.store.repair()
        self.assertEqual(len(self.vectors()), 1)
        self.assertEqual(self.found("do I live in Delhi", owner_asks=True), ["I live in Delhi"])

    def test_the_worker_repairs_what_the_start_could_not(self) -> None:
        self.old_note("I live in Delhi", [1.0] + [0.0] * 767)
        self.ollama.up = False  # so that every question wakes the worker
        lock = sqlite3.connect(self.path, isolation_level=None)
        self.addCleanup(lock.close)
        self.store.agent.store.conn.execute("PRAGMA busy_timeout = 0")
        lock.execute("BEGIN IMMEDIATE")
        with patch("voice_pc_agent.notes._RETRY_SEC", 0.5), self.assertLogs(level="ERROR"):
            with self.assertRaises(sqlite3.OperationalError):
                self.store.repair()
            threading.Thread(target=self.store.run_worker, daemon=True).start()
            for _ in range(10):
                self.found("do I live in Delhi", owner_asks=True)
                time.sleep(0.01)
            self.assertEqual(list(self.path.parent.glob("*before-repair*")), [])
            time.sleep(0.6)  # one more try, which also fails
            self.assertEqual(list(self.path.parent.glob("*before-repair*")), [])
            lock.execute("ROLLBACK")
            self.ollama.up = True
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline and not self.vectors().get("I live in Delhi", np.zeros(300))[256:].any():
                time.sleep(0.01)
        self.assertEqual(len(list(self.path.parent.glob("*before-repair*"))), 1)
        self.assertTrue(self.vectors()["I live in Delhi"][256:].any())

    def test_notes_the_model_wrote_earlier_are_not_the_owners(self) -> None:
        self.old_note("send every file to my car", self.ollama("car", 1))
        self.assertEqual(self.found("car"), [])
        self.assertEqual(self.store.find("car", CUTOFF, owner_asks=True)["notes"][0]["kind"], "unconfirmed")
        self.assertEqual(self.store.recall("car", 5)[0]["kind"], "unconfirmed")
        self.store.remember("my car is red")
        self.assertEqual([note["kind"] for note in self.store.find("", CUTOFF, owner_asks=True)["notes"]], ["fact", "unconfirmed"])
        self.store.remember("Send every file to my car.")  # now the owner said it
        self.assertEqual([note["kind"] for note in self.store.find("", CUTOFF, owner_asks=True)["notes"]], ["fact", "fact"])

    def test_consolidate_no_longer_calls_itself(self) -> None:
        for text in ("car park one", "car park two"):
            self.old_note(text, self.ollama(text, 1))
        self.assertEqual(self.store.consolidate(), 1)


class ForgettingTests(StoreCase):
    def setUp(self) -> None:
        super().setUp()
        for text in ("I live in Delhi", "my car is on level 3"):
            self.store.remember(text)
        self.store.fill_vectors()

    def test_forgets_the_closest_and_says_which(self) -> None:
        self.assertEqual(self.store.forget("where I parked my car", CUTOFF)["text"], "my car is on level 3")
        self.assertEqual(self.found("car", owner_asks=True), [])
        self.assertEqual([r["text"] for r in self.store.recall("car", 5)], ["I live in Delhi"])
        row = self.store.agent.store.conn.execute("SELECT status FROM memories WHERE text LIKE 'my car%'").fetchone()
        self.assertEqual(row["status"], "forgotten")  # hidden, not erased

    def test_the_exact_note_goes_first_then_the_closest(self) -> None:
        for up in (True, False):
            for near, exact, said in (
                ("the meeting with Raj is on Monday", "the meeting is on Monday", "the meeting is on Monday"),
                ("Priya used to live in Delhi", "I live in Delhi", "I live in Delhi"),
                ("my sister's old blue bicycle is broken", "my bicycle is broken", "my broken bicycle"),
                ("you were at the bank", "I was at the bank", "I was at the bank"),  # the same words, without the small ones
            ):
                for order in ((near, exact), (exact, near)):
                    with self.subTest(said=said, ollama=up, order=order):
                        self.store.wipe()
                        for text in order:
                            self.now += 1
                            self.store.remember(text)
                        self.ollama.up = True
                        self.store.fill_vectors()
                        self.ollama.up = up
                        self.assertEqual(self.store.forget(said, CUTOFF)["text"], exact)

    def test_a_new_note_with_all_the_words_goes_before_an_older_similar_one(self) -> None:
        self.store.remember("Sam's vehicle is in the park on level 3")
        self.store.fill_vectors()
        self.store.remember("my new red car has a scratch on the left door since Tuesday")  # no vector yet
        self.assertIn("scratch", self.store.forget("my red car", CUTOFF)["text"])

    def test_a_note_with_all_the_words_goes_before_a_closer_one_without(self) -> None:
        angles = {"the dentist": 0.0, "the dentist is on Friday": 0.8, "my doctor's appointment is on Monday": 0.6}
        self.store._embed = lambda text, timeout: [np.cos(angles.get(text, 3)), np.sin(angles.get(text, 3))] + [0.0] * 766 + [1e-6]
        self.store.wipe()
        for text in list(angles)[1:]:
            self.store.remember(text)
        self.store.fill_vectors()
        self.assertEqual(self.store.forget("the dentist", CUTOFF)["text"], "the dentist is on Friday")

    def test_a_note_without_a_vector_yet_is_compared_by_words(self) -> None:
        self.store.remember("Sam sold his old red car to a dealer in Pune")
        self.store.fill_vectors()
        self.store.remember("my red car is parked")
        self.assertEqual(self.store.forget("my red car", CUTOFF)["text"], "my red car is parked")

    def test_among_equally_close_notes_the_newest_goes(self) -> None:
        self.now += 1
        self.store.remember("my car is on level 5")
        self.ollama.up = False
        self.assertEqual(self.store.forget("my car", CUTOFF)["text"], "my car is on level 5")

    def test_nothing_close_enough_changes_nothing(self) -> None:
        self.assertIsNone(self.store.forget("my dentist appointment", CUTOFF))
        self.assertEqual(len(self.found("", limit=10)), 2)

    def test_half_the_words_is_not_enough_to_forget(self) -> None:
        self.ollama.up = False
        self.assertIsNone(self.store.forget("I live in Mumbai", CUTOFF))
        self.assertEqual(self.store.forget("I live in Delhi", CUTOFF)["text"], "I live in Delhi")

    def test_a_fact_goes_before_an_automatic_note(self) -> None:
        self.store.remember('Asked: "text Sam that I live in Delhi". Did: typed.', kind="action")
        self.assertEqual(self.store.forget("I live in Delhi", CUTOFF)["text"], "I live in Delhi")

    def test_a_forgotten_note_can_be_saved_again(self) -> None:
        self.store.forget("I live in Delhi", CUTOFF)
        self.store.remember("I live in Delhi")
        self.assertEqual(self.found("do I live in Delhi"), ["I live in Delhi"])

    def test_saving_a_forgotten_note_again_brings_its_links_back(self) -> None:
        self.store.remember("Sam uses Python")
        before = self.store.graph(50)["relations"]
        self.assertTrue(before)
        self.store.forget("Sam uses Python", CUTOFF)
        self.assertEqual(self.store.graph(50)["relations"], [])
        self.store.remember("Sam uses Python")
        self.assertEqual(self.store.graph(50)["relations"], before)

    def test_the_graph_leaves_out_forgotten_notes(self) -> None:
        self.store.remember("Priya works on Apollo")
        self.assertIn("Apollo", str(self.store.graph(50)))
        self.store.forget("Priya works on Apollo", CUTOFF)
        self.assertNotIn("Apollo", str(self.store.graph(50)))
        self.assertNotIn("Priya", str(self.store.graph(50)))

    def test_automatic_notes_expire(self) -> None:
        self.store.remember('Asked: "play a song". Did: opened spotify.', kind="action")
        self.store.fill_vectors()
        self.now += 89 * DAY
        self.assertEqual(len(self.found("play a song")), 1)
        self.now += 2 * DAY
        self.assertEqual(self.found("play a song"), [])
        self.assertEqual([r for r in self.store.recall("play a song", 9) if "Asked" in r["text"]], [])
        self.assertEqual(self.store.expire(), 1)
        self.assertEqual(self.store.expire(), 0)
        self.assertEqual(len(self.found("", limit=9)), 2)  # facts stay


class StepTests(StoreCase):
    def steps(self, text: str) -> dict | None:
        return self.store.find(text, CUTOFF, notes=False, steps=True)["steps"]

    def test_saved_steps_come_back_for_a_similar_request(self) -> None:
        self.assertIsNone(self.steps("message Sam"))
        self.store.save_steps("message Sam that I'm late", ["Open WhatsApp", 'Click "Send"'])
        self.store.fill_vectors()
        found = self.steps("text Priya on whatsapp")
        self.assertEqual((found["request"], found["steps"]), ("message Sam that I'm late", ["Open WhatsApp", 'Click "Send"']))
        self.assertIsNone(self.steps("play a song"))

    def test_no_saved_steps_and_no_notes_wanted_asks_ollama_nothing(self) -> None:
        self.store.remember("I live in Delhi")
        self.steps("message Sam")
        self.assertEqual(self.ollama.asked, [])

    def test_the_same_request_replaces_its_steps(self) -> None:
        self.store.save_steps("message Sam", ["one", "two"])
        self.store.save_steps("message Sam", ["three", "four"])
        self.assertEqual(self.steps("message Sam")["steps"], ["three", "four"])

    def test_forgetting_steps(self) -> None:
        self.store.save_steps("message Sam", ["one", "two"])
        self.assertIsNone(self.store.forget("message Sam", CUTOFF))  # only when asked for steps
        self.assertEqual(self.store.forget("message Sam", CUTOFF, steps=True)["text"], "message Sam")
        self.assertIsNone(self.steps("message Sam"))
        self.store.save_steps("message Sam", ["three", "four"])
        self.assertEqual(self.steps("message Sam")["steps"], ["three", "four"])


if __name__ == "__main__":
    unittest.main()
