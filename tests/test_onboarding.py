"""First-run guard rails: example env values, config regex checks, the --check routing and closing hint,
setup's spelling variants and --add-* updates, the few-matches hint, and the unedited-profile skip."""
import contextlib
import io
import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import _fixture_config  # noqa: F401  (must come before any pipeline import)

import job_search_pipeline.commands.check as cs
from job_search_pipeline import pipeline, review
from job_search_pipeline.ai import cli as ai_cli
from job_search_pipeline.commands import setup
from job_search_pipeline.core.defaults import DEFAULTS
from job_search_pipeline.core.env import (
    ROOT_DIR,
    effective_env,
    is_placeholder,
    placeholder_entries,
)


class EnvPlaceholderTest(unittest.TestCase):
    def test_example_values_are_ignored_and_reported(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, ".env")
            with open(path, "w", encoding="utf-8") as f:
                f.write('NOTIFY_URL="https://ntfy.sh/your-private-job-search-topic"\n'
                        'NOTION_DATABASE_ID="00000000-0000-0000-0000-000000000000"\n'
                        'NOTION_TOKEN="ntn_real_secret"\n')
            env = effective_env({}, files=[path])
            self.assertNotIn("NOTIFY_URL", env)
            self.assertNotIn("NOTION_DATABASE_ID", env)
            self.assertEqual(env["NOTION_TOKEN"], "ntn_real_secret")
            self.assertEqual(placeholder_entries({}, files=[path]),
                             [(path, "NOTIFY_URL"), (path, "NOTION_DATABASE_ID")])

    def test_real_values_are_not_placeholders(self):
        self.assertFalse(is_placeholder("NOTIFY_URL", "https://ntfy.sh/k3j2h4-jobs"))
        self.assertFalse(is_placeholder("OBSIDIAN_VAULT", "/home/me/vault"))
        self.assertFalse(is_placeholder("OTHER", "your-value"))
        self.assertTrue(is_placeholder("JOB_PIPELINE_CONFIG", "/path/to/your/other-config.json"))
        self.assertFalse(is_placeholder("JOB_PIPELINE_CONFIG", "/home/me/pm-config.json"))

    def test_shipped_env_example_sets_nothing(self):
        self.assertEqual(effective_env({}, files=[os.path.join(ROOT_DIR, ".env.example")]), {})


