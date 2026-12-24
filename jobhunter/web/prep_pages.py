"""Interview-preparation pages: projects, datasets and the question review view."""
from __future__ import annotations

import time

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse

from .. import db
from ..prep import store

router = APIRouter(prefix="/prep")

LANGS = ("fr", "en")


def _lang(lang: str) -> str:
    return lang if lang in LANGS else "fr"   # French is the default display language


@router.get("", response_class=HTMLResponse)
def prep_home(request: Request, empty: int = 0):
    from .app import TEMPLATES
    with db.connect() as conn:
        projects = store.list_projects(conn)
        datasets = store.list_datasets(conn)
        for d in datasets:
            d["progress"] = store.dataset_progress(conn, d["id"])
            d["topics"] = store.topics(conn, d["id"])
            d["answered_topics"] = store.answered_topics(conn, dataset_id=d["id"])
        sessions = store.session_list(conn)
    return TEMPLATES.TemplateResponse(
        request, "prep_home.html", {"projects": projects, "datasets": datasets, "empty": empty,
                                    "sessions": sessions})


@router.get("/dataset/{dataset_id}", response_class=HTMLResponse)
def prep_dataset(request: Request, dataset_id: int, lang: str = "fr",
                 status: str = "", topic: str = ""):
    from .app import TEMPLATES
    with db.connect() as conn:
        dataset = store.get_dataset(conn, dataset_id)
        if dataset is None:
            return HTMLResponse("dataset not found", status_code=404)
        questions = store.list_questions(conn, dataset_id, status=status, topic=topic)
        topic_list = store.topics(conn, dataset_id)
    return TEMPLATES.TemplateResponse(request, "prep_review.html", {
        "dataset": dataset, "questions": questions, "lang": _lang(lang), "status": status,
        "topic": topic, "topics": topic_list, "statuses": store.REVIEW_STATUSES,
    })


@router.get("/list/{dataset_id}", response_class=HTMLResponse)
def prep_list(request: Request, dataset_id: int):
    from .app import TEMPLATES
    with db.connect() as conn:
        dataset = store.get_dataset(conn, dataset_id)
        if dataset is None:
            return HTMLResponse("dataset not found", status_code=404)
        rows = store.overview(conn, dataset_id)
    return TEMPLATES.TemplateResponse(request, "prep_list.html", {"dataset": dataset, "rows": rows})


@router.post("/session/start")
def prep_session_start(dataset_id: int = Form(...), mode: str = Form("new"), lang: str = Form("fr"),
                       topic: str = Form("")):
    unanswered_only = mode == "exam-rest"   # the "continue the topic" button
    if unanswered_only:
        mode = "exam"
    with db.connect() as conn:
        session_id = store.start_session(conn, dataset_id, mode, _lang(lang), topic, unanswered_only)
    if session_id is None:
        return RedirectResponse("/prep?empty=1", status_code=303)
    return RedirectResponse(f"/prep/session/{session_id}", status_code=303)


@router.get("/session/{session_id}", response_class=HTMLResponse)
def prep_session(request: Request, session_id: int, lang: str = "", err: int = 0):
    from .app import TEMPLATES
    with db.connect() as conn:
        session = store.get_session(conn, session_id)
        if session is None:
            return HTMLResponse("session not found", status_code=404)
        lang = _lang(lang or session["lang"])
        if session["next_id"] is None:
            return TEMPLATES.TemplateResponse(request, "prep_summary.html", {
                "session": session, "summary": store.session_summary(conn, session_id)})
        q = store.get_question(conn, session["next_id"])
    order = store.choice_order(len(q["choices"]), session_id * 100003 + q["id"])
    return TEMPLATES.TemplateResponse(request, "prep_question.html", {
        "session": session, "q": q, "lang": lang, "order": order, "err": err,
        "t0": time.time(), "confidences": store.CONFIDENCES,
    })


@router.post("/code/run")
def prep_code_run(question_id: int = Form(...), code: str = Form("")):
    """The "run" button: what your code produces, without recording or grading it."""
    from ..prep import code_runner
    with db.connect() as conn:
        q = store.get_question(conn, question_id)
    if q is None or q["kind"] != "code":
        return JSONResponse({"text": "question introuvable"}, status_code=404)
    return JSONResponse({"text": code_runner.preview(q["code_spec"], code)})


@router.get("/session/{session_id}/correction", response_class=HTMLResponse)
def prep_correction(request: Request, session_id: int, lang: str = "", topic: str = ""):
    """All the answered questions of a session with their corrections, on one page."""
    from .app import TEMPLATES
    with db.connect() as conn:
        session = store.get_session(conn, session_id)
        if session is None:
            return HTMLResponse("session not found", status_code=404)
        cards = store.session_corrections(conn, session_id, topic)
        topics = store.answered_topics(conn, session_id=session_id)
    return TEMPLATES.TemplateResponse(request, "prep_correction.html", {
        "session": session, "cards": cards, "lang": _lang(lang or session["lang"]),
        "statuses": store.REVIEW_STATUSES, "topic": topic, "topics": topics,
        "title": f"Corrections · session {session_id}",
        "progress": f"{len(cards)} / {len(session['queue'])} répondues"})


