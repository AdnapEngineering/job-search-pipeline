"""Regression cases for the location, title, company, dedup-key and clearance rules.

They run against tests/fixtures/search_config.json (a made-up Denver-metro frontend/full-stack search), so they
hold whatever the real config.json says. Each case is the phrasing of a posting a rule once got wrong;
add one whenever a rule changes.
"""
import json
import os
import subprocess
import sys
import tempfile
import unittest
import unittest.mock
from datetime import UTC, datetime, timedelta

import _fixture_config  # noqa: F401  (must come before any pipeline import)

import job_search_pipeline.evaluate as ev
import job_search_pipeline.sources.filter as ff
from job_search_pipeline.commands.calibrate import reload_rules
from job_search_pipeline.core import pay
from job_search_pipeline.core.blocklist import canon_company, role_key
from job_search_pipeline.core.defaults import DEFAULTS
from job_search_pipeline.core.env import ROOT_DIR
from job_search_pipeline.rules import location as location_rules
from job_search_pipeline.rules import requirements as requirements_rules


def logistics(desc, loc="Remote? (unverified)", ats="Linkedin", remote=False, title="Software Engineer"):
    """True when the job is dropped before the AI review for its work-arrangement wording."""
    return logistics_with(ev, desc, loc, ats, remote, title)


def logistics_with(module, desc, loc="Remote? (unverified)", ats="Linkedin", remote=False, title="Software Engineer"):
    job = {"title": title, "location": loc, "ats": ats, "remote": remote, "description_full": desc}
    return bool(module.jd_logistics_block(job))


