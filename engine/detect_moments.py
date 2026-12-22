#!/usr/bin/env python3
"""Review-first business-moment detector for ClipOrbit.

Ranks 30-60 second transcript windows using transparent, weighted business
signals. It is a screening aid, not semantic AI or editorial approval.
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import os
import re
import statistics
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from engine.campaign_isolation import (  # noqa: E402
    detect_foreign_campaign_leak,
    load_campaign_source_policy,
    validate_source_and_campaign,
)

GEMINI_API_BASE = "https://generativelanguage.googleapis.com/v1beta/models"
DEFAULT_GEMINI_MODEL = "gemini-3.5-flash-lite"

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
    "Health, nutrition, and wellness": {
        "electrolytes": 4.5, "electrolyte": 4.0,
        "hydration": 4.0, "hydrate": 3.5,
        "magnesium": 4.0, "creatine": 4.0,
        "supplement": 3.8, "supplements": 3.8,
        "nutrition": 3.8, "protein": 3.2,
        "ingredients": 3.5, "ingredient": 3.2,
        "inflammation": 3.8, "metabolism": 3.8,
        "seed oils": 4.5, "gut health": 4.2,
        "gut": 2.5, "sleep": 2.8,
        "recovery": 3.0, "sunlight": 3.0,
        "minerals": 3.5, "vitamins": 3.5,
        "wellness": 3.2, "health": 2.5,
        "diet": 2.5, "fasting": 3.5,
        "blood sugar": 4.0, "insulin": 3.8,
        "paleo": 3.5, "tony rx": 4.5, "tonyrx": 4.5,
        "telehealth": 4.2, "prescription": 4.0,
        "preparedness": 4.0, "emergency kit": 4.5,
        "travel kit": 4.2, "clinician": 3.8,
    },
    "Home, modular construction, and BOXABL Casita": {
        "boxabl": 5.0, "boxabl casita": 5.0, "casita": 5.0,
        "foldable home": 4.8, "folding home": 4.5,
        "modular home": 4.2, "modular homes": 4.2,
        "factory-built": 4.0, "factory built": 4.0,
        "prefab": 3.8, "adu": 3.8, "unfold": 3.8,
        "tiny home": 3.5, "20x20": 4.0, "housing": 2.8,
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
    "electrolytes", "electrolyte", "hydration", "magnesium", "creatine",
    "supplement", "supplements", "nutrition", "ingredients", "inflammation",
    "metabolism", "seed oils", "gut health", "minerals", "vitamins",
    "blood sugar", "insulin", "fasting", "paleo",
    "tony rx", "tonyrx", "telehealth", "prescription",
    "preparedness", "emergency kit", "travel kit", "clinician",
    "boxabl", "boxabl casita", "casita", "foldable home", "folding home",
    "modular home", "modular homes", "factory-built", "factory built",
    "prefab", "adu", "unfold", "20x20",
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
    "Health, nutrition, and wellness": "An insight about nutrition, hydration, and daily health",
    "Home, modular construction, and BOXABL Casita": "Inside the BOXABL Casita foldable home",
}
BAD_STARTS = {"and", "but", "because", "which", "that", "so", "or", "although"}

BOXABL_DEFAULT_BLOCKED_KEYWORDS = (
    "kanye",
    "kanye west",
    "stock",
    "ticker",
    "share price",
    "invest",
    "ipo",
    "scam",
    "trash",
    "fake",
    "guaranteed cure",
)

BOXABL_DEFAULT_HOOK_TEMPLATES = (
    "Inside the BOXABL Casita...",
    "How BOXABL unfolds a home...",
    "Look inside this BOXABL foldable home...",
    "Why the BOXABL Casita installs fast...",
)


def normalize_boxabl_spelling(text: str) -> str:
    """Enforce exact all-caps BOXABL spelling while keeping @boxabl, #boxabl, and boxabl.com intact."""
    return re.sub(
        r"(?<![@#.\w/])\bboxabl\b(?![.\w-])",
        "BOXABL",
        str(text or ""),
        flags=re.IGNORECASE,
    )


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


