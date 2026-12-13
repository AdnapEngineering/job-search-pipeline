"""Stage 3 wording rules: phrasings that once dropped a good posting, next to the real asks that must still drop."""
import unittest
from unittest.mock import patch

import _fixture_config  # noqa: F401  (must come before any pipeline import)

import job_search_pipeline.evaluate as ev
from job_search_pipeline.core.config import term_regex


class WordingTests(unittest.TestCase):
    def check(self, fn, cases):
        for text, hit in cases.items():
            with self.subTest(text=text):
                self.assertEqual(bool(fn(text)), hit)

    def test_clearance_boilerplate_is_not_an_ask(self):
        with patch.object(ev, "_REJECT_CLEARANCE", True), patch.object(ev, "_CLEARANCE_OBTAINABLE_OK", False):
            self.check(ev._clearance_hit, {
                "know your rights; employee polygraph protection act (eppa) poster": False,
                "**security clearance type:**\n\nnone/not required\n": False,
                "security clearance status:\nnot required": False,
                "**security clearance requirement:**\n\nnone": False,
                "active ts/sci with polygraph": True,
                "security clearance required: secret": True,
                "security clearance level:\npublic trust or higher": True,
                "security clearance\nno phone calls please": True,
            })

    def test_written_ranges_count_from_the_bottom(self):
        with patch.object(ev, "MAX_MIN_YOE", 7):
            self.check(ev._high_yoe, {
                "three to eight years of engineering experience": False,
                "five to ten years of experience": False,
                "3 to 8 years of experience": False,
                "eight to twelve years of experience": True,
                "8+ years of experience": True,
            })

    def test_the_companys_own_history_is_not_an_ask(self):
        with patch.object(ev, "MAX_MIN_YOE", 7):
            self.check(ev._high_yoe, {
                "for over 20 years, our experience has shaped the industry": False,
                "our 15 years of experience serving clinics": False,
                "you have over 10 years of experience": True,
            })

    def test_one_language_from_a_list_is_not_a_required_skill(self):
        skill = "ruby"
        with patch.object(ev, "HARD_EXCLUDE_SKILLS", [skill]), patch.dict(ev._TERM_RES, {skill: term_regex(skill)}), \
                patch.object(ev, "_ACCEPTED_LANG_RE", term_regex("typescript")):
            def required(text):
                return [s for s, optional in ev._excluded_skill_mentions(text) if not optional]
            self.check(required, {
                "fluent in at least one programming language, such as ruby, java, and typescript.": False,
                "strong ruby and typescript": True,
                "experience with one large system. you write ruby and typescript": True,
            })

    def test_perks_and_preferences_are_not_onsite_rules(self):
        self.check(lambda t: ev._onsite_passage(t, (ev._JD_HARD_ONSITE_RE, ev._JD_SOFT_ONSITE_RE)), {
            "Daily lunch, snacks & coffee (in-office only)": False,
            "Commuter benefits (in-office only)": False,
            "This role is remote, but preference is for a hybrid arrangement out of Austin": False,
            "This is an in-office only position": True,
            "We offer lunch. The role is in-office only.": True,
            "We prefer a hybrid arrangement in Austin": True,
        })

    def test_a_language_that_is_a_plus_is_not_required(self):
        with patch.object(ev, "_REJECT_FOREIGN_LANG", True):
            self.check(lambda t: ev._language_hit(t, ""), {
                "bilingual spanish is a plus": False,
                "nice to have:\n- fluent in german": False,
                "- fluent in german\n- react experience is a plus": True,
                "spanish fluency required": True,
            })


if __name__ == "__main__":
    unittest.main()
