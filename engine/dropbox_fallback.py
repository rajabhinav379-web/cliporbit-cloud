#!/usr/bin/env python3
"""Fallback source downloader from a Dropbox shared URL (direct MP4 or folder ZIP).

Used when YouTube download (yt-dlp) fails (for example due to bot checks).
Forces dl=1 on SANTA_CRUZ_DROPBOX_URL or DROPBOX_FOLDER_URL, extracts
santa-cruz-source-video.mp4 and santa-cruz-source-audio.m4a when zipped,
and merges them with ffmpeg into the target output MP4.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path

MAX_DOWNLOAD_BYTES = 1_500_000_000  # 1.5 GB safety cap

CAMPAIGN_DROPBOX_ENV_KEYS: dict[str, tuple[str, ...]] = {
    "boxabl-clipping": ("BOXABL_DROPBOX_URL",),
    "santa-cruz": ("SANTA_CRUZ_DROPBOX_URL", "DROPBOX_FOLDER_URL"),
}


def redact_url(text: object, secrets: list[str]) -> str:
    out = str(text)
    for secret in secrets:
        if secret:
            out = out.replace(secret, "[REDACTED]")
    return out


def normalize_dropbox_dl_url(raw_url: str) -> str:
    """Normalize a Dropbox share URL so dl=1 is forced while preserving other query params."""
    cleaned = str(raw_url or "").strip()
    if not cleaned.startswith("https://"):
        raise ValueError("Dropbox fallback URL must use HTTPS")
    parts = urllib.parse.urlsplit(cleaned)
    query_items = [(k, v) for k, v in urllib.parse.parse_qsl(parts.query, keep_blank_values=True) if k != "dl"]
    query_items.append(("dl", "1"))
    new_query = urllib.parse.urlencode(query_items)
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, new_query, ""))


def download_file(url: str, dest: Path, secrets: list[str], max_bytes: int = MAX_DOWNLOAD_BYTES) -> int:
    """Stream-download `url` to `dest` with bounded size and secret redaction."""
    req = urllib.request.Request(url, headers={"User-Agent": "ClipOrbit-Studio"})
    total = 0
    try:
        with urllib.request.urlopen(req, timeout=180) as resp:
            with dest.open("wb") as handle:
                while True:
                    chunk = resp.read(1024 * 1024)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > max_bytes:
                        raise RuntimeError("Dropbox fallback download exceeded size limit")
                    handle.write(chunk)
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"Dropbox fallback HTTP {exc.code}") from None
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise RuntimeError(
            f"Dropbox fallback network error ({type(exc).__name__}): {redact_url(exc, secrets)}"
        ) from None

    if total == 0:
        raise RuntimeError("Dropbox fallback downloaded an empty file")
    return total


def _safe_extract_member(zf: zipfile.ZipFile, member: zipfile.ZipInfo, dest_path: Path) -> None:
    if member.is_dir():
        raise ValueError("Expected file entry in zip")
    with zf.open(member, "r") as src, dest_path.open("wb") as dst:
        shutil.copyfileobj(src, dst)


def merge_video_audio(video_path: Path, audio_path: Path, output_path: Path) -> None:
    """Merge video and audio tracks with ffmpeg into a faststart MP4."""
    if not shutil.which("ffmpeg"):
        raise RuntimeError("ffmpeg is required to merge Dropbox video and audio files")
    output_path.parent.mkdir(parents=True, exist_ok=True)
    base_cmd = [
        "ffmpeg",
        "-nostdin",
        "-hide_banner",
        "-loglevel",
        "error",
        "-y",
        "-i",
        str(video_path),
        "-i",
        str(audio_path),
        "-map",
        "0:v:0",
        "-map",
        "1:a:0",
        "-shortest",
        "-movflags",
        "+faststart",
    ]
    try:
        subprocess.run(
            [*base_cmd, "-c:v", "copy", "-c:a", "copy", str(output_path)],
            check=True,
            capture_output=True,
            text=True,
        )
    except subprocess.CalledProcessError:
        subprocess.run(
            [*base_cmd, "-c:v", "copy", "-c:a", "aac", "-b:a", "128k", str(output_path)],
            check=True,
            capture_output=True,
            text=True,
        )


def process_downloaded_payload(
    downloaded: Path,
    output_path: Path,
    *,
    campaign_id: str = "",
    file_index: int = 0,
) -> str:
    """Handle either a Dropbox folder ZIP or a direct MP4 download into `output_path`."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    cid = str(campaign_id or "").strip().lower()

    if zipfile.is_zipfile(downloaded):
        with tempfile.TemporaryDirectory(prefix="cliporbit-dbx-extract-") as extract_dir:
            extract_root = Path(extract_dir)
            with zipfile.ZipFile(downloaded, "r") as zf:
                members = [
                    m for m in zf.infolist()
                    if not m.is_dir()
                    and not m.filename.startswith("__MACOSX/")
                    and ".." not in Path(m.filename).parts
                    and not Path(m.filename).is_absolute()
                ]
                by_name = {Path(m.filename).name: m for m in members}
                video_member = by_name.get("santa-cruz-source-video.mp4")
                audio_member = by_name.get("santa-cruz-source-audio.m4a")
                if cid and cid != "santa-cruz" and (
                    video_member is not None
                    or audio_member is not None
                    or any("santa-cruz" in m.filename.lower() or "santacruz" in m.filename.lower() for m in members)
                ):
                    raise RuntimeError(
                        f"Refusing cross-campaign Dropbox ZIP containing santa-cruz media for campaign '{cid}'"
                    )

                if video_member is not None and audio_member is not None:
                    tmp_video = extract_root / "santa-cruz-source-video.mp4"
                    tmp_audio = extract_root / "santa-cruz-source-audio.m4a"
                    _safe_extract_member(zf, video_member, tmp_video)
                    _safe_extract_member(zf, audio_member, tmp_audio)
                    merge_video_audio(tmp_video, tmp_audio, output_path)
                    return "zip_merged_video_audio"

                if video_member is not None:
                    _safe_extract_member(zf, video_member, output_path)
                    return "zip_video_only"

                mp4_members = sorted(
                    (m for m in members if Path(m.filename).name.lower().endswith(".mp4")),
                    key=lambda m: Path(m.filename).name.lower(),
                )
                if mp4_members:
                    chosen = mp4_members[file_index % len(mp4_members)]
                    _safe_extract_member(zf, chosen, output_path)
                    return "zip_fallback_mp4"

                raise RuntimeError(
                    "Dropbox ZIP archive did not contain santa-cruz-source-video.mp4 or any .mp4 file"
                )

    head = downloaded.read_bytes()[:512].lstrip().lower()
    if head.startswith(b"<!doctype html") or head.startswith(b"<html"):
        raise RuntimeError("Dropbox fallback returned an HTML page instead of media/zip")

    shutil.move(str(downloaded), str(output_path))
    return "direct_mp4"


