"""Provider-free tests for the isolated V2 Gemini 3.8 primary audio adapter."""
from __future__ import annotations

import tempfile
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

from app.providers import gemini_primary_audio as primary


def win(index: int, start: float, end: float, uri: str = "gs://private-bucket/window.wav") -> dict:
    return {"index": index, "start_seconds": start, "end_seconds": end,
            "gcs_uri": uri, "mime_type": "audio/wav"}


class GoldenPrimaryAudioTests(unittest.TestCase):
    def test_planner_covers_long_audio_without_gap(self) -> None:
        windows = primary.plan_windows(3700, max_seconds=1500, overlap_seconds=10)
        self.assertEqual(len(windows), 3)
        self.assertEqual(windows[0]["start_seconds"], 0)
        self.assertEqual(windows[-1]["end_seconds"], 3700)
        for previous, current in zip(windows, windows[1:]):
            self.assertEqual(previous["end_seconds"] - current["start_seconds"], 10)

    def test_missing_tail_or_gap_fails_closed(self) -> None:
        with self.assertRaises(primary.PrimaryTranscriptError):
            primary.validate_staged_windows([win(0, 0, 10), win(1, 11, 20)], 20)
        with self.assertRaises(primary.PrimaryTranscriptError):
            primary.validate_staged_windows([win(0, 0, 19)], 20)

    def test_rejects_unstaged_or_untrusted_audio_uri(self) -> None:
        with self.assertRaises(primary.PrimaryTranscriptError):
            primary.validate_staged_windows([win(0, 0, 10, "https://example.com/audio.wav")], 10)

    def test_no_approval_no_model_call(self) -> None:
        client = SimpleNamespace(models=SimpleNamespace(generate_content=Mock()))
        with tempfile.TemporaryDirectory() as root:
            with self.assertRaises(primary.PrimaryTranscriptError):
                primary.run_window(client=client, staged_window=win(0, 0, 10),
                                   source_sha256="a"*64, job_dir=Path(root),
                                   approval_token="", part_factory=lambda u, m: (u, m))
        client.models.generate_content.assert_not_called()

    def test_self_asserted_approval_token_never_authorizes_paid_call(self) -> None:
        client = SimpleNamespace(models=SimpleNamespace(generate_content=Mock()))
        with tempfile.TemporaryDirectory() as root:
            with self.assertRaises(primary.PrimaryTranscriptError):
                primary.run_window(
                    client=client, staged_window=win(0, 0, 10),
                    source_sha256="a"*64, job_dir=Path(root),
                    approval_token="any-string-is-not-an-approval",
                    part_factory=lambda u, m: (u, m),
                )
        client.models.generate_content.assert_not_called()

    def test_response_persisted_and_reused_without_rebilling(self) -> None:
        client = SimpleNamespace(models=SimpleNamespace(generate_content=Mock(
            return_value=SimpleNamespace(
                text="復次文殊師利，男身具七寶。",
                candidates=[SimpleNamespace(finish_reason="STOP")],
                usage_metadata={"prompt_token_count": 10, "candidates_token_count": 20},
            )
        )))
        with tempfile.TemporaryDirectory() as root:
            opts = dict(client=client, staged_window=win(0, 0, 60),
                        source_sha256="a"*64, job_dir=Path(root), approval_token="authorized-job-test",
                        approval_validator=lambda t, h, model, w: t == "authorized-job-test",
                        part_factory=lambda u, m: {"uri": u, "mime": m})
            first = primary.run_window(**opts)
            second = primary.run_window(**opts)
            self.assertEqual(first, second)
            self.assertEqual(first["identity"]["model"], "gemini-4-hydrogen")
            self.assertEqual(first["status"], "COMPLETE")
            client.models.generate_content.assert_called_once()
            self.assertEqual(len(list(Path(root).rglob("*.json"))), 1)
            result = primary.assemble_windows([win(0, 0, 60)], [first], 60)
            self.assertEqual(result["structural_coverage"], "PASS")
            self.assertEqual(result["acoustic_coverage"], "UNVERIFIED")
            self.assertFalse(result["golden_approved"])

    def test_legacy_complete_stamp_cannot_reuse_max_tokens_response(self) -> None:
        import json
        client = SimpleNamespace(models=SimpleNamespace(generate_content=Mock(
            return_value=SimpleNamespace(text="離線測試逐字稿",
                candidates=[SimpleNamespace(finish_reason="STOP")],
                usage_metadata={"prompt_token_count": 10, "candidates_token_count": 20})
        )))
        with tempfile.TemporaryDirectory() as root:
            opts = dict(client=client, staged_window=win(0, 0, 10),
                        source_sha256="f"*64, job_dir=Path(root),
                        approval_token="authorized-offline-test",
                        approval_validator=lambda t, h, model, w: t == "authorized-offline-test",
                        part_factory=lambda u, m: (u, m))
            primary.run_window(**opts)
            path = next((Path(root)/"gemini-primary").glob("*.json"))
            bad = json.loads(path.read_text())
            bad["finish_reason"] = "MAX_TOKENS"
            # Reproduce the production contradiction without touching raw evidence.
            self.assertEqual(bad["status"], "COMPLETE")
            path.write_text(json.dumps(bad))
            with self.assertRaises(primary.PrimaryTranscriptError):
                primary.run_window(**opts)
            client.models.generate_content.assert_called_once()
            self.assertEqual(json.loads(path.read_text()), bad)

    def test_truncated_response_is_audited_and_never_auto_resubmitted(self) -> None:
        client = SimpleNamespace(models=SimpleNamespace(generate_content=Mock(
            return_value=SimpleNamespace(
                text="只有一半", candidates=[SimpleNamespace(finish_reason="MAX_TOKENS")],
                usage_metadata=None,
            )
        )))
        with tempfile.TemporaryDirectory() as root:
            opts = dict(client=client, staged_window=win(0, 0, 10),
                        source_sha256="f"*64, job_dir=Path(root), approval_token="authorized-job-test",
                        approval_validator=lambda t, h, model, w: t == "authorized-job-test",
                        part_factory=lambda u, m: (u, m))
            with self.assertRaises(primary.PrimaryTranscriptError):
                primary.run_window(**opts)
            with self.assertRaises(primary.PrimaryTranscriptError):
                primary.run_window(**opts)
            client.models.generate_content.assert_called_once()
            self.assertEqual(len(list(Path(root).rglob("*.json"))), 1)

    def test_new_paid_request_binds_low_thinking_and_output_cap(self) -> None:
        import inspect
        self.assertIn("max_output_tokens", inspect.signature(primary.run_window).parameters)
        client = SimpleNamespace(models=SimpleNamespace(generate_content=Mock(
            return_value=SimpleNamespace(text="離線測試",
                candidates=[SimpleNamespace(finish_reason="STOP")],
                usage_metadata={"prompt_token_count": 10, "candidates_token_count": 20})
        )))
        with tempfile.TemporaryDirectory() as root:
            record = primary.run_window(client=client, staged_window=win(0, 0, 60),
                source_sha256="c"*64, job_dir=Path(root),
                approval_token="offline-approved",
                approval_validator=lambda t, h, model, w: t == "offline-approved",
                part_factory=lambda u, m: (u, m),
                max_output_tokens=8192, thinking_level="LOW")
        config = client.models.generate_content.call_args.kwargs["config"]
        self.assertEqual(config, {"max_output_tokens": 8192,
                                 "thinking_config": {"thinking_level": "LOW"}})
        self.assertNotIn("temperature", config)
        self.assertNotIn("top_p", config)
        self.assertNotIn("top_k", config)
        self.assertEqual(record["identity"]["generation_config"], config)

    def test_assembly_rejects_truncated_window_despite_complete_stamp(self) -> None:
        window = win(0, 0, 60)
        record = {"status": "COMPLETE", "text": "只有前半段",
                  "finish_reason": "MAX_TOKENS", "human_review_required": False,
                  "identity": {"window": dict(window)}}
        with self.assertRaises(primary.PrimaryTranscriptError):
            primary.assemble_windows([window], [record], 60)

    def test_overlap_requires_review_not_silent_text_deletion(self) -> None:
        windows = [win(0, 0, 60), win(1, 50, 90, "gs://private-bucket/window2.wav")]
        records = [
            {"status": "COMPLETE", "finish_reason": "STOP", "text": "重複的佛經與內容", "identity": {"window": {k: w[k] for k in ("index","start_seconds","end_seconds","gcs_uri","mime_type")}}}
            for w in windows
        ]
        result = primary.assemble_windows(windows, records, 90)
        self.assertEqual(len(result["review_items"]), 1)
        self.assertEqual(result["text"].count("重複的佛經與內容"), 2)
        self.assertFalse(result["ready_for_chirp_comparison"])

    def test_reviewed_multi_seam_keeps_every_window_contribution(self) -> None:
        windows = [win(0, 0, 60), win(1, 50, 110, "gs://private-bucket/w1.wav"),
                   win(2, 100, 160, "gs://private-bucket/w2.wav")]
        texts = ["甲乙甲", "甲丙乙", "乙丁戊"]
        records = [{"status": "COMPLETE", "finish_reason": "STOP", "text": text,
                    "identity": {"window": {k: w[k] for k in (
                        "index", "start_seconds", "end_seconds", "gcs_uri", "mime_type")}}}
                   for w, text in zip(windows, texts)]
        decisions = [
            {"between_windows": [0, 1], "left_keep_chars": 3, "right_drop_chars": 1,
             "reviewed_audio_start_ms": 50000, "reviewed_audio_end_ms": 60000,
             "audio_review_confirmed": True, "notes": "Audio checked, repeated 甲."},
            {"between_windows": [1, 2], "left_keep_chars": 3, "right_drop_chars": 1,
             "reviewed_audio_start_ms": 100000, "reviewed_audio_end_ms": 110000,
             "audio_review_confirmed": True, "notes": "Audio checked, repeated 乙."},
        ]
        review = primary.assemble_reviewed_overlaps(windows, records, 160,
                                                    seam_decisions=decisions)
        self.assertEqual(review["text"], "甲乙甲\n\n丙乙\n\n丁戊")
        self.assertTrue(review["ready_for_chirp_comparison"])
        self.assertEqual(review["acoustic_coverage"], "SEAMS_REVIEWED_WHOLE_FILE_UNVERIFIED")
        with self.assertRaises(primary.PrimaryTranscriptError):
            primary.assemble_reviewed_overlaps(windows, records, 160,
                                               seam_decisions=decisions[:1])
        with self.assertRaises(primary.PrimaryTranscriptError):
            primary.assemble_reviewed_overlaps(windows, records, 160,
                seam_decisions=[{**decisions[0], "left_keep_chars": 0}, decisions[1]])


    def test_auto_stitch_overlaps_merges_clean_seam(self) -> None:
        windows = [win(0, 0, 60), win(1, 50, 110, "gs://private-bucket/w1.wav")]
        records = [
            {"status": "COMPLETE", "finish_reason": "STOP",
             "text": "前面講了很多，多數的朋友沒有辦法直接",
             "identity": {"window": {k: windows[0][k] for k in ("index", "start_seconds", "end_seconds", "gcs_uri", "mime_type")}}},
            {"status": "COMPLETE", "finish_reason": "STOP",
             "text": "多數的朋友沒有辦法直接這麼快就轉念。",
             "identity": {"window": {k: windows[1][k] for k in ("index", "start_seconds", "end_seconds", "gcs_uri", "mime_type")}}},
        ]
        result = primary.auto_stitch_overlaps(windows, records, 110)
        self.assertTrue(result["ready_for_chirp_comparison"])
        self.assertEqual(result["review_items"], [])
        self.assertEqual(result["text"], "前面講了很多，多數的朋友沒有辦法直接\n\n這麼快就轉念。")

    def test_auto_stitch_overlaps_falls_back_when_unmatched(self) -> None:
        windows = [win(0, 0, 60), win(1, 50, 110, "gs://private-bucket/w1.wav")]
        records = [
            {"status": "COMPLETE", "finish_reason": "STOP", "text": "完全不同的甲段",
             "identity": {"window": {k: windows[0][k] for k in ("index", "start_seconds", "end_seconds", "gcs_uri", "mime_type")}}},
            {"status": "COMPLETE", "finish_reason": "STOP", "text": "完全不同的乙段",
             "identity": {"window": {k: windows[1][k] for k in ("index", "start_seconds", "end_seconds", "gcs_uri", "mime_type")}}},
        ]
        result = primary.auto_stitch_overlaps(windows, records, 110)
        self.assertFalse(result["ready_for_chirp_comparison"])
        self.assertEqual(len(result["review_items"]), 1)


if __name__ == "__main__":
    unittest.main()
