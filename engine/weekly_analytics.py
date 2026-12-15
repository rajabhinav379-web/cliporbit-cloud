#!/usr/bin/env python3
"""Fetch read-only YouTube and Instagram analytics for ClipOrbit.

Refreshes YouTube OAuth credentials and/or queries Meta Graph API for
Instagram Business Reels metrics, optionally generates a concise Gemini summary,
and optionally sends the report to Telegram. Never publishes content or leaks secrets.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from engine.send_telegram_review import (  # noqa: E402
    MAX_MESSAGE_CHARS,
    redact_secrets,
    telegram_request,
    truncate_text,
)

YOUTUBE_TOKEN_URL = "https://oauth2.googleapis.com/token"
YOUTUBE_API_BASE = "https://www.googleapis.com/youtube/v3"
INSTAGRAM_GRAPH_BASE = "https://graph.facebook.com"
DEFAULT_INSTAGRAM_GRAPH_VERSION = "v22.0"
GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta/models"
DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"


def _int_stat(stats: dict[str, Any], key: str) -> int:
    try:
        return int(stats.get(key, 0) or 0)
    except (TypeError, ValueError):
        return 0


def http_json(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    data: bytes | None = None,
    timeout: int = 30,
    secrets: list[str] | None = None,
) -> dict[str, Any]:
    """Perform an HTTP request and parse its JSON response safely."""
    req_headers = {"User-Agent": "ClipOrbit-Studio"}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, data=data, method=method, headers=req_headers)
    secret_list = secrets or []
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
        return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        safe_body = redact_secrets(body, secret_list)[:300]
        raise RuntimeError(f"HTTP {exc.code} from {urllib.parse.urlparse(url).netloc}: {safe_body}") from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        safe_err = redact_secrets(exc, secret_list)[:200]
        raise RuntimeError(
            f"Network error ({type(exc).__name__}) calling "
            f"{urllib.parse.urlparse(url).netloc}: {safe_err}"
        ) from None


def refresh_youtube_access_token(
    client_id: str,
    client_secret: str,
    refresh_token: str,
    secrets: list[str],
) -> str:
    """Exchange a YouTube OAuth refresh token for a short-lived access token."""
    payload = urllib.parse.urlencode(
        {
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        }
    ).encode("utf-8")
    data = http_json(
        YOUTUBE_TOKEN_URL,
        method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        data=payload,
        timeout=30,
        secrets=secrets,
    )
    access_token = str(data.get("access_token", "")).strip()
    if not access_token:
        raise RuntimeError("YouTube OAuth response did not include an access_token")
    secrets.append(access_token)
    return access_token


def youtube_get(
    endpoint: str,
    params: dict[str, Any],
    access_token: str,
    secrets: list[str],
) -> dict[str, Any]:
    """Call a read-only YouTube Data API v3 endpoint."""
    query = urllib.parse.urlencode(params)
    url = f"{YOUTUBE_API_BASE}/{endpoint}?{query}"
    return http_json(
        url,
        method="GET",
        headers={"Authorization": f"Bearer {access_token}", "Accept": "application/json"},
        timeout=30,
        secrets=secrets,
    )


def fetch_channel_and_uploads(
    access_token: str,
    max_videos: int,
    secrets: list[str],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Fetch authenticated YouTube channel statistics and recent upload metrics."""
    channels_resp = youtube_get(
        "channels",
        {"part": "snippet,statistics,contentDetails", "mine": "true", "maxResults": 1},
        access_token,
        secrets,
    )
    items = channels_resp.get("items") or []
    if not items:
        raise RuntimeError("No YouTube channel found for the authenticated OAuth account")

    ch = items[0]
    snippet = ch.get("snippet") or {}
    stats = ch.get("statistics") or {}
    uploads_playlist_id = (
        ch.get("contentDetails", {}).get("relatedPlaylists", {}).get("uploads", "")
    )

    channel_info = {
        "channel_id": str(ch.get("id", "")),
        "title": str(snippet.get("title", "")),
        "custom_url": str(snippet.get("customUrl", "")),
        "subscriber_count": _int_stat(stats, "subscriberCount"),
        "hidden_subscriber_count": bool(stats.get("hiddenSubscriberCount", False)),
        "view_count": _int_stat(stats, "viewCount"),
        "video_count": _int_stat(stats, "videoCount"),
        "uploads_playlist_id": str(uploads_playlist_id),
    }

    if not uploads_playlist_id or max_videos <= 0:
        return channel_info, []

    playlist_resp = youtube_get(
        "playlistItems",
        {
            "part": "snippet,contentDetails",
            "playlistId": uploads_playlist_id,
            "maxResults": min(max_videos, 50),
        },
        access_token,
        secrets,
    )
    video_ids: list[str] = []
    for item in playlist_resp.get("items") or []:
        vid = (
            item.get("contentDetails", {}).get("videoId")
            or item.get("snippet", {}).get("resourceId", {}).get("videoId")
            or ""
        )
        if vid and vid not in video_ids:
            video_ids.append(str(vid))

    if not video_ids:
        return channel_info, []

    videos_resp = youtube_get(
        "videos",
        {
            "part": "snippet,statistics,contentDetails,status",
            "id": ",".join(video_ids),
            "maxResults": len(video_ids),
        },
        access_token,
        secrets,
    )

    uploads: list[dict[str, Any]] = []
    for v in videos_resp.get("items") or []:
        vs = v.get("snippet") or {}
        vst = v.get("statistics") or {}
        vcd = v.get("contentDetails") or {}
        vstat = v.get("status") or {}
        vid = str(v.get("id", ""))
        uploads.append(
            {
                "video_id": vid,
                "title": str(vs.get("title", "")),
                "published_at": str(vs.get("publishedAt", "")),
                "privacy_status": str(vstat.get("privacyStatus", "")),
                "duration": str(vcd.get("duration", "")),
                "view_count": _int_stat(vst, "viewCount"),
                "like_count": _int_stat(vst, "likeCount"),
                "comment_count": _int_stat(vst, "commentCount"),
                "url": f"https://www.youtube.com/watch?v={vid}" if vid else "",
            }
        )

    uploads.sort(key=lambda x: x.get("published_at", ""), reverse=True)
    return channel_info, uploads


