import io
import os
import sys
import tempfile
import unittest
import zipfile
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import engine.detect_moments as detector
import engine.dropbox_fallback as dropbox_fallback
import engine.publish as publisher
import engine.render_candidates as renderer
import engine.weekly_analytics as analytics

SANTA_CRUZ_BLOCKED = [
    "Epstein",
    "Palm Beach Pete",
    "David Bar",
    "Schlat",
    "Fish Fight",
    "Goatis",
]

SANTA_CRUZ_HOOKS = [
    "Santa Cruz’s take on...",
    "Santa Cruz explains...",
    "Santa Cruz shares...",
    "Santa Cruz shows you how to...",
    "Santa Cruz reveals...",
    "Santa Cruz exposes...",
]


def _santa_cruz_campaign() -> dict:
    return {
        "campaign": {"id": "santa-cruz", "name": "Santa Cruz Medicinals"},
        "content": {
            "english_only": True,
            "blocked_keywords": SANTA_CRUZ_BLOCKED,
            "hook_templates": SANTA_CRUZ_HOOKS,
        },
        "caption": {
            "style": "short_punchy",
            "required_client_tags": [],
            "required_hashtags": ["#santacruzmedicinals", "#vitaclips"],
            "strip_urls": True,
            "blocked_domains": ["santacruzpaleo.com"],
            "blocked_promo_codes": ["VC10"],
            "links_and_codes_in_bio_only": True,
            "episode_cta_text": "Link and code in bio.",
            "advertising_disclosure_text": "#ad",
        },
        "output": {
            "width": 1080,
            "height": 1920,
            "fps": 30,
            "min_duration_seconds": 15,
            "minimum_duration_seconds": 15,
            "maximum_duration_seconds": 60,
        },
    }


def _make_segments(start: float, count: int, seg_len: float, text: str) -> list[dict]:
    segs = []
    for i in range(count):
        s = start + i * seg_len
        e = s + seg_len
        segs.append(
            {
                "source_index": i,
                "start": s,
                "end": e,
                "text": text,
                "words": [
                    {"text": w, "start": s + j * 0.25, "end": s + j * 0.25 + 0.2, "probability": 0.95}
                    for j, w in enumerate(text.split())
                ],
            }
        )
    return segs


class SantaCruzConfigFileTests(unittest.TestCase):
    def test_santa_cruz_yaml_contains_all_brief_requirements(self):
        yaml_path = ROOT / "campaigns" / "santa-cruz.yaml"
        self.assertTrue(yaml_path.is_file())
        text = yaml_path.read_text(encoding="utf-8")

        for url in (
            "https://youtu.be/GayOgc2OYbw",
            "https://youtu.be/xYm4xqy3IFE",
            "https://youtu.be/8tP2WXyK9u8",
            "https://youtu.be/x_OwomRHyBY",
            "https://www.youtube.com/@santacruzmedicinalss",
        ):
            self.assertIn(url, text)

        self.assertIn("min_duration_seconds: 15", text)
        self.assertIn("english_only: true", text)
        self.assertIn("split_screen_allowed: false", text)
        self.assertIn("third_party_watermarks_allowed: false", text)
        self.assertIn("automatic_publishing: false", text)

        for kw in SANTA_CRUZ_BLOCKED:
            self.assertIn(kw, text)
        for hook in SANTA_CRUZ_HOOKS:
            self.assertIn(hook, text)

        self.assertIn("#santacruzmedicinals", text)
        self.assertIn("#vitaclips", text)
        self.assertIn("santacruzpaleo.com", text)
        self.assertIn("VC10", text)

    def test_workflows_default_to_boxabl_clipping_with_ist_crons(self):
        pipe_text = (ROOT / ".github" / "workflows" / "cliporbit-pipeline.yml").read_text(encoding="utf-8")
        self.assertIn("default: boxabl-clipping", pipe_text)
        self.assertIn("|| 'boxabl-clipping'", pipe_text)
        self.assertNotIn("schedule:", pipe_text)
        self.assertNotIn("cron:", pipe_text)

        pub_text = (ROOT / ".github" / "workflows" / "cliporbit-publish.yml").read_text(encoding="utf-8")
        self.assertIn("default: boxabl-clipping", pub_text)
        self.assertIn("|| 'boxabl-clipping'", pub_text)
        self.assertIn('cron: "20 14 * * *"', pub_text)
        self.assertNotIn('cron: "0 14 * * *"', pub_text)
        self.assertNotIn('cron: "0 15 * * *"', pub_text)
        self.assertNotIn('cron: "30 16 * * *"', pub_text)

        dl_text = (ROOT / ".github" / "workflows" / "first-press-download.yml").read_text(encoding="utf-8")
        self.assertIn("default: boxabl-clipping", dl_text)
        self.assertIn("|| 'boxabl-clipping'", dl_text)
        self.assertIn('cron: "30 13 * * *"', dl_text)
        self.assertNotIn('cron: "30 14 * * *"', dl_text)
        self.assertNotIn('cron: "0 16 * * *"', dl_text)
        self.assertNotIn("FIRST_PRESS_DROPBOX_URL", dl_text)
        self.assertNotIn("TONY_RX_DROPBOX_URL", dl_text)
        self.assertIn("BOXABL_DROPBOX_URL", dl_text)
        self.assertIn("SANTA_CRUZ_DROPBOX_URL", dl_text)
        self.assertIn("DROPBOX_FOLDER_URL", dl_text)
        self.assertIn("engine/dropbox_fallback.py", dl_text)

        ci_text = (ROOT / ".github" / "workflows" / "cliporbit-ci.yml").read_text(encoding="utf-8")
        self.assertIn("CAMPAIGN_ID: boxabl-clipping", ci_text)
        self.assertNotIn("first-press", ci_text)
        self.assertNotIn("tony-rx", ci_text)

        for legacy_rel in (
            "campaigns/first-press.yaml",
            "campaigns/first-press-eligibility.json",
            "campaigns/first-press-candidates.json",
            "approvals/first-press.json",
            "publishing/first-press.json",
            "campaigns/tony-rx.yaml",
            "campaigns/tony-rx-eligibility.json",
            "approvals/tony-rx.json",
            "publishing/tony-rx.json",
        ):
            self.assertFalse((ROOT / legacy_rel).exists(), f"Legacy file should be removed: {legacy_rel}")


