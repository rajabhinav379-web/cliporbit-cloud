#!/usr/bin/env python3
"""Dry-run or publish explicitly approved and eligible ClipOrbit videos."""
from __future__ import annotations
import argparse, base64, json, os, re, subprocess, sys, urllib.error, urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from engine.send_telegram_review import (  # noqa: E402
    MAX_MESSAGE_CHARS,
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
    privacy=str(campaign.get("publishing",{}).get("youtube_privacy_status","unlisted"))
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


def notify_publish_report_telegram(report: dict[str, Any]) -> str:
    """Send a concise redacted publish/preflight status note to Telegram if configured."""
    token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.getenv("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat_id:
        return "skipped"
    secrets = [
        v
        for v in (
            token,
            chat_id,
            os.getenv("GITHUB_TOKEN", "").strip(),
            os.getenv("YOUTUBE_CLIENT_SECRET", "").strip(),
            os.getenv("YOUTUBE_REFRESH_TOKEN", "").strip(),
            os.getenv("FACEBOOK_PAGE_ACCESS_TOKEN", "").strip(),
        )
        if v
    ]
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
        lines.append(f"Uploads submitted: {len(uploads)}")
    text = truncate_text(redact_secrets("\n".join(lines), secrets), MAX_MESSAGE_CHARS)
    try:
        telegram_request(token, "sendMessage", {"chat_id": chat_id, "text": text}, timeout=30, secrets=secrets)
        return "sent"
    except Exception as exc:
        safe_err = redact_secrets(exc, secrets)
        print(f"WARNING: Telegram status notification failed: {safe_err}", file=sys.stderr)
        return f"error: {safe_err}"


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
      if not platforms or len(platforms)!=len(set(platforms)) or not set(platforms)<={"youtube","facebook"}:raise ValueError("Platforms must be unique youtube/facebook values")
      issues=[]; destinations=campaign.get("publishing",{}).get("destinations",{})
      for plat in platforms:
        if destinations.get(plat,{}).get("enabled") is not True:issues.append(f"{plat} is disabled or unauthorized in this campaign")
        if a.publish_live:
          needed = (("YOUTUBE_CLIENT_ID","YOUTUBE_CLIENT_SECRET","YOUTUBE_REFRESH_TOKEN") if plat=="youtube" else ("FACEBOOK_PAGE_ID","FACEBOOK_PAGE_ACCESS_TOKEN"))
          for name in needed:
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
            result=upload_youtube(video,title,description,campaign) if plat=="youtube" else upload_facebook(video,title,description,campaign)
            now=datetime.now(timezone.utc).isoformat();entries[key].update({"status":"published","result":result,"completed_at":now})
            ledger["updated_at"]=now;sha=save_ledger(ledger,token,url,sha)
            report["uploads"].append({"candidate_id":clip["candidate_id"],"platform":plat,**result})
          except Exception as e:
            now=datetime.now(timezone.utc).isoformat();entries[key].update({"status":"unknown_manual_review","updated_at":now,"error_type":type(e).__name__})
            ledger["updated_at"]=now
            try:sha=save_ledger(ledger,token,url,sha)
            except Exception as ledger_error:print("CRITICAL: ledger update failed; inspect platform before retry",type(ledger_error).__name__,file=sys.stderr)
            report.update({"status":"PARTIAL_OR_UNKNOWN_UPLOAD","blocked":True,"issues":[f"{key}: upload outcome uncertain; check native platform before retry"]})
            if a.notify_telegram:report["telegram_notification"]=notify_publish_report_telegram(report)
            a.report.write_text(json.dumps(report,indent=2));print(json.dumps(report,indent=2));return 3
      report.update({"status":"UPLOADS_SUBMITTED","blocked":False,"publishing_ledger_updated":True})
      if a.notify_telegram:report["telegram_notification"]=notify_publish_report_telegram(report)
      a.report.write_text(json.dumps(report,indent=2));print(json.dumps(report,indent=2));return 0
    except Exception as e:
      secrets=[os.getenv(k,"").strip() for k in ("GITHUB_TOKEN","YOUTUBE_CLIENT_SECRET","YOUTUBE_REFRESH_TOKEN","FACEBOOK_PAGE_ACCESS_TOKEN","TELEGRAM_BOT_TOKEN","TELEGRAM_CHAT_ID") if os.getenv(k,"").strip()]
      print("ERROR:",redact_secrets(e,secrets),file=sys.stderr);return 1
if __name__=="__main__":raise SystemExit(main())
