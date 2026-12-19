"""Stage 3: years-of-experience parsing, remote restrictions, stack credit and cross-company dedup."""
import json
import os
import tempfile
import unittest
import unittest.mock
from datetime import UTC, datetime

import _fixture_config  # noqa: F401  (must come before any pipeline import)

import job_search_pipeline.evaluate as ev
from job_search_pipeline.core.blocklist import (
    is_blocked,
    job_keys,
    load_role_blocklist,
    record_exported,
    select_new_matches,
)
from job_search_pipeline.rules import experience as experience_rules
from job_search_pipeline.rules import location as location_rules
from job_search_pipeline.rules import scoring as scoring_rules
from job_search_pipeline.rules import skills as skills_rules

FILLER = " We build accessible SaaS products with React and TypeScript for thousands of customers." * 12


class YearsOfExperienceTests(unittest.TestCase):
    def rejected(self, text):
        return experience_rules.high_yoe(text.lower()) is not None

    def test_a_range_counts_as_its_lower_bound(self):
        for text in ("5-8+ years of software engineering experience",
                     "6–10+ years of experience in full stack development.",
                     "5 to 15+ years of professional software development experience"):
            with self.subTest(text=text):
                self.assertFalse(self.rejected(text))
        self.assertTrue(self.rejected("8–12+ years of professional software development experience."))
        self.assertEqual(experience_rules.max_min_yoe("6–10+ years of experience in full stack development."), 6)

    def test_a_figure_for_another_level_is_ignored(self):
        self.assertFalse(self.rejected("5+ years of experience for senior engineer, 8+ years for staff engineer"))
        self.assertFalse(self.rejected("4+ years of professional experience (senior) or 9+ years (lead consultant)"))

    def test_soft_asks_are_not_minimums(self):
        self.assertFalse(self.rejected("5 or more years of experience (ideally 8+ years of experience) in "
                                       "full-stack engineering"))
        self.assertFalse(self.rejected("Requirements\n5+ years of experience with React.\n\n"
                                       "Nice to have\n10+ years of overall experience in development."))

    def test_plain_high_asks_still_reject(self):
        for text in ("8+ years of professional software engineering experience",
                     "minimum 10 years prior relevant experience",
                     "at least 9 years building web applications"):
            with self.subTest(text=text):
                self.assertTrue(self.rejected(text))
        self.assertFalse(self.rejected("7+ years of professional software engineering experience"))

    def test_secondary_skill_ceiling_still_applies(self):
        self.assertTrue(self.rejected("5+ years of experience building backend services in java"))
        self.assertFalse(self.rejected("5+ years of experience building react front-end applications"))


