#!/usr/bin/env python3
"""Render all detector candidates into a review-only vertical package."""
from __future__ import annotations
import argparse, json, math, re, shutil, subprocess, sys, os, textwrap
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from engine.campaign_isolation import (  # noqa: E402
    load_campaign_source_policy,
    validate_source_and_campaign,
)

TERM = re.compile(r"[.!?][\"')\]]*$")

def cmd(args):
    return subprocess.run(args, check=True, text=True, capture_output=True).stdout.strip()

def words_from(data):
    out=[]
    for seg in data.get("segments", []):
        for w in seg.get("words") or []:
            t=str(w.get("text","")).strip()
            try: a,b=float(w["start"]),float(w["end"])
            except (KeyError,TypeError,ValueError): continue
            if t and math.isfinite(a) and math.isfinite(b) and b>a: out.append({"text":t,"start":a,"end":b})
    return sorted(out,key=lambda x:(x["start"],x["end"]))

def bounds(c, words, duration, minimum=30.0, maximum=60.0):
    start=max(0.0,float(c["start_seconds"])); end=min(duration,float(c["end_seconds"])); notes=[]
    if end<=start: raise ValueError("invalid candidate boundaries")
    i=next((i for i,w in enumerate(words) if w["end"]>=start),None)
    if i is None: return start,end,["No word alignment at opening"]
    for j in range(i-1,-1,-1):
        if words[j]["start"] < max(0,start-7): break
        if TERM.search(words[j]["text"]):
            candidate=words[j+1]["start"]
            if minimum <= end-candidate <= maximum:
                start=candidate; notes.append("Opening aligned after preceding sentence boundary")
            break
    endings=[w for w in words if end-1<=w["end"]<=min(duration,end+4) and TERM.search(w["text"])]
    if endings and minimum<=endings[0]["end"]-start<=maximum and abs(endings[0]["end"]-end)>.05:
        end=endings[0]["end"]; notes.append("Ending aligned to nearby sentence punctuation")
    if not any(TERM.search(w["text"]) for w in words if end-1<=w["end"]<=end+.1):
        notes.append("No terminal punctuation detected at clip end; listen before approval")
    if i>0 and not TERM.search(words[i-1]["text"]):
        notes.append("Opening may begin mid-sentence; listen before approval")
    if not minimum<=end-start<=maximum: notes.append("Original duration boundary retained; verify campaign limit")
    return round(start,3),round(end,3),notes

def make_cues(words,start,end):
    selected=[w for w in words if w["start"]>=start-.05 and w["end"]<=end+.15]
    cues=[]; group=[]; lines=["",""]
    def flush():
        if group:
            c_start=max(0.0,group[0]["start"]-start)
            c_end=min(end-start,group[-1]["end"]-start+.12)
            cue_words=[
                {
                    "text":item["text"],
                    "line":item["line"],
                    "start":max(c_start,min(c_end,item["start"]-start)),
                    "end":max(c_start,min(c_end,item["end"]-start)),
                }
                for item in group
            ]
            cues.append({"start":c_start,"end":c_end,"text":"\n".join(x for x in lines if x),"words":cue_words})
    for w in selected:
        tok=w["text"]; i=0 if not lines[0] or len((lines[0]+" "+tok).strip())<=28 else 1
        if len(group)>=6 or (lines[i] and len((lines[i]+" "+tok).strip())>28):
            flush(); group.clear(); lines=["",""]
            i=0
        lines[i]=(lines[i]+" "+tok).strip()
        group.append({"text":tok,"line":i,"start":w["start"],"end":w["end"]})
        if tok.endswith((".", "?", "!")): flush(); group.clear(); lines=["",""]
    flush()
    cues=[x for x in cues if x["end"]>x["start"] and x["text"].strip()]
    # Whisper word timings can overlap slightly. Keep adjacent caption events
    # separate so players do not render two subtitle blocks at once.
    for i in range(len(cues)-1):
        if cues[i]["end"] >= cues[i+1]["start"]:
            cues[i]["end"]=max(cues[i]["start"]+0.08,cues[i+1]["start"]-0.03)
        for item in cues[i].get("words",[]):
            item["start"]=min(item["start"],cues[i]["end"])
            item["end"]=min(item["end"],cues[i]["end"])
    return [x for x in cues if x["end"]>x["start"]]

def stamp(t,vtt=False):
    ms=max(0,round(t*1000)); h,ms=divmod(ms,3600000); m,ms=divmod(ms,60000); s,ms=divmod(ms,1000)
    return f"{h:02}:{m:02}:{s:02}{'.' if vtt else ','}{ms:03}"