class LocationTests(unittest.TestCase):
    def test_local_metro_is_word_bounded_and_state_aware(self):
        cases = {
            "Denver, Colorado": True, "Aurora, CO": True, "Jefferson County, CO": True, "Golden, CO, US": True,
            "Boulder, CO": True, "Colorado": True, "Colorado, United States of America": True,
            # Other towns in the state, same-named places elsewhere, and street names are not the metro
            "Pueblo, CO": False, "Grand Junction, CO": False, "Mesa County, CO": False,
            "Aurora, IL": False, "Westminster, CA": False, "Golden Valley, MN": False,
            "AZ, Phoenix, 2501 W. Golden Rd.": False, "Jefferson County, AL": False,
        }
        for loc, want in cases.items():
            with self.subTest(loc=loc):
                self.assertEqual(ff.is_local_metro(loc), want)

    def test_feed_location_filter(self):
        cases = {"DUNDEE, GBR": False, "Remote - Colorado": True, "Vancouver, BC": False, "Remote, US": True}
        for loc, want in cases.items():
            with self.subTest(loc=loc):
                self.assertEqual(ff.is_valid_location(loc), want)

    def test_a_location_of_just_the_home_country_is_left_to_the_posting(self):
        for loc in ("United States", "US", "U.S.A.", "United States of America", "US; USA"):
            with self.subTest(loc=loc):
                self.assertTrue(ff.is_valid_location(loc))
        for loc in ("New York, United States", "Canada", "United States; Canada", "Houston, US"):
            with self.subTest(loc=loc):
                self.assertFalse(ff.names_only_home_country(loc))
                self.assertFalse(ff.is_valid_location(loc))
        with unittest.mock.patch.object(ff, "ALLOW_REMOTE", False):
            self.assertFalse(ff.is_valid_location("United States"))

    def test_a_country_only_role_needs_the_posting_to_say_remote(self):
        jd = "Build product features in React and TypeScript with a small team, from design to launch. " * 4
        job = {"title": "Senior Frontend Engineer", "company": "Acme", "location": "United States", "url": "https://x.co/1"}
        def rejected_by(text, **extra):
            _, rejection = ev.evaluate_job_traced({**job, **extra, "description_ai": text, "description_full": text})
            return (rejection or {}).get("rejected_by")
        self.assertEqual(rejected_by(jd), "jd_location")
        self.assertNotIn(rejected_by(jd + "\n\nWorkplace: Remote"), ("jd_location", "location"))
        self.assertNotIn(rejected_by(jd + "This role is fully remote."), ("jd_location", "location"))
        # The employer's own workplace type outranks a passing mention of remote work
        self.assertEqual(rejected_by(jd + "We are a remote-first company.\n\nWorkplace: Hybrid"), "jd_location")
        # ... and a passing mention of hybrid work, but not a foreign-only restriction
        hybrid = jd + "Teams near our offices enjoy a hybrid work environment."
        self.assertNotIn(rejected_by(hybrid + "\n\nWorkplace: Remote"), ("jd_location", "location"))
        self.assertEqual(rejected_by(hybrid), "jd_location")
        self.assertEqual(rejected_by(jd + "You must be based in Canada.\n\nWorkplace: Remote"), "jd_location")

    def test_the_workplace_line_does_not_change_the_jd_key(self):
        jd = "Build product features in React and TypeScript with a small team, from design to launch. " * 8
        job = {"title": "Senior Frontend Engineer", "description_full": jd}
        self.assertTrue(ev.jd_key(job))
        self.assertEqual(ev.jd_key({**job, "description_full": jd + "\n\nWorkplace: Remote"}), ev.jd_key(job))


    def test_us_remote_spellings_the_posting_uses(self):
        for jd in ("This position is open to U.S. remote work. Team members near the office follow a hybrid schedule.",
                   "Local team members follow a hybrid schedule.\n\n#LI-Remote\n", "Telework available from EST or CST.",
                   "This is a full-time telework position."):
            with self.subTest(jd=jd):
                self.assertTrue(location_rules.jd_location_ok(jd))
        for jd in ("Potential for Telework:\nOn-Site", "Telework\n\nNo", "We are a remote-first team.\n#LI-Hybrid", "#LI-Onsite #LI-AB1",
                   "Must be based in Canada.\n#LI-Remote"):
            with self.subTest(jd=jd):
                self.assertFalse(location_rules.jd_location_ok(jd))

    def test_home_based_and_any_location_count_as_remote(self):
        for loc in ("United States of America - Home based", "Any location, United States", "Arizona - Home Teleworkers",
                    "Work from Home, United States", "Remote (North America & Europe)"):
            with self.subTest(loc=loc):
                self.assertTrue(ff.is_valid_location(loc))
                self.assertEqual(location_rules.location_reject_reason({}, "engineer", loc.lower()), "")
        for loc in ("Any location, Canada", "Home based - India", "Anywhere in Latin America", "North America",
                    "Global Services - Bengaluru (Remote)"):
            with self.subTest(loc=loc):
                self.assertFalse(ff.is_valid_location(loc))

    def test_a_url_path_that_names_a_foreign_city_is_abroad(self):
        for path, abroad in {
            "/hiring/job/IN---Bengaluru---Office/Senior-Engineer_R1": True,
            "/careers/job/Chennai-Tamil-Nadu/Engineer": True,
            "/careers/job/Remote-Canada/Engineer": True,
            "/careers/job/Dublin-OH/Engineer": False,
            "/careers/job/OH---Dublin/Engineer": False,
            "/careers/job/Paris-Texas/Engineer": False,
            "/careers/job/US-Remote/Engineer": False,
            "/careers/123": False,
        }.items():
            with self.subTest(path=path):
                self.assertEqual(ff.url_path_abroad(path), abroad)

    def test_a_remote_role_based_in_a_foreign_city_is_abroad(self):
        for loc in ("IND - Hyderabad - Remote", "Warsaw, Remote", "Remote (European Economic Area)", "Taipei City - remote first in Taiwan"):
            with self.subTest(loc=loc):
                self.assertFalse(ff.is_valid_location(loc, remote_flag=True))
                self.assertTrue(location_rules.location_reject_reason({"remote": True}, "engineer", loc.lower()))
        for loc in ("Dublin, OH or Remote", "San Francisco, Paris, or Remote", "Boston or Remote", "Remote - Berlin or US"):
            with self.subTest(loc=loc):
                self.assertTrue(ff.is_valid_location(loc))
                self.assertEqual(location_rules.location_reject_reason({}, "engineer", loc.lower()), "")

    def test_a_country_in_title_brackets_outranks_a_job_boards_remote_label(self):
        reason = location_rules.location_reject_reason
        self.assertTrue(reason({"ats": "Indeed"}, "fbs (mexico) - front-end developer", "remote, usa"))
        self.assertEqual(reason({"ats": "Indeed"}, "engineer (us or canada)", "remote, usa"), "")
        self.assertEqual(reason({"ats": "Indeed"}, "engineer, canada payments", "remote, usa"), "")
        self.assertEqual(reason({"ats": "Greenhouse"}, "engineer (canada)", "remote - us; canada"), "")

    def test_restrictions_stated_in_the_posting(self):
        for jd, hit in {
            "We're open to remote applicants who reside in one of the following states: Alabama, Iowa, and Texas.": True,
            "We're open to remote applicants who reside in one of the following states: Colorado, Iowa, and Texas.": False,
            "For applicants who reside in California or New York, the pay range is $150k.": False,
            "We are not open to applicants who reside in California or New York.": False,
            "For this role, you can be within the ET time zone as long as we have a work location.": True,
            "You can be within the MT time zone.": False,
            "You should be within 3 hours of ET.": False,
        }.items():
            with self.subTest(jd=jd):
                self.assertEqual(bool(location_rules.remote_restriction({}, jd)), hit)
        for jd, hit in {
            "THIS OPENING IS AVAILABLE FOR CANDIDATES IN LATIN AMERICA, NOT LIMITED TO ONLY MEXICO.": True,
            "Candidates must be based in one of our talent hub countries (UK, Spain, Kenya and Ghana).": True,
            "This role is open to candidates in Canada and the United States.": False,
            "Candidates must be based in one of our hub countries (UK, Spain, US).": False,
            "We are unable to consider this open to candidates in Canada.": False,
        }.items():
            with self.subTest(jd=jd):
                self.assertEqual(bool(location_rules.foreign_remote_match(jd)), hit)

    def test_a_foreign_place_listed_beside_the_home_country_is_not_a_restriction(self):
        for jd, hit in {
            "A strong preference for candidates based in Mexico or the United States because of time-zone overlap.": False,
            "Candidates must be located in Canada, Mexico, or the US.": False,
            "You can be based in the US, Canada or Kenya.": False,
            "Remote within Canada/USA.": False,
            "Candidates based in Mexico or the U.S. are welcome.": False,
            "We are a US company hiring engineers based in Mexico.": True,
            "Candidates based in Mexico, US hours required.": True,
            "Must be based in Mexico and support US-based clients.": True,
            "Must be based in Mexico, with travel to the US.": True,
            "Must be based in Mexico or Canada. Join us!": True,
        }.items():
            with self.subTest(jd=jd):
                self.assertEqual(bool(location_rules.foreign_remote_match(jd)), hit)

    def test_a_privacy_notice_is_not_a_residency_rule(self):
        notice = ("If you are located in the European Economic Area, the United Kingdom, or another jurisdiction with "
                  "applicable data protection laws, you have the right to access or correct your personal data.")
        job = {"location": "Remote - USA", "remote": True, "ats": "Jobicy"}
        for text in (notice, "If you are located in the EU or UK visit our privacy policy."):
            with self.subTest(text=text[:60]):
                self.assertEqual(location_rules.jd_logistics_block({**job, "description_full": "Fully remote.\n" + text}), "")
        for rule in ("You must be based in the United Kingdom.\n", "You must be based in the United Kingdom. "):
            self.assertEqual(location_rules.jd_logistics_block({**job, "description_full": rule + notice}),
                             "based in the United Kingdom")


