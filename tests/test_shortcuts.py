"""The `job-search` entry point: where each command goes, and the short names for the documented flag combinations."""
import builtins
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


class RoutingTests(unittest.TestCase):
    def route(self, *argv, target):
        """Run `job-search ARGV` with the command's function replaced: (what it was called with, exit code, whether
        the env files were read)."""
        with patch.object(entry.sys, "argv", ["job-search", *argv]), patch.object(entry, "load_env_files") as env, \
                patch(f"job_search_pipeline.commands.{target}", return_value=3) as command, \
                patch("job_search_pipeline.pipeline.main", side_effect=AssertionError("ran the pipeline")), \
                self.assertRaises(SystemExit) as stop:
            entry.main()
        command.assert_called_once()
        return command.call_args.args, stop.exception.code, env.called

    def test_each_command_gets_its_arguments_and_its_exit_code_is_passed_on(self):
        url = "https://example.com/jobs/1"
        for argv, target, want in (
            (["dismiss", url], "marks.main", (["dismiss", url],)),
            (["applied", "--undo", url], "marks.main", (["applied", "--undo", url],)),
            (["watch", "--remove", "acme"], "watch.main", (["--remove", "acme"],)),
            (["sources", "--runs", "3"], "sources.main", (["sources", "--runs", "3"],)),
            (["notion-setup", "--check"], "notion_setup.main", (["--check"],)),  # not `job-search --check`
            (["--check"], "check.run_checks", ()),
            (["--no-notify", "--check"], "check.run_checks", ()),
        ):
            with self.subTest(argv=argv):
                self.assertEqual(self.route(*argv, target=target), (want, 3, True))

    def test_setup_runs_before_the_env_files_are_read(self):
        self.assertEqual(self.route("setup", "--dry-run", target="setup.main"), ((["--dry-run"],), 3, False))

    def test_a_missing_package_ends_with_the_fix_but_our_own_import_errors_are_raised(self):
        real_import = builtins.__import__

        def importing(missing):
            def fake(name, *args, **kwargs):
                if name == "job_search_pipeline.pipeline":
                    raise ModuleNotFoundError(f"No module named {missing!r}", name=missing)
                return real_import(name, *args, **kwargs)
            return patch.object(builtins, "__import__", fake)

        with patch.object(entry.sys, "argv", ["job-search"]), patch.object(entry, "load_env_files"):
            with importing("pandas"), self.assertRaises(SystemExit) as stop:
                entry.main()
            self.assertIn("uv sync", stop.exception.code)
            with importing("job_search_pipeline.typo"), self.assertRaises(ModuleNotFoundError):
                entry.main()


if __name__ == "__main__":
    unittest.main()
