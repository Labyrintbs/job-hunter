"""Study notes: one markdown file per question in prep/notes/<dataset>/<key>.md.

A file is written only when you decide to keep what was said about a question. Format:

    ## Explication            detailed explanation (free markdown)
    ## À retenir              3-5 bullets
    ## Questions et réponses  your doubts and the answers, summarised
    ## Vocabulaire            table: | français | anglais | définition |
    ## Corrections de français  lines: faux -> juste

`import_notes` loads the files into the prep_study_notes / prep_terms / prep_french_notes
tables; running it again replaces what a file previously contributed.
"""
from __future__ import annotations

import re
import sqlite3
from pathlib import Path

NOTES_DIR = Path(__file__).parent / "notes"

SECTIONS = {
    "explication": "explanation",
    "à retenir": "takeaways",
    "questions et réponses": "qa",
    "vocabulaire": "vocabulary",
    "corrections de français": "french",
}


class NoteError(ValueError):
    pass


def parse_note(text: str) -> dict:
    """Split a note into its sections; unknown headings are an error, not silently dropped."""
    parts = re.split(r"^## +(.+?) *$", text, flags=re.M)
    out = {"explanation": "", "takeaways": "", "qa": "", "terms": [], "french": []}
    for heading, body in zip(parts[1::2], parts[2::2]):
        field = SECTIONS.get(heading.strip().lower())
        if field is None:
            raise NoteError(f"unknown section: {heading!r}")
        body = body.strip()
        if field == "vocabulary":
            for line in body.splitlines():
                cells = [c.strip() for c in line.strip().strip("|").split("|")]
                if len(cells) >= 2 and not set(line) <= set("|-: ") and cells[0].lower() != "français":
                    out["terms"].append((cells[0], cells[1], cells[2] if len(cells) > 2 else ""))
        elif field == "french":
            for line in body.splitlines():
                m = re.match(r"^\s*[-*]?\s*(.+?)\s*(?:->|→)\s*(.+?)\s*$", line)
                if m:
                    out["french"].append((m.group(1), m.group(2)))
        else:
            out[field] = body
    return out


def import_notes(conn: sqlite3.Connection, directory: Path = NOTES_DIR) -> dict:
    """Load every note file. A file whose question does not exist is reported, not skipped silently."""
    done, missing = 0, []
    for path in sorted(Path(directory).glob("*/*.md")):
        row = conn.execute(
            "SELECT q.id FROM prep_questions q JOIN prep_datasets d ON d.id = q.dataset_id "
            "WHERE d.name = ? AND q.key = ?", (path.parent.name, path.stem)).fetchone()
        if row is None:
            missing.append(f"{path.parent.name}/{path.stem}")
            continue
        note = parse_note(path.read_text(encoding="utf-8"))
        qid = row["id"]
        conn.execute(
            "INSERT INTO prep_study_notes (question_id, explanation, takeaways, qa) VALUES (?,?,?,?) "
            "ON CONFLICT(question_id) DO UPDATE SET explanation = excluded.explanation, "
            "takeaways = excluded.takeaways, qa = excluded.qa, updated_at = datetime('now')",
            (qid, note["explanation"], note["takeaways"], note["qa"]))
        conn.execute("DELETE FROM prep_terms WHERE question_id = ?", (qid,))
        conn.execute("DELETE FROM prep_french_notes WHERE question_id = ?", (qid,))
        conn.executemany("INSERT OR IGNORE INTO prep_terms (question_id, fr, en, definition) VALUES (?,?,?,?)",
                         [(qid, *t) for t in note["terms"]])
        conn.executemany("INSERT OR IGNORE INTO prep_french_notes (question_id, wrong, right) VALUES (?,?,?)",
                         [(qid, *f) for f in note["french"]])
        done += 1
    return {"imported": done, "missing": missing}
