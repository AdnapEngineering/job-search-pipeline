"""`job-search` (or `python3 -m job_search_pipeline`) runs the whole pipeline; see pipeline.py for the flags.

`job-search setup` creates a starter config.json, `job-search --check` checks the setup, and `job-search dismiss` /
`job-search applied` blocklist roles (commands/marks.py). Both run before the
pipeline modules are imported: those compile the config's regexes and import every dependency at import time, so a
typo in a pattern or a missing package would otherwise stop the very commands meant to diagnose it.
"""
import re
import sys

from job_search_pipeline.core.env import load_env_files


def main():
    argv = sys.argv[1:]
    if argv[:1] == ["setup"]:
        from job_search_pipeline.commands.setup import main as setup
        sys.exit(setup(argv[1:]))
    # Before any pipeline import: modules read the environment (and core/config.py JOB_PIPELINE_CONFIG) at import
    load_env_files()
    if argv[:1] in (["dismiss"], ["applied"]):
        from job_search_pipeline.commands.marks import main as mark
        sys.exit(mark(argv))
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
    run()


if __name__ == "__main__":
    main()
