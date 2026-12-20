import io
import json
import os
import sys
import tempfile
import types
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import engine.detect_moments as detector
import engine.dropbox_fallback as dropbox_fallback
import engine.publish as publisher
import engine.send_telegram_review as tg_review


TONY_RX_EXPECTED_HASHTAGS = [
    "#tonyrx",
    "#travelpreparedness",
    "#emergencykit",
    "#telehealth",
    "#health",
    "#shorts",
    "#reels",
]

TONY_RX_PRODUCTS = [
    "Tony Passport ($289.95)",
    "Cold, Flu & COVID Kit ($289.95)",
    "Back to College Kit ($289.95)",
    "UTI Kit ($99.95)",
    "Cruise Kit ($99.95)",
    "Dental Kit ($99.95)",
]


class TonyRxConfigAndDefaultTests(unittest.TestCase):
    def test_tony_rx_campaign_files_contain_all_required_fields(self):
        yaml_path = ROOT / "campaigns" / "tony-rx.yaml"
        elig_path = ROOT / "campaigns" / "tony-rx-eligibility.json"
        approvals_path = ROOT / "approvals" / "tony-rx.json"
        publishing_path = ROOT / "publishing" / "tony-rx.json"

        self.assertTrue(yaml_path.is_file())
        self.assertTrue(elig_path.is_file())
        self.assertTrue(approvals_path.is_file())
        self.assertTrue(publishing_path.is_file())

        yaml_text = yaml_path.read_text(encoding="utf-8")
        self.assertIn("id: tony-rx", yaml_text)
        self.assertIn("brand_name: Tony Rx", yaml_text)
        self.assertIn("https://www.tonyrx.com/", yaml_text)
        self.assertIn("Explore prescription preparedness kits at tonyrx.com", yaml_text)
        self.assertIn(
            "Don’t wait to get sick — portable prescription preparedness kits personalized by a licensed clinician. Check tonyrx.com",
            yaml_text,
        )
        self.assertIn(
            "Don’t wait to get sick—get personalized prescription travel & emergency kits before you need them. Explore Tony Rx at tonyrx.com. #tonyrx #travelpreparedness #emergencykit #telehealth #health #shorts #reels",
            yaml_text,
        )
        self.assertIn(
            "Prescription requires a medical evaluation and clinician approval. Do not make guaranteed medical outcome claims.",
            yaml_text,
        )
        for tag in TONY_RX_EXPECTED_HASHTAGS:
            self.assertIn(tag, yaml_text)
        for prod in TONY_RX_PRODUCTS:
            self.assertIn(prod, yaml_text)
        self.assertIn("strip_urls: false", yaml_text)
        self.assertIn("draft_pre_approval_required: true", yaml_text)
        self.assertIn("draft_pre_approved: false", yaml_text)
        self.assertIn("# REPLACE WITH REAL TONY RX URL: https://www.youtube.com/watch?v=...", yaml_text)
        self.assertIn("approved_urls: []", yaml_text)
        low_yaml = yaml_text.lower()
        self.assertNotIn("santa-cruz", low_yaml)
        self.assertNotIn("santacruz", low_yaml)
        self.assertNotIn("vc10", low_yaml)

        elig = json.loads(elig_path.read_text(encoding="utf-8"))
        self.assertEqual(elig["campaign_id"], "tony-rx")
        self.assertTrue(elig["verified"])

        approvals = json.loads(approvals_path.read_text(encoding="utf-8"))
        self.assertEqual(approvals["campaign_id"], "tony-rx")

        pub_ledger = json.loads(publishing_path.read_text(encoding="utf-8"))
        self.assertEqual(pub_ledger["campaign_id"], "tony-rx")

    def test_workflows_and_engine_scripts_default_to_tony_rx_with_unchanged_crons(self):
        for wf_name in (
            "first-press-download.yml",
            "cliporbit-publish.yml",
            "cliporbit-pipeline.yml",
            "cliporbit-approval.yml",
        ):
            text = (ROOT / ".github" / "workflows" / wf_name).read_text(encoding="utf-8")
            self.assertIn("default: tony-rx", text, f"{wf_name} should default campaign_id to tony-rx")

        dl_text = (ROOT / ".github" / "workflows" / "first-press-download.yml").read_text(encoding="utf-8")
        self.assertIn('cron: "30 13 * * *"', dl_text)
        pub_text = (ROOT / ".github" / "workflows" / "cliporbit-publish.yml").read_text(encoding="utf-8")
        self.assertIn('cron: "20 14 * * *"', pub_text)
        self.assertIn("draft_pre_approved:", pub_text)
        self.assertIn("DRAFT_PRE_APPROVED:", pub_text)
        self.assertIn("--draft-pre-approved", pub_text)
        self.assertIn("publish.draft_pre_approval_issues", pub_text)
        ci_text = (ROOT / ".github" / "workflows" / "cliporbit-ci.yml").read_text(encoding="utf-8")
        self.assertIn("CAMPAIGN_ID: tony-rx", ci_text)

        for rel in (
            "engine/validate_campaign.py",
            "engine/detect_moments.py",
            "engine/render_candidates.py",
            "engine/sync_telegram_approvals.py",
            "engine/dispatch_workflows.py",
        ):
            src = (ROOT / rel).read_text(encoding="utf-8")
            self.assertIn('"tony-rx"', src, f"{rel} should default to tony-rx")


