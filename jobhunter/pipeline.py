from __future__ import annotations

import fcntl
import re
import shutil
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from . import db, dupes, enrich, fetch_diag, jd_store, lang, match
from .apply import cover_letter
from .config import DATA_DIR, add_company, load_companies, load_search_config
from .llm import dedup as llm_dedup
from .llm import judge as llm_judge
from .llm import provider
from .llm.profile import tailored_cv_text
from .notify import dispatch as notify_dispatch
from .sources import (aijobs, arbeitnow, ats, ats_discovery, eures, francetravail, free_work,
                       hellowork, lesjeudis, linkedin, workday, wttj)
from .tailor import engine as cv_engine


def _fetch_wttj(config: dict) -> list:
    wt = config.get("wttj") or {}
    queries = wt.get("queries") or [config["query"]]
    jobs: list = []
    for q in queries:
        jobs += wttj.fetch(query=q, max_hits=config.get("max_hits", 100),
                            country=(config.get("countries") or ["France"])[0])
    if wt.get("fetch_europe_remote", True):
        for q in queries:
            jobs += wttj.fetch(query=q, max_hits=wt.get("europe_remote_max_hits", 100),
                                remote_only=True, extra_countries=config.get("europe_countries", []))
    return jobs


def _fetch_linkedin(config: dict) -> list:
    li = config.get("linkedin") or {}
    if not li.get("enabled"):
        return []
    queries = li.get("queries") or [config["query"]]
    jobs = linkedin.fetch(
        queries=queries,
        locations=li.get("locations") or ["Paris, France"],
        max_pages=li.get("max_pages", 5),
        recent_hours=li.get("recent_hours", 168),
        max_retries=li.get("max_retries", 3),
        backoff_base=li.get("backoff_seconds", 2.0),
    )
    rg = li.get("regions") or {}
    if rg.get("enabled"):
        jobs += linkedin.fetch(
            queries=rg.get("queries") or queries,
            locations=rg.get("locations") or [],
            max_pages=rg.get("max_pages", 3),
            recent_hours=li.get("recent_hours", 168),
            max_retries=li.get("max_retries", 3),
            backoff_base=li.get("backoff_seconds", 2.0),
        )
    er = li.get("europe_remote") or {}
    if er.get("enabled", True):
        # f_WT here is only a coarse pre-filter (see linkedin.fetch's docstring) --
        # these jobs carry their real location, unmodified; genuine remote status
        # is confirmed later from full JD text once enriched (enrich_one).
        jobs += linkedin.fetch(
            queries=queries,
            locations=er.get("locations", ["Europe"]),
            max_pages=er.get("max_pages", 5),
            recent_hours=li.get("recent_hours", 168),
            max_retries=li.get("max_retries", 3),
            backoff_base=li.get("backoff_seconds", 2.0),
            workplace_type=er.get("workplace_type", "2"),
        )
    rl = li.get("relocation") or {}
    if rl.get("enabled"):
        jobs += linkedin.fetch(
            queries=rl.get("queries") or queries,
            locations=rl.get("locations") or [],
            max_pages=rl.get("max_pages", 4),
            recent_hours=li.get("recent_hours", 168),
            max_retries=li.get("max_retries", 3),
            backoff_base=li.get("backoff_seconds", 2.0),
        )
    return jobs


def _fetch_francetravail(config: dict) -> list:
    ft = config.get("francetravail") or {}
    if not ft.get("enabled", True):
        return []
    departements = ft.get("departements", francetravail.IDF_DEPARTEMENTS)
    queries = ft.get("queries") or [config["query"]]
    jobs: list = []
    for q in queries:
        jobs += francetravail.fetch(query=q, departements=departements)
    return jobs


def _fetch_hellowork(config: dict) -> list:
    hw = config.get("hellowork") or {}
    if not hw.get("enabled"):
        return []
    queries = hw.get("queries") or [config["query"]]
    locations = hw.get("locations") or ["Paris"]
    jobs: list = []
    for query in queries:
        for location in locations:
            jobs += hellowork.fetch(query, location)
    return jobs


def _fetch_ats(config: dict) -> list:
    wd = config.get("workday") or {}
    queries = wd.get("queries") or [config["query"]]
    return ats.fetch_all(load_companies(), workday_queries=queries)


def _fetch_arbeitnow(config: dict) -> list:
    an = config.get("arbeitnow") or {}
    if not an.get("enabled"):
        return []
    return arbeitnow.fetch(max_pages=an.get("max_pages", 5))


def _fetch_eures(config: dict) -> list:
    eu = config.get("eures") or {}
    if not eu.get("enabled"):
        return []
    queries = eu.get("queries") or [config["query"]]
    countries = eu.get("countries") or ["fr"]
    jobs: list = []
    for c in countries:
        for q in queries:
            jobs += eures.fetch(q, max_hits=eu.get("max_hits", 200), country=c)
    return jobs


def _fetch_aijobs(config: dict) -> list:
    aj = config.get("aijobs") or {}
    if not aj.get("enabled"):
        return []
    queries = aj.get("queries") or [config["query"]]
    jobs: list = []
    for q in queries:
        jobs += aijobs.fetch(q, max_hits=aj.get("max_hits", 100))
    return jobs


def _fetch_free_work(config: dict) -> list:
    fwc = config.get("free_work") or {}
    if not fwc.get("enabled"):
        return []
    queries = fwc.get("queries") or [config["query"]]
    jobs: list = []
    for q in queries:
        jobs += free_work.fetch(q, max_detail_fetches=fwc.get("max_detail_fetches", 45))
    return jobs


def _fetch_lesjeudis(config: dict) -> list:
    lj = config.get("lesjeudis") or {}
    if not lj.get("enabled"):
        return []
    queries = lj.get("queries") or [config["query"]]
    jobs: list = []
    for q in queries:
        jobs += lesjeudis.fetch(q, max_detail_fetches=lj.get("max_detail_fetches", 45))
    return jobs


def _hours_since(timestamp: str) -> float:
    from datetime import datetime, timezone
    then = datetime.strptime(timestamp, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - then).total_seconds() / 3600


def _is_due(conn, name: str, config: dict) -> bool:
    """Each source's own fetch_interval_hours (config/search.yaml, e.g. hellowork's
    24h vs. linkedin's 3h) gates how often it actually fetches, independent of how
    often the outer launchd trigger fires -- see the per-source cadence plan. Unset/0
    = always due (today's behavior for any source that doesn't opt in); no prior
    state (first run, or a brand-new source) is always due."""
    interval = (config.get(name) or {}).get("fetch_interval_hours", 0)
    if not interval:
        return True
    state = db.get_source_fetch_state(conn, name)
    if not state or not state["last_attempted_at"]:
        return True
    return _hours_since(state["last_attempted_at"]) >= interval


_gather_seconds: dict[str, float] = {}   # source -> seconds, from the latest _gather()


def _gather(config: dict, force: bool = False, on_source=None) -> list:
    """Pull every enabled source. Each is isolated: one source's failure (a bad
    token, a network hiccup, a rate-limit) only drops that source's jobs, never
    the whole run. A source not yet due per its own fetch_interval_hours is
    skipped (contributing no jobs this tick) unless force=True -- used for an
    explicit on-demand "check now" that should bypass all cadence gating.

    Sources are fetched in parallel threads (search.yaml fetch_workers; 1 = one at
    a time), but handed over strictly in the list order below, whichever finishes
    first: the first copy of a cross-source duplicate to be stored becomes the row
    (db.upsert_job), so the storing order must not depend on network speed. With
    on_source(name, jobs) each source is handed over as soon as it and the sources
    before it are done, so a killed run keeps what it already stored; the return
    value is then empty. Without it, all jobs are returned."""
    sources = [
        ("wttj", lambda: _fetch_wttj(config)),
        ("ats", lambda: _fetch_ats(config)),
        ("linkedin", lambda: _fetch_linkedin(config)),
        ("francetravail", lambda: _fetch_francetravail(config)),
        ("hellowork", lambda: _fetch_hellowork(config)),
        ("arbeitnow", lambda: _fetch_arbeitnow(config)),
        ("eures", lambda: _fetch_eures(config)),
        ("aijobs", lambda: _fetch_aijobs(config)),
        ("free_work", lambda: _fetch_free_work(config)),
        ("lesjeudis", lambda: _fetch_lesjeudis(config)),
    ]
    jobs: list = []
    counts: dict[str, object] = {}
    _gather_seconds.clear()

    def timed(name, fn):
        started = time.perf_counter()
        try:
            got = fn()
        except Exception as exc:
            print(f"  {name} warn: {exc}")
            got = []
        return got, round(time.perf_counter() - started, 1)

    with db.connect() as conn, fetch_diag.run_tracking() as tracker:
        due = []
        for name, fn in sources:
            if not force and not _is_due(conn, name, config):
                interval = config[name]["fetch_interval_hours"]
                state = db.get_source_fetch_state(conn, name)
                remaining = max(0.0, interval - _hours_since(state["last_attempted_at"]))
                counts[name] = f"skipped (next due in ~{remaining:.1f}h)"
            else:
                due.append((name, fn))
        workers = max(1, int(config.get("fetch_workers", 1)))
        with ThreadPoolExecutor(max_workers=workers) as pool:
            pending = [(name, pool.submit(timed, name, fn)) for name, fn in due]
            for name, future in pending:
                got, seconds = future.result()
                _gather_seconds[name] = seconds
                counts[name] = len(got)
                db.record_source_fetch(conn, name, len(got))
                conn.commit()    # don't hold the write lock while the next source is awaited
                if on_source:
                    on_source(name, got)
                else:
                    jobs += got
        tracker.flush(conn)
    print(f"  fetched by source: {counts}")
    print(f"  seconds by source: {_gather_seconds}")
    return jobs


