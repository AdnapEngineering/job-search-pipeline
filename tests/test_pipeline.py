"""pipeline.py: the steps and what they print, the source warnings, the ntfy alerts, and what a failed run does."""
import contextlib
import io
import os
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch

import _fixture_config  # noqa: F401  (must come before any pipeline import)
import requests

import job_search_pipeline.evaluate as ev
import job_search_pipeline.pipeline as run_pipeline
from job_search_pipeline.ai import budget as ai_budget
from job_search_pipeline.core import blocklist
from job_search_pipeline.core.config import ROOT_DIR, display_path
from job_search_pipeline.outputs.html_digest import page_data


class PipelineStepTests(unittest.TestCase):
    def test_step_reports_skipped_only_when_disabled(self):
        cases = [
            ("Fetch & Filter", True, "", False, True, ""),
            ("Fetch & Filter", False, "", False, False, "  Fetch & Filter: skipped.\n"),
            ("Fetch & Filter", True, "", True, True, "\n=== Fetch & Filter ===\n"),
            ("AI Review", False, " (--no-llm-review flag passed)", False, False,
             "  AI Review: skipped (--no-llm-review flag passed).\n"),
        ]
        for name, enabled, skip_note, banner, expected_result, expected_output in cases:
            with self.subTest(name=name, enabled=enabled, banner=banner):
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    result = run_pipeline.step(name, enabled, skip_note, banner=banner)
                self.assertEqual(result, expected_result)
                self.assertEqual(output.getvalue(), expected_output)

    def test_subprocess_banner_precedes_execution_and_reports_duration(self):
        output = io.StringIO()
        command = ["python", "-m", "example"]

        def fake_run(*args, **kwargs):
            self.assertEqual(output.getvalue(), "\n=== Fetch & Filter ===\n")  # no command line with local paths
            return SimpleNamespace(returncode=0)

        with contextlib.redirect_stdout(output), patch.object(run_pipeline.subprocess, "run", side_effect=fake_run), \
                patch.object(run_pipeline.time, "monotonic", side_effect=[10, 12]):
            self.assertTrue(run_pipeline.run_step("Fetch & Filter", command))
        self.assertIn("  Fetch & Filter: completed in 2s\n", output.getvalue())

    def test_failed_subprocess_is_not_reported_as_completed(self):
        output, errors = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors), \
                patch.object(run_pipeline.subprocess, "run", return_value=SimpleNamespace(returncode=1)), \
                patch.object(run_pipeline.time, "monotonic", side_effect=[10, 12]):
            self.assertFalse(run_pipeline.run_step("Fetch & Filter", ["python"]))
        self.assertIn("Fetch & Filter: failed in 2s", output.getvalue())
        self.assertIn("exit code 1", errors.getvalue())