def load_campaign_rules(campaign_id: str, campaign_file: Path | None = None) -> dict[str, Any]:
    """Load optional campaign rules (blocked keywords, hook templates, duration limits)."""
    path = campaign_file or (Path(__file__).resolve().parents[1] / "campaigns" / f"{campaign_id}.yaml")
    if not path.is_file():
        return {}
    try:
        import yaml
        cfg = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception:
        return {}
    content = cfg.get("content") or {}
    out = cfg.get("output") or {}
    min_dur = out.get("min_duration_seconds")
    if min_dur is None:
        min_dur = out.get("minimum_duration_seconds")
    max_dur = out.get("max_duration_seconds")
    if max_dur is None:
        max_dur = out.get("maximum_duration_seconds")
    cap = cfg.get("caption") or {}
    return {
        "blocked_keywords": [str(k).strip() for k in (content.get("blocked_keywords") or []) if str(k).strip()],
        "hook_templates": [str(h).strip() for h in (content.get("hook_templates") or []) if str(h).strip()],
        "english_only": bool(content.get("english_only", False)),
        "compliance_note": str(content.get("compliance_note") or cap.get("compliance_note") or "").strip(),
        "products": [str(p).strip() for p in (content.get("products") or []) if str(p).strip()],
        "cta": str(cap.get("cta") or cap.get("episode_cta_text") or "").strip(),
        "hashtags": [str(h).strip() for h in (cap.get("hashtags") or cap.get("required_hashtags") or []) if str(h).strip()],
        "min_duration": float(min_dur) if min_dur is not None else None,
        "max_duration": float(max_dur) if max_dur is not None else None,
    }


def contains_blocked_keyword(text: str, blocked_keywords: list[str] | tuple[str, ...] | None) -> str | None:
    """Return the first matched blocked keyword/topic (case-insensitive) or None."""
    if not blocked_keywords or not text:
        return None
    for kw in blocked_keywords:
        cleaned = str(kw).strip()
        if not cleaned:
            continue
        pattern = rf"(?i)(?<!\w){re.escape(cleaned)}(?:s|t|'s)?(?!\w)"
        if re.search(pattern, text):
            return cleaned
    return None


def build_contextual_hook(
    text: str,
    primary_topic: str,
    hook_templates: list[str] | tuple[str, ...] | None,
) -> str | None:
    """Select and fill an approved campaign hook template matched to clip context."""
    if not hook_templates:
        return None
    lower = (text or "").lower()
    topic_label = (primary_topic or "this health topic").lower()

    def pick(prefix_hint: str) -> str:
        for tmpl in hook_templates:
            if prefix_hint.lower() in tmpl.lower():
                return tmpl
        return hook_templates[0]

    if any(k in lower for k in ("unfold", "fold", "how to", "step", "factory", "built")):
        template = pick("unfolds") if any("unfolds" in t.lower() for t in hook_templates) else pick("shows you how to")
    elif any(k in lower for k in ("fast", "install", "hours", "quick", "delivery")):
        template = pick("fast") if any("fast" in t.lower() for t in hook_templates) else pick("explains")
    elif any(k in lower for k in ("myth", "lie", "wrong", "scam", "toxic", "avoid", "problem", "harmful")):
        template = pick("exposes")
    elif any(k in lower for k in ("secret", "truth", "actually", "nobody talks", "surprising")):
        template = pick("reveals")
    elif any(k in lower for k in ("why", "because", "science", "research", "study", "works")):
        template = pick("explains")
    elif any(k in lower for k in ("tip", "habit", "benefit", "daily", "use", "try")):
        template = pick("shares")
    else:
        template = pick("take on")

    base = re.sub(r"\.\.\.\s*$", "", template).strip()
    return f"{base} {topic_label}".strip()


def _min_word_threshold(min_duration: float) -> int:
    return 45 if min_duration >= 30.0 else max(18, int(round(min_duration * 1.4)))


