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

    def test_remote_setup_is_usable_by_filters_and_scorer(self):
        self.assertEqual(self.run_setup([
            "Product Manager", "planning, planning, SQL", "planning, SQL, budgeting", "",
            "", "not a number", "$80,000", "", "",
        ]), 0)
        with open(self.path, encoding="utf-8") as f:
            config = json.load(f)
        self.assertEqual(config["skills_and_scoring"]["core_strengths"], ["planning", "sql", "budgeting"])
        self.assertEqual(config["compensation"]["min_salary"], 80000)
        self.assertEqual(config["experience"]["max_min_yoe"], 99)
        self.assertEqual(config["location"], {})
        env = dict(os.environ, JOB_PIPELINE_CONFIG=self.path)
        result = subprocess.run(
            [sys.executable, "-c",
             ("from job_search_pipeline.sources.filter import is_valid_title; "
              "from job_search_pipeline.sources.linkedin_indeed import is_valid_jobspy_title; "
              "from job_search_pipeline.evaluate import evaluate_job_traced; "
              "assert is_valid_title('Senior Product Manager'); "
              "assert is_valid_jobspy_title('Senior Product Manager'); "
              "assert not is_valid_title('Software Engineer'); "
              "job = {'company': 'Example', 'title': 'Product Manager', 'location': 'Remote', "
              "'description_ai': 'Remote work. Planning, SQL and budgeting. ' * 4}; "
              "result, rejection = evaluate_job_traced(job); "
              "assert result and result['score'] >= 55, rejection")],
            env=env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_local_setup_escapes_input_and_adds_searches(self):
        self.assertEqual(self.run_setup([
            "C++ Developer", "C++, SQL, Git", "", "St. Louis, MO", "St. Charles", "", "7", "y",
        ]), 0)
        with open(self.path, encoding="utf-8") as f:
            config = json.load(f)
        self.assertEqual(config["location"]["local_metro_patterns"], [r"st\.\ louis", r"st\.\ charles"])
        self.assertEqual(config["sources"]["searches"][2][1], "St. Louis, MO")
        self.assertEqual(config["experience"]["max_min_yoe"], 7)
        env = dict(os.environ, JOB_PIPELINE_CONFIG=self.path)
        result = subprocess.run(
            [sys.executable, "-c",
             ("from job_search_pipeline.sources.filter import is_valid_title, is_local_metro; "
              "from job_search_pipeline.evaluate import jd_location_ok; "
              "assert is_valid_title('C++ Developer'); assert not is_valid_title('CXX Developer'); "
              "assert is_local_metro('St. Louis, MO'); "
              "assert jd_location_ok('This position is onsite in St. Louis.')")],
            env=env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_titles_match_whole_phrases_and_nearby_skips_state_codes(self):
        self.assertEqual(self.run_setup([
            "Software Engineer, .NET Developer", "C#, SQL, Azure", "", ", TX", "Austin, TX",
            "Round Rock, TX, Cedar Park", "", "", "",
        ]), 0)
        with open(self.path, encoding="utf-8") as f:
            config = json.load(f)
        self.assertEqual(config["location"]["local_metro_patterns"], ["austin", r"round\ rock", r"cedar\ park"])
        env = dict(os.environ, JOB_PIPELINE_CONFIG=self.path)
        result = subprocess.run(
            [sys.executable, "-c",
             ("from job_search_pipeline.sources.filter import is_valid_title, is_local_metro, STRONG_TARGET_RE; "
              "assert is_valid_title('Senior Software Engineer'); "
              "assert not is_valid_title('Software Engineering Manager'); "
              "assert is_valid_title('.NET Developer'); assert STRONG_TARGET_RE.search('.net developer'); "
              "assert is_local_metro('Round Rock, TX'); assert not is_local_metro('Houston, TX')")],
            env=env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_existing_config_is_never_replaced(self):
        with open(self.path, "w", encoding="utf-8") as f:
            f.write("existing settings")
        self.assertEqual(self.run_setup([]), 1)
        with open(self.path, encoding="utf-8") as f:
            self.assertEqual(f.read(), "existing settings")

    def test_cancel_does_not_create_config(self):
        self.assertEqual(self.run_setup(["Product Manager", EOFError()]), 1)
        self.assertFalse(os.path.exists(self.path))


    def test_flags_write_the_same_config_as_the_prompts(self):
        self.assertEqual(self.run_setup([
            "C++ Developer", "C++, SQL, Git", "", "St. Louis, MO", "St. Charles", "$90,000", "7", "",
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

    def test_invalid_flags_exit_with_usage_error_and_write_nothing(self):
        cases = [
            ("--skills", "a, b, c"),
            ("--titles", "Product Manager", "--skills", "planning, SQL"),
            ("--titles", "Product Manager", "--skills", "a, b, c", "--city", ", TX"),
            ("--titles", "Product Manager", "--skills", "a, b, c", "--min-salary", "lots"),
            ("--titles", "Product Manager", "--skills", "a, b, c", "--max-years", "-1"),
            ("--dry-run",),
        ]
        for argv in cases:
            with self.subTest(argv=argv):
                self.assertEqual(self.run_flags(*argv)[0], 2)
                self.assertFalse(os.path.exists(self.path))

    def test_flags_never_replace_an_existing_config(self):
        with open(self.path, "w", encoding="utf-8") as f:
            f.write("existing settings")
        code, _ = self.run_flags("--titles", "Product Manager", "--skills", "planning, SQL, budgeting")
        self.assertEqual(code, 1)
        with open(self.path, encoding="utf-8") as f:
            self.assertEqual(f.read(), "existing settings")


if __name__ == "__main__":
    unittest.main()
