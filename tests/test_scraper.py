"""Stage 2: closed-posting detection on redirects, and ATS API failures that are reported, not swallowed."""
import asyncio
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlparse

import _fixture_config  # noqa: F401  (must come before any pipeline import)
import aiohttp
from yarl import URL

import job_search_pipeline.scrape as bs
from job_search_pipeline.core.descriptions import (
    EXPIRED,
    FAILED,
    OK,
    Description,
    description_of,
    expired,
    failed,
)
from job_search_pipeline.evaluate import evaluate_job_traced
from job_search_pipeline.rules import location as location_rules

REAL_SLEEP = asyncio.sleep  # for fakes that run while a test patches it


class RequirementsWindowTests(unittest.TestCase):
    INTRO = "About the company. " * 200

    def window(self, heading, after=""):
        body = "\n* 4+ years of React and TypeScript.\n" + "* Ship product features.\n" * 20
        return bs.extract_requirements(self.INTRO + "\n" + heading + body + after)

    def test_bold_and_curly_apostrophe_headings_start_the_window(self):
        for heading in ("**Required Qualifications**", "What you\u2019ll bring", "**What We\u2019re Looking For**",
                        "This role could be a fit if you have:", "**Must\\-Have Skills**"):
            with self.subTest(heading=heading):
                self.assertTrue(self.window(heading).startswith(heading.strip()))

    def test_a_preferred_heading_does_not_start_the_window(self):
        self.assertFalse(self.window("**Preferred Qualifications**").startswith("**Preferred"))

    def test_the_window_stops_at_the_perks(self):
        text = self.window("**Requirements**", "\n**Why Join Us**\nGrow into distributed systems.\n")
        self.assertIn("React and TypeScript", text)
        self.assertNotIn("distributed systems", text)


class RedirectTests(unittest.TestCase):
    def test_redirect_to_a_reissued_posting_is_not_expired(self):
        # Some boards re-issue a live posting under a new id and forward the old link to it
        self.assertFalse(bs._redirected_to_board("/companies/acme/16835869",
                                                 "/companies/acme/16897589-founding-engineer"))

    def test_redirect_up_to_the_board_is_expired(self):
        self.assertTrue(bs._redirected_to_board("/acme/jobs/4753567005", "/acme"))
        self.assertTrue(bs._redirected_to_board("/acme/jobs/4753567005", "/"))

    def test_no_redirect_or_same_id_is_not_expired(self):
        self.assertFalse(bs._redirected_to_board("/acme/jobs/123", None))
        self.assertFalse(bs._redirected_to_board("/acme/jobs/123", "/en/acme/jobs/123-engineer"))


class _Response:
    def __init__(self, status=200, payload=None, error=None):
        self.status, self._payload, self._error = status, payload, error

    async def __aenter__(self):
        if self._error:
            raise self._error
        return self

    async def __aexit__(self, *exc):
        return False

    async def json(self, content_type=None):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


class _Session:
    def __init__(self, response):
        self._response = response

    def get(self, url, **kwargs):
        return self._response


class GetJsonTests(unittest.TestCase):
    URL = "https://api.example-ats.com/postings/acme/1"

    def call(self, response):
        bs._api_failures.clear()
        bs._api_failure_reasons.clear()
        with contextlib.redirect_stderr(io.StringIO()) as err:
            result = asyncio.run(bs._get_json(_Session(response), self.URL))
        return result, err.getvalue(), dict(bs._api_failures)

    def test_success_and_missing_posting_are_quiet(self):
        self.assertEqual(self.call(_Response(200, {"content": "x"})), ({"content": "x"}, "", {}))
        self.assertEqual(self.call(_Response(404)), (None, "", {}))
        self.assertEqual(self.call(_Response(200, ["not", "an", "object"])), (None, "", {}))

    def test_failures_are_counted_quietly_for_the_summary(self):
        cases = [(_Response(503), "HTTP 503"), (_Response(error=TimeoutError()), "timeout"),
                 (_Response(error=aiohttp.ClientError("boom")), "ClientError"),
                 (_Response(200, ValueError("bad json")), "ValueError")]
        for response, why in cases:
            with self.subTest(why=why):
                result, err, failures = self.call(response)
                self.assertIsNone(result)
                self.assertEqual(err, "")  # one WARNING line at the end of the run, not a line per URL
                self.assertEqual(failures, {"api.example-ats.com": 1})
                self.assertEqual(bs._api_failure_reasons, {why: 1})

    def test_unexpected_errors_are_raised(self):
        with self.assertRaises(KeyError):
            self.call(_Response(error=KeyError("bug")))


class _Recorder:
    """A session that answers every GET with `status` and `payload`, and records the URLs asked for."""

    def __init__(self, status, payload=None):
        self.status, self.payload, self.urls = status, {} if payload is None else payload, []

    def get(self, url, **kwargs):
        self.urls.append(url)
        return _Response(self.status, self.payload)


