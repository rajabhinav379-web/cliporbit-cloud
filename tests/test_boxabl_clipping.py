import io
import json
import os
import sys
import tempfile
import types
import unittest
import zipfile
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import engine.detect_moments as detector
import engine.dropbox_fallback as dropbox_fallback
import engine.publish as publisher
import engine.send_telegram_review as tg_review
import engine.sync_telegram_approvals as tg_sync
import engine.validate_campaign as validator


BOXABL_APPROVED_URLS = [
    "https://youtu.be/JbS_VhA0rRo?si=mcv8qG-AreMoaE2K",
    "https://youtu.be/8JMrfSFQdpo?si=0n_dm811sqljNSd1",
    "https://youtu.be/eS-fnedN2yI?si=tqePyWkrVdp89_fc",
    "https://youtu.be/uu5aORByttg?si=cP3o5NdR3vADAvYG",
    "https://youtu.be/0Cdqs2Q1Vis?si=gQaS5BDgScKJGDzv",
    "https://youtu.be/5Lo54Lx7MCU?si=v4MZZrD-1mg_hN-U",
    "https://youtu.be/KrahQlLAz44?si=urXWlv8wzQWWfajM",
    "https://youtu.be/3plLxp_7Jlo?si=KN7C9bbv7UqgQzAU",
    "https://youtu.be/IBV7eIH3Bdw?si=ckj0kxXGsdAePfIi",
    "https://youtu.be/b9erzF6LHKI?si=8r4LeXcUIxdVF8ou",
    "https://youtu.be/9ThVUNGj3To?si=cHsKwhmRlAiFHutM",
    "https://youtu.be/rUArr8SWyf8?si=bKM8XtJGUACiFi11",
    "https://youtu.be/Cz9cwL_fqTI?si=xV7KbTfE2yrSE4QI",
]

BOXABL_HASHTAGS = [
    "#boxabl",
    "#casita",
    "#foldablehome",
    "#modularhomes",
    "#shorts",
    "#reels",
]

BOXABL_BLOCKED = [
    "kanye",
    "kanye west",
    "stock",
    "ticker",
    "share price",
    "invest",
    "ipo",
    "scam",
    "trash",
    "fake",
    "guaranteed cure",
]


def _boxabl_campaign_dict() -> dict:
    return {
        "schema_version": 1,
        "campaign": {
            "id": "boxabl-clipping",
            "name": "BOXABL",
            "brand_name": "BOXABL",
            "agency": "Clip Farm",
            "marketplace": "content-rewards",
            "website": "https://www.boxabl.com/",
            "active": True,
        },
        "source": {
            "provider": "youtube",
            "official_sources_only": True,
            "external_footage_allowed": False,
            "approved_channel": "https://www.youtube.com/@BOXABL/videos",
            "recent_videos_only": True,
            "approved_urls": list(BOXABL_APPROVED_URLS),
        },
        "platforms": {
            "instagram": {"enabled": True, "handle": "@boxabl"},
            "youtube": {"enabled": True, "handle": "@BOXABL", "channel_id": ""},
            "tiktok": {"enabled": True, "handle": "@boxabl"},
        },
        "content": {
            "language": "en",
            "english_only": True,
            "one_clear_business_lesson": True,
            "comments_allowed": False,
            "profanity_allowed": False,
            "clickbait_allowed": False,
            "exact_brand_spelling": "BOXABL",
            "blocked_keywords": list(BOXABL_BLOCKED),
            "hook_templates": list(detector.BOXABL_DEFAULT_HOOK_TEMPLATES),
        },
        "requirements": {
            "minimum_tier1_audience_percent": 40,
            "minimum_engagement_percent": 0.20,
            "visible_likes_required": True,
            "minimum_post_lifetime_days": 30,
            "demographics_required": True,
        },
        "caption": {
            "style": "short_punchy",
            "brand_name": "BOXABL",
            "website": "https://www.boxabl.com/",
            "attribution_tag": "@boxabl",
            "required_caption_mention": "BOXABL Casita foldable home",
            "cta": "Explore the BOXABL Casita foldable home at boxabl.com (@boxabl)",
            "caption_template": "Inside the BOXABL Casita — a 20x20 foldable home built in the factory. @boxabl #boxabl #casita #foldablehome #modularhomes #shorts #reels",
            "client_tags_required": True,
            "required_client_tags": ["@boxabl"],
            "hashtags": list(BOXABL_HASHTAGS),
            "required_hashtags": list(BOXABL_HASHTAGS),
            "strip_urls": False,
            "links_and_codes_in_bio_only": False,
            "episode_cta_text": "Inside the BOXABL Casita foldable home — tag @boxabl | boxabl.com",
            "advertising_disclosure_text": "Official BOXABL Casita clip featuring @boxabl #ad",
        },
        "submission": {
            "method": "content-rewards",
            "method_confirmed": True,
            "approval_required": True,
            "draft_pre_approval_required": False,
            "draft_pre_approved": True,
        },
        "output": {
            "width": 1080,
            "height": 1920,
            "fps": 30,
            "min_duration_seconds": 15,
            "minimum_duration_seconds": 15,
            "maximum_duration_seconds": 60,
        },
        "storage": {
            "location": "runner_temp",
            "persistent_video_storage": False,
            "cleanup_after_processing": True,
        },
        "publishing": {
            "enabled": True,
            "live_publish_requires_workflow_confirmation": True,
            "instagram_graph_api_version": "v22.0",
            "destinations": {
                "youtube": {"enabled": True, "publisher_channel_id": "UC2_CND63-ZT9BSfbRfOUvaw"},
                "instagram": {"enabled": True},
                "facebook": {"enabled": False},
            },
        },
        "safety": {
            "automatic_commenting": False,
            "automatic_publishing": False,
            "human_approval_required": True,
        },
    }


