"""Central configuration loader and shared file helpers for the job search pipeline.

All career-specific settings (titles, skills, scoring weights, compensation,
locations, company filters, search queries, and LLM rubric text) are loaded
from `config.json` so the pipeline can be adapted to any career without
editing Python source files.

`config.json` is your own, untracked file (draft it with `--init-config`, or copy `config.example.json`).
It is laid over the built-in defaults in `core/defaults.py`, so it only needs the settings you change.
"""
import contextlib
import copy
import json
import logging
import os
import re
import sys
import tempfile
from datetime import datetime
from typing import Any

from job_search_pipeline.core.defaults import DEFAULTS
from job_search_pipeline.core.env import LOOKBACK_ENV, ROOT_DIR
from job_search_pipeline.core.errors import DamagedStateFile

log = logging.getLogger("job_search_pipeline.core.config")

DEFAULT_CONFIG_PATH = os.path.join(ROOT_DIR, "config.json")
EXAMPLE_CONFIG_PATH = os.path.join(ROOT_DIR, "config.example.json")
CONFIG_PATH = os.environ.get("JOB_PIPELINE_CONFIG") or DEFAULT_CONFIG_PATH


def load_json(path: str, default: Any = None) -> Any:
    """Parsed JSON from `path`, or `default` when the file is missing or unreadable."""
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default
    except (OSError, ValueError) as e:
        log.warning(f"Could not read {path}: {e}")
        return default


def load_state(path: str, default: Any) -> Any:
    """Like load_json, for files that are read, added to and written back: one that exists but can't be read raises
    DamagedStateFile instead of passing for empty, since the next write would then replace it with only the new entries."""
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default
    except (OSError, ValueError) as e:
        raise DamagedStateFile(f"Could not read {path} ({e}). It was left as it is: restore it from a backup or fix "
                               "the JSON, or delete it to start that list over, then run again.") from e


def atomic_write_text(path: str, content: str) -> None:
    """Write text via a temp file in the same directory, then rename, so readers never see a partial file."""
    dir_name = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(dir_name, exist_ok=True)
    fd, tmp_path = tempfile.mkstemp(dir=dir_name, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
        os.replace(tmp_path, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_path)
        raise


def atomic_write_json(path: str, data: Any, indent: int = 2) -> None:
    """Write JSON via a temp file in the same directory, then rename, so readers never see a partial file."""
    atomic_write_text(path, json.dumps(data, indent=indent))


def merge_defaults(cfg: dict[str, Any]) -> dict[str, Any]:
    """`cfg` laid over DEFAULTS: a section's keys override the default ones; anything else replaces whole.

    Except llm_review.budget, which is merged cap by cap: setting one cap must not turn another one off."""
    merged: dict[str, Any] = copy.deepcopy(DEFAULTS)
    for key, value in cfg.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key].update(copy.deepcopy(value))
        else:
            merged[key] = copy.deepcopy(value)
    budget = merged["llm_review"].get("budget") if isinstance(merged["llm_review"], dict) else None
    if isinstance(budget, dict):
        merged["llm_review"]["budget"] = {**DEFAULTS["llm_review"]["budget"], **budget}
    return merged


def load_config(path: str = CONFIG_PATH) -> dict[str, Any]:
    """The pipeline config laid over DEFAULTS; just the defaults when the file is missing.

    A file that exists but cannot be read or parsed stops the run (SystemExit) instead of silently
    running the built-in defaults in place of the user's search."""
    try:
        with open(path, encoding="utf-8") as f:
            cfg = json.load(f)
    except FileNotFoundError:
        return merge_defaults({})
    except json.JSONDecodeError as e:
        sys.exit(f"Invalid JSON in {path} at line {e.lineno}, column {e.colno}: {e.msg}. "
                 f"Fix the file and run again.")
    except (OSError, UnicodeDecodeError) as e:
        sys.exit(f"Could not read {path}: {e}")
    if not isinstance(cfg, dict):
        sys.exit(f"{path} must contain a JSON object ({{...}}), not {type(cfg).__name__}.")
    for section, value in cfg.items():
        if isinstance(DEFAULTS.get(section), dict) and not isinstance(value, dict):
            sys.exit(f"{path}: \"{section}\" must be a JSON object ({{...}}), not {type(value).__name__}.")
    return merge_defaults(cfg)


# The key a saved posting records the window it was fetched with under (sources/filter.is_current)
WINDOW_KEY = "lookback_days"


def apply_lookback_override(cfg: dict[str, Any]) -> dict[str, Any]:
    """`cfg` with sources.lookback_days taken from $JOB_PIPELINE_LOOKBACK_DAYS when that is a whole number above 0."""
    value = os.environ.get(LOOKBACK_ENV, "").strip()
    if value.isascii() and value.isdigit() and int(value) > 0:
        cfg["sources"]["lookback_days"] = int(value)
    return cfg


CFG = apply_lookback_override(load_config())


def get_path(key: str) -> str:
    """Absolute path for `paths.<key>`; relative paths resolve from the repository root."""
    return os.path.join(ROOT_DIR, os.path.expanduser(CFG["paths"][key] or DEFAULTS["paths"][key]))


def display_path(path: str) -> str:
    """`path` relative to the repository root for terminal output, or unchanged when it is outside the repo."""
    absolute = os.path.abspath(path)
    try:
        relative = os.path.relpath(absolute, ROOT_DIR)
    except ValueError:  # another drive on Windows
        return path
    return absolute if relative == ".." or relative.startswith(".." + os.sep) else relative


def short_local_time(moment: datetime) -> str:
    """'Nov 24 19:12' in local time, the one format the terminal uses for cooldowns and pauses."""
    return moment.astimezone().strftime("%b %d %H:%M")


_TERM_WORD_GAP_RE = re.compile(r'[\s-]+')


def term_regex(term: str, allow_suffix: bool = False) -> re.Pattern:
    """Whole-term match that also works for terms with symbols (c++, c#, .net, next.js), so 'java'
    does not match inside 'javascript'. With allow_suffix the term may continue (design system -> systems).

    A term of several words matches however postings join them ("root cause analysis" = "root-cause analysis",
    "stage-gate" = "stage gate" = "stagegate") and in the plural ("medical device" -> "medical devices"). A single word
    gets no plural: "react" must not match "reacts", nor "go" "goes"."""
    words = _TERM_WORD_GAP_RE.split(term.strip())
    if len(words) > 1 and all(words):
        body = r'[\s-]*'.join(map(re.escape, words)) + ('' if allow_suffix else '(?:e?s)?')
    else:
        body = re.escape(term)
    tail = '' if allow_suffix else r'(?![\w+#])'
    return re.compile(r'(?<![\w.+#])' + body + tail)


def compile_regex_list(patterns: list[str] | None) -> list[re.Pattern]:
    return [re.compile(p) for p in (patterns or []) if p]


def compile_alternation(patterns: list[str] | None) -> re.Pattern | None:
    """One word-bounded regex matching any of `patterns`, or None when empty."""
    cleaned = [p for p in (patterns or []) if p]
    if not cleaned:
        return None
    return re.compile(rf"\b({'|'.join(cleaned)})\b")
