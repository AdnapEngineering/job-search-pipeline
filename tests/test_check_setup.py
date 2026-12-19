"""Setup check: config typos and placeholders, env-file loading, and what it says about Notion, the AI CLI and the profile."""
import contextlib
import io
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

import _fixture_config  # noqa: F401  (must come before any pipeline import)
import requests

import job_search_pipeline.commands.check as cs
import job_search_pipeline.outputs.notion as sync
from job_search_pipeline.ai import budget as ai_budget
from job_search_pipeline.ai import cli as ai_cli
from job_search_pipeline.core import config
from job_search_pipeline.core.env import (
    ROOT_DIR,
    effective_env,
    env_files,
    read_env_file,
)

TEMPLATE = {
    "sources": {"lookback_days": 3, "search_terms": ["Target Role Title 1"]},
    "location": {"home_states": [], "local_display_name": "Your Metro Area, ST"},
    "notion": {"database_id": ""},
}


class ConfigKeyIssuesTest(unittest.TestCase):
    def test_known_keys_pass(self):
        self.assertEqual(cs.config_key_issues({"sources": {"lookback_days": 5}, "notion": {}}, TEMPLATE), [])

    def test_typos_are_flagged_with_a_suggestion(self):
        issues = cs.config_key_issues({"sourcs": {}, "location": {"home_state": ["CO"]}}, TEMPLATE)
        self.assertEqual(len(issues), 2)
        self.assertIn("unknown key sourcs (did you mean sources?)", issues[0])
        self.assertIn("unknown key location.home_state (did you mean location.home_states?)", issues[1])

    def test_notion_token_is_allowed_though_the_template_leaves_it_out(self):
        self.assertEqual(cs.config_key_issues({"notion": {"notion_token": "ntn_x"}}, TEMPLATE), [])

    def test_free_form_values_below_the_second_level_are_not_checked(self):
        template = {"skills_and_scoring": {"focus_keywords": {"example": 10}}}
        cfg = {"skills_and_scoring": {"focus_keywords": {"kubernetes": 15}}}
        self.assertEqual(cs.config_key_issues(cfg, template), [])


class PlaceholderIssuesTest(unittest.TestCase):
    def test_unchanged_placeholders_are_listed(self):
        cfg = {"sources": {"search_terms": ["Target Role Title 1"]},
               "location": {"local_display_name": "Denver, CO"}}
        self.assertEqual(cs.placeholder_issues(cfg, TEMPLATE), ["sources.search_terms"])

    def test_left_out_keys_are_not_placeholders(self):
        self.assertEqual(cs.placeholder_issues({}, TEMPLATE), [])


class EnvFileTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = tmp.name

    def _write(self, name, text):
        path = os.path.join(self.dir, name)
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        return path

    def test_parses_shell_style_lines(self):
        path = self._write(".env", '# comment\nNOTION_TOKEN="ntn_abc"\nexport NOTIFY_URL=\'https://ntfy.sh/t\'\n\nBARE=1\n')
        self.assertEqual(read_env_file(path),
                         {"NOTION_TOKEN": "ntn_abc", "NOTIFY_URL": "https://ntfy.sh/t", "BARE": "1"})

    def test_a_comment_after_a_value_is_left_out_as_a_shell_would(self):
        path = self._write(".env", 'A=abc # mine\nB="q # r" # mine\nC=https://x.test/a#b\nD= # none\nE="it\'s"\n')
        self.assertEqual(read_env_file(path),
                         {"A": "abc", "B": "q # r", "C": "https://x.test/a#b", "D": "", "E": "it's"})

    def test_env_file_variable_is_read_before_dot_env(self):
        dot_env = os.path.join(ROOT_DIR, ".env")
        self.assertEqual(env_files({}), [dot_env])
        self.assertEqual(env_files({"JOB_SEARCH_ENV_FILE": "/etc/job.env"}), ["/etc/job.env", dot_env])

    def test_later_files_win(self):
        global_env = self._write("global.env", "NOTION_TOKEN=global\nNOTION_DATABASE_ID=db1\n")
        local_env = self._write(".env", "NOTION_TOKEN=local\n")
        env = effective_env({"NOTION_TOKEN": "process", "HOME": "/h"}, [global_env, local_env])
        self.assertEqual(env["NOTION_TOKEN"], "local")
        self.assertEqual(env["NOTION_DATABASE_ID"], "db1")
        self.assertEqual(env["HOME"], "/h")

    def test_missing_files_are_skipped(self):
        self.assertEqual(effective_env({}, [os.path.join(self.dir, "nope.env")]), {})


def results(check, *args):
    """What one check reported: [(status, message)]."""
    report = cs.Report()
    with contextlib.redirect_stdout(io.StringIO()):
        check(report, *args)
    return [(status, message) for status, _, message in report.results]


class NotificationCheckTest(unittest.TestCase):
    def test_only_the_host_of_the_alert_url_is_shown(self):
        report = Mock()
        cs.check_outputs(report, config.CFG, {"NOTIFY_URL": "https://user:s3cret@ntfy.test/topic"}, config)
        self.assertIn(call(cs.OK, "Notifications", "set (ntfy.test)"), report.add.call_args_list)


