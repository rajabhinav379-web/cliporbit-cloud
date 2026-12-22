#!/usr/bin/env python3
"""Shared campaign provenance and cross-campaign isolation guards for ClipOrbit."""
from __future__ import annotations

import re
import urllib.parse
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parents[1]

_KNOWN_CAMPAIGN_PREFIXES: dict[str, str] = {
    "santa-cruz": "CO-SANTA-CRUZ-",
    "boxabl-clipping": "CO-BOXABL-CLIPPING-",
    "first-press": "CO-FIRST-PRESS-",
}

_FOREIGN_LEAK_PATTERNS: dict[str, tuple[tuple[str, re.Pattern[str]], ...]] = {
    "boxabl-clipping": (
        ("santa-cruz source/brand", re.compile(r"(?i)\bsanta[\s_-]*cruz\b")),
        ("santacruz reference", re.compile(r"(?i)santacruz(?:paleo)?")),
        ("VC10 promo code", re.compile(r"(?i)\bVC10\b")),
        ("vitaclips hashtag", re.compile(r"(?i)#vitaclips\b")),
        ("first-press campaign", re.compile(r"(?i)\bfirst[\s_-]*press\b")),
    ),
    "santa-cruz": (
        ("boxabl brand/handle", re.compile(r"(?i)(?:@boxabl|#boxabl|boxabl\.com)")),
    ),
}

_CAMPAIGN_ALLOWED_FALLBACK_SECRETS: dict[str, str] = {
    "boxabl-clipping": "BOXABL_DROPBOX_URL",
    "santa-cruz": "SANTA_CRUZ_DROPBOX_URL",
}

_FOREIGN_VIDEO_IDS: dict[str, set[str]] = {
    "boxabl-clipping": {"GayOgc2OYbw", "xYm4xqy3IFE", "8tP2WXyK9u8", "x_OwomRHyBY"},
}


def campaign_prefix(campaign_id: str) -> str:
    """Return canonical uppercase candidate ID prefix segment for `campaign_id`."""
    return re.sub(r"[^A-Z0-9]+", "-", str(campaign_id or "").upper()).strip("-")[:18] or "CAMPAIGN"


def expected_candidate_prefix(campaign_id: str) -> str:
    """Return canonical `CO-<CAMPAIGN>-` prefix for `campaign_id`."""
    return f"CO-{campaign_prefix(campaign_id)}-"


def extract_youtube_video_id(url: str) -> str:
    """Extract canonical 11-character YouTube video ID from youtu.be or youtube.com URLs."""
    raw = str(url or "").strip()
    if not raw.startswith(("http://", "https://")):
        return ""
    parsed = urllib.parse.urlsplit(raw)
    host = parsed.netloc.lower()
    if host.startswith("www."):
        host = host[4:]
    path_parts = [p for p in parsed.path.split("/") if p]
    if host == "youtu.be" and path_parts:
        candidate = path_parts[0]
        return candidate if re.fullmatch(r"[A-Za-z0-9_-]{11}", candidate) else ""
    if host in {"youtube.com", "m.youtube.com", "music.youtube.com", "youtube-nocookie.com"}:
        if parsed.path == "/watch":
            qs = urllib.parse.parse_qs(parsed.query)
            v = (qs.get("v") or [""])[0]
            return v if re.fullmatch(r"[A-Za-z0-9_-]{11}", v) else ""
        if len(path_parts) >= 2 and path_parts[0] in {"shorts", "live", "embed", "v"}:
            candidate = path_parts[1]
            return candidate if re.fullmatch(r"[A-Za-z0-9_-]{11}", candidate) else ""
    return ""