def _persist_jobs(conn, config: dict, jobs: list) -> list[tuple]:
    """Screen and upsert each job; returns one (job, screen_result, geo_tier,
    job_id, is_new) tuple per job that passed screening (s.keep). Reads
    config['_active_rules'] itself rather than trusting the caller, so a
    backfilled job is still blockable by a rule added after it was posted."""
    config = {**config, "_active_rules": [dict(r) for r in db.active_rules(conn)]}
    results = []
    # Own tracker, flushed here: by the time this runs, any tracker opened by the
    # fetch step (_gather/backfill_*) has already closed -- see fetch_drops rows
    # with reason=not_ml_relevant/excluded to catch role_categories/exclude_terms gaps.
    with fetch_diag.run_tracking() as tracker:
        for job in jobs:
            s = match.screen(job, config)
            if not s.keep:
                reason = "not_ml_relevant" if s.filter_reason == "not ML-relevant" else "excluded"
                fetch_diag.track(job.source, reason, detail=job.title, company=job.company)
                continue
            tier = match.geo_tier(job.location, config)
            jid, is_new = db.upsert_job(
                conn, job, s.score, s.reasons,
                filtered=s.filtered, filter_reason=s.filter_reason,
                seniority=s.seniority, min_years=s.min_years, geo_tier=tier,
                role_category=s.role_category,
            )
            results.append((job, s, tier, jid, is_new))
        tracker.flush(conn)
    return results


@contextmanager
def _fetch_lock():
    """Non-blocking cross-process lock (yields whether it was acquired): an hourly run
    that starts while the previous fetch is still going, or a manual fetch from the
    dashboard, must not fetch the same sources twice at once."""
    db.DATA_DIR.mkdir(parents=True, exist_ok=True)
    with open(db.DATA_DIR / ".fetch.lock", "w") as lock_file:
        try:
            fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(lock_file, fcntl.LOCK_UN)


def _empty_fetch_stats(**extra) -> dict:
    return {"fetched": 0, "kept": 0, "new": 0, "filtered_new": 0, "new_ids": [],
            "new_by_source": {}, "new_idf": 0, "new_major_city": 0, "new_france": 0,
            "new_remote": 0, "new_outside": 0, "new_europe_remote": 0,
            "timings": {}, **extra}


def run_fetch(config: dict | None = None, jobs: list | None = None, force: bool = False) -> dict:
    config = config or load_search_config()
    db.init_db()
    with _fetch_lock() as acquired:
        if not acquired:
            print("  another fetch is already running; skipping this one")
            return _empty_fetch_stats(skipped="another fetch is already running")
        return _run_fetch(config, jobs, force)


def _run_fetch(config: dict, jobs: list | None, force: bool) -> dict:
    run_started = time.perf_counter()
    _gather_seconds.clear()   # stays empty when jobs are passed in (nothing was fetched)

    new_ids: list[int] = []
    totals = {"fetched": 0, "kept": 0, "filtered_new": 0, "persist": 0.0}
    per_source: dict[str, int] = {}
    # Geography of ALL new postings this run (filtered included) = the market signal.
    tier_new = {"idf": 0, "france": 0, "remote": 0, "outside": 0, "unknown": 0}

    def store(_source: str, batch: list) -> None:
        """Screen and store one source's jobs in their own transaction, so a run that
        dies later keeps everything stored so far."""
        started = time.perf_counter()
        with db.connect() as conn:
            kept = _persist_jobs(conn, config, batch)
            for job, s, tier, jid, is_new in kept:
                if is_new:
                    tier_new[tier] = tier_new.get(tier, 0) + 1
                    for rid in s.matched_rules:
                        db.bump_rule_hits(conn, rid)
                    if s.filtered:
                        totals["filtered_new"] += 1
                    else:
                        new_ids.append(jid)
                        per_source[job.source] = per_source.get(job.source, 0) + 1
                        # Pre-create the CV folder as soon as a job clears the filter (i.e.
                        # would show on the dashboard), so the JD (once fetched) and any
                        # tailored CV later land in the same place for offline analysis.
                        out_dir = cv_engine.CV_OUT_DIR / f"{jid}-{cv_engine._slug(job.company)}"
                        out_dir.mkdir(parents=True, exist_ok=True)
        totals["fetched"] += len(batch)
        totals["kept"] += len(kept)
        totals["persist"] += time.perf_counter() - started

    if jobs is None:
        # _gather hands each source to store() as it completes; anything it returns
        # instead was not handed over.
        jobs = _gather(config, force=force, on_source=store)
    if jobs:
        store("injected", jobs)

    stats = {
        "fetched": totals["fetched"], "kept": totals["kept"], "new": len(new_ids),
        "filtered_new": totals["filtered_new"], "new_ids": new_ids, "new_by_source": per_source,
        "new_idf": tier_new["idf"], "new_major_city": tier_new.get("major_city", 0),
        "new_france": tier_new["france"],
        "new_remote": tier_new["remote"], "new_outside": tier_new["outside"],
        "new_europe_remote": tier_new.get("europe_remote", 0),
        "timings": {
            "sources": dict(_gather_seconds),
            "persist": round(totals["persist"], 1),
            "total": round(time.perf_counter() - run_started, 1),
        },
    }
    with db.connect() as conn:
        db.add_fetch_run(conn, stats)
    print(f"  screen+store {stats['timings']['persist']}s, fetch run total {stats['timings']['total']}s")
    return stats


def import_manual_job(title: str, company: str, url: str, location: str = "",
                      description: str = "", contract_type: str = "",
                      posted_at: str = "", config: dict | None = None) -> dict:
    """Hand-add one posting found by manually browsing a company's career site
    (source='manual') through the exact same screen -> upsert path as an
    automated fetch, so it gets scored/geo-tagged/role-categorized identically
    and participates in the normal cross-source dedup (a manually-found LVMH
    posting that's also on LinkedIn merges into that same row, it doesn't
    duplicate it). external_id is the posting URL -- the one thing guaranteed
    unique per real posting for a source with no native id scheme."""
    from .models import Job
    config = config or load_search_config()
    job = Job(source="manual", external_id=url or f"{company}:{title}", title=title,
              company=company, location=location, language="fr", url=url,
              description=description, contract_type=contract_type, posted_at=posted_at)
    with db.connect() as conn:
        config = {**config, "_active_rules": [dict(r) for r in db.active_rules(conn)]}
        s = match.screen(job, config)
        if not s.keep:
            return {"kept": False, "reason": s.filter_reason}
        tier = match.geo_tier(job.location, config)
        jid, is_new = db.upsert_job(
            conn, job, s.score, s.reasons,
            filtered=s.filtered, filter_reason=s.filter_reason,
            seniority=s.seniority, min_years=s.min_years, geo_tier=tier,
            role_category=s.role_category,
        )
        if is_new and not s.filtered:
            out_dir = cv_engine.CV_OUT_DIR / f"{jid}-{cv_engine._slug(job.company)}"
            out_dir.mkdir(parents=True, exist_ok=True)
    return {"kept": True, "job_id": jid, "is_new": is_new, "score": s.score,
            "filtered": s.filtered, "filter_reason": s.filter_reason}


def _auto_tailor_criteria(config: dict | None = None) -> tuple[tuple[str, ...], int]:
    """Auto-tailor bar from config/search.yaml (default: strong/good and llm_score >= 70)."""
    cfg = config if config is not None else load_search_config()
    at = cfg.get("auto_tailor") or {}
    verdicts = tuple(at.get("verdicts") or ("strong", "good"))
    min_score = int(at.get("min_llm_score", 70))
    return verdicts, min_score