class RegexIssuesTest(unittest.TestCase):
    def test_bad_patterns_are_named_by_key(self):
        cfg = {"titles": {"target_patterns": ["ok", "(unclosed"], "hn_role_pattern": "[x"},
               "companies": {"exclude_companies": ["a(b"]}, "sources": {"search_terms": ["(not a regex"]}}
        issues = cs.regex_issues(cfg)
        self.assertEqual(len(issues), 3)
        self.assertTrue(issues[0].startswith("titles.target_patterns[1]: '(unclosed'"))
        self.assertTrue(issues[1].startswith("titles.hn_role_pattern: '[x'"))
        self.assertTrue(issues[2].startswith("companies.exclude_companies[0]"))

    def test_patterns_inside_lists_of_settings_are_checked(self):
        cfg = {"titles": {"primary_role_groups": [{"label": "ok", "pattern": "a"}, {"label": "bad", "pattern": "(open"}]},
               "skills_and_scoring": {"specialty_reject_rules": [{"title_pattern": "[x"}]},
               "location": {"foreign_places": ["(canada"]}}
        self.assertEqual([i.split(":")[0] for i in cs.regex_issues(cfg)],
                         ["titles.primary_role_groups[1].pattern", "skills_and_scoring.specialty_reject_rules[0].title_pattern",
                          "location.foreign_places[0]"])

    def test_a_leading_flag_is_reported_only_where_patterns_are_combined(self):
        flagged = ["(?i)staff"]
        [issue] = cs.regex_issues({"titles": {"exclude_seniority_patterns": flagged, "exclude_role_patterns": flagged,
                                              "target_patterns": flagged}})
        self.assertTrue(issue.startswith("titles.exclude_seniority_patterns[0]: '(?i)staff' does not work combined"))
        self.assertEqual(len(cs.regex_issues({"titles": {"target_patterns": ["engineer", *flagged]}})), 1)
        self.assertEqual(cs.regex_issues({"titles": {"exclude_seniority_patterns": ["(?i:staff)"]}}), [])

    def test_the_built_in_patterns_pass(self):
        self.assertEqual(cs.regex_issues(DEFAULTS), [])

    def test_bad_regex_check_reports_instead_of_crashing(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "config.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump({"titles": {"target_patterns": ["(unclosed"]}}, f)
            env = {k: v for k, v in os.environ.items() if not k.startswith(("NOTION", "NOTIFY", "JOB_PIPELINE"))}
            env.update(JOB_PIPELINE_CONFIG=path, JOB_SEARCH_ENV_FILE=os.devnull)
            check = subprocess.run([sys.executable, "-m", "job_search_pipeline", "--check"], env=env, cwd=tmp,
                                   capture_output=True, text=True, check=False)
            self.assertEqual(check.returncode, 1, check.stderr)
            self.assertNotIn("Traceback", check.stderr)
            self.assertIn("titles.target_patterns[0]", check.stdout)
            run = subprocess.run([sys.executable, "-m", "job_search_pipeline", "--no-notify"], env=env, cwd=tmp,
                                 capture_output=True, text=True, check=False)
            self.assertNotIn("Traceback", run.stderr)
            self.assertIn("job-search --check", run.stderr)


class NextStepTest(unittest.TestCase):
    def config_with_results(self, exists):
        class Config:
            @staticmethod
            def get_path(_):
                return __file__ if exists else "/nonexistent/evaluated_jobs.json"
        return Config

    def test_first_search_is_suggested_before_any_run(self):
        hint = cs.next_step(0, self.config_with_results(False), {}, ai_active=True)
        self.assertIn(cs.FIRST_SEARCH, hint)
        self.assertNotIn("run_job_search.sh", hint)

    def test_wrapper_and_caps_after_a_run(self):
        cfg = {"llm_review": {"budget": {"max_reviews_per_run": 50, "max_usd_per_run": 0}}}
        hint = cs.next_step(0, self.config_with_results(True), cfg, ai_active=True)
        self.assertIn("./run_job_search.sh", hint)
        self.assertIn("max_reviews_per_run 50", hint)
        self.assertNotIn("max_usd_per_run", hint)

    def test_problems_come_first(self):
        self.assertIn("Fix the problems", cs.next_step(1, None, None, ai_active=False))

    def test_cli_outside_the_cron_path_is_flagged_unless_configured(self):
        self.assertTrue(cs.missing_under_cron({}, "anthropic", "/opt/homebrew/bin/claude-test-only"))
        self.assertFalse(cs.missing_under_cron({"claude_path": "/opt/homebrew/bin/claude"}, "anthropic",
                                               "/opt/homebrew/bin/claude"))


class SetupSpellingTest(unittest.TestCase):
    def test_compound_title_words_match_every_spelling(self):
        pattern = re.compile(setup._phrase("Full Stack Engineer"))
        for title in ("senior full stack engineer", "full-stack engineer", "fullstack engineer"):
            self.assertTrue(pattern.search(title), title)
        self.assertFalse(pattern.search("full stack engineering manager"))
        self.assertEqual(setup._phrase("Fullstack Engineer"), setup._phrase("Full-Stack Engineer"))

    def test_punctuation_between_title_words_is_ignored(self):
        pattern = re.compile(setup._phrase("Software Engineer Full Stack"))
        for title in ("software engineer, full stack", "software engineer - fullstack", "software engineer (full-stack)",
                      "senior software engineer \u2013 full stack"):
            self.assertTrue(pattern.search(title), title)
        self.assertFalse(pattern.search("full stack software engineer"))

    def test_a_star_stands_for_a_few_words(self):
        from job_search_pipeline.core.config import compile_alternation
        pattern = re.compile(setup._phrase("Principal * Engineer"))
        for title in ("principal engineer", "sr. principal catheter manufacturing engineer",
                      "principal mechanical design engineer, implants", "principal r&d engineer"):
            self.assertTrue(pattern.search(title), title)
        for title in ("principal engineering manager", "principal a b c d engineer", "engineer, principal"):
            self.assertFalse(pattern.search(title), title)
        self.assertTrue(compile_alternation([setup._strong_phrase("Principal * Engineer")])
                        .search("principal process development engineer"))
        self.assertEqual(setup._phrase("* Product Manager"), setup._phrase("Product Manager"))
        config = setup.make_config(["Principal * Engineer", "Principal Engineer"], ["a", "b", "c"], "", [], 0, 99)
        self.assertEqual(config["sources"]["search_terms"], ["Principal Engineer"])

    def test_a_metro_area_names_each_city_but_a_hyphenated_city_stays_whole(self):
        self.assertEqual(setup.city_names("Minneapolis-St. Paul, MN"), ["Minneapolis", "St. Paul"])
        self.assertEqual(setup.city_names("Dallas/Fort Worth, TX"), ["Dallas", "Fort Worth"])
        self.assertEqual(setup.city_names("Raleigh – Durham"), ["Raleigh", "Durham"])
        self.assertEqual(setup.city_names("Winston-Salem, NC"), ["Winston-Salem"])
        self.assertEqual(setup.city_names("Austin, TX"), ["Austin"])

    def test_state_codes_count_only_where_a_location_gives_them(self):
        from job_search_pipeline.core.config import compile_alternation
        indiana = compile_alternation(setup.state_patterns("IN"))
        for loc in ("bloomington, in", "in - indianapolis", "us-in-bloomington", "fort wayne, in 46802",
                    "carmel, indiana"):
            self.assertTrue(indiana.search(loc), loc)
        for loc in ("remote in us", "hybrid in chicago, il", "bloomington, il"):
            self.assertFalse(indiana.search(loc), loc)
        self.assertFalse(compile_alternation(setup.state_patterns("VA")).search("charleston, west virginia"))
        washington = compile_alternation(setup.state_patterns("WA"))
        for loc in ("washington, dc", "washington, d.c."):
            self.assertFalse(washington.search(loc), loc)
        self.assertTrue(washington.search("seattle, washington"))

    def test_local_names_skip_namesakes_in_other_states(self):
        from job_search_pipeline.core.config import compile_alternation
        places = setup.local_places("Dundee, OR", ["Portland", "Vancouver", "WA"])
        self.assertEqual(places, [("Dundee", "OR"), ("Portland", "OR"), ("Vancouver", "WA")])
        exclude = compile_alternation(setup.other_state_patterns(places))
        for loc in ("portland, me", "portland, maine", "vancouver, or", "dundee, il"):
            self.assertTrue(exclude.search(loc), loc)
        for loc in ("portland, or", "portland, oregon", "vancouver, wa", "portland", "portland or 97201"):
            self.assertFalse(exclude.search(loc), loc)
        # A longer name in another state, the state written first, or joined by a hyphen
        for loc in ("portland heights, tx", "me - portland", "us-me-portland", "maine, portland", "portland-maine",
                    "dundee township, il", "vancouver-or"):
            self.assertTrue(exclude.search(loc), loc)
        self.assertFalse(exclude.search("portland office in or near downtown"))
        # A comma-separated list, where the state before the name belongs to the city before it
        for loc in ("seattle, wa, portland, or", "boise, id, portland, oregon, usa", "austin, tx, vancouver, wa",
                    "portland or seattle, wa", "portland and boise, id"):
            self.assertFalse(exclude.search(loc), loc)

    def test_city_without_a_state_gets_no_exclusions(self):
        self.assertEqual(setup.other_state_patterns(setup.local_places("Austin", ["Round Rock"])), [])

    def test_non_us_city_is_warned_about(self):
        self.assertIsNone(setup.non_us_warning("Austin, TX"))
        self.assertIsNone(setup.non_us_warning("Austin, Texas"))
        self.assertIsNone(setup.non_us_warning(""))
        self.assertIn("not a US state", setup.non_us_warning("London, UK"))


class SetupExtendTest(unittest.TestCase):
    def setUp(self):
        self.base = setup.make_config(["Product Manager"], ["planning", "SQL", "budgeting"], "Austin, TX",
                                      ["Round Rock"], 0, 99)

    def test_new_titles_reach_every_derived_field(self):
        updated, _ = setup.extend_config(self.base, titles=["Program Manager", "product manager"])
        self.assertEqual(updated["sources"]["search_terms"], ["Product Manager", "Program Manager"])
        self.assertEqual(updated["titles"]["target_patterns"],
                         [setup._phrase("Product Manager"), setup._phrase("Program Manager")])
        self.assertEqual(len(updated["titles"]["strong_target_patterns"]), 2)
        self.assertEqual(updated["titles"]["hn_role_pattern"], setup._hn_pattern(updated["titles"]["target_patterns"]))
        self.assertEqual(self.base["sources"]["search_terms"], ["Product Manager"])  # input left alone

    def test_hand_written_hn_pattern_is_kept_with_a_note(self):
        self.base["titles"]["hn_role_pattern"] = "(custom)"
        updated, notes = setup.extend_config(self.base, titles=["Program Manager"])
        self.assertEqual(updated["titles"]["hn_role_pattern"], "(custom)")
        self.assertTrue(any("hand-written" in n for n in notes))

    def test_skills_and_nearby_cities_are_added_once(self):
        updated, _ = setup.extend_config(self.base, skills=["SQL", "Jira"], nearby=["Cedar Park", "TX"])
        self.assertEqual(updated["skills_and_scoring"]["core_strengths"], ["planning", "sql", "budgeting", "jira"])
        self.assertEqual(updated["location"]["local_metro_patterns"], ["austin", r"round\ rock", r"cedar\ park"])
        self.assertIn(r"cedar\ park", updated["location"]["jd_local_metro_pattern"])

    def test_added_nearby_city_in_another_state_keeps_its_state(self):
        updated, _ = setup.extend_config(self.base, nearby=["Georgetown", "Texarkana", "AR"])
        excludes = updated["location"]["local_metro_exclude_patterns"]
        self.assertEqual(len(excludes), 3)  # Austin + Round Rock (TX), Georgetown (TX), Texarkana (AR)
        self.assertTrue(excludes[2].startswith("(?:(?:texarkana)"))
        self.assertNotIn("|ar|", excludes[2])

    def test_whole_state_is_added_to_an_existing_config(self):
        updated, _ = setup.extend_config(self.base, whole_state=True)
        self.assertEqual(updated["location"]["local_metro_patterns"][-2:], setup.state_patterns("TX"))
        self.assertIn("texas", updated["location"]["jd_local_metro_pattern"])
        again, notes = setup.extend_config(updated, whole_state=True)
        self.assertEqual(again, updated)
        self.assertIn("already", notes[-1])
        remote = setup.make_config(["Product Manager"], ["a", "b", "c"], "", [], 0, 99)
        with self.assertRaises(ValueError):
            setup.extend_config(remote, whole_state=True)

    def test_nearby_needs_a_local_city(self):
        remote = setup.make_config(["Product Manager"], ["a", "b", "c"], "", [], 0, 99)
        with self.assertRaises(ValueError):
            setup.extend_config(remote, nearby=["Round Rock"])

    def test_add_flags_update_the_file_and_keep_a_backup(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "config.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump(self.base, f)
            with patch.dict(os.environ, {"JOB_PIPELINE_CONFIG": path}), patch.object(setup, "load_env_files"), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(setup.main(["--add-titles", "Program Manager"]), 0)
            with open(path, encoding="utf-8") as f:
                self.assertIn("Program Manager", json.load(f)["sources"]["search_terms"])
            with open(path + ".bak", encoding="utf-8") as f:
                self.assertEqual(json.load(f), self.base)

    def test_declining_the_summary_asks_again(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "config.json")
            answers = ["Product Manager", "a, b, c", "", "", "", "", "", "n",
                       "Program Manager", "a, b, c", "", "", "", "", "", "y"]
            with patch.dict(os.environ, {"JOB_PIPELINE_CONFIG": path}), patch.object(setup, "load_env_files"), \
                    patch("builtins.input", side_effect=answers), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(setup.main([]), 0)
            with open(path, encoding="utf-8") as f:
                self.assertEqual(json.load(f)["sources"]["search_terms"], ["Program Manager"])


class FewMatchesHintTest(unittest.TestCase):
    def test_top_drop_rules_are_listed_when_matches_are_few(self):
        drops = [{"rule": f"r{i}", "label": f"Rule {i}", "count": 10 - i,
                  "examples": [{"company": "Acme", "title": "PM", "url": "https://x/1"}]} for i in range(4)]
        lines = pipeline.few_matches_hint({"top_matches": [], "dropped_by_rule": drops})
        text = "\n".join(lines)
        self.assertIn("10 × Rule 0", text)
        self.assertIn("8 × Rule 2", text)
        self.assertNotIn("Rule 3", text)
        self.assertIn("--explain", text)

    def test_title_drops_that_fit_the_skills_are_named(self):
        near = [{"company": "Medco", "title": f"Principal Catheter Engineer {i}", "score": 60 - i, "url": f"https://m/{i}"}
                for i in range(7)]
        drops = [{"rule": "title", "label": "Title rules (titles.*)", "count": 700,
                  "examples": [{"company": "Decks", "title": "Porch & Deck Advisor", "url": "https://d/1"}]}]
        text = "\n".join(pipeline.few_matches_hint({"top_matches": [], "dropped_by_rule": drops,
                                                     "title_near_misses": near}))
        self.assertNotIn("Porch", text)
        self.assertIn("e.g. Medco · Principal Catheter Engineer 0", text)
        self.assertIn("60% · Medco · Principal Catheter Engineer 0: https://m/0", text)
        self.assertIn("Engineer 4", text)
        self.assertNotIn("Engineer 5", text)
        self.assertNotIn("had a matching title", text)

    def test_quiet_when_matches_are_plentiful(self):
        self.assertEqual(pipeline.few_matches_hint({"top_matches": [{}] * pipeline.FEW_MATCHES}), [])


class UneditedProfileTest(unittest.TestCase):
    def test_unedited_copy_is_not_sent_to_the_reviewer(self):
        stats = {}
        with (patch.object(review, "cli_path", return_value="/test/cli"),
              patch.object(ai_cli, "cli_path", return_value="/test/cli"),
              patch.object(review, "PROFILE_PATH", review.EXAMPLE_PROFILE_PATH),
              patch.object(review.subprocess, "run", side_effect=AssertionError("no review of the example")),
              contextlib.redirect_stderr(io.StringIO())):
            _kept, skipped = review.review_matches([{"url": "https://x/1"}], "unused.json", stats=stats)
        self.assertEqual(skipped, [])
        self.assertIn("unedited example", stats["skipped"])

    def test_comments_are_left_out_of_the_profile_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "profile.md")
            with open(path, "w", encoding="utf-8") as f:
                f.write("# Profile\n\n<!-- note to self\nsecond line -->\nSenior PM.\n")
            with patch.object(review, "PROFILE_PATH", path):
                self.assertEqual(review.profile_text(), "# Profile\n\nSenior PM.\n")


if __name__ == "__main__":
    unittest.main()
