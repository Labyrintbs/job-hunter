import json

from jobhunter.llm import provider


def test_backend_prefers_api_key(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
    assert provider.backend() == "anthropic-api"
    assert provider.available() is True


def test_backend_falls_back_to_cli(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setattr(provider.shutil, "which", lambda name: "/usr/bin/claude")
    assert provider.backend() == "claude-cli"


def test_unavailable_raises(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setattr(provider.shutil, "which", lambda name: None)
    monkeypatch.setattr(provider, "_CLI_FALLBACKS", [])   # don't leak the real machine's claude
    assert provider.available() is False
    assert provider.backend() == "none"
    try:
        provider.generate("hi")
        assert False, "should have raised"
    except provider.LLMUnavailable:
        pass


def test_cli_falls_back_to_known_install_paths(monkeypatch, tmp_path):
    # Simulates cron's bare PATH: `which` finds nothing, but the binary exists at a
    # known fallback location (e.g. ~/.local/bin, where the claude CLI installs).
    fake_claude = tmp_path / "claude"
    fake_claude.write_text("#!/bin/sh\necho hi")
    monkeypatch.setattr(provider.shutil, "which", lambda name: None)
    monkeypatch.setattr(provider, "_CLI_FALLBACKS", [fake_claude])
    assert provider._has_cli() is True
    assert provider._cli_path() == str(fake_claude)
    assert provider.backend() == "claude-cli"


def test_generate_json_extracts_object(monkeypatch):
    monkeypatch.setattr(provider, "generate",
                        lambda *a, **k: 'here you go:\n```json\n{"score": 80, "verdict": "good"}\n```')
    data = provider.generate_json("x")
    assert data["score"] == 80 and data["verdict"] == "good"


def test_generate_json_parses_strict_schema_output_directly(monkeypatch):
    # With json_schema, the CLI is expected to emit a bare, complete object -- no
    # prose/fences to strip, so this should parse without the regex-extraction fallback.
    monkeypatch.setattr(provider, "generate", lambda *a, **k: '{"score": 42}')
    data = provider.generate_json("x", json_schema={"type": "object"})
    assert data["score"] == 42


def test_generate_json_falls_back_to_extraction_if_schema_output_isnt_clean(monkeypatch):
    # e.g. the API backend, which doesn't enforce json_schema at all.
    monkeypatch.setattr(provider, "generate",
                        lambda *a, **k: 'sure:\n```json\n{"score": 7}\n```')
    data = provider.generate_json("x", json_schema={"type": "object"})
    assert data["score"] == 7


def test_cli_env_prepends_paths_node_lives_under(monkeypatch):
    # See provider._CLI_EXTRA_PATHS for why these need to be prepended under cron.
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    env = provider._cli_env()
    for p in provider._CLI_EXTRA_PATHS:
        assert p in env["PATH"]
    assert "/usr/bin:/bin" in env["PATH"]   # existing PATH preserved, not replaced


def test_cli_env_includes_nvm_node_bin_dir(monkeypatch, tmp_path):
    # This machine manages node via nvm, not Homebrew -- its bin dir is versioned
    # (~/.nvm/versions/node/v20.20.2/bin) and not covered by _CLI_EXTRA_PATHS.
    fake_home = tmp_path
    nvm_bin = fake_home / ".nvm" / "versions" / "node" / "v20.20.2" / "bin"
    nvm_bin.mkdir(parents=True)
    monkeypatch.setattr(provider.Path, "home", lambda: fake_home)
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    env = provider._cli_env()
    assert str(nvm_bin) in env["PATH"]


def test_nvm_bin_dirs_empty_when_nvm_not_installed(monkeypatch, tmp_path):
    monkeypatch.setattr(provider.Path, "home", lambda: tmp_path)   # no .nvm dir under here
    assert provider._nvm_bin_dirs() == []


def test_cli_env_does_not_duplicate_already_present_paths(monkeypatch):
    already = provider._CLI_EXTRA_PATHS[0]
    monkeypatch.setenv("PATH", f"{already}:/usr/bin")
    env = provider._cli_env()
    assert env["PATH"].count(already) == 1


def test_generate_cli_passes_env_with_extra_paths(monkeypatch):
    captured = {}

    def fake_run(cmd, **kw):
        captured["env"] = kw.get("env")
        class R:
            returncode = 0
            stdout = "hi"
            stderr = ""
        return R()

    monkeypatch.setattr(provider.subprocess, "run", fake_run)
    monkeypatch.setattr(provider, "_cli_path", lambda: "/usr/bin/claude")
    provider._generate_cli("prompt", None, 30)
    assert captured["env"] is not None
    for p in provider._CLI_EXTRA_PATHS:
        assert p in captured["env"]["PATH"]


def test_generate_cli_uses_the_given_model_else_the_default(monkeypatch):
    cmds = []

    def fake_run(cmd, **kw):
        cmds.append(cmd)
        class R:
            returncode = 0
            stdout = "hi"
            stderr = ""
        return R()

    monkeypatch.setattr(provider.subprocess, "run", fake_run)
    monkeypatch.setattr(provider, "_cli_path", lambda: "/usr/bin/claude")
    provider._generate_cli("p", None, 30, model="some-model")
    provider._generate_cli("p", None, 30)
    assert cmds[0][cmds[0].index("--model") + 1] == "some-model"
    assert cmds[1][cmds[1].index("--model") + 1] == provider.MODEL


def test_generate_cli_passes_json_schema_flag(monkeypatch):
    captured = {}

    def fake_run(cmd, **kw):
        captured["cmd"] = cmd
        class R:
            returncode = 0
            stdout = '{"score": 1}'
            stderr = ""
        return R()

    monkeypatch.setattr(provider.subprocess, "run", fake_run)
    monkeypatch.setattr(provider, "_cli_path", lambda: "/usr/bin/claude")
    schema = {"type": "object", "required": ["score"]}
    provider._generate_cli("prompt", None, 30, json_schema=schema)
    assert "--json-schema" in captured["cmd"]
    idx = captured["cmd"].index("--json-schema")
    assert captured["cmd"][idx + 1] == json.dumps(schema)


def test_gemini_cli_falls_back_to_known_install_paths(monkeypatch, tmp_path):
    fake_agy = tmp_path / "agy"
    fake_agy.write_text("#!/bin/sh\necho hi")
    monkeypatch.setattr(provider.shutil, "which", lambda name: None)
    monkeypatch.setattr(provider, "_GEMINI_CLI_FALLBACKS", [fake_agy])
    assert provider._gemini_cli_path() == str(fake_agy)
    assert provider.backend("gemini") == "gemini-cli"


def test_config_default_provider_is_gemini(monkeypatch):
    monkeypatch.delenv("JOBHUNTER_LLM_PROVIDER", raising=False)
    assert provider.active_provider() == "gemini"


def test_active_provider_precedence_env_db_config(tmp_db, monkeypatch):
    monkeypatch.setattr(provider, "USE_DB_SETTINGS", True)
    monkeypatch.delenv("JOBHUNTER_LLM_PROVIDER", raising=False)
    monkeypatch.setattr(provider, "_llm_config", lambda: {"provider": "claude"})
    assert provider.active_provider() == "claude"

    provider.set_active_provider("gemini")
    assert provider.active_provider() == "gemini"

    monkeypatch.setenv("JOBHUNTER_LLM_PROVIDER", "claude")
    assert provider.active_provider() == "claude"


def test_resolve_model_maps_tiers_across_providers():
    assert provider._resolve_model(None, "gemini") == provider.GEMINI_MODEL
    assert provider._resolve_model(provider.MODEL, "gemini") == provider.GEMINI_MODEL
    assert provider._resolve_model(provider.FAST_MODEL, "gemini") == provider.GEMINI_FAST_MODEL
    assert provider._resolve_model("gemini-4-carbon-high", "gemini") == "gemini-4-carbon-high"
    assert provider._resolve_model(provider.GEMINI_FAST_MODEL, "claude") in (provider.MODEL, provider.FAST_MODEL)
    assert provider._resolve_model(provider.GEMINI_MODEL, "claude") == provider.MODEL


def test_generate_gemini_cli_flags_schema_and_usage_logging(tmp_db, monkeypatch):
    monkeypatch.setattr(provider, "LOG_CALLS", True)
    captured = {}
    envelope = {
        "conversation_id": "c1",
        "status": "SUCCESS",
        "response": '{"ok": true}\n',
        "structured_output": {"ok": True},
        "duration_seconds": 1.5,
        "num_turns": 1,
        "usage": {
            "input_tokens": 1000,
            "output_tokens": 50,
            "thinking_tokens": 30,
            "cache_read_tokens": 400,
            "total_tokens": 1050,
        },
    }

    def fake_run(cmd, **kw):
        captured["cmd"] = cmd
        captured["env"] = kw.get("env")
        class R:
            returncode = 0
            stdout = json.dumps(envelope)
            stderr = ""
        return R()

    monkeypatch.setattr(provider.subprocess, "run", fake_run)
    monkeypatch.setattr(provider, "_gemini_cli_path", lambda: "/usr/bin/agy")
    monkeypatch.setenv("JOBHUNTER_LLM_PROVIDER", "gemini")
    schema = {"type": "object", "required": ["ok"]}

    out = provider.generate_json("hello", system="sys rules", json_schema=schema,
                                 model=provider.FAST_MODEL, step="judge")
    assert out == {"ok": True}
    cmd = captured["cmd"]
    assert cmd[0] == "/usr/bin/agy"
    assert cmd[cmd.index("--model") + 1] == provider.GEMINI_FAST_MODEL
    assert cmd[cmd.index("--output-format") + 1] == "json"
    assert "--disable-slash-commands" in cmd
    assert cmd[cmd.index("--json-schema") + 1] == json.dumps(schema)
    assert "sys rules" in cmd[cmd.index("-p") + 1] and "hello" in cmd[cmd.index("-p") + 1]
    assert captured["env"]["AGY_CLI_DISABLE_AUTO_UPDATE"] == "true"

    from jobhunter import db
    with db.connect() as conn:
        (row,) = db.llm_calls_since(conn)
    assert (row["step"], row["model"], row["backend"], row["ok"]) == (
        "judge", provider.GEMINI_FAST_MODEL, "gemini-cli", 1)
    # 1000 raw input includes 400 cache_read; 50 raw output already includes 30 thinking (total == 1050).
    assert (row["input_tokens"], row["cache_read"], row["output_tokens"]) == (600, 400, 50)
    assert row["duration_ms"] == 1500


def test_generate_gemini_cli_logs_error_and_raises_on_failure(tmp_db, monkeypatch):
    monkeypatch.setattr(provider, "LOG_CALLS", True)
    envelope = {"status": "ERROR", "error": "quota exceeded", "response": "", "duration_seconds": 0.2}

    def fake_run(cmd, **kw):
        class R:
            returncode = 1
            stdout = json.dumps(envelope)
            stderr = ""
        return R()

    monkeypatch.setattr(provider.subprocess, "run", fake_run)
    monkeypatch.setattr(provider, "_gemini_cli_path", lambda: "/usr/bin/agy")
    try:
        provider._generate_gemini_cli("p", None, 30, step="dedup")
        assert False, "should have raised"
    except provider.LLMUnavailable as exc:
        assert "quota exceeded" in str(exc)

    from jobhunter import db
    with db.connect() as conn:
        (row,) = db.llm_calls_since(conn)
    assert row["ok"] == 0 and row["backend"] == "gemini-cli" and "quota exceeded" in row["error"]


def test_auto_fallback_retries_other_provider_only_when_enabled(monkeypatch):
    calls = []
    monkeypatch.setenv("JOBHUNTER_LLM_PROVIDER", "claude")
    monkeypatch.setattr(provider, "backend", lambda p=None: "gemini-cli" if p == "gemini" else "claude-cli")

    def fake_for(pname, *a, **kw):
        calls.append(pname)
        if pname == "claude":
            raise provider.LLMUnavailable("session limit")
        return "from-gemini"

    monkeypatch.setattr(provider, "_generate_for", fake_for)

    monkeypatch.setenv("JOBHUNTER_LLM_FALLBACK", "0")
    try:
        provider.generate("hi")
        assert False, "should not fall back when disabled"
    except provider.LLMUnavailable:
        pass
    assert calls == ["claude"]

    calls.clear()
    monkeypatch.setenv("JOBHUNTER_LLM_FALLBACK", "1")
    assert provider.generate("hi") == "from-gemini"
    assert calls == ["claude", "gemini"]

    # Explicit provider_name never silently falls back to the other provider.
    calls.clear()
    try:
        provider.generate("hi", provider_name="claude")
        assert False, "explicit provider_name should not fall back"
    except provider.LLMUnavailable:
        pass
    assert calls == ["claude"]


def test_cli_llm_use_persists_provider_and_fallback(tmp_db, monkeypatch, capsys):
    from jobhunter import cli
    monkeypatch.setattr(provider, "USE_DB_SETTINGS", True)
    monkeypatch.delenv("JOBHUNTER_LLM_PROVIDER", raising=False)
    monkeypatch.delenv("JOBHUNTER_LLM_FALLBACK", raising=False)

    assert cli.main(["llm-use", "gemini", "--fallback"]) == 0
    assert provider.active_provider() == "gemini"
    assert provider.auto_fallback_enabled() is True

    assert cli.main(["llm-status"]) == 0
    out = capsys.readouterr().out
    assert "Active provider: gemini" in out and "auto_fallback=True" in out

    assert cli.main(["llm-use", "claude", "--no-fallback"]) == 0
    assert provider.active_provider() == "claude"
    assert provider.auto_fallback_enabled() is False


def test_gemini_quota_error_falls_back_to_agy_claude_pool(monkeypatch):
    seen_models = []
    monkeypatch.setenv("JOBHUNTER_LLM_PROVIDER", "gemini")
    monkeypatch.setenv("JOBHUNTER_GEMINI_3P_FALLBACK", "1")
    monkeypatch.setattr(provider, "_has_gemini_cli", lambda: True)

    def fake_gemini_cli(prompt, system, timeout, json_schema=None, model=None, step=""):
        seen_models.append(model)
        if model == provider.GEMINI_FAST_MODEL:
            raise provider.LLMUnavailable("agy CLI failed (rc=1): 429 quota exceeded")
        return "from-agy-claude"

    monkeypatch.setattr(provider, "_generate_gemini_cli", fake_gemini_cli)
    assert provider.generate("hi", model=provider.FAST_MODEL) == "from-agy-claude"
    assert seen_models == [provider.GEMINI_FAST_MODEL, provider.AGY_CLAUDE_FAST_MODEL]

    # Non-quota errors (e.g. auth / invalid args) do not switch pools.
    seen_models.clear()
    monkeypatch.setattr(provider, "_generate_gemini_cli",
                        lambda *a, **kw: (_ for _ in ()).throw(provider.LLMUnavailable("not logged in")))
    try:
        provider.generate("hi")
        assert False, "non-quota error should not fall back to 3P pool"
    except provider.LLMUnavailable:
        pass

    # Disabled flag does not switch pools even on quota error.
    seen_models.clear()
    monkeypatch.setenv("JOBHUNTER_GEMINI_3P_FALLBACK", "0")
    monkeypatch.setattr(provider, "_generate_gemini_cli", fake_gemini_cli)
    try:
        provider.generate("hi")
        assert False, "should not fall back when disabled"
    except provider.LLMUnavailable:
        pass
    assert seen_models == [provider.GEMINI_MODEL]
