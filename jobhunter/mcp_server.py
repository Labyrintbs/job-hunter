"""Model Context Protocol (MCP) server for Job Hunter (stdio transport).

Exposes Job Hunter's deterministic capabilities (config, onboarding CV validation,
scoped fetching, job querying, email-sync status updates, and LaTeX CV compiling)
to any MCP-compatible host (Claude Desktop, Cursor, Antigravity, Gemini CLI).

Every tool is decorated with `@_guarded`, so bad LLM inputs or transient failures
return structured `{"ok": False, "error": ..., "hint": ...}` JSON instead of
crashing the server, and every call is logged to SQLite `mcp_calls` for auditability.
"""
from __future__ import annotations

import functools
import json
import re
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import yaml

from . import db, match, pipeline
from .config import (
    CANDIDATE_EXAMPLE_PATH,
    CANDIDATE_PATH,
    COMPANIES_PATH,
    CONFIG_PATH,
    REPO_ROOT,
    SCORING_PATH,
    add_company,
    backup_user_file,
    load_candidate_config,
    load_companies,
    load_search_config,
)
from .tailor import engine as cv_engine
from .tailor import snippet_bank

try:
    from mcp.server.mcpserver import MCPServer as _MCPServer
except ImportError:  # mcp < 2.0 fallback
    from mcp.server.fastmcp import FastMCP as _MCPServer  # type: ignore[no-redef]

LOG_MCP_CALLS = True
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_SAFE_SEARCH_KEYS = {
    "query", "countries", "locations", "major_cities", "relocation_countries",
    "relocation_cities", "allow_remote_france", "allow_remote_europe", "languages",
    "exclude_terms", "company_blocklist", "seniority", "staleness_days", "wttj",
    "linkedin", "eures", "arbeitnow", "aijobs",
}


def _log_mcp(tool: str, ok: bool, started: float, error: str = "") -> None:
    if not LOG_MCP_CALLS:
        return
    try:
        db.init_db()
        with db.connect() as conn:
            db.record_mcp_call(conn, tool, ok, int((time.perf_counter() - started) * 1000), error)
    except Exception:
        pass


def _guarded(fn):
    """Boundary guard decorator: catches exceptions, logs to mcp_calls, returns structured JSON."""
    tool_name = fn.__name__.removeprefix("tool_")

    @functools.wraps(fn)
    def wrapper(*args, **kwargs) -> dict[str, Any]:
        started = time.perf_counter()
        try:
            result = fn(*args, **kwargs)
            ok = bool(result.get("ok", True)) if isinstance(result, dict) else True
            err = str(result.get("error", "")) if isinstance(result, dict) and not ok else ""
            _log_mcp(tool_name, ok, started, err)
            return result
        except Exception as exc:
            msg = f"{type(exc).__name__}: {exc}"
            _log_mcp(tool_name, False, started, msg)
            return {
                "ok": False,
                "error": msg,
                "hint": "Check argument types/values and retry, or call mcp_health() to inspect recent errors.",
            }

    return wrapper


# ---------------------------------------------------------------------------
# Pure tool implementations (directly unit-testable without stdio transport)
# ---------------------------------------------------------------------------

@_guarded
def tool_get_config(section: str = "all") -> dict[str, Any]:
    sec = (section or "all").strip().lower()
    valid = {"all", "candidate", "search", "scoring", "companies"}
    if sec not in valid:
        return {"ok": False, "error": f"unknown section {section!r}",
                "hint": f"Use one of: {', '.join(sorted(valid))}"}
    has_base_cv = any(
        p.name != "cv_base.example.tex"
        for p in (REPO_ROOT / "templates").glob("cv_base*.tex")
    )
    has_jobs = False
    if db.DB_PATH.exists():
        try:
            with db.connect() as conn:
                has_jobs = conn.execute("SELECT 1 FROM jobs LIMIT 1").fetchone() is not None
        except Exception:
            has_jobs = False
    out: dict[str, Any] = {
        "ok": True,
        "candidate_configured": CANDIDATE_PATH.exists(),
        "has_existing_setup": has_base_cv or has_jobs,
    }
    if sec in ("all", "candidate"):
        out["candidate"] = load_candidate_config()
    if sec in ("all", "search"):
        out["search"] = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8")) or {}
    if sec in ("all", "scoring"):
        out["scoring"] = yaml.safe_load(SCORING_PATH.read_text(encoding="utf-8")) or {}
    if sec in ("all", "companies"):
        out["companies_count"] = len(load_companies())
        out["companies"] = load_companies()[:100]
    return out


