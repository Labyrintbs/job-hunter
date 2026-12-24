from __future__ import annotations

import fcntl
import re
import sqlite3
import unicodedata
from collections import defaultdict
from contextlib import contextmanager
from difflib import SequenceMatcher
from pathlib import Path

from . import dupes
from .config import DATA_DIR, DB_PATH
from .models import Job

STATUSES = [
    "new",
    "shortlisted",
    "cv_ready",
    "applied",
    "responded",
    "test",
    "interview",
    "offer",
    "rejected",
    "unavailable",
]

EVENT_TYPES = ("created", "status", "filtered", "label")

# The pending-enrichment queries always pull the *oldest* unfetched jobs first,
# so a permanently-broken posting (delisted, source blocking us) would retry
# forever and starve newer jobs -- give up after this many attempts instead.
MAX_ENRICH_ATTEMPTS = 3

# Note stored on a CV built by the keyword fallback because LLM block selection failed;
# such a CV counts as not-yet-tailored, so the backlog sweep re-tailors it later.
CV_FALLBACK_NOTE = "keyword fallback (LLM selection failed)"

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    source        TEXT NOT NULL,
    external_id   TEXT NOT NULL,
    title         TEXT NOT NULL,
    company       TEXT NOT NULL,
    location      TEXT DEFAULT '',
    language      TEXT DEFAULT '',
    url           TEXT DEFAULT '',
    description   TEXT DEFAULT '',
    contract_type TEXT DEFAULT '',
    posted_at     TEXT DEFAULT '',
    score         INTEGER DEFAULT 0,
    match_reasons TEXT DEFAULT '',
    fetched_at    TEXT DEFAULT (datetime('now')),
    UNIQUE(source, external_id)
);

