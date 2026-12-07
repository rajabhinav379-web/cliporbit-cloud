import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import engine.detect_moments as detector
import engine.publish as publisher
import engine.render_candidates as renderer
import engine.send_telegram_review as tg_review


def _sample_segments(count: int = 8, seg_duration: float = 8.0) -> list[dict]:
    segments = []
    for idx in range(count):
        start = idx * seg_duration
        end = start + seg_duration
        text = (
            f"Segment {idx} discusses unit economics, pricing, customer acquisition, "
            "automation workflows, and what we learned building operational software."
        )
        segments.append(
            {
                "source_index": idx,
                "start": start,
                "end": end,
                "text": text,
                "words": [
                    {"text": w, "start": start + i * 0.4, "end": start + i * 0.4 + 0.35, "probability": 0.92}
                    for i, w in enumerate(text.split())
                ],
            }
        )
    return segments


class GeminiMomentDetectorTests(unittest.TestCase):
    def test_falls_back_to_heuristics_when_no_api_key(self):
        segments = _sample_segments()
        with patch.dict(os.environ, {}, clear=True):
            candidates, source, reason = detector.detect_candidates_with_fallback(
                segments, 30.0, 60.0, 5, "first-press"
            )
        self.assertEqual(source, "heuristic")
        self.assertIsNone(reason)
        self.assertTrue(candidates)
        self.assertTrue(candidates[0]["candidate_id"].startswith("CO-FIRST-PRESS-"))
        self.assertEqual(candidates[0]["detection_source"], "heuristic")

    def test_gemini_valid_response_validates_against_transcript(self):
        segments = _sample_segments()
        fake_response = json.dumps(
            {
                "candidates": [
                    {
                        "start_seconds": 1.0,
                        "end_seconds": 39.0,
                        "score": 91.5,
                        "primary_topic": "Business model and economics",
                        "hook_idea": "How unit economics shape pricing",
                        "strong_business_evidence": ["unit economics", "pricing"],
                        "editorial_reasons": ["Concrete business example"],
                    },
                    {
                        # Out of bounds/invalid should be safely ignored
                        "start_seconds": 500.0,
                        "end_seconds": 540.0,
                        "score": 99.0,
                    },
                ]
            }
        )
        with patch.object(detector, "call_gemini_api", return_value=fake_response):
            candidates, source, reason = detector.detect_candidates_with_fallback(
                segments, 30.0, 60.0, 5, "first-press", api_key="fake-gemini-key"
            )
        self.assertEqual(source, "gemini")
        self.assertIsNone(reason)
        self.assertEqual(len(candidates), 1)
        c = candidates[0]
        self.assertEqual(c["candidate_id"], "CO-FIRST-PRESS-001")
        self.assertEqual(c["rank"], 1)
        self.assertEqual(c["detection_source"], "gemini")
        self.assertEqual(c["score"], 91.5)
        self.assertGreaterEqual(c["duration_seconds"], 30.0)
        self.assertLessEqual(c["duration_seconds"], 60.0)
        self.assertIn("Segment 0", c["transcript_excerpt"])

    def test_gemini_failure_falls_back_and_redacts_secret(self):
        segments = _sample_segments()
        secret = "SUPER_SECRET_GEMINI_KEY_123"
        stderr = io.StringIO()
        with patch.object(
            detector, "call_gemini_api", side_effect=RuntimeError(f"Auth failed for {secret}")
        ), redirect_stderr(stderr):
            candidates, source, reason = detector.detect_candidates_with_fallback(
                segments, 30.0, 60.0, 5, "first-press", api_key=secret
            )
        self.assertEqual(source, "heuristic")
        self.assertIsNotNone(reason)
        self.assertNotIn(secret, reason)
        self.assertNotIn(secret, stderr.getvalue())
        self.assertTrue(candidates)


