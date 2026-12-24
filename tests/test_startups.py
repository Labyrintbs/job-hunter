from jobhunter import db
from jobhunter.models import Job
from jobhunter.startups import discover, judge, match as smatch, pipeline as sp


def test_screen_startup_scores_early_stage_france_llm_highest(config):
    fr_llm = smatch.screen_startup(
        {"name": "LexAI", "country": "France", "city": "Paris", "funding_stage": "seed",
         "summary": "Paris legaltech startup building LLM agents for contract review."},
        config,
    )
    assert fr_llm.filtered is False
    assert fr_llm.country == "France"
    assert fr_llm.rule_score == 100

    # Overlap with ATS drops the 15-pt low-competition bonus
    overlap = smatch.screen_startup(
        {"name": "LexAI", "country": "France", "city": "Paris", "funding_stage": "seed",
         "summary": "Paris legaltech startup building LLM agents for contract review."},
        config, in_ats=True, jobs_count=2,
    )
    assert overlap.rule_score == 85
    assert "already in ATS" in overlap.rule_reasons and "2 job(s) in DB" in overlap.rule_reasons


def test_screen_startup_hard_filters_non_target_late_stage_esn_and_defense(config):
    us = smatch.screen_startup(
        {"name": "UsAI", "country": "United States", "city": "San Francisco",
         "funding_stage": "seed", "summary": "LLM platform"}, config)
    assert us.filtered and "outside target countries" in us.filter_reason

    late = smatch.screen_startup(
        {"name": "GiantAI", "country": "France", "funding_stage": "Series E",
         "summary": "LLM platform"}, config)
    assert late.filtered and "late stage" in late.filter_reason

    defense = smatch.screen_startup(
        {"name": "DroneMil", "country": "Germany", "funding_stage": "seed",
         "summary": "Computer vision drones for NATO military defense"}, config)
    assert defense.filtered and "defense/citizenship" in defense.filter_reason

    non_tech = smatch.screen_startup(
        {"name": "BakeryCo", "country": "France", "funding_stage": "seed",
         "summary": "Artisanal croissants delivered in Paris"}, config)
    assert non_tech.filtered and "no AI/ML signal" in non_tech.filter_reason


def test_upsert_startup_deduplicates_by_canonical_name_and_domain_and_checks_overlap(tmp_db):
    with db.connect() as conn:
        db.upsert_job(conn, Job(source="wttj", external_id="1", title="ML Eng",
                                company="Acme AI", location="Paris"), 70, "r")
        in_ats, jobs_cnt = db.startup_overlap(conn, "Acme AI", ats_canonical_names={"acme ai"})
        assert in_ats is True and jobs_cnt == 1

        sid1, new1 = db.upsert_startup(conn, {
            "name": "NovaMed AI", "website": "https://novamed.ai", "domain": "novamed.ai",
            "country": "Netherlands", "source": "rss:eu-startups", "rule_score": 80,
        })
        sid2, new2 = db.upsert_startup(conn, {
            "name": "NovaMed", "website": "https://www.novamed.ai", "domain": "novamed.ai",
            "country": "Netherlands", "source": "rss:siliconcanals", "funding_stage": "seed",
        })
        assert new1 is True and new2 is False and sid1 == sid2
        row = db.get_startup(conn, sid1)
        assert row["funding_stage"] == "seed"


def test_parse_rss_and_funding_filter():
    xml = """<?xml version="1.0"?>
    <rss version="2.0"><channel>
      <item>
        <title>Paris startup LexFlow raises €4M Seed for legal AI agents</title>
        <link>https://eu-startups.com/lexflow</link>
        <pubDate>Mon, 01 Dec 2026 10:00:00 +0000</pubDate>
        <description>&lt;p&gt;LexFlow builds RAG pipelines.&lt;/p&gt;</description>
      </item>
      <item>
        <title>Opinion: 10 productivity tips for founders</title>
        <link>https://eu-startups.com/tips</link>
        <pubDate>Mon, 01 Dec 2026 09:00:00 +0000</pubDate>
        <description>General advice.</description>
      </item>
    </channel></rss>"""
    items = discover.parse_rss(xml)
    assert len(items) == 2
    assert items[0]["published"] == "2026-12-01"
    assert discover.is_funding_article(items[0]) is True
    assert discover.is_funding_article(items[1]) is False