class BoxablConfigAndValidationTests(unittest.TestCase):
    def test_boxabl_files_exist_with_exact_brief_rules(self):
        yaml_path = ROOT / "campaigns" / "boxabl-clipping.yaml"
        elig_path = ROOT / "campaigns" / "boxabl-clipping-eligibility.json"
        approvals_path = ROOT / "approvals" / "boxabl-clipping.json"
        publishing_path = ROOT / "publishing" / "boxabl-clipping.json"

        for p in (yaml_path, elig_path, approvals_path, publishing_path):
            self.assertTrue(p.is_file(), f"Missing file: {p}")

        yaml_text = yaml_path.read_text(encoding="utf-8")
        self.assertIn("id: boxabl-clipping", yaml_text)
        self.assertIn("brand_name: BOXABL", yaml_text)
        self.assertIn('agency: "Clip Farm"', yaml_text)
        self.assertIn("marketplace: content-rewards", yaml_text)
        self.assertIn("https://www.boxabl.com/", yaml_text)
        self.assertIn("https://www.youtube.com/@BOXABL/videos", yaml_text)
        for url in BOXABL_APPROVED_URLS:
            self.assertIn(url, yaml_text)
        self.assertIn("@boxabl", yaml_text)
        self.assertIn("BOXABL Casita foldable home", yaml_text)
        self.assertIn(
            "Folding factory-built Casita homes — clips & walkthroughs. Tagging @boxabl | boxabl.com",
            yaml_text,
        )
        self.assertIn(
            "Inside the BOXABL Casita — a 20x20 foldable home built in the factory. @boxabl #boxabl #casita #foldablehome #modularhomes #shorts #reels",
            yaml_text,
        )
        for tag in BOXABL_HASHTAGS:
            self.assertIn(tag, yaml_text)
        for kw in BOXABL_BLOCKED:
            self.assertIn(f'"{kw}"', yaml_text)
        self.assertIn("method: content-rewards", yaml_text)
        self.assertIn("draft_pre_approval_required: false", yaml_text)
        self.assertIn("draft_pre_approved: true", yaml_text)
        self.assertIn("minimum_tier1_audience_percent: 40", yaml_text)
        self.assertIn("visible_likes_required: true", yaml_text)
        self.assertIn("demographics_required: true", yaml_text)
        self.assertIn("strip_urls: false", yaml_text)

        elig = json.loads(elig_path.read_text(encoding="utf-8"))
        self.assertEqual(elig["campaign_id"], "boxabl-clipping")
        self.assertTrue(elig["verified"])
        self.assertTrue(elig["visible_likes"])
        self.assertTrue(elig["demographics_verified"])
        self.assertGreaterEqual(elig["tier1_audience_percent"], 40)

        self.assertEqual(json.loads(approvals_path.read_text(encoding="utf-8"))["campaign_id"], "boxabl-clipping")
        self.assertEqual(json.loads(publishing_path.read_text(encoding="utf-8"))["campaign_id"], "boxabl-clipping")

    def test_validate_campaign_passes_for_boxabl_and_defaults_to_boxabl_clipping(self):
        dl_text = (ROOT / ".github" / "workflows" / "first-press-download.yml").read_text(encoding="utf-8")
        pub_text = (ROOT / ".github" / "workflows" / "cliporbit-publish.yml").read_text(encoding="utf-8")
        self.assertIn("default: boxabl-clipping", dl_text)
        self.assertIn('cron: "30 13 * * *"', dl_text)
        self.assertIn("default: boxabl-clipping", pub_text)
        self.assertIn('cron: "20 14 * * *"', pub_text)

        for rel in (
            "engine/validate_campaign.py",
            "engine/detect_moments.py",
            "engine/render_candidates.py",
            "engine/sync_telegram_approvals.py",
            "engine/dispatch_workflows.py",
        ):
            src = (ROOT / rel).read_text(encoding="utf-8")
            self.assertIn('"boxabl-clipping"', src, f"{rel} should default to boxabl-clipping")

        cfg = _boxabl_campaign_dict()
        fake_yaml = types.SimpleNamespace(safe_load=lambda _: cfg, YAMLError=ValueError)
        stdout = io.StringIO()
        with patch.object(validator, "yaml", fake_yaml), patch.dict(
            os.environ, {}, clear=True
        ), redirect_stdout(stdout):
            validator.main()
        out = stdout.getvalue()
        self.assertIn("CLIPORBIT CAMPAIGN VALIDATION PASSED", out)
        self.assertIn("Campaign: boxabl-clipping", out)


