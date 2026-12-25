import pytest
from jobhunter import match
from jobhunter.match import (classify_role, detect_seniority, has_citizenship_requirement,
                              is_relevant, min_years_required, screen)
from jobhunter.models import Job


def J(title="Machine Learning Engineer", desc="", loc="Paris, Ile-de-France, France",
      contract="FULL_TIME", company="Acme", lang="fr"):
    return Job(source="wttj", external_id="1", title=title, company=company,
               location=loc, description=desc, contract_type=contract, language=lang)


def test_internship_excluded(config):
    s = screen(J(title="Stage - Machine Learning"), config)
    assert s.keep is False and "excluded" in s.filter_reason


def test_alternance_excluded(config):
    assert screen(J(title="Alternance Data Scientist"), config).keep is False


def test_freelance_contract_type_excluded(config):
    """Regression: HelloWork (and other French sources) report contract type as
    'Indépendant', not the English 'freelance' -- both must be caught."""
    job = J(contract="Indépendant")
    s = screen(job, config)
    assert s.keep is False and "excluded" in s.filter_reason


def test_portage_salarial_excluded(config):
    job = J(contract="Portage salarial")
    assert screen(job, config).keep is False


def test_non_ml_title_dropped_even_with_ml_boilerplate(config):
    job = J(title="Product Manager", desc="We are a machine learning company using pytorch.")
    assert is_relevant(job, config) is False
    assert screen(job, config).keep is False


def test_ml_title_relevant(config):
    assert is_relevant(J(title="Senior Machine Learning Engineer"), config) is True
    assert is_relevant(J(title="Data Scientist"), config) is True
    assert is_relevant(J(title="AI Engineer"), config) is True


def test_algorithm_engineer_title_relevant(config):
    # Regression: a real posting (Beacon Biosignals, deep-learning/PyTorch work on
    # biosignal time series) was silently dropped pre-scoring because "algorithm
    # engineer" wasn't in role_categories -- a legitimate alternate title for ML/DL
    # roles, common in health-tech/biotech.
    assert is_relevant(J(title="Algorithm Engineer"), config) is True


def test_ai_technical_pm_titles_relevant(config):
    # AI/Technical PM is a second acceptable target role (see llm/judge.py) -- but
    # only qualified titles, not a bare "Product Manager" (still covered by
    # test_non_ml_title_dropped_even_with_ml_boilerplate above).
    assert is_relevant(J(title="AI Product Manager"), config) is True
    assert is_relevant(J(title="Technical Product Manager"), config) is True
    assert is_relevant(J(title="Chef de Produit IA"), config) is True


def test_french_agentic_and_developer_titles_relevant(config):
    # Regression: a real CGI posting (Nantes) was dropped as not_ml_relevant because
    # "agentique", "développeur ia" and "IA – Générative" weren't in role_categories.
    title = "Développeur(se) IA – Générative et Agentique F/H"
    assert is_relevant(J(title=title), config) is True
    s = screen(J(title=title, loc="Nantes, Pays de la Loire, France"), config)
    assert s.keep is True and s.filtered is False
    assert classify_role(title, "", config) == "AI"


@pytest.mark.parametrize("title", [
    "AI Software Engineer",
    "Software Engineer (AI)",
    "Développeur Python / IA",
    "Ingénieur Intelligence Artificielle - Workflows Agentiques - H/F",
    "Ingénieur(e) IA Expérimenté(e) H/F",
    "Expert IA H/F",
    "DATA-SCIENTIST - H/F",
    "ML Ops Engineer",
    "Tech Lead IA H/F",
])
def test_title_pattern_admits_ai_engineering_titles(config, title):
    assert is_relevant(J(title=title), config) is True


@pytest.mark.parametrize("title", [
    "Product Owner Data & IA H/F",
    "AI Sales Engineer",
    "Consultant Data & IA - F/H",
    "Engineering Manager - AI platform",
    "Architecte Solutions IA",
    "Ingénieur Pédagogique Digital Learning",
])
def test_title_pattern_keeps_non_engineering_titles_out(config, title):
    assert is_relevant(J(title=title), config) is False


def test_classify_role_pm(config):
    assert classify_role("AI Product Manager", "", config) == "PM"
    assert classify_role("Technical Product Manager", "", config) == "PM"


