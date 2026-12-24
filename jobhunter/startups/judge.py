"""Multi-aspect LLM judge for small target startups (no JD required).

Unlike jobhunter/llm/judge.py (which evaluates a specific job description with
title/years/salary), this evaluates a *company* for spontaneous outreach across
four explicit 0-100 axes, then computes the weighted overall score in Python so
weights stay transparent and re-tunable without re-calling the LLM.
"""
from __future__ import annotations

from ..llm import provider
from ..llm.profile import profile_text

WEIGHTS = {
    "tech": 0.40,
    "hiring": 0.25,
    "visa_lang": 0.20,
    "competition": 0.15,
}

SYSTEM = (
    "You evaluate whether a small European startup is worth targeting for spontaneous outreach "
    "(cold email + tailored CV) by a junior/new-grad ML engineer.\n\n"
    "Candidate facts:\n"
    "- MSc Computer Science (Sorbonne University, Mention Très Bien) + French engineering degree.\n"
    "- Two co-equal core strengths: (1) LLM/NLP engineering (fine-tuning, RAG, agentic workflows, "
    "evaluation / LLM-as-a-judge), and (2) Computer Vision / Medical Imaging (segmentation, 2D/3D "
    "point clouds, clinical CT/CTA).\n"
    "- Chinese national based in Paris with French RECE permit (can start immediately in France "
    "above EUR 39,582/yr without foreign sponsorship; open to relocating to Belgium, Netherlands, "
    "Germany, Luxembourg, or Ireland with employer work-permit sponsorship / EU Blue Card).\n"
    "- Speaks English and French (not German or Dutch).\n\n"
    "Score each axis independently from 0 to 100:\n"
    "1. score_tech: Genuine product/engineering fit with LLM/NLP or Computer Vision/Medical Imaging. "
    "Score low (<30) if the startup is pure CRUD/marketing/marketplace/hardware without real ML work.\n"
    "2. score_hiring: Likelihood of hiring a junior ML engineer soon (recent Seed/Series A funding, "
    "active /careers or open application invite, small growing tech team).\n"
    "3. score_visa_lang: Practicality for this candidate. France = high (80-100); English-working "
    "tech startups in NL/DE/BE/LU/IE = moderate-high (60-85); German/Dutch-only local SMEs or "
    "defense/citizenship-gated firms = very low (0-25).\n"
    "4. score_competition: Small-company low-competition advantage (small Seed/Series A team, "
    "not a famous unicorn or ESN, not already flooded on LinkedIn/ATS).\n"
)

PROMPT = """CANDIDATE PROFILE:
{profile}

STARTUP TO EVALUATE:
Name: {name}
Country / City: {country} / {city}
Funding: {stage} {amount} ({funded_at})
Website: {website}
Careers URL: {careers_url}
Detected ATS: {detected_ats}
Already in our ATS/jobs: in_ats={in_ats}, jobs_count={jobs_count}
Summary: {summary}

WEBSITE / CAREERS TEXT:
{site_text}

Return ONLY JSON with: score_tech, score_hiring, score_visa_lang, score_competition (each int 0-100),
verdict (strong|good|stretch|weak), and reasons (<= 3 concrete sentences)."""

RESULT_SCHEMA = {
    "type": "object",
    "properties": {
        "score_tech": {"type": "integer", "minimum": 0, "maximum": 100},
        "score_hiring": {"type": "integer", "minimum": 0, "maximum": 100},
        "score_visa_lang": {"type": "integer", "minimum": 0, "maximum": 100},
        "score_competition": {"type": "integer", "minimum": 0, "maximum": 100},
        "verdict": {"type": "string", "enum": ["strong", "good", "stretch", "weak"]},
        "reasons": {"type": "string"},
    },
    "required": ["score_tech", "score_hiring", "score_visa_lang", "score_competition",
                 "verdict", "reasons"],
}


def weighted_score(tech: int, hiring: int, visa_lang: int, competition: int) -> int:
    raw = (
        WEIGHTS["tech"] * tech
        + WEIGHTS["hiring"] * hiring
        + WEIGHTS["visa_lang"] * visa_lang
        + WEIGHTS["competition"] * competition
    )
    return int(max(0, min(100, round(raw))))


def _clamp(v) -> int:
    try:
        return int(max(0, min(100, int(v))))
    except (TypeError, ValueError):
        return 0


def judge_startup(startup: dict) -> dict:
    prompt = PROMPT.format(
        profile=profile_text(),
        name=startup.get("name", ""),
        country=startup.get("country", "Other"),
        city=startup.get("city", "") or "unspecified",
        stage=startup.get("funding_stage", "") or "unknown",
        amount=startup.get("funding_amount", ""),
        funded_at=startup.get("funded_at", ""),
        website=startup.get("website", "") or "none",
        careers_url=startup.get("careers_url", "") or "none",
        detected_ats=startup.get("detected_ats", "") or "none",
        in_ats=bool(startup.get("in_ats")),
        jobs_count=int(startup.get("jobs_count", 0)),
        summary=startup.get("summary", ""),
        site_text=(startup.get("site_text") or "(no website text fetched)")[:8000],
    )
    data = provider.generate_json(
        prompt,
        system=SYSTEM,
        json_schema=RESULT_SCHEMA,
        model=provider.FAST_MODEL,
        max_tokens=700,
        step="startup judge",
    )
    t = _clamp(data.get("score_tech"))
    h = _clamp(data.get("score_hiring"))
    v = _clamp(data.get("score_visa_lang"))
    c = _clamp(data.get("score_competition"))
    return {
        "score_tech": t,
        "score_hiring": h,
        "score_visa_lang": v,
        "score_competition": c,
        "llm_score": weighted_score(t, h, v, c),
        "llm_verdict": str(data.get("verdict", "")),
        "llm_reasons": str(data.get("reasons", "")),
    }
