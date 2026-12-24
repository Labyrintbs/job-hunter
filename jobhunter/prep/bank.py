"""Question datasets: YAML files in prep/bank/, imported into the prep_* tables.

A file holds one project (optional), one dataset and its questions, each written in
French and English. Re-importing updates the content but keeps review status and notes;
a question whose content changed goes back to "unreviewed" so it is checked again.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from pathlib import Path

import yaml

from .code_runner import LANGUAGES

BANK_DIR = Path(__file__).parent / "bank"
KINDS = ("mcq", "short", "code")


class BankError(ValueError):
    pass


def _pair(q: dict, field: str, key: str) -> tuple[str, str]:
    """The (fr, en) text of a field written as {fr: ..., en: ...}."""
    value = q.get(field) or {}
    if not isinstance(value, dict):
        raise BankError(f"{key}: '{field}' must have fr and en")
    return (value.get("fr") or "").strip(), (value.get("en") or "").strip()


def _parse_code(spec, key: str) -> dict:
    """Validate the `code:` block of a code question (language sql or python)."""
    if not isinstance(spec, dict) or spec.get("language") not in LANGUAGES:
        raise BankError(f"{key}: code.language must be one of {LANGUAGES}")
    out = {"language": spec["language"], "solution": str(spec.get("solution") or "").strip()}
    if not out["solution"]:
        raise BankError(f"{key}: code needs a reference solution")
    if spec["language"] == "sql":
        out["setup"] = str(spec.get("setup") or "").strip()
        if not out["setup"]:
            raise BankError(f"{key}: a sql question needs a setup script")
        out["ordered"] = bool(spec.get("ordered"))
    else:
        tests = spec.get("tests") or []
        if not spec.get("function") or not tests:
            raise BankError(f"{key}: a python question needs a function name and tests")
        if not all(isinstance(t, dict) and t.get("call") and "expected" in t for t in tests):
            raise BankError(f"{key}: every python test needs call and expected")
        out["function"] = str(spec["function"])
        out["tests"] = [{"call": str(t["call"]), "expected": str(t["expected"])} for t in tests]
        out["starter"] = str(spec.get("starter") or "").rstrip()
    return out


def parse_question(q: dict) -> dict:
    """Validate one question entry and return it in column form."""
    key = str(q.get("key") or "").strip()
    if not key:
        raise BankError("a question has no key")
    kind = q.get("kind")
    if kind not in KINDS:
        raise BankError(f"{key}: kind must be one of {KINDS}")
    prompt_fr, prompt_en = _pair(q, "prompt", key)
    if not prompt_fr or not prompt_en:
        raise BankError(f"{key}: prompt needs both fr and en")
    row = {
        "key": key, "kind": kind, "topic": str(q.get("topic") or ""),
        "difficulty": int(q.get("difficulty") or 2),
        "prompt_fr": prompt_fr, "prompt_en": prompt_en,
        "choices": [], "answers": [],
        "model_answer_fr": "", "model_answer_en": "",
        "explain_fr": "", "explain_en": "",
        "origin": str(q.get("origin") or "generated"),
        "source_url": str(q.get("source_url") or ""),
        "code_spec": {},
    }
    row["explain_fr"], row["explain_en"] = _pair(q, "explain", key)
    if kind == "code":
        row["code_spec"] = _parse_code(q.get("code"), key)
    elif kind == "mcq":
        choices = q.get("choices") or []
        if len(choices) < 2:
            raise BankError(f"{key}: an mcq needs at least two choices")
        for c in choices:
            if not (c.get("fr") and c.get("en")):
                raise BankError(f"{key}: every choice needs fr and en")
        if "answer" in q and "answers" in q:
            raise BankError(f"{key}: use either answer or answers, not both")
        if "answers" in q:
            answers = q["answers"]   # a list: several correct choices, or [] when none is correct
        elif "answer" in q:
            answers = [q["answer"]]
        else:
            raise BankError(f"{key}: an mcq needs answer or answers")
        if (not isinstance(answers, list) or len(set(answers)) != len(answers)
                or not all(isinstance(a, int) and 0 <= a < len(choices) for a in answers)):
            raise BankError(f"{key}: answers must be distinct 0-based indexes into choices")
        row["choices"] = [{"fr": str(c["fr"]), "en": str(c["en"])} for c in choices]
        row["answers"] = sorted(answers)
    else:
        row["model_answer_fr"], row["model_answer_en"] = _pair(q, "model_answer", key)
        if not row["model_answer_fr"] or not row["model_answer_en"]:
            raise BankError(f"{key}: a short question needs a model_answer in fr and en")
    return row


def _hash(row: dict) -> str:
    # Single-answer questions hash as they did when this was one "answer" index, so the
    # switch to a list of answers did not send already-reviewed questions back to unreviewed.
    body = {k: v for k, v in row.items() if k != "answers"}
    if not row["code_spec"]:   # questions without code hash as before code questions existed
        del body["code_spec"]
    if row["kind"] == "mcq":
        body["answer" if len(row["answers"]) == 1 else "answers"] = (
            row["answers"][0] if len(row["answers"]) == 1 else row["answers"])
    else:
        body["answer"] = None
    return hashlib.sha1(json.dumps(body, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def load_file(path: Path) -> dict:
    """Parse and validate a dataset file; raises BankError naming the bad question."""
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    dataset = data.get("dataset") or {}
    if not dataset.get("name"):
        raise BankError(f"{path}: dataset.name is missing")
    questions = [parse_question(q) for q in data.get("questions") or []]
    keys = [q["key"] for q in questions]
    dupes = {k for k in keys if keys.count(k) > 1}
    if dupes:
        raise BankError(f"{path}: duplicate question keys {sorted(dupes)}")
    return {"project": data.get("project") or {}, "dataset": dataset, "questions": questions}


def import_file(conn: sqlite3.Connection, path: Path) -> dict:
    """Import one dataset file. Returns counts of added / changed / unchanged questions."""
    data = load_file(path)
    project_id = None
    proj = data["project"]
    if proj.get("name"):
        conn.execute(
            "INSERT INTO prep_projects (name, company, stage, notes) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(name) DO NOTHING",
            (proj["name"], proj.get("company", ""), proj.get("stage", "form_sent"),
             proj.get("notes", "")))
        project_id = conn.execute("SELECT id FROM prep_projects WHERE name = ?",
                                  (proj["name"],)).fetchone()["id"]
    ds = data["dataset"]
    conn.execute(
        "INSERT INTO prep_datasets (project_id, name, title, description) VALUES (?, ?, ?, ?) "
        "ON CONFLICT(name) DO UPDATE SET project_id = excluded.project_id, "
        "title = excluded.title, description = excluded.description",
        (project_id, ds["name"], ds.get("title", ""), ds.get("description", "")))
    dataset_id = conn.execute("SELECT id FROM prep_datasets WHERE name = ?",
                              (ds["name"],)).fetchone()["id"]

    counts = {"added": 0, "changed": 0, "unchanged": 0}
    for q in data["questions"]:
        digest = _hash(q)
        old = conn.execute("SELECT id, content_hash FROM prep_questions "
                           "WHERE dataset_id = ? AND key = ?", (dataset_id, q["key"])).fetchone()
        values = (q["topic"], q["kind"], q["difficulty"], q["prompt_fr"], q["prompt_en"],
                  json.dumps(q["choices"], ensure_ascii=False), json.dumps(q["answers"]),
                  q["model_answer_fr"], q["model_answer_en"], q["explain_fr"], q["explain_en"],
                  q["origin"], q["source_url"], digest,
                  json.dumps(q["code_spec"], ensure_ascii=False) if q["code_spec"] else "")
        if old is None:
            conn.execute(
                "INSERT INTO prep_questions (topic, kind, difficulty, prompt_fr, prompt_en, choices, "
                "answers, model_answer_fr, model_answer_en, explain_fr, explain_en, origin, "
                "source_url, content_hash, code_spec, dataset_id, key) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (*values, dataset_id, q["key"]))
            counts["added"] += 1
        elif old["content_hash"] == digest:
            counts["unchanged"] += 1
        else:
            conn.execute(
                "UPDATE prep_questions SET topic=?, kind=?, difficulty=?, prompt_fr=?, prompt_en=?, "
                "choices=?, answers=?, model_answer_fr=?, model_answer_en=?, explain_fr=?, "
                "explain_en=?, origin=?, source_url=?, content_hash=?, code_spec=?, review_status='unreviewed', "
                "updated_at=datetime('now') WHERE id=?", (*values, old["id"]))
            counts["changed"] += 1
    return counts


def import_all(conn: sqlite3.Connection, directory: Path = BANK_DIR) -> dict[str, dict]:
    return {p.name: import_file(conn, p) for p in sorted(Path(directory).glob("*.yaml"))}