def score_general_window(
    window: list[dict[str, Any]],
    min_duration: float,
    max_duration: float,
) -> dict[str, Any]:
    """Score a non-blocked window when strict domain keywords yield no candidates."""
    start, end = window[0]["start"], window[-1]["end"]
    duration = end - start
    text = " ".join(str(item.get("text", "")) for item in window).strip()
    lower = text.lower()
    tokens = words(text)
    token_count = len(tokens)

    lesson_hits = [cue for cue in LESSON_CUES if cue in lower]
    example_hits = [cue for cue in EXAMPLE_CUES if cue in lower]
    number_count = len(NUMBER_RE.findall(text))

    lesson_score = min(22.0, len(lesson_hits) * 4.0)
    example_score = min(12.0, len(example_hits) * 2.5 + min(number_count, 3) * 1.5)

    confidences = [
        item["probability"] for segment in window for item in segment.get("words") or []
        if "probability" in item
    ]
    avg_confidence = statistics.mean(confidences) if confidences else None
    confidence_score = 7.5 if avg_confidence is None else max(0.0, min(10.0, avg_confidence * 10.0))

    first_text = str(window[0].get("text", "")).strip()
    last_text = str(window[-1].get("text", "")).strip()
    first_token = (words(first_text) or [""])[0]
    starts_sentence_like = bool(first_text and first_text[0].isupper())
    ends_sentence = bool(re.search(r"[.!?][\"')\]]*\s*$", last_text))
    structure_score = (4.0 if starts_sentence_like else 2.0) + (6.0 if ends_sentence else 2.0)
    if first_token in BAD_STARTS:
        structure_score -= 3.0
    structure_score = max(0.0, min(10.0, structure_score))

    length_score = 8.0 if 35 <= token_count <= 135 else 5.0
    target = max(min_duration, min(max_duration, 45.0))
    span = max(1.0, max(target - min_duration, max_duration - target))
    duration_score = max(0.0, 10.0 - abs(duration - target) * (10.0 / span))

    total = round(min(100.0, max(0.0, lesson_score + example_score + confidence_score + structure_score + length_score + duration_score)), 2)
    return {
        "start_seconds": round(start, 3),
        "end_seconds": round(end, 3),
        "duration_seconds": round(duration, 3),
        "start_timecode": timecode(start),
        "end_timecode": timecode(end),
        "score": total,
        "score_components": {
            "business_topic_relevance": 0.0,
            "lesson_language": round(lesson_score, 2),
            "examples_and_specifics": round(example_score, 2),
            "word_confidence": round(confidence_score, 2),
            "sentence_structure": round(structure_score, 2),
            "word_count_fit": round(length_score, 2),
            "duration_fit": round(duration_score, 2),
            "personal_context_penalty": 0.0,
        },
        "strong_business_evidence": [],
        "average_word_probability": round(avg_confidence, 4) if avg_confidence is not None else None,
        "word_count": token_count,
        "topic_tags": ["General insight"],
        "primary_topic": "General insight",
        "hook_idea": "A key insight from the conversation",
        "editorial_reasons": ["fallback general window selected after strict domain filter"],
        "transcript_excerpt": text,
        "requires_human_review": True,
    }


def detect_candidates(
    segments: list[dict[str, Any]],
    min_duration: float,
    max_duration: float,
    max_candidates: int,
    campaign_id: str,
    *,
    blocked_keywords: list[str] | None = None,
    hook_templates: list[str] | None = None,
) -> list[dict[str, Any]]:
    is_boxabl = campaign_id.strip().lower() == "boxabl-clipping"
    effective_blocked = (
        list(BOXABL_DEFAULT_BLOCKED_KEYWORDS)
        if blocked_keywords is None and is_boxabl
        else blocked_keywords
    )
    effective_hooks = (
        list(BOXABL_DEFAULT_HOOK_TEMPLATES)
        if hook_templates is None and is_boxabl
        else hook_templates
    )
    min_segments = 2 if min_duration >= 25.0 else 1
    min_words = _min_word_threshold(min_duration)
    scored: list[dict[str, Any]] = []
    general_candidates: list[dict[str, Any]] = []

    for i in range(len(segments)):
        window: list[dict[str, Any]] = []
        for j in range(i, len(segments)):
            window.append(segments[j])
            duration = window[-1]["end"] - window[0]["start"]
            if duration > max_duration:
                break
            if duration < min_duration or len(window) < min_segments:
                continue
            window_text = " ".join(str(item.get("text", "")) for item in window)
            if contains_blocked_keyword(window_text, effective_blocked):
                continue
            if detect_foreign_campaign_leak(campaign_id=campaign_id, text=window_text):
                continue
            candidate = score_window(window, min_duration, max_duration)
            if candidate is not None and candidate["word_count"] >= min_words:
                templated = build_contextual_hook(
                    str(candidate.get("transcript_excerpt", window_text)),
                    str(candidate.get("primary_topic", "")),
                    effective_hooks,
                )
                if templated:
                    candidate["hook_idea"] = templated
                if is_boxabl:
                    candidate["hook_idea"] = normalize_boxabl_spelling(candidate.get("hook_idea", ""))
                    candidate["primary_topic"] = normalize_boxabl_spelling(candidate.get("primary_topic", ""))
                scored.append(candidate)
            elif len(words(window_text)) >= min_words and not scored:
                general = score_general_window(window, min_duration, max_duration)
                templated = build_contextual_hook(
                    str(general.get("transcript_excerpt", window_text)),
                    str(general.get("primary_topic", "")),
                    effective_hooks,
                )
                if templated:
                    general["hook_idea"] = templated
                if is_boxabl:
                    general["hook_idea"] = normalize_boxabl_spelling(general.get("hook_idea", ""))
                    general["primary_topic"] = normalize_boxabl_spelling(general.get("primary_topic", ""))
                general_candidates.append(general)

    pool = scored if scored else general_candidates
    pool.sort(key=lambda item: (-item["score"], abs(item["duration_seconds"] - 45.0), item["start_seconds"]))
    selected: list[dict[str, Any]] = []
    for candidate in pool:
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
        candidate.setdefault("detection_source", "heuristic")
    return selected