class NotionCheckTest(unittest.TestCase):
    ENV = {"NOTION_TOKEN": "ntn_x", "NOTION_DATABASE_ID": "db"}

    def check(self, reply, env=ENV):
        with patch.object(requests, "get", side_effect=[reply]) as get:
            [(status, message)] = results(cs.check_notion, {}, env)
        return status, message, get

    def database(self, **changes):
        kinds = {**sync.NOTION_PROPERTIES, **changes}
        return SimpleNamespace(status_code=200, text="", json=lambda: {
            "title": [{"plain_text": "Jobs"}], "properties": {n: {"type": k} for n, k in kinds.items() if k}})

    def test_a_matching_database_passes_without_the_optional_column(self):
        status, message, get = self.check(self.database())
        self.assertEqual((status, "'Jobs'" in message), (cs.OK, True), message)
        self.assertEqual(get.call_args.args[0], f"{sync.NOTION_API}/databases/db")
        self.assertEqual(get.call_args.kwargs["headers"]["Authorization"], "Bearer ntn_x")

    def test_missing_and_mistyped_properties_fail_by_name(self):
        status, message, _ = self.check(self.database(**{"Link": None, "Match %": "number"}))
        self.assertEqual(status, cs.FAIL)
        self.assertIn("missing property 'Link' (url)", message)
        self.assertIn("property 'Match %' is number, needs rich_text", message)

    def test_each_refusal_names_its_fix(self):
        for reply, want in ((SimpleNamespace(status_code=401), "token was rejected"),
                            (SimpleNamespace(status_code=404), "share the database"),
                            (SimpleNamespace(status_code=500, text="oops"), "HTTP 500"),
                            (requests.ConnectionError("down"), "could not reach")):
            with self.subTest(want=want):
                status, message, _ = self.check(reply)
                self.assertEqual(status, cs.FAIL)
                self.assertIn(want, message)

    def test_half_a_setup_fails_and_none_is_off_without_asking_notion(self):
        with patch.object(requests, "get", side_effect=AssertionError("asked Notion")):
            for env, want, named in (({}, cs.OFF, "off"), ({"NOTION_TOKEN": "x"}, cs.FAIL, "NOTION_DATABASE_ID"),
                                     ({"NOTION_DATABASE_ID": "db"}, cs.FAIL, "NOTION_TOKEN")):
                with self.subTest(env=env):
                    [(status, message)] = results(cs.check_notion, {}, env)
                    self.assertEqual(status, want)
                    self.assertIn(named, message)


class AiReviewCheckTest(unittest.TestCase):
    def check(self, llm, cli, has_profile=True):
        with patch.object(ai_cli, "cli_path", return_value=cli), \
                patch.object(cs, "missing_under_cron", return_value=False):
            return results(cs.check_ai_review, {"llm_review": llm}, has_profile)

    def test_a_found_cli_is_ok_only_with_a_profile_to_grade_against(self):
        [(status, message)] = self.check({"provider": "anthropic"}, "/bin/claude")
        self.assertEqual(status, cs.OK)
        self.assertIn("anthropic via /bin/claude", message)
        [(status, message)] = self.check({"provider": "anthropic"}, "/bin/claude", has_profile=False)
        self.assertEqual(status, cs.WARN)
        self.assertIn("candidate_profile.md", message)

    def test_a_missing_cli_is_a_warning_not_a_failure(self):
        for llm, want in (({}, "no supported CLI"), ({"provider": "openai"}, "provider 'openai' is set")):
            with self.subTest(llm=llm):
                [(status, message)] = self.check(llm, None)
                self.assertEqual(status, cs.WARN)
                self.assertIn(want, message)

    def test_an_unknown_provider_fails(self):
        [(status, message)] = results(cs.check_ai_review, {"llm_review": {"provider": "nope"}}, True)
        self.assertEqual(status, cs.FAIL)
        self.assertIn("nope", message)


class BudgetCheckTest(unittest.TestCase):
    def check(self, budget):
        with patch.object(ai_budget, "_BUDGET_CFG", budget):
            return results(cs.check_budget, budget)

    def test_caps_that_would_not_work_are_reported(self):
        self.assertEqual(self.check({"max_reviews_per_run": 30, "max_usd_per_day": 1.5}), [])
        [(status, message)] = self.check({"max_usd_per_day": "$5"})
        self.assertEqual(status, cs.FAIL)
        self.assertIn("llm_review.budget.max_usd_per_day", message)
        [(status, message)] = self.check({"max_usd_day": 5})
        self.assertEqual(status, cs.WARN)
        self.assertIn("did you mean llm_review.budget.max_usd_per_day?", message)
        [(status, _)] = self.check(5)
        self.assertEqual(status, cs.FAIL)


class ProfileCheckTest(unittest.TestCase):
    def test_missing_unedited_and_edited_profiles(self):
        with open(os.path.join(ROOT_DIR, "candidate_profile.example.md"), encoding="utf-8") as f:
            example = f.read()
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "candidate_profile.md")
            config = SimpleNamespace(get_path=lambda _: path)
            for text, want, says in ((None, cs.WARN, "not found"), (example + "\n", cs.WARN, "unedited example"),
                                     ("Senior PM.", cs.OK, "candidate_profile.md")):
                with self.subTest(says=says):
                    if text is not None:
                        with open(path, "w", encoding="utf-8") as f:
                            f.write(text)
                    [(status, message)] = results(cs.check_profile, config)
                    self.assertEqual(status, want)
                    self.assertIn(says, message)


if __name__ == "__main__":
    unittest.main()
