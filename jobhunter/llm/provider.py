"""Provider-agnostic LLM seam (Claude and Gemini).

Active provider (claude | gemini) is resolved in priority order:
  1. JOBHUNTER_LLM_PROVIDER env var (one-off CLI override).
  2. SQLite app_settings['llm_provider'] (set via `jobhunter llm-use` or /usage).
  3. config/search.yaml llm.provider (default: 'claude').

Within Claude: ANTHROPIC_API_KEY (SDK) -> local `claude` CLI.
Within Gemini: local Antigravity `agy` CLI.
With auto-fallback enabled (JOBHUNTER_LLM_FALLBACK / app_settings / config), an
LLMUnavailable error from the active provider retries once on the other provider.

Callers should degrade gracefully: check `available()` or catch LLMUnavailable.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

PROVIDERS = ("claude", "gemini")
DEFAULT_TIMEOUT = 180
LOG_CALLS = True          # every call is recorded for the /usage page; tests switch this off
USE_DB_SETTINGS = True    # read persisted provider/fallback from SQLite; tests switch this off
_DEFAULT_SYSTEM = "You are a concise, factual assistant."
# JOBHUNTER_CLI_SLIM=1 starts the Claude CLI without its default setup (Claude Code's own system
# prompt, tools, skills, MCP servers, settings), which otherwise adds tens of thousands of
# input tokens to every call; the call then carries only our own system prompt.
SLIM = os.environ.get("JOBHUNTER_CLI_SLIM") == "1"
_SLIM_FLAGS = ["--tools", "", "--disable-slash-commands", "--strict-mcp-config",
               "--setting-sources", "", "--no-session-persistence"]
MODEL = os.environ.get("JOBHUNTER_MODEL", "claude-sonnet-5-5")
# Cheaper model for calls that only classify or pick ids (block selection, fit judge);
# pass model=FAST_MODEL. Anything that writes text for the CV or letter uses MODEL.
FAST_MODEL = os.environ.get("JOBHUNTER_FAST_MODEL", "claude-sonnet-5")
GEMINI_MODEL = os.environ.get("JOBHUNTER_GEMINI_MODEL", "claude-sonnet-5-5-low")
GEMINI_FAST_MODEL = os.environ.get("JOBHUNTER_GEMINI_FAST_MODEL", "claude-sonnet-5-5-low")
# Alternative pool inside the same Google Antigravity subscription (`agy`), used when
# the primary pool hits a quota limit and gemini_3p_fallback is enabled.
AGY_CLAUDE_MODEL = os.environ.get("JOBHUNTER_AGY_CLAUDE_MODEL", "gemini-4-neon-low")
AGY_CLAUDE_FAST_MODEL = os.environ.get("JOBHUNTER_AGY_CLAUDE_FAST_MODEL", "gemini-4-hydrogen-medium")
_QUOTA_ERROR_RE = re.compile(
    r"quota|rate.?limit|limit\s+(?:reached|exceeded)|resource.?exhausted|\b429\b|out of capacity",
    re.IGNORECASE,
)

# cron/launchd runs with a bare minimal PATH that won't include where `claude` or `agy`
# actually live (~/.local/bin, ~/.gemini/bin), so PATH-only lookup silently disables them.
_CLI_FALLBACKS = [
    Path.home() / ".local" / "bin" / "claude",
    Path("/opt/homebrew/bin/claude"),
    Path("/usr/local/bin/claude"),
]
_GEMINI_CLI_FALLBACKS = [
    Path.home() / ".gemini" / "bin" / "agy",
    Path("/opt/homebrew/bin/agy"),
    Path("/usr/local/bin/agy"),
]

# macOS cron/launchd's default PATH never includes these, so `claude`'s own
# SessionEnd hook (which shells out to `node`) fails with "node: command not
# found" even after `claude` itself was found via _CLI_FALLBACKS above.
_CLI_EXTRA_PATHS = ["/usr/local/bin", "/opt/homebrew/bin"]


def _nvm_bin_dirs() -> list[str]:
    """Node managed via nvm (rather than Homebrew) doesn't live at a fixed path --
    it's versioned under ~/.nvm/versions/node/<version>/bin. Glob for whatever's
    installed rather than hardcoding a version that will drift on the next nvm
    upgrade."""
    nvm_versions = Path.home() / ".nvm" / "versions" / "node"
    if not nvm_versions.exists():
        return []
    return [str(p / "bin") for p in nvm_versions.iterdir() if (p / "bin").is_dir()]


def _cli_env() -> dict:
    env = os.environ.copy()
    extra = [p for p in _CLI_EXTRA_PATHS + _nvm_bin_dirs() if p not in env.get("PATH", "")]
    if extra:
        env["PATH"] = ":".join(extra + [env.get("PATH", "")])
    return env


def _gemini_cli_env() -> dict:
    env = _cli_env()
    # Prevent interactive update prompts from polluting --output-format json stdout.
    env["AGY_CLI_DISABLE_AUTO_UPDATE"] = "true"
    return env


class LLMUnavailable(RuntimeError):
    pass


def _read_db_setting(key: str) -> str:
    if not USE_DB_SETTINGS:
        return ""
    try:
        from .. import db
        if not db.DB_PATH.exists():
            return ""
        with db.connect() as conn:
            return db.get_setting(conn, key, "")
    except Exception:
        return ""


def _llm_config() -> dict:
    try:
        from ..config import load_search_config
        return load_search_config().get("llm") or {}
    except Exception:
        return {}


def _parse_bool(val: object) -> bool | None:
    if isinstance(val, bool):
        return val
    s = str(val or "").strip().lower()
    if s in ("1", "true", "yes", "on"):
        return True
    if s in ("0", "false", "no", "off"):
        return False
    return None


def active_provider() -> str:
    """Active provider ('claude' or 'gemini'): env var -> SQLite app_settings -> search.yaml."""
    for raw in (os.environ.get("JOBHUNTER_LLM_PROVIDER"),
                _read_db_setting("llm_provider"),
                _llm_config().get("provider")):
        name = (raw or "").strip().lower()
        if name in PROVIDERS:
            return name
    return "claude"


def auto_fallback_enabled() -> bool:
    """Whether an LLMUnavailable error retries once on the other provider."""
    for raw in (os.environ.get("JOBHUNTER_LLM_FALLBACK"),
                _read_db_setting("llm_fallback"),
                _llm_config().get("fallback")):
        parsed = _parse_bool(raw)
        if parsed is not None:
            return parsed
    return False


def gemini_3p_fallback_enabled() -> bool:
    """Whether a Gemini quota error retries once on the Google-subscription Claude pool via agy."""
    for raw in (os.environ.get("JOBHUNTER_GEMINI_3P_FALLBACK"),
                _read_db_setting("llm_gemini_3p_fallback"),
                _llm_config().get("gemini_3p_fallback")):
        parsed = _parse_bool(raw)
        if parsed is not None:
            return parsed
    return False


def set_active_provider(name: str) -> str:
    name = (name or "").strip().lower()
    if name not in PROVIDERS:
        raise ValueError(f"unknown provider {name!r}; expected one of {', '.join(PROVIDERS)}")
    from .. import db
    db.init_db()
    with db.connect() as conn:
        db.set_setting(conn, "llm_provider", name)
    return name


def set_auto_fallback(enabled: bool) -> bool:
    from .. import db
    db.init_db()
    with db.connect() as conn:
        db.set_setting(conn, "llm_fallback", "1" if enabled else "0")
    return bool(enabled)


def set_gemini_3p_fallback(enabled: bool) -> bool:
    from .. import db
    db.init_db()
    with db.connect() as conn:
        db.set_setting(conn, "llm_gemini_3p_fallback", "1" if enabled else "0")
    return bool(enabled)


def provider_for_backend(backend_name: str) -> str:
    return "gemini" if (backend_name or "").startswith("gemini") else "claude"


def _has_api_key() -> bool:
    return bool(os.environ.get("ANTHROPIC_API_KEY"))


def _cli_path() -> str | None:
    found = shutil.which("claude")
    if found:
        return found
    for p in _CLI_FALLBACKS:
        if p.exists():
            return str(p)
    return None


def _has_cli() -> bool:
    return _cli_path() is not None


def _gemini_cli_path() -> str | None:
    found = shutil.which("agy")
    if found:
        return found
    for p in _GEMINI_CLI_FALLBACKS:
        if p.exists():
            return str(p)
    return None


def _has_gemini_cli() -> bool:
    return _gemini_cli_path() is not None


def backend(provider_name: str | None = None) -> str:
    chosen = (provider_name or active_provider()).lower()
    if chosen == "gemini":
        return "gemini-cli" if _has_gemini_cli() else "none"
    if _has_api_key():
        return "anthropic-api"
    if _has_cli():
        return "claude-cli"
    return "none"


def available(provider_name: str | None = None) -> bool:
    if provider_name is not None:
        return backend(provider_name) != "none"
    active = active_provider()
    if backend(active) != "none":
        return True
    if auto_fallback_enabled():
        other = "gemini" if active == "claude" else "claude"
        return backend(other) != "none"
    return False


def _resolve_model(model: str | None, provider_name: str) -> str:
    """Map default / FAST_MODEL tier tokens onto the target provider's models so callers
    can keep passing model=provider.FAST_MODEL regardless of which provider is active."""
    if provider_name == "gemini":
        if model is None or model == MODEL:
            return GEMINI_MODEL
        if model == FAST_MODEL:
            return GEMINI_FAST_MODEL
        return model
    if model is None or model == GEMINI_MODEL:
        return MODEL
    if model == GEMINI_FAST_MODEL:
        return FAST_MODEL
    return model


def status() -> dict:
    """Snapshot of the active provider, fallback settings, and both providers' readiness."""
    active = active_provider()
    return {
        "provider": active,
        "backend": backend(active),
        "available": available(),
        "fallback": auto_fallback_enabled(),
        "gemini_3p_fallback": gemini_3p_fallback_enabled(),
        "providers": {
            "claude": {"backend": backend("claude"), "available": backend("claude") != "none",
                       "model": MODEL, "fast_model": FAST_MODEL},
            "gemini": {"backend": backend("gemini"), "available": backend("gemini") != "none",
                       "model": GEMINI_MODEL, "fast_model": GEMINI_FAST_MODEL,
                       "alt_model": AGY_CLAUDE_MODEL, "alt_fast_model": AGY_CLAUDE_FAST_MODEL},
        },
    }


