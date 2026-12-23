from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from voice_pc_agent.memory_check import PAIRS, best_cutoff, report  # noqa: E402


class CutoffTests(unittest.TestCase):
    def test_lets_almost_nothing_unrelated_through(self) -> None:
        unrelated = [0.30] * 95 + [0.55] * 4 + [0.70]
        cutoff = best_cutoff([0.5, 0.65, 0.8, 0.9], unrelated)
        self.assertGreater(cutoff, 0.55)
        self.assertLessEqual(cutoff, 0.65)

    def test_the_report_names_the_setting_and_the_misses(self) -> None:
        def embed(text: str, timeout: float) -> list[float]:
            for index, (question, note) in enumerate(PAIRS):
                if text in (question, note) and index != 0:
                    return [1.0 if n == index else 0.0 for n in range(300)]
            return [0.0] * 298 + ([1.0, 0.0] if text == PAIRS[0][0] else [0.0, 1.0])

        text = report(embed)
        self.assertRegex(text, r"MEMORY_MIN_SIMILARITY=0\.\d\d")
        self.assertIn(f"{len(PAIRS) - 1} of {len(PAIRS)}", text)
        self.assertIn(PAIRS[0][0], text)

    def test_there_are_about_twenty_different_pairs(self) -> None:
        self.assertGreaterEqual(len({note for _, note in PAIRS}), 20)


if __name__ == "__main__":
    unittest.main()
