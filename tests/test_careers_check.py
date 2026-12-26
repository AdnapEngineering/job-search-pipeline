"""Roles whose link isn't the employer's own posting are looked up on the company's careers page before sync."""
import asyncio
import contextlib
import io
import json
import unittest
from unittest.mock import patch

import _fixture_config  # noqa: F401  (must come before any pipeline import)

from job_search_pipeline import careers_check
from job_search_pipeline.careers_check import Page, check_careers_pages, needs_check
from job_search_pipeline.direct_links import Resolver

WORKABLE = "https://apply.workable.com/j/AB12CD34EF"
WORKABLE_OPEN = "https://apply.workable.com/acme/j/AB12CD34EF"
WORKABLE_ACCOUNT = "https://apply.workable.com/api/v1/accounts/acme"
JOBICY = "https://jobicy.com/jobs/1-senior-frontend-engineer"
HOME = '<a href="/careers/">Careers</a><a href="/pricing">Pricing</a>'


def job(**extra):
    return {"company": "Acme", "title": "Senior Frontend Engineer", "score": 90, "url": JOBICY, **extra}


def site(pages):
    """A page reader stub over {url: text} or {url: Page}; other pages can't be read."""
    asked = []

    async def read(url):
        asked.append(url)
        page = pages.get(url)
        return Page(url, page) if isinstance(page, str) else page
    read.asked = asked
    return read


def workable_site(careers, **extra):
    return site({WORKABLE: Page(WORKABLE_OPEN, ""), WORKABLE_ACCOUNT: json.dumps({"url": "http://acme.example"}),
                 "http://acme.example": Page("https://acme.example/", HOME), "https://acme.example/careers/": careers, **extra})


class CareersCase(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(careers_check, "ENABLED", True))

    def check(self, role, read, boards=None):
        """(checked, confirmed) after a check of one role, with `boards` as {(ats, slug): postings}."""
        resolver = Resolver(None, lambda ats, slug: (boards or {}).get((ats, slug)))
        with contextlib.redirect_stdout(io.StringIO()):
            return check_careers_pages([role], 80, resolver=resolver, enriched=[], read=read)


class NeedsCheck(unittest.TestCase):
    def test_which_links_already_settle_it(self):
        for url, company, expected in (
            ("https://job-boards.greenhouse.io/acme/jobs/1", "Acme", False),
            ("https://acme.bamboohr.com/careers/7", "Acme", False),
            ("https://jobs.ashbyhq.com/acme/1", "Acme", False),
            ("https://careers.acme.com/jobs/1", "Acme, Inc.", False),
            ("https://www.acme.co.uk/jobs/1", "Acme", False),
            ("https://www.pinterestcareers.com/jobs/1", "Pinterest", False),
            ("https://some-brand.example/careers?gh_jid=5", "Acme", False),  # Greenhouse, shown on the company's site
            (WORKABLE, "Acme", True),
            (JOBICY, "Acme", True),
            ("https://www.linkedin.com/jobs/view/1", "LinkedIn", True),
            ("https://jobs.unknown-board.example/acme/1", "Acme", True),
            ("https://greenhouse.io.evil.example/acme/1", "Acme", True),
            ("", "Acme", False),
        ):
            with self.subTest(url=url):
                self.assertEqual(needs_check({"url": url, "company": company}), expected)

    def test_the_website_the_source_gave_counts_as_the_companys(self):
        role = {"url": "https://www.brandname.example/jobs/1", "company": "Holding Group"}
        self.assertTrue(needs_check(role))
        self.assertFalse(needs_check({**role, "company_site": "brandname.example"}))


class WorkableRoles(CareersCase):
    def test_a_careers_page_that_links_to_the_workable_account_confirms_it(self):
        role = job(url=WORKABLE)
        read = workable_site('<a href="https://apply.workable.com/acme/">See open jobs</a>')
        self.assertEqual(self.check(role, read), (1, 1))
        self.assertEqual(role["url"], WORKABLE)
        self.assertIn("Listed on the company's careers page (https://acme.example/careers/)", role["direct_link_note"])

    def test_another_companys_workable_account_confirms_nothing(self):
        role = job(url=WORKABLE)
        self.check(role, workable_site('<a href="https://apply.workable.com/other/">Our partner is hiring</a>'))
        self.assertNotIn("Listed on", role["direct_link_note"])

    def test_a_careers_page_on_another_job_board_without_the_role(self):
        """Chooch, 2026-12-26: posted on Workable, while its careers page listed one other job on another board."""
        role = job(url=WORKABLE)
        read = workable_site('<a href="https://www.careers-page.com/acme">See open jobs</a>',
                             **{"https://www.careers-page.com/acme": '<a href="/acme/job/L3RR845W">Sales Director</a>'})
        self.assertEqual(self.check(role, read), (1, 0))
        self.assertIn("Not found on the company's careers page", role["direct_link_note"])
        self.assertIn("www.careers-page.com", role["direct_link_note"])

    def test_a_list_that_shows_no_jobs_is_not_proof_the_role_is_missing(self):
        # Careers pages and job lists drawn by JavaScript come back empty
        blank = "<div id='app'></div><script src='/app.js'></script>"
        for careers, extra in ((blank, {}), ('<a href="https://www.careers-page.com/acme">See open jobs</a>',
                                             {"https://www.careers-page.com/acme": blank})):
            with self.subTest(careers=careers):
                role = job(url=WORKABLE)
                self.check(role, workable_site(careers, **extra))
                self.assertIn("Couldn't confirm", role["direct_link_note"])
                self.assertNotIn("Not found", role["direct_link_note"])

    def test_the_companys_other_workable_account_is_read(self):
        """A company can post under one account and link to another (its brand's, or an older one)."""
        api = "https://apply.workable.com/api/v1/widget/accounts/acme-group"
        for titles, note in ((["Senior Frontend Engineer"], "Listed on"), (["Welder"], "lists its jobs on Workable")):
            with self.subTest(titles=titles):
                role = job(url=WORKABLE)
                board = json.dumps({"jobs": [{"title": t, "url": "https://apply.workable.com/j/1"} for t in titles]})
                self.check(role, workable_site('<a href="https://apply.workable.com/acme-group">Jobs</a>', **{api: board}))
                self.assertIn(note, role["direct_link_note"])


