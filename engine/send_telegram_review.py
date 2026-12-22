#!/usr/bin/env python3
"""Send rendered ClipOrbit review clips to Telegram for human inspection.

This tool delivers review previews only; it never approves or publishes clips.
If TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID are unset, it skips cleanly.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from engine.campaign_isolation import (  # noqa: E402
    load_campaign_source_policy,
    validate_source_and_campaign,
)

MAX_VIDEO_BYTES = 48 * 1024 * 1024  # 48 MB (under Telegram Bot API 50 MB limit)
MAX_PHOTO_BYTES = 10 * 1024 * 1024  # 10 MB Telegram photo limit
MAX_CAPTION_CHARS = 1024
MAX_MESSAGE_CHARS = 4096
TELEGRAM_API_BASE = "https://api.telegram.org"

TONY_RX_REVIEW_DEFAULTS = {
    "cta": "Explore prescription preparedness kits at tonyrx.com",
    "hashtags": "#tonyrx #travelpreparedness #emergencykit #telehealth #health #shorts #reels",
    "compliance_note": (
        "Prescription requires a medical evaluation and clinician approval. "
        "Do not make guaranteed medical outcome claims."
    ),
}

BOXABL_CLIPPING_REVIEW_DEFAULTS = {
    "cta": "Inside the BOXABL Casita foldable home — tag @boxabl | boxabl.com",
    "hashtags": "#boxabl #casita #foldablehome #modularhomes #shorts #reels",
    "compliance_note": (
        "Spell BOXABL in all caps, mention BOXABL Casita foldable home, and tag @boxabl."
    ),
}


def _normalize_boxabl_spelling(text: str) -> str:
    return re.sub(r"(?<![@#.\w/])\bboxabl\b(?![.\w-])", "BOXABL", str(text or ""), flags=re.IGNORECASE)


def redact_secrets(text: Any, secrets: list[str] | tuple[str, ...]) -> str:
    """Redact bot tokens, chat IDs, and bot URL segments from text."""
    out = str(text)
    for secret in secrets:
        if secret:
            out = out.replace(secret, "[REDACTED]")
    out = re.sub(r"bot\d+:[A-Za-z0-9_-]+", "bot[REDACTED]", out)
    return out


def truncate_text(text: str, limit: int) -> str:
    """Truncate text cleanly to at most `limit` characters."""
    if len(text) <= limit:
        return text
    if limit <= 3:
        return text[:limit]
    return text[: limit - 3].rstrip() + "..."


def safe_resolve_child(root: Path, relative_path: str) -> Path | None:
    """Resolve `relative_path` inside `root`, rejecting path traversal."""
    if not relative_path:
        return None
    root_resolved = root.resolve()
    candidate = (root_resolved / relative_path).resolve()
    try:
        candidate.relative_to(root_resolved)
    except ValueError:
        return None
    return candidate


def encode_multipart_form(
    fields: dict[str, Any],
    file_field: str | None = None,
    file_path: Path | None = None,
    content_type: str = "application/octet-stream",
) -> tuple[bytes, str]:
    """Encode fields and an optional file into a multipart/form-data payload."""
    boundary = f"----ClipOrbitBoundary{uuid.uuid4().hex}"
    chunks: list[bytes] = []
    for key, value in fields.items():
        if value is None:
            continue
        chunks.append(f"--{boundary}\r\n".encode("ascii"))
        chunks.append(
            f'Content-Disposition: form-data; name="{key}"\r\n\r\n'.encode("utf-8")
        )
        encoded_value = json.dumps(value) if isinstance(value, (dict, list)) else str(value)
        chunks.append(encoded_value.encode("utf-8"))
        chunks.append(b"\r\n")

    if file_field and file_path is not None:
        safe_name = file_path.name.replace('"', "_")
        chunks.append(f"--{boundary}\r\n".encode("ascii"))
        chunks.append(
            (
                f'Content-Disposition: form-data; name="{file_field}"; '
                f'filename="{safe_name}"\r\n'
            ).encode("utf-8")
        )
        chunks.append(f"Content-Type: {content_type}\r\n\r\n".encode("ascii"))
        chunks.append(file_path.read_bytes())
        chunks.append(b"\r\n")

    chunks.append(f"--{boundary}--\r\n".encode("ascii"))
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


def telegram_request(
    token: str,
    method: str,
    fields: dict[str, Any],
    file_field: str | None = None,
    file_path: Path | None = None,
    content_type: str = "application/octet-stream",
    timeout: int = 120,
    secrets: list[str] | None = None,
) -> dict[str, Any]:
    """Call a Telegram Bot API method using JSON or multipart form upload."""
    url = f"{TELEGRAM_API_BASE}/bot{token}/{method}"
    secret_list = secrets if secrets is not None else [token]

    if file_field and file_path is not None:
        body, header_ct = encode_multipart_form(
            fields, file_field=file_field, file_path=file_path, content_type=content_type
        )
    else:
        clean_fields = {k: v for k, v in fields.items() if v is not None}
        body = json.dumps(clean_fields).encode("utf-8")
        header_ct = "application/json"

    for attempt in range(2):
        req = urllib.request.Request(
            url,
            data=body,
            method="POST",
            headers={"Content-Type": header_ct, "User-Agent": "ClipOrbit-Studio"},
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
            data = json.loads(raw) if raw else {}
            if not data.get("ok"):
                desc = redact_secrets(data.get("description", "unknown error"), secret_list)
                raise RuntimeError(f"Telegram {method} rejected: {desc}")
            return data
        except urllib.error.HTTPError as exc:
            raw_err = exc.read().decode("utf-8", errors="replace")
            if exc.code == 429 and attempt == 0:
                try:
                    err_json = json.loads(raw_err)
                    retry_after = int(err_json.get("parameters", {}).get("retry_after", 5))
                except Exception:
                    retry_after = 5
                time.sleep(max(1, min(retry_after, 30)))
                continue
            safe_err = redact_secrets(raw_err, secret_list)[:300]
            raise RuntimeError(f"Telegram {method} HTTP {exc.code}: {safe_err}") from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise RuntimeError(
                f"Telegram {method} network error ({type(exc).__name__}): "
                f"{redact_secrets(exc, secret_list)[:200]}"
            ) from None

    raise RuntimeError(f"Telegram {method} failed after retry")


def build_clip_caption(clip: dict[str, Any], campaign_id: str, run_id: str) -> str:
    """Build a concise plain-text caption within Telegram's media caption limit."""
    cid = str(clip.get("candidate_id", "unknown"))
    title = str(clip.get("title") or cid).strip()
    duration = clip.get("duration_seconds", "?")
    score = clip.get("score", "?")
    hook = str(clip.get("hook_idea", "")).strip()
    notes = [str(n).strip() for n in (clip.get("boundary_review_notes") or []) if str(n).strip()]
    campaign_lower = campaign_id.strip().lower()
    if campaign_lower == "boxabl-clipping":
        title = _normalize_boxabl_spelling(title)
        hook = _normalize_boxabl_spelling(hook)

    lines = [
        f"{cid} | {campaign_id} | {duration}s | score {score}",
        f"Title: {title}",
    ]
    if run_id:
        lines.append(f"Run ID: {run_id}")
    if hook:
        lines.append(f"Hook: {hook}")
    if notes:
        lines.append("Notes: " + "; ".join(notes))
    if campaign_lower == "tony-rx":
        lines.append(f"CTA: {TONY_RX_REVIEW_DEFAULTS['cta']}")
        lines.append(f"Tags: {TONY_RX_REVIEW_DEFAULTS['hashtags']}")
        lines.append(f"Compliance: {TONY_RX_REVIEW_DEFAULTS['compliance_note']}")
    elif campaign_lower == "boxabl-clipping":
        lines.append(f"CTA: {BOXABL_CLIPPING_REVIEW_DEFAULTS['cta']}")
        lines.append(f"Tags: {BOXABL_CLIPPING_REVIEW_DEFAULTS['hashtags']}")
        lines.append(f"Compliance: {BOXABL_CLIPPING_REVIEW_DEFAULTS['compliance_note']}")
    lines.append("Review only — does not approve or publish.")
    return truncate_text("\n".join(lines), MAX_CAPTION_CHARS)


