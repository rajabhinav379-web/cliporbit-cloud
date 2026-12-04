#!/usr/bin/env python3
"""Deterministic, review-first business-moment detector for ClipOrbit.

This first version ranks transcript windows using explainable lexical,
structural, confidence, and duration signals. It does not use an LLM and
must not be treated as final editorial approval.
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import statistics
import sys
from pathlib import Path
from typing import Any

WORD_RE = re.compile(r"[A-Za-z0-9]+(?:['’-][A-Za-z0-9]+)*")
NUMBER_RE = re.compile(r"\b\d+(?:[.,]\d+)?\b")

TOPIC_GROUPS: dict[str, set[str]] = {
    "AI and automation": {
        "ai", "artificial", "intelligence", "automation", "automate",
        "automated", "workflow", "workflows", "software", "technology",
        "tool", "tools", "model", "models", "machine", "learning",
    },
    "Customer experience": {
        "customer", "customers", "client", "clients", "experience",
        "service", "services", "trust", "people", "patient", "patients",
        "consumer", "consumers", "support", "satisfaction",
    },
    "Brand and marketing": {
        "brand", "branding", "marketing", "story", "stories", "testimonial",
        "testimonials", "audience", "content", "advertising", "reputation",
    },
    "Product and operations": {
        "product", "products", "team", "teams", "operations", "operational",
        "process", "processes", "build", "building", "ownership", "adoption",
        "employees", "employee", "staff", "design", "launch", "deliver",
    },
    "Business model and economics": {
        "business", "businesses", "model", "models", "cost", "costs", "price",
        "pricing", "revenue", "profit", "profits", "margin", "margins",
        "economics", "market", "markets", "demand", "growth", "customer",
    },
    "Leadership and culture": {
        "founder", "founders", "leadership", "leader", "leaders", "culture",
        "decision", "decisions", "values", "mission", "hire", "hiring",
        "management", "manager", "managers", "ownership",
    },
}

LESSON_CUES = [
    "the reason", "what we learned", "what i learned", "we learned",
    "the lesson", "the biggest thing", "what matters", "the important thing",
    "we decided", "our approach", "our model", "the problem", "the solution",
    "what we found", "we found", "we realized", "i think it is important",
    "the way to", "how do we", "how we", "because", "which means",
    "that means", "so that", "in order to", "the goal", "success should",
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
    "Leadership and culture": "A lesson about leadership, ownership, and company culture",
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
            start = float(raw.get("start"))
            end = float(raw.get("end"))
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
                wstart = float(item.get("start"))
                wend = float(item.get("end"))
            except (TypeError, ValueError):
                continue
            if not wtext or wstart < 0 or wend <= wstart:
                continue
            record: dict[str, Any] = {"text": wtext, "start": wstart, "end": wend}
            prob = item.get("probability")
            try:
                if prob is not None:
                    record["probability"] = max(0.0, min(1.0, float(prob)))
            except (TypeError, ValueError):
                pass
            valid_words.append(record)

        if valid_words:
            # Prefer exact first/last word boundaries for tighter clip in/out points.
            start = valid_words[0]["start"]
            end = valid_words[-1]["end"]

        normalized.append({
            "source_index": index,
            "start": start,
            "end": end,
            "text": text,
            "words": valid_words,
        })

    normalized.sort(key=lambda item: (item["start"], item["end"]))
    if not normalized:
        raise ValueError("No usable transcript segments were found.")
    return data, normalized


def score_window(
    window: list[dict[str, Any]],
    min_duration: float,
    max_duration: float,
) -> dict[str, Any]:
    start = window[0]["start"]
    end = window[-1]["end"]
    duration = end - start
    text = " ".join(item["text"] for item in window).strip()
    tokens = words(text)
    token_set = set(tokens)
    token_count = len(tokens)

    topic_matches: dict[str, int] = {}
    for topic, terms in TOPIC_GROUPS.items():
        count = len(token_set & terms)
        if count:
            topic_matches[topic] = count

    # Saturating relevance score: broad business vocabulary helps, but repetition
    # of one keyword cannot dominate the whole score.
    topic_raw = sum(min(count, 5) for count in topic_matches.values())
    topic_score = min(25.0, topic_raw * 1.7)

    lower = text.lower()
    lesson_hits = [cue for cue in LESSON_CUES if cue in lower]
    lesson_score = min(20.0, len(lesson_hits) * 4.0)

    example_hits = [cue for cue in EXAMPLE_CUES if cue in lower]
    number_count = len(NUMBER_RE.findall(text))
    example_score = min(10.0, len(example_hits) * 2.5 + min(number_count, 3) * 1.5)

    confidences = [
        item["probability"]
        for segment in window
        for item in segment["words"]
        if "probability" in item
    ]
    avg_confidence = statistics.mean(confidences) if confidences else None
    confidence_score = 7.5 if avg_confidence is None else max(0.0, min(10.0, avg_confidence * 10.0))

    first_text = window[0]["text"].strip()
    last_text = window[-1]["text"].strip()
    first_token = (words(first_text) or [""])[0]
    # Transcript segments often split mid-sentence; a capitalized opening is a
    # useful but imperfect proxy, so do not over-weight it.
    starts_sentence_like = bool(first_text and first_text[0].isupper())
    ends_sentence = bool(re.search(r"[.!?][\"')\]]*\s*$", last_text))
    structure_score = (5.0 if starts_sentence_like else 2.0) + (7.0 if ends_sentence else 2.0)
    if first_token in BAD_STARTS:
        structure_score -= 3.0
    structure_score = max(0.0, min(15.0, structure_score))

    if 65 <= token_count <= 135:
        length_score = 10.0
    elif 50 <= token_count < 65 or 135 < token_count <= 155:
        length_score = 7.0
    else:
        length_score = 3.0

    target = 45.0
    duration_score = max(0.0, 10.0 - abs(duration - target) * (10.0 / max(target - min_duration, max_duration - target)))
    total = round(min(100.0, topic_score + lesson_score + example_score + confidence_score + structure_score + length_score + duration_score), 2)

    tags = sorted(topic_matches, key=lambda key: (-topic_matches[key], key))
    primary_topic = tags[0] if tags else "General business discussion"
    hook = HOOK_TEMPLATES.get(primary_topic, "A concise business insight from the conversation")

    reasons = []
    if topic_score >= 10:
        reasons.append("contains relevant business vocabulary")
    if lesson_hits:
        reasons.append("includes an explanatory or lesson-style phrase")
    if example_hits or number_count:
        reasons.append("includes a concrete example or measurable detail")
    if ends_sentence:
        reasons.append("ends at a sentence-like boundary")
    if not reasons:
        reasons.append("ranked by duration and transcript structure; needs close human review")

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
        },
        "average_word_probability": round(avg_confidence, 4) if avg_confidence is not None else None,
        "word_count": token_count,
        "topic_tags": tags,
        "primary_topic": primary_topic,
        "hook_idea": hook,
        "editorial_reasons": reasons,
        "transcript_excerpt": text,
        "requires_human_review": True,
    }


def overlap_ratio(a: dict[str, Any], b: dict[str, Any]) -> float:
    intersection = max(0.0, min(a["end_seconds"], b["end_seconds"]) - max(a["start_seconds"], b["start_seconds"]))
    shorter = min(a["duration_seconds"], b["duration_seconds"])
    return intersection / shorter if shorter > 0 else 0.0


def detect_candidates(
    segments: list[dict[str, Any]],
    min_duration: float,
    max_duration: float,
    max_candidates: int,
) -> list[dict[str, Any]]:
    scored: list[dict[str, Any]] = []
    n = len(segments)

    for i in range(n):
        window: list[dict[str, Any]] = []
        for j in range(i, n):
            window.append(segments[j])
            duration = window[-1]["end"] - window[0]["start"]
            if duration > max_duration:
                break
            if duration < min_duration:
                continue
            if len(window) < 3:
                continue
            candidate = score_window(window, min_duration, max_duration)
            if candidate["word_count"] < 45:
                continue
            scored.append(candidate)

    scored.sort(key=lambda item: (-item["score"], abs(item["duration_seconds"] - 45.0), item["start_seconds"]))

    # Non-maximum suppression prevents the report being filled with nearly
    # identical adjacent windows around the same sentence or example.
    selected: list[dict[str, Any]] = []
    for candidate in scored:
        if any(overlap_ratio(candidate, previous) >= 0.55 for previous in selected):
            continue
        selected.append(candidate)
        if len(selected) >= max_candidates:
            break

    for rank, candidate in enumerate(selected, start=1):
        candidate["candidate_id"] = f"FP-AUTO-{rank:03d}"
        candidate["rank"] = rank

    return selected


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--transcript", required=True, help="Path to Whisper transcript.json")
    parser.add_argument("--output-dir", required=True, help="Directory for candidate reports")
    parser.add_argument("--min-duration", type=float, default=30.0)
    parser.add_argument("--max-duration", type=float, default=60.0)
    parser.add_argument("--max-candidates", type=int, default=12)
    args = parser.parse_args()

    if args.min_duration <= 0 or args.max_duration <= args.min_duration:
        parser.error("Duration settings must satisfy 0 < min-duration < max-duration.")
    if args.max_candidates < 1:
        parser.error("max-candidates must be at least 1.")

    transcript_path = Path(args.transcript)
    output_dir = Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)

    try:
        metadata, segments = load_segments(transcript_path)
        candidates = detect_candidates(
            segments,
            args.min_duration,
            args.max_duration,
            args.max_candidates,
        )
    except (ValueError, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    if not candidates:
        print("ERROR: No candidate windows met the configured criteria.", file=sys.stderr)
        return 2

    duration = metadata.get("audio_duration_seconds") or metadata.get("duration")
    report = {
        "campaign_id": "first-press",
        "source_file": metadata.get("source_file", transcript_path.name),
        "transcript_model": metadata.get("model", "unknown"),
        "language": metadata.get("language", "unknown"),
        "episode_duration_seconds": duration,
        "detection_method": "deterministic transcript heuristics; no external LLM",
        "duration_constraints_seconds": {
            "minimum": args.min_duration,
            "maximum": args.max_duration,
        },
        "candidate_count": len(candidates),
        "important_limitations": [
            "Scores are heuristic ranking signals, not probabilities or guarantees of clip quality.",
            "The detector cannot inspect video framing, speaker identity, expressions, shot changes, or audio emphasis.",
            "Transcript word probabilities are not guaranteed word-accuracy scores.",
            "Every candidate must be checked against the official source footage and campaign brief before editing or submission.",
            "This program does not download, edit, publish, comment on, or submit videos.",
        ],
        "candidates": candidates,
    }

    json_path = output_dir / "detected-moments.json"
    csv_path = output_dir / "detected-moments.csv"
    json_path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")

    with csv_path.open("w", newline="", encoding="utf-8") as handle:
        fields = [
            "rank", "candidate_id", "score", "start_seconds", "end_seconds",
            "duration_seconds", "primary_topic", "word_count", "hook_idea",
            "transcript_excerpt",
        ]
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        for item in candidates:
            writer.writerow({key: item.get(key, "") for key in fields})

    print("=== CLIPORBIT BUSINESS MOMENT DETECTION ===")
    print(f"Transcript segments analyzed: {len(segments)}")
    print(f"Candidate windows selected: {len(candidates)}")
    print(f"Duration range: {args.min_duration:.0f}-{args.max_duration:.0f} seconds")
    print("Method: deterministic, explainable heuristics")
    print("\n=== TOP CANDIDATES ===")
    for item in candidates:
        print(
            f"#{item['rank']} | {item['candidate_id']} | "
            f"score={item['score']:.2f} | "
            f"{item['start_timecode']}–{item['end_timecode']} | "
            f"{item['primary_topic']}"
        )
        print(f"   {item['hook_idea']}")
    print("\n=== OUTPUT FILES ===")
    print(f"{json_path} ({json_path.stat().st_size:,} bytes)")
    print(f"{csv_path} ({csv_path.stat().st_size:,} bytes)")
    print("HUMAN REVIEW REQUIRED: no clips were created or published.")
    print("BUSINESS MOMENT DETECTION PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
