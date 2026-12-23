"""Measures how close a note must be to a question to count, with the real
Ollama model on this PC, and prints the setting for .env.

Run in pc-agent: .venv\\Scripts\\python -m voice_pc_agent.memory_check"""
from __future__ import annotations

import math
from collections.abc import Callable

import numpy as np

_UNRELATED_ALLOWED = 0.02

PAIRS: tuple[tuple[str, str], ...] = (
    ("what's the weather at home", "I live in Delhi"),
    ("where did I park", "my car is on level 3 of the mall car park"),
    ("book me a flight to Mumbai", "I like aisle seats"),
    ("what should I cook for Priya", "Priya is vegetarian"),
    ("when is the library book due", "my library book is due on Friday"),
    ("message my sister", "my sister's name is Anjali"),
    ("play something I like", "I love old Kishore Kumar songs"),
    ("order a birthday present for Sam", "Sam's birthday is 5 May"),
    ("find a restaurant for tonight", "I'm allergic to peanuts"),
    ("open the project I'm working on", "my main project is in the Apollo folder on drive D"),
    ("set an alarm for work", "I start work at half past nine"),
    ("why is the internet slow", "the upstairs router needs a restart every few weeks"),
    ("call the plumber", "the plumber's name is Rakesh and he comes on Tuesdays"),
    ("what size should I order", "I wear a medium shirt and size nine shoes"),
    ("print this document", "the printer is out of black ink"),
    ("how do I get into the flat", "the spare key is with the neighbour in flat 4"),
    ("which gym class is next", "I go to yoga on Monday and Thursday evenings"),
    ("translate this for my grandmother", "my grandmother only reads Hindi"),
    ("renew my passport", "my passport runs out in March 2028"),
    ("feed the dog", "the dog gets two cups of food, morning and night"),
    ("write an email to my manager", "my manager is Deepa and she prefers short emails"),
)


def best_cutoff(related: list[float], unrelated: list[float]) -> float:
    """The lowest cut-off that keeps almost all unrelated notes out."""
    allowed = int(len(unrelated) * _UNRELATED_ALLOWED)
    highest_kept_out = sorted(unrelated, reverse=True)[allowed]
    return min(0.99, max(0.01, math.floor(highest_kept_out * 100 + 1) / 100))


def report(embed: Callable[[str, float], list[float]]) -> str:
    def unit(text: str) -> np.ndarray:
        vector = np.asarray(embed(text, 60.0), dtype=np.float32)
        return vector / np.linalg.norm(vector)

    questions = np.stack([unit(question) for question, _ in PAIRS])
    notes = np.stack([unit(note) for _, note in PAIRS])
    similarity = questions @ notes.T
    related = [float(value) for value in np.diag(similarity)]
    unrelated = [float(value) for value in similarity[~np.eye(len(PAIRS), dtype=bool)]]
    cutoff = best_cutoff(related, unrelated)
    missed = [f"    {question} / {note} ({value:.2f})" for (question, note), value in zip(PAIRS, related) if value < cutoff]
    lines = [
        f"Right note found: {len(PAIRS) - len(missed)} of {len(PAIRS)}",
        f"Unrelated notes let through: {sum(value >= cutoff for value in unrelated)} of {len(unrelated)}",
        *(["Missed:", *missed] if missed else []),
        "", "Put this in .env:", f"MEMORY_MIN_SIMILARITY={cutoff:.2f}",
    ]
    return "\n".join(lines)


def main() -> None:
    from dotenv import load_dotenv

    from .cogmem_server import ollama_embed

    load_dotenv()
    try:
        print(report(ollama_embed))
    except Exception as error:
        raise SystemExit(f"Could not measure it. Is Ollama running, with nomic-embed-text pulled? ({error})")


if __name__ == "__main__":
    main()