class SalaryTests(unittest.TestCase):
    def test_only_the_postings_own_band_is_held_to_the_floor(self):
        with unittest.mock.patch.object(ff, "MIN_SALARY", 150000.0):
            # The feed's title-wide market estimate, the same for every company
            self.assertTrue(ff.is_valid_salary({"salary": {"p25": 105997, "median": 116709, "p75": 122374, "n": 352}}))
            self.assertTrue(ff.is_valid_salary({"salary": None}))
            self.assertTrue(ff.is_valid_salary({"salary": {"min": 120000, "max": 160000}}))
            self.assertFalse(ff.is_valid_salary({"salary": {"min": 100000, "max": 140000}}))
            self.assertTrue(ff.is_valid_salary({"salary": {"min": 100000}}))

    def test_the_pay_taper_lowers_the_floor_to_where_it_starts(self):
        def kept(top):
            return ff.is_valid_salary({"salary": {"max": top}})
        with unittest.mock.patch.object(ff, "MIN_SALARY", 120000.0):
            with unittest.mock.patch.object(ff, "PAY_FLOOR_TAPER_FROM", 80000.0):
                self.assertEqual([kept(t) for t in (79999, 80000, 118000, 120000)], [False, True, True, True])
            # Off, or not below min_salary: the review ignores it too
            for taper_from in (0.0, 120000.0, 150000.0):
                with self.subTest(taper_from=taper_from), \
                        unittest.mock.patch.object(ff, "PAY_FLOOR_TAPER_FROM", taper_from):
                    self.assertEqual([kept(t) for t in (118000, 120000)], [False, True])

    def test_listed_pay_caps_the_keyword_score_whether_or_not_a_review_runs(self):
        jd = ("Build accessible payments SaaS with React, TypeScript, GraphQL, Node.js, SQL and AWS on our design "
              "system. Fully remote in the US. ") * 8
        posting = {"title": "Senior Frontend Engineer", "company": "Acme", "location": "Remote - US", "remote": True,
                   "url": "https://jobs.lever.co/acme/1", "description_full": jd, "description_ai": jd}
        with unittest.mock.patch.object(pay, "MIN_SALARY", 120000.0), \
                unittest.mock.patch.object(pay, "PAY_FLOOR_TAPER_FROM", 80000.0), \
                unittest.mock.patch.object(pay, "BLOCKER_CAP", 30):
            full = ev.evaluate_job_traced(posting)[0]["score"]
            self.assertGreater(full, 65)
            for salary, score in ((None, full), ({"min": 90000}, full), ({"min": 110000, "max": 130000}, full),
                                  ({"min": 90000, "max": 100000}, 65)):
                with self.subTest(salary=salary):
                    parts = []
                    result, _ = ev.evaluate_job_traced({**posting, "salary": salary}, breakdown=parts)
                    self.assertEqual(result["score"], score)
                    if score < full:  # --explain adds the parts up
                        self.assertEqual(sum(points for _, points in parts), score)
            result, rejection = ev.evaluate_job_traced({**posting, "salary": {"min": 70000, "max": 85000}})
            self.assertIsNone(result)
            self.assertEqual(rejection["rejected_by"], "secondary_floor")

    def test_the_taper_is_read_from_the_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "config.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump({"compensation": {"min_salary": 120000, "pay_floor_taper_from": 80000}}, f)
            code = ("from job_search_pipeline.sources.filter import is_valid_salary as ok; "
                    "print([ok({'salary': {'max': top}}) for top in (79999, 118000)])")
            result = subprocess.run([sys.executable, "-c", code], cwd=ROOT_DIR, capture_output=True, text=True, check=True,
                                    env={**os.environ, "JOB_PIPELINE_CONFIG": path})
        self.assertEqual(result.stdout.strip(), "[False, True]")

    def test_a_salary_that_is_not_a_band_is_unstated(self):
        # Such a row is saved while min_salary is 0; raising the floor then crashed every fetch at the merge
        saved = {"title": "Frontend Engineer", "company": "Acme", "url": "https://jobs.lever.co/acme/1",
                 "first_seen": "2999-01-01T00:00:00+00:00", "salary": "100k"}
        with unittest.mock.patch.object(ff, "MIN_SALARY", 150000.0), \
                unittest.mock.patch.object(ff, "load_json", return_value=[saved]), unittest.mock.patch("sys.stdout"):
            self.assertEqual(ff.merge_with_existing([], {}, set()), [saved])


