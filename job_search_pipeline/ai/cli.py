"""The AI reviewer's command-line tools (agy, Claude Code, Codex): finding one, running it and reading its reply."""
import json
import logging
import os
import shutil
import subprocess
import tempfile

from job_search_pipeline.core.config import (
    CFG,
)

log = logging.getLogger("job_search_pipeline.ai.cli")

_LLM_CFG = CFG["llm_review"]

DEFAULT_AGY = "~/.local/bin/agy"
# Tried in this order when llm_review.provider is unset or "auto": agy first so existing review caches stay
# valid, then Claude Code, the most widely installed of the supported CLIs.
PROVIDERS = ("agy", "anthropic", "openai")
CLI_NAMES = {"agy": "agy", "anthropic": "claude", "openai": "codex"}
# Model used when llm_review.model is unset; "" lets Codex use the model from its own config
PROVIDER_MODELS = {"agy": "gemini-4-hydrogen-medium", "anthropic": "sonnet", "openai": ""}
TIMEOUT_SECONDS = int(_LLM_CFG["timeout_seconds"])

# agy has no flag that turns its tools off, and by default it reads any file and runs commands it judges safe without
# asking. A posting is a stranger's text, so agy runs as this agent, which has no file, command, web or subagent
# tools. agy exits with an error when it cannot load the agent, rather than falling back to its default one.
AGY_AGENT = "job-search-posting-reviewer"
AGY_AGENT_FILE = f"""---
name: {AGY_AGENT}
description: Answers from the text of the prompt alone, with no tools.
mainAgent: true
subagent: false
excludeDefaultComponents: true
inheritMcp: false
tools: []
---

# Role

Answer from the text of the prompt alone.
"""
# The second layer, should an agy update give the agent tools again. It is not enough alone: agy has no rule
# that blocks web search, which could carry the profile out in a query.
AGY_SETTINGS = json.dumps({
    "agentMode": "",  # "" is Default; unset is Auto, which approves tool calls by itself
    "allowNonWorkspaceAccess": False,
    "permissions": {"allow": [], "deny": ["command(*)", "read_file(*)", "write_file(*)", "read_url(*)",
                                          "execute_url(*)", "mcp(*)"]},
})


def cli_path(provider):
    """The provider's CLI executable, or None if absent. Raises ValueError for an unknown provider."""
    if provider == "agy":
        return _find_agy()
    if provider in ("anthropic", "openai"):
        name = CLI_NAMES[provider]
        return shutil.which(os.path.expanduser(_LLM_CFG.get(f"{name}_path") or name))
    raise ValueError(f"Unknown llm_review.provider {provider!r}; choose auto, agy, anthropic, or openai.")


def resolve_provider(llm_cfg):
    """The configured provider, or for an unset/"auto" one the first installed CLI (Claude Code when none is)."""
    provider = (llm_cfg.get("provider") or "auto").strip().lower()
    if provider != "auto":
        return provider
    return next((p for p in PROVIDERS if cli_path(p)), "anthropic")


def resolve_model(llm_cfg, provider):
    return (llm_cfg.get("model") or "").strip() or PROVIDER_MODELS.get(provider, "")


def _find_agy():
    """Path to the agy CLI (config, then PATH, then the default install location), or None if absent."""
    path = os.path.expanduser(_LLM_CFG.get("agy_path") or shutil.which("agy") or DEFAULT_AGY)
    return path if os.path.exists(path) else None


PROVIDER = resolve_provider(_LLM_CFG)
DEFAULT_MODEL = resolve_model(_LLM_CFG, PROVIDER)


def extract_json(text, prefer_key=None):
    """The JSON object in a model reply, tolerating code fences and stray prose; None when there isn't one."""
    if not isinstance(text, str):
        return None
    decoder = json.JSONDecoder()
    objs = []
    i = text.find("{")
    while i >= 0:
        try:
            obj, end = decoder.raw_decode(text, i)
        except ValueError:
            i = text.find("{", i + 1)
            continue
        if isinstance(obj, dict):
            objs.append(obj)
            i = text.find("{", end)
        else:
            i = text.find("{", i + 1)
    if not objs:
        return None
    if prefer_key:
        return next((o for o in reversed(objs) if prefer_key in o), objs[-1])
    return objs[-1]


def provider_config(provider):
    """Resolve the configured provider's CLI executable, printing a warning when it is missing."""
    executable = cli_path(provider)
    if not executable:
        log.warning(f"[AI review] {CLI_NAMES[provider]} CLI not found; skipping AI review.")
    return executable


