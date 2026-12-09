#!/usr/bin/env python3
"""Dry-run or publish explicitly approved and eligible ClipOrbit videos."""
from __future__ import annotations
import argparse, base64, http.client, json, os, re, shutil, ssl, subprocess, sys, tempfile, time, urllib.error, urllib.parse, urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from engine.send_telegram_review import (  # noqa: E402
    MAX_MESSAGE_CHARS,
    encode_multipart_form,
    redact_secrets,
    send_package_to_telegram,
    telegram_request,
    truncate_text,
)

def read_json(path: Path) -> dict[str, Any]:
    if not path.is_file(): raise ValueError(f"Required file missing: {path}")
    return json.loads(path.read_text(encoding="utf-8"))

def gh_api(url: str, token: str, method: str = "GET", body: dict[str, Any] | None = None):
    req=urllib.request.Request(url,data=json.dumps(body).encode() if body is not None else None,method=method,
      headers={"Authorization":f"Bearer {token}","Accept":"application/vnd.github+json",
      "X-GitHub-Api-Version":"2022-11-28","Content-Type":"application/json","User-Agent":"ClipOrbit-Studio"})
    try:
      with urllib.request.urlopen(req,timeout=30) as r:
        raw=r.read().decode(); return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
      if e.code==404:return None
      raise RuntimeError(f"GitHub publishing ledger HTTP {e.code}: {e.read().decode(errors='replace')[:300]}")

def load_ledger(repo,token,campaign):
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+",repo): raise ValueError("Invalid GITHUB_REPOSITORY")
    path=f"publishing/{campaign}.json"; url=f"https://api.github.com/repos/{repo}/contents/{path}"
    old=gh_api(url+"?ref=main",token)
    if old is None:return {"schema_version":1,"campaign_id":campaign,"uploads":{}},None,url
    ledger=json.loads(base64.b64decode(old["content"]).decode())
    if ledger.get("campaign_id")!=campaign: raise ValueError("Publishing ledger campaign mismatch")
    return ledger,old.get("sha"),url

def save_ledger(ledger,token,url,sha):
    body={"message":f"Update ClipOrbit publishing ledger for {ledger['campaign_id']}",
          "content":base64.b64encode(json.dumps(ledger,indent=2).encode()).decode(),"branch":"main"}
    if sha:body["sha"]=sha
    result=gh_api(url,token,"PUT",body)
    newsha=(result or {}).get("content",{}).get("sha")
    if not newsha:raise RuntimeError("GitHub did not confirm publishing ledger save")
    return newsha

def eligibility_issues(campaign,record):
    issues=[]; req=campaign.get("requirements",{})
    if record.get("verified") is not True:return ["Campaign/channel eligibility is not manually verified"]
    for k,label in [
      ("creator_country_eligible","Creator country eligibility is not confirmed"),
      ("payout_method_verified","Indian payout/withdrawal method is not verified"),
      ("kyc_requirements_reviewed","Campaign KYC terms have not been reviewed"),
      ("source_and_reuse_terms_reviewed","Source footage/reuse licensing terms have not been reviewed")]:
      if record.get(k) is not True:issues.append(label)
    try: tier=float(record["tier1_audience_percent"]); engagement=float(record["engagement_percent"]); days=int(record["minimum_post_lifetime_days"])
    except (KeyError,TypeError,ValueError):return issues+["Eligibility metrics are incomplete"]
    if tier<float(req.get("minimum_tier1_audience_percent",0)):issues.append("Tier-1 audience is below campaign minimum")
    if engagement<float(req.get("minimum_engagement_percent",0)):issues.append("Engagement is below campaign minimum")
    if req.get("visible_likes_required") is True and record.get("visible_likes") is not True:issues.append("Visible likes not verified")
    if req.get("demographics_required") is True and record.get("demographics_verified") is not True:issues.append("Audience demographics not verified")
    if days<int(req.get("minimum_post_lifetime_days",0)):issues.append("Post lifetime commitment is too short")
    return issues

def ffprobe(path):
    raw=subprocess.run(["ffprobe","-v","error","-show_entries","format=duration:stream=codec_type,width,height","-of","json",str(path)],check=True,text=True,capture_output=True).stdout
    d=json.loads(raw); v=next((x for x in d.get("streams",[]) if x.get("codec_type")=="video"),{})
    a=next((x for x in d.get("streams",[]) if x.get("codec_type")=="audio"),None)
    return {"duration":float(d.get("format",{}).get("duration",0) or 0),"width":int(v.get("width",0) or 0),"height":int(v.get("height",0) or 0),"audio":bool(a)}

