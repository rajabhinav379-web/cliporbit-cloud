#!/usr/bin/env python3
"""Deterministic external workflow_dispatch trigger for ClipOrbit GitHub Actions.

Use from macOS launchd, cron, or any external scheduler so 7:00 PM IST review
generation and 7:50 PM IST publishing start immediately via workflow_dispatch
instead of waiting on GitHub Actions' best-effort `on.schedule` cron queue.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from engine.send_telegram_review import redact_secrets  # noqa: E402

WORKFLOW_FILES = {
    "download": "first-press-download.yml",
    "publish": "cliporbit-publish.yml",
    "analytics": "weekly-analytics.yml",
}


def build_dispatch_payload(
    *,
    workflow_key: str,
    ref: str,
    campaign_id: str,
    platforms: str,
    publish_live: bool,
    source_run_id: str = "",
) -> tuple[str, dict[str, Any]]:
    """Build workflow filename and GitHub workflow_dispatch JSON payload."""
    wf_file = WORKFLOW_FILES.get(workflow_key, workflow_key)
    inputs: dict[str, str] = {}
    if wf_file == "first-press-download.yml":
        inputs = {"campaign_id": campaign_id}
    elif wf_file == "cliporbit-publish.yml":
        inputs = {
            "campaign_id": campaign_id,
            "platforms": platforms,
            "publish_live": "true" if publish_live else "false",
        }
        if source_run_id.strip():
            inputs["source_run_id"] = source_run_id.strip()
    return wf_file, {"ref": ref, "inputs": inputs}


def dispatch_workflow(
    *,
    repo: str,
    token: str,
    workflow_file: str,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """Trigger GitHub Actions workflow_dispatch via REST API (expects HTTP 204)."""
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
        raise ValueError("Invalid repository; expected owner/repo")
    if not token:
        raise ValueError("GITHUB_TOKEN is required to dispatch GitHub Actions workflows")

    url = f"https://api.github.com/repos/{repo}/actions/workflows/{workflow_file}/dispatches"
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "Content-Type": "application/json",
            "User-Agent": "ClipOrbit-Studio",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            status = getattr(resp, "status", 204)
            return {"ok": True, "status": status, "workflow": workflow_file, "ref": payload.get("ref")}
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(
            f"GitHub workflow_dispatch HTTP {exc.code}: {redact_secrets(body, [token])[:300]}"
        ) from None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--workflow",
        required=True,
        help="Target workflow key (download, publish, analytics) or workflow filename (*.yml)",
    )
    parser.add_argument(
        "--repo",
        default=os.getenv("GITHUB_REPOSITORY", "rajabhinav379-web/cliporbit-cloud"),
        help="GitHub repository in owner/repo format",
    )
    parser.add_argument("--ref", default="main", help="Git ref/branch to dispatch")
    parser.add_argument("--campaign", default=os.getenv("CAMPAIGN_ID", "boxabl-clipping"))
    parser.add_argument("--platforms", default="youtube,instagram")
    parser.add_argument("--publish-live", action="store_true", help="Enable live uploads on publish dispatch")
    parser.add_argument("--source-run-id", default="", help="Optional review package run ID override")
    parser.add_argument("--dry-run", action="store_true", help="Print dispatch URL and JSON payload without calling GitHub")
    args = parser.parse_args(argv)

    token = os.getenv("GITHUB_TOKEN", "").strip() or os.getenv("GH_TOKEN", "").strip()
    secrets = [s for s in (token,) if s]

    try:
        wf_file, payload = build_dispatch_payload(
            workflow_key=args.workflow,
            ref=args.ref,
            campaign_id=args.campaign,
            platforms=args.platforms,
            publish_live=args.publish_live,
            source_run_id=args.source_run_id,
        )
        if args.dry_run:
            out = {
                "dry_run": True,
                "url": f"https://api.github.com/repos/{args.repo}/actions/workflows/{wf_file}/dispatches",
                "payload": payload,
            }
            print(json.dumps(out, indent=2))
            return 0

        res = dispatch_workflow(repo=args.repo, token=token, workflow_file=wf_file, payload=payload)
        print(json.dumps(res, indent=2))
        return 0
    except Exception as exc:
        print(f"ERROR: {redact_secrets(exc, secrets)}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