def _auto_tailor_jobs(job_ids: list[int], limit: int) -> int:
    """Tailor a CV + draft a cover letter for up to `limit` of the given job ids,
    skipping any that already have a proper CV (idempotency guard; a keyword-fallback
    CV doesn't count, so it's re-tailored once the LLM is back). Shared by
    daily_run's inline "new this run" gate and process_backlog's backlog-wide
    sweep. Returns the count that actually compiled."""
    tailored = 0
    llm_down = False   # set by the first fallback of the batch
    for jid in job_ids[:limit]:
        try:
            with db.connect() as conn:
                if not db.needs_tailoring(conn, jid):
                    continue
                is_upgrade = bool(db.list_cv_artifacts(conn, jid))
            if is_upgrade and llm_down:
                continue   # LLM still failing: don't retry every fallback CV in the batch
            print(f"  tailoring #{jid}...")
            result = tailor_one(jid, auto=True)
            if result.get("skipped"):
                print(f"  tailoring #{jid} skipped: {result['skipped']}")
                continue
            llm_down = llm_down or bool(result.get("fallback"))
            if not result.get("compiled"):
                print(f"  tailored #{jid}: compile failed ({result.get('note') or result.get('error')}); "
                      f"no cover letter")
            elif result.get("fallback"):
                tailored += 1
                print(f"  tailored #{jid}: keyword-fallback CV; cover letter waits for a proper tailoring")
            else:
                tailored += 1
                cover_one(jid)
                print(f"  tailored #{jid}: compiled + cover letter drafted")
        except Exception as exc:
            print(f"  auto-tailor warn: job {jid} failed: {exc}")
    return tailored


def daily_run(judge: bool = True, judge_min_score: int = 15, judge_limit: int = 15,
              auto_tailor: bool = True, auto_tailor_limit: int = 10,
              force_fetch: bool = False) -> dict:
    """One scheduled run: fetch, enrich new jobs (so the judge sees real JD text, not
    title-only stubs), LLM-judge the promising ones (capped, highest-score first), then
    auto-tailor a CV + cover letter for strong/good/stretch verdicts (capped separately,
    since each cover letter is its own LLM call) -- ready for you to review and submit
    yourself, never auto-submitted."""
    config = load_search_config()
    stats = run_fetch(config, force=force_fetch)

    new_enriched = enrich_new(stats["new_ids"])["enriched"]
    engaged_enriched = enrich_pending(limit=10)["enriched"]

    judged = 0
    qualified: list[int] = []
    if judge and provider.available():
        new_set = set(stats["new_ids"])
        with db.connect() as conn:
            to_judge = [
                r["id"] for r in db.list_jobs(conn, min_score=judge_min_score)
                if r["id"] in new_set and r["llm_score"] is None and not _too_short_to_judge(r)
            ][:judge_limit]
        tailor_verdicts, tailor_min_score = _auto_tailor_criteria(config)
        for jid in to_judge:
            try:
                result = judge_one(jid)
                if result.get("skipped"):
                    print(f"  judged #{jid}: skipped ({result['skipped']})")
                else:
                    judged += 1
                    print(f"  judged #{jid}: {result['verdict']} ({result['score']})")
                if (result.get("verdict") in tailor_verdicts
                        and int(result.get("score") or 0) >= tailor_min_score):
                    qualified.append(jid)
            except Exception as exc:
                print(f"  judge warn: job {jid} failed: {exc}")

    if auto_tailor and qualified:
        check_duplicates()   # a duplicate of a job already in play must not get a CV or a letter
        with db.connect() as conn:
            qualified = [jid for jid in qualified if not (db.get_job(conn, jid) or {"filtered": 1})["filtered"]]
    tailored = _auto_tailor_jobs(qualified, auto_tailor_limit) if auto_tailor else 0

    with db.connect() as conn:
        new_rows = [dict(db.get_job(conn, jid)) for jid in stats["new_ids"]]

    notified = notify_dispatch.send(new_rows, config)
    return {**stats, "judged": judged, "tailored": tailored,
            "enriched": new_enriched + engaged_enriched,
            "new_rows": new_rows, "notified": notified}


def process_backlog(judge_min_score: int = 15, judge_limit: int = 10,
                     tailor_limit: int = 10, dedup_limit: int = 10) -> dict:
    """Judge + auto-tailor cycle, decoupled from fetch cadence: sweeps the whole
    backlog (every not-yet-judged job, every judged-but-not-yet-tailored job)
    rather than only the jobs a single run just fetched. Meant to run on its own,
    more frequent cron schedule than the fetch cron -- fetching is the proven,
    LLM-free part of this pipeline; judging/tailoring are the parts that can hit
    an LLM quota, so keeping them on a separate, independently throttleable cron
    means a quota problem only ever stalls this side, never fetching itself."""
    db.init_db()
    if not provider.available():
        return {"enriched": 0, "judged": 0, "skipped_no_description": 0, "tailored": 0,
                "dup_checked": 0, "dup_filtered": 0}

    with db.connect() as conn:
        pending = [dict(r) for r in db.jobs_pending_enrichment_any(conn, judge_limit)]
    enriched = 0
    for r in pending:
        try:
            if enrich_one(r["id"]).get("enriched"):
                enriched += 1
        except Exception as exc:
            print(f"  enrich warn: job {r['id']} failed: {exc}")

    judge_stats = judge_all(min_score=judge_min_score, limit=judge_limit)

    # Before tailoring: a duplicate gets hidden here, so it never gets a CV or a letter.
    dup_stats = check_duplicates(limit=dedup_limit)

    tailor_verdicts, tailor_min_score = _auto_tailor_criteria()
    with db.connect() as conn:
        candidates = [
            r["id"] for r in db.jobs_ready_for_auto_tailor(
                conn, tailor_limit, verdicts=tailor_verdicts, min_llm_score=tailor_min_score
            )
        ]
    tailored = _auto_tailor_jobs(candidates, tailor_limit)

    return {"enriched": enriched, "judged": judge_stats["judged"],
            "skipped_no_description": judge_stats["skipped_no_description"],
            "tailored": tailored,
            "dup_checked": dup_stats["checked"], "dup_filtered": dup_stats["filtered"]}


BACKFILL_LOG_PATH = DATA_DIR / "backfill.log"


def _log_backfill(line: str) -> None:
    """Timestamped append to data/backfill.log, mirroring watchdog.py's own
    _log() pattern -- one line per stream per run: jobs found, reached_end,
    and whether it was cut short by rate-limiting. Purely diagnostic, never
    used to make the next run resume from a cut-short position (see
    backfill_arbeitnow's docstring)."""
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with open(BACKFILL_LOG_PATH, "a", encoding="utf-8") as f:
        f.write(f"[{ts} UTC] {line}\n")


BACKFILL_GROUPS = {
    "wednesday": ("eures",),   # EURES gets a second sweep: one failed Saturday left a 2-week backlog
    "saturday": ("arbeitnow", "wttj", "eures"),
    "sunday": ("workday", "francetravail", "linkedin_wide"),
}


def backfill_arbeitnow(force: bool = False) -> dict:
    """Weekly deep walk: calls arbeitnow.fetch_deep(max_pages=100) -- the same
    walk fetch() does (now throttled/retry-safe), just far deeper and far less
    often, and more patient about rate-limiting within this one run (see
    fetch_deep's docstring) rather than deferring a cut-short walk to another
    day. 100 pages (~25,000 jobs) is a moderate, honestly-labeled estimate,
    not a confirmed archive size -- probing arbeitnow's true depth further
    live triggered a real 429, so this wasn't fully mapped the way wttj/
    workday's ceilings were. Persists via _persist_jobs (not run_fetch), so
    this never writes to fetch_runs (keeps v_market_by_run regular-poll-only).
    Gated by config['arbeitnow_backfill']['fetch_interval_hours'] via the
    existing _is_due, keyed 'arbeitnow_backfill' (a row distinct from the
    regular poll's own 'arbeitnow' row)."""
    config = load_search_config()
    bf = config.get("arbeitnow_backfill") or {}
    if not bf.get("enabled", True):
        return {"skipped": "disabled"}
    db.init_db()
    with db.connect() as conn:
        if not force and not _is_due(conn, "arbeitnow_backfill", config):
            return {"skipped": "not due yet"}

    with fetch_diag.run_tracking() as tracker:
        jobs, reached_end, rate_limited = arbeitnow.fetch_deep(max_pages=bf.get("max_pages", 100))
    with db.connect() as conn:
        kept = _persist_jobs(conn, config, jobs)
        db.record_source_fetch(conn, "arbeitnow_backfill", len(jobs))
        tracker.flush(conn)
    _log_backfill(f"arbeitnow: {len(jobs)} jobs fetched, {len(kept)} kept, "
                  f"reached_end={reached_end}, rate_limited={rate_limited}")
    return {"fetched": len(jobs), "kept": len(kept), "reached_end": reached_end,
            "rate_limited": rate_limited}


def backfill_wttj(force: bool = False) -> dict:
    """Weekly deep walk per configured wttj query: wttj.fetch(query=q,
    max_hits=1100, country='France') reaches Algolia's own per-query ceiling
    on every configured query, so no cursor/resume is needed -- a full walk
    always covers everything reachable. Persists via _persist_jobs, never
    writes to fetch_runs."""
    config = load_search_config()
    bf = config.get("wttj_backfill") or {}
    if not bf.get("enabled", True):
        return {"skipped": "disabled"}
    db.init_db()
    with db.connect() as conn:
        if not force and not _is_due(conn, "wttj_backfill", config):
            return {"skipped": "not due yet"}

    wt = config.get("wttj") or {}
    queries = wt.get("queries") or [config["query"]]
    country = (config.get("countries") or ["France"])[0]
    jobs: list = []
    with fetch_diag.run_tracking() as tracker:
        for q in queries:
            jobs += wttj.fetch(query=q, max_hits=bf.get("max_hits", 1100), country=country)

    with db.connect() as conn:
        kept = _persist_jobs(conn, config, jobs)
        db.record_source_fetch(conn, "wttj_backfill", len(jobs))
        tracker.flush(conn)
    _log_backfill(f"wttj: {len(jobs)} jobs fetched across {len(queries)} queries, {len(kept)} kept")
    return {"fetched": len(jobs), "kept": len(kept)}