class SourceHealthTests(unittest.TestCase):
    def health(self, stats):
        with patch.object(run_pipeline, "load_json", return_value=stats):
            return run_pipeline.source_health()

    def test_source_summary_identifies_counts_before_deduplication(self):
        with patch.object(run_pipeline, "load_json", return_value={"indeed": {"kept": 3, "raw": 3}}):
            health = run_pipeline.source_health()
        self.assertEqual(health["line"], "Sources (rows passed filters, before deduplication): Indeed 3")

    def test_a_stale_or_partly_downloaded_feed_is_warned_about(self):
        def updated(hours_ago):
            return (datetime.now(UTC) - timedelta(hours=hours_ago)).isoformat()
        stale = self.health({"github_feed": {"kept": 5, "last_updated": updated(run_pipeline.FEED_STALE_HOURS + 2)}})
        self.assertEqual(len(stale["warnings"]), 1)
        self.assertIn(f"last updated {run_pipeline.FEED_STALE_HOURS + 2}h ago", stale["warnings"][0])
        partial = self.health({"github_feed": {"kept": 5, "failed_chunks": 2, "chunks": 9, "last_updated": updated(1)}})
        self.assertEqual(partial["warnings"], ["GitHub feed: 2 of 9 chunks failed to download"])
        for unknown in (None, "soon"):
            self.assertEqual(self.health({"github_feed": {"kept": 5, "last_updated": unknown}})["warnings"], [])

    def test_an_ats_that_stopped_updating_in_a_live_feed_is_warned_about(self):
        def warnings(days_behind, rows=5000, newest=None, limit=run_pipeline.FEED_ATS_STALE_DAYS):
            updated = datetime.now(UTC)
            seen = {"iCIMS": {"rows": rows, "newest": newest or (updated - timedelta(days=days_behind)).isoformat()},
                    "Lever": {"rows": 5000, "newest": updated.isoformat()}}
            with patch.object(run_pipeline, "FEED_ATS_STALE_DAYS", limit):
                return self.health({"github_feed": {"kept": 5, "last_updated": updated.isoformat(), "ats": seen}})["warnings"]
        late = run_pipeline.FEED_ATS_STALE_DAYS + 1
        found = warnings(late)
        self.assertEqual(len(found), 1)
        self.assertIn("no new iCIMS postings since", found[0])
        self.assertEqual(warnings(1), [])
        self.assertEqual(warnings(late, rows=20), [])  # too few postings to expect one every day
        self.assertEqual(warnings(late, limit=0), [])  # turned off
        self.assertEqual(warnings(late, newest="soon"), [])

    def test_a_searched_site_with_no_rows_is_warned_about_and_a_quiet_board_is_not(self):
        health = self.health({"indeed": {"raw": 0, "kept": 0}, "jobicy": {"kept": 0}})
        self.assertEqual(len(health["warnings"]), 1)
        self.assertTrue(health["warnings"][0].startswith("Indeed returned no rows at all"))

    def test_an_error_says_whether_anything_was_kept(self):
        self.assertEqual(self.health({"wwr": {"kept": 4, "error": "feed-b"}, "jobicy": {"kept": 0, "error": "503"}})
                         ["warnings"], ["Jobicy fetch failed: 503", "WWR fetch partly failed: feed-b"])


class SummaryOutputTests(unittest.TestCase):
    def test_paths_in_the_repo_print_relative_and_others_unchanged(self):
        self.assertEqual(display_path(f"{ROOT_DIR}/data/demo/digest.html"), "data/demo/digest.html")
        self.assertEqual(display_path("/elsewhere/digest.html"), "/elsewhere/digest.html")

    def test_evaluation_counts_add_up_to_the_total(self):
        drops = {"title": {"count": 170}, "jd_logistics": {"count": 10}}
        lines = ev.evaluation_summary(206, 22, 2, drops)
        self.assertEqual(lines, ["Evaluated: 206 jobs",
                                 "  Top matches: 22; manual reviews: 2; 2 duplicate copies of these merged",
                                 ("  Dropped by deterministic rules: 180 "
                                  "(10 for onsite, hybrid or ineligible location wording)")])
        self.assertEqual(ev.evaluation_summary(5, 3, 0, {"title": {"count": 2}})[1:],
                         ["  Top matches: 3; manual reviews: 0", "  Dropped by deterministic rules: 2"])

    def test_match_summary_leaves_out_zero_counts(self):
        output = io.StringIO()
        with contextlib.redirect_stdout(output), patch.object(run_pipeline, "FEW_MATCHES", 0):
            run_pipeline.print_match_summary({"top_matches": [{"score": 90}, {"score": 60}]}, 80)
        self.assertEqual(output.getvalue(), "\nOpen matches: 2\n  1 at 80%+\nManual reviews needed: 0\n")


