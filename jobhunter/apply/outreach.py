"""Spontaneous cold-outreach email + tailored 1-page CV generator for small startups.

Generates a crisp 120-160 word cold email grounded in the startup's real website
text and the candidate's CV (adapting France RECE vs. BE/NL/DE/LU/IE sponsorship),
plus a compiled 1-page CV saved alongside it under data/cv/startup-<id>-<slug>/.
"""
from __future__ import annotations

import re
from pathlib import Path

from .. import db, lang as lang_mod, match
from ..config import load_search_config
from ..llm import provider
from ..llm.profile import profile_text
from ..models import Job
from ..tailor import engine as cv_engine
from .cover_letter import OVERCLAIM_PHRASES, STOCK_PHRASES, _ensure_signature, _numbers

MAX_OUTREACH_WORDS = 210
_FRENCH_ONLY = re.compile(r"\b(?:CDI|CDD|RECE)\b")

SYSTEM = (
    "You write short, high-signal spontaneous cold emails from a junior ML engineer to founders "
    "or engineering leads at small European startups (no open job posting required). Rules:\n\n"
    "- Include a concise 'Subject: ...' first line, followed by 3 very short paragraphs "
    "(120 to 160 words total in the body), written in {language}.\n"
    "- Paragraph 1: one concrete observation about the startup's product or technical problem "
    "from the website text below (never generic praise, never 'I am writing to apply').\n"
    "- Paragraph 2: ONE concrete project or internship from the candidate's CV with real numbers "
    "that directly mirrors what this startup builds. Keep evaluation claims exact (never upgrade "
    "an LLM-as-a-judge score into 'verified citations').\n"
    "- Paragraph 3: brief availability + low-friction ask for a 15-minute call or to share the "
    "attached CV, signed 'Hongming Fang'.\n"
    "- Plain, direct prose. No stock phrases (passionate about, dynamic team, innovative company), "
    "no em-dashes or en-dashes, no invented numbers or tools."
)

PROMPT = """CANDIDATE CV:
{profile}

TARGET STARTUP:
Name: {name}
Location: {location}
Funding: {stage} {amount}
Summary: {summary}
Website / Careers text:
{site_text}
{location_note}{feedback_block}
Write the Subject line and email body only (no placeholders like [Founder Name] — use 'Hi {name} team,' or 'Bonjour l'équipe {name},')."""


def _choose_lang(startup: dict, explicit: str | None = None) -> str:
    if explicit in ("fr", "en"):
        return explicit
    if startup.get("country") == "France":
        detected = lang_mod.detect(startup.get("site_text") or startup.get("summary") or "")
        if detected == "fr":
            return "fr"
    return "en"


def _location_note(startup: dict, language: str) -> str:
    cfg = load_search_config()
    loc = f"{startup.get('city', '')} {startup.get('country', '')}".strip()
    outside = bool(loc) and match.is_outside_france(loc, cfg)
    if outside:
        return (
            "\nLOCATION & VISA NOTE (startup is outside France):\n"
            "- Do NOT use French terms (CDI, CDD, RECE).\n"
            "- State briefly that the candidate is based in Paris, available immediately, open to "
            "relocating, and eligible for employer work-permit sponsorship (EU Blue Card / local permit).\n"
        )
    if language == "fr":
        return "\nLOCATION NOTE: basé à Paris, disponible immédiatement (autorisation de travail RECE en France).\n"
    return "\nLOCATION NOTE: based in Paris, available immediately (French RECE work permit, no sponsorship needed in France).\n"


def check_email(text: str, source_text: str, outside_france: bool = False) -> list[str]:
    found: list[str] = []
    words = len(text.split())
    if words > MAX_OUTREACH_WORDS:
        found.append(f"{words} words, keep under 160 words")
    if "—" in text or "–" in text:
        found.append("remove em-dashes/en-dashes")
    low = text.lower()
    if stock := [p for p in STOCK_PHRASES if p in low]:
        found.append("rewrite stock phrases: " + ", ".join(stock))
    if over := [p for p in OVERCLAIM_PHRASES if p in low and p not in source_text.lower()]:
        found.append("do not upgrade judge score to verified: " + ", ".join(over))
    if bad := sorted(_numbers(text) - _numbers(source_text)):
        found.append("remove numbers not in CV/site: " + ", ".join(bad))
    if outside_france and (fr := sorted(set(_FRENCH_ONLY.findall(text)))):
        found.append("remove France-only terms: " + ", ".join(fr))
    return found