def backfill_eures(force: bool = False) -> dict:
    """Weekly deep walk per configured eures query, mirroring backfill_wttj.
    Unlike wttj, EURES's own ranking is confirmed NOT recency-sorted (see
    eures.py's docstring) and no sort-override param was found -- this buys
    more raw coverage of the pool (max_hits=2000 vs. the regular poll's 200),
    not a freshness guarantee. Persists via _persist_jobs, never writes to
    fetch_runs."""
    config = load_search_config()
    bf = config.get("eures_backfill") or {}
    if not bf.get("enabled", True):
        return {"skipped": "disabled"}
    db.init_db()
    with db.connect() as conn:
        if not force and not _is_due(conn, "eures_backfill", config):
            return {"skipped": "not due yet"}

    eu = config.get("eures") or {}
    queries = eu.get("queries") or [config["query"]]
    countries = eu.get("countries") or ["fr"]
    jobs: list = []
    with fetch_diag.run_tracking() as tracker:
        for c in countries:
            for q in queries:
                jobs += eures.fetch(q, max_hits=bf.get("max_hits", 2000), country=c)

    with db.connect() as conn:
        kept = _persist_jobs(conn, config, jobs)
        db.record_source_fetch(conn, "eures_backfill", len(jobs))
        tracker.flush(conn)
    _log_backfill(f"eures: {len(jobs)} jobs fetched across {len(queries)} queries, {len(kept)} kept")
    return {"fetched": len(jobs), "kept": len(kept)}


def backfill_workday(force: bool = False) -> dict:
    """Weekly deep walk per companies.yaml entry with ats: workday:
    workday.fetch(..., pages_per_query=15) covers the real observed max with
    headroom, so (like wttj) no cursor/resume is needed. Keyed 'workday_backfill'."""
    config = load_search_config()
    bf = config.get("workday_backfill") or {}
    if not bf.get("enabled", True):
        return {"skipped": "disabled"}
    db.init_db()
    with db.connect() as conn:
        if not force and not _is_due(conn, "workday_backfill", config):
            return {"skipped": "not due yet"}

    wd = config.get("workday") or {}
    queries = wd.get("queries") or [config["query"]]
    companies = [c for c in load_companies() if (c.get("ats") or "").lower() == "workday"]
    jobs: list = []
    with fetch_diag.run_tracking() as tracker:
        for co in companies:
            try:
                jobs += workday.fetch(co["tenant"], co["wd_host"], co["site"], co.get("name", ""),
                                      locale=co.get("locale", "en-US"),
                                      queries=queries,
                                      pages_per_query=bf.get("pages_per_query", 15))
            except Exception as exc:
                print(f"  backfill_workday warn: {co.get('name')}: {exc}")

    with db.connect() as conn:
        kept = _persist_jobs(conn, config, jobs)
        db.record_source_fetch(conn, "workday_backfill", len(jobs))
        tracker.flush(conn)
    _log_backfill(f"workday: {len(jobs)} jobs fetched across {len(companies)} companies, {len(kept)} kept")
    return {"fetched": len(jobs), "kept": len(kept)}


def backfill_francetravail(force: bool = False) -> dict:
    """The one stream that resumes: reads the saved cursor (an ISO date) from
    source_fetch_state['francetravail_backfill'], queries one more window
    further back via francetravail.fetch_before using real minCreationDate/
    maxCreationDate params -- safe to resume across weeks, since a date window
    means the same real postings every time regardless of how many newer ones
    now exist (unlike arbeitnow/wttj/workday's page/offset position). done=1
    once a window comes back empty (assume no listings remain that old);
    idles until rewalk_after_days, then restarts from today."""
    config = load_search_config()
    bf = config.get("francetravail_backfill") or {}
    if not bf.get("enabled", True):
        return {"skipped": "disabled"}
    db.init_db()
    with db.connect() as conn:
        state = db.get_source_fetch_state(conn, "francetravail_backfill")

    if state and not force:
        if state["done"]:
            rewalk_hours = bf.get("rewalk_after_days", 7) * 24
            if not state["last_attempted_at"] or _hours_since(state["last_attempted_at"]) < rewalk_hours:
                return {"skipped": "caught up, idling"}
            cursor = None  # time to re-walk from today
        else:
            interval = bf.get("fetch_interval_hours", 168)
            if state["last_attempted_at"] and _hours_since(state["last_attempted_at"]) < interval:
                return {"skipped": "not due yet"}
            cursor = state["cursor"] or None
    else:
        cursor = state["cursor"] if (state and not state["done"] and state["cursor"]) else None

    ft = config.get("francetravail") or {}
    departements = ft.get("departements", francetravail.IDF_DEPARTEMENTS)
    queries = ft.get("queries") or [config["query"]]
    window_days = bf.get("window_days", 90)

    jobs: list = []
    next_cursor = cursor
    reached_end = True
    with fetch_diag.run_tracking() as tracker:
        for q in queries:
            q_jobs, next_cursor, q_reached_end = francetravail.fetch_before(
                q, departements, cursor, window_days=window_days)
            jobs += q_jobs
            reached_end = reached_end and q_reached_end

    with db.connect() as conn:
        kept = _persist_jobs(conn, config, jobs)
        db.record_backfill_progress(conn, "francetravail_backfill", next_cursor, reached_end, len(jobs))
        tracker.flush(conn)
    _log_backfill(f"francetravail: {len(jobs)} jobs fetched across {len(queries)} queries, "
                  f"{len(kept)} kept, window_ending={cursor or 'now'}, reached_end={reached_end}")
    return {"fetched": len(jobs), "kept": len(kept), "reached_end": reached_end}


def backfill_linkedin_wide(force: bool = False) -> dict:
    """No cursor needed -- calls linkedin.fetch with a much larger recent_hours
    (config's linkedin_backfill.wide_recent_hours, e.g. 720 vs. the regular
    poll's 168) to occasionally catch postings a narrower window missed.
    Keyed 'linkedin_backfill' purely for due-gating via the existing _is_due;
    cursor/done stay at their defaults, unused."""
    config = load_search_config()
    bf = config.get("linkedin_backfill") or {}
    if not bf.get("enabled", True):
        return {"skipped": "disabled"}
    li = config.get("linkedin") or {}
    if not li.get("enabled"):
        return {"skipped": "linkedin disabled"}
    db.init_db()
    with db.connect() as conn:
        if not force and not _is_due(conn, "linkedin_backfill", config):
            return {"skipped": "not due yet"}

    queries = li.get("queries") or [config["query"]]
    with fetch_diag.run_tracking() as tracker:
        jobs = linkedin.fetch(
            queries=queries,
            locations=li.get("locations") or ["Paris, France"],
            max_pages=li.get("max_pages", 5),
            recent_hours=bf.get("wide_recent_hours", 720),
            max_retries=li.get("max_retries", 3),
            backoff_base=li.get("backoff_seconds", 2.0),
        )
        rg = li.get("regions") or {}
        if rg.get("enabled"):
            jobs += linkedin.fetch(
                queries=rg.get("queries") or queries,
                locations=rg.get("locations") or [],
                max_pages=rg.get("max_pages", 3),
                recent_hours=bf.get("wide_recent_hours", 720),
                max_retries=li.get("max_retries", 3),
                backoff_base=li.get("backoff_seconds", 2.0),
            )

    with db.connect() as conn:
        kept = _persist_jobs(conn, config, jobs)
        db.record_source_fetch(conn, "linkedin_backfill", len(jobs))
        tracker.flush(conn)
    _log_backfill(f"linkedin_wide: {len(jobs)} jobs fetched, {len(kept)} kept")
    return {"fetched": len(jobs), "kept": len(kept)}


_BACKFILL_FUNCS = {
    "arbeitnow": backfill_arbeitnow,
    "wttj": backfill_wttj,
    "eures": backfill_eures,
    "workday": backfill_workday,
    "francetravail": backfill_francetravail,
    "linkedin_wide": backfill_linkedin_wide,
}


