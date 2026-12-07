import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import engine.send_telegram_review as tg_review
import engine.weekly_analytics as analytics


def _write_sample_package(root: Path, video_bytes: bytes = b"fake-mp4-data", with_poster: bool = True) -> Path:
    pkg = root / "package"
    (pkg / "videos").mkdir(parents=True, exist_ok=True)
    (pkg / "posters").mkdir(parents=True, exist_ok=True)
    mp4 = pkg / "videos" / "CO-FIRST-PRESS-001.mp4"
    mp4.write_bytes(video_bytes)
    poster_path = ""
    if with_poster:
        poster = pkg / "posters" / "CO-FIRST-PRESS-001.jpg"
        poster.write_bytes(b"fake-jpg-data")
        poster_path = "posters/CO-FIRST-PRESS-001.jpg"
    manifest = {
        "schema_version": 1,
        "campaign_id": "first-press",
        "source_run_id": "12345",
        "failed_count": 0,
        "automatic_publishing": False,
        "clips": [
            {
                "candidate_id": "CO-FIRST-PRESS-001",
                "title": "Unit economics clip",
                "hook_idea": "Why margins matter early",
                "duration_seconds": 35.2,
                "score": 9.4,
                "boundary_review_notes": ["Opening aligned"],
                "video_path": "videos/CO-FIRST-PRESS-001.mp4",
                "poster_path": poster_path,
            }
        ],
    }
    (pkg / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return pkg


class TelegramReviewTests(unittest.TestCase):
    def test_skips_cleanly_when_env_unset(self):
        with tempfile.TemporaryDirectory() as td:
            pkg = _write_sample_package(Path(td))
            stdout = io.StringIO()
            with patch.dict(os.environ, {}, clear=True), redirect_stdout(stdout):
                rc = tg_review.main(["--package-dir", str(pkg)])
            self.assertEqual(rc, 0)
            self.assertIn("skipped", stdout.getvalue().lower())

    def test_send_video_when_under_48mb(self):
        with tempfile.TemporaryDirectory() as td:
            pkg = _write_sample_package(Path(td))
            calls = []

            def fake_tg(token, method, fields, **kwargs):
                calls.append((method, fields, kwargs.get("file_field")))
                return {"ok": True}

            env = {"TELEGRAM_BOT_TOKEN": "12345:SECRET_TOKEN", "TELEGRAM_CHAT_ID": "-100999"}
            stdout = io.StringIO()
            with patch.dict(os.environ, env, clear=True), patch.object(
                tg_review, "telegram_request", side_effect=fake_tg
            ), redirect_stdout(stdout):
                rc = tg_review.main(["--package-dir", str(pkg)])

            self.assertEqual(rc, 0)
            self.assertEqual([c[0] for c in calls], ["sendMessage", "sendVideo"])
            self.assertEqual(calls[1][2], "video")
            self.assertNotIn("SECRET_TOKEN", stdout.getvalue())
            self.assertNotIn("-100999", stdout.getvalue())

    def test_fallback_to_photo_then_message_when_oversized_or_failed(self):
        with tempfile.TemporaryDirectory() as td:
            pkg = _write_sample_package(Path(td), with_poster=True)
            calls = []

            def fake_tg(token, method, fields, **kwargs):
                calls.append(method)
                if method == "sendPhoto":
                    raise RuntimeError("photo rejected")
                return {"ok": True}

            env = {"TELEGRAM_BOT_TOKEN": "12345:SECRET_TOKEN", "TELEGRAM_CHAT_ID": "-100999"}
            stdout = io.StringIO()
            with patch.dict(os.environ, env, clear=True), patch.object(
                tg_review, "MAX_VIDEO_BYTES", 4
            ), patch.object(tg_review, "telegram_request", side_effect=fake_tg), redirect_stdout(
                stdout
            ):
                rc = tg_review.main(["--package-dir", str(pkg)])

            self.assertEqual(rc, 0)
            self.assertEqual(calls, ["sendMessage", "sendPhoto", "sendMessage"])

    def test_fallback_to_photo_succeeds_when_video_exceeds_limit(self):
        with tempfile.TemporaryDirectory() as td:
            pkg = _write_sample_package(Path(td), with_poster=True)
            calls = []

            def fake_tg(token, method, fields, **kwargs):
                calls.append(method)
                return {"ok": True}

            env = {"TELEGRAM_BOT_TOKEN": "12345:SECRET_TOKEN", "TELEGRAM_CHAT_ID": "-100999"}
            stdout = io.StringIO()
            with patch.dict(os.environ, env, clear=True), patch.object(
                tg_review, "MAX_VIDEO_BYTES", 4
            ), patch.object(tg_review, "telegram_request", side_effect=fake_tg), redirect_stdout(
                stdout
            ):
                rc = tg_review.main(["--package-dir", str(pkg)])

            self.assertEqual(rc, 0)
            self.assertEqual(calls, ["sendMessage", "sendPhoto"])

    def test_redact_secrets_masks_tokens_and_bot_urls(self):
        msg = "Error calling https://api.telegram.org/bot987654:ABC_xyz-123/sendVideo for chat -10077"
        redacted = tg_review.redact_secrets(msg, ["987654:ABC_xyz-123", "-10077"])
        self.assertNotIn("ABC_xyz-123", redacted)
        self.assertNotIn("-10077", redacted)
        self.assertIn("[REDACTED]", redacted)

    def test_safe_resolve_child_blocks_traversal(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self.assertIsNone(tg_review.safe_resolve_child(root, "../../etc/passwd"))
            self.assertIsNotNone(tg_review.safe_resolve_child(root, "videos/clip.mp4"))


class WeeklyAnalyticsTests(unittest.TestCase):
    def test_skips_cleanly_when_youtube_env_missing(self):
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "analytics"
            stdout = io.StringIO()
            with patch.dict(os.environ, {}, clear=True), redirect_stdout(stdout):
                rc = analytics.main(["--output-dir", str(out)])
            self.assertEqual(rc, 0)
            data = json.loads((out / "weekly-analytics.json").read_text(encoding="utf-8"))
            self.assertEqual(data["status"], "skipped_missing_youtube_credentials")
            self.assertFalse(data["automatic_publishing"])
            self.assertTrue((out / "weekly-report.md").is_file())

    def test_full_analytics_with_gemini_and_telegram_without_secret_leaks(self):
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "analytics"
            env = {
                "YOUTUBE_CLIENT_ID": "yt-client-secret-id",
                "YOUTUBE_CLIENT_SECRET": "yt-client-secret-val",
                "YOUTUBE_REFRESH_TOKEN": "yt-refresh-secret-val",
                "GEMINI_API_KEY": "gemini-secret-key-val",
                "TELEGRAM_BOT_TOKEN": "99999:TG_SECRET_VAL",
                "TELEGRAM_CHAT_ID": "-100555111",
            }
            tg_calls = []

            def fake_http_json(url, **kwargs):
                if "oauth2.googleapis.com/token" in url:
                    return {"access_token": "yt-access-token-secret"}
                if "/youtube/v3/channels" in url:
                    return {
                        "items": [
                            {
                                "id": "UC_TEST_CHANNEL",
                                "snippet": {"title": "ClipOrbit Test", "customUrl": "@cliporbit"},
                                "statistics": {"subscriberCount": "1200", "viewCount": "45000", "videoCount": "12"},
                                "contentDetails": {"relatedPlaylists": {"uploads": "UU_TEST"}},
                            }
                        ]
                    }
                if "/youtube/v3/playlistItems" in url:
                    return {"items": [{"contentDetails": {"videoId": "vid001"}}]}
                if "/youtube/v3/videos" in url:
                    return {
                        "items": [
                            {
                                "id": "vid001",
                                "snippet": {"title": "First Clip", "publishedAt": "2026-12-06T12:00:00Z"},
                                "statistics": {"viewCount": "1500", "likeCount": "80", "commentCount": "5"},
                                "contentDetails": {"duration": "PT35S"},
                                "status": {"privacyStatus": "unlisted"},
                            }
                        ]
                    }
                if "generativelanguage.googleapis.com" in url:
                    self.assertEqual(kwargs["headers"]["x-goog-api-key"], "gemini-secret-key-val")
                    self.assertNotIn("gemini-secret-key-val", url)
                    return {"candidates": [{"content": {"parts": [{"text": "- 1,500 views on First Clip."}]}}]}
                raise AssertionError(f"Unexpected URL: {url}")

            def fake_tg(token, method, fields, **kwargs):
                tg_calls.append((method, fields))
                return {"ok": True}

            stdout = io.StringIO()
            with patch.dict(os.environ, env, clear=True), patch.object(
                analytics, "http_json", side_effect=fake_http_json
            ), patch.object(analytics, "telegram_request", side_effect=fake_tg), redirect_stdout(
                stdout
            ):
                rc = analytics.main(["--output-dir", str(out)])

            self.assertEqual(rc, 0)
            json_text = (out / "weekly-analytics.json").read_text(encoding="utf-8")
            md_text = (out / "weekly-report.md").read_text(encoding="utf-8")
            data = json.loads(json_text)
            self.assertEqual(data["status"], "ok")
            self.assertFalse(data["automatic_publishing"])
            self.assertEqual(data["channel"]["channel_id"], "UC_TEST_CHANNEL")
            self.assertEqual(len(data["recent_uploads"]), 1)
            self.assertEqual(data["gemini_status"], "ok")
            self.assertEqual(data["telegram_status"], "sent")
            self.assertEqual(len(tg_calls), 1)
            self.assertEqual(tg_calls[0][0], "sendMessage")

            combined_output = stdout.getvalue() + json_text + md_text + tg_calls[0][1]["text"]
            for secret in list(env.values()) + ["yt-access-token-secret"]:
                self.assertNotIn(secret, combined_output)

    def test_oauth_failure_redacts_secrets_and_returns_error(self):
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "analytics"
            env = {
                "YOUTUBE_CLIENT_ID": "yt-client-id-val",
                "YOUTUBE_CLIENT_SECRET": "yt-client-secret-val",
                "YOUTUBE_REFRESH_TOKEN": "yt-refresh-secret-val",
            }

            def failing_http(url, **kwargs):
                raise RuntimeError("Bad secret yt-client-secret-val and yt-refresh-secret-val")

            stderr = io.StringIO()
            with patch.dict(os.environ, env, clear=True), patch.object(
                analytics, "http_json", side_effect=failing_http
            ), redirect_stderr(stderr):
                rc = analytics.main(["--output-dir", str(out)])

            self.assertEqual(rc, 1)
            json_text = (out / "weekly-analytics.json").read_text(encoding="utf-8")
            self.assertNotIn("yt-client-secret-val", json_text)
            self.assertNotIn("yt-refresh-secret-val", json_text)
            self.assertNotIn("yt-client-secret-val", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