class NotificationTests(unittest.TestCase):
    def send(self, *args, env="https://ntfy.sh/from-env", config="", reply=None, **kwargs):
        with patch.dict(os.environ, {"NOTIFY_URL": env}), patch.dict(run_pipeline._NOTIF_CFG, {"notify_url": config}), \
                patch.object(run_pipeline.requests, "post", side_effect=[reply or SimpleNamespace(status_code=200)]) as post, \
                contextlib.redirect_stdout(io.StringIO()) as out:
            run_pipeline.send_notification(*args, **kwargs)
        return post, out.getvalue()

    def test_it_posts_to_the_env_url_before_the_config_one(self):
        post, _ = self.send("Title", "2 matches · São Paulo", config="https://ntfy.sh/from-config", priority=4,
                            click="https://digest.test")
        self.assertEqual(post.call_args.args, ("https://ntfy.sh/from-env",))
        self.assertEqual(post.call_args.kwargs["headers"],
                         {"Title": "Title", "Priority": "4", "Click": "https://digest.test"})
        self.assertEqual(post.call_args.kwargs["data"], "2 matches · São Paulo".encode())
        post, _ = self.send("Title", "body", env="", config="https://ntfy.sh/from-config")
        self.assertEqual(post.call_args.args, ("https://ntfy.sh/from-config",))
        self.assertNotIn("Click", post.call_args.kwargs["headers"])

    def test_nothing_is_sent_without_a_url(self):
        self.send("Title", "body", env="")[0].assert_not_called()

    def test_a_failed_alert_is_reported_and_never_raises(self):
        _, refused = self.send("Title", "body", reply=SimpleNamespace(status_code=429))
        self.assertIn("HTTP 429", refused)
        with self.assertLogs(run_pipeline.log, "WARNING") as logged:
            _, printed = self.send("Title", "body", reply=requests.ConnectionError("Max retries: /from-env"))
        self.assertIn("ConnectionError", logged.output[0])
        with self.assertLogs(run_pipeline.log, "WARNING") as bad_host, \
                patch.dict(os.environ, {"NOTIFY_URL": f"https://{'x' * 64}.test/from-env"}):
            run_pipeline.send_notification("Title", "body")  # refused before any connection is made
        self.assertNotIn("x" * 64, bad_host.output[0])
        for text in (refused, printed, *logged.output):  # the topic is the only secret a public ntfy URL has
            self.assertNotIn("from-env", text)


class FailedRunTests(unittest.TestCase):
    """A run that dies under cron is only noticed through its alert and its exit code."""

    def main(self, *argv, **patches):
        with tempfile.NamedTemporaryFile("w", suffix=".json") as config, \
                patch.object(run_pipeline, "CONFIG_PATH", config.name), patch.multiple(run_pipeline, **patches), \
                patch.object(run_pipeline, "send_notification") as send, \
                contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            try:
                run_pipeline.main(list(argv))
            except (SystemExit, RuntimeError) as e:
                return e, send
        return None, send

    def test_a_crash_is_announced_and_still_raised(self):
        def crash(args):
            raise RuntimeError("boom")
        error, send = self.main(run=crash)
        self.assertIsInstance(error, RuntimeError)
        self.assertIn("boom", send.call_args.args[1])
        self.assertEqual(send.call_args.kwargs["priority"], run_pipeline.PRIORITY_HIGH)
        error, send = self.main("--no-notify", run=crash)
        self.assertIsInstance(error, RuntimeError)
        send.assert_not_called()

    def test_a_failed_stage_is_announced_and_ends_the_run_with_1(self):
        stages = []

        def run_step(name, cmd):
            stages.append(name)
            return False
        error, send = self.main("--no-notion", run_step=run_step)
        self.assertEqual((error.code, stages), (1, ["Fetch & Filter"]))  # the later stages never start
        send.assert_called_once()
        self.assertIn("Fetch & Filter step failed", send.call_args.args[1])

    def test_without_a_config_it_says_to_run_setup(self):
        with patch.object(run_pipeline, "CONFIG_PATH", "/nonexistent/config.json"), \
                patch.object(run_pipeline, "run") as run, self.assertRaises(SystemExit) as stop:
            run_pipeline.main([])
        self.assertIn("job-search setup", stop.exception.code)
        run.assert_not_called()