@router.get("/dataset/{dataset_id}/corrections", response_class=HTMLResponse)
def prep_dataset_corrections(request: Request, dataset_id: int, lang: str = "fr", topic: str = ""):
    """The corrections of a dataset across every session, optionally for one topic."""
    from .app import TEMPLATES
    with db.connect() as conn:
        dataset = store.get_dataset(conn, dataset_id)
        if dataset is None:
            return HTMLResponse("dataset not found", status_code=404)
        cards = store.dataset_corrections(conn, dataset_id, topic)
        topics = store.answered_topics(conn, dataset_id=dataset_id)
    return TEMPLATES.TemplateResponse(request, "prep_correction.html", {
        "session": None, "cards": cards, "lang": _lang(lang), "statuses": store.REVIEW_STATUSES,
        "topic": topic, "topics": topics,
        "title": f"Corrections · {dataset['title'] or dataset['name']}" + (f" · {topic}" if topic else ""),
        "progress": f"{len(cards)} questions (dernière réponse de chacune)"})


@router.post("/session/{session_id}/answer")
def prep_answer(session_id: int, question_id: int = Form(...), lang: str = Form("fr"),
                choices: list[int] = Form([]), none: str = Form(""), text: str = Form(""),
                confidence: str = Form(""), t0: float = Form(0.0), comment: str = Form("")):
    with db.connect() as conn:
        q = store.get_question(conn, question_id)
        if q is None:
            return HTMLResponse("question not found", status_code=404)
        unanswered = q["kind"] == "mcq" and not choices and not none
        contradictory = bool(none) and bool(choices)
        if confidence not in store.CONFIDENCES or unanswered or contradictory:
            return RedirectResponse(f"/prep/session/{session_id}?lang={_lang(lang)}&err=1",
                                    status_code=303)
        attempt_id = store.record_attempt(
            conn, session_id, question_id, lang=_lang(lang), given=choices, none_chosen=bool(none),
            answer_text=text, confidence=confidence, seconds=time.time() - t0 if t0 else 0.0,
            comment=comment)
        mode = store.get_session(conn, session_id)["mode"]
    if mode == "exam":   # no correction during an exam: straight to the next question
        return RedirectResponse(f"/prep/session/{session_id}?lang={_lang(lang)}", status_code=303)
    return RedirectResponse(f"/prep/attempt/{attempt_id}?lang={_lang(lang)}", status_code=303)


@router.get("/attempt/{attempt_id}", response_class=HTMLResponse)
def prep_attempt(request: Request, attempt_id: int, lang: str = "fr"):
    from .app import TEMPLATES
    with db.connect() as conn:
        attempt = store.get_attempt(conn, attempt_id)
        if attempt is None:
            return HTMLResponse("attempt not found", status_code=404)
        q = store.get_question(conn, attempt["question_id"])
        session = store.get_session(conn, attempt["session_id"])
        notes = conn.execute("SELECT status, note, created_at FROM prep_question_notes "
                             "WHERE question_id = ? ORDER BY id", (q["id"],)).fetchall()
        study = store.study_notes(conn, q["id"])
    order = store.choice_order(len(q["choices"]), attempt["session_id"] * 100003 + q["id"])
    return TEMPLATES.TemplateResponse(request, "prep_feedback.html", {
        "attempt": attempt, "q": q, "session": session, "lang": _lang(lang), "order": order,
        "notes": notes, "statuses": store.REVIEW_STATUSES, "grades": store.GRADES, "study": study,
    })


@router.post("/attempt/{attempt_id}/judge")
def prep_judge(attempt_id: int, status: str = Form(...), note: str = Form(""),
               grade: str = Form(""), lang: str = Form("fr"), back: str = Form("")):
    with db.connect() as conn:
        attempt = store.get_attempt(conn, attempt_id)
        if attempt is None:
            return HTMLResponse("attempt not found", status_code=404)
        if grade:
            store.grade_attempt(conn, attempt_id, grade)
        store.review(conn, attempt["question_id"], status, note)
    if back.startswith("/prep/") and "//" not in back and "\\" not in back:
        # judged from a correction page: return to that same page (same filter), at this question
        return RedirectResponse(f"{back}#a{attempt_id}", status_code=303)
    return RedirectResponse(f"/prep/session/{attempt['session_id']}?lang={_lang(lang)}",
                            status_code=303)


@router.post("/question/{question_id}/review")
def prep_review(question_id: int, dataset_id: int = Form(...), status: str = Form(...),
                note: str = Form(""), lang: str = Form("fr")):
    with db.connect() as conn:
        store.review(conn, question_id, status, note)
    return RedirectResponse(
        f"/prep/dataset/{dataset_id}?lang={_lang(lang)}#q{question_id}", status_code=303)
