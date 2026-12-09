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
            self.assertEqual(entry["decision"], "approved")
            self.assertEqual(entry["source_run_id"], "48315898189")
            methods = [m for m, _ in tg_calls]
            self.assertEqual(methods, ["getUpdates", "getUpdates", "answerCallbackQuery"])
            self.assertEqual(tg_calls[1][1]["offset"], 502)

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


if __name__ == "__main__":
    unittest.main()