class TonyRxCaptionAndPromptTests(unittest.TestCase):
    def test_metadata_and_instagram_caption_inject_tony_rx_and_scrub_santa_cruz(self):
        campaign = {"campaign": {"id": "tony-rx"}}
        clip = {
            "candidate_id": "CO-TONY-RX-001",
            "hook_idea": "Don't wait to get sick when traveling santacruzpaleo.com",
            "transcript_excerpt": (
                "Keep your travel antibiotics ready before a trip and visit santacruzpaleo.com "
                "or @santacruzmedicinalss with code VC10 #santacruz #santacruzmedicinals"
            ),
            "primary_topic": "Health, nutrition, and wellness",
            "topic_tags": ["Health, nutrition, and wellness"],
        }

        title, yt_desc = publisher.metadata(clip, campaign)
        ig_desc = publisher.instagram_caption(clip, campaign)

        for text in (title, yt_desc, ig_desc):
            low = text.lower()
            self.assertNotIn("santacruz", low)
            self.assertNotIn("vc10", low)
            self.assertNotIn("#vitaclips", low)

        for desc in (yt_desc, ig_desc):
            self.assertIn("tonyrx.com", desc.lower())
            self.assertIn("Explore prescription preparedness kits at tonyrx.com", desc)
            self.assertIn("medical evaluation and clinician approval", desc.lower())
            for tag in TONY_RX_EXPECTED_HASHTAGS:
                self.assertIn(tag, desc.lower())

    def test_gemini_prompt_injects_tony_rx_catalog_cta_hashtags_and_compliance(self):
        segs = [{"start": 0.0, "end": 18.0, "text": "Here is how telehealth travel preparedness works."}]
        prompt = detector.build_gemini_prompt(segs, 15.0, 60.0, 5, "tony-rx")

        self.assertIn("Tony Rx", prompt)
        self.assertIn("tonyrx.com", prompt)
        self.assertIn("Explore prescription preparedness kits at tonyrx.com", prompt)
        self.assertIn("Prescription requires a medical evaluation and clinician approval.", prompt)
        self.assertIn("Do not make guaranteed medical outcome claims.", prompt)
        for tag in TONY_RX_EXPECTED_HASHTAGS:
            self.assertIn(tag, prompt)
        for prod in TONY_RX_PRODUCTS:
            self.assertIn(prod, prompt)
        self.assertNotIn("santacruzpaleo", prompt.lower())

    def test_telegram_review_card_includes_tony_rx_cta_hashtags_and_compliance(self):
        clip = {
            "candidate_id": "CO-TONY-RX-001",
            "title": "Why travelers pack a Tony Passport",
            "duration_seconds": 28.0,
            "score": 88.5,
            "hook_idea": "Don't wait to get sick before flying",
        }
        caption = tg_review.build_clip_caption(clip, "tony-rx", "50127113647")
        self.assertIn("Explore prescription preparedness kits at tonyrx.com", caption)
        self.assertIn("#tonyrx", caption)
        self.assertIn("Do not make guaranteed medical outcome claims.", caption)
        self.assertLessEqual(len(caption), tg_review.MAX_CAPTION_CHARS)

    def test_dropbox_fallback_accepts_tony_rx_dropbox_url(self):
        with tempfile.TemporaryDirectory() as td:
            out = Path(td) / "source.mp4"
            env = {"TONY_RX_DROPBOX_URL": "https://www.dropbox.com/s/secretkey/tonyrx.mp4?dl=0"}
            stdout = io.StringIO()

            def fake_download(url, dest, secrets, max_bytes=dropbox_fallback.MAX_DOWNLOAD_BYTES):
                dest.write_bytes(b"\x00\x00\x00\x18ftypmp42tonyrx")
                return 22

            with patch.dict(os.environ, env, clear=True), patch.object(
                dropbox_fallback, "download_file", side_effect=fake_download
            ), redirect_stdout(stdout):
                mode = dropbox_fallback.run_fallback(out)

            self.assertEqual(mode, "direct_mp4")
            self.assertTrue(out.is_file())