class WindowTests(unittest.TestCase):
    """A first search looks back 30 days; its postings must outlast the narrower window of the runs after it."""

    def posting(self, n, days_ago, **extra):
        first_seen = (datetime.now(UTC) - timedelta(days=days_ago)).isoformat()
        return {"title": "Frontend Engineer", "company": "Acme", "url": f"https://jobs.lever.co/acme/{n}",
                "first_seen": first_seen, **extra}

    def merge(self, fresh, saved, lookback):
        with unittest.mock.patch.object(ff, "LOOKBACK_DAYS", lookback), \
                unittest.mock.patch.object(ff, "load_json", return_value=saved), unittest.mock.patch("sys.stdout"):
            return ff.merge_with_existing(fresh, {}, set())

    def test_rows_from_a_wider_search_outlast_the_configured_window(self):
        wide, narrow = self.posting(1, 10, lookback_days=30), self.posting(2, 10)
        self.assertEqual([j["url"] for j in self.merge([], [wide, narrow], 3)], [wide["url"]])
        self.assertTrue(ff.is_current(wide))
        self.assertFalse(ff.is_current(self.posting(3, 40, lookback_days=30)))

    def test_fetched_rows_record_their_window_and_a_wider_search_widens_a_saved_one(self):
        saved = self.posting(1, 1, lookback_days=3)
        merged = self.merge([self.posting(1, 1), self.posting(2, 1)], [saved], 30)
        self.assertEqual([j["lookback_days"] for j in merged], [30, 30])