def run_backfill(force: bool = False, day: str | None = None) -> dict:
    """Umbrella called by `jobhunter backfill` and the LaunchAgent (Wed/Sat/Sun).
    Splits the 6 streams across Saturday/Sunday (BACKFILL_GROUPS) rather than
    running everything in one sitting -- roughly balances request volume per
    day (arbeitnow+wttj+eures vs. workday+francetravail+linkedin_wide), and most
    companies don't post over the weekend anyway, so nothing timely is being
    delayed by spreading it out. `day` defaults to today's real weekday name
    (so a cron-triggered call auto-picks the right group); force=True ignores
    the day split and runs every stream regardless -- used for an immediate
    manual full sweep. Never lets one source's failure stop the others (same
    isolation principle as _gather)."""
    day = (day or datetime.now(timezone.utc).strftime("%A").lower())
    names = tuple(_BACKFILL_FUNCS) if force else BACKFILL_GROUPS.get(day, ())
    results = {}
    for name in names:
        try:
            results[name] = _BACKFILL_FUNCS[name](force=force)
        except Exception as exc:
            results[name] = {"error": str(exc)}
            _log_backfill(f"{name}: FAILED -- {exc!r}")
    return results


def _same_groups(pairs) -> list[set[int]]:
    """Connected groups of listings that are the same opening (union of the 'same' pairs)."""
    parent: dict[int, int] = {}

    def find(x):
        parent.setdefault(x, x)
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x
    for a, b in pairs:
        parent[find(a)] = find(b)
    groups: dict[int, set[int]] = {}
    for x in list(parent):
        groups.setdefault(find(x), set()).add(x)
    return list(groups.values())


def _group_hides(rows: list[dict]) -> tuple[int | None, list[int]]:
    """(original, ids to hide) for one group of the same opening. Only listings still visible
    take part, so a copy hidden earlier stays hidden and never becomes the original. The
    original is the one you acted on, then one with a CV, then the better location, then the
    newest (dupes.choose_original); a listing you acted on is never hidden, and nothing is
    hidden when no listing would stay visible."""
    visible = [r for r in rows if not r["filtered"]]
    if len(visible) < 2:
        return None, []
    original = dupes.choose_original(visible)
    return original, [r["id"] for r in visible if r["id"] != original and r["status"] not in dupes.ENGAGED]


def _job_rows(conn, ids) -> list[dict]:
    return [dict(db.get_job(conn, i)) for i in ids]


def _hide_duplicates_of(conn, seed: int, reason: str) -> int:
    """Hide every non-original copy in the group that `seed` belongs to (all 'same / high'
    pairs). Returns how many were hidden."""
    pairs = [(r["job_id_a"], r["job_id_b"]) for r in conn.execute(
        "SELECT job_id_a, job_id_b FROM duplicate_checks WHERE verdict = 'same' AND confidence = 'high'")]
    group = next((g for g in _same_groups(pairs) if seed in g), {seed})
    rows = _job_rows(conn, group)
    original, hide = _group_hides(rows)
    status = {r["id"]: r["status"] for r in rows}
    for jid in hide:
        db.set_llm_filter(conn, jid, f"duplicate of #{original} ({status[original]}) -- {reason}")
    return len(hide)


_AUTO_DEDUP_REASON = re.compile(r"^(llm dedup|duplicate of #\d+ \(\w+\) --)")


def plan_duplicate_repair(conn) -> dict:
    """What a one-off repair of earlier duplicate decisions would do, without doing it. Every
    copy that an automatic rule hid is treated as visible again, each group of the same
    opening (an LLM "same / high" verdict, or identical text) is resolved afresh by
    _group_hides, and the difference is the plan: `restore` is what comes back (jobs you acted
    on, copies whose original was hidden too) and `hide` maps each newly hidden copy to its
    original. A reason written by hand, or after a rule-based one, is never touched."""
    jobs = {r["id"]: dict(r) for r in conn.execute(
        "SELECT j.id, j.filtered, j.filter_reason, j.geo_tier, j.fetched_at, a.status "
        "FROM jobs j JOIN applications a ON a.job_id = j.id")}
    auto_hidden = {i for i, j in jobs.items() if j["filtered"] and _AUTO_DEDUP_REASON.match(j["filter_reason"] or "")}
    fresh = {i: {**j, "filtered": 0 if i in auto_hidden else j["filtered"]} for i, j in jobs.items()}

    same = {(r["job_id_a"], r["job_id_b"]) for r in conn.execute(
        "SELECT job_id_a, job_id_b FROM duplicate_checks WHERE verdict = 'same' AND confidence = 'high'")}
    checked = {(r["job_id_a"], r["job_id_b"]) for r in conn.execute("SELECT job_id_a, job_id_b FROM duplicate_checks")}
    for p in db.find_possible_duplicates(conn, with_overlap=True):
        pair = (min(p["a"], p["b"]), max(p["a"], p["b"]))
        if p["overlap"] >= dupes.SAME_OVERLAP and pair not in checked:
            same.add(pair)

    hidden_after: dict[int, int] = {}
    for group in _same_groups(same):
        original, hide = _group_hides([fresh[i] for i in group if i in fresh])
        hidden_after.update({jid: original for jid in hide})
    return {"restore": {i: jobs[i]["filter_reason"] for i in auto_hidden if i not in hidden_after},
            "hide": {i: o for i, o in hidden_after.items() if not jobs[i]["filtered"]},
            "retarget": {i: o for i, o in hidden_after.items() if i in auto_hidden},
            "status": {i: j["status"] for i, j in jobs.items()}}


def repair_duplicates(apply: bool = False) -> dict:
    """Plan (and with `apply`, carry out) the duplicate repair described in plan_duplicate_repair."""
    db.init_db()
    with db.connect() as conn:
        plan = plan_duplicate_repair(conn)
        if apply:
            status = plan["status"]
            for jid in plan["restore"]:
                db.set_filtered(conn, jid, False, "")
            for jid, original in plan["hide"].items():
                db.set_llm_filter(conn, jid, f"duplicate of #{original} ({status[original]}) "
                                             f"-- same posting, listed more than once")
            for jid, original in plan["retarget"].items():     # still hidden, now pointing at the right original
                db.set_filtered(conn, jid, True, f"duplicate of #{original} ({status[original]}) "
                                                 f"-- same posting, listed more than once")
    return plan


def check_duplicates(limit: int = 10) -> dict:
    """Settle possible-duplicate pairs (db.find_possible_duplicates with description overlap),
    caching each verdict so a pair is never re-checked, and hide the copy that is not the
    original. Identical text (dupes.SAME_OVERLAP) is the same posting without asking anyone, and
    so are the clear cases of dupes.rule_verdict; only the unsure rest goes to the LLM, `limit`
    pairs per run, pairs involving a job you act on first.
    Skips a pair where either side still lacks real JD content -- a title-only guess isn't
    reliable enough for a call this consequential. Run before tailoring, so a duplicate
    never gets a CV or a letter."""
    db.init_db()
    with db.connect() as conn:
        status = {r["job_id"]: r["status"] for r in conn.execute("SELECT job_id, status FROM applications")}
        already = {(r["job_id_a"], r["job_id_b"]) for r in conn.execute("SELECT job_id_a, job_id_b FROM duplicate_checks")}
        text_len = {r["id"]: r["n"] or 0 for r in conn.execute(
            "SELECT id, length(trim(description, ' ' || char(9, 10, 13))) AS n FROM jobs")}
        todo = []
        for p in db.find_possible_duplicates(conn, with_overlap=True):
            a, b = sorted((p["a"], p["b"]))
            if (a, b) in already:
                continue
            if text_len.get(a, 0) < _MIN_DESCRIPTION_CHARS or text_len.get(b, 0) < _MIN_DESCRIPTION_CHARS:
                continue
            live = any(status.get(i) in (*dupes.ENGAGED, "cv_ready", "shortlisted") for i in (a, b))
            todo.append((not live, -p["overlap"], a, b, p))
    todo.sort(key=lambda t: t[:4])

    checked = same = filtered = llm_calls = by_rule = 0
    quota_out = False
    for _, _, a, b, p in todo:
        ov = p["overlap"]
        rule = dupes.rule_verdict(p) if ov < dupes.SAME_OVERLAP else None
        if ov >= dupes.SAME_OVERLAP:
            result = {"verdict": "same", "confidence": "high",
                      "reason": f"the descriptions are {ov:.0%} identical"}
        elif rule:
            result = rule
            by_rule += 1
        elif llm_calls >= limit or quota_out or not provider.available():
            continue
        else:
            llm_calls += 1
            with db.connect() as conn:
                job_a = db.job_from_row(db.get_job(conn, a))
                job_b = db.job_from_row(db.get_job(conn, b))
            try:
                result = llm_dedup.compare(job_a, job_b)
            except Exception as exc:
                print(f"  dedup warn: #{a} vs #{b} failed: {exc}")
                quota_out = "session limit" in str(exc)    # the rest of this run would fail the same way
                continue
        checked += 1
        with db.connect() as conn:
            db.record_duplicate_check(conn, a, b, result["verdict"], result["confidence"], result["reason"])
            if result["verdict"] == "same" and result["confidence"] == "high":
                same += 1
                filtered += _hide_duplicates_of(conn, a, result["reason"])
    return {"checked": checked, "same": same, "filtered": filtered, "by_rule": by_rule}


