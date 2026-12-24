"""Rule-based screening and scoring for discovered small startups.

Mirrors jobhunter/match.py: cheap deterministic triage so obvious noise (wrong
country, late-stage giants, ESNs, non-tech businesses, defense/citizenship) is
auto-hidden into `filtered=1` before spending HTTP enrichment or LLM tokens.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urlparse

from .. import match as job_match

TARGET_COUNTRIES = ("France", "Belgium", "Netherlands", "Germany", "Luxembourg", "Ireland")

_STRONG_LLM_TERMS = (
    "llm", "large language model", "generative ai", "genai", "agentic", "ai agent",
    "nlp", "natural language", "rag", "legaltech", "legal ai", "document ai",
    "ia générative", "agents ia", "traitement du langage",
)
_STRONG_CV_TERMS = (
    "computer vision", "medical imaging", "radiology", "pathology", "3d vision",
    "point cloud", "autonomous", "robotics", "visual inspection", "imagerie médicale",
    "vision par ordinateur", "segmentation",
)
_GENERAL_ML_TERMS = (
    "machine learning", "deep learning", "artificial intelligence", "intelligence artificielle",
    "data science", "ai-powered", "ai platform", "ai startup", "mlops", "world model",
    "speech ai", "voice ai", "audio ai", "spatial ai", "pathology ai", "radiology ai",
    "vector search", "vector database", "model router", "inference",
)
_LATE_STAGE_RE = re.compile(r"\b(?:series\s*[d-g]|pre-ipo|ipo|unicorn|publicly traded)\b", re.I)
_DEFENSE_RE = re.compile(r"\b(?:defense|defence|military|weapons|munitions|dual-use|nato|défense)\b", re.I)
_EARLY_STAGE_RE = re.compile(r"\b(?:pre-?seed|seed|series\s*a|amorçage|série\s*a)\b", re.I)
_SERIES_B_RE = re.compile(r"\b(?:series\s*b|série\s*b)\b", re.I)


def extract_domain(url: str) -> str:
    if not url:
        return ""
    u = url.strip()
    if "://" not in u:
        u = "https://" + u
    host = (urlparse(u).hostname or "").lower()
    return host[4:] if host.startswith("www.") else host


def normalize_country(country: str, city: str, config: dict) -> str:
    raw = f"{city} {country}".strip()
    if not raw:
        return "Other"
    detected = job_match.detect_country(raw, config)
    return detected


@dataclass
class StartupScreening:
    country: str
    rule_score: int
    rule_reasons: str
    filtered: bool
    filter_reason: str


def screen_startup(startup: dict, config: dict, *,
                   in_ats: bool = False, jobs_count: int = 0) -> StartupScreening:
    """Score and filter a candidate startup before enrichment/judging."""
    name = (startup.get("name") or "").strip()
    summary = (startup.get("summary") or "").strip()
    stage = (startup.get("funding_stage") or "").strip()
    country = normalize_country(startup.get("country", ""), startup.get("city", ""), config)
    text = f" {name} {summary} {stage} ".lower()

    reasons: list[str] = []
    flags: list[str] = []
    pts = 0

    # Domain relevance (max 40)
    llm_hits = [t for t in _STRONG_LLM_TERMS if t in text]
    cv_hits = [t for t in _STRONG_CV_TERMS if t in text]
    gen_hits = [t for t in _GENERAL_ML_TERMS if t in text]
    if llm_hits:
        pts += 40
        reasons.append(f"LLM/NLP: {', '.join(llm_hits[:3])}")
    elif cv_hits:
        pts += 35
        reasons.append(f"CV/Imaging: {', '.join(cv_hits[:3])}")
    elif gen_hits:
        pts += 20
        reasons.append(f"AI/ML: {', '.join(gen_hits[:3])}")
    else:
        flags.append("no AI/ML signal")

    # Funding stage (max 25)
    if _LATE_STAGE_RE.search(text):
        flags.append("late stage (Series D+/IPO)")
    elif _EARLY_STAGE_RE.search(text):
        pts += 25
        reasons.append("early stage (Seed/Series A)")
    elif _SERIES_B_RE.search(text):
        pts += 15
        reasons.append("Series B")
    else:
        pts += 5
        reasons.append("stage unknown")

    # Geography (max 20)
    if country == "France":
        pts += 20
        reasons.append("geo: France (RECE ready)")
    elif country in TARGET_COUNTRIES:
        pts += 12
        reasons.append(f"geo: {country} (EU relocation)")
    else:
        flags.append(f"outside target countries ({startup.get('country') or 'unknown'})")

    # Overlap / low-competition bonus (max 15)
    if in_ats or jobs_count > 0:
        overlap_note = []
        if in_ats:
            overlap_note.append("already in ATS")
        if jobs_count > 0:
            overlap_note.append(f"{jobs_count} job(s) in DB")
        reasons.append("overlap: " + ", ".join(overlap_note))
    else:
        pts += 15
        reasons.append("low-competition: not in ATS/jobs")

    # Hard gates: blocklist, ESN, defense/citizenship
    blocked = {b.lower() for b in config.get("company_blocklist", [])}
    if name.lower() in blocked:
        flags.append("blocked company")
    if job_match.is_esn(name, config.get("esn_companies", [])):
        flags.append("ESN/consultancy")
    if job_match.has_citizenship_requirement(text) or _DEFENSE_RE.search(text):
        flags.append("defense/citizenship gate")

    pts = max(0, min(100, pts))
    if not flags and pts < 35:
        flags.append("rule_score<35")

    return StartupScreening(
        country=country,
        rule_score=pts,
        rule_reasons="; ".join(reasons),
        filtered=bool(flags),
        filter_reason="; ".join(flags),
    )