def test_classify_role_cv_synonyms(config):
    # Regression: role_categories.CV originally only had "computer vision"/"opencv"/
    # etc -- real CV postings often use these synonyms instead, and title alone
    # ("Machine Learning Engineer") gives no signal, so the description must count.
    assert classify_role("Machine Learning Engineer", "deep learning for medical imaging", config) == "CV"
    assert classify_role("Robotics Engineer", "building a SLAM pipeline", config) == "CV"
    assert classify_role("Research Engineer", "3D reconstruction from multi-view images", config) == "CV"


def test_cv_synonym_keywords_boost_score(config):
    with_signal = screen(J(title="Machine Learning Engineer",
                           desc="We train segmentation models using point cloud and medical imaging data."), config)
    without_signal = screen(J(title="Machine Learning Engineer", desc="We train models."), config)
    assert with_signal.score > without_signal.score


def test_category_weight_differentiates_nlp_from_pm(config):
    # Real DB hit-rate: NLP postings qualify far more often than PM ones (see
    # commit message) -- category_weights should reflect that, not treat every
    # role_categories entry as an equally-valid "same-weight" title match.
    nlp = screen(J(title="NLP Engineer"), config).score
    pm = screen(J(title="Technical Product Manager"), config).score
    assert nlp > pm


def test_general_keywords_boost_score(config):
    with_pytorch = screen(J(title="Machine Learning Engineer",
                            desc="We use pytorch for training."), config)
    without_pytorch = screen(J(title="Machine Learning Engineer",
                              desc="We use good practices for training."), config)
    assert with_pytorch.score > without_pytorch.score


def test_paris_ranks_above_other_france(config):
    paris = screen(J(loc="Paris, Ile-de-France, France"), config).score
    other = screen(J(loc="Bordeaux, Nouvelle-Aquitaine, France"), config).score
    assert paris > other


def test_senior_title_goes_to_filtered_bucket(config):
    # Leadership titles stay gated even when seniority.allow_senior_title is true.
    lead = screen(J(title="Lead Machine Learning Engineer"), config)
    assert lead.keep is True and lead.filtered is True
    assert lead.seniority == "senior" and "senior title" in lead.filter_reason

    # Plain Senior/Confirmé titles pass through to the LLM judge when allow_senior_title is true.
    sen = screen(J(title="Senior Machine Learning Engineer",
                   desc="PyTorch LLM fine-tuning RAG NLP deep learning in production"), config)
    assert sen.keep is True and sen.filtered is False and sen.seniority == "senior"

    # With allow_senior_title disabled, Senior titles are gated as before.
    strict_cfg = {**config, "seniority": {**(config.get("seniority") or {}), "allow_senior_title": False}}
    strict = screen(J(title="Senior Machine Learning Engineer",
                      desc="PyTorch LLM fine-tuning RAG NLP deep learning in production"), strict_cfg)
    assert strict.filtered is True and "senior title" in strict.filter_reason


def test_junior_title_survives_even_with_years(config):
    s = screen(J(title="Junior Machine Learning Engineer",
                 desc="5+ years of experience required"), config)
    assert s.keep is True and s.filtered is False   # junior title overrides the gate
    assert s.seniority == "junior"


def test_junior_title_exempt_from_min_score_gate(config):
    cfg = {**config, "min_score": 999}   # force everything below threshold
    junior = screen(J(title="Junior Machine Learning Engineer"), cfg)
    assert junior.filtered is False   # exempt, same precedent as the years gate

    non_junior = screen(J(title="Machine Learning Engineer"), cfg)
    assert non_junior.filtered is True
    assert "score<999" in non_junior.filter_reason


def test_too_many_years_filtered(config):
    s = screen(J(title="Machine Learning Engineer",
                 desc="We need at least 6 years of experience in production ML."), config)
    assert s.filtered is True and s.min_years == 6


def test_min_years_parser():
    assert min_years_required("5+ years of experience") == 5
    assert min_years_required("3-5 years experience required") == 3
    assert min_years_required("minimum 4 years") == 4
    assert min_years_required("au moins 2 ans d'expérience") == 2
    assert min_years_required("no requirement here") is None
    assert min_years_required("founded 8 years ago, great culture") is None  # not experience


def test_detect_seniority():
    assert detect_seniority(J(title="Lead ML Engineer")) == "senior"
    assert detect_seniority(J(title="Staff Data Scientist")) == "senior"
    assert detect_seniority(J(title="Junior AI Engineer")) == "junior"
    assert detect_seniority(J(title="Machine Learning Engineer")) == "unknown"


