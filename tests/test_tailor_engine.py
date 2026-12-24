from jobhunter.tailor import engine


def test_tex_env_prepends_known_tex_paths(monkeypatch):
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    env = engine._tex_env()
    for p in engine._EXTRA_TEX_PATHS:
        assert p in env["PATH"]
    assert "/usr/bin:/bin" in env["PATH"]   # existing PATH preserved, not replaced


def test_tex_env_does_not_duplicate_already_present_paths(monkeypatch):
    already = engine._EXTRA_TEX_PATHS[0]
    monkeypatch.setenv("PATH", f"{already}:/usr/bin")
    env = engine._tex_env()
    assert env["PATH"].count(already) == 1


def test_tagline_defaults_to_ml_variant():
    assert "Machine Learning role (CDI/CDD)" in engine._tagline()
    assert "Machine Learning role (CDI/CDD)" in engine._tagline("NLP")
    assert "Machine Learning role (CDI/CDD)" in engine._tagline("ML/DL")


def test_tagline_pm_variant():
    line = engine._tagline("PM")
    assert "AI Product Manager role (CDI/CDD)" in line
    assert "Machine Learning" not in line


def test_non_france_tagline_and_permit_drop_cdi_cdd_and_rece():
    en_tag = engine._tagline("NLP", "en", outside_france=True)
    fr_tag = engine._tagline("NLP", "fr", outside_france=True)
    assert "CDI/CDD" not in en_tag and "full-time" in en_tag and "relocation" in en_tag
    assert "CDI/CDD" not in fr_tag and "temps plein" in fr_tag and "relocalisation" in fr_tag

    en_permit = engine._permit_line("en", outside_france=True)
    fr_permit = engine._permit_line("fr", outside_france=True)
    assert en_permit and "RECE" not in en_permit and "sponsorship" in en_permit
    assert fr_permit and "RECE" not in fr_permit and "Carte Bleue UE" in fr_permit
    assert engine._permit_line("en", outside_france=False) is None


def test_draft_render_adapts_header_for_eu_relocation_and_keeps_france(monkeypatch):
    from jobhunter.models import Job
    from jobhunter.tailor import snippet_bank, summary
    parsed = snippet_bank.parse(engine.BASE_CV_1PAGE, "en")
    assert parsed.permit_line and "RECE" in parsed.permit_line
    monkeypatch.setattr(engine, "_select_blocks", lambda *a, **k: engine.Selection(
        parsed.experiences[:1], parsed.projects[:1], parsed.skills,
        engine._plan_for([(parsed.experiences[0], [100, 100])], [(parsed.projects[0], [100], True)],
                         [(s, None) for s in parsed.skills], "en"), False))
    fr_job = Job(source="wttj", external_id="1", title="ML Engineer", company="Acme", location="Paris, France")
    nl_job = Job(source="linkedin", external_id="2", title="ML Engineer", company="Acme", location="Amsterdam, Netherlands")

    fr_tex = engine._draft(fr_job, parsed=parsed, summ=summary.Summary("Summary."), pages=1).render()
    nl_tex = engine._draft(nl_job, parsed=parsed, summ=summary.Summary("Summary."), pages=1).render()

    assert "(CDI/CDD)" in fr_tex and "RECE" in fr_tex
    assert "(CDI/CDD)" not in nl_tex and "RECE" not in nl_tex
    assert "requires employer sponsorship" in nl_tex