def instagram_get(
    path: str,
    params: dict[str, Any],
    access_token: str,
    secrets: list[str],
    *,
    graph_version: str = DEFAULT_INSTAGRAM_GRAPH_VERSION,
) -> dict[str, Any]:
    """Call a read-only Meta Graph API endpoint using Bearer authentication."""
    clean_path = path.lstrip("/")
    query = urllib.parse.urlencode(params)
    url = f"{INSTAGRAM_GRAPH_BASE}/{graph_version}/{clean_path}"
    if query:
        url = f"{url}?{query}"
    return http_json(
        url,
        method="GET",
        headers={"Authorization": f"Bearer {access_token}", "Accept": "application/json"},
        timeout=30,
        secrets=secrets,
    )


def _extract_ig_insight_value(item: dict[str, Any]) -> int:
    values = item.get("values")
    if isinstance(values, list) and values:
        return _int_stat({"v": values[0].get("value", 0)}, "v")
    total_val = item.get("total_value")
    if isinstance(total_val, dict):
        return _int_stat({"v": total_val.get("value", 0)}, "v")
    return 0


def fetch_instagram_profile_and_media(
    account_id: str,
    access_token: str,
    max_media: int,
    secrets: list[str],
    *,
    graph_version: str = DEFAULT_INSTAGRAM_GRAPH_VERSION,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Fetch read-only Instagram Business account stats and recent media/Reels insights."""
    profile = instagram_get(
        account_id,
        {"fields": "id,username,name,followers_count,follows_count,media_count"},
        access_token,
        secrets,
        graph_version=graph_version,
    )
    if not profile or not (profile.get("id") or profile.get("username")):
        raise RuntimeError("No Instagram Business account data returned for the configured account ID")

    ig_profile = {
        "account_id": str(profile.get("id") or account_id),
        "username": str(profile.get("username", "")),
        "name": str(profile.get("name", "")),
        "followers_count": _int_stat(profile, "followers_count"),
        "follows_count": _int_stat(profile, "follows_count"),
        "media_count": _int_stat(profile, "media_count"),
    }

    if max_media <= 0:
        return ig_profile, []

    media_resp = instagram_get(
        f"{account_id}/media",
        {
            "fields": "id,caption,media_type,media_product_type,permalink,timestamp,like_count,comments_count",
            "limit": min(max_media, 50),
        },
        access_token,
        secrets,
        graph_version=graph_version,
    )
    items = media_resp.get("data") or []
    media_list: list[dict[str, Any]] = []
    for m in items[:max_media]:
        mid = str(m.get("id", "")).strip()
        if not mid:
            continue
        metrics: dict[str, int] = {"views": 0, "reach": 0, "saved": 0, "shares": 0}
        insights_available = False
        for metric_param in ("views,reach,saved,shares", "plays,reach,saved,shares", "reach,saved,shares"):
            try:
                ins = instagram_get(
                    f"{mid}/insights",
                    {"metric": metric_param},
                    access_token,
                    secrets,
                    graph_version=graph_version,
                )
                for row in ins.get("data") or []:
                    name = str(row.get("name", "")).strip()
                    val = _extract_ig_insight_value(row)
                    if name == "plays" and metrics["views"] == 0:
                        metrics["views"] = val
                    elif name in metrics:
                        metrics[name] = val
                insights_available = True
                break
            except Exception:
                continue

        caption_raw = str(m.get("caption", "") or "").strip().replace("\n", " ")
        media_list.append(
            {
                "media_id": mid,
                "caption": truncate_text(caption_raw, 120) if caption_raw else "",
                "media_type": str(m.get("media_type", "")),
                "media_product_type": str(m.get("media_product_type", "")),
                "permalink": str(m.get("permalink", "")),
                "published_at": str(m.get("timestamp", "")),
                "like_count": _int_stat(m, "like_count"),
                "comment_count": _int_stat(m, "comments_count"),
                "views": metrics["views"],
                "reach": metrics["reach"],
                "saved": metrics["saved"],
                "shares": metrics["shares"],
                "insights_available": insights_available,
            }
        )

    media_list.sort(key=lambda x: x.get("published_at", ""), reverse=True)
    return ig_profile, media_list


def summarize_instagram_media(
    media: list[dict[str, Any]],
    window_days: int,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Compute aggregate statistics for recent Instagram Reels/media and the weekly window."""
    ref_now = now or datetime.now(timezone.utc)
    cutoff = ref_now - timedelta(days=window_days)

    recent_window: list[dict[str, Any]] = []
    for item in media:
        raw_ts = item.get("published_at", "")
        if not raw_ts:
            continue
        try:
            ts = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
        except ValueError:
            continue
        if ts >= cutoff:
            recent_window.append(item)

    top_media = (
        max(media, key=lambda x: (x.get("views", 0), x.get("like_count", 0), x.get("reach", 0)))
        if media
        else None
    )
    return {
        "fetched_count": len(media),
        "total_views": sum(m.get("views", 0) for m in media),
        "total_reach": sum(m.get("reach", 0) for m in media),
        "total_likes": sum(m.get("like_count", 0) for m in media),
        "total_comments": sum(m.get("comment_count", 0) for m in media),
        "total_saved": sum(m.get("saved", 0) for m in media),
        "total_shares": sum(m.get("shares", 0) for m in media),
        "window_days": window_days,
        "window_media_count": len(recent_window),
        "window_views": sum(m.get("views", 0) for m in recent_window),
        "window_reach": sum(m.get("reach", 0) for m in recent_window),
        "window_likes": sum(m.get("like_count", 0) for m in recent_window),
        "window_comments": sum(m.get("comment_count", 0) for m in recent_window),
        "window_saved": sum(m.get("saved", 0) for m in recent_window),
        "window_shares": sum(m.get("shares", 0) for m in recent_window),
        "top_media": (
            {
                "media_id": top_media["media_id"],
                "caption": top_media["caption"],
                "views": top_media["views"],
                "reach": top_media["reach"],
                "like_count": top_media["like_count"],
                "permalink": top_media["permalink"],
            }
            if top_media
            else None
        ),
    }


def summarize_uploads(
    uploads: list[dict[str, Any]],
    window_days: int,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Compute aggregate statistics for recent uploads and the weekly window."""
    ref_now = now or datetime.now(timezone.utc)
    cutoff = ref_now - timedelta(days=window_days)

    recent_window: list[dict[str, Any]] = []
    for u in uploads:
        raw_ts = u.get("published_at", "")
        if not raw_ts:
            continue
        try:
            ts = datetime.fromisoformat(raw_ts.replace("Z", "+00:00"))
        except ValueError:
            continue
        if ts >= cutoff:
            recent_window.append(u)

    top_video = max(uploads, key=lambda x: x.get("view_count", 0)) if uploads else None
    return {
        "fetched_count": len(uploads),
        "total_views": sum(u.get("view_count", 0) for u in uploads),
        "total_likes": sum(u.get("like_count", 0) for u in uploads),
        "total_comments": sum(u.get("comment_count", 0) for u in uploads),
        "window_days": window_days,
        "window_upload_count": len(recent_window),
        "window_views": sum(u.get("view_count", 0) for u in recent_window),
        "window_likes": sum(u.get("like_count", 0) for u in recent_window),
        "window_comments": sum(u.get("comment_count", 0) for u in recent_window),
        "top_upload": (
            {
                "video_id": top_video["video_id"],
                "title": top_video["title"],
                "view_count": top_video["view_count"],
                "like_count": top_video["like_count"],
            }
            if top_video
            else None
        ),
    }


def generate_gemini_summary(
    api_key: str,
    model: str,
    report_context: dict[str, Any],
    secrets: list[str],
) -> str:
    """Ask Gemini API for a concise weekly performance summary."""
    prompt = (
        "You are a concise analytics assistant for ClipOrbit Studio. "
        "Summarize the YouTube and/or Instagram performance data below in plain text "
        "(maximum 5 bullet points, under 700 characters total). "
        "Cite only numbers present in the JSON; do not invent metrics or recommend automated actions.\n\n"
        + json.dumps(report_context, indent=2)
    )
    payload = json.dumps(
        {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"temperature": 0.2, "maxOutputTokens": 400},
        }
    ).encode("utf-8")

    safe_model = urllib.parse.quote(model, safe=".-_")
    url = f"{GEMINI_API_BASE}/{safe_model}:generateContent"
    resp = http_json(
        url,
        method="POST",
        headers={"Content-Type": "application/json", "x-goog-api-key": api_key},
        data=payload,
        timeout=45,
        secrets=secrets,
    )
    candidates = resp.get("candidates") or []
    if not candidates:
        raise RuntimeError("Gemini API returned no candidates")
    parts = candidates[0].get("content", {}).get("parts") or []
    text = "".join(str(p.get("text", "")) for p in parts).strip()
    if not text:
        raise RuntimeError("Gemini API returned an empty summary")
    return text


def format_markdown_report(report: dict[str, Any]) -> str:
    """Render the weekly analytics report as clean Markdown."""
    lines = [
        "# ClipOrbit Weekly Analytics",
        "",
        f"- Generated at: {report['generated_at']}",
        f"- Status: {report['status']}",
        f"- YouTube status: {report.get('youtube_status', 'unknown')}",
        f"- Instagram status: {report.get('instagram_status', 'unknown')}",
        f"- Window: last {report['window_days']} days",
    ]
    if report.get("note"):
        lines.append(f"- Note: {report['note']}")

    ch = report.get("channel")
    if ch:
        lines.extend(
            [
                "",
                "## YouTube Channel",
                f"- Title: {ch.get('title', '')} ({ch.get('channel_id', '')})",
                f"- Subscribers: {ch.get('subscriber_count', 0):,}",
                f"- Total views: {ch.get('view_count', 0):,}",
                f"- Total videos: {ch.get('video_count', 0):,}",
            ]
        )

    summary = report.get("recent_uploads_summary")
    if summary:
        lines.extend(
            [
                "",
                "## YouTube Recent Uploads Summary",
                f"- Recent uploads inspected: {summary['fetched_count']}",
                f"- Uploads in last {summary['window_days']} days: {summary['window_upload_count']}",
                f"- Views (window / fetched): {summary['window_views']:,} / {summary['total_views']:,}",
                f"- Likes (window / fetched): {summary['window_likes']:,} / {summary['total_likes']:,}",
                f"- Comments (window / fetched): {summary['window_comments']:,} / {summary['total_comments']:,}",
            ]
        )

    uploads = report.get("recent_uploads") or []
    if uploads:
        lines.extend(["", "## Recent YouTube Videos", ""])
        for u in uploads[:10]:
            lines.append(
                f"- {u['title']} ({u['video_id']}, {u['privacy_status']}) — "
                f"{u['view_count']:,} views, {u['like_count']:,} likes, {u['published_at']}"
            )

    ig = report.get("instagram")
    if ig:
        lines.extend(
            [
                "",
                "## Instagram Account",
                f"- Handle: @{ig.get('username', '')} ({ig.get('account_id', '')})",
                f"- Followers: {ig.get('followers_count', 0):,}",
                f"- Total posts/Reels: {ig.get('media_count', 0):,}",
            ]
        )

    ig_summary = report.get("instagram_summary")
    if ig_summary:
        lines.extend(
            [
                "",
                "## Instagram Recent Media Summary",
                f"- Recent media inspected: {ig_summary['fetched_count']}",
                f"- Posts/Reels in last {ig_summary['window_days']} days: {ig_summary['window_media_count']}",
                f"- Views (window / fetched): {ig_summary['window_views']:,} / {ig_summary['total_views']:,}",
                f"- Reach (window / fetched): {ig_summary['window_reach']:,} / {ig_summary['total_reach']:,}",
                f"- Likes / Comments / Shares (window): "
                f"{ig_summary['window_likes']:,} / {ig_summary['window_comments']:,} / {ig_summary['window_shares']:,}",
            ]
        )

    ig_media = report.get("instagram_media") or []
    if ig_media:
        lines.extend(["", "## Recent Instagram Reels & Media", ""])
        for m in ig_media[:10]:
            label = m.get("caption") or m["media_id"]
            lines.append(
                f"- {label} ({m['media_id']}, {m.get('media_product_type') or m.get('media_type', '')}) — "
                f"{m['views']:,} views, {m['reach']:,} reach, {m['like_count']:,} likes, {m['published_at']}"
            )

    if report.get("gemini_summary"):
        lines.extend(["", "## Gemini Weekly Summary", "", str(report["gemini_summary"])])

    return "\n".join(lines) + "\n"


def format_telegram_report(report: dict[str, Any]) -> str:
    """Build a concise plain-text Telegram summary message."""
    ch = report.get("channel") or {}
    summary = report.get("recent_uploads_summary") or {}
    ig = report.get("instagram") or {}
    ig_summary = report.get("instagram_summary") or {}
    lines = [
        f"ClipOrbit Weekly Analytics ({report['status']})",
        f"Generated: {report['generated_at']}",
    ]
    if ch:
        lines.extend(
            [
                f"YouTube: {ch.get('title', 'Unknown')} ({ch.get('channel_id', '')})",
                f"YT Subscribers: {ch.get('subscriber_count', 0):,} | "
                f"Total Views: {ch.get('view_count', 0):,} | "
                f"Videos: {ch.get('video_count', 0):,}",
            ]
        )
    if summary:
        lines.append(
            f"YT Last {summary.get('window_days', 7)}d: "
            f"{summary.get('window_upload_count', 0)} uploads, "
            f"{summary.get('window_views', 0):,} views, "
            f"{summary.get('window_likes', 0):,} likes"
        )
        top = summary.get("top_upload")
        if top:
            lines.append(f"YT Top upload: {top['title']} ({top['view_count']:,} views)")
    if ig:
        lines.append(
            f"Instagram: @{ig.get('username', 'unknown')} | "
            f"Followers: {ig.get('followers_count', 0):,} | "
            f"Media: {ig.get('media_count', 0):,}"
        )
    if ig_summary:
        lines.append(
            f"IG Last {ig_summary.get('window_days', 7)}d: "
            f"{ig_summary.get('window_media_count', 0)} posts, "
            f"{ig_summary.get('window_views', 0):,} views, "
            f"{ig_summary.get('window_reach', 0):,} reach, "
            f"{ig_summary.get('window_likes', 0):,} likes"
        )
        top_ig = ig_summary.get("top_media")
        if top_ig:
            title_ig = top_ig.get("caption") or top_ig["media_id"]
            lines.append(f"IG Top Reel: {title_ig} ({top_ig['views']:,} views)")
    if report.get("gemini_summary"):
        lines.extend(["", "Gemini Summary:", str(report["gemini_summary"])])
    if report.get("note"):
        lines.append(f"Note: {report['note']}")
    return truncate_text("\n".join(lines), MAX_MESSAGE_CHARS)


def write_outputs(output_dir: Path, report: dict[str, Any]) -> None:
    """Persist JSON and Markdown analytics artifacts to output_dir."""
    output_dir.mkdir(parents=True, exist_ok=True)
    (output_dir / "weekly-analytics.json").write_text(
        json.dumps(report, indent=2), encoding="utf-8"
    )
    (output_dir / "weekly-report.md").write_text(
        format_markdown_report(report), encoding="utf-8"
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Fetch weekly YouTube analytics and optionally summarize/notify."
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path("/tmp/cliporbit-analytics"),
        help="Directory to write weekly-analytics.json and weekly-report.md.",
    )
    parser.add_argument(
        "--max-videos",
        type=int,
        default=20,
        help="Maximum recent uploads to inspect (1-50).",
    )
    parser.add_argument(
        "--days",
        type=int,
        default=7,
        help="Rolling day window for summary highlights.",
    )
    parser.add_argument(
        "--gemini-model",
        default=os.getenv("GEMINI_MODEL", DEFAULT_GEMINI_MODEL),
        help="Gemini model name when GEMINI_API_KEY is configured.",
    )
    args = parser.parse_args(argv)

    if not 1 <= args.max_videos <= 50:
        parser.error("--max-videos must be between 1 and 50")
    if args.days < 1:
        parser.error("--days must be >= 1")

    client_id = os.getenv("YOUTUBE_CLIENT_ID", "").strip()
    client_secret = os.getenv("YOUTUBE_CLIENT_SECRET", "").strip()
    refresh_token = os.getenv("YOUTUBE_REFRESH_TOKEN", "").strip()
    ig_account_id = os.getenv("INSTAGRAM_BUSINESS_ACCOUNT_ID", "").strip()
    ig_access_token = os.getenv("INSTAGRAM_ACCESS_TOKEN", "").strip()
    ig_graph_version = os.getenv("INSTAGRAM_GRAPH_API_VERSION", DEFAULT_INSTAGRAM_GRAPH_VERSION).strip() or DEFAULT_INSTAGRAM_GRAPH_VERSION
    gemini_api_key = os.getenv("GEMINI_API_KEY", "").strip()
    telegram_token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    telegram_chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()

    secrets = [
        s
        for s in (
            client_id,
            client_secret,
            refresh_token,
            ig_account_id,
            ig_access_token,
            gemini_api_key,
            telegram_token,
            telegram_chat_id,
        )
        if s
    ]

    now = datetime.now(timezone.utc)
    report: dict[str, Any] = {
        "schema_version": 1,
        "generated_at": now.isoformat(),
        "window_days": args.days,
        "status": "pending",
        "automatic_publishing": False,
        "youtube_status": "skipped",
        "instagram_status": "skipped",
        "channel": None,
        "recent_uploads_summary": None,
        "recent_uploads": [],
        "instagram": None,
        "instagram_summary": None,
        "instagram_media": [],
        "gemini_status": "skipped",
        "gemini_summary": None,
        "telegram_status": "skipped",
    }

    missing_yt = [
        name
        for name, val in (
            ("YOUTUBE_CLIENT_ID", client_id),
            ("YOUTUBE_CLIENT_SECRET", client_secret),
            ("YOUTUBE_REFRESH_TOKEN", refresh_token),
        )
        if not val
    ]
    missing_ig = [
        name
        for name, val in (
            ("INSTAGRAM_BUSINESS_ACCOUNT_ID", ig_account_id),
            ("INSTAGRAM_ACCESS_TOKEN", ig_access_token),
        )
        if not val
    ]
    has_yt = not missing_yt
    has_ig = not missing_ig

    if not has_yt and not has_ig:
        report["status"] = "skipped_missing_youtube_credentials"
        report["note"] = (
            "Missing YouTube OAuth env vars: " + ", ".join(missing_yt)
            + "; missing Instagram env vars: " + ", ".join(missing_ig)
        )
        write_outputs(args.output_dir, report)
        print(f"Weekly analytics skipped: {report['note']}")
        return 0

    platform_errors: list[str] = []
    if has_yt:
        try:
            access_token = refresh_youtube_access_token(
                client_id, client_secret, refresh_token, secrets
            )
            channel_info, uploads = fetch_channel_and_uploads(
                access_token, args.max_videos, secrets
            )
            uploads_summary = summarize_uploads(uploads, args.days, now=now)
            report["channel"] = channel_info
            report["recent_uploads_summary"] = uploads_summary
            report["recent_uploads"] = uploads
            report["youtube_status"] = "ok"
        except Exception as exc:
            safe_err = redact_secrets(exc, secrets)
            report["youtube_status"] = f"error: {safe_err}"
            platform_errors.append(f"YouTube: {safe_err}")
    elif any((client_id, client_secret, refresh_token)):
        report["youtube_status"] = "skipped_missing_credentials: " + ", ".join(missing_yt)

    if has_ig:
        try:
            ig_profile, ig_media = fetch_instagram_profile_and_media(
                ig_account_id,
                ig_access_token,
                args.max_videos,
                secrets,
                graph_version=ig_graph_version,
            )
            ig_summary = summarize_instagram_media(ig_media, args.days, now=now)
            report["instagram"] = ig_profile
            report["instagram_summary"] = ig_summary
            report["instagram_media"] = ig_media
            report["instagram_status"] = "ok"
        except Exception as exc:
            safe_err = redact_secrets(exc, secrets)
            report["instagram_status"] = f"error: {safe_err}"
            platform_errors.append(f"Instagram: {safe_err}")
    elif any((ig_account_id, ig_access_token)):
        report["instagram_status"] = "skipped_missing_credentials: " + ", ".join(missing_ig)

    successes = [s for s in (report["youtube_status"], report["instagram_status"]) if s == "ok"]
    if not successes:
        report["status"] = "error"
        report["note"] = "; ".join(platform_errors) if platform_errors else "No analytics platforms succeeded"
        write_outputs(args.output_dir, report)
        print(f"ERROR: Weekly analytics failed: {report['note']}", file=sys.stderr)
        return 1

    if platform_errors:
        report["status"] = "partial_ok"
        report["note"] = "; ".join(platform_errors)
        print(f"WARNING: Partial analytics failure: {report['note']}", file=sys.stderr)
    else:
        report["status"] = "ok"

    if gemini_api_key:
        try:
            gemini_context: dict[str, Any] = {"window_days": args.days}
            if report["channel"] is not None:
                gemini_context["channel"] = report["channel"]
                gemini_context["recent_uploads_summary"] = report["recent_uploads_summary"]
                gemini_context["top_recent_uploads"] = report["recent_uploads"][:10]
            if report["instagram"] is not None:
                gemini_context["instagram"] = report["instagram"]
                gemini_context["instagram_summary"] = report["instagram_summary"]
                gemini_context["top_recent_instagram_media"] = report["instagram_media"][:10]
            report["gemini_summary"] = generate_gemini_summary(
                gemini_api_key, args.gemini_model, gemini_context, secrets
            )
            report["gemini_status"] = "ok"
        except Exception as exc:
            report["gemini_status"] = f"error: {redact_secrets(exc, secrets)}"
            print(
                f"WARNING: Gemini summary skipped due to error: {report['gemini_status']}",
                file=sys.stderr,
            )

    if telegram_token and telegram_chat_id:
        try:
            telegram_request(
                telegram_token,
                "sendMessage",
                {"chat_id": telegram_chat_id, "text": format_telegram_report(report)},
                timeout=30,
                secrets=secrets,
            )
            report["telegram_status"] = "sent"
        except Exception as exc:
            report["telegram_status"] = f"error: {redact_secrets(exc, secrets)}"
            print(
                f"WARNING: Telegram analytics delivery failed: {report['telegram_status']}",
                file=sys.stderr,
            )

    write_outputs(args.output_dir, report)
    yt_title = (report.get("channel") or {}).get("title") or "skipped"
    ig_user = (report.get("instagram") or {}).get("username") or "skipped"
    print(
        f"WEEKLY ANALYTICS COMPLETE: yt={yt_title} ({len(report['recent_uploads'])}) "
        f"ig={ig_user} ({len(report['instagram_media'])}) "
        f"gemini={report['gemini_status']} telegram={report['telegram_status']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
