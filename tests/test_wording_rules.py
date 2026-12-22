"""Stage 3 wording rules: phrasings that once dropped a good posting, next to the real asks that must still drop."""
import re
import unittest
from unittest.mock import patch

import _fixture_config  # noqa: F401  (must come before any pipeline import)

from job_search_pipeline.core.config import term_regex
from job_search_pipeline.rules import experience as experience_rules
from job_search_pipeline.rules import location as location_rules
from job_search_pipeline.rules import requirements as requirements_rules
from job_search_pipeline.rules import skills as skills_rules


class WordingTests(unittest.TestCase):
    def check(self, fn, cases):
        for text, hit in cases.items():
            with self.subTest(text=text):
                self.assertEqual(bool(fn(text)), hit)

    def test_clearance_boilerplate_is_not_an_ask(self):
        with patch.object(requirements_rules, "_REJECT_CLEARANCE", True), patch.object(requirements_rules, "_CLEARANCE_OBTAINABLE_OK", False):
            self.check(requirements_rules._clearance_hit, {
                "know your rights; employee polygraph protection act (eppa) poster": False,
                "**security clearance type:**\n\nnone/not required\n": False,
                "security clearance status:\nnot required": False,
                "**security clearance requirement:**\n\nnone": False,
                "active ts/sci with polygraph": True,
                "security clearance required: secret": True,
                "security clearance level:\npublic trust or higher": True,
                "security clearance\nno phone calls please": True,
                "security clearance is not required.": False,
                "a security clearance is not needed for this role": False,
                "security clearance is not required to apply, but you must hold one within 90 days": True,
                "security clearance is required, a degree is not required": True,
            })

    def test_written_ranges_count_from_the_bottom(self):
        with patch.object(experience_rules, "MAX_MIN_YOE", 7):
            self.check(experience_rules.high_yoe, {
                "three to eight years of engineering experience": False,
                "five to ten years of experience": False,
                "3 to 8 years of experience": False,
                "eight to twelve years of experience": True,
                "5-7 years of relevant experience required, 8 years of relevant experience in lieu of degree": False,
                "8 years of relevant experience; certification in lieu of degree": True,
                "8+ years of experience": True,
                "you will join a team of five\n- 8+ years of software engineering experience": True,
            })

    def test_secondary_years_are_judged_by_the_whole_ask(self):
        with patch.object(experience_rules, "MAX_MIN_YOE", 7), patch.object(experience_rules, "MAX_MIN_SECONDARY_YOE", 2), \
                patch.object(experience_rules, "_SECONDARY_YOE_CONTEXT_RE", re.compile("backend")), \
                patch.object(experience_rules, "_PRIMARY_YOE_CONTEXT_RE", re.compile("web applications?|full-stack")):
            self.check(experience_rules.high_yoe, {
                "5+ years building production web applications, with deep experience in a typed node backend": False,
                "5+ years as a full-stack engineer, with some backend work": False,
                "5+ years of backend experience": True,
                "5+ years as a backend engineer": True,
                "2+ years as a backend engineer": False,
                "5+ years of professional software experience\nbackend services in java": False,
            })
            self.assertEqual(experience_rules.high_yoe("5+ years as a backend engineer")[1],
                             '"5+ years as a backend engineer": 5 years > max 2')

    def test_the_companys_own_history_is_not_an_ask(self):
        with patch.object(experience_rules, "MAX_MIN_YOE", 7):
            self.check(experience_rules.high_yoe, {
                "for over 20 years, our experience has shaped the industry": False,
                "our 15 years of experience serving clinics": False,
                "you have over 10 years of experience": True,
                "we have served clinics for more than 10 years and our experience shows": False,
                "acme has helped clinics for over 20 years with its experience in billing": False,
                "you have written software for more than 10 years and have experience leading teams": True,
                "for more than 10 years you have built software, with experience leading teams": True,
                "worked in software for over 10 years, with experience leading teams": True,
                "you have shipped software over the past 10 years, with experience leading teams": True,
            })

    def test_one_language_from_a_list_is_not_a_required_skill(self):
        skill = "ruby"
        with patch.object(skills_rules, "HARD_EXCLUDE_SKILLS", [skill]), patch.dict(skills_rules._TERM_RES, {skill: term_regex(skill)}), \
                patch.object(skills_rules, "_ACCEPTED_LANG_RE", term_regex("typescript")):
            def required(text):
                return [s for s, optional in skills_rules.excluded_skill_mentions(text) if not optional]
            self.check(required, {
                "fluent in at least one programming language, such as ruby, java, and typescript.": False,
                "strong ruby and typescript": True,
                "proficient in one backend language like ruby or typescript": False,
                "own any feature you'd like. must know ruby and typescript.": True,
                "own any feature you'd like, must know ruby and typescript.": True,
                "know one framework such as rails, must know ruby and typescript": True,
                "ruby and typescript, plus any cloud such as aws": True,
                "knowledge of modern languages (e.g. java, ruby, typescript)": False,
                "our stack includes:\n\nruby, postgresql\n\nwe don't require you to have experience in our stack to apply.": False,
                "our system is ruby-heavy. previous ruby experience is not required, but you should learn quickly": False,
                "many engineers switched from other languages like swift and ruby": False,
                "desire to work with the following technologies: node, ruby, react": False,
                "ruby is required. a degree is not required": True,
                "java/ruby reading proficiency \u2014 helpful, not required": False,
                "experience with ruby and postgres (our core stack), or the ability to ramp up on them fast.": False,
                "must know ruby; elixir is helpful, not required": True,
                "must know ruby, elixir helpful but not required": True,
                "expert in ruby and the ability to learn quickly": True,
                "expert in ruby.\njava, or the ability to learn it": True,
                "own ruby services. previous java experience is not required": True,
                "desire to work with customers.\nexpert in ruby": True,
                "experience with one large system. you write ruby and typescript": True,
            })

    def test_perks_and_preferences_are_not_onsite_rules(self):
        self.check(lambda t: location_rules._onsite_passage(t, (location_rules._JD_HARD_ONSITE_RE, location_rules._JD_SOFT_ONSITE_RE)), {
            "Daily lunch, snacks & coffee (in-office only)": False,
            "Commuter benefits (in-office only)": False,
            "This role is remote, but preference is for a hybrid arrangement out of Austin": False,
            "This is an in-office only position": True,
            "We offer lunch. The role is in-office only.": True,
            "We prefer a hybrid arrangement in Austin": True,
            "Full-time W2 role with benefits (fully onsite in Dallas)": True,
            "Senior Engineer, Fitness (Hybrid role)": True,
            "Relocation benefits (must relocate to Austin)": True,
        })

    def test_a_language_that_is_a_plus_is_not_required(self):
        with patch.object(requirements_rules, "_REJECT_FOREIGN_LANG", True):
            self.check(lambda t: requirements_rules._language_hit(t, ""), {
                "bilingual spanish is a plus": False,
                "nice to have:\n- fluent in german": False,
                "- fluent in german\n- react experience is a plus": True,
                "spanish fluency required": True,
                "fluent spanish required, salesforce experience preferred": True,
                "fluent spanish required and salesforce experience preferred": True,
                "- bachelor's degree preferred\n- fluent in german": True,
                "bachelor's degree preferred\nfluent in german": True,
                "nice to have:\n- react\nrequired skills:\n- fluent in german": True,
                "preferred qualifications\nfluent in german": False,
                "fluency in spanish, french, or german is a plus": False,
                "fluent in german, a plus": False,
                "ideally, fluent in german": False,
                "spanish fluency preferred but not required": False,
            })


if __name__ == "__main__":
    unittest.main()