def _parse_source_block_fallback(yaml_text: str) -> dict[str, Any]:
    """Minimal stdlib fallback parser for `source:` when PyYAML is unavailable."""
    in_source = False
    in_urls = False
    provider = ""
    approved_channel = ""
    secret_name = ""
    dropbox_fallback_secret = ""
    approved_urls: list[str] = []

    for line in yaml_text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(line) - len(line.lstrip(" "))
        if indent == 0:
            in_source = stripped == "source:"
            in_urls = False
            continue
        if not in_source:
            continue
        if in_urls and stripped.startswith("- "):
            item = stripped[2:].strip().strip('"').strip("'")
            if item:
                approved_urls.append(item)
            continue
        if indent <= 2:
            in_urls = False
            if stripped.startswith("provider:"):
                provider = stripped.split(":", 1)[1].strip().strip('"').strip("'")
            elif stripped.startswith("approved_channel:"):
                approved_channel = stripped.split(":", 1)[1].strip().strip('"').strip("'")
            elif stripped.startswith("secret_name:"):
                secret_name = stripped.split(":", 1)[1].strip().strip('"').strip("'")
            elif stripped.startswith("dropbox_fallback_secret:"):
                dropbox_fallback_secret = stripped.split(":", 1)[1].strip().strip('"').strip("'")
            elif stripped.startswith("approved_urls:"):
                rest = stripped.split(":", 1)[1].strip()
                if rest == "[]":
                    approved_urls = []
                else:
                    in_urls = True
    return {
        "provider": provider,
        "approved_channel": approved_channel,
        "approved_urls": approved_urls,
        "secret_name": secret_name,
        "dropbox_fallback_secret": dropbox_fallback_secret,
    }


def load_campaign_source_policy(
    campaign_id: str,
    campaign_file: Path | None = None,
) -> dict[str, Any]:
    """Load `source:` policy for `campaign_id` if its campaign file exists."""
    cid = str(campaign_id or "").strip().lower()
    if not cid:
        return {}
    path = campaign_file or (ROOT_DIR / "campaigns" / f"{cid}.yaml")
    if not path.is_file():
        return {}
    text = path.read_text(encoding="utf-8")
    try:
        import yaml  # type: ignore

        cfg = yaml.safe_load(text) or {}
        src = cfg.get("source") or {}
        return {
            "provider": str(src.get("provider") or "").strip().lower(),
            "approved_channel": str(src.get("approved_channel") or "").strip(),
            "approved_urls": [str(u).strip() for u in (src.get("approved_urls") or []) if str(u).strip()],
            "secret_name": str(src.get("secret_name") or "").strip(),
            "dropbox_fallback_secret": str(src.get("dropbox_fallback_secret") or "").strip(),
        }
    except ImportError:
        return _parse_source_block_fallback(text)
    except Exception:
        return {}


def is_approved_youtube_url(url: str, approved_urls: list[str] | tuple[str, ...]) -> bool:
    """Return True when `url` matches an entry in `approved_urls` by URL or YouTube video ID."""
    target = str(url or "").strip()
    if not target or not approved_urls:
        return False
    target_norm = target.rstrip("/")
    target_vid = extract_youtube_video_id(target)
    for raw in approved_urls:
        cand = str(raw or "").strip()
        if not cand:
            continue
        if cand.rstrip("/") == target_norm:
            return True
        cand_vid = extract_youtube_video_id(cand)
        if target_vid and cand_vid and target_vid == cand_vid:
            return True
    return False


def detect_foreign_campaign_leak(
    *,
    campaign_id: str,
    text: str = "",
    source_provider: str = "",
    source_file: str = "",
    source_url: str = "",
    dropbox_secret_used: str = "",
) -> str | None:
    """Detect cross-campaign media, URL, filename, or transcript leaks for `campaign_id`."""
    cid = str(campaign_id or "").strip().lower()
    if not cid:
        return None

    provider = str(source_provider or "").strip().lower()
    if cid == "boxabl-clipping" and provider in {"dropbox", "dropbox_fallback"}:
        secret_used = str(dropbox_secret_used or "").strip()
        if secret_used and secret_used != "BOXABL_DROPBOX_URL":
            return f"cross-campaign Dropbox secret {secret_used!r} disallowed for 'boxabl-clipping'"
        if provider == "dropbox" and not secret_used:
            return "unverified raw Dropbox source is disallowed for 'boxabl-clipping' without BOXABL_DROPBOX_URL provenance"

    vid = extract_youtube_video_id(source_url)
    if vid and vid in _FOREIGN_VIDEO_IDS.get(cid, set()):
        return f"source YouTube video ID {vid!r} belongs to another campaign, not '{cid}'"

    combined = "\n".join(x for x in (source_file, source_url, text) if x)
    if not combined:
        return None
    for label, pattern in _FOREIGN_LEAK_PATTERNS.get(cid, ()):
        if pattern.search(combined):
            return f"detected foreign campaign marker ({label}) inside '{cid}' payload"
    return None