def _redact_key(text: Any, api_key: str) -> str:
    out = str(text)
    if api_key:
        out = out.replace(api_key, "[REDACTED]")
    return out


def build_gemini_prompt(
    segments: list[dict[str, Any]],
    min_duration: float,
    max_duration: float,
    max_candidates: int,
    campaign_id: str,
    *,
    hook_templates: list[str] | None = None,
) -> str:
    """Build a structured transcript-ranking prompt for Gemini."""
    lines: list[str] = []
    total_chars = 0
    max_prompt_chars = 100_000
    for seg in segments:
        line = f"[{seg['start']:.2f}-{seg['end']:.2f}] {seg['text']}"
        if total_chars + len(line) + 1 > max_prompt_chars:
            break
        lines.append(line)
        total_chars += len(line) + 1

    if campaign_id == "tony-rx":
        focus_instructions = (
            "for Tony Rx (https://www.tonyrx.com/), portable personalized prescription preparedness kits.\n"
            "Focus on clips that deliver punchy, engaging telehealth, travel/emergency preparedness, or health insights.\n"
            "Product catalog context: Tony Passport ($289.95), Cold, Flu & COVID Kit ($289.95), "
            "Back to College Kit ($289.95), UTI Kit ($99.95), Cruise Kit ($99.95), Dental Kit ($99.95).\n"
            "CTA context: Explore prescription preparedness kits at tonyrx.com.\n"
            "Target hashtags: #tonyrx #travelpreparedness #emergencykit #telehealth #health #shorts #reels.\n"
            "COMPLIANCE RULE: Prescription requires a medical evaluation and clinician approval. "
            "Do not make guaranteed medical outcome claims.\n"
            "Avoid clickbait, profanity, overlapping clips, or any legacy non-Tony-Rx brand references.\n"
        )
    elif campaign_id == "boxabl-clipping":
        focus_instructions = (
            "for BOXABL (https://www.boxabl.com/, agency: Clip Farm), showcasing the BOXABL Casita foldable home.\n"
            "EXACT SPELLING RULE: Always spell BOXABL in all caps as 'BOXABL' in titles, hooks, and captions.\n"
            "Focus on clips that show the 20x20 foldable home, factory assembly, unfolding walkthroughs, or fast setup.\n"
            "Attribution & caption context: mention 'BOXABL Casita foldable home', tag @boxabl, boxabl.com.\n"
            "Target hashtags: #boxabl #casita #foldablehome #modularhomes #shorts #reels.\n"
            "EXCLUSION RULE: Strictly exclude any clip mentioning Kanye West ('kanye', 'kanye west'), "
            "stock/ticker/share price/IPO/investing ('stock', 'ticker', 'share price', 'invest', 'ipo'), "
            "or 'scam', 'trash', 'fake', or 'guaranteed cure'.\n"
            "Avoid clickbait, profanity, overlapping clips, or unrelated campaign branding.\n"
        )
    elif hook_templates:
        focus_instructions = (
            "that deliver punchy, engaging, educational insights, explanations, tips, "
            "or clear takeaways fit for short-form vertical clips.\n"
            "Avoid clickbait, profanity, and overlapping clips.\n"
        )
    else:
        focus_instructions = (
            "that teach one clear, practical business lesson "
            "(AI/automation, unit economics, brand/marketing, customer experience, operations, or leadership).\n"
            "Avoid clickbait, profanity, purely personal/medical discussions without business lessons, and overlapping clips.\n"
        )

    schema_instructions = (
        f"You are selecting candidate short-form clips for campaign '{campaign_id}'.\n"
        f"Select up to {max_candidates} non-overlapping segments between {min_duration:.1f} and "
        f"{max_duration:.1f} seconds long "
        + focus_instructions
        + "Return ONLY valid JSON matching this schema:\n"
        '{"candidates": [{"start_seconds": number, "end_seconds": number, "score": number (0-100), '
        '"primary_topic": string, "hook_idea": string, '
        '"strong_business_evidence": [string], "editorial_reasons": [string]}]}\n\n'
        "Transcript segments:\n"
    )
    return schema_instructions + "\n".join(lines)