def _log_call(step: str, model: str, backend_name: str, prompt_chars: int, usage: dict | None = None,
              duration_ms: int = 0, cost_reported: float = 0.0, slim: bool = False,
              error: str = "") -> None:
    """Record one call for the /usage page. Logging must never break a call, so any failure
    (database locked, no database in a test) is swallowed."""
    if not LOG_CALLS:
        return
    usage = usage or {}
    cache = usage.get("cache_creation") or {}
    write_1h = cache.get("ephemeral_1h_input_tokens", 0) or 0
    write_5m = cache.get("ephemeral_5m_input_tokens", 0) or 0
    if not (write_1h or write_5m):
        write_5m = usage.get("cache_creation_input_tokens", 0) or 0
    try:
        from .. import db
        with db.connect() as conn:
            db.record_llm_call(
                conn, step=step or "other", model=model, backend=backend_name,
                input_tokens=usage.get("input_tokens", 0) or 0,
                cache_read=usage.get("cache_read_input_tokens", 0) or 0,
                cache_write_5m=write_5m, cache_write_1h=write_1h,
                output_tokens=usage.get("output_tokens", 0) or 0,
                cost_reported=cost_reported, duration_ms=duration_ms,
                prompt_chars=prompt_chars, slim=int(slim), ok=int(not error), error=error[:300])
    except Exception:
        pass


