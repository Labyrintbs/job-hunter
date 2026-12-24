from __future__ import annotations

import argparse
import json
from pathlib import Path

from . import db, export as export_mod, jd_store, learn, market_trend, schedule
from .config import DB_PATH, load_search_config
from .llm import provider
from .notify import dispatch as notify_dispatch
from .pipeline import (backfill_languages, cover_one, daily_run, enrich_one, enrich_pending, import_revised_cv,
                       judge_all, judge_one, process_backlog, rejudge_category, rejudge_juniors,
                       refit_one, repair_duplicates, rescreen_all, run_backfill, run_fetch, tailor_one)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="jobhunter", description="Paris ML job hunter")
    sub = parser.add_subparsers(dest="command", required=True)

    p_fetch = sub.add_parser("fetch", help="fetch + score + store new jobs")
    p_fetch.add_argument("--force", action="store_true",
                         help="bypass each source's fetch_interval_hours and fetch everything now")
    sub.add_parser("init", help="create the database")

    p_backfill = sub.add_parser(
        "backfill",
        help="deep sweep split across Sat/Sun: arbeitnow/wttj/workday full-depth "
             "walk, francetravail resumable date-window walk, linkedin wide-window pass")
    p_backfill.add_argument("--force", action="store_true",
                            help="run every stream now regardless of day/due-check")

    p_list = sub.add_parser("list", help="list stored jobs")
    p_list.add_argument("--status", default=None)
    p_list.add_argument("--min-score", type=int, default=0)
    p_list.add_argument("--filtered", action="store_true", help="show the auto-hidden Filtered bucket")
    p_list.add_argument("--dismissed", action="store_true", help="show jobs you explicitly dismissed")
    p_list.add_argument("--stale", action="store_true", help="show only stale/ghost jobs (not seen recently)")

    p_fb = sub.add_parser("feedback", help="record your judgment on a job")
    p_fb.add_argument("job_id", type=int)
    p_fb.add_argument("--label", choices=["interested", "dismissed", "clear"], required=True)
    p_fb.add_argument("--reasons", default="", help="comma tags for dismissal (e.g. too_senior,location)")

    p_tailor = sub.add_parser("tailor", help="generate + compile a tailored CV")
    p_tailor.add_argument("job_id", type=int)
    p_tailor.add_argument("--pages", type=int, choices=[1, 2], default=None,
                          help="1 = one-page CV from the condensed master, 2 = two pages (default 1)")

    p_general = sub.add_parser(
        "tailor-general",
        help="CV for no particular posting (job fair): no summary, one per focus in "
             "templates/general_briefs.yaml, or a custom --brief")
    p_general.add_argument("presets", nargs="*", help="preset names (default: all of them)")
    p_general.add_argument("--lang", choices=["en", "fr", "both"], default="en")
    p_general.add_argument("--pages", type=int, choices=[1, 2], default=2,
                           help="1 builds one-page CVs from the condensed master (default 2)")
    p_general.add_argument("--refit", action="store_true",
                           help="rebuild from the newest saved plan of each (no LLM call), after a layout change")
    p_general.add_argument("--name", help="folder name for a custom brief")
    p_general.add_argument("--brief", help="a custom brief, in place of a preset")
    p_general.add_argument("--brief-file", help="read the custom brief from this file")

    p_judge = sub.add_parser("judge", help="LLM fit-judge jobs")
    p_judge.add_argument("job_id", type=int, nargs="?", help="omit to judge all above --min-score")
    p_judge.add_argument("--min-score", type=int, default=40)
    p_judge.add_argument("--limit", type=int, default=None)

    p_cover = sub.add_parser("cover", help="draft a cover letter (LLM)")
    p_cover.add_argument("job_id", type=int)

    p_enrich = sub.add_parser("enrich", help="fetch full descriptions for engaged jobs")
    p_enrich.add_argument("job_id", type=int, nargs="?", help="omit to enrich all pending engaged jobs")
    p_enrich.add_argument("--limit", type=int, default=20)

    p_cv = sub.add_parser("cv", help="manage CV versions (upload your revised CV / list versions)")
    p_cv.add_argument("action", choices=["upload", "list"])
    p_cv.add_argument("job_id", type=int)
    p_cv.add_argument("--pdf", help="path to your revised PDF (for upload)")
    p_cv.add_argument("--tex", help="path to your revised .tex (optional)")

    p_prep = sub.add_parser("prep", help="interview preparation: question datasets and review")
    p_prep.add_argument("action", choices=["import", "import-notes", "list", "report"])
    p_prep.add_argument("--file", help="one dataset YAML (default: every file in jobhunter/prep/bank/)")
    p_prep.add_argument("--session", type=int, help="report: also list this session's answers (default: the latest)")

    sub.add_parser("llm-status", help="show active LLM provider, fallback setting, and available backends")
    p_llm_use = sub.add_parser("llm-use", help="switch the active LLM provider (claude | gemini) persisted in SQLite")
    p_llm_use.add_argument("provider", choices=list(provider.PROVIDERS), nargs="?",
                           help="provider to activate (omit to only change --fallback)")
    p_llm_use.add_argument("--fallback", dest="fallback", action="store_true", default=None,
                           help="auto-retry on the other CLI provider if the active one fails")
    p_llm_use.add_argument("--no-fallback", dest="fallback", action="store_false",
                           help="disable cross-provider auto-fallback")
    p_llm_use.add_argument("--gemini-3p-fallback", dest="gemini_3p_fallback", action="store_true", default=None,
                           help="retry on Google-subscription Claude (agy) when Gemini quota runs out")
    p_llm_use.add_argument("--no-gemini-3p-fallback", dest="gemini_3p_fallback", action="store_false",
                           help="disable Google-subscription Claude fallback on Gemini quota errors")
    p_baseline = sub.add_parser("llm-baseline", help="one tiny logged LLM call: the input tokens every call "
                                "pays before our own prompt (shown on the /usage page)")
    p_baseline.add_argument("--provider", choices=list(provider.PROVIDERS), default=None,
                            help="measure this provider instead of the active one")

    p_run = sub.add_parser("run", help="one scheduled run: fetch + judge new jobs (cron target)")
    p_run.add_argument("--no-judge", action="store_true")
    p_run.add_argument("--no-tailor", action="store_true",
                       help="skip auto-tailoring a CV + cover letter for non-weak-verdict jobs")
    p_run.add_argument("--tailor-limit", type=int, default=10,
                       help="max jobs auto-tailored per run (each cover letter is an LLM call)")
    p_run.add_argument("--force", action="store_true",
                       help="bypass each source's fetch_interval_hours and fetch everything now")

    p_cron = sub.add_parser("cron", help="manage the daily crontab entry")
    p_cron.add_argument("action", choices=["show", "install", "uninstall"], nargs="?", default="show")
    p_cron.add_argument("--time", default="08:00", help="HH:MM (default 08:00), used when --interval-hours is not given")
    p_cron.add_argument("--job", choices=["daily", "watchdog", "process", "market-snapshot", "backfill"],
                        default="daily", help="which crontab entry to manage")
    p_cron.add_argument("--interval-hours", type=int, default=None,
                        help="run every N hours instead of once at --time (e.g. 12 for twice a day); "
                             "for --job watchdog/process this is its interval, default 1")
    p_cron.add_argument("--no-judge", action="store_true",
                        help="--job daily only: skip this job's own inline judging (e.g. once a "
                             "separate, more frequent --job process cron already covers it)")
    p_cron.add_argument("--no-tailor", action="store_true",
                        help="--job daily only: skip this job's own inline auto-tailoring")

    p_process = sub.add_parser("process", help="judge + auto-tailor the whole backlog "
                               "(decoupled from fetch cadence, cron target)")
    p_process.add_argument("--judge-min-score", type=int, default=15)
    p_process.add_argument("--judge-limit", type=int, default=10)
    p_process.add_argument("--tailor-limit", type=int, default=10)
    p_process.add_argument("--dedup-limit", type=int, default=10)

    p_rejudge_juniors = sub.add_parser("rejudge-juniors", help="one-off catch-up: rescreen/"
                                       "rejudge junior-titled postings screened or judged "
                                       "before the junior fit exemptions landed")
    p_rejudge_juniors.add_argument("--limit", type=int, default=None,
                                   help="cap how many already-judged jobs get a fresh LLM call")

    sub.add_parser("languages", help="one-off catch-up: set each job's French/English language "
                                     "from its own text (source labels are unreliable)")

    p_refit = sub.add_parser("refit", help="rebuild CVs from the LLM answer saved with each (no LLM call), "
                             "e.g. after a change to the fit rules or the layout")
    p_refit.add_argument("job_ids", type=int, nargs="*")
    p_refit.add_argument("--all", action="store_true", help="every visible cv_ready job")

    p_dedup_repair = sub.add_parser("dedup-repair", help="one-off: un-hide jobs you acted on that the old "
                                    "duplicate rule hid, and hide open copies of known duplicates "
                                    "(prints the plan; changes nothing without --apply)")
    p_dedup_repair.add_argument("--apply", action="store_true")

    sub.add_parser("rescreen-all", help="one-off catch-up: re-run rule-based screening for "
                                        "every stored job against the current config (e.g. "
                                        "after a role_categories/category_weights change)")

    p_rejudge_category = sub.add_parser("rejudge-category", help="one-off catch-up: rejudge "
                                        "every 'weak'-verdict job in a role_category (NLP/CV/"
                                        "AI/ML-DL/PM) after a judge-prompt or scoring change")
    p_rejudge_category.add_argument("category", help="role_category value, e.g. CV")
    p_rejudge_category.add_argument("--limit", type=int, default=None)

    p_watchdog = sub.add_parser("watchdog", help="self-heal: refetch if the last run is "
                                "older than --max-gap-hours (cron target)")
    # Should stay comfortably above half the main cron's interval (12h by default) so
    # this doesn't fire at every cycle's midpoint and turn "every 12h" into "every 6h".
    p_watchdog.add_argument("--max-gap-hours", type=float, default=15.0)

    p_notify = sub.add_parser("notify", help="send a digest of current top jobs to configured channels")
    p_notify.add_argument("--min-score", type=int, default=None, help="override notifications.min_score")

    sub.add_parser("market-snapshot", help="record today's France Travail IT/CS "
                   "market-demand counts (independent of the job-search pipeline)")

    p_rules = sub.add_parser("rules", help="learn / review filter rules from your feedback")
    p_rules.add_argument("action", choices=["list", "approve", "reject", "add"], default="list", nargs="?")
    p_rules.add_argument("rule_id", type=int, nargs="?", help="rule id for approve/reject")
    p_rules.add_argument("--show", choices=["all", "pending", "active"], default="all")
    p_rules.add_argument("--kind", choices=list(db.RULE_KINDS), help="for add")
    p_rules.add_argument("--value", help="for add")
    p_rules.add_argument("--weight", type=int, default=20)

    p_profile = sub.add_parser("profile", help="show / update the learned preference profile")
    p_profile.add_argument("action", choices=["show", "update"], default="show", nargs="?")

    sub.add_parser("metrics", help="screening calibration (false-negative rate, etc.)")

    p_fetch_diag = sub.add_parser("fetch-diag", help="recent fetch/enrich-phase drop/degradation counts (non-France misses, "
                                   "pagination caps hit, malformed records, failed JD fetches, ...)")
    p_fetch_diag.add_argument("--hours", type=int, default=24)

    p_export = sub.add_parser("export", help="export analytics views (CSV/JSON) for Grafana/Metabase")
    p_export.add_argument("--view", default="all", choices=["all", *db.VIEW_NAMES])
    p_export.add_argument("--format", default="csv", choices=["csv", "json"])
    p_export.add_argument("--out", default=None, help="output dir (default data/export/)")

    sub.add_parser("jd-dump", help="backfill data/jd/ text files for already-enriched jobs")

    p_web = sub.add_parser("web", help="run the dashboard")
    p_web.add_argument("--host", default="127.0.0.1")
    p_web.add_argument("--port", type=int, default=8000)

    p_history = sub.add_parser("history", help="run the Streamlit history/funnel dashboard")
    p_history.add_argument("--host", default="127.0.0.1")
    p_history.add_argument("--port", type=int, default=8501)

    p_sd = sub.add_parser("startups-discover", help="discover newly funded small startups from RSS feeds")
    p_sd.add_argument("--max-per-feed", type=int, default=25)

    p_sp = sub.add_parser("startups-process", help="enrich and 4-aspect LLM-judge top unjudged startups")
    p_sp.add_argument("--limit", type=int, default=10)

    p_sa = sub.add_parser("startups-add", help="manually add a small target startup")
    p_sa.add_argument("name")
    p_sa.add_argument("website", nargs="?", default="")
    p_sa.add_argument("--country", default="France")
    p_sa.add_argument("--stage", default="")
    p_sa.add_argument("--summary", default="")

    p_sl = sub.add_parser("startups-list", help="list discovered target startups")
    p_sl.add_argument("--country", default="")
    p_sl.add_argument("--all", action="store_true", help="include filtered startups")
    p_sl.add_argument("--limit", type=int, default=30)

    p_out = sub.add_parser("outreach", help="draft spontaneous cold email + 1-page CV for a startup")
    p_out.add_argument("startup_id", type=int)
    p_out.add_argument("--lang", choices=["en", "fr"], default=None)
    p_out.add_argument("--no-cv", action="store_true")

    sub.add_parser("mcp", help="run the local Model Context Protocol (MCP) server over stdio")

    args = parser.parse_args(argv)

    if args.command == "init":
        db.init_db()
        print(f"initialized db at {DB_PATH}")
        return 0

    if args.command == "fetch":
        stats = run_fetch(force=args.force)
        print(f"fetched={stats['fetched']} kept={stats['kept']} new={stats['new']} "
              f"filtered_new={stats.get('filtered_new', 0)}")
        if stats.get("new_by_source"):
            print("  new by source:", dict(stats["new_by_source"]))
        return 0

    if args.command == "backfill":
        results = run_backfill(force=args.force)
        if not results:
            print("nothing scheduled for today's group (not --force)")
        for name, r in results.items():
            print(f"  {name}: {r}")
        return 0

    if args.command == "list":
        db.init_db()
        days = load_search_config().get("staleness_days", 14)
        with db.connect() as conn:
            if args.dismissed:
                rows = db.list_jobs(conn, status=args.status, min_score=args.min_score,
                                    filtered=None, dismissed=True, staleness_days=days)
            elif args.stale:
                rows = [r for r in db.list_jobs(conn, status=args.status, min_score=args.min_score,
                                                filtered=None, dismissed=None, staleness_days=days)
                        if r["is_stale"]]
            else:
                rows = db.list_jobs(conn, status=args.status, min_score=args.min_score,
                                    filtered=1 if args.filtered else 0, dismissed=False,
                                    staleness_days=days)
            for r in rows:
                if args.stale:
                    tail = f"  <not seen {r['days_since_seen']}d>"
                elif args.dismissed and r["dismiss_reasons"]:
                    tail = f"  <{r['dismiss_reasons']}>"
                elif args.filtered and r["filter_reason"]:
                    tail = f"  <{r['filter_reason']}>"
                else:
                    tail = ""
                print(f"[{r['score']:3d}] {r['status']:11s} {r['title'][:55]:55s} @ {r['company'][:25]:25s} {r['location'][:20]}{tail}")
            label = ("stale jobs" if args.stale else "dismissed jobs" if args.dismissed
                     else "filtered jobs" if args.filtered else "jobs")
            print(f"\n{len(rows)} {label}")
        return 0

    if args.command == "feedback":
        db.init_db()
        label = "" if args.label == "clear" else args.label
        with db.connect() as conn:
            db.set_feedback(conn, args.job_id, label, args.reasons)
        print(f"job {args.job_id}: label={label or 'cleared'}"
              + (f" reasons={args.reasons}" if args.reasons else ""))
        return 0

    if args.command == "tailor":
        result = tailor_one(args.job_id, pages=args.pages)
        if result.get("error") or result.get("skipped"):
            print(f"error: {result.get('error') or result['skipped']}")
            return 1
        print(f"tex: {result['tex']}")
        print(f"pdf: {result['pdf']}  (compiled={result['compiled']})")
        return 0

    if args.command == "tailor-general":
        from .tailor import engine as cv_engine
        briefs = cv_engine.load_general_briefs()
        if args.brief or args.brief_file:
            if not args.name:
                print("error: --name is required with --brief / --brief-file")
                return 1
            text = args.brief or Path(args.brief_file).read_text(encoding="utf-8")
            todo = {args.name: {"brief": text.strip()}}
        else:
            names = args.presets or list(briefs)
            unknown = [n for n in names if n not in briefs]
            if unknown:
                print(f"error: no such preset: {', '.join(unknown)} (have: {', '.join(briefs)})")
                return 1
            todo = {n: briefs[n] for n in names}
        status = 0
        for name, preset in todo.items():
            pins = {k: preset[k] for k in ("experiences", "projects") if preset.get(k)} or None
            for lang in (["en", "fr"] if args.lang == "both" else [args.lang]):
                stored = None
                if args.refit:
                    plans = sorted(cv_engine.general_out_dir(name, lang, args.pages).glob("cv-*.plan.json"),
                                   key=lambda p: p.stat().st_mtime)
                    stored = cv_engine.load_plan(str(plans[-1]).removesuffix('.plan.json') + '.tex') if plans else None
                    if stored is None:
                        print(f"{name} ({lang}): no saved plan to refit")
                        status = 1
                        continue
                result = cv_engine.tailor_general(name, preset["brief"], lang, pins=pins, pages=args.pages,
                                                  **({"stored": stored} if stored else {}))
                print(f"{name} ({lang}): {result.pdf_path or 'FAILED'}" + (f"  [{result.note}]" if result.note else ""))
                status |= result.pdf_path is None
        return int(status)

    if args.command == "llm-status":
        st = provider.status()
        print(f"Active provider: {st['provider']} (backend={st['backend']}, available={st['available']}, "
              f"gemini_3p_fallback={st['gemini_3p_fallback']}, auto_fallback={st['fallback']})")
        for name, info in st["providers"].items():
            mark = "*" if name == st["provider"] else " "
            alt = f"  quota-alt={info['alt_model']}" if info.get("alt_model") else ""
            print(f"  {mark} {name:6s}  backend={info['backend']:13s}  models={info['model']} / {info['fast_model']}{alt}")
        return 0

    if args.command == "llm-use":
        if args.provider is None and args.fallback is None and args.gemini_3p_fallback is None:
            print("specify a provider (claude | gemini) and/or --fallback / --gemini-3p-fallback")
            return 1
        if args.provider is not None:
            provider.set_active_provider(args.provider)
        if args.fallback is not None:
            provider.set_auto_fallback(args.fallback)
        if args.gemini_3p_fallback is not None:
            provider.set_gemini_3p_fallback(args.gemini_3p_fallback)
        st = provider.status()
        print(f"Active provider: {st['provider']} (backend={st['backend']}, "
              f"gemini_3p_fallback={st['gemini_3p_fallback']}, auto_fallback={st['fallback']})")
        return 0

    if args.command == "llm-baseline":
        from .llm import usage
        db.init_db()
        print(usage.measure_baseline(provider_name=args.provider))
        return 0

    if args.command == "judge":
        if args.job_id is not None:
            result = judge_one(args.job_id)
            if result.get("error"):
                print(f"error: {result['error']}"); return 1
            print(f"[{result['score']:3d}] {result['verdict']:8s} {result['reasons']}")
        else:
            stats = judge_all(min_score=args.min_score, limit=args.limit)
            print(f"candidates={stats['candidates']} judged={stats['judged']}")
        return 0

    if args.command == "cover":
        result = cover_one(args.job_id)
        if result.get("error"):
            print(f"error: {result['error']}"); return 1
        print(f"cover letter: {result['cover_letter']}")
        return 0

    if args.command == "enrich":
        if args.job_id is not None:
            result = enrich_one(args.job_id)
            if result.get("error"):
                print(f"error: {result['error']}"); return 1
            print(f"enriched={result['enriched']}"
                  + (f" chars={result['chars']}" if result.get("enriched") else ""))
        else:
            stats = enrich_pending(limit=args.limit)
            print(f"candidates={stats['candidates']} enriched={stats['enriched']}")
        return 0

    if args.command == "run":
        summary = daily_run(judge=not args.no_judge, auto_tailor=not args.no_tailor,
                           auto_tailor_limit=args.tailor_limit, force_fetch=args.force)
        print(f"fetched={summary['fetched']} kept={summary['kept']} new={summary['new']} "
              f"filtered_new={summary.get('filtered_new', 0)} judged={summary['judged']} "
              f"tailored={summary.get('tailored', 0)} enriched={summary.get('enriched', 0)}")
        if summary.get("new_by_source"):
            print("  new by source:", dict(summary["new_by_source"]))
        return 0

    if args.command == "process":
        summary = process_backlog(judge_min_score=args.judge_min_score,
                                  judge_limit=args.judge_limit,
                                  tailor_limit=args.tailor_limit,
                                  dedup_limit=args.dedup_limit)
        print(f"enriched={summary['enriched']} judged={summary['judged']} "
              f"skipped_no_description={summary.get('skipped_no_description', 0)} "
              f"tailored={summary['tailored']} "
              f"dup_checked={summary.get('dup_checked', 0)} dup_filtered={summary.get('dup_filtered', 0)}")
        return 0

    if args.command == "rejudge-juniors":
        summary = rejudge_juniors(limit=args.limit)
        print(f"rescreened={summary['rescreened']} rejudged={summary['rejudged']} "
              f"unfiltered={summary['unfiltered']}")
        return 0

    if args.command == "languages":
        summary = backfill_languages()
        print(f"checked={summary['checked']} newly_set={summary['newly_set']} "
              f"label_overridden={summary['label_overridden']}")
        return 0

    if args.command == "refit":
        ids = list(args.job_ids)
        if args.all:
            with db.connect() as conn:
                ids = [r["id"] for r in db.list_jobs(conn, status="cv_ready", min_score=0)]
        done = skipped = 0
        for jid in ids:
            result = refit_one(jid)
            if result.get("skipped") or result.get("error"):
                skipped += 1
                print(f"  #{jid}: skipped ({result.get('skipped') or result.get('error')})")
            else:
                done += 1
                print(f"  #{jid}: {'ok' if result['compiled'] else 'compile failed'} {result['note']}".rstrip())
        print(f"refitted={done} skipped={skipped}")
        return 0

    if args.command == "dedup-repair":
        plan = repair_duplicates(apply=args.apply)
        status = plan["status"]
        print(f"{'restored' if args.apply else 'would restore'} {len(plan['restore'])} job(s) you acted on:")
        for jid in sorted(plan["restore"]):
            print(f"  #{jid} ({status[jid]})")
        print(f"{'hid' if args.apply else 'would hide'} {len(plan['hide'])} open copy(ies) of a known duplicate:")
        for jid, original in sorted(plan["hide"].items()):
            print(f"  #{jid} ({status[jid]}) -> duplicate of #{original} ({status[original]})")
        return 0

    if args.command == "rescreen-all":
        summary = rescreen_all()
        print(f"rescreened={summary['rescreened']} unfiltered={summary['unfiltered']} "
              f"newly_filtered={summary['newly_filtered']} recategorized={summary['recategorized']}")
        print(f"category counts among touched jobs: {summary['category_counts']}")
        return 0

    if args.command == "rejudge-category":
        summary = rejudge_category(args.category, limit=args.limit)
        print(f"rejudged={summary['rejudged']} unfiltered={summary['unfiltered']}")
        return 0

    if args.command == "cron":
        if args.job == "watchdog":
            interval = args.interval_hours or 1
            if args.action == "install":
                line = schedule.install_watchdog(interval)
                print(f"installed:\n  {line}")
            elif args.action == "uninstall":
                print("removed" if schedule.uninstall_watchdog() else "no watchdog entry found")
            else:
                cur = schedule.current_watchdog()
                print(f"current:\n  {cur}" if cur else "not installed")
                print(f"\nwould install:\n  {schedule.watchdog_cron_line(interval)}")
            return 0
        if args.job == "process":
            interval = args.interval_hours or 1
            if args.action == "install":
                line = schedule.install_process(interval)
                print(f"installed:\n  {line}")
            elif args.action == "uninstall":
                print("removed" if schedule.uninstall_process() else "no process entry found")
            else:
                cur = schedule.current_process()
                print(f"current:\n  {cur}" if cur else "not installed")
                print(f"\nwould install:\n  {schedule.process_cron_line(interval)}")
            return 0
        if args.job == "market-snapshot":
            if args.action == "install":
                line = schedule.install_market_snapshot()
                print(f"installed:\n  {line}")
            elif args.action == "uninstall":
                print("removed" if schedule.uninstall_market_snapshot() else "no market-snapshot entry found")
            else:
                cur = schedule.current_market_snapshot()
                print(f"current:\n  {cur}" if cur else "not installed")
                print(f"\nwould install:\n  {schedule.market_snapshot_cron_line()}")
            return 0
        if args.job == "backfill":
            if args.action == "install":
                line = schedule.install_backfill()
                print(f"installed:\n  {line}")
            elif args.action == "uninstall":
                print("removed" if schedule.uninstall_backfill() else "no backfill entry found")
            else:
                cur = schedule.current_backfill()
                print(f"current:\n  {cur}" if cur else "not installed")
                print(f"\nwould install:\n  {schedule.backfill_cron_line()}")
            return 0
        try:
            hour, minute = (int(x) for x in args.time.split(":"))
        except ValueError:
            print("--time must be HH:MM"); return 1
        extra_args = " ".join(f for f, on in
                              [("--no-judge", args.no_judge), ("--no-tailor", args.no_tailor)] if on)
        if args.action == "install":
            line = schedule.install(hour, minute, args.interval_hours, extra_args=extra_args)
            print(f"installed:\n  {line}")
        elif args.action == "uninstall":
            print("removed" if schedule.uninstall() else "no jobhunter entry found")
        else:
            cur = schedule.current()
            print(f"current:\n  {cur}" if cur else "not installed")
            print(f"\nwould install:\n  {schedule.cron_line(hour, minute, args.interval_hours, extra_args=extra_args)}")
        return 0

    if args.command == "watchdog":
        from . import watchdog
        result = watchdog.check_and_fetch(args.max_gap_hours)
        if result["triggered"]:
            s = result["summary"]
            print(f"triggered catch-up fetch: fetched={s['fetched']} kept={s['kept']} new={s['new']}")
        else:
            gap = result["gap_hours"]
            print(f"ok — last run {gap:.1f}h ago, no action needed" if gap is not None else "ok")
        return 0

    if args.command == "notify":
        db.init_db()
        cfg = load_search_config()
        notif = cfg.get("notifications") or {}
        min_score = args.min_score if args.min_score is not None else notif.get("min_score", 60)
        days = cfg.get("staleness_days", 14)
        with db.connect() as conn:
            rows = [dict(r) for r in db.list_jobs(conn, min_score=0, staleness_days=days)
                    if not r["is_stale"]]   # don't notify about postings likely taken down
        result = notify_dispatch.send(rows, {**cfg, "notifications": {**notif, "min_score": min_score}})
        print(f"selected={result['selected']} results={result.get('results', {})}")
        return 0

    if args.command == "market-snapshot":
        result = market_trend.snapshot()
        print(f"recorded={result['recorded']} failed={result['failed']}")
        return 0

    if args.command == "rules":
        db.init_db()
        if args.action in ("approve", "reject"):
            if args.rule_id is None:
                print(f"{args.action} needs a rule id"); return 1
            with db.connect() as conn:
                if args.action == "approve":
                    db.set_rule_active(conn, args.rule_id, 1)
                else:
                    db.delete_rule(conn, args.rule_id)
            print(f"rule {args.rule_id} {'approved (active)' if args.action == 'approve' else 'rejected (deleted)'}")
            return 0
        if args.action == "add":
            if not args.kind or not args.value:
                print("add needs --kind and --value"); return 1
            with db.connect() as conn:
                ok = db.add_rule(conn, args.kind, args.value, source="manual",
                                 weight=args.weight, evidence="manual", active=1)
            print("added (active)" if ok else "already exists")
            return 0
        active = {"pending": 0, "active": 1, "all": None}[args.show]
        with db.connect() as conn:
            rows = db.list_rules(conn, active=active)
        for r in rows:
            mark = "✓" if r["active"] else "·"
            print(f"  {mark} #{r['id']:<3d} [{r['source']:7s}] {r['kind']:13s} {r['value']:30s} "
                  f"w={r['weight']:<3d} hits={r['hit_count']:<3d} {r['evidence']}")
        print(f"\n{len(rows)} rules ({args.show})")
        return 0

    if args.command == "profile":
        db.init_db()
        if args.action == "update":
            with db.connect() as conn:
                result = learn.condense_profile(conn)
            if result["status"] == "no_llm":
                print("no LLM backend available (set ANTHROPIC_API_KEY or install the claude CLI)")
                return 1
            if result["status"] == "insufficient":
                print(f"not enough feedback yet: {result['interested']} interested / "
                      f"{result['dismissed']} dismissed (need >= 3 total)")
                return 0
            print("updated preference profile:\n")
            print(result["text"])
            return 0
        with db.connect() as conn:
            row = db.current_profile(conn)
        if not row:
            print("no profile yet. Run: jobhunter profile update")
        else:
            print(f"# preference profile (from {row['n_pos']} interested / {row['n_neg']} dismissed, {row['created_at']})\n")
            print(row["text"])
        return 0

    if args.command == "metrics":
        db.init_db()
        days = load_search_config().get("staleness_days", 14)
        with db.connect() as conn:
            m = db.false_negative_stats(conn)
            n_active = len(db.active_rules(conn))
            prof = db.current_profile(conn)
            n_stale = db.stale_count(conn, days)
        print(f"interested jobs:           {m['interested']}")
        print(f"  of those auto-filtered:  {m['false_negatives']}  (false-negative rate {m['false_negative_rate']})")
        print(f"dismissed but passed screen: {m['dismissed_escaped_screen']}")
        print(f"stale/ghost jobs (>{days}d):   {n_stale}")
        print(f"active learned rules:      {n_active}")
        print(f"preference profile:        {'set' if prof else 'none'}")
        if m["false_negative_rate"] >= 0.3:
            print("\n⚠ screen may be too aggressive — review the Filtered bucket / seniority.max_years.")
        return 0

    if args.command == "fetch-diag":
        db.init_db()
        with db.connect() as conn:
            rows = db.recent_fetch_drops(conn, args.hours)
        if not rows:
            print(f"no fetch drops recorded in the last {args.hours}h")
            return 0
        print(f"fetch drops, last {args.hours}h:")
        for r in rows:
            samples = json.loads(r["samples"] or "[]")
            company = f" [{r['company']}]" if r["company"] else ""
            print(f"  {r['occurred_at']}  {r['source']:15s}{company:20s} {r['reason']:20s} x{r['count']}")
            for s in samples:
                print(f"      e.g. {s}")
        return 0

    if args.command == "cv":
        db.init_db()
        if args.action == "upload":
            if not args.pdf:
                print("upload needs --pdf PATH"); return 1
            res = import_revised_cv(args.job_id, Path(args.pdf),
                                    Path(args.tex) if args.tex else None)
            if res.get("error"):
                print(f"error: {res['error']}"); return 1
            print(f"stored revised CV (now active): {res['pdf']}")
            return 0
        with db.connect() as conn:
            arts = db.list_cv_artifacts(conn, args.job_id)
        for a in arts:
            print(f"  #{a['id']:<4d} [{a['origin']:7s}] {a['generated_at']}  {a['pdf_path']}")
        print(f"\n{len(arts)} version(s)")
        return 0

    if args.command == "prep":
        from .prep import bank, store
        db.init_db()
        with db.connect() as conn:
            if args.action == "import":
                try:
                    results = ({Path(args.file).name: bank.import_file(conn, Path(args.file))}
                               if args.file else bank.import_all(conn))
                except bank.BankError as e:
                    print(f"error: {e}")
                    return 1
                for name, c in results.items():
                    print(f"{name}: {c['added']} added, {c['changed']} changed, {c['unchanged']} unchanged")
                return 0
            if args.action == "import-notes":
                from .prep import notes
                try:
                    res = notes.import_notes(conn)
                except notes.NoteError as e:
                    print(f"error: {e}")
                    return 1
                print(f"{res['imported']} note file(s) imported")
                for m in res["missing"]:
                    print(f"  no such question: {m}")
                return 1 if res["missing"] else 0
            if args.action == "report":
                for d in store.list_datasets(conn):
                    r = store.report(conn, d["id"])
                    print(f"== {d['name']}: {r['attempts']} graded answers")
                    for topic, t in sorted(r["topics"].items()):
                        print(f"  {topic:12s} {t['right']}/{t['n']}")
                    print(f"  wrong (key, confidence, seen before): {r['wrong']}")
                    print(f"  right but guessed: {r['guessed_right']}")
                    print(f"  sure but wrong:    {r['sure_but_wrong']}")
                    print(f"  needs practice:    {r['needs_practice']}")
                    print(f"  first-time answers right: {r['unseen_right']}/{r['unseen_total']}")
                    print(f"  minutes by language: {r['minutes_by_lang']}")
                    print(f"  comments: {r['comments']}")
                last = args.session or (conn.execute("SELECT MAX(id) FROM prep_sessions").fetchone()[0])
                if last:
                    print(f"\n== session {last}, answer by answer")
                    for a in store.session_detail(conn, last):
                        print(f"  {a['key']:7s} given={a['given']}{' none' if a['none_chosen'] else ''} "
                              f"right={a['right_answers']} correct={a['correct']} {a['confidence']} "
                              f"{a['seconds']}s seen={a['seen_before']} text={a['answer_text'][:60]!r} "
                              f"comment={a['comment']!r}")
                return 0
            for d in store.list_datasets(conn):
                done = {k: v for k, v in d["counts"].items() if v}
                print(f"#{d['id']} {d['name']}  [{d['project_name'] or 'shared'}]  {d['total']} questions  {done}")
        return 0

    if args.command == "export":
        from .config import DATA_DIR
        out = args.out or (DATA_DIR / "export")
        paths = export_mod.export(out, view=args.view, fmt=args.format)
        for p in paths:
            print(p)
        print(f"\n{len(paths)} file(s) written to {out}")
        return 0

    if args.command == "jd-dump":
        db.init_db()
        with db.connect() as conn:
            rows = db.jobs_with_full_description(conn)
        for r in rows:
            jd_store.save_jd(source=r["source"], external_id=r["external_id"], title=r["title"],
                             company=r["company"], url=r["url"], description=r["description"])
        print(f"wrote {len(rows)} file(s) to {jd_store.JD_DIR}")
        return 0

    if args.command == "web":
        import uvicorn
        uvicorn.run("jobhunter.web.app:app", host=args.host, port=args.port, reload=False)
        return 0

    if args.command == "history":
        import subprocess
        import sys

        db.init_db()   # ensure schema + backfill are applied before the dashboard reads job_events
        app_path = Path(__file__).parent / "history_app" / "app.py"
        subprocess.run([
            sys.executable, "-m", "streamlit", "run", str(app_path),
            "--server.address", args.host, "--server.port", str(args.port),
        ])
        return 0

    if args.command == "startups-discover":
        from .startups import pipeline as sp
        stats = sp.discover_startups(max_articles_per_feed=args.max_per_feed)
        print(f"feeds_ok={stats['feeds_ok']} articles={stats['articles_scanned']} "
              f"funding={stats['funding_articles']} extracted={stats['extracted']} "
              f"new={stats['new']} filtered={stats['filtered']} updated={stats['updated']}")
        if stats["feeds_failed"]:
            print("  warnings:", "; ".join(stats["feeds_failed"]))
        return 0

    if args.command == "startups-process":
        from .startups import pipeline as sp
        res = sp.process_startups(limit=args.limit)
        print(f"candidates={res['candidates']} enriched={res['enriched']} judged={res['judged']}")
        for r in res["results"]:
            print(f"  #{r['id']} [{r['llm_score']:3d} {r['llm_verdict']:7s}] "
                  f"(T={r['score_tech']} H={r['score_hiring']} V={r['score_visa_lang']} C={r['score_competition']}) "
                  f"{r['name']} ({r['country']})"
                  + (f" ats={r['detected_ats']}" if r["detected_ats"] else "")
                  + (f" careers={r['careers_url']}" if r["careers_url"] else ""))
        return 0

    if args.command == "startups-add":
        from .startups import pipeline as sp
        r = sp.add_startup(args.name, args.website, country=args.country,
                           summary=args.summary, stage=args.stage)
        print(f"startup #{r['id']} (new={r['is_new']}) country={r['country']} "
              f"rule_score={r['rule_score']} in_ats={r['in_ats']} jobs_count={r['jobs_count']}")
        return 0

    if args.command == "startups-list":
        db.init_db()
        with db.connect() as conn:
            rows = db.list_startups(conn, country=args.country,
                                    filtered=None if args.all else 0, limit=args.limit)
        for r in rows:
            sc = f"L:{r['llm_score']:3d}" if r["llm_score"] is not None else f"R:{r['rule_score']:3d}"
            axes = (f" T={r['score_tech']} H={r['score_hiring']} V={r['score_visa_lang']} C={r['score_competition']}"
                    if r["llm_score"] is not None else "")
            filt = f" [FILTERED: {r['filter_reason']}]" if r["filtered"] else ""
            print(f"#{r['id']:3d} [{sc}]{axes} {r['country']:11s} {r['name'][:28]:28s} "
                  f"{r['funding_stage'][:8]:8s} {r['funding_amount'][:10]:10s}{filt}")
        print(f"\n{len(rows)} startup(s)")
        return 0

    if args.command == "outreach":
        from .apply.outreach import generate_outreach
        res = generate_outreach(args.startup_id, language=args.lang, with_cv=not args.no_cv)
        if res.get("error"):
            print(f"error: {res['error']}")
            return 1
        print(f"email: {res['email_path']} (lang={res['language']})")
        if res.get("cv_pdf"):
            print(f"cv:    {res['cv_pdf']}")
        return 0

    if args.command == "mcp":
        from .mcp_server import run_stdio
        run_stdio()
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