class RemoteRestrictionTests(unittest.TestCase):
    """Fixture candidate: home state CO, Mountain time."""

    def blocked(self, desc="A fully remote role.", **job):
        job = {"title": "Frontend Engineer", "location": "Remote", "ats": "Greenhouse", "remote": True,
               "description_full": desc, **job}
        return location_rules.jd_logistics_block(job)

    def test_remote_limited_to_another_state_in_title_or_feed_location(self):
        self.assertTrue(self.blocked(title="Full Stack Senior Software Engineer (Remote - CA)"))
        self.assertTrue(self.blocked(location="Remote - Texas"))
        self.assertTrue(self.blocked(title="Software Engineer, Remote in NC only"))

    def test_home_state_and_unrestricted_remote_pass(self):
        self.assertFalse(self.blocked(location="Remote - Colorado"))
        self.assertFalse(self.blocked(location="Remote - CA, CO, WA"))
        self.assertFalse(self.blocked(location="Remote, US"))
        self.assertFalse(self.blocked(title="Frontend Engineer (Remote)"))

    def test_jobspy_display_locations_are_not_restrictions(self):
        from job_search_pipeline.sources.linkedin_indeed import JOBSPY_SITE_LABELS
        for ats in JOBSPY_SITE_LABELS.values():
            with self.subTest(ats=ats):
                self.assertFalse(self.blocked(location="Remote (Austin, TX)", ats=ats, remote=False))
                self.assertFalse(self.blocked(location="Remote - TX", ats=ats, remote=False))
        self.assertTrue(self.blocked(location="Remote - TX", ats="Greenhouse", remote=False))

    def test_residency_wording_in_the_jd(self):
        self.assertTrue(self.blocked("Applicants must reside in MA, IN, or TX."))
        self.assertTrue(self.blocked("Candidates must be located in one of the following states: Texas, Florida"))
        self.assertFalse(self.blocked("Applicants must reside in MA, CO, or TX."))
        self.assertFalse(self.blocked("Candidates must reside in the United States."))
        self.assertFalse(self.blocked("You must be located in Texas or work remotely from anywhere in the US."))
        # Lower-case "in"/"or" are words, not Indiana and Oregon
        self.assertFalse(self.blocked("You must live in or near a major airport."))

    def test_time_zone_residency(self):
        self.assertTrue(self.blocked("You must be located in the Eastern or Central time zone."))
        self.assertTrue(self.blocked("Remote, restricted to Central or Eastern time."))
        self.assertFalse(self.blocked("You must be based in the Mountain or Pacific time zones."))
        self.assertFalse(self.blocked("We collaborate during Eastern time business hours."))

    def test_time_zone_abbreviations(self):
        self.assertTrue(self.blocked("Candidates must be located in the EST time zone."))
        self.assertTrue(self.blocked("This role is restricted to ET or CT."))
        self.assertTrue(self.blocked("You must be based in PST."))
        self.assertFalse(self.blocked("Must reside in PST or MST."))
        self.assertFalse(self.blocked("Must reside in the MST time zone."))

    def test_mt_and_ct_read_as_time_zones_when_listed_as_zones(self):
        # MT and CT are also Montana and Connecticut; zone context sends them to the time zone rule
        self.assertFalse(self.blocked("You must be based in CT, MT, or PT."))
        self.assertFalse(self.blocked("Must be located in CT time zone or MT time zone."))
        self.assertTrue(self.blocked("Must be located in CT time zone or ET time zone."))
        self.assertTrue(self.blocked("You must be based in CT or ET."))
        # Without zone context they are still states (and CT excludes the candidate either way)
        self.assertTrue(self.blocked("Applicants must reside in CT or NY."))
        self.assertTrue(self.blocked("Must be located in CT."))

    def test_working_hours_time_zone_is_not_residency(self):
        self.assertFalse(self.blocked("We are considering candidates from US and Canada only (EST time zone)."))
        self.assertFalse(self.blocked("You will work EST hours."))
        self.assertFalse(self.blocked("Must be located in the US and able to overlap with ET business hours."))
        self.assertFalse(self.blocked("Located in EST hours overlap is required."))
        # Lower-case words are not zone abbreviations
        self.assertFalse(self.blocked("Must be based in pt-BR locales."))

    def test_rules_are_off_without_a_configured_home(self):
        with unittest.mock.patch.object(location_rules, "_HOME_STATES", set()), \
                unittest.mock.patch.object(location_rules, "_HOME_TIMEZONES", set()):
            self.assertFalse(self.blocked("Applicants must reside in MA, IN, or TX.", location="Remote - Texas"))


def job(company, title, desc, **extra):
    return {"company": company, "title": title, "location": "Remote, US", "remote": True, "ats": "Greenhouse",
            "url": f"https://example.com/{company}/{title}".replace(" ", "-"),
            "description_ai": desc, "description_full": desc, "stack_detected": [], **extra}


class EmployerLocationTests(unittest.TestCase):
    """The location on the employer's own posting outranks the job board's label."""

    def rejected_by(self, location, employer):
        row = job("Acme", "Frontend Engineer", "Remote in the US. React and TypeScript. " * 10, ats="Indeed",
                  location=location, employer_location=employer)
        return (ev.evaluate_job_traced(row)[1] or {}).get("rejected_by")

    def test_a_posting_the_employer_lists_abroad_is_dropped(self):
        for location, employer in (("Remote? (unverified)", "Spain"),
                                   ("Remote? (unverified) (San Francisco, CA, USA)", "Remote, EMEA/LATAM"),
                                   ("Remote, USA", "Greece; Poland")):
            with self.subTest(employer=employer):
                self.assertEqual(self.rejected_by(location, employer), "location")

    def test_a_posting_also_open_in_the_us_is_kept(self):
        for employer in ("", "United States", "Remote, EMEA/LATAM/North America", "Remote, US/Europe",
                         "London; New York, NY", "Canada; San Francisco, CA"):
            with self.subTest(employer=employer):
                self.assertNotEqual(self.rejected_by("Remote, USA", employer), "location")


