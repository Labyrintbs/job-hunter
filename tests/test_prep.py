import pytest
import yaml
from fastapi.testclient import TestClient

from jobhunter import db
from jobhunter.prep import bank, store
from jobhunter.web.app import app


def Q(key="q-1", **over):
    q = {"key": key, "topic": "python", "kind": "mcq", "difficulty": 1,
         "prompt": {"fr": "Question ?", "en": "Question?"},
         "choices": [{"fr": "oui", "en": "yes"}, {"fr": "non", "en": "no"}], "answer": 0,
         "explain": {"fr": "parce que", "en": "because"}}
    q.update(over)
    if "answers" in over and "answer" not in over:
        del q["answer"]   # a test of "answers" must not also carry the default single answer
    return q


def write(tmp_path, questions, name="ds", project=None):
    data = {"dataset": {"name": name, "title": "T"}, "questions": questions}
    if project:
        data["project"] = project
    path = tmp_path / f"{name}.yaml"
    path.write_text(yaml.safe_dump(data, allow_unicode=True), encoding="utf-8")
    return path


def test_shipped_batch_is_valid_and_fully_bilingual():
    data = bank.load_file(bank.BANK_DIR / "galadrim-quiz-v1.yaml")
    assert len(data["questions"]) >= 30
    assert data["project"]["name"] == "Galadrim - AI Engineer"
    for q in data["questions"]:
        assert q["prompt_fr"] and q["prompt_en"]
        if q["kind"] == "mcq":
            assert all(c["fr"] and c["en"] for c in q["choices"])


def test_mcq_without_any_answer_is_rejected(tmp_path):
    q = Q("a")
    del q["answer"]
    with pytest.raises(bank.BankError, match="needs answer or answers"):
        bank.load_file(write(tmp_path, [q]))


def test_several_correct_answers_and_none_correct_are_stored(tmp_db, tmp_path):
    several = Q("many", answers=[2, 0], choices=[{"fr": c, "en": c} for c in "abc"])
    none = Q("none", answers=[])
    with db.connect() as conn:
        bank.import_file(conn, write(tmp_path, [Q("one", answer=1), several, none]))
        ds = conn.execute("SELECT id FROM prep_datasets").fetchone()["id"]
        by_key = {q["key"]: q["answers"] for q in store.list_questions(conn, ds)}
    assert by_key == {"one": [1], "many": [0, 2], "none": []}


def test_review_page_marks_every_correct_choice_and_the_none_case(tmp_db, tmp_path):
    many = Q("many", answers=[0, 1], choices=[{"fr": "alpha", "en": "alpha"}, {"fr": "beta", "en": "beta"},
                                               {"fr": "gamma", "en": "gamma"}])
    with db.connect() as conn:
        bank.import_file(conn, write(tmp_path, [many, Q("none", answers=[])]))
        ds = conn.execute("SELECT id FROM prep_datasets").fetchone()["id"]
    page = TestClient(app).get(f"/prep/dataset/{ds}").text
    assert "alpha ✓" in page and "beta ✓" in page and "gamma ✓" not in page
    assert "plusieurs bonnes réponses" in page and "aucune bonne réponse" in page
    assert "Aucune de ces réponses n'est correcte" in page


def test_old_single_answer_column_is_converted_to_the_answers_list(tmp_db, tmp_path):
    with db.connect() as conn:
        bank.import_file(conn, write(tmp_path, [Q("a")]))
        conn.execute("ALTER TABLE prep_questions ADD COLUMN answer INTEGER")
        conn.execute("UPDATE prep_questions SET answer = 2, answers = '[]'")
        db._migrate(conn)
        assert conn.execute("SELECT answers FROM prep_questions").fetchone()[0] == "[2]"