def enrich_one(job_id: int) -> dict:
    """Fetch the full description for one job, store it, and re-score with that content
    (title-only scoring becomes content-aware once the JD lands -- this can also move a
    job into/out of the Filtered bucket, e.g. a '5+ years' requirement only visible in
    the body)."""
    db.init_db()
    with db.connect() as conn:
        row = db.get_job(conn, job_id)
        if not row:
            return {"job_id": job_id, "error": "not found"}
        source, ext, url = row["source"], row["external_id"], row["url"]
        title, company = row["title"], row["company"]
    apply_url = ""
    with fetch_diag.run_tracking() as tracker:
        if source == "eures":
            detail = eures.fetch_detail(ext)
            apply_url = detail.get("apply_url", "")
            text = (enrich.fetch_full_text("generic", ext, apply_url) if apply_url else "") or detail.get("description", "")
        else:
            text = enrich.fetch_full_text(source, ext, url)
    if apply_url:
        with db.connect() as conn:
            db.set_apply_url(conn, job_id, apply_url)
    if not text:
        with db.connect() as conn:
            db.bump_enrich_attempts(conn, job_id)
            tracker.flush(conn)
        return {"job_id": job_id, "enriched": False}
    jd_path = jd_store.save_jd(source=source, external_id=ext, title=title, company=company,
                                url=url, description=text)
    config = load_search_config()
    location = row["location"] or ""
    # Confirm remote from the JD text for sources whose search-side remote filter
    # isn't trustworthy (see match.detect_remote_from_text). Only acts when location
    # doesn't already say remote -- wttj already tags this at fetch time.
    if not match.detect_remote_from_text(location) and match.detect_remote_from_text(text):
        location = f"{location} - Remote" if location else "Remote"
    detected = lang.detect(text) or lang.detect(title, min_hits=2)
    with db.connect() as conn:
        db.set_description(conn, job_id, text)
        if detected and detected != (row["language"] or ""):
            db.set_language(conn, job_id, detected)
        if location != (row["location"] or ""):
            conn.execute("UPDATE jobs SET location = ? WHERE id = ?", (location, job_id))
        job = db.job_from_row(db.get_job(conn, job_id))
        cfg = {**config, "_active_rules": [dict(r) for r in db.active_rules(conn)]}
        s = match.screen(job, cfg)
        db.update_screening(conn, job_id, s.score, s.reasons, filtered=s.filtered,
                            filter_reason=s.filter_reason, seniority=s.seniority,
                            min_years=s.min_years, role_category=s.role_category)
        conn.execute("UPDATE jobs SET geo_tier = ? WHERE id = ?",
                     (match.geo_tier(job.location, config), job_id))
    if not s.filtered:
        # Keep a copy of the JD right next to where the tailored CV will land,
        # so both are in one place for later analysis.
        out_dir = cv_engine.CV_OUT_DIR / f"{job_id}-{cv_engine._slug(company)}"
        out_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy(jd_path, out_dir / "jd.txt")
    return {"job_id": job_id, "enriched": True, "chars": len(text),
            "score": s.score, "filtered": s.filtered}


def enrich_pending(limit: int = 20) -> dict:
    """Enrich engaged jobs (interested / past 'new') that lack a full description."""
    db.init_db()
    with db.connect() as conn:
        pending = [dict(r) for r in db.jobs_needing_enrichment(conn, limit)]
    enriched = 0
    for r in pending:
        try:
            if enrich_one(r["id"]).get("enriched"):
                enriched += 1
        except Exception as exc:
            print(f"  enrich warn: job {r['id']} failed: {exc}")
    return {"candidates": len(pending), "enriched": enriched}


def enrich_new(job_ids: list[int]) -> dict:
    """Enrich every job from this run's fresh crop that still lacks a real description
    (LinkedIn guest cards and SmartRecruiters give none up front; WTTJ's profile field
    is sometimes empty). Unlike enrich_pending this isn't gated on engagement -- every
    new posting gets its full JD saved locally, which is what backs the rule-score
    content signal, the LLM judge, and any downstream corpus (e.g. embeddings) built
    from the DB. Throttled since it now includes LinkedIn's guest endpoint
    unconditionally rather than only for jobs you've engaged with."""
    db.init_db()
    with db.connect() as conn:
        pending = [dict(r) for r in db.jobs_by_id_needing_enrichment(conn, job_ids)]
    enriched = 0
    for i, r in enumerate(pending):
        if i:
            time.sleep(1.0)
        try:
            if enrich_one(r["id"]).get("enriched"):
                enriched += 1
        except Exception as exc:
            print(f"  enrich warn: job {r['id']} failed: {exc}")
    return {"candidates": len(pending), "enriched": enriched}


# Below this, there's not enough real JD text to judge on -- title/company alone
# (LinkedIn guest cards, thin WTTJ profiles) makes the LLM guess rather than assess,
# and that guess tends to read as more confident/optimistic than it should.
_MIN_DESCRIPTION_CHARS = 100


_PROBE_RETRY_RESULT = "probe failed -- will retry"


def _maybe_discover_ats(conn, company: str) -> None:
    """Once a company has a good/strong verdict, see if it already runs a public
    ATS board we could fetch from directly instead of relying on LinkedIn/HelloWork
    scraping. A hit is added to companies.yaml (and recorded on its target_companies
    row); a definite miss is probed only once, but a failed probe is retried on the
    company's next good verdict. Probe errors go to fetch_diag."""
    known = {c["name"].strip().lower() for c in load_companies()}
    if company.strip().lower() in known:
        return
    added = db.add_target_company(conn, company)
    row = conn.execute(
        "SELECT id, last_result FROM target_companies WHERE LOWER(name) = LOWER(?)", (company,)
    ).fetchone()
    if not added and row["last_result"] != _PROBE_RETRY_RESULT:
        return  # already probed or on the manual checklist -- don't re-probe every good verdict
    with fetch_diag.run_tracking() as tracker:
        try:
            hit = ats_discovery.probe(company)
            if hit:
                add_company(company, hit.ats, hit.token)
                result = (f"auto-added to companies.yaml: {hit.ats} board, token={hit.token}, "
                          f"{hit.postings} postings")
            else:
                result = "no ATS match found (auto-probed)"
        except Exception as exc:
            fetch_diag.track("ats_discovery", "probe_failed", detail=str(exc)[:200], company=company)
            result = _PROBE_RETRY_RESULT
    db.mark_company_checked(conn, row["id"], result)
    tracker.flush(conn)


def _record_failure(source: str, reason: str, detail: str, company: str = "") -> None:
    """One-off fetch_diag record for a failure outside any run_tracking() block."""
    with fetch_diag.run_tracking() as tracker:
        fetch_diag.track(source, reason, detail=detail, company=company)
    with db.connect() as conn:
        tracker.flush(conn)


def _judge_failure_reason(exc: Exception) -> str:
    if isinstance(exc, subprocess.TimeoutExpired):
        return "judge_timeout"
    if isinstance(exc, provider.LLMUnavailable):
        return "judge_llm_unavailable"
    if isinstance(exc, ValueError):   # includes json.JSONDecodeError
        return "judge_bad_output"
    return "judge_error"


def judge_one(job_id: int) -> dict:
    """LLM fit-judge one job; store score/verdict/reasons on the job. A skip or an
    LLM failure is recorded via fetch_diag under a `judge_*` reason (failures re-raise)."""
    db.init_db()
    with db.connect() as conn:
        row = db.get_job(conn, job_id)
        if not row:
            return {"job_id": job_id, "error": "not found"}
        job = db.job_from_row(row)
        profile = db.current_profile(conn)
    if len((job.description or "").strip()) < _MIN_DESCRIPTION_CHARS:
        _record_failure(job.source, "judge_skipped_short", f"#{job_id}", job.company)
        return {"job_id": job_id, "skipped": "no real JD content yet"}
    try:
        result = llm_judge.judge(job, preferences=profile["text"] if profile else "")
    except Exception as exc:
        _record_failure(job.source, _judge_failure_reason(exc), f"#{job_id} {exc}"[:200], job.company)
        raise
    with db.connect() as conn:
        db.set_llm_judgment(conn, job_id, result["score"], result["verdict"], result["reasons"])
        if result.get("seniority") or result.get("min_years") is not None:
            db.set_seniority(conn, job_id, result.get("seniority", ""), result.get("min_years"))
        if result["verdict"] == "weak":
            # A weak verdict is a more informed signal than the rule score that got it
            # onto the board in the first place -- auto-hide it like any other filter.
            db.set_llm_filter(conn, job_id, "llm judge: weak fit")
        elif result["verdict"] in ("good", "strong"):
            _maybe_discover_ats(conn, job.company)
    return {"job_id": job_id, **result}


_JUNIOR_MIN_SCORE_REASON = "score<"
_LLM_WEAK_FILTER_REASON = "llm judge: weak fit"
_SCORE_REASON_RE = re.compile(r"^score<\d+$")