class OptionalRuleTests(unittest.TestCase):
    """The drop rules that are off until config.json sets them. The fixture config turns each one on, so these run
    the settings as they are read, through the same gates as a real posting."""
    # Long enough to be graded, and names none of the words the rules look for
    SHARED = "Fully remote in the US. Our SaaS payments product runs on JavaScript, Node, GraphQL, Python, SQL and AWS"
    BASE = f"{SHARED}, with React and TypeScript in front and an accessibility-first design system. " * 3
    NO_REACT = f"{SHARED}, with an accessibility-first design system. " * 3

    def rejection(self, text, title="Frontend Engineer", base=BASE):
        _, rejected = ev.evaluate_job_traced(job("Acme", title, f"{base}\n{text}"))
        return rejected or {}

    def check(self, rule, cases, **kwargs):
        for text, dropped in cases.items():
            with self.subTest(text=text):
                self.assertEqual(self.rejection(text, **kwargs).get("rejected_by"), rule if dropped else None)

    def test_the_base_postings_pass(self):
        self.assertEqual(self.rejection(""), {})
        self.assertEqual(self.rejection("", base=self.NO_REACT), {})

    def test_avoid_keywords_drop_only_an_outright_ask(self):
        self.check("avoid_keywords", {
            "You will maintain our WordPress sites.": True,
            "WordPress experience is a plus.": False,
            "Integrate partner SOAP services.": True,
            "Build REST or SOAP services.": False,  # offered beside REST
        })

    def test_a_trigger_skill_needs_one_of_its_companions(self):
        self.check("conditional_require_any", {"We write Kotlin.": True}, base=self.NO_REACT)
        self.check("conditional_require_any", {"We write Kotlin.": False})  # the base names React

    def test_specialty_rules_read_the_title_the_years_and_the_mentions(self):
        self.assertEqual(self.rejection("", title="Frontend Game Engineer")["rejected_by"], "specialty_reject_rules")
        self.check("specialty_reject_rules", {
            "3+ years with Unreal.": True,
            "Some of us use Unreal.": False,
            "Mainframe data, mainframe jobs, mainframe reports.": True,
            "Mainframe data, mainframe jobs.": False,  # min_mentions is 3
        })
        self.assertIn("rule 3", self.rejection("Mainframe, mainframe, mainframe.")["detail"])

    def test_an_off_center_role_is_dropped_by_statement_or_by_word_count(self):
        generic = {"title": "Software Engineer"}
        self.check("off_center_role_check", {
            "As a QA engineer you will write test plans.": True,
            "You will work with a QA engineer.": False,
            "Firmware and kernel work: firmware, kernel, firmware, kernel.": True,  # 6 against 3 of React
            "Firmware and kernel work: firmware, kernel, firmware.": False,         # 5 is under twice 3
        }, **generic)
        self.check("off_center_role_check", {"Firmware, kernel, firmware.": False}, base=self.NO_REACT, **generic)  # min 4
        self.check("off_center_role_check", {"Firmware, kernel, firmware, kernel.": True}, base=self.NO_REACT, **generic)
        # A title that names the target role outright is believed over the text
        self.check("off_center_role_check", {"As a QA engineer you will write test plans.": False})

    def test_years_at_senior_level_have_their_own_ceiling(self):
        self.check("max_senior_role_years", {
            "7 years of senior-level experience": True,  # under max_min_yoe, over max_senior_role_years
            "6 years of senior-level experience": False,
            "7 years of product experience": False,
        })

    def test_a_hard_ask_costs_points_unless_it_is_optional_or_the_posting_covers_every_level(self):
        def points(text, title="Frontend Engineer"):
            _, parts = ev.score_breakdown(job("Acme", title, f"{self.BASE}\n{text}"))
            return dict(parts).get("hard_ask_penalties: Figma prototyping", 0)
        self.assertEqual(points("You will prototype in Figma."), -12)
        self.assertEqual(points("Figma is a plus."), 0)
        self.assertEqual(points("You will prototype in Figma. We are hiring at all levels."), 0)
        self.assertEqual(points("You will prototype in Figma.", title="Frontend Engineer (Mid to Lead)"), 0)