class WorkdayTests(unittest.TestCase):
    URL = "https://acme.wd5.myworkdayjobs.com/en-US/careers_site/job/Remote/Engineer_R1"

    def fetch(self, status, payload=None):
        bs._api_failures.clear()
        bs._api_failure_reasons.clear()
        session = _Recorder(status, payload)
        result = asyncio.run(bs._fetch_workday(session, self.URL, bs.urlparse(self.URL), "Acme"))
        return result, session.urls

    def test_a_rate_limited_host_is_not_asked_again_under_other_site_names(self):
        result, urls = self.fetch(429)
        self.assertIsNone(result)
        self.assertEqual(len(urls), 1)
        self.assertEqual(bs._api_failure_reasons, {"HTTP 429": 1})

    def test_a_missing_posting_still_tries_the_other_site_names(self):
        result, urls = self.fetch(404)
        self.assertIsNone(result)
        self.assertEqual(len(urls), 3)

    def test_a_posting_workday_has_taken_down_is_expired_and_not_a_failure(self):
        result, urls = self.fetch(403, {"errorCode": "S22", "httpStatus": 403, "message": "permission denied"})
        self.assertEqual((result.status, result.text), (EXPIRED, ""))
        self.assertEqual(len(urls), 1)
        self.assertEqual(bs._api_failures, {})

    def test_a_taken_down_posting_is_dropped_by_the_rules_not_listed_for_manual_review(self):
        row = {"url": self.URL, "title": "Frontend Engineer", "company": "Acme", "location": "Remote", "jd_status": FAILED}
        session = _Recorder(403, {"errorCode": "S22"})
        out = asyncio.run(bs.process_job(asyncio.Semaphore(1), session, row))
        self.assertEqual(evaluate_job_traced(out)[1]["rejected_by"], "expired")

    def test_any_other_403_is_a_failure_to_retry(self):
        for payload in ({"errorCode": "S99"}, {}, ["S22"], ValueError("an HTML block page")):
            with self.subTest(payload=payload):
                result, urls = self.fetch(403, payload)
                self.assertIsNone(result)
                self.assertEqual(len(urls), 1)
                self.assertEqual(bs._api_failure_reasons, {"HTTP 403": 1})

    def test_another_postings_failure_on_the_same_host_does_not_cost_this_one_its_description(self):
        class Slow(_Response):
            async def __aenter__(self):
                await failed_first.wait()
                return self

        class Failing(_Response):
            async def __aexit__(self, *exc):
                failed_first.set()  # counted by now, while the other posting is still waiting for its reply
                return False

        class Session:
            def get(self, url, **kwargs):
                return Failing(500) if url.endswith("Engineer_R2") else Slow(200, {"jobPostingInfo": {"jobDescription": LONG_JD}})

        async def both():
            urls = [self.URL, self.URL.replace("Engineer_R1", "Engineer_R2")]
            return await asyncio.gather(*(bs._fetch_workday(Session(), u, urlparse(u), "Acme") for u in urls))

        failed_first = asyncio.Event()
        with patch.dict(bs._api_failures, clear=True), patch.dict(bs._api_failure_reasons, clear=True):
            good, bad = asyncio.run(asyncio.wait_for(both(), 5))
        self.assertIn("accessible product features", good.text)
        self.assertIsNone(bad)

    def test_any_language_prefix_is_skipped_to_find_the_site(self):
        for prefix, site in (("en-US/", "careers_site"), ("fr-CA/", "careers_site"), ("de/", "careers_site"),
                             ("", "careers_site")):
            with self.subTest(prefix=prefix), \
                    patch.object(self, "URL", f"https://acme.wd5.myworkdayjobs.com/{prefix}careers_site/job/Remote/Engineer_R1"):
                self.assertIn(f"/wday/cxs/acme/{site}/job/", self.fetch(404)[1][0])
        for path in ("us/job/Remote/Engineer_R1", "us/details/Engineer_R1"):  # a site that only looks like a language
            with self.subTest(path=path), patch.object(self, "URL", f"https://acme.wd5.myworkdayjobs.com/{path}"):
                self.assertIn("/wday/cxs/acme/us/job/", self.fetch(404)[1][0])


LONG_JD = "<p>Build accessible product features in React and TypeScript with our design team.</p>" * 4


class WorkdayLocationTests(unittest.TestCase):
    """Workday gives the feed "2 Locations" for a role posted in several places; the posting itself lists them."""
    URL = "https://acme.wd5.myworkdayjobs.com/careers_site/job/Tempe/Engineer_R1"

    def fetch(self, info):
        bs._api_failures.clear()
        bs._api_failure_reasons.clear()
        session = _Session(_Response(200, {"jobPostingInfo": {"jobDescription": LONG_JD, **info}}))
        return asyncio.run(bs._fetch_workday(session, self.URL, bs.urlparse(self.URL), "Acme"))

    def test_a_location_count_is_replaced_by_the_places_the_posting_lists(self):
        desc = self.fetch({"location": "Tempe, Arizona, United States of America",
                           "additionalLocations": ["Minneapolis, Minnesota, United States of America"]})
        self.assertEqual(desc.locations, "Tempe, Arizona, United States of America; "
                                         "Minneapolis, Minnesota, United States of America")
        job = {"url": self.URL, "location": "2 Locations"}
        bs.save_description(job, desc)
        self.assertEqual(job["location"], desc.locations)
        named = {"url": self.URL, "location": "Tempe, AZ"}
        bs.save_description(named, desc)
        self.assertEqual(named["location"], "Tempe, AZ")  # a place the feed named is left as it is

    def test_a_missing_feed_location_is_filled_from_the_posting(self):
        desc = self.fetch({"location": "Remote USA"})
        for missing in ("Not specified", "N/A", " ", "", None):
            with self.subTest(location=missing):
                job = {"url": self.URL, "location": missing}
                bs.save_description(job, desc)
                self.assertEqual(job["location"], "Remote USA")

    def test_a_reply_without_places_changes_nothing(self):
        for info in ({}, {"location": None, "additionalLocations": "Minneapolis"}):
            with self.subTest(info=info):
                desc = self.fetch(info)
                self.assertEqual(desc.locations, "")
                job = {"url": self.URL, "location": "2 Locations"}
                bs.save_description(job, desc)
                self.assertEqual(job["location"], "2 Locations")


class HtmlTests(unittest.TestCase):
    def test_clean_html_drops_chrome_and_keeps_line_breaks(self):
        text = bs.clean_html("<nav>Menu</nav><script>track()</script><h2>Role</h2><ul><li>React</li><li>CSS</li></ul>"
                             "<footer>Legal</footer>")
        self.assertEqual(text.split(), ["Role", "React", "CSS"])
        self.assertIn("React\n", text)
        self.assertNotIn("track", text)

    def test_clean_html_unescapes_escaped_markup(self):
        self.assertEqual(bs.clean_html("&lt;p&gt;Hello &amp;amp; welcome&lt;/p&gt;"), "Hello & welcome")
        self.assertEqual(bs.clean_html(""), "")

    def test_description_prefers_the_job_description_block(self):
        page = ("<html><body><div class='sidebar'>" + "Other openings. " * 30 + "</div>"
                "<div class='job-description'>" + LONG_JD + "</div></body></html>")
        desc = bs._description_from_html(page)
        self.assertIn("design team", desc.text)
        self.assertNotIn("Other openings", desc.text)

    def test_closed_posting_page_is_marked_expired(self):
        page = "<html><body><h1>This job is no longer accepting applications</h1>" + LONG_JD + "</body></html>"
        self.assertEqual(bs._description_from_html(page), expired("closed-posting page"))

    def test_not_currently_accepting_applications_is_a_closed_posting(self):
        for banner in ("We are not currently accepting applications for this role",
                       "This posting is no longer accepting new applications"):
            with self.subTest(banner=banner):
                page = f"<html><body><h1>{banner}</h1>" + LONG_JD + "</body></html>"
                self.assertEqual(bs._description_from_html(page), expired("closed-posting page"))

    def test_a_page_with_no_real_text_gives_nothing(self):
        self.assertIsNone(bs._description_from_html("<html><body><p>Loading...</p></body></html>"))


class GreenhouseUrlTests(unittest.TestCase):
    def ids(self, url, company="acme"):
        return bs._greenhouse_board_and_job(url, urlparse(url), company)

    def test_board_and_job_from_each_url_shape(self):
        self.assertEqual(self.ids("https://boards.greenhouse.io/acme/jobs/123"), ("acme", "123"))
        self.assertEqual(self.ids("https://job-boards.greenhouse.io/embed/job_app?for=globex&token=456"),
                         ("globex", "456"))
        # A company career site with a gh_jid uses the company name as the board token
        self.assertEqual(self.ids("https://careers.acme.com/open-roles?gh_jid=789"), ("acme", "789"))
        self.assertEqual(self.ids("https://careers.acme.com/open-roles/789"), (None, None))


