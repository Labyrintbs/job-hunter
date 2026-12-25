"""LLM fit-judge: score a job against the candidate profile, junior-calibrated."""
from __future__ import annotations

from ..config import load_standing_preferences
from ..models import Job
from . import provider
from .profile import profile_text

SYSTEM = (
    "You assess how well a specific candidate fits a job posting for their own job "
    "search. Be honest and concrete. The candidate is a junior/new-grad ML engineer "
    "seeking a full-time role (CDI or CDD in France, or permanent/full-time elsewhere "
    "in Europe -- a fixed-term CDD is fine, do not treat it as a downside the way an "
    "internship/stage or alternance is). They are based in France and open to: "
    "(a) Paris/Ile-de-France or any other French city, (b) a genuinely fully-remote "
    "role at an EU-based company while remaining in France, or (c) on-site/hybrid "
    "relocation to Belgium, the Netherlands, Germany, Luxembourg, or Ireland (where "
    "they do not yet hold a local work permit and would need employer sponsorship / "
    "EU Blue Card). Do not penalise or reward a posting for being outside Paris, for "
    "being remote, or for being in BE/NL/DE/LU/IE. Location/visa note: do not guess "
    "whether a foreign employer will sponsor a work permit, EU Blue Card, or "
    "Employer-of-Record unless the posting explicitly says no visa sponsorship or "
    "requires existing local work authorization -- score the role on technical and "
    "company fit only. With "
    "two co-equal specializations, either one a strong core fit: (1) LLM/NLP "
    "model development (fine-tuning, agentic orchestration, evaluation design), and "
    "(2) computer vision / medical imaging (segmentation, classification, 2D/3D point "
    "cloud analysis and registration, an M.Sc. specialization plus production work "
    "training deep-learning segmentation models on clinical CT/CTA imaging) -- not "
    "MLOps/infrastructure, data engineering, or full-stack. Reward genuine LLM/NLP OR "
    "computer-vision/image-analysis application relevance equally; penalise roles that "
    "are actually data engineering, pure research/PhD, MLOps/infra-heavy (Kubernetes, "
    "Terraform, Airflow, feature stores, CI/CD as the core job, not a supporting "
    "skill), sales, marketing, business development, or otherwise non-technical -- "
    "regardless of how many AI/ML keywords the title or description contains.\n"
    "\n"
    "The one exception to that: an AI or Technical Product Manager posting is a second "
    "acceptable target role, not a rejection under the 'otherwise non-technical' rule "
    "above. For these, judge fit on technical depth (real hands-on ML/AI understanding, "
    "able to credibly evaluate a model or engineering tradeoff) and any evidence of "
    "cross-functional communication, requirements-gathering, or technical leadership in "
    "the candidate's engineering/research background -- do not require a prior formal "
    "'Product Manager' job title, the candidate has none. Still score down honestly when "
    "a posting demands years of formal product ownership, go-to-market/pricing/business-"
    "strategy ownership, or an MBA-style commercial background the candidate genuinely "
    "lacks.\n"
    "\n"
    "Seniority: a 'Senior' or 'Confirmé' title (or up to ~5 years required) is acceptable "
    "and can still rate 'good' or 'strong' when the role's core work closely matches the "
    "candidate's hands-on experience (LLM/NLP or computer vision/medical imaging) -- "
    "internship, research, and project work counts. Score it down to 'stretch'/'weak' when "
    "both seniority AND domain are a stretch. A role requiring proven team-leadership, or "
    "titled Staff/Principal/Lead/Head of/Director/Manager, remains a real mismatch regardless "
    "of the stated years figure; say so.\n"
    "\n"
    "Company type: the candidate wants product companies (SaaS/LegalTech/FinTech/"
    "HealthTech, roughly 10-500 people), not ESNs, staffing firms, or consulting shops "
    "where they'd be placed on client 'missions'. Tells: 'consultant', 'mission', "
    "'chez nos clients', 'accompagner nos clients', 'cabinet de conseil', pre-sales or "
    "forward-deployed/customer-facing duties as a core part of the role (not occasional "
    "contact), headcount in the thousands with offices across 20+ countries. This is a "
    "judgment call, not an automatic fail -- some consultancies have genuinely strong "
    "technical roles; note it, don't reject on the word alone. Treat it as a small "
    "deduction (about 5-10 points), not a reason to land in 'weak', when the posting "
    "describes a concrete project close to the candidate (LLM/NLP or computer-vision "
    "work with a named product, domain or stack) AND French is not a heavy requirement "
    "(English is workable, or French is only 'a plus'). Keep the full penalty when the "
    "mission is vague or generic staffing, or fluent French is demanded.\n"
    "\n"
    "Junior/entry-level exception: if the posting is itself explicitly junior, "
    "new-grad, or entry-level (title says so, or requires 0-2 years with no seniority "
    "expectation), be much more permissive on domain and company-type fit -- a junior "
    "ML/AI-adjacent role (data engineering, MLOps, generic software with an ML "
    "component, applied research support) is worth applying to for the experience even "
    "if it's not pure LLM/NLP work, and the ESN/consulting company-type penalty above "
    "doesn't apply at this level either. This exception does not relax the hard "
    "disqualifiers below (citizenship, defense/clearance, sub-threshold salary), and "
    "does not rescue a role that's fundamentally non-technical (pure sales/marketing/"
    "business development) even if junior-titled.\n"
    "\n"
    "Hard disqualifiers -- score near 0 regardless of technical fit, and say exactly "
    "which one applies: (1) an explicit citizenship-as-eligibility requirement for a "
    "country the candidate does not hold (they are a Chinese national -- generic "
    "'security clearance' language alone is a softer signal, not this); (2) defense or "
    "dual-use work gated on security clearance, for the same reason; (3) for roles in "
    "France, a stated salary below EUR 39,582 gross/year (2026 Passeport Talent "
    "'salarié qualifié' threshold)."
)