class PrioritySignalTests(unittest.TestCase):
    """skills_and_scoring.priority_signals: enough of them send a role to the AI review under the keyword floor."""
    RES = [ev.re.compile(p, ev.re.IGNORECASE) for p in (r"a/b test(?:s|ing)?", r"\bfunnels?\b", r"sign[- ]?ups?\b")]
    # No skill the score counts, so it lands under secondary_floor
    GROWTH = "Fully remote in the US. Own A/B testing across our funnel and improve signup for members. " * 4

    def setUp(self):
        patcher = unittest.mock.patch.multiple(scoring_rules, PRIORITY_RES=self.RES, PRIORITY_MIN_HITS=3, PRIORITY_LABEL="Growth")
        patcher.start()
        self.addCleanup(patcher.stop)

    def evaluate(self, desc, title="Software Engineer, Patient Experience", **extra):
        return ev.evaluate_job_traced(job("Acme", title, desc, **extra))

    def test_enough_signals_pass_the_keyword_floor_and_name_what_matched(self):
        result, rejection = self.evaluate(self.GROWTH)
        self.assertIsNone(rejection)
        self.assertLess(result["score"], ev.SECONDARY_FLOOR)
        self.assertEqual(result["priority"], "Growth: a/b testing, funnel, signup")

    def test_one_signal_repeated_is_not_enough(self):
        _, rejection = self.evaluate("Fully remote in the US. We run A/B tests, A/B tests and more A/B tests. " * 5)
        self.assertEqual(rejection["rejected_by"], "secondary_floor")

    def test_every_other_rule_still_applies(self):
        cases = {"hard_exclude_skills": {"desc": self.GROWTH + " Required: production Rust experience."},
                 "seniority": {"desc": self.GROWTH, "title": "Staff Software Engineer"},
                 "location": {"desc": self.GROWTH, "location": "Berlin, Germany", "remote": False}}
        for rule, posting in cases.items():
            with self.subTest(rule=rule):
                self.assertEqual(self.evaluate(**posting)[1]["rejected_by"], rule)

    def test_off_by_default(self):
        with unittest.mock.patch.object(scoring_rules, "PRIORITY_RES", []):
            self.assertEqual(self.evaluate(self.GROWTH)[1]["rejected_by"], "secondary_floor")

    def test_the_flag_survives_merging_copies_of_a_role(self):
        copies = [{"company": "Acme", "title": "Engineer", "score": score, "url": url, "priority": priority}
                  for score, url, priority in ((60, "https://a/1", ""), (50, "https://a/2", "Growth: funnel"))]
        [best] = ev._dedupe_by_role(copies)
        self.assertEqual((best["score"], best["priority"]), (60, "Growth: funnel"))


class StackCreditTests(unittest.TestCase):
    def test_stack_list_cannot_add_skills_the_jd_does_not_name(self):
        desc = "Senior frontend role. You will use JavaScript, React and PostgreSQL daily." + FILLER
        honest, _ = ev.evaluate_job_traced(job("Acme", "Frontend Engineer", desc))
        inflated, _ = ev.evaluate_job_traced(job("Acme", "Frontend Engineer", desc,
                                                 stack_detected=["Java", "Sql", "Aws", "Javascript", "React"]))
        self.assertIsNotNone(honest)
        self.assertEqual(inflated["score"], honest["score"])