class StoredJdTests(unittest.TestCase):
    def test_prescraped_sources_backfill_the_full_jd(self):
        for ats in ("LinkedIn", "Indeed", "Glassdoor"):
            with self.subTest(ats=ats):
                job = {"ats": ats, "description_ai": "x" * 200}
                self.assertTrue(bs._has_complete_jd(job))
                self.assertEqual(job["description_full"], "x" * 200)

    def test_ats_jobs_without_a_full_jd_are_rescraped(self):
        self.assertFalse(bs._has_complete_jd({"ats": "Greenhouse", "description_ai": "x" * 200}))

    def test_errors_and_closed_postings_are_rescraped(self):
        for desc in ("Error: timeout on direct scrape" + "x" * 200, "Position has been filled. " + "x" * 200, "short"):
            with self.subTest(desc=desc[:30]):
                self.assertFalse(bs._has_complete_jd({"description_full": desc, "description_ai": desc}))
        self.assertTrue(bs._has_complete_jd({"description_full": "x" * 200, "description_ai": "x" * 200}))


class _RoutedResponse(_Response):
    def __init__(self, status=200, payload=None, text="", final_path=None, error=None, headers=None, final_url=None):
        super().__init__(status, payload, error)
        self._text = text
        self.headers = headers or {}
        self.history = [object()] if final_path or final_url else []
        self.url = final_url if final_url else SimpleNamespace(path=final_path)

    async def text(self, errors=None):
        return self._text


class _RoutedSession:
    """Answers each URL from a table (404 for anything else) and records what was requested."""

    def __init__(self, routes):
        self.routes, self.requested = routes, []

    def get(self, url, **kwargs):
        self.requested.append(url)
        return self.routes.get(url, _RoutedResponse(404))