def _generate_api(prompt: str, system: str | None, max_tokens: int, model: str | None = None,
                  step: str = "") -> str:
    import anthropic

    client = anthropic.Anthropic()
    model = model or MODEL
    system = system or _DEFAULT_SYSTEM
    started = time.monotonic()
    try:
        msg = client.messages.create(
            model=model,
            max_tokens=max_tokens,
            system=system,
            messages=[{"role": "user", "content": prompt}],
        )
    except Exception as exc:
        _log_call(step, model, "anthropic-api", len(prompt) + len(system), error=str(exc))
        raise
    usage = {k: getattr(msg.usage, k, 0) for k in
             ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")}
    _log_call(step, model, "anthropic-api", len(prompt) + len(system), usage,
              duration_ms=int((time.monotonic() - started) * 1000))
    return "".join(block.text for block in msg.content if getattr(block, "type", "") == "text").strip()


def _parse_cli_output(stdout: str, json_schema: dict | None) -> tuple[str, dict]:
    """(answer text, the CLI's result object) from `--output-format json`; plain text
    stdout (no JSON envelope) comes back as itself with an empty object."""
    try:
        data = json.loads(stdout)
    except ValueError:
        return stdout.strip(), {}
    if not isinstance(data, dict) or "result" not in data:
        return stdout.strip(), {}
    if json_schema and data.get("structured_output") is not None:
        return json.dumps(data["structured_output"]), data
    return (data.get("result") or "").strip(), data


def _generate_cli(prompt: str, system: str | None, timeout: int,
                  json_schema: dict | None = None, model: str | None = None,
                  step: str = "", slim: bool | None = None) -> str:
    model = model or MODEL
    slim = SLIM if slim is None else slim
    cmd = [_cli_path() or "claude", "-p", prompt, "--model", model, "--output-format", "json"]
    if slim:
        cmd += ["--system-prompt", system or _DEFAULT_SYSTEM, *_SLIM_FLAGS]
    elif system:
        cmd += ["--append-system-prompt", system]
    if json_schema:
        # Structured-output validation -- the CLI has no --max-tokens equivalent, so this
        # (not a token cap) is what actually prevents truncated/invalid JSON on longer
        # responses: the model is constrained to emit a complete object matching the schema.
        cmd += ["--json-schema", json.dumps(json_schema)]
    chars = len(prompt) + len(system or "")
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=_cli_env())
    except subprocess.TimeoutExpired:
        _log_call(step, model, "claude-cli", chars, slim=slim, error=f"timeout after {timeout}s")
        raise
    text, data = _parse_cli_output(proc.stdout, json_schema)
    meta = dict(usage=data.get("usage"), duration_ms=data.get("duration_ms") or 0,
                cost_reported=data.get("total_cost_usd") or 0.0, slim=slim)
    if proc.returncode != 0:
        # The CLI prints errors like usage limits / "Not logged in" to stdout, not stderr.
        message = f"claude CLI failed (rc={proc.returncode}): {(proc.stderr or text).strip()[:300]}"
        _log_call(step, model, "claude-cli", chars, error=message, **meta)
        raise LLMUnavailable(message)
    _log_call(step, model, "claude-cli", chars, **meta)
    return text