def metadata(clip,campaign):
    cap=campaign.get("caption",{})
    title=re.sub(r"\s+"," ",str(clip.get("hook_idea") or clip.get("title") or clip["candidate_id"])).strip()[:95]
    pieces=[str(clip.get("transcript_excerpt","")).strip(),str(cap.get("episode_cta_text","")).strip(),
      str(cap.get("advertising_disclosure_text","")).strip()," ".join(map(str,cap.get("required_client_tags",[])))]
    return title,"\n\n".join(x for x in pieces if x)[:4900]

def upload_youtube(path,title,description,campaign):
    try:
      from google.oauth2.credentials import Credentials
      from googleapiclient.discovery import build
      from googleapiclient.http import MediaFileUpload
    except ImportError as e:raise RuntimeError("YouTube upload dependencies missing") from e
    creds=Credentials(token=None,refresh_token=os.environ["YOUTUBE_REFRESH_TOKEN"],
      token_uri="https://oauth2.googleapis.com/token",client_id=os.environ["YOUTUBE_CLIENT_ID"],
      client_secret=os.environ["YOUTUBE_CLIENT_SECRET"],
      scopes=["https://www.googleapis.com/auth/youtube.upload","https://www.googleapis.com/auth/youtube.readonly"])
    api=build("youtube","v3",credentials=creds,cache_discovery=False)
    channel=api.channels().list(part="id",mine=True,maxResults=1).execute().get("items",[])
    expected=str(campaign.get("publishing",{}).get("destinations",{}).get("youtube",{}).get("publisher_channel_id",""))
    if len(channel)!=1 or not expected or channel[0].get("id")!=expected:
      raise RuntimeError("YouTube OAuth account does not match configured campaign channel ID")
    privacy=str(campaign.get("publishing",{}).get("youtube_privacy_status","public"))
    if privacy not in {"private","unlisted","public"}:raise ValueError("Invalid YouTube privacy status")
    body={"snippet":{"title":title,"description":description,"categoryId":"22"},"status":{"privacyStatus":privacy}}
    media=MediaFileUpload(str(path),mimetype="video/mp4",resumable=True,chunksize=8*1024*1024)
    req=api.videos().insert(part="snippet,status",body=body,media_body=media,notifySubscribers=False)
    response=None
    while response is None:
      status,response=req.next_chunk()
      if status:print(f"YouTube upload {int(status.progress()*100)}%")
    vid=response.get("id")
    if not vid:raise RuntimeError("YouTube returned no video ID after upload")
    return {"video_id":vid,"url":f"https://www.youtube.com/watch?v={vid}","privacy":privacy,"status":"uploaded"}

def upload_facebook(path,title,description,campaign):
    try:import requests
    except ImportError as e:raise RuntimeError("requests dependency missing") from e
    version=str(campaign.get("publishing",{}).get("facebook_graph_api_version","")).strip()
    if not re.fullmatch(r"v[0-9]+\.[0-9]+",version):raise ValueError("Set a Meta Graph API version after verifying the current supported version")
    page=os.environ["FACEBOOK_PAGE_ID"]; token=os.environ["FACEBOOK_PAGE_ACCESS_TOKEN"]
    base=f"https://graph.facebook.com/{version}/{page}/video_reels"
    start=requests.post(base,data={"upload_phase":"start","access_token":token},timeout=60);start.raise_for_status()
    session=start.json(); vid=str(session.get("video_id","")); upload_url=str(session.get("upload_url",""))
    if not vid or not upload_url.startswith("https://"):raise RuntimeError("Meta returned an invalid Reel upload session")
    with path.open("rb") as f:
      result=requests.post(upload_url,data=f,headers={"Authorization":f"OAuth {token}","offset":"0",
        "file_size":str(path.stat().st_size),"Content-Type":"application/octet-stream"},timeout=(60,900))
    result.raise_for_status()
    if result.json().get("success") is not True:raise RuntimeError("Meta binary upload was not confirmed")
    finish=requests.post(base,data={"upload_phase":"finish","video_id":vid,"video_state":"PUBLISHED",
      "title":title,"description":description,"access_token":token},timeout=120)
    finish.raise_for_status()
    if finish.json().get("success") is not True:raise RuntimeError("Meta publishing phase was not confirmed")
    return {"video_id":vid,"status":"publish_requested","note":"Check Page content for final processing status"}

INSTAGRAM_GRAPH_API_VERSION = "v22.0"
INSTAGRAM_POLL_INTERVAL_SECONDS = 5.0
INSTAGRAM_MAX_WAIT_SECONDS = 300.0
ALLOWED_PUBLIC_VIDEO_CONTENT_TYPES = ("video/mp4", "application/octet-stream")