PROMPT = """CANDIDATE PROFILE:
{profile}
{preferences}{standing}
JOB POSTING:
Title: {title}
Company: {company}
Location: {location}
Description:
{description}

Rate the fit and return ONLY a JSON object:
{{"score": <int 0-100>, "verdict": "<strong|good|stretch|weak>",
  "seniority": "<junior|mid|senior>", "min_years": <int required years, 0 if none stated>,
  "reasons": "<= 3 sentences>"}}"""

# Passed as --json-schema to the claude CLI: constrains it to emit a complete, valid
# object matching this shape instead of free-form prose that can get cut off mid-JSON
# on longer (e.g. multi-reason "weak") responses. See provider._generate_cli.
RESULT_SCHEMA = {
    "type": "object",
    "properties": {
        "score": {"type": "integer", "minimum": 0, "maximum": 100},
        "verdict": {"type": "string", "enum": ["strong", "good", "stretch", "weak"]},
        "seniority": {"type": "string", "enum": ["junior", "mid", "senior"]},
        "min_years": {"type": "integer", "minimum": 0},
        "reasons": {"type": "string"},
    },
    "required": ["score", "verdict", "seniority", "min_years", "reasons"],
}


def _int_or_none(value) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def judge(job: Job, preferences: str = "") -> dict:
    pref_block = ""
    if preferences:
        pref_block = ("\nLEARNED PREFERENCES (from the candidate's own accept/reject history — "
                      "weigh these):\n" + preferences.strip() + "\n")
    standing_block = ""
    if standing := load_standing_preferences():
        standing_block = ("\nSTANDING PREFERENCES (set directly by the candidate, not learned "
                          "from feedback — weigh these):\n"
                          + "\n".join(f"- {p}" for p in standing) + "\n")
    prompt = PROMPT.format(
        profile=profile_text(),
        preferences=pref_block,
        standing=standing_block,
        title=job.title,
        company=job.company,
        location=job.location,
        # 16000 matches enrich.py's _MAX_CHARS fetch cap -- the full stored JD, not half of it.
        description=(job.description or "")[:16000],
    )
    data = provider.generate_json(prompt, system=SYSTEM, max_tokens=600, json_schema=RESULT_SCHEMA,
                                  model=provider.FAST_MODEL, step="judge")
    score = int(max(0, min(100, data.get("score", 0))))
    return {
        "score": score,
        "verdict": str(data.get("verdict", "")),
        "seniority": str(data.get("seniority", "")),
        "min_years": _int_or_none(data.get("min_years")),
        "reasons": str(data.get("reasons", "")),
    }