def test_low_score_filtered(config):
    # ML-relevant by title but weak match + outside France -> below min_score -> Filtered, not dropped.
    s = screen(J(title="Research Scientist", desc="", loc="London, UK"), config)
    assert s.keep is True and s.filtered is True
    assert s.score < config["min_score"]


def test_active_negative_kw_rule_filters(config):
    cfg = {**config, "_active_rules": [{"id": 7, "kind": "negative_kw", "value": "blockchain"}]}
    s = screen(J(title="Machine Learning Engineer", desc="we build on blockchain"), cfg)
    assert s.filtered is True and 7 in s.matched_rules and "rule: 'blockchain'" in s.filter_reason


def test_active_company_block_rule_filters(config):
    cfg = {**config, "_active_rules": [{"id": 3, "kind": "company_block", "value": "badcorp"}]}
    s = screen(J(company="BadCorp"), cfg)
    assert s.filtered is True and 3 in s.matched_rules


def test_no_active_rules_leaves_job_alone(config):
    s = screen(J(title="Machine Learning Engineer", desc="great role"), config)
    assert s.filtered is False and s.matched_rules == []


def test_classify_role_nlp(config):
    assert classify_role("NLP Engineer", "", config) == "NLP"


def test_classify_role_cv(config):
    assert classify_role("Computer Vision Engineer", "", config) == "CV"


def test_classify_role_ai(config):
    assert classify_role("AI Engineer", "", config) == "AI"


def test_classify_role_ml_dl_default(config):
    assert classify_role("Machine Learning Engineer", "", config) == "ML/DL"
    assert classify_role("Data Scientist", "", config) == "ML/DL"


def test_classify_role_falls_back_to_description(config):
    # generic title, domain signal only shows up in the body
    assert classify_role("Software Engineer", "We work on object detection models.", config) == "CV"


def test_classify_role_title_takes_priority_over_description(config):
    # title is NLP-specific even though the body mentions a generic ML term too
    assert classify_role("NLP Engineer", "great machine learning team", config) == "NLP"


def test_screen_surfaces_role_category(config):
    s = screen(J(title="Computer Vision Engineer"), config)
    assert s.role_category == "CV"


# --- min_years_required: "years working on X" phrasing without the word "experience" ---

def test_min_years_catches_years_working_on_phrasing():
    # Real posting that used to evade the seniority gate entirely (min_years == None)
    # because the old regex required "experience"/"expérience" to co-occur with the number.
    assert min_years_required("4 + years working on large-scale ml codebases.") == 4


def test_min_years_still_ignores_company_age():
    assert min_years_required("founded 8 years ago in paris") is None
    assert min_years_required("we have been building this company for 10 years") is None


def test_min_years_still_catches_experience_phrasing():
    assert min_years_required("environ 3 ans d'expérience en machine learning") == 3
    assert min_years_required("proven track record... 2+ years of experience in ai/ml") == 2


# --- citizenship / eligibility hard gate ---

def test_citizenship_requirement_detected():
    assert has_citizenship_requirement(
        "eligibility: must hold citizenship in the target territory (france for now)."
    ) is True


def test_citizenship_requirement_not_confused_with_generic_clearance_language():
    # "security clearance" alone is a softer signal, not the explicit-citizenship red line.
    assert has_citizenship_requirement(
        "clearable: must meet all local requirements for high-level security clearance."
    ) is False


def test_screen_filters_job_with_citizenship_requirement(config):
    s = screen(J(desc="eligibility: must hold citizenship in the target territory (france)."),
               config)
    assert s.keep is True             # still stored, reviewable
    assert s.filtered is True
    assert "citizenship" in s.filter_reason


def test_citizenship_gate_can_be_disabled_via_config(config):
    cfg = {**config, "citizenship_gate": False}
    s = screen(J(desc="must hold citizenship in the target territory."), cfg)
    assert s.filtered is False


# --- client-facing / consulting soft signal ---

def test_client_facing_language_penalizes_score(config):
    plain = screen(J(title="AI Engineer", desc="build LLM applications"), config).score
    forward_deployed = screen(
        J(title="AI Engineer", desc="build LLM applications, forward deployed"), config
    ).score
    assert forward_deployed < plain


def test_client_facing_reason_surfaced(config):
    s = screen(J(desc="you'll join pre-sales calls with our customers"), config)
    assert any("client-facing" in r for r in s.reasons.split("; "))


