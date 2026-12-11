#!/usr/bin/env python3
"""Validate dashboard decisions against the exact downloaded manifest and commit ledger."""
import argparse, base64, json, os, re, sys, time, urllib.request, urllib.error
from datetime import datetime, timezone
from pathlib import Path

ALLOWED={"approved","rejected","revision_requested"}


class GitHubAPIError(RuntimeError):
    def __init__(self, status_code, message):
        super().__init__(message)
        self.status_code = status_code


def api(url,token,method="GET",payload=None):
    data=json.dumps(payload).encode() if payload is not None else None
    req=urllib.request.Request(url,data=data,method=method,headers={
      "Authorization":f"Bearer {token}","Accept":"application/vnd.github+json",
      "X-GitHub-Api-Version":"2022-11-28","Content-Type":"application/json","User-Agent":"ClipOrbit-Studio"})
    try:
      with urllib.request.urlopen(req,timeout=30) as r:
        raw=r.read().decode(); return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
      if e.code==404:return None
      raise GitHubAPIError(e.code, f"GitHub API HTTP {e.code}: {e.read().decode(errors='replace')[:400]}")


def _merge_ledger(ledger, campaign, run, entries, now):
    if ledger.get("campaign_id") and ledger.get("campaign_id") != campaign:
      raise ValueError("Existing ledger campaign mismatch")
    ledger.setdefault("schema_version", 1)
    ledger["campaign_id"] = campaign
    decisions_map = ledger.setdefault("decisions", {})
    by_run = ledger.setdefault("decisions_by_run", {}).setdefault(str(run), {})
    for d in entries:
      cid = d["candidate_id"]
      by_run[cid] = d
      prev = decisions_map.get(cid)
      prev_ts = str(prev.get("timestamp") or prev.get("reviewed_at") or "") if isinstance(prev, dict) else ""
      cur_ts = str(d.get("timestamp") or d.get("reviewed_at") or "")
      if not isinstance(prev, dict) or prev_ts <= cur_ts:
        decisions_map[cid] = d
    ledger["updated_at"] = now
    return ledger


def main():
    p=argparse.ArgumentParser()
    p.add_argument("--payload",required=True,type=Path); p.add_argument("--manifest",required=True,type=Path)
    p.add_argument("--ref",default="main")
    a=p.parse_args()
    token=os.getenv("GITHUB_TOKEN",""); repo=os.getenv("GITHUB_REPOSITORY",""); actor=os.getenv("GITHUB_ACTOR","")
    if not token or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+",repo) or not actor: p.error("GitHub token/repository/actor missing")
    try:
      payload=json.loads(a.payload.read_text()); manifest=json.loads(a.manifest.read_text())
      campaign=str(payload.get("campaign_id","")); run=str(payload.get("source_run_id",""))
      if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*",campaign): raise ValueError("Invalid campaign ID")
      if not run.isdigit() or str(manifest.get("source_run_id"))!=run: raise ValueError("Processing run ID does not match downloaded review package")
      if manifest.get("campaign_id")!=campaign: raise ValueError("Campaign does not match review package")
      clips={str(c.get("candidate_id")) for c in manifest.get("clips",[])}
      decisions=payload.get("decisions")
      if not isinstance(decisions,list) or not decisions: raise ValueError("No decisions were supplied")
      seen=set()
      now=datetime.now(timezone.utc).isoformat()
      clean=[]
      for d in decisions:
        cid=str(d.get("candidate_id","")).strip(); choice=str(d.get("decision","")).strip()
        if cid not in clips: raise ValueError(f"{cid} is not in the exact review package")
        if cid in seen: raise ValueError(f"Duplicate decision for {cid}")
        if choice not in ALLOWED: raise ValueError(f"Invalid decision for {cid}")
        seen.add(cid)
        clean.append({
          "candidate_id":cid,
          "campaign_id":campaign,
          "run_id":run,
          "source_run_id":run,
          "decision":choice,
          "notes":str(d.get("notes",""))[:2000],
          "reviewer":actor,
          "timestamp":now,
          "reviewed_at":now,
        })
      path=f"approvals/{campaign}.json"; url=f"https://api.github.com/repos/{repo}/contents/{path}"
      result={}
      max_attempts=5
      for attempt in range(1, max_attempts + 1):
        old=api(url+"?ref="+a.ref,token)
        if old is None:
          ledger={"schema_version":1,"campaign_id":campaign,"decisions":{},"decisions_by_run":{}}; sha=None
        else:
          ledger=json.loads(base64.b64decode(old.get("content","")).decode()); sha=old.get("sha")
        _merge_ledger(ledger, campaign, run, clean, now)
        body={"message":f"Record ClipOrbit review decisions for {campaign} (run {run})",
              "content":base64.b64encode((json.dumps(ledger,indent=2)+"\n").encode()).decode(),"branch":a.ref}
        if sha: body["sha"]=sha
        try:
          result=api(url,token,"PUT",body)
          break
        except GitHubAPIError as exc:
          if exc.status_code in {409, 422} and attempt < max_attempts:
            time.sleep(0.25 * attempt)
            continue
          raise
      print(f"APPROVAL LEDGER UPDATED: {path}")
      for d in clean: print(f"{d['candidate_id']}: {d['decision']} by {actor} (run {run})")
      print("COMMIT:",result.get("commit",{}).get("sha","created"))
      return 0
    except Exception as e:
      print("ERROR:",str(e),file=sys.stderr); return 1
if __name__=="__main__": raise SystemExit(main())
