"""Guided setup creates usable searches without overwriting existing settings."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from unittest.mock import patch

import _fixture_config  # noqa: F401

from job_search_pipeline.commands import setup


class GuidedSetupTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = os.path.join(tmp.name, "config.json")

    def run_setup(self, answers):
        with patch.dict(os.environ, {"JOB_PIPELINE_CONFIG": self.path}), \
                patch.object(setup, "load_env_files"), patch("builtins.input", side_effect=answers):
            return setup.main([])

    def run_flags(self, *argv):
        """Setup driven by flags; any prompt fails the test."""
        out = StringIO()
        with patch.dict(os.environ, {"JOB_PIPELINE_CONFIG": self.path}), patch.object(setup, "load_env_files"), \
                patch("builtins.input", side_effect=AssertionError("flags must not prompt")), \
                redirect_stdout(out), redirect_stderr(StringIO()):
            try:
                code = setup.main(list(argv))
            except SystemExit as e:
                code = e.code
        return code, out.getvalue()

    def read_config(self):
        with open(self.path, encoding="utf-8") as f:
            return json.load(f)

    def assert_config_runs(self, code):
        result = subprocess.run(
            [sys.executable, "-c", code],
            env=dict(os.environ, JOB_PIPELINE_CONFIG=self.path),
            capture_output=True, text=True, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_remote_setup_is_usable_by_filters_and_scorer(self):
        self.assertEqual(self.run_setup([
            "Product Manager", "planning, planning, SQL", "planning, SQL, budgeting", "",
            "", "not a number", "$80,000", "", "", "",
        ]), 0)
        config = self.read_config()
        self.assertEqual(config["skills_and_scoring"]["core_strengths"], ["planning", "sql", "budgeting"])
        self.assertEqual(config["compensation"]["min_salary"], 80000)
        self.assertEqual(config["experience"]["max_min_yoe"], 99)
        self.assertEqual(config["location"], {})
        self.assert_config_runs(
            "from job_search_pipeline.sources.filter import is_valid_title; "
            "from job_search_pipeline.evaluate import evaluate_job_traced; "
            "assert is_valid_title('Senior Product Manager'); "
            "assert not is_valid_title('Software Engineer'); "
            "job = {'company': 'Example', 'title': 'Product Manager', 'location': 'Remote', "
            "'description_ai': 'Remote work. Planning, SQL and budgeting. ' * 4}; "
            "result, rejection = evaluate_job_traced(job); "
            "assert result and result['score'] >= 55, rejection"
        )

    def test_local_setup_escapes_input_and_adds_searches(self):
        self.assertEqual(self.run_setup([
            "C++ Developer", "C++, SQL, Git", "", "St. Louis, MO", "St. Charles", "", "", "7", "", "y",
        ]), 0)
        config = self.read_config()
        self.assertEqual(config["location"]["local_metro_patterns"],
                         [r"(?:st\.?|saint)\ louis", r"(?:st\.?|saint)\ charles"])
        self.assertEqual(config["sources"]["searches"][1][1], "St. Louis, MO")
        self.assertEqual(config["experience"]["max_min_yoe"], 7)
        self.assert_config_runs(
            "from job_search_pipeline.sources.filter import is_valid_title, is_local_metro; "
            "from job_search_pipeline.evaluate import jd_location_ok; "
            "assert is_valid_title('C++ Developer'); assert not is_valid_title('CXX Developer'); "
            "assert is_local_metro('St. Louis, MO'); assert is_local_metro('Saint Louis, Missouri'); "
            "assert is_local_metro('St Charles, MO'); assert not is_local_metro('St. Louis Park, MN'); "
            "assert not is_local_metro('IL - St. Louis'); assert is_local_metro('St. Louis, MO; Chicago, IL'); "
            "assert not is_local_metro('St. Charles, IL; Chicago, IL'); "
            "from job_search_pipeline.sources.filter import is_valid_location; "
            "assert is_valid_location('2 Locations'); "
            "assert jd_location_ok('This position is onsite in St. Louis.')"
        )

    def test_titles_match_whole_phrases_and_nearby_skips_state_codes(self):
        self.assertEqual(self.run_setup([
            "Software Engineer, .NET Developer", "C#, SQL, Azure", "", ", TX", "Austin, TX",
            "Round Rock, TX, Cedar Park", "", "", "", "", "",
        ]), 0)
        config = self.read_config()
        self.assertEqual(config["location"]["local_metro_patterns"], ["austin", r"round\ rock", r"cedar\ park"])
        self.assert_config_runs(
            "from job_search_pipeline.sources.filter import is_valid_title, is_local_metro, STRONG_TARGET_RE; "
            "assert is_valid_title('Senior Software Engineer'); "
            "assert not is_valid_title('Software Engineering Manager'); "
            "assert is_valid_title('.NET Developer'); assert STRONG_TARGET_RE.search('.net developer'); "
            "assert is_local_metro('Round Rock, TX'); assert not is_local_metro('Houston, TX')"
        )

    def test_a_metro_area_is_read_as_its_cities(self):
        # The whole name, as resumes write it, matches no posting: they say "Minneapolis, MN" or "St. Paul, MN"
        code, _ = self.run_flags("--titles", "Principal Engineer", "--skills", "DOE, FMEA, CFD",
                                 "--city", "Minneapolis-St. Paul, MN", "--nearby", "Saint Paul")
        self.assertEqual(code, 0)
        config = self.read_config()
        self.assertEqual(config["location"]["local_metro_patterns"], ["minneapolis", r"(?:st\.?|saint)\ paul"])
        self.assertEqual(config["sources"]["searches"][1][1], "Minneapolis, MN")
        self.assertIn("in Minneapolis-St. Paul, MN (Minneapolis, St. Paul)",
                      setup.summary(["T"], ["a", "b", "c"], "Minneapolis-St. Paul, MN", [], 0, 99))
        self.assert_config_runs(
            "from job_search_pipeline.sources.filter import is_local_metro; "
            "assert is_local_metro('Minneapolis, MN'); assert is_local_metro('St Paul, MN'); "
            "assert is_local_metro('Saint Paul, Minnesota'); assert is_local_metro('Greater Minneapolis-St. Paul Area'); "
            "assert not is_local_metro('St. Paul, AL'); assert not is_local_metro('Edina, MN')"
        )

    def test_whole_state_counts_every_town_in_it(self):
        code, _ = self.run_flags("--titles", "Principal Engineer", "--skills", "DOE, FMEA, CFD",
                                 "--city", "Minneapolis, MN", "--whole-state")
        self.assertEqual(code, 0)
        self.assert_config_runs(
            "from job_search_pipeline.sources.filter import is_local_metro; "
            "from job_search_pipeline.evaluate import jd_location_ok; "
            "assert all(is_local_metro(l) for l in ('Edina, MN', 'MN - Fridley', 'US-MN-Minneapolis', "
            "'Shakopee, Minnesota', 'Fridley, MN 55432', 'IL-Bloomington; MN-Lakeville', 'Minnesota, USA')); "
            "assert not any(is_local_metro(l) for l in ('Bloomington, IN', 'Remote in US', 'Rochester, NY')); "
            "assert jd_location_ok('This role is onsite in Rochester, Minnesota.')"
        )

    def test_languages_spoken_keep_jobs_that_require_them(self):
        code, _ = self.run_flags("--titles", "Engineer", "--skills", "a, b, c", "--languages", "Chinese, Spanish")
        self.assertEqual(code, 0)
        self.assertEqual(self.read_config()["experience"]["spoken_languages"], ["chinese", "spanish"])
        self.assert_config_runs(
            "from job_search_pipeline.rules.requirements import _language_hit; "
            "assert not _language_hit('fluent mandarin required.', ''); "
            "assert not _language_hit('fluency in german or spanish required.', ''); "
            "assert _language_hit('fluent french required.', ''); "
            "assert not _language_hit('', 'bilingual spanish engineer')"
        )

    def test_existing_config_is_never_replaced(self):
        with open(self.path, "w", encoding="utf-8") as f:
            f.write("existing settings")
        for mode, call in (("prompts", lambda: self.run_setup([])),
                           ("flags", lambda: self.run_flags("--titles", "Product Manager",
                                                            "--skills", "planning, SQL, budgeting")[0])):
            with self.subTest(mode=mode):
                self.assertEqual(call(), 1)
                with open(self.path, encoding="utf-8") as f:
                    self.assertEqual(f.read(), "existing settings")

    def test_cancel_does_not_create_config(self):
        self.assertEqual(self.run_setup(["Product Manager", EOFError()]), 1)
        self.assertFalse(os.path.exists(self.path))


    def test_flags_write_the_same_config_as_the_prompts(self):
        self.assertEqual(self.run_setup([
            "C++ Developer", "C++, SQL, Git", "", "St. Louis, MO", "St. Charles", "", "$90,000", "7", "", "",
        ]), 0)
        prompted = self.read_config()
        os.remove(self.path)
        code, _ = self.run_flags("--titles", "C++ Developer", "--skills", "C++, SQL, Git", "--city", "St. Louis, MO",
                                 "--nearby", "St. Charles", "--min-salary", "$90,000", "--max-years", "7")
        self.assertEqual(code, 0)
        self.assertEqual(self.read_config(), prompted)

    def test_flags_default_to_remote_with_no_pay_or_years_limit(self):
        code, _ = self.run_flags("--titles", "Product Manager", "--skills", "planning, SQL, budgeting",
                                 "--nearby", "Ignored Without A City")
        self.assertEqual(code, 0)
        config = self.read_config()
        self.assertEqual(config["location"], {})
        self.assertEqual(config["compensation"]["min_salary"], 0)
        self.assertEqual(config["experience"]["max_min_yoe"], 99)

    def test_dry_run_prints_the_config_and_writes_nothing(self):
        code, out = self.run_flags("--titles", "Product Manager", "--skills", "planning, SQL, budgeting", "--dry-run")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)["sources"]["search_terms"], ["Product Manager"])
        self.assertFalse(os.path.exists(self.path))

    def test_a_dry_run_on_an_existing_config_takes_no_lock_and_changes_nothing(self):
        with open(self.path, "w", encoding="utf-8") as f:
            json.dump({"titles": {}}, f)
        with patch("job_search_pipeline.core.locks.state_lock", side_effect=PermissionError("read-only data/")):
            code, out = self.run_flags("--add-titles", "Product Manager", "--dry-run")
        self.assertEqual(code, 0)
        self.assertIn("Product Manager", out)
        self.assertEqual(self.read_config(), {"titles": {}})

    def test_invalid_flags_exit_with_usage_error_and_write_nothing(self):
        cases = [
            ("--skills", "a, b, c"),
            ("--titles", "Product Manager", "--skills", "planning, SQL"),
            ("--titles", "Product Manager", "--skills", "a, b, c", "--city", ", TX"),
            ("--titles", "Product Manager", "--skills", "a, b, c", "--min-salary", "lots"),
            ("--titles", "Product Manager", "--skills", "a, b, c", "--max-years", "-1"),
            ("--dry-run",),
            ("--titles", "Product Manager", "--skills", "a, b, c", "--whole-state"),
            ("--titles", "Product Manager", "--skills", "a, b, c", "--city", "Austin", "--whole-state"),
        ]
        for argv in cases:
            with self.subTest(argv=argv):
                self.assertEqual(self.run_flags(*argv)[0], 2)
                self.assertFalse(os.path.exists(self.path))


if __name__ == "__main__":
    unittest.main()