# --- Europe-remote / other-France geography ---

def test_geo_bonus_ordering_other_france_below_europe_remote_below_major_city(config):
    other_france = screen(J(loc="Amiens, Hauts-de-France, France"), config).score
    europe_remote = screen(J(loc="Madrid, Madrid, Spain - Remote"), config).score
    major_city = screen(J(loc="Lyon, Auvergne-Rhône-Alpes, France"), config).score
    assert other_france < europe_remote < major_city


def test_europe_remote_bonus_disabled_via_config(config):
    cfg = {**config, "allow_remote_europe": False}
    with_bonus = screen(J(loc="Madrid, Madrid, Spain - Remote"), config).score
    without_bonus = screen(J(loc="Madrid, Madrid, Spain - Remote"), cfg).score
    assert without_bonus < with_bonus


def test_non_remote_foreign_city_outside_relocation_list_still_penalized(config):
    """A bare foreign city outside the BE/NL/DE/LU/IE relocation list with no
    remote signal must still be penalized as outside France."""
    s = screen(J(loc="Madrid, Spain"), config)
    assert "outside France" in s.reasons


@pytest.mark.parametrize("loc", [
    "Brussels, Belgium", "Amsterdam, Netherlands", "Berlin, Germany",
    "München (81671)", "Luxembourg", "Dublin, Ireland",
])
def test_relocation_eu_countries_tier_as_eu_onsite(config, loc):
    assert match.geo_tier(loc, config) == "eu_onsite"
    assert match.is_outside_france(loc, config) is True
    s = screen(J(loc=loc), config)
    assert "EU relocation target" in s.reasons


def test_eu_onsite_ranks_below_other_france_and_above_outside(config):
    outside = screen(J(loc="Madrid, Spain"), config).score
    eu_onsite = screen(J(loc="Amsterdam, Netherlands"), config).score
    other_france = screen(J(loc="Amiens, Hauts-de-France, France"), config).score
    assert outside < eu_onsite < other_france


@pytest.mark.parametrize("loc,expected", [
    ("Paris, Île-de-France", "France"),
    ("Lyon", "France"),
    ("Brest - 29", "France"),
    ("Brussels, Belgium", "Belgium"),
    ("Amsterdam, Netherlands", "Netherlands"),
    ("Berlin, Germany", "Germany"),
    ("Remote - Germany", "Germany"),
    ("Luxembourg", "Luxembourg"),
    ("Dublin, Ireland", "Ireland"),
    ("Madrid, Spain", "Other"),
    ("", "Other"),
])
def test_detect_country(config, loc, expected):
    assert match.detect_country(loc, config) == expected


# --- detect_remote_from_text (post-enrichment remote confirmation) ---

def test_detect_remote_from_text_finds_known_terms():
    from jobhunter.match import detect_remote_from_text
    assert detect_remote_from_text("This role is fully remote, work from home.")
    assert detect_remote_from_text("Poste en télétravail complet")
    assert detect_remote_from_text("100% Remote position")


def test_detect_remote_from_text_false_for_plain_description():
    from jobhunter.match import detect_remote_from_text
    assert detect_remote_from_text("You will work on our Berlin office team, on-site.") is False
    assert detect_remote_from_text("") is False
    assert detect_remote_from_text(None) is False


@pytest.mark.parametrize("loc,tier", [
    ("Puteaux - 92", "idf"), ("92 - Puteaux", "idf"),
    ("Brest - 29", "france"), ("06 - Valbonne", "france"), ("Saint-Denis - 974", "france"),
    ("Porto, Portugal", "outside"), ("München (81671)", "eu_onsite"),
])
def test_a_french_departement_number_marks_a_location_as_french(config, loc, tier):
    assert match.geo_tier(loc, config) == tier


# --- ESN label ---

def test_is_esn_matches_whole_words_only():
    from jobhunter.match import is_esn
    names = ["capgemini", "sii", "cgi"]
    assert is_esn("Capgemini Engineering", names)
    assert is_esn("SII", names)
    assert not is_esn("Siil Robotics", names)
    assert not is_esn("Logic Gie", names)


def test_configured_esn_list_labels_known_firms(config):
    from jobhunter.match import is_esn
    assert is_esn("Sopra Steria", config["esn_companies"])
    assert not is_esn("Dataiku", config["esn_companies"])