def test_single_answer_question_keeps_its_review_status_across_the_answers_change(tmp_db, tmp_path):
    # The content hash of a one-answer question must equal the hash it had when it was
    # a single "answer" index, or every reviewed question would reset to unreviewed.
    import hashlib, json
    row = bank.parse_question(Q("a", answer=1))
    legacy = {k: v for k, v in row.items() if k not in ("answers", "code_spec")} | {"answer": 1}
    assert bank._hash(row) == hashlib.sha1(
        json.dumps(legacy, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def test_correct_choice_is_not_betrayed_by_its_length():
    """Reviewers spotted that the right option was usually the longest. Keep the shipped
    questions balanced so length gives nothing away."""
    qs = [q for q in bank.load_file(bank.BANK_DIR / "galadrim-quiz-v1.yaml")["questions"]
          if q["kind"] == "mcq" and len(q["answers"]) == 1]
    for lang in ("fr", "en"):
        obvious = 0   # correct choice more than 10% longer than every other choice
        for q in qs:
            lengths = [len(c[lang]) for c in q["choices"]]
            right = lengths[q["answers"][0]]
            others = max(l for i, l in enumerate(lengths) if i != q["answers"][0])
            assert right <= 1.25 * others, f"{q['key']} ({lang}): correct choice much longer than the rest"
            obvious += right > 1.1 * others
        assert obvious <= 0.2 * len(qs), f"{lang}: correct choice stands out by its length too often"


def test_import_adds_then_leaves_unchanged_questions_alone(tmp_db, tmp_path):
    path = write(tmp_path, [Q("a"), Q("b")], project={"name": "Acme - ML", "company": "Acme"})
    with db.connect() as conn:
        assert bank.import_file(conn, path) == {"added": 2, "changed": 0, "unchanged": 0}
        assert bank.import_file(conn, path) == {"added": 0, "changed": 0, "unchanged": 2}
        ds = store.list_datasets(conn)[0]
        assert ds["project_name"] == "Acme - ML" and ds["total"] == 2


def test_changed_question_goes_back_to_unreviewed_but_keeps_its_notes(tmp_db, tmp_path):
    with db.connect() as conn:
        bank.import_file(conn, write(tmp_path, [Q("a")]))
        qid = conn.execute("SELECT id FROM prep_questions").fetchone()["id"]
        store.review(conn, qid, "wrong_answer", "the answer is B")
        counts = bank.import_file(conn, write(tmp_path, [Q("a", answer=1)]))
        assert counts["changed"] == 1
        row = conn.execute("SELECT review_status, answers FROM prep_questions").fetchone()
        assert row["review_status"] == "unreviewed" and row["answers"] == "[1]"
        assert conn.execute("SELECT note FROM prep_question_notes").fetchone()["note"] == "the answer is B"


def test_unchanged_reimport_keeps_review_status(tmp_db, tmp_path):
    path = write(tmp_path, [Q("a")])
    with db.connect() as conn:
        bank.import_file(conn, path)
        qid = conn.execute("SELECT id FROM prep_questions").fetchone()["id"]
        store.review(conn, qid, "ok")
        bank.import_file(conn, path)
        assert conn.execute("SELECT review_status FROM prep_questions").fetchone()[0] == "ok"


@pytest.mark.parametrize("bad, message", [
    (Q("a", prompt={"fr": "seulement"}), "prompt needs both"),
    (Q("a", answer=5), "0-based indexes"),
    (Q("a", answers=[0, 0]), "distinct"),
    (Q("a", answers=[0, 9]), "0-based indexes"),
    (Q("a", answer=0, answers=[0]), "not both"),
    (Q("a", kind="essay"), "kind must be"),
    (Q("a", kind="short"), "model_answer"),
    (Q("a", choices=[{"fr": "x", "en": "x"}]), "at least two"),
])
def test_invalid_questions_are_rejected_with_their_key(tmp_path, bad, message):
    with pytest.raises(bank.BankError, match=message):
        bank.load_file(write(tmp_path, [bad]))


def test_duplicate_keys_are_rejected(tmp_path):
    with pytest.raises(bank.BankError, match="duplicate"):
        bank.load_file(write(tmp_path, [Q("a"), Q("a")]))


def test_review_rejects_unknown_status(tmp_db, tmp_path):
    with db.connect() as conn:
        bank.import_file(conn, write(tmp_path, [Q("a")]))
        qid = conn.execute("SELECT id FROM prep_questions").fetchone()["id"]
        with pytest.raises(ValueError):
            store.review(conn, qid, "great")


def test_review_page_shows_french_by_default_and_saves_a_comment(tmp_db, tmp_path):
    with db.connect() as conn:
        bank.import_file(conn, write(tmp_path, [Q("a")]))
        qid = conn.execute("SELECT id FROM prep_questions").fetchone()["id"]
        ds = conn.execute("SELECT id FROM prep_datasets").fetchone()["id"]
    client = TestClient(app)
    page = client.get(f"/prep/dataset/{ds}")
    assert "Question ?" in page.text and "Question?" not in page.text
    assert "Question?" in client.get(f"/prep/dataset/{ds}", params={"lang": "en"}).text

    resp = client.post(f"/prep/question/{qid}/review", follow_redirects=False,
                       data={"dataset_id": ds, "status": "unclear", "note": "too vague", "lang": "fr"})
    assert resp.status_code == 303
    with db.connect() as conn:
        assert conn.execute("SELECT review_status FROM prep_questions").fetchone()[0] == "unclear"
    assert "too vague" in client.get(f"/prep/dataset/{ds}").text
    assert "Question ?" in client.get(f"/prep/dataset/{ds}", params={"status": "unclear"}).text
    assert "No question matches" in client.get(f"/prep/dataset/{ds}", params={"status": "ok"}).text


def test_prep_home_lists_projects_and_datasets(tmp_db, tmp_path):
    with db.connect() as conn:
        bank.import_file(conn, write(tmp_path, [Q("a")], project={"name": "Acme - ML"}))
    page = TestClient(app).get("/prep")
    assert page.status_code == 200 and "Acme - ML" in page.text


def test_dashboard_still_loads_with_the_prep_tables_present(tmp_db):
    assert TestClient(app).get("/").status_code == 200


# ---------------------------------------------------------------- practice

def short_q(key="s"):
    return {"key": key, "topic": "ml", "kind": "short", "difficulty": 1,
            "prompt": {"fr": "Expliquez", "en": "Explain"},
            "model_answer": {"fr": "réponse modèle", "en": "model answer"}}


def setup_dataset(tmp_path, questions):
    with db.connect() as conn:
        bank.import_file(conn, write(tmp_path, questions))
        return conn.execute("SELECT id FROM prep_datasets").fetchone()["id"]


def attempt(conn, session_id, key, given=(), none=False, confidence="sure", text=""):
    qid = conn.execute("SELECT id FROM prep_questions WHERE key = ?", (key,)).fetchone()["id"]
    return store.record_attempt(conn, session_id, qid, lang="fr", given=list(given), none_chosen=none,
                                answer_text=text, confidence=confidence, seconds=30)


@pytest.mark.parametrize("answers, given, none, expected", [
    ([1], [1], False, True),
    ([1], [0], False, False),
    ([0, 2], [2, 0], False, True),        # order does not matter
    ([0, 2], [0], False, False),          # a partial set is wrong
    ([0, 2], [0, 1, 2], False, False),    # an extra choice is wrong
    ([], [], True, True),                 # none correct, and "none" ticked
    ([1], [], True, False),               # "none" ticked but one is correct
    ([], [0], False, False),
    ([], [], False, False),               # nothing answered is never right
    ([], [0], True, False),               # contradictory answer
])
def test_is_correct(answers, given, none, expected):
    assert store.is_correct(answers, given, none) is expected


def test_choice_order_is_stable_for_the_same_seed_and_a_permutation():
    assert store.choice_order(5, 7) == store.choice_order(5, 7)
    assert sorted(store.choice_order(5, 7)) == [0, 1, 2, 3, 4]


def test_new_session_puts_questions_never_reviewed_first(tmp_db, tmp_path):
    ds = setup_dataset(tmp_path, [Q("a"), Q("b"), Q("c")])
    with db.connect() as conn:
        qid_b = conn.execute("SELECT id FROM prep_questions WHERE key='b'").fetchone()["id"]
        store.review(conn, qid_b, "ok")
        sid = store.start_session(conn, ds, "new")
        queue = store.get_session(conn, sid)["queue"]
    assert queue[-1] == qid_b and len(queue) == 3   # the one whose answer was already seen is last


def test_attempts_are_scored_and_remember_if_the_answer_was_seen(tmp_db, tmp_path):
    ds = setup_dataset(tmp_path, [Q("a", answer=1), Q("b", answers=[])])
    with db.connect() as conn:
        qid_b = conn.execute("SELECT id FROM prep_questions WHERE key='b'").fetchone()["id"]
        store.review(conn, qid_b, "ok")   # b was seen during the review
        sid = store.start_session(conn, ds, "new")
        a1 = attempt(conn, sid, "a", given=[1])
        a2 = attempt(conn, sid, "b", none=True)
        rows = {r["id"]: r for r in conn.execute("SELECT * FROM prep_attempts")}
    assert rows[a1]["correct"] == 1 and rows[a1]["seen_before"] == 0
    assert rows[a2]["correct"] == 1 and rows[a2]["seen_before"] == 1


def test_session_moves_through_the_queue_then_finishes(tmp_db, tmp_path):
    ds = setup_dataset(tmp_path, [Q("a"), Q("b")])
    with db.connect() as conn:
        sid = store.start_session(conn, ds, "new")
        first = store.get_session(conn, sid)["next_id"]
        attempt(conn, sid, conn.execute("SELECT key FROM prep_questions WHERE id=?", (first,)).fetchone()[0], given=[0])
        s = store.get_session(conn, sid)
        assert s["done"] == 1 and s["next_id"] not in (None, first)
        attempt(conn, sid, conn.execute("SELECT key FROM prep_questions WHERE id=?", (s["next_id"],)).fetchone()[0], given=[0])
        assert store.get_session(conn, sid)["next_id"] is None


def test_short_answer_counts_only_once_you_grade_it(tmp_db, tmp_path):
    ds = setup_dataset(tmp_path, [short_q()])
    with db.connect() as conn:
        sid = store.start_session(conn, ds, "new")
        aid = attempt(conn, sid, "s", text="ma réponse")
        assert store.get_attempt(conn, aid)["correct"] is None
        store.grade_attempt(conn, aid, "partial")
        got = store.get_attempt(conn, aid)
        assert got["correct"] == 0 and got["grade"] == "partial"
        with pytest.raises(ValueError):
            store.grade_attempt(conn, aid, "great")


def test_revise_queue_holds_wrong_guessed_and_needs_practice_questions(tmp_db, tmp_path):
    ds = setup_dataset(tmp_path, [Q(k) for k in "abcde"])
    with db.connect() as conn:
        sid = store.start_session(conn, ds, "new")
        attempt(conn, sid, "a", given=[0])                      # right and sure: not revised
        attempt(conn, sid, "b", given=[1])                      # wrong
        attempt(conn, sid, "c", given=[0], confidence="guess")  # right but guessed
        qid_d = conn.execute("SELECT id FROM prep_questions WHERE key='d'").fetchone()["id"]
        store.review(conn, qid_d, "needs_practice", "need more practice")   # never answered
        keys = {conn.execute("SELECT key FROM prep_questions WHERE id=?", (i,)).fetchone()[0]
                for i in store.revision_ids(conn, ds)}
        assert keys == {"b", "c", "d"}
        # answering b correctly later takes it out of the queue
        sid2 = store.start_session(conn, ds, "revise")
        attempt(conn, sid2, "b", given=[0])
        keys = {conn.execute("SELECT key FROM prep_questions WHERE id=?", (i,)).fetchone()[0]
                for i in store.revision_ids(conn, ds)}
        assert keys == {"c", "d"}


def test_start_session_returns_none_when_nothing_to_practise(tmp_db, tmp_path):
    ds = setup_dataset(tmp_path, [Q("a")])
    with db.connect() as conn:
        assert store.start_session(conn, ds, "revise") is None
        with pytest.raises(ValueError):
            store.start_session(conn, ds, "timed")


def test_report_summarises_topics_confidence_and_language_minutes(tmp_db, tmp_path):
    ds = setup_dataset(tmp_path, [Q("a", topic="python"), Q("b", topic="python"), Q("c", topic="logic")])
    with db.connect() as conn:
        sid = store.start_session(conn, ds, "new")
        attempt(conn, sid, "a", given=[0], confidence="guess")
        attempt(conn, sid, "b", given=[1], confidence="sure")
        attempt(conn, sid, "c", given=[0])
        r = store.report(conn, ds)
    assert r["topics"] == {"python": {"n": 2, "right": 1}, "logic": {"n": 1, "right": 1}}
    assert r["guessed_right"] == ["a"] and r["sure_but_wrong"] == ["b"]
    assert r["minutes_by_lang"] == {"fr": 1.5}
    assert r["unseen_right"] == 2 and r["unseen_total"] == 3


def test_full_practice_flow_in_the_browser(tmp_db, tmp_path):
    ds = setup_dataset(tmp_path, [Q("a", answers=[0, 1], choices=[{"fr": "alpha", "en": "alpha"},
                                                                  {"fr": "beta", "en": "beta"},
                                                                  {"fr": "gamma", "en": "gamma"}])])
    client = TestClient(app)
    resp = client.post("/prep/session/start", data={"dataset_id": ds, "mode": "new"}, follow_redirects=False)
    assert resp.status_code == 303
    url = resp.headers["location"]
    page = client.get(url)
    assert "Question 1 / 1" in page.text and "alpha" in page.text
    assert "✓" not in page.text                       # the answer is hidden while answering
    assert "Aucune de ces réponses" in page.text
    qid = int(page.text.split('name="question_id" value="')[1].split('"')[0])

    bad = client.post(f"{url}/answer", data={"question_id": qid, "lang": "fr", "confidence": "sure"},
                      follow_redirects=False)           # nothing ticked
    assert "err=1" in bad.headers["location"]
    both = client.post(f"{url}/answer", data={"question_id": qid, "lang": "fr", "confidence": "sure",
                                              "choices": [0], "none": "1"}, follow_redirects=False)
    assert "err=1" in both.headers["location"]

    ok = client.post(f"{url}/answer", data={"question_id": qid, "lang": "fr", "confidence": "unsure",
                                            "choices": [0], "t0": 0}, follow_redirects=False)
    feedback = client.get(ok.headers["location"]).text
    assert "Faux" in feedback and "alpha ✓" in feedback and "beta ✓" in feedback   # only one of two ticked

    aid = ok.headers["location"].split("/attempt/")[1].split("?")[0]
    done = client.post(f"/prep/attempt/{aid}/judge", data={"status": "needs_practice",
                                                           "note": "besoin de pratique", "lang": "fr"},
                       follow_redirects=False)
    summary = client.get(done.headers["location"]).text
    assert "0 / 1 correctes" in summary and "Session" in summary
    with db.connect() as conn:
        assert conn.execute("SELECT review_status FROM prep_questions").fetchone()[0] == "needs_practice"
        assert store.revision_ids(conn, ds)


def test_prep_home_offers_both_practice_modes_with_counts(tmp_db, tmp_path):
    setup_dataset(tmp_path, [Q("a"), Q("b")])
    page = TestClient(app).get("/prep").text
    assert "Nouvelles · 2" in page and "Réviser · 0" in page


# ---------------------------------------------------------------- study notes and list

NOTE = """## Explication
Le cross-encoder lit les deux textes ensemble.

## À retenir
- plus précis
- plus lent

## Questions et réponses
**Q :** pourquoi pas sur tout le corpus ?
**R :** un passage par couple.

## Vocabulaire
| français | anglais | définition |
|---|---|---|
| re-classement | re-ranking | second tri des meilleurs candidats |
| voisins approchés | approximate nearest neighbours | |

## Corrections de français
- la même nom -> le même nom
- fait un liste → fais une liste
"""


def test_parse_note_reads_every_section():
    n = bank_notes().parse_note(NOTE)
    assert "ensemble" in n["explanation"] and n["takeaways"].startswith("- plus précis")
    assert "un passage par couple" in n["qa"]
    assert n["terms"] == [("re-classement", "re-ranking", "second tri des meilleurs candidats"),
                          ("voisins approchés", "approximate nearest neighbours", "")]
    assert n["french"] == [("la même nom", "le même nom"), ("fait un liste", "fais une liste")]


def bank_notes():
    from jobhunter.prep import notes
    return notes


def test_unknown_note_section_is_an_error_not_silently_dropped():
    with pytest.raises(bank_notes().NoteError, match="unknown section"):
        bank_notes().parse_note("## Divers\nx")


def write_note(tmp_path, dataset, key, text=NOTE):
    d = tmp_path / "notes" / dataset
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{key}.md").write_text(text, encoding="utf-8")
    return tmp_path / "notes"


def test_import_notes_stores_them_and_replaces_on_reimport(tmp_db, tmp_path):
    ds = setup_dataset(tmp_path, [Q("a")])
    directory = write_note(tmp_path, "ds", "a")
    with db.connect() as conn:
        assert bank_notes().import_notes(conn, directory) == {"imported": 1, "missing": []}
        qid = conn.execute("SELECT id FROM prep_questions").fetchone()["id"]
        study = store.study_notes(conn, qid)
        assert "ensemble" in study["explanation"] and len(study["terms"]) == 2
        assert conn.execute("SELECT COUNT(*) FROM prep_french_notes").fetchone()[0] == 2
        # the file shrinks: the vocabulary and corrections it no longer lists disappear
        write_note(tmp_path, "ds", "a", "## Explication\nnouvelle version\n")
        bank_notes().import_notes(conn, directory)
        study = store.study_notes(conn, qid)
        assert study["explanation"] == "nouvelle version" and study["terms"] == []
        assert conn.execute("SELECT COUNT(*) FROM prep_french_notes").fetchone()[0] == 0


def test_import_notes_reports_a_note_for_an_unknown_question(tmp_db, tmp_path):
    setup_dataset(tmp_path, [Q("a")])
    directory = write_note(tmp_path, "ds", "zzz")
    with db.connect() as conn:
        assert bank_notes().import_notes(conn, directory) == {"imported": 0, "missing": ["ds/zzz"]}


def test_list_page_shows_source_answer_comment_and_status(tmp_db, tmp_path):
    q = Q("a", answers=[0, 1], choices=[{"fr": "alpha", "en": "alpha"}, {"fr": "beta", "en": "beta"},
                                        {"fr": "gamma", "en": "gamma"}],
          source_url="https://github.com/org/repo")
    ds = setup_dataset(tmp_path, [q, Q("n", answers=[])])
    with db.connect() as conn:
        qid = conn.execute("SELECT id FROM prep_questions WHERE key='a'").fetchone()["id"]
        store.review(conn, qid, "unclear", "pas clair pour moi")
    import html
    page = html.unescape(TestClient(app).get(f"/prep/list/{ds}").text)
    assert "A. alpha | B. beta" in page and "Aucune de ces réponses n'est correcte" in page
    assert "pas clair pour moi" in page and "org/repo" in page and "unclear" in page


def test_feedback_page_shows_the_notes_you_decided_to_keep(tmp_db, tmp_path):
    ds = setup_dataset(tmp_path, [Q("a")])
    with db.connect() as conn:
        bank_notes().import_notes(conn, write_note(tmp_path, "ds", "a"))
        sid = store.start_session(conn, ds, "new")
        aid = attempt(conn, sid, "a", given=[0])
    page = TestClient(app).get(f"/prep/attempt/{aid}").text
    assert "À retenir" in page and "plus précis" in page and "re-classement" in page


# ---------------------------------------------------------------- exam mode

def test_exam_asks_every_question_of_the_topic_even_seen_ones(tmp_db, tmp_path):
    ds = setup_dataset(tmp_path, [Q("a", topic="evaluation"), Q("b", topic="evaluation"), Q("c", topic="python")])
    with db.connect() as conn:
        qid_a = conn.execute("SELECT id FROM prep_questions WHERE key='a'").fetchone()["id"]
        store.review(conn, qid_a, "ok")                       # a was seen in the review
        sid = store.start_session(conn, ds, "exam", topic="evaluation")
        s = store.get_session(conn, sid)
        keys = {conn.execute("SELECT key FROM prep_questions WHERE id=?", (i,)).fetchone()[0] for i in s["queue"]}
    assert keys == {"a", "b"} and s["topic"] == "evaluation" and s["mode"] == "exam"


def test_session_with_a_topic_that_has_no_question_does_not_start(tmp_db, tmp_path):
    ds = setup_dataset(tmp_path, [Q("a", topic="python")])
    with db.connect() as conn:
        assert store.start_session(conn, ds, "exam", topic="agents") is None


def test_exam_shows_no_correction_and_keeps_the_comment(tmp_db, tmp_path):
    ds = setup_dataset(tmp_path, [Q("a", topic="evaluation")])
    client = TestClient(app)
    start = client.post("/prep/session/start", data={"dataset_id": ds, "mode": "exam", "topic": "evaluation"},
                        follow_redirects=False)
    url = start.headers["location"]
    page = client.get(url).text
    assert "examen" in page and "Commentaire pour Claude" in page and "✓" not in page
    qid = int(page.split('name="question_id" value="')[1].split('"')[0])
    resp = client.post(f"{url}/answer", data={"question_id": qid, "lang": "fr", "confidence": "guess",
                                              "choices": [0], "comment": "j'hésite avec B", "t0": 0},
                       follow_redirects=False)
    assert resp.headers["location"].startswith(url)       # straight on: no /prep/attempt/ page
    end = client.get(url).text
    assert "Examen terminé" in end and "Aucune correction" in end
    assert "correctes" not in end                          # no score, no list of wrong answers
    with db.connect() as conn:
        detail = store.session_detail(conn, int(url.rsplit("/", 1)[1]))
    assert detail[0]["comment"] == "j'hésite avec B" and detail[0]["confidence"] == "guess"
    assert detail[0]["correct"] == 1 and detail[0]["right_answers"] == [0]


def test_report_collects_the_comments(tmp_db, tmp_path):
    ds = setup_dataset(tmp_path, [Q("a")])
    with db.connect() as conn:
        sid = store.start_session(conn, ds, "exam")
        qid = conn.execute("SELECT id FROM prep_questions").fetchone()["id"]
        store.record_attempt(conn, sid, qid, lang="fr", given=[0], none_chosen=False, answer_text="",
                             confidence="sure", seconds=10, comment="terme inconnu")
        assert store.report(conn, ds)["comments"] == [("a", "terme inconnu")]


def test_home_offers_the_exam_with_a_topic_choice(tmp_db, tmp_path):
    setup_dataset(tmp_path, [Q("a", topic="evaluation")])
    page = TestClient(app).get("/prep").text
    assert ">Examen<" in page and '<option value="evaluation">' in page


# ---------------------------------------------------------------- resume

def test_open_sessions_lists_only_started_unfinished_ones(tmp_db, tmp_path):
    ds = setup_dataset(tmp_path, [Q("a"), Q("b")])
    with db.connect() as conn:
        untouched = store.start_session(conn, ds, "exam")          # nothing answered: not listed
        started = store.start_session(conn, ds, "exam")
        finished = store.start_session(conn, ds, "exam")
        attempt(conn, started, "a", given=[0])
        attempt(conn, finished, "a", given=[0])
        attempt(conn, finished, "b", given=[0])
        listed = store.open_sessions(conn)
    assert [(s["id"], s["done"], s["total"]) for s in listed] == [(started, 1, 2)]
    assert untouched not in [s["id"] for s in listed]


def test_continue_the_topic_asks_only_what_no_exam_answered_yet(tmp_db, tmp_path):
    ds = setup_dataset(tmp_path, [Q(k, topic="evaluation") for k in "abcd"] + [Q("z", topic="python")])
    with db.connect() as conn:
        first = store.start_session(conn, ds, "exam", topic="evaluation")
        attempt(conn, first, "a", given=[0])
        attempt(conn, first, "b", given=[0])
        # a practice answer in "new" mode must not count as answered in an exam
        practice = store.start_session(conn, ds, "new", topic="evaluation")
        attempt(conn, practice, "c", given=[0])
        rest = store.start_session(conn, ds, "exam", topic="evaluation", unanswered_only=True)
        queue = store.get_session(conn, rest)["queue"]
        keys = {conn.execute("SELECT key FROM prep_questions WHERE id=?", (i,)).fetchone()[0] for i in queue}
    assert keys == {"c", "d"}


def test_continue_button_starts_an_exam_without_the_answered_questions(tmp_db, tmp_path):
    ds = setup_dataset(tmp_path, [Q("a", topic="evaluation"), Q("b", topic="evaluation")])
    client = TestClient(app)
    with db.connect() as conn:
        first = store.start_session(conn, ds, "exam", topic="evaluation")
        attempt(conn, first, "a", given=[0])
    resp = client.post("/prep/session/start", data={"dataset_id": ds, "mode": "exam-rest",
                                                    "topic": "evaluation"}, follow_redirects=False)
    sid = int(resp.headers["location"].rsplit("/", 1)[1])
    with db.connect() as conn:
        s = store.get_session(conn, sid)
    assert s["mode"] == "exam" and len(s["queue"]) == 1 and s["topic"] == "evaluation"


def test_home_links_to_the_session_to_resume(tmp_db, tmp_path):
    ds = setup_dataset(tmp_path, [Q("a"), Q("b")])
    with db.connect() as conn:
        sid = store.start_session(conn, ds, "exam")
        attempt(conn, sid, "a", given=[0])
    page = TestClient(app).get("/prep").text
    assert f'href="/prep/session/{sid}"' in page and "1 / 2" in page
    assert "Continuer le thème" in page


# ---------------------------------------------------------------- one-page correction

def test_correction_page_shows_every_answered_question_with_its_correction(tmp_db, tmp_path):
    ds = setup_dataset(tmp_path, [Q("a", answers=[0, 1], choices=[{"fr": "alpha", "en": "alpha"},
                                                                  {"fr": "beta", "en": "beta"},
                                                                  {"fr": "gamma", "en": "gamma"}]),
                                  short_q("s"), Q("never")])
    with db.connect() as conn:
        sid = store.start_session(conn, ds, "exam")
        qid = conn.execute("SELECT id FROM prep_questions WHERE key='a'").fetchone()["id"]
        store.record_attempt(conn, sid, qid, lang="fr", given=[0], none_chosen=False, answer_text="",
                             confidence="unsure", seconds=12, comment="j'hésite avec gamma")
        attempt(conn, sid, "s", text="ma réponse courte")
    page = TestClient(app).get(f"/prep/session/{sid}/correction").text
    assert "2 / 3 répondues" in page                     # the third question was not answered yet
    assert "alpha ✓" in page and "beta ✓" in page and "gamma ✓" not in page
    assert "Faux" in page and "j&#39;hésite avec gamma" in page or "j'hésite avec gamma" in page
    assert "ma réponse courte" in page and "réponse modèle" in page.lower()
    assert "Reprendre la session" in page                # the session is not finished
    assert "never" not in page


def test_comment_left_on_the_correction_page_is_saved_and_returns_to_that_question(tmp_db, tmp_path):
    ds = setup_dataset(tmp_path, [Q("a")])
    with db.connect() as conn:
        sid = store.start_session(conn, ds, "exam")
        aid = attempt(conn, sid, "a", given=[0])
    client = TestClient(app)
    resp = client.post(f"/prep/attempt/{aid}/judge", follow_redirects=False,
                       data={"status": "needs_practice", "note": "besoin de pratique", "lang": "fr",
                             "back": f"/prep/session/{sid}/correction?lang=fr&topic="})
    assert resp.headers["location"] == f"/prep/session/{sid}/correction?lang=fr&topic=#a{aid}"
    page = client.get(f"/prep/session/{sid}/correction").text
    assert "besoin de pratique" in page and 'value="needs_practice" selected' in page
    with db.connect() as conn:
        assert store.revision_ids(conn, ds)              # and it now comes back in revision


def test_a_short_answer_can_be_graded_from_the_correction_page(tmp_db, tmp_path):
    ds = setup_dataset(tmp_path, [short_q("s")])
    with db.connect() as conn:
        sid = store.start_session(conn, ds, "exam")
        aid = attempt(conn, sid, "s", text="x")
    TestClient(app).post(f"/prep/attempt/{aid}/judge", follow_redirects=False,
                         data={"status": "ok", "grade": "partial", "lang": "fr",
                               "back": f"/prep/session/{sid}/correction?lang=fr&topic="})
    with db.connect() as conn:
        assert store.get_attempt(conn, aid)["grade"] == "partial"


def test_home_lists_finished_sessions_too_with_a_link_to_their_corrections(tmp_db, tmp_path):
    ds = setup_dataset(tmp_path, [Q("a")])
    with db.connect() as conn:
        sid = store.start_session(conn, ds, "exam")
        attempt(conn, sid, "a", given=[0])                # one question: the session is finished
    page = TestClient(app).get("/prep").text
    assert f'href="/prep/session/{sid}/correction"' in page
    assert f'href="/prep/session/{sid}">Reprendre' not in page


def test_exam_summary_links_to_the_one_page_correction(tmp_db, tmp_path):
    ds = setup_dataset(tmp_path, [Q("a")])
    with db.connect() as conn:
        sid = store.start_session(conn, ds, "exam")
        attempt(conn, sid, "a", given=[0])
    page = TestClient(app).get(f"/prep/session/{sid}").text
    assert f'href="/prep/session/{sid}/correction"' in page and "correctes" not in page


# ---------------------------------------------------------------- corrections by topic

def two_topic_exam(tmp_path):
    ds = setup_dataset(tmp_path, [Q("e1", topic="evaluation"), Q("e2", topic="evaluation"),
                                  Q("p1", topic="python")])
    with db.connect() as conn:
        s1 = store.start_session(conn, ds, "exam")
        attempt(conn, s1, "e1", given=[0])
        attempt(conn, s1, "p1", given=[1])
        s2 = store.start_session(conn, ds, "exam", topic="evaluation")
        attempt(conn, s2, "e2", given=[0])
        attempt(conn, s2, "e1", given=[1])      # e1 answered again: the later answer is the one shown
    return ds, s1, s2


def test_session_correction_can_be_filtered_by_topic(tmp_db, tmp_path):
    ds, s1, _ = two_topic_exam(tmp_path)
    client = TestClient(app)
    everything = client.get(f"/prep/session/{s1}/correction").text
    only_eval = client.get(f"/prep/session/{s1}/correction", params={"topic": "evaluation"}).text
    assert 'id="a' in everything and everything.count('id="a') == 2
    assert only_eval.count('id="a') == 1 and "<b>p1</b>" not in only_eval
    assert '<option value="evaluation" selected>' in only_eval


def test_dataset_corrections_span_sessions_and_show_each_question_once(tmp_db, tmp_path):
    ds, s1, s2 = two_topic_exam(tmp_path)
    client = TestClient(app)
    page = client.get(f"/prep/dataset/{ds}/corrections", params={"topic": "evaluation"}).text
    assert page.count('id="a') == 2                       # e1 and e2, e1 only once
    assert "<b>p1</b>" not in page
    assert f"session {s2}" in page                        # e1 is shown with its latest answer
    with db.connect() as conn:
        cards = store.dataset_corrections(conn, ds, "evaluation")
        assert len(store.dataset_corrections(conn, ds)) == 3     # without a filter: e1, e2, p1
    e1 = next(c for c in cards if c["q"]["key"] == "e1")
    assert e1["attempt"]["given"] == [1] and e1["attempt"]["session_id"] == s2


def test_judging_from_a_filtered_page_returns_to_the_same_filter(tmp_db, tmp_path):
    ds, s1, s2 = two_topic_exam(tmp_path)
    with db.connect() as conn:
        aid = conn.execute("SELECT id FROM prep_attempts WHERE session_id = ? LIMIT 1", (s2,)).fetchone()[0]
    client = TestClient(app)
    back = f"/prep/dataset/{ds}/corrections?lang=fr&topic=evaluation"
    resp = client.post(f"/prep/attempt/{aid}/judge", follow_redirects=False,
                       data={"status": "needs_practice", "note": "", "lang": "fr", "back": back})
    assert resp.headers["location"] == f"{back}#a{aid}"
    # a back address that leaves the prep pages is ignored
    evil = client.post(f"/prep/attempt/{aid}/judge", follow_redirects=False,
                       data={"status": "ok", "lang": "fr", "back": "//evil.example/x"})
    assert evil.headers["location"].startswith(f"/prep/session/{s2}")


def test_home_links_to_the_corrections_of_each_answered_topic(tmp_db, tmp_path):
    ds, _, _ = two_topic_exam(tmp_path)
    page = TestClient(app).get("/prep").text
    assert f"/prep/dataset/{ds}/corrections?topic=evaluation" in page
    assert f"/prep/dataset/{ds}/corrections?topic=python" in page
