"""`job-search` (or `python3 -m job_search_pipeline`) runs the whole pipeline; see pipeline.py for the flags.

`job-search setup` creates a starter config.json, `job-search --check` checks the setup, and `job-search dismiss` /
`job-search applied` blocklist roles (commands/marks.py), `job-search watch` follows companies' own job boards, `job-search sources` reports on sources,
`job-search outcomes` shows which applications led to interviews, and
`job-search notion-setup` creates the Notion database. `job-search first-run` and `job-search rescore` are short
names for the flag sets in SHORTCUTS. `setup` and `--check` run before the
pipeline modules are imported: those compile the config's regexes and import every dependency at import time, so a
typo in a pattern or a missing package would otherwise stop the very commands meant to diagnose it.
"""
import re
import sys

from job_search_pipeline.core.env import load_env_files
from job_search_pipeline.core.errors import DamagedStateFile
from job_search_pipeline.core.log import setup_logging

# Short names for the flag combinations the docs suggest; flags after the name are passed through
SHORTCUTS = {
    "first-run": ["--no-notion", "--no-llm-review", "--no-notify"],
    "rescore": ["--skip-fetch", "--skip-scrape", "--no-notion", "--no-llm-review", "--no-notify"],
}


def main():
    setup_logging()
    try:
        _dispatch()
    except DamagedStateFile as e:
        sys.exit(str(e))


def _dispatch():
    argv = sys.argv[1:]
    if argv[:1] and argv[0] in SHORTCUTS:
        argv = SHORTCUTS[argv[0]] + argv[1:]
    if argv[:1] == ["setup"]:
        from job_search_pipeline.commands.setup import main as setup
        sys.exit(setup(argv[1:]))
    # Before any pipeline import: modules read the environment (and core/config.py JOB_PIPELINE_CONFIG) at import
    load_env_files()
    if argv[:1] in (["dismiss"], ["applied"]):
        from job_search_pipeline.commands.marks import main as mark
        sys.exit(mark(argv))
    if argv[:1] == ["watch"]:
        from job_search_pipeline.commands.watch import main as watch
        sys.exit(watch(argv[1:]))
    if argv[:1] == ["sources"]:
        from job_search_pipeline.commands.sources import main as sources
        sys.exit(sources(argv))
    if argv[:1] == ["outcomes"]:
        from job_search_pipeline.commands.outcomes import main as outcomes
        sys.exit(outcomes(argv[1:]))
    if argv[:1] == ["notion-setup"]:  # before --check, which is also one of its flags
        from job_search_pipeline.commands.notion_setup import main as notion_setup
        sys.exit(notion_setup(argv[1:]))
    if "--check" in argv:
        from job_search_pipeline.commands.check import run_checks
        sys.exit(run_checks())
    try:
        from job_search_pipeline.pipeline import main as run
    except re.error as e:
        sys.exit(f"A pattern in config.json is not a valid regular expression ({e}).\n"
                 "Run `uv run job-search --check` to see which setting.")
    except ModuleNotFoundError as e:
        if (e.name or "").startswith("job_search_pipeline"):
            raise
        sys.exit(f"Missing dependency {e.name!r}. Run `uv sync` (or `pip install -e .` inside a virtualenv).")
    run(argv)


if __name__ == "__main__":
    main()