def resolve_campaign_dropbox_url_with_key(
    campaign_id: str = "",
    raw_url: str | None = None,
) -> tuple[str, str]:
    """Resolve `(url, env_key_name)` strictly scoped to `campaign_id` when specified."""
    cid = str(campaign_id or "").strip().lower()
    if raw_url is not None:
        resolved = raw_url.strip()
        if not resolved:
            raise RuntimeError("Dropbox fallback URL is empty")
        key_hint = (CAMPAIGN_DROPBOX_ENV_KEYS.get(cid) or ("",))[0]
        return resolved, key_hint

    if cid:
        allowed_keys = CAMPAIGN_DROPBOX_ENV_KEYS.get(cid)
        if not allowed_keys:
            raise RuntimeError(
                f"YouTube download failed for campaign '{cid}'; cross-campaign Dropbox fallback is blocked "
                f"(use only campaigns/{cid}.yaml approved YouTube URLs)"
            )
        for env_key in allowed_keys:
            val = os.getenv(env_key, "").strip()
            if val:
                return val, env_key
        raise RuntimeError(
            f"YouTube download failed for campaign '{cid}' and none of {', '.join(allowed_keys)} is set"
        )

    for env_key in ("BOXABL_DROPBOX_URL", "SANTA_CRUZ_DROPBOX_URL", "DROPBOX_FOLDER_URL"):
        val = os.getenv(env_key, "").strip()
        if val:
            return val, env_key
    raise RuntimeError(
        "YouTube download failed and neither BOXABL_DROPBOX_URL, SANTA_CRUZ_DROPBOX_URL, nor DROPBOX_FOLDER_URL is set"
    )


