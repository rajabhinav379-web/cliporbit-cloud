import io
import json
import os
import sys
import tempfile
import types
import unittest
import urllib.parse
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import engine.publish as publisher
import engine.render_candidates as renderer


class InstagramReelsPublisherTests(unittest.TestCase):
    def _campaign(self) -> dict:
        return {
            "campaign": {"id": "first-press"},
            "caption": {
                "episode_cta_text": "Watch the full episode.",
                "advertising_disclosure_text": "#ad",
                "required_client_tags": ["@pressonventures"],
                "client_tags_required": True,
            },
            "requirements": {
                "minimum_tier1_audience_percent": 40,
                "minimum_engagement_percent": 0.2,
                "visible_likes_required": True,
                "demographics_required": True,
                "minimum_post_lifetime_days": 30,
            },
            "submission": {"method_confirmed": True},
            "output": {"minimum_duration_seconds": 30, "maximum_duration_seconds": 60},
            "publishing": {
                "enabled": True,
                "instagram_graph_api_version": "v22.0",
                "destinations": {
                    "youtube": {"enabled": True, "publisher_channel_id": "UC_TEST"},
                    "instagram": {"enabled": True},
                    "facebook": {"enabled": False},
                },
            },
        }

    def test_upload_instagram_public_url_three_step_flow(self):
        calls = []

        def fake_http(url, *, method="GET", headers=None, data=None, timeout=60, secrets=None):
            calls.append((method, url, headers or {}, data))
            if url.endswith("/17841400000000/media"):
                parsed = urllib.parse.parse_qs(data.decode("utf-8"))
                self.assertEqual(parsed["media_type"], ["REELS"])
                self.assertEqual(parsed["video_url"], ["https://cdn.example.com/clip.mp4"])
                self.assertEqual(parsed["share_to_feed"], ["true"])
                self.assertEqual(parsed["caption"], ["Great hook\n\n#Business #Reels"])
                self.assertNotIn("upload_type", parsed)
                return {"id": "container_123"}
            if "container_123?" in url and "fields=status_code%2Cstatus" in url:
                poll_count = sum(1 for c in calls if "fields=status_code" in c[1])
                return {
                    "status_code": "IN_PROGRESS" if poll_count == 1 else "FINISHED",
                    "status": "In progress" if poll_count == 1 else "Finished",
                }
            if url.endswith("/17841400000000/media_publish"):
                parsed = urllib.parse.parse_qs(data.decode("utf-8"))
                self.assertEqual(parsed["creation_id"], ["container_123"])
                return {"id": "media_999"}
            raise AssertionError(f"Unexpected Graph API call: {method} {url}")

        env = {
            "INSTAGRAM_BUSINESS_ACCOUNT_ID": "17841400000000",
            "INSTAGRAM_ACCESS_TOKEN": "IG_SECRET_TOKEN_XYZ",
        }
        sleeps = []
        with patch.dict(os.environ, env, clear=True), patch.object(
            publisher, "_http_json", side_effect=fake_http
        ):
            res = publisher.upload_instagram(
                Path("/tmp/unused.mp4"),
                "Title",
                "Great hook\n\n#Business #Reels",
                self._campaign(),
                video_url="https://cdn.example.com/clip.mp4",
                sleep_fn=lambda s: sleeps.append(s),
            )

        self.assertEqual(
            res,
            {
                "media_id": "media_999",
                "container_id": "container_123",
                "video_url": "https://cdn.example.com/clip.mp4",
                "status": "published",
            },
        )
        self.assertEqual(sleeps, [5.0])
        self.assertEqual(len(calls), 4)
        self.assertTrue(calls[0][1].startswith("https://graph.facebook.com/v22.0/"))

    def test_upload_instagram_local_file_normalizes_stages_on_github_release_and_cleans_up(self):
        gh_calls = []
        http_calls = []
        ffmpeg_cmds = []

        def fake_which(exe):
            return "/usr/bin/ffmpeg" if exe == "ffmpeg" else None

        def fake_run(cmd, **kwargs):
            ffmpeg_cmds.append(cmd)
            out_path = Path(cmd[-1])
            out_path.write_bytes(b"normalized-mp4-bytes")
            return types.SimpleNamespace(returncode=0)

        def fake_gh_api(url, token, method="GET", body=None):
            gh_calls.append((method, url, token, body))
            if url == "https://api.github.com/repos/owner/cliporbit-cloud/releases/tags/ig-staging-temp" and method == "GET":
                return None
            if url == "https://api.github.com/repos/owner/cliporbit-cloud/releases" and method == "POST":
                self.assertEqual(body["tag_name"], "ig-staging-temp")
                self.assertTrue(body["prerelease"])
                return {
                    "id": 987,
                    "upload_url": "https://uploads.github.com/repos/owner/cliporbit-cloud/releases/987/assets{?name,label}",
                    "assets": [],
                }
            if url == "https://api.github.com/repos/owner/cliporbit-cloud/releases/assets/555" and method == "DELETE":
                return {}
            raise AssertionError(f"Unexpected gh_api call: {method} {url}")

        def fake_http(url, *, method="GET", headers=None, data=None, timeout=60, secrets=None):
            http_calls.append((method, url, headers or {}, data))
            if url.startswith("https://uploads.github.com/repos/owner/cliporbit-cloud/releases/987/assets?name="):
                self.assertEqual(headers["Authorization"], "Bearer gh_secret_tok")
                self.assertEqual(headers["Content-Type"], "video/mp4")
                self.assertEqual(headers["Accept"], "application/vnd.github+json")
                self.assertEqual(data, b"normalized-mp4-bytes")
                return {
                    "id": 555,
                    "browser_download_url": "https://github.com/owner/cliporbit-cloud/releases/download/ig-staging-temp/clip-ig-reels.mp4",
                }
            if url == "https://graph.facebook.com/v22.0/17841400000000/media":
                parsed = urllib.parse.parse_qs(data.decode("utf-8"))
                self.assertEqual(parsed["media_type"], ["REELS"])
                self.assertEqual(
                    parsed["video_url"],
                    ["https://github.com/owner/cliporbit-cloud/releases/download/ig-staging-temp/clip-ig-reels.mp4"],
                )
                self.assertEqual(parsed["share_to_feed"], ["true"])
                self.assertEqual(parsed["access_token"], ["IG_SECRET_TOKEN_ABC"])
                return {"id": "cont_gh_1"}
            if url.startswith("https://graph.facebook.com/v22.0/cont_gh_1?") and "fields=status_code%2Cstatus" in url:
                return {"status_code": "FINISHED", "status": "Finished"}
            if url == "https://graph.facebook.com/v22.0/17841400000000/media_publish":
                parsed = urllib.parse.parse_qs(data.decode("utf-8"))
                self.assertEqual(parsed["creation_id"], ["cont_gh_1"])
                return {"id": "media_gh_777"}
            raise AssertionError(f"Unexpected HTTP URL: {url}")

        with tempfile.TemporaryDirectory() as td:
            mp4 = Path(td) / "clip.mp4"
            mp4.write_bytes(b"mp4-payload")
            env = {
                "GITHUB_REPOSITORY": "owner/cliporbit-cloud",
                "GITHUB_TOKEN": "gh_secret_tok",
                "INSTAGRAM_BUSINESS_ACCOUNT_ID": "17841400000000",
                "INSTAGRAM_ACCESS_TOKEN": "IG_SECRET_TOKEN_ABC",
            }
            stdout = io.StringIO()
            with patch.dict(os.environ, env, clear=True), patch.object(
                publisher.shutil, "which", side_effect=fake_which
            ), patch.object(publisher.subprocess, "run", side_effect=fake_run), patch.object(
                publisher, "gh_api", side_effect=fake_gh_api
            ), patch.object(
                publisher, "_http_json", side_effect=fake_http
            ), redirect_stdout(
                stdout
            ):
                res = publisher.upload_instagram(
                    mp4,
                    "Title",
                    "Caption #Reels",
                    self._campaign(),
                    sleep_fn=lambda _: None,
                )

        self.assertEqual(res["media_id"], "media_gh_777")
        self.assertEqual(res["container_id"], "cont_gh_1")
        self.assertEqual(
            res["video_url"],
            "https://github.com/owner/cliporbit-cloud/releases/download/ig-staging-temp/clip-ig-reels.mp4",
        )
        self.assertEqual([(m, u) for m, u, _, _ in gh_calls], [
            ("GET", "https://api.github.com/repos/owner/cliporbit-cloud/releases/tags/ig-staging-temp"),
            ("POST", "https://api.github.com/repos/owner/cliporbit-cloud/releases"),
            ("DELETE", "https://api.github.com/repos/owner/cliporbit-cloud/releases/assets/555"),
        ])
        self.assertEqual(len(http_calls), 4)
        self.assertEqual(len(ffmpeg_cmds), 1)
        joined = " ".join(ffmpeg_cmds[0])
        self.assertIn("-c:v libx264 -profile:v high -level 4.1 -pix_fmt yuv420p -r 30", joined)
        self.assertIn("-c:a aac -b:a 128k -ar 44100 -ac 2 -movflags +faststart", joined)

    def test_upload_instagram_cleans_up_release_asset_even_on_publish_failure(self):
        gh_calls = []

        def fake_gh_api(url, token, method="GET", body=None):
            gh_calls.append((method, url))
            if method == "GET":
                return {
                    "id": 987,
                    "upload_url": "https://uploads.github.com/repos/owner/cliporbit-cloud/releases/987/assets{?name,label}",
                    "assets": [{"id": 111, "name": "same-name.mp4"}],
                }
            if method == "DELETE":
                return {}
            raise AssertionError(f"Unexpected gh_api: {method} {url}")

        def fake_http(url, *, method="GET", headers=None, data=None, timeout=60, secrets=None):
            if url.startswith("https://uploads.github.com/"):
                return {
                    "id": 556,
                    "browser_download_url": "https://github.com/owner/cliporbit-cloud/releases/download/ig-staging-temp/same-name.mp4",
                }
            if url.endswith("/media"):
                return {"id": "cont_err_1"}
            if "fields=status_code" in url:
                return {"status_code": "ERROR", "status": "Invalid media"}
            raise AssertionError(f"Unexpected URL: {url}")

        with tempfile.TemporaryDirectory() as td:
            mp4 = Path(td) / "clip.mp4"
            mp4.write_bytes(b"mp4-payload")
            env = {
                "GITHUB_REPOSITORY": "owner/cliporbit-cloud",
                "GITHUB_TOKEN": "gh_secret_tok",
                "INSTAGRAM_BUSINESS_ACCOUNT_ID": "17841400000000",
                "INSTAGRAM_ACCESS_TOKEN": "IG_SECRET_TOKEN_ABC",
            }
            stdout = io.StringIO()
            with patch.dict(os.environ, env, clear=True), patch.object(
                publisher.shutil, "which", return_value=None
            ), patch.object(publisher, "gh_api", side_effect=fake_gh_api), patch.object(
                publisher, "_http_json", side_effect=fake_http
            ), redirect_stdout(stdout):
                with self.assertRaises(RuntimeError) as ctx:
                    publisher.upload_instagram(
                        mp4, "Title", "Caption", self._campaign(), sleep_fn=lambda _: None
                    )

        self.assertIn("ERROR", str(ctx.exception))
        self.assertIn(
            ("DELETE", "https://api.github.com/repos/owner/cliporbit-cloud/releases/assets/556"),
            gh_calls,
        )

    def test_upload_github_release_asset_deletes_stale_same_name_asset(self):
        gh_calls = []

        def fake_gh_api(url, token, method="GET", body=None):
            gh_calls.append((method, url))
            if method == "GET":
                return {
                    "id": 987,
                    "upload_url": "https://uploads.github.com/repos/owner/cliporbit-cloud/releases/987/assets{?name,label}",
                    "assets": [{"id": 222, "name": "CO-007.mp4"}],
                }
            if method == "DELETE":
                return {}
            raise AssertionError(f"Unexpected gh_api: {method} {url}")

        def fake_http(url, *, method="GET", headers=None, data=None, timeout=60, secrets=None):
            self.assertEqual(
                url,
                "https://uploads.github.com/repos/owner/cliporbit-cloud/releases/987/assets?name=CO-007.mp4",
            )
            return {"id": 333, "browser_download_url": "https://github.com/owner/cliporbit-cloud/releases/download/ig-staging-temp/CO-007.mp4"}

        with tempfile.TemporaryDirectory() as td:
            mp4 = Path(td) / "clip.mp4"
            mp4.write_bytes(b"mp4-payload")
            stdout = io.StringIO()
            with patch.object(publisher, "gh_api", side_effect=fake_gh_api), patch.object(
                publisher, "_http_json", side_effect=fake_http
            ), redirect_stdout(stdout):
                dl_url, asset_id = publisher.upload_github_release_asset(
                    mp4, repo="owner/cliporbit-cloud", github_token="gh_tok", asset_name="CO-007.mp4"
                )

        self.assertEqual(asset_id, 333)
        self.assertEqual(
            dl_url,
            "https://github.com/owner/cliporbit-cloud/releases/download/ig-staging-temp/CO-007.mp4",
        )
        self.assertEqual(
            gh_calls,
            [
                ("GET", "https://api.github.com/repos/owner/cliporbit-cloud/releases/tags/ig-staging-temp"),
                ("DELETE", "https://api.github.com/repos/owner/cliporbit-cloud/releases/assets/222"),
            ],
        )

    def test_upload_instagram_raises_on_error_or_expired_status(self):
        for bad_status in ("ERROR", "EXPIRED"):
            def fake_http(url, *, method="GET", headers=None, data=None, timeout=60, secrets=None):
                if url.endswith("/media"):
                    return {"id": "cont_bad"}
                if "fields=status_code" in url:
                    return {"status_code": bad_status, "status": "Video codec unsupported"}
                raise AssertionError("Should not publish failed container")

            env = {
                "INSTAGRAM_BUSINESS_ACCOUNT_ID": "17841400000000",
                "INSTAGRAM_ACCESS_TOKEN": "IG_SECRET_ERR",
            }
            with patch.dict(os.environ, env, clear=True), patch.object(
                publisher, "_http_json", side_effect=fake_http
            ):
                with self.assertRaises(RuntimeError) as ctx:
                    publisher.upload_instagram(
                        Path("/tmp/unused.mp4"),
                        "Title",
                        "Caption",
                        self._campaign(),
                        video_url="https://cdn.example.com/clip.mp4",
                        sleep_fn=lambda _: None,
                    )
            self.assertIn(bad_status, str(ctx.exception))
            self.assertIn("Video codec unsupported", str(ctx.exception))
            self.assertNotIn("IG_SECRET_ERR", str(ctx.exception))

    def test_upload_instagram_times_out_cleanly(self):
        def fake_http(url, *, method="GET", headers=None, data=None, timeout=60, secrets=None):
            if url.endswith("/media"):
                return {"id": "cont_slow"}
            if "fields=status_code" in url:
                return {"status_code": "IN_PROGRESS"}
            raise AssertionError("Should not publish timed-out container")

        env = {
            "INSTAGRAM_BUSINESS_ACCOUNT_ID": "17841400000000",
            "INSTAGRAM_ACCESS_TOKEN": "IG_SECRET_TIMEOUT",
        }
        ticks = iter([0.0, 301.0])
        with patch.dict(os.environ, env, clear=True), patch.object(
            publisher, "_http_json", side_effect=fake_http
        ), patch.object(publisher.time, "monotonic", side_effect=lambda: next(ticks)):
            with self.assertRaises(RuntimeError) as ctx:
                publisher.upload_instagram(
                    Path("/tmp/unused.mp4"),
                    "Title",
                    "Caption",
                    self._campaign(),
                    video_url="https://cdn.example.com/clip.mp4",
                    max_wait_seconds=300.0,
                    sleep_fn=lambda _: None,
                )
        self.assertIn("timed out", str(ctx.exception))

    def test_publish_main_live_instagram_and_youtube_updates_report_and_telegram(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pkg = root / "pkg"
            (pkg / "videos").mkdir(parents=True)
            mp4 = pkg / "videos" / "CO-FIRST-PRESS-001.mp4"
            mp4.write_bytes(b"video-bytes")
            manifest = {
                "campaign_id": "first-press",
                "source_run_id": "9001",
                "clips": [
                    {
                        "candidate_id": "CO-FIRST-PRESS-001",
                        "title": "Margin lesson",
                        "hook_idea": "How to price for margins",
                        "transcript_excerpt": "Unit economics matter from day one.",
                        "primary_topic": "Business model and economics",
                        "topic_tags": ["Business model and economics"],
                        "video_path": "videos/CO-FIRST-PRESS-001.mp4",
                    }
                ],
            }
            (pkg / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

            campaign_path = root / "campaign.yaml"
            campaign_path.write_text("placeholder", encoding="utf-8")
            eligibility_path = root / "eligibility.json"
            eligibility_path.write_text(
                json.dumps(
                    {
                        "verified": True,
                        "creator_country_eligible": True,
                        "payout_method_verified": True,
                        "kyc_requirements_reviewed": True,
                        "source_and_reuse_terms_reviewed": True,
                        "tier1_audience_percent": 60,
                        "engagement_percent": 1.2,
                        "visible_likes": True,
                        "demographics_verified": True,
                        "minimum_post_lifetime_days": 30,
                    }
                ),
                encoding="utf-8",
            )
            approvals_path = root / "approvals.json"
            approvals_path.write_text(
                json.dumps(
                    {
                        "decisions": {
                            "CO-FIRST-PRESS-001": {
                                "decision": "approved",
                                "source_run_id": "9001",
                                "reviewer": "owner",
                                "reviewed_at": "2026-12-09T10:00:00Z",
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            report_path = root / "publish-report.json"

            fake_yaml = types.SimpleNamespace(safe_load=lambda _: self._campaign())
            tg_messages = []

            def fake_tg(token, method, fields, **kwargs):
                tg_messages.append(fields["text"])
                return {"ok": True}

            env = {
                "GITHUB_TOKEN": "gh-secret",
                "GITHUB_REPOSITORY": "owner/cliporbit-cloud",
                "GITHUB_ACTOR": "owner",
                "YOUTUBE_CLIENT_ID": "yt-id",
                "YOUTUBE_CLIENT_SECRET": "yt-secret",
                "YOUTUBE_REFRESH_TOKEN": "yt-refresh",
                "INSTAGRAM_BUSINESS_ACCOUNT_ID": "17841400000000",
                "INSTAGRAM_ACCESS_TOKEN": "ig-secret-token",
                "TELEGRAM_BOT_TOKEN": "tg-secret-token",
                "TELEGRAM_CHAT_ID": "-100999",
            }
            stdout = io.StringIO()
            with patch.dict(os.environ, env, clear=True), patch.dict(
                sys.modules, {"yaml": fake_yaml}
            ), patch.object(
                publisher,
                "ffprobe",
                return_value={"duration": 35.0, "width": 1080, "height": 1920, "audio": True},
            ), patch.object(
                publisher,
                "load_ledger",
                return_value=({"schema_version": 1, "campaign_id": "first-press", "uploads": {}}, "sha1", "url"),
            ), patch.object(
                publisher, "save_ledger", return_value="sha2"
            ), patch.object(
                publisher,
                "upload_youtube",
                return_value={"video_id": "yt_vid_1", "status": "uploaded"},
            ), patch.object(
                publisher,
                "upload_instagram",
                return_value={"media_id": "ig_media_1", "container_id": "ig_cont_1", "status": "published"},
            ), patch.object(
                publisher, "telegram_request", side_effect=fake_tg
            ), patch.object(
                sys,
                "argv",
                [
                    "publish.py",
                    "--campaign",
                    str(campaign_path),
                    "--eligibility",
                    str(eligibility_path),
                    "--approvals",
                    str(approvals_path),
                    "--package",
                    str(pkg),
                    "--candidate-ids",
                    "CO-FIRST-PRESS-001",
                    "--source-run-id",
                    "9001",
                    "--platforms",
                    "youtube,instagram",
                    "--publish-live",
                    "--notify-telegram",
                    "--report",
                    str(report_path),
                ],
            ), redirect_stdout(
                stdout
            ):
                rc = publisher.main()

            self.assertEqual(rc, 0)
            report = json.loads(report_path.read_text(encoding="utf-8"))
            self.assertEqual(report["status"], "UPLOADS_SUBMITTED")
            self.assertEqual(len(report["uploads"]), 2)
            self.assertEqual(report["uploads"][1]["media_id"], "ig_media_1")
            self.assertEqual(report["telegram_notification"], "sent")
            self.assertIn("ig_media_1", tg_messages[0])
            self.assertIn("yt_vid_1", tg_messages[0])
            self.assertNotIn("ig-secret-token", tg_messages[0])


class HookOverlayRenderTests(unittest.TestCase):
    def test_escape_drawtext_escapes_quotes_colons_and_apostrophes(self):
        raw = "It's \"100%\": true, [now]; C:\\path"
        escaped = renderer.escape_drawtext(raw)
        self.assertIn("\\\\'", escaped)
        self.assertIn('\\"', escaped)
        self.assertIn("\\\\:", escaped)
        self.assertIn("%%", escaped)
        self.assertIn("\\,", escaped)
        self.assertIn("\\;", escaped)
        self.assertIn("\\[", escaped)
        self.assertIn("\\]", escaped)

    def test_hook_overlay_filters_stay_below_instagram_top_margin(self):
        filters = renderer.hook_overlay_filters(
            "Why 90% of founders miss unit economics: \"fix this\" today",
            width=1080,
            height=1920,
            duration_seconds=3.0,
        )
        self.assertGreaterEqual(len(filters), 1)
        self.assertLessEqual(len(filters), 2)
        for flt in filters:
            self.assertIn("drawtext=", flt)
            self.assertIn("x=(w-text_w)/2", flt)
            self.assertIn("enable='between(t,0,3)'", flt)
            y_val = int(flt.split(":y=")[1].split(":")[0])
            self.assertGreater(y_val, int(1920 * 0.15))
        self.assertTrue(any("\\\\:" in flt for flt in filters))

    def test_render_includes_hook_overlay_when_hook_idea_present(self):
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
                    {
                        "candidate_id": "CO-FIRST-PRESS-001",
                        "rank": 1,
                        "start_seconds": 0.0,
                        "end_seconds": 32.0,
                        "hook_idea": "Don't miss: \"unit economics\" matter",
                    },
                    words,
                    out_dir,
                    40.0,
                    1080,
                    1920,
                    30,
                )

            filter_graph = " ".join(recorded_cmds[0])
            self.assertIn("drawtext=", filter_graph)
            self.assertIn("between(t,0,3)", filter_graph)
            self.assertIn("-c:v libx264", filter_graph)
            self.assertIn("-pix_fmt yuv420p", filter_graph)
            self.assertIn("-c:a aac", filter_graph)
            self.assertIn("-movflags +faststart", filter_graph)
            self.assertTrue(result["hook_overlay"])


class HttpAndTelegramResilienceTests(unittest.TestCase):
    def test_http_json_preserves_exact_rupload_headers_and_logs_full_error(self):
        captured = {}

        class FakeResponse:
            def __init__(self, status: int, body: bytes, resp_headers: list[tuple[str, str]]):
                self.status = status
                self._body = body
                self._headers = resp_headers

            def read(self):
                return self._body

            def getheaders(self):
                return self._headers

        class FakeConn:
            def __init__(self, host, timeout=60, context=None):
                captured["host"] = host

            def request(self, method, path, body=None, headers=None):
                captured["method"] = method
                captured["path"] = path
                captured["body"] = body
                captured["headers"] = dict(headers or {})

            def getresponse(self):
                return FakeResponse(
                    400,
                    json.dumps(
                        {
                            "debug_info": {
                                "retriable": False,
                                "type": "ProcessingFailedError",
                                "message": "Request processing failed with token IG_SEC_VAL",
                            }
                        }
                    ).encode("utf-8"),
                    [
                        ("x-fb-debug", "fb-debug-trace-123"),
                        ("www-authenticate", 'OAuth "Facebook Platform" "invalid_request"'),
                    ],
                )

            def close(self):
                captured["closed"] = True

        stderr = io.StringIO()
        with patch.dict(sys.modules, {"requests": None}), patch.object(
            publisher.http.client, "HTTPSConnection", FakeConn
        ), patch("sys.stderr", stderr):
            with self.assertRaises(RuntimeError) as ctx:
                publisher._http_json(
                    "https://rupload.facebook.com/ig-api-upload/v27.0/cont_999",
                    method="POST",
                    headers={
                        "Authorization": "OAuth IG_SEC_VAL",
                        "offset": "0",
                        "file_size": "1234",
                        "Content-Type": "application/octet-stream",
                    },
                    data=b"raw-mp4-bytes",
                    secrets=["IG_SEC_VAL"],
                )

        self.assertEqual(captured["host"], "rupload.facebook.com")
        self.assertEqual(captured["path"], "/ig-api-upload/v27.0/cont_999")
        self.assertEqual(captured["body"], b"raw-mp4-bytes")
        self.assertIn("offset", captured["headers"])
        self.assertIn("file_size", captured["headers"])
        self.assertEqual(captured["headers"]["Content-Type"], "application/octet-stream")
        self.assertIn("HTTP 400", str(ctx.exception))
        self.assertIn("ProcessingFailedError", str(ctx.exception))
        self.assertIn("fb-debug-trace-123", stderr.getvalue())
        self.assertIn("www-authenticate=", stderr.getvalue())
        self.assertIn("file_size=13", stderr.getvalue())
        self.assertNotIn("IG_SEC_VAL", str(ctx.exception))
        self.assertNotIn("IG_SEC_VAL", stderr.getvalue())

    def test_notify_publish_report_telegram_retries_on_connection_reset(self):
        report = {
            "mode": "LIVE",
            "campaign_id": "first-press",
            "source_run_id": "42",
            "status": "UPLOADS_SUBMITTED",
            "blocked": False,
            "candidate_ids": ["CO-FIRST-PRESS-003"],
            "platforms": ["instagram"],
            "issues": [],
            "uploads": [{"candidate_id": "CO-FIRST-PRESS-003", "platform": "instagram", "media_id": "ig_123"}],
        }
        attempts = []
        sleeps = []

        def flaky_tg(token, method, fields, **kwargs):
            attempts.append(method)
            if len(attempts) == 1:
                raise ConnectionResetError("Connection reset by peer")
            return {"ok": True}

        env = {"TELEGRAM_BOT_TOKEN": "123:TG_SECRET", "TELEGRAM_CHAT_ID": "-1009"}
        stderr = io.StringIO()
        with patch.dict(os.environ, env, clear=True), patch.object(
            publisher, "telegram_request", side_effect=flaky_tg
        ), patch("sys.stderr", stderr):
            status = publisher.notify_publish_report_telegram(
                report, max_attempts=2, backoff_seconds=1.5, sleep_fn=lambda s: sleeps.append(s)
            )

        self.assertEqual(status, "sent")
        self.assertEqual(len(attempts), 2)
        self.assertEqual(sleeps, [1.5])
        self.assertIn("retrying", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