class SantaCruzEnforcementTests(unittest.TestCase):
    def test_15_second_floor_in_detector_and_renderer(self):
        clean_text = (
            "Here is how we build clean daily hydration product workflows "
            "with real unit economics and customer satisfaction."
        )
        # 2 segments * 8s = 16s (>= 15s floor)
        segs_16s = _make_segments(0.0, 2, 8.0, clean_text)
        cands = detector.detect_candidates(
            segs_16s,
            15.0,
            60.0,
            5,
            "santa-cruz",
            blocked_keywords=SANTA_CRUZ_BLOCKED,
            hook_templates=SANTA_CRUZ_HOOKS,
        )
        self.assertEqual(len(cands), 1)
        self.assertGreaterEqual(cands[0]["duration_seconds"], 15.0)
        self.assertTrue(cands[0]["candidate_id"].startswith("CO-SANTA-CRUZ-"))
        self.assertTrue(cands[0]["hook_idea"].startswith("Santa Cruz"))

        # 2 segments * 6s = 12s (< 15s floor) must be excluded
        segs_12s = _make_segments(0.0, 2, 6.0, clean_text)
        cands_short = detector.detect_candidates(
            segs_12s,
            15.0,
            60.0,
            5,
            "santa-cruz",
            blocked_keywords=SANTA_CRUZ_BLOCKED,
            hook_templates=SANTA_CRUZ_HOOKS,
        )
        self.assertEqual(cands_short, [])

        # Renderer enforces 15s minimum duration cleanly
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "source.mp4"
            src.write_bytes(b"video")
            with patch.object(
                renderer,
                "probe",
                return_value={"format": {"duration": "20.0"}, "streams": [{"codec_type": "audio"}]},
            ):
                with self.assertRaises(ValueError):
                    renderer.render(
                        src,
                        {"candidate_id": "CO-SANTA-CRUZ-001", "start_seconds": 0.0, "end_seconds": 12.0},
                        segs_12s[0]["words"],
                        Path(td) / "out",
                        20.0,
                        1080,
                        1920,
                        30,
                        minimum=15.0,
                        maximum=60.0,
                    )

    def test_banned_keyword_filtering_across_detector_and_publisher(self):
        base_text = (
            "We explain customer experience, unit economics, automation workflows, "
            "and what we learned about daily product quality."
        )
        for kw in SANTA_CRUZ_BLOCKED:
            dirty_segs = _make_segments(0.0, 2, 8.0, f"{base_text} Mentioning {kw.lower()} here.")
            cands = detector.detect_candidates(
                dirty_segs,
                15.0,
                60.0,
                5,
                "santa-cruz",
                blocked_keywords=SANTA_CRUZ_BLOCKED,
                hook_templates=SANTA_CRUZ_HOOKS,
            )
            self.assertEqual(cands, [], f"Blocked keyword {kw!r} should be filtered by heuristic detector")

            gemini_cands = detector.validate_gemini_candidates(
                [{"start_seconds": 0.0, "end_seconds": 16.0, "score": 95}],
                dirty_segs,
                15.0,
                60.0,
                5,
                "santa-cruz",
                blocked_keywords=SANTA_CRUZ_BLOCKED,
                hook_templates=SANTA_CRUZ_HOOKS,
            )
            self.assertEqual(gemini_cands, [], f"Blocked keyword {kw!r} should be filtered by Gemini validator")

            self.assertIsNotNone(
                publisher._find_blocked_keyword(f"Clip about {kw}", _santa_cruz_campaign())
            )

    def test_caption_sanitizer_strips_urls_and_promo_codes_and_enforces_hashtags(self):
        campaign = _santa_cruz_campaign()
        clip = {
            "candidate_id": "CO-SANTA-CRUZ-001",
            "hook_idea": "Santa Cruz explains hydration https://santacruzpaleo.com/electrolytes",
            "transcript_excerpt": (
                "Check out http://example.com or santacruzpaleo.com and use promo code VC10 "
                "for 10% off electrolytes today!"
            ),
            "primary_topic": "Electrolytes",
            "topic_tags": ["Electrolytes"],
        }

        title, yt_desc = publisher.metadata(clip, campaign)
        ig_desc = publisher.instagram_caption(clip, campaign)

        for text in (title, yt_desc, ig_desc):
            self.assertNotIn("http://", text.lower())
            self.assertNotIn("https://", text.lower())
            self.assertNotIn("santacruzpaleo.com", text.lower())
            self.assertNotIn("example.com", text.lower())
            self.assertNotIn("vc10", text.lower())

        for desc in (yt_desc, ig_desc):
            self.assertIn("#santacruzmedicinals", desc)
            self.assertIn("#vitaclips", desc)


