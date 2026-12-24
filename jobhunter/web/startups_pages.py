"""Dedicated /startups tab for small-startup discovery and spontaneous outreach."""
from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Form, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse, RedirectResponse

from .. import db, match
from ..apply.outreach import generate_outreach
from ..config import add_company
from ..startups import enrich as enr, judge as jdg, pipeline as sp
from .app import TEMPLATES

router = APIRouter(prefix="/startups")


@router.get("", response_class=HTMLResponse)
def startups_index(request: Request, country: str = "", status: str = "",
                   filtered: int = 0, q: str = ""):
    db.init_db()
    country = country.strip()
    status = status.strip()
    q = q.strip()
    with db.connect() as conn:
        all_rows = [dict(r) for r in db.list_startups(conn, filtered=1 if filtered else 0, limit=500)]
        n_filtered = conn.execute("SELECT COUNT(*) FROM target_startups WHERE COALESCE(filtered, 0) = 1").fetchone()[0]
        n_total = conn.execute("SELECT COUNT(*) FROM target_startups WHERE COALESCE(filtered, 0) = 0").fetchone()[0]
        status_counts: dict[str, int] = {}
        country_counts: dict[str, int] = {}
        for r in all_rows:
            st = r["outreach_status"] or "new"
            status_counts[st] = status_counts.get(st, 0) + 1
            c = r["country"] or "Other"
            country_counts[c] = country_counts.get(c, 0) + 1
        rows = all_rows
        if status:
            rows = [r for r in rows if (r["outreach_status"] or "new") == status]
        if country:
            rows = [r for r in rows if (r["country"] or "Other").lower() == country.lower()]
        if q:
            ql = q.lower()
            rows = [r for r in rows if ql in f"{r['name']} {r['summary']} {r['city']} {r['country']}".lower()]

    return TEMPLATES.TemplateResponse(
        request,
        "startups.html",
        {
            "startups": rows,
            "statuses": db.STARTUP_STATUSES,
            "status_counts": status_counts,
            "active_status": status,
            "country": country,
            "country_counts": country_counts,
            "countries_order": [c for c in match.DASHBOARD_COUNTRIES
                                if country_counts.get(c, 0) > 0 or c.lower() == country.lower()],
            "filtered": filtered,
            "n_filtered": n_filtered,
            "n_total": n_total,
            "q": q,
        },
    )


@router.post("/add")
def startups_add(name: str = Form(...), website: str = Form(""),
                 country: str = Form("France"), stage: str = Form(""),
                 summary: str = Form("")):
    sp.add_startup(name.strip(), website.strip(), country=country.strip() or "France",
                   stage=stage.strip(), summary=summary.strip())
    return RedirectResponse("/startups", status_code=303)


@router.post("/{startup_id}/status")
def startups_set_status(startup_id: int, status: str = Form(...)):
    with db.connect() as conn:
        db.update_startup_status(conn, startup_id, status)
    return JSONResponse({"ok": True, "startup_id": startup_id, "status": status})


@router.post("/{startup_id}/process")
def startups_process_one(startup_id: int):
    with db.connect() as conn:
        row = db.get_startup(conn, startup_id)
        if not row:
            return JSONResponse({"error": "not found"}, status_code=404)
        st = dict(row)
    if not st.get("enriched"):
        info = enr.enrich_startup(st["name"], st.get("website", ""), st.get("source_url", ""))
        with db.connect() as conn:
            db.update_startup_enrichment(conn, startup_id, **info)
            st = dict(db.get_startup(conn, startup_id))
    verdict = jdg.judge_startup(st)
    with db.connect() as conn:
        db.update_startup_judge(conn, startup_id, **verdict)
    return JSONResponse({"ok": True, **verdict})


@router.post("/{startup_id}/outreach")
def startups_outreach(startup_id: int, lang: str | None = None):
    res = generate_outreach(startup_id, language=lang, with_cv=True)
    if res.get("error"):
        return JSONResponse(res, status_code=404)
    return JSONResponse({"ok": True, **res})


@router.post("/{startup_id}/promote")
def startups_promote(startup_id: int):
    with db.connect() as conn:
        row = db.get_startup(conn, startup_id)
        if not row or not row["detected_ats"] or ":" not in row["detected_ats"]:
            return JSONResponse({"error": "no detected ATS to promote"}, status_code=400)
        ats_type, token = row["detected_ats"].split(":", 1)
        added = add_company(row["name"], ats_type, token)
        conn.execute("UPDATE target_startups SET in_ats = 1 WHERE id = ?", (startup_id,))
    return JSONResponse({"ok": True, "added": added, "ats": ats_type, "token": token})


@router.get("/{startup_id}/email", response_class=PlainTextResponse)
def startups_email_file(startup_id: int):
    with db.connect() as conn:
        row = db.get_startup(conn, startup_id)
    if not row or not row["outreach_path"]:
        return PlainTextResponse("No outreach email drafted yet.", status_code=404)
    p = Path(row["outreach_path"])
    return PlainTextResponse(p.read_text(encoding="utf-8") if p.exists() else "File missing.", status_code=200 if p.exists() else 404)


@router.get("/{startup_id}/cv.pdf")
def startups_cv_file(startup_id: int):
    with db.connect() as conn:
        row = db.get_startup(conn, startup_id)
    if not row or not row["cv_pdf_path"]:
        return JSONResponse({"error": "no CV yet"}, status_code=404)
    p = Path(row["cv_pdf_path"])
    if not p.exists():
        return JSONResponse({"error": "CV file missing"}, status_code=404)
    return FileResponse(p, media_type="application/pdf")
