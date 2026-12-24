import pytest
import yaml
from fastapi.testclient import TestClient

from jobhunter import db
from jobhunter.prep import bank, code_runner, store
from jobhunter.web.app import app

SETUP = ("CREATE TABLE t (a INTEGER, b TEXT); "
         "INSERT INTO t VALUES (1, 'x'), (2, 'y'), (3, 'z');")


def sql_spec(**over):
    spec = {"language": "sql", "setup": SETUP, "solution": "SELECT a FROM t WHERE a > 1"}
    spec.update(over)
    return spec


def py_spec(**over):
    spec = {"language": "python", "function": "double",
            "tests": [{"call": "double(2)", "expected": "4"}, {"call": "double(0.5)", "expected": "1.0"}],
            "solution": "def double(x):\n    return x * 2"}
    spec.update(over)
    return spec


# ---------------------------------------------------------------- SQL

def test_the_shipped_code_questions_pass_with_their_own_reference_solutions():
    data = bank.load_file(bank.BANK_DIR / "galadrim-code-v1.yaml")
    assert len(data["questions"]) >= 11
    for q in data["questions"]:
        spec = q["code_spec"]
        assert code_runner.grade(spec, spec["solution"]).passed, q["key"]


def test_sql_right_query_passes_whatever_its_column_names_and_row_order():
    assert code_runner.grade(sql_spec(), "SELECT a AS autre FROM t WHERE a >= 2 ORDER BY a DESC").passed


def test_sql_wrong_rows_are_described_without_the_whole_answer():
    v = code_runner.grade(sql_spec(), "SELECT a FROM t")
    assert not v.passed and "3 ligne(s) obtenue(s), 2 attendue(s)" in v.message and "En trop" in v.message


def test_sql_wrong_number_of_columns_is_reported():
    v = code_runner.grade(sql_spec(), "SELECT a, b FROM t WHERE a > 1")
    assert not v.passed and "2 colonne(s) obtenue(s), 1 attendue(s)" in v.message


def test_sql_order_matters_only_when_the_question_asks_for_it():
    ordered = sql_spec(solution="SELECT a FROM t ORDER BY a DESC", ordered=True)
    assert code_runner.grade(ordered, "SELECT a FROM t ORDER BY a DESC").passed
    v = code_runner.grade(ordered, "SELECT a FROM t ORDER BY a")
    assert not v.passed and "pas dans l'ordre" in v.message


def test_sql_error_message_is_returned_not_raised():
    v = code_runner.grade(sql_spec(), "SELEC a FROM t")
    assert not v.passed and v.message.startswith("Erreur SQL")


def test_sql_cannot_change_the_data_or_run_two_statements():
    assert not code_runner.grade(sql_spec(), "DELETE FROM t").passed
    assert "not authorized" in code_runner.run_sql(SETUP, "DROP TABLE t")["error"]
    assert "error" in code_runner.run_sql(SETUP, "SELECT 1; SELECT 2")


def test_a_runaway_sql_query_is_stopped(monkeypatch):
    monkeypatch.setattr(code_runner, "SQL_TIMEOUT_S", 0.3)
    res = code_runner.run_sql("", "WITH RECURSIVE r(n) AS (SELECT 1 UNION ALL SELECT n + 1 FROM r) "
                                  "SELECT COUNT(*) FROM r")
    assert "interrupted" in res["error"]


def test_run_output_shows_a_table_and_never_says_right_or_wrong():
    text = code_runner.preview(sql_spec(), "SELECT a, b FROM t WHERE a > 1")
    assert "a | b" in text and "2 | y" in text and "(2 lignes)" in text
    assert "Correct" not in text and "Faux" not in text


# ---------------------------------------------------------------- Python

def test_python_passes_when_every_test_passes_and_ignores_your_print_output():
    code = "def double(x):\n    print('debug')\n    return x * 2"
    assert code_runner.grade(py_spec(), code).passed


def test_python_failure_lists_each_test_with_what_was_got():
    v = code_runner.grade(py_spec(), "def double(x):\n    return x + 2")
    assert not v.passed and "✓ double(2)" in v.message and "✗ double(0.5)" in v.message
    assert "obtenu 2.5, attendu 1.0" in v.message


def test_python_float_results_are_compared_with_a_tolerance():
    spec = py_spec(function="f", tests=[{"call": "f()", "expected": "0.3"}])
    assert code_runner.grade(spec, "def f():\n    return 0.1 + 0.2").passed


def test_python_errors_are_reported_in_french_text():
    assert "introuvable" in code_runner.grade(py_spec(), "def autre(x): return x").message
    assert "SyntaxError" in code_runner.grade(py_spec(), "def double(x) return x").message
    v = code_runner.grade(py_spec(), "def double(x):\n    return 1 / 0")
    assert not v.passed and "ZeroDivisionError" in v.message


def test_python_infinite_loop_is_stopped(monkeypatch):
    monkeypatch.setattr(code_runner, "PY_TIMEOUT_S", 1)
    v = code_runner.grade(py_spec(), "def double(x):\n    while True:\n        pass")
    assert not v.passed and "Trop long" in v.message


def test_empty_answer_is_wrong_and_not_run():
    assert code_runner.grade(py_spec(), "   ").message == "Aucune réponse."


# ---------------------------------------------------------------- bank validation

def code_q(**over):
    q = {"key": "c1", "topic": "code-sql", "kind": "code", "prompt": {"fr": "Écrivez", "en": "Write"},
         "code": {"language": "sql", "setup": SETUP, "solution": "SELECT 1"}}
    q.update(over)
    return q