def load_package_clips(package_dir: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Load manifest and clip metadata from a rendered review package directory."""
    manifest_path = package_dir / "manifest.json"
    if manifest_path.is_file():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        clips = list(manifest.get("clips") or [])
        return manifest, clips

    videos_dir = package_dir / "videos"
    if not videos_dir.is_dir():
        raise ValueError(f"Neither manifest.json nor videos/ found in {package_dir}")

    clips = []
    for mp4 in sorted(videos_dir.glob("*.mp4")):
        cid = mp4.stem
        poster_rel = f"posters/{cid}.jpg"
        clips.append(
            {
                "candidate_id": cid,
                "title": cid,
                "video_path": f"videos/{mp4.name}",
                "poster_path": poster_rel if (package_dir / poster_rel).is_file() else "",
                "video_bytes": mp4.stat().st_size,
            }
        )
    return {"campaign_id": "", "source_run_id": "", "clips": clips}, clips


def build_approval_markup(run_id: str, candidate_id: str) -> dict[str, Any]:
    """Build compact Telegram inline approval buttons within 64-byte callback_data limit."""
    safe_run = str(run_id or "").strip()[:16]
    safe_cid = str(candidate_id or "").strip()[:40]
    approve_cb = f"ap|{safe_run}|{safe_cid}"[:64]
    reject_cb = f"rj|{safe_run}|{safe_cid}"[:64]
    return {
        "inline_keyboard": [
            [
                {"text": "Approve", "callback_data": approve_cb},
                {"text": "Reject", "callback_data": reject_cb},
            ]
        ]
    }


def send_clip(
    token: str,
    chat_id: str,
    package_dir: Path,
    clip: dict[str, Any],
    campaign_id: str,
    run_id: str,
    secrets: list[str],
    dry_run: bool = False,
) -> str:
    """Deliver one clip via sendVideo (<=48 MB), falling back to sendPhoto or sendMessage."""
    cid = str(clip.get("candidate_id", "unknown"))
    caption = build_clip_caption(clip, campaign_id, run_id)
    reply_markup = build_approval_markup(run_id, cid)
    video_path = safe_resolve_child(package_dir, str(clip.get("video_path", "")))
    poster_path = safe_resolve_child(package_dir, str(clip.get("poster_path", "")))

    fallback_reasons: list[str] = []

    if video_path and video_path.is_file():
        video_size = video_path.stat().st_size
        if 0 < video_size <= MAX_VIDEO_BYTES:
            if dry_run:
                return f"dry_run:sendVideo ({video_size} bytes)"
            try:
                telegram_request(
                    token,
                    "sendVideo",
                    {
                        "chat_id": chat_id,
                        "caption": caption,
                        "supports_streaming": "true",
                        "reply_markup": reply_markup,
                    },
                    file_field="video",
                    file_path=video_path,
                    content_type="video/mp4",
                    timeout=180,
                    secrets=secrets,
                )
                return "sendVideo"
            except Exception as exc:
                fallback_reasons.append(f"sendVideo failed: {redact_secrets(exc, secrets)}")
        elif video_size > MAX_VIDEO_BYTES:
            mb = video_size / (1024 * 1024)
            fallback_reasons.append(f"video {mb:.1f} MB exceeds 48 MB limit")
        else:
            fallback_reasons.append("video file is empty")
    else:
        fallback_reasons.append("video file missing")

    if poster_path and poster_path.is_file():
        poster_size = poster_path.stat().st_size
        if 0 < poster_size <= MAX_PHOTO_BYTES:
            photo_caption = truncate_text(
                f"{caption}\n\n[Fallback poster for {cid}: {'; '.join(fallback_reasons)}]",
                MAX_CAPTION_CHARS,
            )
            if dry_run:
                return f"dry_run:sendPhoto ({'; '.join(fallback_reasons)})"
            try:
                telegram_request(
                    token,
                    "sendPhoto",
                    {
                        "chat_id": chat_id,
                        "caption": photo_caption,
                        "reply_markup": reply_markup,
                    },
                    file_field="photo",
                    file_path=poster_path,
                    content_type="image/jpeg",
                    timeout=60,
                    secrets=secrets,
                )
                return f"sendPhoto ({'; '.join(fallback_reasons)})"
            except Exception as exc:
                fallback_reasons.append(f"sendPhoto failed: {redact_secrets(exc, secrets)}")

    text_msg = truncate_text(
        f"{caption}\n\n[Text fallback for {cid}: {'; '.join(fallback_reasons)}]",
        MAX_MESSAGE_CHARS,
    )
    if dry_run:
        return f"dry_run:sendMessage ({'; '.join(fallback_reasons)})"

    telegram_request(
        token,
        "sendMessage",
        {"chat_id": chat_id, "text": text_msg, "reply_markup": reply_markup},
        timeout=30,
        secrets=secrets,
    )
    return f"sendMessage ({'; '.join(fallback_reasons)})"


def validate_package_for_campaign(
    manifest: dict[str, Any],
    clips: list[dict[str, Any]],
    requested_campaign: str,
) -> str:
    """Validate manifest & every rendered clip before sending anything to Telegram.

    Returns the resolved campaign ID or raises ValueError if a campaign/source leak exists.
    """
    manifest_cid = str(manifest.get("campaign_id") or "").strip()
    requested = str(requested_campaign or "").strip()
    if requested:
        if not manifest_cid:
            raise ValueError(
                f"Pre-Telegram guard blocked delivery: manifest.json missing campaign_id for '{requested}'"
            )
        if manifest_cid.lower() != requested.lower():
            raise ValueError(
                f"Pre-Telegram guard blocked delivery: manifest campaign_id {manifest_cid!r} != requested {requested!r}"
            )
        resolved = requested
    else:
        resolved = manifest_cid or "unknown"

    if resolved == "unknown":
        return resolved

    source_policy = load_campaign_source_policy(resolved)
    manifest_src_url = str(manifest.get("source_url") or "").strip()
    manifest_src_provider = str(manifest.get("source_provider") or "").strip()
    manifest_src_file = str(manifest.get("source_file") or "").strip()
    manifest_src_cid = str(manifest.get("source_campaign_id") or "").strip()

    issues = validate_source_and_campaign(
        campaign_id=resolved,
        declared_campaign_id=manifest_cid,
        source_campaign_id=manifest_src_cid,
        source_provider=manifest_src_provider,
        source_url=manifest_src_url,
        source_file=manifest_src_file,
        source_policy=source_policy,
    )
    for clip in clips:
        cid = str(clip.get("candidate_id") or "").strip()
        clip_issues = validate_source_and_campaign(
            campaign_id=resolved,
            declared_campaign_id=str(clip.get("campaign_id") or manifest_cid).strip(),
            source_campaign_id=str(clip.get("source_campaign_id") or manifest_src_cid).strip(),
            candidate_id=cid,
            source_provider=str(clip.get("source_provider") or manifest_src_provider).strip(),
            source_url=str(clip.get("source_url") or manifest_src_url).strip(),
            source_file=str(clip.get("video_path") or manifest_src_file).strip(),
            text=" ".join(
                [
                    str(clip.get("title") or ""),
                    str(clip.get("hook_idea") or ""),
                    str(clip.get("transcript_excerpt") or ""),
                ]
            ),
            source_policy=source_policy,
        )
        issues.extend(clip_issues)

    if issues:
        raise ValueError("Pre-Telegram review guard blocked delivery: " + "; ".join(issues))
    return resolved


def send_package_to_telegram(
    package_dir: Path,
    *,
    campaign_id: str = "",
    run_id: str = "",
    candidate_ids: list[str] | None = None,
    max_clips: int = 0,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Deliver rendered package clips to Telegram for human review only."""
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    secrets = [s for s in (token, chat_id) if s]

    if not package_dir.is_dir():
        raise ValueError(f"Package directory not found: {package_dir}")

    manifest, clips = load_package_clips(package_dir)
    resolved_campaign = validate_package_for_campaign(manifest, clips, campaign_id)

    if not dry_run and (not token or not chat_id):
        print(
            "Telegram review delivery skipped: TELEGRAM_BOT_TOKEN or "
            "TELEGRAM_CHAT_ID is not set."
        )
        return {"status": "skipped", "sent": 0, "failed": 0, "total": 0}

    resolved_run = run_id.strip() or str(manifest.get("source_run_id") or os.getenv("GITHUB_RUN_ID", ""))
    run_url = str(manifest.get("source_run_url") or "").strip()

    if candidate_ids:
        wanted = set(candidate_ids)
        clips = [c for c in clips if str(c.get("candidate_id", "")) in wanted]

    if max_clips > 0:
        clips = clips[:max_clips]

    if not clips:
        print("No rendered clips found in package; nothing to send.")
        return {"status": "empty", "sent": 0, "failed": 0, "total": 0}

    summary_lines = [
        f"ClipOrbit Review Package: {resolved_campaign}",
        f"Rendered clips: {len(clips)} | Render errors: {manifest.get('failed_count', 0)}",
    ]
    if resolved_run:
        summary_lines.append(f"Run ID: {resolved_run}")
    if run_url:
        summary_lines.append(f"Logs: {run_url}")
    if resolved_campaign.strip().lower() == "tony-rx":
        summary_lines.append(f"Brand: Tony Rx (tonyrx.com) | {TONY_RX_REVIEW_DEFAULTS['compliance_note']}")
    elif resolved_campaign.strip().lower() == "boxabl-clipping":
        summary_lines.append(
            f"Brand: BOXABL (boxabl.com, @boxabl) | {BOXABL_CLIPPING_REVIEW_DEFAULTS['compliance_note']}"
        )
    summary_lines.append("Human review required. Nothing has been approved or published.")
    summary_text = truncate_text("\n".join(summary_lines), MAX_MESSAGE_CHARS)

    if not dry_run:
        telegram_request(
            token,
            "sendMessage",
            {"chat_id": chat_id, "text": summary_text},
            timeout=30,
            secrets=secrets,
        )
    else:
        print("DRY RUN: Would send summary header.")

    sent = 0
    failed = 0
    deliveries: list[dict[str, str]] = []
    for clip in clips:
        cid = str(clip.get("candidate_id", "unknown"))
        try:
            method_used = send_clip(
                token,
                chat_id,
                package_dir,
                clip,
                resolved_campaign,
                resolved_run,
                secrets,
                dry_run=dry_run,
            )
            sent += 1
            deliveries.append({"candidate_id": cid, "method": method_used, "status": "sent"})
            print(f"SENT {cid} via {method_used}")
        except Exception as exc:
            failed += 1
            err = redact_secrets(exc, secrets)
            deliveries.append({"candidate_id": cid, "status": "error", "error": err})
            print(f"ERROR sending {cid}: {err}", file=sys.stderr)

    print(f"TELEGRAM REVIEW SUMMARY: sent={sent}/{len(clips)} failed={failed}")
    return {
        "status": "sent" if sent > 0 and failed == 0 else "partial_or_failed",
        "sent": sent,
        "failed": failed,
        "total": len(clips),
        "deliveries": deliveries,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Send rendered ClipOrbit review clips via Telegram Bot API."
    )
    parser.add_argument(
        "--package-dir",
        required=True,
        type=Path,
        help="Path to the rendered review package directory.",
    )
    parser.add_argument(
        "--campaign-id",
        default="",
        help="Optional campaign ID override (defaults to manifest campaign_id).",
    )
    parser.add_argument(
        "--run-id",
        default="",
        help="Optional workflow run ID override.",
    )
    parser.add_argument(
        "--candidate-ids",
        default="",
        help="Optional comma-separated candidate IDs to send.",
    )
    parser.add_argument(
        "--max-clips",
        type=int,
        default=0,
        help="Maximum number of clips to send (0 sends all rendered clips).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate package and report delivery plan without calling Telegram API.",
    )
    args = parser.parse_args(argv)

    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    secrets = [s for s in (token, chat_id) if s]
    wanted_ids = [x.strip() for x in args.candidate_ids.split(",") if x.strip()] or None

    try:
        result = send_package_to_telegram(
            args.package_dir,
            campaign_id=args.campaign_id,
            run_id=args.run_id,
            candidate_ids=wanted_ids,
            max_clips=args.max_clips,
            dry_run=args.dry_run,
        )
    except Exception as exc:
        print(f"ERROR: Failed to send review package: {redact_secrets(exc, secrets)}", file=sys.stderr)
        return 1

    if result["status"] in {"skipped", "empty", "sent"}:
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