def _only_stale_gate_reasons(reason: str) -> bool:
    """True if every '; '-joined flag in a filter_reason is one a rejudge can make
    moot (the old weak verdict, or the old rule-based min_score gate) -- i.e. safe
    to unhide on an improved verdict. A job also blocked by anything else (a
    citizenship hard disqualifier, a learned rule, ...) must stay filtered."""
    parts = [p.strip() for p in reason.split(";") if p.strip()]
    return all(p == _LLM_WEAK_FILTER_REASON or _SCORE_REASON_RE.match(p) for p in parts)


def _rejudge_weak_verdicts(where_sql: str, params: tuple, limit: int | None) -> dict:
    """Shared engine behind rejudge_juniors/rejudge_category: rejudge every
    llm_verdict='weak' job matching an extra WHERE clause, unhiding on an improved
    verdict only if the old filter_reason was solely made-moot flags (see
    _only_stale_gate_reasons). Skips dismissed/interested jobs -- never overrides
    a human label."""
    label_filter = "AND COALESCE(user_label,'') NOT IN ('dismissed','interested')"
    with db.connect() as conn:
        weak_rows = conn.execute(
            f"SELECT id, filter_reason FROM jobs WHERE llm_verdict = 'weak' {where_sql} {label_filter}",
            params,
        ).fetchall()
    old_reason_by_id = {r["id"]: (r["filter_reason"] or "").strip() for r in weak_rows}
    ids = list(old_reason_by_id)
    if limit:
        ids = ids[:limit]

    rejudged = unfiltered = 0
    for jid in ids:
        result = judge_one(jid)
        rejudged += 1
        if (result.get("verdict") and result["verdict"] != "weak"
                and _only_stale_gate_reasons(old_reason_by_id[jid])):
            with db.connect() as conn:
                db.set_filtered(conn, jid, False, "")
            unfiltered += 1
    return {"rejudged": rejudged, "unfiltered": unfiltered}


def rejudge_juniors(limit: int | None = None) -> dict:
    """One-off catch-up for junior-titled postings screened/judged before the
    junior exemptions landed (match.py's min_score exemption, judge.py's
    'Junior/entry-level exception'). Two groups:
      * rule-filtered by the old min_score gate, never reached the LLM -- rescreen
        with match.screen() and unhide if the new (exempt) result says keep.
      * already judged 'weak' under the old, stricter judge prompt -- rejudge with
        judge_one() and unhide only if the new verdict isn't weak AND the job was
        filtered solely for the old weak verdict (never touches a job also filtered
        for an unrelated reason, e.g. a citizenship hard disqualifier).
    Skips dismissed/interested jobs entirely -- never overrides a human label."""
    db.init_db()
    config = load_search_config()
    label_filter = "AND COALESCE(user_label,'') NOT IN ('dismissed','interested')"

    with db.connect() as conn:
        pre_judge_rows = conn.execute(
            f"""SELECT * FROM jobs WHERE llm_score IS NULL AND filtered = 1
                AND seniority = 'junior' AND filter_reason LIKE ? {label_filter}""",
            (f"%{_JUNIOR_MIN_SCORE_REASON}%",),
        ).fetchall()

    unfiltered = 0
    for row in pre_judge_rows:
        job = db.job_from_row(row)
        s = match.screen(job, config)
        if not s.filtered:
            with db.connect() as conn:
                db.update_screening(conn, row["id"], s.score, s.reasons, filtered=False,
                                    filter_reason="", seniority=s.seniority,
                                    min_years=s.min_years, role_category=s.role_category)
            unfiltered += 1

    weak = _rejudge_weak_verdicts("AND seniority = 'junior'", (), limit)
    unfiltered += weak["unfiltered"]
    return {"rescreened": len(pre_judge_rows), "rejudged": weak["rejudged"], "unfiltered": unfiltered}


def rejudge_category(role_category: str, limit: int | None = None) -> dict:
    """One-off catch-up: rejudge every job in a role_category that's currently
    judged 'weak', for after a judge-prompt or scoring-config change that should
    apply retroactively (e.g. treating Computer Vision as a co-equal specialization
    rather than an off-target domain, or expanding role_categories coverage via
    rescreen_all). Same unfilter-safety rule as rejudge_juniors --
    only unhides a job whose old filter_reason was solely stale weak-verdict/
    score-gate flags. Skips dismissed/interested jobs."""
    db.init_db()
    return _rejudge_weak_verdicts("AND role_category = ?", (role_category,), limit)


def backfill_languages() -> dict:
    """One-off catch-up: set jobs.language from each job's own text where the
    detector is confident, overriding a source label that disagrees (labels are
    unreliable). Jobs the detector can't decide keep whatever they had."""
    db.init_db()
    with db.connect() as conn:
        rows = conn.execute("SELECT id, title, description, language FROM jobs").fetchall()
        set_new = changed = 0
        for r in rows:
            detected = lang.detect(r["description"] or "") or lang.detect(r["title"] or "", min_hits=2)
            if not detected or detected == (r["language"] or ""):
                continue
            if r["language"]:
                changed += 1
            else:
                set_new += 1
            db.set_language(conn, r["id"], detected)
    return {"checked": len(rows), "newly_set": set_new, "label_overridden": changed}


def rescreen_all() -> dict:
    """Re-run rule-based screening for every stored job against the *current*
    config -- for catching up after a role_categories/category_weights change
    (e.g. expanding Computer Vision's keyword coverage) that should have
    applied retroactively. Jobs the LLM has already judged (llm_score set) keep
    their score/filtered status untouched -- the LLM verdict is the authoritative
    signal there (see judge_one/set_llm_filter), a rule-score refresh must never
    override it -- only their role_category label is refreshed (cosmetic, changes
    only the dashboard's Category column). Pre-judgment jobs get a full rescreen:
    score, reasons, filtered, role_category."""
    db.init_db()
    config = load_search_config()

    with db.connect() as conn:
        rows = conn.execute("SELECT * FROM jobs").fetchall()

    rescreened = unfiltered = newly_filtered = recategorized = 0
    category_counts: dict[str, int] = {}
    for row in rows:
        job = db.job_from_row(row)
        s = match.screen(job, config)
        if row["llm_score"] is None:
            if (row["score"], bool(row["filtered"]), row["role_category"]) == \
                    (s.score, s.filtered, s.role_category):
                continue
            was_filtered = bool(row["filtered"])
            with db.connect() as conn:
                db.update_screening(conn, row["id"], s.score, s.reasons, filtered=s.filtered,
                                    filter_reason=s.filter_reason, seniority=s.seniority,
                                    min_years=s.min_years, role_category=s.role_category)
            rescreened += 1
            if was_filtered and not s.filtered:
                unfiltered += 1
            elif not was_filtered and s.filtered:
                newly_filtered += 1
        elif row["role_category"] != s.role_category:
            with db.connect() as conn:
                conn.execute("UPDATE jobs SET role_category = ? WHERE id = ?",
                            (s.role_category, row["id"]))
            recategorized += 1
        else:
            continue
        category_counts[s.role_category] = category_counts.get(s.role_category, 0) + 1

    return {"rescreened": rescreened, "unfiltered": unfiltered, "newly_filtered": newly_filtered,
            "recategorized": recategorized, "category_counts": category_counts}


def _permanently_unfetchable(row) -> bool:
    """True once a job has exhausted every enrichment retry (see MAX_ENRICH_ATTEMPTS)
    and still has no real JD text -- it will never pass judge_one's description-length
    gate, so leaving it in the queue would just have it silently reoccupy a limit slot
    every single run, forever, ahead of anything genuinely judgeable."""
    return (not row["description_full"]
            and (row["enrich_attempts"] or 0) >= db.MAX_ENRICH_ATTEMPTS)


def _too_short_to_judge(row) -> bool:
    return len((row["description"] or "").strip()) < _MIN_DESCRIPTION_CHARS


def judge_all(min_score: int = 40, limit: int | None = None) -> dict:
    """Judge every stored job at/above a rule-score threshold that isn't judged yet.
    Jobs without real JD content (see judge_one's _MIN_DESCRIPTION_CHARS gate) --
    still too short, or permanently unfetchable (enrichment exhausted) -- are excluded
    from the queue entirely rather than skipped call-by-call: a permanently-unfetchable
    high-score job would otherwise sit at the front of the score-ordered queue forever,
    crowding out real candidates, and a short one would log a skip every run."""
    db.init_db()
    with db.connect() as conn:
        rows = [r for r in db.list_jobs(conn, min_score=min_score)
                if r["llm_score"] is None and not _permanently_unfetchable(r)
                and not _too_short_to_judge(r)]
    if limit:
        rows = rows[:limit]
    judged = 0
    skipped = 0
    for r in rows:
        try:
            result = judge_one(r["id"])
            if result.get("skipped"):
                skipped += 1
                print(f"  judged #{r['id']}: skipped ({result['skipped']})")
            else:
                judged += 1
                print(f"  judged #{r['id']}: {result['verdict']} ({result['score']})")
        except Exception as exc:
            print(f"  judge warn: job {r['id']} failed: {exc}")
    return {"candidates": len(rows), "judged": judged, "skipped_no_description": skipped}