class DropboxFallbackTests(unittest.TestCase):
    def test_normalize_dropbox_dl_url_forces_dl_1(self):
        self.assertEqual(
            dropbox_fallback.normalize_dropbox_dl_url(
                "https://www.dropbox.com/scl/fo/abc123/xyz?rlkey=secret123&dl=0"
            ),
            "https://www.dropbox.com/scl/fo/abc123/xyz?rlkey=secret123&dl=1",
        )
        self.assertEqual(
            dropbox_fallback.normalize_dropbox_dl_url("https://www.dropbox.com/s/abc/clip.mp4"),
            "https://www.dropbox.com/s/abc/clip.mp4?dl=1",
        )
        with self.assertRaises(ValueError):
            dropbox_fallback.normalize_dropbox_dl_url("http://www.dropbox.com/s/abc/clip.mp4")

    def test_run_fallback_extracts_zip_and_merges_video_and_audio(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            zip_bytes_path = root / "archive.zip"
            with zipfile.ZipFile(zip_bytes_path, "w") as zf:
                zf.writestr("folder/santa-cruz-source-video.mp4", b"video-stream")
                zf.writestr("folder/santa-cruz-source-audio.m4a", b"audio-stream")
            zip_payload = zip_bytes_path.read_bytes()

            output_mp4 = root / "source-episode.mp4"
            merged_calls = []

            def fake_download(url, dest, secrets, max_bytes=dropbox_fallback.MAX_DOWNLOAD_BYTES):
                self.assertTrue(url.endswith("dl=1"))
                dest.write_bytes(zip_payload)
                return len(zip_payload)

            def fake_merge(video_path, audio_path, out_path):
                merged_calls.append((video_path.read_bytes(), audio_path.read_bytes(), out_path))
                out_path.write_bytes(b"merged-mp4-bytes")

            env = {"SANTA_CRUZ_DROPBOX_URL": "https://www.dropbox.com/scl/fo/abc/def?rlkey=TOK&dl=0"}
            stdout = io.StringIO()
            with patch.dict(os.environ, env, clear=True), patch.object(
                dropbox_fallback, "download_file", side_effect=fake_download
            ), patch.object(
                dropbox_fallback, "merge_video_audio", side_effect=fake_merge
            ), redirect_stdout(stdout):
                mode = dropbox_fallback.run_fallback(output_mp4)

            self.assertEqual(mode, "zip_merged_video_audio")
            self.assertEqual(output_mp4.read_bytes(), b"merged-mp4-bytes")
            self.assertEqual(len(merged_calls), 1)
            self.assertEqual(merged_calls[0][0], b"video-stream")
            self.assertEqual(merged_calls[0][1], b"audio-stream")
            self.assertNotIn("TOK", stdout.getvalue())

    def test_run_fallback_handles_direct_mp4_and_redacts_secrets_on_error(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            output_mp4 = root / "source-episode.mp4"

            def fake_download_mp4(url, dest, secrets, max_bytes=dropbox_fallback.MAX_DOWNLOAD_BYTES):
                dest.write_bytes(b"\x00\x00\x00\x18ftypmp42direct-mp4")
                return 26

            env = {"DROPBOX_FOLDER_URL": "https://www.dropbox.com/s/secretkey/source.mp4?dl=0"}
            stdout = io.StringIO()
            with patch.dict(os.environ, env, clear=True), patch.object(
                dropbox_fallback, "download_file", side_effect=fake_download_mp4
            ), redirect_stdout(stdout):
                mode = dropbox_fallback.run_fallback(output_mp4)

            self.assertEqual(mode, "direct_mp4")
            self.assertTrue(output_mp4.is_file())
            self.assertNotIn("secretkey", stdout.getvalue())

            def fake_download_html(url, dest, secrets, max_bytes=dropbox_fallback.MAX_DOWNLOAD_BYTES):
                dest.write_bytes(b"<!doctype html><html>error</html>")
                return 31

            with patch.dict(os.environ, env, clear=True), patch.object(
                dropbox_fallback, "download_file", side_effect=fake_download_html
            ):
                with self.assertRaises(RuntimeError) as ctx:
                    dropbox_fallback.run_fallback(root / "bad.mp4")
            self.assertNotIn("secretkey", str(ctx.exception))


class MomentDetectionFallbackAndModelTests(unittest.TestCase):
    def test_default_gemini_model_is_3_5_flash_lite(self):
        self.assertEqual(detector.DEFAULT_GEMINI_MODEL, "gemini-3.5-flash-lite")
        self.assertEqual(analytics.DEFAULT_GEMINI_MODEL, "gemini-3.5-flash-lite")

    def test_health_and_general_transcripts_succeed_on_fallback(self):
        health_segs = _make_segments(
            0.0,
            2,
            8.5,
            "Most people ignore electrolytes and magnesium during morning hydration "
            "even though proper minerals support energy and recovery.",
        )
        cands, source, _ = detector.detect_candidates_with_fallback(
            health_segs,
            15.0,
            60.0,
            5,
            "santa-cruz",
            api_key="",
            blocked_keywords=SANTA_CRUZ_BLOCKED,
            hook_templates=SANTA_CRUZ_HOOKS,
        )
        self.assertEqual(source, "heuristic")
        self.assertEqual(len(cands), 1)
        self.assertEqual(cands[0]["primary_topic"], "Health, nutrition, and wellness")

        # Purely conversational transcript without domain keywords still yields fallback candidate
        general_segs = _make_segments(
            0.0,
            2,
            9.0,
            "Every single morning when you wake up early and step outside into the sun "
            "you notice how quickly your energy changes across the day.",
        )
        gen_cands = detector.detect_candidates(
            general_segs,
            15.0,
            60.0,
            5,
            "santa-cruz",
            blocked_keywords=SANTA_CRUZ_BLOCKED,
            hook_templates=SANTA_CRUZ_HOOKS,
        )
        self.assertEqual(len(gen_cands), 1)
        self.assertGreaterEqual(gen_cands[0]["duration_seconds"], 15.0)
        self.assertTrue(gen_cands[0]["hook_idea"].startswith("Santa Cruz"))

    def test_window_from_bounds_expands_short_snap_to_meet_min_duration(self):
        segs = _make_segments(0.0, 4, 7.0, "Clean hydration and daily mineral routine details.")
        # Requesting 0.5..14.5 overlaps segments 0..2 (0..21s), or 0.5..13.5 overlaps 0..1 (14s < 15s) -> expands to include seg 2 (21s)
        win = detector._window_from_bounds(segs, 0.5, 13.5, 15.0, 60.0)
        self.assertEqual(len(win), 3)
        self.assertGreaterEqual(win[-1]["end"] - win[0]["start"], 15.0)


if __name__ == "__main__":
    unittest.main()
