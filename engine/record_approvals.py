#!/usr/bin/env python3
"""Validate dashboard decisions against the exact downloaded manifest and commit ledger."""
import argparse, base64, json, os, re, sys, urllib.request, urllib.error
from datetime import datetime, timezone
from pathlib import Path

ALLOWED={"approved","rejected","revision_requested"}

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
      raise RuntimeError(f"GitHub API HTTP {e.code}: {e.read().decode(errors='replace')[:400]}")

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
        clean.append({"candidate_id":cid,"decision":choice,"notes":str(d.get("notes",""))[:2000],
                      "reviewer":actor,"reviewed_at":now,"source_run_id":run})
      path=f"approvals/{campaign}.json"; url=f"https://api.github.com/repos/{repo}/contents/{path}"
      old=api(url+"?ref="+a.ref,token)
      if old is None: ledger={"schema_version":1,"campaign_id":campaign,"decisions":{}}; sha=None
      else:
        ledger=json.loads(base64.b64decode(old.get("content","")).decode()); sha=old.get("sha")
        if ledger.get("campaign_id")!=campaign: raise ValueError("Existing ledger campaign mismatch")
      ledger.setdefault("decisions",{}).update({d["candidate_id"]:d for d in clean})
      ledger["updated_at"]=now
      body={"message":f"Record ClipOrbit review decisions for {campaign}",
            "content":base64.b64encode(json.dumps(ledger,indent=2).encode()).decode(),"branch":a.ref}
      if sha: body["sha"]=sha
      result=api(url,token,"PUT",body)
      print(f"APPROVAL LEDGER UPDATED: {path}")
      for d in clean: print(f"{d['candidate_id']}: {d['decision']} by {actor}")
      print("COMMIT:",result.get("commit",{}).get("sha","created"))
      return 0
    except Exception as e:
      print("ERROR:",str(e),file=sys.stderr); return 1
if __name__=="__main__": raise SystemExit(main())