class FetchJdTests(unittest.TestCase):
    """fetch_jd's real ATS dispatch and HTML fallback, with only the HTTP session faked."""

    def fetch(self, url, routes, company="acme"):
        session = _RoutedSession(routes)
        with contextlib.redirect_stderr(io.StringIO()):
            desc = asyncio.run(bs.fetch_jd(session, {"url": url, "company": company}))
        return desc if desc.status != OK else desc.text, session.requested

    def test_greenhouse_posting_uses_the_board_api(self):
        api = "https://boards-api.greenhouse.io/v1/boards/acme/jobs/123"
        desc, requested = self.fetch("https://boards.greenhouse.io/acme/jobs/123",
                                     {api: _RoutedResponse(payload={"content": LONG_JD})})
        self.assertIn("design team", desc)
        self.assertEqual(requested, [api])

    def test_lever_posting_joins_description_lists_and_additional(self):
        api = "https://api.lever.co/v0/postings/acme/abc-123"
        payload = {"description": "<p>We build invoicing software for small businesses.</p>",
                   "lists": [{"text": "Requirements", "content": "<li>4+ years of React</li>"}],
                   "additional": "<p>Remote in the US.</p>"}
        desc, _ = self.fetch("https://jobs.lever.co/acme/abc-123", {api: _RoutedResponse(payload=payload)})
        self.assertIn("Requirements:", desc)
        self.assertIn("4+ years of React", desc)
        self.assertIn("Remote in the US.", desc)

    def test_ashby_board_is_searched_for_the_job_id(self):
        api = "https://api.ashbyhq.com/posting-api/job-board/acme"
        payload = {"jobs": [{"id": "other", "descriptionHtml": "<p>Wrong job</p>"},
                            {"id": "ABC-123", "descriptionHtml": LONG_JD}]}
        desc, _ = self.fetch("https://jobs.ashbyhq.com/acme/abc-123", {api: _RoutedResponse(payload=payload)})
        self.assertIn("design team", desc)

    def locate(self, job, routes):
        session = _RoutedSession(routes)

        async def run():
            return await bs.add_employer_locations(asyncio.Semaphore(5), session, [job])

        with contextlib.redirect_stderr(io.StringIO()):
            found = asyncio.run(run())
        return found, session.requested

    def test_job_board_rows_get_the_location_of_the_greenhouse_posting_they_link_to(self):
        api = "https://boards-api.greenhouse.io/v1/boards/{}"
        job = {"ats": "Indeed", "company": "Amplemarket",
               "url": "https://job-boards.eu.greenhouse.io/amplemarket/jobs/4488062101"}
        route = api.format("amplemarket/jobs/4488062101")
        found, _ = self.locate(job, {route: _RoutedResponse(payload={"location": {"name": "Remote, EMEA/LATAM"}})})
        self.assertEqual((found, job["employer_location"]), (1, "Remote, EMEA/LATAM"))
        self.assertEqual(self.locate(job, {}), (0, []))  # read once, then kept

        # A career site's gh_jid link names no board, so it comes from the company name
        job = {"ats": "Glassdoor", "company": "Elastic", "url": "https://jobs.elastic.co/jobs?gh_jid=8245848"}
        self.locate(job, {api.format("elastic/jobs/8245848"): _RoutedResponse(payload={"location": {"name": "Spain"}})})
        self.assertEqual(job["employer_location"], "Spain")

    def test_job_board_rows_get_the_location_of_lever_and_ashby_postings(self):
        lever = {"ats": "Indeed", "url": "https://jobs.lever.co/acme/abc-123"}
        self.locate(lever, {"https://api.lever.co/v0/postings/acme/abc-123": _RoutedResponse(
            payload={"categories": {"location": "Berlin"}, "workplaceType": "remote"})})
        self.assertEqual(lever["employer_location"], "Berlin (remote)")
        ashby = {"ats": "Indeed", "url": "https://jobs.ashbyhq.com/acme/ABC-123"}
        self.locate(ashby, {"https://api.ashbyhq.com/posting-api/job-board/acme": _RoutedResponse(
            payload={"jobs": [{"id": "other", "location": "Paris"}, {"id": "abc-123", "location": "Canada"}]})})
        self.assertEqual(ashby["employer_location"], "Canada")

    def test_employer_location_is_left_unset_when_unreadable_and_not_asked_for_ats_rows(self):
        job = {"ats": "Indeed", "company": "Acme", "url": "https://boards.greenhouse.io/acme/jobs/1"}
        self.assertEqual(self.locate(job, {})[0], 0)
        self.assertNotIn("employer_location", job)  # so the next run tries again
        for other in ({"ats": "Greenhouse", "url": job["url"]}, {"ats": "Indeed", "url": "https://acme.com/jobs/1"}):
            self.assertEqual(self.locate(other, {}), (0, []))

    def test_unknown_site_falls_back_to_the_page(self):
        url = "https://careers.acme.com/jobs/42"
        desc, requested = self.fetch(url, {url: _RoutedResponse(text="<div class='description'>" + LONG_JD + "</div>")})
        self.assertIn("design team", desc)
        self.assertEqual(requested, [url])

    def test_empty_api_answer_falls_back_to_the_page(self):
        url = "https://boards.greenhouse.io/acme/jobs/123"
        api = "https://boards-api.greenhouse.io/v1/boards/acme/jobs/123"
        desc, requested = self.fetch(url, {api: _RoutedResponse(payload={"content": ""}),
                                           url: _RoutedResponse(text="<p>" + LONG_JD + "</p>")})
        self.assertIn("design team", desc)
        self.assertEqual(requested, [api, url])

    GREENHOUSE = "https://boards-api.greenhouse.io/v1/boards/acme/jobs"

    def test_a_posting_gone_from_a_greenhouse_board_that_lists_others_is_expired(self):
        board = _RoutedResponse(payload={"jobs": [{"id": 7}, {"id": 8}]})
        # The career site still answers for a closed job, with a page that has no description
        for url in ("https://careers.acme.com/open?gh_jid=123", "https://boards.greenhouse.io/acme/jobs/123"):
            with self.subTest(url=url):
                desc, requested = self.fetch(url, {self.GREENHOUSE: board, url: _RoutedResponse(text="<p>Careers</p>")})
                self.assertEqual(desc, expired("no longer on the company's Greenhouse board"))
                self.assertEqual(requested, [f"{self.GREENHOUSE}/123", self.GREENHOUSE])

    def test_a_greenhouse_posting_is_not_expired_unless_its_board_shows_it_closed(self):
        url = "https://careers.acme.com/open?gh_jid=123"
        page = {url: _RoutedResponse(text="<p>Careers</p>")}
        listed = _RoutedResponse(payload={"jobs": [{"id": 7}, {"id": 123}]})
        for board in (_RoutedResponse(404), _RoutedResponse(429), _RoutedResponse(payload={"jobs": []}),
                      _RoutedResponse(payload={"jobs": None}), listed):
            with self.subTest(board=board):
                self.assertEqual(self.fetch(url, {**page, self.GREENHOUSE: board})[0], failed("no description found"))
        # The job's own request failed: that says nothing about the posting, so the board isn't asked
        desc, requested = self.fetch(url, {**page, f"{self.GREENHOUSE}/123": _RoutedResponse(429)})
        self.assertEqual((desc.status, self.GREENHOUSE in requested), (FAILED, False))

    def test_expired_postings(self):
        url = "https://careers.acme.com/jobs/42"
        self.assertEqual(self.fetch(url, {})[0], expired("HTTP 404"))
        moved = {url: _RoutedResponse(text="<p>" + LONG_JD + "</p>", final_path="/jobs")}
        self.assertEqual(self.fetch(url, moved)[0], expired("redirected to job board"))

    def test_missing_url(self):
        self.assertEqual(asyncio.run(bs.fetch_jd(_RoutedSession({}), {})), failed("no description found"))

    def test_null_fields_in_ats_api_responses_do_not_crash(self):
        cases = [
            ("https://jobs.ashbyhq.com/acme/abc-123",
             "https://api.ashbyhq.com/posting-api/job-board/acme",
             {"jobs": [{"id": None, "jobUrl": None}, None]}),
            ("https://jobs.lever.co/acme/abc-123",
             "https://api.lever.co/v0/postings/acme/abc-123",
             {"description": None, "lists": None, "additional": None}),
            ("https://acme.bamboohr.com/careers/42",
             "https://acme.bamboohr.com/careers/42/detail",
             {"result": None}),
            ("https://acme.wd5.myworkdayjobs.com/ext/job/abc",
             "https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/ext/job/abc",
             {"jobPostingInfo": None}),
        ]
        for url, api, payload in cases:
            with self.subTest(url=url):
                desc, _ = self.fetch(url, {api: _RoutedResponse(payload=payload),
                                           url: _RoutedResponse(text="<p>" + LONG_JD + "</p>")})
                self.assertIn("design team", desc)

    def test_bamboohr_location_type_is_kept_as_a_workplace_line(self):
        url = "https://acme.bamboohr.com/careers/42"
        api = "https://acme.bamboohr.com/careers/42/detail"
        cases = [
            ({"locationType": "1", "location": {"city": None, "state": None}}, "Workplace: Remote", None),
            ({"locationType": "2", "atsLocation": {"city": "Austin", "state": "Texas", "country": None}},
             "Workplace: Hybrid (Austin, Texas)", None),
            ({"locationType": None}, None, "Workplace:"),
        ]
        for fields, expected, absent in cases:
            with self.subTest(fields=fields):
                payload = {"result": {"jobOpening": {"description": LONG_JD, **fields}}}
                desc, _ = self.fetch(url, {api: _RoutedResponse(payload=payload)})
                self.assertIn("design team", desc)
                if expected:
                    self.assertTrue(desc.endswith(expected), desc[-60:])
                if absent:
                    self.assertNotIn(absent, desc)

    def test_eu_lever_postings_are_read_from_the_eu_api(self):
        api = "https://api.eu.lever.co/v0/postings/acme/1"
        desc, _ = self.fetch("https://jobs.eu.lever.co/acme/1", {
            api: _RoutedResponse(payload={"description": LONG_JD, "workplaceType": "remote"})})
        self.assertIn("Workplace: Remote", desc)

    def test_ashby_and_lever_workplace_types_are_kept(self):
        ashby = {"id": "123-abc", "descriptionHtml": LONG_JD}
        for fields, want in (({"workplaceType": "Remote", "isRemote": True}, "Workplace: Remote"),
                             ({"workplaceType": "Hybrid", "isRemote": True}, "Workplace: Hybrid"),
                             ({"workplaceType": None, "isRemote": True}, "Workplace: Remote"), ({}, None)):
            with self.subTest(fields=fields):
                desc, _ = self.fetch("https://jobs.ashbyhq.com/acme/123-abc", {
                    "https://api.ashbyhq.com/posting-api/job-board/acme": _RoutedResponse(payload={"jobs": [{**ashby, **fields}]})})
                self.assertEqual(desc.endswith(want) if want else "Workplace" not in desc, True, desc[-60:])
        desc, _ = self.fetch("https://jobs.lever.co/acme/1", {
            "https://api.lever.co/v0/postings/acme/1": _RoutedResponse(payload={"description": LONG_JD, "workplaceType": "onsite"})})
        self.assertTrue(desc.endswith("Workplace: On-site"), desc[-60:])

    def test_remote_bamboohr_role_with_no_feed_location_passes_the_jd_location_gate(self):
        desc = "Build growth experiments in React and TypeScript with our product team. " * 3
        self.assertFalse(location_rules.jd_location_ok(desc))
        self.assertTrue(location_rules.jd_location_ok(desc + bs._bamboohr_location_note({"locationType": "1"})))
        self.assertFalse(location_rules.jd_location_ok(desc + bs._bamboohr_location_note({"locationType": "0"})))

    def test_prescraped_jd_mentioning_current_openings_is_kept(self):
        jd = LONG_JD + " View all current openings at Acme."
        job = {"url": "https://www.linkedin.com/jobs/view/123", "ats": "Linkedin", "description_ai": jd}
        session = _RoutedSession({})
        out = asyncio.run(bs.process_job(asyncio.Semaphore(1), session, job))
        self.assertEqual(out["description_ai"], jd)
        self.assertEqual(out["description_full"], jd)
        self.assertEqual(session.requested, [])


