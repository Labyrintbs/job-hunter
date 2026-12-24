"""Queries for the review pages: datasets, questions, review status and comments."""
from __future__ import annotations

import json
import sqlite3

import random

# needs_practice: you want to see this question again in "revise" mode.
REVIEW_STATUSES = ("unreviewed", "ok", "wrong_answer", "unclear", "too_easy", "too_hard",
                   "needs_practice")
CONFIDENCES = ("sure", "unsure", "guess")
GRADES = ("right", "partial", "wrong")
MODES = ("exam", "new", "revise")   # exam: no correction shown until the end


def list_projects(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM prep_projects ORDER BY updated_at DESC, id DESC").fetchall()


def list_datasets(conn: sqlite3.Connection) -> list[dict]:
    """Every dataset with its project name and a count of questions per review status."""
    out = []
    for d in conn.execute(
            "SELECT d.*, p.name AS project_name FROM prep_datasets d "
            "LEFT JOIN prep_projects p ON p.id = d.project_id ORDER BY d.id"):
        counts = {s: 0 for s in REVIEW_STATUSES}
        for r in conn.execute("SELECT review_status, COUNT(*) AS n FROM prep_questions "
                              "WHERE dataset_id = ? GROUP BY review_status", (d["id"],)):
            counts[r["review_status"]] = r["n"]
        out.append({**dict(d), "counts": counts, "total": sum(counts.values())})
    return out


def get_dataset(conn: sqlite3.Connection, dataset_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM prep_datasets WHERE id = ?", (dataset_id,)).fetchone()


def list_questions(conn: sqlite3.Connection, dataset_id: int, status: str = "",
                   topic: str = "") -> list[dict]:
    """Questions of a dataset with their choices decoded and their comments attached."""
    sql, args = "SELECT * FROM prep_questions WHERE dataset_id = ?", [dataset_id]
    if status:
        sql += " AND review_status = ?"
        args.append(status)
    if topic:
        sql += " AND topic = ?"
        args.append(topic)
    questions = []
    for r in conn.execute(sql + " ORDER BY id", args):
        q = dict(r)
        q["choices"] = json.loads(q["choices"] or "[]")
        q["answers"] = json.loads(q["answers"] or "[]")
        q["code_spec"] = json.loads(q["code_spec"]) if q["code_spec"] else {}
        q["notes"] = conn.execute(
            "SELECT status, note, created_at FROM prep_question_notes "
            "WHERE question_id = ? ORDER BY id", (q["id"],)).fetchall()
        questions.append(q)
    return questions


def topics(conn: sqlite3.Connection, dataset_id: int) -> list[str]:
    return [r["topic"] for r in conn.execute(
        "SELECT DISTINCT topic FROM prep_questions WHERE dataset_id = ? ORDER BY topic",
        (dataset_id,))]


def review(conn: sqlite3.Connection, question_id: int, status: str, note: str = "") -> None:
    """Set a question's review status and, if given, add a comment to its history."""
    if status not in REVIEW_STATUSES:
        raise ValueError(f"unknown review status: {status}")
    conn.execute("UPDATE prep_questions SET review_status = ? WHERE id = ?", (status, question_id))
    note = note.strip()
    if note:
        conn.execute("INSERT INTO prep_question_notes (question_id, status, note) VALUES (?, ?, ?)",
                     (question_id, status, note))


def overview(conn: sqlite3.Connection, dataset_id: int) -> list[dict]:
    """One row per question for the checking list: where it comes from, the correct
    answer in French, your comments and its status."""
    rows = []
    for q in list_questions(conn, dataset_id):
        if q["kind"] == "mcq":
            letters = "ABCDEFGH"
            right = [f"{letters[i]}. {q['choices'][i]['fr']}" for i in q["answers"]]
            answer = " | ".join(right) if right else "Aucune de ces réponses n'est correcte"
        elif q["kind"] == "code":
            answer = q["code_spec"]["solution"]
        else:
            answer = q["model_answer_fr"]
        has_study = conn.execute("SELECT 1 FROM prep_study_notes WHERE question_id = ?",
                                 (q["id"],)).fetchone() is not None
        rows.append({"id": q["id"], "key": q["key"], "topic": q["topic"], "kind": q["kind"],
                     "origin": q["origin"], "source_url": q["source_url"], "answer": answer,
                     "notes": [n["note"] for n in q["notes"]], "status": q["review_status"],
                     "has_study": has_study})
    return rows


def study_notes(conn: sqlite3.Connection, question_id: int) -> dict | None:
    """The notes you decided to keep for a question, or None."""
    row = conn.execute("SELECT * FROM prep_study_notes WHERE question_id = ?", (question_id,)).fetchone()
    if row is None:
        return None
    terms = conn.execute("SELECT fr, en, definition FROM prep_terms WHERE question_id = ? ORDER BY id",
                         (question_id,)).fetchall()
    return {**dict(row), "terms": [dict(t) for t in terms]}


# ---------------------------------------------------------------- practice

def get_question(conn: sqlite3.Connection, question_id: int) -> dict | None:
    row = conn.execute("SELECT * FROM prep_questions WHERE id = ?", (question_id,)).fetchone()
    if row is None:
        return None
    q = dict(row)
    q["choices"] = json.loads(q["choices"] or "[]")
    q["answers"] = json.loads(q["answers"] or "[]")
    q["code_spec"] = json.loads(q["code_spec"]) if q["code_spec"] else {}
    return q


def is_correct(answers: list[int], given: list[int], none_chosen: bool) -> bool:
    """Right only when the chosen set equals the correct set exactly. Ticking
    "none of these" is right only for a question where no choice is correct."""
    if none_chosen:
        return not answers and not given
    return bool(given) and sorted(given) == sorted(answers)


def choice_order(n: int, seed: int) -> list[int]:
    """The display order of n choices: shuffled, but the same each time the same
    session shows the same question, so the answer page matches the question page."""
    order = list(range(n))
    random.Random(seed).shuffle(order)
    return order


def revision_ids(conn: sqlite3.Connection, dataset_id: int) -> list[int]:
    """Questions to see again: last graded attempt wrong, or right but a guess, or
    marked needs_practice. Oldest attempt first."""
    rows = conn.execute(
        "SELECT q.id FROM prep_questions q "
        "LEFT JOIN prep_attempts a ON a.id = (SELECT MAX(id) FROM prep_attempts "
        "                                     WHERE question_id = q.id AND correct IS NOT NULL) "
        "WHERE q.dataset_id = ? AND (q.review_status = 'needs_practice' OR a.correct = 0 "
        "      OR (a.correct = 1 AND a.confidence = 'guess')) "
        "ORDER BY COALESCE(a.answered_at, '')", (dataset_id,)).fetchall()
    return [r["id"] for r in rows]


def new_ids(conn: sqlite3.Connection, dataset_id: int) -> list[int]:
    """Questions never answered, those whose answer you have not seen first (shuffled)."""
    rows = conn.execute(
        "SELECT id, review_status FROM prep_questions WHERE dataset_id = ? AND id NOT IN "
        "(SELECT question_id FROM prep_attempts) ORDER BY id", (dataset_id,)).fetchall()
    unseen = [r["id"] for r in rows if r["review_status"] == "unreviewed"]
    seen = [r["id"] for r in rows if r["review_status"] != "unreviewed"]
    random.shuffle(unseen)
    random.shuffle(seen)
    return unseen + seen


def exam_ids(conn: sqlite3.Connection, dataset_id: int, unanswered_only: bool = False) -> list[int]:
    """Every question of the dataset, shuffled: an exam also asks the ones you have seen.
    With unanswered_only, the questions already answered in an earlier exam are left out
    (to carry on a topic where you stopped)."""
    sql = "SELECT id FROM prep_questions WHERE dataset_id = ?"
    if unanswered_only:
        sql += (" AND id NOT IN (SELECT a.question_id FROM prep_attempts a "
                "JOIN prep_sessions s ON s.id = a.session_id WHERE s.mode = 'exam')")
    ids = [r["id"] for r in conn.execute(sql, (dataset_id,))]
    random.shuffle(ids)
    return ids


def open_sessions(conn: sqlite3.Connection) -> list[dict]:
    """Sessions you started and answered in, but did not finish: the ones to resume."""
    out = []
    for r in conn.execute("SELECT id FROM prep_sessions ORDER BY id DESC"):
        s = get_session(conn, r["id"])
        if 0 < s["done"] < len(s["queue"]):
            out.append({"id": s["id"], "mode": s["mode"], "topic": s["topic"],
                        "done": s["done"], "total": len(s["queue"])})
    return out


def start_session(conn: sqlite3.Connection, dataset_id: int, mode: str,
                  lang: str = "fr", topic: str = "", unanswered_only: bool = False) -> int | None:
    """Create a session with its question queue; None when there is nothing to practise.
    A topic restricts the queue to that topic."""
    if mode not in MODES:
        raise ValueError(f"unknown mode: {mode}")
    ids = (exam_ids(conn, dataset_id, unanswered_only) if mode == "exam"
           else {"new": new_ids, "revise": revision_ids}[mode](conn, dataset_id))
    if topic:
        in_topic = {r["id"] for r in conn.execute(
            "SELECT id FROM prep_questions WHERE dataset_id = ? AND topic = ?", (dataset_id, topic))}
        ids = [i for i in ids if i in in_topic]
    if not ids:
        return None
    cur = conn.execute("INSERT INTO prep_sessions (dataset_id, mode, topic, lang, queue) VALUES (?, ?, ?, ?, ?)",
                       (dataset_id, mode, topic, lang, json.dumps(ids)))
    return cur.lastrowid


def get_session(conn: sqlite3.Connection, session_id: int) -> dict | None:
    row = conn.execute("SELECT * FROM prep_sessions WHERE id = ?", (session_id,)).fetchone()
    if row is None:
        return None
    s = dict(row)
    s["queue"] = json.loads(s["queue"])
    answered = [r["question_id"] for r in conn.execute(
        "SELECT question_id FROM prep_attempts WHERE session_id = ? ORDER BY id", (session_id,))]
    s["done"] = len(answered)
    s["next_id"] = next((q for q in s["queue"] if q not in answered), None)
    return s


def record_attempt(conn: sqlite3.Connection, session_id: int, question_id: int, *, lang: str,
                   given: list[int], none_chosen: bool, answer_text: str, confidence: str,
                   seconds: float, comment: str = "") -> int:
    """Store one answer. A multiple-choice answer is marked right or wrong at once; a
    short answer waits for your own grade (grade_attempt)."""
    if confidence not in CONFIDENCES:
        raise ValueError(f"unknown confidence: {confidence}")
    q = get_question(conn, question_id)
    seen = conn.execute("SELECT EXISTS(SELECT 1 FROM prep_attempts WHERE question_id = ?)",
                        (question_id,)).fetchone()[0] or q["review_status"] != "unreviewed"
    correct, output = None, ""
    if q["kind"] == "mcq":
        correct = int(is_correct(q["answers"], given, none_chosen))
    elif q["kind"] == "code":   # graded by running it
        from . import code_runner
        verdict = code_runner.grade(q["code_spec"], answer_text)
        correct, output = int(verdict.passed), verdict.message
    cur = conn.execute(
        "INSERT INTO prep_attempts (session_id, question_id, lang_shown, given, none_chosen, "
        "answer_text, correct, confidence, seconds, seen_before, comment, output) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (session_id, question_id, lang, json.dumps(sorted(given)), int(none_chosen),
         answer_text.strip() if q["kind"] != "code" else answer_text.rstrip(), correct, confidence,
         max(0.0, seconds), int(bool(seen)), comment.strip(), output))
    return cur.lastrowid


def grade_attempt(conn: sqlite3.Connection, attempt_id: int, grade: str) -> None:
    """Your own grade of a short answer; only "right" counts as correct."""
    if grade not in GRADES:
        raise ValueError(f"unknown grade: {grade}")
    conn.execute("UPDATE prep_attempts SET grade = ?, correct = ? WHERE id = ?",
                 (grade, int(grade == "right"), attempt_id))


def get_attempt(conn: sqlite3.Connection, attempt_id: int) -> dict | None:
    row = conn.execute("SELECT * FROM prep_attempts WHERE id = ?", (attempt_id,)).fetchone()
    if row is None:
        return None
    a = dict(row)
    a["given"] = json.loads(a["given"] or "[]")
    return a


def session_summary(conn: sqlite3.Connection, session_id: int) -> dict:
    rows = conn.execute(
        "SELECT a.*, q.key, q.topic FROM prep_attempts a JOIN prep_questions q ON q.id = a.question_id "
        "WHERE a.session_id = ? ORDER BY a.id", (session_id,)).fetchall()
    graded = [r for r in rows if r["correct"] is not None]
    return {"attempts": [dict(r) for r in rows], "n": len(rows), "graded": len(graded),
            "right": sum(r["correct"] for r in graded),
            "wrong": [r["key"] for r in graded if not r["correct"]],
            "seconds": round(sum(r["seconds"] for r in rows))}


def session_list(conn: sqlite3.Connection) -> list[dict]:
    """Every session with at least one answer, newest first: to resume or to read the corrections."""
    out = []
    for r in conn.execute("SELECT id FROM prep_sessions ORDER BY id DESC"):
        s = get_session(conn, r["id"])
        if s["done"] > 0:
            out.append({"id": s["id"], "mode": s["mode"], "topic": s["topic"], "done": s["done"],
                        "total": len(s["queue"]), "finished": s["done"] >= len(s["queue"])})
    return out


def _card(conn: sqlite3.Connection, attempt_id: int) -> dict:
    """One answered question as shown on a correction page: your attempt, the comments on
    the question and the study notes you kept."""
    attempt = get_attempt(conn, attempt_id)
    q = get_question(conn, attempt["question_id"])
    notes = conn.execute("SELECT status, note, created_at FROM prep_question_notes "
                         "WHERE question_id = ? ORDER BY id", (q["id"],)).fetchall()
    return {"attempt": attempt, "q": q, "notes": [dict(n) for n in notes],
            "study": study_notes(conn, q["id"]),
            "order": choice_order(len(q["choices"]), attempt["session_id"] * 100003 + q["id"])}


def session_corrections(conn: sqlite3.Connection, session_id: int, topic: str = "") -> list[dict]:
    """The corrections of one session, optionally only for one topic."""
    sql = ("SELECT a.id FROM prep_attempts a JOIN prep_questions q ON q.id = a.question_id "
           "WHERE a.session_id = ?")
    args: list = [session_id]
    if topic:
        sql += " AND q.topic = ?"
        args.append(topic)
    return [_card(conn, r["id"]) for r in conn.execute(sql + " ORDER BY a.id", args)]


def dataset_corrections(conn: sqlite3.Connection, dataset_id: int, topic: str = "") -> list[dict]:
    """The corrections across every session: each answered question once, by its latest answer."""
    sql = ("SELECT MAX(a.id) AS id FROM prep_attempts a JOIN prep_questions q ON q.id = a.question_id "
           "WHERE q.dataset_id = ?")
    args: list = [dataset_id]
    if topic:
        sql += " AND q.topic = ?"
        args.append(topic)
    return [_card(conn, r["id"]) for r in
            conn.execute(sql + " GROUP BY a.question_id ORDER BY MAX(a.id)", args)]


def answered_topics(conn: sqlite3.Connection, dataset_id: int | None = None,
                    session_id: int | None = None) -> list[str]:
    """Topics with at least one answer, for the topic filter of the correction pages."""
    sql = ("SELECT DISTINCT q.topic FROM prep_attempts a JOIN prep_questions q ON q.id = a.question_id "
           "WHERE 1 = 1")
    args: list = []
    if dataset_id is not None:
        sql += " AND q.dataset_id = ?"
        args.append(dataset_id)
    if session_id is not None:
        sql += " AND a.session_id = ?"
        args.append(session_id)
    return [r["topic"] for r in conn.execute(sql + " ORDER BY q.topic", args)]


def session_detail(conn: sqlite3.Connection, session_id: int) -> list[dict]:
    """One row per answered question with what you chose, what was right, your confidence,
    time and comment: what Claude reads to discuss an exam with you."""
    out = []
    for a in conn.execute(
            "SELECT a.*, q.key, q.topic, q.kind, q.answers AS right_answers FROM prep_attempts a "
            "JOIN prep_questions q ON q.id = a.question_id WHERE a.session_id = ? ORDER BY a.id",
            (session_id,)):
        out.append({"key": a["key"], "topic": a["topic"], "kind": a["kind"],
                    "given": json.loads(a["given"]), "none_chosen": bool(a["none_chosen"]),
                    "right_answers": json.loads(a["right_answers"]), "answer_text": a["answer_text"],
                    "correct": a["correct"], "grade": a["grade"], "confidence": a["confidence"],
                    "seconds": round(a["seconds"]), "seen_before": bool(a["seen_before"]),
                    "comment": a["comment"]})
    return out


def dataset_progress(conn: sqlite3.Connection, dataset_id: int) -> dict:
    total = conn.execute("SELECT COUNT(*) FROM prep_questions WHERE dataset_id = ?",
                         (dataset_id,)).fetchone()[0]
    answered = conn.execute(
        "SELECT COUNT(DISTINCT a.question_id) FROM prep_attempts a JOIN prep_questions q "
        "ON q.id = a.question_id WHERE q.dataset_id = ?", (dataset_id,)).fetchone()[0]
    return {"total": total, "answered": answered, "new": total - answered,
            "revise": len(revision_ids(conn, dataset_id))}


def report(conn: sqlite3.Connection, dataset_id: int) -> dict:
    """Everything needed to give feedback: scores by topic, what went wrong, guesses,
    what you asked to practise, and the minutes spent in each language."""
    attempts = conn.execute(
        "SELECT a.*, q.key, q.topic FROM prep_attempts a JOIN prep_questions q ON q.id = a.question_id "
        "WHERE q.dataset_id = ? AND a.correct IS NOT NULL ORDER BY a.id", (dataset_id,)).fetchall()
    topics: dict[str, dict] = {}
    for a in attempts:
        t = topics.setdefault(a["topic"], {"n": 0, "right": 0})
        t["n"] += 1
        t["right"] += a["correct"]
    # Each question counts once, by its latest graded attempt.
    latest = {a["question_id"]: a for a in attempts}.values()
    minutes: dict[str, float] = {}
    for r in conn.execute(
            "SELECT a.lang_shown, SUM(a.seconds) AS s FROM prep_attempts a JOIN prep_questions q "
            "ON q.id = a.question_id WHERE q.dataset_id = ? GROUP BY a.lang_shown", (dataset_id,)):
        minutes[r["lang_shown"]] = round((r["s"] or 0) / 60, 1)
    return {
        "attempts": len(attempts),
        "topics": topics,
        "wrong": [(a["key"], a["confidence"], a["seen_before"]) for a in latest if not a["correct"]],
        "guessed_right": [a["key"] for a in latest if a["correct"] and a["confidence"] == "guess"],
        "sure_but_wrong": [a["key"] for a in latest if not a["correct"] and a["confidence"] == "sure"],
        "comments": [(a["key"], a["comment"]) for a in attempts if a["comment"]],
        "needs_practice": [r["key"] for r in conn.execute(
            "SELECT key FROM prep_questions WHERE dataset_id = ? AND review_status = 'needs_practice'",
            (dataset_id,))],
        "unseen_right": sum(1 for a in latest if a["correct"] and not a["seen_before"]),
        "unseen_total": sum(1 for a in latest if not a["seen_before"]),
        "minutes_by_lang": minutes,
    }