@pytest.mark.parametrize("code, message", [
    ({"language": "ruby", "solution": "x"}, "code.language"),
    ({"language": "sql", "setup": SETUP}, "reference solution"),
    ({"language": "sql", "solution": "SELECT 1"}, "setup script"),
    ({"language": "python", "solution": "x", "function": "f", "tests": []}, "function name and tests"),
    ({"language": "python", "solution": "x", "function": "f", "tests": [{"call": "f()"}]}, "call and expected"),
])
def test_invalid_code_questions_are_rejected(code, message):
    with pytest.raises(bank.BankError, match=message):
        bank.parse_question(code_q(code=code))


def test_questions_without_code_keep_their_content_hash():
    # code_spec must not change the hash of mcq/short questions, or the reviews would reset.
    import hashlib, json
    row = bank.parse_question({"key": "a", "kind": "mcq", "topic": "t", "prompt": {"fr": "q", "en": "q"},
                               "choices": [{"fr": "a", "en": "a"}, {"fr": "b", "en": "b"}], "answer": 1})
    legacy = {k: v for k, v in row.items() if k not in ("answers", "code_spec")} | {"answer": 1}
    assert bank._hash(row) == hashlib.sha1(
        json.dumps(legacy, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


# ---------------------------------------------------------------- stored and graded in a session

def setup_code_dataset(tmp_path):
    path = tmp_path / "code.yaml"
    path.write_text(yaml.safe_dump({"dataset": {"name": "code"}, "questions": [
        code_q(), code_q(key="c2", topic="code-python", code=py_spec())]}, allow_unicode=True), encoding="utf-8")
    with db.connect() as conn:
        bank.import_file(conn, path)
        return conn.execute("SELECT id FROM prep_datasets").fetchone()["id"]


def test_a_code_answer_is_graded_when_it_is_recorded(tmp_db, tmp_path):
    ds = setup_code_dataset(tmp_path)
    with db.connect() as conn:
        sid = store.start_session(conn, ds, "exam")
        qid = conn.execute("SELECT id FROM prep_questions WHERE key='c1'").fetchone()["id"]
        right = store.record_attempt(conn, sid, qid, lang="fr", given=[], none_chosen=False,
                                     answer_text="SELECT 1", confidence="sure", seconds=5)
        wrong = store.record_attempt(conn, sid, qid, lang="fr", given=[], none_chosen=False,
                                     answer_text="SELECT 2", confidence="sure", seconds=5)
        a_right, a_wrong = store.get_attempt(conn, right), store.get_attempt(conn, wrong)
    assert a_right["correct"] == 1 and a_right["output"].startswith("Correct")
    assert a_wrong["correct"] == 0 and a_wrong["output"].startswith("Faux")
    assert a_wrong["answer_text"] == "SELECT 2"


def test_indentation_of_a_python_answer_is_kept(tmp_db, tmp_path):
    ds = setup_code_dataset(tmp_path)
    code = "def double(x):\n    return x * 2\n"
    with db.connect() as conn:
        sid = store.start_session(conn, ds, "exam")
        qid = conn.execute("SELECT id FROM prep_questions WHERE key='c2'").fetchone()["id"]
        aid = store.record_attempt(conn, sid, qid, lang="fr", given=[], none_chosen=False,
                                   answer_text=code, confidence="sure", seconds=5)
        assert store.get_attempt(conn, aid)["answer_text"].startswith("def double(x):\n    return")
        assert store.get_attempt(conn, aid)["correct"] == 1


def test_code_question_pages_and_the_run_button(tmp_db, tmp_path):
    ds = setup_code_dataset(tmp_path)
    client = TestClient(app)
    url = client.post("/prep/session/start", data={"dataset_id": ds, "mode": "exam", "topic": "code-sql"},
                      follow_redirects=False).headers["location"]
    page = client.get(url).text
    assert "Tables et données de départ" in page and 'id="code"' in page and "Exécuter" in page
    assert "SELECT 1" not in page                         # the reference solution stays hidden
    qid = int(page.split('name="question_id" value="')[1].split('"')[0])

    run = client.post("/prep/code/run", data={"question_id": qid, "code": "SELECT a FROM t"}).json()
    assert "3 lignes" in run["text"]
    with db.connect() as conn:                            # running records nothing
        assert conn.execute("SELECT COUNT(*) FROM prep_attempts").fetchone()[0] == 0
    assert client.post("/prep/code/run", data={"question_id": 999999}).status_code == 404

    done = client.post(f"{url}/answer", data={"question_id": qid, "lang": "fr", "confidence": "sure",
                                              "text": "SELECT 1", "t0": 0}, follow_redirects=False)
    assert done.headers["location"] == url + "?lang=fr"   # exam: no correction page in between
    correction = client.get(f"{url}/correction").text
    assert "Correct" in correction and "Solution de référence" in correction and "SELECT 1" in correction


def test_python_question_shows_the_starter_code(tmp_db, tmp_path):
    ds = setup_code_dataset(tmp_path)
    with db.connect() as conn:
        spec = store.get_question(conn, conn.execute(
            "SELECT id FROM prep_questions WHERE key='c2'").fetchone()["id"])["code_spec"]
    assert spec["language"] == "python" and spec["function"] == "double"
    url = TestClient(app).post("/prep/session/start", data={"dataset_id": ds, "mode": "exam",
                                                              "topic": "code-python"},
                               follow_redirects=False).headers["location"]
    assert "Python" in TestClient(app).get(url).text


def test_list_page_shows_the_reference_solution_of_a_code_question(tmp_db, tmp_path):
    ds = setup_code_dataset(tmp_path)
    page = TestClient(app).get(f"/prep/list/{ds}").text
    assert "SELECT 1" in page
