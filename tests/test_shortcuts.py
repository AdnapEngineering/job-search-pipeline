"""`job-search rescore` and `job-search first-run`: short names for the documented flag combinations."""
import unittest
from unittest.mock import patch

import _fixture_config  # noqa: F401  (must come before any pipeline import)

from job_search_pipeline import __main__ as entry
from job_search_pipeline.commands import check, setup


class ShortcutTests(unittest.TestCase):
    def run_entry(self, *argv):
        with patch.object(entry.sys, "argv", ["job-search", *argv]), \
                patch("job_search_pipeline.pipeline.main") as run:
            entry.main()
        return run.call_args.args[0]

    def test_rescore_reuses_fetched_postings_with_every_side_effect_off(self):
        self.assertEqual(self.run_entry("rescore"), ["--skip-fetch", "--skip-scrape", "--no-notion",
                                                     "--no-llm-review", "--no-notify"])

    def test_first_run_turns_off_notion_ai_and_alerts(self):
        self.assertEqual(self.run_entry("first-run"), ["--no-notion", "--no-llm-review", "--no-notify"])

    def test_extra_flags_are_passed_through(self):
        self.assertEqual(self.run_entry("rescore", "--min-score", "70")[-2:], ["--min-score", "70"])

    def test_plain_run_passes_its_own_flags(self):
        self.assertEqual(self.run_entry("--no-notify"), ["--no-notify"])

    def test_setup_and_check_suggest_the_short_command(self):
        self.assertEqual((check.FIRST_SEARCH, setup.FIRST_SEARCH), ("uv run job-search first-run",) * 2)

    def test_help_lists_the_commands(self):
        from job_search_pipeline import pipeline
        text = pipeline.build_parser().format_help()
        for name in ("setup", "first-run", "rescore", "dismiss", "applied", "sources", "notion-setup"):
            self.assertIn(name, text)


if __name__ == "__main__":
    unittest.main()
