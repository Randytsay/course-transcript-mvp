"""Tests for lightweight LLM second-pass triage."""
from __future__ import annotations

import json
import unittest

from app.providers.golden_v2_llm_second_pass import run_llm_second_pass


class GoldenV2LLMSecondPassTests(unittest.TestCase):
    def test_separates_auto_resolved_and_needs_human(self) -> None:
        comparison = {
            "candidates": [
                {
                    "kind": "TEXT_DISAGREEMENT",
                    "chirp_normalized_excerpt": "呃",
                    "gemini_normalized_excerpt": "額",
                    "gemini_char_range": [0, 1],
                },
                {
                    "kind": "TEXT_DISAGREEMENT",
                    "chirp_normalized_excerpt": "止咳劑",
                    "gemini_normalized_excerpt": "紫錐菊",
                    "gemini_char_range": [5, 8],
                    "source_time_start": 1000,
                    "source_time_end": 2000,
                },
                {
                    "kind": "TEXT_DISAGREEMENT",
                    "chirp_normalized_excerpt": "韓盈",
                    "gemini_normalized_excerpt": "涵穎",
                    "gemini_char_range": [12, 14],
                    "source_time_start": 3000,
                    "source_time_end": 3500,
                },
            ]
        }

        def fake_llm(prompt: str) -> str:
            self.assertIn("止咳劑", prompt)
            self.assertNotIn('"chirp": "呃"', prompt)
            return json.dumps([
                {"index": 1, "verdict": "AUTO_GEMINI", "reason": "domain product term 紫錐菊"},
                {"index": 2, "verdict": "NEEDS_HUMAN", "reason": "guest name needs confirmation"},
            ])

        report = run_llm_second_pass(
            comparison=comparison,
            gemini_text="前面講到紫錐菊還有涵穎的分享",
            source_title="20250805 楊筑雅-牛初乳粉產品介紹",
            llm_caller=fake_llm,
        )
        self.assertEqual(report["filtered_trivial_count"], 1)
        self.assertEqual(report["evaluated_count"], 2)
        self.assertEqual(report["auto_resolved_count"], 1)
        self.assertEqual(report["needs_human_count"], 1)
        self.assertEqual(report["needs_human"][0]["candidate_index"], 2)


if __name__ == "__main__":
    unittest.main()