class RenderUpgradeTests(unittest.TestCase):
    def test_active_ass_captions_highlight_words_and_escape_braces(self):
        words = [
            {"text": "Hello", "start": 0.0, "end": 0.4},
            {"text": "{world}", "start": 0.5, "end": 0.9},
            {"text": "today.", "start": 1.0, "end": 1.5},
        ]
        cues = renderer.make_cues(words, 0.0, 2.0)
        self.assertEqual(len(cues), 1)
        self.assertEqual(len(cues[0]["words"]), 3)
        with tempfile.TemporaryDirectory() as td:
            ass_path = Path(td) / "test.ass"
            renderer.write_ass(cues, ass_path, width=1080, height=1920, font_size=38, bottom_margin=780)
            content = ass_path.read_text(encoding="utf-8")
        self.assertIn("PlayResX: 1080", content)
        self.assertIn("PlayResY: 1920", content)
        self.assertIn("Default,DejaVu Sans,38", content)
        self.assertIn(",2,70,70,780,1", content)
        self.assertIn(r"{\c&H0000E5FF&\b1}Hello{\c&H00FFFFFF&\b0}", content)
        self.assertIn(r"{\c&H0000E5FF&\b1}\{world\}{\c&H00FFFFFF&\b0}", content)
        dialogue_lines = [ln for ln in content.splitlines() if ln.startswith("Dialogue:")]
        self.assertEqual(len(dialogue_lines), 3)

    def test_write_ass_backward_compatible_without_words_key(self):
        cues = [{"start": 0.0, "end": 1.2, "text": "Plain caption"}]
        with tempfile.TemporaryDirectory() as td:
            ass_path = Path(td) / "plain.ass"
            renderer.write_ass(cues, ass_path)
            content = ass_path.read_text(encoding="utf-8")
        self.assertIn("Dialogue: 0,0:00:00.00,0:00:01.20,Default,,0,0,0,,Plain caption", content)

    def test_render_builds_9_16_30fps_normalized_audio_command(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            source = root / "source.mp4"
            source.write_bytes(b"source")
            out_dir = root / "pkg"
            words = [
                {"text": f"word{i}." if i % 10 == 9 else f"word{i}", "start": 0.3 + i * 0.3, "end": 0.5 + i * 0.3}
                for i in range(110)
            ]
            recorded_cmds = []

            def fake_probe(path):
                if path == source:
                    return {"format": {"duration": "40.0"}, "streams": [{"codec_type": "video"}, {"codec_type": "audio"}]}
                return {
                    "format": {"duration": "32.0"},
                    "streams": [
                        {"codec_type": "video", "width": 1080, "height": 1920},
                        {"codec_type": "audio"},
                    ],
                }

            def fake_cmd(args):
                recorded_cmds.append(args)
                target = Path(args[-1])
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(b"x" * 60000)
                return ""

            with patch.object(renderer, "probe", side_effect=fake_probe), patch.object(
                renderer, "cmd", side_effect=fake_cmd
            ):
                result = renderer.render(
                    source,
                    {"candidate_id": "CO-FIRST-PRESS-001", "rank": 1, "start_seconds": 0.0, "end_seconds": 32.0},
                    words,
                    out_dir,
                    40.0,
                    1080,
                    1920,
                    30,
                )

            self.assertEqual(len(recorded_cmds), 2)
            ffmpeg_render = recorded_cmds[0]
            self.assertIn("fps=30", " ".join(ffmpeg_render))
            self.assertIn("loudnorm=I=-16:TP=-1.5:LRA=11", " ".join(ffmpeg_render))
            self.assertIn("highpass=f=80", " ".join(ffmpeg_render))
            self.assertEqual(result["fps"], 30)
            self.assertTrue(result["active_captions"])
            self.assertTrue(result["audio_normalized"])
            self.assertTrue((out_dir / result["poster_path"]).is_file())


class PublishTelegramIntegrationTests(unittest.TestCase):
    def test_send_telegram_review_filters_candidate_ids(self):
        with tempfile.TemporaryDirectory() as td:
            pkg = Path(td) / "pkg"
            (pkg / "videos").mkdir(parents=True)
            for cid in ("CO-FP-001", "CO-FP-002"):
                (pkg / "videos" / f"{cid}.mp4").write_bytes(b"video")
            manifest = {
                "campaign_id": "first-press",
                "source_run_id": "42",
                "failed_count": 0,
                "clips": [
                    {"candidate_id": "CO-FP-001", "video_path": "videos/CO-FP-001.mp4"},
                    {"candidate_id": "CO-FP-002", "video_path": "videos/CO-FP-002.mp4"},
                ],
            }
            (pkg / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

            calls = []

            def fake_tg(token, method, fields, **kwargs):
                calls.append((method, fields.get("caption", fields.get("text", ""))))
                return {"ok": True}

            env = {"TELEGRAM_BOT_TOKEN": "111:SECRET", "TELEGRAM_CHAT_ID": "-1001"}
            stdout = io.StringIO()
            with patch.dict(os.environ, env, clear=True), patch.object(
                tg_review, "telegram_request", side_effect=fake_tg
            ), patch("sys.stdout", stdout):
                res = publisher.deliver_review_to_telegram(pkg, "first-press", "42", ["CO-FP-002"])

            self.assertEqual(res["status"], "sent")
            self.assertEqual(res["sent"], 1)
            self.assertEqual(len(calls), 2)
            self.assertIn("CO-FP-002", calls[1][1])
            self.assertNotIn("CO-FP-001", calls[1][1])

    def test_notify_publish_report_skips_when_unset_and_redacts_when_set(self):
        report = {
            "mode": "DRY_RUN",
            "campaign_id": "first-press",
            "source_run_id": "42",
            "status": "DRY_RUN_BLOCKED",
            "blocked": True,
            "candidate_ids": ["CO-FP-001"],
            "platforms": ["youtube"],
            "issues": ["Secret leak test: TOKEN_VAL"],
            "uploads": [],
        }
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(publisher.notify_publish_report_telegram(report), "skipped")

        sent_texts = []

        def fake_tg(token, method, fields, **kwargs):
            sent_texts.append(fields["text"])
            return {"ok": True}

        env = {
            "TELEGRAM_BOT_TOKEN": "TOKEN_VAL",
            "TELEGRAM_CHAT_ID": "-1009",
        }
        with patch.dict(os.environ, env, clear=True), patch.object(
            publisher, "telegram_request", side_effect=fake_tg
        ):
            status = publisher.notify_publish_report_telegram(report)
        self.assertEqual(status, "sent")
        self.assertNotIn("TOKEN_VAL", sent_texts[0])


if __name__ == "__main__":
    unittest.main()