def validate_candidate_id_for_campaign(candidate_id: str, campaign_id: str) -> str | None:
    """Return an error if `candidate_id` carries a mismatched campaign prefix."""
    cand = str(candidate_id or "").strip().upper()
    cid = str(campaign_id or "").strip().lower()
    if not cand or not cid or not cand.startswith("CO-"):
        return None

    expected = expected_candidate_prefix(cid)
    if cid in {"boxabl-clipping", "santa-cruz"} and not cand.startswith(expected):
        return f"candidate_id {candidate_id!r} does not match expected prefix {expected!r} for campaign '{cid}'"

    for other_cid, other_prefix in _KNOWN_CAMPAIGN_PREFIXES.items():
        if other_cid != cid and cand.startswith(other_prefix):
            return f"candidate_id {candidate_id!r} belongs to campaign '{other_cid}', not '{cid}'"
    return None


def validate_source_and_campaign(
    *,
    campaign_id: str,
    declared_campaign_id: str = "",
    source_campaign_id: str = "",
    candidate_id: str = "",
    source_provider: str = "",
    source_url: str = "",
    source_file: str = "",
    text: str = "",
    dropbox_secret_used: str = "",
    source_policy: dict[str, Any] | None = None,
) -> list[str]:
    """Validate campaign provenance, candidate prefix, approved source URL, and foreign leaks."""
    issues: list[str] = []
    cid = str(campaign_id or "").strip().lower()
    if not cid:
        return ["Missing campaign_id for isolation validation"]

    for label, val in (
        ("campaign_id", declared_campaign_id),
        ("source_campaign_id", source_campaign_id),
    ):
        cleaned = str(val or "").strip().lower()
        if cleaned and cleaned != cid:
            issues.append(f"{label} mismatch: expected '{cid}', got {val!r}")

    cand_err = validate_candidate_id_for_campaign(candidate_id, cid)
    if cand_err:
        issues.append(cand_err)

    policy = source_policy if source_policy is not None else load_campaign_source_policy(cid)
    approved_urls = list(policy.get("approved_urls") or [])
    policy_provider = str(policy.get("provider") or "").strip().lower()
    allowed_fallback = str(policy.get("dropbox_fallback_secret") or _CAMPAIGN_ALLOWED_FALLBACK_SECRETS.get(cid, "")).strip()
    prov = str(source_provider or "").strip().lower()
    secret_used = str(dropbox_secret_used or "").strip()

    if policy_provider == "youtube" and prov in {"dropbox", "dropbox_fallback"}:
        if not allowed_fallback:
            issues.append(f"Dropbox fallback source is forbidden for '{cid}'")
        elif secret_used and secret_used != allowed_fallback:
            issues.append(
                f"Dropbox fallback secret {secret_used!r} does not match '{cid}' policy ({allowed_fallback!r})"
            )

    url = str(source_url or "").strip()
    if url and approved_urls and not is_approved_youtube_url(url, approved_urls):
        issues.append(f"source_url {url!r} is not in campaigns/{cid}.yaml source.approved_urls")

    leak = detect_foreign_campaign_leak(
        campaign_id=cid,
        text=text,
        source_provider=prov,
        source_file=source_file,
        source_url=url,
        dropbox_secret_used=secret_used,
    )
    if leak:
        issues.append(leak)

    return issues
