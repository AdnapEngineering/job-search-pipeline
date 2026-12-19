"""Damaged state files: a list that can't be read must stop the run, never be replaced by a near-empty one."""
import contextlib
import io
import unittest
from unittest.mock import patch

import _fixture_config  # noqa: F401  (must come before any pipeline import)

from job_search_pipeline import __main__ as cli
from job_search_pipeline import pipeline
from job_search_pipeline.ai import budget as ai_budget
from job_search_pipeline.core import blocklist, locks
from job_search_pipeline.core.config import atomic_write_json
from job_search_pipeline.core.errors import DamagedStateFile
from job_search_pipeline.outputs import html_digest, notion
from job_search_pipeline.sources import watchlist

DAMAGED = '["https://example.com/jobs/1", "https://exa'


class DamagedStateTests(unittest.TestCase):
    def damage(self, path, clean):
        with open(path, "w", encoding="utf-8") as f:
            f.write(DAMAGED)
        self.addCleanup(atomic_write_json, path, clean)

    def assert_untouched(self, path):
        with open(path, encoding="utf-8") as f:
            self.assertEqual(f.read(), DAMAGED)

    def test_adding_to_a_damaged_list_raises_and_leaves_it(self):
        for path, clean, write in (
            (blocklist.BLOCKLIST_PATH, [], lambda: blocklist.append_to_blocklist(["https://example.com/jobs/2"])),
            (blocklist.ROLE_BLOCKLIST_PATH, [], lambda: blocklist.append_to_role_blocklist({"acme|engineer"})),
            (blocklist.APPLIED_COMPANIES_PATH, {}, lambda: blocklist.record_applied_companies(["Acme"])),
            (blocklist.DELIVERED_PATH, {}, lambda: blocklist.record_delivered([{"url": "https://example.com/2"}], "txt")),
            (watchlist.WATCHLIST_PATH, [], watchlist.load_watchlist),
            (ai_budget.SPEND_PATH, [], ai_budget.load_spend),
        ):
            with self.subTest(path=path):
                self.damage(path, clean)
                with self.assertRaises(DamagedStateFile):
                    write()
                self.assert_untouched(path)

    def test_a_run_stops_before_fetching(self):
        self.damage(blocklist.BLOCKLIST_PATH, [])
        with patch.object(pipeline, "run_stage_script") as stage, self.assertRaises(DamagedStateFile):
            pipeline.run(pipeline.parse_args(["--no-notify", "--no-notion"]))
        stage.assert_not_called()

    def test_a_damaged_watchlist_or_pending_list_also_stops_the_run_first(self):
        for path, clean, argv in ((watchlist.WATCHLIST_PATH, [], ["--no-notify", "--no-notion"]),
                                  (notion.PENDING_PATH, {}, ["--no-notify"]),
                                  (ai_budget.SPEND_PATH, [], ["--no-notify", "--no-notion"])):
            with self.subTest(path=path):
                self.damage(path, clean)
                with patch.object(pipeline, "run_stage_script") as stage, patch.object(pipeline, "DEFAULT_DB_ID", "db"), \
                        self.assertRaises(DamagedStateFile):
                    pipeline.run(pipeline.parse_args(argv))
                stage.assert_not_called()
                atomic_write_json(path, clean)

    def test_lists_a_run_does_not_use_are_not_checked(self):
        self.damage(watchlist.WATCHLIST_PATH, [])
        self.damage(notion.PENDING_PATH, {})
        self.damage(ai_budget.SPEND_PATH, [])
        with patch.object(pipeline, "run_stage_script", side_effect=InterruptedError), self.assertRaises(InterruptedError):
            pipeline.run(pipeline.parse_args(["--no-notify", "--no-notion", "--skip-fetch", "--no-llm-review"]))

    def test_a_command_ends_with_the_message_not_a_traceback(self):
        self.damage(blocklist.BLOCKLIST_PATH, [])
        with patch.object(cli.sys, "argv", ["job-search", "dismiss", "https://example.com/jobs/2"]), \
                patch.object(cli, "load_env_files"), contextlib.redirect_stdout(io.StringIO()), \
                self.assertRaises(SystemExit) as stop:
            cli.main()
        self.assertIn("It was left as it is", str(stop.exception.code))

    def test_the_match_store_is_updated_under_the_state_lock(self):
        held = []
        with patch.object(html_digest, "load_applied_companies",
                          side_effect=lambda: held.append(getattr(locks._held, "state", False)) or {}):
            html_digest.update_store({"top_matches": []})
        self.assertEqual(held, [True])


if __name__ == "__main__":
    unittest.main()