class TitleTests(unittest.TestCase):
    def test_title_filter(self):
        cases = {
            "Senior Frontend Engineer": True,
            "Sr. Software Engineer, UI Developer Tooling (Hybrid, New York)": False,
            "Software Engineer (Remote/Hybrid)": True,
            "Full Stack Developer – NetSuite": False,
            "Front End/Salesforce Developer": False,
            "BI Tableau Developer": False,
            "Geotechnical Engineer   Spring 2027 Graduates": False,
            "Software Engineer II (Backend)": False,
            "Product Engineer, Identity": True,   # a strong title overrides a soft role exclusion
            "Full Stack Java Developer (C2C)": False,
        }
        for title, want in cases.items():
            with self.subTest(title=title):
                self.assertEqual(ff.is_valid_title(title), want)

    def test_soft_exclusions_need_not_be_listed_twice(self):
        # \\blead\\b is only in soft_exclude_role_patterns in the fixture
        self.assertFalse(ff.is_valid_title("Lead Software Engineer"))
        self.assertTrue(ff.is_valid_title("Lead Frontend Engineer"))  # strong title
        self.assertFalse(ff.is_valid_title("Security Engineer"))
        self.assertTrue(ff.is_valid_title("Frontend Security Engineer"))
        self.assertFalse(ff.is_valid_title("Senior Frontend DevOps Engineer"))  # a hard exclusion ignores strong titles