class BoxablDetectorAndTelegramTests(unittest.TestCase):
    def test_detector_filters_kanye_and_stock_terms_and_normalizes_boxabl_spelling(self):
        clean_text = (
            "Inside the boxabl casita twenty by twenty foldable home built in our factory "
            "and delivered ready to unfold in hours for modular housing affordability."
        )
        blocked_kanye = (
            "We saw boxabl casita mentions with kanye west and stock ticker share price talk "
            "for modular home factory tours."
        )
        blocked_stock = (
            "Look at boxabl casita foldable home stock price and ipo ticker to invest today."
        )
        segs = [
            {"source_index": 0, "start": 0.0, "end": 18.0, "text": blocked_kanye, "words": []},
            {"source_index": 1, "start": 20.0, "end": 38.0, "text": blocked_stock, "words": []},
            {"source_index": 2, "start": 40.0, "end": 60.0, "text": clean_text, "words": []},
        ]
        cands = detector.detect_candidates(segs, 15.0, 60.0, 5, "boxabl-clipping")
        self.assertEqual(len(cands), 1)
        self.assertEqual(cands[0]["candidate_id"], "CO-BOXABL-CLIPPING-001")
        self.assertIn("BOXABL", cands[0]["hook_idea"])
        self.assertNotIn("Boxabl", cands[0]["hook_idea"])
        self.assertNotIn("boxabl", cands[0]["hook_idea"])
        self.assertNotIn("kanye", cands[0]["transcript_excerpt"].lower())
        self.assertNotIn("stock", cands[0]["transcript_excerpt"].lower())

        gemini_raw = [
            {"start_seconds": 0.0, "end_seconds": 18.0, "score": 95.0, "hook_idea": "Kanye Boxabl news"},
            {"start_seconds": 20.0, "end_seconds": 38.0, "score": 90.0, "hook_idea": "Boxabl stock ticker"},
            {"start_seconds": 40.0, "end_seconds": 60.0, "score": 88.0, "hook_idea": "Inside the boxabl Casita"},
        ]
        gem_selected = detector.validate_gemini_candidates(
            gemini_raw, segs, 15.0, 60.0, 5, "boxabl-clipping"
        )
        self.assertEqual(len(gem_selected), 1)
        self.assertIn("BOXABL", gem_selected[0]["hook_idea"])
        self.assertNotIn("boxabl", gem_selected[0]["hook_idea"])

    def test_gemini_prompt_and_telegram_review_card_enforce_boxabl_rules(self):
        segs = [{"start": 0.0, "end": 20.0, "text": "Inside the BOXABL Casita foldable home."}]
        prompt = detector.build_gemini_prompt(segs, 15.0, 60.0, 5, "boxabl-clipping")
        self.assertIn("BOXABL", prompt)
        self.assertIn("@boxabl", prompt)
        self.assertIn("boxabl.com", prompt)
        self.assertIn("BOXABL Casita foldable home", prompt)
        self.assertIn("Always spell BOXABL in all caps", prompt)
        self.assertIn("kanye", prompt.lower())
        self.assertIn("stock", prompt.lower())
        self.assertIn("ticker", prompt.lower())

        clip = {
            "candidate_id": "CO-BOXABL-CLIPPING-001",
            "title": "Inside the boxabl Casita factory build",
            "duration_seconds": 24.0,
            "score": 91.0,
            "hook_idea": "Look at how boxabl unfolds a home",
        }
        tg_cap = tg_review.build_clip_caption(clip, "boxabl-clipping", "70000000001")
        self.assertIn("@boxabl", tg_cap)
        self.assertIn("boxabl.com", tg_cap)
        self.assertIn("BOXABL Casita foldable home", tg_cap)
        self.assertIn("#boxabl", tg_cap)
        self.assertIn("BOXABL", tg_cap)
        self.assertNotIn("Boxabl", tg_cap)
        self.assertLessEqual(len(tg_cap), tg_review.MAX_CAPTION_CHARS)