def test_weighted_score_and_judge_startup(monkeypatch):
    assert judge.weighted_score(90, 80, 70, 60) == round(0.4 * 90 + 0.25 * 80 + 0.2 * 70 + 0.15 * 60)
    monkeypatch.setattr(judge.provider, "generate_json", lambda *a, **k: {
        "score_tech": 88, "score_hiring": 80, "score_visa_lang": 90, "score_competition": 85,
        "verdict": "strong", "reasons": "Direct LLM/RAG overlap in Paris.",
    })
    res = judge.judge_startup({"name": "LexFlow", "country": "France", "summary": "Legal AI"})
    assert res["llm_score"] == judge.weighted_score(88, 80, 90, 85)
    assert res["llm_verdict"] == "strong"


def test_discover_and_process_pipeline_end_to_end(tmp_db, monkeypatch):
    monkeypatch.setattr(sp.disc, "fetch_feed", lambda url: [
        {"title": "LexFlow raises €4M Seed for legal AI", "url": "https://x/1",
         "published": "2026-12-01", "snippet": "Paris legaltech LLM agents"},
    ])
    monkeypatch.setattr(sp.disc, "extract_startups_from_articles", lambda arts, src: [
        {"name": "LexFlow", "country": "France", "city": "Paris", "funding_stage": "seed",
         "funding_amount": "€4M", "funded_at": "2026-12-01", "website": "https://lexflow.ai",
         "domain": "lexflow.ai", "source": f"rss:{src}", "source_url": arts[0]["url"],
         "summary": "Paris legaltech startup building LLM agents"},
    ])
    monkeypatch.setattr(sp.enr, "enrich_startup", lambda *a, **k: {
        "website": "https://lexflow.ai", "domain": "lexflow.ai",
        "careers_url": "https://lexflow.ai/careers", "detected_ats": "",
        "contact_email": "jobs@lexflow.ai", "site_text": "We build legal LLM agents in Paris.",
    })
    monkeypatch.setattr(sp.jdg, "judge_startup", lambda st: {
        "score_tech": 90, "score_hiring": 85, "score_visa_lang": 95, "score_competition": 90,
        "llm_score": 90, "llm_verdict": "strong", "llm_reasons": "Strong legal LLM fit.",
    })

    monkeypatch.setattr(sp.disc, "fetch_breega_portfolio", lambda: [])
    monkeypatch.setattr(sp.disc, "fetch_stationf_small_startups", lambda: [])

    d1 = sp.discover_startups()
    assert d1["new"] == 1 and d1["filtered"] == 0
    # Second run skips already-seen article URLs (0 new extractions)
    d2 = sp.discover_startups()
    assert d2["articles_scanned"] == 0

    p = sp.process_startups(limit=5)
    assert p["enriched"] == 1 and p["judged"] == 1
    assert p["results"][0]["llm_score"] == 90


def test_outreach_check_and_startups_web_tab(tmp_db, monkeypatch):
    from fastapi.testclient import TestClient
    from jobhunter.apply import outreach
    from jobhunter.web.app import app

    issues = outreach.check_email(
        "Subject: Hi\n\nI am seeking a CDI under RECE.", "CV text", outside_france=True)
    assert any("CDI" in i and "RECE" in i for i in issues)

    with db.connect() as conn:
        sid, _ = db.upsert_startup(conn, {
            "name": "LexFlow", "website": "https://lexflow.ai", "domain": "lexflow.ai",
            "country": "France", "city": "Paris", "funding_stage": "seed",
            "source": "manual", "summary": "Legal RAG agents", "rule_score": 95,
        })
        db.update_startup_judge(conn, sid, llm_score=88, llm_verdict="strong",
                                score_tech=90, score_hiring=80, score_visa_lang=95,
                                score_competition=85, llm_reasons="Great legal RAG fit.")

    client = TestClient(app)
    html = client.get("/startups").text
    assert "LexFlow" in html and "T:90 H:80 V:95 C:85" in html
    assert client.post(f"/startups/{sid}/status", data={"status": "sent"}).json()["ok"] is True
    with db.connect() as conn:
        assert db.get_startup(conn, sid)["outreach_status"] == "sent"