class WorkableTests(unittest.TestCase):
    """The feed's Workable links (/j/{id}) name no company, and Workable's board API wants its account name, which only
    the link's redirect gives."""
    SHORT = "https://apply.workable.com/j/AB12CD34EF"
    BOARD = "https://apply.workable.com/api/v1/widget/accounts/acme-inc?details=true"
    POSTING = {"shortcode": "AB12CD34EF", "description": LONG_JD, "published_on": "2026-12-18", "telecommuting": True}

    def setUp(self):
        for counter in (bs._api_failures, bs._api_failure_reasons):
            clean = patch.dict(counter, clear=True)
            clean.start()
            self.addCleanup(clean.stop)

    def redirect(self, location="/acme-inc/j/AB12CD34EF", status=301):
        return _RoutedResponse(status, headers={"Location": location})

    def board(self, *postings):
        return _RoutedResponse(payload={"name": "Acme", "jobs": list(postings)})

    def fetch(self, routes, url=SHORT):
        session = _RoutedSession(routes)
        return asyncio.run(bs.fetch_jd(session, {"url": url, "company": "Acme"})), session.requested

    def fetch_many(self, session, urls):
        async def go():
            return await asyncio.gather(*(bs.fetch_jd(session, {"url": u, "company": "Acme"}) for u in urls))
        return asyncio.run(asyncio.wait_for(go(), 5))

    def test_a_short_link_is_followed_to_the_companys_board(self):
        other = {**self.POSTING, "shortcode": "ZZ99ZZ99ZZ", "description": "<p>Another role entirely</p>" * 9}
        desc, requested = self.fetch({self.SHORT: self.redirect(), self.BOARD: self.board(other, self.POSTING)})
        self.assertEqual((desc.status, desc.posted), (OK, "2026-12-18"))
        self.assertIn("design team", desc.text)
        self.assertEqual(requested, [self.SHORT, self.BOARD])

    def test_a_link_that_names_the_account_needs_no_redirect(self):
        for url in ("https://apply.workable.com/acme-inc/j/AB12CD34EF/",
                    "https://apply.workable.com/acme-inc/j/ab12cd34ef/apply/"):
            with self.subTest(url=url):
                desc, requested = self.fetch({self.BOARD: self.board(self.POSTING)}, url)
                self.assertEqual(desc.status, OK)
                self.assertEqual(requested, [self.BOARD])

    def place(self, country, **where):
        return {**self.POSTING, "locations": [{"country": country, "city": "", "region": None, **where}]}

    def evaluate(self, feed_location, *entries):
        row = {"url": self.SHORT, "title": "Frontend Engineer", "company": "Acme", "ats": "Workable", "remote": True,
               "location": feed_location}
        session = _RoutedSession({self.SHORT: self.redirect(), self.BOARD: self.board(*entries)})
        out = asyncio.run(bs.process_job(asyncio.Semaphore(1), session, row))
        return out, (evaluate_job_traced(out)[1] or {}).get("rejected_by")

    def test_every_place_a_role_is_posted_in_is_read(self):
        # The board repeats a role for each place, so reading one entry could make a US role look foreign
        for entries in ([self.place("United States"), self.place("Canada")], [self.place("Canada"), self.place("United States")]):
            out, rejected_by = self.evaluate("Remote, United States (+1 more)", *entries)
            self.assertEqual(set(out["employer_location"].split("; ")), {"United States", "Canada"})
            self.assertNotEqual(rejected_by, "location")

    def test_a_role_posted_only_abroad_is_dropped_though_the_feed_gives_a_country_code(self):
        out, rejected_by = self.evaluate("Remote, PK (+1 more)", self.place("Pakistan", city="Karachi", region="Sindh"),
                                         self.place("Serbia"))
        self.assertEqual(out["employer_location"], "Karachi, Sindh, Pakistan; Serbia")
        self.assertEqual(rejected_by, "location")

    def test_the_country_georgia_is_not_read_as_the_us_state(self):
        out, rejected_by = self.evaluate("Remote, GE (+1 more)", self.place("Georgia", countryCode="GE"),
                                         self.place("Serbia", countryCode="RS"))
        self.assertEqual((out["employer_location"], rejected_by), ("GE; Serbia", "location"))
        out, rejected_by = self.evaluate("Atlanta, GA, United States", self.place("United States", countryCode="US", city="Atlanta", region="Georgia"))
        self.assertEqual(out["employer_location"], "Atlanta, Georgia, United States")
        self.assertNotEqual(rejected_by, "location")

    def test_a_missing_feed_location_is_filled_in(self):
        out, _ = self.evaluate("Not specified", self.place("United States", city="Austin", region="Texas"))
        self.assertEqual(out["location"], "Austin, Texas, United States")

    def test_odd_places_do_not_crash(self):
        for places in (None, [], [None, {"country": None}]):
            desc, _ = self.fetch({self.SHORT: self.redirect(), self.BOARD: self.board({**self.POSTING, "locations": places})})
            self.assertEqual((desc.status, desc.locations), (OK, ""))

    def test_only_a_remote_role_gets_a_workplace_line(self):
        for remote in (True, False, None):
            with self.subTest(remote=remote):
                desc, _ = self.fetch({self.SHORT: self.redirect(),
                                      self.BOARD: self.board({**self.POSTING, "telecommuting": remote})})
                self.assertEqual(desc.text.endswith("Workplace: Remote"), remote is True)
                self.assertEqual("Workplace" in desc.text, remote is True)

    def test_a_closed_posting_is_expired_and_not_a_failure(self):
        other = {**self.POSTING, "shortcode": "ZZ99ZZ99ZZ"}
        for routes in ({self.SHORT: self.redirect("/oops", 302)}, {self.SHORT: _RoutedResponse(404)},
                       {self.SHORT: self.redirect(), self.BOARD: self.board(other)}):
            with self.subTest(routes=list(routes)):
                desc, _ = self.fetch(routes)
                self.assertEqual((desc.status, desc.text), (EXPIRED, ""))
                self.assertEqual(bs._api_failures, {})

    POSTING_API = "https://apply.workable.com/api/v1/accounts/acme-inc/jobs/AB12CD34EF"

    def test_an_open_role_published_again_under_a_new_id_is_not_expired(self):
        board = self.board({**self.POSTING, "shortcode": "NE33WW44ID"})
        desc, requested = self.fetch({self.SHORT: self.redirect(), self.BOARD: board,
                                      self.POSTING_API: _RoutedResponse(payload={"shortcode": "NE33WW44ID"})})
        self.assertEqual((desc.status, desc.posted), (OK, "2026-12-18"))
        self.assertEqual(requested, [self.SHORT, self.BOARD, self.POSTING_API])

    def test_a_posting_missing_from_its_board_is_expired_only_on_a_clear_answer(self):
        board = self.board({**self.POSTING, "shortcode": "ZZ99ZZ99ZZ"})
        for reply, status in ((_RoutedResponse(404), EXPIRED), (_RoutedResponse(429), FAILED),
                              (_RoutedResponse(payload={"shortcode": "AB12CD34EF"}), EXPIRED),  # kept, but unpublished
                              (_RoutedResponse(payload={}), EXPIRED)):
            with self.subTest(status=status), patch.dict(bs._api_failures, clear=True):
                desc, _ = self.fetch({self.SHORT: self.redirect(), self.BOARD: board, self.POSTING_API: reply})
                self.assertEqual(desc.status, status)

    def test_a_board_that_lists_nothing_does_not_mean_the_posting_closed(self):
        for board in (self.board(), _RoutedResponse(404), _RoutedResponse(payload={"jobs": None})):
            with self.subTest(board=board):
                desc, _ = self.fetch({self.SHORT: self.redirect(), self.BOARD: board})
                self.assertEqual(desc.status, FAILED)

    def test_a_failed_request_is_counted_and_the_empty_page_is_not_scraped(self):
        for routes, requested in (({self.SHORT: _RoutedResponse(429)}, [self.SHORT]),
                                  ({self.SHORT: _RoutedResponse(error=TimeoutError())}, [self.SHORT]),
                                  ({self.SHORT: self.redirect("/somewhere-new")}, [self.SHORT]),
                                  ({self.SHORT: self.redirect("/j/AB12CD34EF/")}, [self.SHORT]),
                                  ({self.SHORT: self.redirect(), self.BOARD: _RoutedResponse(429)}, [self.SHORT, self.BOARD])):
            with self.subTest(requested=requested), patch.dict(bs._api_failures, clear=True):
                desc, asked = self.fetch(routes)
                self.assertEqual(desc.status, FAILED)  # so the next run tries it again
                self.assertEqual(asked, requested)
                self.assertEqual(bs._api_failures, {"apply.workable.com": 1})

    def test_a_companys_other_postings_cost_no_more_requests(self):
        ids = [f"AB12CD34E{n}" for n in range(5)]
        session = _RoutedSession({f"https://apply.workable.com/j/{ids[0]}": self.redirect(f"/acme-inc/j/{ids[0]}"),
                                  self.BOARD: self.board(*({**self.POSTING, "shortcode": i} for i in ids))})
        found = self.fetch_many(session, [f"https://apply.workable.com/j/{i}" for i in ids])
        self.assertEqual({d.status for d in found}, {OK})
        self.assertEqual(len(session.requested), 2)

    def test_boards_are_asked_for_one_at_a_time(self):
        running, most = 0, 0

        class Slow(_Response):
            async def __aenter__(self):
                nonlocal running, most
                running += 1
                most = max(most, running)
                await asyncio.sleep(0)
                return self

            async def __aexit__(self, *exc):
                nonlocal running
                running -= 1
                return False

        class Session:
            def get(self, url, **kwargs):
                account = url.split("/accounts/")[1].split("?")[0]
                return Slow(200, {"jobs": [{**WorkableTests.POSTING, "shortcode": account}]})

        found = self.fetch_many(Session(), [f"https://apply.workable.com/ACME{n}/j/ACME{n}" for n in range(6)])
        self.assertEqual({d.status for d in found}, {OK})
        self.assertEqual(most, 1)

    def test_a_site_that_keeps_refusing_is_left_alone_for_the_rest_of_the_run(self):
        session = _Recorder(429)
        found = self.fetch_many(session, [f"https://apply.workable.com/acme/j/ID{n}" for n in range(10)])
        self.assertEqual({d.status for d in found}, {FAILED})
        self.assertEqual(len(session.urls), bs._WORKABLE_MAX_FAILURES)

    def test_scattered_failures_do_not_stop_the_run(self):
        class Session:
            asked = 0

            def get(self, url, **kwargs):
                self.asked += 1
                job_id = url.split("/accounts/")[1].split("?")[0]
                return _Response(500) if self.asked % 2 else _Response(200, {"jobs": [{**WorkableTests.POSTING, "shortcode": job_id}]})

        found = self.fetch_many(Session(), [f"https://apply.workable.com/ID{n}/j/ID{n}" for n in range(12)])
        self.assertEqual(sum(d.status == OK for d in found), 6)

    def test_other_workable_pages_are_scraped_as_before(self):
        url = "https://acme.workable.com/jobs/12345"
        desc, requested = self.fetch({url: _RoutedResponse(text="<p>" + LONG_JD + "</p>")}, url)
        self.assertIn("design team", desc.text)
        self.assertEqual(requested, [url])


