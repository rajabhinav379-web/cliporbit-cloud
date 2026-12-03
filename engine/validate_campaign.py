
#!/usr/bin/env python3
"""Validate campaign configuration before cloud processing."""

from pathlib import Path
import os
import re
import sys

try:
    import yaml
except ImportError:
    print("ERROR: PyYAML is not installed.")
    sys.exit(1)


def fail(message: str) -> None:
    print(f"ERROR: {message}")
    sys.exit(1)


def require(condition: bool, message: str) -> None:
    if not condition:
        fail(message)


def is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def main() -> None:
    campaign_id = os.getenv("CAMPAIGN_ID", "first-press").strip()

    require(
        bool(re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", campaign_id)),
        "Invalid campaign ID."
    )

    root = Path(__file__).resolve().parents[1]
    config_path = root / "campaigns" / f"{campaign_id}.yaml"

    require(config_path.is_file(), f"Campaign not found: {campaign_id}")

    try:
        with config_path.open(encoding="utf-8") as file:
            config = yaml.safe_load(file)
    except yaml.YAMLError as exc:
        fail(f"Invalid YAML: {exc}")

    require(isinstance(config, dict), "Invalid configuration.")

    require(config.get("schema_version") == 1, "Unsupported schema version.")

    sections = (
        "campaign", "source", "platforms", "content",
        "requirements", "caption", "submission",
        "output", "storage", "safety"
    )

    for section in sections:
        require(
            isinstance(config.get(section), dict),
            f"Missing or invalid section: {section}"
        )

    campaign = config["campaign"]
    source = config["source"]
    platforms = config["platforms"]
    content = config["content"]
    requirements = config["requirements"]
    caption = config["caption"]
    submission = config["submission"]
    output = config["output"]
    storage = config["storage"]
    safety = config["safety"]

    require(campaign.get("id") == campaign_id, "Campaign ID mismatch.")
    require(campaign.get("active") is True, "Campaign is inactive.")

    # Authorized source restrictions.
    require(source.get("provider") == "dropbox", "Unsupported source provider.")
    require(source.get("official_folder_only") is True,
            "Official source-folder restriction missing.")
    require(source.get("external_footage_allowed") is False,
            "External footage must remain disabled.")

    secret_name = source.get("secret_name")
    require(
        isinstance(secret_name, str)
        and bool(re.fullmatch(r"[A-Z][A-Z0-9_]*", secret_name)),
        "Invalid source secret name."
    )

    # Platform validation.
    enabled_platforms = []

    for name in ("instagram", "youtube", "tiktok"):
        platform = platforms.get(name)
        require(isinstance(platform, dict), f"Missing platform: {name}")

        if platform.get("enabled") is True:
            handle = platform.get("handle")
            require(
                isinstance(handle, str) and handle.startswith("@"),
                f"Invalid handle for {name}."
            )
            enabled_platforms.append(name)

    require(enabled_platforms, "No platforms enabled.")

    # Campaign requirements.
    audience = requirements.get("minimum_tier1_audience_percent")
    engagement = requirements.get("minimum_engagement_percent")

    require(is_number(audience) and 0 <= audience <= 100,
            "Invalid audience percentage.")
    require(is_number(engagement) and 0 <= engagement <= 100,
            "Invalid engagement percentage.")
    require(requirements.get("demographics_required") is True,
            "Demographic verification must remain enabled.")
    require(content.get("one_clear_business_lesson") is True,
            "Business lesson requirement missing.")
    require(content.get("comments_allowed") is False,
            "Campaign commenting restriction must remain disabled.")

    # Output validation.
    for key in ("width", "height", "fps"):
        value = output.get(key)
        require(
            isinstance(value, int) and not isinstance(value, bool) and value > 0,
            f"Invalid output setting: {key}"
        )

    require(output.get("width") == 1080, "Expected 1080px width.")
    require(output.get("height") == 1920, "Expected 1920px height.")

    # Temporary storage and publishing safeguards.
    require(storage.get("persistent_video_storage") is False,
            "Persistent video storage must be disabled.")
    require(storage.get("cleanup_after_processing") is True,
            "Temporary-file cleanup must be enabled.")

    require(safety.get("automatic_publishing") is False,
            "Automatic publishing must remain disabled.")
    require(safety.get("automatic_commenting") is False,
            "Automatic commenting must remain disabled.")
    require(safety.get("human_approval_required") is True,
            "Human approval is mandatory.")

    print("\n===== CLIPORBIT CAMPAIGN VALIDATION =====")
    print(f"Campaign: {campaign_id}")
    print(f"Platforms: {', '.join(enabled_platforms)}")
    print(f"Authorized source: {source['provider']}")
    print(f"Audience threshold: {audience}%")
    print(f"Engagement threshold: {engagement}%")
    print(f"Output: {output['width']}x{output['height']} @ {output['fps']} FPS")
    print("Storage: temporary cloud storage")
    print("Human approval: REQUIRED")
    print("Automatic publishing: DISABLED")
    print("Automatic commenting: DISABLED")
    print(f"Submission method confirmed: {submission.get('method_confirmed')}")
    print(f"Disclosure status: {caption.get('advertising_disclosure')}")
    print("\nCAMPAIGN CONFIGURATION VALIDATION PASSED")


if __name__ == "__main__":
    main()
