from __future__ import annotations

from pathlib import Path

from fastapi import FastAPI, File, Form, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from .. import db, export as export_mod, learn, match
from ..config import DATA_DIR, load_search_config
from ..llm import provider, usage
from ..tailor.engine import master_edited_at
from ..sources import ats
from ..pipeline import cover_one, enrich_one, import_revised_cv, judge_one, run_fetch, tailor_one

# Sources whose job link is the company's own application page (not a job board's copy).
DIRECT_APPLY_SOURCES = (*ats.SUPPORTED_ATS, "workday")

TEMPLATES = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))

_ESN_NAMES = tuple(load_search_config().get("esn_companies", []))  # read once, not per job row
TEMPLATES.env.globals["is_esn"] = lambda company: match.is_esn(company or "", _ESN_NAMES)

app = FastAPI(title="Job Hunter")

from .prep_pages import router as prep_router  # noqa: E402  (imports TEMPLATES from this module)
app.include_router(prep_router)
from .startups_pages import router as startups_router  # noqa: E402
app.include_router(startups_router)


@app.on_event("startup")
def _startup() -> None:
    db.init_db()


@app.get("/", response_class=HTMLResponse)
def dashboard(request: Request, status: str | None = None, min_score: int = 0,
              filtered: int = 0, dismissed: int = 0, stale: int = 0,
              interested: int = 0, stuck: int = 0, review: int = 0, direct: int = 0,
              sort: str = "score", country: str = "", q: str = ""):
    cfg = load_search_config()
    days = cfg.get("staleness_days", 14)
    exclude = ("unavailable", "rejected") if not (
        status or dismissed or interested or filtered or stale or stuck or review) else ()
    sort = sort if sort in db.SORT_ORDERS else "score"
    country = country.strip()
    q = q.strip()
    with db.connect() as conn:
        if q:
            # a search should find the job no matter its bucket/score, so every
            # bucket-restricting filter is neutralized while a query is active.
            jobs = db.list_jobs(conn, min_score=0, filtered=None, dismissed=None,
                                interested=None, staleness_days=days, sort=sort, q=q)
        elif dismissed:
            jobs = db.list_jobs(conn, status=status or None, min_score=min_score,
                                filtered=None, dismissed=True, staleness_days=days,
                                exclude_statuses=exclude, sort=sort)
        elif interested:
            jobs = db.list_jobs(conn, status=status or None, min_score=min_score,
                                filtered=None, dismissed=None, interested=True,
                                staleness_days=days, exclude_statuses=exclude, sort=sort)
        else:
            # Explicitly picking a status/stale/stuck pill should show every matching
            # job regardless of filtered/dismissed/interested -- otherwise the count
            # badges (computed without those restrictions) wouldn't match what's shown.
            bypass = bool(status) or bool(stale) or bool(stuck) or bool(review)
            jobs = db.list_jobs(conn, status=status or None, min_score=min_score,
                                filtered=None if bypass else filtered,
                                dismissed=None if bypass else False,
                                interested=None if bypass else False,
                                staleness_days=days, exclude_statuses=exclude, sort=sort)
        if stale:
            jobs = [j for j in jobs if j["is_stale"]]
        if stuck:
            jobs = [j for j in jobs
                    if not j["description_full"] and j["enrich_attempts"] >= db.MAX_ENRICH_ATTEMPTS]
        if review:
            jobs = [j for j in jobs if j["cv_note"]]
        if direct:
            jobs = [j for j in jobs if j["source"] in DIRECT_APPLY_SOURCES]
        # Count countries on the active view before applying the country filter so
        # the user can switch countries while seeing each country's count.
        country_counts: dict[str, int] = {}
        for j in jobs:
            c = match.detect_country(j["location"], cfg)
            country_counts[c] = country_counts.get(c, 0) + 1
        if country:
            jobs = [j for j in jobs if match.detect_country(j["location"], cfg).lower() == country.lower()]
        n_direct = conn.execute(
            f"SELECT COUNT(*) FROM jobs j JOIN applications a ON a.job_id = j.id WHERE j.filtered = 0 "
            f"AND a.status NOT IN ('unavailable', 'rejected') "
            f"AND j.source IN ({','.join('?' for _ in DIRECT_APPLY_SOURCES)})",
            tuple(DIRECT_APPLY_SOURCES)).fetchone()[0]
        counts = db.status_counts(conn)
        n_review = db.review_count(conn)
        n_filtered = db.filtered_count(conn)
        n_dismissed = db.dismissed_count(conn)
        n_stale = db.stale_count(conn, days)
        n_interested = db.interested_count(conn)
        n_stuck = db.stuck_enrichment_count(conn)
        upcoming_tests = db.upcoming_tests(conn)
        dup_map = db.possible_duplicates_map(conn)
        dup_ids = {i for ids in dup_map.values() for i in ids}
        dup_jobs = {}
        if dup_ids:
            marks = ",".join("?" for _ in dup_ids)
            dup_jobs = {r["id"]: dict(r) for r in conn.execute(
                f"SELECT j.id, j.company, j.title, a.status FROM jobs j "
                f"JOIN applications a ON a.job_id = j.id WHERE j.id IN ({marks})",
                tuple(dup_ids),
            ).fetchall()}
        dup_checks = {}
        for jid, others in dup_map.items():
            for other_id in others:
                a, b = sorted((jid, other_id))
                key = f"{a}-{b}"
                if key in dup_checks:
                    continue
                row = db.get_duplicate_check(conn, a, b)
                if row:
                    dup_checks[key] = dict(row)
    return TEMPLATES.TemplateResponse(
        request,
        "dashboard.html",
        {
            "jobs": jobs,
            "counts": counts,
            "statuses": db.STATUSES,
            "active_status": status or "",
            "min_score": min_score,
            "filtered": filtered,
            "dismissed": dismissed,
            "stale": stale,
            "interested": interested,
            "stuck": stuck,
            "review": review,
            "direct": direct,
            "n_direct": n_direct,
            "n_review": n_review,
            "sort": sort,
            "country": country,
            "country_counts": country_counts,
            "countries_order": [c for c in match.DASHBOARD_COUNTRIES
                                if country_counts.get(c, 0) > 0 or c.lower() == country.lower()],
            "q": q,
            "n_filtered": n_filtered,
            "n_dismissed": n_dismissed,
            "n_stale": n_stale,
            "n_interested": n_interested,
            "n_stuck": n_stuck,
            "upcoming_tests": upcoming_tests,
            "dismiss_reasons": db.DISMISS_REASONS,
            "total": sum(counts.values()),
            "llm_available": provider.available(),
            "cv_master_edited": {f"{lang}{pages}": master_edited_at(lang, pages)
                                 for lang in ("en", "fr") for pages in (1, 2)},
            "dup_map": dup_map,
            "dup_jobs": dup_jobs,
            "dup_checks": dup_checks,
        },
    )