class HtmlFallbackTests(unittest.TestCase):
    """_fetch_html, the last resort when no ATS API knows the posting: every outcome is a usable marker."""
    URL = "https://careers.acme.com/jobs/senior-frontend-123"

    def fetch(self, response):
        session = _RoutedSession({self.URL: response})
        return asyncio.run(bs._fetch_html(session, self.URL, urlparse(self.URL).path))

    def test_gone_postings_are_marked_expired(self):
        for status in (404, 410):
            with self.subTest(status=status):
                self.assertEqual(self.fetch(_RoutedResponse(status)), expired(f"HTTP {status}"))

    def test_other_statuses_give_no_description_rather_than_a_page_of_junk(self):
        for status in (403, 500, 503):
            with self.subTest(status=status):
                self.assertEqual(self.fetch(_RoutedResponse(status, text="<p>Access denied</p>" * 50)),
                                 failed(f"HTTP {status}"))

    def test_redirect_up_to_the_board_is_expired_but_to_another_posting_is_not(self):
        self.assertEqual(self.fetch(_RoutedResponse(text=LONG_JD, final_path="/jobs")),
                         expired("redirected to job board"))
        self.assertIn("design team", self.fetch(_RoutedResponse(text=LONG_JD, final_path="/jobs/senior-frontend-456")).text)

    def test_a_greenhouse_short_link_that_ends_on_the_boards_error_page_is_expired(self):
        short = "https://grnh.se/abc123us"
        for final, closed in (("https://job-boards.greenhouse.io/acme?error=true", True),
                              ("https://job-boards.greenhouse.io/acme/jobs/123?gh_src=abc123us", False),
                              ("https://careers.acme.com/apply?error=true", False),
                              ("https://notgreenhouse.io/acme?error=true", False)):
            with self.subTest(final=final):
                session = _RoutedSession({short: _RoutedResponse(text=LONG_JD, final_url=URL(final))})
                desc = asyncio.run(bs._fetch_html(session, short, "/abc123us"))
                self.assertEqual(desc.status, EXPIRED if closed else OK)

    def test_network_failures_become_error_markers(self):
        self.assertEqual(self.fetch(_RoutedResponse(error=TimeoutError())), failed("timeout on direct scrape"))
        self.assertTrue(self.fetch(_RoutedResponse(error=aiohttp.ClientConnectionError("reset"))).detail.endswith("reset"))