class WorkArrangementTests(unittest.TestCase):
    def test_jd_work_arrangement_wording(self):
        cases = [
            ("This role requires you to be onsite. Remote and/or hybrid work will not be considered", True),
            ("Work Location: Hybrid remote in Texas City, TX", True),
            ("Work Location: Hybrid remote in Denver, CO 80202", False),
            ("Work Location: Remote", False),
            ("LOCATION: Bucharest, Romania TYPE OF CONTRACT: Permanent", True),
            ("Location: Remote (US or Canada)", False),
            ("Our office locations: Dublin, Paris and San Francisco. This role is Remote - US.", False),
            ("Hybrid office arrangement in the South Jordan, Utah office location.", True),
            ("You will work in the office 3 days per week in Austin.", True),
            ("candidates must live within approximately a 70-mile radius of our office", True),
            ("Candidates must reside within the United States. We are remote first.", False),
            ("whether they are working on-site, in a hybrid model, or fully remotely.", False),
            ("This role is 100% onsite in Hawthorne, CA.", True),
            ("you are welcome to drop by, though it is entirely optional and not a hybrid requirement.", False),
            ("Location: Durham, NC (Hybrid \u2013 2 Weeks Onsite / 2 Weeks Remote)", True),
            ("Location: Hybrid \u2013 Washington, DC Metro Area - 2 days onsite per week.", True),
            ("Location: Onsite; Lanham, Maryland", True),
            ("Location: Remote (US) or hybrid in our NYC office", False),
            ("Location: Remote or Hybrid", False),
            ("Location: Hybrid in Denver, CO", False),  # hybrid in the home metro is fine
            ("### Location On-site, five days per week in New York, New York.", True),
            ("We're remote-first, with the opportunity to work anywhere in Australia.", True),
            (("Build interfaces for US-based clients. You'll work 100% remotely from LATAM, collaborating closely "
              "with design and backend teams."), True),
            ("This is a remote role open to candidates based in Manitoba.", True),
            (("We are unable to consider applications from candidates based in France, Italy, or Germany. "
              "Join a remote-first, global team."), False),
        ]
        for desc, want in cases:
            with self.subTest(desc=desc[:60]):
                self.assertEqual(logistics(desc), want)

    def reload_with_location(self, location):
        """The rules rebuilt from `location` (restored afterwards by addCleanup)."""
        self.addCleanup(reload_rules)
        with unittest.mock.patch.dict(ff._LOC_CFG, {**DEFAULTS["location"], **location}, clear=True):
            reload_rules()

    def test_foreign_lists_follow_the_config(self):
        """A candidate outside the US replaces the US-default foreign lists in config.json."""
        canada = {"allowed_country_pattern": r"\b(canada)\b", "foreign_places": ["united states", "usa"],
                  "foreign_cities": ["seattle"]}
        self.reload_with_location(canada)
        self.assertTrue(location_rules.location_reject_reason({"remote": True}, "developer", "united states (remote)"))
        self.assertFalse(location_rules.location_reject_reason({"remote": True}, "developer", "manitoba (remote)"))
        self.assertIsNotNone(location_rules.foreign_remote_match("This role is remote within the United States."))
        self.assertIsNone(location_rules.foreign_remote_match("Open to candidates based in Manitoba."))
        self.assertTrue(logistics_with(ev, "Location: Seattle, WA"))

    def test_foreign_country_in_feed_location_or_title(self):
        def rejected(loc, title="senior full stack engineer"):
            return bool(location_rules.location_reject_reason({"remote": True}, title, loc))
        self.assertTrue(rejected("sweden (remote)"))
        self.assertTrue(rejected("not specified", "product developer (remote) - manitoba"))
        for us_town in ("dublin, oh", "paris, tx", "vienna, va", "remote - us"):
            with self.subTest(loc=us_town):
                self.assertFalse(rejected(us_town))

    def test_company_hybrid_policy_under_a_feed_labeled_remote_role_is_not_a_requirement(self):
        blurb = "Our Approach to Hybrid Working: We embrace a hybrid work model"
        self.assertFalse(logistics(blurb, loc="Remote, US", ats="Greenhouse", remote=True))

    def test_hybrid_policy_under_an_inferred_remote_label_still_counts(self):
        self.assertTrue(logistics("Our hybrid approach is designed to foster strong collaboration"))


