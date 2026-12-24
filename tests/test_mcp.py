"""Unit + MCP protocol tests for jobhunter/mcp_server.py.

Covers three testing layers:
  1. Happy-path onboarding (candidate profile, backup before overwrite, CV template
     validation) and email-sync status updates.
  2. Fault-injection / bad LLM arguments: every malformed call returns structured
     {"ok": False, "error": ..., "hint": ...} and logs to SQLite `mcp_calls` instead
     of crashing the server.
  3. Real MCPServer protocol dispatch (list_tools, list_resources, list_prompts,
     call_tool).
"""
from __future__ import annotations

import asyncio
from pathlib import Path

from jobhunter import config as cfg_mod, db, mcp_server as M
from jobhunter.models import Job


def test_candidate_profile_save_creates_backup_before_overwrite(tmp_db, tmp_path, monkeypatch):
    cand_path = tmp_path / "candidate.yaml"
    backup_dir = tmp_path / "backups"
    monkeypatch.setattr(M, "CANDIDATE_PATH", cand_path)
    monkeypatch.setattr(cfg_mod, "BACKUP_DIR", backup_dir)

    r1 = M.tool_update_candidate_profile({"name": "Alex", "target_roles": ["ML Engineer"]})
    assert r1["ok"] is True and r1["backup"] == ""
    assert "Alex" in cand_path.read_text(encoding="utf-8")

    # Second write without overwrite=True must refuse and leave the file untouched
    r_blocked = M.tool_update_candidate_profile({"name": "Accidental", "target_roles": ["AI Engineer"]})
    assert r_blocked["ok"] is False and "overwrite=True" in r_blocked["hint"]
    assert "Alex" in cand_path.read_text(encoding="utf-8") and "Accidental" not in cand_path.read_text(encoding="utf-8")

    # Second write with overwrite=True must save a timestamped backup before overwriting
    r2 = M.tool_update_candidate_profile({"name": "Alex Updated", "target_roles": ["AI Engineer"]}, overwrite=True)
    assert r2["ok"] is True and r2["backup"] != ""
    assert Path(r2["backup"]).exists()
    assert "Alex Updated" in cand_path.read_text(encoding="utf-8")


def test_get_config_detects_existing_cli_setup(tmp_db, tmp_path, monkeypatch):
    monkeypatch.setattr(M, "CANDIDATE_PATH", tmp_path / "candidate.yaml")
    monkeypatch.setattr(M, "REPO_ROOT", tmp_path)
    (tmp_path / "templates").mkdir()
    fresh = M.tool_get_config("candidate")
    assert fresh["ok"] is True
    assert fresh["candidate_configured"] is False
    assert fresh["has_existing_setup"] is False

    # Adding a base CV marks the repo as already configured for CLI users
    (tmp_path / "templates" / "cv_base_en_1p.tex").write_text("% cv", encoding="utf-8")
    existing = M.tool_get_config("candidate")
    assert existing["has_existing_setup"] is True


def test_validate_cv_template_accepts_example_and_rejects_broken_latex(tmp_db):
    example = (cfg_mod.REPO_ROOT / "templates" / "cv_base.example.tex").read_text(encoding="utf-8")
    ok = M.tool_validate_and_save_cv_template(example, language="en", pages=1, save=False, compile_check=False)
    assert ok["ok"] is True
    assert ok["parsed"]["experiences"] >= 1
    assert ok["parsed"]["projects"] >= 1
    assert ok["parsed"]["skills"] >= 1

    bad = M.tool_validate_and_save_cv_template("plain text resume, not latex", save=False, compile_check=False)
    assert bad["ok"] is False and "hint" in bad


