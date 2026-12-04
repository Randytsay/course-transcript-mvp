import unittest
from app.providers.golden_v2_ref_align import (
    build_chirp_aligned_srt,
    extract_matching_slice,
    is_polished_transcript,
    patch_large_gaps,
)


class RefAlignTests(unittest.TestCase):
    def test_polished_detection_by_punctuation_density(self):
        self.assertTrue(is_polished_transcript("你好，這是一段測試文字。我們今天講產品，大家聽清楚了嗎？"))
        self.assertFalse(is_polished_transcript("你好這是一段沒有標點符號的粗糙語音辨識草稿文字長度足夠但完全沒標點"))

    def test_extract_slice_and_patch_large_gap(self):
        part1 = "第一段課程開始，我們先講基礎觀念，大家請看投影片。" * 3
        part2 = "第二段重點來了，我們要講過敏體質調整與營養素搭配。"
        combined = part1 + "\n" + part2
        gem = "第二段重點來了，我們要講過敏體質調整與營養素搭配。" + "這段是原本逐字稿漏掉的完整補充說明，總共有超過四十個中文字在裡面。"
        sliced = extract_matching_slice(combined, gem)
        self.assertIn("第二段重點來了", sliced)
        self.assertNotIn("第一段課程開始", sliced)
        patched, gaps = patch_large_gaps(sliced, gem, min_gap_chars=30)
        self.assertEqual(len(gaps), 1)
        self.assertIn("原本逐字稿漏掉的完整補充說明", patched)

    def test_build_chirp_aligned_srt(self):
        words = [
            {"word": "大家", "start_ms": 0, "end_ms": 400},
            {"word": "好。", "start_ms": 400, "end_ms": 800},
        ]
        srt, count = build_chirp_aligned_srt("大家好。", words, 1000)
        self.assertEqual(count, 1)
        self.assertIn("00:00:00,000 --> 00:00:00,800", srt)


if __name__ == "__main__":
    unittest.main()