class TonyRxDraftPreApprovalGuardTests(unittest.TestCase):
    def _run_tony_rx_publish(
        self,
        *,
        publish_live: bool = True,
        cli_draft_pre_approved: bool = False,
        yaml_draft_pre_approved: bool = False,
        entry_draft_pre_approved: bool = False,
        campaign_id: str = "tony-rx",
    ) -> tuple[int, dict, list[str]]:
        calls: list[str] = []
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            campaign_path = root / "campaign.yaml"
            eligibility_path = root / "eligibility.json"
            approvals_path = root / "approvals.json"
            pkg_dir = root / "pkg"
            (pkg_dir / "videos").mkdir(parents=True)
            cid_item = "CO-TONY-RX-001"
            (pkg_dir / "videos" / f"{cid_item}.mp4").write_bytes(b"mp4")
            manifest_path = pkg_dir / "manifest.json"
            report_path = root / "report.json"

            submission_cfg = {"method_confirmed": True, "approval_required": True}
            if campaign_id == "tony-rx":
                submission_cfg["draft_pre_approval_required"] = True
                submission_cfg["draft_pre_approved"] = yaml_draft_pre_approved

            campaign_data = {
                "campaign": {"id": campaign_id},
                "output": {"min_duration_seconds": 15, "max_duration_seconds": 60},
                "submission": submission_cfg,
                "caption": {
                    "episode_cta_text": "Explore prescription preparedness kits at tonyrx.com",
                    "advertising_disclosure_text": "Prescription requires a medical evaluation and clinician approval. #ad",
                    "client_tags_required": False,
                },
                "publishing": {
                    "enabled": True,
                    "destinations": {
                        "youtube": {"enabled": True, "publisher_channel_id": "UC2_CND63-ZT9BSfbRfOUvaw"},
                        "instagram": {"enabled": False},
                    },
                },
            }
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
                "campaign_id": campaign_id,
                "run_id": "60000000001",
                "source_run_id": "60000000001",
                "decision": "approved",
                "reviewer": "rajabhinav379-web",
                "reviewed_at": "2026-12-20T15:40:00Z",
            }
            if entry_draft_pre_approved:
                entry["draft_pre_approved"] = True
            approvals_path.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "campaign_id": campaign_id,
                        "decisions": {cid_item: entry},
                        "decisions_by_run": {"60000000001": {cid_item: entry}},
                    }
                ),
                encoding="utf-8",
            )
            manifest_path.write_text(
                json.dumps(
                    {
                        "campaign_id": campaign_id,
                        "source_run_id": "60000000001",
                        "clips": [
                            {
                                "candidate_id": cid_item,
                                "title": "Tony Rx explains prescription travel kits",
                                "hook_idea": "Don't wait to get sick...",
                                "transcript_excerpt": "Pack personalized prescription preparedness kits.",
                                "video_path": f"videos/{cid_item}.mp4",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )

            argv = [
                "publish.py",
                "--campaign",
                str(campaign_path),
                "--eligibility",
                str(eligibility_path),
                "--approvals",
                str(approvals_path),
                "--package",
                str(pkg_dir),
                "--candidate-ids",
                cid_item,
                "--source-run-id",
                "60000000001",
                "--platforms",
                "youtube",
                "--report",
                str(report_path),
            ]
            if publish_live:
                argv.append("--publish-live")
            if cli_draft_pre_approved:
                argv.append("--draft-pre-approved")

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
                return {"video_id": "yt123", "status": "uploaded"}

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

            report = json.loads(report_path.read_text(encoding="utf-8"))
            return rc, report, calls

    def test_tony_rx_blocks_live_publish_without_draft_pre_approval(self):
        rc, report, calls = self._run_tony_rx_publish(publish_live=True)
        self.assertEqual(rc, 2)
        self.assertEqual(report["status"], "BLOCKED")
        self.assertTrue(report["blocked"])
        self.assertTrue(any("draft pre-approval" in issue.lower() for issue in report["issues"]))
        self.assertNotIn("upload_youtube", calls)
        self.assertNotIn("save_ledger", calls)

    def test_tony_rx_dry_run_flags_missing_draft_pre_approval(self):
        rc, report, calls = self._run_tony_rx_publish(publish_live=False)
        self.assertEqual(rc, 0)
        self.assertEqual(report["status"], "DRY_RUN_BLOCKED")
        self.assertTrue(report["blocked"])
        self.assertTrue(any("draft pre-approval" in issue.lower() for issue in report["issues"]))
        self.assertEqual(calls, [])

    def test_tony_rx_allows_live_publish_when_explicitly_pre_approved(self):
        for kwargs in (
            {"cli_draft_pre_approved": True},
            {"yaml_draft_pre_approved": True},
            {"entry_draft_pre_approved": True},
        ):
            with self.subTest(**kwargs):
                rc, report, calls = self._run_tony_rx_publish(publish_live=True, **kwargs)
                self.assertEqual(rc, 0)
                self.assertEqual(report["status"], "UPLOADS_SUBMITTED")
                self.assertFalse(report["blocked"])
                self.assertIn("upload_youtube", calls)

    def test_tony_rx_requires_pre_approval_even_if_yaml_omits_flag(self):
        issues = publisher.draft_pre_approval_issues(
            {"campaign": {"id": "tony-rx"}, "submission": {"method_confirmed": True}},
            {"decisions_by_run": {"1": {"CO-TONY-RX-001": {"decision": "approved"}}}},
            ["CO-TONY-RX-001"],
            "1",
        )
        self.assertEqual(len(issues), 1)
        self.assertIn("draft pre-approval", issues[0].lower())

        non_tony_issues = publisher.draft_pre_approval_issues(
            {"campaign": {"id": "santa-cruz"}, "submission": {"method_confirmed": True}},
            {},
            ["CO-SANTA-CRUZ-001"],
            "1",
        )
        self.assertEqual(non_tony_issues, [])


if __name__ == "__main__":
    unittest.main()