def _publish_secrets() -> list[str]:
    return [
        os.getenv(k, "").strip()
        for k in (
            "GITHUB_TOKEN",
            "YOUTUBE_CLIENT_SECRET",
            "YOUTUBE_REFRESH_TOKEN",
            "FACEBOOK_PAGE_ACCESS_TOKEN",
            "INSTAGRAM_ACCESS_TOKEN",
            "TELEGRAM_BOT_TOKEN",
            "TELEGRAM_CHAT_ID",
        )
        if os.getenv(k, "").strip()
    ]


def _http_raw(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    data: bytes | None = None,
    timeout: int = 60,
    secrets: list[str] | None = None,
    follow_redirects: bool = False,
) -> tuple[int, dict[str, str], str]:
    """Perform an HTTP request returning (status_code, lowercased_headers, body_text)."""
    req_headers = {"User-Agent": "ClipOrbit-Studio"}
    if headers:
        req_headers.update(headers)
    secret_list = secrets if secrets is not None else _publish_secrets()
    current_url = url
    max_hops = 5 if follow_redirects else 0

    for _ in range(max_hops + 1):
        parsed = urllib.parse.urlparse(current_url)
        host = parsed.netloc
        safe_url = redact_secrets(f"{parsed.scheme}://{parsed.netloc}{parsed.path}", secret_list)
        try:
            try:
                import requests

                resp = requests.request(
                    method=method,
                    url=current_url,
                    headers=req_headers,
                    data=data,
                    timeout=timeout,
                    allow_redirects=follow_redirects,
                )
                return (
                    resp.status_code,
                    {str(k).lower(): str(v) for k, v in resp.headers.items()},
                    resp.text,
                )
            except ImportError:
                path_with_query = parsed.path or "/"
                if parsed.query:
                    path_with_query = f"{path_with_query}?{parsed.query}"
                conn_cls = (
                    http.client.HTTPSConnection
                    if parsed.scheme == "https"
                    else http.client.HTTPConnection
                )
                conn = (
                    conn_cls(host, timeout=timeout, context=ssl.create_default_context())
                    if parsed.scheme == "https"
                    else conn_cls(host, timeout=timeout)
                )
                try:
                    conn.request(method, path_with_query, body=data, headers=req_headers)
                    resp = conn.getresponse()
                    status_code = resp.status
                    resp_headers = {str(k).lower(): str(v) for k, v in resp.getheaders()}
                    body_text = "" if method == "HEAD" else resp.read().decode("utf-8", errors="replace")
                finally:
                    conn.close()
                if follow_redirects and status_code in {301, 302, 303, 307, 308}:
                    loc = resp_headers.get("location", "").strip()
                    if loc:
                        current_url = urllib.parse.urljoin(current_url, loc)
                        continue
                return status_code, resp_headers, body_text
        except Exception as exc:
            safe_err = redact_secrets(exc, secret_list)
            print(f"ERROR: {method} {safe_url} failed ({type(exc).__name__}): {safe_err}", file=sys.stderr)
            raise RuntimeError(
                f"HTTP error ({type(exc).__name__}) calling {host}: {safe_err}"
            ) from None

    raise RuntimeError(f"Too many redirects calling {current_url}")


def _http_json(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    data: bytes | None = None,
    timeout: int = 60,
    secrets: list[str] | None = None,
) -> dict[str, Any]:
    """Perform an HTTP request preserving exact header casing and logging full errors."""
    secret_list = secrets if secrets is not None else _publish_secrets()
    parsed = urllib.parse.urlparse(url)
    host = parsed.netloc
    safe_url = redact_secrets(f"{parsed.scheme}://{parsed.netloc}{parsed.path}", secret_list)

    status_code, resp_headers, raw = _http_raw(
        url,
        method=method,
        headers=headers,
        data=data,
        timeout=timeout,
        secrets=secret_list,
    )

    if status_code < 200 or status_code >= 300:
        safe_body = redact_secrets(raw, secret_list)
        x_fb_debug = redact_secrets(resp_headers.get("x-fb-debug", ""), secret_list)
        www_auth = redact_secrets(resp_headers.get("www-authenticate", ""), secret_list)
        payload_len = len(data) if data is not None else 0
        print(
            f"ERROR: {method} {safe_url} HTTP {status_code} | "
            f"file_size={payload_len} | "
            f"x-fb-debug={x_fb_debug or 'none'} | "
            f"www-authenticate={www_auth or 'none'} | "
            f"body={safe_body}",
            file=sys.stderr,
        )
        detail = f"HTTP {status_code} from {host}: {safe_body}"
        if x_fb_debug:
            detail += f" | x-fb-debug={x_fb_debug}"
        if www_auth:
            detail += f" | www-authenticate={www_auth}"
        raise RuntimeError(detail)

    try:
        return json.loads(raw) if raw.strip() else {}
    except json.JSONDecodeError as exc:
        safe_body = redact_secrets(raw, secret_list)
        print(f"ERROR: {method} {safe_url} invalid JSON (HTTP {status_code}): {safe_body}", file=sys.stderr)
        raise RuntimeError(f"Invalid JSON (HTTP {status_code}) from {host}: {exc}") from None


