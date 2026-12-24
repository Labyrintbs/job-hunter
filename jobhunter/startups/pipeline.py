"""Orchestration for startup discovery, screening, enrichment, and judging."""
from __future__ import annotations

from .. import db
from ..config import load_companies, load_search_config
from . import discover as disc
from . import enrich as enr
from . import judge as jdg
from . import match as smatch


def discover_startups(max_articles_per_feed: int = 25) -> dict:
    """Fetch configured RSS feeds, extract unseen funding startups, screen & store."""
    db.init_db()
    config = load_search_config()
    feeds = (config.get("startups") or {}).get("feeds") or disc.DEFAULT_FEEDS
    ats_names = {db.canonical_company_name(c.get("name", "")) for c in load_companies()}

    stats = {
        "feeds_ok": 0, "feeds_failed": [], "articles_scanned": 0,
        "funding_articles": 0, "extracted": 0, "new": 0, "filtered": 0, "updated": 0,
    }
    with db.connect() as conn:
        seen = db.seen_startup_articles(conn)

    for feed in feeds:
        fname, furl = feed["name"], feed["url"]
        try:
            items = disc.fetch_feed(furl)
            stats["feeds_ok"] += 1
        except Exception as exc:
            stats["feeds_failed"].append(f"{fname}: {exc}")
            continue
        unseen = [a for a in items if a["url"] not in seen][:max_articles_per_feed]
        stats["articles_scanned"] += len(unseen)
        funding = [a for a in unseen if disc.is_funding_article(a)]
        stats["funding_articles"] += len(funding)
        non_funding = [a["url"] for a in unseen if a not in funding]
        if non_funding:
            with db.connect() as conn:
                db.mark_startup_articles_seen(conn, non_funding, source=fname)
        seen.update(non_funding)
        if not funding:
            continue
        # Run LLM extraction outside any SQLite transaction so we never hold a DB lock.
        try:
            extracted = disc.extract_startups_from_articles(funding, fname)
        except Exception as exc:
            stats["feeds_failed"].append(f"{fname} extract: {exc}")
            continue
        with db.connect() as conn:
            db.mark_startup_articles_seen(conn, [a["url"] for a in funding], source=fname)
            seen.update(a["url"] for a in funding)
            stats["extracted"] += len(extracted)
            for rec in extracted:
                if (not rec.get("country") or rec["country"].lower() in ("unknown", "other", "none")) and feed.get("default_country"):
                    rec["country"] = feed["default_country"]
                in_ats, jobs_count = db.startup_overlap(conn, rec["name"], ats_names)
                s = smatch.screen_startup(rec, config, in_ats=in_ats, jobs_count=jobs_count)
                rec.update(
                    country=s.country,
                    in_ats=in_ats,
                    jobs_count=jobs_count,
                    rule_score=s.rule_score,
                    rule_reasons=s.rule_reasons,
                    filtered=s.filtered,
                    filter_reason=s.filter_reason,
                )
                _, is_new = db.upsert_startup(conn, rec)
                if is_new:
                    stats["new"] += 1
                    if s.filtered:
                        stats["filtered"] += 1
                else:
                    stats["updated"] += 1

    # Automated VC / small-startup board sources (no LLM extraction needed)
    for bname, fetcher in (
        ("vc:breega", disc.fetch_breega_portfolio),
        ("vc:stationf", disc.fetch_stationf_small_startups),
    ):
        try:
            records = fetcher()
            stats["feeds_ok"] += 1
        except Exception as exc:
            stats["feeds_failed"].append(f"{bname}: {exc}")
            continue
        stats["extracted"] += len(records)
        with db.connect() as conn:
            for rec in records:
                in_ats, jobs_count = db.startup_overlap(conn, rec["name"], ats_names)
                s = smatch.screen_startup(rec, config, in_ats=in_ats, jobs_count=jobs_count)
                rec.update(
                    country=s.country, in_ats=in_ats, jobs_count=jobs_count,
                    rule_score=s.rule_score, rule_reasons=s.rule_reasons,
                    filtered=s.filtered, filter_reason=s.filter_reason,
                )
                _, is_new = db.upsert_startup(conn, rec)
                if is_new:
                    stats["new"] += 1
                    if s.filtered:
                        stats["filtered"] += 1
                else:
                    stats["updated"] += 1
    return stats


def add_startup(name: str, website: str = "", country: str = "France",
                summary: str = "", stage: str = "") -> dict:
    db.init_db()
    config = load_search_config()
    ats_names = {db.canonical_company_name(c.get("name", "")) for c in load_companies()}
    with db.connect() as conn:
        in_ats, jobs_count = db.startup_overlap(conn, name, ats_names)
        rec = {
            "name": name, "website": website, "domain": smatch.extract_domain(website),
            "country": country, "summary": summary, "funding_stage": stage, "source": "manual",
        }
        s = smatch.screen_startup(rec, config, in_ats=in_ats, jobs_count=jobs_count)
        rec.update(
            country=s.country, in_ats=in_ats, jobs_count=jobs_count,
            rule_score=s.rule_score, rule_reasons=s.rule_reasons,
            filtered=False, filter_reason="",
        )
        sid, is_new = db.upsert_startup(conn, rec)
    return {"id": sid, "is_new": is_new, "country": s.country, "rule_score": s.rule_score,
            "in_ats": in_ats, "jobs_count": jobs_count}


def process_startups(limit: int = 10) -> dict:
    """Enrich + multi-aspect LLM judge up to `limit` top unjudged non-filtered startups."""
    db.init_db()
    enriched = 0
    judged = 0
    results: list[dict] = []
    with db.connect() as conn:
        rows = conn.execute(
            """SELECT * FROM target_startups
               WHERE COALESCE(filtered, 0) = 0 AND llm_score IS NULL
               ORDER BY rule_score DESC, discovered_at DESC
               LIMIT ?""",
            (limit,),
        ).fetchall()
    for row in rows:
        st = dict(row)
        if not st.get("enriched"):
            info = enr.enrich_startup(st["name"], st.get("website", ""), st.get("source_url", ""))
            with db.connect() as conn:
                db.update_startup_enrichment(conn, st["id"], **info)
                st = dict(db.get_startup(conn, st["id"]))
            enriched += 1
        verdict = jdg.judge_startup(st)
        with db.connect() as conn:
            db.update_startup_judge(conn, st["id"], **verdict)
        judged += 1
        results.append({
            "id": st["id"], "name": st["name"], "country": st["country"],
            "rule_score": st["rule_score"], "detected_ats": st.get("detected_ats", ""),
            "careers_url": st.get("careers_url", ""), **verdict,
        })
    return {"candidates": len(rows), "enriched": enriched, "judged": judged, "results": results}