def test_email_sync_find_and_update_status_with_deadline_and_notes(tmp_db):
    with db.connect() as conn:
        jid, _ = db.upsert_job(conn, Job(source="wttj", external_id="e1", title="GenAI Engineer",
                                         company="Deloitte", location="Paris", url="http://x/e1"), 75, "r")
        db.update_status(conn, jid, "applied")

    found = M.tool_find_applied_jobs("deloitte")
    assert found["ok"] is True and len(found["matches"]) == 1
    assert found["matches"][0]["id"] == jid

    upd = M.tool_update_job_status(jid, status="test", test_due_at="2026-12-31",
                                   notes="Online test email received (69 min)")
    assert upd["ok"] is True

    detail = M.tool_get_job(jid)
    assert detail["job"]["status"] == "test"
    assert detail["job"]["test_due_at"] == "2026-12-31"
    assert "69 min" in detail["job"]["notes"]


def test_bad_llm_inputs_return_structured_errors_and_log_to_mcp_calls(tmp_db):
    # Bad status, bad date, missing job, disallowed search key, unknown source
    r1 = M.tool_update_job_status(1, status="invalid_status")
    r2 = M.tool_update_job_status(1, status="test", test_due_at="next Tuesday")
    r3 = M.tool_get_job(999999)
    r4 = M.tool_update_search_config({"dangerous_unknown_key": True})
    r5 = M.tool_fetch_source("nonexistent_board")

    for r in (r1, r2, r3, r4, r5):
        assert r["ok"] is False and r.get("error") and r.get("hint")

    health = M.tool_mcp_health(limit=10)
    assert health["ok"] is True
    assert health["failures"] >= 5
    tools_failed = {c["tool"] for c in health["calls"] if not c["ok"]}
    assert {"update_job_status", "get_job", "update_search_config", "fetch_source"} <= tools_failed


def test_unexpected_exception_is_caught_and_logged_without_crashing(tmp_db, monkeypatch):
    monkeypatch.setattr(M.pipeline, "enrich_one", lambda _: (_ for _ in ()).throw(RuntimeError("network boom")))
    res = M.tool_enrich_job(42)
    assert res["ok"] is False
    assert "RuntimeError: network boom" in res["error"]
    health = M.tool_mcp_health(limit=5)
    assert any(c["tool"] == "enrich_job" and not c["ok"] and "network boom" in c["error"] for c in health["calls"])


def test_cli_guide_returns_local_commands_and_rejects_unknown_topic(tmp_db):
    res = M.tool_get_cli_guide("all")
    assert res["ok"] is True
    assert {"daily", "web", "tailor", "startups", "schedule", "mcp"} <= set(res["guide"])
    daily_cmds = " ".join(c["cmd"] for c in res["guide"]["daily"]["commands"])
    assert "-m jobhunter.cli run" in daily_cmds

    one = M.tool_get_cli_guide("schedule")
    assert one["ok"] is True and list(one["guide"]) == ["schedule"]

    bad = M.tool_get_cli_guide("nonexistent")
    assert bad["ok"] is False and bad.get("hint")


def test_mcp_server_protocol_lists_tools_resources_prompts_and_calls_tool(tmp_db):
    with db.connect() as conn:
        db.upsert_job(conn, Job(source="wttj", external_id="p1", title="ML Engineer",
                                company="Acme", location="Paris", url="http://x/p1"), 70, "r")

    server = M.create_server()
    assert server.instructions
    assert "candidate_configured=False" in server.instructions
    assert "has_existing_setup=False" in server.instructions
    assert "never call update_candidate_profile" in server.instructions
    assert "find_applied_jobs" in server.instructions
    assert "get_cli_guide" in server.instructions

    async def _check():
        tools = await server.list_tools()
        tool_names = {t.name for t in tools}
        assert {"get_config", "update_candidate_profile", "validate_and_save_cv_template",
                "list_jobs", "find_applied_jobs", "update_job_status", "compile_cv",
                "get_cli_guide", "mcp_health"} <= tool_names

        resources = await server.list_resources()
        res_uris = {str(r.uri) for r in resources}
        assert "jobhunter://stats" in res_uris
        assert "jobhunter://templates/cv-example" in res_uris

        prompts = await server.list_prompts()
        prompt_names = {p.name for p in prompts}
        assert {"onboard_new_user", "sync_emails_to_applications"} <= prompt_names

        out = await server.call_tool("list_jobs", {"q": "Acme"})
        assert "Acme" in str(out)

    asyncio.run(_check())