def _normalize_tmpfiles_url(raw_url: str) -> str:
    """Normalize https://tmpfiles.org/<id>/<name> to https://tmpfiles.org/dl/<id>/<name>."""
    cleaned = str(raw_url or "").strip()
    parsed = urllib.parse.urlparse(cleaned)
    if parsed.netloc.lower() == "tmpfiles.org":
        path = parsed.path or ""
        if not path.startswith("/dl/"):
            path = "/dl" + (path if path.startswith("/") else f"/{path}")
        return f"https://tmpfiles.org{path}"
    if cleaned.startswith("http://"):
        return "https://" + cleaned[len("http://"):]
    return cleaned


def verify_public_video_url(url: str) -> None:
    """Verify via HEAD request that a hosted video URL returns HTTP 200 and video content-type."""
    if not url.startswith("https://"):
        raise RuntimeError(f"Hosted video URL must use HTTPS: {url}")
    status_code, resp_headers, _ = _http_raw(
        url,
        method="HEAD",
        timeout=30,
        follow_redirects=True,
    )
    if status_code != 200:
        raise RuntimeError(f"HEAD {url} returned HTTP {status_code} (expected 200)")
    content_type = resp_headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if content_type not in ALLOWED_PUBLIC_VIDEO_CONTENT_TYPES:
        raise RuntimeError(
            f"HEAD {url} returned unsupported Content-Type {content_type or 'missing'!r}"
        )


def upload_temp_public_video(video_path: Path) -> str:
    """Upload MP4 to a temporary direct-download host and verify via HEAD."""
    if not video_path.is_file() or os.path.getsize(video_path) <= 0:
        raise ValueError(f"Temporary video missing or empty: {video_path}")

    body, content_type_header = encode_multipart_form(
        {},
        file_field="file",
        file_path=video_path,
        content_type="video/mp4",
    )

    hosts = (
        ("tmpfiles.org", "https://tmpfiles.org/api/v1/upload"),
        ("0x0.st", "https://0x0.st"),
        ("file.io", "https://file.io"),
    )
    errors: list[str] = []

    for host_name, upload_endpoint in hosts:
        try:
            status_code, _, raw = _http_raw(
                upload_endpoint,
                method="POST",
                headers={"Content-Type": content_type_header},
                data=body,
                timeout=300,
            )
            if status_code < 200 or status_code >= 300:
                raise RuntimeError(f"HTTP {status_code}: {raw[:300]}")

            if host_name == "tmpfiles.org":
                payload = json.loads(raw)
                raw_url = str((payload.get("data") or {}).get("url") or "").strip()
                direct_url = _normalize_tmpfiles_url(raw_url)
            elif host_name == "0x0.st":
                direct_url = raw.strip().splitlines()[0].strip() if raw.strip() else ""
            else:
                payload = json.loads(raw)
                if payload.get("success") is False:
                    raise RuntimeError(f"file.io rejected upload: {raw[:300]}")
                direct_url = str(payload.get("link") or "").strip()

            if not direct_url:
                raise RuntimeError(f"{host_name} returned no download URL")

            verify_public_video_url(direct_url)
            print(f"Hosted normalized Reel on {host_name}: {direct_url}")
            return direct_url
        except Exception as exc:
            err_msg = f"{host_name}: {exc}"
            errors.append(err_msg)
            print(f"WARNING: Temporary video host failed ({err_msg})", file=sys.stderr)

    raise RuntimeError(
        "Failed to upload temporary public video to all hosts: " + "; ".join(errors)
    )