def write_subs(cues,srt,vtt):
    srt.write_text("\n\n".join(f"{i}\n{stamp(c['start'])} --> {stamp(c['end'])}\n{c['text']}" for i,c in enumerate(cues,1))+"\n",encoding="utf-8")
    vtt.write_text("WEBVTT\n\n"+"\n\n".join(f"{stamp(c['start'],True)} --> {stamp(c['end'],True)}\n{c['text']}" for c in cues)+"\n",encoding="utf-8")

def ass_stamp(t):
    total=max(0,round(float(t)*100))
    hours,rem=divmod(total,360000)
    minutes,rem=divmod(rem,6000)
    seconds,centiseconds=divmod(rem,100)
    return f"{hours}:{minutes:02}:{seconds:02}.{centiseconds:02}"

def ass_escape(text):
    # Prevent transcript text from being interpreted as ASS styling commands.
    return (str(text).replace("\\", "\\\\").replace("{", "\\{")
            .replace("}", "\\}").replace("\n", r"\N"))

def _format_active_ass_text(cue_words, active_index):
    lines = [[], []]
    for idx, item in enumerate(cue_words):
        escaped = ass_escape(item["text"])
        if idx == active_index:
            token = r"{\c&H0000E5FF&\b1}" + escaped + r"{\c&H00FFFFFF&\b0}"
        else:
            token = escaped
        line_idx = 1 if item.get("line") == 1 else 0
        lines[line_idx].append(token)
    return r"\N".join(" ".join(tokens) for tokens in lines if tokens)


def _cue_dialogue_lines(cue):
    cue_words = cue.get("words") or []
    if not cue_words:
        return [
            f"Dialogue: 0,{ass_stamp(cue['start'])},{ass_stamp(cue['end'])},Default,,0,0,0,,{ass_escape(cue['text'])}"
        ]

    c_start = float(cue["start"])
    c_end = float(cue["end"])
    if c_end - c_start < 0.02 * len(cue_words):
        return [
            f"Dialogue: 0,{ass_stamp(c_start)},{ass_stamp(c_end)},Default,,0,0,0,,{ass_escape(cue['text'])}"
        ]

    lines = []
    cursor = c_start
    count = len(cue_words)
    for idx, item in enumerate(cue_words):
        if idx == count - 1:
            step_end = c_end
        else:
            next_start = float(cue_words[idx + 1].get("start", item.get("end", cursor)))
            midpoint = (float(item.get("end", cursor)) + next_start) / 2.0
            remaining_min = 0.02 * (count - 1 - idx)
            step_end = max(cursor + 0.02, min(c_end - remaining_min, midpoint))
        if ass_stamp(step_end) > ass_stamp(cursor):
            text = _format_active_ass_text(cue_words, idx)
            lines.append(
                f"Dialogue: 0,{ass_stamp(cursor)},{ass_stamp(step_end)},Default,,0,0,0,,{text}"
            )
            cursor = step_end

    if not lines:
        return [
            f"Dialogue: 0,{ass_stamp(c_start)},{ass_stamp(c_end)},Default,,0,0,0,,{ass_escape(cue['text'])}"
        ]
    return lines