class CompanyTests(unittest.TestCase):
    def test_recruiters_and_excluded_companies(self):
        cases = {
            "Acme Teck": False, "Hartwell Staffing Partners": False, "Pinnacle Recruiters": False,
            "BodyShop: Verified Engineers. Interview-Ready.": False, "MegaCorp": False,
            # An allow-listed recruiter and ordinary employers pass, including one that shares a brand word
            "Northwind TalentSource": True, "SeatGeek": True, "BodyShop Fantasy": True,
        }
        for company, want in cases.items():
            with self.subTest(company=company):
                self.assertEqual(ff.is_valid_company(company), want)


class RoleKeyTests(unittest.TestCase):
    def test_brand_parent_and_suffix_spellings_share_one_key(self):
        pairs = [
            (("Initech", "Senior Front-End Developer"), ("Initech Holdings (Globex)", "Senior Front-End Developer")),
            (("Globex Group", "Frontend Engineer"), ("Initech", "Frontend Engineer")),
            (("Vandelay Ai", "Front End Engineer"), ("Vandelay", "Front End Engineer ")),
            (("Hooli Labs", "Sr. Full-Stack Engineer (Remote)"), ("hoolilabs", "Senior FullStack Engineer | US | Remote")),
            (("Brave Software", "Web3 Core Engineer"), ("BRAVE", "Web3 Core Engineer")),
        ]
        for (c1, t1), (c2, t2) in pairs:
            with self.subTest(company=c1):
                self.assertEqual(role_key(c1, t1), role_key(c2, t2))

    def test_parenthesized_long_name_keeps_the_short_one(self):
        self.assertEqual(role_key("Siemens EDA (Siemens Digital Industries Software)", "Product Engineer"),
                         "siemenseda|productengineer")

    def test_a_note_in_brackets_is_not_the_company_name(self):
        for name in ("Beacons (YC W24)", "Beacons (US)", "Beacons (formerly Lumenhealth)", "Beacons (Remote)"):
            with self.subTest(name=name):
                self.assertEqual(role_key(name, "Product Engineer"), "beacons|productengineer")

    def test_bracketed_teams_are_different_roles(self):
        pairs = [("Senior Software Engineer (Growth)", "Senior Software Engineer (Infrastructure)"),
                 ("Senior Software Engineer (Growth)", "Senior Software Engineer"),
                 ("Software Engineer (L2)", "Software Engineer (L3)"), ("Engineer [Payments]", "Engineer [Risk]")]
        for a, b in pairs:
            with self.subTest(a=a):
                self.assertNotEqual(role_key("Acme", a), role_key("Acme", b))

    def test_bracketed_notes_on_place_or_job_type_are_ignored(self):
        for note in ("(Remote)", "(Remote Eligible)", "(100% Remote - US)", "(Illinois)", "(Austin, TX)", "(Full-Time)",
                     "[US Only]", "(m/f/d)", "(Contract)", "(Req #12345)", "(R-104233)", "(San Francisco)", "(New York City or Boston)",
                     "(In-Office)", "(Contract-to-Hire)", "(Contract to Hire)", "(Req ID: 12345)", "(Job ID 12345)"):
            with self.subTest(note=note):
                self.assertEqual(role_key("Acme", f"Sr. Frontend Engineer {note}"), "acme|seniorfrontendengineer")

    def test_stored_keys_recanonicalize_and_short_names_keep_their_suffix(self):
        self.assertEqual(canon_company("initechholdingsglobex"), "initech")
        self.assertEqual(canon_company("openai"), "openai")