def call_gemini_api(
    prompt: str,
    api_key: str,
    model: str = DEFAULT_GEMINI_MODEL,
    timeout: int = 45,
) -> str:
    """Call Gemini generateContent API using the x-goog-api-key header."""
    safe_model = urllib.parse.quote(model, safe=".-_")
    url = f"{GEMINI_API_BASE}/{safe_model}:generateContent"
    payload = json.dumps(
        {
            "contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {
                "temperature": 0.1,
                "responseMimeType": "application/json",
            },
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=payload,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "x-goog-api-key": api_key,
            "User-Agent": "ClipOrbit-Studio",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
        data = json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        raise RuntimeError(
            f"Gemini API HTTP {exc.code}: {_redact_key(body, api_key)[:250]}"
        ) from None
    except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
        raise RuntimeError(
            f"Gemini API error ({type(exc).__name__}): {_redact_key(exc, api_key)[:200]}"
        ) from None

    candidates = data.get("candidates")
    if not isinstance(candidates, list) or not candidates:
        raise RuntimeError("Gemini API returned no candidates")
    parts = candidates[0].get("content", {}).get("parts") or []
    text = "".join(str(p.get("text", "")) for p in parts if isinstance(p, dict)).strip()
    if not text:
        raise RuntimeError("Gemini API returned empty content")
    return text


def parse_gemini_json(raw_text: str) -> list[dict[str, Any]]:
    """Parse Gemini JSON output safely, stripping optional markdown code fences."""
    cleaned = raw_text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```(?:json)?\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned).strip()
    parsed = json.loads(cleaned)
    if isinstance(parsed, dict):
        items = parsed.get("candidates")
    elif isinstance(parsed, list):
        items = parsed
    else:
        raise ValueError("Gemini output must be a JSON object or array")
    if not isinstance(items, list):
        raise ValueError("Gemini output 'candidates' field must be a list")
    return [item for item in items if isinstance(item, dict)]


def _window_from_bounds(
    segments: list[dict[str, Any]],
    start: float,
    end: float,
    min_duration: float,
    max_duration: float,
) -> list[dict[str, Any]]:
    """Snap requested bounds to real transcript segments within duration limits."""
    matched_indices = [idx for idx, s in enumerate(segments) if s["end"] > start and s["start"] < end]
    if not matched_indices:
        return []
    first_idx, last_idx = matched_indices[0], matched_indices[-1]
    while last_idx > first_idx and (segments[last_idx]["end"] - segments[first_idx]["start"]) > max_duration:
        front_excess = start - segments[first_idx]["start"]
        back_excess = segments[last_idx]["end"] - end
        if front_excess >= back_excess:
            first_idx += 1
        else:
            last_idx -= 1
    while (segments[last_idx]["end"] - segments[first_idx]["start"]) < min_duration:
        can_extend_right = (
            last_idx + 1 < len(segments)
            and (segments[last_idx + 1]["end"] - segments[first_idx]["start"]) <= max_duration
        )
        can_extend_left = (
            first_idx - 1 >= 0
            and (segments[last_idx]["end"] - segments[first_idx - 1]["start"]) <= max_duration
        )
        if can_extend_right:
            last_idx += 1
        elif can_extend_left:
            first_idx -= 1
        else:
            break
    dur = segments[last_idx]["end"] - segments[first_idx]["start"]
    if not (min_duration <= dur <= max_duration):
        return []
    return segments[first_idx : last_idx + 1]


def validate_gemini_candidates(
    raw_candidates: list[dict[str, Any]],
    segments: list[dict[str, Any]],
    min_duration: float,
    max_duration: float,
    max_candidates: int,
    campaign_id: str,
    *,
    blocked_keywords: list[str] | None = None,
    hook_templates: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Validate and normalize Gemini-proposed candidates against transcript segments."""
    is_boxabl = campaign_id.strip().lower() == "boxabl-clipping"
    effective_blocked = (
        list(BOXABL_DEFAULT_BLOCKED_KEYWORDS)
        if blocked_keywords is None and is_boxabl
        else blocked_keywords
    )
    effective_hooks = (
        list(BOXABL_DEFAULT_HOOK_TEMPLATES)
        if hook_templates is None and is_boxabl
        else hook_templates
    )

    min_words = _min_word_threshold(min_duration)
    validated: list[dict[str, Any]] = []
    for raw in raw_candidates:
        if not isinstance(raw, dict):
            continue
        try:
            req_start = float(raw["start_seconds"])
            req_end = float(raw["end_seconds"])
        except (KeyError, TypeError, ValueError):
            continue
        if not (math.isfinite(req_start) and math.isfinite(req_end)) or req_end <= req_start:
            continue

        window = _window_from_bounds(segments, req_start, req_end, min_duration, max_duration)
        if not window:
            continue

        start = window[0]["start"]
        end = window[-1]["end"]
        duration = end - start
        text = " ".join(item["text"] for item in window).strip()
        if contains_blocked_keyword(text, effective_blocked):
            continue
        if contains_blocked_keyword(str(raw.get("hook_idea") or ""), effective_blocked):
            continue
        if detect_foreign_campaign_leak(campaign_id=campaign_id, text=text):
            continue
        if detect_foreign_campaign_leak(campaign_id=campaign_id, text=str(raw.get("hook_idea") or "")):
            continue
        tokens = words(text)
        token_count = len(tokens)
        if token_count < min_words:
            continue

        token_set = set(tokens)
        topic_raw = phrase_hits(text.lower(), token_set)
        sorted_topics = sorted(topic_raw.items(), key=lambda kv: (-kv[1], kv[0]))

        try:
            raw_score = float(raw.get("score", 75.0))
        except (TypeError, ValueError):
            raw_score = 75.0
        if not math.isfinite(raw_score):
            raw_score = 75.0
        score = round(max(0.0, min(100.0, raw_score)), 2)

        primary_topic = str(raw.get("primary_topic") or "").strip()
        if not primary_topic:
            primary_topic = sorted_topics[0][0] if sorted_topics else "General business discussion"

        hook_idea = str(raw.get("hook_idea") or "").strip()
        if effective_hooks:
            templated = build_contextual_hook(text, primary_topic, effective_hooks)
            if not hook_idea or not any(
                re.sub(r"\.\.\.\s*$", "", t).strip().lower() in hook_idea.lower()
                for t in effective_hooks
            ):
                hook_idea = templated or hook_idea
        if not hook_idea:
            hook_idea = HOOK_TEMPLATES.get(
                primary_topic, "A practical business insight from the conversation"
            )
        if is_boxabl:
            hook_idea = normalize_boxabl_spelling(hook_idea)
            primary_topic = normalize_boxabl_spelling(primary_topic)

        raw_evidence = raw.get("strong_business_evidence")
        evidence = (
            sorted({str(x).strip()[:60] for x in raw_evidence if str(x).strip()})[:12]
            if isinstance(raw_evidence, list)
            else []
        )
        if not evidence:
            evidence = sorted(
                t for t in STRONG_EVIDENCE
                if (" " in t and t in text.lower()) or (" " not in t and t in token_set)
            )[:12]

        raw_reasons = raw.get("editorial_reasons")
        reasons = (
            [str(x).strip()[:160] for x in raw_reasons if str(x).strip()][:5]
            if isinstance(raw_reasons, list)
            else []
        )
        if not reasons:
            reasons = ["selected by Gemini editorial ranking and verified against transcript"]

        confidences = [
            item["probability"]
            for seg in window
            for item in seg["words"]
            if "probability" in item
        ]
        avg_confidence = statistics.mean(confidences) if confidences else None
        heuristic = score_window(window, min_duration, max_duration)
        components = (
            heuristic["score_components"]
            if heuristic is not None
            else {
                "business_topic_relevance": 0.0,
                "lesson_language": 0.0,
                "examples_and_specifics": 0.0,
                "word_confidence": round(
                    7.5 if avg_confidence is None else max(0.0, min(10.0, avg_confidence * 10.0)),
                    2,
                ),
                "sentence_structure": 0.0,
                "word_count_fit": 0.0,
                "duration_fit": 0.0,
                "personal_context_penalty": 0.0,
            }
        )

        validated.append(
            {
                "start_seconds": round(start, 3),
                "end_seconds": round(end, 3),
                "duration_seconds": round(duration, 3),
                "start_timecode": timecode(start),
                "end_timecode": timecode(end),
                "score": score,
                "score_components": components,
                "strong_business_evidence": evidence,
                "average_word_probability": round(avg_confidence, 4) if avg_confidence is not None else None,
                "word_count": token_count,
                "topic_tags": [topic for topic, _ in sorted_topics] or [primary_topic],
                "primary_topic": primary_topic[:100],
                "hook_idea": hook_idea[:240],
                "editorial_reasons": reasons,
                "transcript_excerpt": text,
                "requires_human_review": True,
                "detection_source": "gemini",
            }
        )

    validated.sort(
        key=lambda item: (-item["score"], abs(item["duration_seconds"] - 45.0), item["start_seconds"])
    )
    selected: list[dict[str, Any]] = []
    for candidate in validated:
        if any(overlap_ratio(candidate, prev) >= 0.40 for prev in selected):
            continue
        selected.append(candidate)
        if len(selected) >= max_candidates:
            break

    campaign_prefix = re.sub(r"[^A-Z0-9]+", "-", campaign_id.upper()).strip("-")[:18] or "CAMPAIGN"
    for rank, candidate in enumerate(selected, start=1):
        candidate["candidate_id"] = f"CO-{campaign_prefix}-{rank:03d}"
        candidate["rank"] = rank
    return selected


def detect_candidates_with_fallback(
    segments: list[dict[str, Any]],
    min_duration: float,
    max_duration: float,
    max_candidates: int,
    campaign_id: str,
    *,
    api_key: str | None = None,
    model: str = DEFAULT_GEMINI_MODEL,
    blocked_keywords: list[str] | None = None,
    hook_templates: list[str] | None = None,
) -> tuple[list[dict[str, Any]], str, str | None]:
    """Use Gemini ranking when GEMINI_API_KEY is available, falling back to heuristics."""
    resolved_key = (os.getenv("GEMINI_API_KEY", "") if api_key is None else api_key).strip()
    fallback_reason: str | None = None
    is_boxabl = campaign_id.strip().lower() == "boxabl-clipping"
    effective_blocked = (
        list(BOXABL_DEFAULT_BLOCKED_KEYWORDS)
        if blocked_keywords is None and is_boxabl
        else blocked_keywords
    )
    effective_hooks = (
        list(BOXABL_DEFAULT_HOOK_TEMPLATES)
        if hook_templates is None and is_boxabl
        else hook_templates
    )

    if resolved_key:
        try:
            prompt = build_gemini_prompt(
                segments,
                min_duration,
                max_duration,
                max_candidates,
                campaign_id,
                hook_templates=effective_hooks,
            )
            if effective_blocked:
                prompt = (
                    f"EXCLUDED KEYWORDS (never select clips mentioning): {', '.join(effective_blocked)}\n"
                    + prompt
                )
            if effective_hooks:
                prompt = (
                    f"REQUIRED HOOK TEMPLATES (use one matching clip context): {', '.join(effective_hooks)}\n"
                    + prompt
                )
            raw_text = call_gemini_api(prompt, resolved_key, model=model)
            raw_candidates = parse_gemini_json(raw_text)
            selected = validate_gemini_candidates(
                raw_candidates,
                segments,
                min_duration,
                max_duration,
                max_candidates,
                campaign_id,
                blocked_keywords=effective_blocked,
                hook_templates=effective_hooks,
            )
            if selected:
                return selected, "gemini", None
            fallback_reason = "Gemini returned no valid candidates matching transcript and duration constraints"
        except Exception as exc:
            fallback_reason = _redact_key(exc, resolved_key)
            print(f"WARNING: Gemini detection failed, falling back to heuristics: {fallback_reason}", file=sys.stderr)

    heuristic_candidates = detect_candidates(
        segments,
        min_duration,
        max_duration,
        max_candidates,
        campaign_id,
        blocked_keywords=effective_blocked,
        hook_templates=effective_hooks,
    )
    return heuristic_candidates, "heuristic", fallback_reason


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--transcript", required=True, help="Path to Whisper transcript.json")
    parser.add_argument("--output-dir", required=True, help="Directory for candidate reports")
    parser.add_argument("--min-duration", type=float, default=None)
    parser.add_argument("--max-duration", type=float, default=None)
    parser.add_argument("--max-candidates", type=int, default=12)
    parser.add_argument("--campaign-id", default=os.getenv("CAMPAIGN_ID", "tony-rx"))
    parser.add_argument("--campaign-file", type=Path, default=None)
    parser.add_argument("--source-url", default="")
    parser.add_argument("--source-provider", default="")
    parser.add_argument("--gemini-model", default=os.getenv("GEMINI_MODEL", DEFAULT_GEMINI_MODEL))
    parser.add_argument("--no-gemini", action="store_true", help="Disable Gemini API and use heuristic scoring only")
    args = parser.parse_args()

    rules = load_campaign_rules(args.campaign_id, args.campaign_file)
    source_policy = load_campaign_source_policy(args.campaign_id, args.campaign_file)
    min_duration = args.min_duration if args.min_duration is not None else (rules.get("min_duration") or 30.0)
    max_duration = args.max_duration if args.max_duration is not None else (rules.get("max_duration") or 60.0)

    if min_duration <= 0 or max_duration <= min_duration:
        parser.error("Duration settings must satisfy 0 < min-duration < max-duration.")
    if args.max_candidates < 1:
        parser.error("max-candidates must be at least 1.")

    transcript_path, output_dir = Path(args.transcript), Path(args.output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    source_url = ""
    source_provider = ""
    source_sha256 = ""
    try:
        metadata, segments = load_segments(transcript_path)
        source_url = args.source_url.strip() or str(metadata.get("source_url") or "").strip()
        source_provider = args.source_provider.strip() or str(metadata.get("source_provider") or "").strip()
        source_sha256 = str(metadata.get("source_sha256") or "").strip()
        provenance_issues = validate_source_and_campaign(
            campaign_id=args.campaign_id,
            declared_campaign_id=str(metadata.get("campaign_id") or "").strip(),
            source_campaign_id=str(metadata.get("source_campaign_id") or "").strip(),
            source_provider=source_provider,
            source_url=source_url,
            source_file=str(metadata.get("source_file") or "").strip(),
            source_policy=source_policy,
        )
        if provenance_issues:
            raise ValueError("Source provenance validation failed: " + "; ".join(provenance_issues))
        if rules.get("english_only"):
            lang = str(metadata.get("language") or "").strip().lower()
            if lang and not lang.startswith("en"):
                raise ValueError(f"Campaign {args.campaign_id} requires English-only transcripts (got {lang!r})")
        api_key = "" if args.no_gemini else os.getenv("GEMINI_API_KEY", "").strip()
        candidates, source, fallback_reason = detect_candidates_with_fallback(
            segments,
            min_duration,
            max_duration,
            args.max_candidates,
            args.campaign_id,
            api_key=api_key,
            model=args.gemini_model,
            blocked_keywords=rules.get("blocked_keywords") or None,
            hook_templates=rules.get("hook_templates") or None,
        )
        for cand in candidates:
            cand["campaign_id"] = args.campaign_id
            cand["source_campaign_id"] = args.campaign_id
            if source_url:
                cand["source_url"] = source_url
            if source_provider:
                cand["source_provider"] = source_provider
            if source_sha256:
                cand["source_sha256"] = source_sha256
    except (ValueError, OSError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    if not candidates:
        print("ERROR: No candidate windows met the configured business-evidence criteria.", file=sys.stderr)
        return 2

    method_desc = (
        f"Gemini API ({args.gemini_model}) with deterministic transcript validation"
        if source == "gemini"
        else "weighted deterministic transcript heuristics; no external LLM"
    )
    report = {
        "campaign_id": args.campaign_id,
        "source_campaign_id": args.campaign_id,
        "source_file": metadata.get("source_file", transcript_path.name),
        "source_provider": source_provider,
        "source_url": source_url,
        "source_sha256": source_sha256,
        "transcript_model": metadata.get("model", "unknown"),
        "language": metadata.get("language", "unknown"),
        "episode_duration_seconds": metadata.get("audio_duration_seconds") or metadata.get("duration"),
        "detection_method": method_desc,
        "detection_source": source,
        "gemini_fallback_reason": fallback_reason,
        "duration_constraints_seconds": {"minimum": min_duration, "maximum": max_duration},
        "candidate_count": len(candidates),
        "important_limitations": [
            "Scores are heuristic or AI-assisted ranking signals, not probabilities or guarantees of clip quality.",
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
    print(f"Duration range: {min_duration:.0f}-{max_duration:.0f} seconds")
    print(f"Method: {method_desc}")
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
