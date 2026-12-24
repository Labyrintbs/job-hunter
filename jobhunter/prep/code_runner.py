"""Run and grade code answers.

SQL runs in a fresh in-memory SQLite: after the setup script only reading is allowed
(an authorizer denies everything else) and a time limit stops runaway queries.
Python runs in a separate interpreter process with a wall-clock and a CPU limit; it is
code you typed yourself on your own machine, not a sandbox against hostile code.
"""
from __future__ import annotations

import json
import os
import resource
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

SQL_TIMEOUT_S = 3.0
PY_TIMEOUT_S = 5
MAX_ROWS = 200

LANGUAGES = ("sql", "python")


@dataclass
class Verdict:
    passed: bool
    message: str   # French text for the correction page


def _norm(value):
    return round(value, 6) if isinstance(value, float) else value


def run_sql(setup: str, sql: str) -> dict:
    """Run one read-only query on a fresh database built by `setup`.
    Returns {"columns", "rows", "truncated"} or {"error"}."""
    conn = sqlite3.connect(":memory:")
    try:
        conn.executescript(setup)
        allowed = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ, sqlite3.SQLITE_FUNCTION,
                   sqlite3.SQLITE_RECURSIVE}
        conn.set_authorizer(lambda action, *_: sqlite3.SQLITE_OK if action in allowed
                            else sqlite3.SQLITE_DENY)
        deadline = time.monotonic() + SQL_TIMEOUT_S
        conn.set_progress_handler(lambda: time.monotonic() > deadline, 10_000)
        cur = conn.execute(sql)
        columns = [d[0] for d in cur.description or []]
        rows = [tuple(_norm(v) for v in r) for r in cur.fetchmany(MAX_ROWS + 1)]
        return {"columns": columns, "rows": rows[:MAX_ROWS], "truncated": len(rows) > MAX_ROWS}
    except sqlite3.Error as e:
        return {"error": str(e)}
    finally:
        conn.close()


def format_table(columns: list[str], rows: list[tuple]) -> str:
    """A plain-text table for the 'run' output."""
    if not columns:
        return "(aucune colonne)"
    cells = [[("NULL" if v is None else str(v)) for v in r] for r in rows]
    widths = [max([len(c)] + [len(r[i]) for r in cells]) for i, c in enumerate(columns)]
    line = lambda parts: " | ".join(p.ljust(w) for p, w in zip(parts, widths)).rstrip()
    out = [line(columns), "-+-".join("-" * w for w in widths)] + [line(r) for r in cells]
    return "\n".join(out) + f"\n({len(rows)} ligne{'s' if len(rows) != 1 else ''})"


def grade_sql(spec: dict, code: str) -> Verdict:
    """Compare the result of your query with the reference query on the same data.
    Column names do not matter; row order matters only when the spec says `ordered`."""
    want = run_sql(spec["setup"], spec["solution"])
    got = run_sql(spec["setup"], code)
    if "error" in got:
        return Verdict(False, f"Erreur SQL : {got['error']}")
    if len(got["columns"]) != len(want["columns"]):
        return Verdict(False, f"Faux : {len(got['columns'])} colonne(s) obtenue(s), "
                              f"{len(want['columns'])} attendue(s).")
    have, need = Counter(got["rows"]), Counter(want["rows"])
    if have == need:
        if spec.get("ordered") and got["rows"] != want["rows"]:
            return Verdict(False, "Faux : les bonnes lignes, mais pas dans l'ordre demandé.")
        return Verdict(True, f"Correct : {len(got['rows'])} ligne(s), résultat identique à celui attendu.")
    missing = list((need - have).elements())[:3]
    extra = list((have - need).elements())[:3]
    parts = [f"Faux : {len(got['rows'])} ligne(s) obtenue(s), {len(want['rows'])} attendue(s)."]
    if missing:
        parts.append(f"Il manque, par exemple : {missing}")
    if extra:
        parts.append(f"En trop, par exemple : {extra}")
    return Verdict(False, " ".join(parts))