class OutputWiringTests(unittest.TestCase):
    """Which outputs a run writes, with the stages before them and every writer replaced."""
    WRITERS = ("export_jobs_to_text", "sync_jobs_to_obsidian", "sync_jobs_to_notion", "write_digest", "write_markdown",
               "log_run_summary_to_notion", "log_run_summary_to_obsidian", "notify_results")
    # Every output on, the way config.json turns them on
    CONFIG = {"DEFAULT_DB_ID": "db", "HTML_DIGEST_ENABLED": True, "TEXT_EXPORT_ENABLED": True, "OBSIDIAN_ENABLED": True,
              "VAULT_PATH": "/vault"}

    def written(self, *flags, broken=None):
        """(the writers a run called, how many entries it added to the run history). `broken` is (writer, the error it
        raises); the run's results and exit code are kept on self."""
        self.results, self.exit_code = {"top_matches": []}, 0
        args = run_pipeline.parse_args(["--skip-fetch", "--skip-scrape", "--no-llm-review", "--md-output", "m.md", *flags])
        with contextlib.ExitStack() as stack:
            stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            stack.enter_context(patch.multiple(run_pipeline, **self.CONFIG))
            stack.enter_context(patch.object(run_pipeline, "evaluate_jobs", return_value=self.results))
            stack.enter_context(patch.object(run_pipeline, "resolve_direct_links", return_value=0))
            record = stack.enter_context(patch.object(run_pipeline, "record_run", return_value=[]))
            mocks = {name: stack.enter_context(patch.object(run_pipeline, name, return_value=[])) for name in self.WRITERS}
            if broken:
                mocks[broken[0]].side_effect = broken[1]
            try:
                run_pipeline.run(args)
            except SystemExit as e:
                self.exit_code = e.code
        return {name for name, mock in mocks.items() if mock.called}, record.call_count

    def test_every_output_that_is_on_is_written_and_the_run_is_recorded_once(self):
        self.assertEqual(self.written(), (set(self.WRITERS), 1))

    def test_each_flag_turns_off_its_own_output_only(self):
        for flag, off in (
            ("--no-txt-export", {"export_jobs_to_text"}),
            ("--no-obsidian", {"sync_jobs_to_obsidian", "log_run_summary_to_obsidian"}),
            ("--no-obsidian-log", {"log_run_summary_to_obsidian"}),
            ("--no-notion", {"sync_jobs_to_notion", "log_run_summary_to_notion"}),
            ("--no-notion-log", {"log_run_summary_to_notion"}),
            ("--no-html", {"write_digest"}),
            ("--no-notify", {"notify_results"}),
        ):
            with self.subTest(flag=flag):
                self.assertEqual(self.written(flag), (set(self.WRITERS) - off, 1))

    def test_the_application_tracker_is_read_when_one_is_set_and_notion_is_on(self):
        for tracker_id, flags, read in (("t", (), 1), ("", (), 0), ("t", ("--no-notion",), 0)):
            with self.subTest(tracker_id=tracker_id, flags=flags), \
                    patch.object(run_pipeline.tracker, "TRACKER_DB_ID", tracker_id), \
                    patch.object(run_pipeline, "record_application_stages") as record:
                self.written(*flags)
                self.assertEqual(record.call_count, read)

    def test_an_output_skipped_for_one_run_still_gets_the_role_later(self):
        job = {"company": "Skipped Sink Co", "title": "Engineer", "url": "https://example.com/skipped/1", "score": 90}
        self.addCleanup(blocklist.atomic_write_json, blocklist.DELIVERED_PATH, {})
        self.addCleanup(blocklist.remove_from_blocklist, [job["url"]])
        self.addCleanup(blocklist.remove_from_role_blocklist, blocklist.job_keys(job))
        with tempfile.TemporaryDirectory() as tmp, contextlib.redirect_stdout(io.StringIO()):
            path = os.path.join(tmp, "matches.txt")
            args = run_pipeline.parse_args(["--no-notion", "--txt-output", path])
            for db_id, waiting in (("db", [job]), ("", [])):  # with Notion not set up there is nothing to wait for
                with self.subTest(db_id=db_id), patch.object(run_pipeline, "DEFAULT_DB_ID", db_id):
                    run_pipeline.deliver(args, [job], path, None, False, [])
                    self.assertEqual(blocklist.select_new_matches([job], 80, sink="txt"), [])
                    self.assertEqual(blocklist.select_new_matches([job], 80, sink="notion"), waiting)
                blocklist.atomic_write_json(blocklist.DELIVERED_PATH, {})

    def test_one_failing_output_does_not_cost_the_others(self):
        outputs = ("export_jobs_to_text", "sync_jobs_to_obsidian", "sync_jobs_to_notion", "write_digest",
                   "write_markdown", "log_run_summary_to_notion", "log_run_summary_to_obsidian")
        for broken in outputs:
            with self.subTest(broken=broken), self.assertLogs(run_pipeline.log, "WARNING"):
                called, _ = self.written(broken=(broken, RuntimeError("Missing NOTION_TOKEN")))
                self.assertEqual(called, set(self.WRITERS))
                self.assertEqual(self.exit_code, 1)  # cron's log and exit code still show it
                [failure] = self.results["output_failures"]
                self.assertIn("Missing NOTION_TOKEN", failure)

    def test_a_damaged_state_file_still_stops_the_run(self):
        with self.assertRaises(run_pipeline.DamagedStateFile):
            self.written(broken=("export_jobs_to_text", run_pipeline.DamagedStateFile("blocklist")))

    def test_a_failed_output_is_in_the_alert_and_on_the_page(self):
        results = {"top_matches": [], "output_failures": ["Batch Sync to Notion failed: RuntimeError: no token"]}
        with patch.object(run_pipeline, "send_notification") as send:
            run_pipeline.notify_results(results, [], [], None, notion_enabled=True)
        title, body = send.call_args.args
        self.assertIn("(output failed)", title)
        self.assertIn("no token", body)
        self.assertEqual(send.call_args.kwargs["priority"], run_pipeline.PRIORITY_HIGH)
        self.assertIn(results["output_failures"][0], page_data(results, {}, "now", 80)["warnings"])

    def test_an_unreadable_spending_cap_stops_the_run_before_the_fetch(self):
        with patch.dict(ai_budget._BUDGET_CFG, {"max_usd_per_day": "$5"}), \
                patch.object(run_pipeline, "fetch_and_scrape") as fetch, \
                self.assertRaisesRegex(ValueError, "max_usd_per_day"):
            run_pipeline.run(run_pipeline.parse_args([]))
        fetch.assert_not_called()

    def test_the_run_is_not_recorded_when_no_log_is_written(self):
        self.assertEqual(self.written("--no-notion-log", "--no-obsidian-log")[1], 0)


