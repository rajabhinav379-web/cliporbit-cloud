#!/usr/bin/env python3
"""Create an offline review dashboard for one ClipOrbit review package."""
import argparse, html, json
from pathlib import Path

def main():
    p=argparse.ArgumentParser()
    p.add_argument("--package-dir",required=True,type=Path)
    p.add_argument("--campaign-id",required=True)
    p.add_argument("--run-id",required=True)
    p.add_argument("--run-url",default="")
    p.add_argument("--repository",default="")
    a=p.parse_args()
    root=a.package_dir
    mf=root/"manifest.json"
    manifest=json.loads(mf.read_text())
    if manifest.get("campaign_id") != a.campaign_id: raise SystemExit("Campaign ID mismatch in manifest")
    manifest["source_run_id"]=str(a.run_id); manifest["source_run_url"]=a.run_url; manifest["repository"]=a.repository
    mf.write_text(json.dumps(manifest,indent=2))
    cards=[]
    for c in manifest.get("clips",[]):
        cid=html.escape(c["candidate_id"]); title=html.escape(c.get("title",cid))
        cards.append(f"""<article class="card" data-id="{cid}">
        <video controls preload="metadata" poster="{html.escape(c.get('poster_path',''))}">
          <source src="{html.escape(c.get('video_path',''))}" type="video/mp4">
          <track kind="subtitles" src="{html.escape(c.get('webvtt_path',''))}" srclang="en" label="English">
        </video><section><small>{cid} · {c.get('duration_seconds','')} sec · Score {c.get('score','')}</small>
        <h2>{title}</h2><p>{html.escape(c.get('hook_idea',''))}</p>
        <details><summary>Transcript excerpt</summary><p>{html.escape(c.get('transcript_excerpt',''))}</p></details>
        <p class="warn">{html.escape('; '.join(c.get('boundary_review_notes',[])))}</p>
        <label>Review notes<textarea class="notes" placeholder="Check audio, meaning, campaign fit, timing…"></textarea></label>
        <nav><button data-choice="approved">Approve</button><button data-choice="rejected">Reject</button><button data-choice="revision_requested">Request changes</button></nav>
        <output>Not reviewed</output></section></article>""")
    errs=manifest.get("errors",[])
    error_html="<section class='errors'><h2>Render failures</h2><ul>"+"".join(f"<li>{html.escape(str(x.get('candidate_id')))}: {html.escape(str(x.get('error')))}</li>" for x in errs)+"</ul><p>Failed candidates are not eligible for approval.</p></section>" if errs else ""
    source=html.escape(a.run_url)
    page="""<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
    <title>ClipOrbit Review</title><style>
    body{margin:0;background:#10151d;color:#eef3fa;font:15px system-ui}header,footer{padding:24px 4vw;background:#1a2431}
    h1{margin:0}small,.muted{color:#aab8c8}.grid{padding:24px 4vw;display:grid;grid-template-columns:repeat(auto-fit,minmax(360px,1fr));gap:18px}
    .card{background:#1b2634;border:1px solid #38475a;border-radius:12px;overflow:hidden}.card video{width:100%;max-height:600px;background:#000}
    section{padding:16px}h2{font-size:19px}textarea{display:block;width:100%;min-height:70px;box-sizing:border-box;background:#0e141d;color:white;border:1px solid #46576d;border-radius:8px;padding:9px}
    button{margin:8px 6px 0 0;padding:10px 13px;border:0;border-radius:7px;background:#277a52;color:white;font-weight:700;cursor:pointer}
    button[data-choice=rejected],button[data-choice=revision_requested]{background:#445369}output{display:block;margin:10px 0;color:#9fc7ff}
    .warn,.errors{color:#f1bd7b}.errors{padding:20px 4vw;border:1px solid #936344}.errors li{margin:8px}
    a{color:#9fcaff}details{color:#becadb}textarea{font:inherit}</style></head><body>
    <header><h1>ClipOrbit Studio · Human Review</h1><p>Campaign: __CLIPORBIT_CAMPAIGN_ID__ · Run: __CLIPORBIT___CLIPORBIT_SOURCE_URL___RUN_ID__ · <a href="__CLIPORBIT_SOURCE_URL__">Processing logs</a></p>
    <p>Watch every clip before deciding. Review does not publish anything.</p><button id="export">Export decisions JSON</button><button id="clear">Clear decisions</button></header>
    __CLIPORBIT_FAILURES__<div class="grid">__CLIPORBIT_CARDS__</div>
    <footer><h2>Next steps</h2><p>Export decisions JSON. In GitHub Actions, run <b>ClipOrbit Record Approvals</b> with the campaign ID and full JSON. Only then run <b>ClipOrbit Publish Approved Clips</b>. Keep publish_live=false for preflight. An approved review is not campaign submission acceptance.</p>
    <textarea id="json" readonly placeholder="The export JSON appears here."></textarea><p class="muted">Offline dashboard. Keep videos, subtitles and posters folders beside this HTML file.</p></footer>
    <script>
    const state=new Map();
    document.querySelectorAll('.card').forEach(card=>card.querySelectorAll('button[data-choice]').forEach(b=>b.onclick=()=>{
      let x={candidate_id:card.dataset.id,decision:b.dataset.choice,notes:card.querySelector('.notes').value.trim()};
      state.set(x.candidate_id,x);let o=card.querySelector('output');o.textContent=x.decision.replaceAll('_',' ');o.style.color=x.decision==='approved'?'#7fe3a5':x.decision==='rejected'?'#ff9b9b':'#f1c77a';
    }));
    document.querySelector('#export').onclick=()=>{
      let data={campaign_id:'__CLIPORBIT_CAMPAIGN_ID__',source_run_id:'__CLIPORBIT___CLIPORBIT_SOURCE_URL___RUN_ID__',decisions:[...state.values()]};
      let pretty=JSON.stringify(data,null,2);document.querySelector('#json').value=pretty;
      let a=document.createElement('a');a.href=URL.createObjectURL(new Blob([pretty],{type:'application/json'}));a.download='cliporbit-review-decisions.json';a.click();URL.revokeObjectURL(a.href);
    };
    document.querySelector('#clear').onclick=()=>{state.clear();document.querySelectorAll('output').forEach(o=>o.textContent='Not reviewed');document.querySelector('#json').value=''};
    </script></body></html>"""
    page=page.replace("__CLIPORBIT_CAMPAIGN_ID__",html.escape(a.campaign_id)).replace("__CLIPORBIT___CLIPORBIT_SOURCE_URL___RUN_ID__",html.escape(a.run_id)).replace("__CLIPORBIT_SOURCE_URL__",source or "#").replace("__CLIPORBIT_CARDS__","\n".join(cards)).replace("__CLIPORBIT_FAILURES__",error_html)
    (root/"index.html").write_text(page)
    (root/"REVIEW-INSTRUCTIONS.txt").write_text("Open index.html; watch every clip; choose Approve/Reject/Request changes; export JSON; run ClipOrbit Record Approvals. This does not publish. Keep the folder structure intact.\n")
    print(f"Dashboard created for {len(cards)} clips; failures={len(errs)}")
if __name__=="__main__": main()