def instagram_caption(clip: dict[str, Any], campaign: dict[str, Any]) -> str:
    """Build an Instagram Reels caption with tags, disclosure, and topic hashtags."""
    cap = campaign.get("caption", {})
    tags = " ".join(str(x).strip() for x in (cap.get("required_client_tags") or []) if str(x).strip())
    raw_topics = list(clip.get("topic_tags") or [])
    if clip.get("primary_topic") and clip["primary_topic"] not in raw_topics:
        raw_topics.insert(0, clip["primary_topic"])
    hashtags: list[str] = []
    for topic in raw_topics:
        slug = re.sub(r"[^A-Za-z0-9]+", "", str(topic).title())
        if slug and f"#{slug}" not in hashtags:
            hashtags.append(f"#{slug}")
    for default_tag in ("#Reels", "#Podcast", "#Business"):
        if default_tag not in hashtags:
            hashtags.append(default_tag)
    pieces = [
        str(clip.get("hook_idea") or clip.get("title") or "").strip(),
        str(clip.get("transcript_excerpt") or "").strip(),
        str(cap.get("episode_cta_text") or "").strip(),
        str(cap.get("advertising_disclosure_text") or "").strip(),
        tags,
        " ".join(hashtags[:6]),
    ]
    return "\n\n".join(x for x in pieces if x)[:2200]


def _normalize_video_for_instagram(src: Path, work_dir: Path) -> Path:
    """Normalize MP4 to strict Instagram Reels H.264/AAC/faststart format when ffmpeg exists."""
    if not shutil.which("ffmpeg"):
        return src
    normalized = work_dir / f"{src.stem}-ig-reels.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-hide_banner",
            "-loglevel",
            "error",
            "-y",
            "-i",
            str(src),
            "-c:v",
            "libx264",
            "-profile:v",
            "high",
            "-level",
            "4.1",
            "-pix_fmt",
            "yuv420p",
            "-r",
            "30",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            "-ar",
            "44100",
            "-ac",
            "2",
            "-movflags",
            "+faststart",
            str(normalized),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    if not normalized.is_file() or os.path.getsize(normalized) <= 0:
        raise RuntimeError("FFmpeg Instagram Reels normalization produced an empty file")
    return normalized


def upload_instagram(
    path: Path,
    title: str,
    description: str,
    campaign: dict[str, Any],
    *,
    video_url: str | None = None,
    poll_interval: float = INSTAGRAM_POLL_INTERVAL_SECONDS,
    max_wait_seconds: float = INSTAGRAM_MAX_WAIT_SECONDS,
    sleep_fn: Any = time.sleep,
) -> dict[str, Any]:
    """Publish a Reel via Meta Instagram Graph API v22.0 video_url container flow."""
    ig_account_id = os.environ.get("INSTAGRAM_BUSINESS_ACCOUNT_ID", "").strip()
    token = os.environ.get("INSTAGRAM_ACCESS_TOKEN", "").strip()
    if not ig_account_id or not token:
        raise RuntimeError("Missing INSTAGRAM_BUSINESS_ACCOUNT_ID or INSTAGRAM_ACCESS_TOKEN")

    version = str(
        campaign.get("publishing", {}).get("instagram_graph_api_version") or INSTAGRAM_GRAPH_API_VERSION
    ).strip()
    if not re.fullmatch(r"v[0-9]+\.[0-9]+", version):
        raise ValueError("Invalid Instagram Graph API version")

    secrets = _publish_secrets()
    if token not in secrets:
        secrets.append(token)

    graph_base = f"https://graph.facebook.com/{version}"
    caption_text = (description or title).strip()[:2200]
    create_url = f"{graph_base}/{ig_account_id}/media"

    direct_url = str(video_url or "").strip()
    if direct_url:
        if not direct_url.startswith("https://"):
            raise ValueError("Instagram public video_url must use HTTPS")
    else:
        if not path.is_file() or os.path.getsize(path) <= 0:
            raise ValueError(f"Instagram upload video missing or empty: {path}")
        with tempfile.TemporaryDirectory(prefix="cliporbit-ig-") as tmp_dir:
            upload_path = _normalize_video_for_instagram(path, Path(tmp_dir))
            direct_url = upload_temp_public_video(upload_path)

    # Step 1: Create REELS media container with public video_url
    create_payload = urllib.parse.urlencode(
        {
            "media_type": "REELS",
            "video_url": direct_url,
            "caption": caption_text,
            "share_to_feed": "true",
            "access_token": token,
        }
    ).encode("utf-8")
    container_resp = _http_json(
        create_url,
        method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        data=create_payload,
        timeout=60,
        secrets=secrets,
    )
    container_id = str(container_resp.get("id", "")).strip()
    if not container_id:
        raise RuntimeError(
            f"Instagram media container creation returned no container ID: {json.dumps(container_resp)}"
        )

    # Step 2: Poll container processing status until FINISHED
    status_query = urllib.parse.urlencode(
        {"fields": "status_code,status", "access_token": token}
    )
    status_url = f"{graph_base}/{container_id}?{status_query}"
    started = time.monotonic()
    while True:
        status_resp = _http_json(
            status_url,
            method="GET",
            headers={"Accept": "application/json"},
            timeout=30,
            secrets=secrets,
        )
        status_code = str(status_resp.get("status_code", "")).strip().upper()
        status_detail = str(status_resp.get("status", "")).strip()
        if status_code == "FINISHED":
            break
        if status_code in {"ERROR", "EXPIRED"}:
            raise RuntimeError(
                f"Instagram media container {container_id} failed with "
                f"status_code={status_code} status={status_detail or 'unknown'}: "
                f"{json.dumps(status_resp)}"
            )
        if time.monotonic() - started >= max_wait_seconds:
            raise RuntimeError(
                f"Instagram media container {container_id} timed out after {max_wait_seconds:.0f}s "
                f"(last status_code={status_code or 'UNKNOWN'} status={status_detail or 'unknown'})"
            )
        sleep_fn(poll_interval)

    # Step 3: Publish finished media container
    publish_url = f"{graph_base}/{ig_account_id}/media_publish"
    publish_payload = urllib.parse.urlencode(
        {"creation_id": container_id, "access_token": token}
    ).encode("utf-8")
    publish_resp = _http_json(
        publish_url,
        method="POST",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        data=publish_payload,
        timeout=60,
        secrets=secrets,
    )
    media_id = str(publish_resp.get("id", "")).strip()
    if not media_id:
        raise RuntimeError("Instagram media_publish returned no published media ID")

    return {
        "media_id": media_id,
        "container_id": container_id,
        "video_url": direct_url,
        "status": "published",
    }


