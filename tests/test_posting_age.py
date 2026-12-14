"""When a role was posted and how long it has been open: read from the employer, never made up from the day it was found."""
import asyncio
import contextlib
import io
import json
import unittest
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import _fixture_config  # noqa: F401  (must come before any pipeline import)
from test_scraper import LONG_JD, _RoutedResponse, _RoutedSession

import job_search_pipeline.evaluate as ev
import job_search_pipeline.outputs.html_digest as digest
import job_search_pipeline.pipeline as run_pipeline
import job_search_pipeline.scrape as bs
from job_search_pipeline.core.posting_age import (
    age_text,
    days_open,
    iso_day,
    long_open_text,
    posted_on,
)


class DateTests(unittest.TestCase):
    def test_every_boards_date_format_is_read(self):
        for value, day in {"2026-02-10T11:19:45-05:00": "2026-02-10", "2026-12-11T05:00:00.000Z": "2026-12-11",
                           "2026-12-09": "2026-12-09", 1767600000000: "2026-01-05", None: "", "": "", "soon": "",
                           True: "", "0001-01-01T00:00:00": "", 0: "", 10 ** 20: ""}.items():
            with self.subTest(value=value):
                self.assertEqual(iso_day(value), day)

    def test_a_role_was_posted_by_the_day_it_was_seen(self):
        # Paylocity moves its date forward when a posting is refreshed
        self.assertEqual(posted_on({"posted": "2026-12-14", "first_seen": "2026-12-11T08:00:00+00:00"}), "2026-12-11")
        self.assertEqual(posted_on({"posted": "2026-02-10", "first_seen": "2026-12-13T08:00:00+00:00"}), "2026-02-10")

    def test_without_a_date_the_day_it_was_found_is_not_passed_off_as_one(self):
        self.assertEqual(posted_on({"first_seen": "2026-12-13T08:00:00+00:00"}), "")
        self.assertIsNone(days_open("", "2026-12-14"))

    def test_age_wording(self):
        now = "2026-12-14T22:00:00+00:00"
        for posted, days, ago, long_open in (("2026-12-14", 0, "today", ""), ("2026-12-13", 1, "yesterday", ""),
                                             ("2026-11-15", 29, "29 days ago", ""), ("2026-11-14", 30, "30 days ago", "1 month"),
                                             ("2026-02-10", 307, "307 days ago", "10 months"),
                                             ("2024-12-14", 730, "730 days ago", "2 years"), ("2026-12-20", 0, "today", "")):
            with self.subTest(posted=posted):
                self.assertEqual(days_open(posted, now), days)
                self.assertEqual((age_text(days), long_open_text(days)), (ago, long_open))


class FetchedDateTests(unittest.TestCase):
    """Each job board's own date, saved with the description from the same reply."""

    def posted(self, url, routes, **job):
        job = {"url": url, "company": "acme", "title": "Engineer", "ats": "Feed", **job}
        with contextlib.redirect_stderr(io.StringIO()):
            out = asyncio.run(bs.process_job(asyncio.Semaphore(1), _RoutedSession(routes), job))
        self.assertIn("design team", out["description_full"])
        return out.get("posted")

    def test_each_ats_api(self):
        cases = {
            "https://boards.greenhouse.io/acme/jobs/1": ("https://boards-api.greenhouse.io/v1/boards/acme/jobs/1", {
                "content": LONG_JD, "first_published": "2026-02-10T11:19:45-05:00", "updated_at": "2026-12-10T09:00:00-05:00"}),
            "https://jobs.ashbyhq.com/acme/abc-1": ("https://api.ashbyhq.com/posting-api/job-board/acme", {
                "jobs": [{"id": "abc-1", "descriptionHtml": LONG_JD, "publishedAt": "2026-02-10T21:04:42.728+00:00"}]}),
            "https://jobs.lever.co/acme/l1": ("https://api.lever.co/v0/postings/acme/l1", {
                "description": LONG_JD, "createdAt": 1770728400000}),
            "https://acme.bamboohr.com/careers/7": ("https://acme.bamboohr.com/careers/7/detail", {
                "result": {"jobOpening": {"description": LONG_JD, "datePosted": "2026-02-10"}}}),
            "https://acme.wd5.myworkdayjobs.com/ext/job/Remote/Engineer_R1": (
                "https://acme.wd5.myworkdayjobs.com/wday/cxs/acme/ext/job/Engineer_R1", {
                    "jobPostingInfo": {"jobDescription": LONG_JD, "startDate": "2026-02-10"}}),
        }
        for url, (api, payload) in cases.items():
            with self.subTest(url=url):
                self.assertEqual(self.posted(url, {api: _RoutedResponse(payload=payload)}), "2026-02-10")

    def test_greenhouses_last_edit_is_not_a_posting_date(self):
        api = "https://boards-api.greenhouse.io/v1/boards/acme/jobs/1"
        payload = {"content": LONG_JD, "updated_at": "2026-12-10T09:00:00-05:00"}
        self.assertIsNone(self.posted("https://boards.greenhouse.io/acme/jobs/1", {api: _RoutedResponse(payload=payload)}))

    def page(self, *dates):
        markup = "".join(f'<script type="application/ld+json">{json.dumps({"@type": "JobPosting", "datePosted": d})}</script>'
                         for d in dates)
        return _RoutedResponse(text=f"<html><head>{markup}</head><body><p>{LONG_JD}</p></body></html>")

    def test_a_career_pages_job_markup(self):
        url = "https://careers-acme.icims.com/jobs/1/engineer/job"
        self.assertEqual(self.posted(url, {url: self.page("2026-11-10T05:00:00.000Z")}), "2026-11-10")
        self.assertIsNone(self.posted(url, {url: self.page()}))
        self.assertIsNone(self.posted(url, {url: self.page("2026-11-10", "2026-10-01")}))  # which role's?

    def test_icims_filler_date_is_not_a_posting_date(self):
        # With no date, iCIMS gives the current moment minus two years: 16 of 96 pages, each "2 years old" to the second
        url, now = "https://careers-acme.icims.com/jobs/1/engineer/job", datetime.now(UTC)
        filler = (now - timedelta(days=730)).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        self.assertIsNone(self.posted(url, {url: self.page(filler)}))
        real = (now - timedelta(days=730)).replace(hour=(now.hour + 12) % 24).isoformat()
        self.assertEqual(self.posted(url, {url: self.page(real)}), real[:10])

    def test_an_earlier_date_already_known_is_kept(self):
        url = "https://careers-acme.icims.com/jobs/1/engineer/job"
        self.assertEqual(self.posted(url, {url: self.page("2026-12-14")}, posted="2026-12-01"), "2026-12-01")

    def test_a_job_board_row_takes_the_employers_earlier_date(self):
        api = "https://boards-api.greenhouse.io/v1/boards/acme/jobs/1"
        job = {"ats": "Indeed", "company": "Acme", "url": "https://boards.greenhouse.io/acme/jobs/1", "posted": "2026-12-12"}
        routes = {api: _RoutedResponse(payload={"location": {"name": "Remote"}, "first_published": "2026-09-15T11:06:04-04:00"})}
        found = asyncio.run(bs.add_employer_locations(asyncio.Semaphore(1), _RoutedSession(routes), [job]))
        self.assertEqual((found, job["posted"], job["employer_location"]), (1, "2026-09-15", "Remote"))


