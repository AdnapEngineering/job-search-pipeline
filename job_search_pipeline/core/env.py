"""Load secrets and machine-specific values from env files, for every way the pipeline is started.

The files are `$JOB_SEARCH_ENV_FILE` (optional, any path) and then `.env` in the repository root, so a value in
`.env` wins. Values in the files win over the process environment too, as when a shell `source`s them.
Kept free of pipeline imports: it runs before core/config.py reads JOB_PIPELINE_CONFIG.
"""
import os
import re
from collections.abc import Iterable, Mapping

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
# `job-search --lookback-days N` (and `first-run`) sets this for one run, before core/config.py reads the config, so
# every stage, each its own process, uses the same window
LOOKBACK_ENV = "JOB_PIPELINE_LOOKBACK_DAYS"

# Variables whose example values (from .env.example or the README) must never be used: a copied-but-unedited
# NOTIFY_URL would post matches to a public ntfy topic, and a dummy Notion id would turn the Notion sync on
PLACEHOLDER_CHECKED_KEYS = {"NOTION_TOKEN", "NOTION_API_KEY", "NOTION_DATABASE_ID", "NOTIFY_URL", "OBSIDIAN_VAULT",
                            "JOB_PIPELINE_CONFIG"}
_QUOTED_RE = re.compile(r"""(["'])(.*?)\1\s*(?:#.*)?$""")
_COMMENT_RE = re.compile(r"(?:^|\s+)#.*$")  # a "#" inside a word is part of the value
_PLACEHOLDER_RE = re.compile(r"your[-_ ]|^[0-]+$|/path/to/", re.IGNORECASE)


def is_placeholder(key: str, value: str) -> bool:
    """True when `value` is still an example value for `key` (e.g. `ntn_your_secret_token`, an all-zero id)."""
    return key in PLACEHOLDER_CHECKED_KEYS and bool(value) and bool(_PLACEHOLDER_RE.search(value))


def env_files(environ: Mapping[str, str] | None = None) -> list[str]:
    """The env files to read, in order (later ones win)."""
    extra = (os.environ if environ is None else environ).get("JOB_SEARCH_ENV_FILE")
    return ([os.path.expanduser(extra)] if extra else []) + [os.path.join(ROOT_DIR, ".env")]


def _env_value(text: str) -> str:
    """The value of a KEY=VALUE line as a shell reads it: quotes taken off, and a comment after it left out."""
    text = text.strip()
    if quoted := _QUOTED_RE.match(text):
        return quoted.group(2)
    return _COMMENT_RE.sub("", text)


def read_env_file(path: str) -> dict[str, str]:
    """KEY=VALUE pairs from a shell-style env file (comments, `export` and quotes allowed)."""
    values = {}
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, value = line.removeprefix("export ").partition("=")
                values[key.strip()] = _env_value(value)
    except OSError:
        pass
    return values


def placeholder_entries(environ: Mapping[str, str] | None = None,
                        files: Iterable[str] | None = None) -> list[tuple[str, str]]:
    """(path, key) for every env-file line still holding an example value; those lines are ignored."""
    env = os.environ if environ is None else environ
    return [(path, key) for path in (env_files(env) if files is None else files)
            for key, value in read_env_file(path).items() if is_placeholder(key, value)]


def effective_env(environ: Mapping[str, str] | None = None, files: Iterable[str] | None = None) -> dict[str, str]:
    """The process environment with the env files laid over it; example values in the files are skipped."""
    env = dict(os.environ if environ is None else environ)
    for path in env_files(env) if files is None else files:
        env.update({k: v for k, v in read_env_file(path).items() if not is_placeholder(k, v)})
    return env


def load_env_files() -> None:
    """Apply the env files to os.environ."""
    os.environ.update(effective_env())