class PageRateLimitTests(unittest.TestCase):
    """Paylocity answers a burst of page requests with HTTP 429 and "Retry-After: 3"."""
    SITE = "https://recruiting.paylocity.com/recruiting/Jobs/Details/"
    PAGE = "<p>" + LONG_JD + "</p>"

    class Session:
        """Answers with `refusals` 429s and then the page, or only 429s when it is None; counts requests at once."""

        def __init__(self, refusals=None, retry_after="3"):
            self.refusals, self.retry_after = refusals, retry_after
            self.requested, self.running, self.most = [], 0, 0

        def get(self, url, **kwargs):
            session, refused = self, self.refusals is None or len(self.requested) < self.refusals
            self.requested.append(url)

            class Reply(_RoutedResponse):
                async def __aenter__(self):
                    session.running += 1
                    session.most = max(session.most, session.running)
                    await REAL_SLEEP(0)
                    return self

                async def __aexit__(self, *exc):
                    session.running -= 1
                    return False

            return (Reply(429, headers={"Retry-After": self.retry_after} if self.retry_after else {}) if refused
                    else Reply(text=PageRateLimitTests.PAGE))

    def fetch(self, session, urls):
        """(the Description of each URL, the seconds of each wait)."""
        async def go():
            return await asyncio.gather(*(bs.fetch_jd(session, {"url": u, "company": "Acme"}) for u in urls))

        waits = []

        async def sleep(seconds):
            waits.append(seconds)

        with patch.object(bs.asyncio, "sleep", sleep):
            return asyncio.run(go()), waits

    def test_a_refused_page_is_asked_for_again_after_the_wait_the_site_asks_for(self):
        for header, seconds in (("7", 7), (None, bs._RETRY_AFTER_DEFAULT),
                                ("Fri, 01 Jan 2027 19:00:00 GMT", bs._RETRY_AFTER_DEFAULT)):
            with self.subTest(header=header):
                session = self.Session(refusals=1, retry_after=header)
                (desc,), waits = self.fetch(session, [self.SITE + "1"])
                self.assertIn("design team", desc.text)
                self.assertEqual(len(session.requested), 2)
                self.assertEqual([round(w) for w in waits], [seconds])

    def test_a_site_is_asked_for_a_few_pages_at_a_time(self):
        session = self.Session(refusals=0)
        found, _ = self.fetch(session, [f"{self.SITE}{n}" for n in range(12)])
        self.assertEqual({d.status for d in found}, {OK})
        self.assertEqual(session.most, bs._PAGES_AT_ONCE)

    def test_a_site_that_keeps_refusing_is_left_alone_and_others_are_not(self):
        session = self.Session()
        found, _ = self.fetch(session, [f"{self.SITE}{n}" for n in range(20)] + ["https://careers.acme.com/jobs/1"])
        self.assertEqual({d.status for d in found}, {FAILED})  # so the next run tries them again
        self.assertIn(failed("HTTP 429"), found)
        asked = [u for u in session.requested if u.startswith(self.SITE)]
        self.assertLessEqual(len(asked), bs._PAGE_MAX_REFUSED * bs._PAGE_ATTEMPTS)
        self.assertEqual(len(session.requested) - len(asked), bs._PAGE_ATTEMPTS)

    def test_a_site_that_asks_for_a_long_wait_is_not_waited_for(self):
        session = self.Session(retry_after="3600")
        found, waits = self.fetch(session, [f"{self.SITE}{n}" for n in range(10)])
        self.assertEqual({d.status for d in found}, {FAILED})
        self.assertLessEqual(len(session.requested), bs._PAGES_AT_ONCE)
        self.assertEqual(waits, [])


class ProcessJobTests(unittest.TestCase):
    def run_job(self, job, routes):
        session = _RoutedSession(routes)
        with contextlib.redirect_stderr(io.StringIO()):
            out = asyncio.run(bs.process_job(asyncio.Semaphore(1), session, job))
        return out, session.requested

    def test_an_unscraped_job_gets_its_full_jd_requirements_and_stack(self):
        intro = "<p>About Acme and the team we are building in Portland.</p>" * 60
        reqs = "<h3>Requirements</h3><ul>" + "<li>5+ years of React and TypeScript</li>" * 30 + "</ul>"
        api = "https://boards-api.greenhouse.io/v1/boards/acme/jobs/1"
        job = {"url": "https://boards.greenhouse.io/acme/jobs/1", "company": "Acme", "ats": "Greenhouse"}
        out, requested = self.run_job(job, {api: _RoutedResponse(payload={"content": intro + reqs})})
        self.assertEqual(requested, [api])
        self.assertIn("About Acme", out["description_full"])
        self.assertTrue(out["description_ai"].startswith("Requirements"))  # the trimmed window the AI reads
        self.assertIsInstance(out["stack_detected"], list)

    def test_a_complete_job_is_not_fetched_again(self):
        job = {"url": "https://boards.greenhouse.io/acme/jobs/1", "description_ai": "x" * 200,
               "description_full": "x" * 200}
        out, requested = self.run_job(job, {})
        self.assertEqual(requested, [])
        self.assertEqual(out["description_full"], "x" * 200)
        self.assertIn("stack_detected", out)


class DescriptionStatusTests(unittest.TestCase):
    def test_older_rows_markers_are_read_as_a_status(self):
        for marker, status in (("Posting expired (HTTP 404)", EXPIRED), ("Error: timeout", FAILED),
                               ("No description extracted", FAILED), ("", FAILED)):
            with self.subTest(marker=marker):
                got = description_of({"description_ai": marker, "description_full": marker})
                self.assertEqual((got.text, got.status), ("", status))

    def test_a_posting_that_opens_like_a_marker_is_still_a_posting(self):
        text = "Error: we love finding them. " * 10
        self.assertEqual(description_of({"description_full": text, "jd_status": OK}), Description(text))