def draft_email(startup: dict, language: str = "en", feedback: str = "") -> str:
    lang_desc = ("French (professional 'vous' register, keep standard ML terms in English)"
                 if language == "fr" else "English")
    profile = profile_text(language)
    loc = ", ".join(filter(None, [startup.get("city", ""), startup.get("country", "")])) or "Europe"
    fb = f"\nPrevious draft had issues: {feedback}. Fix them.\n" if feedback else ""
    prompt = PROMPT.format(
        profile=profile,
        name=startup["name"],
        location=loc,
        stage=startup.get("funding_stage", "") or "early-stage",
        amount=startup.get("funding_amount", ""),
        summary=startup.get("summary", ""),
        site_text=(startup.get("site_text") or startup.get("summary") or "")[:6000],
        location_note=_location_note(startup, language),
        feedback_block=fb,
    )
    return provider.generate(
        prompt,
        system=SYSTEM.format(language=lang_desc),
        max_tokens=600,
        step="startup outreach",
    ).strip()


def generate_outreach(startup_id: int, language: str | None = None,
                      with_cv: bool = True) -> dict:
    """Draft cold email + tailored 1-page CV for a startup in target_startups."""
    db.init_db()
    cfg = load_search_config()
    with db.connect() as conn:
        row = db.get_startup(conn, startup_id)
        if not row:
            return {"error": f"startup #{startup_id} not found"}
        st = dict(row)

    lang = _choose_lang(st, language)
    loc = ", ".join(filter(None, [st.get("city", ""), st.get("country", "")])) or st.get("country", "")
    outside = bool(loc) and match.is_outside_france(loc, cfg)

    out_dir = cv_engine.CV_OUT_DIR / f"startup-{startup_id}-{cv_engine._slug(st['name'])}"
    out_dir.mkdir(parents=True, exist_ok=True)

    source_text = profile_text(lang) + "\n" + (st.get("site_text") or "") + "\n" + (st.get("summary") or "")
    email = draft_email(st, language=lang)
    issues = check_email(email, source_text, outside_france=outside)
    if issues:
        retry = draft_email(st, language=lang, feedback="; ".join(issues))
        if len(check_email(retry, source_text, outside_france=outside)) <= len(issues):
            email = retry

    email_path = out_dir / "outreach_email.md"
    header = f"# Spontaneous Outreach — {st['name']}\n\n{st.get('website') or st.get('source_url') or ''}\n\n---\n\n"
    email_path.write_text(header + _ensure_signature(email) + "\n", encoding="utf-8")

    cv_pdf = ""
    if with_cv:
        synth_job = Job(
            source="startup_outreach",
            external_id=f"startup-{startup_id}",
            title="Machine Learning Engineer",
            company=st["name"],
            location=loc,
            url=st.get("website") or "",
            description=(st.get("summary", "") + "\n\n" + (st.get("site_text") or ""))[:8000],
        )
        res = cv_engine.tailor(synth_job, job_id=startup_id, out_dir=out_dir,
                               language=lang, pages=1)
        if res.pdf_path:
            cv_pdf = str(res.pdf_path)

    with db.connect() as conn:
        conn.execute(
            """UPDATE target_startups SET
                 outreach_status = CASE WHEN outreach_status IN ('new', 'researching') THEN 'drafted' ELSE outreach_status END,
                 outreach_path = ?, cv_pdf_path = CASE WHEN ? != '' THEN ? ELSE cv_pdf_path END,
                 updated_at = datetime('now')
               WHERE id = ?""",
            (str(email_path), cv_pdf, cv_pdf, startup_id),
        )
    return {"startup_id": startup_id, "language": lang, "email_path": str(email_path),
            "cv_pdf": cv_pdf, "compiled": bool(cv_pdf)}