@_guarded
def tool_update_candidate_profile(profile: dict[str, Any], overwrite: bool = False) -> dict[str, Any]:
    if not isinstance(profile, dict) or not profile:
        return {"ok": False, "error": "profile must be a non-empty JSON object",
                "hint": "Read jobhunter://config/candidate-example for the expected fields."}
    if not str(profile.get("name", "")).strip():
        return {"ok": False, "error": "profile.name is required",
                "hint": "Include at least 'name' and 'target_roles' in profile."}
    if CANDIDATE_PATH.exists() and not overwrite:
        return {"ok": False, "error": "config/candidate.yaml already exists",
                "hint": "Confirm with the user before replacing their profile, then call again with overwrite=True."}
    backup = backup_user_file(CANDIDATE_PATH)
    CANDIDATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    CANDIDATE_PATH.write_text(
        yaml.safe_dump(profile, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )
    return {"ok": True, "path": str(CANDIDATE_PATH),
            "backup": str(backup) if backup else ""}


@_guarded
def tool_update_search_config(patch: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(patch, dict) or not patch:
        return {"ok": False, "error": "patch must be a non-empty JSON object",
                "hint": f"Allowed top-level keys: {', '.join(sorted(_SAFE_SEARCH_KEYS))}"}
    unknown = sorted(set(patch) - _SAFE_SEARCH_KEYS)
    if unknown:
        return {"ok": False, "error": f"unsupported search.yaml keys: {', '.join(unknown)}",
                "hint": f"Allowed keys: {', '.join(sorted(_SAFE_SEARCH_KEYS))}"}
    current = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8")) or {}
    backup = backup_user_file(CONFIG_PATH)
    current.update(patch)
    CONFIG_PATH.write_text(
        yaml.safe_dump(current, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )
    return {"ok": True, "updated_keys": sorted(patch), "path": str(CONFIG_PATH),
            "backup": str(backup) if backup else ""}


@_guarded
def tool_validate_and_save_cv_template(tex_content: str, language: str = "en",
                                       pages: int = 1, save: bool = False,
                                       compile_check: bool = True) -> dict[str, Any]:
    lang = (language or "en").strip().lower()
    if lang not in ("en", "fr"):
        return {"ok": False, "error": f"unsupported language {language!r}", "hint": "Use 'en' or 'fr'."}
    if pages not in (1, 2):
        return {"ok": False, "error": f"pages must be 1 or 2, got {pages}", "hint": "Use 1 or 2."}
    if not isinstance(tex_content, str) or r"\begin{document}" not in tex_content:
        return {"ok": False, "error": "tex_content does not look like a complete LaTeX document",
                "hint": "Read jobhunter://templates/cv-example and include \\begin{document}...\\end{document}."}

    with tempfile.TemporaryDirectory() as tmp:
        tmp_tex = Path(tmp) / "candidate_cv.tex"
        tmp_tex.write_text(tex_content, encoding="utf-8")
        parsed = snippet_bank.parse(tmp_tex, lang)
        issues: list[str] = []
        if not parsed.experiences:
            issues.append("no \\resumeSubheading entries found in experience section")
        if not parsed.projects:
            issues.append("no \\resumeProjectHeadingFourItemResearch entries found in projects section")
        if not parsed.skills:
            issues.append("no \\textbf{Category:} lines found in skills section")
        if "%SUMMARY-BEGIN" not in tex_content or "%SUMMARY-END" not in tex_content:
            issues.append("missing %SUMMARY-BEGIN / %SUMMARY-END markers")

        compiled_ok = None
        if compile_check and not issues:
            pdf = cv_engine.compile_tex(tex_content, Path(tmp), name="check", expected_pages=pages)
            compiled_ok = pdf is not None
            if not compiled_ok:
                issues.append(f"LaTeX failed to compile cleanly to exactly {pages} page(s)")

    if issues:
        return {
            "ok": False,
            "error": "; ".join(issues),
            "parsed": {"experiences": len(parsed.experiences), "projects": len(parsed.projects),
                       "skills": len(parsed.skills), "has_heading": bool(parsed.heading_line)},
            "compiled": compiled_ok,
            "hint": "Match the exact section headers and macros in jobhunter://templates/cv-example.",
        }

    saved_path = ""
    backup = None
    if save:
        target = cv_engine.base_cv_path(lang, pages)
        backup = backup_user_file(target)
        target.write_text(tex_content, encoding="utf-8")
        saved_path = str(target)

    return {
        "ok": True,
        "saved": bool(save),
        "path": saved_path,
        "backup": str(backup) if backup else "",
        "compiled": compiled_ok,
        "parsed": {"experiences": len(parsed.experiences), "projects": len(parsed.projects),
                   "skills": len(parsed.skills), "has_heading": bool(parsed.heading_line)},
    }


@_guarded
def tool_fetch_source(source: str, query: str = "", location: str = "",
                      max_hits: int = 30) -> dict[str, Any]:
    """Bounded single-source fetch so MCP calls finish within typical 30-60s timeouts."""
    src = (source or "").strip().lower()
    max_h = max(1, min(int(max_hits), 100))
    cfg = load_search_config()
    q = (query or cfg.get("query") or "machine learning engineer").strip()
    from .sources import aijobs, arbeitnow, eures, linkedin, wttj

    if src == "wttj":
        country = location.strip() or (cfg.get("countries") or ["France"])[0]
        jobs = wttj.fetch(query=q, max_hits=max_h, country=country)
    elif src == "eures":
        cc = (location.strip().lower()[:2] if location.strip() else "fr")
        jobs = eures.fetch(query=q, max_hits=max_h, country=cc)
    elif src == "arbeitnow":
        jobs = arbeitnow.fetch(max_pages=min(3, max(1, max_h // 25)))
    elif src == "aijobs":
        jobs = aijobs.fetch(query=q, max_hits=max_h)
    elif src == "linkedin":
        loc = location.strip() or "France"
        jobs = linkedin.fetch(queries=[q], locations=[loc], max_pages=2)
    else:
        return {"ok": False, "error": f"unsupported source {source!r}",
                "hint": "Use one of: wttj, eures, arbeitnow, aijobs, linkedin."}

    stats = pipeline.run_fetch(jobs=jobs)
    return {"ok": True, "source": src, "query": q, "fetched": stats["fetched"],
            "kept": stats["kept"], "new": stats["new"], "filtered_new": stats["filtered_new"]}


@_guarded
def tool_list_jobs(status: str = "", country: str = "", min_score: int = 0,
                   q: str = "", limit: int = 30) -> dict[str, Any]:
    db.init_db()
    cfg = load_search_config()
    if status and status not in db.STATUSES:
        return {"ok": False, "error": f"unknown status {status!r}",
                "hint": f"Valid statuses: {', '.join(db.STATUSES)}"}
    lim = max(1, min(int(limit), 100))
    with db.connect() as conn:
        rows = db.list_jobs(
            conn,
            status=status or None,
            min_score=int(min_score),
            filtered=None if (status or q) else 0,
            dismissed=None if (status or q) else False,
            interested=None if (status or q) else False,
            q=q.strip(),
        )
    out = []
    for r in rows:
        c = match.detect_country(r["location"], cfg)
        if country and c.lower() != country.strip().lower():
            continue
        out.append({
            "id": r["id"], "title": r["title"], "company": r["company"],
            "location": r["location"], "country": c, "status": r["status"],
            "score": r["score"], "llm_score": r["llm_score"], "llm_verdict": r["llm_verdict"],
            "url": r["url"], "apply_url": r["apply_url"] or "",
            "test_due_at": r["test_due_at"] or "", "notes": r["notes"] or "",
        })
        if len(out) >= lim:
            break
    return {"ok": True, "count": len(out), "jobs": out}


@_guarded
def tool_get_job(job_id: int) -> dict[str, Any]:
    db.init_db()
    with db.connect() as conn:
        row = db.get_job(conn, int(job_id))
        if not row:
            return {"ok": False, "error": f"job #{job_id} not found",
                    "hint": "Call list_jobs() or find_applied_jobs() to get valid job IDs."}
        d = dict(row)
    d["description"] = (d.get("description") or "")[:8000]
    return {"ok": True, "job": d}


@_guarded
def tool_find_applied_jobs(company_or_keyword: str, limit: int = 10) -> dict[str, Any]:
    """Match an inbox email (sender/company/role) against active applied/in-progress jobs."""
    db.init_db()
    needle = (company_or_keyword or "").strip().lower()
    if not needle:
        return {"ok": False, "error": "company_or_keyword is required",
                "hint": "Pass the employer name or role keyword from the email."}
    lim = max(1, min(int(limit), 30))
    with db.connect() as conn:
        rows = conn.execute(
            """SELECT j.id, j.company, j.title, j.location, j.url, j.apply_url,
                      a.status, a.test_due_at, a.notes, a.updated_at
               FROM jobs j JOIN applications a ON a.job_id = j.id
               WHERE a.status IN ('applied', 'responded', 'test', 'interview', 'cv_ready', 'shortlisted')
                 AND (LOWER(j.company) LIKE ? OR LOWER(j.title) LIKE ?)
               ORDER BY a.updated_at DESC
               LIMIT ?""",
            (f"%{needle}%", f"%{needle}%", lim),
        ).fetchall()
    return {"ok": True, "matches": [dict(r) for r in rows]}


@_guarded
def tool_update_job_status(job_id: int, status: str, test_due_at: str = "",
                           notes: str = "") -> dict[str, Any]:
    db.init_db()
    if status not in db.STATUSES:
        return {"ok": False, "error": f"unknown status {status!r}",
                "hint": f"Valid statuses: {', '.join(db.STATUSES)}"}
    if test_due_at and not _DATE_RE.match(test_due_at.strip()):
        return {"ok": False, "error": f"invalid test_due_at {test_due_at!r}",
                "hint": "Use YYYY-MM-DD format (e.g. 2026-12-31) or empty string."}
    with db.connect() as conn:
        row = db.get_job(conn, int(job_id))
        if not row:
            return {"ok": False, "error": f"job #{job_id} not found",
                    "hint": "Use find_applied_jobs() or list_jobs() to find the right job_id."}
        db.update_status(conn, int(job_id), status)
        if test_due_at:
            db.set_test_due(conn, int(job_id), test_due_at.strip())
        if notes.strip():
            existing = (row["notes"] or "").strip()
            merged = f"{existing}\n{notes.strip()}".strip() if existing else notes.strip()
            conn.execute("UPDATE applications SET notes = ? WHERE job_id = ?", (merged, int(job_id)))
    return {"ok": True, "job_id": int(job_id), "status": status, "test_due_at": test_due_at.strip()}


@_guarded
def tool_enrich_job(job_id: int) -> dict[str, Any]:
    res = pipeline.enrich_one(int(job_id))
    if res.get("error"):
        return {"ok": False, "error": res["error"], "hint": "Verify job_id exists with list_jobs()."}
    return {"ok": True, **res}


@_guarded
def tool_add_company_ats(name: str, ats: str, token: str) -> dict[str, Any]:
    allowed = {"greenhouse", "lever", "ashby", "smartrecruiters", "recruitee",
               "workable", "teamtailor", "personio", "successfactors"}
    if ats.strip().lower() not in allowed:
        return {"ok": False, "error": f"unsupported ATS {ats!r}",
                "hint": f"Allowed: {', '.join(sorted(allowed))}"}
    if not name.strip() or not token.strip():
        return {"ok": False, "error": "name and token are required"}
    backup = backup_user_file(COMPANIES_PATH)
    added = add_company(name.strip(), ats.strip().lower(), token.strip())
    return {"ok": True, "added": added, "backup": str(backup) if backup else ""}


@_guarded
def tool_compile_cv(job_id: int, tex_content: str, expected_pages: int = 1) -> dict[str, Any]:
    """Compile host-LLM-tailored LaTeX to PDF and record it as a CV artifact for job_id."""
    db.init_db()
    with db.connect() as conn:
        row = db.get_job(conn, int(job_id))
        if not row:
            return {"ok": False, "error": f"job #{job_id} not found"}
        company = row["company"]
    if r"\begin{document}" not in (tex_content or ""):
        return {"ok": False, "error": "tex_content is not a full LaTeX document",
                "hint": "Provide the complete .tex document starting with \\documentclass."}
    out_dir = cv_engine.CV_OUT_DIR / f"{int(job_id)}-{cv_engine._slug(company)}"
    pdf = cv_engine.compile_tex(tex_content, out_dir, name="cv",
                                expected_pages=expected_pages or None)
    tex_path = out_dir / "cv.tex"
    if not pdf:
        return {"ok": False, "error": f"LaTeX compilation failed or did not fit {expected_pages} page(s)",
                "tex_path": str(tex_path),
                "hint": "Shorten bullets or fix LaTeX syntax errors and call compile_cv again."}
    with db.connect() as conn:
        db.add_cv_artifact(conn, int(job_id), str(tex_path), str(pdf), origin="revised")
        db.mark_cv_ready(conn, int(job_id))
    return {"ok": True, "job_id": int(job_id), "tex_path": str(tex_path), "pdf_path": str(pdf)}


@_guarded
def tool_get_cli_guide(topic: str = "all") -> dict[str, Any]:
    """Return copy-paste local CLI commands so a configured user can run Job Hunter without an AI host."""
    sec = (topic or "all").strip().lower()
    py = sys.executable
    cli = f"{py} -m jobhunter.cli"
    sections = {
        "daily": {
            "summary": "Daily job discovery & scoring (run manually or via cron)",
            "commands": [
                {"cmd": f"{cli} run", "desc": "Full daily pass: fetch all enabled boards, LLM-judge top matches, notify"},
                {"cmd": f"{cli} fetch", "desc": "Fetch from all configured sources without LLM judging"},
                {"cmd": f"{cli} judge --limit 30", "desc": "LLM-judge the top unjudged jobs"},
                {"cmd": f"{cli} enrich --limit 20", "desc": "Fetch full descriptions & direct apply URLs for recent jobs"},
            ],
        },
        "web": {
            "summary": "Local browser UIs for reviewing jobs, startups, and funnel stats",
            "commands": [
                {"cmd": f"{cli} web --port 8000", "desc": "Start FastAPI dashboard at http://127.0.0.1:8000"},
                {"cmd": f"{cli} history --port 8501", "desc": "Start Streamlit funnel/timeline app at http://127.0.0.1:8501"},
            ],
        },
        "tailor": {
            "summary": "CV tailoring, cover letters, and LLM backend diagnostics",
            "commands": [
                {"cmd": f"{cli} tailor <job_id>", "desc": "Tailor LaTeX CV + compile PDF for one job"},
                {"cmd": f"{cli} cover <job_id>", "desc": "Draft a grounded cover letter for one job"},
                {"cmd": f"{cli} llm-status", "desc": "Show active LLM provider and model settings"},
            ],
        },
        "startups": {
            "summary": "Small-startup discovery & spontaneous cold outreach",
            "commands": [
                {"cmd": f"{cli} startups-discover", "desc": "Pull newly funded startups & small-startup boards"},
                {"cmd": f"{cli} startups-process --limit 15", "desc": "Enrich websites/ATS and 4-aspect judge startups"},
                {"cmd": f"{cli} startups-list", "desc": "List ranked target startups"},
                {"cmd": f"{cli} outreach <startup_id>", "desc": "Generate cold email + 1-page CV for a startup"},
            ],
        },
        "schedule": {
            "summary": "Automate daily fetching without opening an AI client",
            "commands": [
                {"cmd": f"0 9 * * * cd {REPO_ROOT} && {cli} run >> {REPO_ROOT}/data/cron.log 2>&1",
                 "desc": "Crontab entry: run daily at 09:00 and log output"},
            ],
        },
        "mcp": {
            "summary": "Start the MCP server (for Claude Desktop / Cursor / Antigravity config)",
            "commands": [
                {"cmd": f"{cli} mcp", "desc": "Launch Job Hunter MCP server over stdio"},
            ],
        },
    }
    valid = {"all", *sections}
    if sec not in valid:
        return {"ok": False, "error": f"unknown topic {topic!r}",
                "hint": f"Use one of: {', '.join(sorted(valid))}"}
    selected = sections if sec == "all" else {sec: sections[sec]}
    return {"ok": True, "repo_root": str(REPO_ROOT), "python": py, "guide": selected}


def tool_mcp_health(limit: int = 20) -> dict[str, Any]:
    """Return recent MCP tool call logs and error rate for debugging & monitoring."""
    db.init_db()
    with db.connect() as conn:
        calls = db.recent_mcp_calls(conn, limit=max(1, min(int(limit), 100)))
    failures = [c for c in calls if not c["ok"]]
    return {"ok": True, "total_recent": len(calls), "failures": len(failures), "calls": calls}


# ---------------------------------------------------------------------------
# MCP server wiring (Tools, Resources, Prompts)
# ---------------------------------------------------------------------------

_SERVER_INSTRUCTIONS = (
    "Job Hunter tracks job applications, tailors LaTeX CVs, and fetches job boards locally.\n"
    "Safety: never call update_candidate_profile, update_search_config, or validate_and_save_cv_template(save=True) "
    "unless the user explicitly asks to create or edit that file.\n"
    "1. Onboarding: if the user asks to set up Job Hunter (or get_config('all') shows candidate_configured=False "
    "and has_existing_setup=False), read jobhunter://config/candidate-example and jobhunter://templates/cv-example, "
    "save their profile & search config, validate their converted LaTeX CV with save=False until ok=True before save=True, "
    "then run one small fetch_source.\n"
    "2. Email sync: call find_applied_jobs first, update only clear matches via update_job_status, "
    "and ask before updating ambiguous matches.\n"
    "3. Local usage: once setup is done, call get_cli_guide('all') and share the local CLI commands "
    "(jobhunter run / web dashboard / cron) so routine runs need no AI chat."
)


def create_server():
    mcp = _MCPServer("job-hunter", instructions=_SERVER_INSTRUCTIONS)

    @mcp.tool()
    def get_config(section: str = "all") -> dict[str, Any]:
        """Inspect Job Hunter configs ('all' | 'candidate' | 'search' | 'scoring' | 'companies')."""
        return tool_get_config(section)

    @mcp.tool()
    def update_candidate_profile(profile: dict[str, Any], overwrite: bool = False) -> dict[str, Any]:
        """Save config/candidate.yaml for a user (requires overwrite=True if file exists; backs up first)."""
        return tool_update_candidate_profile(profile, overwrite=overwrite)

    @mcp.tool()
    def update_search_config(patch: dict[str, Any]) -> dict[str, Any]:
        """Merge allowed keys into config/search.yaml (backs up existing file first)."""
        return tool_update_search_config(patch)

    @mcp.tool()
    def validate_and_save_cv_template(tex_content: str, language: str = "en",
                                      pages: int = 1, save: bool = False) -> dict[str, Any]:
        """Validate a converted LaTeX CV against Job Hunter's parser + latexmk, and optionally save it."""
        return tool_validate_and_save_cv_template(tex_content, language=language, pages=pages, save=save)

    @mcp.tool()
    def fetch_source(source: str, query: str = "", location: str = "", max_hits: int = 30) -> dict[str, Any]:
        """Run a fast, bounded fetch from one source (wttj|eures|arbeitnow|aijobs|linkedin) and store matches."""
        return tool_fetch_source(source, query=query, location=location, max_hits=max_hits)

    @mcp.tool()
    def list_jobs(status: str = "", country: str = "", min_score: int = 0,
                  q: str = "", limit: int = 30) -> dict[str, Any]:
        """List tracked jobs with optional status, country, min_score, and search query filters."""
        return tool_list_jobs(status=status, country=country, min_score=min_score, q=q, limit=limit)

    @mcp.tool()
    def get_job(job_id: int) -> dict[str, Any]:
        """Return full stored details and job description for a single job_id."""
        return tool_get_job(job_id)

    @mcp.tool()
    def find_applied_jobs(company_or_keyword: str, limit: int = 10) -> dict[str, Any]:
        """Fuzzy-match active applications by company or title (for syncing inbox replies/rejections)."""
        return tool_find_applied_jobs(company_or_keyword, limit=limit)

    @mcp.tool()
    def update_job_status(job_id: int, status: str, test_due_at: str = "", notes: str = "") -> dict[str, Any]:
        """Update a job's application status, optional test deadline (YYYY-MM-DD), and notes."""
        return tool_update_job_status(job_id, status, test_due_at=test_due_at, notes=notes)

    @mcp.tool()
    def enrich_job(job_id: int) -> dict[str, Any]:
        """Fetch the full job description (and direct apply_url for EURES) and re-score the job."""
        return tool_enrich_job(job_id)

    @mcp.tool()
    def add_company_ats(name: str, ats: str, token: str) -> dict[str, Any]:
        """Add a direct company ATS board to config/companies.yaml."""
        return tool_add_company_ats(name, ats, token)

    @mcp.tool()
    def compile_cv(job_id: int, tex_content: str, expected_pages: int = 1) -> dict[str, Any]:
        """Compile tailored LaTeX CV content to PDF for job_id and record it in SQLite."""
        return tool_compile_cv(job_id, tex_content, expected_pages=expected_pages)

    @mcp.tool()
    def get_cli_guide(topic: str = "all") -> dict[str, Any]:
        """Return copy-paste local CLI commands (daily run, dashboard, tailoring, startups, cron) for running Job Hunter locally."""
        return tool_get_cli_guide(topic=topic)

    @mcp.tool()
    def mcp_health(limit: int = 20) -> dict[str, Any]:
        """Show recent MCP tool invocations and errors from SQLite mcp_calls."""
        return tool_mcp_health(limit=limit)

    @mcp.resource("jobhunter://stats")
    def resource_stats() -> str:
        db.init_db()
        with db.connect() as conn:
            return json.dumps({
                "status_counts": db.status_counts(conn),
                "upcoming_tests": db.upcoming_tests(conn),
                "recent_mcp_errors": sum(1 for c in db.recent_mcp_calls(conn, 20) if not c["ok"]),
            }, indent=2)

    @mcp.resource("jobhunter://templates/cv-example")
    def resource_cv_example() -> str:
        p = REPO_ROOT / "templates" / "cv_base.example.tex"
        return p.read_text(encoding="utf-8") if p.exists() else ""

    @mcp.resource("jobhunter://config/candidate-example")
    def resource_candidate_example() -> str:
        return CANDIDATE_EXAMPLE_PATH.read_text(encoding="utf-8") if CANDIDATE_EXAMPLE_PATH.exists() else ""

    @mcp.prompt()
    def onboard_new_user() -> str:
        """Guide a brand-new user from a plain-text/PDF CV or career goals to a working Job Hunter setup."""
        return (
            "You are onboarding a brand-new user to Job Hunter.\n"
            "1. Call get_config('all') and read jobhunter://config/candidate-example and jobhunter://templates/cv-example.\n"
            "2. Ask the user for their target roles, countries/cities, work authorization, languages, and existing CV (PDF/Word/text or bullet notes).\n"
            "3. Call update_candidate_profile(...) and update_search_config(...) to configure their search.\n"
            "4. Convert their real CV content (never invent facts) into the exact LaTeX macro format in jobhunter://templates/cv-example, "
            "then call validate_and_save_cv_template(..., save=False) to verify parsing and compilation; iterate until ok=True, then save=True.\n"
            "5. Run one small test fetch_source('wttj', query=..., max_hits=10) and summarize the top matches.\n"
            "6. Call get_cli_guide('all') and give the user their exact local commands to run daily fetches, "
            "open the web dashboard, and optionally schedule a daily cron job without needing the AI chat."
        )

    @mcp.prompt()
    def sync_emails_to_applications() -> str:
        """Sync recent job-application emails (via an Email MCP) into Job Hunter's SQLite tracker."""
        return (
            "Check the user's recent inbox emails (using their connected Email/Gmail MCP) for job application replies, "
            "online tests/assessments, interview invites, or rejections.\n"
            "For each relevant email:\n"
            "1. Call find_applied_jobs(company_or_keyword) to locate the matching job_id in Job Hunter.\n"
            "2. If clearly matched, call update_job_status(job_id, status=..., test_due_at=..., notes=...) using "
            "'rejected', 'responded', 'test' (with YYYY-MM-DD deadline if stated), or 'interview'.\n"
            "3. If multiple jobs match or confidence is low, list the candidates and ask the user before updating."
        )

    return mcp


def run_stdio() -> None:
    server = create_server()
    server.run(transport="stdio")
