"""`job-search sources [--runs N]`: what each source brought over the last runs, from data/source_history.json."""
import argparse

from job_search_pipeline.core import source_history


def main(argv):
    parser = argparse.ArgumentParser(prog="job-search sources",
                                     description="Rows, matches and blocks per source over the last runs.")
    parser.add_argument("--runs", type=int, default=14, help="How many recent runs to add up (default 14)")
    try:
        args = parser.parse_args(argv[1:])
    except SystemExit as e:
        return 2 if e.code else 0
    print(source_history.report(source_history.load(), max(1, args.runs)))
    return 0