def _judge_context(row) -> str | None:
    """The fit-judge's own verdict/reasons for this job, formatted as background
    for the tailor/cover-letter prompts -- already computed and stored on the
    job by judge_one, reused here rather than re-derived from scratch."""
    if not row["llm_verdict"]:
        return None
    return f"Rated '{row['llm_verdict']}' fit ({row['llm_score']}/100): {row['llm_reasons']}"


def _cv_text_for_letter(conn, job_id: int) -> str | None:
    """Text of the newest CV version that has both a PDF and a readable .tex -- the
    one the dashboard links, unless that is a PDF-only upload, in which case the
    newest version with a .tex. None if the job has no such CV yet."""
    for art in db.list_cv_artifacts(conn, job_id):
        tex = Path(art["tex_path"]) if art["tex_path"] else None
        if art["pdf_path"] and tex and tex.exists():
            return tailored_cv_text(tex)
    return None


def _letter_language(conn, job_id: int, job) -> str:
    """The letter follows the CV it accompanies; without one, the posting's language."""
    for art in db.list_cv_artifacts(conn, job_id):
        tex = Path(art["tex_path"]) if art["tex_path"] else None
        if art["pdf_path"] and tex and tex.exists():
            return art["lang"] or "en"
    return lang.job_language(job.title, job.description, job.language)


def cover_one(job_id: int) -> dict:
    """Draft a cover letter for one job, grounded in its tailored CV when there is
    one (else the full base CV), in that CV's language; store the file path on the
    application."""
    db.init_db()
    with db.connect() as conn:
        row = db.get_job(conn, job_id)
        if not row:
            return {"job_id": job_id, "error": "not found"}
        job = db.job_from_row(row)
        cv_text = _cv_text_for_letter(conn, job_id)
        language = _letter_language(conn, job_id, job)
        home = conn.execute("SELECT homepage FROM target_companies WHERE lower(name) = lower(?)",
                            (job.company,)).fetchone()
    company_text = cover_letter.fetch_company_text(home["homepage"]) if home and home["homepage"] else ""
    out_dir = cv_engine.CV_OUT_DIR / f"{job_id}-{cv_engine._slug(job.company)}"
    with fetch_diag.run_tracking() as tracker:
        path = cover_letter.draft_to_file(job, out_dir, judge_context=_judge_context(row),
                                          cv_text=cv_text, language=language, company_text=company_text)
    with db.connect() as conn:
        db.set_cover_letter(conn, job_id, str(path))
        tracker.flush(conn)
    return {"job_id": job_id, "cover_letter": str(path), "lang": language}


DEFAULT_PAGES = 1     # page count of a CV made without an explicit choice (daily run, dashboard)


def tailor_one(job_id: int, auto: bool = False, language: str | None = None,
               pages: int | None = None) -> dict:
    """Tailor + compile a CV for one job, record it, and mark the job cv_ready.
    `auto=True` (daily_run's unsupervised path) also enforces the exact page
    count -- see cv_engine.tailor_job. `language` ("en" or "fr") overrides the
    language detected from the posting (the dashboard's switch to the other one).
    `pages` (1 or 2) picks the one-page or two-page CV; default DEFAULT_PAGES."""
    pages = pages or DEFAULT_PAGES
    db.init_db()
    with db.connect() as conn:
        row = db.get_job(conn, job_id)
        if not row:
            return {"job_id": job_id, "error": "not found"}
        job = db.job_from_row(row)

    out_dir = cv_engine.CV_OUT_DIR / f"{job_id}-{cv_engine._slug(job.company)}"
    with _tailor_lock(out_dir) as acquired:
        if not acquired:
            return {"job_id": job_id, "skipped": "another run is already tailoring this job"}
        if auto:
            # Callers check needs_tailoring before calling; a run that held the lock
            # in between may have finished the job already.
            with db.connect() as conn:
                if not db.needs_tailoring(conn, job_id):
                    return {"job_id": job_id, "skipped": "already tailored"}
        return _tailor_and_record(job_id, auto, row, job, language, pages=pages)


def refit_one(job_id: int) -> dict:
    """Rebuild a job's newest CV from the LLM answer and summary saved with it (no LLM call):
    the way to apply a changed fit rule or layout to an existing CV. A CV made by the keyword
    fallback, or before plans were saved, has nothing to reuse and is skipped."""
    db.init_db()
    with db.connect() as conn:
        row = db.get_job(conn, job_id)
        if not row:
            return {"job_id": job_id, "error": "not found"}
        job = db.job_from_row(row)
        latest = next((a for a in db.list_cv_artifacts(conn, job_id) if a["pdf_path"] and a["tex_path"]), None)
        plan = cv_engine.load_plan(latest["tex_path"]) if latest and latest["origin"] == "ai" else None
    if plan is None:
        return {"job_id": job_id, "skipped": "no saved selection to reuse"}
    out_dir = cv_engine.CV_OUT_DIR / f"{job_id}-{cv_engine._slug(job.company)}"
    with _tailor_lock(out_dir) as acquired:
        if not acquired:
            return {"job_id": job_id, "skipped": "another run is already tailoring this job"}
        return _tailor_and_record(job_id, True, row, job, plan["language"], stored=plan,
                                  pages=plan.get("pages", 2))


@contextmanager
def _tailor_lock(out_dir: Path):
    """Non-blocking per-job file lock (yields whether it was acquired), so the daily
    run and the hourly sweep can't tailor the same job at once and clobber its files."""
    out_dir.mkdir(parents=True, exist_ok=True)
    with open(out_dir / ".tailor.lock", "w") as lock_file:
        try:
            fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            fcntl.flock(lock_file, fcntl.LOCK_UN)


def _tailor_and_record(job_id: int, auto: bool, row, job, language: str | None = None,
                       stored: dict | None = None, pages: int = 2) -> dict:
    extra = {"stored": stored} if stored else {}
    if pages != 2:
        extra["pages"] = pages
    with fetch_diag.run_tracking() as tracker:
        result = cv_engine.tailor_job(
            job, job_id, auto=auto, judge_context=_judge_context(row),
            role_category=row["role_category"] or "", language=language, **extra)
    tex_path, pdf_path, note = result.tex_path, result.pdf_path, result.note

    with db.connect() as conn:
        # An auto retry that falls back again would only pile an identical keyword-fallback
        # CV on the one already recorded (needs_tailoring is true while one exists).
        repeat_fallback = (auto and result.fallback and bool(db.list_cv_artifacts(conn, job_id))
                           and db.needs_tailoring(conn, job_id))
        if not repeat_fallback:
            db.add_cv_artifact(conn, job_id, str(tex_path), str(pdf_path or ""),
                               base_version=cv_engine.base_cv_path(result.lang, pages).name,
                               origin="ai", note=note, lang=result.lang)
            if pdf_path:
                db.mark_cv_ready(conn, job_id)
        tracker.flush(conn)
    if repeat_fallback:
        for stale in (tex_path, pdf_path, tex_path.with_suffix(".compile.log")):
            if stale:
                stale.unlink(missing_ok=True)
    return {
        "job_id": job_id,
        "tex": str(tex_path),
        "pdf": str(pdf_path) if pdf_path else None,
        "compiled": pdf_path is not None,
        "note": note,
        "lang": result.lang,
        "fallback": result.fallback,
        "unchanged": repeat_fallback,
    }


def import_revised_cv(job_id: int, pdf: "Path | bytes", tex: "Path | None" = None) -> dict:
    """Store a human-revised CV against a job. It becomes the active CV (latest-wins)
    without touching the AI versions, which stay on disk. `pdf` is a path or raw bytes."""
    from pathlib import Path
    import shutil
    db.init_db()
    with db.connect() as conn:
        row = db.get_job(conn, job_id)
        if not row:
            return {"job_id": job_id, "error": "not found"}
        company = row["company"]

    out_dir = cv_engine.CV_OUT_DIR / f"{job_id}-{cv_engine._slug(company)}"
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = _timestamp()
    pdf_dest = out_dir / f"revised-{stamp}.pdf"
    if isinstance(pdf, (bytes, bytearray)):
        pdf_dest.write_bytes(pdf)
    else:
        shutil.copy(Path(pdf), pdf_dest)

    tex_dest = ""
    if tex is not None:
        tex_dest_path = out_dir / f"revised-{stamp}.tex"
        shutil.copy(Path(tex), tex_dest_path)
        tex_dest = str(tex_dest_path)

    with db.connect() as conn:
        db.add_cv_artifact(conn, job_id, tex_dest, str(pdf_dest),
                           base_version="revised", origin="revised")
        db.mark_cv_ready(conn, job_id)
    return {"job_id": job_id, "pdf": str(pdf_dest), "tex": tex_dest or None, "origin": "revised"}


def _timestamp() -> str:
    """A filesystem-safe timestamp. Isolated so tests can monkeypatch it deterministically."""
    from datetime import datetime
    return datetime.now().strftime("%Y%m%d-%H%M%S")
