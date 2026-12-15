"""Config loading: your own config.json is laid over the built-in defaults; the template is never read."""
import contextlib
import io
import json
import os
import tempfile
import unittest
import unittest.mock

import _fixture_config  # noqa: F401  (must come before any pipeline import)

import job_search_pipeline.core.config as pipeline_config
from job_search_pipeline.commands.init_config import STARTER_KEYS, starter_config
from job_search_pipeline.core.defaults import DEFAULTS


class ConfigLoadTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.own = os.path.join(tmp.name, "config.json")

    def _load(self, path):
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            return pipeline_config.load_config(path), err.getvalue()

    def test_a_runs_lookback_flag_replaces_the_configured_window(self):
        for value, want in (("30", 30), ("0", 3), ("soon", 3), ("", 3)):
            with self.subTest(value=value), \
                    unittest.mock.patch.dict(os.environ, {pipeline_config.LOOKBACK_ENV: value}):
                cfg = pipeline_config.apply_lookback_override(pipeline_config.load_config(self.own))
                self.assertEqual(cfg["sources"]["lookback_days"], want)

    def test_missing_config_is_just_the_defaults_never_the_template(self):
        cfg, notice = self._load(self.own)
        self.assertEqual(cfg, DEFAULTS)
        self.assertEqual(notice, "")

    def test_own_config_is_laid_over_the_defaults(self):
        with open(self.own, "w", encoding="utf-8") as f:
            json.dump({"compensation": {"min_salary": 150000}}, f)
        cfg, notice = self._load(self.own)
        self.assertEqual(cfg["compensation"]["min_salary"], 150000)
        self.assertEqual(cfg["compensation"]["pay_midpoint_penalty"], DEFAULTS["compensation"]["pay_midpoint_penalty"])
        self.assertEqual(cfg["sources"], DEFAULTS["sources"])
        self.assertEqual(notice, "")

    def test_malformed_config_stops_the_run_with_the_location(self):
        with open(self.own, "w", encoding="utf-8") as f:
            f.write('{\n  "compensation": {"min_salary": 150000,}\n}\n')
        with self.assertRaises(SystemExit) as ctx:
            self._load(self.own)
        self.assertIn(self.own, str(ctx.exception.code))
        self.assertIn("line 2", str(ctx.exception.code))

    def test_non_object_config_or_section_stops_the_run(self):
        for payload in (["not", "an", "object"], {"llm_review": []}):
            with self.subTest(payload=payload):
                with open(self.own, "w", encoding="utf-8") as f:
                    json.dump(payload, f)
                with self.assertRaises(SystemExit) as ctx:
                    self._load(self.own)
                self.assertIn("JSON object", str(ctx.exception.code))


class ShippedTemplateTest(unittest.TestCase):
    def test_init_config_starts_from_template_placeholders(self):
        with open(os.path.join(pipeline_config.ROOT_DIR, "config.example.json"), encoding="utf-8") as f:
            template = json.load(f)
        starter = starter_config(template)
        for section, keys in STARTER_KEYS.items():
            for key in keys:
                # same value as the template, so --check flags whatever the user leaves unedited
                self.assertEqual(starter[section][key], template[section][key], f"{section}.{key}")


if __name__ == "__main__":
    unittest.main()