class ShownDateTests(unittest.TestCase):
    NOW = "2026-12-14T22:00:00+00:00"

    def evaluated(self, *jobs):
        rows = [{"company": "Acme", "title": "Frontend Engineer", "location": "Remote, US", "remote": True, "ats": "Greenhouse",
                 "url": f"https://jobs.lever.co/acme/{n}", "first_seen": "2999-01-01T00:00:00+00:00",
                 **dict.fromkeys(("description_ai", "description_full"), "Accessible SaaS with React and TypeScript. " * 20), **j}
                for n, j in enumerate(jobs)]
        with patch("builtins.open", unittest.mock.mock_open(read_data=json.dumps(rows))), \
                patch.object(ev.os.path, "exists", return_value=True):
            return ev.evaluate_jobs("enriched.json")["top_matches"]

    def test_a_match_without_a_date_has_none(self):
        self.assertEqual(self.evaluated({})[0]["posted"], "")

    def test_copies_of_a_role_share_the_earliest_day_it_is_known_to_have_been_open(self):
        [match] = self.evaluated({"posted": "2998-12-20"}, {"first_seen": "2998-12-18T00:00:00+00:00"})
        self.assertEqual(match["posted"], "2998-12-18")

    def page(self, *records):
        store = {f"https://x/{n}": {"url": f"https://x/{n}", "company": "Acme", "title": str(n), "last_seen": self.NOW, **r}
                 for n, r in enumerate(records)}
        return digest.page_data({}, store, self.NOW, 80)["matches"]

    def test_the_digest_lists_newer_postings_first_among_equal_scores(self):
        shown = self.page({"score": 92, "posted": "2026-02-10"}, {"score": 92}, {"score": 92, "posted": "2026-12-13"},
                          {"score": 100, "posted": "2024-01-01"})
        self.assertEqual([m["title"] for m in shown], ["3", "2", "0", "1"])
        self.assertEqual([(m.get("age"), m.get("long_open")) for m in shown[1:]],
                         [("yesterday", ""), ("307 days ago", "10 months"), (None, None)])

    def test_the_alert_flags_a_role_open_for_months(self):
        with patch.object(run_pipeline, "datetime") as clock:
            clock.now.return_value.isoformat.return_value = self.NOW
            lines = run_pipeline._match_lines({"top_matches": [
                {"company": "Acme", "title": "Engineer", "score": 92, "posted": "2026-09-15", "new": True},
                {"company": "Hooli", "title": "Engineer", "score": 92, "posted": "2026-12-12", "new": True}]})
        self.assertIn("• Acme — Engineer (92%) [open 3 months]", lines)
        self.assertIn("• Hooli — Engineer (92%)", lines)


if __name__ == "__main__":
    unittest.main()