def whole_number(v):
    try:
        return max(0, int(v))
    except (TypeError, ValueError):
        return 0


def _usage(provider, source):
    """Token counts (and the CLI's own cost, when it reports one) from a reply envelope or Codex event:
    {"input": uncached input, "cached": cached input, "output": output incl. thinking, "usd": float|None}."""
    u = source.get("usage") if isinstance(source, dict) else None
    if not isinstance(u, dict):
        return None
    if provider == "anthropic":
        uncached = whole_number(u.get("input_tokens")) + whole_number(u.get("cache_creation_input_tokens"))
        cached = whole_number(u.get("cache_read_input_tokens"))
        output = whole_number(u.get("output_tokens"))
        cost = source.get("total_cost_usd")
        usd = float(cost) if isinstance(cost, (int, float)) and not isinstance(cost, bool) else None
    else:  # agy and Codex count cached tokens inside input_tokens
        cached = whole_number(u.get("cache_read_tokens") if provider == "agy" else u.get("cached_input_tokens"))
        uncached = max(0, whole_number(u.get("input_tokens")) - cached)
        output = whole_number(u.get("output_tokens")) + whole_number(u.get("thinking_tokens") or u.get("reasoning_output_tokens"))
        usd = None
    return {"input": uncached, "cached": cached, "output": output, "usd": usd}


def _write_agy_agent(cwd):
    """Put the tool-free agent where agy looks for a workspace's own agents."""
    folder = os.path.join(cwd, ".agents", "agents", AGY_AGENT)
    os.makedirs(folder)
    with open(os.path.join(folder, "agent.md"), "w", encoding="utf-8") as f:
        f.write(AGY_AGENT_FILE)


def cli_response(executable, provider, model, prompt, timeout=None):
    """Run a CLI in a new temporary directory; returns (final response text, usage dict or None)."""
    if provider == "agy":
        command = [executable, "-p", prompt, "--model", model, "--output-format", "json",
                   "--agent", AGY_AGENT, "--sandbox", "--disable-slash-commands", "--settings", AGY_SETTINGS]
        stdin = None
    elif provider == "anthropic":
        command = [executable, "-p", "--model", model, "--output-format", "json",
                   "--tools", "", "--strict-mcp-config", "--disable-slash-commands",
                   "--no-session-persistence", "--settings", '{"disableAllHooks":true}']
        stdin = prompt
    elif provider == "openai":
        command = [executable, "exec", *(["--model", model] if model else []), "--json", "--ephemeral",
                   "--sandbox", "read-only", "--skip-git-repo-check", "-"]
        stdin = prompt
    else:
        raise ValueError("unsupported CLI provider")
    with tempfile.TemporaryDirectory() as cwd:
        if provider == "agy":
            _write_agy_agent(cwd)
        result = subprocess.run(command, input=stdin, capture_output=True, text=True,
                                timeout=timeout or TIMEOUT_SECONDS, cwd=cwd, check=False)
    if result.returncode != 0:
        raise RuntimeError(f"CLI exited with code {result.returncode}")
    if provider == "openai":
        events = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
        if not all(isinstance(event, dict) for event in events):
            raise ValueError("invalid Codex event")
        if any(event.get("type") in ("error", "turn.failed") for event in events):
            raise RuntimeError("Codex turn failed")
        if not events or events[-1].get("type") != "turn.completed":
            raise ValueError("Codex turn did not complete")
        messages = [event["item"].get("text") for event in events
                    if event.get("type") == "item.completed" and isinstance(event.get("item"), dict)
                    and event["item"].get("type") == "agent_message"]
        response = messages[-1] if messages else None
        usage = _usage(provider, events[-1])
    else:
        envelope = json.loads(result.stdout)
        if not isinstance(envelope, dict):
            raise ValueError("invalid CLI response")
        usage = _usage(provider, envelope)
        if provider == "agy":
            if envelope.get("status") != "SUCCESS":
                raise RuntimeError("agy reported failure")
            response = envelope.get("response")
        else:
            if envelope.get("type") != "result" or envelope.get("is_error") is not False:
                raise RuntimeError("Claude reported failure")
            response = envelope.get("result")
    if not isinstance(response, str):
        # ValueError, not TypeError: init_config and calibrate catch ValueError for a bad CLI reply
        raise ValueError("CLI returned no text")  # noqa: TRY004
    return response, usage