def resolve_campaign_dropbox_url(campaign_id: str = "", raw_url: str | None = None) -> str:
    """Resolve Dropbox fallback URL strictly scoped to `campaign_id` when specified."""
    url, _ = resolve_campaign_dropbox_url_with_key(campaign_id=campaign_id, raw_url=raw_url)
    return url


def run_fallback(
    output_path: Path,
    raw_url: str | None = None,
    *,
    campaign_id: str = "",
    file_index: int = 0,
    provenance_file: Path | None = None,
) -> str:
    """Download from campaign-scoped Dropbox fallback URL into `output_path`."""
    resolved, secret_key_used = resolve_campaign_dropbox_url_with_key(campaign_id=campaign_id, raw_url=raw_url)
    dl_url = normalize_dropbox_dl_url(resolved)
    secrets = [resolved, dl_url]

    with tempfile.TemporaryDirectory(prefix="cliporbit-dbx-dl-") as tmp_dir:
        downloaded = Path(tmp_dir) / "dropbox-payload.bin"
        try:
            byte_count = download_file(dl_url, downloaded, secrets)
            mode = process_downloaded_payload(
                downloaded,
                output_path,
                campaign_id=campaign_id,
                file_index=file_index,
            )
        except Exception as exc:
            raise RuntimeError(redact_url(exc, secrets)) from None

    if not output_path.is_file() or output_path.stat().st_size <= 0:
        raise RuntimeError("Dropbox fallback failed to produce a non-empty output MP4")

    if provenance_file is not None and provenance_file.is_file():
        prov = json.loads(provenance_file.read_text(encoding="utf-8"))
        prov["source_provider"] = "dropbox_fallback"
        if secret_key_used:
            prov["dropbox_secret_used"] = secret_key_used
        prov["dropbox_mode"] = mode
        provenance_file.write_text(json.dumps(prov, indent=2), encoding="utf-8")

    print(
        f"Dropbox fallback succeeded ({mode}): downloaded {byte_count:,} bytes -> "
        f"{output_path} ({output_path.stat().st_size:,} bytes)"
    )
    return mode


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", required=True, type=Path, help="Destination MP4 file path")
    parser.add_argument(
        "--campaign-id",
        default=os.getenv("CAMPAIGN_ID", ""),
        help="Campaign ID used to strictly isolate Dropbox fallback sources",
    )
    parser.add_argument(
        "--file-index",
        type=int,
        default=0,
        help="Zero-based index when selecting from multiple MP4s in a Dropbox ZIP",
    )
    parser.add_argument(
        "--provenance-file",
        type=Path,
        default=None,
        help="Optional source-provenance.json path to update with dropbox_fallback metadata",
    )
    args = parser.parse_args(argv)

    raw_urls = [
        os.getenv("BOXABL_DROPBOX_URL", "").strip(),
        os.getenv("SANTA_CRUZ_DROPBOX_URL", "").strip(),
        os.getenv("DROPBOX_FOLDER_URL", "").strip(),
    ]
    secrets = [u for u in raw_urls if u]
    try:
        run_fallback(
            args.output,
            campaign_id=args.campaign_id,
            file_index=args.file_index,
            provenance_file=args.provenance_file,
        )
        return 0
    except Exception as exc:
        print(f"ERROR: {redact_url(exc, secrets)}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