def _parse_gemini_cli_output(stdout: str, json_schema: dict | None) -> tuple[str, dict]:
    """(answer text, envelope dict) from `agy -p ... --output-format json`."""
    try:
        data = json.loads(stdout)
    except ValueError:
        return stdout.strip(), {}
    if not isinstance(data, dict) or ("response" not in data and "structured_output" not in data):
        return stdout.strip(), {}
    if json_schema and data.get("structured_output") is not None:
        return json.dumps(data["structured_output"]), data
    return (data.get("response") or "").strip(), data


def _normalize_gemini_usage(usage: dict | None) -> dict:
    """Map agy's usage fields onto _log_call's schema. In agy JSON output, total_tokens
    equals input_tokens + output_tokens (thinking_tokens is already included in output_tokens;
    cache_read_tokens is already included in input_tokens), so avoid double-counting either."""
    if not usage:
        return {}
    raw_in = usage.get("input_tokens", 0) or 0
    raw_out = usage.get("output_tokens", 0) or 0
    thinking = usage.get("thinking_tokens", 0) or 0
    cache_read = usage.get("cache_read_tokens", 0) or 0
    total = usage.get("total_tokens", 0) or 0
    out_tokens = raw_out + thinking if (thinking and total == raw_in + raw_out + thinking) else raw_out
    non_cached = max(0, raw_in - cache_read) if (cache_read and total == raw_in + out_tokens) else raw_in
    return {
        "input_tokens": non_cached,
        "cache_read_input_tokens": cache_read,
        "output_tokens": out_tokens,
    }


_GEMINI_NO_TOOLS = "Do not call any tools, read files, or run commands; answer directly in one turn from the text below."