class BoxablPublishAndGuardTests(unittest.TestCase):
    def test_captions_preserve_boxabl_tag_url_spelling_and_hashtags(self):
        campaign = _boxabl_campaign_dict()
        clip = {
            "candidate_id": "CO-BOXABL-CLIPPING-001",
            "hook_idea": "Look inside this boxabl home walkthrough",
            "transcript_excerpt": "Visit https://www.boxabl.com/ or follow @boxabl to see how Boxabl builds a Casita.",
        }
        title, yt_desc = publisher.metadata(clip, campaign)
        ig_desc = publisher.instagram_caption(clip, campaign)

        self.assertIn("BOXABL", title)
        self.assertNotIn("Boxabl", title)
        self.assertNotIn("boxabl", title)

        for desc in (yt_desc, ig_desc):
            self.assertIn("@boxabl", desc)
            self.assertIn("boxabl.com", desc)
            self.assertIn("BOXABL Casita foldable home", desc)
            self.assertIn("BOXABL", desc)
            self.assertNotIn("Boxabl", desc)
            for tag in BOXABL_HASHTAGS:
                self.assertIn(tag, desc.lower())

    def _run_boxabl_publish(self, *, transcript_excerpt: str, publish_live: bool = True):
        calls: list[str] = []
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            campaign_path = root / "campaign.yaml"
            eligibility_path = root / "eligibility.json"
            approvals_path = root / "approvals.json"
            pkg_dir = root / "pkg"
            (pkg_dir / "videos").mkdir(parents=True)
            cid_item = "CO-BOXABL-CLIPPING-001"
            (pkg_dir / "videos" / f"{cid_item}.mp4").write_bytes(b"mp4")
            manifest_path = pkg_dir / "manifest.json"
            report_path = root / "report.json"

            campaign_data = _boxabl_campaign_dict()
            campaign_path.write_text("placeholder", encoding="utf-8")
            eligibility_path.write_text(
                json.dumps(
                    {
                        "verified": True,
                        "tier1_audience_percent": 45.0,
                        "engagement_percent": 0.5,
                        "visible_likes": True,
                        "minimum_post_lifetime_days": 30,
                        "demographics_verified": True,
                        "creator_country_eligible": True,
                        "payout_method_verified": True,
                        "kyc_requirements_reviewed": True,
                        "source_and_reuse_terms_reviewed": True,
                    }
                ),
                encoding="utf-8",
            )
            entry = {
                "candidate_id": cid_item,
                "campaign_id": "boxabl-clipping",
                "run_id": "70000000001",
                "source_run_id": "70000000001",
                "decision": "approved",
                "reviewer": "rajabhinav379-web",
                "reviewed_at": "2026-12-21T10:40:00Z",
            }
            approvals_path.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "campaign_id": "boxabl-clipping",
                        "decisions": {cid_item: entry},
                        "decisions_by_run": {"70000000001": {cid_item: entry}},
                    }
                ),
                encoding="utf-8",
            )
            manifest_path.write_text(
                json.dumps(
                    {
                        "campaign_id": "boxabl-clipping",
                        "source_run_id": "70000000001",
                        "clips": [
                            {
                                "candidate_id": cid_item,
                                "title": "Inside the BOXABL Casita",
                                "hook_idea": "Inside the BOXABL Casita...",
                                "transcript_excerpt": transcript_excerpt,
                                "video_path": f"videos/{cid_item}.mp4",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )

            argv = [
                "publish.py",
                "--campaign", str(campaign_path),
                "--eligibility", str(eligibility_path),
                "--approvals", str(approvals_path),
                "--package", str(pkg_dir),
                "--candidate-ids", cid_item,
                "--source-run-id", "70000000001",
                "--platforms", "youtube",
                "--report", str(report_path),
            ]
            if publish_live:
                argv.append("--publish-live")

            env = {
                "GITHUB_TOKEN": "ghp_test",
                "GITHUB_REPOSITORY": "rajabhinav379-web/cliporbit-cloud",
                "GITHUB_ACTOR": "rajabhinav379-web",
                "YOUTUBE_CLIENT_ID": "yt-id",
                "YOUTUBE_CLIENT_SECRET": "yt-secret",
                "YOUTUBE_REFRESH_TOKEN": "yt-refresh",
            }
            fake_yaml = types.SimpleNamespace(safe_load=lambda _: campaign_data)
            fake_probe = {"width": 1080, "height": 1920, "audio": True, "duration": 25.0}

            def fake_load_ledger(repo, token, cid):
                calls.append("load_ledger")
                return {"schema_version": 1, "campaign_id": cid, "uploads": {}}, "sha1", "https://api.github.com/test"

            def fake_save_ledger(ledger, token, url, sha):
                calls.append("save_ledger")
                return "sha2"

            def fake_upload_yt(video, title, desc, camp):
                calls.append("upload_youtube")
                return {"video_id": "yt_boxabl_1", "status": "uploaded"}

            stdout = io.StringIO()
            with patch.dict(sys.modules, {"yaml": fake_yaml}), patch.dict(
                os.environ, env, clear=True
            ), patch.object(publisher, "ffprobe", return_value=fake_probe), patch.object(
                publisher, "load_ledger", side_effect=fake_load_ledger
            ), patch.object(
                publisher, "save_ledger", side_effect=fake_save_ledger
            ), patch.object(
                publisher, "upload_youtube", side_effect=fake_upload_yt
            ), patch.object(
                sys, "argv", argv
            ), redirect_stdout(stdout):
                rc = publisher.main()

            return rc, json.loads(report_path.read_text(encoding="utf-8")), calls

    def test_boxabl_allows_live_publish_without_pre_approval_guard(self):
        rc, report, calls = self._run_boxabl_publish(
            transcript_excerpt="Inside the BOXABL Casita foldable home built in the factory.",
            publish_live=True,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(report["status"], "UPLOADS_SUBMITTED")
        self.assertFalse(report["blocked"])
        self.assertIn("upload_youtube", calls)

        # Verify schema-driven draft pre-approval guard stays disabled for boxabl-clipping
        self.assertFalse(publisher.requires_draft_pre_approval({"campaign": {"id": "boxabl-clipping"}}))
        self.assertTrue(
            publisher.requires_draft_pre_approval(
                {"campaign": {"id": "gated-campaign"}, "submission": {"draft_pre_approval_required": True}}
            )
        )

    def test_boxabl_publish_blocks_kanye_and_stock_ticker_keywords(self):
        for bad_text in (
            "Discussing Kanye West visiting a tiny home.",
            "Buy BOXABL stock under this ticker before IPO share price moves.",
        ):
            with self.subTest(bad_text=bad_text):
                rc, report, calls = self._run_boxabl_publish(
                    transcript_excerpt=bad_text,
                    publish_live=True,
                )
                self.assertEqual(rc, 2)
                self.assertEqual(report["status"], "BLOCKED")
                self.assertTrue(report["blocked"])
                self.assertTrue(any("blocked campaign keyword" in i.lower() for i in report["issues"]))
                self.assertNotIn("upload_youtube", calls)


class BoxablCrossCampaignIsolationTests(unittest.TestCase):
    def test_option_a_boxabl_dropbox_fallback_uses_boxabl_secret_and_blocks_santa_cruz(self):
        with tempfile.TemporaryDirectory() as td:
            out_mp4 = Path(td) / "boxabl-source.mp4"
            prov_path = Path(td) / "source-provenance.json"
            prov_path.write_text(
                json.dumps(
                    {
                        "campaign_id": "boxabl-clipping",
                        "source_campaign_id": "boxabl-clipping",
                        "run_id": "70000000099",
                        "source_provider": "youtube",
                        "source_url": "https://youtu.be/JbS_VhA0rRo",
                    }
                ),
                encoding="utf-8",
            )

            # 1. With only SANTA_CRUZ_DROPBOX_URL / DROPBOX_FOLDER_URL set, boxabl-clipping refuses fallback
            env_foreign = {
                "SANTA_CRUZ_DROPBOX_URL": "https://www.dropbox.com/s/scsecret/santa-cruz.zip?dl=0",
                "DROPBOX_FOLDER_URL": "https://www.dropbox.com/s/generic/folder.zip?dl=0",
            }
            with patch.dict(os.environ, env_foreign, clear=True), patch.object(
                dropbox_fallback, "download_file"
            ) as mock_dl:
                with self.assertRaises(RuntimeError) as ctx:
                    dropbox_fallback.run_fallback(out_mp4, campaign_id="boxabl-clipping")
            self.assertIn("BOXABL_DROPBOX_URL", str(ctx.exception))
            mock_dl.assert_not_called()

            # 2. When BOXABL_DROPBOX_URL is set alongside SANTA_CRUZ_DROPBOX_URL, Option A uses ONLY BOXABL_DROPBOX_URL
            downloaded_urls: list[str] = []

            def fake_download(url, dest, secrets, max_bytes=dropbox_fallback.MAX_DOWNLOAD_BYTES):
                downloaded_urls.append(url)
                dest.write_bytes(b"\x00\x00\x00\x18ftypmp42boxabl")
                return 22

            env_both = {
                "BOXABL_DROPBOX_URL": "https://www.dropbox.com/s/boxablkey/boxabl-casita.mp4?dl=0",
                "SANTA_CRUZ_DROPBOX_URL": "https://www.dropbox.com/s/scsecret/santa-cruz.zip?dl=0",
            }
            stdout = io.StringIO()
            with patch.dict(os.environ, env_both, clear=True), patch.object(
                dropbox_fallback, "download_file", side_effect=fake_download
            ), redirect_stdout(stdout):
                mode = dropbox_fallback.run_fallback(
                    out_mp4,
                    campaign_id="boxabl-clipping",
                    provenance_file=prov_path,
                )
            self.assertEqual(mode, "direct_mp4")
            self.assertTrue(out_mp4.is_file())
            self.assertEqual(len(downloaded_urls), 1)
            self.assertIn("boxablkey", downloaded_urls[0])
            self.assertNotIn("scsecret", downloaded_urls[0])
            self.assertNotIn("boxablkey", stdout.getvalue())

            updated_prov = json.loads(prov_path.read_text(encoding="utf-8"))
            self.assertEqual(updated_prov["source_provider"], "dropbox_fallback")
            self.assertEqual(updated_prov["dropbox_secret_used"], "BOXABL_DROPBOX_URL")

            # Provenance passes Pre-Telegram isolation check cleanly
            pkg = Path(td) / "pkg"
            (pkg / "videos").mkdir(parents=True)
            (pkg / "videos" / "CO-BOXABL-CLIPPING-001.mp4").write_bytes(b"mp4")
            manifest = {
                "campaign_id": "boxabl-clipping",
                "source_campaign_id": "boxabl-clipping",
                "source_run_id": "70000000099",
                "source_provider": updated_prov["source_provider"],
                "dropbox_secret_used": updated_prov["dropbox_secret_used"],
                "source_url": updated_prov["source_url"],
                "clips": [
                    {
                        "candidate_id": "CO-BOXABL-CLIPPING-001",
                        "title": "Inside the BOXABL Casita",
                        "transcript_excerpt": "Factory built foldable home.",
                        "video_path": "videos/CO-BOXABL-CLIPPING-001.mp4",
                    }
                ],
            }
            (pkg / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
            resolved = tg_review.validate_package_for_campaign(
                manifest, manifest["clips"], "boxabl-clipping"
            )
            self.assertEqual(resolved, "boxabl-clipping")

            # 3. Even if BOXABL_DROPBOX_URL returns a ZIP with santa-cruz-source-video.mp4, reject it
            zip_path = Path(td) / "leak.zip"
            with zipfile.ZipFile(zip_path, "w") as zf:
                zf.writestr("santa-cruz-source-video.mp4", b"santa-cruz-video")
                zf.writestr("santa-cruz-source-audio.m4a", b"santa-cruz-audio")
            with self.assertRaises(RuntimeError) as zip_ctx:
                dropbox_fallback.process_downloaded_payload(
                    zip_path, out_mp4, campaign_id="boxabl-clipping"
                )
            self.assertIn("santa-cruz", str(zip_ctx.exception).lower())

    def test_pre_telegram_guard_blocks_santa_cruz_media_before_any_telegram_call(self):
        scenarios = [
            (
                "mismatched_manifest_campaign",
                {
                    "campaign_id": "santa-cruz",
                    "source_run_id": "51147909499",
                    "clips": [
                        {
                            "candidate_id": "CO-BOXABL-CLIPPING-003",
                            "video_path": "videos/CO-BOXABL-CLIPPING-003.mp4",
                        }
                    ],
                },
            ),
            (
                "mismatched_candidate_prefix",
                {
                    "campaign_id": "boxabl-clipping",
                    "source_campaign_id": "boxabl-clipping",
                    "source_run_id": "51147909499",
                    "source_url": "https://youtu.be/JbS_VhA0rRo?si=mcv8qG-AreMoaE2K",
                    "clips": [
                        {
                            "candidate_id": "CO-SANTA-CRUZ-003",
                            "video_path": "videos/CO-SANTA-CRUZ-003.mp4",
                        }
                    ],
                },
            ),
            (
                "run_51147909499_santa_cruz_content_under_boxabl_candidate_id",
                {
                    "campaign_id": "boxabl-clipping",
                    "source_campaign_id": "boxabl-clipping",
                    "source_run_id": "51147909499",
                    "source_provider": "dropbox",
                    "source_file": "santa-cruz-source-video.mp4",
                    "clips": [
                        {
                            "candidate_id": "CO-BOXABL-CLIPPING-003",
                            "title": "Santa Cruz shares daily electrolytes",
                            "transcript_excerpt": "Santa Cruz Medicinals electrolytes with code VC10.",
                            "video_path": "videos/CO-BOXABL-CLIPPING-003.mp4",
                        }
                    ],
                },
            ),
            (
                "unapproved_santa_cruz_youtube_url",
                {
                    "campaign_id": "boxabl-clipping",
                    "source_campaign_id": "boxabl-clipping",
                    "source_run_id": "51147909499",
                    "source_provider": "youtube",
                    "source_url": "https://youtu.be/GayOgc2OYbw",
                    "clips": [
                        {
                            "candidate_id": "CO-BOXABL-CLIPPING-003",
                            "title": "Hydration routine",
                            "transcript_excerpt": "Electrolytes routine.",
                            "video_path": "videos/CO-BOXABL-CLIPPING-003.mp4",
                        }
                    ],
                },
            ),
        ]

        for label, manifest in scenarios:
            with self.subTest(label=label), tempfile.TemporaryDirectory() as td:
                pkg = Path(td) / "pkg"
                (pkg / "videos").mkdir(parents=True)
                for c in manifest["clips"]:
                    (pkg / c["video_path"]).write_bytes(b"mp4")
                (pkg / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

                env = {"TELEGRAM_BOT_TOKEN": "123:TG", "TELEGRAM_CHAT_ID": "-1009"}
                with patch.dict(os.environ, env, clear=True), patch.object(
                    tg_review, "telegram_request"
                ) as mock_tg:
                    with self.assertRaises(ValueError) as ctx:
                        tg_review.send_package_to_telegram(
                            pkg, campaign_id="boxabl-clipping", run_id="51147909499"
                        )
                self.assertIn("pre-telegram", str(ctx.exception).lower())
                mock_tg.assert_not_called()

        # Valid approved BOXABL source URL passes cleanly
        with tempfile.TemporaryDirectory() as td:
            pkg = Path(td) / "pkg"
            (pkg / "videos").mkdir(parents=True)
            (pkg / "videos" / "CO-BOXABL-CLIPPING-001.mp4").write_bytes(b"mp4")
            manifest = {
                "campaign_id": "boxabl-clipping",
                "source_campaign_id": "boxabl-clipping",
                "source_run_id": "70000000002",
                "source_provider": "youtube",
                "source_url": "https://youtu.be/JbS_VhA0rRo",
                "clips": [
                    {
                        "candidate_id": "CO-BOXABL-CLIPPING-001",
                        "campaign_id": "boxabl-clipping",
                        "source_campaign_id": "boxabl-clipping",
                        "title": "Inside the BOXABL Casita foldable home",
                        "hook_idea": "Inside the BOXABL Casita...",
                        "transcript_excerpt": "Built in the factory and unfolds quickly.",
                        "video_path": "videos/CO-BOXABL-CLIPPING-001.mp4",
                    }
                ],
            }
            (pkg / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
            env = {"TELEGRAM_BOT_TOKEN": "123:TG", "TELEGRAM_CHAT_ID": "-1009"}
            stdout = io.StringIO()
            with patch.dict(os.environ, env, clear=True), patch.object(
                tg_review, "telegram_request", return_value={"ok": True}
            ) as mock_tg, redirect_stdout(stdout):
                res = tg_review.send_package_to_telegram(
                    pkg, campaign_id="boxabl-clipping", run_id="70000000002"
                )
            self.assertEqual(res["status"], "sent")
            self.assertEqual(mock_tg.call_count, 2)

    def test_detect_moments_rejects_santa_cruz_transcript_for_boxabl(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tr = root / "transcript.json"
            out = root / "cands"
            tr.write_text(
                json.dumps(
                    {
                        "campaign_id": "santa-cruz",
                        "source_url": "https://youtu.be/GayOgc2OYbw",
                        "source_file": "santa-cruz-source.mp4",
                        "language": "en",
                        "segments": [
                            {
                                "start": 0.0,
                                "end": 20.0,
                                "text": "Electrolytes and hydration routine in the morning.",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            stderr = io.StringIO()
            with patch.object(
                sys,
                "argv",
                [
                    "detect_moments.py",
                    "--transcript",
                    str(tr),
                    "--output-dir",
                    str(out),
                    "--campaign-id",
                    "boxabl-clipping",
                    "--min-duration",
                    "15",
                    "--max-duration",
                    "60",
                    "--no-gemini",
                ],
            ), redirect_stderr(stderr):
                rc = detector.main()
            self.assertEqual(rc, 1)
            self.assertIn("provenance", stderr.getvalue().lower())

    def test_resolve_review_artifact_is_strictly_scoped_by_campaign(self):
        def fake_gh_api(url, token, method="GET", payload=None):
            if "/actions/runs?" in url:
                return {"workflow_runs": [{"id": 800}, {"id": 900}, {"id": 950}]}
            if "/actions/artifacts?" in url:
                return {
                    "artifacts": [
                        {
                            "name": "cliporbit-review-package-santa-cruz-950",
                            "expired": False,
                            "created_at": "2026-12-22T15:00:00Z",
                        },
                        {
                            "name": "cliporbit-review-package-boxabl-clipping-800",
                            "expired": False,
                            "created_at": "2026-12-22T13:00:00Z",
                        },
                    ]
                }
            raise AssertionError(url)

        with patch.object(tg_sync, "_gh_api", side_effect=fake_gh_api):
            boxabl_art = tg_sync.find_latest_review_package_artifact(
                "owner/repo", "tok", campaign_id="boxabl-clipping"
            )
            self.assertEqual(
                boxabl_art,
                {"run_id": "800", "artifact_name": "cliporbit-review-package-boxabl-clipping-800"},
            )
            santa_art = tg_sync.find_latest_review_package_artifact(
                "owner/repo", "tok", campaign_id="santa-cruz"
            )
            self.assertEqual(
                santa_art,
                {"run_id": "950", "artifact_name": "cliporbit-review-package-santa-cruz-950"},
            )

    def test_workflows_namespace_paths_artifacts_and_preserve_crons(self):
        dl_text = (ROOT / ".github" / "workflows" / "first-press-download.yml").read_text(encoding="utf-8")
        self.assertIn('cron: "30 13 * * *"', dl_text)
        self.assertIn("default: boxabl-clipping", dl_text)
        self.assertIn("/tmp/cliporbit/{campaign_id}/{run_id}", dl_text)
        self.assertIn("cliporbit-review-package-${{ env.CAMPAIGN_ID }}-${{ github.run_id }}", dl_text)
        self.assertIn("cliporbit-analysis-${{ env.CAMPAIGN_ID }}-${{ github.run_id }}", dl_text)
        self.assertIn('if [ "$CAMPAIGN_ID" = "boxabl-clipping" ] || [ "$CAMPAIGN_ID" = "santa-cruz" ]', dl_text)
        self.assertIn("BOXABL_DROPBOX_URL", dl_text)
        self.assertNotIn("TONY_RX_DROPBOX_URL", dl_text)

        pub_text = (ROOT / ".github" / "workflows" / "cliporbit-publish.yml").read_text(encoding="utf-8")
        self.assertIn('cron: "20 14 * * *"', pub_text)
        self.assertIn("default: boxabl-clipping", pub_text)
        self.assertIn("review-package/${CAMPAIGN_ID}/${RUN_ID}", pub_text)
        self.assertIn("--resolve-artifact-json", pub_text)
        self.assertIn("draft_pre_approved:", pub_text)


if __name__ == "__main__":
    unittest.main()