class KeywordWeightTests(unittest.TestCase):
    def score(self, desc, optional=()):
        return scoring_rules.keyword_score("software engineer", desc, desc, [], False, list(optional))[0]

    def test_core_strength_weights_override_the_flat_points(self):
        desc = "we use react and java."
        with unittest.mock.patch.object(scoring_rules, "CORE_STRENGTH_WEIGHTS", {}):
            flat = self.score(desc)
        with unittest.mock.patch.object(scoring_rules, "CORE_STRENGTH_WEIGHTS", {"react": 8, "java": 3}):
            self.assertEqual(self.score(desc), flat + (8 - 5) + (3 - 5))

    def test_grouped_synonyms_count_once_at_their_best_weight(self):
        desc = "we care about accessibility (wcag 2.2)."
        keywords = {"accessibility": 10, "wcag": 15}
        with unittest.mock.patch.object(scoring_rules, "FOCUS_KEYWORDS", keywords), \
                unittest.mock.patch.object(scoring_rules, "DOMAIN_SCORE_CAP", 100):
            with unittest.mock.patch.object(scoring_rules, "_FOCUS_GROUP_OF", {}):
                ungrouped = self.score(desc)
            with unittest.mock.patch.object(scoring_rules, "_FOCUS_GROUP_OF", {"accessibility": 0, "wcag": 0}):
                self.assertEqual(self.score(desc), ungrouped - 10)
                reasons = scoring_rules.keyword_score("software engineer", desc, desc, [], False, [])[1]
                self.assertEqual([r for r in reasons if r in ("Accessibility", "Wcag")], ["Accessibility"])

    def test_asking_for_the_most_years_allowed_costs_points(self):
        with unittest.mock.patch.object(scoring_rules, "TOP_YOE_PENALTY", 6):
            asks = {n: self.score(f"we use react. {n}+ years of experience.") for n in (experience_rules.MAX_MIN_YOE - 1, experience_rules.MAX_MIN_YOE)}
        self.assertEqual(asks[experience_rules.MAX_MIN_YOE - 1], self.score("we use react."))
        self.assertEqual(asks[experience_rules.MAX_MIN_YOE], self.score("we use react.") - 6)

    def test_optional_excluded_skills_are_penalized_per_skill_up_to_the_cap(self):
        desc = "we use react."
        base = self.score(desc)
        self.assertEqual(self.score(desc, ["rust"]), base - 5)
        self.assertEqual(self.score(desc, ["rust", "rust", "golang"]), base - 10)
        self.assertEqual(self.score(desc, ["rust", "golang", "c++", "ruby"]), base - scoring_rules.SOFT_SKILL_PENALTY_CAP)


class AlternativeMentionTests(unittest.TestCase):
    def test_aliases_fold_into_the_longer_name(self):
        self.assertEqual(skills_rules.distinct_skills(["ruby", "ruby on rails", "c#", ".net", "asp.net", "ruby"]),
                         ["ruby on rails", "c#", "asp.net"])

    def test_a_framework_listed_beside_react_is_not_penalized(self):
        with unittest.mock.patch.object(scoring_rules, "PENALIZED_KEYWORDS", {"vue": 5}):
            for text in ("proficient with react, vue, angular or similar.",
                         "at least one modern framework (react, vue, angular, etc)"):
                with self.subTest(text=text):
                    self.assertFalse(skills_rules.penalized_mention("vue", [], text))
            self.assertTrue(skills_rules.penalized_mention("vue", [], "our app is built in vue 3 with pinia."))

    def test_desire_to_learn_is_a_soft_ask(self):
        self.assertEqual(list(skills_rules.excluded_skill_mentions("* experience in or desire to learn rust\n")),
                         [("rust", True)])


