import json
import os
import unittest

import _fixture_config

from job_search_pipeline.core import config
from job_search_pipeline.core.defaults import DEFAULTS, PERSONAL_KEYS

EXAMPLE = os.path.join(_fixture_config.ROOT, "config.example.json")


class DefaultsMatchTemplateTest(unittest.TestCase):
    """config.example.json and core/defaults.py must not drift apart (see the core/defaults.py docstring)."""

    @classmethod
    def setUpClass(cls):
        with open(EXAMPLE, encoding="utf-8") as f:
            cls.example = json.load(f)

    def test_every_data_path_is_redirected_in_tests(self):
        # A path missing from the fixture falls back to the real data/ folder, and tests would write there
        self.assertEqual(set(DEFAULTS["paths"]), set(_fixture_config._DATA_FILES))

    def test_same_sections_and_keys(self):
        self.assertEqual(list(self.example), list(DEFAULTS))
        for section, keys in DEFAULTS.items():
            with self.subTest(section=section):
                self.assertEqual(set(self.example[section]), set(keys))

    def test_general_settings_show_their_default(self):
        for section, keys in DEFAULTS.items():
            for key, default in keys.items():
                if (section, key) not in PERSONAL_KEYS:
                    with self.subTest(setting=f"{section}.{key}"):
                        self.assertEqual(self.example[section][key], default)

    def test_personal_keys_exist(self):
        for section, key in PERSONAL_KEYS:
            self.assertIn(key, DEFAULTS.get(section, {}), f"{section}.{key}")


class MergeDefaultsTest(unittest.TestCase):
    def test_list_and_map_values_replace_whole(self):
        merged = config.merge_defaults({"llm_review": {"components": {"hard_reqs": 4}}})
        self.assertEqual(merged["llm_review"]["components"], {"hard_reqs": 4})

    def test_setting_one_budget_cap_keeps_the_others(self):
        merged = config.merge_defaults({"llm_review": {"budget": {"max_usd_per_day": 1.5}}})
        self.assertEqual(merged["llm_review"]["budget"], {**DEFAULTS["llm_review"]["budget"], "max_usd_per_day": 1.5})
        self.assertEqual(merged["llm_review"]["budget"]["max_reviews_per_run"], 30)

    def test_a_budget_cap_can_be_turned_off(self):
        merged = config.merge_defaults({"llm_review": {"budget": {"max_reviews_per_run": 0}}})
        self.assertEqual(merged["llm_review"]["budget"]["max_reviews_per_run"], 0)

    def test_a_budget_that_is_not_an_object_is_left_for_check_to_report(self):
        merged = config.merge_defaults({"llm_review": {"budget": 5}})
        self.assertEqual(merged["llm_review"]["budget"], 5)

    def test_does_not_alias_defaults(self):
        merged = config.merge_defaults({})
        merged["sources"]["search_terms"].append("x")
        self.assertNotIn("x", DEFAULTS["sources"]["search_terms"])


if __name__ == "__main__":
    unittest.main()