@app.get("/kanban", response_class=HTMLResponse)
def kanban(request: Request):
    with db.connect() as conn:
        by_status = {s: db.list_jobs(conn, status=s) for s in db.STATUSES}
    return TEMPLATES.TemplateResponse(
        request,
        "kanban.html",
        {"statuses": db.STATUSES, "by_status": by_status},
    )


@app.post("/status")
def set_status(job_id: int = Form(...), status: str = Form(...)):
    with db.connect() as conn:
        db.update_status(conn, job_id, status)
    return JSONResponse({"ok": True, "job_id": job_id, "status": status})


@app.post("/test-due")
def set_test_due(job_id: int = Form(...), due_at: str = Form("")):
    with db.connect() as conn:
        db.set_test_due(conn, job_id, due_at)
    return JSONResponse({"ok": True, "job_id": job_id, "due_at": due_at})


@app.post("/filter/restore/{job_id}")
def restore_route(job_id: int):
    """Move a job out of the auto-hidden Filtered bucket back into the main list."""
    with db.connect() as conn:
        db.set_filtered(conn, job_id, False, "")
    return JSONResponse({"ok": True, "job_id": job_id})


@app.post("/feedback/{job_id}")
def feedback_route(job_id: int, label: str = Form(""), reasons: str = Form("")):
    """Explicit judgment: 'interested' (also rescues from Filtered), 'dismissed'
    (with reason chips), or '' to clear. label defaults to "" (not required) because
    Starlette's urlencoded form parser drops blank-valued fields entirely, so the
    clear-feedback request (label='') would otherwise arrive with the key missing."""
    try:
        with db.connect() as conn:
            db.set_feedback(conn, job_id, label, reasons)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    return JSONResponse({"ok": True, "job_id": job_id, "label": label})