def write_ass(cues,path,width=1080,height=1920,font_size=38,bottom_margin=780):
    header=f"""[Script Info]
Title: ClipOrbit readable subtitles
ScriptType: v4.00+
WrapStyle: 2
ScaledBorderAndShadow: yes
PlayResX: {width}
PlayResY: {height}

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,DejaVu Sans,{font_size},&H00FFFFFF,&H000000FF,&H00000000,&H80000000,0,0,0,0,100,100,0,0,1,2,1,2,70,70,{bottom_margin},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    dialogues="\n".join(line for c in cues for line in _cue_dialogue_lines(c))
    path.write_text(header+dialogues+"\n",encoding="utf-8")

def probe(path):
    return json.loads(cmd(["ffprobe","-v","error","-show_entries","format=duration:stream=codec_type,width,height","-of","json",str(path)]))

def _filter_path(path):
    return path.as_posix().replace("\\", "\\\\").replace(":", "\\:").replace("'", "\\'")

def escape_drawtext(text):
    """Escape text for FFmpeg drawtext inside -filter_complex (quotes, colons, apostrophes)."""
    clean = re.sub(r"\s+", " ", str(text or "")).strip()
    replacements = (
        ("\\", "\\\\\\\\"),
        (":", "\\\\:"),
        ("'", "\\\\'"),
        ('"', '\\"'),
        (",", "\\,"),
        (";", "\\;"),
        ("[", "\\["),
        ("]", "\\]"),
        ("%", "%%"),
        (" ", "\\ "),
    )
    for src, dst in replacements:
        clean = clean.replace(src, dst)
    return clean

def hook_overlay_filters(hook_text, width=1080, height=1920, duration_seconds=3.0):
    """Build 3-second top-center drawtext filters below the 15% Instagram UI margin."""
    clean = re.sub(r"\s+", " ", str(hook_text or "")).strip()
    if not clean:
        return []
    wrapped = textwrap.wrap(clean, width=28)
    if len(wrapped) > 2:
        wrapped = [wrapped[0], wrapped[1][:25].rstrip() + "..."]
    top_y = max(int(height * 0.17), 290)
    filters = []
    for idx, line in enumerate(wrapped):
        y_pos = top_y + idx * 64
        filters.append(
            "drawtext=font=DejaVu\\ Sans"
            f":text={escape_drawtext(line)}"
            ":fontcolor=white:fontsize=44:box=1:boxcolor=black@0.72:boxborderw=20"
            f":x=(w-text_w)/2:y={y_pos}:enable='between(t,0,{duration_seconds:g})'"
        )
    return filters

def render(video,c,words,out,source_duration,width,height,fps,minimum=30.0,maximum=60.0):
    cid=str(c["candidate_id"])
    if not re.fullmatch(r"[A-Z0-9][A-Z0-9_-]{2,40}",cid): raise ValueError("unsafe candidate ID")
    source_meta=probe(video)
    if not any(s.get("codec_type")=="audio" for s in source_meta.get("streams",[])):
        raise ValueError("source video has no audio stream")
    start,end,notes=bounds(c,words,source_duration,minimum,maximum); dur=end-start
    if not minimum<=dur<=maximum: raise ValueError(f"candidate duration {dur:.2f}s outside {minimum:g}-{maximum:g}s")
    for d in ("videos","subtitles","posters"): (out/d).mkdir(parents=True,exist_ok=True)
    mp4=out/"videos"/f"{cid}.mp4"; srt=out/"subtitles"/f"{cid}.srt"; vtt=out/"subtitles"/f"{cid}.vtt"; ass=out/"subtitles"/f"{cid}.ass"; jpg=out/"posters"/f"{cid}.jpg"
    cues=make_cues(words,start,end)
    if not cues: raise ValueError("no word-level caption cues")
    write_subs(cues,srt,vtt)
    # Match the subtitle canvas to the portrait output resolution. The old
    # default SRT canvas scaled a 54pt font to several hundred pixels.
    write_ass(cues,ass,width,height,font_size=38,bottom_margin=780)
    hook_text=str(c.get("hook_idea") or c.get("neutral_hook_idea") or c.get("title") or "").strip()
    hook_filters=hook_overlay_filters(hook_text,width=width,height=height,duration_seconds=3.0)
    hook_chain=("," + ",".join(hook_filters)) if hook_filters else ""
    fade_out_start=max(0.0,dur-0.06)
    filt=(f"[0:v]split=2[b][f];[b]scale=270:480:force_original_aspect_ratio=increase,crop=270:480,boxblur=8:2,scale={width}:{height}[bg];"
          f"[f]scale={width}:{height}:force_original_aspect_ratio=decrease[fg];[bg][fg]overlay=(W-w)/2:(H-h)/2,setsar=1,fps={fps},"
          f"subtitles=filename='{_filter_path(ass)}'{hook_chain}[v];"
          f"[0:a]highpass=f=80,loudnorm=I=-16:TP=-1.5:LRA=11,afade=t=in:st=0:d=0.04,"
          f"afade=t=out:st={fade_out_start:.3f}:d=0.06,aresample=async=1[a]")
    cmd(["ffmpeg","-nostdin","-hide_banner","-loglevel","error","-y","-ss",str(start),"-i",str(video),"-t",str(dur),
         "-filter_complex",filt,"-map","[v]","-map","[a]","-c:v","libx264","-preset","veryfast","-crf","24","-pix_fmt","yuv420p",
         "-profile:v","high","-level","4.1","-r",str(fps),"-c:a","aac","-b:a","128k","-ar","48000","-ac","2","-movflags","+faststart",str(mp4)])
    if not mp4.is_file() or mp4.stat().st_size<50000: raise RuntimeError("FFmpeg output missing or unexpectedly small")
    meta=probe(mp4); v=next((x for x in meta.get("streams",[]) if x.get("codec_type")=="video"),{})
    a=next((x for x in meta.get("streams",[]) if x.get("codec_type")=="audio"),None)
    actual=float(meta.get("format",{}).get("duration",0) or 0)
    if (v.get("width"),v.get("height"))!=(width,height) or not a or not minimum<=actual<=maximum: raise RuntimeError("rendered video failed stream/duration validation")
    cue=cues[0]; t=max(.1,min(actual-.1,(cue["start"]+cue["end"])/2))
    cmd(["ffmpeg","-nostdin","-hide_banner","-loglevel","error","-y","-ss",str(t),"-i",str(mp4),"-frames:v","1","-q:v","2",str(jpg)])
    if not jpg.is_file() or not jpg.stat().st_size: raise RuntimeError("FFmpeg poster image missing or empty")
    return {"candidate_id":cid,"rank":c.get("rank"),"campaign_id":c.get("campaign_id",""),
        "source_campaign_id":c.get("source_campaign_id",""),"source_url":c.get("source_url",""),
        "source_provider":c.get("source_provider",""),"dropbox_secret_used":c.get("dropbox_secret_used",""),
        "source_sha256":c.get("source_sha256",""),
        "title":c.get("title") or c.get("primary_topic") or cid,
        "hook_idea":c.get("hook_idea") or c.get("neutral_hook_idea",""),"primary_topic":c.get("primary_topic",""),
        "score":c.get("score"),"start_seconds":start,"end_seconds":end,"duration_seconds":round(actual,2),
        "fps":fps,"active_captions":True,"audio_normalized":True,"hook_overlay":bool(hook_filters),
        "transcript_excerpt":c.get("transcript_excerpt",""),"boundary_review_notes":notes,"caption_count":len(cues),
        "video_path":f"videos/{cid}.mp4","subtitle_path":f"subtitles/{cid}.srt","webvtt_path":f"subtitles/{cid}.vtt","ass_subtitle_path":f"subtitles/{cid}.ass",
        "poster_path":f"posters/{cid}.jpg","video_bytes":mp4.stat().st_size,"render_status":"passed","human_review_required":True}

def _campaign_duration_bounds(campaign_id):
    path=Path(__file__).resolve().parents[1]/"campaigns"/f"{campaign_id}.yaml"
    if not path.is_file():
        return None, None
    try:
        import yaml
        cfg=yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception:
        return None, None
    out=cfg.get("output") or {}
    c_min=out.get("min_duration_seconds")
    if c_min is None: c_min=out.get("minimum_duration_seconds")
    c_max=out.get("max_duration_seconds")
    if c_max is None: c_max=out.get("maximum_duration_seconds")
    return (float(c_min) if c_min is not None else None), (float(c_max) if c_max is not None else None)

def main():
    p=argparse.ArgumentParser()
    for arg in ("video","transcript","candidates","output-dir"): p.add_argument("--"+arg,required=True,type=Path)
    p.add_argument("--campaign-id",default=os.getenv("CAMPAIGN_ID","boxabl-clipping")); p.add_argument("--width",type=int,default=1080)
    p.add_argument("--height",type=int,default=1920); p.add_argument("--fps",type=int,default=30); p.add_argument("--max-candidates",type=int,default=12)
    p.add_argument("--min-duration",type=float,default=None); p.add_argument("--max-duration",type=float,default=None)
    a=p.parse_args()
    c_min, c_max = _campaign_duration_bounds(a.campaign_id)
    min_dur = a.min_duration if a.min_duration is not None else (c_min if c_min is not None else 30.0)
    max_dur = a.max_duration if a.max_duration is not None else (c_max if c_max is not None else 60.0)
    if c_min is not None and min_dur < c_min:
        p.error(f"min-duration {min_dur:g}s is below campaign minimum {c_min:g}s")
    for exe in ("ffmpeg","ffprobe"):
        if not shutil.which(exe): p.error(f"{exe} required")
    for f in (a.video,a.transcript,a.candidates):
        if not f.is_file() or not f.stat().st_size: p.error(f"missing or empty input: {f}")
    if not 1<=a.max_candidates<=12: p.error("max-candidates must be 1-12")
    if not 3<=min_dur<=max_dur<=180: p.error("duration bounds must satisfy 3 <= min <= max <= 180 seconds")
    tr=json.loads(a.transcript.read_text()); report=json.loads(a.candidates.read_text()); words=words_from(tr)
    if not words: p.error("transcript has no word-level timestamps")
    src_url = str(report.get("source_url") or tr.get("source_url") or "").strip()
    src_provider = str(report.get("source_provider") or tr.get("source_provider") or "").strip()
    src_sha256 = str(report.get("source_sha256") or tr.get("source_sha256") or "").strip()
    src_dbx_secret = str(report.get("dropbox_secret_used") or tr.get("dropbox_secret_used") or "").strip()
    src_policy = load_campaign_source_policy(a.campaign_id)
    prov_issues = validate_source_and_campaign(
        campaign_id=a.campaign_id,
        declared_campaign_id=str(report.get("campaign_id") or tr.get("campaign_id") or "").strip(),
        source_campaign_id=str(report.get("source_campaign_id") or tr.get("source_campaign_id") or "").strip(),
        source_provider=src_provider,
        source_url=src_url,
        source_file=a.video.name,
        dropbox_secret_used=src_dbx_secret,
        source_policy=src_policy,
    )
    if prov_issues:
        p.error("; ".join(prov_issues))
    meta=probe(a.video); duration=float(meta.get("format",{}).get("duration",0) or 0)
    if not duration: p.error("unable to read source duration")
    clips=[]; errors=[]; candidates=report.get("candidates",[])[:a.max_candidates]; a.output_dir.mkdir(parents=True,exist_ok=True)
    for c in candidates:
        try:
            cand_issues = validate_source_and_campaign(
                campaign_id=a.campaign_id,
                declared_campaign_id=str(c.get("campaign_id") or report.get("campaign_id") or "").strip(),
                source_campaign_id=str(c.get("source_campaign_id") or report.get("source_campaign_id") or "").strip(),
                candidate_id=str(c.get("candidate_id") or "").strip(),
                source_provider=str(c.get("source_provider") or src_provider).strip(),
                source_url=str(c.get("source_url") or src_url).strip(),
                source_file=a.video.name,
                text=" ".join([str(c.get("title","")), str(c.get("hook_idea","")), str(c.get("transcript_excerpt",""))]),
                dropbox_secret_used=str(c.get("dropbox_secret_used") or src_dbx_secret).strip(),
                source_policy=src_policy,
            )
            if cand_issues:
                raise ValueError("; ".join(cand_issues))
            enriched = dict(c)
            enriched.setdefault("campaign_id", a.campaign_id)
            enriched.setdefault("source_campaign_id", a.campaign_id)
            if src_url and not enriched.get("source_url"): enriched["source_url"] = src_url
            if src_provider and not enriched.get("source_provider"): enriched["source_provider"] = src_provider
            if src_sha256 and not enriched.get("source_sha256"): enriched["source_sha256"] = src_sha256
            if src_dbx_secret and not enriched.get("dropbox_secret_used"): enriched["dropbox_secret_used"] = src_dbx_secret
            item=render(a.video,enriched,words,a.output_dir,duration,a.width,a.height,a.fps,min_dur,max_dur); clips.append(item)
            print(f"RENDERED {item['candidate_id']} | {item['duration_seconds']}s | {item['video_bytes']:,} bytes")
        except Exception as e:
            errors.append({"candidate_id":c.get("candidate_id"),"error":str(e)}); print(f"RENDER ERROR {c.get('candidate_id')}: {e}",file=sys.stderr)
    manifest={"schema_version":1,"campaign_id":a.campaign_id,"source_campaign_id":a.campaign_id,
        "source_run_id":os.getenv("GITHUB_RUN_ID",""),"source_file":a.video.name,
        "source_provider":src_provider,"dropbox_secret_used":src_dbx_secret,"source_url":src_url,"source_sha256":src_sha256,
        "source_duration_seconds":duration,"output":{"width":a.width,"height":a.height,"fps":a.fps,"minimum_duration_seconds":min_dur,"maximum_duration_seconds":max_dur},
        "candidate_count":len(candidates),"rendered_count":len(clips),"failed_count":len(errors),
        "status":"HUMAN_REVIEW_REQUIRED","automatic_publishing":False,"clips":clips,"errors":errors}
    (a.output_dir/"manifest.json").write_text(json.dumps(manifest,indent=2))
    print(f"RENDER SUMMARY: {len(clips)}/{len(candidates)} clips rendered; errors={len(errors)}")
    return 0 if clips else 2
if __name__=="__main__": raise SystemExit(main())