def _generate_gemini_cli(prompt: str, system: str | None, timeout: int,
                         json_schema: dict | None = None, model: str | None = None,
                         step: str = "") -> str:
    model = model or GEMINI_MODEL
    # agy print mode has no --system-prompt flag and runs as an agent with tools enabled;
    # prepend instructions and run from an empty temp dir so it never loads the repo's
    # GEMINI.md or triggers multi-turn repo tool calls.
    body = f"{system}\n\n---\n\n{prompt}" if system else prompt
    full_prompt = f"{_GEMINI_NO_TOOLS}\n\n{body}"
    cmd = [_gemini_cli_path() or "agy", "-p", full_prompt, "--model", model,
           "--output-format", "json", "--disable-slash-commands"]
    if json_schema:
        cmd += ["--json-schema", json.dumps(json_schema)]
    chars = len(prompt) + len(system or "")
    try:
        with tempfile.TemporaryDirectory() as tmp:
            proc = subprocess.run(cmd, cwd=tmp, capture_output=True, text=True,
                                  timeout=timeout, env=_gemini_cli_env())
    except subprocess.TimeoutExpired:
        _log_call(step, model, "gemini-cli", chars, error=f"timeout after {timeout}s")
        raise
    text, data = _parse_gemini_cli_output(proc.stdout, json_schema)
    meta = dict(usage=_normalize_gemini_usage(data.get("usage")),
                duration_ms=int((data.get("duration_seconds") or 0) * 1000))
    status_val = data.get("status")
    if proc.returncode != 0 or (status_val and status_val != "SUCCESS"):
        detail = (proc.stderr or data.get("error") or text or f"status={status_val}").strip()[:300]
        message = f"agy CLI failed (rc={proc.returncode}): {detail}"
        _log_call(step, model, "gemini-cli", chars, error=message, **meta)
        raise LLMUnavailable(message)
    _log_call(step, model, "gemini-cli", chars, **meta)
    return text


def _is_quota_error(exc: Exception) -> bool:
    return bool(_QUOTA_ERROR_RE.search(str(exc)))


def _agy_claude_model(model: str | None) -> str:
    return AGY_CLAUDE_FAST_MODEL if model in (FAST_MODEL, GEMINI_FAST_MODEL) else AGY_CLAUDE_MODEL


def _generate_for(provider_name: str, prompt: str, system: str | None, max_tokens: int,
                  timeout: int, json_schema: dict | None, model: str | None,
                  step: str, slim: bool | None) -> str:
    resolved_model = _resolve_model(model, provider_name)
    if provider_name == "gemini":
        if not _has_gemini_cli():
            raise LLMUnavailable("no `agy` CLI found on PATH or ~/.gemini/bin")
        try:
            return _generate_gemini_cli(prompt, system, timeout, json_schema=json_schema,
                                        model=resolved_model, step=step)
        except LLMUnavailable as exc:
            # Switch pools within agy on quota exhaustion (and never loop if alt matches primary).
            alt_model = _agy_claude_model(model)
            if gemini_3p_fallback_enabled() and _is_quota_error(exc) and alt_model != resolved_model:
                return _generate_gemini_cli(prompt, system, timeout, json_schema=json_schema,
                                            model=alt_model, step=step)
            raise
    if _has_api_key():
        # max_tokens applies here; the CLI paths have no equivalent knob.
        return _generate_api(prompt, system, max_tokens, resolved_model, step=step)
    if _has_cli():
        return _generate_cli(prompt, system, timeout, json_schema=json_schema,
                             model=resolved_model, step=step, slim=slim)
    raise LLMUnavailable("no ANTHROPIC_API_KEY and no `claude` CLI on PATH")


def generate(prompt: str, system: str | None = None, max_tokens: int = 1500,
             timeout: int = DEFAULT_TIMEOUT, json_schema: dict | None = None,
             model: str | None = None, step: str = "", slim: bool | None = None,
             provider_name: str | None = None) -> str:
    """`step` names the pipeline step for the usage log (select, judge, dedup, ...).
    `slim` overrides the global SLIM for this one call (Claude CLI only).
    `provider_name` forces 'claude' or 'gemini' for this call (no cross-provider fallback)."""
    chosen = (provider_name or active_provider()).lower()
    try:
        return _generate_for(chosen, prompt, system, max_tokens, timeout, json_schema, model, step, slim)
    except LLMUnavailable:
        if provider_name is not None or not auto_fallback_enabled():
            raise
        other = "gemini" if chosen == "claude" else "claude"
        if backend(other) == "none":
            raise
        return _generate_for(other, prompt, system, max_tokens, timeout, json_schema, model, step, slim)


def generate_json(prompt: str, system: str | None = None, json_schema: dict | None = None,
                  **kw) -> dict:
    """Generate and parse a JSON object. Pass json_schema to constrain CLI backends to
    valid, complete, schema-conformant output; without it, or on the API backend, this
    tolerates prose or code fences around a JSON object."""
    raw = generate(prompt, system=system, json_schema=json_schema, **kw)
    if json_schema:
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            pass   # e.g. the API backend doesn't enforce the schema -- fall through
    m = re.search(r"\{.*\}", raw, re.S)
    if not m:
        raise ValueError(f"no JSON object in LLM output: {raw[:200]}")
    return json.loads(m.group(0))
