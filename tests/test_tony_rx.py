import io
import json
import os
import sys
import tempfile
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


if __name__ == "__main__":
    unittest.main()