@app.post("/run/fetch")
def run_fetch_route():
    run_fetch()
    return RedirectResponse(url="/", status_code=303)


@app.post("/tailor/{job_id}")
def tailor_route(job_id: int, lang: str | None = None, pages: int | None = None):
    # lang ("en" or "fr") re-tailors in that language instead of the posting's own;
    # pages (1 or 2) picks the one-page or the two-page version (default: DEFAULT_PAGES)
    return JSONResponse(tailor_one(job_id, language=lang if lang in ("en", "fr") else None,
                                   pages=pages if pages in (1, 2) else None))


@app.post("/judge/{job_id}")
def judge_route(job_id: int):
    if not provider.available():
        return JSONResponse({"error": "no LLM backend"}, status_code=503)
    return JSONResponse(judge_one(job_id))


@app.post("/cover/{job_id}")
def cover_route(job_id: int):
    if not provider.available():
        return JSONResponse({"error": "no LLM backend"}, status_code=503)
    return JSONResponse(cover_one(job_id))


@app.post("/enrich/{job_id}")
def enrich_route(job_id: int):
    return JSONResponse(enrich_one(job_id))


@app.post("/cv/upload/{job_id}")
async def cv_upload_route(job_id: int, pdf: UploadFile = File(...)):
    """Store a human-revised CV (PDF) as the job's active CV."""
    data = await pdf.read()
    if not data:
        return JSONResponse({"error": "empty file"}, status_code=400)
    result = import_revised_cv(job_id, data)
    status = 404 if result.get("error") else 200
    return JSONResponse(result, status_code=status)


def _serve_local(path: str | None, media_type: str):
    """Serve a stored file over HTTP (browsers refuse file:// links from a web page).
    The path comes from the DB, and only files under data/ are served."""
    if not path:
        return PlainTextResponse("not found", status_code=404)
    p = Path(path).resolve()
    if not p.is_file() or DATA_DIR.resolve() not in p.parents:
        return PlainTextResponse("not found", status_code=404)
    return FileResponse(p, media_type=media_type, content_disposition_type="inline")


@app.get("/cv/{job_id}.pdf")
def cv_file(job_id: int):
    with db.connect() as conn:
        latest = next((a for a in db.list_cv_artifacts(conn, job_id) if a["pdf_path"]), None)
    return _serve_local(latest["pdf_path"] if latest else None, "application/pdf")


@app.get("/letter/{job_id}")
def letter_file(job_id: int):
    with db.connect() as conn:
        row = conn.execute("SELECT cover_letter_path FROM applications WHERE job_id = ?", (job_id,)).fetchone()
    return _serve_local(row["cover_letter_path"] if row else None, "text/plain; charset=utf-8")


@app.get("/companies", response_class=HTMLResponse)
def companies_page(request: Request):
    with db.connect() as conn:
        companies = db.list_target_companies(conn)
        unchecked = sum(1 for c in companies if not c["last_checked_at"])
        company_jobs = {c["name"]: db.jobs_for_target_company(conn, c["name"])
                        for c in companies if c["jobs_found"]}
    return TEMPLATES.TemplateResponse(
        request, "companies.html",
        {"companies": companies, "unchecked": unchecked, "company_jobs": company_jobs,
         "statuses": db.STATUSES},
    )


@app.get("/market", response_class=HTMLResponse)
def market_page(request: Request):
    """Daily France Travail IT/CS market-demand trend -- independent of the
    job-search pipeline (jobhunter/market_trend.py)."""
    with db.connect() as conn:
        rows = export_mod.view_rows(conn, "v_market_trend")
    by_scope: dict[str, dict[str, dict[str, object]]] = {"france": {}, "idf": {}}
    for r in rows:
        series = by_scope.setdefault(r["scope"], {}).setdefault(
            r["category"], {"days": [], "counts": []})
        series["days"].append(r["day"])
        series["counts"].append(r["total_count"])
    return TEMPLATES.TemplateResponse(
        request, "market.html", {"by_scope": by_scope},
    )