class FaultIsolationTests(unittest.TestCase):
    GOOD = "https://careers.acme.com/jobs/1"

    def run_stage(self, jobs, routes):
        """main() over `jobs`, with only the HTTP session faked; returns (enriched jobs by URL, requested URLs)."""
        session, self.stdout = _RoutedSession(routes), io.StringIO()
        with tempfile.TemporaryDirectory() as tmp:
            src, dst = os.path.join(tmp, "in.json"), os.path.join(tmp, "out.json")
            with open(src, "w", encoding="utf-8") as f:
                json.dump(jobs, f)
            with patch.object(sys, "argv", ["scrape", src, dst]), \
                    patch.object(bs.aiohttp, "TCPConnector"), \
                    patch.object(bs.aiohttp, "ClientSession") as client, \
                    contextlib.redirect_stdout(self.stdout), contextlib.redirect_stderr(io.StringIO()):
                client.return_value.__aenter__.return_value = session
                asyncio.run(bs.main())
            with open(dst, encoding="utf-8") as f:
                return {j["url"]: j for j in json.load(f)}, session.requested

    def test_one_unusable_posting_does_not_cost_the_others(self):
        bad = "https://[bad/x"
        page = {self.GOOD: _RoutedResponse(text="<p>" + LONG_JD + "</p>")}
        out, _ = self.run_stage([{"url": self.GOOD}, {"url": bad}], page)
        self.assertIn("design team", out[self.GOOD]["description_full"])
        self.assertFalse(bs._has_complete_jd(out[bad]))  # so the next run tries it again

    def test_the_log_counts_only_the_descriptions_it_fetched_and_says_why_others_failed(self):
        jobs = [{"url": self.GOOD}, {"url": "https://careers.acme.com/jobs/2"}, {"url": "https://[bad/x"},
                {"url": "https://www.indeed.com/viewjob?jk=1", "ats": "Indeed", "description_ai": LONG_JD * 3}]
        with self.assertLogs(bs.log, "WARNING") as logged:
            out, requested = self.run_stage(jobs, {self.GOOD: _RoutedResponse(text="<p>" + LONG_JD + "</p>"),
                                                   jobs[1]["url"]: _RoutedResponse(403)})
        self.assertEqual(len(out), 4)
        self.assertEqual(requested, [self.GOOD, jobs[1]["url"]])
        for line in ("New with a description from their source: 1\n", "Fetching descriptions: 3 jobs",
                     "Descriptions extracted: 1/3\n"):
            self.assertIn(line, self.stdout.getvalue())
        self.assertIn("2 description(s) could not be read: careers.acme.com HTTP 403 x1, bad link ValueError x1",
                      logged.output[-1])

    def test_an_unusable_posting_gets_through_the_later_stages_too(self):
        from job_search_pipeline import direct_links, evaluate
        bad = {"url": "https://[bad/x", "title": "Senior Frontend Engineer", "company": "Acme", "location": "Remote",
               "remote": True, "first_seen": datetime.now(UTC).isoformat()}
        out, _ = self.run_stage([bad], {})
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "enriched.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump(list(out.values()), f)
            self.assertEqual(len(evaluate.evaluate_jobs(path)["manual_reviews"]), 1)
        self.assertEqual(direct_links.known_boards(out.values()), {})

    def test_a_failed_board_request_is_tried_again_for_the_jobs_waiting_on_it(self):
        api = "https://api.ashbyhq.com/posting-api/job-board/acme"
        payload = {"jobs": [{"id": f"job-{n}", "descriptionHtml": LONG_JD} for n in range(5)]}
        replies = [_RoutedResponse(error=TimeoutError()), _RoutedResponse(payload=payload)]

        class Flaky(_RoutedSession):
            def get(self, url, **kwargs):
                return replies.pop(0) if url == api else super().get(url, **kwargs)

        async def fetch_all():
            session = Flaky({})
            return await asyncio.gather(*(bs.fetch_jd(session, {"url": f"https://jobs.ashbyhq.com/acme/job-{n}"})
                                          for n in range(5)))
        found = [d for d in asyncio.run(fetch_all()) if d.status == OK]
        self.assertEqual(len(found), 4)  # only the job that made the failed request goes without
        self.assertEqual(replies, [])

    def test_a_numeric_ashby_id_is_matched(self):
        api = "https://api.ashbyhq.com/posting-api/job-board/acme"
        url = "https://jobs.ashbyhq.com/acme/123"
        out, _ = self.run_stage([{"url": url}], {
            api: _RoutedResponse(payload={"jobs": [{"id": 123, "descriptionHtml": LONG_JD}]})})
        self.assertIn("design team", out[url]["description_full"])

    def test_an_ashby_board_is_downloaded_once_for_all_its_jobs(self):
        api = "https://api.ashbyhq.com/posting-api/job-board/acme"
        payload = {"jobs": [{"id": f"job-{n}", "descriptionHtml": LONG_JD} for n in range(5)]}
        jobs = [{"url": f"https://jobs.ashbyhq.com/acme/job-{n}"} for n in range(5)]
        out, requested = self.run_stage(jobs, {api: _RoutedResponse(payload=payload)})
        self.assertEqual(requested, [api])
        self.assertTrue(all("design team" in j["description_full"] for j in out.values()))


class LoadEnrichedTests(unittest.TestCase):
    def test_keeps_complete_and_known_expired_jobs_and_retries_the_rest(self):
        from job_search_pipeline.core.config import atomic_write_json
        jobs = [
            {"url": "https://a.test/complete", "description_ai": "x" * 200, "description_full": "x" * 200},
            {"url": "https://a.test/expired", "description_ai": "Posting expired (HTTP 404)"},
            {"url": "https://a.test/error", "description_ai": "Error: timeout on direct scrape"},
            {"url": "https://a.test/closed", "description_ai": "", "jd_status": EXPIRED, "jd_detail": "HTTP 404"},
            {"url": "https://a.test/failed", "description_ai": "", "jd_status": FAILED, "jd_detail": "timeout"},
            {"url": "https://a.test/empty", "description_ai": "No description extracted"},
            {"description_ai": "x" * 200, "description_full": "x" * 200},  # no URL: can't be matched up
        ]
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "enriched.json")
            atomic_write_json(path, jobs)
            kept = bs._load_enriched(path)
            self.assertEqual(set(kept), {"https://a.test/complete", "https://a.test/expired",
                                         "https://a.test/closed"})
            self.assertEqual(bs._load_enriched(os.path.join(tmp, "missing.json")), {})

    def test_a_failed_posting_abroad_is_retried_only_while_it_is_new(self):
        from job_search_pipeline.core.config import atomic_write_json

        def job(place, days_ago):
            seen = (datetime.now(UTC) - timedelta(days=days_ago)).isoformat()
            return {"url": f"https://acme.wd1.myworkdayjobs.com/ext/job/{place}/Engineer_R{days_ago}",
                    "first_seen": seen, "description_ai": "", "jd_status": FAILED, "jd_detail": "no description found"}
        old_abroad = job("IN---Bengaluru---Office", 60)
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "enriched.json")
            atomic_write_json(path, [old_abroad, job("IN---Bengaluru---Office", 0), job("Austin-TX", 60)])
            self.assertEqual(list(bs._load_enriched(path)), [old_abroad["url"]])
        _, rejection = evaluate_job_traced({**old_abroad, "title": "Frontend Engineer", "company": "acme",
                                            "location": "2 Locations"})
        self.assertEqual(rejection["rejected_by"], "foreign_url")  # what makes another try pointless


if __name__ == "__main__":
    unittest.main()