class EmployerLinkTests(unittest.TestCase):
    """A job-board row is re-pointed at the employer's posting for the same role, not at its twin abroad."""

    def link(self, *postings):
        rows = [{"url": f"https://job-boards.greenhouse.io/acme/jobs/{i}", "title": "Senior Frontend Engineer",
                 "company": "Acme", "location": loc, "first_seen": seen} for i, (loc, seen) in enumerate(postings, 1)]
        job = {"url": "https://www.glassdoor.com/job-listing/x", "title": "Senior Frontend Engineer (Remote)",
               "company": "Acme", "location": "Remote, USA"}
        ff.link_ats_postings([job], ff.build_ats_index(filter(None, map(ff._ats_index_row, rows))))
        return job["url"].rsplit("/", 1)[-1], job.get("posted")

    def test_an_eligible_posting_wins_over_a_newer_one_elsewhere(self):
        self.assertEqual(self.link(("Remote - US", "2026-12-01"), ("Bangalore, India", "2026-12-05")), ("1", "2026-12-01"))
        self.assertEqual(self.link(("New York, NY", "2026-11-01"), ("Remote - US", "2026-12-01")), ("2", "2026-12-01"))

    def test_the_newest_of_equals_wins_and_an_office_location_still_links(self):
        self.assertEqual(self.link(("Remote - US", "2026-11-01"), ("Remote", "2026-12-01")), ("2", "2026-11-01"))
        self.assertEqual(self.link(("New York, NY", "2026-12-01")), ("1", "2026-12-01"))

    def test_a_posting_abroad_is_never_linked(self):
        for loc in ("Remote - Canada", "Hyderabad", "Remote - Bengaluru", "Bengaluru, IN", "Berlin, DE"):
            with self.subTest(loc=loc):
                self.assertEqual(self.link((loc, "2026-12-01")), ("x", None))
        self.assertEqual(self.link(("Remote - US", "2026-12-01"), ("Remote - Bengaluru", "2026-12-05")), ("1", "2026-12-01"))

    def test_a_home_town_named_like_a_foreign_city_still_links(self):
        for loc in ("Dublin, OH", "Paris, Texas", "Berlin; Remote - US", "Dublin, CA"):
            with self.subTest(loc=loc):
                self.assertEqual(self.link((loc, "2026-12-01")), ("1", "2026-12-01"))


class ClearanceTests(unittest.TestCase):
    def test_clearance_wording(self):
        cases = {
            "no security clearance required": False,
            "ability to obtain a secret clearance": True,
            "willingness to pursue security clearance in the future": True,
            "must hold an active ts/sci with polygraph": True,
            "must be able to obtain a public trust": True,
        }
        for text, want in cases.items():
            with self.subTest(text=text):
                self.assertEqual(bool(requirements_rules._clearance_hit(text)), want)

    def test_a_clearance_in_a_stand_out_section_is_not_required(self):
        self.assertFalse(requirements_rules._clearance_hit(
            "**ways to stand out from the crowd**\n\n* ml experience.\n* an active security clearance.\n"))
        self.assertTrue(requirements_rules._clearance_hit("**requirements**\n\n* an active security clearance.\n"))

    def test_ignored_terms_are_let_through_but_real_clearances_still_reject(self):
        with unittest.mock.patch.object(requirements_rules, "_CLEARANCE_IGNORE_TERMS", {"public trust"}):
            self.assertFalse(requirements_rules._clearance_hit("must be able to obtain a public trust"))
            self.assertTrue(requirements_rules._clearance_hit("public trust today, ts/sci within a year"))

    def test_obtainable_clearances_pass_when_enabled_but_held_ones_still_reject(self):
        cases = {
            "us citizenship, with willingness to pursue security clearance in the future": False,
            "ability to obtain a secret clearance": False,
            "must be able to obtain and maintain a dod clearance": False,
            "an active security clearance or the ability to obtain one": False,
            "eligible for a security clearance": False,
            "must hold an active ts/sci with polygraph": True,
            "an active security clearance is required.": True,
            "public trust today, ts/sci within a year": True,
        }
        with unittest.mock.patch.object(requirements_rules, "_CLEARANCE_OBTAINABLE_OK", True):
            for text, want in cases.items():
                with self.subTest(text=text):
                    self.assertEqual(bool(requirements_rules._clearance_hit(text)), want)


if __name__ == "__main__":
    unittest.main()
