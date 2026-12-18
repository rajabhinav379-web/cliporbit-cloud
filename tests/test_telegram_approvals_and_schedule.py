import base64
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

import engine.dispatch_workflows as dispatch_wf
import engine.publish as publish
import engine.record_approvals as record_approvals
import engine.send_telegram_review as tg_review
import engine.sync_telegram_approvals as tg_sync


class TelegramInlineAndApprovalSyncTests(unittest.TestCase):
    def test_build_approval_markup_within_telegram_64_byte_limit(self):
        markup = tg_sync.build_approval_markup if hasattr(tg_sync, "build_approval_markup") else tg_review.build_approval_markup("48315898189", "CO-FIRST-PRESS-008")
        buttons = markup["inline_keyboard"][0]
        self.assertEqual(len(buttons), 2)
        for btn in buttons:
            self.assertLessEqual(len(btn["callback_data"].encode("utf-8")), 64)
        self.assertEqual(buttons[0]["callback_data"], "ap|48315898189|CO-FIRST-PRESS-008")
        self.assertEqual(buttons[1]["callback_data"], "rj|48315898189|CO-FIRST-PRESS-008")

    def test_send_clip_attaches_inline_markup_to_send_video(self):
        with tempfile.TemporaryDirectory() as td:
            pkg = Path(td) / "pkg"
            (pkg / "videos").mkdir(parents=True)
            (pkg / "videos" / "CO-FIRST-PRESS-008.mp4").write_bytes(b"video")
            manifest = {
                "campaign_id": "first-press",
                "source_run_id": "48315898189",
                "failed_count": 0,
                "clips": [{"candidate_id": "CO-FIRST-PRESS-008", "video_path": "videos/CO-FIRST-PRESS-008.mp4"}],
            }
            (pkg / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

            calls = []

            def fake_tg(token, method, fields, **kwargs):
                calls.append((method, fields))
                return {"ok": True}

            env = {"TELEGRAM_BOT_TOKEN": "123:SECRET", "TELEGRAM_CHAT_ID": "-100999"}
            stdout = io.StringIO()
            with patch.dict(os.environ, env, clear=True), patch.object(
                tg_review, "telegram_request", side_effect=fake_tg
            ), redirect_stdout(stdout):
                res = tg_review.send_package_to_telegram(pkg)

            self.assertEqual(res["status"], "sent")
            self.assertEqual(calls[1][0], "sendVideo")
            self.assertIn("reply_markup", calls[1][1])
            self.assertEqual(
                calls[1][1]["reply_markup"]["inline_keyboard"][0][0]["callback_data"],
                "ap|48315898189|CO-FIRST-PRESS-008",
            )

    def test_parse_telegram_update_validates_chat_run_and_candidate(self):
        valid = {"CO-FIRST-PRESS-007", "CO-FIRST-PRESS-008"}
        cb_ok = {
            "update_id": 10,
            "callback_query": {
                "id": "cb_1",
                "data": "ap|48315898189|CO-FIRST-PRESS-008",
                "message": {"chat": {"id": -100999}},
            },
        }
        self.assertEqual(
            tg_sync.parse_telegram_update(cb_ok, "-100999", "48315898189", valid),
            ("CO-FIRST-PRESS-008", "approved", "Approved via Telegram button", "cb_1"),
        )
        # Wrong chat ID rejected
        self.assertIsNone(tg_sync.parse_telegram_update(cb_ok, "-100111", "48315898189", valid))
        # Wrong run ID rejected
        self.assertIsNone(tg_sync.parse_telegram_update(cb_ok, "-100999", "999999", valid))
        # Text command supported
        msg_ok = {
            "update_id": 11,
            "message": {"chat": {"id": -100999}, "text": "/approve CO-FIRST-PRESS-007 looks good"},
        }
        self.assertEqual(
            tg_sync.parse_telegram_update(msg_ok, "-100999", "48315898189", valid),
            ("CO-FIRST-PRESS-007", "approved", "looks good", None),
        )

    def test_sync_approvals_records_decisions_and_acks_telegram(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            manifest_path = root / "manifest.json"
            approvals_path = root / "approvals.json"
            manifest_path.write_text(
                json.dumps(
                    {
                        "campaign_id": "first-press",
                        "source_run_id": "48315898189",
                        "clips": [{"candidate_id": "CO-FIRST-PRESS-008"}],
                    }
                ),
                encoding="utf-8",
            )
            approvals_path.write_text(
                json.dumps({"schema_version": 1, "campaign_id": "first-press", "decisions": {}}),
                encoding="utf-8",
            )

            tg_calls = []

            def fake_tg(token, method, fields, **kwargs):
                tg_calls.append((method, fields))
                if method == "getUpdates" and "offset" not in fields:
                    return {
                        "ok": True,
                        "result": [
                            {
                                "update_id": 501,
                                "callback_query": {
                                    "id": "cb_501",
                                    "data": "ap|48315898189|CO-FIRST-PRESS-008",
                                    "message": {"chat": {"id": -100999}},
                                },
                            }
                        ],
                    }
                return {"ok": True}

            env = {"TELEGRAM_BOT_TOKEN": "123:TG_TOK", "TELEGRAM_CHAT_ID": "-100999"}
            stdout = io.StringIO()
            with patch.dict(os.environ, env, clear=True), patch.object(
                tg_sync, "telegram_request", side_effect=fake_tg
            ), redirect_stdout(stdout):
                res = tg_sync.sync_approvals(
                    campaign_id="first-press",
                    manifest_path=manifest_path,
                    approvals_path=approvals_path,
                    reviewer="rajabhinav379-web",
                )

            self.assertEqual(res["status"], "recorded")
            saved = json.loads(approvals_path.read_text(encoding="utf-8"))
            entry = saved["decisions"]["CO-FIRST-PRESS-008"]
            self.assertEqual(entry["candidate_id"], "CO-FIRST-PRESS-008")
            self.assertEqual(entry["campaign_id"], "first-press")
            self.assertEqual(entry["run_id"], "48315898189")
            self.assertEqual(entry["decision"], "approved")
            self.assertEqual(entry["source_run_id"], "48315898189")
            self.assertTrue(entry["timestamp"])
            self.assertEqual(saved["decisions_by_run"]["48315898189"]["CO-FIRST-PRESS-008"], entry)
            methods = [m for m, _ in tg_calls]
            self.assertEqual(methods, ["getUpdates", "answerCallbackQuery", "getUpdates", "sendMessage"])
            self.assertEqual(tg_calls[2][1]["offset"], 502)
            self.assertIn("48315898189", tg_calls[3][1]["text"])
            self.assertIn("CO-FIRST-PRESS-008", tg_calls[3][1]["text"])
            self.assertIn("approved", tg_calls[3][1]["text"])

    def test_find_latest_review_package_run_id_and_plan_pending_uploads(self):
        def fake_gh_api(url, token, method="GET", payload=None):
            if "/actions/runs?" in url:
                return {"workflow_runs": [{"id": 100}, {"id": 200}]}
            if "/actions/artifacts?" in url:
                return {
                    "artifacts": [
                        {"name": "cliporbit-review-package-300", "expired": False, "created_at": "2026-12-09T12:00:00Z"},
                        {"name": "cliporbit-review-package-200", "expired": False, "created_at": "2026-12-09T11:00:00Z"},
                        {"name": "cliporbit-review-package-100", "expired": True, "created_at": "2026-12-09T10:00:00Z"},
                    ]
                }
            raise AssertionError(url)

        with patch.object(tg_sync, "_gh_api", side_effect=fake_gh_api):
            self.assertEqual(tg_sync.find_latest_review_package_run_id("owner/repo", "tok"), "200")

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            campaign_path = root / "campaign.yaml"
            manifest_path = root / "manifest.json"
            approvals_path = root / "approvals.json"
            publishing_path = root / "publishing.json"

            campaign_path.write_text("placeholder", encoding="utf-8")
            manifest_path.write_text(
                json.dumps(
                    {
                        "source_run_id": "48315898189",
                        "clips": [
                            {"candidate_id": "CO-FIRST-PRESS-007"},
                            {"candidate_id": "CO-FIRST-PRESS-008"},
                        ],
                    }
                ),
                encoding="utf-8",
            )
            approvals_path.write_text(
                json.dumps(
                    {
                        "decisions": {
                            "CO-FIRST-PRESS-007": {
                                "decision": "approved",
                                "source_run_id": "48315898189",
                                "reviewer": "owner",
                                "reviewed_at": "2026-12-09T14:00:00Z",
                            },
                            "CO-FIRST-PRESS-008": {
                                "decision": "approved",
                                "source_run_id": "48315898189",
                                "reviewer": "owner",
                                "reviewed_at": "2026-12-09T14:00:00Z",
                            },
                        }
                    }
                ),
                encoding="utf-8",
            )
            publishing_path.write_text(
                json.dumps(
                    {
                        "uploads": {
                            "CO-FIRST-PRESS-007:youtube": {"status": "published"},
                        }
                    }
                ),
                encoding="utf-8",
            )
            fake_yaml = types.SimpleNamespace(
                safe_load=lambda _: {
                    "publishing": {
                        "destinations": {
                            "youtube": {"enabled": True},
                            "instagram": {"enabled": True},
                            "facebook": {"enabled": False},
                        }
                    }
                }
            )
            with patch.dict(sys.modules, {"yaml": fake_yaml}):
                plan = tg_sync.plan_pending_uploads(
                    campaign_path=campaign_path,
                    manifest_path=manifest_path,
                    approvals_path=approvals_path,
                    publishing_path=publishing_path,
                )

            self.assertEqual(plan["youtube"], ["CO-FIRST-PRESS-008"])
            self.assertEqual(plan["instagram"], ["CO-FIRST-PRESS-007", "CO-FIRST-PRESS-008"])

    def test_sync_approvals_records_other_valid_campaign_runs_and_acks_unknowns(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            manifest_path = root / "manifest.json"
            approvals_path = root / "approvals.json"
            manifest_path.write_text(
                json.dumps(
                    {
                        "campaign_id": "santa-cruz",
                        "source_run_id": "48740495688",
                        "clips": [{"candidate_id": "CO-SANTA-CRUZ-001"}],
                    }
                ),
                encoding="utf-8",
            )
            approvals_path.write_text(
                json.dumps({"schema_version": 1, "campaign_id": "santa-cruz", "decisions": {}}),
                encoding="utf-8",
            )

            tg_calls = []

            def fake_tg(token, method, fields, **kwargs):
                tg_calls.append((method, fields))
                if method == "getUpdates" and "offset" not in fields:
                    return {
                        "ok": True,
                        "result": [
                            {
                                "update_id": 601,
                                "callback_query": {
                                    "id": "cb_other_run",
                                    "data": "ap|48586729176|CO-SANTA-CRUZ-001",
                                    "message": {"chat": {"id": -100999}},
                                },
                            },
                            {
                                "update_id": 602,
                                "callback_query": {
                                    "id": "cb_unknown_cid",
                                    "data": "ap|48740495688|CO-SANTA-CRUZ-999",
                                    "message": {"chat": {"id": -100999}},
                                },
                            },
                            {
                                "update_id": 603,
                                "callback_query": {
                                    "id": "cb_other_campaign",
                                    "data": "ap|48586729176|CO-FIRST-PRESS-008",
                                    "message": {"chat": {"id": -100999}},
                                },
                            },
                        ],
                    }
                return {"ok": True}

            env = {"TELEGRAM_BOT_TOKEN": "123:TG_TOK", "TELEGRAM_CHAT_ID": "-100999"}
            stdout = io.StringIO()
            with patch.dict(os.environ, env, clear=True), patch.object(
                tg_sync, "telegram_request", side_effect=fake_tg
            ), redirect_stdout(stdout):
                res = tg_sync.sync_approvals(
                    campaign_id="santa-cruz",
                    manifest_path=manifest_path,
                    approvals_path=approvals_path,
                )

            self.assertEqual(res["status"], "recorded")
            acks = [fields for method, fields in tg_calls if method == "answerCallbackQuery"]
            self.assertEqual(
                [a["callback_query_id"] for a in acks],
                ["cb_other_run", "cb_unknown_cid", "cb_other_campaign"],
            )
            saved = json.loads(approvals_path.read_text(encoding="utf-8"))
            self.assertIn("CO-SANTA-CRUZ-001", saved["decisions_by_run"]["48586729176"])
            self.assertEqual(saved["decisions_by_run"]["48586729176"]["CO-SANTA-CRUZ-001"]["run_id"], "48586729176")
            self.assertEqual(saved["decisions"]["CO-SANTA-CRUZ-001"]["decision"], "approved")
            self.assertNotIn("CO-SANTA-CRUZ-999", saved["decisions"])
            self.assertNotIn("CO-FIRST-PRESS-008", saved["decisions"])

    def test_sync_approvals_acks_before_github_write_handles_query_too_old_and_filters_expired_run(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            manifest_path = root / "manifest.json"
            approvals_path = root / "approvals.json"
            manifest_path.write_text(
                json.dumps(
                    {
                        "campaign_id": "santa-cruz",
                        "source_run_id": "48740495688",
                        "clips": [
                            {"candidate_id": "CO-SANTA-CRUZ-001"},
                            {"candidate_id": "CO-SANTA-CRUZ-002"},
                        ],
                    }
                ),
                encoding="utf-8",
            )

            events = []

            def fake_tg(token, method, fields, **kwargs):
                events.append((f"tg:{method}", fields))
                if method == "getUpdates" and "offset" not in fields:
                    return {
                        "ok": True,
                        "result": [
                            {
                                "update_id": 650,
                                "callback_query": {
                                    "id": "cb_expired_run",
                                    "data": "ap|48000000000|CO-SANTA-CRUZ-002",
                                    "message": {"chat": {"id": -100999}},
                                },
                            },
                            {
                                "update_id": 651,
                                "callback_query": {
                                    "id": "cb_old_tap",
                                    "data": "ap|48740495688|CO-SANTA-CRUZ-001",
                                    "message": {"chat": {"id": -100999}},
                                },
                            },
                        ],
                    }
                if method == "answerCallbackQuery" and fields.get("callback_query_id") == "cb_old_tap":
                    raise RuntimeError(
                        "Telegram HTTP 400: Bad Request: query is too old and response timeout expired or query ID is invalid"
                    )
                return {"ok": True}

            def fake_gh_api(url, token, method="GET", payload=None):
                events.append((f"gh:{method}", url))
                if "/actions/artifacts" in url:
                    return {
                        "artifacts": [
                            {"name": "cliporbit-review-package-48740495688", "expired": False},
                            {"name": "cliporbit-review-package-48000000000", "expired": True},
                        ]
                    }
                if method == "GET":
                    remote = {"schema_version": 1, "campaign_id": "santa-cruz", "decisions": {}, "decisions_by_run": {}}
                    return {
                        "sha": "sha_1",
                        "content": base64.b64encode(json.dumps(remote).encode("utf-8")).decode("ascii"),
                    }
                if method == "PUT":
                    return {"commit": {"sha": "commit_ok"}}
                raise AssertionError(method)

            env = {"TELEGRAM_BOT_TOKEN": "123:TG_TOK", "TELEGRAM_CHAT_ID": "-100999"}
            stdout = io.StringIO()
            with patch.dict(os.environ, env, clear=True), patch.object(
                tg_sync, "telegram_request", side_effect=fake_tg
            ), patch.object(tg_sync, "_gh_api", side_effect=fake_gh_api), redirect_stdout(stdout):
                res = tg_sync.sync_approvals(
                    campaign_id="santa-cruz",
                    manifest_path=manifest_path,
                    approvals_path=approvals_path,
                    github_token="ghp_tok",
                    github_repo="owner/repo",
                )

            self.assertEqual(res["status"], "recorded")
            self.assertEqual([r["candidate_id"] for r in res["recorded"]], ["CO-SANTA-CRUZ-001"])
            saved = json.loads(approvals_path.read_text(encoding="utf-8"))
            self.assertIn("CO-SANTA-CRUZ-001", saved["decisions_by_run"]["48740495688"])
            self.assertNotIn("48000000000", saved["decisions_by_run"])

            # Verify answerCallbackQuery runs BEFORE GitHub Contents PUT and getUpdates offset ack
            op_names = [name for name, _ in events]
            first_ack_idx = op_names.index("tg:answerCallbackQuery")
            gh_put_idx = op_names.index("gh:PUT")
            offset_ack_idx = max(i for i, n in enumerate(op_names) if n == "tg:getUpdates")
            self.assertLess(first_ack_idx, gh_put_idx)
            self.assertLess(gh_put_idx, offset_ack_idx)
            self.assertIn("already expired before ack", stdout.getvalue())

    def test_sync_approvals_multi_run_same_candidate_batch_preserves_both_runs(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            manifest_path = root / "manifest.json"
            approvals_path = root / "approvals.json"
            manifest_path.write_text(
                json.dumps(
                    {
                        "campaign_id": "santa-cruz",
                        "source_run_id": "48740495688",
                        "clips": [{"candidate_id": "CO-SANTA-CRUZ-001"}],
                    }
                ),
                encoding="utf-8",
            )

            def fake_tg(token, method, fields, **kwargs):
                if method == "getUpdates" and "offset" not in fields:
                    return {
                        "ok": True,
                        "result": [
                            {
                                "update_id": 701,
                                "callback_query": {
                                    "id": "cb_run1",
                                    "data": "ap|48586729176|CO-SANTA-CRUZ-001",
                                    "message": {"chat": {"id": -100999}},
                                },
                            },
                            {
                                "update_id": 702,
                                "callback_query": {
                                    "id": "cb_run2",
                                    "data": "rj|48740495688|CO-SANTA-CRUZ-001",
                                    "message": {"chat": {"id": -100999}},
                                },
                            },
                        ],
                    }
                return {"ok": True}

            env = {"TELEGRAM_BOT_TOKEN": "123:TG_TOK", "TELEGRAM_CHAT_ID": "-100999"}
            stdout = io.StringIO()
            with patch.dict(os.environ, env, clear=True), patch.object(
                tg_sync, "telegram_request", side_effect=fake_tg
            ), redirect_stdout(stdout):
                res = tg_sync.sync_approvals(
                    campaign_id="santa-cruz",
                    manifest_path=manifest_path,
                    approvals_path=approvals_path,
                )

            self.assertEqual(res["status"], "recorded")
            self.assertEqual(len(res["recorded"]), 2)
            saved = json.loads(approvals_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["decisions_by_run"]["48586729176"]["CO-SANTA-CRUZ-001"]["decision"], "approved")
            self.assertEqual(saved["decisions_by_run"]["48740495688"]["CO-SANTA-CRUZ-001"]["decision"], "rejected")
            self.assertEqual(saved["decisions"]["CO-SANTA-CRUZ-001"]["run_id"], "48740495688")

    def test_sync_approvals_retries_409_conflict_and_preserves_multi_run_approvals(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            manifest_path = root / "manifest.json"
            approvals_path = root / "approvals.json"
            manifest_path.write_text(
                json.dumps(
                    {
                        "campaign_id": "santa-cruz",
                        "source_run_id": "48740495688",
                        "clips": [
                            {"candidate_id": "CO-SANTA-CRUZ-001"},
                            {"candidate_id": "CO-SANTA-CRUZ-002"},
                        ],
                    }
                ),
                encoding="utf-8",
            )

            old_run_entry = {
                "candidate_id": "CO-SANTA-CRUZ-001",
                "campaign_id": "santa-cruz",
                "run_id": "48586729176",
                "source_run_id": "48586729176",
                "decision": "approved",
                "reviewer": "owner",
                "timestamp": "2026-12-10T10:00:00+00:00",
                "reviewed_at": "2026-12-10T10:00:00+00:00",
            }
            concurrent_entry = {
                "candidate_id": "CO-SANTA-CRUZ-002",
                "campaign_id": "santa-cruz",
                "run_id": "48740495688",
                "source_run_id": "48740495688",
                "decision": "approved",
                "reviewer": "owner",
                "timestamp": "2026-12-11T10:00:00+00:00",
                "reviewed_at": "2026-12-11T10:00:00+00:00",
            }
            remote_state_1 = {
                "schema_version": 1,
                "campaign_id": "santa-cruz",
                "decisions": {"CO-SANTA-CRUZ-001": old_run_entry},
                "decisions_by_run": {"48586729176": {"CO-SANTA-CRUZ-001": old_run_entry}},
            }
            remote_state_2 = {
                "schema_version": 1,
                "campaign_id": "santa-cruz",
                "decisions": {
                    "CO-SANTA-CRUZ-001": old_run_entry,
                    "CO-SANTA-CRUZ-002": concurrent_entry,
                },
                "decisions_by_run": {
                    "48586729176": {"CO-SANTA-CRUZ-001": old_run_entry},
                    "48740495688": {"CO-SANTA-CRUZ-002": concurrent_entry},
                },
            }

            gh_state = {"gets": 0, "puts": 0, "pushed": None}

            def fake_gh_api(url, token, method="GET", payload=None):
                if method == "GET":
                    gh_state["gets"] += 1
                    snap = remote_state_1 if gh_state["gets"] == 1 else remote_state_2
                    return {
                        "sha": f"sha_{gh_state['gets']}",
                        "content": base64.b64encode(json.dumps(snap).encode("utf-8")).decode("ascii"),
                    }
                if method == "PUT":
                    gh_state["puts"] += 1
                    if gh_state["puts"] == 1:
                        raise tg_sync.GitHubAPIError(409, "conflict")
                    gh_state["pushed"] = json.loads(base64.b64decode(payload["content"]).decode("utf-8"))
                    return {"commit": {"sha": "abc123"}}
                raise AssertionError(method)

            def fake_tg(token, method, fields, **kwargs):
                if method == "getUpdates" and "offset" not in fields:
                    return {
                        "ok": True,
                        "result": [
                            {
                                "update_id": 701,
                                "callback_query": {
                                    "id": "cb_701",
                                    "data": "ap|48740495688|CO-SANTA-CRUZ-001",
                                    "message": {"chat": {"id": -100999}},
                                },
                            }
                        ],
                    }
                return {"ok": True}

            env = {
                "TELEGRAM_BOT_TOKEN": "123:TG_TOK",
                "TELEGRAM_CHAT_ID": "-100999",
            }
            stdout = io.StringIO()
            with patch.dict(os.environ, env, clear=True), patch.object(
                tg_sync, "telegram_request", side_effect=fake_tg
            ), patch.object(tg_sync, "_gh_api", side_effect=fake_gh_api), patch.object(
                tg_sync.time, "sleep"
            ), redirect_stdout(stdout):
                res = tg_sync.sync_approvals(
                    campaign_id="santa-cruz",
                    manifest_path=manifest_path,
                    approvals_path=approvals_path,
                    github_token="ghp_test",
                    github_repo="owner/repo",
                )

            self.assertEqual(res["status"], "recorded")
            self.assertEqual(gh_state["puts"], 2)
            pushed = gh_state["pushed"]
            self.assertIn("CO-SANTA-CRUZ-001", pushed["decisions_by_run"]["48586729176"])
            self.assertIn("CO-SANTA-CRUZ-001", pushed["decisions_by_run"]["48740495688"])
            self.assertIn("CO-SANTA-CRUZ-002", pushed["decisions_by_run"]["48740495688"])
            self.assertEqual(pushed["decisions"]["CO-SANTA-CRUZ-001"]["run_id"], "48740495688")

    def test_reapproved_candidate_across_runs_passes_publish_dry_run_and_plan(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            campaign_path = root / "campaign.yaml"
            eligibility_path = root / "eligibility.json"
            approvals_path = root / "approvals.json"
            publishing_path = root / "publishing.json"
            pkg_dir = root / "pkg"
            (pkg_dir / "videos").mkdir(parents=True)
            (pkg_dir / "videos" / "CO-SANTA-CRUZ-001.mp4").write_bytes(b"mp4")
            manifest_path = pkg_dir / "manifest.json"
            report_path = root / "report.json"

            campaign_data = {
                "campaign": {"id": "santa-cruz"},
                "output": {"min_duration_seconds": 15, "max_duration_seconds": 60},
                "submission": {"method_confirmed": True},
                "caption": {
                    "episode_cta_text": "Bio link",
                    "advertising_disclosure_text": "Ad",
                    "client_tags_required": False,
                },
                "publishing": {
                    "enabled": True,
                    "destinations": {
                        "youtube": {"enabled": True, "publisher_channel_id": "UC123"},
                        "instagram": {"enabled": False},
                    },
                },
            }
            campaign_path.write_text("placeholder", encoding="utf-8")
            eligibility_path.write_text(
                json.dumps(
                    {
                        "verified": True,
                        "tier1_audience_percent": 90,
                        "engagement_percent": 5,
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
            approvals_path.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "campaign_id": "santa-cruz",
                        "decisions": {
                            "CO-SANTA-CRUZ-001": {
                                "candidate_id": "CO-SANTA-CRUZ-001",
                                "decision": "approved",
                                "source_run_id": "48586729176",
                                "reviewer": "owner",
                                "reviewed_at": "2026-12-10T10:00:00Z",
                            }
                        },
                        "decisions_by_run": {
                            "48586729176": {
                                "CO-SANTA-CRUZ-001": {
                                    "candidate_id": "CO-SANTA-CRUZ-001",
                                    "decision": "approved",
                                    "source_run_id": "48586729176",
                                    "reviewer": "owner",
                                    "reviewed_at": "2026-12-10T10:00:00Z",
                                }
                            },
                            "48740495688": {
                                "CO-SANTA-CRUZ-001": {
                                    "candidate_id": "CO-SANTA-CRUZ-001",
                                    "campaign_id": "santa-cruz",
                                    "run_id": "48740495688",
                                    "decision": "approved",
                                    "reviewer": "owner",
                                    "timestamp": "2026-12-11T10:00:00Z",
                                }
                            },
                        },
                    }
                ),
                encoding="utf-8",
            )
            publishing_path.write_text(json.dumps({"uploads": {}}), encoding="utf-8")
            manifest_path.write_text(
                json.dumps(
                    {
                        "campaign_id": "santa-cruz",
                        "source_run_id": "48740495688",
                        "clips": [
                            {
                                "candidate_id": "CO-SANTA-CRUZ-001",
                                "title": "Santa Cruz explains magnesium",
                                "hook_idea": "Santa Cruz explains magnesium",
                                "transcript_excerpt": "Magnesium glycinate helps sleep",
                                "video_path": "videos/CO-SANTA-CRUZ-001.mp4",
                                "source_video_id": "GayOgc2OYbw",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )

            fake_yaml = types.SimpleNamespace(safe_load=lambda _: campaign_data)
            with patch.dict(sys.modules, {"yaml": fake_yaml}):
                plan = tg_sync.plan_pending_uploads(
                    campaign_path=campaign_path,
                    manifest_path=manifest_path,
                    approvals_path=approvals_path,
                    publishing_path=publishing_path,
                    platforms=["youtube"],
                )
                self.assertEqual(plan["youtube"], ["CO-SANTA-CRUZ-001"])

                stdout = io.StringIO()
                fake_probe = {"width": 1080, "height": 1920, "audio": True, "duration": 24.0}
                with patch.object(publish, "ffprobe", return_value=fake_probe), patch.object(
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
                        str(pkg_dir),
                        "--candidate-ids",
                        "CO-SANTA-CRUZ-001",
                        "--source-run-id",
                        "48740495688",
                        "--platforms",
                        "youtube",
                        "--report",
                        str(report_path),
                    ],
                ), redirect_stdout(stdout):
                    rc = publish.main()

            self.assertEqual(rc, 0)
            rep = json.loads(report_path.read_text(encoding="utf-8"))
            self.assertEqual(rep["issues"], [])
            self.assertEqual(rep["status"], "DRY_RUN_READY")

    def test_record_approvals_retries_409_and_writes_run_scoped_metadata(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            payload_path = root / "payload.json"
            manifest_path = root / "manifest.json"
            payload_path.write_text(
                json.dumps(
                    {
                        "campaign_id": "santa-cruz",
                        "source_run_id": "48740495688",
                        "decisions": [{"candidate_id": "CO-SANTA-CRUZ-001", "decision": "approved", "notes": "ok"}],
                    }
                ),
                encoding="utf-8",
            )
            manifest_path.write_text(
                json.dumps(
                    {
                        "campaign_id": "santa-cruz",
                        "source_run_id": "48740495688",
                        "clips": [{"candidate_id": "CO-SANTA-CRUZ-001"}],
                    }
                ),
                encoding="utf-8",
            )

            puts = {"count": 0, "pushed": None}

            def fake_api(url, token, method="GET", payload=None):
                if method == "GET":
                    remote = {
                        "schema_version": 1,
                        "campaign_id": "santa-cruz",
                        "decisions": {},
                        "decisions_by_run": {},
                    }
                    return {
                        "sha": f"sha_{puts['count']}",
                        "content": base64.b64encode(json.dumps(remote).encode("utf-8")).decode("ascii"),
                    }
                if method == "PUT":
                    puts["count"] += 1
                    if puts["count"] == 1:
                        raise record_approvals.GitHubAPIError(409, "conflict")
                    puts["pushed"] = json.loads(base64.b64decode(payload["content"]).decode("utf-8"))
                    return {"commit": {"sha": "commit123"}}
                raise AssertionError(method)

            env = {
                "GITHUB_TOKEN": "ghp_tok",
                "GITHUB_REPOSITORY": "owner/repo",
                "GITHUB_ACTOR": "owner",
            }
            stdout = io.StringIO()
            with patch.dict(os.environ, env, clear=True), patch.object(
                record_approvals, "api", side_effect=fake_api
            ), patch.object(record_approvals.time, "sleep"), patch.object(
                sys,
                "argv",
                ["record_approvals.py", "--payload", str(payload_path), "--manifest", str(manifest_path)],
            ), redirect_stdout(stdout):
                rc = record_approvals.main()

            self.assertEqual(rc, 0)
            self.assertEqual(puts["count"], 2)
            entry = puts["pushed"]["decisions_by_run"]["48740495688"]["CO-SANTA-CRUZ-001"]
            self.assertEqual(entry["campaign_id"], "santa-cruz")
            self.assertEqual(entry["run_id"], "48740495688")
            self.assertTrue(entry["timestamp"])

    def test_plan_pending_uploads_allows_new_run_with_prior_published_candidate_ids_and_blocks_same_run(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            campaign_path = root / "campaign.yaml"
            manifest_path = root / "manifest.json"
            approvals_path = root / "approvals.json"
            publishing_path = root / "publishing.json"

            campaign_path.write_text("placeholder", encoding="utf-8")
            cids = ["CO-SANTA-CRUZ-001", "CO-SANTA-CRUZ-003", "CO-SANTA-CRUZ-004", "CO-SANTA-CRUZ-005"]
            manifest_path.write_text(
                json.dumps(
                    {
                        "campaign_id": "santa-cruz",
                        "source_run_id": "50127113647",
                        "clips": [{"candidate_id": c} for c in cids],
                    }
                ),
                encoding="utf-8",
            )
            approvals_path.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "campaign_id": "santa-cruz",
                        "decisions": {},
                        "decisions_by_run": {
                            "48586729176": {
                                "CO-SANTA-CRUZ-001": {
                                    "decision": "approved",
                                    "source_run_id": "48586729176",
                                    "reviewer": "owner",
                                    "reviewed_at": "2026-12-10T16:45:00Z",
                                }
                            },
                            "50127113647": {
                                c: {
                                    "candidate_id": c,
                                    "campaign_id": "santa-cruz",
                                    "run_id": "50127113647",
                                    "source_run_id": "50127113647",
                                    "decision": "approved",
                                    "reviewer": "owner",
                                    "timestamp": "2026-12-17T20:05:47Z",
                                }
                                for c in cids
                            },
                        },
                    }
                ),
                encoding="utf-8",
            )
            publishing_path.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "campaign_id": "santa-cruz",
                        "uploads": {
                            "CO-SANTA-CRUZ-001:youtube": {"status": "published", "source_run_id": "48586729176"},
                            "CO-SANTA-CRUZ-003:instagram": {"status": "published", "source_run_id": "48586729176"},
                            "CO-SANTA-CRUZ-004:youtube": {"status": "published", "source_run_id": "48740495688"},
                            "CO-SANTA-CRUZ-005:youtube": {"status": "published", "source_run_id": "49075762274"},
                            "50127113647:CO-SANTA-CRUZ-001:instagram": {
                                "status": "published",
                                "source_run_id": "50127113647",
                            },
                            "50127113647:CO-SANTA-CRUZ-005:youtube": {
                                "status": "unknown_manual_review",
                                "source_run_id": "50127113647",
                            },
                        },
                    }
                ),
                encoding="utf-8",
            )

            fake_yaml = types.SimpleNamespace(
                safe_load=lambda _: {
                    "publishing": {
                        "destinations": {
                            "youtube": {"enabled": True},
                            "instagram": {"enabled": True},
                            "facebook": {"enabled": False},
                        }
                    }
                }
            )
            with patch.dict(sys.modules, {"yaml": fake_yaml}):
                plan = tg_sync.plan_pending_uploads(
                    campaign_path=campaign_path,
                    manifest_path=manifest_path,
                    approvals_path=approvals_path,
                    publishing_path=publishing_path,
                )
                self.assertEqual(plan["youtube"], ["CO-SANTA-CRUZ-001", "CO-SANTA-CRUZ-003", "CO-SANTA-CRUZ-004"])
                self.assertEqual(plan["instagram"], ["CO-SANTA-CRUZ-003", "CO-SANTA-CRUZ-004", "CO-SANTA-CRUZ-005"])

                # Same source_run_id as legacy entry remains blocked from re-planning
                manifest_old = root / "manifest-old.json"
                manifest_old.write_text(
                    json.dumps(
                        {
                            "campaign_id": "santa-cruz",
                            "source_run_id": "48586729176",
                            "clips": [{"candidate_id": "CO-SANTA-CRUZ-001"}],
                        }
                    ),
                    encoding="utf-8",
                )
                old_plan = tg_sync.plan_pending_uploads(
                    campaign_path=campaign_path,
                    manifest_path=manifest_old,
                    approvals_path=approvals_path,
                    publishing_path=publishing_path,
                )
                self.assertNotIn("CO-SANTA-CRUZ-001", old_plan.get("youtube", []))
                self.assertEqual(old_plan["instagram"], ["CO-SANTA-CRUZ-001"])

    def test_publish_main_live_writes_run_scoped_ledger_and_blocks_duplicate_same_run(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            campaign_path = root / "campaign.yaml"
            eligibility_path = root / "eligibility.json"
            approvals_path = root / "approvals.json"
            pkg_dir = root / "pkg"
            (pkg_dir / "videos").mkdir(parents=True)
            (pkg_dir / "videos" / "CO-SANTA-CRUZ-001.mp4").write_bytes(b"mp4")
            manifest_path = pkg_dir / "manifest.json"
            report_path = root / "report.json"

            campaign_data = {
                "campaign": {"id": "santa-cruz"},
                "output": {"min_duration_seconds": 15, "max_duration_seconds": 60},
                "submission": {"method_confirmed": True},
                "caption": {
                    "episode_cta_text": "Link in bio.",
                    "advertising_disclosure_text": "#ad",
                    "client_tags_required": False,
                },
                "publishing": {
                    "enabled": True,
                    "destinations": {
                        "youtube": {"enabled": True, "publisher_channel_id": "UC123"},
                        "instagram": {"enabled": False},
                    },
                },
            }
            campaign_path.write_text("placeholder", encoding="utf-8")
            eligibility_path.write_text(
                json.dumps(
                    {
                        "verified": True,
                        "tier1_audience_percent": 90,
                        "engagement_percent": 5,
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
            approvals_path.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "campaign_id": "santa-cruz",
                        "decisions": {},
                        "decisions_by_run": {
                            "50127113647": {
                                "CO-SANTA-CRUZ-001": {
                                    "candidate_id": "CO-SANTA-CRUZ-001",
                                    "campaign_id": "santa-cruz",
                                    "run_id": "50127113647",
                                    "source_run_id": "50127113647",
                                    "decision": "approved",
                                    "reviewer": "owner",
                                    "timestamp": "2026-12-17T20:05:47Z",
                                }
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )
            manifest_path.write_text(
                json.dumps(
                    {
                        "campaign_id": "santa-cruz",
                        "source_run_id": "50127113647",
                        "clips": [
                            {
                                "candidate_id": "CO-SANTA-CRUZ-001",
                                "title": "Santa Cruz explains electrolytes",
                                "hook_idea": "Santa Cruz explains electrolytes",
                                "transcript_excerpt": "Clean electrolytes help hydration",
                                "video_path": "videos/CO-SANTA-CRUZ-001.mp4",
                                "source_video_id": "GayOgc2OYbw",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )

            ledger_state = {
                "schema_version": 1,
                "campaign_id": "santa-cruz",
                "uploads": {
                    "CO-SANTA-CRUZ-001:youtube": {
                        "status": "published",
                        "candidate_id": "CO-SANTA-CRUZ-001",
                        "platform": "youtube",
                        "source_run_id": "48586729176",
                        "result": {"video_id": "old_vid"},
                    }
                },
            }

            def fake_load_ledger(repo, token, cid):
                return json.loads(json.dumps(ledger_state)), "sha1", "url"

            def fake_save_ledger(ledger, token, url, sha):
                ledger_state.clear()
                ledger_state.update(json.loads(json.dumps(ledger)))
                return "sha2"

            fake_yaml = types.SimpleNamespace(safe_load=lambda _: campaign_data)
            env = {
                "GITHUB_TOKEN": "ghp_tok",
                "GITHUB_REPOSITORY": "owner/repo",
                "GITHUB_ACTOR": "owner",
                "YOUTUBE_CLIENT_ID": "yt_id",
                "YOUTUBE_CLIENT_SECRET": "yt_sec",
                "YOUTUBE_REFRESH_TOKEN": "yt_ref",
            }
            yt_calls = []

            def fake_upload_yt(video, title, description, campaign):
                yt_calls.append(title)
                return {"video_id": "new_vid_50127113647", "status": "uploaded"}

            stdout = io.StringIO()
            argv = [
                "publish.py",
                "--campaign", str(campaign_path),
                "--eligibility", str(eligibility_path),
                "--approvals", str(approvals_path),
                "--package", str(pkg_dir),
                "--candidate-ids", "CO-SANTA-CRUZ-001",
                "--source-run-id", "50127113647",
                "--platforms", "youtube",
                "--publish-live",
                "--report", str(report_path),
            ]
            with patch.dict(os.environ, env, clear=True), patch.dict(
                sys.modules, {"yaml": fake_yaml}
            ), patch.object(
                publish, "ffprobe", return_value={"width": 1080, "height": 1920, "audio": True, "duration": 24.0}
            ), patch.object(
                publish, "load_ledger", side_effect=fake_load_ledger
            ), patch.object(
                publish, "save_ledger", side_effect=fake_save_ledger
            ), patch.object(
                publish, "upload_youtube", side_effect=fake_upload_yt
            ), patch.object(sys, "argv", argv), redirect_stdout(stdout):
                rc1 = publish.main()

            self.assertEqual(rc1, 0)
            self.assertEqual(len(yt_calls), 1)
            # Legacy run 48586729176 entry preserved untouched
            self.assertEqual(ledger_state["uploads"]["CO-SANTA-CRUZ-001:youtube"]["source_run_id"], "48586729176")
            self.assertEqual(
                ledger_state["uploads"]["50127113647:CO-SANTA-CRUZ-001:youtube"]["result"]["video_id"],
                "new_vid_50127113647",
            )
            self.assertEqual(
                ledger_state["uploads_by_run"]["50127113647"]["CO-SANTA-CRUZ-001:youtube"]["status"],
                "published",
            )

            # Re-running the exact same source_run_id MUST be blocked
            stdout2 = io.StringIO()
            with patch.dict(os.environ, env, clear=True), patch.dict(
                sys.modules, {"yaml": fake_yaml}
            ), patch.object(
                publish, "ffprobe", return_value={"width": 1080, "height": 1920, "audio": True, "duration": 24.0}
            ), patch.object(
                publish, "load_ledger", side_effect=fake_load_ledger
            ), patch.object(
                publish, "save_ledger", side_effect=fake_save_ledger
            ), patch.object(
                publish, "upload_youtube", side_effect=fake_upload_yt
            ), patch.object(sys, "argv", argv), redirect_stdout(stdout2):
                rc2 = publish.main()

            self.assertEqual(rc2, 2)
            self.assertEqual(len(yt_calls), 1)
            rep2 = json.loads(report_path.read_text(encoding="utf-8"))
            self.assertEqual(rep2["status"], "BLOCKED")
            self.assertTrue(any("50127113647:CO-SANTA-CRUZ-001:youtube" in msg for msg in rep2["issues"]))

    def test_sync_approvals_batch_idempotency_and_no_overwrite_on_replay(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            manifest_path = root / "manifest.json"
            approvals_path = root / "approvals.json"
            cids = ["CO-SANTA-CRUZ-001", "CO-SANTA-CRUZ-002", "CO-SANTA-CRUZ-003", "CO-SANTA-CRUZ-004"]
            manifest_path.write_text(
                json.dumps(
                    {
                        "campaign_id": "santa-cruz",
                        "source_run_id": "50127113647",
                        "clips": [{"candidate_id": c} for c in cids],
                    }
                ),
                encoding="utf-8",
            )
            approvals_path.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "campaign_id": "santa-cruz",
                        "decisions": {
                            "CO-SANTA-CRUZ-001": {
                                "candidate_id": "CO-SANTA-CRUZ-001",
                                "campaign_id": "santa-cruz",
                                "run_id": "50127113647",
                                "source_run_id": "50127113647",
                                "decision": "rejected",
                                "reviewer": "owner",
                                "timestamp": "2026-12-18T12:00:00Z",
                            }
                        },
                        "decisions_by_run": {
                            "50127113647": {
                                "CO-SANTA-CRUZ-001": {
                                    "candidate_id": "CO-SANTA-CRUZ-001",
                                    "campaign_id": "santa-cruz",
                                    "run_id": "50127113647",
                                    "source_run_id": "50127113647",
                                    "decision": "rejected",
                                    "reviewer": "owner",
                                    "timestamp": "2026-12-18T12:00:00Z",
                                }
                            }
                        },
                        "processed_callbacks": {
                            "-100999:101:cb_1": {
                                "candidate_id": "CO-SANTA-CRUZ-001",
                                "run_id": "50127113647",
                                "decision": "approved",
                                "recorded_at": "2026-12-18T11:55:00Z",
                            }
                        },
                    }
                ),
                encoding="utf-8",
            )

            tg_calls = []

            def fake_tg(token, method, fields, **kwargs):
                tg_calls.append((method, fields))
                if method == "getUpdates" and "offset" not in fields:
                    return {
                        "ok": True,
                        "result": [
                            {
                                "update_id": 801,
                                "callback_query": {
                                    "id": "cb_1",
                                    "data": "ap|50127113647|CO-SANTA-CRUZ-001",
                                    "message": {"chat": {"id": -100999}, "message_id": 101},
                                },
                            },
                            {
                                "update_id": 802,
                                "callback_query": {
                                    "id": "cb_2",
                                    "data": "ap|50127113647|CO-SANTA-CRUZ-002",
                                    "message": {"chat": {"id": -100999}, "message_id": 102},
                                },
                            },
                            {
                                "update_id": 803,
                                "callback_query": {
                                    "id": "cb_3",
                                    "data": "ap|50127113647|CO-SANTA-CRUZ-003",
                                    "message": {"chat": {"id": -100999}, "message_id": 103},
                                },
                            },
                            {
                                "update_id": 804,
                                "callback_query": {
                                    "id": "cb_4",
                                    "data": "rj|50127113647|CO-SANTA-CRUZ-004",
                                    "message": {"chat": {"id": -100999}, "message_id": 104},
                                },
                            },
                        ],
                    }
                return {"ok": True}

            env = {"TELEGRAM_BOT_TOKEN": "123:TG_TOK", "TELEGRAM_CHAT_ID": "-100999"}
            stdout = io.StringIO()
            with patch.dict(os.environ, env, clear=True), patch.object(
                tg_sync, "telegram_request", side_effect=fake_tg
            ), redirect_stdout(stdout):
                res = tg_sync.sync_approvals(
                    campaign_id="santa-cruz",
                    manifest_path=manifest_path,
                    approvals_path=approvals_path,
                )

            self.assertEqual(res["status"], "recorded")
            self.assertEqual([r["candidate_id"] for r in res["recorded"]], ["CO-SANTA-CRUZ-002", "CO-SANTA-CRUZ-003", "CO-SANTA-CRUZ-004"])
            saved = json.loads(approvals_path.read_text(encoding="utf-8"))
            # Replayed cb_1 MUST NOT overwrite newer rejected state
            self.assertEqual(saved["decisions_by_run"]["50127113647"]["CO-SANTA-CRUZ-001"]["decision"], "rejected")
            self.assertEqual(saved["decisions_by_run"]["50127113647"]["CO-SANTA-CRUZ-002"]["decision"], "approved")
            self.assertEqual(saved["decisions_by_run"]["50127113647"]["CO-SANTA-CRUZ-003"]["decision"], "approved")
            self.assertEqual(saved["decisions_by_run"]["50127113647"]["CO-SANTA-CRUZ-004"]["decision"], "rejected")
            self.assertEqual(saved["telegram_last_update_id"], 804)
            for key in ("-100999:101:cb_1", "-100999:102:cb_2", "-100999:103:cb_3", "-100999:104:cb_4"):
                self.assertIn(key, saved["processed_callbacks"])
            acks = [fields for m, fields in tg_calls if m == "answerCallbackQuery"]
            self.assertEqual([a["callback_query_id"] for a in acks], ["cb_1", "cb_2", "cb_3", "cb_4"])
            self.assertIn("Already recorded", acks[0]["text"])

    def test_sync_approvals_paginates_over_100_updates_without_dropping_tail(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            manifest_path = root / "manifest.json"
            approvals_path = root / "approvals.json"
            manifest_path.write_text(
                json.dumps(
                    {
                        "campaign_id": "santa-cruz",
                        "source_run_id": "50127113647",
                        "clips": [
                            {"candidate_id": "CO-SANTA-CRUZ-001"},
                            {"candidate_id": "CO-SANTA-CRUZ-002"},
                        ],
                    }
                ),
                encoding="utf-8",
            )

            page1 = [{"update_id": i, "message": {"chat": {"id": -100999}, "text": "hello"}} for i in range(1, 100)]
            page1.append(
                {
                    "update_id": 100,
                    "callback_query": {
                        "id": "cb_p1",
                        "data": "ap|50127113647|CO-SANTA-CRUZ-001",
                        "message": {"chat": {"id": -100999}, "message_id": 201},
                    },
                }
            )
            page2 = [
                {
                    "update_id": 101,
                    "callback_query": {
                        "id": "cb_p2",
                        "data": "ap|50127113647|CO-SANTA-CRUZ-002",
                        "message": {"chat": {"id": -100999}, "message_id": 202},
                    },
                }
            ]

            calls = []

            def fake_tg(token, method, fields, **kwargs):
                calls.append((method, dict(fields)))
                if method == "getUpdates":
                    if fields.get("allowed_updates") and "offset" not in fields:
                        return {"ok": True, "result": page1}
                    if fields.get("allowed_updates") and fields.get("offset") == 101:
                        return {"ok": True, "result": page2}
                    return {"ok": True}
                return {"ok": True}

            env = {"TELEGRAM_BOT_TOKEN": "123:TG_TOK", "TELEGRAM_CHAT_ID": "-100999"}
            stdout = io.StringIO()
            with patch.dict(os.environ, env, clear=True), patch.object(
                tg_sync, "telegram_request", side_effect=fake_tg
            ), redirect_stdout(stdout):
                res = tg_sync.sync_approvals(
                    campaign_id="santa-cruz",
                    manifest_path=manifest_path,
                    approvals_path=approvals_path,
                )

            self.assertEqual(res["status"], "recorded")
            self.assertEqual([r["candidate_id"] for r in res["recorded"]], ["CO-SANTA-CRUZ-001", "CO-SANTA-CRUZ-002"])
            saved = json.loads(approvals_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["decisions_by_run"]["50127113647"]["CO-SANTA-CRUZ-001"]["decision"], "approved")
            self.assertEqual(saved["decisions_by_run"]["50127113647"]["CO-SANTA-CRUZ-002"]["decision"], "approved")
            self.assertEqual(saved["telegram_last_update_id"], 101)
            msg_calls = [fields["text"] for m, fields in calls if m == "sendMessage"]
            self.assertEqual(len(msg_calls), 1)
            self.assertIn("CO-SANTA-CRUZ-001", msg_calls[0])
            self.assertIn("CO-SANTA-CRUZ-002", msg_calls[0])

    def test_sync_approvals_reconciles_remote_when_telegram_queue_empty(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            campaign_path = root / "campaign.yaml"
            manifest_path = root / "manifest.json"
            approvals_path = root / "approvals.json"
            publishing_path = root / "publishing.json"
            plan_path = root / "plan.json"

            campaign_path.write_text("placeholder", encoding="utf-8")
            manifest_path.write_text(
                json.dumps(
                    {
                        "campaign_id": "santa-cruz",
                        "source_run_id": "50127113647",
                        "clips": [{"candidate_id": "CO-SANTA-CRUZ-001"}],
                    }
                ),
                encoding="utf-8",
            )
            approvals_path.write_text(
                json.dumps({"schema_version": 1, "campaign_id": "santa-cruz", "decisions": {}}),
                encoding="utf-8",
            )
            publishing_path.write_text(json.dumps({"schema_version": 1, "uploads": {}}), encoding="utf-8")

            remote_ledger = {
                "schema_version": 1,
                "campaign_id": "santa-cruz",
                "decisions": {},
                "decisions_by_run": {
                    "50127113647": {
                        "CO-SANTA-CRUZ-001": {
                            "candidate_id": "CO-SANTA-CRUZ-001",
                            "campaign_id": "santa-cruz",
                            "run_id": "50127113647",
                            "source_run_id": "50127113647",
                            "decision": "approved",
                            "reviewer": "owner",
                            "timestamp": "2026-12-18T12:00:00Z",
                        }
                    }
                },
            }

            def fake_gh_api(url, token, method="GET", payload=None):
                self.assertEqual(method, "GET")
                return {
                    "sha": "sha_remote",
                    "content": base64.b64encode(json.dumps(remote_ledger).encode("utf-8")).decode("ascii"),
                }

            fake_yaml = types.SimpleNamespace(
                safe_load=lambda _: {
                    "publishing": {
                        "destinations": {
                            "youtube": {"enabled": True},
                            "instagram": {"enabled": True},
                        }
                    }
                }
            )
            env = {
                "TELEGRAM_BOT_TOKEN": "123:TG_TOK",
                "TELEGRAM_CHAT_ID": "-100999",
                "GITHUB_TOKEN": "ghp_tok",
                "GITHUB_REPOSITORY": "owner/repo",
            }
            stdout = io.StringIO()
            argv = [
                "--campaign", "santa-cruz",
                "--manifest", str(manifest_path),
                "--approvals", str(approvals_path),
                "--campaign-file", str(campaign_path),
                "--publishing", str(publishing_path),
                "--plan-output", str(plan_path),
            ]
            with patch.dict(os.environ, env, clear=True), patch.dict(
                sys.modules, {"yaml": fake_yaml}
            ), patch.object(
                tg_sync, "telegram_request", return_value={"ok": True, "result": []}
            ), patch.object(
                tg_sync, "_gh_api", side_effect=fake_gh_api
            ), redirect_stdout(stdout):
                rc = tg_sync.main(argv)

            self.assertEqual(rc, 0)
            plan = json.loads(plan_path.read_text(encoding="utf-8"))
            self.assertEqual(plan, {"youtube": ["CO-SANTA-CRUZ-001"], "instagram": ["CO-SANTA-CRUZ-001"]})
            self.assertIn("1 approved clip(s) for run 50127113647", stdout.getvalue())

    def test_dispatch_workflows_dry_run_and_redacts_secrets(self):
        stdout = io.StringIO()
        with patch.dict(os.environ, {}, clear=True), redirect_stdout(stdout):
            rc = dispatch_wf.main(
                [
                    "--workflow", "publish",
                    "--campaign", "santa-cruz",
                    "--platforms", "youtube,instagram",
                    "--publish-live",
                    "--dry-run",
                ]
            )
        self.assertEqual(rc, 0)
        parsed = json.loads(stdout.getvalue())
        self.assertTrue(parsed["dry_run"])
        self.assertTrue(parsed["url"].endswith("/workflows/cliporbit-publish.yml/dispatches"))
        self.assertEqual(parsed["payload"]["inputs"]["publish_live"], "true")

        # Secret redaction check on failure
        stderr = io.StringIO()
        with patch.dict(os.environ, {"GITHUB_TOKEN": "ghp_SUPER_SECRET"}, clear=True), patch.object(
            dispatch_wf, "dispatch_workflow", side_effect=RuntimeError("Boom ghp_SUPER_SECRET")
        ), patch("sys.stderr", stderr):
            rc2 = dispatch_wf.main(["--workflow", "download", "--campaign", "santa-cruz"])
        self.assertEqual(rc2, 1)
        self.assertNotIn("ghp_SUPER_SECRET", stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
