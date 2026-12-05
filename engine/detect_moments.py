#!/usr/bin/env python3
"""Review-first business-moment detector for ClipOrbit.

Ranks 30-60 second transcript windows using transparent, weighted business
signals. It is a screening aid, not semantic AI or editorial approval.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import re
import statistics
import sys
from pathlib import Path
from typing import Any

WORD_RE = re.compile(r"[A-Za-z0-9]+(?:['’-][A-Za-z0-9]+)*")
NUMBER_RE = re.compile(r"\b\d+(?:[.,]\d+)?\b")

# Terms are weighted by specificity. Generic words such as "people", "model",
# "team", and "build" are deliberately low-weight to reduce false positives.
TOPIC_TERMS: dict[str, dict[str, float]] = {
    "AI and automation": {
        "ai": 4.0, "artificial intelligence": 5.0, "automation": 4.5,
        "automate": 3.5, "automated": 3.5, "workflow": 2.5,
        "workflows": 2.5, "software": 2.0, "machine learning": 4.5,
        "technology": 1.4, "tool": 0.8, "tools": 1.3,
        "productivity": 3.0, "app store": 2.0,
    },
    "Business model and economics": {
        "unit economics": 5.0, "business model": 4.5,
        "revenue": 4.0, "profit": 4.0, "profits": 4.0,
        "margin": 4.0, "margins": 4.0, "pricing": 3.5,
        "price": 2.0, "cost": 1.5, "costs": 1.5,
        "affordability": 3.5, "demand": 2.5,
        "customer acquisition": 4.0, "go to market": 4.0,
        "market": 1.5, "growth": 1.5, "business": 1.0,
    },
    "Brand and marketing": {
        "branding": 4.0, "brand": 2.5, "marketing": 2.8,
        "testimonial": 3.5, "testimonials": 3.5,
        "audience": 2.0, "advertising": 3.5,
        "reputation": 3.5, "storytelling": 3.5,
        "content": 1.2, "story": 1.0, "stories": 1.0,
    },
    "Customer experience": {
        "customer experience": 4.5, "customer": 2.0,
        "customers": 2.0, "client": 1.8, "clients": 1.8,
        "satisfaction": 3.5, "service": 1.5,
        "services": 1.5, "support": 1.5,
        "consumer": 1.8, "consumers": 1.8,
        "trust": 1.6, "experience": 1.0,
    },
    "Product and operations": {
        "operations": 2.8, "operational": 2.8,
        "scheduling": 3.8, "roadmap": 3.2,
        "product": 2.0, "products": 2.0,
        "process": 1.5, "processes": 1.5,
        "employee": 1.8, "employees": 1.8,
        "staff": 1.5, "design": 1.2,
        "launch": 1.5, "deliver": 1.2,
        "ownership": 1.8, "team": 0.5,
        "teams": 0.5, "tool": 1.0, "tools": 1.2,
        "app store": 2.5,
    },
    "Leadership and culture": {
        "founder": 3.8, "founders": 3.8,
        "leadership": 3.8, "leader": 2.0,
        "leaders": 2.0, "culture": 2.5,
        "decision": 1.5, "decisions": 1.5,
        "values": 1.5, "mission": 1.8,
        "hiring": 2.5, "management": 1.8,
        "manager": 1.5, "managers": 1.5,
    },
}

# High-specificity evidence is required: broad words like "people" or "model"
# cannot by themselves make a window eligible.
STRONG_EVIDENCE = {
    "ai", "artificial intelligence", "automation", "automate", "automated",
    "workflow", "workflows", "software", "machine learning", "productivity",
    "unit economics", "business model", "revenue", "profit", "profits",
    "margin", "margins", "pricing", "affordability", "demand",
    "customer acquisition", "go to market", "branding", "marketing",
    "testimonial", "testimonials", "advertising", "reputation",
    "storytelling", "customer experience", "satisfaction", "operations",
    "operational", "scheduling", "roadmap", "employee", "employees",
    "founder", "founders", "leadership", "culture", "hiring", "app store",
}

LESSON_CUES = [
    "the reason", "what we learned", "what i learned", "we learned",
    "the lesson", "the biggest thing", "what matters", "the important thing",
    "we decided", "our approach", "our model", "the problem", "the solution",
    "what we found", "we found", "we realized", "i think it is important",
    "the way to", "how do we", "how we", "because", "which means",
    "that means", "so that", "in order to", "the goal", "success should",
    "we have built", "we built", "we created", "we changed",
]

EXAMPLE_CUES = [
    "for example", "for instance", "such as", "one example", "we built",
    "we created", "we changed", "we use", "we used", "we saw", "we have",
    "one person", "a hundred", "100", "first time", "in practice",
]

HOOK_TEMPLATES = {
    "AI and automation": "A practical business lesson about using technology effectively",
    "Customer experience": "A business lesson about designing around customer needs",
    "Brand and marketing": "A practical lesson about building a credible brand",
    "Product and operations": "A lesson about improving products, teams, or operations",
    "Business model and economics": "A lesson about business models and commercial trade-offs",
    "Leadership and culture": "A lesson about leadership and company culture",
}
BAD_STARTS = {"and", "but", "because", "which", "that", "so", "or", "although"}


def words(text: str) -> list[str]:
    return [w.lower() for w in WORD_RE.findall(text or "")]


def timecode(seconds: float) -> str:
    millis = max(0, round(seconds * 1000))
    hours, rem = divmod(millis, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    secs, ms = divmod(rem, 1_000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}.{ms:03d}"


def load_segments(path: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ValueError(f"Transcript file not found: {path}")
    except json.JSONDecodeError as exc:
        raise ValueError(f"Transcript is not valid JSON: {exc}")

    if not isinstance(data, dict) or not isinstance(data.get("segments"), list):
        raise ValueError("Expected a JSON object containing a 'segments' array.")

    normalized: list[dict[str, Any]] = []
    for index, raw in enumerate(data["segments"]):
        if not isinstance(raw, dict):
            continue
        text = str(raw.get("text", "")).strip()
        try:
            start, end = float(raw.get("start")), float(raw.get("end"))
        except (TypeError, ValueError):
            continue
        if not text or start < 0 or end <= start:
            continue

        raw_words = raw.get("words") if isinstance(raw.get("words"), list) else []
        valid_words: list[dict[str, Any]] = []
        for item in raw_words:
            if not isinstance(item, dict):
                continue
            wtext = str(item.get("text", "")).strip()
            try:
                wstart, wend = float(item.get("start")), float(item.get("end"))
            except (TypeError, ValueError):
                continue
            if not wtext or wstart < 0 or wend <= wstart:
                continue
            record: dict[str, Any] = {"text": wtext, "start": wstart, "end": wend}
            try:
                if item.get("probability") is not None:
                    record["probability"] = max(0.0, min(1.0, float(item["probability"])))
            except (TypeError, ValueError):
                pass
            valid_words.append(record)

        if valid_words:
            start, end = valid_words[0]["start"], valid_words[-1]["end"]
        normalized.append({
            "source_index": index, "start": start, "end": end,
            "text": text, "words": valid_words,
        })

    normalized.sort(key=lambda item: (item["start"], item["end"]))
    if not normalized:
        raise ValueError("No usable transcript segments were found.")
    return data, normalized


def phrase_hits(lower_text: str, token_set: set[str]) -> dict[str, float]:
    topic_scores: dict[str, float] = {}
    for topic, terms in TOPIC_TERMS.items():
        score = 0.0
        for term, weight in terms.items():
            if " " in term:
                if term in lower_text:
                    score += weight
            elif term in token_set:
                score += weight
        if score:
            topic_scores[topic] = score
    return topic_scores


def score_window(window: list[dict[str, Any]], min_duration: float, max_duration: float) -> dict[str, Any] | None:
    start, end = window[0]["start"], window[-1]["end"]
    duration = end - start
    text = " ".join(item["text"] for item in window).strip()
    lower = text.lower()
    tokens = words(text)
    token_set = set(tokens)
    token_count = len(tokens)

    topic_raw = phrase_hits(lower, token_set)
    if not topic_raw:
        return None

    # Count distinct high-signal terms, not just broad topic vocabulary.
    strong_hits = []
    for term in STRONG_EVIDENCE:
        if " " in term and term in lower:
            strong_hits.append(term)
        elif " " not in term and term in token_set:
            strong_hits.append(term)

    lesson_hits = [cue for cue in LESSON_CUES if cue in lower]
    example_hits = [cue for cue in EXAMPLE_CUES if cue in lower]
    number_count = len(NUMBER_RE.findall(text))

    # Eligibility gate avoids returning windows based only on generic references
    # to people, choices, a "model", or a team.
    if len(strong_hits) < 2 and not (len(strong_hits) >= 1 and lesson_hits):
        return None

    # Cap each topic contribution and normalize to avoid one broad topic
    # dominating purely through repeated vocabulary.
    topic_score = min(28.0, sum(min(value, 8.0) for value in topic_raw.values()) * 1.35)
    lesson_score = min(22.0, len(lesson_hits) * 4.0)
    example_score = min(12.0, len(example_hits) * 2.5 + min(number_count, 3) * 1.5)

    confidences = [
        item["probability"] for segment in window for item in segment["words"]
        if "probability" in item
    ]
    avg_confidence = statistics.mean(confidences) if confidences else None
    confidence_score = 7.5 if avg_confidence is None else max(0.0, min(10.0, avg_confidence * 10.0))

    first_text, last_text = window[0]["text"].strip(), window[-1]["text"].strip()
    first_token = (words(first_text) or [""])[0]
    starts_sentence_like = bool(first_text and first_text[0].isupper())
    ends_sentence = bool(re.search(r"[.!?][\"')\]]*\s*$", last_text))
    structure_score = (4.0 if starts_sentence_like else 2.0) + (6.0 if ends_sentence else 2.0)
    if first_token in BAD_STARTS:
        structure_score -= 3.0
    structure_score = max(0.0, min(10.0, structure_score))

    if 65 <= token_count <= 135:
        length_score = 8.0
    elif 50 <= token_count < 65 or 135 < token_count <= 155:
        length_score = 6.0
    else:
        length_score = 3.0

    target = 45.0
    duration_score = max(0.0, 10.0 - abs(duration - target) * (10.0 / max(target - min_duration, max_duration - target)))

    # Mild penalty for strongly personal/medical-choice discussion unless the
    # window also contains a concrete commercial or operational business signal.
    personal_terms = {"body", "donate", "donation", "donor", "donors", "eggs", "egg", "fertility", "pregnancy"}
    personal_hits = len(token_set & personal_terms)
    commercial_terms = {"unit", "economics", "business", "pricing", "price", "cost", "costs", "revenue", "profit", "market", "customer", "customers", "operations", "operational", "scheduling", "brand", "marketing", "automation", "workflow", "software", "product", "products"}
    commercial_hits = len(token_set & commercial_terms)
    context_penalty = 0.0
    if personal_hits >= 4 and commercial_hits < 3:
        context_penalty = min(12.0, 2.0 * (personal_hits - 3))

    total = round(min(100.0, max(0.0, topic_score + lesson_score + example_score + confidence_score + structure_score + length_score + duration_score - context_penalty)), 2)
    sorted_topics = sorted(topic_raw.items(), key=lambda kv: (-kv[1], kv[0]))
    primary_topic = sorted_topics[0][0] if sorted_topics else "General business discussion"

    reasons = ["contains specific business or operational evidence"]
    if lesson_hits:
        reasons.append("includes explanatory or lesson-style language")
    if example_hits or number_count:
        reasons.append("includes an example or measurable detail")
    if ends_sentence:
        reasons.append("ends at a sentence-like boundary")
    if context_penalty:
        reasons.append("contains personal/medical context; verify business relevance carefully")

    return {
        "start_seconds": round(start, 3),
        "end_seconds": round(end, 3),
        "duration_seconds": round(duration, 3),
        "start_timecode": timecode(start),
        "end_timecode": timecode(end),
        "score": total,
        "score_components": {
            "business_topic_relevance": round(topic_score, 2),
            "lesson_language": round(lesson_score, 2),
            "examples_and_specifics": round(example_score, 2),
            "word_confidence": round(confidence_score, 2),
            "sentence_structure": round(structure_score, 2),
            "word_count_fit": round(length_score, 2),
            "duration_fit": round(duration_score, 2),
            "personal_context_penalty": round(context_penalty, 2),
        },
        "strong_business_evidence": sorted(strong_hits),
        "average_word_probability": round(avg_confidence, 4) if avg_confidence is not None else None,
        "word_count": token_count,
        "topic_tags": [topic for topic, _ in sorted_topics],
        "primary_topic": primary_topic,
        "hook_idea": HOOK_TEMPLATES.get(primary_topic, "A practical business insight from the conversation"),
        "editorial_reasons": reasons,
        "transcript_excerpt": text,
        "requires_human_review": True,
    }


def overlap_ratio(a: dict[str, Any], b: dict[str, Any]) -> float:
    intersection = max(0.0, min(a["end_seconds"], b["end_seconds"]) - max(a["start_seconds"], b["start_seconds"]))
    shorter = min(a["duration_seconds"], b["duration_seconds"])
    return intersection / shorter if shorter > 0 else 0.0


def detect_candidates(segments: list[dict[str, Any]], min_duration: float, max_duration: float, max_candidates: int, campaign_id: str) -> list[dict[str, Any]]:
    scored: list[dict[str, Any]] = []
    for i in range(len(segments)):
        window: list[dict[str, Any]] = []
        for j in range(i, len(segments)):
            window.append(segments[j])
            duration = window[-1]["end"] - window[0]["start"]
            if duration > max_duration:
                break
            if duration < min_duration or len(window) < 3:
                continue
            candidate = score_window(window, min_duration, max_duration)
            if candidate is None or candidate["word_count"] < 45:
                continue
            scored.append(candidate)

    scored.sort(key=lambda item: (-item["score"], abs(item["duration_seconds"] - 45.0), item["start_seconds"]))
    selected: list[dict[str, Any]] = []
    for candidate in scored:
        # Stronger deduplication than v1: don't return several versions of one idea.
        if any(overlap_ratio(candidate, previous) >= 0.40 for previous in selected):
            continue
        selected.append(candidate)
        if len(selected) >= max_candidates:
            break

    campaign_prefix = re.sub(r"[^A-Z0-9]+", "-", campaign_id.upper()).strip("-")[:18] or "CAMPAIGN"
    for rank, candidate in enumerate(selected, start=1):
        candidate["candidate_id"] = f"CO-{campaign_prefix}-{rank:03d}"
        candidate["rank"] = rank
    return selected


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--transcript", required=True, help="Path to Whisper transcript.json")
    parser.add_argument("--output-dir", required=True, help="Directory for candidate reports")
    parser.add_argument("--min-duration", type=float, default=30.0)
    parser.add_argument("--max-duration", type=float, default=60.0)
    parser.add_argument("--max-candidates", type=int, default=12)
    parser.add_argument("--campaign-id", default=os.getenv("CAMPAIGN_ID", "first-press"))
    args = parser.parse_args()

    if args.min_duration <= 0 or args.max_duration <= args.min_duration:
        parser.error("Duration settings must satisfy 0 < min-duration < max-duration.")
    if args.max_candidates < 1:
        parser.error("max-candidates must be at least 1.")

    transcript_path, output_dir = Path(args.transcript), Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    try:
        metadata, segments = load_segments(transcript_path)
        candidates = detect_candidates(segments, args.min_duration, args.max_duration, args.max_candidates, args.campaign_id)
    except (ValueError, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    if not candidates:
        print("ERROR: No candidate windows met the configured business-evidence criteria.", file=sys.stderr)
        return 2

    report = {
        "campaign_id": args.campaign_id,
        "source_file": metadata.get("source_file", transcript_path.name),
        "transcript_model": metadata.get("model", "unknown"),
        "language": metadata.get("language", "unknown"),
        "episode_duration_seconds": metadata.get("audio_duration_seconds") or metadata.get("duration"),
        "detection_method": "weighted deterministic transcript heuristics; no external LLM",
        "duration_constraints_seconds": {"minimum": args.min_duration, "maximum": args.max_duration},
        "candidate_count": len(candidates),
        "important_limitations": [
            "Scores are heuristic ranking signals, not probabilities or guarantees of clip quality.",
            "The detector cannot inspect video framing, speaker identity, expressions, shot changes, or audio emphasis.",
            "Transcript word probabilities are not guaranteed word-accuracy scores.",
            "Business relevance must be checked against the full source footage and campaign brief.",
            "Every candidate requires human review before editing or submission.",
            "This program does not download, edit, publish, comment on, or submit videos.",
        ],
        "candidates": candidates,
    }

    json_path, csv_path = output_dir / "detected-moments.json", output_dir / "detected-moments.csv"
    json_path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    fields = ["rank", "candidate_id", "score", "start_seconds", "end_seconds", "duration_seconds", "primary_topic", "word_count", "hook_idea", "transcript_excerpt"]
    with csv_path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        for item in candidates:
            writer.writerow({key: item.get(key, "") for key in fields})

    print("=== CLIPORBIT BUSINESS MOMENT DETECTION ===")
    print(f"Transcript segments analyzed: {len(segments)}")
    print(f"Candidate windows selected: {len(candidates)}")
    print(f"Duration range: {args.min_duration:.0f}-{args.max_duration:.0f} seconds")
    print("Method: weighted, explainable heuristics")
    print("\n=== TOP CANDIDATES ===")
    for item in candidates:
        print(f"#{item['rank']} | {item['candidate_id']} | score={item['score']:.2f} | {item['start_timecode']}–{item['end_timecode']} | {item['primary_topic']}")
        print(f"   Evidence: {', '.join(item['strong_business_evidence'][:8])}")
    print("\n=== OUTPUT FILES ===")
    print(f"{json_path} ({json_path.stat().st_size:,} bytes)")
    print(f"{csv_path} ({csv_path.stat().st_size:,} bytes)")
    print("HUMAN REVIEW REQUIRED: no clips were created or published.")
    print("BUSINESS MOMENT DETECTION PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