# The harness runs in the child process: it loads your code, evaluates each test call
# and prints one JSON line last (your own print() output comes before it).
_HARNESS = r'''
import ast, json, math, sys
spec = json.load(open("spec.json"))
ns = {}
try:
    exec(compile(open("user_code.py").read(), "<votre code>", "exec"), ns)
except BaseException as e:
    print(json.dumps({"fatal": f"{type(e).__name__}: {e}"})); sys.exit(0)
fn = ns.get(spec["function"])
if not callable(fn):
    print(json.dumps({"fatal": f"la fonction {spec['function']} est introuvable"})); sys.exit(0)

def same(a, b):
    if isinstance(a, float) or isinstance(b, float):
        try:
            return math.isclose(a, b, rel_tol=1e-6, abs_tol=1e-9)
        except TypeError:
            return False
    return a == b

results = []
for t in spec["tests"]:
    try:
        got = eval(t["call"], ns)
        results.append({"call": t["call"], "got": repr(got)[:200],
                        "ok": same(got, ast.literal_eval(t["expected"]))})
    except BaseException as e:
        results.append({"call": t["call"], "got": f"{type(e).__name__}: {e}", "ok": False})
print(json.dumps({"results": results}))
'''


def _limits() -> None:
    resource.setrlimit(resource.RLIMIT_CPU, (PY_TIMEOUT_S, PY_TIMEOUT_S))


def run_python(spec: dict, code: str) -> dict:
    """Run the spec's test calls against your code. Returns {"results": [...]},
    {"fatal": msg} (your code did not load) or {"timeout": True}."""
    with tempfile.TemporaryDirectory() as tmp:
        tmp_path = Path(tmp)
        (tmp_path / "user_code.py").write_text(code, encoding="utf-8")
        (tmp_path / "spec.json").write_text(json.dumps(spec), encoding="utf-8")
        (tmp_path / "harness.py").write_text(_HARNESS, encoding="utf-8")
        try:
            proc = subprocess.run([sys.executable, "-I", "harness.py"], cwd=tmp, capture_output=True,
                                  text=True, timeout=PY_TIMEOUT_S, preexec_fn=_limits,
                                  env={"PATH": os.defpath})
        except subprocess.TimeoutExpired:
            return {"timeout": True}
    lines = [ln for ln in proc.stdout.splitlines() if ln.strip()]
    try:
        return json.loads(lines[-1])
    except (IndexError, json.JSONDecodeError):
        return {"fatal": (proc.stderr.strip().splitlines() or ["le programme s'est arrêté sans résultat"])[-1]}


def grade_python(spec: dict, code: str) -> Verdict:
    res = run_python(spec, code)
    if res.get("timeout"):
        return Verdict(False, f"Trop long : le programme a dépassé {PY_TIMEOUT_S} secondes.")
    if "fatal" in res:
        return Verdict(False, f"Erreur : {res['fatal']}")
    expected = {t["call"]: t["expected"] for t in spec["tests"]}
    lines = [("✓ " if r["ok"] else "✗ ") + r["call"] +
             ("" if r["ok"] else f"  → obtenu {r['got']}, attendu {expected[r['call']]}")
             for r in res["results"]]
    passed = all(r["ok"] for r in res["results"])
    head = "Correct : tous les tests passent." if passed else "Faux : certains tests échouent."
    return Verdict(passed, head + "\n" + "\n".join(lines))


def grade(spec: dict, code: str) -> Verdict:
    """Grade a code answer against its spec (language sql or python)."""
    if not code.strip():
        return Verdict(False, "Aucune réponse.")
    return grade_sql(spec, code) if spec["language"] == "sql" else grade_python(spec, code)


def preview(spec: dict, code: str) -> str:
    """What your code produces, without saying whether it is right: the 'run' button."""
    if not code.strip():
        return "(rien à exécuter)"
    if spec["language"] == "sql":
        res = run_sql(spec["setup"], code)
        return f"Erreur SQL : {res['error']}" if "error" in res else format_table(res["columns"], res["rows"])
    res = run_python(spec, code)
    if res.get("timeout"):
        return f"Trop long : plus de {PY_TIMEOUT_S} secondes."
    if "fatal" in res:
        return f"Erreur : {res['fatal']}"
    return "\n".join(f"{r['call']}  →  {r['got']}" for r in res["results"])