class JobBoardRoles(CareersCase):
    def test_the_companys_own_board_replaces_the_link(self):
        role = job()
        read = site({})
        boards = {("ashby", "acme"): [("Senior Frontend Engineer", "https://jobs.ashbyhq.com/acme/1", "Remote, US")]}
        self.assertEqual(self.check(role, read, boards), (1, 1))
        self.assertEqual((role["url"], role["board_url"]), ("https://jobs.ashbyhq.com/acme/1", JOBICY))
        self.assertEqual(read.asked, [])

    def test_title_on_the_careers_page(self):
        role = job(company_site="acme.example")
        read = site({"https://acme.example": Page("https://acme.example/", HOME),
                     "https://acme.example/careers/": "<ul><li><a href='/careers/9'><b>Sr. Frontend Engineer</b> Remote</a></li></ul>"})
        self.assertEqual(self.check(role, read), (1, 1))
        self.assertIn("Listed on", role["direct_link_note"])

    def test_board_the_careers_page_links_to(self):
        page = '<a href="https://jobs.lever.co/acme-hq/77">Designer</a>'
        read = site({"https://acme.example": Page("https://acme.example/", HOME), "https://acme.example/careers/": page})
        for postings, note in (([("Senior Frontend Engineer", "u", "")], "Listed on"),
                               ([("Designer", "u", "")], "lists its jobs on Lever")):
            with self.subTest(note=note):
                role = job(company_site="acme.example")
                self.check(role, read, {("lever", "acme-hq"): postings})
                self.assertIn(note, role["direct_link_note"])

    def test_a_website_guessed_from_the_name_can_confirm_but_not_cast_doubt(self):
        listed = site({"https://www.acme.com": HOME, "https://www.acme.com/careers/": "<h3>Senior Frontend Engineer</h3>"})
        role = job()
        self.check(role, listed)
        self.assertIn("Listed on", role["direct_link_note"])
        other = site({"https://www.acme.com": HOME,
                      "https://www.acme.com/careers/": '<a href="https://acme-jobs.example/">Open positions</a>',
                      "https://acme-jobs.example/": "<h3>Welder</h3>"})
        role = job()
        self.check(role, other)
        self.assertIn("Couldn't find the company's careers page", role["direct_link_note"])

    def test_the_usual_addresses_when_the_homepage_links_to_none(self):
        role = job(company_site="acme.example")
        self.check(role, site({"https://acme.example": Page("https://acme.example/", "<p>Hello</p>"),
                               "https://acme.example/jobs": "<h2>Senior Frontend Engineer</h2>"}))
        self.assertIn("(https://acme.example/jobs)", role["direct_link_note"])

    def test_a_careers_address_wins_over_a_link_that_only_mentions_jobs(self):
        home = '<a href="/hr-software">Software for jobs and careers</a><a href="/about/careers">Work here</a>'
        read = site({"https://acme.example": Page("https://acme.example/", home), "https://acme.example/hr-software": "<p>Buy</p>",
                     "https://acme.example/about/careers": "<p>Join us</p>"})
        role = job(company_site="acme.example")
        self.check(role, read)
        self.assertIn("(https://acme.example/about/careers)", role["direct_link_note"])

    def test_a_company_site_that_is_a_social_page_is_not_read(self):
        read = site({})
        self.check(job(company_site="https://www.linkedin.com/company/acme"), read)
        self.assertNotIn("https://www.linkedin.com/company/acme", read.asked)


class WhatIsSkipped(CareersCase):
    def test_trusted_links_low_scores_and_roles_already_looked_up(self):
        read = site({})
        for role in (job(url="https://jobs.lever.co/acme/1"), job(score=70), job(direct_link_note="Already looked up.")):
            with self.subTest(role=role):
                before = dict(role)
                self.assertEqual(self.check(role, read), (0, 0))
                self.assertEqual(role, before)
        self.assertEqual(read.asked, [])

    def test_switched_off(self):
        with patch.object(careers_check, "ENABLED", False):
            self.assertEqual(self.check(job(), site({})), (0, 0))


class Failures(CareersCase):
    def test_a_failing_lookup_never_blocks_the_sync(self):
        async def boom(url):
            raise RuntimeError("parser bug")
        role = job()
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(self.check(role, boom), (1, 0))
        self.assertEqual(role["url"], JOBICY)
        self.assertNotIn("direct_link_note", role)

    def test_a_slow_company_is_given_up_on(self):
        async def hang(url):
            await asyncio.sleep(30)
        role = job()
        with patch.object(careers_check, "_ROLE_TIMEOUT", 0.01), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(self.check(role, hang), (1, 0))
        self.assertNotIn("direct_link_note", role)


if __name__ == "__main__":
    unittest.main()