class DedupTests(unittest.TestCase):
    JD = "Build and maintain claims software with Java, React and TypeScript for EMS agencies." + FILLER

    def entry(self, company, title, score=70, url=None, desc=None):
        j = job(company, title, desc or self.JD)
        return {"company": company, "title": title, "score": score, "url": url or j["url"],
                "posted": "2026-01-02", "jd_key": ev.jd_key(j)}

    def test_a_companys_own_capitals_are_kept_and_a_slug_gets_some(self):
        from job_search_pipeline.core.blocklist import display_company
        for name, want in {"CoreWeave": "CoreWeave", "onX": "onX", "AECOM": "AECOM", "zetaglobal": "Zetaglobal",
                           "pearl health": "Pearl Health", "mcdonald's": "Mcdonald's", " ": "Unknown",
                           None: "Unknown"}.items():
            with self.subTest(name=name):
                self.assertEqual(display_company(name), want)
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "enriched.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump([job("CoreWeave", "Frontend Engineer", self.JD, first_seen=datetime.now(UTC).isoformat())], f)
            [entry] = ev.evaluate_jobs(path)["top_matches"]
        self.assertEqual(entry["company"], "CoreWeave")

    def test_same_jd_and_title_under_another_company_name_is_one_role(self):
        out = ev._dedupe_by_role([
            self.entry("Digitech", "Java Developer - Digitech - Remote", 70, "https://www.linkedin.com/jobs/view/1"),
            self.entry("Sarnova HC, LLC", "Java Developer - Digitech - Remote", 65, "https://jobs.example.com/1923"),
        ])
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0]["score"], 70)
        self.assertEqual(out[0]["url"], "https://jobs.example.com/1923")  # the direct posting wins the link
        self.assertIn("sarnovahc|javadeveloperdigitech", out[0]["dup_keys"])

    def test_title_with_a_trailing_tag_matches(self):
        out = ev._dedupe_by_role([self.entry("Brave", "Web3 Core Engineer"),
                                  self.entry("Brave Browser Co", "Web3 Core Engineer New")])
        self.assertEqual(len(out), 1)

    def test_different_roles_sharing_boilerplate_stay_separate(self):
        out = ev._dedupe_by_role([self.entry("Initech", "React Developer"), self.entry("Initech", "Angular Developer"),
                                  self.entry("Initech", "Senior React Developer")])
        self.assertEqual(len(out), 3)

    def test_same_title_with_different_jd_stays_separate(self):
        other = "Own our payments checkout in React and TypeScript, working with design on accessibility." + FILLER
        out = ev._dedupe_by_role([self.entry("Acme", "Frontend Engineer"),
                                  self.entry("Globex Corp", "Frontend Engineer", desc=other)])
        self.assertEqual(len(out), 2)

    def test_short_jd_has_no_key(self):
        self.assertEqual(ev.jd_key({"title": "Frontend Engineer", "description_full": "Too short."}), "")

    def test_synced_role_blocks_its_repost_under_another_company_name(self):
        first = self.entry("Digitech", "Java Developer", 90)
        repost = self.entry("Sarnova HC, LLC", "Java Developer", 90)
        self.assertEqual(select_new_matches([first, repost], 80, verbose=False), [first])
        record_exported([first])
        self.assertTrue(is_blocked(repost, set(), load_role_blocklist()))
        self.assertEqual(select_new_matches([repost], 80, verbose=False), [])
        self.assertIn(first["jd_key"], job_keys(first))


class TermRegexTests(unittest.TestCase):
    def test_a_term_of_several_words_matches_any_joining_and_the_plural(self):
        from job_search_pipeline.core.config import term_regex
        for term, text in (("root cause analysis", "led root-cause analysis"), ("stage-gate", "a stage gate process"),
                           ("stage gate", "stagegate reviews"), ("medical device", "class iii medical devices"),
                           ("six sigma", "lean six-sigma black belt"), ("design control", "design controls")):
            self.assertTrue(term_regex(term).search(text), (term, text))
        for term, text in (("react", "the team reacts"), ("go", "it goes"), ("medical device", "medical devicex"),
                           ("java", "javascript")):
            self.assertFalse(term_regex(term).search(text), (term, text))

    def test_focus_keywords_do_not_weaken_whole_term_matching(self):
        self.assertFalse(skills_rules._has("java", "javascript engineer"))
        self.assertTrue(skills_rules._has("java", "java engineer"))
        self.assertTrue(skills_rules.has_focus("design system", "design systematically"))
        self.assertFalse(skills_rules._has("design system", "design systematically"))


if __name__ == "__main__":
    unittest.main()