def _usage_provider(name: str | None) -> str:
    n = (name or "").strip().lower()
    return n if n in provider.PROVIDERS else provider.active_provider()


@app.get("/usage", response_class=HTMLResponse)
def usage_page(request: Request, llm: str | None = None):
    """Token use and notional cost of logged LLM calls, per provider (Claude or Gemini)."""
    view_provider = _usage_provider(llm)
    with db.connect() as conn:
        summary = usage.summarize(db.llm_calls_since(conn), usage.load_prices(),
                                  provider_name=view_provider)
        quota = db.latest_quota_snapshot(conn, view_provider)
    return TEMPLATES.TemplateResponse(
        request, "usage.html",
        {"s": summary, "quota": dict(quota) if quota else {},
         "backend": provider.backend(view_provider),
         "view_provider": view_provider, "llm_status": provider.status()},
    )


@app.get("/usage/quota")
def usage_quota(llm: str | None = None):
    """Live session / weekly usage from the provider's CLI, stored as a snapshot."""
    view_provider = _usage_provider(llm)
    quota = usage.fetch_quota(provider_name=view_provider)
    if quota:
        with db.connect() as conn:
            db.record_quota_snapshot(conn, quota, provider=view_provider)
    return JSONResponse(quota)


@app.post("/usage/baseline")
def usage_baseline(llm: str | None = None):
    """One tiny logged call: what every call pays before our own prompt is counted."""
    view_provider = _usage_provider(llm)
    try:
        return JSONResponse({"ok": True, **usage.measure_baseline(provider_name=view_provider)})
    except Exception as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)


@app.post("/llm/provider")
def llm_provider_route(name: str | None = Form(None), fallback: str | None = Form(None),
                       gemini_3p_fallback: str | None = Form(None)):
    """Switch the persisted active LLM provider (claude | gemini) and/or fallback flags."""
    try:
        if name is not None and name.strip():
            provider.set_active_provider(name)
        for raw, setter, label in ((fallback, provider.set_auto_fallback, "fallback"),
                                   (gemini_3p_fallback, provider.set_gemini_3p_fallback, "gemini_3p_fallback")):
            if raw is not None and raw.strip():
                parsed = provider._parse_bool(raw)
                if parsed is None:
                    return JSONResponse({"error": f"invalid {label} value: {raw}"}, status_code=400)
                setter(parsed)
    except ValueError as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    return JSONResponse({"ok": True, **provider.status()})


@app.get("/rules", response_class=HTMLResponse)
def rules_page(request: Request):
    with db.connect() as conn:
        active = db.list_rules(conn, active=1)
        profile = db.current_profile(conn)
        metrics = db.false_negative_stats(conn)
    return TEMPLATES.TemplateResponse(
        request, "rules.html",
        {"active": active, "profile": profile, "metrics": metrics,
         "llm_available": provider.available()},
    )


@app.post("/rules/{rule_id}/approve")
def rules_approve_route(rule_id: int):
    with db.connect() as conn:
        db.set_rule_active(conn, rule_id, 1)
    return JSONResponse({"ok": True, "rule_id": rule_id})


@app.post("/rules/{rule_id}/reject")
def rules_reject_route(rule_id: int):
    with db.connect() as conn:
        db.delete_rule(conn, rule_id)
    return JSONResponse({"ok": True, "rule_id": rule_id})


@app.get("/export/{view}.csv")
def export_csv_route(view: str):
    """CSV for a single analytics view (for a Grafana Infinity/CSV datasource)."""
    try:
        with db.connect() as conn:
            rows = export_mod.view_rows(conn, view)
    except ValueError as exc:
        return PlainTextResponse(str(exc), status_code=404)
    return PlainTextResponse(export_mod.to_csv(rows), media_type="text/csv")


@app.post("/profile/update")
def profile_update_route():
    if not provider.available():
        return RedirectResponse(url="/rules", status_code=303)
    with db.connect() as conn:
        learn.condense_profile(conn)
    return RedirectResponse(url="/rules", status_code=303)