def deliver_review_to_telegram(
    package_dir: Path,
    campaign_id: str,
    source_run_id: str,
    candidate_ids: list[str] | None = None,
) -> dict[str, Any]:
    """Deliver rendered package clips to Telegram for human review only."""
    try:
        return send_package_to_telegram(
            package_dir,
            campaign_id=campaign_id,
            run_id=source_run_id,
            candidate_ids=candidate_ids,
        )
    except Exception as exc:
        secrets = [
            os.getenv(k, "").strip()
            for k in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID")
            if os.getenv(k, "").strip()
        ]
        safe_err = redact_secrets(exc, secrets)
        print(f"WARNING: Telegram review delivery failed: {safe_err}", file=sys.stderr)
        return {"status": "error", "error": safe_err, "sent": 0, "failed": 0, "total": 0}


def notify_publish_report_telegram(
    report: dict[str, Any],
    *,
    max_attempts: int = 2,
    backoff_seconds: float = 2.0,
    sleep_fn: Any = time.sleep,
) -> str:
    """Send a concise redacted publish/preflight status note to Telegram if configured."""
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        return "skipped"
    secrets = _publish_secrets()
    lines = [
        f"ClipOrbit Publish Report ({report.get('mode', 'DRY_RUN')})",
        f"Campaign: {report.get('campaign_id', '')} | Run: {report.get('source_run_id', '')}",
        f"Status: {report.get('status', '')} | Blocked: {report.get('blocked', True)}",
        f"Candidates: {', '.join(report.get('candidate_ids', []))}",
        f"Platforms: {', '.join(report.get('platforms', []))}",
    ]
    issues = report.get("issues") or []
    if issues:
        lines.append("Issues: " + "; ".join(str(x) for x in issues[:5]))
    uploads = report.get("uploads") or []
    if uploads:
        summary_items = []
        for u in uploads:
            item_id = u.get("media_id") or u.get("video_id") or "ok"
            summary_items.append(f"{u.get('candidate_id')}:{u.get('platform')}={item_id}")
        lines.append("Published: " + ", ".join(summary_items))
    text = truncate_text(redact_secrets("\n".join(lines), secrets), MAX_MESSAGE_CHARS)

    last_err = ""
    attempts = max(1, int(max_attempts))
    for attempt in range(1, attempts + 1):
        try:
            telegram_request(token, "sendMessage", {"chat_id": chat_id, "text": text}, timeout=30, secrets=secrets)
            return "sent"
        except Exception as exc:
            last_err = redact_secrets(exc, secrets)
            if attempt < attempts:
                print(
                    f"WARNING: Telegram status notification attempt {attempt}/{attempts} failed ({last_err}); retrying...",
                    file=sys.stderr,
                )
                sleep_fn(backoff_seconds * attempt)
    print(f"WARNING: Telegram status notification failed: {last_err}", file=sys.stderr)
    return f"error: {last_err}"


