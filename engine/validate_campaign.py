#!/usr/bin/env python3
"""Validate one campaign's source, content, output and publishing safeguards."""
from pathlib import Path
import os, re, sys
try:
    import yaml
except ImportError:
    yaml = None

def fail(message):
    print("ERROR:", message); sys.exit(1)
def require(ok, message):
    if not ok: fail(message)
def is_number(x):
    return isinstance(x, (int, float)) and not isinstance(x, bool)

def main():
    if yaml is None:
        fail("PyYAML is not installed.")
    cid = os.getenv("CAMPAIGN_ID", "boxabl-clipping").strip()
    require(bool(re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", cid)), "Invalid campaign ID")
    root = Path(__file__).resolve().parents[1]
    path = root / "campaigns" / f"{cid}.yaml"
    require(path.is_file(), f"Campaign not found: {cid}")
    try:
        cfg = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as exc:
        fail(f"Invalid YAML: {exc}")
    require(isinstance(cfg, dict) and cfg.get("schema_version") == 1, "Invalid campaign schema")
    names = ("campaign", "source", "platforms", "content", "requirements", "caption", "submission",
             "output", "storage", "publishing", "safety")
    for name in names: require(isinstance(cfg.get(name), dict), f"Missing/invalid section: {name}")
    c, s, platforms, content, req, caption, submission, out, storage, pub, safety = [cfg[x] for x in names]
    require(c.get("id") == cid and c.get("active") is True, "Campaign ID mismatch or inactive")
    provider = s.get("provider")
    if provider == "dropbox":
        require(s.get("official_folder_only") is True, "Only authorized Dropbox source folders are supported")
        require(isinstance(s.get("secret_name"), str) and re.fullmatch(r"[A-Z][A-Z0-9_]*", s["secret_name"]), "Invalid Dropbox secret name")
    elif provider == "youtube":
        require(s.get("official_sources_only") is True, "Only authorized YouTube campaign sources are supported")
        approved_urls = s.get("approved_urls")
        approved_channel = str(s.get("approved_channel") or "").strip()
        require(isinstance(approved_urls, list) and all(isinstance(u, str) and u.startswith("https://") for u in approved_urls), "Invalid YouTube approved_urls")
        require(bool(approved_urls) or approved_channel.startswith("https://"), "At least one approved YouTube URL or channel is required")
        if "dropbox_fallback_secret" in s and s["dropbox_fallback_secret"]:
            require(isinstance(s["dropbox_fallback_secret"], str) and re.fullmatch(r"[A-Z][A-Z0-9_]*", s["dropbox_fallback_secret"]), "Invalid dropbox_fallback_secret name")
    else:
        fail(f"Unsupported source provider: {provider!r}")
    require(s.get("external_footage_allowed") is False, "External footage must remain disabled")
    enabled = []
    for name in ("instagram", "youtube", "tiktok"):
        block = platforms.get(name)
        require(isinstance(block, dict), f"Missing platform block: {name}")
        if block.get("enabled") is True:
            require(isinstance(block.get("handle"), str) and block["handle"].startswith("@"), f"Invalid campaign handle: {name}")
            enabled.append(name)
    require(enabled, "No campaign platform is enabled")
    audience, engagement = req.get("minimum_tier1_audience_percent"), req.get("minimum_engagement_percent")
    require(is_number(audience) and 0 <= audience <= 100, "Invalid Tier-1 audience threshold")
    require(is_number(engagement) and 0 <= engagement <= 100, "Invalid engagement threshold")
    require(req.get("demographics_required") is True, "Demographic verification must remain enabled")
    require(isinstance(req.get("visible_likes_required"), bool), "visible_likes_required must be explicit")
    require(isinstance(req.get("minimum_post_lifetime_days"), int) and req["minimum_post_lifetime_days"] >= 0, "Invalid post lifetime")
    require(content.get("one_clear_business_lesson") is True, "Business lesson requirement missing")
    require(content.get("comments_allowed") is False, "Commenting must remain disabled")
    require(content.get("profanity_allowed") is False and content.get("clickbait_allowed") is False, "Prohibited content rules missing")
    for key in ("width", "height", "fps"):
        require(isinstance(out.get(key), int) and out[key] > 0, f"Invalid output {key}")
    require(out.get("width") == 1080 and out.get("height") == 1920, "Output must be 1080x1920")
    minimum = out.get("min_duration_seconds") if out.get("min_duration_seconds") is not None else out.get("minimum_duration_seconds", 30)
    maximum = out.get("max_duration_seconds") if out.get("max_duration_seconds") is not None else out.get("maximum_duration_seconds", 60)
    require(is_number(minimum) and is_number(maximum) and 3 <= minimum <= maximum <= 180, "Invalid clip duration limits")
    require(storage.get("persistent_video_storage") is False and storage.get("cleanup_after_processing") is True, "Temporary runner storage and cleanup must remain enabled")
    require(safety.get("automatic_publishing") is False and safety.get("automatic_commenting") is False and safety.get("human_approval_required") is True, "Publishing/commenting must remain manual")
    require(pub.get("enabled") is True and pub.get("live_publish_requires_workflow_confirmation") is True, "Publishing must stay approval-gated")
    destinations = pub.get("destinations")
    require(isinstance(destinations, dict), "Explicit publishing destinations required")
    for name in ("youtube", "facebook"):
        block = destinations.get(name)
        require(isinstance(block, dict) and isinstance(block.get("enabled"), bool), f"Destination {name} must explicitly enable/disable")
    if "instagram" in destinations:
        ig_block = destinations.get("instagram")
        require(isinstance(ig_block, dict) and isinstance(ig_block.get("enabled"), bool), "Destination instagram must explicitly enable/disable")
        if ig_block.get("enabled") and pub.get("instagram_graph_api_version"):
            require(bool(re.fullmatch(r"v[0-9]+\.[0-9]+", str(pub.get("instagram_graph_api_version", "")))), "Invalid Instagram Graph API version")
    if destinations["youtube"]["enabled"]:
        require(isinstance(destinations["youtube"].get("publisher_channel_id"), str), "YouTube publisher_channel_id must be a string; leave blank until verified")
    if destinations["facebook"]["enabled"]:
        require(bool(re.fullmatch(r"v[0-9]+\.[0-9]+", str(pub.get("facebook_graph_api_version", "")))), "Set a verified Graph API version before enabling Facebook")
    require(submission.get("approval_required") is True, "Submission approval must remain mandatory")
    if "draft_pre_approval_required" in submission:
        require(isinstance(submission.get("draft_pre_approval_required"), bool), "submission.draft_pre_approval_required must be a boolean")
    if "draft_pre_approved" in submission:
        require(isinstance(submission.get("draft_pre_approved"), bool), "submission.draft_pre_approved must be a boolean")
    if caption.get("client_tags_required") is True:
        require(bool(caption.get("required_client_tags")), "Required client tags must be configured")
    if cid == "boxabl-clipping":
        req_tags = [str(t).strip() for t in (caption.get("required_client_tags") or [])]
        require("@boxabl" in req_tags, "BOXABL campaign must require @boxabl tag")
        require(caption.get("brand_name") == "BOXABL" and content.get("exact_brand_spelling") == "BOXABL", "BOXABL must be spelled in all caps")
        require(caption.get("strip_urls") is False, "BOXABL campaign must preserve boxabl.com and @boxabl")
        require(submission.get("draft_pre_approval_required") is False, "BOXABL campaign keeps draft_pre_approval_required disabled")
        blocked_lower = {str(k).strip().lower() for k in (content.get("blocked_keywords") or [])}
        require({"kanye", "kanye west", "stock", "ticker"}.issubset(blocked_lower), "BOXABL campaign must block Kanye West and stock/ticker keywords")
    print("===== CLIPORBIT CAMPAIGN VALIDATION PASSED =====")
    print(f"Campaign: {cid}")
    print(f"Content platforms in brief: {', '.join(enabled)}")
    if provider == "dropbox":
        print(f"Dropbox secret: {s['secret_name']}")
    else:
        print(f"YouTube channel: {s.get('approved_channel', '')} | approved URLs: {len(s.get('approved_urls') or [])}")
    print(f"Audience: {audience}% | engagement: {engagement}%")
    print(f"Output: {out['width']}x{out['height']} @ {out['fps']} FPS")
    print("Temporary cloud storage | human review required | automatic publishing/comments disabled")
    print("Destinations:", ", ".join(k for k,v in destinations.items() if v.get("enabled")))
    print("Submission method confirmed:", submission.get("method_confirmed"))
    print("CTA configured:", bool(caption.get("episode_cta_text")))
    print("Disclosure configured:", bool(caption.get("advertising_disclosure_text")))
if __name__ == "__main__": main()