CREATE TABLE IF NOT EXISTS applications (
    job_id        INTEGER PRIMARY KEY REFERENCES jobs(id) ON DELETE CASCADE,
    status        TEXT NOT NULL DEFAULT 'new',
    notes         TEXT DEFAULT '',
    submitted_url TEXT DEFAULT '',
    updated_at    TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS cv_artifacts (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id       INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    tex_path     TEXT DEFAULT '',
    pdf_path     TEXT DEFAULT '',
    base_version TEXT DEFAULT '',
    origin       TEXT DEFAULT 'ai',      -- base | ai | revised (human-uploaded)
    note         TEXT DEFAULT '',        -- why it failed / needs review, '' when fine
    lang         TEXT DEFAULT 'en',      -- language of the CV: en | fr
    generated_at TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS job_events (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id      INTEGER NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
    event_type  TEXT NOT NULL,                -- created | status | filtered | label
    from_value  TEXT DEFAULT '',
    to_value    TEXT DEFAULT '',
    detail      TEXT DEFAULT '',               -- filter_reason / dismiss_reasons, optional
    source      TEXT NOT NULL DEFAULT 'live',  -- live | backfill
    occurred_at TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_job_events_job_id ON job_events(job_id);
CREATE INDEX IF NOT EXISTS idx_job_events_type_time ON job_events(event_type, occurred_at);

-- Large/traditional French employers with no public ATS API (so the automated
-- fetchers in sources/ can't reach them) -- a manual research checklist, filled in
-- by hand-checking each company's own career site.
CREATE TABLE IF NOT EXISTS target_companies (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    name            TEXT NOT NULL UNIQUE,
    sector          TEXT DEFAULT '',
    homepage        TEXT DEFAULT '',
    career_url      TEXT DEFAULT '',
    last_checked_at TEXT DEFAULT '',
    last_result     TEXT DEFAULT '',
    added_at        TEXT DEFAULT (datetime('now'))
);

-- Per-source fetch cadence bookkeeping -- keyed by the coarse source names
-- pipeline._gather() uses internally (wttj/linkedin/hellowork/francetravail/ats),
-- not the finer per-job job.source value (e.g. "workday", "greenhouse"). Also
-- reused under synthetic keys (e.g. "arbeitnow_backfill") for backfill due-gating
-- and, for francetravail's resumable date-window walk, cursor/done.
CREATE TABLE IF NOT EXISTS source_fetch_state (
    source            TEXT PRIMARY KEY,
    last_attempted_at TEXT,
    last_count        INTEGER DEFAULT 0,
    cursor            TEXT DEFAULT '',
    done              INTEGER DEFAULT 0
);

-- Cache of LLM verdicts on heuristically-flagged possible-duplicate pairs (see
-- find_possible_duplicates), keyed with job_id_a < job_id_b so a pair is only
-- ever checked once regardless of which order the heuristic returns it in.
CREATE TABLE IF NOT EXISTS duplicate_checks (
    job_id_a   INTEGER NOT NULL,
    job_id_b   INTEGER NOT NULL,
    verdict    TEXT NOT NULL,
    confidence TEXT NOT NULL DEFAULT '',
    reason     TEXT DEFAULT '',
    checked_at TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (job_id_a, job_id_b)
);

-- One row per LLM call (see llm/provider.py), for the /usage page. Token counts are what
-- the backend reported; cost_reported is the CLI's own list-price figure (0 on the API).
CREATE TABLE IF NOT EXISTS llm_calls (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    at              TEXT NOT NULL DEFAULT (datetime('now')),
    step            TEXT NOT NULL DEFAULT '',
    model           TEXT NOT NULL DEFAULT '',
    backend         TEXT NOT NULL DEFAULT '',
    input_tokens    INTEGER NOT NULL DEFAULT 0,   -- not served from the cache
    cache_read      INTEGER NOT NULL DEFAULT 0,
    cache_write_5m  INTEGER NOT NULL DEFAULT 0,
    cache_write_1h  INTEGER NOT NULL DEFAULT 0,
    output_tokens   INTEGER NOT NULL DEFAULT 0,
    cost_reported   REAL NOT NULL DEFAULT 0,
    duration_ms     INTEGER NOT NULL DEFAULT 0,
    prompt_chars    INTEGER NOT NULL DEFAULT 0,   -- our own prompt + system text
    slim            INTEGER NOT NULL DEFAULT 0,   -- the CLI ran without its default setup
    ok              INTEGER NOT NULL DEFAULT 1,
    error           TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_llm_calls_at ON llm_calls(at);

-- The subscription's own session / weekly usage, read from `claude -p /usage` or `agy -p /usage` (llm/usage.py).
CREATE TABLE IF NOT EXISTS llm_quota_snapshots (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    at             TEXT NOT NULL DEFAULT (datetime('now')),
    provider       TEXT NOT NULL DEFAULT 'claude',
    session_pct    INTEGER,
    session_resets TEXT NOT NULL DEFAULT '',
    week_pct       INTEGER,
    week_resets    TEXT NOT NULL DEFAULT ''
);

-- Runtime toggles persisted in SQLite (e.g. active LLM provider) so CLI, web and launchd jobs
-- share one switch without modifying git-tracked YAML.
CREATE TABLE IF NOT EXISTS app_settings (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    updated_at TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS filter_rules (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    kind       TEXT NOT NULL,          -- negative_kw | company_block
    value      TEXT NOT NULL,
    source     TEXT NOT NULL DEFAULT 'learned',   -- learned | manual
    weight     INTEGER DEFAULT 15,
    active      INTEGER DEFAULT 0,      -- learned rules start inactive; you approve them
    evidence   TEXT DEFAULT '',
    hit_count  INTEGER DEFAULT 0,
    created_at TEXT DEFAULT (datetime('now')),
    UNIQUE(kind, value)
);

CREATE TABLE IF NOT EXISTS preference_profile (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    text       TEXT NOT NULL,
    n_pos      INTEGER DEFAULT 0,
    n_neg      INTEGER DEFAULT 0,
    created_at TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS fetch_runs (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    ran_at      TEXT DEFAULT (datetime('now')),
    fetched     INTEGER DEFAULT 0,
    kept        INTEGER DEFAULT 0,
    new         INTEGER DEFAULT 0,
    filtered_new INTEGER DEFAULT 0,
    by_source   TEXT DEFAULT '',        -- JSON {source: new_count}
    new_idf     INTEGER DEFAULT 0,
    new_major_city INTEGER DEFAULT 0,
    new_france  INTEGER DEFAULT 0,
    new_remote  INTEGER DEFAULT 0,
    new_outside INTEGER DEFAULT 0,
    new_europe_remote INTEGER DEFAULT 0,
    timings     TEXT DEFAULT ''         -- JSON {"sources": {name: seconds}, "persist": s, "total": s}
);

-- Fetch-phase drop/degradation counters (see jobhunter/fetch_diag.py) --
-- makes otherwise-silent skips visible without persisting every dropped job.
CREATE TABLE IF NOT EXISTS fetch_drops (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    occurred_at TEXT DEFAULT (datetime('now')),
    source      TEXT NOT NULL,          -- e.g. 'workday', 'ashby', 'linkedin'
    company     TEXT NOT NULL DEFAULT '',
    reason      TEXT NOT NULL,          -- e.g. 'non_france', 'pagination_cap_hit'
    count       INTEGER NOT NULL,
    samples     TEXT DEFAULT '[]'       -- JSON list of up to 3 short examples
);

-- Daily open-postings count per (scope, category) from France Travail's official
-- Content-Range total, categorized by its own domaine/ROME taxonomy -- a market-
-- demand signal, independent of the daily job-search config/pipeline.
CREATE TABLE IF NOT EXISTS market_snapshots (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    snapshot_date TEXT NOT NULL,
    scope         TEXT NOT NULL,   -- 'france' | 'idf'
    category      TEXT NOT NULL,   -- e.g. 'Whole IT/CS market', 'AI engineering'
    total_count   INTEGER NOT NULL,
    fetched_at    TEXT DEFAULT (datetime('now')),
    UNIQUE(snapshot_date, scope, category)
);

-- Interview preparation: one project per company/job being prepared for, with its
-- question datasets (French + English text per question) and your review comments.
CREATE TABLE IF NOT EXISTS prep_projects (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    name       TEXT NOT NULL UNIQUE,
    company    TEXT NOT NULL DEFAULT '',
    job_id     INTEGER REFERENCES jobs(id) ON DELETE SET NULL,
    stage      TEXT NOT NULL DEFAULT 'form_sent',   -- form_sent|quiz|video|onsite|offer|closed
    notes      TEXT NOT NULL DEFAULT '',
    created_at TEXT DEFAULT (datetime('now')),
    updated_at TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS prep_datasets (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    project_id  INTEGER REFERENCES prep_projects(id) ON DELETE SET NULL,  -- NULL = shared
    name        TEXT NOT NULL UNIQUE,
    title       TEXT NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    created_at  TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS prep_questions (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    dataset_id      INTEGER NOT NULL REFERENCES prep_datasets(id) ON DELETE CASCADE,
    key             TEXT NOT NULL,                 -- stable id inside the dataset file
    topic           TEXT NOT NULL DEFAULT '',
    kind            TEXT NOT NULL,                 -- mcq | short | code
    code_spec       TEXT NOT NULL DEFAULT '',      -- JSON for kind=code: language, setup/tests, solution
    difficulty      INTEGER NOT NULL DEFAULT 2,    -- 1 easy .. 3 hard
    prompt_fr       TEXT NOT NULL,
    prompt_en       TEXT NOT NULL,
    choices         TEXT NOT NULL DEFAULT '[]',    -- JSON [{"fr":..,"en":..}] (mcq)
    answers         TEXT NOT NULL DEFAULT '[]',    -- JSON list of correct choice indexes (mcq); [] = none is correct
    model_answer_fr TEXT NOT NULL DEFAULT '',      -- reference answer (short)
    model_answer_en TEXT NOT NULL DEFAULT '',
    explain_fr      TEXT NOT NULL DEFAULT '',
    explain_en      TEXT NOT NULL DEFAULT '',
    origin          TEXT NOT NULL DEFAULT 'generated',
    source_url      TEXT NOT NULL DEFAULT '',      -- where the topic came from, if anywhere
    review_status   TEXT NOT NULL DEFAULT 'unreviewed',
    content_hash    TEXT NOT NULL DEFAULT '',
    created_at      TEXT DEFAULT (datetime('now')),
    updated_at      TEXT DEFAULT (datetime('now')),
    UNIQUE(dataset_id, key)
);

CREATE TABLE IF NOT EXISTS prep_question_notes (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    question_id INTEGER NOT NULL REFERENCES prep_questions(id) ON DELETE CASCADE,
    status      TEXT NOT NULL DEFAULT '',          -- review status set together with the note
    note        TEXT NOT NULL DEFAULT '',
    created_at  TEXT DEFAULT (datetime('now'))
);

-- What you decided to keep after checking a question with Claude. Loaded from the
-- files in prep/notes/ (the files are the source, these rows are for the pages).
CREATE TABLE IF NOT EXISTS prep_study_notes (
    question_id INTEGER PRIMARY KEY REFERENCES prep_questions(id) ON DELETE CASCADE,
    explanation TEXT NOT NULL DEFAULT '',
    takeaways   TEXT NOT NULL DEFAULT '',
    qa          TEXT NOT NULL DEFAULT '',
    updated_at  TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS prep_terms (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    question_id INTEGER NOT NULL REFERENCES prep_questions(id) ON DELETE CASCADE,
    fr          TEXT NOT NULL,
    en          TEXT NOT NULL,
    definition  TEXT NOT NULL DEFAULT '',
    UNIQUE(question_id, fr, en)
);

CREATE TABLE IF NOT EXISTS prep_french_notes (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    question_id INTEGER REFERENCES prep_questions(id) ON DELETE SET NULL,
    wrong       TEXT NOT NULL,
    right       TEXT NOT NULL,
    UNIQUE(question_id, wrong, right)
);

-- A practice session walks through a queue of questions; each answer is one attempt.
CREATE TABLE IF NOT EXISTS prep_sessions (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    dataset_id  INTEGER NOT NULL REFERENCES prep_datasets(id) ON DELETE CASCADE,
    mode        TEXT NOT NULL,                     -- exam (no correction shown) | new | revise
    topic       TEXT NOT NULL DEFAULT '',          -- '' = every topic
    lang        TEXT NOT NULL DEFAULT 'fr',
    queue       TEXT NOT NULL DEFAULT '[]',        -- JSON list of question ids, in order
    started_at  TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS prep_attempts (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    session_id  INTEGER NOT NULL REFERENCES prep_sessions(id) ON DELETE CASCADE,
    question_id INTEGER NOT NULL REFERENCES prep_questions(id) ON DELETE CASCADE,
    lang_shown  TEXT NOT NULL DEFAULT 'fr',
    given       TEXT NOT NULL DEFAULT '[]',        -- JSON: chosen indexes (mcq)
    none_chosen INTEGER NOT NULL DEFAULT 0,        -- 1 = "none of these is correct" was ticked
    answer_text TEXT NOT NULL DEFAULT '',          -- short questions
    grade       TEXT NOT NULL DEFAULT '',          -- short: right | partial | wrong (self-graded)
    correct     INTEGER,                           -- 1 right, 0 not; NULL until a short answer is graded
    confidence  TEXT NOT NULL DEFAULT '',          -- sure | unsure | guess
    seconds     REAL NOT NULL DEFAULT 0,
    comment     TEXT NOT NULL DEFAULT '',          -- what you wrote while answering (doubts, unknown terms)
    output      TEXT NOT NULL DEFAULT '',          -- code answers: the grader's message
    seen_before INTEGER NOT NULL DEFAULT 0,        -- the answer had already been seen (review or earlier attempt)
    answered_at TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_prep_attempts_question ON prep_attempts(question_id);

CREATE TABLE IF NOT EXISTS target_startups (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    canonical_name TEXT NOT NULL UNIQUE,
    website TEXT DEFAULT '',
    domain TEXT DEFAULT '',
    country TEXT DEFAULT 'Other',
    city TEXT DEFAULT '',
    funding_stage TEXT DEFAULT '',
    funding_amount TEXT DEFAULT '',
    funded_at TEXT DEFAULT '',
    source TEXT NOT NULL,
    source_url TEXT DEFAULT '',
    summary TEXT DEFAULT '',
    careers_url TEXT DEFAULT '',
    detected_ats TEXT DEFAULT '',
    contact_email TEXT DEFAULT '',
    site_text TEXT DEFAULT '',
    enriched INTEGER DEFAULT 0,
    in_ats INTEGER DEFAULT 0,
    jobs_count INTEGER DEFAULT 0,
    rule_score INTEGER DEFAULT 0,
    rule_reasons TEXT DEFAULT '',
    filtered INTEGER DEFAULT 0,
    filter_reason TEXT DEFAULT '',
    llm_score INTEGER,
    llm_verdict TEXT DEFAULT '',
    score_tech INTEGER,
    score_hiring INTEGER,
    score_visa_lang INTEGER,
    score_competition INTEGER,
    llm_reasons TEXT DEFAULT '',
    outreach_status TEXT DEFAULT 'new',
    outreach_path TEXT DEFAULT '',
    cv_pdf_path TEXT DEFAULT '',
    notes TEXT DEFAULT '',
    discovered_at TEXT DEFAULT (datetime('now')),
    updated_at TEXT DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_target_startups_domain ON target_startups(domain);
CREATE INDEX IF NOT EXISTS idx_target_startups_status ON target_startups(outreach_status, filtered);

CREATE TABLE IF NOT EXISTS startup_seen_articles (
    url TEXT PRIMARY KEY,
    source TEXT DEFAULT '',
    seen_at TEXT DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS mcp_calls (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT DEFAULT (datetime('now')),
    tool TEXT NOT NULL,
    ok INTEGER DEFAULT 1,
    duration_ms INTEGER DEFAULT 0,
    error TEXT DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_mcp_calls_at ON mcp_calls(at);

-- Grafana/Metabase read these directly. Views are recreated each init to stay current.
DROP VIEW IF EXISTS v_new_jobs_by_day;
CREATE VIEW v_new_jobs_by_day AS
    SELECT date(fetched_at) AS day,
           COALESCE(NULLIF(geo_tier,''),'unknown') AS geo_tier,
           COUNT(*) AS n
    FROM jobs GROUP BY day, geo_tier;

DROP VIEW IF EXISTS v_market_by_run;
CREATE VIEW v_market_by_run AS
    SELECT date(ran_at) AS day, COUNT(*) AS runs,
           SUM(new) AS new, SUM(filtered_new) AS filtered_new,
           SUM(new_idf) AS new_idf, SUM(new_major_city) AS new_major_city,
           SUM(new_france) AS new_france,
           SUM(new_remote) AS new_remote, SUM(new_outside) AS new_outside,
           SUM(new_europe_remote) AS new_europe_remote
    FROM fetch_runs GROUP BY day;

DROP VIEW IF EXISTS v_top_companies;
CREATE VIEW v_top_companies AS
    SELECT company, COUNT(*) AS n,
           SUM(CASE WHEN COALESCE(filtered,0)=0 THEN 1 ELSE 0 END) AS n_active
    FROM jobs GROUP BY company ORDER BY n DESC;

DROP VIEW IF EXISTS v_score_seniority_mix;
CREATE VIEW v_score_seniority_mix AS
    SELECT COALESCE(NULLIF(seniority,''),'unknown') AS seniority,
           COUNT(*) AS n, ROUND(AVG(score),1) AS avg_score,
           SUM(CASE WHEN score>=60 THEN 1 ELSE 0 END) AS n_score_60plus,
           SUM(CASE WHEN score>=40 AND score<60 THEN 1 ELSE 0 END) AS n_score_40_59,
           SUM(CASE WHEN score<40 THEN 1 ELSE 0 END) AS n_score_lt40
    FROM jobs GROUP BY seniority;

DROP VIEW IF EXISTS v_fetch_drops;
CREATE VIEW v_fetch_drops AS
    SELECT * FROM fetch_drops ORDER BY occurred_at DESC;

DROP VIEW IF EXISTS v_market_trend;
CREATE VIEW v_market_trend AS
    SELECT snapshot_date AS day, scope, category, total_count,
           total_count - LAG(total_count) OVER (
               PARTITION BY scope, category ORDER BY snapshot_date
           ) AS day_over_day_change
    FROM market_snapshots
    ORDER BY scope, category, snapshot_date;
"""

VIEW_NAMES = ["v_new_jobs_by_day", "v_market_by_run", "v_top_companies", "v_score_seniority_mix",
              "v_market_trend", "v_fetch_drops"]


def get_connection(db_path: Path | None = None) -> sqlite3.Connection:
    db_path = db_path or DB_PATH
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    # timeout=30: several hourly launchd jobs plus the always-on dashboard write
    # concurrently, and the sqlite3 default 5s busy-wait produced real "database
    # is locked" failures. WAL also lets the dashboard read without blocking.
    conn = sqlite3.connect(db_path, timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


MIGRATIONS = {
    "jobs": {
        "llm_score": "INTEGER DEFAULT NULL",
        "llm_verdict": "TEXT DEFAULT ''",
        "llm_reasons": "TEXT DEFAULT ''",
        "seniority": "TEXT DEFAULT ''",
        "min_years": "INTEGER DEFAULT NULL",
        "filtered": "INTEGER DEFAULT 0",
        "filter_reason": "TEXT DEFAULT ''",
        "user_label": "TEXT DEFAULT ''",
        "dismiss_reasons": "TEXT DEFAULT ''",
        "interested_reasons": "TEXT DEFAULT ''",
        "labeled_at": "TEXT DEFAULT ''",
        "description_full": "INTEGER DEFAULT 0",
        "was_filtered": "INTEGER DEFAULT 0",
        "geo_tier": "TEXT DEFAULT ''",
        "last_seen": "TEXT DEFAULT ''",
        "role_category": "TEXT DEFAULT ''",
        "enrich_attempts": "INTEGER DEFAULT 0",
        "apply_url": "TEXT DEFAULT ''",
    },
    "applications": {
        "cover_letter_path": "TEXT DEFAULT ''",
        "test_due_at": "TEXT DEFAULT ''",
    },
    "cv_artifacts": {
        "origin": "TEXT DEFAULT 'ai'",
        "note": "TEXT DEFAULT ''",
        "lang": "TEXT DEFAULT 'en'",
    },
    "fetch_runs": {
        "new_major_city": "INTEGER DEFAULT 0",
        "new_europe_remote": "INTEGER DEFAULT 0",
        "timings": "TEXT DEFAULT ''",
    },
    "source_fetch_state": {
        "cursor": "TEXT DEFAULT ''",
        "done": "INTEGER DEFAULT 0",
    },
    "prep_questions": {
        "answers": "TEXT NOT NULL DEFAULT '[]'",
        "code_spec": "TEXT NOT NULL DEFAULT ''",
    },
    "prep_sessions": {
        "topic": "TEXT NOT NULL DEFAULT ''",
    },
    "prep_attempts": {
        "comment": "TEXT NOT NULL DEFAULT ''",
        "output": "TEXT NOT NULL DEFAULT ''",
    },
    "llm_quota_snapshots": {
        "provider": "TEXT NOT NULL DEFAULT 'claude'",
    },
}


def _migrate(conn: sqlite3.Connection) -> None:
    for table, cols in MIGRATIONS.items():
        existing = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
        for name, decl in cols.items():
            if name not in existing:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
    # Databases created before multi-answer questions have a single "answer" column.
    if "answer" in {r["name"] for r in conn.execute("PRAGMA table_info(prep_questions)")}:
        conn.execute("UPDATE prep_questions SET answers = '[' || answer || ']' "
                     "WHERE answer IS NOT NULL AND answers = '[]'")


def _backfill_geo_tier(conn: sqlite3.Connection) -> None:
    """Populate geo_tier for pre-existing rows (new rows get it at upsert time)."""
    rows = conn.execute("SELECT id, location FROM jobs WHERE COALESCE(geo_tier,'') = ''").fetchall()
    if not rows:
        return
    from . import match
    from .config import load_search_config
    try:
        config = load_search_config()
    except Exception:
        config = {"locations": ["paris", "ile-de-france", "île-de-france"], "allow_remote_france": True}
    for r in rows:
        conn.execute("UPDATE jobs SET geo_tier = ? WHERE id = ?",
                     (match.geo_tier(r["location"], config), r["id"]))


def _backfill_role_category(conn: sqlite3.Connection) -> None:
    """Populate role_category for pre-existing rows (new rows get it at upsert time)."""
    rows = conn.execute(
        "SELECT id, title, description FROM jobs WHERE COALESCE(role_category,'') = ''"
    ).fetchall()
    if not rows:
        return
    from . import match
    from .config import load_search_config
    try:
        config = load_search_config()
    except Exception:
        config = {}
    for r in rows:
        cat = match.classify_role(r["title"], r["description"], config)
        conn.execute("UPDATE jobs SET role_category = ? WHERE id = ?", (cat, r["id"]))


def _backfill_job_events(conn: sqlite3.Connection) -> None:
    """Synthesize job_events for jobs that predate this feature, from currently
    available timestamps only (fetched_at, applications.updated_at, labeled_at).
    Idempotent: only touches job_ids with zero existing job_events rows -- once the
    write-site hooks are live, every job gets at least one row on its next write, so
    "zero rows" can only mean "predates this feature". Safe to call on every startup.

    Known limitation: intermediate status hops aren't reconstructable (updated_at only
    ever held the *latest* transition), so a job now 'applied' that actually passed
    through shortlisted/cv_ready first collapses into one synthetic 'new'->'applied'
    event. Similarly, a currently-unfiltered job that was once filtered but never
    explicitly rescued via 'interested' has no recoverable un-filter timestamp and is
    left alone."""
    rows = conn.execute(
        """SELECT j.id, j.fetched_at, j.filtered, j.was_filtered, j.user_label, j.labeled_at,
                  a.status, a.updated_at
           FROM jobs j JOIN applications a ON a.job_id = j.id
           WHERE NOT EXISTS (SELECT 1 FROM job_events e WHERE e.job_id = j.id)"""
    ).fetchall()
    for r in rows:
        conn.execute(
            "INSERT INTO job_events (job_id, event_type, from_value, to_value, source, occurred_at) "
            "VALUES (?, 'created', '', 'new', 'backfill', ?)", (r["id"], r["fetched_at"]))
        if r["status"] != "new":
            conn.execute(
                "INSERT INTO job_events (job_id, event_type, from_value, to_value, source, occurred_at) "
                "VALUES (?, 'status', 'new', ?, 'backfill', ?)",
                (r["id"], r["status"], r["updated_at"] or r["fetched_at"]))
        if r["filtered"]:
            conn.execute(
                "INSERT INTO job_events (job_id, event_type, from_value, to_value, detail, source, occurred_at) "
                "VALUES (?, 'filtered', '0', '1', 'backfilled: original reason unknown', 'backfill', ?)",
                (r["id"], r["fetched_at"]))
        if r["user_label"]:
            label_time = r["labeled_at"] or r["fetched_at"]
            conn.execute(
                "INSERT INTO job_events (job_id, event_type, from_value, to_value, source, occurred_at) "
                "VALUES (?, 'label', '', ?, 'backfill', ?)", (r["id"], r["user_label"], label_time))
            if r["user_label"] == "interested" and r["was_filtered"] and not r["filtered"]:
                conn.execute(
                    "INSERT INTO job_events (job_id, event_type, from_value, to_value, detail, source, occurred_at) "
                    "VALUES (?, 'filtered', '1', '0', 'backfilled: rescued by interested label', 'backfill', ?)",
                    (r["id"], label_time))


def init_db(db_path: Path | None = None) -> None:
    # executescript() auto-commits per statement, not as one transaction -- two
    # concurrent init_db() calls (every CLI invocation runs this) can interleave
    # DROP/CREATE VIEW pairs and crash, so a cross-process lock serializes this instead.
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    lock_path = DATA_DIR / ".init_db.lock"
    with open(lock_path, "w") as lock_file:
        fcntl.flock(lock_file, fcntl.LOCK_EX)
        try:
            with get_connection(db_path) as conn:
                conn.executescript(SCHEMA)
                _migrate(conn)
                _backfill_geo_tier(conn)
                _backfill_role_category(conn)
                _backfill_job_events(conn)
        finally:
            fcntl.flock(lock_file, fcntl.LOCK_UN)


@contextmanager
def connect(db_path: Path | None = None):
    conn = get_connection(db_path)
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def _normalize(s: str) -> str:
    """Casefold + strip accents/punctuation so the same posting's text compares equal
    across sources even when they render it slightly differently (accents, spacing,
    "Île-de-France" vs "Ile-de-France")."""
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^a-z0-9]+", " ", s.lower()).strip()


def _norm_city(location: str) -> str:
    """Just the city, normalized. Sources format location differently for the same
    posting -- WTTJ: "Paris, Ile-de-France, France", an ATS board: "Paris",
    LinkedIn: "Paris, Île-de-France" -- so only the first comma-separated segment
    is safe to compare.

    HelloWork has no comma -- it appends a trailing department code instead
    ("Paris - 75") and sometimes folds the arrondissement into the city name
    ("Paris 12e - 75"); both need stripping or they never match another source's
    bare "Paris". France Travail puts its department code on the OTHER side
    ("31 - Blagnac", "75 - Paris 1er Arrondissement") -- without stripping that
    leading code, "31 - Blagnac" never matched LinkedIn's bare "Blagnac" for the
    same posting (job #1904 vs #1862). LinkedIn also abbreviates "Saint"/"Sainte"
    ("St.-Denis") where other sources spell it out ("Saint-Denis") -- without
    expanding it, the same posting never matched across sources (job #2273 vs
    #2261)."""
    city = (location or "").split(",")[0]
    city = re.sub(r"^\d{2,3}\s*-\s*", "", city)
    city = re.sub(r"\s*-\s*\d+\s*$", "", city)
    city = re.sub(r"\s+\d+(?:er|e)\s*(?:arrondissement)?\s*$", "", city, flags=re.IGNORECASE)
    city = re.sub(r"\bSte\.?\b", "Sainte", city, flags=re.IGNORECASE)
    city = re.sub(r"\bSt\.?\b", "Saint", city, flags=re.IGNORECASE)
    return _normalize(city)


_TITLE_JUNK_TOKENS = {"h", "f", "m", "w", "d", "nb", "cdi", "cdd", "stage"}


def _strip_title_junk(norm_title: str) -> str:
    """Drop gender/contract boilerplate tokens (H/F, F/M/D, CDI, ...) that inflate or
    deflate a title's apparent difference without carrying any real signal."""
    return " ".join(w for w in norm_title.split() if w not in _TITLE_JUNK_TOKENS)


def _companies_related(a: str, b: str) -> bool:
    """True if one normalized company name contains the other, but they aren't
    identical -- catches a parent/subsidiary naming drift across sources (e.g.
    HelloWork's "Ubisoft" vs LinkedIn's "Ubisoft Paris Studio" for the same posting).
    Deliberately excludes an exact match: at the exact same employer, a near-identical
    title is far more often two genuinely different open roles (different squad,
    seniority level, or specialization) than a stray duplicate -- title-similarity
    ratios for those two cases overlap too heavily (tested against this DB's real
    data) to separate with a threshold, so the company axis has to do the work here."""
    na, nb = _normalize(a), _normalize(b)
    if na == nb or len(na) < 4 or len(nb) < 4:
        return False
    return na in nb or nb in na


def _company_aliases() -> dict[str, str]:
    """Normalized alias -> canonical company name, from search.yaml's company_aliases."""
    from .config import load_search_config
    try:
        listed = load_search_config().get("company_aliases") or {}
    except Exception:
        return {}
    return {_normalize(alias): canonical for canonical, names in listed.items() for alias in names}


def _company_placeholders() -> set[str]:
    """Normalized company names that stand for "unknown" (a board's own name, "not given", empty):
    jobs under them are different employers and never count as the same company."""
    from .config import load_search_config
    try:
        listed = load_search_config().get("company_placeholders") or []
    except Exception:
        listed = []
    return {_normalize(n) for n in listed} | {""}


def _related_company_keys(keys: set[str]) -> list[tuple[str, str]]:
    """(short, long) pairs of normalized company names where the short one (4+ characters) sits
    inside the long one, found through an index of 4-character pieces instead of comparing
    every name with every other."""
    grams: dict[str, set[str]] = defaultdict(set)
    for k in keys:
        for i in range(len(k) - 3):
            grams[k[i:i + 4]].add(k)
    return [(short, long_) for short in keys if len(short) >= 4
            for long_ in grams.get(short[:4], ()) if long_ != short and short in long_]


def find_possible_duplicates(conn: sqlite3.Connection, title_ratio: float = 0.80,
                             with_overlap: bool = False) -> list[dict]:
    """Non-destructive 'maybe the same posting' detector: same city + near-identical
    title, gated differently depending on whether the two companies are identical
    or merely related:
    - Related-but-different company (e.g. HelloWork's "Ubisoft" vs LinkedIn's
      "Ubisoft Paris Studio"): requires a fuzzy title ratio >= title_ratio.
    - Identical company: a fuzzy ratio is unsafe here -- a near-identical title is
      more often two genuinely different roles at the same employer than a
      duplicate (real false positives measured at ratio 0.80-0.955, e.g.
      Doctrine's "Squad Scribe" vs "Squad Distribute"). Requires an EXACT match
      on the de-junked title instead.

    A content-overlap signal (description word-shingle Jaccard) was tried and
    rejected: companies reuse one JD template across genuinely distinct openings
    often enough that no threshold tells that apart from a real duplicate (see
    git history).

    One more rule, only with `with_overlap` (it reads every description, a few seconds, so the
    dashboard leaves it off), for the same company in any city or under any title: descriptions
    that overlap by at least dupes.CANDIDATE_OVERLAP. That is how one opening listed once per
    city, or under a reworded title, is found; the LLM (or, for identical text, the overlap
    alone) then decides. Each pair carries its description `overlap` (0.0 when unmeasured).

    Companies listed under search.yaml's company_placeholders ("not given", a job board's own
    name, empty) are never treated as one employer.

    Candidates are found through lookups, not by comparing every job with every other, so the
    cost grows about linearly with the number of jobs. With `with_overlap` each pair also
    carries what dupes.rule_verdict needs: `via_title` (found by the title rules, not only by
    text overlap), `same_title` and `title_ratio`.

    Surfaces candidates for a human to judge, never auto-merges. Uses only
    difflib -- no embeddings needed at this scale."""
    columns = "id, company, title, location" + (", description" if with_overlap else "")
    rows = conn.execute(f"SELECT {columns} FROM jobs").fetchall()
    aliases = _company_aliases()
    placeholders = _company_placeholders()
    at: dict[tuple[str, str], list[tuple[int, str]]] = defaultdict(list)   # (city, company) -> [(id, title)]
    cities_of: dict[str, set[str]] = defaultdict(set)
    by_company: dict[str, list[int]] = defaultdict(list)
    titles: dict[int, str] = {}
    for r in rows:
        title = _strip_title_junk(_normalize(r["title"]))
        company = _normalize(aliases.get(_normalize(r["company"]), r["company"]))
        if company in placeholders:
            continue
        titles[r["id"]] = title
        if title:
            city = _norm_city(r["location"])
            at[(city, company)].append((r["id"], title))
            cities_of[company].add(city)
        if with_overlap and len(company) >= 3 and len((r["description"] or "").strip()) >= dupes.MIN_CHARS:
            by_company[company].append(r["id"])

    texts = {r["id"]: r["description"] for r in rows} if with_overlap else {}
    shingled: dict[int, frozenset] = {}

    def overlap(a: int, b: int) -> float:
        for i in (a, b):
            if i not in shingled:
                shingled[i] = dupes.shingles(texts[i])
        return dupes.overlap(shingled[a], shingled[b])

    pairs, seen = [], set()

    def add(a: int, b: int, via_title: bool) -> None:
        key = (min(a, b), max(a, b))
        if key in seen:
            return
        seen.add(key)
        pair = {"a": a, "b": b, "overlap": 0.0}
        if with_overlap:
            ta, tb = titles.get(key[0], ""), titles.get(key[1], "")
            pair.update(overlap=overlap(a, b), via_title=via_title, same_title=bool(ta) and ta == tb,
                        title_ratio=SequenceMatcher(None, ta, tb).ratio())
        pairs.append(pair)

    # Same employer, same city: only an exact (de-junked) title counts.
    for jobs in at.values():
        by_title: dict[str, list[int]] = defaultdict(list)
        for job_id, title in jobs:
            by_title[title].append(job_id)
        for ids in by_title.values():
            for i, a in enumerate(ids):
                for b in ids[i + 1:]:
                    add(a, b, via_title=True)

    # Parent / subsidiary names in the same city: a near-identical title counts.
    for short, long_ in _related_company_keys(set(cities_of)):
        for city in cities_of[short] & cities_of[long_]:
            for id_a, ta in at[(city, short)]:
                for id_b, tb in at[(city, long_)]:
                    # the ratio depends on argument order: the lower id goes first
                    first, second = (ta, tb) if id_a < id_b else (tb, ta)
                    if SequenceMatcher(None, first, second).ratio() >= title_ratio:
                        add(id_a, id_b, via_title=True)

    if with_overlap:
        for ids in by_company.values():
            for i, a in enumerate(ids):
                for b in ids[i + 1:]:
                    if overlap(a, b) >= dupes.CANDIDATE_OVERLAP:
                        add(a, b, via_title=False)
    return pairs


def possible_duplicates_map(conn: sqlite3.Connection) -> dict[int, list[int]]:
    """job_id -> ids of its likely duplicates, both directions, for O(1) template lookup: the
    cheap heuristic pairs plus every pair the checks (LLM or identical text) called the same."""
    pairs = {(min(p["a"], p["b"]), max(p["a"], p["b"])) for p in find_possible_duplicates(conn)}
    pairs |= {(r["job_id_a"], r["job_id_b"]) for r in
              conn.execute("SELECT job_id_a, job_id_b FROM duplicate_checks WHERE verdict = 'same'")}
    m: dict[int, list[int]] = defaultdict(list)
    for a, b in pairs:
        m[a].append(b)
        m[b].append(a)
    return dict(m)


def _find_content_match(conn: sqlite3.Connection, job: Job) -> sqlite3.Row | None:
    """Cross-source dedup: matches on normalized company + title + city, since different
    platforms give the same real posting different URLs/IDs. First filters to same-company
    rows in SQL (cheap), then compares title/city on just that shortlist in Python, where
    normalization can also fold out accents."""
    norm_title = _normalize(job.title)
    norm_city = _norm_city(job.location)
    candidates = conn.execute(
        "SELECT id, title, location FROM jobs WHERE LOWER(company) = LOWER(?)",
        (job.company,),
    ).fetchall()
    for c in candidates:
        if _normalize(c["title"]) == norm_title and _norm_city(c["location"]) == norm_city:
            return c
    return None


def _log_event(conn: sqlite3.Connection, job_id: int, event_type: str,
                from_value, to_value, detail: str = "", source: str = "live") -> None:
    """Record one job_events row. Skips true no-op transitions (old == new) so a
    write site that re-asserts the same value never pollutes the timeline."""
    from_s = "" if from_value is None else str(from_value)
    to_s = "" if to_value is None else str(to_value)
    if from_s == to_s:
        return
    conn.execute(
        "INSERT INTO job_events (job_id, event_type, from_value, to_value, detail, source) "
        "VALUES (?,?,?,?,?,?)",
        (job_id, event_type, from_s, to_s, detail, source),
    )


def upsert_job(conn: sqlite3.Connection, job: Job, score: int, reasons: str, *,
               filtered: bool = False, filter_reason: str = "",
               seniority: str = "", min_years: int | None = None,
               geo_tier: str = "", role_category: str = "") -> tuple[int, bool]:
    """Insert a job if new, else refresh it. Returns (job_id, is_new).

    Matches on (source, external_id), then exact url, then cross-source content
    match (company+title+location) -- so the same posting from WTTJ/an ATS/LinkedIn
    collapses to one row. Once description_full=1, score/reasons/filtered/seniority/
    geo_tier/role_category are frozen: a routine re-fetch only has the thinner
    search-result listing and must not overwrite fields refined from the full JD.
    url is backfilled if missing but never overwritten once set."""
    row = conn.execute(
        "SELECT id FROM jobs WHERE source = ? AND external_id = ?",
        (job.source, job.external_id),
    ).fetchone()
    if not row and job.url:
        row = conn.execute(
            "SELECT id FROM jobs WHERE url = ? AND url != ''", (job.url,)
        ).fetchone()
    if not row:
        row = _find_content_match(conn, job)
    if row:
        old = conn.execute(
            "SELECT filtered FROM jobs WHERE id = ?", (row["id"],)
        ).fetchone()
        conn.execute(
            """UPDATE jobs SET
               score = CASE WHEN description_full THEN score ELSE ? END,
               match_reasons = CASE WHEN description_full THEN match_reasons ELSE ? END,
               filtered = CASE WHEN description_full THEN filtered ELSE ? END,
               filter_reason = CASE WHEN description_full THEN filter_reason ELSE ? END,
               seniority = CASE WHEN description_full THEN seniority ELSE ? END,
               min_years = CASE WHEN description_full THEN min_years ELSE ? END,
               geo_tier = CASE WHEN description_full THEN geo_tier ELSE ? END,
               role_category = CASE WHEN description_full THEN role_category ELSE ? END,
               last_seen = datetime('now'),
               url = CASE WHEN COALESCE(url, '') = '' THEN ? ELSE url END,
               was_filtered = CASE WHEN ? THEN 1 ELSE was_filtered END WHERE id = ?""",
            (score, reasons, int(filtered), filter_reason, seniority, min_years, geo_tier,
             role_category, job.url, int(filtered), row["id"]),
        )
        # Log the stored value: a job with its full description keeps its filter state.
        new = conn.execute("SELECT filtered FROM jobs WHERE id = ?", (row["id"],)).fetchone()
        _log_event(conn, row["id"], "filtered", old["filtered"] if old else 0,
                   new["filtered"] if new else int(filtered), detail=filter_reason)
        return row["id"], False

    cur = conn.execute(
        """INSERT INTO jobs
           (source, external_id, title, company, location, language, url,
            description, contract_type, posted_at, score, match_reasons,
            filtered, filter_reason, seniority, min_years, description_full, was_filtered,
            geo_tier, role_category, last_seen)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,datetime('now'))""",
        (
            job.source, job.external_id, job.title, job.company, job.location,
            job.language, job.url, job.description, job.contract_type,
            job.posted_at, score, reasons,
            int(filtered), filter_reason, seniority, min_years,
            int(len(job.description or "") > 200), int(filtered), geo_tier, role_category,
        ),
    )
    job_id = cur.lastrowid
    conn.execute("INSERT INTO applications (job_id, status) VALUES (?, 'new')", (job_id,))
    _log_event(conn, job_id, "created", "", "new")
    return job_id, True


def add_fetch_run(conn: sqlite3.Connection, stats: dict) -> int:
    """Persist one fetch run's aggregate counts (the market time-series)."""
    import json
    cur = conn.execute(
        """INSERT INTO fetch_runs
           (fetched, kept, new, filtered_new, by_source,
            new_idf, new_major_city, new_france, new_remote, new_outside, new_europe_remote,
            timings)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            stats.get("fetched", 0), stats.get("kept", 0), stats.get("new", 0),
            stats.get("filtered_new", 0), json.dumps(stats.get("new_by_source", {})),
            stats.get("new_idf", 0), stats.get("new_major_city", 0), stats.get("new_france", 0),
            stats.get("new_remote", 0), stats.get("new_outside", 0),
            stats.get("new_europe_remote", 0),
            json.dumps(stats.get("timings", {})),
        ),
    )
    return cur.lastrowid


def record_market_snapshot(conn: sqlite3.Connection, scope: str, category: str,
                           total_count: int) -> None:
    """Upsert today's open-postings count for one (scope, category) -- safe to
    call more than once the same day (e.g. a retried run), never creates a
    duplicate row."""
    conn.execute(
        """INSERT INTO market_snapshots (snapshot_date, scope, category, total_count)
           VALUES (date('now'), ?, ?, ?)
           ON CONFLICT(snapshot_date, scope, category)
           DO UPDATE SET total_count = excluded.total_count, fetched_at = datetime('now')""",
        (scope, category, total_count),
    )


SORT_ORDERS = {
    # Once the LLM judge has an opinion, it's a more informed signal than the rule-based
    # keyword score (which can't see company type, domain fit, or hard disqualifiers) --
    # let it take over ranking. Unjudged jobs fall back to the rule score, all we have.
    "score": "COALESCE(j.llm_score, j.score) DESC, j.score DESC, j.fetched_at DESC",
    "fetched_at": "j.fetched_at DESC, j.score DESC",
}


def list_jobs(conn: sqlite3.Connection, status: str | None = None, min_score: int = 0,
              filtered: int | None = 0, dismissed: bool | None = False,
              interested: bool | None = None,
              staleness_days: int = 14, exclude_statuses: tuple = (),
              sort: str = "score", q: str | None = None) -> list[sqlite3.Row]:
    """filtered=0 (default) shows the main list, filtered=1 the auto-hidden bucket,
    filtered=None shows both. dismissed=False (default) hides jobs you rejected,
    dismissed=True shows only those, dismissed=None ignores the label. interested
    mirrors dismissed but for the 'interested' label (default None: ignore it).
    exclude_statuses hides those statuses unless `status` names one of them.
    sort picks an entry from SORT_ORDERS ("score" or "fetched_at"), falling back to score.
    q is a free-text substring search over company/title/location -- callers that want
    a job found regardless of its bucket should pass filtered=None, dismissed=None,
    interested=None, exclude_statuses=() alongside it.
    Adds computed `is_stale` / `days_since_seen` (relative to the latest fetch run)."""
    sql = """
        SELECT j.*, a.status, a.notes, a.submitted_url, a.cover_letter_path, a.test_due_at, a.updated_at,
               (SELECT pdf_path FROM cv_artifacts c WHERE c.job_id = j.id AND c.pdf_path != ''
                ORDER BY c.generated_at DESC, c.id DESC LIMIT 1) AS cv_pdf,
               (SELECT origin FROM cv_artifacts c WHERE c.job_id = j.id AND c.pdf_path != ''
                ORDER BY c.generated_at DESC, c.id DESC LIMIT 1) AS cv_origin,
               (SELECT lang FROM cv_artifacts c WHERE c.job_id = j.id AND c.pdf_path != ''
                ORDER BY c.generated_at DESC, c.id DESC LIMIT 1) AS cv_lang,
               (SELECT base_version FROM cv_artifacts c WHERE c.job_id = j.id AND c.pdf_path != ''
                ORDER BY c.generated_at DESC, c.id DESC LIMIT 1) AS cv_base,
               (SELECT generated_at FROM cv_artifacts c WHERE c.job_id = j.id AND c.pdf_path != ''
                ORDER BY c.generated_at DESC, c.id DESC LIMIT 1) AS cv_generated_at,
               (SELECT note FROM cv_artifacts c WHERE c.job_id = j.id
                ORDER BY c.generated_at DESC, c.id DESC LIMIT 1) AS cv_note,
               (SELECT c.pdf_path = '' FROM cv_artifacts c WHERE c.job_id = j.id
                ORDER BY c.generated_at DESC, c.id DESC LIMIT 1) AS cv_latest_failed,
               (SELECT COUNT(*) FROM cv_artifacts c WHERE c.job_id = j.id) AS cv_versions,
               (SELECT GROUP_CONCAT(to_value || ' (' || substr(occurred_at, 1, 10) || ')', ' -> ')
                FROM job_events e WHERE e.job_id = j.id AND e.event_type IN ('created', 'status')
                ORDER BY e.occurred_at, e.id) AS status_timeline,
               CAST(julianday((SELECT MAX(ran_at) FROM fetch_runs))
                    - julianday(NULLIF(j.last_seen, '')) AS INTEGER) AS days_since_seen,
               CASE WHEN COALESCE(j.last_seen, '') <> ''
                     AND (julianday((SELECT MAX(ran_at) FROM fetch_runs))
                          - julianday(j.last_seen)) > ?
                    THEN 1 ELSE 0 END AS is_stale
        FROM jobs j JOIN applications a ON a.job_id = j.id
        WHERE j.score >= ?
    """
    params: list = [staleness_days, min_score]
    if filtered is not None:
        sql += " AND COALESCE(j.filtered, 0) = ?"
        params.append(filtered)
    if dismissed is True:
        sql += " AND COALESCE(j.user_label, '') = 'dismissed'"
    elif dismissed is False:
        sql += " AND COALESCE(j.user_label, '') != 'dismissed'"
    if interested is True:
        sql += " AND COALESCE(j.user_label, '') = 'interested'"
    elif interested is False:
        sql += " AND COALESCE(j.user_label, '') != 'interested'"
    if status:
        sql += f" AND a.status = ? AND NOT {_HIDDEN_OPEN_COPY}"
        params.append(status)
    elif exclude_statuses:
        marks = ",".join("?" for _ in exclude_statuses)
        sql += f" AND a.status NOT IN ({marks})"
        params.extend(exclude_statuses)
    if q:
        sql += " AND (LOWER(j.company) LIKE ? OR LOWER(j.title) LIKE ? OR LOWER(j.location) LIKE ?)"
        like = f"%{q.lower()}%"
        params.extend([like, like, like])
    sql += " ORDER BY " + SORT_ORDERS.get(sort, SORT_ORDERS["score"])
    return conn.execute(sql, params).fetchall()


def jobs_by_id_needing_enrichment(conn: sqlite3.Connection, job_ids: list[int]) -> list[sqlite3.Row]:
    """Given a specific set of job ids (e.g. one run's freshly-inserted postings), those
    still lacking a real description -- independent of engagement. Backs the local JD
    corpus for every new posting, not just ones you've acted on."""
    if not job_ids:
        return []
    marks = ",".join("?" for _ in job_ids)
    return conn.execute(
        f"SELECT id, source, external_id, url FROM jobs "
        f"WHERE id IN ({marks}) AND COALESCE(description_full, 0) = 0",
        job_ids,
    ).fetchall()


def jobs_pending_enrichment_any(conn: sqlite3.Connection, limit: int = 10) -> list[sqlite3.Row]:
    """Any job (regardless of engagement) still lacking a real description --
    a backlog-wide retry for enrichment that failed at fetch time, unlike
    jobs_needing_enrichment (gated to engaged jobs only). Skips filtered/
    dismissed jobs, and jobs that have already failed MAX_ENRICH_ATTEMPTS times
    (see its docstring), since there's no point enriching those. Oldest first."""
    return conn.execute(
        """SELECT id, source, external_id, url FROM jobs
           WHERE COALESCE(description_full, 0) = 0
             AND COALESCE(filtered, 0) = 0
             AND COALESCE(user_label, '') != 'dismissed'
             AND COALESCE(enrich_attempts, 0) < ?
           ORDER BY fetched_at ASC
           LIMIT ?""",
        (MAX_ENRICH_ATTEMPTS, limit),
    ).fetchall()


def bump_enrich_attempts(conn: sqlite3.Connection, job_id: int) -> None:
    """Record one failed enrichment attempt -- see MAX_ENRICH_ATTEMPTS."""
    conn.execute(
        "UPDATE jobs SET enrich_attempts = COALESCE(enrich_attempts, 0) + 1 WHERE id = ?",
        (job_id,),
    )


def jobs_with_full_description(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """Every job that already has a full description stored -- used to backfill
    the local JD text files for jobs enriched before jd_store existed."""
    return conn.execute(
        "SELECT id, source, external_id, title, company, url, description FROM jobs "
        "WHERE COALESCE(description_full, 0) = 1"
    ).fetchall()


def update_screening(conn: sqlite3.Connection, job_id: int, score: int, reasons: str, *,
                     filtered: bool, filter_reason: str, seniority: str,
                     min_years: int | None, role_category: str = "") -> None:
    """Refresh score/screening after enrichment adds real JD content -- a job scored on
    title alone (LinkedIn cards, thin WTTJ profiles) becomes content-aware once the
    description lands, which can also flip its filtered bucket (e.g. a '5+ years'
    requirement only visible in the body) or its role category (e.g. a generic "ML
    Engineer" title that's actually NLP-focused per the body)."""
    old = conn.execute("SELECT filtered FROM jobs WHERE id = ?", (job_id,)).fetchone()
    conn.execute(
        """UPDATE jobs SET score = ?, match_reasons = ?, filtered = ?, filter_reason = ?,
           seniority = ?, min_years = ?, role_category = ?,
           was_filtered = CASE WHEN ? THEN 1 ELSE was_filtered END WHERE id = ?""",
        (score, reasons, int(filtered), filter_reason, seniority, min_years, role_category,
         int(filtered), job_id),
    )
    _log_event(conn, job_id, "filtered", old["filtered"] if old else 0, int(filtered),
               detail=filter_reason)


def set_filtered(conn: sqlite3.Connection, job_id: int, filtered: bool, reason: str = "") -> None:
    old = conn.execute("SELECT filtered FROM jobs WHERE id = ?", (job_id,)).fetchone()
    conn.execute(
        "UPDATE jobs SET filtered = ?, filter_reason = ? WHERE id = ?",
        (int(filtered), reason, job_id),
    )
    _log_event(conn, job_id, "filtered", old["filtered"] if old else 0, int(filtered), detail=reason)


def set_seniority(conn: sqlite3.Connection, job_id: int, seniority: str, min_years: int | None) -> None:
    conn.execute(
        "UPDATE jobs SET seniority = ?, min_years = ? WHERE id = ?",
        (seniority, min_years, job_id),
    )


def filtered_count(conn: sqlite3.Connection) -> int:
    return conn.execute(
        "SELECT COUNT(*) FROM jobs WHERE COALESCE(filtered, 0) = 1 "
        "AND COALESCE(user_label, '') != 'dismissed'"
    ).fetchone()[0]


FEEDBACK_LABELS = ("interested", "dismissed", "")
# Fixed vocabulary so Phase-4 learning can aggregate reasons deterministically.
DISMISS_REASONS = ["too_senior", "wrong_domain", "location", "contract", "company",
                   "stack_mismatch", "seniority_ok_but_weak", "other"]


def set_feedback(conn: sqlite3.Connection, job_id: int, label: str, reasons: str = "") -> None:
    """Record your explicit judgment. Marking a job 'interested' also rescues it from
    the auto-Filtered bucket (an explicit positive overrides the heuristic)."""
    if label not in FEEDBACK_LABELS:
        raise ValueError(f"unknown feedback label: {label}")
    old = conn.execute("SELECT user_label, filtered FROM jobs WHERE id = ?", (job_id,)).fetchone()
    old_label = (old["user_label"] or "") if old else ""
    old_filtered = (old["filtered"] if old else 0) or 0
    if label == "dismissed":
        conn.execute(
            "UPDATE jobs SET user_label = 'dismissed', dismiss_reasons = ?, "
            "interested_reasons = '', labeled_at = datetime('now') WHERE id = ?",
            (reasons, job_id),
        )
        _log_event(conn, job_id, "label", old_label, "dismissed", detail=reasons)
    elif label == "interested":
        conn.execute(
            "UPDATE jobs SET user_label = 'interested', dismiss_reasons = '', "
            "interested_reasons = ?, filtered = 0, filter_reason = '', "
            "labeled_at = datetime('now') WHERE id = ?",
            (reasons, job_id),
        )
        _log_event(conn, job_id, "label", old_label, "interested", detail=reasons)
        _log_event(conn, job_id, "filtered", old_filtered, 0, detail="rescued by interested label")
    else:
        conn.execute(
            "UPDATE jobs SET user_label = '', dismiss_reasons = '', "
            "interested_reasons = '', labeled_at = '' WHERE id = ?",
            (job_id,),
        )
        _log_event(conn, job_id, "label", old_label, "")


def dismissed_count(conn: sqlite3.Connection) -> int:
    return conn.execute(
        "SELECT COUNT(*) FROM jobs WHERE COALESCE(user_label, '') = 'dismissed'"
    ).fetchone()[0]


def interested_count(conn: sqlite3.Connection) -> int:
    return conn.execute(
        "SELECT COUNT(*) FROM jobs WHERE COALESCE(user_label, '') = 'interested'"
    ).fetchone()[0]


def last_fetch_at(conn: sqlite3.Connection) -> str | None:
    """UTC timestamp string of the most recent fetch_runs row, or None if never run."""
    return conn.execute("SELECT MAX(ran_at) FROM fetch_runs").fetchone()[0]


def stale_count(conn: sqlite3.Connection, staleness_days: int = 14) -> int:
    """Jobs not seen in `staleness_days` relative to the latest fetch run (likely delisted)."""
    return conn.execute(
        "SELECT COUNT(*) FROM jobs WHERE COALESCE(last_seen, '') <> '' "
        "AND (julianday((SELECT MAX(ran_at) FROM fetch_runs)) - julianday(last_seen)) > ?",
        (staleness_days,),
    ).fetchone()[0]


def review_count(conn: sqlite3.Connection) -> int:
    """Jobs whose newest CV carries a note: it failed, fell back or needs a look (a
    wrong language, a summary that fell back to its fixed text, a sparse page...)."""
    return conn.execute(
        """SELECT COUNT(*) FROM jobs j WHERE COALESCE(
               (SELECT c.note FROM cv_artifacts c WHERE c.job_id = j.id
                ORDER BY c.generated_at DESC, c.id DESC LIMIT 1), '') <> ''"""
    ).fetchone()[0]


def stuck_enrichment_count(conn: sqlite3.Connection) -> int:
    """Jobs that exhausted every enrichment retry (see MAX_ENRICH_ATTEMPTS) and still
    have no real JD text -- permanently un-enrichable (delisted, or a JS-rendered
    career page a static fetch can't read), distinct from the much larger set that
    just hasn't been attempted yet."""
    return conn.execute(
        "SELECT COUNT(*) FROM jobs WHERE COALESCE(description_full, 0) = 0 "
        "AND COALESCE(enrich_attempts, 0) >= ?",
        (MAX_ENRICH_ATTEMPTS,),
    ).fetchone()[0]


def labeled_jobs(conn: sqlite3.Connection, label: str) -> list[sqlite3.Row]:
    """All jobs carrying an explicit label ('interested' or 'dismissed'), for learning."""
    return conn.execute(
        "SELECT * FROM jobs WHERE COALESCE(user_label, '') = ? ORDER BY labeled_at DESC",
        (label,),
    ).fetchall()


# Statuses that count as "you engaged with this job" for lazy enrichment.
_ENGAGED_STATUSES = ("shortlisted", "cv_ready", "applied", "responded", "test", "interview", "offer")


def set_description(conn: sqlite3.Connection, job_id: int, text: str) -> None:
    conn.execute(
        "UPDATE jobs SET description = ?, description_full = 1 WHERE id = ?",
        (text, job_id),
    )


def set_language(conn: sqlite3.Connection, job_id: int, language: str) -> None:
    conn.execute("UPDATE jobs SET language = ? WHERE id = ?", (language, job_id))


def jobs_needing_enrichment(conn: sqlite3.Connection, limit: int = 20) -> list[sqlite3.Row]:
    """Engaged jobs (interested, or moved past 'new') whose description is not yet
    full, excluding ones that already failed MAX_ENRICH_ATTEMPTS times."""
    marks = ",".join("?" for _ in _ENGAGED_STATUSES)
    return conn.execute(
        f"""SELECT j.id, j.source, j.external_id, j.url FROM jobs j
            JOIN applications a ON a.job_id = j.id
            WHERE COALESCE(j.description_full, 0) = 0
              AND COALESCE(j.enrich_attempts, 0) < ?
              AND (COALESCE(j.user_label, '') = 'interested' OR a.status IN ({marks}))
            ORDER BY j.labeled_at DESC, j.fetched_at DESC
            LIMIT ?""",
        (MAX_ENRICH_ATTEMPTS, *_ENGAGED_STATUSES, limit),
    ).fetchall()


def get_job(conn: sqlite3.Connection, job_id: int) -> sqlite3.Row | None:
    return conn.execute(
        """SELECT j.*, a.status, a.notes, a.submitted_url, a.test_due_at
           FROM jobs j JOIN applications a ON a.job_id = j.id WHERE j.id = ?""",
        (job_id,),
    ).fetchone()


def update_status(conn: sqlite3.Connection, job_id: int, status: str) -> None:
    if status not in STATUSES:
        raise ValueError(f"unknown status: {status}")
    old = conn.execute("SELECT status FROM applications WHERE job_id = ?", (job_id,)).fetchone()
    conn.execute(
        "UPDATE applications SET status = ?, updated_at = datetime('now') WHERE job_id = ?",
        (status, job_id),
    )
    _log_event(conn, job_id, "status", old["status"] if old else "", status)


def set_test_due(conn: sqlite3.Connection, job_id: int, due_at: str) -> None:
    """Set or clear the assessment deadline (YYYY-MM-DD) for a job."""
    conn.execute(
        "UPDATE applications SET test_due_at = ?, updated_at = datetime('now') WHERE job_id = ?",
        ((due_at or "").strip(), job_id),
    )


def set_apply_url(conn: sqlite3.Connection, job_id: int, apply_url: str) -> None:
    conn.execute("UPDATE jobs SET apply_url = ? WHERE id = ?", ((apply_url or "").strip(), job_id))


def upcoming_tests(conn: sqlite3.Connection) -> list[dict]:
    """All jobs currently in 'test' status, ordered by soonest deadline first."""
    rows = conn.execute(
        """SELECT j.id, j.company, j.title, j.url, a.notes,
                  COALESCE(a.test_due_at, '') AS test_due_at,
                  CASE WHEN COALESCE(a.test_due_at, '') <> ''
                       THEN CAST(julianday(a.test_due_at) - julianday(date('now')) AS INTEGER)
                       ELSE NULL END AS days_left
           FROM jobs j JOIN applications a ON a.job_id = j.id
           WHERE a.status = 'test'
           ORDER BY (COALESCE(a.test_due_at, '') = '') ASC, a.test_due_at ASC, j.id DESC"""
    ).fetchall()
    return [dict(r) for r in rows]


def mark_cv_ready(conn: sqlite3.Connection, job_id: int) -> None:
    """A job becomes cv_ready once it has a CV, but only from the early statuses: a
    re-tailor of an applied/rejected/unavailable job must not move it back."""
    row = conn.execute("SELECT status FROM applications WHERE job_id = ?", (job_id,)).fetchone()
    if row and row["status"] in ("new", "shortlisted"):
        update_status(conn, job_id, "cv_ready")


def job_from_row(row: sqlite3.Row) -> Job:
    """Reconstruct a Job from a stored row. The nullable TEXT columns are
    coalesced to "" -- Job's fields are non-optional strings, but a handful of
    old HelloWork-sourced rows have a genuine NULL description in the DB (a
    stale-data issue, not a live code path -- current hellowork.py never sets
    it), which would otherwise crash pydantic validation here."""
    return Job(
        source=row["source"], external_id=row["external_id"], title=row["title"],
        company=row["company"], location=row["location"] or "", language=row["language"] or "",
        url=row["url"] or "", description=row["description"] or "",
        contract_type=row["contract_type"] or "", posted_at=row["posted_at"] or "",
    )


def add_cv_artifact(conn: sqlite3.Connection, job_id: int, tex_path: str,
                    pdf_path: str, base_version: str = "", origin: str = "ai",
                    note: str = "", lang: str = "en") -> int:
    """Append a CV artifact (append-only; latest-by-generated_at is the active one).
    origin: 'ai' (auto-tailored) | 'revised' (human-uploaded) | 'base'.
    note: why the CV failed to compile or needs review; '' when it's fine.
    lang: 'en' or 'fr', the language the CV was written in."""
    cur = conn.execute(
        "INSERT INTO cv_artifacts (job_id, tex_path, pdf_path, base_version, origin, note, lang) "
        "VALUES (?,?,?,?,?,?,?)",
        (job_id, tex_path, pdf_path, base_version, origin, note, lang),
    )
    return cur.lastrowid


def list_cv_artifacts(conn: sqlite3.Connection, job_id: int) -> list[sqlite3.Row]:
    """All CV versions for a job, newest first."""
    return conn.execute(
        "SELECT * FROM cv_artifacts WHERE job_id = ? ORDER BY generated_at DESC, id DESC",
        (job_id,),
    ).fetchall()


_NEWEST_ARTIFACT_IS_FALLBACK = """(SELECT c.note FROM cv_artifacts c WHERE c.job_id = j.id
        ORDER BY c.generated_at DESC, c.id DESC LIMIT 1) LIKE ? || '%'"""


def needs_tailoring(conn: sqlite3.Connection, job_id: int) -> bool:
    """No CV artifact yet, or the newest one is a keyword-fallback CV (see CV_FALLBACK_NOTE)."""
    row = conn.execute(
        "SELECT note FROM cv_artifacts WHERE job_id = ? ORDER BY generated_at DESC, id DESC LIMIT 1",
        (job_id,),
    ).fetchone()
    return row is None or (row["note"] or "").startswith(CV_FALLBACK_NOTE)


def jobs_ready_for_auto_tailor(conn: sqlite3.Connection, limit: int = 10) -> list[sqlite3.Row]:
    """Backlog-wide: jobs the LLM judge rated strong/good/stretch that don't
    have a CV artifact yet (or whose newest one is a keyword-fallback CV, to be
    upgraded once the LLM is back). Unlike daily_run's inline auto-tailor gate (scoped
    to that run's freshly-judged jobs only), this sweeps every qualifying job
    ever judged, so one that missed a prior cutoff isn't stuck forever.
    Excludes filtered (e.g. manually flagged as a cross-board duplicate) and
    dismissed jobs -- absence of a cv_artifacts row isn't enough on its own,
    since deleting one (e.g. cleaning up a duplicate's wasted CV) would
    otherwise make the job look untailored again and resurrect it.
    Strongest fit first, in case the backlog exceeds the batch size."""
    return conn.execute(
        """SELECT id FROM jobs j
           WHERE llm_verdict IN ('strong', 'good', 'stretch')
             AND COALESCE(j.filtered, 0) = 0
             AND COALESCE(j.user_label, '') != 'dismissed'
             AND (NOT EXISTS (SELECT 1 FROM cv_artifacts c WHERE c.job_id = j.id)
                  OR """ + _NEWEST_ARTIFACT_IS_FALLBACK + """)
           ORDER BY llm_score DESC
           LIMIT ?""",
        (CV_FALLBACK_NOTE, limit),
    ).fetchall()


def set_llm_filter(conn: sqlite3.Connection, job_id: int, filter_reason: str) -> None:
    """Auto-hide a job into the Filtered bucket on a weak LLM verdict, without touching
    its rule-based score/reasons. Appends to any existing filter_reason rather than
    clobbering it, in case a rule-based reason is already there."""
    row = conn.execute("SELECT filter_reason, filtered FROM jobs WHERE id = ?", (job_id,)).fetchone()
    existing = (row["filter_reason"] or "").strip() if row else ""
    old_filtered = (row["filtered"] if row else 0) or 0
    combined = f"{existing}; {filter_reason}" if existing else filter_reason
    conn.execute(
        "UPDATE jobs SET filtered = 1, filter_reason = ? WHERE id = ?",
        (combined, job_id),
    )
    _log_event(conn, job_id, "filtered", old_filtered, 1, detail=filter_reason)


def set_llm_judgment(conn: sqlite3.Connection, job_id: int, score: int,
                     verdict: str, reasons: str) -> None:
    conn.execute(
        "UPDATE jobs SET llm_score = ?, llm_verdict = ?, llm_reasons = ? WHERE id = ?",
        (score, verdict, reasons, job_id),
    )


def set_cover_letter(conn: sqlite3.Connection, job_id: int, path: str) -> None:
    conn.execute(
        "UPDATE applications SET cover_letter_path = ? WHERE job_id = ?",
        (path, job_id),
    )


RULE_KINDS = ("negative_kw", "company_block")


def add_rule(conn: sqlite3.Connection, kind: str, value: str, source: str = "learned",
             weight: int = 15, evidence: str = "", active: int = 0) -> bool:
    """Insert a rule. Learned rules default inactive (approval required). Returns True
    if newly inserted, False if a rule with the same (kind, value) already existed."""
    if kind not in RULE_KINDS:
        raise ValueError(f"unknown rule kind: {kind}")
    cur = conn.execute(
        """INSERT OR IGNORE INTO filter_rules (kind, value, source, weight, evidence, active)
           VALUES (?,?,?,?,?,?)""",
        (kind, value.lower().strip(), source, weight, evidence, int(active)),
    )
    return cur.rowcount > 0


def list_rules(conn: sqlite3.Connection, active: int | None = None,
               source: str | None = None) -> list[sqlite3.Row]:
    q = "SELECT * FROM filter_rules WHERE 1=1"
    params: list = []
    if active is not None:
        q += " AND active = ?"
        params.append(active)
    if source is not None:
        q += " AND source = ?"
        params.append(source)
    q += " ORDER BY active DESC, hit_count DESC, id DESC"
    return conn.execute(q, params).fetchall()


def active_rules(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM filter_rules WHERE active = 1").fetchall()


def set_rule_active(conn: sqlite3.Connection, rule_id: int, active: int) -> None:
    conn.execute("UPDATE filter_rules SET active = ? WHERE id = ?", (int(active), rule_id))


def delete_rule(conn: sqlite3.Connection, rule_id: int) -> None:
    conn.execute("DELETE FROM filter_rules WHERE id = ?", (rule_id,))


def bump_rule_hits(conn: sqlite3.Connection, rule_id: int, n: int = 1) -> None:
    conn.execute("UPDATE filter_rules SET hit_count = hit_count + ? WHERE id = ?", (n, rule_id))


def add_profile(conn: sqlite3.Connection, text: str, n_pos: int, n_neg: int) -> int:
    cur = conn.execute(
        "INSERT INTO preference_profile (text, n_pos, n_neg) VALUES (?,?,?)",
        (text, n_pos, n_neg),
    )
    return cur.lastrowid


def current_profile(conn: sqlite3.Connection) -> sqlite3.Row | None:
    """The most recent preference profile, or None."""
    return conn.execute(
        "SELECT * FROM preference_profile ORDER BY id DESC LIMIT 1"
    ).fetchone()


def false_negative_stats(conn: sqlite3.Connection) -> dict:
    """Calibration signal: of the jobs you marked interested, how many had been
    auto-filtered? A high rate means the screen is too aggressive."""
    interested = conn.execute(
        "SELECT COUNT(*) FROM jobs WHERE COALESCE(user_label,'') = 'interested'"
    ).fetchone()[0]
    fn = conn.execute(
        "SELECT COUNT(*) FROM jobs WHERE COALESCE(user_label,'') = 'interested' "
        "AND COALESCE(was_filtered,0) = 1"
    ).fetchone()[0]
    dismissed_in_main = conn.execute(
        "SELECT COUNT(*) FROM jobs WHERE COALESCE(user_label,'') = 'dismissed' "
        "AND COALESCE(was_filtered,0) = 0"
    ).fetchone()[0]
    return {
        "interested": interested,
        "false_negatives": fn,
        "false_negative_rate": round(fn / interested, 2) if interested else 0.0,
        "dismissed_escaped_screen": dismissed_in_main,
    }


# Copies hidden as duplicates that you never acted on: not worth a status pill or count.
_HIDDEN_OPEN_COPY = (
    "(COALESCE(j.filtered, 0) = 1 AND a.status IN ('new', 'shortlisted', 'cv_ready') "
    "AND (j.filter_reason LIKE 'duplicate of #%' OR j.filter_reason LIKE 'llm dedup%'))"
)


def status_counts(conn: sqlite3.Connection) -> dict[str, int]:
    rows = conn.execute(
        "SELECT a.status, COUNT(*) AS n FROM applications a JOIN jobs j ON j.id = a.job_id "
        f"WHERE NOT {_HIDDEN_OPEN_COPY} GROUP BY a.status"
    ).fetchall()
    return {r["status"]: r["n"] for r in rows}


def job_event_history(conn: sqlite3.Connection, job_id: int) -> list[sqlite3.Row]:
    """Full ordered event history for one job (oldest first)."""
    return conn.execute(
        "SELECT * FROM job_events WHERE job_id = ? ORDER BY occurred_at ASC, id ASC",
        (job_id,),
    ).fetchall()


def all_job_events(conn: sqlite3.Connection, event_type: str | None = None,
                   since: str | None = None) -> list[sqlite3.Row]:
    """All events, optionally filtered by type / since a timestamp, oldest first.
    Joins in title/company/source/score for readable tooltips."""
    q = ("SELECT e.*, j.title, j.company, j.source, j.score, j.llm_verdict "
         "FROM job_events e JOIN jobs j ON j.id = e.job_id WHERE 1=1")
    params: list = []
    if event_type:
        q += " AND e.event_type = ?"
        params.append(event_type)
    if since:
        q += " AND e.occurred_at >= ?"
        params.append(since)
    q += " ORDER BY e.occurred_at ASC, e.id ASC"
    return conn.execute(q, params).fetchall()


def status_transition_counts(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """(from_value, to_value, n) for every status event -- the Sankey's edge list."""
    return conn.execute(
        "SELECT from_value, to_value, COUNT(*) AS n FROM job_events "
        "WHERE event_type = 'status' GROUP BY from_value, to_value"
    ).fetchall()


def stage_reach_counts(conn: sqlite3.Connection, stages: tuple[str, ...]) -> list[sqlite3.Row]:
    """For each stage in `stages`, how many distinct jobs ever reached it (to_value =
    stage in a status event) -- the funnel's monotonic bar heights, unlike current
    applications.status which only shows where a job is *now*."""
    marks = ",".join("?" for _ in stages)
    return conn.execute(
        f"SELECT to_value AS stage, COUNT(DISTINCT job_id) AS n FROM job_events "
        f"WHERE event_type = 'status' AND to_value IN ({marks}) GROUP BY to_value",
        stages,
    ).fetchall()


def events_by_day(conn: sqlite3.Connection, event_type: str) -> list[sqlite3.Row]:
    """date(occurred_at), to_value, count -- backs the timeline chart."""
    return conn.execute(
        "SELECT date(occurred_at) AS day, to_value, COUNT(*) AS n FROM job_events "
        "WHERE event_type = ? GROUP BY day, to_value ORDER BY day",
        (event_type,),
    ).fetchall()


def add_target_company(conn: sqlite3.Connection, name: str, sector: str = "",
                       homepage: str = "", career_url: str = "") -> bool:
    """Insert a company onto the manual-research checklist. Returns True if newly
    added, False if a company with that name was already on it."""
    cur = conn.execute(
        "INSERT OR IGNORE INTO target_companies (name, sector, homepage, career_url) "
        "VALUES (?,?,?,?)",
        (name, sector, homepage, career_url),
    )
    return cur.rowcount > 0


def list_target_companies(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """All companies on the manual-research checklist, unchecked ones first (so
    there's always a clear next company to look at), then longest-since-checked.
    Joins in how many jobs already exist in `jobs` for that company name, so a
    company that turned out to have a match already visible on the main dashboard."""
    return conn.execute(
        """SELECT t.*,
               (SELECT COUNT(*) FROM jobs j WHERE LOWER(j.company) = LOWER(t.name))
               AS jobs_found
           FROM target_companies t
           ORDER BY (t.last_checked_at = '') DESC, t.last_checked_at ASC, t.name ASC"""
    ).fetchall()


def jobs_for_target_company(conn: sqlite3.Connection, name: str) -> list[sqlite3.Row]:
    """Every job row matching a target company by name (case-insensitive) -- backs the
    inline apply-from-here list on the companies page, so a company you researched by
    hand shows its actual found postings without a click-through to the main dashboard."""
    return conn.execute(
        """SELECT j.id, j.title, j.url, j.location, j.score, j.llm_score, j.llm_verdict,
                  a.status,
                  (SELECT pdf_path FROM cv_artifacts c WHERE c.job_id = j.id
                   ORDER BY c.generated_at DESC LIMIT 1) AS cv_pdf
           FROM jobs j JOIN applications a ON a.job_id = j.id
           WHERE LOWER(j.company) = LOWER(?)
           ORDER BY (j.llm_score IS NULL), j.llm_score DESC, j.score DESC""",
        (name,),
    ).fetchall()


def mark_company_checked(conn: sqlite3.Connection, company_id: int, result: str) -> None:
    conn.execute(
        "UPDATE target_companies SET last_checked_at = datetime('now'), last_result = ? "
        "WHERE id = ?",
        (result, company_id),
    )


def set_company_career_url(conn: sqlite3.Connection, company_id: int, career_url: str) -> None:
    conn.execute("UPDATE target_companies SET career_url = ? WHERE id = ?", (career_url, company_id))


def remove_target_company(conn: sqlite3.Connection, name: str) -> bool:
    """Drop a company from the manual-research checklist -- e.g. once it turns out
    to run on a supported ATS and gets added to config/companies.yaml instead, so
    it no longer needs hand-checking."""
    cur = conn.execute("DELETE FROM target_companies WHERE LOWER(name) = LOWER(?)", (name,))
    return cur.rowcount > 0


def get_source_fetch_state(conn: sqlite3.Connection, source: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM source_fetch_state WHERE source = ?", (source,)
    ).fetchone()


def record_llm_call(conn: sqlite3.Connection, **fields) -> None:
    cols = ", ".join(fields)
    marks = ", ".join("?" for _ in fields)
    conn.execute(f"INSERT INTO llm_calls ({cols}) VALUES ({marks})", tuple(fields.values()))


def llm_calls_since(conn: sqlite3.Connection, since: str = "") -> list[sqlite3.Row]:
    """Logged LLM calls at or after `since` (a 'YYYY-MM-DD HH:MM:SS' UTC string), oldest first."""
    return conn.execute("SELECT * FROM llm_calls WHERE at >= ? ORDER BY id", (since,)).fetchall()


def record_quota_snapshot(conn: sqlite3.Connection, quota: dict, provider: str = "claude") -> None:
    conn.execute(
        "INSERT INTO llm_quota_snapshots (provider, session_pct, session_resets, week_pct, week_resets) "
        "VALUES (?, ?, ?, ?, ?)",
        (provider, quota.get("session_pct"), quota.get("session_resets", ""),
         quota.get("week_pct"), quota.get("week_resets", "")),
    )


def latest_quota_snapshot(conn: sqlite3.Connection, provider: str = "claude") -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM llm_quota_snapshots WHERE provider = ? ORDER BY id DESC LIMIT 1",
        (provider,),
    ).fetchone()


def get_setting(conn: sqlite3.Connection, key: str, default: str = "") -> str:
    row = conn.execute("SELECT value FROM app_settings WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def set_setting(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO app_settings (key, value, updated_at) VALUES (?, ?, datetime('now')) "
        "ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = datetime('now')",
        (key, value),
    )


def record_source_fetch(conn: sqlite3.Connection, source: str, count: int) -> None:
    """Mark a source as just-attempted (success or caught exception -- see
    pipeline._gather) so its next attempt can be gated by fetch_interval_hours."""
    conn.execute(
        """INSERT INTO source_fetch_state (source, last_attempted_at, last_count)
           VALUES (?, datetime('now'), ?)
           ON CONFLICT(source) DO UPDATE SET
             last_attempted_at = datetime('now'), last_count = excluded.last_count""",
        (source, count),
    )


def record_fetch_drops(conn: sqlite3.Connection,
                        rows: list[tuple[str, str, str, int, list[str]]]) -> None:
    """One row per distinct (source, company, reason) from a fetch_diag flush --
    see jobhunter/fetch_diag.py. `samples` is JSON-encoded here so callers can
    just pass a plain list of short strings."""
    import json
    conn.executemany(
        "INSERT INTO fetch_drops (source, company, reason, count, samples) VALUES (?,?,?,?,?)",
        [(source, company, reason, count, json.dumps(samples))
         for source, company, reason, count, samples in rows],
    )


def recent_fetch_drops(conn: sqlite3.Connection, hours: int = 24) -> list[sqlite3.Row]:
    return conn.execute(
        """SELECT * FROM fetch_drops
           WHERE occurred_at >= datetime('now', ?)
           ORDER BY occurred_at DESC""",
        (f"-{hours} hours",),
    ).fetchall()


def record_backfill_progress(conn: sqlite3.Connection, source: str, cursor: str | None,
                             done: bool, count: int) -> None:
    """Persist a resumable position after a francetravail backfill step (a
    date, walking further back each call) -- keyed by a synthetic source name
    (e.g. 'francetravail_backfill') distinct from the regular poll's own row
    for that source. See pipeline.backfill_francetravail."""
    conn.execute(
        """INSERT INTO source_fetch_state (source, last_attempted_at, last_count, cursor, done)
           VALUES (?, datetime('now'), ?, ?, ?)
           ON CONFLICT(source) DO UPDATE SET
             last_attempted_at = datetime('now'), last_count = excluded.last_count,
             cursor = excluded.cursor, done = excluded.done""",
        (source, count, cursor or "", int(done)),
    )


def get_duplicate_check(conn: sqlite3.Connection, job_id_a: int, job_id_b: int) -> sqlite3.Row | None:
    a, b = sorted((job_id_a, job_id_b))
    return conn.execute(
        "SELECT * FROM duplicate_checks WHERE job_id_a = ? AND job_id_b = ?", (a, b)
    ).fetchone()


def record_duplicate_check(conn: sqlite3.Connection, job_id_a: int, job_id_b: int,
                           verdict: str, confidence: str, reason: str) -> None:
    a, b = sorted((job_id_a, job_id_b))
    conn.execute(
        """INSERT INTO duplicate_checks (job_id_a, job_id_b, verdict, confidence, reason, checked_at)
           VALUES (?, ?, ?, ?, ?, datetime('now'))
           ON CONFLICT(job_id_a, job_id_b) DO UPDATE SET
             verdict = excluded.verdict, confidence = excluded.confidence,
             reason = excluded.reason, checked_at = excluded.checked_at""",
        (a, b, verdict, confidence, reason),
    )


STARTUP_STATUSES = ("new", "researching", "drafted", "sent", "replied", "skip")


def canonical_company_name(name: str, aliases: dict[str, str] | None = None) -> str:
    """Normalized company key honoring search.yaml's company_aliases."""
    norm = _normalize(name)
    if not norm:
        return ""
    if aliases is None:
        aliases = _company_aliases()
    if norm in aliases:
        return _normalize(aliases[norm])
    return norm


def startup_overlap(conn: sqlite3.Connection, name: str,
                    ats_canonical_names: set[str] | None = None) -> tuple[bool, int]:
    """Check whether a startup already overlaps with config/companies.yaml (ATS)
    or existing rows in `jobs`. Returns (in_ats, jobs_count)."""
    aliases = _company_aliases()
    canon = canonical_company_name(name, aliases)
    if not canon:
        return False, 0
    if ats_canonical_names is None:
        from .config import load_companies
        ats_canonical_names = {canonical_company_name(c.get("name", ""), aliases) for c in load_companies()}
    in_ats = canon in ats_canonical_names
    rows = conn.execute("SELECT DISTINCT company FROM jobs WHERE company != ''").fetchall()
    jobs_count = 0
    matching_raw = [r["company"] for r in rows if canonical_company_name(r["company"], aliases) == canon]
    if matching_raw:
        marks = ",".join("?" for _ in matching_raw)
        jobs_count = conn.execute(
            f"SELECT COUNT(*) FROM jobs WHERE company IN ({marks})", matching_raw
        ).fetchone()[0]
    return in_ats, jobs_count


def seen_startup_articles(conn: sqlite3.Connection) -> set[str]:
    return {r["url"] for r in conn.execute("SELECT url FROM startup_seen_articles").fetchall()}


def mark_startup_articles_seen(conn: sqlite3.Connection, urls: list[str], source: str = "") -> None:
    if not urls:
        return
    conn.executemany(
        "INSERT OR IGNORE INTO startup_seen_articles (url, source) VALUES (?, ?)",
        [(u, source) for u in urls if u],
    )


def upsert_startup(conn: sqlite3.Connection, data: dict) -> tuple[int, bool]:
    """Insert or update a startup lead, deduplicating by canonical_name or domain.
    Returns (startup_id, is_new)."""
    name = (data.get("name") or "").strip()
    canon = canonical_company_name(name)
    if not canon:
        raise ValueError("startup name is required")
    domain = (data.get("domain") or "").strip().lower()

    existing = conn.execute(
        "SELECT id FROM target_startups WHERE canonical_name = ?", (canon,)
    ).fetchone()
    if not existing and domain:
        existing = conn.execute(
            "SELECT id FROM target_startups WHERE domain = ? AND domain != ''", (domain,)
        ).fetchone()

    if existing:
        sid = existing["id"]
        # Fill in previously-missing metadata without clobbering enriched/user fields.
        conn.execute(
            """UPDATE target_startups SET
                 website = CASE WHEN website = '' THEN ? ELSE website END,
                 domain = CASE WHEN domain = '' THEN ? ELSE domain END,
                 country = CASE WHEN country IN ('', 'Other') THEN ? ELSE country END,
                 city = CASE WHEN city = '' THEN ? ELSE city END,
                 funding_stage = CASE WHEN funding_stage = '' THEN ? ELSE funding_stage END,
                 funding_amount = CASE WHEN funding_amount = '' THEN ? ELSE funding_amount END,
                 funded_at = CASE WHEN funded_at = '' THEN ? ELSE funded_at END,
                 summary = CASE WHEN summary = '' THEN ? ELSE summary END,
                 in_ats = ?, jobs_count = ?, updated_at = datetime('now')
               WHERE id = ?""",
            (
                data.get("website", ""), domain, data.get("country", "Other"),
                data.get("city", ""), data.get("funding_stage", ""),
                data.get("funding_amount", ""), data.get("funded_at", ""),
                data.get("summary", ""), int(bool(data.get("in_ats"))),
                int(data.get("jobs_count", 0)), sid,
            ),
        )
        return sid, False

    cur = conn.execute(
        """INSERT INTO target_startups (
             name, canonical_name, website, domain, country, city,
             funding_stage, funding_amount, funded_at, source, source_url, summary,
             in_ats, jobs_count, rule_score, rule_reasons, filtered, filter_reason
           ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            name, canon, data.get("website", ""), domain,
            data.get("country", "Other"), data.get("city", ""),
            data.get("funding_stage", ""), data.get("funding_amount", ""),
            data.get("funded_at", ""), data.get("source", "manual"),
            data.get("source_url", ""), data.get("summary", ""),
            int(bool(data.get("in_ats"))), int(data.get("jobs_count", 0)),
            int(data.get("rule_score", 0)), data.get("rule_reasons", ""),
            int(bool(data.get("filtered"))), data.get("filter_reason", ""),
        ),
    )
    return cur.lastrowid, True


def get_startup(conn: sqlite3.Connection, startup_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM target_startups WHERE id = ?", (startup_id,)).fetchone()


def list_startups(conn: sqlite3.Connection, country: str = "", status: str = "",
                  filtered: int | None = 0, limit: int = 200) -> list[sqlite3.Row]:
    sql = "SELECT * FROM target_startups WHERE 1=1"
    params: list = []
    if filtered is not None:
        sql += " AND COALESCE(filtered, 0) = ?"
        params.append(filtered)
    if country:
        sql += " AND LOWER(country) = LOWER(?)"
        params.append(country)
    if status:
        sql += " AND outreach_status = ?"
        params.append(status)
    sql += " ORDER BY COALESCE(llm_score, rule_score) DESC, discovered_at DESC LIMIT ?"
    params.append(limit)
    return conn.execute(sql, params).fetchall()


def update_startup_enrichment(conn: sqlite3.Connection, startup_id: int, *,
                              website: str = "", domain: str = "", careers_url: str = "",
                              detected_ats: str = "", contact_email: str = "",
                              site_text: str = "") -> None:
    conn.execute(
        """UPDATE target_startups SET
             website = CASE WHEN ? != '' THEN ? ELSE website END,
             domain = CASE WHEN ? != '' THEN ? ELSE domain END,
             careers_url = ?, detected_ats = ?, contact_email = ?, site_text = ?,
             enriched = 1, updated_at = datetime('now')
           WHERE id = ?""",
        (website, website, domain, domain, careers_url, detected_ats, contact_email,
         site_text[:12000], startup_id),
    )


def update_startup_judge(conn: sqlite3.Connection, startup_id: int, *,
                         llm_score: int, llm_verdict: str,
                         score_tech: int, score_hiring: int,
                         score_visa_lang: int, score_competition: int,
                         llm_reasons: str) -> None:
    conn.execute(
        """UPDATE target_startups SET
             llm_score = ?, llm_verdict = ?,
             score_tech = ?, score_hiring = ?, score_visa_lang = ?, score_competition = ?,
             llm_reasons = ?, updated_at = datetime('now')
           WHERE id = ?""",
        (llm_score, llm_verdict, score_tech, score_hiring, score_visa_lang,
         score_competition, llm_reasons, startup_id),
    )


def update_startup_status(conn: sqlite3.Connection, startup_id: int, status: str) -> None:
    if status not in STARTUP_STATUSES:
        raise ValueError(f"unknown startup status: {status}")
    conn.execute(
        "UPDATE target_startups SET outreach_status = ?, updated_at = datetime('now') WHERE id = ?",
        (status, startup_id),
    )


def record_mcp_call(conn: sqlite3.Connection, tool: str, ok: bool,
                    duration_ms: int = 0, error: str = "") -> None:
    conn.execute(
        "INSERT INTO mcp_calls (tool, ok, duration_ms, error) VALUES (?, ?, ?, ?)",
        (tool, int(bool(ok)), int(duration_ms), (error or "")[:500]),
    )


def recent_mcp_calls(conn: sqlite3.Connection, limit: int = 20) -> list[dict]:
    rows = conn.execute(
        "SELECT id, at, tool, ok, duration_ms, error FROM mcp_calls ORDER BY id DESC LIMIT ?",
        (limit,),
    ).fetchall()
    return [dict(r) for r in rows]