def main():
    p=argparse.ArgumentParser()
    p.add_argument("--campaign",required=True,type=Path);p.add_argument("--eligibility",required=True,type=Path)
    p.add_argument("--approvals",required=True,type=Path);p.add_argument("--package",required=True,type=Path)
    p.add_argument("--candidate-ids",required=True);p.add_argument("--source-run-id",required=True)
    p.add_argument("--platforms",default="youtube");p.add_argument("--publish-live",action="store_true")
    p.add_argument("--send-telegram-review",action="store_true",help="Send selected package clips to Telegram for human review without publishing externally")
    p.add_argument("--notify-telegram",action="store_true",help="Send preflight/publish summary to Telegram when credentials are set")
    p.add_argument("--report",type=Path,default=Path("publish-report.json"));a=p.parse_args()
    try:
      import yaml
      campaign=yaml.safe_load(a.campaign.read_text()); eligibility=read_json(a.eligibility)
      approvals=read_json(a.approvals); manifest=read_json(a.package/"manifest.json")
      cid=campaign.get("campaign",{}).get("id")
      if cid!=manifest.get("campaign_id"):raise ValueError("Campaign mismatch between config and artifact")
      if str(manifest.get("source_run_id"))!=str(a.source_run_id):raise ValueError("Source processing run does not match artifact")
      ids=[x.strip() for x in a.candidate_ids.split(",") if x.strip()]
      if not ids or len(ids)!=len(set(ids)):raise ValueError("Candidate IDs missing or duplicated")
      platforms=[x.strip().lower() for x in a.platforms.split(",") if x.strip()]
      if not platforms or len(platforms)!=len(set(platforms)) or not set(platforms)<={"youtube","facebook","instagram"}:raise ValueError("Platforms must be unique youtube/facebook/instagram values")
      issues=[]; destinations=campaign.get("publishing",{}).get("destinations",{})
      cred_map = {
        "youtube": ("YOUTUBE_CLIENT_ID","YOUTUBE_CLIENT_SECRET","YOUTUBE_REFRESH_TOKEN"),
        "facebook": ("FACEBOOK_PAGE_ID","FACEBOOK_PAGE_ACCESS_TOKEN"),
        "instagram": ("INSTAGRAM_BUSINESS_ACCOUNT_ID","INSTAGRAM_ACCESS_TOKEN"),
      }
      for plat in platforms:
        if destinations.get(plat,{}).get("enabled") is not True:issues.append(f"{plat} is disabled or unauthorized in this campaign")
        if a.publish_live:
          for name in cred_map[plat]:
            if not os.getenv(name): issues.append(f"Missing live credential: {name}")
      clips={x.get("candidate_id"):x for x in manifest.get("clips",[])}; ledger_approvals=approvals.get("decisions",{}); selected=[]
      for item in ids:
        clip=clips.get(item)
        if not clip:issues.append(f"{item} is not in the selected artifact");continue
        d=ledger_approvals.get(item,{})
        if d.get("decision")!="approved":issues.append(f"{item} has no explicit approval")
        if str(d.get("source_run_id"))!=str(a.source_run_id):issues.append(f"{item} approval is for a different processing run")
        if not d.get("reviewer") or not d.get("reviewed_at"):issues.append(f"{item} approval metadata incomplete")
        selected.append(clip)
      issues.extend(eligibility_issues(campaign,eligibility))
      if campaign.get("submission",{}).get("method_confirmed") is not True:issues.append("Campaign submission method is unconfirmed")
      cap=campaign.get("caption",{})
      for key,label in [("episode_cta_text","CTA"),("advertising_disclosure_text","advertising disclosure")]:
        if not cap.get(key):issues.append(f"{label} is not confirmed")
      if cap.get("client_tags_required") is True and not cap.get("required_client_tags"):issues.append("Required client tags not configured")
      if campaign.get("publishing",{}).get("enabled") is not True:issues.append("Campaign publishing integration disabled")
      if "youtube" in platforms and not campaign.get("publishing",{}).get("destinations",{}).get("youtube",{}).get("publisher_channel_id"):issues.append("Publishing YouTube channel ID not configured")
      for clip in selected:
        video=a.package/clip["video_path"]
        if not video.is_file():issues.append(f"{clip['candidate_id']} MP4 missing");continue
        m=ffprobe(video)
        if (m["width"],m["height"])!=(1080,1920):issues.append(f"{clip['candidate_id']} must be 1080x1920")
        if not m["audio"]:issues.append(f"{clip['candidate_id']} has no audio")
        minimum=float(campaign.get("output",{}).get("minimum_duration_seconds",30))
        maximum=float(campaign.get("output",{}).get("maximum_duration_seconds",60))
        if not minimum<=m["duration"]<=maximum:issues.append(f"{clip['candidate_id']} duration outside campaign limits {minimum:g}-{maximum:g}s")
      report={"campaign_id":cid,"source_run_id":str(a.source_run_id),"candidate_ids":ids,"platforms":platforms,
        "mode":"LIVE" if a.publish_live else "DRY_RUN","blocked":bool(issues),"issues":issues,"uploads":[]}
      if a.send_telegram_review:
        report["telegram_review"]=deliver_review_to_telegram(a.package,str(cid),str(a.source_run_id),ids)
      if not a.publish_live:
        report["status"]="DRY_RUN_BLOCKED" if issues else "DRY_RUN_READY"
        report["message"]="No upload was attempted."
        if a.notify_telegram:
          report["telegram_notification"]=notify_publish_report_telegram(report)
        a.report.write_text(json.dumps(report,indent=2));print(json.dumps(report,indent=2));return 0
      token=os.getenv("GITHUB_TOKEN","");repo=os.getenv("GITHUB_REPOSITORY","");actor=os.getenv("GITHUB_ACTOR","")
      if not token or not repo or not actor:raise ValueError("Live publish requires GitHub token/repository/actor")
      ledger,sha,url=load_ledger(repo,token,cid); entries=ledger.setdefault("uploads",{})
      for clip in selected:
        for plat in platforms:
          key=f"{clip['candidate_id']}:{plat}"
          if entries.get(key,{}).get("status") in {"upload_started","published","unknown_manual_review"}:
            issues.append(f"{key} has prior upload state; manual reconciliation required")
      if issues:
        report.update({"status":"BLOCKED","blocked":True,"issues":issues})
        if a.notify_telegram:report["telegram_notification"]=notify_publish_report_telegram(report)
        a.report.write_text(json.dumps(report,indent=2));print(json.dumps(report,indent=2));return 2
      for clip in selected:
        title,description=metadata(clip,campaign);video=a.package/clip["video_path"]
        for plat in platforms:
          key=f"{clip['candidate_id']}:{plat}"; now=datetime.now(timezone.utc).isoformat()
          entries[key]={"status":"upload_started","candidate_id":clip["candidate_id"],"platform":plat,
            "started_at":now,"actor":actor,"source_run_id":str(a.source_run_id)}
          ledger["updated_at"]=now;sha=save_ledger(ledger,token,url,sha)
          try:
            if plat=="youtube":
              result=upload_youtube(video,title,description,campaign)
            elif plat=="facebook":
              result=upload_facebook(video,title,description,campaign)
            else:
              result=upload_instagram(video,title,instagram_caption(clip,campaign),campaign,
                video_url=clip.get("public_video_url") or clip.get("video_url"))
            now=datetime.now(timezone.utc).isoformat();entries[key].update({"status":"published","result":result,"completed_at":now})
            ledger["updated_at"]=now;sha=save_ledger(ledger,token,url,sha)
            report["uploads"].append({"candidate_id":clip["candidate_id"],"platform":plat,**result})
          except Exception as e:
            safe_err=redact_secrets(e,_publish_secrets())[:1000]
            now=datetime.now(timezone.utc).isoformat();entries[key].update({"status":"unknown_manual_review","updated_at":now,"error_type":type(e).__name__,"error":safe_err})
            ledger["updated_at"]=now
            try:sha=save_ledger(ledger,token,url,sha)
            except Exception as ledger_error:print("CRITICAL: ledger update failed; inspect platform before retry",type(ledger_error).__name__,file=sys.stderr)
            report.update({"status":"PARTIAL_OR_UNKNOWN_UPLOAD","blocked":True,"issues":[f"{key}: upload outcome uncertain ({safe_err}); check native platform before retry"]})
            if a.notify_telegram:report["telegram_notification"]=notify_publish_report_telegram(report)
            a.report.write_text(json.dumps(report,indent=2));print(json.dumps(report,indent=2));return 3
      report.update({"status":"UPLOADS_SUBMITTED","blocked":False,"publishing_ledger_updated":True})
      if a.notify_telegram:report["telegram_notification"]=notify_publish_report_telegram(report)
      a.report.write_text(json.dumps(report,indent=2));print(json.dumps(report,indent=2));return 0
    except Exception as e:
      print("ERROR:",redact_secrets(e,_publish_secrets()),file=sys.stderr);return 1
if __name__=="__main__":raise SystemExit(main())
