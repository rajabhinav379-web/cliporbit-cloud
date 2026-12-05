import sys, unittest
from pathlib import Path
from unittest.mock import patch
ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from engine.render_candidates import words_from, make_cues, bounds
from engine.publish import eligibility_issues
import engine.detect_moments as detector

class RendererUnitTests(unittest.TestCase):
    def test_word_loader_filters_bad_timestamps(self):
        data={"segments":[{"words":[
          {"text":"Hello","start":0.0,"end":0.3},
          {"text":"invalid","start":"bad","end":1.0},
          {"text":"world.","start":0.4,"end":0.8}]}]}
        self.assertEqual([w["text"] for w in words_from(data)],["Hello","world."])

    def test_caption_cues_are_relative_and_two_lines_max(self):
        words=[{"text":("sentence." if i%8==7 else f"word{i}"),"start":10+i*.3,"end":10.2+i*.3} for i in range(40)]
        cues=make_cues(words,10.0,23.0)
        self.assertTrue(cues)
        self.assertGreaterEqual(cues[0]["start"],0)
        self.assertTrue(all(c["end"]>c["start"] and c["text"].strip() for c in cues))
        self.assertTrue(all(len(c["text"].splitlines())<=2 for c in cues))
        self.assertTrue(all(
            cues[i]["end"] < cues[i+1]["start"]
            for i in range(len(cues)-1)
        ))

    def test_invalid_bounds_rejected(self):
        with self.assertRaises(ValueError):
            bounds({"candidate_id":"CO-FIRST-PRESS-001","start_seconds":50,"end_seconds":20},[],100)

class DetectorUnitTests(unittest.TestCase):
    def test_candidate_ids_are_scoped_to_campaign(self):
        segments = [
            {"start": 0.0, "end": 10.0},
            {"start": 10.0, "end": 20.0},
            {"start": 20.0, "end": 30.0},
        ]

        def fake_score(window, min_duration, max_duration):
            start = window[0]["start"]
            end = window[-1]["end"]
            return {
                "start_seconds": start,
                "end_seconds": end,
                "duration_seconds": end - start,
                "score": 10.0,
                "word_count": 60,
            }

        with patch.object(detector, "score_window", side_effect=fake_score):
            candidates = detector.detect_candidates(
                segments, 30.0, 60.0, 12, "first-press"
            )

        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0]["candidate_id"], "CO-FIRST-PRESS-001")
        self.assertEqual(candidates[0]["rank"], 1)


class EligibilityTests(unittest.TestCase):
    def test_unverified_account_blocks_publishing(self):
        issues=eligibility_issues({"requirements":{}},{"verified":False})
        self.assertIn("Campaign/channel eligibility is not manually verified",issues)

    def test_country_payout_kyc_and_licence_are_mandatory(self):
        campaign={"requirements":{"minimum_tier1_audience_percent":40,"minimum_engagement_percent":.2,
          "visible_likes_required":True,"minimum_post_lifetime_days":30,"demographics_required":True}}
        evidence={"verified":True,"tier1_audience_percent":80,"engagement_percent":.5,"visible_likes":True,
          "minimum_post_lifetime_days":30,"demographics_verified":True,"creator_country_eligible":False,
          "payout_method_verified":False,"kyc_requirements_reviewed":False,"source_and_reuse_terms_reviewed":False}
        issues=eligibility_issues(campaign,evidence)
        self.assertTrue(any("country" in x.lower() for x in issues))
        self.assertTrue(any("payout" in x.lower() for x in issues))
        self.assertTrue(any("KYC" in x for x in issues))
        self.assertTrue(any("licensing" in x.lower() for x in issues))

if __name__=="__main__": unittest.main()