class ModeTests(unittest.TestCase):
    def test_each_mode_runs_its_command_instead_of_a_search(self):
        for argv, target, args, kwargs in (
            (["--explain", "https://x.test/1", "--title", "PM", "--rescrape"], "explain.explain", ("https://x.test/1",),
             {"title": "PM", "company": None, "location": None, "rescrape": True}),
            (["--calibrate"], "calibrate.calibrate", (), {}),
            (["--auto-calibrate", "--apply", "--holdout", "0.5"], "calibrate.auto_calibrate", (),
             {"apply_in_place": True, "holdout": 0.5}),
            (["--init-config", "https://x.test/1", "--force"], "init_config.init_config", (["https://x.test/1"],),
             {"force": True}),
            (["--init-config"], "init_config.init_config", ([],), {"force": False}),
            (["--check"], "check.run_checks", (), {}),
        ):
            with self.subTest(argv=argv), patch(f"job_search_pipeline.commands.{target}", return_value=3) as command, \
                    patch.object(run_pipeline, "run") as run, self.assertRaises(SystemExit) as stop:
                run_pipeline.main(argv)
            self.assertEqual(stop.exception.code, 3)
            self.assertEqual(command.call_args.args, args)
            self.assertLessEqual(kwargs.items(), command.call_args.kwargs.items())
            run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
