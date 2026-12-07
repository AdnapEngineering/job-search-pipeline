"""Per-run source history and the `job-search sources` report."""
import contextlib
import io
import unittest
from unittest.mock import patch

import _fixture_config  # noqa: F401  (must come before any pipeline import)

import job_search_pipeline.pipeline as run_pipeline
from job_search_pipeline.commands import sources as sources_cmd
from job_search_pipeline.core import source_history as sh
from job_search_pipeline.core.config import atomic_write_json, load_json

STATS = {
    "github_feed": {"fetched": 1_000_000, "kept": 200},
    "indeed": {"raw": 270, "kept": 120},
    "linkedin": {"raw": 0, "kept": 0, "rate_limited": 1},
    "zip_recruiter": {"raw": 0, "kept": 0, "cooldown_queries": 7},
    "jobicy": {"kept": 20},
}
ENRICHED = [
    {"url": "https://www.indeed.com/viewjob?jk=1", "ats": "Indeed"},
    {"url": "https://boards.greenhouse.io/acme/jobs/2", "ats": "Greenhouse"},
    {"url": "https://jobicy.com/jobs/3", "ats": "Jobicy"},
]
MATCHES = [
    {"url": "https://www.indeed.com/viewjob?jk=1", "score": 85, "verdict": "apply"},
    {"url": "https://boards.greenhouse.io/acme/jobs/2", "score": 70, "verdict": "stretch"},
    {"url": "https://boards.greenhouse.io/acme/jobs/2b", "score": 90, "review_failed": True},
]


def entry(time, **sources):
    return {"time": time, "min_score": 80, "sources": sources}


class HistoryTests(unittest.TestCase):
    def setUp(self):
        atomic_write_json(sh.HISTORY_PATH, [])

    def test_entry_counts_rows_and_attributes_matches_to_their_source(self):
        e = sh.run_entry(STATS, MATCHES, [{"url": "https://jobicy.com/jobs/3"}], ENRICHED, 80, "2026-12-07T13:00")
        s = e["sources"]
        self.assertEqual(s["indeed"], {"rows": 270, "kept": 120, "matches": 1, "at_bar": 1, "apply": 1})
        # Rows the feed kept, not its whole archive; the unknown URL counts as the feed's (an ATS posting)
        self.assertEqual(s["github_feed"], {"rows": 200, "kept": 200, "matches": 2, "at_bar": 0, "apply": 0})
        self.assertEqual(s["linkedin"]["blocked"], True)
        self.assertEqual(s["zip_recruiter"]["cooling"], True)
        self.assertEqual(s["jobicy"]["ai_skipped"], 1)

    def test_history_keeps_the_latest_runs(self):
        with patch.object(sh, "KEEP_RUNS", 3):
            for i in range(5):
                sh.record(entry(f"t{i}"))
        self.assertEqual([e["time"] for e in load_json(sh.HISTORY_PATH)], ["t2", "t3", "t4"])

    def test_report_totals_and_hints(self):
        runs = [entry(f"2026-12-0{i}T13:00",
                      indeed={"rows": 100, "kept": 50, "matches": 3, "at_bar": 1, "apply": 1},
                      zip_recruiter={"rows": 0, "kept": 0, "blocked": True},
                      linkedin={"rows": 0, "kept": 0, "cooling": True},
                      jobicy={"rows": 10, "kept": 10}) for i in range(1, 6)]
        text = sh.report(runs, 14)
        self.assertIn("last 5 runs", text)
        self.assertRegex(text, r"Indeed\s+5\s+500\s+250\s+15\s+5\s+5")
        self.assertIn("ZipRecruiter returned no rows in all 5 runs it ran (blocked in 5)", text)
        self.assertIn("LinkedIn was cooling down after a block in 5 of 5 runs", text)
        self.assertIn("Jobicy brought 50 rows in 5 runs but no matches", text)
        self.assertNotIn("Indeed returned", text)

    def test_report_without_history_says_how_to_get_one(self):
        self.assertIn("No source history yet", sh.report([], 14))


class PipelineRecordTests(unittest.TestCase):
    def test_a_fetching_run_appends_one_entry(self):
        atomic_write_json(sh.HISTORY_PATH, [])
        atomic_write_json(run_pipeline.SOURCE_STATS_PATH, STATS)
        atomic_write_json(run_pipeline.ENRICHED_JOBS, ENRICHED)
        run_pipeline.record_source_history({"top_matches": MATCHES, "ai_skipped": []}, 80)
        saved = load_json(sh.HISTORY_PATH)
        self.assertEqual(len(saved), 1)
        self.assertEqual(saved[0]["sources"]["indeed"]["apply"], 1)


class CommandTests(unittest.TestCase):
    def test_sources_command_prints_the_report(self):
        atomic_write_json(sh.HISTORY_PATH, [entry("2026-12-07T13:00", indeed={"rows": 1, "kept": 1})])
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = sources_cmd.main(["sources", "--runs", "3"])
        self.assertEqual(code, 0)
        self.assertIn("Indeed", out.getvalue())

    def test_job_search_sources_reaches_the_command(self):
        from job_search_pipeline import __main__ as entry_point
        with patch.object(entry_point.sys, "argv", ["job-search", "sources"]), \
                patch("job_search_pipeline.commands.sources.main", return_value=0) as cmd, \
                self.assertRaises(SystemExit):
            entry_point.main()
        cmd.assert_called_once_with(["sources"])


if __name__ == "__main__":
    unittest.main()
